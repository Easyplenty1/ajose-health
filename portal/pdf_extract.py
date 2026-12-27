"""
Extract readings from uploaded test-result PDFs.

Right now it understands Quantum Resonance Magnetic Analyzer reports (the
multi-page "Analysis Report Card" format), which are common in Nigerian
wellness clinics. For those it pulls the measurements, compares each to its
normal range, and flags HIGH / LOW values.

It is DEFENSIVE by design: if the PDF is not a Quantum report, or anything
goes wrong, it returns None and the caller keeps the raw PDF anyway. Parsing
must never block a nurse's upload.
"""
import re


def _read_pdf_text(path):
    try:
        import pypdf
        r = pypdf.PdfReader(path)
        return "\n".join((pg.extract_text() or "") for pg in r.pages)
    except Exception:
        try:
            import fitz  # pymupdf fallback
            doc = fitz.open(path)
            return "\n".join(p.get_text() for p in doc)
        except Exception:
            return ""


def _looks_like_quantum(text):
    hits = ("Analysis Report Card", "Quantum", "Actual Measurement Value",
            "Testing Item", "Normal Range", "Testing Time", "Normal range")
    return sum(1 for h in hits if h in text) >= 2


def _bundle_dirs():
    """Folders where the installed app may carry its own copy of Tesseract and
    Poppler: inside the PyInstaller bundle (sys._MEIPASS), next to the running
    executable (one-folder install), and next to this source tree. This is what
    lets a scanned/photo Quantum file read on a clinic PC that has no separate
    Tesseract install."""
    import os, sys
    dirs = []
    mei = getattr(sys, "_MEIPASS", None)
    if mei:
        dirs.append(mei)
    try:
        dirs.append(os.path.dirname(os.path.abspath(sys.executable)))
    except Exception:
        pass
    here = os.path.dirname(os.path.abspath(__file__))
    dirs.append(here)                        # portal/
    dirs.append(os.path.dirname(here))       # app/ (parent of portal/)
    # de-duplicate, keep order
    seen, out = set(), []
    for d in dirs:
        if d and d not in seen:
            seen.add(d); out.append(d)
    return out


def _configure_tesseract():
    """Point pytesseract at the tesseract binary. Checks the app's own bundled
    copy first, then PATH, then the usual Windows install locations, so it works
    on a clinic PC with no separate Tesseract install."""
    import os, shutil
    try:
        import pytesseract
    except Exception:
        return False
    # 1) App's bundled tesseract (installed app) — highest priority
    for base in _bundle_dirs():
        for exe in (os.path.join(base, "tesseract", "tesseract.exe"),
                    os.path.join(base, "tesseract", "tesseract")):
            if os.path.exists(exe):
                pytesseract.pytesseract.tesseract_cmd = exe
                td = os.path.join(os.path.dirname(exe), "tessdata")
                if os.path.isdir(td):
                    os.environ["TESSDATA_PREFIX"] = td
                return True
    # 2) On PATH (Linux/mac dev, or Windows with Tesseract on PATH)
    if shutil.which("tesseract"):
        return True
    # 3) Usual Windows install locations
    for p in (r"C:\Program Files\Tesseract-OCR\tesseract.exe",
              r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
              os.path.expanduser(r"~\AppData\Local\Tesseract-OCR\tesseract.exe")):
        if os.path.exists(p):
            pytesseract.pytesseract.tesseract_cmd = p
            return True
    return False


def _poppler_path():
    """Locate poppler's bin folder (needed by pdf2image). Checks the app's own
    bundled copy first, then PATH, then usual Windows locations. Returns None when
    poppler is already on PATH (Linux/mac, or Windows with poppler on PATH)."""
    import os, shutil
    # 1) App's bundled poppler (installed app) — highest priority
    for base in _bundle_dirs():
        proot = os.path.join(base, "poppler")
        if os.path.isdir(proot):
            for root, _dirs, files in os.walk(proot):
                if "pdftoppm.exe" in files or "pdftoppm" in files:
                    return root
    # 2) Already on PATH
    if shutil.which("pdftoppm"):
        return None
    # 3) Usual Windows locations
    for base in (r"C:\poppler", r"C:\Program Files\poppler",
                 r"C:\Program Files (x86)\poppler", os.path.expanduser(r"~\poppler")):
        if os.path.isdir(base):
            for root, _dirs, files in os.walk(base):
                if "pdftoppm.exe" in files:
                    return root
    return None


def _ocr_pdf_text(path, max_pages=None, dpi=200):
    """OCR a scanned / image-only PDF into text. Best-effort: returns '' if the
    OCR tools are not installed, so a missing setup never blocks an upload."""
    import os
    if max_pages is None:
        # Default: read every page (large cap). Lower it with PORTAL_OCR_MAX_PAGES
        # if a very long scan is too slow on a weak PC.
        try:
            max_pages = int(os.environ.get("PORTAL_OCR_MAX_PAGES", "300"))
        except Exception:
            max_pages = 300
    if not _configure_tesseract():
        return ""
    try:
        from pdf2image import convert_from_path
        import pytesseract
        from PIL import ImageOps
    except Exception:
        return ""
    try:
        kwargs = dict(dpi=dpi, first_page=1, last_page=max_pages)
        pp = _poppler_path()
        if pp:
            kwargs["poppler_path"] = pp
        images = convert_from_path(path, **kwargs)
    except Exception:
        return ""
    parts = []
    for im in images:
        try:
            g = ImageOps.autocontrast(ImageOps.grayscale(im))
            parts.append(pytesseract.image_to_string(g))
        except Exception:
            continue
    return "\n".join(parts)


IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp", ".gif")


def _ocr_image(path):
    """OCR a single image file (a photo or screenshot of the report)."""
    if not _configure_tesseract():
        return ""
    try:
        import pytesseract
        from PIL import Image, ImageOps
    except Exception:
        return ""
    try:
        im = Image.open(path)
        im.load()
        g = ImageOps.autocontrast(ImageOps.grayscale(im))
        # Upscale small photos so the small header text reads better
        big = max(g.size)
        if big < 1800:
            s = 1800.0 / big
            g = g.resize((int(g.width * s), int(g.height * s)))
        return pytesseract.image_to_string(g)
    except Exception:
        return ""


def extract(path, quick=False):
    """Return a dict summary for a known report type, else None.

    Accepts a PDF or an image (photo/screenshot). For a PDF it reads the text
    layer first (fast, ALL pages), then falls back to OCR when there is no text
    (a scan). For an image it OCRs directly. Either way the details auto-fill.

    quick=True limits OCR of a scanned PDF to the first few pages, for a fast
    live preview on the register form. The full save re-reads every page.

    dict: {kind, patient_name, sex, age, tested_at, total, abnormal,
           highs:[...], lows:[...], summary:str, source:'text'|'ocr'}
    """
    import os
    ext = os.path.splitext(path)[1].lower()
    source = "text"
    if ext in IMAGE_EXTS:
        text = _ocr_image(path)
        source = "ocr"
    else:
        text = _read_pdf_text(path)
        if not text or not _looks_like_quantum(text):
            ocr = _ocr_pdf_text(path, max_pages=(4 if quick else None))
            if ocr and (_looks_like_quantum(ocr) or not text):
                text = ocr
                source = "ocr"
    if not text or not _looks_like_quantum(text):
        return None
    try:
        info = _parse_quantum(text)
        if info is not None:
            info["source"] = source
        return info
    except Exception:
        return None


def _result_bands(text):
    """Parse the 'Reference Standard' severity bands for each item, keyed by the
    item's normal (-) range. Each value becomes a list of (low, high, symbol)
    where symbol is one of '-', '+', '++', '+++'. Used to print the machine's
    Testing Result mark. Best-effort; returns {} if nothing parses."""
    out = {}
    try:
        band_re = re.compile(r"([<>]?)(\d+\.?\d*)(?:\s*-\s*(\d+\.?\d*))?\(([-+]+)\)")
        cur_key = None
        for m in band_re.finditer(text):
            pre, a, b, sym = m.group(1), m.group(2), m.group(3), m.group(4)
            a = float(a)
            b = float(b) if b else None
            if sym == "-" and b is not None:
                cur_key = (round(a, 3), round(b, 3))
                out.setdefault(cur_key, [])
                out[cur_key].append((a, b, "-"))
            elif cur_key is not None:
                if pre == ">":
                    out[cur_key].append((a, float("inf"), sym))
                elif pre == "<":
                    out[cur_key].append((float("-inf"), a, sym))
                elif b is not None:
                    out[cur_key].append((a, b, sym))
    except Exception:
        return {}
    return out


_RICH_HDR = {"testing item", "normal range", "actual measurement value", "actual",
             "measurement", "value", "testing result", "testing", "result",
             "actual testing results", "name", "figure", "analysis report card",
             "system", "item"}
_RICH_ROW = re.compile(r"^(.{2,46}?)\s+(\d+\.?\d*)\s*-\s*(\d+\.?\d*)\s+(\d+\.?\d*)$")


def _rich_measurements(text, bands):
    """Parse measurements with their body system (from the '(System) Analysis
    Report Card' page anchors) and clean, un-wrapped item names. Deduped by
    normal range. Returns [{category,name,low,high,value,flag,result}]."""
    out = []
    seen = set()
    # split the text into (category, segment) chunks on each page anchor
    anchor = re.compile(r"\(([^)]{3,60}?)\)\s*Analysis Report Card")
    marks = list(anchor.finditer(text))
    chunks = []
    if marks:
        for i, m in enumerate(marks):
            cat = re.sub(r"\s+", " ", m.group(1)).strip()
            start = m.end()
            end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
            chunks.append((cat, text[start:end]))
    else:
        chunks = [("", text)]
    for cat, seg in chunks:
        e = seg.find("Reference Standard")
        if e != -1:
            seg = seg[:e]
        buf = ""
        for ln in seg.split("\n"):
            ln = ln.strip()
            if not ln or ln.lower() in _RICH_HDR:
                buf = ""
                continue
            cand = (buf + " " + ln).strip() if buf else ln
            m = _RICH_ROW.match(cand)
            if m:
                name = re.sub(r"\s+", " ", m.group(1)).strip().rstrip(":")
                lo, hi, v = float(m.group(2)), float(m.group(3)), float(m.group(4))
                ok = (3 <= len(name) <= 46 and ":" not in name and ";" not in name
                      and not re.search(r"\(\d|\.\s", name)
                      and sum(c.isalpha() for c in name) >= 3)
                key = (round(lo, 3), round(hi, 3))
                if ok and key not in seen:
                    seen.add(key)
                    flag = "OK" if lo <= v <= hi else ("HIGH" if v > hi else "LOW")
                    out.append({"category": cat, "name": name, "low": lo, "high": hi,
                                "value": v, "flag": flag,
                                "result": _result_symbol(lo, hi, v, bands)})
                buf = ""
            else:
                buf = cand if len(cand) < 46 else ""
    return out


def _result_symbol(lo, hi, v, bands):
    """The machine's Testing Result mark for a value: '-', '+', '++', '+++'."""
    key = (round(lo, 3), round(hi, 3))
    grp = bands.get(key)
    if grp:
        for a, b, sym in grp:
            if a <= v <= b:
                return sym
        # above/below every listed band -> most severe on that side
        return "+++"
    # fallback when bands are missing: in range normal, else mild
    return "-" if lo <= v <= hi else "+"


def _parse_quantum(text):
    info = {"kind": "Quantum Resonance Analyzer"}
    # Tolerant of OCR: optional/again colons, extra spaces, stray punctuation.
    m = re.search(r"Name\s*[:：.]?\s*(.+?)\s+Sex\s*[:：.]?\s*([A-Za-z]+)\s+Age\s*[:：.]?\s*(\d{1,3})",
                  text)
    if m:
        info["patient_name"] = re.sub(r"\s+", " ", m.group(1)).strip(" .:-")
        sx = m.group(2).strip().lower()
        info["sex"] = "Male" if sx.startswith("m") else ("Female" if sx.startswith("f") else m.group(2).strip())
        info["age"] = m.group(3).strip()
    # Figure line: "Figure: Standard body weight(175cm,70kg)"
    fig = re.search(r"Figure\s*[:：.]?\s*(.+?)\s*\(?\s*(\d+)\s*cm\s*,\s*(\d+)\s*kg", text)
    if fig:
        info["figure"] = fig.group(1).strip()
        info["height_cm"] = fig.group(2)
        info["weight_kg"] = fig.group(3)
    else:
        # height/weight may appear separately in some report variants
        h = re.search(r"(\d{2,3})\s*cm", text)
        w = re.search(r"(\d{2,3})\s*kg", text)
        if h: info["height_cm"] = h.group(1)
        if w: info["weight_kg"] = w.group(1)
    tt = re.search(r"Testing\s*Time\s*[:：.]?\s*([\d/]+\s+[\d:]+)", text)
    info["tested_at"] = tt.group(1) if tt else None

    bands = _result_bands(text)
    # Preferred: rows with their body system and clean (un-wrapped) names.
    measurements = _rich_measurements(text, bands)
    if len(measurements) < 10:
        # Fallback for OCR/odd layouts: simple single-line regex.
        rows = re.findall(r"([A-Za-z][A-Za-z /()\-]+?)\s+(\d+\.\d+)\s*-\s*(\d+\.\d+)\s+(\d+\.\d+)", text)
        measurements = []
        seen = set()
        for name, lo, hi, val in rows:
            name = re.sub(r"\s+", " ", name).strip()
            key = (name, lo, hi, val)
            if key in seen:
                continue
            seen.add(key)
            lo_f, hi_f, v = float(lo), float(hi), float(val)
            flag = "OK" if lo_f <= v <= hi_f else ("HIGH" if v > hi_f else "LOW")
            measurements.append({"category": "", "name": name, "low": lo_f, "high": hi_f,
                                 "value": v, "flag": flag,
                                 "result": _result_symbol(lo_f, hi_f, v, bands)})
    highs = [(m["name"], m["value"], m["high"]) for m in measurements if m["flag"] == "HIGH"]
    lows = [(m["name"], m["value"], m["low"]) for m in measurements if m["flag"] == "LOW"]
    total = len(measurements)
    info["total"] = total
    info["abnormal"] = len(highs) + len(lows)
    info["highs"] = highs
    info["lows"] = lows
    info["measurements"] = measurements

    # human-readable summary
    lines = [f"Quantum Resonance Analyzer report"]
    if info.get("patient_name"):
        lines.append(f"Reported name: {info['patient_name']} "
                     f"({info.get('sex','?')}, age {info.get('age','?')})")
    body = []
    if info.get("height_cm"): body.append(f"{info['height_cm']}cm")
    if info.get("weight_kg"): body.append(f"{info['weight_kg']}kg")
    if info.get("figure"): body.append(info["figure"])
    if body:
        lines.append("Build: " + ", ".join(body))
    if info.get("tested_at"):
        lines.append(f"Tested: {info['tested_at']}")
    lines.append(f"{total} readings · {info['abnormal']} outside normal range")
    if highs:
        lines.append("HIGH: " + ", ".join(f"{n} ({v:g} > {h:g})" for n, v, h in highs[:25]))
    if lows:
        lines.append("LOW: " + ", ".join(f"{n} ({v:g} < {l:g})" for n, v, l in lows[:25]))
    info["summary"] = "\n".join(lines)
    return info
