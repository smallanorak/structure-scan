# -*- coding: utf-8 -*-
"""P2 四条的口径测试。

守四件事：
1. 趋势视图把「可执行天数」和「复盘质量」分开算，缺哪份数据都不许瞎补；
2. 归因基准按市值分档：拿上证去比小盘票会系统性低估超额；
3. 没有市值时不许假装分了档，note 必须写明"按上证算"；
4. 决策总表每类字段都标了取数时刻，不能让人把不同时点当同一份快照。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import attribution as att
import board as board_mod
import review as review_mod


def bars(dates, closes):
    return [{"d": d, "c": c} for d, c in zip(dates, closes)]


DAYS = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07",
        "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-14"]
STOCK = bars(DAYS, [10, 10.2, 10.4, 10.6, 11.0, 11.5, 12.0, 11.8, 12.2, 12.5])
BENCH = bars(DAYS, [3000, 3010, 3020, 3030, 3050, 3060, 3070, 3080, 3090, 3100])


class TestBenchBucket(unittest.TestCase):
    def test_large_cap_uses_sse(self):
        sym, name, cap = att.bench_for(1200)
        self.assertEqual(sym, "sh000001")
        self.assertEqual(cap, 1200.0)

    def test_mid_cap_uses_csi500(self):
        self.assertEqual(att.bench_for(200)[0], "sh000905")
        self.assertEqual(att.bench_for(500)[0], "sh000001")   # 500 亿算大盘，边界归上档
        self.assertEqual(att.bench_for(100)[0], "sh000905")   # 100 亿算中盘

    def test_small_cap_uses_csi1000(self):
        self.assertEqual(att.bench_for(99.9)[0], "sh000852")
        self.assertEqual(att.bench_for(20)[0], "sh000852")

    def test_unknown_cap_falls_back_but_says_so(self):
        sym, _, cap = att.bench_for(None)
        self.assertEqual(sym, "sh000001")
        self.assertIsNone(cap, "市值未知必须显式返回 None，不能编一个数")

    def test_note_names_the_bench(self):
        r = att.compute({"code": "600000", "level": "day", "bar_date": "2026-12-01", "type": "三买"},
                        5, bars=STOCK, bench=BENCH, cap=200)
        self.assertIn("中证500", r["note"])
        self.assertIn("sh000905", r["note"])
        self.assertNotIn("未取到市值", r["note"])

    def test_note_warns_when_cap_missing(self):
        r = att.compute({"code": "600000", "level": "day", "bar_date": "2026-12-01", "type": "三买"},
                        5, bars=STOCK, bench=BENCH)
        self.assertIn("未取到市值", r["note"])

    def test_caps_from_universe(self):
        tmp = tempfile.mkdtemp()
        old = att.BASE
        try:
            att.BASE = tmp
            with open(os.path.join(tmp, "universe.json"), "w", encoding="utf-8") as fp:
                json.dump({"items": [{"code": "600000", "total_cap": 210.5},
                                     {"code": "600001"}]}, fp)
            caps = att._caps()
            self.assertEqual(caps.get("600000"), 210.5)
            self.assertNotIn("600001", caps, "没有市值的票不许塞个 0 进去")
        finally:
            att.BASE = old
            shutil.rmtree(tmp, ignore_errors=True)


class TestTrend(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_out, self.old_rev = board_mod.OUT, review_mod.REV
        board_mod.OUT = self.tmp
        review_mod.REV = self.tmp

    def tearDown(self):
        board_mod.OUT, review_mod.REV = self.old_out, self.old_rev
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, doc):
        with open(os.path.join(self.tmp, name), "w", encoding="utf-8") as fp:
            json.dump(doc, fp, ensure_ascii=False)

    def test_merges_stats_and_history(self):
        self.write("daily_stats.json", {
            "2026-12-18": {"exec": 2, "picks": 3, "signals": 4, "pending": 1},
            "2026-12-19": {"exec": 0, "picks": 2, "signals": 0, "pending": 2},
            "2026-12-22": {"exec": 1, "picks": 4, "signals": 2, "pending": 2},
        })
        self.write("history.json", [
            {"date": "2026-12-19", "summary": {"hit_rate": 60.0, "avg_dev": 22.0, "good": 3, "bad": 2}},
            {"date": "2026-12-22", "summary": {"hit_rate": 80.0, "avg_dev": 10.0, "good": 4, "bad": 1}},
        ])
        tr = review_mod.trend(20)
        self.assertEqual(tr["n_days"], 3)
        self.assertEqual(tr["exec_days"], 2, "只有 12-18 和 12-22 有可执行")
        self.assertEqual(tr["exec_total"], 3)
        self.assertEqual(tr["picks_total"], 9)
        self.assertEqual(tr["reviewed_days"], 2)
        self.assertEqual(tr["hit_rate_avg"], 70.0)
        self.assertEqual(tr["avg_dev_avg"], 16.0)
        self.assertEqual([r["date"] for r in tr["rows"]],
                         ["2026-12-18", "2026-12-19", "2026-12-22"])

    def test_stats_only_is_not_failure(self):
        self.write("daily_stats.json", {"2026-12-22": {"exec": 0, "picks": 4,
                                                       "signals": 2, "pending": 2}})
        tr = review_mod.trend(20)
        self.assertEqual(tr["reviewed_days"], 0)
        self.assertIsNone(tr["hit_rate_avg"], "没有复盘日就返回 None，不许填 0 当成 0% 命中")

    def test_window_trims_old_days(self):
        self.write("daily_stats.json", {f"2026-11-{d:02d}": {"exec": d % 2 == 0, "picks": 1,
                                                            "signals": 0, "pending": 0}
                                        for d in range(1, 26)})
        tr = review_mod.trend(20)
        self.assertEqual(tr["n_days"], 20, "只取最近 20 个记录日")

    def test_date_formats_are_normalized(self):
        # 真实现场：daily_stats 写 "2026-12-22"，history.json 写 "20261222"。
        # 不归一 → 同一交易日出现两行，可执行天数直接算错。
        self.write("daily_stats.json", {"2026-12-22": {"exec": 1, "picks": 4,
                                                       "signals": 2, "pending": 2}})
        self.write("history.json", [{"date": "20261222",
                                    "summary": {"hit_rate": 50.0, "avg_dev": 30.0,
                                                "good": 1, "bad": 1}}])
        tr = review_mod.trend(20)
        self.assertEqual(tr["n_days"], 1, "同一个交易日只能有一行")
        self.assertEqual(tr["exec_days"], 1)
        self.assertEqual(tr["hit_rate_avg"], 50.0, "两种格式必须并到同一行")

    def test_empty_everything(self):
        tr = review_mod.trend(20)
        self.assertEqual(tr["n_days"], 0)
        self.assertEqual(tr["exec_total"], 0)


class TestVisibleRules(unittest.TestCase):
    def test_dead_key_is_hidden(self):
        cur = {"rules": [
            {"id": "raise_min_score", "type": "config", "key": "min_score", "value": 62, "title": "提高入选分数线"},
            {"id": "raise_cand_base", "type": "config", "key": "cand_base", "value": 72, "title": "候选线抬到 72"},
            {"id": "widen_buyzone", "type": "note", "title": "买点区放宽"},
        ]}
        vis = review_mod.visible_rules(cur)
        ids = [r["id"] for r in vis]
        self.assertNotIn("raise_min_score", ids, "写 min_score 的旧规则是死键，不能露脸")
        self.assertIn("raise_cand_base", ids)
        self.assertIn("widen_buyzone", ids)

    def test_superseded_hidden(self):
        cur = {"rules": [{"id": "old", "type": "note", "title": "旧建议", "status": "superseded"}]}
        self.assertEqual(review_mod.visible_rules(cur), [])


class TestBoardFieldTime(unittest.TestCase):
    def test_fields_carry_their_own_timestamp(self):
        b = {"date": "2026-12-22", "generated_at": "2026-12-22 15:06:00",
             "score_generated_at": "2026-12-22 08:52:00",
             "data_generated_at": "2026-12-22 11:31:00",
             "pool_total": 150, "picks": [], "signals": [], "pending": [],
             "cross": {"both": [], "score_only": [], "signal_only": [], "exec": []}}
        md = board_mod.render_md(b)
        self.assertIn("数据时点", md)
        self.assertIn("2026-12-22 08:52:00", md)
        self.assertIn("2026-12-22 11:31:00", md)
        self.assertIn("评分时点", md)
        self.assertIn("结构时点", md)
        self.assertNotIn("两个数是不同时点", md, "旧的一句话说明已被逐字段表取代")


if __name__ == "__main__":
    unittest.main()
