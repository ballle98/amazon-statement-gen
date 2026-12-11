#!/usr/bin/env python3

"""Input detection and statement parsing for asgen."""

import csv
import datetime
import glob
import logging
import os
import re
import subprocess
import sys

from collections import defaultdict

OPENING_CLOSING_PATTERN = r'^\s*Opening/Closing Date\s+(\d+)/\d+/(\d+) - \d+/\d+/(\d+)'
DATE_PATTERN = r'^\s*(\d\d)/(\d\d)\s+'
AMAZON_PATTERN = r'(AMZN|Amazon|Prime Video|AMAZON|Kindle|Audible).*'
DESCRIPT_PATTERN = rf'({AMAZON_PATTERN})\s+'
WITHDRAW_PATTERN = r'(-?\d*\.\d\d)'
ORDER_PATTERN = r'\s*Order Number\s+(\S+-\d+-\d+)'


class PdfExtractionError(RuntimeError):
    """Raised when pdftotext cannot convert a statement PDF."""


class StatementParseError(RuntimeError):
    """Raised when statement text is missing required structure."""


ORDERS_REQUIRED = ('order id', 'items')
ITEMS_REQUIRED = ('order id', 'Title', 'Quantity', 'Item Total', 'Category')
CHASE_REQUIRED = ('Transaction Date', 'Post Date', 'Description', 'Amount')


def _missing_columns(headers, required):
    """Return the required column names absent from a CSV header."""
    return [name for name in required if name not in headers]


def _extract_pdf_text(filename, text_path=None):
    """Convert a PDF to text and return the text path.

    Prefer pdftotext's -table mode for the Chase statement layout. Poppler 26
    removed -table, so fall back to -layout, which this parser also handles.
    """
    if text_path is None:
        text_path = f"{os.path.splitext(filename)[0]}.txt"
    failures = []
    for mode in ('-table', '-layout'):
        try:
            result = subprocess.run(
                ["pdftotext", mode, "-enc", "UTF-8", filename, text_path],
                check=False, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, text=True)
        except FileNotFoundError:
            raise PdfExtractionError(
                'pdftotext not found; install poppler-utils or Xpdf and put '
                'pdftotext on PATH') from None
        if result.returncode == 0 and os.path.exists(text_path):
            return text_path
        detail = (result.stderr or '').strip().splitlines()
        failures.append(
            f"{mode} exited {result.returncode}"
            + (f": {detail[-1]}" if detail else ''))
    raise PdfExtractionError(
        f"pdftotext could not read {filename} ({'; '.join(failures)})")


def collect_statement_files(filenames, statement_texts, output_dir=None):
    """Return (text filename, output basename) pairs for every statement.

    PDFs are converted with pdftotext; --statement-text files are used as-is.
    With output_dir, generated outputs and extracted text land there instead
    of beside the input statement.
    """
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)

    def output_base(path):
        base = os.path.splitext(path)[0]
        if output_dir:
            return os.path.join(output_dir, os.path.basename(base))
        return base

    statement_files = []
    for text_path in statement_texts:
        for filename in glob.glob(text_path):
            logging.info("statement text file specified: %s", filename)
            statement_files.append((filename, output_base(filename)))

    for pattern in filenames:
        for filename in glob.glob(pattern):
            logging.debug("file %s", filename)
            if os.path.splitext(filename)[1] == '.pdf':
                logging.info("file is pdf")
                generated = f"{os.path.splitext(filename)[0]}.txt"
                text_path = generated
                if output_dir:
                    text_path = os.path.join(
                        output_dir, os.path.basename(generated))
                text_path = _extract_pdf_text(filename, text_path)
                statement_files.append((text_path, output_base(filename)))
    return statement_files


def statement_date_range(statement_files):
    """Return the first and last transaction dates across the statements."""
    dates = []
    for text_path, _ in statement_files:
        try:
            with open(text_path, encoding='utf-8') as handle:
                records = parse_statement(handle.read())
        except OSError:
            continue
        for record in records:
            try:
                dates.append(datetime.datetime.strptime(
                    record['transaction_date'], '%m/%d/%Y').date())
            except ValueError:
                continue
    if not dates:
        return None
    return min(dates), max(dates)


def load_csvs(filenames):
    """Classify input CSVs by header and return their contents.

    Returns orders, order_items, has_orders_report, and raw Chase transactions.
    Building the transaction lookup indexes is the matcher's job.
    """
    orders = defaultdict()
    order_items = defaultdict(list)
    has_orders_report = False
    chase_transactions = []

    for pattern in filenames:
        for filename in glob.glob(pattern):
            if os.path.splitext(filename)[1] == '.pdf':
                continue
            with open(filename, 'r', encoding="utf-8-sig") as fd:
                file_buff = fd.read()
            reader = csv.DictReader(file_buff.splitlines())
            headers = reader.fieldnames or []
            if not headers:
                sys.stderr.write(f"Error - Empty CSV file {filename}\n")
                continue
            if 'payments' in headers:  # History Reporter plugin orders
                missing = _missing_columns(headers, ORDERS_REQUIRED)
                if missing:
                    sys.stderr.write(
                        f"Error - Invalid csv file {filename}: missing "
                        f"{', '.join(missing)}\n")
                    continue
                logging.info("file %s contains History Reporter orders", filename)
                has_orders_report = True
                for order in reader:
                    orders[order['order id']] = order
            elif 'item url' in headers:  # History Reporter plugin items
                missing = _missing_columns(headers, ITEMS_REQUIRED)
                if missing:
                    sys.stderr.write(
                        f"Error - Invalid csv file {filename}: missing "
                        f"{', '.join(missing)}\n")
                    continue
                logging.info("file %s contains History Reporter items", filename)
                has_orders_report = True
                for item in reader:
                    order_items[item['order id']].append(item)
            elif 'Post Date' in headers:  # Chase transactions .csv
                missing = _missing_columns(headers, CHASE_REQUIRED)
                if missing:
                    sys.stderr.write(
                        f"Error - Invalid csv file {filename}: missing "
                        f"{', '.join(missing)}\n")
                    continue
                logging.info("file %s contains credit card Transaction and Post Dates",
                             filename)
                chase_transactions.extend(reader)
            else:
                sys.stderr.write(
                    "Error - Invalid csv file " + filename + ".  Not items or shipments\n")
    return orders, order_items, has_orders_report, chase_transactions


def statement_years(statement_files):
    """Collect the years mentioned in each statement's Opening/Closing Date."""
    years = set()
    for pdf_text_file, _ in statement_files:
        try:
            with open(pdf_text_file, encoding="utf-8") as f:
                content = f.read()
                match = re.search(OPENING_CLOSING_PATTERN, content, re.M)
                if match:
                    years.add(int(f'20{match[2]}'))
                    years.add(int(f'20{match[3]}'))
        except FileNotFoundError:
            pass
    logging.info("Years found in statements: %s", sorted(years))
    return years


def parse_statement(content):
    """Extract order rows from already-read statement text.

    Each record has transaction_date, description, withdrawal, order_number,
    and locator keys. Field construction for output is the emitter's job.
    """
    orig_file_buff = content.replace('`', '')
    header_match = re.search(OPENING_CLOSING_PATTERN, orig_file_buff, re.M)
    if header_match is None:
        raise StatementParseError(
            "statement opening/closing date was not found")
    open_month = header_match[1]
    open_year = header_match[2]
    close_year = header_match[3]
    logging.debug("Opening/Closing %s %s %s", open_month, open_year, close_year)

    # Get rid of page breaks and other lines that carry no order data.
    file_buff = "\n".join(
        line for line in orig_file_buff.split('\n')
            if re.search(
                f'{DATE_PATTERN}{DESCRIPT_PATTERN}{WITHDRAW_PATTERN}|{ORDER_PATTERN}',
                line)
    )
    logging.debug(file_buff)

    records = []
    matches = re.findall(
        rf'{DATE_PATTERN}{DESCRIPT_PATTERN}{WITHDRAW_PATTERN}$\s+{ORDER_PATTERN}',
        file_buff, re.M)
    for match in matches:
        if match[0] == open_month:
            transaction_date = f'{match[0]}/{match[1]}/20{open_year}'
        else:
            transaction_date = f'{match[0]}/{match[1]}/20{close_year}'
        description = match[2]
        locator_match = re.search(rf'^{AMAZON_PATTERN}\*(\w+)', description)
        records.append({
            'transaction_date': transaction_date,
            'description': description,
            'withdrawal': match[4],
            'order_number': match[5],
            'locator': locator_match.group(2) if locator_match else None,
        })
    return records
