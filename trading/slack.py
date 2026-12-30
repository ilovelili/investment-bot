"""Deliver recorded hourly order updates independently of the trading loop."""
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from psycopg.types.json import Jsonb

from trading.common import connect

LOG = logging.getLogger(__name__)
JST = ZoneInfo("Asia/Tokyo")
COMMIT_DELAY = timedelta(seconds=10)


def message(event):
    status = event["status"].replace("_", " ").upper()
    if status == "SUBMISSION UNKNOWN":
        status = "SUBMISSION UNKNOWN · CHECK ALPACA" if event.get("unresolved") else "SUBMITTING"
    when = event["observed_at"].astimezone(JST).strftime("%Y-%m-%d %H:%M:%S JST")
    filled = event["filled_qty"]
    fill = f"{filled:g}/{event['quantity']:g} shares filled"
    if filled:
        fill += f" at ${event['filled_value'] / filled:,.4f} avg"
    return (
        f"*Alpaca Paper · {event['side'].upper()} {event['symbol']} · {status}*\n"
        f"Limit ${event['limit_price']:g} · {fill}\n"
        f"Reason: {event['reason']}\n{when} · {event['client_id']}"
    )


def initialize(db):
    # First activation starts now. Restarts resume from the last acknowledged event.
    db.execute("""INSERT INTO snapshots (name, data)
                  VALUES ('slack_cursor', jsonb_build_object('at', clock_timestamp(), 'id', ''))
                  ON CONFLICT (name) DO NOTHING""")


def deliver(db, url):
    # Keep the delivery lock separate from the trading lock. A disconnected
    # notifier releases it automatically when PostgreSQL closes the session.
    if not db.execute("SELECT pg_try_advisory_lock(94812377) AS acquired").fetchone()["acquired"]:
        return 5
    try:
        return deliver_batch(db, url)
    finally:
        db.execute("SELECT pg_advisory_unlock(94812377)")


def deliver_batch(db, url):
    cursor = db.execute("SELECT data FROM snapshots WHERE name='slack_cursor'").fetchone()["data"]
    events = db.execute("""
        SELECT e.*, o.symbol, o.side, o.limit_price, o.quantity, o.reason,
               o.status = 'submission_unknown' AND
               e.client_id = ANY (SELECT unnest(string_to_array(
                   replace(data->>'error', 'Verify unknown submissions in Alpaca: ', ''), ', '))
                   FROM snapshots WHERE name='hourly_sync')
               AS unresolved
        FROM hourly_order_events e JOIN hourly_orders o USING (client_id)
        WHERE (e.observed_at, e.client_id) > (%s, %s)
          AND e.observed_at < clock_timestamp() - %s
        ORDER BY e.observed_at, e.client_id LIMIT 20
    """, (datetime.fromisoformat(cursor["at"]), cursor["id"], COMMIT_DELAY)).fetchall()
    for event in events:
        try:
            text = message(event)
        except Exception as error:
            LOG.error("Slack formatting failed for %s (%s)", event["client_id"], type(error).__name__)
            text = f"Alpaca Paper · Order update for {event['client_id']}. Check Order History for details."
        response = requests.post(url, json={"text": text}, timeout=(3, 5), allow_redirects=False)
        if response.status_code != 200 or response.text.strip() != "ok":
            LOG.warning("Slack delivery failed (HTTP %s)", response.status_code)
            return 60
        cursor = {"at": event["observed_at"].isoformat(), "id": event["client_id"]}
        db.execute("UPDATE snapshots SET data=%s, refreshed_at=now() WHERE name='slack_cursor'",
                   (Jsonb(cursor),))
        time.sleep(1)
    return 5


def notify(url):
    while True:
        try:
            with connect() as db:
                db.autocommit = True
                while True:
                    time.sleep(deliver(db, url))
        except Exception as error:
            # Request exceptions can contain the secret webhook URL.
            LOG.warning("Slack delivery interrupted (%s)", type(error).__name__)
            time.sleep(60)
