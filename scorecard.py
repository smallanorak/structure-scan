# -*- coding: utf-8 -*-
"""打分卡：8 维 + 2 乘数 + 置信度 → base / total / 五道闸 → 档位建议（§5.2 / §5.8 / §5.9）。

纯函数，不碰网络、不碰文件。权重与门槛只在这里定义一份，别在别处另抄。
铁律：`base = Σ w × 分/5`，故"全 3 分 = 60 分"与权重怎么调无关。
"""
import datetime

# ── 权重（v1.2 决策：catalyst 10 / society 2 / supply 8）──
WEIGHTS = {
    "policy": 15, "demand": 15, "supply": 8, "moat": 10, "quality": 20,
    "valuation": 15, "return": 5, "society": 2, "catalyst": 10,
}

# ── 门槛（§5.2 五道闸，顺序即判定顺序）──
BASE_FLOOR = 60.0        # 质量底线：全打 3 分刚好 60
TOTAL_MIN = 70.0         # 总分闸
MUST = ("policy", "quality", "valuation")
MUST_MIN = 3
CONF_OK = ("A", "B")
CORE_BASE = 75.0
CAND_BASE = 70.0
CONF_A_DIMS = 9

# ── 乘数 ──
MULT_CROWD = {"low": 1.10, "mid": 1.00, "high": 0.70}
MULT_STYLE = {"tail": 1.05, "neutral": 1.00, "head": 0.85}
POS_MIN = 1.00           # 位置闸：两乘数连乘后不得低于 1.00

DIMS = tuple(WEIGHTS)    # 固定顺序，前端按它排

LABELS = {
    "policy": "政策与制度", "demand": "需求景气", "supply": "供给与产能",
    "moat": "竞争壁垒", "quality": "经营质量", "valuation": "估值安全边际",
    "return": "股东回报", "society": "社会与消费结构", "catalyst": "近期催化",
}

# 0/3/5 锚点（附录 A）：前端 tooltip 直接用这份文本，避免两处不一致
ANCHORS = {
    "policy": {0: "政策明确压制/退出", 3: "政策中性", 5: "政策明确支持且有落地文件"},
    "demand": {0: "需求萎缩、量价齐跌", 3: "需求平稳", 5: "渗透率 10–40% 或价差处历史高位"},
    "supply": {0: "产能严重过剩、价格战", 3: "供需基本平衡", 5: "产能出清、扩产受约束"},
    "moat": {0: "无壁垒、可替代", 3: "有一定切换成本", 5: "牌照/网络/成本曲线不可复制"},
    "quality": {0: "ROIC<WACC、现金流失血", 3: "ROIC 8–12%、现金流正常", 5: "ROIC>15% 且三年现金流/净利>80%"},
    "valuation": {0: "80% 分位以上", 3: "40–60 分位", 5: "30 分位以下且隐含预期不高"},
    "return": {0: "不分红或持续稀释", 3: "股息率 2–3%", 5: "股息率>4% 且分红稳定提升"},
    "society": {0: "一次性刺激", 3: "结构性但难量化", 5: "人口/渠道/观念驱动且报表可见"},
    "catalyst": {0: "无 / 已兑现", 3: "3–6 个月内有", 5: "3 个月内有可验证时点"},
}

VETOES = (
    ("delist", "退市风险 / 连续两年亏损且营收<1亿"),
    ("fraud", "财务造假、立案调查、审计非标"),
    ("pledge", "大股东质押>80% 或持续减持"),
    ("cashburn", "经营现金流连续 4 季为负且无融资能力"),
    ("dilute", "一年内定增/可转债摊薄>20%"),
    ("policy_no", "所处行业被政策明确限制"),
    ("overcapacity", "行业产能利用率<60% 且仍在扩产"),
    ("customer", "单一客户/单一产品占比>70%"),
    ("goodwill", "商誉占净资产>30%"),
    ("audit", "更换审计师且上年非标"),
    ("crowd_extreme", "成交额占比>90 分位且 20 日涨幅>60%"),
    ("price_crash", "近 60 日出现连续跌停/闪崩且原因未明"),
)


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def confidence(dims, thesis_ok=False):
    """置信度按"填了几维 + 有没有证伪条件"自动定，不允许手填 A 蒙混（§5.5）。"""
    scored = sum(1 for k in DIMS if dims and dims.get(k) is not None)
    if scored >= CONF_A_DIMS and thesis_ok:
        return "A"
    if scored >= 7:
        return "B"
    return "C"


def compute(dims, crowd="mid", style="neutral", confidence_level=None, thesis_ok=False,
            weights=None, must=None, cand_base=None, total_min=None, core_downgrade=None):
    """dims: {维度: 0..5}；返回 base/total/各闸/档位建议。

    缺维度按 0 计入 sum 但会拉低 confidence —— 不假装"没填就是中性"。

    `weights` / `must` 供 auto 模式使用（见 autoscore.py）：三个无法取数的维度
    （policy/supply/society）不参与分母，把 100 分重新归一给可测维度，
    否则自动评分永远比人工少 13 分，等于用同一道闸判两种口径。
    """
    w = dict(weights or WEIGHTS)
    must = tuple(must or MUST)
    # 两条闸线允许由 config.json 覆盖（review 的规避规则会写它们，见 review.apply_rule）。
    # 不覆盖时用模块常量，行为与以前完全一致。
    tb = TOTAL_MIN if total_min is None else float(total_min)
    cb = CAND_BASE if cand_base is None else float(cand_base)
    scored = {k: _f((dims or {}).get(k)) for k in DIMS}
    base = sum(w.get(k, 0) * scored[k] / 5.0 for k in DIMS)
    mc = MULT_CROWD.get(crowd, 1.00)
    style_used = style is not None                 # None = 调用方明说"没有风格数据"
    ms = MULT_STYLE.get(style, 1.00) if style_used else 1.00
    pos = mc * ms
    total = base * pos
    conf = confidence_level or confidence(dims, thesis_ok)
    gates, reasons = [], []

    # 顺序固定：三维闸 → 质量底线 → 总分闸 → 位置闸 → 确定性闸
    low = [k for k in must if scored[k] < MUST_MIN]
    gates.append({"key": "must", "name": "三维闸（" + "/".join(LABELS[k] for k in must) + "≥3）",
                  "ok": not low, "detail": ("、".join(LABELS[k] for k in low) + " 不足 3") if low else ""})
    if low:
        reasons.append("三维闸未过：" + "、".join(LABELS[k] for k in low) + "<3")
    gates.append({"key": "base", "name": f"质量底线 base≥{BASE_FLOOR:.0f}",
                  "ok": base >= BASE_FLOOR, "detail": f"base={base:.1f}"})
    if base < BASE_FLOOR:
        reasons.append(f"base {base:.1f} < {BASE_FLOOR:.0f}（全打 3 分正好 60，说明整体偏弱）")
    gates.append({"key": "total", "name": f"总分闸 total≥{tb:.0f}",
                  "ok": total >= tb, "detail": f"total={total:.1f}（base×{pos:.2f}）"})
    if total < tb:
        reasons.append(f"total {total:.1f} < {tb:.0f}")
    gates.append({"key": "pos",
                  "name": (f"位置闸 两乘数≥{POS_MIN:.2f}" if style_used
                           else f"位置闸 拥挤度≥{POS_MIN:.2f}（风格乘数未启用：无数据源）"),
                  "ok": pos >= POS_MIN,
                  "detail": (f"拥挤×风格={pos:.2f}" if style_used else f"拥挤={mc:.2f}")})
    if pos < POS_MIN:
        reasons.append(f"位置闸：{'拥挤×风格' if style_used else '拥挤度'}={pos:.2f} < {POS_MIN:.2f}"
                       "（筹码拥挤，等冷却）")
    gates.append({"key": "conf", "name": "确定性闸 confidence∈{A,B}",
                  "ok": conf in CONF_OK, "detail": f"confidence={conf}"})
    if conf not in CONF_OK:
        reasons.append(f"confidence={conf}（打分维数不足或缺证伪条件）")

    passed = all(g["ok"] for g in gates)
    if passed and base >= CORE_BASE and thesis_ok and conf in CONF_OK:
        tier = "core"
    elif passed and base >= cb:
        tier = "candidate"
    else:
        tier = ""
    core_note = None
    if tier == "core" and core_downgrade:
        # P1-5：估值只有价格分位（位置指标，不是估值）时，不允许单独撑起核心档。
        # 不是扣分，是**不许把位置当成便宜**——核心档要能扛住"买错了也拿得住"。
        tier, core_note = "candidate", str(core_downgrade)
        reasons.append("降为候选：" + core_note)
    return {
        "weights": w,
        "scored": scored,
        "base": round(base, 1),
        "crowd": crowd, "style": style, "pos_mult": round(pos, 3),
        "total": round(total, 1),
        "confidence": conf,
        "gates": gates,
        "verdict": "enter" if passed else "reject",
        "tier": tier,
        "core_downgraded": core_note,
        "reasons": reasons,
    }


def veto_hits(flags):
    """flags: {key: True}。返回命中项的中文说明列表（任一命中即 reject，不进池）。"""
    out = []
    flags = flags or {}
    for key, text in VETOES:
        if flags.get(key):
            out.append(text)
    return out


def judge(dims, crowd="mid", style="neutral", thesis_ok=False,
          confidence_level=None, veto_flags=None, weights=None, must=None,
          cand_base=None, total_min=None, core_downgrade=None):
    """完整判定：否决 → 打分 → 五道闸 → 档位。页面只需展示这里的结果。"""
    hits = veto_hits(veto_flags)
    res = compute(dims, crowd, style, confidence_level, thesis_ok, weights=weights, must=must,
                  cand_base=cand_base, total_min=total_min, core_downgrade=core_downgrade)
    res["veto_hits"] = hits
    if hits:
        res.update({"verdict": "reject", "tier": "", "reasons": ["一票否决：" + h for h in hits]})
    return res


def staleness(iso_date, days=90):
    """打分多久没复核了（季度复核，超期给黄条）。"""
    try:
        d = datetime.date.fromisoformat(str(iso_date)[:10])
    except Exception:                              # noqa: BLE001
        return None
    return (datetime.date.today() - d).days


def describe(dims):
    """一行摘要，给推送/列表用。"""
    return " · ".join(f"{LABELS[k]}{int(_f(dims.get(k)))}" for k in DIMS if dims and dims.get(k) is not None)
