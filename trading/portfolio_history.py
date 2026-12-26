"""Build a window-relative P&L series from Alpaca Paper portfolio history."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from threading import Lock

from alpaca.trading.requests import GetPortfolioHistoryRequest

from trading.common import decimal
from trading.web_market import web_broker

PERIODS = {
    "1h": (timedelta(hours=1), ("5Min", "1Min", "15Min")),
    "1d": (timedelta(days=1), ("15Min", "5Min", "1H")),
    "1w": (timedelta(weeks=1), ("1H", "15Min", "1D")),
    "1m": (timedelta(days=30), ("1D",)),
}
TRANSFERS = ("CSD", "CSW")
history_lock = Lock()



def realized_pnl(orders):
    """Realized gain from hourly bot fills using weighted-average entry cost."""
    balances = {}
    realized = Decimal(0)
    incomplete = False
    for order in orders:
        quantity = decimal(order["filled_qty"])
        if not quantity:
            continue
        value = decimal(order["filled_value"])
        symbol = order["symbol"]
        held, cost = balances.get(symbol, (Decimal(0), Decimal(0)))
        if order["side"] == "buy":
            balances[symbol] = held + quantity, cost + value
        else:
            if quantity > held:
                incomplete = True
                # Exclude the unmatched portion and consume the known shares.
                value *= held / quantity
                quantity = held
            sold_cost = cost if quantity == held else cost * quantity / held
            realized += value - sold_cost
            balances[symbol] = held - quantity, cost - sold_cost
    return realized, incomplete


def position_details(positions):
    """Value current account holdings using the worker's Alpaca snapshot."""
    details = []
    for position in positions:
        quantity = decimal(position["qty"])
        if not quantity:
            continue
        entry = decimal(position["avg_entry_price"]) if position.get("avg_entry_price") is not None else None
        value = decimal(position["market_value"]) if position.get("market_value") is not None else None
        cost = quantity * entry if entry is not None else None
        pnl = value - cost if value is not None and cost is not None else None
        details.append({
            "symbol": position["symbol"],
            "quantity": quantity,
            "entry": entry,
            "price": value / quantity if value is not None else None,
            "market_value": value,
            "pnl": pnl,
            "return_pct": pnl / abs(cost) * 100 if cost and pnl is not None else None,
        })
    return details


def pnl_points(history):
    baseline = None
    cashflow = 0
    points = []
    for index, (timestamp, equity) in enumerate(zip(history.timestamp, history.equity, strict=True)):
        equity = decimal(equity)
        if baseline is None:
            if equity <= 0:
                continue
            baseline = equity
        else:
            for kind in TRANSFERS:
                transfers = history.cashflow.get(kind)
                if transfers:
                    cashflow += decimal(transfers[index])
        pnl = equity - baseline - cashflow
        points.append({
            "time": timestamp, "equity": float(equity),
            "pnl": float(pnl), "return_pct": float(100 * pnl / baseline),
        })
    return points


@lru_cache(maxsize=20)
def cached_history(period, interval, bucket):
    duration, _ = PERIODS[period]
    now = datetime.fromtimestamp(bucket * 30, UTC)
    options = {"intraday_reporting": "continuous", "pnl_reset": "no_reset"} if interval != "1D" else {}
    history = web_broker().trading.get_portfolio_history(GetPortfolioHistoryRequest(
        start=now - duration, end=now, timeframe=interval, cashflow_types=",".join(TRANSFERS), **options,
    ))
    return {"period": period, "interval": interval, "points": pnl_points(history)}


def get_history(period, interval):
    bucket = int(datetime.now(UTC).timestamp()) // 30
    with history_lock:
        return cached_history(period, interval, bucket)
