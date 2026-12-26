# -*- coding: utf-8 -*-
"""P0-3：两条闸线可被 config 覆盖（review 规避规则写的就是它们），且白名单挡住死键。

背景：旧规则 raise_min_score 写的是 min_score，而那一路现在**不参与筛选**（默认 0），
采纳了等于空转。修法是把规则改写到真被读取的 cand_base / total_min，
并且 apply_rule 只放行真正生效的键。
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import review
import scorecard

ALL5 = {"policy": 4, "demand": 4, "supply": 4, "moat": 4, "quality": 4,
        "valuation": 4, "return": 4, "society": 4, "catalyst": 4}
# 全 4 分 → base = 80；位置乘数 1.00 → total 80。默认 cand_base=70 时必进候选。


class TestThresholdOverride(unittest.TestCase):
    def test_default_candidate(self):
        r = scorecard.judge(dict(ALL5), thesis_ok=False, confidence_level="A")
        self.assertEqual(r["tier"], "candidate")

    def test_raised_cand_base_blocks(self):
        r = scorecard.judge(dict(ALL5), thesis_ok=False, confidence_level="A", cand_base=82)
        self.assertEqual(r["tier"], "")

    def test_raised_total_min_blocks(self):
        r = scorecard.judge(dict(ALL5), thesis_ok=False, confidence_level="A", total_min=85)
        self.assertEqual(r["tier"], "")

    def test_gate_text_follows_override(self):
        r = scorecard.judge(dict(ALL5), thesis_ok=False, confidence_level="A", total_min=85)
        names = " ".join(g["name"] for g in r["gates"])
        self.assertIn("85", names)


class TestApplyWhitelist(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self._base, self._rev = review.BASE, review.REV
        review.BASE = self.d
        review.REV = os.path.join(self.d, "review")
        os.makedirs(review.REV, exist_ok=True)

    def tearDown(self):
        review.BASE, review.REV = self._base, self._rev

    def _rule(self, rid, key, value=72):
        with open(os.path.join(review.REV, "rules.json"), "w", encoding="utf-8") as fp:
            json.dump({"rules": [{"id": rid, "type": "config", "key": key,
                                  "value": value, "title": "t"}]}, fp, ensure_ascii=False)

    def _cfg(self):
        p = os.path.join(self.d, "config.json")
        if not os.path.exists(p):
            return {}
        with open(p, encoding="utf-8") as fp:
            return json.load(fp)

    def test_cand_base_is_written(self):
        self._rule("raise_cand_base", "cand_base", 72)
        out = review.apply_rule("raise_cand_base")
        self.assertTrue(out.get("ok"))
        self.assertEqual(self._cfg()["cand_base"], 72)

    def test_dead_key_rejected(self):
        self._rule("raise_min_score", "min_score", 62)
        out = review.apply_rule("raise_min_score")
        self.assertIn("error", out)
        self.assertNotIn("min_score", self._cfg())

    def test_env_filter_allowed(self):
        self._rule("market_flip_filter", "env_filter", {"enabled": True})
        out = review.apply_rule("market_flip_filter")
        self.assertTrue(out.get("ok"))


if __name__ == "__main__":
    unittest.main()
