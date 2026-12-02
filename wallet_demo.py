from collections.abc import Callable
from dataclasses import dataclass
from email.message import Message
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic
from typing import Generic, TypeVar
from uuid import uuid4
from weakref import finalize


DEMO_LIFETIME = 30 * 60
DEMO_CAPACITY = 64
DEMO_WRITE_LIMIT = 120
DEMO_COOKIE = "wallet_demo"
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
    expires_at: float
    writes: int = 0


class DemoSessions(Generic[WalletType]):
    def __init__(self, new_wallet: Callable[[Path], WalletType], secure: bool = False) -> None:
        self.new_wallet = new_wallet
        self.secure = secure
        self.sessions: dict[str, DemoSession[WalletType]] = {}
        self.lock = Lock()

    def find(self, token: str, *, write: bool = False) -> DemoSession[WalletType] | None:
        with self.lock:
            self._expire()
            session = self.sessions.get(token)
            if session is not None and write:
                if session.writes >= DEMO_WRITE_LIMIT:
                    raise DemoWriteLimit
                session.writes += 1
            return session

    def start(self, token: str) -> DemoSession[WalletType]:
        with self.lock:
            self._expire()
            if existing := self.sessions.get(token):
                return existing
            if len(self.sessions) >= DEMO_CAPACITY:
                raise DemoFull
            storage = TemporaryDirectory(prefix="wallet-demo-")
            try:
                wallet = self.new_wallet(Path(storage.name) / "wallet.sqlite3")
            except BaseException:
                storage.cleanup()
                raise
            session = DemoSession(uuid4().hex, wallet, monotonic() + DEMO_LIFETIME)
            finalize(session, storage.cleanup)
            self.sessions[session.token] = session
            return session

    def _expire(self) -> None:
        now = monotonic()
        expired_tokens = [token for token, session in self.sessions.items() if session.expires_at <= now]
        # An in-flight request retains the session and its temporary directory until it finishes.
        for token in expired_tokens:
            del self.sessions[token]

    def cookie(self, session: DemoSession[WalletType]) -> str:
        lifetime = max(1, int(session.expires_at - monotonic()))
        value = f"{DEMO_COOKIE}={session.token}; Path=/demo; Max-Age={lifetime}; HttpOnly; SameSite=Strict"
        return value + "; Secure" if self.secure else value


def read_demo_cookie(headers: Message) -> str:
    cookie = SimpleCookie()
    try:
        cookie.load(headers.get("Cookie", ""))
    except CookieError:
        return ""
    return cookie[DEMO_COOKIE].value if DEMO_COOKIE in cookie else ""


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
