#!/usr/bin/env python
# encoding: utf-8
'''
asgen -- Amazon Statement Generator

asgen statements from a Amazon Prime Visa card and combines them with order
history from Amazon

Download Xpdf command line tools from https://www.xpdfreader.com/download.html

Amazon retired Order History Tool in March 2023, Now use Amazon Order History
Reporter Chrome plugin
https://chrome.google.com/webstore/detail/amazon-order-history-repo/mgkilgclilajckgnedgjgnfdokkgnibi

@author:     lee Ballard

@copyright:  2016. All rights reserved.

@license:    license

@contact:    ballle98@gmail.com
@deffield    updated: Updated
'''

import argparse
import calendar
import datetime
import importlib.util
import logging
import os
import re
import sys
import tomllib

from collections import defaultdict
from dataclasses import dataclass

from amazonorders.exception import (
    AmazonOrdersAuthRedirectError,
    AmazonOrdersError,
)
from amazonorders.orders import AmazonOrders
from amazonorders.session import AmazonSession
from amazonorders.transactions import AmazonTransactions

import emit
import gnucash
import match
import parse


ACCOUNT_NAME_RE = re.compile(r'^[a-z0-9_-]+$')
CREDENTIAL_ENV_RE = re.compile(
    r'^AMAZON_(USERNAME|PASSWORD|OTP_SECRET_KEY|ACCOUNT)(?:_(\d+))?$')


class ConfigError(ValueError):
    """Raised when the asgen TOML config is invalid."""


class CredentialError(ConfigError):
    """Raised when Amazon credentials cannot be normalized."""


@dataclass(frozen=True)
class AmazonCredentials:
    username: str
    password: str
    otp_secret_key: str | None
    account: str


def _account_name(value, label):
    account = (value or '').strip().lower()
    if not account:
        raise CredentialError(f'{label} requires an Amazon account name')
    if not ACCOUNT_NAME_RE.fullmatch(account):
        raise CredentialError(
            f'Amazon account name {account!r} must contain only lowercase '
            "letters, digits, '-' and '_'")
    return account


def _credential_environment(environ):
    legacy = {}
    indexed = defaultdict(dict)

    for key, value in environ.items():
        match = CREDENTIAL_ENV_RE.match(key)
        if not match:
            continue

        field, suffix = match.groups()
        if suffix is None:
            legacy[field] = value
            continue

        index = int(suffix)
        if index < 1 or str(index) != suffix:
            raise CredentialError(
                f'{key} must use a positive, canonical suffix such as _1')
        indexed[index][field] = value

    return legacy, dict(indexed)


def _ensure_unique_accounts(credentials):
    seen = set()
    for credential in credentials:
        if credential.account in seen:
            raise CredentialError(
                f'duplicate Amazon account name {credential.account!r}')
        seen.add(credential.account)


def default_config_path(environ=None):
    """Return the per-user asgen config file, honoring XDG/APPDATA."""
    environ = os.environ if environ is None else environ
    if os.name == 'nt':
        base = environ.get('APPDATA') or os.path.expanduser('~')
    else:
        base = (environ.get('XDG_CONFIG_HOME')
                or os.path.expanduser('~/.config'))
    return os.path.join(base, 'asgen', 'config.toml')


def config_path(args, environ=None):
    """Return the config file selected by the CLI, environment, or default."""
    environ = os.environ if environ is None else environ
    return (getattr(args, 'config', None) or environ.get('ASGEN_CONFIG')
            or default_config_path(environ))


@dataclass(frozen=True)
class GnuCashDefaults:
    """GnuCash options read from the [gnucash] config table."""

    book: str | None = None
    account: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    output_dir: str | None = None


GNUCASH_CONFIG_KEYS = (
    'book', 'account', 'start_date', 'end_date', 'output_dir')


def _config_string_value(section, path, key, expand=False):
    """Return one validated string from the [gnucash] table."""
    value = section.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(
            f'{path}: [gnucash].{key} must be a non-empty string')
    value = value.strip()
    return os.path.expanduser(value) if expand else value


def _config_date_value(section, path, key):
    """Return one ISO date from the [gnucash] table."""
    value = _config_string_value(section, path, key)
    if value is None:
        return None
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        raise ConfigError(
            f'{path}: [gnucash].{key} must be YYYY-MM-DD') from None
    return value


def load_gnucash_config(path):
    """Read and validate the optional [gnucash] config table."""
    if not path or not os.path.exists(path):
        return GnuCashDefaults()
    try:
        with open(path, 'rb') as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f'cannot read config {path}: {exc}') from None

    section = data.get('gnucash')
    if section is None:
        return GnuCashDefaults()
    if not isinstance(section, dict):
        raise ConfigError(f'{path}: "gnucash" must be a table')

    unknown = sorted(set(section) - set(GNUCASH_CONFIG_KEYS))
    if unknown:
        raise ConfigError(
            f'{path}: unknown [gnucash] option(s): {", ".join(unknown)}')

    return GnuCashDefaults(
        book=_config_string_value(section, path, 'book', expand=True),
        account=_config_string_value(section, path, 'account'),
        start_date=_config_date_value(section, path, 'start_date'),
        end_date=_config_date_value(section, path, 'end_date'),
        output_dir=_config_string_value(
            section, path, 'output_dir', expand=True),
    )


def apply_gnucash_defaults(args, defaults):
    """Fill unset GnuCash CLI options from the [gnucash] config table."""
    if not args.gnucash_book and defaults.book:
        args.gnucash_book = defaults.book
    if not args.gnucash_account and defaults.account:
        args.gnucash_account = defaults.account
    if not args.output_dir and defaults.output_dir:
        args.output_dir = defaults.output_dir
    if not args.start_date and defaults.start_date:
        args.start_date = defaults.start_date
    if not args.end_date and defaults.end_date:
        args.end_date = defaults.end_date
    if not args.gnucash_account:
        args.gnucash_account = gnucash.ACCOUNT_NAME


def _normalize_config_credentials(path):
    """Read [amazon.<name>] credential tables from a TOML config."""
    if not path or not os.path.exists(path):
        return []

    try:
        with open(path, 'rb') as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise CredentialError(
            f'cannot read config {path}: {exc}') from None

    amazon = data.get('amazon') or {}
    if not isinstance(amazon, dict):
        raise CredentialError(f'{path}: "amazon" must be a table of accounts')
    if not amazon:
        return []

    credentials = []
    for name, values in amazon.items():
        table = f'amazon.{name}'
        if not isinstance(values, dict):
            raise CredentialError(f'{path}: [{table}] must be a table')
        username = values.get('username') or ''
        if not isinstance(username, str) or not username.strip():
            raise CredentialError(f'{path}: [{table}] needs a username')
        username = username.strip()
        password = values.get('password') or ''
        if not isinstance(password, str):
            raise CredentialError(f'{path}: [{table}].password must be text')
        otp_secret = values.get('otp_secret_key') or ''
        if not isinstance(otp_secret, str):
            raise CredentialError(
                f'{path}: [{table}].otp_secret_key must be text')
        if not password:
            logging.warning(
                'Amazon account %s has no password in %s; only a persisted '
                'session can sign in', name, path)
        credentials.append(AmazonCredentials(
            username=username,
            password=password,
            otp_secret_key=otp_secret.strip() or None,
            account=_account_name(values.get('account') or name, table),
        ))

    _ensure_unique_accounts(credentials)
    return credentials


def _normalize_cli_credentials(args):
    usernames = list(args.amazon_username or [])
    passwords = list(args.amazon_password or [])
    otp_secrets = list(args.amazon_otp_secret_key or [])
    accounts = list(args.amazon_account or [])

    if not usernames and not passwords:
        if otp_secrets or accounts:
            raise CredentialError(
                '--amazon-otp-secret-key and --amazon-account require '
                '--amazon-username and --amazon-password')
        return []

    if not usernames or not passwords:
        raise CredentialError(
            'both --amazon-username and --amazon-password are required')
    if len(usernames) != len(passwords):
        raise CredentialError(
            'number of --amazon-username and --amazon-password arguments '
            'must match')
    if otp_secrets and len(otp_secrets) != len(usernames):
        raise CredentialError(
            'number of --amazon-otp-secret-key and --amazon-username '
            'arguments must match')
    if accounts and len(accounts) != len(usernames):
        raise CredentialError(
            'number of --amazon-account and --amazon-username arguments '
            'must match')

    if len(usernames) > 1 and not accounts:
        raise CredentialError(
            '--amazon-account is required when multiple Amazon credential '
            'pairs are supplied')
    if not accounts:
        accounts = ['default']

    credentials = []
    for index, (username, password, account) in enumerate(
            zip(usernames, passwords, accounts), start=1):
        username = (username or '').strip()
        password = password or ''
        if not username or not password:
            raise CredentialError(
                f'Amazon credential pair {index} needs a non-empty username '
                'and password')

        otp_secret = (otp_secrets[index - 1].strip()
                      if otp_secrets and otp_secrets[index - 1] else None)
        credentials.append(AmazonCredentials(
            username=username,
            password=password,
            otp_secret_key=otp_secret or None,
            account=_account_name(account, f'Amazon credential pair {index}'),
        ))

    _ensure_unique_accounts(credentials)
    return credentials


def _normalize_environment_credentials(legacy, indexed):
    if legacy and indexed:
        raise CredentialError(
            'use either unsuffixed AMAZON_* credentials or suffixed '
            'AMAZON_*_N credentials, not both')

    if indexed:
        indices = sorted(indexed)
        expected = list(range(1, len(indices) + 1))
        if indices != expected:
            missing = sorted(set(expected) - set(indices))
            suffixes = ', '.join(f'_{index}' for index in missing)
            raise CredentialError(
                'suffixed AMAZON_* credentials must be contiguous from _1; '
                f'missing {suffixes}')

        multiple = len(indices) > 1
        credentials = []
        for index in indices:
            values = indexed[index]
            username = (values.get('USERNAME') or '').strip()
            password = values.get('PASSWORD') or ''
            if not username or not password:
                raise CredentialError(
                    f'AMAZON_USERNAME_{index} and AMAZON_PASSWORD_{index} '
                    'must both be set')

            account = (values.get('ACCOUNT') or '').strip()
            if multiple and not account:
                raise CredentialError(
                    f'AMAZON_ACCOUNT_{index} is required when multiple '
                    'Amazon accounts are configured')
            otp_secret = (values.get('OTP_SECRET_KEY') or '').strip() or None
            credentials.append(AmazonCredentials(
                username=username,
                password=password,
                otp_secret_key=otp_secret,
                account=_account_name(
                    account or 'default', f'AMAZON_ACCOUNT_{index}'),
            ))

        _ensure_unique_accounts(credentials)
        return credentials

    if not legacy:
        return []

    username = (legacy.get('USERNAME') or '').strip()
    password = legacy.get('PASSWORD') or ''
    if not username or not password:
        raise CredentialError(
            'AMAZON_USERNAME and AMAZON_PASSWORD must both be set')

    return [AmazonCredentials(
        username=username,
        password=password,
        otp_secret_key=(legacy.get('OTP_SECRET_KEY') or '').strip() or None,
        account=_account_name(legacy.get('ACCOUNT') or 'default',
                              'AMAZON_ACCOUNT'),
    )]


def normalize_credentials(args, environ=None):
    """Return a normalized list of AmazonCredentials for this run."""
    environ = os.environ if environ is None else environ
    legacy, indexed = _credential_environment(environ)
    environment_present = bool(legacy or indexed)
    cli_present = any((
        args.amazon_username,
        args.amazon_password,
        args.amazon_otp_secret_key,
        args.amazon_account,
    ))

    if cli_present and environment_present:
        raise CredentialError(
            'Amazon credentials cannot be supplied both on the command line '
            'and through AMAZON_* environment variables')
    if cli_present:
        return _normalize_cli_credentials(args)
    if environment_present:
        return _normalize_environment_credentials(legacy, indexed)

    explicit = getattr(args, 'config', None) or environ.get('ASGEN_CONFIG')
    path = config_path(args, environ)
    credentials = _normalize_config_credentials(path)
    if explicit and not credentials and not os.path.exists(path):
        raise CredentialError(f'Amazon config not found: {path}')
    return credentials


AMAZON_LOOKBACK_DAYS = 30
AMAZON_RECENT_DAYS = 30
AMAZON_MONTHS_3_DAYS = 92


def default_start_date(today=None):
    """Return three calendar months before today, clamping short months."""
    today = today or datetime.date.today()
    month = today.month - 3
    year = today.year
    if month < 1:
        month += 12
        year -= 1
    last_day = calendar.monthrange(year, month)[1]
    return datetime.date(year, month, min(today.day, last_day))


def order_window(date_range, today=None):
    """Return the order-placed window to request from Amazon.

    A charge trails its shipment by a day or two, so look back a month before
    the statement's first transaction. Without a statement, default to the
    last three months.
    """
    today = today or datetime.date.today()
    if date_range:
        start, end = date_range
        return (start - datetime.timedelta(days=AMAZON_LOOKBACK_DAYS), end)
    return (today - datetime.timedelta(days=AMAZON_MONTHS_3_DAYS), today)


def fetch_specs(window, years, args, today=None):
    """Choose amazon-orders filters that cover the window.

    Amazon only exposes last-30-days, last-3-months, and per-year filters, so
    pick the smallest one that covers the window and trim locally.
    """
    if args.year:
        return [args.year]
    if window is None:
        return sorted(years)

    today = today or datetime.date.today()
    start, end = window
    if start >= today - datetime.timedelta(days=AMAZON_RECENT_DAYS):
        return ['last30']
    if start >= today - datetime.timedelta(days=AMAZON_MONTHS_3_DAYS):
        return ['months-3']
    return [f'year-{year}' for year in range(start.year, end.year + 1)]


def _spec_label(spec):
    return f'year {spec}' if isinstance(spec, int) else f'filter {spec}'


def _order_in_window(order, window):
    """Return True when an order was placed inside the requested window."""
    if window is None:
        return True
    placed = getattr(order, 'order_placed_date', None)
    if placed is None:
        return True
    if isinstance(placed, datetime.datetime):
        placed = placed.date()
    return window[0] <= placed <= window[1]


def _credentials_label(credentials):
    return f'account {credentials.account} ({credentials.username})'


BROWSER_AUTH_FORMS = (
    'amazonauth.contrib.browser.playwright.PlaywrightAcicForm',
    'amazonauth.contrib.browser.playwright.PlaywrightJSAuthForm',
    'amazonauth.contrib.browser.playwright.PlaywrightManualWafForm',
)


def browser_auth_forms():
    """Return the Playwright auth forms when the browser extra is installed.

    Amazon answers a plain HTTP sign-in with a JavaScript challenge that only a
    real browser can resolve. amazon-orders ships headless handlers for that
    page, plus a visible-window fallback for challenges a person has to solve,
    but leaves them opt-in. Register them here when Playwright is importable;
    without the extra the challenge still fails with the library's install hint.
    """
    try:
        available = importlib.util.find_spec('playwright') is not None
    except (ImportError, ValueError):
        available = False
    return list(BROWSER_AUTH_FORMS) if available else []


def _amazon_config(account):
    """Return the amazon-orders config for one account.

    A configured ``auth_forms_classes`` (config file or AMAZON_AUTH_FORMS_CLASSES)
    is left alone; otherwise the browser challenge forms are added.
    """
    config = AmazonSession.CONFIG_CLASS(data={'account': account})
    forms = browser_auth_forms()
    if forms and not getattr(config, 'auth_forms_classes', None):
        config.update_config('auth_forms_classes', forms, save=False)
        logging.info(
            'Browser support is installed; JavaScript sign-in challenges will '
            'be handled in a browser')
    return config


def _with_auth_retry(call, amazon_session, label, credentials):
    """Run a signed-in Amazon call, re-logging-in once when redirected."""
    try:
        return call()
    except AmazonOrdersAuthRedirectError:
        logging.warning(
            'Amazon session for %s needs a new sign-in; retrying %s once',
            _credentials_label(credentials), label)
        amazon_session.login()
        return call()


def _interactive():
    """Return True when a person can complete a browser sign-in here."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def _browser_login(amazon_session, credentials):
    """Open a visible browser window so a person can sign in, then persist it."""
    try:
        from amazonauth.contrib.browser.playwright import PlaywrightBrowserLogin
    except ImportError:
        return False

    logging.warning(
        'Opening a browser window to sign in to %s; finish the sign-in there',
        _credentials_label(credentials))
    try:
        PlaywrightBrowserLogin(amazon_session).login()
    except AmazonOrdersError as exc:
        logging.error('Browser sign-in failed for %s: %s',
                      _credentials_label(credentials), exc)
        return False
    logging.info('Browser sign-in succeeded for %s',
                 _credentials_label(credentials))
    return True


def _amazon_clients(credentials):
    """Sign in once and return (session, orders client, transactions client)."""
    config = _amazon_config(credentials.account)
    amazon_session = AmazonSession(
        credentials.username,
        credentials.password,
        config=config,
        otp_secret_key=credentials.otp_secret_key,
    )
    try:
        amazon_session.login()
    except AmazonOrdersError:
        if not _interactive() or not _browser_login(
                amazon_session, credentials):
            raise
    return (amazon_session, AmazonOrders(amazon_session),
            AmazonTransactions(amazon_session))


def _get_orders(amazon_orders, amazon_session, spec, credentials):
    kwargs = {'full_details': True}
    if isinstance(spec, int):
        kwargs['year'] = spec
    else:
        kwargs['time_filter'] = spec
    return _with_auth_retry(
        lambda: amazon_orders.get_orders(**kwargs), amazon_session,
        _spec_label(spec), credentials)


def _merge_order(order, orders, order_items, order_id=None, account=None):
    """Merge a fetched Amazon order into the description lookup tables.

    Returns False when the same order number arrives from a different Amazon
    account. The caller must then abort instead of mixing account data.
    """
    order_id = order_id or order.order_number
    existing = orders.get(order_id)
    if existing is not None:
        existing_account = existing.get('account')
        if (account is not None and existing_account is not None
                and existing_account != account):
            logging.error(
                'Amazon order %s was returned under accounts %s and %s; '
                'refusing to merge them', order_id, existing_account, account)
            return False
        return True

    item_titles = [item.title for item in order.items if item.title]
    orders[order_id] = {'items': ', '.join(item_titles), 'account': account}
    for item in order.items:
        order_items[order_id].append({
            'order id': order_id,
            'Title': item.title or '',
            'Quantity': str(item.quantity) if item.quantity else '1',
            'Item Total': f'${item.price:.2f}' if item.price else '$0.00',
            'Category': '',
        })
    return True


def _transaction_in_window(transaction, window):
    """Return True when an Amazon charge falls inside the requested window."""
    completed = getattr(transaction, 'completed_date', None)
    if isinstance(completed, datetime.datetime):
        completed = completed.date()
    if completed is None:
        return True
    return window[0] <= completed <= window[1]


def _transaction_days(window, today=None):
    """Number of transaction-history days needed to reach the window start."""
    today = today or datetime.date.today()
    days = (today - window[0]).days
    return max(days, AMAZON_LOOKBACK_DAYS)


def fetch_orders(years, args, orders, order_items, date_range=None):
    """Fetch Amazon order history into the orders and order_items collections."""
    try:
        credentials = normalize_credentials(args)
    except CredentialError as exc:
        sys.stderr.write(f'Error - {exc}\n')
        return False

    if not credentials:
        if getattr(args, 'gnucash_book', None):
            sys.stderr.write(
                'Error - no orders report found and no Amazon credentials '
                'provided; GnuCash mode needs Amazon order data\n')
            return False
        logging.warning(
            "No orders report found and no Amazon credentials provided. "
            "Use --amazon-username/--amazon-password, set AMAZON_* "
            "environment variables, or add accounts to %s.",
            config_path(args))
        return True

    if args.year:
        window = None
        specs = fetch_specs(None, years, args)
    elif date_range or not years:
        window = order_window(date_range)
        specs = fetch_specs(window, years, args)
        logging.info(
            'Fetching orders placed %s through %s', window[0], window[1])
    else:
        window = None
        specs = fetch_specs(None, years, args)
    if not specs:
        logging.warning("No year specified and no years found in statements")
        return True

    failed = False
    for credentials_item in credentials:
        try:
            amazon_session, amazon_orders, _ = _amazon_clients(credentials_item)
        except AmazonOrdersError as exc:
            failed = True
            logging.error(
                'Amazon sign-in failed for %s: %s',
                _credentials_label(credentials_item), exc)
            continue

        for spec in specs:
            logging.info(
                'Fetching orders from Amazon for %s %s',
                _credentials_label(credentials_item), _spec_label(spec))
            try:
                fetched_orders = _get_orders(
                    amazon_orders, amazon_session, spec, credentials_item)
            except AmazonOrdersError as exc:
                failed = True
                logging.error(
                    'Amazon order fetch failed for %s %s: %s',
                    _credentials_label(credentials_item),
                    _spec_label(spec), exc)
                continue

            kept_orders = [order for order in fetched_orders
                           if _order_in_window(order, window)]
            logging.info(
                'Successfully fetched %d orders for %s %s '
                '(%d inside the window)',
                len(fetched_orders), _credentials_label(credentials_item),
                _spec_label(spec), len(kept_orders))
            for order in kept_orders:
                if not _merge_order(order, orders, order_items,
                                    account=credentials_item.account):
                    failed = True

    return not failed


def fetch_book_matches(targets, credentials, start_date, end_date,
                       account_name, today=None):
    """Fetch Amazon transactions and order details for unenriched book rows.

    Returns (matches, orders, order_items, errors), or None when any requested
    account fails. Matching is cross-account, but each order is fetched from
    the account whose transaction supplied it.
    """
    window = (start_date - datetime.timedelta(days=AMAZON_LOOKBACK_DAYS),
              end_date)
    days = _transaction_days(window, today)
    sources = []
    failed = False
    for credentials_item in credentials:
        try:
            amazon_session, amazon_orders, transactions_client = \
                _amazon_clients(credentials_item)
        except AmazonOrdersError as exc:
            failed = True
            logging.error('Amazon sign-in failed for %s: %s',
                          _credentials_label(credentials_item), exc)
            continue

        try:
            fetched = _with_auth_retry(
                lambda: transactions_client.get_transactions(days=days),
                amazon_session, 'transaction history', credentials_item)
        except AmazonOrdersError as exc:
            failed = True
            logging.error('Amazon transaction fetch failed for %s: %s',
                          _credentials_label(credentials_item), exc)
            continue

        kept = [transaction for transaction in fetched
                if _transaction_in_window(transaction, window)]
        logging.info(
            'Fetched %d Amazon transactions for %s (%d inside the window)',
            len(fetched), _credentials_label(credentials_item), len(kept))
        for transaction in kept:
            logging.debug('Amazon transaction [%s] %s',
                          _credentials_label(credentials_item),
                          match.describe_transaction(transaction))
        sources.extend(
            (transaction, amazon_session, amazon_orders, credentials_item)
            for transaction in kept)

    if failed:
        return None

    suffix = match.card_last4(account_name)
    logging.info('Matching GnuCash charges against Amazon transactions for '
                 'card suffix %s', suffix or '(any)')
    matches, errors = match.match_book_targets(
        targets, [source[0] for source in sources], suffix)
    for message in errors:
        logging.info('GnuCash match: %s', message)
    logging.info('%d of %d GnuCash charge(s) matched to Amazon orders',
                 len(matches), len(targets))

    clients = {id(source[0]): source[1:] for source in sources}
    orders = defaultdict(dict)
    order_items = defaultdict(list)
    fetched_orders = {}
    for found in matches:
        order_id = found['order_number']
        amazon_session, amazon_orders, credentials_item = \
            clients[id(found['transaction'])]
        account = credentials_item.account
        previous = fetched_orders.get(order_id)
        if previous is not None:
            if previous != account:
                logging.error(
                    'Amazon order %s matched transactions from accounts %s '
                    'and %s; refusing to guess which account owns it',
                    order_id, previous, account)
                return None
            continue
        try:
            order = _with_auth_retry(
                lambda: amazon_orders.get_order(order_id), amazon_session,
                f'order {order_id}', credentials_item)
        except AmazonOrdersError as exc:
            logging.error(
                'Amazon order fetch failed for order %s via %s: %s',
                order_id, _credentials_label(credentials_item), exc)
            return None
        if not _merge_order(order, orders, order_items, order_id=order_id,
                            account=account):
            return None
        fetched_orders[order_id] = account

    return matches, orders, order_items, errors


def enrich_book_window(args, start_date, end_date):
    """Run GnuCash book-only enrichment for a date range."""
    targets = gnucash.find_book_targets(
        args.gnucash_book, args.gnucash_account, start_date, end_date)
    logging.info('%d Amazon charge(s) from %s through %s need a description',
                 len(targets), start_date, end_date)
    if not targets:
        gnucash.enrich_book(
            args.gnucash_book, [], {}, {}, args.gnucash_account,
            args.dry_run, args.output_dir)
        return True

    try:
        credentials = normalize_credentials(args)
    except CredentialError as exc:
        sys.stderr.write(f'Error - {exc}\n')
        return False

    if not credentials:
        sys.stderr.write(
            'Error - GnuCash book mode needs Amazon credentials; add accounts '
            f'to {config_path(args)} or pass --amazon-username and '
            '--amazon-password\n')
        return False

    result = fetch_book_matches(
        targets, credentials, start_date, end_date, args.gnucash_account)
    if result is None:
        return False

    matches, orders, order_items, errors = result
    gnucash.enrich_book(
        args.gnucash_book, matches, orders, order_items, args.gnucash_account,
        args.dry_run, args.output_dir, errors=errors)
    return True


def main():
    """
    The main function of the program. It takes command line arguments and processes them.

    Parameters:
        None

    Returns:
        None
    """
    if sys.version_info < (3, 12):
        sys.stderr.write("Error - Python 3.12 or newer is required\n")
        return 1

    parser = argparse.ArgumentParser(description='Amazon Statement Generator')
    parser.add_argument('--verbose', '-v', action='count')
    parser.add_argument('--amazon-username', '-u', action='append', default=[],
                        help='Amazon username (repeatable, or set AMAZON_USERNAME '
                             'env var; cannot be mixed with AMAZON_* credentials)')
    parser.add_argument('--amazon-password', '-p', action='append', default=[],
                        help='Amazon password (repeatable, or set AMAZON_PASSWORD '
                             'env var; cannot be mixed with AMAZON_* credentials)')
    parser.add_argument('--amazon-otp-secret-key', action='append', default=[],
                        metavar='SECRET',
                        help='Amazon TOTP secret (repeatable, paired with usernames)')
    parser.add_argument('--amazon-account', action='append', default=[],
                        metavar='NAME',
                        help='Persisted Amazon session name (repeatable; required '
                             'when using multiple accounts)')
    parser.add_argument('--config', metavar='FILE',
                        default=None,
                        help='TOML file with [amazon.<name>] credentials and '
                             '[gnucash] settings (default: %s; or set '
                             'ASGEN_CONFIG)' % default_config_path())
    parser.add_argument('--year', '-y', type=int, default=None,
                        help='Year to fetch Amazon order history for '
                             '(default: derived from the statement dates)')
    parser.add_argument('--start-date', metavar='YYYY-MM-DD',
                        help='First GnuCash post date to enrich in book-only '
                             'mode (default: 3 months before today)')
    parser.add_argument('--end-date', metavar='YYYY-MM-DD',
                        help='Last GnuCash post date to enrich in book-only '
                             'mode (default: today)')
    parser.add_argument('--statement-text', action='append', default=[], metavar='FILE',
                        help='Already-extracted statement text (repeatable); '
                             'skips pdftotext')
    parser.add_argument('--output-dir', metavar='DIR',
                        help='Write generated CSV, error, and report files here')
    parser.add_argument('--gnucash-book', metavar='FILE',
                        help='Update descriptions in this GnuCash SQLite book '
                             '(default: [gnucash].book)')
    parser.add_argument('--gnucash-account', default=None,
                        metavar='NAME',
                        help='GnuCash account to search (default: %s, or '
                             '[gnucash].account)' % gnucash.ACCOUNT_NAME)
    parser.add_argument('--dry-run', action='store_true',
                        help='With --gnucash-book, report changes without writing')
    parser.add_argument('--csv', action='store_true',
                        help='In GnuCash mode, also write legacy CSV output')
    parser.add_argument('filenames', nargs='*')

    args = parser.parse_args()

    path = config_path(args)
    explicit_config = args.config or os.environ.get('ASGEN_CONFIG')
    try:
        gnucash_defaults = load_gnucash_config(path)
    except ConfigError as exc:
        sys.stderr.write(f'Error - {exc}\n')
        return 1
    if explicit_config and not os.path.exists(path):
        sys.stderr.write(f'Error - config not found: {path}\n')
        return 1
    apply_gnucash_defaults(args, gnucash_defaults)

    if args.gnucash_book and not os.path.exists(args.gnucash_book):
        sys.stderr.write(f'Error - GnuCash book not found: '
                         f'{args.gnucash_book}\n')
        return 1
    if args.dry_run and not args.gnucash_book:
        parser.error('--dry-run requires --gnucash-book')
    if (args.start_date or args.end_date) and not args.gnucash_book:
        parser.error('--start-date and --end-date require --gnucash-book')

    start_date = end_date = None
    if args.start_date or args.end_date:
        try:
            start_date = (datetime.date.fromisoformat(args.start_date)
                          if args.start_date else default_start_date())
            end_date = (datetime.date.fromisoformat(args.end_date)
                        if args.end_date else datetime.date.today())
        except ValueError:
            parser.error('--start-date and --end-date must be YYYY-MM-DD')
        if start_date > end_date:
            parser.error('--start-date must be on or before --end-date')

    if args.verbose:
        if args.verbose == 1:
            logging.basicConfig(level=logging.INFO)
        elif args.verbose > 1:
            logging.basicConfig(level=logging.DEBUG)

        logging.info("verbosity level = %d", args.verbose)

    try:
        statement_files = parse.collect_statement_files(
            args.filenames, args.statement_text, args.output_dir)
    except parse.PdfExtractionError as exc:
        sys.stderr.write(f'Error - {exc}\n')
        return 1

    if args.gnucash_book and not statement_files:
        if args.year:
            parser.error('--year cannot be used with GnuCash book-only mode; '
                         'use --start-date and --end-date')
        if start_date is None:
            start_date = default_start_date()
            end_date = datetime.date.today()
        if args.filenames:
            logging.warning(
                'GnuCash book-only mode ignores file inputs: %s',
                ' '.join(args.filenames))
        if args.csv:
            logging.warning('--csv has no effect in GnuCash book-only mode')
        try:
            if not enrich_book_window(args, start_date, end_date):
                return 1
        except gnucash.GnuCashError as exc:
            sys.stderr.write(f'Error - {exc}\n')
            return 1
        return 0

    if not statement_files:
        sys.stderr.write(
            'Error - no statement files were found; pass a statement PDF or '
            '--statement-text, or set [gnucash].book for book-only mode\n')
        return 1

    orders, order_items, has_orders_report, chase_transactions = parse.load_csvs(
        args.filenames)
    years = parse.statement_years(statement_files)
    try:
        date_range = parse.statement_date_range(statement_files)
    except parse.StatementParseError as exc:
        sys.stderr.write(f'Error - {exc}\n')
        return 1

    if not has_orders_report:
        if not fetch_orders(
                years, args, orders, order_items, date_range=date_range):
            return 1

    locators, date_amounts = match.build_indexes(chase_transactions)

    if args.gnucash_book:
        try:
            gnucash.enrich_statements(
                statement_files, orders, order_items, locators, date_amounts,
                args.gnucash_book, args.gnucash_account, args.dry_run)
        except gnucash.GnuCashError as exc:
            sys.stderr.write(f'Error - {exc}\n')
            return 1
        if args.csv:
            emit.write_statements(
                statement_files, orders, order_items, locators, date_amounts)
    else:
        emit.write_statements(
            statement_files, orders, order_items, locators, date_amounts)
    return 0


if __name__ == "__main__":
    sys.exit(main())
