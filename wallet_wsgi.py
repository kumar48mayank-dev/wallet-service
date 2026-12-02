from email.message import Message
from http import HTTPStatus
from pathlib import Path
from wsgiref.types import StartResponse, WSGIApplication, WSGIEnvironment

from wallet_core import IdempotencySettings, Wallet
from wallet_demo import demo_sessions
from wallet_http import API_TOKEN, WalletRequest


def create_application(database: Path, api_token: str) -> WSGIApplication:
    if API_TOKEN.fullmatch(api_token) is None:
        raise ValueError("A valid API token is required for WSGI hosting.")
    wallet = Wallet(database, idempotency=IdempotencySettings.from_environment())
    demos = demo_sessions(wallet, secure=True)

    def application(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        headers = Message()
        for name, variable in (
            ("Authorization", "HTTP_AUTHORIZATION"),
            ("Idempotency-Key", "HTTP_IDEMPOTENCY_KEY"),
            ("Transfer-Encoding", "HTTP_TRANSFER_ENCODING"),
            ("Content-Type", "CONTENT_TYPE"),
            ("Content-Length", "CONTENT_LENGTH"),
            ("Cookie", "HTTP_COOKIE"),
            ("X-Wallet-Demo", "HTTP_X_WALLET_DEMO"),
        ):
            value = environ.get(variable)
            if value:
                headers[name] = value
        request = WalletRequest(
            wallet, api_token, environ["REQUEST_METHOD"], environ["PATH_INFO"],
            headers, environ["wsgi.input"], demos,
        )
        status, response_headers, body = request.respond()
        start_response(f"{status} {HTTPStatus(status).phrase}", response_headers)
        return [body]

    return application
