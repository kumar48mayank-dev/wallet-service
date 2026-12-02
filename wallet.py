import json
import logging
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4


MAX_BALANCE = (1 << 63) - 1
MAX_BODY_BYTES = 4096
ACCOUNT_ID = re.compile(r"[0-9a-f]{32}")
BALANCE_PATH = re.compile(r"/accounts/([0-9a-f]{32})/balance")
DEPOSIT_PATH = re.compile(r"/accounts/([0-9a-f]{32})/deposits")
IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._~-]{1,128}")
LOG = logging.getLogger("wallet")
Response = tuple[int, dict[str, object]]


class WalletError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def validate_amount(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 < value <= MAX_BALANCE:
        raise WalletError(400, "invalid_amount", "Amount must be a positive 64-bit integer.")
    return value


class Wallet:
    def __init__(self, database: Path) -> None:
        self.database = database
        with self.write_transaction() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY NOT NULL,
                    balance_paise INTEGER NOT NULL DEFAULT 0
                        CHECK (typeof(balance_paise) = 'integer' AND balance_paise >= 0)
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS idempotency_requests (
                    key TEXT PRIMARY KEY NOT NULL,
                    fingerprint TEXT NOT NULL,
                    status INTEGER NOT NULL,
                    response_json TEXT NOT NULL
                )
            """)

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            # Acquire the write lock before reading balances that will be changed.
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    def execute_mutation(
        self,
        operation: Callable[[sqlite3.Connection], Response],
        identity: tuple[str, str] | None,
    ) -> Response:
        with self.write_transaction() as connection:
            if identity is None:
                return operation(connection)

            key, fingerprint = identity
            previous = connection.execute(
                "SELECT fingerprint, status, response_json FROM idempotency_requests WHERE key = ?",
                (key,),
            ).fetchone()
            if previous is not None:
                if previous[0] != fingerprint:
                    raise WalletError(
                        409, "idempotency_conflict", "This key belongs to a different request."
                    )
                return previous[1], json.loads(previous[2])

            status, payload = operation(connection)
            connection.execute(
                """
                INSERT INTO idempotency_requests (key, fingerprint, status, response_json)
                VALUES (?, ?, ?, ?)
                """,
                (key, fingerprint, status, json.dumps(payload)),
            )
            return status, payload

    def create_account(self, connection: sqlite3.Connection) -> str:
        account_id = uuid4().hex
        connection.execute("INSERT INTO accounts (id) VALUES (?)", (account_id,))
        return account_id

    def balance(self, account_id: str) -> int:
        with closing(sqlite3.connect(self.database)) as connection:
            return self.read_balance(connection, account_id)

    def deposit(self, connection: sqlite3.Connection, account_id: str, amount: int) -> int:
        validate_amount(amount)
        balance = self.read_balance(connection, account_id) + amount
        self.set_balance(connection, account_id, balance)
        return balance

    def transfer(
        self, connection: sqlite3.Connection, source: str, destination: str, amount: int
    ) -> tuple[int, int]:
        validate_amount(amount)
        if source == destination:
            raise WalletError(400, "same_account", "Source and destination must differ.")
        source_balance = self.read_balance(connection, source) - amount
        destination_balance = self.read_balance(connection, destination) + amount
        self.set_balance(connection, source, source_balance)
        self.set_balance(connection, destination, destination_balance)
        return source_balance, destination_balance

    def read_balance(self, connection: sqlite3.Connection, account_id: str) -> int:
        row = connection.execute(
            "SELECT balance_paise FROM accounts WHERE id = ?", (account_id,)
        ).fetchone()
        if row is None:
            raise WalletError(404, "account_not_found", "Account does not exist.")
        return row[0]

    def set_balance(
        self, connection: sqlite3.Connection, account_id: str, balance: int
    ) -> None:
        if balance < 0:
            raise WalletError(409, "insufficient_funds", "Source balance is too low.")
        if balance > MAX_BALANCE:
            raise WalletError(409, "balance_limit", "Credit would exceed the balance limit.")
        connection.execute(
            "UPDATE accounts SET balance_paise = ? WHERE id = ?", (balance, account_id)
        )


class WalletServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], wallet: Wallet) -> None:
        self.wallet = wallet
        super().__init__(address, WalletHandler)


class WalletHandler(BaseHTTPRequestHandler):
    server: WalletServer
    timeout = 10

    def do_GET(self) -> None:
        self.handle_request()

    def do_POST(self) -> None:
        self.handle_request()

    def handle_request(self) -> None:
        try:
            status, payload = self.dispatch()
        except WalletError as error:
            status = error.status
            payload = {"error": error.code, "message": str(error)}
        except sqlite3.Error as error:
            code = getattr(error, "sqlite_errorcode", None)
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                LOG.warning("Database busy")
                status, payload = 503, {"error": "database_busy"}
            else:
                LOG.exception("Database request failed")
                status, payload = 500, {"error": "internal_error"}
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def dispatch(self) -> Response:
        wallet = self.server.wallet
        if self.command == "GET" and (match := BALANCE_PATH.fullmatch(self.path)):
            account_id = match[1]
            return 200, {"id": account_id, "balance_paise": wallet.balance(account_id)}
        if self.command == "POST":
            if self.path == "/accounts":
                data = self.read_json(set(), allow_empty=True)
                return self.write_post(data, lambda connection: (
                    201, {"id": wallet.create_account(connection), "balance_paise": 0}
                ))
            if match := DEPOSIT_PATH.fullmatch(self.path):
                account_id = match[1]
                data = self.read_json({"amount_paise"})
                amount = validate_amount(data["amount_paise"])

                def deposit(connection: sqlite3.Connection) -> Response:
                    balance = wallet.deposit(connection, account_id, amount)
                    return 200, {"id": account_id, "balance_paise": balance}

                return self.write_post(data, deposit)
            if self.path == "/transfers":
                data = self.read_json({"from_account_id", "to_account_id", "amount_paise"})
                source = self.account_id(data["from_account_id"])
                destination = self.account_id(data["to_account_id"])
                amount = validate_amount(data["amount_paise"])

                def transfer(connection: sqlite3.Connection) -> Response:
                    source_balance, destination_balance = wallet.transfer(
                        connection, source, destination, amount
                    )
                    return 200, {
                        "from_balance_paise": source_balance,
                        "to_balance_paise": destination_balance,
                    }

                return self.write_post(data, transfer)
        raise WalletError(404, "route_not_found", "Route does not exist.")

    def write_post(
        self, data: dict[str, object], operation: Callable[[sqlite3.Connection], Response]
    ) -> Response:
        keys = self.headers.get_all("Idempotency-Key", [])
        identity = None
        if keys:
            if len(keys) != 1 or IDEMPOTENCY_KEY.fullmatch(keys[0]) is None:
                raise WalletError(
                    400, "invalid_idempotency_key",
                    "Send one key of 1–128 ASCII letters, digits, or characters from ._~-.",
                )
            canonical = json.dumps([self.path, data], sort_keys=True, separators=(",", ":"))
            identity = keys[0], sha256(canonical.encode("utf-8")).hexdigest()
        return self.server.wallet.execute_mutation(operation, identity)

    def read_json(self, fields: set[str], allow_empty: bool = False) -> dict[str, object]:
        lengths = self.headers.get_all("Content-Length", [])
        if "Transfer-Encoding" in self.headers or len(lengths) > 1:
            raise WalletError(400, "invalid_body", "Send one body with a Content-Length.")
        length_text = lengths[0] if lengths else "0"
        if not re.fullmatch(r"[0-9]+", length_text):
            raise WalletError(400, "invalid_body", "Content-Length must be a decimal number.")
        length_text = length_text.lstrip("0") or "0"
        if len(length_text) > len(str(MAX_BODY_BYTES)) or int(length_text) > MAX_BODY_BYTES:
            raise WalletError(413, "body_too_large", "Request body is too large.")
        length = int(length_text)
        if length == 0 and allow_empty:
            return {}
        if self.headers.get_content_type() != "application/json":
            raise WalletError(415, "unsupported_media_type", "Send application/json.")
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("Incomplete request body")
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            raise WalletError(400, "invalid_json", "Send a valid JSON object.") from None
        if not isinstance(data, dict) or data.keys() != fields:
            raise WalletError(400, "invalid_body", "Send exactly the documented fields.")
        return data

    def account_id(self, value: object) -> str:
        if not isinstance(value, str) or ACCOUNT_ID.fullmatch(value) is None:
            raise WalletError(400, "invalid_account_id", "Use the ID returned by account creation.")
        return value

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        LOG.info("Request completed method=%r status=%s", self.command, code)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    host = os.environ.get("WALLET_HOST", "127.0.0.1")
    try:
        port = int(os.environ.get("WALLET_PORT", "8000"))
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise SystemExit("WALLET_PORT must be an integer from 1 to 65535.") from None
    database_path = os.environ.get("WALLET_DB", "wallet.sqlite3")
    if not host or not database_path:
        raise SystemExit("WALLET_HOST and WALLET_DB must be nonempty.")
    try:
        with WalletServer((host, port), Wallet(Path(database_path))) as server:
            LOG.info("Wallet listening on http://%s:%d", host, port)
            server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("Wallet stopped")
    except (OSError, sqlite3.Error) as error:
        raise SystemExit(f"Could not start wallet service ({type(error).__name__}): {error}") from None


if __name__ == "__main__":
    main()
