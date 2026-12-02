# Wallet service

A local JSON API for accounts and balances in integer paise. Requires Python 3.11 or newer and uses the standard library.

```sh
python wallet.py
```

Run the HTTP integration tests with `python -m unittest -v`. The service listens on `127.0.0.1:8000` and stores balances in `wallet.sqlite3` in the working directory. Override those defaults with `WALLET_HOST`, `WALLET_PORT`, and `WALLET_DB`. Keep the service on loopback because the API has no authentication.

## API

Use `Content-Type: application/json` for requests with a body. Account IDs are the strings returned by account creation. Amounts must be positive integers, and each balance can hold up to 9,223,372,036,854,775,807 paise. Clients that use JavaScript numbers should use an integer-preserving JSON parser for amounts above 2⁵³ − 1.

| Request | JSON body | Success response |
| --- | --- | --- |
| `POST /accounts` | Empty body or `{}` | `201` with `id` and `balance_paise` |
| `POST /accounts/{id}/deposits` | `{"amount_paise": 500}` | `200` with `id` and `balance_paise` |
| `POST /transfers` | `{"from_account_id": "SOURCE_ID", "to_account_id": "DESTINATION_ID", "amount_paise": 175}` | `200` with `from_balance_paise` and `to_balance_paise` |
| `GET /accounts/{id}/balance` | Empty body | `200` with `id` and `balance_paise` |

Error responses include a machine-readable `error` code. A missing account returns `404 account_not_found`. Invalid amounts and same-account transfers return `400`. Insufficient funds and an overflowing credit return `409` with `insufficient_funds` and `balance_limit`, respectively. A refused transfer preserves both balances.

## Transfer consistency

SQLite serializes writers. A transfer acquires the write lock before reading either balance, then commits both updates in one transaction. If either update fails, SQLite rolls back the transaction. Each balance read sees committed data.

## One thing I’d change

Add idempotency keys to POST requests. I’d store the key, request fingerprint, and response in the same transaction as the balance change so a retry after a lost response can safely return the original result.
