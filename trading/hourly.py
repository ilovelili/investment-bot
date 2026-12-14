"""Hourly SMA execution and a fill-backed wallet for the paper worker."""
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal

from alpaca.common.exceptions import APIError
from psycopg.types.json import Jsonb
from requests.exceptions import RequestException

from trading.alpaca import EXCHANGE_TZ, definite_order_rejection
from trading.common import BROKER_TERMINAL, QUOTE_MAX_AGE, audit, decimal, lock_order, recent, timestamp
from trading.mcp_server import shortlist_market_brief

DAILY_LIMIT = Decimal("3000")
MONTHLY_LIMIT = Decimal("10000")
HOUR = timedelta(hours=1)
HALF_HOUR = timedelta(minutes=30)


def crossover(closes):
    if len(closes) < 51:
        return None
    current = sum(closes[-20:]) * 5 - sum(closes[-50:]) * 2
    previous = sum(closes[-21:-1]) * 5 - sum(closes[-51:-1]) * 2
    if previous <= 0 < current:
        return "buy"
    if previous >= 0 > current:
        return "sell"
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


def run_status(db, slot, status, detail):
    db.execute("UPDATE hourly_runs SET status=%s, detail=%s WHERE slot=%s", (status, detail, slot))


def submit(db, broker, slot, day, symbol, side, price, quantity, recycled):
    order_id = f"hourly-{int(slot.timestamp())}-{symbol}"
    reason = f"20-hour SMA crossed {'above' if side == 'buy' else 'below'} the 50-hour SMA."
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
            })
        except APIError as error:
            if not definite_order_rejection(error):
                raise
            save_order(db, row, {"client_order_id": order_id, "status": "rejected", "id": None, "filled_qty": 0})
            audit(db, "hourly_broker_rejected", client_order_id=order_id, http_status=error.status_code)
            return "rate_limited" if error.status_code == 429 else "rejected"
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
    try:
        evaluate(db, broker, day, slot, now)
    except (APIError, RequestException, ValueError, KeyError):
        run_status(db, slot, "error", "Hourly run failed. Check Alpaca data and order sync status.")
        raise


def evaluate(db, broker, day, slot, now):
    brief = db.execute("SELECT * FROM snapshots WHERE name='market_brief'").fetchone()
    if not brief or not recent(brief["refreshed_at"], 7200, now):
        run_status(db, slot, "skipped", "Recent recommendations unavailable")
        return
    if db.execute("SELECT paused FROM controls WHERE id=1").fetchone()["paused"]:
        run_status(db, slot, "skipped", "Trading paused")
        return
    rows = db.execute("SELECT * FROM hourly_orders").fetchall()
    _, _, held = wallet(rows, day)
    watch = [idea["ticker"] for idea in shortlist_market_brief(brief["data"])["shortlist"]
             if idea["change_pct"] and 0 < idea["low"] < idea["high"]][:10]
    symbols = sorted(set(watch) | {s for s, qty in held.items() if qty > 0})
    if not symbols:
        run_status(db, slot, "skipped", "No recommended tickers or bot positions")
        return
    calendar = broker.calendar(day - timedelta(days=30), day)
    starts = completed_hours(calendar, slot)[-51:]
    bars = broker.half_hour_bars(symbols, starts[0], slot)
    signals = {}
    complete = 0
    for symbol, series in bars.items():
        closes = {bar.timestamp: decimal(bar.close) for bar in series}
        if all(start in closes and start + HALF_HOUR in closes for start in starts):
            complete += 1
            signal = crossover([closes[start + HALF_HOUR] for start in starts])
            if signal:
                signals[symbol] = signal
    if not complete:
        run_status(db, slot, "skipped", "No symbols had 51 complete hourly bars")
        return
    signal_count = len(signals)
    for symbol in list(signals):
        try:
            asset = broker.get("assets/" + symbol)
        except APIError as error:
            if error.status_code != 404:
                raise
            del signals[symbol]
            continue
        if not asset["tradable"] or asset["status"] != "active" or asset["class"] != "us_equity":
            del signals[symbol]
    unavailable = signal_count - len(signals)
    count = 0
    limited = False
    remaining_buys = sum(side == "buy" for side in signals.values())
    for symbol in sorted(signals, key=lambda s: (signals[s] != "sell", s)):
        side = signals[symbol]
        buy_slots = remaining_buys
        remaining_buys -= side == "buy"
        if any(row["symbol"] == symbol and row["status"] not in BROKER_TERMINAL for row in rows):
            continue
        clock = broker.get("clock")
        if not clock["is_open"] or timestamp(clock["next_close"]) <= datetime.now(UTC):
            break
        position = next((p for p in broker.get("positions") if p["symbol"] == symbol), None)
        actual = decimal(position["qty"]) if position else Decimal(0)
        if actual != held[symbol] or actual < 0:
            continue
        if (side == "buy" and (actual or symbol not in watch)) or (side == "sell" and not actual):
            continue
        open_orders = broker.get("orders", status="open", limit=500)
        if len(open_orders) == 500 or any(order["symbol"] == symbol for order in open_orders):
            continue
        quote = broker.quotes([symbol]).get(symbol)
        if not quote or not recent(timestamp(quote["timestamp"]), QUOTE_MAX_AGE):
            continue
        bid, ask = decimal(quote["bid"]), decimal(quote["ask"])
        if not 0 < bid <= ask:
            continue
        price = ask if side == "buy" else bid
        price = price.quantize(Decimal(".01") if price >= 1 else Decimal(".0001"),
                               rounding=ROUND_UP if side == "buy" else ROUND_DOWN)
        if price <= 0:
            continue
        rows = db.execute("SELECT * FROM hourly_orders").fetchall()
        recycled, capacity, _ = wallet(rows, day)
        if side == "buy":
            account = broker.get("account")
            if account["trading_blocked"] or account["account_blocked"]:
                break
            available = min(recycled + capacity, decimal(account["cash"]), decimal(account["buying_power"]))
            quantity = (available / buy_slots / price).to_integral_value(rounding=ROUND_DOWN)
        else:
            quantity = actual
        if quantity > 0 and recent(timestamp(quote["timestamp"]), QUOTE_MAX_AGE):
            reuse = min(recycled, quantity * price) if side == "buy" else Decimal(0)
            result = submit(db, broker, slot, day, symbol, side, price, quantity, reuse)
            if result == "rate_limited":
                limited = True
                break
            count += result == "submitted"
    detail = f"{signal_count} crossover signals, {count} orders submitted"
    if unavailable:
        detail += f", {unavailable} unavailable or ineligible assets skipped"
    if limited:
        detail += ". Alpaca rate-limited an order. Remaining signals were skipped this hour."
    run_status(db, slot, "completed", detail)
