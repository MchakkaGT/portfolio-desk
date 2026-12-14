import json
import unittest

from robinhood_review.analytics import portfolio_snapshot, realized_summary


def position(symbol, quantity, cost=None):
    return {"symbol": symbol, "quantity": quantity, "average_buy_price": cost}


def close(symbol, price, day="2026-11-12"):
    return {"close": {"symbol": symbol, "price": price, "date": day}}


class PortfolioTests(unittest.TestCase):
    def test_fractional_long_and_short_positions(self):
        snapshot = portfolio_snapshot(
            [position("WIN", "1.5", "10"), position("SHORT", "-2", "15"),
             position("EMPTY", "0")],
            [close("WIN", "12.50"), close("SHORT", "20")],
            {"total_value": "100", "buying_power": {"buying_power": "40"}},
        )
        equity = snapshot["equities"]
        self.assertEqual(snapshot["buying_power"], "40.00")
        self.assertEqual(equity["market_value"], "-21.25")
        self.assertEqual(equity["unrealized_pnl"], "-6.25")
        self.assertEqual(equity["top_gainers"][0]["unrealized_pnl_pct"], "25.00")
        self.assertEqual(equity["top_losers"][0]["estimated_account_weight_pct"], "-40.00")
        self.assertEqual(len(equity["positions"]), 2)
        json.dumps(snapshot)

    def test_omissions_and_stale_closes_do_not_become_zero(self):
        equity = portfolio_snapshot(
            [position("OK", "1", "10"), position("STALE", "1", "10"),
             position("NO_COST", "1"), position("NO_QUOTE", "1", "10")],
            [close("OK", "15"), close("STALE", "20", "2026-11-11"), close("NO_COST", "8")],
            {"total_value": "100"},
        )["equities"]
        self.assertEqual(equity["unpriced_symbols"], ["NO_QUOTE", "STALE"])
        self.assertEqual(equity["unknown_pnl_symbols"], ["NO_COST", "NO_QUOTE", "STALE"])
        self.assertIsNone(equity["market_value"])
        self.assertIsNone(equity["unrealized_pnl"])
        self.assertEqual(equity["priced_market_value_subtotal"], "23.00")
        self.assertEqual(equity["known_pnl_subtotal"], "5.00")

    def test_latest_trade_uses_absolute_time_and_rejects_never_traded(self):
        trades = {
            "symbol": "XYZ", "has_traded": True, "state": "active",
            "last_trade_price": "12.00", "venue_last_trade_time": "2026-11-12T20:59:59.123456789Z",
            "last_non_reg_trade_price": "13.00", "venue_last_non_reg_trade_time": "2026-11-12T17:00:00-05:00",
        }
        equity = portfolio_snapshot(
            [position("XYZ", "1", "10"), position("NEW", "1", "10")],
            [{"quote": trades}, {"quote": {**trades, "symbol": "NEW", "has_traded": False}}],
            {"total_value": "100"}, price_basis="latest_trade",
        )["equities"]
        self.assertEqual(equity["positions"][0]["price"], "13.00")
        self.assertEqual(equity["positions"][0]["price_as_of"], "2026-11-12T17:00:00-05:00")
        self.assertEqual(equity["unpriced_symbols"], ["NEW"])

    def test_holdings_keep_close_basis_and_estimate_quote_move_separately(self):
        quote = {
            "has_traded": True, "state": "active", "adjusted_previous_close": "11.00",
            "previous_close_date": "2026-11-12", "last_trade_price": "10.99",
            "venue_last_trade_time": "2026-11-12T20:59:59Z",
            "last_non_reg_trade_price": "12.00", "venue_last_non_reg_trade_time": "2026-11-12T21:30:00Z",
        }
        positions = [
            {**position("ABC", "2", "8"), "intraday_quantity": "0"},
            {**position("XYZ", "2", "8"), "intraday_quantity": "1"},
            {**position("FROZEN", "2", "8"), "intraday_quantity": "0"},
        ]
        quotes = [
            {**close(symbol, "11"), "quote": {**quote, "symbol": symbol}} for symbol in ("ABC", "XYZ")
        ] + [{**close("FROZEN", "11"), "quote": {**quote, "symbol": "FROZEN", "last_non_reg_trade_price": None}}]
        rows = {row["symbol"]: row for row in portfolio_snapshot(positions, quotes, {})["equities"]["positions"]}
        self.assertEqual(rows["ABC"]["last_price"], "12.00")
        self.assertEqual(rows["ABC"]["last_price_change_pct"], "9.09")
        self.assertEqual(rows["ABC"]["day_pnl_estimate"], "2.00")
        self.assertEqual(rows["ABC"]["market_value"], "22.00")
        self.assertEqual(rows["ABC"]["unrealized_pnl"], "6.00")
        self.assertEqual(rows["XYZ"]["last_price_change_pct"], "9.09")
        self.assertIsNone(rows["XYZ"]["day_pnl_estimate"])
        self.assertEqual(rows["FROZEN"]["last_price"], "10.99")
        self.assertIsNone(rows["FROZEN"]["last_price_change_pct"])


class RealizedPnlTests(unittest.TestCase):
    def test_reports_broker_totals_and_preserves_unknown_periods(self):
        pnl = realized_summary({
            "all": {
                "account_number": "synthetic-id", "window": "month", "display_currency": "USD",
                "total_returns": "-7.555", "data_points": [
                    {"start_time": "earlier", "number_of_trades": 2, "realized_gain": "-8"},
                    {"start_time": "latest", "number_of_trades": 1, "realized_gain": None},
                ],
            },
            "equity": None,
            "option": {"window": "month", "total_returns": "0", "data_points": []},
        })
        self.assertEqual(pnl["all"]["realized_pnl"], "-7.56")
        self.assertEqual(pnl["all"]["closing_trades"], 3)
        self.assertEqual(pnl["all"]["closing_trades_with_unknown_pnl"], 1)
        self.assertIsNone(pnl["all"]["latest_active_period"]["realized_pnl"])
        self.assertEqual(pnl["all"]["largest_loss_period"]["start_time"], "earlier")
        self.assertIsNone(pnl["equity"])
        self.assertEqual(pnl["option"]["realized_pnl"], "0.00")
        self.assertNotIn("synthetic-id", json.dumps(pnl))
