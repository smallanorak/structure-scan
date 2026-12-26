# -*- coding: utf-8 -*-
"""持仓建议的池子口径测试：池外持仓「只减不加」。

守的是一个很容易出人命的边界：压"加仓"可以，**不能顺手压掉"减仓/离场"**。
风控动作被选池口径挡住，等于在最需要走的时候说"持有"。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import holding


def res(price=10.0, week=None, day=None, month=None):
    """默认给一根"周线三买、现价在买点带内"的结构 —— 否则基线动作就是 wait，测不出压制。"""
    return {"code": "600000", "name": "浦发银行", "price": price, "pct": 0.5,
            "levels": {"day": day or {}, "week": buy_week() if week is None else week,
                       "month": month or {}}}


def buy_week(stop=8.0, target=14.0, buy_high=10.2):
    """周线三买且现价在买点带内 → 正常会给"可加仓"。"""
    return {"type": "三买", "stop": stop, "target": target,
            "buy_high": buy_high, "buy_low": 9.6, "pending": False, "score": 70}


ST = {"tag": "held", "buy_price": 9.5, "buy_date": "2026-10-01"}


class TestOnlyReduce(unittest.TestCase):
    def test_outside_pool_downgrades_add(self):
        out = holding.advise(res(), ST, pool={"active": True, "in_pool": False})
        self.assertEqual(out["action"], "hold", "池外不能给加仓")
        self.assertEqual(out["restricted"], "only_reduce")
        self.assertIn("只减不加", out["headline"])
        self.assertTrue(any("只减不加" in r for r in out["reasons"]))

    def test_inside_pool_keeps_add(self):
        out = holding.advise(res(), ST, pool={"active": True, "in_pool": True, "tier": "core"})
        self.assertEqual(out["action"], "add")
        self.assertEqual(out["restricted"], "")

    def test_pool_off_does_not_restrict(self):
        out = holding.advise(res(), ST, pool={"active": False, "in_pool": False})
        self.assertEqual(out["action"], "add", "池子没启用时不该压任何动作")
        self.assertEqual(out["restricted"], "")

    def test_outside_pool_still_exits_on_stop(self):
        out = holding.advise(res(price=7.5), ST, pool={"active": True, "in_pool": False})
        self.assertEqual(out["action"], "exit", "风控动作不能被池子口径挡住")

    def test_outside_pool_still_trims_on_target(self):
        out = holding.advise(res(price=15.0), ST, pool={"active": True, "in_pool": False})
        self.assertEqual(out["action"], "trim")

    def test_outside_pool_still_trims_on_weak_structure(self):
        weak = {"type": "三卖", "sell": {"reason": "跌破中枢下沿"}, "stop": 8.0}
        out = holding.advise(res(month=weak), ST,
                            pool={"active": True, "in_pool": False})
        self.assertIn(out["action"], ("trim", "exit"))


class TestFormatMark(unittest.TestCase):
    def test_text_marks_restricted(self):
        out = holding.advise(res(), ST, pool={"active": True, "in_pool": False})
        text = holding.format_text([out])
        self.assertIn("池外·只减不加", text)
        self.assertIn("不构成投资建议", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
