# -*- coding: utf-8 -*-
"""每日决策总表：把「系统评分榜入选」与「结构买卖点」合成一张能回看的表。

为什么要有它：推送是瞬时的，手机上滑过去就没了；而这两套口径经常**不重叠**
（2026-12-22 实测：入选 4 只全无买点，有买点的 2 只都没进榜单），
只留推送的话，晚上回头根本还原不出「当天到底该做什么、依据是什么」。

输出：
- out/boards/board_YYYY-MM-DD.md（按日留档）
- out/boards/latest.md（最新一份，页面和接口都读它）

口径（不新增判断，只做归并）：
- 评分榜入选 = tier ∈ {core, candidate}（五闸全过），来自 out/autoscore.json
- 结构信号 = out/data.json 的 levels.*.rows，同票多级别取最短级别
- pending（结构未确认）单独列，不算可执行
"""

import datetime
import json
import os

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "out")


def _boards_dir():
    """按**当前** OUT 算目录，不缓存成模块常量。

    2026-12-22 审核发现：`BOARDS` 曾是模块级常量，测试 patch 了 `board.OUT`
    却没换掉 `BOARDS`，于是 `save()` 直接写生产 `out/boards/`，
    把当日归档覆盖成一行 "# t"（3 字节）。改成函数后，凡是能 patch OUT 的测试自动隔离。
    """
    return os.path.join(OUT, "boards")

LV_ORDER = {"day": 0, "week": 1, "month": 2}
LV_LABEL = {"day": "短线", "week": "中线", "month": "长线"}
TIER_LABEL = {"core": "核心", "candidate": "候选", "": "未入档"}
VERDICT_LABEL = {"exec": "可执行", "watch": "只观察", "blocked": "不可买"}


def _read(path):
    try:
        with open(path, "r", encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:                     # noqa: BLE001
        return {}


def signal_index(payload):
    """{code: 信号行}；同票多级别都有信号时取**最短级别**（最能马上执行的那个）。"""
    idx = {}
    for lv in ("day", "week", "month"):
        for r in ((payload.get("levels") or {}).get(lv) or {}).get("rows") or []:
            code = str(r.get("code") or "")
            if not code:
                continue
            cur = idx.get(code)
            if cur is None or LV_ORDER[lv] < LV_ORDER[cur.get("_lv")]:
                row = dict(r)
                row["_lv"] = lv
                idx[code] = row
    return idx


def price_state(sig):
    """现价相对买点区的位置：可执行性只由这一步决定，不由分数决定。"""
    try:
        price = float(sig.get("price"))
        bl = float(sig.get("buy_low"))
        bh = float(sig.get("buy_high"))
    except (TypeError, ValueError):
        return "数据不全", "回面板看"
    if price > bh:
        return "已过突破位", "不追，等回抽"
    if price < bl:
        return "未到买点", "挂定价买入等回抽"
    return "在买点区内", "可挂定价买入"


def verdict_of(tier, sig, state):
    """三档唯一判定：这一只**现在能不能下单**。分数不参与，价位与级别参与。

    exec    可执行：评分入档 + 结构买点已确认 + 不是日线档 + 没破止损 + 没冲过突破位
    watch   只观察：有买点但在买点区外/未确认/日线档（永久只观察），或入档但无买点
    blocked 不可买：已破止损、已冲过突破位（追高）、或既无买点也未入档

    "未到买点"仍算 exec —— 条件单本来就是挂在那里等回抽（见 条件单设置指南.md）。
    """
    if not sig:
        return "watch" if tier else "blocked"
    try:
        price, stop = float(sig.get("price")), float(sig.get("stop"))
    except (TypeError, ValueError):
        return "watch"
    if stop and price and price < stop:
        return "blocked"
    if sig.get("pending"):
        return "watch"
    if sig.get("_lv") == "day":            # 日线档回测负期望，永不允许开新仓
        return "watch"
    if state == "已过突破位":
        return "blocked"
    return "exec" if tier else "watch"


def build(date_str=None):
    """归并当天两套口径，返回可直接 JSON 化的 dict（不写盘）。"""
    today = date_str or datetime.date.today().isoformat()
    dom = _read(os.path.join(OUT, "autoscore.json"))
    payload = _read(os.path.join(OUT, "data.json"))
    rows = dom.get("rows") or []
    sigs = signal_index(payload)

    picks = []
    for r in rows:
        if r.get("tier") not in ("core", "candidate"):
            continue
        sig = sigs.get(str(r.get("code")))
        item = {
            "code": r.get("code"), "name": r.get("name"), "tier": r.get("tier"),
            "tier_label": TIER_LABEL.get(r.get("tier"), "—"),
            "total": r.get("total"), "base": r.get("base"),
            "confidence": r.get("confidence"), "industry": r.get("industry"),
            "state": None, "action": None, "sig": None,
        }
        if sig:
            st, act = price_state(sig)
            item.update({"state": st, "action": act,
                         "sig": {"level": LV_LABEL.get(sig.get("_lv"), ""),
                                 "type": sig.get("type"), "pending": bool(sig.get("pending")),
                                 "price": sig.get("price"), "buy_low": sig.get("buy_low"),
                                 "buy_high": sig.get("buy_high"), "stop": sig.get("stop"),
                                 "target": sig.get("target")}})
        else:
            item.update({"state": "无结构买点", "action": "只观察，不挂单"})
        item["verdict"] = verdict_of(item["tier"], sig, item["state"])
        item["verdict_label"] = VERDICT_LABEL[item["verdict"]]
        picks.append(item)

    pick_codes = {str(p["code"]) for p in picks}
    by_code = {str(r.get("code")): r for r in rows}
    signals, pending = [], []
    for code, sig in sigs.items():
        st, act = price_state(sig)
        sc = by_code.get(code) or {}
        entry = {"code": code, "name": sig.get("name"),
                 "level": LV_LABEL.get(sig.get("_lv"), ""), "type": sig.get("type"),
                 "price": sig.get("price"), "buy_low": sig.get("buy_low"),
                 "buy_high": sig.get("buy_high"), "stop": sig.get("stop"),
                 "target": sig.get("target"), "state": st, "action": act,
                 "score": sc.get("total"), "tier": sc.get("tier") or "",
                 "verdict": verdict_of(sc.get("tier") or "", sig, st),
                 "why": (sc.get("reasons") or ["未入档"])[0]}
        (pending if sig.get("pending") else signals).append(entry)
    signals.sort(key=lambda x: (x["level"], str(x["code"])))
    pending.sort(key=lambda x: str(x["code"]))

    return {
        "date": today,
        "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "score_generated_at": dom.get("generated_at"),
        "data_generated_at": payload.get("generated_at"),
        "pool_total": len(rows),
        "picks": picks,
        "signals": signals,
        "pending": pending,
        "cross": {
            "both": [p["code"] for p in picks if str(p["code"]) in sigs],
            "score_only": [p["code"] for p in picks if str(p["code"]) not in sigs],
            "signal_only": [s["code"] for s in signals if str(s["code"]) not in pick_codes],
            "exec": [p["code"] for p in picks if p["verdict"] == "exec"],
        },
    }


def _f(v, nd=2):
    try:
        return f"{float(v):.{nd}f}"
    except (TypeError, ValueError):
        return "—"


# ── 每日留痕：可执行数 + 当日在观察区的票（P1-6 / P1-7）──────────────
# 一个文件装两件事，因为它俩都是"按日一行"的轻量事实：
#   1. pending 转正/失效需要对比"昨天在观察区、今天怎么了"；
#   2. 空仓率需要"最近 N 个交易日可执行是不是一直 0"。
STATS_KEEP = 120


def _stats_path():
    return os.path.join(OUT, "daily_stats.json")


def load_stats():
    d = _read(_stats_path())
    return d if isinstance(d, dict) else {}


def record_stats(b, keep=STATS_KEEP):
    """把当天的判定结果留一行；同一天重复跑就覆盖（口径以后一次为准）。"""
    d = load_stats()
    d[b["date"]] = {
        "exec": len(b["cross"].get("exec") or []),
        "picks": len(b["picks"]),
        "signals": len(b["signals"]),
        "pending": len(b["pending"]),
        "pending_codes": {str(s["code"]): s.get("name") or "" for s in b["pending"]},
        "recorded_at": b["generated_at"],
    }
    if len(d) > keep:
        for k in sorted(d)[:len(d) - keep]:
            d.pop(k, None)
    os.makedirs(OUT, exist_ok=True)
    with open(_stats_path(), "w", encoding="utf-8") as fp:
        json.dump(d, fp, ensure_ascii=False, indent=2, sort_keys=True)
    return d[b["date"]]


def prev_record(date_str):
    """最近一个**早于** date 的记录（不是"昨天"：周末/假期/关机都可能没有）。"""
    d = load_stats()
    keys = sorted(k for k in d if k < str(date_str))
    if not keys:
        return None, None
    return keys[-1], d[keys[-1]]


def pending_changes(b):
    """昨日观察区 → 今天：哪些转正（进了正式信号）、哪些失效（两边都没有了）。

    只报这两类。仍在观察区的不报（没变化，推送里重复就是噪音）。
    """
    day, prev = prev_record(b["date"])
    if not prev:
        return [], [], None
    prev_codes = prev.get("pending_codes") or {}
    today_conf = {str(s["code"]) for s in b["signals"]}
    today_pend = {str(s["code"]) for s in b["pending"]}
    promoted = [(c, n) for c, n in prev_codes.items() if c in today_conf]
    dropped = [(c, n) for c, n in prev_codes.items() if c not in today_conf and c not in today_pend]
    return promoted, dropped, day


def exec_drought(days=5):
    """从最近一条记录往前数，连续"可执行 = 0"的交易日数。"""
    d = load_stats()
    n = 0
    for k in sorted(d, reverse=True):
        if int(d[k].get("exec") or 0) == 0:
            n += 1
        else:
            break
    return n


def render_md(b):
    c = b["cross"]
    exec_n = len(c.get("exec") or [])
    lines = [f"# 决策总表 {b['date']}", ""]
    score_t = b.get('score_generated_at') or '—'
    data_t = b.get('data_generated_at') or '—'
    gen_t = b['generated_at']
    lines.append(f"- 生成时间：{gen_t}")
    # 逐字段时点（P2-13）：这张表里的数不是同一秒出来的，各自标清来源时刻，
    # 免得对着"分数是上午的、买点区是昨天的"当同一份快照来决策。
    lines += ["", "**数据时点**", "",
              "| 字段 | 取数时刻 | 来自 |",
              "|---|---|---|",
              f"| 总分 / base / 档次 / 置信 / 否决 | {score_t} | 评分任务（out/autoscore.json） |",
              f"| 买点区 / 止损 / 目标 / 级别·类型 | {data_t} | 结构扫描（out/data.json） |",
              f"| 判定列（可执行 / 只观察 / 不可买） | {gen_t} | 本表生成时按当时价格算 |",
              f"| 状态、该怎么办（买点是否已触发） | {gen_t} | 本表生成时比价 |",
              f"| 持仓只数 / 行业集中 | 见持仓页 | state.json |", ""]
    lines.append(f"- 池内 {b['pool_total']} 只 · 入选 {len(b['picks'])} 只 · "
                 f"有买点的结构信号 {len(b['signals'])} 只 · 待确认 {len(b['pending'])} 只")
    lines.append(f"- **今日可执行 {exec_n} 只**（评分入档 + 买点已确认 + 非日线档 + 在买点区或等回抽）")
    lines.append(f"- 交集：既是入选又有买点 **{len(c['both'])} 只**"
                 f"（只有评分 {len(c['score_only'])} 只 / 只有结构 {len(c['signal_only'])} 只）")
    lines += ["", "> 评分回答「值不值得买」，结构回答「现在是不是买点」，"
                  "**判定列回答「今天能不能下单」**——三档：可执行 / 只观察 / 不可买。"
                  "这只是唯一要看的一列。", ""]

    lines += [f"## 一、系统评分入选　（评分时点 {score_t}）", ""]
    if not b["picks"]:
        lines += ["今天没有票过全部五道闸 —— 不是故障，门槛没降，空仓等待也是执行纪律。", ""]
    else:
        lines += ["| # | 代码 | 名称 | 总分 | base | 档次 | 置信 | 行业 | 结构 | 买点区 | 止损/目标 | 判定 | 现在该怎么办 |",
                  "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for i, p in enumerate(b["picks"], 1):
            s = p.get("sig") or {}
            struct = (f"{s.get('level','')}{s.get('type','')}"
                      + ("（未确认）" if s.get("pending") else "")) if s else "—"
            zone = f"{_f(s.get('buy_low'))} / {_f(s.get('buy_high'))}" if s else "—"
            risk = f"{_f(s.get('stop'))} / {_f(s.get('target'))}" if s else "—"
            lines.append(f"| {i} | {p['code']} | {p['name']} | {p['total']} | {p['base']} | "
                         f"{p['tier_label']} | {p['confidence']} | {p.get('industry') or '—'} | "
                         f"{struct} | {zone} | {risk} | **{p.get('verdict_label','—')}** | "
                         f"{p['action']}（{p['state']}） |")
        lines.append("")

    lines += [f"## 二、今日结构信号（不含待确认）　（结构时点 {data_t}）", ""]
    if not b["signals"]:
        lines += ["今天没有正式结构买点。", ""]
    else:
        lines += ["| 代码 | 名称 | 级别·类型 | 现价 | 买点区 | 止损/目标 | 状态 | 评分 | 判定 | 该怎么办 |",
                  "|---|---|---|---|---|---|---|---|---|---|"]
        for s in b["signals"]:
            lines.append(f"| {s['code']} | {s['name']} | {s['level']}{s['type']} | {_f(s['price'])} | "
                         f"{_f(s['buy_low'])} / {_f(s['buy_high'])} | {_f(s['stop'])} / {_f(s['target'])} | "
                         f"{s['state']} | {s['score'] if s['score'] is not None else '—'} | "
                         f"**{VERDICT_LABEL.get(s.get('verdict'), '—')}** | {s['action']} |")
        lines.append("")

    lines += ["## 三、结构未确认（观察区，不进推荐）", ""]
    if not b["pending"]:
        lines += ["无。", ""]
    else:
        lines += ["| 代码 | 名称 | 级别·类型 | 现价 | 需要先满足 |", "|---|---|---|---|---|"]
        for s in b["pending"]:
            lines.append(f"| {s['code']} | {s['name']} | {s['level']}{s['type']} | {_f(s['price'])} | "
                         f"先站上 {_f(s['buy_low'])} 并收在上方 |")
        lines.append("")

    lines += ["## 四、今日结论", ""]
    execs = [p for p in b["picks"] if p.get("verdict") == "exec"]
    if execs:
        lines.append(f"**今日可执行 {len(execs)} 只**（挂单口径见 条件单设置指南.md）：")
        for p in execs:
            s = p.get("sig") or {}
            lines.append(f"- {p['name']} {p['code']}（{p['tier_label']} {p['total']} 分）："
                         f"{p['action']}；触发 {_f(s.get('buy_low'))}，止损 {_f(s.get('stop'))}，"
                         f"目标 {_f(s.get('target'))}")
    else:
        watch_n = sum(1 for p in b["picks"] if p.get("verdict") == "watch")
        lines.append(f"**今天没有可执行标的（可执行 0 只，观察 {watch_n} 只）** —— "
                     "评分入选但没有确认买点，或有买点但没过评分闸；空仓等待也是执行纪律。")
    if c["signal_only"]:
        lines.append("")
        lines.append("只有结构、没过评分闸（可做但要知道它在评分上不合格）：")
        for s in b["signals"]:
            if str(s["code"]) in c["signal_only"]:
                lines.append(f"- {s['name']} {s['code']}（{s['score'] if s['score'] is not None else '—'} 分）"
                             f"：{s['why']}；结构{s['state']}，{s['action']}")
    lines += ["", "---", "", "以上为技术结构分析，不构成投资建议。"]
    return "\n".join(lines)


def save(b=None, date_str=None):
    """写 md：按日一份 + latest.md 副本；顺手记一行当日统计。返回 {path, latest, bytes}。"""
    b = b or build(date_str)
    boards = _boards_dir()
    os.makedirs(boards, exist_ok=True)
    md = render_md(b)
    path = os.path.join(boards, f"board_{b['date']}.md")
    latest = os.path.join(boards, "latest.md")
    for p in (path, latest):
        with open(p, "w", encoding="utf-8") as fp:
            fp.write(md)
    try:
        record_stats(b)
    except Exception:                        # noqa: BLE001
        pass                                 # 留痕失败不影响出表
    return {"path": path, "latest": latest, "bytes": len(md.encode("utf-8"))}


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None, help="YYYY-MM-DD")
    ap.add_argument("--print", action="store_true", help="打印不写盘")
    a = ap.parse_args()
    b = build(a.date)
    if a.print:
        print(render_md(b))
        return
    r = save(b)
    print(f"[board] {r['path']} ({r['bytes']} bytes)")
    print(f"[board] 入选 {len(b['picks'])} · 结构 {len(b['signals'])} · "
          f"待确认 {len(b['pending'])} · 交集 {len(b['cross']['both'])}")


if __name__ == "__main__":
    main()
