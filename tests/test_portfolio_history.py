import unittest
from types import SimpleNamespace
from decimal import Decimal

from trading.portfolio_history import pnl_points, position_details, realized_pnl


class PortfolioHistoryTests(unittest.TestCase):
    def test_window_uses_first_funded_equity_and_excludes_cash_transfers(self):
        history = SimpleNamespace(
            timestamp=[10, 20, 30, 40],
            equity=[0, 100, 125, 115],
            cashflow={"CSD": [0, 100, 20, 0], "CSW": [0, 0, 0, -12]},
        )
        points = pnl_points(history)
        self.assertEqual([point["time"] for point in points], [20, 30, 40])
        self.assertEqual([point["pnl"] for point in points], [0, 5, 7])
        self.assertEqual(points[-1]["return_pct"], 7)

    def test_realized_and_unrealized_pnl_use_separate_cost_basis(self):
        orders = [
            {"symbol": "ABC", "side": "buy", "filled_qty": 2, "filled_value": 20},
            {"symbol": "ABC", "side": "buy", "filled_qty": 2, "filled_value": 24},
            {"symbol": "ABC", "side": "sell", "filled_qty": 1, "filled_value": 13},
            {"symbol": "ABC", "side": "sell", "filled_qty": 0, "filled_value": 0},
        ]
        self.assertEqual(realized_pnl(orders), (Decimal("2"), False))
        self.assertEqual(realized_pnl(orders[2:]), (Decimal(0), True))
        self.assertEqual(realized_pnl(orders[2:] + orders), (Decimal(2), True))
        holdings = position_details([
            {"symbol": "ABC", "qty": "3", "avg_entry_price": "11", "market_value": "36"},
            {"symbol": "XYZ", "qty": "0", "avg_entry_price": "0", "market_value": "0"},
        ])
        self.assertEqual(len(holdings), 1)
        self.assertEqual(holdings[0]["price"], Decimal("12"))
        self.assertEqual(holdings[0]["pnl"], Decimal("3"))

    def test_missing_position_values(self):
        holdings = position_details([
            {"symbol": "ABC", "qty": "1", "avg_entry_price": None, "market_value": "20"},
            {"symbol": "XYZ", "qty": "2", "avg_entry_price": "10", "market_value": None},
        ])
        self.assertEqual(holdings[0]["price"], Decimal(20))
        self.assertIsNone(holdings[1]["price"])
        self.assertTrue(all(row["pnl"] is None for row in holdings))
