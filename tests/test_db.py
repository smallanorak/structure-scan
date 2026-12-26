# -*- coding: utf-8 -*-
"""存储层（SQLite）单元测试：python -m unittest discover tests

锁住四件容易悄悄错的事：
1. pool 只追加、同日 seq 递增、同内容不重复写
2. signal 按 bar_date 去重（不能用扫描时间去凑）
3. 迁移幂等（跑两遍第二次 0 新增）
4. DB 不可用时回落 JSON，不影响主流程
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db


def item(**kw):
    base = {
        "code": "600000", "name": "浦发银行", "industry": "银行",
        "tier": "candidate", "status": "active", "base": 72, "confidence": "B",
        "dims": {"policy": 3, "quality": 4}, "thesis": None,
    }
    base.update(kw)
    return base


class DBCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "scan.db")
        self._old = os.environ.get("SCAN_DB")
        os.environ["SCAN_DB"] = self.path
        db.init()

    def tearDown(self):
        if self._old is None:
            os.environ.pop("SCAN_DB", None)
        else:
            os.environ["SCAN_DB"] = self._old


class TestSchema(DBCase):
    def test_tables_created(self):
        with db.connect() as c:
            names = {r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for t in ("instrument", "pool", "thesis", "signal", "attribution", "position", "kv"):
            self.assertIn(t, names)

    def test_available_and_stats(self):
        self.assertTrue(db.available())
        st = db.stats()
        self.assertTrue(st["exists"])
        self.assertEqual(st["schema"], str(db.SCHEMA_VERSION))

    def test_available_false_for_missing(self):
        self.assertFalse(db.available(os.path.join(self.tmp, "nope.db")))


class TestBoard(DBCase):
    def test_board_of(self):
        self.assertEqual(db.board_of("600000"), "main")
        self.assertEqual(db.board_of("000001"), "main")
        self.assertEqual(db.board_of("300750"), "chinext")
        self.assertEqual(db.board_of("688981"), "star")
        self.assertEqual(db.board_of("830799"), "bj")
        self.assertEqual(db.board_of("510300"), "etf")


class TestPoolAppend(DBCase):
    def test_first_append_then_dedupe(self):
        _row, added = db.pool_append(item(), asof="2026-12-22", reason="score")
        self.assertTrue(added)
        _row, added2 = db.pool_append(item(), asof="2026-12-22", reason="score")
        self.assertFalse(added2, "同一天同内容不应重复追加")

    def test_seq_increments_same_day(self):
        db.pool_append(item(base=72), asof="2026-12-22")
        row, added = db.pool_append(item(base=78), asof="2026-12-22", reason="rescore")
        self.assertTrue(added)
        self.assertEqual(row["seq"], 2)

    def test_next_day_starts_seq_1(self):
        db.pool_append(item(base=72), asof="2026-12-22")
        row, _ = db.pool_append(item(base=75), asof="2026-12-23")
        self.assertEqual(row["seq"], 1)

    def test_unchanged_new_day_not_appended(self):
        db.pool_append(item(base=72), asof="2026-12-22")
        _row, added = db.pool_append(item(base=72), asof="2026-12-23")
        self.assertFalse(added, "内容没变不该每天生成一条")

    def test_total_computed_from_base(self):
        row, _ = db.pool_append(item(base=80, mult_crowd=0.7), asof="2026-12-22")
        self.assertAlmostEqual(row["total"], 56.0, places=2)

    def test_latest_picks_newest(self):
        db.pool_append(item(base=72, tier="candidate"), asof="2026-12-22")
        db.pool_append(item(base=80, tier="core", confidence="A"), asof="2026-12-23")
        latest = db.pool_latest()
        self.assertEqual(latest["600000"]["tier"], "core")
        self.assertEqual(latest["600000"]["name"], "浦发银行")

    def test_latest_only_active(self):
        db.pool_append(item(status="out"), asof="2026-12-22")
        self.assertEqual(db.pool_latest(only_active=True), {})
        self.assertIn("600000", db.pool_latest(only_active=False))

    def test_history_order(self):
        db.pool_append(item(base=70), asof="2026-12-22")
        db.pool_append(item(base=76), asof="2026-12-23")
        hist = db.pool_history("600000")
        self.assertEqual([h["asof"] for h in hist], ["2026-12-23", "2026-12-22"])

    def test_sync_doc_idempotent(self):
        doc = {"asof": "2026-12-22", "items": [item(), item(code="600519", name="贵州茅台")]}
        r1 = db.pool_sync_doc(doc, reason="migrate")
        self.assertEqual(r1["appended"], 2)
        r2 = db.pool_sync_doc(doc, reason="migrate")
        self.assertEqual(r2["appended"], 0, "迁移必须幂等")

    def test_instrument_written(self):
        db.pool_sync_doc({"asof": "2026-12-22", "items": [item()]})
        with db.connect() as c:
            row = c.execute("SELECT * FROM instrument WHERE code='600000'").fetchone()
        self.assertEqual(row["name"], "浦发银行")
        self.assertEqual(row["industry"], "银行")
        self.assertEqual(row["board"], "main")


class TestThesis(DBCase):
    def ok(self):
        return {"claim": "订单转暖", "why_wrong": "市场担心地产链",
                "kill_when": "营收连续两季负增长", "kill_by": "2027-03-31"}

    def test_version_bumps(self):
        self.assertEqual(db.put_thesis("600000", self.ok()), 1)
        self.assertEqual(db.put_thesis("600000", self.ok()), 2)
        self.assertEqual(len(db.thesis_open()), 2)

    def test_incomplete_rejected(self):
        self.assertIsNone(db.put_thesis("600000", {"claim": "只有一句话"}))
        self.assertEqual(db.thesis_open(), [])


class TestSignal(DBCase):
    def payload(self, bar="2026-12-19", code="600519"):
        return {"generated_at": "2026-12-22 09:30", "level_key": "week",
                "rows": [{"code": code, "type": "三买", "bar_date": bar, "score": 70,
                          "pending": False, "watch_only": False, "pool_tier": "core",
                          "buy_low": 10, "buy_high": 10.5, "stop": 9.2, "target": 13}]}

    def test_dedupe_by_bar_date(self):
        r1 = db.record_signals(self.payload(), "week", in_pool={"600519"})
        self.assertEqual(r1["inserted"], 1)
        # 同一天再扫一次、甚至明天再扫同一根周线 → 不该新增
        r2 = db.record_signals(self.payload(), "week", in_pool={"600519"})
        self.assertEqual(r2["inserted"], 0)
        self.assertEqual(r2["duplicate"], 1)

    def test_new_bar_inserts(self):
        db.record_signals(self.payload(bar="2026-12-19"), "week")
        r = db.record_signals(self.payload(bar="2026-12-26"), "week")
        self.assertEqual(r["inserted"], 1)

    def test_missing_bar_date_skipped(self):
        p = self.payload()
        p["rows"][0]["bar_date"] = ""
        r = db.record_signals(p, "week")
        self.assertEqual(r["inserted"], 0)
        self.assertEqual(r["skipped_no_bar"], 1)

    def test_aging_window(self):
        db.record_signals(self.payload(bar="2026-12-01"), "week")
        self.assertEqual(len(db.signal_aging(5, today=__import__("datetime").date(2026, 12, 22))), 1)
        self.assertEqual(len(db.signal_aging(30, today=__import__("datetime").date(2026, 12, 22))), 0)


class TestAttribution(DBCase):
    def test_upsert_updates_in_place(self):
        db.attribution_upsert("2026-12-01", "600519", "week", "T5", fwd_ret=2.0)
        db.attribution_upsert("2026-12-01", "600519", "week", "T5", fwd_ret=3.5,
                              bench_ret=1.0, excess=2.5, layer="industry")
        rows = db.attribution_list()
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["fwd_ret"], 3.5)
        self.assertEqual(rows[0]["layer"], "industry")

    def test_business_days(self):
        import datetime
        self.assertEqual(db.business_days_between(datetime.date(2026, 12, 18),
                                                  datetime.date(2026, 12, 22)), 2)
        self.assertEqual(db.business_days_between(datetime.date(2026, 12, 22),
                                                  datetime.date(2026, 12, 22)), 0)


class TestPosition(DBCase):
    def test_sync_and_prune(self):
        state = {"601618": {"tag": "held", "name": "中国中冶", "cost": 2.886, "date": "2026-09-18"},
                 "600515": {"tag": "watch"}}
        self.assertEqual(db.sync_positions(state), 1)
        self.assertEqual(db.positions()[0]["code"], "601618")
        # 清仓后应被删掉
        db.sync_positions({})
        self.assertEqual(db.positions(), [])


class TestKVAndFallback(DBCase):
    def test_kv(self):
        db.kv_set("k", "v1")
        db.kv_set("k", "v2")
        self.assertEqual(db.kv_get("k"), "v2")
        self.assertEqual(db.kv_get("none", "d"), "d")

    def test_dual_write_storage_json_skips(self):
        old = db._cfg
        db._cfg = lambda: {"storage": "json"}
        try:
            self.assertEqual(db.dual_write({"items": []}), {"skipped": "storage=json"})
        finally:
            db._cfg = old

    def test_dual_write_error_is_swallowed(self):
        old_doc, old_out = db.pool_sync_doc, db.OUT
        db.OUT = self.tmp                        # 别把测试的假错误写进真实的 out/db_error.log
        db.pool_sync_doc = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            res = db.dual_write({"items": [item()]}, reason="score")
            self.assertIn("error", res)
        finally:
            db.pool_sync_doc, db.OUT = old_doc, old_out


class TestPoolSaveWiring(unittest.TestCase):
    """pool.save_file 必须顺手写库 —— 这是 JSON→DB 唯一接线点，断了不会报错只会静默丢历史。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old_env = os.environ.get("SCAN_DB")
        os.environ["SCAN_DB"] = os.path.join(self.tmp, "scan.db")
        import pool
        self.pool = pool
        self._old_path = pool.POOL_PATH
        pool.POOL_PATH = os.path.join(self.tmp, "universe.json")
        db.init()

    def tearDown(self):
        self.pool.POOL_PATH = self._old_path
        if self._old_env is None:
            os.environ.pop("SCAN_DB", None)
        else:
            os.environ["SCAN_DB"] = self._old_env

    def test_save_file_writes_db(self):
        self.pool.save_file({"asof": "2026-12-22", "items": [item()]}, reason="score")
        latest = db.pool_latest()
        self.assertIn("600000", latest)
        self.assertEqual(latest["600000"]["base"], 72)

    def test_reason_recorded(self):
        self.pool.save_file({"asof": "2026-12-22", "items": [item()]}, reason="score")
        with db.connect() as c:
            row = c.execute("SELECT reason FROM pool WHERE code='600000'").fetchone()
        self.assertEqual(row["reason"], "score")


if __name__ == "__main__":
    unittest.main(verbosity=2)
