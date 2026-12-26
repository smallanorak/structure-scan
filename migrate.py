# -*- coding: utf-8 -*-
"""一次性迁移：JSON 资产 → `out/scan.db`。**幂等**，可反复跑。

    python migrate.py             # 预演（默认 dry-run，只报数量，不写库）
    python migrate.py --apply     # 真跑（先自动打包 out/ 备份）
    python migrate.py --verify    # 比对 DB 最新状态 vs universe.json，报差异

数据来源与去向：
  universe.json        → instrument / pool（每只一条最新；有 history 的多条不重复造）
                       → thesis（thesis 四件套齐的才写，缺字段的只提醒）
  state.json           → position（持仓副本）、pool 状态对齐（held → holding）
  out/push_state.json  → kv（push_state 原样存档，供指纹迁移时对照）
"""
import argparse
import json
import os
import sys
import time
import zipfile

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import db  # noqa: E402

POOL = os.path.join(BASE, "universe.json")
STATE = os.path.join(BASE, "state.json")
PUSH_STATE = os.path.join(BASE, "out", "push_state.json")
OUT = os.path.join(BASE, "out")


def _read(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:                                  # noqa: BLE001
        return default


def backup_out():
    """把 out/ 里除历史备份外的内容打成一个 zip；失败不阻断迁移。"""
    os.makedirs(OUT, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M")
    zpath = os.path.join(OUT, f"backup-{stamp}.zip")
    n = 0
    try:
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
            for name in os.listdir(OUT):
                if name.startswith("backup-") or name.endswith(".lock"):
                    continue
                fp = os.path.join(OUT, name)
                if os.path.isfile(fp):
                    zf.write(fp, name)
                    n += 1
                elif os.path.isdir(fp):
                    for root, _dirs, files in os.walk(fp):
                        for f in files:
                            ap = os.path.join(root, f)
                            zf.write(ap, os.path.relpath(ap, OUT))
                            n += 1
    except Exception as exc:                           # noqa: BLE001
        return {"error": str(exc)[:120]}
    return {"zip": zpath, "files": n, "mb": round(os.path.getsize(zpath) / 1048576, 2)}


def survey():
    """只读盘点：JSON 里有多少东西要迁、哪些不干净。"""
    doc = _read(POOL, {}) or {}
    items = doc.get("items") or []
    state = _read(STATE, {}) or {}
    held = {c: v for c, v in state.items() if str((v or {}).get("tag")) == "held"}
    thesis_ok, thesis_partial = [], []
    for it in items:
        th = it.get("thesis") or {}
        miss = [k for k in ("claim", "why_wrong", "kill_when", "kill_by")
                if not str(th.get(k) or "").strip()]
        if not th:
            continue
        (thesis_ok if not miss else thesis_partial).append(it.get("code"))
    return {
        "pool_file": POOL,
        "asof": doc.get("asof") or "",
        "items": len(items),
        "core": sum(1 for it in items if it.get("tier") == "core"),
        "candidate": sum(1 for it in items if it.get("tier") == "candidate"),
        "scored": sum(1 for it in items if it.get("base") is not None),
        "thesis_complete": len(thesis_ok),
        "thesis_partial": len(thesis_partial),
        "thesis_partial_codes": thesis_partial[:10],
        "held": len(held),
        "held_codes": sorted(held),
        "held_outside_pool": sorted(set(held) - {str(it.get("code")) for it in items}),
        "push_state": bool(os.path.exists(PUSH_STATE)),
    }


def apply():
    out = {"started": time.strftime("%Y-%m-%d %H:%M:%S")}
    out["backup"] = backup_out()
    doc = _read(POOL, {}) or {}
    state = _read(STATE, {}) or {}
    with db.connect() as conn:
        out["pool"] = db.pool_sync_doc(doc, reason="migrate", conn=conn)
        out["positions"] = db.sync_positions(state, conn=conn)
        n_thesis = 0
        for it in doc.get("items") or []:
            if it.get("thesis") and db.put_thesis(it["code"], it["thesis"], conn=conn):
                n_thesis += 1
        out["thesis"] = n_thesis
        if os.path.exists(PUSH_STATE):
            raw = _read(PUSH_STATE, {})
            db.kv_set("push_state_json", json.dumps(raw, ensure_ascii=False, sort_keys=True),
                      conn=conn)
            out["push_state"] = len(raw) if isinstance(raw, dict) else 1
        db.kv_set("migrated_at", time.strftime("%Y-%m-%d %H:%M"), conn=conn)
    out["stats"] = db.stats()
    out["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    return out


def verify():
    """DB 最新一行 vs universe.json：逐只比对，报差异。"""
    doc = _read(POOL, {}) or {}
    latest = db.pool_latest()
    diffs = []
    for it in doc.get("items") or []:
        code = str(it.get("code") or "")
        row = latest.get(code)
        if not row:
            diffs.append({"code": code, "why": "DB 缺该票"})
            continue
        for k in ("tier", "status", "confidence"):
            if str(row.get(k) or "") != str(it.get(k) or ""):
                diffs.append({"code": code, "why": f"{k}: DB={row.get(k)} JSON={it.get(k)}"})
        b1, b2 = row.get("base"), it.get("base")
        if (b1 is None) != (b2 is None) or (b1 is not None and abs(float(b1) - float(b2)) > 0.01):
            diffs.append({"code": code, "why": f"base: DB={b1} JSON={b2}"})
    extra = sorted(set(latest) - {str(it.get("code")) for it in doc.get("items") or []})
    return {"json_items": len(doc.get("items") or []), "db_codes": len(latest),
            "diff_count": len(diffs), "diffs": diffs[:30],
            "db_only_codes": extra[:20]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真写库（默认只预演）")
    ap.add_argument("--verify", action="store_true", help="比对 DB 与 JSON")
    args = ap.parse_args()

    if args.verify:
        print(json.dumps(verify(), ensure_ascii=False, indent=2))
        return
    print(json.dumps(survey(), ensure_ascii=False, indent=2))
    if not args.apply:
        print("\n以上为预演，未写库。真跑加 --apply（会先打包 out/ 备份）。")
        return
    res = apply()
    print("\n" + json.dumps(res, ensure_ascii=False, indent=2))
    v = verify()
    print(f"\n核对：JSON {v['json_items']} 只 / DB {v['db_codes']} 只 / 差异 {v['diff_count']} 条")
    if v["diff_count"]:
        print(json.dumps(v["diffs"][:10], ensure_ascii=False, indent=2))
        sys.exit(1)


if __name__ == "__main__":
    main()
