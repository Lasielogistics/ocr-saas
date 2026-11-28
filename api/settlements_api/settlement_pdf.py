"""Driver settlement statement PDF, following invoices_api/pdf_gen.py style."""
from io import BytesIO
from fpdf import FPDF

PAGE_WIDTH = 210  # A4 width in mm
MARGIN = 15
COL_CONTENT = PAGE_WIDTH - 2 * MARGIN


def _format_currency(amount: float) -> str:
    sign = "-" if amount < 0 else ""
    return f"{sign}${abs(amount):,.2f}"


def generate_settlement_pdf(s: dict) -> bytes:
    """s must have: settlement_number, driver_name, period_start, period_end,
    status, total_pay, loads (list of dicts), adjustments (list of dicts)."""
    pdf = FPDF(format='A4')
    pdf.set_auto_page_break(auto=True, margin=20)
    pdf.add_page()

    # ── Header band ───────────────────────────────────────────────────────
    pdf.set_fill_color(26, 127, 55)   # settlement green
    pdf.rect(0, 0, PAGE_WIDTH, 42, 'F')

    pdf.set_y(10)
    pdf.set_x(MARGIN)
    pdf.set_font('Helvetica', 'B', 20)
    pdf.set_text_color(255, 255, 255)
    pdf.cell(110, 10, 'DRIVER SETTLEMENT', align='L', ln=False)

    pdf.set_font('Helvetica', '', 10)
    pdf.set_x(PAGE_WIDTH - MARGIN - 80)
    pdf.cell(80, 6, 'Land Air Sea TMS', align='R', ln=True)

    pdf.set_y(28)
    pdf.set_x(MARGIN)
    pdf.set_font('Helvetica', '', 9)
    pdf.set_text_color(220, 245, 225)
    pdf.cell(110, 5, f"Statement #{s.get('settlement_number', 'N/A')}", align='L', ln=True)

    pdf.set_text_color(13, 17, 23)

    # ── Meta cards ────────────────────────────────────────────────────────
    y = pdf.get_y() + 10

    def meta_card(x, label, value, w=42):
        pdf.set_fill_color(246, 248, 250)
        pdf.rect(x, y, w, 18, 'F')
        pdf.set_font('Helvetica', '', 7)
        pdf.set_fill_color(26, 127, 55)
        pdf.rect(x, y, w, 6, 'F')
        pdf.set_xy(x + 2, y + 1)
        pdf.set_text_color(255, 255, 255)
        pdf.cell(w - 4, 5, label.upper(), align='L')
        pdf.set_text_color(13, 17, 23)
        pdf.set_font('Helvetica', 'B', 9)
        pdf.set_xy(x + 2, y + 7)
        pdf.cell(w - 4, 8, str(value), align='L')

    meta_card(MARGIN, 'Driver', s.get('driver_name') or 'N/A', w=60)
    meta_card(MARGIN + 64, 'Period', f"{s.get('period_start')} - {s.get('period_end')}", w=72)
    meta_card(MARGIN + 140, 'Status', (s.get('status') or 'N/A').upper())
    y += 24

    # ── Loads table ───────────────────────────────────────────────────────
    pdf.set_y(y)
    pdf.set_fill_color(220, 223, 228)
    pdf.rect(MARGIN, y, COL_CONTENT, 8, 'F')
    pdf.set_font('Helvetica', 'B', 8)
    pdf.set_text_color(87, 96, 106)
    col_date = COL_CONTENT * 0.15
    col_desc = COL_CONTENT * 0.45
    col_cont = COL_CONTENT * 0.22
    col_amt  = COL_CONTENT * 0.18
    pdf.set_x(MARGIN + 2)
    pdf.cell(col_date, 8, 'DATE', border=0, ln=False)
    pdf.cell(col_desc, 8, 'DESCRIPTION', border=0, ln=False)
    pdf.cell(col_cont, 8, 'CONTAINER', border=0, ln=False)
    pdf.cell(col_amt - 4, 8, 'PAY', border=0, align='R', ln=True)
    y += 8

    loads = s.get('loads', []) or []
    if not loads:
        pdf.set_font('Helvetica', 'I', 9)
        pdf.set_x(MARGIN + 2)
        pdf.cell(COL_CONTENT, 10, '(No loads)', align='C', ln=True)
        y += 10
    else:
        for i, ld in enumerate(loads):
            if i % 2 == 0:
                pdf.set_fill_color(246, 248, 250)
                pdf.rect(MARGIN, y, COL_CONTENT, 7, 'F')
            pdf.set_font('Helvetica', '', 8)
            pdf.set_text_color(13, 17, 23)
            pdf.set_xy(MARGIN + 2, y)
            pdf.cell(col_date, 7, str(ld.get('work_date') or ''), border=0, ln=False)
            pdf.cell(col_desc, 7, (ld.get('description') or '')[:48], border=0, ln=False)
            pdf.cell(col_cont, 7, (ld.get('container_number') or '')[:16], border=0, ln=False)
            pdf.cell(col_amt - 4, 7, _format_currency(float(ld.get('pay_amount') or 0)), border=0, align='R', ln=True)
            y += 7

    # ── Adjustments ───────────────────────────────────────────────────────
    adjustments = s.get('adjustments', []) or []
    if adjustments:
        y += 3
        pdf.set_y(y)
        pdf.set_font('Helvetica', 'B', 8)
        pdf.set_text_color(87, 96, 106)
        pdf.set_x(MARGIN + 2)
        pdf.cell(COL_CONTENT, 6, 'ADJUSTMENTS', ln=True)
        y += 6
        for adj in adjustments:
            pdf.set_font('Helvetica', '', 8)
            pdf.set_text_color(13, 17, 23)
            pdf.set_xy(MARGIN + 2, y)
            pdf.cell(col_date + col_desc + col_cont, 6, adj.get('description', ''), border=0, ln=False)
            amt = float(adj.get('amount') or 0)
            if amt < 0:
                pdf.set_text_color(207, 34, 46)
            pdf.cell(col_amt - 4, 6, _format_currency(amt), border=0, align='R', ln=True)
            pdf.set_text_color(13, 17, 23)
            y += 6

    y += 6

    # ── Total ─────────────────────────────────────────────────────────────
    total = float(s.get('total_pay') or 0)
    pdf.set_fill_color(26, 127, 55)
    pdf.rect(MARGIN + col_date + col_desc, y, col_cont + col_amt, 12, 'F')
    pdf.set_font('Helvetica', 'B', 11)
    pdf.set_text_color(255, 255, 255)
    pdf.set_xy(MARGIN + col_date + col_desc + 2, y + 2)
    pdf.cell(col_cont, 9, 'TOTAL PAY', border=0, align='R', ln=False)
    pdf.set_font('Helvetica', 'B', 13)
    pdf.cell(col_amt - 6, 9, _format_currency(total), border=0, align='R', ln=True)

    if s.get('paid_date'):
        y += 16
        pdf.set_y(y)
        pdf.set_x(MARGIN)
        pdf.set_font('Helvetica', '', 8)
        pdf.set_text_color(87, 96, 106)
        ref = f" · Ref: {s['payment_reference']}" if s.get('payment_reference') else ""
        pdf.cell(COL_CONTENT, 5, f"Paid {s['paid_date']}{ref}", ln=True)

    # ── Footer ────────────────────────────────────────────────────────────
    pdf.set_y(-20)
    pdf.set_font('Helvetica', '', 7)
    pdf.set_text_color(180, 180, 180)
    pdf.cell(COL_CONTENT, 4, 'Land Air Sea Import Export Logistics LLC  |  Generated by TMS', align='C', ln=True)
    pdf.cell(COL_CONTENT, 4, f'Settlement {s.get("settlement_number", "")}  |  Page 1 of 1', align='C', ln=True)

    buf = BytesIO()
    buf.write(pdf.output())
    buf.seek(0)
    return buf.read()
