# Automated Trading

[How the bot trades — illustrated guide](docs/strategy/README.md)

[English](README.md) · [日本語](README.ja.md) · [简体中文](README.zh-CN.md)

A single-owner automated trading website for U.S. stocks and ETFs. The site
shows a ranked watchlist, prices, news, and order controls. A separate worker
enforces the risk policy and submits to Alpaca Paper.

## Slack order notifications

Set `SLACK_WEBHOOK_URL` in the private runtime `.env` to the incoming webhook for
your channel and recreate the worker. The hourly bot posts each recorded order
status and fill change with the ticker, direction, limit, filled shares, average
fill price, JST timestamp and strategy reason. The first activation starts with
new events. The worker retries failed deliveries and resumes from the last
acknowledged event after restart. A lost acknowledgment can cause a duplicate.

## Start locally

1. Copy `.env.example` to `.env` and run `chmod 600 .env`. Generate a unique
   value for each password and token with `openssl rand -hex 32`. Enter Alpaca
   **paper** API credentials for a dedicated account, your comma-separated symbol
   allowlist, and positive USD limits. Use this account exclusively through the
   bot while running it so the worker can enforce account-level limits.
2. Run `docker compose up --build -d`. PostgreSQL initializes the service roles
   on the first boot. Changing the role passwords in `.env` later requires
   rotating the corresponding PostgreSQL passwords too.
3. Open <http://localhost:8766/trading> and sign in with `OWNER_USERNAME` and `OWNER_PASSWORD`.
   Submissions start paused on a new database. Resume when ready for a paper test.

## Lightsail deployment

See [the infrastructure guide](infra/README.md) for the Tokyo Pulumi stack,
public HTTPS dashboard, and SSH tunnel. The public dashboard requires login
and supports Pause and Resume. MCP and order recovery use the tunnel.

## Investment MCP

The local MCP endpoint is `http://127.0.0.1:8765/mcp`. It accepts the
`MCP_TOKEN` bearer credential and exposes quotes, portfolio data, the ranked
market brief, and proposal status. Keep the endpoint bound to loopback and
manage order review through the website.

## Daily stock briefing

The worker ranks up to 100 NYSE-listed equities by shares traded on the IEX
feed in the latest completed session. The ranking reflects IEX coverage.
Run `uv run --locked python -m scripts.daily_briefing` to print the briefing with conditional
USD price levels, company profiles, and recent news. The website uses the same
price explanations and news selection. Company names come from Alpaca.

For research only, provide Alpaca paper API credentials and leave `SYMBOLS`
empty with `AUTO_PAPER_ENABLED=false`. The worker reads market data and paper
holdings in this mode. For the separate owner-approved proposal flow, configure
a symbol allowlist and the three USD limits.

## Hourly paper strategy

Set `AUTO_PAPER_ENABLED=true` with `SYMBOLS` empty on a dedicated Alpaca Paper
account. The worker and website use Alpaca's Python SDK. On an existing
database, apply the additive schema before recreating either container:

```sh
docker compose exec -T db psql -v ON_ERROR_STOP=1 -U postgres -d trading < hourly.sql
```

The strategy checks the recommended tickers and tracked holdings each full
hour after the New York market opens. It calculates a 20/50 SMA crossover from
completed, regular-session IEX bars. It buys a fresh bullish crossover when
flat. At each hourly check, it attempts to sell all remaining bot-held shares
when the 20-hour SMA is below the 50-hour SMA, or when the hourly close is
at least 5% above (take-profit) or below (stop-loss) the bot's weighted-average
entry cost. The SMA rule takes priority when both apply. These are hourly
signals. The worker submits an IOC limit at the current bid, so execution
can fall outside the 5% thresholds or leave shares unfilled.
Stale or missing recommendations block buys only. Buys require 51 complete hours
and use DAY limits. Exits use 50 hourly closes and immediate-or-cancel (IOC)
limits. For holdings, the last available half-hour close is used, carrying
forward the previous close if both bars are absent. Only the SMA check uses
a carried-forward close. Price exits require an IEX bar in the latest hour. The worker retries remaining
shares at the next hourly check if an exit condition still holds and the previous sell is terminal.
When multiple tickers signal a buy,
the worker divides available funds among the remaining buy signals.

Wallet funding is capped at $3,000 per New York trading day and $10,000 per
New York calendar month. Confirmed sale proceeds from hourly bot positions
carry forward and are reserved before using wallet funds. Account cash and
buying power also apply. Legacy positions and manual trades receive no wallet
credit. Existing broker-side orders remain with Alpaca at cutover.

Use **Order History & Monitoring** from `/trading` to review order events, runs
and wallet balances. **Account P&L** shows Alpaca Paper account-wide P&L
for 1 hour, 1 day, 1 week, or 30 days, with selectable chart intervals.
Use **Order controls** to pause or resume order submission.
A submission with an unknown result is held for reconciliation with Alpaca by
client order ID before further automatic orders can run. Open the unknown order
in the dashboard through the SSH tunnel and check its client ID on Alpaca.
The owner can clear a missing order after a second lookup returns 404. The
action releases its reservation and is recorded in the audit log.

## Execution rules

Proposals expire after five minutes, including approved orders that have yet to
be submitted. Orders use whole shares, day limit orders, and the regular session.
Buys must fit cash and existing open-order reservations. Sells must fit unreserved
holdings. Daily limits count submitted limit notional in New York exchange time.
Quotes use Alpaca's IEX feed. The worker requires a two-sided quote less than
60 seconds old. For owner-approved proposals, the limit price must also fall
within the worker’s 2% band around the quoted bid and ask.

Pause stops new submissions. Open broker orders remain active until they fill,
expire, or you request cancellation. The worker continues reconciling while
paused. If a submission is uncertain, it looks up the persisted client order ID
without retrying the submission. An unresolved order locks out new submissions.
Check the matching client order ID with Alpaca before any administrative
recovery. A missing lookup alone is insufficient to establish that an order was
never accepted.

Use `docker compose logs worker` for broker connectivity errors. PostgreSQL's
`audit` table records owner actions, policy versions, and broker state changes.
Live execution requires a separate deployment and a verified broker adapter.
Paper is the only implemented execution target.

## Tests

Use `uv add` or `uv remove` to change dependencies, and commit `pyproject.toml` and `uv.lock` together.

Install uv, run `uv sync --locked`, then run
`uv run --locked python -m unittest discover -s tests -v` from the repository root.
To run the full suite in a disposable PostgreSQL container, run
`bash scripts/test-postgres.sh`. To set up the integration database manually, initialize an
isolated database named `trading_test` with `init-db.sh` and `hourly.sql`. Use `test-db` for its
test passwords. Set `TEST_PG=1`, `PGDATABASE=trading_test`, and the PostgreSQL
host and port for the test instance. The suite clears tables in that database
between tests and uses a simulated broker.

[Alpaca orders](https://docs.alpaca.markets/us/docs/working-with-orders) ·
[Alpaca latest quotes](https://docs.alpaca.markets/us/reference/stocklatestquotes-1)
