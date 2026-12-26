# -*- coding: utf-8 -*-
"""SQLite 存储层（v2 数据层）。单文件 `out/scan.db`，标准库 sqlite3，零部署。

三条铁律：
1. **只追加**：pool / thesis / attribution 的每次变更都新增一行，绝不 UPDATE 历史。
   pool 用 `(code, asof, seq)` 唯一键，同一天改两次就是 seq=1/2。
2. **幂等**：所有写都走 `INSERT OR IGNORE` + UNIQUE，migrate 可以反复跑。
3. **不阻断主流程**：任何 DB 异常都只记 `out/db_error.log`，绝不让扫描/打分失败。
   JSON 仍是人肉可读的备份，DB 是查询层。

存储模式由 `config.json` 的 `storage` 决定：
  "json"  → 只写 JSON（回滚用）
  "dual"  → 双写，默认
  "db"    → 只写 DB（暂不提供，留位）
"""
import contextlib
import datetime
import json
import os
import sqlite3
import time

BASE = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(BASE, "config.json")
OUT = os.path.join(BASE, "out")

SCHEMA_VERSION = 1

_DDL = [
    # 标的静态信息
    """CREATE TABLE IF NOT EXISTS instrument (
      code      TEXT PRIMARY KEY,
      name      TEXT NOT NULL,
      board     TEXT NOT NULL DEFAULT 'main',
      industry  TEXT,
      tradable  INTEGER NOT NULL DEFAULT 1,
      updated   TEXT NOT NULL
    )""",
    # 池子状态流转：只追加，seq 区分同一天的第几次
    """CREATE TABLE IF NOT EXISTS pool (
      id         INTEGER PRIMARY KEY AUTOINCREMENT,
      code       TEXT NOT NULL,
      asof       TEXT NOT NULL,
      seq        INTEGER NOT NULL DEFAULT 1,
      tier       TEXT NOT NULL,
      status     TEXT NOT NULL,
      dims_json  TEXT NOT NULL DEFAULT '{}',
      base       REAL,
      mult_crowd REAL NOT NULL DEFAULT 1.0,
      mult_style REAL NOT NULL DEFAULT 1.0,
      total      REAL,
      confidence TEXT NOT NULL DEFAULT 'C',
      veto_json  TEXT NOT NULL DEFAULT '[]',
      note       TEXT,
      reason     TEXT,
      thesis_json TEXT,
      created    TEXT NOT NULL,
      UNIQUE(code, asof, seq)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_pool_asof ON pool(asof DESC)",
    "CREATE INDEX IF NOT EXISTS idx_pool_code ON pool(code, asof DESC)",
    # 预期差与证伪条件（多版本）
    """CREATE TABLE IF NOT EXISTS thesis (
      id         INTEGER PRIMARY KEY AUTOINCREMENT,
      code       TEXT NOT NULL,
      version    INTEGER NOT NULL,
      created    TEXT NOT NULL,
      claim      TEXT NOT NULL,
      why_wrong  TEXT NOT NULL,
      kill_when  TEXT NOT NULL,
      kill_by    TEXT NOT NULL,
      status     TEXT NOT NULL DEFAULT 'open',
      closed     TEXT,
      UNIQUE(code, version)
    )""",
    # 结构信号：同一根 K 线只留首条（bar_date 是 K 线日期，不是扫描时间）
    """CREATE TABLE IF NOT EXISTS signal (
      id         INTEGER PRIMARY KEY AUTOINCREMENT,
      code       TEXT NOT NULL,
      level      TEXT NOT NULL,
      bar_date   TEXT NOT NULL,
      first_seen TEXT NOT NULL,
      type       TEXT,
      pending    INTEGER DEFAULT 0,
      score      INTEGER,
      buy_low    REAL, buy_high REAL, stop REAL, target REAL,
      in_pool    INTEGER DEFAULT 0,
      pool_tier  TEXT,
      watch_only INTEGER DEFAULT 0,
      acted      INTEGER DEFAULT 0,
      acted_px   REAL,
      UNIQUE(code, level, bar_date, type)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_signal_date ON signal(bar_date DESC)",
    "CREATE INDEX IF NOT EXISTS idx_signal_code ON signal(code, bar_date DESC)",
    # 复盘归因（T+5 / T+20）
    """CREATE TABLE IF NOT EXISTS attribution (
      id         INTEGER PRIMARY KEY AUTOINCREMENT,
      asof       TEXT NOT NULL,
      code       TEXT NOT NULL,
      level      TEXT,
      window     TEXT,
      due_date   TEXT,
      fwd_ret    REAL,
      bench_ret  REAL,
      excess     REAL,
      layer      TEXT,
      layer2     TEXT,
      note       TEXT,
      UNIQUE(asof, code, level, window)
    )""",
    # 持仓副本（由 state.json 反写；持仓模块仍读 state.json，这张表只供查询/归因）
    """CREATE TABLE IF NOT EXISTS position (
      code     TEXT PRIMARY KEY,
      name     TEXT,
      cost     REAL,
      opened   TEXT,
      tag      TEXT,
      updated  TEXT NOT NULL
    )""",
    # 键值
    """CREATE TABLE IF NOT EXISTS kv (
      k TEXT PRIMARY KEY, v TEXT NOT NULL, updated TEXT NOT NULL
    )""",
]

BOARD_ETF_PREFIX = ("15", "16", "51", "56", "58")


# ── 基础 ────────────────────────────────────────────────────────────────

def _cfg():
    try:
        with open(CFG_PATH, "r", encoding="utf-8") as fp:
            return json.load(fp) or {}
    except Exception:                                  # noqa: BLE001
        return {}


def storage_mode(cfg=None):
    cfg = cfg if isinstance(cfg, dict) else _cfg()
    return str(cfg.get("storage") or "dual").strip().lower()


def path(cfg=None):
    env = os.environ.get("SCAN_DB")
    if env:
        return env
    cfg = cfg if isinstance(cfg, dict) else _cfg()
    p = (cfg.get("db_file") or os.path.join("out", "scan.db")).strip()
    return p if os.path.isabs(p) else os.path.join(BASE, p)


def _now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M")


def _log_error(msg):
    """DB 故障只进日志，不改主流程结果。"""
    try:
        os.makedirs(OUT, exist_ok=True)
        with open(os.path.join(OUT, "db_error.log"), "a", encoding="utf-8") as fp:
            fp.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:                                  # noqa: BLE001
        pass


@contextlib.contextmanager
def connect(db_path=None, init=True):
    p = db_path or path()
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    conn = sqlite3.connect(p, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        if init:
            for ddl in _DDL:
                conn.execute(ddl)
            conn.execute(
                "INSERT OR IGNORE INTO kv(k,v,updated) VALUES('schema_version',?,?)",
                (str(SCHEMA_VERSION), _now()))
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def available(db_path=None):
    """探测 DB 是否可用（存在 + 能读 kv）。调用方据此决定读 DB 还是回落 JSON。"""
    p = db_path or path()
    if not os.path.exists(p):
        return False
    try:
        with connect(p, init=False) as conn:
            conn.execute("SELECT 1 FROM kv LIMIT 1").fetchone()
        return True
    except Exception:                                  # noqa: BLE001
        return False


def init(db_path=None):
    with connect(db_path) as conn:
        n = conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
    return n


# ── 板别 ────────────────────────────────────────────────────────────────

def board_of(code):
    code = str(code or "").strip()
    if code.startswith(BOARD_ETF_PREFIX) and len(code) == 6:
        return "etf"
    if code.startswith(("300", "301")):
        return "chinext"
    if code.startswith(("688", "689")):
        return "star"
    if code[:1] in ("4", "8"):
        return "bj"
    return "main"


# ── instrument ──────────────────────────────────────────────────────────

def instrument_upsert(items, conn=None):
    """items = [{code,name,industry,board?,tradable?}]"""
    own = conn is None
    n = 0
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        now = _now()
        for it in items or []:
            code = str(it.get("code") or "").strip()
            if not code:
                continue
            c.execute(
                "INSERT INTO instrument(code,name,board,industry,tradable,updated) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET "
                "name=excluded.name, industry=COALESCE(excluded.industry,instrument.industry), "
                "board=excluded.board, tradable=excluded.tradable, updated=excluded.updated",
                (code, str(it.get("name") or code), it.get("board") or board_of(code),
                 it.get("industry") or None,
                 0 if it.get("tradable") is False else 1, now))
            n += 1
    return n


# ── pool（只追加）───────────────────────────────────────────────────────

def _next_seq(conn, code, asof):
    row = conn.execute("SELECT COALESCE(MAX(seq),0) FROM pool WHERE code=? AND asof=?",
                       (code, asof)).fetchone()
    return int(row[0]) + 1


def _fingerprint(tier, status, base, total, confidence, dims_json, veto_json, note, thesis_json):
    return (tier, status, round(float(base), 2) if base is not None else None,
            round(float(total), 2) if total is not None else None,
            confidence, dims_json, veto_json, note or "", thesis_json or "")


def pool_append(item, asof=None, reason="", conn=None):
    """追加一条池子状态。返回 (row, appended)；同内容不重复写。"""
    code = str(item.get("code") or "").strip()
    if not code:
        raise ValueError("pool_append 需要 code")
    asof = asof or time.strftime("%Y-%m-%d")
    # tier 空 = 未入档（不硬塞 candidate）。以前这里默认 candidate，
    # 导致 JSON 里"未入档"和 DB 里"candidate"永远对不上，盘中巡检会天天报口径不一致。
    tier = str(item.get("tier") or "")
    status = str(item.get("status") or "active")
    dims_json = json.dumps(item.get("dims") or {}, ensure_ascii=False, sort_keys=True)
    veto_json = json.dumps(item.get("vetoes") or {}, ensure_ascii=False, sort_keys=True)
    thesis = item.get("thesis") or None
    thesis_json = json.dumps(thesis, ensure_ascii=False, sort_keys=True) if thesis else ""
    total = item.get("total")
    if total is None and item.get("base") is not None:
        mult = float(item.get("mult_crowd") or item.get("crowd_mult") or 1.0) * \
            float(item.get("mult_style") or item.get("style_mult") or 1.0)
        total = round(float(item["base"]) * mult, 2)
    fp = _fingerprint(tier, status, item.get("base"), total,
                      str(item.get("confidence") or "C"), dims_json, veto_json,
                      item.get("note"), thesis_json)

    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        if item.get("name"):
            instrument_upsert([item], conn=c)
        last = c.execute(
            "SELECT * FROM pool WHERE code=? ORDER BY asof DESC, seq DESC LIMIT 1",
            (code,)).fetchone()
        if last is not None:
            last_fp = _fingerprint(last["tier"], last["status"], last["base"], last["total"],
                                   last["confidence"], last["dims_json"], last["veto_json"],
                                   last["note"], last["thesis_json"])
            if last_fp == fp:
                # 内容没变就不落新行（哪怕换了日期）：pool 表记"状态变更"，不记"每日心跳"。
                # 想审计"某天有没有复核"看 kv/scan 产物，不靠这张表膨胀。
                return dict(last), False
        seq = _next_seq(c, code, asof)
        c.execute(
            "INSERT INTO pool(code,asof,seq,tier,status,dims_json,base,mult_crowd,mult_style,"
            "total,confidence,veto_json,note,reason,thesis_json,created) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (code, asof, seq, tier, status, dims_json, item.get("base"),
             float(item.get("mult_crowd") or 1.0), float(item.get("mult_style") or 1.0),
             total, str(item.get("confidence") or "C"), veto_json, item.get("note"),
             reason, thesis_json, _now()))
        row = c.execute("SELECT * FROM pool WHERE code=? AND asof=? AND seq=?",
                        (code, asof, seq)).fetchone()
        return dict(row), True


def pool_sync_doc(doc, reason="sync", conn=None):
    """把整个 universe.json 同步进 DB（只写有变化的）。返回 {appended, skipped}。"""
    items = (doc or {}).get("items") or []
    if not items:
        return {"appended": 0, "skipped": 0}
    asof = (doc or {}).get("asof") or time.strftime("%Y-%m-%d")
    appended = skipped = 0
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        instrument_upsert(items, conn=c)
        for it in items:
            _row, added = pool_append(it, asof=asof, reason=reason, conn=c)
            appended += 1 if added else 0
            skipped += 0 if added else 1
    return {"appended": appended, "skipped": skipped}


def _row_to_item(row):
    """DB 行 → universe.json 的 item 形状（读路径复用现有的 view/打分逻辑）。"""
    it = {
        "code": row["code"], "tier": row["tier"], "status": row["status"],
        "base": row["base"], "confidence": row["confidence"],
        "dims": json.loads(row["dims_json"] or "{}") or None,
        "vetoes": json.loads(row["veto_json"] or "{}") or {},
        "note": row["note"] or "", "asof": row["asof"], "seq": row["seq"],
        "total": row["total"],
    }
    if row["thesis_json"]:
        it["thesis"] = json.loads(row["thesis_json"])
    return it


def pool_latest(only_active=False, conn=None):
    """每只票的最新一条（{code: item}）。"""
    sql = ("SELECT p.* FROM pool p JOIN (SELECT code, MAX(asof||printf('%09d',seq)) k "
           "FROM pool GROUP BY code) m ON p.code=m.code AND (p.asof||printf('%09d',p.seq))=m.k")
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        rows = c.execute(sql).fetchall()
        out = {r["code"]: _row_to_item(r) for r in rows}
        if only_active:
            out = {k: v for k, v in out.items() if v.get("status") in ("active", "holding")}
        names = {r["code"]: (r["name"], r["industry"])
                 for r in c.execute("SELECT code,name,industry FROM instrument").fetchall()}
    for code, it in out.items():
        name, industry = names.get(code, (code, None))
        it.setdefault("name", name)
        it["industry"] = industry or ""
    return out


def pool_history(code, limit=20, conn=None):
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        rows = c.execute(
            "SELECT * FROM pool WHERE code=? ORDER BY asof DESC, seq DESC LIMIT ?",
            (str(code), int(limit))).fetchall()
    return [_row_to_item(r) | {"reason": r["reason"], "created": r["created"]} for r in rows]


# ── thesis ──────────────────────────────────────────────────────────────

def put_thesis(code, thesis, status="open", conn=None):
    """新增一版 thesis；四件套不全就不写（宁缺勿脏）。"""
    t = thesis or {}
    keys = ("claim", "why_wrong", "kill_when", "kill_by")
    if any(not str(t.get(k) or "").strip() for k in keys):
        return None
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        row = c.execute("SELECT COALESCE(MAX(version),0) FROM thesis WHERE code=?",
                        (str(code),)).fetchone()
        ver = int(row[0]) + 1
        c.execute(
            "INSERT INTO thesis(code,version,created,claim,why_wrong,kill_when,kill_by,status) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (str(code), ver, _now(), t["claim"].strip(), t["why_wrong"].strip(),
             t["kill_when"].strip(), t["kill_by"].strip(), status))
    return ver


def thesis_open(conn=None):
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        rows = c.execute("SELECT * FROM thesis WHERE status='open' ORDER BY code").fetchall()
    return [dict(r) for r in rows]


# ── signal（按 bar_date 去重）───────────────────────────────────────────

def record_signals(payload, level=None, in_pool=None, conn=None):
    """把一次扫描的 rows 落库。首次见到某 (code,level,bar_date,type) 才写。

    返回 {inserted, duplicate, skipped_no_bar}。没有 bar_date 的行直接跳过并计数，
    绝不拿扫描时间去凑 —— 那会让同一根 K 线每天生成一条"新信号"。
    """
    lvl = level or (payload or {}).get("level_key") or ""
    seen_at = (payload or {}).get("generated_at") or _now()
    pool_codes = set(in_pool or [])
    ins = dup = nobar = 0
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        for r in (payload or {}).get("rows") or []:
            bar = str(r.get("bar_date") or "").strip()
            if not bar:
                nobar += 1
                continue
            code = str(r.get("code") or "").strip()
            if not code:
                nobar += 1
                continue
            cur = c.execute(
                "INSERT OR IGNORE INTO signal(code,level,bar_date,first_seen,type,pending,score,"
                "buy_low,buy_high,stop,target,in_pool,pool_tier,watch_only) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (code, lvl, bar, seen_at, r.get("type"), 1 if r.get("pending") else 0,
                 r.get("score"), r.get("buy_low"), r.get("buy_high"), r.get("stop"),
                 r.get("target"), 1 if code in pool_codes else 0, r.get("pool_tier") or "",
                 1 if r.get("watch_only") else 0))
            if cur.rowcount:
                ins += 1
            else:
                dup += 1
    return {"inserted": ins, "duplicate": dup, "skipped_no_bar": nobar}


def signal_aging(window=5, today=None, conn=None):
    """到期该回填的信号：bar_date 距今天 ≥ window 个交易日，且还没有对应 attribution。"""
    today = today or datetime.date.today()
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        rows = c.execute("SELECT * FROM signal ORDER BY bar_date").fetchall()
        have = {(r["asof"], r["code"], r["level"], r["window"])
                for r in c.execute("SELECT asof,code,level,window FROM attribution").fetchall()}
    out = []
    for r in rows:
        try:
            d = datetime.datetime.strptime(r["bar_date"][:10], "%Y-%m-%d").date()
        except ValueError:
            try:
                d = datetime.datetime.strptime(r["bar_date"][:8], "%Y%m%d").date()
            except ValueError:
                continue
        if business_days_between(d, today) < int(window):
            continue
        key = (r["bar_date"], r["code"], r["level"], f"T{window}")
        if key in have:
            continue
        out.append(dict(r))
    return out


def business_days_between(d1, d2):
    """粗略交易日间隔（只去周末，不含节假日；归因用，误差 1 天可接受）。"""
    if d2 <= d1:
        return 0
    n, cur = 0, d1
    while cur < d2:
        cur += datetime.timedelta(days=1)
        if cur.weekday() < 5:
            n += 1
    return n


def attribution_upsert(asof, code, level, window, due_date=None, fwd_ret=None,
                       bench_ret=None, excess=None, layer=None, layer2=None,
                       note=None, conn=None):
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        c.execute(
            "INSERT INTO attribution(asof,code,level,window,due_date,fwd_ret,bench_ret,excess,"
            "layer,layer2,note) VALUES(?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(asof,code,level,window) DO UPDATE SET "
            "fwd_ret=excluded.fwd_ret, bench_ret=excluded.bench_ret, excess=excluded.excess, "
            "layer=COALESCE(excluded.layer,attribution.layer), "
            "layer2=COALESCE(excluded.layer2,attribution.layer2), note=excluded.note",
            (asof, code, level, window, due_date, fwd_ret, bench_ret, excess,
             layer, layer2, note))
    return True


def attribution_list(limit=200, window=None, conn=None):
    sql = "SELECT * FROM attribution" + (" WHERE window=?" if window else "") + \
          " ORDER BY asof DESC, code LIMIT ?"
    args = (window, int(limit)) if window else (int(limit),)
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        rows = c.execute(sql, args).fetchall()
    return [dict(r) for r in rows]


LAYERS = ("policy", "industry", "company", "timing", "crowding", "none")
LAYER_LABEL = {"policy": "政策", "industry": "行业景气", "company": "公司经营",
               "timing": "入场时点", "crowding": "拥挤/情绪", "none": "无明确主因"}


def attribution_pending(limit=50, window=None, conn=None):
    """待盲评：收益已算出、但 layer 还没人定的行（**不含 fwd_ret**，防锚定）。"""
    sql = ("SELECT asof,code,level,window,due_date FROM attribution "
           "WHERE layer IS NULL AND fwd_ret IS NOT NULL")
    args = []
    if window:
        sql += " AND window=?"
        args.append(window)
    sql += " ORDER BY asof LIMIT ?"
    args.append(int(limit))
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        rows = c.execute(sql, args).fetchall()
        names = {r["code"]: r["name"] for r in
                 c.execute("SELECT code,name FROM instrument").fetchall()}
    return [dict(r, name=names.get(r["code"], r["code"])) for r in rows]


def attribution_set_layer(asof, code, level, window, layer, layer2=None, note=None, conn=None):
    """人工盲评写入主因；layer 必须是词表内的值，否则报错（别让错字静默写进去）。"""
    if layer not in LAYERS:
        raise ValueError(f"layer={layer} 不在词表 {'/'.join(LAYERS)} 内")
    if layer2 and layer2 not in LAYERS:
        raise ValueError(f"layer2={layer2} 不在词表内")
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        cur = c.execute(
            "UPDATE attribution SET layer=?, layer2=?, note=COALESCE(?,note) "
            "WHERE asof=? AND code=? AND level=? AND window=?",
            (layer, layer2, note, asof, code, level, window))
        if not cur.rowcount:
            raise ValueError("找不到这条归因记录（可能还没到期或没回填）")
        row = c.execute("SELECT * FROM attribution WHERE asof=? AND code=? AND level=? AND window=?",
                        (asof, code, level, window)).fetchone()
    return dict(row)


def attribution_by_layer(window=None, conn=None):
    """按主因统计：样本数、平均超额、胜率。这是"哪一层错了"的唯一证据。"""
    sql = ("SELECT layer, COUNT(*) n, AVG(excess) avg_excess, "
           "SUM(CASE WHEN excess>0 THEN 1 ELSE 0 END) beat "
           "FROM attribution WHERE layer IS NOT NULL AND excess IS NOT NULL")
    args = []
    if window:
        sql += " AND window=?"
        args.append(window)
    sql += " GROUP BY layer ORDER BY n DESC"
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        rows = c.execute(sql, args).fetchall()
    return [dict(r, label=LAYER_LABEL.get(r["layer"], r["layer"]),
                 beat_rate=round((r["beat"] or 0) / r["n"] * 100, 1) if r["n"] else 0)
            for r in rows]


# ── position（state.json 副本）──────────────────────────────────────────

def sync_positions(state, conn=None):
    """state.json → position 表。只读镜像，删掉已清仓的行。"""
    state = state or {}
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        now = _now()
        keep = []
        for code, v in state.items():
            v = v or {}
            if str(v.get("tag")) != "held":
                continue
            code = str(code)
            keep.append(code)
            c.execute(
                "INSERT INTO position(code,name,cost,opened,tag,updated) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(code) DO UPDATE SET cost=excluded.cost, opened=excluded.opened, "
                "name=excluded.name, tag=excluded.tag, updated=excluded.updated",
                (code, v.get("name"), v.get("cost"), v.get("date") or v.get("opened"),
                 "held", now))
        if keep:
            q = "DELETE FROM position WHERE code NOT IN (%s)" % ",".join("?" * len(keep))
            c.execute(q, keep)
        else:
            c.execute("DELETE FROM position")
    return len(keep)


def positions(conn=None):
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        rows = c.execute("SELECT * FROM position ORDER BY code").fetchall()
    return [dict(r) for r in rows]


# ── kv ──────────────────────────────────────────────────────────────────

def kv_set(k, v, conn=None):
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        c.execute("INSERT INTO kv(k,v,updated) VALUES(?,?,?) ON CONFLICT(k) DO UPDATE SET "
                  "v=excluded.v, updated=excluded.updated", (str(k), str(v), _now()))


def kv_get(k, default=None, conn=None):
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        row = c.execute("SELECT v FROM kv WHERE k=?", (str(k),)).fetchone()
    return row["v"] if row else default


# ── 状态 ────────────────────────────────────────────────────────────────

def stats(db_path=None):
    p = db_path or path()
    if not os.path.exists(p):
        return {"path": p, "exists": False, "mode": storage_mode()}
    with connect(p, init=False) as c:
        tables = {}
        for t in ("instrument", "pool", "thesis", "signal", "attribution", "position", "kv"):
            try:
                tables[t] = c.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            except sqlite3.Error:
                tables[t] = None
        last = c.execute("SELECT MAX(created) FROM pool").fetchone()[0]
        schema = c.execute("SELECT v FROM kv WHERE k='schema_version'").fetchone()
    return {"path": p, "exists": True, "mode": storage_mode(),
            "mb": round(os.path.getsize(p) / 1048576, 2),
            "tables": tables, "pool_last_write": last,
            "schema": schema[0] if schema else None}


def dual_write(doc, reason="save"):
    """JSON 写完后调用。storage=json 时直接返回；DB 异常只记日志。"""
    mode = storage_mode()
    if mode == "json":
        return {"skipped": "storage=json"}
    try:
        res = pool_sync_doc(doc, reason=reason)
        return res
    except Exception as exc:                           # noqa: BLE001
        _log_error(f"dual_write({reason}) 失败：{exc}")
        return {"error": str(exc)[:120]}


if __name__ == "__main__":
    print(json.dumps(stats(), ensure_ascii=False, indent=2))
