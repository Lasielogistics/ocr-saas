"""Light financial reports: P&L-style revenue vs expenses."""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from shared.auth import decode_token, get_db, require_permission

router = APIRouter(prefix="/reports", tags=["reports"])


def get_user(request: Request) -> dict:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing authorization")
    payload = decode_token(auth[7:])
    if payload is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return payload


def require_reports_view(user: dict = Depends(get_user)) -> dict:
    if not require_permission(user, "reports", "view"):
        raise HTTPException(status_code=403, detail="Reports: view access denied")
    return user


@router.get("/pnl")
def profit_and_loss(from_date: Optional[str] = None, to_date: Optional[str] = None,
                    user: dict = Depends(require_reports_view)):
    """Revenue (non-void invoices by issue date) vs expenses (bills), monthly."""
    conn = get_db()
    cur = conn.cursor()

    date_filter = ""
    params = [user["tenant_id"]]
    if from_date:
        date_filter += " AND issue_date >= %s"
        params.append(from_date)
    if to_date:
        date_filter += " AND issue_date <= %s"
        params.append(to_date)

    cur.execute(f"""
        SELECT to_char(issue_date, 'YYYY-MM') AS month,
               SUM(subtotal),
               COUNT(*)
        FROM invoices
        WHERE tenant_id = %s AND status NOT IN ('voided','draft'){date_filter}
        GROUP BY 1 ORDER BY 1
    """, tuple(params))
    revenue_by_month = [{"month": r[0], "revenue": float(r[1]), "invoices": r[2]}
                        for r in cur.fetchall()]

    date_filter = ""
    params = [user["tenant_id"]]
    if from_date:
        date_filter += " AND b.bill_date >= %s"
        params.append(from_date)
    if to_date:
        date_filter += " AND b.bill_date <= %s"
        params.append(to_date)

    cur.execute(f"""
        SELECT to_char(b.bill_date, 'YYYY-MM') AS month, SUM(b.amount)
        FROM bills b
        WHERE b.tenant_id = %s AND b.status != 'voided'{date_filter}
        GROUP BY 1 ORDER BY 1
    """, tuple(params))
    expenses_by_month = {r[0]: float(r[1]) for r in cur.fetchall()}

    cur.execute(f"""
        SELECT COALESCE(ec.name, 'Uncategorized'), SUM(b.amount)
        FROM bills b
        LEFT JOIN expense_categories ec ON ec.id = b.category_id
        WHERE b.tenant_id = %s AND b.status != 'voided'{date_filter}
        GROUP BY 1 ORDER BY 2 DESC
    """, tuple(params))
    expenses_by_category = [{"category": r[0], "total": float(r[1])} for r in cur.fetchall()]

    conn.close()

    months = sorted({m["month"] for m in revenue_by_month} | set(expenses_by_month))
    rev_map = {m["month"]: m for m in revenue_by_month}
    monthly = [
        {
            "month": m,
            "revenue": rev_map.get(m, {}).get("revenue", 0.0),
            "invoices": rev_map.get(m, {}).get("invoices", 0),
            "expenses": expenses_by_month.get(m, 0.0),
            "net": rev_map.get(m, {}).get("revenue", 0.0) - expenses_by_month.get(m, 0.0),
        }
        for m in months
    ]
    total_revenue = sum(r["revenue"] for r in monthly)
    total_expenses = sum(r["expenses"] for r in monthly)
    return {
        "monthly": monthly,
        "expenses_by_category": expenses_by_category,
        "totals": {
            "revenue": total_revenue,
            "expenses": total_expenses,
            "net": total_revenue - total_expenses,
        },
    }
