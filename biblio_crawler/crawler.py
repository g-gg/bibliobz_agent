"""Orchestrates one crawl run for a single account: login, scrape, persist,
auto-extend loans that are close to their due date, and send ntfy push
notifications for renewals and upcoming/overdue expirations.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import date, timedelta
from typing import Optional

from bs4 import BeautifulSoup

from . import db, notify, parser
from .aspnet import AspNetSession
from .config import AccountConfig, LibraryConfig
from .db import ScrapedLoan

log = logging.getLogger(__name__)


def _extend_loans_mass(
    session: AspNetSession,
    account_url: str,
    loans: list[ScrapedLoan],
) -> Optional[BeautifulSoup]:
    """Check every given loan's ``chkSelect`` checkbox and submit the
    page-level mass-extend button in one request, then — if a confirmation
    popup appears — click its "Verlängerung durchführen" button. Returns the
    final page soup so the caller can look for any message the site
    displayed, or ``None`` if the mass-extend button couldn't be located.
    """
    mass_button = parser.find_mass_extend_button(session.soup)
    if mass_button is None:
        return None
    button_name, button_value = mass_button

    fields = {loan.checkbox_name: "on" for loan in loans if loan.checkbox_name}
    fields[button_name] = button_value

    soup = session.submit(account_url, fields)
    confirm = parser.find_extension_confirm_button(soup)
    if confirm is not None:
        name, value = confirm
        soup = session.click_submit(account_url, name, value)
    return soup


def _medium_line(loan: ScrapedLoan, account_name: str) -> str:
    lines = []
    if loan.cover_url:
        lines.append(f"![Cover]({loan.cover_url})")
    title = loan.title or "(unbekannter Titel)"
    author = f" von {loan.author}" if loan.author else ""
    lines.append(f"**{title}**{author} — _{account_name}_")
    return "\n".join(lines)


def send_loan_list_notification(
    conn: sqlite3.Connection,
    cfg: LibraryConfig,
    account: AccountConfig,
    tag: str,
    ntfy_server: str,
    ntfy_token: Optional[str],
) -> bool:
    """Send a test ntfy notification listing every currently active loan for
    this account, straight from the database (no live login/crawl). Used by
    ``main.py --test-notify`` to verify ntfy delivery/formatting without
    waiting for a real renewal or expiry to trigger one. Returns False if no
    ntfy_topic is configured for this account.
    """
    topic = account.ntfy_topic or cfg.ntfy_topic
    if not topic:
        log.warning("[%s] no ntfy_topic configured, cannot send test notification", tag)
        return False
    token = account.ntfy_token or cfg.ntfy_token or ntfy_token

    rows = conn.execute(
        """
        SELECT l.copy_id, l.media_id, l.due_date, l.branch,
               m.title, m.author, m.media_group, m.detail_url, m.cover_url
        FROM loans l JOIN media m ON l.media_id = m.media_id
        WHERE l.library = ? AND l.status = 'active'
        ORDER BY l.due_date
        """,
        (account.name,),
    ).fetchall()

    loans = [
        ScrapedLoan(
            copy_id=row["copy_id"],
            media_id=row["media_id"],
            title=row["title"],
            author=row["author"],
            media_group=row["media_group"],
            branch=row["branch"],
            due_date=row["due_date"],
            detail_url=row["detail_url"],
            cover_url=row["cover_url"],
            extendable=False,
            extend_postback_target=None,
        )
        for row in rows
    ]

    title = f"Test: {len(loans)} Medium(en) ausgeliehen"
    if loans:
        blocks = []
        for loan in loans:
            due_fmt = date.fromisoformat(loan.due_date).strftime("%d.%m.%Y")
            blocks.append(f"{_medium_line(loan, account.name)}\nFrist: {due_fmt}")
        message = "\n\n".join(blocks)
    else:
        message = "Keine aktiven Ausleihen."

    notify.send_ntfy(
        ntfy_server, topic, title, message, priority=3, tags=["information_source"], token=token
    )
    return True


def _send_renewal_notification(
    ntfy_server: str,
    topic: str,
    token: Optional[str],
    tag: str,
    account_name: str,
    renewed: list[tuple[ScrapedLoan, str]],
) -> None:
    if not renewed:
        return
    title = f"{len(renewed)} Medium(en) verlängert"
    blocks = []
    for loan, new_due in renewed:
        due_fmt = date.fromisoformat(new_due).strftime("%d.%m.%Y")
        blocks.append(f"{_medium_line(loan, account_name)}\nNeue Frist: {due_fmt}")
    message = "\n\n".join(blocks)
    try:
        notify.send_ntfy(
            ntfy_server, topic, title, message, priority=3, tags=["white_check_mark"], token=token
        )
    except Exception:
        log.exception("[%s] failed to send ntfy renewal notification", tag)


def _send_expiry_notifications(
    conn: sqlite3.Connection,
    cfg: LibraryConfig,
    account: AccountConfig,
    tag: str,
    ntfy_server: str,
    topic: str,
    token: Optional[str],
    active_rows: list[sqlite3.Row],
    by_copy_id: dict[str, ScrapedLoan],
) -> None:
    today = date.today()

    # Group active loans by due date; each due date becomes one notification.
    # A due date is either "reminder_<days_left>" (days_left in
    # cfg.reminder_days) or "expired" (due date already passed) — never both.
    groups: dict[str, list[tuple[sqlite3.Row, ScrapedLoan]]] = {}
    notice_type_by_date: dict[str, str] = {}

    for row in active_rows:
        loan = by_copy_id.get(row["copy_id"])
        if loan is None:
            continue
        due = date.fromisoformat(row["due_date"])
        days_left = (due - today).days
        if days_left < 0:
            notice_type = "expired"
        elif days_left in cfg.reminder_days:
            notice_type = f"reminder_{days_left}"
        else:
            continue
        groups.setdefault(row["due_date"], []).append((row, loan))
        notice_type_by_date[row["due_date"]] = notice_type

    # Most urgent first: earliest due date sorts first, so long-overdue
    # items come before items merely approaching their due date.
    for due_date in sorted(groups):
        notice_type = notice_type_by_date[due_date]
        candidates = groups[due_date]

        to_send = [
            (row, loan)
            for row, loan in candidates
            if db.claim_notification(conn, account.name, row["id"], notice_type, due_date)
        ]
        if not to_send:
            continue  # already notified today for this exact date/type

        due = date.fromisoformat(due_date)
        due_fmt = due.strftime("%d.%m.%Y")
        days_left = (due - today).days
        if notice_type == "expired":
            title = f"{len(to_send)} Medium(en) überfällig seit {due_fmt} ({-days_left} Tag(e))"
            tags = ["rotating_light"]
            priority = 5
        else:
            title = f"{len(to_send)} Medium(en) laufen am {due_fmt} ab (in {days_left} Tag(en))"
            tags = ["warning"]
            priority = 4 if days_left <= 2 else 3

        message = "\n\n".join(_medium_line(loan, account.name) for _, loan in to_send)
        try:
            notify.send_ntfy(
                ntfy_server, topic, title, message, priority=priority, tags=tags, token=token
            )
        except Exception:
            log.exception("[%s] failed to send ntfy expiry notification for %s", tag, due_date)


def _send_heartbeat_notification(
    conn: sqlite3.Connection,
    cfg: LibraryConfig,
    account: AccountConfig,
    tag: str,
    ntfy_server: str,
    topic: str,
    token: Optional[str],
    active_rows: list[sqlite3.Row],
    fees_balance: Optional[float],
) -> None:
    """Send a periodic "still running" heartbeat so a silently-broken or
    stopped service doesn't go unnoticed just because no renewal/expiry
    event happened to fire in a while. Fires once every ``heartbeat_days``
    (library default, overridable per account) regardless of what else
    happened in this run.
    """
    heartbeat_days = account.heartbeat_days if account.heartbeat_days is not None else cfg.heartbeat_days
    if heartbeat_days is None:
        return

    today = date.today()
    last_sent = db.get_last_heartbeat(conn, account.name)
    if last_sent is not None and (today - date.fromisoformat(last_sent)).days < heartbeat_days:
        return

    overdue = sum(1 for row in active_rows if date.fromisoformat(row["due_date"]) < today)
    balance = f"{fees_balance:.2f} EUR".replace(".", ",") if fees_balance is not None else "unbekannt"

    title = f"{account.name}: Dienst läuft"
    message = (
        f"{len(active_rows)} Medium(en) ausgeliehen, {overdue} überfällig.\n"
        f"Saldo: {balance}"
    )
    try:
        notify.send_ntfy(
            ntfy_server, topic, title, message, priority=1, tags=["gear"], token=token
        )
        db.record_heartbeat(conn, account.name, today.isoformat())
    except Exception:
        log.exception("[%s] failed to send ntfy heartbeat notification", tag)


def run_account(
    conn: sqlite3.Connection,
    cfg: LibraryConfig,
    account: AccountConfig,
    ntfy_server: str = "https://ntfy.sh",
    ntfy_token: Optional[str] = None,
) -> dict:
    """Run one crawl+extend cycle for a single account on a library.

    ``account.name`` is used as the DB scoping key (loans/fees/personal
    data), so different accounts on the same library are kept separate.
    Returns a small summary dict for logging/reporting.
    """
    key = account.name
    tag = f"{cfg.name}/{account.name}"
    summary = {
        "library": cfg.name,
        "account": account.name,
        "loans_seen": 0,
        "extend_attempted": 0,
        "extend_succeeded": 0,
        "extend_failed": 0,
        "fees_balance": None,
        "membership_number": None,
        "name": None,
    }

    session = AspNetSession()
    soup = session.login(
        login_url=cfg.login_url,
        account_url=cfg.account_url,
        username=account.username,
        password=account.password,
    )

    scraped_loans = parser.parse_loans(soup)
    summary["loans_seen"] = len(scraped_loans)
    log.info("[%s] found %d active loan(s)", tag, len(scraped_loans))

    fees_balance_text = parser.parse_fees_balance(soup)
    summary["fees_balance"] = db.record_fees(conn, key, fees_balance_text)

    membership_number = parser.parse_membership_number(soup)
    patron_name = parser.parse_patron_name(soup)
    db.record_personal_data(conn, key, membership_number, patron_name)
    summary["membership_number"] = membership_number
    summary["name"] = patron_name

    active_rows = db.sync_loans(conn, key, scraped_loans)
    by_copy_id: dict[str, ScrapedLoan] = {l.copy_id: l for l in scraped_loans}

    for media_row in db.media_missing_details(conn):
        try:
            detail_soup = session.get(media_row["detail_url"])
            details = parser.parse_media_details(detail_soup)
        except Exception:
            log.exception(
                "[%s] failed to fetch media details for %s", tag, media_row["media_id"]
            )
            continue
        db.update_media_details(conn, media_row["media_id"], details)
        log.info("[%s] fetched details for media %s", tag, media_row["media_id"])

    auto_extend = cfg.auto_extend if account.auto_extend is None else account.auto_extend
    renewed: list[tuple[ScrapedLoan, str]] = []

    if not auto_extend:
        log.info("[%s] auto_extend disabled, skipping renewals", tag)
    else:
        threshold = date.today() + timedelta(days=cfg.extend_before_days)

        candidates: list[tuple[sqlite3.Row, ScrapedLoan]] = []
        for row in active_rows:
            loan = by_copy_id.get(row["copy_id"])
            if loan is None or not loan.extendable or not loan.checkbox_name:
                continue

            due = date.fromisoformat(row["due_date"])
            if due > threshold:
                continue  # not due soon enough yet

            candidates.append((row, loan))

        if candidates:
            log.info(
                "[%s] mass-extending %d loan(s): %s",
                tag, len(candidates), ", ".join(loan.title or loan.copy_id for _, loan in candidates),
            )
            summary["extend_attempted"] = len(candidates)

            try:
                extend_soup = _extend_loans_mass(
                    session, cfg.account_url, [loan for _, loan in candidates]
                )
                if extend_soup is None:
                    raise RuntimeError("mass-extend button not found on page")
            except Exception as exc:  # noqa: BLE001 - record and continue
                log.exception("[%s] mass-extend submission failed", tag)
                for row, _ in candidates:
                    db.record_extension(conn, row["id"], row["due_date"], None, False, note=str(exc))
                summary["extend_failed"] = len(candidates)
                extend_soup = None

            if extend_soup is not None:
                site_message = parser.find_extension_message(extend_soup)

                # Re-fetch fresh state to verify which due dates actually moved.
                verify_soup = session.get(cfg.account_url)
                verify_loans = {l.copy_id: l for l in parser.parse_loans(verify_soup)}

                for row, loan in candidates:
                    new_loan = verify_loans.get(loan.copy_id)
                    old_due = row["due_date"]
                    new_due = new_loan.due_date if new_loan else None

                    success = new_due is not None and new_due != old_due
                    db.record_extension(
                        conn, row["id"], old_due, new_due, success, note=site_message or ""
                    )
                    if success:
                        summary["extend_succeeded"] += 1
                        log.info(
                            "[%s] extended copy %s: %s -> %s", tag, loan.copy_id, old_due, new_due
                        )
                        renewed.append((loan, new_due))
                    else:
                        summary["extend_failed"] += 1
                        log.warning(
                            "[%s] extension for copy %s did not change the due date (still %s)%s",
                            tag, loan.copy_id, old_due,
                            f" — site said: {site_message!r}" if site_message else "",
                        )

    topic = account.ntfy_topic or cfg.ntfy_topic
    if topic:
        token = account.ntfy_token or cfg.ntfy_token or ntfy_token
        _send_renewal_notification(ntfy_server, topic, token, tag, account.name, renewed)
        # Re-read due dates: any successful renewals above changed them, and
        # we don't want a "due soon" reminder for something just renewed.
        fresh_rows = conn.execute(
            "SELECT * FROM loans WHERE library = ? AND status = 'active'", (key,)
        ).fetchall()
        _send_expiry_notifications(
            conn, cfg, account, tag, ntfy_server, topic, token, fresh_rows, by_copy_id
        )
        _send_heartbeat_notification(
            conn, cfg, account, tag, ntfy_server, topic, token, fresh_rows, summary["fees_balance"]
        )

    return summary


def run_library(
    conn: sqlite3.Connection,
    cfg: LibraryConfig,
    ntfy_server: str = "https://ntfy.sh",
    ntfy_token: Optional[str] = None,
) -> list[dict]:
    """Run every configured account for a single library."""
    return [run_account(conn, cfg, account, ntfy_server, ntfy_token) for account in cfg.accounts]
