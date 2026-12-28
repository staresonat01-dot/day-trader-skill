import contextlib
import io
import json
import os
import random
import sys
import tempfile
import unittest
import urllib.error
from datetime import date, timedelta

from _load import FIX, ROOT

sys.path.insert(0, os.path.join(ROOT, "quant-research"))
import backtest as bt  # noqa: E402
import strategies  # noqa: E402


def bars(opens, closes=None, start=date(2020, 1, 1)):
    closes = closes or opens
    return {"date": [(start + timedelta(i)).isoformat() for i in range(len(opens))],
            "open": list(opens), "close": list(closes),
            "high": [max(p) for p in zip(opens, closes)], "low": [min(p) for p in zip(opens, closes)],
            "volume": [1] * len(opens)}


def walk(n, seed):
    rnd, p, o, c = random.Random(seed), 100.0, [], []
    for _ in range(n):
        o.append(p * (1 + rnd.gauss(0, 0.003)))
        p *= 1 + rnd.gauss(0.0003, 0.012)
        c.append(p)
    return bars(o, c)


def always(b):
    return [1] * len(b["date"])


class Engine(unittest.TestCase):
    def test_signal_trades_at_the_next_open(self):
        b = bars([10, 20, 40, 50], [15, 30, 45, 60])
        r = bt.simulate({"A": b}, {"A": [1, 1, 0, 0]}, b["date"], cash=100)
        # in at 20 on day 2 (5 shares), out at 50 on day 4
        self.assertEqual(r["equity"], [100, 150, 225, 250])
        self.assertEqual((r["trades"][0]["entry_date"], r["trades"][0]["exit_date"]), (b["date"][1], b["date"][3]))
        self.assertAlmostEqual(r["trades"][0]["pnl"], 150)

    def test_costs_are_paid_both_ways(self):
        b = bars([10] * 4)
        r = bt.simulate({"A": b}, {"A": [1, 0, 0, 0]}, b["date"], cash=100, fee=0.01, slip=0.02)
        want = 100 / (1.02 * 1.01) * 0.98 * 0.99
        self.assertAlmostEqual(r["equity"][-1], want)
        self.assertAlmostEqual(r["costs"], 100 - want)
        self.assertEqual(bt.metrics(r)["win_rate"], 0)

    def test_equal_slots_and_no_borrowing(self):
        a, b = bars([10, 10, 20]), bars([10, 10, 10])
        r = bt.simulate({"A": a, "B": b}, {"A": [1, 1, 1], "B": [0, 1, 1]}, a["date"], cash=100)
        # A doubled its 50, so B's slot is 75, but only 50 is in cash
        self.assertEqual(r["equity"], [100, 100, 150])
        self.assertEqual(r["exposure"], (0 + 0.5 + 1) / 3)

    def test_sale_pays_for_a_buy_the_same_morning(self):
        b = bars([10] * 4)
        r = bt.simulate({"A": b, "B": b}, {"A": [0, 1, 1, 1], "B": [1, 0, 0, 0]}, b["date"], cash=100)
        self.assertEqual(r["open"], ["A"])
        self.assertEqual(r["equity"][-1], 100)

    def test_a_missing_day_keeps_the_last_price(self):
        a, b = bars([10] * 4), bars([10, 10, 99, 12])
        gap = bt.keep(b, lambda d: d != a["date"][2])
        r = bt.simulate({"B": gap}, {"B": [1, 1, 1]}, a["date"], cash=100)
        self.assertEqual(r["equity"], [100, 100, 100, 120])

    def test_metrics_by_hand(self):
        m = bt.metrics({"start_cash": 100, "equity": [110, 55, 121], "trades": [], "open": [],
                        "costs": 0, "exposure": 1})
        self.assertAlmostEqual(m["total_return"], 0.21)
        self.assertAlmostEqual(m["max_drawdown"], -0.5)
        self.assertAlmostEqual(m["cagr"], 1.21 ** 84 - 1)
        # returns .1, -.5, 1.2: mean .26667, sample sd .86217
        self.assertAlmostEqual(m["sharpe"], 0.266667 / 0.862168 * 252 ** 0.5, places=3)
        self.assertIsNone(m["win_rate"])

    def test_drawdown_counts_a_first_day_loss(self):
        m = bt.metrics({"start_cash": 100, "equity": [80, 90], "trades": [], "open": [], "costs": 0, "exposure": 1})
        self.assertAlmostEqual(m["max_drawdown"], -0.2)


class Rules(unittest.TestCase):
    def test_sma_trend(self):
        self.assertEqual(strategies.sma_trend(bars([1, 2, 3, 2, 1, 1]), fast=1, slow=3), [None, None, 1, 0, 0, 0])
        with self.assertRaises(ValueError):
            strategies.sma_trend(bars([1, 2]), fast=5, slow=5)

    def test_looking_ahead_is_refused(self):
        b = walk(300, 1)

        def tomorrow(b):
            c = b["close"]
            return [int(c[min(i + 1, len(c) - 1)] > c[i]) for i in range(len(c))]

        def crash(b):
            return [int(b["close"][i + 1] > 0) for i in range(299)] + [0]

        def whole_period_average(b):
            avg = sum(b["close"]) / len(b["close"])
            return [int(c > avg) for c in b["close"]]

        for rule in (tomorrow, crash, whole_period_average):
            with self.assertRaisesRegex(bt.Problem, "future", msg=rule.__name__):
                bt.signals(rule, b, {})
        bt.signals(strategies.sma_trend, b, {})

    def test_bad_signals_are_refused(self):
        for rule in (lambda b: [1], lambda b: [2] * len(b["date"])):
            with self.assertRaises(bt.Problem):
                bt.signals(rule, walk(30, 1), {})


class Whole(unittest.TestCase):
    def setUp(self):
        self.a, self.spy = walk(1000, 1), walk(1000, 2)

    def test_holding_the_benchmark_ties_with_it(self):
        out, _ = bt.backtest({"SPY": self.spy}, self.spy, always)
        self.assertEqual(out["metrics"]["strategy"], out["metrics"]["benchmark"])

    def test_holdout_bars_cannot_change_the_development_run(self):
        out, _ = bt.backtest({"A": self.a}, self.spy, strategies.sma_trend)
        cut = out["holdout_from"]
        wild = {k: list(v) for k, v in self.a.items()}
        for i, d in enumerate(wild["date"]):
            if d >= cut:
                for f in ("open", "high", "low", "close"):
                    wild[f][i] *= 5
        again, _ = bt.backtest({"A": wild}, self.spy, strategies.sma_trend)
        self.assertEqual(out["metrics"], again["metrics"])
        self.assertLess(out["to"], cut)
        test, _ = bt.backtest({"A": self.a}, self.spy, strategies.sma_trend, holdout_test=True)
        self.assertEqual((test["from"], test["to"]), (cut, self.a["date"][-1]))
        self.assertEqual(out["days"] + test["days"], 800)  # 1000 less 200 of warm-up

    def test_split_date_and_late_listing(self):
        late = bt.keep(self.a, lambda d: d >= "2022-01-01")
        out, _ = bt.backtest({"A": self.a, "NEW": late}, self.spy, strategies.sma_trend, split="2021-06-01")
        self.assertEqual((out["holdout_from"], out["to"]), ("2021-06-01", "2021-05-31"))
        self.assertTrue(any("NEW has no prices" in n for n in out["notes"]))

    def test_too_little_history(self):
        with self.assertRaisesRegex(bt.Problem, "not enough history"):
            bt.backtest({"A": walk(100, 1)}, self.spy, strategies.sma_trend)


class Yahoo(unittest.TestCase):
    def doc(self):
        with open(os.path.join(FIX, "trader-alerts", "yahoo-AAPL.json")) as fh:
            return json.load(fh)

    def test_real_response(self):
        b, currency = bt.parse_yahoo(self.doc(), "AAPL", 1791921600)
        self.assertEqual((b["date"], currency), (["2026-10-13"], "USD"))
        self.assertAlmostEqual(b["close"][0], 341.26998901)

    def test_todays_unfinished_bar_is_dropped(self):
        with self.assertRaisesRegex(bt.Problem, "no usable"):
            bt.parse_yahoo(self.doc(), "AAPL", 1791921599)

    def test_all_prices_are_adjusted_and_holes_skipped(self):
        d = self.doc()
        r = d["chart"]["result"][0]
        r["timestamp"] = [1791898200 - 86400, 1791898200]
        r["indicators"] = {"quote": [{"open": [None, 80], "high": [1, 120], "low": [1, 60], "close": [1, 100],
                                      "volume": [1, None]}], "adjclose": [{"adjclose": [1, 50]}]}
        b, _ = bt.parse_yahoo(d, "AAPL", 1791921600)
        self.assertEqual([b[f] for f in bt.FIELDS], [["2026-10-13"], [40], [60], [30], [50], [0]])

    def test_coarse_bars_are_refused(self):
        d = self.doc()
        d["chart"]["result"][0]["meta"]["dataGranularity"] = "1mo"
        with self.assertRaisesRegex(bt.Problem, "1mo"):
            bt.parse_yahoo(d, "AAPL", 1791921600)


class CommandLine(unittest.TestCase):
    def go(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = bt.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_run_from_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            bt.save(tmp, "A", walk(1000, 1))
            bt.save(tmp, "SPY", walk(1000, 2))
            res = os.path.join(tmp, "out")
            code, out, err = self.go("run", "a", "--data", tmp, "--param", "fast=10", "--param", "slow=30", "--out", res)
            self.assertEqual((code, err), (0, ""))
            for text in ("Sharpe ratio", "Hold SPY", "Held back", "Not financial advice"):
                self.assertIn(text, out)
            self.assertEqual(sorted(os.listdir(res)), ["equity.csv", "summary.json", "trades.csv"])
            for bad in (["B"], ["../A"], ["A", "--param", "nope=1"], ["A", "--holdout", "2"], ["A", "--param", "fast=99999"]):
                code, _, err = self.go("run", *bad, "--data", tmp)
                self.assertEqual((code, len(err.splitlines())), (2, 1), bad)

    def test_fetch_failure_is_reported(self):
        def busy(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 404, "x", {}, io.BytesIO())
        old, bt._urlopen = bt._urlopen, busy
        try:
            with tempfile.TemporaryDirectory() as tmp:
                code, _, err = self.go("fetch", "SPY", "--data", tmp)
                self.assertEqual(os.listdir(tmp), [])
        finally:
            bt._urlopen = old
        self.assertEqual(code, 1)
        self.assertIn("HTTP 404", err)

    def test_rate_limit_stops_the_whole_fetch(self):
        calls = []

        def busy(req, timeout):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 429, "x", {}, io.BytesIO())
        old, bt._urlopen, sleep, bt.time.sleep = bt._urlopen, busy, bt.time.sleep, lambda s: None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                code, _, err = self.go("fetch", "A", "B", "C", "--data", tmp)
        finally:
            bt._urlopen, bt.time.sleep = old, sleep
        self.assertEqual((code, len(calls), len(err.splitlines())), (1, 2, 1))


if __name__ == "__main__":
    unittest.main()
