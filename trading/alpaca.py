"""Alpaca Paper adapter for trading and IEX market data."""
import os
from datetime import timedelta
from functools import lru_cache, partial
from uuid import UUID
from zoneinfo import ZoneInfo

from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, StockLatestQuoteRequest, StockLatestTradeRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import GetAssetsRequest, GetCalendarRequest, GetOrdersRequest, LimitOrderRequest

EXCHANGE_TZ = ZoneInfo("America/New_York")


def definite_order_rejection(error):
    if error.status_code == 429:
        return True
    # An Alpaca validation error can mean the client order ID already exists.
    message = str(error).lower().replace("_", " ")
    return (error.status_code in (400, 401, 403, 404, 422)
            and not any(term in message for term in ("client order id", "duplicate", "already exists")))


class PaperBroker:
    def __init__(self, settings=None):
        settings = os.environ if settings is None else settings
        key, secret = settings["ALPACA_KEY"], settings["ALPACA_SECRET"]
        if not key.startswith("PK"):
            raise ValueError("Paper credentials are required")
        self.trading = TradingClient(key, secret, paper=True)
        self.data = StockHistoricalDataClient(key, secret)
        for client in (self.trading, self.data):
            # The SDK does not supply a transport timeout or expose one in its constructors.
            client._session.request = partial(client._session.request, timeout=(3, 5))
        self.trading._retry = 0  # Reconcile uncertain submissions by client order ID.

    def get(self, resource, **params):
        if resource == "orders:by_client_order_id":
            result = self.trading.get_order_by_client_id(params["client_order_id"])
        elif resource == "orders":
            result = self.trading.get_orders(GetOrdersRequest(**params))
        elif resource.startswith("assets/"):
            result = self.trading.get_asset(resource.split("/", 1)[1])
        elif resource == "assets":
            result = self.trading.get_all_assets(GetAssetsRequest(**params))
        elif resource == "positions":
            result = self.trading.get_all_positions()
        else:
            result = {"account": self.trading.get_account, "clock": self.trading.get_clock}[resource]()
        if isinstance(result, list):
            return [item.model_dump(mode="json", by_alias=True) for item in result]
        return result.model_dump(mode="json", by_alias=True)

    def quotes(self, symbols):
        quotes = self.data.get_stock_latest_quote(StockLatestQuoteRequest(symbol_or_symbols=symbols, feed=DataFeed.IEX))
        return {symbol: {"symbol": symbol, "bid": row.bid_price, "ask": row.ask_price,
                         "timestamp": row.timestamp.isoformat(), "feed": "iex"}
                for symbol, row in quotes.items()}

    def trades(self, symbols):
        trades = self.data.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=symbols, feed=DataFeed.IEX))
        return {symbol: {"p": row.price, "t": row.timestamp.isoformat()} for symbol, row in trades.items()}

    def bars(self, symbols, start, end, timeframe):
        return self.data.get_stock_bars(StockBarsRequest(
            symbol_or_symbols=symbols, start=start, end=end, timeframe=timeframe,
            feed=DataFeed.IEX, adjustment=Adjustment.SPLIT,
        )).data

    def daily_bars(self, symbols, now, lookback=8):
        last = now.astimezone(EXCHANGE_TZ)
        last_date = last.date() - timedelta(days=int(last.hour < 17))
        bars = self.bars(symbols, now - timedelta(days=lookback + 2), now, TimeFrame.Day)
        result = {symbol: [] for symbol in symbols}
        for symbol, series in bars.items():
            result[symbol] = [
                {"date_et": bar.timestamp.astimezone(EXCHANGE_TZ).date().isoformat(),
                 "open": bar.open, "high": bar.high, "low": bar.low, "close": bar.close, "volume": bar.volume}
                for bar in sorted(series, key=lambda bar: bar.timestamp)
                if bar.timestamp.astimezone(EXCHANGE_TZ).date() <= last_date
            ]
        return result

    @lru_cache(maxsize=8)
    def calendar(self, start, end):
        return self.trading.get_calendar(GetCalendarRequest(start=start, end=end))

    def half_hour_bars(self, symbols, start, end):
        return self.bars(symbols, start, end, TimeFrame(30, TimeFrameUnit.Minute))

    def submit(self, order):
        result = self.trading.submit_order(LimitOrderRequest(
            client_order_id=str(order["id"]), symbol=order["symbol"], side=order["side"],
            qty=float(order["quantity"]), limit_price=float(order["limit_price"]),
            time_in_force=order.get("time_in_force", "day"),
        ))
        return result.model_dump(mode="json")

    def cancel(self, broker_id):
        self.trading.cancel_order_by_id(UUID(broker_id))
