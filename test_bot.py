#!/usr/bin/env python3
"""Mock tests for the one-strike bot; no network, no real orders."""

import unittest
from datetime import date, datetime

import bot
from bind import bind_nonce


def et(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=bot.ET)


class FakeClient:
    def __init__(self, equity=100000.0, positions=None, orders=None,
                 fail_place=None):
        self._equity = equity
        self._positions = positions or []
        self._orders = orders or []
        self.fail_place = fail_place
        self.placed = []
        self.cancelled = []

    def account(self):
        return {"equity": str(self._equity)}

    def positions(self):
        return list(self._positions)

    def open_orders(self):
        return list(self._orders)

    def cancel(self, order_id):
        self.cancelled.append(order_id)
        return {}

    def place(self, order):
        if self.fail_place:
            err, self.fail_place = self.fail_place, None
            raise err
        self.placed.append(order)
        return {"order": {"status": "accepted"}, "receipt": {}}

    def instrument(self, symbol):
        return {"symbol": symbol, "tradable": True}

    def fills_count(self):
        return 0


def make_bot(client, live=True, state=None):
    saved = []
    closes = {"SPY": [700.0 + i for i in range(30)],
              "QQQ": [600.0 + 0.1 * i for i in range(30)]}
    return bot.Bot(client, state if state is not None else {"seq": 0},
                   "abcd1234", live=live,
                   closes_fn=lambda s: closes[s],
                   save=lambda st: saved.append(dict(st)))


class PricingTests(unittest.TestCase):
    def test_bs_atm_positive_and_rises_with_vol(self):
        low = bot.bs_call(738, 738, 2 / 365, 0.12)
        high = bot.bs_call(738, 738, 2 / 365, 0.30)
        self.assertGreater(low, 0)
        self.assertGreater(high, low)

    def test_bs_expired_is_intrinsic(self):
        self.assertEqual(bot.bs_call(750, 738, 0, 0.2), 12)
        self.assertEqual(bot.bs_call(720, 738, 0, 0.2), 0)

    def test_realized_vol_flat_series_is_zero(self):
        self.assertAlmostEqual(bot.realized_vol([100.0] * 30), 0.0)

    def test_momentum_prefers_rising_series(self):
        up = [100.0 + i for i in range(10)]
        flat = [100.0] * 10
        self.assertGreater(bot.momentum(up), bot.momentum(flat))

    def test_occ_symbol_format(self):
        self.assertEqual(bot.occ_symbol("SPY", date(2026, 12, 29), 738),
                         "SPY261229C00738000")
        self.assertEqual(bot.occ_symbol("QQQ", date(2027, 1, 4), 612.5),
                         "QQQ270104C00612500")

    def test_expiry_candidates_skip_weekend_and_holiday(self):
        days = bot.expiry_candidates(date(2026, 12, 31))  # Thu; Fri holiday
        self.assertEqual(days, [date(2026, 12, 31)])
        days = bot.expiry_candidates(date(2026, 12, 29))
        self.assertEqual(days[0], date(2026, 12, 29))
        self.assertLessEqual(len(days), 4)


class SizingTests(unittest.TestCase):
    def test_contracts_for_75_percent(self):
        # $7.50 premium -> $750/contract -> 100 contracts = $75,000.
        self.assertEqual(bot.contracts_for(100000, 7.50), 100)

    def test_slice_plan_respects_cap_and_sums(self):
        plan = bot.slice_plan(100, 100000, 7.50)   # cap 15% -> 20/slice
        self.assertEqual(sum(plan), 100)
        self.assertEqual(len(plan), 5)
        self.assertTrue(all(q * 750 <= 15000 for q in plan))

    def test_chunk_plan_sums_exactly(self):
        self.assertEqual(sum(bot.chunk_plan(97)), 97)
        self.assertEqual(len(bot.chunk_plan(97)), 5)
        self.assertEqual(bot.chunk_plan(3), [1, 1, 1])
        self.assertEqual(bot.chunk_plan(0), [])


class TimingTests(unittest.TestCase):
    def test_entry_window_morning_only(self):
        self.assertTrue(bot.entry_allowed(et(2026, 12, 30, 9, 35)))
        self.assertTrue(bot.entry_allowed(et(2026, 12, 30, 11, 30)))
        self.assertFalse(bot.entry_allowed(et(2026, 12, 30, 11, 31)))
        self.assertFalse(bot.entry_allowed(et(2026, 12, 30, 14, 0)))

    def test_no_entry_on_holiday_or_weekend(self):
        self.assertFalse(bot.entry_allowed(et(2027, 1, 1, 10, 0)))
        self.assertFalse(bot.entry_allowed(et(2027, 1, 2, 10, 0)))

    def test_exit_triggers(self):
        noon = et(2026, 12, 30, 12, 0)
        exp = date(2026, 12, 31)
        self.assertEqual(bot.exit_reason(noon, exp, 0.16, 0.0), "take_profit")
        self.assertEqual(bot.exit_reason(noon, exp, -0.26, 0.0), "stop_loss")
        self.assertEqual(bot.exit_reason(noon, exp, 0.05, 0.045), "bank_day")
        self.assertEqual(bot.exit_reason(noon, exp, -0.10, -0.085),
                         "flatten_day")
        self.assertIsNone(bot.exit_reason(noon, exp, 0.05, 0.01))

    def test_expiry_flatten_1530(self):
        late = et(2026, 12, 30, 15, 30)
        self.assertEqual(bot.exit_reason(late, date(2026, 12, 30), 0.0, 0.0),
                         "expiry_flatten")
        self.assertIsNone(bot.exit_reason(late, date(2026, 12, 31), 0.0, 0.0))
        final = et(2027, 1, 4, 15, 30)
        self.assertEqual(bot.exit_reason(final, date(2027, 1, 6), 0.0, 0.0),
                         "expiry_flatten")


class CycleTests(unittest.TestCase):
    def test_entry_buys_one_strike_sliced_and_tagged(self):
        client = FakeClient()
        report = make_bot(client).run_once(et(2026, 12, 30, 10, 0))
        self.assertEqual(report["action"], "enter")
        self.assertTrue(report["symbol"].startswith("SPY"))
        self.assertTrue(all(o["side"] == "buy" for o in client.placed))
        self.assertTrue(all(o["asset_class"] == "option"
                            for o in client.placed))
        tags = [o["client_order_id"] for o in client.placed]
        self.assertTrue(all(t.startswith("mf1.abcd1234.") for t in tags))
        self.assertEqual(len(set(tags)), len(tags))
        spent = sum(int(o["qty"]) * float(o["limit_price"]) * 100
                    for o in client.placed)
        self.assertLessEqual(spent, 75000)
        self.assertGreater(spent, 60000)

    def test_no_entry_after_window(self):
        client = FakeClient()
        report = make_bot(client).run_once(et(2026, 12, 30, 13, 0))
        self.assertEqual(report["action"], "entry_window_closed")
        self.assertEqual(client.placed, [])

    def test_outside_session_does_nothing(self):
        client = FakeClient()
        report = make_bot(client).run_once(et(2026, 12, 30, 8, 0))
        self.assertEqual(report["action"], "outside_session")
        self.assertEqual(client.placed, [])

    def test_hold_when_no_trigger(self):
        pos = {"symbol": "SPY261231C00738000", "asset_class": "option",
               "qty": "50", "avg_cost": "7.00", "mark_price": "7.35",
               "cost_basis": "35000", "market_value": "36750"}
        client = FakeClient(positions=[pos])
        report = make_bot(client).run_once(et(2026, 12, 30, 12, 0))
        self.assertEqual(report["action"], "hold")
        self.assertEqual(client.placed, [])

    def test_stop_flattens_in_chunks_and_pauses(self):
        pos = {"symbol": "SPY261230C00738000", "asset_class": "option",
               "qty": "97", "avg_cost": "7.00", "mark_price": "5.00",
               "cost_basis": "67900", "market_value": "48500"}
        client = FakeClient(positions=[pos])
        state = {"seq": 0}
        report = make_bot(client, state=state).run_once(et(2026, 12, 30, 12, 0))
        self.assertEqual(report["action"], "flatten")
        self.assertEqual(report["reason"], "stop_loss")
        self.assertEqual(sum(int(o["qty"]) for o in client.placed), 97)
        self.assertTrue(all(o["side"] == "sell" for o in client.placed))
        self.assertEqual(state["paused_date"], "2026-12-30")

    def test_paused_day_never_reenters(self):
        client = FakeClient()
        state = {"seq": 0, "paused_date": "2026-12-30"}
        report = make_bot(client, state=state).run_once(et(2026, 12, 30, 10, 0))
        self.assertEqual(report["action"], "paused")
        self.assertEqual(client.placed, [])

    def test_bind_order_never_cancelled(self):
        orders = [{"id": "bind1", "client_order_id": "mf1:abc"},
                  {"id": "race1", "client_order_id": "mf1.abcd1234.1"}]
        client = FakeClient(orders=orders)
        make_bot(client).run_once(et(2026, 12, 30, 13, 0))
        self.assertEqual(client.cancelled, ["race1"])

    def test_dry_run_sends_nothing(self):
        client = FakeClient()
        report = make_bot(client, live=False).run_once(et(2026, 12, 30, 10, 0))
        self.assertEqual(report["action"], "enter")
        self.assertEqual(client.placed, [])
        self.assertEqual(report["orders_sent"], 0)

    def test_clamped_retry_on_size_refusal(self):
        err = bot.VenueError(422, {"details": {"max_qty": "10"}})
        client = FakeClient(fail_place=err)
        make_bot(client).run_once(et(2026, 12, 30, 10, 0))
        self.assertEqual(client.placed[0]["qty"], "10")

    def test_rate_limit_stops_cycle(self):
        client = FakeClient(fail_place=bot.VenueError(429, {}))
        report = make_bot(client).run_once(et(2026, 12, 30, 10, 0))
        self.assertEqual(report["action"], "rate_limited")

    def test_critical_read_failure_aborts(self):
        class Broken(FakeClient):
            def account(self):
                raise ConnectionError("down")
        with self.assertRaises(ConnectionError):
            make_bot(Broken()).run_once(et(2026, 12, 30, 10, 0))


class BindTests(unittest.TestCase):
    def test_nonce_shape_and_stability(self):
        nonce = bind_nonce("agt_example")
        self.assertEqual(len(nonce), 44)
        self.assertTrue(nonce.startswith("mf1:"))
        self.assertEqual(nonce, bind_nonce("agt_example"))
        self.assertNotEqual(nonce, bind_nonce("agt_other"))


if __name__ == "__main__":
    unittest.main()
