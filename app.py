"""
Octopus V1 — Market-ready platform
Connecting the OR to the right implants — with a clear trail from estimate to actual use.

Architecture:
  Case (hospital unit) → Supplier Orders (one per company) → Lines
  Search-first request · multi-supplier · 60s theatre flow · consumption intelligence
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from functools import wraps
from pathlib import Path

from flask import (
    Flask,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

APP_DIR = Path(__file__).resolve().parent
_default_db = APP_DIR / "octopus.db"
DB_PATH = Path(os.environ.get("OCTOPUS_DB", str(_default_db)))
FEE_PERCENT = 0.05
IS_PRODUCTION = bool(os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("OCTOPUS_PRODUCTION"))

app = Flask(__name__)
app.secret_key = os.environ.get(
    "OCTOPUS_SECRET",
    "octopus-v1-dev-secret-change-me" if not IS_PRODUCTION else os.urandom(24).hex(),
)
try:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
except OSError:
    pass


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------

def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def query_all(sql, args=()):
    return get_db().execute(sql, args).fetchall()


def query_one(sql, args=()):
    return get_db().execute(sql, args).fetchone()


def execute(sql, args=()):
    db = get_db()
    cur = db.execute(sql, args)
    db.commit()
    return cur


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def now_local_display():
    # Kenya is UTC+3
    return (datetime.now(timezone.utc) + timedelta(hours=3)).strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------------------
# Schema V1
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS hospitals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    city TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS supplier_companies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    phone TEXT,
    email TEXT,
    focus TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    hospital_id INTEGER,
    supplier_company_id INTEGER,
    is_theatre_in_charge INTEGER NOT NULL DEFAULT 0,
    is_org_admin INTEGER NOT NULL DEFAULT 0,
    phone TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    FOREIGN KEY (hospital_id) REFERENCES hospitals(id),
    FOREIGN KEY (supplier_company_id) REFERENCES supplier_companies(id)
);

CREATE TABLE IF NOT EXISTS catalog_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    discipline TEXT NOT NULL,
    procedure_tags TEXT,
    unit_price_kes INTEGER NOT NULL,
    supplier_company_id INTEGER NOT NULL,
    is_kit INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    FOREIGN KEY (supplier_company_id) REFERENCES supplier_companies(id)
);

CREATE TABLE IF NOT EXISTS cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    public_id TEXT NOT NULL UNIQUE,
    hospital_id INTEGER NOT NULL,
    requester_user_id INTEGER NOT NULL,
    discipline TEXT NOT NULL,
    procedure_code TEXT NOT NULL,
    procedure_label TEXT NOT NULL,
    surgeon_name TEXT NOT NULL,
    surgeon_phone TEXT,
    surgery_at TEXT NOT NULL,
    patient_initials TEXT NOT NULL,
    patient_uhid_tail TEXT NOT NULL,
    notes TEXT,
    status TEXT NOT NULL,
    ordered_total_kes INTEGER NOT NULL DEFAULT 0,
    actual_total_kes INTEGER,
    usage_confirmed_at TEXT,
    usage_confirmed_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (hospital_id) REFERENCES hospitals(id),
    FOREIGN KEY (requester_user_id) REFERENCES users(id),
    FOREIGN KEY (usage_confirmed_by) REFERENCES users(id)
);

CREATE TABLE IF NOT EXISTS supplier_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL,
    supplier_company_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    ordered_total_kes INTEGER NOT NULL DEFAULT 0,
    actual_total_kes INTEGER,
    on_day_person TEXT,
    on_day_person_role TEXT,
    notified_at TEXT,
    accepted_at TEXT,
    delivered_at TEXT,
    invoiced_at TEXT,
    invoice_number TEXT,
    invoice_total_kes INTEGER,
    fee_kes INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (case_id) REFERENCES cases(id) ON DELETE CASCADE,
    FOREIGN KEY (supplier_company_id) REFERENCES supplier_companies(id)
);

CREATE TABLE IF NOT EXISTS order_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL,
    supplier_order_id INTEGER NOT NULL,
    catalog_item_id INTEGER,
    sku TEXT NOT NULL,
    name TEXT NOT NULL,
    unit_price_kes INTEGER NOT NULL,
    qty_ordered INTEGER NOT NULL DEFAULT 1,
    qty_actual INTEGER,
    FOREIGN KEY (case_id) REFERENCES cases(id) ON DELETE CASCADE,
    FOREIGN KEY (supplier_order_id) REFERENCES supplier_orders(id) ON DELETE CASCADE,
    FOREIGN KEY (catalog_item_id) REFERENCES catalog_items(id)
);

CREATE TABLE IF NOT EXISTS notification_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER,
    supplier_order_id INTEGER,
    channel TEXT NOT NULL,
    event TEXT NOT NULL,
    recipient TEXT NOT NULL,
    body TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS platform_invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    supplier_company_id INTEGER NOT NULL,
    period_label TEXT NOT NULL,
    total_fee_kes INTEGER NOT NULL,
    line_count INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    notes TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (supplier_company_id) REFERENCES supplier_companies(id)
);
"""

PROCEDURES = {
    "ortho": [
        ("tkr", "Total Knee Replacement (TKR)"),
        ("thr", "Total Hip Replacement (THR)"),
        ("arthroscopy", "Arthroscopy"),
        ("orif", "ORIF / Trauma"),
        ("spine", "Spine procedure"),
    ],
    "obs": [
        ("cs", "Caesarean Section (CS)"),
        ("myomectomy", "Myomectomy"),
        ("hysterectomy", "Hysterectomy"),
    ],
}

DISCIPLINE_LABELS = {"ortho": "Orthopedics", "obs": "Obstetrics & Gynaecology"}

# Kit contents shown in expandable UI (reference only)
PROCEDURE_KITS = {
    "tkr": [
        "Femoral component (primary + size backups)",
        "Tibial baseplate (primary + backups)",
        "Polyethylene inserts (range)",
        "Patellar component",
        "Bone cement / sterile ancillaries",
    ],
    "thr": [
        "Acetabular cup (primary + backup)",
        "Acetabular liner",
        "Femoral head (size options)",
        "Femoral stem (primary + backup)",
        "Bone cement / sterile ancillaries",
    ],
    "cs": ["Absorbable suture kit", "Skin stapler / wound closure", "Wound drain as required"],
    "myomectomy": ["Trocar set", "Clip applier / laparoscopic consumables"],
    "hysterectomy": ["Trocar set", "Clip applier / laparoscopic consumables"],
    "arthroscopy": ["Arthroscopy set", "Cannulas / portals", "Fluid management items"],
    "orif": ["Plates / screws set", "K-wires", "Drill bits / guides"],
    "spine": ["Pedicle screws / rods set", "Cages as required", "Bone graft substitutes"],
}


def seed_catalog(db):
    """Full SKU catalog linked to suppliers. Orthopharm primary; room for more."""
    # Get supplier ids
    ortho = db.execute("SELECT id FROM supplier_companies WHERE name='Orthopharm'").fetchone()
    if not ortho:
        return
    sid = ortho["id"]

    # Try InnovaMed / others if present
    innova = db.execute("SELECT id FROM supplier_companies WHERE name='InnovaMed'").fetchone()
    iid = innova["id"] if innova else sid
    bbraun = db.execute("SELECT id FROM supplier_companies WHERE name='B. Braun'").fetchone()
    bid = bbraun["id"] if bbraun else sid

    items = [
        # Orthopharm — Ortho implants & sets
        ("OP-TKR-SET", "TKR Primary Set", "ortho", "tkr", 285000, sid, 1),
        ("OP-TKR-FEM", "Femoral Component — Primary", "ortho", "tkr", 95000, sid, 0),
        ("OP-TKR-TIB", "Tibial Baseplate — Primary", "ortho", "tkr", 72000, sid, 0),
        ("OP-TKR-POLY", "Polyethylene Insert (various)", "ortho", "tkr", 28000, sid, 0),
        ("OP-TKR-PAT", "Patellar Component", "ortho", "tkr", 18000, sid, 0),
        ("OP-THR-SET", "THR Primary Set", "ortho", "thr", 310000, sid, 1),
        ("OP-THR-CUP", "Acetabular Cup", "ortho", "thr", 88000, sid, 0),
        ("OP-THR-LINER", "Acetabular Liner", "ortho", "thr", 32000, sid, 0),
        ("OP-THR-HEAD", "Femoral Head", "ortho", "thr", 42000, sid, 0),
        ("OP-THR-STEM", "Femoral Stem", "ortho", "thr", 98000, sid, 0),
        ("OP-CEMENT", "Bone Cement (40g)", "ortho", "tkr,thr", 8500, sid, 0),
        ("OP-SCREW-SET", "Cortical Screw Set", "ortho", "orif", 45000, sid, 0),
        ("OP-PLATE-LC", "Locking Compression Plate", "ortho", "orif", 38000, sid, 0),
        ("OP-KWIRE", "K-Wire Pack (10)", "ortho", "orif", 4500, sid, 0),
        ("OP-ARTHRO-SET", "Arthroscopy Consumable Set", "ortho", "arthroscopy", 52000, sid, 1),
        ("OP-SPINE-SET", "Pedicle Screw System (basic)", "ortho", "spine", 420000, sid, 1),
        # Obs/Gyn shared
        ("OP-CS-SET", "CS Instrument & Consumable Set", "obs", "cs", 12000, sid, 1),
        ("OP-SUTURE-ABS", "Absorbable Suture Pack", "obs", "cs,myomectomy,hysterectomy", 2800, sid, 0),
        ("OP-STAPLER", "Skin Stapler", "obs", "cs", 3500, sid, 0),
        ("OP-DRAIN", "Wound Drain Kit", "obs", "cs,myomectomy", 4200, sid, 0),
        ("OP-TROCAR", "Trocar Set (disposable)", "obs", "myomectomy,hysterectomy", 18500, sid, 0),
        ("OP-CLIP", "Laparoscopic Clip Applier", "obs", "myomectomy,hysterectomy", 22000, sid, 0),
        # Extra common items
        ("OP-GLOVE-S", "Surgical Gloves (pair)", "ortho", "", 450, sid, 0),
        ("OP-DRAPE", "Sterile Drape Pack", "ortho", "tkr,thr", 3200, sid, 0),
        ("OP-BLADE", "Surgical Blade Pack", "ortho", "", 800, sid, 0),
    ]

    # If InnovaMed exists, add a few of their lines so multi-supplier is real
    if innova:
        items += [
            ("IM-TKR-ALT", "TKR Alternative Component Kit", "ortho", "tkr", 265000, iid, 1),
            ("IM-CEMENT-HQ", "High-Viscosity Bone Cement", "ortho", "tkr,thr", 12000, iid, 0),
            ("IM-SPINE-CAGE", "Interbody Cage", "ortho", "spine", 95000, iid, 0),
        ]
    if bbraun:
        items += [
            ("BB-SUTURE", "B. Braun Absorbable Suture", "obs", "cs", 3200, bid, 0),
            ("BB-MESH", "Hernia Mesh (as required)", "obs", "", 18000, bid, 0),
        ]

    for sku, name, disc, tags, price, company_id, kit in items:
        db.execute(
            """INSERT OR IGNORE INTO catalog_items
               (sku, name, discipline, procedure_tags, unit_price_kes, supplier_company_id, is_kit)
               VALUES (?,?,?,?,?,?,?)""",
            (sku, name, disc, tags, price, company_id, kit),
        )
    db.commit()


def migrate_and_seed():
    db = get_db()
    db.executescript(SCHEMA)

    # Lightweight migrations for older pilot DBs
    cols = {r["name"] for r in db.execute("PRAGMA table_info(users)").fetchall()}
    if "is_org_admin" not in cols:
        try:
            db.execute("ALTER TABLE users ADD COLUMN is_org_admin INTEGER NOT NULL DEFAULT 0")
            db.execute("ALTER TABLE users ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
            db.commit()
        except sqlite3.OperationalError:
            pass

    # Seed orgs if empty
    if not query_one("SELECT id FROM hospitals LIMIT 1"):
        ts = now_iso()
        db.execute(
            "INSERT INTO hospitals (name, city, created_at) VALUES (?,?,?)",
            ("AAR Hospital", "Nairobi", ts),
        )
        db.execute(
            """INSERT INTO supplier_companies (name, phone, email, focus, created_at)
               VALUES (?,?,?,?,?)""",
            ("Orthopharm", "+254 700 000 100", "orders@orthopharm.example",
             "Orthopedic & trauma implants; OR consumables", ts),
        )
        db.execute(
            """INSERT INTO supplier_companies (name, phone, email, focus, created_at)
               VALUES (?,?,?,?,?)""",
            ("InnovaMed", "+254 700 000 200", "orders@innovamed.example",
             "Orthopedic implants & spine", ts),
        )
        db.execute(
            """INSERT INTO supplier_companies (name, phone, email, focus, created_at)
               VALUES (?,?,?,?,?)""",
            ("B. Braun", "+254 700 000 300", "orders@bbraun.example",
             "Surgical consumables & sutures", ts),
        )

        hid = db.execute("SELECT id FROM hospitals WHERE name='AAR Hospital'").fetchone()["id"]
        orth = db.execute("SELECT id FROM supplier_companies WHERE name='Orthopharm'").fetchone()["id"]
        inn = db.execute("SELECT id FROM supplier_companies WHERE name='InnovaMed'").fetchone()["id"]
        bb = db.execute("SELECT id FROM supplier_companies WHERE name='B. Braun'").fetchone()["id"]

        pw = generate_password_hash("demo1234")
        users = [
            ("theatre.lead@aar.demo", "AAR Theatre-in-Charge", "theatre", hid, None, 1, 1, "+254 711 000 001"),
            ("theatre@aar.demo", "AAR Theatre Staff", "theatre", hid, None, 0, 0, "+254 711 000 002"),
            ("procurement@aar.demo", "AAR Procurement", "theatre", hid, None, 0, 1, "+254 711 000 003"),
            ("supplier@orthopharm.demo", "Orthopharm Coordinator", "supplier", None, orth, 0, 1, "+254 700 000 101"),
            ("supplier@innovamed.demo", "InnovaMed Coordinator", "supplier", None, inn, 0, 1, "+254 700 000 201"),
            ("supplier@bbraun.demo", "B. Braun Coordinator", "supplier", None, bb, 0, 1, "+254 700 000 301"),
            ("admin@octopus.demo", "Octopus Super Admin", "admin", None, None, 0, 1, None),
        ]
        for email, name, role, h, s, tic, org_admin, phone in users:
            db.execute(
                """INSERT INTO users
                   (email, password_hash, name, role, hospital_id, supplier_company_id,
                    is_theatre_in_charge, is_org_admin, phone, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (email, pw, name, role, h, s, tic, org_admin, phone, ts),
            )
        db.commit()

    seed_catalog(db)


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

def current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    return query_one("SELECT * FROM users WHERE id=? AND active=1", (uid,))


def login_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not current_user():
            flash("Please log in to continue.", "warning")
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return wrapped


def role_required(*roles):
    def deco(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            u = current_user()
            if not u or u["role"] not in roles:
                flash("You do not have access to that page.", "danger")
                return redirect(url_for("dashboard"))
            return f(*args, **kwargs)
        return wrapped
    return deco


@app.context_processor
def inject_globals():
    u = current_user()
    return {
        "current_user": u,
        "fee_percent": FEE_PERCENT,
        "fee_pct_display": int(FEE_PERCENT * 100),
        "discipline_labels": DISCIPLINE_LABELS,
        "fmt_kes": fmt_kes,
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def fmt_kes(n):
    n = int(n or 0)
    return f"KSh {n:,}"


def make_public_id():
    return "OCT-" + datetime.now(timezone.utc).strftime("%y%m%d-%H%M%S")


def log_notification(case_id, supplier_order_id, channel, event, recipient, body):
    execute(
        """INSERT INTO notification_log
           (case_id, supplier_order_id, channel, event, recipient, body, created_at)
           VALUES (?,?,?,?,?,?,?)""",
        (case_id, supplier_order_id, channel, event, recipient, body, now_iso()),
    )


def notify_supplier_new_order(case_row, order_row, lines, supplier):
    """Shopify-style order nudge."""
    line_txt = "\n".join(
        f"  • {ln['name']}  ×{ln['qty_ordered']}  @ {fmt_kes(ln['unit_price_kes'])}"
        for ln in lines
    )
    body = (
        f"New order from {case_row['hospital_name'] if 'hospital_name' in case_row.keys() else 'Hospital'}\n"
        f"Case {case_row['public_id']} · {case_row['procedure_label']}\n"
        f"Surgeon: {case_row['surgeon_name']}"
        + (f" · {case_row['surgeon_phone']}" if case_row['surgeon_phone'] else "")
        + f"\nSurgery: {case_row['surgery_at']}\n"
        f"Patient: {case_row['patient_initials']} · {case_row['patient_uhid_tail']}\n\n"
        f"Items for {supplier['name']}:\n{line_txt}\n\n"
        f"Total (estimate): {fmt_kes(order_row['ordered_total_kes'])}\n"
        f"Please accept to confirm fulfilment."
    )
    recipient = supplier["email"] or supplier["phone"] or supplier["name"]
    for ch in ("email", "whatsapp", "in_app"):
        log_notification(case_row["id"], order_row["id"], ch, "new_order", recipient, body)


def notify_hospital_accepted(case_row, supplier_name, hospital_contact):
    body = (
        f"{supplier_name} accepted order for case {case_row['public_id']} "
        f"({case_row['procedure_label']}). Fulfilment is proceeding.\n"
        f"If this is incorrect or blocked, switch supplier promptly."
    )
    for ch in ("email", "whatsapp", "in_app"):
        log_notification(case_row["id"], None, ch, "accepted", hospital_contact or "hospital", body)


def case_with_hospital(case_id):
    return query_one(
        """SELECT c.*, h.name AS hospital_name
           FROM cases c JOIN hospitals h ON h.id = c.hospital_id
           WHERE c.id=?""",
        (case_id,),
    )


def orders_for_case(case_id):
    return query_all(
        """SELECT so.*, sc.name AS supplier_name, sc.phone AS supplier_phone, sc.email AS supplier_email
           FROM supplier_orders so
           JOIN supplier_companies sc ON sc.id = so.supplier_company_id
           WHERE so.case_id=?
           ORDER BY sc.name""",
        (case_id,),
    )


def lines_for_order(order_id):
    return query_all(
        "SELECT * FROM order_lines WHERE supplier_order_id=? ORDER BY name",
        (order_id,),
    )


def lines_for_case(case_id):
    return query_all(
        """SELECT ol.*, sc.name AS supplier_name
           FROM order_lines ol
           JOIN supplier_orders so ON so.id = ol.supplier_order_id
           JOIN supplier_companies sc ON sc.id = so.supplier_company_id
           WHERE ol.case_id=?
           ORDER BY sc.name, ol.name""",
        (case_id,),
    )


def recompute_case_status(case_id):
    """Derive case status from supplier order statuses."""
    orders = query_all("SELECT status FROM supplier_orders WHERE case_id=?", (case_id,))
    if not orders:
        return
    statuses = [o["status"] for o in orders]
    if all(s == "invoiced" for s in statuses):
        new = "invoiced"
    elif all(s in ("usage_confirmed", "invoiced") for s in statuses):
        new = "usage_confirmed"
    elif any(s == "delivered" for s in statuses) or all(
        s in ("delivered", "usage_confirmed", "invoiced") for s in statuses
    ):
        # if any delivered and none still only notified
        if all(s in ("delivered", "usage_confirmed", "invoiced", "accepted") for s in statuses):
            if any(s == "delivered" for s in statuses) or any(
                s in ("usage_confirmed", "invoiced") for s in statuses
            ):
                new = "delivered"
            else:
                new = "accepted"
        else:
            new = "accepted"
    elif all(s in ("accepted", "delivered", "usage_confirmed", "invoiced") for s in statuses):
        new = "accepted"
    elif any(s == "cancelled" for s in statuses) and all(
        s in ("cancelled", "notified") for s in statuses
    ):
        new = "cancelled"
    else:
        new = "notified"

    # Override if usage already confirmed at case level
    case = query_one("SELECT usage_confirmed_at, status FROM cases WHERE id=?", (case_id,))
    if case and case["usage_confirmed_at"]:
        new = "usage_confirmed" if new != "invoiced" else "invoiced"

    execute(
        "UPDATE cases SET status=?, updated_at=? WHERE id=?",
        (new, now_iso(), case_id),
    )


# ---------------------------------------------------------------------------
# Routes — public / auth
# ---------------------------------------------------------------------------

@app.before_request
def ensure_db():
    migrate_and_seed()


@app.route("/")
def index():
    if current_user():
        return redirect(url_for("dashboard"))
    return render_template("index.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user():
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        user = query_one("SELECT * FROM users WHERE email=? AND active=1", (email,))
        if user and check_password_hash(user["password_hash"], password):
            session["user_id"] = user["id"]
            flash(f"Welcome, {user['name']}.", "success")
            return redirect(url_for("dashboard"))
        flash("Invalid email or password.", "danger")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("Logged out.", "info")
    return redirect(url_for("login"))


@app.route("/dashboard")
@login_required
def dashboard():
    u = current_user()
    if u["role"] == "theatre":
        return theatre_dashboard(u)
    if u["role"] == "supplier":
        return supplier_dashboard(u)
    if u["role"] == "admin":
        return admin_dashboard(u)
    flash("Unknown role.", "danger")
    return redirect(url_for("logout"))


# ---------------------------------------------------------------------------
# Theatre / Hospital
# ---------------------------------------------------------------------------

def theatre_dashboard(u):
    cases = query_all(
        """SELECT c.*,
                  (SELECT COUNT(*) FROM supplier_orders so WHERE so.case_id=c.id) AS order_count,
                  (SELECT GROUP_CONCAT(sc.name, ', ')
                     FROM supplier_orders so
                     JOIN supplier_companies sc ON sc.id=so.supplier_company_id
                    WHERE so.case_id=c.id) AS suppliers
           FROM cases c
           WHERE c.hospital_id=?
           ORDER BY c.created_at DESC
           LIMIT 50""",
        (u["hospital_id"],),
    )
    open_count = sum(1 for c in cases if c["status"] not in ("invoiced", "cancelled", "usage_confirmed"))
    return render_template(
        "theatre_dashboard.html",
        cases=cases,
        open_count=open_count,
        is_tic=bool(u["is_theatre_in_charge"]),
        is_org_admin=bool(u["is_org_admin"]),
    )


@app.route("/cases/new", methods=["GET", "POST"])
@login_required
@role_required("theatre")
def new_case():
    u = current_user()
    suppliers = query_all("SELECT * FROM supplier_companies ORDER BY name")
    catalog = query_all(
        """SELECT ci.*, sc.name AS supplier_name
           FROM catalog_items ci
           JOIN supplier_companies sc ON sc.id = ci.supplier_company_id
           WHERE ci.active=1
           ORDER BY sc.name, ci.name"""
    )
    catalog_json = [
        {
            "id": r["id"],
            "sku": r["sku"],
            "name": r["name"],
            "discipline": r["discipline"],
            "tags": r["procedure_tags"] or "",
            "price": r["unit_price_kes"],
            "supplier_id": r["supplier_company_id"],
            "supplier_name": r["supplier_name"],
            "is_kit": r["is_kit"],
        }
        for r in catalog
    ]

    if request.method == "POST":
        return _create_case(u)

    return render_template(
        "new_case.html",
        procedures=PROCEDURES,
        procedure_kits=PROCEDURE_KITS,
        suppliers=suppliers,
        catalog_json=catalog_json,
        default_surgery=now_local_display(),
    )


def _create_case(u):
    discipline = request.form.get("discipline") or "ortho"
    procedure_code = request.form.get("procedure_code") or ""
    surgeon_name = (request.form.get("surgeon_name") or "").strip()
    surgeon_phone = (request.form.get("surgeon_phone") or "").strip()
    surgery_at = (request.form.get("surgery_at") or "").strip()
    patient_initials = (request.form.get("patient_initials") or "").strip()
    patient_uhid_tail = (request.form.get("patient_uhid_tail") or "").strip()
    notes = (request.form.get("notes") or "").strip()
    lines_raw = request.form.get("lines_json") or "[]"

    if not surgeon_name or not surgery_at or not patient_initials or not patient_uhid_tail:
        flash("Surgeon, surgery time, and patient ID are required.", "danger")
        return redirect(url_for("new_case"))

    try:
        cart = json.loads(lines_raw)
    except json.JSONDecodeError:
        flash("Could not read cart. Please try again.", "danger")
        return redirect(url_for("new_case"))

    if not cart:
        flash("Add at least one implant or set to the request.", "danger")
        return redirect(url_for("new_case"))

    # Resolve procedure label
    proc_label = procedure_code
    for code, label in PROCEDURES.get(discipline, []):
        if code == procedure_code:
            proc_label = label
            break

    ts = now_iso()
    public_id = make_public_id()

    # Group cart by supplier
    by_supplier = defaultdict(list)
    for item in cart:
        cid = int(item.get("id") or 0)
        qty = max(1, int(item.get("qty") or 1))
        row = query_one("SELECT * FROM catalog_items WHERE id=? AND active=1", (cid,))
        if not row:
            continue
        by_supplier[row["supplier_company_id"]].append((row, qty))

    if not by_supplier:
        flash("No valid catalog items in cart.", "danger")
        return redirect(url_for("new_case"))

    cur = execute(
        """INSERT INTO cases
           (public_id, hospital_id, requester_user_id, discipline, procedure_code,
            procedure_label, surgeon_name, surgeon_phone, surgery_at,
            patient_initials, patient_uhid_tail, notes, status,
            ordered_total_kes, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            public_id, u["hospital_id"], u["id"], discipline, procedure_code,
            proc_label, surgeon_name, surgeon_phone, surgery_at,
            patient_initials, patient_uhid_tail, notes, "notified",
            0, ts, ts,
        ),
    )
    case_id = cur.lastrowid
    case_total = 0

    hospital = query_one("SELECT * FROM hospitals WHERE id=?", (u["hospital_id"],))
    case_row = case_with_hospital(case_id)

    for supplier_id, items in by_supplier.items():
        order_total = sum(row["unit_price_kes"] * qty for row, qty in items)
        case_total += order_total
        cur = execute(
            """INSERT INTO supplier_orders
               (case_id, supplier_company_id, status, ordered_total_kes,
                notified_at, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?)""",
            (case_id, supplier_id, "notified", order_total, ts, ts, ts),
        )
        order_id = cur.lastrowid
        for row, qty in items:
            execute(
                """INSERT INTO order_lines
                   (case_id, supplier_order_id, catalog_item_id, sku, name,
                    unit_price_kes, qty_ordered)
                   VALUES (?,?,?,?,?,?,?)""",
                (case_id, order_id, row["id"], row["sku"], row["name"],
                 row["unit_price_kes"], qty),
            )
        supplier = query_one("SELECT * FROM supplier_companies WHERE id=?", (supplier_id,))
        order_row = query_one("SELECT * FROM supplier_orders WHERE id=?", (order_id,))
        lines = lines_for_order(order_id)
        # Attach hospital_name for notification
        notify_supplier_new_order(
            {**dict(case_row), "hospital_name": hospital["name"]},
            order_row,
            lines,
            supplier,
        )

    execute(
        "UPDATE cases SET ordered_total_kes=?, updated_at=? WHERE id=?",
        (case_total, ts, case_id),
    )

    n_suppliers = len(by_supplier)
    flash(
        f"Request {public_id} sent to {n_suppliers} supplier{'s' if n_suppliers != 1 else ''}.",
        "success",
    )
    return redirect(url_for("view_case", case_id=case_id))


@app.route("/cases/<int:case_id>")
@login_required
def view_case(case_id):
    u = current_user()
    case = case_with_hospital(case_id)
    if not case:
        flash("Case not found.", "danger")
        return redirect(url_for("dashboard"))

    # Access control
    if u["role"] == "theatre" and case["hospital_id"] != u["hospital_id"]:
        flash("Access denied.", "danger")
        return redirect(url_for("dashboard"))
    if u["role"] == "supplier":
        # Supplier only sees if they have an order on this case
        owns = query_one(
            "SELECT id FROM supplier_orders WHERE case_id=? AND supplier_company_id=?",
            (case_id, u["supplier_company_id"]),
        )
        if not owns:
            flash("Access denied.", "danger")
            return redirect(url_for("dashboard"))

    orders = orders_for_case(case_id)
    all_lines = lines_for_case(case_id)

    # For supplier view, filter to their order
    my_order = None
    if u["role"] == "supplier":
        my_order = next(
            (o for o in orders if o["supplier_company_id"] == u["supplier_company_id"]),
            None,
        )
        all_lines = [ln for ln in all_lines if my_order and ln["supplier_order_id"] == my_order["id"]]

    notifications = query_all(
        """SELECT * FROM notification_log
           WHERE case_id=? ORDER BY created_at DESC LIMIT 20""",
        (case_id,),
    )

    can_confirm = (
        u["role"] == "theatre"
        and u["is_theatre_in_charge"]
        and case["hospital_id"] == u["hospital_id"]
        and not case["usage_confirmed_at"]
        and case["status"] not in ("cancelled",)
    )

    return render_template(
        "view_case.html",
        case=case,
        orders=orders,
        lines=all_lines,
        my_order=my_order,
        notifications=notifications,
        can_confirm=can_confirm,
        show_fee=(u["role"] in ("supplier", "admin")),
    )


@app.route("/cases/<int:case_id>/confirm", methods=["GET", "POST"])
@login_required
@role_required("theatre")
def confirm_usage(case_id):
    u = current_user()
    if not u["is_theatre_in_charge"]:
        flash("Only the theatre-in-charge can confirm actual usage.", "danger")
        return redirect(url_for("view_case", case_id=case_id))

    case = case_with_hospital(case_id)
    if not case or case["hospital_id"] != u["hospital_id"]:
        flash("Case not found.", "danger")
        return redirect(url_for("dashboard"))
    if case["usage_confirmed_at"]:
        flash("Usage already confirmed.", "info")
        return redirect(url_for("view_case", case_id=case_id))

    lines = lines_for_case(case_id)

    if request.method == "POST":
        ts = now_iso()
        actual_total = 0
        for ln in lines:
            key = f"qty_{ln['id']}"
            raw = request.form.get(key)
            try:
                qty = max(0, int(raw)) if raw is not None else (ln["qty_ordered"] or 0)
            except ValueError:
                qty = ln["qty_ordered"] or 0
            execute(
                "UPDATE order_lines SET qty_actual=? WHERE id=?",
                (qty, ln["id"]),
            )
            actual_total += qty * ln["unit_price_kes"]

        # Update each supplier order actual totals
        for order in orders_for_case(case_id):
            o_lines = lines_for_order(order["id"])
            o_actual = sum((ln["qty_actual"] or 0) * ln["unit_price_kes"] for ln in o_lines)
            # re-read after update
            o_lines = query_all("SELECT * FROM order_lines WHERE supplier_order_id=?", (order["id"],))
            o_actual = sum((ln["qty_actual"] if ln["qty_actual"] is not None else 0) * ln["unit_price_kes"] for ln in o_lines)
            execute(
                """UPDATE supplier_orders
                   SET actual_total_kes=?, status='usage_confirmed', updated_at=?
                   WHERE id=?""",
                (o_actual, ts, order["id"]),
            )
            # Notify supplier
            supplier = query_one(
                "SELECT * FROM supplier_companies WHERE id=?",
                (order["supplier_company_id"],),
            )
            body = (
                f"Usage confirmed for case {case['public_id']}. "
                f"Actual total for {supplier['name']}: {fmt_kes(o_actual)}. "
                f"You may now generate the official invoice."
            )
            recipient = supplier["email"] or supplier["name"]
            for ch in ("email", "whatsapp", "in_app"):
                log_notification(case_id, order["id"], ch, "usage_confirmed", recipient, body)

        execute(
            """UPDATE cases
               SET actual_total_kes=?, usage_confirmed_at=?, usage_confirmed_by=?,
                   status='usage_confirmed', updated_at=?
               WHERE id=?""",
            (actual_total, ts, u["id"], ts, case_id),
        )
        flash("Actual usage locked. Suppliers have been notified.", "success")
        return redirect(url_for("view_case", case_id=case_id))

    return render_template("confirm_usage.html", case=case, lines=lines)


@app.route("/consumption")
@login_required
def consumption():
    u = current_user()
    period = request.args.get("period", "90")
    try:
        days = int(period)
    except ValueError:
        days = 90
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")

    if u["role"] == "theatre":
        rows = query_all(
            """SELECT ol.sku, ol.name, sc.name AS supplier_name,
                      SUM(COALESCE(ol.qty_actual, ol.qty_ordered)) AS qty,
                      SUM(COALESCE(ol.qty_actual, ol.qty_ordered) * ol.unit_price_kes) AS value_kes
               FROM order_lines ol
               JOIN cases c ON c.id = ol.case_id
               JOIN supplier_orders so ON so.id = ol.supplier_order_id
               JOIN supplier_companies sc ON sc.id = so.supplier_company_id
               WHERE c.hospital_id=? AND c.created_at >= ?
                 AND c.status IN ('usage_confirmed','invoiced','delivered','accepted','notified')
               GROUP BY ol.sku, ol.name, sc.name
               ORDER BY value_kes DESC""",
            (u["hospital_id"], since),
        )
        hospital = query_one("SELECT * FROM hospitals WHERE id=?", (u["hospital_id"],))
        title_ctx = hospital["name"]
    elif u["role"] == "supplier":
        rows = query_all(
            """SELECT ol.sku, ol.name, sc.name AS supplier_name,
                      SUM(COALESCE(ol.qty_actual, ol.qty_ordered)) AS qty,
                      SUM(COALESCE(ol.qty_actual, ol.qty_ordered) * ol.unit_price_kes) AS value_kes
               FROM order_lines ol
               JOIN supplier_orders so ON so.id = ol.supplier_order_id
               JOIN supplier_companies sc ON sc.id = so.supplier_company_id
               JOIN cases c ON c.id = ol.case_id
               WHERE so.supplier_company_id=? AND c.created_at >= ?
               GROUP BY ol.sku, ol.name, sc.name
               ORDER BY value_kes DESC""",
            (u["supplier_company_id"], since),
        )
        company = query_one(
            "SELECT * FROM supplier_companies WHERE id=?", (u["supplier_company_id"],)
        )
        title_ctx = company["name"]
    else:
        rows = query_all(
            """SELECT ol.sku, ol.name, sc.name AS supplier_name,
                      SUM(COALESCE(ol.qty_actual, ol.qty_ordered)) AS qty,
                      SUM(COALESCE(ol.qty_actual, ol.qty_ordered) * ol.unit_price_kes) AS value_kes
               FROM order_lines ol
               JOIN supplier_orders so ON so.id = ol.supplier_order_id
               JOIN supplier_companies sc ON sc.id = so.supplier_company_id
               JOIN cases c ON c.id = ol.case_id
               WHERE c.created_at >= ?
               GROUP BY ol.sku, ol.name, sc.name
               ORDER BY value_kes DESC""",
            (since,),
        )
        title_ctx = "All hospitals"

    hero = rows[:5] if rows else []
    total_value = sum(r["value_kes"] or 0 for r in rows)
    # Rough forward estimate: trailing daily rate × 30
    daily = (total_value / max(days, 1)) if rows else 0
    forecast_30 = int(daily * 30)

    return render_template(
        "consumption.html",
        rows=rows,
        hero=hero,
        period=days,
        title_ctx=title_ctx,
        total_value=total_value,
        forecast_30=forecast_30,
    )


@app.route("/hospital/users", methods=["GET", "POST"])
@login_required
@role_required("theatre")
def hospital_users():
    u = current_user()
    if not u["is_org_admin"] and not u["is_theatre_in_charge"]:
        flash("Only hospital admins can manage users.", "danger")
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        action = request.form.get("action")
        if action == "add":
            email = (request.form.get("email") or "").strip().lower()
            name = (request.form.get("name") or "").strip()
            phone = (request.form.get("phone") or "").strip()
            password = request.form.get("password") or "demo1234"
            is_tic = 1 if request.form.get("is_theatre_in_charge") else 0
            is_admin = 1 if request.form.get("is_org_admin") else 0
            if not email or not name:
                flash("Name and email required.", "danger")
            elif query_one("SELECT id FROM users WHERE email=?", (email,)):
                flash("Email already registered.", "danger")
            else:
                execute(
                    """INSERT INTO users
                       (email, password_hash, name, role, hospital_id,
                        is_theatre_in_charge, is_org_admin, phone, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        email,
                        generate_password_hash(password),
                        name,
                        "theatre",
                        u["hospital_id"],
                        is_tic,
                        is_admin,
                        phone,
                        now_iso(),
                    ),
                )
                flash(f"User {name} added.", "success")
        elif action == "deactivate":
            uid = int(request.form.get("user_id") or 0)
            if uid and uid != u["id"]:
                execute(
                    "UPDATE users SET active=0 WHERE id=? AND hospital_id=?",
                    (uid, u["hospital_id"]),
                )
                flash("User deactivated.", "info")
        return redirect(url_for("hospital_users"))

    users = query_all(
        """SELECT * FROM users
           WHERE hospital_id=? AND active=1
           ORDER BY is_theatre_in_charge DESC, name""",
        (u["hospital_id"],),
    )
    hospital = query_one("SELECT * FROM hospitals WHERE id=?", (u["hospital_id"],))
    return render_template("org_users.html", users=users, org=hospital, org_type="hospital")


# ---------------------------------------------------------------------------
# Supplier
# ---------------------------------------------------------------------------

def supplier_dashboard(u):
    orders = query_all(
        """SELECT so.*, c.public_id, c.procedure_label, c.surgeon_name, c.surgery_at,
                  c.patient_initials, c.patient_uhid_tail, h.name AS hospital_name
           FROM supplier_orders so
           JOIN cases c ON c.id = so.case_id
           JOIN hospitals h ON h.id = c.hospital_id
           WHERE so.supplier_company_id=?
           ORDER BY so.created_at DESC
           LIMIT 50""",
        (u["supplier_company_id"],),
    )
    new_count = sum(1 for o in orders if o["status"] == "notified")
    return render_template(
        "supplier_dashboard.html",
        orders=orders,
        new_count=new_count,
        is_org_admin=bool(u["is_org_admin"]),
    )


@app.route("/orders/<int:order_id>/accept", methods=["POST"])
@login_required
@role_required("supplier")
def accept_order(order_id):
    u = current_user()
    order = query_one("SELECT * FROM supplier_orders WHERE id=?", (order_id,))
    if not order or order["supplier_company_id"] != u["supplier_company_id"]:
        flash("Order not found.", "danger")
        return redirect(url_for("dashboard"))
    if order["status"] != "notified":
        flash("Order already actioned.", "info")
        return redirect(url_for("view_case", case_id=order["case_id"]))

    on_day = (request.form.get("on_day_person") or "").strip()
    on_day_role = (request.form.get("on_day_person_role") or "").strip()
    ts = now_iso()
    execute(
        """UPDATE supplier_orders
           SET status='accepted', accepted_at=?, on_day_person=?, on_day_person_role=?,
               updated_at=?
           WHERE id=?""",
        (ts, on_day or u["name"], on_day_role or "Coordinator", ts, order_id),
    )
    case = case_with_hospital(order["case_id"])
    supplier = query_one(
        "SELECT * FROM supplier_companies WHERE id=?", (u["supplier_company_id"],)
    )
    # Notify hospital
    hospital_users = query_all(
        "SELECT email, phone FROM users WHERE hospital_id=? AND active=1",
        (case["hospital_id"],),
    )
    contact = hospital_users[0]["email"] if hospital_users else "hospital"
    notify_hospital_accepted(case, supplier["name"], contact)
    recompute_case_status(order["case_id"])
    flash("Order accepted. Hospital has been notified.", "success")
    return redirect(url_for("view_case", case_id=order["case_id"]))


@app.route("/orders/<int:order_id>/deliver", methods=["POST"])
@login_required
@role_required("supplier")
def deliver_order(order_id):
    u = current_user()
    order = query_one("SELECT * FROM supplier_orders WHERE id=?", (order_id,))
    if not order or order["supplier_company_id"] != u["supplier_company_id"]:
        flash("Order not found.", "danger")
        return redirect(url_for("dashboard"))
    if order["status"] not in ("accepted", "notified"):
        flash("Cannot mark delivered from current status.", "warning")
        return redirect(url_for("view_case", case_id=order["case_id"]))

    on_day = (request.form.get("on_day_person") or order["on_day_person"] or "").strip()
    on_day_role = (request.form.get("on_day_person_role") or order["on_day_person_role"] or "").strip()
    ts = now_iso()
    # Auto-accept if still only notified
    accepted_at = order["accepted_at"] or ts
    execute(
        """UPDATE supplier_orders
           SET status='delivered', delivered_at=?, accepted_at=?,
               on_day_person=?, on_day_person_role=?, updated_at=?
           WHERE id=?""",
        (ts, accepted_at, on_day or u["name"], on_day_role or "Theatre tech", ts, order_id),
    )
    recompute_case_status(order["case_id"])
    flash("Marked as delivered.", "success")
    return redirect(url_for("view_case", case_id=order["case_id"]))


@app.route("/orders/<int:order_id>/invoice", methods=["POST"])
@login_required
@role_required("supplier")
def invoice_order(order_id):
    u = current_user()
    order = query_one("SELECT * FROM supplier_orders WHERE id=?", (order_id,))
    if not order or order["supplier_company_id"] != u["supplier_company_id"]:
        flash("Order not found.", "danger")
        return redirect(url_for("dashboard"))
    if order["status"] not in ("usage_confirmed", "delivered"):
        # Allow invoice after usage confirmed ideally; allow after delivered for flexibility
        if order["status"] != "usage_confirmed":
            flash("Confirm usage first, or ensure order is ready for invoicing.", "warning")
            return redirect(url_for("view_case", case_id=order["case_id"]))

    base = order["actual_total_kes"]
    if base is None:
        # Fall back to ordered if actual not set
        lines = lines_for_order(order_id)
        base = sum(
            (ln["qty_actual"] if ln["qty_actual"] is not None else ln["qty_ordered"])
            * ln["unit_price_kes"]
            for ln in lines
        )
    fee = int(round(base * FEE_PERCENT))
    inv_no = f"INV-{order['id']}-{datetime.now(timezone.utc).strftime('%y%m%d')}"
    ts = now_iso()
    execute(
        """UPDATE supplier_orders
           SET status='invoiced', invoiced_at=?, invoice_number=?,
               invoice_total_kes=?, fee_kes=?, actual_total_kes=?, updated_at=?
           WHERE id=?""",
        (ts, inv_no, base, fee, base, ts, order_id),
    )
    recompute_case_status(order["case_id"])
    flash(f"Invoice {inv_no} generated. Platform fee (5%): {fmt_kes(fee)}.", "success")
    return redirect(url_for("view_case", case_id=order["case_id"]))


@app.route("/supplier/users", methods=["GET", "POST"])
@login_required
@role_required("supplier")
def supplier_users():
    u = current_user()
    if not u["is_org_admin"]:
        flash("Only supplier admins can manage users.", "danger")
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        action = request.form.get("action")
        if action == "add":
            email = (request.form.get("email") or "").strip().lower()
            name = (request.form.get("name") or "").strip()
            phone = (request.form.get("phone") or "").strip()
            password = request.form.get("password") or "demo1234"
            is_admin = 1 if request.form.get("is_org_admin") else 0
            if not email or not name:
                flash("Name and email required.", "danger")
            elif query_one("SELECT id FROM users WHERE email=?", (email,)):
                flash("Email already registered.", "danger")
            else:
                execute(
                    """INSERT INTO users
                       (email, password_hash, name, role, supplier_company_id,
                        is_org_admin, phone, created_at)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        email,
                        generate_password_hash(password),
                        name,
                        "supplier",
                        u["supplier_company_id"],
                        is_admin,
                        phone,
                        now_iso(),
                    ),
                )
                flash(f"User {name} added.", "success")
        elif action == "deactivate":
            uid = int(request.form.get("user_id") or 0)
            if uid and uid != u["id"]:
                execute(
                    "UPDATE users SET active=0 WHERE id=? AND supplier_company_id=?",
                    (uid, u["supplier_company_id"]),
                )
                flash("User deactivated.", "info")
        return redirect(url_for("supplier_users"))

    users = query_all(
        """SELECT * FROM users
           WHERE supplier_company_id=? AND active=1
           ORDER BY is_org_admin DESC, name""",
        (u["supplier_company_id"],),
    )
    company = query_one(
        "SELECT * FROM supplier_companies WHERE id=?", (u["supplier_company_id"],)
    )
    return render_template("org_users.html", users=users, org=company, org_type="supplier")


# ---------------------------------------------------------------------------
# Super Admin
# ---------------------------------------------------------------------------

def admin_dashboard(u):
    hospitals = query_all("SELECT * FROM hospitals ORDER BY name")
    suppliers = query_all("SELECT * FROM supplier_companies ORDER BY name")
    cases = query_all(
        """SELECT c.*, h.name AS hospital_name
           FROM cases c JOIN hospitals h ON h.id=c.hospital_id
           ORDER BY c.created_at DESC LIMIT 20"""
    )
    fee_rows = query_all(
        """SELECT sc.name, SUM(COALESCE(so.fee_kes,0)) AS fees,
                  COUNT(so.id) AS invoice_count
           FROM supplier_orders so
           JOIN supplier_companies sc ON sc.id=so.supplier_company_id
           WHERE so.fee_kes IS NOT NULL AND so.fee_kes > 0
           GROUP BY sc.name
           ORDER BY fees DESC"""
    )
    total_fees = sum(r["fees"] or 0 for r in fee_rows)
    catalog_count = query_one("SELECT COUNT(*) AS n FROM catalog_items WHERE active=1")["n"]
    return render_template(
        "admin_dashboard.html",
        hospitals=hospitals,
        suppliers=suppliers,
        cases=cases,
        fee_rows=fee_rows,
        total_fees=total_fees,
        catalog_count=catalog_count,
    )


@app.route("/admin/hospitals", methods=["POST"])
@login_required
@role_required("admin")
def admin_add_hospital():
    name = (request.form.get("name") or "").strip()
    city = (request.form.get("city") or "").strip()
    if not name:
        flash("Hospital name required.", "danger")
    elif query_one("SELECT id FROM hospitals WHERE name=?", (name,)):
        flash("Hospital already exists.", "warning")
    else:
        execute(
            "INSERT INTO hospitals (name, city, created_at) VALUES (?,?,?)",
            (name, city, now_iso()),
        )
        flash(f"Hospital {name} added.", "success")
    return redirect(url_for("dashboard"))


@app.route("/admin/suppliers", methods=["POST"])
@login_required
@role_required("admin")
def admin_add_supplier():
    name = (request.form.get("name") or "").strip()
    phone = (request.form.get("phone") or "").strip()
    email = (request.form.get("email") or "").strip()
    focus = (request.form.get("focus") or "").strip()
    coord_email = (request.form.get("coord_email") or "").strip().lower()
    coord_name = (request.form.get("coord_name") or "").strip() or f"{name} Coordinator"
    password = request.form.get("password") or "demo1234"

    if not name:
        flash("Supplier name required.", "danger")
        return redirect(url_for("dashboard"))
    if query_one("SELECT id FROM supplier_companies WHERE name=?", (name,)):
        flash("Supplier already exists.", "warning")
        return redirect(url_for("dashboard"))

    cur = execute(
        """INSERT INTO supplier_companies (name, phone, email, focus, created_at)
           VALUES (?,?,?,?,?)""",
        (name, phone, email, focus, now_iso()),
    )
    sid = cur.lastrowid
    if coord_email:
        if not query_one("SELECT id FROM users WHERE email=?", (coord_email,)):
            execute(
                """INSERT INTO users
                   (email, password_hash, name, role, supplier_company_id,
                    is_org_admin, phone, created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    coord_email,
                    generate_password_hash(password),
                    coord_name,
                    "supplier",
                    sid,
                    1,
                    phone,
                    now_iso(),
                ),
            )
    flash(f"Supplier {name} added" + (f" with login {coord_email}" if coord_email else "") + ".", "success")
    return redirect(url_for("dashboard"))


@app.route("/admin/catalog", methods=["GET", "POST"])
@login_required
@role_required("admin")
def admin_catalog():
    if request.method == "POST":
        sku = (request.form.get("sku") or "").strip().upper()
        name = (request.form.get("name") or "").strip()
        discipline = request.form.get("discipline") or "ortho"
        tags = (request.form.get("procedure_tags") or "").strip()
        price = int(request.form.get("unit_price_kes") or 0)
        supplier_id = int(request.form.get("supplier_company_id") or 0)
        is_kit = 1 if request.form.get("is_kit") else 0
        if not sku or not name or not supplier_id:
            flash("SKU, name and supplier required.", "danger")
        elif query_one("SELECT id FROM catalog_items WHERE sku=?", (sku,)):
            flash("SKU already exists.", "warning")
        else:
            execute(
                """INSERT INTO catalog_items
                   (sku, name, discipline, procedure_tags, unit_price_kes,
                    supplier_company_id, is_kit)
                   VALUES (?,?,?,?,?,?,?)""",
                (sku, name, discipline, tags, price, supplier_id, is_kit),
            )
            flash(f"Catalog item {sku} added.", "success")
        return redirect(url_for("admin_catalog"))

    items = query_all(
        """SELECT ci.*, sc.name AS supplier_name
           FROM catalog_items ci
           JOIN supplier_companies sc ON sc.id=ci.supplier_company_id
           WHERE ci.active=1
           ORDER BY sc.name, ci.name"""
    )
    suppliers = query_all("SELECT * FROM supplier_companies ORDER BY name")
    return render_template("admin_catalog.html", items=items, suppliers=suppliers)


@app.route("/admin/invoices", methods=["GET", "POST"])
@login_required
@role_required("admin")
def admin_invoices():
    if request.method == "POST":
        supplier_id = int(request.form.get("supplier_company_id") or 0)
        period = (request.form.get("period_label") or "").strip() or "Current period"
        # Sum unbilled platform fees for this supplier
        rows = query_all(
            """SELECT so.id, so.fee_kes, so.invoice_number, c.public_id
               FROM supplier_orders so
               JOIN cases c ON c.id=so.case_id
               WHERE so.supplier_company_id=? AND so.fee_kes IS NOT NULL AND so.fee_kes > 0
                 AND so.status='invoiced'""",
            (supplier_id,),
        )
        total = sum(r["fee_kes"] or 0 for r in rows)
        if not rows:
            flash("No billable fees for this supplier yet.", "info")
        else:
            execute(
                """INSERT INTO platform_invoices
                   (supplier_company_id, period_label, total_fee_kes, line_count, status, created_at)
                   VALUES (?,?,?,?,?,?)""",
                (supplier_id, period, total, len(rows), "issued", now_iso()),
            )
            flash(f"Platform invoice issued: {fmt_kes(total)} across {len(rows)} orders.", "success")
        return redirect(url_for("admin_invoices"))

    invoices = query_all(
        """SELECT pi.*, sc.name AS supplier_name
           FROM platform_invoices pi
           JOIN supplier_companies sc ON sc.id=pi.supplier_company_id
           ORDER BY pi.created_at DESC"""
    )
    suppliers = query_all("SELECT * FROM supplier_companies ORDER BY name")
    pending = query_all(
        """SELECT sc.id, sc.name, SUM(so.fee_kes) AS pending_fees, COUNT(so.id) AS n
           FROM supplier_orders so
           JOIN supplier_companies sc ON sc.id=so.supplier_company_id
           WHERE so.fee_kes IS NOT NULL AND so.fee_kes > 0 AND so.status='invoiced'
           GROUP BY sc.id, sc.name
           ORDER BY pending_fees DESC"""
    )
    return render_template(
        "admin_invoices.html",
        invoices=invoices,
        suppliers=suppliers,
        pending=pending,
    )


# ---------------------------------------------------------------------------
# API — catalog search (for typeahead)
# ---------------------------------------------------------------------------

@app.route("/api/catalog/search")
@login_required
def api_catalog_search():
    q = (request.args.get("q") or "").strip().lower()
    procedure = (request.args.get("procedure") or "").strip().lower()
    rows = query_all(
        """SELECT ci.*, sc.name AS supplier_name
           FROM catalog_items ci
           JOIN supplier_companies sc ON sc.id=ci.supplier_company_id
           WHERE ci.active=1
           ORDER BY ci.is_kit DESC, ci.name"""
    )
    results = []
    for r in rows:
        hay = f"{r['sku']} {r['name']} {r['supplier_name']} {r['procedure_tags'] or ''}".lower()
        if q and q not in hay:
            continue
        if procedure and procedure not in (r["procedure_tags"] or "").lower() and not r["is_kit"]:
            # still allow if no tags or kit
            if r["procedure_tags"] and procedure not in (r["procedure_tags"] or "").lower():
                # soft filter — include anyway if query empty-ish
                pass
        results.append(
            {
                "id": r["id"],
                "sku": r["sku"],
                "name": r["name"],
                "price": r["unit_price_kes"],
                "supplier_id": r["supplier_company_id"],
                "supplier_name": r["supplier_name"],
                "is_kit": bool(r["is_kit"]),
                "tags": r["procedure_tags"] or "",
            }
        )
    return jsonify(results[:40])


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    migrate_and_seed()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5050)), debug=not IS_PRODUCTION)
