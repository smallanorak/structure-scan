# -*- coding: utf-8 -*-
"""P1 五条口径的单测（2026-12-22）：

5. 估值只有价格分位时不得单独撑核心档
6. 观察区转正/失效的跨日对比
7. 连续空仓天数
8. 组合层最小约束（只数 / 同行业）
9. 位置闸：风格无数据要显式移除；拥挤度加绝对阈值
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))));

import autoscore
import board
import holding
import scorecard

ALL5 = {"policy": 4, "demand": 4, "supply": 4, "moat": 4, "quality": 4,
        "valuation": 4, "return": 4, "society": 4, "catalyst": 4}


class TestCoreDowngrade(unittest.TestCase):
    """P1-5：位置指标不能当估值，价格分位撑不住核心档。"""

    def test_price_basis_cannot_be_core(self):
        r = scorecard.judge(dict(ALL5), thesis_ok=True, confidence_level="A",
                            core_downgrade="估值只有价格分位")
        self.assertEqual(r["tier"], "candidate")
        self.assertIn("价格分位", r["core_downgraded"])
        self.assertTrue(any("降为候选" in x for x in r["reasons"]))

    def test_peer_basis_still_core(self):
        r = scorecard.judge(dict(ALL5), thesis_ok=True, confidence_level="A", core_downgrade=None)
        self.assertEqual(r["tier"], "core")
        self.assertIsNone(r["core_downgraded"])

    def test_does_not_upgrade_rejected(self):
        weak = dict(ALL5, quality=2)
        r = scorecard.judge(weak, thesis_ok=True, confidence_level="A", core_downgrade="x")
        self.assertEqual(r["tier"], "")
        self.assertIsNone(r["core_downgraded"])     # 没过闸的票不写"降档"


class TestPositionGate(unittest.TestCase):
    """P1-9：style=None 时位置闸只由拥挤度决定，且文案要说明风格未启用。"""

    def test_style_none_is_explicit(self):
        r = scorecard.judge(dict(ALL5), crowd="mid", style=None, thesis_ok=True,
                            confidence_level="A")
        pos = next(g for g in r["gates"] if g["key"] == "pos")
        self.assertIn("风格乘数未启用", pos["name"])
        self.assertEqual(r["pos_mult"], 1.0)

    def test_style_neutral_keeps_old_text(self):
        r = scorecard.compute(dict(ALL5), crowd="mid", style="neutral")
        pos = next(g for g in r["gates"] if g["key"] == "pos")
        self.assertIn("两乘数", pos["name"])

    def test_crowd_absolute_threshold(self):
        # 换手 21% 直接判拥挤，不必等分位（池内只有 150 只，分位会漂）
        self.assertEqual(autoscore.crowd_of({"turnover": 21.0}, [1, 2, 3, 40, 50]), "high")
        self.assertEqual(autoscore.crowd_of({"turnover": 5.0}, [1, 2, 3, 4, 5, 50]), "mid")


class TestDailyStats(unittest.TestCase):
    """P1-6 / P1-7：跨日留痕。"""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self._orig = board.OUT
        board.OUT = self.d

    def tearDown(self):
        board.OUT = self._orig

    def _b(self, date, exec_n=0, pending=None, signals=None):
        return {"date": date, "generated_at": date + " 18:00", "pool_total": 150,
                "picks": [], "signals": [{"code": c, "name": n} for c, n in (signals or [])],
                "pending": [{"code": c, "name": n} for c, n in (pending or [])],
                "cross": {"exec": ["%06d" % i for i in range(exec_n)]}}

    def test_record_and_prev(self):
        board.record_stats(self._b("2026-12-21", pending=[("600256", "广汇能源")]))
        board.record_stats(self._b("2026-12-22"))
        day, prev = board.prev_record("2026-12-22")
        self.assertEqual(day, "2026-12-21")
        self.assertEqual(prev["pending_codes"], {"600256": "广汇能源"})

    def test_promoted_and_dropped(self):
        board.record_stats(self._b("2026-12-21", pending=[("600256", "广汇能源"),
                                                          ("603011", "合锻智能")]))
        today = self._b("2026-12-22", signals=[("600256", "广汇能源")],
                        pending=[("600123", "兰花科创")])
        promoted, dropped, day = board.pending_changes(today)
        self.assertEqual(day, "2026-12-21")
        self.assertEqual([c for c, _ in promoted], ["600256"])
        self.assertEqual([c for c, _ in dropped], ["603011"])

    def test_no_prev_is_silent(self):
        promoted, dropped, day = board.pending_changes(self._b("2026-12-22"))
        self.assertEqual((promoted, dropped, day), ([], [], None))

    def test_exec_drought(self):
        for d in ("2026-12-17", "2026-12-18", "2026-12-19", "2026-12-20"):
            board.record_stats(self._b(d))
        board.record_stats(self._b("2026-12-21", exec_n=2))
        self.assertEqual(board.exec_drought(), 0)
        board.record_stats(self._b("2026-12-22"))
        self.assertEqual(board.exec_drought(), 1)

    def test_save_records_stats(self):
        b = self._b("2026-12-22", exec_n=1)
        b.update({"score_generated_at": None, "data_generated_at": None})
        import board as bm
        orig = bm.render_md
        bm.render_md = lambda x: "# t"
        try:
            r = board.save(b)
        finally:
            bm.render_md = orig
        # 归档必须落在临时目录里：2026-12-22 审核发现这条测试曾把生产
        # out/boards/board_YYYY-MM-DD.md 覆盖成 "# t"（BOARDS 是模块常量，patch OUT 不生效）
        self.assertTrue(r["path"].startswith(self.d), f"写到了生产目录：{r['path']}")
        self.assertEqual(board.load_stats()["2026-12-22"]["exec"], 1)


def item(code, action="hold", pnl=3.0):
    return {"code": code, "name": code, "action": action, "action_label": "持有",
            "pnl_pct": pnl, "price": 10.0, "cost": 9.7, "levels": []}


class TestPortfolioLimits(unittest.TestCase):
    """P1-8：没有股数，只能按只数 / 同行业只数约束 —— 但必须真的报警。"""

    def test_industry_over_limit(self):
        items = [item("600601"), item("002517"), item("600176")]
        s = holding.summary(items, industry_of={"600601": "元件", "002517": "游戏Ⅱ",
                                                "600176": "元件"}, max_per_industry=1)
        self.assertEqual(len(s["industry_conc"]), 1)
        self.assertEqual(s["industry_conc"][0]["industry"], "元件")
        self.assertTrue(any("超过同行业" in w for w in s["warns"]))

    def test_too_many_holdings(self):
        items = [item("%06d" % i) for i in range(9)]
        s = holding.summary(items, industry_of={}, max_holdings=8)
        self.assertTrue(any("只数上限" in w for w in s["warns"]))
        self.assertEqual(s["industry_unknown"], 9)   # 不猜行业

    def test_within_limits_is_quiet(self):
        items = [item("600601"), item("002517")]
        s = holding.summary(items, industry_of={"600601": "元件", "002517": "游戏Ⅱ"})
        self.assertEqual(s["warns"], [])


if __name__ == "__main__":
    unittest.main()
