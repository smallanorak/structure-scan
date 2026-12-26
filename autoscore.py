# -*- coding: utf-8 -*-
"""系统自动评分（auto 模式）：用能拿到的数据，按固定规则给池内每只票打 9 维分。

**这不是研究结论，是规则化的量化筛选。** 它的价值在于"可复现、可追溯、不会累"：
同一批数据跑两遍结果一样，每一分都能说出用了哪个字段。它的局限必须写在明面上：

1. `policy / supply / society` 三维没有稳定数据源，**恒记 3 分（中性）**，
   等于把这 25% 权重让所有票平分。这三维修不上，只能靠后续接入公告/产能数据。
2. `quality` 用东财季报的 ROE（按报告期年化）、毛利率、每股经营现金流、净利同比，
   不用 ROIC（拿不到投入资本明细）。季度口径的 ROE 会随季节波动。
3. `valuation` 走 §5.8 阶梯：池内同业 ≥4 只时用同行业中位数（L2，上限 4），
   否则用近 3 年周线价格分位（L3，上限 3）。**没有 5–10 年 PE/PB 序列，L1 依然是空的。**
4. `catalyst` 用量价代理（量比、换手、距 60 日高点），不是事件日历。
5. 否决只做数据能证实的 3 条（拥挤极端、现金流+亏损、闪崩），其余 9 条缺数据不假装检查过。

数据源：腾讯行情（PE/PB/量比/换手/市值）+ 东财季报（ROE/营收增速/毛利率/每股现金流/行业）
+ 腾讯周线（价格分位）。全部免费、无需 key。
"""
import bisect
import datetime
import json
import os
import time
import urllib.parse

import data
import db as db_mod
import pool
import scorecard
import valuation

BASE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(BASE, ".cache")
FUND_TTL = 12 * 3600
KLINE_TTL = 6 * 3600

FUND_URL = ("https://datacenter-web.eastmoney.com/api/data/v1/get"
            "?reportName=RPT_LICO_FN_CPD&columns=SECURITY_CODE,SECURITY_NAME_ABBR,"
            "REPORTDATE,WEIGHTAVG_ROE,YSTZ,SJLTZ,XSMLL,BPS,MGJYXJJE,ZXGXL,BOARD_NAME,"
            "TOTAL_OPERATE_INCOME,PARENT_NETPROFIT"
            "&filter={flt}&pageNumber=1&pageSize={size}"
            "&sortColumns=REPORTDATE&sortTypes=-1")

# 恒中性的三维：没有任何免费源能给出可信分值，写死 3 并全链路标注
NEUTRAL_DIMS = {"policy": 3, "supply": 3, "society": 2}
PROXY_DIMS = tuple(NEUTRAL_DIMS)

# auto 模式的权重：把三个无数据维度的 25 分**移出分母**，按原比例摊到可测维度（Σ=100）。
# 不这么做的话，自动评分天生比人工低 13 分（policy 15→9、supply 8→4.8、society 2→0.8），
# 用同一道 70/75 的闸判两种口径，等于自动永远选不出东西。
# "全 3 分 = 60" 依然成立：Σw=100、3/5=0.6。
AUTO_WEIGHTS = {"quality": 80 / 3, "demand": 20.0, "valuation": 20.0,
                "moat": 40 / 3, "return": 20 / 3, "catalyst": 40 / 3,
                "policy": 0, "supply": 0, "society": 0}
AUTO_MUST = ("quality", "valuation")     # policy 无数据，不能当闸

AUTO_NOTE = "自动评分：policy/supply/society 无数据源，恒记中性；quality/demand 用季报年化口径"

# 数据能证实、所以真的检查了的否决项。其余全部是"没数据 → 不检查"，
# 必须显式列出来给页面和推送看（2026-12-22 审计 B2：只看横幅会以为全都查过了）。
CHECKED_VETOES = ("crowd_extreme", "cashburn")
UNCHECKED_VETOES = tuple(k for k, _ in scorecard.VETOES if k not in CHECKED_VETOES)


def _cfg():
    """读 config.json 里允许被 review 规则覆盖的两条闸线（没有就用常量默认）。"""
    try:
        with open(os.path.join(BASE, "config.json"), "r", encoding="utf-8") as fp:
            c = json.load(fp)
    except Exception:                              # noqa: BLE001
        c = {}
    return {"cand_base": c.get("cand_base"), "total_min": c.get("total_min")}



def _sym(code):
    return ("sh" if str(code)[0] in "56" else "sz") + str(code)


def _num(v):
    try:
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None      # 过滤 NaN
    except (TypeError, ValueError):
        return None


# ── 一期财务：东财季报（批量 50 只/次）────────────────────────────────
def fetch_fundamentals(codes, ttl=FUND_TTL, force=False):
    """返回 {code: {roe, roe_annual, ystz, sjltz, gm, cfps, div, board, report_date}}。

    同一 code 取最新一期报告（不同公司报告期可能不同：三季报/中报都算最新）。
    """
    cache = os.path.join(CACHE, "fundamentals.json")
    if not force and os.path.exists(cache) and time.time() - os.path.getmtime(cache) < ttl:
        try:
            with open(cache, "r", encoding="utf-8") as fp:
                got = json.load(fp)
            if all(c in got for c in codes):
                return {c: got[c] for c in codes}
        except Exception:                          # noqa: BLE001
            pass

    out = {}
    chunk = 40
    for i in range(0, len(codes), chunk):
        part = [str(c) for c in codes[i:i + chunk]]
        flt = "(SECURITY_CODE in (" + ",".join('"%s"' % c for c in part) + "))"
        url = FUND_URL.format(flt=urllib.parse.quote(flt), size=len(part) * 3)
        try:
            js = json.loads(data.http_get(url, timeout=15, encoding="utf-8"))
        except Exception as exc:                    # noqa: BLE001
            print(f"[autoscore] 财务批次失败({i}): {exc}")
            continue
        for r in ((js.get("result") or {}).get("data") or []):
            code = str(r.get("SECURITY_CODE") or "")
            if not code or code in out:
                continue                                # 已按 REPORTDATE 倒序，取第一条即最新
            rd = str(r.get("REPORTDATE") or "")[:10]
            roe = _num(r.get("WEIGHTAVG_ROE"))
            out[code] = {
                "roe": roe,
                "roe_annual": _annualize(roe, rd),
                "ystz": _num(r.get("YSTZ")),
                "sjltz": _num(r.get("SJLTZ")),
                "gm": _num(r.get("XSMLL")),
                "cfps": _num(r.get("MGJYXJJE")),
                "div": _num(r.get("ZXGXL")),
                "name": r.get("SECURITY_NAME_ABBR"),
                "board": (r.get("BOARD_NAME") or "").strip(),
                "income": _num(r.get("TOTAL_OPERATE_INCOME")),
                "profit": _num(r.get("PARENT_NETPROFIT")),
                "report_date": rd,
            }
        time.sleep(0.15)

    if out:
        try:
            os.makedirs(CACHE, exist_ok=True)
            old = {}
            if os.path.exists(cache):
                with open(cache, "r", encoding="utf-8") as fp:
                    old = json.load(fp) or {}
            old.update(out)
            with open(cache + ".tmp", "w", encoding="utf-8") as fp:
                json.dump(old, fp, ensure_ascii=False)
            os.replace(cache + ".tmp", cache)
        except Exception:                          # noqa: BLE001
            pass
    return out


def _annualize(roe, report_date):
    """三季报 ROE ×4/3、中报 ×2、一季报 ×4；年报不动。

    不年化会把工行（三季报 6.99）当成"质量差"，这是真实踩过的坑。
    """
    if roe is None:
        return None
    try:
        m = int(str(report_date)[5:7])
    except Exception:                              # noqa: BLE001
        return roe
    return {"03": roe * 4, "06": roe * 2, "09": roe * 4 / 3, "12": roe}.get(f"{m:02d}", roe)


# ── 9 维规则 ────────────────────────────────────────────────────────
def dim_quality(f):
    """经营质量（20 分，MUST）：ROE 年化为主，毛利率/现金流/净利增速修正。"""
    if not f or f.get("roe_annual") is None:
        return 3, "季报缺失→中性 3（置信度降 C，不进 core）"
    roe = f["roe_annual"]
    gm = f.get("gm")
    cf = f.get("cfps")
    if roe < 0:
        return 0, f"ROE 年化 {roe:.1f}% <0（亏损）"
    if roe < 4:
        s = 1
    elif roe < 8:
        s = 2
    elif roe < 12:
        s = 3
    elif roe < 18:
        s = 4
    else:
        s = 5
    note = f"ROE 年化 {roe:.1f}%"
    if gm is not None:
        if gm < 10 and s > 2:
            s -= 1
            note += f"、毛利率仅 {gm:.1f}% 扣 1"
        elif gm > 40 and s < 5:
            s += 1
            note += f"、毛利率 {gm:.1f}% 加 1"
    if cf is not None and cf < 0:
        s = max(0, s - 1)
        note += f"、每股经营现金流 {cf:.2f} 为负扣 1"
    return max(0, min(5, s)), note


def dim_demand(f):
    """需求景气（15 分）：营收同比为主，净利同比修正（不看单季拐点，季度数据噪声大）。"""
    if not f or f.get("ystz") is None:
        return 3, "营收增速缺失→中性 3"
    y = f["ystz"]
    if y >= 25:
        s = 5
    elif y >= 15:
        s = 4
    elif y >= 5:
        s = 3
    elif y >= -5:
        s = 2
    elif y >= -15:
        s = 1
    else:
        s = 0
    note = f"营收同比 {y:+.1f}%"
    np_ = f.get("sjltz")
    if np_ is not None:
        if np_ >= 30 and s < 5:
            s += 1
            note += f"、净利同比 {np_:+.0f}% 加 1"
        elif np_ <= -30 and s > 0:
            s -= 1
            note += f"、净利同比 {np_:+.0f}% 扣 1"
    return max(0, min(5, s)), note


def dim_moat(f):
    """竞争壁垒（10 分）：毛利率水平 + 与 ROE 组合。真正护城河要行业格局数据，这里只做代理。"""
    if not f or f.get("gm") is None:
        return 3, "毛利率缺失→中性 3（代理维度）"
    gm, roe = f["gm"], (f.get("roe_annual") or 0)
    if gm >= 45 and roe >= 12:
        s, note = 5, f"毛利率 {gm:.1f}% 且 ROE 高（定价权代理）"
    elif gm >= 35:
        s, note = 4, f"毛利率 {gm:.1f}%（高于制造业中位）"
    elif gm >= 22:
        s, note = 3, f"毛利率 {gm:.1f}%（行业中位）"
    elif gm >= 12:
        s, note = 2, f"毛利率 {gm:.1f}%（偏低，易被压价）"
    else:
        s, note = 1, f"毛利率 {gm:.1f}%（低毛利，靠规模）"
    return s, note + "｜代理指标，非格局结论"


def dim_return(f):
    """股东回报（5 分）：股息率。免费源常常为空 → 记 2（低于中性，不白送分）。"""
    div = (f or {}).get("div")
    if div is None:
        return 2, "股息率缺失→2（不给中性 3，避免无分红票白拿分）"
    if div >= 4:
        return 5, f"股息率 {div:.1f}%"
    if div >= 2.5:
        return 4, f"股息率 {div:.1f}%"
    if div >= 1:
        return 3, f"股息率 {div:.1f}%"
    return 1, f"股息率 {div:.1f}%（<1%）"


def dim_catalyst(q, bars):
    """近期催化（10 分）：量比 + 换手 + 距 60 日高点。是"异动"代理，不是事件日历。"""
    score, why = 0, []
    vr = _num(q.get("vol_ratio"))
    to = _num(q.get("turnover"))
    closes = [b["c"] for b in (bars or [])[-60:] if b.get("c")]
    hi = max(closes) if closes else None
    price = _num(q.get("price"))
    if vr is not None:
        if vr >= 2.0:
            score += 2; why.append(f"量比 {vr:.2f}（放量）")
        elif vr >= 1.3:
            score += 1; why.append(f"量比 {vr:.2f}")
        elif vr < 0.6:
            score -= 1; why.append(f"量比 {vr:.2f}（清淡）")
    if price and hi:
        gap = (hi - price) / hi
        if gap <= 0.02:
            score += 2; why.append("贴近 60 日高点")
        elif gap <= 0.06:
            score += 1; why.append(f"距 60 日高点 {gap*100:.0f}%")
        elif gap >= 0.35:
            score -= 1; why.append(f"距 60 日高点 -{gap*100:.0f}%（深跌）")
    if to is not None and to >= 15:
        score -= 1; why.append(f"换手 {to:.0f}%（过热）")
    s = max(0, min(5, 2 + score))
    return s, ("；".join(why) or "无异动") + "｜量价代理"


def crowd_of(q, turn_pcts):
    """拥挤度乘数：换手 ≥20%（绝对）或池内换手分位 >85% → high(0.70)；>60% → mid；否则 low(1.10)。

    绝对阈值是 P1-9 加的兜底：分位只在池内 150 只里算，样本小、边界会漂，
    同一只票今天第 1 名、明天第 20 名可能差一档乘数。换手过 20% 本身就已经是拥挤，
    不该因为"池里还有更疯的"而被判成不拥挤。
    """
    to = _num(q.get("turnover"))
    if to is None:
        return "mid"
    if to >= 20:
        return "high"
    if not turn_pcts:
        return "mid"
    pct = bisect.bisect_left(turn_pcts, to) / len(turn_pcts)
    if pct >= 0.85:
        return "high"
    if pct >= 0.60:
        return "mid"
    return "low"


def veto_flags_of(q, f, bars):
    """只做数据能证实的否决；其余 9 条没数据就不假装检查。

    2026-12-22 移除了原来的 price_crash（"40 日内腰斩"→ 一票否决）：
    免费 K 线是**不复权**的，除权除息会造成台阶式跳空，被误判成闪崩。
    实测误杀：信立泰（40 周峰 65.85 → 27.06）、中国巨石（73.79 → 27.23）、
    中信证券也漂过一次 —— 三只都不是真闪崩，只是除权/长周期回撤。
    现在改成 `drawdown_of()` 输出**参考值**给页面看，不再参与否决。
    """
    flags = {}
    to, chg = _num(q.get("turnover")), _num(q.get("pct"))
    if to is not None and to >= 25 and chg is not None and chg >= 7:
        flags["crowd_extreme"] = True                  # 换手>25% 且当日大涨：筹码换手极端
    if f:
        if (f.get("cfps") is not None and f["cfps"] < 0
                and f.get("profit") is not None and f["profit"] < 0):
            flags["cashburn"] = True
    return flags


def drawdown_of(bars, weeks=40):
    """近 N 周最大回撤（参考值，不做否决）。不复权，除权会让它偏大 —— 页面上写明。"""
    closes = [b["c"] for b in (bars or [])[-weeks:] if b.get("c")]
    if len(closes) < 8 or not closes[-1]:
        return None
    peak = max(closes)
    if not peak:
        return None
    return round((1 - closes[-1] / peak) * 100, 1)


# ── 单只打分 ────────────────────────────────────────────────────────
def score_one(item, quote, fund, bars, peer_pct=None, turn_pcts=None, stage="week",
              cand_base=None, total_min=None):
    code = str(item.get("code"))
    industry = (fund or {}).get("board") or item.get("industry") or ""
    price = _num(quote.get("price"))
    pe, pb = _num(quote.get("pe")), _num(quote.get("pb"))

    ev = valuation.judge(price=price, pe=pe, pb=pb, industry=industry, bars=bars,
                         peer_pct=peer_pct, peer_label=industry)
    q_s, q_note = dim_quality(fund)
    dm_s, dm_note = dim_demand(fund)
    mo_s, mo_note = dim_moat(fund)
    rt_s, rt_note = dim_return(fund)
    ca_s, ca_note = dim_catalyst(quote, bars)

    dims = dict(NEUTRAL_DIMS)
    dims.update({"quality": q_s, "demand": dm_s, "moat": mo_s,
                 "valuation": ev["score"], "return": rt_s, "catalyst": ca_s})

    # 完整度分级（2026-12-22 审核 P1-4 收紧）：
    #   原来只要"财务三项 + 估值不缺失"就给 A，结果 92% 都是 A —— A 失去了区分度。
    #   估值的可信度差一层：同行业 PE 中位数（peer）是硬数据，只有自家历史价格分位（price）是软证据，
    #   拿不到历史 PE 序列时价格分位不等于"便宜"。所以：
    #   A = 财务三项齐 + 估值有 peer 基  → 敢按 A 的仓位口径走
    #   B = 财务至少一项 + 估值能算     → 只能小仓试
    #   C = 财务或估值断档             → 只观察
    have = sum(1 for k in ("roe_annual", "ystz", "gm") if fund and fund.get(k) is not None)
    basis = ev.get("basis")
    if have >= 3 and basis == "peer":
        conf = "A"
    elif have >= 1 and basis in ("peer", "price"):
        conf = "B"
    else:
        conf = "C"

    thesis = auto_thesis(code, item, fund, ev, dims, quote)
    flags = veto_flags_of(quote, fund, bars)
    res = scorecard.judge(dims, crowd=crowd_of(quote, turn_pcts), style=None,
                          thesis_ok=True, confidence_level=conf, veto_flags=flags,
                          weights=AUTO_WEIGHTS, must=AUTO_MUST,
                          cand_base=cand_base, total_min=total_min,
                          core_downgrade=("估值只有价格分位（位置 ≠ 便宜），不足以单独支撑核心档"
                                          if ev["basis"] == "price" else None))
    # tier 只认五闸全过（scorecard.judge 已经判好）。
    # 绝不能按 base 兜底成 candidate：base≥70 但总闸/位置闸不过是"分高但不可买"，
    # 硬塞 candidate 等于把未过闸说成过闸（2026-12-22 实际踩到：002583 base 74.7 却没过总分闸被塞进候选）。
    tier = res["tier"]
    # 9 维对照分（2026-12-22 审核 P1-5）：设计口径是 9 维，自动模式只测得出 6 维，
    # 缺的政策/供给/社会结构按中性 3 分补，用原 9 维权重算一遍，给用户一个"口径差多少"的数。
    # 只做展示，不参与分档 —— 补的是中性值，不是证据。
    _W9 = scorecard.WEIGHTS
    _d9 = {k: float(dims.get(k) or 0) for k in AUTO_WEIGHTS}
    for k in _W9:
        if k not in _d9:
            _d9[k] = 3.0
    base9 = round(100 * sum(_W9[k] * _d9[k] / 5 for k in _W9) / sum(_W9.values()), 1)
    return {
        "code": code, "name": item.get("name") or quote.get("name"),
        "industry": industry, "stage": stage,
        "dims": dims, "base": res["base"], "total": res["total"], "base9": base9,
        "confidence": res["confidence"], "tier": tier,
        "gates": res["gates"], "verdict": res["verdict"], "reasons": res["reasons"],
        "core_downgraded": res.get("core_downgraded"),
        "vetoes": flags, "drawdown": drawdown_of(bars),
        "veto_hits": res.get("veto_hits") or [],
        "veto_unchecked": list(UNCHECKED_VETOES),
        "valuation_basis": ev["basis"], "valuation_detail": ev["detail"],
        "crowd": res["crowd"],
        "notes": {"quality": q_note, "demand": dm_note, "moat": mo_note,
                  "return": rt_note, "catalyst": ca_note, "valuation": ev["detail"],
                  "policy": "无数据源，恒中性 3", "supply": "无数据源，恒中性 3",
                  "society": "无数据源，恒中性 2"},
        "thesis": thesis,
        "quote": {"price": price, "pe": pe, "pb": pb,
                  "turnover": _num(quote.get("turnover")),
                  "amount": _num(quote.get("amount")),
                  "total_cap": _num(quote.get("total_cap"))},
        "fund": {k: (fund or {}).get(k) for k in
                 ("roe", "roe_annual", "ystz", "sjltz", "gm", "cfps", "div", "report_date")},
    }


def auto_thesis(code, item, fund, ev, dims, quote):
    """自动生成四段论据：只写数据事实 + 可证伪条件，不编故事。"""
    f = fund or {}
    name = item.get("name") or code
    roe = f.get("roe_annual")
    gm, y, np_ = f.get("gm"), f.get("ystz"), f.get("sjltz")
    facts = []
    if roe is not None:
        facts.append(f"ROE 年化 {roe:.1f}%")
    if y is not None:
        facts.append(f"营收 {y:+.1f}%")
    if np_ is not None:
        facts.append(f"净利 {np_:+.0f}%")
    if gm is not None:
        facts.append(f"毛利率 {gm:.1f}%")
    if ev.get("pct") is not None:
        facts.append(f"估值{valuation.BASIS_LABEL.get(ev['basis'], '')} {ev['pct']*100:.0f}%")
    claim = (f"{name}：" + "、".join(facts) +
             f"；自动分 {sum(AUTO_WEIGHTS[k]*dims[k]/5 for k in AUTO_WEIGHTS):.0f}") if facts \
        else f"{name}：财务数据缺失，仅按量价打分"

    why_wrong = ("财报为最近一期累计口径，年化 ROE 有季节性；"
                 "若下季单季转负，质量分会明显回落；价格分位不等于估值分位")
    kill_when = ("下一期 ROE 年化环比下滑 >3pct，或毛利率跌破 "
                 f"{max(0, (gm or 15) - 6):.0f}%，或营收同比转负")
    kill_by = (f.get("report_date") or "") and (
        datetime.date.fromisoformat(f["report_date"]) + datetime.timedelta(days=110)).isoformat() or (
        datetime.date.today() + datetime.timedelta(days=90)).isoformat()
    return {"claim": claim, "why_wrong": why_wrong, "kill_when": kill_when, "kill_by": kill_by}


# ── 全池跑一遍 ──────────────────────────────────────────────────────
def run(doc=None, top=10, save=True, force=False, limit=None):
    doc = doc or pool.load_file()
    items = [it for it in (doc.get("items") or [])
             if str(it.get("status") or "active") == "active" and pool.is_main_board(str(it.get("code")))]
    if limit:
        items = items[:limit]
    codes = [str(it["code"]) for it in items]
    if not codes:
        return {"error": "池内没有可评分的 active 主板票"}

    print(f"[autoscore] 评分 {len(codes)} 只：拉行情/财务/周线 …")
    quotes = data.fetch_quotes([_sym(c) for c in codes])
    funds = fetch_fundamentals(codes, force=force)

    # 池内同业估值对照（≥4 只才算，否则退回价格分位）
    by_board = {}
    for c in codes:
        b = (funds.get(c) or {}).get("board")
        m, v = valuation.pick_metric(_num((quotes.get(_sym(c)) or {}).get("pe")),
                                     _num((quotes.get(_sym(c)) or {}).get("pb")), b or "")
        if b and v:
            by_board.setdefault(b, []).append(v)

    turn_pcts = sorted(t for t in (_num(q.get("turnover")) for q in quotes.values()) if t)
    cfg = _cfg()                                   # cand_base / total_min 可被 review 规则覆盖
    rows = []
    for it in items:
        code = str(it["code"])
        q = quotes.get(_sym(code))
        if not q:
            continue
        bars = []
        try:
            bars = data.fetch_kline(_sym(code), n=160, cache_dir=CACHE, ttl=KLINE_TTL, period="week")
        except Exception as exc:                   # noqa: BLE001
            print(f"[autoscore] {code} 周线取不到：{exc}")
        fund = funds.get(code)
        board = (fund or {}).get("board")
        peer_pct = None
        if board and len(by_board.get(board, [])) >= 4:
            m, v = valuation.pick_metric(_num(q.get("pe")), _num(q.get("pb")), board)
            if v:
                peer_pct = valuation.percentile_of(v, by_board[board])
        rows.append(score_one(it, q, fund, bars, peer_pct=peer_pct, turn_pcts=turn_pcts,
                              cand_base=cfg["cand_base"], total_min=cfg["total_min"]))

    rows.sort(key=lambda r: (-r["total"], -r["base"]))
    ranked = []
    for i, r in enumerate(rows, 1):
        r["rank"] = i
        ranked.append(r)

    # 落盘：score 写回 universe.json（保留 history，双写 DB）
    # 注意 status 不动：status 表示"还在不在池里做扫描"，不是分数高低。
    # 第一版曾把未过闸的票改成 watch，结果池内可扫描从 150 掉到 5 —— 已修正。
    if save:
        for r in ranked:
            it = pool.find(doc, r["code"])
            if not it:
                continue
            r["tier"] = r["tier"] or ""            # 未过闸就是未入档，不硬塞 candidate
            upd = {
                "code": r["code"], "name": r["name"], "industry": r["industry"],
                "tier": r["tier"],
                "base": r["base"], "confidence": r["confidence"],
                "dims": r["dims"], "crowd": r["crowd"], "style": "off",
                "vetoes": r["vetoes"], "thesis": r["thesis"],
                "valuation_basis": r["valuation_basis"],
                "scored_at": datetime.date.today().isoformat(),
                "note": "auto:" + AUTO_NOTE,
            }
            # 总市值（亿元）：归因按市值分档选基准要用（attribution._caps 读它）。
            # 只在真取到时写 —— 行情偶发缺市值时不能把上一次的值擦成 None。
            cap = (r.get("quote") or {}).get("total_cap")
            if cap is not None:
                upd["total_cap"] = cap
            pool.upsert(doc, upd, note="autoscore")
            try:
                db_mod.put_thesis(r["code"], r["thesis"])
            except Exception:                      # noqa: BLE001
                pass                               # thesis 落库失败不影响评分
        pool.save_file(doc, reason="autoscore")
        slot = os.path.join(BASE, "out", "autoscore.json")
        os.makedirs(os.path.dirname(slot), exist_ok=True)
        with open(slot, "w", encoding="utf-8") as fp:
            json.dump({"generated_at": time.strftime("%Y-%m-%d %H:%M"),
                       "note": AUTO_NOTE, "rows": ranked,
                       "veto_unchecked": list(UNCHECKED_VETOES),
                       "thresholds": {"cand_base": cfg["cand_base"],
                                      "total_min": cfg["total_min"],
                                      "sensitivity": _sensitivity(ranked, cfg["cand_base"], cfg["total_min"])}},
                      fp, ensure_ascii=False, indent=2)

    core = [r for r in ranked if r["tier"] == "core"]
    cand = [r for r in ranked if r["tier"] == "candidate"]
    # 入选口径（2026-12-22 用户定）：**过闸多少算多少**，不凑数、不截断。
    # `top` 只是给调用方拿一段排序快照，与"是否入选"无关。
    picks = [r["code"] for r in ranked if r["tier"] in ("core", "candidate")]
    return {
        "total": len(ranked), "core": len(core), "candidate": len(cand),
        "picks": picks, "picks_count": len(picks),
        "top": ranked[:top], "rows": ranked,
        "generated_at": time.strftime("%Y-%m-%d %H:%M"),
        "note": AUTO_NOTE,
        "veto_unchecked": list(UNCHECKED_VETOES),
        "bases": [r["base"] for r in ranked],
        "thresholds": {"cand_base": cfg["cand_base"], "total_min": cfg["total_min"],
                       "sensitivity": _sensitivity(ranked, cfg["cand_base"], cfg["total_min"])},
    }


def _sensitivity(rows, cand_base=None, total_min=None,
                 ks_t=(75, 72.5, 70, 67.5, 65, 60), ks_b=(75, 70, 67.5, 65, 60)):
    """闸线敏感性 + 瓶颈统计（2026-12-22 审核 P2-3）。

    只挪一条闸线、其余不动，看入选数怎么变：
      by_total：固定候选底分，扫总分闸；by_base：固定总分闸，扫候选底分。
    `fails` 是各闸失败只数，用来回答"为什么只有 N 只"——谁是真正的瓶颈。
    只作呈现，不参与分档。
    """
    cb = scorecard.CAND_BASE if cand_base is None else float(cand_base)
    tm = scorecard.TOTAL_MIN if total_min is None else float(total_min)

    def _cnt(b, t):
        n = 0
        for r in rows:
            gates = r.get("gates") or []
            # 只保留"其它闸都过"的票；base/total 两条由本次扫描的 b/t 替代
            rest_ok = all(g.get("ok") for g in gates if g.get("key") not in ("base", "total"))
            if rest_ok and (r.get("base") or 0) >= b and (r.get("total") or 0) >= t:
                n += 1
        return n

    fails = {}
    for k in ("must", "base", "total", "pos", "conf"):
        fails[k] = sum(1 for r in rows for g in (r.get("gates") or [])
                       if g.get("key") == k and not g.get("ok"))
    return {
        "n": len(rows),
        "by_total": [{"total_min": t, "picks": _cnt(cb, t)} for t in ks_t],
        "by_base": [{"cand_base": b, "picks": _cnt(b, tm)} for b in ks_b],
        "fails": fails,
    }


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--dry", action="store_true", help="只算不写")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true", help="财务缓存强制重取")
    args = ap.parse_args()

    if not args.run:
        ap.print_help()
        return
    res = run(top=args.top, save=not args.dry, force=args.force, limit=args.limit or None)
    if res.get("error"):
        print(res["error"]); return
    b = res["bases"]
    print(f"\n评 {res['total']} 只｜base 中位 {sorted(b)[len(b)//2]:.1f}｜最高 {max(b):.1f}｜最低 {min(b):.1f}"
          f"｜core {res['core']}｜candidate {res['candidate']}")
    print(f"{'排名':<4}{'代码':<8}{'名称':<10}{'base':>6}{'total':>7}  {'档':<10}{'置信':<5}估值档")
    for r in res["top"]:
        print(f"{r['rank']:<4}{r['code']:<8}{str(r['name'])[:8]:<10}{r['base']:>6.1f}{r['total']:>7.1f}  "
              f"{(r['tier'] or '—'):<10}{r['confidence']:<5}{r['valuation_basis']}")
    if not args.dry:
        print("\n已写回 universe.json（history 保留）")


if __name__ == "__main__":
    main()


