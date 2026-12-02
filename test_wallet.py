import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Thread

from wallet import MAX_BALANCE, Wallet, WalletServer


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
        *, key: str | None = None,
    ) -> tuple[int, dict[str, object]]:
        connection = HTTPConnection(*self.server.server_address, timeout=10)
        try:
            body = None if data is None else json.dumps(data)
            headers = {} if data is None else {"Content-Type": "application/json"}
            if key is not None:
                headers["Idempotency-Key"] = key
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
