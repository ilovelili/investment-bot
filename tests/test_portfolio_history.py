import unittest
from types import SimpleNamespace

from trading.portfolio_history import pnl_points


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
