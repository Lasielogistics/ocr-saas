"""Shared queries/serializers for dispatch moves."""
from __future__ import annotations

import json


MOVE_COLS = """
    m.id, m.driver_id, d.name, m.move_date, m.move_type, m.container_number,
    m.chassis_number, m.reference, m.customer_name, m.notes, m.status,
    m.sort_order, m.created_at, m.updated_at, m.paused_at, m.pause_reason
"""


def _move_dict(r) -> dict:
    return {
        "id": str(r[0]), "driver_id": str(r[1]), "driver_name": r[2],
        "move_date": str(r[3]), "move_type": r[4], "container_number": r[5],
        "chassis_number": r[6], "reference": r[7], "customer_name": r[8],
        "notes": r[9], "status": r[10], "sort_order": r[11],
        "created_at": str(r[12]), "updated_at": str(r[13]),
        # Pause is independent of status — see migration 006.
        "paused_at": str(r[14]) if r[14] else None,
        "pause_reason": r[15],
        "stops": [],
    }


def _stop_dict(r) -> dict:
    return {
        "id": str(r[0]), "seq": r[2], "stop_type": r[3], "action": r[4],
        "location_name": r[5], "address": r[6], "instructions": r[7],
        "doc_required": r[8], "status": r[9],
        "status_updated_at": str(r[10]) if r[10] else None,
        "documents": [],
    }


def fetch_moves(cur, tenant_id: str, where: str = "", params: tuple = ()) -> list[dict]:
    """Moves + nested ordered stops + document metadata, tenant-scoped."""
    cur.execute(
        f"""
        SELECT {MOVE_COLS}
        FROM moves m JOIN drivers d ON d.id = m.driver_id
        WHERE m.tenant_id = %s {where}
        ORDER BY m.move_date, m.sort_order, m.created_at
        """,
        (tenant_id, *params),
    )
    moves = {str(r[0]): _move_dict(r) for r in cur.fetchall()}
    if not moves:
        return []
    ids = list(moves.keys())
    cur.execute(
        """
        SELECT id, move_id, seq, stop_type, action, location_name, address,
               instructions, doc_required, status, status_updated_at
        FROM move_stops WHERE move_id = ANY(%s::uuid[]) ORDER BY seq
        """,
        (ids,),
    )
    stops = {}
    for r in cur.fetchall():
        s = _stop_dict(r)
        stops[s["id"]] = s
        moves[str(r[1])]["stops"].append(s)
    cur.execute(
        """
        SELECT id, stop_id, doc_type, content_type, file_size, created_at
        FROM move_documents WHERE move_id = ANY(%s::uuid[]) ORDER BY created_at
        """,
        (ids,),
    )
    for r in cur.fetchall():
        stop = stops.get(str(r[1]))
        if stop is not None:
            stop["documents"].append({
                "id": str(r[0]), "doc_type": r[2], "content_type": r[3],
                "file_size": r[4], "created_at": str(r[5]),
            })
    return list(moves.values())


def audit(conn, tenant_id, user_id, action, resource, resource_id, details=None):
    """Best-effort audit row; user_id may be None for driver-initiated actions."""
    try:
        conn.cursor().execute(
            "INSERT INTO audit_log (tenant_id, user_id, action, resource, resource_id, details) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (tenant_id, user_id, action, resource, resource_id, json.dumps(details or {})),
        )
    except Exception:
        pass
