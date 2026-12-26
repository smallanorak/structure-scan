# -*- coding: utf-8 -*-
"""打分卡测试：权重归一、五道闸顺序、置信度、乘数、否决。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scorecard as sc


def dims(**kw):
    d = {k: 3 for k in sc.DIMS}
    d.update(kw)
    return d


THESIS_OK = {"claim": "a", "why_wrong": "b", "kill_when": "c", "kill_by": "2027-03-31"}


class TestWeights(unittest.TestCase):
    def test_weights_sum_100(self):
        self.assertEqual(sum(sc.WEIGHTS.values()), 100)

    def test_all_three_is_exactly_60(self):
        r = sc.compute(dims())
        self.assertAlmostEqual(r["base"], 60.0, places=1)
        self.assertEqual(r["verdict"], "reject")      # 60 过质量底线但过不了总分闸 70

    def test_all_five_is_100(self):
        r = sc.compute(dims(**{k: 5 for k in sc.DIMS}), thesis_ok=True, confidence_level="A")
        self.assertAlmostEqual(r["base"], 100.0, places=1)
        self.assertAlmostEqual(r["total"], 100.0, places=1)
        self.assertEqual(r["verdict"], "enter")
        self.assertEqual(r["tier"], "core")

    def test_catalyst_weight_is_10(self):
        low = sc.compute(dims(catalyst=0))
        high = sc.compute(dims(catalyst=5))
        self.assertAlmostEqual(high["base"] - low["base"], 10.0, places=1)


class TestGates(unittest.TestCase):
    def test_must_gate_blocks(self):
        r = sc.compute(dims(quality=2, **{k: 5 for k in sc.DIMS if k != "quality"}), thesis_ok=True)
        self.assertEqual(r["verdict"], "reject")
        self.assertTrue(any("三维闸" in x for x in r["reasons"]))

    def test_base_floor_blocks(self):
        weak = dict(policy=3, quality=3, valuation=3, demand=0, moat=0,
                    supply=0, society=0, catalyst=0)
        weak["return"] = 0
        r = sc.compute(weak)
        self.assertLess(r["base"], 60)
        self.assertEqual(r["verdict"], "reject")

    def test_crowd_penalty_blocks_high_base(self):
        d = dims(**{k: 4 for k in sc.DIMS})
        ok = sc.compute(d, crowd="mid", style="neutral", thesis_ok=True)
        worst = sc.compute(d, crowd="high", style="head", thesis_ok=True)
        self.assertEqual(ok["verdict"], "enter")
        self.assertEqual(worst["verdict"], "reject")
        self.assertLess(worst["total"], sc.TOTAL_MIN)

    def test_confidence_gate(self):
        r = sc.compute({"policy": 5}, thesis_ok=False)
        self.assertEqual(r["confidence"], "C")
        self.assertEqual(r["verdict"], "reject")

    def test_gate_order_is_fixed(self):
        r = sc.compute(dims())
        self.assertEqual([g["key"] for g in r["gates"]],
                         ["must", "base", "total", "pos", "conf"])


class TestConfidence(unittest.TestCase):
    def test_a_needs_nine_dims_and_thesis(self):
        self.assertEqual(sc.confidence(dims(), True), "A")
        self.assertEqual(sc.confidence(dims(), False), "B")

    def test_b_needs_seven(self):
        d = {k: 3 for k in list(sc.DIMS)[:7]}
        self.assertEqual(sc.confidence(d, False), "B")
        self.assertEqual(sc.confidence({k: 3 for k in list(sc.DIMS)[:6]}, False), "C")


class TestTier(unittest.TestCase):
    def test_core_requires_thesis(self):
        d = dims(**{k: 4 for k in sc.DIMS})
        no_thesis = sc.compute(d, thesis_ok=False)
        with_thesis = sc.compute(d, thesis_ok=True)
        self.assertGreaterEqual(with_thesis["base"], sc.CORE_BASE)
        self.assertEqual(with_thesis["tier"], "core")
        self.assertNotEqual(no_thesis["tier"], "core")

    def test_candidate_between_70_and_75(self):
        # 让 base 落在 70–75：4 分 3 维、其余 3 分
        d = dims(policy=4, quality=4, demand=4)
        r = sc.compute(d, thesis_ok=True, confidence_level="B")
        self.assertTrue(70 <= r["base"] < 75)
        self.assertEqual(r["verdict"], "enter")
        self.assertEqual(r["tier"], "candidate")


class TestVeto(unittest.TestCase):
    def test_veto_overrides_everything(self):
        r = sc.judge(dims(**{k: 5 for k in sc.DIMS}), thesis_ok=True,
                     veto_flags={"fraud": True})
        self.assertEqual(r["verdict"], "reject")
        self.assertTrue(any("一票否决" in x for x in r["reasons"]))
        self.assertEqual(r["tier"], "")

    def test_no_veto_keeps_result(self):
        r = sc.judge(dims(**{k: 5 for k in sc.DIMS}), thesis_ok=True)
        self.assertEqual(r["verdict"], "enter")


class TestStaleness(unittest.TestCase):
    def test_days(self):
        self.assertIsNone(sc.staleness("bad"))
        self.assertGreaterEqual(sc.staleness("2020-01-01"), 100)


if __name__ == "__main__":
    unittest.main(verbosity=2)
