# -*- coding: utf-8 -*-
"""主流程：全A快照 -> 一级硬筛 -> 日K结构 -> 三类买卖点 -> 评分 -> 报告。

用法：
  python run.py                     # 默认配置扫描
  python run.py --limit 200         # 限制深入计算只数（提速）
  python run.py --min-score 60      # 只保留 60 分以上
  python run.py --no-cache          # 强制刷新日K
"""
import argparse
import datetime
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import data
import levels as levels_mod
import notify as notify_mod
import plan as plan_mod
import pool as pool_mod
import report
import signals
import store


def _base_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


BASE = _base_dir()
RES = getattr(sys, "_MEIPASS", BASE)
OUT = os.path.join(BASE, "out")
CACHE = os.path.join(BASE, ".cache")

DEFAULT_CFG = {
    "price_min": 1.0,
    "price_max": 30.0,
    "min_amount": 1.2e8,
    "min_turnover": 0.8,
    "max_turnover": 25.0,
    "max_price_rise_7d": 35.0,
    "max_k_fetch": 0,
    "workers": 8,
    "min_score": 0,          # 0＝不按总分筛（实测评分与收益无正相关，见 理论漏洞审计.md）
    "top_n": 12,
    "include_bj": False,
    "include_star": False,
    "include_chinext": False,
    "exclude_types": ["一买"],   # 回测显示一买（底背驰）无优势，默认不推；清空即恢复
    "exclude_st": True,          # ST/*ST 一律不进池（5% 涨跌幅、退市风险，结构不同类）
    "webhook": "",
    # ── 选池层（L2，§5.1 / §13）──
    "pool_enabled": True,        # 关掉即回到"全市场"老行为（一键回滚）
    "pool_file": "universe.json",
    "min_amount_pool_core": 3.0e7,       # 池内 core：3000 万
    "min_amount_pool_candidate": 5.0e7,  # 池内 candidate：5000 万
}

# 三种级别（day 短线 / week 中线 / month 长线）：参数统一在 levels.py，勿在本文件另抄一份
LEVELS = levels_mod.LEVELS


def load_cfg():
    cfg = dict(DEFAULT_CFG)
    path = os.path.join(BASE, "config.json")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fp:
            cfg.update(json.load(fp))
    return cfg


def candle_check(bars, cfg, window=8, cap=35.0):
    """近 N 根涨幅过大不追（加速度过滤）。"""
    if len(bars) < window + 1:
        return True
    base = bars[-window - 1]["c"]
    if base <= 0:
        return True
    return (bars[-1]["c"] / base - 1) * 100 <= cap


def last_closed_bars(bars, period="day", now=None):
    """只保留**已收盘**的 K 线：结构判定不能用还在走的那根。

    文档要求买卖点落在已完成的走势上；用未收盘 bar 会让信号在盘中反复变。
    日线：15:00 前丢掉当天那根；周线：本周未走完（周五 15:00 前）丢掉本周那根；
    月线：当月未走完丢掉当月那根。
    """
    if not bars:
        return bars
    import calendar
    now = now or datetime.datetime.now()
    hm = now.hour * 60 + now.minute
    today = now.strftime("%Y%m%d")
    # 腾讯日线/分钟线是 '20261221' / '202612211500'，周线月线是 '2026-12-21'，统一去分隔符
    last = "".join(ch for ch in str(bars[-1]["d"]) if ch.isdigit())[:8]
    if len(last) != 8:
        return bars
    if period == "day":
        if last == today and hm < 15 * 60:
            return bars[:-1]
        return bars
    if period == "week":
        d = datetime.date(int(last[:4]), int(last[4:6]), int(last[6:8]))
        monday = now.date() - datetime.timedelta(days=now.weekday())
        week_open = datetime.datetime.combine(monday, datetime.time(9, 15))
        if now < week_open:                        # 周一开盘前，上周已收完
            return bars
        if d >= monday and not (now.weekday() == 4 and hm >= 15 * 60):
            return bars[:-1]
        return bars
    if period == "month":
        last_month = last[:6]
        if last_month == today[:6]:
            days = calendar.monthrange(now.year, now.month)[1]
            last_weekday = max(d for d in (datetime.date(now.year, now.month, days)
                                           - datetime.timedelta(days=i)
                                           for i in range(7)) if d.weekday() < 5)
            if now.date() < last_weekday or hm < 15 * 60:
                return bars[:-1]
        return bars
    return bars


def run(cfg, limit=None, min_score=None, use_cache=True, level="day", publish=True):
    t0 = time.time()
    lv = LEVELS.get(level, LEVELS["day"])
    cfg = {**cfg, **lv["overrides"]}
    os.makedirs(OUT, exist_ok=True)
    os.makedirs(CACHE, exist_ok=True)
    print(f"      级别：{lv['label']}")

    print("[1/4] 载入全A清单 …")
    uni = data.load_universe(CACHE, ttl=86400,
                             include_bj=cfg.get("include_bj", False),
                             include_star=cfg.get("include_star", False),
                             include_chinext=cfg.get("include_chinext", False),
                             exclude_st=bool(cfg.get("exclude_st", True)))
    print(f"      标的 {len(uni)} 只")

    # ── 选池层（L2）：先砍数量，再抓数据（§13.5 顺序不可颠倒）──
    pool_items, pool_mode, pool_size = {}, "off", 0
    pool_errors, pool_report = [], {"core": 0, "candidate": 0}
    if cfg.get("pool_enabled", True):
        try:
            doc = pool_mod.load_file(os.path.join(BASE, cfg.get("pool_file") or "universe.json"))
            pool_errors, _warn = pool_mod.validate(doc)
            pool_items = pool_mod.codes_by_tier(doc)
        except Exception as exc:                     # noqa: BLE001
            pool_errors = [f"池文件不可用：{exc}"]
            pool_items = {}
        if pool_items:
            uni = [u for u in uni if u["code"] in pool_items]
            if uni:
                pool_mode, pool_size = "on", len(uni)
                pool_report = {
                    "core": sum(1 for c in pool_items if c in {u["code"] for u in uni}
                                and pool_items[c].get("tier") == "core"),
                    "candidate": sum(1 for c in pool_items if c in {u["code"] for u in uni}
                                     and pool_items[c].get("tier") == "candidate"),
                }
                print(f"      池内 {pool_size} 只（core {pool_report['core']} / "
                      f"candidate {pool_report['candidate']}）→ 只对这些票取快照")
            else:
                print(f"      池内 {len(pool_items)} 个代码与清单不匹配 → 回落全市场")
                pool_mode, pool_size = "off", 0
    if pool_errors:
        print(f"      [pool] 池文件有 {len(pool_errors)} 处错误（页面会标红），首条：{pool_errors[0]}")

    print("[2/4] 拉取实时快照 …")
    syms = [u["sym"] for u in uni]
    quotes = data.fetch_quotes(syms)
    print(f"      有效行情 {len(quotes)} 条")

    passed = []
    hard_skip = {}                       # 一级筛选淘汰原因计数
    pool_reason = {}                     # 池内票逐票去向（§13.4 skips.pool_out）
    elapsed = signals.session_progress()  # 盘中把当日成交额折算成全天口径
    if elapsed < 1:
        print(f"      成交额口径：当日累计 ×{1/elapsed:.1f}（折算成全天，进度 {elapsed*100:.0f}%）")
    for sym, q in quotes.items():
        it = pool_items.get(q["code"]) if pool_mode == "on" else None
        pool_amt = None
        if it:
            pool_amt = (cfg.get("min_amount_pool_core") if it.get("tier") == "core"
                        else cfg.get("min_amount_pool_candidate"))
        ok, why = signals.hard_filter(q, cfg, elapsed=elapsed, pool_amount=pool_amt)
        if ok:
            passed.append(q)
        else:
            hard_skip[why] = hard_skip.get(why, 0) + 1
            if it:
                pool_reason[q["code"]] = f"硬筛·{why}"
    passed.sort(key=lambda x: -x.get("amount", 0))
    hard_passed = len(passed)
    if hard_skip:
        top = sorted(hard_skip.items(), key=lambda kv: -kv[1])
        print("      一级淘汰：" + " · ".join(f"{k} {v}" for k, v in top[:6]))
    cap = limit or cfg["max_k_fetch"]
    if cap and cap > 0:
        if not limit:
            # 按价格带配额取样，保证 5 元以下 / 5-10 元 等区间都有候选，
            # 否则按成交额一刀切会把低价股全部挤掉。
            bands = [(0.0, 3.0), (3.0, 5.0), (5.0, 10.0), (10.0, 20.0), (20.0, 50.0), (50.0, 1e9)]
            per = max(1, cap // len(bands))
            picked, seen = [], set()
            for lo, hi in bands:
                seg = [q for q in passed if lo < q.get("price", 0) <= hi][:per]
                for q in seg:
                    picked.append(q)
                    seen.add(q["sym"])
            for q in passed:                      # 名额没用完的，按成交额补足
                if len(picked) >= cap:
                    break
                if q["sym"] not in seen:
                    picked.append(q)
                    seen.add(q["sym"])
            picked.sort(key=lambda x: -x.get("amount", 0))
            passed = picked[:cap]
        else:
            passed = passed[:cap]
        print(f"      一级筛选通过 {hard_passed} 只 → 按价格带配额取 {len(passed)} 只做结构计算")
    else:
        print(f"      一级筛选通过 {hard_passed} 只 → 全量做结构计算（不限配额）")

    print("[3/4] 结构计算与信号识别 …")
    rows = []
    pend = []          # 结构未确认（原“三买待确认”）：只进观察区，不进推荐与推送
    pull_wait = []     # 结构成立但现价已离开触发位（中/长线）：等回抽到 trigger 再买
    fails = 0
    struct_skip = {}   # 结构阶段淘汰原因计数（看得见"为什么没推荐"，别只看到结果少）

    def _skip(reason, q=None, detail=""):
        struct_skip[reason] = struct_skip.get(reason, 0) + 1
        if q is not None and pool_mode == "on" and q.get("code") in pool_items:
            pool_reason[q["code"]] = f"结构·{reason}"
        if q is not None and struct_skip[reason] <= 3:
            print(f"      [skip] {q.get('name')} {reason} {detail}".rstrip())

    def _fetch(q):
        try:
            bars = data.fetch_kline(q["sym"], n=lv["k_n"], cache_dir=CACHE,
                                    ttl=data.session_ttl(lv["period"]) if use_cache else 0,
                                    period=lv["period"])
            return q, bars, None
        except Exception as exc:  # noqa: BLE001
            return q, [], exc

    workers = max(1, int(cfg.get("workers", 4)))
    results = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_fetch, q) for q in passed]
        for n, fut in enumerate(as_completed(futures), 1):
            results.append(fut.result())
            if n % 50 == 0:
                print(f"      取数 {n}/{len(passed)} …")

    for q, bars, err in results:
        try:
            if err is not None:
                fails += 1
                _skip("取数失败", q, str(err)[:60])
                continue
            if len(bars) < 50:
                _skip("历史K线不足", q, f"{len(bars)} 根")
                continue
            bars = last_closed_bars(bars, lv["period"])
            if len(bars) < 50:
                _skip("剔除未收盘后K线不足", q, f"{len(bars)} 根")
                continue
            if not candle_check(bars, cfg, lv["rise_window"], lv["rise_cap"]):
                _skip("近期涨幅过大", q, f">{lv['rise_cap']:.0f}%")
                continue
            # K 线所属日期：信号落库的去重键（同一根 K 线每天扫到也只算一条，§4.2）
            _d = "".join(ch for ch in str(bars[-1].get("d") or "") if ch.isdigit())[:8]
            bar_date = f"{_d[:4]}-{_d[4:6]}-{_d[6:]}" if len(_d) == 8 else ""
            info, _ = signals.classify(bars, q, lv["params"])
            if info["type"] in ("无结构", "中枢内", "下跌中", "中枢上方未离开",
                                "离开过远", "回抽破位", "结构漂移", "目标已过", "追高"):
                _skip(info["type"])
                continue
            if info["type"] in (cfg.get("exclude_types") or []):
                _skip("类型被排除", q, info["type"])
                continue
            if not info["trigger"] or not info["stop"] or not info["target"]:
                _skip("价位不全")
                continue
            # 盈亏比门槛：按"回抽价"这个真实入场价算，不用现价（现价可能已经离开买点区）
            ref = info["buy_low"] or info["trigger"]
            up_r = info["target"] / ref - 1
            down_r = 1 - info["stop"] / ref
            if down_r <= 0 or up_r / down_r < float(cfg.get("min_rr") or 1.0):
                _skip("盈亏比不足")
                continue
            vr = signals.vol_ratio(bars, q)
            sc, detail = signals.score(info, q, vr, cfg)
            price = q["price"] or bars[-1]["c"]
            # 距触发位：>entry_gap 就不是"明天能买"的位置，不进推荐。
            # 但对中/长线，结构成立而价格已离开一段是常态，正确动作是**等回抽到触发位再挂单**，
            # 所以 pull_watch_gap 之内进"等回抽"清单（有价位、不进推送），超出去才彻底剔除。
            gap = price / info["trigger"] - 1
            pull_flag = False
            if abs(gap) > float(lv.get("entry_gap") or 0.08):
                if gap > 0 and gap <= float(lv.get("pull_watch_gap") or 0):
                    pull_flag = True
                else:
                    _skip("离买点区过远")
                    continue
            target_list = pend if info.get("pending") else (pull_wait if pull_flag else rows)
            it = pool_items.get(q["code"]) if pool_mode == "on" else None
            # 长线双确认（§13.1）：core + 政策/质量≥4 + thesis 完整，否则降级观察区（不删不推）
            gate = ""
            if level == "month" and pool_mode == "on":
                gate = pool_mod.month_gate(it)
            row = {
                "code": q["code"], "name": q["name"], "sym": q["sym"],
                "price": round(price, 2), "pct": round(q.get("pct", 0), 2),
                "type": info["type"], "trigger": info["trigger"],
                "buy_low": info["buy_low"], "buy_high": info["buy_high"],
                "stop": info["stop"], "target": info["target"],
                "reason": info["reason"], "score": sc, "detail": detail,
                "struct": detail.get("结构", 0), "pending": bool(info.get("pending")),
                "age": info.get("age"), "bar_pct": info.get("bar_pct"),
                "vr": vr, "turnover": round(q.get("turnover", 0), 2),
                "amount": q.get("amount", 0),
                "zd": info["zd"], "zg": info["zg"],
                "bi_count": info["bi_count"],
                "hi60": info["hi60"], "lo60": info["lo60"],
                "pool_tag": ("" if not it else ("池" if it.get("tier") == "core" else "候选")),
                "pool_tier": (it or {}).get("tier") or "",
                "gate": gate,
                "bar_date": bar_date,
            }
            if gate and not pull_flag:
                pend.append(row)          # 长线双确认没过 → 观察区，不进推荐
                pool_reason[q["code"]] = f"闸·{gate}"
            else:
                # pull_flag 时 target_list 就是 pull_wait：双确认没过但结构成立，
                # 照样进"等回抽"，否则这两条理由会互相吞掉（2026-12-22 实测 month 4 只全被吞）。
                target_list.append(row)
        except Exception as exc:  # noqa: BLE001
            fails += 1
            _skip("结构计算异常", q, str(exc)[:60])

    thr = min_score if min_score is not None else cfg["min_score"]
    if thr and thr > 0:                      # 默认 0：不再用总分筛票
        rows = [r for r in rows if r["score"] >= thr]
    # 排名：结构分优先，其次离触发价近的（不再用总分排名）
    def _rank(r):
        gap = abs((r["price"] or 0) / (r["trigger"] or 1) - 1)
        return (-r.get("struct", 0), gap, -r["amount"])
    rows.sort(key=_rank)
    rows = rows[:cfg["top_n"]]
    pend.sort(key=_rank)
    watch_n = min(20, len(pend))
    rows = rows + pend[:watch_n]          # 观察区排在推荐之后，pending 标记进推送时会被过滤
    # 等回抽（中/长线专用）：结构已成立，但现价已离开触发位超过 entry_gap，
    # 现在买是追。给出"回抽到 trigger 再买"的清单，独立于推荐/观察，不进推送。
    pull_wait.sort(key=_rank)
    pull_wait = pull_wait[:10]
    for r in pull_wait:
        r["wait_pull"] = True
        r["pull_at"] = r["trigger"]
        r["pull_gap_pct"] = round((r["price"] / r["trigger"] - 1) * 100, 1)
    for r in rows:
        r["plan"] = plan_mod.build_plan(r, level)
        r["watch_only"] = (level == "day")   # 短线档位实测负期望，先只观察（P0）
    rec_n = len(rows) - watch_n
    print(f"      推荐 {rec_n} 只，观察区（结构未确认）{watch_n} 只，"
          f"等回抽 {len(pull_wait)} 只")
    if pool_mode == "on":
        for code in pool_items:
            if code not in pool_reason and code not in {r["code"] for r in rows}:
                pool_reason[code] = "无行情（快照缺该票）"
        print(f"      漏斗：池内 {pool_size} → 硬筛通过 {hard_passed} → 深算 {len(passed)} "
              f"→ 出信号 {rec_n + watch_n}（推荐 {rec_n} + 观察 {watch_n}）")
    if struct_skip:
        top = sorted(struct_skip.items(), key=lambda kv: -kv[1])
        print("      结构阶段淘汰：" + " · ".join(f"{k} {v}" for k, v in top[:8]))

    print("[4/4] 生成报告 …")
    idx = data.index_snapshot()
    env_note = ""
    if idx:
        sh = next((i for i in idx if i["name"] == "上证指数"), None)
        cy = next((i for i in idx if i["name"] == "创业板指"), None)
        if sh and cy:
            if cy["pct"] - sh["pct"] >= 0.8:
                env_note = "创业板显著强于上证：优先深市小盘成长"
            elif sh["pct"] - cy["pct"] >= 0.8:
                env_note = "上证强于创业板：权重/周期占优，小盘谨慎"
            else:
                env_note = "指数分化不明显：按个股结构做"

    now = datetime.datetime.now()
    funnel = {
        "pool_in": pool_size,
        "hard_pass": hard_passed,
        "deep": len(passed),
        "signal": rec_n + watch_n,
        "rec": rec_n,
        "watch": watch_n,
        "pull": len(pull_wait),
    }
    pool_out = {}
    if pool_mode == "on":
        shown = {r["code"] for r in rows} | {r["code"] for r in pull_wait}
        for code, why in pool_reason.items():
            if code in shown:
                continue                          # 已出信号/已进等回抽的票不算被淘汰
            pool_out[code] = why
    payload = {
        "generated_at": now.strftime("%Y-%m-%d %H:%M"),
        "index": idx, "rows": rows, "env_note": env_note,
        "pull_wait": pull_wait,
        "scanned": len(passed), "universe": len(uni), "pool": len(passed),
        "scope": _scope(cfg, pool_mode, pool_size),
        "rec_count": rec_n, "watch_count": watch_n,
        "skips": {"hard": hard_skip, "struct": struct_skip,
                  "pool_out": dict(sorted(pool_out.items())[:200])},
        "level": lv["label"], "level_key": level,
        "watch_only": (level == "day"),
        "closed_only": True,
        # ── 池口径（§13.7 / §13.8）：历史统计必须按 pool_mode 分组 ──
        "pool_mode": pool_mode,
        "pool_size": pool_size,
        "pool_tag_meta": pool_report if pool_mode == "on" else {"core": 0, "candidate": 0},
        "pool_note": (f"池内 {pool_size} 只（core {pool_report['core']} / "
                      f"candidate {pool_report['candidate']}）" if pool_mode == "on"
                      else "全市场（未启用池）"),
        "pool_errors": len(pool_errors),
        "funnel": funnel,
    }
    stamp = now.strftime("%Y%m%d_%H%M")
    html_path = os.path.join(OUT, f"scan_{level}_{stamp}.html")
    json_path = os.path.join(OUT, f"scan_{level}_{stamp}.json")
    if publish:                                  # 覆盖率对照（pool.py --coverage）不落盘、不推送
        report.render(payload, html_path)
        with open(json_path, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
        with open(os.path.join(OUT, f"data_{level}.json"), "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
        with open(os.path.join(OUT, "latest.json"), "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
        # 信号落库（按 bar_date 去重）。DB 故障不阻断扫描，只记 out/db_error.log。
        try:
            import db as db_mod
            payload["signal_db"] = db_mod.record_signals(
                payload, level, in_pool=set(pool_items) if pool_mode == "on" else None)
        except Exception as exc:                        # noqa: BLE001
            payload["signal_db"] = {"error": str(exc)[:120]}

    print(f"\n耗时 {time.time()-t0:.1f}s | 入选 {len(rows)} 只")
    if rows:
        print(f"{'代码':<8}{'名称':<10}{'现价':>7}{'涨幅':>8}{'买点':>10}"
              f"{'触发':>7}{'止损':>7}{'目标':>7}{'评分':>5}")
        for r in rows:
            name = r["name"][:8]
            print(f"{r['code']:<8}{name:<10}{r['price']:>7.2f}{r['pct']:>7.2f}%"
                  f"{r['type']:>10}{r['trigger']:>7.2f}{r['stop']:>7.2f}"
                  f"{r['target']:>7.2f}{r['score']:>5}")
    else:
        print("今日无符合条件标的 —— 空仓等待也是策略。")
    print(f"\n报告：{html_path}")
    if publish and rows and (cfg.get("webhook") or "").strip():
        notify_mod.send(notify_mod.format_scan(payload), cfg)
    return payload


_WRITE_LOCK = threading.Lock()


def _scope(cfg, pool_mode="off", pool_size=0):
    """当前覆盖哪些板 + 是"池内"还是"全市场"。

    界面上必须写清楚，否则「候选池 3124 只」很容易被当成全 A、或者"全 A"其实只深算了几百只。
    """
    parts = ["主板"]
    if cfg.get("include_chinext"):
        parts.append("创业板")
    if cfg.get("include_star"):
        parts.append("科创板")
    if cfg.get("include_bj"):
        parts.append("北交所")
    out = "+".join(parts)
    missing = [x for x in ("创业板", "科创板") if x not in parts]
    head = f"池内 {pool_size} 只：" if pool_mode == "on" else "全市场："
    return head + out + ("（未含" + "/".join(missing) + "）" if missing else "")


def _publish(level, payload, path, gen="", index=None):
    """每级跑完就写一次 out/data.json，页面能先看到完成的级别。

    以前是三级全跑完才写，日线 30 秒就好了但用户要等月线（大池 2–3 分钟）才看到任何结果，
    观感就是「超时没反应」。现在缺的级别由 partial 标出来，前端显示“周线/月线计算中”。
    """
    with _WRITE_LOCK:
        # 跨进程互斥：app 触发的扫描和手动 run.py 可能同时写 data.json，
        # 读-改-写之间被插队会丢掉刚发布的级别（曾导致 generated_at 显示的还是上一轮的时间）
        lock = path + ".lock"
        got = False
        for _ in range(80):
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                got = True
                break
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(lock) > 15:   # 僵尸锁
                        os.remove(lock)
                        continue
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.1)
        try:
            try:
                with open(path, "r", encoding="utf-8") as fp:
                    combined = json.load(fp)
                if not isinstance(combined, dict) or "levels" not in combined:
                    combined = {"generated_at": "", "levels": {}}
            except Exception:  # noqa: BLE001
                combined = {"generated_at": "", "levels": {}}
            combined.setdefault("levels", {})[level] = payload
            if gen:
                combined["generated_at"] = gen
            if index:
                combined["index"] = index
            combined["partial"] = [k for k in ("day", "week", "month")
                                   if k not in combined["levels"]]
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fp:
                json.dump(combined, fp, ensure_ascii=False, indent=2)
            os.replace(tmp, path)   # 原子替换，页面不会读到写了一半的 JSON
        finally:
            if got:
                try:
                    os.remove(lock)
                except Exception:  # noqa: BLE001
                    pass
        return combined


def _level_block(lv, payload):
    return {
        "label": payload["level"],
        "rows": payload["rows"],
        "pull_wait": payload.get("pull_wait", []),
        "env_note": payload.get("env_note", ""),
        "scanned": payload.get("scanned"),
        "universe": payload.get("universe"),
        "pool": payload.get("pool"),
        "scope": payload.get("scope"),
        "rec_count": payload.get("rec_count"),
        "watch_count": payload.get("watch_count"),
        "skips": payload.get("skips"),
        "watch_only": payload.get("watch_only", False),
        "closed_only": True,
        # 池口径：不做这层透传，前端就永远显示"全 A"
        "pool_mode": payload.get("pool_mode", "off"),
        "pool_size": payload.get("pool_size", 0),
        "pool_note": payload.get("pool_note", ""),
        "pool_tag_meta": payload.get("pool_tag_meta", {"core": 0, "candidate": 0}),
        "pool_errors": payload.get("pool_errors", 0),
        "funnel": payload.get("funnel", {}),
    }


def run_all(cfg, reason="手动"):
    """短/中/长三级别各跑一遍，合并成 web 用的 out/data.json。

    先跑日线并立刻发布（用户盯的是短线），然后周线/月线并行。
    三个级别的参数来自 levels.py，互不共享状态，可以安全并行。
    """
    path = os.path.join(OUT, "data.json")
    started = time.strftime("%H:%M:%S")

    print(f"\n===== {LEVELS['day']['label']} =====")
    t0 = time.time()
    day = run(cfg, limit=None, min_score=None, use_cache=True, level="day")
    combined = _publish("day", _level_block("day", day), path,
                        gen=day.get("generated_at", ""), index=day.get("index"))
    print(f"[publish] 日线已发布 {time.time() - t0:.0f}s，页面可看")

    def _work(lv):
        print(f"\n===== {LEVELS[lv]['label']} =====")
        p = run(cfg, limit=None, min_score=None, use_cache=True, level=lv)
        _publish(lv, _level_block(lv, p), path,
                 gen=p.get("generated_at", ""), index=p.get("index"))
        return lv, p

    with ThreadPoolExecutor(max_workers=2) as pool:      # 周线 + 月线并行
        futs = [pool.submit(_work, lv) for lv in ("week", "month")]
        for f in as_completed(futs):
            try:
                f.result()
            except Exception as exc:  # noqa: BLE001
                print(f"[publish] 级别失败：{exc}")

    combined = None
    try:
        with open(path, "r", encoding="utf-8") as fp:
            combined = json.load(fp)
    except Exception:  # noqa: BLE001
        combined = {"generated_at": "", "levels": {}}
    combined["partial"] = [k for k in ("day", "week", "month") if k not in combined.get("levels", {})]
    # §13.8：池口径必须落在顶层，复盘/命中率/超额按它分组，否则改造前后混算
    combined["pool_mode"] = next((v.get("pool_mode") for v in combined.get("levels", {}).values()
                                  if v.get("pool_mode")), "off")
    total = sum(len(v.get("rows") or []) for v in combined["levels"].values())
    print(f"\n三级耗时 {time.time() - t0:.0f}s（起始 {started}）")

    # 开盘前（09:20 之前）快照没有成交量/换手，硬筛选会把全市场筛空；
    # 这种情况保留上一交易日的推荐，别把用户 9:00 看到的那份覆盖成空。
    if total == 0 and datetime.datetime.now().time() < datetime.time(9, 20):
        try:
            with open(path, "r", encoding="utf-8") as fp:
                old = json.load(fp)
            if any(old.get("levels", {}).get(k, {}).get("rows") for k in ("day", "week", "month")):
                for k, v in old.get("levels", {}).items():
                    v["env_note"] = (v.get("env_note", "") + " ｜ 盘前无成交数据，沿用上一交易日结果").strip()
                with open(path, "w", encoding="utf-8") as fp:
                    json.dump(old, fp, ensure_ascii=False, indent=2)
                print("\n盘前无成交数据 → 保留上一份推荐，未覆盖 data.json")
                return {"path": path, "kept_previous": True, "total": 0}
        except Exception:  # noqa: BLE001
            pass

    with open(path, "w", encoding="utf-8") as fp:
        json.dump(combined, fp, ensure_ascii=False, indent=2)
    # 按日期归档：data/YYYYMMDD/scan_HHMM_<原因>.json
    try:
        archived = store.save_json("scan", combined, note=reason)
        print(f"\n归档：{archived}")
        if "收盘" in reason:
            summary = {
                "date": combined.get("generated_at", "")[:10],
                "reason": reason,
                "index": combined.get("index"),
                "levels": {k: {"label": v.get("label"), "pool": v.get("pool"),
                               "universe": v.get("universe"), "rows": len(v.get("rows") or [])}
                           for k, v in combined["levels"].items()},
            }
            print(f"归档：{store.save_json('summary', summary, note='收盘')}")
    except Exception as exc:  # noqa: BLE001
        print(f"归档失败：{exc}")
    print(f"\n汇总数据：{path}")
    return {"path": path, "kept_previous": False, "total": total}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--min-score", type=int, default=None)
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--level", choices=["day", "week", "month"], default="day",
                    help="day=短线 week=中线 month=长线")
    ap.add_argument("--all", action="store_true", help="三级全跑并生成 out/data.json")
    ap.add_argument("--reason", default="手动",
                    help="扫描原因（开盘扫描/盘中刷新/收盘扫描），用于归档文件名")
    args = ap.parse_args()
    cfg = load_cfg()
    try:
        if args.all:
            run_all(cfg, reason=args.reason)
        else:
            run(cfg, args.limit, args.min_score, use_cache=not args.no_cache,
                level=args.level)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()

