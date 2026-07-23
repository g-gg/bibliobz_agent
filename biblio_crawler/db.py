"""SQLite persistence for crawled library data.

A single physical copy (``copy_id`` from the site, e.g. ``0064810001``) can be
borrowed more than once over time. Each borrow is stored as its own row in
``loans`` distinguished by an incrementing ``instance_number``, so loan
history and per-borrow renewal counts are kept separate.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import date
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS media (
    media_id TEXT PRIMARY KEY,
    title TEXT,
    author TEXT,
    media_group TEXT,
    detail_url TEXT,
    cover_url TEXT,
    verlag TEXT,
    systematik TEXT,
    isbn TEXT,
    reihe TEXT,
    sprache TEXT,
    details_fetched_at TEXT
);

CREATE TABLE IF NOT EXISTS loans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    library TEXT NOT NULL,
    copy_id TEXT NOT NULL,
    media_id TEXT,
    instance_number INTEGER NOT NULL,
    branch TEXT,
    due_date TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    renewal_count INTEGER NOT NULL DEFAULT 0,
    extendable INTEGER NOT NULL DEFAULT 0,
    returned_on TEXT,
    UNIQUE(library, copy_id, instance_number)
);

CREATE TABLE IF NOT EXISTS extensions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    loan_id INTEGER NOT NULL REFERENCES loans(id),
    extended_at TEXT NOT NULL,
    old_due_date TEXT,
    new_due_date TEXT,
    success INTEGER NOT NULL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS fees_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    library TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    balance REAL
);

CREATE TABLE IF NOT EXISTS personal_data (
    library TEXT PRIMARY KEY,
    membership_number TEXT,
    name TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS notifications_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL,
    loan_id INTEGER NOT NULL REFERENCES loans(id),
    notice_type TEXT NOT NULL,
    due_date TEXT,
    sent_date TEXT NOT NULL,
    UNIQUE(account, loan_id, notice_type, sent_date)
);

CREATE TABLE IF NOT EXISTS heartbeats (
    account TEXT PRIMARY KEY,
    last_sent_at TEXT NOT NULL
);
"""


@dataclass
class ScrapedLoan:
    copy_id: str
    media_id: Optional[str]
    title: Optional[str]
    author: Optional[str]
    media_group: Optional[str]
    branch: Optional[str]
    due_date: str  # ISO yyyy-mm-dd
    detail_url: Optional[str]
    cover_url: Optional[str]
    extendable: bool
    extend_postback_target: Optional[str]
    checkbox_name: Optional[str] = None


def parse_amount(text: Optional[str]) -> Optional[float]:
    """Parse a German-formatted amount like ``"-2,34 EUR"`` or
    ``"1.234,56 EUR"`` into a float. Dots are thousands separators and are
    ignored; the comma is the decimal separator.
    """
    if not text:
        return None
    cleaned = re.sub(r"[^0-9,.\-]", "", text)
    cleaned = cleaned.replace(".", "").replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None


def get_connection(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _migrate_media_details(conn)
    _migrate_fees_log_balance(conn)
    _migrate_personal_data_name(conn)
    return conn


def _migrate_media_details(conn: sqlite3.Connection) -> None:
    """Older databases predate the Verlag/Systematik/ISBN/Reihe/Sprache
    columns on ``media``. Add whichever are missing.
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(media)")}
    for col, col_type in (
        ("verlag", "TEXT"),
        ("systematik", "TEXT"),
        ("isbn", "TEXT"),
        ("reihe", "TEXT"),
        ("sprache", "TEXT"),
        ("details_fetched_at", "TEXT"),
    ):
        if col not in cols:
            conn.execute(f"ALTER TABLE media ADD COLUMN {col} {col_type}")
    conn.commit()


def _migrate_fees_log_balance(conn: sqlite3.Connection) -> None:
    """Older databases stored the fees balance as ``balance_text`` (e.g.
    ``"-2,34 EUR"``); newer ones store it as a numeric ``balance`` column.
    Add the column and backfill it if it's missing.
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(fees_log)")}
    if "balance" in cols:
        return
    conn.execute("ALTER TABLE fees_log ADD COLUMN balance REAL")
    if "balance_text" in cols:
        for row in conn.execute("SELECT id, balance_text FROM fees_log"):
            conn.execute(
                "UPDATE fees_log SET balance = ? WHERE id = ?",
                (parse_amount(row["balance_text"]), row["id"]),
            )
    conn.commit()


def _migrate_personal_data_name(conn: sqlite3.Connection) -> None:
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(personal_data)")}
    if "name" not in cols:
        conn.execute("ALTER TABLE personal_data ADD COLUMN name TEXT")
        conn.commit()


def upsert_media(conn: sqlite3.Connection, loan: ScrapedLoan) -> None:
    if not loan.media_id:
        return
    conn.execute(
        """
        INSERT INTO media (media_id, title, author, media_group, detail_url, cover_url)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(media_id) DO UPDATE SET
            title=excluded.title,
            author=excluded.author,
            media_group=excluded.media_group,
            detail_url=excluded.detail_url,
            cover_url=COALESCE(excluded.cover_url, media.cover_url)
        """,
        (loan.media_id, loan.title, loan.author, loan.media_group, loan.detail_url, loan.cover_url),
    )


def media_missing_details(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Media rows that have a detail_url but haven't had their extended
    metadata (Verlag, Systematik, ISBN, Reihe, Sprache) fetched yet.
    """
    return conn.execute(
        "SELECT * FROM media WHERE detail_url IS NOT NULL AND details_fetched_at IS NULL"
    ).fetchall()


def update_media_details(conn: sqlite3.Connection, media_id: str, details: dict) -> None:
    conn.execute(
        """
        UPDATE media SET
            verlag=?, systematik=?, isbn=?, reihe=?, sprache=?, details_fetched_at=?
        WHERE media_id=?
        """,
        (
            details.get("verlag"),
            details.get("systematik"),
            details.get("isbn"),
            details.get("reihe"),
            details.get("sprache"),
            date.today().isoformat(),
            media_id,
        ),
    )
    conn.commit()


def sync_loans(conn: sqlite3.Connection, library: str, scraped: list[ScrapedLoan]) -> list[sqlite3.Row]:
    """Reconcile scraped active loans with DB state.

    Returns the current active loan rows (post-sync) for ``library``.
    """
    today = date.today().isoformat()
    seen_copy_ids = {loan.copy_id for loan in scraped}

    active_rows = conn.execute(
        "SELECT * FROM loans WHERE library = ? AND status = 'active'", (library,)
    ).fetchall()
    active_by_copy = {row["copy_id"]: row for row in active_rows}

    # Mark loans that disappeared from the list as returned.
    for copy_id, row in active_by_copy.items():
        if copy_id not in seen_copy_ids:
            conn.execute(
                "UPDATE loans SET status='returned', returned_on=?, last_seen=? WHERE id=?",
                (today, today, row["id"]),
            )

    for loan in scraped:
        upsert_media(conn, loan)
        existing = active_by_copy.get(loan.copy_id)
        if existing is None:
            prior_count = conn.execute(
                "SELECT COUNT(*) AS c FROM loans WHERE library=? AND copy_id=?",
                (library, loan.copy_id),
            ).fetchone()["c"]
            conn.execute(
                """
                INSERT INTO loans
                    (library, copy_id, media_id, instance_number, branch, due_date,
                     first_seen, last_seen, status, renewal_count, extendable)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', 0, ?)
                """,
                (
                    library,
                    loan.copy_id,
                    loan.media_id,
                    prior_count + 1,
                    loan.branch,
                    loan.due_date,
                    today,
                    today,
                    int(loan.extendable),
                ),
            )
        else:
            conn.execute(
                "UPDATE loans SET due_date=?, branch=?, last_seen=?, extendable=? WHERE id=?",
                (loan.due_date, loan.branch, today, int(loan.extendable), existing["id"]),
            )

    conn.commit()
    return conn.execute(
        "SELECT * FROM loans WHERE library = ? AND status = 'active'", (library,)
    ).fetchall()


def record_extension(
    conn: sqlite3.Connection,
    loan_id: int,
    old_due_date: str,
    new_due_date: Optional[str],
    success: bool,
    note: str = "",
) -> None:
    now = date.today().isoformat()
    conn.execute(
        """
        INSERT INTO extensions (loan_id, extended_at, old_due_date, new_due_date, success, note)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (loan_id, now, old_due_date, new_due_date, int(success), note),
    )
    if success:
        conn.execute(
            "UPDATE loans SET renewal_count = renewal_count + 1, due_date = ?, last_seen = ? WHERE id = ?",
            (new_due_date or old_due_date, now, loan_id),
        )
    conn.commit()


def record_fees(conn: sqlite3.Connection, library: str, balance_text: Optional[str]) -> Optional[float]:
    balance = parse_amount(balance_text)
    conn.execute(
        "INSERT INTO fees_log (library, checked_at, balance) VALUES (?, ?, ?)",
        (library, date.today().isoformat(), balance),
    )
    conn.commit()
    return balance


def record_personal_data(
    conn: sqlite3.Connection,
    library: str,
    membership_number: Optional[str],
    name: Optional[str] = None,
) -> None:
    conn.execute(
        """
        INSERT INTO personal_data (library, membership_number, name, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(library) DO UPDATE SET
            membership_number=excluded.membership_number,
            name=excluded.name,
            updated_at=excluded.updated_at
        """,
        (library, membership_number, name, date.today().isoformat()),
    )
    conn.commit()


def claim_notification(
    conn: sqlite3.Connection,
    account: str,
    loan_id: int,
    notice_type: str,
    due_date: Optional[str],
    sent_date: Optional[str] = None,
) -> bool:
    """Record that a notification of ``notice_type`` for this loan is about
    to be sent "today" (``sent_date``, defaults to today). Returns True if
    this is a new claim (i.e. it hasn't already been sent for that exact
    account/loan/type/day combination) — the caller should only actually
    send the notification when this returns True. This makes re-running the
    crawler on the same day idempotent while still allowing e.g. an
    "expired" notice to be sent again on each subsequent day.
    """
    sent_date = sent_date or date.today().isoformat()
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO notifications_log (account, loan_id, notice_type, due_date, sent_date)
        VALUES (?, ?, ?, ?, ?)
        """,
        (account, loan_id, notice_type, due_date, sent_date),
    )
    conn.commit()
    return cur.rowcount == 1


def get_last_heartbeat(conn: sqlite3.Connection, account: str) -> Optional[str]:
    row = conn.execute(
        "SELECT last_sent_at FROM heartbeats WHERE account = ?", (account,)
    ).fetchone()
    return row["last_sent_at"] if row else None


def record_heartbeat(conn: sqlite3.Connection, account: str, sent_date: Optional[str] = None) -> None:
    sent_date = sent_date or date.today().isoformat()
    conn.execute(
        """
        INSERT INTO heartbeats (account, last_sent_at) VALUES (?, ?)
        ON CONFLICT(account) DO UPDATE SET last_sent_at=excluded.last_sent_at
        """,
        (account, sent_date),
    )
    conn.commit()
