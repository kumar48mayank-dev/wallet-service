import json
import logging
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from email.message import Message
from hashlib import sha256
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from typing import BinaryIO
from urllib.parse import urlsplit
from uuid import uuid4

from wallet_core import ReplayTransform, Wallet, WalletError, validate_amount
from wallet_demo import (
    DASHBOARD_FILES, DemoFull, DemoSessions, DemoWriteLimit, dashboard_file, demo_sessions, read_demo_cookie,
)


MAX_BODY_BYTES = 4096
ACCOUNT_ID = re.compile(r"[0-9a-f]{32}")
BALANCE_PATH = re.compile(r"/accounts/([0-9a-f]{32})/balance")
DEPOSIT_PATH = re.compile(r"/accounts/([0-9a-f]{32})/deposits")
IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._~-]{1,128}")
API_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,128}")
LOG = logging.getLogger("wallet")
Response = tuple[int, dict[str, object]]
DOMAIN_STATUS = {
    "invalid_amount": 400,
    "same_account": 400,
    "amount_limit": 400,
    "account_not_found": 404,
    "account_limit": 409,
    "insufficient_funds": 409,
    "balance_limit": 409,
    "idempotency_conflict": 409,
}


class RequestError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def transfer_receipt(payload: dict[str, object]) -> dict[str, object]:
    if "to_balance_paise" not in payload:
        return payload
    # Legacy cached transfers have no receipt ID. Store a stable ID without replaying the debit.
    return {"from_balance_paise": payload["from_balance_paise"], "transfer_id": uuid4().hex}


class WalletServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], wallet: Wallet, api_token: str = "") -> None:
        self.wallet = wallet
        self.api_token = api_token
        self.demos = demo_sessions(wallet)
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
        if self.command == "HEAD":
            status, headers, _ = replace(self, command="GET").respond()
            return status, headers, b""
        extra_headers: list[tuple[str, str]] = []
        self.wallet.cleanup_if_due()
        try:
            if self.command == "GET" and self.path in DASHBOARD_FILES:
                return dashboard_file(self.path)
            if self.demos is not None and self.path.startswith("/demo/"):
                status, payload = self.dispatch_demo(self.demos, extra_headers)
            else:
                status, payload = self.dispatch()
        except WalletError as error:
            status = DOMAIN_STATUS[error.code]
            payload = {"error": error.code, "message": str(error)}
        except RequestError as error:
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
            raise RequestError(403, "demo_header_required", "Open the demo page to submit changes.")
        token = read_demo_cookie(self.headers)
        if self.path == "/demo/session":
            create = self.command == "POST"
            if create:
                self.read_json(set(), allow_empty=True)
            if self.command in {"GET", "POST"}:
                try:
                    with demos.session(token, create=create) as session:
                        if session is None:
                            return 200, {"active": False, "accounts": []}
                        accounts = session.wallet.list_accounts()
                        if create:
                            extra_headers.append(("Set-Cookie", demos.cookie(session)))
                        return 200, {"active": True, "accounts": accounts}
                except DemoFull:
                    raise RequestError(503, "demo_busy", "The demo is full. Please try again later.") from None

        path = self.path.removeprefix("/demo")
        is_read = self.command == "GET" and BALANCE_PATH.fullmatch(path) is not None
        is_write = self.command == "POST" and (
            path in {"/accounts", "/transfers"} or DEPOSIT_PATH.fullmatch(path) is not None
        )
        if not (is_read or is_write):
            raise RequestError(404, "route_not_found", "Route does not exist.")
        # Read the network body before locking the sandbox registry.
        body = BytesIO(self.read_body(self.body_length())) if is_write else self.rfile
        try:
            with demos.session(token, write=is_write) as session:
                if session is None:
                    raise RequestError(410, "demo_expired", "This demo has expired. Start a new sandbox.")
                request = replace(self, wallet=session.wallet, api_token="", path=path, rfile=body, demos=None)
                return request.dispatch()
        except DemoWriteLimit:
            raise RequestError(429, "demo_limit", "This demo has reached its operation limit.") from None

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
                raise RequestError(401, "unauthorized", "Send a valid bearer token.")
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
                    source_balance, transfer_id = wallet.transfer(connection, source, destination, amount)
                    return 200, {"from_balance_paise": source_balance, "transfer_id": transfer_id}

                return self.write_post(data, transfer, transform_replay=transfer_receipt)
        raise RequestError(404, "route_not_found", "Route does not exist.")

    def write_post(
        self, data: dict[str, object], operation: Callable[[sqlite3.Connection], Response],
        *, transform_replay: ReplayTransform | None = None,
    ) -> Response:
        keys = self.headers.get_all("Idempotency-Key", [])
        identity = None
        if keys:
            if len(keys) != 1 or IDEMPOTENCY_KEY.fullmatch(keys[0]) is None:
                raise RequestError(
                    400, "invalid_idempotency_key",
                    "Send one key of 1–128 ASCII letters, digits, or characters from ._~-.",
                )
            canonical = json.dumps([self.path, data], sort_keys=True, separators=(",", ":"))
            identity = keys[0], sha256(canonical.encode("utf-8")).hexdigest()
        return self.wallet.execute_mutation(operation, identity, transform_replay)

    def body_length(self) -> int:
        lengths = self.headers.get_all("Content-Length", [])
        if "Transfer-Encoding" in self.headers or len(lengths) > 1:
            raise RequestError(400, "invalid_body", "Send one body with a Content-Length.")
        length_text = lengths[0] if lengths else "0"
        if not re.fullmatch(r"[0-9]+", length_text):
            raise RequestError(400, "invalid_body", "Content-Length must be a decimal number.")
        length_text = length_text.lstrip("0") or "0"
        if len(length_text) > len(str(MAX_BODY_BYTES)) or int(length_text) > MAX_BODY_BYTES:
            raise RequestError(413, "body_too_large", "Request body is too large.")
        return int(length_text)

    def read_body(self, length: int) -> bytes:
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise RequestError(400, "invalid_json", "Send a complete JSON object.")
        return raw

    def read_json(self, fields: set[str], allow_empty: bool = False) -> dict[str, object]:
        length = self.body_length()
        if length == 0 and allow_empty:
            return {}
        if self.headers.get_content_type() != "application/json":
            raise RequestError(415, "unsupported_media_type", "Send application/json.")
        try:
            data = json.loads(self.read_body(length).decode("utf-8"))
        except (ValueError, RecursionError):
            raise RequestError(400, "invalid_json", "Send a valid JSON object.") from None
        if not isinstance(data, dict) or data.keys() != fields:
            raise RequestError(400, "invalid_body", "Send exactly the documented fields.")
        return data

    def account_id(self, value: object) -> str:
        if not isinstance(value, str) or ACCOUNT_ID.fullmatch(value) is None:
            raise RequestError(400, "invalid_account_id", "Use the ID returned by account creation.")
        return value


class WalletHandler(BaseHTTPRequestHandler):
    server: WalletServer
    timeout = 10

    def do_GET(self) -> None:
        self.handle_request()

    def do_HEAD(self) -> None:
        self.handle_request()

    def do_POST(self) -> None:
        self.handle_request()

    def handle_request(self) -> None:
        try:
            route = urlsplit(self.path).path
        except ValueError:
            self.send_error(400, "Invalid request path")
            return
        request = WalletRequest(
            self.server.wallet, self.server.api_token, self.command,
            route, self.headers, self.rfile, self.server.demos,
        )
        status, headers, body = request.respond()
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        LOG.info("Request completed method=%r status=%s", self.command, code)
