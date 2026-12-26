# -*- coding: utf-8 -*-
"""归因盲评（B）：待评列表不能泄露结果，写入必须走词表。

盲评的意义是"先判断、后看结果"。所以这里守三条：
1. pending 列表里绝不能带 fwd_ret/excess（带了就是给答案）；
2. layer 只接受词表里的值；
3. 未到期的行不该出现在待评里。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db


class TestBlind(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_env = os.environ.get("SCAN_DB")
        os.environ["SCAN_DB"] = os.path.join(self.tmp, "test.db")   # 绝不能打到 out/scan.db
        db.init()

    def tearDown(self):
        if self.old_env is None:
            os.environ.pop("SCAN_DB", None)
        else:
            os.environ["SCAN_DB"] = self.old_env

    def _add(self, code="600000", asof="2026-12-01", level="week", window="T+5",
             fwd=3.2, excess=1.1, due="2026-12-08"):
        with db.connect() as c:
            c.execute("INSERT INTO attribution(asof,code,level,window,due_date,fwd_ret,bench_ret,excess)"
                      " VALUES(?,?,?,?,?,?,?,?)", (asof, code, level, window, due, fwd, 2.1, excess))

    def test_pending_hides_result(self):
        self._add()
        rows = db.attribution_pending()
        self.assertEqual(len(rows), 1)
        self.assertNotIn("fwd_ret", rows[0])
        self.assertNotIn("excess", rows[0])

    def test_pending_skips_unmatured(self):
        self._add(fwd=None, excess=None)
        self.assertEqual(db.attribution_pending(), [])

    def test_pending_skips_layered(self):
        self._add()
        db.attribution_set_layer("2026-12-01", "600000", "week", "T+5", "timing")
        self.assertEqual(db.attribution_pending(), [])

    def test_set_layer_returns_revealed(self):
        self._add()
        row = db.attribution_set_layer("2026-12-01", "600000", "week", "T+5", "timing",
                                       note="追高")
        self.assertEqual(row["layer"], "timing")
        self.assertAlmostEqual(row["fwd_ret"], 3.2)
        self.assertAlmostEqual(row["excess"], 1.1)

    def test_bad_layer_rejected(self):
        self._add()
        with self.assertRaises(ValueError):
            db.attribution_set_layer("2026-12-01", "600000", "week", "T+5", "随便写的")

    def test_missing_row_rejected(self):
        with self.assertRaises(ValueError):
            db.attribution_set_layer("2026-01-01", "600000", "week", "T+5", "timing")

    def test_by_layer_stats(self):
        self._add(code="600000", fwd=3.0, excess=1.0)
        self._add(code="600001", fwd=-2.0, excess=-3.0)
        db.attribution_set_layer("2026-12-01", "600000", "week", "T+5", "timing")
        db.attribution_set_layer("2026-12-01", "600001", "week", "T+5", "timing")
        rows = db.attribution_by_layer()
        self.assertEqual(rows[0]["n"], 2)
        self.assertAlmostEqual(rows[0]["avg_excess"], -1.0)
        self.assertAlmostEqual(rows[0]["beat_rate"], 50.0)
        self.assertEqual(rows[0]["label"], "入场时点")


if __name__ == "__main__":
    unittest.main(verbosity=2)
