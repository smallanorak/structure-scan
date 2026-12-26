# -*- coding: utf-8 -*-
"""P0-1：唯一判定 verdict（可执行 / 只观察 / 不可买）。

守的是一条产品口径：**"能不能下单"只由这一列回答**，
分数只决定"值不值得买"，级别决定"日线永不开仓"，价位决定"追不追、破没破"。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import board


def sig(price=19.5, pending=None, lv="week", stop=18.45):
    return {"code": "600001", "name": "乙", "type": "三买", "_lv": lv, "pending": pending,
            "price": price, "buy_low": 19.06, "buy_high": 20.53,
            "stop": stop, "target": 22.26}


class TestVerdict(unittest.TestCase):
    def _v(self, tier="candidate", price=19.5, pending=None, lv="week", stop=18.45, has_sig=True):
        s = sig(price=price, pending=pending, lv=lv, stop=stop) if has_sig else None
        state, _ = board.price_state(s) if s else ("无结构买点", "")
        return board.verdict_of(tier, s, state)

    def test_exec_when_everything_aligns(self):
        self.assertEqual(self._v(), "exec")

    def test_exec_also_when_waiting_for_pullback(self):
        # "未到买点"仍可执行：条件单就是挂在那里等回抽
        self.assertEqual(self._v(price=18.80), "exec")

    def test_day_level_never_exec(self):
        self.assertEqual(self._v(lv="day"), "watch")

    def test_pending_never_exec(self):
        self.assertEqual(self._v(pending=True), "watch")

    def test_chasing_above_breakout_is_blocked(self):
        self.assertEqual(self._v(price=21.0), "blocked")

    def test_below_stop_is_blocked(self):
        self.assertEqual(self._v(price=18.0), "blocked")

    def test_pick_without_signal_is_watch(self):
        self.assertEqual(self._v(has_sig=False), "watch")

    def test_nothing_is_blocked(self):
        self.assertEqual(self._v(tier="", has_sig=False), "blocked")

    def test_signal_without_tier_is_watch_not_exec(self):
        # 有买点但没过评分闸：可做，但不能算"系统认为可执行"
        self.assertEqual(self._v(tier=""), "watch")


class TestCrossExec(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.d = tempfile.mkdtemp()
        self._orig = board.OUT
        board.OUT = self.d

    def tearDown(self):
        board.OUT = self._orig

    def _write(self, name, obj):
        import json
        with open(os.path.join(self.d, name), "w", encoding="utf-8") as fp:
            json.dump(obj, fp, ensure_ascii=False)

    def test_exec_list_and_md_line(self):
        self._write("autoscore.json", {"rows": [
            {"code": "600001", "name": "乙", "tier": "core", "total": 88.0, "base": 80.0,
             "confidence": "A", "industry": "测试"},
        ]})
        self._write("data.json", {"levels": {"week": {"rows": [sig()]}}})
        b = board.build("2026-12-22")
        self.assertEqual(b["cross"]["exec"], ["600001"])
        md = board.render_md(b)
        self.assertIn("今日可执行 1 只", md)
        self.assertIn("可执行", md)

    def test_zero_exec_text(self):
        self._write("autoscore.json", {"rows": [
            {"code": "600001", "name": "乙", "tier": "core", "total": 88.0, "base": 80.0,
             "confidence": "A", "industry": "测试"},
        ]})
        self._write("data.json", {"levels": {}})
        b = board.build("2026-12-22")
        self.assertEqual(b["cross"]["exec"], [])
        md = board.render_md(b)
        self.assertIn("今日可执行 0 只", md)
        self.assertIn("可执行 0 只", md)


if __name__ == "__main__":
    unittest.main()
