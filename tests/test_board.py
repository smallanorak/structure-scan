# -*- coding: utf-8 -*-
"""每日决策总表：评分入选 × 结构买点的归并（2026-12-22 加）。

守三件事：
1. 两套口径不重叠时**要说得出来**（今日实测入选 4 只全无买点）
2. 待确认（pending）单列，不算可执行
3. 现价在买点区之上/之下/中间，给出的"该怎么办"必须不同
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import board


def sig_line(price=19.5, pending=None, code="600001", name="乙", lv="day"):
    return {"code": code, "name": name, "type": "三买", "_lv": lv, "pending": pending,
            "price": price, "buy_low": 19.06, "buy_high": 20.53,
            "stop": 18.45, "target": 22.26}


class TestPriceState(unittest.TestCase):
    def test_above_breakout(self):
        st, act = board.price_state(sig_line(price=21.0))
        self.assertEqual(st, "已过突破位")
        self.assertIn("不追", act)

    def test_below_buy_low(self):
        st, act = board.price_state(sig_line(price=18.80))
        self.assertEqual(st, "未到买点")
        self.assertIn("等回抽", act)

    def test_inside_zone(self):
        st, act = board.price_state(sig_line(price=19.50))
        self.assertEqual(st, "在买点区内")
        self.assertIn("可挂", act)


class TestSignalIndex(unittest.TestCase):
    def test_shortest_level_wins(self):
        payload = {"levels": {
            "week": {"rows": [sig_line(lv="week", code="600002", name="丙")]},
            "day": {"rows": [sig_line(lv="day", code="600002", name="丙")]},
        }}
        idx = board.signal_index(payload)
        self.assertEqual(idx["600002"]["_lv"], "day")     # 日线优先，短线更能马上执行


class TestBuildCross(unittest.TestCase):
    """不碰真实 out/：把 build 依赖的两个文件替换成临时内容。"""

    def setUp(self):
        import tempfile
        self.d = tempfile.mkdtemp()
        self._orig = (board.OUT,)
        board.OUT = self.d

    def tearDown(self):
        board.OUT = self._orig[0]

    def _write(self, name, obj):
        import json
        with open(os.path.join(self.d, name), "w", encoding="utf-8") as fp:
            json.dump(obj, fp, ensure_ascii=False)

    def test_both_and_score_only_are_separated(self):
        self._write("autoscore.json", {"generated_at": "2026-12-22 09:30", "rows": [
            {"code": "600001", "name": "乙", "tier": "core", "total": 88.0, "base": 80.0,
             "confidence": "A", "industry": "测试"},
            {"code": "600003", "name": "丁", "tier": "candidate", "total": 75.0, "base": 71.0,
             "confidence": "A", "industry": "测试"},
            {"code": "600009", "name": "庚", "tier": "", "total": 60.0, "base": 60.0},
        ]})
        self._write("data.json", {"generated_at": "2026-12-22 09:35", "levels": {
            "day": {"rows": [sig_line(code="600001", name="乙")]}}})
        b = board.build("2026-12-22")
        self.assertEqual(len(b["picks"]), 2)
        self.assertEqual(b["cross"]["both"], ["600001"])
        self.assertEqual(b["cross"]["score_only"], ["600003"])
        md = board.render_md(b)
        self.assertIn("恺" if "恺" in md else "乙", md)
        self.assertIn("只观察，不挂单", md)

    def test_pending_listed_separately(self):
        self._write("autoscore.json", {"rows": []})
        self._write("data.json", {"levels": {"day": {"rows": [
            sig_line(code="600005", name="戊", pending=True)]}}})
        b = board.build("2026-12-22")
        self.assertEqual(len(b["signals"]), 0)          # 待确认不算正式信号
        self.assertEqual(len(b["pending"]), 1)
        md = board.render_md(b)
        self.assertIn("结构未确认", md)
        self.assertIn("600005", md)

    def test_empty_day_text(self):
        self._write("autoscore.json", {"rows": []})
        self._write("data.json", {"levels": {}})
        md = board.render_md(board.build("2026-12-22"))
        self.assertIn("没有票过全部五道闸", md)
        self.assertIn("今天没有正式结构买点", md)


if __name__ == "__main__":
    unittest.main()
