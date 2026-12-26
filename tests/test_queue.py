# -*- coding: utf-8 -*-
"""打分队列的排序规则测试（A）。

队列只是"先打哪只"的顺序，不是选股结论。所以这里只守两件事：
1. 已评/已移出/非主板的票不能混进队列；
2. 价格带不能扎堆 —— 否则打完 25 只全在同一价位段，样本没法用。
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import data
import pool


def item(code, name="某票", status="active", base=None, tier="candidate"):
    return {"code": code, "name": name, "status": status, "base": base,
            "tier": tier, "dims": None, "thesis": None}


def fake_quotes(prices, amounts):
    def _f(syms, batch=60):
        out = {}
        for s in syms:
            code = s[2:]
            if code in prices:
                out[s] = {"code": code, "price": prices[code],
                          "amount": amounts.get(code, 0), "pct": 1.0}
        return out
    return _f


class TestQueue(unittest.TestCase):
    def run_queue(self, doc, prices, amounts, **kw):
        with mock.patch.object(data, "fetch_quotes", fake_quotes(prices, amounts)):
            return pool.queue(doc, **kw)

    def test_skips_scored_and_out(self):
        doc = {"items": [item("600000", base=72), item("600001", status="out"),
                         item("600002"), item("300750")]}   # 300750 创业板
        prices = {"600000": 10.0, "600001": 10.0, "600002": 9.0, "300750": 20.0}
        amounts = {"600000": 9e8, "600001": 8e8, "600002": 1e8, "300750": 9e8}
        res = self.run_queue(doc, prices, amounts, n=10)
        self.assertEqual([x["code"] for x in res["items"]], ["600002"])

    def test_band_cap_is_soft(self):
        """只有一条价格带时仍要填满队列（宁可集中，也不能给空队列）；有别的带时才让位。"""
        doc = {"items": [item(f"60000{i}") for i in range(8)]}
        prices = {f"60000{i}": 15.0 for i in range(8)}
        amounts = {f"60000{i}": 1e8 * (8 - i) for i in range(8)}
        res = self.run_queue(doc, prices, amounts, n=10)
        self.assertEqual(len(res["items"]), 8)

    def test_fills_from_other_bands(self):
        doc = {"items": [item(f"60000{i}") for i in range(8)]}
        prices = {f"60000{i}": (15.0 if i < 6 else 4.0) for i in range(8)}
        amounts = {f"60000{i}": 1e8 * (8 - i) for i in range(8)}
        res = self.run_queue(doc, prices, amounts, n=10)
        bands = {round(x["price"]) for x in res["items"]}
        self.assertTrue(len(res["items"]) >= 6)
        self.assertIn(4, bands, "低价带必须补进来，不能全给 10–20 元")

    def test_respects_n(self):
        doc = {"items": [item(f"6000{i:02d}") for i in range(40)]}
        prices = {f"6000{i:02d}": 5.0 + i * 0.5 for i in range(40)}
        amounts = {f"6000{i:02d}": 1e8 * (40 - i) for i in range(40)}
        res = self.run_queue(doc, prices, amounts, n=25)
        self.assertEqual(len(res["items"]), 25)

    def test_empty_when_all_scored(self):
        doc = {"items": [item("600000", base=72)]}
        res = self.run_queue(doc, {"600000": 10.0}, {"600000": 1e8})
        self.assertEqual(res["items"], [])
        self.assertIn("没有未评分", res["note"])

    def test_quotes_failure_still_returns(self):
        doc = {"items": [item("600000"), item("600001")]}
        with mock.patch.object(data, "fetch_quotes",
                               side_effect=RuntimeError("行情源 501")):
            res = pool.queue(doc, n=10)
        self.assertEqual(len(res["items"]), 2, "行情挂了也要给顺序（按代码），别整块空")


if __name__ == "__main__":
    unittest.main(verbosity=2)
