import hashlib
import hmac
import os
from collections import OrderedDict
from math import ceil
from threading import Lock
from time import monotonic
from datetime import date, datetime
from zoneinfo import ZoneInfo
from html import escape
from pathlib import Path
from uuid import UUID
from urllib.parse import quote, urlencode

from alpaca.common.exceptions import APIError
from requests.exceptions import RequestException
from psycopg.errors import LockNotAvailable

from trading.alpaca import PaperBroker

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from markdown_it import MarkdownIt
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles

from trading.common import BROKER_TERMINAL, audit, connect, lock_order, recent
from trading.mcp_server import shortlist_market_brief

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
basic = HTTPBasic()
static = Path(__file__).with_name("static")
asset_versions = {name: hashlib.sha256((static / name).read_bytes()).hexdigest()[:12]
                  for name in ("trading.css", "trading.js", "pnl.js")}
app.mount("/assets", StaticFiles(directory=static), name="trading-assets")



login_failures = OrderedDict()
login_lock = Lock()
LOGIN_WINDOW_SECONDS = 300
LOGIN_FAILURE_LIMIT = 8


def owner(request: Request, credentials: HTTPBasicCredentials = Depends(basic)):
    # Caddy overwrites this header and the upstream port is loopback-only.
    client = request.headers.get("X-Dashboard-Client")
    correct = hmac.compare_digest(credentials.password.encode(), os.environ["OWNER_PASSWORD"].encode())
    user_matches = hmac.compare_digest(credentials.username.encode(), os.getenv("OWNER_USERNAME", "owner").encode())
    authenticated = user_matches and correct
    if client:
        with login_lock:
            now = monotonic()
            expires, attempts = login_failures.get(client, (now + LOGIN_WINDOW_SECONDS, 0))
            if expires <= now:
                expires, attempts = now + LOGIN_WINDOW_SECONDS, 0
            if attempts >= LOGIN_FAILURE_LIMIT:
                raise HTTPException(429, "Too many login attempts",
                                    headers={"Retry-After": str(ceil(expires - now))})
            if authenticated:
                login_failures.pop(client, None)
            else:
                login_failures[client] = (expires, attempts + 1)
                login_failures.move_to_end(client)
                if len(login_failures) > 4096:
                    login_failures.popitem(last=False)
    if not authenticated:
        raise HTTPException(401, "Owner login required", headers={"WWW-Authenticate": "Basic"})


guide_dir = Path(__file__).resolve().parents[1] / "docs" / "strategy"
guide_languages = {"en": "English", "ja": "日本語", "zh-CN": "简体中文"}


def strategy_guide(language, chart):
    if language not in guide_languages:
        raise HTTPException(404)
    suffix = "" if language == "en" else f".{language}"
    if chart is not None:
        if chart not in ("entry", "exits"):
            raise HTTPException(404)
        return FileResponse(guide_dir / f"{chart}{suffix}.png", media_type="image/png")

    source = (guide_dir / f"README{suffix}.md").read_text(encoding="utf-8")
    # The dashboard supplies its own language navigation and return links.
    lines = source.splitlines()
    title = lines[0].removeprefix("# ")
    content = "\n".join(line for line in lines[1:] if not line.startswith("["))
    markdown = MarkdownIt("commonmark", {"html": False}).enable("table")
    for name in ("entry", "exits"):
        content = content.replace(f"]({name}{suffix}.png)", f"](/trading?guide={language}&chart={name})")
    links = []
    for code, label in guide_languages.items():
        current = ' aria-current="page"' if code == language else ""
        links.append(f'<a href="/trading?guide={code}" lang="{code}"{current}>{label}</a>')
    body = f'<nav class="guide-languages" aria-label="Language">{"".join(links)}</nav>'
    body += f'<article class="strategy-guide">{markdown.render(content)}</article>'
    return page(escape(title), body, language=language)


@app.get("/trading", dependencies=[Depends(owner)])
def website(guide: str | None = None, chart: str | None = None):
    if guide is not None:
        return strategy_guide(guide, chart)
    page = (static / "index.html").read_text()
    for name, version in asset_versions.items():
        page = page.replace(f"/assets/{name}", f"/assets/{name}?v={version}")
    return HTMLResponse(page, headers={
        "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    })


def token():
    return hmac.digest(os.environ["OWNER_PASSWORD"].encode(), b"trading-approval-csrf", "sha256").hex()


def button(path, label):
    return (
        f'<form method="post" action="{path}">'
        f'<input type="hidden" name="csrf" value="{token()}"><button>{label}</button></form>'
    )


def release_time():
    stamp = os.getenv("RELEASED_AT")
    if not stamp:
        return ""
    try:
        released = datetime.fromisoformat(stamp).astimezone(ZoneInfo("Asia/Tokyo"))
    except (ValueError, OverflowError):
        return ""
    return f'<time datetime="{released.isoformat()}">Last release {released:%Y-%m-%d %H:%M} JST</time>'


def page(title, body, *, pnl_chart=False, language="en"):
    script = f'<script type="module" src="/assets/pnl.js?v={asset_versions["pnl.js"]}"></script>' if pnl_chart else ""
    return HTMLResponse(
        f"""<!doctype html><html lang="{language}"><meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>{title}</title>
        <link rel="stylesheet" href="/assets/trading.css?v={asset_versions["trading.css"]}">
        <main class="order-console">
          <nav aria-label="Trading">
            <a href="/trading" class="console-home">Automated Trading</a>
            <div><a href="/trading?guide=en">Strategy guide</a><a href="/trading/orders">Order history</a><a href="/trading/controls">Order controls</a>{release_time()}</div>
          </nav>
          <h1>{title}</h1>{body}
        </main>{script}</html>""",
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; img-src 'self'; style-src 'self'; "
            "script-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
        },
    )


def load(db, proposal_id):
    row = db.execute(
        """SELECT p.*, now() >= p.expires_at AS expired, d.approved,
                  o.status, o.cancel_requested, o.filled_qty, o.filled_avg_price,
                  o.broker_order_id, o.detail
           FROM proposals p LEFT JOIN decisions d ON d.proposal_id = p.id
           LEFT JOIN orders o ON o.proposal_id = p.id WHERE p.id = %s""",
        (proposal_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Proposal not found")
    return row


def current_ideas(db):
    row = db.execute("SELECT data, refreshed_at FROM snapshots WHERE name = 'market_brief'").fetchone()
    if row is None or not recent(row["refreshed_at"], 7200):
        raise HTTPException(410, "The latest market briefing is unavailable")
    entries = [item for item in shortlist_market_brief(row["data"])["shortlist"]
               if item["change_pct"] and 0 < item["low"] < item["high"]][:10]
    return row["data"]["session_date_et"], entries


def jst(value):
    return value.astimezone(ZoneInfo("Asia/Tokyo")).strftime("%Y-%m-%d %H:%M:%S JST") if value else "—"


@app.get("/trading/orders", dependencies=[Depends(owner)])
def order_history(request: Request, day: str = "", ticker: str = "", side: str = "", status: str = "",
                  selected: str = "", before: str = ""):
    from trading.hourly import STOP_LOSS, TAKE_PROFIT, wallet
    from trading.portfolio_history import position_details, realized_pnl
    from trading.alpaca import EXCHANGE_TZ

    try:
        day = date.fromisoformat(day) if day else None
        cursor = datetime.fromisoformat(before) if before else None
        if cursor and cursor.tzinfo is None:
            raise ValueError
    except ValueError:
        raise HTTPException(422, "Invalid history date or cursor") from None
    with connect() as db:
        rows = db.execute(
            """SELECT * FROM hourly_orders
               WHERE (%s::date IS NULL OR trade_date = %s)
                 AND (%s = '' OR symbol = %s)
                 AND (%s = '' OR side = %s)
                 AND (%s = '' OR status = %s)
                 AND (%s::timestamptz IS NULL OR submitted_at < %s)
               ORDER BY submitted_at DESC, client_id DESC LIMIT 101""",
            (day, day, ticker, ticker.upper(), side, side, status, status, cursor, cursor),
        ).fetchall()
        runs = db.execute("SELECT * FROM hourly_runs ORDER BY slot DESC LIMIT 10").fetchall()
        sync = db.execute("SELECT data FROM snapshots WHERE name='hourly_sync'").fetchone()
        ledger = db.execute("SELECT * FROM hourly_orders ORDER BY submitted_at, client_id").fetchall()
        portfolio = db.execute("SELECT data, refreshed_at FROM snapshots WHERE name='portfolio'").fetchone()
        events = db.execute("""SELECT * FROM hourly_order_events WHERE client_id = %s
                               ORDER BY observed_at""", (selected,)).fetchall() if selected else []
        detail = next((row for row in ledger if row["client_id"] == selected), None)

    def link(**extra):
        return escape("/trading/orders?" + urlencode(
            {"day": day.isoformat() if day else "", "ticker": ticker, "side": side, "status": status, **extra}
        ).replace("day=&", ""))

    sync = sync["data"] if sync else {}
    success = sync.get("last_success")
    sync_label = jst(datetime.fromisoformat(success)) if success else "Waiting for worker"
    proceeds, capacity, _ = wallet(ledger, datetime.now(EXCHANGE_TZ).date())

    def cell(value):
        return f"<td>{escape(str(value))}</td>"

    def money(value, signed=False):
        if value is None:
            return "Unavailable"
        sign = "-" if value < 0 else "+" if signed and value > 0 else ""
        return f"{sign}${abs(value):,.2f}"

    def pnl_color(value):
        return "buy" if value is not None and value > 0 else "sell" if value is not None and value < 0 else ""

    realized, incomplete = realized_pnl(ledger)
    positions = position_details(portfolio["data"]["positions"]) if portfolio else []
    unrealized = None
    if portfolio and all(position["pnl"] is not None for position in positions):
        unrealized = sum(position["pnl"] for position in positions)
    realized_note = ("Partial total. Some sales lack purchase records." if incomplete
                     else "From filled hourly orders, average entry cost.")
    holdings_rows = []
    for position in sorted(positions, key=lambda row: row["symbol"]):
        pnl = position["pnl"]
        return_pct = position["return_pct"]
        performance = money(pnl, signed=True)
        if return_pct is not None:
            performance += f" ({return_pct:+.2f}%)"
        holdings_rows.append(
            f'<tr><th scope="row">{escape(position["symbol"])}</th>'
            + "".join(map(cell, (f'{position["quantity"]:g}', money(position["entry"]),
                                 money(position["price"]), money(position["market_value"]))))
            + f'<td class="{pnl_color(pnl)}">{escape(performance)}</td></tr>'
        )
    holdings_empty = "No current holdings." if portfolio else "Waiting for an Alpaca portfolio snapshot."
    holdings_asof = jst(portfolio["refreshed_at"]) if portfolio else "Unavailable"

    order_rows = []
    for row in rows[:100]:
        qty = row["filled_qty"]
        average = f"${row['filled_value'] / qty:.4f}" if qty else "—"
        href = link(selected=row["client_id"])
        order_rows.append(
            f'<tr><th scope="row"><a href="{href}">{escape(row["symbol"])}</a></th>'
            + "".join(map(cell, (row["side"].upper(), "Limit", f"{row['quantity']:g} / {qty:g}",
                                 f"${row['limit_price']:g}", average, row["status"], jst(row["submitted_at"]))))
            + "</tr>"
        )
    details = ""
    if detail:
        funding = f"Reserved ${detail['recycled']:,.2f} in sale proceeds and ${detail['quantity'] * detail['limit_price'] - detail['recycled']:,.2f} from the wallet" if detail["side"] == "buy" else "Bot-owned shares"
        timeline = "".join(f'<li>{jst(event["observed_at"])} · {escape(event["status"])} · '
                           f'{event["filled_qty"]:g} filled · ${event["filled_value"]:,.2f}</li>' for event in events)
        details = (f'<h2>{escape(detail["symbol"])} order</h2><p>{escape(detail["reason"])} '
                   f'{funding}. Client ID {escape(detail["client_id"])}. '
                   f'Broker ID {escape(detail["broker_id"] or "pending")}.</p><ol>{timeline}</ol>')
        if detail["status"] == "submission_unknown" and request.headers.get("X-Dashboard-Client"):
            details += "<p>Clearing a missing submission is available through the SSH tunnel.</p>"
        elif detail["status"] == "submission_unknown":
            details += recovery_form(f'/trading/orders/{quote(detail["client_id"], safe="")}/resolve-missing')
    history = ""
    for run in runs:
        summary, *outcomes = run["detail"].splitlines() or [""]
        history += f'<li>{jst(run["slot"])} · {escape(run["status"])} · {escape(summary)}'
        if outcomes:
            items = "".join(f"<li>{escape(line)}</li>" for line in outcomes)
            history += f'<details><summary>View {len(outcomes)} ticker outcomes</summary><ul>{items}</ul></details>'
        history += "</li>"
    next_page = f'<p><a href="{link(before=rows[99]["submitted_at"].isoformat())}">Older orders</a></p>' if len(rows) > 100 else ""
    sync_error = sync.get("error")
    return page("Order History & Monitoring", f"""
        <dl class="console-metrics">
          <div tabindex="0" aria-description="Money from completed sales of stocks bought by the bot that is still available to reinvest. It is used ahead of the daily and monthly wallet limits." data-tooltip="Money from completed sales of stocks bought by the bot that is still available to reinvest. It is used ahead of the daily and monthly wallet limits."><dt>Reusable proceeds</dt><dd>${proceeds:,.2f}</dd></div>
          <div tabindex="0" aria-description="How much new money the bot can spend today, after accounting for purchases and pending orders. It is limited to the smaller of the remaining $3,000 daily and $10,000 monthly allowances." data-tooltip="How much new money the bot can spend today, after accounting for purchases and pending orders. It is limited to the smaller of the remaining $3,000 daily and $10,000 monthly allowances."><dt>Remaining wallet today</dt><dd>${capacity:,.2f}</dd></div>
          <div tabindex="0" aria-description="The most recent time the worker successfully checked the status of its orders with Alpaca, shown in Japan Standard Time." data-tooltip="The most recent time the worker successfully checked the status of its orders with Alpaca, shown in Japan Standard Time."><dt>Last successful Alpaca sync</dt><dd class="console-time">{sync_label}</dd></div>
        </dl>
        {f'<p class="console-error">{escape(sync_error)}</p>' if sync_error else ""}
        <dl class="console-metrics pnl-metrics">
          <div tabindex="0" aria-description="Profit or loss the bot has locked in by selling shares, calculated from the sale proceeds minus the average cost of those shares since the first recorded trade." data-tooltip="Profit or loss the bot has locked in by selling shares, calculated from the sale proceeds minus the average cost of those shares since the first recorded trade."><dt>Realized P&amp;L · bot lifetime</dt><dd class="{pnl_color(realized)}">{money(realized, signed=True)}</dd>
            <small>{realized_note}</small></div>
          <div tabindex="0" aria-description="The current profit or loss on shares still held in your Alpaca account, calculated from their market value and entry cost. It changes with market prices until you sell." data-tooltip="The current profit or loss on shares still held in your Alpaca account, calculated from their market value and entry cost. It changes with market prices until you sell."><dt>Unrealized P&amp;L · current account</dt><dd class="{pnl_color(unrealized)}">{money(unrealized, signed=True)}</dd>
            <small>Open Alpaca holdings · {holdings_asof}</small></div>
        </dl>
        <p>Realized P&amp;L covers bot trades only. Unrealized P&amp;L includes all account holdings.
          Adding them can misstate account performance.</p>
        <section class="console-panel" aria-labelledby="holdings-title">
          <h2 id="holdings-title">Current holdings</h2>
          <p>Alpaca Paper · USD · {holdings_asof}</p>
          <p>Unrealized P&amp;L uses Alpaca’s latest price and account average entry.
            The bot checks its own average fill cost against the latest completed IEX hour
            for {TAKE_PROFIT:.0%} take-profit and {STOP_LOSS:.0%} stop-loss signals.</p>
          <div class="table-wrap"><table><thead><tr><th>Ticker</th><th>Shares</th>
            <th>Average entry</th><th>Latest price</th><th>Market value</th><th>Unrealized P&amp;L</th>
          </tr></thead><tbody>{"".join(holdings_rows) or f'<tr><td class="console-empty" colspan="6">{holdings_empty}</td></tr>'}
          </tbody></table></div>
        </section>
        <section class="console-panel pnl-panel" aria-labelledby="pnl-title">
          <header class="pnl-header">
            <div><h2 id="pnl-title">Account P&amp;L</h2><p>Alpaca Paper · Change over selected range · USD</p></div>
            <div class="pnl-settings">
              <div id="pnl-periods" role="group" aria-label="Time range">
                <button type="button" data-period="1h" aria-pressed="false">1H</button>
                <button type="button" data-period="1d" aria-pressed="false">1D</button>
                <button type="button" data-period="1w" aria-pressed="true">1W</button>
                <button type="button" data-period="1m" aria-pressed="false">1M</button>
              </div>
              <label for="pnl-interval">Interval</label>
              <select id="pnl-interval"></select>
            </div>
          </header>
          <div class="pnl-body">
            <p id="pnl-summary" role="status">Loading portfolio history…</p>
            <p id="pnl-window"></p>
            <canvas id="pnl-chart" role="img" aria-label="Account profit and loss over the selected period" hidden></canvas>
            <p id="pnl-point" hidden></p>
          </div>
        </section>
        <section class="console-panel" aria-labelledby="order-table-title">
        <h2 id="order-table-title">Orders</h2>
        <form class="console-filters" method="get" action="/trading/orders">
          <label>U.S. session date <input name="day" type="date" value="{day or ''}"></label>
          <label>Ticker <input name="ticker" value="{escape(ticker)}" placeholder="Any ticker"></label>
          <label>Side <select name="side">
            <option value="">All sides</option>
            <option value="buy" {"selected" if side == "buy" else ""}>Buy</option>
            <option value="sell" {"selected" if side == "sell" else ""}>Sell</option>
          </select></label>
          <label>Status <input name="status" value="{escape(status)}" placeholder="Any status"></label>
          <button class="primary">Apply filters</button>
        </form>
        <div class="table-wrap"><table><thead><tr><th>Ticker</th><th>Side</th><th>Type</th>
          <th>Shares ordered / filled</th><th>Limit</th><th>Average fill</th><th>Status</th><th>Submitted</th>
        </tr></thead><tbody>{"".join(order_rows) or '<tr><td class="console-empty" colspan="8">No orders match these filters.</td></tr>'}
        </tbody></table></div>{next_page}
        </section>
        {f'<section class="console-panel console-details">{details}</section>' if details else ""}
        <details open class="console-runs"><summary>Hourly worker runs</summary>
          <ul>{history or "<li>No runs recorded yet.</li>"}</ul>
        </details>
    """, pnl_chart=True)


@app.get("/api/portfolio-history", dependencies=[Depends(owner)])
def portfolio_history(period: str = "1d", interval: str = ""):
    from trading.portfolio_history import PERIODS, get_history

    if period not in PERIODS:
        raise HTTPException(422, "Unsupported history range")
    _, intervals = PERIODS[period]
    interval = interval or intervals[0]
    if interval not in intervals:
        raise HTTPException(422, "Unsupported interval for this range")
    try:
        history = get_history(period, interval)
    except (APIError, RequestException, ValueError, KeyError, IndexError):
        raise HTTPException(503, "Alpaca portfolio history is temporarily unavailable") from None
    return JSONResponse(history, headers={"Cache-Control": "no-store"})


@app.get("/api/paper-trading", dependencies=[Depends(owner)])
def paper_trading_data():
    with connect() as db:
        session, ideas = current_ideas(db)
        paused = db.execute("SELECT paused FROM controls WHERE id = 1").fetchone()["paused"]
    return {"session": session, "ideas": ideas, "paused": paused,
            "hourly": os.getenv("AUTO_PAPER_ENABLED") == "true"}


@app.get("/api/trading-overview", dependencies=[Depends(owner)])
def website_data():
    from trading.web_market import decorate
    return decorate(paper_trading_data())


@app.get("/", dependencies=[Depends(owner)])
def dashboard():
    with connect() as db:
        control = db.execute("SELECT paused FROM controls WHERE id = 1").fetchone()
        rows = db.execute(
            """SELECT p.id, p.symbol, p.side, o.status, d.approved, p.expires_at <= now() AS expired
               FROM proposals p LEFT JOIN orders o ON o.proposal_id = p.id
               LEFT JOIN decisions d ON d.proposal_id = p.id
               ORDER BY p.created_at DESC LIMIT 50"""
        ).fetchall()
        automatic = []
        if db.execute("SELECT to_regclass('auto_paper_orders') AS table_name").fetchone()["table_name"]:
            automatic = db.execute(
                "SELECT symbol, status, notional, session_date FROM auto_paper_orders "
                "ORDER BY created_at DESC LIMIT 20"
            ).fetchall()
    paused = control["paused"]
    links = []
    for row in rows:
        status = row["status"] or (
            "rejected by owner" if row["approved"] is False else "expired" if row["expired"] else "pending approval"
        )
        links.append(
            f'<li><a href="/proposals/{row["id"]}">{escape(row["side"])} {escape(row["symbol"])}</a>'
            f' · {escape(status)}</li>'
        )
    action = button("/resume", "Resume submissions") if paused else button("/pause", "Pause submissions")
    auto_rows = "".join(
        f"<li>{escape(row['symbol'])} · {escape(row['status'])} · "
        f"USD {row['notional']:.2f} · {row['session_date']}</li>" for row in automatic
    )
    auto_status = "<ul>" + auto_rows + "</ul>" if auto_rows else "<p>No legacy entries recorded.</p>"
    return page("Order proposals", ("<p>Submissions paused</p>" if paused else "<p>Submissions enabled</p>")
                + action + "<ul>" + "".join(links) + "</ul>"
                + "<h2>Legacy automatic entries</h2>" + auto_status)


@app.get("/proposals/{proposal_id}", dependencies=[Depends(owner)])
def proposal(proposal_id: UUID):
    with connect() as db:
        row = load(db, proposal_id)
    status = row["status"] or (
        "rejected by owner" if row["approved"] is False else "expired" if row["expired"] else "pending approval"
    )
    fields = {
        "Order": f'{row["side"]} {row["quantity"]} {row["symbol"]}',
        "Limit price": f'USD {row["limit_price"]}', "Duration": "Day, regular session",
        "Limit notional": f'USD {row["quantity"] * row["limit_price"]}',
        "Quote time": row["quote_timestamp"], "Expires": row["expires_at"],
        "Agent rationale": row["rationale"], "Status": status,
        "Client order ID": proposal_id, "Broker order": row["broker_order_id"],
        "Filled quantity": row["filled_qty"],
        "Average fill price": row["filled_avg_price"], "Detail": row["detail"],
    }
    content = "<dl>" + "".join(
        f"<dt>{k}</dt><dd>{escape(str(v))}</dd>" for k, v in fields.items() if v is not None
    ) + "</dl>"
    path = f"/proposals/{proposal_id}"
    if row["approved"] is None and not row["expired"]:
        content += button(f"{path}/approve", "Approve paper order")
        content += button(f"{path}/reject", "Reject")
    if row["status"] == "submission_unknown":
        content += recovery_form(f"{path}/resolve-missing")
    elif row["status"] and row["status"] not in (*BROKER_TERMINAL, "blocked"):
        content += "<p>Cancellation requested</p>" if row["cancel_requested"] else button(
            f"{path}/cancel", "Request cancellation"
        )
    return page("Review paper order", content)


def validate_csrf(csrf):
    if not hmac.compare_digest(csrf.encode(), token().encode()):
        raise HTTPException(403, "Invalid form token")


def recovery_form(path):
    return ("<p>Search Alpaca Paper for this client order ID first. "
            "Only clear the submission if no order exists. The server checks Alpaca again.</p>"
            + button(path, "I checked Alpaca. Clear missing submission"))


def verify_missing_order(client_id):
    try:
        PaperBroker().get("orders:by_client_order_id", client_order_id=client_id)
    except APIError as error:
        if error.status_code == 404:
            return
        raise HTTPException(503, "Could not verify the order with Alpaca") from None
    except (RequestException, ValueError, KeyError):
        raise HTTPException(503, "Could not verify the order with Alpaca") from None
    raise HTTPException(409, "Alpaca has this order. Wait for the worker to sync it.")


@app.post("/trading/orders/{client_id}/resolve-missing", dependencies=[Depends(owner)])
def resolve_missing_hourly(client_id: str, csrf: str = Form()):
    validate_csrf(csrf)
    with connect() as db:
        lock_order(db, client_id)
        row = db.execute("SELECT status FROM hourly_orders WHERE client_id=%s", (client_id,)).fetchone()
        if not row or row["status"] != "submission_unknown":
            raise HTTPException(409, "There is no unknown submission to clear")
        verify_missing_order(client_id)
        db.execute("SELECT id FROM controls WHERE id=1 FOR UPDATE")
        updated = db.execute("""UPDATE hourly_orders SET status='canceled'
                                WHERE client_id=%s AND status='submission_unknown' RETURNING client_id""",
                             (client_id,)).fetchone()
        if not updated:
            raise HTTPException(409, "The broker submission status changed. Refresh and try again.")
        db.execute("""INSERT INTO hourly_order_events (client_id, status, filled_qty, filled_value)
                      VALUES (%s, 'canceled', 0, 0)""", (client_id,))
        audit(db, "owner_confirmed_missing", client_order_id=client_id, alpaca_status=404)
    return RedirectResponse("/trading/orders?" + urlencode({"selected": client_id}), 303)


@app.post("/proposals/{proposal_id}/{action}", dependencies=[Depends(owner)])
def decide(proposal_id: UUID, action: str, csrf: str = Form()):
    validate_csrf(csrf)
    with connect() as db:
        if action == "resolve-missing":
            lock_order(db, proposal_id)
            if load(db, proposal_id)["status"] != "submission_unknown":
                raise HTTPException(409, "There is no unknown submission to clear")
            verify_missing_order(str(proposal_id))
        db.execute("SELECT id FROM controls WHERE id = 1 FOR UPDATE")
        row = load(db, proposal_id)
        if action in ("approve", "reject"):
            if row["approved"] is not None or row["expired"]:
                raise HTTPException(409, "Proposal already decided or expired")
            approved = action == "approve"
            db.execute("INSERT INTO decisions (proposal_id, approved) VALUES (%s, %s)", (proposal_id, approved))
            if approved:
                db.execute("INSERT INTO orders (proposal_id) VALUES (%s)", (proposal_id,))
            audit(db, "approved" if approved else "rejected_by_owner", proposal_id)
        elif action == "resolve-missing":
            if row["status"] != "submission_unknown":
                raise HTTPException(409, "There is no unknown submission to clear")
            db.execute("""UPDATE orders SET status='canceled', detail='Owner verified missing at Alpaca'
                          WHERE proposal_id=%s""", (proposal_id,))
            audit(db, "owner_confirmed_missing", proposal_id, alpaca_status=404)
        elif action == "cancel":
            if not row["status"] or row["status"] in (*BROKER_TERMINAL, "blocked"):
                raise HTTPException(409, "Order is no longer cancellable")
            db.execute("UPDATE orders SET cancel_requested = true WHERE proposal_id = %s", (proposal_id,))
            audit(db, "cancellation_requested", proposal_id)
        else:
            raise HTTPException(404)
    return RedirectResponse(f"/proposals/{proposal_id}", 303)


@app.get("/trading/controls", dependencies=[Depends(owner)])
def order_controls():
    with connect() as db:
        paused = db.execute("SELECT paused FROM controls WHERE id = 1").fetchone()["paused"]
    action, label = ("resume", "Resume submissions") if paused else ("pause", "Pause submissions")
    status = "paused" if paused else "enabled"
    return page("Order controls", f"<p>Submissions {status}.</p>"
                + button(f"/trading/controls/{action}", label)
                + '<p>Pausing blocks new orders. A submission already underway may still complete. Existing orders stay active.</p>'
                  '<p><a href="/trading/orders">Order history &amp; monitoring</a></p>')


@app.post("/trading/controls/{action}", dependencies=[Depends(owner)])
@app.post("/{action}", dependencies=[Depends(owner)])
def set_pause(action: str, request: Request, csrf: str = Form()):
    validate_csrf(csrf)
    if action not in ("pause", "resume"):
        raise HTTPException(404)
    paused = action == "pause"
    try:
        with connect() as db:
            db.execute("SET LOCAL lock_timeout = '1500ms'")
            if not paused:
                db.execute("SELECT id FROM controls WHERE id = 1 FOR UPDATE")
                if db.execute("""SELECT 1 FROM orders WHERE status = 'submission_unknown'
                                 UNION ALL SELECT 1 FROM hourly_orders WHERE status = 'submission_unknown'
                                 LIMIT 1""").fetchone():
                    raise HTTPException(409, "Resolve the ambiguous broker submission before resuming")
            db.execute("UPDATE controls SET paused = %s WHERE id = 1", (paused,))
            audit(db, action)
    except LockNotAvailable:
        raise HTTPException(503, "An order operation is in progress. Try again in a few seconds.",
                            headers={"Retry-After": "3"}) from None
    destination = "/trading/controls" if request.url.path.startswith("/trading/controls/") else "/"
    return RedirectResponse(destination, 303)
