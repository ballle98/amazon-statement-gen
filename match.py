#!/usr/bin/env python3

"""Match parsed statement rows to Chase transactions and book rows to Amazon."""

import datetime
import logging
import re

from collections import defaultdict

AMAZON_TRANSACTION_PATTERN = r'^(AMZN|Amazon|Prime Video|AMAZON|Audible).*'
BOOK_DATE_TOLERANCE_DAYS = 2
AMAZON_CARD_PATTERN = re.compile(r'(\d{4})\s*$')


def build_indexes(chase_transactions):
    """Build the locator and date+amount lookup tables from Chase transactions."""
    locators = defaultdict()
    date_amounts = defaultdict()
    for transact in chase_transactions:
        if not re.search(AMAZON_TRANSACTION_PATTERN, transact['Description']):
            continue
        locator_match = re.search(
            rf'{AMAZON_TRANSACTION_PATTERN}\*(\w+)', transact['Description'])
        transact['Amount'] = str(-float(transact['Amount']))
        if locator_match:
            amzn_locator = locator_match.group(2)
            logging.info("amznLocator %s %s %s %s %s", amzn_locator,
                         transact['Transaction Date'], transact['Post Date'],
                         transact['Description'], transact['Amount'])
            locators[amzn_locator] = transact
        else:
            logging.info("date amount %s %s %s",
                         f"{transact['Transaction Date']} {transact['Amount']}",
                         transact['Post Date'], transact['Description'])
            date_amount = f"{transact['Transaction Date']} {transact['Amount']}"
            date_amounts[date_amount] = transact
    return locators, date_amounts


def find_transaction(record, locators, date_amounts):
    """Return the Chase transaction for a record, locator first.

    A record with a locator but no matching transaction is not retried by
    date and amount, matching the original CLI behavior.
    """
    if record['locator']:
        logging.info("amznLocator %s", record['locator'])
        return locators.get(record['locator'])
    date_amount = f"{record['transaction_date']} {record['withdrawal']}"
    return date_amounts.get(date_amount)


def card_last4(account_name):
    """Return the card suffix from an account name such as Prime Visa 9999."""
    match = AMAZON_CARD_PATTERN.search(account_name or '')
    return match.group(1) if match else None


def _transaction_date(transaction):
    completed = getattr(transaction, 'completed_date', None)
    if isinstance(completed, datetime.datetime):
        return completed.date()
    return completed


def _transaction_cents(transaction):
    total = getattr(transaction, 'grand_total', None)
    if total is None:
        return None
    return int(round(abs(float(total)) * 100))


def _usable_transaction(transaction, card_last4_value):
    """Return True when an Amazon charge can match the account's card."""
    if getattr(transaction, 'is_refund', False):
        return False
    if not getattr(transaction, 'order_number', None):
        return False
    if _transaction_date(transaction) is None:
        return False
    if _transaction_cents(transaction) is None:
        return False
    last4 = getattr(transaction, 'payment_method_last_4', None)
    if card_last4_value and last4 and str(last4) != str(card_last4_value):
        return False
    return True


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
    for transaction in transactions:
        if not _usable_transaction(transaction, card_last4_value):
            continue
        key = (_transaction_date(transaction), _transaction_cents(transaction))
        index[key].append(transaction)

    matches = []
    errors = []
    used = set()
    for target in targets:
        post_date = datetime.date.fromisoformat(target['post_date'])
        cents = target['cents']
        candidates = []
        for offset in range(0, BOOK_DATE_TOLERANCE_DAYS + 1):
            days = ([post_date] if offset == 0
                    else [post_date - datetime.timedelta(days=offset),
                          post_date + datetime.timedelta(days=offset)])
            for day in days:
                candidates.extend(
                    transaction for transaction in index.get((day, cents), [])
                    if id(transaction) not in used)
            if candidates:
                break

        amount = f'{cents / 100:.2f}'
        if not candidates:
            errors.append(
                f'No Amazon transaction matched charge {post_date} '
                f'{amount} (GnuCash {target["guid"]})')
            continue

        order_numbers = {transaction.order_number
                         for transaction in candidates}
        if len(order_numbers) > 1:
            errors.append(
                f'Ambiguous Amazon transactions for charge {post_date} '
                f'{amount}: {", ".join(sorted(order_numbers))} '
                f'(GnuCash {target["guid"]})')
            continue

        transaction = candidates[0]
        used.add(id(transaction))
        offset_days = (post_date - _transaction_date(transaction)).days
        detail = f'{_transaction_date(transaction)} + {amount}'
        if offset_days:
            detail += f' ({offset_days:+d}d)'
        matches.append({
            'guid': target['guid'],
            'order_number': transaction.order_number,
            'transaction': transaction,
            'detail': detail,
        })
    return matches, errors
