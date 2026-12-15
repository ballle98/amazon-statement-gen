# amazon-statement-gen

This tool takes a Prime Visa statement PDF, finds Amazon order IDs with `pdftotext`, enriches them with Amazon order data, and either writes a GnuCash-importable CSV or updates the `Description` field of transactions already imported into a GnuCash SQLite book. In book-only mode it can skip the statement and recover order IDs from Amazon transaction history for a date range.

GnuCash mode does not create transactions, change amounts, or touch splits/transfers. It only rewrites `transactions.description` for matching existing transactions.

Amazon retired its Order History Tool in March 2023. Order history can instead be exported with the [Amazon Order History Reporter](https://chrome.google.com/webstore/detail/amazon-order-history-repo/mgkilgclilajckgnedgjgnfdokkgnibi) Chrome extension ([source](https://github.com/philipmulcahy/azad)).

When an orders report CSV is not available, the tool can fetch order history directly from Amazon using the [amazon-orders](https://github.com/alexdlaird/amazon-orders) library.

# Requirements

- Python 3.12 or newer
- `pdftotext` from [Xpdf](https://www.xpdfreader.com/download.html) or Poppler on `PATH` (`sudo apt install poppler-utils` on Debian/Ubuntu; Poppler 26+ is supported through the `-layout` fallback). Only statement/PDF mode needs it; book-only mode does not.
- Playwright with a browser binary (`playwright install chromium`), installed through the `amazon-orders[browser]` extra. It resolves Amazon's JavaScript sign-in challenge in a browser; when a challenge needs a person, `asgen.py` opens a visible browser window automatically.

# Installation

Installation requires Python 3.12 or newer (see [Requirements](#requirements)). Activate the virtual environment before running the tool.

## Windows

Recommended: use the install script (it creates `venv\` and checks the Python version).

```
powershell -ExecutionPolicy Bypass -File install.ps1
```

Or install manually:

```
py -m venv venv
venv\Scripts\activate
py -m pip install -r requirements.txt
python -m playwright install chromium
```

## Linux

Recommended: use the install script (it creates `venv/` and checks the Python version).

```
chmod +x install.sh
./install.sh
```

Or install manually:

```
python3 -m venv venv
source venv/bin/activate
python3 -m pip install -r requirements.txt
python -m playwright install chromium
```

Installing outside a virtual environment with `pip install --break-system-packages -r requirements.txt`
works on some distributions but is not recommended, because it can break the system Python.

# Standalone Executable (No Installation Required)

For easy distribution, you can build a standalone executable that includes all dependencies. Install the pinned build tools once inside the virtual environment:

```
python3 -m pip install -r requirements-build.txt
```

On Windows use `py -m pip install -r requirements-build.txt`. The build scripts check for PyInstaller and stop with an actionable error instead of changing the environment themselves.

## Windows

```
powershell -ExecutionPolicy Bypass -File build.ps1
```

## Linux

```
chmod +x build.sh
./build.sh
```

This creates `dist/asgen.exe` (Windows) or `dist/asgen` (Linux) - a single file that can be run without any Python installation or virtual environment. Both build scripts create `venv/` first if it is missing.

# Usage

```
usage: asgen.py [-h] [--verbose] [--amazon-username AMAZON_USERNAME]
                [--amazon-password AMAZON_PASSWORD]
                [--amazon-otp-secret-key SECRET] [--amazon-account NAME]
                [--config FILE] [--year YEAR] [--start-date YYYY-MM-DD]
                [--end-date YYYY-MM-DD] [--statement-text FILE]
                [--output-dir DIR] [--gnucash-book FILE]
                [--gnucash-account NAME] [--dry-run] [--csv]
                [filenames ...]

Amazon Statement Generator

positional arguments:
  filenames

options:
  -h, --help            show this help message and exit
  --verbose, -v
  --amazon-username, -u AMAZON_USERNAME
                        Amazon username (repeatable, or set AMAZON_USERNAME
                        env var; cannot be mixed with AMAZON_* credentials)
  --amazon-password, -p AMAZON_PASSWORD
                        Amazon password (repeatable, or set AMAZON_PASSWORD
                        env var; cannot be mixed with AMAZON_* credentials)
  --amazon-otp-secret-key SECRET
                        Amazon TOTP secret (repeatable, paired with usernames)
  --amazon-account NAME
                        Persisted Amazon session name (repeatable; required
                        when using multiple accounts)
  --config FILE         TOML file with [amazon.<name>] credentials and
                        [gnucash] settings (default:
                        ~/.config/asgen/config.toml; or set ASGEN_CONFIG)
  --year, -y YEAR       Year to fetch Amazon order history for (default:
                        derived from the statement dates)
  --start-date YYYY-MM-DD
                        First GnuCash post date to enrich in book-only mode
                        (default: 3 months before today)
  --end-date YYYY-MM-DD
                        Last GnuCash post date to enrich in book-only mode
                        (default: today)
  --statement-text FILE
                        Already-extracted statement text (repeatable); skips
                        pdftotext
  --output-dir DIR      Write generated CSV, error, and report files here
  --gnucash-book FILE   Update descriptions in this GnuCash SQLite book
                        (default: [gnucash].book)
  --gnucash-account NAME
                        GnuCash account to search (default: Prime Visa 9999,
                        or [gnucash].account)
  --dry-run             With --gnucash-book, report changes without writing
  --csv                 In GnuCash mode, also write legacy CSV output
```

Multiple statement PDFs and multiple Chase transaction CSVs are supported. Each statement PDF produces its own output CSV. The Amazon fetch window is derived from the statement's transaction dates: one month before the first transaction through the last transaction (charges trail shipments by a day or two). With no statement dates it defaults to the last three months. The `--year` flag overrides auto-detection and fetches a whole year.

When no orders report CSV is provided, pass Amazon credentials to fetch order history automatically:

```
python asgen.py --amazon-username user@email.com --amazon-password mypass statement.pdf chase.csv
```

Multiple statements and transaction files:

```
python asgen.py --amazon-username user@email.com --amazon-password mypass statement-jan.pdf statement-feb.pdf chase-jan.csv chase-feb.csv
```

Multiple Amazon accounts are supported by repeating the flags. Each username is paired with the corresponding password and account name; OTP secrets are optional but must stay aligned when supplied:

```
python asgen.py \
  --amazon-username user1@email.com --amazon-password pass1 \
  --amazon-account self \
  --amazon-username user2@email.com --amazon-password pass2 \
  --amazon-account spouse \
  --amazon-otp-secret-key totp1 --amazon-otp-secret-key totp2 \
  statement.pdf chase.csv
```

Use an empty string for an account without an OTP secret, or omit `--amazon-otp-secret-key` entirely when no account uses one.

Or use environment variables for a single account:

```
export AMAZON_USERNAME=user@email.com
export AMAZON_PASSWORD=mypass
export AMAZON_OTP_SECRET_KEY=your-totp-secret   # optional, for 2FA accounts
# export AMAZON_ACCOUNT=self                   # optional, defaults to "default"
python asgen.py statement.pdf chase.csv
```

On Windows, set the same variables with `set AMAZON_USERNAME=...` in Command Prompt
or `$env:AMAZON_USERNAME = "..."` in PowerShell.

For multiple accounts, use the suffixed variables. Account names are required:

```
export AMAZON_USERNAME_1=user1@email.com
export AMAZON_PASSWORD_1=pass1
export AMAZON_ACCOUNT_1=self
export AMAZON_USERNAME_2=user2@email.com
export AMAZON_PASSWORD_2=pass2
export AMAZON_ACCOUNT_2=spouse
export AMAZON_OTP_SECRET_KEY_2=totp2             # optional per account
python asgen.py statement.pdf chase.csv
```

Do not mix CLI credentials with `AMAZON_*` credential variables in one run. If any requested account fails to sign in or fetch, the run exits nonzero without writing output. Cookie-jar locations and first-time sign-in are covered in [Persistent Amazon sessions](#persistent-amazon-sessions).

## Configuration file

To avoid exporting credentials on every run, put accounts in a TOML file. The
default is `~/.config/asgen/config.toml` (`$XDG_CONFIG_HOME/asgen/config.toml`
when that is set; `%APPDATA%\asgen\config.toml` on Windows); override it with
`--config FILE` or `ASGEN_CONFIG`. The table name is the persisted Amazon account
name unless `account` says otherwise:

```toml
[amazon.lee]
username = "lee@example.com"
password = "secret"
# account = "lee"          # defaults to the table name
# otp_secret_key = "..."   # optional

[amazon.heather]
username = "heather@example.com"
password = "secret2"
otp_secret_key = "totp-secret"
```

The same file can hold GnuCash defaults, so `python asgen.py` with no arguments
runs book-only enrichment using the configured book and date range:

```toml
[gnucash]
book = "/path/to/book.gnucash"
account = "Prime Visa 9999"       # optional
start_date = "2026-09-01"         # optional, defaults to 3 months back
end_date = "2026-11-30"           # optional, defaults to today
output_dir = "/path/to/output"    # optional
```

CLI options override the `[gnucash]` values; unspecified options fall back to the
config. `book` and `output_dir` expand `~`. Relative paths resolve from the
current directory, so use absolute paths in a global config. The credentials are
still read from the config as described above. When `start_date` is missing, a
book-only run covers the three months before today.

The config file is read only when no CLI credentials and no `AMAZON_*`
credential variables are set. The three credential sources are never combined.

## Persistent Amazon sessions

`amazon-orders` keeps a cookie jar for each Amazon account, so most runs do not
require signing in again. The jars live under `~/.config/amazonorders/` on every
platform, which is `%USERPROFILE%\.config\amazonorders\` on Windows:

- Default account: `~/.config/amazonorders/cookies.json`
- Named account: `~/.config/amazonorders/accounts/<name>/cookies.json`

The install scripts install Playwright (through the `amazon-orders[browser]`
extra) and its Chromium binary. If you installed manually, fetch the browser
once:

```bash
python -m playwright install chromium
```

`asgen.py` registers the library's Playwright challenge handlers itself, so
Amazon's JavaScript sign-in challenge is resolved in a headless browser without
any `auth_forms_classes` configuration. If the challenge needs a person, or the
sign-in fails outright, an interactive run opens a visible browser window and
continues once you finish signing in there. If you already set
`auth_forms_classes` in `~/.config/amazonorders/config.yml`, that list is left
alone.

### Windows PowerShell

From the `amazon-statement-gen` repository directory:

```powershell
py -3 -m venv venv
.\venv\Scripts\Activate.ps1

python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m playwright install chromium
```

If PowerShell reports that script execution is disabled, allow activation for
the current PowerShell session only:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\venv\Scripts\Activate.ps1
```

This execution-policy change applies only to the current PowerShell process and
is discarded when that window is closed.

Sign each named Amazon account in once:

```powershell
amazon-orders --account lee --username lee@example.com login --browser
amazon-orders --account heather --username heather@example.com login --browser
```

Alternatively, invoke the executable directly without activating the virtual
environment:

```powershell
.\venv\Scripts\amazon-orders.exe --account lee --username lee@example.com login --browser
.\venv\Scripts\amazon-orders.exe --account heather --username heather@example.com login --browser
```

The browser window is the recommended sign-in method because Amazon's
JavaScript-based challenges cannot be completed by the legacy image-CAPTCHA
code.

Confirm that the saved session works:

```powershell
amazon-orders --account lee check-session --verify
amazon-orders --account heather check-session --verify
```

Or, without activating the virtual environment:

```powershell
.\venv\Scripts\amazon-orders.exe --account lee check-session --verify
.\venv\Scripts\amazon-orders.exe --account heather check-session --verify
```

### Windows Command Prompt

If using Command Prompt instead of PowerShell:

```bat
py -3 -m venv venv
venv\Scripts\activate.bat

python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m playwright install chromium

amazon-orders --account lee --username lee@example.com login --browser
amazon-orders --account lee check-session --verify
```

### Linux

From the repository directory:

```bash
python3 -m venv venv
source venv/bin/activate

python3 -m pip install --upgrade pip
python3 -m pip install -r requirements.txt
python -m playwright install chromium
```

Sign in and verify the saved session:

```bash
amazon-orders --account lee --username lee@example.com login --browser
amazon-orders --account heather --username heather@example.com login --browser

amazon-orders --account lee check-session --verify
amazon-orders --account heather check-session --verify
```

Sessions expire periodically. Amazon does not publish a fixed lifetime: a password
change, a sign-in elsewhere, an IP-address change, or a suspicious-login challenge
can invalidate the cookie jar at any time. Rerun `login --browser` when
`check-session --verify` fails. Until then, asgen retries a redirected request
once, and stops before writing any output if the retry also fails. Accounts with
an empty `password` in the config can only reuse an existing jar, so refresh the
browser session instead of expecting an automatic sign-in.

Use `--statement-text FILE` when you already have text extracted from a statement
(repeatable). It bypasses `pdftotext` and writes generated files next to that file,
using its basename, unless `--output-dir` is given. This is the input hook used by
the offline golden-file test.

# GnuCash description updates

Use `--gnucash-book FILE` to update the GnuCash `Description` field of existing
transactions. The default account is the placeholder `Prime Visa 9999`; replace
it with the account name from your book using `--gnucash-account NAME`. A name
that is not in the book fails with the closest matching account names, and `-v`
also logs every account name in the book. The book, account, output directory,
and date range can also come from the `[gnucash]` config table, so
`python asgen.py` runs with no arguments; see
[Configuration file](#configuration-file).

```bash
python asgen.py --gnucash-book /path/to/book.gnucash \
  --output-dir /path/to/output \
  statement.pdf chase.csv orders.csv
```

Close GnuCash before running this mode. The tool creates a timestamped backup,
stages the SQLite update in a temporary file, and copies the result back only
after a successful commit. It never modifies splits, amounts, dates, notes, or
transfer accounts.

Preview changes without writing:

```bash
python asgen.py --gnucash-book /path/to/book.gnucash --dry-run \
  --output-dir /path/to/output \
  statement.pdf chase.csv orders.csv
```

## Book-only mode

When the book already holds the charges, a statement and Chase CSV are optional.
Pass a start date (and optionally an end date, which defaults to today), or set
`book` in the `[gnucash]` config table and run `python asgen.py` with no
arguments. Without a start date, only the three months before today are
considered. If neither a statement nor a GnuCash book is supplied, asgen exits
with an error before contacting Amazon:

```bash
python asgen.py --gnucash-book /path/to/book.gnucash \
  --start-date 2026-09-01 --end-date 2026-11-30 --dry-run \
  --output-dir /path/to/output
```

The tool reads Amazon-pattern transactions in that account and date range that
do not already contain an order ID, fetches Amazon transaction history for the
window (one month before the start through the end date), matches each charge to
its Amazon transaction, and fetches only the distinct matched orders. A charge
usually posts a day or two after Amazon completes it, so matching tolerates a
`±2` day offset. Multiple shipments of one order appear as separate Amazon
transactions with the same order number, and each charge receives the same
order-level description.

Nothing is guessed. A charge with no Amazon transaction, or with several
transactions that resolve to different orders, is listed in the report and left
unchanged. Already-enriched rows and rows outside the date range are never
considered. Payments and refunds (positive splits in a card register) are not
charges and are skipped, since they carry no Amazon order. `--start-date`
defaults to three calendar months before today (short months are clamped to
their last day), so pass it or set `[gnucash].start_date` to widen or shift the
window.

Run with `-v` to log every unenriched charge and the card suffix taken from the
account name, and with `-vv` to also log every fetched Amazon transaction with
its date, amount, payment method, and order number, plus why each was skipped
(refund, missing order number, missing/different card suffix, no date or amount
match). When a charge is ambiguous, the report and log list every Amazon
transaction that shares its date and amount, so the two rows can be compared
directly.

Each statement produces `<basename>-gnucash-description-updates.txt` in the output
directory; book-only mode writes `<book-basename>-gnucash-description-updates.txt`
beside the book (or in `--output-dir`). The report lists updates, unchanged
transactions, and unmatched rows. Already-enriched descriptions (those containing
an order ID) are never overwritten, even if a different order source now yields
different text; they appear as conflicts in the report. Pass `--csv` in
statement-based GnuCash mode if you also want the legacy CSV output. Without
`--gnucash-book`, the legacy CSV output remains the default.

# Verification

```bash
python tests/run_golden.py
```

The harness first checks the `pdftotext` fallback, Amazon credential parsing
(including the TOML config), `[gnucash]` config defaults and no-argument startup,
fetch-window selection, session reuse, authentication retry, and failure handling
with fake sessions. It then copies synthetic fixtures
to a scratch directory, runs the CLI with `--statement-text`, diffs the generated
CSV against `tests/expected/`, and runs GnuCash mode against a synthetic SQLite
book. It verifies that descriptions are updated, splits are untouched, a second
run is a no-op, and an order ID breaks a post-date/amount tie. The book-only check
matches fake Amazon transactions to unenriched charges, covers multi-shipment and
ambiguous rows, confirms dry runs do not write, and applies the default
three-month start date when `--start-date` is omitted. It needs no network, no
Amazon credentials, and no real statement data. When `venv/` exists the harness re-executes under its interpreter so the
installed dependencies are available.

# Reference/Links

- [`pdftotext` manual](https://www.xpdfreader.com/pdftotext-man.html)
- [GnuCash](https://www.gnucash.org/)
- [`amazon-orders`](https://github.com/alexdlaird/amazon-orders)
