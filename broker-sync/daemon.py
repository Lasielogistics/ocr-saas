"""Broker-sheet sync service: sleeps until there's work, then runs sync.py.

Wakes for two things only:
  * "Sync now" on the Broker Sheet page: the API inserts into sync_requests and sends
    Postgres NOTIFY broker_sync, which arrives here instantly (LISTEN, no polling);
  * the regular schedule, every SYNC_EVERY_MIN minutes on the clock (:00, :15, ...).

Idle it holds one DB connection and uses no CPU. The sync itself runs as a separate
`sync.py` process so the Google libraries are only in memory while syncing. Its output
goes to sync.log with a timestamp and what started it.

Runs as the systemd user service broker-sync.service (restarts itself on failure).
"""
import datetime as dt
import os
import subprocess
import sys
import time
from pathlib import Path

import psycopg

HERE = Path(__file__).resolve().parent
EVERY_MIN = int(os.getenv("SYNC_EVERY_MIN", "15"))
LOG = HERE / "sync.log"


def dsn():
    for line in (HERE / "config.env").read_text().splitlines():
        if line.strip().startswith("PG_DSN="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("PG_DSN missing from config.env")


def stamp():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def run_sync(reason):
    """sync.py claims any waiting Sync-now requests itself and marks them done."""
    p = subprocess.run([sys.executable, str(HERE / "sync.py")], cwd=HERE, capture_output=True, text=True)
    out = (p.stdout + p.stderr).strip() or f"exit {p.returncode}"
    with LOG.open("a") as f:
        for line in out.splitlines():
            f.write(f"{stamp()} [{reason}] {line}\n")


def next_slot(now):
    """Next multiple of EVERY_MIN minutes on the clock."""
    base = now.replace(second=0, microsecond=0)
    m = (now.minute // EVERY_MIN + 1) * EVERY_MIN
    return base.replace(minute=0) + dt.timedelta(minutes=m)


def waiting_requests(conn):
    return conn.execute("SELECT count(*) FROM sync_requests WHERE started_at IS NULL").fetchone()[0]


def main():
    print(f"{stamp()} broker-sync service: every {EVERY_MIN} min + on 'Sync now'", flush=True)
    due = next_slot(dt.datetime.now())
    while True:
        try:
            with psycopg.connect(dsn(), autocommit=True) as conn:
                conn.execute("LISTEN broker_sync")
                if waiting_requests(conn):          # clicked while we were down
                    run_sync("sync now")
                while True:
                    now = dt.datetime.now()
                    if now >= due:
                        run_sync("schedule")
                        due = next_slot(dt.datetime.now())
                        continue
                    woke = False
                    for _ in conn.notifies(timeout=(due - now).total_seconds(), stop_after=1):
                        woke = True
                    if woke:
                        time.sleep(1)               # let a double-click land in the same sync
                        for _ in conn.notifies(timeout=0):
                            pass
                        run_sync("sync now")
        except psycopg.OperationalError as e:
            print(f"{stamp()} database unavailable ({str(e).splitlines()[0][:120]}); retrying in 30 s", flush=True)
            time.sleep(30)


if __name__ == "__main__":
    main()
