# -*- coding: utf-8 -*-
"""归因回填的纯计算测试。

守三件事：
1. 周/月线信号的 bar_date 常落在非交易日 → 要顺延到之后第一根日线，不能算不出就丢；
2. 还没走满 N 根 → 必须跳过，绝不写半截数据；
3. layer（归因主因）自动回填时**必须留空**，等人工盲评。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import attribution as att


def bars(dates, closes):
    return [{"d": d, "c": c} for d, c in zip(dates, closes)]


DAYS = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07",
        "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-14"]
STOCK = bars(DAYS, [10, 10.2, 10.4, 10.6, 11.0, 11.5, 12.0, 11.8, 12.2, 12.5])
BENCH = bars(DAYS, [3000, 3010, 3020, 3030, 3050, 3060, 3070, 3080, 3090, 3100])


class TestCompute(unittest.TestCase):
    def sig(self, bar_date="2026-12-01", level="day", code="600000"):
        return {"code": code, "level": level, "bar_date": bar_date, "type": "三买"}

    def test_fwd_and_excess(self):
        r = att.compute(self.sig(), 5, bars=STOCK, bench=BENCH)
        self.assertAlmostEqual(r["fwd_ret"], 15.0, places=2)      # 10 → 11.5
        self.assertAlmostEqual(r["bench_ret"], 2.0, places=2)     # 3000 → 3060
        self.assertAlmostEqual(r["excess"], 13.0, places=2)
        self.assertEqual(r["due_date"], "2026-12-08")
        self.assertEqual(r["window"], "T5")

    def test_layer_left_empty(self):
        r = att.compute(self.sig(), 5, bars=STOCK, bench=BENCH)
        self.assertIsNone(r["layer"], "自动回填不许猜归因主因")

    def test_not_enough_bars_skips(self):
        r = att.compute(self.sig(bar_date="2026-12-14"), 5, bars=STOCK, bench=BENCH)
        self.assertIn("skip", r)

    def test_non_trading_bar_date_rolls_forward(self):
        # 周线信号常落在周六（2026-12-05），日线里没有那天，应顺延到 12-07
        r = att.compute(self.sig(bar_date="2026-12-05", level="week"), 5,
                        bars=STOCK, bench=BENCH)
        self.assertNotIn("skip", r)
        self.assertEqual(r["asof"], "2026-12-05")
        self.assertAlmostEqual(r["fwd_ret"], 13.64, places=2)     # 11.0(12-07) → 11.5? 不：+5 根到 12-14 的 12.5

    def test_bad_bar_date_skips(self):
        r = att.compute(self.sig(bar_date="abc"), 5, bars=STOCK, bench=BENCH)
        self.assertIn("skip", r)

    def test_bench_short_still_returns_fwd(self):
        r = att.compute(self.sig(), 5, bars=STOCK, bench=[])
        self.assertAlmostEqual(r["fwd_ret"], 15.0, places=2)
        self.assertIsNone(r["bench_ret"])
        self.assertIsNone(r["excess"], "没有基准就不该编一个超额出来")


class TestHelpers(unittest.TestCase):
    def test_date_normalize(self):
        self.assertEqual(att._d("20261221"), "2026-12-21")
        self.assertEqual(att._d("2026-12-21"), "2026-12-21")
        self.assertEqual(att._d(""), "")
        self.assertEqual(att._d(None), "")

    def test_sym(self):
        self.assertEqual(att._sym("600000"), "sh600000")
        self.assertEqual(att._sym("000001"), "sz000001")
        self.assertEqual(att._sym("159267"), "sz159267")


if __name__ == "__main__":
    unittest.main(verbosity=2)
