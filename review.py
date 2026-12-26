# -*- coding: utf-8 -*-
"""当日复盘：拿早上 9:30 的扫描快照，和当天收盘的真实走势做比对。

产出：
  out/review/review_YYYYMMDD.json   当日复盘明细（大盘偏差 + 逐票偏差 + 规避建议）
  out/review/history.json           逐日累计，给规则引擎做统计
  out/review/rules.json             待采纳/已采纳的规避规则

用法：
  python review.py                  # 复盘今天
  python review.py --date 20261221
  python review.py --push           # 复盘并推送到已配置通道
"""
import argparse
import glob
import json
import os
import sys
import time

import data
import levels as levels_mod
import notify
import signals
import store

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "out")
SNAP = os.path.join(OUT, "snapshots")
REV = os.path.join(OUT, "review")
CACHE = os.path.join(BASE, ".cache")


def exec_base(state, code, signal_price):
    """复盘/归因的收益基准：优先用回填的成交价，没有才退回信号价。

    信号价是系统当时看到的价格，不是你的成交价。拿它当基准，
    等于把"没执行、晚执行、成交滑价"全算进策略偏差里 —— 策略对错和是否照做就分不开了。
    返回 (基准价, 来源标签)。
    """
    o = ((state or {}).get(str(code)) or {}).get("order") or {}
    try:
        v = float(o.get("fill_price"))
    except (TypeError, ValueError):
        v = 0.0
    if v > 0:
        return round(v, 3), "成交价"
    return signal_price, "信号价"

# 复盘口径与扫描共用 levels.py 一份（此前这里抄了旧值：周线止损 0.92、月线 0.85，
# 且缺 breakout_cap / max_signal_bar_pct，导致复盘"结构破坏"判定系统性偏松）
def _lv(level):
    lv = levels_mod.get(level)
    return {"period": lv["period"], "k_n": lv["k_n"], "label": lv["label"],
            "params": levels_mod.params(level)}

BUY_TYPES = ("一买", "二买", "三买")


def _read(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:  # noqa: BLE001
        return default


def _write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(obj, fp, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _cfg():
    return _read(os.path.join(BASE, "config.json"), {})


# ---------- 快照 ----------
def save_snapshot(payload, label="scan"):
    """落一份带时间戳的快照到 data/YYYYMMDD/，供收盘复盘比对。"""
    return store.save_json("scan", payload, note=label)


def _day_snapshots(date_str):
    """读某天的扫描快照：优先 data/<日期>/scan_*.json，兼容老的 out/snapshots。"""
    out = []
    try:
        day_dir = store.day_dir(date_str)
        for name in sorted(os.listdir(day_dir)):
            if not (name.startswith("scan_") and name.endswith(".json")):
                continue
            payload = _read(os.path.join(day_dir, name), None)
            if payload:
                out.append((name, payload))
    except Exception:  # noqa: BLE001
        pass
    if not out:
        for fp in sorted(glob.glob(os.path.join(SNAP, f"{date_str}_*.json"))):
            payload = _read(fp, None)
            if payload:
                out.append((os.path.basename(fp), payload))
    return out


# ---------- 单票偏差 ----------
def _over_cap(items):
    """追高闸检查：按**级别**取阈值（日 5 / 周 9.5 / 月 15），返回超标行。

    以前用全局 `max_signal_bar_pct`(5.0) 比所有级别，周线 5–9.5% 的正常信号天天被报"闸没生效"，
    这种误报到后来就没人看了 —— 检查本身比缺陷更危险。
    """
    out = []
    for x in items or []:
        cap = float((_lv(x.get("level") or "day").get("params") or {})
                    .get("max_signal_bar_pct") or 0)
        if cap and (x.get("bar_pct") or 0) > cap:
            out.append(x)
    return out


def _is_pending(m):
    """这一行是不是观察区（结构未确认）。

    P0 之后：type 仍是「三买」，靠 pending=True 标记；
    P0 之前的旧快照：type 写成「三买待确认」。两种都要认。
    """
    if not isinstance(m, dict):
        return False
    return bool(m.get("pending")) or ("待确认" in (m.get("type") or ""))


def _verdict(m, close_row, q):
    """返回 (结论, 偏差分 0-100, 说明)。"""
    m_type = m.get("type") or ""
    is_buy = m_type.startswith(BUY_TYPES)
    pending = _is_pending(m)
    buy_low = m.get("buy_low") or 0
    buy_high = m.get("buy_high") or 0
    stop = m.get("stop") or 0
    close = q["price"]
    low, high = q.get("low") or close, q.get("high") or close
    ret = (close - m["price"]) / m["price"] * 100 if m.get("price") else 0

    c_type = (close_row or {}).get("type") or ""
    c_still_buy = c_type.startswith(BUY_TYPES)

    hit = None
    if buy_low and low <= buy_low * 1.003:
        hit = "回抽买点已触及"
    if buy_high and high >= buy_high * 0.997:
        hit = "突破买点已触及"

    # 观察区先判：它本来就没进推荐名单，不能用"买点消失/跌破止损"给它记过
    if pending:
        if ret >= 3 and high >= (buy_high or close) * 0.995:
            return "走强偏保守", 45, f"待确认结构当日直接上攻 {ret:+.2f}%，确认条件给得太严"
        if hit and ret > 0:
            return "方向对未持有", 15, f"{hit}，收盘 {ret:+.2f}%（仍属观察区）"
        if ret > 0.5:
            return "方向对未持有", 12, f"收盘 {ret:+.2f}%，小幅走强但未到买点区"
        if ret <= -0.5:
            return "偏乐观", 40, f"判买点后当日 {ret:+.2f}%，未走强，结构待观察"
        return "维持观察", 10, f"收盘 {ret:+.2f}%，基本走平，等明日确认"

    # 结构破坏：收盘跌破止损 / 买点类型消失
    if stop and close <= stop:
        return "结构破坏", min(100, 60 + abs(ret) * 4), \
            f"收盘 {close} 已跌破止损 {stop}（当日 {ret:+.2f}%），原买点作废"
    if is_buy and not c_still_buy:
        return "结构破坏", 70, f"买点消失：收盘重算为「{c_type}」（当日 {ret:+.2f}%）"
    if not is_buy:
        if close_row and c_still_buy:
            return "转强漏单", 55, f"早上判「{m_type}」，收盘出现「{c_type}」，方向判反"
        if hit and ret > 0:
            return "方向对未持有", 15, f"{hit}，收盘 {ret:+.2f}%，结构仍在"
        return "维持观察", 10, f"早上判「{m_type}」，收盘仍「{c_type or m_type}」（{ret:+.2f}%）"

    if hit and ret > 0:
        return "方向对可执行", 5, f"{hit}，收盘 {ret:+.2f}%，按计划应已进场"
    if hit and ret <= 0:
        return "入场即亏", 50, f"{hit}，收盘 {ret:+.2f}%，买点质量偏弱"
    return "未触发", 20, f"未进入买点区（当日 {ret:+.2f}%），错过不算错"


def _recheck(code, level, quote):
    """收盘后按同一套参数重算结构（与扫描同口径：只用已收盘 K 线）。"""
    cfg = _lv(level)
    sym = quote["sym"]
    try:
        bars = data.fetch_kline(sym, n=cfg["k_n"], cache_dir=CACHE, period=cfg["period"])
    except Exception:  # noqa: BLE001
        return None
    if len(bars) < 50:
        return None
    try:                                    # 周/月线在周一~周五都带着"未走完的本周/本月"，先丢掉
        import run as run_mod
        closed = run_mod.last_closed_bars(bars, cfg["period"])
        if len(closed) >= 50:
            bars = closed
    except Exception:  # noqa: BLE001
        pass
    info, _ = signals.classify(bars, quote, cfg["params"])
    vr = signals.vol_ratio(bars, quote)
    sc, detail = signals.score(info, quote, vr, {})
    return {"type": info["type"], "score": sc, "stop": info["stop"],
            "buy_low": info["buy_low"], "buy_high": info["buy_high"], "detail": detail,
            "pending": bool(info.get("pending"))}


# ---------- 主流程 ----------
def run_review(date_str=None, push=False):
    date_str = date_str or time.strftime("%Y%m%d")
    snaps = _day_snapshots(date_str)
    if not snaps:
        return {"error": f"{date_str} 没有扫描快照，无法比对（快照从本次升级后开始积累）"}

    morning_name, morning = snaps[0]
    latest_name, latest = snaps[-1]
    # 基线优先认 09:30 开盘扫描，其次 09:00；都没有才退到当天最早一份并显式标注
    base_name = None
    for tag in ("_0930_", "_0900_"):
        base_name = next((n for n, _ in snaps if tag in n), None)
        if base_name:
            break
    baseline_note = ""
    if base_name:
        morning_name, morning = next((n, p) for n, p in snaps if n == base_name)
    else:
        baseline_note = f"未找到 09:30/09:00 基准快照，改用当天最早一份（{morning_name.split('_')[1][:2]}:{morning_name.split('_')[1][2:4]}）"

    # 1) 大盘偏差
    idx_m = {x["name"]: x for x in (morning.get("index") or [])}
    idx_c = {x["name"]: x for x in (latest.get("index") or [])}
    market = []
    for name, m in idx_m.items():
        c = idx_c.get(name) or m
        market.append({"name": name, "morning_pct": m.get("pct", 0), "close_pct": c.get("pct", 0),
                       "delta": round(c.get("pct", 0) - m.get("pct", 0), 2),
                       "flip": (m.get("pct", 0) > 0.15 and c.get("pct", 0) < -0.15)
                       or (m.get("pct", 0) < -0.15 and c.get("pct", 0) > 0.15)})

    # 2) 逐票偏差
    rows = []
    for lv in ("day", "week", "month"):
        block = (morning.get("levels") or {}).get(lv) or {}
        for m in block.get("rows") or []:
            rows.append((lv, m))
    syms = []
    for _k, m in rows:
        sym = m.get("sym") or (("sh" if m["code"][0] == "6" else "sz") + m["code"])
        if sym not in syms:
            syms.append(sym)
    quotes = {}
    for i in range(0, len(syms), 50):
        try:
            quotes.update(data.fetch_quotes(syms[i:i + 50]))
        except Exception:  # noqa: BLE001
            pass

    items = []
    hold_state = _read(os.path.join(BASE, "state.json"), {}) or {}

    for lv, m in rows:
        sym = m.get("sym") or (("sh" if m["code"][0] == "6" else "sz") + m["code"])
        q = quotes.get(sym)
        if not q or not q.get("price"):
            items.append({"code": m["code"], "name": m["name"], "level": lv,
                          "m_type": m.get("type"), "m_score": m.get("score"),
                          "verdict": "无行情", "dev": 0, "note": "收盘行情未取到"})
            continue
        re_row = _recheck(m["code"], lv, q)
        verdict, dev, note = _verdict(m, re_row, q)
        # 基准价优先用**回填的成交价**（见 exec_base）
        base_px, px_src = exec_base(hold_state, m["code"], m.get("price"))
        base_px = base_px or q["price"]
        items.append({
            "code": m["code"], "name": m["name"], "level": lv,
            "level_label": _lv(lv)["label"],
            "pending": _is_pending(m),
            "m_price": m.get("price"), "m_type": m.get("type"), "m_score": m.get("score"),
            "px_base": round(base_px, 3),
            "px_src": px_src,
            "bar_pct": m.get("bar_pct"),
            "m_buy_low": m.get("buy_low"), "m_buy_high": m.get("buy_high"),
            "m_stop": m.get("stop"), "m_target": m.get("target"),
            "close": round(q["price"], 2), "close_pct": round(q.get("pct", 0), 2),
            "day_high": q.get("high"), "day_low": q.get("low"),
            "ret": round((q["price"] - base_px) / base_px * 100, 2),
            "c_type": (re_row or {}).get("type"), "c_score": (re_row or {}).get("score"),
            "c_stop": (re_row or {}).get("stop"),
            "verdict": verdict, "dev": dev, "note": note,
        })
        time.sleep(0.2)

    # 3) 汇总：只统计**正式推荐**，观察区（结构未确认）单列，别污染命中率
    def cnt(v, pool):
        return sum(1 for x in pool if x["verdict"] == v)

    judged = [x for x in items if x["verdict"] != "无行情" and not x.get("pending")]
    watch_items = [x for x in items if x["verdict"] != "无行情" and x.get("pending")]
    bad = [x for x in judged if x["verdict"] in ("结构破坏", "转强漏单", "入场即亏")]
    good = [x for x in judged if x["verdict"] in ("方向对可执行", "方向对未持有")]
    summary = {
        "total": len(judged),
        "good": len(good),
        "bad": len(bad),
        "structure_broken": cnt("结构破坏", judged),
        "direction_wrong": cnt("转强漏单", judged),
        "too_optimistic": cnt("偏乐观", judged),
        "too_conservative": cnt("走强偏保守", judged),
        "not_triggered": cnt("未触发", judged),
        "hit_rate": round(len(good) / len(judged) * 100, 1) if judged else 0,
        "avg_dev": round(sum(x["dev"] for x in judged) / len(judged), 1) if judged else 0,
        "watch_total": len(watch_items),
        "watch_note": "观察区（结构未确认）不计入命中率" if watch_items else "",
        "px_filled": sum(1 for x in judged if x.get("px_src") == "成交价"),
        "px_note": ("偏差用成交价算" if any(x.get("px_src") == "成交价" for x in judged)
                    else "全部按信号价算（未回填成交价，偏差含“没执行/晚执行”的噪声）"),
    }
    big_dev = sorted([x for x in items if x["dev"] >= 45 and not x.get("pending")],
                     key=lambda x: -x["dev"])

    # P1 新增：口径一致性检查
    checks = []
    # 追高闸的阈值是**按级别**的（日线 5 / 周线 9.5 / 月线 15），拿全局 5.0 去比周线，
    # 每个周末都会误报一堆 —— 这条检查以前就是这么喊狼来了的，现在按级别取。
    over_cap = _over_cap(items)
    if over_cap:
        checks.append({"key": "追高闸未生效",
                       "detail": f"{len(over_cap)} 只信号当根涨幅超过本级阈值却被推荐："
                                 + "、".join(f"{x['code']}{x['name']}({x.get('level')}"
                                             f" {x.get('bar_pct')}%)" for x in over_cap[:5])})
    try:
        import app as app_mod
        held = _read(os.path.join(BASE, "state.json"), {}) or {}
        broken = []
        for code in list(held)[:8]:
            try:
                res = app_mod.analyze_code(code, ("day",))
                row = (res.get("levels") or {}).get("day") or {}
                if row.get("sell"):
                    broken.append(code + " " + (res.get("name") or ""))
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.2)
        if broken:
            checks.append({"key": "已购票结构转弱",
                           "detail": "三卖成立但仍在持有：" + "、".join(broken[:6])})
    except Exception as exc:  # noqa: BLE001
        checks.append({"key": "已购票检查失败", "detail": str(exc)[:80]})

    # 连续空仓提示（P1-7）：不是故障提醒，是"供给节奏"提醒 —— 别让人以为系统坏了
    try:
        import board as board_mod
        dry = board_mod.exec_drought(5)
        if dry >= 5:
            checks.append({"key": "连续空仓",
                           "detail": f"最近连续 {dry} 个交易日「可执行 = 0」。这不是故障："
                                     '日线档只观察、周线档信号本就稀少，入选票还要求同时有确认买点。'
                                     '如果你每天在等票，说明这套规则更适合「等」、不适合「打」，'
                                     "要不要放宽见 产品规则与完整度评估.md B8"})
    except Exception as exc:  # noqa: BLE001
        checks.append({"key": "空仓天数检查失败", "detail": str(exc)[:80]})

    # P2-11：每周一提醒"待盲评"归因。layer 只能人事后判，系统一猜就把事后解释写成规律。
    try:
        import db as _db
        pend = _db.attribution_pending(limit=500) if _db.available() else []
        if pend and time.localtime().tm_wday == 0:
            checks.append({"key": "待盲评归因",
                           "detail": f"有 {len(pend)} 条 T+5/T+20 归因的 layer 还是空的；"
                                     "周一批一次（面板归因区或 POST /api/v2/attribution/layer），"
                                     "不填的话归因表只能看超额、看不出原因"})
    except Exception as exc:  # noqa: BLE001
        checks.append({"key": "待盲评检查失败", "detail": str(exc)[:80]})
    report_checks = checks

    # 4) 存储体检 + 归因回填（DB 化后每天顺手做；不做就是攒垃圾）
    att_res, consistency = {}, {}
    try:
        import attribution as att_mod
        att_res = att_mod.backfill(limit=40)
        att_res["summary"] = att_mod.summary()
        if att_res.get("filled"):
            checks.append({"key": "归因已回填",
                           "detail": f"T+5/T+20 新增 {att_res['filled']} 条到期收益"
                                     f"（跳过 {att_res.get('skipped', 0)} 条未走满）"})
    except Exception as exc:  # noqa: BLE001
        checks.append({"key": "归因回填失败", "detail": str(exc)[:80]})
    try:
        import db as db_mod
        if db_mod.available():
            import migrate as migrate_mod
            _v = migrate_mod.verify()
            consistency = {"json_items": _v["json_items"], "db_codes": _v["db_codes"],
                           "diff_count": _v["diff_count"], "diffs": _v["diffs"][:5]}
            if _v["diff_count"]:
                checks.append({"key": "存储不一致",
                               "detail": f"DB 最新状态与 universe.json 有 {_v['diff_count']} 处不同："
                                         + "；".join(d["code"] + " " + d["why"]
                                                    for d in _v["diffs"][:3])
                                         + "（跑 python migrate.py --verify 看全量）"})
        else:
            consistency = {"skipped": "DB 不可用，未体检"}
    except Exception as exc:  # noqa: BLE001
        checks.append({"key": "存储体检失败", "detail": str(exc)[:80]})

    # 5) 报告归档清理（2026-12-22 加）：out/scan_*.json|html 每次扫描都新生成一对，
    #    以前没有任何清理，一天能堆 30–60 对。这里每晚顺手清一次，只删过期日期。
    reports = {}
    try:
        import store as store_mod
        reports = store_mod.prune_reports()
        if reports.get("removed"):
            checks.append({"key": "报告已清理",
                           "detail": f"删掉 {reports['removed']} 个过期扫描报告，释放 {reports['mb']} MB"
                                     f"（保留最近 {reports['days_kept']} 天）"})
    except Exception as exc:  # noqa: BLE001
        checks.append({"key": "报告清理失败", "detail": str(exc)[:80]})

    # 6) 决策总表（2026-12-22 加）：把当天「评分入选」和「结构买点」归并成一份可回看的 md。
    #    推送是瞬时的，两套口径又常常不重叠，只靠推送事后还原不出当天依据。
    total_board = {}
    try:
        import board as board_mod
        iso = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"
        b = board_mod.build(iso)
        r = board_mod.save(b)
        total_board = {"path": r["path"], "bytes": r["bytes"],
                       "picks": len(b["picks"]), "signals": len(b["signals"]),
                       "pending": len(b["pending"]), "both": len(b["cross"]["both"])}
        checks.append({"key": "决策总表已生成",
                       "detail": f"入选 {len(b['picks'])} · 有买点 {len(b['signals'])} · "
                                 f"待确认 {len(b['pending'])} · 两者同时成立 {len(b['cross']['both'])} 只"})
    except Exception as exc:  # noqa: BLE001
        checks.append({"key": "决策总表生成失败", "detail": str(exc)[:80]})

    rules = _make_rules(summary, market, big_dev)
    try:
        trend_res = trend(20)
    except Exception as exc:                       # noqa: BLE001
        trend_res = {"error": str(exc)[:80]}
    report = {"date": date_str, "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
              "morning_snapshot": morning_name, "close_snapshot": latest_name,
              "baseline_note": baseline_note,
              "market": market, "summary": summary, "items": items,
              "checks": report_checks,
              "attribution": att_res, "consistency": consistency,
              "reports": reports, "board": total_board, "trend": trend_res,
              "big_deviation": [x["code"] + " " + x["name"] for x in big_dev],
              "suggestions": rules}

    _write(os.path.join(REV, f"review_{date_str}.json"), report)
    _append_history(report, big_dev, market)
    _merge_rules(rules)
    _write(os.path.join(REV, "latest.json"), report)

    # 按日期归档一份：data/YYYYMMDD/review_HHMM.json
    try:
        store.save_json("review", report, date_str=date_str)
    except Exception as exc:  # noqa: BLE001
        print(f"[archive] 复盘归档失败：{exc}")

    if push:
        try:
            notify.send(_format(report))
        except Exception as exc:  # noqa: BLE001
            print(f"[push] 失败：{exc}")
    return report


def _append_history(report, big_dev, market):
    path = os.path.join(REV, "history.json")
    hist = _read(path, [])
    hist = [h for h in hist if h.get("date") != report["date"]]
    hist.append({"date": report["date"], "summary": report["summary"],
                 "flip": any(m["flip"] for m in market),
                 "big": [x["verdict"] for x in big_dev]})
    hist = sorted(hist, key=lambda h: h["date"])[-60:]
    _write(path, hist)
    return hist


def _norm_date(d):
    """日期统一成 YYYY-MM-DD。daily_stats 用带横线，history.json 用 8 位数字，
    两边不归一会把同一个交易日算成两行（2026-12-22 踩过）。"""
    d = str(d or "").strip()
    if len(d) == 8 and d.isdigit():
        return f"{d[:4]}-{d[4:6]}-{d[6:]}"
    return d


def trend(days=20):
    """近 N 个记录日的趋势（P2-10）：可执行 / 入选 / 有买点 / 命中率 / 平均偏差。

    三份数据按日期并集拼，各管一段，谁也不替代谁：
    - `out/daily_stats.json`（board 每日留痕）：可执行、入选、有买点、待确认
    - `out/review/history.json`：命中率、平均偏差（只有做过复盘的日子才有）
    - `attribution.summary()`：T+5/T+20 平均超额（整体口径，不按日拆）

    为什么要它：单日报告永远看不出"这套规则到底有没有在给票"——
    连续 20 天可执行 0 和 20 天里 8 天有票，是完全不同的一件事。
    """
    import board as board_mod
    stats = board_mod.load_stats()
    hist_rows = _read(os.path.join(REV, "history.json"), []) or []
    hist = {}
    for h in hist_rows:
        if isinstance(h, dict) and h.get("date"):
            hist[_norm_date(h["date"])] = h.get("summary") or {}
    stats = {_norm_date(k): v for k, v in stats.items()}
    dates = sorted(set(stats) | set(hist))[-days:]
    rows = []
    for d in dates:
        st, h = stats.get(d) or {}, hist.get(d) or {}
        rows.append({"date": d, "exec": st.get("exec"), "picks": st.get("picks"),
                     "signals": st.get("signals"), "pending": st.get("pending"),
                     "hit_rate": h.get("hit_rate"), "avg_dev": h.get("avg_dev"),
                     "good": h.get("good"), "bad": h.get("bad")})
    reviewed = [r for r in rows if r["hit_rate"] is not None]
    att = {}
    try:
        import attribution as att_mod
        att = {"T5": att_mod.summary(window="T5"), "T20": att_mod.summary(window="T20")}
    except Exception:                              # noqa: BLE001
        att = {}
    return {
        "days": days, "rows": rows,
        "n_days": len(rows),
        "exec_days": sum(1 for r in rows if (r["exec"] or 0) > 0),
        "exec_total": sum((r["exec"] or 0) for r in rows),
        "picks_total": sum((r["picks"] or 0) for r in rows),
        "reviewed_days": len(reviewed),
        "hit_rate_avg": (round(sum(r["hit_rate"] for r in reviewed) / len(reviewed), 1)
                         if reviewed else None),
        "avg_dev_avg": (round(sum(r["avg_dev"] for r in reviewed) / len(reviewed), 1)
                        if reviewed else None),
        "attribution": att,
    }


def _make_rules(summary, market, big_dev):
    """把当日偏差翻译成可执行的规避规则。

    样本太少时不出阈值类建议：4 只里坏 2 只就等于"50% 破坏"，
    照着调参会把参数调歪（评分与收益本就无正相关，见 理论漏洞审计.md）。
    """
    rules = []
    if not summary["total"]:
        return rules
    s = summary
    if s["total"] < 8:                       # 样本不足只做记录，不建议改配置
        return rules
    if s["structure_broken"] >= max(2, s["total"] * 0.25):
        rules.append({
            "id": "raise_cand_base", "type": "config", "key": "cand_base", "value": 72,
            "title": "候选线从 70 抬到 72",
            "why": f"当日 {s['structure_broken']}/{s['total']} 只买点被破坏（{s['structure_broken'] / s['total'] * 100:.0f}%），"
                   "说明结构证据不够硬，抬高分门槛先砍弱票。"
                   "（写的是 cand_base，autoscore 每次评分都会读它，改完立即生效；"
                   "旧的 min_score 不参与筛选，已废弃不用。）",
        })
    if s["too_conservative"] >= 2:
        rules.append({
            "id": "loosen_confirm", "type": "note",
            "title": "待确认票允许在上沿上方 1% 内小仓试探",
            "why": f"当日 {s['too_conservative']} 只「待确认」直接走强，确认条件（重新站上 ZG）过严，"
                   "等确认时已损失 3% 以上空间。",
        })
    if s["too_optimistic"] >= 2:
        rules.append({
            "id": "tighten_pending", "type": "note",
            "title": "「待确认」且量比 < 1 时不列入短线首选",
            "why": f"当日 {s['too_optimistic']} 只「待确认」判完就熄火，属于无量假突破。",
        })
    if any(m["flip"] for m in market):
        rules.append({
            "id": "market_flip_filter", "type": "config", "key": "env_filter",
            "value": {"enabled": True, "index_drop_max": -1.0},
            "title": "开启大盘反向过滤：指数跌超 1% 当日短线只观察",
            "why": "早盘指数方向与收盘相反，个股买点在大盘反转日极易失效。",
        })
    if s["not_triggered"] >= max(3, s["total"] * 0.5):
        rules.append({
            "id": "widen_buyzone", "type": "note",
            "title": "买点区放宽到 ZG×0.995 起算",
            "why": f"当日 {s['not_triggered']}/{s['total']} 只根本没到买点区，报价脱离了可执行区间。",
        })
    return rules


def visible_rules(cur=None):
    """只返回"采纳了真会生效"的规则，历史脏数据在这里挡住。

    背景：`raise_min_score`（写 `min_score`）是 P0 前留下的死规则——写了也不参与筛选。
    代码里已停用，但 `rules.json` 里那条记录还在，页面照样显示「将写入 min_score = 62」，
    点采纳又会被白名单拒。所以在展示层过滤：config 类规则的 key 不在 ALLOWED_KEYS 就不露脸。
    """
    cur = cur if cur is not None else _read(os.path.join(REV, "rules.json"), {"rules": []})
    out = []
    for r in (cur.get("rules") or []):
        if r.get("type") == "config" and r.get("key") not in ALLOWED_KEYS:
            continue                                  # 死键，历史遗留，不展示
        if r.get("status") == "superseded":
            continue
        out.append(r)
    return out


def _merge_rules(rules):
    path = os.path.join(REV, "rules.json")
    cur = _read(path, {"rules": []})
    known = {r["id"]: r for r in cur.get("rules", [])}
    for r in rules:
        old = known.get(r["id"])
        if old:
            old.update({"title": r["title"], "why": r["why"], "value": r.get("value"),
                        "last_seen": time.strftime("%Y-%m-%d %H:%M")})
            old["count"] = old.get("count", 1) + 1
        else:
            r["status"] = "proposed"
            r["count"] = 1
            r["last_seen"] = time.strftime("%Y-%m-%d %H:%M")
            cur.setdefault("rules", []).append(r)
    _write(path, cur)
    return cur


# 只有这些键允许被规避规则写进 config.json：都必须**真的被读取、真的改变行为**。
# 曾经的 min_score 是死键（跑分不按它筛），采纳了也不生效 —— 已停用，别再放进来。
ALLOWED_KEYS = {"cand_base", "total_min", "min_rr", "max_price_rise_7d", "env_filter"}
# 数值键的合法区间：cand_base 上限 75 是硬约束 —— 超过核心线（CORE_BASE=75）
# 会出现"候选比核心更难进"的语义倒挂。
NUM_RANGE = {"cand_base": (60.0, 75.0), "total_min": (60.0, 90.0),
             "min_rr": (0.5, 3.0), "max_price_rise_7d": (10.0, 80.0)}


def apply_rule(rule_id):
    """采纳一条规则：白名单参数直接写进 config.json。"""
    path = os.path.join(REV, "rules.json")
    cur = _read(path, {"rules": []})
    rule = next((r for r in cur.get("rules", []) if r["id"] == rule_id), None)
    if not rule:
        return {"error": "规则不存在"}
    if rule.get("type") != "config":
        rule["status"] = "acknowledged"
        rule["applied_at"] = time.strftime("%Y-%m-%d %H:%M")
        _write(path, cur)
        return {"ok": True, "mode": "acknowledged", "rule": rule}

    key = rule.get("key")
    if key not in ALLOWED_KEYS:
        return {"error": f"参数 {key} 不在可写白名单里（该参数不参与筛选或已停用），拒绝写入 config.json"}
    if key in NUM_RANGE:
        lo, hi = NUM_RANGE[key]
        try:
            v = float(rule.get("value"))
        except (TypeError, ValueError):
            return {"error": f"{key} 的值需为数字"}
        if not (lo <= v <= hi):
            return {"error": f"{key} 只能在 {lo:g}–{hi:g} 之间（超出会破坏档位语义），拒绝写入"}

    cfg_path = os.path.join(BASE, "config.json")
    cfg = _read(cfg_path, {})
    cfg[key] = rule["value"]
    _write(cfg_path, cfg)
    rule["status"] = "applied"
    rule["applied_at"] = time.strftime("%Y-%m-%d %H:%M")
    _write(path, cur)
    return {"ok": True, "mode": "applied", "key": rule["key"], "value": rule["value"]}


def _hhmm(name):
    """20261221_0900_盘前推荐 → 09:00"""
    try:
        t = name.split("_")[1]
        return f"{t[:2]}:{t[2:4]}"
    except Exception:  # noqa: BLE001
        return "—"


def _format(report):
    s = report["summary"]
    sep = "─" * 20
    mk = " / ".join(f"{m['name'][:4]} {m['close_pct']:+.2f}%" for m in report["market"][:2])
    lines = ["结构选股台 · 当日复盘",
             notify.stamp(report.get("generated_at")),
             sep,
             f"区间　{_hhmm(report['morning_snapshot'])} 早盘 → {_hhmm(report['close_snapshot'])} 收盘",
             f"大盘　{mk}",
             f"研判　{s['total']} 条 · 走对 {s['good']} · 走坏 {s['bad']} · 未触发 {s['not_triggered']}",
             f"质量　命中率 {s['hit_rate']}% · 平均偏差 {s['avg_dev']}"]
    lines.append(f"偏差基准　{s.get('px_note') or '信号价'}"
                 + (f"（{s['px_filled']} 只用了成交价）" if s.get("px_filled") else ""))
    if report.get("baseline_note"):
        lines.append(f"⚠ {report['baseline_note']}")

    big = [it for it in report["items"] if it["dev"] >= 45]
    if big:
        lines.append(sep)
        lines.append(f"偏差大的 {len(big)} 只")
        for it in big:
            lines.append(f"· {it['name']} {it['code']}｜{it['level_label']}｜{it['verdict']}")
            lines.append(f"  {it['note']}")
    else:
        lines.append(sep)
        lines.append("偏差大的　无（今日判定与走势一致）")

    if report["suggestions"]:
        lines.append(sep)
        lines.append("规避建议")
        for i, r in enumerate(report["suggestions"], 1):
            lines.append(f"{i}. {r['title']}")

    tr = report.get("trend") or {}
    if tr.get("rows"):
        lines.append(sep)
        lines.append(f"近 {tr['n_days']} 个记录日")
        lines.append(f"供给　可执行 {tr['exec_days']} 天 / 共 {tr['exec_total']} 只"
                     f"；入选合计 {tr['picks_total']} 只")
        if tr.get("reviewed_days"):
            lines.append(f"质量　复盘 {tr['reviewed_days']} 天 · 平均命中率 {tr['hit_rate_avg']}%"
                         f" · 平均偏差 {tr['avg_dev_avg']}")
        else:
            lines.append("质量　还没有可比的复盘日")
        for w in ("T5", "T20"):
            a = (tr.get("attribution") or {}).get(w) or {}
            if a.get("n"):
                lines.append(f"归因　{w} 样本 {a['n']} · 平均超额 {a['avg_excess']:+.2f}%"
                             f" · 跑赢基准 {a.get('beat_rate')}%")
        lines.append("（可执行=判定为可执行且有结构买点；入选=过闸入档，不等于今天能买）")

    lines.append(sep)
    lines.append("以上为技术结构分析，不构成投资建议。")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None)
    ap.add_argument("--push", action="store_true")
    ap.add_argument("--apply", default=None, help="采纳指定规则 id")
    args = ap.parse_args()
    if args.apply:
        print(json.dumps(apply_rule(args.apply), ensure_ascii=False))
        return
    rep = run_review(args.date, push=args.push)
    if rep.get("error"):
        print(rep["error"])
        return
    print(json.dumps(rep["summary"], ensure_ascii=False))
    for it in rep["items"]:
        print(f"  {it['level_label']} {it['name']}{it['code']} 早{it['m_type']} → "
              f"收{it['close']}({it['ret']:+.2f}%) {it['verdict']} 偏差{it['dev']}")
    for r in rep["suggestions"]:
        print(f"  建议 {r['id']}：{r['title']}")


if __name__ == "__main__":
    main()
