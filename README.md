# bibliobz_agent

A Python crawler for the South Tyrolean public-library system running on
[biblio.bz.it](https://biblio.bz.it) (an OCLC "OPEN PL" patron-account
module on DotNetNuke). It logs into a patron account, records all loans,
fees, and personal data into a local SQLite database, and automatically
extends ("verlängern") loans that are about to become due — up to a
configurable per-library limit.

Built against the **Terlan** library (`https://biblio.bz.it/terlan`), but
every library on this platform shares the same page structure, so any of
them can be added by copying a block in `config.yaml`.

## Setup

```bash
pip install -r requirements.txt
cp config.example.yaml config.yaml
```

Edit `config.yaml`:

- `accounts` — a list of one or more accounts to crawl for this library,
  each with a `name`, `username` (Leseausweisnummer), and `password`. Every
  account's loans/fees/personal data are kept separate in the database,
  keyed by its `name`. For a single account you can instead just set
  top-level `username`/`password` directly on the library (shorthand for
  one account named after the library).
  - Each account can also set its own `auto_extend: true/false`, overriding
    the library's `auto_extend` just for that account (e.g. auto-renew for
    yourself but not for a family member's account). Omit it to inherit
    the library's setting.
- `extend_before_days` — extend a loan once this many days remain before
  its due date (`1` = the day before it's due).
- `auto_extend` — set to `false` to only crawl and record data without ever
  submitting an extension (dry run).
- `ntfy_topic` — an [ntfy.sh](https://ntfy.sh) (or self-hosted) topic to push
  notifications to for this library's accounts. Leave unset to disable
  notifications. Overridable per-account (e.g. separate topics per family
  member).
- `ntfy_token` — access token to authenticate publishing, if your ntfy
  topic isn't open to anonymous publish (see Notifications below).
  Overridable per-library/per-account, same pattern as `ntfy_topic`.
- `reminder_days` — which days-before-due-date to send an expiry reminder
  for (default `[10, 7, 5, 3, 2, 1]`).
- `heartbeat_days` — send a "still running" notification once this many
  days have passed since the last one (default `7`), regardless of whether
  any renewal/expiry notification fired in between. Set to `null` to
  disable. Overridable per-account, same pattern as `auto_extend`.

### Notifications (ntfy)

Three kinds of push notifications are sent (per account, to its resolved
`ntfy_topic`):

- **Renewed** — after any successful auto-extension in a run, one
  notification listing everything that was just renewed (cover image,
  title, author, account name, new due date).
- **Expiring/overdue** — active loans are grouped by due date; each group
  becomes **one notification** listing every medium due that day. A group
  fires once when its due date is exactly `reminder_days` away
  (`10, 7, 5, 3, 2, 1` by default), and then **every day** once the due
  date has passed (there's no upper bound — it keeps nagging daily until
  the item is returned or renewed). If several distinct due dates need
  notifying in the same run, the most urgent (earliest/most overdue) is
  sent first.
- **Heartbeat** — a low-priority "still running" ping sent once every
  `heartbeat_days` (default 7, per-account overridable), reporting the
  current active loan count, how many are overdue, and the fees balance.
  Exists so a crawler that's silently stopped running (cron broke, box is
  down, credentials expired) doesn't go unnoticed just because there
  happened to be no renewals/expiries to report in the meantime — if this
  stops arriving, the service itself has stopped. Tracked in a `heartbeats`
  table (one row per account, last-sent date) independent of
  `notifications_log`.
- A `notifications_log` table dedupes by `(account, loan, notice_type,
  day)`, so re-running the crawler multiple times on the same day won't
  re-send the same reminder — but an "overdue" notice is a distinct
  `notice_type` per calendar day, so it does fire again on each new day.
- Cover images are embedded as Markdown (`![](url)`) in the notification
  body, which ntfy's own apps/web client render when you open the
  notification; the raw OS push banner itself may only show the text.
- Set the global `ntfy_server` to point at a self-hosted ntfy instance
  instead of the public `https://ntfy.sh` if you'd rather not use a public
  topic (anyone who knows a public topic name can read/publish to it). If
  it's mounted behind a reverse proxy under a sub-path, include that path
  in `ntfy_server` (e.g. `http://host:port/subpath`) — the topic itself is
  a separate config value, not part of the URL.
- If the topic requires authentication to publish, set `ntfy_token` to an
  ntfy access token with publish rights on that topic; it's sent as
  `Authorization: Bearer <token>`. Generate one on the server with
  `ntfy token add <username>` (or via the web UI), and make sure that
  user/token has write access to the topic.

### Login

The login form's field names are hardcoded in `biblio_crawler/aspnet.py`
(`LOGIN_USERNAME_FIELD`, `LOGIN_PASSWORD_FIELD`, `LOGIN_SUBMIT_FIELD`),
taken from a real `/Login` page (`dnn$ctr$Login$Login_COP$...`). This
DNN control-id prefix appeared stable, so it should work unmodified across
libraries on this platform. If a library's login page differs, update
those constants.

Everything else (loans table, fees, personal data, the extend postback) is
matched generically by stable `name`/id-suffix/label-text patterns scraped
from a real account page, so it should work unmodified across libraries on
this platform.

## Running

```bash
python main.py                              # all configured libraries/accounts
python main.py --library terlan             # just one library, all its accounts
python main.py --library terlan --account georg   # a single account
python main.py --config other.yaml
python main.py --test-notify --library terlan --account georg   # send a test ntfy notification
```

`--test-notify` skips the crawl entirely and sends a single ntfy push per
selected account listing every currently active loan already stored in the
database (title, author, cover, due date) — useful for verifying ntfy
delivery/formatting/topic config without waiting for a real renewal or
expiry reminder to trigger one.

Each run appends to `logs/crawler.log` and to the SQLite database
(`biblio.sqlite3` by default).

## Database

- `media` — one row per distinct item (title, author, media group, cover,
  plus Verlag/Systematik/ISBN/Reihe/Sprache fetched once from each medium's
  detail page — `https://.../Mediensuche/Einfache-Suche?id=...` — and then
  cached; `details_fetched_at` guards against re-fetching every run).
- `loans` — one row per **borrow instance**. The same physical copy can be
  borrowed more than once over time; each occurrence gets its own row
  (`instance_number` increments) so renewal counts and history don't leak
  across separate borrows of the same item.
- `extensions` — an audit log of every extension attempt (success/failure,
  old/new due date).
- `fees_log` — a timestamped history of the "Kompletter Saldo" balance, as
  a numeric `balance` (German decimal-comma format parsed, e.g.
  `"-2,34 EUR"` → `-2.34`).
- `personal_data` — the current Ausweisnummer and Name/Vorname (e.g.
  `"Egger, Georg"`) per account.
- `notifications_log` — dedupe record of which push notifications have
  already been sent (see Notifications below).
- `heartbeats` — one row per account with the date its last "still running"
  heartbeat notification was sent (see Notifications below).

All of these tables are keyed by account `name` (the `library` column),
not by the physical library, so multiple accounts on the same library stay
separate.

## Running on Debian

```bash
sudo apt install python3 python3-venv python3-pip
git clone <this repo> /opt/bibliobz_agent   # or scp/rsync it over
cd /opt/bibliobz_agent
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp config.example.yaml config.yaml
nano config.yaml   # fill in real credentials, ntfy settings, etc.
.venv/bin/python main.py   # run once by hand to confirm login/ntfy work
```

Then schedule it daily with either cron or a systemd timer.

**Cron** (`crontab -e`):

```cron
0 8 * * * cd /opt/bibliobz_agent && .venv/bin/python main.py >> logs/cron.log 2>&1
```

**systemd timer** (more robust — logs to journald, retries, etc.):

`/etc/systemd/system/bibliobz.service`:

```ini
[Unit]
Description=biblio.bz.it crawler

[Service]
Type=oneshot
WorkingDirectory=/opt/bibliobz_agent
ExecStart=/opt/bibliobz_agent/.venv/bin/python main.py
```

`/etc/systemd/system/bibliobz.timer`:

```ini
[Unit]
Description=Run biblio.bz.it crawler daily

[Timer]
OnCalendar=08:00
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now bibliobz.timer
systemctl list-timers bibliobz.timer   # confirm it's scheduled
journalctl -u bibliobz.service         # check logs after a run
```

If your self-hosted ntfy server is on the same LAN (e.g. `192.168.1.106`),
make sure the Debian machine running the crawler can actually reach it —
same subnet/VLAN or routed, and the ntfy port open in its firewall.

## Scheduling on Windows

**Task Scheduler:**

```powershell
schtasks /create /tn "BiblioBZ Crawler" /tr "python C:\path\to\bibliobz_agent\main.py" /sc daily /st 08:00
```

## Known limitations / fragile bits

- The "Verlängerbar" (extendable) flag in the raw HTML appears to be
  finalized client-side via an async call; the crawler instead treats it as
  a best-effort pre-filter and lets the site itself be the final word: all
  loans due soon enough are selected via their `chkSelect` checkboxes and
  extended together in one mass "Verlängern"
  submission (`grdViewLoans`'s page-level `BtnExtendMediums` button — the
  same control the "Ausgewählt" checkbox column drives interactively),
  confirmed via the resulting `loansExtensionPopup` popup. Success/failure
  per loan is then verified by re-fetching the account page afterward and
  checking whether each due date actually changed — never silently assumed
  to have worked. This has been verified against real captured responses
  for both the success and failure case (see
  `biblio_crawler/parser.py::find_extension_message` for the failure-reason
  extraction).
- If a batch mixes extendable and non-extendable copies, the confirm
  popup's per-row "Status" column reports which — but this hasn't been
  observed in a real mixed-batch response yet, so the crawler doesn't rely
  on parsing that table for per-item outcomes; it only uses it for the
  logged `note`. The due-date diff after re-fetching remains the source of
  truth for what actually succeeded.
- No evidence so far that the loans grid (`grdViewLoans`) paginates once a
  patron has many active loans, but this also hasn't been tested against an
  account with a large loan count — if it does, `parser.py::parse_loans`
  would need pager-following logic added.
