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
from wsgiref.types import WSGIApplication, WSGIEnvironment
from wsgiref.util import setup_testing_defaults

from wallet import MAX_BALANCE, Wallet, WalletServer, reconciliation_errors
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
        self.assertEqual(
            self.transfer(source, destination, 175),
            (200, {"from_balance_paise": 325, "to_balance_paise": 175}),
        )
        self.assertEqual((self.balance(source), self.balance(destination)), (325, 175))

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

        expected = (200, {"from_balance_paise": 425, "to_balance_paise": 75})
        with ThreadPoolExecutor(max_workers=workers) as executor:
            self.assertEqual(list(executor.map(attempt, range(workers))), [expected] * workers)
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
        environ: WSGIEnvironment = {"REQUEST_METHOD": method, "PATH_INFO": path}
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
        self.assertEqual(self.wsgi_request(application, "POST", "/demo/transfers", payload=data, headers=headers), first)
        data["amount_paise"] = 20_000
        refused, _, body = self.wsgi_request(
            application, "POST", "/demo/transfers", payload=data, headers=sandbox
        )
        self.assertEqual((refused, json.loads(body)["error"]), ("409 Conflict", "insufficient_funds"))
        _, _, body = self.wsgi_request(application, "GET", "/demo/session", headers=sandbox)
        self.assertEqual([account["balance_paise"] for account in json.loads(body)["accounts"]], [9750, 250])
        self.assertEqual(Wallet(database).list_accounts(), [])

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
