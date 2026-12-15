#!/usr/bin/env python3

"""Update descriptions on existing GnuCash transactions.

This module deliberately does not create transactions or touch splits.  The
only supported write is `transactions.description` for a transaction that was
already imported from Chase.
"""

import datetime
import difflib
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import emit
import match
import parse

ACCOUNT_NAME = 'Prime Visa 9999'
DESCRIPTION_COLUMN_LIMIT = 2048
AMAZON_DESCRIPTION_PATTERN = (
    r'^(AMZN|Amazon|Prime Video|AMAZON|Kindle|Audible)')
ORDER_ID_PATTERN = re.compile(r'[A-Z0-9]{3}-\d{7}-\d{7}', re.IGNORECASE)
LOCATOR_PATTERN = re.compile(r'\*([A-Z0-9]+)\b', re.IGNORECASE)


class GnuCashError(ValueError):
    """Raised when a GnuCash book cannot satisfy a request."""


def _account_names(conn):
    """Return the book's account names, sorted and deduplicated."""
    rows = conn.execute('SELECT name FROM accounts ORDER BY name')
    return list(dict.fromkeys(row[0] for row in rows))


def _amazon_description(description):
    """Return True when a GnuCash description still looks freshly imported."""
    return bool(re.search(AMAZON_DESCRIPTION_PATTERN, description or '', re.I))


def _generic_description(description):
    """Return True when it is safe to replace an imported Amazon description."""
    if not _amazon_description(description):
        return False
    lowered = (description or '').lower()
    if 'order number' in lowered:
        return False
    return ORDER_ID_PATTERN.search(description or '') is None


def _date_iso(mmddyyyy):
    """Convert MM/DD/YYYY from the Chase CSV to YYYY-MM-DD."""
    return datetime.datetime.strptime(mmddyyyy, '%m/%d/%Y').date().isoformat()


def _amount_cents(amount):
    """Convert a dollar string into integer cents without binary floats."""
    value = Decimal(str(amount).strip())
    return int((value * 100).quantize(
        Decimal('1'), rounding=ROUND_HALF_UP))


def _split_cents(value_num, value_denom):
    """Convert a GnuCash rational split value into integer cents."""
    value = Decimal(value_num) / Decimal(value_denom)
    return int((value * 100).quantize(
        Decimal('1'), rounding=ROUND_HALF_UP))


def _format_cents(cents):
    """Format integer cents as a dollar amount for diagnostics."""
    return f'{Decimal(cents) / Decimal(100):.2f}'


def account_guid(conn, account_name=ACCOUNT_NAME):
    """Return the GUID for a named GnuCash account.

    A miss lists close matches in the error and logs every account name at
    INFO (-v and above) so a stale default or config value can be corrected.
    """
    row = conn.execute(
        'SELECT guid FROM accounts WHERE name = ?', (account_name,)).fetchone()
    if row is not None:
        return row[0]

    names = _account_names(conn)
    suggestions = difflib.get_close_matches(
        account_name, names, n=5, cutoff=0.5)
    message = f'GnuCash account not found: {account_name}'
    if suggestions:
        message += f" (did you mean: {', '.join(suggestions)}?)"
    logging.info('GnuCash accounts in this book (%d):\n  %s',
                 len(names), '\n  '.join(names) if names else '(none)')
    raise GnuCashError(message)


def build_index(conn, guid):
    """Build order, locator, and post-date+amount indexes for one account.

    Enriched descriptions keep their order ID but lose the Amazon locator, so
    the order index is what makes a second run idempotent when two charges
    share a post date and amount.
    """
    orders = {}
    locators = {}
    date_amounts = {}
    rows = conn.execute(
        '''
        SELECT DISTINCT t.guid, t.description, t.post_date,
                        s.value_num, s.value_denom
          FROM transactions t
          JOIN splits s ON s.tx_guid = t.guid
         WHERE s.account_guid = ?
        ''',
        (guid,)).fetchall()
    for row in rows:
        description = row[1] or ''
        if not _amazon_description(description):
            continue
        candidate = {
            'guid': row[0],
            'description': description,
            'post_date': row[2],
            'cents': abs(_split_cents(row[3], row[4])),
        }
        order_match = ORDER_ID_PATTERN.search(description)
        if order_match:
            orders.setdefault(order_match.group(0).upper(), []).append(candidate)
        locator_match = LOCATOR_PATTERN.search(description)
        if locator_match:
            key = locator_match.group(1).upper()
            locators.setdefault(key, []).append(candidate)
        key = (str(row[2])[:10], candidate['cents'])
        date_amounts.setdefault(key, []).append(candidate)
    return orders, locators, date_amounts


def find_targets(conn, guid, start_date, end_date):
    """Return Amazon charges that still need an order description.

    A target is an Amazon-pattern *charge* inside [start_date, end_date] whose
    description does not already contain an order ID. Credit-card registers
    record a charge as a negative split, so positive splits (payments and
    refunds) are skipped: they have no Amazon order to describe. Transactions
    outside the range and already-enriched transactions are never touched.
    """
    start = start_date.isoformat()
    end = end_date.isoformat()
    rows = conn.execute(
        '''
        SELECT DISTINCT t.guid, t.description, t.post_date,
                        s.value_num, s.value_denom
          FROM transactions t
          JOIN splits s ON s.tx_guid = t.guid
         WHERE s.account_guid = ?
        ''',
        (guid,)).fetchall()

    targets = []
    for row in rows:
        description = row[1] or ''
        if not _amazon_description(description):
            continue
        if ORDER_ID_PATTERN.search(description):
            continue
        post_date = str(row[2] or '')[:10]
        if not post_date or post_date < start or post_date > end:
            continue
        cents = _split_cents(row[3], row[4])
        if cents >= 0:
            logging.info(
                'Skipping GnuCash credit %s %s: %r (a payment or refund has '
                'no Amazon order)', post_date, _format_cents(abs(cents)),
                description)
            continue
        targets.append({
            'guid': row[0],
            'description': description,
            'post_date': post_date,
            'cents': abs(cents),
        })
        logging.info('Unenriched GnuCash charge %s %s: %r (guid %s)',
                     post_date, _format_cents(abs(cents)), description, row[0])
    return targets


def find_book_targets(book_path, account_name=ACCOUNT_NAME, start_date=None,
                      end_date=None):
    """Open a book read-only and return its unenriched Amazon charges."""
    conn = _connect(book_path, dry_run=True)
    try:
        guid = account_guid(conn, account_name)
        return find_targets(conn, guid, start_date, end_date)
    finally:
        conn.close()


def _candidate_rows(index, record, transact, chase_problem=None):
    """Return (candidate, match_method) for one statement record."""
    order_ids, locators, date_amounts = index
    amount = _amount_cents(record['withdrawal'])
    amount_text = _format_cents(amount)
    locator = record.get('locator')
    order_id = record.get('order_number')

    if order_id:
        rows = [row for row in order_ids.get(order_id.upper(), [])
                if row['cents'] == amount]
        if len(rows) == 1:
            return rows[0], f'order {order_id}'
        if len(rows) > 1:
            return None, f'ambiguous order {order_id} ({len(rows)} matches)'

    if locator:
        rows = [row for row in locators.get(locator.upper(), [])
                if row['cents'] == amount]
        if len(rows) == 1:
            return rows[0], f'locator {locator}'
        if len(rows) > 1:
            return None, f'ambiguous locator {locator} ({len(rows)} matches)'

    if transact and transact.get('Post Date'):
        post_date = _date_iso(transact['Post Date'])
        rows = [row for row in date_amounts.get((post_date, amount), [])
                if _amazon_description(row['description'])]
        if len(rows) == 1:
            return rows[0], f'post date {post_date} + amount {amount_text}'
        if len(rows) > 1:
            return None, (f'ambiguous post date {post_date} + amount '
                          f'{amount_text} ({len(rows)} matches)')

    if chase_problem:
        return None, chase_problem

    reason = (f'locator {locator} and amount {amount_text}' if locator
              else f'amount {amount_text}')
    return None, f'no GnuCash transaction matched {reason}'


def build_description(record, transact, orders, order_items):
    """Use the CSV Description field as the new GnuCash Description."""
    return emit.build_row(record, transact, orders, order_items)['Description']


def backup_book(book_path):
    """Create a timestamped backup beside the book and return its path."""
    source = Path(book_path)
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    backup = source.with_name(
        f'{source.stem}-backup-{stamp}{source.suffix}')
    shutil.copy2(source, backup)
    return str(backup)


def _stage_book(book_path):
    """Copy the book to a local temp file for reliable SQLite commits."""
    fd, staged_path = tempfile.mkstemp(prefix='asgen-gnucash-', suffix='.gnucash')
    os.close(fd)
    shutil.copy2(book_path, staged_path)
    return staged_path


def _connect(book_path, dry_run):
    """Open the book read-only for dry runs, read/write otherwise."""
    if dry_run:
        uri = Path(book_path).resolve().as_uri() + '?mode=ro'
        return sqlite3.connect(uri, uri=True, timeout=30)
    return sqlite3.connect(book_path, timeout=30)


def _write_report(base_name, plans, errors, dry_run):
    """Write a readable report of every planned or applied change."""
    report_path = f'{base_name}-gnucash-description-updates.txt'
    mode = 'Dry run' if dry_run else 'Updated'
    updates = [plan for plan in plans if plan[0] == 'update']
    with open(report_path, 'w', encoding='utf-8') as report:
        report.write(f'{mode} {len(updates)} GnuCash transaction description(s)\n\n')
        for action, guid, description, detail in plans:
            report.write(f'{action}: {guid} [{detail}]\n')
            report.write(f'  {description}\n')
        if errors:
            report.write(f'\n{len(errors)} problem(s)\n\n')
            for error in errors:
                report.write(f'{error}\n')
    logging.info('GnuCash update report: %s', report_path)
    return report_path


def _report_base(book_path, output_dir=None):
    source = Path(book_path)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)
        return os.path.join(output_dir, source.stem)
    return str(source.with_suffix(''))


def enrich_book(book_path, matches, orders, order_items,
                account_name=ACCOUNT_NAME, dry_run=False, output_dir=None,
                errors=None):
    """Apply Amazon transaction matches to unenriched GnuCash descriptions.

    Only `transactions.description` is written, and only for matches the
    caller already resolved. Already-enriched descriptions are reported as
    conflicts and left alone.
    """
    staged = None
    work_path = book_path
    if not dry_run:
        backup = backup_book(book_path)
        logging.info('GnuCash backup created: %s', backup)
        staged = _stage_book(book_path)
        work_path = staged

    conn = _connect(work_path, dry_run)
    success = False
    total_updates = 0
    try:
        account_guid(conn, account_name)
        plans = []
        problems = list(errors or [])
        if not dry_run:
            conn.execute('BEGIN IMMEDIATE')

        for found in matches:
            order_id = found['order_number']
            detail = f'order {order_id}, {found["detail"]}'
            row = conn.execute(
                'SELECT description FROM transactions WHERE guid = ?',
                (found['guid'],)).fetchone()
            if row is None:
                problems.append(
                    f'GnuCash transaction disappeared: {found["guid"]} '
                    f'[{detail}]')
                continue

            current = row[0] or ''
            if order_id not in orders:
                problems.append(
                    f'No order items fetched for {order_id} '
                    f'(GnuCash {found["guid"]})')
                continue
            description = emit.order_description(
                order_id, orders, order_items)[:DESCRIPTION_COLUMN_LIMIT]

            if current == description:
                plans.append(('unchanged', found['guid'], description, detail))
            elif _generic_description(current):
                plans.append(('update', found['guid'], description, detail))
            else:
                message = (f'Description conflict: {found["guid"]} currently '
                           f'{current!r}; refusing to overwrite')
                logging.warning(message)
                sys.stderr.write(f'Error - {message}\n')
                problems.append(message)

        _write_report(_report_base(book_path, output_dir), plans, problems,
                      dry_run)

        if not dry_run:
            updates = [plan for plan in plans if plan[0] == 'update']
            for _, tx_guid, description, _ in updates:
                cursor = conn.execute(
                    'UPDATE transactions SET description = ? WHERE guid = ?',
                    (description, tx_guid))
                if cursor.rowcount != 1:
                    raise RuntimeError(
                        f'failed to update transaction {tx_guid}')
            total_updates = len(updates)
            logging.info('Staged %d GnuCash description(s)', total_updates)
            conn.commit()

        success = True
    except Exception:
        if not dry_run:
            conn.rollback()
        raise
    finally:
        conn.close()
        if staged is not None:
            if success and total_updates:
                shutil.copy2(staged, book_path)
                logging.info('Copied %d GnuCash description update(s) into %s',
                             total_updates, book_path)
            os.unlink(staged)


def enrich_statements(statement_files, orders, order_items, locators,
                      date_amounts, book_path, account_name=ACCOUNT_NAME,
                      dry_run=False):
    """Update existing GnuCash transaction descriptions from statement rows."""
    staged = None
    work_path = book_path
    if not dry_run:
        backup = backup_book(book_path)
        logging.info('GnuCash backup created: %s', backup)
        staged = _stage_book(book_path)
        work_path = staged

    conn = _connect(work_path, dry_run)
    success = False
    total_updates = 0
    try:
        guid = account_guid(conn, account_name)
        index = build_index(conn, guid)
        planned_updates = {}
        if not dry_run:
            conn.execute('BEGIN IMMEDIATE')

        for text_path, base_name in statement_files:
            logging.debug('reading %s for GnuCash description updates', text_path)
            with open(text_path, encoding='utf-8') as f:
                content = f.read()

            plans = []
            errors = []
            for record in parse.parse_statement(content):
                transact, chase_problem = match.find_transaction(
                    record, locators, date_amounts)
                candidate, detail = _candidate_rows(
                    index, record, transact, chase_problem)
                if candidate is None:
                    message = (f'No GnuCash match: order {record["order_number"]}, '
                               f'{detail}')
                    logging.warning(message)
                    sys.stderr.write(f'Error - {message}\n')
                    errors.append(message)
                    continue

                description = build_description(
                    record, transact, orders, order_items)[:DESCRIPTION_COLUMN_LIMIT]
                tx_guid = candidate['guid']
                current = candidate['description']
                prior = planned_updates.get(tx_guid)
                if prior is not None:
                    if prior == description:
                        continue
                    message = (f'Conflicting updates planned for {tx_guid}: '
                               f'{prior!r} and {description!r}')
                    logging.warning(message)
                    sys.stderr.write(f'Error - {message}\n')
                    errors.append(message)
                    continue

                if current == description:
                    action = 'unchanged'
                elif _generic_description(current):
                    action = 'update'
                else:
                    message = (f'Description conflict: {tx_guid} currently '
                               f'{current!r}; refusing to overwrite')
                    logging.warning(message)
                    sys.stderr.write(f'Error - {message}\n')
                    errors.append(message)
                    continue

                planned_updates[tx_guid] = description
                plans.append((action, tx_guid, description, detail))

            _write_report(base_name, plans, errors, dry_run)

            if not dry_run:
                updates = [plan for plan in plans if plan[0] == 'update']
                if updates:
                    for _, tx_guid, description, _ in updates:
                        cursor = conn.execute(
                            'UPDATE transactions SET description = ? WHERE guid = ?',
                            (description, tx_guid))
                        if cursor.rowcount != 1:
                            raise RuntimeError(
                                f'failed to update transaction {tx_guid}')
                    total_updates += len(updates)
                    logging.info('Staged %d GnuCash description(s)', len(updates))
                conn.commit()

        success = True
    except Exception:
        if not dry_run:
            conn.rollback()
        raise
    finally:
        conn.close()
        if staged is not None:
            if success and total_updates:
                shutil.copy2(staged, book_path)
                logging.info('Copied %d GnuCash description update(s) into %s',
                             total_updates, book_path)
            os.unlink(staged)
