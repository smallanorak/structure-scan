# -*- coding: utf-8 -*-
"""持仓风控口径测试（2026-12-22 审核 P1-1 / P1-2）。

守四件事：
1. 止损**只上移不下移**（棘轮）：锁定过 12 元，下次算出 8 元也不能退回去；
2. 成本预算止损（中线 -10%）比结构止损更严时，以成本预算为准；
3. 浮亏 ≥20% 且结构没破位 → 不给操作指令，先核对成本；
4. 用户登记的计划止损优先参与"取最严"。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import holding


def res(price, week_stop=8.0, buy_high=10.2, sell=None):
    week = {"type": "三买", "stop": week_stop, "target": 14.0,
            "buy_high": buy_high, "buy_low": 9.6, "pending": False}
    if sell:
        week["sell"] = {"reason": sell}
    return {"code": "600000", "name": "浦发银行", "price": price, "pct": 0.5,
            "levels": {"day": {}, "week": week, "month": {}}}


class TestStopRatchet(unittest.TestCase):
    def test_lock_kept_when_structure_is_lower(self):
        out = holding.advise(res(9.8), {"buy_price": 9.5, "stop_lock": 9.0})
        self.assertEqual(out["stop"], 9.0)
        self.assertEqual(out["stop_src"], "锁定")

    def test_lock_never_lowered(self):
        # 结构止损只给 8.0，但已锁 12.0 —— 不许退回去（否则创新低时止损跟着下移）
        out = holding.advise(res(13.0), {"buy_price": 9.5, "stop_lock": 12.0})
        self.assertEqual(out["stop"], 12.0)
        self.assertEqual(out["stop_kind"], "lock")

    def test_lock_reported_for_writeback(self):
        out = holding.advise(res(9.8), {"buy_price": 9.5, "stop_lock": 9.0})
        self.assertEqual(out["stop_lock"], 9.0, "app 用这个值写回 state，只许变大")


class TestCostFloor(unittest.TestCase):
    def test_cost_floor_wins_when_stricter(self):
        # 成本 10，中线预算 -10% → 9.0；结构止损 8.0 更松，取 9.0
        out = holding.advise(res(9.5, week_stop=8.0), {"buy_price": 10.0})
        self.assertEqual(out["stop"], 9.0)
        self.assertEqual(out["stop_src"], "成本预算")

    def test_cost_floor_below_structure_is_not_used(self):
        # 成本 8.0，预算线 7.2，结构止损 8.0 更严 → 用结构
        out = holding.advise(res(8.6, week_stop=8.0), {"buy_price": 8.0})
        self.assertEqual(out["stop"], 8.0)
        self.assertEqual(out["stop_src"], "结构")

    def test_breaks_cost_floor_exits(self):
        out = holding.advise(res(8.9, week_stop=8.0), {"buy_price": 10.0})
        self.assertEqual(out["action"], "exit")
        self.assertIn("成本预算止损", out["headline"])


class TestCostMismatch(unittest.TestCase):
    def test_big_loss_without_structure_goes_wait(self):
        # -25%，结构止损 6.0 还没破 → 不给指令，先核对成本
        out = holding.advise(res(7.5, week_stop=6.0), {"buy_price": 10.0})
        self.assertEqual(out["action"], "wait")
        self.assertTrue(out.get("need_review"))

    def test_big_loss_with_broken_structure_still_exits(self):
        # -25% 且已跌破结构止损 8.0 → 无论成本对不对都该走
        out = holding.advise(res(7.5, week_stop=8.0), {"buy_price": 10.0})
        self.assertEqual(out["action"], "exit")

    def test_big_profit_is_not_flagged(self):
        # 赚了 50% 说明成本低是对的，不该拦减仓
        out = holding.advise(res(15.0, week_stop=8.0), {"buy_price": 10.0})
        self.assertEqual(out["action"], "trim")
        self.assertFalse(out.get("need_review"))


class TestPlanStop(unittest.TestCase):
    def test_plan_stop_participates(self):
        out = holding.advise(res(9.8, week_stop=8.0),
                             {"buy_price": 10.0, "plan": {"stop": 9.7, "target": 13.0}})
        self.assertEqual(out["stop"], 9.7)
        self.assertEqual(out["stop_src"], "计划")
        self.assertEqual(out["target"], 13.0)

    def test_plan_stop_breach_exits(self):
        out = holding.advise(res(9.6, week_stop=8.0),
                             {"buy_price": 10.0, "plan": {"stop": 9.7}})
        self.assertEqual(out["action"], "exit")
        self.assertIn("计划止损", out["headline"])


class TestWording(unittest.TestCase):
    """文案不能自相矛盾（2026-12-22 实测踩到两个坑）。"""

    def test_wait_does_not_keep_exit_advice(self):
        # -25% 无结构证据 → 降级 wait 后，"按纪律出，别等反抽"必须撤掉
        out = holding.advise(res(7.5, week_stop=6.0), {"buy_price": 10.0})
        text = "".join(out["reasons"])
        self.assertEqual(out["action"], "wait")
        self.assertNotIn("按纪律出", text)
        self.assertIn("核对完重新跑一次分析", text)

    def test_cost_floor_note_follows_final_stop(self):
        # 成本预算线低于锁定/计划线时，不能写"暂不触发"（可能早就跌破了，只是被更严的线盖住）
        out = holding.advise(res(9.5, week_stop=8.0),
                             {"buy_price": 10.0, "plan": {"stop": 9.8}})
        text = "".join(out["reasons"])
        self.assertNotIn("暂不触发", text)
        self.assertIn("按更严的那条执行", text)

    def test_redline_note_names_the_real_stop_source(self):
        # need_lo60 时红线可能来自计划/成本预算，不能一律写成"近 60 根 K 线低点"
        r = {"code": "600000", "name": "x", "price": 9.9, "pct": 0.5,
             "levels": {"day": {"type": "无"},
                        "week": {"type": "中继", "lo60": 8.0},   # 无买点结构、只有 60 日低点
                        "month": {"type": "无"}}}
        out = holding.advise(r, {"buy_price": 10.0, "plan": {"stop": 9.85}})
        line = [x for x in out["reasons"] if x.startswith("红线是")]
        self.assertTrue(line and "计划" in line[0], out["reasons"])


if __name__ == "__main__":
    unittest.main()
