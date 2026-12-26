# -*- coding: utf-8 -*-
"""池子（选池层 L2）管理：读写 universe.json、校验、生成初始池、覆盖率验收。

P0 版存储仍是单文件 `universe.json`（DB 化在 P1，见 技术方案设计.md §4 / §5.1）。
铁律（§13.4）：本模块只决定"谁能进结构计算"，**绝不改结构判定参数**。

用法：
  python pool.py --check                 # 校验池文件（有错返回码 1）
  python pool.py --seed 150              # 按成交额生成初始池（未评分候选）
  python pool.py --sync                  # 用 state.json 把已购票标成 holding
  python pool.py --list                  # 列出池内票
  python pool.py --on | --off            # 切换 config.json 的 pool_enabled
  python pool.py --coverage              # 收盘后跑全市场对照，算覆盖率（约 3–6 分钟）
"""
import argparse
import datetime
import json
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
POOL_PATH = os.path.join(BASE, "universe.json")
CFG_PATH = os.path.join(BASE, "config.json")
STATE_PATH = os.path.join(BASE, "state.json")
OUT = os.path.join(BASE, "out")
CACHE = os.path.join(BASE, ".cache")

DIMS = ("policy", "demand", "supply", "moat", "quality",
        "valuation", "return", "society", "catalyst")
STATUSES = ("active", "watch", "out", "holding")
ACTIVE = ("active", "holding")
TIERS = ("core", "candidate")
THESIS_FIELDS = ("claim", "why_wrong", "kill_when", "kill_by")

CORE_MAX = 40
CAND_MAX = 160
BASE_CORE = 75.0
BASE_CAND = 70.0
# 长线双确认（§13.1）：core + 政策/质量 ≥4 + thesis 完整
MONTH_DIMS_MIN = {"policy": 4, "quality": 4}

LAST_DB = {}   # 最近一次 save_file 的双写结果（供页面/CLI 显示，不落盘）


class PoolError(Exception):
    pass


# ── 基础判定 ────────────────────────────────────────────────────────────

def is_main_board(code):
    """只做沪深主板。创业板 300/301、科创板 688/689、北交所 4xx/8xx 一律排除。"""
    code = str(code or "").strip()
    if len(code) != 6 or not code.isdigit():
        return False
    if code.startswith(("300", "301", "688", "689")):
        return False
    if code[0] in ("4", "8"):
        return False
    return code[0] in ("0", "6")


def thesis_missing(thesis):
    """返回 thesis 缺失的字段名列表；空列表表示完整。"""
    if not isinstance(thesis, dict):
        return list(THESIS_FIELDS)
    return [k for k in THESIS_FIELDS if not str(thesis.get(k) or "").strip()]


def _now():
    return datetime.datetime.now()


def empty_doc():
    return {
        "schema": 1,
        "asof": _now().strftime("%Y-%m-%d"),
        "updated_at": _now().strftime("%Y-%m-%d %H:%M"),
        "note": "",
        "items": [],
    }


# ── 读写 ────────────────────────────────────────────────────────────────

def load_file(path=None):
    """读池文件；不存在返回空池（不抛错，运行时要能回落全市场）。"""
    path = path or POOL_PATH
    if not os.path.exists(path):
        return empty_doc()
    try:
        with open(path, "r", encoding="utf-8") as fp:
            doc = json.load(fp)
    except Exception as exc:                       # noqa: BLE001
        raise PoolError(f"池文件解析失败：{path} -> {exc}")
    if not isinstance(doc, dict):
        raise PoolError(f"池文件结构错误（应为对象）：{path}")
    doc.setdefault("schema", 1)
    doc.setdefault("asof", "")
    doc.setdefault("updated_at", "")
    doc.setdefault("items", [])
    if not isinstance(doc["items"], list):
        raise PoolError("池文件 items 应为数组")
    return doc


def save_file(doc, path=None, reason="save"):
    """写池文件（原子替换）；随后双写进 DB。

    DB 只是查询层，写失败只记 `out/db_error.log`，绝不让保存/扫描失败（§4.3）。
    `storage: "json"` 可整链路回滚到纯文件。
    """
    path = path or POOL_PATH
    doc = dict(doc)
    doc["updated_at"] = _now().strftime("%Y-%m-%d %H:%M")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(doc, fp, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    try:
        import db as db_mod
        if os.path.abspath(path) == os.path.abspath(POOL_PATH):
            global LAST_DB
            LAST_DB = db_mod.dual_write(doc, reason=reason)
    except Exception:                                  # noqa: BLE001
        pass
    return path


def active_items(doc):
    """status 为 active/holding 的票（= 可进结构计算的池）。"""
    return [it for it in (doc or {}).get("items", [])
            if str(it.get("status") or "active") in ACTIVE]


def codes_by_tier(doc):
    """{code: item}，运行时用。"""
    return {str(it.get("code")).strip(): it for it in active_items(doc)}


def find(doc, code):
    code = str(code or "").strip()
    for it in (doc or {}).get("items", []):
        if str(it.get("code")).strip() == code:
            return it
    return None


def upsert(doc, item, note=""):
    """按 code 插入或合并。历史留在 item["history"]，不覆盖（§4.2 只追加改历史的思想）。"""
    code = str(item.get("code") or "").strip()
    cur = find(doc, code)
    hist = (cur or {}).get("history") or []
    if cur:
        hist.append({"at": _now().strftime("%Y-%m-%d %H:%M"),
                     "event": note or "update",
                     "base": cur.get("base"), "tier": cur.get("tier"),
                     "status": cur.get("status")})
        cur.update(item)
        cur["history"] = hist[-20:]
        return cur
    item.setdefault("status", "active")
    item["history"] = [{"at": _now().strftime("%Y-%m-%d %H:%M"),
                        "event": note or "create", "base": item.get("base"),
                        "tier": item.get("tier"), "status": item.get("status")}]
    doc.setdefault("items", []).append(item)
    return item


def set_status(doc, code, status, reason=""):
    if status not in STATUSES:
        raise PoolError(f"status={status} 非法")
    if status == "holding":
        raise PoolError("holding 由 state.json 反写，不允许手工设置")
    it = find(doc, code)
    if not it:
        raise PoolError(f"池内没有 {code}，先入池再改状态")
    old = it.get("status")
    it["status"] = status
    it.setdefault("history", []).append(
        {"at": _now().strftime("%Y-%m-%d %H:%M"), "event": f"status:{old}->{status}",
         "reason": reason or "", "base": it.get("base"), "tier": it.get("tier")})
    it["history"] = it["history"][-20:]
    return it


# ── 打分队列（A：把"先打哪只"按客观证据排好，分数仍然人打）──────────────

BANDS = [(0.0, 3.0), (3.0, 5.0), (5.0, 10.0), (10.0, 20.0), (20.0, 30.0)]


def queue(doc=None, n=25, min_amount=8e7, max_band_share=0.4):
    """给"未评分候选"排一个打分顺序。**这不是选股结论，只是排序**。

    只用三件客观事实排序，不猜任何维度分：
      1. 流动性（当日成交额）—— 打分再高、买不进也没用；
      2. 价格带分散 —— 队列里必须同时有低价段和中价段，否则打完 25 只全在一个价位带；
      3. 已在池内且未评分的优先（已评/已移出的不再占队列）。

    返回 `{"items": [...], "note": str}`，每项带 `why`（为什么排在前面）。
    """
    import data

    doc = doc or load_file()
    items = [it for it in doc.get("items", [])
             if str(it.get("status") or "active") in ACTIVE
             and it.get("base") is None
             and is_main_board(it.get("code"))]
    if not items:
        return {"items": [], "note": "没有未评分的生效标的：全部打过分或已移出"}

    syms = [("sh" if str(it["code"])[0] == "6" else "sz") + str(it["code"]) for it in items]
    quotes = {}
    try:
        quotes = data.fetch_quotes(syms, batch=60) or {}
    except Exception as exc:                            # noqa: BLE001
        print(f"[queue] 行情取不到，改按代码顺序：{exc}")

    rows = []
    for it in items:
        code = str(it.get("code"))
        q = quotes.get(("sh" if code[0] == "6" else "sz") + code) or {}
        price = q.get("price") or 0
        amount = q.get("amount") or 0
        rows.append({"code": code, "name": it.get("name") or code,
                     "industry": it.get("industry") or "", "price": price,
                     "amount": amount, "tier": it.get("tier") or "candidate"})
    # 流动性太差的排最后，但仍保留（否则队列可能不足 n）
    rows.sort(key=lambda r: (-(r["amount"] >= min_amount), -r["amount"], r["code"]))

    cap = max(1, int(n * max_band_share))
    per_band = {b: 0 for b in BANDS}
    picked, rest = [], []
    for r in rows:
        band = next((b for b in BANDS if b[0] < (r["price"] or 0) <= b[1]), None)
        if band and per_band[band] >= cap:
            rest.append(r)
            continue
        if band:
            per_band[band] += 1
        picked.append(r)
        if len(picked) >= n:
            break
    for r in rest:
        if len(picked) >= n:
            break
        picked.append(r)

    out = []
    for r in picked:
        band = next((b for b in BANDS if b[0] < (r["price"] or 0) <= b[1]), None)
        why = []
        if r["amount"]:
            why.append(f"成交额 {r['amount'] / 1e8:.1f} 亿")
        else:
            why.append("无行情快照")
        if band:
            why.append(f"价格带 {band[0]:.0f}–{band[1]:.0f} 元")
        else:
            why.append("价格带外")
        if not r["industry"]:
            why.append("行业未填（打分时补，决定估值口径）")
        out.append({**r, "why": " · ".join(why)})
    return {"items": out,
            "note": f"共 {len(items)} 只未评分；本队列 {len(out)} 只，按成交额排序并控制价格带占比 "
                    f"≤{int(max_band_share * 100)}%。**这是打分顺序，不是选股结论。**"}


# ── 校验 ────────────────────────────────────────────────────────────────

def validate(doc):
    """返回 (errors, warnings)。errors 非空即池子不可信，run 会照用但页面标红。"""
    errors, warnings = [], []
    items = doc.get("items") or []
    seen = set()
    core_n = cand_n = notier_n = 0
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            errors.append(f"#{i} 不是对象")
            continue
        code = str(it.get("code") or "").strip()
        tag = f"#{i}({code or '空'})"
        if not is_main_board(code):
            errors.append(f"{tag} 不是沪深主板代码（创业板/科创板/北交所无权限，一律不进池）")
        if code in seen:
            errors.append(f"{tag} 代码重复")
        seen.add(code)

        status = str(it.get("status") or "active")
        if status not in STATUSES:
            errors.append(f"{tag} status={status} 非法（只允许 {'/'.join(STATUSES)}）")
        tier = it.get("tier")
        if tier is None:
            tier = ""
        if not isinstance(tier, str):
            errors.append(f"{tag} tier 应为字符串（core/candidate，空=未入档）")
            tier = ""
        elif tier and tier not in TIERS:
            errors.append(f"{tag} tier={tier} 非法（只允许 core/candidate，空=未入档）")
        # 空 tier = 自动评分没过五闸，仍留在池里参与扫描与出信号，只是不进推荐名单。
        # 这条以前写成"生效中的票必须有 tier"，与 autoscore 的落盘口径冲突：
        # 146 只未过闸的票被误报成 292 条错误，页面整天标红（2026-12-23 实报）。

        base = it.get("base")
        active = status in ACTIVE
        if base is not None:
            try:
                base = float(base)
            except (TypeError, ValueError):
                errors.append(f"{tag} base 不是数字")
                base = None
            else:
                if not (0 <= base <= 100):
                    errors.append(f"{tag} base 越界（0–100）")
                # 门槛只对"生效中"的票强制：watch/out 是留痕，不要求够格
                if active and tier == "core" and base < BASE_CORE:
                    errors.append(f"{tag} core 要求 base≥{BASE_CORE:.0f}，当前 {base:.0f}")
                if active and tier == "candidate" and base < BASE_CAND:
                    errors.append(f"{tag} candidate 要求 base≥{BASE_CAND:.0f}，当前 {base:.0f}")
        elif tier == "core" and active:
            errors.append(f"{tag} core 必须有 base（用于 tier 上限与排序）")
        elif tier == "candidate" and active:
            warnings.append(f"{tag} 未评分候选（P0 占位，P1 打分后补齐 base）")

        conf = it.get("confidence")
        if tier == "core" and conf not in ("A", "B"):
            errors.append(f"{tag} core 要求 confidence∈{{A,B}}，当前 {conf}")

        dims = it.get("dims")
        if dims is not None:
            if not isinstance(dims, dict):
                errors.append(f"{tag} dims 应为对象")
            else:
                for k, v in dims.items():
                    if k not in DIMS:
                        errors.append(f"{tag} dims 未知维度 {k}")
                        continue
                    try:
                        v = float(v)
                    except (TypeError, ValueError):
                        errors.append(f"{tag} dims.{k} 不是数字")
                        continue
                    if not (0 <= v <= 5):
                        errors.append(f"{tag} dims.{k}={v} 越界（0–5）")
                low = [k for k, m in MONTH_DIMS_MIN.items()
                       if float(dims.get(k) or 0) < m]
                if tier == "core" and low:
                    warnings.append(f"{tag} core 但 {('/'.join(low))}<4，长线闸会把它挡成观察")

        miss = thesis_missing(it.get("thesis"))
        if tier == "core":
            if miss:
                errors.append(f"{tag} core 的 thesis 不完整，缺 {'/'.join(miss)}")
        elif miss and miss != list(THESIS_FIELDS):
            warnings.append(f"{tag} thesis 只填了部分字段，缺 {'/'.join(miss)}")

        if status in ACTIVE:
            if tier == "core":
                core_n += 1
            elif tier == "candidate":
                cand_n += 1
            else:
                notier_n += 1

    if core_n > CORE_MAX:
        errors.append(f"core 生效 {core_n} 只，超过上限 {CORE_MAX}")
    if cand_n > CAND_MAX:
        errors.append(f"candidate 生效 {cand_n} 只，超过上限 {CAND_MAX}")
    if notier_n:
        warnings.append(f"{notier_n} 只生效中但未入档（五闸未全过）：仍参与扫描与出信号，不进推荐名单")
    if not items:
        warnings.append("池为空 —— 运行时回落全市场（pool_mode=off）")
    return errors, warnings


def month_gate(item):
    """长线双确认闸；返回阻塞原因，空串表示通过（§13.1）。"""
    if not item:
        return "不在池内"
    if item.get("tier") != "core":
        return "非 core（长线只从 core 出）"
    dims = item.get("dims") or {}
    for k, m in MONTH_DIMS_MIN.items():
        if float(dims.get(k) or 0) < m:
            return {"policy": "政策分不足 4", "quality": "质量分不足 4"}[k]
    miss = thesis_missing(item.get("thesis"))
    if miss:
        return "缺证伪条件（" + "/".join(miss) + "）"
    return ""


# ── 生成初始池 ──────────────────────────────────────────────────────────

def seed(n=150, max_price=30.0, min_amount=1.2e8, keep_existing=True):
    """按"主板 + 价格带内 + 成交额靠前"生成初始池。

    生成的是**未评分候选**（base=null / confidence=C）：只作信号来源，
    出信号后人工复核，P1 打分页补齐 base 再升 core。这是 P0 的占位方案，
    不是"选池"，界面上必须照实标注。
    """
    import data
    print(f"[seed] 拉取主板清单与快照，目标 {n} 只 …")
    uni = data.load_universe(CACHE, ttl=86400, include_bj=False,
                             include_star=False, include_chinext=False,
                             exclude_st=True)
    uni = [u for u in uni if is_main_board(u["code"])]
    quotes = data.fetch_quotes([u["sym"] for u in uni])
    print(f"[seed] 主板 {len(uni)} 只，有效行情 {len(quotes)} 条")

    cand = []
    for q in quotes.values():
        price = q.get("price") or 0
        if not (1.0 <= price <= max_price):
            continue
        if (q.get("amount") or 0) < min_amount:
            continue
        cand.append(q)
    cand.sort(key=lambda q: -(q.get("amount") or 0))

    doc = load_file() if keep_existing else empty_doc()
    have = {str(it.get("code") or "").strip() for it in doc.get("items", [])}
    added = 0
    for q in cand:
        if added >= n:
            break
        code = str(q.get("code") or "").strip()
        if code in have:
            continue
        doc["items"].append({
            "code": code,
            "name": q.get("name", ""),
            "industry": "",
            "tier": "candidate",
            "status": "active",
            "base": None,
            "confidence": "C",
            "dims": None,
            "thesis": None,
            "note": "P0 初始池：按成交额生成，未评分",
        })
        have.add(code)
        added += 1
    doc["note"] = "初始池由 pool.py --seed 生成；P1 打分后请补齐 base/dims/thesis"
    doc["asof"] = _now().strftime("%Y-%m-%d")
    save_file(doc)
    print(f"[seed] 新增 {added} 只，池内共 {len(doc['items'])} 只 → {POOL_PATH}")
    return doc


# ── 与 state.json 对齐 ──────────────────────────────────────────────────

def sync_state(doc=None):
    """把 state.json 里已购的票标成 holding；池外的只报告，不偷偷加进池。"""
    doc = doc or load_file()
    held = {}
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fp:
            st = json.load(fp)
        for code, v in (st or {}).items():
            if str((v or {}).get("tag")) == "held":
                held[str(code)] = v
    except FileNotFoundError:
        print("[sync] 没有 state.json，跳过")
        return doc
    except Exception as exc:                       # noqa: BLE001
        print(f"[sync] state.json 读取失败：{exc}")
        return doc

    changed, outside = 0, []
    by_code = {str(it.get("code")): it for it in doc.get("items", [])}
    for code, v in held.items():
        it = by_code.get(code)
        if not it:
            outside.append((code, v.get("name", "")))
            continue
        if it.get("status") != "holding":
            it["status"] = "holding"
            changed += 1
    # 池内 holding 但已经不在 state 里 → 回 active
    for it in doc.get("items", []):
        if it.get("status") == "holding" and str(it.get("code")) not in held:
            it["status"] = "active"
            changed += 1
    if changed:
        save_file(doc)
    print(f"[sync] 池内 holding 对齐 {changed} 条")
    if outside:
        print("[sync] 池外持仓（界面标『池外·只减不加』）："
              + "、".join(f"{c} {n}" for c, n in outside))
    return doc


# ── 覆盖率验收（§13.6）──────────────────────────────────────────────────

def coverage(top=0):
    """全市场周线信号 vs 池内周线信号。收盘后离线跑，盘中禁止。"""
    import run as run_mod

    now = _now()
    if now.time() < datetime.time(15, 30):
        print("[coverage] 现在不是收盘后（<15:30），先照跑，但结果仅供参考")

    cfg = run_mod.load_cfg()
    doc = load_file()
    pool_codes = set(codes_by_tier(doc))
    if not pool_codes:
        print("[coverage] 池为空，无法计算覆盖率")
        return None
    print(f"[coverage] 池内 {len(pool_codes)} 只；先跑全市场周线 …")
    full = run_mod.run({**cfg, "pool_enabled": False}, level="week",
                       use_cache=True, publish=False)
    full_sig = {r["code"] for r in full.get("rows", []) if not r.get("pending")}
    print(f"[coverage] 全市场周线信号 {len(full_sig)} 只；再跑池内周线 …")
    pin = run_mod.run({**cfg, "pool_enabled": True}, level="week",
                      use_cache=True, publish=False)
    pool_sig = {r["code"] for r in pin.get("rows", []) if not r.get("pending")}

    hit = full_sig & pool_sig
    n_full = len(full_sig)
    rate = (len(hit) / n_full) if n_full else None
    if n_full < 20:
        verdict = "全市场信号 <20，判定无效，只记录不结论"
    elif rate >= 0.70:
        verdict = "≥70%：池子选得对，可上线"
    elif rate >= 0.40:
        verdict = "40–70%：池子偏窄或打分偏了，先扩池再逐维看归因"
    else:
        verdict = "<40%：打分与市场脱节，回去改打分，不要加参数"

    out = {
        "date": now.strftime("%Y-%m-%d"),
        "generated_at": now.strftime("%Y-%m-%d %H:%M"),
        "pool_size": len(pool_codes),
        "full_signals": n_full,
        "pool_signals": len(pool_sig),
        "hit": len(hit),
        "coverage": round(rate, 4) if rate is not None else None,
        "missed": sorted(full_sig - pool_sig)[:50],
        "verdict": verdict,
    }
    os.makedirs(OUT, exist_ok=True)
    path = os.path.join(OUT, f"coverage_{now.strftime('%Y%m%d')}.json")
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(out, fp, ensure_ascii=False, indent=2)
    print(f"\n池内 {out['pool_size']} 只 | 全市场信号 {n_full} | 池内信号 {out['pool_signals']} "
          f"| 命中 {out['hit']} | 覆盖率 {out['coverage']}")
    print(f"判定：{verdict}")
    print(f"落盘：{path}")
    return out


# ── CLI ─────────────────────────────────────────────────────────────────

def _print_doc(doc):
    errors, warnings = validate(doc)
    items = doc.get("items", [])
    core = [it for it in items if it.get("tier") == "core" and it.get("status") in ACTIVE]
    cand = [it for it in items if it.get("tier") == "candidate" and it.get("status") in ACTIVE]
    print(f"池文件：{POOL_PATH}")
    print(f"asof {doc.get('asof')} | 更新 {doc.get('updated_at')} | "
          f"共 {len(items)} 条：core {len(core)} / candidate {len(cand)} / "
          f"watch {sum(1 for it in items if it.get('status')=='watch')} / "
          f"out {sum(1 for it in items if it.get('status')=='out')}")
    if warnings:
        print(f"\n提醒 {len(warnings)} 条：")
        for w in warnings[:15]:
            print("  · " + w)
    if errors:
        print(f"\n错误 {len(errors)} 条（必须修，否则页面会标红）：")
        for e in errors[:30]:
            print("  × " + e)
    else:
        print("\n校验通过。")
    return errors


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--sync", action="store_true")
    ap.add_argument("--on", action="store_true")
    ap.add_argument("--off", action="store_true")
    ap.add_argument("--coverage", action="store_true")
    ap.add_argument("--queue", type=int, default=0, help="打印打分队列（按成交额+价格带，不是选股结论）")
    args = ap.parse_args()

    if args.queue:
        res = queue(n=args.queue)
        print(res["note"])
        for i, it in enumerate(res["items"], 1):
            print(f"{i:>2}. {it['code']} {str(it['name'])[:7]:<7} "
                  f"{it['price'] or '—':>6}  {it['why']}")
        return

    if args.seed:
        seed(args.seed)
        doc = load_file()
        _print_doc(doc)
        return
    if args.sync:
        _print_doc(sync_state())
        return
    if args.on or args.off:
        cfg = {}
        if os.path.exists(CFG_PATH):
            with open(CFG_PATH, "r", encoding="utf-8") as fp:
                cfg = json.load(fp)
        cfg["pool_enabled"] = bool(args.on)
        with open(CFG_PATH, "w", encoding="utf-8") as fp:
            json.dump(cfg, fp, ensure_ascii=False, indent=2)
        print(f"pool_enabled = {cfg['pool_enabled']}（重启服务或等下一轮扫描生效）")
        return
    if args.coverage:
        coverage()
        return
    doc = load_file()
    if args.list:
        for it in doc.get("items", []):
            if it.get("status") in ACTIVE:
                print(f"{it.get('code')} {str(it.get('name'))[:6]:<6} "
                      f"{it.get('tier','-'):<9} {it.get('status','-'):<8} "
                      f"base={it.get('base')}")
        return
    errors = _print_doc(doc)
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
