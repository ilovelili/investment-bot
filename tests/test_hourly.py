import os
import unittest
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from alpaca.common.exceptions import APIError
from requests import HTTPError, Response

from trading import approval, common, hourly, slack


def order(symbol, side, quantity, filled, value, *, recycled=0, status="filled", day=date(2026, 12, 10)):
    return {"symbol": symbol, "side": side, "quantity": Decimal(quantity), "filled_qty": Decimal(filled),
            "filled_value": Decimal(value), "status": status, "trade_date": day, "recycled": Decimal(recycled),
            "limit_price": Decimal(100)}


class HourlyTests(unittest.TestCase):
    def test_slack_recovers_from_unexpected_error_without_logging_secret(self):
        with patch.object(slack, "connect"), patch.object(
            slack, "deliver", side_effect=[ValueError("private URL"), KeyboardInterrupt]
        ), patch.object(slack.time, "sleep"), self.assertLogs(slack.LOG, level="WARNING") as logs:
            with self.assertRaises(KeyboardInterrupt):
                slack.notify("private URL")
        self.assertIn("ValueError", logs.output[0])
        self.assertNotIn("private URL", logs.output[0])

    def test_bad_release_timestamp_does_not_break_console(self):
        with patch.dict(os.environ, {"RELEASED_AT": "invalid"}):
            self.assertNotIn(b"Last release", approval.page("Orders", "").body)

    def test_fresh_crossovers_only(self):
        self.assertEqual(hourly.crossover([10] * 50 + [11]), "buy")
        self.assertEqual(hourly.crossover([10] * 50 + [9]), "sell")
        self.assertIsNone(hourly.crossover([10] * 49 + [11, 11]))

    def test_exit_thresholds_use_remaining_weighted_cost(self):
        fills = [order("ABC", "buy", 2, 2, 180), order("ABC", "buy", 2, 2, 220),
                 order("ABC", "sell", 2, 2, 210)]
        _, _, balances = common.fill_accounting(fills)
        self.assertEqual(balances["ABC"], (2, 200))
        for close, expected in [(95, "5% stop-loss at hourly close."),
                                (105, "5% take-profit at hourly close."),
                                (96, None), (104, None)]:
            with self.subTest(close=close):
                self.assertEqual(hourly.exit_reason([close] * 50, *balances["ABC"]), expected)
        for close in (95, 105):
            self.assertIsNone(hourly.exit_reason([close] * 50, *balances["ABC"], fresh_close=False))
        self.assertEqual(hourly.exit_reason([100] * 49 + [90], *balances["ABC"], fresh_close=False),
                         "20-hour SMA is below the 50-hour SMA.")

    def test_missed_exit_with_stale_list_and_pending_order_guard(self):
        now = datetime.now(UTC)
        starts = [now - hourly.HOUR * n for n in range(51, 0, -1)]
        rows = [order("HELD", "buy", 3, 3, 300)]
        db, broker = MagicMock(), MagicMock()
        db.execute.return_value.fetchall.return_value = rows
        db.execute.return_value.fetchone.side_effect = [
            {"refreshed_at": now - timedelta(hours=3), "data": {}}, {"paused": False}
        ] * 4
        broker.half_hour_bars.return_value = {
            "HELD": [SimpleNamespace(timestamp=start + offset, close=90 if i >= 31 else 100)
                     for i, start in enumerate(starts) for offset in (timedelta(), hourly.HALF_HOUR)
                     if i != 12 and not (i == 35 and offset == hourly.HALF_HOUR)]
        }
        data = {
            "assets/HELD": {"tradable": True, "status": "active", "class": "us_equity"},
            "clock": {"is_open": True, "next_close": (now + hourly.HOUR).isoformat()},
            "positions": [{"symbol": "HELD", "qty": "3"}], "orders": [],
        }
        broker.get.side_effect = lambda resource, **kwargs: data[resource]
        broker.quotes.return_value = {"HELD": {"bid": 90, "ask": 91, "timestamp": now.isoformat()}}
        idea = {"ticker": "STALE", "change_pct": 1, "low": 90, "high": 100}
        with patch.object(hourly, "completed_hours", return_value=starts), patch.object(
            hourly, "shortlist_market_brief", return_value={"shortlist": [idea]}
        ), patch.object(hourly, "submit", return_value="submitted") as submit:
            hourly.evaluate(db, broker, now.date(), now, now)
            broker.half_hour_bars.assert_called_once_with(["HELD"], starts[0], now)
            self.assertEqual(submit.call_args.args[4:7], ("HELD", "sell", 90))
            self.assertIn("20-hour SMA", submit.call_args.kwargs["reason"])
            self.assertIn("STALE · Skipped · stale recommendations", db.execute.call_args.args[1][1])
            series = broker.half_hour_bars.return_value["HELD"]
            broker.half_hour_bars.return_value["HELD"] = [
                SimpleNamespace(timestamp=bar.timestamp, close=105)
                for bar in series if bar.timestamp < starts[-1]
            ]
            hourly.evaluate(db, broker, now.date(), now, now)
            self.assertIn("latest hour had no IEX bar", db.execute.call_args.args[1][1])
            submit.assert_called_once()
            broker.half_hour_bars.return_value["HELD"] = series
            response = Response()
            response.status_code = 429
            broker.get.side_effect = APIError("rate limited", HTTPError(response=response))
            hourly.evaluate(db, broker, now.date(), now, now)
            self.assertIn("HELD · Skipped · Alpaca rate limit during asset lookup", db.execute.call_args.args[1][1])
            broker.get.side_effect = lambda resource, **kwargs: data[resource]
            rows.append(order("HELD", "sell", 3, 0, 0, status="new"))
            hourly.evaluate(db, broker, now.date(), now, now)
            submit.assert_called_once()
            self.assertIn("HELD · Skipped · pending bot order", db.execute.call_args.args[1][1])

    def test_hourly_sell_uses_ioc(self):
        db, broker = MagicMock(), MagicMock()
        db.execute.return_value.fetchone.side_effect = [
            {"paused": False}, {"client_id": "sell"}, {"paused": False}, {"status": "submission_unknown"}
        ]
        now = datetime.now(UTC)
        with patch.object(hourly, "save_order"):
            hourly.submit(db, broker, now, now.date(), "ABC", "sell", Decimal(90), Decimal(3), Decimal(0),
                          reason="5% stop-loss at hourly close.")
        self.assertEqual(broker.submit.call_args.args[0]["time_in_force"], "ioc")

    def test_wallet_reuses_only_filled_proceeds_and_releases_canceled_reservation(self):
        day = date(2026, 12, 10)
        sold = order("AAA", "sell", 100, 50, 5000, status="partially_filled")
        buy = order("BBB", "buy", 60, 0, 0, recycled=5000, status="new")
        self.assertEqual(hourly.wallet([sold, buy], day)[:2], (0, 2000))
        buy.update(status="canceled", filled_qty=Decimal(40), filled_value=Decimal(4000))
        self.assertEqual(hourly.wallet([sold, buy], day)[:2], (1000, 3000))

    def test_month_and_day_limits_overlap_without_resetting_sale_proceeds(self):
        day = date(2026, 12, 10)
        rows = [order("AAA", "buy", 93, 93, 9300, day=day - timedelta(days=3)),
                order("AAA", "sell", 1, 1, 100, day=day - timedelta(days=1))]
        self.assertEqual(hourly.wallet(rows, day)[:2], (100, 700))
        self.assertEqual(hourly.wallet(rows, date(2027, 1, 1))[:2], (100, 3000))

    def test_calendar_excludes_short_close_and_incomplete_hour(self):
        session = SimpleNamespace(open=datetime(2026, 11, 27, 9, 30),
                                  close=datetime(2026, 11, 27, 13))
        hours = hourly.completed_hours([session], datetime(2026, 11, 27, 21, tzinfo=UTC))
        self.assertEqual(len(hours), 3)
        self.assertEqual(hours[-1].hour, 16)


@unittest.skipUnless(os.getenv("TEST_PG") == "1" and os.getenv("PGDATABASE") == "trading_test",
                     "Requires disposable PostgreSQL")
class HistoryTests(unittest.TestCase):
    def test_slack_retries_and_resumes_without_replaying_history(self):
        slot = datetime(2026, 12, 6, 15, 30, tzinfo=UTC)
        with patch.dict(os.environ, {"PGUSER": "worker_service", "PGPASSWORD": "test-db"}), common.connect() as db:
            db.execute("INSERT INTO hourly_runs VALUES (%s, 'running', 'Evaluating')", (slot,))
            row = db.execute("""INSERT INTO hourly_orders
                (client_id, slot, trade_date, symbol, side, quantity, limit_price, recycled, reason)
                VALUES ('hourly-slack', %s, %s, 'XYZ', 'sell', 3, 105, 0, %s)
                RETURNING *""", (slot, slot.date(), "5% take-profit")).fetchone()
            update = {"client_order_id": "hourly-slack", "id": "test-id", "status": "new", "filled_qty": "0"}
            hourly.save_order(db, row, update)
            slack.initialize(db)
            for qty, status in [(1, "partially_filled"), (3, "filled")]:
                row = db.execute("SELECT * FROM hourly_orders WHERE client_id='hourly-slack'").fetchone()
                hourly.save_order(db, row, dict(update, filled_qty=qty, filled_avg_price="105.10", status=status))
            with patch.object(slack.requests, "post") as post, patch.object(slack.time, "sleep"):
                slack.deliver(db, "test")
                post.assert_not_called()
                delay = patch.object(slack, "COMMIT_DELAY", timedelta())
                delay.start()
                self.addCleanup(delay.stop)
                post.return_value.status_code = 429
                self.assertEqual(slack.deliver(db, "test"), 60)
                post.return_value.status_code = 200
                post.return_value.text = "ok"
                slack.deliver(db, "test")
                slack.initialize(db)
                slack.deliver(db, "test")
                self.assertEqual(post.call_count, 3)
                messages = [call.kwargs["json"]["text"] for call in post.call_args_list]
                self.assertEqual(messages[0], messages[1])
                self.assertIn("PARTIALLY FILLED", messages[1])
                self.assertIn("3/3 shares filled", messages[2])
                self.assertIn("5% take-profit", messages[2])
                with common.connect() as other:
                    other.execute("SELECT pg_advisory_lock(94812377)")
                    self.assertEqual(slack.deliver(db, "test"), 5)
                    self.assertEqual(post.call_count, 3)

    def test_fill_reconciliation_and_order_history(self):
        slot = datetime(2026, 12, 9, 15, 30, tzinfo=UTC)
        with patch.dict(os.environ, {"PGUSER": "worker_service", "PGPASSWORD": "test-db"}), common.connect() as db:
            db.execute("INSERT INTO hourly_runs VALUES (%s, 'running', 'Evaluating')", (slot,))
            row = db.execute("""INSERT INTO hourly_orders
                (client_id, slot, trade_date, symbol, side, quantity, limit_price, recycled, reason)
                VALUES ('hourly-test', %s, %s, 'ABC', 'buy', 3, 100, 0, '20-hour SMA crossover')
                RETURNING *""", (slot, slot.date())).fetchone()
            update = {"client_order_id": "hourly-test", "id": "test-id", "status": "partially_filled",
                      "filled_qty": "2", "filled_avg_price": "99.40"}
            hourly.save_order(db, row, update)
            current = db.execute("SELECT * FROM hourly_orders WHERE client_id='hourly-test'").fetchone()
            hourly.save_order(db, current, update)
            self.assertEqual(db.execute("SELECT count(*) AS n FROM hourly_order_events").fetchone()["n"], 1)
            hourly.sync_snapshot(db, None)
        with patch.dict(os.environ, {"PGUSER": "approval_service", "PGPASSWORD": "test-db",
                                     "OWNER_USERNAME": "owner", "OWNER_PASSWORD": "test-owner"}):
            with TestClient(approval.app) as client:
                url = "/trading/orders?day=&ticker=ABC&selected=hourly-test"
                self.assertEqual(client.get(url).status_code, 401)
                result = client.get(url, auth=("owner", "test-owner"))
                self.assertEqual(result.status_code, 200)
                self.assertIn("partially_filled", result.text)
                self.assertIn("$99.4000", result.text)
                self.assertIn("20-hour SMA crossover", result.text)

    def test_owner_can_clear_unknown_only_when_alpaca_reports_missing(self):
        slot = datetime(2026, 12, 8, 15, 30, tzinfo=UTC)
        with patch.dict(os.environ, {"PGUSER": "worker_service", "PGPASSWORD": "test-db"}), common.connect() as db:
            db.execute("INSERT INTO hourly_runs VALUES (%s, 'error', 'Timed out')", (slot,))
            db.execute("""INSERT INTO hourly_orders
                (client_id, slot, trade_date, symbol, side, quantity, limit_price, recycled, reason)
                VALUES ('hourly-missing', %s, %s, 'XYZ', 'buy', 3, 100, 0, '20-hour SMA crossover')""",
                (slot, slot.date()))
        with patch.dict(os.environ, {"PGUSER": "approval_service", "PGPASSWORD": "test-db",
                                     "OWNER_USERNAME": "owner", "OWNER_PASSWORD": "test-owner"}):
            with TestClient(approval.app, follow_redirects=False) as client, patch.object(approval, "PaperBroker") as sdk:
                url = "/trading/orders/hourly-missing/resolve-missing"
                auth = ("owner", "test-owner")
                self.assertEqual(client.post(url, auth=auth, data={"csrf": "invalid"}).status_code, 403)
                form = {"csrf": approval.token()}
                self.assertEqual(client.post(url, auth=auth, data=form).status_code, 409)
                response = Response()
                response.status_code = 404
                sdk.return_value.get.side_effect = APIError("not found", HTTPError(response=response))
                self.assertEqual(client.post(url, auth=auth, data=form).status_code, 303)
                self.assertEqual(client.post(url, auth=auth, data=form).status_code, 409)
        with patch.dict(os.environ, {"PGUSER": "postgres", "PGPASSWORD": "test-db"}), common.connect() as db:
            row = db.execute("SELECT status FROM hourly_orders WHERE client_id='hourly-missing'").fetchone()
            self.assertEqual(row["status"], "canceled")
            row = db.execute("SELECT event FROM audit WHERE data->>'client_order_id'='hourly-missing'").fetchone()
            self.assertEqual(row["event"], "owner_confirmed_missing")

    def test_rate_limited_submission_releases_wallet_reservation(self):
        slot = datetime(2026, 12, 7, 15, 30, tzinfo=UTC)
        broker = MagicMock()
        response = Response()
        response.status_code = 429
        broker.submit.side_effect = APIError("rate limited", HTTPError(response=response))
        with patch.dict(os.environ, {"PGUSER": "worker_service", "PGPASSWORD": "test-db"}), common.connect() as db:
            db.autocommit = True
            db.execute("UPDATE controls SET paused=false WHERE id=1")
            db.execute("INSERT INTO hourly_runs VALUES (%s, 'running', 'Checking signals')", (slot,))
            result = hourly.submit(db, broker, slot, slot.date(), "ABC", "buy", Decimal(100), Decimal(3), Decimal(0))
            self.assertEqual(result, "rate_limited")
            rows = db.execute("SELECT * FROM hourly_orders WHERE slot=%s", (slot,)).fetchall()
            self.assertEqual(rows[0]["status"], "rate_limited")
            self.assertEqual(broker.submit.call_args.args[0]["time_in_force"], "day")
            self.assertEqual(hourly.wallet(rows, slot.date())[:2], (0, 3000))

    def test_one_hour_can_submit_multiple_orders_without_exceeding_wallet(self):
        from psycopg.types.json import Jsonb

        now = datetime(2026, 12, 10, 16, 31, tzinfo=UTC)
        day = now.date()
        today = SimpleNamespace(open=datetime(2026, 12, 10, 9, 30),
                                close=datetime(2026, 12, 10, 16))
        dates = [day - timedelta(days=n) for n in range(15, 0, -1)]
        sessions = [
            SimpleNamespace(open=datetime(d.year, d.month, d.day, 9, 30),
                            close=datetime(d.year, d.month, d.day, 16))
            for d in dates if d.weekday() < 5
        ] + [today]
        bar_points = hourly.completed_hours(sessions, now)[-51:]
        broker = MagicMock()
        broker.calendar.side_effect = lambda start, end: [today] if start == end else sessions
        broker_data = {
            "clock": {"is_open": True, "timestamp": now.isoformat(),
                      "next_close": "2026-12-10T21:00:00Z"},
            "positions": [], "orders": [],
            "assets/AAA": {"tradable": True, "status": "active", "class": "us_equity"},
            "assets/BBB": {"tradable": True, "status": "active", "class": "us_equity"},
            "assets/CCC": {"tradable": False, "status": "active", "class": "us_equity"},
            "account": {"cash": "100000", "buying_power": "100000",
                        "trading_blocked": False, "account_blocked": False},
        }
        broker.get.side_effect = lambda resource, **params: broker_data[resource]
        price = {"AAA": 1400, "BBB": 1500, "CCC": 10}
        broker.quotes.side_effect = lambda symbols: {
            s: {"bid": price[s] - 1, "ask": price[s], "timestamp": now.isoformat()} for s in symbols
        }
        broker.half_hour_bars.return_value = {
            s: [SimpleNamespace(timestamp=start + offset, close=101 if start == bar_points[-1] else 100)
                for start in bar_points for offset in (timedelta(), hourly.HALF_HOUR)]
            for s in price
        }
        broker.submit.side_effect = lambda order: {
            "client_order_id": order["id"], "id": order["id"], "status": "new", "filled_qty": "0",
        }
        bar = {"close": 101, "open": 101, "high": 102, "low": 100, "volume": 200}
        brief = {"session_date_et": "2026-12-09", "feed": "Alpaca IEX",
                 "ranked": [{"symbol": s, "recent_bars": [dict(bar, close=100), bar]} for s in price]}
        with patch.dict(os.environ, {"PGUSER": "worker_service", "PGPASSWORD": "test-db"}), common.connect() as db:
            db.autocommit = True
            db.execute("UPDATE controls SET paused=false WHERE id=1")
            db.execute("INSERT INTO snapshots (name, data, refreshed_at) VALUES ('market_brief', %s, %s)",
                       (Jsonb(brief), now))
            with patch.object(hourly, "datetime", wraps=datetime) as wall, patch.object(
                hourly, "recent", wraps=lambda at, age, _now=None: common.recent(at, age, now)
            ):
                wall.now.return_value = now
                hourly.monitor(db, broker)
                hourly.monitor(db, broker)
            self.assertEqual(broker.submit.call_count, 2)
            orders = db.execute("SELECT * FROM hourly_orders WHERE slot=%s",
                                (bar_points[-1] + hourly.HOUR,)).fetchall()
            self.assertEqual(hourly.wallet(orders, day)[:2], (0, 100))
            self.assertEqual({order["symbol"] for order in orders}, {"AAA", "BBB"})
            run = db.execute("SELECT detail FROM hourly_runs WHERE slot=%s",
                             (bar_points[-1] + hourly.HOUR,)).fetchone()
            self.assertIn("1 unavailable or ineligible assets skipped", run["detail"])
