import hmac
import os
import re
from typing import Literal
from uuid import UUID, uuid4

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import PlainTextResponse

from trading.common import QUOTE_MAX_AGE, SNAPSHOT_MAX_AGE, connect, decimal, recent, timestamp

server = FastMCP(
    "Investment", stateless_http=True, json_response=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:8765", "localhost:8765"],
        allowed_origins=["http://127.0.0.1:8765", "http://localhost:8765"],
    ),
)


def snapshot(db, name, max_age=SNAPSHOT_MAX_AGE):
    row = db.execute(
        "SELECT data, refreshed_at FROM snapshots WHERE name = %s", (name,)
    ).fetchone()
    if row is None or not recent(row["refreshed_at"], max_age):
        raise ValueError("Data unavailable or stale")
    return row["data"]


def quote(db, symbol):
    data = snapshot(db, "quotes").get(symbol.strip().upper())
    if data is None or not recent(timestamp(data["timestamp"]), QUOTE_MAX_AGE):
        raise ValueError("Fresh quote unavailable for this symbol")
    return data


@server.tool()
def get_quote(symbol: str) -> dict:
    """Get the latest timestamped bid and ask for an allowlisted symbol."""
    with connect() as db:
        try:
            return quote(db, symbol)
        except ValueError:
            return {"status": "unavailable", "symbol": symbol.strip().upper(),
                    "reason": "No fresh quote for this symbol in the configured trading allowlist"}


@server.tool()
def get_portfolio() -> dict:
    """Get the latest paper cash and positions with a snapshot timestamp."""
    with connect() as db:
        return snapshot(db, "portfolio")


def shortlist_market_brief(brief):
    candidates = []
    for item in brief["ranked"]:
        bars = item["recent_bars"]
        if len(bars) < 2:
            continue
        previous, latest = bars[-2:]
        prior_close = decimal(previous["close"])
        if prior_close <= 0 or decimal(latest["close"]) <= 0:
            continue
        change = 100 * (decimal(latest["close"]) / prior_close - 1)
        candidates.append((abs(change), latest["volume"], item["symbol"], {
            "ticker": item["symbol"], "close": latest["close"], "change_pct": float(round(change, 2)),
            "open": latest["open"], "high": latest["high"], "low": latest["low"],
            "volume": latest["volume"], "prior_volume": previous["volume"],
        }))
    candidates.sort(key=lambda row: (-row[0], -row[1], row[2]))
    return {
        "session_date_et": brief["session_date_et"],
        "source": brief["feed"], "screened_count": len(brief["ranked"]),
        "eligible_count": len(candidates),
        "shortlist": [candidate for _, _, _, candidate in candidates[:12]],
    }


@server.tool()
def get_market_brief() -> dict:
    """Screen up to 100 active NYSE listings and return the strongest close-to-close movers."""
    with connect() as db:
        return shortlist_market_brief(snapshot(db, "market_brief", max_age=7200))


@server.tool()
def propose_order(
    symbol: str, side: Literal["buy", "sell"], quantity: int, limit_price: str, rationale: str
) -> dict:
    """Create a five-minute paper order proposal for owner approval. Price is a USD decimal string."""
    symbol = symbol.strip().upper()
    price = decimal(limit_price)
    if (
        not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,14}", symbol)
        or not 1 <= quantity <= 1_000_000
        or not 0 < price < 10_000_000_000
        or price != round(price, 2)
        or not 1 <= len(rationale.strip()) <= 2000
    ):
        raise ValueError("Invalid symbol, quantity, limit price, or rationale")
    proposal_id = uuid4()
    with connect() as db:
        quoted_at = quote(db, symbol)["timestamp"]
        row = db.execute(
            """INSERT INTO proposals
                 (id, symbol, side, quantity, limit_price, rationale, quote_timestamp)
               VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING expires_at""",
            (proposal_id, symbol, side, quantity, price, rationale, timestamp(quoted_at)),
        ).fetchone()
    return {
        "proposal_id": str(proposal_id), "mode": "paper", "status": "pending_approval",
        "expires_at": row["expires_at"].isoformat(),
        "limit_notional_usd": str(price * quantity),
        "approval_url": f'{os.getenv("APPROVAL_URL", "http://localhost:8766")}/proposals/{proposal_id}',
    }


@server.tool()
def get_order_status(proposal_id: UUID) -> dict:
    """Read approval, submission, and fill status for a paper proposal."""
    with connect() as db:
        row = db.execute(
            """SELECT CASE
                     WHEN o.status IS NOT NULL THEN o.status
                     WHEN d.approved IS FALSE THEN 'rejected_by_owner'
                     WHEN p.expires_at <= now() THEN 'expired'
                     ELSE 'pending_approval'
                   END AS status, o.broker_order_id, o.filled_qty::text, o.filled_avg_price::text,
                   o.detail
               FROM proposals p LEFT JOIN decisions d ON d.proposal_id = p.id
               LEFT JOIN orders o ON o.proposal_id = p.id WHERE p.id = %s""",
            (proposal_id,),
        ).fetchone()
    if row is None:
        raise ValueError("Proposal not found")
    return {"mode": "paper", **row}


upstream = server.streamable_http_app()


async def app(scope, receive, send):
    if scope["type"] == "http":
        expected = b"Bearer " + os.environ["MCP_TOKEN"].encode()
        supplied = dict(scope["headers"]).get(b"authorization", b"")
        if not hmac.compare_digest(supplied, expected):
            await PlainTextResponse("Unauthorized", 401)(scope, receive, send)
            return
    await upstream(scope, receive, send)
