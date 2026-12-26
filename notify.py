# -*- coding: utf-8 -*-
"""提醒推送：把选股结果 / 到价提醒发到手机。

支持通道（config.json 里选一个填）：
  feishu      飞书群机器人
  wecom       企业微信群机器人
  dingtalk    钉钉群机器人（支持加签）
  bark        iOS Bark（api.day.app，最像原生通知）
  serverchan  Server酱（推送到微信服务号）
  pushplus    PushPlus（推送到微信公众号）
  telegram    Telegram Bot
  custom      任意 HTTP 接口：POST {"text": "..."}，或 GET url?text=...

配置示例（保留旧字段 webhook 也兼容，按域名自动识别）：

{
  "notify": {
    "channel": "feishu",
    "url": "https://open.feishu.cn/open-apis/bot/v2/hook/xxxx"
  }
}

  bark:       {"channel":"bark","key":"你的BarkKey"}
  serverchan: {"channel":"serverchan","key":"SCTxxxxx"}
  pushplus:   {"channel":"pushplus","key":"你的token"}
  telegram:   {"channel":"telegram","token":"123:ABC","chat_id":"你的id"}
  dingtalk:   {"channel":"dingtalk","url":"https://oapi.dingtalk.com/robot/send?access_token=xxx","secret":"SECxxx"}

命令行自测：python notify.py "测试消息"
"""
import hashlib
import hmac
import base64
import json
import os
import sys
import time
import urllib.parse
import urllib.request


def _base_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


BASE = _base_dir()
TIMEOUT = 10


def _cfg():
    try:
        with open(os.path.join(BASE, "config.json"), "r", encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:  # noqa: BLE001
        return {}


def _detect(channel, url):
    """没写 channel 时按域名猜。"""
    if not channel and not (url or "").strip():
        return "none"
    if channel:
        return channel.lower()
    u = (url or "").lower()
    if "feishu" in u or "larksuite" in u:
        return "feishu"
    if "qyapi.weixin" in u or "wecom" in u:
        return "wecom"
    if "dingtalk" in u:
        return "dingtalk"
    if "day.app" in u:
        return "bark"
    if "ntfy" in u:
        return "ntfy"
    if "sctapi.ftqq" in u:
        return "serverchan"
    if "pushplus" in u:
        return "pushplus"
    if "telegram" in u:
        return "telegram"
    return "custom"


def _post_json(url, body, headers=None):
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read().decode("utf-8", "ignore")


def _post_form(url, form):
    req = urllib.request.Request(
        url, data=urllib.parse.urlencode(form).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read().decode("utf-8", "ignore")


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read().decode("utf-8", "ignore")


def _resolve():
    """返回 (channel, 参数字典)。优先 notify 段，其次旧 webhook 字段。"""
    cfg = _cfg()
    n = cfg.get("notify") or {}
    url = (n.get("url") or cfg.get("webhook") or "").strip()
    ch = _detect(n.get("channel"), url)
    return ch, {"url": url, "key": (n.get("key") or "").strip(),
                "token": (n.get("token") or "").strip(),
                "secret": (n.get("secret") or "").strip(),
                "chat_id": str(n.get("chat_id") or "").strip(),
                "smtp": n.get("smtp") or {}}


def stamp(s=None):
    """统一时间戳：2026-12-21 周一 09:00。s 可为 'YYYY-MM-DD HH:MM'。"""
    st = s if (s and len(str(s)) >= 16) else time.strftime("%Y-%m-%d %H:%M")
    try:
        tm = time.strptime(str(st)[:16], "%Y-%m-%d %H:%M")
        wd = "一二三四五六日"[tm.tm_wday]
        base = time.strftime("%Y-%m-%d", tm)
        return f"{base} 周{wd} {str(st)[11:16]}"
    except Exception:  # noqa: BLE001
        return time.strftime("%Y-%m-%d %H:%M")


def _title(text):
    """取第一行当标题，其余当正文。"""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return "结构选股台", ""
    head = lines[0].lstrip("【").replace("】", " · ").strip()
    return head[:40], text


def _send_mail(msg_cfg, text):
    """邮件通道：QQ/163/企业邮箱都行，授权码当密码。"""
    import smtplib
    from email.mime.text import MIMEText
    from email.header import Header

    host = (msg_cfg.get("host") or "").strip()
    port = int(msg_cfg.get("port") or 465)
    user = (msg_cfg.get("user") or "").strip()
    pwd = (msg_cfg.get("password") or "").strip()
    to = (msg_cfg.get("to") or user).strip()
    if not (host and user and pwd):
        return None
    body = MIMEText(text, "plain", "utf-8")
    title, _ = _title(text)
    body["Subject"] = Header(title, "utf-8")
    body["From"] = user
    body["To"] = to
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=TIMEOUT) as s:
            s.login(user, pwd)
            s.sendmail(user, [to], body.as_string())
    else:
        with smtplib.SMTP(host, port, timeout=TIMEOUT) as s:
            s.starttls()
            s.login(user, pwd)
            s.sendmail(user, [to], body.as_string())
    return f"mail sent to {to}"


def _targets():
    """多通道：notify.targets 列表；没有则回落到单通道。"""
    cfg = _cfg()
    ts = (cfg.get("notify") or {}).get("targets") or []
    out = []
    for t in ts:
        if not isinstance(t, dict):
            continue
        url = (t.get("url") or "").strip()
        ch = _detect(t.get("channel"), url)
        out.append((ch, {"url": url,
                         "key": (t.get("key") or "").strip(),
                         "token": (t.get("token") or "").strip(),
                         "secret": (t.get("secret") or "").strip(),
                         "chat_id": str(t.get("chat_id") or "").strip(),
                         "smtp": t.get("smtp") or {}}))
    return out


def send(text, cfg=None):
    """发送纯文本到所有已配置通道。返回 (是否至少一条成功, 明细)。"""
    multi = _targets()
    if multi:
        results = []
        any_ok = False
        for ch, p in multi:
            ok, info = _send_one(ch, p, text)
            any_ok = any_ok or ok
            results.append(f"{ch}={'OK' if ok else 'FAIL'}")
        return any_ok, " · ".join(results)
    ch, p = _resolve()
    return _send_one(ch, p, text)


def _send_one(ch, p, text):
    """按通道发送一条。返回 (ok, 说明)。"""
    url, key = p["url"], p["key"]

    if ch == "none":
        print(f"[push:off] {text}")
        return False, "未配置推送通道"
    if ch in ("feishu", "wecom", "dingtalk", "custom") and not url:
        print(f"[push:off] {text}")
        return False, "未配置 webhook"
    if ch in ("bark", "serverchan", "pushplus") and not key:
        print(f"[push:off] {text}")
        return False, "未配置 key"
    if ch == "telegram" and not (p["token"] and p["chat_id"]):
        print(f"[push:off] {text}")
        return False, "未配置 telegram token/chat_id"

    try:
        if ch == "feishu":
            # 飞书「自定义关键词」同样卡正文：必须含关键词，否则 19024 拒收
            body_text = text if "选股台" in text else f"结构选股台\n{text}"
            body = {"msg_type": "text", "msgtype": "text",
                    "content": {"text": body_text}}
            if p["secret"]:
                # 飞书签名校验：key = timestamp\nsecret，消息体为空，结果 base64
                ts = str(int(time.time()))
                key = f"{ts}\n{p['secret']}"
                sign = base64.b64encode(
                    hmac.new(key.encode("utf-8"), b"", hashlib.sha256).digest()).decode()
                body["timestamp"] = ts
                body["sign"] = sign
            raw = _post_json(url, body)
        elif ch == "wecom":
            raw = _post_json(url, {"msgtype": "text", "text": {"content": text}})
        elif ch == "dingtalk":
            target = url
            # 钉钉「自定义关键词」安全方式：正文必须含关键词，否则 310000 拒收
            body_text = text if "选股台" in text else f"结构选股台\n{text}"
            if p["secret"]:
                ts = str(round(time.time() * 1000))
                sign_str = f"{ts}\n{p['secret']}"
                sign = urllib.parse.quote_plus(base64.b64encode(
                    hmac.new(p["secret"].encode(), sign_str.encode(),
                             hashlib.sha256).digest()))
                target = f"{url}&timestamp={ts}&sign={sign}"
            raw = _post_json(target, {"msgtype": "text", "text": {"content": body_text}})
        elif ch == "bark":
            title, body = _title(text)
            host = url.rstrip("/") if url else "https://api.day.app"
            raw = _get(f"{host}/{key}/{urllib.parse.quote(title)}/{urllib.parse.quote(body)}"
                       "?group=结构选股&isArchive=1")
        elif ch == "serverchan":
            title, body = _title(text)
            raw = _post_form(f"https://sctapi.ftqq.com/{key}.send",
                             {"title": title, "desp": body})
        elif ch == "pushplus":
            title, body = _title(text)
            raw = _post_json("https://www.pushplus.plus/send",
                             {"token": key, "title": title, "content": body.replace("\n", "<br>"),
                              "template": "html"})
        elif ch == "ntfy":
            title, body = _title(text)
            host = (url.rstrip("/") if url else "https://ntfy.sh")
            topic = key or "structure_scan"
            req = urllib.request.Request(
                f"{host}/{topic}",
                data=body.encode("utf-8"),
                headers={"Content-Type": "text/plain; charset=utf-8",
                         "Title": "StockScan", "Priority": "default",
                         "Tags": "chart_with_upwards_trend"},
                method="POST")
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                raw = resp.read().decode("utf-8", "ignore")
        elif ch == "email":
            raw = _send_mail(p["smtp"], text)
            if raw is None:
                print(f"[push:off] {text}")
                return False, "未配置 smtp（host/user/password）"
        elif ch == "telegram":
            raw = _post_json(f"https://api.telegram.org/bot{p['token']}/sendMessage",
                             {"chat_id": p["chat_id"], "text": text})
        elif ch == "custom":
            raw = _post_json(url, {"text": text})
        else:
            print(f"[push:off] 未知通道 {ch}")
            return False, f"未知通道 {ch}"

        if ch in ("ntfy", "email"):
            print(f"[push:ok] {raw[:120]}")
            return True, raw
        low = raw.lower()
        if any(k in low for k in ('"errcode":0', '"code":0', '"ok":true', '"errno":0',
                                  '"StatusCode":0', '"success":true')):
            print(f"[push:ok] {raw[:120]}")
            return True, raw
        if ch == "bark" and '"code":200' in raw:
            print(f"[push:ok] {raw[:120]}")
            return True, raw
        # 结构化错误：飞书 code / 钉钉·企微 errcode 非 0 都算失败，不能再当成功
        try:
            obj = json.loads(raw)
        except Exception:  # noqa: BLE001
            obj = {}
        if isinstance(obj, dict):
            code = obj.get("code", obj.get("errcode", obj.get("StatusCode")))
            if code is not None and str(code) not in ("0", "200"):
                print(f"[push:fail] {raw[:200]}")
                return False, raw
        print(f"[push:?] {raw[:200]}")
        return True, raw
    except Exception as exc:  # noqa: BLE001
        print(f"[push:fail] {exc}")
        return False, str(exc)


def _signal_brief(sig):
    """把一条结构信号压成两行可执行文本：买点区 + 止损/目标 + 现在能不能挂。

    状态判定沿用 plan.py 的口径：现价高于突破位 → 不追；低于回抽价 → 挂单等；
    中间 → 在买点区内。`pending` 是结构未确认，必须标出来，否则等于鼓励提前进。
    """
    try:
        price, bl, bh = float(sig.get("price")), float(sig.get("buy_low")), float(sig.get("buy_high"))
        stop, target = float(sig.get("stop")), float(sig.get("target"))
    except (TypeError, ValueError):
        return ["   买点　结构数据不全，回面板看"]
    lv = {"day": "短线", "week": "中线", "month": "长线"}.get(sig.get("_lv"), sig.get("_lv") or "")
    typ = sig.get("type") or "结构"
    pend = "（结构未确认）" if sig.get("pending") else ""
    if price > bh:
        state, how = "已过突破位，不追，等回抽", "暂不挂买入单"
    elif price < bl:
        state, how = "未到买点", f"可挂定价买入，触发价 {bl:.2f}"
    else:
        state, how = "在买点区内", f"可挂定价买入，触发价 {bl:.2f}"
    return [f"   买点　{lv}{typ}{pend} · 回抽 {bl:.2f} / 突破 {bh:.2f}（{state}）",
            f"   风控　止损 {stop:.2f} / 目标 {target:.2f} · {how}"]


def format_autoscore(rows, total=None, generated_at=None, hold_codes=None, limit=8,
                     signals=None, sig_only=None, pending_count=0,
                     exec_n=None, unchecked=None, promoted=None, dropped=None, prev_day=None):
    """系统评分榜的推送正文：入选（过闸）多少就写多少，最多列 limit 只并注明其余。

    rows 必须是**已过五闸**的行（core/candidate），未入档的不进推送 —— 推送只能放
    "系统认为可买"的东西，把排名当推荐发出去就是在凑数。

    signals: {code: 结构信号行}。**评分只回答"值不值得买"，买点由结构信号回答**：
    有信号就附三价和"现在能不能挂"，没信号就明写"只观察、别挂买入单"，不硬凑价位。

    sig_only: 今日有结构买点、但没进评分榜的票（[{sig, total, verdict}]）。不写这一段，
    手机端会以为"今天没东西做"，而实际上结构信号是另一套口径 —— 两套都不藏，交给人判断。
    """
    rows = list(rows or [])
    total = total if total is not None else len(rows)
    sigs = signals or {}
    core = sum(1 for r in rows if r.get("tier") == "core")
    cand = sum(1 for r in rows if r.get("tier") == "candidate")
    sep = "─" * 20
    lines = ["结构选股台 · 系统评分榜",
             stamp(generated_at), sep]
    if not rows:
        lines.append(f"池内 {total} 只，今日没有票过全部五道闸。")
        lines.append("这不是故障：门槛（base≥60、总分≥70、质量/估值≥3）没降，")
        lines.append("空仓等待也是执行纪律。")
        lines.append(sep)
        lines.append("以上为技术结构分析，不构成投资建议。")
        return "\n".join(lines)

    n_sig = sum(1 for r in rows[:limit] if str(r.get("code")) in sigs)
    lines.append(f"池内 {total} 只 · 入选 {len(rows)} 只（核心 {core} / 候选 {cand}）")
    lines.append(f"其中 {n_sig} 只有结构买点，其余只观察")
    if exec_n is not None:
        lines.append(f"今日可执行 {exec_n} 只" +
                     ("（评分入档 + 买点已确认 + 非日线档）" if exec_n else
                      ' —— 没有一只同时满足「评分合格」与「现在有确认买点」，空仓也是执行纪律'))
    lines.append("入选 = 五闸全过（三维/质量底线/总分/位置/确定性），按分数选，不凑数")
    lines.append(sep)
    hold = set(hold_codes or ())
    for i, r in enumerate(rows[:limit], 1):
        dims = r.get("dims") or {}
        tier = {"core": "核心", "candidate": "候选"}.get(r.get("tier"), "—")
        mark = " ·已持有" if str(r.get("code")) in hold else ""
        lines.append(f"{i}. {r.get('name')} {r.get('code')}　{r.get('total')} 分　{tier}{mark}")
        lines.append(f"   base {r.get('base')} · 置信 {r.get('confidence')} · "
                     f"{r.get('industry') or '—'}")
        lines.append(f"   质量 {dims.get('quality', '-')} · 需求 {dims.get('demand', '-')} · "
                     f"估值 {dims.get('valuation', '-')} · 壁垒 {dims.get('moat', '-')} · "
                     f"催化 {dims.get('catalyst', '-')} · 回报 {dims.get('return', '-')}")
        sig = sigs.get(str(r.get("code")))
        if sig:
            lines.extend(_signal_brief(sig))
        else:
            lines.append("   买点　当前无结构买点 —— 只观察，不挂买入单")
        if i < min(len(rows), limit):
            lines.append("")
    if len(rows) > limit:
        lines.append(f"…另有 {len(rows) - limit} 只入选，见面板「系统评分榜」。")
    if pending_count:
        lines.append(f"另有 {pending_count} 只结构待确认，只在面板观察区，不进推荐。")
    if promoted or dropped:
        lines.append(sep)
        lines.append(f"观察区变化（对比 {prev_day or '上一个记录日'}）")
        if promoted:
            lines.append("转正（结构已确认，重新核买点区再挂单）："
                         + "、".join(f"{n or c} {c}" for c, n in promoted[:4]))
        if dropped:
            lines.append("失效（结构没成立，不再跟）："
                         + "、".join(f"{n or c} {c}" for c, n in dropped[:4]))
    if sig_only:
        lines.append(sep)
        lines.append("今日有结构买点、但没进评分榜（两套口径并列，你自己定）")
        for i, item in enumerate(sig_only[:3], 1):
            sig = item.get("sig") or {}
            sc = item.get("total")
            why = item.get("why") or ""
            lines.append(f"{i}. {sig.get('name')} {sig.get('code')}　评分 {sc if sc is not None else '—'}"
                         + (f"（{why}）" if why else ""))
            lines.extend(_signal_brief(sig))
        if len(sig_only) > 3:
            lines.append(f"…另有 {len(sig_only) - 3} 只，见面板。")
    lines.append(sep)
    lines.append("评分榜只说明「值不值得买」，买点/止损/目标只由结构信号给。")
    if unchecked:
        lines.append(f"未评估（无数据源）：政策限制、产能过剩等 {len(unchecked)} 项否决——"
                     "「没扣分」不等于「没风险」")
    lines.append("以上为技术结构分析，不构成投资建议。")
    return "\n".join(lines)


def format_scan(payload):
    """把一次扫描结果格式化成手机可读的规范文本。"""
    rows = payload.get("rows") or []
    # 结构未确认的只留在 App 观察区，推送里不出现（回测该类无正期望）
    rows = [r for r in rows if not r.get("pending")]
    lv = payload.get("level", "短线")
    watch_only = bool(payload.get("watch_only"))
    sep = "─" * 20
    lines = ["结构选股台 · " + lv,
             stamp(payload.get("generated_at")),
             sep]
    if watch_only:
        lines.append("【仅观察】该档位回测为负期望（胜率约 40%/平均 −0.2%），")
        lines.append("仅供参考，不建议据此开新仓；等 30F 口径上线后再做。")
        lines.append(sep)
    head = f"候选 {payload.get('scanned') or '—'} 只 · 入选 {len(rows)} 只"
    if payload.get("pool_mode") == "on":
        fu = payload.get("funnel") or {}
        head = (f"池内 {payload.get('pool_size') or fu.get('pool_in') or 0} → "
                f"硬筛 {fu.get('hard_pass') or payload.get('scanned') or '—'} → "
                f"入信号 {fu.get('signal', len(rows))} · 入选 {len(rows)} 只")
    idx = payload.get("index") or []
    if idx:
        sh = next((i for i in idx if str(i.get("name", "")).startswith("上证")), None)
        if sh:
            head += f" · 上证 {sh.get('pct', 0):+.2f}%"
    lines.append(head)
    env = (payload.get("env_note") or "").strip()
    if env:
        lines.append("环境 " + env)
    lines.append(sep)

    if not rows:
        lines.append("今日无符合条件标的，空仓等待。")
    for i, r in enumerate(rows[:8], 1):
        p = r.get("plan") or {}
        pct = r.get("pct", 0) or 0
        pool_mark = f"[{r['pool_tag']}]" if r.get("pool_tag") else ""
        lines.append(f"{i}. {pool_mark}{r['name']} {r['code']}　{r['price']:.2f}　{pct:+.2f}%")
        mark = "（未确认）" if r.get("pending") else ""
        lines.append(f"   结构　{r['type']}{mark} · {r['score']} 分")
        lines.append(f"   买入　回抽 {r['buy_low']:.2f}　突破 {r['buy_high']:.2f}")
        lines.append(f"   风控　止损 {r['stop']:.2f}　目标 {r['target']:.2f}")
        if p:
            lines.append(f"   预期　+{p.get('up_pct', '-')}%　持有 {p.get('hold', '-')}")
        if i < min(len(rows), 8):
            lines.append("")
    lines.append(sep)
    lines.append("以上为技术结构分析，不构成投资建议。")
    return "\n".join(lines)


def configure(channel, value, chat_id=None):
    """把通道写进 config.json 的 notify 段。value 对 webhook 类是 url，对 key 类是 key。"""
    path = os.path.join(BASE, "config.json")
    cfg = _cfg()
    n = cfg.get("notify") or {}
    n["channel"] = channel.lower()
    for k in ("url", "key", "token", "secret", "chat_id"):
        n.setdefault(k, "")
    if channel.lower() in ("feishu", "wecom", "dingtalk", "custom"):
        n["url"] = value
    elif channel.lower() in ("bark", "serverchan", "pushplus"):
        n["key"] = value
    elif channel.lower() == "ntfy":
        n["key"] = value          # 值就是 topic 名
        if not n.get("url"):
            n["url"] = "https://ntfy.sh"
    elif channel.lower() == "telegram":
        n["token"] = value
        if chat_id:
            n["chat_id"] = str(chat_id)
    cfg["notify"] = n
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(cfg, fp, ensure_ascii=False, indent=2)
    return n


def add_target(channel, value, **extra):
    """往 notify.targets 追加一个通道（去重）。返回当前 targets。"""
    path = os.path.join(BASE, "config.json")
    cfg = _cfg()
    n = cfg.setdefault("notify", {})
    ts = n.setdefault("targets", [])
    ch = channel.lower()
    item = {"channel": ch}
    if ch in ("feishu", "wecom", "dingtalk", "custom"):
        item["url"] = value
    elif ch in ("bark", "serverchan", "pushplus", "ntfy"):
        item["key"] = value
        if ch == "ntfy":
            item["url"] = extra.get("url") or "https://ntfy.sh"
    elif ch == "telegram":
        item["token"] = value
        item["chat_id"] = str(extra.get("chat_id") or "")
    item.update({k: v for k, v in extra.items() if k in ("secret", "smtp")})

    for i, t in enumerate(ts):
        if _detect(t.get("channel"), t.get("url")) == ch:
            ts[i] = item          # 同通道覆盖，不重复推两遍
            break
    else:
        ts.append(item)

    with open(path, "w", encoding="utf-8") as fp:
        json.dump(cfg, fp, ensure_ascii=False, indent=2)
    return ts


if __name__ == "__main__":
    args = sys.argv[1:]

    if args and args[0] == "--add":
        if len(args) < 3:
            print("用法：python notify.py --add <channel> <url或key>")
            sys.exit(2)
        ch, val = args[1], args[2]
        extra = {}
        if "--secret" in args:
            extra["secret"] = args[args.index("--secret") + 1]
        ts = add_target(ch, val, **extra)
        print("当前通道：" + ", ".join(_detect(t.get("channel"), t.get("url")) for t in ts))
        ok, info = send("结构选股台 通道配置成功，选股结果和到价提醒会发到这里。")
        print("试推结果：", "成功" if ok else "失败", "|", str(info)[:200])
        sys.exit(0)

    if args and args[0] == "--set":
        if len(args) < 3:
            print("用法：python notify.py --set <channel> <url或key> [--chat <id>]")
            sys.exit(2)
        ch, val = args[1], args[2]
        chat = args[args.index("--chat") + 1] if "--chat" in args else None
        n = configure(ch, val, chat)
        print(f"已写入 config.json → channel={n['channel']}")
        ok, info = send("结构选股台 配置成功，之后选股结果和到价提醒会发到这里。")
        print("试推结果：", "成功" if ok else "失败", "|", str(info)[:200])
        sys.exit(0)

    msg = " ".join(args) or "结构选股台 推送自测：如果你收到这条，通道就通了。"
    names = [ch for ch, _ in _targets()]
    print(f"通道：{', '.join(names) if names else _resolve()[0]}")
    ok, info = send(msg)
    print("结果：", "成功" if ok else "失败", "|", str(info)[:200])
