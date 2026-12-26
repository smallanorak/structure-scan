# -*- coding: utf-8 -*-
"""投机池口径测试。

守五件事：
1. 涨停价按四舍五入到分算（3.33 → 3.66，不是 3.63）；
2. 连板数只在"连续出现在涨停名单"时累加，缺日就停（低估而不是乱推）；
3. 候选的止损不许因为涨停日最低价离得远就放宽到 -12%；
4. 情绪温度里"昨日涨停今日均涨"缺失时返回 None，不填 0；
5. 前向跟踪：触过止损一律记亏。
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import hot


def bars(rows):
    return [{"d": d, "o": o, "c": c, "h": h, "l": l, "v": v} for d, o, c, h, l, v in rows]


class TestLimitPrice(unittest.TestCase):
    def test_round_to_cent(self):
        up, down = hot.limit_prices(10.0)
        self.assertEqual((up, down), (11.0, 9.0))

    def test_rounding_not_truncation(self):
        up, _ = hot.limit_prices(3.33)          # 3.663 → 3.66
        self.assertEqual(up, 3.66)
        up2, _ = hot.limit_prices(3.35)         # 3.685 → 3.69（四舍五入，不是 3.68）
        self.assertEqual(up2, 3.69)

    def test_bad_prev(self):
        self.assertEqual(hot.limit_prices(0), (None, None))
        self.assertEqual(hot.limit_prices(None), (None, None))


class TestStreak(unittest.TestCase):
    def make(self, mapping):
        return {d: {"limit_up": codes} for d, codes in mapping.items()}

    def test_first_board(self):
        days = self.make({"2026-12-22": ["600000"]})
        self.assertEqual(hot.streak_of("600000", days, "2026-12-22"), 1)

    def test_three_boards(self):
        days = self.make({"2026-12-18": ["600000"], "2026-12-19": ["600000"],
                          "2026-12-22": ["600000"]})
        self.assertEqual(hot.streak_of("600000", days, "2026-12-22"), 3)

    def test_gap_stops_count(self):
        days = self.make({"2026-12-18": ["600000"], "2026-12-19": [],
                          "2026-12-22": ["600000"]})
        self.assertEqual(hot.streak_of("600000", days, "2026-12-22"), 1,
                         "中间断板就不能算连板")

    def test_missing_history_means_one(self):
        days = self.make({"2026-12-22": ["600000"]})
        self.assertEqual(hot.streak_of("000001", days, "2026-12-22"), 0)


class TestShape(unittest.TestCase):
    def test_amp60(self):
        # 61 根：最后一根是涨停日（不参与振幅），前面最低 8、最高 10 → 25%
        rows = [("2026-01-01", 9, 9, 10, 8, 1000) for _ in range(60)]
        rows.append(("2026-12-22", 9, 9.9, 9.9, 9.5, 3000))
        self.assertEqual(hot.amp60(bars(rows)), 25.0)

    def test_amp60_too_short(self):
        self.assertIsNone(hot.amp60(bars([("2026-01-01", 9, 9, 10, 8, 1000)] * 10)))

    def test_vol_ratio(self):
        rows = [("2026-01-01", 9, 9, 9, 9, 100) for _ in range(6)]
        rows.append(("2026-12-22", 9, 9.9, 9.9, 9, 250))
        self.assertEqual(hot.vol_ratio(bars(rows)), 2.5)


class TestCandidates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old_hot, self.old_base = hot.HOT, hot.BASE
        hot.HOT = self.tmp
        hot.BASE = self.tmp
        # 池内行业表（题材复盘用）
        with open(os.path.join(self.tmp, "universe.json"), "w", encoding="utf-8") as fp:
            fp.write('{"items":[{"code":"600000","industry":"银行"}]}')

    def tearDown(self):
        hot.HOT, hot.BASE = self.old_hot, self.old_base
        shutil.rmtree(self.tmp, ignore_errors=True)

    def up(self, **kw):
        base = {"code": "600000", "name": "浦发银行", "price": 10.0, "open": 9.3,
                "low": 9.2, "pct": 10.0, "turnover": 8.0, "amount": 5e8,
                "float_cap": 80.0, "seal": 3e7}
        base.update(kw)
        return base

    def fake_kline(self, *a, **kw):
        rows = [("2026-01-01", 9, 9, 9.2, 8.8, 1000) for _ in range(60)]
        rows.append((hot._today(), 9.3, 10.0, 10.0, 9.2, 3000))
        return bars(rows)

    def test_pass_and_levels(self):
        with mock.patch("data.load_universe", return_value=[{"code": "600000", "sym": "sh600000"}]), \
             mock.patch("data.fetch_kline", side_effect=self.fake_kline):
            rows, rej = hot.candidates([self.up()], {"600000": 1})
        self.assertEqual(len(rows), 1)
        r = rows[0]
        mid = (9.3 + 10.0) / 2
        self.assertAlmostEqual(r["buy_high"], round(mid * 0.97, 2))
        self.assertAlmostEqual(r["buy_low"], round(mid * 0.95, 2))
        self.assertEqual(r["thematic"], "银行", "池内票要能补上行业")
        self.assertEqual(rej, [])

    def test_stop_is_capped(self):
        # 涨停日最低价离实体很远（9.2 → 买区上沿 9.37），low*0.98 = 9.02 已经 -3.7%；
        # 构造一个更极端的：low 7.0，则 low*0.98=6.86 但上限是 buy_high*0.93
        with mock.patch("data.load_universe", return_value=[{"code": "600000", "sym": "sh600000"}]), \
             mock.patch("data.fetch_kline", side_effect=self.fake_kline):
            rows, _ = hot.candidates([self.up(low=7.0)], {"600000": 1})
        r = rows[0]
        self.assertAlmostEqual(r["stop"], round(r["buy_high"] * 0.93, 2),
                               msg="止损离买区上沿不许超过 -7%")

    def test_reject_reasons_are_written(self):
        with mock.patch("data.load_universe", return_value=[{"code": "600000", "sym": "sh600000"}]), \
             mock.patch("data.fetch_kline", side_effect=self.fake_kline):
            rows, rej = hot.candidates([self.up(turnover=30.0, amount=5e7)], {"600000": 1})
        self.assertEqual(rows, [])
        self.assertIn("换手", rej[0]["why"])
        self.assertIn("成交额", rej[0]["why"])

    def test_streak_gt_one_rejected(self):
        rows, rej = hot.candidates([self.up()], {"600000": 3})
        self.assertEqual(rows, [])
        self.assertIn("连板", rej[0]["why"])


class TestEmotion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = hot.HOT
        hot.HOT = self.tmp
        os.makedirs(self.tmp, exist_ok=True)
        with open(os.path.join(self.tmp, "limits.json"), "w", encoding="utf-8") as fp:
            fp.write('{"days":{"2026-12-19":{"limit_up":["600000","600001"]},'
                     '"2026-12-22":{"limit_up":["600000"],"limit_down":["600002"],'
                     '"stamp":"2026-12-22 15:12"}}}')

    def tearDown(self):
        hot.HOT = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_bands_and_advice(self):
        with mock.patch("hot._today", return_value="2026-12-22"), \
             mock.patch("data.load_universe", return_value=[]), \
             mock.patch("data.fetch_quotes", return_value={}):
            e = hot.emotion()
        self.assertEqual(e["limit_up_n"], 1)
        self.assertEqual(e["limit_down_n"], 1)
        self.assertEqual(e["max_streak"], 2, "600000 连续两天在名单里")
        self.assertIsNone(e["prev_avg_pct"], "取不到昨日表现就返回 None，不填 0")
        self.assertEqual(e["band"], "冰点")
        self.assertIn("冰点", e["advice"])

    def test_prev_avg_uses_yesterday_list(self):
        q = {"sh600000": {"pct": 3.0}, "sh600001": {"pct": -1.0}}
        with mock.patch("hot._today", return_value="2026-12-22"), \
             mock.patch("data.load_universe", return_value=[
                 {"code": "600000", "sym": "sh600000"}, {"code": "600001", "sym": "sh600001"}]), \
             mock.patch("data.fetch_quotes", return_value=q):
            e = hot.emotion()
        self.assertEqual(e["prev_avg_pct"], 1.0)
        self.assertEqual(e["prev_sample"], 2)


class TestBillboard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = hot.HOT
        hot.HOT = self.tmp

    def tearDown(self):
        hot.HOT = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_network_failure_is_soft(self):
        # 接口挂了不许把整轮扫描带崩：只写 error，返回空结构
        with mock.patch("urllib.request.urlopen", side_effect=OSError("boom")):
            b = hot.billboard("2026-12-22")
        self.assertIsNone(b["date"])
        self.assertEqual(b["n"], 0)
        self.assertIn("龙虎榜接口失败", b["error"])

    def test_empty_days_report_clearly(self):
        payload = b'{"success":false,"result":null}'

        class R:
            def read(self_inner):
                return payload

        with mock.patch("urllib.request.urlopen", return_value=R()):
            b = hot.billboard("2026-12-22")
        self.assertEqual(b["n"], 0)
        self.assertIn("没有龙虎榜数据", b["error"])


class TestTrack(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = hot.HOT
        hot.HOT = self.tmp

    def tearDown(self):
        hot.HOT = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_pick(self, date, pick):
        hot.save_picks([pick], date=date)

    def test_stop_hit_counts_as_loss(self):
        pick = {"code": "600000", "name": "浦发银行", "buy_low": 9.0, "buy_high": 9.2,
                "stop": 8.8, "target": 11.0}
        self.write_pick("2026-12-10", pick)
        k = bars([("2026-12-09", 9, 10, 10, 9.5, 1),
                  ("2026-12-10", 9, 10, 10.5, 9.8, 1),
                  ("2026-12-11", 9, 9.5, 9.6, 9.1, 1),     # 触及买区 9.2
                  ("2026-12-12", 9, 9.0, 9.1, 8.7, 1),     # 破止损 8.8
                  ("2026-12-15", 9, 9.0, 9.1, 8.9, 1),
                  ("2026-12-16", 9, 9.0, 9.1, 8.9, 1)])
        with mock.patch("data.fetch_kline", return_value=k):
            t = hot.track()
        self.assertEqual(t["closed_n"], 1)
        self.assertEqual(t["rows"][0]["result"], "止损")
        self.assertLess(t["rows"][0]["pnl"], 0)

    def test_not_triggered(self):
        pick = {"code": "600000", "name": "x", "buy_low": 8.0, "buy_high": 8.2,
                "stop": 7.5, "target": 11.0}
        self.write_pick("2026-12-10", pick)
        k = bars([("2026-12-10", 9, 10, 10, 9.8, 1)] + [("2026-12-11", 10, 10, 10.2, 9.9, 1)] * 5)
        with mock.patch("data.fetch_kline", return_value=k):
            t = hot.track()
        self.assertEqual(t["rows"][0]["result"], "未触发")
        self.assertEqual(t["closed_n"], 0, "没成交的不进胜率分母")
        self.assertIsNone(t["win_rate"])


class TestPushVerdict(unittest.TestCase):
    """投机池推送：只推方向变化，且内容不含候选名单。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = hot.HOT
        hot.HOT = self.tmp
        self.sent = []
        self.ok = True

    def tearDown(self):
        hot.HOT = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fake_send(self, text):
        self.sent.append(text)
        return self.ok, "fake"

    def out(self, level, date="2026-12-22"):
        return {"date": date, "generated_at": "2026-12-22 15:12",
                "verdict": {"level": level, "text": f"裁决正文 {level}"},
                "emotion": {"limit_up_n": 58, "limit_down_n": 6, "max_streak": 3, "score": 62},
                "billboard": {"prev_stat": {"date": "2026-12-19", "avg_d1": 1.4, "sample": 76}},
                "candidates": [{"code": "600000", "name": "浦发银行"}]}

    def test_first_run_sends_baseline(self):
        with mock.patch("notify.send", side_effect=self.fake_send):
            res = hot.push_verdict(self.out("stop"))
        self.assertTrue(res["sent"])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("2026-12-22", self.sent[0])
        self.assertIn("15:12", self.sent[0])
        self.assertIn("首次建立基线", self.sent[0])

    def test_same_level_not_pushed_twice(self):
        with mock.patch("notify.send", side_effect=self.fake_send):
            hot.push_verdict(self.out("stop"))
            res = hot.push_verdict(self.out("stop"))
        self.assertFalse(res["sent"])
        self.assertEqual(len(self.sent), 1, "内容无变化就不推送")

    def test_level_switch_is_pushed_with_previous(self):
        with mock.patch("notify.send", side_effect=self.fake_send):
            hot.push_verdict(self.out("stop"))
            res = hot.push_verdict(self.out("go"))
        self.assertTrue(res["sent"])
        self.assertIn("不做新仓 → 可做", self.sent[-1], "切换要写清从哪到哪")

    def test_text_has_no_candidate_codes(self):
        with mock.patch("notify.send", side_effect=self.fake_send):
            hot.push_verdict(self.out("wait"))
        self.assertNotIn("600000", self.sent[-1], "候选明细不推")
        self.assertNotIn("浦发银行", self.sent[-1])

    def test_failure_does_not_mark_pushed(self):
        self.ok = False
        with mock.patch("notify.send", side_effect=self.fake_send):
            res = hot.push_verdict(self.out("go"))
        self.assertFalse(res["sent"])
        self.ok = True
        with mock.patch("notify.send", side_effect=self.fake_send):
            res2 = hot.push_verdict(self.out("go"))
        self.assertTrue(res2["sent"], "上次没发成功，下次还要发")

    def test_switch_off(self):
        with mock.patch("hot.DEFAULTS", dict(hot.DEFAULTS, push=0)), \
                mock.patch("notify.send", side_effect=self.fake_send):
            res = hot.push_verdict(self.out("go"))
        self.assertFalse(res["sent"])
        self.assertIn("已关闭", res["why"])
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
