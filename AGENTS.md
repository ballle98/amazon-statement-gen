# AGENTS.md

## What this is

`asgen.py` is the CLI entrypoint; `parse.py` handles input detection and statement parsing, `match.py` looks up Chase transactions and matches book charges to Amazon transactions, `emit.py` builds rows/descriptions and writes CSV/error files, and `gnucash.py` updates descriptions on existing GnuCash transactions. Amazon fetching stays in the CLI. The default output is still a GnuCash-importable CSV; `--gnucash-book` switches to direct SQLite description updates. With `--gnucash-book` and no statement, `--start-date`/`--end-date` enable a book-only mode that recovers order numbers from Amazon transaction history. There is no package layout, CI, linter, or formatter config, and the golden harness is the only test.

## Run and verify

```bash
python3 asgen.py --help
python3 asgen.py -vv statement.pdf [orders.csv] [items.csv] [transactions.csv]
python3 asgen.py --gnucash-book book.gnucash --dry-run --output-dir out/ statement.pdf chase.csv orders.csv
python3 asgen.py --gnucash-book book.gnucash --start-date 2026-09-01 --end-date 2026-11-30 --dry-run
```

- **Python 3.12+ is required** — the CLI and `emit.py` use PEP 701 nested same-quote f-strings, and `main()` exits on older versions. The install scripts check this up front.
- `pdftotext` (Xpdf or Poppler) must be on `PATH`. Poppler 26 removed `-table`; `parse._extract_pdf_text` falls back to `-layout`, whose output parses identically.
- The only test is `python3 tests/run_golden.py`: offline `pdftotext` fallback checks, Amazon credential/config/window/fetch checks with fake sessions, synthetic fixtures in `tests/fixtures/`, checked-in expected CSV in `tests/expected/`, plus a synthetic GnuCash SQLite book, an order-ID tie-break check, and a book-only check with fake Amazon transactions (multi-shipment, ambiguity, dry run, rerun, default start date). It runs fully offline (no Amazon calls, no `pdftotext`) and re-executes under `venv/bin/python3` when `venv/` exists. Also run `python3 -m py_compile asgen.py parse.py match.py emit.py gnucash.py tests/run_golden.py`, `--help`, and a real statement or book-only run when changing matching or GnuCash matching. Do not claim tests pass without running them.
- `-v` enables INFO, `-vv` enables DEBUG logging.

## Install and build traps

- `install.sh` / `install.ps1` both install from `requirements.txt`. A new dependency must be added to `requirements.txt` and the README.
- `requirements.txt` pins `amazon-orders[browser]>=6.0,<7`. `asgen.py` uses `get_orders()`; `get_order_history()` was removed in 5.0 and must not be reintroduced. The install scripts also run `playwright install chromium`, because the extra installs the Playwright package but not a browser binary.
- `amazoncaptcha` is obsolete (amazon-orders 6 / amazon-auth 1.1 removed legacy image-captcha auto-solve) and has been removed from the scripts. Do not add it back as an auth fix.
- `build.sh` / `build.ps1` run `install` if `venv/` is missing, then `pyinstaller --onefile --name asgen asgen.py` (Windows: `py -m PyInstaller`) and write `dist/asgen[.exe]`. They do not pass `asgen.spec`; PyInstaller regenerates it.

## Data flow

1. `parse.collect_statement_files` globs `filenames`; `.pdf` inputs run `pdftotext -table -enc UTF-8 <file>` (falling back to `-layout` when `-table` fails), which writes `<file>.txt` beside the PDF. `--statement-text FILE` (repeatable) reads already-extracted text instead, so the golden test needs no PDF or `pdftotext`. `parse.load_csvs` classifies other files by header: `payments` = History Reporter orders, `item url` = History Reporter items, `Post Date` = Chase transactions.
2. Amazon fetching runs only when no History Reporter CSV was seen. In statement mode the fetch window is derived from the statement transaction dates (`first - 30 days` through `last`), falling back to the last three months; `asgen.order_window`/`fetch_specs` map that to Amazon's `last30`, `months-3`, or `year-YYYY` filter and `_order_in_window` trims the result. `--year` overrides and fetches a whole year. In book-only mode (`--gnucash-book` with no statement) `--start-date` defaults to three calendar months before today and `--end-date` defaults to today, so the window is `start - 30 days` through `end`; `fetch_book_matches` calls `AmazonTransactions.get_transactions(days=...)` and trims locally by `completed_date`. Credentials come from repeated CLI flags, `AMAZON_*` environment variables, or `[amazon.<name>]` tables in `~/.config/asgen/config.toml` (`--config`/`ASGEN_CONFIG`), never mixed. The optional `[gnucash]` table in the same file supplies `book`, `account`, `start_date`, `end_date`, and `output_dir` defaults; CLI flags win, and with `book` set a no-argument run enters book-only mode over the default three-month window. Multiple CLI accounts require aligned `--amazon-account` names; multiple environment accounts require `AMAZON_ACCOUNT_N` and use `AMAZON_*_N` suffixes. One persisted `AmazonSession` is created per account and reused across filters. Any requested account's auth/fetch failure aborts before output.
3. `parse.parse_statement` filters statement text by regex; `match.find_transaction` matches each `Order Number` row to a Chase transaction by Amazon locator (`AMZN*XXXX`) first, then by transaction date + amount. `match.build_indexes` owns the Chase lookup tables and negates `Amount` on read.
4. Default mode calls `emit.write_statements`, writing beside each statement (PDF or `--statement-text` file) as `<basename>-Prime Visa-out.csv`; unmatched items go to `<basename>-Prime Visa-error.txt`. The `Account` value is hardcoded to `Prime Visa`. `--output-dir` redirects generated files.
5. With `--gnucash-book` and a statement, `gnucash.enrich_statements` builds order-ID, locator, and post-date+amount indexes from the `Prime Visa 9999` account, then updates only `transactions.description` for matched rows. It creates a timestamped backup, stages SQLite writes in a local temp file, and copies the staged book back only after a successful commit. Unmatched/ambiguous/conflict rows go to `<basename>-gnucash-description-updates.txt`. Without a statement, `gnucash.find_book_targets` selects Amazon-pattern charges (negative splits) in `[start, end]` with no order ID, skipping payments and refunds, `match.match_book_targets` maps each to an Amazon transaction by `(completed_date, amount)` with a `±2` day tolerance and card-last-4 filter, `asgen.fetch_book_matches` fetches only the distinct matched orders, and `gnucash.enrich_book` applies the same write rules. Ambiguous rows are reported with every candidate and never guessed; the report is `<book-basename>-gnucash-description-updates.txt`.

## Editing gotchas

- Chase CSV `Amount` is negated on read to match the positive PDF `Withdrawal`. Keep the two signs consistent when touching matching.
- `AmazonSession` gives `AMAZON_USERNAME`/`AMAZON_PASSWORD` environment values precedence over constructor arguments. Keep CLI, environment, and TOML config credentials mutually exclusive instead of relying on argument precedence; the config file is read only when neither of the other two is present.
- Bind an account's persisted cookie jar by constructing the session with `AmazonSession.CONFIG_CLASS(data={'account': name})`; calling `config.set_account()` after construction is too late because the cookie jar has already been loaded.
- Keep the one-time `AmazonOrdersAuthRedirectError` re-login-and-retry path, but still fail the run if the retry fails. Do not write CSV or GnuCash output after any requested Amazon account fails.
- `parse._extract_pdf_text` tries `pdftotext -table` then `-layout`; a missing binary or failed conversion raises `PdfExtractionError`, which `main()` reports as `Error - ...` instead of a traceback. Do not go back to a bare `subprocess.run(..., check=False)`; a silent failure yields no years and no output.
- Parsing assumes the Chase Prime Visa layout: `MM/DD` dates, 2-digit years interpreted as 20xx, and a literal `Order Number`. Re-run against a real statement after regex edits.
- Preserve the stderr messages and `*-error.txt` reporting for unmatched orders/transactions when refactoring.
- GnuCash mode must never create transactions or modify splits, amounts, dates, notes, or transfer accounts. The only write is `transactions.description`.
- SQLite commits on Windows-mounted paths such as `/mnt/o` can fail with `database is locked`; `gnucash.py` stages writes in a local temp file and copies back after commit. Keep that behavior.
- An already-enriched GnuCash description is a conflict, not an overwrite target; generic imported Amazon descriptions are safe to replace. Enriched descriptions still start with `Amazon` but lose the locator, so `gnucash.build_index` indexes their order ID (`[A-Z0-9]{3}-\d{7}-\d{7}`, including `D01-...` Whole Foods IDs) to keep reruns idempotent when two charges share a post date and amount. Try the order-ID index before locator and date+amount.
- Book-only matching uses Amazon transaction history, not order totals: one Amazon `Transaction` per shipment has its own `order_number`, `completed_date`, and negative `grand_total`. Match on `(completed_date, abs(cents))` within `±2` days and filter by `payment_method_last_4` derived from the GnuCash account name. Accept multiple candidates only when they share one order number; otherwise report ambiguity with every candidate. Do not split an order total across shipments. GnuCash charges are negative splits; keep skipping positive splits because payments and refunds carry no order.
- `ACCOUNT_NAME` is a placeholder, so a real book usually needs `--gnucash-account` or `[gnucash].account`. `gnucash.account_guid` raises `GnuCashError` with the closest account names, logs every account name at INFO, and `main()` reports it as `Error - ...` instead of a traceback; keep both modes caught when adding book call sites.
- `amazon-orders` browser sign-in uses Playwright from the `[browser]` extra, which `requirements.txt` now installs. Persisted sessions are cookie jars under `~/.config/amazonorders/` and can expire at any time; refresh with `amazon-orders --account <name> --username <email> login --browser`. `asgen.browser_auth_forms` registers `PlaywrightAcicForm`, `PlaywrightJSAuthForm`, and the visible-window `PlaywrightManualWafForm` on the session config unless the user configured `auth_forms_classes`. When the initial sign-in still fails and stdin/stdout are a TTY, `_amazon_clients` runs `PlaywrightBrowserLogin` to open a visible browser window and retries with the persisted cookies; keep the non-interactive path failing so cron runs do not hang.
- With no statement files and no `--gnucash-book`/`[gnucash].book`, `main()` errors before `fetch_orders`; keep that check ahead of any Amazon fetch so a no-input run does not download order history.
- Statement `Order Number` lines may have no leading whitespace in real `pdftotext` output; keep `ORDER_PATTERN` tolerant of both.
- Relative paths resolve against the current directory. Without `--output-dir`, output lands next to the input PDF, not necessarily in the CWD.

## Commits

- Commit directly to `master`; do not open pull requests unless explicitly asked.
- Lowercase imperative subject; body explains behavior or environment assumptions.
- Required trailers:
  `Assisted-by: <Tool>:<Model>` and `Signed-off-by: <Name> <email>`

## OpenCode

- `.opencode/opencode.json` enables the `opencode-planner` plugin. Plan files are per-session scratch in `.opencode/plans/*.md`, which is gitignored; they describe proposed work (GnuCash/`piecash`, Cloudflare app), not implemented behavior.
- `docs/roadmap.md` is the durable scope. The GitHub Phase 1 epic and its linked issues are the canonical task list; keep both in sync.
