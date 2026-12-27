"""File exports (PDF / Word / Excel) for nurse accounts, the across-visit
comparison and the Hand analysis Report. Each public function returns
(BytesIO, mimetype, filename). Best-effort; kept dependency-light."""
import io
from datetime import datetime

PDF_MIME = "application/pdf"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _slug(s):
    return "".join(c if c.isalnum() else "_" for c in (s or "")).strip("_") or "export"


# Fonts: register DejaVu (bundled) so the PDF can draw the ▲ ▼ arrows and the
# · middot exactly like the on-screen page. Falls back to Helvetica if the font
# files are missing, so exports never crash.
_FONTS = {"base": "Helvetica", "bold": "Helvetica-Bold", "ready": False}


def _register_fonts():
    if _FONTS["ready"]:
        return _FONTS
    _FONTS["ready"] = True
    try:
        import os
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        here = os.path.dirname(__file__)
        fdir = os.path.join(here, "static", "fonts")
        cands = [fdir]
        # When frozen by PyInstaller the static tree sits under _MEIPASS/portal.
        import sys
        if getattr(sys, "_MEIPASS", None):
            cands.insert(0, os.path.join(sys._MEIPASS, "portal", "static", "fonts"))
        reg = os.path.join(next((d for d in cands if os.path.exists(os.path.join(d, "DejaVuSans.ttf"))), fdir), "DejaVuSans.ttf")
        bld = os.path.join(os.path.dirname(reg), "DejaVuSans-Bold.ttf")
        if os.path.exists(reg):
            pdfmetrics.registerFont(TTFont("AJDejaVu", reg))
            _FONTS["base"] = "AJDejaVu"
        if os.path.exists(bld):
            pdfmetrics.registerFont(TTFont("AJDejaVu-Bold", bld))
            _FONTS["bold"] = "AJDejaVu-Bold"
    except Exception:
        pass
    return _FONTS


# ─────────────────────────── watermark helpers ───────────────────────────
_FADED = {}


def _faded_png(logo_path, opacity=0.07):
    """A low-opacity PNG of the logo, for a faint background watermark. Cached."""
    if not logo_path:
        return None
    key = (logo_path, round(opacity, 3))
    if key in _FADED:
        return _FADED[key]
    try:
        from PIL import Image
        im = Image.open(logo_path).convert("RGBA")
        alpha = im.split()[3].point(lambda a: int(a * opacity))
        im.putalpha(alpha)
        buf = io.BytesIO(); im.save(buf, "PNG"); buf.seek(0)
        _FADED[key] = buf.getvalue()
        return _FADED[key]
    except Exception:
        _FADED[key] = None
        return None


def _pdf_wm_callback(logo_path):
    """onPage callback drawing the faded logo centred on every page."""
    data = _faded_png(logo_path, 0.07)

    def _cb(canvas, doc):
        if not data:
            return
        try:
            from reportlab.lib.utils import ImageReader
            img = ImageReader(io.BytesIO(data))
            pw, ph = doc.pagesize
            w = pw * 0.55
            iw, ih = img.getSize()
            h = w * ih / iw
            canvas.drawImage(img, (pw - w) / 2.0, (ph - h) / 2.0, width=w, height=h,
                             mask="auto", preserveAspectRatio=True)
        except Exception:
            pass
    return _cb


def _pdf_build(doc, el, brand):
    cb = _pdf_wm_callback(brand.get("logo_path"))
    doc.build(el, onFirstPage=cb, onLaterPages=cb)


def _docx_watermark(doc, logo_path):
    """Add the faded logo as a true behind-text watermark in each section header."""
    data = _faded_png(logo_path, 0.10)
    if not data:
        return
    try:
        from docx.oxml.ns import qn
        from docx.oxml import parse_xml
        for section in doc.sections:
            header = section.header
            para = header.paragraphs[0] if header.paragraphs else header.add_paragraph()
            run = para.add_run()
            run.add_picture(io.BytesIO(data))             # registers the image relationship
            blips = run._r.findall(".//" + qn("a:blip"))
            if not blips:
                continue
            rId = blips[0].get(qn("r:embed"))
            drawing = run._r.find(qn("w:drawing"))
            if drawing is not None:
                run._r.remove(drawing)
            vml = (
                '<w:pict xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
                'xmlns:v="urn:schemas-microsoft-com:vml" '
                'xmlns:o="urn:schemas-microsoft-com:office:office" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<v:shape id="ajose_wm" type="#_x0000_t75" '
                'style="position:absolute;margin-left:0;margin-top:0;width:380pt;height:380pt;'
                'z-index:-1;mso-position-horizontal:center;mso-position-horizontal-relative:margin;'
                'mso-position-vertical:center;mso-position-vertical-relative:margin" o:allowincell="f">'
                '<v:imagedata r:id="%s" gain="19661f" blacklevel="22938f"/></v:shape></w:pict>' % rId
            )
            para._p.append(parse_xml(vml))
    except Exception:
        pass


def _xlsx_watermark(ws, logo_path, cell="E6"):
    """Place the faded logo over the data as a see-through watermark (its low
    alpha lets the cell values show through)."""
    data = _faded_png(logo_path, 0.08)
    if not data:
        return
    try:
        from openpyxl.drawing.image import Image as XLImage
        img = XLImage(io.BytesIO(data))
        img.width = 420; img.height = 420
        img.anchor = cell
        ws.add_image(img)
    except Exception:
        pass


# ─────────────────────────── shared PDF helpers ───────────────────────────
def _pdf_doc(buf, landscape_mode=False):
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate
    size = landscape(A4) if landscape_mode else A4
    return SimpleDocTemplate(buf, pagesize=size, leftMargin=12 * mm, rightMargin=12 * mm,
                             topMargin=10 * mm, bottomMargin=12 * mm)


def _pdf_header(brand, title, subtitle="", owner=None):
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER
    from reportlab.platypus import Paragraph, Table, TableStyle, Spacer, HRFlowable, Image
    st = getSampleStyleSheet()
    name_s = ParagraphStyle("nm", parent=st["Normal"], fontName="Helvetica-Bold", fontSize=15, leading=18, textColor=colors.HexColor("#15804A"))
    sub_s = ParagraphStyle("sb", parent=st["Normal"], fontSize=8.5, leading=11, spaceBefore=1, textColor=colors.HexColor("#5E6E63"))
    own_s = ParagraphStyle("ow", parent=st["Normal"], fontSize=8, alignment=2, textColor=colors.HexColor("#333"), leading=11)
    el = []
    logo = None
    if brand.get("logo_path"):
        try:
            logo = Image(brand["logo_path"], width=16 * mm, height=16 * mm)
        except Exception:
            logo = None
    head_line = brand.get("name", "")
    sub_line = " · ".join([x for x in [brand.get("tagline"), brand.get("address"),
                          ("Tel: " + brand["phone"]) if brand.get("phone") else ""] if x])
    txt = [Paragraph(head_line, name_s), Paragraph(sub_line, sub_s)]
    owner_el = Paragraph("The test results for reference:<br/><b>%s</b>" % owner, own_s) if owner else None
    cols, widths = [], []
    if logo is not None:
        cols.append(logo); widths.append(18 * mm)
    cols.append(txt); widths.append(None)
    if owner_el is not None:
        cols.append(owner_el); widths.append(60 * mm)
    if logo is not None or owner_el is not None:
        t = Table([cols], colWidths=widths)
        t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                               ("LEFTPADDING", (0, 0), (0, -1), 0)]))
        el.append(t)
    else:
        el += txt
    el.append(HRFlowable(width="100%", thickness=2, color=colors.HexColor("#15804A"), spaceBefore=4, spaceAfter=6))
    tt = ParagraphStyle("tt", parent=st["Normal"], fontName="Helvetica-Bold", fontSize=13, textColor=colors.HexColor("#15804A"))
    el.append(Paragraph(title, tt))
    if subtitle:
        el.append(Paragraph(subtitle, ParagraphStyle("st2", parent=st["Normal"], fontSize=9, textColor=colors.HexColor("#333"))))
    el.append(Spacer(1, 6))
    return el


def _docx_header(doc, brand, title, subtitle=""):
    """Branded header for Word exports: logo on the left + clinic details, then title."""
    from docx.shared import Pt, RGBColor, Inches
    sub_line = " · ".join([x for x in [brand.get("tagline"), brand.get("address"),
                          ("Tel: " + brand["phone"]) if brand.get("phone") else ""] if x])
    if brand.get("logo_path"):
        tbl = doc.add_table(rows=1, cols=2)
        try:
            tbl.cell(0, 0).paragraphs[0].add_run().add_picture(brand["logo_path"], width=Inches(0.75))
        except Exception:
            pass
        tbl.columns[0].width = Inches(0.9)
        cp = tbl.cell(0, 1).paragraphs[0]
        r = cp.add_run(brand.get("name", "")); r.bold = True; r.font.size = Pt(14)
        r.font.color.rgb = RGBColor(0x15, 0x80, 0x4A)
        if sub_line:
            r2 = tbl.cell(0, 1).add_paragraph().add_run(sub_line); r2.font.size = Pt(8)
            r2.font.color.rgb = RGBColor(0x5E, 0x6E, 0x63)
    else:
        h = doc.add_heading(brand.get("name", ""), level=1)
    tp = doc.add_paragraph(); tr = tp.add_run(title); tr.bold = True; tr.font.size = Pt(13)
    tr.font.color.rgb = RGBColor(0x15, 0x80, 0x4A)
    if subtitle:
        doc.add_paragraph(subtitle)


def _xlsx_logo(ws, logo_path):
    """Small clinic logo at the top-left of a sheet."""
    if not logo_path:
        return
    try:
        from openpyxl.drawing.image import Image as XLImage
        img = XLImage(logo_path)
        img.width = 46; img.height = 46
        img.anchor = "A1"
        ws.add_image(img)
        ws.row_dimensions[1].height = 38
    except Exception:
        pass


def _pdf_footer_text(brand):
    return "%s · Powered by %s" % (brand.get("motto", "Trusted Herbal Care for Total Wellness"),
                                   brand.get("powered_by", "Easyplenty"))


# ─────────────────────────── NURSE ACCOUNTS ───────────────────────────
def accounts_export(fmt, table, tot, label, is_admin, brand):
    cur = brand.get("currency", "₦")
    headers = ["Nurse", "New reg. (no.)", "New reg. (%s)" % cur, "Recheck (no.)",
               "Recheck (%s)" % cur, "Tests", "Combined (%s)" % cur]
    rows = [[r["nurse"], r["reg_n"], "%.2f" % r["reg_amt"], r["rec_n"],
             "%.2f" % r["rec_amt"], r["tests"], "%.2f" % r["combined"]] for r in table]
    total_row = ["All nurses", tot["reg_n"], "%.2f" % tot["reg_amt"], tot["rec_n"],
                 "%.2f" % tot["rec_amt"], tot["tests"], "%.2f" % tot["combined"]]
    fname_base = "Nurse_Accounts_" + _slug(label)

    if fmt == "xlsx":
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment
        wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Accounts"
        ws.append(["   " + brand.get("name", "")]); ws.append(["Nurse Accounts — " + label]); ws.append([])
        _xlsx_logo(ws, brand.get("logo_path"))
        ws.append(headers)
        hdr_row = ws.max_row
        for c in ws[hdr_row]:
            c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="15804A")
            c.alignment = Alignment(horizontal="center")
        for r in rows:
            ws.append(r)
        ws.append(total_row)
        for c in ws[ws.max_row]:
            c.font = Font(bold=True)
        for i, w in enumerate([26, 13, 15, 13, 15, 8, 16], start=1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
        _xlsx_watermark(ws, brand.get("logo_path"))
        bio = io.BytesIO(); wb.save(bio); bio.seek(0)
        return bio, XLSX_MIME, fname_base + ".xlsx"

    if fmt == "docx":
        from docx import Document
        from docx.shared import Pt, RGBColor
        doc = Document()
        _docx_header(doc, brand, "Nurse Accounts", label)
        t = doc.add_table(rows=1, cols=len(headers)); t.style = "Light Grid Accent 1"
        for i, h in enumerate(headers):
            t.rows[0].cells[i].text = h
        for r in rows:
            cells = t.add_row().cells
            for i, v in enumerate(r):
                cells[i].text = str(v)
        cells = t.add_row().cells
        for i, v in enumerate(total_row):
            cells[i].text = str(v)
        doc.add_paragraph("")
        doc.add_paragraph(_pdf_footer_text(brand))
        _docx_watermark(doc, brand.get("logo_path"))
        bio = io.BytesIO(); doc.save(bio); bio.seek(0)
        return bio, DOCX_MIME, fname_base + ".docx"

    # pdf
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.platypus import Table, TableStyle, Paragraph, Spacer, HRFlowable
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    buf = io.BytesIO(); doc = _pdf_doc(buf)
    el = _pdf_header(brand, "Nurse Accounts", label + ("  ·  all nurses" if is_admin else ""))
    data = [headers] + rows + [total_row]
    t = Table(data, repeatRows=1)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#15804A")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cfe0d6")),
        ("ALIGN", (1, 0), (-1, -1), "CENTER"),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#F3F8F4")),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    el.append(t); el.append(Spacer(1, 10))
    st = getSampleStyleSheet()
    el.append(Paragraph(_pdf_footer_text(brand), ParagraphStyle("f", parent=st["Normal"], fontSize=8, alignment=1, textColor=colors.HexColor("#5E6E63"))))
    _pdf_build(doc, el, brand); buf.seek(0)
    return buf, PDF_MIME, fname_base + ".pdf"


# ─────────────────────── COMPARISON (across visits) ───────────────────────
def comparison_export(fmt, patient, groups, trend_cols, brand, orientation="landscape",
                      title=None, fname_prefix="Comparison"):
    title = title or "QUANTUM TEST REPORT, Actual Measurement Values across visits"
    landscape_mode = (orientation != "portrait")
    dates = [c["when"].strftime("%d-%m-%y") if c.get("when") else "—" for c in trend_cols]
    nd = len(dates)
    flat = []
    for category, items in groups:
        for row in items:
            cells = []
            for cell in row["cells"]:
                if cell.get("v") is None:
                    cells.append("·")
                else:
                    res = cell.get("result") or ("-" if cell.get("flag") == "OK" else "+")
                    cells.append("%s (%g)" % (res, cell["v"]))
            flat.append([category, row["name"], "%g - %g" % (row["range"][0], row["range"][1])] + cells)
    fname_base = fname_prefix + "_" + _slug(patient.full_name)
    sub = "Patient: %s · Sex: %s · Age: %s · Checks: %s" % (
        patient.full_name, patient.sex or "—", patient.age or "—", ", ".join(dates))

    if fmt == "xlsx":
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment
        wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Comparison"
        ws.append(["   " + brand.get("name", "")]); ws.append([sub]); ws.append([])
        _xlsx_logo(ws, brand.get("logo_path"))
        # grouped header: row A = fixed labels + "Testing Result"; row B = dates
        ws.append(["Body System", "Testing Item", "Normal Range", "Testing Result"] + [""] * (nd - 1 if nd else 0))
        r1 = ws.max_row
        ws.append(["", "", ""] + dates)
        r2 = ws.max_row
        ws.merge_cells(start_row=r1, start_column=1, end_row=r2, end_column=1)
        ws.merge_cells(start_row=r1, start_column=2, end_row=r2, end_column=2)
        ws.merge_cells(start_row=r1, start_column=3, end_row=r2, end_column=3)
        if nd:
            ws.merge_cells(start_row=r1, start_column=4, end_row=r1, end_column=3 + nd)
        for rr in (r1, r2):
            for c in ws[rr]:
                c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="15804A")
                c.alignment = Alignment(horizontal="center", vertical="center")
        for r in flat:
            ws.append(r)
        ws.column_dimensions["A"].width = 24; ws.column_dimensions["B"].width = 34
        ws.column_dimensions["C"].width = 16
        _xlsx_watermark(ws, brand.get("logo_path"))
        bio = io.BytesIO(); wb.save(bio); bio.seek(0)
        return bio, XLSX_MIME, fname_base + ".xlsx"

    if fmt == "docx":
        from docx import Document
        from docx.enum.section import WD_ORIENT
        from docx.shared import Mm
        doc = Document()
        sec = doc.sections[0]
        if landscape_mode:
            sec.orientation = WD_ORIENT.LANDSCAPE
            sec.page_width, sec.page_height = Mm(297), Mm(210)
        else:
            sec.orientation = WD_ORIENT.PORTRAIT
            sec.page_width, sec.page_height = Mm(210), Mm(297)
        _docx_header(doc, brand, title, sub)
        ncol = 3 + nd
        t = doc.add_table(rows=2, cols=ncol); t.style = "Light Grid Accent 1"
        for i, lab in enumerate(["Body System", "Testing Item", "Normal Range"]):
            c = t.cell(0, i).merge(t.cell(1, i)); c.text = lab
        if nd:
            tr = t.cell(0, 3).merge(t.cell(0, ncol - 1)); tr.text = "Testing Result"
            for j, d in enumerate(dates):
                t.cell(1, 3 + j).text = d
        for r in flat:
            cells = t.add_row().cells
            for i, v in enumerate(r):
                cells[i].text = str(v)
        doc.add_paragraph(""); doc.add_paragraph(_pdf_footer_text(brand))
        _docx_watermark(doc, brand.get("logo_path"))
        bio = io.BytesIO(); doc.save(bio); bio.seek(0)
        return bio, DOCX_MIME, fname_base + ".docx"

    # pdf — match the on-screen page exactly: logo header with the reference box,
    # green title, blue patient band, grouped Body System, and coloured result
    # cells showing the mark, the value and the ▲/▼ arrow.
    from reportlab.lib import colors
    from reportlab.platypus import Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    F = _register_fonts(); BASE, BOLD = F["base"], F["bold"]
    buf = io.BytesIO(); doc = _pdf_doc(buf, landscape_mode=landscape_mode)
    el = _pdf_header(brand, title, subtitle="", owner=patient.full_name)
    st = getSampleStyleSheet()

    # blue patient band (same look as the screen)
    band_s = ParagraphStyle("band", parent=st["Normal"], fontName=BOLD, fontSize=8.5,
                            textColor=colors.HexColor("#0B5CAB"), leading=11)
    band = Table([[Paragraph(sub, band_s)]], colWidths=["100%"])
    band.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#EAF3FB")),
        ("LINEBEFORE", (0, 0), (0, -1), 2.4, colors.HexColor("#0B5CAB")),
        ("LEFTPADDING", (0, 0), (-1, -1), 7), ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    el.append(band); el.append(Spacer(1, 3))
    legend = ("Each date column shows the Testing Result mark (- normal, + mild, "
              "++ moderate, +++ severe) with the measured value beneath. "
              "\u25b2 higher than the previous check, \u25bc lower.")
    el.append(Paragraph(legend, ParagraphStyle("lg", parent=st["Normal"], fontName=BASE,
              fontSize=7.5, textColor=colors.HexColor("#5E6E63"), leading=9)))
    el.append(Spacer(1, 5))

    hdr_s = ParagraphStyle("hs", parent=st["Normal"], fontName=BOLD, fontSize=8,
                           textColor=colors.HexColor("#111"), alignment=1, leading=9)
    hrow1 = [Paragraph(x, hdr_s) for x in (["Body System", "Testing Item", "Normal Range", "Testing Result"] + [""] * (nd - 1 if nd else 0))]
    hrow2 = [Paragraph(x, hdr_s) for x in (["", "", ""] + dates)]

    item_s = ParagraphStyle("it", parent=st["Normal"], fontName=BOLD, fontSize=8, textColor=colors.HexColor("#111"), leading=9)
    sys_s = ParagraphStyle("sy", parent=st["Normal"], fontName=BOLD, fontSize=8, textColor=colors.HexColor("#111"), alignment=1, leading=10)
    num_s = ParagraphStyle("nm2", parent=st["Normal"], fontName=BOLD, fontSize=8, textColor=colors.HexColor("#111"), alignment=1, leading=9)
    na_s = ParagraphStyle("na", parent=num_s, textColor=colors.HexColor("#cccccc"))

    RESMAP = {"+++": ("#FBE3E3", "#9A2020"), "++": ("#FCE3CC", "#9A5A14"),
              "+": ("#FBEFD9", "#9A6414"), "-": ("#EAF6EF", "#15804A")}
    data = [hrow1, hrow2]
    cellbg = []
    spans = []
    r = 2
    for category, items in groups:
        start = r
        for ri, row in enumerate(items):
            rng = "%g - %g" % (row["range"][0], row["range"][1])
            line = [Paragraph(category if ri == 0 else "", sys_s),
                    Paragraph(row["name"], item_s),
                    Paragraph(rng, num_s)]
            for ci, cell in enumerate(row["cells"]):
                col = 3 + ci
                if cell.get("v") is None:
                    line.append(Paragraph("\u00b7", na_s)); continue
                res = cell.get("result") or ("-" if cell.get("flag") == "OK" else "+")
                bg, fg = RESMAP.get(res, RESMAP["-"])
                arrow = ""
                if cell.get("arrow") == "up":
                    arrow = ' <font color="#c0392b">\u25b2</font>'
                elif cell.get("arrow") == "down":
                    arrow = ' <font color="#1e6fb0">\u25bc</font>'
                html = ('<font size="9" color="%s"><b>%s</b></font><br/>'
                        '<font size="7.5" color="%s">%g</font>%s') % (fg, res, fg, cell["v"], arrow)
                line.append(Paragraph(html, ParagraphStyle("rc", parent=st["Normal"],
                            fontName=BOLD, alignment=1, leading=9)))
                # No background fill on result cells; the coloured mark/value
                # and the arrow carry the meaning. (bg intentionally unused.)
            data.append(line); r += 1
        if r - 1 > start:
            spans.append(("SPAN", (0, start), (0, r - 1)))

    style = [
        ("BACKGROUND", (0, 0), (-1, 1), colors.HexColor("#EFEFEF")),
        ("FONTNAME", (0, 0), (-1, 1), BOLD),
        ("ALIGN", (0, 0), (-1, 1), "CENTER"), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#888")),
        ("TOPPADDING", (0, 0), (-1, -1), 2.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
        ("SPAN", (0, 0), (0, 1)), ("SPAN", (1, 0), (1, 1)), ("SPAN", (2, 0), (2, 1)),
    ]
    if nd:
        style.append(("SPAN", (3, 0), (3 + nd - 1, 0)))
    style += spans
    for (col, row_i, color_) in cellbg:
        style.append(("BACKGROUND", (col, row_i), (col, row_i), color_))
    fixedw = [110, 150, 70] if landscape_mode else [96, 120, 54]
    t = Table(data, repeatRows=2, colWidths=fixedw + [None] * nd)
    t.setStyle(TableStyle(style))
    el.append(t); el.append(Spacer(1, 8))
    el.append(Paragraph(_pdf_footer_text(brand), ParagraphStyle("f", parent=st["Normal"], fontName=BASE, fontSize=8, alignment=1, textColor=colors.HexColor("#5E6E63"))))
    _pdf_build(doc, el, brand); buf.seek(0)
    return buf, PDF_MIME, fname_base + ".pdf"


# ─────────────────────── HAND ANALYSIS REPORT ───────────────────────
def hand_report_export(fmt, patient, groups, info, brand):
    headers = ["Body System", "Testing Item", "Normal Range", "Actual Measurement Value", "Testing Result", "System"]
    flat = []
    for category, items in groups:
        for r in items:
            flat.append([category, r["name"], "%g - %g" % (r["low"], r["high"]), "%g" % r["value"], "", ""])
    fname_base = "Hand_Analysis_Report_" + _slug(patient.full_name)
    tt = info.get("tested_at")
    sub = "Name: %s · Sex: %s · Age: %s · Testing Time: %s" % (
        info.get("name", patient.full_name), info.get("sex", "—"), info.get("age", "—"),
        tt.strftime("%Y/%m/%d %H:%M") if tt else "—")

    if fmt == "xlsx":
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment
        wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Hand analysis"
        ws.append(["   " + brand.get("name", "")]); ws.append([sub]); ws.append([])
        _xlsx_logo(ws, brand.get("logo_path"))
        ws.append(headers)
        for c in ws[ws.max_row]:
            c.font = Font(bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="15804A")
            c.alignment = Alignment(horizontal="center")
        for r in flat:
            ws.append(r)
        ws.column_dimensions["A"].width = 24; ws.column_dimensions["B"].width = 34
        ws.column_dimensions["C"].width = 16; ws.column_dimensions["D"].width = 20
        _xlsx_watermark(ws, brand.get("logo_path"))
        bio = io.BytesIO(); wb.save(bio); bio.seek(0)
        return bio, XLSX_MIME, fname_base + ".xlsx"

    if fmt == "docx":
        from docx import Document
        doc = Document()
        _docx_header(doc, brand, "Hand analysis Report", sub)
        doc.add_paragraph("About the problems of sub-health trends")
        t = doc.add_table(rows=1, cols=len(headers)); t.style = "Light Grid Accent 1"
        for i, h in enumerate(headers):
            t.rows[0].cells[i].text = h
        for r in flat:
            cells = t.add_row().cells
            for i, v in enumerate(r):
                cells[i].text = str(v)
        doc.add_paragraph(""); doc.add_paragraph(_pdf_footer_text(brand))
        _docx_watermark(doc, brand.get("logo_path"))
        bio = io.BytesIO(); doc.save(bio); bio.seek(0)
        return bio, DOCX_MIME, fname_base + ".docx"

    from reportlab.lib import colors
    from reportlab.platypus import Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    buf = io.BytesIO(); doc = _pdf_doc(buf)
    el = _pdf_header(brand, "Hand analysis Report", sub)
    st = getSampleStyleSheet()
    cell_s = ParagraphStyle("cs", parent=st["Normal"], fontSize=8, leading=9.5)
    hdr_s = ParagraphStyle("hs", parent=st["Normal"], fontName="Helvetica-Bold", fontSize=7.5,
                           textColor=colors.white, alignment=1, leading=9)
    data = [[Paragraph(h, hdr_s) for h in headers]] + [[Paragraph(str(x), cell_s) for x in r] for r in flat]
    t = Table(data, repeatRows=1, colWidths=[70, 130, 68, 78, 55, 64])
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#15804A")),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#999")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))
    el.append(t); el.append(Spacer(1, 8))
    el.append(Paragraph(_pdf_footer_text(brand), ParagraphStyle("f", parent=st["Normal"], fontSize=8, alignment=1, textColor=colors.HexColor("#5E6E63"))))
    _pdf_build(doc, el, brand); buf.seek(0)
    return buf, PDF_MIME, fname_base + ".pdf"
