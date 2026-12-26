# -*- coding: utf-8 -*-
"""复盘口径检查的回归测试。

重点是"别喊狼来了"：追高闸阈值按级别不同（日 5 / 周 9.5 / 月 15），
用全局 5.0 去比周线，会让正常信号天天被报"闸没生效"，检查就没人信了。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import review


class TestOverCap(unittest.TestCase):
    def test_day_over_cap(self):
        items = [{"code": "600000", "name": "浦发", "level": "day", "bar_pct": 6.0}]
        self.assertEqual(len(review._over_cap(items)), 1)

    def test_week_under_own_cap_not_flagged(self):
        items = [{"code": "600000", "name": "浦发", "level": "week", "bar_pct": 7.0}]
        self.assertEqual(review._over_cap(items), [], "周线上限 9.5，7% 不该报")

    def test_week_over_own_cap_flagged(self):
        items = [{"code": "600000", "name": "浦发", "level": "week", "bar_pct": 10.0}]
        self.assertEqual(len(review._over_cap(items)), 1)

    def test_month_cap(self):
        items = [{"code": "600000", "name": "浦发", "level": "month", "bar_pct": 12.0},
                 {"code": "600001", "name": "邯郸", "level": "month", "bar_pct": 16.0}]
        flagged = review._over_cap(items)
        self.assertEqual([x["code"] for x in flagged], ["600001"])

    def test_missing_bar_pct_safe(self):
        self.assertEqual(review._over_cap([{"code": "600000", "level": "day"}]), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
