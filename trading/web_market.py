"""Read-only market data for the browser dashboard."""
import os
from threading import Lock
from time import monotonic
from datetime import UTC, datetime, time
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from zoneinfo import ZoneInfo

from alpaca.common.exceptions import APIError
from requests.exceptions import RequestException

from trading.alpaca import PaperBroker

from scripts.daily_briefing import describe_setup, get_company_profiles, get_news

EXCHANGE_TZ = ZoneInfo("America/New_York")
market_lock = Lock()
context_lock = Lock()


@lru_cache(maxsize=1)
def web_broker():
    return PaperBroker()


def market_snapshot(symbols):
    with market_lock:
        return cached_market_snapshot(symbols, int(monotonic() // 5))


@lru_cache(maxsize=8)
def cached_market_snapshot(symbols, bucket):
    settings = os.environ
    if not settings.get("ALPACA_KEY") or not settings.get("ALPACA_SECRET"):
        return None, {}
    try:
        broker = web_broker()
    except (ValueError, KeyError):
        return None, {}
    try:
        clock = broker.get("clock")
        observed_at = datetime.fromisoformat(clock["timestamp"])
        if abs((datetime.now(UTC) - observed_at).total_seconds()) > 15:
            clock = None
    except (APIError, RequestException, ValueError, KeyError, TypeError):
        clock = None
    try:
        trades = broker.trades(list(symbols)) if symbols else {}
    except (APIError, RequestException, ValueError, KeyError, TypeError):
        trades = {}
    return clock, trades


def last_trade(raw, close, reference_session, market, now):
    if not raw:
        return None
    try:
        traded_at = datetime.fromisoformat(raw["t"])
        price = Decimal(str(raw["p"]))
        baseline = Decimal(str(close))
        if traded_at.tzinfo is None or not price.is_finite() or price <= 0:
            return None
    except (InvalidOperation, ValueError, KeyError, TypeError):
        return None
    age = (now - traded_at).total_seconds()
    if age < -2:
        return None
    trade_et = traded_at.astimezone(EXCHANGE_TZ)
    session_et = now.astimezone(EXCHANGE_TZ)
    current = (market and market["is_open"] and age <= 60
               and trade_et.date() == session_et.date() and trade_et.time() >= time(9, 30)
               and reference_session < session_et.date().isoformat())
    return {
        "price": float(price), "timestamp": traded_at.isoformat(), "current": bool(current),
        "change_pct": float((price / baseline - 1) * 100) if current and baseline > 0 else None,
    }



@lru_cache(maxsize=4)
def news_for(symbols, quarter_hour):
    try:
        news = get_news(os.environ, set(symbols))
    except (OSError, ValueError, KeyError):
        news = {}
    return news


@lru_cache(maxsize=4)
def profiles_for(symbols, day):
    try:
        return get_company_profiles(web_broker(), set(symbols))
    except (APIError, RequestException, ValueError, KeyError, TypeError):
        return {}


def decorate(data):
    ideas = data["ideas"]
    now = datetime.now(UTC)
    symbols = tuple(idea["ticker"] for idea in ideas)
    market, trades = market_snapshot(symbols)
    news, companies = {}, {}
    if symbols:
        with context_lock:
            news = news_for(symbols, int(now.timestamp()) // 900)
            companies = profiles_for(symbols, now.date())
    data["market"] = market
    for idea in ideas:
        idea["trade"] = last_trade(trades.get(idea["ticker"]), idea["close"], data["session"], market, now)
        idea.update(describe_setup(idea, news, companies))
    return data
