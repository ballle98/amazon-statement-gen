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

    def __init__(self, amazon_session):
        self.amazon_session = amazon_session
        self.calls = []
        FakeAmazonOrders.instances.append(self)

    def get_orders(self, year=None, full_details=False, time_filter=None):
        key = year if year is not None else time_filter
        self.calls.append((key, full_details))
        errors = FakeAmazonOrders.errors.get(key, [])
        if errors:
            raise errors.pop(0)
        return FakeAmazonOrders.responses.get(key, [])


def reset_amazon_fakes():
    FakeAmazonSession.instances.clear()
    FakeAmazonSession.login_error = None
    FakeAmazonOrders.instances.clear()
    FakeAmazonOrders.responses = {}
    FakeAmazonOrders.errors = {}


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


def run(command, workdir):
    result = subprocess.run(command, cwd=workdir, capture_output=True, text=True)
    if result.returncode != 0:
        sys.stderr.write(f"command failed: {' '.join(command)}\n")
        sys.stderr.write(result.stdout)
        sys.stderr.write(result.stderr)
        return None
    return result


def create_gnucash_book(path):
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
    for index, (guid, post_date, description, cents) in enumerate(TRANSACTIONS):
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

    if run(base + ["--dry-run"] + inputs, workdir) is None:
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

    if run(base + inputs, workdir) is None:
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

    if run(base + inputs, workdir) is None:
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
        result = run(command, workdir)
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
