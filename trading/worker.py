import hashlib
import json
import logging
import os
import re
import time
from datetime import UTC, datetime
from threading import Thread

import httpx
import psycopg
from alpaca.common.exceptions import APIError
from requests.exceptions import RequestException
from psycopg.types.json import Jsonb

from trading.alpaca import EXCHANGE_TZ, PaperBroker, definite_order_rejection
from trading.common import BROKER_TERMINAL, QUOTE_MAX_AGE, audit, connect, decimal, lock_order, recent, timestamp

LOG = logging.getLogger(__name__)
BROKER_ERRORS = (APIError, RequestException, httpx.HTTPError, ValueError, KeyError)


def policy_from_env():
    configured = os.environ.get("SYMBOLS", "").strip()
    if not configured:
        return None
    symbols = sorted(set(configured.upper().replace(" ", "").split(",")))
    if len(symbols) > 50 or any(not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,14}", s) for s in symbols):
        raise ValueError("SYMBOLS must contain 1 to 50 valid symbols")
    policy = {
        "symbols": symbols, "max_order": decimal(os.environ["MAX_ORDER_USD"]),
        "max_daily": decimal(os.environ["MAX_DAILY_USD"]),
        "max_position": decimal(os.environ["MAX_POSITION_USD"]),
    }
    if min(policy["max_order"], policy["max_daily"], policy["max_position"]) <= 0:
        raise ValueError("All risk limits must be positive")
    return policy


def risk_reason(order, policy, clock, asset, quote, account, positions, open_orders, daily, now):
    symbol = order["symbol"]
    if order["expires_at"] <= now:
        return "Proposal expired"
    if not clock["is_open"] or not recent(timestamp(clock["timestamp"]), 15, now):
        return "Regular market session is closed or market clock is stale"
    if account["trading_blocked"] or account["account_blocked"]:
        return "Broker account is blocked"
    if symbol not in policy["symbols"] or not asset["tradable"] or asset["class"] != "us_equity":
        return "Symbol is outside the approved universe"
    if not quote or not recent(timestamp(quote["timestamp"]), QUOTE_MAX_AGE, now):
        return "Fresh quote unavailable"
    bid, ask = decimal(quote["bid"]), decimal(quote["ask"])
    if not 0 < bid <= ask:
        return "Invalid market quote"
    price = order["limit_price"]
    if price < bid * decimal("0.98") or price > ask * decimal("1.02"):
        return "Limit price is outside the permitted quote band"
    notional = price * order["quantity"]
    if notional > policy["max_order"] or daily + notional > policy["max_daily"]:
        return "Order or daily limit exceeded"
    if len(open_orders) >= 500 or any(o["type"] != "limit" or o["qty"] is None for o in open_orders):
        return "Open orders cannot be fully valued"
    position = next((p for p in positions if p["symbol"] == symbol), None)
    held = decimal(position["qty"]) if position else 0
    if held < 0:
        return "Existing short position"
    remaining = [(o, max(0, decimal(o["qty"]) - decimal(o["filled_qty"]))) for o in open_orders]
    if order["side"] == "sell":
        reserved = sum(qty for o, qty in remaining if o["side"] == "sell" and o["symbol"] == symbol)
        if order["quantity"] > held - reserved:
            return "Insufficient unreserved shares"
    else:
        buys = [(o, qty) for o, qty in remaining if o["side"] == "buy"]
        cash_reserved = sum(qty * decimal(o["limit_price"]) for o, qty in buys)
        if notional > min(decimal(account["cash"]) - cash_reserved, decimal(account["buying_power"])):
            return "Insufficient unreserved cash"
        exposure = (
            held * ask + order["quantity"] * max(ask, price)
            + sum(qty * max(ask, decimal(o["limit_price"])) for o, qty in buys if o["symbol"] == symbol)
        )
        if exposure > policy["max_position"]:
            return "Position limit exceeded"
    return None


def lock_controls(db):
    return db.execute("SELECT paused FROM controls WHERE id = 1 FOR UPDATE").fetchone()["paused"]


def block(db, proposal_id, reason):
    db.execute(
        "UPDATE orders SET status = 'blocked', detail = %s WHERE proposal_id = %s",
        (reason, proposal_id),
    )
    audit(db, "blocked", proposal_id, reason=reason)


def save_broker_state(db, proposal_id, broker_order):
    row = db.execute("SELECT * FROM orders WHERE proposal_id = %s", (proposal_id,)).fetchone()
    if broker_order["client_order_id"] != str(proposal_id):
        raise ValueError("Broker returned an unexpected client order ID")
    status = broker_order["status"]
    if status in ("done_for_day", "pending_replace"):
        status = "open"
    filled = decimal(broker_order["filled_qty"])
    avg = broker_order.get("filled_avg_price")
    avg = decimal(avg) if avg is not None else None
    if (status, filled, avg, broker_order["id"]) != (
        row["status"], row["filled_qty"], row["filled_avg_price"], row["broker_order_id"]
    ):
        db.execute(
            """UPDATE orders SET status = %s, broker_order_id = %s, filled_qty = %s,
                      filled_avg_price = %s, detail = NULL WHERE proposal_id = %s""",
            (status, broker_order["id"], filled, avg, proposal_id),
        )
        audit(db, "broker_status", proposal_id, status=status, broker_order_id=broker_order["id"],
              filled_qty=str(filled), filled_avg_price=str(avg) if avg is not None else None)


def reconcile(db, broker):
    rows = db.execute(
        """SELECT * FROM orders WHERE status NOT IN
           ('queued', 'blocked', 'filled', 'canceled', 'expired', 'rejected', 'replaced')"""
    ).fetchall()
    for row in rows:
        proposal_id = row["proposal_id"]
        missing = False
        try:
            observed = broker.get("orders:by_client_order_id", client_order_id=str(proposal_id))
        except (APIError, httpx.HTTPStatusError) as error:
            status = error.status_code if isinstance(error, APIError) else error.response.status_code
            if status != 404 or row["status"] != "submission_unknown":
                raise
            missing = True
        with db.transaction():
            lock_controls(db)
            row = db.execute("SELECT * FROM orders WHERE proposal_id=%s", (proposal_id,)).fetchone()
            if row["status"] in BROKER_TERMINAL:
                continue
            if missing:
                if row["status"] == "submission_unknown":
                    db.execute("UPDATE controls SET paused = true WHERE id = 1 AND NOT paused")
                continue
            save_broker_state(db, proposal_id, observed)
        if row["cancel_requested"] and observed["status"] not in (*BROKER_TERMINAL, "pending_cancel"):
            try:
                broker.cancel(observed["id"])
            except (APIError, httpx.HTTPStatusError) as error:
                if (error.status_code if isinstance(error, APIError) else error.response.status_code) not in (404, 422):
                    raise
                # A fill or cancellation can win the race. Poll for the final broker state.


def refresh_snapshots(db, broker, symbols):
    account = broker.get("account")
    positions = broker.get("positions")
    quotes = broker.quotes(symbols) if symbols else {}
    portfolio = {
        "mode": "paper", "currency": account["currency"], "cash": account["cash"],
        "equity": account["equity"], "timestamp": datetime.now(UTC).isoformat(),
        "positions": [
            {k: p[k] for k in ("symbol", "qty", "market_value", "avg_entry_price")} for p in positions
        ],
    }
    with db.transaction():
        store_snapshot(db, "portfolio", portfolio)
        store_snapshot(db, "quotes", quotes)


def store_snapshot(db, name, data):
    db.execute(
        """INSERT INTO snapshots (name, data) VALUES (%s, %s)
           ON CONFLICT (name) DO UPDATE SET data = EXCLUDED.data, refreshed_at = now()""",
        (name, Jsonb(data)),
    )


def rank_market_bars(bars, now):
    latest = max((series[-1]["date_et"] for series in bars.values() if series), default=None)
    if latest is None or (now.astimezone(EXCHANGE_TZ).date() - datetime.fromisoformat(latest).date()).days > 7:
        raise ValueError("No recent completed NYSE-listed session")
    active = [(symbol, series) for symbol, series in bars.items() if series and series[-1]["date_et"] == latest]
    ranked = sorted(active, key=lambda item: (-item[1][-1]["volume"], item[0]))[:100]
    return latest, [{"symbol": symbol, "recent_bars": series[-3:]} for symbol, series in ranked]


def refresh_market_brief(db, broker):
    now = datetime.now(UTC)
    assets = broker.get("assets", status="active", asset_class="us_equity", exchange="NYSE")
    symbols = sorted({asset["symbol"] for asset in assets if asset["exchange"] == "NYSE"})
    bars = {}
    for offset in range(0, len(symbols), 200):
        bars.update(broker.daily_bars(symbols[offset:offset + 200], now))
    session, ranked = rank_market_bars(bars, now)
    store_snapshot(db, "market_brief", {
        "listing_exchange": "NYSE", "ranked_by": "latest completed session IEX share volume",
        "feed": "Alpaca IEX", "currency": "USD", "retrieved_at": now.isoformat(),
        "session_date_et": session, "ranked": ranked,
    })


def process_order(db, broker, policy):
    with db.transaction():
        paused = lock_controls(db)
        db.execute(
            """WITH stopped AS (
                   UPDATE orders o SET status = 'blocked',
                       detail = CASE WHEN o.cancel_requested THEN 'Canceled before submission'
                                     ELSE 'Proposal expired' END
                   FROM proposals p WHERE o.proposal_id = p.id AND o.status = 'queued'
                     AND (o.cancel_requested OR p.expires_at <= clock_timestamp())
                   RETURNING o.proposal_id, o.detail
               )
               INSERT INTO audit (proposal_id, event, data)
               SELECT proposal_id, 'blocked', jsonb_build_object('reason', detail) FROM stopped"""
        )
        if paused or db.execute("SELECT 1 FROM orders WHERE status = 'submission_unknown'").fetchone():
            return
        order = db.execute(
            """SELECT p.* FROM orders o JOIN proposals p ON p.id = o.proposal_id
               JOIN decisions d ON d.proposal_id = p.id AND d.approved
               WHERE o.status = 'queued' ORDER BY d.decided_at, p.id LIMIT 1"""
        ).fetchone()
        if order is None:
            return
        proposal_id = order["id"]
        if order["symbol"] not in policy["symbols"]:
            block(db, proposal_id, "Symbol is outside the approved universe")
            return
    clock = broker.get("clock")
    open_orders = broker.get("orders", status="open", limit=500) if clock["is_open"] else []
    positions = broker.get("positions") if clock["is_open"] else []
    account = broker.get("account") if clock["is_open"] else None
    asset = broker.get("assets/" + order["symbol"]) if clock["is_open"] else None
    quote = broker.quotes([order["symbol"]]).get(order["symbol"]) if clock["is_open"] else None
    with db.transaction():
        if lock_controls(db):
            return
        row = db.execute("SELECT status, cancel_requested FROM orders WHERE proposal_id=%s", (proposal_id,)).fetchone()
        if row["status"] != "queued" or row["cancel_requested"]:
            return
        if not clock["is_open"]:
            block(db, proposal_id, "Regular market session is closed")
            return
        now = datetime.now(UTC)
        trade_date = now.astimezone(EXCHANGE_TZ).date()
        daily = db.execute(
            """SELECT COALESCE(sum(p.quantity * p.limit_price), 0) AS total
               FROM orders o JOIN proposals p ON p.id = o.proposal_id
               WHERE (o.submission_at AT TIME ZONE 'America/New_York')::date = %s
                 AND (o.status NOT IN ('blocked', 'rejected') OR o.filled_qty > 0)""",
            (trade_date,),
        ).fetchone()["total"]
        reason = risk_reason(order, policy, clock, asset, quote, account, positions, open_orders, daily, now)
        if reason:
            block(db, proposal_id, reason)
            return
        effective_policy = json.dumps(policy, default=str, sort_keys=True)
        db.execute(
            """UPDATE orders SET status = 'submission_unknown', submission_at = clock_timestamp(),
                      detail = 'Awaiting broker confirmation' WHERE proposal_id = %s""",
            (proposal_id,),
        )
        audit(db, "risk_accepted", proposal_id, client_order_id=str(proposal_id),
              policy_version=hashlib.sha256(effective_policy.encode()).hexdigest(),
              policy=json.loads(effective_policy), quote=quote)
    # Commit the client ID and intent before making any external side effect.
    with db.transaction():
        lock_order(db, proposal_id)
        paused = db.execute("SELECT paused FROM controls WHERE id=1").fetchone()["paused"]
        row = db.execute("SELECT status, cancel_requested FROM orders WHERE proposal_id = %s", (proposal_id,)).fetchone()
        now = datetime.now(UTC)
        if row["status"] != "submission_unknown":
            return
        if paused or row["cancel_requested"] or order["expires_at"] <= now:
            block(db, proposal_id, "Submission paused, canceled, or expired")
            return
        if not recent(timestamp(quote["timestamp"]), QUOTE_MAX_AGE, now):
            block(db, proposal_id, "Quote expired before submission")
            return
        if not recent(timestamp(clock["timestamp"]), 15, now) or timestamp(clock["next_close"]) <= now:
            block(db, proposal_id, "Market clock expired or session closed before submission")
            return
        try:
            result = broker.submit(order)
            save_broker_state(db, proposal_id, result)
        except BROKER_ERRORS as error:
            if isinstance(error, APIError) and definite_order_rejection(error):
                db.execute(
                    "UPDATE orders SET status='rejected', detail=%s WHERE proposal_id=%s",
                    (f"Alpaca rejected the submission (HTTP {error.status_code})", proposal_id),
                )
                audit(db, "broker_rejected", proposal_id, http_status=error.status_code)
            else:
                db.execute("UPDATE controls SET paused = true WHERE id = 1")
                audit(db, "submission_unknown", proposal_id, error=type(error).__name__)


def main():
    logging.basicConfig(level=logging.INFO)
    policy = policy_from_env()
    hourly_enabled = os.getenv("AUTO_PAPER_ENABLED") == "true"
    if hourly_enabled and policy:
        raise ValueError("Hourly execution requires a dedicated paper account in auto-only mode")
    from trading.hourly import monitor, sync_orders

    broker = PaperBroker()
    webhook = os.getenv("SLACK_WEBHOOK_URL")
    notifier = None
    while True:
        try:
            with connect() as db:
                db.autocommit = True
                lock = db.execute("SELECT pg_try_advisory_lock(94812376) AS acquired").fetchone()
                if lock["acquired"]:
                    if hourly_enabled:
                        db.execute("""UPDATE hourly_runs SET status='error', detail='Worker interrupted during run'
                                      WHERE status='running'""")
                    next_brief_refresh = 0
                    while True:
                        if hourly_enabled and webhook and (notifier is None or not notifier.is_alive()):
                            from trading import slack

                            if notifier is not None:
                                LOG.warning("Restarting stopped Slack notifier")
                            slack.initialize(db)
                            notifier = Thread(target=slack.notify, args=(webhook,), daemon=True)
                            notifier.start()
                        try:
                            refresh_snapshots(db, broker, policy["symbols"] if policy else [])
                        except BROKER_ERRORS as error:
                            LOG.warning("Paper snapshots failed (%s)", type(error).__name__)
                        try:
                            reconcile(db, broker)
                            if policy:
                                process_order(db, broker, policy)
                        except BROKER_ERRORS as error:
                            LOG.warning("Proposal order cycle failed (%s)", type(error).__name__)
                        if hourly_enabled:
                            try:
                                sync_orders(db, broker)
                                monitor(db, broker)
                            except BROKER_ERRORS as error:
                                LOG.warning("Hourly execution cycle failed (%s)", type(error).__name__)
                        if time.monotonic() >= next_brief_refresh:
                            try:
                                refresh_market_brief(db, broker)
                                next_brief_refresh = time.monotonic() + 1800
                            except BROKER_ERRORS as error:
                                LOG.warning("Historical data refresh failed (%s)", type(error).__name__)
                                next_brief_refresh = time.monotonic() + 60
                        time.sleep(5)
        except psycopg.Error as error:
            LOG.warning("Database connection interrupted (%s)", type(error).__name__)
        time.sleep(5)


if __name__ == "__main__":
    main()
