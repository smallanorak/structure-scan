# -*- coding: utf-8 -*-
"""中/长线"到底差多少"诊断（一次性脚本，不改任何生产数据）。

目的：回答"按系统规则中长线真的没有可操作的吗"，把每只票卡在哪一步、差多少
用数字摆出来，而不是只说"0 只"。
"""
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import data          # noqa: E402
import levels        # noqa: E402
import pool as pool_mod  # noqa: E402
import run as run_mod    # noqa: E402
import signals       # noqa: E402


def main(level_key="week"):
    cfg = run_mod.load_cfg()
    lv = levels.get(level_key)
    cache = os.path.join(BASE, cfg.get("cache_dir") or ".cache")
    doc = pool_mod.load_file(os.path.join(BASE, cfg.get("pool_file") or "universe.json"))
    items = [it for it in doc.get("items", []) if (it.get("status") or "active") == "active"]

    def sym_of(code):
        # 池文件里没有 sym（行情快照才带），这里按主板规则自己拼：6/9 开头沪市，0/3 开头深市
        return ("sh" + code) if code[0] in "69" else ("sz" + code)

    def fetch(it):
        try:
            bars = data.fetch_kline(sym_of(it["code"]), n=lv["k_n"], cache_dir=cache,
                                    ttl=86400, period=lv["period"])
            return it, bars, None
        except Exception as exc:            # noqa: BLE001
            return it, [], str(exc)[:60]

    out = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(fetch, it) for it in items]
        for f in as_completed(futs):
            out.append(f.result())

    res = []
    for it, bars, err in out:
        row = {"code": it.get("code"), "name": it.get("name"), "err": err}
        if err or len(bars) < 50:
            row["type"] = "取数失败" if err else "K线不足"
            res.append(row)
            continue
        bars = run_mod.last_closed_bars(bars, lv["period"])
        if len(bars) < 50:
            row["type"] = "K线不足"
            res.append(row)
            continue
        q = {"code": it.get("code"), "name": it.get("name"),
             "price": bars[-1]["c"], "sym": sym_of(it["code"])}
        try:
            info, _ = signals.classify(bars, q, lv["params"])
        except Exception as exc:            # noqa: BLE001
            row["type"] = "计算异常"
            row["err"] = str(exc)[:80]
            res.append(row)
            continue
        price = q["price"]
        row.update({"type": info.get("type"), "price": round(price, 2),
                    "zg": info.get("zg"), "zd": info.get("zd"),
                    "pending": info.get("pending"), "age": info.get("age"),
                    "bar_pct": info.get("bar_pct"),
                    "buy_low": info.get("buy_low"), "buy_high": info.get("buy_high"),
                    "reason": (info.get("reason") or "")[:90]})
        # 关键距离：离中枢上沿（要突破的那道线）还有多少
        if info.get("zg"):
            row["to_zg_pct"] = round((info["zg"] / price - 1) * 100, 2)
        if info.get("zd"):
            row["to_zd_pct"] = round((info["zd"] / price - 1) * 100, 2)
        res.append(row)

    res.sort(key=lambda r: (r.get("type") or "", abs(r.get("to_zg_pct") or 999)))
    return {"level": level_key, "label": lv.get("label"), "n": len(res), "rows": res}


if __name__ == "__main__":
    key = sys.argv[1] if len(sys.argv) > 1 else "week"
    payload = main(key)
    path = os.path.join(BASE, "out", f"diag_{key}.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
    print(f"[diag] {payload['label']} n={payload['n']} → {path}")


