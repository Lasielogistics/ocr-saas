#!/usr/bin/env python3
"""Import historical QuickBooks expense transactions as paid bills.

Usage:
    python3 import_qb_transactions.py --csv transactions.csv [--dry-run]

Expected CSV: a QuickBooks expense/transaction detail export with columns
(matched flexibly): Date, Name / Payee / Vendor, Account / Category / Split,
Amount, Memo / Description / Memo/Description, Num.

Edit QB_ACCOUNT_TO_CATEGORY below to map your QuickBooks expense accounts
onto TMS expense categories (unmapped accounts land in 'Other').

Rules:
- Only rows with a non-zero amount import; positive amounts are treated as
  expense magnitudes, negative amounts are flipped to positive costs.
- Dedupe: a row is skipped when a bill with the same date, amount, and
  memo/vendor already exists.
- Vendors are auto-created (matched case-insensitively by name).
"""
import argparse
import csv
import os
import sys
from datetime import datetime

import psycopg2

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://tms:tms_secret_password@192.168.50.100:5432/tms_main"
)
DEFAULT_TENANT_ID = os.getenv("DEFAULT_TENANT_ID", "00000000-0000-0000-0000-000000000001")

# QuickBooks account name (lowercased substring) -> TMS category name
QB_ACCOUNT_TO_CATEGORY = {
    "fuel": "Fuel",
    "gas": "Fuel",
    "insurance": "Insurance",
    "repair": "Maintenance & Repairs",
    "maintenance": "Maintenance & Repairs",
    "toll": "Tolls",
    "chassis": "Chassis Rental",
    "truck": "Truck Payment",
    "lease": "Truck Payment",
    "permit": "Permits & Licenses",
    "license": "Permits & Licenses",
    "driver": "Driver Pay",
    "payroll": "Driver Pay",
    "contract labor": "Driver Pay",
    "office": "Office & Software",
    "software": "Office & Software",
    "subscription": "Office & Software",
    "bank": "Bank Fees",
    "fee": "Bank Fees",
    "tax": "Taxes",
}

DATE_COLS = ["date", "txn date"]
VENDOR_COLS = ["name", "payee", "vendor"]
ACCOUNT_COLS = ["account", "category", "split", "account full name"]
AMOUNT_COLS = ["amount", "total"]
MEMO_COLS = ["memo", "description", "memo/description"]
REF_COLS = ["num", "no.", "ref number"]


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
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def map_category(qb_account: str | None) -> str:
    if qb_account:
        low = qb_account.lower()
        for needle, category in QB_ACCOUNT_TO_CATEGORY.items():
            if needle in low:
                return category
    return "Other"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", required=True)
    ap.add_argument("--tenant", default=DEFAULT_TENANT_ID)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    with open(args.csv, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        sys.exit("CSV has no data rows")

    conn = psycopg2.connect(DATABASE_URL)
    cur = conn.cursor()

    cur.execute("SELECT LOWER(name), id FROM expense_categories WHERE tenant_id = %s",
                (args.tenant,))
    categories = dict(cur.fetchall())

    cur.execute("SELECT LOWER(name), id FROM vendors WHERE tenant_id = %s", (args.tenant,))
    vendors = dict(cur.fetchall())

    created = skipped = 0
    category_totals: dict[str, float] = {}

    for row in rows:
        date = parse_date(pick(row, DATE_COLS))
        amount = parse_money(pick(row, AMOUNT_COLS))
        if not date or not amount:
            continue
        amount = abs(amount)

        vendor_name = pick(row, VENDOR_COLS)
        memo = pick(row, MEMO_COLS)
        ref = pick(row, REF_COLS)
        category_name = map_category(pick(row, ACCOUNT_COLS))
        category_id = categories.get(category_name.lower())

        # dedupe on (date, amount, memo-or-vendor)
        cur.execute("""
            SELECT 1 FROM bills
            WHERE tenant_id = %s AND bill_date = %s AND amount = %s
              AND COALESCE(memo,'') = COALESCE(%s,'')
        """, (args.tenant, date, amount, memo or vendor_name))
        if cur.fetchone():
            skipped += 1
            continue

        vendor_id = None
        if vendor_name:
            vendor_id = vendors.get(vendor_name.lower())
            if vendor_id is None:
                if args.dry_run:
                    print(f"  + vendor  {vendor_name}")
                else:
                    cur.execute("""
                        INSERT INTO vendors (tenant_id, name) VALUES (%s,%s) RETURNING id
                    """, (args.tenant, vendor_name))
                    vendor_id = cur.fetchone()[0]
                vendors[vendor_name.lower()] = vendor_id

        created += 1
        category_totals[category_name] = category_totals.get(category_name, 0) + amount
        print(f"  + {date} {category_name:<22} ${amount:>10,.2f}  {vendor_name or memo or ''}")
        if not args.dry_run:
            cur.execute("""
                INSERT INTO bills (tenant_id, vendor_id, category_id, bill_type, bill_date,
                                   amount, status, paid_date, reference, memo)
                VALUES (%s,%s,%s,'expense',%s,%s,'paid',%s,%s,%s)
            """, (args.tenant, vendor_id, category_id, date, amount, date, ref,
                  memo or vendor_name))

    if args.dry_run:
        conn.rollback()
        print(f"\nDRY RUN — would create {created} expenses ({skipped} already imported)")
    else:
        conn.commit()
        print(f"\nDone — created {created} expenses ({skipped} already imported)")
    if category_totals:
        print("\nBy category:")
        for cat, total in sorted(category_totals.items(), key=lambda kv: -kv[1]):
            print(f"  {cat:<24} ${total:,.2f}")
    conn.close()


if __name__ == "__main__":
    main()
