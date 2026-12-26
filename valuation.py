# -*- coding: utf-8 -*-
"""估值维度：三档证据阶梯 + 单档封顶 + 会计口径护栏（§5.8）。

L1 自身历史 PE/PB 分位   —— 需要自建季度 EPS 快照，P3 才接；接上后该维可到 5 分
L2 同行业中位数           —— 瞬时可得，但全行业高估时会误判；该维上限 4
L3 价格分位（近 3 年周线） —— 一定可得，但"价格低 ≠ 估值低"；该维上限 3
缺失                       —— 记 3 分 + confidence 降到 B + 页面黄标

纯函数，输入全由调用方给，便于单测。
"""

FIN_INDUSTRY = ("银行", "保险", "证券", "多元金融", "信托")
CYCLICAL = ("钢铁", "煤炭", "化工", "有色", "水泥", "建材", "航运", "养殖")

# 分位 → 分（附录 A：>80% 记 0 分，30% 以下记 5 分）
def score_from_pct(pct):
    if pct is None:
        return None
    if pct <= 0.20:
        return 5
    if pct <= 0.35:
        return 4
    if pct <= 0.55:
        return 3
    if pct <= 0.70:
        return 2
    if pct <= 0.80:
        return 1
    return 0


CAP = {"hist": 5, "peer": 4, "price": 3, "missing": 5}


def pick_metric(pe, pb, industry=""):
    """会计口径护栏：亏损/失真用 PB，金融股强制 PB，周期股优先 PB。"""
    industry = industry or ""
    pe_ok = isinstance(pe, (int, float)) and 0 < pe <= 100
    pb_ok = isinstance(pb, (int, float)) and 0 < pb <= 20
    if any(k in industry for k in FIN_INDUSTRY):
        return ("pb", pb) if pb_ok else (None, None)
    if any(k in industry for k in CYCLICAL):
        return ("pb", pb) if pb_ok else (("pe", pe) if pe_ok else (None, None))
    if pe_ok:
        return ("pe", pe)
    if pb_ok:
        return ("pb", pb)
    return (None, None)


def percentile_of(value, series):
    """value 在 series 里的分位（0–1）。series 是同期历史值列表。"""
    vals = [float(x) for x in (series or []) if isinstance(x, (int, float)) and x > 0]
    if value is None or not vals:
        return None
    vals.sort()
    import bisect
    return bisect.bisect_left(vals, float(value)) / len(vals)


def price_percentile(price, bars, years=3, period_per_year=52):
    """用周线收盘算价格分位（L3）。bars 需按时间升序。"""
    if not price or not bars:
        return None
    n = int(years * period_per_year)
    closes = [b.get("c") for b in bars[-n:] if b and b.get("c")]
    return percentile_of(price, closes)


def judge(price, pe=None, pb=None, industry="", bars=None,
          hist_pct=None, peer_pct=None, peer_label=""):
    """返回 {score, basis, cap, detail, downgrade_confidence}。

    优先级 hist > peer > price > missing；每档都有上限，且**永远不会**因为缺数据给高分。
    """
    metric, value = pick_metric(pe, pb, industry)
    basis, pct = "missing", None
    if hist_pct is not None:
        basis, pct = "hist", hist_pct
    elif peer_pct is not None and value is not None:
        basis, pct = "peer", peer_pct
    elif bars:
        pct = price_percentile(price, bars)
        if pct is not None:
            basis = "price"

    if basis == "missing" or pct is None:
        return {"score": 3, "basis": "missing", "cap": None, "pct": None,
                "downgrade_confidence": True,
                "detail": "估值数据缺失：按 3 分计，置信度自动降为 B，页面标黄"}

    raw = score_from_pct(pct)
    cap = CAP[basis]
    score = min(raw, cap)
    mu = (metric or "").upper()
    if basis == "hist":
        detail = f"自身历史 {pct*100:.0f}% 分位" + (f"（{mu}={value}）" if metric else "")
    elif basis == "peer":
        detail = f"行业（{peer_label or '同业'}）{pct*100:.0f}% 分位" + (f"（{mu}={value}）" if metric else "")
    else:
        detail = f"价格分位 {pct*100:.0f}%（近 3 年周线收盘）—— 非估值分位，上限 3 分"
    if raw > cap:
        detail += f"；原始 {raw} 分按 {basis} 档封顶 {cap}"
    return {"score": score, "basis": basis, "cap": cap, "pct": round(pct, 4),
            "raw": raw, "metric": metric, "value": value,
            "downgrade_confidence": basis == "price",
            "detail": detail}


BASIS_LABEL = {"hist": "自身历史分位", "peer": "同行业中位数",
               "price": "价格分位（替代）", "missing": "数据缺失"}
