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
