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
        self, method: str, path: str, data: dict[str, object] | None = None
    ) -> tuple[int, dict[str, object]]:
        connection = HTTPConnection(*self.server.server_address, timeout=10)
        try:
            body = None if data is None else json.dumps(data)
            headers = {} if data is None else {"Content-Type": "application/json"}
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

    def transfer(self, source: str, destination: str, amount: int) -> tuple[int, dict[str, object]]:
        return self.request("POST", "/transfers", {
            "from_account_id": source,
            "to_account_id": destination,
            "amount_paise": amount,
        })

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
