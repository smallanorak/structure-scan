# -*- coding: utf-8 -*-
"""T+5 / T+20 到期回填：把结构信号变成"事后收益 + 相对基准超额"。

只有三件事，别在这里加判断：
1. **fwd_ret**：信号那根 K 线收盘 → 之后第 N 根**日线**收盘的涨跌幅（%）；
2. **bench_ret**：同期上证指数（sh000001）按同一对交易日的涨幅（%）；
3. **excess** = fwd_ret - bench_ret。

`layer`（归因主因）**一律留空**：主因要人事后盲评（政策/行业/公司/时点/拥挤），
自动猜会把"事后解释"写成"规律"，这正是上一轮审计里最该避免的错。

到期判定用 `db.signal_aging()`；没到期、K 线不够长的信号原样跳过，不写半截数据。
"""
import datetime
import json
import os

BASE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(BASE, ".cache")

DEFAULT_WINDOWS = (5, 20)
MAX_PER_RUN = 40          # 一次最多回填 40 条，18:00 复盘别被行情源拖住
BENCH_SYM = "sh000001"    # 兜底基准（不知道市值时用上证）

# 按市值分档选基准（市值单位：亿元，来自腾讯行情的 total_cap）。
# 拿上证去比小盘成长票，会系统性高估超额 —— 这是之前审计里点过的口径问题。
BENCHES = {
    "large": ("sh000001", "上证指数"),      # 全市场 / 大盘
    "mid": ("sh000905", "中证500"),         # 100–500 亿
    "small": ("sh000852", "中证1000"),      # <100 亿
}


def bench_for(cap):
    """按总市值（亿元）选基准。cap 未知就用上证，并在 note 里写明"未取到市值"。"""
    try:
        cap = float(cap)
    except (TypeError, ValueError):
        return BENCHES["large"] + (None,)
    if cap >= 500:
        return BENCHES["large"] + (cap,)
    if cap >= 100:
        return BENCHES["mid"] + (cap,)
    return BENCHES["small"] + (cap,)


def _d(x):
    """K 线日期统一成 YYYY-MM-DD（腾讯日线给的是 20261221）。"""
    s = "".join(ch for ch in str(x or "") if ch.isdigit())[:8]
    return f"{s[:4]}-{s[4:6]}-{s[6:]}" if len(s) == 8 else ""


def _sym(code):
    code = str(code or "")
    return ("sh" if code[:1] == "6" else ("bj" if code[:1] in "48" else "sz")) + code


def _fetch(sym, n=160):
    import data
    bars = data.fetch_kline(sym, n=n, cache_dir=CACHE, ttl=3600, period="day")
    out = []
    for b in bars or []:
        d = _d(b.get("d"))
        c = b.get("c")
        if d and isinstance(c, (int, float)) and c > 0:
            out.append({"d": d, "c": float(c)})
    return out


def _index_of(bars, date_str):
    """找信号 K 线在日线里的位置；那条不存在就用之后第一根（跨节假日的周/月线信号）。"""
    for i, b in enumerate(bars):
        if b["d"] == date_str:
            return i
    for i, b in enumerate(bars):
        if b["d"] > date_str:
            return i
    return None


def compute(sig, window, bars=None, bench=None, cap=None):
    """纯计算：给信号 + 日线，返回可落库的 dict；不够长返回 {'skip': 原因}。

    cap：该票总市值（亿元）。给了就按档选基准（上证 / 中证500 / 中证1000），
    没给就用上证并在 note 里标出来 —— 不假装分了档。
    """
    bar_date = _d(sig.get("bar_date"))
    if not bar_date:
        return {"skip": "bar_date 无法解析"}
    bars = _fetch(_sym(sig.get("code"))) if bars is None else bars
    sym, bench_name, cap_used = bench_for(cap)
    bench = _fetch(sym) if bench is None else bench
    if len(bars) <= window:
        return {"skip": "日线不足"}
    i = _index_of(bars, bar_date)
    if i is None:
        return {"skip": "信号 K 线不在日线里"}
    j = i + int(window)
    if j >= len(bars):
        return {"skip": f"还没走满 {window} 根"}
    entry, exit_ = bars[i]["c"], bars[j]["c"]
    fwd = round((exit_ / entry - 1) * 100, 2)
    d_in, d_out = bars[i]["d"], bars[j]["d"]
    bi = _index_of(bench or [], d_in)
    bj = _index_of(bench or [], d_out) if bi is not None else None
    if bi is None or bj is None or bj <= bi or not bench[bi]["c"]:
        bench_ret, excess = None, None
    else:
        bench_ret = round((bench[bj]["c"] / bench[bi]["c"] - 1) * 100, 2)
        excess = round(fwd - bench_ret, 2)
    return {
        "asof": bar_date, "code": str(sig.get("code")), "level": sig.get("level"),
        "window": f"T{window}", "due_date": d_out,
        "fwd_ret": fwd, "bench_ret": bench_ret, "excess": excess,
        "layer": None, "layer2": None,
        "note": (f"{sig.get('type') or ''} 信号；基准 {bench_name} {sym}"
                 + ("" if cap_used is not None else "（未取到市值，按上证算）")
                 + "；层因待人工盲评").strip(),
    }


def _caps():
    """{code: 总市值(亿)}，从 universe.json 取（autoscore 评分时顺手写入 total_cap）。"""
    try:
        with open(os.path.join(BASE, "universe.json"), "r", encoding="utf-8") as fp:
            doc = json.load(fp)
    except Exception:                                  # noqa: BLE001
        return {}
    out = {}
    for it in doc.get("items") or []:
        cap = it.get("total_cap")
        if cap is not None:
            out[str(it.get("code"))] = cap
    return out


def backfill(windows=DEFAULT_WINDOWS, limit=MAX_PER_RUN, db=None):
    """扫描到期信号并回填。返回 {filled, skipped, errors, detail}。DB 挂了不抛。"""
    if db is None:
        import db as db_mod
        db = db_mod
    out = {"filled": 0, "skipped": 0, "errors": 0, "detail": []}
    if not db.available():
        out["error"] = "DB 不可用，跳过归因回填"
        return out
    caps = _caps()
    n = 0
    for w in windows:
        try:
            due = db.signal_aging(w)
        except Exception as exc:                       # noqa: BLE001
            out["errors"] += 1
            out["detail"].append(f"T{w} 到期清单失败：{exc}")
            continue
        for sig in due:
            if n >= limit:
                break
            n += 1
            try:
                row = compute(sig, w, cap=caps.get(str(sig.get("code"))))
            except Exception as exc:                   # noqa: BLE001
                out["errors"] += 1
                out["detail"].append(f"{sig.get('code')} T{w} 取数失败：{str(exc)[:60]}")
                continue
            if row.get("skip"):
                out["skipped"] += 1
                if len(out["detail"]) < 8:
                    out["detail"].append(f"{sig.get('code')} T{w} 跳过：{row['skip']}")
                continue
            try:
                db.attribution_upsert(**{k: v for k, v in row.items() if k != "skip"})
                out["filled"] += 1
            except Exception as exc:                   # noqa: BLE001
                out["errors"] += 1
                out["detail"].append(f"{sig.get('code')} T{w} 写库失败：{str(exc)[:60]}")
    return out


def summary(db=None, window=None):
    """给页面用的汇总：样本数、平均超额、胜率（只统计有 excess 的）。"""
    if db is None:
        import db as db_mod
        db = db_mod
    if not db.available():
        return {"n": 0, "note": "DB 不可用"}
    rows = [r for r in db.attribution_list(500, window=window) if r.get("excess") is not None]
    if not rows:
        return {"n": 0, "window": window or "all"}
    ex = [r["excess"] for r in rows]
    return {
        "n": len(rows), "window": window or "all",
        "avg_excess": round(sum(ex) / len(ex), 2),
        "median_excess": round(sorted(ex)[len(ex) // 2], 2),
        "beat": sum(1 for x in ex if x > 0),
        "beat_rate": round(sum(1 for x in ex if x > 0) / len(ex) * 100, 1),
        "by_level": {lv: sum(1 for r in rows if r.get("level") == lv)
                     for lv in ("day", "week", "month")},
    }


def main():
    import json
    print(json.dumps(backfill(), ensure_ascii=False, indent=2))
    print(json.dumps(summary(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
