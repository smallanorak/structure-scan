# -*- coding: utf-8 -*-
"""入选口径（2026-12-22 用户定：按分数选，过闸多少算多少）。

守三件事：
1. base 高但闸不过 → **不能**变成 candidate（回归 20.4 第 4 条：海能达/中晶科技假候选）
2. 回撤只做参考值，不再当一票否决（回归 20.4 第 5 条：除权造成假腰斩，误杀信立泰/中国巨石）
3. 推送正文只列过闸的票，空榜要说明"空仓也是执行纪律"
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import autoscore
import notify
import scorecard


def dims(**over):
    d = {k: 5 for k in scorecard.DIMS}
    d.update(over)
    return d


class TestTierNotFudged(unittest.TestCase):
    def test_high_base_but_failed_gate_is_not_candidate(self):
        # 质量 2 分：base 仍然不低，但"三维闸（质量/估值≥3）"挂掉
        res = scorecard.judge(dims(quality=2), crowd="mid", style="neutral",
                              thesis_ok=True, confidence_level="A",
                              weights=autoscore.AUTO_WEIGHTS, must=autoscore.AUTO_MUST)
        self.assertGreaterEqual(res["base"], 70)      # 分是够高的
        self.assertFalse(all(g["ok"] for g in res["gates"]))
        self.assertEqual(res["tier"], "")             # 但不许因此进候选

    def test_all_gates_pass_reaches_core(self):
        res = scorecard.judge(dims(), crowd="low", style="neutral",
                              thesis_ok=True, confidence_level="A",
                              weights=autoscore.AUTO_WEIGHTS, must=autoscore.AUTO_MUST)
        self.assertTrue(all(g["ok"] for g in res["gates"]))
        self.assertEqual(res["tier"], "core")


class TestDrawdownIsReferenceOnly(unittest.TestCase):
    def test_drawdown_value(self):
        bars = [{"c": 10.0}] * 20 + [{"c": 5.5}]
        self.assertAlmostEqual(autoscore.drawdown_of(bars), 45.0, places=1)

    def test_no_price_crash_veto(self):
        # 腰斩级的回撤也不再产生否决
        bars = [{"c": 100.0}] * 40 + [{"c": 40.0}]
        flags = autoscore.veto_flags_of({"turnover": 1.0, "pct": 0.5}, None, bars)
        self.assertEqual(flags, {})

    def test_crowd_extreme_still_vetoes(self):
        flags = autoscore.veto_flags_of({"turnover": 30.0, "pct": 8.0}, None, [])
        self.assertTrue(flags.get("crowd_extreme"))


class TestFormatAutoscore(unittest.TestCase):
    def row(self, code, name, tier, total=80.0):
        return {"code": code, "name": name, "tier": tier, "total": total, "base": 72.0,
                "confidence": "A", "industry": "测试行业",
                "dims": {"quality": 4, "demand": 4, "valuation": 3,
                         "moat": 4, "catalyst": 3, "return": 2}}

    def test_lists_only_picks_and_counts(self):
        text = notify.format_autoscore(
            [self.row("600000", "甲", "core"), self.row("600001", "乙", "candidate")],
            total=150, generated_at="2026-12-22 09:30")
        self.assertIn("入选 2 只（核心 1 / 候选 1）", text)
        self.assertIn("甲 600000", text)
        self.assertIn("乙 600001", text)
        self.assertIn("2026-12-22", text)
        self.assertIn("不构成投资建议", text)

    def test_empty_day_says_it_is_not_a_fault(self):
        text = notify.format_autoscore([], total=150, generated_at="2026-12-22 09:30")
        self.assertIn("没有票过全部五道闸", text)
        self.assertIn("不是故障", text)

    def test_held_mark(self):
        text = notify.format_autoscore([self.row("600000", "甲", "core")], total=150,
                                       generated_at="2026-12-22 09:30",
                                       hold_codes=["600000"])
        self.assertIn("已持有", text)


class TestSignalMerge(unittest.TestCase):
    """评分榜推送要能和结构买点并排显示（2026-12-22 用户要"一条消息就能决定挂不挂单"）。"""

    def row(self, code="600001", name="乙"):
        return {"code": code, "name": name, "tier": "candidate", "total": 78.0, "base": 71.0,
                "confidence": "A", "industry": "测试行业",
                "dims": {"quality": 4, "demand": 4, "valuation": 3,
                         "moat": 3, "catalyst": 3, "return": 2}}

    def sig(self, price=19.5, pending=None):
        return {"code": "600001", "name": "乙", "type": "三买", "_lv": "day",
                "price": price, "buy_low": 19.06, "buy_high": 20.53,
                "stop": 18.45, "target": 22.26, "pending": pending}

    def test_buy_zone_gives_conditional_order(self):
        text = notify.format_autoscore([self.row()], total=150, generated_at="2026-12-22 09:30",
                                       signals={"600001": self.sig(price=19.5)})
        self.assertIn("在买点区内", text)
        self.assertIn("触发价 19.06", text)
        self.assertIn("止损 18.45", text)

    def test_above_breakout_says_do_not_chase(self):
        text = notify.format_autoscore([self.row()], total=150, generated_at="2026-12-22 09:30",
                                       signals={"600001": self.sig(price=21.5)})
        self.assertIn("已过突破位", text)
        self.assertIn("暂不挂买入单", text)

    def test_no_signal_says_observe_only(self):
        text = notify.format_autoscore([self.row()], total=150, generated_at="2026-12-22 09:30")
        self.assertIn("当前无结构买点", text)

    def test_pending_count_is_announced_not_recommended(self):
        text = notify.format_autoscore([self.row()], total=150, generated_at="2026-12-22 09:30",
                                       pending_count=2)
        self.assertIn("2 只结构待确认", text)

    def test_sig_only_section(self):
        text = notify.format_autoscore([self.row()], total=150, generated_at="2026-12-22 09:30",
                                       sig_only=[{"sig": self.sig(), "total": 52.3,
                                                  "why": "总分 52.3 < 70"}])
        self.assertIn("没进评分榜", text)
        self.assertIn("总分 52.3 < 70", text)


if __name__ == "__main__":
    unittest.main()
