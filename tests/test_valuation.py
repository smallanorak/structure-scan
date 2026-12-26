# -*- coding: utf-8 -*-
"""估值阶梯测试：分位映射、单档封顶、会计口径护栏、缺数据不补高分。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import valuation as va


def bars(n=160, start=10.0, step=0.1):
    return [{"d": str(i), "c": start + step * i} for i in range(n)]


class TestScoreFromPct(unittest.TestCase):
    def test_mapping(self):
        self.assertEqual(va.score_from_pct(0.10), 5)
        self.assertEqual(va.score_from_pct(0.30), 4)
        self.assertEqual(va.score_from_pct(0.50), 3)
        self.assertEqual(va.score_from_pct(0.65), 2)
        self.assertEqual(va.score_from_pct(0.75), 1)
        self.assertEqual(va.score_from_pct(0.95), 0)
        self.assertIsNone(va.score_from_pct(None))


class TestPickMetric(unittest.TestCase):
    def test_loss_uses_pb(self):
        self.assertEqual(va.pick_metric(-3, 1.2), ("pb", 1.2))

    def test_absurd_pe_uses_pb(self):
        self.assertEqual(va.pick_metric(150, 2.0), ("pb", 2.0))

    def test_bank_always_pb(self):
        self.assertEqual(va.pick_metric(6, 0.8, "银行"), ("pb", 0.8))

    def test_bank_without_pb_is_missing(self):
        self.assertEqual(va.pick_metric(6, None, "保险"), (None, None))

    def test_cyclical_prefers_pb(self):
        self.assertEqual(va.pick_metric(20, 1.1, "钢铁"), ("pb", 1.1))

    def test_normal_pe(self):
        self.assertEqual(va.pick_metric(18, 2.5, "白酒"), ("pe", 18))


class TestLadder(unittest.TestCase):
    def test_missing_gives_3_and_downgrades(self):
        r = va.judge(price=10, pe=None, pb=None, bars=None)
        self.assertEqual(r["score"], 3)
        self.assertEqual(r["basis"], "missing")
        self.assertTrue(r["downgrade_confidence"])

    def test_price_percentile_capped_at_3(self):
        b = bars()                       # 10.0 → 25.9 递增
        r = va.judge(price=9.5, pe=None, bars=b)   # 低于全部收盘 → 0 分位
        self.assertEqual(r["basis"], "price")
        self.assertEqual(r["raw"], 5)
        self.assertEqual(r["score"], 3)            # 封顶 3
        self.assertTrue(r["downgrade_confidence"])

    def test_peer_capped_at_4(self):
        r = va.judge(price=10, pe=18, peer_pct=0.10)
        self.assertEqual(r["basis"], "peer")
        self.assertEqual(r["score"], 4)

    def test_hist_can_reach_5(self):
        r = va.judge(price=10, pe=18, hist_pct=0.10)
        self.assertEqual(r["basis"], "hist")
        self.assertEqual(r["score"], 5)

    def test_priority_hist_over_peer_over_price(self):
        r = va.judge(price=10, pe=18, bars=bars(), hist_pct=0.5, peer_pct=0.1)
        self.assertEqual(r["basis"], "hist")
        r2 = va.judge(price=10, pe=18, bars=bars(), peer_pct=0.5)
        self.assertEqual(r2["basis"], "peer")

    def test_high_percentile_scores_low(self):
        r = va.judge(price=100, pe=18, hist_pct=0.95)
        self.assertEqual(r["score"], 0)


class TestPercentile(unittest.TestCase):
    def test_percentile_of(self):
        self.assertAlmostEqual(va.percentile_of(5, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]), 0.4)
        self.assertIsNone(va.percentile_of(None, [1, 2]))
        self.assertIsNone(va.percentile_of(3, []))

    def test_price_percentile_uses_last_3y(self):
        b = bars(400)
        p = va.price_percentile(b[-1]["c"], b)
        self.assertIsNotNone(p)
        self.assertGreater(p, 0.9)


if __name__ == "__main__":
    unittest.main(verbosity=2)
