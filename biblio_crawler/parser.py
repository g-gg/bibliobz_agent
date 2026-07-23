"""Parsing of the biblio.bz.it ("OCLC OPEN PL" / DNN) patron account page.

Elements are located by stable attributes (``name="grdViewLoans"``, id
*suffixes*, label text) rather than the full DNN control id, since the
numeric module-instance prefix (e.g. ``ctr376``) varies per portal/library
and can change between sessions.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Optional

from bs4 import BeautifulSoup, Tag

from .db import ScrapedLoan

_POSTBACK_RE = re.compile(r"__doPostBack\('([^']+)'")
_MEDIA_ID_RE = re.compile(r"[?&]id=(\w+)")


def _label_value(td: Tag) -> Optional[str]:
    """A loans-table cell looks like
    ``<span class="oclc-module-label">Verfasser:</span><span>Wert</span>``.
    Return the non-label span's text.
    """
    for sp in td.find_all("span", recursive=False):
        classes = sp.get("class") or []
        if "oclc-module-label" not in classes:
            text = sp.get_text(strip=True)
            return text or None
    text = td.get_text(strip=True)
    return text or None


def _parse_date(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    m = re.match(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", raw.strip())
    if not m:
        return None
    day, month, year = (int(x) for x in m.groups())
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _extract_cover_url(data_sources: Optional[str]) -> Optional[str]:
    if not data_sources:
        return None
    for token in data_sources.split("|"):
        if token.startswith("http"):
            return token
    return None


def parse_loans(soup: BeautifulSoup) -> list[ScrapedLoan]:
    table = soup.find("table", attrs={"name": "grdViewLoans"})
    if table is None:
        return []

    loans: list[ScrapedLoan] = []
    for row in table.find_all("tr"):
        if row.find("th") is not None:
            continue  # header row

        copy_id_input = row.select_one("input[name$='CopyIdChx']")
        if copy_id_input is None:
            continue
        copy_id = copy_id_input.get("value")
        if not copy_id:
            continue

        tds = row.find_all("td", recursive=False)
        if len(tds) < 8:
            continue

        img = row.select_one("img[data-sources]")
        cover_url = _extract_cover_url(img.get("data-sources")) if img else None

        title_link = tds[2].find("a")
        title = title_link.get_text(strip=True) if title_link else None
        detail_url = title_link.get("href") if title_link else None
        media_id = None
        if detail_url:
            m = _MEDIA_ID_RE.search(detail_url)
            if m:
                media_id = m.group(1)

        author = _label_value(tds[3])
        media_group = _label_value(tds[4])
        branch = _label_value(tds[5])
        due_date = _parse_date(_label_value(tds[6]))
        if due_date is None:
            continue

        extend_link = tds[7].select_one("a[id*='BtnExtendThis']")
        extend_target = None
        extendable = False
        if extend_link is not None and extend_link.get("href"):
            m = _POSTBACK_RE.search(extend_link["href"])
            if m:
                extend_target = m.group(1)
                extendable = True

        checkbox = tds[0].select_one("input[type='checkbox']")
        checkbox_name = checkbox.get("name") if checkbox is not None else None

        loans.append(
            ScrapedLoan(
                copy_id=copy_id,
                media_id=media_id,
                title=title,
                author=author,
                media_group=media_group,
                branch=branch,
                due_date=due_date,
                detail_url=detail_url,
                cover_url=cover_url,
                extendable=extendable,
                extend_postback_target=extend_target,
                checkbox_name=checkbox_name,
            )
        )
    return loans


def parse_fees_balance(soup: BeautifulSoup) -> Optional[str]:
    el = soup.find(id=re.compile(r"lblTotalSaldoData$"))
    if el is not None:
        text = el.get_text(strip=True)
        if text:
            return text

    label = soup.find(string=re.compile(r"Kompletter Saldo"))
    if label is not None:
        parent = label.find_parent(["span", "label"])
        if parent is not None:
            nxt = parent.find_next_sibling("span")
            if nxt is not None:
                return nxt.get_text(strip=True)
    return None


def parse_membership_number(soup: BeautifulSoup) -> Optional[str]:
    # Scoped to the "Persönliche Daten" tab's own control path: the
    # "change data" popup has a same-named-suffix *input* field earlier in
    # the document that would otherwise match first (and is empty/editable,
    # not the real value).
    el = soup.find(id=re.compile(r"ucPatronAccountView_LblMembershipNumberData$"))
    if el is not None:
        text = el.get_text(strip=True)
        return text or None
    return None


def parse_patron_name(soup: BeautifulSoup) -> Optional[str]:
    """The "Name, Vorname" field ("Nachname, Vorname", e.g. "Egger, Georg")
    from the Persönliche Daten tab.
    """
    el = soup.find(id=re.compile(r"ucPatronAccountView_LblNameData$"))
    if el is not None:
        text = el.get_text(strip=True)
        return text or None
    return None


def _text_by_id_suffix(soup: BeautifulSoup, suffix: str) -> Optional[str]:
    el = soup.find(id=re.compile(re.escape(suffix) + r"$"))
    if el is None:
        return None
    text = el.get_text(strip=True)
    return text or None


def parse_media_details(soup: BeautifulSoup) -> dict:
    """Parse the extended metadata shown on a medium's detail page
    (``.../Mediensuche/Einfache-Suche?id=...``): Verlag, Systematik, ISBN,
    Reihe, Sprache. Elements are matched by their stable id *suffix*
    (the DNN module-instance prefix, e.g. ``ctr378``, varies per page load).
    """
    verlag = _text_by_id_suffix(soup, "LblManufacturerValue")
    isbn = _text_by_id_suffix(soup, "Lbl1stIsbnValue")
    sprache = _text_by_id_suffix(soup, "LblLanguageValue")

    systematik = None
    systematik_link = soup.find(id=re.compile(r"LinkSystematic_0$"))
    if systematik_link is not None:
        systematik = systematik_link.get_text(strip=True) or None

    # The page has two "...spanSeriesTitle" elements: an earlier, always-empty
    # one in the "mediumview" summary block, and the real one (with the
    # series link/text) further down in the "CatalogueDetailView" section.
    # Matching by suffix alone would grab the first (empty) one, so scan all
    # matches and use the first that actually has content.
    reihe = None
    for reihe_span in soup.find_all(id=re.compile(r"spanSeriesTitle$")):
        link = reihe_span.find("a")
        if link is not None and link.get_text(strip=True):
            reihe = link.get_text(strip=True)
            break
        fallback = reihe_span.find("span")
        if fallback is not None and fallback.get_text(strip=True):
            reihe = fallback.get_text(strip=True)
            break

    return {
        "verlag": verlag,
        "systematik": systematik,
        "isbn": isbn,
        "reihe": reihe,
        "sprache": sprache,
    }


def find_mass_extend_button(soup: BeautifulSoup) -> Optional[tuple[str, str]]:
    """Locate the loans tab's "Verlängern" mass-action button (top variant,
    ``...BtnExtendMediums``; there's an identical ``...BtnExtendMediumsBottom``
    further down the page). Submitting it together with one or more checked
    ``chkSelect`` checkboxes triggers the same ``loansExtensionPopup``
    confirmation flow as the (now unused) per-row ``BtnExtendThis`` link.
    Returns (name, value) if present.
    """
    btn = soup.select_one("input[name$='BtnExtendMediums']")
    if btn is not None and btn.get("name"):
        return btn["name"], btn.get("value", "")
    return None


def find_extension_confirm_button(soup: BeautifulSoup) -> Optional[tuple[str, str]]:
    """After triggering the mass-extend button (or, previously, a
    ``BtnExtendThis`` postback), biblio.bz.it shows a confirmation popup
    ("Verlängerung bestätigen") with a ``...loansExtensionPopup$btnDefault``
    submit button that must be clicked to actually perform the extension(s).
    Returns (name, value) if present.
    """
    btn = soup.select_one("input[name*='loansExtensionPopup$btnDefault']")
    if btn is not None and btn.get("name"):
        return btn["name"], btn.get("value", "")
    return None


def find_extension_message(soup: BeautifulSoup) -> Optional[str]:
    """Best-effort extraction of any explanatory message the site shows
    after an extend attempt: the confirmation popup's per-row "Status"
    column (e.g. "Keine Verlängerung möglich. Das neue Fristdatum darf nicht
    vor dem Leihfristende liegen." for a copy that turned out not to be
    extendable after all), the terminal ``extensionsPopup``'s failure label
    ("Ihre Verlängerung konnte nicht durchgeführt werden."), or the generic
    ``messagePopup``/``ImageExtensionDetails`` fallbacks. Per-copy
    success/failure is still determined by re-fetching and diffing due
    dates — this is only captured for the extensions log's ``note`` column.
    """
    for el in soup.find_all(id=re.compile(r"LblExtensionFailed$")):
        text = el.get_text(strip=True)
        if text:
            return text
    statuses = []
    table = soup.find("table", attrs={"name": "grdViewLoansExtension"})
    if table is not None:
        for row in table.find_all("tr"):
            if row.find("th") is not None:
                continue
            tds = row.find_all("td", recursive=False)
            if not tds:
                continue
            status = tds[-1].get_text(strip=True)
            if status:
                statuses.append(status)
    if statuses:
        return "; ".join(dict.fromkeys(statuses))  # de-duplicated, order preserved
    for el in soup.find_all(id=re.compile(r"messagePopup_lblMessage$")):
        text = el.get_text(strip=True)
        if text:
            return text
    for el in soup.find_all("span", class_="ImageExtensionDetails"):
        text = el.get_text(strip=True)
        if text:
            return text
    return None
