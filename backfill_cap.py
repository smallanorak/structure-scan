# -*- coding: utf-8 -*-
"""补总市值到 universe.json（一次性 + 可重跑）。

为什么要它：归因要按市值分档选基准（上证 / 中证500 / 中证1000），
没有市值就只能一律拿上证比 —— 小盘票的超额会被系统性低估。
日常由 08:50 评分自动写入 total_cap；本脚本用于"先补一次"，不动任何分数。

用法：python backfill_cap.py [--dry]
"""
import argparse
import json
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="只打印，不写文件")
    a = ap.parse_args()

    import autoscore
    import data

    fp = os.path.join(BASE, "universe.json")
    with open(fp, "r", encoding="utf-8") as fh:
        doc = json.load(fh)
    items = doc.get("items") or []
    if not items:
        print("[cap] universe.json 里没有 items")
        return 1

    codes = [str(it.get("code")) for it in items]
    quotes = data.fetch_quotes([autoscore._sym(c) for c in codes]) or {}
    filled, missing = 0, []
    for it in items:
        q = quotes.get(autoscore._sym(str(it.get("code")))) or quotes.get(str(it.get("code"))) or {}
        cap = autoscore._num(q.get("total_cap"))
        if cap is None:
            missing.append(str(it.get("code")))
            continue
        it["total_cap"] = cap
        filled += 1

    print(f"[cap] 取到市值 {filled}/{len(items)} 只；缺失 {len(missing)} 只"
          + (f"（{','.join(missing[:8])}{'...' if len(missing) > 8 else ''}）" if missing else ""))
    if a.dry:
        for it in items[:5]:
            print(f"  {it['code']} {it.get('name')} cap={it.get('total_cap')}")
        return 0
    if not filled:
        print("[cap] 一条都没取到，不写盘（避免写成空值）")
        return 1
    tmp = fp + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, fp)
    print(f"[cap] 已写入 {fp}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
