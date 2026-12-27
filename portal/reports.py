"""
Reporting layer for the Ajose health App.

Produces sales-account reports for four periods — daily, weekly, monthly,
yearly — and renders any of them to CSV, Excel, PDF or Word. The period
totals are computed from the individual Sale/SaleItem rows, so they always
reflect the live data (nothing is stored separately and nothing goes stale).
"""
import io
from datetime import date, timedelta, datetime
from collections import defaultdict

from flask import send_file, make_response, current_app
from sqlalchemy import func

from .extensions import db
from .models import Sale, SaleItem


# ─────────────────────────── aggregation ───────────────────────────
def _period_key(d, period):
    """Return (sort_key, label, extra_cols) for a sale date under a period."""
    if period == "daily":
        return d, d.strftime("%a, %d %b %Y"), {"date": d.isoformat()}
    if period == "weekly":
        monday = d - timedelta(days=d.weekday())
        sunday = monday + timedelta(days=6)
        iso = monday.isocalendar()
        return (monday,
                f"{monday.strftime('%b %d')} – {sunday.strftime('%b %d, %Y')}",
                {"iso_week": iso[1], "iso_year": iso[0]})
    if period == "monthly":
        first = d.replace(day=1)
        return first, first.strftime("%B %Y"), {"year": first.year, "month": first.month}
    if period == "yearly":
        y = date(d.year, 1, 1)
        return y, str(d.year), {"year": d.year}
    raise ValueError(f"Unknown period: {period}")


def aggregate(period, d_from=None, d_to=None):
    """Aggregate sales into period rows. period in daily/weekly/monthly/yearly."""
    q = db.session.query(Sale.id, Sale.total, Sale.created_at, Sale.payment_method,
                         Sale.cash_paid, Sale.transfer_paid, Sale.card_paid, Sale.pos_paid)
    if d_from:
        q = q.filter(func.date(Sale.created_at) >= d_from)
    if d_to:
        q = q.filter(func.date(Sale.created_at) <= d_to)
    sales = q.order_by(Sale.created_at).all()

    sale_to_key = {}
    buckets = defaultdict(lambda: {"services":0.0,"stock":0.0,"total":0.0,"receipts":0,
                                   "cash":0.0,"transfer":0.0,"card":0.0,"pos":0.0,
                                   "label":"","extra":{}})
    for sid, stotal, scrt, pay, c_paid, t_paid, cd_paid, p_paid in sales:
        if not scrt:
            continue
        d = scrt.date() if hasattr(scrt, "date") else scrt
        key, label, extra = _period_key(d, period)
        sale_to_key[sid] = key
        b = buckets[key]
        b["label"] = label; b["extra"] = extra
        b["receipts"] += 1
        b["total"]    += float(stotal or 0)
        c_p, t_p, cd_p, p_p = (float(c_paid or 0), float(t_paid or 0),
                               float(cd_paid or 0), float(p_paid or 0))
        if (c_p + t_p + cd_p + p_p) > 0:
            b["cash"]+=c_p; b["transfer"]+=t_p; b["card"]+=cd_p; b["pos"]+=p_p
        else:
            p = (pay or "").upper(); whole = float(stotal or 0)
            if   p == "CASH":     b["cash"]     += whole
            elif p == "TRANSFER": b["transfer"] += whole
            elif p == "CARD":     b["card"]     += whole
            elif p == "POS":      b["pos"]      += whole

    if sale_to_key:
        for it_type, it_sub, sid in db.session.query(
                SaleItem.item_type, SaleItem.subtotal, SaleItem.sale_id
            ).filter(SaleItem.sale_id.in_(list(sale_to_key.keys()))).all():
            k = sale_to_key.get(sid)
            if k is None: continue
            if it_type == "SERVICE": buckets[k]["services"] += float(it_sub or 0)
            elif it_type == "STOCK": buckets[k]["stock"]    += float(it_sub or 0)

    rows = []
    for key, v in sorted(buckets.items(), reverse=True):
        rows.append({"key":key, **v})
    return rows


def totals(rows):
    keys = ("receipts","services","stock","cash","transfer","card","pos","total")
    return {k: sum(r[k] for r in rows) for k in keys}


# ─────────────────────── tabular export helpers ───────────────────────
PERIOD_TITLES = {"daily":"Daily Sales Report","weekly":"Weekly Sales Report",
                 "monthly":"Monthly Sales Report","yearly":"Yearly Sales Report"}
PERIOD_FIRSTCOL = {"daily":"Day","weekly":"Week","monthly":"Month","yearly":"Year"}

HEADERS = ["Receipts","Services (N)","Pharmacy (N)","Cash (N)",
           "Transfer (N)","Card (N)","POS (N)","TOTAL (N)"]


def rows_to_matrix(period, rows):
    """Return (headers, data-rows, totals-row) ready for any exporter."""
    headers = [PERIOD_FIRSTCOL[period]] + HEADERS
    data = [[r["label"], r["receipts"], r["services"], r["stock"], r["cash"],
             r["transfer"], r["card"], r["pos"], r["total"]] for r in rows]
    t = totals(rows)
    totals_row = ["TOTAL", t["receipts"], t["services"], t["stock"], t["cash"],
                  t["transfer"], t["card"], t["pos"], t["total"]]
    return headers, data, totals_row


def _naira(v):
    try: return f"{float(v):,.2f}"
    except (ValueError, TypeError): return str(v)


def _clinic():
    from .utils import get_setting
    return {
        "name": get_setting("clinic_name", current_app.config.get("PORTAL_CLINIC_NAME","AJOSE Herbal Care")),
        "tagline": get_setting("receipt_motto","Trusted Herbal Care for Total Wellness"),
        "address": get_setting("clinic_address",""),
        "phone": get_setting("clinic_phone",""),
    }


def build_report(period, rows, fmt, d_from=None, d_to=None, by=""):
    """Dispatch to the right format builder. fmt: csv|xlsx|pdf|docx."""
    headers, data, totals_row = rows_to_matrix(period, rows)
    title = PERIOD_TITLES[period]
    base = f"{period}_sales_report_{date.today().isoformat()}"
    span = ""
    if d_from or d_to:
        span = f"{d_from or 'start'} to {d_to or 'today'}"

    if fmt == "pdf":
        return _pdf(title, headers, data, totals_row, base, span, by)
    if fmt == "docx":
        return _docx(title, headers, data, totals_row, base, span, by)
    if fmt in ("xlsx", "csv"):
        # money columns to 2dp for spreadsheets
        money_idx = set(range(2, len(headers)))  # all but first two
        pretty = [[(_naira(c) if i in money_idx else c) for i,c in enumerate(r)]
                  for r in data + [totals_row]]
        return _xlsx_or_csv(pretty, headers, base, fmt)
    # default
    return _xlsx_or_csv(data + [totals_row], headers, base, "csv")


# ─────────────────────────── PDF ───────────────────────────
def _pdf(title, headers, data, totals_row, base, span, by):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.units import mm
    from reportlab.platypus import (SimpleDocTemplate, Table, TableStyle,
                                    Paragraph, Spacer)
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4),
                            leftMargin=14*mm, rightMargin=14*mm,
                            topMargin=14*mm, bottomMargin=14*mm,
                            title=title)
    styles = getSampleStyleSheet()
    GREEN = colors.HexColor("#174f31")
    GOLD  = colors.HexColor("#c9a24a")
    h = ParagraphStyle("h", parent=styles["Title"], textColor=GREEN, fontSize=18, spaceAfter=2)
    sub = ParagraphStyle("sub", parent=styles["Normal"], textColor=GOLD, fontSize=10, spaceAfter=1)
    small = ParagraphStyle("small", parent=styles["Normal"], fontSize=8, textColor=colors.grey)

    c = _clinic()
    story = [Paragraph(c["name"], h), Paragraph(c["tagline"], sub)]
    if c["address"] or c["phone"]:
        story.append(Paragraph(" · ".join(x for x in (c["address"], c["phone"]) if x), small))
    story.append(Spacer(1, 8))
    story.append(Paragraph(f"<b>{title}</b>", ParagraphStyle(
        "t2", parent=styles["Heading2"], textColor=GREEN)))
    meta = f"Generated {datetime.now().strftime('%d %b %Y, %H:%M')}"
    if span: meta += f"  ·  Period: {span}"
    if by:   meta += f"  ·  By: {by}"
    story.append(Paragraph(meta, small))
    story.append(Spacer(1, 8))

    # Money-format the data
    money_idx = set(range(2, len(headers)))
    def fmt_row(r, bold=False):
        return [(_naira(c) if i in money_idx else str(c)) for i, c in enumerate(r)]
    table_data = [headers] + [fmt_row(r) for r in data] + [fmt_row(totals_row, True)]

    tbl = Table(table_data, repeatRows=1)
    style = [
        ("BACKGROUND",(0,0),(-1,0), GREEN),
        ("TEXTCOLOR",(0,0),(-1,0), colors.white),
        ("FONTNAME",(0,0),(-1,0),"Helvetica-Bold"),
        ("FONTSIZE",(0,0),(-1,-1), 8),
        ("ALIGN",(1,0),(-1,-1),"RIGHT"),
        ("ALIGN",(0,0),(0,-1),"LEFT"),
        ("GRID",(0,0),(-1,-1), 0.4, colors.HexColor("#d9d9d9")),
        ("ROWBACKGROUNDS",(0,1),(-1,-2), [colors.white, colors.HexColor("#f2f7f3")]),
        ("BACKGROUND",(0,-1),(-1,-1), GOLD),
        ("FONTNAME",(0,-1),(-1,-1),"Helvetica-Bold"),
        ("TOPPADDING",(0,0),(-1,-1),4),("BOTTOMPADDING",(0,0),(-1,-1),4),
    ]
    tbl.setStyle(TableStyle(style))
    story.append(tbl)
    story.append(Spacer(1, 10))
    story.append(Paragraph(f"Ajose health App · Engr. Isiaka Adigun H. ♦ Easyplenty ♦", small))

    doc.build(story)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"{base}.pdf",
                     mimetype="application/pdf")


# ─────────────────────────── Word ───────────────────────────
def _docx(title, headers, data, totals_row, base, span, by):
    from docx import Document
    from docx.shared import Pt, RGBColor, Inches
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.enum.section import WD_ORIENT

    doc = Document()
    sec = doc.sections[0]
    sec.orientation = WD_ORIENT.LANDSCAPE
    sec.page_width, sec.page_height = sec.page_height, sec.page_width
    for m in ("left_margin","right_margin","top_margin","bottom_margin"):
        setattr(sec, m, Inches(0.5))

    c = _clinic()
    GREEN = RGBColor(0x17,0x4f,0x31); GOLD = RGBColor(0xc9,0xa2,0x4a)
    p = doc.add_paragraph(); p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = p.add_run(c["name"]); run.bold=True; run.font.size=Pt(16); run.font.color.rgb=GREEN
    p2 = doc.add_paragraph(); p2.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r2 = p2.add_run(c["tagline"]); r2.italic=True; r2.font.size=Pt(10); r2.font.color.rgb=GOLD
    if c["address"] or c["phone"]:
        p3 = doc.add_paragraph(); p3.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r3 = p3.add_run(" · ".join(x for x in (c["address"],c["phone"]) if x))
        r3.font.size=Pt(8)

    ht = doc.add_heading(title, level=1)
    for run in ht.runs: run.font.color.rgb = GREEN
    meta = f"Generated {datetime.now().strftime('%d %b %Y, %H:%M')}"
    if span: meta += f"  ·  Period: {span}"
    if by:   meta += f"  ·  By: {by}"
    mp = doc.add_paragraph(meta)
    for run in mp.runs: run.font.size=Pt(8); run.font.color.rgb=RGBColor(0x80,0x80,0x80)

    money_idx = set(range(2, len(headers)))
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = "Light Grid Accent 1"
    for i, htxt in enumerate(headers):
        cell = table.rows[0].cells[i]
        cell.text = htxt
        for para in cell.paragraphs:
            for run in para.runs: run.bold=True; run.font.size=Pt(8)
    def add(row, bold=False):
        cells = table.add_row().cells
        for i, val in enumerate(row):
            cells[i].text = _naira(val) if i in money_idx else str(val)
            for para in cells[i].paragraphs:
                para.alignment = WD_ALIGN_PARAGRAPH.RIGHT if i>=1 else WD_ALIGN_PARAGRAPH.LEFT
                for run in para.runs:
                    run.font.size=Pt(8)
                    if bold: run.bold=True
    for r in data: add(r)
    add(totals_row, bold=True)

    doc.add_paragraph()
    foot = doc.add_paragraph("Ajose health App · Engr. Isiaka Adigun H. ♦ Easyplenty ♦")
    for run in foot.runs: run.font.size=Pt(8); run.font.color.rgb=RGBColor(0x80,0x80,0x80)

    buf = io.BytesIO(); doc.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"{base}.docx",
        mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document")


# ─────────────────────── CSV / XLSX (shared) ───────────────────────
def _xlsx_or_csv(rows, headers, base, fmt):
    import csv
    if fmt == "xlsx":
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill, Alignment
        except ImportError:
            fmt = "csv"
    if fmt == "xlsx":
        wb = Workbook(); ws = wb.active; ws.title = "Report"
        ws.append(headers)
        for r in rows: ws.append(list(r))
        head_fill = PatternFill("solid", fgColor="174F31")
        for cell in ws[1]:
            cell.font = Font(bold=True, color="FFFFFF"); cell.fill = head_fill
        last = ws.max_row
        for cell in ws[last]:
            cell.font = Font(bold=True)
            cell.fill = PatternFill("solid", fgColor="E3C878")
        for ci, header in enumerate(headers, start=1):
            longest = max([len(str(header))] +
                [len(str(r[ci-1])) if ci-1 < len(r) else 0 for r in rows] or [10])
            ws.column_dimensions[ws.cell(row=1, column=ci).column_letter].width = min(longest+2, 40)
        buf = io.BytesIO(); wb.save(buf); buf.seek(0)
        return send_file(buf, as_attachment=True, download_name=f"{base}.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    out = io.StringIO(); w = csv.writer(out); w.writerow(headers)
    for r in rows: w.writerow(r)
    resp = make_response(out.getvalue())
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = f"attachment; filename={base}.csv"
    return resp
