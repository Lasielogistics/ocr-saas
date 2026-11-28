#!/usr/bin/env python3
"""Link every unlinked document to its container, where it names exactly one in the TMS.

New documents are linked as they are OCR'd (worker/tasks.py); this catches up the backlog,
and is worth re-running after containers are added to the TMS. Reviewer decisions are never
touched - see shared/container_link.py.

    docker cp scripts/link_containers.py tms-ocr-api:/tmp/
    docker exec tms-ocr-api python /tmp/link_containers.py
"""
import sys

sys.path.insert(0, "/app")

from shared.container_link import link_auto  # noqa: E402
from shared.zone_ocr import get_conn  # noqa: E402


def main() -> int:
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute("""
            SELECT job_id FROM ocr_documents
             WHERE container_number IS NULL
               AND container_linked_by IS DISTINCT FROM 'reviewer'
             ORDER BY job_id
        """)
        jobs = [r[0] for r in cur.fetchall()]
    linked = sum(1 for j in jobs if link_auto(conn, j))
    print(f"unlinked documents checked: {len(jobs)}")
    print(f"linked: {linked}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
