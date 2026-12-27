"""Database models for EASYPLENTY POS."""
from datetime import datetime, date
from . import extensions

extensions.require_bound()
db = extensions.db
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy import Index


ROLES = ("admin", "cashier", "doctor", "nurse")


# ─────────────────────────────────────────────────────────────────────
class StaffUser(db.Model, UserMixin):
    __tablename__ = "staff_users"
    id        = db.Column(db.Integer, primary_key=True)
    username  = db.Column(db.String(50), unique=True, nullable=False, index=True)
    password  = db.Column(db.String(255), nullable=False)
    role      = db.Column(db.String(20), nullable=False, index=True)
    full_name = db.Column(db.String(120), nullable=False)
    email     = db.Column(db.String(160), index=True)   # for email password reset
    active    = db.Column(db.Boolean, default=True, nullable=False)
    created_at= db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at= db.Column(db.DateTime, default=datetime.utcnow)  # for cloud sync (newest wins)
    # Security-question recovery (lower-cased answers, not hashed — these are
    # NOT considered secrets, just memory aids for the user)
    sec_q1    = db.Column(db.String(200))
    sec_a1    = db.Column(db.String(120))
    sec_q2    = db.Column(db.String(200))
    sec_a2    = db.Column(db.String(120))
    # Quick-unlock PIN (hashed). Lets staff open the app with a short PIN or the
    # phone fingerprint instead of typing the full password each time.
    pin_hash  = db.Column(db.String(255))
    # First-time setup: when true, the staff member must add an email and set a
    # new password before using the app. Set when the admin creates them or
    # resets their password, and cleared once they complete the setup.
    must_setup = db.Column(db.Boolean, default=False, nullable=False)

    def get_id(self):
        return f"staff:{self.id}"

    def set_password(self, raw):
        self.password = generate_password_hash(raw)

    def check_password(self, raw):
        return check_password_hash(self.password, raw)

    def set_pin(self, pin):
        pin = (pin or "").strip()
        self.pin_hash = generate_password_hash(pin) if pin else None

    def check_pin(self, pin):
        pin = (pin or "").strip()
        return bool(self.pin_hash) and bool(pin) and check_password_hash(self.pin_hash, pin)

    @property
    def has_pin(self):
        return bool(self.pin_hash)

    @property
    def is_active(self):
        return self.active

    @staticmethod
    def normalize_answer(a):
        return (a or "").strip().lower()

    def check_security_answers(self, a1, a2):
        if not (self.sec_a1 and self.sec_a2):
            return False
        return (StaffUser.normalize_answer(a1) == self.sec_a1 and
                StaffUser.normalize_answer(a2) == self.sec_a2)


# ─────────────────────────────────────────────────────────────────────
class Patient(db.Model):
    __tablename__ = "patients"
    id           = db.Column(db.Integer, primary_key=True)
    patient_code = db.Column(db.String(20), unique=True, nullable=False, index=True)
    # Identity
    full_name    = db.Column(db.String(120), nullable=False, index=True)
    date_of_birth= db.Column(db.Date)
    age          = db.Column(db.Integer)            # kept for backward-compat / when DOB unknown
    sex          = db.Column(db.String(8))
    marital_status = db.Column(db.String(20))       # Single / Married / Widowed / Divorced
    occupation   = db.Column(db.String(80))
    religion     = db.Column(db.String(40))
    tribe        = db.Column(db.String(40))
    state_of_origin = db.Column(db.String(40))
    # Contact
    phone        = db.Column(db.String(30), index=True)
    address      = db.Column(db.String(255))
    # Next of kin
    nok_name     = db.Column(db.String(120))
    nok_phone    = db.Column(db.String(30))
    nok_relationship = db.Column(db.String(40))
    # Medical background
    blood_group  = db.Column(db.String(8))          # A+ / A- / B+ / B- / AB+ / AB- / O+ / O-
    genotype     = db.Column(db.String(8))          # AA / AS / SS / AC / SC
    allergies    = db.Column(db.Text)               # free text — shown as red banner
    chronic_conditions = db.Column(db.Text)         # HTN / DM / asthma / etc
    current_medications = db.Column(db.Text)
    past_surgeries = db.Column(db.Text)
    family_history = db.Column(db.Text)
    smokes       = db.Column(db.String(10))         # No / Former / Current
    drinks_alcohol = db.Column(db.String(10))       # No / Occasional / Regular
    # Insurance
    hmo_name     = db.Column(db.String(80))
    hmo_number   = db.Column(db.String(40))
    payment_plan = db.Column(db.String(20))         # Self / HMO / Family / Other
    # Audit
    created_at   = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    created_by   = db.Column(db.Integer, db.ForeignKey("staff_users.id"))

    @property
    def computed_age(self):
        """Age from DOB if set, otherwise the manually-entered age."""
        if self.date_of_birth:
            today = date.today()
            return today.year - self.date_of_birth.year - (
                (today.month, today.day) < (self.date_of_birth.month, self.date_of_birth.day)
            )
        return self.age

    @property
    def has_allergy_alert(self):
        return bool((self.allergies or "").strip())


# ─────────────────────────────────────────────────────────────────────
class Visit(db.Model):
    __tablename__ = "visits"
    id          = db.Column(db.Integer, primary_key=True)
    patient_id  = db.Column(db.Integer, db.ForeignKey("patients.id"), nullable=False, index=True)
    visit_date  = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    status      = db.Column(db.String(30), default="WAITING_NURSE", nullable=False, index=True)
    nurse_id    = db.Column(db.Integer, db.ForeignKey("staff_users.id"))
    doctor_id   = db.Column(db.Integer, db.ForeignKey("staff_users.id"))
    cashier_id  = db.Column(db.Integer, db.ForeignKey("staff_users.id"))
    complaint   = db.Column(db.Text)
    total_paid  = db.Column(db.Float, default=0.0)
    kind        = db.Column(db.String(12), default="register", index=True)  # register | recheck
    sent_doctor_at  = db.Column(db.DateTime)   # when the nurse sent it to the doctor
    doctor_seen_at  = db.Column(db.DateTime)   # when the doctor first opened it (read tick)

    patient = db.relationship("Patient", backref="visits", lazy=True)


# ─────────────────────────────────────────────────────────────────────
class Vital(db.Model):
    __tablename__ = "vitals"
    id             = db.Column(db.Integer, primary_key=True)
    visit_id       = db.Column(db.Integer, db.ForeignKey("visits.id", ondelete="CASCADE"),
                               nullable=False, index=True)
    temperature    = db.Column(db.Float)
    blood_pressure = db.Column(db.String(20))
    pulse          = db.Column(db.Integer)            # bpm
    respiratory_rate = db.Column(db.Integer)          # breaths/min
    spo2           = db.Column(db.Integer)            # %
    blood_sugar    = db.Column(db.Float)              # mg/dL
    weight         = db.Column(db.Float)              # kg
    height         = db.Column(db.Float)              # cm
    pain_scale     = db.Column(db.Integer)            # 0–10
    triage_level   = db.Column(db.String(15))         # Emergency / Urgent / Routine
    arrival_mode   = db.Column(db.String(20))         # Walk-in / Referral / Ambulance
    lmp_date       = db.Column(db.Date)               # last menstrual period (women)
    pregnancy_status = db.Column(db.String(15))       # No / Yes / Unsure / N/A
    notes          = db.Column(db.Text)
    taken_at       = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    nurse_id       = db.Column(db.Integer, db.ForeignKey("staff_users.id"))

    @property
    def bmi(self):
        if self.weight and self.height and self.height > 0:
            h_m = self.height / 100.0
            return round(self.weight / (h_m * h_m), 1)
        return None

    @property
    def bmi_category(self):
        b = self.bmi
        if b is None: return ""
        if b < 18.5:  return "Underweight"
        if b < 25:    return "Normal"
        if b < 30:    return "Overweight"
        return "Obese"


# ─────────────────────────────────────────────────────────────────────
class Prescription(db.Model):
    __tablename__ = "prescriptions"
    id           = db.Column(db.Integer, primary_key=True)
    visit_id     = db.Column(db.Integer, db.ForeignKey("visits.id", ondelete="CASCADE"),
                             nullable=False, index=True)
    diagnosis    = db.Column(db.Text)
    prescription = db.Column(db.Text)
    doctor_id    = db.Column(db.Integer, db.ForeignKey("staff_users.id"))
    created_at   = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    # Drug prescription → cashier flow:
    # DRAFT (not sent), WAITING_CASHIER (sent, awaiting payment), PAID, CANCELLED
    status       = db.Column(db.String(20), default="DRAFT", index=True)
    sale_id      = db.Column(db.Integer, db.ForeignKey("sales.id"))
    paid_at      = db.Column(db.DateTime)
    items        = db.relationship("PrescriptionItem", backref="prescription",
                                   cascade="all, delete-orphan", lazy="selectin")


class PrescriptionItem(db.Model):
    """One prescribed drug line, tied to a body system from the report."""
    __tablename__ = "prescription_items"
    id              = db.Column(db.Integer, primary_key=True)
    prescription_id = db.Column(db.Integer,
                                db.ForeignKey("prescriptions.id", ondelete="CASCADE"),
                                nullable=False, index=True)
    stock_id        = db.Column(db.Integer, db.ForeignKey("stock.id"))
    drug_name       = db.Column(db.String(120), nullable=False)   # snapshot
    body_system     = db.Column(db.String(160))
    unit            = db.Column(db.String(10), default="BOTTLE")  # BOTTLE / PIECE  (prescribed)
    qty             = db.Column(db.Integer, default=1, nullable=False)              # prescribed qty
    unit_price      = db.Column(db.Float, default=0.0, nullable=False)              # prescribed price
    dosage          = db.Column(db.String(160))
    # What the cashier actually dispensed at payment (kept so doctor/admin can
    # see when a prescription was adjusted). None until the sale is taken.
    dispensed_qty        = db.Column(db.Integer)
    dispensed_unit       = db.Column(db.String(10))
    dispensed_unit_price = db.Column(db.Float)


# ─────────────────────────────────────────────────────────────────────
class Stock(db.Model):
    __tablename__ = "stock"
    id              = db.Column(db.Integer, primary_key=True)
    name            = db.Column(db.String(120), unique=True, nullable=False, index=True)
    category        = db.Column(db.String(60), index=True)
    bottle_qty      = db.Column(db.Integer, default=0, nullable=False)
    pcs_per_bottle  = db.Column(db.Integer, default=1, nullable=False)
    piece_qty       = db.Column(db.Integer, default=0, nullable=False)
    unit_price      = db.Column(db.Float, default=0.0, nullable=False)   # selling price per bottle
    piece_price     = db.Column(db.Float, default=0.0, nullable=False)   # selling price per piece
    cost_price      = db.Column(db.Float, default=0.0, nullable=False)   # cost per bottle
    splittable      = db.Column(db.Boolean, default=True, nullable=False)
    reorder_level   = db.Column(db.Integer, default=5)
    expiry_date     = db.Column(db.Date)
    active          = db.Column(db.Boolean, default=True, nullable=False)
    notes           = db.Column(db.Text)   # free-form: AJOSE legacy fields, suppliers, etc.
    updated_at      = db.Column(db.DateTime, default=datetime.utcnow)  # for cloud sync (newest wins)

    @property
    def total_pieces(self):
        return (self.bottle_qty or 0) * (self.pcs_per_bottle or 1) + (self.piece_qty or 0)

    @property
    def cost_value(self):
        return (self.bottle_qty or 0) * (self.cost_price or 0)

    @property
    def sell_value(self):
        return (self.bottle_qty or 0) * (self.unit_price or 0) + \
               (self.piece_qty or 0) * (self.piece_price or 0)

    @property
    def profit_value(self):
        return self.sell_value - self.cost_value


# ─────────────────────────────────────────────────────────────────────
class Service(db.Model):
    __tablename__ = "services"
    id       = db.Column(db.Integer, primary_key=True)
    name     = db.Column(db.String(120), unique=True, nullable=False)
    price    = db.Column(db.Float, default=0.0, nullable=False)
    category = db.Column(db.String(60))
    active   = db.Column(db.Boolean, default=True, nullable=False)


# ─────────────────────────────────────────────────────────────────────
class Sale(db.Model):
    __tablename__ = "sales"
    id             = db.Column(db.Integer, primary_key=True)
    visit_id       = db.Column(db.Integer, db.ForeignKey("visits.id"))
    cashier_id     = db.Column(db.Integer, db.ForeignKey("staff_users.id"), index=True)
    total          = db.Column(db.Float, nullable=False)
    payment_method = db.Column(db.String(20), default="CASH", nullable=False)
    # SPLIT-PAYMENT fields — populated when payment_method='SPLIT' (or filled
    # optionally on any sale). The receipt shows both lines and the reports
    # attribute each portion to its own method.
    cash_paid      = db.Column(db.Float, default=0.0)   # portion paid in cash
    transfer_paid  = db.Column(db.Float, default=0.0)   # portion paid via transfer
    card_paid      = db.Column(db.Float, default=0.0)   # portion paid on card
    pos_paid       = db.Column(db.Float, default=0.0)   # portion paid on POS terminal
    change_given   = db.Column(db.Float, default=0.0)   # if customer overpaid in cash
    receipt_no     = db.Column(db.String(30), unique=True, nullable=False)
    created_at     = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    # When importing from old AJOSE, the source DB stored a cashier *name*
    # but no FK. We keep the name here so admin can later reassign.
    legacy_cashier_name = db.Column(db.String(80))

    items   = db.relationship("SaleItem", backref="sale", lazy=True,
                              cascade="all, delete-orphan")
    cashier = db.relationship("StaffUser", foreign_keys=[cashier_id])
    visit   = db.relationship("Visit", foreign_keys=[visit_id])
    returns = db.relationship("SaleReturn", backref="sale", lazy=True,
                              cascade="all, delete-orphan")


# ─────────────────────────────────────────────────────────────────────
class SaleItem(db.Model):
    __tablename__ = "sale_items"
    id         = db.Column(db.Integer, primary_key=True)
    sale_id    = db.Column(db.Integer, db.ForeignKey("sales.id", ondelete="CASCADE"),
                           nullable=False, index=True)
    item_type  = db.Column(db.String(20), nullable=False)   # STOCK | SERVICE
    item_id    = db.Column(db.Integer)
    kind       = db.Column(db.String(10))                   # BOTTLE | PIECE (for STOCK only)
    name       = db.Column(db.String(120), nullable=False)
    qty        = db.Column(db.Integer, nullable=False)
    unit_price = db.Column(db.Float, nullable=False)
    cost_price = db.Column(db.Float, default=0.0)
    subtotal   = db.Column(db.Float, nullable=False)


# ─────────────────────────────────────────────────────────────────────
class Setting(db.Model):
    __tablename__ = "settings"
    key   = db.Column(db.String(60), primary_key=True)
    value = db.Column(db.Text)


# ─────────────────────────────────────────────────────────────────────
class Message(db.Model):
    __tablename__ = "messages"
    id              = db.Column(db.Integer, primary_key=True)
    sender_id       = db.Column(db.Integer, db.ForeignKey("staff_users.id"), nullable=False)
    recipient_id    = db.Column(db.Integer, db.ForeignKey("staff_users.id"), nullable=False, index=True)
    body            = db.Column(db.Text)
    audio_path      = db.Column(db.String(255))
    duration_seconds= db.Column(db.Float)
    created_at      = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    delivered_at    = db.Column(db.DateTime)   # when recipient's browser saw it
    read_at         = db.Column(db.DateTime)   # when recipient opened the thread

    sender    = db.relationship("StaffUser", foreign_keys=[sender_id])
    recipient = db.relationship("StaffUser", foreign_keys=[recipient_id])

    @property
    def status(self):
        """Return 'seen' / 'delivered' / 'sent' for tick rendering."""
        if self.read_at:      return "seen"
        if self.delivered_at: return "delivered"
        return "sent"

# Composite index for fast thread queries
Index("ix_msg_pair", Message.sender_id, Message.recipient_id, Message.id)
Index("ix_msg_unread", Message.recipient_id, Message.read_at)


# ─────────────────────────────────────────────────────────────────────
class AuditLog(db.Model):
    __tablename__ = "audit_log"
    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey("staff_users.id"))
    action     = db.Column(db.String(60), nullable=False)
    details    = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)


# ─────────────────────── PARTNERSHIP ───────────────────────
class Partner(db.Model):
    """A capital partner in the business (excludes the owner unless the
    owner also contributed capital and is recorded here as is_owner=True)."""
    __tablename__ = "partners"
    id          = db.Column(db.Integer, primary_key=True)
    name        = db.Column(db.String(120), nullable=False)
    capital     = db.Column(db.Float, default=0.0, nullable=False)
    is_owner    = db.Column(db.Boolean, default=False, nullable=False)
    phone       = db.Column(db.String(40))
    note        = db.Column(db.Text)
    joined_date = db.Column(db.Date)
    active      = db.Column(db.Boolean, default=True, nullable=False)
    created_at  = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class ProfitShare(db.Model):
    """A saved profit-split calculation for a given accounting period."""
    __tablename__ = "profit_shares"
    id            = db.Column(db.Integer, primary_key=True)
    period_label  = db.Column(db.String(80))          # e.g. "May 2026"
    period_from   = db.Column(db.Date)
    period_to     = db.Column(db.Date)
    net_profit    = db.Column(db.Float, nullable=False)
    reinvest_pct  = db.Column(db.Float, default=0.0)   # % retained before split
    owner_pct     = db.Column(db.Float, default=50.0)  # founder share %
    owner_capital_included = db.Column(db.Boolean, default=False)
    breakdown_json = db.Column(db.Text)                # full computed split
    created_by    = db.Column(db.Integer, db.ForeignKey("staff_users.id"))
    created_at    = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)


class Expense(db.Model):
    """A real business expense — rent, salaries, materials, utilities, etc.
    Used to compute accurate net profit per period."""
    __tablename__ = "expenses"
    id          = db.Column(db.Integer, primary_key=True)
    spent_on    = db.Column(db.Date, nullable=False, index=True)
    category    = db.Column(db.String(60))      # Rent / Salaries / Utilities / Stock / Other
    amount      = db.Column(db.Float, nullable=False, default=0.0)
    note        = db.Column(db.String(255))
    created_by  = db.Column(db.Integer, db.ForeignKey("staff_users.id"))
    created_at  = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class RiskEntry(db.Model):
    """A movement in the Risk Fund — money set aside (kind='SET_ASIDE')
    before profit-splitting, or money withdrawn (kind='WITHDRAW') to cover
    a loss/emergency. The running balance = sum of set-asides − withdrawals."""
    __tablename__ = "risk_entries"
    id          = db.Column(db.Integer, primary_key=True)
    entry_date  = db.Column(db.Date, nullable=False, index=True)
    kind        = db.Column(db.String(20), nullable=False, default="SET_ASIDE")  # SET_ASIDE | WITHDRAW
    amount      = db.Column(db.Float, nullable=False, default=0.0)
    period_label= db.Column(db.String(80))     # which period it relates to
    note        = db.Column(db.String(255))
    created_by  = db.Column(db.Integer, db.ForeignKey("staff_users.id"))
    created_at  = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class ParkedCart(db.Model):
    """A walk-in cart the cashier has 'parked' to serve another customer.
    Cart items are stored as JSON so a cashier can juggle 3-4 customers at
    once without losing track. Resumed with one click."""
    __tablename__ = "parked_carts"
    id          = db.Column(db.Integer, primary_key=True)
    cashier_id  = db.Column(db.Integer, db.ForeignKey("staff_users.id"),
                            nullable=False, index=True)
    label       = db.Column(db.String(80), nullable=False)   # customer name / description
    items_json  = db.Column(db.Text, nullable=False)         # cart contents as JSON
    total       = db.Column(db.Float, default=0.0)
    note        = db.Column(db.String(255))
    created_at  = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


# ═══════════════════════ WEBSITE MANAGEMENT ═════════════════════════
# These belong to the PUBLIC website (contact form + daily posts), managed
# by the admin through the website-admin area. Separate from clinic data.

class ContactMessage(db.Model):
    """A message a visitor sent through the public homepage contact form."""
    __tablename__ = "contact_messages"
    id          = db.Column(db.Integer, primary_key=True)
    name        = db.Column(db.String(120), nullable=False)
    contact     = db.Column(db.String(160))          # phone or email they gave
    email       = db.Column(db.String(160))          # parsed email, if any (for reply)
    body        = db.Column(db.Text, nullable=False)
    created_at  = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    is_read     = db.Column(db.Boolean, default=False, nullable=False)
    # reply
    reply_body    = db.Column(db.Text)
    replied_at    = db.Column(db.DateTime)
    replied_by    = db.Column(db.Integer)            # StaffUser.id
    reply_emailed = db.Column(db.Boolean, default=False, nullable=False)


class SitePost(db.Model):
    """A daily update/post published to the public website."""
    __tablename__ = "site_posts"
    id          = db.Column(db.Integer, primary_key=True)
    title       = db.Column(db.String(200), nullable=False)
    body        = db.Column(db.Text, nullable=False)
    author_id   = db.Column(db.Integer)              # StaffUser.id
    author_name = db.Column(db.String(120))
    published   = db.Column(db.Boolean, default=True, nullable=False)
    created_at  = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)


# ═══════════════════════════ LAB TESTS ══════════════════════════════
# A test a patient pays for, the nurse conducts, and uploads a PDF result.
# Flow: nurse orders -> records payment (creates a Sale) -> uploads PDF.
# Admin can view/download every result.

class TestRecord(db.Model):
    __tablename__ = "test_records"
    id          = db.Column(db.Integer, primary_key=True)
    patient_id  = db.Column(db.Integer, db.ForeignKey("patients.id"), nullable=False, index=True)
    visit_id    = db.Column(db.Integer, db.ForeignKey("visits.id"))      # optional link
    test_name   = db.Column(db.String(160), nullable=False)
    price       = db.Column(db.Float, default=0.0, nullable=False)
    # payment
    is_paid       = db.Column(db.Boolean, default=False, nullable=False, index=True)
    payment_method= db.Column(db.String(20))            # CASH / TRANSFER
    sale_id       = db.Column(db.Integer, db.ForeignKey("sales.id"))  # the recorded sale
    paid_at       = db.Column(db.DateTime)
    # result
    pdf_filename  = db.Column(db.String(255))           # stored file name
    pdf_original  = db.Column(db.String(255))           # name the nurse uploaded
    # A copy of the uploaded file kept in the database, so its download link
    # keeps working online (where the uploads folder is wiped on restart). On
    # the local PC the file on disk is used; this is the fallback the link uses.
    pdf_blob      = db.Column(db.LargeBinary)
    pdf_mime      = db.Column(db.String(80))
    # Google Drive file id, used online: the scan lives in Drive (not Neon), and
    # the download link fetches it from there. Empty on the PC (file is on disk).
    drive_file_id = db.Column(db.String(80))
    result_at     = db.Column(db.DateTime)
    # who / when (uploaded by nurse OR doctor)
    nurse_id      = db.Column(db.Integer)
    nurse_name    = db.Column(db.String(120))
    uploaded_role = db.Column(db.String(20))            # 'nurse' or 'doctor'
    # auto-extraction (e.g. Quantum analyzer reports)
    extracted_summary = db.Column(db.Text)              # human-readable summary
    abnormal_count    = db.Column(db.Integer)           # how many readings out of range
    measurements_json = db.Column(db.Text)              # all items [{name,low,high,value,flag}] for trends
    hand_json         = db.Column(db.Text)              # cached Hand-analysis rows (parsed once, reused for speed)
    report_identity   = db.Column(db.Text)              # {name,sex,age,height} read from the report, for the same-person guard
    report_sig        = db.Column(db.String(40), index=True)  # fingerprint (testing time + values) to stop the same report twice
    created_at  = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    patient = db.relationship("Patient", foreign_keys=[patient_id])

    @property
    def status(self):
        if self.pdf_filename:
            return "RESULT READY"
        if self.is_paid:
            return "PAID — AWAITING RESULT"
        return "UNPAID"


class ParkedCase(db.Model):
    """A patient a nurse or doctor has 'parked' to attend to someone else —
    exactly like the cashier's parked cart, but for clinical work. Resumed
    with one click, which reopens that patient. Each staff member sees only
    their own parked cases."""
    __tablename__ = "parked_cases"
    id          = db.Column(db.Integer, primary_key=True)
    staff_id    = db.Column(db.Integer, db.ForeignKey("staff_users.id"),
                            nullable=False, index=True)
    role        = db.Column(db.String(20))                 # 'nurse' or 'doctor'
    patient_id  = db.Column(db.Integer, db.ForeignKey("patients.id"))
    visit_id    = db.Column(db.Integer, db.ForeignKey("visits.id"))
    label       = db.Column(db.String(120), nullable=False)  # patient name / what
    note        = db.Column(db.String(255))                  # where they left off
    created_at  = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    patient = db.relationship("Patient", foreign_keys=[patient_id])


# ═══════════════════════════ RETURNS / REFUNDS ══════════════════════
# Same-day returns on a cashier's own receipt (admin may return on any).
# A SaleReturn is one return event against a Sale; ReturnItems are the
# lines coming back. Returned STOCK is added back to inventory; the refund
# is recorded so earnings can be shown net of refunds.

class SaleReturn(db.Model):
    __tablename__ = "sale_returns"
    id             = db.Column(db.Integer, primary_key=True)
    sale_id        = db.Column(db.Integer, db.ForeignKey("sales.id"), nullable=False, index=True)
    return_no      = db.Column(db.String(30), unique=True, nullable=False)
    cashier_id     = db.Column(db.Integer, db.ForeignKey("staff_users.id"), index=True)
    reason         = db.Column(db.String(255))
    customer_phone = db.Column(db.String(40))
    refund_method  = db.Column(db.String(20), default="CASH")   # CASH|TRANSFER|CARD|POS
    total          = db.Column(db.Float, default=0.0, nullable=False)   # amount refunded
    cost           = db.Column(db.Float, default=0.0)                   # cost of returned goods
    created_at     = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)

    items   = db.relationship("ReturnItem", backref="sale_return", lazy=True,
                              cascade="all, delete-orphan")
    cashier = db.relationship("StaffUser", foreign_keys=[cashier_id])


class ReturnItem(db.Model):
    __tablename__ = "return_items"
    id           = db.Column(db.Integer, primary_key=True)
    return_id    = db.Column(db.Integer, db.ForeignKey("sale_returns.id", ondelete="CASCADE"),
                             nullable=False, index=True)
    sale_item_id = db.Column(db.Integer, db.ForeignKey("sale_items.id"), index=True)
    name         = db.Column(db.String(120), nullable=False)
    qty          = db.Column(db.Integer, nullable=False)
    unit_price   = db.Column(db.Float, nullable=False)
    cost_price   = db.Column(db.Float, default=0.0)
    subtotal     = db.Column(db.Float, nullable=False)


class IdemKey(db.Model):
    """Idempotency keys for offline-queued submissions.

    When the phone is offline, the app saves a form with a one-time token and
    sends it later. If a send half-succeeds (the PC saved it but the phone did
    not get the reply) the phone sends again; this table lets the server see
    the token was already handled and skip it, so nothing is saved twice."""
    __tablename__ = "idem_keys"
    token      = db.Column(db.String(64), primary_key=True)
    route      = db.Column(db.String(160))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False, index=True)
    # When an offline register token creates a patient/visit, remember them so a
    # later offline vital or consultation for the same new patient can attach to
    # the right visit after it reaches the PC.
    created_patient_id = db.Column(db.Integer)
    created_visit_id   = db.Column(db.Integer)


class WebAuthnCredential(db.Model):
    """A Windows Hello (or other passkey) credential for a staff member, so they
    can unlock the app on the PC with the system PIN, face or fingerprint. Only
    the public key and a counter are kept; the biometric never leaves the PC."""
    __tablename__ = "webauthn_credentials"
    id            = db.Column(db.Integer, primary_key=True)
    user_id       = db.Column(db.Integer, index=True, nullable=False)
    credential_id = db.Column(db.String(500), unique=True, nullable=False)  # base64url
    public_key    = db.Column(db.Text, nullable=False)                      # base64url
    sign_count    = db.Column(db.Integer, default=0)
    label         = db.Column(db.String(80))
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)
