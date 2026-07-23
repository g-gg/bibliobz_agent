"""Daily crawl entrypoint for the biblio.bz.it library account crawler.

Usage:
    python main.py [--config config.yaml] [--library terlan] [--account georg]
    python main.py --test-notify [--library terlan] [--account georg]
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from biblio_crawler.config import load_config
from biblio_crawler.crawler import run_account, send_loan_list_notification
from biblio_crawler.db import get_connection


def setup_logging(log_dir: str) -> None:
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    log_file = Path(log_dir) / "crawler.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default="config.yaml", help="Path to config YAML (default: config.yaml)")
    ap.add_argument("--library", help="Only run the named library (default: all configured libraries)")
    ap.add_argument("--account", help="Only run the named account within the selected library/libraries")
    ap.add_argument(
        "--test-notify",
        action="store_true",
        help="Instead of crawling, send a test ntfy notification listing all "
        "currently stored active loans for the selected library/account(s)",
    )
    args = ap.parse_args()

    cfg = load_config(args.config)
    setup_logging(cfg.log_dir)
    log = logging.getLogger("main")

    libraries = cfg.libraries
    if args.library:
        libraries = [lib for lib in libraries if lib.name == args.library]
        if not libraries:
            log.error("No library named %r in %s", args.library, args.config)
            return 1

    conn = get_connection(cfg.database)
    exit_code = 0
    for lib in libraries:
        accounts = lib.accounts
        if args.account:
            accounts = [a for a in accounts if a.name == args.account]
            if not accounts:
                log.error("No account named %r in library %r", args.account, lib.name)
                exit_code = 1
                continue

        for account in accounts:
            tag = f"{lib.name}/{account.name}"
            try:
                if args.test_notify:
                    sent = send_loan_list_notification(
                        conn, lib, account, tag, cfg.ntfy_server, cfg.ntfy_token
                    )
                    log.info("[%s] test notification %s", tag, "sent" if sent else "skipped")
                else:
                    summary = run_account(conn, lib, account, cfg.ntfy_server, cfg.ntfy_token)
                    log.info("[%s] summary: %s", tag, summary)
            except Exception:
                log.exception("[%s] %s failed", tag, "test notification" if args.test_notify else "crawl")
                exit_code = 1
    conn.close()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
