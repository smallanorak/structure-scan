# -*- coding: utf-8 -*-
"""已购（持仓）分析：把单票三档结构判定 + 买入成本，翻译成一句能照做的建议。

设计原则：
1. **纯函数**。输入是 app.analyze_code() 的结果 + state.json 里那条买入记录，
   不碰网络、不读文件，方便单测和复盘时重算。
2. **口径与全站一致**：周线（中线）是唯一回测正期望的档位，所以持仓管理
   默认按周线的结构止损/目标走；日线只作参考（该档回测负期望，不作加仓依据）。
3. **建议必须可解释**：每条建议都带 reasons，说清"因为哪条结构/哪个价位"，
   不允许出现没有依据的"看多/看空"。
4. **风险优先于机会**：所有判定里，离场/减仓的检查排在加仓之前。
"""
import datetime

LABEL = {"day": "短线·日线", "week": "中线·周线", "month": "长线·月线"}

# 成本预算止损：从**买入价**算，最多允许亏多少（%，负数）。
# 2026-12-22 审核 P1-2：原来只有结构止损，没有"这笔钱最多亏多少"的约束，
# 实测出现"浮亏 -5.45% 仍建议持有，风险线在成本下方 -18.8%"——对中线单票等于没有风控。
MAX_LOSS = {"day": -6.0, "week": -10.0, "month": -15.0}

# 建议档：label 给界面/推送直接用
ACTION = {
    "add":  ("可加仓", "#d4a017"),
    "hold": ("持有", "#74c0fc"),
    "trim": ("减仓", "#ffa94d"),
    "exit": ("离场", "#ff6b6b"),
    "wait": ("观察", "#8b98a5"),
}


def _f(v, n=2):
    return round(v, n) if isinstance(v, (int, float)) else None


def _hold_days(buy_date, today=None):
    try:
        d0 = datetime.datetime.strptime(str(buy_date)[:10], "%Y-%m-%d").date()
    except Exception:  # noqa: BLE001
        return None
    d1 = today or datetime.date.today()
    return max(0, (d1 - d0).days)


def _lv_ok(row):
    return bool(row) and not row.get("error") and row.get("type")


def _is_buy(t):
    return bool(t) and str(t).startswith(("三买", "二买", "一买"))


def advise(res, st, pool=None):
    """res: analyze_code() 返回；st: state.json 里 {'tag','buy_date','buy_price'}。

    pool: 选池层口径 `{"active": bool, "in_pool": bool, "tier": str}`。
          `active=True and in_pool=False` → 池外持仓，**只减不加**（§13.7）：
          加仓动作一律降级成持有，减仓/离场照常（风控不能被池子口径挡掉）。

    返回结构见模块文档，字段全部可直接塞进前端/推送文本。
    """
    st = st or {}
    res = res or {}
    pool = pool or {}
    restricted = bool(pool.get("active")) and not pool.get("in_pool")
    out = {
        "code": res.get("code") or st.get("code") or "",
        "name": res.get("name") or "",
        "price": _f(res.get("price")),
        "pct": _f(res.get("pct")),
        "cost": _f(st.get("buy_price"), 3),
        "buy_date": st.get("buy_date") or "",
        # 执行回填：挂没挂条件单、成交在什么价。复盘/归因优先用 fill_price 做基准，
        # 没有就退回信号价（review.run_review 里实现）。
        "order": st.get("order") or {},
        # 建仓计划（用户登记，不可事后重算）：页面据此显示"已登记/未登记"
        "plan": st.get("plan") or {},
        "stop_lock": _f(st.get("stop_lock"), 3),
        "hold_days": _hold_days(st.get("buy_date")),
        "pnl_pct": None,
        "action": "wait",
        "action_label": ACTION["wait"][0],
        "headline": "",
        "reasons": [],
        "stop": None, "target": None, "stop_kind": None,
        "risk_pct": None, "up_pct": None, "rr": None,
        "levels": [],
        "ok": True,
        "restricted": "", "pool_note": "",
    }

    price, cost = out["price"], out["cost"]
    if price and cost:
        out["pnl_pct"] = round((price / cost - 1) * 100, 2)

    lv = res.get("levels") or {}
    for k in ("day", "week", "month"):
        r = lv.get(k) or {}
        if not r:
            continue
        out["levels"].append({
            "lv": k, "label": LABEL[k],
            "type": r.get("type") or "", "pending": bool(r.get("pending")),
            "sell": (r.get("sell") or {}).get("reason") or "",
            "stop": _f(r.get("stop")), "target": _f(r.get("target")),
            "score": r.get("score"),
            "err": r.get("error") or "",
        })

    reasons = out["reasons"]

    # ---- 0. 数据可用性：宁可说"看不到"，也不给瞎建议 ----
    if res.get("error"):
        out["action"], out["action_label"] = "wait", ACTION["wait"][0]
        out["headline"] = "取不到行情，暂不判断"
        reasons.append(str(res.get("error")))
        out["ok"] = False
        return out
    day, week, month = lv.get("day") or {}, lv.get("week") or {}, lv.get("month") or {}
    if not any(_lv_ok(x) for x in (day, week, month)):
        errs = [x.get("error") for x in (week, day, month) if x.get("error")]
        out["action"], out["action_label"] = "wait", ACTION["wait"][0]
        out["headline"] = "结构数据不足，暂不判断"
        reasons.append(errs[0] if errs else "三档都没有可用的 K 线数据（可能是新股/ETF/停牌）")
        out["ok"] = False
        return out

    # 持仓管理基准：周线优先（唯一正期望档），周线缺就退日线
    base_lv, base = ("week", week) if _lv_ok(week) else ("day", day)
    struct_stop, target = base.get("stop"), base.get("target")
    # 没有买点结构时 base 不带 stop/target：改用近 60 根 K 线低点当风险线（客观价位，
    # 不是拍出来的），否则"按止损持有"会变成"按 — 持有"。目标位不硬凑。
    need_lo60 = not struct_stop and base.get("lo60")
    if need_lo60:
        struct_stop = base.get("lo60")

    # 止损取**四条里最严的那条**（价格最高 = 最快触发）：
    #   结构止损 / 成本预算止损 / 用户登记的计划止损 / 上一次已锁定的止损
    # 并且**只上移不下移**（棘轮）：否则价格创新低时止损跟着下移，等于没有止损。
    plan = st.get("plan") or {}
    plan_stop = _f(plan.get("stop"), 3)
    lock = _f(st.get("stop_lock"), 3)
    max_loss = MAX_LOSS.get(base_lv, -10.0)
    cost_floor = round(cost * (1 + max_loss / 100.0), 3) if cost else None
    stop, stop_src = None, ""
    for name, v in (("结构", struct_stop), ("成本预算", cost_floor),
                    ("计划", plan_stop), ("锁定", lock)):
        if v and (stop is None or v > stop):
            stop, stop_src = v, name
    # 建仓时登记的目标位优先于系统算的目标：那是"到点就走"的纪律，
    # 系统算得更高也不该改计划（否则每次结构延伸都会把目标抬走，永远不到点）。
    if plan.get("target"):
        target = _f(plan.get("target"), 3)
    if price:
        if stop:
            out["risk_pct"] = round((price - stop) / price * 100, 2)
        if target:
            out["up_pct"] = round((target - price) / price * 100, 2)
        if out["risk_pct"] and out["up_pct"] and out["risk_pct"] > 0 and out["up_pct"] > 0:
            out["rr"] = round(out["up_pct"] / out["risk_pct"], 2)
    out["stop"], out["target"] = _f(stop), _f(target)
    out["stop_kind"] = {"成本预算": "cost", "计划": "plan", "锁定": "lock"}.get(
        stop_src, "lo60" if need_lo60 else ("struct" if stop else None))
    out["stop_src"] = stop_src
    out["max_loss_pct"] = max_loss
    # 交给上层写回 state：下次起这条线只许往上挪
    out["stop_lock"] = out["stop"]
    pnl = out["pnl_pct"]
    if need_lo60:
        reasons.append(f"{LABEL[base_lv]}当前没有买点结构，结构风险线用近 60 根 K 线低点 {_fmt(struct_stop)}")
    if cost_floor and stop_src == "成本预算":
        reasons.append(f"成本预算止损 {cost_floor}（买入价 {cost:.3f} 的 {max_loss:.0f}%）比结构止损更严，以它为准")
    elif cost_floor:
        # 这里的措辞必须跟着"最终取值"走：不能写"暂不触发"，因为可能现价早就跌破了，
        # 只是被更严的锁定线/计划线盖住（2026-12-22 实测 601618 就出现了这句自相矛盾的话）。
        reasons.append(f"成本预算线 {cost_floor}（买入价 {max_loss:.0f}%）低于当前止损 {_fmt(stop)}"
                       f"（{stop_src or '结构'}），按更严的那条执行")
    # 成本与现价差距过大：先怀疑录错了成本/代码（分红送股、场外净值、手误），别照着算。
    # 只在**亏损 ≥20%** 时要求人工复核（赚了大钱说明成本低是对的，不该拦减仓）；
    # 且结构已明确破位（三卖 / 跌破结构止损）时仍然放行离场——那种情况无论成本对错都该走。
    need_review = pnl is not None and pnl <= -20
    if need_review:
        reasons.append(f"⚠ 成本与现价相差 {pnl:+.1f}%：常见原因是拆分/份额变更、填错代码、把净值当价格")
        reasons.append("核对无误后按风险线自己判断；核对之前不要依据本页加减仓")

    action, head = "hold", ""

    # ---- 1. 结构转弱：周/月出现三卖 —— 最优先，先保命 ----
    weak = None
    for k, r in (("月线", month), ("周线", week)):
        if r.get("sell"):
            weak = (k, r["sell"].get("reason") or "结构转弱")
            break
    if weak:
        if pnl is not None and pnl < 0:
            action = "exit"
            head = f"{weak[0]}结构走坏，浮亏中先离场"
            reasons.append(f"{weak[0]}出现三卖：{weak[1]}（中枢被跌破，不是回抽）")
            reasons.append("已亏钱的票不摊平、不硬扛，等结构重新走出买点再看")
        else:
            action = "trim"
            head = f"{weak[0]}结构走坏，先减一半锁利"
            reasons.append(f"{weak[0]}出现三卖：{weak[1]}")
            reasons.append(f"当前浮动 {pnl:+.2f}%，先把利润落袋，余仓按周线止损 {_fmt(stop)} 管理"
                           if pnl is not None else "先减仓，余仓按周线止损管理")
    elif week.get("sell") is None and day.get("sell") and pnl is not None and pnl >= 5:
        # 日线三卖 + 已有浮盈：短级别走坏，减仓处理（比周线更早一点）
        action = "trim"
        head = "日线转弱，浮盈先减一半"
        reasons.append(f"日线三卖：{day['sell'].get('reason')}")
        reasons.append("周线还没坏，留一半让利润跑")

    # ---- 2. 跌破止损线 —— 无条件离场（结构 / 成本预算 / 登记计划 / 已锁定，取最严那条）----
    if action != "exit" and price and stop and price <= stop:
        action = "exit"
        if stop_src == "成本预算":
            head = f"已跌破成本预算止损 {stop:.3f}（买入价 {max_loss:.0f}%），止损先执行"
            reasons.append(f"现价 {price:.2f} ≤ 成本预算线 {stop}：这只票的亏损预算已经用完")
            reasons.append("不要因为「结构还没坏」继续拿：预算止损的作用就是在结构之前先把损失框住")
        elif stop_src == "计划":
            head = f"已跌破建仓计划止损 {stop:.3f}，按计划执行"
            reasons.append(f"现价 {price:.2f} ≤ 计划止损 {stop}：建仓时定下的失效条件已触发")
        else:
            head = f"已跌破{LABEL[base_lv]}止损 {stop:.2f}，止损先执行"
            reasons.append(f"现价 {price:.2f} ≤ 止损 {stop:.2f}：买入逻辑已经不成立")
        if pnl is not None:
            reasons.append(f"当前浮动 {pnl:+.2f}%，按纪律出，别等反抽")

    # ---- 3. 深亏且无新买点：减半，禁止补仓 ----
    if action == "hold" and pnl is not None and pnl <= -12 and not _is_buy(week.get("type")):
        action = "trim"
        head = f"浮亏 {pnl:.1f}%，减半控制风险"
        reasons.append("亏损已超过结构止损的合理容忍度，且周线没有新的买点结构")
        reasons.append("不要为了摊低成本加仓：没有买点支撑的加仓只是加大亏损")

    # ---- 4. 已达目标价：先卖一半 ----
    if action == "hold" and price and target and price >= target:
        action = "trim"
        head = f"已达{LABEL[base_lv]}目标 {target:.2f}，先卖一半"
        reasons.append("计划目标位已到，按计划落袋；剩余仓位改用回撤止盈")

    # ---- 5. 加仓机会：周线三买确认且现价仍在买点带内 ----
    if action == "hold" and _lv_ok(week) and _is_buy(week.get("type")) and not week.get("pending"):
        bh = week.get("buy_high") or 0
        if price and bh and price <= bh * 1.01 and (pnl is None or pnl < 10):
            action = "add"
            head = "周线三买成立，现价仍在买点带内"
            reasons.append(f"周线 {week['type']}：现价 {price:.2f} 未突破买点上限 {bh:.2f}，可加原仓位的一半")
            reasons.append(f"加仓后整体按周线止损 {_fmt(week.get('stop'))} 统一管理")
        else:
            head = "周线三买成立，持有但不再追高"
            reasons.append(f"周线 {week['type']} 结构还在，但现价 {_fmt(price)} 已高出买点上限 {_fmt(bh)}")
            reasons.append("追高进场会把成本抬高、把盈亏比打坏，持有原仓位即可")
    elif action == "hold":
        if week.get("pending"):
            head = "周线三买未确认，持有观察"
            reasons.append("回抽一度进入中枢上沿、尚未重新站上，结构未确认")
            reasons.append("未确认的买点不加仓，等下一根 K 线确认后再评估")
        elif _lv_ok(day) and _is_buy(day.get("type")):
            head = "只有日线买点，按原计划持有"
            reasons.append(f"日线 {day['type']}：该档位回测为负期望，只作参考，不作加仓依据")
            reasons.append(f"持仓管理仍按{LABEL[base_lv]}止损 {_fmt(stop)} / 目标 {_fmt(target)}")
        elif not _is_buy(week.get("type")):
            head = "当前无新买点，按风险线持有" if need_lo60 else "当前无新买点，按原止损持有"
            reasons.append("周线没有三买/二买结构：不加仓，也不因为短期波动砍仓")
            if need_lo60:
                # stop 现在是四路取最严后的合成值，未必等于 60 日低点（可能被成本预算/计划/锁定抬高）。
                # 原来一律写"近 60 根 K 线低点"是错的（6001700 实测：4.60 是计划止损，低点是 4.14）。
                src = f"{stop_src}，" if stop_src else ""
                reasons.append(f"红线是 {_fmt(stop)}（{src}结构低点 {_fmt(struct_stop)}），跌破再走")
            else:
                reasons.append(f"红线是{LABEL[base_lv]}止损 {_fmt(stop)}，跌破再走")

    # 兜底文案
    if not head:
        head = "持有，按计划管理"
        reasons.append(f"按{LABEL[base_lv]}止损 {_fmt(stop)} / 目标 {_fmt(target)} 管理")

    # ---- 6. 池外持仓：只减不加（放在最后，只压"加"，不压"减/离场"）----
    out["restricted"] = "only_reduce" if restricted else ""
    if restricted:
        out["pool_note"] = "池外持仓·只减不加"
        if action == "add":
            action = "hold"
            head = "池外持仓，只减不加：结构虽好也不加仓"
            reasons.append("该票不在生效池内（或已被打回观察）：按纪律只减不加，"
                           "要加仓先在打分页重新评分入池")
        else:
            reasons.append("池外持仓·只减不加：不加仓；触发风险线或目标位照常减/离场")

    # 通用补充：持有天数
    if out["hold_days"] is not None:
        reasons.append(f"已持有 {out['hold_days']} 天")

    # 成本疑似录错 + 没有**结构层面**的离场证据 → 不给操作指令。
    # 结构证据 = 三卖 / 已跌破结构止损（含 60 日低点）。成本预算止损依赖成本本身，
    # 成本可疑时不能拿它下指令（否则"成本填错"会被翻译成"马上清仓"）。
    struct_evidence = bool(weak) or bool(price and struct_stop and price <= struct_stop)
    if need_review and not struct_evidence:
        action = "wait"
        head = f"浮动 {pnl:+.1f}%，先核对成本价与代码，暂不给操作指令"
        # 降级后要把前面已经写下的"离场指令"撤掉，否则页面上会同时出现
        # "先核对成本"和"按纪律出，别等反抽"两句互相打脸的话（2026-12-22 实测 159267）。
        _drop = ("按纪律出", "不要因为「结构还没坏」", "亏损预算已经用完")
        reasons[:] = [r for r in reasons if not any(d in r for d in _drop)]
        reasons.append("成本核对之前，止损与减仓都不执行；核对完重新跑一次分析再决定")
        out["need_review"] = True

    out["action"] = action
    out["action_label"] = ACTION[action][0]
    out["headline"] = head
    return out


def _fmt(v):
    return f"{v:.2f}" if isinstance(v, (int, float)) and v else "—"


def summary(items, industry_of=None, max_holdings=8, max_per_industry=2):
    """组合层面的粗统计 + 最小集中度约束。

    只按等权算（state 里没有数量、没有市值，别假装知道仓位）。
    因为没有股数，仓位约束只能落到**只数**上：总只数上限、同行业只数上限。
    行业取不到（池外票没进 universe.json）就跳过并在 `industry_unknown` 里报数，不猜。
    """
    ok = [x for x in items if x.get("pnl_pct") is not None]
    base = {"n": len(items), "avg_pnl": None, "win": 0, "lose": 0, "need_action": 0}
    if ok:
        base.update({
            "avg_pnl": round(sum(x["pnl_pct"] for x in ok) / len(ok), 2),
            "win": sum(1 for x in ok if x["pnl_pct"] > 0),
            "lose": sum(1 for x in ok if x["pnl_pct"] <= 0),
            "need_action": sum(1 for x in items if x["action"] in ("add", "trim", "exit")),
        })

    ind, unknown = {}, 0
    for it in items:
        name = (industry_of or {}).get(str(it.get("code"))) or ""
        if not name:
            unknown += 1
            continue
        ind.setdefault(name, []).append(str(it.get("code")))
    conc = [{"industry": k, "codes": v, "n": len(v)}
            for k, v in sorted(ind.items(), key=lambda kv: -len(kv[1])) if len(v) > max_per_industry]
    warns = []
    if len(items) > max_holdings:
        warns.append(f"持仓 {len(items)} 只，超过只数上限 {max_holdings}（没有股数，只能按只数控）")
    for c in conc:
        warns.append(f"{c['industry']} 持有 {c['n']} 只（{'/'.join(c['codes'])}），"
                     f"超过同行业 {max_per_industry} 只上限 —— 一个行业出事会一起跌")
    base.update({"industry_conc": conc, "warns": warns,
                 "limits": {"max_holdings": max_holdings, "max_per_industry": max_per_industry},
                 "industry_unknown": unknown,
                 "concentration": sorted(ind.items(), key=lambda kv: -len(kv[1]))})
    return base


def format_text(items, when="", industry_of=None):
    """推送给手机看的持仓建议（纯文本，飞书/钉钉都能直发）。"""
    s = summary(items, industry_of=industry_of)
    sep = "─" * 20
    lines = ["结构选股台 · 持仓建议"]
    if when:
        lines.append(when)
    lines.append(sep)
    if s["avg_pnl"] is not None:
        lines.append(f"持仓 {s['n']} 只 · 等权平均 {s['avg_pnl']:+.2f}% · "
                     f"盈利 {s['win']} / 亏损 {s['lose']}")
    else:
        lines.append(f"持仓 {s['n']} 只")
    for w in s.get("warns") or []:
        lines.append(f"⚠ {w}")
    lines.append(sep)
    for it in items:
        pnl = it.get("pnl_pct")
        pnl_txt = f"{pnl:+.2f}%" if pnl is not None else "—"
        cost = it.get("cost")
        mark = "（池外·只减不加）" if it.get("restricted") else ""
        lines.append(f"【{it['action_label']}】{it['name']} {it['code']}{mark}")
        lines.append(f"　现价 {_fmt(it['price'])}　成本 {cost if cost else '未填'}　"
                     f"浮动 {pnl_txt}")
        lines.append(f"　{it['headline']}")
        for r in (it.get("reasons") or [])[:2]:
            lines.append(f"　· {r}")
        risk = []
        if it.get("stop"):
            risk.append(f"风险线 {_fmt(it['stop'])}")
        if it.get("target"):
            risk.append(f"目标 {_fmt(it['target'])}")
        if risk:
            lines.append("　" + "　".join(risk))
        lines.append("")
    lines.append(sep)
    lines.append("以上为技术结构分析，不构成投资建议。")
    return "\n".join(lines).strip()
