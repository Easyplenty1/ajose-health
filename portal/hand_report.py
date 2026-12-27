"""Parse the machine's own "Hand analysis Report / About the problems of
sub-health trends" summary out of a Quantum Analysis Report PDF.

The Quantum machine prints, near the end of the full report, a curated summary
table grouped by body system (the "Hand analysis Report"). This module pulls
that exact table out so the portal can re-render it in the clinic's own layout:

    [body system] | Testing Item | Normal Range | Actual Measurement Value |
    Testing Result (blank) | System (blank)

Returns a list of dicts: {category, name, low, high, value, flag}.
Best-effort and never raises; returns [] when the section is not found.
"""
import re

CATS = [
    "Cardiovascular and Cerebrovascular", "Rheumatoid Bone Disease",
    "Bone Growth Index", "Blood Sugar", "Trace Element", "Vitamin",
    "Amino Acid", "Fatty Acid", "Endocrine System", "Immune System",
    "Human Toxin", "Heavy Metal", "Basic Physical Quality", "Allergy",
    "Skin", "Eye", "Collagen", "Channels and Collaterals",
    "Pulse of Heart and Brain", "Blood Lipids", "Prostate",
    "Male Sexual Function", "Sperm and Semen", "Brain",
]
CATSs = sorted(CATS, key=len, reverse=True)
NUM = r"\d[\d.]*"
_HDR = {"testing item", "normal range", "actual measurement value", "actual",
        "measurement", "value", "testing result", "testing", "result",
        "actual testing results", "name", "figure", "analysis report card",
        "system", "item"}
# generic single words that are never a standalone item (parse fragments)
_FRAG = {"coefficient", "index", "function", "metabolism", "secretion",
         "pressure", "consumption", "value", "ability", "power", "rate",
         "volume", "elasticity", "status", "degree"}
_ROW = re.compile(rf"^(.{{2,46}}?)\s+({NUM})\s*-\s*({NUM})\s+({NUM})$")


def _known_items(reader):
    """Full item names taken from the detailed per-body-system pages."""
    names = set()
    for pg in reader.pages:
        t = pg.extract_text() or ""
        e = t.find("Reference Standard")
        block = t[:e] if e != -1 else t
        buf = ""
        for ln in block.split("\n"):
            ln = ln.strip()
            if not ln or ln.lower() in _HDR:
                buf = ""
                continue
            cand = (buf + " " + ln).strip() if buf else ln
            m = _ROW.match(cand)
            if m:
                nm = re.sub(r"\s+", " ", m.group(1)).strip().rstrip(":")
                if (3 <= len(nm) <= 44 and ":" not in nm and ";" not in nm
                        and not re.search(r"\(\d|\.\s", nm)
                        and sum(c.isalpha() for c in nm) >= 3
                        and nm.lower() not in _FRAG):
                    names.add(nm)
                buf = ""
            else:
                buf = cand if len(cand) < 46 else ""
    return names


def _section(reader):
    start = None
    for i, p in enumerate(reader.pages):
        if "Hand analysis Report" in (p.extract_text() or ""):
            start = i
            break
    if start is None:
        # Fallback: this machine's layout has no "Hand analysis Report" heading.
        # Read the whole document so the item/range/value rows on the detailed
        # pages can still be picked up (de-duplicated by the caller).
        txt = "\n".join((p.extract_text() or "") for p in reader.pages)
    else:
        txt = "\n".join((reader.pages[i].extract_text() or "")
                        for i in range(start, min(start + 5, len(reader.pages))))
        for stop in ("Comprehensive Report", "Expert analysis Report"):
            k = txt.find(stop, 80)
            if k != -1:
                txt = txt[:k]
        h = txt.find("Result System")
        if h != -1:
            txt = txt[h + len("Result System"):]
    txt = re.sub(r'([A-Za-z])-\n([a-z])', r'\1\2', txt)   # soft-hyphen join
    txt = re.sub(r'\s*\n\s*', ' ', txt)
    txt = re.sub(r'\s{2,}', ' ', txt).strip()
    return txt


def _detected_categories(reader):
    """Ordered, de-duplicated body-system names from the PDF's own
    '(System) Analysis Report Card' page anchors."""
    anchor = re.compile(r"\(([^)]{3,60}?)\)\s*Analysis Report Card")
    seen, out = set(), []
    for pg in reader.pages:
        t = pg.extract_text() or ""
        for m in anchor.finditer(t):
            c = re.sub(r"\s+", " ", m.group(1)).strip()
            if c and c not in seen:
                seen.add(c); out.append(c)
    return out


def parse_hand_report(reader):
    """reader: a pypdf.PdfReader. Returns [{category,name,low,high,value,flag}]."""
    try:
        txt = _section(reader)
        if not txt:
            return []
        knownset = set(_known_items(reader))
        # Body-system names taken from THIS PDF's own detailed-page anchors, so
        # the grouping is correct for any machine (falls back to the built-in
        # list if none are found).
        cats = _detected_categories(reader) or list(CATS)
        cats = sorted(set(cats) | {"Brain"}, key=len, reverse=True)
        rows = []
        cur = None
        pos = 0
        for m in re.finditer(rf'({NUM})\s*-\s*({NUM})\s+({NUM})', txt):
            lab = txt[pos:m.start()].strip()
            pos = m.end()
            lo, hi, v = float(m.group(1)), float(m.group(2)), float(m.group(3))
            item = lab
            pre = ""
            # Among known-item suffixes of the label, prefer the shortest one
            # whose prefix is a body-system name (a new group, or a category
            # repeated on a page wrap); otherwise keep the whole label as the
            # item (covers items that start with their own category word, e.g.
            # "Skin Grease Index", "Blood Sugar Coefficient").
            cat_cand = []   # (len(k), k, category)
            whole_ok = lab in knownset
            for k in knownset:
                if lab.endswith(" " + k):
                    p = lab[:len(lab) - len(k)].strip()
                    c = next((c for c in cats if p == c or p.endswith(c)), None)
                    if c is None and "Pulse of Heart" in p:
                        c = "Pulse of Heart and Brain"
                    if c:
                        cat_cand.append((len(k), k, c))
            if cat_cand:
                _, k, c = min(cat_cand)
                item, pre = k, c
            elif whole_ok:
                # whole label is a known item; split only if it opens with a
                # body-system name different from the current group
                for c in cats:
                    if lab.startswith(c + " ") and c != cur and lab[len(c):].strip():
                        pre, item = c, lab[len(c):].strip()
                        break
            else:
                # fall back to stripping a leading category word
                for c in cats:
                    if lab.startswith(c + " "):
                        pre, item = c, lab[len(c):].strip()
                        break
            if pre:
                cur = pre
            if cur == "Brain":
                cur = "Pulse of Heart and Brain"
            item = re.sub(r"\s+", " ", item).strip()
            if item:
                flag = "HIGH" if v > hi else ("LOW" if v < lo else "OK")
                rows.append({"category": cur or "", "name": item,
                             "low": lo, "high": hi, "value": v, "flag": flag})
        # Drop duplicates (the whole-document fallback can repeat an item),
        # keeping the first time each (category, name) is seen.
        out, seen = [], set()
        for r in rows:
            k = (r["category"], r["name"])
            if k not in seen:
                seen.add(k); out.append(r)
        return out
    except Exception:
        return []
