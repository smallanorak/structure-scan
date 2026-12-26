# -*- coding: utf-8 -*-
"""池子（选池层）单元测试：python -m unittest discover tests

覆盖 §13 的硬约束：板别、档位门槛、上限、thesis 完整性、长线双确认闸。
这些规则一旦写错，界面上会安静地少一半票，所以必须锁住。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pool


def item(**kw):
    base = {
        "code": "600000", "name": "浦发银行", "tier": "candidate",
        "status": "active", "base": None, "confidence": "C",
        "dims": None, "thesis": None,
    }
    base.update(kw)
    return base


def thesis_ok():
    return {"claim": "订单转暖", "why_wrong": "需求不及预期",
            "kill_when": "连续两季营收负增长", "kill_by": "2027-03-31"}


class TestMainBoard(unittest.TestCase):
    def test_main_board_ok(self):
        for c in ("600000", "601618", "603288", "605499", "000001", "001979", "002415", "003816"):
            self.assertTrue(pool.is_main_board(c), c)

    def test_excluded(self):
        for c in ("300750", "301269", "688981", "689009", "830799", "430047", "12345", "60000a", ""):
            self.assertFalse(pool.is_main_board(c), c)


class TestValidate(unittest.TestCase):
    def test_clean_candidate_unscored_is_only_warning(self):
        errors, warns = pool.validate({"items": [item()]})
        self.assertEqual(errors, [])
        self.assertTrue(any("未评分候选" in w for w in warns))

    def test_chinext_rejected(self):
        errors, _ = pool.validate({"items": [item(code="300750")]})
        self.assertTrue(any("不是沪深主板" in e for e in errors))

    def test_duplicate_code(self):
        errors, _ = pool.validate({"items": [item(), item()]})
        self.assertTrue(any("代码重复" in e for e in errors))

    def test_core_requires_base_and_confidence_and_thesis(self):
        errors, _ = pool.validate({"items": [item(tier="core")]})
        txt = " ".join(errors)
        self.assertIn("core 必须有 base", txt)
        self.assertIn("confidence", txt)
        self.assertIn("thesis 不完整", txt)

    def test_core_base_floor(self):
        errors, _ = pool.validate({"items": [item(tier="core", base=74, confidence="A",
                                                  thesis=thesis_ok())]})
        self.assertTrue(any("core 要求 base≥75" in e for e in errors))

    def test_candidate_base_floor(self):
        errors, _ = pool.validate({"items": [item(base=69)]})
        self.assertTrue(any("candidate 要求 base≥70" in e for e in errors))

    def test_dims_range(self):
        errors, _ = pool.validate({"items": [item(dims={"policy": 6})]})
        self.assertTrue(any("越界" in e for e in errors))
        errors, _ = pool.validate({"items": [item(dims={"bogus": 3})]})
        self.assertTrue(any("未知维度" in e for e in errors))

    def test_limits(self):
        core = [item(code=f"60000{i}", tier="core", base=80, confidence="A",
                     thesis=thesis_ok()) for i in range(pool.CORE_MAX + 1)]
        errors, _ = pool.validate({"items": core})
        self.assertTrue(any("超过上限" in e for e in errors))

    def test_status_and_tier_legal(self):
        errors, _ = pool.validate({"items": [item(status="paused")]})
        self.assertTrue(any("status" in e for e in errors))
        errors, _ = pool.validate({"items": [item(tier="star")]})
        self.assertTrue(any("tier" in e for e in errors))

    def test_active_without_tier_is_legal(self):
        """未过五闸的票仍是 active（留在池里继续扫描），tier 为空是合法状态。

        2026-12-23：这条规则曾写成"生效中的票必须有 tier"，与 autoscore 落盘口径冲突，
        150 只池里有 146 只未入档，被误报成 292 条错误，页面整天标红。
        """
        errors, warnings = pool.validate({"items": [
            item(code="600000", tier="", base=30),
            item(code="600001", tier="", base=None),
        ]})
        self.assertEqual(errors, [])
        self.assertTrue(any("未入档" in w for w in warnings))


class TestMonthGate(unittest.TestCase):
    def test_pass(self):
        it = item(tier="core", base=80, confidence="A", thesis=thesis_ok(),
                  dims={"policy": 4, "quality": 5})
        self.assertEqual(pool.month_gate(it), "")

    def test_not_core(self):
        self.assertIn("非 core", pool.month_gate(item(tier="candidate", thesis=thesis_ok())))

    def test_policy_low(self):
        it = item(tier="core", base=80, confidence="A", thesis=thesis_ok(),
                  dims={"policy": 3, "quality": 5})
        self.assertIn("政策分不足", pool.month_gate(it))

    def test_quality_low(self):
        it = item(tier="core", base=80, confidence="A", thesis=thesis_ok(),
                  dims={"policy": 5, "quality": 3})
        self.assertIn("质量分不足", pool.month_gate(it))

    def test_thesis_incomplete(self):
        it = item(tier="core", base=80, confidence="A",
                  thesis={"claim": "x"}, dims={"policy": 5, "quality": 5})
        self.assertIn("缺证伪条件", pool.month_gate(it))

    def test_missing_item(self):
        self.assertIn("不在池内", pool.month_gate(None))


class TestThesis(unittest.TestCase):
    def test_missing_fields(self):
        self.assertEqual(pool.thesis_missing(None), list(pool.THESIS_FIELDS))
        self.assertEqual(pool.thesis_missing({"claim": "a", "why_wrong": "b"}),
                         ["kill_when", "kill_by"])
        self.assertEqual(pool.thesis_missing(thesis_ok()), [])


class TestCodesByTier(unittest.TestCase):
    def test_only_active(self):
        doc = {"items": [item(code="600000"), item(code="600001", status="out"),
                         item(code="600002", status="watch")]}
        self.assertEqual(list(pool.codes_by_tier(doc)), ["600000"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
