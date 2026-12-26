"""Fetch the ranked MCP shortlist and format conditional paper trade ideas."""
import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from alpaca.common.exceptions import APIError
from requests.exceptions import RequestException

from trading.alpaca import PaperBroker


PROJECT = Path(__file__).resolve().parents[1]
MCP_URL = "http://127.0.0.1:8765/mcp"


def get_brief(settings):
    token = settings["MCP_TOKEN"]
    request = Request(
        MCP_URL,
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": "get_market_brief", "arguments": {}}}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"},
        method="POST",
    )
    with urlopen(request, timeout=10) as response:
        result = json.load(response)["result"]
    if result.get("isError"):
        raise ValueError("Market data unavailable")
    if "structuredContent" in result:
        return result["structuredContent"]
    return json.loads(result["content"][0]["text"])


def select_news(articles, symbols, cutoff):
    selected = {}
    for article in sorted(articles, key=lambda article: article.get("created_at") or "", reverse=True):
        tags = set(article.get("symbols") or ())
        headline = " ".join((article.get("headline") or "").split())
        url = (article.get("url") or "").strip()
        parsed = urlsplit(url)
        if (len(tags) > 4 or not headline or parsed.scheme != "https" or not parsed.hostname
                or parsed.username or parsed.password):
            continue
        try:
            published = datetime.fromisoformat(article.get("created_at") or "")
            if published.tzinfo is None or published < cutoff:
                continue
        except ValueError:
            continue
        words = headline.split()
        if len(words) > 22:
            headline = " ".join(words[:22]) + "…"
        source = " ".join((article.get("source") or "Alpaca News").split())
        for symbol in tags & symbols:
            previous = selected.get(symbol)
            if previous is None or len(tags) < previous[0]:
                selected[symbol] = (len(tags), headline, f"News ({source}, {published.date()}): {headline} — {url}")
    return {symbol: item[1:] for symbol, item in selected.items()}


def get_news(settings, symbols):
    cutoff = datetime.now(UTC) - timedelta(days=3)
    params = {"symbols": ",".join(sorted(symbols)), "start": cutoff.isoformat(), "limit": 50,
              "include_content": "false"}
    headers = {"APCA-API-KEY-ID": settings["ALPACA_KEY"], "APCA-API-SECRET-KEY": settings["ALPACA_SECRET"]}
    articles = []
    for _ in range(2):
        request = Request("https://data.alpaca.markets/v1beta1/news?" + urlencode(params), headers=headers)
        with urlopen(request, timeout=6) as response:
            page = json.load(response)
        articles.extend(page.get("news") or [])
        if not page.get("next_page_token"):
            break
        params["page_token"] = page["next_page_token"]
    return select_news(articles, symbols, cutoff)


def company_profiles(rows, symbols):
    profiles = {}
    for row in rows:
        symbol = (row.get("symbol") or "").strip().upper().replace("/", ".")
        if symbol not in symbols:
            continue
        name = " ".join((row.get("name") or "").split())
        name = re.sub(r" (?:Class [A-Z] )?(?:Common (?:Stock|Shares)|Ordinary Shares|"
                      r"American Depositary Shares)(?: \(.*\))?$", "", name, flags=re.I).strip()
        profiles[symbol] = name or "Company name unavailable"
    return profiles


def get_company_profiles(broker, symbols):
    assets = broker.get("assets", status="active", asset_class="us_equity", exchange="NYSE")
    return company_profiles(assets, symbols)


def price(value):
    return f"${value:,.4f}".rstrip("0").rstrip(".") if round(value, 2) != value else f"${value:,.2f}"


def news_take(headline, buy):
    text = headline.casefold()
    positive = re.search(r"\b(?:upgrades?\b.*\b(?:buy|outperform|overweight)|adds?\b.*\bbuy list|"
                         r"(?:beats?|tops?)\b.*\b(?:earnings|estimates|expectations)|raises? guidance)\b", text)
    negative = re.search(r"\b(?:downgrades?\b.*\b(?:sell|underperform|underweight)|"
                         r"(?:misses?|falls short of)\b.*\b(?:earnings|estimates|expectations)|cuts? guidance)\b", text)
    if bool(positive) != bool(negative):
        aligns = bool(positive) == buy
        signal = (positive or negative).group()
        direction = "improving" if positive else "weakening"
        if signal.endswith("guidance"):
            evidence = f"The guidance change points to a {direction} outlook."
        elif signal.startswith(("beat", "top", "miss", "falls short")):
            evidence = ("Reported results exceeded expectations." if positive
                        else "Reported results fell short of expectations.")
        else:
            evidence = f"The analyst call signals {direction} sentiment."
        if aligns:
            confirmation = "A move through the prior high would confirm the BUY setup." if buy else (
                "A break below the prior low would confirm the SELL setup."
            )
            return f"{evidence} {confirmation}"
        return f"{evidence} That cuts against the price-based idea, so treat the setup with extra caution."
    if re.search(r"\b(?:sale of|sells?|disposal of)\b.*\b(?:portfolio|assets?|properties)\b", text):
        return "The sale could free up cash, but the headline leaves the effect on future income unclear."
    if re.search(r"\b(?:acquires?|buys?|purchases?)\b.*\b(?:equipment|machinery)\b", text):
        return "The equipment purchase shows the company is investing. The headline gives no evidence about the expected return."
    return "The headline adds context, but its impact on the stock is unclear. The idea rests on the price setup."


def describe_setup(stock, news, profiles):
    buy = stock["change_pct"] > 0
    close = Decimal(str(stock["close"]))
    edge = Decimal(str(stock["high"] if buy else stock["low"]))
    distance = abs(edge - close)
    extreme = "high" if buy else "low"
    relation = "below" if buy else "above"
    if distance == 0:
        reason = f"It closed at the session {extreme} of {price(edge)}."
    else:
        reason = f"It closed {price(distance)} {relation} the session {extreme} of {price(edge)}."
    if stock["prior_volume"]:
        reason += f" IEX volume was {stock['volume'] / stock['prior_volume']:.1f}× the prior session's."
    company = profiles.get(stock["ticker"], "Company name unavailable")
    details = {"company": company, "reason": reason}
    if stock["ticker"] in news:
        headline, citation = news[stock["ticker"]]
        label, _, url = citation.rpartition(" — ")
        details["news"] = {"reason": news_take(headline, buy), "label": label, "url": url}
    return details


def format_brief(brief, news=None, profiles=None, approval_url="http://localhost:8766", auto_status=""):
    news = news or {}
    profiles = profiles or {}
    entries = ["DAILY U.S. STOCK BRIEFING", brief["session_date_et"]]
    count = 0
    for stock in brief["shortlist"]:
        change = stock["change_pct"]
        if change == 0:
            continue
        buy = change > 0
        label = "BUY" if buy else "SELL"
        high = Decimal(str(stock["high"]))
        low = Decimal(str(stock["low"]))
        if not 0 < low < high:
            continue
        trigger = price(high if buy else low)
        levels = ""
        if buy:
            target = high + 2 * (high - low)
            levels = f"Target {price(target)} · Stop-loss {price(low)}\n"
        condition = f"Buy if it holds above {trigger}" if buy else f"Sell if held and it breaks below {trigger}"
        details = describe_setup(stock, news, profiles)
        why = f"Why this level: {details['reason']}"
        if context_news := details.get("news"):
            why += f"\nNews and setup: {context_news['reason']}\n{context_news['label']} — {context_news['url']}"
        count += 1
        company = details["company"]
        entries.append(f"\n{count:02} {stock['ticker']} · {label}\n"
                       f"{company}\n"
                       f"Close {price(stock['close'])} ({change:+.2f}%) · {condition}\n{levels}{why}")
        if count == 10:
            break
    if count < 10:
        entries.append(f"\n{count} stocks had a directional move in the available shortlist.")
    if auto_status:
        entries.append(f"\n{auto_status}")
    if approval_url:
        entries.append(f"\nOrder history and monitoring: {approval_url.rstrip('/')}/trading/orders")
    if profiles:
        entries.append("\nCompany names from Alpaca.")
    entries.append("\nHistorical closes from Alpaca IEX. Targets use twice the distance from the buy trigger to the stop. Check the live price and spread before acting.")
    return "\n".join(entries)


if __name__ == "__main__":
    try:
        settings = dict(line.split("=", 1) for line in (PROJECT / ".env").read_text().splitlines()
                        if "=" in line and not line.lstrip().startswith("#"))
        brief = get_brief(settings)
        symbols = {stock["ticker"] for stock in brief["shortlist"]}
        try:
            news = get_news(settings, symbols)
        except (OSError, ValueError, KeyError):
            news = {}
        try:
            profiles = get_company_profiles(PaperBroker(settings=settings), symbols)
        except (APIError, RequestException, ValueError, KeyError, TypeError):
            profiles = {}
        if settings.get("AUTO_PAPER_ENABLED") == "true":
            from trading.hourly import DAILY_LIMIT, MONTHLY_LIMIT, STOP_LOSS, TAKE_PROFIT

            auto_status = (
                "The hourly Alpaca Paper strategy buys on a fresh bullish 20/50 crossover. "
                "It sells when the 20-hour average is below the 50-hour average or the latest hourly close "
                f"reaches a {TAKE_PROFIT:.0%} gain or {STOP_LOSS:.0%} loss from bot average entry. "
                "Price exits require an IEX bar in the latest hour. "
                f"Wallet funding is capped at ${DAILY_LIMIT:,.0f} daily and ${MONTHLY_LIMIT:,.0f} monthly. "
                "Filled proceeds from bot-opened positions are reused first. "
                "The watchlist levels are for reference. The dashboard pause switch applies."
            )
        else:
            auto_status = "The hourly Alpaca Paper strategy is disabled."
        approval_url = settings.get("APPROVAL_URL") or "http://localhost:8766"
        print(format_brief(brief, news, profiles, approval_url, auto_status))
    except (OSError, ValueError, KeyError, StopIteration):
        print("DAILY U.S. STOCK BRIEFING\n\nMarket data unavailable. No verified trade ideas.")
