"""Configuration loading for the biblio.bz.it crawler."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml

DEFAULT_REMINDER_DAYS = [10, 7, 5, 3, 2, 1]


@dataclass
class AccountConfig:
    name: str
    username: str
    password: str
    # Overrides the library's auto_extend for this account only.
    # None (default) means "inherit the library's auto_extend setting".
    auto_extend: Optional[bool] = None
    # ntfy topic for this account's notifications. None means "inherit the
    # library's ntfy_topic".
    ntfy_topic: Optional[str] = None
    # ntfy access token for this account, if it needs a different one than
    # the library/global default. None means "inherit".
    ntfy_token: Optional[str] = None
    # Overrides the library's heartbeat_days for this account only. None
    # (default) means "inherit the library's heartbeat_days setting".
    heartbeat_days: Optional[int] = None


@dataclass
class LibraryConfig:
    name: str
    base_url: str
    accounts: list[AccountConfig] = field(default_factory=list)
    login_url: Optional[str] = None
    account_url: Optional[str] = None
    extend_before_days: int = 1
    auto_extend: bool = True
    # Default ntfy topic for all accounts on this library (can be
    # overridden per-account). None disables notifications.
    ntfy_topic: Optional[str] = None
    # Default ntfy access token for this library (can be overridden
    # per-account). None means "inherit the global ntfy_token".
    ntfy_token: Optional[str] = None
    # Days-before-due-date to send an expiry reminder. Once the due date
    # has passed, a notification is sent every day regardless of this list.
    reminder_days: list[int] = field(default_factory=lambda: list(DEFAULT_REMINDER_DAYS))
    # Send a "still alive" heartbeat notification (loan/overdue counts,
    # balance) if this many days have passed since the last one, so a
    # silently-broken/stopped service doesn't go unnoticed just because no
    # renewal/expiry events happened to fire. Set to None to disable.
    heartbeat_days: Optional[int] = 7

    def __post_init__(self) -> None:
        base = self.base_url.rstrip("/")
        if self.login_url is None:
            self.login_url = f"{base}/Login"
        if self.account_url is None:
            self.account_url = f"{base}/Mein-Konto"


@dataclass
class AppConfig:
    libraries: list[LibraryConfig] = field(default_factory=list)
    database: str = "biblio.sqlite3"
    log_dir: str = "logs"
    ntfy_server: str = "https://ntfy.sh"
    # Global default ntfy access token, used when neither the library nor
    # the account specifies one. Required if your ntfy server/topic isn't
    # open to anonymous publishing.
    ntfy_token: Optional[str] = None


def load_config(path: str | Path) -> AppConfig:
    path = Path(path)
    with path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)

    libraries = []
    for lib_raw in raw.get("libraries", []):
        lib_raw = dict(lib_raw)
        accounts_raw = lib_raw.pop("accounts", None)
        username = lib_raw.pop("username", None)
        password = lib_raw.pop("password", None)

        if accounts_raw:
            accounts = [AccountConfig(**a) for a in accounts_raw]
        elif username is not None and password is not None:
            # Backward-compatible single-account shorthand: the account
            # name defaults to the library name, so DB keys for existing
            # single-account setups are unchanged.
            accounts = [AccountConfig(name=lib_raw["name"], username=username, password=password)]
        else:
            raise ValueError(
                f"Library {lib_raw.get('name')!r} needs either 'accounts: [...]' "
                "or top-level 'username'/'password'."
            )

        libraries.append(LibraryConfig(accounts=accounts, **lib_raw))

    return AppConfig(
        libraries=libraries,
        database=raw.get("database", "biblio.sqlite3"),
        log_dir=raw.get("log_dir", "logs"),
        ntfy_server=raw.get("ntfy_server", "https://ntfy.sh"),
        ntfy_token=raw.get("ntfy_token"),
    )
