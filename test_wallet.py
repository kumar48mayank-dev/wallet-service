import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
from unittest.mock import patch
from wsgiref.types import WSGIApplication, WSGIEnvironment
from wsgiref.util import setup_testing_defaults

from wallet_core import IDEMPOTENCY_CLEANUP_BATCH, MAX_BALANCE, IdempotencySettings, Wallet, reconciliation_errors
from wallet_http import WalletServer
from wallet_wsgi import create_application


class WalletApiTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        self.database = Path(directory) / "test.sqlite3"
        self.start_server()
        self.addCleanup(self.stop_server)

    def start_server(self) -> None:
        self.server = WalletServer(("127.0.0.1", 0), Wallet(self.database))
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()

    def stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(
        self, method: str, path: str, data: dict[str, object] | None = None,
        *, key: str | None = None, token: str | None = None,
    ) -> tuple[int, dict[str, object]]:
        connection = HTTPConnection(*self.server.server_address, timeout=10)
        try:
            body = None if data is None else json.dumps(data)
            headers = {} if data is None else {"Content-Type": "application/json"}
            if key is not None:
                headers["Idempotency-Key"] = key
            if token is not None:
                headers["Authorization"] = f"Bearer {token}"
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def create_account(self) -> str:
        status, payload = self.request("POST", "/accounts")
        self.assertEqual(status, 201)
        account_id = payload["id"]
        assert isinstance(account_id, str)
        self.assertEqual(payload, {"id": account_id, "balance_paise": 0})
        return account_id

    def deposit(self, account_id: str, amount: int) -> None:
        self.assertEqual(
            self.request("POST", f"/accounts/{account_id}/deposits", {"amount_paise": amount}),
            (200, {"id": account_id, "balance_paise": amount}),
        )

    def balance(self, account_id: str) -> int:
        status, payload = self.request("GET", f"/accounts/{account_id}/balance")
        self.assertEqual(status, 200)
        self.assertEqual(payload["id"], account_id)
        balance = payload["balance_paise"]
        assert isinstance(balance, int)
        return balance

    def transfer(
        self, source: str, destination: str, amount: int, *, key: str | None = None
    ) -> tuple[int, dict[str, object]]:
        return self.request("POST", "/transfers", {
            "from_account_id": source,
            "to_account_id": destination,
            "amount_paise": amount,
        }, key=key)

    def test_transfer_debits_source_and_credits_destination(self) -> None:
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 500)
        status, receipt = self.transfer(source, destination, 175)
        self.assertEqual((status, receipt["from_balance_paise"]), (200, 325))
        self.assertEqual(set(receipt), {"from_balance_paise", "transfer_id"})
        self.assertRegex(str(receipt["transfer_id"]), r"^[0-9a-f]{32}$")
        with closing(sqlite3.connect(self.database)) as connection:
            row = connection.execute("SELECT transfer_id FROM ledger_events WHERE kind = 'transfer'").fetchone()
            self.assertEqual(row, (receipt["transfer_id"],))
        self.assertEqual((self.balance(source), self.balance(destination)), (325, 175))

    def test_public_routes_ignore_queries_and_head_has_no_body(self) -> None:
        self.server.api_token = "t" * 32
        connection = HTTPConnection(*self.server.server_address, timeout=10)
        self.addCleanup(connection.close)
        connection.request("GET", "/?utm_source=linkedin")
        page = connection.getresponse()
        self.assertEqual(page.status, 200)
        self.assertIn(b"Wallet sandbox", page.read())
        connection.request("GET", "/health?probe=1")
        health = connection.getresponse()
        self.assertEqual((health.status, json.load(health)), (200, {"status": "ok"}))
        connection.request("HEAD", "/")
        head = connection.getresponse()
        self.assertEqual((head.status, head.read()), (200, b""))
        self.assertEqual(head.getheader("Content-Length"), page.getheader("Content-Length"))

    def test_transfer_with_insufficient_funds_preserves_both_balances(self) -> None:
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 100)
        self.deposit(destination, 25)
        status, payload = self.transfer(source, destination, 101)
        self.assertEqual((status, payload["error"]), (409, "insufficient_funds"))
        self.assertEqual((self.balance(source), self.balance(destination)), (100, 25))

    def test_transfer_rolls_back_debit_when_credit_exceeds_limit(self) -> None:
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 1)
        self.deposit(destination, MAX_BALANCE)
        status, payload = self.transfer(source, destination, 1)
        self.assertEqual((status, payload["error"]), (409, "balance_limit"))
        self.assertEqual((self.balance(source), self.balance(destination)), (1, MAX_BALANCE))
        self.assertEqual(reconciliation_errors(self.database), {})


    def test_concurrent_transfers_conserve_total_and_cannot_overdraw(self) -> None:
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 300)
        workers = 6
        start = Barrier(workers)

        def attempt(_: int) -> tuple[int, dict[str, object]]:
            start.wait(timeout=10)
            return self.transfer(source, destination, 100)

        with ThreadPoolExecutor(max_workers=workers) as executor:
            results = list(executor.map(attempt, range(workers)))
        self.assertCountEqual([status for status, _ in results], [200] * 3 + [409] * 3)
        self.assertEqual({body["error"] for status, body in results if status == 409},
                         {"insufficient_funds"})
        balances = self.balance(source), self.balance(destination)
        self.assertEqual(balances, (0, 300))
        self.assertEqual(sum(balances), 300)

    def test_balances_survive_server_restart(self) -> None:
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 100)
        self.assertEqual(self.transfer(source, destination, 40)[0], 200)
        self.stop_server()
        self.start_server()
        self.assertEqual((self.balance(source), self.balance(destination)), (60, 40))

    def test_account_creation_replays_the_same_account(self) -> None:
        first = self.request("POST", "/accounts", key="create-1")
        self.assertEqual(first[0], 201)
        self.assertEqual(self.request("POST", "/accounts", {}, key="create-1"), first)
        self.assertNotEqual(self.create_account(), first[1]["id"])

    def test_deposit_replays_original_result_and_rejects_key_reuse(self) -> None:
        account_id = self.create_account()
        path = f"/accounts/{account_id}/deposits"
        first = self.request("POST", path, {"amount_paise": 100}, key="deposit-1")
        self.assertEqual(first, (200, {"id": account_id, "balance_paise": 100}))
        self.assertEqual(self.request("POST", path, {"amount_paise": 25})[0], 200)
        self.assertEqual(self.request("POST", path, {"amount_paise": 100}, key="deposit-1"), first)
        for route, data in ((path, {"amount_paise": 200}), ("/accounts", {})):
            with self.subTest(route=route):
                status, payload = self.request("POST", route, data, key="deposit-1")
                self.assertEqual((status, payload["error"]), (409, "idempotency_conflict"))
        self.assertEqual(self.balance(account_id), 125)

    def test_concurrent_duplicate_transfer_commits_once_and_replays_after_restart(self) -> None:
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 500)
        workers = 6
        start = Barrier(workers)

        def attempt(_: int) -> tuple[int, dict[str, object]]:
            start.wait(timeout=10)
            return self.transfer(source, destination, 75, key="transfer-1")

        with ThreadPoolExecutor(max_workers=workers) as executor:
            results = list(executor.map(attempt, range(workers)))
        expected = results[0]
        self.assertEqual((expected[0], expected[1]["from_balance_paise"]), (200, 425))
        self.assertEqual(set(expected[1]), {"from_balance_paise", "transfer_id"})
        self.assertEqual(results, [expected] * workers)
        self.stop_server()
        self.start_server()
        reordered = {"amount_paise": 75, "to_account_id": destination, "from_account_id": source}
        self.assertEqual(self.request("POST", "/transfers", reordered, key="transfer-1"), expected)
        self.assertEqual((self.balance(source), self.balance(destination)), (425, 75))
        self.assertEqual(reconciliation_errors(self.database), {})
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("""
                SELECT kind, source_id, destination_id, amount_paise FROM ledger_events ORDER BY id
            """).fetchall(), [("deposit", None, source, 500), ("transfer", source, destination, 75)])

    def test_legacy_cached_transfer_redacts_recipient_and_replays_once(self) -> None:
        source, destination = self.create_account(), self.create_account()
        self.deposit(source, 100)
        self.assertEqual(self.transfer(source, destination, 25, key="legacy")[0], 200)
        legacy = json.dumps({"from_balance_paise": 75, "to_balance_paise": 25})
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE idempotency_requests SET response_json = ? WHERE key = 'legacy'", (legacy,))
        status, receipt = self.transfer(source, destination, 25, key="legacy")
        self.assertEqual((status, receipt["from_balance_paise"]), (200, 75))
        self.assertEqual(set(receipt), {"from_balance_paise", "transfer_id"})
        self.assertEqual(self.transfer(source, destination, 25, key="legacy"), (status, receipt))
        self.assertEqual((self.balance(source), self.balance(destination)), (75, 25))

    def test_retry_expiry_is_checked_even_before_cleanup(self) -> None:
        self.server.wallet.idempotency = IdempotencySettings(ttl_seconds=60)
        account = self.create_account()
        path = f"/accounts/{account}/deposits"
        body = {"amount_paise": 100}
        with patch("wallet_core.time", return_value=1_000):
            first = self.request("POST", path, body, key="deposit")
        with patch("wallet_core.time", return_value=1_059):
            self.assertEqual(self.request("POST", path, body, key="deposit"), first)
        with patch("wallet_core.time", return_value=1_060):
            self.assertEqual(self.request("POST", path, body, key="deposit")[1]["balance_paise"], 200)

    def test_refused_transfer_can_be_retried_with_the_same_key(self) -> None:
        source, destination = self.create_account(), self.create_account()
        status, payload = self.transfer(source, destination, 75, key="transfer-1")
        self.assertEqual((status, payload["error"]), (409, "insufficient_funds"))
        self.deposit(source, 75)
        self.assertEqual(self.transfer(source, destination, 75, key="transfer-1")[0], 200)
        self.assertEqual((self.balance(source), self.balance(destination)), (0, 75))

    def test_invalid_key_is_refused_before_mutation(self) -> None:
        account_id = self.create_account()
        status, payload = self.request(
            "POST", f"/accounts/{account_id}/deposits", {"amount_paise": 100}, key="bad key"
        )
        self.assertEqual((status, payload["error"]), (400, "invalid_idempotency_key"))
        self.assertEqual(self.balance(account_id), 0)

    def test_ledger_blocks_changes_and_reconciliation_detects_balance_drift(self) -> None:
        account = self.create_account()
        self.deposit(account, 100)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            for statement in (
                "UPDATE ledger_events SET amount_paise = 10",
                "DELETE FROM ledger_events",
                """
                INSERT OR REPLACE INTO ledger_events (id, kind, destination_id, amount_paise)
                SELECT id, kind, destination_id, 10 FROM ledger_events
                """,
            ):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "ledger is append-only"):
                    connection.execute(statement)
            connection.execute("UPDATE accounts SET balance_paise = 99 WHERE id = ?", (account,))
        self.assertEqual(reconciliation_errors(self.database), {account: (99, 100)})

    def test_existing_database_records_one_opening_balance(self) -> None:
        database = self.database.with_name("legacy.sqlite3")
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("""
                CREATE TABLE accounts (
                    id TEXT PRIMARY KEY NOT NULL,
                    balance_paise INTEGER NOT NULL DEFAULT 0
                        CHECK (typeof(balance_paise) = 'integer' AND balance_paise >= 0)
                )
            """)
            connection.executemany("INSERT INTO accounts VALUES (?, ?)", [("funded", 250), ("empty", 0)])
        Wallet(database)
        Wallet(database)
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("""
                SELECT kind, destination_id, amount_paise FROM ledger_events
            """).fetchall(), [("opening_balance", "funded", 250)])
        self.assertEqual(reconciliation_errors(database), {})

    def test_hosted_api_protects_wallet_but_allows_health_checks(self) -> None:
        token = "a" * 32
        self.server.api_token = token
        self.assertEqual(self.request("GET", "/health"), (200, {"status": "ok"}))
        status, payload = self.request("POST", "/accounts", token="wrong")
        self.assertEqual((status, payload["error"]), (401, "unauthorized"))
        status, payload = self.request("POST", "/accounts", token=token)
        self.assertEqual(status, 201)
        self.assertEqual(self.request("GET", f"/accounts/{payload['id']}/balance")[0], 401)

    def test_ledger_write_failure_rolls_back_balance_and_allows_key_retry(self) -> None:
        account = self.create_account()
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("""
                CREATE TRIGGER fail_ledger BEFORE INSERT ON ledger_events
                BEGIN SELECT RAISE(ABORT, 'test failure'); END
            """)
        path = f"/accounts/{account}/deposits"
        data = {"amount_paise": 25}
        with self.assertLogs("wallet", level="ERROR"):
            self.assertEqual(self.request("POST", path, data, key="deposit-key")[0], 500)
        self.assertEqual(self.balance(account), 0)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("DROP TRIGGER fail_ledger")
        self.assertEqual(self.request("POST", path, data, key="deposit-key")[0], 200)
        self.assertEqual(self.balance(account), 25)
        self.assertEqual(reconciliation_errors(self.database), {})

class WalletWsgiTests(unittest.TestCase):
    def wsgi_request(
        self, application: WSGIApplication, method: str, path: str,
        *, payload: dict[str, object] | None = None, headers: dict[str, str] | None = None,
    ) -> tuple[str, dict[str, str], bytes]:
        route, _, query = path.partition("?")
        environ: WSGIEnvironment = {"REQUEST_METHOD": method, "PATH_INFO": route, "QUERY_STRING": query}
        setup_testing_defaults(environ)
        for name, value in (headers or {}).items():
            environ["HTTP_" + name.upper().replace("-", "_")] = value
        if payload is not None:
            body = json.dumps(payload).encode()
            environ["CONTENT_TYPE"] = "application/json"
            environ["CONTENT_LENGTH"] = str(len(body))
            environ["wsgi.input"] = BytesIO(body)
        response: list[tuple[str, dict[str, str]]] = []

        def start_response(status: str, headers: list[tuple[str, str]]) -> None:
            response.append((status, dict(headers)))

        body = b"".join(application(environ, start_response))
        status, response_headers = response[0]
        return status, response_headers, body

    def test_public_demo_is_isolated_and_refuses_overdrafts(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        database = Path(directory) / "wsgi.sqlite3"
        application = create_application(database, "t" * 32)
        status, headers, html = self.wsgi_request(application, "GET", "/")
        self.assertEqual(status, "200 OK")
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn(b"Wallet sandbox", html)

        status, _, _ = self.wsgi_request(application, "POST", "/demo/session", payload={})
        self.assertEqual(status, "403 Forbidden")
        demo_header = {"X-Wallet-Demo": "1"}
        _, headers, body = self.wsgi_request(
            application, "POST", "/demo/session", payload={}, headers=demo_header
        )
        self.assertIn("; HttpOnly; SameSite=Strict; Secure", headers["Set-Cookie"])
        sandbox = demo_header | {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
        source, destination = json.loads(body)["accounts"]
        self.assertEqual((source["balance_paise"], destination["balance_paise"]), (10_000, 0))
        balance_path = f"/accounts/{source['id']}/balance"
        _, different, _ = self.wsgi_request(application, "POST", "/demo/session", headers=demo_header)
        other = {"Cookie": different["Set-Cookie"].split(";", 1)[0]}
        status, _, _ = self.wsgi_request(application, "GET", "/demo" + balance_path, headers=other)
        self.assertEqual(status, "404 Not Found")
        self.assertEqual(self.wsgi_request(application, "GET", balance_path, headers=sandbox)[0],
                         "401 Unauthorized")

        data = {"from_account_id": source["id"], "to_account_id": destination["id"], "amount_paise": 250}
        headers = sandbox | {"Idempotency-Key": "transfer-once"}
        first = self.wsgi_request(application, "POST", "/demo/transfers", payload=data, headers=headers)
        self.assertEqual(first[0], "200 OK")
        self.assertEqual(set(json.loads(first[2])), {"from_balance_paise", "transfer_id"})
        application = create_application(database, "t" * 32)
        self.assertEqual(self.wsgi_request(application, "POST", "/demo/transfers", payload=data, headers=headers), first)
        data["amount_paise"] = 20_000
        refused, _, body = self.wsgi_request(
            application, "POST", "/demo/transfers", payload=data, headers=sandbox
        )
        self.assertEqual((refused, json.loads(body)["error"]), ("409 Conflict", "insufficient_funds"))
        _, _, body = self.wsgi_request(application, "GET", "/demo/session", headers=sandbox)
        self.assertEqual([account["balance_paise"] for account in json.loads(body)["accounts"]], [9750, 250])
        _, _, other_body = self.wsgi_request(application, "GET", "/demo/session", headers=other)
        self.assertEqual([account["balance_paise"] for account in json.loads(other_body)["accounts"]], [10_000, 0])
        self.assertEqual(Wallet(database).list_accounts(), [])

    def test_wsgi_routes_ignore_tracking_parameters_and_head_has_no_body(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        application = create_application(Path(directory) / "wsgi.sqlite3", "t" * 32)
        status, page_headers, page = self.wsgi_request(application, "GET", "/?utm_source=linkedin")
        self.assertEqual(status, "200 OK")
        self.assertIn(b"Wallet sandbox", page)
        status, _, health = self.wsgi_request(application, "GET", "/health?probe=1")
        self.assertEqual((status, json.loads(health)), ("200 OK", {"status": "ok"}))
        status, head_headers, head = self.wsgi_request(application, "HEAD", "/")
        self.assertEqual((status, head_headers, head), ("200 OK", page_headers, b""))

    def test_expired_sandbox_is_removed_without_reusing_old_cookie(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        database = Path(directory) / "wallet.sqlite3"
        with patch("wallet_demo.time", return_value=1_000):
            application = create_application(database, "t" * 32)
            _, headers, _ = self.wsgi_request(application, "POST", "/demo/session", headers={"X-Wallet-Demo": "1"})
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        old_files = list(Path(directory).glob("wallet.sqlite3.demos/session-*.sqlite3"))
        self.assertEqual(len(old_files), 1)
        with patch("wallet_demo.time", return_value=2_800):
            application = create_application(database, "t" * 32)
            _, _, body = self.wsgi_request(application, "GET", "/demo/session", headers={"Cookie": cookie})
        self.assertEqual(json.loads(body), {"active": False, "accounts": []})
        self.assertFalse(old_files[0].exists())

    def test_wsgi_health_authentication_and_idempotency(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        database = Path(directory) / "wsgi.sqlite3"
        token = "t" * 32
        application = create_application(database, token)

        def request(
            method: str, path: str, *, payload: dict[str, object] | None = None,
            authorized: bool = True, key: str | None = None,
        ) -> tuple[str, dict[str, object]]:
            headers: dict[str, str] = {}
            if authorized:
                headers["Authorization"] = f"Bearer {token}"
            if key is not None:
                headers["Idempotency-Key"] = key
            status, _, body = self.wsgi_request(application, method, path, payload=payload, headers=headers)
            return status, json.loads(body)

        self.assertEqual(request("GET", "/health", authorized=False), ("200 OK", {"status": "ok"}))
        self.assertEqual(request("POST", "/accounts", authorized=False)[0], "401 Unauthorized")
        status, account = request("POST", "/accounts", key="wsgi-create")
        self.assertEqual(status, "201 Created")
        path = f"/accounts/{account['id']}/deposits"
        expected = "200 OK", {"id": account["id"], "balance_paise": 25}
        self.assertEqual(request("POST", path, payload={"amount_paise": 25}, key="wsgi-deposit"), expected)
        application = create_application(database, token)
        self.assertEqual(request("POST", path, payload={"amount_paise": 25}, key="wsgi-deposit"), expected)
        self.assertEqual(request("GET", f"/accounts/{account['id']}/balance"), expected)


class IdempotencyCleanupTests(unittest.TestCase):
    def test_cleanup_batches_remove_only_expired_records_after_legacy_migration(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        database = Path(directory) / "legacy-cache.sqlite3"
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute("""
                CREATE TABLE idempotency_requests (
                    key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
                    status INTEGER NOT NULL, response_json TEXT NOT NULL
                )
            """)
            connection.execute("INSERT INTO idempotency_requests VALUES ('legacy', 'fingerprint', 201, '{}')")
        with patch("wallet_core.time", return_value=1_000):
            wallet = Wallet(database, idempotency=IdempotencySettings(ttl_seconds=60))
        expired = IDEMPOTENCY_CLEANUP_BATCH + 2
        with closing(sqlite3.connect(database)) as connection, connection:
            self.assertEqual(connection.execute("SELECT expires_at FROM idempotency_requests").fetchone(), (1060,))
            connection.executemany(
                "INSERT INTO idempotency_requests VALUES (?, 'fingerprint', 200, '{}', 1001)",
                [(f"old-{counter}",) for counter in range(expired)],
            )
        with patch("wallet_core.time", return_value=1_001):
            self.assertEqual(wallet.cleanup_idempotency(), expired)
            self.assertEqual(wallet.cleanup_idempotency(), 0)
        with closing(sqlite3.connect(database)) as connection:
            self.assertEqual(connection.execute("SELECT key FROM idempotency_requests").fetchall(), [("legacy",)])

    def test_request_cleanup_runs_once_per_interval(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        database = Path(directory) / "wallet.sqlite3"
        with patch("wallet_core.monotonic", return_value=100):
            wallet = Wallet(database, idempotency=IdempotencySettings(cleanup_interval_seconds=30))
        with (patch("wallet_core.time", return_value=1_000),
              patch.object(wallet, "delete_expired_keys", return_value=0) as delete):
            for now in (100, 100, 129, 130):
                with patch("wallet_core.monotonic", return_value=now):
                    wallet.cleanup_if_due()
            self.assertEqual(delete.call_count, 2)
