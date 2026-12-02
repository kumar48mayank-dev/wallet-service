import argparse
import json
import logging
import os
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from email.message import Message
from hashlib import sha256
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from wallet_demo import (
    DASHBOARD_FILES, DemoFull, DemoSessions, DemoWriteLimit, dashboard_file, read_demo_cookie,
)


MAX_BALANCE = (1 << 63) - 1
MAX_BODY_BYTES = 4096
ACCOUNT_ID = re.compile(r"[0-9a-f]{32}")
BALANCE_PATH = re.compile(r"/accounts/([0-9a-f]{32})/balance")
DEPOSIT_PATH = re.compile(r"/accounts/([0-9a-f]{32})/deposits")
IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._~-]{1,128}")
API_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,128}")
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
    def __init__(
        self, database: Path, *, account_limit: int | None = None, amount_limit: int = MAX_BALANCE
    ) -> None:
        self.database = database
        self.account_limit = account_limit
        self.amount_limit = amount_limit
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
            self.initialize_ledger(connection)

    def initialize_ledger(self, connection: sqlite3.Connection) -> None:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'ledger_events'"
        ).fetchone()
        if exists is not None:
            return
        connection.execute("""
            CREATE TABLE ledger_events (
                id INTEGER PRIMARY KEY CHECK (id > 0),
                kind TEXT NOT NULL CHECK (kind IN ('opening_balance', 'deposit', 'transfer')),
                source_id TEXT REFERENCES accounts (id),
                destination_id TEXT NOT NULL REFERENCES accounts (id),
                amount_paise INTEGER NOT NULL
                    CHECK (typeof(amount_paise) = 'integer' AND amount_paise > 0),
                recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CHECK (
                    (kind = 'transfer' AND source_id IS NOT NULL AND source_id <> destination_id)
                    OR (kind IN ('opening_balance', 'deposit') AND source_id IS NULL)
                )
            )
        """)
        connection.execute("""
            INSERT INTO ledger_events (kind, destination_id, amount_paise)
            SELECT 'opening_balance', id, balance_paise FROM accounts WHERE balance_paise > 0
        """)
        connection.execute("""
            CREATE TRIGGER ledger_no_update BEFORE UPDATE ON ledger_events
            BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END
        """)
        connection.execute("""
            CREATE TRIGGER ledger_no_delete BEFORE DELETE ON ledger_events
            BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END
        """)
        connection.execute("""
            CREATE TRIGGER ledger_no_replace BEFORE INSERT ON ledger_events
            WHEN EXISTS (SELECT 1 FROM ledger_events WHERE id = NEW.id)
            BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END
        """)

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("PRAGMA foreign_keys = ON")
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
        if self.account_limit is not None:
            total = connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
            if total >= self.account_limit:
                raise WalletError(409, "account_limit", "This demo has reached its account limit.")
        account_id = uuid4().hex
        connection.execute("INSERT INTO accounts (id) VALUES (?)", (account_id,))
        return account_id

    def balance(self, account_id: str) -> int:
        with closing(sqlite3.connect(self.database)) as connection:
            return self.read_balance(connection, account_id)

    def list_accounts(self) -> list[dict[str, object]]:
        with closing(sqlite3.connect(self.database)) as connection:
            return [
                {"id": account_id, "balance_paise": balance}
                for account_id, balance in connection.execute(
                    "SELECT id, balance_paise FROM accounts ORDER BY rowid"
                )
            ]

    def check_database(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("SELECT id FROM ledger_events LIMIT 1").fetchone()

    def deposit(self, connection: sqlite3.Connection, account_id: str, amount: int) -> int:
        self.check_amount(amount)
        balance = self.read_balance(connection, account_id) + amount
        self.set_balance(connection, account_id, balance)
        connection.execute(
            "INSERT INTO ledger_events (kind, destination_id, amount_paise) VALUES ('deposit', ?, ?)",
            (account_id, amount),
        )
        return balance

    def transfer(
        self, connection: sqlite3.Connection, source: str, destination: str, amount: int
    ) -> tuple[int, int]:
        self.check_amount(amount)
        if source == destination:
            raise WalletError(400, "same_account", "Source and destination must differ.")
        source_balance = self.read_balance(connection, source) - amount
        destination_balance = self.read_balance(connection, destination) + amount
        self.set_balance(connection, source, source_balance)
        self.set_balance(connection, destination, destination_balance)
        connection.execute(
            """
            INSERT INTO ledger_events (kind, source_id, destination_id, amount_paise)
            VALUES ('transfer', ?, ?, ?)
            """,
            (source, destination, amount),
        )
        return source_balance, destination_balance

    def check_amount(self, amount: int) -> None:
        validate_amount(amount)
        if amount > self.amount_limit:
            raise WalletError(
                400, "demo_amount_limit", f"Enter at most {self.amount_limit:,} paise for a demo operation."
            )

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


def demo_wallet(database: Path) -> Wallet:
    wallet = Wallet(database, account_limit=12, amount_limit=1_000_000)
    with wallet.write_transaction() as connection:
        source = wallet.create_account(connection)
        wallet.create_account(connection)
        wallet.deposit(connection, source, 10_000)
    return wallet


class WalletServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], wallet: Wallet, api_token: str = "") -> None:
        self.wallet = wallet
        self.api_token = api_token
        self.demos = DemoSessions(demo_wallet)
        super().__init__(address, WalletHandler)


@dataclass
class WalletRequest:
    wallet: Wallet
    api_token: str
    command: str
    path: str
    headers: Message
    rfile: BinaryIO
    demos: DemoSessions[Wallet] | None = None

    def respond(self) -> tuple[int, list[tuple[str, str]], bytes]:
        extra_headers: list[tuple[str, str]] = []
        try:
            if self.command == "GET" and self.path in DASHBOARD_FILES:
                return dashboard_file(self.path)
            if self.demos is not None and self.path.startswith("/demo/"):
                status, payload = self.dispatch_demo(self.demos, extra_headers)
            else:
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
        headers = [
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
        ]
        if status == 401:
            headers.append(("WWW-Authenticate", "Bearer"))
        headers.extend(extra_headers)
        return status, headers, body

    def dispatch_demo(
        self, demos: DemoSessions[Wallet], extra_headers: list[tuple[str, str]]
    ) -> Response:
        if self.command == "POST" and self.headers.get_all("X-Wallet-Demo", []) != ["1"]:
            raise WalletError(403, "demo_header_required", "Open the demo page to submit changes.")
        token = read_demo_cookie(self.headers)
        if self.path == "/demo/session":
            if self.command == "POST":
                self.read_json(set(), allow_empty=True)
                try:
                    session = demos.start(token)
                except DemoFull:
                    raise WalletError(503, "demo_busy", "The demo is full. Please try again later.") from None
                extra_headers.append(("Set-Cookie", demos.cookie(session)))
                return 200, {"active": True, "accounts": session.wallet.list_accounts()}
            if self.command == "GET":
                session = demos.find(token)
                accounts = [] if session is None else session.wallet.list_accounts()
                return 200, {"active": session is not None, "accounts": accounts}

        path = self.path.removeprefix("/demo")
        is_read = self.command == "GET" and BALANCE_PATH.fullmatch(path) is not None
        is_write = self.command == "POST" and (
            path in {"/accounts", "/transfers"} or DEPOSIT_PATH.fullmatch(path) is not None
        )
        if not (is_read or is_write):
            raise WalletError(404, "route_not_found", "Route does not exist.")
        try:
            session = demos.find(token, write=is_write)
        except DemoWriteLimit:
            raise WalletError(429, "demo_limit", "This demo has reached its operation limit.") from None
        if session is None:
            raise WalletError(410, "demo_expired", "This demo has expired. Start a new sandbox.")
        request = replace(self, wallet=session.wallet, api_token="", path=path, demos=None)
        return request.dispatch()

    def dispatch(self) -> Response:
        wallet = self.wallet
        if self.command == "GET" and self.path == "/health":
            wallet.check_database()
            return 200, {"status": "ok"}
        if self.api_token:
            credentials = self.headers.get_all("Authorization", [])
            scheme, _, token = credentials[0].partition(" ") if len(credentials) == 1 else ("", "", "")
            if scheme.lower() != "bearer" or not compare_digest(
                token.encode("latin-1"), self.api_token.encode("ascii")
            ):
                raise WalletError(401, "unauthorized", "Send a valid bearer token.")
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
        return self.wallet.execute_mutation(operation, identity)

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


class WalletHandler(BaseHTTPRequestHandler):
    server: WalletServer
    timeout = 10

    def do_GET(self) -> None:
        self.handle_request()

    def do_POST(self) -> None:
        self.handle_request()

    def handle_request(self) -> None:
        request = WalletRequest(
            self.server.wallet, self.server.api_token, self.command,
            self.path, self.headers, self.rfile, self.server.demos,
        )
        status, headers, body = request.respond()
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        LOG.info("Request completed method=%r status=%s", self.command, code)


def reconciliation_errors(database: Path) -> dict[str, tuple[int | None, int | None]]:
    database_uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(database_uri, uri=True)) as connection, connection:
        # Read balances and events from the same committed snapshot.
        connection.execute("BEGIN")
        balances = dict(connection.execute("SELECT id, balance_paise FROM accounts"))
        expected = dict.fromkeys(balances, 0)
        for source, destination, amount in connection.execute(
            "SELECT source_id, destination_id, amount_paise FROM ledger_events ORDER BY id"
        ):
            if source is not None:
                expected[source] = expected.get(source, 0) - amount
            expected[destination] = expected.get(destination, 0) + amount
    return {
        account: (balances.get(account), expected.get(account))
        for account in balances.keys() | expected.keys()
        if balances.get(account) != expected.get(account)
    }


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(description="Run or reconcile the wallet service.")
    parser.add_argument("--reconcile", action="store_true", help="Check stored balances against the ledger.")
    args = parser.parse_args()
    database_path = os.environ.get("WALLET_DB", "wallet.sqlite3")
    if not database_path:
        raise SystemExit("WALLET_DB must be nonempty.")
    if args.reconcile:
        database = Path(database_path)
        if not database.is_file():
            raise SystemExit("WALLET_DB must point to an existing database to reconcile.")
        try:
            errors = reconciliation_errors(database)
        except sqlite3.Error as error:
            raise SystemExit(f"Could not reconcile wallet balances: {error}") from None
        if errors:
            for account, (actual, expected) in sorted(errors.items()):
                print(f"{account}: stored={actual}, ledger={expected}")
            raise SystemExit(1)
        print("All wallet balances match the ledger.")
        return

    host = os.environ.get("WALLET_HOST", "127.0.0.1")
    try:
        port = int(os.environ.get("WALLET_PORT", os.environ.get("PORT", "8000")))
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise SystemExit("WALLET_PORT (or PORT) must be an integer from 1 to 65535.") from None
    if not host:
        raise SystemExit("WALLET_HOST must be nonempty.")
    api_token = os.environ.get("WALLET_API_TOKEN", "")
    if api_token and API_TOKEN.fullmatch(api_token) is None:
        raise SystemExit("WALLET_API_TOKEN must be 32–128 ASCII letters, digits, hyphens, or underscores.")
    if not api_token and host.lower() not in {"127.0.0.1", "localhost"}:
        raise SystemExit("Set WALLET_API_TOKEN when listening outside loopback.")
    try:
        with WalletServer((host, port), Wallet(Path(database_path)), api_token) as server:
            LOG.info("Wallet listening on http://%s:%d", host, port)
            server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("Wallet stopped")
    except (OSError, sqlite3.Error) as error:
        raise SystemExit(f"Could not start wallet service ({type(error).__name__}): {error}") from None


if __name__ == "__main__":
    main()
