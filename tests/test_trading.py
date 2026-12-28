import os
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4
from types import SimpleNamespace

import httpx
from alpaca.common.exceptions import APIError
from requests import HTTPError, Response
import psycopg
from fastapi.testclient import TestClient

from trading import approval, common, mcp_server, worker


class Broker:
    def __init__(self):
        self.submit_count = 0
        self.order = None
        self.timeout = False
        self.resolved = True
        self.canceled = False

    def quotes(self, symbols):
        return {s: {"symbol": s, "bid": 99, "ask": 100, "timestamp": datetime.now(UTC).isoformat()}
                for s in symbols}

    def get(self, path, **params):
        now = datetime.now(UTC)
        values = {
            "clock": {"is_open": True, "timestamp": now.isoformat(),
                      "next_close": (now + timedelta(hours=1)).isoformat()},
            "account": {"currency": "USD", "cash": "500", "equity": "500", "buying_power": "500",
                        "trading_blocked": False, "account_blocked": False},
            "positions": [], "orders": [],
            "assets/TEST": {"class": "us_equity", "tradable": True},
        }
        if path != "orders:by_client_order_id":
            return values[path]
        if self.resolved and self.order and self.order["client_order_id"] == params["client_order_id"]:
            return self.order
        raise httpx.HTTPStatusError("not found", request=httpx.Request("GET", "https://test.local"),
                                    response=httpx.Response(404))

    def submit(self, order):
        self.submit_count += 1
        self.order = {
            "id": str(uuid4()), "client_order_id": str(order["id"]), "status": "accepted",
            "filled_qty": "0", "filled_avg_price": None,
        }
        if self.timeout:
            raise httpx.ReadTimeout("simulated timeout after acceptance")
        return self.order

    def cancel(self, broker_id):
        self.canceled = True


POLICY = {"symbols": ["TEST"], "max_order": Decimal(200),
          "max_daily": Decimal(300), "max_position": Decimal(300)}


class Tests(unittest.TestCase):
    def test_risk_checks(self):
        broker = Broker()
        now = datetime.now(UTC)
        clock = broker.get("clock")
        quote = broker.quotes(["TEST"])["TEST"]
        order = dict(symbol="TEST", side="buy", quantity=1, limit_price=Decimal(100),
                     expires_at=now + timedelta(minutes=5))

        def assess(candidate=order, *, orders=(), daily=0, market=clock, quoted=quote):
            return worker.risk_reason(
                candidate, POLICY, market, broker.get("assets/TEST"), quoted,
                broker.get("account"), [], orders, daily, now,
            )

        self.assertIsNone(assess())
        self.assertIn("expired", assess(dict(order, expires_at=now)))
        self.assertIn("closed", assess(market=dict(clock, is_open=False)))
        self.assertIn("quote", assess(quoted=dict(quote, timestamp=(now - timedelta(minutes=2)).isoformat())))
        self.assertIn("daily", assess(daily=201))
        self.assertIn("shares", assess(dict(order, side="sell")))
        open_buy = {"symbol": "TEST", "side": "buy", "type": "limit",
                    "limit_price": "100", "qty": "3", "filled_qty": "0"}
        self.assertIn("Position", assess(orders=[open_buy]))

    def test_duplicate_and_transient_errors_are_not_definite_rejections(self):
        for status, message, expected in [
            (403, "insufficient buying power", True),
            (422, "invalid limit price", True),
            (422, "client_order_id must be unique", False),
            (429, "rate limited", True),
            (503, "unavailable", False),
        ]:
            response = Response()
            response.status_code = status
            error = APIError(message, HTTPError(response=response))
            self.assertEqual(worker.definite_order_rejection(error), expected)

    def test_market_brief_omits_unfinished_sdk_bar(self):
        with patch.dict(os.environ, {"ALPACA_KEY": "PKtest", "ALPACA_SECRET": "test"}):
            broker = worker.PaperBroker()
        bars = [
            SimpleNamespace(open=98, high=101, low=97, close=100, volume=123,
                            timestamp=datetime(2026, 11, day, 5, tzinfo=UTC))
            for day in (26, 27)
        ]
        with patch.object(broker, "bars", return_value={"TEST": bars}):
            result = broker.daily_bars(["TEST", "EMPTY"], datetime(2026, 11, 27, 20, tzinfo=UTC))
        self.assertEqual([bar["date_et"] for bar in result["TEST"]], ["2026-11-26"])
        self.assertEqual(result["EMPTY"], [])

    def test_rank_uses_latest_session_and_caps_universe_at_one_hundred(self):
        bars = {f"TEST{i}": [{"date_et": "2026-11-27", "volume": i}] for i in range(120)}
        bars["OLD"] = [{"date_et": "2026-11-26", "volume": 5000}]
        session, ranked = worker.rank_market_bars(bars, datetime(2026, 11, 28, tzinfo=UTC))
        self.assertEqual(session, "2026-11-27")
        self.assertEqual(len(ranked), 100)
        self.assertEqual(ranked[0]["symbol"], "TEST119")
        self.assertEqual(ranked[-1]["symbol"], "TEST20")

    def test_market_brief_shortlist_screens_the_full_ranked_universe(self):
        entries = []
        for i in range(100):
            bar = {"close": 100 + i, "open": 100, "high": 200, "low": 90, "volume": 100}
            entries.append({"symbol": f"TEST{i}", "recent_bars": [{"close": 100, "volume": 50}, bar]})
        report = mcp_server.shortlist_market_brief({
            "ranked": entries, "session_date_et": "2026-11-30", "feed": "Alpaca IEX",
        })
        self.assertEqual(report["screened_count"], 100)
        self.assertEqual(len(report["shortlist"]), 12)
        self.assertEqual(report["shortlist"][0]["ticker"], "TEST99")
        self.assertEqual(report["shortlist"][0]["change_pct"], 99.0)

    def test_strategy_guide_languages_and_protected_charts(self):
        with patch.dict(os.environ, {"OWNER_USERNAME": "owner", "OWNER_PASSWORD": "test-owner"}):
            with TestClient(approval.app) as client:
                auth = ("owner", "test-owner")
                for language in ("en", "ja", "zh-CN"):
                    url = f"/trading?guide={language}"
                    self.assertEqual(client.get(url).status_code, 401)
                    page = client.get(url, auth=auth)
                    self.assertEqual(page.status_code, 200)
                    self.assertIn(f'<html lang="{language}">', page.text)
                    self.assertIn('<table>', page.text)
                    self.assertEqual(page.text.count('aria-current="page"'), 1)
                    for chart in ("entry", "exits"):
                        image = f"{url}&chart={chart}"
                        self.assertIn(image.replace("&", "&amp;"), page.text)
                        self.assertEqual(client.get(image).status_code, 401)
                        self.assertEqual(client.get(image, auth=auth).headers["content-type"], "image/png")
                self.assertEqual(client.get("/trading?guide=unknown", auth=auth).status_code, 404)
                self.assertEqual(client.get("/trading?guide=en&chart=../README", auth=auth).status_code, 404)

    def test_public_login_is_rate_limited_per_client(self):
        with patch.dict(os.environ, {"OWNER_USERNAME": "owner", "OWNER_PASSWORD": "test-owner"}), patch.dict(
            approval.login_failures, clear=True
        ), TestClient(approval.app) as client:
            headers = {"X-Dashboard-Client": "192.0.2.10"}
            for _ in range(approval.LOGIN_FAILURE_LIMIT):
                self.assertEqual(client.get("/trading", auth=("owner", "wrong"), headers=headers).status_code, 401)
            blocked = client.get("/trading", auth=("owner", "wrong"), headers=headers)
            self.assertEqual(blocked.status_code, 429)
            self.assertIn("Retry-After", blocked.headers)
            headers = {"X-Dashboard-Client": "192.0.2.11"}
            self.assertEqual(client.get("/trading", auth=("owner", "test-owner"), headers=headers).status_code, 200)

    def test_market_clock_and_restricted_http_interfaces(self):
        with patch.dict(os.environ, {"MCP_TOKEN": "test", "OWNER_PASSWORD": "test-owner"}):
            with TestClient(mcp_server.app, base_url="http://127.0.0.1:8765") as client:
                self.assertEqual(client.post("/mcp").status_code, 401)
                response = client.post(
                    "/mcp", headers={"Authorization": "Bearer test",
                                     "Accept": "application/json, text/event-stream"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual({t["name"] for t in response.json()["result"]["tools"]},
                                 {"get_quote", "get_portfolio", "get_market_brief", "propose_order", "get_order_status"})
            with TestClient(approval.app) as client:
                self.assertEqual(client.get("/").status_code, 401)
                self.assertEqual(client.post("/resume", auth=("owner", "test-owner"),
                                             data={"csrf": "invalid"}).status_code, 403)


@unittest.skipUnless(
    os.getenv("TEST_PG") == "1" and os.getenv("PGDATABASE") == "trading_test",
    "Set TEST_PG=1 and PGDATABASE=trading_test for disposable PostgreSQL integration tests",
)
class DatabaseTests(unittest.TestCase):
    def as_role(self, role):
        return patch.dict(os.environ, {"PGUSER": role, "PGPASSWORD": "test-db"})

    def setUp(self):
        with self.as_role("postgres"), common.connect() as db:
            db.execute("TRUNCATE audit, orders, decisions, proposals, snapshots")
            db.execute("UPDATE controls SET paused = true")
        self.broker = Broker()
        with self.as_role("worker_service"), common.connect() as db:
            db.autocommit = True
            worker.refresh_snapshots(db, self.broker, ["TEST"])
        self.client = TestClient(approval.app, follow_redirects=False)
        self.addCleanup(self.client.close)
        self.owner_env = patch.dict(os.environ, {"OWNER_PASSWORD": "test-owner"})
        self.owner_env.start()
        self.addCleanup(self.owner_env.stop)

    def propose(self):
        with self.as_role("mcp_service"):
            proposal = mcp_server.propose_order("TEST", "buy", 1, "100.00", "<script>sample</script>")
        return proposal["proposal_id"]

    def action(self, path, expected=303):
        with self.as_role("approval_service"):
            response = self.client.post(path, auth=("owner", "test-owner"), data={"csrf": approval.token()})
        self.assertEqual(response.status_code, expected, response.text)

    def tick(self, reconcile=False):
        with self.as_role("worker_service"), common.connect() as db:
            db.autocommit = True
            if reconcile:
                worker.reconcile(db, self.broker)
            worker.process_order(db, self.broker, POLICY)

    def status(self, proposal_id):
        with self.as_role("mcp_service"):
            return mcp_server.get_order_status(proposal_id)

    def test_exact_owner_approval_and_partial_fill_cancellation(self):
        proposal_id = self.propose()
        path = f"/proposals/{proposal_id}"
        with self.as_role("mcp_service"), common.connect() as db:
            with self.assertRaises(psycopg.errors.InsufficientPrivilege), db.transaction():
                db.execute("INSERT INTO decisions (proposal_id, approved) VALUES (%s, true)", (proposal_id,))
        with self.as_role("approval_service"):
            response = self.client.get(path, auth=("owner", "test-owner"))
        self.assertIn("&lt;script&gt;", response.text)
        self.assertEqual(self.status(proposal_id)["status"], "pending_approval")
        self.action(path + "/approve")
        self.action(path + "/approve", 409)
        self.tick()
        self.assertEqual(self.broker.submit_count, 0)
        self.action("/resume")
        self.tick()
        self.assertEqual(self.status(proposal_id)["status"], "accepted")
        self.broker.order.update(status="partially_filled", filled_qty="0.5", filled_avg_price="99")
        self.action("/pause")
        self.action(path + "/cancel")
        self.tick(reconcile=True)
        self.assertTrue(self.broker.canceled)
        self.broker.order["status"] = "canceled"
        self.tick(reconcile=True)
        status = self.status(proposal_id)
        self.assertEqual(status["status"], "canceled")
        self.assertEqual(status["filled_qty"], "0.5")
        with self.as_role("postgres"), common.connect() as db:
            audit_rows = db.execute("SELECT event FROM audit WHERE proposal_id = %s", (proposal_id,)).fetchall()
        self.assertTrue({"proposed", "approved", "risk_accepted", "broker_status"}
                        <= {row["event"] for row in audit_rows})

    def test_timeout_and_worker_restart_only_reconcile(self):
        proposal_id = self.propose()
        self.action(f"/proposals/{proposal_id}/approve")
        self.action("/resume")
        self.broker.timeout = True
        self.broker.resolved = False
        self.tick()
        self.assertEqual(self.status(proposal_id)["status"], "submission_unknown")
        second = self.propose()
        self.action(f"/proposals/{second}/approve")
        self.action("/resume", 409)
        self.tick(reconcile=True)
        self.assertEqual(self.broker.submit_count, 1)
        self.broker.resolved = True
        self.tick(reconcile=True)
        self.assertEqual(self.status(proposal_id)["status"], "accepted")
        self.assertEqual(self.status(second)["status"], "queued")

    def test_definite_sdk_rejection_is_terminal_without_pausing(self):
        proposal_id = self.propose()
        self.action(f"/proposals/{proposal_id}/approve")
        self.action("/resume")
        response = Response()
        response.status_code = 403
        error = APIError("insufficient buying power", HTTPError(response=response))
        with patch.object(self.broker, "submit", side_effect=error):
            self.tick()
        self.assertEqual(self.status(proposal_id)["status"], "rejected")
        with self.as_role("postgres"), common.connect() as db:
            self.assertFalse(db.execute("SELECT paused FROM controls").fetchone()["paused"])

    def test_pause_returns_retryable_error_when_database_row_is_locked(self):
        with self.as_role("postgres"), common.connect() as locker:
            locker.execute("SELECT id FROM controls WHERE id=1 FOR UPDATE")
            self.action("/trading/controls/pause", 503)

    def test_rejection_and_expiry(self):
        rejected, expired = self.propose(), self.propose()
        self.action(f"/proposals/{rejected}/reject")
        self.action(f"/proposals/{expired}/approve")
        with self.as_role("postgres"), common.connect() as db:
            db.execute("UPDATE proposals SET expires_at = now() WHERE id = %s", (expired,))
        self.action("/resume")
        self.tick()
        self.assertEqual(self.status(rejected)["status"], "rejected_by_owner")
        self.assertEqual(self.status(expired)["status"], "blocked")
        self.assertEqual(self.broker.submit_count, 0)
