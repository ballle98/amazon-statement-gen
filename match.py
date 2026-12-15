#!/usr/bin/env python3

"""Match parsed statement rows to Chase transactions and book rows to Amazon."""

import datetime
import logging
import re

from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP

AMAZON_TRANSACTION_PATTERN = r'^(AMZN|Amazon|Prime Video|AMAZON|Audible).*'
BOOK_DATE_TOLERANCE_DAYS = 2
AMAZON_CARD_PATTERN = re.compile(r'(\d{4})\s*$')


def _chase_amount(amount):
    """Negate a Chase CSV amount and normalize it without binary floats."""
    value = Decimal(str(amount).strip())
    return str((-value).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def build_indexes(chase_transactions):
    """Build the locator and date+amount lookup tables from Chase transactions.

    Each key maps to a list so duplicate Chase rows stay visible; consumers
    must treat multiple candidates as ambiguous instead of silently choosing.
    """
    locators = defaultdict(list)
    date_amounts = defaultdict(list)
    for transact in chase_transactions:
        if not re.search(AMAZON_TRANSACTION_PATTERN, transact['Description']):
            continue
        locator_match = re.search(
            rf'{AMAZON_TRANSACTION_PATTERN}\*(\w+)', transact['Description'])
        transact['Amount'] = _chase_amount(transact['Amount'])
        if locator_match:
            amzn_locator = locator_match.group(2)
            logging.info("amznLocator %s %s %s %s %s", amzn_locator,
                         transact['Transaction Date'], transact['Post Date'],
                         transact['Description'], transact['Amount'])
            locators[amzn_locator].append(transact)
        else:
            logging.info("date amount %s %s %s",
                         f"{transact['Transaction Date']} {transact['Amount']}",
                         transact['Post Date'], transact['Description'])
            date_amount = f"{transact['Transaction Date']} {transact['Amount']}"
            date_amounts[date_amount].append(transact)
    return locators, date_amounts


def find_transaction(record, locators, date_amounts):
    """Return (transaction, problem) for a record, locator first.

    The problem string is set when more than one Chase row shares the lookup
    key; callers must report the ambiguity instead of choosing one. A missing
    match returns (None, None). A record with a locator but no matching
    transaction is not retried by date and amount, matching the original CLI
    behavior.
    """
    if record['locator']:
        key = record['locator']
        logging.info("amznLocator %s", key)
        candidates = locators.get(key, [])
        label = f'locator {key}'
    else:
        date_amount = f"{record['transaction_date']} {record['withdrawal']}"
        candidates = date_amounts.get(date_amount, [])
        label = f'transaction {date_amount}'

    if len(candidates) == 1:
        return candidates[0], None
    if len(candidates) > 1:
        return None, (f'ambiguous Chase transactions for {label} '
                      f'({len(candidates)} matches)')
    return None, None


def card_last4(account_name):
    """Return the card suffix from an account name such as Prime Visa 9999."""
    match = AMAZON_CARD_PATTERN.search(account_name or '')
    return match.group(1) if match else None


def _transaction_date(transaction):
    completed = getattr(transaction, 'completed_date', None)
    if isinstance(completed, datetime.datetime):
        return completed.date()
    return completed


def _cents(amount):
    """Convert a dollar amount into integer cents without binary floats."""
    value = Decimal(str(amount).strip())
    return int((value.copy_abs() * 100).quantize(
        Decimal('1'), rounding=ROUND_HALF_UP))


def _transaction_cents(transaction):
    total = getattr(transaction, 'grand_total', None)
    if total is None:
        return None
    return _cents(total)


def _transaction_rejection(transaction, card_last4_value):
    """Return why an Amazon charge cannot be used, or None when usable."""
    if getattr(transaction, 'is_refund', False):
        return 'refund'
    if not getattr(transaction, 'order_number', None):
        return 'missing order number'
    if _transaction_date(transaction) is None:
        return 'missing completed date'
    if _transaction_cents(transaction) is None:
        return 'missing total'
    last4 = getattr(transaction, 'payment_method_last_4', None)
    if card_last4_value:
        if last4 is None or not str(last4).strip():
            return 'missing card suffix'
        if str(last4) != str(card_last4_value):
            return 'different card suffix'
    return None


def _format_cents(cents):
    """Format integer cents as a dollar amount for diagnostics."""
    return f'{Decimal(cents) / Decimal(100):.2f}'


def describe_transaction(transaction):
    """Format an Amazon transaction for diagnostics."""
    date = _transaction_date(transaction)
    cents = _transaction_cents(transaction)
    amount = _format_cents(cents) if cents is not None else 'unknown amount'
    payment = getattr(transaction, 'payment_method', None)
    if not payment:
        last4 = getattr(transaction, 'payment_method_last_4', None)
        payment = f'card {last4}' if last4 else 'card none'
    order_number = getattr(transaction, 'order_number', None)
    label = (f'{date or "unknown date"} {amount}, payment {payment}, '
             f'order {order_number or "none"}')
    seller = getattr(transaction, 'seller', None)
    if seller:
        label += f', seller {seller}'
    return label


def _target_label(target, post_date, amount):
    """Describe a book charge for match diagnostics."""
    label = f'charge {post_date} {amount}'
    description = target.get('description')
    if description:
        label += f' ({description!r})'
    return label


def match_book_targets(targets, transactions, card_last4_value=None):
    """Match GnuCash Amazon charges to Amazon transaction history.

    A charge's post date can lag Amazon's completed date, so try the same day
    and then one or two days either side. Multiple candidates are accepted only
    when they share one order number (for example, identical multi-shipment
    charges); otherwise the row is ambiguous and is reported instead of guessed.

    Returns (matches, errors). Each match has guid, order_number, transaction,
    and detail. Errors are human-readable strings.
    """
    index = defaultdict(list)
    missing_card = defaultdict(list)
    rejected = defaultdict(int)
    for transaction in transactions:
        reason = _transaction_rejection(transaction, card_last4_value)
        if reason is not None:
            rejected[reason] += 1
            logging.debug('Ignoring Amazon transaction (%s): %s',
                          describe_transaction(transaction), reason)
        if reason == 'missing card suffix':
            key = (_transaction_date(transaction),
                   _transaction_cents(transaction))
            if key[0] is not None and key[1] is not None:
                missing_card[key].append(transaction)
            continue
        if reason is not None:
            continue
        key = (_transaction_date(transaction), _transaction_cents(transaction))
        index[key].append(transaction)

    if transactions:
        summary = ', '.join(f'{reason}: {count}'
                            for reason, count in sorted(rejected.items()))
        logging.debug(
            'Amazon transactions considered: %d; card suffix %s; ignored: %s',
            len(transactions), card_last4_value or 'any', summary or 'none')
    else:
        logging.debug('No Amazon transactions were available to match against')

    matches = []
    errors = []
    used = set()
    for target in targets:
        post_date = datetime.date.fromisoformat(target['post_date'])
        cents = target['cents']
        candidates = []
        missing_card_candidates = []
        for offset in range(0, BOOK_DATE_TOLERANCE_DAYS + 1):
            days = ([post_date] if offset == 0
                    else [post_date - datetime.timedelta(days=offset),
                          post_date + datetime.timedelta(days=offset)])
            for day in days:
                candidates.extend(
                    transaction for transaction in index.get((day, cents), [])
                    if id(transaction) not in used)
                missing_card_candidates.extend(
                    missing_card.get((day, cents), []))
            if candidates:
                break

        amount = _format_cents(cents)
        label = _target_label(target, post_date, amount)
        logging.debug('GnuCash charge %s %s (guid %s): %d candidate(s)',
                      post_date, amount, target['guid'], len(candidates))
        if not candidates:
            if missing_card_candidates:
                orders = ', '.join(sorted({
                    transaction.order_number
                    for transaction in missing_card_candidates}))
                logging.debug(
                    'Charge %s %s matched %d transaction(s) by date and '
                    'amount, but they carry no card suffix: %s',
                    post_date, amount, len(missing_card_candidates),
                    ', '.join(describe_transaction(transaction)
                              for transaction in missing_card_candidates))
                errors.append(
                    f'Amazon transaction {orders} omitted payment card '
                    f'suffix; refusing to match {label} '
                    f'(GnuCash {target["guid"]})')
            else:
                errors.append(
                    f'No Amazon transaction matched {label} '
                    f'(GnuCash {target["guid"]})')
            continue

        order_numbers = {transaction.order_number
                         for transaction in candidates}
        if len(order_numbers) > 1:
            details = '; '.join(describe_transaction(transaction)
                                for transaction in candidates)
            logging.debug(
                '%s matched %d Amazon transactions with different orders: %s',
                label, len(candidates), details)
            errors.append(
                f'Ambiguous Amazon transactions for {label}: {details} '
                f'(GnuCash {target["guid"]})')
            continue

        transaction = candidates[0]
        used.add(id(transaction))
        offset_days = (post_date - _transaction_date(transaction)).days
        detail = f'{_transaction_date(transaction)} + {amount}'
        if offset_days:
            detail += f' ({offset_days:+d}d)'
        logging.debug('Matched GnuCash charge %s %s to Amazon transaction (%s)',
                      post_date, amount, describe_transaction(transaction))
        matches.append({
            'guid': target['guid'],
            'order_number': transaction.order_number,
            'transaction': transaction,
            'detail': detail,
        })
    return matches, errors
