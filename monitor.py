# -*- coding: utf-8 -*-
"""盯盘提醒：读取最近一次扫描结果，轮询行情，触及触发/止损/目标就提醒。

用法：
  python monitor.py                 # 60 秒一轮，交易时段内自动运行
  python monitor.py --interval 30
  python monitor.py --once          # 只查一次（用于定时任务）

提醒只做提示，不连接任何券商接口，下单由人工完成。
"""
import argparse
import datetime
import json
import os
import sys
import time

import data
import notify

BASE = os.path.dirname(os.path.abspath(__file__))
LATEST = os.path.join(BASE, "out", "latest.json")


def load_watch():
    """读最近一次扫描的盯盘池：只留正式推荐行。

    观察区（pending，结构未确认）与短线仅观察档（watch_only）一律不发买入提醒，
    缺 stop/target/trigger 的行也跳过（tick 里会 KeyError）。
    """
    if not os.path.exists(LATEST):
        print("未找到扫描结果，请先运行: python run.py")
        sys.exit(1)
    with open(LATEST, "r", encoding="utf-8") as fp:
        payload = json.load(fp)
    out = []
    for r in payload.get("rows") or []:
        if r.get("pending"):
            continue
        # 池内票的短线档按 §13.9 进监控池（只提示位置），池外 watch_only 仍然不进
        if r.get("watch_only") and not r.get("pool_tag"):
            continue
        if not (r.get("stop") and r.get("target") and (r.get("buy_low") or r.get("trigger"))):
            continue
        out.append(r)
    return out


def in_session(now=None):
    now = now or datetime.datetime.now()
    if now.weekday() >= 5:
        return False
    hm = now.hour * 100 + now.minute
    return (930 <= hm <= 1130) or (1300 <= hm <= 1500)


def tick(watch, state):
    syms = [w["sym"] for w in watch]
    quotes = data.fetch_quotes(syms, batch=60)
    hits = []
    for w in watch:
        q = quotes.get(w["sym"])
        if not q:
            continue
        price = q["price"]
        st = state.setdefault(w["code"], {})
        bl = w.get("buy_low") or w["trigger"]
        bh = w.get("buy_high") or bl * 1.03

        if not st.get("exit"):
            if price <= w["stop"]:
                hits.append(("止损", w, price, f'跌破 {w["stop"]:.2f}，结构走坏离场'))
                st["exit"] = True
                continue
            if price >= w["target"]:
                hits.append(("止盈", w, price, f'到达目标 {w["target"]:.2f}，可减仓'))
                st["exit"] = True
                continue
        if not st.get("pull") and bl * 0.995 <= price <= bl * 1.006:
            hits.append(("回抽到位", w, price,
                         f'回到买点区 {bl:.2f}，不破可进（止损 {w["stop"]:.2f}）'))
            st["pull"] = True
        if not st.get("brk") and price >= bh:
            hits.append(("突破确认", w, price,
                         f'放量站上 {bh:.2f}，可按计划跟（止损 {w["stop"]:.2f}）'))
            st["brk"] = True
    return hits


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()

    watch = load_watch()
    if not watch:
        print("盯盘池为空，无可监控标的。")
        return

    print(f"盯盘池 {len(watch)} 只：")
    for w in watch:
        bl = w.get("buy_low") or w["trigger"]
        bh = w.get("buy_high") or bl * 1.03
        print(f'  {w["code"]} {w["name"]} [{w["type"]}] 现价 {w["price"]:.2f} | '
              f'回抽买 {bl:.2f} | 突破买 {bh:.2f} | 止损 {w["stop"]:.2f} | 目标 {w["target"]:.2f}')
    print("")

    state = {}
    while True:
        if not in_session():
            if args.once:
                print("当前非交易时段，仅做一次行情刷新。")
                break
            time.sleep(30)
            continue
        try:
            for kind, w, price, msg in tick(watch, state):
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                line = f"[{ts}] 【{kind}】{w['name']}({w['code']}) 现价 {price:.2f} — {msg}"
                print(line)
                obs = "【观察·非买点】" if w.get("watch_only") else ""
                notify.send(f"【结构选股台 · {kind}】{notify.stamp()}\n{w['name']}({w['code']}){obs}\n现价 {price:.2f}｜{msg}"
                            f"\n止损 {w['stop']:.2f}｜目标 {w['target']:.2f}")
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] {exc}")
        if args.once:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n已停止。")
