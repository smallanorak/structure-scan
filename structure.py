# -*- coding: utf-8 -*-
"""结构计算：包含处理 -> 分型 -> 笔 -> 笔中枢 -> MACD 背驰。

口径：
- 包含处理：向上取高高，向下取低低
- 分型：三根合并K线的高低点关系
- 笔：顶底分型交替，且两个分型中心在合并序列上间隔 >= min_gap
- 中枢：连续三笔重叠，ZG = min(前三笔高点)，ZD = max(前三笔低点)，只看 ZD/ZG
"""


def merge_bars(bars):
    """K线包含处理。返回合并后的 bar 列表，保留 src 计数与原索引区间。"""
    merged = []
    direction = 0  # 1 上, -1 下
    for bar in bars:
        cur = {"d": bar["d"], "o": bar["o"], "h": bar["h"], "l": bar["l"],
               "c": bar["c"], "v": bar["v"], "src": 1}
        if not merged:
            merged.append(cur)
            continue
        last = merged[-1]
        inside = (cur["h"] <= last["h"] and cur["l"] >= last["l"])
        outside = (cur["h"] >= last["h"] and cur["l"] <= last["l"])
        if inside or outside:
            # 包含：按当前方向合并
            if direction >= 0:
                new_h = max(last["h"], cur["h"])
                new_l = max(last["l"], cur["l"])
            else:
                new_h = min(last["h"], cur["h"])
                new_l = min(last["l"], cur["l"])
            last["h"], last["l"] = new_h, new_l
            last["c"] = cur["c"]
            last["d"] = cur["d"]
            last["v"] += cur["v"]
            last["src"] += cur["src"]
        else:
            direction = 1 if cur["h"] > last["h"] else -1
            merged.append(cur)
    return merged


def find_fx(merged):
    """分型：返回 [{'i','type','h','l','d'}]"""
    out = []
    for i in range(1, len(merged) - 1):
        a, b, c = merged[i - 1], merged[i], merged[i + 1]
        if b["h"] > a["h"] and b["h"] > c["h"] and b["l"] > a["l"] and b["l"] > c["l"]:
            out.append({"i": i, "type": "top", "h": b["h"], "l": b["l"], "d": b["d"]})
        elif b["l"] < a["l"] and b["l"] < c["l"] and b["h"] < a["h"] and b["h"] < c["h"]:
            out.append({"i": i, "type": "bottom", "h": b["h"], "l": b["l"], "d": b["d"]})
    return out


def build_bi(merged, fx, min_gap=4):
    """笔：顶底交替 + 间隔约束 + 极值关系校验。"""
    bis = []
    cur = None
    for f in fx:
        if cur is None:
            cur = f
            continue
        if f["type"] == cur["type"]:
            # 同向取更极端
            if (f["type"] == "top" and f["h"] >= cur["h"]) or \
               (f["type"] == "bottom" and f["l"] <= cur["l"]):
                cur = f
            continue
        if f["i"] - cur["i"] < min_gap:
            continue
        if cur["type"] == "top":
            if f["l"] >= cur["l"]:
                continue
            bis.append({"dir": "down", "start": cur, "end": f,
                        "s_i": cur["i"], "e_i": f["i"],
                        "high": cur["h"], "low": f["l"]})
        else:
            if f["h"] <= cur["h"]:
                continue
            bis.append({"dir": "up", "start": cur, "end": f,
                        "s_i": cur["i"], "e_i": f["i"],
                        "high": f["h"], "low": cur["l"]})
        cur = f
    return bis


def build_zs(bis, min_overlap=3, min_width_pct=1.0):
    """笔中枢：连续 >=3 笔重叠，ZG=min(高点)，ZD=max(低点)。

    min_width_pct：过滤掉几乎无重叠的“伪中枢”（宽度 < 1% 视为同一价格带，不算中枢）。
    """
    zs_list = []
    i = 0
    n = len(bis)
    while i + min_overlap <= n:
        seg = bis[i:i + min_overlap]
        zg = min(b["high"] for b in seg)
        zd = max(b["low"] for b in seg)
        if zg <= zd or (zg - zd) / zd * 100 < min_width_pct:
            i += 1
            continue
        # 向后延伸：与 [zd, zg] 仍重叠的笔只延长中枢，不改 ZG/ZD
        j = i + min_overlap
        while j < n:
            b = bis[j]
            if b["low"] <= zg and b["high"] >= zd:
                j += 1
            else:
                break
        zs_list.append({
            "zg": round(zg, 3), "zd": round(zd, 3),
            "start_i": bis[i]["s_i"], "end_i": bis[j - 1]["e_i"],
            "bi_from": i, "bi_to": j - 1,
            "width_pct": round((zg - zd) / zd * 100, 2) if zd else 0,
            "high": max(b["high"] for b in bis[i:j]),
            "low": min(b["low"] for b in bis[i:j]),
        })
        i = j
    return zs_list


def ema(values, period):
    if not values:
        return []
    k = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def macd(closes, fast=12, slow=26, sig=9):
    if len(closes) < slow + sig:
        return [], [], []
    ef, es = ema(closes, fast), ema(closes, slow)
    dif = [a - b for a, b in zip(ef, es)]
    dea = ema(dif, sig)
    hist = [(d - s) * 2 for d, s in zip(dif, dea)]
    return dif, dea, hist


def analyze_structure(bars):
    """返回结构字典：合并K线、分型、笔、中枢、MACD。"""
    merged = merge_bars(bars)
    fx = find_fx(merged)
    bis = build_bi(merged, fx)
    zs = build_zs(bis)
    closes = [b["c"] for b in bars]
    dif, dea, hist = macd(closes)
    # 给每一笔标注笔内 MACD 面积与 DIF 极值：同向笔背驰、三卖都要用，
    # 只比"最近一次新低 vs 上一次"会漏掉中间的笔。
    for b in bis:
        s, e = b["s_i"], b["e_i"] + 1
        seg = hist[s:e] if hist else []
        dseg = dif[s:e] if dif else []
        if b["dir"] == "down":
            b["area"] = round(sum(-h for h in seg if h < 0), 2)
            b["dif_ext"] = round(min(dseg), 4) if dseg else None
        else:
            b["area"] = round(sum(h for h in seg if h > 0), 2)
            b["dif_ext"] = round(max(dseg), 4) if dseg else None
    return {
        "bars": bars,
        "merged": merged,
        "fx": fx,
        "bis": bis,
        "zs": zs,
        "dif": dif,
        "dea": dea,
        "hist": hist,
        "bi_count": len(bis),
    }
