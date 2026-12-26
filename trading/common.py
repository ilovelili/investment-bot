import os
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

BROKER_TERMINAL = ("filled", "canceled", "expired", "rejected", "rate_limited", "replaced")
QUOTE_MAX_AGE = 60
SNAPSHOT_MAX_AGE = 30


def connect():
    return psycopg.connect(
        host=os.getenv("PGHOST", "db"), dbname=os.getenv("PGDATABASE", "trading"),
        connect_timeout=5,
        row_factory=dict_row,
    )


def audit(db, event, proposal_id=None, **data):
    db.execute(
        "INSERT INTO audit (proposal_id, event, data) VALUES (%s, %s, %s)",
        (proposal_id, event, Jsonb(data)),
    )


def decimal(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("Invalid decimal value") from None
    if not number.is_finite():
        raise ValueError("Decimal value must be finite")
    return number


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def recent(at, max_age, now=None):
    return -2 <= ((now or datetime.now(UTC)) - at).total_seconds() <= max_age



def lock_order(db, client_id):
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(client_id),))


def fill_accounting(orders):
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
    return realized, incomplete, balances
