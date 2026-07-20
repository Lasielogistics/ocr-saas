#!/usr/bin/env python3
"""Import QuickBooks customers into clients / client_accounts.

Usage:
    python3 import_qb_customers.py --csv customers.csv [--dry-run]

Expected CSV: a QuickBooks "Customer Contact List" export. Column names are
matched case-insensitively and flexibly; minimally a customer-name column is
required ("Customer", "Customer full name", "Name", or "Customer Name").
Optional: Email, Phone, Bill to / Billing address, Terms (e.g. "Net 30").

Rules:
- "Parent:Sub" QB sub-customers become an account under the parent client.
- Plain customers get one default account (code = slug of the name).
- Matching is by case-insensitive name; existing rows are never modified.
- Idempotent: re-running skips everything that already exists.
"""
import argparse
import csv
import os
import re
import sys

import psycopg2

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://tms:tms_secret_password@192.168.50.100:5432/tms_main"
)
DEFAULT_TENANT_ID = os.getenv("DEFAULT_TENANT_ID", "00000000-0000-0000-0000-000000000001")

NAME_COLS = ["customer full name", "customer", "customer name", "name", "full name"]
EMAIL_COLS = ["email", "main email"]
PHONE_COLS = ["phone", "main phone", "phone numbers"]
ADDR_COLS = ["bill to", "billing address", "bill to 1", "address"]
TERMS_COLS = ["terms"]


def pick(row: dict, candidates: list[str]) -> str | None:
    for key in candidates:
        for col, val in row.items():
            if col.strip().lower() == key and val and val.strip():
                return val.strip()
    return None


def slug(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "", name.upper())
    return (s[:12] or "ACCT")


def terms_days(terms: str | None) -> int:
    if terms:
        m = re.search(r"(\d+)", terms)
        if m:
            return int(m.group(1))
    return 30


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", required=True)
    ap.add_argument("--tenant", default=DEFAULT_TENANT_ID, help="tenant UUID")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    with open(args.csv, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        sys.exit("CSV has no data rows")

    conn = psycopg2.connect(DATABASE_URL)
    cur = conn.cursor()

    created_clients = created_accounts = skipped = 0

    for row in rows:
        raw_name = pick(row, NAME_COLS)
        if not raw_name:
            continue

        # QB sub-customer form "Parent:Sub"
        if ":" in raw_name:
            client_name, account_name = [p.strip() for p in raw_name.split(":", 1)]
        else:
            client_name = account_name = raw_name.strip()

        email = pick(row, EMAIL_COLS)
        phone = pick(row, PHONE_COLS)
        address = pick(row, ADDR_COLS)
        days = terms_days(pick(row, TERMS_COLS))

        # client
        cur.execute("SELECT id FROM clients WHERE tenant_id = %s AND LOWER(name) = LOWER(%s)",
                    (args.tenant, client_name))
        r = cur.fetchone()
        if r:
            client_id = r[0]
        else:
            created_clients += 1
            print(f"  + client  {client_name}")
            if args.dry_run:
                client_id = None
            else:
                cur.execute("""
                    INSERT INTO clients (tenant_id, name, client_type, email, phone, address)
                    VALUES (%s,%s,'direct',%s,%s,%s) RETURNING id
                """, (args.tenant, client_name, email, phone, address))
                client_id = cur.fetchone()[0]

        # account
        cur.execute("""
            SELECT 1 FROM client_accounts
            WHERE tenant_id = %s AND LOWER(account_name) = LOWER(%s)
              AND (%s IS NULL OR client_id = %s)
        """, (args.tenant, account_name, client_id, client_id))
        if cur.fetchone():
            skipped += 1
            continue

        code = slug(account_name)
        cur.execute("SELECT 1 FROM client_accounts WHERE account_code = %s", (code,))
        if cur.fetchone():
            n = 2
            while True:
                candidate = f"{code}{n}"
                cur.execute("SELECT 1 FROM client_accounts WHERE account_code = %s", (candidate,))
                if not cur.fetchone():
                    code = candidate
                    break
                n += 1

        created_accounts += 1
        print(f"  + account {account_name}  (code {code}, Net {days})")
        if not args.dry_run and client_id is not None:
            cur.execute("""
                INSERT INTO client_accounts
                    (tenant_id, client_id, account_name, account_code,
                     billing_contact_email, payment_terms_days)
                VALUES (%s,%s,%s,%s,%s,%s)
            """, (args.tenant, client_id, account_name, code, email, days))

    if args.dry_run:
        conn.rollback()
        print(f"\nDRY RUN — would create {created_clients} clients, "
              f"{created_accounts} accounts ({skipped} already exist)")
    else:
        conn.commit()
        print(f"\nDone — created {created_clients} clients, "
              f"{created_accounts} accounts ({skipped} already existed)")
    conn.close()


if __name__ == "__main__":
    main()
