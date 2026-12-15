#!/usr/bin/env python3
"""Offline golden checks for statement parsing, matching, and GnuCash updates.

Runs asgen.py against synthetic fixtures in a scratch directory, diffs the
generated CSV with the checked-in expected CSV, then verifies that GnuCash
mode updates only transaction descriptions. No pdftotext or Amazon calls.
"""

import contextlib
import csv
import datetime
import difflib
import io
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
TESTS = Path(__file__).resolve().parent
FIXTURES = TESTS / "fixtures"
EXPECTED = TESTS / "expected"
STATEMENT = "statement-2026-01.txt"
OUTPUT = "statement-2026-01-Prime Visa-out.csv"
ERROR = "statement-2026-01-Prime Visa-error.txt"
REPORT = "statement-2026-01-gnucash-description-updates.txt"
INPUTS = (STATEMENT, "chase-transactions.csv", "orders.csv", "items.csv")
BOOK = "test-book.gnucash"
ACCOUNT_GUID = "a" * 32
TRANSACTIONS = (
    ("11111111111111111111111111111111", "2025-12-30 10:59:00",
     "AMZN*AB12CD3", 1499),
    ("22222222222222222222222222222222", "2026-01-05 10:59:00",
     "Amazon Prime Video", 1649),
    ("33333333333333333333333333333333", "2026-01-16 10:59:00",
     "AMZN*XY98ZW7", 751),
)


class FakeAmazonConfig:
    def __init__(self, data=None):
        self.data = dict(data or {})
        self.account = self.data.get("account", "default")

    def update_config(self, key, value, save=False):
        self.data[key] = value
        setattr(self, key, value)


class FakeAmazonSession:
    CONFIG_CLASS = FakeAmazonConfig
    instances = []
    login_error = None

    def __init__(self, username=None, password=None, otp_secret_key=None,
                 config=None):
        self.username = username
        self.password = password
        self.otp_secret_key = otp_secret_key
        self.config = config or FakeAmazonConfig()
        self.login_count = 0
        FakeAmazonSession.instances.append(self)

    def login(self):
        self.login_count += 1
        if FakeAmazonSession.login_error:
            raise FakeAmazonSession.login_error


class FakeAmazonItem:
    def __init__(self, title, quantity, price):
        self.title = title
        self.quantity = quantity
        self.price = price


class FakeAmazonOrder:
    def __init__(self, order_number, items, order_placed_date=None):
        self.order_number = order_number
        self.items = items
        self.order_placed_date = order_placed_date


class FakeAmazonOrders:
    instances = []
    responses = {}
    errors = {}
    order_responses = {}

    def __init__(self, amazon_session):
        self.amazon_session = amazon_session
        self.calls = []
        self.order_calls = []
        FakeAmazonOrders.instances.append(self)

    def get_orders(self, year=None, full_details=False, time_filter=None):
        key = year if year is not None else time_filter
        self.calls.append((key, full_details))
        errors = FakeAmazonOrders.errors.get(key, [])
        if errors:
            raise errors.pop(0)
        return FakeAmazonOrders.responses.get(key, [])

    def get_order(self, order_id):
        self.order_calls.append(order_id)
        return FakeAmazonOrders.order_responses[order_id]


class FakeAmazonTransaction:
    def __init__(self, completed_date, grand_total, order_number,
                 payment_method_last_4="9999", is_refund=None):
        self.completed_date = completed_date
        self.grand_total = grand_total
        self.order_number = order_number
        self.payment_method_last_4 = payment_method_last_4
        self.is_refund = (grand_total > 0) if is_refund is None else is_refund


class FakeAmazonTransactions:
    instances = []

    def __init__(self, amazon_session, transactions=None):
        self.amazon_session = amazon_session
        self.transactions = transactions or []
        self.calls = []
        FakeAmazonTransactions.instances.append(self)

    def get_transactions(self, days=365, order_id=None):
        self.calls.append((days, order_id))
        return list(self.transactions)


def reset_amazon_fakes():
    FakeAmazonSession.instances.clear()
    FakeAmazonSession.login_error = None
    FakeAmazonOrders.instances.clear()
    FakeAmazonOrders.responses = {}
    FakeAmazonOrders.errors = {}
    FakeAmazonOrders.order_responses = {}
    FakeAmazonTransactions.instances.clear()


def ensure_venv():
    """Re-exec under venv when available so in-process imports see dependencies."""
    if os.environ.get("ASGEN_GOLDEN_VENV") == "1":
        return
    venv_python = (ROOT / "venv/Scripts/python.exe" if os.name == "nt"
                   else ROOT / "venv/bin/python3")
    if not venv_python.is_file():
        return
    if Path(sys.prefix).resolve() == (ROOT / "venv").resolve():
        return

    env = os.environ.copy()
    env["ASGEN_GOLDEN_VENV"] = "1"
    os.execve(str(venv_python),
              [str(venv_python), str(Path(__file__).resolve()), *sys.argv[1:]],
              env)


def test_env(workdir):
    """Return an environment that ignores any real asgen config file."""
    env = os.environ.copy()
    env.pop("ASGEN_CONFIG", None)
    config_home = Path(workdir) / "config-home"
    config_home.mkdir(exist_ok=True)
    env["XDG_CONFIG_HOME"] = str(config_home)
    env["APPDATA"] = str(config_home)
    return env


def run(command, workdir, env=None):
    result = subprocess.run(command, cwd=workdir, capture_output=True,
                            text=True, env=env)
    if result.returncode != 0:
        sys.stderr.write(f"command failed: {' '.join(command)}\n")
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        return None
    return result


def create_gnucash_book(path, transactions=None):
    transactions = TRANSACTIONS if transactions is None else transactions
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE accounts (
            guid TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            account_type TEXT NOT NULL,
            commodity_guid TEXT,
            commodity_scu INTEGER NOT NULL,
            non_std_scu INTEGER NOT NULL,
            parent_guid TEXT,
            code TEXT,
            description TEXT,
            hidden INTEGER,
            placeholder INTEGER
        );
        CREATE TABLE transactions (
            guid TEXT PRIMARY KEY,
            currency_guid TEXT NOT NULL,
            num TEXT NOT NULL,
            post_date TEXT,
            enter_date TEXT,
            description TEXT
        );
        CREATE TABLE splits (
            guid TEXT PRIMARY KEY,
            tx_guid TEXT NOT NULL,
            account_guid TEXT NOT NULL,
            memo TEXT NOT NULL,
            action TEXT NOT NULL,
            reconcile_state TEXT NOT NULL,
            reconcile_date TEXT,
            value_num BIGINT NOT NULL,
            value_denom BIGINT NOT NULL,
            quantity_num BIGINT NOT NULL,
            quantity_denom BIGINT NOT NULL,
            lot_guid TEXT
        );
        """
    )
    conn.execute(
        """INSERT INTO accounts VALUES (
            ?, ?, ?, NULL, 100, 0, NULL, '', '', 0, 0)""",
        (ACCOUNT_GUID, "Prime Visa 9999", "CREDIT"))
    for index, (guid, post_date, description, cents) in enumerate(transactions):
        conn.execute(
            "INSERT INTO transactions VALUES (?, ?, '', ?, ?, ?)",
            (guid, "currency", post_date, post_date, description))
        conn.execute(
            """INSERT INTO splits VALUES (
                ?, ?, ?, '', '', 'n', NULL, ?, 100, ?, 100, NULL)""",
            (f"split-{index}-cc", guid, ACCOUNT_GUID, -cents, -cents))
        conn.execute(
            """INSERT INTO splits VALUES (
                ?, ?, ?, '', '', 'n', NULL, ?, 100, ?, 100, NULL)""",
            (f"split-{index}-expense", guid, "expense", cents, cents))
    conn.commit()
    conn.close()


def gnucash_state(path):
    conn = sqlite3.connect(path)
    transactions = conn.execute(
        "SELECT guid, currency_guid, num, post_date, enter_date, description "
        "FROM transactions ORDER BY guid").fetchall()
    splits = conn.execute(
        "SELECT guid, tx_guid, account_guid, memo, action, reconcile_state, "
        "reconcile_date, value_num, value_denom, quantity_num, quantity_denom, "
        "lot_guid FROM splits ORDER BY guid").fetchall()
    conn.close()
    return transactions, splits


def expected_descriptions():
    with open(EXPECTED / OUTPUT, encoding="utf-8", newline="") as f:
        return [row["Description"] for row in csv.DictReader(f)]


def check_gnucash(interpreter, workdir):
    book = workdir / BOOK
    create_gnucash_book(book)
    before_transactions, before_splits = gnucash_state(book)
    base = [interpreter, str(ROOT / "asgen.py"),
            "--statement-text", str(workdir / STATEMENT),
            "--gnucash-book", str(book)]
    inputs = [str(workdir / name) for name in INPUTS[1:]]
    report = workdir / REPORT
    env = test_env(workdir)

    if run(base + ["--dry-run"] + inputs, workdir, env=env) is None:
        return 1
    if not report.is_file():
        sys.stderr.write(f"missing report: {REPORT}\n")
        return 1
    first_line = report.read_text(encoding="utf-8").splitlines()[0]
    if first_line != "Dry run 3 GnuCash transaction description(s)":
        sys.stderr.write(f"unexpected dry-run report: {first_line}\n")
        return 1
    if gnucash_state(book) != (before_transactions, before_splits):
        sys.stderr.write("dry run changed the GnuCash book\n")
        return 1

    if run(base + inputs, workdir, env=env) is None:
        return 1
    first_line = report.read_text(encoding="utf-8").splitlines()[0]
    if first_line != "Updated 3 GnuCash transaction description(s)":
        sys.stderr.write(f"unexpected update report: {first_line}\n")
        return 1

    after_transactions, after_splits = gnucash_state(book)
    if after_splits != before_splits:
        sys.stderr.write("GnuCash splits changed\n")
        return 1
    actual_descriptions = [row[5] for row in after_transactions]
    if actual_descriptions != expected_descriptions():
        sys.stderr.write("GnuCash descriptions do not match expected CSV\n")
        return 1
    for before, after in zip(before_transactions, after_transactions):
        if before[:5] != after[:5]:
            sys.stderr.write("non-description transaction fields changed\n")
            return 1

    if run(base + inputs, workdir, env=env) is None:
        return 1
    first_line = report.read_text(encoding="utf-8").splitlines()[0]
    if first_line != "Updated 0 GnuCash transaction description(s)":
        sys.stderr.write(f"second run was not a no-op: {first_line}\n")
        return 1

    print("gnucash OK: descriptions updated, splits untouched, rerun is a no-op")
    return 0


def check_gnucash_order_index():
    """An enriched row is found by its order ID, even when date+amount ties."""
    sys.path.insert(0, str(ROOT))
    try:
        import gnucash
    except ImportError as exc:
        sys.stderr.write(f"gnucash order index checks skipped: {exc}\n")
        return 0

    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE accounts (guid TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE transactions (
            guid TEXT PRIMARY KEY,
            description TEXT,
            post_date TEXT
        );
        CREATE TABLE splits (
            tx_guid TEXT,
            account_guid TEXT,
            value_num BIGINT,
            value_denom BIGINT
        );
        """
    )
    conn.execute("INSERT INTO accounts VALUES ('acct', 'Prime Visa 9999')")
    rows = (
        ("a", "Amazon Garden of Life order 111-1111111-1111111"),
        ("b", "Amazon Garden of Life order 222-2222222-2222222"),
    )
    for guid, description in rows:
        conn.execute(
            "INSERT INTO transactions VALUES (?, ?, '2026-10-30')",
            (guid, description))
        conn.execute(
            "INSERT INTO splits VALUES (?, 'acct', -2269, 100)", (guid,))

    try:
        index = gnucash.build_index(conn, "acct")
        candidate, detail = gnucash._candidate_rows(
            index,
            {"withdrawal": "22.69", "locator": None,
             "order_number": "222-2222222-2222222"},
            None)
        if candidate is None or candidate["guid"] != "b":
            raise AssertionError(f"order ID did not resolve the tie: {detail}")

        candidate, detail = gnucash._candidate_rows(
            index,
            {"withdrawal": "22.69", "locator": None, "order_number": None},
            {"Post Date": "10/30/2026"})
        if candidate is not None or "ambiguous" not in detail:
            raise AssertionError(
                f"tie without an order ID should be ambiguous: {detail}")
    except AssertionError as exc:
        sys.stderr.write(f"gnucash order index check failed: {exc}\n")
        return 1
    finally:
        conn.close()

    print("gnucash order index OK: order IDs break date+amount ties")
    return 0


def check_gnucash_book_only():
    """Book-only mode matches unenriched charges through Amazon transactions."""
    sys.path.insert(0, str(ROOT))
    try:
        import asgen
        import gnucash
        from amazonorders.exception import AmazonOrdersError
    except ImportError as exc:
        sys.stderr.write(f"gnucash book-only checks skipped: {exc}\n")
        return 0

    def check(condition, message):
        if not condition:
            raise AssertionError(message)

    reset_amazon_fakes()
    account = "Prime Visa 9999"
    start = datetime.date(2026, 10, 1)
    end = datetime.date(2026, 10, 31)
    today = datetime.date(2026, 11, 5)
    book_rows = (
        ("book-x", "2026-10-15 10:59:00", "AMZN*AB12CD3", 2269),
        ("book-b", "2026-10-16 10:59:00", "Amazon Prime Video", 1649),
        ("book-c1", "2026-10-20 10:59:00", "AMZN*SHIPY1", 500),
        ("book-c2", "2026-10-20 10:59:00", "AMZN*SHIPY2", 500),
        ("book-d", "2026-10-25 10:59:00", "AMZN*AMBX1", 999),
        ("book-e", "2026-10-26 10:59:00",
         "Amazon Already 111-1111111-1111111", 1234),
        ("book-f", "2026-08-01 10:59:00", "AMZN*OLDXX1", 777),
        ("book-g", "2026-10-27 10:59:00", "Grocery Store", 333),
        ("book-h", "2026-10-28 10:59:00", "Amazon.com", -81765),
    )

    def transactions():
        return [
            FakeAmazonTransaction(
                datetime.date(2026, 10, 15), -22.69, "111-0000001-0000001"),
            FakeAmazonTransaction(
                datetime.date(2026, 10, 20), -5.00, "111-0000002-0000002"),
            FakeAmazonTransaction(
                datetime.date(2026, 10, 20), -5.00, "111-0000002-0000002"),
            FakeAmazonTransaction(
                datetime.date(2026, 10, 25), -9.99, "111-0000003-0000003"),
            FakeAmazonTransaction(
                datetime.date(2026, 10, 25), -9.99, "111-0000004-0000004"),
            FakeAmazonTransaction(
                datetime.date(2026, 10, 18), -11.11, "111-0000005-0000005",
                payment_method_last_4="9999"),
        ]

    FakeAmazonOrders.order_responses = {
        "111-0000001-0000001": FakeAmazonOrder(
            "111-0000001-0000001", [FakeAmazonItem("Widget", 1, 20.00)]),
        "111-0000002-0000002": FakeAmazonOrder(
            "111-0000002-0000002", [FakeAmazonItem("Book", 1, 4.75)]),
    }
    credentials = [asgen.AmazonCredentials(
        username="user@example.com", password="secret",
        otp_secret_key=None, account="test")]

    def fake_clients(_credentials):
        session = FakeAmazonSession()
        return (session, FakeAmazonOrders(session),
                FakeAmazonTransactions(session, transactions()))

    try:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            book = workdir / BOOK
            out = workdir / "out"
            create_gnucash_book(book, book_rows)
            before_transactions, before_splits = gnucash_state(book)

            targets = gnucash.find_book_targets(book, account, start, end)
            check({target["guid"] for target in targets} ==
                  {"book-x", "book-b", "book-c1", "book-c2", "book-d"},
                  f"unexpected book targets: {targets}")

            with patch.object(asgen, "_amazon_clients", fake_clients):
                result = asgen.fetch_book_matches(
                    targets, credentials, start, end, account, today=today)
            check(result is not None, "book match fetch returned no result")
            matches, orders, order_items, errors = result
            check(len(matches) == 3, f"expected 3 matches, got {len(matches)}")
            check(len(errors) == 2, f"expected 2 problems, got {errors}")
            check(set(orders) == {"111-0000001-0000001",
                                  "111-0000002-0000002"},
                  f"unexpected fetched orders: {set(orders)}")
            ambiguous = [error for error in errors if "Ambiguous" in error]
            check(len(ambiguous) == 1 and "'AMZN*AMBX1'" in ambiguous[0] and
                  "111-0000003-0000003" in ambiguous[0] and
                  "111-0000004-0000004" in ambiguous[0],
                  f"ambiguous diagnostic lacks its candidates: {errors}")
            check(FakeAmazonTransactions.instances[0].calls == [(65, None)],
                  "transaction history day window")
            check(FakeAmazonOrders.instances[0].order_calls ==
                  ["111-0000001-0000001", "111-0000002-0000002"],
                  "orders are fetched once each")

            gnucash.enrich_book(
                book, matches, orders, order_items, account, dry_run=True,
                output_dir=str(out))
            report = out / f"{book.stem}-gnucash-description-updates.txt"
            first_line = report.read_text(encoding="utf-8").splitlines()[0]
            check(first_line == "Dry run 3 GnuCash transaction description(s)",
                  f"unexpected dry-run report: {first_line}")
            check(gnucash_state(book) == (before_transactions, before_splits),
                  "dry run changed the GnuCash book")

            gnucash.enrich_book(
                book, matches, orders, order_items, account,
                output_dir=str(out))
            first_line = report.read_text(encoding="utf-8").splitlines()[0]
            check(first_line == "Updated 3 GnuCash transaction description(s)",
                  f"unexpected update report: {first_line}")

            after_transactions, after_splits = gnucash_state(book)
            check(after_splits == before_splits, "GnuCash splits changed")
            descriptions = {row[0]: row[5] for row in after_transactions}
            check("111-0000001-0000001" in descriptions["book-x"],
                  "single-charge order was not described")
            check("111-0000002-0000002" in descriptions["book-c1"] and
                  "111-0000002-0000002" in descriptions["book-c2"],
                  "both shipments of one order were not described")
            check(descriptions["book-e"] ==
                  "Amazon Already 111-1111111-1111111",
                  "already-enriched description changed")
            check(descriptions["book-f"] == "AMZN*OLDXX1",
                  "out-of-range description changed")
            for before, after in zip(before_transactions, after_transactions):
                check(before[:5] == after[:5],
                      "non-description transaction fields changed")

            targets = gnucash.find_book_targets(book, account, start, end)
            check({target["guid"] for target in targets} ==
                  {"book-b", "book-d"},
                  f"rerun targets changed: {targets}")
            FakeAmazonOrders.instances.clear()
            with patch.object(asgen, "_amazon_clients", fake_clients):
                rerun = asgen.fetch_book_matches(
                    targets, credentials, start, end, account, today=today)
            check(rerun is not None, "rerun match fetch returned no result")
            rerun_matches, _, _, rerun_errors = rerun
            check(rerun_matches == [], "rerun matched an enriched row")
            check(len(rerun_errors) == 2, f"unexpected rerun problems: {rerun_errors}")
            gnucash.enrich_book(book, rerun_matches, {}, {}, account,
                                output_dir=str(out))
            first_line = report.read_text(encoding="utf-8").splitlines()[0]
            check(first_line == "Updated 0 GnuCash transaction description(s)",
                  f"rerun was not a no-op: {first_line}")
            check(gnucash_state(book) == (after_transactions, after_splits),
                  "rerun changed the GnuCash book")

            def failing_clients(_credentials):
                raise AmazonOrdersError("sign-in failed")

            with patch.object(asgen, "_amazon_clients", failing_clients):
                failed = asgen.fetch_book_matches(
                    targets, credentials, start, end, account, today=today)
            check(failed is None, "account failure did not abort enrichment")

            interpreter = sys.executable
            env = test_env(workdir)
            recent_book = workdir / "recent-book.gnucash"
            recent_day = datetime.date.today() - datetime.timedelta(days=5)
            create_gnucash_book(recent_book, [
                ("recent-1", f"{recent_day} 10:59:00", "AMZN*RECENT1", 4321),
            ])
            defaulted = subprocess.run(
                [interpreter, str(ROOT / "asgen.py"),
                 "--gnucash-book", str(recent_book)],
                capture_output=True, text=True, env=env)
            check(defaulted.returncode != 0 and
                  "needs Amazon credentials" in defaulted.stderr,
                  "default start date did not select the recent charge")
            check("start-date" not in defaulted.stderr,
                  f"default start date was rejected: {defaulted.stderr}")

            reversed_dates = subprocess.run(
                [interpreter, str(ROOT / "asgen.py"),
                 "--gnucash-book", str(book),
                 "--start-date", "2026-11-01",
                 "--end-date", "2026-10-01"],
                capture_output=True, text=True, env=env)
            check(reversed_dates.returncode != 0 and
                  "on or before" in reversed_dates.stderr,
                  "book-only mode accepted a reversed date range")
    except AssertionError as exc:
        sys.stderr.write(f"gnucash book-only check failed: {exc}\n")
        return 1

    print("gnucash book-only OK: transactions matched, shipments and reruns safe")
    return 0


def check_amazon_auth():
    sys.path.insert(0, str(ROOT))
    try:
        import asgen
        from amazonorders.exception import (
            AmazonOrdersAuthRedirectError,
            AmazonOrdersError,
        )
    except ImportError as exc:
        sys.stderr.write(f"amazon auth checks skipped: {exc}\n")
        return 0

    def check(condition, message):
        if not condition:
            raise AssertionError(message)

    def expect_credential_error(call):
        try:
            call()
        except asgen.CredentialError:
            return
        raise AssertionError("expected CredentialError")

    def amazon_args(**overrides):
        values = {
            "amazon_username": [],
            "amazon_password": [],
            "amazon_otp_secret_key": [],
            "amazon_account": [],
            "year": None,
            "gnucash_book": None,
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def run_fetch(args, years, environ=None, date_range=None):
        orders = {}
        order_items = defaultdict(list)
        with patch.dict(os.environ, environ or {}, clear=True):
            with patch.object(asgen, "AmazonSession", FakeAmazonSession), \
                    patch.object(asgen, "AmazonOrders", FakeAmazonOrders), \
                    patch.object(asgen, "AmazonTransactions",
                                 FakeAmazonTransactions), \
                    patch.object(asgen, "_normalize_config_credentials",
                                 lambda path: []):
                with contextlib.redirect_stderr(io.StringIO()):
                    result = asgen.fetch_orders(
                        years, args, orders, order_items, date_range=date_range)
        return result, orders, order_items

    try:
        credentials = asgen.normalize_credentials(amazon_args(), {
            "AMAZON_USERNAME": "user@example.com",
            "AMAZON_PASSWORD": "secret",
            "AMAZON_OTP_SECRET_KEY": "otp",
        })
        check(len(credentials) == 1, "legacy environment account count")
        check(credentials[0].username == "user@example.com",
              "legacy environment username")
        check(credentials[0].account == "default",
              "legacy environment account")
        check(credentials[0].otp_secret_key == "otp",
              "legacy environment OTP")

        credentials = asgen.normalize_credentials(amazon_args(), {
            "AMAZON_USERNAME_1": "user1@example.com",
            "AMAZON_PASSWORD_1": "pass1",
            "AMAZON_ACCOUNT_1": "one",
            "AMAZON_USERNAME_2": "user2@example.com",
            "AMAZON_PASSWORD_2": "pass2",
            "AMAZON_ACCOUNT_2": "two",
            "AMAZON_OTP_SECRET_KEY_2": "otp2",
        })
        check(len(credentials) == 2, "suffixed environment account count")
        check([credential.account for credential in credentials] == ["one", "two"],
              "suffixed environment account names")
        check(credentials[0].otp_secret_key is None,
              "suffixed environment missing OTP")
        check(credentials[1].otp_secret_key == "otp2",
              "suffixed environment OTP")

        credentials = asgen.normalize_credentials(amazon_args(
            amazon_username=["user1@example.com", "user2@example.com"],
            amazon_password=["pass1", "pass2"],
            amazon_account=["one", "two"],
            amazon_otp_secret_key=["", "otp2"],
        ), {})
        check(credentials[0].otp_secret_key is None,
              "CLI empty OTP placeholder")
        check(credentials[1].otp_secret_key == "otp2", "CLI OTP value")

        expect_credential_error(lambda: asgen.normalize_credentials(
            amazon_args(), {
                "AMAZON_USERNAME": "user@example.com",
                "AMAZON_PASSWORD": "secret",
                "AMAZON_USERNAME_1": "user1@example.com",
                "AMAZON_PASSWORD_1": "pass1",
                "AMAZON_ACCOUNT_1": "one",
            }))
        expect_credential_error(lambda: asgen.normalize_credentials(
            amazon_args(amazon_username=["user@example.com"],
                        amazon_password=["secret"]), {
                "AMAZON_USERNAME": "env@example.com",
                "AMAZON_PASSWORD": "env-secret",
            }))
        expect_credential_error(lambda: asgen.normalize_credentials(
            amazon_args(amazon_username=["user@example.com"]), {}))
        expect_credential_error(lambda: asgen.normalize_credentials(
            amazon_args(
                amazon_username=["user1@example.com", "user2@example.com"],
                amazon_password=["pass1", "pass2"],
            ), {}))
        expect_credential_error(lambda: asgen.normalize_credentials(
            amazon_args(
                amazon_username=["user1@example.com", "user2@example.com"],
                amazon_password=["pass1", "pass2"],
                amazon_account=["same", "same"],
            ), {}))
        expect_credential_error(lambda: asgen.normalize_credentials(
            amazon_args(), {
                "AMAZON_USERNAME_1": "user1@example.com",
                "AMAZON_PASSWORD_1": "pass1",
                "AMAZON_ACCOUNT_1": "one",
                "AMAZON_USERNAME_3": "user3@example.com",
                "AMAZON_PASSWORD_3": "pass3",
                "AMAZON_ACCOUNT_3": "three",
            }))
        expect_credential_error(lambda: asgen.normalize_credentials(
            amazon_args(), {
                "AMAZON_USERNAME_1": "user1@example.com",
                "AMAZON_PASSWORD_1": "pass1",
                "AMAZON_USERNAME_2": "user2@example.com",
                "AMAZON_PASSWORD_2": "pass2",
            }))

        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text(
                '[amazon.lee]\n'
                'username = "lee@example.com"\n'
                'password = "secret"\n'
                '\n'
                '[amazon.heather]\n'
                'username = "heather@example.com"\n'
                'password = "secret2"\n'
                'account = "home"\n'
                'otp_secret_key = "otp2"\n',
                encoding="utf-8")
            credentials = asgen.normalize_credentials(
                amazon_args(config=str(config)), {})
            check([credential.account for credential in credentials] ==
                  ["lee", "home"], "config account names")
            check(credentials[0].otp_secret_key is None,
                  "config missing OTP")
            check(credentials[1].otp_secret_key == "otp2", "config OTP")

            config.write_text("[amazon.lee\n", encoding="utf-8")
            expect_credential_error(lambda: asgen.normalize_credentials(
                amazon_args(config=str(config)), {}))

            missing = Path(tmp) / "missing.toml"
            expect_credential_error(lambda: asgen.normalize_credentials(
                amazon_args(config=str(missing)), {}))

        with patch.object(
                asgen.importlib.util, "find_spec", lambda name: object()):
            check(asgen.browser_auth_forms() == list(asgen.BROWSER_AUTH_FORMS),
                  "browser forms when Playwright is installed")
            with patch.object(asgen, "AmazonSession", FakeAmazonSession):
                config = asgen._amazon_config("lee")
            check(config.auth_forms_classes == list(asgen.BROWSER_AUTH_FORMS),
                  "browser forms registered on the config")
            check(config.data["account"] == "lee",
                  "account name kept on the config")

        with patch.object(
                asgen.importlib.util, "find_spec", lambda name: None):
            check(asgen.browser_auth_forms() == [],
                  "no browser forms without Playwright")

        class CustomConfig(FakeAmazonConfig):
            def __init__(self, data=None):
                super().__init__(data)
                self.auth_forms_classes = ["custom.Form"]

        with patch.object(
                asgen.importlib.util, "find_spec", lambda name: object()), \
                patch.object(FakeAmazonSession, "CONFIG_CLASS", CustomConfig), \
                patch.object(asgen, "AmazonSession", FakeAmazonSession):
            config = asgen._amazon_config("lee")
        check(config.auth_forms_classes == ["custom.Form"],
              "configured auth forms are left alone")

        reset_amazon_fakes()
        FakeAmazonOrders.responses = {
            2025: [FakeAmazonOrder("111-2223334", [
                FakeAmazonItem("Widget", 2, 1.5)])],
            2026: [],
        }
        args = amazon_args(
            amazon_username=["user@example.com"],
            amazon_password=["secret"],
        )
        result, orders, order_items = run_fetch(args, [2025, 2026])
        check(result, "single-account fetch result")
        check(len(FakeAmazonSession.instances) == 1,
              "single-account session count")
        check(FakeAmazonSession.instances[0].login_count == 1,
              "single-account login count")
        check(len(FakeAmazonOrders.instances) == 1,
              "single-account orders count")
        check([call[0] for call in FakeAmazonOrders.instances[0].calls] ==
              [2025, 2026], "single-account year calls")
        check(orders["111-2223334"]["items"] == "Widget",
              "single-account order merge")

        reset_amazon_fakes()
        today = datetime.date.today()
        recent = (today - datetime.timedelta(days=40), today)
        inside = FakeAmazonOrder(
            "222-3334445", [FakeAmazonItem("New", 1, 2.0)],
            today - datetime.timedelta(days=10))
        outside = FakeAmazonOrder(
            "333-4445556", [FakeAmazonItem("Old", 1, 2.0)],
            today - datetime.timedelta(days=200))
        FakeAmazonOrders.responses = {"months-3": [inside, outside]}
        result, orders, _ = run_fetch(
            amazon_args(amazon_username=["user@example.com"],
                        amazon_password=["secret"]), [],
            date_range=recent)
        check(result, "recent window fetch result")
        check([call[0] for call in FakeAmazonOrders.instances[0].calls] ==
              ["months-3"], "recent window uses months-3")
        check(set(orders) == {"222-3334445"},
              "window trims orders placed outside it")

        reset_amazon_fakes()
        old = (datetime.date(2024, 11, 1), datetime.date(2024, 12, 1))
        FakeAmazonOrders.responses = {"year-2024": []}
        result, _, _ = run_fetch(
            amazon_args(amazon_username=["user@example.com"],
                        amazon_password=["secret"]), [],
            date_range=old)
        check(result, "old window fetch result")
        check([call[0] for call in FakeAmazonOrders.instances[0].calls] ==
              ["year-2024"], "old window uses a year filter")

        reset_amazon_fakes()
        FakeAmazonOrders.responses = {2026: []}
        args = amazon_args(
            amazon_username=["user1@example.com", "user2@example.com"],
            amazon_password=["pass1", "pass2"],
            amazon_account=["one", "two"],
            amazon_otp_secret_key=["", "otp2"],
        )
        result, _, _ = run_fetch(args, [2026])
        check(result, "multi-account fetch result")
        check(len(FakeAmazonSession.instances) == 2,
              "multi-account session count")
        check([session.config.account for session
               in FakeAmazonSession.instances] == ["one", "two"],
              "multi-account session names")
        check([session.otp_secret_key for session
               in FakeAmazonSession.instances] == [None, "otp2"],
              "multi-account OTP values")

        reset_amazon_fakes()
        FakeAmazonOrders.errors = {
            2026: [AmazonOrdersAuthRedirectError("expired")],
        }
        FakeAmazonOrders.responses = {2026: []}
        args = amazon_args(
            amazon_username=["user@example.com"],
            amazon_password=["secret"],
        )
        result, _, _ = run_fetch(args, [2026])
        check(result, "auth redirect retry result")
        check(FakeAmazonSession.instances[0].login_count == 2,
              "auth redirect retry login count")
        check(len(FakeAmazonOrders.instances[0].calls) == 2,
              "auth redirect retry fetch count")

        reset_amazon_fakes()
        FakeAmazonOrders.errors = {
            2026: [
                AmazonOrdersAuthRedirectError("expired"),
                AmazonOrdersAuthRedirectError("still expired"),
            ],
        }
        result, _, _ = run_fetch(
            amazon_args(amazon_username=["user@example.com"],
                        amazon_password=["secret"]), [2026])
        check(not result, "repeated auth redirect result")
        check(FakeAmazonSession.instances[0].login_count == 2,
              "repeated auth redirect login count")

        reset_amazon_fakes()
        FakeAmazonSession.login_error = AmazonOrdersError("sign-in failed")
        result, orders, _ = run_fetch(
            amazon_args(amazon_username=["user@example.com"],
                        amazon_password=["secret"]), [2026])
        check(not result, "login failure result")
        check(orders == {}, "login failure order merge")

        reset_amazon_fakes()
        FakeAmazonSession.login_error = AmazonOrdersError("challenge")
        logins = []
        with patch.object(asgen, "AmazonSession", FakeAmazonSession), \
                patch.object(asgen, "AmazonOrders", FakeAmazonOrders), \
                patch.object(asgen, "AmazonTransactions",
                             FakeAmazonTransactions), \
                patch.object(asgen, "_interactive", lambda: True), \
                patch.object(asgen, "_browser_login",
                             lambda session, credentials: logins.append(
                                 credentials.account) or True):
            session, _, _ = asgen._amazon_clients(asgen.AmazonCredentials(
                "user@example.com", "secret", None, "lee"))
        check(logins == ["lee"], "browser sign-in after a sign-in failure")
        check(session.login_count == 1, "browser sign-in keeps one login")

        reset_amazon_fakes()
        FakeAmazonSession.login_error = AmazonOrdersError("challenge")
        logins = []
        with patch.object(asgen, "AmazonSession", FakeAmazonSession), \
                patch.object(asgen, "AmazonOrders", FakeAmazonOrders), \
                patch.object(asgen, "AmazonTransactions",
                             FakeAmazonTransactions), \
                patch.object(asgen, "_interactive", lambda: False), \
                patch.object(asgen, "_browser_login",
                             lambda session, credentials: logins.append(
                                 credentials.account) or True):
            try:
                asgen._amazon_clients(asgen.AmazonCredentials(
                    "user@example.com", "secret", None, "lee"))
            except AmazonOrdersError:
                pass
            else:
                raise AssertionError("non-interactive sign-in must fail")
        check(logins == [], "no browser sign-in without a terminal")

        reset_amazon_fakes()
        FakeAmazonOrders.errors = {2026: [AmazonOrdersError("fetch failed")]}
        result, orders, _ = run_fetch(
            amazon_args(amazon_username=["user@example.com"],
                        amazon_password=["secret"]), [2026])
        check(not result, "fetch failure result")
        check(orders == {}, "fetch failure order merge")

        reset_amazon_fakes()
        result, _, _ = run_fetch(
            amazon_args(gnucash_book="book.gnucash"), [2026], {})
        check(not result, "GnuCash mode requires credentials")

        reset_amazon_fakes()
        result, _, _ = run_fetch(amazon_args(), [2026], {})
        check(result, "CSV mode without credentials should continue")
    except AssertionError as exc:
        sys.stderr.write(f"amazon auth check failed: {exc}\n")
        return 1

    print("amazon auth OK: credentials, sessions, retries, and failures")
    return 0


def check_config():
    """The [gnucash] table supplies defaults so asgen runs with no arguments."""
    sys.path.insert(0, str(ROOT))
    try:
        import asgen
    except ImportError as exc:
        sys.stderr.write(f"config checks skipped: {exc}\n")
        return 0

    def check(condition, message):
        if not condition:
            raise AssertionError(message)

    def expect_config_error(call):
        try:
            call()
        except asgen.ConfigError:
            return
        raise AssertionError("expected ConfigError")

    try:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            config = workdir / "config.toml"
            config.write_text(
                "[gnucash]\n"
                'book = "~/books/ledger.gnucash"\n'
                'account = "Prime Visa 9999"\n'
                'start_date = "2026-09-01"\n'
                'end_date = "2026-11-30"\n'
                'output_dir = "~/asgen-out"\n',
                encoding="utf-8")
            defaults = asgen.load_gnucash_config(config)
            check(defaults.book == os.path.expanduser("~/books/ledger.gnucash"),
                  "config book path")
            check(defaults.account == "Prime Visa 9999", "config account")
            check(defaults.start_date == "2026-09-01", "config start date")
            check(defaults.end_date == "2026-11-30", "config end date")
            check(defaults.output_dir == os.path.expanduser("~/asgen-out"),
                  "config output directory")

            args = SimpleNamespace(
                gnucash_book=None, gnucash_account=None, output_dir=None,
                start_date="2026-10-01", end_date=None)
            asgen.apply_gnucash_defaults(args, defaults)
            check(args.gnucash_book == defaults.book, "config book not applied")
            check(args.gnucash_account == "Prime Visa 9999",
                  "config account not applied")
            check(args.output_dir == defaults.output_dir,
                  "config output directory not applied")
            check(args.start_date == "2026-10-01", "CLI start date overridden")
            check(args.end_date == "2026-11-30",
                  "config end date not applied")

            args = SimpleNamespace(
                gnucash_book=None, gnucash_account=None, output_dir=None,
                start_date=None, end_date=None)
            asgen.apply_gnucash_defaults(args, asgen.GnuCashDefaults())
            check(args.gnucash_account == "Prime Visa 9999",
                  "default GnuCash account")

            check(asgen.default_start_date(datetime.date(2026, 12, 10)) ==
                  datetime.date(2026, 9, 10), "three months before today")
            check(asgen.default_start_date(datetime.date(2026, 5, 31)) ==
                  datetime.date(2026, 2, 28), "short month clamp")
            check(asgen.default_start_date(datetime.date(2024, 5, 31)) ==
                  datetime.date(2024, 2, 29), "leap-day clamp")
            check(asgen.default_start_date(datetime.date(2026, 1, 15)) ==
                  datetime.date(2025, 10, 15), "year boundary")

            config.write_text("[gnucash]\nbook = 42\n", encoding="utf-8")
            expect_config_error(lambda: asgen.load_gnucash_config(config))
            config.write_text(
                '[gnucash]\nstart_date = "2026-13-01"\n', encoding="utf-8")
            expect_config_error(lambda: asgen.load_gnucash_config(config))
            config.write_text(
                '[gnucash]\nbook_file = "ledger.gnucash"\n', encoding="utf-8")
            expect_config_error(lambda: asgen.load_gnucash_config(config))

            config.write_text(
                "[gnucash]\n"
                'book = "ledger.gnucash"\n'
                "\n[amazon.lee]\n"
                'username = "lee@example.com"\n'
                'password = "secret"\n',
                encoding="utf-8")
            credentials = asgen.normalize_credentials(SimpleNamespace(
                config=str(config),
                amazon_username=[],
                amazon_password=[],
                amazon_otp_secret_key=[],
                amazon_account=[],
            ), {})
            check([credential.account for credential in credentials] == ["lee"],
                  "[gnucash] table disturbed credential parsing")

        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            book = workdir / BOOK
            create_gnucash_book(book)
            config = workdir / "asgen.toml"
            config.write_text(
                "[gnucash]\n"
                f'book = "{book}"\n'
                'start_date = "2026-01-01"\n'
                'end_date = "2026-01-31"\n',
                encoding="utf-8")
            interpreter = (str(ROOT / "venv/Scripts/python.exe")
                           if (ROOT / "venv/Scripts/python.exe").is_file()
                           else sys.executable)
            result = subprocess.run(
                [interpreter, str(ROOT / "asgen.py"),
                 "--config", str(config)],
                cwd=workdir, capture_output=True, text=True,
                env=test_env(workdir))
            check(result.returncode != 0,
                  "no-argument run should stop without credentials")
            check("needs Amazon credentials" in result.stderr,
                  f"no-argument run ignored [gnucash] book: {result.stderr}")
            check("start-date" not in result.stderr,
                  f"[gnucash].start_date was not used: {result.stderr}")

            recent_book = workdir / "recent.gnucash"
            recent_day = datetime.date.today() - datetime.timedelta(days=5)
            create_gnucash_book(recent_book, [
                ("recent-1", f"{recent_day} 10:59:00", "AMZN*RECENT1", 2222),
            ])
            config.write_text(
                "[gnucash]\n" f'book = "{recent_book}"\n', encoding="utf-8")
            result = subprocess.run(
                [interpreter, str(ROOT / "asgen.py"),
                 "--config", str(config)],
                cwd=workdir, capture_output=True, text=True,
                env=test_env(workdir))
            check(result.returncode != 0 and
                  "needs Amazon credentials" in result.stderr,
                  "config book without start_date did not use the default "
                  f"window: {result.stderr}")
            check("start-date" not in result.stderr,
                  f"default start date was rejected: {result.stderr}")

            missing = workdir / "missing.toml"
            result = subprocess.run(
                [interpreter, str(ROOT / "asgen.py"),
                 "--config", str(missing)],
                cwd=workdir, capture_output=True, text=True,
                env=test_env(workdir))
            check(result.returncode != 0 and "config not found" in result.stderr,
                  "missing --config file was accepted")

            empty_config = workdir / "amazon-only.toml"
            empty_config.write_text(
                "[amazon.test]\nusername = \"user@example.com\"\n",
                encoding="utf-8")
            result = subprocess.run(
                [interpreter, str(ROOT / "asgen.py"),
                 "--config", str(empty_config)],
                cwd=workdir, capture_output=True, text=True,
                env=test_env(workdir))
            check(result.returncode != 0 and
                  "no statement files were found" in result.stderr,
                  "no-input run did not stop before Amazon: "
                  f"{result.stderr}")
            check("Fetching orders" not in result.stderr,
                  "no-input run contacted Amazon")
    except AssertionError as exc:
        sys.stderr.write(f"config check failed: {exc}\n")
        return 1

    print("config OK: [gnucash] defaults support no-argument runs")
    return 0


def check_inputs():
    """CSV classification, multiple Chase files, and missing statement headers."""
    sys.path.insert(0, str(ROOT))
    try:
        import parse
    except ImportError as exc:
        sys.stderr.write(f"input checks skipped: {exc}\n")
        return 0

    def check(condition, message):
        if not condition:
            raise AssertionError(message)

    try:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            header = (
                "Transaction Date,Post Date,Description,Category,Type,Amount\n")
            chase_a = workdir / "chase-a.csv"
            chase_a.write_text(
                header
                + "12/29/2025,12/30/2025,AMZN*AB12CD3,Shopping,Sale,-14.99\n",
                encoding="utf-8")
            chase_b = workdir / "chase-b.csv"
            chase_b.write_text(
                header
                + "01/15/2026,01/16/2026,AMZN*XY98ZW7,Shopping,Sale,-7.51\n",
                encoding="utf-8")

            orders, order_items, has_orders, chase = parse.load_csvs(
                [str(chase_a), str(chase_b)])
            check(not has_orders, "Chase CSVs were classified as orders")
            check(not orders and not order_items, "Chase CSVs leaked data")
            check(len(chase) == 2,
                  f"only {len(chase)} of two Chase rows were loaded")
            check([row["Description"] for row in chase] ==
                  ["AMZN*AB12CD3", "AMZN*XY98ZW7"],
                  "both Chase CSVs did not contribute rows")

            empty = workdir / "empty.csv"
            empty.write_text("", encoding="utf-8")
            incomplete = workdir / "incomplete.csv"
            incomplete.write_text(
                "Transaction Date,Post Date,Description\n"
                "01/05/2026,01/05/2026,AMZN*AB12CD3\n",
                encoding="utf-8")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                _, _, _, chase = parse.load_csvs(
                    [str(empty), str(incomplete)])
            errors = stderr.getvalue()
            check("Empty CSV file" in errors,
                  f"empty CSV was not reported: {errors}")
            check("missing Amount" in errors,
                  f"incomplete CSV header was not reported: {errors}")
            check(chase == [], "malformed CSV rows were still loaded")

            bad_statement = workdir / "bad-statement.txt"
            bad_statement.write_text(
                "   01/05  AMZN*AB12CD3  16.49\n"
                "         Order Number 113-1234567-1234567\n",
                encoding="utf-8")
            try:
                parse.parse_statement(
                    bad_statement.read_text(encoding="utf-8"))
            except parse.StatementParseError as exc:
                check("opening/closing" in str(exc),
                      f"unexpected parse error: {exc}")
            else:
                raise AssertionError(
                    "missing opening/closing header was accepted")

            result = subprocess.run(
                [sys.executable, str(ROOT / "asgen.py"),
                 "--statement-text", str(bad_statement)],
                capture_output=True, text=True, env=test_env(workdir))
            check(result.returncode != 0 and
                  "opening/closing" in result.stderr,
                  f"main did not report the missing header: {result.stderr}")
    except AssertionError as exc:
        sys.stderr.write(f"input check failed: {exc}\n")
        return 1

    print("inputs OK: multiple Chase CSVs, malformed CSV, missing header")
    return 0


def check_matching():
    """Duplicate Chase keys, card suffixes, and decimal conversions."""
    sys.path.insert(0, str(ROOT))
    try:
        import gnucash
        import match
        from decimal import Decimal
    except ImportError as exc:
        sys.stderr.write(f"matching checks skipped: {exc}\n")
        return 0

    def check(condition, message):
        if not condition:
            raise AssertionError(message)

    def chase_row(date, description, amount):
        return {
            "Transaction Date": date,
            "Post Date": date,
            "Description": description,
            "Amount": amount,
        }

    try:
        rows = [
            chase_row("01/05/2026", "Amazon Prime Video", "-16.49"),
            chase_row("01/05/2026", "Amazon Prime Video", "-16.49"),
        ]
        locators, date_amounts = match.build_indexes(rows)
        transact, problem = match.find_transaction(
            {"locator": None, "transaction_date": "01/05/2026",
             "withdrawal": "16.49"}, locators, date_amounts)
        check(transact is None and problem and "ambiguous" in problem,
              f"duplicate date+amount should be ambiguous: {problem}")

        rows = [
            chase_row("01/05/2026", "AMZN*AB12CD3", "-16.49"),
            chase_row("01/05/2026", "AMZN*AB12CD3", "-16.49"),
        ]
        locators, date_amounts = match.build_indexes(rows)
        transact, problem = match.find_transaction(
            {"locator": "AB12CD3", "transaction_date": "01/05/2026",
             "withdrawal": "16.49"}, locators, date_amounts)
        check(transact is None and problem and "ambiguous" in problem,
              f"duplicate locator should be ambiguous: {problem}")

        rows = [chase_row("01/05/2026", "AMZN*AB12CD3", "-16.49")]
        locators, date_amounts = match.build_indexes(rows)
        transact, problem = match.find_transaction(
            {"locator": "AB12CD3", "transaction_date": "01/05/2026",
             "withdrawal": "16.49"}, locators, date_amounts)
        check(transact is not None and problem is None,
              f"unique Chase row did not match: {problem}")
        check(rows[0]["Amount"] == "16.49",
              f"Chase amount was not normalized: {rows[0]['Amount']}")

        check(match._transaction_cents(
            SimpleNamespace(grand_total=Decimal("22.695"))) == 2270,
            "Amazon total used binary floating point")
        check(gnucash._amount_cents("2.675") == 268,
            "dollar string used binary floating point")
        check(gnucash._split_cents(2269, 100) == 2269,
            "GnuCash 100-denominator split")
        check(gnucash._split_cents(1, 3) == 33,
            "GnuCash non-100 denominator split")

        target = {"guid": "book-x", "post_date": "2026-10-15", "cents": 2269}
        transaction = FakeAmazonTransaction(
            datetime.date(2026, 10, 15), -22.69, "111-0000001-0000001",
            payment_method_last_4=None)
        matches, errors = match.match_book_targets(
            [target], [transaction], "9999")
        check(matches == [], "transaction without a card suffix was matched")
        check(len(errors) == 1 and "omitted payment card suffix" in errors[0],
              f"missing-card diagnostic was not reported: {errors}")

        label = match.describe_transaction(FakeAmazonTransaction(
            datetime.date(2026, 10, 15), -22.69,
            "111-0000001-0000001", "9999"))
        check("2026-10-15" in label and "22.69" in label and
              "9999" in label and "order 111-0000001-0000001" in label,
              f"transaction label: {label}")

        records = []
        handler = logging.Handler()
        handler.emit = records.append
        root = logging.getLogger()
        previous = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            match.match_book_targets(
                [{"guid": "book-y", "post_date": "2026-10-15",
                  "cents": 2269}],
                [FakeAmazonTransaction(
                    datetime.date(2026, 10, 15), -22.69,
                    "111-0000002-0000002", "1234")], "9999")
        finally:
            root.removeHandler(handler)
            root.setLevel(previous)
        logged = "\n".join(record.getMessage() for record in records)
        check("different card suffix" in logged,
              f"card suffix rejection was not logged: {logged}")
        check("Amazon transactions considered: 1" in logged,
              f"transaction summary was not logged: {logged}")
    except AssertionError as exc:
        sys.stderr.write(f"matching check failed: {exc}\n")
        return 1

    print("matching OK: duplicates ambiguous, card suffix required, decimals")
    return 0


def check_description():
    """Order titles are described once, with a sensible fallback."""
    sys.path.insert(0, str(ROOT))
    try:
        import emit
    except ImportError as exc:
        sys.stderr.write(f"description checks skipped: {exc}\n")
        return 0

    def check(condition, message):
        if not condition:
            raise AssertionError(message)

    orders = {"113-1234567-1234567": {"items": "Widget, Gadget"}}
    order_items = {
        "113-1234567-1234567": [{
            "Quantity": "1",
            "Title": "Widget",
            "Item Total": "$14.99",
        }],
    }
    try:
        check(emit.order_description(
            "113-1234567-1234567", orders, order_items) ==
            "Amazon Widget($14.99) 113-1234567-1234567",
            "detailed items and aggregate titles were both used")
        check(emit.order_description(
            "113-1234567-1234567", orders, {}) ==
            "Amazon Widget, Gadget 113-1234567-1234567",
            "aggregate titles were not used as a fallback")
        check(emit.order_description(
            "113-1234567-1234567", {}, order_items) ==
            "Amazon Widget($14.99) 113-1234567-1234567",
            "item rows were not used without an aggregate row")
        check(emit.order_description(
            "113-1234567-1234567", {}, {}) ==
            "Amazon 113-1234567-1234567",
            "missing order data produced an unexpected description")
        multi = {"113-1234567-1234567": [{
            "Quantity": "2",
            "Title": "Gadget",
            "Item Total": "$7.51",
        }]}
        check(emit.order_description(
            "113-1234567-1234567", {}, multi) ==
            "Amazon 2x Gadget($7.51) 113-1234567-1234567",
            "multi-quantity item description changed")
    except AssertionError as exc:
        sys.stderr.write(f"description check failed: {exc}\n")
        return 1

    print("description OK: item titles appear once with a fallback")
    return 0


def _statement_text(order_id, description="AMZN*AB12CD3", amount="16.49"):
    return (
        "Synthetic Chase Prime Visa statement - test fixture only.\n"
        "Opening/Closing Date   12/28/25 - 01/27/26\n"
        "\n"
        f"    01/05  {description}  {amount}\n"
        f"           Order Number {order_id}\n")


def check_gnucash_duplicates():
    """Duplicate statement rows collapse, conflicting rows are reported."""
    sys.path.insert(0, str(ROOT))
    try:
        import gnucash
    except ImportError as exc:
        sys.stderr.write(f"duplicate GnuCash checks skipped: {exc}\n")
        return 0

    def check(condition, message):
        if not condition:
            raise AssertionError(message)

    account = "Prime Visa 9999"
    order_a = "113-1234567-1234567"
    order_b = "999-9999999-9999999"

    def description(book):
        conn = sqlite3.connect(book)
        try:
            return conn.execute(
                "SELECT description FROM transactions WHERE guid = 'dup'"
            ).fetchone()[0]
        finally:
            conn.close()

    try:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            rows = (("dup", "2026-01-05 10:59:00", "AMZN*AB12CD3", 1649),)

            book = workdir / "duplicate.gnucash"
            create_gnucash_book(book, rows)
            first = workdir / "duplicate-one.txt"
            second = workdir / "duplicate-two.txt"
            first.write_text(_statement_text(order_a), encoding="utf-8")
            second.write_text(_statement_text(order_a), encoding="utf-8")
            gnucash.enrich_statements(
                [(str(first), str(workdir / "duplicate-one")),
                 (str(second), str(workdir / "duplicate-two"))],
                {order_a: {"items": "Widget"}}, {}, {}, {}, str(book), account)

            check(description(book) == f"Amazon Widget {order_a}",
                  f"duplicate update produced {description(book)!r}")
            first_report = (workdir / "duplicate-one-gnucash-"
                            "description-updates.txt").read_text(encoding="utf-8")
            second_report = (workdir / "duplicate-two-gnucash-"
                             "description-updates.txt").read_text(encoding="utf-8")
            check(first_report.startswith("Updated 1 "),
                  f"duplicate first plan was not applied: {first_report}")
            check(second_report.startswith("Updated 0 "),
                  f"identical duplicate was applied twice: {second_report}")
            check("Conflicting" not in second_report,
                  "identical duplicate was reported as a conflict")

            book = workdir / "conflict.gnucash"
            create_gnucash_book(book, rows)
            first.write_text(_statement_text(order_a), encoding="utf-8")
            second.write_text(_statement_text(order_b), encoding="utf-8")
            gnucash.enrich_statements(
                [(str(first), str(workdir / "conflict-one")),
                 (str(second), str(workdir / "conflict-two"))],
                {order_a: {"items": "Widget"},
                 order_b: {"items": "Gadget"}},
                {}, {}, {}, str(book), account)

            conflict_report = (workdir / "conflict-two-gnucash-"
                               "description-updates.txt").read_text(
                                   encoding="utf-8")
            check("Conflicting updates planned" in conflict_report,
                  f"conflicting duplicate was not reported: {conflict_report}")
            check(description(book) == f"Amazon Widget {order_a}",
                  f"conflicting update overwrote the first plan: "
                  f"{description(book)!r}")
    except AssertionError as exc:
        sys.stderr.write(f"duplicate GnuCash check failed: {exc}\n")
        return 1

    print("gnucash duplicates OK: identical collapse, conflicts reported")
    return 0


def check_missing_account():
    """A wrong GnuCash account reports close matches and logs the account list."""
    sys.path.insert(0, str(ROOT))
    try:
        import gnucash
    except ImportError as exc:
        sys.stderr.write(f"missing-account checks skipped: {exc}\n")
        return 0

    def check(condition, message):
        if not condition:
            raise AssertionError(message)

    try:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            book = workdir / BOOK
            create_gnucash_book(book)

            records = []
            handler = logging.Handler()
            handler.emit = records.append
            root = logging.getLogger()
            previous = root.level
            root.addHandler(handler)
            root.setLevel(logging.INFO)
            conn = sqlite3.connect(book)
            try:
                try:
                    gnucash.account_guid(conn, "Prime Visa 1111")
                except ValueError as exc:
                    message = str(exc)
                else:
                    raise AssertionError("a missing account must raise")
            finally:
                conn.close()
                root.removeHandler(handler)
                root.setLevel(previous)

            check("GnuCash account not found: Prime Visa 1111" in message,
                  f"missing-account message: {message}")
            check("did you mean: Prime Visa 9999" in message,
                  f"close match missing from error: {message}")
            logged = "\n".join(record.getMessage() for record in records)
            check("Prime Visa 9999" in logged,
                  f"account list was not logged at INFO: {logged}")

            result = subprocess.run(
                [sys.executable, str(ROOT / "asgen.py"), "-v",
                 "--gnucash-book", str(book),
                 "--gnucash-account", "Prime Visa 1111",
                 "--start-date", "2026-10-01",
                 "--end-date", "2026-10-31",
                 "--dry-run"],
                cwd=workdir, capture_output=True, text=True,
                env=test_env(workdir))
            check(result.returncode != 0, "a missing account should fail the run")
            check("Error - GnuCash account not found: Prime Visa 1111"
                  in result.stderr, f"missing error message: {result.stderr}")
            check("did you mean: Prime Visa 9999" in result.stderr,
                  f"missing close match on stderr: {result.stderr}")
            check("Prime Visa 9999" in result.stderr,
                  f"account list missing at -v: {result.stderr}")
            check("Traceback" not in result.stderr,
                  f"missing account printed a traceback: {result.stderr}")
    except AssertionError as exc:
        sys.stderr.write(f"missing-account check failed: {exc}\n")
        return 1

    print("gnucash account OK: missing accounts list close matches at -v")
    return 0


def check_ambiguous_chase():
    """Duplicate Chase rows are reported in CSV and GnuCash modes."""
    def check(condition, message):
        if not condition:
            raise AssertionError(message)

    try:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            statement = workdir / "ambiguous.txt"
            statement.write_text(
                "Opening/Closing Date   12/28/25 - 01/27/26\n"
                "    01/05  Amazon Prime Video  16.49\n"
                "           Order Number 113-1234567-1234567\n",
                encoding="utf-8")
            chase = workdir / "ambiguous-chase.csv"
            chase.write_text(
                "Transaction Date,Post Date,Description,Category,Type,Amount\n"
                "01/05/2026,01/05/2026,Amazon Prime Video,"
                "Shopping,Sale,-16.49\n"
                "01/05/2026,01/05/2026,Amazon Prime Video,"
                "Shopping,Sale,-16.49\n",
                encoding="utf-8")
            orders = workdir / "ambiguous-orders.csv"
            orders.write_text(
                "order id,payments,items\n"
                "113-1234567-1234567,$16.49,Widget\n",
                encoding="utf-8")
            command = [
                sys.executable, str(ROOT / "asgen.py"),
                "--statement-text", str(statement),
                str(chase), str(orders),
            ]

            result = subprocess.run(
                command, cwd=workdir, capture_output=True, text=True,
                env=test_env(workdir))
            check(result.returncode == 0,
                  f"CSV run failed: {result.stderr}")
            check("ambiguous Chase transactions" in result.stderr,
                  f"ambiguity was not reported on stderr: {result.stderr}")
            error_file = workdir / "ambiguous-Prime Visa-error.txt"
            check(error_file.is_file() and
                  "Ambiguous transaction" in error_file.read_text(
                      encoding="utf-8"),
                  "ambiguity was not written to the error file")

            book = workdir / "ambiguous.gnucash"
            create_gnucash_book(book, (
                ("ambiguous", "2026-01-05 10:59:00",
                 "Amazon Prime Video", 1649),))
            result = subprocess.run(
                command + ["--gnucash-book", str(book)], cwd=workdir,
                capture_output=True, text=True, env=test_env(workdir))
            check(result.returncode == 0,
                  f"GnuCash run failed: {result.stderr}")
            check("ambiguous Chase transactions" in result.stderr,
                  f"GnuCash ambiguity was not reported: {result.stderr}")
            report = (workdir / "ambiguous-gnucash-description-updates.txt")
            check(report.is_file() and
                  "ambiguous Chase transactions" in report.read_text(
                      encoding="utf-8"),
                  "ambiguity was not written to the GnuCash report")
            conn = sqlite3.connect(book)
            try:
                current = conn.execute(
                    "SELECT description FROM transactions "
                    "WHERE guid = 'ambiguous'").fetchone()[0]
            finally:
                conn.close()
            check(current == "Amazon Prime Video",
                  f"ambiguous row was updated to {current!r}")
    except AssertionError as exc:
        sys.stderr.write(f"ambiguous Chase check failed: {exc}\n")
        return 1

    print("ambiguous Chase OK: CSV and GnuCash report duplicates")
    return 0


def check_book_multi_account():
    """One order number from two Amazon accounts aborts instead of guessing."""
    sys.path.insert(0, str(ROOT))
    try:
        import asgen
        import gnucash
    except ImportError as exc:
        sys.stderr.write(f"multi-account book checks skipped: {exc}\n")
        return 0

    def check(condition, message):
        if not condition:
            raise AssertionError(message)

    reset_amazon_fakes()
    account_name = "Prime Visa 9999"
    start = datetime.date(2026, 10, 1)
    end = datetime.date(2026, 10, 31)
    today = datetime.date(2026, 11, 5)
    order_id = "111-0000001-0000001"
    book_rows = (
        ("ma-1", "2026-10-15 10:59:00", "AMZN*AA111", 2269),
        ("ma-2", "2026-10-15 10:59:00", "AMZN*BB222", 2269),
    )
    credentials = [
        asgen.AmazonCredentials(
            username="one@example.com", password="secret",
            otp_secret_key=None, account="one"),
        asgen.AmazonCredentials(
            username="two@example.com", password="secret",
            otp_secret_key=None, account="two"),
    ]
    FakeAmazonOrders.order_responses = {
        order_id: FakeAmazonOrder(
            order_id, [FakeAmazonItem("Widget", 1, 20.00)]),
    }

    def fake_clients(credentials_item):
        session = FakeAmazonSession()
        transaction = FakeAmazonTransaction(
            datetime.date(2026, 10, 15), -22.69, order_id)
        return (session, FakeAmazonOrders(session),
                FakeAmazonTransactions(session, [transaction]))

    try:
        with tempfile.TemporaryDirectory() as tmp:
            book = Path(tmp) / BOOK
            create_gnucash_book(book, book_rows)
            targets = gnucash.find_book_targets(
                book, account_name, start, end)
            check(len(targets) == 2, f"unexpected targets: {targets}")

            with patch.object(asgen, "_amazon_clients", fake_clients):
                result = asgen.fetch_book_matches(
                    targets, credentials, start, end, account_name,
                    today=today)
            check(result is None,
                  "the same order ID from two accounts was accepted")
    except AssertionError as exc:
        sys.stderr.write(f"multi-account book check failed: {exc}\n")
        return 1

    print("gnucash multi-account OK: cross-account order IDs abort")
    return 0


def check_pdftotext():
    """Verify the -table -> -layout fallback and PdfExtractionError paths."""
    sys.path.insert(0, str(ROOT))
    try:
        import parse
    except ImportError as exc:
        sys.stderr.write(f"pdftotext checks skipped: {exc}\n")
        return 0

    def fake_run(outcomes):
        calls = []

        def run(cmd, check=False, **kwargs):
            mode = cmd[1]
            calls.append(mode)
            outcome = outcomes[mode]
            if isinstance(outcome, Exception):
                raise outcome
            if outcome == 0:
                Path(cmd[-1]).write_text(f"{mode}\n", encoding="utf-8")
            return SimpleNamespace(returncode=outcome, stderr="")

        return run, calls

    def expect_error(outcomes, needle):
        run, _ = fake_run(outcomes)
        with patch.object(parse.subprocess, "run", run), \
                tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "statement.pdf"
            pdf.write_text("%PDF", encoding="utf-8")
            try:
                parse.collect_statement_files([str(pdf)], [], None)
            except parse.PdfExtractionError as exc:
                if needle in str(exc):
                    return True
                sys.stderr.write(f"unexpected pdftotext error: {exc}\n")
                return False
        sys.stderr.write("pdftotext error was not raised\n")
        return False

    try:
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "statement.pdf"
            pdf.write_text("%PDF", encoding="utf-8")

            run, calls = fake_run({"-table": 0, "-layout": 0})
            with patch.object(parse.subprocess, "run", run):
                files = parse.collect_statement_files([str(pdf)], [], None)
            if calls != ["-table"]:
                raise AssertionError(f"expected only -table, got {calls}")
            if Path(files[0][0]).read_text(encoding="utf-8") != "-table\n":
                raise AssertionError("pdftotext preferred mode output")

            run, calls = fake_run({"-table": 99, "-layout": 0})
            outdir = Path(tmp) / "out"
            with patch.object(parse.subprocess, "run", run):
                files = parse.collect_statement_files(
                    [str(pdf)], [], str(outdir))
            if calls != ["-table", "-layout"]:
                raise AssertionError(f"expected layout fallback, got {calls}")
            if Path(files[0][0]) != outdir / "statement.txt":
                raise AssertionError("extracted text did not move to output dir")
            if Path(files[0][0]).read_text(encoding="utf-8") != "-layout\n":
                raise AssertionError("pdftotext fallback mode output")

        if not expect_error({"-table": 99, "-layout": 99}, "could not read"):
            return 1
        if not expect_error(
                {"-table": FileNotFoundError(), "-layout": 0},
                "pdftotext not found"):
            return 1
    except AssertionError as exc:
        sys.stderr.write(f"pdftotext check failed: {exc}\n")
        return 1

    print("pdftotext OK: table mode, layout fallback, and clear failures")
    return 0


def main():
    ensure_venv()

    status = check_pdftotext()
    if status != 0:
        return status

    status = check_amazon_auth()
    if status != 0:
        return status

    status = check_config()
    if status != 0:
        return status

    for check in (check_inputs, check_matching, check_description,
                  check_gnucash_duplicates, check_missing_account,
                  check_ambiguous_chase, check_book_multi_account):
        status = check()
        if status != 0:
            return status

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        for name in INPUTS:
            shutil.copy(FIXTURES / name, workdir / name)

        venv_python = (ROOT / "venv/Scripts/python.exe" if os.name == "nt"
                       else ROOT / "venv/bin/python3")
        interpreter = str(venv_python) if venv_python.is_file() else sys.executable
        command = [interpreter, str(ROOT / "asgen.py"),
                   "--statement-text", str(workdir / STATEMENT)]
        command += [str(workdir / name) for name in INPUTS[1:]]
        result = run(command, workdir, env=test_env(workdir))
        if result is None:
            return 1

        error_path = workdir / ERROR
        if error_path.exists():
            sys.stderr.write(f"unexpected unmatched orders:\n{error_path.read_text()}")
            return 1

        actual_path = workdir / OUTPUT
        if not actual_path.exists():
            sys.stderr.write(f"missing output file: {OUTPUT}\n")
            return 1

        expected = (EXPECTED / OUTPUT).read_text(encoding="utf-8").splitlines()
        actual = actual_path.read_text(encoding="utf-8").splitlines()
        if actual != expected:
            diff = difflib.unified_diff(expected, actual,
                                        fromfile="expected", tofile="actual",
                                        lineterm="")
            sys.stderr.write("\n".join(diff) + "\n")
            return 1
        print(f"golden OK: {OUTPUT}")

        status = check_gnucash(interpreter, workdir)
        if status != 0:
            return status

    status = check_gnucash_order_index()
    if status != 0:
        return status

    status = check_gnucash_book_only()
    if status != 0:
        return status
    return 0


if __name__ == "__main__":
    sys.exit(main())
