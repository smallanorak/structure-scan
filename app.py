# -*- coding: utf-8 -*-
"""本地 Web 应用：荐股列表 + 单票操作说明 + 已购/观望标签 + 到价提醒。

启动：
  python app.py            # 自动打开浏览器 http://127.0.0.1:8765
  python app.py --port 9000
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import data
import attribution
import autoscore
import board
import db as db_mod
import holding
import levels as levels_mod
import migrate as migrate_mod
import monitor as monitor_mod
import notify
import plan as plan_mod
import pool as pool_mod
import review as review_mod
import scorecard
import signals
import store
import valuation

def _base_dir():
    """打包成 exe 后，可写数据（out/state/config）跟着 exe 走，不进临时目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


BASE = _base_dir()
RES = getattr(sys, "_MEIPASS", BASE)
OUT = os.path.join(BASE, "out")
WEB = os.path.join(RES, "web")
STATE = os.path.join(BASE, "state.json")
CACHE = os.path.join(BASE, ".cache")
CONFIG = os.path.join(BASE, "config.json")
LOGS = os.path.join(BASE, "logs")
MON_STATE = os.path.join(OUT, "monitor_state.json")
PUSH_STATE = os.path.join(OUT, "push_state.json")

# 单票分析用的级别参数：与扫描、复盘共用 levels.py 一份，勿在本文件另抄
ANALYZE_LEVELS = {
    k: {"period": levels_mod.get(k)["period"], "k_n": levels_mod.get(k)["k_n"],
        "params": levels_mod.params(k)}
    for k in levels_mod.LEVEL_KEYS
}
ANALYZE_LEVEL_SET = tuple(ANALYZE_LEVELS)

_lock = threading.Lock()


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:  # noqa: BLE001
        return default


def _write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(obj, fp, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def log(msg):
    """pythonw 没有控制台，把运行痕迹落到 logs/app-YYYYMMDD.log。"""
    try:
        os.makedirs(LOGS, exist_ok=True)
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n"
        with open(os.path.join(LOGS, f"app-{time.strftime('%Y%m%d')}.log"),
                  "a", encoding="utf-8") as fp:
            fp.write(line)
    except Exception:  # noqa: BLE001
        pass


def cfg():
    return _read_json(CONFIG, {})


def api_token():
    """首次启动自动生成写接口口令，避免局域网裸奔。"""
    c = cfg()
    tk = (c.get("api_token") or "").strip()
    if tk:
        return tk
    tk = secrets.token_hex(8)
    c["api_token"] = tk
    try:
        _write_json(CONFIG, c)
    except Exception:  # noqa: BLE001
        pass
    return tk


def _lan_ip():
    """本机在局域网的 IP，用来提示手机访问地址。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("223.5.5.5", 80))
        return s.getsockname()[0]
    except Exception:  # noqa: BLE001
        return "127.0.0.1"
    finally:
        s.close()


# ---------- 自动刷新（开盘 / 收盘） ----------
_RUN = {"refreshing": False, "last": None, "fired": set(), "last_ok_ts": 0}
_RUN_LOCK = threading.Lock()
PORT = [8765]


def start_refresh(reason="手动", push=False):
    with _RUN_LOCK:
        if _RUN["refreshing"]:
            log(f"[scan:{reason}] 跳过：上一轮还在跑")
            return False
        # 自动触发的三个入口（启动补跑 / 09:00 盘前 / 09:30 开盘）常常挨在一起：
        # 开机晚了 9:07 补跑一次，9:30 又要跑，等于同一份 K 线拉两遍，白等 2 分钟。
        ok_at = _RUN.get("last_ok_ts") or 0
        if reason in ("启动补跑", "盘前", "开盘") and time.time() - ok_at < 600:
            log(f"[scan:{reason}] 跳过：{int(time.time() - ok_at)}s 前刚扫过")
            return False
        _RUN["refreshing"] = True

    def work():
        tail, ok, kept = "", False, False
        try:
            if getattr(sys, "frozen", False):
                # exe 内没有脚本可调，直接进程内跑
                import run as run_mod
                res = run_mod.run_all(run_mod.load_cfg(), reason=reason)
                kept = bool(res.get("kept_previous")) if isinstance(res, dict) else False
                ok = True
                tail = "进程内扫描完成"
            else:
                cmd = [sys.executable, os.path.join(BASE, "run.py"), "--all",
                       "--reason", reason]
                flags = 0x08000000 if os.name == "nt" else 0  # 不弹黑窗
                proc = subprocess.run(cmd, cwd=BASE, capture_output=True, text=True,
                                      encoding="utf-8", errors="ignore",
                                      creationflags=flags, timeout=2400)
                ok = proc.returncode == 0
                out = (proc.stdout or "") + (proc.stderr or "")
                tail = out[-600:]
                kept = "沿用上一交易日结果" in out
                log(f"[scan:{reason}] rc={proc.returncode} kept_previous={kept}\n{out[-2000:]}")
        except Exception as exc:  # noqa: BLE001
            tail = f"{exc}"
            log(f"[scan:{reason}] 异常 {exc}")
        finally:
            with _RUN_LOCK:
                _RUN["refreshing"] = False
                if ok:
                    _RUN["last_ok_ts"] = time.time()
                _RUN["last"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                "reason": reason, "ok": ok, "tail": tail}
        payload = _read_json(os.path.join(OUT, "data.json"), {}) or {}
        # 快照由 run.py 直接落到 data/YYYYMMDD/scan_*.json（盘前沿用旧结果时不落）
        if ok and not kept and "收盘" in reason:
            def _kl(p=payload):
                try:
                    log(f"[kline] 快照 {archive_kline(p)}")
                except Exception as exc:  # noqa: BLE001
                    log(f"[kline] 失败 {exc}")
            threading.Thread(target=_kl, daemon=True).start()
        if push and ok:
            for lv in ("day", "week"):
                block = (payload.get("levels") or {}).get(lv)
                if not block:
                    continue
                try:
                    _push_once(lv, block, notify.format_scan(block))
                except Exception as exc:  # noqa: BLE001
                    log(f"[push:{lv}] {exc}")
        # 持仓建议：开盘和收盘各推一次（盘中只在结构转弱时由盯盘线程单独提醒）
        if push and ok and ("开盘" in reason or "收盘" in reason):
            try:
                _push_autoscore()
            except Exception as exc:  # noqa: BLE001
                log(f"[push:autoscore] {exc}")
            try:
                adv = advice_all(force=True)
                if adv.get("items"):
                    text = holding.format_text(adv["items"], when=adv["generated_at"],
                                               industry_of=_industry_map())
                    _push_once("holdings", {"generated_at": adv["generated_at"],
                                            "rows": adv["items"]}, text)
            except Exception as exc:  # noqa: BLE001
                log(f"[push:holdings] {exc}")
    threading.Thread(target=work, daemon=True).start()
    return True


def _push_once(key, block, text):
    """内容没变化就不重复打扰：9:00 与 9:30 名单价位一致时只发第一条。

    指纹只算**真正发出去了的推荐行**：观察区（pending）和短线仅观察档不发，
    把它们算进指纹会导致"正文一模一样的重复推送"。
    """
    sent_rows = [r for r in (block.get("rows") or [])
                 if not r.get("pending") and not r.get("watch_only")]
    sig = hashlib.md5(json.dumps(
        [block.get("generated_at", "")[:10], sent_rows], ensure_ascii=False,
        sort_keys=True).encode("utf-8")).hexdigest()
    st = _read_json(PUSH_STATE, {})
    if st.get(key) == sig:
        log(f"[push:{key}] 内容与上次一致，跳过")
        return False
    ok, info = notify.send(text)
    if ok:
        st[key] = sig
        _write_json(PUSH_STATE, st)
        try:
            store.save_text("push", text, note=key)
        except Exception as exc:  # noqa: BLE001
            log(f"[push:{key}] 归档失败 {exc}")
    log(f"[push:{key}] {info}")
    return True


def start_review(push=True):
    """18:00 当日复盘（也可手动触发）。"""
    def work():
        try:
            rep = review_mod.run_review(push=push)
            with _RUN_LOCK:
                _RUN["last_review"] = rep.get("error") or "ok"
            log(f"[review] {rep.get('error') or 'ok'}")
        except Exception as exc:  # noqa: BLE001
            with _RUN_LOCK:
                _RUN["last_review"] = f"失败：{exc}"
            log(f"[review] 失败 {exc}")
    threading.Thread(target=work, daemon=True).start()
    return True


_LV_ORDER = {"day": 0, "week": 1, "month": 2}


def _signal_index():
    """{code: 结构信号行}：同一只票多级别都有信号时取**最短级别**（最能马上执行的那个）。

    实现放在 board.py（总表和推送共用一份口径，避免两处判定漂移）。
    """
    payload = _read_json(os.path.join(OUT, "data.json"), {}) or {}
    return board.signal_index(payload)


def _push_autoscore():
    """把「系统评分榜」的入选清单推进手机。

    只在开盘/收盘槽调用（盘中每 15 分钟推一遍评分没有意义 —— 分数一天不会变）。
    正文会顺带带上结构买点（有就附三价和"现在能不能挂"，没有就明写只观察），
    这样手机上一条消息就能决定要不要去券商挂条件单。
    """
    data = _read_json(os.path.join(OUT, "autoscore.json"), {}) or {}
    rows = data.get("rows") or []
    if not rows:
        log("[push:autoscore] 还没有评分结果，跳过（先跑一次评分或等 08:50 定时评分）")
        return False
    picks = [r for r in rows if r.get("tier") in ("core", "candidate")]
    sigs = _signal_index()
    hold_codes = [c for c, s in (_read_json(STATE, {}) or {}).items()
                  if isinstance(s, dict) and s.get("tag") == "held"]
    # 有结构买点但没进评分榜的票：也要写进推送，否则手机端看到"入选 4 只都不买"
    # 会以为今天没东西做 —— 实际是两套口径（结构 vs 评分）没有交集。
    by_code = {str(r.get("code")): r for r in rows}
    sig_only = []
    for code, sig in sigs.items():
        if code in {str(r.get("code")) for r in picks} or sig.get("pending"):
            continue
        sc = by_code.get(code) or {}
        reasons = sc.get("reasons") or []
        sig_only.append({"sig": sig, "total": sc.get("total"),
                         "why": reasons[0][:28] if reasons else "未入档"})
    sig_only.sort(key=lambda x: -(x.get("total") or 0))
    pending_n = sum(1 for s in sigs.values() if s.get("pending"))
    # 可执行计数与观察区变化都走 board 的同一套判定（verdict=exec），避免推送/总表两处口径漂移
    exec_n, promoted, dropped, prev_day = None, [], [], None
    try:
        bd = board.build()
        exec_n = len(bd["cross"].get("exec") or [])
        promoted, dropped, prev_day = board.pending_changes(bd)
    except Exception as exc:                        # noqa: BLE001
        log(f"[push:autoscore] 可执行计数/观察区对比失败：{exc}")
    unchecked = data.get("veto_unchecked") or []
    text = notify.format_autoscore(picks, total=len(rows),
                                   generated_at=data.get("generated_at"),
                                   hold_codes=hold_codes, signals=sigs,
                                   sig_only=sig_only, pending_count=pending_n,
                                   exec_n=exec_n, unchecked=unchecked,
                                   promoted=promoted, dropped=dropped, prev_day=prev_day)
    # 指纹：分数/档次变了要重推，买点价位变了也要重推（否则手机上是过期价位）；
    # 正文里的"有买点几只 / 待确认几只 / 可执行几只"也必须进指纹，否则正文变了却因指纹相同被跳过。
    brief = [{"code": r.get("code"), "tier": r.get("tier"), "total": r.get("total")}
             for r in picks]
    for b in brief:
        s = sigs.get(str(b["code"]))
        if s:
            b["sig"] = [s.get("_lv"), s.get("type"), s.get("buy_low"),
                        s.get("buy_high"), s.get("stop"), s.get("target")]
    brief.append({"_meta": {
        "sig_hits": sum(1 for r in picks if str(r.get("code")) in sigs),
        "pending": pending_n,
        "exec": exec_n,
        "promoted": [c for c, _ in promoted],
        "dropped": [c for c, _ in dropped],
        "sig_only": [x["sig"].get("code") for x in sig_only],
    }})
    return _push_once("autoscore", {"generated_at": data.get("generated_at"), "rows": brief}, text)


def start_autoscore(reason="定时评分"):
    """后台跑一次全池自动评分（150 只约 1–2 分钟），8:50 定时槽调它。"""
    def work():
        try:
            res = autoscore.run(save=True)
            log(f"[autoscore:{reason}] 评分 {res.get('total')} 只，"
                f"入选 {res.get('picks_count')}（核心 {res.get('core')} / 候选 {res.get('candidate')}）")
        except Exception as exc:  # noqa: BLE001
            log(f"[autoscore:{reason}] 失败 {exc}")
    threading.Thread(target=work, daemon=True).start()
    return True


# 投机池：与主池隔离，结果只进 /hot 页面，不进推荐推送
_HOT = {"running": False, "last": None, "error": None}
_HOT_LOCK = threading.Lock()


def start_hot_scan(reason="定时"):
    """后台扫一遍全主板（约 25 秒）：判涨停 / 跌停 → 情绪温度 → 首板回踩候选。"""
    with _HOT_LOCK:
        if _HOT["running"]:
            log(f"[hot:{reason}] 跳过：上一轮还在跑")
            return False
        _HOT["running"] = True

    def work():
        try:
            import hot as hot_mod
            res = hot_mod.run()
            with _HOT_LOCK:
                _HOT["error"] = res.get("error")
                _HOT["last"] = res.get("generated_at")
            if res.get("error"):
                log(f"[hot:{reason}] {res['error']}")
            else:
                emo = res.get("emotion") or {}
                log(f"[hot:{reason}] 涨停 {emo.get('limit_up_n')} · 连板 {emo.get('max_streak')} · "
                    f"候选 {len(res.get('candidates') or [])} 只（{res.get('scan', {}).get('cost_sec')}s）")
                p = res.get("push") or {}
                log(f"[hot:{reason}] 推送 {'已发' if p.get('sent') else '未发'}：{p.get('why')}")
        except Exception as exc:                       # noqa: BLE001
            with _HOT_LOCK:
                _HOT["error"] = str(exc)[:200]
            log(f"[hot:{reason}] 失败 {exc}")
        finally:
            with _HOT_LOCK:
                _HOT["running"] = False

    threading.Thread(target=work, daemon=True).start()
    return True


def _slots():
    """交易日时间表：08:50 盘前评分 → 09:00 出当日推荐 → 上午每 30 分钟 → 下午每 15 分钟 → 收盘 → 复盘。"""
    slots = [(8 * 60 + 50, "盘前评分", "autoscore", False),
             (9 * 60, "盘前推荐", "scan", False),
             (9 * 60 + 30, "开盘扫描", "scan", True)]
    for h, m in ((10, 0), (10, 30), (11, 0), (11, 30)):
        slots.append((h * 60 + m, "盘中刷新", "scan", False))
    t = 13 * 60 + 30
    while t <= 15 * 60:
        slots.append((t, "盘中刷新", "scan", False))
        t += 15
    slots.append((15 * 60 + 5, "收盘扫描", "scan", True))
    # 投机池（涨停/连板/情绪温度）：收盘扫描之后再跑，避开同一时间打两遍全市场报价
    slots.append((15 * 60 + 12, "投机池快照", "hot", False))
    slots.append((18 * 60, "当日复盘", "review", True))
    return slots


_TRADING = {"date": "", "ok": True}


def is_trading_day():
    """用上证指数的行情日期反推是否交易日：节假日它的日期会停在上一个交易日。

    9:20 之前指数还没切到今天，无法判断，先当作交易日（由盘前兜底逻辑保底）。
    """
    now = datetime.datetime.now()
    if now.weekday() >= 5:
        return False
    today = now.strftime("%Y%m%d")
    if _TRADING["date"] == today:
        return _TRADING["ok"]
    if now.hour * 60 + now.minute < 9 * 60 + 20:
        return True
    try:
        q = data.fetch_quotes(["sh000001"]).get("sh000001") or {}
        d = str(q.get("time") or "")[:8]
        ok = (d == today) if len(d) == 8 else True
    except Exception:  # noqa: BLE001
        return True
    _TRADING["date"], _TRADING["ok"] = today, ok
    if not ok:
        log(f"[calendar] {today} 指数行情日期为 {d}，判定非交易日，跳过定时扫描")
    return ok


def _in_session(hm, post_open_margin=0):
    """是否处于「数据本来就该在动」的时段。

    A 股 11:30–13:00 午休不成交，那段时间数据不更新是正常的：
    11:30 那轮扫完，下一轮 13:30 才跑，中间 2 小时不更新属于设计而非故障。
    2026-12-22 12:12 就因此误报过一次「数据已 41 分钟未更新」。
    """
    start = 9 * 60 + 40 + post_open_margin        # 09:30 那轮要先跑完，别在它跑的时候就喊停
    return (start <= hm <= 11 * 60 + 35) or (13 * 60 + 35 <= hm <= 15 * 60)


def _stale_check(lt, hm):
    """盘中看门狗：服务活着但数据不动，是最危险的"看着正常其实是旧的"。

    只在真正该有行情的时段判定（上午 09:30–11:35、下午 13:25–15:00），午休免检。
    数据超过 40 分钟没更新、又不处于扫描中 → 推送一次告警（每天一次）。
    定时扫描失败、行情源限流、线程卡死都会掉进这里。
    """
    if not _in_session(hm):
        return
    with _RUN_LOCK:
        if _RUN["refreshing"]:
            return
    gen = str((_read_json(os.path.join(OUT, "data.json"), {}) or {}).get("generated_at") or "")
    if not gen[:10] == time.strftime("%Y-%m-%d"):
        age_min, why = None, "今天还没有扫描结果"
    else:
        try:
            age_min = int((time.time() - time.mktime(
                time.strptime(gen[:16], "%Y-%m-%d %H:%M"))) / 60)
        except Exception:  # noqa: BLE001
            return
        why = f"数据已 {age_min} 分钟未更新（最近 {gen[11:]}）"
        if age_min <= 40:
            return
    tag = f"stale-{lt.tm_year}-{lt.tm_yday}"
    with _RUN_LOCK:
        if tag in _RUN["fired"]:
            return
        _RUN["fired"].add(tag)
    text = (f"【结构选股台 · 数据可能已过期】{notify.stamp()}\n{why}\n"
            f"定时扫描可能失败或服务被停，请打开面板看顶部提示，必要时重启（停止.bat → 启动.bat）。")
    try:
        notify.send(text)
    except Exception as exc:  # noqa: BLE001
        log(f"[stale] 告警推送失败 {exc}")
    log(f"[stale] {why}")


def _scheduler():
    """按 _slots() 的时间表自动刷新；9:00 / 9:30 / 15:05 / 18:00 推手机。"""
    slots = _slots()
    while True:
      try:
        lt = time.localtime()
        # 每月 1 号：把 3 个月前的 K 线快照压成 zip（data/_archive/kline_YYYYMM.zip）
        if lt.tm_mday == 1 and lt.tm_hour >= 9:
            tag = f"kzip-{lt.tm_year}-{lt.tm_mon}"
            with _RUN_LOCK:
                due = tag not in _RUN["fired"]
                if due:
                    _RUN["fired"].add(tag)
            if due:
                def _zip():
                    try:
                        r = store.archive_old_kline(3)
                        log(f"[kzip] 打包 {len(r['zips'])} 个包 / {r['files']} 个文件，"
                            f"删除 {r['removed']} 个原文件")
                    except Exception as exc:  # noqa: BLE001
                        log(f"[kzip] 失败 {exc}")
                threading.Thread(target=_zip, daemon=True).start()
        if lt.tm_wday < 5:
            hm = lt.tm_hour * 60 + lt.tm_min
            _stale_check(lt, hm)
            for slot, label, kind, push in slots:
                tag = f"{lt.tm_year}-{lt.tm_yday}-{slot}"
                with _RUN_LOCK:
                    done = tag in _RUN["fired"]
                if slot <= hm < slot + 5 and not done:
                    with _RUN_LOCK:
                        _RUN["fired"].add(tag)
                    if not is_trading_day():
                        log(f"[scheduler] 非交易日，跳过 {label}")
                        break
                    if kind == "review":
                        start_review(push=push)
                    elif kind == "autoscore":
                        start_autoscore(label)
                    elif kind == "hot":
                        start_hot_scan(label)
                    else:
                        start_refresh(label, push=push)
                    break
        time.sleep(30)
      except Exception:  # noqa: BLE001
        # 调度线程一旦抛异常就彻底死掉，而 HTTP 服务还在正常应答 —— 页面看着正常但再也不扫描了。
        # 这里必须兜住：记日志、等一会儿、继续下一轮。
        log("[scheduler] 本轮异常，30s 后重试\n" + traceback.format_exc())
        time.sleep(30)


# ---------- 盯盘提醒（后端推送，页面关着也能收到） ----------
def _monitor_watch(payload):
    """盯盘池：三级推荐去重（同代码取级别最高的一档）+ 用户已购/观望。

    级别优先级显式写死 month > week > day（后遍历的覆盖前面的）：越高级别
    的止损/目标越宽容，按它盯才不会天天误报"止损"。
    仅观察档（watch_only）与结构未确认（pending）不进池。
    """
    best = {}
    for lv in ("day", "week", "month"):
        for r in ((payload.get("levels") or {}).get(lv) or {}).get("rows") or []:
            if not r.get("stop") or not r.get("target"):
                continue
            if r.get("pending"):        # 未确认结构不进盯盘池，避免无意义提醒
                continue
            if r.get("watch_only"):
                # 短线档实测负期望：默认不进盯盘；但池内票按 §13.9 进池，只提示位置、
                # 明确标"观察·非买点"，否则"短线只参与到价提醒"这条需求落不了地。
                if not r.get("pool_tag"):
                    continue
                r = dict(r, observe=True)
            best[r["code"]] = r
    held = _read_json(STATE, {}) or {}
    for code in held:
        if code in best:
            continue
        try:
            res = analyze_code(code, ("day",))
            row = (res.get("levels") or {}).get("day") or {}
            if row.get("stop") and row.get("target"):
                best[code] = row
        except Exception:  # noqa: BLE001
            pass
    return list(best.values())


def _monitor_loop(interval=None):
    interval = interval or int((cfg().get("monitor_interval") or 90))
    while True:
        try:
            if monitor_mod.in_session() and _TRADING["ok"] and is_trading_day():
                payload = _read_json(os.path.join(OUT, "data.json"), {}) or {}
                watch = _monitor_watch(payload)
                today = time.strftime("%Y-%m-%d")
                st = _read_json(MON_STATE, {})
                if st.get("date") != today:
                    st = {"date": today, "flags": {}}
                flags = st.setdefault("flags", {})
                if watch:
                    hits = monitor_mod.tick(watch, flags)
                    for kind, w, price, msg in hits:
                        obs = "【观察·非买点】" if w.get("observe") else ""
                        text = (f"【结构选股台 · {kind}】{notify.stamp()}\n"
                                f"{w['name']}({w['code']}){obs}\n现价 {price:.2f}｜{msg}"
                                f"\n止损 {w['stop']:.2f}｜目标 {w['target']:.2f}")
                        if w.get("observe"):
                            text += "\n该票属池内观察档：只提示位置，不是买点，别据此开新仓。"
                        try:
                            notify.send(text)
                        except Exception as exc:  # noqa: BLE001
                            log(f"[monitor:push] {exc}")
                        log(f"[monitor] {kind} {w['code']} {price}")
                # 已购票：结构转弱（三卖成立）提示，每票每天最多一次
                for code in (_read_json(STATE, {}) or {}):
                    key = "sell:" + code
                    if flags.get(key):
                        continue
                    try:
                        res = analyze_code(code, ("day",))
                    except Exception:  # noqa: BLE001
                        continue
                    row = (res.get("levels") or {}).get("day") or {}
                    sp = row.get("sell")
                    if not sp:
                        continue
                    text = (f"【结构选股台 · 结构转弱】{notify.stamp()}\n"
                            f"{res.get('name')}({code})\n现价 {res.get('price')}｜{sp['reason']}"
                            f"\n持有的话按计划减仓/离场，不要摊平。")
                    try:
                        notify.send(text)
                        flags[key] = res.get("price")
                        log(f"[monitor] 三卖 {code}")
                    except Exception as exc:  # noqa: BLE001
                        log(f"[monitor:push] {exc}")
                _write_json(MON_STATE, st)
        except Exception as exc:  # noqa: BLE001
            log(f"[monitor] {exc}")
        time.sleep(interval)


def analyze_code(code, levels=("day", "week", "month")):
    """任意代码：拉日/周/月K，逐级别出结构判定 + 操作说明。"""
    code = code.strip()
    if len(code) != 6 or not code.isdigit():
        return {"error": "代码需为 6 位数字"}
    market = "sh" if code[0] == "6" else ("bj" if code[0] in "48" else "sz")
    sym = market + code
    try:
        q = data.fetch_quotes([sym]).get(sym)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"取行情失败: {exc}"}
    if not q or not q.get("price"):
        return {"error": f"未找到 {code} 的行情，检查代码是否正确"}

    result = {"code": code, "name": q["name"], "price": q["price"], "pct": q["pct"],
              "turnover": q.get("turnover", 0), "amount": q.get("amount", 0), "levels": {}}

    for lv in levels:
        cfg = ANALYZE_LEVELS[lv]
        bars, err = [], None
        for attempt in range(2):
            try:
                bars = data.fetch_kline(sym, n=cfg["k_n"], cache_dir=CACHE,
                                        period=cfg["period"])
                err = None
                break
            except Exception as exc:  # noqa: BLE001
                err = exc
                time.sleep(1.5 * (attempt + 1))
        time.sleep(0.35)
        if err:
            result["levels"][lv] = {"error": f"行情源限流，稍后重试（{err}）"}
            continue
        if len(bars) < 50:
            result["levels"][lv] = {"error": "历史数据不足"}
            continue
        import run as run_mod
        closed = run_mod.last_closed_bars(bars, cfg["period"])
        if len(closed) >= 50:
            bars = closed
        info, _ = signals.classify(bars, q, cfg["params"])
        vr = signals.vol_ratio(bars, q)
        sc, detail = signals.score(info, q, vr, {})
        row = {
            "code": code, "name": q["name"], "sym": sym,
            "price": round(q["price"], 2), "pct": round(q.get("pct", 0), 2),
            "type": info["type"], "trigger": info["trigger"],
            "buy_low": info["buy_low"], "buy_high": info["buy_high"],
            "stop": info["stop"], "target": info["target"],
            "reason": info["reason"], "score": sc, "detail": detail,
            "struct": detail.get("结构", 0), "pending": bool(info.get("pending")),
            "age": info.get("age"), "watch_only": (lv == "day"),
            "vr": vr, "turnover": round(q.get("turnover", 0), 2),
            "amount": q.get("amount", 0),
            "zd": info["zd"], "zg": info["zg"], "bi_count": info["bi_count"],
            "hi60": info["hi60"], "lo60": info["lo60"],
        }
        if row["stop"] and row["target"]:
            row["plan"] = plan_mod.build_plan(row, lv)
        try:
            row["sell"] = signals.sell_point(bars, cfg["params"])
        except Exception:  # noqa: BLE001
            row["sell"] = None
        result["levels"][lv] = row
    return result


_ADV = {"ts": 0.0, "sig": "", "data": None}


def advice_all(force=False):
    """已购持仓的逐票建议（含成本/浮动/动作/理由）。

    每只要拉三组 K 线，所以缓存 60 秒；state.json 变了立即失效。
    返回的 items 只含可直接 JSON 化的简单类型。
    """
    state = _read_json(STATE, {}) or {}
    held = {c: s for c, s in state.items() if isinstance(s, dict) and s.get("tag") == "held"}
    sig = hashlib.md5(json.dumps(held, sort_keys=True, ensure_ascii=False)
                      .encode("utf-8")).hexdigest()
    if (not force and _ADV["data"] is not None and _ADV["sig"] == sig
            and time.time() - _ADV["ts"] < 60):
        return _ADV["data"]

    # 池内外口径先读：advise 要用它压"加仓"（§13.7 池外只减不加）
    in_pool, pool_on = {}, False
    try:
        _cfg_pool = cfg()
        _doc = pool_mod.load_file(os.path.join(BASE, _cfg_pool.get("pool_file") or "universe.json"))
        in_pool = pool_mod.codes_by_tier(_doc)
        pool_on = bool(_cfg_pool.get("pool_enabled", True)) and bool(_doc.get("items"))
    except Exception as exc:  # noqa: BLE001
        log(f"[advice] 池文件读取失败：{exc}")

    items = []
    for code, st in held.items():
        pool_ctx = {"active": pool_on, "in_pool": str(code) in in_pool,
                    "tier": (in_pool.get(str(code)) or {}).get("tier") or ""}
        try:
            res = analyze_code(code)
        except Exception as exc:  # noqa: BLE001
            log(f"[advice:{code}] {exc}")
            res = {"code": code, "error": f"分析失败：{exc}"}
        try:
            items.append(holding.advise(res, dict(st, code=code), pool=pool_ctx))
        except Exception as exc:  # noqa: BLE001
            log(f"[advice:{code}] 建议生成失败 {exc}")
            items.append({"code": code, "name": st.get("name") or code, "price": None,
                          "cost": st.get("buy_price"), "pnl_pct": None,
                          "action": "wait", "action_label": "观察",
                          "headline": "无法生成建议", "reasons": [str(exc)],
                          "levels": [], "ok": False})
    # 需要动手的排前面：离场 > 减仓 > 加仓 > 持有 > 观察
    order = {"exit": 0, "trim": 1, "add": 2, "hold": 3, "wait": 4}
    items.sort(key=lambda x: (order.get(x.get("action"), 9), -(x.get("pnl_pct") or -999)))
    # 止损棘轮：把本次算出的止损写回 state，**只上移不下移**。
    # 不写回的话每次现算，价格创新低时止损跟着往下挪，等于没有止损（2026-12-22 审核 P1-1）。
    locked = {}
    for it in items:
        code, lock = str(it.get("code")), it.get("stop_lock")
        if not code or not lock:
            continue
        prev = (state.get(code) or {}).get("stop_lock")
        if not prev or lock > prev:
            locked[code] = lock
            (state.setdefault(code, {}))["stop_lock"] = lock
    if locked:
        try:
            # 重新读一遍再合并：避免把用户这期间在页面上新增/改的持仓覆盖掉
            fresh = _read_json(STATE, {}) or {}
            changed = False
            for code, v in locked.items():
                if isinstance(fresh.get(code), dict):
                    prev = fresh[code].get("stop_lock")
                    if not prev or v > prev:
                        fresh[code]["stop_lock"] = v
                        changed = True
            if changed:
                _write_json(STATE, fresh)
            for code, v in locked.items():
                log(f"[advice:lock] {code} 止损锁到 {v}")
        except Exception as exc:                      # noqa: BLE001
            log(f"[advice:lock] 写回失败 {exc}")
    # 标记 + 兜底压制（建议生成失败的那条也要守同一口径）
    for it in items:
        code = str(it.get("code"))
        it["in_pool"] = code in in_pool
        it["pool_tier"] = (in_pool.get(code) or {}).get("tier") or ""
        if pool_on and not it["in_pool"]:
            it["restricted"] = it.get("restricted") or "only_reduce"
            it["pool_note"] = it.get("pool_note") or "池外持仓·只减不加"
            if it.get("action") == "add":
                it["action"], it["action_label"] = "hold", holding.ACTION["hold"][0]
    out = {"generated_at": time.strftime("%Y-%m-%d %H:%M"),
           "items": items, "summary": holding.summary(items, industry_of=_industry_map())}
    _ADV.update({"ts": time.time(), "sig": sig, "data": out})
    return out


def _industry_map():
    """{code: 行业}，给组合集中度检查用。取不到就空着（Pool 外的票没有行业）。"""
    try:
        doc = pool_mod.load_file(os.path.join(BASE, cfg().get("pool_file") or "universe.json"))
        return {str(it.get("code")): it.get("industry") or ""
                for it in (doc.get("items") or []) if it.get("industry")}
    except Exception:  # noqa: BLE001
        return {}


# ── 池子 / 打分卡（v2，P1）──────────────────────────────────────────────
_EVID = {}          # code -> (ts, payload)；证据卡里要拉周线，别每点一次打一次行情源


def _pool_doc():
    path = os.path.join(BASE, (cfg().get("pool_file") or "universe.json"))
    return pool_mod.load_file(path), path


def _item_view(it):
    """单票在打分页上的完整视图：分数 + 判定 + 闸 + 过期天数。"""
    dims = it.get("dims") or None
    thesis = it.get("thesis") or None
    thesis_ok = bool(thesis) and not pool_mod.thesis_missing(thesis)
    res = scorecard.judge(
        dims or {}, crowd=it.get("crowd") or "mid", style=it.get("style") or "neutral",
        thesis_ok=thesis_ok, confidence_level=it.get("confidence"),
        veto_flags=it.get("vetoes") or {})
    return {
        "code": it.get("code"), "name": it.get("name"), "industry": it.get("industry") or "",
        "tier": it.get("tier") or "", "status": it.get("status") or "active",
        "base": it.get("base"), "confidence": res["confidence"],
        "scored": sum(1 for k in scorecard.DIMS if dims and dims.get(k) is not None),
        "total": res["total"], "verdict": res["verdict"], "suggest_tier": res["tier"],
        "reasons": res["reasons"], "gates": res["gates"],
        "dims": dims, "thesis": thesis, "thesis_ok": thesis_ok,
        "crowd": it.get("crowd") or "mid", "style": it.get("style") or "neutral",
        "vetoes": it.get("vetoes") or {}, "note": it.get("note") or "",
        "valuation_basis": it.get("valuation_basis") or ("hist" if dims and dims.get("valuation") is not None else ""),
        "stale_days": scorecard.staleness(it.get("scored_at") or it.get("updated_at")),
        "month_gate": pool_mod.month_gate(it) if it.get("status") in pool_mod.ACTIVE else "未生效",
    }


def pool_view():
    doc, _path = _pool_doc()
    errors, warns = pool_mod.validate(doc)
    items = [_item_view(it) for it in doc.get("items", [])]
    order = {"core": 0, "candidate": 1, "": 2}
    items.sort(key=lambda x: (order.get(x["suggest_tier"] or x["tier"], 3), -(x["base"] or 0)))
    stats = {
        "total": len(items),
        "core": sum(1 for x in items if x["tier"] == "core" and x["status"] in pool_mod.ACTIVE),
        "candidate": sum(1 for x in items if x["tier"] == "candidate" and x["status"] in pool_mod.ACTIVE),
        "scored": sum(1 for x in items if x["scored"] >= 9),
        "reject": sum(1 for x in items if x["base"] is not None and x["verdict"] == "reject"),
        "errors": len(errors), "warnings": len(warns),
    }
    return {"asof": doc.get("asof"), "updated_at": doc.get("updated_at"),
            "items": items, "stats": stats, "errors": errors[:20],
            "anchors": scorecard.ANCHORS, "labels": scorecard.LABELS,
            "weights": scorecard.WEIGHTS, "vetoes": scorecard.VETOES,
            "db": db_mod.stats(), "db_write": dict(pool_mod.LAST_DB)}


_QUEUE = {"ts": 0.0, "n": 0, "data": None}


def pool_queue(n=25, force=False):
    """打分队列：按客观证据排好"先打哪只"，10 分钟内复用（要拉一次全池行情）。"""
    if (not force and _QUEUE["data"] and _QUEUE["n"] == n
            and time.time() - _QUEUE["ts"] < 600):
        return _QUEUE["data"]
    doc, _p = _pool_doc()
    res = pool_mod.queue(doc, n=n)
    res["generated_at"] = time.strftime("%Y-%m-%d %H:%M")
    res["done"] = sum(1 for x in res["items"]
                      if (pool_mod.find(doc, x["code"]) or {}).get("base") is not None)
    _QUEUE.update({"ts": time.time(), "n": n, "data": res})
    return res


_CONSIST = {"ts": 0.0, "data": None}
_CONSIST_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out", "consistency.jsonl")


def consistency_check(force=False, ttl=1800):
    """盘中轻量对账（C）：DB 最新行 vs universe.json，只比 tier/status/confidence/base。

    为什么盘中要单独跑：18:00 的完整复盘只在盘后看一眼，白天 DB 双写一旦错位
    （比如手工改了 JSON、双写异常只进日志），面板上显示的池子就和库里不一致，
    打分页和推送可能拿着两套数据做决定。这里 30 分钟一次、只读，成本几毫秒。
    """
    if not force and _CONSIST["data"] and time.time() - _CONSIST["ts"] < ttl:
        return _CONSIST["data"]
    res = {"ok": None, "checked_at": time.strftime("%Y-%m-%d %H:%M")}
    try:
        if not db_mod.available():
            res.update({"ok": True, "skipped": "DB 未启用或不存在，无口径可比"})
        else:
            v = migrate_mod.verify()
            extra = db_mod.stats()
            res.update({"json_items": v.get("json_items"), "db_codes": v.get("db_codes"),
                        "diff_count": v.get("diff_count", 0),
                        "diffs": v.get("diffs", [])[:6],
                        "db_only_codes": v.get("db_only_codes", [])[:6],
                        "storage": extra.get("storage") or "dual",
                        "ok": v.get("diff_count", 0) == 0})
            # 一小时最多落一条，别把盘后复盘文件撑大
            try:
                if time.time() - _CONSIST["ts"] >= 3600:
                    os.makedirs(os.path.dirname(_CONSIST_LOG), exist_ok=True)
                    with open(_CONSIST_LOG, "a", encoding="utf-8") as fp:
                        fp.write(json.dumps({"at": res["checked_at"], "ok": res["ok"],
                                             "diff_count": res["diff_count"],
                                             "json_items": res["json_items"],
                                             "db_codes": res["db_codes"]},
                                            ensure_ascii=False) + "\n")
            except Exception:                     # noqa: BLE001
                pass
    except Exception as exc:                       # noqa: BLE001
        res.update({"ok": None, "error": str(exc)[:160]})
    _CONSIST.update({"ts": time.time(), "data": res})
    return res


def pool_evidence(code):
    """证据卡：只给数据，不给分数（防锚定，§6.2）。"""
    hit = _EVID.get(code)
    if hit and time.time() - hit[0] < 180:
        return hit[1]
    doc, _p = _pool_doc()
    it = pool_mod.find(doc, code) or {}
    market = "sh" if code[0] == "6" else ("bj" if code[0] in "48" else "sz")
    sym = market + code
    out = {"code": code, "name": it.get("name") or code, "industry": it.get("industry") or ""}
    try:
        q = data.fetch_quotes([sym]).get(sym) or {}
    except Exception as exc:                       # noqa: BLE001
        q = {}
        out["quote_error"] = str(exc)[:80]
    out.update({"price": q.get("price"), "pct": q.get("pct"), "pe": q.get("pe"),
                "amount": q.get("amount"), "turnover": q.get("turnover")})
    bars = []
    try:
        bars = data.fetch_kline(sym, n=200, cache_dir=CACHE, ttl=1800, period="week")
    except Exception as exc:                       # noqa: BLE001
        out["kline_error"] = str(exc)[:80]
    v = valuation.judge(price=out.get("price"), pe=out.get("pe"), pb=None,
                        industry=out["industry"], bars=bars)
    out["valuation"] = {**v, "basis_label": valuation.BASIS_LABEL.get(v["basis"], "")}
    if bars:
        out["price_3y_low"] = min(b.get("c", 0) for b in bars[-156:]) or None
        out["price_3y_high"] = max(b.get("c", 0) for b in bars[-156:]) or None
    _EVID[code] = (time.time(), out)
    return out


def pool_save_score(code, body):
    """保存一次打分：算分 → 判定 → 落 universe.json（保留 history）。"""
    doc, path = _pool_doc()
    it = pool_mod.find(doc, code)
    if not it:
        return {"error": f"池内没有 {code}"}, 404
    dims = body.get("dims") or {}
    clean = {}
    for k in scorecard.DIMS:
        v = dims.get(k)
        if v is None or v == "":
            continue
        try:
            v = int(round(float(v)))
        except (TypeError, ValueError):
            return {"error": f"{k} 不是数字"}, 400
        if v not in (0, 1, 2, 3, 4, 5):
            return {"error": f"{k}={v} 越界（0–5）"}, 400
        clean[k] = v
    thesis = body.get("thesis") or {}
    thesis = {k: str(thesis.get(k) or "").strip() for k in pool_mod.THESIS_FIELDS}
    thesis_ok = not pool_mod.thesis_missing(thesis)
    res = scorecard.judge(clean, crowd=body.get("crowd") or "mid",
                          style=body.get("style") or "neutral",
                          thesis_ok=thesis_ok, veto_flags=body.get("vetoes") or {})
    ev = valuation.judge(price=None, pe=None, bars=None,
                         hist_pct=(body.get("valuation_pct") if body.get("valuation_basis") == "hist" else None),
                         peer_pct=(body.get("valuation_pct") if body.get("valuation_basis") == "peer" else None))
    if not body.get("valuation_basis") and ev["basis"] == "missing":
        # 没手工给分位 → 用证据卡现算的档位（价格分位 / 缺失）记在案，免得事后无从追溯
        try:
            live = pool_evidence(code).get("valuation") or {}
            if live.get("basis") and live["basis"] != "missing":
                ev = live
        except Exception:                          # noqa: BLE001
            pass
    tier = res["tier"] or ("candidate" if res["base"] >= pool_mod.BASE_CAND else "")
    status = "active" if res["verdict"] == "enter" else "watch"
    item = {
        "code": code, "name": it.get("name"), "industry": body.get("industry") or it.get("industry") or "",
        "tier": tier or it.get("tier") or "candidate", "status": status,
        "base": res["base"], "confidence": res["confidence"],
        "dims": clean, "crowd": body.get("crowd") or "mid", "style": body.get("style") or "neutral",
        "vetoes": body.get("vetoes") or {}, "thesis": thesis if thesis_ok else (thesis or None),
        "note": body.get("note") or it.get("note") or "",
        "valuation_basis": ev["basis"], "scored_at": time.strftime("%Y-%m-%d"),
    }
    pool_mod.upsert(doc, item, note="score")
    pool_mod.save_file(doc, path, reason="score")
    if thesis_ok:
        try:
            db_mod.put_thesis(code, thesis)
        except Exception:                              # noqa: BLE001
            pass                                       # DB 故障不影响保存
    if body.get("thesis") and not thesis_ok:
        item["thesis_warning"] = "证伪条件不全：已保存打分，但长线闸和 core 都进不去"
    return {"ok": True, "item": _item_view(item), "result": res,
            "db": dict(pool_mod.LAST_DB),
            "thesis_warning": item.get("thesis_warning")}, 200


def pool_set_status(code, action, reason):
    """手机白名单动作：demote / remove / kill_thesis。"""
    doc, path = _pool_doc()
    it = pool_mod.find(doc, code)
    if not it:
        return {"error": f"池内没有 {code}"}, 404
    if not str(reason or "").strip():
        return {"error": "必须写一句原因（留痕）"}, 400
    if action == "demote":
        pool_mod.set_status(doc, code, "watch", reason)
    elif action == "remove":
        pool_mod.set_status(doc, code, "out", reason)
    elif action == "kill_thesis":
        th = it.get("thesis") or {}
        th["killed_at"] = time.strftime("%Y-%m-%d")
        th["kill_note"] = reason
        it["thesis"] = th
        it["status"] = "watch"
        it.setdefault("history", []).append(
            {"at": time.strftime("%Y-%m-%d %H:%M"), "event": "kill_thesis", "reason": reason})
    else:
        return {"error": f"未知动作 {action}"}, 400
    pool_mod.save_file(doc, path, reason=action)
    return {"ok": True, "item": _item_view(pool_mod.find(doc, code)),
            "db": dict(pool_mod.LAST_DB)}, 200



_RATE = {}


def _rate_ok(ip, per_min=8):
    """单票分析每次要拉 3 组 K 线，限一下频，别把自己的行情源打到 501。"""
    now = time.time()
    # 顺手清掉 10 分钟内没动静的桶，别让 _RATE 无限长大
    for k in [k for k, v in _RATE.items() if not v or now - v[-1] > 600]:
        _RATE.pop(k, None)
    bucket = [t for t in _RATE.get(ip, []) if now - t < 60]
    if len(bucket) >= per_min:
        _RATE[ip] = bucket
        return False
    bucket.append(now)
    _RATE[ip] = bucket
    return True


class Handler(BaseHTTPRequestHandler):
    server_version = "structure-scan/1.0"

    def log_message(self, fmt, *args):  # 安静点
        pass

    def _is_local(self):
        return self.client_address[0] in ("127.0.0.1", "::1")

    def _token_ok(self):
        """口令比对：仅接受 X-Token 请求头；不接受 URL query，避免口令进入历史/日志/Referer。"""
        got = (self.headers.get("X-Token") or "").strip()
        return bool(got) and got == api_token()

    def _read_body(self, limit=65536):
        """读请求体，超过 limit 直接拒（防止一条超大 JSON 把内存打满）。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return None, "bad length"
        if length > limit:
            return None, "too large"
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            return json.loads(raw.decode("utf-8")), None
        except Exception:  # noqa: BLE001
            return None, "bad json"

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        raw = body if isinstance(body, bytes) else str(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        # 读接口同样要口令（2026-12-22 审核 P1-3）：服务绑 0.0.0.0 方便手机访问，
        # 但持仓成本、池子、评分在局域网里裸奔就等于把账户摊开给人看。
        # 本机（127.0.0.1）放行，避免"本机输网址还要粘 token"；/api/status 留着不校验，
        # 它是"服务活着吗"的探针（启动脚本和页面都靠它），不含持仓与名单。
        if (path.startswith("/api/") and path != "/api/status"
                and not self._is_local() and not self._token_ok()):
            return self._json({"error": "需要访问口令：请在页面底部输入访问口令（X-Token）",
                               "need_token": True}, 401)
        if path in ("/", "/index.html"):
            fp = os.path.join(WEB, "index.html")
            if not os.path.exists(fp):
                return self._send(500, "<h1>web/index.html 缺失</h1>", "text/html; charset=utf-8")
            with open(fp, "rb") as fh:
                return self._send(200, fh.read(), "text/html; charset=utf-8")

        static = {"/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json; charset=utf-8"),
                  "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
                  "/icon.png": ("icon.png", "image/png"),
                  "/icon-192.png": ("icon-192.png", "image/png"),
                  "/pool": ("pool.html", "text/html; charset=utf-8"),
                  "/pool.html": ("pool.html", "text/html; charset=utf-8"),
                  "/board": ("board.html", "text/html; charset=utf-8"),
                  "/board.html": ("board.html", "text/html; charset=utf-8"),
                  "/hot": ("hot.html", "text/html; charset=utf-8"),
                  "/hot.html": ("hot.html", "text/html; charset=utf-8")}
        if path in static:
            name, ctype = static[path]
            fp = os.path.join(WEB, name)
            if not os.path.exists(fp):
                return self._send(404, "not found", "text/plain; charset=utf-8")
            with open(fp, "rb") as fh:
                return self._send(200, fh.read(), ctype)

        if path == "/api/data":
            payload = _read_json(os.path.join(OUT, "data.json"), None)
            if payload is None:
                return self._json({"error": "还没有数据，请先运行 python run.py --all"}, 409)
            return self._json(payload)

        if path == "/api/v2/board":
            # 决策总表：优先读当日落盘；没有就现场归并一份（不写盘，避免 GET 产生副作用）
            day = (parse_qs(urlparse(self.path).query).get("date") or [""])[0]
            fp = os.path.join(OUT, "boards", f"board_{day}.md") if day else os.path.join(OUT, "boards", "latest.md")
            md = ""
            if os.path.exists(fp):
                try:
                    with open(fp, "r", encoding="utf-8") as fh:
                        md = fh.read()
                except Exception as exc:              # noqa: BLE001
                    return self._json({"error": str(exc)[:160]}, 500)
            b = board.build(day or None)
            return self._json({"md": md or board.render_md(b),
                               "saved": os.path.exists(fp),
                               "date": b["date"], "generated_at": b["generated_at"],
                               "pool_total": b["pool_total"],
                               "picks": len(b["picks"]),
                               "signals": len(b["signals"]),
                               "pending": len(b["pending"]),
                               "cross": b["cross"]})

        if path == "/api/v2/pool":
            # 池子只含公开代码与打分，不含成本价，局域网可见
            return self._json(pool_view())

        if path == "/api/v2/trend":
            # 近 N 个记录日的趋势（P2-10）：只读三方留痕，不触网、不写盘
            q = parse_qs(urlparse(self.path).query)
            try:
                days = int((q.get("days") or ["20"])[0])
            except ValueError:
                days = 20
            days = max(5, min(60, days))
            try:
                import review as review_mod
                return self._json(review_mod.trend(days))
            except Exception as exc:                  # noqa: BLE001
                return self._json({"error": str(exc)[:160]}, 500)

        if path == "/api/v2/hot":
            # 投机池：与主池隔离，读盘后快照结果，不触网（扫描走 POST /api/v2/hot/scan）
            doc = _read_json(os.path.join(OUT, "hot", "latest.json"), None)
            running = _HOT["running"]
            if doc is None:
                return self._json({"error": "还没有投机池快照；收盘后 15:12 自动生成，"
                                            "或点页面上的「现在扫描」（约 25 秒）",
                                   "scan_running": running, "gaps": []}, 200)
            doc["scan_running"] = running
            doc["scan_error"] = _HOT["error"]
            return self._json(doc)

        if path == "/api/v2/db":
            # 存储层体检：表行数、最近写入、待回填归因。只读，不含持仓成本。
            try:
                st = db_mod.stats()
                due = {f"T{w}": len(db_mod.signal_aging(w)) for w in (5, 20)} if st.get("exists") else {}
            except Exception as exc:                  # noqa: BLE001
                return self._json({"error": str(exc)[:160]}, 500)
            return self._json({"db": st, "signal_due": due,
                               "attribution_recent": db_mod.attribution_list(20)
                               if st.get("exists") else [],
                               "attribution_summary": attribution.summary(),
                               "recoverable": db_mod.available()})

        if path == "/api/v2/pool/queue":
            qs = parse_qs(urlparse(self.path).query)
            try:
                n = int((qs.get("n") or ["25"])[0])
            except ValueError:
                return self._json({"error": "n 需为整数"}, 400)
            n = max(1, min(60, n))
            force = (qs.get("refresh") or [""])[0] == "1"
            return self._json(pool_queue(n, force=force))

        if path == "/api/v2/attribution/pending":
            qs = parse_qs(urlparse(self.path).query)
            window = (qs.get("window") or [""])[0] or None
            try:
                items = db_mod.attribution_pending(50, window=window) if db_mod.available() else []
                by_layer = db_mod.attribution_by_layer(window) if db_mod.available() else []
            except Exception as exc:                  # noqa: BLE001
                return self._json({"error": str(exc)[:160]}, 500)
            return self._json({"items": items, "by_layer": by_layer,
                               "layers": [{"key": k, "label": v}
                                          for k, v in db_mod.LAYER_LABEL.items()],
                               "note": "盲评：先选主因，提交后才显示事后收益（防锚定）"})

        if path == "/api/v2/attribution/layer":
            body, err = self._read_body()
            if err == "too large":
                return self._json({"error": "请求体过大"}, 413)
            if err or not isinstance(body, dict):
                return self._json({"error": "bad json"}, 400)
            try:
                row = db_mod.attribution_set_layer(
                    str(body.get("asof") or ""), str(body.get("code") or ""),
                    str(body.get("level") or ""), str(body.get("window") or ""),
                    str(body.get("layer") or ""), body.get("layer2") or None,
                    (body.get("note") or "").strip() or None)
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
            except Exception as exc:                  # noqa: BLE001
                return self._json({"error": str(exc)[:160]}, 500)
            return self._json({"ok": True, "row": row,
                               "layer_label": db_mod.LAYER_LABEL.get(row.get("layer"), "")})

        if path == "/api/v2/pool/auto":
            # 系统自动评分结果（只读）。没有结果就返回空，页面会提示先评分。
            slot = os.path.join(BASE, "out", "autoscore.json")
            if not os.path.exists(slot):
                return self._json({"error": "还没有自动评分结果，先跑一次评分"}, 409)
            try:
                with open(slot, "r", encoding="utf-8") as fp:
                    payload = json.load(fp)
            except Exception as exc:                  # noqa: BLE001
                return self._json({"error": str(exc)[:160]}, 500)
            rows = payload.get("rows") or []
            # 入选 = 过闸（core/candidate），有多少算多少；不按"前 N 只"截断
            picks = [r.get("code") for r in rows if r.get("tier") in ("core", "candidate")]
            return self._json({
                "generated_at": payload.get("generated_at"), "note": payload.get("note"),
                "total": len(rows),
                "core": sum(1 for r in rows if r.get("tier") == "core"),
                "candidate": sum(1 for r in rows if r.get("tier") == "candidate"),
                "picks": picks, "picks_count": len(picks),
                "veto_unchecked": payload.get("veto_unchecked") or [],
                "thresholds": payload.get("thresholds") or {},
                "rows": rows,
            })

        if path == "/api/v2/pool/autoscore":
            # 重跑自动评分（POST，约 1–2 分钟）。不碰 status，只更新分数/档次。
            body, err = self._read_body()
            if err:
                return self._json({"error": err}, 400)
            top = int((body or {}).get("top") or 12)
            try:
                res = autoscore.run(top=max(1, min(60, top)), save=True,
                                    force=bool((body or {}).get("force")))
            except Exception as exc:                  # noqa: BLE001
                log(f"[autoscore] {exc}")
                return self._json({"error": str(exc)[:200]}, 500)
            return self._json({"ok": True, "total": res["total"], "core": res["core"],
                               "candidate": res["candidate"], "generated_at": res["generated_at"]})

        if path.startswith("/api/v2/pool/") and path.endswith("/evidence"):
            code = path.split("/")[4]
            if not (len(code) == 6 and code.isdigit()):
                return self._json({"error": "代码需 6 位数字"}, 400)
            return self._json(pool_evidence(code))

        if path == "/api/state":
            # 持仓/成本价属于隐私：本机（127.0.0.1）放行，局域网必须带口令
            if not self._is_local() and not self._token_ok():
                return self._json({"error": "读取持仓需要口令：请先在页面输入访问口令"}, 401)
            return self._json(_read_json(STATE, {}))

        if path == "/api/status":
            with _RUN_LOCK:
                last = _RUN["last"]
                busy = _RUN["refreshing"]
            payload = _read_json(os.path.join(OUT, "data.json"), {}) or {}
            gen = payload.get("generated_at") or ""
            age = None
            if gen:
                try:
                    age = int(time.time() - time.mktime(
                        time.strptime(gen[:16], "%Y-%m-%d %H:%M")))
                except Exception:  # noqa: BLE001
                    age = None
            return self._json({"refreshing": busy, "last": last,
                               "generated_at": gen, "data_age_sec": age,
                               "lan_ip": _lan_ip(), "port": PORT[0],
                               # 仅本机回环请求可拿到启动口令，供本机页面自动保存到 localStorage；
                               # 局域网/远端请求该字段恒为空，避免 /api/status 变成口令泄露口。
                               "local_token": api_token() if self._is_local() else "",
                               "data": store.stats(),
                               "kline": store.kline_stats(),
                               "db": db_mod.stats(),
                               "consistency": consistency_check(),
                               "server_time": time.strftime("%Y-%m-%d %H:%M:%S")})

        if path == "/api/advice":
            # 含成本价，和 /api/state 同级保护：本机放行，局域网必须带口令
            if not self._is_local() and not self._token_ok():
                return self._json({"error": "读取持仓建议需要口令：请先在页面输入访问口令"}, 401)
            qs = parse_qs(urlparse(self.path).query)
            force = (qs.get("refresh") or [""])[0] == "1"
            try:
                return self._json(advice_all(force=force))
            except Exception as exc:  # noqa: BLE001
                log(f"[advice] {exc}")
                return self._json({"error": str(exc)}, 500)

        if path == "/api/analyze":
            qs = parse_qs(urlparse(self.path).query)
            code = (qs.get("code") or [""])[0].strip()
            lv = (qs.get("level") or ["all"])[0]
            if not re.fullmatch(r"\d{6}", code):
                return self._json({"error": "code 需为 6 位数字，如 600886"}, 400)
            if lv != "all" and lv not in ANALYZE_LEVEL_SET:
                return self._json({"error": "level 只能是 all / " + " / ".join(ANALYZE_LEVEL_SET)}, 400)
            levels = ANALYZE_LEVEL_SET if lv == "all" else (lv,)
            if not _rate_ok(self.client_address[0]):
                return self._json({"error": "请求过于频繁，请稍后再试（每分钟最多 8 次）"}, 429)
            try:
                return self._json(analyze_code(code, levels))
            except Exception as exc:  # noqa: BLE001
                return self._json({"error": str(exc)}, 500)

        if path == "/api/review":
            qs = parse_qs(urlparse(self.path).query)
            date = (qs.get("date") or [""])[0].strip()
            if date and not re.fullmatch(r"\d{8}", date):
                return self._json({"error": "date 需为 8 位数字，如 20261221"}, 400)
            fp = os.path.join(OUT, "review", f"review_{date}.json" if date else "latest.json")
            rep = _read_json(fp, None)
            rules = _read_json(os.path.join(OUT, "review", "rules.json"), {"rules": []})
            hist = _read_json(os.path.join(OUT, "review", "history.json"), [])
            # 只给"采纳了真会生效"的规则：历史死键（如写 min_score 的旧规则）在这里被挡掉
            try:
                import review as review_mod
                vis = review_mod.visible_rules(rules)
            except Exception:                          # noqa: BLE001
                vis = rules.get("rules", [])
            if rep is None:
                return self._json({"error": "还没有复盘数据，18:00 自动生成，或点「立即复盘」",
                                   "rules": vis, "history": hist[-10:]})
            rep["rules"] = vis
            rep["history"] = hist[-10:]
            return self._json(rep)

        if path == "/api/quote":
            qs = parse_qs(urlparse(self.path).query)
            codes = (qs.get("codes") or [""])[0]
            syms = []
            for c in codes.split(","):
                c = c.strip()
                if not c:
                    continue
                market = "sh" if c[0] == "6" else ("bj" if c[0] in "48" else "sz")
                syms.append(market + c)
            if not syms:
                return self._json({})
            try:
                quotes = data.fetch_quotes(syms, batch=60)
            except Exception as exc:  # noqa: BLE001
                return self._json({"error": str(exc)}, 502)
            out = {}
            for sym, q in quotes.items():
                out[q["code"]] = {"price": q["price"], "pct": q["pct"],
                                  "high": q["high"], "low": q["low"],
                                  "amount": q["amount"], "time": q["time"]}
            return self._json(out)

        return self._send(404, "not found", "text/plain; charset=utf-8")

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        # 写接口一律校验口令：局域网里别人能看行情，但不能改你的持仓和参数
        if path.startswith("/api/") and not self._token_ok():
            return self._json({"error": "缺少或错误的口令（X-Token），请先在页面输入访问口令后重试"}, 401)

        if path == "/api/refresh":
            ok = start_refresh("手动刷新", push=False)
            with _RUN_LOCK:
                busy = _RUN["refreshing"]
            return self._json({"started": ok, "refreshing": busy})

        if path == "/api/review/run":
            start_review(push=False)
            return self._json({"started": True})

        if path == "/api/v2/board/build":
            try:
                b = board.build()
                r = board.save(b)
            except Exception as exc:                  # noqa: BLE001
                log(f"[board] {exc}")
                return self._json({"error": str(exc)[:200]}, 500)
            return self._json({"ok": True, "path": r["path"], "bytes": r["bytes"],
                               "picks": len(b["picks"]), "signals": len(b["signals"]),
                               "pending": len(b["pending"]), "cross": b["cross"]})

        if path == "/api/v2/hot/scan":
            # 立即扫一遍全主板（后台线程，约 25 秒）。写接口，需要 X-Token。
            ok = start_hot_scan("手动")
            return self._json({"started": ok, "running": _HOT["running"]})

        if path == "/api/review/rule":
            payload, err = self._read_body()
            if err == "too large":
                return self._json({"error": "请求体过大"}, 413)
            if err or not isinstance(payload, dict):
                return self._json({"error": "bad json"}, 400)
            rid = str(payload.get("id") or "")
            if not rid:
                return self._json({"error": "missing id"}, 400)
            return self._json(review_mod.apply_rule(rid))

        # ── 池子写操作（v2）：服务端按来源白名单，手机不能改分 ──
        m = re.match(r"^/api/v2/pool/(\d{6})/(score|preview|demote|remove|kill_thesis)$", path)
        if m:
            code, action = m.group(1), m.group(2)
            client = (self.headers.get("X-Client") or "").strip().lower()
            if client == "mobile" and action != "score":
                pass                     # 三个白名单动作手机可用
            elif client == "mobile":
                return self._json({"error": "手机端不允许打分：PC 打分，手机只做 打回/移出/证伪"}, 403)
            body, err = self._read_body()
            if err == "too large":
                return self._json({"error": "请求体过大"}, 413)
            if err or not isinstance(body, dict):
                return self._json({"error": "bad json"}, 400)
            if action == "score":
                out, code_ = pool_save_score(code, body)
            elif action == "preview":
                dims = {k: v for k, v in (body.get("dims") or {}).items()
                        if k in scorecard.DIMS and v is not None and v != ""}
                th = body.get("thesis") or {}
                thesis_ok = not pool_mod.thesis_missing(th)
                out = scorecard.judge(dims, crowd=body.get("crowd") or "mid",
                                      style=body.get("style") or "neutral",
                                      thesis_ok=thesis_ok,
                                      veto_flags=body.get("vetoes") or {})
                code_ = 200
            else:
                if client == "mobile" and action == "kill_thesis" and not body.get("reason"):
                    return self._json({"error": "必须写一句原因"}, 400)
                out, code_ = pool_set_status(code, action, body.get("reason"))
            return self._json(out, code_)


        # 执行回填：挂没挂条件单、成交价多少。复盘与归因优先用这个价做基准。
        if path == "/api/v2/order":
            payload, err = self._read_body()
            if err == "too large":
                return self._json({"error": "请求体过大"}, 413)
            if err or not isinstance(payload, dict):
                return self._json({"error": "bad json"}, 400)
            code = str(payload.get("code") or "").strip()
            if not re.fullmatch(r"\d{6}", code):
                return self._json({"error": "代码需为 6 位数字"}, 400)
            placed = bool(payload.get("placed"))
            fp = payload.get("fill_price")
            if fp in (None, ""):
                fp = None
            else:
                try:
                    fp = round(float(fp), 3)
                except (TypeError, ValueError):
                    return self._json({"error": "成交价需为数字"}, 400)
                if fp <= 0:
                    return self._json({"error": "成交价需大于 0"}, 400)
            fa = str(payload.get("fill_at") or "").strip()
            if fa and not re.fullmatch(r"\d{4}-\d{2}-\d{2}( \d{2}:\d{2})?", fa):
                return self._json({"error": "成交时间格式需为 YYYY-MM-DD 或 YYYY-MM-DD HH:MM"}, 400)
            with _lock:
                state = _read_json(STATE, {})
                entry = state.get(code)
                if not isinstance(entry, dict):
                    return self._json({"error": "该代码不在持仓/观望列表里，先在面板加已购或加观望"}, 404)
                if not placed and fp is None:
                    entry.pop("order", None)        # 两样都空 = 清掉回填
                else:
                    entry["order"] = {"placed": placed, "fill_price": fp,
                                      "fill_at": fa or (time.strftime("%Y-%m-%d %H:%M") if fp else "")}
                state[code] = entry
                _write_json(STATE, state)
            return self._json({"ok": True, "code": code, "order": entry.get("order") or {}})

        # 建仓计划（2026-12-22 审核 P1-6）：建仓时把止损/目标/仓位/一句话理由固化下来，
        # 之后只做"是否触发"的核对，**不允许事后改**（要改必须重新登记并留时间戳）。
        # 这是把"建议"变成"可审计"的关键：没有计划，持仓建议每天重算结构，结论会自己漂。
        if path == "/api/v2/plan":
            payload, err = self._read_body()
            if err == "too large":
                return self._json({"error": "请求体过大"}, 413)
            if err or not isinstance(payload, dict):
                return self._json({"error": "bad json"}, 400)
            code = str(payload.get("code") or "").strip()
            if not re.fullmatch(r"\d{6}", code):
                return self._json({"error": "代码需为 6 位数字"}, 400)
            if bool(payload.get("clear")):
                with _lock:
                    state = _read_json(STATE, {})
                    if isinstance(state.get(code), dict):
                        state[code].pop("plan", None)
                        _write_json(STATE, state)
                return self._json({"ok": True, "code": code, "plan": None})
            def _num_or_none(k):
                v = payload.get(k)
                if v in (None, ""):
                    return None
                try:
                    v = round(float(v), 3)
                except (TypeError, ValueError):
                    raise ValueError(f"{k} 需为数字")
                if v <= 0:
                    raise ValueError(f"{k} 需大于 0")
                return v
            try:
                stop = _num_or_none("stop")
                target = _num_or_none("target")
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
            if stop is None and target is None:
                return self._json({"error": "止损和目标至少填一个"}, 400)
            if stop and target and stop >= target:
                return self._json({"error": "止损必须低于目标价"}, 400)
            thesis = str(payload.get("thesis") or "").strip()[:120]
            size = str(payload.get("size") or "").strip()[:20]
            with _lock:
                state = _read_json(STATE, {})
                entry = state.get(code)
                if not isinstance(entry, dict) or entry.get("tag") != "held":
                    return self._json({"error": "只有「已购」的票才能登记建仓计划"}, 404)
                cost = entry.get("buy_price")
                if stop and cost and stop >= cost:
                    return self._json({"error": f"止损 {stop} 不该高于买入价 {cost}（那是止盈位）"}, 400)
                entry["plan"] = {"stop": stop, "target": target, "size": size,
                                 "thesis": thesis, "set_at": time.strftime("%Y-%m-%d %H:%M")}
                state[code] = entry
                _write_json(STATE, state)
                adv = _ADV.get("data")
                if adv:                       # 计划变了，持仓建议缓存立即失效
                    _ADV["ts"] = 0
            return self._json({"ok": True, "code": code, "plan": entry["plan"]})

        if path != "/api/state":
            return self._send(404, "not found", "text/plain; charset=utf-8")
        payload, err = self._read_body()
        if err == "too large":
            return self._json({"error": "请求体过大"}, 413)
        if err or not isinstance(payload, dict):
            return self._json({"error": "bad json"}, 400)
        with _lock:
            state = _read_json(STATE, {})
            code = str(payload.get("code", ""))
            tag = payload.get("tag")
            if not code:
                return self._json({"error": "missing code"}, 400)
            if not re.fullmatch(r"\d{6}", code):
                return self._json({"error": "代码需为 6 位数字"}, 400)
            # 覆盖前留一份备份，误删标签还能找回
            try:
                if os.path.exists(STATE):
                    with open(STATE, "rb") as src, open(STATE + ".bak", "wb") as dst:
                        dst.write(src.read())
            except Exception:  # noqa: BLE001
                pass
            if tag in (None, "", "none"):
                state.pop(code, None)          # 移出：连买入记录一起删掉
            else:
                old = state.get(code) if isinstance(state.get(code), dict) else {}
                entry = {"tag": tag, "at": time.strftime("%Y-%m-%d %H:%M")}
                if tag == "held":
                    bd = str(payload.get("buy_date") or "").strip()
                    bp = payload.get("buy_price")
                    if bd and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", bd):
                        return self._json({"error": "买入日期格式需为 YYYY-MM-DD"}, 400)
                    if bp not in (None, ""):
                        try:
                            bp = round(float(bp), 3)
                        except (TypeError, ValueError):
                            return self._json({"error": "买入价需为数字"}, 400)
                        if bp <= 0:
                            return self._json({"error": "买入价需大于 0"}, 400)
                    else:
                        bp = None
                    entry["buy_date"] = bd or entry["at"][:10]
                    entry["buy_price"] = bp
                    # 改标签时别把风控状态冲掉（2026-12-22 审核 P1-6）：
                    # 计划、棘轮锁、执行回填都要跟着走；但成本改了，旧的锁定价就没意义了。
                    if old.get("plan"):
                        entry["plan"] = old["plan"]
                    if old.get("order"):
                        entry["order"] = old["order"]
                    if old.get("stop_lock") and old.get("buy_price") == bp:
                        entry["stop_lock"] = old["stop_lock"]
                state[code] = entry
            _write_json(STATE, state)
        return self._json(state)


# ---------- K 线每日快照 ----------
KLINE_PERIODS = {"day": ("day", 320), "week": ("week", 200), "month": ("month", 120)}


def archive_kline(payload, hhmm=None):
    """把入选标的 + 已购/观望 的当日 K 线落一份到 data/YYYYMMDD/kline_HHMM.json。

    只存用得上的票（约 50–70 只 × 3 周期 ≈ 1–2MB/天）；
    全市场 3380 只全存约 47MB/天、一年 12GB，默认不做。
    """
    syms = {}
    for lv in ("day", "week", "month"):
        for r in ((payload.get("levels") or {}).get(lv) or {}).get("rows") or []:
            sym = r.get("sym") or (("sh" if r["code"][0] == "6" else "sz") + r["code"])
            syms[sym] = True
    for code in (_read_json(STATE, {}) or {}):
        if re.fullmatch(r"\d{6}", code):
            syms[("sh" if code[0] == "6" else "sz") + code] = True
    if not syms:
        return None
    snap = {}
    for sym in sorted(syms):
        item = {}
        for lv, (period, n) in KLINE_PERIODS.items():
            try:
                bars = data.fetch_kline(sym, n=n, cache_dir=os.path.join(BASE, ".cache"),
                                       period=period)
            except Exception:  # noqa: BLE001
                continue
            # 归档只保 3 位小数：复权价原始位数很长，四舍五入后体积约减一半
            item[period] = [{"d": b["d"], "o": round(b["o"], 3), "h": round(b["h"], 3),
                             "l": round(b["l"], 3), "c": round(b["c"], 3),
                             "v": int(b["v"])} for b in bars]
        if item:
            snap[sym] = item
    return store.save_kline(snap, hhmm=hhmm, note="收盘")


def _port_alive(port):
    """端口上是否已经有本应用在应答（避免重复实例抢同一端口）。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as r:
            return b"server_time" in r.read(4000)
    except Exception:  # noqa: BLE001
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1",
                    help="默认 127.0.0.1 仅本机可访问；确需手机同 WiFi 访问时显式传 --host 0.0.0.0")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--no-scheduler", action="store_true", help="不开定时自动刷新")
    args = ap.parse_args()

    os.makedirs(WEB, exist_ok=True)
    os.makedirs(LOGS, exist_ok=True)
    try:
        moved = store.migrate_legacy()
        if moved:
            log(f"[data] 旧快照迁入 data/ 共 {moved} 份")
    except Exception as exc:  # noqa: BLE001
        log(f"[data] 迁移失败 {exc}")
    if not os.path.exists(os.path.join(OUT, "data.json")):
        print("提示：尚未生成数据，请先运行  python run.py --all")

    # 单实例保护：Windows 的 SO_REUSEADDR 允许两个进程同时占同一端口，
    # 会出现"旧进程还在服务、新代码不生效"，先探一下端口。
    # 已经在跑时不报错退出，而是直接把面板打开——桌面图标的意义是"看面板"，
    # 不是"再启一个服务"（自启已经把服务拉起来了）。
    try:
        if _port_alive(args.port):
            url = f"http://127.0.0.1:{args.port}/"
            print(f"服务已在运行，直接打开面板：{url}")
            log(f"[boot] 已有实例在跑，打开面板 {url}")
            if not args.no_browser:
                webbrowser.open(url)
            return
    except Exception:  # noqa: BLE001
        pass
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    PORT[0] = args.port
    # 落一份 PID，停止脚本按这个精确杀，不用靠命令行猜（启动.bat 里是相对路径）
    try:
        os.makedirs(OUT, exist_ok=True)
        with open(os.path.join(OUT, "server.pid"), "w", encoding="utf-8") as fp:
            fp.write(str(os.getpid()))
    except Exception as exc:  # noqa: BLE001
        log(f"[boot] 写 PID 失败 {exc}")
    if not args.no_scheduler:
        threading.Thread(target=_scheduler, daemon=True).start()
        threading.Thread(target=_monitor_loop, daemon=True).start()
        _catch_up()
    url = f"http://127.0.0.1:{args.port}/"
    lan = f"http://{_lan_ip()}:{args.port}/"
    print(f"服务已启动：{url}")
    print(f"手机/局域网：{lan}   （首次打开后在页面底部输入访问口令；口令不放进 URL）")
    log(f"[boot] host={args.host} port={args.port}")
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")


def _catch_up():
    """开机/重启时如果今天该跑却没跑（休眠错过 09:00），补一次扫描。"""
    try:
        now = datetime.datetime.now()
        if now.weekday() >= 5:
            return
        hm = now.hour * 60 + now.minute
        if hm < 9 * 60 + 5 or hm > 14 * 60 + 55:
            return
        gen = str((_read_json(os.path.join(OUT, "data.json"), {}) or {}).get("generated_at") or "")
        if gen[:10] == now.strftime("%Y-%m-%d"):
            return
        log("[catchup] 今天还没有扫描结果，启动补跑一次")
        start_refresh("启动补跑", push=True)
    except Exception as exc:  # noqa: BLE001
        log(f"[catchup] {exc}")


if __name__ == "__main__":
    main()

