"""Helpers for driving an ASP.NET WebForms / DNN site (biblio.bz.it) with
plain ``requests`` — logging in, reading the current view-state, and
simulating both ``__doPostBack(...)`` links and normal submit-button clicks,
including MS AJAX ("UpdatePanel") partial-postback responses.

This module intentionally works generically (by scanning the current page's
``<form>`` for named fields) rather than hardcoding field names, since the
DNN module control-id prefix (e.g. ``ctr376``) differs per portal/library
and can change between sessions.
"""
from __future__ import annotations

import re
from typing import Optional

import requests
from bs4 import BeautifulSoup

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

_PARTIAL_RESPONSE_RE = re.compile(r"^\s*\d+\|")

# Field names on the biblio.bz.it ("OCLC OPEN PL" / DNN) login form, taken
# from a real /Login page. The numeric DNN control-id prefix here is
# "ctr" (not the "ctr376"-style instance id seen on the account page),
# which appears to be stable for the login page across this platform.
LOGIN_USERNAME_FIELD = "dnn$ctr$Login$Login_COP$txtUsername"
LOGIN_PASSWORD_FIELD = "dnn$ctr$Login$Login_COP$txtPassword"
LOGIN_SUBMIT_FIELD = "dnn$ctr$Login$Login_COP$cmdLogin"
LOGIN_SUBMIT_VALUE = "Anmeldung"


def _form_state_from_soup(soup: BeautifulSoup) -> dict[str, str]:
    """Collect current name->value pairs for all form controls on the page.

    Skips unchecked checkboxes/radios and excludes submit/button/image/reset
    inputs (a click is simulated separately by whoever calls this, only when
    relevant, by adding that one field explicitly).
    """
    fields: dict[str, str] = {}

    for inp in soup.select("input"):
        name = inp.get("name")
        if not name:
            continue
        itype = (inp.get("type") or "text").lower()
        if itype in ("checkbox", "radio"):
            if inp.has_attr("checked"):
                fields[name] = inp.get("value", "on")
        elif itype in ("submit", "button", "image", "reset", "file"):
            continue
        else:
            fields[name] = inp.get("value", "")

    for sel in soup.select("select"):
        name = sel.get("name")
        if not name:
            continue
        opt = sel.select_one("option[selected]") or sel.select_one("option")
        if opt is not None:
            fields[name] = opt.get("value", opt.get_text())

    for ta in soup.select("textarea"):
        name = ta.get("name")
        if name:
            fields[name] = ta.get_text() or ""

    return fields


def parse_partial_response(text: str) -> list[tuple[str, str, str]]:
    """Parse an MS AJAX ("UpdatePanel") partial-postback response.

    Format is a sequence of ``length|type|id|content|`` records where
    ``length`` is the character count of ``content`` (which may itself
    contain ``|``), so a naive ``split("|")`` is not safe.
    """
    blocks: list[tuple[str, str, str]] = []
    pos = 0
    n = len(text)
    while pos < n:
        pipe1 = text.index("|", pos)
        length = int(text[pos:pipe1])
        pipe2 = text.index("|", pipe1 + 1)
        type_ = text[pipe1 + 1:pipe2]
        pipe3 = text.index("|", pipe2 + 1)
        id_ = text[pipe2 + 1:pipe3]
        content_start = pipe3 + 1
        content = text[content_start:content_start + length]
        blocks.append((type_, id_, content))
        pos = content_start + length
        if pos < n and text[pos] == "|":
            pos += 1
    return blocks


def is_partial_response(text: str) -> bool:
    return bool(_PARTIAL_RESPONSE_RE.match(text))


def merge_partial_response(previous_soup: BeautifulSoup, text: str) -> BeautifulSoup:
    """Apply a partial-postback response onto a copy of the previous page.

    Updates hidden-field values (view state / event validation) and replaces
    the HTML of any updated panels, so the result can keep being parsed like
    a normal full page.
    """
    soup = BeautifulSoup(str(previous_soup), "lxml")
    for type_, id_, content in parse_partial_response(text):
        if type_ == "hiddenField":
            inp = soup.find(id=id_) or soup.find(attrs={"name": id_})
            if inp is not None:
                inp["value"] = content
        elif type_ == "updatePanel":
            panel = soup.find(id=id_)
            if panel is not None:
                fragment = BeautifulSoup(content, "lxml")
                panel.clear()
                for child in list(fragment.contents):
                    panel.append(child.extract())
    return soup


class AspNetSession:
    """A ``requests`` session plus the current page's parsed form state."""

    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        self.soup: Optional[BeautifulSoup] = None
        self.url: Optional[str] = None

    def get(self, url: str) -> BeautifulSoup:
        resp = self.session.get(url)
        resp.raise_for_status()
        self.soup = BeautifulSoup(resp.text, "lxml")
        self.url = url
        return self.soup

    def login(
        self,
        login_url: str,
        account_url: str,
        username: str,
        password: str,
    ) -> BeautifulSoup:
        soup = self.get(login_url)
        fields = _form_state_from_soup(soup)

        if soup.find(attrs={"name": LOGIN_USERNAME_FIELD}) is None or soup.find(
            attrs={"name": LOGIN_PASSWORD_FIELD}
        ) is None:
            raise RuntimeError(
                f"Login form fields {LOGIN_USERNAME_FIELD!r}/{LOGIN_PASSWORD_FIELD!r} "
                f"not found on {login_url}. The login page markup may have changed; "
                "inspect it and update the LOGIN_*_FIELD constants in aspnet.py."
            )

        fields[LOGIN_USERNAME_FIELD] = username
        fields[LOGIN_PASSWORD_FIELD] = password
        fields[LOGIN_SUBMIT_FIELD] = LOGIN_SUBMIT_VALUE

        resp = self.session.post(login_url, data=fields)
        resp.raise_for_status()

        return self.get(account_url)

    def postback(self, url: str, event_target: str, event_argument: str = "") -> BeautifulSoup:
        """Simulate ``javascript:__doPostBack(event_target, event_argument)``."""
        assert self.soup is not None, "call get()/login() first"
        fields = _form_state_from_soup(self.soup)
        fields["__EVENTTARGET"] = event_target
        fields["__EVENTARGUMENT"] = event_argument
        resp = self.session.post(url, data=fields)
        resp.raise_for_status()
        if is_partial_response(resp.text):
            self.soup = merge_partial_response(self.soup, resp.text)
        else:
            self.soup = BeautifulSoup(resp.text, "lxml")
        self.url = url
        return self.soup

    def click_submit(self, url: str, button_name: str, button_value: str = "") -> BeautifulSoup:
        """Simulate clicking a real ``<input type="submit">`` (not a
        ``__doPostBack`` link): the button's own name/value is posted
        alongside the rest of the form, with no ``__EVENTTARGET``.
        """
        return self.submit(url, {button_name: button_value})

    def submit(self, url: str, extra_fields: dict[str, str]) -> BeautifulSoup:
        """POST the current form state merged with ``extra_fields``. Used for
        interactions that are more than a single button click — e.g. checking
        one or more ``chkSelect`` checkboxes (which ``_form_state_from_soup``
        otherwise drops, since they're unchecked in the raw markup) together
        with clicking the mass-extend button, all in one request.
        """
        assert self.soup is not None, "call get()/login() first"
        fields = _form_state_from_soup(self.soup)
        fields.update(extra_fields)
        resp = self.session.post(url, data=fields)
        resp.raise_for_status()
        if is_partial_response(resp.text):
            self.soup = merge_partial_response(self.soup, resp.text)
        else:
            self.soup = BeautifulSoup(resp.text, "lxml")
        self.url = url
        return self.soup
