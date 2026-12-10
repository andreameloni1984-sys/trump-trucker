import json
import random
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import sputnik_monthly as M

UTC = timezone.utc


def series(start: date, closes: list[float]) -> M.Series:
    return M.Series([start + timedelta(days=i) for i in range(len(closes))], list(closes))


class CalendarTests(unittest.TestCase):
    def test_previous_month_wraps_year(self):
        self.assertEqual(M.previous_month(datetime(2027, 1, 1, 9, tzinfo=UTC)), (2026, 12))

    def test_month_bounds_december_and_february(self):
        self.assertEqual(M.month_bounds(2026, 12), (date(2026, 12, 1), date(2026, 12, 31)))
        self.assertEqual(M.month_bounds(2026, 2), (date(2026, 2, 1), date(2026, 2, 28)))


class StatisticsTests(unittest.TestCase):
    def test_wilson_three_of_four(self):
        lo, hi = M.wilson(3, 4)
        self.assertAlmostEqual(lo, 0.30, places=2)
        self.assertAlmostEqual(hi, 0.95, places=2)

    def test_wilson_empty_sample_is_none(self):
        self.assertIsNone(M.wilson(0, 0))

    def test_mean_ci_is_reproducible_and_brackets_mean(self):
        values = [0.02, -0.01, 0.03, 0.00, 0.01, -0.02, 0.04]
        first = M.mean_ci(values)
        self.assertEqual(first, M.mean_ci(values))
        mean, lo, hi = first
        self.assertLess(lo, mean)
        self.assertGreater(hi, mean)

    def test_mean_ci_single_value_has_no_interval(self):
        self.assertEqual(M.mean_ci([0.05]), (0.05, None, None))


class ReturnTests(unittest.TestCase):
    def test_excess_return_is_stock_minus_market(self):
        start = date(2026, 11, 2)
        stock = series(start, [100 * 1.01 ** i for i in range(30)])
        market = series(start, [100.0] * 30)
        got = M.excess_return(stock, market, 3, 5)
        self.assertAlmostEqual(got, 1.01 ** 5 - 1, places=9)

    def test_excess_return_none_when_not_matured(self):
        start = date(2026, 11, 2)
        stock = series(start, [100.0] * 10)
        market = series(start, [100.0] * 10)
        self.assertIsNone(M.excess_return(stock, market, 6, 5))

    def test_excess_return_none_when_market_date_missing(self):
        start = date(2026, 11, 2)
        stock = series(start, [100.0] * 10)
        market = M.Series([start + timedelta(days=i) for i in range(1, 10)], [100.0] * 9)
        self.assertIsNone(M.excess_return(stock, market, 0, 5))

    def test_entry_waits_for_public_filing_lag(self):
        start = date(2026, 11, 2)
        stock = series(start, [100.0] * 30)
        buy_day = start + timedelta(days=10)
        self.assertEqual(stock.index_from(buy_day + timedelta(days=M.ENTRY_LAG_DAYS)), 13)

    def test_control_is_far_from_buy_and_in_range(self):
        start = date(2026, 1, 1)
        stock = series(start, [100.0] * 200)
        rng = random.Random(7)
        for _ in range(50):
            c = M.control_start(rng, stock, 100, 20)
            self.assertGreater(abs(c - 100), M.CONTROL_GAP)
            self.assertLessEqual(c + 20, len(stock.dates) - 1)

    def test_control_none_when_history_too_short(self):
        stock = series(date(2026, 1, 1), [100.0] * 25)
        self.assertIsNone(M.control_start(random.Random(1), stock, 10, 20))


class SampleTests(unittest.TestCase):
    def test_immature_buys_produce_no_sample(self):
        start = date(2026, 11, 2)
        market = series(start, [100.0] * 40)
        stock = series(start, [50.0] * 40)
        rows = [{"ticker": "ACME", "date": (start + timedelta(days=35)).isoformat(), "value": 1000}]
        samples, missing = M.forward_samples(rows, {"ACME": stock}, market)
        self.assertEqual(samples[5]["buy"], [])
        self.assertEqual(missing, set())

    def test_unknown_ticker_is_reported_missing(self):
        start = date(2026, 11, 2)
        market = series(start, [100.0] * 40)
        rows = [{"ticker": "NOPE", "date": start.isoformat(), "value": 1000}]
        samples, missing = M.forward_samples(rows, {}, market)
        self.assertEqual(missing, {"NOPE"})

    def test_buy_and_control_are_paired(self):
        start = date(2026, 11, 2)
        market = series(start, [100.0] * 120)
        stock = series(start, [100.0 * 1.001 ** i for i in range(120)])
        rows = [{"ticker": "ACME", "date": (start + timedelta(days=i)).isoformat(), "value": 1}
                for i in range(0, 60, 2)]
        samples, _ = M.forward_samples(rows, {"ACME": stock}, market)
        self.assertEqual(len(samples[5]["buy"]), len(samples[5]["control"]))
        self.assertGreater(len(samples[5]["buy"]), 0)


class PredictionTests(unittest.TestCase):
    def test_predictions_filtered_by_check_month(self):
        preds = {
            "a": {"correct": True, "first_seen": "2026-12-02T10:00:00+00:00", "checked_at": "2026-12-03T10:00:00+00:00"},
            "b": {"correct": False, "first_seen": "2026-11-20T10:00:00+00:00", "checked_at": "2026-11-21T10:00:00+00:00"},
            "c": {"correct": True, "first_seen": "2026-12-05T10:00:00+00:00"},
        }
        start, end = M.month_bounds(2026, 12)
        self.assertEqual(len(M.predictions_in(preds, start, end)), 1)
        self.assertEqual(len(M.predictions_in(preds)), 2)


class ReportTests(unittest.TestCase):
    def state(self):
        preds = {
            "a": {"correct": True, "first_seen": "2026-12-02T10:00:00+00:00", "checked_at": "2026-12-03T10:00:00+00:00"},
            "b": {"correct": False, "first_seen": "2026-12-04T10:00:00+00:00", "checked_at": "2026-12-05T10:00:00+00:00"},
        }
        buys = {"ACME": [{"ticker": "ACME", "date": "2026-12-01", "value": 80000.0},
                         {"ticker": "ACME", "date": "2026-12-03", "value": 20000.0}]}
        return {"analyst_predictions": preds, "insiders": {"buys": buys}}

    def test_report_is_informational_and_short(self):
        start = date(2026, 11, 1)
        market = series(start, [100.0] * 200)
        text = M.build_report(self.state(), 2026, 12, datetime(2027, 1, 1, tzinfo=UTC), {}, market)
        self.assertIn("dicembre 2026", text)
        self.assertIn("1 su 2 previsioni corrette", text)
        self.assertIn("Nel mese: 2 acquisti su 1 titolo", text)
        self.assertIn("non un consiglio di acquisto o vendita", text)
        self.assertLessEqual(len(text), M.TELEGRAM_LIMIT)

    def test_report_without_market_skips_forward_section(self):
        text = M.build_report(self.state(), 2026, 12, datetime(2027, 1, 1, tzinfo=UTC), {}, None)
        self.assertIn("S&P 500 non disponibile", text)

    def test_small_sample_is_not_concluded(self):
        line = M._horizon_line(5, {"buy": [0.01, 0.02], "control": [0.0, 0.01]})
        self.assertIn("Campione piccolo", line)


class MainTests(unittest.TestCase):
    def test_main_sends_previous_month_and_returns_zero(self):
        market_start = date(2026, 10, 1)
        flat = [(market_start + timedelta(days=i), 100.0) for i in range(200)]

        def fake_fetch(symbol):
            return flat

        sent = []

        def fake_send(text):
            sent.append(text)
            return "delivered"

        state = {"analyst_predictions": {}, "insiders": {"buys": {}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sputnik_state.json"
            path.write_text(json.dumps(state), encoding="utf-8")
            with mock.patch.dict("os.environ", {"SPUTNIK_MONTHLY_MONTH": ""}):
                code = M.main(now=datetime(2027, 1, 1, 9, tzinfo=UTC), state_path=path,
                              fetch=fake_fetch, send=fake_send, pause=0)
        self.assertEqual(code, 0)
        self.assertIn("dicembre 2026", sent[0])

    def test_main_month_override_and_failed_send_returns_one(self):
        flat = [(date(2026, 10, 1) + timedelta(days=i), 100.0) for i in range(200)]
        state = {"analyst_predictions": {}, "insiders": {"buys": {}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sputnik_state.json"
            path.write_text(json.dumps(state), encoding="utf-8")
            captured = []
            with mock.patch.dict("os.environ", {"SPUTNIK_MONTHLY_MONTH": "2026-11"}):
                code = M.main(now=datetime(2027, 1, 1, 9, tzinfo=UTC), state_path=path,
                              fetch=lambda s: flat, send=lambda t: captured.append(t) or "retry", pause=0)
        self.assertEqual(code, 1)
        self.assertIn("novembre 2026", captured[0])


if __name__ == "__main__":
    unittest.main()
