# -*- coding: utf-8 -*-
"""把结构信号翻译成人能执行的操作说明：怎么入、持多久、怎么出、赚多少走。"""

import exit_rules

LEVEL_META = {
    "day": {
        "label": "短线",
        "hold": "2–5 个交易日",
        "position": "1/4 仓，不加仓、不摊平",
        "style": "短线持有，不留过周末（除非已脱离成本 3% 以上）",
        "fail": "收盘跌破中枢上沿即为结构失效，次日无条件离场",
    },
    "week": {
        "label": "中线",
        "hold": "4–8 周",
        "position": "1/3 仓，分两次建（回抽一次、突破一次）",
        "style": "中线波段持有，中途不做差价，只在结构破坏时退出",
        "fail": "周线收盘跌破中枢上沿，次周不收回则离场",
    },
    "month": {
        "label": "长线",
        "hold": "3–6 个月",
        "position": "1/2 仓，分三次建（每回落 3% 补一次，最多三次）",
        "style": "长线持有，忽略日内波动，只在月线结构破坏时退出",
        "fail": "月线收盘跌破中枢上沿，或月线 MACD 死叉且价格新低",
    },
}


def build_plan(row, level):
    """返回 {'entry','hold','exit','expect','position','style','risk','state'}

    收益/回撤/盈亏比一律按**真实入场价**（回抽价，缺失时用触发价）算：
    现价常常已经离开买点区，用现价算出来的“预期收益”会误导人。
    """
    meta = LEVEL_META.get(level, LEVEL_META["day"])
    price = row["price"]
    bl, bh = row["buy_low"], row["buy_high"]
    stop, target = row["stop"], row["target"]
    ref = bl or row.get("trigger") or price
    up = (target / ref - 1) * 100
    down = (1 - stop / ref) * 100
    rr = up / down if down > 0 else 0

    t = row["type"]
    if t == "三买" and row.get("pending"):
        entry = (f"结构未确认：先等它重新站上 {bl:.2f} 并收在 {bl:.2f} 上方，"
                 f"再按回抽 {bl:.2f}（不破 {stop:.2f}）进；未站上之前不要买。")
    elif t == "三买":
        entry = (f"两个价位二选一：①回抽到 {bl:.2f} 附近不破（当日不新低于 {stop:.2f}）"
                 f"再进；②放量站上 {bh:.2f} 追进。禁止在两者中间位置买入。")
    elif t == "一买":
        entry = (f"等它不再创新低、并站上 {bl:.2f} 后进；下跌途中不接，"
                 f"背驰需盘中 MACD 绿柱缩短确认。")
    elif t == "突破前高":
        entry = f"放量站上 {bh:.2f} 且当日不回落至 {bl:.2f} 下方时进。"
    else:
        entry = f"等价格站稳 {bl:.2f} 以上再考虑。"

    if price > bh:
        state = "已过突破位，等回抽再看，不追"
    elif price < bl:
        state = "未到买点，挂单等回抽"
    else:
        state = "在买点区内，可分批"

    exit_txt = (f"止盈：参考目标 {target:.2f}（按 {ref:.2f} 入场约 +{up:.1f}%），到位先减半；"
                f"止损：{stop:.2f}（约 −{down:.1f}%），破了不留。{meta['fail']}")

    return {
        "entry": entry,
        "hold": meta["hold"],
        "exit": exit_txt,
        "exit_struct": exit_rules.describe(row, level),
        "expect": (f"按 {ref:.2f} 入场：参考目标 {target:.2f}（+{up:.1f}%）；"
                   f"风险 −{down:.1f}%；盈亏比 {rr:.1f}:1"),
        "ref": round(ref, 2),
        "position": meta["position"],
        "style": meta["style"],
        "state": state,
        "up_pct": round(up, 1),
        "down_pct": round(down, 1),
        "rr": round(rr, 1),
    }
