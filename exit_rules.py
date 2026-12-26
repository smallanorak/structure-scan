# -*- coding: utf-8 -*-
"""结构出场：出现新中枢、向上笔背驰才走，替代"到目标价就卖"。

纯函数、不落盘、不联网。回测、盯盘、操作文案三处共用同一套判定，
否则一定出现"回测通过、实盘提示不一致"。

判定顺序（同级别）：
1. 结构失效：收盘跌破入场中枢上沿 × stop_zg → 全清（兜底，不等新中枢）
2. 新中枢：入场后形成的新中枢（起点在入场之后），收盘跌破它的上沿 → 减半
3. 新中枢 + 顶背驰：跌出新中枢上沿的同时向上笔背驰 → 全清
4. 时间兜底：持有达到 max_hold 根仍没等到 2/3 → 到期离场
"""

import structure

DEFAULT = {
    "stop_zg": 0.968,       # 兜底止损：入场中枢上沿 × 系数
    "max_hold": 5,          # 时间兜底（根）
    "min_new_zs_bars": 3,   # 新中枢起点至少要在入场后这么多根合并K线（否则是入场前的旧中枢）
    "allow_half": True,     # 已经减半过之后，剩下的仓位只认全清
}


def top_divergence(st):
    """顶背驰：最近两个向上笔，后笔创新高但正柱面积缩小、DIF 不新高。"""
    ups = [b for b in (st.get("bis") or []) if b["dir"] == "up"]
    if len(ups) < 2:
        return None
    prev, cur = ups[-2], ups[-1]
    if not prev.get("area") or not cur.get("area"):
        return None
    if cur["high"] <= prev["high"]:
        return None
    if cur["area"] >= prev["area"] * 0.85:
        return None
    de, dp = cur.get("dif_ext"), prev.get("dif_ext")
    if de is not None and dp is not None and de > dp:
        return None
    return {"high_now": cur["high"], "area_now": cur["area"], "area_prev": prev["area"],
            "dif_now": de, "dif_prev": dp}


def structure_exit(bars, entry_i, zg, zd, params=None):
    """从入场点往后逐根检查，返回第一次触发的动作。

    参数
    ----
    bars     : 含入场点的完整 K 线序列（收盘价已确定）
    entry_i  : 入场那根在 bars 里的下标
    zg / zd  : 入场时那个中枢的上沿 / 下沿（用来兜底止损与判断"新"）
    params   : stop_zg / max_hold / min_new_zs_bars

    返回
    ----
    {"action": "none|half|all", "why": str, "new_zs": dict|None,
     "div": dict|None, "bars_held": int, "at": int|None}
    """
    p = {**DEFAULT, **(params or {})}
    n = len(bars)
    out = {"action": "none", "why": "", "new_zs": None, "div": None,
           "bars_held": max(0, n - 1 - entry_i), "at": None}
    if entry_i >= n - 1 or not zg:
        return out
    stop_px = zg * p["stop_zg"]

    for j in range(entry_i + 1, n):
        held = j - entry_i
        if bars[j]["c"] <= stop_px:
            out.update(action="all", at=j,
                       why=f"结构失效：收盘 {bars[j]['c']:.2f} 跌破入场中枢上沿 {zg:.2f} "
                           f"对应的止损位 {stop_px:.2f}")
            return out

        win = bars[entry_i: j + 1]
        try:
            st = structure.analyze_structure(win)
        except Exception:  # noqa: BLE001
            continue
        cand = None
        for z in st["zs"]:
            if z["start_i"] >= p["min_new_zs_bars"] and z["zg"] > zd:
                cand = z                          # 取最后一个"入场之后形成、且更高"的中枢
        if cand and bars[j]["c"] < cand["zg"]:
            div = top_divergence(st)
            if div:
                out.update(action="all", at=j, new_zs=cand, div=div,
                           why=(f"新中枢 {cand['zd']:.2f}–{cand['zg']:.2f} 上沿失守，"
                                f"且向上笔背驰（面积 {div['area_prev']}→{div['area_now']}）→ 清仓"))
                return out
            out.update(action="half", at=j, new_zs=cand,
                       why=f"出现新中枢 {cand['zd']:.2f}–{cand['zg']:.2f} 且收盘跌破其上沿 → 先减半")
            if not p.get("allow_half", True):
                out.update(action="all", why=out["why"] + "（已减半过，余仓本次清掉）")
            return out

        if held >= p["max_hold"]:
            out.update(action="all", at=j,
                       why=f"持有 {held} 根仍无新中枢/背驰信号，按到期待处理")
            return out

    return out


def describe(row, level, params=None):
    """给操作文案用的一句话说明（不参与判定）。"""
    zg, zd = row.get("zg"), row.get("zd")
    if not zg:
        return "结构出场：等新中枢或背驰；同时按止损位硬执行"
    return (f"结构出场：持有中若出现新中枢（上沿高于 {zg:.2f} 的更高中枢）且收盘跌破其上沿，"
            f"先减半；同向笔背驰则清仓；跌破 {zg:.2f} 对应的止损位无条件走。")
