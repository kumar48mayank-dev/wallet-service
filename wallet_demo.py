import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from email.message import Message
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from time import time
from typing import Generic, TypeVar
from uuid import uuid4

from wallet_core import Wallet


DEMO_LIFETIME = 30 * 60
DEMO_CAPACITY = 64
DEMO_WRITE_LIMIT = 120
DEMO_COOKIE = "wallet_demo"
DEMO_TOKEN = re.compile(r"[0-9a-f]{32}")
DASHBOARD_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/demo.css": ("demo.css", "text/css; charset=utf-8"),
    "/demo.js": ("demo.js", "text/javascript; charset=utf-8"),
}
ASSETS = Path(__file__).resolve().with_name("demo_ui")
DashboardResponse = tuple[int, list[tuple[str, str]], bytes]
WalletType = TypeVar("WalletType")


class DemoFull(Exception):
    pass


class DemoWriteLimit(Exception):
    pass


@dataclass
class DemoSession(Generic[WalletType]):
    token: str
    wallet: WalletType
    expires_at: int


class DemoSessions(Generic[WalletType]):
    def __init__(self, root: Path, wallet: Callable[[Path, bool], WalletType], secure: bool = False) -> None:
        self.root = root
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.registry = root / "sessions.sqlite3"
        self.open_wallet = wallet
        self.secure = secure
        with closing(sqlite3.connect(self.registry)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY NOT NULL,
                    expires_at INTEGER NOT NULL,
                    writes INTEGER NOT NULL DEFAULT 0
                )
            """)
            self.remove_expired(connection, int(time()))
            registered = {row[0] for row in connection.execute("SELECT token FROM sessions")}
            for database in root.glob("session-*.sqlite3"):
                token = database.stem.removeprefix("session-")
                if DEMO_TOKEN.fullmatch(token) is not None and token not in registered:
                    self.remove_database(token)

    @contextmanager
    def session(
        self, token: str, *, create: bool = False, write: bool = False
    ) -> Iterator[DemoSession[WalletType] | None]:
        with closing(sqlite3.connect(self.registry)) as connection:
            # Keep the sandbox file leased until the request completes, including across worker processes.
            connection.execute("BEGIN IMMEDIATE")
            now = int(time())
            record = connection.execute(
                "SELECT expires_at, writes FROM sessions WHERE token = ? AND expires_at > ?",
                (token, now),
            ).fetchone()
            session = None
            if record is not None:
                expires_at, writes = record
                if write:
                    if writes >= DEMO_WRITE_LIMIT:
                        raise DemoWriteLimit
                    connection.execute("UPDATE sessions SET writes = writes + 1 WHERE token = ?", (token,))
                session = DemoSession(token, self.open_wallet(self.database_path(token), False), expires_at)
            elif create:
                self.remove_expired(connection, now)
                if connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] >= DEMO_CAPACITY:
                    raise DemoFull
                token = uuid4().hex
                expires_at = now + DEMO_LIFETIME
                try:
                    wallet = self.open_wallet(self.database_path(token), True)
                    connection.execute("INSERT INTO sessions (token, expires_at) VALUES (?, ?)", (token, expires_at))
                except (OSError, sqlite3.Error):
                    self.remove_database(token)
                    raise
                session = DemoSession(token, wallet, expires_at)
            try:
                yield session
            finally:
                # Refused wallet operations still count toward the demo's workload limit.
                connection.commit()

    def database_path(self, token: str) -> Path:
        return self.root / f"session-{token}.sqlite3"

    def remove_database(self, token: str) -> None:
        path = self.database_path(token)
        for suffix in ("", "-journal", "-wal", "-shm"):
            path.with_name(path.name + suffix).unlink(missing_ok=True)

    def remove_expired(self, connection: sqlite3.Connection, now: int) -> None:
        for (token,) in connection.execute("SELECT token FROM sessions WHERE expires_at <= ?", (now,)):
            self.remove_database(token)
        connection.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))

    def cookie(self, session: DemoSession[WalletType]) -> str:
        lifetime = max(1, session.expires_at - int(time()))
        value = f"{DEMO_COOKIE}={session.token}; Path=/demo; Max-Age={lifetime}; HttpOnly; SameSite=Strict"
        return value + "; Secure" if self.secure else value


def read_demo_cookie(headers: Message) -> str:
    cookie = SimpleCookie()
    try:
        cookie.load(headers.get("Cookie", ""))
    except CookieError:
        return ""
    value = cookie[DEMO_COOKIE].value if DEMO_COOKIE in cookie else ""
    return value if DEMO_TOKEN.fullmatch(value) is not None else ""


def dashboard_file(path: str) -> DashboardResponse:
    name, content_type = DASHBOARD_FILES[path]
    body = (ASSETS / name).read_bytes()
    return 200, [
        ("Content-Type", content_type),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"),
        ("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; "
         "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"),
    ], body


def demo_sessions(wallet: Wallet, *, secure: bool = False) -> DemoSessions[Wallet]:
    def open_wallet(database: Path, seed: bool) -> Wallet:
        sandbox = Wallet(database, account_limit=12, amount_limit=1_000_000, idempotency=wallet.idempotency)
        if seed:
            with sandbox.write_transaction() as connection:
                source = sandbox.create_account(connection)
                sandbox.create_account(connection)
                sandbox.deposit(connection, source, 10_000)
        return sandbox

    root = wallet.database.with_name(f"{wallet.database.name}.demos")
    return DemoSessions(root, open_wallet, secure=secure)
