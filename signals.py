# -*- coding: utf-8 -*-
"""信号层：三类买卖点判定 + 100分评分 + 触发价/止损/目标价。

评分表（与技能 references/03-checklist-template.md 一致）：
  A 结构 40 分 | B 买点 30 分 | C 力度 20 分 | D 比价 10 分
"""
from structure import analyze_structure


def _r(v, n=2):
    return round(float(v) + 1e-9, n)


def vol_ratio(bars, quote):
    """量比：今日成交量 / 前5日均量。"""
    prev = bars[-6:-1] if len(bars) >= 6 else bars[:-1]
    if not prev:
        return 1.0
    avg = sum(b["v"] for b in prev) / len(prev)
    if avg <= 0:
        return 1.0
    today_vol = quote.get("vol_hand", 0) * 100 if quote.get("vol_hand") else bars[-1]["v"]
    return round(today_vol / avg, 2)


def _bottom_divergence(bars, hist, st=None):
    """底背驰：同向笔比较（面积缩小 + DIF 不新低）。

    旧版只看"最近一次新低 vs 上一次新低"的 MACD 面积比，中间的笔被跳过，
    震荡票误报多。新版按笔配对：取最近两个向下笔，后笔创新低但
    ①负柱面积 < 前笔的 85%；②后笔 DIF 最低值不低于前笔。
    """
    n = len(bars)
    if n < 45 or len(hist) < n:
        return None
    if st is not None and st.get("bis"):
        downs = [b for b in st["bis"] if b["dir"] == "down"]
        if len(downs) >= 2:
            prev, cur = downs[-2], downs[-1]
            if (cur["low"] < prev["low"] and prev.get("area") and cur.get("area")
                    and cur["area"] < prev["area"] * 0.85):
                de, dp = cur.get("dif_ext"), prev.get("dif_ext")
                if de is None or dp is None or de >= dp:      # DIF 不再新低才算背驰
                    return {"low_now": cur["low"], "low_prev": prev["low"],
                            "area_now": cur["area"], "area_prev": prev["area"],
                            "dif_now": de, "dif_prev": dp, "mode": "bi"}
    # 兜底：没有足够笔时仍用旧口径（只在很短的序列里会走到）
    window = bars[-45:]
    lows = [b["l"] for b in window]
    # 近端低点：最近 12 根内最低
    recent_idx = max(range(len(window) - 12, len(window)), key=lambda i: -lows[i])
    # 前段低点：20~40 区间最低
    prior_idx = min(range(len(window) - 42, len(window) - 14), key=lambda i: lows[i])
    if lows[recent_idx] >= lows[prior_idx]:
        return None
    offset = n - len(window)
    a1 = -sum(h for h in hist[offset + prior_idx - 3: offset + prior_idx + 4] if h < 0)
    a2 = -sum(h for h in hist[offset + recent_idx - 3: offset + recent_idx + 4] if h < 0)
    if a1 <= 0 or a2 <= 0:
        return None
    if a2 < a1 * 0.85:
        return {"low_now": lows[recent_idx], "low_prev": lows[prior_idx],
                "area_now": round(a2, 3), "area_prev": round(a1, 3), "mode": "win"}
    return None


DEFAULT_PARAMS = {
    "dist_cap": 0.12,      # 距中枢上沿超过此比例视为离开过远
    "stop_zg": 0.968,      # 以中枢上沿为基准的止损系数
    "stop_pull": 0.985,    # 以回抽低点为基准的止损系数
    "target_k": 1.5,       # 目标 = ZG + 中枢高度 × k
    "lookback": 60,        # 高低点观察窗口（根）
    "zs_window": 40,       # 中枢有效期（合并K线根数）
    "pull_window": 26,     # 回抽观察窗口（根）
    "max_age": 15,         # 中枢末端距今超过这么多根合并K线，视为结构漂移
    "breakout_cap": 0.02,  # 突破买点最多比现价高多少（周/月线图给 0.05，避免追到天上去）
    "max_signal_bar_pct": 0,  # 信号那根 K 线自身涨幅上限（%），0=不启用
    "confirm_zg": 0.995,   # 回抽低点 ≥ 中枢上沿×此值 → 三买确认（低于它降级为“未确认”）
    "pending_zg": 0.972,   # 未确认带宽下沿：回抽低点在此值与 confirm_zg 之间算“未确认”
}


def classify(bars, quote, p=None):
    """返回买点类型与关键位。类型：三买/一买/突破前高/中枢内/下跌中/结构漂移/无结构

    未确认（pending=True）不是独立类型：结构上仍是三买，只是回抽一度进入中枢上沿，
    回测无正期望，只进观察区，不进推荐与推送。
    """
    p = {**DEFAULT_PARAMS, **(p or {})}
    st = analyze_structure(bars)
    price = quote.get("price") or bars[-1]["c"]
    closes = [b["c"] for b in bars]
    hist = st["hist"]
    lb = p["lookback"]
    # 60 日高低**要排除当根**：盘中当根会实时刷新最低价，若把当根算进去，
    # `lo60` 就等于"当日最低价"，而持仓的兜底止损用它 → 创新低那天
    # `现价 <= 止损` 永远不成立，止损形同虚设（2026-12-22 审核 P1-1）。
    hist_bars = bars[:-1] if len(bars) > 1 else bars
    last60 = hist_bars[-lb:] if len(hist_bars) >= lb else hist_bars
    hi60 = max(b["h"] for b in last60)
    lo60 = min(b["l"] for b in last60)

    # 追高闸：信号那根 K 线自身涨幅超过阈值就不算买点。
    # 回测里尾部收益几乎全来自"入场当根已经大涨"的那几笔，实盘追不进去。
    cap_bar = p.get("max_signal_bar_pct") or 0
    bar_pct = 0.0
    if len(bars) >= 2 and bars[-2]["c"]:
        bar_pct = (bars[-1]["c"] / bars[-2]["c"] - 1) * 100
    if cap_bar and bar_pct > cap_bar:
        info = {"type": "追高", "bar_pct": round(bar_pct, 2),
                "reason": (f"信号当根已涨 {bar_pct:.1f}%，超过本级别阈值 {cap_bar}%，"
                           f"次日开盘通常已在买点之上，不追"),
                "trigger": None, "stop": None, "target": None,
                "buy_low": None, "buy_high": None, "zd": None, "zg": None,
                "age": None, "pending": False, "bi_count": st["bi_count"],
                "zs_count": len(st["zs"]), "hi60": _r(hi60), "lo60": _r(lo60),
                "dif": None, "dif_above0": False, "hist_neg": False,
                "zs_width": None}
        return info, st

    zs = st["zs"]
    # 选"当前有效中枢"：优先取近若干根合并K线内仍在延伸的那个，避免用到很早以前的旧中枢
    last = None
    n_merged = len(st["merged"])
    for z in reversed(zs):
        if z["end_i"] >= n_merged - p["zs_window"]:
            last = z
            break
    if last is None and zs:
        last = zs[-1]

    info = {
        "bi_count": st["bi_count"],
        "zs_count": len(zs),
        "zd": last["zd"] if last else None,
        "zg": last["zg"] if last else None,
        "zs_width": last["width_pct"] if last else None,
        "age": (len(st["merged"]) - 1 - last["end_i"]) if last else None,
        "hi60": _r(hi60), "lo60": _r(lo60),
        "dif": _r(st["dif"][-1], 3) if st["dif"] else None,
        "dif_above0": bool(st["dif"] and st["dif"][-1] > 0),
        "hist_neg": bool(hist and hist[-1] < 0),
        "pending": False,          # True＝结构未确认（原“三买待确认”），不进推荐
    }

    type_ = "无结构"
    trigger = stop = target = None
    reason = ""

    if last:
        zg, zd = last["zg"], last["zd"]
        age = info["age"]
        # 中枢必须在“离现在最近”的位置（文档：任何三买都对应离它最近的那个中枢）。
        # 末端太旧说明中间已经走过别的结构，再用它判买点就是错的中枢。
        if age is not None and age > p["max_age"]:
            type_ = "结构漂移"
            reason = (f"最近的中枢 {zd}–{zg} 末端已在 {age} 根K线之前（阈值 {p['max_age']}），"
                      f"中间结构已换过，该中枢不再是当前中枢")
            last = None
            info.update({"type": type_, "trigger": None, "stop": None,
                         "target": None, "reason": reason,
                         "buy_low": None, "buy_high": None})
            return info, st
        # 回抽低点：从"最近一次站上 zg"之后算起，而不是简单取近 6 日最低
        start = None
        for i in range(len(bars) - 1, max(len(bars) - p["pull_window"], 0) - 1, -1):
            if bars[i]["c"] > zg:
                start = i
        pull_low = min(b["l"] for b in bars[start:]) if start is not None \
            else min(b["l"] for b in bars[-6:])
        if price > zg:
            dist = price / zg - 1
            if dist > p["dist_cap"]:
                type_ = "离开过远"
                reason = (f"已向上离开中枢 {zd}–{zg} 达 {dist*100:.0f}%，"
                          f"离开段走得太远，回抽空间不够")
            elif pull_low >= zg * p["confirm_zg"]:
                type_ = "三买"
                trigger = _r(zg)
                stop = _r(min(pull_low * p["stop_pull"], zg * p["stop_zg"]))
                target = _r(zg + (zg - zd) * p["target_k"])
                reason = (f"中枢 {zd}–{zg} 放量向上离开，近 6 日回抽低点 {_r(pull_low)} "
                          f"未回到中枢内，三买成立")
            elif pull_low >= zg * p["pending_zg"]:
                # 结构上“回抽一度进入中枢上沿”，不是理论里的独立买点类型，
                # 只作为“未确认”状态：给价位参考，但不进推荐（回测负期望）。
                type_ = "三买"
                info["pending"] = True
                trigger = _r(zg * 1.005)
                stop = _r(zg * p["stop_zg"])
                target = _r(zg + (zg - zd) * p["target_k"])
                reason = (f"已向上离开中枢 {zd}–{zg}，但回抽低点 {_r(pull_low)} 一度进入中枢上沿，"
                          f"需重新站上 {_r(zg)} 才确认（未确认前不建议直接买）")
            else:
                type_ = "回抽破位"
                trigger = _r(zg)
                stop = _r(zg * 0.955)
                target = _r(hi60 * 1.02)
                reason = f"向上离开后回抽 {_r(pull_low)} 重新跌回中枢 {zg} 下方，结构失效"
        elif price >= zd:
            type_ = "中枢内"
            trigger = _r(zg)
            stop = _r(zd * 0.985)
            target = _r(hi60 * 1.02)
            reason = f"价格 {price} 在中枢 {zd}–{zg} 内部震荡，等向上离开"
        else:
            type_ = "下跌中"
            reason = f"价格 {price} 已跌破中枢下沿 {zd}，向下笔运行中"

    div = _bottom_divergence(bars, hist, st)
    if type_ == "下跌中" and div:
        type_ = "一买"
        trigger = _r(div["low_now"] * 1.02)
        stop = _r(div["low_now"] * 0.965)
        cap = (last["zd"] if last else None)
        target = _r(min(div["low_now"] * 1.15, cap) if cap else div["low_now"] * 1.12)
        reason = (f"价格创新低 {_r(div['low_now'])} 但 MACD 负柱面积由 {div['area_prev']} "
                  f"缩到 {div['area_now']}，底背驰候选（需人工确认）")

    if type_ == "无结构" and price >= hi60 * 0.995:
        type_ = "突破前高"
        trigger = _r(hi60)
        stop = _r(hi60 * 0.965)
        target = _r(hi60 * 1.10)
        reason = f"无有效中枢，价格站上 60 日最高 {_r(hi60)}，按突破处理"

    # 目标位已在现价下方或紧贴近现价：这一段涨幅基本走完，不给买点
    if target and price and target <= price * 1.01 and type_ in ("三买", "一买", "突破前高"):
        reason = (f"结构目标位 {_r(target)} 已在现价 {price} 附近或下方，这一段涨幅基本走完，"
                  f"等新的中枢与回抽再看")
        type_ = "目标已过"
        trigger = stop = target = None

    info.update({"type": type_, "trigger": trigger, "stop": stop,
                 "target": target, "reason": reason,
                 "bar_pct": round(bar_pct, 2)})

    # 两个可执行价位：回抽买点（价格回落到这里且不破则进）、突破买点（放量站上才追）
    hi5 = max(b["h"] for b in bars[-5:])
    buy_high = _r(hi5 * 1.002)
    # 上图周期越粗，"近 5 根最高"越没有可执行性（月线的 5 根高可能是 5 个月前），
    # 因此给一个相对现价的封顶。
    cap_hi = price * (1 + p["breakout_cap"])
    if buy_high > cap_hi:
        buy_high = _r(cap_hi)
    if buy_high <= price * 1.003:      # 已经在高位，别给一个"永远触发不了"或低于现价的价
        buy_high = _r(price * 1.006)
    if type_ == "三买" and info.get("zg"):
        buy_low = _r(info["zg"])
    elif type_ == "一买":
        buy_low = _r(trigger if trigger else price * 0.99)
    elif type_ == "突破前高":
        buy_low = _r(info["hi60"] * 0.99)
    else:
        buy_low = _r(price * 0.99)
    info.update({"buy_low": buy_low, "buy_high": buy_high})
    return info, st


def sell_point(bars, p=None):
    """三卖：向下离开中枢后回抽不升破中枢下沿。

    只用于"已持仓该走了"的提示与复盘风险项，不做空（A 股无券源）。
    返回 None 或 {"type":"三卖", "zd","zg","rebound","drop_pct","reason"}。
    """
    p = {**DEFAULT_PARAMS, **(p or {})}
    if len(bars) < 30:
        return None
    st = analyze_structure(bars)
    zs = st["zs"]
    if not zs:
        return None
    n_merged = len(st["merged"])
    last = None
    for z in reversed(zs):
        if z["end_i"] >= n_merged - p["zs_window"]:
            last = z
            break
    if last is None:
        return None
    age = n_merged - 1 - last["end_i"]
    if age > p["max_age"]:            # 中枢已经很久了，破了也不算三卖（结构早换过）
        return None
    zg, zd = last["zg"], last["zd"]
    price = bars[-1]["c"]
    if price >= zd * 0.99:                    # 还在中枢内或上方，不是三卖
        return None
    if price < zd * 0.88:                     # 已经跌太深，是趋势下跌不是"离开后回抽"
        return None
    # 找"最近一次跌破 ZD"的那根，看之后回抽的最高点有没有升破 ZD
    start = None
    for i in range(len(bars) - 1, max(len(bars) - p["pull_window"], 0) - 1, -1):
        if bars[i]["c"] < zd:
            start = i
        elif start is not None:
            break
    if start is None or start >= len(bars) - 1:
        return None
    rebound = max(b["h"] for b in bars[start:])
    if rebound >= zd * 0.998:                  # 回抽又爬上中枢下沿，结构没坏
        return None
    return {"type": "三卖", "zd": _r(zd), "zg": _r(zg),
            "rebound": _r(rebound), "price": _r(price),
            "drop_pct": round((price / zd - 1) * 100, 2),
            "reason": (f"已向下离开中枢 {_r(zd)}–{_r(zg)}，回抽最高 {_r(rebound)} 未升破下沿 "
                       f"{_r(zd)}，三卖成立（离下沿 {round((price / zd - 1) * 100, 2)}%）")}


def score(info, quote, vr, cfg):
    """100 分制，返回 (总分, 明细dict)"""
    s = {"结构": 0, "买点": 0, "力度": 0, "比价": 0}

    # A 结构 40
    if info["zg"]:
        s["结构"] += 12
        w = info["zs_width"] or 0
        if 2 <= w <= 10:
            s["结构"] += 8
        elif w <= 15:
            s["结构"] += 4
        if info["bi_count"] >= 7:
            s["结构"] += 6
        if info["type"] == "三买":
            s["结构"] += 6
    if info["type"] == "突破前高":
        s["结构"] += 14

    # B 买点 30（未确认只给 24，且这类不进推荐）
    if info["type"] == "三买":
        s["买点"] = 24 if info.get("pending") else 30
    else:
        s["买点"] = {"一买": 20, "突破前高": 15, "回抽破位": 8,
                     "中枢内": 4}.get(info["type"], 0)

    # C 力度 20
    if vr >= 1.5:
        s["力度"] += 8
    elif vr >= 1.2:
        s["力度"] += 5
    if info["dif_above0"]:
        s["力度"] += 6
    pct = quote.get("pct", 0)
    if 0 <= pct <= 7:
        s["力度"] += 6
    elif pct < 0:
        s["力度"] += 2

    # D 比价 10
    cap = quote.get("total_cap") or 0
    if 20 <= cap <= 200:
        s["比价"] += 4
    elif 200 < cap <= 500:
        s["比价"] += 2
    to = quote.get("turnover") or 0
    if 1 <= to <= 12:
        s["比价"] += 3
    elif 12 < to <= 20:
        s["比价"] += 1
    if (quote.get("pe") or 0) > 0:
        s["比价"] += 3

    return sum(s.values()), s


def session_progress(now=None):
    """当前时点已走完的成交时间占全天的比例（0–1）。

    成交额门槛（min_amount）是「全天成交额」口径。早盘 9:40 只成交了 10 分钟，
    累计成交额天然只有全天的 5%–15%，直接拿它比 6000 万会把 8 成票全判成「成交额不足」
    ——2026-12-22 早盘就因此三档 0 推荐，而同一批票 10:25 再跑就有信号了。
    这里把已成交额折算成「相当于全天的多少」，只在盘中生效。
    """
    import datetime
    now = now or datetime.datetime.now()
    hm = now.hour * 60 + now.minute
    if hm < 9 * 60 + 30 or hm >= 15 * 60:
        return 1.0
    if hm < 11 * 60 + 30:
        done = hm - (9 * 60 + 30)
    elif hm < 13 * 60:
        done = 120
    else:
        done = 120 + (hm - 13 * 60)
    return max(0.12, min(1.0, done / 240.0))


def hard_filter(quote, cfg, elapsed=None, pool_amount=None):
    """一级硬筛选，返回 (通过, 原因)

    原因文案会被上层按字符串聚合，改成"跳过原因统计"，别随便改写。
    elapsed: 成交时间进度（0–1）。盘中会把当日累计成交额折算成全天口径，
             避免早盘整片「成交额不足」；传 1.0 或不传则不折算。
    pool_amount: 池内票的成交额门槛（core 3000 万 / candidate 5000 万，§13.4）。
             只放宽成交额这一条，价格/换手/涨停/ST/停牌一律不放宽。
    """
    name = quote.get("name", "")
    if "ST" in name.upper() or "退" in name:
        return False, "ST/退市风险"
    price = quote.get("price") or 0
    if price <= 0:
        return False, "停牌/无成交"          # 停牌股快照价格是 0，显式挡掉并计数
    if price < cfg["price_min"] or price > cfg["price_max"]:
        return False, "价格越界"
    amount = quote.get("amount", 0)
    if elapsed and 0 < elapsed < 1:
        amount = amount / elapsed            # 折算成全天口径
    min_amount = cfg["min_amount"]
    if pool_amount:                          # 池内票放宽成交额，仅此一条
        min_amount = min(min_amount, float(pool_amount))
    if amount < min_amount:
        return False, "成交额不足"
    if quote.get("turnover", 0) > cfg["max_turnover"]:
        return False, "换手过热"
    if quote.get("turnover", 0) < cfg["min_turnover"]:
        return False, "换手过低"
    code = quote.get("code", "")
    limit = 19.4 if code.startswith(("300", "301")) else 9.6
    if quote.get("pct", 0) >= limit:
        return False, "已涨停"
    if quote.get("pct", 0) <= -7:
        return False, "当日重挫"
    return True, ""

