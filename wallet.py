import argparse
import logging
import os
import sqlite3
from pathlib import Path

from wallet_core import IdempotencySettings, Wallet, reconciliation_errors
from wallet_http import API_TOKEN, WalletServer


LOG = logging.getLogger("wallet")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    parser = argparse.ArgumentParser(description="Run or reconcile the wallet service.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--reconcile", action="store_true", help="Check stored balances against the ledger.")
    mode.add_argument("--cleanup-idempotency", action="store_true", help="Delete expired retry keys and exit.")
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

    try:
        idempotency = IdempotencySettings.from_environment()
    except ValueError as error:
        raise SystemExit(str(error)) from None
    if args.cleanup_idempotency:
        database = Path(database_path)
        if not database.is_file():
            raise SystemExit("WALLET_DB must point to an existing database to clean up.")
        try:
            total = Wallet(database, idempotency=idempotency).cleanup_idempotency()
        except sqlite3.Error as error:
            raise SystemExit(f"Could not clean up idempotency keys: {error}") from None
        LOG.info("Expired idempotency keys removed count=%d", total)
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
        wallet = Wallet(Path(database_path), idempotency=idempotency)
        with WalletServer((host, port), wallet, api_token) as server:
            LOG.info("Wallet listening on http://%s:%d", host, port)
            server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("Wallet stopped")
    except (OSError, sqlite3.Error) as error:
        raise SystemExit(f"Could not start wallet service ({type(error).__name__}): {error}") from None


if __name__ == "__main__":
    main()
