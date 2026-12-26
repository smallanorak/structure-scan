# -*- coding: utf-8 -*-
"""投机池：涨停 / 连板 / 情绪温度 + 「首板回踩低吸」候选。

**与主池彻底隔离**：不进 scorecard、不进 board 的可执行列、不进每日推荐推送。
主池回答"值不值得买"，这里回答"现在市场热不热、有没有能挂条件单的短线位置"。

为什么不做打板：打板的收益来自盘中 3–5 分钟的反应速度（分歧转一致那一刻），
本机是收盘后才跑，做不了；硬做等于把最危险的一段（连板）留给没盯盘的人。
所以这里只保留能**条件单化**的那一段：首板之后回踩不破 → 挂低吸，T+1 起算，3 日内了结。

三个已声明缺口（页面与接口都写出来，不藏）：
1. 题材共振：全市场没有行业数据源（只有池内 150 只有），池外标 unknown，需人工确认同题材是否 ≥3 只涨停；
2. 炸板率：要盘中逐笔，拿不到；用「昨日涨停股今日平均涨幅」代替情绪温度；
3. 连板高度：靠本模块每日留痕累加，留痕缺失的日子会低估（不拿日线去反推，反推会把除权日算错）。

数据源只有现有的两条：腾讯批量快照（qt.gtimg.cn）+ 日线（fetch_kline）。
"""

import datetime
import json
import os
import time

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "out")
HOT = os.path.join(OUT, "hot")
CACHE = os.path.join(BASE, ".cache")

LIMITS_KEEP = 120          # 涨停留痕保留天数（连板统计要用）
MAX_TRACK_DAYS = 3         # 低吸候选取"次日起 3 个交易日"内了结
CAND_MAX = 12              # 页面最多列多少只候选

# 候选硬条件（都是"投机池专用"，不动主池 config）
PRICE_MAX = 30.0           # 股价超过 30 元的票一手成本高，止损绝对值也大
FLOAT_CAP_MIN = 30.0       # 流通市值（亿）：太小易被操纵、易被问询
FLOAT_CAP_MAX = 150.0      # 太大拉不动
TURNOVER_MIN = 5.0         # 首板换手低于 5% 说明筹码没换手
TURNOVER_MAX = 15.0
AMOUNT_MIN = 1e8           # 成交额 1 亿
AMP60_MAX = 35.0           # 启动前 60 日振幅上限：上方没套牢盘才好拉

# 情绪温度档位（按主板每日涨停家数，经验值，非回测得出）
TEMP_BANDS = ((40, "冰点"), (70, "温和"), (100, "活跃"), (10 ** 6, "过热"))

# 可在 config.json 的 "hot" 段覆盖（键名即下面这些）。不放进主池参数，避免互相污染。
DEFAULTS = {
    "price_max": PRICE_MAX,
    "float_cap_min": FLOAT_CAP_MIN,
    "float_cap_max": FLOAT_CAP_MAX,
    "turnover_min": TURNOVER_MIN,
    "turnover_max": TURNOVER_MAX,
    "amount_min": AMOUNT_MIN,
    "amp60_max": AMP60_MAX,
    "cand_max": CAND_MAX,
    "hold_days": MAX_TRACK_DAYS,
    "push": 1,                 # 1=裁决变化时推一条；0=完全不推（页面照常显示）
}

LEVEL_CN = {"go": "可做", "wait": "只小仓试单/等回踩", "stop": "不做新仓"}


def _cfg():
    """取投机池参数：config.json 的 hot 段覆盖默认值。只认 DEFAULTS 里的键，
    写错的键直接忽略（不会像 12-22 那次 min_score 一样"写了不生效还显示在页面上"）。
    """
    cfg = dict(DEFAULTS)
    try:
        raw = _read(os.path.join(BASE, "config.json"), {}) or {}
        for k, v in (raw.get("hot") or {}).items():
            if k in cfg and isinstance(v, (int, float)):
                cfg[k] = v
    except Exception:                       # noqa: BLE001
        pass
    return cfg


def _read(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:                       # noqa: BLE001
        return {} if default is None else default


def _write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(obj, fp, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _today():
    return time.strftime("%Y-%m-%d")


def limit_prices(prev):
    """主板涨停/跌停价：交易所按四舍五入到分。ST 已在清单里排除（5% 档）。"""
    try:
        prev = float(prev)
    except (TypeError, ValueError):
        return None, None
    if prev <= 0:
        return None, None
    return round(prev * 1.1, 2), round(prev * 0.9, 2)


def board_codes():
    """沪深主板（排除创业板 / 科创板 / 北交所 / ST）——与主池口径一致。"""
    import data
    try:
        return data.load_universe(CACHE, include_star=False, include_chinext=False,
                                  include_bj=False, exclude_st=True)
    except Exception:                       # noqa: BLE001
        return []


def snapshot(batch_log=None):
    """收盘后扫一遍全主板，判定涨停 / 跌停，写当日留痕。

    返回 {date, limit_up:[...], limit_down_n, quotes_n, cost_sec}。
    一只票只算一次"涨停"：以收盘价 == 涨停价为准（尾盘炸板的不算涨停，这是刻意的口径）。
    """
    import data
    uni = board_codes()
    if not uni:
        return {"error": "全市场清单取不到（巨潮接口），无法扫描"}
    t0 = time.time()
    quotes = data.fetch_quotes([it["sym"] for it in uni])
    ups, downs, sealed = [], [], {}
    for it in uni:
        q = quotes.get(it["sym"]) or {}
        price, prev = q.get("price"), q.get("prev")
        up, down = limit_prices(prev)
        if not price or not prev:
            continue
        rec = {"code": it["code"], "name": it["name"], "price": price, "pct": q.get("pct"),
               "turnover": q.get("turnover"), "amount": q.get("amount"),
               "float_cap": q.get("float_cap"), "total_cap": q.get("total_cap"),
               "open": q.get("open"), "high": q.get("high"), "low": q.get("low"),
               "prev": prev}
        if up and price >= up - 0.005:
            # 封单额（元）：涨停时买一挂单 × 100 股/手 × 价格
            bid_vol = q.get("bid1_vol") or 0
            rec["seal"] = round(bid_vol * 100 * price, 0)
            sealed[it["code"]] = rec["seal"]
            ups.append(rec)
        elif down and price <= down + 0.005:
            downs.append(rec)

    doc = _read(os.path.join(HOT, "limits.json"), {"days": {}})
    d = _today()
    days = doc.setdefault("days", {})
    days[d] = {"limit_up": [r["code"] for r in ups],
               "limit_down": [r["code"] for r in downs],
               "quotes_n": len(quotes), "universe_n": len(uni),
               "stamp": time.strftime("%Y-%m-%d %H:%M")}
    for k in sorted(days)[:-LIMITS_KEEP]:
        days.pop(k, None)
    _write(os.path.join(HOT, "limits.json"), doc)

    res = {"date": d, "limit_up": ups, "limit_down_n": len(downs),
           "quotes_n": len(quotes), "universe_n": len(uni),
           "cost_sec": round(time.time() - t0, 1),
           "stamp": days[d]["stamp"]}
    if batch_log is not None:
        batch_log.append(res)
    return res


def _day_list(days, d):
    return set((days.get(d) or {}).get("limit_up") or [])


def streak_of(code, days, today=None):
    """连板数：从今天往前数连续出现在涨停名单里的天数。

    只用本模块留痕，缺日就停（低估而不是乱推）。1 = 首板。
    """
    today = today or _today()
    keys = sorted(k for k in days if k <= today)
    n = 0
    for k in reversed(keys):
        if code in _day_list(days, k):
            n += 1
        else:
            break
    return n


def emotion(ups=None, quotes=None):
    """情绪温度：涨停家数 / 跌停家数 / 最高连板 / 昨日涨停今日均涨。

    「昨日涨停股今日平均涨幅」是短线最有效的一个数：它衡量"昨天的钱今天有没有被接住"。
    这个数为负时，任何短线策略的期望都会塌掉 —— 页面把它放在最上面。
    """
    import data
    doc = _read(os.path.join(HOT, "limits.json"), {"days": {}})
    days = doc.get("days") or {}
    d = _today()
    today_list = days.get(d) or {}
    up_codes = today_list.get("limit_up") or []
    if ups is None:
        ups = [{"code": c} for c in up_codes]
    keys = sorted(k for k in days if k < d)
    prev_d = keys[-1] if keys else None
    prev_codes = list(_day_list(days, prev_d)) if prev_d else []

    # 昨日涨停股今日表现：要今日所有票的 pct → 只拉昨日那批（几十只，很快）
    prev_avg, prev_n = None, 0
    if prev_codes:
        uni = board_codes()
        sym_of = {it["code"]: it["sym"] for it in uni}
        syms = [sym_of[c] for c in prev_codes if c in sym_of]
        if syms:
            try:
                q = data.fetch_quotes(syms)
                pcts = []
                for c in prev_codes:
                    rec = q.get(sym_of.get(c) or "") or {}
                    if rec.get("pct") not in (None, ""):
                        pcts.append(float(rec["pct"]))
                if pcts:
                    prev_avg = round(sum(pcts) / len(pcts), 2)
                    prev_n = len(pcts)
            except Exception:               # noqa: BLE001
                prev_avg, prev_n = None, 0

    streaks = {c: streak_of(c, days, d) for c in up_codes}
    max_streak = max(streaks.values()) if streaks else 0
    n = len(up_codes)
    band = next((label for hi, label in TEMP_BANDS if n < hi), "过热")

    # 分数化温度：0–100，给页面一根条。权重是经验值：涨停家数占七成，昨日承接占三成
    score = min(70.0, n / 100 * 70)
    if prev_avg is not None:
        score += max(0.0, min(30.0, (prev_avg + 3) / 6 * 30))
    score = round(score, 1)
    if prev_avg is not None and prev_avg < -2:
        advice = "昨日涨停今天平均跌超 2%：接力断裂，任何短线都别开新仓"
    elif n < 40:
        advice = "涨停不足 40 家：冰点，没题材可炒，等"
    elif score >= 70:
        advice = "情绪偏热：只做首板回踩，不追连板"
    else:
        advice = "情绪中性：可做首板回踩低吸，单票 ≤10% 仓位"

    return {"date": d, "limit_up_n": n, "limit_down_n": len(today_list.get("limit_down") or []),
            "max_streak": max_streak, "streaks": streaks,
            "prev_date": prev_d, "prev_limit_n": len(prev_codes),
            "prev_avg_pct": prev_avg, "prev_sample": prev_n,
            "band": band, "score": score, "advice": advice,
            "stamp": (days.get(d) or {}).get("stamp")}


def amp60(bars):
    """启动前 60 日振幅（%）：(最高-最低)/最低。越大说明上方越乱。"""
    seg = bars[-61:-1] if len(bars) > 61 else bars[:-1]
    if len(seg) < 20:
        return None
    hi = max(b["h"] for b in seg)
    lo = min(b["l"] for b in seg)
    if lo <= 0:
        return None
    return round((hi - lo) / lo * 100, 1)


def vol_ratio(bars):
    """今日量 / 前 5 日均量。"""
    if len(bars) < 7:
        return None
    prev = [b["v"] for b in bars[-6:-1]]
    avg = sum(prev) / len(prev)
    if avg <= 0:
        return None
    return round(bars[-1]["v"] / avg, 2)


def candidates(ups, streaks, limit_k=None):
    """从今日涨停里挑「能条件单化」的那几只。

    硬条件过不了的直接标淘汰原因（页面可展开看），不静默丢弃 ——
    否则使用者会以为"系统没看见"，实际上是"系统看见了但判它不合格"。
    阈值全部走 _cfg()（config.json 的 hot 段可覆盖）。
    """
    import data
    c = _cfg()
    limit_k = limit_k or int(c["cand_max"])
    uni = {it["code"]: it for it in board_codes()}
    rows, rejected = [], []
    for r in ups:
        code = str(r["code"])
        reasons = []
        if r.get("price") and r["price"] > c["price_max"]:
            reasons.append(f"股价 {r['price']} > {c['price_max']}")
        cap = r.get("float_cap") or 0
        if cap and not (c["float_cap_min"] <= cap <= c["float_cap_max"]):
            reasons.append(f"流通市值 {cap:.0f} 亿不在 {c['float_cap_min']:.0f}–{c['float_cap_max']:.0f} 亿")
        to = r.get("turnover") or 0
        if to and not (c["turnover_min"] <= to <= c["turnover_max"]):
            reasons.append(f"换手 {to:.1f}% 不在 {c['turnover_min']:.0f}–{c['turnover_max']:.0f}%")
        amt = r.get("amount") or 0
        if amt and amt < c["amount_min"]:
            reasons.append(f"成交额 {amt / 1e8:.2f} 亿 < {c['amount_min'] / 1e8:.0f} 亿")
        st = streaks.get(code, 1)
        if st > 1:
            reasons.append(f"已 {st} 连板（连板不追，这是纪律不是判断）")
        if reasons:
            rejected.append({"code": code, "name": r.get("name"), "why": "；".join(reasons)})
            continue

        sym = (uni.get(code) or {}).get("sym") or ("sh" if code[0] == "6" else "sz") + code
        try:
            bars = data.fetch_kline(sym, n=90, cache_dir=CACHE, ttl=data.session_ttl("day"))
        except Exception:                   # noqa: BLE001
            bars = []
        amp = amp60(bars)
        vr = vol_ratio(bars)
        if amp is not None and amp > c["amp60_max"]:
            rejected.append({"code": code, "name": r.get("name"),
                             "why": f"启动前 60 日振幅 {amp}% > {c['amp60_max']:.0f}%（上方套牢盘重）"})
            continue

        o = r.get("open") or r["price"]
        px = r["price"]
        mid = (o + px) / 2                   # 涨停日实体中位
        buy_low = round(mid * 0.95, 2)       # 回踩 5%
        buy_high = round(mid * 0.97, 2)      # 回踩 3%
        low = r.get("low") or px
        rows.append({
            "code": code, "name": r.get("name"), "price": px,
            "open": o, "low": low, "close": px,
            "pct": r.get("pct"), "turnover": to, "amount": amt,
            "float_cap": cap, "seal": r.get("seal"),
            "streak": st, "amp60": amp, "vol_ratio": vr,
            "buy_low": buy_low, "buy_high": buy_high,
            # 止损锚在"涨停日最低价下方"，但离买区上沿最多 -7%：
            # 有的票涨停日最低价离实体中位很远，直接用它会把止损放宽到 -12%，那就不是短线了
            "stop": round(max(low * 0.98, buy_high * 0.93), 2),
            "target": round(px * 1.10, 2),
            "thematic": "unknown",           # 全市场无行业源；池内票在下面补
            "hold_days": int(c["hold_days"]),
        })

    # 池内 150 只有行业字段：能给的题材共振就给它（其余照实写 unknown）
    try:
        doc = _read(os.path.join(BASE, "universe.json"), {"items": []})
        ind = {str(i.get("code")): i.get("industry") for i in doc.get("items") or []}
        ind_n = {}
        for code_ in [r["code"] for r in rows]:
            if ind.get(code_):
                ind_n[ind[code_]] = ind_n.get(ind[code_], 0) + 1
        for r in rows:
            i = ind.get(r["code"])
            if i:
                r["thematic"] = i
                r["thematic_n"] = ind_n.get(i, 1)
    except Exception:                       # noqa: BLE001
        pass

    rows.sort(key=lambda x: (-(x.get("seal") or 0), x["code"]))
    return rows[:limit_k], rejected


def billboard(date=None, back_days=7):
    """龙虎榜（P2）：净买额、上榜原因、上榜后 1/2/5 日涨幅。

    接口是东财 datacenter-web（实测可用，2026-12-18 返回 83 条）。
    **关键坑：filter 里的单引号不能 URL 编码**（`'2026-12-18'` 原样写），
    编码成 %27 会返回 `success:false / 返回数据为空`，看起来像接口挂了。

    用途有两层：
    1. 候选票当天有没有上榜、净买多少（游资进场的公开证据）；
    2. `d1`（上榜后次日涨幅）全体平均 —— 这是"资金接力还在不在"的硬证据，
       比涨停家数更贴近短线实际盈亏。
    """
    import urllib.parse
    import urllib.request

    def _get(d):
        cols = ("SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_DATE,BILLBOARD_NET_AMT,"
                "BILLBOARD_BUY_AMT,BILLBOARD_SELL_AMT,EXPLANATION,EXPLAIN,"
                "CHANGE_RATE,D1_CLOSE_ADJCHRATE,D2_CLOSE_ADJCHRATE,D5_CLOSE_ADJCHRATE")
        url = ("https://datacenter-web.eastmoney.com/api/data/v1/get"
               "?reportName=RPT_DAILYBILLBOARD_DETAILSNEW&columns=" + cols
               + f"&filter=(TRADE_DATE='{d}')&pageNumber=1&pageSize=500"
               "&sortColumns=BILLBOARD_NET_AMT&sortTypes=-1&source=WEB&client=WEB")
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"})
        return json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8"))

    def _cand_dates():
        d0 = date or _today()
        base = datetime.date(*(int(x) for x in d0.split("-")))
        return [(base - datetime.timedelta(days=i)).isoformat() for i in range(back_days)]

    cache_fp = os.path.join(HOT, "billboard.json")
    cache = _read(cache_fp, {})
    if date and date in cache:
        return cache[date]

    out = {"date": None, "n": 0, "rows": [], "avg_d1": None, "avg_d5": None,
           "net_pos_n": 0, "error": None}
    for d in _cand_dates():
        try:
            j = _get(d)
        except Exception as exc:                    # noqa: BLE001
            out["error"] = f"龙虎榜接口失败：{str(exc)[:60]}"
            continue
        rows = ((j.get("result") or {}).get("data") or []) if j.get("success") is not False else []
        if not rows:
            continue
        out["date"] = d
        out["n"] = len(rows)
        # 东财是"一张榜一行"，同一只票因为多个上榜原因会出现 3 次（实测 002642 有三行）。
        # 按代码去重，保留净买额最大的那条（查询已按净买降序），把原因拼起来。
        seen = {}
        for r in rows:
            code = str(r.get("SECURITY_CODE") or "")
            item = {
                "code": code, "name": r.get("SECURITY_NAME_ABBR"),
                "net": r.get("BILLBOARD_NET_AMT"), "buy": r.get("BILLBOARD_BUY_AMT"),
                "sell": r.get("BILLBOARD_SELL_AMT"), "pct": r.get("CHANGE_RATE"),
                "reason": r.get("EXPLANATION") or r.get("EXPLAIN"),
                "d1": r.get("D1_CLOSE_ADJCHRATE"), "d2": r.get("D2_CLOSE_ADJCHRATE"),
                "d5": r.get("D5_CLOSE_ADJCHRATE"),
            }
            old = seen.get(code)
            if old:
                rs = [x for x in (old.get("reason") or "").split("；") if x]
                if item["reason"] and item["reason"] not in rs:
                    old["reason"] = "；".join(rs + [item["reason"]])[:80]
                continue
            seen[code] = item
        out["rows"] = list(seen.values())
        out["n_codes"] = len(seen)
        out["net_pos_n"] = sum(1 for x in out["rows"] if (x["net"] or 0) > 0)
        d1 = [x["d1"] for x in out["rows"] if x["d1"] is not None]
        d5 = [x["d5"] for x in out["rows"] if x["d5"] is not None]
        out["avg_d1"] = round(sum(d1) / len(d1), 2) if d1 else None
        out["avg_d5"] = round(sum(d5) / len(d5), 2) if d5 else None
        out["sample_d1"] = len(d1)
        # 当日榜的"次日涨幅"必然还没发生（今天的榜，明天才有 D1）。
        # 所以额外往前找一个**已经有次日数据**的榜日，作为"资金接力还在不在"的证据。
        out["prev_stat"] = None
        base = datetime.date(*(int(x) for x in d.split("-")))
        for i in range(1, 8):
            pd = (base - datetime.timedelta(days=i)).isoformat()
            try:
                pj = _get(pd)
            except Exception:                       # noqa: BLE001
                continue
            prow = ((pj.get("result") or {}).get("data") or []) if pj.get("success") is not False else []
            pd1 = [r.get("D1_CLOSE_ADJCHRATE") for r in prow if r.get("D1_CLOSE_ADJCHRATE") is not None]
            if not pd1:
                continue
            pd5 = [r.get("D5_CLOSE_ADJCHRATE") for r in prow if r.get("D5_CLOSE_ADJCHRATE") is not None]
            out["prev_stat"] = {
                "date": pd, "n": len(prow), "sample": len(pd1),
                "avg_d1": round(sum(pd1) / len(pd1), 2),
                "avg_d5": round(sum(pd5) / len(pd5), 2) if pd5 else None,
            }
            break
        cache[d] = out
        for k in sorted(cache)[:-30]:
            cache.pop(k, None)
        _write(cache_fp, cache)
        return out
    if not out["error"]:
        out["error"] = "最近 7 天没有龙虎榜数据（可能都是非交易日）"
    return out


def _picks_path():
    return os.path.join(HOT, "picks.json")


def _push_state_path():
    return os.path.join(HOT, "push_state.json")


def save_picks(rows, date=None):
    """把当日候选留痕，供前向跟踪。同一日重跑覆盖。"""
    d = date or _today()
    doc = _read(_picks_path(), {"days": {}})
    days = doc.setdefault("days", {})
    days[d] = [{k: v for k, v in r.items()} for r in rows]
    for k in sorted(days)[:-LIMITS_KEEP]:
        days.pop(k, None)
    _write(_picks_path(), doc)
    return days[d]


def track(days=60):
    """前向跟踪：已经走完窗口的候选，实际能不能买、赚没赚。

    只认"次日到 3 个交易日内最低价触及买入区间"才算成交（保守：先触买区还是先破止损
    无法从日线区分，所以**触过止损一律记亏损**，宁可低估）。
    """
    import data
    doc = _read(_picks_path(), {"days": {}})
    picks = doc.get("days") or {}
    today = _today()
    done, pending = [], []
    for d in sorted(picks):
        for r in picks[d]:
            sym = ("sh" if str(r["code"])[0] == "6" else "sz") + str(r["code"])
            try:
                bars = data.fetch_kline(sym, n=120, cache_dir=CACHE, ttl=86400)
            except Exception:               # noqa: BLE001
                continue
            idx = next((i for i, b in enumerate(bars) if b["d"] == d), None)
            if idx is None or idx + 1 >= len(bars):
                pending.append({"date": d, "code": r["code"], "name": r.get("name")})
                continue
            fwd = bars[idx + 1: idx + 1 + MAX_TRACK_DAYS]
            if len(fwd) < MAX_TRACK_DAYS and (datetime.date.today() - datetime.date(
                    *(int(x) for x in d.split("-")))).days < 6:
                pending.append({"date": d, "code": r["code"], "name": r.get("name")})
                continue
            buy_low, buy_high = r.get("buy_low"), r.get("buy_high")
            fill = None
            for b in fwd:
                if buy_high and b["l"] <= buy_high and b["h"] >= (buy_low or buy_high):
                    fill = buy_high          # 保守：按区间上沿成交
                    break
            if fill is None:
                done.append({"date": d, "code": r["code"], "name": r.get("name"),
                             "result": "未触发", "pnl": 0.0})
                continue
            hit_stop = any(b["l"] <= (r.get("stop") or 0) for b in fwd)
            last = fwd[-1]["c"]
            pnl = ((r.get("stop") or fill) / fill - 1) * 100 if hit_stop else (last / fill - 1) * 100
            done.append({"date": d, "code": r["code"], "name": r.get("name"),
                         "result": "止损" if hit_stop else "到期",
                         "fill": fill, "pnl": round(pnl, 2)})

    closed = [x for x in done if x["result"] != "未触发"]
    wins = [x for x in closed if x["pnl"] > 0]
    return {
        "n": len(done), "closed_n": len(closed), "pending_n": len(pending),
        "win_rate": round(len(wins) / len(closed) * 100, 1) if closed else None,
        "avg_pnl": round(sum(x["pnl"] for x in closed) / len(closed), 2) if closed else None,
        "trigger_rate": (round((len(closed) / len(done)) * 100, 1) if done else None),
        "rows": done[-40:], "pending": pending[-20:],
        "note": "触过止损一律记亏（日线分不清先触买区还是先破止损，宁可低估）",
    }


def _verdict(emo, bb):
    """一句话裁决：今天到底该不该动。优先级从硬到软。

    为什么把龙虎榜次日表现排在涨停家数前面：涨停家数是"今天热不热"，
    上榜票次日均涨是"昨天进场的人今天赚没赚"—— 后者才决定接力还能不能继续。
    """
    ps = (bb or {}).get("prev_stat") or {}
    d1 = ps.get("avg_d1")
    if d1 is not None and d1 <= -2:
        return {"level": "stop",
                "text": f"不做新仓：{ps.get('date')} 那批龙虎榜票次日平均 {d1}%（样本 {ps.get('sample')}），"
                        f"接力已断。空仓等情绪回暖。"}
    prev_avg = emo.get("prev_avg_pct")
    if prev_avg is not None and prev_avg <= -2:
        return {"level": "stop",
                "text": f"不做新仓：昨日涨停股今天平均 {prev_avg}%，昨天的钱没被接住。"}
    if emo.get("limit_up_n", 0) < 40:
        return {"level": "wait",
                "text": f"可小仓试单：涨停 {emo.get('limit_up_n')} 家（冰点），"
                        f"只做候选里回踩到买区的，单票 ≤10%。"}
    if d1 is not None and d1 >= 1:
        return {"level": "go",
                "text": f"可做：上榜票次日平均 {d1}%（样本 {ps.get('sample')}），接力还在，"
                        f"按买区挂条件单，不追涨停。"}
    return {"level": "wait", "text": "情绪中性：只做候选回踩，不追高、不上连板。"}


def _strip_lead(text):
    """裁决正文自带"不做新仓：/可做："前缀，与"理由"那行重复，去掉一层。"""
    import re
    return re.sub(r"^(不做新仓|可做|可小仓试单|情绪中性)[：:]\s*", "", (text or "").strip())


def push_text(out):
    """投机池推送正文：只讲**方向有没有变**，候选明细一律不列。

    为什么不列明细：投机池的单票看错概率本来就高，推到手机上很容易被当成"推荐名单"去照单买；
    方向（今天该不该做）才是能改变行为的那条信息，其余留在页面自己看。
    """
    import notify

    v = out.get("verdict") or {}
    emo = out.get("emotion") or {}
    bb = out.get("billboard") or {}
    ps = bb.get("prev_stat") or {}
    st = _read(_push_state_path(), {}) or {}
    prev, prev_stamp = st.get("level"), st.get("stamp")
    level = v.get("level") or "wait"
    sep = "─" * 18

    if prev_stamp and prev and prev != level:
        change = f"{LEVEL_CN.get(prev, prev)} → {LEVEL_CN.get(level, level)}（上次 {prev_stamp}）"
    elif prev_stamp and prev == level:
        change = f"仍是{LEVEL_CN.get(level, level)}（{prev_stamp} 已推过，本次为首次留痕修正）"
    else:
        change = f"首次建立基线：{LEVEL_CN.get(level, level)}"

    lines = ["结构选股台 · 投机池裁决",
             notify.stamp(out.get("generated_at")), sep,
             f"裁决　{change}",
             f"理由　{_strip_lead(v.get('text'))}"]
    if emo:
        lines.append(f"温度　涨停 {emo.get('limit_up_n')} · 跌停 {emo.get('limit_down_n')} · "
                     f"最高连板 {emo.get('max_streak')} · 温度 {emo.get('score')}/100")
    if ps.get("avg_d1") is not None:
        lines.append(f"接力　{ps.get('date')} 上榜票次日均涨 {ps.get('avg_d1')}%"
                     f"（样本 {ps.get('sample')}）")
    n = len(out.get("candidates") or [])
    lines.append(f"候选　{n} 只（明细不推，面板 /hot 看）" if n else "候选　0 只（今天没有能挂条件单的位置）")
    lines.append(sep)
    lines.append("只推方向变化，不推名单；投机仓单票 ≤10%、总仓 ≤20%。")
    lines.append("以上为技术结构分析，不构成投资建议。")
    return "\n".join(lines)


def push_verdict(out, force=False):
    """裁决与上次不同才推。返回 {"sent":bool, "level":.., "why":..}。

    去重口径：
      - 上次推过同一个 level → 不推（"内容无变化就不推送"，与主池同一条纪律）；
      - 同一天手动点了好几次扫描 → level 没变就不推，变了才推；
      - 从没推过 → 推一条基线，否则"第一次收到消息"会变成永远收不到。
    """
    cfg = _cfg()
    level = (out.get("verdict") or {}).get("level") or "wait"
    path = _push_state_path()
    st = _read(path, {}) or {}
    if not force and not cfg.get("push", 1):
        res = {"sent": False, "level": level, "why": "已关闭投机池推送（config.hot.push=0）"}
        return res
    if st.get("level") == level and not force:
        return {"sent": False, "level": level,
                "why": f"与上次一致（{st.get('stamp')} {LEVEL_CN.get(level, level)}），不推"}
    text = push_text(out)
    try:
        import notify
        ok, info = notify.send(text)
    except Exception as exc:                    # noqa: BLE001
        return {"sent": False, "level": level, "why": f"推送失败：{str(exc)[:80]}"}
    if ok:
        _write(path, {"level": level, "stamp": notify.stamp(out.get("generated_at")),
                      "date": out.get("date") or _today(), "text": text})
    return {"sent": bool(ok), "level": level,
            "why": ("已推送" if ok else f"推送失败：{str(info)[:80]}")}


def run(force_emotion=False, push=True):
    """完整一轮：快照 → 情绪 → 候选 → 留痕 → 跟踪。收盘后调用。"""
    snap = snapshot()
    if snap.get("error"):
        return {"error": snap["error"]}
    emo = emotion(snap["limit_up"])
    streaks = emo.get("streaks") or {}
    rows, rejected = candidates(snap["limit_up"], streaks)
    # 龙虎榜：给候选标上"今天有没有上榜、净买多少"，并给出上榜票的次日表现
    try:
        bb = billboard(snap["date"])
        bb_idx = {r["code"]: r for r in (bb.get("rows") or [])}
        for r in rows:
            hit = bb_idx.get(r["code"])
            if hit:
                r["lhb"] = {"net": hit.get("net"), "reason": hit.get("reason")}
    except Exception as exc:                       # noqa: BLE001
        bb = {"error": f"龙虎榜未取到：{str(exc)[:60]}"}
    save_picks(rows)
    tr = track()
    out = {
        "date": snap["date"], "stamp": snap["stamp"],
        "verdict": _verdict(emo, bb),
        "emotion": emo, "candidates": rows, "rejected": rejected[:40],
        "rejected_n": len(rejected),
        "billboard": bb,
        "scan": {"quotes_n": snap["quotes_n"], "universe_n": snap["universe_n"],
                 "cost_sec": snap["cost_sec"]},
        "track": tr,
        "gaps": ["题材共振无全市场数据源（池外标 unknown，需人工确认同题材 ≥3 只涨停）",
                 "炸板率要盘中数据，拿不到；用「昨日涨停今日均涨」+「龙虎榜票次日均涨」代替",
                 "连板数靠每日留痕累加，留痕缺失的日子会低估"],
        "generated_at": time.strftime("%Y-%m-%d %H:%M"),
    }
    out["push"] = push_verdict(out) if push else {"sent": False, "why": "本次未推送（--no-push）"}
    _write(os.path.join(HOT, "latest.json"), out)
    return out


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--scan", action="store_true", help="现在就扫一遍")
    ap.add_argument("--no-push", action="store_true", help="扫描但不推送")
    ap.add_argument("--print", action="store_true")
    a = ap.parse_args()
    res = run(push=not a.no_push) if a.scan else _read(os.path.join(HOT, "latest.json"), {})
    if a.print or not res:
        print(json.dumps(res, ensure_ascii=False, indent=2)[:4000])
    else:
        emo = res.get("emotion") or {}
        print(f"[hot] {res.get('date')} 涨停 {emo.get('limit_up_n')} · 连板 {emo.get('max_streak')} · "
              f"候选 {len(res.get('candidates') or [])} 只")
        p = res.get("push") or {}
        if p:
            print(f"[hot] 推送：{'已发' if p.get('sent') else '未发'} · {p.get('why')}")


if __name__ == "__main__":
    main()
