# Wallet service

[![Python tests](https://github.com/kumar48mayank-dev/wallet-service/actions/workflows/tests.yml/badge.svg)](https://github.com/kumar48mayank-dev/wallet-service/actions/workflows/tests.yml)

A JSON API for accounts and balances in integer paise. Requires Python 3.11 or newer and uses the standard library.

The public demo lets you open accounts, deposit paise, transfer funds, and inspect balances in a 30-minute sandbox. Start a demo to get two sample accounts. Sandbox balances survive server restarts until the session expires. [Live wallet demo](https://kumarmayank.pythonanywhere.com/)

Use `/health` to check service availability. The standalone wallet API accepts a bearer token when configured.

## Run locally

```sh
python wallet.py
```

Run the HTTP integration tests with `python -m unittest -v`. The service listens on `127.0.0.1:8000` and stores balances in `wallet.sqlite3` in the working directory. Override those defaults with `WALLET_HOST`, `WALLET_PORT`, and `WALLET_DB`.

## API

Use `Content-Type: application/json` for requests with a body. Account IDs are the strings returned by account creation. Amounts must be positive integers, and each balance can hold up to 9,223,372,036,854,775,807 paise. Clients that use JavaScript numbers should use an integer-preserving JSON parser for amounts above 2⁵³ − 1.

| Request | JSON body | Success response |
| --- | --- | --- |
| `POST /accounts` | Empty body or `{}` | `201` with `id` and `balance_paise` |
| `POST /accounts/{id}/deposits` | `{"amount_paise": 500}` | `200` with `id` and `balance_paise` |
| `POST /transfers` | `{"from_account_id": "SOURCE_ID", "to_account_id": "DESTINATION_ID", "amount_paise": 175}` | `200` with `from_balance_paise` and `transfer_id` |
| `GET /accounts/{id}/balance` | Empty body | `200` with `id` and `balance_paise` |
| `GET /health` | Empty body | `200` with `status` |

Error responses include a machine-readable `error` code. A missing account returns `404 account_not_found`. Invalid amounts and same-account transfers return `400`. Insufficient funds and an overflowing credit return `409` with `insufficient_funds` and `balance_limit`, respectively. A refused transfer preserves both balances.

## Transfer consistency

SQLite serializes writers. A transfer acquires the write lock before reading either balance, then commits both updates in one transaction. If either update fails, SQLite rolls back the transaction. Each balance read sees committed data.

## Safe retries

Send an `Idempotency-Key` header on any POST, using a fresh key for each intended operation. A key may contain 1–128 ASCII letters, digits, or characters from `._~-`. Until the key expires, a retry with the same key, endpoint, and JSON values replays the result, even after a restart. JSON field order does not affect matching. Reusing a live key with a different endpoint or payload returns `409 idempotency_conflict`.

SQLite records a successful key and its result atomically. Keys expire after 24 hours by default. Treat an expired key as a new request, so only retry an uncertain mutation within the retention window. Configure the window with `WALLET_IDEMPOTENCY_TTL_SECONDS`. Startup grants existing keys one full window. Replays of older transfer receipts follow the new response format.

`python wallet.py --cleanup-idempotency` deletes expired keys from `WALLET_DB` in batches and exits. The running app also cleans one batch on a request at most once every five minutes by default. `WALLET_IDEMPOTENCY_CLEANUP_INTERVAL_SECONDS` sets that interval. An hourly GitHub workflow invokes the hosted health endpoint to trigger cleanup when there is no demo traffic.

## Hosting

Run `python wallet.py` as a single instance behind an HTTPS proxy. Set `WALLET_HOST=0.0.0.0`, set `WALLET_DB` to a file on a persistent volume, and set `WALLET_API_TOKEN` in the host's secret settings. The service stores isolated sandboxes beside that file in a directory ending in `.demos`. Use a random token of 32–128 ASCII letters, digits, hyphens, or underscores. The service uses the platform's `PORT` if `WALLET_PORT` is unset. Send `Authorization: Bearer <token>` when calling the wallet endpoints. `/health` is public.

For a managed WSGI host such as PythonAnywhere, use `wallet_wsgi.create_application(database_path, api_token)` as the application factory. Provide an absolute path on persistent storage and load the token from the host's secret settings or a private file outside the repository.
