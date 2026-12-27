"""
Default diagnostic tests for AJOSE — X-ray, scans, lab tests, and more.

These seed as Service rows (category Imaging / Laboratory / Radiology etc.)
so they appear in the nurse's "pick a test" dropdown, ready to charge for
and upload a PDF result against. Prices are starting points — the admin can
edit any of them, deactivate ones they don't offer, or add more, from the
Services page. Running this twice does NOT duplicate: existing names are
skipped.
"""

# (name, category, starting price ₦)
DEFAULT_TESTS = [
    # ── Imaging / Radiology ──
    ("X-Ray (Chest)",            "Imaging", 6000),
    ("X-Ray (Limb / Joint)",     "Imaging", 6000),
    ("X-Ray (Abdomen)",          "Imaging", 7000),
    ("X-Ray (Spine)",            "Imaging", 8000),
    ("Ultrasound Scan (Abdominal)", "Imaging", 8000),
    ("Ultrasound Scan (Pelvic)",    "Imaging", 8000),
    ("Ultrasound Scan (Obstetric / Pregnancy)", "Imaging", 10000),
    ("CT Scan",                  "Imaging", 45000),
    ("MRI Scan",                 "Imaging", 60000),
    ("ECG (Electrocardiogram)",  "Imaging", 7000),
    ("Echocardiography",         "Imaging", 15000),
    ("Mammogram",                "Imaging", 18000),
    # ── Laboratory ──
    ("Malaria Test (RDT)",       "Laboratory", 1500),
    ("Malaria Parasite (Microscopy)", "Laboratory", 2000),
    ("Blood Sugar (FBS/RBS)",    "Laboratory", 1200),
    ("Full Blood Count (FBC)",   "Laboratory", 4000),
    ("Typhoid (Widal) Test",     "Laboratory", 2500),
    ("Hepatitis B Test",         "Laboratory", 3000),
    ("Hepatitis C Test",         "Laboratory", 3000),
    ("HIV Screening",            "Laboratory", 2000),
    ("Pregnancy Test (HCG)",     "Laboratory", 1500),
    ("Urinalysis",               "Laboratory", 2000),
    ("Stool Analysis",           "Laboratory", 2000),
    ("Liver Function Test (LFT)","Laboratory", 7000),
    ("Kidney Function Test (KFT)","Laboratory", 7000),
    ("Lipid Profile",            "Laboratory", 7000),
    ("PCV / Haematocrit",        "Laboratory", 1000),
    ("Blood Group & Genotype",   "Laboratory", 2500),
    ("PSA (Prostate)",           "Laboratory", 6000),
    ("Thyroid Function Test",    "Laboratory", 12000),
    ("Pap Smear",                "Laboratory", 8000),
    ("Semen Analysis",           "Laboratory", 6000),
]


def seed_default_tests(db, Service):
    """Add any missing default tests. Returns how many were added."""
    existing = {s.name.strip().lower() for s in Service.query.all()}
    added = 0
    for name, cat, price in DEFAULT_TESTS:
        if name.strip().lower() in existing:
            continue
        db.session.add(Service(name=name, category=cat, price=price, active=True))
        added += 1
    if added:
        db.session.commit()
    return added
