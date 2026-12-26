# -*- coding: utf-8 -*-
"""回测：在历史数据上逐根回放，检验「三类买卖点 + 出场规则」到底有没有 alpha。

规则（避免未来函数）：
- 第 i 根收盘后判定信号，第 i+1 根开盘价成交
- 次日开盘已高出触发价 3% 以上视为追不上，跳过
- 出场两种：pct（最低价触止损/最高价触目标/到期）与 struct（结构出场，见 exit_rules.py）
- 成本：佣金万2.5双边 + 印花税0.05%(卖出) + 过户费0.001% + 单边滑点 1 个 tick

用法：
  python backtest.py --level day --stocks 120
  python backtest.py --level week --exit struct
  python backtest.py --level week --max-bar-pct 9.5
"""
import argparse
import json
import os
import statistics
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import data
import exit_rules
import levels as levels_mod
import signals

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "out")
CACHE = os.path.join(BASE, ".cache")

# 级别参数统一在 levels.py（回测口径 = 生产口径去掉只影响可执行价位的两项）
LEVEL_META = {k: levels_mod.meta(k) for k in ("day", "week", "m30")}

TYPES = ("三买", "一买", "突破前高")


def _quote(bars, i):
    b = bars[i]
    prev = bars[i - 1]["c"] if i > 0 else b["o"]
    pct = (b["c"] / prev - 1) * 100 if prev else 0
    return {"code": "", "name": "", "price": b["c"], "prev": prev, "pct": pct,
            "vol_hand": b["v"] / 100, "turnover": 0, "pe": 1, "total_cap": 100,
            "amount": 1e9, "high": b["h"], "low": b["l"]}


def run_one(sym, meta, min_score=0, types=TYPES, exclude_pending=False,
            exit_mode="pct", max_bar_pct=0, join_day=False):
    bars = data.fetch_kline(sym, n=meta["k_n"], cache_dir=CACHE, ttl=86400,
                            period=meta["period"])
    if len(bars) < meta["warmup"] + 20:
        return []
    params = dict(meta["params"])
    if max_bar_pct:
        params["max_signal_bar_pct"] = max_bar_pct
    day_bars = None
    if join_day:                                  # 30F 级别联立：日线方向必须向上
        try:
            day_bars = data.fetch_kline(sym, n=320, cache_dir=CACHE, ttl=86400,
                                        period="day")
        except Exception:  # noqa: BLE001
            return []
    trades = []
    n = len(bars)
    i = meta["warmup"]
    while i < n - 1:
        window = bars[max(0, i - 200): i + 1]
        q = _quote(bars, i)
        if join_day and day_bars:
            if not _day_up(day_bars, bars[i]["d"]):
                i += 1
                continue
        try:
            info, _ = signals.classify(window, q, params)
        except Exception:  # noqa: BLE001
            i += 1
            continue
        if info["type"] not in types or not info["stop"] or not info["target"]:
            i += 1
            continue
        if exclude_pending and info.get("pending"):
            i += 1
            continue
        if min_score > 0:
            vr = signals.vol_ratio(window, q)
            sc, _ = signals.score(info, q, vr,
                                  {"price_min": 0, "price_max": 9999})
            if sc < min_score:
                i += 1
                continue
        entry = bars[i + 1]["o"]
        stop, target = info["stop"], info["target"]
        if entry <= 0 or stop >= entry:
            i += 1
            continue
        if entry > info["buy_high"] * 1.03:      # 跳空追不上
            i += 1
            continue
        rr = (target - entry) / (entry - stop)
        if rr < 1.2:                              # 盈亏比太差不做
            i += 1
            continue
        tick = 0.01
        cost = 0.00025 * 2 + 0.0005 + 0.00001 * 2 + tick / entry * 2

        if exit_mode == "struct":
            # 结构出场：可能先减半再清仓，按两条腿加权算收益
            legs, start_i = [], i + 1
            allow_half = True
            while True:
                res = exit_rules.structure_exit(
                    bars[start_i:], 0, info["zg"], info["zd"],
                    {"stop_zg": params.get("stop_zg", 0.968),
                     "max_hold": meta["max_hold"], "allow_half": allow_half})
                at = res.get("at")
                if at is None:                       # 数据没走完就结束了
                    legs.append((start_i, bars[-1]["c"], "未走完"))
                    break
                j = start_i + at
                px = bars[j]["c"]
                if res["action"] == "half" and at > 0:
                    legs.append((j, px, "减半·" + res["why"][:24]))
                    start_i = j
                    allow_half = False
                    continue
                legs.append((j, px, res["why"][:40]))
                break
            exit_i = legs[-1][0]
            if len(legs) == 1:
                ret = (legs[0][1] / entry - 1) - cost
                why = legs[0][2]
                exit_px = legs[0][1]
            else:
                w = [0.5, 0.5]
                ret = sum(w[k] * (legs[k][1] / entry - 1) for k in range(2)) - cost
                why = "减半+清仓"
                exit_px = legs[-1][1]
        else:
            exit_i, exit_px, why = None, None, ""
            last_j = min(i + meta["max_hold"], n - 1)
            for j in range(i + 1, last_j + 1):
                b = bars[j]
                if b["l"] <= stop:
                    exit_i, exit_px, why = j, stop, "止损"
                    break
                if b["h"] >= target:
                    exit_i, exit_px, why = j, target, "止盈"
                    break
            if exit_i is None:
                exit_i, exit_px, why = last_j, bars[last_j]["c"], "到期"
            ret = (exit_px / entry - 1) - cost

        trades.append({"sym": sym, "i": i, "entry_d": bars[i + 1]["d"],
                       "type": info["type"], "pending": bool(info.get("pending")),
                       "entry": round(entry, 3),
                       "bar_pct": round((bars[i]["c"] / bars[i - 1]["c"] - 1) * 100, 2)
                       if i > 0 and bars[i - 1]["c"] else 0,
                       "exit": round(exit_px, 3), "why": why,
                       "ret": round(ret * 100, 2), "bars": exit_i - i})
        i = exit_i + 1
    return trades


def _day_up(day_bars, d):
    """30F 级别联立用的日线方向：该日之前的日线收盘站上日线中枢上沿，或 DIF>0。"""
    try:
        import structure
        upto = [b for b in day_bars if str(b["d"]).replace("-", "")[:8] <= str(d).replace("-", "")[:8]]
        if len(upto) < 60:
            return False
        st = structure.analyze_structure(upto)
        dif = st["dif"]
        if dif and dif[-1] > 0:
            return True
        if st["zs"]:
            return upto[-1]["c"] > st["zs"][-1]["zg"]
        return False
    except Exception:  # noqa: BLE001
        return False


def _tail_dep(rets):
    """尾部依赖：最大单笔 / 前 5% / 前 10% 盈利对总盈利的贡献占比。"""
    pos = sorted([r for r in rets if r > 0], reverse=True)
    total = sum(pos)
    if not pos or total <= 0:
        return {"top1": 0, "top5pct": 0, "top10pct": 0}
    k5 = max(1, int(len(pos) * 0.05))
    k10 = max(1, int(len(pos) * 0.10))
    return {"top1": round(pos[0] / total * 100, 1),
            "top5pct": round(sum(pos[:k5]) / total * 100, 1),
            "top10pct": round(sum(pos[:k10]) / total * 100, 1)}


def stats(trades, meta, symbols):
    if not trades:
        return {"count": 0}
    rets = [t["ret"] for t in trades]
    wins = [r for r in rets if r > 0]
    losses = [r for r in rets if r <= 0]
    # 累计曲线（按时间顺序）
    seq = sorted(trades, key=lambda t: t["entry_d"])
    curve, peak, mdd = 100.0, 100.0, 0.0
    for t in seq:
        curve *= (1 + t["ret"] / 100)
        peak = max(peak, curve)
        mdd = min(mdd, curve / peak - 1)
    return {
        "count": len(trades),
        "symbols": symbols,
        "win_rate": round(len(wins) / len(rets) * 100, 1),
        "avg_ret": round(statistics.mean(rets), 2),
        "median_ret": round(statistics.median(rets), 2),
        "avg_win": round(statistics.mean(wins), 2) if wins else 0,
        "avg_loss": round(statistics.mean(losses), 2) if losses else 0,
        "profit_factor": round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) else 99,
        "tail": _tail_dep(rets),
        "why": {w: len([t for t in trades if t["why"].startswith(w)])
                for w in sorted({t["why"][:2] for t in trades})},
        "max_win": round(max(rets), 2),
        "max_loss": round(min(rets), 2),
        "avg_bars": round(statistics.mean([t["bars"] for t in trades]), 1),
        "equity": round(curve - 100, 1),
        "mdd": round(mdd * 100, 1),
        "by_type": {
            k: {
                "n": len([t for t in trades if t["type"] == k]),
                "win": round(len([t for t in trades if t["type"] == k and t["ret"] > 0]) /
                             max(1, len([t for t in trades if t["type"] == k])) * 100, 1),
                "avg": round(statistics.mean([t["ret"] for t in trades if t["type"] == k]), 2)
                if [t for t in trades if t["type"] == k] else 0,
            } for k in TYPES
        },
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--level", choices=["day", "week", "m30"], default="day")
    ap.add_argument("--stocks", type=int, default=120)
    ap.add_argument("--min-score", type=int, default=0)
    ap.add_argument("--types", default=",".join(TYPES),
                    help="允许的买点类型，逗号分隔")
    ap.add_argument("--target-k", type=float, default=0,
                    help="覆盖目标倍数（中枢高度 ×k），0 表示用默认")
    ap.add_argument("--exclude-pending", action="store_true",
                    help="剔除结构未确认（原“三买待确认”）的信号")
    ap.add_argument("--exit", choices=["pct", "struct"], default="pct",
                    help="出场方式：pct=固定止损/目标，struct=新中枢+顶背驰")
    ap.add_argument("--max-bar-pct", type=float, default=0,
                    help="信号当根涨幅上限（%%），0=不启用")
    ap.add_argument("--join-day", action="store_true",
                    help="30F 级别联立：要求日线方向向上")
    args = ap.parse_args()
    types = tuple(t.strip() for t in args.types.split(",") if t.strip())

    meta = dict(LEVEL_META[args.level])
    meta["params"] = dict(meta["params"])
    if args.target_k > 0:
        meta["params"]["target_k"] = args.target_k
    os.makedirs(OUT, exist_ok=True)

    cfg = {"price_min": 2.0, "price_max": 400.0, "min_amount": 6e7,
           "min_turnover": 0, "max_turnover": 100}
    print("[1/3] 取样股票池 …")
    uni = data.load_universe(CACHE)
    quotes = data.fetch_quotes([u["sym"] for u in uni])
    pool = [q for q in quotes.values() if signals.hard_filter(q, cfg)[0]]
    pool.sort(key=lambda x: -x.get("amount", 0))
    pool = pool[:args.stocks]
    print(f"      {len(pool)} 只")

    print("[2/3] 逐只回放 …")
    t0 = time.time()
    all_trades = []
    done = 0
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(run_one, q["sym"], meta, args.min_score, types,
                          args.exclude_pending, args.exit, args.max_bar_pct,
                          args.join_day): q for q in pool}
        for fut in as_completed(futs):
            q = futs[fut]
            try:
                for t in fut.result():
                    t["name"] = q["name"]
                    all_trades.append(t)
            except Exception:  # noqa: BLE001
                pass
            done += 1
            if done % 40 == 0:
                print(f"      {done}/{len(pool)} … 信号 {len(all_trades)}")

    print("[3/3] 统计 …")
    res = stats(all_trades, meta, len(pool))
    res["level"] = args.level
    res["exit"] = args.exit
    res["max_bar_pct"] = args.max_bar_pct
    res["elapsed"] = round(time.time() - t0, 1)
    res["trades"] = sorted(all_trades, key=lambda t: t["entry_d"])[-60:]

    path = os.path.join(OUT, f"backtest_{args.level}.json")
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(res, fp, ensure_ascii=False, indent=2)

    if res["count"] == 0:
        print("样本内无可交易信号。")
        return
    print(f"""
===== 回测结果 · {args.level} =====
样本股票      {res['symbols']} 只
信号笔数      {res['count']}
胜率          {res['win_rate']}%
平均单笔      {res['avg_ret']}%（中位 {res['median_ret']}%）
平均盈利      {res['avg_win']}%  ｜ 平均亏损 {res['avg_loss']}%
盈亏比        {res['profit_factor']}
最好/最差     {res['max_win']}% / {res['max_loss']}%
平均持仓      {res['avg_bars']} 根
出场分布      {json.dumps(res.get('why', {}), ensure_ascii=False)}
尾部依赖      最大单笔 {res['tail']['top1']}% ｜ 前5% {res['tail']['top5pct']}% ｜ 前10% {res['tail']['top10pct']}%（占全部盈利）
累计收益      {res['equity']}%（满仓滚动假设）
最大回撤      {res['mdd']}%
按类型        {json.dumps(res['by_type'], ensure_ascii=False)}
耗时          {res['elapsed']}s
明细：{path}
""")


if __name__ == "__main__":
    main()
