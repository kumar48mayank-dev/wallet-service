import json
import logging
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from time import monotonic, time
from uuid import uuid4


MAX_BALANCE = (1 << 63) - 1
IDEMPOTENCY_CLEANUP_BATCH = 500
LOG = logging.getLogger("wallet")
MutationOutcome = tuple[int, dict[str, object]]
ReplayTransform = Callable[[dict[str, object]], dict[str, object]]


@dataclass(frozen=True)
class IdempotencySettings:
    ttl_seconds: int = 86_400
    cleanup_interval_seconds: int = 300

    @classmethod
    def from_environment(cls) -> "IdempotencySettings":
        defaults = cls()
        values: list[int] = []
        for name, default in (
            ("WALLET_IDEMPOTENCY_TTL_SECONDS", defaults.ttl_seconds),
            ("WALLET_IDEMPOTENCY_CLEANUP_INTERVAL_SECONDS", defaults.cleanup_interval_seconds),
        ):
            try:
                value = int(os.environ.get(name, str(default)))
                if not 1 <= value <= 31_536_000:
                    raise ValueError
            except ValueError:
                raise ValueError(f"{name} must be an integer from 1 to 31536000.") from None
            values.append(value)
        return cls(*values)


class WalletError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def validate_amount(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 < value <= MAX_BALANCE:
        raise WalletError("invalid_amount", "Amount must be a positive 64-bit integer.")
    return value


class Wallet:
    def __init__(
        self, database: Path, *, account_limit: int | None = None, amount_limit: int = MAX_BALANCE,
        idempotency: IdempotencySettings = IdempotencySettings(),
    ) -> None:
        self.database = database
        self.account_limit = account_limit
        self.amount_limit = amount_limit
        self.idempotency = idempotency
        self.cleanup_lock = Lock()
        self.next_cleanup = monotonic()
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
                    response_json TEXT NOT NULL,
                    expires_at INTEGER
                )
            """)
            if "expires_at" not in {
                column[1] for column in connection.execute("PRAGMA table_info(idempotency_requests)")
            }:
                connection.execute("ALTER TABLE idempotency_requests ADD COLUMN expires_at INTEGER")
            connection.execute("""
                CREATE INDEX IF NOT EXISTS idempotency_expires_at ON idempotency_requests(expires_at)
            """)
            connection.execute(
                "UPDATE idempotency_requests SET expires_at = ? WHERE expires_at IS NULL",
                (int(time()) + self.idempotency.ttl_seconds,),
            )
            self.initialize_ledger(connection)
            connection.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS ledger_transfer_id ON ledger_events(transfer_id)
                WHERE transfer_id IS NOT NULL
            """)

    def initialize_ledger(self, connection: sqlite3.Connection) -> None:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'ledger_events'"
        ).fetchone()
        if exists is not None:
            if "transfer_id" not in {column[1] for column in connection.execute("PRAGMA table_info(ledger_events)")}:
                connection.execute("ALTER TABLE ledger_events ADD COLUMN transfer_id TEXT")
            return
        connection.execute("""
            CREATE TABLE ledger_events (
                id INTEGER PRIMARY KEY CHECK (id > 0),
                kind TEXT NOT NULL CHECK (kind IN ('opening_balance', 'deposit', 'transfer')),
                source_id TEXT REFERENCES accounts (id),
                destination_id TEXT NOT NULL REFERENCES accounts (id),
                transfer_id TEXT,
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
        operation: Callable[[sqlite3.Connection], MutationOutcome],
        identity: tuple[str, str] | None,
        transform_replay: ReplayTransform | None = None,
    ) -> MutationOutcome:
        with self.write_transaction() as connection:
            if identity is None:
                return operation(connection)

            key, fingerprint = identity
            previous = connection.execute(
                "SELECT fingerprint, status, response_json, expires_at FROM idempotency_requests WHERE key = ?",
                (key,),
            ).fetchone()
            now = int(time())
            if previous is not None and previous[3] is not None and previous[3] <= now:
                connection.execute("DELETE FROM idempotency_requests WHERE key = ?", (key,))
                previous = None
            if previous is not None:
                if previous[0] != fingerprint:
                    raise WalletError(
                        "idempotency_conflict", "This key belongs to a different request."
                    )
                payload = json.loads(previous[2])
                if transform_replay is not None:
                    transformed = transform_replay(payload)
                    if transformed != payload:
                        connection.execute(
                            "UPDATE idempotency_requests SET response_json = ? WHERE key = ?",
                            (json.dumps(transformed), key),
                        )
                    payload = transformed
                if previous[3] is None:
                    connection.execute(
                        "UPDATE idempotency_requests SET expires_at = ? WHERE key = ?",
                        (now + self.idempotency.ttl_seconds, key),
                    )
                return previous[1], payload

            status, payload = operation(connection)
            connection.execute(
                """
                INSERT INTO idempotency_requests (key, fingerprint, status, response_json, expires_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (key, fingerprint, status, json.dumps(payload), int(time()) + self.idempotency.ttl_seconds),
            )
            return status, payload

    def delete_expired_keys(self, cutoff: int) -> int:
        with self.write_transaction() as connection:
            return connection.execute("""
                DELETE FROM idempotency_requests WHERE key IN (
                    SELECT key FROM idempotency_requests
                    WHERE expires_at <= ? ORDER BY expires_at LIMIT ?
                )
            """, (cutoff, IDEMPOTENCY_CLEANUP_BATCH)).rowcount

    def cleanup_idempotency(self) -> int:
        cutoff = int(time())
        total = 0
        while True:
            deleted = self.delete_expired_keys(cutoff)
            total += deleted
            if deleted < IDEMPOTENCY_CLEANUP_BATCH:
                return total

    def cleanup_if_due(self) -> None:
        if monotonic() < self.next_cleanup or not self.cleanup_lock.acquire(blocking=False):
            return
        try:
            if monotonic() < self.next_cleanup:
                return
            self.next_cleanup = monotonic() + self.idempotency.cleanup_interval_seconds
            deleted = self.delete_expired_keys(int(time()))
            if deleted:
                LOG.info("Expired idempotency keys removed count=%d", deleted)
        except sqlite3.Error:
            LOG.warning("Scheduled idempotency cleanup could not complete", exc_info=True)
        finally:
            self.cleanup_lock.release()

    def create_account(self, connection: sqlite3.Connection) -> str:
        if self.account_limit is not None:
            total = connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
            if total >= self.account_limit:
                raise WalletError("account_limit", "This wallet has reached its account limit.")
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
    ) -> tuple[int, str]:
        self.check_amount(amount)
        if source == destination:
            raise WalletError("same_account", "Source and destination must differ.")
        source_balance = self.read_balance(connection, source) - amount
        destination_balance = self.read_balance(connection, destination) + amount
        self.set_balance(connection, source, source_balance)
        self.set_balance(connection, destination, destination_balance)
        transfer_id = uuid4().hex
        connection.execute(
            """
            INSERT INTO ledger_events (kind, source_id, destination_id, amount_paise, transfer_id)
            VALUES ('transfer', ?, ?, ?, ?)
            """,
            (source, destination, amount, transfer_id),
        )
        return source_balance, transfer_id

    def check_amount(self, amount: int) -> None:
        validate_amount(amount)
        if amount > self.amount_limit:
            raise WalletError(
                "amount_limit", f"Enter at most {self.amount_limit:,} paise for this operation."
            )

    def read_balance(self, connection: sqlite3.Connection, account_id: str) -> int:
        row = connection.execute(
            "SELECT balance_paise FROM accounts WHERE id = ?", (account_id,)
        ).fetchone()
        if row is None:
            raise WalletError("account_not_found", "Account does not exist.")
        return row[0]

    def set_balance(
        self, connection: sqlite3.Connection, account_id: str, balance: int
    ) -> None:
        if balance < 0:
            raise WalletError("insufficient_funds", "Source balance is too low.")
        if balance > MAX_BALANCE:
            raise WalletError("balance_limit", "Credit would exceed the balance limit.")
        connection.execute(
            "UPDATE accounts SET balance_paise = ? WHERE id = ?", (balance, account_id)
        )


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
