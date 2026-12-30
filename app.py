from flask import Flask, request, jsonify, session, send_from_directory, send_file
from flask_cors import CORS
import psycopg2
import psycopg2.extras
import hashlib
import os
import json
import secrets
import re
import io
from datetime import datetime, date
import cloudinary
import cloudinary.uploader
import cloudinary.utils
import requests as req_lib
import base64
import time
import mimetypes
import threading
import shutil
import subprocess
import tempfile
import statistics
from urllib.parse import urlparse
from cryptography.fernet import Fernet, InvalidToken
from reportlab.lib.pagesizes import letter, landscape
from reportlab.lib.units import inch
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak, HRFlowable
from reportlab.lib.enums import TA_CENTER
from reportlab.pdfgen import canvas as pdfcanvas
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, BooleanObject

app = Flask(__name__, static_folder='static')
app.secret_key = os.environ.get('SECRET_KEY', 'bloombooks-dev-key')
CORS(app, supports_credentials=True)

DATABASE_URL = os.environ.get('DATABASE_URL', '')

# ─── Cloudinary config ───────────────────────────────────────────────────────
cloudinary.config(
    cloud_name=os.environ.get('CLOUDINARY_CLOUD_NAME', ''),
    api_key=os.environ.get('CLOUDINARY_API_KEY', ''),
    api_secret=os.environ.get('CLOUDINARY_API_SECRET', '')
)

# ─── Contractor field-level encryption ─────────────────────────────────────────
# SSNs/EINs and bank account/routing numbers are encrypted at rest with Fernet
# (AES-128-CBC + HMAC). Set CONTRACTOR_ENCRYPTION_KEY in production — generate one
# with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# If it's not set, a key is derived from SECRET_KEY so local/dev still works, but
# that fallback is NOT safe for production (it means anyone with SECRET_KEY can
# decrypt contractor data — always set a dedicated key on Railway).
_contractor_cipher = None
def get_cipher():
    global _contractor_cipher
    if _contractor_cipher is not None:
        return _contractor_cipher
    key = os.environ.get('CONTRACTOR_ENCRYPTION_KEY', '').strip()
    if key:
        _contractor_cipher = Fernet(key.encode())
    else:
        print("[CONTRACTORS] WARNING: CONTRACTOR_ENCRYPTION_KEY is not set. Falling back to a "
              "key derived from SECRET_KEY. Set CONTRACTOR_ENCRYPTION_KEY as its own env var "
              "before storing real SSNs/EINs or bank details in production.")
        digest = hashlib.sha256(app.secret_key.encode()).digest()
        _contractor_cipher = Fernet(base64.urlsafe_b64encode(digest))
    return _contractor_cipher

def encrypt_value(plain):
    """Encrypt a sensitive string for storage. Returns None for empty input."""
    if plain is None or str(plain).strip() == '':
        return None
    return get_cipher().encrypt(str(plain).encode()).decode()

def decrypt_value(token):
    """Decrypt a value previously produced by encrypt_value. Returns None on failure."""
    if not token:
        return None
    try:
        return get_cipher().decrypt(token.encode()).decode()
    except (InvalidToken, Exception):
        return None

def last4(value):
    """Last 4 alphanumeric characters of a value, for safe display (e.g. ***-**-1234)."""
    if not value:
        return ''
    digits = ''.join(ch for ch in str(value) if ch.isalnum())
    return digits[-4:] if len(digits) >= 4 else digits

def verify_password(user, password):
    return bool(password) and hash_pw(password) == user['password']

# ─── Email config ─────────────────────────────────────────────────────────────
RESEND_API_KEY = os.environ.get('RESEND_API_KEY', '')
FROM_EMAIL     = os.environ.get('FROM_EMAIL', 'BloomBooks <info@hwtco.org>')
APP_URL        = os.environ.get('APP_URL', 'http://localhost:5001')
ORG_NAME       = os.environ.get('ORG_NAME', 'Horizon West Theater Company')

# ─── Database ─────────────────────────────────────────────────────────────────
class DBWrapper:
    """Wraps a psycopg2 connection to behave like sqlite3 — conn.execute() returns cursor."""
    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=None):
        # Fix any remaining ? placeholders just in case
        sql = sql.replace('?', '%s')
        c = self._conn.cursor()
        c.execute(sql, params or ())
        return c

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()

    def cursor(self):
        return self._conn.cursor()

def get_db():
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor)
    return DBWrapper(conn)

DEFAULT_AGREEMENT_TEMPLATE = """INDEPENDENT CONTRACTOR AGREEMENT

This Independent Contractor Agreement ("Agreement") is entered into as of {{effective_date}} between {{org_name}} ("Organization") and {{contractor_name}}{{business_name_suffix}} ("Contractor").

1. SERVICES
Contractor agrees to provide the following services to the Organization: {{scope}}

2. TERM
This Agreement begins on {{start_date}} and ends on {{end_date}}, unless terminated earlier as provided below.

3. COMPENSATION
The Organization agrees to pay Contractor {{rate}}. Payment terms: {{payment_terms}}

4. INDEPENDENT CONTRACTOR STATUS
Contractor is an independent contractor, not an employee of the Organization. Contractor is responsible for their own taxes, insurance, and benefits. Nothing in this Agreement creates a partnership, joint venture, or employment relationship.

5. TERMINATION
Either party may terminate this Agreement with written notice if the other party materially breaches its terms and fails to cure the breach within a reasonable time after notice.

6. CONFIDENTIALITY
Contractor agrees to keep confidential any non-public information about the Organization's operations, participants, donors, or finances learned in the course of providing services, both during and after this engagement.

7. OWNERSHIP OF WORK PRODUCT
Any materials, creative work, or deliverables created by Contractor specifically for the Organization under this Agreement belong to the Organization upon payment in full, unless otherwise agreed in writing.

8. INDEMNIFICATION
Each party agrees to be responsible for its own acts and omissions in connection with this Agreement.

9. GOVERNING LAW
This Agreement is governed by the laws of the State of Florida.

10. ENTIRE AGREEMENT
This Agreement represents the entire understanding between the parties regarding its subject matter and supersedes any prior discussions or agreements.

By signing below, both parties agree to the terms of this Agreement.
"""


INSTRUCTOR_AGREEMENT_TEMPLATE = """INSTRUCTOR AGREEMENT

This Instructor Agreement is between Horizon West Theater Company ("HWTC") and the instructor identified below ("Instructor") for the class or workshop described in this agreement.

Instructor Name: {{contractor_name}}
Class/Workshop: {{class_workshop}}
Date(s): {{class_dates}}
Location: {{location}}
Instructor Compensation: {{rate}}

1. INSTRUCTIONAL SERVICES
The Instructor agrees to provide instruction for the class or workshop listed above.

Horizon West Theater Company will provide the facility, establish the available class schedule in coordination with the Instructor, manage participant registration, collect registration fees, and provide reasonable administrative support for the class.

The Instructor is being engaged for their individual knowledge, experience, skills, and expertise in the subject matter. The Instructor will independently develop or select the curriculum, lesson content, activities, and methods of instruction used for the class.

HWTC may establish general program requirements relating to participant safety, appropriate conduct, facility use, class length, age group, and the general description or purpose of the class but will not direct the Instructor's day-to-day instructional methods or curriculum.

2. COMPENSATION
The Instructor will receive the compensation listed above for providing the agreed-upon instructional services. Unless otherwise agreed upon, HWTC's standard instructor compensation is an amount equal to the registration fee charged for one participant in the class or workshop. Compensation is for instructional services only and is separate from any unpaid volunteer, board, committee, or other service the Instructor may provide to Horizon West Theater Company.

3. INDEPENDENT INSTRUCTIONAL RELATIONSHIP
The Instructor is engaged to provide instructional services for the specific class or workshop described in this agreement. The Instructor is free to provide similar instructional or professional services to other organizations or individuals. This agreement does not guarantee or require any future teaching engagements with HWTC. The Instructor is responsible for determining the manner and method of instruction and is not entitled to employee benefits from HWTC. The parties intend for the Instructor to provide these services as an independent contractor. The Instructor is responsible for any taxes or other obligations applicable to compensation received under this agreement.

4. INSTRUCTOR CURRICULUM & MATERIALS
The Instructor retains ownership of any original curriculum, lesson plans, exercises, choreography, instructional materials, techniques, or other materials created or developed independently by the Instructor and used in connection with the class.

The Instructor is providing Horizon West Theater Company with their individual knowledge, experience, skills, and instructional services for the limited purpose of conducting the class or workshop described in this agreement.

Unless separately agreed to in writing, the Instructor's curriculum and original instructional materials do not become the property of Horizon West Theater Company as a result of teaching the class.

The Instructor grants HWTC permission to use any materials provided by the Instructor as reasonably necessary to administer and conduct the specific class or workshop covered by this agreement. This permission does not authorize HWTC to reproduce, distribute, sell, or use the Instructor's curriculum to conduct future classes without the Instructor's permission.

The Instructor is responsible for ensuring that materials they provide or incorporate into their curriculum are either their own, appropriately licensed, or otherwise permitted for their intended use.

5. SAFETY & CONDUCT
The Instructor agrees to conduct the class in a safe, professional, and respectful manner and to follow applicable HWTC policies regarding participant safety, facility use, and conduct.

The Instructor will promptly communicate any safety concerns, participant incidents, or other significant issues arising during the class to an appropriate HWTC representative.

6. CANCELLATION OR CHANGES
If the Instructor is unable to teach the scheduled class, they agree to notify HWTC as soon as reasonably possible.

HWTC may cancel or reschedule a class due to enrollment, facility availability, safety concerns, weather, or other circumstances. If a class is canceled before instructional services are provided, instructor compensation may be adjusted accordingly.

7. VOLUNTEER OR BOARD SERVICE
If the Instructor also serves as a volunteer, committee member, officer, or member of the Board of Directors of Horizon West Theater Company, this agreement applies only to the paid instructional services described above. Any other volunteer or board service remains separate and uncompensated unless specifically authorized by HWTC.

AGREEMENT
By signing below, both parties acknowledge and agree to the terms above.

Horizon West Theater Company
Authorized Representative: {{org_rep_name}}
Approved: {{effective_date}}

Instructor
The Instructor's typed signature and signing date are captured electronically at the end of this document.
"""


def init_db():
    conn = get_db()
    c = conn.cursor()

    c.execute('''
    CREATE TABLE IF NOT EXISTS bb_users (
        id                SERIAL PRIMARY KEY,
        name              TEXT NOT NULL,
        email             TEXT UNIQUE NOT NULL,
        password          TEXT NOT NULL,
        role              TEXT NOT NULL DEFAULT 'volunteer',
        training_complete INTEGER DEFAULT 0,
        created_at        TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')
    c.execute("ALTER TABLE bb_users ADD COLUMN IF NOT EXISTS can_submit_org_level INTEGER DEFAULT 0")

    c.execute('''
    CREATE TABLE IF NOT EXISTS bb_budgets (
        id           SERIAL PRIMARY KEY,
        name         TEXT NOT NULL,
        area         TEXT NOT NULL,
        season       TEXT NOT NULL,
        total_amount REAL NOT NULL,
        spent        REAL DEFAULT 0,
        is_active    INTEGER DEFAULT 1,
        created_at   TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')

    c.execute('''
    CREATE TABLE IF NOT EXISTS bb_purchase_requests (
        id                 SERIAL PRIMARY KEY,
        type               TEXT NOT NULL DEFAULT 'pre_approval',
        status             TEXT NOT NULL DEFAULT 'pending_treasurer',
        title              TEXT NOT NULL,
        description        TEXT,
        vendor             TEXT,
        estimated_cost     REAL NOT NULL,
        actual_cost        REAL,
        budget_id          INTEGER REFERENCES bb_budgets(id),
        submitted_by       INTEGER REFERENCES bb_users(id),
        is_emergency       INTEGER DEFAULT 0,
        emergency_reason   TEXT,
        treasurer_note     TEXT,
        president_note     TEXT,
        treasurer_acted_by INTEGER REFERENCES bb_users(id),
        president_acted_by INTEGER REFERENCES bb_users(id),
        treasurer_acted_at TEXT,
        president_acted_at TEXT,
        submitted_at       TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS')),
        updated_at         TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')

    c.execute('''
    CREATE TABLE IF NOT EXISTS bb_receipts (
        id          SERIAL PRIMARY KEY,
        request_id  INTEGER REFERENCES bb_purchase_requests(id),
        image_url   TEXT NOT NULL,
        public_id   TEXT,
        uploaded_at TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')

    c.execute('''
    CREATE TABLE IF NOT EXISTS bb_reimbursements (
        id         SERIAL PRIMARY KEY,
        request_id INTEGER UNIQUE REFERENCES bb_purchase_requests(id),
        user_id    INTEGER REFERENCES bb_users(id),
        amount     REAL NOT NULL,
        status     TEXT DEFAULT 'pending',
        method     TEXT,
        paid_at    TEXT,
        notes      TEXT,
        created_at TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')

    c.execute('''
    CREATE TABLE IF NOT EXISTS bb_training_modules (
        id          SERIAL PRIMARY KEY,
        title       TEXT NOT NULL,
        description TEXT,
        slides      TEXT DEFAULT '[]',
        questions   TEXT DEFAULT '[]',
        pass_mark   INTEGER DEFAULT 80,
        is_active   INTEGER DEFAULT 1,
        created_at  TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')

    c.execute('''
    CREATE TABLE IF NOT EXISTS bb_training_completions (
        id           SERIAL PRIMARY KEY,
        user_id      INTEGER REFERENCES bb_users(id),
        module_id    INTEGER REFERENCES bb_training_modules(id),
        score        INTEGER,
        passed       INTEGER DEFAULT 0,
        completed_at TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS')),
        UNIQUE(user_id, module_id)
    )''')

    c.execute('''
    CREATE TABLE IF NOT EXISTS bb_audit_log (
        id          SERIAL PRIMARY KEY,
        user_id     INTEGER REFERENCES bb_users(id),
        action      TEXT NOT NULL,
        entity_type TEXT,
        entity_id   INTEGER,
        detail      TEXT,
        created_at  TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')

    c.execute('''CREATE TABLE IF NOT EXISTS bb_production_revenue (
        id            SERIAL PRIMARY KEY,
        production_id INTEGER REFERENCES bb_productions(id) ON DELETE CASCADE,
        source        TEXT NOT NULL,
        description   TEXT,
        expected      REAL DEFAULT 0,
        actual        REAL DEFAULT 0,
        received_date TEXT,
        created_by    INTEGER REFERENCES bb_users(id),
        created_at    TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS')),
        updated_at    TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')

    # Links a BloomBooks production to a RoleCall "Rising Stars" production so its
    # enrollment revenue can be read live from the shared database. BloomBooks owns
    # this table; RoleCall is never written to.
    c.execute('''CREATE TABLE IF NOT EXISTS bb_rolecall_links (
        bb_production_id   INTEGER PRIMARY KEY REFERENCES bb_productions(id) ON DELETE CASCADE,
        rc_production_id   TEXT NOT NULL,
        rc_production_name TEXT,
        linked_by          INTEGER REFERENCES bb_users(id),
        linked_at          TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS')),
        updated_at         TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')

    # Notes approvers leave for each other on a request — never shown to the submitter
    c.execute('''CREATE TABLE IF NOT EXISTS bb_request_private_notes (
        id         SERIAL PRIMARY KEY,
        request_id INTEGER REFERENCES bb_purchase_requests(id) ON DELETE CASCADE,
        user_id    INTEGER REFERENCES bb_users(id),
        stage      TEXT,
        note       TEXT NOT NULL,
        created_at TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')

    # Concessions price lookup: the items we price, and saved lookups
    c.execute('''CREATE TABLE IF NOT EXISTS bb_concession_items (
        id         SERIAL PRIMARY KEY,
        category   TEXT NOT NULL,          -- 'snack' or 'drink'
        name       TEXT NOT NULL,
        is_active  INTEGER DEFAULT 1,
        sort_order INTEGER DEFAULT 0
    )''')
    c.execute('''CREATE TABLE IF NOT EXISTS bb_concession_price_lookups (
        id          SERIAL PRIMARY KEY,
        status      TEXT DEFAULT 'running', -- running | done | failed
        started_at  TEXT,
        finished_at TEXT,
        started_by  INTEGER REFERENCES bb_users(id),
        item_ids    TEXT,
        result_json TEXT,
        error       TEXT
    )''')
    # Latest listings per item — each lookup adds a row per item it searched,
    # so items can be re-checked on their own and every show reuses them.
    c.execute('''CREATE TABLE IF NOT EXISTS bb_concession_item_prices (
        id            SERIAL PRIMARY KEY,
        item_id       INTEGER REFERENCES bb_concession_items(id),
        lookup_id     INTEGER REFERENCES bb_concession_price_lookups(id),
        checked_at    TEXT,
        listings_json TEXT
    )''')
    c.execute('SELECT COUNT(*) AS n FROM bb_concession_items')
    if c.fetchone()['n'] == 0:
        for i, (cat, name) in enumerate([
            ('snack', 'Nerds'),
            ('snack', 'Skittles'),
            ('snack', 'Sour Patch Kids'),
            ('snack', 'Chocolate bars (variety)'),
            ('snack', 'Chips (variety, 1 oz bags)'),
            ('drink', 'Bottled water (16.9 oz)'),
            ('drink', 'Coke (12 oz cans)'),
            ('drink', 'Sprite (12 oz cans)'),
            ('drink', 'Capri Sun'),
        ]):
            c.execute('INSERT INTO bb_concession_items (category,name,sort_order) VALUES (%s,%s,%s)', (cat, name, i))

    c.execute('''CREATE TABLE IF NOT EXISTS bb_statements (
        id            SERIAL PRIMARY KEY,
        title         TEXT NOT NULL,
        description   TEXT,
        production_id INTEGER REFERENCES bb_productions(id),
        budget_id     INTEGER REFERENCES bb_budgets(id),
        created_by    INTEGER REFERENCES bb_users(id),
        status        TEXT DEFAULT 'draft',
        submitted_at  TEXT,
        created_at    TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS')),
        updated_at    TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')

    c.execute('''CREATE TABLE IF NOT EXISTS bb_statement_items (
        id           SERIAL PRIMARY KEY,
        statement_id INTEGER REFERENCES bb_statements(id) ON DELETE CASCADE,
        request_id   INTEGER REFERENCES bb_purchase_requests(id) ON DELETE CASCADE,
        UNIQUE(statement_id, request_id)
    )''')

    c.execute('''CREATE TABLE IF NOT EXISTS bb_space_capacity_hours (
        day_of_week INTEGER PRIMARY KEY,
        open_time   TEXT DEFAULT '08:00',
        close_time  TEXT DEFAULT '22:00',
        closed      INTEGER DEFAULT 0
    )''')

    c.execute('''CREATE TABLE IF NOT EXISTS bb_pricing_settings (
        id               SERIAL PRIMARY KEY,
        facility_budget_id INTEGER REFERENCES bb_budgets(id) ON DELETE SET NULL,
        season_weeks     INTEGER DEFAULT 36,
        updated_at       TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')

    # ─── Contractors (secure section: W9s, agreements, payments, banking) ─────
    c.execute('''CREATE TABLE IF NOT EXISTS bb_contractors (
        id                  SERIAL PRIMARY KEY,
        name                TEXT NOT NULL,
        business_name       TEXT,
        contact_email       TEXT,
        contact_phone       TEXT,
        address             TEXT,
        tax_classification  TEXT DEFAULT 'individual',
        tax_id_type         TEXT DEFAULT 'ssn',
        ein_ssn_encrypted   TEXT,
        ein_ssn_last4       TEXT,
        status              TEXT DEFAULT 'active',
        notes               TEXT,
        created_by          INTEGER REFERENCES bb_users(id),
        created_at          TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS')),
        updated_at          TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')

    c.execute('''CREATE TABLE IF NOT EXISTS bb_contractor_documents (
        id               SERIAL PRIMARY KEY,
        contractor_id    INTEGER NOT NULL REFERENCES bb_contractors(id) ON DELETE CASCADE,
        doc_type         TEXT NOT NULL DEFAULT 'other',
        filename         TEXT,
        cloud_public_id  TEXT NOT NULL,
        resource_type    TEXT DEFAULT 'raw',
        access_type      TEXT DEFAULT 'private',
        cloud_version    TEXT,
        format           TEXT,
        effective_date   TEXT,
        expires_at       TEXT,
        uploaded_by      INTEGER REFERENCES bb_users(id),
        uploaded_at      TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')
    c.execute("ALTER TABLE bb_contractor_documents ADD COLUMN IF NOT EXISTS access_type TEXT DEFAULT 'private'")
    c.execute("ALTER TABLE bb_contractor_documents ADD COLUMN IF NOT EXISTS cloud_version TEXT")

    c.execute('''CREATE TABLE IF NOT EXISTS bb_contractor_bank_accounts (
        id                          SERIAL PRIMARY KEY,
        contractor_id               INTEGER NOT NULL REFERENCES bb_contractors(id) ON DELETE CASCADE,
        nickname                    TEXT,
        account_holder_name         TEXT,
        account_type                TEXT DEFAULT 'checking',
        routing_number_encrypted    TEXT,
        routing_last4               TEXT,
        account_number_encrypted    TEXT,
        account_last4               TEXT,
        is_primary                  INTEGER DEFAULT 0,
        is_active                   INTEGER DEFAULT 1,
        created_by                  INTEGER REFERENCES bb_users(id),
        created_at                  TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')

    c.execute('''CREATE TABLE IF NOT EXISTS bb_contractor_payments (
        id                SERIAL PRIMARY KEY,
        contractor_id     INTEGER NOT NULL REFERENCES bb_contractors(id) ON DELETE CASCADE,
        amount            REAL NOT NULL,
        method            TEXT NOT NULL,
        bank_account_id   INTEGER REFERENCES bb_contractor_bank_accounts(id),
        payment_date      TEXT NOT NULL,
        reference_number  TEXT,
        budget_id         INTEGER REFERENCES bb_budgets(id),
        request_id        INTEGER REFERENCES bb_purchase_requests(id),
        memo              TEXT,
        status            TEXT DEFAULT 'paid',
        void_reason       TEXT,
        paid_by           INTEGER REFERENCES bb_users(id),
        created_at        TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')

    # Links a payment to specific RoleCall events it covers — e.g. paying for
    # one class session, several sessions, or a whole program's worth at
    # once. RoleCall shares this same database, so this is just a plain TEXT
    # reference to events.id there (no real FK, since that table isn't ours
    # to constrain against — RoleCall's own schema changes shouldn't be able
    # to break BloomBooks migrations).
    c.execute('''CREATE TABLE IF NOT EXISTS bb_contractor_payment_events (
        id                  SERIAL PRIMARY KEY,
        payment_id          INTEGER NOT NULL REFERENCES bb_contractor_payments(id) ON DELETE CASCADE,
        rolecall_event_id   TEXT NOT NULL,
        created_at          TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')
    c.execute('CREATE INDEX IF NOT EXISTS ix_bb_cpe_payment ON bb_contractor_payment_events(payment_id)')
    c.execute('CREATE INDEX IF NOT EXISTS ix_bb_cpe_event ON bb_contractor_payment_events(rolecall_event_id)')

    # ─── E-signature: templates & signing requests ─────────────────────────────
    c.execute('''CREATE TABLE IF NOT EXISTS bb_document_templates (
        id          SERIAL PRIMARY KEY,
        name        TEXT NOT NULL UNIQUE,
        doc_type    TEXT NOT NULL DEFAULT 'agreement',
        body        TEXT NOT NULL,
        created_by  INTEGER REFERENCES bb_users(id),
        created_at  TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS')),
        updated_at  TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS'))
    )''')

    c.execute('''CREATE TABLE IF NOT EXISTS bb_signing_requests (
        id                 SERIAL PRIMARY KEY,
        contractor_id      INTEGER NOT NULL REFERENCES bb_contractors(id) ON DELETE CASCADE,
        doc_type           TEXT NOT NULL,
        template_id        INTEGER REFERENCES bb_document_templates(id),
        title              TEXT,
        body_snapshot      TEXT,
        custom_fields      TEXT DEFAULT '{}',
        token              TEXT NOT NULL UNIQUE,
        status             TEXT DEFAULT 'pending',
        recipient_email    TEXT,
        expires_at         TEXT,
        created_by         INTEGER REFERENCES bb_users(id),
        created_at         TEXT DEFAULT (to_char(now(), 'YYYY-MM-DD HH24:MI:SS')),
        signed_at          TEXT,
        signer_name        TEXT,
        signer_ip          TEXT,
        signer_user_agent  TEXT,
        consent_at         TEXT,
        final_document_id  INTEGER REFERENCES bb_contractor_documents(id),
        void_reason        TEXT
    )''')

    c.execute('''INSERT INTO bb_document_templates (name, doc_type, body) VALUES (%s,%s,%s)
                 ON CONFLICT (name) DO NOTHING''',
        ('Standard Contractor Agreement', 'agreement', DEFAULT_AGREEMENT_TEMPLATE))
    c.execute('''INSERT INTO bb_document_templates (name, doc_type, body) VALUES (%s,%s,%s)
                 ON CONFLICT (name) DO NOTHING''',
        ('Instructor Agreement', 'agreement', INSTRUCTOR_AGREEMENT_TEMPLATE))

    c.execute("ALTER TABLE bb_production_members ADD COLUMN IF NOT EXISTS display_title TEXT DEFAULT ''")

    # Seed admin users
    def hash_pw(pw):
        return hashlib.sha256(pw.encode()).hexdigest()

    seed_users = [
        ('Admin User',     'admin@horizonwest.org',     hash_pw('admin123'),     'admin',     1),
        ('Treasurer',      'treasurer@horizonwest.org', hash_pw('treasurer123'), 'treasurer', 1),
        ('President',      'president@horizonwest.org', hash_pw('president123'), 'president', 1),
        ('Jane Volunteer', 'volunteer@horizonwest.org', hash_pw('volunteer123'), 'volunteer', 1),
    ]
    for u in seed_users:
        c.execute('''INSERT INTO bb_users (name,email,password,role,training_complete)
                     VALUES (%s,%s,%s,%s,%s) ON CONFLICT (email) DO NOTHING''', u)

    # Seed budgets (only if table is empty)
    c.execute('SELECT COUNT(*) AS n FROM bb_budgets')
    if c.fetchone()['n'] == 0:
        seed_budgets = [
            ('Spring Musical 2025', 'Production', '2024-2025', 3500),
            ('Fall Play 2025',      'Production', '2024-2025', 2000),
            ('Marketing & Outreach','Marketing',  '2024-2025', 800),
            ('General Operations',  'Operations', '2024-2025', 1200),
            ('Costumes & Wardrobe', 'Production', '2024-2025', 1500),
        ]
        for b in seed_budgets:
            c.execute('INSERT INTO bb_budgets (name,area,season,total_amount) VALUES (%s,%s,%s,%s)', b)

    # Seed training module (only if table is empty)
    c.execute('SELECT COUNT(*) AS n FROM bb_training_modules')
    if c.fetchone()['n'] == 0:
        sample_questions = json.dumps([
            {
                "question": "You want to buy something for HWTC but need the company to pay for it directly. What do you submit?",
                "options": ["A Company Purchase Request, before buying", "A SAP, after buying", "Nothing — just buy it", "An email to the whole board"],
                "correct": 0,
                "explanation": "A Company Purchase Request is submitted before the purchase — HWTC buys the item directly on your behalf against your approved budget."
            },
            {
                "question": "You already paid for something out of pocket, within your approved budget. What do you submit?",
                "options": ["A Company Purchase Request", "A SAP, with your receipt", "Nothing — the budget covers it automatically", "A refund form from your bank"],
                "correct": 1,
                "explanation": "SAP is how you request reimbursement for something you've already bought within your approved budget. It always needs the original receipt."
            },
            {
                "question": "Does having a receipt automatically mean you'll be reimbursed?",
                "options": ["Yes, always", "No — it also has to be within your approved budget and follow purchasing guidelines", "Only if it's under $20", "Only for online purchases"],
                "correct": 1,
                "explanation": "A receipt alone doesn't guarantee reimbursement. The purchase still needs to fall within an approved budget and follow HWTC's purchasing guidelines."
            },
            {
                "question": "What qualifies as an emergency purchase?",
                "options": ["Anything under $20", "Items needed immediately where advance budget approval isn't practical", "Anything from a thrift store", "Purchases made on weekends"],
                "correct": 1,
                "explanation": "Emergency purchases are for situations where waiting for the normal approval process isn't practical. They must be authorized by the Treasurer, President, or Vice President."
            },
            {
                "question": "What happens to your budget area when a purchase is approved?",
                "options": ["Nothing, budgets are tracked manually", "The approved amount is automatically deducted from your budget", "You notify the treasurer separately", "It updates at end of season"],
                "correct": 1,
                "explanation": "Budget tracking is automatic. Once a request is fully approved, the cost is deducted from your budget area so everyone can see remaining funds in real time."
            }
        ])
        c.execute('''INSERT INTO bb_training_modules (title, description, questions, pass_mark, is_active)
                     VALUES (%s, %s, %s, %s, %s)''',
                  ('HWTC Purchasing Policy Training',
                   'Complete this training before making any purchases for Horizon West Theater Company.',
                   sample_questions, 80, 1))

    conn.commit()
    conn.close()

    # ── Migrations — safely add any columns missing from older deployments ────
    conn = get_db()
    c = conn.cursor()
    migrations = [
        ("bb_budgets",           "production_id",     "INTEGER"),
        ("bb_budgets",           "parent_id",         "INTEGER"),
        ("bb_purchase_requests", "production_id",     "INTEGER"),
        ("bb_purchase_requests", "producer_note",     "TEXT"),
        ("bb_purchase_requests", "producer_acted_by", "INTEGER"),
        ("bb_reimbursements",    "batch_id",          "TEXT"),
        ("bb_reimbursements",    "payee_type",        "TEXT DEFAULT 'submitter'"),
        ("bb_purchase_requests", "invoice_number",    "TEXT"),
        ("bb_purchase_requests", "invoice_due_date",  "TEXT"),
        ("bb_purchase_requests", "item_links",        "TEXT"),
        ("bb_budgets",           "hard_cost_kind",    "TEXT"),
        ("bb_purchase_requests", "producer_acted_at", "TEXT"),
        ("bb_purchase_requests", "purchase_method",   "TEXT DEFAULT 'in_store'"),
        ("bb_purchase_requests", "item_url",          "TEXT"),
        ("bb_purchase_requests", "authorized_by",     "TEXT"),
        ("bb_purchase_requests", "reimb_method",      "TEXT"),
        ("bb_purchase_requests", "reimb_handle",      "TEXT"),
        ("bb_purchase_requests", "needs_revision",    "INTEGER DEFAULT 0"),
        ("bb_purchase_requests", "revision_note",     "TEXT"),
        ("bb_purchase_requests", "statement_id",      "INTEGER"),
        ("bb_purchase_requests", "resident_producer_note",     "TEXT"),
        ("bb_purchase_requests", "resident_producer_acted_by", "INTEGER"),
        ("bb_purchase_requests", "resident_producer_acted_at", "TEXT"),
        ("bb_purchase_requests", "approval_chain",   "TEXT DEFAULT '[]'"),
        ("bb_purchase_requests", "approval_step",    "INTEGER DEFAULT 0"),
        ("bb_users",             "is_active",         "INTEGER DEFAULT 1"),
        ("bb_users",             "phone",              "TEXT"),
        ("bb_users",             "receipt_token",     "TEXT"),
        ("bb_users",             "reimb_method",      "TEXT"),
        ("bb_users",             "reimb_handle",      "TEXT"),
        # ─── Resident Producer / Build Show / budget approval workflow ─────────
        ("bb_productions",       "category",                   "TEXT"),
        ("bb_productions",       "source_licensing_request_id","TEXT"),
        ("bb_productions",       "source_rc_production_id",    "TEXT"),
        ("bb_productions",       "license_cost",               "REAL DEFAULT 0"),
        ("bb_productions",       "venue_rate",                 "REAL DEFAULT 0"),
        ("bb_productions",       "est_ticket_sales",           "REAL DEFAULT 0"),
        ("bb_productions",       "est_concessions",            "REAL DEFAULT 0"),
        ("bb_productions",       "first_performance_date",     "TEXT"),
        ("bb_productions",       "conc_snack_pct",             "REAL"),
        ("bb_productions",       "conc_drink_pct",             "REAL"),
        ("bb_productions",       "conc_snack_unit_cost",       "REAL"),
        ("bb_productions",       "conc_drink_unit_cost",       "REAL"),
        ("bb_productions",       "conc_estimate_json",         "TEXT"),
        ("bb_productions",       "conc_estimated_at",          "TEXT"),
        ("bb_productions",       "conc_plan_json",             "TEXT"),
        ("bb_concession_price_lookups", "item_ids",            "TEXT"),
        ("bb_productions",       "est_enrollment",              "REAL DEFAULT 0"),
        ("bb_productions",       "rehearsals_per_week",        "REAL DEFAULT 0"),
        ("bb_productions",       "rehearsal_weeks",            "REAL DEFAULT 0"),
        ("bb_productions",       "rehearsal_hours_per_session","REAL DEFAULT 0"),
        ("bb_productions",       "rehearsal_weekly_hours",     "REAL DEFAULT 0"),
        ("bb_productions",       "expected_sell_through",      "REAL"),
        ("bb_productions",       "ticket_estimate_basis",      "TEXT"),
        ("bb_productions",       "est_program_ads",            "REAL DEFAULT 0"),
        ("bb_productions",       "est_sponsorships",           "REAL DEFAULT 0"),
        ("bb_productions",       "studio_charge",              "REAL DEFAULT 0"),
        ("bb_productions",       "hard_costs_locked",          "INTEGER DEFAULT 0"),
        ("bb_productions",       "hard_costs_total",           "REAL DEFAULT 0"),
        ("bb_productions",       "board_approved",             "INTEGER DEFAULT 0"),
        ("bb_productions",       "board_approved_at",          "TEXT"),
        ("bb_productions",       "board_approved_by",          "INTEGER"),
        ("bb_productions",       "budget_approval_status",     "TEXT DEFAULT 'draft'"),
        ("bb_productions",       "budget_requested_by",        "INTEGER"),
        ("bb_productions",       "budget_requested_at",        "TEXT"),
        ("bb_productions",       "budget_requested_total",     "REAL"),
        ("bb_productions",       "budget_sent_back_note",      "TEXT"),
        ("bb_productions",       "budget_sent_back_at",        "TEXT"),
        ("bb_pricing_settings",  "rental_rate_per_hour",       "REAL DEFAULT 20"),
        ("bb_pricing_settings",  "internal_studio_rate_per_hour", "REAL DEFAULT 15"),
    ]
    for table, column, col_type in migrations:
        c.execute("SELECT COUNT(*) AS n FROM information_schema.columns WHERE table_name=%s AND column_name=%s",
                  (table, column))
        if c.fetchone()['n'] == 0:
            c.execute(f'ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {col_type}')
    c.execute("UPDATE bb_users SET is_active=1 WHERE is_active IS NULL")
    conn.commit()
    conn.close()
    backfill_hard_cost_budgets()

def backfill_hard_cost_budgets():
    """Give already-approved shows their License / Venue rental lines. Skips a
    line when the show already has its own department for it (older shows used
    'Performance Space' / 'Licensing Rights' departments) so nothing is doubled."""
    existing_names = {'license': {'license', 'licensing', 'licensing rights', 'rights'},
                      'venue': {'venue', 'venue rental', 'performance space', 'performance venue', 'theater rental'}}
    try:
        conn = get_db()
        for prod in conn.execute('SELECT * FROM bb_productions WHERE board_approved=1').fetchall():
            prod = dict(prod)
            names = {(r['name'] or '').strip().lower() for r in conn.execute(
                'SELECT name FROM bb_budgets WHERE production_id=%s AND hard_cost_kind IS NULL', (prod['id'],)).fetchall()}
            have = {r['hard_cost_kind'] for r in conn.execute(
                'SELECT hard_cost_kind FROM bb_budgets WHERE production_id=%s AND hard_cost_kind IS NOT NULL', (prod['id'],)).fetchall()}
            for kind, _label, col in HARD_COST_LINES:
                if kind in have or names & existing_names[kind]:
                    prod[col] = 0 if kind not in have else prod[col]
            ensure_hard_cost_budgets(conn, prod)
        conn.commit(); conn.close()
    except Exception as e:
        print(f'[HARD COSTS] backfill skipped: {e}')

# ─── Helpers ──────────────────────────────────────────────────────────────────
def hash_pw(pw):
    return hashlib.sha256(pw.encode()).hexdigest()

def current_user():
    uid = session.get('user_id')
    if not uid:
        return None
    conn = get_db()
    u = conn.execute('SELECT * FROM bb_users WHERE id=?', (uid,)).fetchone()
    conn.close()
    return dict(u) if u else None

def require_auth(roles=None):
    u = current_user()
    if not u:
        return jsonify({'error': 'Not authenticated'}), 401
    if roles and u['role'] not in roles:
        return jsonify({'error': 'Insufficient permissions'}), 403
    return None

# ─── Mandatory training gate ───────────────────────────────────────────────────
# Applies to every non-admin user, org-wide: nothing that creates, edits, or
# deletes anything is allowed until purchasing training is complete. This is a
# single before_request hook rather than a per-route check so a new submit-type
# route can't accidentally ship ungated.
TRAINING_GATE_EXEMPT_PREFIXES = ('/api/auth', '/api/training', '/api/receipt/')

@app.before_request
def enforce_training_gate():
    if request.method not in ('POST', 'PUT', 'PATCH', 'DELETE'):
        return None
    path = request.path
    if not path.startswith('/api/'):
        return None
    if path.startswith(TRAINING_GATE_EXEMPT_PREFIXES):
        return None
    u = current_user()
    if not u:
        return None  # let the route's own require_auth() report unauthenticated access
    if u['role'] == 'admin':
        return None
    if not u.get('training_complete'):
        return jsonify({'error': 'Please complete your purchasing training before using BloomBooks.'}), 403
    return None

# ─── Production / budget permission helpers ───────────────────────────────────
ORG_APPROVER_ROLES = ('admin', 'treasurer', 'president')
# Resident Producer has full authority over show setup and budget-setting (same as
# admin/treasurer/president for productions/budgets specifically) but NOT over
# org-wide things like user management, contractors, or reimbursement payout —
# those stay on ORG_APPROVER_ROLES only. This lets HWTC onboard a Resident
# Producer who isn't a board member without granting full admin rights.
PRODUCTION_ADMIN_ROLES = ('admin', 'treasurer', 'president', 'resident_producer')
# Who can actually Approve or Send Back a budget request — narrower than
# PRODUCTION_ADMIN_ROLES on purpose: deliberately excludes plain 'admin' so
# financial sign-off stays with people in a production/financial oversight
# role, not just anyone with system admin access. Resident Producer is the
# expected approver; Treasurer/President are the fallback.
BUDGET_APPROVER_ROLES = ('resident_producer', 'treasurer', 'president')

def get_budget_approver_emails():
    conn = get_db()
    users = conn.execute(
        "SELECT email,name FROM bb_users WHERE role IN ('resident_producer','treasurer','president') AND is_active=1"
    ).fetchall()
    conn.close()
    return [dict(u) for u in users]

def get_production_producers(pid):
    """Return the list of producer users (id/name/email/role) for a production.
    'role' here is the user's global bb_users.role — used to detect when the
    person producing this show is also a Resident Producer, which collapses
    the approval chain (see build_approval_chain)."""
    if not pid:
        return []
    conn = get_db()
    rows = conn.execute('''SELECT u.id, u.name, u.email, u.role
                           FROM bb_production_members m
                           JOIN bb_users u ON m.user_id = u.id
                           WHERE m.production_id=%s AND m.member_role=%s''',
                        (pid, 'producer')).fetchall()
    conn.close()
    return [dict(r) for r in rows]

def pending_by_budget(conn):
    """Money in flight per budget: requests still in approval (or sent back
    for revision) that haven't hit `spent` yet. Drafts don't count."""
    rows = conn.execute("""SELECT budget_id, COALESCE(SUM(estimated_cost),0) AS amt
                            FROM bb_purchase_requests
                            WHERE budget_id IS NOT NULL
                              AND (status LIKE 'pending%%' OR status='needs_revision')
                            GROUP BY budget_id""").fetchall()
    return {r['budget_id']: round(float(r['amt']), 2) for r in rows}

# ─── Hard-cost budget lines (license, venue) ─────────────────────────────────
# License and venue are reserved off the top of a show's budget as "hard
# costs". Each also gets its own budget line (hard_cost_kind set) so the real
# bill can be paid against it and estimated vs. actual shows like any
# department. These lines are NOT department allocations: the hard-costs
# total already reserves their money, so every "what's left to allocate" sum
# skips them (DEPT_ONLY). The studio charge has no bill — HWTC charging
# itself — so it stays a reserved amount with no budget line.
HARD_COST_LINES = (('license', 'License', 'license_cost'), ('venue', 'Venue rental', 'venue_rate'))
DEPT_ONLY = ' AND hard_cost_kind IS NULL'

def ensure_hard_cost_budgets(conn, prod):
    """Create or resize the License / Venue rental lines for an approved show.
    The line always equals the estimate, so a bill above it shows as "over"."""
    prod = dict(prod)
    for kind, label, col in HARD_COST_LINES:
        amount = round(float(prod.get(col) or 0), 2)
        row = conn.execute('SELECT id, spent FROM bb_budgets WHERE production_id=%s AND hard_cost_kind=%s',
                           (prod['id'], kind)).fetchone()
        if row:
            conn.execute('UPDATE bb_budgets SET total_amount=%s, is_active=1 WHERE id=%s', (amount, row['id']))
        elif amount > 0:
            conn.execute('''INSERT INTO bb_budgets (name, area, season, total_amount, production_id, hard_cost_kind)
                            VALUES (%s,%s,%s,%s,%s,%s)''',
                         (label, 'Hard costs', prod.get('season') or '', amount, prod['id'], kind))

def show_cost_breakdown(prod, budgets, revenue_actual):
    """Bottom line for one show. budgets: its active bb_budgets rows."""
    dept = [b for b in budgets if not b.get('hard_cost_kind')]
    out = {'departments_spent': round(sum(float(b['spent'] or 0) for b in dept), 2), 'hard_costs': []}
    for kind, label, col in HARD_COST_LINES:
        line = next((b for b in budgets if b.get('hard_cost_kind') == kind), None)
        est = round(float(prod.get(col) or 0), 2)
        paid = round(float(line['spent'] or 0), 2) if line else 0.0
        if est or paid:
            out['hard_costs'].append({'kind': kind, 'label': label, 'estimate': est, 'paid': paid,
                                      'budget_id': line['id'] if line else None})
    paid_hard = sum(h['paid'] for h in out['hard_costs'])
    unpaid_hard = sum(max(0.0, h['estimate'] - h['paid']) for h in out['hard_costs'])
    studio = round(float(prod.get('studio_charge') or 0), 2)
    cash_out = round(out['departments_spent'] + paid_hard, 2)
    out.update({
        'studio_charge': studio,
        'revenue_actual': round(revenue_actual, 2),
        'cash_spent': cash_out,
        'hard_costs_unpaid': round(unpaid_hard, 2),
        'net_cash': round(revenue_actual - cash_out, 2),
        'net_with_studio': round(revenue_actual - cash_out - studio, 2),
        'net_cash_if_all_paid': round(revenue_actual - cash_out - unpaid_hard, 2),
    })
    return out

def clean_item_links(raw):
    """A request can carry several product/order links, each with an optional
    label ("Nerds 36ct x4"). Accepts a list or a JSON string; keeps only real
    http(s) links, adds https:// when missing, caps the count."""
    if isinstance(raw, str):
        try: raw = json.loads(raw) if raw.strip() else []
        except ValueError: raw = []
    out = []
    for x in raw or []:
        if isinstance(x, str): x = {'url': x}
        if not isinstance(x, dict): continue
        url = (x.get('url') or '').strip()
        if not url: continue
        if not re.match(r'^https?://', url, re.I): url = 'https://' + url
        if not re.match(r'^https?://[^\s/]+\.[^\s]+', url, re.I): continue
        out.append({'url': url[:1000], 'label': (x.get('label') or '').strip()[:80]})
        if len(out) >= 25: break
    return out

def production_for_budget(budget_id, fallback=None):
    """The production a request belongs to is whatever production its budget
    belongs to (NULL for org budgets). The client's production_id is only used
    when there's no budget yet (e.g. a draft statement line without one)."""
    if not budget_id:
        return int(fallback) if fallback else None
    conn = get_db()
    row = conn.execute('SELECT production_id FROM bb_budgets WHERE id=%s', (int(budget_id),)).fetchone()
    conn.close()
    if not row:
        return int(fallback) if fallback else None
    return row['production_id']

def build_approval_chain(production_id):
    """
    Returns the ordered list of statuses a purchase request must pass
    through before it's fully approved.

    Production purchases:
      • A producer is assigned to the show (Resident Producer or not)   → Producer, Treasurer
      • No producer assigned on the production                          → Treasurer, Resident Producer

    Company / org-level purchases (no production attached):
      • Treasurer, President
    """
    if production_id:
        producers = get_production_producers(production_id)
        if producers:
            return ['pending_producer', 'pending_treasurer']
        return ['pending_treasurer', 'pending_resident_producer']
    return ['pending_treasurer', 'pending_president']

def is_producer_of(uid, pid):
    """True if the user is a producer on the given production."""
    if not uid or not pid:
        return False
    conn = get_db()
    row = conn.execute('''SELECT 1 FROM bb_production_members
                          WHERE user_id=%s AND production_id=%s AND member_role=%s''',
                       (uid, pid, 'producer')).fetchone()
    conn.close()
    return bool(row)

def user_owned_budget_ids(uid):
    """IDs of budgets this user is an assigned owner of (via bb_budget_members)."""
    if not uid:
        return []
    conn = get_db()
    rows = conn.execute('SELECT budget_id FROM bb_budget_members WHERE user_id=%s', (uid,)).fetchall()
    conn.close()
    return [r['budget_id'] for r in rows]

def user_can_use_budget(u, budget_id):
    """
    Can this user submit a purchase request against this budget?
      • Org approvers (admin/treasurer/president) and Resident Producer: any
        budget, any production, always — full org-wide oversight, and this
        is the one group archived/closed shows don't block (so corrections
        are still possible after a show wraps).
      • Anyone with can_submit_org_level: any org-level budget (production_id IS NULL).
      • Anyone: a budget they're explicitly assigned to own (bb_budget_members)
        — this is the only path a plain Team Member has; being added to the
        production alone no longer grants access to every department on it.
      • Producers (member_role='producer' on that specific production): any
        department budget on that production — full show-level access,
        matching the production-wide approval rights they already have —
        but ONLY for productions they're actually producing, and only while
        that production is active (not archived/closed).
    """
    if not budget_id:
        return False
    if u['role'] in PRODUCTION_ADMIN_ROLES:
        return True
    conn = get_db()
    b = conn.execute('SELECT * FROM bb_budgets WHERE id=%s', (budget_id,)).fetchone()
    if not b:
        conn.close(); return False
    b = dict(b)
    if b.get('production_id'):
        prod = conn.execute('SELECT status FROM bb_productions WHERE id=%s', (b['production_id'],)).fetchone()
        if prod and dict(prod).get('status') in ('archived', 'closed'):
            conn.close(); return False
    owned = conn.execute('SELECT 1 FROM bb_budget_members WHERE user_id=%s AND budget_id=%s',
                         (u['id'], budget_id)).fetchone()
    if owned:
        conn.close(); return True
    if b.get('production_id'):
        is_producer_here = conn.execute('''SELECT 1 FROM bb_production_members
            WHERE user_id=%s AND production_id=%s AND member_role='producer' ''',
            (u['id'], b['production_id'])).fetchone()
        conn.close()
        return bool(is_producer_here)
    # org-level budget the user doesn't personally own → allowed only with general
    # org-level submit access (a lighter-weight grant than a full approver role).
    conn.close()
    return bool(u.get('can_submit_org_level'))

# ─── RoleCall "Rising Stars" revenue read-through ─────────────────────────────
# Both apps share the same Postgres database. RoleCall uses un-prefixed tables
# (productions, program_registrations); BloomBooks uses bb_ tables. We read
# RoleCall's enrollment revenue LIVE — nothing is copied, so it never goes stale.
# All money in RoleCall is stored as integer CENTS.
RISING_STARS_SOURCE = 'Rising Stars Enrollment (RoleCall)'

def get_rolecall_link(conn, pid):
    """Return the link row for a BloomBooks production, or None."""
    try:
        row = conn.execute('SELECT * FROM bb_rolecall_links WHERE bb_production_id=%s', (pid,)).fetchone()
        return dict(row) if row else None
    except Exception:
        return None

def get_rolecall_rising_stars_revenue(conn, rc_production_id):
    """
    Live revenue for one RoleCall Rising Stars production, converted to dollars.
      confirmed_dollars → money actually in hand (maps to BloomBooks 'actual').
        Prefers the real Square-confirmed amount over price × participant_count
        (the two can drift — promo codes, price changes after the fact). A
        Step Up hold only counts once it's actually been charged — a pending
        hold is a promise, not money collected yet. Comp'd enrollments are $0
        by design. Deduped by order, since sibling registrations sharing one
        Square order all carry that order's full amount.
      pending_dollars → additional amount still outstanding: pending
        (uncharged) Step Up holds, plus waitlisted registrations that could
        still convert. Added to confirmed_dollars downstream for 'expected'.
    Returns None if the RoleCall production can't be read (e.g. tables absent).
    """
    if not rc_production_id:
        return None
    try:
        row = conn.execute('''WITH dedup_regs AS (
            SELECT DISTINCT ON (COALESCE(pr.square_order_id, pr.id))
                pr.id, pr.status,
                CASE WHEN pr.is_comped THEN 0
                    WHEN su.hold_status = 'charged' THEN su.amount
                    WHEN su.hold_status = 'pending' THEN 0
                    ELSE COALESCE(pr.amount_paid_cents,
                        COALESCE(prod.price,0) * COALESCE(pr.participant_count,1)
                        - COALESCE(pr.discount_amount,0) - COALESCE(pr.sibling_discount_amount,0))
                END AS confirmed_amount,
                CASE WHEN NOT pr.is_comped AND su.hold_status = 'pending' THEN su.amount ELSE 0 END AS pending_step_up_amount
            FROM program_registrations pr
            JOIN productions prod ON prod.id = pr.production_id
            LEFT JOIN step_up_child_holds su ON su.registration_id = pr.id
            WHERE pr.production_id = %s AND pr.status != 'cancelled'
            ORDER BY COALESCE(pr.square_order_id, pr.id), pr.id
        ),
        waitlist_amt AS (
            SELECT pr.id,
                CASE WHEN pr.is_comped THEN 0 ELSE
                    COALESCE(prod.price,0) * COALESCE(pr.participant_count,1)
                    - COALESCE(pr.discount_amount,0) - COALESCE(pr.sibling_discount_amount,0)
                END AS amount
            FROM program_registrations pr JOIN productions prod ON prod.id=pr.production_id
            WHERE pr.production_id = %s AND pr.status = 'waitlisted'
        )
        SELECT prod.name AS rc_name,
            COALESCE((SELECT SUM(confirmed_amount) FROM dedup_regs WHERE status='confirmed'), 0) AS confirmed_cents,
            COALESCE((SELECT SUM(pending_step_up_amount) FROM dedup_regs WHERE status='confirmed'), 0) AS pending_step_up_cents,
            COALESCE((SELECT SUM(amount) FROM waitlist_amt), 0) AS waitlist_cents,
            (SELECT COUNT(*) FROM dedup_regs WHERE status='confirmed') AS confirmed_regs,
            (SELECT COUNT(*) FROM program_registrations WHERE production_id=%s AND status='pending_payment') AS pending_regs,
            (SELECT COUNT(*) FROM program_registrations WHERE production_id=%s AND status != 'cancelled') AS any_regs,
            COALESCE(prod.registration_status, 'draft') AS registration_status,
            COALESCE(prod.price, 0) AS price
        FROM productions prod WHERE prod.id = %s''',
            (rc_production_id, rc_production_id, rc_production_id, rc_production_id, rc_production_id)).fetchone()
    except Exception as e:
        app.logger.warning(f'RoleCall revenue read failed for {rc_production_id}: {e}')
        return None
    if not row:
        return None
    row = dict(row)
    confirmed = int(row.get('confirmed_cents') or 0) / 100.0
    pending_step_up = int(row.get('pending_step_up_cents') or 0) / 100.0
    waitlist = int(row.get('waitlist_cents') or 0) / 100.0
    return {
        'rc_production_id':   rc_production_id,
        'rc_production_name': row.get('rc_name'),
        'confirmed_dollars':  round(confirmed, 2),
        'pending_dollars':    round(pending_step_up + waitlist, 2),
        'confirmed_regs':     int(row.get('confirmed_regs') or 0),
        'pending_regs':       int(row.get('pending_regs') or 0),
        # A show linked to RoleCall only for ticket sales has no enrollment:
        # registration never opened, no price, nobody registered.
        'takes_registrations': bool(int(row.get('any_regs') or 0) or int(row.get('price') or 0)
                                    or (row.get('registration_status') or 'draft') != 'draft'),
    }

def rolecall_revenue_line(conn, pid):
    """
    Build a synthetic, read-only revenue row for the production's Revenue tab,
    or None if there's no link. Shaped like a bb_production_revenue row so the
    frontend can render it inline.
    """
    link = get_rolecall_link(conn, pid)
    if not link:
        return None
    rev = get_rolecall_rising_stars_revenue(conn, link['rc_production_id'])
    if rev is not None and not rev.get('takes_registrations'):
        return None   # ticketed show, not a Rising Stars/enrollment program
    if rev is None:
        # Link exists but RoleCall is unreachable — surface a zeroed, flagged row.
        return {
            'id': None, 'source': RISING_STARS_SOURCE,
            'description': 'Linked to RoleCall, but live data is currently unavailable.',
            'expected': 0, 'actual': 0, 'received_date': None,
            'rolecall_live': True, 'readonly': True, 'available': False,
            'rc_production_id': link['rc_production_id'],
            'rc_production_name': link.get('rc_production_name'),
        }
    desc = (f"{rev['confirmed_regs']} confirmed"
            + (f", {rev['pending_regs']} pending" if rev['pending_regs'] else '')
            + " — live from RoleCall")
    return {
        'id': None, 'source': RISING_STARS_SOURCE, 'description': desc,
        'expected': round(rev['confirmed_dollars'] + rev['pending_dollars'], 2),
        'actual':   rev['confirmed_dollars'],
        'received_date': None,
        'rolecall_live': True, 'readonly': True, 'available': True,
        'rc_production_id': rev['rc_production_id'],
        'rc_production_name': rev['rc_production_name'],
        'confirmed_regs': rev['confirmed_regs'], 'pending_regs': rev['pending_regs'],
    }

# ── RoleCall ticket sales (live, via RoleCall's read-only API) ────────────
# Ticket money is more involved than enrollment (comps, codes, service
# fees, Square fees, checkout donations, program ads), so instead of
# re-implementing it against RoleCall's tables we ask RoleCall for its own
# numbers. Set on the BloomBooks service in Railway:
#   ROLECALL_API_KEY   the key from RoleCall → Settings → Integrations
#   ROLECALL_BASE_URL  https://rolecall.hwtco.org (default)
# Uses the same bb_rolecall_links row as Rising Stars enrollment, so any
# production built from (or linked to) RoleCall gets its ticket actuals.
ROLECALL_BASE_URL = os.environ.get('ROLECALL_BASE_URL', 'https://rolecall.hwtco.org').rstrip('/')
_RC_FIN_CACHE = {}
RC_FIN_CACHE_SECONDS = 120
_RC_DOWN_UNTIL = [0.0]   # after a failed call, don't keep waiting on RoleCall for a minute

def fetch_rolecall_financials(rc_production_id, fresh=False):
    """RoleCall's sales actuals for one production (dict), or None if the
    key isn't set or RoleCall can't be reached. Cached briefly so a page
    listing many productions doesn't call RoleCall over and over."""
    key = os.environ.get('ROLECALL_API_KEY', '').strip()
    if not key or not rc_production_id:
        return None
    hit = _RC_FIN_CACHE.get(rc_production_id)
    if hit and not fresh and time.time() - hit[0] < RC_FIN_CACHE_SECONDS:
        return hit[1]
    if not fresh and time.time() < _RC_DOWN_UNTIL[0]:
        return hit[1] if hit else None
    try:
        r = req_lib.get(f'{ROLECALL_BASE_URL}/api/integrations/bloombooks/productions/{rc_production_id}/financials',
                        headers={'X-API-Key': key}, timeout=6)
        if r.status_code == 404:
            return None   # that production doesn't exist in RoleCall (anymore)
        if r.status_code != 200:
            app.logger.warning(f'RoleCall financials {rc_production_id}: HTTP {r.status_code}')
            if r.status_code in (401, 403) or r.status_code >= 500:
                _RC_DOWN_UNTIL[0] = time.time() + 60
            return hit[1] if hit else None
        data = r.json()
    except Exception as e:
        app.logger.warning(f'RoleCall financials {rc_production_id} failed: {e}')
        _RC_DOWN_UNTIL[0] = time.time() + 60
        return hit[1] if hit else None
    _RC_FIN_CACHE[rc_production_id] = (time.time(), data)
    return data

def rolecall_ticket_lines(conn, pid, fresh=False):
    """Read-only revenue rows for the production's ticket activity in RoleCall,
    shaped like bb_production_revenue rows. Rows with exclude_from_total are
    shown but not added into the production's revenue totals."""
    link = get_rolecall_link(conn, pid)
    if not link:
        return []
    base = {'id': None, 'received_date': None, 'rolecall_live': True, 'readonly': True,
            'rc_production_id': link['rc_production_id'], 'rc_production_name': link.get('rc_production_name')}
    if not os.environ.get('ROLECALL_API_KEY', '').strip():
        return [dict(base, source='Ticket Sales (RoleCall)', expected=0, actual=0, available=False, exclude_from_total=True,
                     description='Not connected yet: add ROLECALL_API_KEY to BloomBooks in Railway (key from RoleCall → Settings → Integrations).')]
    fin = fetch_rolecall_financials(link['rc_production_id'], fresh=fresh)
    if not fin:
        return [dict(base, source='Ticket Sales (RoleCall)', expected=0, actual=0, available=False, exclude_from_total=True,
                     description='Linked to RoleCall, but ticket data is unavailable right now.')]
    er = fin.get('earned_revenue') or {}
    cr = fin.get('contributed_revenue') or {}
    ex = fin.get('expenses') or {}
    ct = fin.get('counts') or {}
    c2d = lambda c: round(int(c or 0) / 100.0, 2)
    tickets, svc, ads = c2d(er.get('ticket_sales_cents')), c2d(er.get('service_fees_cents')), c2d(er.get('program_ads_cents'))
    sqfee, dons = c2d(ex.get('square_processing_fees_cents')), c2d(cr.get('checkout_donations_cents'))
    conc = c2d(er.get('concessions_cents') or er.get('concession_sales_cents'))
    if not (ct.get('tickets_sold') or ads or dons or conc):
        return []          # nothing sold yet (or this production doesn't use RoleCall ticketing)
    # The ticket forecast from Build Show is the "expected" for ticket sales,
    # unless someone already added their own ticket-sales line (then that one
    # carries the forecast and we don't count it twice).
    has_manual_ticket_line = conn.execute(
        "SELECT 1 FROM bb_production_revenue WHERE production_id=%s AND LOWER(source) LIKE '%%ticket%%' LIMIT 1", (pid,)).fetchone()
    est = 0.0
    if not has_manual_ticket_line:
        p = conn.execute('SELECT est_ticket_sales FROM bb_productions WHERE id=%s', (pid,)).fetchone()
        est = float((p or {}).get('est_ticket_sales') or 0)
    asof = (fin.get('as_of') or '')[:16].replace('T', ' ')
    comps = int(ct.get('comps') or 0)
    rows = [dict(base, source='Ticket Sales (RoleCall)', available=True,
                 expected=round(max(est, tickets), 2) if est else tickets, actual=tickets,
                 description=(f"{int(ct.get('tickets_sold') or 0)} tickets · {int(ct.get('orders') or 0)} orders"
                              + (f" · {comps} comps (${c2d(ct.get('comp_face_value_cents')):,.2f} face value)" if comps else '')
                              + (f" · forecast ${est:,.2f}" if est else '')
                              + f" — live from RoleCall{(' as of ' + asof) if asof else ''}"))]
    if conc:
        # Same rule as tickets: the Build Show concessions estimate is the
        # "expected" unless someone keeps their own Concessions line for it.
        has_manual_conc = conn.execute(
            "SELECT 1 FROM bb_production_revenue WHERE production_id=%s AND LOWER(source) LIKE '%%concession%%' LIMIT 1", (pid,)).fetchone()
        cest = 0.0
        if not has_manual_conc:
            p2 = conn.execute('SELECT est_concessions FROM bb_productions WHERE id=%s', (pid,)).fetchone()
            cest = float((p2 or {}).get('est_concessions') or 0)
        n_items, n_orders = int(ct.get('concession_items') or 0), int(ct.get('concession_orders') or 0)
        cinfo = fin.get('concessions') or {}
        unrung, failed = c2d(cinfo.get('unrung_cash_cents')), int(cinfo.get('performances_failed') or 0)
        detail = ' · '.join(x for x in [f'{n_items} items' if n_items else '', f'{n_orders} sales' if n_orders else '',
                                         f'incl. ${unrung:,.2f} unrung cash' if unrung else '',
                                         f'{failed} performance{"s" if failed != 1 else ""} not read from Square yet' if failed else '',
                                         f'forecast ${cest:,.2f}' if cest else ''] if x)
        rows.append(dict(base, source='Concessions (RoleCall)', available=True,
                         expected=round(max(cest, conc), 2) if cest else conc, actual=conc,
                         description=(detail + ' — ' if detail else '') + f"live from RoleCall{(' as of ' + asof) if asof else ''}"))
    elif (fin.get('concessions') or {}).get('status') == 'pending':
        rows.append(dict(base, source='Concessions (RoleCall)', available=False, expected=0, actual=0, exclude_from_total=True,
                         description='RoleCall is adding up show-night sales from Square — click Refresh in a minute.'))
    if svc:
        rows.append(dict(base, source='Ticket Service Fees (RoleCall)', available=True, expected=svc, actual=svc,
                         description='Service fees buyers paid on top of ticket prices'))
    if ads:
        rows.append(dict(base, source='Program Ads (RoleCall)', available=True, expected=ads, actual=ads,
                         description=f"{int(ct.get('program_ad_items') or 0)} ads, well wishes & cast grams"))
    if sqfee:
        pend = int(ex.get('square_fees_still_pending_orders') or 0)
        rows.append(dict(base, source='Square Processing Fees (RoleCall)', available=True, expected=-sqfee, actual=-sqfee,
                         description='Taken out by Square before deposit' + (f' ({pend} orders still waiting on Square)' if pend else '')))
    cfee = c2d(ex.get('concession_square_fees_cents'))
    if cfee:
        cpend = int(ex.get('concession_fees_still_pending') or 0)
        rows.append(dict(base, source='Concession Card Fees (RoleCall)', available=True, expected=-cfee, actual=-cfee,
                         description='Square’s fees on card sales at concessions' + (f' ({cpend} sales still waiting on Square)' if cpend else '')))
    if dons:
        rows.append(dict(base, source='Ticket Checkout Donations (RoleCall)', available=True, expected=dons, actual=dons,
                         exclude_from_total=True, description='Contributed income, so it is shown here but not counted in show revenue'))
    return rows

def rolecall_ticket_totals(conn, pid):
    rows = rolecall_ticket_lines(conn, pid)
    rows = [r for r in rows if not r.get('exclude_from_total')]
    return sum(r['expected'] for r in rows), sum(r['actual'] for r in rows), bool(rows)


def log_action(user_id, action, entity_type=None, entity_id=None, detail=None):
    conn = get_db()
    conn.execute('INSERT INTO bb_audit_log (user_id,action,entity_type,entity_id,detail) VALUES (%s,%s,%s,%s,%s)',
                 (user_id, action, entity_type, entity_id, detail))
    conn.commit()
    conn.close()

def send_email(to, subject, body_html):
    """Send via Resend API. 'to' can be a string email or list of strings."""
    if not RESEND_API_KEY:
        print(f"[EMAIL SKIPPED — no RESEND_API_KEY] To:{to} | {subject}")
        return False
    if isinstance(to, str):
        to_list = [t.strip() for t in to.split(',') if t.strip()]
    else:
        to_list = [t for t in to if t]
    if not to_list:
        print(f"[EMAIL SKIPPED — empty recipients] {subject}")
        return False
    print(f"[EMAIL] Sending to {to_list} | {subject}")
    try:
        resp = req_lib.post(
            'https://api.resend.com/emails',
            headers={'Authorization': f'Bearer {RESEND_API_KEY}', 'Content-Type': 'application/json'},
            json={'from': FROM_EMAIL, 'to': to_list, 'subject': subject, 'html': body_html},
            timeout=10
        )
        print(f"[EMAIL] Resend response: {resp.status_code} {resp.text[:200]}")
        if resp.status_code not in (200, 201, 202):
            return False
        return True
    except Exception as e:
        print(f"[EMAIL ERROR] {e}")
        return False

def get_user_email(user_id):
    conn = get_db()
    u = conn.execute('SELECT email,name FROM bb_users WHERE id=%s', (user_id,)).fetchone()
    conn.close()
    return dict(u) if u else None

def get_role_emails(role):
    conn = get_db()
    users = conn.execute('SELECT email,name FROM bb_users WHERE role=%s AND is_active=1', (role,)).fetchall()
    conn.close()
    return [dict(u) for u in users]

def get_admin_emails():
    """Return emails for president + treasurer — org-level approvers."""
    conn = get_db()
    users = conn.execute(
        "SELECT email,name FROM bb_users WHERE role IN ('president','treasurer','admin') AND is_active=1"
    ).fetchall()
    conn.close()
    return [dict(u) for u in users]

def app_link(kind=None, obj_id=None):
    """Deep link into the BloomBooks SPA. The front end reads the hash on load
    (and after login) and opens the matching page or record."""
    if kind and obj_id:
        return f"{APP_URL}/#{kind}-{obj_id}"
    if kind:
        return f"{APP_URL}/#{kind}"
    return APP_URL

def email_html(title, body, cta_text=None, cta_url=None):
    cta = ''
    if cta_text:
        cta = (
            f'<a href="{cta_url}" style="display:inline-block;margin-top:16px;padding:10px 20px;'
            f'background:#0f6e56;color:#fff;text-decoration:none;border-radius:6px;font-size:14px">'
            f'{cta_text}</a>'
        )
    return (
        '<!DOCTYPE html><html><body>'
        '<div style="font-family:-apple-system,BlinkMacSystemFont,sans-serif;max-width:540px;margin:0 auto;padding:24px">'
        '<div style="background:#0f6e56;color:#fff;padding:18px 24px;border-radius:10px 10px 0 0">'
        '<p style="margin:0 0 4px;font-size:11px;opacity:.6;text-transform:uppercase;letter-spacing:.8px">Horizon West Theater Company</p>'
        f'<h2 style="margin:0;font-size:20px;font-weight:700">{title}</h2>'
        '</div>'
        '<div style="background:#f9f9f7;border:1px solid #e0ddd6;border-top:none;padding:22px 24px;border-radius:0 0 10px 10px">'
        f'{body}{cta}'
        '<hr style="border:none;border-top:1px solid #e0ddd6;margin:20px 0 14px">'
        '<p style="margin:0;font-size:11px;color:#aaa">BloomBooks &middot; Horizon West Theater Company &middot; Suite 108</p>'
        '</div></div></body></html>'
    )

# ── Notification helpers ───────────────────────────────────────────────────────

def notify_request_submitted(req_id, req_title, submitter_name, submitter_email,
                              estimated_cost, req_type, purchase_method, item_url,
                              production_id, status):
    """Fire notifications when a new request is submitted."""
    type_label   = {'sap': 'SAP — reimbursement for something already purchased',
                    'invoice': 'Invoice — a vendor billed HWTC for an approved order'}.get(req_type, 'Company Purchase Request')
    method_label = 'Online' if purchase_method == 'online' else 'In-store'
    amount_str   = f'${float(estimated_cost):.2f}'
    url_line     = f'<p style="margin:8px 0"><a href="{item_url}" style="color:#0f6e56">{item_url}</a></p>' if item_url else ''
    try:
        _c = get_db()
        _r = _c.execute('SELECT item_links FROM bb_purchase_requests WHERE id=%s', (req_id,)).fetchone()
        _c.close()
        _links = clean_item_links(_r['item_links']) if _r else []
    except Exception:
        _links = []
    if len(_links) > 1:
        url_line = '<p style="margin:8px 0 4px;color:#666">Links:</p><ul style="margin:0 0 8px;padding-left:18px">' + ''.join(
            f'<li><a href="{l["url"]}" style="color:#0f6e56">{l["label"] or l["url"]}</a></li>' for l in _links) + '</ul>'
    body = (
        f'<p><strong>{submitter_name}</strong> submitted a <strong>{type_label}</strong>.</p>'
        f'<table style="width:100%;border-collapse:collapse;margin:12px 0">'
        f'<tr><td style="padding:6px 0;color:#666;width:120px">Item</td><td style="padding:6px 0;font-weight:600">{req_title}</td></tr>'
        f'<tr><td style="padding:6px 0;color:#666">Amount</td><td style="padding:6px 0;font-weight:600">{amount_str}</td></tr>'
        f'<tr><td style="padding:6px 0;color:#666">Method</td><td style="padding:6px 0">{method_label}</td></tr>'
        f'</table>{url_line}'
    )

    # Emails that got an "action needed" message — used below so nobody also
    # gets a duplicate FYI copy of the same request.
    notified = set()
    if status == 'pending_producer' and production_id:
        for p in get_production_producers(production_id):
            send_email(p['email'], f'Purchase request needs your approval: {req_title}',
                email_html('New Purchase Request — Producer Review Needed', body,
                           'Review in BloomBooks', app_link('request', req_id)))
            notified.add((p['email'] or '').strip().lower())
    elif status == 'pending_president':
        for a in get_role_emails('president'):
            send_email(a['email'], f'Needs President review: {req_title}',
                email_html('New Purchase Request — President Review Needed', body,
                           'Review in BloomBooks', app_link('request', req_id)))
            notified.add((a['email'] or '').strip().lower())
    elif status == 'pending_resident_producer':
        for a in get_role_emails('resident_producer'):
            send_email(a['email'], f'Needs Resident Producer review: {req_title}',
                email_html('New Purchase Request — Resident Producer Review Needed', body,
                           'Review in BloomBooks', app_link('request', req_id)))
            notified.add((a['email'] or '').strip().lower())
    else:
        prefix = {'sap': 'SAP', 'invoice': 'Invoice'}.get(req_type, 'New request')
        for a in get_admin_emails():
            send_email(a['email'], f'{prefix}: {req_title}',
                email_html('New Purchase Request — Review Needed', body, 'Review in BloomBooks', app_link('request', req_id)))
            notified.add((a['email'] or '').strip().lower())

    # FYI heads-up to the people at later steps of this request's chain, so
    # they see it coming before it's their turn. Skips anyone already
    # notified above and the submitter themselves.
    stage_labels = {
        'pending_producer':          'the show\'s Producer',
        'pending_resident_producer': 'the Resident Producer',
        'pending_treasurer':         'the Treasurer',
        'pending_president':         'the President',
    }
    stage_label = stage_labels.get(status, 'the approval queue')
    fyi_body = body + (
        f'<p style="font-size:13px;color:#666">No action needed from you yet. '
        f'This request is currently with {stage_label}. You will get another email '
        f'when it reaches your review step.</p>'
    )
    skip = set(notified)
    skip.add((submitter_email or '').strip().lower())
    for a in _later_stage_people(production_id):
        addr = (a.get('email') or '').strip().lower()
        if not addr or addr in skip:
            continue
        skip.add(addr)
        send_email(a['email'], f'FYI — new request submitted: {req_title}',
            email_html('New Purchase Request Submitted (FYI)', fyi_body,
                       'View in BloomBooks', app_link('request', req_id)))

    # Confirm receipt to submitter
    confirm_body = (
        f'<p>Hi {submitter_name.split()[0]}, your purchase request has been submitted and is in the approval queue.</p>'
        f'<table style="width:100%;border-collapse:collapse;margin:12px 0">'
        f'<tr><td style="padding:5px 0;color:#666;width:100px">Item</td><td style="padding:5px 0;font-weight:600">{req_title}</td></tr>'
        f'<tr><td style="padding:5px 0;color:#666">Amount</td><td style="padding:5px 0">{amount_str}</td></tr>'
        f'<tr><td style="padding:5px 0;color:#666">Type</td><td style="padding:5px 0">{type_label}</td></tr>'
        f'</table>'
        f'<p style="font-size:13px;color:#666">You will receive updates by email as it moves through the approval process.</p>'
    )
    send_email(submitter_email, f'Request received: {req_title}',
        email_html('Your Request Was Received', confirm_body, 'View in BloomBooks', app_link('request', req_id)))


def _stage_action_recipients(status, production_id):
    """Who must act on a request at this stage — same routing as
    notify_request_submitted."""
    if status == 'pending_producer' and production_id:
        return get_production_producers(production_id)
    if status == 'pending_resident_producer':
        return get_role_emails('resident_producer')
    if status == 'pending_president':
        return get_role_emails('president')
    return get_admin_emails()


def _later_stage_people(production_id):
    """People who approve at a LATER step of this request's chain — they get
    an FYI heads-up on submission. Follows the chain, so e.g. Resident
    Producers no longer hear about org purchases they never approve."""
    chain = build_approval_chain(production_id)
    people = []
    for stage in chain[1:]:
        if stage == 'pending_treasurer':
            people += get_role_emails('treasurer')
        elif stage == 'pending_president':
            people += get_role_emails('president')
        elif stage == 'pending_resident_producer':
            people += get_role_emails('resident_producer')
    return people


def notify_statement_submitted(statement_title, items, default_production_id,
                               submitter_name, submitter_email):
    """One summary email per person for a whole statement, instead of one
    email per line item. Each approver gets the items that need their review;
    People at later steps of each item's chain also see it as FYI.
    The submitter gets one confirmation listing everything."""
    stage_labels = {
        'pending_producer':          "Producer",
        'pending_resident_producer': 'Resident Producer',
        'pending_treasurer':         'Treasurer',
        'pending_president':         'President',
    }

    # Work out each item's first stage and who acts on it
    rows = []
    for item in items:
        item = dict(item)
        pid = item.get('production_id') or default_production_id
        status = build_approval_chain(pid)[0]
        rows.append({
            'id': item['id'],
            'title': item['title'],
            'amount': float(item.get('estimated_cost') or 0),
            'type': item.get('type'),
            'status': status,
            'actors': _stage_action_recipients(status, pid),
            'later':  _later_stage_people(pid),
        })
    total = sum(r['amount'] for r in rows)
    sub_key = (submitter_email or '').strip().lower()

    # recipients: email(lower) -> {'email','action':[rows],'fyi':[rows]}
    recipients = {}
    def _slot(person):
        key = (person.get('email') or '').strip().lower()
        if not key:
            return None
        return recipients.setdefault(key, {'email': person['email'], 'action': [], 'fyi': []})

    for r in rows:
        actor_keys = set()
        for a in r['actors']:
            slot = _slot(a)
            if slot is not None:
                slot['action'].append(r)
                actor_keys.add((a.get('email') or '').strip().lower())
        for a in r['later']:
            key = (a.get('email') or '').strip().lower()
            if not key or key in actor_keys or key == sub_key:
                continue
            slot = _slot(a)
            if r not in slot['fyi']:
                slot['fyi'].append(r)

    def _table(rlist, show_stage):
        th = 'padding:6px 4px;color:#666;text-align:left;font-weight:500;border-bottom:1px solid #e0ddd6'
        td = 'padding:6px 4px;border-bottom:1px solid #eee'
        head = (f'<tr><th style="{th}">Item</th><th style="{th}">Type</th>'
                + (f'<th style="{th}">With</th>' if show_stage else '')
                + f'<th style="{th};text-align:right">Amount</th></tr>')
        body = ''
        for r in rlist:
            t = 'SAP' if r['type'] == 'sap' else 'Company Purchase'
            body += (f'<tr><td style="{td};font-weight:600">{r["title"]}</td><td style="{td}">{t}</td>'
                     + (f'<td style="{td}">{stage_labels.get(r["status"], "Approval queue")}</td>' if show_stage else '')
                     + f'<td style="{td};text-align:right">${r["amount"]:.2f}</td></tr>')
        sub = sum(r['amount'] for r in rlist)
        cols = 3 if show_stage else 2
        body += (f'<tr><td colspan="{cols}" style="padding:6px 4px;font-weight:600">Total</td>'
                 f'<td style="padding:6px 4px;text-align:right;font-weight:600">${sub:.2f}</td></tr>')
        return f'<table style="width:100%;border-collapse:collapse;margin:10px 0;font-size:14px">{head}{body}</table>'

    n = len(rows)
    intro = (f'<p><strong>{submitter_name}</strong> submitted the expense report '
             f'<strong>{statement_title}</strong> with {n} item{"s" if n != 1 else ""} '
             f'(${total:.2f} total).</p>')

    for key, slot in recipients.items():
        if key == sub_key and not slot['action']:
            continue
        html = intro
        if slot['action']:
            html += '<h3 style="margin:16px 0 4px;font-size:15px">Needs your review</h3>' + _table(slot['action'], False)
        if slot['fyi']:
            html += ('<h3 style="margin:16px 0 4px;font-size:15px">For your information</h3>'
                     '<p style="font-size:13px;color:#666;margin:0">No action needed from you yet on these. '
                     'You will get another email when one reaches your review step.</p>'
                     + _table(slot['fyi'], True))
        if slot['action']:
            k = len(slot['action'])
            subject = f'Expense report needs your review: {statement_title} ({k} item{"s" if k != 1 else ""})'
            title, cta = 'New Expense Report — Review Needed', 'Review in BloomBooks'
        else:
            subject = f'FYI — expense report submitted: {statement_title}'
            title, cta = 'New Expense Report Submitted (FYI)', 'View in BloomBooks'
        send_email(slot['email'], subject, email_html(title, html, cta, app_link('approvals' if slot['action'] else 'all-requests')))

    # One confirmation to the submitter
    first = (submitter_name or '').split()[0] if submitter_name else 'there'
    confirm = (f'<p>Hi {first}, your expense report <strong>{statement_title}</strong> has been submitted '
               f'and its items are in the approval queue.</p>'
               + _table(rows, True)
               + '<p style="font-size:13px;color:#666">You will receive updates by email as each item moves through approval.</p>')
    send_email(submitter_email, f'Expense report received: {statement_title}',
        email_html('Your Expense Report Was Received', confirm, 'View in BloomBooks', app_link('statements')))


def notify_request_status_change(req_id, req_title, submitter_id, new_status,
                                  acted_by_name, note, production_id, estimated_cost,
                                  actual_cost=None, req_type=None, private_note=None):
    """Notify relevant parties when a request status changes. A private note
    goes only to approvers, never to the submitter."""
    submitter = get_user_email(submitter_id)
    amount    = f'${float(actual_cost or estimated_cost):.2f}'
    note_html = f'<p><em>Note: {note}</em></p>' if note else ''
    sub_addr  = ((submitter or {}).get('email') or '').strip().lower()
    priv_for  = lambda addr: private_note_html(private_note) if (addr or '').strip().lower() != sub_addr else ''

    if new_status == 'pending_treasurer':
        if submitter:
            send_email(submitter['email'], f'✓ Approved, next stop Treasurer: {req_title}',
                email_html('Approved — Awaiting Treasurer',
                    f'<p><strong>{acted_by_name}</strong> approved your request for <strong>{req_title}</strong>. It is now with the Treasurer.</p>{note_html}',
                    'View in BloomBooks', app_link('request', req_id)))
        for a in get_admin_emails():
            send_email(a['email'], f'Awaiting treasurer review: {req_title}',
                email_html('Treasurer Review Needed',
                    f'<p><strong>{acted_by_name}</strong> approved <strong>{req_title}</strong> ({amount}). Treasurer review needed.</p>{note_html}' + priv_for(a['email']),
                    'Review in BloomBooks', app_link('request', req_id)))

    elif new_status == 'pending_resident_producer':
        if submitter:
            send_email(submitter['email'], f'✓ Approved, next stop Resident Producer: {req_title}',
                email_html('Approved — Awaiting Resident Producer',
                    f'<p><strong>{acted_by_name}</strong> approved your request for <strong>{req_title}</strong>. It now needs Resident Producer review.</p>{note_html}',
                    'View in BloomBooks', app_link('request', req_id)))
        for a in get_role_emails('resident_producer'):
            send_email(a['email'], f'Resident Producer review needed: {req_title}',
                email_html('Resident Producer Review Needed',
                    f'<p><strong>{acted_by_name}</strong> approved <strong>{req_title}</strong> ({amount}). Your review is needed.</p>{note_html}' + priv_for(a['email']),
                    'Review in BloomBooks', app_link('request', req_id)))

    elif new_status == 'pending_president':
        if submitter:
            send_email(submitter['email'], f'✓ Approved, next stop President: {req_title}',
                email_html('Approved — Awaiting President',
                    f'<p><strong>{acted_by_name}</strong> approved your request for <strong>{req_title}</strong>. It now needs President review.</p>{note_html}',
                    'View in BloomBooks', app_link('request', req_id)))
        for a in get_role_emails('president'):
            send_email(a['email'], f'President review needed: {req_title}',
                email_html('President Review Needed',
                    f'<p><strong>{acted_by_name}</strong> approved <strong>{req_title}</strong> ({amount}). Your review is needed.</p>{note_html}' + priv_for(a['email']),
                    'Review in BloomBooks', app_link('request', req_id)))

    elif new_status == 'approved':
        if submitter:
            if req_type == 'invoice':
                approved_body = (
                    f'<p>The invoice for <strong>{req_title}</strong> ({amount}) has been <strong>approved</strong>.</p>'
                    '<p>The treasurer will pay the vendor. You don\'t need to do anything else.</p>' + note_html
                )
                subject = f'Invoice approved for payment: {req_title}'
            elif req_type == 'sap':
                approved_body = (
                    f'<p>Your reimbursement request for <strong>{req_title}</strong> ({amount}) has been <strong>approved</strong>!</p>'
                    '<p>The treasurer will process your reimbursement.</p>' + note_html
                )
                subject = f'Approved for reimbursement: {req_title}'
            else:
                approved_body = (
                    f'<p>Your Company Purchase Request for <strong>{req_title}</strong> ({amount}) has been <strong>approved</strong>!</p>'
                    '<p>HWTC will make the purchase on your behalf.</p>' + note_html
                )
                subject = f'Approved — HWTC will purchase: {req_title}'
            send_email(submitter['email'], subject,
                email_html('Purchase Request Approved! ✓', approved_body, 'View in BloomBooks', app_link('request', req_id)))

    elif new_status == 'denied':
        if submitter:
            denied_body = (
                f'<p>Your request for <strong>{req_title}</strong> was not approved at this time.</p>'
                + (f'<p><strong>Reason:</strong> {note}</p>' if note else '')
                + '<p style="font-size:13px;color:#666">Please reach out to the treasurer or producer with any questions.</p>'
            )
            send_email(submitter['email'], f'Request not approved: {req_title}',
                email_html('Purchase Request — Not Approved', denied_body, 'View in BloomBooks', app_link('request', req_id)))
        denied_admin_body = f'<p><strong>{acted_by_name}</strong> denied the request for <strong>{req_title}</strong>.</p>{note_html}'
        for a in get_admin_emails():
            send_email(a['email'], f'Request denied: {req_title}',
                email_html('Request Denied', denied_admin_body + priv_for(a['email']), 'View in BloomBooks', app_link('request', req_id)))
        if production_id:
            for p in get_production_producers(production_id):
                send_email(p['email'], f'Request denied: {req_title}',
                    email_html('Request Denied', denied_admin_body + priv_for(p['email']), 'View in BloomBooks', app_link('request', req_id)))


def notify_reimbursement_paid(user_id, amount, method, req_title):
    """Notify volunteer their reimbursement has been processed."""
    u = get_user_email(user_id)
    if not u:
        return
    paid_body = (
        f'<p>Hi {u["name"].split()[0]}, your reimbursement has been processed.</p>'
        f'<table style="width:100%;border-collapse:collapse;margin:12px 0">'
        f'<tr><td style="padding:5px 0;color:#666;width:100px">Request</td><td style="padding:5px 0;font-weight:600">{req_title}</td></tr>'
        f'<tr><td style="padding:5px 0;color:#666">Amount</td><td style="padding:5px 0;font-weight:600">${float(amount):.2f}</td></tr>'
        f'<tr><td style="padding:5px 0;color:#666">Method</td><td style="padding:5px 0">{method or "—"}</td></tr>'
        f'</table>'
        f'<p style="font-size:13px;color:#666">Thank you for your contribution to Horizon West Theater Company!</p>'
    )
    send_email(u['email'], f'Reimbursement processed: ${float(amount):.2f}',
        email_html('You Have Been Reimbursed!', paid_body))


def notify_invoice_paid(user_id, amount, method, req_title):
    """Tell the person who submitted a vendor invoice that it was paid."""
    u = get_user_email(user_id)
    if not u:
        return
    body = (f'<p>Hi {u["name"].split()[0]}, the vendor invoice for <strong>{req_title}</strong> '
            f'(${float(amount):.2f}) has been paid{(" by " + method) if method else ""}.</p>'
            '<p style="font-size:13px;color:#666">No action needed — this is just to let you know it\'s settled.</p>')
    send_email(u['email'], f'Invoice paid: {req_title}', email_html('Invoice Paid', body))


def notify_reimbursement_batch_paid(user_id, items, total, method):
    """One email for several reimbursements paid in a single transfer."""
    u = get_user_email(user_id)
    if not u:
        return
    rows = ''.join(
        f'<tr><td style="padding:4px 0">{i["title"]}</td>'
        f'<td style="padding:4px 0;text-align:right">${float(i["amount"]):.2f}</td></tr>'
        for i in items)
    body = (
        f'<p>Hi {u["name"].split()[0]}, your reimbursement has been processed as one payment '
        f'covering {len(items)} requests.</p>'
        f'<table style="width:100%;border-collapse:collapse;margin:12px 0">{rows}'
        f'<tr><td style="padding:6px 0;border-top:1px solid #ddd;font-weight:600">Total</td>'
        f'<td style="padding:6px 0;border-top:1px solid #ddd;text-align:right;font-weight:600">${float(total):.2f}</td></tr>'
        f'</table>'
        f'<p style="font-size:13px;color:#666">Method: {method or "—"}</p>'
        f'<p style="font-size:13px;color:#666">Thank you for your contribution to Horizon West Theater Company!</p>'
    )
    send_email(u['email'], f'Reimbursement processed: ${float(total):.2f} ({len(items)} items)',
        email_html('You Have Been Reimbursed!', body))


def notify_welcome(name, email, temp_password, role):
    """Welcome email to newly created user with their login details."""
    role_label = role.replace('_', ' ').title()
    training_note = (
        '<p style="font-size:13px;color:#666">Purchasing training is required and comes first — everything else in '
        'BloomBooks (submitting a request, adding a receipt, anything) stays locked until it\'s complete.</p>'
    ) if role != 'admin' else ''
    welcome_body = (
        f'<p>An account has been created for you in BloomBooks, the purchasing, reimbursement, and contractor management system for Horizon West Theater Company.</p>'
        f'<table style="width:100%;border-collapse:collapse;margin:12px 0;background:#fff;border:1px solid #e0ddd6;border-radius:6px">'
        f'<tr><td style="padding:8px 12px;color:#666;border-bottom:1px solid #e0ddd6;width:100px">Email</td><td style="padding:8px 12px;font-weight:600;border-bottom:1px solid #e0ddd6">{email}</td></tr>'
        f'<tr><td style="padding:8px 12px;color:#666;border-bottom:1px solid #e0ddd6">Password</td><td style="padding:8px 12px;font-weight:600;color:#0f6e56;border-bottom:1px solid #e0ddd6">{temp_password}</td></tr>'
        f'<tr><td style="padding:8px 12px;color:#666">Role</td><td style="padding:8px 12px">{role_label}</td></tr>'
        f'</table>'
        f'{training_note}'
        '<p style="font-size:13px;color:#666">A quick summary of how purchasing works:</p>'
        '<ul style="font-size:13px;color:#666;padding-left:18px;margin:4px 0 12px">'
        '<li>Budgets are approved in advance. Once your budget is approved, you can spend within it at your discretion.</li>'
        '<li>Already bought something within your budget? Submit a <strong>SAP</strong> request with your receipt to get reimbursed.</li>'
        '<li>Don\'t have the means to pay out of pocket? Submit a <strong>Company Purchase Request</strong> and HWTC will buy it directly.</li>'
        '<li>Having a receipt doesn\'t automatically make something reimbursable — it still needs to be within budget and follow purchasing guidelines.</li>'
        '</ul>'
    )
    send_email(email, 'Welcome to BloomBooks — Horizon West Theater Company',
        email_html(f'Welcome to BloomBooks, {name.split()[0]}!', welcome_body,
                   'Sign in & start training' if role != 'admin' else 'Sign in to BloomBooks', APP_URL))


# ─── Auth routes ─────────────────────────────────────────────────────────────
@app.route('/api/auth/login', methods=['POST'])
def login():
    data = request.json
    conn = get_db()
    u = conn.execute('SELECT * FROM bb_users WHERE email=%s AND password=%s',
                     (data['email'].strip().lower(), hash_pw(data['password']))).fetchone()
    conn.close()
    if not u:
        return jsonify({'error': 'Invalid email or password'}), 401
    session['user_id'] = u['id']
    return jsonify({'user': dict(u)})

@app.route('/api/auth/logout', methods=['POST'])
def logout():
    session.clear()
    return jsonify({'ok': True})

@app.route('/api/auth/me', methods=['GET'])
def me():
    u = current_user()
    if not u:
        return jsonify({'user': None})
    return jsonify({'user': u})

@app.route('/api/auth/register', methods=['POST'])
def register():
    # Public self-registration is disabled. Accounts are created by an
    # admin/treasurer/president via the Users page (/api/users/create).
    return jsonify({'error': 'Self-registration is disabled. Please contact an administrator for access.'}), 403

# ─── Users (admin) ───────────────────────────────────────────────────────────
@app.route('/api/users', methods=['GET'])
def list_users():
    # Also powers the member-picker dropdown when adding people to a
    # production/budget — Resident Producer needs read access for that even
    # though account creation/editing stays admin/treasurer/president only.
    err = require_auth(['admin', 'treasurer', 'president', 'resident_producer'])
    if err: return err
    conn = get_db()
    users = conn.execute('SELECT id,name,email,role,training_complete,created_at FROM bb_users ORDER BY name').fetchall()
    conn.close()
    return jsonify([dict(u) for u in users])

@app.route('/api/users/create', methods=['POST'])
def create_user():
    err = require_auth(['admin','treasurer','president'])
    if err: return err
    data = request.json
    name     = data.get('name', '').strip()
    email    = data.get('email', '').strip().lower()
    password = data.get('password', '')
    role     = data.get('role', 'volunteer')
    training = int(data.get('training_complete', 0))
    if not name or not email or not password:
        return jsonify({'error': 'Name, email and password are required'}), 400
    conn = get_db()
    try:
        conn.execute('INSERT INTO bb_users (name,email,password,role,training_complete,is_active) VALUES (%s,%s,%s,%s,%s,%s)',
                     (name, email, hash_pw(password), role, training, 1))
        conn.commit()
        conn.close()
        notify_welcome(name, email, password, role)
        return jsonify({'ok': True})
    except psycopg2.IntegrityError:
        conn.close()
        return jsonify({'error': 'An account with that email already exists'}), 409

# ─── Budgets ─────────────────────────────────────────────────────────────────
@app.route('/api/budgets', methods=['GET'])
def list_budgets():
    err = require_auth()
    if err: return err
    u = current_user()
    conn = get_db()
    is_admin = u['role'] in ('admin','treasurer','president','resident_producer')
    can_org = is_admin or bool(u.get('can_submit_org_level'))
    owned_ids = user_owned_budget_ids(u['id'])
    if is_admin:
        budgets = conn.execute('''SELECT b.*,p.name as production_name,p.status as production_status FROM bb_budgets b
                                  LEFT JOIN bb_productions p ON b.production_id=p.id
                                  ORDER BY b.is_active DESC,p.name,b.name''').fetchall()
    else:
        # Only productions where this user is specifically a Producer grant
        # blanket visibility into every department budget on that show —
        # being added as a plain Team Member no longer does; a Team Member
        # only sees budgets they're explicitly assigned to own (owned_ids
        # below). Archived/closed shows don't grant this either way, even
        # for a Producer — those stay visible only via explicit ownership.
        producer_ids = [r['production_id'] for r in conn.execute(
            '''SELECT pm.production_id FROM bb_production_members pm
               JOIN bb_productions p ON pm.production_id=p.id
               WHERE pm.user_id=%s AND pm.member_role='producer'
                 AND p.status NOT IN ('archived','closed')''', (u['id'],)).fetchall()]
        clauses, params = [], []
        if producer_ids:
            ph = ','.join(['%s']*len(producer_ids))
            clauses.append(f'b.production_id IN ({ph})'); params.extend(producer_ids)
        if owned_ids:
            ph = ','.join(['%s']*len(owned_ids))
            clauses.append(f'b.id IN ({ph})'); params.extend(owned_ids)
        if can_org:
            clauses.append('b.production_id IS NULL')
        if clauses:
            where = '(' + ' OR '.join(clauses) + ') AND b.is_active=1'
            budgets = conn.execute(f'''SELECT b.*,p.name as production_name,p.status as production_status FROM bb_budgets b
                                       LEFT JOIN bb_productions p ON b.production_id=p.id
                                       WHERE {where}''', params).fetchall()
        else:
            budgets = []
    pending = pending_by_budget(conn)
    conn.close()
    owned_set = set(owned_ids)
    result = []
    for b in budgets:
        bd = dict(b)
        bd['i_own'] = bd['id'] in owned_set
        bd['pending'] = pending.get(bd['id'], 0)
        result.append(bd)
    return jsonify(result)

@app.route('/api/budgets', methods=['POST'])
def create_budget():
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    data = request.json
    prod_id   = data.get('production_id') or None
    parent_id = data.get('parent_id') or None
    if u['role'] not in ('admin','treasurer','president','resident_producer','producer'):
        if not prod_id or not is_producer_of(u['id'],int(prod_id)):
            return jsonify({'error':'Insufficient permissions'}),403
    # Parent categories have no amount of their own — children roll up to them
    amount = 0 if data.get('is_category') else float(data.get('total_amount', 0))
    conn = get_db()
    # A department budget's amount must come from what's actually left to
    # allocate (approved total minus hard costs minus what's already been
    # given to other departments) — not a number typed in isolation. This is
    # the same math the bulk allocation flow uses, just applied to a single
    # manual add. Only applies to production departments with a real amount;
    # org-level budgets and $0/category placeholders skip this.
    if prod_id and amount > 0:
        prod = conn.execute('SELECT total_budget, hard_costs_total FROM bb_productions WHERE id=%s', (prod_id,)).fetchone()
        if prod:
            prod = dict(prod)
            existing_total = conn.execute(
                'SELECT COALESCE(SUM(total_amount),0) as t FROM bb_budgets WHERE production_id=%s AND is_active=1' + DEPT_ONLY,
                (prod_id,)).fetchone()['t']
            remaining = round((prod.get('total_budget') or 0) - (prod.get('hard_costs_total') or 0) - (existing_total or 0), 2)
            if amount > remaining + 0.01:
                conn.close()
                return jsonify({'error': f'This would exceed the remaining unallocated balance (${remaining:,.2f} left)'}), 400
    conn.execute('INSERT INTO bb_budgets (name,area,season,total_amount,production_id,parent_id) VALUES (%s,%s,%s,%s,%s,%s)',
                 (data['name'], data.get('area','General'), data.get('season',''), amount, prod_id, parent_id))
    conn.commit(); conn.close()
    return jsonify({'ok':True})

@app.route('/api/budgets/<int:bid>', methods=['PATCH'])
def update_budget(bid):
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    conn = get_db()
    b = conn.execute('SELECT * FROM bb_budgets WHERE id=%s',(bid,)).fetchone()
    if not b: conn.close(); return jsonify({'error':'Not found'}),404
    b = dict(b)
    if u['role'] not in ('admin','treasurer','president','resident_producer'):
        if not b.get('production_id') or not is_producer_of(u['id'],b['production_id']):
            conn.close(); return jsonify({'error':'Insufficient permissions'}),403
    data = request.json
    if b.get('hard_cost_kind') and any(k in data for k in ('total_amount', 'name', 'is_active', 'parent_id', 'production_id')):
        conn.close()
        return jsonify({'error': 'License and venue lines follow the hard costs on the Budget Approval tab — change them there.'}), 400
    # Same reconciliation as create_budget — increasing a department's amount
    # is really just a delayed version of setting it, so it needs the same
    # check against what's actually left to allocate (excluding this
    # department's own current amount from the "already spoken for" total).
    if 'total_amount' in data and b.get('production_id'):
        new_amount = float(data['total_amount'] or 0)
        if new_amount > (b.get('total_amount') or 0):
            prod = conn.execute('SELECT total_budget, hard_costs_total FROM bb_productions WHERE id=%s', (b['production_id'],)).fetchone()
            if prod:
                prod = dict(prod)
                existing_total = conn.execute(
                    'SELECT COALESCE(SUM(total_amount),0) as t FROM bb_budgets WHERE production_id=%s AND is_active=1 AND id!=%s' + DEPT_ONLY,
                    (b['production_id'], bid)).fetchone()['t']
                remaining = round((prod.get('total_budget') or 0) - (prod.get('hard_costs_total') or 0) - (existing_total or 0), 2)
                if new_amount > remaining + 0.01:
                    conn.close()
                    return jsonify({'error': f'This would exceed the remaining unallocated balance (${remaining:,.2f} left)'}), 400
    fields,vals = [],[]
    for f in ['name','area','season','total_amount','is_active','parent_id']:
        if f in data:
            fields.append(f'{f}=%s'); vals.append(data[f])
    if fields:
        vals.append(bid)
        conn.execute(f'UPDATE bb_budgets SET {",".join(fields)} WHERE id=%s', vals)
        # Archiving/restoring a category takes its sub-budgets with it, so
        # nothing is left orphaned (visible in dropdowns but not the tracker).
        if 'is_active' in data:
            conn.execute('UPDATE bb_budgets SET is_active=%s WHERE parent_id=%s', (data['is_active'], bid))
        conn.commit()
    if 'is_active' in data:
        log_action(u['id'], 'archived_budget' if not data['is_active'] else 'restored_budget', 'budget', bid, b.get('name'))
    conn.close()
    return jsonify({'ok':True})

@app.route('/api/budgets/<int:bid>', methods=['DELETE'])
def delete_budget(bid):
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    conn = get_db()
    b = conn.execute('SELECT * FROM bb_budgets WHERE id=%s',(bid,)).fetchone()
    if not b: conn.close(); return jsonify({'error':'Not found'}),404
    b = dict(b)
    if u['role'] not in ('admin','treasurer','president','resident_producer'):
        if not b.get('production_id') or not is_producer_of(u['id'],b['production_id']):
            conn.close(); return jsonify({'error':'Insufficient permissions'}),403
    if b.get('hard_cost_kind'):
        conn.close(); return jsonify({'error': 'License and venue lines can’t be deleted — they follow the show’s hard costs.'}),400
    conn.execute('UPDATE bb_purchase_requests SET budget_id=NULL WHERE budget_id=%s',(bid,))
    conn.execute('DELETE FROM bb_budget_members WHERE budget_id=%s',(bid,))
    conn.execute('UPDATE bb_budgets SET parent_id=NULL WHERE parent_id=%s',(bid,))
    conn.execute('DELETE FROM bb_budgets WHERE id=%s',(bid,))
    conn.commit(); conn.close()
    log_action(u['id'],'deleted_budget','budget',bid,b['name'])
    return jsonify({'ok':True})

# ─── Purchase Requests ────────────────────────────────────────────────────────
@app.route('/api/requests', methods=['GET'])
def list_requests():
    err = require_auth()
    if err: return err
    u = current_user()
    conn = get_db()
    is_admin = u['role'] in ('admin','treasurer','president','resident_producer')
    producer_ids = [r['production_id'] for r in
                    conn.execute('SELECT production_id FROM bb_production_members WHERE user_id=%s AND member_role=%s',
                                 (u['id'],'producer')).fetchall()]
    owned_budget_rows = conn.execute('SELECT budget_id FROM bb_budget_members WHERE user_id=%s',(u['id'],)).fetchall()
    owned_budget_ids = [r['budget_id'] for r in owned_budget_rows]

    base = '''SELECT r.*,
                (SELECT si.statement_id FROM bb_statement_items si WHERE si.request_id=r.id LIMIT 1) AS statement_id,
                (SELECT st.title FROM bb_statement_items si JOIN bb_statements st ON st.id=si.statement_id
                  WHERE si.request_id=r.id LIMIT 1) AS statement_title,
                sub.name as submitter_name, sub.email as submitter_email,
                b.name as budget_name, b.area as budget_area,
                b.total_amount as budget_total, b.spent as budget_spent,
                p.name as production_name
              FROM bb_purchase_requests r
              LEFT JOIN bb_users sub ON r.submitted_by=sub.id
              LEFT JOIN bb_budgets b ON r.budget_id=b.id
              LEFT JOIN bb_productions p ON r.production_id=p.id'''

    status_filter = request.args.get('status')
    mine_only     = request.args.get('mine') == '1'
    prod_filter   = request.args.get('production_id')
    conditions, params = [], []

    if mine_only:
        conditions.append('r.submitted_by=%s'); params.append(u['id'])
    elif not is_admin:
        sub_conds = ['r.submitted_by=%s']
        sub_params = [u['id']]
        if producer_ids:
            ph = ','.join(['%s']*len(producer_ids))
            sub_conds.append(f'r.production_id IN ({ph})')
            sub_params.extend(producer_ids)
        if owned_budget_ids:
            ph = ','.join(['%s']*len(owned_budget_ids))
            sub_conds.append(f'r.budget_id IN ({ph})')
            sub_params.extend(owned_budget_ids)
        conditions.append(f'({" OR ".join(sub_conds)})'); params.extend(sub_params)

    if status_filter: conditions.append('r.status=%s'); params.append(status_filter)
    if prod_filter:   conditions.append('r.production_id=%s'); params.append(int(prod_filter))
    if conditions: base += ' WHERE ' + ' AND '.join(conditions)
    base += ' ORDER BY r.submitted_at DESC'

    rows = conn.execute(base, params).fetchall()
    pending = pending_by_budget(conn)
    pn_counts = {r['request_id']: r['n'] for r in conn.execute(
        'SELECT request_id, COUNT(*) AS n FROM bb_request_private_notes GROUP BY request_id').fetchall()}
    my_prod_ids = {r['production_id'] for r in conn.execute(
        "SELECT production_id FROM bb_production_members WHERE user_id=%s AND member_role='producer'", (u['id'],)).fetchall()}
    conn.close()
    result = []
    for row in rows:
        r = dict(row)
        r['budget_pending'] = pending.get(r.get('budget_id'), 0)
        # The table stores the kind in `type` ('sap' / 'pre_approval'); there is
        # no is_sap column, so the UI's r.is_sap was always undefined and every
        # request displayed as a Company Purchase. Derive it here.
        r['is_sap'] = 1 if r.get('type') == 'sap' else 0
        r['is_invoice'] = 1 if r.get('type') == 'invoice' else 0
        if r.get('submitted_by') != u['id'] and (u['role'] in APPROVER_ROLES or r.get('production_id') in my_prod_ids):
            r['private_note_count'] = pn_counts.get(r['id'], 0)   # absent = this user can't see private notes
        r['item_links'] = clean_item_links(r.get('item_links')) or ([{'url': r['item_url'], 'label': ''}] if r.get('item_url') else [])
        conn2 = get_db()
        receipts = conn2.execute('SELECT * FROM bb_receipts WHERE request_id=%s',(r['id'],)).fetchall()
        r['receipts'] = [dict(rec) for rec in receipts]
        conn2.close()
        # can_act: same rules as _actor_authorized_for_stage (which the approve
        # endpoint enforces), so the UI shows Approve/Deny exactly when the
        # server will accept it. Producer stage is checked against production
        # membership (producer_ids above), not the user's global role.
        st = r.get('status')
        if u['role'] == 'admin':
            can_act = st in ('pending_producer','pending_resident_producer','pending_treasurer','pending_president')
        elif st == 'pending_producer':
            can_act = r.get('production_id') in producer_ids
        elif st == 'pending_resident_producer':
            can_act = u['role'] == 'resident_producer'
        elif st == 'pending_treasurer':
            can_act = u['role'] == 'treasurer'
        elif st == 'pending_president':
            can_act = u['role'] == 'president'
        else:
            can_act = False
        r['can_act'] = can_act
        result.append(r)
    return jsonify(result)

@app.route('/api/requests', methods=['POST'])
def create_request():
    err = require_auth()
    if err: return err
    u = current_user()
    data = request.json
    is_sap   = 1 if data.get('is_sap') else 0
    req_type = 'invoice' if data.get('type') == 'invoice' else ('sap' if is_sap else 'pre_approval')
    if req_type == 'invoice' and not (data.get('vendor') or '').strip():
        return jsonify({'error': 'Enter the vendor who sent the invoice'}), 400
    is_emergency = 1 if data.get('is_emergency') and req_type == 'sap' else 0
    purchase_method = data.get('purchase_method', 'in_store')
    item_links = clean_item_links(data.get('item_links'))
    item_url = item_links[0]['url'] if item_links else data.get('item_url', '')
    budget_id = data.get('budget_id') or None
    prod_id  = production_for_budget(budget_id, data.get('production_id'))
    # Enforce budget permissions — block org-level budgets for non-owners, etc.
    if budget_id and not user_can_use_budget(u, int(budget_id)):
        return jsonify({'error': 'You are not permitted to submit against that budget.'}), 403
    chain = build_approval_chain(int(prod_id) if prod_id else None)
    status = chain[0]
    conn = get_db()
    conn.execute(
        '''INSERT INTO bb_purchase_requests
           (type,status,title,description,vendor,estimated_cost,budget_id,production_id,
            submitted_by,is_emergency,emergency_reason,authorized_by,purchase_method,item_url,
            approval_chain,approval_step)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
        (req_type, status, data['title'], data.get('description',''), data.get('vendor',''),
         float(data['estimated_cost']), data.get('budget_id') or None,
         prod_id, u['id'], is_emergency, data.get('emergency_reason',''), data.get('authorized_by',''),
         purchase_method, item_url, json.dumps(chain), 0)
    )
    row = conn.execute('SELECT lastval() AS id').fetchone()
    req_id = row['id']
    if req_type == 'invoice':
        conn.execute('UPDATE bb_purchase_requests SET invoice_number=%s, invoice_due_date=%s WHERE id=%s',
                     ((data.get('invoice_number') or '').strip()[:60] or None,
                      (data.get('invoice_due_date') or '').strip()[:10] or None, req_id))
    if item_links:
        conn.execute('UPDATE bb_purchase_requests SET item_links=%s WHERE id=%s', (json.dumps(item_links), req_id))
    conn.commit()
    conn.close()
    log_action(u['id'], 'submitted_request', 'request', req_id, data['title'])
    notify_request_submitted(
        req_id=req_id, req_title=data['title'],
        submitter_name=u['name'], submitter_email=u['email'],
        estimated_cost=data['estimated_cost'], req_type=req_type,
        purchase_method=purchase_method, item_url=item_url,
        production_id=int(prod_id) if prod_id else None, status=status
    )
    return jsonify({'ok': True, 'id': req_id})

@app.route('/api/requests/<int:rid>', methods=['DELETE'])
def delete_request(rid):
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    conn = get_db()
    req = conn.execute('SELECT * FROM bb_purchase_requests WHERE id=%s',(rid,)).fetchone()
    if not req: conn.close(); return jsonify({'error':'Not found'}),404
    req = dict(req)
    # Submitter can delete their own pending requests; admins/treasurer/president can delete anything
    is_admin = u['role'] in ('admin','treasurer','president')
    is_owner = req['submitted_by'] == u['id']
    is_pending = req['status'].startswith('pending_')
    if not is_admin and not (is_owner and is_pending):
        conn.close()
        return jsonify({'error': 'You can only delete your own pending requests'}),403
    # Clean up related records first
    conn.execute('DELETE FROM bb_receipts WHERE request_id=%s',(rid,))
    conn.execute('DELETE FROM bb_reimbursements WHERE request_id=%s',(rid,))
    # If already approved, reverse the budget spend
    if req['status'] in ('approved','reimbursed') and req.get('budget_id') and req.get('actual_cost'):
        conn.execute('UPDATE bb_budgets SET spent=GREATEST(0,spent-%s) WHERE id=%s',
                     (req['actual_cost'], req['budget_id']))
    conn.execute('DELETE FROM bb_purchase_requests WHERE id=%s',(rid,))
    conn.commit(); conn.close()
    log_action(u['id'],'deleted_request','request',rid,req['title'])
    return jsonify({'ok':True})

def _stage_columns(stage):
    """Which note/acted_by/acted_at columns to write for a given pending_* stage."""
    return {
        'pending_producer':          ('producer_note', 'producer_acted_by', 'producer_acted_at'),
        'pending_resident_producer': ('resident_producer_note', 'resident_producer_acted_by', 'resident_producer_acted_at'),
        'pending_treasurer':         ('treasurer_note', 'treasurer_acted_by', 'treasurer_acted_at'),
        'pending_president':         ('president_note', 'president_acted_by', 'president_acted_at'),
    }.get(stage)

def _actor_authorized_for_stage(u, stage, production_id):
    """Is this user allowed to act on the request at its current stage?
    Admin can act at any stage as an override."""
    if u['role'] == 'admin':
        return True
    if stage == 'pending_producer':
        return is_producer_of(u['id'], production_id)
    if stage == 'pending_resident_producer':
        return u['role'] == 'resident_producer'
    if stage == 'pending_treasurer':
        return u['role'] == 'treasurer'
    if stage == 'pending_president':
        return u['role'] == 'president'
    return False

def _apply_request_action(conn, u, req, chain, step, action, note, actual=None):
    """Approve or deny one request at its current stage (caller has already
    checked the stage and the user's authority). Writes only — the caller
    commits and sends notifications. Returns the new status."""
    rid, stage = req['id'], req['status']
    now = datetime.now().isoformat()
    note_col, by_col, at_col = _stage_columns(stage)
    if action == 'deny':
        new_status = 'denied'
        conn.execute(f'UPDATE bb_purchase_requests SET status=%s,{note_col}=%s,{by_col}=%s,{at_col}=%s,updated_at=%s WHERE id=%s',
                     (new_status, note, u['id'], now, now, rid))
        return new_status
    next_step = step + 1
    if next_step >= len(chain):
        new_status = 'approved'
        actual = float(actual if actual not in (None, '') else (req.get('actual_cost') or req['estimated_cost']))
        conn.execute(f'''UPDATE bb_purchase_requests
                          SET status=%s,{note_col}=%s,{by_col}=%s,{at_col}=%s,actual_cost=%s,approval_step=%s,updated_at=%s
                          WHERE id=%s''',
                     (new_status, note, u['id'], now, actual, next_step, now, rid))
        conn.execute('UPDATE bb_budgets SET spent=spent+%s WHERE id=%s', (actual, req['budget_id']))
        conn.execute('INSERT INTO bb_reimbursements (request_id,user_id,amount,payee_type) VALUES (%s,%s,%s,%s)',
                     (rid, req['submitted_by'], actual, 'vendor' if req.get('type') == 'invoice' else 'submitter'))
    else:
        new_status = chain[next_step]
        conn.execute(f'UPDATE bb_purchase_requests SET status=%s,{note_col}=%s,{by_col}=%s,{at_col}=%s,approval_step=%s,updated_at=%s WHERE id=%s',
                     (new_status, note, u['id'], now, next_step, now, rid))
    return new_status

# ─── Private approver notes ───────────────────────────────────────────────────
# Approvers can leave notes for each other on a request. The submitter never
# sees them — not in BloomBooks, not in emails — even if they also hold an
# approver role (a treasurer submitting their own request, say).
APPROVER_ROLES = ('admin', 'treasurer', 'president', 'resident_producer')

def can_see_private_notes(u, req):
    if not u or not req or u['id'] == req.get('submitted_by'):
        return False
    return u['role'] in APPROVER_ROLES or bool(req.get('production_id') and is_producer_of(u['id'], req['production_id']))

def add_private_note(conn, u, req, note, stage=None):
    note = (note or '').strip()
    if note:
        conn.execute('INSERT INTO bb_request_private_notes (request_id, user_id, stage, note) VALUES (%s,%s,%s,%s)',
                     (req['id'], u['id'], stage or req.get('status'), note[:2000]))
    return note

def private_note_html(note):
    return (f'<div style="margin:10px 0;padding:8px 12px;background:#F3F4F6;border-left:3px solid #6B7280;font-size:13px">'
            f'<strong>Private note for approvers:</strong> {note}<br><span style="color:#888;font-size:11px">'
            f'The person who submitted this can\'t see it.</span></div>') if note else ''

@app.route('/api/requests/<int:rid>/private-notes', methods=['GET'])
def list_private_notes(rid):
    u = current_user()
    if not u: return jsonify({'error': 'Not authenticated'}), 401
    conn = get_db()
    req = conn.execute('SELECT * FROM bb_purchase_requests WHERE id=%s', (rid,)).fetchone()
    if not req or not can_see_private_notes(u, dict(req)):
        conn.close(); return jsonify({'error': 'Not found'}), 404
    rows = [dict(r) for r in conn.execute('''SELECT n.id, n.stage, n.note, n.created_at, us.name AS author
                                              FROM bb_request_private_notes n LEFT JOIN bb_users us ON us.id=n.user_id
                                              WHERE n.request_id=%s ORDER BY n.id''', (rid,)).fetchall()]
    conn.close()
    return jsonify(rows)

@app.route('/api/requests/<int:rid>/private-notes', methods=['POST'])
def create_private_note(rid):
    u = current_user()
    if not u: return jsonify({'error': 'Not authenticated'}), 401
    note = ((request.json or {}).get('note') or '').strip()
    if not note: return jsonify({'error': 'Write a note first'}), 400
    conn = get_db()
    req = conn.execute('SELECT * FROM bb_purchase_requests WHERE id=%s', (rid,)).fetchone()
    if not req or not can_see_private_notes(u, dict(req)):
        conn.close(); return jsonify({'error': 'Not found'}), 404
    add_private_note(conn, u, dict(req), note)
    conn.commit(); conn.close()
    log_action(u['id'], 'added_private_note', 'request', rid)
    return jsonify({'ok': True})

@app.route('/api/requests/<int:rid>/approve', methods=['POST'])
def approve_request(rid):
    u = current_user()
    if not u:
        return jsonify({'error': 'Not authenticated'}), 401
    data = request.json or {}
    action = data.get('action')  # 'approve' or 'deny'
    note   = data.get('note', '')

    conn = get_db()
    req = conn.execute('SELECT * FROM bb_purchase_requests WHERE id=%s', (rid,)).fetchone()
    if not req:
        conn.close()
        return jsonify({'error': 'Request not found'}), 404
    req = dict(req)
    stage = req['status']
    now = datetime.now().isoformat()

    chain = json.loads(req.get('approval_chain') or '[]')
    # Back-compat: older rows created before this chain existed won't have one stored.
    if not chain:
        chain = build_approval_chain(req.get('production_id'))
    step = req.get('approval_step') or 0
    if step >= len(chain) or chain[step] != stage:
        conn.close()
        return jsonify({'error': 'This request is not currently awaiting action at this stage'}), 400

    if not _actor_authorized_for_stage(u, stage, req.get('production_id')):
        conn.close()
        return jsonify({'error': 'You are not permitted to act on this request at its current stage'}), 403

    if action not in ('approve', 'deny'):
        conn.close()
        return jsonify({'error': "Action must be 'approve' or 'deny'"}), 400
    actual = data.get('actual_cost', req['estimated_cost'])
    private = add_private_note(conn, u, req, data.get('private_note'), stage) if can_see_private_notes(u, req) else ''
    new_status = _apply_request_action(conn, u, req, chain, step, action, note, actual)

    conn.commit()
    conn.close()

    log_action(u['id'], f'{action}d_request', 'request', rid, f'status→{new_status}')
    notify_request_status_change(
        req_id=rid, req_title=req['title'],
        submitter_id=req['submitted_by'], new_status=new_status,
        acted_by_name=u['name'], note=note, private_note=private,
        production_id=req.get('production_id'),
        estimated_cost=req['estimated_cost'],
        actual_cost=req.get('actual_cost'),
        req_type=req.get('type')
    )
    return jsonify({'ok': True, 'new_status': new_status})

STAGE_NAMES = {'pending_producer': 'Producer', 'pending_resident_producer': 'Resident Producer',
               'pending_treasurer': 'Treasurer', 'pending_president': 'President'}

def notify_bulk_actions(done, acted_by, note, report_title, actor_email='', private_note=''):
    """One email per person for a batch of approvals on an expense report:
    the submitter gets a summary, each next-stage approver gets one list."""
    note_html = f'<p style="color:#666;font-size:13px"><em>Note: {note}</em></p>' if note else ''
    def rows(items):
        return ''.join(f'<tr><td style="padding:3px 0">{i["title"]}</td>'
                       f'<td style="padding:3px 0;text-align:right">${float(i["amount"]):,.2f}</td></tr>' for i in items)
    # submitter summary
    by_sub = {}
    for d in done:
        by_sub.setdefault(d['submitted_by'], []).append(d)
    for sid, items in by_sub.items():
        sub = get_user_email(sid)
        if not sub: continue
        approved = [i for i in items if i['new_status'] == 'approved']
        moving = [i for i in items if i['new_status'].startswith('pending_')]
        denied = [i for i in items if i['new_status'] == 'denied']
        parts = []
        if approved: parts.append(f'<p><strong>Fully approved</strong> ({len(approved)}):</p><table style="width:100%">{rows(approved)}</table>')
        if moving:
            nxt = sorted({STAGE_NAMES.get(i['new_status'], '') for i in moving})
            parts.append(f'<p><strong>Approved, next stop {", ".join(nxt)}</strong> ({len(moving)}):</p><table style="width:100%">{rows(moving)}</table>')
        if denied: parts.append(f'<p><strong>Not approved</strong> ({len(denied)}):</p><table style="width:100%">{rows(denied)}</table>')
        body = f'<p><strong>{acted_by}</strong> reviewed {len(items)} item{"s" if len(items) != 1 else ""} on your expense report <strong>{report_title}</strong>.</p>' + ''.join(parts) + note_html
        send_email(sub['email'], f'Expense report reviewed: {report_title}',
                   email_html('Expense Report Reviewed', body, 'View in BloomBooks', app_link('my-requests')))
    # next approvers: one email each
    by_person = {}
    for d in done:
        if not d['new_status'].startswith('pending_'): continue
        for a in _stage_action_recipients(d['new_status'], d.get('production_id')):
            key = (a.get('email') or '').strip().lower()
            if not key or key == (actor_email or '').strip().lower(): continue
            by_person.setdefault(key, {'email': a['email'], 'items': []})['items'].append(d)
    for person in by_person.values():
        items = person['items']
        total = sum(float(i['amount']) for i in items)
        body = (f'<p><strong>{acted_by}</strong> approved {len(items)} item{"s" if len(items) != 1 else ""} '
                f'from the expense report <strong>{report_title}</strong> (${total:,.2f}). Your review is needed.</p>'
                f'<table style="width:100%">{rows(items)}</table>{note_html}')
        submitters = {(get_user_email(i['submitted_by']) or {}).get('email', '').strip().lower() for i in items}
        if private_note and person['email'].strip().lower() not in submitters:
            body += private_note_html(private_note)
        send_email(person['email'], f'Expense report needs your review: {report_title} ({len(items)} items)',
                   email_html('Expense Report — Review Needed', body, 'Review in BloomBooks', app_link('approvals')))

@app.route('/api/statements/<int:sid>/act', methods=['POST'])
def act_on_statement(sid):
    """Approve (or deny) several items of one expense report at once — each
    still at its own stage, with the same checks as approving one by one.
    Items the user can't act on right now are skipped and reported."""
    u = current_user()
    if not u: return jsonify({'error': 'Not authenticated'}), 401
    data = request.json or {}
    action, note = data.get('action', 'approve'), (data.get('note') or '').strip()
    private = (data.get('private_note') or '').strip()
    if action not in ('approve', 'deny'):
        return jsonify({'error': "Action must be 'approve' or 'deny'"}), 400
    want = {int(x) for x in (data.get('request_ids') or []) if str(x).isdigit()}
    conn = get_db()
    st = conn.execute('SELECT * FROM bb_statements WHERE id=%s', (sid,)).fetchone()
    if not st: conn.close(); return jsonify({'error': 'Expense report not found'}), 404
    reqs = [dict(r) for r in conn.execute('''SELECT r.* FROM bb_statement_items si
                                             JOIN bb_purchase_requests r ON r.id=si.request_id
                                             WHERE si.statement_id=%s ORDER BY r.id''', (sid,)).fetchall()]
    if want:
        reqs = [r for r in reqs if r['id'] in want]
    done, skipped = [], []
    for req in reqs:
        chain = json.loads(req.get('approval_chain') or '[]') or build_approval_chain(req.get('production_id'))
        step = req.get('approval_step') or 0
        if step >= len(chain) or chain[step] != req['status'] or not _actor_authorized_for_stage(u, req['status'], req.get('production_id')):
            skipped.append(req['title']); continue
        if can_see_private_notes(u, req):
            add_private_note(conn, u, req, private, req['status'])
        new_status = _apply_request_action(conn, u, req, chain, step, action, note)
        done.append({'id': req['id'], 'title': req['title'], 'new_status': new_status,
                     'submitted_by': req['submitted_by'], 'production_id': req.get('production_id'),
                     'amount': req.get('actual_cost') or req['estimated_cost']})
    if not done:
        conn.close(); return jsonify({'error': 'None of these items are waiting on you right now', 'skipped': skipped}), 400
    conn.commit(); conn.close()
    for d in done:
        log_action(u['id'], f'{action}d_request', 'request', d['id'], f'status→{d["new_status"]} (expense report {sid})')
    notify_bulk_actions(done, u['name'], note, dict(st)['title'], u.get('email', ''), private)
    return jsonify({'ok': True, 'count': len(done), 'skipped': skipped,
                    'total': round(sum(float(d['amount']) for d in done), 2)})

@app.route('/api/debug/test-email', methods=['POST'])
def test_email():
    u = current_user()
    if not u: return jsonify({'error': 'Not authenticated'}), 401
    ok = send_email(u['email'], 'BloomBooks test email',
        email_html('Test Email', f'<p>This is a test from BloomBooks. If you can see this, emails are working!</p><p>Sent to: {u["email"]}</p>'))
    return jsonify({'ok': ok, 'sent_to': u['email'], 'resend_configured': bool(RESEND_API_KEY), 'from': FROM_EMAIL})
def debug_config():
    conn = get_db()
    receipt_count = conn.execute('SELECT COUNT(*) as n FROM bb_receipts').fetchone()['n']
    recent_receipts = conn.execute('SELECT * FROM bb_receipts ORDER BY uploaded_at DESC LIMIT 5').fetchall()
    # Test joining receipts to requests
    joined = conn.execute('''SELECT r.id, r.title, r.status, COUNT(rec.id) as receipt_count
                             FROM bb_purchase_requests r
                             LEFT JOIN bb_receipts rec ON rec.request_id = r.id
                             GROUP BY r.id, r.title, r.status
                             ORDER BY r.id DESC LIMIT 5''').fetchall()
    conn.close()
    return jsonify({
        'cloudinary_configured': bool(cloudinary.config().cloud_name),
        'cloudinary_cloud_name': cloudinary.config().cloud_name or 'NOT SET',
        'resend_configured': bool(RESEND_API_KEY),
        'resend_key_prefix': RESEND_API_KEY[:8] + '...' if RESEND_API_KEY else 'NOT SET',
        'from_email': FROM_EMAIL,
        'app_url': APP_URL,
        'database_connected': bool(DATABASE_URL),
        'receipt_count': receipt_count,
        'recent_receipts': [dict(r) for r in recent_receipts],
        'requests_with_receipt_counts': [dict(r) for r in joined],
    })

# ─── Receipts ─────────────────────────────────────────────────────────────────
def save_uploaded_receipts(conn, req_id):
    """Save every file sent under the 'file' field (one purchase can have
    several receipts/invoices, e.g. an order that shipped in parts).
    Returns the list of saved URLs. Caller commits."""
    files = [f for f in request.files.getlist('file') if f and f.filename]
    if not files or not cloudinary.config().cloud_name:
        return []
    urls = []
    for f in files:
        try:
            result = cloudinary.uploader.upload(f, folder='bloombooks/receipts', resource_type='auto')
            conn.execute('INSERT INTO bb_receipts (request_id,image_url,public_id) VALUES (%s,%s,%s)',
                         (req_id, result['secure_url'], result['public_id']))
            urls.append(result['secure_url'])
        except Exception as e:
            print(f"[RECEIPT ERROR] {f.filename}: {type(e).__name__}: {e}")
    return urls

@app.route('/api/requests/<int:rid>/receipts', methods=['POST'])
def upload_receipt(rid):
    err = require_auth()
    if err: return err
    u = current_user()
    if not [f for f in request.files.getlist('file') if f and f.filename]:
        return jsonify({'error': 'No file provided'}), 400
    if not cloudinary.config().cloud_name:
        return jsonify({'error': 'Cloudinary not configured.'}), 500
    conn = get_db()
    urls = save_uploaded_receipts(conn, rid)
    conn.commit(); conn.close()
    if not urls:
        return jsonify({'error': 'Upload failed — please try again'}), 500
    log_action(u['id'], 'uploaded_receipt', 'request', rid, f'{len(urls)} file(s)')
    return jsonify({'ok': True, 'image_url': urls[0], 'image_urls': urls, 'count': len(urls)})

@app.route('/api/reimbursements', methods=['GET'])
def list_reimbursements():
    err = require_auth()
    if err: return err
    u = current_user()
    conn = get_db()
    if u['role'] in ('admin','treasurer','president'):
        rows = conn.execute('''SELECT rb.*,u.name as user_name,u.email as user_email,
                               pr.title,pr.estimated_cost,pr.actual_cost,pr.is_emergency,
                               pr.type as request_type, pr.vendor, pr.invoice_number, pr.invoice_due_date,
                               COALESCE(NULLIF(pr.reimb_method,''), u.reimb_method) as reimb_method,
                               COALESCE(NULLIF(pr.reimb_handle,''), u.reimb_handle) as reimb_handle,
                               u.reimb_method as profile_reimb_method, u.reimb_handle as profile_reimb_handle
                               FROM bb_reimbursements rb
                               JOIN bb_users u ON rb.user_id=u.id
                               JOIN bb_purchase_requests pr ON rb.request_id=pr.id
                               ORDER BY rb.created_at DESC''').fetchall()
    else:
        rows = conn.execute('''SELECT rb.*,u.name as user_name,u.email as user_email,
                               pr.title,pr.estimated_cost,pr.actual_cost,pr.is_emergency,
                               pr.type as request_type, pr.vendor, pr.invoice_number, pr.invoice_due_date,
                               COALESCE(NULLIF(pr.reimb_method,''), u.reimb_method) as reimb_method,
                               COALESCE(NULLIF(pr.reimb_handle,''), u.reimb_handle) as reimb_handle,
                               u.reimb_method as profile_reimb_method, u.reimb_handle as profile_reimb_handle
                               FROM bb_reimbursements rb
                               JOIN bb_users u ON rb.user_id=u.id
                               JOIN bb_purchase_requests pr ON rb.request_id=pr.id
                               WHERE rb.user_id=%s ORDER BY rb.created_at DESC''',(u['id'],)).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

def _save_reimb_default(user_id, method, handle):
    """Treasurer chose to save the method they just paid with as this person's
    profile default, so it pre-fills next time."""
    if not method:
        return
    conn = get_db()
    conn.execute('UPDATE bb_users SET reimb_method=%s, reimb_handle=%s WHERE id=%s',
                 (method, handle or '', user_id))
    conn.commit(); conn.close()

@app.route('/api/reimbursements/<int:rid>/pay', methods=['POST'])
def mark_paid(rid):
    err = require_auth(['treasurer','admin','president'])
    if err: return err
    u = current_user()
    data = request.json
    now  = datetime.now().isoformat()
    conn = get_db()
    rb = conn.execute('SELECT * FROM bb_reimbursements WHERE id=%s',(rid,)).fetchone()
    if not rb: conn.close(); return jsonify({'error':'Not found'}),404
    rb = dict(rb)
    # Pull the request's reimb preference if not overridden
    req = conn.execute('SELECT title,reimb_method,reimb_handle FROM bb_purchase_requests WHERE id=%s',
                       (rb['request_id'],)).fetchone()
    method = data.get('method') or (req['reimb_method'] if req else '') or ''
    handle = data.get('handle') or (req['reimb_handle'] if req else '') or ''
    notes  = data.get('notes','')
    if handle: notes = f"{method} — {handle}" + (f"\n{notes}" if notes else '')
    conn.execute('UPDATE bb_reimbursements SET status=%s,method=%s,paid_at=%s,notes=%s WHERE id=%s',
                 ('paid',method,now,notes,rid))
    conn.execute("UPDATE bb_purchase_requests SET status='reimbursed',updated_at=%s WHERE id=%s",
                 (now,rb['request_id']))
    conn.commit(); conn.close()
    log_action(u['id'],'marked_paid','reimbursement',rid)
    req_title = req['title'] if req else 'your purchase'
    if rb.get('payee_type') == 'vendor':
        notify_invoice_paid(rb['user_id'], rb['amount'], method, req_title)
        return jsonify({'ok':True})
    if data.get('save_default'):
        _save_reimb_default(rb['user_id'], method, handle)
        log_action(u['id'],'set_reimb_default','user',rb['user_id'],method)
    notify_reimbursement_paid(rb['user_id'], rb['amount'], method, req_title)
    return jsonify({'ok':True})

@app.route('/api/reimbursements/pay-batch', methods=['POST'])
def mark_paid_batch():
    """Record one transfer that covers several pending reimbursements for the
    same person. Each reimbursement is marked paid; they share a batch_id."""
    err = require_auth(['treasurer','admin','president'])
    if err: return err
    u = current_user()
    data = request.json or {}
    ids = [int(i) for i in (data.get('ids') or []) if str(i).isdigit()]
    if not ids: return jsonify({'error':'Nothing selected'}),400
    conn = get_db()
    ph = ','.join(['%s'] * len(ids))
    rows = [dict(r) for r in conn.execute(
        f'''SELECT rb.*, pr.title FROM bb_reimbursements rb
            JOIN bb_purchase_requests pr ON pr.id=rb.request_id
            WHERE rb.id IN ({ph})''', ids).fetchall()]
    if len(rows) != len(ids):
        conn.close(); return jsonify({'error':'Some reimbursements were not found'}),404
    if any(r['status'] != 'pending' for r in rows):
        conn.close(); return jsonify({'error':'Some of these were already paid — refresh and try again'}),400
    if len({r['user_id'] for r in rows}) != 1:
        conn.close(); return jsonify({'error':'A single payment can only cover one person'}),400
    if any(r.get('payee_type') == 'vendor' for r in rows):
        conn.close(); return jsonify({'error':'Vendor invoices are paid one at a time'}),400
    method = data.get('method') or ''
    handle = data.get('handle') or ''
    extra  = data.get('notes','')
    total  = round(sum(float(r['amount']) for r in rows), 2)
    now    = datetime.now().isoformat()
    batch  = f"B{datetime.now():%Y%m%d%H%M%S}-{rows[0]['user_id']}"
    summary = f"Paid together: {len(rows)} items, ${total:.2f} total"
    notes = (f"{method} — {handle}\n" if handle else '') + summary + (f"\n{extra}" if extra else '')
    for r in rows:
        conn.execute('UPDATE bb_reimbursements SET status=%s,method=%s,paid_at=%s,notes=%s,batch_id=%s WHERE id=%s',
                     ('paid', method, now, notes, batch, r['id']))
        conn.execute("UPDATE bb_purchase_requests SET status='reimbursed',updated_at=%s WHERE id=%s",
                     (now, r['request_id']))
    conn.commit(); conn.close()
    log_action(u['id'],'marked_paid_batch','reimbursement',None,
               f"{batch}: ids {','.join(map(str,ids))}, ${total:.2f}")
    if data.get('save_default'):
        _save_reimb_default(rows[0]['user_id'], method, handle)
        log_action(u['id'],'set_reimb_default','user',rows[0]['user_id'],method)
    notify_reimbursement_batch_paid(rows[0]['user_id'], rows, total, method)
    return jsonify({'ok':True,'count':len(rows),'total':total,'batch_id':batch})

# ─── Training ─────────────────────────────────────────────────────────────────
@app.route('/api/training', methods=['GET'])
def get_training():
    err = require_auth()
    if err: return err
    conn = get_db()
    module = conn.execute('SELECT * FROM bb_training_modules WHERE is_active=1 ORDER BY id LIMIT 1').fetchone()
    conn.close()
    if not module:
        return jsonify({'module': None})
    m = dict(module)
    m['questions'] = json.loads(m['questions'])
    m['slides'] = json.loads(m['slides'])
    return jsonify({'module': m})

@app.route('/api/training', methods=['PUT'])
def update_training():
    err = require_auth(['admin'])
    if err: return err
    data = request.json
    conn = get_db()
    conn.execute('''UPDATE bb_training_modules SET title=%s,description=%s,questions=%s,pass_mark=%s
                    WHERE is_active=1''',
                 (data.get('title'), data.get('description'),
                  json.dumps(data.get('questions', [])),
                  int(data.get('pass_mark', 80))))
    conn.commit()
    conn.close()
    return jsonify({'ok': True})

@app.route('/api/training/slides', methods=['POST'])
def upload_slide():
    err = require_auth(['admin'])
    if err: return err

    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    if not cloudinary.config().cloud_name:
        return jsonify({'error': 'Cloudinary not configured'}), 500

    file = request.files['file']
    try:
        result = cloudinary.uploader.upload(file, folder='bloombooks/slides')
        return jsonify({'ok': True, 'url': result['secure_url'], 'public_id': result['public_id']})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ─── Upload a whole training deck (.pptx or .pdf) ──────────────────────────────
# PowerPoint → PDF with LibreOffice (installed via nixpacks.toml), PDF → one PNG
# per page with PyMuPDF, each PNG to Cloudinary, then the module's slide list is
# replaced in one go. A PDF skips the LibreOffice step and matches PowerPoint
# exactly, so it's the fallback if LibreOffice isn't on the server.
DECK_MAX_PAGES = 60

def _soffice_path():
    for name in ('soffice', 'libreoffice'):
        p = shutil.which(name)
        if p:
            return p
    return None

def _pptx_to_pdf(src_path, workdir):
    exe = _soffice_path()
    if not exe:
        raise RuntimeError("PowerPoint conversion isn't installed on the server. Upload the deck as a PDF instead "
                           "(PowerPoint: File → Save As → PDF), or redeploy with nixpacks.toml so LibreOffice is included.")
    env = dict(os.environ, HOME=workdir)   # LibreOffice needs a writable profile directory
    r = subprocess.run([exe, '--headless', '--norestore', '--convert-to', 'pdf', '--outdir', workdir, src_path],
                       capture_output=True, text=True, timeout=100, env=env)
    pdf = os.path.splitext(src_path)[0] + '.pdf'
    if r.returncode != 0 or not os.path.exists(pdf):
        raise RuntimeError(f'Could not convert the PowerPoint ({(r.stderr or r.stdout or "no output").strip()[:200]})')
    return pdf

def _pdf_to_pngs(pdf_path, workdir, width=1600):
    import pymupdf
    doc = pymupdf.open(pdf_path)
    if doc.page_count == 0:
        raise RuntimeError('That file has no pages')
    if doc.page_count > DECK_MAX_PAGES:
        raise RuntimeError(f'That deck has {doc.page_count} slides — the limit is {DECK_MAX_PAGES}')
    out = []
    for i, page in enumerate(doc):
        zoom = width / page.rect.width
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
        path = os.path.join(workdir, f'slide-{i + 1:02d}.png')
        pix.save(path)
        out.append(path)
    doc.close()
    return out

@app.route('/api/training/deck', methods=['POST'])
def upload_training_deck():
    err = require_auth(['admin'])
    if err: return err
    u = current_user()
    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify({'error': 'No file provided'}), 400
    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in ('.pptx', '.ppt', '.pdf'):
        return jsonify({'error': 'Upload a PowerPoint (.pptx) or PDF'}), 400
    if not cloudinary.config().cloud_name:
        return jsonify({'error': 'Cloudinary not configured'}), 500
    workdir = tempfile.mkdtemp(prefix='deck-')
    try:
        src = os.path.join(workdir, 'deck' + ext)
        f.save(src)
        pdf = src if ext == '.pdf' else _pptx_to_pdf(src, workdir)
        pngs = _pdf_to_pngs(pdf, workdir)
        stamp = datetime.now().strftime('%Y%m%d%H%M%S')
        urls = []
        for i, path in enumerate(pngs):
            res = cloudinary.uploader.upload(path, folder='bloombooks/slides', public_id=f'deck-{stamp}-{i + 1:02d}')
            urls.append(res['secure_url'])
    except subprocess.TimeoutExpired:
        return jsonify({'error': 'Converting the PowerPoint took too long. Try uploading it as a PDF.'}), 500
    except RuntimeError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        app.logger.error(f'Training deck upload failed: {e}')
        return jsonify({'error': f'Upload failed: {str(e)[:200]}'}), 500
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    conn = get_db()
    conn.execute('UPDATE bb_training_modules SET slides=%s WHERE is_active=1', (json.dumps(urls),))
    conn.commit(); conn.close()
    log_action(u['id'], 'uploaded_training_deck', 'training', None, f'{f.filename}: {len(urls)} slides')
    return jsonify({'ok': True, 'slides': urls, 'count': len(urls)})


@app.route('/api/training/slides/update', methods=['POST'])
def update_slides():
    err = require_auth(['admin'])
    if err: return err
    data = request.json
    conn = get_db()
    conn.execute('UPDATE bb_training_modules SET slides=%s WHERE is_active=1',
                 (json.dumps(data.get('slides', [])),))
    conn.commit()
    conn.close()
    return jsonify({'ok': True})

@app.route('/api/training/complete', methods=['POST'])
def complete_training():
    err = require_auth()
    if err: return err
    u = current_user()
    data = request.json or {}
    answers = data.get('answers', {})  # {question_index (str): selected_option_index}

    conn = get_db()
    module = conn.execute('SELECT * FROM bb_training_modules WHERE is_active=1 LIMIT 1').fetchone()
    if not module:
        conn.close()
        return jsonify({'error': 'No active training module'}), 404
    module = dict(module)
    questions = json.loads(module['questions'] or '[]')

    # Grade server-side so the score can't be spoofed and we can tell the
    # user exactly which questions they got right/wrong.
    results = []
    correct_count = 0
    for i, q in enumerate(questions):
        selected = answers.get(str(i))
        selected = int(selected) if selected is not None else None
        is_correct = selected == q.get('correct')
        if is_correct:
            correct_count += 1
        results.append({
            'question': q.get('question'),
            'selected': selected,
            'correct': q.get('correct'),
            'is_correct': is_correct,
            'explanation': q.get('explanation', ''),
        })
    score = round((correct_count / len(questions)) * 100) if questions else 0
    pass_mark = module['pass_mark']
    passed = 1 if score >= pass_mark else 0

    conn.execute('''INSERT INTO bb_training_completions (user_id,module_id,score,passed)
                    VALUES (%s,%s,%s,%s)
                    ON CONFLICT(user_id,module_id) DO UPDATE SET score=EXCLUDED.score,passed=EXCLUDED.passed,completed_at=to_char(now(),'YYYY-MM-DD HH24:MI:SS')''',
                 (u['id'], module['id'], score, passed))

    if passed:
        conn.execute('UPDATE bb_users SET training_complete=1 WHERE id=%s', (u['id'],))

    conn.commit()
    conn.close()

    log_action(u['id'], 'completed_training', 'training', module['id'], f'score={score} passed={passed}')
    return jsonify({'ok': True, 'passed': bool(passed), 'score': score, 'pass_mark': pass_mark, 'results': results})

@app.route('/api/training/status', methods=['GET'])
def training_status():
    err = require_auth()
    if err: return err
    u = current_user()
    conn = get_db()
    module = conn.execute('SELECT * FROM bb_training_modules WHERE is_active=1 LIMIT 1').fetchone()
    if not module:
        conn.close()
        return jsonify({'required': False})
    completion = conn.execute('SELECT * FROM bb_training_completions WHERE user_id=%s AND module_id=?',
                               (u['id'], module['id'])).fetchone()
    conn.close()
    return jsonify({
        'required': True,
        'completed': bool(completion and completion['passed']),
        'score': completion['score'] if completion else None
    })

@app.route('/api/training/certificate', methods=['GET'])
def training_certificate():
    err = require_auth()
    if err: return err
    u = current_user()
    conn = get_db()
    module = conn.execute('SELECT * FROM bb_training_modules WHERE is_active=1 LIMIT 1').fetchone()
    if not module:
        conn.close()
        return jsonify({'error': 'No active training module'}), 404
    module = dict(module)
    completion = conn.execute('SELECT * FROM bb_training_completions WHERE user_id=%s AND module_id=%s',
                               (u['id'], module['id'])).fetchone()
    conn.close()
    if not completion or not completion['passed']:
        return jsonify({'error': 'Complete and pass training before downloading a certificate.'}), 403
    completion = dict(completion)

    raw_date = completion.get('completed_at') or ''
    try:
        completed_date = datetime.strptime(raw_date[:19], '%Y-%m-%d %H:%M:%S').strftime('%B %d, %Y')
    except ValueError:
        completed_date = raw_date[:10] or datetime.now().strftime('%B %d, %Y')

    pdf_bytes = build_training_certificate_pdf(
        name=u['name'], score=completion['score'],
        completed_date=completed_date, module_title=module.get('title') or 'HWTC Purchasing Policy Training'
    )
    safe_name = re.sub(r'[^A-Za-z0-9]+', '_', u['name']).strip('_') or 'certificate'
    return send_file(io.BytesIO(pdf_bytes), mimetype='application/pdf', as_attachment=True,
                      download_name=f'HWTC_Training_Certificate_{safe_name}.pdf')

# ─── Dashboard stats ─────────────────────────────────────────────────────────
@app.route('/api/stats', methods=['GET'])
def stats():
    err = require_auth()
    if err: return err
    u = current_user()
    conn = get_db()

    if u['role'] in ('admin', 'treasurer', 'president', 'resident_producer'):
        pending_producer          = conn.execute("SELECT COUNT(*) as count FROM bb_purchase_requests WHERE status='pending_producer'").fetchone()['count']
        pending_resident_producer = conn.execute("SELECT COUNT(*) as count FROM bb_purchase_requests WHERE status='pending_resident_producer'").fetchone()['count']
        pending_treasurer = conn.execute("SELECT COUNT(*) as count FROM bb_purchase_requests WHERE status='pending_treasurer'").fetchone()['count']
        pending_president = conn.execute("SELECT COUNT(*) as count FROM bb_purchase_requests WHERE status='pending_president'").fetchone()['count']
        pending_reimburse  = conn.execute("SELECT COUNT(*) as count FROM bb_reimbursements WHERE status='pending'").fetchone()['count']
        total_requests     = conn.execute("SELECT COUNT(*) as count FROM bb_purchase_requests").fetchone()['count']
        total_spent        = conn.execute("SELECT COALESCE(SUM(actual_cost),0) as count FROM bb_purchase_requests WHERE status IN ('approved','reimbursed')").fetchone()['count']
        emergency_count    = conn.execute("SELECT COUNT(*) as count FROM bb_purchase_requests WHERE is_emergency=1").fetchone()['count']
        result = {
            'pending_producer': pending_producer,
            'pending_resident_producer': pending_resident_producer,
            'pending_treasurer': pending_treasurer,
            'pending_president': pending_president,
            'pending_reimburse': pending_reimburse,
            'total_requests': total_requests,
            'total_spent': round(total_spent, 2),
            'emergency_count': emergency_count,
        }
    else:
        my_requests  = conn.execute("SELECT COUNT(*) as count FROM bb_purchase_requests WHERE submitted_by=%s", (u['id'],)).fetchone()['count']
        my_approved  = conn.execute("SELECT COUNT(*) as count FROM bb_purchase_requests WHERE submitted_by=%s AND status IN ('approved','reimbursed')", (u['id'],)).fetchone()['count']
        my_pending   = conn.execute("SELECT COUNT(*) as count FROM bb_purchase_requests WHERE submitted_by=%s AND status LIKE %s", (u['id'], 'pending%')).fetchone()['count']
        my_owed      = conn.execute("SELECT COALESCE(SUM(amount),0) as count FROM bb_reimbursements WHERE user_id=%s AND status='pending'", (u['id'],)).fetchone()['count']
        result = {
            'my_requests': my_requests,
            'my_approved': my_approved,
            'my_pending': my_pending,
            'my_owed': round(my_owed, 2),
        }

    # What's waiting on THIS user — same rules as can_act / the approve
    # endpoint, so the badge matches what they can actually act on.
    if u['role'] == 'admin':
        waiting = conn.execute("SELECT COUNT(*) AS c FROM bb_purchase_requests WHERE status LIKE 'pending%%'").fetchone()['c']
    else:
        clauses, params = [], []
        prod_ids = [r['production_id'] for r in conn.execute(
            "SELECT production_id FROM bb_production_members WHERE user_id=%s AND member_role='producer'",
            (u['id'],)).fetchall()]
        if prod_ids:
            ph = ','.join(['%s'] * len(prod_ids))
            clauses.append(f"(status='pending_producer' AND production_id IN ({ph}))"); params += prod_ids
        stage_for_role = {'resident_producer': 'pending_resident_producer',
                          'treasurer': 'pending_treasurer', 'president': 'pending_president'}
        if u['role'] in stage_for_role:
            clauses.append('status=%s'); params.append(stage_for_role[u['role']])
        waiting = conn.execute(f"SELECT COUNT(*) AS c FROM bb_purchase_requests WHERE {' OR '.join(clauses)}",
                               params).fetchone()['c'] if clauses else 0
    result['waiting_on_me'] = waiting
    result['needs_revision_mine'] = conn.execute(
        "SELECT COUNT(*) AS c FROM bb_purchase_requests WHERE submitted_by=%s AND status='needs_revision'",
        (u['id'],)).fetchone()['c']

    conn.close()
    return jsonify(result)

@app.route('/api/audit', methods=['GET'])
def audit_log():
    err = require_auth(['admin', 'treasurer', 'president'])
    if err: return err
    conn = get_db()
    rows = conn.execute('''
        SELECT a.*, u.name as user_name FROM bb_audit_log a
        LEFT JOIN bb_users u ON a.user_id = u.id
        ORDER BY a.created_at DESC LIMIT 100
    ''').fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

@app.route('/api/users/<int:uid>', methods=['PATCH'])
def update_user(uid):
    err = require_auth(['admin','treasurer','president'])
    if err: return err
    data = request.json
    conn = get_db()
    if 'name'              in data: conn.execute('UPDATE bb_users SET name=%s WHERE id=%s',(data['name'],uid))
    if 'email'             in data: conn.execute('UPDATE bb_users SET email=%s WHERE id=%s',(data['email'].strip().lower(),uid))
    if 'role'              in data: conn.execute('UPDATE bb_users SET role=%s WHERE id=%s',(data['role'],uid))
    if 'training_complete' in data: conn.execute('UPDATE bb_users SET training_complete=%s WHERE id=%s',(data['training_complete'],uid))
    if 'is_active'         in data: conn.execute('UPDATE bb_users SET is_active=%s WHERE id=%s',(data['is_active'],uid))
    if 'can_submit_org_level' in data: conn.execute('UPDATE bb_users SET can_submit_org_level=%s WHERE id=%s',(int(bool(data['can_submit_org_level'])),uid))
    if 'password' in data and data['password']:
        conn.execute('UPDATE bb_users SET password=%s WHERE id=%s',(hash_pw(data['password']),uid))
    conn.commit(); conn.close()
    return jsonify({'ok':True})

@app.route('/api/users/<int:uid>/budget-access', methods=['GET'])
def get_user_budget_access(uid):
    err = require_auth(['admin','treasurer','president'])
    if err: return err
    conn = get_db()
    target = conn.execute('SELECT id, can_submit_org_level FROM bb_users WHERE id=%s', (uid,)).fetchone()
    if not target:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    owned = conn.execute('''SELECT b.id, b.name, b.production_id, p.name AS production_name
                            FROM bb_budget_members bm
                            JOIN bb_budgets b ON b.id = bm.budget_id
                            LEFT JOIN bb_productions p ON b.production_id = p.id
                            WHERE bm.user_id=%s ORDER BY p.name, b.name''', (uid,)).fetchall()
    conn.close()
    return jsonify({
        'can_submit_org_level': bool(target['can_submit_org_level']),
        'budgets': [dict(b) for b in owned]
    })

# ─── Productions ──────────────────────────────────────────────────────────────
@app.route('/api/productions', methods=['GET'])
def list_productions():
    err = require_auth()
    if err: return err
    u = current_user()
    conn = get_db()
    pending = pending_by_budget(conn)
    is_admin = u['role'] in ('admin','treasurer','president','resident_producer')
    if is_admin:
        prods = conn.execute('SELECT * FROM bb_productions ORDER BY status,name').fetchall()
    else:
        my_ids = [r['production_id'] for r in
                  conn.execute('SELECT production_id FROM bb_production_members WHERE user_id=%s',(u['id'],)).fetchall()]
        if not my_ids:
            conn.close(); return jsonify([])
        ph = ','.join(['%s']*len(my_ids))
        prods = conn.execute(f'SELECT * FROM bb_productions WHERE id IN ({ph}) ORDER BY status,name', my_ids).fetchall()
    result = []
    for p in prods:
        prod = dict(p)
        members = conn.execute('''SELECT u.id AS user_id,u.name,u.email,u.phone,u.role,m.member_role,m.display_title
                                  FROM bb_production_members m JOIN bb_users u ON m.user_id=u.id
                                  WHERE m.production_id=%s ORDER BY m.member_role,u.name''',(prod['id'],)).fetchall()
        prod['members'] = [dict(m) for m in members]
        budgets = conn.execute('SELECT * FROM bb_budgets WHERE production_id=%s AND is_active=1',(prod['id'],)).fetchall()
        prod['budgets'] = []
        for b in budgets:
            bd = dict(b)
            bd['pending'] = pending.get(bd['id'], 0)
            owners = conn.execute('''SELECT bm.user_id,u.name,u.email FROM bb_budget_members bm
                                     JOIN bb_users u ON bm.user_id=u.id WHERE bm.budget_id=%s''',(bd['id'],)).fetchall()
            bd['owners'] = [dict(o) for o in owners]
            prod['budgets'].append(bd)
        prod['total_spent'] = sum(b['spent'] for b in prod['budgets'])
        prod['archived_budgets'] = [dict(b) for b in conn.execute(
            'SELECT id,name,area,total_amount,spent FROM bb_budgets WHERE production_id=%s AND is_active=0 ORDER BY name',
            (prod['id'],)).fetchall()]
        rev = conn.execute('SELECT expected,actual FROM bb_production_revenue WHERE production_id=%s',(prod['id'],)).fetchall()
        exp = sum(r['expected'] for r in rev)
        act = sum(r['actual']   for r in rev)
        # Fold in the live RoleCall Rising Stars enrollment revenue, if linked.
        rc_line = rolecall_revenue_line(conn, prod['id'])
        if rc_line:
            exp += rc_line['expected']
            act += rc_line['actual']
            prod['rolecall_linked'] = True
            prod['rolecall_revenue_actual'] = rc_line['actual']
            prod['rolecall_revenue_expected'] = rc_line['expected']
        # ...and its live ticket sales from RoleCall
        t_exp, t_act, t_any = rolecall_ticket_totals(conn, prod['id'])
        if t_any:
            exp += t_exp
            act += t_act
            prod['rolecall_ticket_actual'] = t_act
        prod['total_revenue_expected'] = exp
        prod['total_revenue_actual']   = act
        prod['net_cost'] = prod['total_spent'] - act
        prod['bottom_line'] = show_cost_breakdown(prod, prod['budgets'], act)
        # Which RoleCall production this show is tied to (schedule, tickets,
        # concessions, enrollment all come from it), and whether it still exists.
        rc_id = prod.get('source_rc_production_id')
        if not rc_id:
            try:
                lk = conn.execute('SELECT rc_production_id FROM bb_rolecall_links WHERE bb_production_id=%s', (prod['id'],)).fetchone()
                rc_id = lk['rc_production_id'] if lk else None
            except Exception:
                conn.rollback(); rc_id = None
        prod['rc_link'] = None
        if rc_id:
            try:
                r = conn.execute('SELECT name FROM productions WHERE id=%s', (rc_id,)).fetchone()
            except Exception:
                conn.rollback(); r = None
            prod['rc_link'] = {'id': rc_id, 'name': r['name'] if r else None, 'found': bool(r),
                               'full': bool(prod.get('source_rc_production_id'))}
        prod['i_am_producer'] = any(m['user_id']==u['id'] and m['member_role']=='producer' for m in prod['members'])
        prod['i_am_resident_producer'] = u['role'] == 'resident_producer' or \
            any(m['user_id']==u['id'] and m['member_role']=='resident_producer' for m in prod['members'])
        prod['remaining_balance'] = round((prod.get('total_budget') or 0) - (prod.get('hard_costs_total') or 0), 2)
        if prod.get('budget_requested_by'):
            requester = conn.execute('SELECT name FROM bb_users WHERE id=%s', (prod['budget_requested_by'],)).fetchone()
            prod['budget_requested_by_name'] = requester['name'] if requester else None
        result.append(prod)
    conn.close()
    return jsonify(result)

@app.route('/api/productions', methods=['POST'])
def create_production():
    err = require_auth(['admin','treasurer','president','resident_producer'])
    if err: return err
    data = request.json
    name,season = data.get('name','').strip(), data.get('season','').strip()
    if not name or not season: return jsonify({'error':'Name and season required'}),400
    conn = get_db()
    conn.execute('INSERT INTO bb_productions (name,season,description,total_budget,status,category) VALUES (%s,%s,%s,%s,%s,%s)',
                 (name,season,data.get('description',''),float(data.get('total_budget',0)),'active',(data.get('category') or '').strip() or None))
    row = conn.execute('SELECT id FROM bb_productions WHERE name=%s AND season=%s ORDER BY id DESC LIMIT 1',(name,season)).fetchone()
    prod_id = row['id']
    if data.get('producer_id'):
        conn.execute('INSERT INTO bb_production_members (production_id,user_id,member_role) VALUES (%s,%s,%s)',
                     (prod_id,data['producer_id'],'producer'))
    conn.commit(); conn.close()
    log_action(current_user()['id'],'created_production','production',prod_id,name)
    return jsonify({'ok':True,'id':prod_id})

@app.route('/api/productions/<int:pid>', methods=['DELETE'])
def delete_production(pid):
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    if u['role'] not in ('admin','treasurer','president','resident_producer'):
        return jsonify({'error':'Insufficient permissions'}),403
    conn = get_db()
    # Nullify production_id on requests and budgets rather than cascade-failing
    conn.execute('UPDATE bb_purchase_requests SET production_id=NULL WHERE production_id=%s',(pid,))
    conn.execute('UPDATE bb_budgets SET production_id=NULL WHERE production_id=%s',(pid,))
    conn.execute('DELETE FROM bb_production_members WHERE production_id=%s',(pid,))
    conn.execute('DELETE FROM bb_production_revenue WHERE production_id=%s',(pid,))
    conn.execute('DELETE FROM bb_productions WHERE id=%s',(pid,))
    conn.commit(); conn.close()
    log_action(u['id'],'deleted_production','production',pid)
    return jsonify({'ok':True})

@app.route('/api/productions/<int:pid>', methods=['PATCH'])
def update_production(pid):
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    if u['role'] not in ('admin','treasurer','president','resident_producer') and not is_producer_of(u['id'],pid):
        return jsonify({'error':'Insufficient permissions'}),403
    data = request.json
    conn = get_db()
    for f in ['name','season','description','status','category']:
        if f in data:
            conn.execute(f'UPDATE bb_productions SET {f}=%s WHERE id=%s',(data[f],pid))
    conn.commit(); conn.close()
    return jsonify({'ok':True})

@app.route('/api/productions/<int:pid>/members', methods=['POST'])
def add_production_member(pid):
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    if u['role'] not in ('admin','treasurer','president','resident_producer') and not is_producer_of(u['id'],pid):
        return jsonify({'error':'Insufficient permissions'}),403
    data = request.json
    conn = get_db()
    try:
        conn.execute('INSERT INTO bb_production_members (production_id,user_id,member_role,display_title) VALUES (%s,%s,%s,%s)',
                     (pid,data['user_id'],data.get('member_role','member'),data.get('display_title','').strip()))
        conn.commit(); conn.close(); return jsonify({'ok':True})
    except psycopg2.IntegrityError:
        conn.close(); return jsonify({'error':'Person already a member'}),409

@app.route('/api/productions/<int:pid>/members/invite-new', methods=['POST'])
def invite_new_production_member(pid):
    """Creates a brand-new BloomBooks account and adds them to this
    production in one step — so a Resident Producer (or a show's own
    Producer) can onboard someone who doesn't have a login yet, without
    needing an org officer to create the account first. The new account
    always gets the base 'volunteer' system role no matter who creates it or
    what production-level role they're given here — this never grants
    treasurer/president/admin/resident_producer/producer-level access,
    closing off any path to escalating org-wide permissions through this
    shortcut. Actual purchasing access comes from the production membership
    itself, plus optionally being made an owner of one of this production's
    department budgets right here, so they can submit requests against it
    immediately instead of needing a second follow-up step."""
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    if u['role'] not in PRODUCTION_ADMIN_ROLES and not is_producer_of(u['id'],pid):
        return jsonify({'error':'Insufficient permissions'}),403
    data = request.json or {}
    name  = (data.get('name') or '').strip()
    email = (data.get('email') or '').strip().lower()
    member_role = data.get('member_role','producer')
    if member_role not in ('producer','member'):
        member_role = 'producer'
    display_title = (data.get('display_title') or '').strip()
    budget_id = data.get('budget_id') or None
    if not name or not email:
        return jsonify({'error':'Name and email are required'}),400
    conn = get_db()
    if budget_id:
        b = conn.execute('SELECT id FROM bb_budgets WHERE id=%s AND production_id=%s', (budget_id, pid)).fetchone()
        if not b:
            conn.close()
            return jsonify({'error':'That budget was not found on this production'}),400
    temp_password = secrets.token_urlsafe(9)
    try:
        row = conn.execute('''INSERT INTO bb_users (name,email,password,role,training_complete,is_active)
            VALUES (%s,%s,%s,'volunteer',0,1) RETURNING id''',
            (name, email, hash_pw(temp_password))).fetchone()
        new_uid = row['id']
        conn.commit()
    except psycopg2.IntegrityError:
        conn.close()
        return jsonify({'error':'An account with that email already exists — add them as an existing person instead'}),409
    try:
        conn.execute('INSERT INTO bb_production_members (production_id,user_id,member_role,display_title) VALUES (%s,%s,%s,%s)',
                     (pid,new_uid,member_role,display_title))
        if budget_id:
            conn.execute('INSERT INTO bb_budget_members (budget_id,user_id,is_owner) VALUES (%s,%s,1)', (budget_id, new_uid))
        conn.commit()
    except Exception:
        conn.rollback(); conn.close()
        return jsonify({'error':'Account created, but adding them to this production failed — add them manually as an existing person.'}),500
    conn.close()
    notify_welcome(name, email, temp_password, 'volunteer')
    log_action(u['id'], 'invited_new_production_member', 'production', pid, f'{name} ({email})')
    return jsonify({'ok': True, 'user_id': new_uid})

@app.route('/api/productions/<int:pid>/members/<int:uid>', methods=['PATCH'])
def update_production_member(pid, uid):
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    if u['role'] not in ('admin','treasurer','president','resident_producer') and not is_producer_of(u['id'],pid):
        return jsonify({'error':'Insufficient permissions'}),403
    data = request.json or {}
    conn = get_db()
    conn.execute('UPDATE bb_production_members SET display_title=%s WHERE production_id=%s AND user_id=%s',
                 (data.get('display_title','').strip(), pid, uid))
    conn.commit(); conn.close()
    return jsonify({'ok':True})

@app.route('/api/productions/<int:pid>/members/<int:uid>', methods=['DELETE'])
def remove_production_member(pid, uid):
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    if u['role'] not in ('admin','treasurer','president','resident_producer') and not is_producer_of(u['id'],pid):
        return jsonify({'error':'Insufficient permissions'}),403
    conn = get_db()
    conn.execute('DELETE FROM bb_production_members WHERE production_id=%s AND user_id=%s',(pid,uid))
    conn.commit(); conn.close()
    return jsonify({'ok':True})

# ─── Budget members ───────────────────────────────────────────────────────────
@app.route('/api/budgets/<int:bid>/members', methods=['POST'])
def add_budget_member(bid):
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    conn = get_db()
    b = conn.execute('SELECT * FROM bb_budgets WHERE id=%s',(bid,)).fetchone()
    if not b: conn.close(); return jsonify({'error':'Not found'}),404
    b = dict(b)
    if u['role'] not in ('admin','treasurer','president','resident_producer'):
        if not b.get('production_id') or not is_producer_of(u['id'],b['production_id']):
            conn.close(); return jsonify({'error':'Insufficient permissions'}),403
    data = request.json
    try:
        conn.execute('INSERT INTO bb_budget_members (budget_id,user_id,is_owner) VALUES (%s,%s,%s)',
                     (bid,data['user_id'],int(data.get('is_owner',1))))
        conn.commit(); conn.close(); return jsonify({'ok':True})
    except psycopg2.IntegrityError:
        conn.close(); return jsonify({'error':'Already assigned'}),409

@app.route('/api/budgets/<int:bid>/members/<int:uid>', methods=['DELETE'])
def remove_budget_member(bid, uid):
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    conn = get_db()
    b = conn.execute('SELECT * FROM bb_budgets WHERE id=%s',(bid,)).fetchone()
    if not b: conn.close(); return jsonify({'error':'Not found'}),404
    b = dict(b)
    if u['role'] not in ('admin','treasurer','president','resident_producer'):
        if not b.get('production_id') or not is_producer_of(u['id'],b['production_id']):
            conn.close(); return jsonify({'error':'Insufficient permissions'}),403
    conn.execute('DELETE FROM bb_budget_members WHERE budget_id=%s AND user_id=%s',(bid,uid))
    conn.commit(); conn.close()
    return jsonify({'ok':True})

# ─── Receipt token ────────────────────────────────────────────────────────────
@app.route('/api/users/<int:uid>/receipt-token', methods=['GET'])
def get_receipt_token(uid):
    err = require_auth(['admin','treasurer','president','resident_producer'])
    if err: return err
    conn = get_db()
    u = conn.execute('SELECT receipt_token FROM bb_users WHERE id=%s',(uid,)).fetchone()
    if not u or not u['receipt_token']:
        token = secrets.token_urlsafe(24)
        conn.execute('UPDATE bb_users SET receipt_token=%s WHERE id=%s',(token,uid))
        conn.commit()
    else:
        token = u['receipt_token']
    conn.close()
    return jsonify({'token':token,'link':f"{APP_URL}/receipt/{token}"})

# ─── Statements ───────────────────────────────────────────────────────────────
@app.route('/api/statements', methods=['GET'])
def list_statements():
    err = require_auth()
    if err: return err
    u = current_user()
    conn = get_db()
    is_admin = u['role'] in ('admin','treasurer','president')
    if is_admin:
        rows = conn.execute('''SELECT s.*,u.name as creator_name,p.name as production_name,b.name as budget_name
                               FROM bb_statements s LEFT JOIN bb_users u ON s.created_by=u.id
                               LEFT JOIN bb_productions p ON s.production_id=p.id
                               LEFT JOIN bb_budgets b ON s.budget_id=b.id
                               ORDER BY s.updated_at DESC''').fetchall()
    else:
        rows = conn.execute('''SELECT s.*,u.name as creator_name,p.name as production_name,b.name as budget_name
                               FROM bb_statements s LEFT JOIN bb_users u ON s.created_by=u.id
                               LEFT JOIN bb_productions p ON s.production_id=p.id
                               LEFT JOIN bb_budgets b ON s.budget_id=b.id
                               WHERE s.created_by=%s ORDER BY s.updated_at DESC''',(u['id'],)).fetchall()
    result = []
    for row in rows:
        s = dict(row)
        items = conn.execute('''SELECT r.*,sub.name as submitter_name,b.name as budget_name,b.area as budget_area
                                FROM bb_statement_items si
                                JOIN bb_purchase_requests r ON si.request_id=r.id
                                LEFT JOIN bb_users sub ON r.submitted_by=sub.id
                                LEFT JOIN bb_budgets b ON r.budget_id=b.id
                                WHERE si.statement_id=%s''',(s['id'],)).fetchall()
        s['items'] = []
        for item in items:
            it = dict(item)
            conn2 = get_db()
            receipts = conn2.execute('SELECT * FROM bb_receipts WHERE request_id=%s',(it['id'],)).fetchall()
            it['receipts'] = [dict(r) for r in receipts]
            conn2.close()
            s['items'].append(it)
        s['total'] = sum(i.get('actual_cost') or i.get('estimated_cost',0) for i in s['items'])
        result.append(s)
    conn.close()
    return jsonify(result)

@app.route('/api/statements', methods=['POST'])
def create_statement():
    err = require_auth()
    if err: return err
    u = current_user()
    data = request.json
    if not data.get('title'): return jsonify({'error':'Title is required'}),400
    now = datetime.now().isoformat()
    conn = get_db()
    conn.execute('''INSERT INTO bb_statements (title,description,production_id,budget_id,created_by,updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s)''',
                 (data['title'], data.get('description',''),
                  data.get('production_id') or None, data.get('budget_id') or None,
                  u['id'], now))
    row = conn.execute('SELECT lastval() AS id').fetchone()
    sid = row['id']
    conn.commit(); conn.close()
    log_action(u['id'],'created_statement','statement',sid,data['title'])
    return jsonify({'ok':True,'id':sid})

@app.route('/api/statements/<int:sid>', methods=['PATCH'])
def update_statement(sid):
    err = require_auth()
    if err: return err
    u = current_user()
    conn = get_db()
    s = conn.execute('SELECT * FROM bb_statements WHERE id=%s',(sid,)).fetchone()
    if not s: conn.close(); return jsonify({'error':'Not found'}),404
    if dict(s)['created_by'] != u['id'] and u['role'] not in ('admin','treasurer','president'):
        conn.close(); return jsonify({'error':'Insufficient permissions'}),403
    data = request.json
    now = datetime.now().isoformat()
    fields,vals = ['updated_at=%s'],[now]
    for f in ['title','description','production_id','budget_id']:
        if f in data: fields.append(f'{f}=%s'); vals.append(data[f] or None)
    vals.append(sid)
    conn.execute(f'UPDATE bb_statements SET {",".join(fields)} WHERE id=%s',vals)
    conn.commit(); conn.close()
    return jsonify({'ok':True})

@app.route('/api/statements/<int:sid>', methods=['DELETE'])
def delete_statement(sid):
    err = require_auth()
    if err: return err
    u = current_user()
    conn = get_db()
    s = conn.execute('SELECT * FROM bb_statements WHERE id=%s',(sid,)).fetchone()
    if not s: conn.close(); return jsonify({'error':'Not found'}),404
    s = dict(s)
    if s['created_by'] != u['id'] and u['role'] not in ('admin','treasurer','president'):
        conn.close(); return jsonify({'error':'Insufficient permissions'}),403
    if s['status'] not in ('draft',):
        conn.close(); return jsonify({'error':'Only draft expense reports can be deleted'}),400
    # Delete linked requests too
    items = conn.execute('SELECT request_id FROM bb_statement_items WHERE statement_id=%s',(sid,)).fetchall()
    for item in items:
        conn.execute('DELETE FROM bb_receipts WHERE request_id=%s',(item['request_id'],))
        conn.execute('DELETE FROM bb_purchase_requests WHERE id=%s',(item['request_id'],))
    conn.execute('DELETE FROM bb_statement_items WHERE statement_id=%s',(sid,))
    conn.execute('DELETE FROM bb_statements WHERE id=%s',(sid,))
    conn.commit(); conn.close()
    return jsonify({'ok':True})

@app.route('/api/statements/<int:sid>/items', methods=['POST'])
def add_statement_item(sid):
    err = require_auth()
    if err: return err
    u = current_user()
    conn = get_db()
    s = conn.execute('SELECT * FROM bb_statements WHERE id=%s',(sid,)).fetchone()
    if not s: conn.close(); return jsonify({'error':'Not found'}),404
    s = dict(s)
    if s['created_by'] != u['id']:
        conn.close(); return jsonify({'error':'Insufficient permissions'}),403
    if s['status'] != 'draft':
        conn.close(); return jsonify({'error':'Expense report already submitted'}),400
    data = request.json
    if not data.get('title') or not data.get('estimated_cost'):
        conn.close(); return jsonify({'error':'Title and estimated cost are required'}),400
    item_budget = s.get('budget_id') or data.get('budget_id')
    if not item_budget:
        conn.close(); return jsonify({'error':'Pick the budget this purchase comes out of'}),400
    if not user_can_use_budget(u, int(item_budget)):
        conn.close(); return jsonify({'error':'You are not permitted to submit against that budget.'}),403
    now = datetime.now().isoformat()
    # Create as a draft request (status='draft')
    conn.execute('''INSERT INTO bb_purchase_requests
                    (type,status,title,description,vendor,estimated_cost,budget_id,production_id,
                     submitted_by,is_emergency,emergency_reason,purchase_method,item_url,authorized_by,
                     reimb_method,reimb_handle,statement_id,submitted_at,updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                 (data.get('type','pre_approval'), 'draft',
                  data['title'], data.get('description',''), data.get('vendor',''),
                  float(data['estimated_cost']), s.get('budget_id') or data.get('budget_id') or None,
                  production_for_budget(s.get('budget_id') or data.get('budget_id'),
                                        s.get('production_id') or data.get('production_id')),
                  u['id'], 1 if data.get('is_emergency') else 0, data.get('emergency_reason',''),
                  data.get('purchase_method','in_store'), data.get('item_url',''),
                  data.get('authorized_by',''), data.get('reimb_method',''), data.get('reimb_handle',''),
                  sid, now, now))
    row = conn.execute('SELECT lastval() AS id').fetchone()
    req_id = row['id']
    conn.execute('INSERT INTO bb_statement_items (statement_id,request_id) VALUES (%s,%s)',(sid,req_id))
    conn.execute('UPDATE bb_statements SET updated_at=%s WHERE id=%s',(now,sid))
    conn.commit(); conn.close()
    return jsonify({'ok':True,'request_id':req_id})

@app.route('/api/statements/<int:sid>/items/<int:rid>', methods=['PATCH'])
def update_statement_item(sid, rid):
    err = require_auth()
    if err: return err
    u = current_user()
    conn = get_db()
    s = conn.execute('SELECT * FROM bb_statements WHERE id=%s',(sid,)).fetchone()
    if not s or dict(s)['created_by'] != u['id']:
        conn.close(); return jsonify({'error':'Insufficient permissions'}),403
    if not conn.execute('SELECT 1 FROM bb_statement_items WHERE statement_id=%s AND request_id=%s', (sid, rid)).fetchone():
        conn.close(); return jsonify({'error':'That item is not on this expense report'}),404
    data = request.json
    fields,vals = [],[]
    for f in ['title','description','vendor','estimated_cost','actual_cost','purchase_method',
              'item_url','authorized_by','emergency_reason','is_emergency','reimb_method','reimb_handle']:
        if f in data:
            fields.append(f'{f}=%s')
            vals.append(float(data[f]) if f in ('estimated_cost','actual_cost') else data[f])
    if data.get('budget_id'):
        if dict(s)['status'] != 'draft':
            conn.close(); return jsonify({'error':'The budget can only be changed before the report is submitted — ask an approver to move it'}),400
        if not user_can_use_budget(u, int(data['budget_id'])):
            conn.close(); return jsonify({'error':'You are not permitted to submit against that budget.'}),403
        fields += ['budget_id=%s', 'production_id=%s']
        vals += [int(data['budget_id']), production_for_budget(data['budget_id'])]
    if fields:
        vals.append(rid)
        conn.execute(f'UPDATE bb_purchase_requests SET {",".join(fields)} WHERE id=%s',vals)
        conn.commit()
    conn.close()
    return jsonify({'ok':True})

@app.route('/api/statements/<int:sid>/items/<int:rid>', methods=['DELETE'])
def delete_statement_item(sid, rid):
    err = require_auth()
    if err: return err
    u = current_user()
    conn = get_db()
    s = conn.execute('SELECT * FROM bb_statements WHERE id=%s',(sid,)).fetchone()
    if not s or dict(s)['created_by'] != u['id']:
        conn.close(); return jsonify({'error':'Insufficient permissions'}),403
    conn.execute('DELETE FROM bb_receipts WHERE request_id=%s',(rid,))
    conn.execute('DELETE FROM bb_statement_items WHERE statement_id=%s AND request_id=%s',(sid,rid))
    conn.execute('DELETE FROM bb_purchase_requests WHERE id=%s',(rid,))
    conn.commit(); conn.close()
    return jsonify({'ok':True})

@app.route('/api/statements/<int:sid>/submit', methods=['POST'])
def submit_statement(sid):
    err = require_auth()
    if err: return err
    u = current_user()
    conn = get_db()
    s = conn.execute('SELECT * FROM bb_statements WHERE id=%s',(sid,)).fetchone()
    if not s: conn.close(); return jsonify({'error':'Not found'}),404
    s = dict(s)
    if s['created_by'] != u['id']:
        conn.close(); return jsonify({'error':'Insufficient permissions'}),403
    if s['status'] != 'draft':
        conn.close(); return jsonify({'error':'Already submitted'}),400
    items = conn.execute('''SELECT r.* FROM bb_statement_items si
                            JOIN bb_purchase_requests r ON si.request_id=r.id
                            WHERE si.statement_id=%s''',(sid,)).fetchall()
    if not items:
        conn.close(); return jsonify({'error':'Add at least one item before submitting'}),400
    no_budget = [dict(i)['title'] for i in items if not dict(i).get('budget_id')]
    if no_budget:
        conn.close(); return jsonify({'error':'Pick a budget for: ' + ', '.join(no_budget)}),400
    not_allowed = [dict(i)['title'] for i in items if not user_can_use_budget(u, dict(i)['budget_id'])]
    if not_allowed:
        conn.close(); return jsonify({'error':'You are not permitted to use the budget on: ' + ', '.join(not_allowed)}),403
    now = datetime.now().isoformat()
    # Determine initial status for each item — each item's own production_id
    # drives its chain (a statement's items don't have to share one show).
    prod_id = s.get('production_id')
    chain = build_approval_chain(prod_id)
    item_status = chain[0]
    for item in items:
        item_chain = build_approval_chain(item.get('production_id') or prod_id)
        conn.execute('''UPDATE bb_purchase_requests SET status=%s,approval_chain=%s,approval_step=0,submitted_at=%s,updated_at=%s
                        WHERE id=%s''',(item_chain[0],json.dumps(item_chain),now,now,item['id']))
    conn.execute("UPDATE bb_statements SET status='submitted',submitted_at=%s,updated_at=%s WHERE id=%s",
                 (now,now,sid))
    conn.commit()
    conn.close()
    log_action(u['id'],'submitted_statement','statement',sid,s['title'])
    # Notify approvers
    notify_statement_submitted(
        statement_title=s['title'], items=items, default_production_id=prod_id,
        submitter_name=u['name'], submitter_email=u['email']
    )
    return jsonify({'ok':True})

# ─── Send back (needs revision) ───────────────────────────────────────────────
@app.route('/api/requests/<int:rid>/send-back', methods=['POST'])
def send_back_request(rid):
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    data = request.json
    note = data.get('note','').strip()
    if not note: return jsonify({'error':'Please provide a reason for sending back'}),400
    conn = get_db()
    req = conn.execute('SELECT * FROM bb_purchase_requests WHERE id=%s',(rid,)).fetchone()
    if not req: conn.close(); return jsonify({'error':'Not found'}),404
    req = dict(req)
    # Only approvers at the current stage can send back
    can_act = _actor_authorized_for_stage(u, req['status'], req.get('production_id'))
    if not can_act:
        conn.close(); return jsonify({'error':'Insufficient permissions'}),403
    now = datetime.now().isoformat()
    conn.execute('''UPDATE bb_purchase_requests SET status='needs_revision',
                    needs_revision=1, revision_note=%s, updated_at=%s WHERE id=%s''',
                 (note, now, rid))
    conn.commit(); conn.close()
    if (data.get('private_note') or '').strip() and can_see_private_notes(u, req):
        _pc = get_db()
        add_private_note(_pc, u, req, data.get('private_note'), req.get('status'))
        _pc.commit(); _pc.close()
    log_action(u['id'],'sent_back_request','request',rid,note)
    # Notify submitter
    submitter = get_user_email(req['submitted_by'])
    if submitter:
        send_email(submitter['email'], f'↩ Changes needed: {req["title"]}',
            email_html('Changes Needed on Your Request',
                f'<p>Your request for <strong>{req["title"]}</strong> has been sent back for revision.</p>'
                f'<p><strong>What needs to change:</strong> {note}</p>'
                f'<p>Please update your request and resubmit.</p>',
                'View in BloomBooks', app_link('request', rid)))
    return jsonify({'ok':True})

@app.route('/api/requests/<int:rid>/resubmit', methods=['POST'])
def resubmit_request(rid):
    err = require_auth()
    if err: return err
    u = current_user()
    conn = get_db()
    req = conn.execute('SELECT * FROM bb_purchase_requests WHERE id=%s',(rid,)).fetchone()
    if not req: conn.close(); return jsonify({'error':'Not found'}),404
    req = dict(req)
    if req['submitted_by'] != u['id']:
        conn.close(); return jsonify({'error':'Only the submitter can resubmit'}),403
    if req['status'] != 'needs_revision':
        conn.close(); return jsonify({'error':'This request does not need revision'}),400
    data = request.json
    now = datetime.now().isoformat()
    # Recompute the chain from scratch and restart it at step 0
    prod_id = req.get('production_id')
    chain = build_approval_chain(prod_id)
    new_status = chain[0]
    fields = ['status=%s','approval_chain=%s','approval_step=0','needs_revision=0','updated_at=%s']
    vals   = [new_status, json.dumps(chain), now]
    for f in ['title','description','vendor','estimated_cost','purchase_method','item_url','authorized_by','emergency_reason']:
        if f in data:
            fields.append(f'{f}=%s')
            vals.append(float(data[f]) if f=='estimated_cost' else data[f])
    vals.append(rid)
    conn.execute(f'UPDATE bb_purchase_requests SET {",".join(fields)} WHERE id=%s', vals)
    conn.commit(); conn.close()
    log_action(u['id'],'resubmitted_request','request',rid)
    # Notify approvers
    notify_request_submitted(
        req_id=rid, req_title=req['title'],
        submitter_name=u['name'], submitter_email=u['email'],
        estimated_cost=data.get('estimated_cost', req['estimated_cost']),
        req_type=req['type'], purchase_method=req.get('purchase_method','in_store'),
        item_url=req.get('item_url',''), production_id=prod_id, status=new_status
    )
    return jsonify({'ok':True})

# ─── Reassign budget (fix org vs production mix-ups without sending back) ─────
@app.route('/api/requests/<int:rid>/reassign-budget', methods=['POST'])
def reassign_request_budget(rid):
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    data    = request.json or {}
    new_bid = data.get('budget_id')
    note    = (data.get('note') or '').strip()
    if not new_bid: return jsonify({'error':'Pick a budget'}),400
    conn = get_db()
    req = conn.execute('SELECT * FROM bb_purchase_requests WHERE id=%s',(rid,)).fetchone()
    if not req: conn.close(); return jsonify({'error':'Not found'}),404
    req = dict(req)
    if not req['status'].startswith('pending_'):
        conn.close(); return jsonify({'error':'Only pending requests can be moved to another budget'}),400
    # Admin/treasurer/president, or whoever is the approver at the current stage
    can_act = (u['role'] in ('admin','treasurer','president')
               or _actor_authorized_for_stage(u, req['status'], req.get('production_id')))
    if not can_act:
        conn.close(); return jsonify({'error':'Insufficient permissions'}),403
    nb = conn.execute('SELECT * FROM bb_budgets WHERE id=%s AND is_active=1',(new_bid,)).fetchone()
    if not nb: conn.close(); return jsonify({'error':'Budget not found or inactive'}),404
    nb = dict(nb)
    if nb['id'] == req.get('budget_id') and nb.get('production_id') == req.get('production_id'):
        conn.close(); return jsonify({'error':'Request is already on that budget'}),400
    old_bid  = req.get('budget_id')
    old_prod = req.get('production_id')
    new_prod = nb.get('production_id')
    now = datetime.now().isoformat()
    # Org vs production (or show A vs show B) changes who approves, so restart
    # the chain. A move within the same production keeps its current progress.
    if new_prod != old_prod:
        chain = build_approval_chain(new_prod)
        conn.execute('''UPDATE bb_purchase_requests SET budget_id=%s, production_id=%s,
                        status=%s, approval_chain=%s, approval_step=0,
                        producer_acted_at=NULL, producer_acted_by=NULL,
                        resident_producer_acted_at=NULL, resident_producer_acted_by=NULL,
                        treasurer_acted_at=NULL, treasurer_acted_by=NULL,
                        president_acted_at=NULL, president_acted_by=NULL,
                        updated_at=%s WHERE id=%s''',
                     (nb['id'], new_prod, chain[0], json.dumps(chain), now, rid))
        new_status = chain[0]
    else:
        conn.execute('UPDATE bb_purchase_requests SET budget_id=%s, updated_at=%s WHERE id=%s',
                     (nb['id'], now, rid))
        new_status = req['status']
    conn.commit(); conn.close()
    log_action(u['id'],'reassigned_budget','request',rid,
               f'budget {old_bid} -> {nb["id"]}, production {old_prod} -> {new_prod}' + (f': {note}' if note else ''))
    if new_status != req['status']:
        submitter = get_user_email(req['submitted_by']) or {}
        notify_request_submitted(
            req_id=rid, req_title=req['title'],
            submitter_name=submitter.get('name',''), submitter_email=submitter.get('email',''),
            estimated_cost=req['estimated_cost'], req_type=req['type'],
            purchase_method=req.get('purchase_method','in_store'),
            item_url=req.get('item_url',''), production_id=new_prod, status=new_status
        )
    return jsonify({'ok':True,'status':new_status,'restarted':new_status!=req['status']})

# ─── User profile ─────────────────────────────────────────────────────────────
@app.route('/api/profile', methods=['GET'])
def get_profile():
    err = require_auth()
    if err: return err
    u = current_user()
    return jsonify({'user': u})

@app.route('/api/profile', methods=['PATCH'])
def update_profile():
    err = require_auth()
    if err: return err
    u = current_user()
    data = request.json
    conn = get_db()
    fields, vals = [], []
    if 'reimb_method' in data: fields.append('reimb_method=%s'); vals.append(data['reimb_method'])
    if 'reimb_handle' in data: fields.append('reimb_handle=%s'); vals.append(data['reimb_handle'])
    if 'password' in data and data['password']:
        fields.append('password=%s'); vals.append(hash_pw(data['password']))
    if fields:
        vals.append(u['id'])
        conn.execute(f'UPDATE bb_users SET {",".join(fields)} WHERE id=%s', vals)
        conn.commit()
    conn.close()
    return jsonify({'ok': True})

# ─── Production Revenue ───────────────────────────────────────────────────────
@app.route('/api/productions/<int:pid>/revenue', methods=['GET'])
def list_revenue(pid):
    err = require_auth()
    if err: return err
    u = current_user()
    if u['role'] not in ('admin','treasurer','president','resident_producer') and not is_producer_of(u['id'], pid):
        return jsonify({'error': 'Insufficient permissions'}), 403
    conn = get_db()
    rows = conn.execute('SELECT * FROM bb_production_revenue WHERE production_id=%s ORDER BY created_at DESC', (pid,)).fetchall()
    result = [dict(r) for r in rows]
    # Prepend the live RoleCall Rising Stars line, if this production is linked.
    rc_line = rolecall_revenue_line(conn, pid)
    tix = rolecall_ticket_lines(conn, pid, fresh=request.args.get('refresh') == '1')
    conn.close()
    if rc_line:
        result.insert(0, rc_line)
    result[0:0] = tix
    return jsonify(result)

@app.route('/api/productions/<int:pid>/revenue', methods=['POST'])
def create_revenue(pid):
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    if u['role'] not in ('admin','treasurer','president','resident_producer') and not is_producer_of(u['id'], pid):
        return jsonify({'error': 'Insufficient permissions'}), 403
    data = request.json
    if not data.get('source'): return jsonify({'error': 'Source is required'}), 400
    now = datetime.now().isoformat()
    conn = get_db()
    conn.execute('''INSERT INTO bb_production_revenue
                    (production_id,source,description,expected,actual,received_date,created_by,updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)''',
                 (pid, data['source'], data.get('description',''),
                  float(data.get('expected', 0)), float(data.get('actual', 0)),
                  data.get('received_date','') or None, u['id'], now))
    conn.commit(); conn.close()
    return jsonify({'ok': True})

@app.route('/api/productions/<int:pid>/revenue/<int:rid>', methods=['PATCH'])
def update_revenue(pid, rid):
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    if u['role'] not in ('admin','treasurer','president','resident_producer') and not is_producer_of(u['id'], pid):
        return jsonify({'error': 'Insufficient permissions'}), 403
    data = request.json
    now = datetime.now().isoformat()
    conn = get_db()
    fields, vals = [], []
    for f in ['source','description','expected','actual','received_date']:
        if f in data:
            fields.append(f'{f}=%s')
            vals.append(float(data[f]) if f in ('expected','actual') else (data[f] or None))
    fields.append('updated_at=%s'); vals.append(now)
    vals.append(rid)
    conn.execute(f'UPDATE bb_production_revenue SET {",".join(fields)} WHERE id=%s AND production_id=%s',
                 vals + [pid])
    conn.commit(); conn.close()
    return jsonify({'ok': True})

@app.route('/api/productions/<int:pid>/revenue/<int:rid>', methods=['DELETE'])
def delete_revenue(pid, rid):
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    if u['role'] not in ('admin','treasurer','president','resident_producer') and not is_producer_of(u['id'], pid):
        return jsonify({'error': 'Insufficient permissions'}), 403
    conn = get_db()
    conn.execute('DELETE FROM bb_production_revenue WHERE id=%s AND production_id=%s', (rid, pid))
    conn.commit(); conn.close()
    return jsonify({'ok': True})

# ─── RoleCall Rising Stars link management ───────────────────────────────────
@app.route('/api/rolecall/rising-stars', methods=['GET'])
def list_rolecall_rising_stars():
    """List RoleCall Rising Stars productions available to link (admins only)."""
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    if u['role'] not in PRODUCTION_ADMIN_ROLES:
        return jsonify({'error':'Insufficient permissions'}),403
    conn = get_db()
    try:
        rows = conn.execute('''SELECT id, name,
                                      COALESCE(registration_status,'') AS registration_status
                               FROM productions
                               WHERE stage='rising_stars'
                                 AND registration_status IS NOT NULL
                                 AND registration_status != 'draft'
                               ORDER BY name''').fetchall()
        items = [dict(r) for r in rows]
    except Exception as e:
        conn.close()
        app.logger.warning(f'RoleCall rising-stars list failed: {e}')
        return jsonify({'error':'Could not reach RoleCall data','items':[]}),200
    # Attach which BloomBooks production (if any) each is already linked to.
    links = {l['rc_production_id']: l for l in
             [dict(x) for x in conn.execute('SELECT * FROM bb_rolecall_links').fetchall()]}
    conn.close()
    for it in items:
        lk = links.get(it['id'])
        it['linked_to_bb_production_id'] = lk['bb_production_id'] if lk else None
    return jsonify({'items': items})

@app.route('/api/productions/<int:pid>/rolecall-link', methods=['GET'])
def get_rolecall_link_route(pid):
    """Current link + live revenue preview for a production."""
    err = require_auth()
    if err: return err
    u = current_user()
    if u['role'] not in PRODUCTION_ADMIN_ROLES and not is_producer_of(u['id'], pid):
        return jsonify({'error':'Insufficient permissions'}),403
    conn = get_db()
    link = get_rolecall_link(conn, pid)
    rev = get_rolecall_rising_stars_revenue(conn, link['rc_production_id']) if link else None
    conn.close()
    return jsonify({'linked': bool(link), 'link': link, 'revenue': rev})

@app.route('/api/productions/<int:pid>/rolecall-link', methods=['POST'])
def set_rolecall_link(pid):
    """Link a BloomBooks production to a RoleCall Rising Stars production."""
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    if u['role'] not in PRODUCTION_ADMIN_ROLES:
        return jsonify({'error':'Insufficient permissions'}),403
    rc_id = (request.json or {}).get('rc_production_id')
    if not rc_id:
        return jsonify({'error':'rc_production_id is required'}),400
    conn = get_db()
    rc = conn.execute("SELECT id, name FROM productions WHERE id=%s AND stage='rising_stars'", (rc_id,)).fetchone()
    if not rc:
        conn.close()
        return jsonify({'error':'That RoleCall Rising Stars production was not found'}),404
    rc = dict(rc); now = datetime.now().isoformat()
    conn.execute('''INSERT INTO bb_rolecall_links (bb_production_id, rc_production_id, rc_production_name, linked_by, updated_at)
                    VALUES (%s,%s,%s,%s,%s)
                    ON CONFLICT (bb_production_id) DO UPDATE
                      SET rc_production_id=EXCLUDED.rc_production_id,
                          rc_production_name=EXCLUDED.rc_production_name,
                          updated_at=EXCLUDED.updated_at''',
                 (pid, rc['id'], rc.get('name'), u['id'], now))
    conn.commit()
    rev = get_rolecall_rising_stars_revenue(conn, rc['id'])
    conn.close()
    return jsonify({'ok': True, 'revenue': rev})

@app.route('/api/productions/<int:pid>/rolecall-link', methods=['DELETE'])
def delete_rolecall_link(pid):
    """Remove the RoleCall link."""
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    if u['role'] not in PRODUCTION_ADMIN_ROLES:
        return jsonify({'error':'Insufficient permissions'}),403
    conn = get_db()
    conn.execute('DELETE FROM bb_rolecall_links WHERE bb_production_id=%s', (pid,))
    conn.commit(); conn.close()
    return jsonify({'ok': True})

# ─── Build Show: RoleCall licensing → BloomBooks production ───────────────────
# A show becomes eligible here once RoleCall marks it approved_to_produce (which
# itself requires contract_received=true). We do a one-time copy at build time —
# not a live sync — because License Cost and Venue Rate have no home in RoleCall;
# only ticket price/capacity/rehearsal schedule come from there. The one write
# back to RoleCall (built_in_bloombooks) is a deliberate, narrow exception to the
# "read-only" rule above, purely so an already-built show doesn't show up twice.
SUGGESTED_DEPARTMENT_SPLIT = [
    ('Sets & Scenic',        0.30),
    ('Costumes',             0.20),
    ('Props & Makeup',       0.10),
    ('Music & Sound',        0.15),
    ('Marketing & Programs', 0.15),
    ('Contingency',          0.10),
]

# These show up as department budgets on older/imported shows, but they're
# the same things now tracked as hard costs directly on the production
# (studio charge, venue rate, license cost) — including them in the
# discretionary split would double-count money already subtracted out via
# hard_costs_total before "remaining balance" is even computed.
HARD_COST_LIKE_DEPARTMENT_NAMES = {'rehearsal space', 'performance space', 'licensing rights'}

# Comparable shows: same category, finished (closed/archived, or past its
# first performance), newest season first. Ordered by season rather than id
# so shows imported later from old spreadsheets still land in the right place.
COMPARABLE_ORDER = "ORDER BY season DESC NULLS LAST, first_performance_date DESC NULLS LAST, id DESC"

def comparable_shows(conn, category, exclude_pid, limit=15, extra_where=''):
    if not category:
        return []
    today_s = date.today().isoformat()
    rows = conn.execute(f'''SELECT * FROM bb_productions
        WHERE category=%s AND id<>%s
          AND (status IN ('closed','archived') OR (first_performance_date IS NOT NULL AND first_performance_date < %s))
          {extra_where}
        {COMPARABLE_ORDER} LIMIT %s''', (category, exclude_pid, today_s, limit)).fetchall()
    return [dict(r) for r in rows]

def _revenue_by_kind(conn, pid):
    """Actual tickets / concessions / program ads for one show, from the
    Revenue tab lines plus whatever comes live from RoleCall."""
    out = {'tickets': 0.0, 'concessions': 0.0, 'program_ads': 0.0}
    for r in conn.execute('SELECT source, actual FROM bb_production_revenue WHERE production_id=%s', (pid,)).fetchall():
        src = (r['source'] or '').strip().lower()
        if src.startswith('ticket sales'): out['tickets'] += float(r['actual'] or 0)
        elif src == 'concessions': out['concessions'] += float(r['actual'] or 0)
        elif src.startswith('program ads'): out['program_ads'] += float(r['actual'] or 0)
    try:
        for r in rolecall_ticket_lines(conn, pid):
            if r.get('exclude_from_total') or not r.get('available', True):
                continue
            src = (r.get('source') or '')
            if src == 'Ticket Sales (RoleCall)': out['tickets'] += float(r.get('actual') or 0)
            elif src == 'Concessions (RoleCall)': out['concessions'] += float(r.get('actual') or 0)
            elif src == 'Program Ads (RoleCall)': out['program_ads'] += float(r.get('actual') or 0)
    except Exception:
        pass
    return {k: round(v, 2) for k, v in out.items()}

def past_revenue_history(conn, prod, limit=3):
    """What the last few finished same-category shows actually took in from
    tickets and concessions — for the Budget Approval revenue estimate."""
    shows = []
    for c in comparable_shows(conn, prod.get('category'), prod['id']):
        rv = _revenue_by_kind(conn, c['id'])
        if not rv['tickets'] and not rv['concessions'] and not rv['program_ads']:
            continue
        shows.append({'id': c['id'], 'name': c['name'], 'season': c['season'], **rv})
        if len(shows) >= limit:
            break
    tix = [x['tickets'] for x in shows if x['tickets']]
    conc = [x['concessions'] for x in shows if x['concessions']]
    ads = [x['program_ads'] for x in shows if x['program_ads']]
    return {'shows': shows,
            'avg_tickets': round(sum(tix) / len(tix), 2) if tix else None,
            'avg_concessions': round(sum(conc) / len(conc), 2) if conc else None,
            'avg_program_ads': round(sum(ads) / len(ads), 2) if ads else None,
            'tickets_based_on': len(tix), 'concessions_based_on': len(conc), 'program_ads_based_on': len(ads)}

def _historical_department_mix(conn, category, exclude_pid):
    """Averages each comparable same-category show's own department mix (as
    a % of that show's discretionary department spending) into one blended
    mix, so a new show's suggested split reflects how similar shows actually
    divided their money — not a fixed guess. Returns {} if there's no usable
    historical data to build one from."""
    if not category:
        return {}, []
    # Pull a wider candidate pool than we need, then keep only the ones that
    # actually have department budget data — otherwise a handful of newer
    # shows with no departments allocated yet would push out older shows
    # that actually have real data to learn from, just for being more recent.
    candidates = comparable_shows(conn, category, exclude_pid)
    pct_by_name = {}
    used_shows = []
    for c in candidates:
        if len(used_shows) >= 3:
            break
        c = dict(c)
        rows = conn.execute('''SELECT name, total_amount FROM bb_budgets
                               WHERE production_id=%s AND is_active=1 AND hard_cost_kind IS NULL''', (c['id'],)).fetchall()
        # one-time purchases (e.g. "New Projector (one-time)") aren't part of a normal show's split
        rows = [dict(r) for r in rows if (r['name'] or '').strip().lower() not in HARD_COST_LIKE_DEPARTMENT_NAMES
                and 'one-time' not in (r['name'] or '').lower()]
        show_total = sum(r['total_amount'] for r in rows)
        if show_total <= 0:
            continue
        used_shows.append(c['name'])
        for r in rows:
            pct_by_name.setdefault(r['name'], []).append(r['total_amount'] / show_total)
    if not pct_by_name:
        return {}, []
    # Average each department's share across however many shows actually had
    # it, then normalize so the whole mix sums to 100% — different shows
    # rarely use the exact same department list, so a straight average
    # across all of them won't add up to 1.0 on its own.
    avg_pct = {name: sum(pcts)/len(pcts) for name, pcts in pct_by_name.items()}
    total = sum(avg_pct.values())
    normalized = {name: pct/total for name, pct in avg_pct.items()} if total > 0 else {}
    return normalized, used_shows

import math

def _rc_location_is_studio(loc):
    """On-site = blank or HWTC (RoleCall's _event_is_onsite), plus the
    'Studio' / 'HWTC Studio' spellings RoleCall itself normalizes to HWTC."""
    loc = (loc or '').strip().upper()
    return (not loc) or loc in ('HWTC', 'STUDIO', 'HWTC STUDIO', 'THE STUDIO') or loc.startswith('HWTC')

def _rc_production_rehearsal_schedule(conn, rc_prod_id):
    """Studio time for a RoleCall production, from its calendar events.
    Only events that actually use the studio count, using RoleCall's own
    rules: not cancelled/closed, not marked external, and on-site (location
    blank or 'HWTC' — same check as RoleCall's _event_is_onsite). So a
    performance at a partner venue, or a cancelled rehearsal, isn't charged.
    Weeks = calendar weeks that have at least one counted event.
    Multi-day events count their hours once per day."""
    empty = {'rehearsal_weekly_hours': 0.0, 'rehearsal_sessions_per_week': 0, 'rehearsal_weeks_computed': None,
             'studio_total_hours': 0.0, 'studio_events': [], 'studio_excluded': {}}
    if not rc_prod_id:
        return empty
    read_error = None
    try:
        rows = conn.execute('''SELECT name, event_date, end_date, start_time, end_time, status, location, is_external
                               FROM events WHERE production_id=%s ORDER BY event_date, start_time''', (rc_prod_id,)).fetchall()
    except Exception as e:
        # A failed query aborts the transaction — roll back before retrying,
        # or the fallback fails too and we'd silently report 0 events.
        try: conn.rollback()
        except Exception: pass
        read_error = str(e).splitlines()[0][:200]
        try:
            rows = conn.execute('''SELECT name, event_date, start_time, end_time
                                   FROM events WHERE production_id=%s ORDER BY event_date''', (rc_prod_id,)).fetchall()
            read_error = None
        except Exception as e2:
            try: conn.rollback()
            except Exception: pass
            read_error = str(e2).splitlines()[0][:200]
            rows = []
    def _d(v):
        if not v: return None
        if isinstance(v, date): return v
        try: return datetime.strptime(str(v)[:10], '%Y-%m-%d').date()
        except Exception: return None
    total_hours = 0.0
    dates = []
    counted = []
    excluded = {}
    for r in rows:
        r = dict(r)
        reason = None
        if (r.get('status') or '').lower() in ('cancelled', 'closed'):
            reason = 'cancelled'
        elif r.get('is_external'):
            reason = 'external'
        elif not _rc_location_is_studio(r.get('location')):
            reason = 'offsite'
        if reason:
            excluded[reason] = excluded.get(reason, 0) + 1
            continue
        hrs = _pc_hours_between(r.get('start_time') or '', r.get('end_time') or '')
        d0, d1 = _d(r.get('event_date')), _d(r.get('end_date'))
        days = (d1 - d0).days + 1 if (d0 and d1 and d1 > d0) else 1
        if not hrs:
            excluded['no_times'] = excluded.get('no_times', 0) + 1
        total_hours += hrs * days
        if d0:
            dates.append(d0)
            if d1 and d1 > d0: dates.append(d1)
        counted.append({'name': r.get('name') or 'Event', 'date': str(r.get('event_date') or '')[:10],
                        'start': r.get('start_time') or '', 'end': r.get('end_time') or '',
                        'hours': round(hrs * days, 2)})
    # Weeks = calendar weeks that actually have studio time, so a lone
    # audition a month early (or a gap week) doesn't stretch the count and
    # water down the weekly average. Total hours is the same either way.
    weeks = len({d.isocalendar()[:2] for d in dates}) or None
    event_count = len(counted)
    weekly_hours = round(total_hours / weeks, 2) if weeks else round(total_hours, 2)
    sessions_per_week = round(event_count / weeks, 1) if weeks else event_count
    return {
        'rehearsal_weekly_hours': weekly_hours,
        'rehearsal_sessions_per_week': sessions_per_week,
        'rehearsal_weeks_computed': weeks,
        'studio_total_hours': round(total_hours, 2),
        'studio_events': counted,
        'studio_excluded': excluded,
        'calendar_event_count': len(rows),
        'offsite_locations': sorted({(dict(r).get('location') or '').strip() for r in rows
                                     if not _rc_location_is_studio(dict(r).get('location'))})[:8],
        'read_error': read_error,
    }

def _rc_row_to_estimate(rc):
    """Estimate ticket sales from whatever RoleCall's licensing request has on
    file (average ticket price × audience capacity × number of shows). Returns
    0 if the inputs aren't there — resident producer fills in the rest by hand."""
    avg_cents = rc.get('average_ticket_price_cents') or 0
    capacity = rc.get('audience_capacity') or 0
    shows = rc.get('number_of_shows') or 0
    return round((avg_cents/100.0) * capacity * shows, 2)

def _estimate_for_rc_production(conn, rc_prod_id):
    """Opportunistic bonus: if this RoleCall production happens to have a
    matching licensing request (mainstage shows usually do; Rising Stars and
    other directly-created productions won't), pull its ticket-price-based
    estimate. Returns 0 if there's no match — never required."""
    if not rc_prod_id:
        return 0
    try:
        rc = conn.execute('''SELECT average_ticket_price_cents, audience_capacity, number_of_shows
                             FROM licensing_requests WHERE production_id=%s LIMIT 1''', (rc_prod_id,)).fetchone()
    except Exception:
        rc = None
    return _rc_row_to_estimate(dict(rc)) if rc else 0

@app.route('/api/rolecall/productions/available', methods=['GET'])
def list_available_rc_productions():
    """RoleCall productions not yet linked to any BloomBooks production — the
    single source for "what can I build a show from." Covers everything:
    mainstage shows (auto-created when their licensing request gets approved
    to produce) and anything created directly in RoleCall, like Rising Stars."""
    err = require_auth(roles=list(PRODUCTION_ADMIN_ROLES))
    if err: return err
    conn = get_db()
    try:
        linked_ids = [r['source_rc_production_id'] for r in
                      conn.execute('SELECT source_rc_production_id FROM bb_productions WHERE source_rc_production_id IS NOT NULL').fetchall()]
        rows = conn.execute('''SELECT id, name, production_type, stage, start_date, end_date, status
                               FROM productions ORDER BY start_date DESC NULLS LAST''').fetchall()
        items = []
        for r in rows:
            r = dict(r)
            if r['id'] in linked_ids:
                continue
            sched = _rc_production_rehearsal_schedule(conn, r['id'])
            r.update(sched)
            r['estimated_ticket_sales'] = _estimate_for_rc_production(conn, r['id'])
            items.append(r)
    except Exception as e:
        conn.close()
        app.logger.warning(f'RoleCall available-productions read failed: {e}')
        return jsonify({'error': 'Could not reach RoleCall data', 'items': []}), 200
    conn.close()
    return jsonify({'items': items})

def _pull_rehearsal_from_rc_production(conn, rc_prod_id, requested_weeks=None):
    """Weekly rehearsal hours + week count from the production's own events,
    plus a ticket-sales estimate if a matching licensing request happens to
    exist for it (mainstage shows usually have one; Rising Stars and other
    directly-created productions won't, and come back as 0)."""
    sched = _rc_production_rehearsal_schedule(conn, rc_prod_id)
    weekly_hours = sched['rehearsal_weekly_hours']
    sessions_per_week = sched['rehearsal_sessions_per_week']
    rehearsal_weeks = float(requested_weeks or sched['rehearsal_weeks_computed'] or 8)
    avg_hours_per_session = round(weekly_hours / sessions_per_week, 2) if sessions_per_week else 0
    return {
        'rc_prod_id': rc_prod_id,
        'weekly_hours': weekly_hours,
        'sessions_per_week': sessions_per_week,
        'avg_hours_per_session': avg_hours_per_session,
        'rehearsal_weeks': rehearsal_weeks,
        'est_ticket_sales': _estimate_for_rc_production(conn, rc_prod_id),
    }

def _ensure_rolecall_link(conn, bb_prod_id, rc_prod_id, rc_prod_name, user_id):
    """Auto-creates/updates the bb_rolecall_links row alongside
    source_rc_production_id, so a production built or linked from RoleCall
    gets its live enrollment revenue on the Revenue tab automatically —
    without needing the separate manual "Link Rising Stars" step. Both
    reference the exact same RoleCall production ID; this just keeps them
    in sync instead of requiring two separate linking actions."""
    conn.execute('''INSERT INTO bb_rolecall_links (bb_production_id, rc_production_id, rc_production_name, linked_by, updated_at)
        VALUES (%s,%s,%s,%s,to_char(now(),'YYYY-MM-DD HH24:MI:SS'))
        ON CONFLICT (bb_production_id) DO UPDATE SET
            rc_production_id=EXCLUDED.rc_production_id,
            rc_production_name=EXCLUDED.rc_production_name,
            updated_at=EXCLUDED.updated_at''',
        (bb_prod_id, rc_prod_id, rc_prod_name, user_id))

@app.route('/api/productions/build-from-rc-production', methods=['POST'])
def build_production_from_rc_production():
    """Create a BloomBooks production directly from a RoleCall production —
    the single build path, whether that production came from an approved
    licensing request (mainstage) or was created directly (Rising Stars).
    Pulls the rehearsal schedule from its events and a ticket-sales estimate
    when a matching licensing request exists; License Cost, Venue Rate,
    Concessions, and Enrollment are still filled in by hand, same as always."""
    err = require_auth(roles=list(PRODUCTION_ADMIN_ROLES))
    if err: return err
    u = current_user()
    data = request.json or {}
    rc_prod_id = data.get('rc_production_id')
    if not rc_prod_id:
        return jsonify({'error': 'rc_production_id is required'}), 400
    category = (data.get('category') or '').strip()
    season = (data.get('season') or '').strip()
    if not season:
        return jsonify({'error': 'Season is required'}), 400

    conn = get_db()
    already = conn.execute('SELECT id FROM bb_productions WHERE source_rc_production_id=%s', (rc_prod_id,)).fetchone()
    if already:
        conn.close()
        return jsonify({'error': 'This RoleCall production is already linked to a BloomBooks production'}), 400
    rc_prod = conn.execute('SELECT * FROM productions WHERE id=%s', (rc_prod_id,)).fetchone()
    if not rc_prod:
        conn.close()
        return jsonify({'error': 'RoleCall production not found'}), 404
    rc_prod = dict(rc_prod)

    pulled = _pull_rehearsal_from_rc_production(conn, rc_prod_id, data.get('rehearsal_weeks'))
    studio = _compute_studio_charge(conn, pulled['weekly_hours'], pulled['rehearsal_weeks'])

    conn.execute('''INSERT INTO bb_productions
            (name, season, description, total_budget, status, category,
             source_rc_production_id,
             est_ticket_sales, rehearsals_per_week, rehearsal_weeks,
             rehearsal_hours_per_session, rehearsal_weekly_hours, studio_charge)
        VALUES (%s,%s,%s,0,'active',%s,%s,%s,%s,%s,%s,%s,%s)''',
        (rc_prod['name'], season, f"Built from RoleCall production {rc_prod['name']}",
         category or None, rc_prod_id,
         pulled['est_ticket_sales'], pulled['sessions_per_week'], pulled['rehearsal_weeks'],
         pulled['avg_hours_per_session'], pulled['weekly_hours'], studio['studio_charge']))
    row = conn.execute('SELECT id FROM bb_productions WHERE source_rc_production_id=%s ORDER BY id DESC LIMIT 1',
                        (rc_prod_id,)).fetchone()
    prod_id = row['id']

    if data.get('add_me_as_resident_producer', True) and u['role'] == 'resident_producer':
        conn.execute('INSERT INTO bb_production_members (production_id,user_id,member_role) VALUES (%s,%s,%s)',
                     (prod_id, u['id'], 'resident_producer'))

    _ensure_rolecall_link(conn, prod_id, rc_prod_id, rc_prod['name'], u['id'])

    conn.commit(); conn.close()
    log_action(u['id'], 'built_show_from_rc_production', 'production', prod_id, rc_prod['name'])
    return jsonify({'ok': True, 'id': prod_id, 'studio_charge': studio})

@app.route('/api/productions/<int:pid>/link-rc-production', methods=['POST'])
def link_production_to_rc_production(pid):
    """Retroactively link a production made via '+ New production' straight
    to a RoleCall production with no licensing request behind it (Rising
    Stars, or anything else created directly in RoleCall), pulling in its
    rehearsal schedule."""
    err = require_auth(roles=list(PRODUCTION_ADMIN_ROLES))
    if err: return err
    u = current_user()
    data = request.json or {}
    rc_prod_id = data.get('rc_production_id')
    if not rc_prod_id:
        return jsonify({'error': 'rc_production_id is required'}), 400

    conn = get_db()
    prod = conn.execute('SELECT * FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    if not prod:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    prod = dict(prod)
    # Re-linking is allowed when the RoleCall production it pointed to is gone.
    if prod.get('source_rc_production_id'):
        try:
            still_there = conn.execute('SELECT 1 FROM productions WHERE id=%s', (prod['source_rc_production_id'],)).fetchone()
        except Exception:
            conn.rollback(); still_there = True
        if not still_there:
            prod['source_rc_production_id'] = None
    if prod.get('source_rc_production_id') or prod.get('source_licensing_request_id'):
        conn.close()
        return jsonify({'error': 'This production is already linked to RoleCall'}), 400
    if prod.get('hard_costs_locked'):
        conn.close()
        return jsonify({'error': 'Hard costs are already locked for this production'}), 409

    already = conn.execute('SELECT id FROM bb_productions WHERE source_rc_production_id=%s', (rc_prod_id,)).fetchone()
    if already:
        conn.close()
        return jsonify({'error': 'That RoleCall production is already linked to another BloomBooks production'}), 400
    rc_prod = conn.execute('SELECT * FROM productions WHERE id=%s', (rc_prod_id,)).fetchone()
    if not rc_prod:
        conn.close()
        return jsonify({'error': 'RoleCall production not found'}), 404
    rc_prod = dict(rc_prod)

    pulled = _pull_rehearsal_from_rc_production(conn, rc_prod_id, data.get('rehearsal_weeks') or prod.get('rehearsal_weeks'))
    studio = _compute_studio_charge(conn, pulled['weekly_hours'], pulled['rehearsal_weeks'])

    conn.execute('''UPDATE bb_productions SET source_rc_production_id=%s,
        rehearsals_per_week=%s, rehearsal_weeks=%s,
        rehearsal_hours_per_session=%s, rehearsal_weekly_hours=%s, studio_charge=%s
        WHERE id=%s''',
        (rc_prod_id, pulled['sessions_per_week'], pulled['rehearsal_weeks'],
         pulled['avg_hours_per_session'], pulled['weekly_hours'], studio['studio_charge'], pid))

    _ensure_rolecall_link(conn, pid, rc_prod_id, rc_prod['name'], u['id'])

    conn.commit(); conn.close()
    log_action(u['id'], 'linked_production_to_rc_production', 'production', pid, rc_prod['name'])
    return jsonify({'ok': True, 'studio_charge': studio})

def _rc_ticket_stats(conn, rc_id):
    """Ticket prices, house size and sales for one RoleCall production, read
    straight from RoleCall's ticketing tables (shared database)."""
    out = {'ticket_types': [], 'performances': 0, 'capacity': 0, 'paid_sold': 0, 'comps': 0,
           'paid_cents': 0, 'avg_sold_price': None, 'charge_service_fee': False, 'fee_rate': 0.03,
           'last_performance': None}
    if not rc_id:
        return out
    try:
        types = conn.execute('''SELECT DISTINCT tt.id, tt.name, tt.price_cents FROM ticket_types tt
            LEFT JOIN performance_ticket_types ptt ON ptt.ticket_type_id = tt.id
            LEFT JOIN performances pf ON pf.id = COALESCE(ptt.performance_id, tt.performance_id)
            WHERE COALESCE(tt.active, TRUE) AND (tt.production_id=%s OR pf.production_id=%s)''', (rc_id, rc_id)).fetchall()
        out['ticket_types'] = sorted([{'name': t['name'], 'price': (t['price_cents'] or 0) / 100.0} for t in types],
                                     key=lambda x: -x['price'])
        perfs = conn.execute('''SELECT pf.id, pf.performance_date, pf.ga_capacity, pf.reserved_seating, sm.capacity AS map_capacity,
                (SELECT COUNT(*) FROM seat_map_seats s WHERE s.seat_map_id = pf.seat_map_id AND COALESCE(s.active, TRUE)) AS map_seats
            FROM performances pf LEFT JOIN seat_maps sm ON sm.id = pf.seat_map_id
            WHERE pf.production_id=%s AND COALESCE(pf.status,'') NOT IN ('cancelled')''', (rc_id,)).fetchall()
        out['performances'] = len(perfs)
        cap = 0
        for pf in perfs:
            if pf['reserved_seating'] and (pf['map_seats'] or pf['map_capacity']):
                cap += int(pf['map_seats'] or pf['map_capacity'] or 0)
            else:
                cap += int(pf['ga_capacity'] or pf['map_capacity'] or pf['map_seats'] or 0)
        out['capacity'] = cap
        dates = sorted(str(pf['performance_date'])[:10] for pf in perfs if pf['performance_date'])
        out['last_performance'] = dates[-1] if dates else None
        real = "o.status='completed' AND COALESCE(o.sale_channel,'public') <> 'test'"
        t = conn.execute(f'''SELECT COUNT(*) FILTER (WHERE COALESCE(t.price_cents,0) > 0) AS paid,
                COUNT(*) FILTER (WHERE COALESCE(t.price_cents,0) = 0) AS comps,
                COALESCE(SUM(t.price_cents) FILTER (WHERE COALESCE(t.price_cents,0) > 0),0) AS paid_cents
            FROM tickets t JOIN ticket_orders o ON o.id=t.ticket_order_id JOIN performances pf ON pf.id=t.performance_id
            WHERE pf.production_id=%s AND {real}''', (rc_id,)).fetchone()
        out['paid_sold'] = int(t['paid'] or 0); out['comps'] = int(t['comps'] or 0); out['paid_cents'] = int(t['paid_cents'] or 0)
        if out['paid_sold']:
            out['avg_sold_price'] = round(out['paid_cents'] / out['paid_sold'] / 100.0, 2)
        f = conn.execute(f'''SELECT COALESCE(SUM(o.square_fee_cents),0) AS sq, COALESCE(SUM(o.total_cents),0) AS tot
            FROM ticket_orders o JOIN performances pf ON pf.id=o.performance_id
            WHERE pf.production_id=%s AND {real} AND o.square_fee_cents IS NOT NULL''', (rc_id,)).fetchone()
        rp = conn.execute('SELECT COALESCE(charge_service_fee, FALSE) AS c FROM productions WHERE id=%s', (rc_id,)).fetchone()
        out['charge_service_fee'] = bool(rp and rp['c'])
        if out['charge_service_fee']:
            out['fee_rate'] = 0.0   # buyers cover Square's fee at checkout
        elif f and int(f['tot'] or 0) > 0:
            out['fee_rate'] = round(int(f['sq']) / int(f['tot']), 4)   # what Square actually took on this show
    except Exception as e:
        conn.rollback()
        app.logger.warning(f'RoleCall ticket stats failed for {rc_id}: {e}')
        out['error'] = 'Could not read RoleCall ticketing'
    return out


def _comparable_sell_through(conn, prod, limit=3):
    """How full past same-category shows actually got: paid tickets sold ÷
    seats, from RoleCall ticketing. Only finished runs count (last
    performance before today) so a show still selling doesn't drag it down."""
    category = prod.get('category')
    if not category:
        return {'shows': [], 'avg_pct': None, 'category': None}
    today_s = date.today().isoformat()
    rows = conn.execute('''SELECT id, name, season, source_rc_production_id FROM bb_productions
        WHERE category=%s AND id<>%s AND source_rc_production_id IS NOT NULL
        ORDER BY season DESC NULLS LAST, first_performance_date DESC NULLS LAST, id DESC LIMIT 12''',
        (category, prod['id'])).fetchall()
    shows = []
    for r in rows:
        st = _rc_ticket_stats(conn, r['source_rc_production_id'])
        if not st['capacity'] or not st['paid_sold'] or not st['last_performance'] or st['last_performance'] >= today_s:
            continue
        shows.append({'name': r['name'], 'season': r['season'], 'paid_sold': st['paid_sold'], 'capacity': st['capacity'],
                      'pct': round(st['paid_sold'] / st['capacity'] * 100, 1), 'avg_price': st['avg_sold_price']})
        if len(shows) >= limit:
            break
    avg = round(sum(x['pct'] for x in shows) / len(shows), 1) if shows else None
    return {'shows': shows, 'avg_pct': avg, 'category': category}


def _sell_through_for(conn, prod):
    """The sell-through % to plan with: what was set on this show, else the
    comparable average. Returns (pct or None, source, comparables)."""
    comps = _comparable_sell_through(conn, prod)
    if prod.get('expected_sell_through') not in (None, ''):
        return float(prod['expected_sell_through']), 'set', comps
    if comps['avg_pct'] is not None:
        return comps['avg_pct'], 'comparable', comps
    return None, 'none', comps


def _ticket_basis(prod, sell_estimate, history):
    """Which ticket figure the revenue estimate uses: what was chosen on this
    show, else sell-through x full house when we have it, else the average of
    past shows' ticket sales, else a full house."""
    chosen = prod.get('ticket_estimate_basis')
    if chosen == 'past_average' and history.get('avg_tickets'):
        return 'past_average'
    if chosen == 'sell_through' and sell_estimate:
        return 'sell_through'
    if sell_estimate:
        return 'sell_through'
    if history.get('avg_tickets'):
        return 'past_average'
    return 'full_house'

@app.route('/api/productions/<int:pid>/ticket-goal', methods=['GET'])
def get_ticket_goal_data(pid):
    """Ticket pricing, house size and how full comparable shows got, for the
    break-even / ticket-goal tools. Costs and other revenue are worked out on
    the page from the show's budget and revenue lines."""
    err = require_auth()
    if err: return err
    conn = get_db()
    prod = conn.execute('SELECT * FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    if not prod:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    prod = dict(prod)
    rc_id = prod.get('source_rc_production_id')
    out = _rc_ticket_stats(conn, rc_id)
    out['linked'] = bool(rc_id)
    pct, source, comps = _sell_through_for(conn, prod)
    out['sell_through'] = {'pct': pct, 'source': source, 'comparables': comps['shows'],
                           'comparable_avg_pct': comps['avg_pct'], 'category': comps['category']}
    out['est_ticket_sales'] = prod.get('est_ticket_sales') or 0
    out['est_concessions'] = prod.get('est_concessions') or 0
    out['past_revenue'] = past_revenue_history(conn, prod)
    out['ticket_basis_chosen'] = prod.get('ticket_estimate_basis')
    out['rising_stars'] = _is_rising_stars_category(prod.get('category'))
    conn.close()
    return jsonify(out)


@app.route('/api/productions/<int:pid>/expected-sell-through', methods=['PUT'])
def set_expected_sell_through(pid):
    """Set (or clear, with null) the % of the house this show plans to sell.
    Producers and production admins; locked once the budget is approved
    (and, while approval is pending, open only to the approvers)."""
    u, err = None, require_auth()
    if err: return err
    u = current_user()
    conn = get_db()
    prod = conn.execute('SELECT * FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    if not prod:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    prod = dict(prod)
    is_producer = conn.execute('''SELECT 1 FROM bb_production_members WHERE production_id=%s AND user_id=%s
        AND member_role='producer' ''', (pid, u['id'])).fetchone()
    if u['role'] not in PRODUCTION_ADMIN_ROLES and not is_producer:
        conn.close(); return jsonify({'error': 'Not allowed'}), 403
    if prod.get('board_approved'):
        conn.close(); return jsonify({'error': 'The budget is already approved'}), 409
    # While approval is pending only the approvers can still adjust it.
    if prod.get('budget_approval_status') == 'pending_approval' and u['role'] not in PRODUCTION_ADMIN_ROLES:
        conn.close(); return jsonify({'error': 'Locked while approval is pending'}), 409
    body = request.json or {}
    if 'basis' in body:
        b = body.get('basis')
        if b not in (None, '', 'sell_through', 'past_average'):
            conn.close(); return jsonify({'error': 'Unknown basis'}), 400
        conn.execute('UPDATE bb_productions SET ticket_estimate_basis=%s WHERE id=%s', (b or None, pid))
        if 'pct' not in body:
            conn.commit(); conn.close()
            log_action(u['id'], 'set_ticket_estimate_basis', 'production', pid, str(b))
            return jsonify({'ok': True, 'basis': b or None})
    v = body.get('pct')
    if v in (None, ''):
        val = None
    else:
        try:
            val = float(v)
        except (TypeError, ValueError):
            conn.close(); return jsonify({'error': 'Enter a percentage'}), 400
        if not (1 <= val <= 100):
            conn.close(); return jsonify({'error': 'Use a percentage from 1 to 100'}), 400
    conn.execute('UPDATE bb_productions SET expected_sell_through=%s WHERE id=%s', (val, pid))
    conn.commit(); conn.close()
    log_action(u['id'], 'set_expected_sell_through', 'production', pid, str(val))
    return jsonify({'ok': True, 'pct': val})

@app.route('/api/productions/<int:pid>/rc-studio-schedule', methods=['GET'])
def get_rc_studio_schedule(pid):
    """What the RoleCall calendar says this show uses the studio for — the
    events counted, what was left out and why — so the Budget Approval tab
    can show its work and re-pull the hours/weeks."""
    err = require_auth()
    if err: return err
    conn = get_db()
    prod = conn.execute('SELECT source_rc_production_id FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    rc_id = prod and prod['source_rc_production_id']
    sched = _rc_production_rehearsal_schedule(conn, rc_id) if rc_id else None
    rc_name = None
    if rc_id:
        try:
            r = conn.execute('SELECT name FROM productions WHERE id=%s', (rc_id,)).fetchone()
            rc_name = r['name'] if r else None
        except Exception:
            conn.rollback()
    conn.close()
    if not sched:
        return jsonify({'linked': False})
    sched['linked'] = True
    sched['rc_production_id'] = rc_id
    sched['rc_production_name'] = rc_name
    sched['rc_production_found'] = rc_name is not None
    return jsonify(sched)

@app.route('/api/productions/<int:pid>/rehearsal-schedule', methods=['PUT'])
def update_rehearsal_schedule(pid):
    """Edit the rehearsal cadence used to charge the show for studio use, and
    recompute the at-cost charge. Open to the production's own Producers too,
    not just PRODUCTION_ADMIN_ROLES — they can run the whole budget-request
    process, just not set the overall total budget number."""
    u = current_user()
    if not u: return jsonify({'error': 'Not authenticated'}), 401
    if u['role'] not in PRODUCTION_ADMIN_ROLES and not is_producer_of(u['id'], pid):
        return jsonify({'error': 'Insufficient permissions'}), 403
    d = request.json or {}
    conn = get_db()
    prod = conn.execute('SELECT * FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    if not prod:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    prod = dict(prod)
    if prod.get('hard_costs_locked'):
        conn.close(); return jsonify({'error': 'Hard costs are locked for this production'}), 409
    if prod.get('budget_approval_status') == 'pending_approval':
        conn.close(); return jsonify({'error': 'A budget approval request is pending review — wait for it to be approved or sent back before making changes'}), 409
    weekly_hours = float(d.get('rehearsal_weekly_hours') or 0)
    rehearsal_weeks = float(d.get('rehearsal_weeks') or 0)
    studio = _compute_studio_charge(conn, weekly_hours, rehearsal_weeks)
    conn.execute('''UPDATE bb_productions SET rehearsal_weekly_hours=%s, rehearsal_weeks=%s,
        studio_charge=%s WHERE id=%s''',
        (weekly_hours, rehearsal_weeks, studio['studio_charge'], pid))
    conn.commit(); conn.close()
    return jsonify({'ok': True, **studio})

@app.route('/api/productions/<int:pid>/hard-costs', methods=['PUT'])
def set_hard_costs(pid):
    """Sets License Cost + Venue Rate (the studio charge is already computed
    from the rehearsal schedule). Sum becomes hard_costs_total, which
    determines the remaining balance available for department allocations.
    Open to the production's own Producers too, not just
    PRODUCTION_ADMIN_ROLES — they can run the whole budget-request process,
    just not set the overall total budget number (that's set by whoever
    approves the request)."""
    u = current_user()
    if not u: return jsonify({'error': 'Not authenticated'}), 401
    if u['role'] not in PRODUCTION_ADMIN_ROLES and not is_producer_of(u['id'], pid):
        return jsonify({'error': 'Insufficient permissions'}), 403
    d = request.json or {}
    conn = get_db()
    prod = conn.execute('SELECT * FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    if not prod:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    prod = dict(prod)
    if prod.get('board_approved'):
        conn.close(); return jsonify({'error': 'Budget is already board-approved and locked'}), 409
    if prod.get('budget_approval_status') == 'pending_approval':
        conn.close(); return jsonify({'error': 'A budget approval request is pending review — wait for it to be approved or sent back before making changes'}), 409
    license_cost = float(d.get('license_cost', prod.get('license_cost') or 0))
    venue_rate = float(d.get('venue_rate', prod.get('venue_rate') or 0))
    est_concessions = float(d.get('est_concessions', prod.get('est_concessions') or 0))
    est_enrollment = float(d.get('est_enrollment', prod.get('est_enrollment') or 0))
    est_program_ads = float(d.get('est_program_ads', prod.get('est_program_ads') or 0) or 0)
    est_sponsorships = float(d.get('est_sponsorships', prod.get('est_sponsorships') or 0) or 0)
    hard_costs_total = round(license_cost + venue_rate + (prod.get('studio_charge') or 0), 2)
    conn.execute('''UPDATE bb_productions SET license_cost=%s, venue_rate=%s, est_concessions=%s,
        est_enrollment=%s, est_program_ads=%s, est_sponsorships=%s, hard_costs_total=%s WHERE id=%s''',
        (license_cost, venue_rate, est_concessions, est_enrollment, est_program_ads, est_sponsorships, hard_costs_total, pid))
    if prod.get('board_approved'):
        ensure_hard_cost_budgets(conn, dict(prod, license_cost=license_cost, venue_rate=venue_rate))
    conn.commit(); conn.close()
    return jsonify({'ok': True, 'hard_costs_total': hard_costs_total})

@app.route('/api/productions/<int:pid>/request-budget-approval', methods=['POST'])
def request_budget_approval(pid):
    """Submits the current hard costs for review by a Resident Producer,
    Treasurer, or President. Doesn't set or lock anything financial — it just
    flags the production as awaiting a decision. Open to the production's own
    Producers, not just PRODUCTION_ADMIN_ROLES: they can run this whole
    process, they just can't set the overall total budget number — that's
    entered by whoever approves the request."""
    u = current_user()
    if not u: return jsonify({'error': 'Not authenticated'}), 401
    if u['role'] not in PRODUCTION_ADMIN_ROLES and not is_producer_of(u['id'], pid):
        return jsonify({'error': 'Insufficient permissions'}), 403
    conn = get_db()
    prod = conn.execute('SELECT * FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    if not prod:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    prod = dict(prod)
    if prod.get('board_approved'):
        conn.close(); return jsonify({'error': 'This budget is already approved'}), 409
    status = prod.get('budget_approval_status') or 'draft'
    if status == 'pending_approval':
        conn.close(); return jsonify({'error': 'A request is already pending review'}), 409
    if not prod.get('hard_costs_total'):
        conn.close(); return jsonify({'error': 'Save hard costs before requesting approval'}), 400
    # Optional: the total the producer is asking for (from the budget planner).
    req_total = (request.json or {}).get('requested_total') if request.is_json else None
    if req_total in ('', None):
        req_total = None
    else:
        try:
            req_total = round(float(req_total), 2)
        except (TypeError, ValueError):
            conn.close(); return jsonify({'error': 'Requested total must be a number'}), 400
        if req_total < (prod.get('hard_costs_total') or 0):
            conn.close(); return jsonify({'error': f"The total can't be less than the hard costs (${(prod.get('hard_costs_total') or 0):,.2f})"}), 400
    prod['budget_requested_total'] = req_total
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn.execute('''UPDATE bb_productions SET budget_approval_status='pending_approval',
        budget_requested_by=%s, budget_requested_at=%s, budget_requested_total=%s WHERE id=%s''', (u['id'], now, req_total, pid))
    conn.commit(); conn.close()
    log_action(u['id'], 'requested_budget_approval', 'production', pid, prod.get('name',''))
    try:
        for approver in get_budget_approver_emails():
            send_email(approver['email'], f'Budget approval requested: {prod.get("name","")}',
                email_html('Budget Approval Requested',
                    f'<p><strong>{u["name"]}</strong> has requested budget approval for <strong>{prod.get("name","")}</strong> ({prod.get("season","")}).</p>'
                    f'<p>Hard costs total: ${(prod.get("hard_costs_total") or 0):,.2f}</p>'
                    + (f'<p>Total budget requested: ${prod["budget_requested_total"]:,.2f}</p>' if prod.get('budget_requested_total') else '') +
                    '<p>Review it and either approve with a total budget, or send it back for adjustments.</p>',
                    'Review in BloomBooks', app_link('production', pid)))
    except Exception as e:
        app.logger.warning(f'Could not send budget-approval-requested email: {e}')
    return jsonify({'ok': True})

@app.route('/api/productions/<int:pid>/send-back-budget', methods=['POST'])
def send_back_budget(pid):
    """Resident Producer / Treasurer / President sends a pending budget
    request back for adjustments, with a required note explaining what needs
    to change. Notifies whoever requested approval."""
    err = require_auth(roles=list(BUDGET_APPROVER_ROLES))
    if err: return err
    u = current_user()
    d = request.json or {}
    note = (d.get('note') or '').strip()
    if not note:
        return jsonify({'error': 'Please provide a note explaining what needs to change'}), 400
    conn = get_db()
    prod = conn.execute('SELECT * FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    if not prod:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    prod = dict(prod)
    if prod.get('budget_approval_status') != 'pending_approval':
        conn.close(); return jsonify({'error': 'This production has no pending budget request'}), 409
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn.execute('''UPDATE bb_productions SET budget_approval_status='sent_back',
        budget_sent_back_note=%s, budget_sent_back_at=%s WHERE id=%s''', (note, now, pid))
    conn.commit()
    log_action(u['id'], 'sent_back_budget', 'production', pid, note)
    requester = get_user_email(prod.get('budget_requested_by')) if prod.get('budget_requested_by') else None
    if requester:
        try:
            send_email(requester['email'], f'Changes needed: {prod.get("name","")} budget',
                email_html('Changes Needed on Your Budget Request',
                    f'<p>Your budget approval request for <strong>{prod.get("name","")}</strong> has been sent back for adjustments by <strong>{u["name"]}</strong>.</p>'
                    f'<p><strong>What needs to change:</strong> {note}</p>'
                    '<p>Update the hard costs and resubmit when ready.</p>',
                    'View in BloomBooks', app_link('production', pid)))
        except Exception as e:
            app.logger.warning(f'Could not send budget-sent-back email: {e}')
    conn.close()
    return jsonify({'ok': True})

@app.route('/api/productions/<int:pid>/board-approve', methods=['POST'])
def board_approve_production(pid):
    """Resident Producer / Treasurer / President approves the overall number:
    total budget minus hard costs = the remaining balance available for
    department allocations. Locks hard costs and the total budget against
    further changes. Requires a pending request — this isn't a self-serve
    action for whoever set up the hard costs."""
    err = require_auth(roles=list(BUDGET_APPROVER_ROLES))
    if err: return err
    u = current_user()
    d = request.json or {}
    conn = get_db()
    prod = conn.execute('SELECT * FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    if not prod:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    prod = dict(prod)
    if prod.get('budget_approval_status') != 'pending_approval':
        conn.close(); return jsonify({'error': 'This production has no pending budget request to approve'}), 409
    total_budget = float(d.get('total_budget', prod.get('total_budget') or 0))
    if total_budget < (prod.get('hard_costs_total') or 0):
        conn.close(); return jsonify({'error': 'Total budget is less than the hard costs already set'}), 400
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    conn.execute('''UPDATE bb_productions SET total_budget=%s, hard_costs_locked=1,
        board_approved=1, board_approved_at=%s, board_approved_by=%s,
        budget_approval_status='approved' WHERE id=%s''',
        (total_budget, now, u['id'], pid))
    ensure_hard_cost_budgets(conn, prod)
    conn.commit()
    log_action(u['id'], 'board_approved_production', 'production', pid, f'Total budget ${total_budget:,.2f}')
    requester = get_user_email(prod.get('budget_requested_by')) if prod.get('budget_requested_by') else None
    if requester:
        try:
            send_email(requester['email'], f'Budget approved: {prod.get("name","")}',
                email_html('Budget Approved',
                    f'<p>Your budget request for <strong>{prod.get("name","")}</strong> has been approved by <strong>{u["name"]}</strong>.</p>'
                    f'<p>Total budget: ${total_budget:,.2f}</p>'
                    '<p>You can now allocate the remaining balance across departments.</p>',
                    'View in BloomBooks', app_link('production', pid)))
        except Exception as e:
            app.logger.warning(f'Could not send budget-approved email: {e}')
    conn.close()
    return jsonify({'ok': True, 'remaining_balance': round(total_budget - (prod.get('hard_costs_total') or 0), 2)})

@app.route('/api/productions/<int:pid>/suggested-allocations', methods=['GET'])
def get_suggested_allocations(pid):
    """Suggested department split of the remaining balance (after hard costs).
    Prefers the blended department mix from comparable same-category shows
    (see _historical_department_mix); falls back to a generic starter split
    only when there's no usable history yet. Purely advisory — edit, remove,
    or add lines before actually creating the budgets via POST /allocations."""
    u = current_user()
    if not u: return jsonify({'error': 'Not authenticated'}), 401
    if u['role'] not in PRODUCTION_ADMIN_ROLES and not is_producer_of(u['id'], pid):
        return jsonify({'error': 'Insufficient permissions'}), 403
    conn = get_db()
    prod = conn.execute('SELECT * FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    if not prod:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    prod = dict(prod)
    remaining = round((prod.get('total_budget') or 0) - (prod.get('hard_costs_total') or 0), 2)
    mix, used_shows = _historical_department_mix(conn, prod.get('category'), pid)
    conn.close()
    if mix:
        suggestions = sorted(
            [{'name': name, 'amount': round(remaining * pct, 2)} for name, pct in mix.items()],
            key=lambda s: -s['amount'])
        source = 'historical'
    else:
        suggestions = [{'name': name, 'amount': round(remaining * pct, 2)} for name, pct in SUGGESTED_DEPARTMENT_SPLIT]
        source = 'default'
        used_shows = []
    return jsonify({'remaining_balance': remaining, 'suggestions': suggestions, 'source': source, 'based_on': used_shows})

@app.route('/api/productions/<int:pid>/allocations', methods=['POST'])
def create_allocations(pid):
    """Turn a (possibly edited) list of department lines into real bb_budgets
    rows for the production. Requires board approval first. Open to the
    production's own Producers too, not just PRODUCTION_ADMIN_ROLES — same
    reasoning as the rest of the budget-request process."""
    u = current_user()
    if not u: return jsonify({'error': 'Not authenticated'}), 401
    if u['role'] not in PRODUCTION_ADMIN_ROLES and not is_producer_of(u['id'], pid):
        return jsonify({'error': 'Insufficient permissions'}), 403
    d = request.json or {}
    allocations = d.get('allocations') or []
    if not allocations:
        return jsonify({'error': 'At least one allocation is required'}), 400
    conn = get_db()
    prod = conn.execute('SELECT * FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    if not prod:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    prod = dict(prod)
    if not prod.get('board_approved'):
        conn.close(); return jsonify({'error': 'Board must approve the overall budget before allocating departments'}), 409
    remaining = round((prod.get('total_budget') or 0) - (prod.get('hard_costs_total') or 0), 2)
    requested = round(sum(float(a.get('amount') or 0) for a in allocations), 2)
    if requested > remaining + 0.01:
        conn.close()
        return jsonify({'error': f'Allocations total ${requested:,.2f}, which exceeds the ${remaining:,.2f} remaining balance'}), 400
    created = []
    for a in allocations:
        name = (a.get('name') or '').strip()
        amount = float(a.get('amount') or 0)
        if not name:
            continue
        conn.execute('INSERT INTO bb_budgets (name,area,season,total_amount,production_id) VALUES (%s,%s,%s,%s,%s)',
                     (name, name, prod.get('season',''), amount, pid))
        created.append({'name': name, 'amount': amount})
    conn.commit(); conn.close()
    log_action(u['id'], 'created_budget_allocations', 'production', pid, f'{len(created)} department budgets')
    return jsonify({'ok': True, 'created': created})

@app.route('/api/productions/<int:pid>/revenue-forecast', methods=['GET'])
def get_revenue_forecast(pid):
    """Forecasted Revenue = average actual revenue of the last 3 completed
    productions in the same category (RS, MS, etc.) — distinct from Expected
    Revenue, which is this show's own revenue-line entries. Also returns each
    comparable show's actual spend and net (revenue − spend), and the
    resulting average — the basis for the Forecast tab's gross-ask-vs-net-ask
    framing."""
    err = require_auth()
    if err: return err
    u = current_user()
    if u['role'] not in PRODUCTION_ADMIN_ROLES and not is_producer_of(u['id'], pid):
        return jsonify({'error': 'Insufficient permissions'}), 403
    conn = get_db()
    prod = conn.execute('SELECT * FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    if not prod:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    prod = dict(prod)
    category = prod.get('category')
    if not category:
        conn.close()
        return jsonify({'forecasted_revenue': None, 'forecasted_expenses': None, 'forecasted_net': None,
                         'basis': [], 'note': 'This show has no category set, so there is nothing comparable to average.'})
    comps = comparable_shows(conn, category, pid, limit=3)
    basis = []
    for c in comps:
        rev = conn.execute('SELECT COALESCE(SUM(actual),0) AS actual FROM bb_production_revenue WHERE production_id=%s', (c['id'],)).fetchone()
        actual = rev['actual'] or 0
        rc_line = rolecall_revenue_line(conn, c['id'])
        if rc_line:
            actual += rc_line['actual']
        try:
            _te, t_act, t_any = rolecall_ticket_totals(conn, c['id'])
            if t_any:
                actual += t_act
        except Exception:
            pass
        spent_row = conn.execute('SELECT COALESCE(SUM(spent),0) AS spent FROM bb_budgets WHERE production_id=%s', (c['id'],)).fetchone()
        spent = round(spent_row['spent'] or 0, 2)
        actual = round(actual, 2)
        basis.append({'id': c['id'], 'name': c['name'], 'season': c['season'],
                       'actual_revenue': actual, 'actual_expenses': spent, 'net': round(actual - spent, 2)})
    conn.close()
    forecasted_revenue = round(sum(b['actual_revenue'] for b in basis) / len(basis), 2) if basis else None
    forecasted_expenses = round(sum(b['actual_expenses'] for b in basis) / len(basis), 2) if basis else None
    forecasted_net = round(sum(b['net'] for b in basis) / len(basis), 2) if basis else None
    return jsonify({'forecasted_revenue': forecasted_revenue, 'forecasted_expenses': forecasted_expenses,
                     'forecasted_net': forecasted_net, 'basis': basis,
                     'note': None if len(basis) == 3 else f'Only {len(basis)} comparable show(s) on record — average may not be reliable yet.'})

def _is_rising_stars_category(category):
    """Enrollment revenue only makes sense for Rising Stars-style programming,
    not Mainstage — used to decide whether live RoleCall enrollment revenue
    counts toward the suggested total budget."""
    if not category:
        return False
    c = category.strip().lower()
    return c == 'rs' or 'rising' in c

# ─── Concessions purchasing estimator ─────────────────────────────────────────
# Rule of thumb: buy snacks for ~40% of the audience and drinks for ~50%.
# Audience = tickets sold (+ comps) from RoleCall. Only meaningful close to
# opening, so the estimate can't be applied until CONC_WINDOW_DAYS before the
# first performance — earlier, ticket counts are too low to buy from.
CONC_WINDOW_DAYS     = 10
CONC_DEFAULT_SNACK   = 0.40
CONC_DEFAULT_DRINK   = 0.50
CONC_DEPARTMENT_NAME = 'Concessions'

def _conc_can_manage(u, pid):
    return u and (u['role'] in PRODUCTION_ADMIN_ROLES or is_producer_of(u['id'], pid))

def _conc_days_until(first_perf):
    if not first_perf:
        return None
    try:
        d = datetime.strptime(str(first_perf)[:10], '%Y-%m-%d').date()
    except ValueError:
        return None
    return (d - date.today()).days

def _conc_rolecall_audience(conn, pid, fresh=False):
    """Tickets sold + comps from RoleCall, or None if not linked/unavailable."""
    link = get_rolecall_link(conn, pid)
    if not link:
        return None
    fin = fetch_rolecall_financials(link['rc_production_id'], fresh=fresh)
    if not fin:
        return None
    ct = fin.get('counts') or {}
    sold, comps = int(ct.get('tickets_sold') or 0), int(ct.get('comps') or 0)
    return {'tickets_sold': sold, 'comps': comps, 'as_of': (fin.get('as_of') or '')[:16].replace('T', ' ')}

def _rc_performance_dates(conn, pid, fresh=False):
    """Performance dates from RoleCall's ticketing setup (its performances
    table), via the same financials API as ticket sales. Accepts either
      "performances": [{"date": "YYYY-MM-DD", ...}, ...]   (also "starts_at")
    or a bare "first_performance_date". Returns sorted ISO dates ([] if none)."""
    link = get_rolecall_link(conn, pid)
    if not link:
        return []
    fin = fetch_rolecall_financials(link['rc_production_id'], fresh=fresh) or {}
    dates = []
    for perf in fin.get('performances') or []:
        if isinstance(perf, dict) and (perf.get('status') or '').lower() == 'cancelled':
            continue   # RoleCall lists cancelled performances too; they don't open the show
        raw = (perf.get('date') or perf.get('performance_date') or perf.get('starts_at') or '') if isinstance(perf, dict) else str(perf)
        if _conc_days_until(raw) is not None:
            dates.append(str(raw)[:10])
    if not dates and _conc_days_until(fin.get('first_performance_date')) is not None:
        dates.append(str(fin['first_performance_date'])[:10])
    return sorted(set(dates))

def _conc_first_performance(conn, p, fresh=False):
    """(date, source, rolecall_dates). A date typed in BloomBooks overrides
    RoleCall; otherwise RoleCall's earliest performance is used."""
    rc_dates = _rc_performance_dates(conn, p['id'], fresh=fresh)
    if p.get('first_performance_date'):
        return p['first_performance_date'], 'manual', rc_dates
    if rc_dates:
        return rc_dates[0], 'rolecall', rc_dates
    return None, None, rc_dates

def _conc_plan_lines(plan, items_by_id, audience, snack_pct, drink_pct):
    """Turn a show's shopping plan into lines: how many of each checked item
    to buy (the category's count split evenly unless a quantity was typed),
    the listing picked for it, packs needed, and cost."""
    chosen = {}
    for sid, cfg in ((plan or {}).get('items') or {}).items():
        try: iid = int(sid)
        except (TypeError, ValueError): continue
        if cfg.get('on') and iid in items_by_id:
            chosen[iid] = cfg
    targets = {'snack': math.ceil(audience * snack_pct), 'drink': math.ceil(audience * drink_pct)}
    lines = []
    for cat in ('snack', 'drink'):
        ids = sorted([i for i in chosen if items_by_id[i]['category'] == cat],
                     key=lambda i: (items_by_id[i].get('sort_order') or 0, i))
        fixed = sum(int(chosen[i]['qty']) for i in ids if chosen[i].get('qty') not in (None, ''))
        auto = [i for i in ids if chosen[i].get('qty') in (None, '')]
        left = max(0, targets[cat] - fixed)
        for n, iid in enumerate(ids):
            cfg = chosen[iid]
            if cfg.get('qty') not in (None, ''):
                qty = max(0, int(cfg['qty']))
            else:
                k = auto.index(iid)
                qty = left // len(auto) + (1 if k < left % len(auto) else 0)
            pick = cfg.get('pick') or {}
            try:
                price, units = float(pick.get('price') or 0), int(pick.get('units') or 0)
            except (TypeError, ValueError):
                price, units = 0, 0
            packs = math.ceil(qty / units) if units > 0 and qty > 0 else 0
            lines.append({'item_id': iid, 'name': items_by_id[iid]['name'], 'category': cat, 'qty': qty,
                          'auto_qty': cfg.get('qty') in (None, ''), 'pick': pick if units > 0 and price > 0 else None,
                          'packs': packs, 'cost': round(packs * price, 2)})
    return lines, targets

def _conc_calc(audience, snack_pct, drink_pct, snack_cost, drink_cost):
    snack_units = math.ceil(audience * snack_pct)
    drink_units = math.ceil(audience * drink_pct)
    snack_total = round(snack_units * snack_cost, 2)
    drink_total = round(drink_units * drink_cost, 2)
    return {'audience': audience, 'snack_pct': snack_pct, 'drink_pct': drink_pct,
            'snack_unit_cost': snack_cost, 'drink_unit_cost': drink_cost,
            'snack_units': snack_units, 'drink_units': drink_units,
            'snack_total': snack_total, 'drink_total': drink_total,
            'total': round(snack_total + drink_total, 2)}

@app.route('/api/productions/<int:pid>/concessions-estimate', methods=['GET'])
def get_concessions_estimate(pid):
    u = current_user()
    if not u: return jsonify({'error': 'Not authenticated'}), 401
    conn = get_db()
    p = conn.execute('SELECT * FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    if not p: conn.close(); return jsonify({'error': 'Not found'}), 404
    p = dict(p)
    # Unit costs default to whatever the most recent other show used
    last = conn.execute('''SELECT conc_snack_unit_cost, conc_drink_unit_cost FROM bb_productions
                           WHERE id!=%s AND conc_snack_unit_cost IS NOT NULL
                           ORDER BY conc_estimated_at DESC NULLS LAST, id DESC LIMIT 1''', (pid,)).fetchone()
    last = dict(last) if last else {}
    dept = conn.execute('''SELECT id, total_amount, spent FROM bb_budgets
                           WHERE production_id=%s AND is_active=1 AND LOWER(name)=LOWER(%s) LIMIT 1''',
                        (pid, CONC_DEPARTMENT_NAME)).fetchone()
    dept = dict(dept) if dept else None
    if dept:
        dept['pending'] = pending_by_budget(conn).get(dept['id'], 0)
    alloc = conn.execute('SELECT COALESCE(SUM(total_amount),0) AS t FROM bb_budgets WHERE production_id=%s AND is_active=1' + DEPT_ONLY,
                         (pid,)).fetchone()['t']
    unallocated = round((p.get('total_budget') or 0) - (p.get('hard_costs_total') or 0) - float(alloc or 0), 2)
    fresh = request.args.get('refresh') == '1'
    aud = _conc_rolecall_audience(conn, pid, fresh=fresh)
    first_perf, first_src, rc_dates = _conc_first_performance(conn, p, fresh=fresh)
    linked = bool(get_rolecall_link(conn, pid))
    conn.close()
    days = _conc_days_until(first_perf)
    return jsonify({
        'first_performance_date': first_perf,
        'first_performance_source': first_src,
        'manual_first_performance_date': p.get('first_performance_date'),
        'rolecall_performance_dates': rc_dates,
        'rolecall_linked': linked,
        'days_until': days,
        'window_days': CONC_WINDOW_DAYS,
        'window_open': days is not None and days <= CONC_WINDOW_DAYS,
        'rolecall': aud,
        'snack_pct': p.get('conc_snack_pct') if p.get('conc_snack_pct') is not None else CONC_DEFAULT_SNACK,
        'drink_pct': p.get('conc_drink_pct') if p.get('conc_drink_pct') is not None else CONC_DEFAULT_DRINK,
        'snack_unit_cost': p.get('conc_snack_unit_cost') if p.get('conc_snack_unit_cost') is not None else last.get('conc_snack_unit_cost'),
        'drink_unit_cost': p.get('conc_drink_unit_cost') if p.get('conc_drink_unit_cost') is not None else last.get('conc_drink_unit_cost'),
        'last_estimate': json.loads(p['conc_estimate_json']) if p.get('conc_estimate_json') else None,
        'plan': json.loads(p['conc_plan_json']) if p.get('conc_plan_json') else None,
        'last_estimated_at': p.get('conc_estimated_at'),
        'department': dept,
        'unallocated': unallocated,
        'budget_approved': bool(p.get('board_approved')),
        'can_manage': _conc_can_manage(u, pid),
    })

@app.route('/api/productions/<int:pid>/concessions-estimate', methods=['PUT'])
def save_concessions_settings(pid):
    """Save the first performance date and the estimator's assumptions.
    Allowed any time — only applying the estimate is held to the window."""
    u = current_user()
    if not _conc_can_manage(u, pid): return jsonify({'error': 'Insufficient permissions'}), 403
    d = request.json or {}
    fields, vals = [], []
    if 'first_performance_date' in d:
        fp = (d.get('first_performance_date') or '').strip() or None
        if fp and _conc_days_until(fp) is None:
            return jsonify({'error': 'Use a valid date'}), 400
        fields.append('first_performance_date=%s'); vals.append(fp)
    if 'plan' in d:
        fields.append('conc_plan_json=%s'); vals.append(json.dumps(d['plan'] or {}))
    for k in ('snack_pct', 'drink_pct', 'snack_unit_cost', 'drink_unit_cost'):
        if k in d and d[k] not in (None, ''):
            try: v = float(d[k])
            except (TypeError, ValueError): return jsonify({'error': f'Invalid {k}'}), 400
            if v < 0: return jsonify({'error': 'Values can\'t be negative'}), 400
            fields.append(f'conc_{k}=%s'); vals.append(v)
    if fields:
        conn = get_db()
        conn.execute(f'UPDATE bb_productions SET {",".join(fields)} WHERE id=%s', vals + [pid])
        conn.commit(); conn.close()
    return jsonify({'ok': True})

@app.route('/api/productions/<int:pid>/concessions-estimate/apply', methods=['POST'])
def apply_concessions_estimate(pid):
    """Run the estimate and set the show's Concessions department budget to
    it (creating the department if needed). Only within the window before the
    first performance, and within the show's unallocated balance."""
    u = current_user()
    if not _conc_can_manage(u, pid): return jsonify({'error': 'Insufficient permissions'}), 403
    d = request.json or {}
    conn = get_db()
    p = conn.execute('SELECT * FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    if not p: conn.close(); return jsonify({'error': 'Not found'}), 404
    p = dict(p)
    if not p.get('board_approved'):
        conn.close(); return jsonify({'error': 'The show budget must be approved before setting department budgets'}), 400
    first_perf, _, _ = _conc_first_performance(conn, p)
    days = _conc_days_until(first_perf)
    if days is None:
        conn.close(); return jsonify({'error': 'No first performance date yet — add performances in RoleCall ticketing, or enter the date here'}), 400
    if days > CONC_WINDOW_DAYS:
        conn.close(); return jsonify({'error': f'Too early — the estimator opens {CONC_WINDOW_DAYS} days before the first performance ({days - CONC_WINDOW_DAYS} more day{"s" if days - CONC_WINDOW_DAYS != 1 else ""}).'}), 400
    try:
        audience   = int(d.get('audience') or 0)
        snack_pct  = float(d.get('snack_pct', CONC_DEFAULT_SNACK))
        drink_pct  = float(d.get('drink_pct', CONC_DEFAULT_DRINK))
        snack_cost = float(d.get('snack_unit_cost') or 0)
        drink_cost = float(d.get('drink_unit_cost') or 0)
    except (TypeError, ValueError):
        conn.close(); return jsonify({'error': 'Check the numbers and try again'}), 400
    if audience <= 0:
        conn.close(); return jsonify({'error': 'Enter how many people are expected'}), 400
    plan = d.get('plan')
    if plan and any((c or {}).get('on') for c in (plan.get('items') or {}).values()):
        # Shopping list: cost = packs of each picked product
        items_by_id = {r['id']: dict(r) for r in conn.execute('SELECT * FROM bb_concession_items').fetchall()}
        lines, targets = _conc_plan_lines(plan, items_by_id, audience, snack_pct, drink_pct)
        missing = [l['name'] for l in lines if l['qty'] > 0 and not l['pick']]
        if missing:
            conn.close(); return jsonify({'error': 'Pick a product (or enter a price) for: ' + ', '.join(missing)}), 400
        snack_total = round(sum(l['cost'] for l in lines if l['category'] == 'snack'), 2)
        drink_total = round(sum(l['cost'] for l in lines if l['category'] == 'drink'), 2)
        est = {'mode': 'shopping_list', 'audience': audience, 'snack_pct': snack_pct, 'drink_pct': drink_pct,
               'snack_units': targets['snack'], 'drink_units': targets['drink'], 'lines': lines,
               'snack_total': snack_total, 'drink_total': drink_total, 'total': round(snack_total + drink_total, 2)}
        conn.execute('UPDATE bb_productions SET conc_plan_json=%s WHERE id=%s', (json.dumps(plan), pid))
    else:
        if snack_cost <= 0 or drink_cost <= 0:
            conn.close(); return jsonify({'error': 'Check items to shop for, or enter a cost per snack and per drink'}), 400
        est = _conc_calc(audience, snack_pct, drink_pct, snack_cost, drink_cost)
        est['mode'] = 'averages'
    est['audience_source'] = d.get('audience_source') or 'manual'

    dept = conn.execute('''SELECT * FROM bb_budgets WHERE production_id=%s AND is_active=1
                           AND LOWER(name)=LOWER(%s) LIMIT 1''', (pid, CONC_DEPARTMENT_NAME)).fetchone()
    dept = dict(dept) if dept else None
    current = float(dept['total_amount']) if dept else 0.0
    alloc = conn.execute('SELECT COALESCE(SUM(total_amount),0) AS t FROM bb_budgets WHERE production_id=%s AND is_active=1' + DEPT_ONLY,
                         (pid,)).fetchone()['t']
    unallocated = round((p.get('total_budget') or 0) - (p.get('hard_costs_total') or 0) - float(alloc or 0), 2)
    if est['total'] - current > unallocated + 0.005:
        conn.close()
        return jsonify({'error': f"The estimate is {est['total'] - current:,.2f} more than this show has left to allocate "
                                 f"(${max(unallocated,0):,.2f}). Lower another department or ask for a budget increase.",
                        'estimate': est}), 400
    if dept and dept['spent'] and est['total'] < float(dept['spent']):
        conn.close(); return jsonify({'error': f"Concessions has already spent ${float(dept['spent']):,.2f}, more than this estimate.",
                                      'estimate': est}), 400
    now = datetime.now().isoformat()
    if dept:
        conn.execute('UPDATE bb_budgets SET total_amount=%s WHERE id=%s', (est['total'], dept['id']))
        bid = dept['id']
    else:
        conn.execute('''INSERT INTO bb_budgets (name,area,season,total_amount,production_id)
                        VALUES (%s,%s,%s,%s,%s)''',
                     (CONC_DEPARTMENT_NAME, CONC_DEPARTMENT_NAME, p.get('season') or '', est['total'], pid))
        bid = conn.execute('SELECT lastval() AS id').fetchone()['id']
    conn.execute('''UPDATE bb_productions SET conc_snack_pct=%s, conc_drink_pct=%s, conc_snack_unit_cost=%s,
                    conc_drink_unit_cost=%s, conc_estimate_json=%s, conc_estimated_at=%s WHERE id=%s''',
                 (snack_pct, drink_pct, snack_cost or None, drink_cost or None, json.dumps(est), now, pid))
    conn.commit(); conn.close()
    log_action(u['id'], 'applied_concessions_estimate', 'production', pid,
               f"{audience} people → ${est['total']:,.2f} (was ${current:,.2f})")
    return jsonify({'ok': True, 'estimate': est, 'budget_id': bid, 'previous': current})


# ─── Concessions price lookup (Claude + web search, store sites only) ─────────
# Finds current pack prices for our usual concessions items at the stores we
# shop, so "what we pay per snack/drink" isn't a guess. Every price must come
# with the store page it was found on; prices whose page didn't actually come
# back from the search are dropped. Runs in the background (it takes a minute
# or two) and results are kept, so it only needs re-running when prices move.
# Set on Railway:  ANTHROPIC_API_KEY  (and optionally ANTHROPIC_MODEL)
CONC_PRICE_STORES = [('Amazon', 'amazon.com'), ('Costco', 'costco.com'),
                     ('Target', 'target.com'), ('Walmart', 'walmart.com')]
CONC_PRICE_STALE_DAYS = 7
CONC_PRICE_MODEL = os.environ.get('ANTHROPIC_MODEL', 'claude-sonnet-5-5')

def _conc_store_for(url):
    host = (urlparse(url).hostname or '').lower()
    for name, dom in CONC_PRICE_STORES:
        if host == dom or host.endswith('.' + dom):
            return name
    return None

def _norm_url(url):
    pr = urlparse(url or '')
    return f"{(pr.hostname or '').lower().removeprefix('www.')}{pr.path.rstrip('/')}"

def _conc_price_prompt(items):
    stores = ', '.join(n for n, _ in CONC_PRICE_STORES)
    lines = '\n'.join(f'- id {i["id"]} ({i["category"]}): {i["name"]}' for i in items)
    return (
        "We run concessions for a community theater and buy supplies in bulk.\n"
        f"For each item below, search {stores} for the best-value listing a small theater would\n"
        "actually buy (a multipack or case, not a single unit and not a pallet): the lowest\n"
        "price per individual item at that store. Find up to one listing per store per item.\n\n"
        f"Items:\n{lines}\n\n"
        "Rules:\n"
        "- Only report a listing if the search results show its current price. Never estimate.\n"
        "- \"units\" is the number of individual servings the buyer gets (e.g. 30 bags, 24 bottles).\n"
        "- Use the exact product page URL from the search results.\n"
        "- Skip a store if you can't find a clear price and count there.\n\n"
        "When finished, reply with ONLY this JSON, no other text:\n"
        '{"items":[{"item_id":<id>,"listings":[{"store":"<store>","product":"<product name>",'
        '"price":<number>,"units":<integer>,"url":"<url>"}]}]}'
    )

CONC_PRICE_BATCH = 3   # items per Claude request — small enough to finish every search and still answer

def _extract_price_json(text):
    """Find the {"items": [...]} object in Claude's reply, even with prose or
    code fences around it."""
    dec = json.JSONDecoder()
    for m in re.finditer(r'\{\s*"items"\s*:', text or ''):
        try:
            obj, _ = dec.raw_decode(text, m.start())
            if isinstance(obj, dict) and isinstance(obj.get('items'), list):
                return obj
        except ValueError:
            continue
    return None

def _call_claude_price_search(items):
    """One Claude request (with follow-ups) for a small batch of items.
    Returns (parsed_json, seen_urls). Raises with a specific reason if no
    usable answer comes back."""
    key = os.environ.get('ANTHROPIC_API_KEY', '').strip()
    headers = {'x-api-key': key, 'anthropic-version': '2023-06-01', 'content-type': 'application/json'}
    tools = [{'type': 'web_search_20250305', 'name': 'web_search',
              'max_uses': len(items) * len(CONC_PRICE_STORES) + 2,
              'allowed_domains': [d for _, d in CONC_PRICE_STORES]}]
    messages = [{'role': 'user', 'content': _conc_price_prompt(items)}]
    seen_urls, searches, search_errors = set(), 0, set()
    stop, last_text = None, ''
    nudged = False
    for _ in range(6):
        r = req_lib.post('https://api.anthropic.com/v1/messages', headers=headers, timeout=170,
                         json={'model': CONC_PRICE_MODEL, 'max_tokens': 8000,
                               'messages': messages, 'tools': tools})
        if r.status_code != 200:
            raise RuntimeError(f'Claude API error {r.status_code}: {r.text[:300]}')
        data = r.json()
        stop = data.get('stop_reason')
        text = ''
        for b in data.get('content', []):
            t = b.get('type')
            if t == 'server_tool_use':
                searches += 1
            elif t == 'web_search_tool_result':
                c = b.get('content')
                if isinstance(c, list):
                    for res in c:
                        if res.get('url'):
                            seen_urls.add(_norm_url(res['url']))
                elif isinstance(c, dict) and c.get('error_code'):
                    search_errors.add(c['error_code'])
            elif t == 'text':
                text += b.get('text', '')
                for cit in b.get('citations') or []:
                    if cit.get('url'):
                        seen_urls.add(_norm_url(cit['url']))
        last_text = text or last_text
        found = _extract_price_json(text)
        if found is not None:
            return found, seen_urls
        messages.append({'role': 'assistant', 'content': data['content']})
        if stop == 'pause_turn':
            continue          # long search turn — let it keep going
        if nudged:
            break
        # Ended (or ran out of room) without the JSON: ask for it from what it found
        messages.append({'role': 'user', 'content':
            'Please reply now with ONLY the JSON described above, using the listings you already found. '
            'Leave out anything you could not confirm. If you found nothing, reply {"items": []}.'})
        nudged = True
    why = f'stopped: {stop}, {searches} searches'
    if search_errors:
        why += ', search errors: ' + ', '.join(sorted(search_errors))
    snippet = (last_text or '').strip().replace('\n', ' ')[:160]
    raise RuntimeError(f'No price data came back ({why}).' + (f' Last reply: "{snippet}"' if snippet else ''))

def _conc_summarize(items, raw, seen_urls):
    by_id = {i['id']: dict(i, listings=[]) for i in items}
    dropped = 0
    for it in raw.get('items', []):
        try:
            target = by_id.get(int(it.get('item_id') or 0))
        except (TypeError, ValueError):
            target = None
        if not target:
            continue
        for L in it.get('listings') or []:
            try:
                price, units = float(L.get('price')), int(L.get('units'))
            except (TypeError, ValueError):
                dropped += 1; continue
            url = L.get('url') or ''
            store = _conc_store_for(url)
            # Must be one of our stores, and a page the search actually returned
            if not store or _norm_url(url) not in seen_urls or price <= 0 or units < 1:
                dropped += 1; continue
            per = round(price / units, 4)
            if per > 25:   # not a per-serving concessions price; something went wrong
                dropped += 1; continue
            target['listings'].append({'store': store, 'product': (L.get('product') or '')[:160],
                                       'price': round(price, 2), 'units': units,
                                       'per_unit': per, 'url': url})
    out, cat = [], {'snack': [], 'drink': []}
    for i in by_id.values():
        pers = [L['per_unit'] for L in i['listings']]
        i['typical'] = round(statistics.median(pers), 4) if pers else None
        i['cheapest'] = round(min(pers), 4) if pers else None
        if pers:
            cat.setdefault(i['category'], []).append(i)
        out.append(i)
    def avg(rows, k):
        vals = [r[k] for r in rows if r[k] is not None]
        return round(sum(vals) / len(vals), 2) if vals else None
    return {'items': out,
            'snack_avg': avg(cat['snack'], 'typical'), 'drink_avg': avg(cat['drink'], 'typical'),
            'snack_cheapest_avg': avg(cat['snack'], 'cheapest'), 'drink_cheapest_avg': avg(cat['drink'], 'cheapest'),
            'stores': [n for n, _ in CONC_PRICE_STORES], 'dropped': dropped, 'model': CONC_PRICE_MODEL}

def _run_price_lookup(lookup_id, items):
    """Search in small batches, saving each batch's prices as it finishes, so
    one slow or failed batch doesn't throw away the rest."""
    results, failures = [], []
    for k in range(0, len(items), CONC_PRICE_BATCH):
        batch = items[k:k + CONC_PRICE_BATCH]
        try:
            raw, seen = _call_claude_price_search(batch)
            summary = _conc_summarize(batch, raw, seen)
            now = datetime.now().isoformat()
            conn = get_db()
            for it in summary['items']:
                listings = sorted(it['listings'], key=lambda L: L['per_unit'])
                conn.execute('INSERT INTO bb_concession_item_prices (item_id, lookup_id, checked_at, listings_json) VALUES (%s,%s,%s,%s)',
                             (it['id'], lookup_id, now, json.dumps(listings)))
            conn.commit(); conn.close()
            results.extend(summary['items'])
        except Exception as e:
            app.logger.warning(f'Concessions price lookup {lookup_id}, items {[i["id"] for i in batch]} failed: {e}')
            failures.append(f'{", ".join(i["name"] for i in batch)}: {e}')
    conn = get_db()
    if results:
        conn.execute("UPDATE bb_concession_price_lookups SET status='done', finished_at=%s, result_json=%s, error=%s WHERE id=%s",
                     (datetime.now().isoformat(), json.dumps({'items': results}),
                      ('Some items failed — ' + ' | '.join(failures))[:900] if failures else None, lookup_id))
    else:
        conn.execute("UPDATE bb_concession_price_lookups SET status='failed', finished_at=%s, error=%s WHERE id=%s",
                     (datetime.now().isoformat(), (' | '.join(failures) or 'No results')[:900], lookup_id))
    conn.commit(); conn.close()

def _conc_price_user_ok(u):
    if not u:
        return False
    if u['role'] in PRODUCTION_ADMIN_ROLES:
        return True
    conn = get_db()
    r = conn.execute("SELECT 1 FROM bb_production_members WHERE user_id=%s AND member_role='producer' LIMIT 1",
                     (u['id'],)).fetchone()
    conn.close()
    return bool(r)

def _secs_since(iso):
    try:
        return (datetime.now() - datetime.fromisoformat(iso)).total_seconds()
    except Exception:
        return None

@app.route('/api/concessions/prices', methods=['GET'])
def get_concession_prices():
    """Latest listings for each item (cheapest per item first), plus whether a
    lookup is running and for which items."""
    u = current_user()
    if not u: return jsonify({'error': 'Not authenticated'}), 401
    conn = get_db()
    rows = conn.execute("""SELECT DISTINCT ON (item_id) item_id, checked_at, listings_json
                           FROM bb_concession_item_prices ORDER BY item_id, id DESC""").fetchall()
    newest = conn.execute('SELECT id, status, started_at, item_ids, error FROM bb_concession_price_lookups ORDER BY id DESC LIMIT 1').fetchone()
    conn.close()
    items = {}
    for r in rows:
        secs = _secs_since(r['checked_at'])
        age = int(secs // 86400) if secs is not None else None
        items[str(r['item_id'])] = {'checked_at': r['checked_at'], 'age_days': age,
                                    'stale': age is None or age >= CONC_PRICE_STALE_DAYS,
                                    'listings': json.loads(r['listings_json'] or '[]')}
    out = {'configured': bool(os.environ.get('ANTHROPIC_API_KEY', '').strip()),
           'stale_days': CONC_PRICE_STALE_DAYS, 'stores': [n for n, _ in CONC_PRICE_STORES],
           'items': items, 'running': False, 'running_item_ids': [], 'last_error': None}
    if newest:
        newest = dict(newest)
        secs = _secs_since(newest['started_at'])
        out['running'] = newest['status'] == 'running' and secs is not None and secs < 1500
        if out['running']:
            out['running_item_ids'] = json.loads(newest.get('item_ids') or '[]')
        if newest['status'] in ('failed', 'done') and newest.get('error'):
            out['last_error'] = newest['error']
    return jsonify(out)

@app.route('/api/concessions/prices/refresh', methods=['POST'])
def refresh_concession_prices():
    u = current_user()
    if not _conc_price_user_ok(u): return jsonify({'error': 'Insufficient permissions'}), 403
    if not os.environ.get('ANTHROPIC_API_KEY', '').strip():
        return jsonify({'error': "Price lookup isn't set up yet: add ANTHROPIC_API_KEY to BloomBooks in Railway."}), 400
    conn = get_db()
    running = conn.execute("""SELECT id, started_at FROM bb_concession_price_lookups
                              WHERE status='running' ORDER BY id DESC LIMIT 1""").fetchone()
    if running:
        secs = _secs_since(running['started_at'])
        if secs is not None and secs < 1500:
            conn.close(); return jsonify({'ok': True, 'running': True, 'id': running['id']})
    want = {int(x) for x in ((request.json or {}).get('item_ids') or []) if str(x).isdigit()}
    items = [dict(r) for r in conn.execute(
        'SELECT id, category, name FROM bb_concession_items WHERE is_active=1 ORDER BY category, sort_order, id').fetchall()]
    if want:
        items = [i for i in items if i['id'] in want]
    if not items:
        conn.close(); return jsonify({'error': 'Check at least one item to shop for first'}), 400
    conn.execute("INSERT INTO bb_concession_price_lookups (status, started_at, started_by, item_ids) VALUES ('running', %s, %s, %s)",
                 (datetime.now().isoformat(), u['id'], json.dumps([i['id'] for i in items])))
    lid = conn.execute('SELECT lastval() AS id').fetchone()['id']
    conn.commit(); conn.close()
    log_action(u['id'], 'concessions_price_lookup', 'concessions', lid, f'{len(items)} items')
    threading.Thread(target=_run_price_lookup, args=(lid, items), daemon=True).start()
    return jsonify({'ok': True, 'running': True, 'id': lid})

@app.route('/api/concessions/items', methods=['GET'])
def list_concession_items():
    if not current_user(): return jsonify({'error': 'Not authenticated'}), 401
    conn = get_db()
    rows = [dict(r) for r in conn.execute(
        'SELECT * FROM bb_concession_items WHERE is_active=1 ORDER BY category, sort_order, id').fetchall()]
    conn.close()
    return jsonify(rows)

@app.route('/api/concessions/items', methods=['POST'])
def add_concession_item():
    u = current_user()
    if not _conc_price_user_ok(u): return jsonify({'error': 'Insufficient permissions'}), 403
    d = request.json or {}
    name, cat = (d.get('name') or '').strip(), d.get('category')
    if not name or cat not in ('snack', 'drink'):
        return jsonify({'error': 'Give the item a name and pick snack or drink'}), 400
    conn = get_db()
    conn.execute('INSERT INTO bb_concession_items (category, name, sort_order) VALUES (%s,%s,%s)', (cat, name[:120], 999))
    conn.commit(); conn.close()
    log_action(u['id'], 'added_concession_item', 'concessions', None, f'{cat}: {name[:120]}')
    return jsonify({'ok': True})

@app.route('/api/concessions/items/<int:iid>', methods=['DELETE'])
def remove_concession_item(iid):
    u = current_user()
    if not _conc_price_user_ok(u): return jsonify({'error': 'Insufficient permissions'}), 403
    conn = get_db()
    conn.execute('UPDATE bb_concession_items SET is_active=0 WHERE id=%s', (iid,))
    conn.commit(); conn.close()
    log_action(u['id'], 'removed_concession_item', 'concessions', iid)
    return jsonify({'ok': True})

@app.route('/api/productions/<int:pid>/suggested-concessions', methods=['GET'])
def get_suggested_concessions(pid):
    """Historical average of comparable same-category shows' actual
    Concessions revenue (the Revenue tab line, not the expense department) —
    a starting point for the Estimated concessions revenue field. This is a
    one-time suggestion, not a live sync to anything on this show itself, so
    editing it later never gets overwritten by what the Revenue tab says."""
    err = require_auth(roles=list(PRODUCTION_ADMIN_ROLES))
    if err: return err
    conn = get_db()
    prod = conn.execute('SELECT category FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    if not prod:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    prod = conn.execute('SELECT * FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    # Same shows and average as the "What past shows took in" table, so the
    # two never disagree.
    hist = past_revenue_history(conn, dict(prod))
    suggested = hist['avg_concessions']
    used_shows = [x['name'] for x in hist['shows'] if x['concessions']]
    conn.close()
    return jsonify({'suggested': suggested, 'based_on': used_shows})

@app.route('/api/productions/<int:pid>/suggested-total-budget', methods=['GET'])
def get_suggested_total_budget(pid):
    """Suggested Total Budget = average of (a) this show's own estimated
    revenue (ticket sales + concessions + live RoleCall enrollment revenue,
    the last only for Rising Stars-category shows with a live RoleCall link)
    and (b) a scaled comparable figure from the last 3 same-category shows.
    That comparable is deliberately NOT a raw average of their budgets —
    a show that costs less to produce (lower venue/studio charge) or brings
    in less enrollment than past years shouldn't get pulled toward what
    bigger, higher-revenue years happened to be budgeted. Instead each
    comparable's own budget-to-revenue ratio is averaged, then applied to
    THIS show's own revenue estimate — so the comparable figure shrinks or
    grows proportionally with this show's actual scale instead of anchoring
    to unrelated historical dollar amounts. Falls back to a plain historical
    budget average only when this show has no revenue estimate to scale
    against yet. Purely a starting point — the Resident Producer can
    override it before presenting to the board."""
    err = require_auth(roles=list(PRODUCTION_ADMIN_ROLES))
    if err: return err
    conn = get_db()
    prod = conn.execute('SELECT * FROM bb_productions WHERE id=%s', (pid,)).fetchone()
    if not prod:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    prod = dict(prod)
    category = prod.get('category')

    # Ticket sales at a realistic sell-through, not a sold-out run. The
    # licensing-request estimate (price x seats x shows) is a full house; if
    # there isn't one, build the full-house figure from RoleCall ticketing.
    full_house = prod.get('est_ticket_sales') or 0
    full_house_source = 'licensing request' if full_house else None
    if not full_house and prod.get('source_rc_production_id'):
        st = _rc_ticket_stats(conn, prod['source_rc_production_id'])
        paid_types = [t['price'] for t in st['ticket_types'] if t['price'] > 0]
        if st['capacity'] and paid_types:
            full_house = round(st['capacity'] * (sum(paid_types) / len(paid_types)), 2)
            full_house_source = 'RoleCall ticket prices x seats'
    sell_pct, sell_source, sell_comps = _sell_through_for(conn, prod)
    sell_estimate = round(full_house * sell_pct / 100.0, 2) if (full_house and sell_pct) else None
    history = past_revenue_history(conn, prod)
    basis = _ticket_basis(prod, sell_estimate, history)
    if basis == 'past_average':
        ticket_estimate = history['avg_tickets']
    elif basis == 'sell_through':
        ticket_estimate = sell_estimate
    else:
        ticket_estimate = full_house
    revenue_estimate = (ticket_estimate or 0) + (prod.get('est_concessions') or 0) \
        + (prod.get('est_program_ads') or 0) + (prod.get('est_sponsorships') or 0)
    if _is_rising_stars_category(category):
        rc_line = rolecall_revenue_line(conn, pid)
        if rc_line and rc_line.get('available', True):
            revenue_estimate += (rc_line.get('expected') or 0)
    revenue_estimate = round(revenue_estimate, 2) if revenue_estimate else None

    comp_avg = None
    comps_basis = []
    scaled_by_revenue = False
    if category:
        comps_basis = [{'id': c['id'], 'name': c['name'], 'season': c['season'], 'total_budget': c['total_budget']}
                       for c in comparable_shows(conn, category, pid, limit=3, extra_where='AND total_budget > 0')]
        for c in comps_basis:
            rev_row = conn.execute('SELECT COALESCE(SUM(actual),0) as actual FROM bb_production_revenue WHERE production_id=%s', (c['id'],)).fetchone()
            actual_rev = rev_row['actual'] or 0
            rc_line_c = rolecall_revenue_line(conn, c['id'])
            if rc_line_c:
                actual_rev += rc_line_c['actual']
            # ticket sales / concessions that live in RoleCall, not typed in
            try:
                _te, t_act, t_any = rolecall_ticket_totals(conn, c['id'])
                if t_any:
                    actual_rev += t_act
            except Exception:
                pass
            c['actual_revenue'] = round(actual_rev, 2)
            c['budget_to_revenue_ratio'] = round(c['total_budget'] / actual_rev, 4) if actual_rev > 0 else None
        if comps_basis:
            if revenue_estimate:
                ratios = [c['budget_to_revenue_ratio'] for c in comps_basis if c['budget_to_revenue_ratio']]
                if ratios:
                    avg_ratio = sum(ratios) / len(ratios)
                    comp_avg = round(revenue_estimate * avg_ratio, 2)
                    scaled_by_revenue = True
            if comp_avg is None:
                # No revenue estimate yet to scale against — fall back to a
                # plain historical budget average as a rough starting point.
                comp_avg = round(sum(c['total_budget'] for c in comps_basis) / len(comps_basis), 2)
    conn.close()

    signals = [v for v in (revenue_estimate, comp_avg) if v]
    suggested = round(sum(signals) / len(signals), 2) if signals else None

    return jsonify({
        'suggested_total_budget': suggested,
        'revenue_estimate': revenue_estimate,
        'ticket_estimate': ticket_estimate or 0,
        'full_house_ticket_sales': full_house or 0,
        'full_house_source': full_house_source,
        'sell_through_pct': sell_pct,
        'sell_through_source': sell_source,
        'ticket_basis': basis,
        'past_avg_tickets': history['avg_tickets'],
        'comparable_avg_budget': comp_avg,
        'comparable_scaled_by_revenue': scaled_by_revenue,
        'comparable_basis': comps_basis,
        'note': None if signals else 'No estimated revenue or comparable same-category shows on record yet — add historical shows (with a total budget set) or fill in revenue estimates to get a suggestion.'
    })

# ─── Receipt token / mobile receipt link ─────────────────────────────────────
def ensure_receipt_token(user_id):
    conn = get_db()
    u = conn.execute('SELECT receipt_token FROM bb_users WHERE id=%s',(user_id,)).fetchone()
    if not u or not u['receipt_token']:
        token = secrets.token_urlsafe(24)
        conn.execute('UPDATE bb_users SET receipt_token=%s WHERE id=%s',(token, user_id))
        conn.commit(); conn.close()
        return token
    conn.close()
    return u['receipt_token']

def _get_twilio_settings():
    """RoleCall already has Twilio configured (used for on-call/payroll
    alerts) — both apps share the same Postgres database, so this reuses
    those same credentials instead of asking for a second Twilio setup just
    for this one feature."""
    conn = get_db()
    try:
        row = conn.execute('SELECT * FROM email_settings WHERE id=1').fetchone()
    except Exception:
        row = None
    conn.close()
    row = dict(row) if row else {}
    return {
        'account_sid': (row.get('twilio_account_sid') or '').strip(),
        'auth_token':  (row.get('twilio_auth_token') or '').strip(),
        'from_phone':  (row.get('twilio_phone') or '').strip(),
    }

def _send_sms(to_phone, body):
    """Returns (success, error_message)."""
    ts = _get_twilio_settings()
    if not ts.get('account_sid') or not ts.get('auth_token') or not ts.get('from_phone'):
        return False, 'Twilio is not configured (checked RoleCall\'s Settings → Twilio, since both apps share it) — add an Account SID, Auth Token, and From Phone number there.'
    try:
        from twilio.rest import Client as _TwClient
        client = _TwClient(ts['account_sid'], ts['auth_token'])
        client.messages.create(body=body, from_=ts['from_phone'], to=to_phone)
        return True, None
    except Exception as e:
        return False, str(e)

@app.route('/api/productions/<int:pid>/members/<int:uid>/send-receipt-link', methods=['POST'])
def send_member_receipt_link(pid, uid):
    """Texts a team member the link to their personal mobile receipt page —
    so a Resident Producer (or the show's own Producer) can get someone
    submitting receipts on their phone right from the Team tab, without that
    person needing to log into BloomBooks at all."""
    u = current_user()
    if not u: return jsonify({'error':'Not authenticated'}),401
    if u['role'] not in PRODUCTION_ADMIN_ROLES and not is_producer_of(u['id'],pid):
        return jsonify({'error':'Insufficient permissions'}),403
    conn = get_db()
    member = conn.execute('SELECT 1 FROM bb_production_members WHERE production_id=%s AND user_id=%s', (pid, uid)).fetchone()
    if not member:
        conn.close()
        return jsonify({'error':'That person is not a member of this production'}),404
    data = request.json or {}
    phone = (data.get('phone') or '').strip()
    target = conn.execute('SELECT name, phone FROM bb_users WHERE id=%s', (uid,)).fetchone()
    if not target:
        conn.close()
        return jsonify({'error':'User not found'}),404
    target = dict(target)
    if phone:
        conn.execute('UPDATE bb_users SET phone=%s WHERE id=%s', (phone, uid))
        conn.commit()
    else:
        phone = target.get('phone')
    conn.close()
    if not phone:
        return jsonify({'error':'No phone number on file for this person — enter one to send the link'}),400
    token = ensure_receipt_token(uid)
    link = f"{APP_URL}/receipt/{token}"
    ok, err = _send_sms(phone, f"Hi {target['name']}! Here's your BloomBooks mobile receipt link — use it to submit receipts from your phone: {link}")
    if not ok:
        return jsonify({'error': err or 'Failed to send'}), 500
    return jsonify({'ok': True, 'phone': phone})

# Tables whose rows simply belong to the user and go away with them. Every
# other reference to bb_users (audit log, "created by", "approved by", ...)
# is kept and just loses the name, so history stays intact.
USER_OWNED_TABLES = {'bb_production_members', 'bb_budget_members', 'bb_training_completions'}

def _user_fk_columns(conn):
    """Every foreign-key column that points at bb_users, read from Postgres
    itself so new tables are covered automatically."""
    rows = conn.execute("""SELECT c.conrelid::regclass::text AS tbl, a.attname AS col, NOT a.attnotnull AS nullable
                           FROM pg_constraint c
                           JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                           WHERE c.contype = 'f' AND c.confrelid = 'bb_users'::regclass""").fetchall()
    return [dict(r) for r in rows]

def _user_footprint(conn, uid):
    one = lambda q: conn.execute(q, (uid,)).fetchone()['n']
    return {
        'requests':       one('SELECT COUNT(*) AS n FROM bb_purchase_requests WHERE submitted_by=%s'),
        'paid_out':       one("SELECT COUNT(*) AS n FROM bb_reimbursements WHERE user_id=%s AND status='paid'"),
        'expense_reports': one('SELECT COUNT(*) AS n FROM bb_statements WHERE created_by=%s'),
    }

@app.route('/api/users/<int:uid>', methods=['DELETE'])
def delete_user(uid):
    """Delete a user. If they have purchase requests or expense reports, the
    first call returns 409 with a summary; calling again with ?force=1 deletes
    those too (reversing any budget spend), which is what you want for test
    accounts. Everything else that mentions them is kept, minus the name."""
    err = require_auth(['admin','treasurer','president'])
    if err: return err
    u = current_user()
    if u['id'] == uid:
        return jsonify({'error': 'You cannot delete your own account'}), 400
    force = request.args.get('force') == '1'
    conn = get_db()
    target = conn.execute('SELECT id, name FROM bb_users WHERE id=%s', (uid,)).fetchone()
    if not target:
        conn.close(); return jsonify({'error': 'User not found'}), 404
    fp = _user_footprint(conn, uid)
    if (fp['requests'] or fp['expense_reports']) and not force:
        conn.close()
        parts = []
        if fp['requests']: parts.append(f"{fp['requests']} purchase request{'s' if fp['requests'] != 1 else ''}")
        if fp['expense_reports']: parts.append(f"{fp['expense_reports']} expense report{'s' if fp['expense_reports'] != 1 else ''}")
        return jsonify({'error': f"{target['name']} has {' and '.join(parts)}.", 'footprint': fp, 'needs_force': True}), 409
    try:
        # 1. Their requests (test data): undo budget spend, then remove the request and what hangs off it
        for req in [dict(r) for r in conn.execute('SELECT * FROM bb_purchase_requests WHERE submitted_by=%s', (uid,)).fetchall()]:
            if req['status'] in ('approved', 'reimbursed') and req.get('budget_id') and req.get('actual_cost'):
                conn.execute('UPDATE bb_budgets SET spent=GREATEST(0,spent-%s) WHERE id=%s', (req['actual_cost'], req['budget_id']))
            conn.execute('DELETE FROM bb_receipts WHERE request_id=%s', (req['id'],))
            conn.execute('DELETE FROM bb_reimbursements WHERE request_id=%s', (req['id'],))
            conn.execute('UPDATE bb_contractor_payments SET request_id=NULL WHERE request_id=%s', (req['id'],))
            conn.execute('DELETE FROM bb_statement_items WHERE request_id=%s', (req['id'],))
            conn.execute('DELETE FROM bb_purchase_requests WHERE id=%s', (req['id'],))
        for st in conn.execute('SELECT id FROM bb_statements WHERE created_by=%s', (uid,)).fetchall():
            conn.execute('DELETE FROM bb_statement_items WHERE statement_id=%s', (st['id'],))
            conn.execute('DELETE FROM bb_statements WHERE id=%s', (st['id'],))
        # 2. Every other reference: owned rows go, the rest keep their history without the name
        for fk in _user_fk_columns(conn):
            tbl, col = fk['tbl'], fk['col']
            if tbl in USER_OWNED_TABLES or not fk['nullable']:
                conn.execute(f'DELETE FROM {tbl} WHERE {col}=%s', (uid,))
            else:
                conn.execute(f'UPDATE {tbl} SET {col}=NULL WHERE {col}=%s', (uid,))
        conn.execute('DELETE FROM bb_users WHERE id=%s', (uid,))
        conn.commit()
    except Exception as e:
        conn.rollback(); conn.close()
        app.logger.error(f'delete_user {uid} failed: {e}')
        return jsonify({'error': f'Could not delete {target["name"]}: {str(e).splitlines()[0][:200]}'}), 500
    conn.close()
    log_action(u['id'], 'deleted_user', 'user', None,
               f"{target['name']} (#{uid})" + (f" with {fp['requests']} requests, {fp['expense_reports']} expense reports" if force else ''))
    return jsonify({'ok': True})

@app.route('/api/users/<int:uid>/receipt-token/regenerate', methods=['POST'])
def regenerate_receipt_token(uid):
    err = require_auth(['admin','treasurer','president','resident_producer'])
    if err: return err
    token = secrets.token_urlsafe(24)
    conn = get_db()
    conn.execute('UPDATE bb_users SET receipt_token=%s WHERE id=%s',(token, uid))
    conn.commit(); conn.close()
    return jsonify({'token': token, 'link': f"{APP_URL}/receipt/{token}"})

@app.route('/api/receipt/<token>', methods=['GET'])
def get_receipt_page_data(token):
    conn = get_db()
    u = conn.execute('SELECT id,name,email,role,training_complete,can_submit_org_level FROM bb_users WHERE receipt_token=%s AND is_active=1',(token,)).fetchone()
    if not u:
        conn.close()
        return jsonify({'error': 'Invalid or expired link'}), 404
    u = dict(u); uid = u['id']
    is_admin = u['role'] in ('admin','treasurer','president')
    can_org = is_admin or bool(u.get('can_submit_org_level'))
    reqs = conn.execute('''SELECT id,title,estimated_cost,actual_cost,status,type,vendor,submitted_at
                            FROM bb_purchase_requests
                            WHERE submitted_by=%s AND status NOT IN ('denied','reimbursed')
                            ORDER BY submitted_at DESC''', (uid,)).fetchall()
    my_prod_ids = [r['production_id'] for r in
                   conn.execute('SELECT production_id FROM bb_production_members WHERE user_id=%s',(uid,)).fetchall()]
    owned_ids = [r['budget_id'] for r in
                 conn.execute('SELECT budget_id FROM bb_budget_members WHERE user_id=%s',(uid,)).fetchall()]
    # Same rules as the desktop budget list: production budgets for their productions
    # + any budget they personally own + (if granted) every org-level budget.
    if is_admin:
        budgets = conn.execute('''SELECT b.id,b.name,b.area,b.total_amount,b.spent,b.production_id,
                                          p.name as production_name
                                   FROM bb_budgets b LEFT JOIN bb_productions p ON b.production_id=p.id
                                   WHERE b.is_active=1 AND (p.status IS NULL OR p.status NOT IN ('archived','closed'))
                                   ORDER BY p.name,b.name''').fetchall()
    else:
        clauses, params = [], []
        if my_prod_ids:
            ph = ','.join(['%s']*len(my_prod_ids))
            clauses.append(f'b.production_id IN ({ph})'); params.extend(my_prod_ids)
        if owned_ids:
            ph = ','.join(['%s']*len(owned_ids))
            clauses.append(f'b.id IN ({ph})'); params.extend(owned_ids)
        if can_org:
            clauses.append('b.production_id IS NULL')
        if clauses:
            where = '(' + ' OR '.join(clauses) + ") AND b.is_active=1 AND (p.status IS NULL OR p.status NOT IN ('archived','closed'))"
            budgets = conn.execute(f'''SELECT b.id,b.name,b.area,b.total_amount,b.spent,b.production_id,
                                              p.name as production_name
                                       FROM bb_budgets b LEFT JOIN bb_productions p ON b.production_id=p.id
                                       WHERE {where} ORDER BY p.name,b.name''', params).fetchall()
        else:
            budgets = []
    if my_prod_ids:
        ph = ','.join(['%s']*len(my_prod_ids))
        productions = conn.execute(f"SELECT id,name,season FROM bb_productions WHERE id IN ({ph}) AND status='active'", my_prod_ids).fetchall()
    else:
        productions = []
    pending = pending_by_budget(conn)
    conn.close()
    owned_set = set(owned_ids)
    budget_list = []
    for b in budgets:
        bd = dict(b)
        bd['i_own'] = bd['id'] in owned_set
        bd['pending'] = pending.get(bd['id'], 0)
        budget_list.append(bd)
    return jsonify({'user':u,'requests':[dict(r) for r in reqs],
                    'budgets':budget_list,'productions':[dict(p) for p in productions]})

@app.route('/api/receipt/<token>/statements', methods=['GET'])
def mobile_list_statements(token):
    conn = get_db()
    u = conn.execute('SELECT id,name FROM bb_users WHERE receipt_token=%s AND is_active=1',(token,)).fetchone()
    if not u: conn.close(); return jsonify({'error':'Invalid or expired link'}),404
    uid = u['id']
    rows = conn.execute('''SELECT s.*,p.name as production_name,b.name as budget_name
                           FROM bb_statements s
                           LEFT JOIN bb_productions p ON s.production_id=p.id
                           LEFT JOIN bb_budgets b ON s.budget_id=b.id
                           WHERE s.created_by=%s ORDER BY s.updated_at DESC''',(uid,)).fetchall()
    result = []
    for row in rows:
        s = dict(row)
        items = conn.execute('''SELECT r.id,r.title,r.estimated_cost,r.actual_cost,r.status,r.type
                                FROM bb_statement_items si
                                JOIN bb_purchase_requests r ON si.request_id=r.id
                                WHERE si.statement_id=%s''',(s['id'],)).fetchall()
        s['items'] = [dict(i) for i in items]
        s['total'] = sum(i.get('actual_cost') or i.get('estimated_cost',0) for i in s['items'])
        result.append(s)
    conn.close()
    return jsonify(result)

@app.route('/api/receipt/<token>/statements', methods=['POST'])
def mobile_create_statement(token):
    conn = get_db()
    u = conn.execute('SELECT id,name,role,training_complete FROM bb_users WHERE receipt_token=%s AND is_active=1',(token,)).fetchone()
    if not u: conn.close(); return jsonify({'error':'Invalid or expired link'}),404
    u = dict(u)
    if u['role'] != 'admin' and not u.get('training_complete'):
        conn.close(); return jsonify({'error':'Please complete your purchasing training before using BloomBooks.'}),403
    data = request.json
    if not data.get('title'): return jsonify({'error':'Title is required'}),400
    now = datetime.now().isoformat()
    conn.execute('INSERT INTO bb_statements (title,description,created_by,updated_at) VALUES (%s,%s,%s,%s)',
                 (data['title'], data.get('description',''), u['id'], now))
    row = conn.execute('SELECT lastval() AS id').fetchone()
    sid = row['id']
    conn.commit(); conn.close()
    return jsonify({'ok':True,'id':sid})

@app.route('/api/receipt/<token>/statements/<int:sid>/items', methods=['POST'])
def mobile_add_statement_item(token, sid):
    conn = get_db()
    u = conn.execute('SELECT id,name,role,training_complete FROM bb_users WHERE receipt_token=%s AND is_active=1',(token,)).fetchone()
    if not u: conn.close(); return jsonify({'error':'Invalid or expired link'}),404
    u = dict(u)
    if u['role'] != 'admin' and not u.get('training_complete'):
        conn.close(); return jsonify({'error':'Please complete your purchasing training before using BloomBooks.'}),403
    s = conn.execute('SELECT * FROM bb_statements WHERE id=%s AND created_by=%s',(sid,u['id'])).fetchone()
    if not s: conn.close(); return jsonify({'error':'Expense report not found'}),404
    if dict(s)['status'] != 'draft': conn.close(); return jsonify({'error':'Expense report already submitted'}),400

    data = request.form if request.files else request.json or {}
    title   = (data.get('title') or '').strip()
    cost    = data.get('estimated_cost','')
    budget_id = data.get('budget_id')
    req_type  = data.get('type','pre_approval')
    is_sap    = 1 if req_type == 'sap' else 0
    is_emergency = 1 if data.get('is_emergency') in ('1','true','on',True) else 0

    if not title:     return jsonify({'error':'Title is required'}),400
    if not cost:      return jsonify({'error':'Amount is required'}),400
    if not budget_id: return jsonify({'error':'Please select a budget'}),400

    now = datetime.now().isoformat()
    conn.execute('''INSERT INTO bb_purchase_requests
                    (type,status,title,description,vendor,estimated_cost,budget_id,production_id,
                     submitted_by,is_emergency,emergency_reason,purchase_method,item_url,authorized_by,
                     reimb_method,reimb_handle,statement_id,submitted_at,updated_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                 (req_type,'draft',title,data.get('description',''),data.get('vendor',''),
                  float(cost),int(budget_id),
                  production_for_budget(budget_id, data.get('production_id')),
                  u['id'],is_emergency,data.get('emergency_reason',''),data.get('purchase_method','in_store'),
                  data.get('item_url',''),data.get('authorized_by',''),
                  data.get('reimb_method',''),data.get('reimb_handle',''),
                  sid,now,now))
    row = conn.execute('SELECT lastval() AS id').fetchone()
    req_id = row['id']
    conn.execute('INSERT INTO bb_statement_items (statement_id,request_id) VALUES (%s,%s)',(sid,req_id))
    conn.execute('UPDATE bb_statements SET updated_at=%s WHERE id=%s',(now,sid))

    # Upload receipt if provided
    if is_sap:
        save_uploaded_receipts(conn, req_id)

    conn.commit(); conn.close()
    return jsonify({'ok':True,'request_id':req_id})

@app.route('/api/receipt/<token>/statements/<int:sid>/submit', methods=['POST'])
def mobile_submit_statement(token, sid):
    conn = get_db()
    u = conn.execute('SELECT id,name,email,role,training_complete FROM bb_users WHERE receipt_token=%s AND is_active=1',(token,)).fetchone()
    if not u: conn.close(); return jsonify({'error':'Invalid or expired link'}),404
    u = dict(u)
    if u['role'] != 'admin' and not u.get('training_complete'):
        conn.close(); return jsonify({'error':'Please complete your purchasing training before using BloomBooks.'}),403
    s = conn.execute('SELECT * FROM bb_statements WHERE id=%s AND created_by=%s',(sid,u['id'])).fetchone()
    if not s: conn.close(); return jsonify({'error':'Not found'}),404
    s = dict(s)
    if s['status'] != 'draft': conn.close(); return jsonify({'error':'Already submitted'}),400
    items = conn.execute('''SELECT r.* FROM bb_statement_items si
                            JOIN bb_purchase_requests r ON si.request_id=r.id
                            WHERE si.statement_id=%s''',(sid,)).fetchall()
    if not items: conn.close(); return jsonify({'error':'Add at least one item first'}),400
    now = datetime.now().isoformat()
    prod_id = s.get('production_id')
    for item in items:
        item_chain = build_approval_chain(item.get('production_id') or prod_id)
        conn.execute('UPDATE bb_purchase_requests SET status=%s,approval_chain=%s,approval_step=0,submitted_at=%s,updated_at=%s WHERE id=%s',
                     (item_chain[0],json.dumps(item_chain),now,now,item['id']))
    conn.execute("UPDATE bb_statements SET status='submitted',submitted_at=%s,updated_at=%s WHERE id=%s",(now,now,sid))
    conn.commit(); conn.close()
    log_action(u['id'],'mobile_submitted_statement','statement',sid,s['title'])
    # Notify approvers (previously missing — mobile statement submits were silent)
    notify_statement_submitted(
        statement_title=s['title'], items=items, default_production_id=prod_id,
        submitter_name=u['name'], submitter_email=u['email']
    )
    return jsonify({'ok':True})

@app.route('/api/receipt/<token>/submit', methods=['POST'])
def submit_receipt_mobile(token):
    conn = get_db()
    try:
        u = conn.execute('SELECT id,name,role,training_complete FROM bb_users WHERE receipt_token=%s AND is_active=1',(token,)).fetchone()
        if not u:
            conn.close(); return jsonify({'error':'Invalid or expired link'}),404
        u = dict(u)
        if u['role'] != 'admin' and not u.get('training_complete'):
            conn.close(); return jsonify({'error':'Please complete your purchasing training before using BloomBooks.'}),403
        request_id = request.form.get('request_id')
        note       = request.form.get('note','')
        actual     = request.form.get('actual_cost','')
        if not request_id:
            conn.close(); return jsonify({'error':'No request selected'}),400
        request_id = int(request_id)
        req = conn.execute('SELECT * FROM bb_purchase_requests WHERE id=%s AND submitted_by=%s',(request_id,u['id'])).fetchone()
        if not req:
            conn.close(); return jsonify({'error':'Request not found'}),404
        image_url = None
        if [f for f in request.files.getlist('file') if f and f.filename]:
            if not cloudinary.config().cloud_name:
                conn.close(); return jsonify({'error':'File upload not configured — contact an admin'}),500
            urls = save_uploaded_receipts(conn, request_id)
            image_url = urls[0] if urls else None
        if actual:
            try: conn.execute('UPDATE bb_purchase_requests SET actual_cost=%s WHERE id=%s',(float(actual),request_id))
            except Exception: pass
        if note:
            existing = req['description'] or ''
            conn.execute('UPDATE bb_purchase_requests SET description=%s WHERE id=%s',
                         (f"{existing}\n\n[Receipt note]: {note}".strip(),request_id))
        conn.commit()
        log_action(u['id'],'mobile_receipt_upload','request',request_id)
        conn.close()
        return jsonify({'ok':True,'image_url':image_url})
    except Exception as e:
        print(f"[RECEIPT SUBMIT ERROR] {e}")
        try: conn.close()
        except Exception: pass
        return jsonify({'error': f'Submission error: {str(e)}'}), 500

@app.route('/api/receipt/<token>/new-request', methods=['POST'])
def mobile_new_request(token):
    conn = get_db()
    u = conn.execute('SELECT id,name,role,training_complete,can_submit_org_level FROM bb_users WHERE receipt_token=%s AND is_active=1',(token,)).fetchone()
    if not u: conn.close(); return jsonify({'error':'Invalid or expired link'}),404
    u = dict(u); uid = u['id']
    if u['role'] != 'admin' and not u.get('training_complete'):
        conn.close(); return jsonify({'error':'Please complete your purchasing training before using BloomBooks.'}),403
    data      = request.form
    title     = data.get('title','').strip()
    budget_id = data.get('budget_id')
    est_cost  = data.get('estimated_cost','')
    req_type  = data.get('type','pre_approval')
    if req_type not in ('pre_approval', 'sap', 'invoice'):
        req_type = 'pre_approval'
    is_sap    = 1 if req_type == 'sap' else 0
    is_emergency = 1 if req_type == 'sap' and data.get('is_emergency') in ('1','true','on',True) else 0
    emergency_reason = data.get('emergency_reason','')
    authorized_by = data.get('authorized_by','')
    method    = data.get('purchase_method','in_store')
    item_links = clean_item_links(data.get('item_links'))
    item_url  = item_links[0]['url'] if item_links else data.get('item_url','')
    vendor    = data.get('vendor','')
    desc      = data.get('description','')
    prod_id   = production_for_budget(budget_id, data.get('production_id'))
    if not title:     return jsonify({'error':'Title is required'}),400
    if not budget_id: return jsonify({'error':'Please select a budget'}),400
    if not est_cost:  return jsonify({'error':'Please enter the estimated amount'}),400
    if req_type == 'invoice' and not vendor.strip():
        conn.close(); return jsonify({'error':'Enter the vendor who sent the invoice'}),400
    if not user_can_use_budget(u, int(budget_id)):
        conn.close(); return jsonify({'error':'You are not permitted to submit against that budget.'}),403
    chain = build_approval_chain(int(prod_id) if prod_id else None)
    status = chain[0]
    conn.execute('''INSERT INTO bb_purchase_requests
                    (type,status,title,description,vendor,estimated_cost,budget_id,production_id,
                     submitted_by,is_emergency,emergency_reason,authorized_by,purchase_method,item_url,
                     approval_chain,approval_step)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                 (req_type,status,title,desc,vendor,float(est_cost),
                  int(budget_id),int(prod_id) if prod_id else None,
                  uid,is_emergency,emergency_reason,authorized_by,method,item_url,
                  json.dumps(chain),0))
    row = conn.execute('SELECT lastval() AS id').fetchone()
    req_id = row['id']
    if req_type == 'invoice':
        conn.execute('UPDATE bb_purchase_requests SET invoice_number=%s, invoice_due_date=%s WHERE id=%s',
                     ((data.get('invoice_number') or '').strip()[:60] or None,
                      (data.get('invoice_due_date') or '').strip()[:10] or None, req_id))
    if item_links:
        conn.execute('UPDATE bb_purchase_requests SET item_links=%s WHERE id=%s', (json.dumps(item_links), req_id))
    # Receipts/invoice (required for SAP and invoices) or an optional cart, list or quote
    save_uploaded_receipts(conn, req_id)
    conn.commit()
    log_action(uid,'mobile_new_request','request',req_id,title)
    user_info = get_user_email(uid)
    if user_info:
        notify_request_submitted(
            req_id=req_id, req_title=title, submitter_name=u['name'],
            submitter_email=user_info['email'], estimated_cost=est_cost,
            req_type=req_type, purchase_method=method, item_url=item_url,
            production_id=int(prod_id) if prod_id else None, status=status)
    conn.close()
    return jsonify({'ok':True,'id':req_id})

@app.route('/receipt/<token>')
def mobile_receipt_page(token):
    return _no_cache(send_from_directory(app.static_folder, 'receipt.html'))

@app.route('/sign/<token>')
def esign_page(token):
    return _no_cache(send_from_directory(app.static_folder, 'sign.html'))

# ─── Pricing Calculator ───────────────────────────────────────────────────────
# Figures out what to charge for programming (classes, workshops, Rising
# Stars) and external rentals, using real facility costs from the Budgets
# module rather than separately re-entered numbers.

PC_DAY_NAMES = ['Monday','Tuesday','Wednesday','Thursday','Friday','Saturday','Sunday']

def _pc_minutes(t):
    """'18:00', '18:00:00', '6:00 PM', '6pm' -> minutes past midnight, or None."""
    t = str(t or '').strip().lower().replace('.', '')
    if not t:
        return None
    ampm = None
    if t.endswith('am') or t.endswith('pm'):
        ampm = t[-2:]
        t = t[:-2].strip()
    parts = t.split(':')
    try:
        h = int(parts[0]); m = int(parts[1]) if len(parts) > 1 and parts[1] else 0
    except (ValueError, IndexError):
        return None
    if ampm == 'pm' and h < 12: h += 12
    if ampm == 'am' and h == 12: h = 0
    return h*60 + m

def _pc_hours_between(start_time, end_time):
    sm, em = _pc_minutes(start_time), _pc_minutes(end_time)
    if sm is None or em is None:
        return 0.0
    return max(0, em - sm)/60.0

@app.route('/api/space-capacity-hours', methods=['GET'])
def get_space_capacity_hours():
    err = require_auth()
    if err: return err
    conn = get_db()
    rows = conn.execute('SELECT * FROM bb_space_capacity_hours ORDER BY day_of_week').fetchall()
    rows = [dict(r) for r in rows]
    if len(rows) < 7:
        existing = {r['day_of_week'] for r in rows}
        for dow in range(7):
            if dow not in existing:
                conn.execute('''INSERT INTO bb_space_capacity_hours (day_of_week, open_time, close_time, closed)
                    VALUES (%s,'08:00','22:00',0) ON CONFLICT (day_of_week) DO NOTHING''', (dow,))
        conn.commit()
        rows = [dict(r) for r in conn.execute('SELECT * FROM bb_space_capacity_hours ORDER BY day_of_week').fetchall()]
    conn.close()
    return jsonify(rows)

@app.route('/api/space-capacity-hours', methods=['PUT'])
def update_space_capacity_hours():
    err = require_auth(roles=['admin','treasurer','president','resident_producer','producer'])
    if err: return err
    data = request.json or {}
    conn = get_db()
    for h in data.get('hours', []):
        conn.execute('''INSERT INTO bb_space_capacity_hours (day_of_week, open_time, close_time, closed)
            VALUES (%s,%s,%s,%s)
            ON CONFLICT (day_of_week) DO UPDATE SET open_time=EXCLUDED.open_time,
                close_time=EXCLUDED.close_time, closed=EXCLUDED.closed''',
            (int(h['day_of_week']), h.get('open_time','08:00'), h.get('close_time','22:00'), 1 if h.get('closed') else 0))
    conn.commit(); conn.close()
    return jsonify({'ok': True})

@app.route('/api/pricing-settings', methods=['GET'])
def get_pricing_settings():
    err = require_auth()
    if err: return err
    conn = get_db()
    row = conn.execute('SELECT * FROM bb_pricing_settings ORDER BY id LIMIT 1').fetchone()
    if not row:
        conn.execute('INSERT INTO bb_pricing_settings (season_weeks) VALUES (36)')
        conn.commit()
        row = conn.execute('SELECT * FROM bb_pricing_settings ORDER BY id LIMIT 1').fetchone()
    conn.close()
    return jsonify(dict(row))

@app.route('/api/pricing-settings', methods=['PUT'])
def update_pricing_settings():
    err = require_auth(roles=['admin','treasurer','president','resident_producer','producer'])
    if err: return err
    data = request.json or {}
    conn = get_db()
    row = conn.execute('SELECT id FROM bb_pricing_settings ORDER BY id LIMIT 1').fetchone()
    facility_budget_id = data.get('facility_budget_id') or None
    season_weeks = int(data.get('season_weeks', 36))
    rental_rate_per_hour = float(data.get('rental_rate_per_hour', 20))
    internal_studio_rate_per_hour = float(data.get('internal_studio_rate_per_hour', 15))
    if row:
        conn.execute('''UPDATE bb_pricing_settings SET facility_budget_id=%s, season_weeks=%s,
            rental_rate_per_hour=%s, internal_studio_rate_per_hour=%s,
            updated_at=to_char(now(),'YYYY-MM-DD HH24:MI:SS') WHERE id=%s''',
            (facility_budget_id, season_weeks, rental_rate_per_hour, internal_studio_rate_per_hour, row['id']))
    else:
        conn.execute('''INSERT INTO bb_pricing_settings
            (facility_budget_id, season_weeks, rental_rate_per_hour, internal_studio_rate_per_hour)
            VALUES (%s,%s,%s,%s)''',
            (facility_budget_id, season_weeks, rental_rate_per_hour, internal_studio_rate_per_hour))
    conn.commit(); conn.close()
    return jsonify({'ok': True})

def _facility_cost_result(conn):
    """Shared calc behind /api/pricing-calc/facility-cost — also used by the
    Build Show rehearsal-space charge calculation so both stay in sync."""
    settings = conn.execute('SELECT * FROM bb_pricing_settings ORDER BY id LIMIT 1').fetchone()
    settings = dict(settings) if settings else {'facility_budget_id': None, 'season_weeks': 36}
    season_weeks = settings.get('season_weeks') or 36

    cap_rows = [dict(r) for r in conn.execute('SELECT * FROM bb_space_capacity_hours').fetchall()]
    weekly_hours = sum(_pc_hours_between(r['open_time'], r['close_time']) for r in cap_rows if not r['closed'])
    total_possible_hours = weekly_hours * season_weeks

    result = {
        'facility_budget_id': settings.get('facility_budget_id'),
        'budget_name': None,
        'budgeted_total': 0,
        'spent_total': 0,
        'season_weeks': season_weeks,
        'weekly_hours': round(weekly_hours, 1),
        'total_possible_hours': round(total_possible_hours, 1),
        'cost_per_hour_budgeted': None,
        'cost_per_hour_spent': None,
    }

    bid = settings.get('facility_budget_id')
    if bid:
        budget = conn.execute('SELECT * FROM bb_budgets WHERE id=%s', (bid,)).fetchone()
        if budget:
            budget = dict(budget)
            rollup = conn.execute('''SELECT COALESCE(SUM(total_amount),0) AS budgeted, COALESCE(SUM(spent),0) AS spent
                FROM bb_budgets WHERE id=%s OR parent_id=%s''', (bid, bid)).fetchone()
            result['budget_name'] = budget['name']
            result['budgeted_total'] = rollup['budgeted']
            result['spent_total'] = rollup['spent']
            if total_possible_hours > 0:
                result['cost_per_hour_budgeted'] = round(rollup['budgeted']/total_possible_hours, 2)
                if rollup['spent'] > 0:
                    result['cost_per_hour_spent'] = round(rollup['spent']/total_possible_hours, 2)
    return result

@app.route('/api/pricing-calc/facility-cost', methods=['GET'])
def get_facility_cost():
    err = require_auth()
    if err: return err
    conn = get_db()
    result = _facility_cost_result(conn)
    conn.close()
    return jsonify(result)

def _compute_studio_charge(conn, weekly_hours, rehearsal_weeks):
    """Rehearsal-space charge for a show, using the internal studio rate set
    in Pricing Settings (distinct from the external rental rate — internal
    productions get charged at a lower rate than outside groups renting the
    space). weekly_hours is the total rehearsal hours per week across all
    events combined."""
    settings = conn.execute('SELECT internal_studio_rate_per_hour FROM bb_pricing_settings ORDER BY id LIMIT 1').fetchone()
    rate = (settings['internal_studio_rate_per_hour'] if settings and settings['internal_studio_rate_per_hour'] is not None else 15)
    total_hours = float(weekly_hours or 0) * float(rehearsal_weeks or 0)
    charge = round(total_hours * rate, 2)
    return {'total_rehearsal_hours': round(total_hours, 1), 'cost_per_hour': rate, 'studio_charge': charge}

# ─── E-signature: templates, PDF generation, signing requests ─────────────────
def render_merge(body, values):
    """Replace {{field}} tags with values; unknown tags render blank."""
    def repl(m):
        return str(values.get(m.group(1).strip(), ''))
    return re.sub(r'\{\{\s*([\w.]+)\s*\}\}', repl, body or '')

def sign_request_meta():
    ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
    ua = (request.headers.get('User-Agent', '') or '')[:300]
    return ip, ua

def now_str():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')

def _signature_certificate(story, styles, signer_name, signer_ip, signer_ua, consent_at, signed_at, token):
    story.append(Spacer(1, 22))
    story.append(HRFlowable(width='100%', color=colors.HexColor('#cccccc'), thickness=0.7))
    story.append(Spacer(1, 10))
    story.append(Paragraph('Electronic Signature Certificate', styles['Heading3']))
    rows = [
        ['Signed by', signer_name],
        ['Consented to electronic signature at', consent_at],
        ['Signature completed at', signed_at],
        ['IP address', signer_ip or 'unknown'],
        ['Browser / device', (signer_ua or 'unknown')],
        ['Signing request ID', token[:16] + '…'],
    ]
    t = Table(rows, colWidths=[170, 330])
    t.setStyle(TableStyle([
        ('FONTSIZE', (0, 0), (-1, -1), 9),
        ('TEXTCOLOR', (0, 0), (0, -1), colors.HexColor('#555555')),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
    ]))
    story.append(t)
    story.append(Spacer(1, 8))
    story.append(Paragraph(
        'This document was signed electronically. Under the U.S. ESIGN Act and applicable state UETA law, '
        'this electronic signature has the same legal effect as a handwritten signature.',
        ParagraphStyle('small_italic', parent=styles['Italic'], fontSize=8, textColor=colors.HexColor('#777777'))))

# ── HWTC branding (logo extracted from the org's real letterhead) ─────────────
TEAL = colors.HexColor('#0f6e56')
TEAL_DARK = colors.HexColor('#0b4f3f')
PDF_INK = colors.HexColor('#1e1e1b')
PDF_INK2 = colors.HexColor('#4a4a45')
LOGO_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'assets', 'hwtc_logo.png')
LOGO_ASPECT = 683 / 331  # width / height of the source logo asset
PDF_MARGIN = 56
PDF_FOOTER_H = 20

def _pdf_footer(c):
    c.saveState()
    c.setFillColor(TEAL)
    c.rect(0, 0, letter[0], PDF_FOOTER_H, fill=1, stroke=0)
    c.setFillColor(TEAL_DARK)
    p = c.beginPath()
    p.moveTo(0, 0); p.lineTo(0, PDF_FOOTER_H + 26); p.lineTo(34, 0); p.close()
    c.drawPath(p, fill=1, stroke=0)
    c.restoreState()

def _pdf_header(c, title):
    c.saveState()
    if os.path.exists(LOGO_PATH):
        logo_w = 1.55 * inch
        logo_h = logo_w / LOGO_ASPECT
        logo_x = PDF_MARGIN
        logo_y = letter[1] - PDF_MARGIN - logo_h + 8
        c.drawImage(LOGO_PATH, logo_x, logo_y, width=logo_w, height=logo_h, mask='auto')
        line_y = logo_y + logo_h * 0.42
        line_x0 = logo_x + logo_w + 14
    else:
        line_y = letter[1] - PDF_MARGIN - 20
        line_x0 = PDF_MARGIN
    c.setStrokeColor(TEAL)
    c.setLineWidth(1.4)
    c.line(line_x0, line_y, letter[0] - PDF_MARGIN, line_y)
    c.setFillColor(PDF_INK)
    c.setFont('Helvetica-Bold', 13)
    c.drawRightString(letter[0] - PDF_MARGIN, line_y + 8, title.upper())
    c.restoreState()

def _pdf_page_decorations(title):
    def _fn(c, doc):
        _pdf_header(c, title)
        _pdf_footer(c)
    return _fn

def build_training_certificate_pdf(name, score, completed_date, module_title='HWTC Purchasing Policy Training'):
    """A landscape certificate of completion, awarded once a user passes training."""
    buf = io.BytesIO()
    PAGE = landscape(letter)
    W, H = PAGE
    c = pdfcanvas.Canvas(buf, pagesize=PAGE)
    cx = W / 2

    c.setFillColor(colors.white)
    c.rect(0, 0, W, H, fill=1, stroke=0)

    # Decorative double border
    margin = 28
    c.setStrokeColor(TEAL)
    c.setLineWidth(2.2)
    c.rect(margin, margin, W - 2 * margin, H - 2 * margin, fill=0, stroke=1)
    inner = margin + 10
    c.setStrokeColor(TEAL_DARK)
    c.setLineWidth(0.75)
    c.rect(inner, inner, W - 2 * inner, H - 2 * inner, fill=0, stroke=1)

    # Logo
    if os.path.exists(LOGO_PATH):
        logo_w = 1.7 * inch
        logo_h = logo_w / LOGO_ASPECT
        logo_y = H - inner - 0.55 * inch - logo_h
        c.drawImage(LOGO_PATH, cx - logo_w / 2, logo_y, width=logo_w, height=logo_h, mask='auto')
        top_y = logo_y - 0.45 * inch
    else:
        top_y = H - inner - 1.0 * inch

    c.setFillColor(TEAL)
    c.setFont('Helvetica-Bold', 13)
    c.drawCentredString(cx, top_y, 'C E R T I F I C A T E   O F   C O M P L E T I O N')

    c.setFillColor(PDF_INK2)
    c.setFont('Helvetica-Oblique', 13)
    c.drawCentredString(cx, top_y - 0.45 * inch, 'This certifies that')

    c.setFillColor(PDF_INK)
    c.setFont('Times-Bold', 32)
    c.drawCentredString(cx, top_y - 1.0 * inch, name)
    name_w = c.stringWidth(name, 'Times-Bold', 32)
    c.setStrokeColor(TEAL)
    c.setLineWidth(1)
    c.line(cx - name_w / 2 - 12, top_y - 1.15 * inch, cx + name_w / 2 + 12, top_y - 1.15 * inch)

    c.setFillColor(PDF_INK2)
    c.setFont('Helvetica', 13)
    c.drawCentredString(cx, top_y - 1.55 * inch, 'has successfully completed the')
    c.setFillColor(TEAL_DARK)
    c.setFont('Helvetica-Bold', 16)
    c.drawCentredString(cx, top_y - 1.9 * inch, module_title)
    c.setFillColor(PDF_INK2)
    c.setFont('Helvetica', 12)
    c.drawCentredString(cx, top_y - 2.25 * inch, f'for {ORG_NAME}, with a score of {score}%')

    # Seal (drawn, not an image asset — a filled circle with a checkmark stroke)
    seal_r = 0.42 * inch
    seal_cx, seal_cy = cx, inner + 0.95 * inch
    c.setFillColor(TEAL)
    c.circle(seal_cx, seal_cy, seal_r, fill=1, stroke=0)
    c.setStrokeColor(colors.white)
    c.setLineWidth(4)
    c.setLineCap(1)
    c.setLineJoin(1)
    p = c.beginPath()
    p.moveTo(seal_cx - seal_r * 0.45, seal_cy - seal_r * 0.05)
    p.lineTo(seal_cx - seal_r * 0.12, seal_cy - seal_r * 0.38)
    p.lineTo(seal_cx + seal_r * 0.5, seal_cy + seal_r * 0.35)
    c.drawPath(p, fill=0, stroke=1)

    # Date / issuer line
    bottom_y = inner + 0.5 * inch
    col_w = 2.1 * inch
    left_x = inner + 1.0 * inch
    right_x = W - inner - 1.0 * inch - col_w

    c.setStrokeColor(PDF_INK2)
    c.setLineWidth(0.75)
    c.line(left_x, bottom_y, left_x + col_w, bottom_y)
    c.line(right_x, bottom_y, right_x + col_w, bottom_y)

    c.setFont('Helvetica', 10)
    c.setFillColor(PDF_INK2)
    c.drawCentredString(left_x + col_w / 2, bottom_y - 14, completed_date)
    c.drawCentredString(left_x + col_w / 2, bottom_y - 28, 'Date Completed')
    c.drawCentredString(right_x + col_w / 2, bottom_y - 14, ORG_NAME)
    c.drawCentredString(right_x + col_w / 2, bottom_y - 28, 'Issuing Organization')

    c.showPage()
    c.save()
    return buf.getvalue()

def build_agreement_pdf(title, body_text, signer_name, signer_ip, signer_ua, consent_at, signed_at, token):
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter,
                             topMargin=PDF_MARGIN + 60, bottomMargin=PDF_MARGIN + 10,
                             leftMargin=PDF_MARGIN, rightMargin=PDF_MARGIN)
    styles = getSampleStyleSheet()
    body_style = ParagraphStyle('bodyc', parent=styles['Normal'], fontSize=10, leading=14.5, textColor=PDF_INK2)
    heading_style = ParagraphStyle('h4c', parent=styles['Heading4'], fontSize=10.5, textColor=PDF_INK, spaceBefore=4)
    story = [Spacer(1, 4)]
    for para in (body_text or '').split('\n\n'):
        para = para.strip()
        if not para:
            continue
        first_line = para.split('\n')[0]
        if first_line.isupper() and len(first_line) < 70:
            story.append(Paragraph(para.replace('\n', '<br/>'), heading_style))
        else:
            story.append(Paragraph(para.replace('\n', '<br/>'), body_style))
        story.append(Spacer(1, 7))
    story.append(Spacer(1, 16))
    sig_style = ParagraphStyle('sig', parent=body_style, textColor=PDF_INK)
    story.append(Paragraph(f'<b>Signed:</b> {signer_name}', sig_style))
    story.append(Paragraph(f'<b>Date:</b> {signed_at}', sig_style))
    _signature_certificate(story, styles, signer_name, signer_ip, signer_ua, consent_at, signed_at, token)
    deco = _pdf_page_decorations(title)
    doc.build(story, onFirstPage=deco, onLaterPages=deco)
    return buf.getvalue()

def build_bank_auth_pdf(fields, signer_name, signer_ip, signer_ua, consent_at, signed_at, token):
    """ACH/direct deposit authorization. The retained record shows the routing number in full
    (it identifies a bank/branch, not the person, and isn't sensitive on its own) but masks the
    account number to last 4 — the actual number stays encrypted in bb_contractor_bank_accounts
    and is only used from there for payments, so the PDF doesn't need to duplicate it in full."""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter,
                             topMargin=PDF_MARGIN + 60, bottomMargin=PDF_MARGIN + 10,
                             leftMargin=PDF_MARGIN, rightMargin=PDF_MARGIN)
    styles = getSampleStyleSheet()
    body_style = ParagraphStyle('bodyc2', parent=styles['Normal'], fontSize=10, leading=14.5, textColor=PDF_INK2)
    heading_style = ParagraphStyle('h4c2', parent=styles['Heading4'], fontSize=11, textColor=PDF_INK, spaceBefore=4)

    holder = fields.get('account_holder_name') or signer_name
    intro = (
        f"I, {holder}, authorize {ORG_NAME} to deposit payments owed to me for services rendered as an "
        f"independent contractor directly into the bank account listed below via ACH (Automated Clearing "
        f"House) transfer, in lieu of a paper check."
    )
    understand_items = [
        f"This authorization remains in effect until I submit a new authorization form or notify {ORG_NAME} "
        f"in writing to cancel or change it.",
        f"It is my responsibility to promptly notify {ORG_NAME} of any changes to this account information.",
        f"{ORG_NAME} is not responsible for delays or errors caused by incorrect account information I provide.",
    ]

    story = [Paragraph('ACH / DIRECT DEPOSIT PAYMENT AUTHORIZATION', heading_style), Spacer(1, 10)]
    story.append(Paragraph(intro, body_style))
    story.append(Spacer(1, 8))
    story.append(Paragraph('By signing this form, I understand and agree that:', body_style))
    for item in understand_items:
        story.append(Paragraph(f'\u2022 {item}', body_style))
    story.append(Spacer(1, 16))

    rows = [
        ['Account holder name', holder],
        ['Account type', (fields.get('account_type') or '').capitalize()],
        ['Bank routing number', fields.get('routing_number_display', '')],
        ['Bank account number', fields.get('account_number_display', '')],
    ]
    t = Table(rows, colWidths=[160, 300])
    t.setStyle(TableStyle([
        ('FONTSIZE', (0, 0), (-1, -1), 10),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#dddddd')),
        ('BACKGROUND', (0, 0), (0, -1), colors.HexColor('#f7f7f5')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 7),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 7),
        ('LEFTPADDING', (0, 0), (-1, -1), 8),
    ]))
    story.append(t)
    story.append(Spacer(1, 18))
    sig_style = ParagraphStyle('sig2', parent=body_style, textColor=PDF_INK)
    story.append(Paragraph(f'<b>Signed:</b> {signer_name}', sig_style))
    story.append(Paragraph(f'<b>Date:</b> {signed_at}', sig_style))
    _signature_certificate(story, styles, signer_name, signer_ip, signer_ua, consent_at, signed_at, token)

    deco = _pdf_page_decorations('Payment Authorization')
    doc.build(story, onFirstPage=deco, onLaterPages=deco)
    return buf.getvalue()

# ── Form W-9 — closer visual facsimile of the real IRS grid layout ─────────────
IRS_W9_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'assets', 'irs_form_w9.pdf')
W9_FIELD_PREFIX = 'topmostSubform[0].Page1[0]'

# Maps our internal tax_classification value -> the official form's checkbox "on" value.
# (Field IDs and on-values were extracted directly from the IRS's own fillable PDF.)
W9_CLASS_CHECKBOX_VALUES = {
    'individual': '/1', 'c_corp': '/2', 's_corp': '/3',
    'partnership': '/4', 'trust_estate': '/5', 'llc': '/6', 'other': '/7',
}

# Coordinates (PDF points, origin bottom-left) of the blank space above the
# "Signature of U.S. person" / "Date" captions in the Sign Here box — this part
# of the official form has no fillable field, so we overlay text onto it directly.
W9_SIGNATURE_XY = (78, 203)
W9_DATE_XY = (390, 203)

def _pdf_certificate_page_bytes(document_label, signer_name, signer_ip, signer_ua, consent_at, signed_at, token):
    """A single reportlab-drawn page recording the e-signature audit trail, to append after a filled form."""
    buf = io.BytesIO()
    c = pdfcanvas.Canvas(buf, pagesize=letter)
    W, H = letter
    m = 42
    c.setFont('Helvetica-Bold', 14)
    c.setFillColor(PDF_INK)
    c.drawString(m, H - 70, 'Electronic Signature Certificate')
    c.setStrokeColor(colors.HexColor('#cccccc'))
    c.line(m, H - 80, W - m, H - 80)
    rows = [
        ('Document', document_label), ('Signed by', signer_name),
        ('Consented to electronic signature at', consent_at), ('Signature completed at', signed_at),
        ('IP address', signer_ip or 'unknown'), ('Browser / device', signer_ua or 'unknown'),
        ('Signing request ID', token[:16] + '\u2026'),
    ]
    ry = H - 105
    for label, val in rows:
        c.setFont('Helvetica', 8.5); c.setFillColor(colors.HexColor('#555555'))
        c.drawString(m, ry, label)
        c.setFont('Helvetica', 9.5); c.setFillColor(PDF_INK)
        c.drawString(m + 210, ry, str(val)[:80])
        ry -= 16
    c.setFont('Helvetica-Oblique', 7.5); c.setFillColor(colors.HexColor('#777777'))
    c.drawString(m, ry - 10, 'This document was signed electronically. Under the U.S. ESIGN Act and applicable state UETA law,')
    c.drawString(m, ry - 20, 'this electronic signature has the same legal effect as a handwritten signature.')
    _pdf_footer(c)
    c.showPage()
    c.save()
    return buf.getvalue()

def build_w9_pdf(fields, tin_type, tin_display, signer_name, signer_ip, signer_ua, consent_at, signed_at, token):
    """Fills the actual official IRS Form W-9 (the fillable PDF the IRS publishes), rather than a redrawn copy."""
    P = W9_FIELD_PREFIX
    writer = PdfWriter(clone_from=IRS_W9_PATH)

    classification = fields.get('tax_classification', '')
    field_values = {
        f'{P}.f1_01[0]': fields.get('legal_name', ''),
        f'{P}.f1_02[0]': fields.get('business_name', '') or '',
        f'{P}.Address_ReadOrder[0].f1_07[0]': fields.get('address', ''),
        f'{P}.Address_ReadOrder[0].f1_08[0]': fields.get('city_state_zip', ''),
        f'{P}.f1_09[0]': ORG_NAME,  # "Requester's name and address (optional)"
        f'{P}.f1_10[0]': fields.get('account_numbers', '') or '',
        f'{P}.f1_05[0]': fields.get('exempt_payee_code', '') or '',
        f'{P}.f1_06[0]': fields.get('fatca_code', '') or '',
    }
    if classification in W9_CLASS_CHECKBOX_VALUES:
        idx = ['individual', 'c_corp', 's_corp', 'partnership', 'trust_estate', 'llc', 'other'].index(classification)
        field_values[f'{P}.Boxes3a-b_ReadOrder[0].c1_1[{idx}]'] = W9_CLASS_CHECKBOX_VALUES[classification]
    if classification == 'llc':
        field_values[f'{P}.Boxes3a-b_ReadOrder[0].f1_03[0]'] = fields.get('llc_tax_class', '')
    if classification == 'other':
        field_values[f'{P}.Boxes3a-b_ReadOrder[0].f1_04[0]'] = fields.get('other_description', '')

    digits = (tin_display or '').replace('-', '')
    if tin_type == 'ein':
        field_values[f'{P}.f1_14[0]'] = digits[:2]
        field_values[f'{P}.f1_15[0]'] = digits[2:9]
    else:
        field_values[f'{P}.f1_11[0]'] = digits[:3]
        field_values[f'{P}.f1_12[0]'] = digits[3:5]
        field_values[f'{P}.f1_13[0]'] = digits[5:9]

    writer.update_page_form_field_values(writer.pages[0], field_values, auto_regenerate=False)

    # This is an XFA-based IRS form; without stripping /XFA, some viewers render the
    # (blank) XFA layer instead of our filled AcroForm values. NeedAppearances tells
    # viewers to regenerate field appearances from the values we just set.
    acro = writer._root_object['/AcroForm']
    if '/XFA' in acro:
        del acro[NameObject('/XFA')]
    acro[NameObject('/NeedAppearances')] = BooleanObject(True)

    # Keep only the form page itself — the IRS's 6-page PDF is mostly instructions
    # for the person filling it out, not something a business needs to keep on file.
    for i in range(len(writer.pages) - 1, 0, -1):
        writer.remove_page(i)

    # The signature line isn't a fillable field on the official form, so overlay it.
    sig_buf = io.BytesIO()
    c = pdfcanvas.Canvas(sig_buf, pagesize=letter)
    c.setFont('Helvetica-Oblique', 13)
    c.setFillColorRGB(0.05, 0.05, 0.15)
    c.drawString(W9_SIGNATURE_XY[0], W9_SIGNATURE_XY[1], signer_name)
    c.setFont('Helvetica', 9)
    c.setFillColorRGB(0, 0, 0)
    c.drawString(W9_DATE_XY[0], W9_DATE_XY[1], signed_at[:10])
    c.save()
    sig_buf.seek(0)
    writer.pages[0].merge_page(PdfReader(sig_buf).pages[0])

    cert_bytes = _pdf_certificate_page_bytes('Form W-9', signer_name, signer_ip, signer_ua, consent_at, signed_at, token)
    writer.append_pages_from_reader(PdfReader(io.BytesIO(cert_bytes)))

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()

def upload_pdf_private(pdf_bytes, folder):
    # Reverted to 'private' — this is the one delivery mechanism that's actually confirmed
    # working on this account (via the Admin API /download endpoint in signed_doc_url).
    # 'authenticated' + CDN delivery kept failing with "Unauthenticated access" across
    # several attempted fixes (version numbers, dot-escaping, image vs raw resource_type)
    # without a clear resolution, so reliability wins over the custom-filename nicety —
    # private downloads work, just always named after Cloudinary's internal asset ID.
    return cloudinary.uploader.upload(
        io.BytesIO(pdf_bytes), folder=folder, resource_type='raw', type='private'
    )

# ─── Contractors (secure: profiles, W9s/agreements, banking, payments) ────────
# This whole section is restricted to admin & treasurer only — it's the one part
# of BloomBooks that touches SSNs/EINs and bank account numbers, so access is
# deliberately narrower than the rest of the "Admin" area (which also includes
# president/producer). Every create/update/delete/reveal/download is written to
# bb_audit_log so there's a trail of who touched what and when.
CONTRACTOR_ROLES = ('admin', 'treasurer', 'president')

def require_contractor_access():
    u = current_user()
    if not u:
        return None, (jsonify({'error': 'Not authenticated'}), 401)
    if u['role'] not in CONTRACTOR_ROLES:
        return None, (jsonify({'error': 'Insufficient permissions'}), 403)
    return u, None

DOC_TYPE_LABELS = {'w9': 'W-9', 'agreement': 'Contractor Agreement', 'bank_auth': 'Bank/ACH Authorization', 'other': 'Document'}

def _slug_segment(text):
    return re.sub(r'[^A-Za-z0-9]+', '_', (text or '')).strip('_').lower()

def build_download_filename(contractor_name, doc_type, doc_title):
    """firstname.lastname.doctype — e.g. jane.smith.w9 or jane.smith.instructor_agreement"""
    parts = [p for p in (contractor_name or '').split() if p]
    first = _slug_segment(parts[0]) if parts else 'contractor'
    last = _slug_segment(parts[-1]) if len(parts) > 1 else ''
    if doc_type == 'w9':
        doc_slug = 'w9'
    else:
        doc_slug = _slug_segment(os.path.splitext(doc_title or '')[0]) or _slug_segment(doc_type) or 'document'
    return '.'.join([p for p in (first, last, doc_slug) if p])

def signed_doc_url(public_id, resource_type='raw', fmt=None, download_name=None, access_type='private', version=None, inline=False):
    """Time-limited link for a restricted Cloudinary asset.
    - 'authenticated' assets: delivered via a normal signed CDN URL, which supports a custom
      download filename via the fl_attachment:<name> transformation flag. This requires the
      asset's REAL version number (as returned by the upload call) — without it, the SDK
      falls back to a placeholder "v1" that doesn't match the asset Cloudinary actually has,
      and the signature check fails with "Unauthenticated access" even though the URL looks
      well-formed. inline=True omits the attachment flag entirely, so the browser renders the
      file (e.g. a PDF viewer) instead of forcing a download — only supported for this type.
    - 'private' assets (legacy — uploaded before this fix): NOT servable through the CDN at all.
      Must go through Cloudinary's separate /download API (private_download_url), which only
      supports a boolean attachment flag — Cloudinary always names the file after its own
      internal ID, with no way to override it, and there's no inline-view option. Kept only
      so older documents still download; inline=True is not honored for these."""
    safe_name = None
    if download_name:
        cleaned = re.sub(r'[\\/:"*?<>|]+', ' ', download_name).strip()
        if cleaned:
            safe_name = cleaned

    if access_type == 'authenticated':
        # Transformations (including fl_attachment, which sets the filename) only work on
        # image/video assets — raw assets 400 outright if you try. New documents always
        # upload as resource_type='image' now, but a few got uploaded as 'raw' during the
        # brief window before that fix; this keeps those downloadable (generic name only)
        # instead of erroring out.
        can_use_flags = (resource_type or 'image') != 'raw'
        flags_value = None
        if inline:
            flags_value = None  # no attachment flag at all — browser renders it inline
        elif can_use_flags:
            if safe_name:
                # Cloudinary's transformation syntax splits on '.' to separate multiple
                # flags, so a literal dot inside the filename (e.g. "jane.smith.w9") gets
                # misparsed as extra, invalid flags. Escaping it as %2E is Cloudinary's
                # documented workaround; it still comes through as a literal dot in the
                # actual downloaded filename.
                escaped_name = safe_name.replace('.', '%2E')
                flags_value = f'attachment:{escaped_name}'
            else:
                flags_value = 'attachment'
        url, _opts = cloudinary.utils.cloudinary_url(
            public_id,
            resource_type=resource_type or 'image',
            type='authenticated',
            sign_url=True,
            secure=True,
            format=fmt or 'pdf',
            flags=flags_value,
            version=version,
            expires_at=int(time.time()) + 300,
        )
        return url

    if inline:
        raise ValueError('Preview isn\'t available for this document — it was uploaded before in-browser viewing was supported. Download it instead.')

    return cloudinary.utils.private_download_url(
        public_id,
        fmt or 'pdf',
        resource_type=resource_type or 'raw',
        type='private',
        attachment=safe_name or True,
        expires_at=int(time.time()) + 300,
    )

def scrub_contractor(row):
    d = dict(row)
    d.pop('ein_ssn_encrypted', None)
    return d

@app.route('/api/contractors', methods=['GET'])
def list_contractors():
    u, err = require_contractor_access()
    if err: return err
    conn = get_db()
    rows = conn.execute('''
        SELECT ct.*,
          EXISTS(SELECT 1 FROM bb_contractor_documents d WHERE d.contractor_id=ct.id AND d.doc_type='w9') AS has_w9,
          EXISTS(SELECT 1 FROM bb_contractor_documents d WHERE d.contractor_id=ct.id AND d.doc_type='agreement') AS has_agreement,
          (SELECT COALESCE(SUM(amount),0) FROM bb_contractor_payments p WHERE p.contractor_id=ct.id AND p.status='paid') AS total_paid
        FROM bb_contractors ct ORDER BY ct.status ASC, ct.name ASC
    ''').fetchall()
    conn.close()
    return jsonify([scrub_contractor(r) for r in rows])

@app.route('/api/contractors', methods=['POST'])
def create_contractor():
    u, err = require_contractor_access()
    if err: return err
    data = request.json or {}
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'Contractor name is required'}), 400
    conn = get_db()
    c = conn.execute('''INSERT INTO bb_contractors
        (name, business_name, contact_email, contact_phone, address, tax_classification, notes, created_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id''',
        (name, data.get('business_name'), data.get('contact_email'), data.get('contact_phone'),
         data.get('address'), data.get('tax_classification', 'individual'), data.get('notes'), u['id']))
    cid = c.fetchone()['id']
    conn.commit(); conn.close()
    log_action(u['id'], 'created_contractor', 'contractor', cid, name)
    return jsonify({'ok': True, 'id': cid})

@app.route('/api/contractors/<int:cid>', methods=['GET'])
def get_contractor(cid):
    u, err = require_contractor_access()
    if err: return err
    conn = get_db()
    ct = conn.execute('SELECT * FROM bb_contractors WHERE id=%s', (cid,)).fetchone()
    if not ct:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    docs = conn.execute('''SELECT d.id, d.doc_type, d.filename, d.format, d.effective_date, d.expires_at, d.uploaded_by, d.uploaded_at,
                           (SELECT sr.custom_fields::json->>'class_workshop' FROM bb_signing_requests sr
                            WHERE sr.final_document_id = d.id LIMIT 1) AS class_workshop
                           FROM bb_contractor_documents d WHERE d.contractor_id=%s ORDER BY d.uploaded_at DESC''', (cid,)).fetchall()
    banks = conn.execute('''SELECT id, nickname, account_holder_name, account_type, routing_last4, account_last4,
                            is_primary, is_active, created_at
                            FROM bb_contractor_bank_accounts WHERE contractor_id=%s
                            ORDER BY is_primary DESC, created_at''', (cid,)).fetchall()
    payments = conn.execute('''SELECT p.*, u.name AS paid_by_name FROM bb_contractor_payments p
                               LEFT JOIN bb_users u ON p.paid_by = u.id
                               WHERE p.contractor_id=%s ORDER BY p.payment_date DESC, p.id DESC''', (cid,)).fetchall()
    conn.close()
    payments = [dict(p) for p in payments]
    if payments:
        conn2 = get_db()
        for p in payments:
            # rolecall_event_id may point to a real `events` row, or a synthetic
            # 'session_<program_sessions.id>' id for a registered class session
            # that never got a real calendar event created for it (see
            # get_contractor_payable_events) — resolve both.
            linked = conn2.execute('''
                SELECT e.name, e.event_date FROM bb_contractor_payment_events cpe
                    JOIN events e ON e.id = cpe.rolecall_event_id
                    WHERE cpe.payment_id=%s
                UNION ALL
                SELECT ps.name, ps.start_date AS event_date FROM bb_contractor_payment_events cpe
                    JOIN program_sessions ps ON 'session_' || ps.id = cpe.rolecall_event_id
                    WHERE cpe.payment_id=%s
                ORDER BY event_date''', (p['id'], p['id'])).fetchall()
            p['linked_classes'] = [dict(l) for l in linked]
        conn2.close()
    return jsonify({
        'contractor': scrub_contractor(ct),
        'documents': [dict(d) for d in docs],
        'bank_accounts': [dict(b) for b in banks],
        'payments': payments,
        'total_paid': sum(p['amount'] for p in payments if p['status'] == 'paid')
    })

@app.route('/api/contractors/<int:cid>', methods=['PUT'])
def update_contractor(cid):
    u, err = require_contractor_access()
    if err: return err
    data = request.json or {}
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'Contractor name is required'}), 400
    conn = get_db()
    conn.execute('''UPDATE bb_contractors SET name=%s, business_name=%s, contact_email=%s, contact_phone=%s,
        address=%s, tax_classification=%s, status=%s, notes=%s,
        updated_at=to_char(now(),'YYYY-MM-DD HH24:MI:SS') WHERE id=%s''',
        (name, data.get('business_name'), data.get('contact_email'), data.get('contact_phone'),
         data.get('address'), data.get('tax_classification'), data.get('status', 'active'), data.get('notes'), cid))
    conn.commit(); conn.close()
    log_action(u['id'], 'updated_contractor', 'contractor', cid, name)
    return jsonify({'ok': True})

@app.route('/api/contractors/<int:cid>', methods=['DELETE'])
def delete_contractor(cid):
    u = current_user()
    if not u or u['role'] != 'admin':
        return jsonify({'error': 'Insufficient permissions'}), 403
    conn = get_db()
    n = conn.execute('SELECT COUNT(*) AS n FROM bb_contractor_payments WHERE contractor_id=%s', (cid,)).fetchone()['n']
    if n > 0:
        conn.close()
        return jsonify({'error': 'This contractor has recorded payments and can\'t be deleted — mark them inactive instead.'}), 400
    docs = conn.execute('SELECT * FROM bb_contractor_documents WHERE contractor_id=%s', (cid,)).fetchall()
    for doc in docs:
        try:
            cloudinary.uploader.destroy(doc['cloud_public_id'], resource_type=doc['resource_type'] or 'raw', type=doc['access_type'] or 'private')
        except Exception as e:
            print(f"[CONTRACTOR DELETE] Cloudinary destroy failed: {e}")
    conn.execute('DELETE FROM bb_contractors WHERE id=%s', (cid,))
    conn.commit(); conn.close()
    log_action(u['id'], 'deleted_contractor', 'contractor', cid)
    return jsonify({'ok': True})

# ── Tax ID (SSN/EIN) ────────────────────────────────────────────────────────
@app.route('/api/contractors/<int:cid>/tax-id', methods=['PUT'])
def set_contractor_tax_id(cid):
    u, err = require_contractor_access()
    if err: return err
    data = request.json or {}
    tax_id = (data.get('tax_id') or '').strip()
    if not tax_id:
        return jsonify({'error': 'Tax ID is required'}), 400
    conn = get_db()
    conn.execute('''UPDATE bb_contractors SET ein_ssn_encrypted=%s, ein_ssn_last4=%s, tax_id_type=%s,
        updated_at=to_char(now(),'YYYY-MM-DD HH24:MI:SS') WHERE id=%s''',
        (encrypt_value(tax_id), last4(tax_id), data.get('tax_id_type', 'ssn'), cid))
    conn.commit(); conn.close()
    log_action(u['id'], 'updated_contractor_tax_id', 'contractor', cid)
    return jsonify({'ok': True})

@app.route('/api/contractors/<int:cid>/tax-id/reveal', methods=['POST'])
def reveal_contractor_tax_id(cid):
    u, err = require_contractor_access()
    if err: return err
    data = request.json or {}
    if not verify_password(u, data.get('password', '')):
        log_action(u['id'], 'failed_reveal_attempt', 'contractor', cid, 'tax_id')
        return jsonify({'error': 'Incorrect password'}), 403
    conn = get_db()
    ct = conn.execute('SELECT ein_ssn_encrypted, tax_id_type FROM bb_contractors WHERE id=%s', (cid,)).fetchone()
    conn.close()
    if not ct or not ct['ein_ssn_encrypted']:
        return jsonify({'error': 'No tax ID on file'}), 404
    log_action(u['id'], 'revealed_contractor_tax_id', 'contractor', cid)
    return jsonify({'tax_id': decrypt_value(ct['ein_ssn_encrypted']), 'tax_id_type': ct['tax_id_type']})

# ── Documents (W9s, signed agreements, etc.) — stored privately in Cloudinary ──
@app.route('/api/contractors/<int:cid>/documents', methods=['POST'])
def upload_contractor_document(cid):
    u, err = require_contractor_access()
    if err: return err
    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400
    file = request.files['file']
    doc_type = request.form.get('doc_type', 'other')
    if not cloudinary.config().cloud_name:
        return jsonify({'error': 'Cloudinary not configured.'}), 500
    try:
        result = cloudinary.uploader.upload(
            file,
            folder=f'bloombooks/contractors/{cid}',
            resource_type='auto',
            type='private',
            use_filename=True,
            unique_filename=True
        )
        conn = get_db()
        conn.execute('''INSERT INTO bb_contractor_documents
            (contractor_id, doc_type, filename, cloud_public_id, resource_type, access_type, cloud_version, format, effective_date, expires_at, uploaded_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
            (cid, doc_type, file.filename, result['public_id'], result.get('resource_type', 'raw'), 'private',
             result.get('version'), result.get('format'), request.form.get('effective_date') or None,
             request.form.get('expires_at') or None, u['id']))
        conn.commit(); conn.close()
        log_action(u['id'], 'uploaded_contractor_document', 'contractor', cid, f"doc_type={doc_type}")
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/contractors/<int:cid>/documents/<int:did>/download', methods=['GET'])
def download_contractor_document(cid, did):
    u, err = require_contractor_access()
    if err: return err
    inline = request.args.get('inline') == '1'
    conn = get_db()
    doc = conn.execute('''SELECT d.*, c.name AS contractor_name FROM bb_contractor_documents d
                          JOIN bb_contractors c ON c.id = d.contractor_id
                          WHERE d.id=%s AND d.contractor_id=%s''', (did, cid)).fetchone()
    conn.close()
    if not doc:
        return jsonify({'error': 'Not found'}), 404
    try:
        download_name = build_download_filename(doc['contractor_name'], doc['doc_type'], doc['filename'])
        url = signed_doc_url(doc['cloud_public_id'], doc['resource_type'], doc['format'],
                              download_name=download_name, access_type=doc['access_type'] or 'private',
                              version=doc['cloud_version'], inline=inline)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    log_action(u['id'], 'viewed_contractor_document' if inline else 'downloaded_contractor_document', 'contractor', cid, f"doc_type={doc['doc_type']}")
    return jsonify({'url': url})

@app.route('/api/contractors/<int:cid>/documents/<int:did>/file', methods=['GET'])
def serve_contractor_document(cid, did):
    """Streams a contractor document through BloomBooks instead of handing out
    a Cloudinary link. Every stored document is a 'private' Cloudinary asset,
    which Cloudinary will only hand over as a nameless download — so viewing
    in the browser was impossible and downloads came without a .pdf extension.
    Fetching it here lets us set the real file type, a proper filename, and
    inline (view) vs attachment (download). Same access rules and audit log."""
    u, err = require_contractor_access()
    if err:
        return err
    inline = request.args.get('inline') == '1'
    conn = get_db()
    doc = conn.execute('''SELECT d.*, c.name AS contractor_name FROM bb_contractor_documents d
                          JOIN bb_contractors c ON c.id = d.contractor_id
                          WHERE d.id=%s AND d.contractor_id=%s''', (did, cid)).fetchone()
    conn.close()
    if not doc:
        return _doc_error_page('That document wasn’t found.', 404)
    doc = dict(doc)
    try:
        if (doc.get('access_type') or 'private') == 'authenticated':
            url = signed_doc_url(doc['cloud_public_id'], doc['resource_type'], doc['format'],
                                 access_type='authenticated', version=doc['cloud_version'], inline=True)
        else:
            url = cloudinary.utils.private_download_url(
                doc['cloud_public_id'], doc['format'] or 'pdf',
                resource_type=doc['resource_type'] or 'raw', type='private',
                attachment=False, expires_at=int(time.time()) + 300)
        r = req_lib.get(url, timeout=30)
        if r.status_code != 200:
            app.logger.warning(f'Contractor doc {did}: Cloudinary returned {r.status_code}')
            return _doc_error_page('Couldn’t get the file from storage right now. Try again in a moment.', 502)
        data = r.content
    except Exception as e:
        app.logger.warning(f'Contractor doc {did} fetch failed: {e}')
        return _doc_error_page('Couldn’t get the file from storage right now. Try again in a moment.', 502)

    # Work out the real file type: trust the bytes first, then what Cloudinary recorded
    if data[:5] == b'%PDF-':
        ext, mime = 'pdf', 'application/pdf'
    else:
        ext = (doc.get('format') or os.path.splitext(doc.get('filename') or '')[1].lstrip('.') or 'bin').lower()
        mime = mimetypes.types_map.get('.' + ext, 'application/octet-stream')
    name = build_download_filename(doc['contractor_name'], doc['doc_type'], doc['filename']) + '.' + ext
    log_action(u['id'], 'viewed_contractor_document' if inline else 'downloaded_contractor_document',
               'contractor', cid, f"doc_type={doc['doc_type']}")
    resp = send_file(io.BytesIO(data), mimetype=mime, as_attachment=not inline, download_name=name)
    resp.headers['Cache-Control'] = 'no-store, private'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp

def _doc_error_page(msg, status):
    """Errors for the view/download tab are read by a person, not by our JS."""
    html = ('<!DOCTYPE html><html><body style="font-family:-apple-system,sans-serif;padding:40px;color:#333">'
            f'<h3 style="margin:0 0 8px">Document unavailable</h3><p>{msg}</p></body></html>')
    return html, status, {'Content-Type': 'text/html; charset=utf-8'}

@app.route('/api/contractors/<int:cid>/documents/<int:did>', methods=['DELETE'])
def delete_contractor_document(cid, did):
    u, err = require_contractor_access()
    if err: return err
    conn = get_db()
    doc = conn.execute('SELECT * FROM bb_contractor_documents WHERE id=%s AND contractor_id=%s', (did, cid)).fetchone()
    if not doc:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    try:
        cloudinary.uploader.destroy(doc['cloud_public_id'], resource_type=doc['resource_type'] or 'raw', type=doc['access_type'] or 'private')
    except Exception as e:
        print(f"[CONTRACTOR DOC DELETE] Cloudinary destroy failed: {e}")
    try:
        # A signed document is linked back to the signing request that produced it —
        # clear that link first so deleting the document doesn't hit a foreign-key error.
        conn.execute('UPDATE bb_signing_requests SET final_document_id=NULL WHERE final_document_id=%s', (did,))
        conn.execute('DELETE FROM bb_contractor_documents WHERE id=%s', (did,))
        conn.commit()
    except Exception as e:
        conn.close()
        return jsonify({'error': f'Could not delete document: {e}'}), 500
    conn.close()
    log_action(u['id'], 'deleted_contractor_document', 'contractor', cid, f"doc_type={doc['doc_type']}")
    return jsonify({'ok': True})

# ── Bank accounts (ACH/routing/account numbers — encrypted at rest) ────────────
@app.route('/api/contractors/<int:cid>/bank-accounts', methods=['POST'])
def add_contractor_bank_account(cid):
    u, err = require_contractor_access()
    if err: return err
    data = request.json or {}
    routing = (data.get('routing_number') or '').strip()
    account = (data.get('account_number') or '').strip()
    if not account:
        return jsonify({'error': 'Account number is required'}), 400
    conn = get_db()
    if data.get('is_primary'):
        conn.execute('UPDATE bb_contractor_bank_accounts SET is_primary=0 WHERE contractor_id=%s', (cid,))
    conn.execute('''INSERT INTO bb_contractor_bank_accounts
        (contractor_id, nickname, account_holder_name, account_type,
         routing_number_encrypted, routing_last4, account_number_encrypted, account_last4, is_primary, created_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
        (cid, data.get('nickname'), data.get('account_holder_name'), data.get('account_type', 'checking'),
         encrypt_value(routing), last4(routing), encrypt_value(account), last4(account),
         1 if data.get('is_primary') else 0, u['id']))
    conn.commit(); conn.close()
    log_action(u['id'], 'added_contractor_bank_account', 'contractor', cid, f"account ending {last4(account)}")
    return jsonify({'ok': True})

@app.route('/api/contractors/<int:cid>/bank-accounts/<int:bid>/reveal', methods=['POST'])
def reveal_contractor_bank_account(cid, bid):
    u, err = require_contractor_access()
    if err: return err
    data = request.json or {}
    if not verify_password(u, data.get('password', '')):
        log_action(u['id'], 'failed_reveal_attempt', 'contractor', cid, f"bank_account_id={bid}")
        return jsonify({'error': 'Incorrect password'}), 403
    conn = get_db()
    acct = conn.execute('SELECT * FROM bb_contractor_bank_accounts WHERE id=%s AND contractor_id=%s', (bid, cid)).fetchone()
    conn.close()
    if not acct:
        return jsonify({'error': 'Not found'}), 404
    log_action(u['id'], 'revealed_contractor_bank_account', 'contractor', cid, f"bank_account_id={bid}")
    return jsonify({
        'routing_number': decrypt_value(acct['routing_number_encrypted']),
        'account_number': decrypt_value(acct['account_number_encrypted']),
        'account_holder_name': acct['account_holder_name']
    })

@app.route('/api/contractors/<int:cid>/bank-accounts/<int:bid>', methods=['DELETE'])
def delete_contractor_bank_account(cid, bid):
    u, err = require_contractor_access()
    if err: return err
    conn = get_db()
    try:
        # Clear any payment records' reference to this bank account first, so the
        # delete doesn't hit a foreign-key error — the payment itself is untouched.
        conn.execute('UPDATE bb_contractor_payments SET bank_account_id=NULL WHERE bank_account_id=%s', (bid,))
        conn.execute('DELETE FROM bb_contractor_bank_accounts WHERE id=%s AND contractor_id=%s', (bid, cid))
        conn.commit()
    except Exception as e:
        conn.close()
        return jsonify({'error': f'Could not delete bank account: {e}'}), 500
    conn.close()
    log_action(u['id'], 'deleted_contractor_bank_account', 'contractor', cid, f"bank_account_id={bid}")
    return jsonify({'ok': True})

# ── Payments ─────────────────────────────────────────────────────────────────

# ── Instructor pay per class — a straight port of RoleCall's
# instructor_pay_for_event() so both apps always agree on what a session pays.
# Keep these in step with RoleCall (app.py: _reg_student_key, _reg_net_cents,
# instructor_pay_for_event).
def _rc_reg_student_key(r):
    if r.get('youth_id'):
        return 'y:' + str(r['youth_id'])
    nm = ((r.get('child_first_name') or '') + ' ' + (r.get('child_last_name') or '')).strip().lower()
    if r.get('registration_form_type') == 'adult' and not nm:
        nm = (r.get('guardian_name') or '').strip().lower()
    return 'n:' + (r.get('guardian_email') or '').strip().lower() + '|' + ' '.join(nm.split())

def _rc_reg_student_name(r):
    nm = ((r.get('child_first_name') or '') + ' ' + (r.get('child_last_name') or '')).strip()
    return nm or (r.get('guardian_name') or '').strip() or 'Student'

def _rc_reg_net_cents(r):
    if r.get('is_comped'):
        return 0
    paid = r.get('amount_paid_cents')
    if paid is None:
        paid = r.get('amount_paid') or 0
    return max(0, int(paid or 0) + int(r.get('gift_cert_cents') or 0) - int(r.get('refund_amount_cents') or 0))

def _rc_hours(start_time, end_time):
    """RoleCall's _hours_between, plus AM/PM and seconds tolerance."""
    sm, em = _pc_minutes(start_time), _pc_minutes(end_time)
    if sm is None or em is None:
        return 0.0
    diff = em - sm
    if diff < 0:
        diff += 24 * 60
    return diff / 60.0

def rc_instructor_pay_for_event(conn, prog, ev, own_keys, cache):
    rate_type = prog.get('pay_rate_type') or 'hourly'
    rate = float(prog.get('pay_rate_amount') or 0)
    own_rate = prog.get('own_student_rate')
    own_rate = float(own_rate) if own_rate not in (None, '') else None
    hours = _rc_hours(ev.get('start_time') or '', ev.get('end_time') or '') \
        or _rc_hours(prog.get('meeting_start_time') or '', prog.get('meeting_end_time') or '')
    if 'regs' not in cache:
        cache['regs'] = [dict(r) for r in conn.execute("""SELECT id, youth_id, child_first_name, child_last_name, guardian_name, guardian_email,
            registration_form_type, session_ids, amount_paid_cents, amount_paid, gift_cert_cents, refund_amount_cents, is_comped, status
            FROM program_registrations WHERE program_id=%s AND status NOT IN ('cancelled','waitlisted','pending_payment')""",
            (prog['id'],)).fetchall()]
        row = conn.execute("""SELECT COUNT(*) AS n FROM events WHERE program_id=%s
            AND COALESCE(status,'active') != 'cancelled'""", (prog['id'],)).fetchone()
        cache['n_events'] = (row['n'] if row else 0) or 1
    students = []
    sid = ev.get('linked_session_id')
    for r in cache['regs']:
        try:
            sids = json.loads(r.get('session_ids') or '[]') or []
        except Exception:
            sids = []
        if sid:
            if sid not in sids:
                continue
            share = _rc_reg_net_cents(r) / max(1, len(sids))
        else:
            if sids:
                continue
            share = _rc_reg_net_cents(r) / max(1, int(cache['n_events']))
        students.append((_rc_reg_student_name(r), _rc_reg_student_key(r) in own_keys, share))
    revenue = sum(x[2] for x in students)
    own_any = bool(sid) and any(x[1] for x in students)
    if rate_type == 'percent':
        amount = sum(x[2] * ((own_rate if (x[1] and own_rate is not None) else rate) / 100.0) for x in students) / 100.0
        used = own_rate if (own_any and own_rate is not None and all(x[1] for x in students)) else rate
    else:
        used = own_rate if (own_any and own_rate is not None) else rate
        amount = used if rate_type == 'per_class' else used * hours
    breakdown = []
    for x in students:
        if rate_type == 'percent':
            r_ = own_rate if (x[1] and own_rate is not None) else rate
            amt = x[2] * r_ / 100.0 / 100.0
        else:
            r_ = used
            amt = amount / len(students)
        breakdown.append({'name': x[0], 'own': bool(x[1] and own_rate is not None), 'rate': r_,
                          'amount': round(amt, 2), 'revenue': round(x[2] / 100.0, 2)})
    return {'amount': round(amount, 2), 'rate_type': rate_type, 'rate': used, 'hours': round(hours, 2),
            'revenue': round(revenue / 100.0, 2), 'breakdown': breakdown,
            'own_student': any(x[1] for x in students) and own_rate is not None}

@app.route('/api/contractors/<int:cid>/payable-events', methods=['GET'])
def get_contractor_payable_events(cid):
    """Pulls the RoleCall volunteer linked to this contractor and shows their
    paid-instruction programs, broken down by individual event/session — each
    one's pay rate and suggested amount, and whether it's already been covered
    by a previous payment. RoleCall shares this same database, so this queries
    its tables directly. Session length comes from the program's own scheduled
    meeting time (meeting_start_time/meeting_end_time) — RoleCall doesn't track
    per-session instructor hours, so there's nothing to log or wait on.

    Pass ?exclude_payment_id=<pid> when editing an existing payment's links:
    that payment's own links won't count as "already paid" (so its checked
    sessions show up editable, not locked), and each event includes whether
    it's currently linked to that payment so the picker can pre-check it."""
    u, err = require_contractor_access()
    if err: return err
    exclude_payment_id = request.args.get('exclude_payment_id', type=int)
    conn = get_db()
    vol = conn.execute('SELECT id, name FROM volunteers WHERE bb_contractor_id=%s', (cid,)).fetchone()
    if not vol:
        conn.close()
        return jsonify({'linked': False, 'programs': []})
    programs = conn.execute('''SELECT id, name, instructor_expected_pay, pay_rate_type, pay_rate_amount, own_student_rate,
        meeting_start_time, meeting_end_time FROM youth_programs
        WHERE instructor_id=%s AND is_paid_instruction=TRUE ORDER BY start_date DESC NULLS LAST''',
        (vol['id'],)).fetchall()
    already_linked_ids = set()
    if exclude_payment_id:
        rows = conn.execute('SELECT rolecall_event_id FROM bb_contractor_payment_events WHERE payment_id=%s',
                             (exclude_payment_id,)).fetchall()
        already_linked_ids = {r['rolecall_event_id'] for r in rows}
    result_programs = []
    for p in programs:
        pay_rate_type = p.get('pay_rate_type') or 'hourly'
        pay_rate_amount = float(p.get('pay_rate_amount') or 0)
        session_hours = _pc_hours_between(p.get('meeting_start_time') or '', p.get('meeting_end_time') or '')
        if pay_rate_type == 'per_class':
            suggested_per_session = pay_rate_amount
        else:
            suggested_per_session = round(pay_rate_amount * session_hours, 2)
        events = conn.execute('''SELECT id, name, event_date, start_time, end_time, linked_session_id FROM events
            WHERE program_id=%s ORDER BY event_date''', (p['id'],)).fetchall()
        p = dict(p)
        own_keys = {r['student_key'] for r in conn.execute(
            'SELECT student_key FROM program_own_students WHERE program_id=%s', (p['id'],)).fetchall()}
        pay_cache = {}
        events = [dict(e) for e in events]
        # Registered class sessions don't always get a real `events` row —
        # RoleCall only creates one when someone confirms it for hour-logging/
        # ELIC/staffing purposes, to avoid flooding the calendar with a bulk-
        # imported schedule's worth of unconfirmed slots. Surface those too
        # (using the same synthetic 'session_<id>' id RoleCall's own calendar
        # merge uses) so they're visible here — but they stay unpayable until
        # a real event exists and hours get logged against it (see below);
        # hours can only ever be logged against a real events.id, never a
        # program_sessions.id directly.
        sessions = conn.execute('''SELECT ps.id, ps.name, ps.start_date FROM program_sessions ps
            WHERE ps.program_id=%s AND ps.start_date IS NOT NULL AND ps.start_date != ''
            AND EXISTS (SELECT 1 FROM program_registrations pr
                WHERE pr.program_id=ps.program_id
                AND pr.session_ids LIKE '%%"' || ps.id || '"%%'
                AND pr.status NOT IN ('cancelled','waitlisted'))
            AND NOT EXISTS (SELECT 1 FROM events e3 WHERE e3.linked_session_id=ps.id)
            ORDER BY ps.start_date''', (p['id'],)).fetchall()
        for s in sessions:
            events.append({'id': 'session_' + s['id'], 'name': s['name'] or 'Session', 'event_date': s['start_date'], 'is_synthetic': True})
        events.sort(key=lambda e: e['event_date'] or '')
        event_list = []
        for e in events:
            # Hard gate: a session is only payable once someone's logged paid-
            # instruction hours against it — that's the confirmation the class
            # actually happened, and pay typically follows that logging, not
            # the other way around. Synthetic (no real event yet) sessions
            # can never have hours logged, so they're never payable as-is.
            if e.get('is_synthetic'):
                logged_hours = 0.0
            else:
                logged_row = conn.execute('''SELECT COALESCE(SUM(hours),0) as t FROM hours
                    WHERE event_id=%s AND volunteer_id=%s AND pay_type='paid_instruction' ''',
                    (e['id'], vol['id'])).fetchone()
                logged_hours = float(logged_row['t']) if logged_row else 0.0
            has_logged_hours = logged_hours > 0
            # Same calculation RoleCall uses (hourly / per class / percent of
            # what the students paid, with the own-student rate where flagged).
            if e.get('is_synthetic'):
                pay = {'amount': 0.0, 'rate_type': pay_rate_type, 'rate': pay_rate_amount, 'hours': 0,
                       'revenue': 0, 'breakdown': [], 'own_student': False}
            else:
                pay = rc_instructor_pay_for_event(conn, p, e, own_keys, pay_cache)
            amount = pay['amount']
            paid_q = '''SELECT cp.amount FROM bb_contractor_payment_events cpe
                JOIN bb_contractor_payments cp ON cp.id = cpe.payment_id
                WHERE cpe.rolecall_event_id=%s AND cp.status != 'void\''''
            params = [e['id']]
            if exclude_payment_id:
                paid_q += ' AND cpe.payment_id != %s'
                params.append(exclude_payment_id)
            paid_q += ' LIMIT 1'
            paid_row = conn.execute(paid_q, tuple(params)).fetchone()
            event_list.append({
                'id': e['id'], 'name': e['name'], 'event_date': e['event_date'],
                'session_hours': round(session_hours, 2),
                'suggested_amount': amount,
                'pay': pay,
                'already_paid': bool(paid_row),
                'has_logged_hours': has_logged_hours,
                'logged_hours': round(logged_hours, 2),
                'linked_to_this_payment': e['id'] in already_linked_ids,
            })
        paid_event_count = sum(1 for e in event_list if e['already_paid'])
        result_programs.append({
            'program_id': p['id'], 'program_name': p['name'],
            'expected_pay': float(p['instructor_expected_pay'] or 0),
            'pay_rate_type': pay_rate_type,
            'pay_rate_amount': pay_rate_amount,
            'own_student_rate': (float(p['own_student_rate']) if p.get('own_student_rate') not in (None, '') else None),
            'session_hours': round(session_hours, 2),
            'suggested_per_session': suggested_per_session,
            'events': event_list,
            'total_events': len(event_list),
            'paid_event_count': paid_event_count,
            'fully_paid': len(event_list) > 0 and paid_event_count == len(event_list),
        })
    conn.close()
    return jsonify({'linked': True, 'volunteer_name': vol['name'], 'programs': result_programs})

@app.route('/api/contractors/payments/<int:pid>/events', methods=['PUT'])
def update_contractor_payment_events(pid):
    """Edit which RoleCall classes an already-recorded payment is applied to,
    without touching the amount, date, method, or anything else about the
    payment itself. Fully replaces the linked set with whatever's passed."""
    u, err = require_contractor_access()
    if err: return err
    data = request.json or {}
    event_ids = data.get('event_ids') or []
    conn = get_db()
    pay = conn.execute('SELECT id, contractor_id, status FROM bb_contractor_payments WHERE id=%s', (pid,)).fetchone()
    if not pay:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    if pay['status'] == 'void':
        conn.close(); return jsonify({'error': 'This payment has been voided — class links can\'t be edited on a void payment'}), 400
    conn.execute('DELETE FROM bb_contractor_payment_events WHERE payment_id=%s', (pid,))
    for eid in event_ids:
        if eid:
            conn.execute('INSERT INTO bb_contractor_payment_events (payment_id, rolecall_event_id) VALUES (%s,%s)', (pid, eid))
    conn.commit(); conn.close()
    log_action(u['id'], 'edited_contractor_payment_classes', 'contractor', pay['contractor_id'], f"payment_id={pid} events={len(event_ids)}")
    return jsonify({'ok': True})

@app.route('/api/contractors/<int:cid>/payments', methods=['POST'])
def add_contractor_payment(cid):
    u, err = require_contractor_access()
    if err: return err
    data = request.json or {}
    try:
        amount = float(data.get('amount'))
    except (TypeError, ValueError):
        amount = 0
    method = (data.get('method') or '').strip()
    payment_date = (data.get('payment_date') or '').strip()
    event_ids = data.get('event_ids') or []
    if amount <= 0 or not method or not payment_date:
        return jsonify({'error': 'Amount, method, and payment date are required'}), 400
    conn = get_db()
    c = conn.execute('''INSERT INTO bb_contractor_payments
        (contractor_id, amount, method, bank_account_id, payment_date, reference_number, budget_id, request_id, memo, paid_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id''',
        (cid, amount, method, data.get('bank_account_id') or None, payment_date, data.get('reference_number'),
         data.get('budget_id') or None, data.get('request_id') or None, data.get('memo'), u['id']))
    pid = c.fetchone()['id']
    for eid in event_ids:
        if eid:
            conn.execute('INSERT INTO bb_contractor_payment_events (payment_id, rolecall_event_id) VALUES (%s,%s)', (pid, eid))
    conn.commit(); conn.close()
    log_action(u['id'], 'recorded_contractor_payment', 'contractor', cid, f"payment_id={pid} amount={amount} method={method}")
    return jsonify({'ok': True, 'id': pid})

@app.route('/api/contractors/payments/<int:pid>/void', methods=['POST'])
def void_contractor_payment(pid):
    u, err = require_contractor_access()
    if err: return err
    data = request.json or {}
    conn = get_db()
    pay = conn.execute('SELECT * FROM bb_contractor_payments WHERE id=%s', (pid,)).fetchone()
    if not pay:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    conn.execute("UPDATE bb_contractor_payments SET status='void', void_reason=%s WHERE id=%s",
                 (data.get('reason', ''), pid))
    # Free up the events this payment covered so they can be paid again —
    # a void means the payment didn't actually happen (or was a mistake).
    conn.execute('DELETE FROM bb_contractor_payment_events WHERE payment_id=%s', (pid,))
    conn.commit(); conn.close()
    log_action(u['id'], 'voided_contractor_payment', 'contractor', pay['contractor_id'], f"payment_id={pid}")
    return jsonify({'ok': True})

# ── Access / audit trail for a contractor ───────────────────────────────────
@app.route('/api/contractors/<int:cid>/audit', methods=['GET'])
def contractor_audit(cid):
    u, err = require_contractor_access()
    if err: return err
    conn = get_db()
    rows = conn.execute('''SELECT a.*, u.name AS user_name FROM bb_audit_log a
                           LEFT JOIN bb_users u ON a.user_id = u.id
                           WHERE a.entity_type='contractor' AND a.entity_id=%s
                           ORDER BY a.created_at DESC LIMIT 200''', (cid,)).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

# ─── Document templates (agreements) ───────────────────────────────────────────
@app.route('/api/document-templates', methods=['GET'])
def list_document_templates():
    u, err = require_contractor_access()
    if err: return err
    doc_type = request.args.get('doc_type', 'agreement')
    conn = get_db()
    rows = conn.execute('SELECT * FROM bb_document_templates WHERE doc_type=%s ORDER BY name', (doc_type,)).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

@app.route('/api/document-templates', methods=['POST'])
def create_document_template():
    u, err = require_contractor_access()
    if err: return err
    data = request.json or {}
    name = (data.get('name') or '').strip()
    body = (data.get('body') or '').strip()
    if not name or not body:
        return jsonify({'error': 'Name and body are required'}), 400
    conn = get_db()
    try:
        c = conn.execute('INSERT INTO bb_document_templates (name, doc_type, body, created_by) VALUES (%s,%s,%s,%s) RETURNING id',
                          (name, data.get('doc_type', 'agreement'), body, u['id']))
        tid = c.fetchone()['id']
        conn.commit()
    except Exception as e:
        conn.close()
        msg = 'A template with that name already exists' if 'unique' in str(e).lower() else str(e)
        return jsonify({'error': msg}), 400
    conn.close()
    log_action(u['id'], 'created_document_template', 'template', tid, name)
    return jsonify({'ok': True, 'id': tid})

@app.route('/api/document-templates/<int:tid>', methods=['PUT'])
def update_document_template(tid):
    u, err = require_contractor_access()
    if err: return err
    data = request.json or {}
    name = (data.get('name') or '').strip()
    body = (data.get('body') or '').strip()
    if not name or not body:
        return jsonify({'error': 'Name and body are required'}), 400
    conn = get_db()
    conn.execute("UPDATE bb_document_templates SET name=%s, body=%s, updated_at=to_char(now(),'YYYY-MM-DD HH24:MI:SS') WHERE id=%s",
                 (name, body, tid))
    conn.commit(); conn.close()
    log_action(u['id'], 'updated_document_template', 'template', tid, name)
    return jsonify({'ok': True})

@app.route('/api/document-templates/<int:tid>', methods=['DELETE'])
def delete_document_template(tid):
    u, err = require_contractor_access()
    if err: return err
    conn = get_db()
    conn.execute('DELETE FROM bb_document_templates WHERE id=%s', (tid,))
    conn.commit(); conn.close()
    log_action(u['id'], 'deleted_document_template', 'template', tid)
    return jsonify({'ok': True})

# ─── Signing requests (admin side: create / list / void / resend) ─────────────
@app.route('/api/contractors/<int:cid>/signing-requests', methods=['GET'])
def list_signing_requests(cid):
    u, err = require_contractor_access()
    if err: return err
    conn = get_db()
    rows = conn.execute('SELECT * FROM bb_signing_requests WHERE contractor_id=%s ORDER BY created_at DESC', (cid,)).fetchall()
    conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d.pop('body_snapshot', None)
        d['link'] = f"{APP_URL}/sign/{d['token']}"
        out.append(d)
    return jsonify(out)

@app.route('/api/contractors/<int:cid>/signing-requests', methods=['POST'])
def create_signing_request(cid):
    u, err = require_contractor_access()
    if err: return err
    data = request.json or {}
    doc_type = data.get('doc_type')
    if doc_type not in ('agreement', 'w9', 'bank_auth'):
        return jsonify({'error': 'doc_type must be agreement, w9, or bank_auth'}), 400
    conn = get_db()
    ct = conn.execute('SELECT * FROM bb_contractors WHERE id=%s', (cid,)).fetchone()
    if not ct:
        conn.close(); return jsonify({'error': 'Contractor not found'}), 404

    token = secrets.token_urlsafe(24)
    custom_fields = data.get('custom_fields') or {}
    title = None
    body_snapshot = None
    template_id = None

    if doc_type == 'agreement':
        template_id = data.get('template_id')
        tmpl = conn.execute('SELECT * FROM bb_document_templates WHERE id=%s', (template_id,)).fetchone() if template_id else None
        if not tmpl:
            conn.close(); return jsonify({'error': 'Template not found'}), 404
        merge_values = dict(custom_fields)
        merge_values.setdefault('org_name', ORG_NAME)
        merge_values.setdefault('contractor_name', ct['name'])
        merge_values.setdefault('org_rep_name', u['name'])
        merge_values['business_name_suffix'] = f" ({ct['business_name']})" if ct.get('business_name') else ''
        merge_values.setdefault('effective_date', datetime.now().strftime('%B %d, %Y'))
        body_snapshot = render_merge(tmpl['body'], merge_values)
        title = data.get('title') or tmpl['name']
    elif doc_type == 'bank_auth':
        title = 'Bank/ACH Payment Authorization'
    else:
        title = 'Form W-9'

    from datetime import timedelta
    expires_days = int(data.get('expires_days') or 14)
    expires_at = (datetime.now() + timedelta(days=expires_days)).strftime('%Y-%m-%d %H:%M:%S')

    c = conn.execute('''INSERT INTO bb_signing_requests
        (contractor_id, doc_type, template_id, title, body_snapshot, custom_fields, token, recipient_email, expires_at, created_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id''',
        (cid, doc_type, template_id, title, body_snapshot, json.dumps(custom_fields), token,
         data.get('recipient_email'), expires_at, u['id']))
    rid = c.fetchone()['id']
    conn.commit(); conn.close()

    link = f"{APP_URL}/sign/{token}"
    recipient = (data.get('recipient_email') or ct.get('contact_email') or '').strip()
    if recipient:
        subject = f"Please sign: {title} — {ORG_NAME}"
        body_html = (
            f'<p>Hi {ct["name"]},</p>'
            f'<p>{ORG_NAME} has sent you a document to review and sign: <strong>{title}</strong>.</p>'
            f'<p><a href="{link}" style="background:#0f6e56;color:#fff;padding:10px 18px;border-radius:6px;'
            f'text-decoration:none;display:inline-block">Review &amp; sign</a></p>'
            f'<p style="font-size:12px;color:#888">This link expires on {expires_at[:10]}. '
            f'If the button doesn\'t work, copy this link: {link}</p>'
        )
        send_email(recipient, subject, body_html)

    log_action(u['id'], 'sent_signing_request', 'contractor', cid, f"doc_type={doc_type} request_id={rid}")
    return jsonify({'ok': True, 'id': rid, 'token': token, 'link': link, 'emailed': bool(recipient)})

@app.route('/api/signing-requests/<int:rid>/void', methods=['POST'])
def void_signing_request(rid):
    u, err = require_contractor_access()
    if err: return err
    data = request.json or {}
    conn = get_db()
    sr = conn.execute('SELECT * FROM bb_signing_requests WHERE id=%s', (rid,)).fetchone()
    if not sr:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    conn.execute("UPDATE bb_signing_requests SET status='void', void_reason=%s WHERE id=%s", (data.get('reason', ''), rid))
    conn.commit(); conn.close()
    log_action(u['id'], 'voided_signing_request', 'contractor', sr['contractor_id'], f"request_id={rid}")
    return jsonify({'ok': True})

@app.route('/api/signing-requests/<int:rid>/resend', methods=['POST'])
def resend_signing_request(rid):
    u, err = require_contractor_access()
    if err: return err
    data = request.json or {}
    conn = get_db()
    sr = conn.execute('SELECT * FROM bb_signing_requests WHERE id=%s', (rid,)).fetchone()
    if not sr:
        conn.close(); return jsonify({'error': 'Not found'}), 404
    ct = conn.execute('SELECT * FROM bb_contractors WHERE id=%s', (sr['contractor_id'],)).fetchone()
    conn.close()
    if sr['status'] != 'pending':
        return jsonify({'error': f"This request is {sr['status']}, not pending"}), 400
    recipient = (data.get('recipient_email') or sr.get('recipient_email') or (ct or {}).get('contact_email') or '').strip()
    if not recipient:
        return jsonify({'error': 'No recipient email on file'}), 400
    link = f"{APP_URL}/sign/{sr['token']}"
    subject = f"Reminder: please sign {sr['title']} — {ORG_NAME}"
    body_html = (
        f'<p>Hi {(ct or {}).get("name", "")},</p>'
        f'<p>Friendly reminder — {ORG_NAME} is waiting on your signature for <strong>{sr["title"]}</strong>.</p>'
        f'<p><a href="{link}" style="background:#0f6e56;color:#fff;padding:10px 18px;border-radius:6px;'
        f'text-decoration:none;display:inline-block">Review &amp; sign</a></p>'
    )
    send_email(recipient, subject, body_html)
    log_action(u['id'], 'resent_signing_request', 'contractor', sr['contractor_id'], f"request_id={rid}")
    return jsonify({'ok': True})

# ─── Public signing flow (token-based, no login) ───────────────────────────────
@app.route('/api/sign/<token>', methods=['GET'])
def get_signing_request(token):
    conn = get_db()
    sr = conn.execute('SELECT * FROM bb_signing_requests WHERE token=%s', (token,)).fetchone()
    if not sr:
        conn.close(); return jsonify({'error': 'This signing link is invalid.'}), 404
    ct = conn.execute('SELECT name, business_name FROM bb_contractors WHERE id=%s', (sr['contractor_id'],)).fetchone()
    conn.close()
    status = sr['status']
    if status == 'pending' and sr['expires_at'] and sr['expires_at'] < now_str():
        status = 'expired'
    out = {
        'status': status,
        'doc_type': sr['doc_type'],
        'title': sr['title'],
        'contractor_name': ct['name'] if ct else '',
        'org_name': ORG_NAME,
        'expires_at': sr['expires_at'],
    }
    if sr['doc_type'] == 'agreement':
        out['body'] = sr['body_snapshot']
    if status == 'signed':
        out['signed_at'] = sr['signed_at']
        out['signer_name'] = sr['signer_name']
    return jsonify(out)

@app.route('/api/sign/<token>', methods=['POST'])
def submit_signing_request(token):
    conn = get_db()
    sr = conn.execute('SELECT * FROM bb_signing_requests WHERE token=%s', (token,)).fetchone()
    if not sr:
        conn.close(); return jsonify({'error': 'This signing link is invalid.'}), 404
    if sr['status'] != 'pending':
        conn.close(); return jsonify({'error': f"This document is already {sr['status']}."}), 400
    if sr['expires_at'] and sr['expires_at'] < now_str():
        conn.close(); return jsonify({'error': 'This signing link has expired. Ask for a new one.'}), 400

    data = request.json or {}
    consent = bool(data.get('consent'))
    signer_name = (data.get('signer_name') or '').strip()
    if not consent:
        conn.close(); return jsonify({'error': 'You must consent to sign electronically.'}), 400
    if not signer_name:
        conn.close(); return jsonify({'error': 'Type your full legal name to sign.'}), 400

    ct = conn.execute('SELECT * FROM bb_contractors WHERE id=%s', (sr['contractor_id'],)).fetchone()
    ip, ua = sign_request_meta()
    ts = now_str()

    try:
        if sr['doc_type'] == 'agreement':
            pdf_bytes = build_agreement_pdf(sr['title'], sr['body_snapshot'], signer_name, ip, ua, ts, ts, token)
            doc_type_stored = 'agreement'
        elif sr['doc_type'] == 'bank_auth':
            fields = data.get('fields') or {}
            required = ['account_holder_name', 'routing_number', 'account_number', 'account_type']
            missing = [f for f in required if not str(fields.get(f, '')).strip()]
            if missing:
                conn.close(); return jsonify({'error': f"Missing required field(s): {', '.join(missing)}"}), 400
            routing = str(fields['routing_number']).strip()
            account = str(fields['account_number']).strip()

            # Save straight into the contractor's encrypted bank accounts — the same
            # storage the admin-side "add bank account" form uses. This becomes primary.
            conn.execute('UPDATE bb_contractor_bank_accounts SET is_primary=0 WHERE contractor_id=%s',
                         (sr['contractor_id'],))
            conn.execute('''INSERT INTO bb_contractor_bank_accounts
                (contractor_id, nickname, account_holder_name, account_type,
                 routing_number_encrypted, routing_last4, account_number_encrypted, account_last4, is_primary)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,1)''',
                (sr['contractor_id'], 'Added via payment authorization form', fields['account_holder_name'],
                 fields.get('account_type', 'checking'), encrypt_value(routing), last4(routing),
                 encrypt_value(account), last4(account)))

            display_fields = dict(fields)
            # The signed authorization is the record of what the contractor gave us, so it shows the
            # full routing and account numbers — same treatment as the full TIN on a W-9. The PDF is a
            # private Cloudinary asset, only openable by contractor-access roles through BloomBooks,
            # and every view/download is written to the audit log.
            display_fields['routing_number_display'] = routing
            display_fields['account_number_display'] = account
            pdf_bytes = build_bank_auth_pdf(display_fields, signer_name, ip, ua, ts, ts, token)
            doc_type_stored = 'bank_auth'
        else:
            fields = data.get('fields') or {}
            required = ['legal_name', 'tax_classification', 'address', 'city_state_zip', 'tin', 'tin_type']
            missing = [f for f in required if not str(fields.get(f, '')).strip()]
            if missing:
                conn.close(); return jsonify({'error': f"Missing required field(s): {', '.join(missing)}"}), 400
            tin = str(fields['tin']).strip()
            tin_type = fields['tin_type']
            # The stored PDF is the legal record of a completed W-9 (same as a paper form would be),
            # so it shows the real TIN — it's a private Cloudinary asset, downloadable only by
            # admin/treasurer/president through a short-lived signed URL.
            tin_display = tin
            pdf_bytes = build_w9_pdf(fields, tin_type, tin_display, signer_name, ip, ua, ts, ts, token)
            doc_type_stored = 'w9'

            # Populate the contractor's secure profile fields from the submitted W-9
            conn.execute('''UPDATE bb_contractors SET
                business_name=COALESCE(NULLIF(%s,''), business_name),
                address=%s, tax_classification=%s,
                ein_ssn_encrypted=%s, ein_ssn_last4=%s, tax_id_type=%s,
                updated_at=to_char(now(),'YYYY-MM-DD HH24:MI:SS')
                WHERE id=%s''',
                (fields.get('business_name', ''), f"{fields.get('address','')}, {fields.get('city_state_zip','')}",
                 fields.get('tax_classification'), encrypt_value(tin), last4(tin), tin_type, sr['contractor_id']))
            custom_fields_safe = {k: v for k, v in fields.items() if k not in ('tin',)}
            conn.execute("UPDATE bb_signing_requests SET custom_fields=%s WHERE id=%s",
                         (json.dumps(custom_fields_safe), sr['id']))

        result = upload_pdf_private(pdf_bytes, folder=f'bloombooks/contractors/{sr["contractor_id"]}')
        doc_c = conn.execute('''INSERT INTO bb_contractor_documents
            (contractor_id, doc_type, filename, cloud_public_id, resource_type, access_type, cloud_version, format, effective_date, uploaded_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id''',
            (sr['contractor_id'], doc_type_stored, f"{sr['title']}.pdf", result['public_id'],
             result.get('resource_type', 'raw'), 'private', result.get('version'),
             result.get('format', 'pdf'), ts[:10], None))
        doc_id = doc_c.fetchone()['id']

        conn.execute('''UPDATE bb_signing_requests SET status='signed', signed_at=%s, signer_name=%s,
            signer_ip=%s, signer_user_agent=%s, consent_at=%s, final_document_id=%s WHERE id=%s''',
            (ts, signer_name, ip, ua, ts, doc_id, sr['id']))
        conn.commit()
    except Exception as e:
        conn.close()
        return jsonify({'error': f'Could not complete signing: {e}'}), 500

    conn.close()
    log_action(None, 'contractor_signed_document', 'contractor', sr['contractor_id'],
               f"doc_type={sr['doc_type']} request_id={sr['id']} signer={signer_name}")
    return jsonify({'ok': True})

# ─── Static ───────────────────────────────────────────────────────────────────
def _no_cache(resp):
    """HTML entry points must never be cached — they change on every deploy,
    and a stale cached copy silently keeps running old JS (e.g. old training
    questions) even after a fresh deploy."""
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    return resp

@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def serve(path):
    if path.startswith('api/'):
        return jsonify({'error': 'Not found'}), 404
    if path and os.path.exists(os.path.join(app.static_folder, path)):
        resp = send_from_directory(app.static_folder, path)
        if path.endswith('.html'):
            return _no_cache(resp)
        return resp
    return _no_cache(send_from_directory(app.static_folder, 'index.html'))

# ─── Global error handlers (always return JSON, never HTML) ──────────────────
@app.errorhandler(404)
def not_found(e):
    return jsonify({'error': 'Not found'}), 404

@app.errorhandler(405)
def method_not_allowed(e):
    return jsonify({'error': 'Method not allowed'}), 405

@app.errorhandler(500)
def server_error(e):
    return jsonify({'error': f'Server error: {str(e)}'}), 500

# ─── Ensure DB is initialised before every request ───────────────────────────
_db_ready = False

@app.before_request
def ensure_db():
    global _db_ready
    if not _db_ready:
        init_db()
        _db_ready = True

# ─── Start ────────────────────────────────────────────────────────────────────
if __name__ == '__main__':
    init_db()
    port = int(os.environ.get('PORT', 5001))
    print(f"\nBloomBooks is running!")
    print(f"   Open http://localhost:{port} in your browser\n")
    print("   Demo accounts:")
    print("   admin@horizonwest.org      / admin123")
    print("   treasurer@horizonwest.org  / treasurer123")
    print("   president@horizonwest.org  / president123")
    print("   volunteer@horizonwest.org  / volunteer123\n")
    app.run(host='0.0.0.0', port=port, debug=False)
