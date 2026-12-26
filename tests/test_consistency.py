# -*- coding: utf-8 -*-
"""盘中口径对账（C）：能给出结论、能缓存，且绝不因为对账失败而拖垮 /api/status。"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app


class TestConsistency(unittest.TestCase):
    def test_returns_result(self):
        r = app.consistency_check(force=True)
        self.assertIn("ok", r)
        self.assertIn("checked_at", r)
        self.assertIn(r["ok"], (True, False, None))

    def test_cached(self):
        a = app.consistency_check(force=True)
        b = app.consistency_check()
        self.assertIs(a, b, "30 分钟内必须复用，否则每次刷新都读全表")

    def test_force_bypasses_cache(self):
        app.consistency_check(force=True)
        with mock.patch.object(app.migrate_mod, "verify",
                               return_value={"json_items": 3, "db_codes": 3,
                                             "diff_count": 0, "diffs": []}):
            r = app.consistency_check(force=True)
        self.assertTrue(r["ok"])
        self.assertEqual(r["json_items"], 3)

    def test_diff_marks_bad(self):
        with mock.patch.object(app.migrate_mod, "verify",
                               return_value={"json_items": 3, "db_codes": 2,
                                             "diff_count": 1,
                                             "diffs": [{"code": "600000", "why": "DB 缺该票"}]}):
            r = app.consistency_check(force=True)
        self.assertFalse(r["ok"])
        self.assertEqual(r["diff_count"], 1)

    def test_error_does_not_raise(self):
        with mock.patch.object(app.migrate_mod, "verify", side_effect=RuntimeError("锁库")):
            r = app.consistency_check(force=True)
        self.assertIsNone(r["ok"])
        self.assertIn("锁库", r["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
