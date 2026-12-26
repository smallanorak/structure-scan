# -*- coding: utf-8 -*-
"""扫描报告清理（运维债）：只删过期日期的 out/scan_* 报告，保留最近 N 天。"""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import store


def touch(d, name):
    p = os.path.join(d, name)
    with open(p, "w", encoding="utf-8") as fp:
        fp.write("x" * 100)
    return p


class TestPruneReports(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def test_keeps_one_pair_per_hour(self):
        today = time.strftime("%Y%m%d")
        for hh in ("0930", "1000", "1030"):
            touch(self.d, f"scan_day_{today}_{hh}.json")
            touch(self.d, f"scan_day_{today}_{hh}.html")
        res = store.prune_reports(keep_days=30, out_dir=self.d)
        # 09 点一小时、10 点一小时 → 各留一对（10:00/10:30 同小时只留 10:30）
        self.assertEqual(res["removed"], 2)
        self.assertEqual(res["kept"], 4)

    def test_keeps_one_pair_per_hour_in_recent_days(self):
        today = time.strftime("%Y%m%d")
        for hh, mm in (("09", "30"), ("09", "45"), ("10", "00"), ("10", "15")):
            touch(self.d, f"scan_day_{today}_{hh}{mm}.json")
            touch(self.d, f"scan_day_{today}_{hh}{mm}.html")
        res = store.prune_reports(keep_days=30, recent_days=7, out_dir=self.d)
        left = sorted(os.listdir(self.d))
        self.assertEqual(len(left), 4, "两个小时内各留一对，其余删")
        self.assertIn(f"scan_day_{today}_0945.json", left)
        self.assertIn(f"scan_day_{today}_1015.json", left)
        self.assertEqual(res["removed"], 4)

    def test_mid_age_keeps_one_per_day(self):
        for day in ("20260101", "20260102"):
            for hh in ("0930", "1030"):
                touch(self.d, f"scan_week_{day}_{hh}.json")
        res = store.prune_reports(keep_days=30, recent_days=0, out_dir=self.d)
        self.assertEqual(len(os.listdir(self.d)), 2)
        self.assertEqual(res["removed"], 2)

    def test_drops_old_days_but_keeps_last_pair(self):
        for day in ("20260101", "20260102"):
            for hh in ("0930", "1000"):
                touch(self.d, f"scan_week_{day}_{hh}.json")
                touch(self.d, f"scan_week_{day}_{hh}.html")
        today = time.strftime("%Y%m%d")
        touch(self.d, f"scan_day_{today}_0900.json")
        res = store.prune_reports(keep_days=1, recent_days=1, out_dir=self.d)
        left = sorted(os.listdir(self.d))
        self.assertEqual(len(left), 1, "只有最近一天在保留窗口内")
        self.assertEqual(res["removed"], 8)
        self.assertNotIn("scan_week_20260102_1000.json", left)

    def test_ignores_other_files(self):
        touch(self.d, "data.json")
        touch(self.d, "backup-20260101_0000.zip")
        touch(self.d, "coverage_20260101.json")
        store.prune_reports(keep_days=1, out_dir=self.d)
        self.assertEqual(len(os.listdir(self.d)), 3)

    def test_missing_dir_is_safe(self):
        res = store.prune_reports(out_dir=os.path.join(self.d, "nope"))
        self.assertEqual(res["removed"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
