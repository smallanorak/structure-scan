# -*- coding: utf-8 -*-
"""闸线敏感性与瓶颈统计（2026-12-22 审核 P2-3）。

只测纯函数：给一组人造 rows，验证"挪总分闸 / 挪候选底分"的计数口径正确，
以及 fails 统计能指出真正卡人的那条闸。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import autoscore


def row(base, total, must_ok=True, pos_ok=True, conf_ok=True,
        total_ok=None, base_ok=True):
    if total_ok is None:
        total_ok = total >= 70
    return {
        "base": base, "total": total,
        "gates": [
            {"key": "must", "ok": must_ok},
            {"key": "base", "ok": base_ok},
            {"key": "total", "ok": total_ok},
            {"key": "pos", "ok": pos_ok},
            {"key": "conf", "ok": conf_ok},
        ],
    }


class TestSensitivity(unittest.TestCase):
    def test_by_total_ignores_the_total_gate_itself(self):
        rows = [row(72, 74), row(72, 68), row(72, 60)]
        s = autoscore._sensitivity(rows, 70, 70)
        by_total = {d["total_min"]: d["picks"] for d in s["by_total"]}
        self.assertEqual(by_total[70], 1)
        self.assertEqual(by_total[65], 2)
        self.assertEqual(by_total[60], 3)

    def test_by_base_moves_only_the_candidate_floor(self):
        rows = [row(72, 74), row(66, 74), row(60, 74)]
        s = autoscore._sensitivity(rows, 70, 70)
        by_base = {d["cand_base"]: d["picks"] for d in s["by_base"]}
        self.assertEqual(by_base[70], 1)
        self.assertEqual(by_base[65], 2)
        self.assertEqual(by_base[60], 3)

    def test_other_gates_still_block(self):
        rows = [row(72, 74, must_ok=False), row(72, 74, pos_ok=False),
                row(72, 74, conf_ok=False)]
        s = autoscore._sensitivity(rows, 70, 70)
        self.assertEqual(s["by_total"][0]["picks"], 0, "三维/位置/确定性闸不能被放宽")

    def test_fails_counts_each_gate(self):
        rows = [row(72, 74), row(72, 68), row(50, 74, must_ok=False)]
        s = autoscore._sensitivity(rows, 70, 70)
        self.assertEqual(s["n"], 3)
        self.assertEqual(s["fails"]["total"], 1)
        self.assertEqual(s["fails"]["must"], 1)
        self.assertEqual(s["fails"]["pos"], 0)


if __name__ == "__main__":
    unittest.main()
