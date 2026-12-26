# -*- coding: utf-8 -*-
"""级别参数单一来源（口径中心）。

2026-12-21 代码审核发现：run/app/review/backtest 各自抄了一份，已经漂移
（复盘还在用 stop_zg 0.92/0.85 的旧值）。这里收口成一份，任何改参数只改本文件。

约定：
- LEVELS      生产口径，扫描 / 单票分析 / 复盘重算 都用它
- BACKTEST    回测口径 = 生产口径去掉"只影响可执行价位"的两项
              （breakout_cap 突破买封顶、max_signal_bar_pct 追高闸），
              保持历史回测数字可比；要验证这两项用 backtest.py --max-bar-pct
- M30        30 分钟级别只用于回测实验，不进生产
"""

LEVELS = {
    "day": {
        "key": "day",
        "label": "短线 · 日线",
        "short": "短线",
        "params": {"dist_cap": 0.12, "stop_zg": 0.968, "target_k": 1.5,
                   "lookback": 60, "zs_window": 40, "pull_window": 26,
                   "breakout_cap": 0.02, "max_signal_bar_pct": 5.0},
        "k_n": 320, "period": "day",
        "rise_window": 8, "rise_cap": 35,
        "overrides": {},
        "entry_gap": 0.08,
        "pull_watch_gap": 0.0,    # 短线不等回抽：日线回抽当天就该做完，等一天就变了
        "max_hold": 5, "warmup": 120,
    },
    "week": {
        "key": "week",
        "label": "中长线 · 周线",
        "short": "中线",
        "params": {"dist_cap": 0.28, "stop_zg": 0.97, "target_k": 2.0,
                   "lookback": 70, "zs_window": 26, "pull_window": 10,
                   "breakout_cap": 0.05, "max_signal_bar_pct": 9.5},
        "k_n": 200, "period": "week",
        "rise_window": 13, "rise_cap": 70,
        # 换手下限按 0 处理（2026-12-22）：换手率 = 成交额 / 流通市值，大盘蓝筹天然极低。
        # 实测 12-22 农业银行换手 0.11%、成交额 25.4 亿；工商银行 0.13%、29.2 亿 ——
        # 流动性完全够，用 0.2% 一刀切会把"周线三买 + 25 亿成交额"的票整片挡掉。
        # 流动性交给 min_amount（6000 万）衡量，别再用换手率。
        "overrides": {"price_max": 80.0, "min_amount": 6.0e7,
                      "max_turnover": 60.0, "min_turnover": 0.0},
        "entry_gap": 0.08,        # 现价距触发位超过这个比例就不算"明天能买"
        "pull_watch_gap": 0.20,   # 但在这个范围内 → 进"等回抽"清单，回抽到触发位再买
        "max_hold": 8, "warmup": 70,
    },
    "month": {
        "key": "month",
        "label": "长线 · 月线",
        "short": "长线",
        "params": {"dist_cap": 0.45, "stop_zg": 0.95, "target_k": 2.5,
                   "lookback": 60, "zs_window": 18, "pull_window": 6,
                   "breakout_cap": 0.06, "max_signal_bar_pct": 15.0},
        "k_n": 120, "period": "month",
        "rise_window": 6, "rise_cap": 120,
        # 换手下限同样按 0 处理（理由见 week）；月线级别已有成交额门槛 5000 万兜底
        "overrides": {"price_max": 120.0, "min_amount": 5.0e7,
                      "max_turnover": 80.0, "min_turnover": 0.0},
        "entry_gap": 0.08,
        "pull_watch_gap": 0.30,   # 月线一段离开中枢能走很远，等回抽的窗口放宽
        "max_hold": 6, "warmup": 60,
    },
    # 30F：笔中枢 ≈ 5F 级别（文档口径），只给回测/审计用，生产不进推荐
    "m30": {
        "key": "m30",
        "label": "30分钟 · 5F级别（实验）",
        "short": "30F",
        "params": {"dist_cap": 0.10, "stop_zg": 0.97, "target_k": 1.5,
                   "lookback": 60, "zs_window": 40, "pull_window": 26,
                   "breakout_cap": 0.02, "max_signal_bar_pct": 5.0},
        "k_n": 640, "period": "m30",
        "rise_window": 8, "rise_cap": 35,
        "overrides": {},
        "max_hold": 40, "warmup": 120,
    },
}

# 进推荐的级别（顺序即页面顺序）
LEVEL_KEYS = ("day", "week", "month")

# 回测不参与的参数：它们只改"可执行价位/是否剔除信号"，
# 参与回测会让历史结果与已公布基线不可比
_BT_SKIP = ("breakout_cap", "max_signal_bar_pct")


def get(level):
    """取某一级的完整配置；未知级别回落到短线。"""
    return LEVELS.get(level) or LEVELS["day"]


def label(level):
    return get(level)["label"]


def short(level):
    return get(level).get("short") or get(level)["label"]


def params(level):
    """生产参数（扫描 / 单票分析 / 复盘重算共用）。"""
    return dict(get(level)["params"])


def backtest_params(level):
    """回测参数：去掉只影响可执行价位的两项，保持与历史回测可比。"""
    p = dict(get(level)["params"])
    for k in _BT_SKIP:
        p.pop(k, None)
    return p


def meta(level):
    """回测用的元信息：period / k_n / max_hold / warmup / params。"""
    lv = get(level)
    return {"period": lv["period"], "k_n": lv["k_n"],
            "max_hold": lv["max_hold"], "warmup": lv["warmup"],
            "params": backtest_params(level)}
