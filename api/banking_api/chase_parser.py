"""Pure parser for Chase checking-account activity CSV exports.

Expected header:
    Details,Posting Date,Description,Amount,Type,Balance,Check or Slip #
Filename pattern:
    Chase9831_Activity_20260719.CSV  ->  account_label 'chase-9831'
"""
import csv
import hashlib
import io
import re
from datetime import datetime

EXPECTED_HEADER = ["Details", "Posting Date", "Description", "Amount", "Type", "Balance", "Check or Slip #"]
FILENAME_RE = re.compile(r"chase(\d{4})_activity_\d+\.csv$", re.IGNORECASE)


def account_label_from_filename(filename: str) -> str | None:
    """'Chase9831_Activity_20260719.CSV' -> 'chase-9831'. None if no match."""
    m = FILENAME_RE.search(filename.strip())
    return f"chase-{m.group(1)}" if m else None


def parse_chase_csv(content: bytes | str, account_label: str) -> list[dict]:
    """Parse CSV bytes/text into row dicts with dedupe hashes.

    Raises ValueError on an unrecognized header or a malformed row.
    """
    if isinstance(content, bytes):
        content = content.decode("utf-8-sig", errors="replace")

    reader = csv.reader(io.StringIO(content))
    rows = list(reader)
    if not rows:
        raise ValueError("Empty CSV file")

    header = [h.strip() for h in rows[0]]
    if header != EXPECTED_HEADER:
        raise ValueError(
            f"Unexpected header {header!r} — expected Chase activity export "
            f"({','.join(EXPECTED_HEADER)})"
        )

    parsed = []
    seen: dict[str, int] = {}  # base-hash -> occurrence count within this file
    for lineno, row in enumerate(rows[1:], start=2):
        if not row or all(not c.strip() for c in row):
            continue
        if len(row) < 6:
            raise ValueError(f"Line {lineno}: expected at least 6 columns, got {len(row)}")

        details = row[0].strip()
        date_raw = row[1].strip()
        description = row[2].strip()
        amount_raw = row[3].strip().replace(",", "")
        txn_type = row[4].strip() or None
        balance_raw = row[5].strip().replace(",", "")
        check_number = row[6].strip() if len(row) > 6 and row[6].strip() else None

        try:
            posting_date = datetime.strptime(date_raw, "%m/%d/%Y").date()
        except ValueError:
            raise ValueError(f"Line {lineno}: bad date {date_raw!r} (expected MM/DD/YYYY)")
        try:
            amount = float(amount_raw)
        except ValueError:
            raise ValueError(f"Line {lineno}: bad amount {amount_raw!r}")
        balance = None
        if balance_raw:
            try:
                balance = float(balance_raw)
            except ValueError:
                balance = None  # Chase leaves balance blank on pending rows

        base = "|".join([
            account_label, str(posting_date), description, f"{amount:.2f}",
            txn_type or "", f"{balance:.2f}" if balance is not None else "",
            check_number or "",
        ])
        occurrence = seen.get(base, 0)
        seen[base] = occurrence + 1
        import_hash = hashlib.sha256(f"{base}|{occurrence}".encode()).hexdigest()

        parsed.append({
            "account_label": account_label,
            "details": details or None,
            "posting_date": posting_date,
            "description": description,
            "amount": amount,
            "txn_type": txn_type,
            "balance": balance,
            "check_number": check_number,
            "import_hash": import_hash,
        })

    return parsed
