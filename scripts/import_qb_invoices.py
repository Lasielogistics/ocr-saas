#!/usr/bin/env python3
"""Import historical QuickBooks invoices.

Usage:
    python3 import_qb_invoices.py --csv invoices.csv [--dry-run] [--create-payments]

Expected CSV: a QuickBooks invoice list / transaction report export with
columns (matched flexibly, case-insensitive):
    Num / No. / Ref number          -> qb_invoice_num  (required, numeric)
    Date / Invoice date             -> issue_date      (MM/DD/YYYY or YYYY-MM-DD)
    Due date                        -> due_date
    Customer / Customer full name / Name -> client account (matched to import_qb_customers)
    Amount / Total                  -> one manual line item + subtotal
    Open balance / Balance          -> 0 => paid, else sent/overdue by due date

Rules:
- Keyed on qb_invoice_num: rows whose QB number already exists are skipped,
  so re-running is safe.
- Native numbering continues from get_next_invoice_number() (INV-20001+).
- --create-payments writes a synthetic payment covering (amount - open balance)
  for partially/fully paid invoices, dated at the issue date.
"""
import argparse
import csv
import os
import re
import sys
from datetime import datetime

import psycopg2

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://tms:tms_secret_password@192.168.50.100:5432/tms_main"
)
DEFAULT_TENANT_ID = os.getenv("DEFAULT_TENANT_ID", "00000000-0000-0000-0000-000000000001")

NUM_COLS = ["num", "no.", "no", "ref number", "ref no.", "invoice #", "invoice no"]
DATE_COLS = ["date", "invoice date", "txn date"]
DUE_COLS = ["due date"]
CUST_COLS = ["customer full name", "customer", "customer name", "name"]
AMOUNT_COLS = ["amount", "total", "total amount"]
BALANCE_COLS = ["open balance", "balance", "open_balance"]


def pick(row: dict, candidates: list[str]) -> str | None:
    for key in candidates:
        for col, val in row.items():
            if (col or "").strip().lower() == key and val and val.strip():
                return val.strip()
    return None


def parse_date(s: str | None) -> str | None:
    if not s:
        return None
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
        try:
            return datetime.strptime(s.strip(), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def parse_money(s: str | None) -> float | None:
    if s is None:
        return None
    s = s.replace("$", "").replace(",", "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", required=True)
    ap.add_argument("--tenant", default=DEFAULT_TENANT_ID)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--create-payments", action="store_true",
                    help="record synthetic payments for amounts already collected in QB")
    args = ap.parse_args()

    with open(args.csv, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        sys.exit("CSV has no data rows")

    conn = psycopg2.connect(DATABASE_URL)
    cur = conn.cursor()

    # customer name (lower) -> first account id
    cur.execute("""
        SELECT LOWER(c.name), LOWER(ca.account_name), ca.id
        FROM client_accounts ca JOIN clients c ON c.id = ca.client_id
        WHERE ca.tenant_id = %s
    """, (args.tenant,))
    account_by_name: dict[str, str] = {}
    for client_name, account_name, acct_id in cur.fetchall():
        account_by_name.setdefault(client_name, acct_id)
        account_by_name.setdefault(account_name, acct_id)
        account_by_name.setdefault(f"{client_name}:{account_name}", acct_id)

    today = datetime.now().strftime("%Y-%m-%d")
    created = skipped = 0
    unmatched: set[str] = set()

    for row in rows:
        qb_raw = pick(row, NUM_COLS)
        if not qb_raw:
            continue
        m = re.search(r"\d+", qb_raw)
        if not m:
            continue
        qb_num = int(m.group())

        amount = parse_money(pick(row, AMOUNT_COLS))
        if amount is None:
            print(f"  ! QB {qb_num}: no amount, skipping")
            continue

        cur.execute("SELECT 1 FROM invoices WHERE tenant_id = %s AND qb_invoice_num = %s",
                    (args.tenant, qb_num))
        if cur.fetchone():
            skipped += 1
            continue

        issue_date = parse_date(pick(row, DATE_COLS)) or today
        due_date = parse_date(pick(row, DUE_COLS)) or issue_date
        balance = parse_money(pick(row, BALANCE_COLS))
        if balance is None:
            balance = amount  # assume open when no balance column

        customer = pick(row, CUST_COLS)
        account_id = None
        if customer:
            key = customer.strip().lower()
            account_id = account_by_name.get(key) or \
                account_by_name.get(key.split(":")[-1].strip())
            if account_id is None:
                unmatched.add(customer)

        if balance <= 0.005:
            status = "paid"
        elif due_date < today:
            status = "overdue"
        else:
            status = "sent"

        created += 1
        print(f"  + QB {qb_num}: ${amount:,.2f} {status} "
              f"({customer or 'no customer'}{'' if account_id else ' — UNMATCHED' if customer else ''})")
        if args.dry_run:
            continue

        cur.execute("SELECT get_next_invoice_number()")
        next_num = cur.fetchone()[0]
        cur.execute("""
            INSERT INTO invoices (invoice_number, invoice_number_int, qb_invoice_num,
                                  tenant_id, client_account_id, status,
                                  issue_date, due_date, subtotal, notes)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING id
        """, (f"INV-{next_num}", next_num, qb_num, args.tenant, account_id, status,
              issue_date, due_date, amount, "Imported from QuickBooks"))
        invoice_id = cur.fetchone()[0]

        cur.execute("""
            INSERT INTO invoice_line_items
                (invoice_id, description, quantity, rate, amount, line_type, sort_order)
            VALUES (%s,%s,1,%s,%s,'manual',0)
        """, (invoice_id, f"QuickBooks invoice #{qb_num}" +
              (f" — {customer}" if customer else ""), amount, amount))

        cur.execute("""
            INSERT INTO invoice_events (invoice_id, event_type, notes)
            VALUES (%s,'created','Imported from QuickBooks CSV')
        """, (invoice_id,))

        paid_amount = amount - balance
        if args.create_payments and paid_amount > 0.005:
            cur.execute("""
                INSERT INTO payments (tenant_id, client_account_id, payment_date, amount,
                                      method, memo)
                VALUES (%s,%s,%s,%s,'other','QuickBooks historical payment')
                RETURNING id
            """, (args.tenant, account_id, issue_date, paid_amount))
            payment_id = cur.fetchone()[0]
            cur.execute("""
                INSERT INTO payment_applications (payment_id, invoice_id, amount_applied)
                VALUES (%s,%s,%s)
            """, (payment_id, invoice_id, paid_amount))

    if args.dry_run:
        conn.rollback()
        print(f"\nDRY RUN — would create {created} invoices ({skipped} already imported)")
    else:
        conn.commit()
        print(f"\nDone — created {created} invoices ({skipped} already imported)")
    if unmatched:
        print(f"\nUnmatched customers ({len(unmatched)}) — run import_qb_customers.py "
              f"first or fix names, then re-run:")
        for name in sorted(unmatched):
            print(f"  - {name}")
    conn.close()


if __name__ == "__main__":
    main()
