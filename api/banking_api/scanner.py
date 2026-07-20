"""Folder scanner for Chase CSV drops.

Watches /exports/bank-import/ (the QNAP share mounted into the api
container). Any file matching Chase####_Activity_*.CSV is parsed,
inserted (DB-level dedupe via UNIQUE(tenant_id, import_hash)), and
moved to processed/. Bad files move to failed/ so they don't loop.

Runs as a daemon thread started from FastAPI startup — the job is
IO-trivial and dedupe makes double-processing harmless, so a full
Celery worker isn't warranted.
"""
import logging
import os
import shutil
import threading
import time
from pathlib import Path

from shared.auth import get_db
from .chase_parser import account_label_from_filename, parse_chase_csv

log = logging.getLogger("bank-scanner")

SCAN_DIR = Path(os.getenv("BANK_IMPORT_DIR", "/exports/bank-import"))
SCAN_INTERVAL = int(os.getenv("BANK_IMPORT_INTERVAL", "60"))
DEFAULT_TENANT_ID = os.getenv("DEFAULT_TENANT_ID", "00000000-0000-0000-0000-000000000001")


def import_rows(conn, tenant_id: str, filename: str, rows: list[dict],
                source: str = "folder", imported_by: str | None = None) -> dict:
    """Insert parsed rows for a tenant; returns batch counts. Commits."""
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO bank_import_batches (tenant_id, filename, source, row_count, imported_by)
        VALUES (%s,%s,%s,%s,%s) RETURNING id
    """, (tenant_id, filename, source, len(rows), imported_by))
    batch_id = str(cur.fetchone()[0])

    inserted = 0
    for r in rows:
        cur.execute("""
            INSERT INTO bank_transactions
                (tenant_id, account_label, details, posting_date, description,
                 amount, txn_type, balance, check_number, import_hash, import_batch_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (tenant_id, import_hash) DO NOTHING
        """, (tenant_id, r["account_label"], r["details"], r["posting_date"],
              r["description"], r["amount"], r["txn_type"], r["balance"],
              r["check_number"], r["import_hash"], batch_id))
        inserted += cur.rowcount

    duplicates = len(rows) - inserted
    cur.execute("""
        UPDATE bank_import_batches SET inserted_count = %s, duplicate_count = %s WHERE id = %s
    """, (inserted, duplicates, batch_id))
    conn.commit()
    return {"batch_id": batch_id, "row_count": len(rows),
            "inserted": inserted, "duplicates": duplicates}


def _process_file(path: Path):
    label = account_label_from_filename(path.name)
    if label is None:
        log.warning("Skipping %s: filename doesn't match Chase pattern", path.name)
        return

    conn = get_db()
    try:
        rows = parse_chase_csv(path.read_bytes(), label)
        result = import_rows(conn, DEFAULT_TENANT_ID, path.name, rows, source="folder")
        dest = SCAN_DIR / "processed" / path.name
        if dest.exists():
            dest = dest.with_name(f"{dest.stem}-{int(time.time())}{dest.suffix}")
        shutil.move(str(path), str(dest))
        log.info("Imported %s: %s inserted, %s duplicates",
                 path.name, result["inserted"], result["duplicates"])
    except Exception:
        log.exception("Failed to import %s", path.name)
        try:
            failed = SCAN_DIR / "failed" / path.name
            failed.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(failed))
        except OSError:
            pass
    finally:
        conn.close()


def _scan_loop():
    while True:
        try:
            if SCAN_DIR.is_dir():
                (SCAN_DIR / "processed").mkdir(exist_ok=True)
                for path in sorted(SCAN_DIR.iterdir()):
                    if path.is_file() and path.suffix.lower() == ".csv":
                        _process_file(path)
        except Exception:
            log.exception("Bank scanner loop error")
        time.sleep(SCAN_INTERVAL)


def start_scanner():
    """Start the folder-watch thread (called from FastAPI startup)."""
    if not SCAN_DIR.parent.is_dir():
        log.warning("Bank import mount %s not present — folder scan disabled "
                    "(UI upload still works)", SCAN_DIR.parent)
        return
    SCAN_DIR.mkdir(parents=True, exist_ok=True)
    t = threading.Thread(target=_scan_loop, name="bank-scanner", daemon=True)
    t.start()
    log.info("Bank CSV scanner watching %s every %ss", SCAN_DIR, SCAN_INTERVAL)
