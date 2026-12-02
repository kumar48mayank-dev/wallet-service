from email.message import Message
from http import HTTPStatus
from pathlib import Path
from wsgiref.types import StartResponse, WSGIApplication, WSGIEnvironment

from wallet import API_TOKEN, Wallet, WalletRequest, demo_wallet
from wallet_demo import DemoSessions


def create_application(database: Path, api_token: str) -> WSGIApplication:
    if API_TOKEN.fullmatch(api_token) is None:
        raise ValueError("A valid API token is required for WSGI hosting.")
    wallet = Wallet(database)
    demos = DemoSessions(demo_wallet, secure=True)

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
        path = environ["PATH_INFO"]
        if query := environ.get("QUERY_STRING"):
            path += "?" + query
        request = WalletRequest(
            wallet, api_token, environ["REQUEST_METHOD"], path, headers, environ["wsgi.input"], demos
        )
        status, response_headers, body = request.respond()
        start_response(f"{status} {HTTPStatus(status).phrase}", response_headers)
        return [body]

    return application
