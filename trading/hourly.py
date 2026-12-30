"""Hourly SMA execution and a fill-backed wallet for the paper worker."""
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal

from alpaca.common.exceptions import APIError
from psycopg.types.json import Jsonb
from requests.exceptions import RequestException

from trading.alpaca import EXCHANGE_TZ, definite_order_rejection
from trading.common import BROKER_TERMINAL, QUOTE_MAX_AGE, audit, decimal, fill_accounting, lock_order, recent, timestamp
from trading.mcp_server import shortlist_market_brief

DAILY_LIMIT = Decimal("3000")
MONTHLY_LIMIT = Decimal("10000")
# When changing either threshold, update docs/strategy/README*.md and the localized exits*.png charts.
TAKE_PROFIT = Decimal("0.05")
STOP_LOSS = Decimal("0.05")
HOUR = timedelta(hours=1)
HALF_HOUR = timedelta(minutes=30)


def sma_gap(closes):
    return sum(closes[-20:]) * 5 - sum(closes[-50:]) * 2


def crossover(closes):
    if len(closes) < 51:
        return None
    current = sma_gap(closes)
    previous = sma_gap(closes[:-1])
    if previous <= 0 < current:
        return "buy"
    if previous >= 0 > current:
        return "sell"
    return None


def exit_reason(prices, quantity, cost, *, fresh_close=True):
    if sma_gap(prices) < 0:
        return "20-hour SMA is below the 50-hour SMA."
    # Compare against the unrounded cost of the remaining bot shares.
    if fresh_close and quantity > 0 and cost > 0:
        value = prices[-1] * quantity
        if value <= cost * (1 - STOP_LOSS):
            return f"{STOP_LOSS:.0%} stop-loss at hourly close."
        if value >= cost * (1 + TAKE_PROFIT):
            return f"{TAKE_PROFIT:.0%} take-profit at hourly close."
    return None


def wallet(rows, day):
    """Allocate fills and pending reservations to sale proceeds first."""
    recycled = daily = monthly = Decimal(0)
    holdings = defaultdict(Decimal)
    for row in rows:
        filled_qty, filled_value = row["filled_qty"], row["filled_value"]
        if row["side"] == "sell":
            recycled += filled_value
            holdings[row["symbol"]] -= filled_qty
            continue
        holdings[row["symbol"]] += filled_qty
        pending = 0 if row["status"] in BROKER_TERMINAL else row["quantity"] - filled_qty
        committed = filled_value + pending * row["limit_price"]
        proceeds = min(row["recycled"], committed)
        recycled -= proceeds
        drawn = committed - proceeds
        if row["trade_date"] == day:
            daily += drawn
        if row["trade_date"].replace(day=1) == day.replace(day=1):
            monthly += drawn
    return max(0, recycled), max(0, min(DAILY_LIMIT - daily, MONTHLY_LIMIT - monthly)), holdings


def save_order(db, row, observed):
    if observed["client_order_id"] != row["client_id"]:
        raise ValueError("Unexpected Alpaca order ID")
    qty = decimal(observed["filled_qty"])
    value = qty * decimal(observed["filled_avg_price"]) if qty else Decimal(0)
    status = observed["status"]
    if (status, qty, value, observed["id"]) == (
        row["status"], row["filled_qty"], row["filled_value"], row["broker_id"]
    ):
        return
    with db.transaction():
        db.execute("""UPDATE hourly_orders SET status=%s, filled_qty=%s, filled_value=%s, broker_id=%s
                      WHERE client_id=%s""", (status, qty, value, observed["id"], row["client_id"]))
        db.execute("""INSERT INTO hourly_order_events (client_id, status, filled_qty, filled_value)
                      VALUES (%s,%s,%s,%s)""", (row["client_id"], status, qty, value))


def sync_orders(db, broker):
    try:
        unresolved = []
        for row in db.execute(
            "SELECT * FROM hourly_orders WHERE status <> ALL(%s)", (list(BROKER_TERMINAL),)
        ).fetchall():
            client_id = row["client_id"]
            missing = False
            try:
                order = broker.get("orders:by_client_order_id", client_order_id=client_id)
            except APIError as error:
                if error.status_code != 404 or row["status"] != "submission_unknown":
                    raise
                missing = True
            # Retire legacy DAY exits before a later hourly retry. Only a
            # confirmed terminal status releases the reservation in save_order.
            if (not missing and row["side"] == "sell" and order.get("time_in_force") == "day"
                    and order["status"] in ("new", "accepted", "partially_filled")
                    and row["slot"] + HOUR <= datetime.now(UTC)):
                broker.cancel(order["id"])
            with db.transaction():
                db.execute("SELECT id FROM controls WHERE id=1 FOR UPDATE")
                row = db.execute("SELECT * FROM hourly_orders WHERE client_id=%s", (client_id,)).fetchone()
                if row["status"] in BROKER_TERMINAL:
                    continue
                if missing:
                    if row["status"] == "submission_unknown":
                        unresolved.append(client_id)
                    continue
                save_order(db, row, order)
        if unresolved:
            raise ValueError("Verify unknown submissions in Alpaca: " + ", ".join(unresolved))
    except (APIError, RequestException, ValueError) as error:
        sync_snapshot(db, str(error) if type(error) is ValueError else "Alpaca order sync failed. Check connectivity and credentials.")
        raise
    sync_snapshot(db, None)


def sync_snapshot(db, error):
    db.execute("""INSERT INTO snapshots (name, data) VALUES ('hourly_sync', %s)
                  ON CONFLICT (name) DO UPDATE SET
                    data = jsonb_build_object('error', EXCLUDED.data->'error',
                      'last_success', CASE WHEN EXCLUDED.data->>'error' IS NULL
                        THEN EXCLUDED.data->'last_success' ELSE snapshots.data->'last_success' END),
                    refreshed_at = now()""",
               (Jsonb({"error": error, "last_success": datetime.now(UTC).isoformat() if not error else None}),))


def completed_hours(calendar, now):
    hours = []
    for session in calendar:
        start = session.open.replace(tzinfo=EXCHANGE_TZ).astimezone(UTC)
        end = session.close.replace(tzinfo=EXCHANGE_TZ).astimezone(UTC)
        while start + HOUR <= min(end, now):
            hours.append(start)
            start += HOUR
    return sorted(hours)


def run_status(db, slot, status, detail, outcomes=None):
    if outcomes:
        detail += "".join(f"\n{symbol} · {reason}" for symbol, reason in sorted(outcomes.items()))
    db.execute("UPDATE hourly_runs SET status=%s, detail=%s WHERE slot=%s", (status, detail, slot))


def submit(db, broker, slot, day, symbol, side, price, quantity, recycled, *, reason=None):
    order_id = f"hourly-{int(slot.timestamp())}-{symbol}"
    if side == "buy":
        reason = "20-hour SMA crossed above the 50-hour SMA."
    elif not reason:
        raise ValueError("Sell requires an exit reason")
    with db.transaction():
        if db.execute("SELECT paused FROM controls WHERE id=1 FOR UPDATE").fetchone()["paused"]:
            return "skipped"
        row = db.execute("""INSERT INTO hourly_orders
            (client_id, slot, trade_date, symbol, side, limit_price, quantity, recycled, reason)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT DO NOTHING RETURNING *""",
            (order_id, slot, day, symbol, side, price, quantity, recycled, reason)).fetchone()
        if not row:
            return "skipped"
        db.execute("""INSERT INTO hourly_order_events (client_id, status, filled_qty, filled_value)
                      VALUES (%s,'submission_unknown',0,0)""", (order_id,))
    with db.transaction():
        lock_order(db, order_id)
        paused = db.execute("SELECT paused FROM controls WHERE id=1").fetchone()["paused"]
        row = db.execute("SELECT * FROM hourly_orders WHERE client_id=%s", (order_id,)).fetchone()
        if row["status"] != "submission_unknown":
            return "skipped"
        if paused:
            save_order(db, row, {"client_order_id": order_id, "status": "canceled", "id": None, "filled_qty": 0})
            return "skipped"
        try:
            result = broker.submit({
                "id": order_id, "symbol": symbol, "side": side,
                "quantity": quantity, "limit_price": price,
                "time_in_force": "ioc" if side == "sell" else "day",
            })
        except APIError as error:
            if not definite_order_rejection(error):
                raise
            status = "rate_limited" if error.status_code == 429 else "rejected"
            save_order(db, row, {"client_order_id": order_id, "status": status, "id": None, "filled_qty": 0})
            audit(db, "hourly_broker_" + status, client_order_id=order_id, http_status=error.status_code)
            return status
        save_order(db, row, result)
    return "submitted"


def monitor(db, broker):
    # Evaluate each completed trading hour once, allowing the IEX bar time to arrive.
    now = datetime.now(UTC)
    clock = broker.get("clock")
    if not clock["is_open"] or not recent(timestamp(clock["timestamp"]), 15, now):
        return
    day = now.astimezone(EXCHANGE_TZ).date()
    current = broker.calendar(day, day)
    latest = completed_hours(current, now - timedelta(seconds=30))
    if not latest:
        return
    slot = latest[-1] + HOUR
    started = db.execute("""INSERT INTO hourly_runs VALUES (%s,'running','Checking hourly signals')
                            ON CONFLICT DO NOTHING RETURNING slot""", (slot,)).fetchone()
    if not started:
        return
    outcomes = {}
    try:
        evaluate(db, broker, day, slot, now, outcomes)
    except (APIError, RequestException, ValueError, KeyError):
        run_status(db, slot, "error", "Hourly run failed. Check Alpaca data and order sync status.", outcomes)
        raise


def evaluate(db, broker, day, slot, now, outcomes=None):
    if outcomes is None:
        outcomes = {}
    rows = db.execute("SELECT * FROM hourly_orders ORDER BY submitted_at, client_id").fetchall()
    _, _, balances = fill_accounting(rows)
    _, _, held = wallet(rows, day)
    holdings = {s for s, qty in held.items() if qty > 0}
    brief = db.execute("SELECT * FROM snapshots WHERE name='market_brief'").fetchone()
    fresh = brief and recent(brief["refreshed_at"], 7200, now)
    try:
        ideas = shortlist_market_brief(brief["data"])["shortlist"] if brief else []
    except (KeyError, TypeError, ValueError, ArithmeticError):
        fresh = False
        ideas = []
    watch = [idea["ticker"] for idea in ideas
             if idea["change_pct"] and 0 < idea["low"] < idea["high"]][:10]
    symbols = sorted(holdings | (set(watch) if fresh else set()))
    outcomes.update({s: "Skipped · stale recommendations" for s in watch})
    outcomes.update({s: "Skipped · run interrupted before evaluation" for s in symbols})
    if db.execute("SELECT paused FROM controls WHERE id=1").fetchone()["paused"]:
        run_status(db, slot, "skipped", "Trading paused",
                   {s: "Skipped · trading paused" for s in holdings | set(watch)})
        return
    if not symbols:
        reason = "No recommended tickers or bot positions" if fresh else "Recent recommendations unavailable"
        run_status(db, slot, "skipped", reason, outcomes)
        return
    calendar = broker.calendar(day - timedelta(days=30), day)
    starts = completed_hours(calendar, slot)[-51:]
    bars = broker.half_hour_bars(symbols, starts[0], slot) if starts else {}
    signals = {}
    exits = {}
    for symbol in symbols:
        closes = {bar.timestamp: decimal(bar.close) for bar in bars.get(symbol, [])}
        required = 50 if symbol in holdings else 51
        hours = starts[-required:]
        prices = []
        previous = None
        for start in starts:
            first, last = closes.get(start), closes.get(start + HALF_HOUR)
            if symbol in holdings:
                # Only carry a known close forward, never backfill from a future trade.
                previous = last if last is not None else first if first is not None else previous
            else:
                previous = last if first is not None else None
            if start in hours:
                prices.append(previous)
        if len(prices) < required or None in prices:
            outcomes[symbol] = f"Skipped · insufficient hourly prices (need {required})"
            continue
        if symbol in holdings:
            fresh_close = hours[-1] in closes or hours[-1] + HALF_HOUR in closes
            quantity, cost = balances.get(symbol, (Decimal(0), Decimal(0)))
            reason = exit_reason(prices, quantity, cost, fresh_close=fresh_close)
            if reason:
                exits[symbol] = reason
                signals[symbol] = "sell"
            elif not fresh_close:
                outcomes[symbol] = "Held · no bearish SMA. Price exits skipped because the latest hour had no IEX bar."
            elif quantity <= 0 or cost <= 0:
                outcomes[symbol] = "Held · no bearish SMA. Price exits skipped because bot cost is unavailable."
            else:
                outcomes[symbol] = "Held · no bearish SMA, take-profit or stop-loss signal"
        elif crossover(prices) == "buy":
            signals[symbol] = "buy"
        else:
            outcomes[symbol] = "Skipped · no new bullish crossover"
    signal_count = len(signals)
    for symbol in signals:
        outcomes[symbol] = "Skipped · run interrupted before submission"
    unavailable = 0
    limited = False
    for symbol in list(signals):
        try:
            asset = broker.get("assets/" + symbol)
        except APIError as error:
            if error.status_code == 429:
                limited = True
                for remaining in signals:
                    outcomes[remaining] = "Skipped · Alpaca rate limit during asset lookup"
                signals.clear()
                break
            if error.status_code != 404:
                raise
            outcomes[symbol] = "Skipped · asset unavailable or not tradable"
            unavailable += 1
            del signals[symbol]
            continue
        if not asset["tradable"] or asset["status"] != "active" or asset["class"] != "us_equity":
            outcomes[symbol] = "Skipped · asset unavailable or not tradable"
            unavailable += 1
            del signals[symbol]
    count = 0
    remaining_buys = sum(side == "buy" for side in signals.values())
    ordered = sorted(signals, key=lambda s: (signals[s] != "sell", s))
    for index, symbol in enumerate(ordered):
        side = signals[symbol]
        buy_slots = remaining_buys
        remaining_buys -= side == "buy"
        if any(row["symbol"] == symbol and row["status"] not in BROKER_TERMINAL for row in rows):
            outcomes[symbol] = "Skipped · pending bot order"
            continue
        clock = broker.get("clock")
        if not clock["is_open"] or timestamp(clock["next_close"]) <= datetime.now(UTC):
            for remaining in ordered[index:]:
                outcomes[remaining] = "Skipped · market closed"
            break
        position = next((p for p in broker.get("positions") if p["symbol"] == symbol), None)
        actual = decimal(position["qty"]) if position else Decimal(0)
        if actual != held[symbol] or actual < 0:
            outcomes[symbol] = "Skipped · broker position differs from bot holdings"
            continue
        open_orders = broker.get("orders", status="open", limit=500)
        if len(open_orders) == 500 or any(order["symbol"] == symbol for order in open_orders):
            outcomes[symbol] = "Skipped · open broker order or incomplete order list"
            continue
        quote = broker.quotes([symbol]).get(symbol)
        if not quote or not recent(timestamp(quote["timestamp"]), QUOTE_MAX_AGE):
            outcomes[symbol] = "Skipped · missing or stale quote"
            continue
        bid, ask = decimal(quote["bid"]), decimal(quote["ask"])
        if not 0 < bid <= ask:
            outcomes[symbol] = "Skipped · invalid bid or ask"
            continue
        price = ask if side == "buy" else bid
        price = price.quantize(Decimal(".01") if price >= 1 else Decimal(".0001"),
                               rounding=ROUND_UP if side == "buy" else ROUND_DOWN)
        if price <= 0:
            outcomes[symbol] = "Skipped · invalid limit price"
            continue
        rows = db.execute("SELECT * FROM hourly_orders").fetchall()
        recycled, capacity, _ = wallet(rows, day)
        if side == "buy":
            account = broker.get("account")
            if account["trading_blocked"] or account["account_blocked"]:
                for remaining in ordered[index:]:
                    outcomes[remaining] = "Skipped · account blocked"
                break
            available = min(recycled + capacity, decimal(account["cash"]), decimal(account["buying_power"]))
            quantity = (available / buy_slots / price).to_integral_value(rounding=ROUND_DOWN)
        else:
            quantity = actual
        if quantity <= 0:
            outcomes[symbol] = "Skipped · insufficient budget for one share"
        elif not recent(timestamp(quote["timestamp"]), QUOTE_MAX_AGE):
            outcomes[symbol] = "Skipped · quote expired before submission"
        else:
            reuse = min(recycled, quantity * price) if side == "buy" else Decimal(0)
            outcomes[symbol] = "Submission uncertain · check order status"
            result = submit(db, broker, slot, day, symbol, side, price, quantity, reuse,
                            reason=exits.get(symbol))
            outcomes[symbol] = {
                "submitted": f"{side.upper()} submitted",
                "skipped": "Skipped · paused or order already recorded",
                "rejected": "Rejected · Alpaca declined the order",
                "rate_limited": "Rate limited · order not accepted",
            }[result]
            if symbol in exits:
                outcomes[symbol] += " · " + exits[symbol]
            if result == "rate_limited":
                for remaining in ordered[index + 1:]:
                    outcomes[remaining] = "Skipped · Alpaca rate limit"
                limited = True
                break
            count += result == "submitted"
    detail = f"{signal_count} signals, {count} orders submitted"
    if not fresh:
        detail += " · Recommendations unavailable or stale. Holdings only."
    if unavailable:
        detail += f", {unavailable} unavailable or ineligible assets skipped"
    if limited:
        detail += ". Alpaca rate limit reached. Remaining signals were skipped this hour."
    run_status(db, slot, "completed", detail, outcomes)
