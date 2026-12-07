# amazon-statement-gen

This tool takes a Prime Visa statement PDF, finds Amazon order IDs with `pdftotext`, enriches them with Amazon order data, and either writes a GnuCash-importable CSV or updates the `Description` field of transactions already imported into a GnuCash SQLite book. In book-only mode it can skip the statement and recover order IDs from Amazon transaction history for a date range.

GnuCash mode does not create transactions, change amounts, or touch splits/transfers. It only rewrites `transactions.description` for matching existing transactions.

Amazon retired Order History Tool in March 2023, Now use Amazon Order History Reporter Chrome plugin
https://chrome.google.com/webstore/detail/amazon-order-history-repo/mgkilgclilajckgnedgjgnfdokkgnibi

developed here https://github.com/philipmulcahy/azad

When an orders report CSV is not available, the tool can fetch order history directly from Amazon using the [amazon-orders](https://github.com/alexdlaird/amazon-orders) library.

# Requirements

- Python 3.12 or newer
- `pdftotext` from [Xpdf](https://www.xpdfreader.com/download.html) or Poppler on `PATH` (`sudo apt install poppler-utils` on Debian/Ubuntu; Poppler 26+ is supported through the `-layout` fallback). Only statement/PDF mode needs it; book-only mode does not.
- Optional: the `amazon-orders[browser]` extra (Playwright) for the interactive `login --browser` sign-in.

# Installation

Windows (recommended - use installation script):
```
powershell -ExecutionPolicy Bypass -File install.ps1
```
Or manual installation:
```
py -m venv venv
venv\Scripts\activate
py -m pip install -r requirements.txt
```
Or install directly (Windows doesn't restrict system-wide installs):
```
py -m pip install -r requirements.txt
```
Linux (recommended - use installation script):
```
chmod +x install.sh
./install.sh
```
Or manual installation:
```
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```
Or install system-wide with `--break-system-packages` (not recommended):
```
pip install --break-system-packages -r requirements.txt
```

# Standalone Executable (No Installation Required)

For easy distribution, you can build a standalone executable that includes all dependencies:

Windows:
```
powershell -ExecutionPolicy Bypass -File build.ps1
```

Linux:
```
chmod +x build.sh
./build.sh
```

This creates `dist/asgen.exe` (Windows) or `dist/asgen` (Linux) - a single file (~20MB) that can be run without any Python installation or virtual environment.

# usage 
```
usage: asgen.py [-h] [--verbose] [--amazon-username AMAZON_USERNAME]
                [--amazon-password AMAZON_PASSWORD]
                [--amazon-otp-secret-key SECRET] [--amazon-account NAME]
                [--config FILE] [--year YEAR]
                [--start-date YYYY-MM-DD] [--end-date YYYY-MM-DD]
                [--statement-text FILE] [--output-dir DIR]
                [--gnucash-book FILE] [--gnucash-account NAME]
                [--dry-run] [--csv] [filenames ...]

Amazon Statement Generator

positional arguments:
  filenames

options:
  -h, --help            show this help message and exit
  --verbose, -v
  --amazon-username, -u AMAZON_USERNAME
                        Amazon username (repeatable, or set AMAZON_USERNAME env var; cannot be mixed with AMAZON_* credentials)
  --amazon-password, -p AMAZON_PASSWORD
                        Amazon password (repeatable, or set AMAZON_PASSWORD env var; cannot be mixed with AMAZON_* credentials)
  --amazon-otp-secret-key SECRET
                        Amazon TOTP secret (repeatable, paired with usernames)
  --amazon-account NAME
                        Persisted Amazon session name (repeatable; required when using multiple accounts)
  --config FILE         TOML file with [amazon.<name>] credentials (default: ~/.config/asgen/config.toml; or set ASGEN_CONFIG)
  --year, -y YEAR       Year to fetch Amazon order history for (default: derived from the statement dates)
  --start-date YYYY-MM-DD
                        First GnuCash post date to enrich in book-only mode (required without a statement)
  --end-date YYYY-MM-DD
                        Last GnuCash post date to enrich in book-only mode (default: today)
  --statement-text FILE
                        Already-extracted statement text (repeatable); skips pdftotext
  --output-dir DIR      Write generated CSV, error, and report files here
  --gnucash-book FILE   Update descriptions in this GnuCash SQLite book
  --gnucash-account NAME
                        GnuCash account to search (default: Prime Visa 9999)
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

Do not mix CLI credentials with `AMAZON_*` credential variables in one run. Persisted sessions live under `~/.config/amazonorders/`: `cookies.json` for the default account and `accounts/<name>/cookies.json` for named accounts. If any requested account fails to sign in or fetch, the run exits nonzero without writing output.

To avoid exporting credentials on every run, put accounts in a TOML file. The
default is `~/.config/asgen/config.toml` (`%APPDATA%\asgen\config.toml` on
Windows); override it with `--config FILE` or `ASGEN_CONFIG`. The table name is
the persisted Amazon account name unless `account` says otherwise:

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

CLI flags and `AMAZON_*` variables still take precedence over the config file; the
config is read only when neither is present.

## Persistent Amazon sessions

`amazon-orders` keeps a cookie jar per account, so most runs do not need to sign
in again:

- default account: `~/.config/amazonorders/cookies.json`
- named account: `~/.config/amazonorders/accounts/<name>/cookies.json`

Sign each named account in once, after installing the browser extra:

```bash
python3 -m pip install "amazon-orders[browser]"   # inside venv/
venv/bin/amazon-orders --account lee --username lee@example.com login --browser
venv/bin/amazon-orders --account heather --username heather@example.com login --browser
```

The browser window is the recommended path because Amazon's JavaScript challenge
cannot be solved by the legacy image-captcha code. Then confirm that the saved
session still works:

```bash
venv/bin/amazon-orders --account lee check-session --verify
```

Sessions do expire. There is no fixed lifetime: Amazon can invalidate the cookie
jar at any time, and it usually happens sooner after a password change, a new
sign-in elsewhere, or a suspicious-IP challenge. `check-session --verify` is the
quick test. When a session expires, rerun the `login --browser` command above;
until then, asgen will retry a redirected request once and, if the retry also
fails, stop before writing any output. Accounts with an empty `password` in the
config can only use an existing jar, so refresh the browser session rather than
expecting an automatic sign-in.

Use `--statement-text FILE` when you already have text extracted from a statement
(repeatable). It bypasses `pdftotext` and writes generated files next to that file,
using its basename, unless `--output-dir` is given. This is the input hook used by
the offline golden-file test.

# GnuCash description updates

Use `--gnucash-book FILE` to update the GnuCash `Description` field of existing
transactions. The default account is `Prime Visa 9999`; override it with
`--gnucash-account NAME`.

```bash
python3 asgen.py --gnucash-book /path/to/book.gnucash \
  --output-dir /path/to/output \
  statement.pdf chase.csv orders.csv
```

Close GnuCash before running this mode. The tool creates a timestamped backup,
stages the SQLite update in a temporary file, and copies the result back only
after a successful commit. It never modifies splits, amounts, dates, notes, or
transfer accounts.

Preview changes without writing:

```bash
python3 asgen.py --gnucash-book /path/to/book.gnucash --dry-run \
  --output-dir /path/to/output \
  statement.pdf chase.csv orders.csv
```

## Book-only mode

When the book already holds the charges, a statement and Chase CSV are optional.
Pass a start date (and optionally an end date, which defaults to today):

```bash
python3 asgen.py --gnucash-book /path/to/book.gnucash \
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
considered. `--start-date` is required in this mode; the command exits with an
error instead of inferring a range.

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
python3 tests/run_golden.py
```

The harness first checks the `pdftotext` fallback, Amazon credential parsing
(including the TOML config), fetch-window selection, session reuse, authentication
retry, and failure handling with fake sessions. It then copies synthetic fixtures
to a scratch directory, runs the CLI with `--statement-text`, diffs the generated
CSV against `tests/expected/`, and runs GnuCash mode against a synthetic SQLite
book. It verifies that descriptions are updated, splits are untouched, a second
run is a no-op, and an order ID breaks a post-date/amount tie. The book-only check
matches fake Amazon transactions to unenriched charges, covers multi-shipment and
ambiguous rows, confirms dry runs do not write, and rejects a missing
`--start-date`. It needs no network, no Amazon credentials, and no real statement
data. When `venv/` exists the harness re-executes under its interpreter so the
installed dependencies are available.

# Reference/Links
- https://www.xpdfreader.com/pdftotext-man.html
- https://www.gnucash.org/
- https://github.com/alexdlaird/amazon-orders
