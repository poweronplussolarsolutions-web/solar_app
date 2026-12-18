"""
Power on Plus Solar Solutions — Flask Web Application
=====================================================
Run:  python app.py
Deps: pip install flask flask-sqlalchemy flask-login flask-migrate pymysql flask-wtf flask-limiter
"""
import pymysql
pymysql.install_as_MySQLdb()
from flask import Flask, render_template, redirect, url_for, request, flash, jsonify, session, make_response
from flask_sqlalchemy import SQLAlchemy
import secrets
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps
from datetime import datetime, date, timezone, timedelta
from decimal import Decimal
import os
import re
import uuid
from copy import copy
import shutil
from collections import Counter
from solar_app_software.rts_feasibility import build_rts_feasibility_pdf
from pywebpush import webpush, WebPushException
from urllib.parse import quote_plus 
import json as _json
from flask import send_from_directory
from flask import send_file
import tempfile, calendar
from flask import abort 
from sqlalchemy.orm import joinedload
from sqlalchemy import func
import re
from datetime import datetime, date
from openpyxl import load_workbook
# from solar_app_software.logging_system import (
#     setup_logging, security_log,
#     log_login_attempt, log_lockout, log_password_change,
#     log_admin_action, log_access_denied,
# )
from sqlalchemy.orm import selectinload,joinedload,noload
from flask_login import user_loaded_from_request
# ── Security imports ──────────────────────────────────────────────────────────
from flask_wtf.csrf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import generate_csrf
from dotenv import load_dotenv
load_dotenv()

DCR_SUBSIDY_AMOUNT = 78000
SERVICE_BACKFILL_FLAG_DAYS = 30

PROJECT_STAGES = [
    'Lead', 'Site Visit', 'Documentation',
    'Onsite Work', 'Connection', 'Subsidy', 'Payment',
]
STAGE_STATUS_MAP = {
    'Lead': 'Lead', 'Site Visit': 'InProgress', 'Documentation': 'InProgress',
    'Onsite Work': 'InProgress', 'Connection': 'InProgress',
    'Subsidy': 'InProgress', 'Payment': 'InProgress',
}
STATUS_FILTER_MAP = {
    'InProgress': ['InProgress'],
    'Delayed':    ['Delayed'],
    'Completed':  ['Completed', 'Closed'],
    'OnHold':     ['OnHold'],
    'Cancelled':  ['Cancelled'],
}

# ── Login-attempt tracking (in-memory; swap for Redis in production) ──────────
_login_attempts: dict = {}   # ip -> {'count': int, 'locked_until': datetime|None}
MAX_LOGIN_ATTEMPTS  = 5
LOCKOUT_MINUTES     = 15


def get_document_stages():
    return DocumentStage.query.filter_by(is_active=True).order_by(DocumentStage.sort_order).all()


def get_expected_docs(project_type, project_subtype=None, loan_subtype=None, work_category='Installation'):
    docs = []
    for stage in get_document_stages():
        if work_category == 'Outside':
            if stage.condition in ('always', 'outside'):
                docs.extend(stage.doc_list)
            continue
        
        if stage.condition == 'always':
            docs.extend(stage.doc_list)
        elif stage.condition == 'loan' and project_type == 'Loan':
            docs.extend(stage.doc_list)
        elif stage.condition == 'loan_self' and project_type == 'Loan' and loan_subtype != 'Assisted':
            docs.extend(stage.doc_list)
        elif stage.condition == 'dcr' and project_subtype == 'DCR':
            docs.extend(stage.doc_list)
    return docs



POST_ONSITE_STAGES = ('Connection', 'Subsidy', 'Payment')


def _onsite_work_started(p):
    """True once any step after Feasibility has actually begun — a later
    stage, or any onsite phase (structure / installation / electrical)
    that is no longer NotStarted."""
    if p.stage in POST_ONSITE_STAGES:
        return True
    op = p.onsite_progress
    if not op:
        return False
    return any(
        (s or 'NotStarted') != 'NotStarted'
        for s in (op.structure_work_status, op.installation_status, op.electrical_status)
    )
def get_doc_completion(project):
    expected = get_expected_docs(project.project_type, project.project_subtype,
                                  project.loan_subtype, project.work_category)
    recorded = {d.doc_type: d for d in project.documents}
    done_count = sum(1 for n in expected if n in recorded and recorded[n].status in ('Received','Sent','Completed'))
    return done_count, len(expected)
FEASIBILITY_EXPIRY_DAYS = 30
PAYMENT_DELAY_DAYS = 14
ONSITE_DEADLINE_DAYS = 45   # site work must finish within this many days of registration
ONSITE_WARN_DAYS     = 7    # badge turns urgent when this many days or fewer remain
LOAN_SINGLE_DISBURSEMENT_AMOUNT = 200000  # ₹2,00,000 — banks disburse loans up to
                                            # this amount in a single instalment;
                                            # no second instalment is ever expected
DOC_STAFF_ROLES = ('documents', 'documents_k')

def _compute_daily_tasks(user):
    """Daily task list for Documents staff and Office (for their own MNRE
    reminders) — built from live project data. Nothing here is stored; only
    completion state is persisted. Outside-work projects are excluded
    entirely — they don't follow the normal feasibility/bank-instalment
    pipeline."""
    if user.role not in DOC_STAFF_ROLES and user.role != 'office':
        return []

    tasks = []
    today = date.today()

    if user.role in DOC_STAFF_ROLES:
        # ── Projects missing key onboarding details ─────────────────────
        detail_q = Project.query.options(
            joinedload(Project.customer),
            joinedload(Project.connection_details),
        ).filter(
            Project.doc_staff_id == user.id,
            Project.work_category != 'Outside',
            Project.status.notin_(['Cancelled', 'OnHold', 'Completed', 'Closed']),
        )
        for p in detail_q.all():
            missing = []
            cust = p.customer
            if not (cust and cust.house_name and cust.place and cust.pincode):
                missing.append('address')
            if not p.total_amount or float(p.total_amount) <= 0:
                missing.append('work amount')
            cd = p.connection_details
            if not (cd and cd.consumer_number):
                missing.append('consumer number')

            if missing:
                tasks.append({
                    'key': f'missing_details_{p.id}', 'type': 'missing_details',
                    'label': 'Details pending',
                    'title': f'{p.project_code} — {p.customer.name}: missing {", ".join(missing)}',
                    'project_id': p.id, 'urgency': 'info',
                })

        # ── Feasibility expired ──────────────────────────────────────────
        cutoff = today - timedelta(days=FEASIBILITY_EXPIRY_DAYS)
        feas_docs = Document.query.filter(
            Document.doc_type == 'Feasibility Receipt',
            Document.status.in_(['Received', 'Sent', 'Completed']),
            Document.received_date.isnot(None),
            Document.received_date <= cutoff,
        ).all()
        for d in feas_docs:
            p = Project.query.get(d.project_id)
            if not p or p.doc_staff_id != user.id or p.work_category == 'Outside':
                continue
            if p.status in ('Cancelled', 'OnHold', 'Completed', 'Closed'):
                continue
            if _onsite_work_started(p):
                continue
            tasks.append({
                'key': f'feas_expired_{p.id}', 'type': 'feasibility_expired',
                'label': 'Feasibility expired', 'title': f'{p.project_code} — {p.customer.name}',
                'project_id': p.id, 'urgency': 'danger',
            })

        # ── First payment delayed ────────────────────────────────────────
        cutoff = today - timedelta(days=PAYMENT_DELAY_DAYS)
        bank_file_docs = Document.query.filter(
            Document.doc_type == 'Bank File',
            Document.status.in_(['Received', 'Sent', 'Completed']),
            Document.received_date.isnot(None),
            Document.received_date <= cutoff,
        ).all()
        for d in bank_file_docs:
            p = Project.query.get(d.project_id)
            if not p or p.doc_staff_id != user.id or p.work_category == 'Outside':
                continue
            if p.project_type != 'Loan' or p.status in ('Cancelled', 'OnHold'):
                continue
            has_first = any(pay.payment_source == 'Bank' and pay.instalment == 'First' for pay in p.payments)
            if not has_first:
                tasks.append({
                    'key': f'pay1_delayed_{p.id}', 'type': 'payment_delayed',
                    'label': 'First payment delayed', 'title': f'{p.project_code} — {p.customer.name}',
                    'project_id': p.id, 'urgency': 'danger',
                })

        # ── Second payment delayed ───────────────────────────────────────
        # Two independent triggers, either one is enough to flag delayed:
        #   A) Installation was marked Completed 2+ weeks ago, and staff
        #      haven't even marked the "Second Payment" document yet.
        #   B) The "Second Payment" document WAS marked, but 2+ weeks have
        #      passed since that marking and the actual bank payment still
        #      hasn't been recorded.
        loan_projects = Project.query.options(
            joinedload(Project.documents),
            joinedload(Project.onsite_progress),
        ).filter(
            Project.project_type == 'Loan',
            Project.status.notin_(['Cancelled', 'OnHold']),
            Project.doc_staff_id == user.id,
            Project.work_category != 'Outside',
        ).all()
        for p in loan_projects:
            first_pay = next((pay for pay in p.payments
                               if pay.payment_source == 'Bank' and pay.instalment == 'First'), None)
            has_second = any(pay.payment_source == 'Bank' and pay.instalment == 'Second' for pay in p.payments)

            if not first_pay or has_second:
                continue
            if float(first_pay.amount) >= LOAN_SINGLE_DISBURSEMENT_AMOUNT:
                continue

            second_pay_doc = next((d for d in p.documents if d.doc_type == 'Second Payment'), None)
            second_marked_done = bool(
                second_pay_doc and second_pay_doc.status in ('Received', 'Sent', 'Completed')
                and second_pay_doc.received_date
            )

            op = p.onsite_progress
            installation_stale = bool(
                op and op.installation_status == 'Completed' and op.installation_end_date
                and (today - op.installation_end_date).days > PAYMENT_DELAY_DAYS
            )

            # Trigger A — installation done 2+ weeks ago, not even marked yet
            not_marked_delayed = installation_stale and not second_marked_done

            # Trigger B — marked, but 2+ weeks since marking with no payment
            marked_delayed = bool(
                second_marked_done
                and (today - second_pay_doc.received_date).days > PAYMENT_DELAY_DAYS
            )

            if not_marked_delayed or marked_delayed:
                tasks.append({
                    'key': f'pay2_delayed_{p.id}', 'type': 'payment_delayed',
                    'label': 'Second payment delayed', 'title': f'{p.project_code} — {p.customer.name}',
                    'project_id': p.id, 'urgency': 'danger',
                })

    # ── Installation completed but MNRE not yet marked done ─────────────
    # Documents staff get a specific "MNRE pending" reminder; office staff
    # (who can also carry doc_staff assignments) get a generic
    # "All documents pending" nudge instead.
    installed_q = Project.query.options(
        joinedload(Project.customer),
        joinedload(Project.documents),
        joinedload(Project.onsite_progress),
    ).filter(
        Project.doc_staff_id == user.id,
        Project.work_category != 'Outside',
        Project.status.notin_(['Cancelled', 'OnHold']),
    )
    for p in installed_q.all():
        op = p.onsite_progress
        if not (op and op.installation_status == 'Completed'):
            continue
        doc_map = {d.doc_type: d for d in p.documents}
        mnre_doc = doc_map.get('MNRE')
        mnre_done = bool(mnre_doc and mnre_doc.status in ('Received', 'Sent', 'Completed'))
        # MNRE only applies to DCR projects — Non-DCR never needs this doc.
        mnre_applicable = (p.project_subtype == 'DCR')
        if mnre_done or not mnre_applicable:
            continue

        if user.role in DOC_STAFF_ROLES:
            tasks.append({
                'key': f'mnre_pending_{p.id}', 'type': 'mnre_pending',
                'label': 'MNRE pending',
                'title': f'{p.project_code} — {p.customer.name}: Installation completed, MNRE not submitted',
                'project_id': p.id, 'urgency': 'danger',
            })
        else:  # office
            tasks.append({
                'key': f'docs_pending_{p.id}', 'type': 'documents_pending',
                'label': 'All documents pending',
                'title': f'{p.project_code} — {p.customer.name}: Installation completed, documents not finalized',
                'project_id': p.id, 'urgency': 'danger',
            })

    return tasks
def _snapshot_today_tasks(user, tasks):
    """Persist today's live-computed task list, skipping any task_key
    already snapshotted for today (idempotent across repeated page loads)."""
    if not tasks:
        return
    today = date.today()
    existing_keys = {
        k for (k,) in db.session.query(DailyTaskSnapshot.task_key).filter_by(
            user_id=user.id, task_date=today
        ).all()
    }
    for t in tasks:
        if t['key'] in existing_keys:
            continue
        db.session.add(DailyTaskSnapshot(
            user_id=user.id, task_date=today, task_key=t['key'], task_type=t['type'],
            label=t['label'], title=t['title'], project_id=t.get('project_id'),
            urgency=t['urgency'],
        ))
    db.session.commit()
def _pending_excess_settlements():
    """Pending excess settlements, exactly ONE row per project, oldest first.
    Returns (items, total). Customer excess uses the REMAINING amount after
    adjustments to other customers."""
    today = date.today()
    by_project = {}

    def _row(project):
        return by_project.setdefault(project.id, {
            'project': project, 'customer': 0.0, 'bank_pay': 0.0,
            'bank_ret': 0.0, 'date': None,
        })

    def _older(row, d):
        d = d or today
        row['date'] = d if row['date'] is None else min(row['date'], d)

    pay_excess = (PaymentExcess.query
        .join(Project)
        .options(joinedload(PaymentExcess.project).joinedload(Project.customer))
        .filter(PaymentExcess.status == 'Pending',
                Project.status != 'Cancelled')
        .all())
    for e in pay_excess:
        row = _row(e.project)
        if e.source == 'Customer':
            row['customer'] += e.remaining
        else:
            row['bank_pay'] += e.remaining
        _older(row, e.detected_date or (e.created_at.date() if e.created_at else None))

    bank_excess = (BankExcessReturn.query
        .join(Project)
        .options(joinedload(BankExcessReturn.project).joinedload(Project.customer))
        .filter(BankExcessReturn.returned == False,
                Project.status != 'Cancelled')
        .all())
    for e in bank_excess:
        row = _row(e.project)
        row['bank_ret'] += e.remaining
        _older(row, e.received_date or (e.created_at.date() if e.created_at else None))

    items = []
    for r in by_project.values():
        bank = max(r['bank_pay'], r['bank_ret'])
        amount = r['customer'] + bank
        if amount <= 0.01:
            continue
        kinds = []
        if r['customer'] > 0.01:
            kinds.append('Customer')
        if bank > 0.01:
            kinds.append('Bank')
        items.append({
            'project': r['project'],
            'kinds':   kinds,
            'amount':  amount,
            'date':    r['date'],
            'days':    (today - r['date']).days,
        })

    items.sort(key=lambda x: x['date'])
    return items, sum(i['amount'] for i in items)
def _compute_payment_reminder_tasks(user):
    """Daily reminder list for Payments staff — projects where the customer
    promised a payment on or before today and it hasn't come in yet."""
    if user.role not in ('payments', 'admin'):
        return []
    today = date.today()
    tasks = []
    due = (PaymentReminder.query
           .join(Project)
           .filter(PaymentReminder.status == 'Pending',
                   PaymentReminder.promised_date <= today,
                   Project.status.notin_(['Cancelled', 'OnHold']),
                   Project.work_category != 'Outside')
           .order_by(PaymentReminder.promised_date)
           .all())
    for r in due:
        p = r.project
        overdue = r.promised_date < today
        amt_txt = f' — ₹{float(r.amount):,.0f} promised' if r.amount else ''
        tasks.append({
            'key': f'pay_reminder_{r.id}',
            'type': 'payment_reminder',
            'label': 'Payment overdue' if overdue else 'Payment due today',
            'title': f'{p.project_code} — {p.customer.name}{amt_txt}',
            'project_id': p.id,
            'urgency': 'danger' if overdue else 'info',
        })
    return tasks
def _rts_preview_path(pid):
    return os.path.join(tempfile.gettempdir(), f'rts_feasibility_{pid}_{current_user.id}.pdf')
# ─────────────────────────────────────────────────────────────────────────────
# APP CONFIG
# ─────────────────────────────────────────────────────────────────────────────

app = Flask(__name__)
DESKTOP_HOST = 'app.poweronplussolarsolutions.in'
DESKTOP_HEADER = 'X-PowerOn-Desktop-Key'
DESKTOP_CLIENT_KEY = os.environ.get('DESKTOP_CLIENT_KEY', '')

@app.before_request
def require_desktop_client_on_app_subdomain():
    host = (request.host or '').split(':', 1)[0].lower()
    if host != DESKTOP_HOST:
        return None

    
    if not DESKTOP_CLIENT_KEY:
        app.logger.error('DESKTOP_CLIENT_KEY is not configured')
        abort(503)

    supplied = request.headers.get(DESKTOP_HEADER, '')
    if not supplied or not secrets.compare_digest(supplied, DESKTOP_CLIENT_KEY):
        abort(403)

    return None

# ── Secret key: MUST be set via environment variable in production ────────────
_INSECURE_DEV_KEY = 'solar-dev-only-insecure-key-change-me'
_secret = os.environ.get('SECRET_KEY', '')
if not _secret or _secret == _INSECURE_DEV_KEY:
    if os.environ.get('FLASK_ENV') == 'production':
        raise RuntimeError('SECRET_KEY must be set to a long random value in production. '
                           'Generate one with: python -c "import secrets; print(secrets.token_hex(32))"')
    import warnings
    warnings.warn('SECRET_KEY env var not set — using an insecure dev key. '
                  'Password-reset links are disabled while this is the case.', stacklevel=1)
    _secret = _INSECURE_DEV_KEY
app.config['SECRET_KEY'] = _secret
db_port=os.getenv("DB_PORT")or"3306"
app.config['SQLALCHEMY_DATABASE_URI']=os.getenv("DATABASE_URL")
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    'pool_recycle': 180,        
    'pool_pre_ping': True,      
    'pool_timeout': 5,
    'pool_size': 5,
    'max_overflow': 10,
    'connect_args':{'connect_timeout':5},
}
# @app.teardown_appcontext
# def shutdown_session(exception=None):
#     try:
#         db.session.remove()
#     except Exception as e:
#         print("Session cleanup error:", e)
# app.config['SQLALCHEMY_DATABASE_URI'] = (
#     f"mysql+pymysql://{os.getenv('DB_USER')}:{os.getenv('DB_PASSWORD')}"
#     f"@{os.getenv('DB_HOST')}:{os.getenv('DB_PORT')}/{os.getenv('DB_NAME')}"
# )
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# ── Session / cookie hardening ────────────────────────────────────────────────
app.config['SESSION_COOKIE_HTTPONLY'] = True          # JS cannot read cookie
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'        # CSRF mitigation
app.config['SESSION_COOKIE_SECURE']   = os.environ.get('FLASK_ENV') == 'production'
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=7)
app.config['WTF_CSRF_TIME_LIMIT']     = 3600          # CSRF token valid 1 h

db           = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view          = 'login'
login_manager.login_message_category = 'info'

def get_db_connection():
    return mysql.connector.connect(
        host=os.getenv("DB_HOST"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        database=os.getenv("DB_NAME"),
        port=int(os.getenv("DB_PORT")),  
        ssl_disabled=False
    )

import mysql.connector
import os
# app.secret_key=os.getenv("SECRET_KEY")
# ── CSRF protection (covers all POST/PUT/DELETE forms automatically) ──────────
app.config['WTF_CSRF_SSL_STRICT'] = False
csrf = CSRFProtect(app)

# ── Rate limiter ─────────────────────────────────────────────────────────────
limiter = Limiter(
    key_func=get_remote_address,
    app=app,
    default_limits=[],          # no global limit; apply per-route
    storage_uri='memory://',    # swap to 'redis://localhost:6379' in production
)
# setup_logging(app)
from flask_apscheduler import APScheduler

scheduler = APScheduler()
scheduler.init_app(app)

@scheduler.task('cron', id='refresh_service_statuses_job', hour=0, minute=5)
def scheduled_refresh_service_statuses():
    with app.app_context():
        refresh_service_statuses()
@scheduler.task('cron', id='onsite_deadline_reminders_job', hour=8, minute=0)
def scheduled_onsite_deadline_reminders():
    with app.app_context():
        today = date.today()
        projs = (Project.query
                 .options(joinedload(Project.customer), joinedload(Project.onsite_progress))
                 .filter(Project.registration_date.isnot(None),
                         Project.work_category != 'Outside',
                         Project.status.notin_(['Cancelled', 'OnHold', 'Closed', 'Completed']))
                 .all())
        for p in projs:
            left = p.onsite_days_left
            if left is None:
                continue
            # 7 days, 3 days, due today, then every 7 days while overdue
            if not (left in (7, 3, 0) or (left < 0 and (-left) % 7 == 0)):
                continue
            code = f'{p.project_code} — {p.customer.name}'
            if left < 0:
                msg = f'{code}: Site work is {-left} day(s) overdue (due {p.onsite_deadline.strftime("%d %b")}).'
            elif left == 0:
                msg = f'{code}: Site work is due TODAY.'
            else:
                msg = f'{code}: {left} day(s) left to complete site work (due {p.onsite_deadline.strftime("%d %b")}).'
            # dedupe, since several workers may each run the job
            already = Notification.query.filter(
                Notification.project_id == p.id,
                Notification.message == msg[:255],
                Notification.created_at >= datetime.combine(today, datetime.min.time())).first()
            if already:
                continue
            notify_onsite_team(p.id, msg, 'warning')
        db.session.commit()
scheduler.start()
# ── Security headers (injected on every response) ────────────────────────────
@app.after_request
def set_security_headers(response):
    response.headers['X-Content-Type-Options']    = 'nosniff'
    response.headers['X-Frame-Options']           = 'SAMEORIGIN'
    response.headers['X-XSS-Protection']          = '1; mode=block'
    response.headers['Referrer-Policy']           = 'strict-origin-when-cross-origin'
    response.headers['Permissions-Policy']        = 'geolocation=(), microphone=(), camera=()'
    # Tight CSP — adjust 'unsafe-inline' once you move styles/scripts to files
    response.headers['Content-Security-Policy'] = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data: https://*.tile.openstreetmap.org; "
    "connect-src 'self' https://nominatim.openstreetmap.org https://fcm.googleapis.com; "
    "worker-src 'self'; "
    "manifest-src 'self';"
)
    return response


# ─────────────────────────────────────────────────────────────────────────────
# INPUT HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def _clean(value: str, max_len: int = 255) -> str:
    """Strip whitespace and enforce a maximum length."""
    return (value or '').strip()[:max_len]


def _safe_float(value, default: float = 0.0) -> float:
    try:
        v = float(str(value).replace(',', '.').strip())
        if v < 0 or v > 1_000_000_000:
            return default
        return round(v, 2)
    except (TypeError, ValueError):
        return default


def _validate_password(password: str) -> list[str]:
    """Return list of unmet password requirements."""
    errors = []
    if len(password) < 8:
        errors.append('at least 8 characters')
    if not re.search(r'[A-Z]', password):
        errors.append('one uppercase letter')
    if not re.search(r'[0-9]', password):
        errors.append('one digit')
    return errors
def _validate_phone(phone: str) -> bool:
    """True if empty (optional) or exactly 10 digits after stripping formatting."""
    if not phone:
        return True
    digits = re.sub(r'\D', '', phone)
    return len(digits) == 10

def _validate_email_format(email: str) -> bool:
    if not email:
        return True
    return bool(re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email))

def _clean_phone(phone: str) -> str:
    """Normalize to bare 10-digit string, stripping +91/0 prefixes."""
    digits = re.sub(r'\D', '', phone or '')
    if digits.startswith('91') and len(digits) == 12:
        digits = digits[2:]
    if digits.startswith('0') and len(digits) == 11:
        digits = digits[1:]
    return digits
AADHAAR_ADDR_FIELDS = (
    ('house_name', 120), ('place', 120), ('post', 120), ('pincode', 10),
    ('village', 120), ('taluk', 120), ('district', 80),
)
def _brands(p):
    """(panel_brand, inverter_brand) for display/reports."""
    pd_ = p.panel_details
    return ((pd_.panel_brand if pd_ and pd_.panel_brand else '—'),
            (pd_.inverter_brand if pd_ and pd_.inverter_brand else '—'))


def _save_brands(proj, form):
    """Write brands into PanelDetails (same row the Panel & meter card uses)."""
    if 'panel_brand' not in form and 'inverter_brand' not in form:
        return
    pb = _clean(form.get('panel_brand', ''), 100) or None
    ib = _clean(form.get('inverter_brand', ''), 100) or None
    pd_ = proj.panel_details
    if not pd_:
        if not pb and not ib:
            return
        pd_ = PanelDetails(project_id=proj.id)
        db.session.add(pd_)
    pd_.panel_brand    = pb
    pd_.inverter_brand = ib
    pd_.updated_by     = current_user.id
def _apply_aadhaar_address(cust, form):
    """Set the customer's Aadhaar address from a submitted form.
    'Same as communication' clears the Aadhaar columns and keeps only the flag."""
    same = 'aadhaar_same' in form
    cust.aadhaar_same = same
    for name, limit in AADHAAR_ADDR_FIELDS:
        cust.__setattr__(
            f'aadhaar_{name}',
            None if same else (_clean(form.get(f'aadhaar_{name}', ''), limit) or None)
        )
def _build_form_data():
    """Snapshot the submitted form fields so the New Project template can
    repopulate them if we need to re-render after a validation error."""
    f = request.form.get
    return {
        'customer_name':          f('customer_name', ''),
        'phone':                  f('phone', ''),
        'alt_phone':              f('alt_phone', ''),
        'email':                  f('email', ''),
        'house_name':             f('house_name', ''),
        'place':                  f('place', ''),
        'post':                   f('post', ''),
        'pincode':                f('pincode', ''),
        'village':                f('village', ''),
        'taluk':                  f('taluk', ''),
        'district':               f('district', ''),
        'aadhaar_same':           '1' if 'aadhaar_same' in request.form else '0',
        'aadhaar_house_name':     f('aadhaar_house_name', ''),
        'aadhaar_place':          f('aadhaar_place', ''),
        'aadhaar_post':           f('aadhaar_post', ''),
        'aadhaar_pincode':        f('aadhaar_pincode', ''),
        'aadhaar_village':        f('aadhaar_village', ''),
        'aadhaar_taluk':          f('aadhaar_taluk', ''),
        'aadhaar_district':       f('aadhaar_district', ''),
        'project_code':           f('project_code', ''),
        'inverter_capacity_kw':   f('inverter_capacity_kw', ''),
        'panel_capacity_kw':      f('panel_capacity_kw', ''),
        'structure_capacity_kw':  f('structure_capacity_kw', ''),
        'project_type':           f('project_type', 'Cash'),
        'work_category':          f('work_category', 'Installation'),
        'project_subtype':        f('project_subtype', 'DCR'),
        'roof_type':              f('roof_type', ''),
        'roof_type_other':        f('roof_type_other', ''),
        'inverter_type':          f('inverter_type', ''),
        'total_amount':           f('total_amount', ''),
        'coordinator_id':         f('coordinator_id', ''),
        'coordinator_name_other': f('coordinator_name_other', ''),
        'sub_co':                 f('sub_co', ''),
        'doc_staff_id':           f('doc_staff_id', ''),
        'notes':                  f('notes', ''),
        'panel_brand':    f('panel_brand', ''),
        'inverter_brand': f('inverter_brand', ''),
    }
# ─────────────────────────────────────────────────────────────────────────────
# MODELS
# ─────────────────────────────────────────────────────────────────────────────

class User(UserMixin, db.Model):
    __tablename__ = 'users'
    id         = db.Column(db.Integer, primary_key=True)
    username   = db.Column(db.String(80),  unique=True, nullable=False)
    email      = db.Column(db.String(120), nullable=False)
    phone=db.Column(db.String(20),unique=True,nullable=False)
    password   = db.Column(db.String(512), nullable=False)   
    full_name  = db.Column(db.String(120), nullable=False)
    role = db.Column(db.Enum('admin','coordinator','documents','payments','onsite','service','office','documents_k','stocks','director','finance','accounts'), nullable=False)
    is_active  = db.Column(db.Boolean, default=True)
    is_deleted  = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    status     = db.Column(db.String(20), nullable=False, default='active')
    # Login-attempt tracking persisted to DB (supplements in-memory cache)
    failed_logins   = db.Column(db.Integer, default=0)
    locked_until    = db.Column(db.DateTime, nullable=True)
    photo                 = db.Column(db.String(255), nullable=True)
    designation           = db.Column(db.String(80),  nullable=True)
    joined_on             = db.Column(db.Date, nullable=True)
    must_change_password  = db.Column(db.Boolean, default=False, nullable=False)

    def set_password(self, raw: str):
        self.password = generate_password_hash(raw, method='scrypt')

    def check_password(self, raw: str) -> bool:
        return check_password_hash(self.password, raw)

    def is_locked(self) -> bool:
        if self.locked_until and datetime.utcnow() < self.locked_until:
            return True
        return False

    def record_failed_login(self):
        self.failed_logins = (self.failed_logins or 0) + 1
        if self.failed_logins >= MAX_LOGIN_ATTEMPTS:
            self.locked_until = datetime.utcnow() + timedelta(minutes=LOCKOUT_MINUTES)

    def reset_login_attempts(self):
        self.failed_logins = 0
        self.locked_until  = None
PASSWORD_CHANGE_EXEMPT = {'change_password', 'logout', 'static', 'service_worker'}


@app.before_request
def enforce_account_state():
    if not current_user.is_authenticated:
        return None

    # Deactivated / deleted after login → end the session immediately
    if current_user.is_deleted or not current_user.is_active or current_user.status != 'active':
        logout_user()
        session.clear()
        flash('Your account is no longer active. Contact admin.', 'danger')
        return redirect(url_for('login'))

    # Forced password change — applies to already logged-in sessions too
    if current_user.must_change_password:
        if request.endpoint in PASSWORD_CHANGE_EXEMPT or request.endpoint is None:
            return None
        if request.path.startswith('/api/'):
            return jsonify({'error': 'password_change_required'}), 403
        flash('Please change your password to continue.', 'warning')
        return redirect(url_for('change_password'))
    return None

class Customer(db.Model):
    __tablename__ = 'customers'
    id         = db.Column(db.Integer, primary_key=True)
    name       = db.Column(db.String(120), nullable=False)
    phone      = db.Column(db.String(20))
    alt_phone  = db.Column(db.String(20))
    email      = db.Column(db.String(120))
    house_name = db.Column(db.String(120))
    place      = db.Column(db.String(120))
    post       = db.Column(db.String(120))
    pincode    = db.Column(db.String(10))
    village    = db.Column(db.String(120))
    district   = db.Column(db.String(80))
    taluk      = db.Column(db.String(120))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    projects   = db.relationship('Project', backref='customer', lazy=True)
    sub_co=db.Column(db.String(120), nullable=True)
    # ── Aadhaar address — separate from communication address above ────────
    aadhaar_same       = db.Column(db.Boolean, default=True, nullable=False)
    aadhaar_house_name = db.Column(db.String(120), nullable=True)
    aadhaar_place      = db.Column(db.String(120), nullable=True)
    aadhaar_post       = db.Column(db.String(120), nullable=True)
    aadhaar_pincode    = db.Column(db.String(10),  nullable=True)
    aadhaar_village    = db.Column(db.String(120), nullable=True)
    aadhaar_taluk      = db.Column(db.String(120), nullable=True)
    aadhaar_district   = db.Column(db.String(80),  nullable=True)

    @property
    def full_address(self):
        parts = [self.house_name, self.place, self.post, self.village, self.district, self.pincode]
        return ', '.join(p for p in parts if p) or None

class Project(db.Model):
    __tablename__ = 'projects'
    id               = db.Column(db.Integer, primary_key=True)
    project_code     = db.Column(db.String(20), unique=True, nullable=False)
    customer_id      = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False)
    inverter_capacity_kw = db.Column(db.Float, nullable=False)
    panel_capacity_kw    = db.Column(db.Float, nullable=False)
    structure_capacity_kw = db.Column(db.Float, nullable=True)
    transformer_capacity_kw = db.Column(db.Float, nullable=True)
    project_type     = db.Column(db.Enum('Loan', 'Cash'), nullable=False)
    status           = db.Column(db.Enum('Lead','Created','InProgress','Completed','Delayed','Pending','Closed','OnHold','Cancelled'), default='Lead')
    stage            = db.Column(db.String(100), default='Lead')
    total_amount     = db.Column(db.Numeric(12, 2), default=0)
    collected_amount = db.Column(db.Numeric(12, 2), default=0)
    coordinator_id   = db.Column(db.Integer, db.ForeignKey('users.id'))
    doc_staff_id     = db.Column(db.Integer, db.ForeignKey('users.id'))
    notes            = db.Column(db.Text)
    created_at       = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at       = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    staged_changed_at = db.Column(db.DateTime, default=datetime.utcnow)
    project_subtype  = db.Column(db.Enum('DCR','Non-DCR'), nullable=True)
    coordinator      = db.relationship('User', foreign_keys=[coordinator_id], backref='coordinated_projects')
    doc_staff        = db.relationship('User', foreign_keys=[doc_staff_id],   backref='doc_projects')
    payments         = db.relationship('Payment',          backref='project', lazy=True)
    documents        = db.relationship('Document',         backref='project', lazy=True)
    logs             = db.relationship('ProjectLog',       backref='project', lazy=True)
    materials        = db.relationship('Material',         backref='project', lazy=True)
    assignments      = db.relationship('WorkerAssignment', backref='project', lazy=True)
    loan_subtype     = db.Column(db.Enum('Assisted','Self'), nullable=True)
    roof_type=db.Column(db.Enum('Flat','Sheet','Slope','Clay Tile','Tile','Other'),nullable=True)
    roof_type_other=db.Column(db.String(60), nullable=True)
    inverter_type = db.Column(db.Enum('Ongrid','Offgrid','Hybrid','Micro Inverter'), nullable=True)
    panel_items      = db.relationship('PanelItem', backref='project', lazy=True, cascade='all,delete-orphan')
    extra_materials  = db.relationship('ExtraMaterial', backref='project', lazy=True, cascade='all,delete-orphan')
    coordinator_name = db.Column(db.String(120), nullable=True)
    work_category = db.Column(db.Enum('Installation','Outside'), nullable=False, default='Installation')
    closed_at = db.Column(db.DateTime, nullable=True)
    registration_date = db.Column(db.Date, nullable=True)

    @property
    def onsite_deadline(self):
        if not self.registration_date:
            return None
        return self.registration_date + timedelta(days=ONSITE_DEADLINE_DAYS)

    @property
    def onsite_work_done(self):
        # same definition the onsite board uses for "Completed"
        op = self.onsite_progress
        return bool(op and op.installation_status == 'Completed')

    @property
    def onsite_days_left(self):
        """None if no registration date or site work already done.
        Negative = overdue."""
        dl = self.onsite_deadline
        if not dl or self.onsite_work_done:
            return None
        return (dl - date.today()).days

    # ── Admin-only soft delete — distinct from status='Cancelled' ──────────
    is_deleted      = db.Column(db.Boolean, default=False, nullable=False)
    deleted_at      = db.Column(db.DateTime, nullable=True)
    deleted_by      = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    deleted_reason  = db.Column(db.String(500), nullable=True)
    deleter         = db.relationship('User', foreign_keys=[deleted_by])
    
    @property
    def contract_amount(self):
        return float(self.total_amount or 0)

    @property
    def company_paid_expenses(self):
        return [e for e in self.expenses if e.paid_by == 'Company']

    @property
    def company_expense_total(self):
        return sum(float(e.amount) for e in self.company_paid_expenses)

    @property
    def total_receivable(self):
        return self.contract_amount + self.company_expense_total

    @property
    def recovered_expense_total(self):
        return sum(float(e.amount) for e in self.company_paid_expenses if e.recovered)
    @property
    def total_waived(self):
        return sum(float(w.amount) for w in self.waivers)
    @property
    def pending_amount(self):
        if self.status == 'Cancelled':
            return 0
        sub_customer_share = 0
        if self.subsidy and self.subsidy.customer_share and self.subsidy.status == 'Received':
            sub_customer_share = float(self.subsidy.customer_share)
        return max(0, self.total_receivable - self.effective_collected
               - sub_customer_share - self.total_waived)
    @property
    def adjusted_in_total(self):
        return sum(float(a.amount) for a in self.adjustments_in if a.status == 'Active')

    @property
    def adjusted_out_total(self):
        return sum(float(a.amount) for a in self.adjustments_out if a.status == 'Active')
    @property
    def settled_retained_excess(self):
        total = 0.0
        for exc in self.payment_excesses:
            if exc.status == 'Settled' and exc.action in ('Retained', 'Adjusted'):
                total += float(exc.amount or 0) - float(exc.adjusted_amount or 0)
        be = self.bank_excess
        if be and be.returned and be.action in ('Retained', 'Adjusted'):
            total += float(be.excess_amount or 0) - float(be.adjusted_amount or 0)
        return total

    @property
    def effective_collected(self):
        company_share = 0
        if self.subsidy and self.subsidy.company_share and self.subsidy.status == 'Received':
            company_share = float(self.subsidy.company_share)
        return (float(self.collected_amount or 0) + self.recovered_expense_total
                + company_share + self.settled_retained_excess + self.adjusted_in_total)

    @property
    def payment_pct(self):
        t = self.total_receivable
        if t == 0:
            return 0
        return min(100, int(self.effective_collected / t * 100))

    @property
    def days_open(self):
        if self.status in ('Closed', 'Completed', 'Cancelled'):
            end = (self.updated_at or datetime.utcnow()).date()
        else:
            end = datetime.utcnow().date()
        return (end - self.created_at.date()).days

    @property
    def days_in_stage(self):
        if self.status in ('Closed', 'Completed', 'Cancelled'):
            end = (self.updated_at or datetime.utcnow()).replace(tzinfo=None)
        else:
            end = datetime.now(timezone.utc).replace(tzinfo=None)
        ref = self.staged_changed_at or self.updated_at or self.created_at
        if ref is None:
            return 0
        return (end - ref).days

    @property
    def bank_instalments(self):
        pays = [p for p in self.payments if p.payment_source == 'Bank']
        return {p.instalment: p for p in pays}
    @property
    def active_reminder(self):
        return next((r for r in self.payment_reminders if r.status == 'Pending'), None)
    @property
    def next_bank_instalment(self):
        done = self.bank_instalments
        if 'First' not in done:
            return 'First'
        if 'Second' not in done:
            return 'Second'
        return None
    @property
    def first_payment_received(self):
        if self.project_type != 'Loan':
            return None  # not applicable
        return any(
        p.payment_source == 'Bank' and p.instalment == 'First'
        for p in self.payments
    )
    @property
    def roof_type_display(self):
        if self.roof_type == 'Other':
            return self.roof_type_other or 'Other'
        if self.roof_type == 'Clay Tile':
            return 'Clay Tile (Oodu)'
        return self.roof_type or '—'
    @property
    def payment_cap(self):
        """Max that payments (collected_amount) may cover. Recovered company
        expenses are added separately in effective_collected, so exclude them here."""
        return max(0.0, self.total_receivable
                        - self.recovered_expense_total
                        - self.adjusted_in_total)

    @property
    def gross_received(self):
        return sum(float(p.amount) for p in self.payments)

    @property
    def excess_returned_total(self):
        total = 0.0
        for e in self.payment_excesses:
            if e.status == 'Settled' and e.action == 'Returned':
                total += float(e.amount or 0) - float(e.adjusted_amount or 0)
        be = self.bank_excess
        if be and be.returned and be.action == 'Returned':
            total += float(be.excess_amount or 0) - float(be.adjusted_amount or 0)
        return round(total, 2)
class ConnectionDetails(db.Model):
    __tablename__ = 'connection_details'
    id                       = db.Column(db.Integer, primary_key=True)
    project_id               = db.Column(db.Integer, db.ForeignKey('projects.id'), unique=True, nullable=False)
    connection_type          = db.Column(db.Enum('Single Phase', 'Three Phase'), nullable=True)
    category          = db.Column(db.Enum('Residential', 'Commercial'), nullable=True)
    consumer_number = db.Column(db.String(50),nullable=True)
    kseb_section = db.Column(db.String(100), nullable=True)
    ownership_change_needed  = db.Column(db.Boolean, default=False)
    ownership_change_status  = db.Column(db.Enum('Not Required', 'Pending', 'InProgress', 'Completed'), default='Not Required')
    load_clearance_needed    = db.Column(db.Boolean, default=False)
    load_clearance_status    = db.Column(db.Enum('Not Required', 'Pending', 'InProgress', 'Completed'), default='Not Required')
    notes                    = db.Column(db.Text, nullable=True)
    updated_at               = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by               = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    project                  = db.relationship('Project', backref=db.backref('connection_details', uselist=False))
    updater                  = db.relationship('User', foreign_keys=[updated_by])
class LoanDetail(db.Model):
    __tablename__ = 'loan_details'
    id          = db.Column(db.Integer, primary_key=True)
    project_id  = db.Column(db.Integer, db.ForeignKey('projects.id'), unique=True, nullable=False)
    bank_name   = db.Column(db.String(120), nullable=True)
    loan_amount = db.Column(db.Numeric(12, 2), nullable=True)
    notes       = db.Column(db.String(300), nullable=True)
    updated_at  = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by  = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    project     = db.relationship('Project', backref=db.backref('loan_detail', uselist=False))
    updater     = db.relationship('User', foreign_keys=[updated_by])
class Document(db.Model):
    __tablename__ = 'documents'
    id            = db.Column(db.Integer, primary_key=True)
    project_id    = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    doc_type      = db.Column(db.String(80), nullable=False)
    status        = db.Column(db.Enum('Pending','Received','Sent','Completed'), default='Pending')
    received_date = db.Column(db.Date)
    notes         = db.Column(db.Text)
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)


class Payment(db.Model):
    __tablename__ = 'payments'
    id            = db.Column(db.Integer, primary_key=True)
    project_id    = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    amount        = db.Column(db.Numeric(12, 2), nullable=False)
    payment_type  = db.Column(db.Enum('Cash','Bank','Cheque','Online'), nullable=False)
    payment_source = db.Column(db.Enum('Customer','Bank'), nullable=False, default='Customer')
    instalment    = db.Column(db.Enum('Full','First','Second'), nullable=True)
    payment_date  = db.Column(db.Date, nullable=False)
    reference_no  = db.Column(db.String(80))
    received_by   = db.Column(db.Integer, db.ForeignKey('users.id'))
    notes         = db.Column(db.Text)
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)
class CompanyBankAdvance(db.Model):
    __tablename__ = 'company_bank_advances'
    id             = db.Column(db.Integer, primary_key=True)
    project_id     = db.Column(db.Integer, db.ForeignKey('projects.id'), unique=True, nullable=False)
    amount         = db.Column(db.Numeric(12, 2), nullable=False)
    paid_date      = db.Column(db.Date, nullable=True)
    notes          = db.Column(db.String(300), nullable=True)
    recovered      = db.Column(db.Boolean, default=False)
    recovery_date  = db.Column(db.Date, nullable=True)
    recovery_method = db.Column(db.String(50), nullable=True)
    recovery_reference = db.Column(db.String(100), nullable=True)
    recovery_notes = db.Column(db.String(300), nullable=True)
    recorded_by    = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at     = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at     = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    project        = db.relationship('Project', backref=db.backref('bank_advance', uselist=False))
    recorder       = db.relationship('User', foreign_keys=[recorded_by])
class BankExcessReturn(db.Model):
    __tablename__ = 'bank_excess_returns'
    id               = db.Column(db.Integer, primary_key=True)
    project_id       = db.Column(db.Integer, db.ForeignKey('projects.id'), unique=True, nullable=False)
    excess_amount    = db.Column(db.Numeric(12, 2), nullable=False)
    received_date    = db.Column(db.Date, nullable=True)
    notes            = db.Column(db.String(300), nullable=True)
    returned         = db.Column(db.Boolean, default=False)     # kept for backward compat — True once settled
    action           = db.Column(db.Enum('Returned','Retained','Adjusted'), nullable=True)   # NEW
    returned_to      = db.Column(db.Enum('Customer','Bank'), nullable=True)                  # NEW
    returned_date    = db.Column(db.Date, nullable=True)
    returned_method  = db.Column(db.String(50), nullable=True)
    returned_reference = db.Column(db.String(100), nullable=True)
    returned_notes   = db.Column(db.String(300), nullable=True)
    recorded_by      = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at       = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at       = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    project          = db.relationship('Project', backref=db.backref('bank_excess', uselist=False))
    recorder         = db.relationship('User', foreign_keys=[recorded_by])
    adjusted_amount  = db.Column(db.Numeric(12, 2), nullable=False, default=0)

    @property
    def remaining(self):
        return round(float(self.excess_amount or 0) - float(self.adjusted_amount or 0), 2)
    @property
    def action_label(self):
        return {
            'Returned': f'Returned to {self.returned_to}' if self.returned_to else 'Returned to Bank',
            'Retained': 'Retained as company income',
            'Adjusted': 'Adjusted against other dues',
        }.get(self.action, 'Returned')
class PaymentWaiver(db.Model):
    __tablename__ = 'payment_waivers'
    id           = db.Column(db.Integer, primary_key=True)
    project_id   = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    amount       = db.Column(db.Numeric(12, 2), nullable=False)
    reason       = db.Column(db.String(500), nullable=False)
    waived_date  = db.Column(db.Date, default=date.today)
    waived_by    = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)

    project = db.relationship('Project', backref='waivers')
    waiver  = db.relationship('User', foreign_keys=[waived_by])
class PaymentReminder(db.Model):
    __tablename__ = 'payment_reminders'
    id            = db.Column(db.Integer, primary_key=True)
    project_id    = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    promised_date = db.Column(db.Date, nullable=False)
    amount        = db.Column(db.Numeric(12, 2), nullable=True)
    notes         = db.Column(db.String(300), nullable=True)
    status        = db.Column(db.Enum('Pending', 'Done', 'Missed', 'Cancelled'),
                               default='Pending', nullable=False)
    created_by    = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)
    resolved_at   = db.Column(db.DateTime, nullable=True)
    resolved_by   = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)

    project  = db.relationship('Project', backref='payment_reminders')
    creator  = db.relationship('User', foreign_keys=[created_by])
    resolver = db.relationship('User', foreign_keys=[resolved_by])
class PaymentExcess(db.Model):
    __tablename__ = 'payment_excess'
    id                   = db.Column(db.Integer, primary_key=True)
    project_id           = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    amount               = db.Column(db.Numeric(12, 2), nullable=False)
    source               = db.Column(db.Enum('Customer','Bank'), nullable=False, default='Customer')
    detected_date        = db.Column(db.Date, default=date.today)
    notes                = db.Column(db.String(300), nullable=True)
    status               = db.Column(db.Enum('Pending','Settled'), default='Pending')
    action               = db.Column(db.Enum('Returned','Retained','Adjusted'), nullable=True)
    returned_to          = db.Column(db.Enum('Customer','Bank'), nullable=True)
    settlement_method    = db.Column(db.String(50), nullable=True)
    settlement_date      = db.Column(db.Date, nullable=True)
    settlement_reference = db.Column(db.String(100), nullable=True)
    settlement_notes     = db.Column(db.String(300), nullable=True)
    recorded_by          = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    settled_by           = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at           = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at           = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    project               = db.relationship('Project', backref='payment_excesses')
    recorder              = db.relationship('User', foreign_keys=[recorded_by])
    settler                = db.relationship('User', foreign_keys=[settled_by])
    adjusted_amount      = db.Column(db.Numeric(12, 2), nullable=False, default=0)

    @property
    def remaining(self):
        return round(float(self.amount or 0) - float(self.adjusted_amount or 0), 2)
    @property
    def action_label(self):
        return {
            'Returned': f'Returned to {self.returned_to}' if self.returned_to else 'Returned',
            'Retained': 'Retained as company income',
            'Adjusted': 'Adjusted against other dues',
        }.get(self.action, '—')
class PaymentAdjustment(db.Model):
    """Ledger entry: excess held for one customer applied to another project's dues."""
    __tablename__ = 'payment_adjustments'
    id              = db.Column(db.Integer, primary_key=True)
    excess_id       = db.Column(db.Integer, db.ForeignKey('payment_excess.id'), nullable=True)
    bank_excess_id  = db.Column(db.Integer, db.ForeignKey('bank_excess_returns.id'), nullable=True)
    from_project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False, index=True)
    to_project_id   = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False, index=True)
    amount          = db.Column(db.Numeric(12, 2), nullable=False)
    adjust_date     = db.Column(db.Date, nullable=False, default=date.today)
    notes           = db.Column(db.String(300), nullable=True)
    status          = db.Column(db.Enum('Active', 'Reversed'), nullable=False, default='Active')
    created_by      = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at      = db.Column(db.DateTime, default=datetime.utcnow)
    reversed_by     = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    reversed_at     = db.Column(db.DateTime, nullable=True)
    reverse_reason  = db.Column(db.String(300), nullable=True)

    excess       = db.relationship('PaymentExcess', backref='adjustments')
    bank_excess  = db.relationship('BankExcessReturn', backref='adjustments')
    from_project = db.relationship('Project', foreign_keys=[from_project_id], backref='adjustments_out')
    to_project   = db.relationship('Project', foreign_keys=[to_project_id],   backref='adjustments_in')
    creator      = db.relationship('User', foreign_keys=[created_by])
    reverser     = db.relationship('User', foreign_keys=[reversed_by])
class DayBookEntry(db.Model):
    __tablename__ = 'daybook_entries'
    id          = db.Column(db.Integer, primary_key=True)
    entry_date  = db.Column(db.Date, nullable=False, index=True)
    particulars = db.Column(db.String(255), nullable=False)
    vch_type    = db.Column(db.String(50), nullable=True)
    vch_no      = db.Column(db.String(50), nullable=True)
    debit       = db.Column(db.Numeric(14, 2), default=0)
    credit      = db.Column(db.Numeric(14, 2), default=0)
    inwards_qty  = db.Column(db.String(50), nullable=True)   # 2nd "Debit Amount" column (Inwards Qty)
    outwards_qty = db.Column(db.String(50), nullable=True)   # 2nd "Credit Amount" column (Outwards Qty), e.g. "354.00 Cr"
    source      = db.Column(db.String(20), default='Manual')  # Upload / Manual
    created_by  = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    updated_by  = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at  = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at  = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    creator     = db.relationship('User', foreign_keys=[created_by])
    updater     = db.relationship('User', foreign_keys=[updated_by])
class DayBookPhoto(db.Model):
    __tablename__ = 'daybook_photos'
    id            = db.Column(db.Integer, primary_key=True)
    entry_date    = db.Column(db.Date, nullable=False, index=True)
    photo_path    = db.Column(db.String(255), nullable=False)
    original_name = db.Column(db.String(200), nullable=True)
    caption       = db.Column(db.String(200), nullable=True)
    uploaded_by   = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    uploaded_at   = db.Column(db.DateTime, default=datetime.utcnow)
    uploader      = db.relationship('User', foreign_keys=[uploaded_by])
class Worker(db.Model):
    __tablename__ = 'workers'
    id           = db.Column(db.Integer, primary_key=True)
    name         = db.Column(db.String(100), nullable=False)
    phone        = db.Column(db.String(20))
    skill        = db.Column(db.String(80))
    rate_per_day = db.Column(db.Numeric(8, 2), default=0)
    is_active    = db.Column(db.Boolean, default=True)
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)
    assignments  = db.relationship('WorkerAssignment', backref='worker', lazy=True)
    weekly_payments = db.relationship('WorkerWeeklyPayment', back_populates='worker',
                                      order_by='WorkerWeeklyPayment.week_start.desc()')


weekly_pay_project = db.Table(
    'weekly_pay_project',
    db.Column('payment_id', db.Integer, db.ForeignKey('worker_weekly_payment.id'), primary_key=True),
    db.Column('project_id', db.Integer, db.ForeignKey('projects.id'), primary_key=True),
)


class WorkerAssignment(db.Model):
    __tablename__ = 'worker_assignments'
    id          = db.Column(db.Integer, primary_key=True)
    project_id  = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    worker_id   = db.Column(db.Integer, db.ForeignKey('workers.id'),  nullable=False)
    start_date  = db.Column(db.Date)
    end_date    = db.Column(db.Date)
    days_worked = db.Column(db.Integer, default=0)
    work_phase  = db.Column(db.Enum('Structure','Electrical/Installation','Full Work'), default='Structure')
    status      = db.Column(db.Enum('Assigned','Active','Completed','Paid'), default='Assigned')
    created_at  = db.Column(db.DateTime, default=datetime.utcnow)


class WorkerWeeklyPayment(db.Model):
    __tablename__ = 'worker_weekly_payment'
    __table_args__ = (
        db.UniqueConstraint('worker_id', 'week_start', name='uq_worker_week'),
    )
    id           = db.Column(db.Integer, primary_key=True)
    worker_id    = db.Column(db.Integer, db.ForeignKey('workers.id'), nullable=False)
    week_start   = db.Column(db.Date, nullable=False)
    week_end     = db.Column(db.Date, nullable=False)
    days_worked  = db.Column(db.Numeric(4, 1), nullable=False)
    rate_per_day = db.Column(db.Numeric(10, 2), nullable=False)
    amount       = db.Column(db.Numeric(10, 2), nullable=False)
    paid_date    = db.Column(db.Date, nullable=False)
    payer_id     = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    notes        = db.Column(db.String(300), nullable=True)
    projects     = db.relationship('Project', secondary='weekly_pay_project', lazy='select')
    worker       = db.relationship('Worker', back_populates='weekly_payments')
    payer        = db.relationship('User', foreign_keys=[payer_id])


class KSEBTask(db.Model):
    __tablename__ = 'kseb_tasks'
    id              = db.Column(db.Integer, primary_key=True)
    project_id      = db.Column(db.Integer, db.ForeignKey('projects.id'), unique=True, nullable=False)
    stamp_paper     = db.Column(db.Enum('Pending','Requested','Received'), default='Pending')
    b_class_licence = db.Column(db.Enum('Pending','Requested','Received'), default='Pending')
    file_sent       = db.Column(db.Boolean, default=False)
    file_sent_date  = db.Column(db.Date)
    inspection_date = db.Column(db.Date)
    inspection_done = db.Column(db.Boolean, default=False)
    cd_payment_done = db.Column(db.Boolean, default=False)
    cd_payment_date = db.Column(db.Date)
    connection_date = db.Column(db.Date)
    connection_done = db.Column(db.Boolean, default=False)
    meter_available = db.Column(db.Boolean, default=True)
    ae_completed    = db.Column(db.Boolean, default=False)
    notes           = db.Column(db.Text)
    updated_at      = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    project         = db.relationship('Project', backref=db.backref('kseb_task', uselist=False))


class Subsidy(db.Model):
    __tablename__ = 'subsidy'
    id              = db.Column(db.Integer, primary_key=True)
    project_id      = db.Column(db.Integer, db.ForeignKey('projects.id'), unique=True, nullable=False)
    request_date    = db.Column(db.Date)
    expected_amount = db.Column(db.Numeric(10, 2), default=0)
    received_amount = db.Column(db.Numeric(10, 2), default=0)
    customer_share  = db.Column(db.Numeric(10, 2), default=0)
    company_share   = db.Column(db.Numeric(10, 2), default=0)
    status          = db.Column(db.Enum('NotStarted','Processing','Commissioned','Redeemed','Received'), default='NotStarted')
    notes           = db.Column(db.Text)
    updated_at      = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    project         = db.relationship('Project', backref=db.backref('subsidy', uselist=False))


class AppInstallation(db.Model):
    __tablename__ = 'app_installations'
    id             = db.Column(db.Integer, primary_key=True)
    project_id     = db.Column(db.Integer, db.ForeignKey('projects.id'), unique=True, nullable=False)
    scheduled_date = db.Column(db.Date)
    completed_date = db.Column(db.Date)
    installed_by   = db.Column(db.Integer, db.ForeignKey('users.id'))
    assigned_to    = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    assigned_by    = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    status         = db.Column(db.Enum('Pending','Assigned','Scheduled','In Progress','Completed','Not Attended','Rescheduled'), default='Pending')
    not_attended_reason = db.Column(db.Text, nullable=True)
    reschedule_reason   = db.Column(db.Text, nullable=True)
    next_visit_date     = db.Column(db.Date, nullable=True)
    notes          = db.Column(db.Text)
    created_at     = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at     = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    project        = db.relationship('Project', backref=db.backref('app_install', uselist=False))
    technician     = db.relationship('User', foreign_keys=[assigned_to])
    assigner       = db.relationship('User', foreign_keys=[assigned_by])
    installer      = db.relationship('User', foreign_keys=[installed_by])


class InstallationHistory(db.Model):
    __tablename__ = 'installation_history'
    id = db.Column(db.Integer, primary_key=True)
    installation_id = db.Column(db.Integer, db.ForeignKey('app_installations.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    action = db.Column(db.String(100), nullable=False)
    remarks = db.Column(db.Text, nullable=True)
    old_status = db.Column(db.String(50), nullable=True)
    new_status = db.Column(db.String(50), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    installation = db.relationship('AppInstallation', backref=db.backref('history', lazy='dynamic', order_by='InstallationHistory.created_at.desc()'))
    user = db.relationship('User')


class ServiceComplaint(db.Model):
    __tablename__ = 'service_complaints'
    id = db.Column(db.Integer, primary_key=True)  # Internal DB key only; never shown as a complaint number
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    handling_type = db.Column(db.String(20), nullable=False)  # internal / utl
    utl_complaint_id = db.Column(db.String(100), nullable=True)  # UTL-provided external ID only
    complaint_category = db.Column(db.String(100), nullable=True)
    description = db.Column(db.Text, nullable=False)
    priority = db.Column(db.String(20), default='Normal')
    reported_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    assigned_to = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    assigned_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    scheduled_date = db.Column(db.Date, nullable=True)
    attended_date = db.Column(db.Date, nullable=True)
    next_visit_date = db.Column(db.Date, nullable=True)
    resolved_date = db.Column(db.Date, nullable=True)
    status = db.Column(db.String(50), nullable=False, default='Open')
    not_attended_reason = db.Column(db.Text, nullable=True)
    reschedule_reason = db.Column(db.Text, nullable=True)
    resolution_notes = db.Column(db.Text, nullable=True)
    external_registered_date = db.Column(db.Date, nullable=True)
    last_followup_date = db.Column(db.Date, nullable=True)
    followup_notes = db.Column(db.Text, nullable=True)
    resolution_confirmed_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    project = db.relationship('Project', backref='service_complaints')
    reporter = db.relationship('User', foreign_keys=[reported_by])
    technician = db.relationship('User', foreign_keys=[assigned_to])
    assigner = db.relationship('User', foreign_keys=[assigned_by])
    resolver = db.relationship('User', foreign_keys=[resolution_confirmed_by])


class ComplaintHistory(db.Model):
    __tablename__ = 'complaint_history'
    id = db.Column(db.Integer, primary_key=True)
    complaint_id = db.Column(db.Integer, db.ForeignKey('service_complaints.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    action = db.Column(db.String(100), nullable=False)
    remarks = db.Column(db.Text, nullable=True)
    old_status = db.Column(db.String(50), nullable=True)
    new_status = db.Column(db.String(50), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    complaint = db.relationship('ServiceComplaint', backref=db.backref('history', lazy='dynamic', order_by='ComplaintHistory.created_at.desc()'))
    user = db.relationship('User')
class PanelDetails(db.Model):
    __tablename__ = 'panel_details'
    id                      = db.Column(db.Integer, primary_key=True)
    project_id              = db.Column(db.Integer, db.ForeignKey('projects.id'), unique=True, nullable=False)
    panel_brand             = db.Column(db.String(100), nullable=True)
    inverter_brand             = db.Column(db.String(100), nullable=True)
    num_panels              = db.Column(db.Integer,     nullable=True)
    panel_serial_numbers    = db.Column(db.Text,        nullable=True)   # newline-separated
    inverter_serial_number  = db.Column(db.String(100), nullable=True)
    net_meter_serial_number = db.Column(db.String(100), nullable=True)
    energy_meter_serial_number = db.Column(db.String(100), nullable=True)
    app_id                  = db.Column(db.String(100), nullable=True)   
    app_password             = db.Column(db.String(100), nullable=True)
    notes                   = db.Column(db.Text,        nullable=True)
    updated_at              = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by              = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    project                 = db.relationship('Project', backref=db.backref('panel_details', uselist=False))
    updater                 = db.relationship('User', foreign_keys=[updated_by])

class ServiceRecord(db.Model):
   
    __tablename__ = 'service_records'
 
    id              = db.Column(db.Integer, primary_key=True)
    project_id      = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
 
    visit_number    = db.Column(db.Integer, nullable=False)          # 1–5
    scheduled_date  = db.Column(db.Date, nullable=False)
    completed_date  = db.Column(db.Date, nullable=True)
    conducted_by    = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
 
    status          = db.Column(
        db.Enum('Upcoming', 'Due', 'Overdue', 'Completed', 'Skipped'),
        default='Upcoming', nullable=False
    )
 
    # Checklist
    panel_cleaning         = db.Column(db.Boolean, default=False)
    
    notes                  = db.Column(db.Text, nullable=True)
 
    created_at  = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at  = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
 
    project     = db.relationship('Project', backref='service_records')
    technician  = db.relationship('User', foreign_keys=[conducted_by])
    assigned_team_id = db.Column(db.Integer, db.ForeignKey('service_teams.id'), nullable=True, index=True)
    assigned_at      = db.Column(db.DateTime, nullable=True)
    assigned_by      = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    sheet_sent_at    = db.Column(db.DateTime, nullable=True)
    team             = db.relationship('ServiceTeam', foreign_keys=[assigned_team_id])
    dispatch_date    = db.Column(db.Date, nullable=True)   
    @property
    def checklist_pct(self):
        return 100 if self.panel_cleaning else 0
 
    @property
    def is_overdue(self):
        return (
            self.status not in ('Completed', 'Skipped')
            and self.scheduled_date < date.today()
        )
class ServiceTeam(db.Model):
    __tablename__ = 'service_teams'
    id         = db.Column(db.Integer, primary_key=True)
    name       = db.Column(db.String(80), nullable=False)
    is_active  = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
class PreServiceLog(db.Model):
    """A service visit done before the project's schedule exists.
    Applied automatically when create_service_schedule() runs."""
    __tablename__ = 'pre_service_logs'
    id                = db.Column(db.Integer, primary_key=True)
    project_id        = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False, index=True)
    service_date      = db.Column(db.Date, nullable=False)
    panel_cleaning    = db.Column(db.Boolean, default=True)
    notes             = db.Column(db.String(500), nullable=True)
    recorded_by       = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at        = db.Column(db.DateTime, default=datetime.utcnow)
    applied_record_id = db.Column(db.Integer, db.ForeignKey('service_records.id'), nullable=True)
    project  = db.relationship('Project', backref='pre_service_logs')
    recorder = db.relationship('User', foreign_keys=[recorded_by])
class ServiceBlock(db.Model):
    __tablename__ = 'service_blocks'
    id               = db.Column(db.Integer, primary_key=True)
    coordinator_id   = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    coordinator_name = db.Column(db.String(120), nullable=True)
    reason           = db.Column(db.String(300), nullable=False)
    blocked_until    = db.Column(db.Date, nullable=True)
    is_active        = db.Column(db.Boolean, default=True, nullable=False, index=True)
    blocked_by       = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    blocked_at       = db.Column(db.DateTime, default=datetime.utcnow)
    released_by      = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    released_at      = db.Column(db.DateTime, nullable=True)
    release_note     = db.Column(db.String(300), nullable=True)
    coordinator = db.relationship('User', foreign_keys=[coordinator_id])
    blocker     = db.relationship('User', foreign_keys=[blocked_by])

    @property
    def label(self):
        return self.coordinator.full_name if self.coordinator else (self.coordinator_name or '—')


def _active_blocks():
    """Active blocks; one with a past blocked_until counts as released."""
    return (ServiceBlock.query
            .filter(ServiceBlock.is_active == True,
                    db.or_(ServiceBlock.blocked_until.is_(None),
                           ServiceBlock.blocked_until >= date.today()))
            .options(joinedload(ServiceBlock.coordinator)).all())


def _block_for(p, blocks=None):
    """Return the active ServiceBlock covering project p's coordinator, else None."""
    blocks = _active_blocks() if blocks is None else blocks
    for b in blocks:
        if b.coordinator_id:
            if p.coordinator_id == b.coordinator_id:
                return b
        elif (not p.coordinator_id and b.coordinator_name and p.coordinator_name
              and p.coordinator_name.strip().lower() == b.coordinator_name.strip().lower()):
            return b
    return None


def _service_blocked(proj):
    """Advisory only: admins/directors get a heads-up, nobody is stopped."""
    b = _block_for(proj)
    if b and current_user.role in ('admin', 'director'):
        flash(f'Note: service is flagged as blocked for coordinator {b.label} ({b.reason}).', 'warning')
    return False
class SiteVisit(db.Model):
    __tablename__ = 'site_visits'
    id             = db.Column(db.Integer, primary_key=True)
    project_id     = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    scheduled_date = db.Column(db.Date)
    visited_date   = db.Column(db.Date)
    conducted_by   = db.Column(db.Integer, db.ForeignKey('users.id'))
    observations   = db.Column(db.Text)
    status         = db.Column(db.Enum('Scheduled','Completed','Cancelled'), default='Scheduled')
    created_at     = db.Column(db.DateTime, default=datetime.utcnow)
    project        = db.relationship('Project', backref='site_visits')


class ProjectLog(db.Model):
    __tablename__ = 'project_logs'
    id         = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    action     = db.Column(db.String(200), nullable=False)
    old_value  = db.Column(db.String(100))
    new_value  = db.Column(db.String(100))
    done_by    = db.Column(db.Integer, db.ForeignKey('users.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    user       = db.relationship('User', foreign_keys=[done_by])


class Material(db.Model):
    __tablename__ = 'materials'
    id              = db.Column(db.Integer, primary_key=True)
    project_id      = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    item_name       = db.Column(db.String(100), nullable=False)
    quantity        = db.Column(db.Numeric(8, 2))
    unit            = db.Column(db.String(20))
    dispatch_status = db.Column(db.Enum('Pending','Dispatched','Delivered'), default='Pending')
    dispatch_date   = db.Column(db.Date)
    received_date   = db.Column(db.Date)
    notes           = db.Column(db.Text)
    created_at      = db.Column(db.DateTime, default=datetime.utcnow)


class Notification(db.Model):
    __tablename__ = 'notifications'
    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=True)
    message    = db.Column(db.String(255), nullable=False)
    notif_type = db.Column(db.String(80), default='info')
    is_read    = db.Column(db.Boolean, default=False)
    action_url = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    user       = db.relationship('User', foreign_keys=[user_id])
    project    = db.relationship('Project', foreign_keys=[project_id])


class OnsiteProgress(db.Model):
    __tablename__ = 'onsite_progress'
    id                     = db.Column(db.Integer, primary_key=True)
    project_id             = db.Column(db.Integer, db.ForeignKey('projects.id'), unique=True, nullable=False)
    materials_ordered        = db.Column(db.Boolean, default=False)
    materials_ordered_date   = db.Column(db.Date, nullable=True)
    materials_delivered      = db.Column(db.Boolean, default=False)
    materials_delivered_date = db.Column(db.Date, nullable=True)
    structure_work_status  = db.Column(db.Enum('NotStarted','InProgress','Completed'), default='NotStarted')
    structure_start_date   = db.Column(db.Date)
    structure_end_date     = db.Column(db.Date)
    structure_notes        = db.Column(db.Text)
    installation_status    = db.Column(db.Enum('NotStarted','InProgress','Completed'), default='NotStarted')
    installation_start_date = db.Column(db.Date)
    installation_end_date   = db.Column(db.Date)
    installation_notes     = db.Column(db.Text)
    electrical_status      = db.Column(db.Enum('NotStarted','InProgress','Completed'), default='NotStarted')
    electrical_start_date  = db.Column(db.Date)
    electrical_end_date    = db.Column(db.Date)
    electrical_notes       = db.Column(db.Text)
    updated_at             = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    updated_by             = db.Column(db.Integer, db.ForeignKey('users.id'))
    project                = db.relationship('Project', backref=db.backref('onsite_progress', uselist=False))
    important_notes=db.Column(db.Text, nullable=True)


class OnsiteLog(db.Model):
    __tablename__ = 'onsite_logs'
    id         = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    log_date   = db.Column(db.Date, nullable=False, default=date.today)
    work_phase = db.Column(db.Enum('Structure','Full Work','Electrical/Installation'), nullable=False)
    note       = db.Column(db.String(500), nullable=False)
    logged_by  = db.Column(db.Integer, db.ForeignKey('users.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    project    = db.relationship('Project', backref='onsite_logs')
    logger     = db.relationship('User', foreign_keys=[logged_by])


class JobCard(db.Model):
    __tablename__ = 'job_cards'
    id           = db.Column(db.Integer, primary_key=True)
    project_id   = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    worker_id    = db.Column(db.Integer, db.ForeignKey('workers.id'),  nullable=False)
    work_phase   = db.Column(db.Enum('Structure','Electrical/Installation','Full Work'), nullable=False)
    description  = db.Column(db.String(300))
    agreed_amount   = db.Column(db.Numeric(10, 2), nullable=True)
    actual_days     = db.Column(db.Numeric(4, 1),  nullable=True)
    rate_per_day    = db.Column(db.Numeric(10, 2), nullable=True)
    final_amount    = db.Column(db.Numeric(10, 2), nullable=True)
    status = db.Column(db.Enum('Open','Approved','Paid','Voided'), default='Open')
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)
    closed_at    = db.Column(db.DateTime, nullable=True)
    approved_at  = db.Column(db.DateTime, nullable=True)
    approved_by  = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    closed_by    = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    project      = db.relationship('Project', backref='job_cards')
    worker       = db.relationship('Worker',  backref='job_cards')
    approver     = db.relationship('User', foreign_keys=[approved_by])
    closer       = db.relationship('User', foreign_keys=[closed_by])


class WorkerAdvance(db.Model):
    __tablename__ = 'worker_advances'
    id               = db.Column(db.Integer, primary_key=True)
    worker_id        = db.Column(db.Integer, db.ForeignKey('workers.id'), nullable=False)
    project_id       = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=True)
    amount           = db.Column(db.Numeric(10, 2), nullable=False)
    given_date       = db.Column(db.Date, nullable=False)
    given_by         = db.Column(db.Integer, db.ForeignKey('users.id'))
    recovered_amount = db.Column(db.Numeric(10, 2), default=0)
    status           = db.Column(db.Enum('Outstanding','PartiallyRecovered','Cleared'), default='Outstanding')
    notes            = db.Column(db.String(300))
    created_at       = db.Column(db.DateTime, default=datetime.utcnow)
    worker  = db.relationship('Worker',  backref='advances')
    giver   = db.relationship('User',    foreign_keys=[given_by])
    project = db.relationship('Project', backref='worker_advances')


class WorkerLedger(db.Model):
    __tablename__ = 'worker_ledger'
    id             = db.Column(db.Integer, primary_key=True)
    worker_id      = db.Column(db.Integer, db.ForeignKey('workers.id'), nullable=False)
    entry_date     = db.Column(db.Date, nullable=False)
    entry_type     = db.Column(db.Enum('Earning','Advance','Deduction','Settlement','Bonus'), nullable=False)
    amount         = db.Column(db.Numeric(10, 2), nullable=False)
    direction      = db.Column(db.Enum('Credit','Debit'), nullable=False)
    reference_type = db.Column(db.String(40))
    reference_id   = db.Column(db.Integer)
    notes          = db.Column(db.String(300))
    balance_after  = db.Column(db.Numeric(10, 2))
    recorded_by    = db.Column(db.Integer, db.ForeignKey('users.id'))
    created_at     = db.Column(db.DateTime, default=datetime.utcnow)
    worker    = db.relationship('Worker', backref='ledger_entries')
    recorder  = db.relationship('User',   foreign_keys=[recorded_by])


class ProjectExpense(db.Model):
    __tablename__ = 'project_expenses'
    id           = db.Column(db.Integer, primary_key=True)
    project_id   = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    expense_type = db.Column(db.Enum('CD Payment', 'Meter', 'Load', 'Additional'), nullable=False)
    amount       = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    paid_by      = db.Column(db.Enum('Customer', 'Company'), nullable=False, default='Customer')
    paid_date    = db.Column(db.Date, nullable=True)
    recovered    = db.Column(db.Boolean, default=False)
    recovered_date = db.Column(db.Date, nullable=True)
    recovery_method=db.Column(db.String(100),nullable=True)
    recovery_reference=db.Column(db.String(100),nullable=True)
    notes        = db.Column(db.Text, nullable=True)
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at   = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    recorded_by  = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    project  = db.relationship('Project', backref='expenses')
    recorder = db.relationship('User', foreign_keys=[recorded_by])


class DocumentStage(db.Model):
    __tablename__ = 'document_stages'
    id         = db.Column(db.Integer, primary_key=True)
    name       = db.Column(db.String(100), nullable=False)
    condition  = db.Column(db.Enum('always', 'loan', 'loan_self', 'dcr'), nullable=False, default='always')
    docs       = db.Column(db.Text, nullable=False)
    sort_order = db.Column(db.Integer, default=0)
    is_active  = db.Column(db.Boolean, default=True)

    @property
    def doc_list(self):
        return [d.strip() for d in self.docs.split(',') if d.strip()]
class PanelItem(db.Model):
    id         = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    brand      = db.Column(db.String(20))   
    panel_type = db.Column(db.String(20))   
    wattage    = db.Column(db.Integer)
    quantity   = db.Column(db.Integer)

class ExtraMaterial(db.Model):
    id             = db.Column(db.Integer, primary_key=True)
    project_id     = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    description    = db.Column(db.String(200))
    quantity_label = db.Column(db.String(50))
class StockItem(db.Model):
    __tablename__ = 'stock_items'
    id             = db.Column(db.Integer, primary_key=True)
    category       = db.Column(db.String(50), nullable=False)   # Panel, Inverter, Battery, Other, Accessories, Welding...
    brand          = db.Column(db.String(60), nullable=True)    # Waaree, UTL, Microtek, Adani...
    subtype        = db.Column(db.String(40), nullable=True)    # DCR/Non-DCR, Ongrid/Offgrid/Hybrid, Lithium/Lead Acid...
    model_name     = db.Column(db.String(60), nullable=True)    # Gamma 1012, Sigma 5048...
    name           = db.Column(db.String(120), nullable=False)  # ACDB, Earth Rod, Welding Rod...
    unit           = db.Column(db.String(20), default='pcs')
    reorder_level  = db.Column(db.Numeric(10, 2), default=0)
    current_qty    = db.Column(db.Numeric(10, 2), default=0)    # cached — updated on every transaction
    is_active      = db.Column(db.Boolean, default=True)
    created_at     = db.Column(db.DateTime, default=datetime.utcnow)
    created_by     = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    creator        = db.relationship('User', foreign_keys=[created_by])
 
    @property
    def display_name(self):
        parts = [self.brand, self.model_name, self.name]
        return ' — '.join(p for p in parts if p)
 
    @property
    def is_low(self):
        return float(self.current_qty or 0) <= float(self.reorder_level or 0)
class DailyTaskLog(db.Model):
    __tablename__ = 'daily_task_logs'
    id            = db.Column(db.Integer, primary_key=True)
    user_id       = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    task_key      = db.Column(db.String(120), nullable=False)
    task_date     = db.Column(db.Date, nullable=False, default=date.today)
    completed     = db.Column(db.Boolean, default=False)
    completed_at  = db.Column(db.DateTime, nullable=True)
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)
    user          = db.relationship('User', foreign_keys=[user_id])

    __table_args__ = (
        db.UniqueConstraint('user_id', 'task_key', 'task_date', name='uq_user_task_date'),
    )
class DailyTaskSnapshot(db.Model):
    """Freezes each day's computed task list the first time it's fetched,
    so past days can be viewed later without recomputing from (now-changed)
    live project state. Written lazily by api_daily_tasks / api_all_doc_tasks
    on first call for a given user+date — no cron job needed."""
    __tablename__ = 'daily_task_snapshots'
    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    task_date  = db.Column(db.Date, nullable=False, default=date.today)
    task_key   = db.Column(db.String(120), nullable=False)
    task_type  = db.Column(db.String(40), nullable=False)
    label      = db.Column(db.String(80))
    title      = db.Column(db.String(300))
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=True)
    urgency    = db.Column(db.String(20))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    user       = db.relationship('User', foreign_keys=[user_id])
    project    = db.relationship('Project', foreign_keys=[project_id])

    __table_args__ = (
        db.UniqueConstraint('user_id', 'task_date', 'task_key', name='uq_user_date_task'),
    )
class StockTransaction(db.Model):
    __tablename__ = 'stock_transactions'
    id             = db.Column(db.Integer, primary_key=True)
    stock_item_id  = db.Column(db.Integer, db.ForeignKey('stock_items.id'), nullable=False)
    txn_type       = db.Column(db.Enum('In', 'Out', 'Adjustment'), nullable=False)
    quantity       = db.Column(db.Numeric(10, 2), nullable=False)   # always positive; sign implied by txn_type
    source         = db.Column(db.String(30), default='Manual')      # Manual, PanelItem, ExtraMaterial, Material
    sale_type      = db.Column(db.Enum('B2B', 'B2C'), nullable=True)    
    project_id     = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=True)
    reference_id   = db.Column(db.Integer, nullable=True)           # id of the linked PanelItem/ExtraMaterial/Material row
    notes          = db.Column(db.String(300), nullable=True)
    balance_after  = db.Column(db.Numeric(10, 2), nullable=False)
    recorded_by    = db.Column(db.Integer, db.ForeignKey('users.id'))
    created_at     = db.Column(db.DateTime, default=datetime.utcnow)
    stock_item     = db.relationship('StockItem', backref='transactions')
    project        = db.relationship('Project', foreign_keys=[project_id])
    recorder       = db.relationship('User', foreign_keys=[recorded_by])
class ProjectGeoTag(db.Model):
    __tablename__ = 'project_geo_tags'
    id           = db.Column(db.Integer, primary_key=True)
    project_id   = db.Column(db.Integer, db.ForeignKey('projects.id'), unique=True, nullable=False)
    photo_path   = db.Column(db.String(255), nullable=True)      # ← Completion / geo-tag photo (AFTER work, onsite team)
    site_photo_path = db.Column(db.String(255), nullable=True)   # ← NEW: Scouting photo (BEFORE work, coordinator/docs)
    site_photo_uploaded_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    site_photo_uploaded_at = db.Column(db.DateTime, nullable=True)
    maps_url     = db.Column(db.String(500), nullable=True)
    latitude     = db.Column(db.Float, nullable=True)
    longitude    = db.Column(db.Float, nullable=True)
    has_gps      = db.Column(db.Boolean, default=False)
    address      = db.Column(db.String(300), nullable=True)
    uploaded_by  = db.Column(db.Integer, db.ForeignKey('users.id'))
    uploaded_at  = db.Column(db.DateTime, default=datetime.utcnow)
    project      = db.relationship('Project', backref=db.backref('geo_tag', uselist=False))
    uploader     = db.relationship('User', foreign_keys=[uploaded_by])
    site_photo_uploader = db.relationship('User', foreign_keys=[site_photo_uploaded_by])
class ProjectSitePhoto(db.Model):
    __tablename__ = 'project_site_photos'
    id          = db.Column(db.Integer, primary_key=True)
    project_id  = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=False)
    photo_path  = db.Column(db.String(255), nullable=False)
    uploaded_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow)
    project     = db.relationship('Project', backref='site_photos')
    uploader    = db.relationship('User', foreign_keys=[uploaded_by])
class WorkOrderFile(db.Model):
    __tablename__ = 'work_order_files'
    id            = db.Column(db.Integer, primary_key=True)
    project_id    = db.Column(db.Integer, db.ForeignKey('projects.id'), unique=True, nullable=False)
    file_path     = db.Column(db.String(255), nullable=False)
    original_name = db.Column(db.String(200), nullable=True)
    mime_type     = db.Column(db.String(50), nullable=False)
    uploaded_by   = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    uploaded_at   = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at    = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    project       = db.relationship('Project', backref=db.backref('work_order', uselist=False))
    uploader      = db.relationship('User', foreign_keys=[uploaded_by])

    @property
    def is_image(self):
        return (self.mime_type or '').startswith('image/')
class GeocodeCache(db.Model):
    __tablename__ = 'geocode_cache'
    id         = db.Column(db.Integer, primary_key=True)
    query_text = db.Column(db.String(200), unique=True, nullable=False)
    latitude   = db.Column(db.Float, nullable=True)
    longitude  = db.Column(db.Float, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
class ProductCategory(db.Model):
    __tablename__ = 'product_categories'
    id         = db.Column(db.Integer, primary_key=True)
    name       = db.Column(db.String(120), unique=True, nullable=False)
    is_active  = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    creator    = db.relationship('User', foreign_keys=[created_by])

    @property
    def replacement_count(self):
        return ProductReplacement.query.filter_by(category_id=self.id).count()

    @property
    def pending_count(self):
        return ProductReplacement.query.filter_by(category_id=self.id, status='Pending').count()

class ProductReplacement(db.Model):
    __tablename__ = 'product_replacements'
    id                = db.Column(db.Integer, primary_key=True)
    category_id       = db.Column(db.Integer, db.ForeignKey('product_categories.id'), nullable=False)
    complaint_id      = db.Column(db.String(60), nullable=False)
    serial_number     = db.Column(db.String(100), nullable=False)   # serial of the faulty/replaced unit
    new_serial_number = db.Column(db.String(100), nullable=True)    # serial of the unit given as replacement
    replacement_date  = db.Column(db.Date, nullable=False, default=date.today)
    purchaser_name    = db.Column(db.String(120), nullable=False)
    purchaser_phone   = db.Column(db.String(20), nullable=True)
    order_id           = db.Column(db.String(20), nullable=True)    # optional free-text order ID
    notes             = db.Column(db.Text, nullable=True)
    status            = db.Column(db.Enum('Pending','Cleared'), nullable=False, default='Pending')  
    cleared_date      = db.Column(db.Date, nullable=True)            
    cleared_by        = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)  
    recorded_by       = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at        = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at        = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    category = db.relationship('ProductCategory',
        backref=db.backref('replacements', lazy=True, order_by='ProductReplacement.replacement_date.desc()'))
    recorder = db.relationship('User', foreign_keys=[recorded_by])
    clearer  = db.relationship('User', foreign_keys=[cleared_by]) 
class PushSubscription(db.Model):
    __tablename__ = 'push_subscriptions'
    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    endpoint   = db.Column(db.String(500), unique=True, nullable=False)
    p256dh     = db.Column(db.String(255), nullable=False)
    auth       = db.Column(db.String(255), nullable=False)
    user_agent = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    user       = db.relationship('User', backref='push_subscriptions') 
commission_project = db.Table(
    'commission_project',
    db.Column('commission_id', db.Integer, db.ForeignKey('coordinator_commissions.id'), primary_key=True),
    db.Column('project_id',    db.Integer, db.ForeignKey('projects.id'), primary_key=True),
)

class CoordinatorCommission(db.Model):
    __tablename__ = 'coordinator_commissions'
    id              = db.Column(db.Integer, primary_key=True)
    coordinator_id  = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    coordinator_name = db.Column(db.String(120), nullable=True)
    amount          = db.Column(db.Numeric(10, 2), nullable=False)
    commission_date = db.Column(db.Date, nullable=False, default=date.today)
    basis           = db.Column(db.Enum('PerProject', 'Bulk', 'Manual'), default='Manual')
    notes           = db.Column(db.String(500), nullable=True)
    status          = db.Column(db.Enum('Pending', 'Paid'), default='Pending', nullable=False)
    paid_date       = db.Column(db.Date, nullable=True)
    paid_method     = db.Column(db.String(50), nullable=True)
    paid_reference  = db.Column(db.String(100), nullable=True)
    created_by      = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    created_at      = db.Column(db.DateTime, default=datetime.utcnow)

    coordinator = db.relationship('User', foreign_keys=[coordinator_id], backref='commissions')
    creator     = db.relationship('User', foreign_keys=[created_by])
    projects    = db.relationship('Project', secondary=commission_project, backref='commissions')
class CoordinatorOpeningBalance(db.Model):
    __tablename__ = 'coordinator_opening_balances'
    id             = db.Column(db.Integer, primary_key=True)
    coordinator_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, unique=True)
    coordinator_name = db.Column(db.String(120), nullable=True)
    as_of_date     = db.Column(db.Date, nullable=False)
    amount         = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    side           = db.Column(db.Enum('Dr', 'Cr'), nullable=False, default='Dr')
    updated_by     = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    updated_at     = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    coordinator    = db.relationship('User', foreign_keys=[coordinator_id])
    updater        = db.relationship('User', foreign_keys=[updated_by])
 
 
class CoordinatorPayment(db.Model):
    __tablename__ = 'coordinator_payments'
    id             = db.Column(db.Integer, primary_key=True)
    coordinator_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)
    coordinator_name = db.Column(db.String(120), nullable=True)
    payment_date   = db.Column(db.Date, nullable=False, default=date.today)
    amount         = db.Column(db.Numeric(12, 2), nullable=False)          # actually paid out
    tds_amount     = db.Column(db.Numeric(12, 2), nullable=False, default=0)  # TDS 194H, also a debit
    method         = db.Column(db.String(50), nullable=True)
    reference_no   = db.Column(db.String(100), nullable=True)
    notes          = db.Column(db.String(300), nullable=True)
    created_by     = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at     = db.Column(db.DateTime, default=datetime.utcnow)
    coordinator    = db.relationship('User', foreign_keys=[coordinator_id])
    creator        = db.relationship('User', foreign_keys=[created_by])
    project_id = db.Column(db.Integer, db.ForeignKey('projects.id'), nullable=True, index=True)
    project    = db.relationship('Project', foreign_keys=[project_id])
 
from sqlalchemy.orm import with_loader_criteria
from sqlalchemy import event
from sqlalchemy.orm import Session as _SASession

@event.listens_for(_SASession, 'do_orm_execute')
def _hide_deleted_projects(execute_state):
    """Global filter: every ORM query touching Project (directly, via a
    join, or via a relationship load) automatically excludes soft-deleted
    projects — dashboards, /projects, /works_status, /service, /onsite,
    reports, notifications, search, everywhere. Pass
    execution_options(include_deleted=True) on a query to see deleted
    rows — used only by the admin Deleted Projects page and the
    delete/restore routes."""
    if not execute_state.is_select:
        return
    if execute_state.execution_options.get('include_deleted', False):
        return
    execute_state.statement = execute_state.statement.options(
        with_loader_criteria(
            Project,
            lambda cls: cls.is_deleted == False,
            include_aliases=True,
        )
    )
@event.listens_for(Project.status, 'set')
def _track_closed_at(target, value, oldvalue, initiator):
    done = ('Closed', 'Completed')
    if value in done and oldvalue not in done:
        target.closed_at = datetime.utcnow()
    elif value not in done and oldvalue in done:
        target.closed_at = None      # reopened
from urllib.parse import urlparse

ALLOWED_MAPS_HOSTS = ('google.com', 'goo.gl', 'maps.app.goo.gl')

def _is_allowed_maps_host(url):
    try:
        host = urlparse(url).netloc.lower()
    except Exception:
        return False
    return any(host == d or host.endswith('.' + d) for d in ALLOWED_MAPS_HOSTS)

def parse_gmaps_coords(url):
    """Extract (lat, lng) from any common Google Maps link format.
    Resolves shortened maps.app.goo.gl / goo.gl links first."""
    if not url:
        return None, None
    url = url.strip()
    if not _is_allowed_maps_host(url):
        return None, None

    # Shortened links need resolving to their real URL before we can regex it
    if 'goo.gl' in url:
        try:
            r = requests.head(url, allow_redirects=True, timeout=5,
                               headers={'User-Agent': 'Mozilla/5.0'})
            url = r.url
        except Exception:
            try:
                r = requests.get(url, allow_redirects=True, timeout=5,
                                  headers={'User-Agent': 'Mozilla/5.0'})
                url = r.url
            except Exception:
                return None, None

    patterns = [
        r'@(-?\d+\.\d+),(-?\d+\.\d+)',            # .../@11.140829,76.032104,15z
        r'[?&]q=(-?\d+\.\d+),(-?\d+\.\d+)',        # ?q=11.140829,76.032104
        r'!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)',         # place URLs with embedded coords
        r'/place/(-?\d+\.\d+),\s*(-?\d+\.\d+)',    # /place/11.14,76.03
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if m:
            lat, lng = float(m.group(1)), float(m.group(2))
            if 6 <= lat <= 36 and 68 <= lng <= 98:   # sanity-check within India
                return round(lat, 6), round(lng, 6)
    return None, None
# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────
# _user_cache={}
from flask import g

@login_manager.user_loader
def load_user(user_id):
    if '_cached_user' not in g:
        g._cached_user = db.session.get(User, int(user_id))
    return g._cached_user
# @app.teardown_request
# def clear_user_cache(exc=None):
#     _user_cache.clear()
AMOUNT_HIDDEN_ROLES = ('documents','director')   

def _role_sees_amounts(role):
    return role not in AMOUNT_HIDDEN_ROLES

def _can_see_amounts():
    return current_user.is_authenticated and _role_sees_amounts(current_user.role)

@app.context_processor
def inject_amount_visibility():
    return dict(can_see_amounts=_can_see_amounts())

_AMOUNT_LOG_RE = re.compile(
    r'₹|payment|excess|written off|write-off|waive|advance|commission|amount|adjust|recover', re.I)

def _redact_logs_for_docs(logs):
    """Activity log for roles that must not see money."""
    out = []
    for l in logs:
        a = l.action or ''
        if a.startswith('Project edited:'):
            # keep the other changes, drop only the "Amount: ₹x → ₹y" part
            parts = [p.strip() for p in a[len('Project edited:'):].split(', ')
                     if not p.strip().startswith('Amount:')]
            out.append(SimpleNamespace(
                action='Project edited: ' + (', '.join(parts) or 'details updated'),
                old_value=l.old_value, new_value=l.new_value,
                created_at=l.created_at, user=l.user))
            continue
        if a.startswith(('Document', 'Batch document', 'Payments team')):
            out.append(l); continue
        if _AMOUNT_LOG_RE.search(a):
            continue
        out.append(l)
    return out

def _hide_amount_notifs(notifs):
    if _can_see_amounts():
        return notifs
    return [n for n in notifs if '₹' not in (n.message or '')]
def roles_required(*roles):
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            if not current_user.is_authenticated or current_user.role not in roles:
                # log_access_denied(request.path, current_user.username)
                flash('Access denied.', 'danger')
                return redirect(url_for('dashboard'))
            return f(*args, **kwargs)
        return wrapper
    return decorator



def log_action(project_id, action, old_val=None, new_val=None):
    cutoff    = datetime.utcnow() - timedelta(seconds=5)
    duplicate = ProjectLog.query.filter_by(
        project_id=project_id,
        action=action,
        old_value=str(old_val) if old_val else None,
        new_value=str(new_val) if new_val else None,
        done_by=current_user.id,
    ).filter(ProjectLog.created_at >= cutoff).first()
    if duplicate:
        return
    entry = ProjectLog(
        project_id=project_id,
        action=action,
        old_value=str(old_val) if old_val else None,
        new_value=str(new_val) if new_val else None,
        done_by=current_user.id,
    )
    db.session.add(entry)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
GEO_UPLOAD_DIR = os.environ.get(
    'GEO_UPLOAD_DIR',
    os.path.join(BASE_DIR, 'private_uploads', 'geo_photos')
)
def _save_extra_site_photo(pid, file, project_code, index):
    if not file or not file.filename:
        return None
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ('.jpg', '.jpeg', '.png'):
        flash(f'Site photo {index} must be JPG or PNG — skipped.', 'warning')
        return None
    os.makedirs(GEO_UPLOAD_DIR, exist_ok=True)
    fname = f'{project_code}_site_extra{index}_{int(datetime.utcnow().timestamp())}{ext}'
    fpath = os.path.join(GEO_UPLOAD_DIR, fname)
    file.save(fpath)
    photo = ProjectSitePhoto(project_id=pid, photo_path=fpath, uploaded_by=current_user.id)
    db.session.add(photo)
    return photo
PROFILE_PHOTO_DIR = os.environ.get(
    'PROFILE_PHOTO_DIR',
    os.path.join(BASE_DIR, 'private_uploads', 'profile_photos')
)
PROFILE_PHOTO_MAX_MB = 2


def _delete_profile_photo(filename):
    if not filename:
        return
    path = os.path.join(PROFILE_PHOTO_DIR, os.path.basename(filename))
    if os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            pass


def save_profile_photo(file_storage, user_id):
    """Validate, square-crop to 256px, save as JPEG. Returns filename or None."""
    if not file_storage or not file_storage.filename:
        return None
    if os.path.splitext(file_storage.filename)[1].lower() not in ('.jpg', '.jpeg', '.png', '.webp'):
        return None
    file_storage.stream.seek(0, os.SEEK_END)
    size = file_storage.stream.tell()
    file_storage.stream.seek(0)
    if size > PROFILE_PHOTO_MAX_MB * 1024 * 1024:
        return None
    try:
        from PIL import Image, ImageOps
        img = Image.open(file_storage.stream)
        img.verify()
        file_storage.stream.seek(0)
        img = Image.open(file_storage.stream)
        img = ImageOps.exif_transpose(img).convert('RGB')
        img = ImageOps.fit(img, (256, 256), Image.LANCZOS)
    except Exception:
        return None
    os.makedirs(PROFILE_PHOTO_DIR, exist_ok=True)
    fname = f'user_{user_id}_{uuid.uuid4().hex[:8]}.jpg'
    img.save(os.path.join(PROFILE_PHOTO_DIR, fname), 'JPEG', quality=85)
    return fname


@app.route('/user_photo/<int:user_id>')
@login_required
def user_photo(user_id):
    u = db.session.get(User, user_id)
    if not u or not u.photo:
        abort(404)
    path = os.path.join(PROFILE_PHOTO_DIR, os.path.basename(u.photo))
    if not os.path.isfile(path):
        abort(404)
    return send_file(path)



PLACEHOLDER_EMAILS = {'poweronplussolarsolutions@gmail.com'}


def _is_placeholder_email(email, role=None):
    e = (email or '').strip().lower()
    if role == 'admin' and e in PLACEHOLDER_EMAILS:
        return False
    return (not e) or e.endswith('@noemail.local') or e in PLACEHOLDER_EMAILS


@app.route('/profile')
@login_required
def profile():
    email = '' if _is_placeholder_email(current_user.email, current_user.role) else current_user.email
    return render_template('profile.html', email_display=email)


@app.route('/profile/photo', methods=['POST'])
@login_required
def profile_photo():
    user = db.session.get(User, current_user.id)

    if request.form.get('remove'):
        _delete_profile_photo(user.photo)
        user.photo = None
        db.session.commit()
        flash('Profile photo removed.', 'success')
        return redirect(url_for('profile'))

    fname = save_profile_photo(request.files.get('photo'), user.id)
    if not fname:
        flash('Could not use that image. Use a JPG, PNG or WEBP under 2 MB.', 'danger')
        return redirect(url_for('profile'))

    _delete_profile_photo(user.photo)
    user.photo = fname
    db.session.commit()
    flash('Profile photo updated.', 'success')
    return redirect(url_for('profile'))


@app.route('/profile/update', methods=['POST'])
@login_required
def profile_update():
    user = db.session.get(User, current_user.id)
    data, err = _parse_user_common(request.form)

    if not err and not data['full_name']:
        err = 'Full name is required.'
    if not err and data['phone'] and User.query.filter(
            User.phone == data['phone'], User.id != user.id).first():
        err = 'Phone number is already registered.'
    if not err and data['raw_email'] and data['raw_email'] not in PLACEHOLDER_EMAILS and User.query.filter(
            db.func.lower(User.email) == data['raw_email'],
            User.id != user.id,
            ~User.email.like('%@noemail.local')).first():
        err = 'Email address is already registered.'

    if err:
        flash(err, 'danger')
        return redirect(url_for('profile'))

    new_email = data['raw_email']
    if user.role != 'admin' and new_email in PLACEHOLDER_EMAILS:
        new_email = ''

    # Role, status, username and joining date stay admin-only.
    user.full_name   = data['full_name']
    user.email       = new_email or f'{user.username}@noemail.local'
    user.phone       = data['phone'] or None
    user.designation = data['designation']
    db.session.commit()
    flash('Profile updated.', 'success')
    return redirect(url_for('profile'))
@app.route('/site_photo/<int:photo_id>')
@login_required
def serve_extra_site_photo(photo_id):
    photo = ProjectSitePhoto.query.get_or_404(photo_id)
    if not os.path.isfile(photo.photo_path):
        abort(404)
    return send_file(photo.photo_path)

@app.route('/service/blocks/new', methods=['POST'])
@login_required
@roles_required('admin', 'director')
def block_service_coordinator():
    back   = request.referrer or url_for('service_management')
    party  = _resolve_party(request.form.get('coordinator_key'))
    reason = _clean(request.form.get('reason', ''), 300)
    until  = _parse_iso_date(request.form.get('blocked_until'))

    if not party:
        flash('Choose a coordinator.', 'danger'); return redirect(back)
    if not reason:
        flash('Please give a reason for the block.', 'danger'); return redirect(back)
    if until and until <= date.today():
        flash('"Block until" must be a future date.', 'danger'); return redirect(back)
    if ServiceBlock.query.filter(ServiceBlock.is_active == True,
                                 _party_clause(ServiceBlock, party)).first():
        flash(f'{party.full_name} is already blocked.', 'warning'); return redirect(back)

    db.session.add(ServiceBlock(**_party_cols(party), reason=reason,
                                blocked_until=until, blocked_by=current_user.id))
    # for u in User.query.filter(User.role.in_(['service', 'admin']), User.is_active == True).all():
        # if u.id != current_user.id:
        #     create_notification(u.id, None,
        #         f'Service blocked for coordinator {party.full_name}: {reason}'
        #         + (f' (until {until.strftime("%d %b %Y")})' if until else ''), 'warning')
    db.session.commit()
    flash(f'Service blocked for {party.full_name}.', 'warning')
    return redirect(back)


@app.route('/service/blocks/<int:bid>/release', methods=['POST'])
@login_required
@roles_required('admin', 'director')
def release_service_block(bid):
    back = request.referrer or url_for('service_management')
    b = ServiceBlock.query.get_or_404(bid)
    if not b.is_active:
        flash('This block is already released.', 'warning'); return redirect(back)

    b.is_active    = False
    b.released_by  = current_user.id
    b.released_at  = datetime.utcnow()
    b.release_note = _clean(request.form.get('release_note', ''), 300) or None

    shifted = 0
    if 'reschedule_overdue' in request.form:
        grace = min(max(request.form.get('grace_days', 14, type=int) or 14, 1), 90)
        new_date = date.today() + timedelta(days=grace)
        party = _Party(b.coordinator_id, b.label)
        projs = Project.query.filter(_party_clause(Project, party),
                                     Project.work_category != 'Outside').all()
        for p in projs:
            nxt = (ServiceRecord.query
                   .filter(ServiceRecord.project_id == p.id,
                           ServiceRecord.status.notin_(['Completed', 'Skipped']))
                   .order_by(ServiceRecord.visit_number).first())
            if nxt and nxt.scheduled_date < date.today():
                old = nxt.scheduled_date
                nxt.scheduled_date = new_date
                nxt.status = 'Upcoming'
                # log_action(p.id, f'Service visit #{nxt.visit_number} rescheduled after block release',
                #            old_val=str(old), new_val=str(new_date))
                db.session.flush()
                _reschedule_future_visits(nxt, new_date)   # keeps 6-month cadence
                shifted += 1

    db.session.commit()
    refresh_service_statuses()
    flash(f'Service block released for {b.label}.'
          + (f' {shifted} overdue visit(s) rescheduled.' if shifted else ''), 'success')
    return redirect(back)
@app.route('/site_photo/<int:photo_id>/delete', methods=['POST'])
@login_required
@roles_required('admin', 'onsite', 'coordinator', 'documents', 'office', 'documents_k', 'director')
def delete_extra_site_photo(photo_id):
    photo = ProjectSitePhoto.query.get_or_404(photo_id)
    pid = photo.project_id
    if os.path.isfile(photo.photo_path):
        try:
            os.remove(photo.photo_path)
        except OSError:
            pass
    db.session.delete(photo)
    log_action(pid, 'Additional site photo removed')
    db.session.commit()
    flash('Photo removed.', 'success')
    return redirect(request.referrer or url_for('project_detail', pid=pid))
@app.route('/projects/<int:pid>/geo_tag', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def upload_geo_tag(pid):
    proj = Project.query.get_or_404(pid)
    file = request.files.get('geo_photo')
    if not file or file.filename == '':
        flash('Please select a photo to upload.', 'danger')
        return redirect(url_for('onsite_progress', pid=pid))

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ('.jpg', '.jpeg', '.png'):
        flash('Please upload a JPG or PNG.', 'danger')
        return redirect(url_for('onsite_progress', pid=pid))

    os.makedirs(GEO_UPLOAD_DIR, exist_ok=True)
    fname = f'{proj.project_code}_{int(datetime.utcnow().timestamp())}{ext}'
    fpath = os.path.join(GEO_UPLOAD_DIR, fname)   # now always absolute
    file.save(fpath)

    tag = proj.geo_tag or ProjectGeoTag(project_id=pid)
    tag.photo_path  = fpath
    tag.uploaded_by = current_user.id
    tag.uploaded_at = datetime.utcnow()
    if not tag.id:
        db.session.add(tag)
    log_action(pid, 'Site photo uploaded', new_val=fname)
    db.session.commit()
    flash('Site photo uploaded.', 'success')
    return redirect(url_for('onsite_progress', pid=pid))

@app.route('/projects/<int:pid>/geo_tag/location', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def save_geo_location(pid):
    proj = Project.query.get_or_404(pid)
    maps_url = _clean(request.form.get('maps_url', ''), 500)

    if not maps_url:
        flash('Please paste a Google Maps link.', 'danger')
        return redirect(url_for('onsite_progress', pid=pid))

    lat, lng = parse_gmaps_coords(maps_url)

    tag = proj.geo_tag or ProjectGeoTag(project_id=pid)
    tag.maps_url    = maps_url
    tag.uploaded_by = current_user.id
    tag.uploaded_at = datetime.utcnow()
    if not tag.id:
        db.session.add(tag)

    if lat is not None:
        tag.latitude, tag.longitude, tag.has_gps = lat, lng, True
        log_action(pid, 'Site location saved from Google Maps link', new_val=f'{lat},{lng}')
        db.session.commit()
        flash(f'Location captured: {lat}, {lng}', 'success')
    else:
        tag.has_gps = False
        db.session.commit()
        log_action(pid, 'Google Maps link saved but coordinates could not be parsed')
        flash('Link saved, but coordinates could not be read from it. Try sharing the location again '
              '(long-press the pin in Google Maps → Share → Copy link), or set a pin manually below.', 'warning')

    return redirect(url_for('onsite_progress', pid=pid))

@app.route('/geo_photo/<int:pid>')
@login_required
def serve_geo_photo(pid):
    tag = ProjectGeoTag.query.filter_by(project_id=pid).first_or_404()
    if not tag.photo_path or not os.path.isfile(tag.photo_path):
        abort(404)
    return send_file(tag.photo_path)

@app.route('/geo_photo/<int:pid>/download')
@login_required
def download_geo_photo(pid):
    tag = ProjectGeoTag.query.filter_by(project_id=pid).first_or_404()
    if not tag.photo_path or not os.path.isfile(tag.photo_path):
        abort(404)
    proj = tag.project
    ext  = os.path.splitext(tag.photo_path)[1]
    return send_file(tag.photo_path, as_attachment=True,
                      download_name=f'{proj.project_code}_site_photo{ext}')
@app.route('/projects/<int:pid>/geo_tag/manual', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def set_geo_tag_manual(pid):
    tag = ProjectGeoTag.query.filter_by(project_id=pid).first()
    if not tag:
        tag = ProjectGeoTag(project_id=pid)
        db.session.add(tag)
    tag.latitude  = _safe_float(request.form.get('latitude'))
    tag.longitude = _safe_float(request.form.get('longitude'))
    tag.has_gps   = True
    tag.uploaded_by = current_user.id
    db.session.commit()
    flash('Location pin updated.', 'success')
    return redirect(url_for('onsite_progress', pid=pid))

from math import radians, cos, sin, asin, sqrt

def haversine_km(lat1, lng1, lat2, lng2):
    lat1, lng1, lat2, lng2 = map(radians, [lat1, lng1, lat2, lng2])
    a = sin((lat2-lat1)/2)**2 + cos(lat1)*cos(lat2)*sin((lng2-lng1)/2)**2
    return 2 * 6371 * asin(sqrt(a))

import requests

def geocode_place(query):
    try:
        r = requests.get('https://nominatim.openstreetmap.org/search',
            params={'q': query, 'format': 'json', 'limit': 1, 'countrycodes': 'in'},
            headers={'User-Agent': 'PowerOnPlusSolar/1.0 (contact@yourcompany.in)'}, timeout=5)
        d = r.json()
        return (float(d[0]['lat']), float(d[0]['lon'])) if d else (None, None)
    except Exception:
        return None, None
@app.route('/geo_photo/<int:pid>/site')
@login_required
def serve_site_photo(pid):
    tag = ProjectGeoTag.query.filter_by(project_id=pid).first_or_404()
    if not tag.site_photo_path or not os.path.isfile(tag.site_photo_path):
        abort(404)
    return send_file(tag.site_photo_path)


@app.route('/geo_photo/<int:pid>/site/download')
@login_required
def download_site_photo(pid):
    tag = ProjectGeoTag.query.filter_by(project_id=pid).first_or_404()
    if not tag.site_photo_path or not os.path.isfile(tag.site_photo_path):
        abort(404)
    proj = tag.project
    ext  = os.path.splitext(tag.site_photo_path)[1]
    return send_file(tag.site_photo_path, as_attachment=True,
                      download_name=f'{proj.project_code}_before_work_site_photo{ext}')
@app.route('/site_photo/<int:photo_id>/download')
@login_required
def download_extra_site_photo(photo_id):
    photo = ProjectSitePhoto.query.get_or_404(photo_id)
    if not os.path.isfile(photo.photo_path):
        abort(404)
    proj = photo.project
    ext = os.path.splitext(photo.photo_path)[1]
    return send_file(photo.photo_path, as_attachment=True,
                      download_name=f'{proj.project_code}_site_extra{ext}')

@app.route('/projects/<int:pid>/geo_tag/delete_site_photo', methods=['POST'])
@login_required
@roles_required('admin', 'onsite', 'coordinator', 'documents', 'office', 'documents_k', 'director')
def delete_site_photo(pid):
    tag = ProjectGeoTag.query.filter_by(project_id=pid).first()
    if tag and tag.site_photo_path:
        if os.path.isfile(tag.site_photo_path):
            try:
                os.remove(tag.site_photo_path)
            except OSError:
                pass
        tag.site_photo_path = None
        log_action(pid, 'Pre-work site photo removed')
        db.session.commit()
        flash('Site photo removed.', 'success')
    else:
        flash('No site photo to remove.', 'warning')
    return redirect(request.referrer or url_for('project_detail', pid=pid))
WORK_ORDER_DIR = os.environ.get(
    'WORK_ORDER_DIR', os.path.join(BASE_DIR, 'private_uploads', 'work_orders'))
WORK_ORDER_TYPES = {'.pdf': 'application/pdf', '.jpg': 'image/jpeg',
                    '.jpeg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp'}
WORK_ORDER_MAX_MB = 10
WO_WRITE_ROLES = ('admin', 'documents', 'documents_k', 'office', 'coordinator', 'director')
WO_VIEW_ROLES  = WO_WRITE_ROLES


def _wo_allowed(proj, write=False):
    roles = WO_WRITE_ROLES if write else WO_VIEW_ROLES
    if current_user.role not in roles:
        return False
    if current_user.role in ('documents', 'documents_k') and proj.doc_staff_id != current_user.id:
        return False
    if current_user.role == 'coordinator' and proj.coordinator_id != current_user.id:
        return False
    return True


def _remove_file(path):
    if path and os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _store_work_order(proj, f):
    """Validate + save a signed work order file and attach it to `proj`.
    Does NOT commit. Returns (ok, error_message, old_file_path_to_delete_after_commit)."""
    if not f or not f.filename:
        return False, 'Please choose a PDF or image file.', None

    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in WORK_ORDER_TYPES:
        return False, 'Only PDF, JPG, PNG or WEBP files are allowed.', None

    f.stream.seek(0, os.SEEK_END)
    size = f.stream.tell()
    f.stream.seek(0)
    if size == 0 or size > WORK_ORDER_MAX_MB * 1024 * 1024:
        return False, f'File must be between 1 byte and {WORK_ORDER_MAX_MB} MB.', None

    if ext == '.pdf':
        ok = f.stream.read(5) == b'%PDF-'
        f.stream.seek(0)
    else:
        try:
            from PIL import Image
            Image.open(f.stream).verify()
            ok = True
        except Exception:
            ok = False
        f.stream.seek(0)
    if not ok:
        return False, 'That file is corrupt or not a real PDF/image.', None

    os.makedirs(WORK_ORDER_DIR, exist_ok=True)
    fpath = os.path.join(WORK_ORDER_DIR, f'{uuid.uuid4().hex}{ext}')
    f.save(fpath)

    wo = proj.work_order
    old_path = wo.file_path if wo else None

    if not wo:
        wo = WorkOrderFile(project_id=proj.id)
        db.session.add(wo)

        # Keep SQLAlchemy's relationship synchronized
        proj.work_order = wo

    wo.file_path     = fpath
    wo.original_name = _clean(os.path.basename(f.filename), 200)
    wo.mime_type     = WORK_ORDER_TYPES[ext]
    wo.uploaded_by   = current_user.id
    wo.uploaded_at   = datetime.utcnow()
    return True, None, old_path


@app.route('/projects/<int:pid>/work_order', methods=['POST'])
@login_required
@limiter.limit('20 per minute')
def upload_work_order(pid):
    proj = Project.query.get_or_404(pid)
    back = url_for('project_detail', pid=pid) + '#work-order'
    if not _wo_allowed(proj, write=True):
        flash('You cannot change the work order for this project.', 'danger')
        return redirect(back)
    if proj.status == 'Cancelled' and current_user.role != 'admin':
        flash('Cancelled projects are locked.', 'danger')
        return redirect(back)

    replacing = proj.work_order is not None
    ok, msg, old_path = _store_work_order(proj, request.files.get('work_order'))
    if not ok:
        flash(msg, 'danger')
        return redirect(back)

    log_action(pid, 'Signed work order replaced' if replacing else 'Signed work order uploaded',
               new_val=proj.work_order.original_name)
    db.session.commit()
    _remove_file(old_path)          # only after the DB commit succeeded
    flash('Signed work order saved.', 'success')
    return redirect(back)


@app.route('/projects/<int:pid>/work_order/file')
@login_required
def serve_work_order(pid):
    proj = Project.query.get_or_404(pid)
    wo = proj.work_order
    if not _wo_allowed(proj) or not wo or not os.path.isfile(wo.file_path):
        abort(404)
    ext = os.path.splitext(wo.file_path)[1]
    return send_file(wo.file_path, mimetype=wo.mime_type,
                     as_attachment=request.args.get('download') == '1',
                     download_name=f'WorkOrder_{proj.project_code}{ext}')


@app.route('/projects/<int:pid>/work_order/delete', methods=['POST'])
@login_required
def delete_work_order(pid):
    proj = Project.query.get_or_404(pid)
    back = url_for('project_detail', pid=pid) + '#work-order'
    if not _wo_allowed(proj, write=True):
        flash('You cannot change the work order for this project.', 'danger')
        return redirect(back)
    wo = proj.work_order
    if not wo:
        flash('No work order to delete.', 'warning')
        return redirect(back)
    path = wo.file_path
    db.session.delete(wo)
    log_action(pid, 'Signed work order deleted')
    db.session.commit()
    _remove_file(path)
    flash('Signed work order deleted.', 'warning')
    return redirect(back)
@app.route('/service_map')
@login_required
@roles_required('admin', 'onsite', 'coordinator', 'director','service')
def service_map():
    q         = _clean(request.args.get('q', ''), 100)
    radius_km = request.args.get('radius', 15, type=int)
    urgency   = request.args.get('urgency', 'all')
    if urgency not in ('all', 'overdue', 'due'):
        urgency = 'all'

    tags = (ProjectGeoTag.query.join(Project)
        .options(joinedload(ProjectGeoTag.project).joinedload(Project.payments),
                 joinedload(ProjectGeoTag.project).joinedload(Project.subsidy),
                 joinedload(ProjectGeoTag.project).joinedload(Project.service_records))
        .filter(ProjectGeoTag.latitude.isnot(None),
                Project.status != 'Cancelled',
                Project.work_category != 'Outside')            
        .all())
    tags = [t for t in tags if t.project.pending_amount <= 0 or t.project.status == 'Closed']
    # blocks = _active_blocks()
    # tags = [t for t in tags if not _block_for(t.project, blocks)]
    def _next_visit_status(proj):
        recs = sorted(proj.service_records, key=lambda r: r.visit_number)
        nxt  = next((r for r in recs if r.status not in ('Completed', 'Skipped')), None)
        return nxt.status if nxt else None

    tag_urgency = {t.id: _next_visit_status(t.project) for t in tags}

    if urgency == 'overdue':
        tags = [t for t in tags if tag_urgency.get(t.id) == 'Overdue']
    elif urgency == 'due':
        tags = [t for t in tags if tag_urgency.get(t.id) in ('Overdue', 'Due')]

    tags_json = [{
        'lat':     t.latitude,
        'lng':     t.longitude,
        'code':    t.project.project_code,
        'name':    t.project.customer.name,
        'url':     url_for('project_detail', pid=t.project_id),
        'urgency': tag_urgency.get(t.id) or 'None',
    } for t in tags]

    center = (None, None)
    nearby = []
    if q:
        center = geocode_place(q + ', Kerala, India')
        if center[0]:
            for t in tags:
                dist = haversine_km(center[0], center[1], t.latitude, t.longitude)
                if dist <= radius_km:
                    nearby.append((t, round(dist, 1)))
            nearby.sort(key=lambda x: x[1])
        else:
            flash(f'Could not locate "{q}".', 'warning')

    return render_template('service_map.html', tags=tags, nearby=nearby,
        tags_json=tags_json, search_q=q, center=center, radius_km=radius_km,
        urgency=urgency, tag_urgency=tag_urgency)
def create_service_schedule(project):
    if project.work_category == 'Outside':          
        return
    if ServiceRecord.query.filter_by(project_id=project.id).first():
        return

    base = date.today()
    for visit_num in range(1, 11):
        sched = _add_months(base, visit_num * 6)
        db.session.add(ServiceRecord(
            project_id     = project.id,
            visit_number   = visit_num,
            scheduled_date = sched,
            status         = 'Upcoming',
        ))
    db.session.flush()                        
    _apply_pre_service_logs(project)
    # notify_onsite_team(project.id,
    #     f'Service schedule created for {project.project_code} — {project.customer.name}. '
    #     f'10 panel-cleaning visits over 5 years starting {base.strftime("%d %b %Y")}.', 'info')
    # log_action(project.id, 'Service schedule created (10 visits x 6 months)', new_val='Upcoming')
@app.route('/service/<int:sid>/edit', methods=['POST'])
@login_required
@roles_required('admin','service')
def edit_service(sid):
    rec = ServiceRecord.query.get_or_404(sid)
    if _service_blocked(rec.project):
        return redirect(request.referrer or url_for('project_service', pid=rec.project_id))
    if rec.status != 'Completed':
        flash('Only completed visits can be edited this way.', 'danger')
        return redirect(request.referrer or url_for('project_service', pid=rec.project_id))

    completed_date_str = request.form.get('completed_date', '')
    new_date = date.fromisoformat(completed_date_str) if completed_date_str else rec.completed_date
    if new_date and new_date > date.today():
        flash('Completion date cannot be in the future.', 'danger')
        return redirect(request.referrer or url_for('project_service', pid=rec.project_id))

    old_date = rec.completed_date
    rec.completed_date = new_date
    rec.panel_cleaning = 'panel_cleaning' in request.form
    rec.notes = _clean(request.form.get('notes', ''), 1000)

    log_action(rec.project_id,
        f'Service visit #{rec.visit_number} edited (completed date {old_date} → {new_date})',
        old_val=str(old_date), new_val=str(new_date))
    db.session.commit()
    flash(f'Service visit #{rec.visit_number} updated.', 'success')
    return redirect(request.referrer or url_for('project_service', pid=rec.project_id))


@app.route('/service/<int:sid>/uncomplete', methods=['POST'])
@login_required
@roles_required('admin','service')
def uncomplete_service(sid):
    rec = ServiceRecord.query.get_or_404(sid)
    if rec.status != 'Completed':
        flash('This visit is not marked complete.', 'warning')
        return redirect(request.referrer or url_for('project_service', pid=rec.project_id))

    old_completed_date = rec.completed_date
    rec.status         = 'Upcoming' if rec.scheduled_date >= date.today() else 'Overdue'
    rec.completed_date = None
    rec.conducted_by   = None
    rec.panel_cleaning = False
    rec.notes          = _clean(request.form.get('reason', ''), 500) or rec.notes

    log_action(rec.project_id,
        f'Service visit #{rec.visit_number} un-marked complete '
        f'(was completed on {old_completed_date}) by {current_user.full_name}',
        old_val='Completed', new_val=rec.status)
    db.session.commit()
    flash(f'Visit #{rec.visit_number} reverted to {rec.status}. '
          f'Note: if completing it had auto-rescheduled later visits, those dates were not reverted.',
          'warning')
    return redirect(request.referrer or url_for('project_service', pid=rec.project_id))
def _add_months(base_date, months):
    year_offset, month_offset = divmod(base_date.month - 1 + months, 12)
    year  = base_date.year + year_offset
    month = month_offset + 1
    last_day = calendar.monthrange(year, month)[1]
    day = min(base_date.day, last_day)
    return base_date.replace(year=year, month=month, day=day)
def _annotate_service_records(records):
    """Attach a `locked` flag and a display `state` to each ServiceRecord,
    based on whether the previous visit is completed. Templates should use
    this instead of recomputing the prev-visit chain themselves — keeping
    that logic in one place avoids the pill/row/body versions drifting."""
    annotated = []
    prev_done = True
    for rec in records:
        locked = not prev_done and rec.status not in ('Completed', 'Skipped')
        if locked:
            state = 'locked'
        elif rec.status == 'Completed':
            state = 'done'
        elif rec.status == 'Overdue':
            state = 'overdue'
        elif rec.status == 'Due':
            state = 'due'
        elif rec.status == 'Skipped':
            state = 'skipped'
        else:
            state = 'upcoming'
        annotated.append({'rec': rec, 'locked': locked, 'state': state})
        prev_done = rec.status == 'Completed'
    return annotated

def _reschedule_future_visits(rec, from_date):
    """After `rec` is completed on `from_date`, push every later, not-yet-completed/
    skipped visit for the same project to a fresh 6-month cadence starting from
    `from_date`, and recompute their status against today's date."""
    today    = date.today()
    due_soon = today + timedelta(days=30)

    future = (ServiceRecord.query
              .filter(ServiceRecord.project_id == rec.project_id,
                      ServiceRecord.visit_number > rec.visit_number,
                      ServiceRecord.status.notin_(['Completed', 'Skipped']))
              .order_by(ServiceRecord.visit_number)
              .all())

    changes = []
    for i, fut in enumerate(future, start=1):
        old_date = fut.scheduled_date
        new_date = _add_months(from_date, i * 6)
        if new_date == old_date:
            continue
        fut.scheduled_date = new_date
        if new_date < today:
            fut.status = 'Overdue'
        elif new_date <= due_soon:
            fut.status = 'Due'
        else:
            fut.status = 'Upcoming'
        changes.append(f'#{fut.visit_number}: {old_date} → {new_date}')

    if changes:
        log_action(rec.project_id,
            f'Service schedule shifted after visit #{rec.visit_number} completion: '
            + '; '.join(changes))
def refresh_service_statuses():
   
    today    = date.today()
    due_soon = today + timedelta(days=30)
 
    pending = ServiceRecord.query.filter(
        ServiceRecord.status.in_(['Upcoming', 'Due'])
    ).all()
 
    changed = False
    for rec in pending:
        if rec.scheduled_date < today:
            if rec.status != 'Overdue':
                rec.status = 'Overdue'
                changed = True
        elif rec.scheduled_date <= due_soon:
            if rec.status != 'Due':
                rec.status = 'Due'
                changed = True
 
    if changed:
        db.session.commit()
def _svc_coord_name(p):
    return p.coordinator.full_name if p.coordinator else (p.coordinator_name or '')


def _matches_coordinator(p, coordinator):
    if not coordinator or coordinator == 'All':
        return True
    if coordinator == '__none__':
        return not _svc_coord_name(p)
    return _svc_coord_name(p) == coordinator


def _get_service_report_records(mode, single_date=None, days=None, coordinator='All'):
    """Returns ServiceRecords for the PDF/Excel report, filtered by mode and
    (optionally) coordinator. Excludes Cancelled/OnHold and Outside-work projects.
    Only the NEXT actionable visit per project is considered."""
    refresh_service_statuses()
    today = date.today()

    base_q = (ServiceRecord.query
         .join(Project)
         .options(joinedload(ServiceRecord.project).joinedload(Project.customer),
                  joinedload(ServiceRecord.project).joinedload(Project.coordinator))
         .filter(Project.status.notin_(['Cancelled', 'OnHold']),
                 Project.work_category != 'Outside'))

    all_records = base_q.order_by(ServiceRecord.project_id, ServiceRecord.visit_number).all()
    # blocks = _active_blocks()
    # all_records = [r for r in all_records if not _block_for(r.project, blocks)]
    if mode == 'all':
        by_project = {}
        for rec in all_records:
            by_project.setdefault(rec.project_id, []).append(rec)

        out = []
        for recs in by_project.values():
            p = recs[0].project
            # same eligibility rule as the Service Management page
            if not (p.pending_amount <= 0 or p.status == 'Closed'):
                continue
            if not _matches_coordinator(p, coordinator):
                continue
            # next pending visit, or the last visit if everything is done
            pick = next((r for r in recs if r.status not in ('Completed', 'Skipped')), recs[-1])
            out.append(pick)

        return sorted(out, key=lambda r: int(r.project.project_code)
                      if str(r.project.project_code).isdigit() else 0)
    next_by_project = {}
    for rec in all_records:
        if rec.project_id in next_by_project:
            continue
        if rec.status not in ('Completed', 'Skipped'):
            next_by_project[rec.project_id] = rec

    next_records = [r for r in next_by_project.values()
                    if _matches_coordinator(r.project, coordinator)]

    if mode == 'overdue':
        records = [r for r in next_records if r.status == 'Overdue']
    elif mode == 'week':
        end = today + timedelta(days=7)
        records = [r for r in next_records if r.scheduled_date <= end]
    elif mode == 'month':
        end = today + timedelta(days=30)
        records = [r for r in next_records if r.scheduled_date <= end]
    elif mode == 'next_days':
        end = today + timedelta(days=days or 30)
        records = [r for r in next_records if r.scheduled_date <= end]
    elif mode == 'date':
        target = single_date or today
        records = [r for r in next_records if r.scheduled_date == target]
    else:
        records = [r for r in next_records if r.status == 'Overdue']

    return sorted(records, key=lambda r: r.scheduled_date)
@app.route('/service/completed_by_date')
@login_required
@roles_required('admin')
def service_completed_by_date():
    date_str  = _clean(request.args.get('date', ''), 10)
    start_str = _clean(request.args.get('start_date', ''), 10)
    end_str   = _clean(request.args.get('end_date', ''), 10)

    target_date = start_date = end_date = None
    try:
        if date_str:
            target_date = date.fromisoformat(date_str)
        if start_str:
            start_date = date.fromisoformat(start_str)
        if end_str:
            end_date = date.fromisoformat(end_str)
    except ValueError:
        flash('Invalid date provided.', 'danger')
        return redirect(url_for('service_completed_by_date'))

    if start_date and end_date and start_date > end_date:
        flash('Start date must be before end date.', 'danger')
        return redirect(url_for('service_completed_by_date'))

    records = []
    searched = bool(target_date or (start_date and end_date))
    if searched:
        records = _completed_visits(target_date or start_date, target_date or end_date)

    return render_template('service_completed_by_date.html',
        records=records, date_str=date_str, start_str=start_str, end_str=end_str,
        searched=searched, today=date.today())
POWERON_LABEL = 'Power On Team'


def _svc_doer(rec):
    """Who did the visit, read from notes. Blank notes = Power On team.
    Grouping is case/space-insensitive, so 'powerstar' and 'PowerStar ' merge."""
    raw = _svc_notes(rec)
    if not raw:
        return POWERON_LABEL.lower(), POWERON_LABEL
    return raw.lower(), raw
from types import SimpleNamespace

POWERON_LABEL = 'Power On Team'
PRE_CLOSURE_TAG = '[Done before payment closure]'   # added by _apply_pre_service_logs


def _svc_notes(rec):
    """Notes without the pre-closure tag, with spaces collapsed."""
    return re.sub(r'\s+', ' ', (rec.notes or '').replace(PRE_CLOSURE_TAG, '')).strip()
def _completed_visits(start, end):
    """Completed visits between start and end (inclusive): scheduled ServiceRecords
    plus pre-closure logs not yet applied to a schedule. Applied logs are already
    ServiceRecords, so nothing is counted twice. Newest first, then MNRE no."""
    rows = (ServiceRecord.query.join(Project)
            .options(joinedload(ServiceRecord.project).joinedload(Project.customer),
                     joinedload(ServiceRecord.project).joinedload(Project.coordinator),
                     joinedload(ServiceRecord.technician))
            .filter(ServiceRecord.status == 'Completed',
                    ServiceRecord.completed_date.isnot(None),
                    ServiceRecord.completed_date >= start,
                    ServiceRecord.completed_date <= end)
            .all())

    logs = (PreServiceLog.query
            .join(Project, PreServiceLog.project_id == Project.id)
            .options(joinedload(PreServiceLog.project).joinedload(Project.customer),
                     joinedload(PreServiceLog.project).joinedload(Project.coordinator),
                     joinedload(PreServiceLog.recorder))
            .filter(PreServiceLog.applied_record_id.is_(None),
                    PreServiceLog.service_date >= start,
                    PreServiceLog.service_date <= end)
            .all())

    rows += [SimpleNamespace(
        id=None, project=l.project, project_id=l.project_id,
        visit_number='Pre-closure', status='Completed', scheduled_date=None,
        completed_date=l.service_date, panel_cleaning=l.panel_cleaning,
        notes=l.notes, technician=l.recorder, assigned_team_id=None,
    ) for l in logs]

    def _code(r):
        c = str(r.project.project_code)
        return int(c) if c.isdigit() else 0

    rows.sort(key=_code)
    rows.sort(key=lambda r: r.completed_date, reverse=True)
    return rows
def build_service_completed_excel(recs, period, team_filter='', output_dir='/tmp'):
    headers = ['#', 'Completed', 'MNRE No.', 'Customer', 'Phone', 'Place', 'Coordinator',
               'Visit #', 'Panel cleaning', 'Recorded by', 'Done by (notes)']
    n = len(headers)

    # group by doer
    groups, labels = {}, {}
    for r in recs:
        key, label = _svc_doer(r)
        groups.setdefault(key, []).append(r)
        labels.setdefault(key, label)

    def _code(r):
        c = str(r.project.project_code)
        return int(c) if c.isdigit() else 0

    # Power On first, then the rest by most visits
    order = sorted(groups, key=lambda k: (k != POWERON_LABEL.lower(), -len(groups[k]), k))

    wb = Workbook()
    used = set()

    def _sheet_name(base):
        base = re.sub(r'[\\/*?:\[\]]', '', base)[:28] or 'Sheet'
        name, i = base, 2
        while name in used:
            name = f'{base[:26]} {i}'; i += 1
        used.add(name)
        return name

    def _titles(ws, subtitle, width):
        _page_setup(ws)
        for i, (txt, bg_c, fg_c, sz, italic) in enumerate([
            ('Power On Plus Solar Solutions', C_HEADER_BG, C_HEADER_FG, 14, False),
            (f'Service Completed — {subtitle}', C_SUBHDR_BG, C_HEADER_FG, 11, False),
            (f'Period: {period} · Generated {date.today().strftime("%d %b %Y")}',
             C_ALT_BG, '444444', 10, True)], 1):
            ws.merge_cells(start_row=i, start_column=1, end_row=i, end_column=width)
            c = ws.cell(i, 1)
            c.value, c.fill = txt, _fill(bg_c)
            c.font = _font(bold=not italic, color=fg_c, size=sz, italic=italic)
            c.alignment = _center()
        ws.row_dimensions[1].height = 28
        ws.row_dimensions[2].height = 22
        ws.row_dimensions[4].height = 8

    def _detail_sheet(ws, subtitle, rows):
        _titles(ws, subtitle, n)
        ws.freeze_panes = 'A6'
        for col, h in enumerate(headers, 1):
            _style_header_cell(ws.cell(5, col), h)
        row = 6
        for i, r in enumerate(rows, 1):
            p = r.project
            bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
            coord = p.coordinator.full_name if p.coordinator else (p.coordinator_name or '—')
            vals = [i, r.completed_date.strftime('%d %b %Y'), p.project_code, p.customer.name,
                    p.customer.phone or '—', p.customer.place or '—', coord,
                    r.visit_number, 'Yes' if r.panel_cleaning else 'No',
                    r.technician.full_name if r.technician else '—',
                    (r.notes or '').strip() or POWERON_LABEL]
            aligns = ['center', 'center', 'center', 'left', 'center', 'left', 'left',
                      'center', 'center', 'left', 'left']
            for col, (v, a) in enumerate(zip(vals, aligns), 1):
                _style_data_cell(ws.cell(row, col), v, bg=bg, align=a)
            ws.row_dimensions[row].height = 18
            row += 1
        if not rows:
            ws.merge_cells(start_row=6, start_column=1, end_row=6, end_column=n)
            _style_data_cell(ws.cell(6, 1), 'No completed visits.', align='center')
        for i, w in enumerate([5, 13, 11, 24, 14, 18, 20, 9, 14, 20, 30], 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.auto_filter.ref = f'A5:{get_column_letter(n)}{max(row - 1, 6)}'

    # Summary
    ws0 = wb.active
    ws0.title = _sheet_name('Summary')
    _titles(ws0, 'Summary by who did the service' + (f' (filter: {team_filter})' if team_filter else ''), 3)
    for col, h in enumerate(['Done by', 'Visits completed', 'With panel cleaning'], 1):
        _style_header_cell(ws0.cell(5, col), h)
    row = 6
    for i, k in enumerate(order):
        rs = groups[k]
        bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        for col, (v, a) in enumerate(zip([labels[k], len(rs), sum(1 for x in rs if x.panel_cleaning)],
                                         ['left', 'center', 'center']), 1):
            _style_data_cell(ws0.cell(row, col), v, bg=bg, align=a)
        row += 1
    _style_data_cell(ws0.cell(row, 1), 'TOTAL', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True)
    _style_data_cell(ws0.cell(row, 2), len(recs), bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
    _style_data_cell(ws0.cell(row, 3), sum(1 for x in recs if x.panel_cleaning),
                     bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
    for i, w in enumerate([40, 18, 20], 1):
        ws0.column_dimensions[get_column_letter(i)].width = w

    # All visits — sorted by doer, then date, then MNRE no.
    all_sorted = [r for k in order
                  for r in sorted(groups[k], key=lambda r: (r.completed_date, _code(r)))]
    _detail_sheet(wb.create_sheet(_sheet_name('All Visits')), 'All visits (grouped by doer)', all_sorted)

    # One sheet per doer
    for k in order:
        rs = sorted(groups[k], key=lambda r: (r.completed_date, _code(r)))
        _detail_sheet(wb.create_sheet(_sheet_name(labels[k])),
                      f'{labels[k]} — {len(rs)} visit(s)', rs)

    fname = f'ServiceCompleted_ByDoer_{date.today().isoformat()}.xlsx'
    path = os.path.join(output_dir, fname)
    wb.save(path)
    return path


@app.route('/service/completed_by_date/excel')
@login_required
@roles_required('admin')
def service_completed_excel():
    back = url_for('service_management')
    d1 = _parse_iso_date(_clean(request.args.get('date', ''), 10))
    start = _parse_iso_date(_clean(request.args.get('start_date', ''), 10))
    end = _parse_iso_date(_clean(request.args.get('end_date', ''), 10))
    team = _clean(request.args.get('team', ''), 100).lower()   # optional: only notes containing this

    if d1:
        start = end = d1
    if not (start and end) or start > end:
        flash('Choose a single date or a valid From/To range.', 'danger')
        return redirect(back)

    recs = _completed_visits(start, end)

    if team:
        if team in ('poweron', 'power on', 'power on team'):
            recs = [r for r in recs if not _svc_notes(r)]
        else:
            recs = [r for r in recs if team in _svc_notes(r).lower()]

    if not recs:
        flash('No completed visits match this selection.', 'warning')
        return redirect(back)

    period = start.strftime('%d %b %Y') if start == end else \
        f'{start.strftime("%d %b %Y")} to {end.strftime("%d %b %Y")}'
    path = build_service_completed_excel(recs, period, team, tempfile.gettempdir())
    return send_file(path, as_attachment=True, download_name=os.path.basename(path),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
@app.route('/projects/<int:pid>/pre_service', methods=['POST'])
@login_required
@roles_required('admin', 'service')
def add_pre_service(pid):
    proj = Project.query.get_or_404(pid)
    if ServiceRecord.query.filter_by(project_id=pid).first():
        flash('Service schedule already exists — complete the visit from Service Management instead.', 'warning')
        return redirect(url_for('project_detail', pid=pid))
    try:
        d = date.fromisoformat(request.form.get('service_date', ''))
    except ValueError:
        flash('Please enter a valid service date.', 'danger')
        return redirect(url_for('project_detail', pid=pid))
    if d > date.today():
        flash('Service date cannot be in the future.', 'danger')
        return redirect(url_for('project_detail', pid=pid))

    db.session.add(PreServiceLog(
        project_id=pid, service_date=d,
        panel_cleaning='panel_cleaning' in request.form,
        notes=_clean(request.form.get('notes', ''), 500) or None,
        recorded_by=current_user.id))
    log_action(pid, f'Service done before payment closure recorded ({d})', new_val='Pending schedule')
    db.session.commit()
    flash('Service recorded. It will be added to the schedule automatically when the project completes.', 'success')
    return redirect(url_for('project_detail', pid=pid))


@app.route('/pre_service/<int:lid>/delete', methods=['POST'])
@login_required
@roles_required('admin', 'service')
def delete_pre_service(lid):
    l = PreServiceLog.query.get_or_404(lid)
    if l.applied_record_id:
        flash('Already applied to the schedule — use Undo complete in Service Management.', 'danger')
        return redirect(url_for('project_detail', pid=l.project_id))
    pid = l.project_id
    db.session.delete(l)
    db.session.commit()
    flash('Entry removed.', 'warning')
    return redirect(url_for('project_detail', pid=pid))
# @app.route('/projects/<int:pid>/rts_feasibility')
# @login_required
# @roles_required('admin', 'documents', 'documents_k', 'office', 'coordinator', 'director')
# def rts_feasibility_form(pid):
#     proj = Project.query.get_or_404(pid)
#     return render_template('rts_feasibility_form.html', proj=proj)
 
 
# @app.route('/projects/<int:pid>/rts_feasibility/generate', methods=['POST'])
# @login_required
# @roles_required('admin', 'documents', 'documents_k', 'office', 'coordinator', 'director')
# def generate_rts_feasibility(pid):
#     proj = Project.query.get_or_404(pid)
 
#     jan_samarth_id  = (proj.customer.name if request.form.get('jan_samarth_same')
#                         else _clean(request.form.get('jan_samarth_id', ''), 60))
#     rts_applied     = _safe_float(request.form.get('rts_capacity_applied_kw'))
#     project_cost    = _safe_float(request.form.get('project_cost'))
#     discom_id       = _clean(request.form.get('discom_id', ''), 60)
#     channel_partner = _clean(request.form.get('channel_partner', ''), 120)
 
#     pdf_path = build_rts_feasibility_pdf(
#         proj, jan_samarth_id, rts_applied, project_cost,
#         discom_id=discom_id, channel_partner=channel_partner,
#         output_dir=tempfile.gettempdir(),
#     )
#     # Move it to a stable, predictable path so the preview page can just
#     # embed it without passing tokens around.
#     final_path = _rts_preview_path(pid)
#     shutil.move(pdf_path, final_path)
 
#     log_action(pid, 'RTS Vendor Feasibility PDF generated')
#     db.session.commit()
#     return redirect(url_for('rts_feasibility_preview', pid=pid))
 
 
# @app.route('/projects/<int:pid>/rts_feasibility/preview')
# @login_required
# @roles_required('admin', 'documents', 'documents_k', 'office', 'coordinator', 'director')
# def rts_feasibility_preview(pid):
#     proj = Project.query.get_or_404(pid)
#     if not os.path.isfile(_rts_preview_path(pid)):
#         flash('Generate the PDF first.', 'warning')
#         return redirect(url_for('rts_feasibility_form', pid=pid))
#     return render_template('rts_feasibility_preview.html', proj=proj)
 
 
# @app.route('/projects/<int:pid>/rts_feasibility/file')
# @login_required
# @roles_required('admin', 'documents', 'documents_k', 'office', 'coordinator', 'director')
# def rts_feasibility_file(pid):
#     proj = Project.query.get_or_404(pid)
#     path = _rts_preview_path(pid)
#     if not os.path.isfile(path):
#         abort(404)
#     as_attachment = request.args.get('download') == '1'
#     return send_file(path, as_attachment=as_attachment,
#                       download_name=f'RTS_Feasibility_{proj.project_code}.pdf',
#                       mimetype='application/pdf')
def build_service_report_pdf(records, mode, output_dir='/tmp', extra_label=''):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm

    mode_labels = {
        'overdue':   'Overdue Service Visits',
        'week':      'Service Visits Due This Week',
        'month':     'Service Visits Due This Month',
        'next_days': 'Upcoming Service Visits',
        'date':      'Service Visits Scheduled On',
        'all': 'All Works in Service',
    }
    title_label = mode_labels.get(mode, 'Service Visits Report')
    if extra_label:
        title_label += f' — {extra_label}'

    fname = f'ServiceReport_{mode}_{date.today().isoformat()}.pdf'
    path  = os.path.join(output_dir, fname)

    doc = SimpleDocTemplate(path, pagesize=landscape(A4),
                             topMargin=15 * mm, bottomMargin=15 * mm,
                             leftMargin=10 * mm, rightMargin=10 * mm)
    styles   = getSampleStyleSheet()
    elements = []

    title_style = styles['Title']
    title_style.textColor = colors.HexColor('#1A3C5E')
    elements.append(Paragraph('Power On Plus Solar Solutions', title_style))

    subtitle_style = styles['Heading2']
    subtitle_style.textColor = colors.HexColor('#2E6DA4')
    elements.append(Paragraph(title_label, subtitle_style))
    elements.append(Paragraph(f'Generated: {date.today().strftime("%d %b %Y")}', styles['Normal']))
    elements.append(Spacer(1, 10))

    cell_style = ParagraphStyle('cell', fontName='Helvetica', fontSize=7.5, leading=9)
    header_style = ParagraphStyle('cellhdr', fontName='Helvetica-Bold', fontSize=7.5,
                                   leading=9, textColor=colors.white)

    # ── Pre-fetch every completed visit (with its completed_date) for the
    #    projects involved, grouped by project — one query, not per-row ──────
    project_ids = list({rec.project_id for rec in records})
    prev_completed_map = {}   # project_id -> [(visit_number, completed_date), ...] 
    if project_ids:
        prior_completed = (ServiceRecord.query
            .filter(ServiceRecord.project_id.in_(project_ids),
                    ServiceRecord.status == 'Completed',
                    ServiceRecord.completed_date.isnot(None))
            .order_by(ServiceRecord.project_id, ServiceRecord.visit_number)
            .all())
        for r in prior_completed:
            prev_completed_map.setdefault(r.project_id, []).append((r.visit_number, r.completed_date))

    def _all_completed_before(project_id, visit_number):
        """All completed-visit dates for this project with a visit_number
        earlier than the one being reported, oldest first."""
        entries = prev_completed_map.get(project_id, [])
        earlier = sorted([d for vn, d in entries if vn < visit_number])
        return earlier

    header_row = ['MNRE No.', 'Customer', 'Place', 'Phone', 'kW', 'Coordinator', 'Visit #', 'Scheduled',
                  'Status', 'Previous Service Completed Dates', 'Project Created']
    data = [[Paragraph(h, header_style) for h in header_row]]

    today = date.today()
    for rec in records:
        proj = rec.project
        coord_name = proj.coordinator.full_name if proj.coordinator else (proj.coordinator_name or '—')
        status_disp = rec.status
        if rec.status not in ('Completed', 'Skipped') and rec.scheduled_date < today:
            status_disp = 'Overdue'

        prev_dates = _all_completed_before(rec.project_id, rec.visit_number)
        prev_disp = ', '.join(d.strftime('%d %b %Y') for d in prev_dates) if prev_dates else '—'

        data.append([
            Paragraph(proj.project_code, cell_style),
            Paragraph(proj.customer.name, cell_style),
            Paragraph(proj.customer.place or '—', cell_style),
            Paragraph(proj.customer.phone or '—', cell_style),
            Paragraph(f'{proj.inverter_capacity_kw:g}' if proj.inverter_capacity_kw is not None else '—', cell_style),
            Paragraph(coord_name, cell_style),
            Paragraph(str(rec.visit_number), cell_style),
            Paragraph(rec.scheduled_date.strftime('%d %b %Y'), cell_style),
            Paragraph(status_disp, cell_style),
            Paragraph(prev_disp, cell_style),
            Paragraph(proj.created_at.strftime('%d %b %Y'), cell_style),
        ])

    if len(data) == 1:
        data.append([Paragraph('No records found for this filter', cell_style)] + [''] * 10)

    table = Table(data, repeatRows=1,
                  colWidths=[16 * mm, 26 * mm, 20 * mm, 20 * mm, 10 * mm, 24 * mm, 10 * mm,
                             18 * mm, 16 * mm, 46 * mm, 18 * mm])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1A3C5E')),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#BFCBD6')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F2F7FB')]),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(table)
    elements.append(Spacer(1, 8))
    elements.append(Paragraph(f'Total: {len(records)} visit(s)', styles['Normal']))
    doc.build(elements)
    return path
def _service_report_params():
    mode     = request.args.get('mode', 'overdue')
    days     = request.args.get('days', type=int)
    date_str = _clean(request.args.get('service_date', ''), 10)
    coordinator = _clean(request.args.get('coordinator', 'All'), 120) or 'All'

    single_date_val = None
    if date_str:
        single_date_val = date.fromisoformat(date_str)   # caller handles ValueError
    if mode not in ('overdue', 'week', 'month', 'next_days', 'date','all'):
        mode = 'overdue'

    extra_label = ''
    if mode == 'next_days' and days:
        extra_label = f'Next {days} days'
    elif mode == 'date':
        extra_label = (single_date_val or date.today()).strftime('%d %b %Y')
    if coordinator == '__none__':
        extra_label = (extra_label + ' · ' if extra_label else '') + 'Unassigned coordinator'
    elif coordinator != 'All':
        extra_label = (extra_label + ' · ' if extra_label else '') + coordinator
    return mode, days, single_date_val, coordinator, extra_label


@app.route('/service_management/download_pdf')
@login_required
@roles_required('admin', 'onsite', 'coordinator', 'director', 'service')
def download_service_report_pdf():
    try:
        mode, days, single_date_val, coordinator, extra_label = _service_report_params()
    except ValueError:
        flash('Invalid date provided.', 'danger')
        return redirect(url_for('service_management'))

    records = _get_service_report_records(mode, single_date_val, days, coordinator)
    path  = build_service_report_pdf(records, mode, tempfile.gettempdir(), extra_label)
    fname = f'ServiceReport_{mode}_{date.today().isoformat()}.pdf'
    return send_file(path, as_attachment=True, download_name=fname, mimetype='application/pdf')


def build_service_report_excel(records, mode, output_dir='/tmp', extra_label=''):
    mode_labels = {
        'overdue':   'Overdue Service Visits',
        'week':      'Service Visits Due This Week',
        'month':     'Service Visits Due This Month',
        'next_days': 'Upcoming Service Visits',
        'date':      'Service Visits Scheduled On',
        'all': 'All Works in Service',
    }
    title_label = mode_labels.get(mode, 'Service Visits Report')
    if extra_label:
        title_label += f' — {extra_label}'

    # one query: completed visit dates per project
    project_ids = list({r.project_id for r in records})
    prev_map = {}
    if project_ids:
        for r in (ServiceRecord.query
                  .filter(ServiceRecord.project_id.in_(project_ids),
                          ServiceRecord.status == 'Completed',
                          ServiceRecord.completed_date.isnot(None))
                  .order_by(ServiceRecord.project_id, ServiceRecord.visit_number).all()):
            prev_map.setdefault(r.project_id, []).append((r.visit_number, r.completed_date))

    headers = ['MNRE No.', 'Customer', 'Place', 'Phone', 'Inverter (kW)', 'Panel (kW)',
               'Coordinator', 'Visit #', 'Scheduled', 'Status',
               'Previous Service Completed Dates', 'Project Created']
    last_col = get_column_letter(len(headers))

    wb = Workbook()
    ws = wb.active
    ws.title = 'Service Visits'
    _page_setup(ws)
    ws.freeze_panes = 'A6'

    titles = [
        ('Power On Plus Solar Solutions', C_HEADER_BG, C_HEADER_FG, 14, False, True),
        (title_label,                     C_SUBHDR_BG, C_HEADER_FG, 11, False, True),
        (f'Generated: {date.today().strftime("%d %b %Y")}', C_ALT_BG, '444444', 10, True, True),
        ('', 'FFFFFF', '000000', 8, False, False),
    ]
    for r, (txt, bg_c, fg_c, sz, italic, center) in enumerate(titles, 1):
        ws.merge_cells(f'A{r}:{last_col}{r}')
        c = ws[f'A{r}']
        c.value = txt or None
        c.font  = _font(bold=(not italic and bool(txt)), color=fg_c, size=sz, italic=italic)
        c.fill  = _fill(bg_c)
        if center:
            c.alignment = _center()
    ws.row_dimensions[1].height = 28
    ws.row_dimensions[2].height = 22
    ws.row_dimensions[3].height = 18
    ws.row_dimensions[4].height = 8
    ws.row_dimensions[5].height = 20
    for col, h in enumerate(headers, 1):
        _style_header_cell(ws.cell(5, col), h)

    today = date.today()
    row = 6
    for i, rec in enumerate(records):
        p  = rec.project
        bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        status = rec.status
        if status not in ('Completed', 'Skipped') and rec.scheduled_date < today:
            status = 'Overdue'
        s_bg, s_fg = {
            'Overdue': (C_RED_BG, C_RED_FG),
            'Due':     (C_AMBER_BG, C_AMBER_FG),
        }.get(status, (bg, '000000'))

        prev = sorted(d for vn, d in prev_map.get(rec.project_id, []) if vn < rec.visit_number)
        prev_disp = ', '.join(d.strftime('%d %b %Y') for d in prev) if prev else '—'

        vals = [p.project_code, p.customer.name, p.customer.place or '—', p.customer.phone or '—',
                p.inverter_capacity_kw, p.panel_capacity_kw,
                _svc_coord_name(p) or '—', rec.visit_number,
                rec.scheduled_date.strftime('%d %b %Y'), status, prev_disp,
                p.created_at.strftime('%d %b %Y')]
        fmts   = [None, None, None, None, '0.##', '0.##', None, None, None, None, None, None]
        aligns = ['center', 'left', 'left', 'center', 'center', 'center',
                  'left', 'center', 'center', 'center', 'left', 'center']
        for col, (val, fmt, aln) in enumerate(zip(vals, fmts, aligns), 1):
            _style_data_cell(ws.cell(row, col), val,
                             bg=s_bg if col == 10 else bg,
                             fg=s_fg if col == 10 else '000000',
                             align=aln, number_fmt=fmt)
        ws.row_dimensions[row].height = 17
        row += 1

    ws.row_dimensions[row].height = 20
    for col in range(1, len(headers) + 1):
        cell = ws.cell(row, col)
        if col == 1:
            _style_data_cell(cell, 'TOTAL', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        elif col == 2:
            _style_data_cell(cell, f'{len(records)} visit(s)', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True)
        else:
            cell.fill = _fill(C_TOTAL_BG)
            cell.border = _border()

    for i, w in enumerate([12, 24, 18, 14, 13, 11, 22, 9, 14, 12, 40, 14], 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    path = os.path.join(output_dir, f'ServiceReport_{mode}_{date.today().isoformat()}.xlsx')
    wb.save(path)
    return path


@app.route('/service_management/download_excel')
@login_required
@roles_required('admin', 'onsite', 'coordinator', 'director', 'service')
def download_service_report_excel():
    try:
        mode, days, single_date_val, coordinator, extra_label = _service_report_params()
    except ValueError:
        flash('Invalid date provided.', 'danger')
        return redirect(url_for('service_management'))

    records = _get_service_report_records(mode, single_date_val, days, coordinator)
    path  = build_service_report_excel(records, mode, tempfile.gettempdir(), extra_label)
    fname = f'ServiceReport_{mode}_{date.today().isoformat()}.xlsx'
    return send_file(path, as_attachment=True, download_name=fname,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

def _rts_preview_path(pid):
    return os.path.join(tempfile.gettempdir(), f'rts_feasibility_{pid}_{current_user.id}.pdf')


@app.route('/projects/<int:pid>/rts_feasibility')
@login_required
@roles_required('admin', 'documents', 'documents_k', 'office', 'coordinator', 'director')
def rts_feasibility_form(pid):
    proj = Project.query.get_or_404(pid)
    return render_template('rts_feasibility_form.html', proj=proj)


@app.route('/projects/<int:pid>/rts_feasibility/generate', methods=['POST'])
@login_required
@roles_required('admin', 'documents', 'documents_k', 'office', 'coordinator', 'director')
def generate_rts_feasibility(pid):
    proj = Project.query.get_or_404(pid)

    jan_samarth_id  = (proj.customer.name if request.form.get('jan_samarth_same')
                        else _clean(request.form.get('jan_samarth_id', ''), 60))
    rts_applied     = _safe_float(request.form.get('rts_capacity_applied_kw'))
    project_cost    = _safe_float(request.form.get('project_cost'))
    discom_id       = _clean(request.form.get('discom_id', ''), 60)
    channel_partner = _clean(request.form.get('channel_partner', ''), 120)

    pdf_path = build_rts_feasibility_pdf(
        proj, jan_samarth_id, rts_applied, project_cost,
        discom_id=discom_id, channel_partner=channel_partner,
        output_dir=tempfile.gettempdir(),
    )
    # Move it to a stable, predictable path so the preview page can just
    # embed it without passing tokens around.
    final_path = _rts_preview_path(pid)
    shutil.move(pdf_path, final_path)

    # log_action(pid, 'RTS Vendor Feasibility PDF generated')
    db.session.commit()
    return redirect(url_for('rts_feasibility_preview', pid=pid))


@app.route('/projects/<int:pid>/rts_feasibility/preview')
@login_required
@roles_required('admin', 'documents', 'documents_k', 'office', 'coordinator', 'director')
def rts_feasibility_preview(pid):
    proj = Project.query.get_or_404(pid)
    if not os.path.isfile(_rts_preview_path(pid)):
        flash('Generate the PDF first.', 'warning')
        return redirect(url_for('rts_feasibility_form', pid=pid))
    return render_template('rts_feasibility_preview.html', proj=proj)


@app.route('/projects/<int:pid>/rts_feasibility/file')
@login_required
@roles_required('admin', 'documents', 'documents_k', 'office', 'coordinator', 'director')
def rts_feasibility_file(pid):
    proj = Project.query.get_or_404(pid)
    path = _rts_preview_path(pid)
    if not os.path.isfile(path):
        abort(404)
    as_attachment = request.args.get('download') == '1'
    return send_file(path, as_attachment=as_attachment,
                      download_name=f'RTS_Feasibility_{proj.project_code}.pdf',
                      mimetype='application/pdf')

def _has_pending_excess(proj):
    """True if any customer/bank excess still needs settlement."""
    if PaymentExcess.query.filter_by(project_id=proj.id, status='Pending').first():
        return True
    return bool(BankExcessReturn.query.filter_by(project_id=proj.id, returned=False).first())


def _close_if_fully_paid(proj):
    """Jump straight to Payment / Closed when nothing is pending and no excess
    is waiting for settlement. Returns True if the project was closed."""
    if proj.total_receivable <= 0:
        return False
    if proj.pending_amount > 0.01 or _has_pending_excess(proj):
        return False

    old_stage, old_status = proj.stage, proj.status
    proj.stage  = 'Payment'
    proj.status = 'Closed'
    proj.staged_changed_at = datetime.utcnow()
    log_action(proj.id, f'Auto-closed: fully paid, no excess ({old_stage} → Payment)',
               old_val=old_status, new_val='Closed')

    create_service_schedule(proj)   # already skips Outside-work projects

    code = f'{proj.project_code} — {proj.customer.name}'
    if proj.coordinator_id:
        create_notification(proj.coordinator_id, proj.id,
            f'{code}: Fully paid. Project closed.', 'info')
    if proj.doc_staff_id:
        create_notification(proj.doc_staff_id, proj.id,
            f'{code}: Fully paid. Project closed.', 'info')
    return True
def auto_advance_stage(proj):
    if proj.status in ('Cancelled', 'OnHold', 'Completed', 'Closed'):
        return
    if _close_if_fully_paid(proj):      
        return
    if proj.work_category == 'Outside':
        _auto_advance_outside_stage(proj)
        return

    db.session.expire(proj, ['documents', 'site_visits', 'onsite_progress',
                              'app_install', 'subsidy', 'assignments'])

    old_stage  = proj.stage
    old_status = proj.status
    doc_map    = {d.doc_type: d for d in proj.documents}

    def doc_done(*names):
        return all(
            doc_map.get(n) and doc_map[n].status in ('Received', 'Sent', 'Completed')
            for n in names
        )

    if proj.stage in ('Lead', 'Site Visit'):
        proj.stage  = 'Documentation'
        proj.status = 'InProgress'

    elif proj.stage == 'Documentation':
        if doc_done('Feasibility Receipt'):
            proj.stage  = 'Onsite Work'
            proj.status = 'InProgress'

    elif proj.stage == 'Onsite Work':
        op = proj.onsite_progress
        if op and op.electrical_status == 'Completed':
            proj.stage  = 'Connection'
            proj.status = 'InProgress'

    elif proj.stage == 'Connection':
        if doc_done('KSEB Connection'):
            proj.stage  = 'Payment'
            proj.status = 'InProgress'

    elif proj.stage == 'Payment':
        if proj.project_type == 'Loan':
            bank_total = sum(float(p.amount) for p in proj.payments if p.payment_source == 'Bank')
            customer_total = sum(float(p.amount) for p in proj.payments if p.payment_source == 'Customer')
            effective = (min(bank_total, float(proj.total_receivable)) + customer_total
                         + proj.adjusted_in_total)
            fully_paid = proj.total_receivable > 0 and (effective + proj.total_waived) >= float(proj.total_receivable)
        else:
            fully_paid = proj.total_receivable > 0 and proj.pending_amount <= 0
        if fully_paid:
            if proj.project_subtype == 'DCR':
                proj.stage  = 'Subsidy'
                proj.status = 'InProgress'
            else:
                proj.stage  = 'Subsidy'
                proj.status = 'InProgress'
                create_service_schedule(proj)

    elif proj.stage == 'Subsidy':
        fully_paid    = proj.total_receivable > 0 and proj.pending_amount <= 0
        warranty_done = doc_done('Warranty Card')
        app_done      = proj.app_install and proj.app_install.status == 'Completed'

        if proj.project_subtype == 'DCR':
            sub = proj.subsidy
            subsidy_done = sub and sub.status == 'Received'
        else:
            subsidy_done = True

        if fully_paid and warranty_done and app_done and subsidy_done:
            proj.stage  = 'Subsidy'
            proj.status = 'Completed'

    if proj.status in ('Completed', 'Closed'):
        create_service_schedule(proj)

    if proj.stage != old_stage or proj.status != old_status:
        proj.staged_changed_at = datetime.utcnow()
        log_action(proj.id, f'Auto-advanced: {old_stage} → {proj.stage}',
                   old_val=old_status, new_val=proj.status)
        _notify_stage_transition(proj, old_stage, proj.stage)

def _auto_advance_outside_stage(proj):
    db.session.expire(proj, ['documents'])
    old_stage, old_status = proj.stage, proj.status
    doc_map = {d.doc_type: d for d in proj.documents}

    def doc_done(*names):
        return all(doc_map.get(n) and doc_map[n].status in ('Received','Sent','Completed') for n in names)

    if proj.stage in ('Lead', 'Site Visit'):
        proj.stage, proj.status = 'Documentation', 'InProgress'

    elif proj.stage == 'Documentation':
        
        if doc_done('Outside Work Completed'):
            proj.stage, proj.status = 'Payment', 'InProgress'

    elif proj.stage == 'Payment':
        pass  
              

    if proj.stage != old_stage or proj.status != old_status:
        proj.staged_changed_at = datetime.utcnow()
        log_action(proj.id, f'Auto-advanced (Outside): {old_stage} → {proj.stage}',
                   old_val=old_status, new_val=proj.status)
def _notify_stage_transition(proj, from_stage, to_stage):
    code = f'{proj.project_code} — {proj.customer.name}'

    if to_stage == 'Documentation':
        if proj.doc_staff_id:
            create_notification(proj.doc_staff_id, proj.id,
                f'{code}: Documentation stage started.', 'task')

    elif to_stage == 'Onsite Work':
        if proj.coordinator_id:
            create_notification(proj.coordinator_id, proj.id,
                f'{code} moved to Onsite Work stage.', 'info')

    elif to_stage == 'Connection':
        if proj.coordinator_id:
            create_notification(proj.coordinator_id, proj.id,
                f'{code}: Onsite work complete. KSEB connection step now active.', 'info')
        # if proj.doc_staff_id:
        #     create_notification(proj.doc_staff_id, proj.id,
        #         f'{code}: Electrical work done. Please update KSEB Connection document.', 'task')

    elif to_stage == 'Payment':
        if proj.coordinator_id:
            create_notification(proj.coordinator_id, proj.id,
                f'{code}: KSEB connection done. Ready for final payment collection.', 'info')
        for u in User.query.filter_by(role='payments', is_active=True).all():
            create_notification(u.id, proj.id,
                f'{code}: Entered Payment stage. '
                f'Collect remaining balance of ₹{proj.pending_amount:,.0f}.', 'task')
        if proj.doc_staff_id:
            create_notification(proj.doc_staff_id, proj.id,
                f'{code}: Project in payment stage. Please ensure Warranty Card '
                f'and App Installation documents are updated.', 'task')

    elif to_stage == 'Subsidy':
        if proj.project_subtype == 'DCR':
            for u in User.query.filter_by(role='payments', is_active=True).all():
                create_notification(u.id, proj.id,
                    f'{code}: Payment collected. Please redeem and receive the subsidy.', 'task')
        if proj.coordinator_id:
            create_notification(proj.coordinator_id, proj.id,
                f'{code}: Payment complete. Pending: warranty card, app install'
                + (', subsidy.' if proj.project_subtype == 'DCR' else '.'), 'info')

    # Project completed
    if proj.status == 'Completed' and from_stage != proj.stage:
        pass  # handled below

    if proj.status == 'Completed':
        if proj.coordinator_id:
            create_notification(proj.coordinator_id, proj.id,
                f'{code}: Project completed. All requirements met.', 'info')
        if proj.doc_staff_id:
            create_notification(proj.doc_staff_id, proj.id,
                f'{code}: Project marked completed.', 'info')

def create_notification(user_id, project_id, message, notif_type='info'):
    db.session.add(Notification(
        user_id=user_id, project_id=project_id,
        message=message[:255], notif_type=notif_type,
    ))
    send_push_notification(
        user_id, 'Power On Plus',
        message[:150],
        url=f'/projects/{project_id}' if project_id else '/dashboard',
    )
def send_push_notification(user_id, title, body, url='/dashboard', tag=None):
    subs = PushSubscription.query.filter_by(user_id=user_id).all()
    if not subs:
        print(f'[PUSH] No subscriptions for user {user_id}')
        return
    payload = _json.dumps({'title': title, 'body': body, 'url': url, 'tag': tag})
    vapid_private_key = os.environ.get('VAPID_PRIVATE_KEY') or os.environ.get('VAPID_PRIVATE_KEY_PATH')
    vapid_claims = {'sub': os.environ.get('VAPID_CLAIM_EMAIL', 'mailto:admin@example.com')}
    if not vapid_private_key:
        print('[PUSH] VAPID_PRIVATE_KEY not set — aborting')
        return
    for sub in subs:
        try:
            webpush(
                subscription_info={
                    'endpoint': sub.endpoint,
                    'keys': {'p256dh': sub.p256dh, 'auth': sub.auth},
                },
                data=payload,
                vapid_private_key=vapid_private_key,
                vapid_claims=vapid_claims,
            )
            print(f'[PUSH] Sent OK to sub {sub.id}')
        except WebPushException as ex:
            print(f'[PUSH] WebPushException: {ex}')
            if ex.response is not None:
                print(f'[PUSH] status={ex.response.status_code} body={ex.response.text}')
            if ex.response is not None and ex.response.status_code in (404, 410):
                db.session.delete(sub)
        except Exception as ex:
            print(f'[PUSH] Unexpected error: {repr(ex)}')
@app.route('/api/notifications/unread_count')
@login_required
def api_unread_count():
    count = Notification.query.filter_by(user_id=current_user.id, is_read=False).count()
    return jsonify({'count': count})
@app.route('/sw.js')
def service_worker():
    resp = make_response(send_from_directory(app.static_folder, 'sw.js'))
    resp.headers['Content-Type'] = 'application/javascript'
    resp.headers['Service-Worker-Allowed'] = '/'
    return resp


@app.route('/api/push/vapid_public_key')
@login_required
def push_public_key():
    return jsonify({'publicKey': os.environ.get('VAPID_PUBLIC_KEY', '')})


@app.route('/api/push/subscribe', methods=['POST'])
@login_required
@csrf.exempt
def push_subscribe():
    data = request.get_json(force=True, silent=True) or {}
    endpoint = data.get('endpoint')
    keys = data.get('keys', {})
    if not endpoint or not keys.get('p256dh') or not keys.get('auth'):
        return jsonify({'error': 'invalid subscription'}), 400

    sub = PushSubscription.query.filter_by(endpoint=endpoint).first()
    if sub:
        sub.user_id    = current_user.id
        sub.p256dh     = keys['p256dh']
        sub.auth       = keys['auth']
        sub.user_agent = request.headers.get('User-Agent', '')[:255]
    else:
        db.session.add(PushSubscription(
            user_id=current_user.id, endpoint=endpoint,
            p256dh=keys['p256dh'], auth=keys['auth'],
            user_agent=request.headers.get('User-Agent', '')[:255],
        ))
    db.session.commit()
    return jsonify({'ok': True})


@app.route('/api/push/unsubscribe', methods=['POST'])
@login_required
@csrf.exempt
def push_unsubscribe():
    data = request.get_json(force=True, silent=True) or {}
    endpoint = data.get('endpoint')
    if endpoint:
        PushSubscription.query.filter_by(endpoint=endpoint, user_id=current_user.id).delete()
        db.session.commit()
    return jsonify({'ok': True})
def _reconcile_excess_after_payment_change(proj):
    """Recomputes PaymentExcess (customer-side) and BankExcessReturn (bank-side)
    after a payment edit/delete. Settled excess is left alone (money already moved)."""
    cap            = proj.payment_cap
    contract_amt   = float(proj.total_amount or 0)
    customer_total = sum(float(p.amount) for p in proj.payments if p.payment_source == 'Customer')
    bank_total     = sum(float(p.amount) for p in proj.payments if p.payment_source == 'Bank')

    if proj.project_type == 'Loan':
        effective = min(bank_total, contract_amt) + customer_total
    else:
        effective = customer_total + bank_total

    proj.collected_amount = min(effective, cap) if cap > 0 else effective
    correct_pay_excess    = max(0, round(effective - cap, 2)) if cap > 0 else 0

    pending_pay_excess = [e for e in proj.payment_excesses if e.status == 'Pending']
    if pending_pay_excess:
        total_pending = sum(float(e.amount) for e in pending_pay_excess)
        if correct_pay_excess <= 0.01:
            for e in pending_pay_excess:
                log_action(proj.id, f'Payment excess of ₹{float(e.amount):,.0f} removed '
                           '(reconciled after payment edit/delete)', old_val='Pending', new_val='Removed')
                db.session.delete(e)
        elif abs(correct_pay_excess - total_pending) > 0.01:
            pending_pay_excess.sort(key=lambda e: e.created_at, reverse=True)
            keep = pending_pay_excess[0]
            old_amt = float(keep.amount)
            keep.amount = correct_pay_excess
            keep.notes = (keep.notes or '') + f' [Adjusted from ₹{old_amt:,.0f} to ₹{correct_pay_excess:,.0f} after payment edit/delete]'
            for extra in pending_pay_excess[1:]:
                db.session.delete(extra)
            log_action(proj.id, f'Payment excess reconciled: ₹{old_amt:,.0f} → ₹{correct_pay_excess:,.0f}',
                       old_val=str(old_amt), new_val=str(correct_pay_excess))

    # ── Bank-side excess (BankExcessReturn) — Loan projects only ──
    if proj.project_type == 'Loan':
        correct_bank_excess = max(0, round(bank_total - contract_amt, 2))
        exc = proj.bank_excess

        if exc and exc.returned:
            pass
        elif exc and not exc.returned:
            if correct_bank_excess <= 0.01:
                log_action(proj.id, f'Bank excess of ₹{float(exc.excess_amount):,.0f} removed '
                           '(reconciled after payment edit/delete)', old_val='Pending', new_val='Removed')
                db.session.delete(exc)
            elif abs(correct_bank_excess - float(exc.excess_amount)) > 0.01:
                old_amt = float(exc.excess_amount)
                exc.excess_amount = correct_bank_excess
                exc.notes = (exc.notes or '') + f' [Adjusted from ₹{old_amt:,.0f} to ₹{correct_bank_excess:,.0f} after payment edit/delete]'
                log_action(proj.id, f'Bank excess reconciled: ₹{old_amt:,.0f} → ₹{correct_bank_excess:,.0f}',
                           old_val=str(old_amt), new_val=str(correct_bank_excess))
        elif not exc and correct_bank_excess > 0.01:
            db.session.add(BankExcessReturn(
                project_id=proj.id, excess_amount=correct_bank_excess,
                notes='Auto-detected on payment edit/delete.',
                recorded_by=current_user.id,
            ))
            for u in User.query.filter_by(role='payments', is_active=True).all():
                create_notification(u.id, proj.id,
                    f'{proj.project_code} — {proj.customer.name}: Bank excess of ₹{correct_bank_excess:,.0f} '
                    f'detected after a payment was edited. Needs settlement.', 'task')
            log_action(proj.id, f'Bank excess detected: ₹{correct_bank_excess:,.0f}', new_val='Pending')
def record_stock_txn(stock_item_id, txn_type, quantity, source='Manual',
                      project_id=None, reference_id=None, notes=None, sale_type=None):
    item = StockItem.query.get(stock_item_id)
    if not item:
        return None
    delta = quantity if txn_type == 'In' else -quantity
    new_balance = float(item.current_qty or 0) + float(delta)
    db.session.add(StockTransaction(
        stock_item_id=stock_item_id, txn_type=txn_type, quantity=quantity,
        source=source, sale_type=sale_type, project_id=project_id,
        reference_id=reference_id, notes=notes, balance_after=new_balance,
        recorded_by=current_user.id,
    ))
    item.current_qty = new_balance
    
 
    if item.is_low:
        alert_users = User.query.filter(
            User.role.in_(['admin', 'stocks']), User.is_active == True
        ).all()
        for u in alert_users:
            create_notification(u.id, project_id,
                f'Low stock: {item.display_name} — {item.current_qty} {item.unit} left '
                f'(reorder level {item.reorder_level} {item.unit}).', 'warning')
    return item

def notify_onsite_team(project_id, message, notif_type='task'):
    for user in User.query.filter_by(role='onsite', is_active=True).all():
        create_notification(user.id, project_id, message, notif_type)
@app.route('/api/daily_tasks')
@login_required
def api_daily_tasks():
    date_str = _clean(request.args.get('date', ''), 10)
    target_date = date.today()
    if date_str:
        try:
            target_date = date.fromisoformat(date_str)
        except ValueError:
            return jsonify({'error': 'invalid date'}), 400
    if target_date > date.today():
        return jsonify({'error': 'cannot view future dates'}), 400

    is_today = (target_date == date.today())

    if is_today:
        tasks = _compute_daily_tasks(current_user) + _compute_payment_reminder_tasks(current_user)
        _snapshot_today_tasks(current_user, tasks)
    else:
        snaps = DailyTaskSnapshot.query.filter_by(
            user_id=current_user.id, task_date=target_date
        ).order_by(DailyTaskSnapshot.id).all()
        tasks = [{
            'key': s.task_key, 'type': s.task_type, 'label': s.label,
            'title': s.title, 'project_id': s.project_id, 'urgency': s.urgency,
        } for s in snaps]

    logs = {}
    if tasks:
        keys = [t['key'] for t in tasks]
        rows = DailyTaskLog.query.filter(
            DailyTaskLog.user_id == current_user.id,
            DailyTaskLog.task_date == target_date,
            DailyTaskLog.task_key.in_(keys),
        ).all()
        logs = {r.task_key: r.completed for r in rows}
    for t in tasks:
        t['completed'] = logs.get(t['key'], False)

    total = len(tasks)
    done  = sum(1 for t in tasks if t['completed'])
    return jsonify({
        'tasks': tasks, 'total': total, 'done': done,
        'pct': int(done / total * 100) if total else 100,
        'date': target_date.isoformat(), 'is_today': is_today,
    })
@app.route('/api/daily_tasks/all_staff')
@login_required
@roles_required('office', 'admin')
def api_all_doc_tasks():
    date_str = _clean(request.args.get('date', ''), 10)
    target_date = date.today()
    if date_str:
        try:
            target_date = date.fromisoformat(date_str)
        except ValueError:
            return jsonify({'error': 'invalid date'}), 400
    if target_date > date.today():
        return jsonify({'error': 'cannot view future dates'}), 400

    is_today = (target_date == date.today())
    staff_users = User.query.filter(
        User.role.in_(DOC_STAFF_ROLES), User.is_active == True
    ).order_by(User.full_name).all()

    result = []
    grand_total = 0
    grand_done  = 0

    for staff in staff_users:
        if is_today:
            tasks = _compute_daily_tasks(staff)
            _snapshot_today_tasks(staff, tasks)
        else:
            snaps = DailyTaskSnapshot.query.filter_by(
                user_id=staff.id, task_date=target_date
            ).order_by(DailyTaskSnapshot.id).all()
            tasks = [{
                'key': s.task_key, 'type': s.task_type, 'label': s.label,
                'title': s.title, 'project_id': s.project_id, 'urgency': s.urgency,
            } for s in snaps]

        if not tasks:
            continue
        keys = [t['key'] for t in tasks]
        rows = DailyTaskLog.query.filter(
            DailyTaskLog.user_id == staff.id,
            DailyTaskLog.task_date == target_date,
            DailyTaskLog.task_key.in_(keys),
        ).all()
        logs = {r.task_key: r.completed for r in rows}
        for t in tasks:
            t['completed'] = logs.get(t['key'], False)

        total = len(tasks)
        done  = sum(1 for t in tasks if t['completed'])
        grand_total += total
        grand_done  += done

        result.append({
            'staff_id':   staff.id,
            'staff_name': staff.full_name,
            'tasks':      tasks,
            'total':      total,
            'done':       done,
            'pct':        int(done / total * 100) if total else 100,
        })

    return jsonify({
        'staff': result,
        'total': grand_total,
        'done':  grand_done,
        'pct':   int(grand_done / grand_total * 100) if grand_total else 100,
        'date':  target_date.isoformat(), 'is_today': is_today,
    })

@app.route('/api/daily_tasks/toggle', methods=['POST'])
@login_required
@csrf.exempt
def api_toggle_daily_task():
    data = request.get_json(force=True, silent=True) or {}
    key = data.get('key')
    if not key:
        return jsonify({'error': 'missing key'}), 400
    target_date_str = data.get('date')
    target_date = date.today()
    if target_date_str:
        try:
            target_date = date.fromisoformat(target_date_str)
        except ValueError:
            return jsonify({'error': 'invalid date'}), 400
    if target_date != date.today():
        return jsonify({'error': 'only today\'s tasks can be toggled'}), 400

    log = DailyTaskLog.query.filter_by(
        user_id=current_user.id, task_key=key, task_date=target_date).first()
    if not log:
        log = DailyTaskLog(user_id=current_user.id, task_key=key, task_date=target_date,
                            completed=True, completed_at=datetime.utcnow())
        db.session.add(log)
    else:
        log.completed = not log.completed
        log.completed_at = datetime.utcnow() if log.completed else None
    db.session.commit()
    return jsonify({'ok': True, 'completed': log.completed})
@app.route('/onsite_activity')
@login_required
@roles_required('admin', 'payments', 'director')
def onsite_activity():
    """Read-only bucket board of onsite work — view-only for the Payments team."""
    projects = (Project.query
        .options(
            joinedload(Project.onsite_progress),
            joinedload(Project.materials),
            joinedload(Project.customer),
            joinedload(Project.payments),
            joinedload(Project.coordinator),
        )
        .filter(
            Project.status.in_(['InProgress', 'Delayed', 'Lead', 'Created']),
            Project.work_category != 'Outside'
        )
        .order_by(Project.updated_at.desc())
        .all())

    _attach_activity(projects)
    return render_template('onsite_activity.html', data={'projects': projects})
def next_project_code():
    numeric = []
    for (code,) in db.session.query(Project.project_code).all():
        try:
            numeric.append(int(code))
        except (ValueError, TypeError):
            pass
    
    base = max(max(numeric), 1780) if numeric else 1780  # ← floor at 1780
    existing = set(numeric)
    candidate = base + 1
    while candidate in existing:
        candidate += 1
    return str(candidate)
# ─────────────────────────────────────────────────────────────────────────────
# ONSITE — FULL EXCEL EXPORT
# ─────────────────────────────────────────────────────────────────────────────
ONSITE_EXPORT_ROLES = ('admin', 'onsite', 'director', 'payments')
_PHASE_RE = re.compile(r'(Structure|Installation|Electrical): (\w+) → (\w+)')


def _ist(dt):
    """Timestamps are stored in UTC; show IST."""
    return dt + timedelta(hours=5, minutes=30) if dt else None

def _onsite_stage_date(op, bucket_name):
    """The date the board card uses for its date filter."""
    if not op:
        return None
    return {
        'Order pending':  op.materials_ordered_date,
        'Order placed':   op.materials_ordered_date,
        'Structure work': op.structure_start_date,
        'Installation':   op.installation_start_date,
        'Completed':      op.installation_end_date,
    }.get(bucket_name)
def _onsite_bucket(op):
    """Same staging as the onsite board."""
    if op and op.installation_status == 'Completed':   return 'Completed'
    if op and op.structure_work_status == 'Completed': return 'Installation'
    if op and op.materials_delivered:                  return 'Structure work'
    if op and op.materials_ordered:                    return 'Order placed'
    return 'Order pending'
def _install_completed_dates(project_ids):
    """{project_id: date} when Installation was last marked Completed (IST),
    read from the ProjectLog entry 'Onsite: ... Installation: X → Completed'."""
    if not project_ids:
        return {}
    rows = (db.session.query(ProjectLog.project_id, ProjectLog.action, ProjectLog.created_at)
            .filter(ProjectLog.project_id.in_(project_ids),
                    ProjectLog.action.like('Onsite:%'))
            .order_by(ProjectLog.created_at).all())
    out = {}
    for pid, action, ts in rows:               # ascending, so the latest one wins
        if re.search(r'Installation: \w+ → Completed', action or ''):
            out[pid] = _ist(ts).date()
    return out

def _onsite_events(p):
    """[(date, label, kind), ...] — kind lets the board filter by a specific date type."""
    op = p.onsite_progress
    ev = []
    if op:
        if op.materials_ordered and op.materials_ordered_date:
            ev.append((op.materials_ordered_date, 'Materials ordered', 'ordered'))
        if op.materials_delivered and op.materials_delivered_date:
            ev.append((op.materials_delivered_date, 'Materials delivered', 'delivered'))
        pairs = [
            (op.structure_start_date,    'Structure started',    'structure'),
            (op.structure_end_date,      'Structure finished',   'structure'),
            (op.installation_start_date, 'Installation started', 'installation'),
            (op.electrical_start_date,   'Electrical started',   'electrical'),
            (op.electrical_end_date,     'Electrical finished',  'electrical'),
        ]
        ev += [(d, l, k) for d, l, k in pairs if d]
    # Completion = the actual installation end date (log timestamp only as a fallback)
    co = getattr(p, 'completed_on', None)
    if co:
        ev.append((co, 'Installation completed', 'completed'))
    return sorted(ev, key=lambda x: x[0])


def _attach_activity(projects):
    _attach_completed_on(projects)
    for p in projects:
        p.events = _onsite_events(p)
        p.activity = [[d.isoformat(), label, kind] for d, label, kind in p.events]


def _attach_completed_on(projects):
    """completed_on = real installation_end_date; falls back to the date the
    status was entered only when no end date was filled in."""
    done_ids = [p.id for p in projects
                if p.onsite_progress and p.onsite_progress.installation_status == 'Completed']
    marked = _install_completed_dates(done_ids)
    for p in projects:
        op = p.onsite_progress
        p.completed_on = (op.installation_end_date if op and op.installation_end_date
                          else marked.get(p.id))
def _onsite_sheet(ws, subtitle, headers, rows, widths):
    _page_setup(ws)
    ws.freeze_panes = 'C6'
    n = len(headers)
    last = get_column_letter(n)
    for r, (txt, bg_c, fg_c, sz, italic) in enumerate([
        ('Power On Plus Solar Solutions', C_HEADER_BG, C_HEADER_FG, 14, False),
        (subtitle,                        C_SUBHDR_BG, C_HEADER_FG, 11, False),
        (f'Generated: {date.today().strftime("%d %b %Y")}  ·  times in IST',
                                          C_ALT_BG, '444444', 10, True)], 1):
        ws.merge_cells(f'A{r}:{last}{r}')
        c = ws[f'A{r}']
        c.value, c.fill = txt, _fill(bg_c)
        c.font = _font(bold=not italic, color=fg_c, size=sz, italic=italic)
        c.alignment = _center()
    ws.row_dimensions[1].height = 28
    ws.row_dimensions[2].height = 22
    ws.row_dimensions[4].height = 8
    ws.row_dimensions[5].height = 32
    for col, h in enumerate(headers, 1):
        _style_header_cell(ws.cell(5, col), h)

    cache = {}   # (bg, align, fmt) -> prebuilt style
    for i, row in enumerate(rows):
        bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        for col, v in enumerate(row, 1):
            fmt, aln = None, 'left'
            if isinstance(v, datetime):
                fmt, aln = 'DD-MMM-YYYY HH:MM', 'center'
            elif isinstance(v, date):
                fmt, aln = 'DD-MMM-YYYY', 'center'
            elif isinstance(v, (int, float)):
                aln = 'center'
            if v in ('', None):
                v, aln = '—', 'center'
            cell = ws.cell(6 + i, col)
            key = (bg, aln, fmt)
            if key in cache:
                cell.value = v
                cell._style = copy(cache[key])
            else:
                _style_data_cell(cell, v, bg=bg, align=aln, number_fmt=fmt)
                cache[key] = copy(cell._style)
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.auto_filter.ref = f'A5:{last}{5 + max(len(rows), 1)}'

def build_onsite_full_report(projects, output_dir='/tmp', label='All Works'):
    """Single-sheet onsite export with total, collected and balance amounts,
    least collected first."""
    def _code_key(p):
        code = str(p.project_code)
        return int(code) if code.isdigit() else 0

    data = [(p,
             round(float(p.effective_collected), 2),
             round(float(p.pending_amount), 2),
             round(float(p.total_receivable), 2))      # contract + company-paid charges
            for p in projects]
    data.sort(key=lambda x: (x[1], -x[2], _code_key(x[0])))

    headers = [
        'MNRE No.', 'Customer', 'Coordinator', 'Doc Staff', 'Type',
        'Inverter (kW)', 'Panel (kW)', 'Structure (kW)', 'Inverter Type',
        'Project Created', 'Total Amount (₹)', 'Collected (₹)', 'Balance (₹)',
    ]
    widths = [11, 24, 20, 18, 8, 12, 11, 13, 14, 17, 16, 15, 15]

    rows = [[
        p.project_code,
        p.customer.name,
        p.coordinator.full_name if p.coordinator else p.coordinator_name,
        p.doc_staff.full_name if p.doc_staff else '',
        p.project_type,
        p.inverter_capacity_kw,
        p.panel_capacity_kw,
        p.structure_capacity_kw,
        p.inverter_type,
        _ist(p.created_at),
        total,
        collected,
        balance,
    ] for p, collected, balance, total in data]

    zero_count = sum(1 for _, collected, _, _ in data if collected <= 0)
    title = (f'Onsite Report — {label} ({len(data)} works) · '
             f'{zero_count} with zero collection')

    wb = Workbook()
    ws = wb.active
    ws.title = 'Onsite Summary'
    _onsite_sheet(ws, title, headers, rows, widths)

    total_col     = headers.index('Total Amount (₹)') + 1
    collected_col = headers.index('Collected (₹)') + 1
    balance_col   = headers.index('Balance (₹)') + 1

    for i, (_, collected, balance, total) in enumerate(data):
        bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        zero = collected <= 0
        _style_data_cell(ws.cell(6 + i, total_col), total,
                         bg=bg, align='right', number_fmt='₹#,##0')
        _style_data_cell(ws.cell(6 + i, collected_col), collected,
                         bg=C_RED_BG if zero else bg,
                         fg=C_RED_FG if zero else '000000',
                         bold=zero, align='right', number_fmt='₹#,##0')
        _style_data_cell(ws.cell(6 + i, balance_col), balance,
                         bg=bg, align='right', number_fmt='₹#,##0')

    # ── TOTAL row ──
    tr = 6 + len(data)
    ws.row_dimensions[tr].height = 20
    for col in range(1, len(headers) + 1):
        cell = ws.cell(tr, col)
        if col == 1:
            _style_data_cell(cell, 'TOTAL', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        elif col == 2:
            _style_data_cell(cell, f'{len(data)} works', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True)
        elif col in (total_col, collected_col, balance_col):
            idx = {total_col: 3, collected_col: 1, balance_col: 2}[col]
            _style_data_cell(cell, sum(d[idx] for d in data), bg=C_TOTAL_BG, fg=C_TOTAL_FG,
                             bold=True, align='right', number_fmt='₹#,##0')
        else:
            cell.fill = _fill(C_TOTAL_BG)
            cell.border = _border()

    path = os.path.join(output_dir, f'OnsiteReport_{date.today().isoformat()}.xlsx')
    wb.save(path)
    return path

ONSITE_BUCKETS = {
    'pending':      ('Order pending',  ['Order pending']),
    'ordered':      ('Order placed',   ['Order placed']),
    'materials':    ('Materials',      ['Order pending', 'Order placed']),   # the board's first column
    'structure':    ('Structure work', ['Structure work']),
    'installation': ('Installation',   ['Installation']),
    'completed':    ('Completed',      ['Completed']),
}


@app.route('/onsite/download_excel', methods=['GET', 'POST'])
@login_required
@roles_required(*ONSITE_EXPORT_ROLES)
def onsite_download_excel():
    back     = request.referrer or url_for('dashboard')
    scope    = request.args.get('scope', 'all')
    bucket   = request.args.get('bucket', '')
    month    = request.args.get('month', type=int)
    year     = request.args.get('year',  type=int)
    act_from = _parse_iso_date(request.args.get('act_from'))
    act_to   = _parse_iso_date(request.args.get('act_to'))
    act_type = request.args.get('act_type', '') 
    subtype  = request.args.get('subtype', '')
    codes_raw = request.form.get('codes', '')
    code_set  = {c.strip() for c in codes_raw.split(',') if c.strip()} if codes_raw else None

    if bucket and bucket not in ONSITE_BUCKETS:
        flash('Unknown bucket.', 'danger')
        return redirect(back)
    if bucket or act_from or act_to or code_set is not None:
        scope = 'board'

    q = (Project.query
         .options(joinedload(Project.customer),
                  joinedload(Project.coordinator),
                  joinedload(Project.doc_staff),
                  joinedload(Project.onsite_progress),
                  joinedload(Project.subsidy),
                  joinedload(Project.bank_excess),
                  selectinload(Project.expenses),
                  selectinload(Project.waivers),
                  selectinload(Project.payment_excesses),
                  selectinload(Project.adjustments_in))
         .filter(Project.work_category != 'Outside'))

    if scope == 'board':
        q = q.filter(Project.status.in_(['InProgress', 'Delayed', 'Lead', 'Created']))
        label = 'Active Board'
    else:
        q = q.filter(Project.status != 'Cancelled')
        label = 'All Works'
    if subtype in ('DCR', 'Non-DCR'):
        q = q.filter(Project.project_subtype == subtype)
        label += f' · {subtype}'

    if month and year and 1 <= month <= 12:
        start = date(year, month, 1)
        end   = date(year, month, calendar.monthrange(year, month)[1])
        q = q.filter(db.func.date(Project.created_at) >= start,
                     db.func.date(Project.created_at) <= end)
        label += f' · {calendar.month_name[month]} {year}'

    projects = q.all()

    fname = f'OnsiteReport_{date.today().isoformat()}.xlsx'
    if bucket:
        b_label, b_names = ONSITE_BUCKETS[bucket]
        projects = [p for p in projects if _onsite_bucket(p.onsite_progress) in b_names]
        label = b_label
        fname = f'Onsite_{re.sub(r"[^A-Za-z0-9]+", "", b_label)}_{date.today().isoformat()}.xlsx'

    # Anything that happened in the date range (materials, structure, installation, completion)
    if act_from or act_to:
        _attach_activity(projects)
        def _active(p):
            return any((not act_type or k == act_type)
                       and (not act_from or d >= act_from)
                       and (not act_to or d <= act_to)
                       for d, _, k in p.events)
        projects = [p for p in projects if _active(p)]
        label += f' · {act_type or "activity"} {act_from or "…"} to {act_to or "…"}'
    if code_set is not None:
        projects = [p for p in projects if p.project_code in code_set]
        label += ' · filtered'
    if not projects:
        flash('No works match this selection.', 'warning')
        return redirect(back)

    path = build_onsite_full_report(projects, tempfile.gettempdir(), label)
    return send_file(path, as_attachment=True, download_name=fname,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
# ─────────────────────────────────────────────────────────────────────────────
# AUTH ROUTES
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    if current_user.is_authenticated:
        if current_user.role == 'accounts':
            return redirect(url_for('projects'))
        return redirect(url_for('dashboard'))

    return redirect(url_for('login'))


_DUMMY_HASH = generate_password_hash(secrets.token_hex(16), method='scrypt')
_LOGIN_FAIL = 'Invalid username or password. If you keep failing, the account locks for a while.'
 
 
@app.route('/login', methods=['GET', 'POST'])
@limiter.limit('20 per minute; 5 per 10 seconds')   # brute-force throttle
def login():
    csrf_token = generate_csrf()
    if request.method == 'POST':
        username = _clean(request.form.get('username', ''), 80).lower()
        password = request.form.get('password', '')
 
        u = User.query.filter_by(username=username).first()
 
        if not u:
            check_password_hash(_DUMMY_HASH, password)     # equalise timing
            flash(_LOGIN_FAIL, 'danger')
            return redirect(url_for('login'))
 
        password_ok = u.check_password(password)
 
        # Locked: say nothing different, and don't let a correct password through.
        if u.is_locked():
            flash(_LOGIN_FAIL, 'danger')
            return redirect(url_for('login'))
 
        if not password_ok:
            u.record_failed_login()
            db.session.commit()
            flash(_LOGIN_FAIL, 'danger')
            return redirect(url_for('login'))
 
        # Password is correct from here on, so account-state messages no longer
        # reveal anything the person doesn't already know.
        if u.is_deleted:
            flash('This account no longer exists. Contact admin.', 'danger')
            return redirect(url_for('login'))
        if u.status != 'active' or not u.is_active:
            flash('Your account is not active. Contact admin.', 'danger')
            return redirect(url_for('login'))
 
        u.reset_login_attempts()
        db.session.commit()
 
        login_user(u)
        session.permanent = True
        if u.role == 'accounts':
            return redirect(url_for('projects'))

        if u.role == 'stocks':
            return redirect(url_for('stock_dashboard'))
        if u.role == 'finance':
            return redirect(url_for('daybook'))
        return redirect(url_for('dashboard'))
 
    return render_template('login.html', csrf_token=csrf_token)

@app.route('/logout')
@login_required
def logout():
    logout_user()
    session.clear()
    flash('You have been logged out.', 'info')
    return redirect(url_for('login'))


# ── Change own password ───────────────────────────────────────────────────────
@app.route('/change_password', methods=['GET', 'POST'])
@login_required
@limiter.limit('10 per minute')
def change_password():
    forced = bool(current_user.must_change_password)
    if request.method == 'POST':
        current_pw = request.form.get('current_password', '')
        new_pw     = request.form.get('new_password', '')
        confirm_pw = request.form.get('confirm_password', '')

        if not current_user.check_password(current_pw):
            flash('Current password is incorrect.', 'danger')
            return redirect(url_for('change_password'))

        if new_pw != confirm_pw:
            flash('New passwords do not match.', 'danger')
            return redirect(url_for('change_password'))

        if new_pw == current_pw:
            flash('New password must be different from the current one.', 'danger')
            return redirect(url_for('change_password'))

        errors = _validate_password(new_pw)
        if errors:
            flash(f'Password must contain: {", ".join(errors)}.', 'danger')
            return redirect(url_for('change_password'))

        current_user.set_password(new_pw)
        current_user.must_change_password = False
        current_user.reset_login_attempts()
        db.session.flush()

        admins = User.query.filter_by(role='admin', is_active=True).all()
        for admin in admins:
            if admin.id != current_user.id:
                db.session.add(Notification(
                    user_id=admin.id,
                    project_id=None,
                    message=(
                        f'{current_user.full_name} ({current_user.username}) '
                        f'changed their own password.'
                    ),
                    notif_type='info',
                ))

        db.session.commit()
        flash('Password changed successfully.', 'success')
        flash('Password changed successfully.', 'success')

        if current_user.role == 'accounts':
            return redirect(url_for('projects'))

        return redirect(url_for('dashboard'))

    return render_template('change_password.html', forced=forced)
@app.route('/admin/change_password', methods=['GET', 'POST'])
@login_required
@roles_required('admin')
@limiter.limit('20 per minute')
def admin_change_password():
    users = User.query.filter_by(is_active=True).order_by(User.role, User.full_name).all()
    selected_user = None
 
    if request.method == 'POST':
        target_id  = request.form.get('target_user_id', type=int)
        new_pw     = request.form.get('new_password', '')
        confirm_pw = request.form.get('confirm_password', '')
 
        if not target_id:
            flash('Please select a user.', 'danger')
            return render_template('admin_change_password.html', users=users, selected_user=None)
 
        target = User.query.get_or_404(target_id)
        selected_user = target
 
        if new_pw != confirm_pw:
            flash('Passwords do not match.', 'danger')
            return render_template('admin_change_password.html', users=users, selected_user=selected_user)
 
        errors = _validate_password(new_pw)
        if errors:
            flash(f'Password must contain: {", ".join(errors)}.', 'danger')
            return render_template('admin_change_password.html', users=users, selected_user=selected_user)
 
        target.set_password(new_pw)
        target.must_change_password = True
        target.reset_login_attempts()   # clear any lockout on the target account
        db.session.flush()
        target_project = None
        if target.role == 'coordinator':
            target_project = (Project.query
                              .filter_by(coordinator_id=target.id)
                              .order_by(Project.updated_at.desc()).first())
        elif target.role == 'documents':
            target_project = (Project.query
                              .filter_by(doc_staff_id=target.id)
                              .order_by(Project.updated_at.desc()).first())
 
        if target_project:
            db.session.add(Notification(
                user_id=target.id,
                project_id=target_project.id,
                message=(
                    f'Your password was reset by admin ({current_user.full_name}). '
                    f'Please change it after logging in.'
                ),
                notif_type='warning',
            ))
        db.session.commit()
        # log_password_change(target.username, current_user.username)
        flash(
            f'Password for {target.full_name} ({target.username}) has been reset successfully. '
            f'They have been notified.',
            'success'
        )
        return redirect(url_for('manage_users'))
 
    # GET — allow pre-selecting a user via ?user_id=
    preselect_id = request.args.get('user_id', type=int)
    if preselect_id:
        selected_user = User.query.get(preselect_id)
 
    return render_template('admin_change_password.html', users=users, selected_user=selected_user)


# ─────────────────────────────────────────────────────────────────────────────
# DASHBOARD
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/admin/document_stages')
@login_required
@roles_required('admin')
def manage_document_stages():
    stages = DocumentStage.query.order_by(DocumentStage.sort_order).all()
    return render_template('admin_document_stages.html', stages=stages)


@app.route('/admin/document_stages/new', methods=['POST'])
@login_required
@roles_required('admin')
def new_document_stage():
    last  = DocumentStage.query.order_by(DocumentStage.sort_order.desc()).first()
    stage = DocumentStage(
        name       = _clean(request.form['name'], 100),
        condition  = request.form.get('condition', 'always'),
        docs       = _clean(request.form['docs'], 1000),
        sort_order = (last.sort_order + 1) if last else 0,
        is_active  = True,
    )
    db.session.add(stage)
    db.session.commit()
    flash(f'Stage "{stage.name}" created.', 'success')
    return redirect(url_for('manage_document_stages'))


@app.route('/admin/document_stages/<int:sid>/edit', methods=['POST'])
@login_required
@roles_required('admin')
def edit_document_stage(sid):
    stage           = DocumentStage.query.get_or_404(sid)
    stage.name      = _clean(request.form['name'], 100)
    stage.condition = request.form.get('condition', stage.condition)
    stage.docs      = _clean(request.form['docs'], 1000)
    stage.is_active = 'is_active' in request.form
    db.session.commit()
    flash(f'Stage "{stage.name}" updated.', 'success')
    return redirect(url_for('manage_document_stages'))


@app.route('/admin/document_stages/<int:sid>/delete', methods=['POST'])
@login_required
@roles_required('admin')
def delete_document_stage(sid):
    stage           = DocumentStage.query.get_or_404(sid)
    stage.is_active = False
    db.session.commit()
    flash(f'Stage "{stage.name}" deactivated.', 'warning')
    return redirect(url_for('manage_document_stages'))


@app.route('/admin/document_stages/reorder', methods=['POST'])
@login_required
@roles_required('admin')
def reorder_document_stages():
    for i, sid in enumerate(request.form.getlist('order')):
        stage = DocumentStage.query.get(int(sid))
        if stage:
            stage.sort_order = i
    db.session.commit()
    return jsonify({'ok': True})


@app.route('/dashboard')
@login_required
def dashboard():
    if current_user.role == 'stocks':
        return redirect(url_for('stock_dashboard'))
    if current_user.role == 'finance':
        return redirect(url_for('daybook'))
    cutoff = datetime.utcnow() - timedelta(days=180)
    update_rows  = Project.query.filter(
        Project.status == 'InProgress',
        Project.created_at <= cutoff,
    ).update({'status':'Delayed'},synchronize_session=False)
    if update_rows:
        db.session.commit()

    role = current_user.role
    data = {}

    if role in ('admin','director'):
        data['total']     = Project.query.filter_by(is_deleted=False).count()
        data['inprog']    = Project.query.filter_by(is_deleted=False, status='InProgress').count()
        data['completed'] = Project.query.filter(Project.is_deleted == False, Project.status.in_(['Completed','Closed'])).count()
        data['onhold']    = Project.query.filter_by(is_deleted=False, status='OnHold').count()
        data['cancelled'] = Project.query.filter_by(is_deleted=False, status='Cancelled').count()
        data['delayed']   = Project.query.filter_by(is_deleted=False, status='Delayed').count()
        data['other'] = Project.query.filter(
            Project.is_deleted == False,
            Project.status.in_(['Lead', 'Created', 'Pending'])).count()
        data['projects']  = Project.query.filter_by(is_deleted=False).order_by(Project.updated_at.desc()).paginate(
            page=request.args.get('page', 1, type=int), per_page=15, error_out=False)

        active_projects = Project.query.filter(
    Project.status != 'Cancelled',
    Project.is_deleted == False,
    ).options(
    joinedload(Project.subsidy),
    selectinload(Project.expenses),
    selectinload(Project.waivers),
    selectinload(Project.payments),
    ).all()

        data['collected'] = sum(p.effective_collected for p in active_projects)
        data['total_amt'] = sum(p.total_receivable   for p in active_projects)
    elif role == 'coordinator':
        my_projects    = Project.query.filter_by(coordinator_id=current_user.id)\
                                      .order_by(Project.updated_at.desc()).all()
        my_project_ids = [p.id for p in my_projects]
        money_projects = [p for p in my_projects if p.status not in ('Cancelled', 'OnHold')]
        total_value     = sum(p.total_receivable   for p in money_projects)
        total_collected = sum(p.effective_collected for p in money_projects)
        total_pending   = sum(p.pending_amount      for p in money_projects)
        subsidy_list = Subsidy.query.filter(Subsidy.project_id.in_(my_project_ids)).all() \
                       if my_project_ids else []
        data['projects']        = my_projects
        data['pending']         = Project.query.filter(
            Project.coordinator_id == current_user.id,
            Project.status.in_(['Lead', 'Created'])).count()
        data['delayed']         = Project.query.filter(
            Project.coordinator_id == current_user.id,
            Project.status == 'Delayed').count()
        data['site_visits'] = SiteVisit.query.filter(
            SiteVisit.project_id.in_(my_project_ids),
            SiteVisit.status == 'Scheduled').all() if my_project_ids else []
        data['total_value']      = total_value
        data['total_collected']  = total_collected
        data['total_pending']    = total_pending
        data['subsidy_pending']  = sum(float(s.expected_amount or 0) - float(s.received_amount or 0)
                                       for s in subsidy_list)
        data['subsidy_received'] = sum(float(s.received_amount or 0) for s in subsidy_list)
        data['subsidy_list']     = subsidy_list
 

    elif role == 'documents':
        all_my_projects = Project.query.options(
        joinedload(Project.documents)
    ).filter_by(doc_staff_id=current_user.id).all()

    
        my_projects = [p for p in all_my_projects if p.status not in ['Cancelled', 'OnHold']]

        project_ids = [p.id for p in my_projects]

    
        doc_counts = []
        if project_ids:
            doc_counts = db.session.query(
            Document.project_id,
            func.sum(Document.status == 'Completed').label('done'),
            func.count(Document.id).label('total')
        ).filter(
            Document.project_id.in_(project_ids)
        ).group_by(Document.project_id).all()

    
        doc_map = {
        d.project_id: (int(d.done or 0), int(d.total or 0))
        for d in doc_counts
    }

    
        projects_with_counts = []
        for p in my_projects:
            done, total = doc_map.get(p.id, (0, 0))

            projects_with_counts.append({
            'project': p,
            'done_docs': done,
            'total_docs': total,
            'doc_pct': int(done / total * 100) if total > 0 else 0,
        })

    
        page = request.args.get('page', 1, type=int)
        per_page = 20
        total = len(projects_with_counts)
        start = (page - 1) * per_page

        data['projects'] = my_projects
        data['projects_with_counts'] = projects_with_counts[start:start+per_page]
        data['page'] = page
        data['per_page'] = per_page
        data['total_projects'] = total
        data['total_pages'] = (total + per_page - 1) // per_page

    
        data['queue'] = len(my_projects)

        data['new_projects'] = [
        p for p in my_projects
        if p.status == 'InProgress' and len(p.documents) == 0
    ]
        data['new_count'] = len(data['new_projects'])

        data['completed_projects'] = [
        p for p in my_projects
        if p.status in ['Completed', 'Closed']
    ]
        data['completed_count'] = len(data['completed_projects'])

    
        data['notifications'] = _hide_amount_notifs(
            Notification.query.filter_by(
                user_id=current_user.id,
                is_read=False
            ).order_by(Notification.created_at.desc()).limit(20).all()
        )
    elif role == 'documents_k':

        all_my_projects = Project.query.options(
        joinedload(Project.documents)
    ).filter_by(doc_staff_id=current_user.id).all()

        my_projects = [p for p in all_my_projects if p.status not in ['Cancelled', 'OnHold']]
        project_ids = [p.id for p in my_projects]

        doc_counts = []
        if project_ids:
            doc_counts = db.session.query(
            Document.project_id,
            func.sum(Document.status == 'Completed').label('done'),
            func.count(Document.id).label('total')
        ).filter(
            Document.project_id.in_(project_ids)
        ).group_by(Document.project_id).all()

        doc_map = {
        d.project_id: (int(d.done or 0), int(d.total or 0))
        for d in doc_counts
    }

        projects_with_counts = []
        for p in my_projects:
            done, total = doc_map.get(p.id, (0, 0))
            projects_with_counts.append({
            'project': p,
            'done_docs': done,
            'total_docs': total,
            'doc_pct': int(done / total * 100) if total > 0 else 0,
        })

        page = request.args.get('page', 1, type=int)
        per_page = 20
        total = len(projects_with_counts)
        start = (page - 1) * per_page

        data['projects'] = my_projects
        data['projects_with_counts'] = projects_with_counts[start:start+per_page]
        data['page'] = page
        data['per_page'] = per_page
        data['total_projects'] = total
        data['total_pages'] = (total + per_page - 1) // per_page
        data['queue'] = len(my_projects)
        data['new_projects'] = [
        p for p in my_projects
        if p.status == 'InProgress' and len(p.documents) == 0
    ]
        data['new_count'] = len(data['new_projects'])
        data['completed_projects'] = [
        p for p in my_projects if p.status in ['Completed', 'Closed']
    ]
        data['completed_count'] = len(data['completed_projects'])
        data['notifications'] = _hide_amount_notifs(
            Notification.query.filter_by(
                user_id=current_user.id, is_read=False
            ).order_by(Notification.created_at.desc()).limit(20).all()
        )
        
    # elif role == 'stocks':
    #     data['total_items'] = StockItem.query.filter_by(is_active=True).count()
    #     data['low_stock']   = StockItem.query.filter(
    #     StockItem.is_active == True,
    #     StockItem.current_qty <= StockItem.reorder_level
    # ).all()
    #     data['low_count']   = len(data['low_stock'])
    #     data['recent_txns'] = (StockTransaction.query
    #                        .order_by(StockTransaction.created_at.desc())
    #                        .limit(10).all())
    #     data['categories']  = sorted({
    #     c[0] for c in db.session.query(StockItem.category)
    #     .filter_by(is_active=True).distinct()
    # })
    
    elif role == 'office':
        

        all_projects = Project.query.options(
    joinedload(Project.documents)
).filter(
    Project.status.notin_(['Cancelled', 'OnHold']),
    Project.doc_staff_id == current_user.id
).all()

        project_ids = [p.id for p in all_projects]

        doc_counts = []
        if project_ids:
            doc_counts = db.session.query(
            Document.project_id,
            func.sum(Document.status == 'Completed').label('done'),
            func.count(Document.id).label('total')
            ).filter(
            Document.project_id.in_(project_ids)
            ).group_by(Document.project_id).all()

        doc_map = {
        d.project_id: (int(d.done or 0), int(d.total or 0))
        for d in doc_counts
        }

        projects_with_counts = []
        for p in all_projects:
            done, total = doc_map.get(p.id, (0, 0))
            projects_with_counts.append({
            'project': p,
            'done_docs': done,
            'total_docs': total,
            'doc_pct': int(done / total * 100) if total > 0 else 0,
        })

        page = request.args.get('page', 1, type=int)
        per_page = 20
        total = len(projects_with_counts)
        start = (page - 1) * per_page

        data['projects'] = all_projects
        data['projects_with_counts'] = projects_with_counts[start:start + per_page]
        data['page'] = page
        data['per_page'] = per_page
        data['total_projects'] = total
        data['total_pages'] = (total + per_page - 1) // per_page
        data['queue'] = len(all_projects)
        data['new_projects'] = [
        p for p in all_projects
        if p.status == 'InProgress' and len(p.documents) == 0
        ]
        data['new_count'] = len(data['new_projects'])
        data['completed_projects'] = [
        p for p in all_projects if p.status in ['Completed', 'Closed']
        ]
        data['completed_count'] = len(data['completed_projects'])
        data['notifications'] = _hide_amount_notifs(
            Notification.query.filter_by(
                user_id=current_user.id, is_read=False
            ).order_by(Notification.created_at.desc()).limit(20).all()
        )
    elif role == 'payments':
        money_projects = (Project.query
            .filter(Project.status.notin_(['Cancelled', 'OnHold']))
            .options(joinedload(Project.subsidy),
                     selectinload(Project.expenses),
                     selectinload(Project.waivers),
                     selectinload(Project.payments),
                     selectinload(Project.payment_excesses),
                     selectinload(Project.adjustments_in))
            .all())
        data['total_collected'] = sum(p.effective_collected for p in money_projects)
        data['total_pending']   = sum(p.pending_amount for p in money_projects)
        data['projects']        = Project.query.filter(
            Project.status.notin_(['Closed', 'Cancelled', 'OnHold'])).paginate(
            page=request.args.get('page', 1, type=int), per_page=20, error_out=False)
        data['excess_pending'], data['excess_pending_total'] = _pending_excess_settlements()

    elif role == 'onsite':
        
        data['projects'] = (Project.query
            .options(
                joinedload(Project.onsite_progress),
                joinedload(Project.materials),
                joinedload(Project.customer),
                joinedload(Project.payments),       
                joinedload(Project.coordinator),       
            )
            .filter(Project.status.in_(['InProgress','Delayed','Lead','Created']),
                Project.work_category != 'Outside')
            .order_by(Project.updated_at.desc())
            .all())
        data['workers'] = Worker.query.filter_by(is_active=True).all()
        data['tasks']   = Notification.query.filter_by(
            user_id=current_user.id, notif_type='task', is_read=False).order_by(
            Notification.created_at.desc()).all()

    elif role == 'service':
        # blocks = _active_blocks()
        # Keep the Service Dashboard stats aligned with Service Management.
        # Upcoming is counted only once per project, using that project's
        # next actionable service visit (first visit not Completed/Skipped).
        refresh_service_statuses()

        pending  = AppInstallation.query.filter_by(status='Pending').all()
        scheduled = AppInstallation.query.filter_by(status='Scheduled').all()

        data['installs']        = pending
        data['scheduled']       = scheduled
        data['pending_count']   = len(pending)
        data['scheduled_count'] = len(scheduled)
        data['completed']       = AppInstallation.query.filter_by(status='Completed').count()

        # Same eligible project set used by Service Management.
        has_service = (db.session.query(Project.id)
            .join(ServiceRecord, ServiceRecord.project_id == Project.id)
            .filter(Project.status.notin_(['Cancelled']))
            .distinct()
            .subquery())

        service_projects = (Project.query
            .options(
                joinedload(Project.customer),
                joinedload(Project.subsidy),
                joinedload(Project.bank_excess),
                selectinload(Project.payments),
                selectinload(Project.expenses),
                selectinload(Project.waivers),
                selectinload(Project.payment_excesses),
            )
            .filter(Project.id.in_(has_service))
            .all())

        eligible_service_projects = [
            p for p in service_projects
            if p.status not in ('Cancelled', 'OnHold')
            and p.work_category != 'Outside'
            # and not _block_for(p, blocks)
            and (p.pending_amount <= 0 or p.status == 'Closed')
        ]

        eligible_ids = [p.id for p in eligible_service_projects]

        service_records = (ServiceRecord.query
            .filter(ServiceRecord.project_id.in_(eligible_ids))
            .order_by(ServiceRecord.project_id, ServiceRecord.visit_number)
            .all()) if eligible_ids else []

        records_by_project = {}
        for rec in service_records:
            records_by_project.setdefault(rec.project_id, []).append(rec)

        # Count each service status the same way Service Management does.
        data['service_stats'] = {
            'projects':  len(eligible_service_projects),
            'overdue':   sum(1 for r in service_records if r.status == 'Overdue'),
            'due':       sum(1 for r in service_records if r.status == 'Due'),
            'completed': sum(1 for r in service_records if r.status == 'Completed'),
            'skipped':   sum(1 for r in service_records if r.status == 'Skipped'),
            'upcoming':  0,
        }

        # Upcoming = one count per project, based on its very next
        # non-completed/non-skipped visit. Locked next visits are excluded.
        for pid, records in records_by_project.items():
            annotated = _annotate_service_records(records)
            next_rec = next(
                (r for r in records if r.status not in ('Completed', 'Skipped')),
                None
            )
            if not next_rec:
                continue

            next_locked = next(
                (a['locked'] for a in annotated if a['rec'] is next_rec),
                False
            )

            if next_rec.status == 'Upcoming' and not next_locked:
                data['service_stats']['upcoming'] += 1

    return render_template('dashboard.html', data=data)
@app.route('/onsite')
@login_required
@roles_required('admin', 'onsite', 'director')
def onsite_board():

    projects = (Project.query
        .options(
            joinedload(Project.onsite_progress),
            joinedload(Project.materials),
            joinedload(Project.customer),
            joinedload(Project.payments),
            joinedload(Project.coordinator),
        )
        .filter(
            Project.status.in_(['InProgress', 'Delayed', 'Lead', 'Created']),
            Project.work_category != 'Outside'
        )
        .order_by(Project.updated_at.desc())
        .all())

    return render_template('onsite_dashboard.html', data={'projects': projects})

# ─────────────────────────────────────────────────────────────────────────────
# PROJECTS
# ─────────────────────────────────────────────────────────────────────────────
from sqlalchemy import case,cast,Integer
@app.route('/projects')
@login_required
def projects():
    status_filter   = request.args.get('status', '')
    search          = _clean(request.args.get('q', ''), 100)
    consumer_search = _clean(request.args.get('consumer_no', ''), 50)
    phone_search    = _clean(request.args.get('phone', ''), 20)
    view_all        = request.args.get('view') == 'all'
    page            = request.args.get('page', 1, type=int)
    q = (Project.query
         .filter(Project.is_deleted == False)
         .join(Customer)
         .outerjoin(ConnectionDetails, ConnectionDetails.project_id == Project.id))
    if current_user.role == 'coordinator':
        q = q.filter(Project.coordinator_id == current_user.id)
    if current_user.role == 'documents_k':
        q = q.filter(Project.doc_staff_id == current_user.id)
    if current_user.role == 'documents' and not view_all:
        q = q.filter(Project.doc_staff_id == current_user.id)
    if status_filter:
        q = q.filter(Project.status == status_filter, Project.work_category != 'Outside')
    if search:
        q = q.filter(
            Customer.name.ilike(f'%{search}%') |
            Project.project_code.ilike(f'%{search}%')
        )
    if consumer_search:
        q = q.filter(ConnectionDetails.consumer_number.ilike(f'%{consumer_search}%'))
    if phone_search:
        digits = re.sub(r'\D', '', phone_search)
        if len(digits) > 10:                      # handles +91 / 0 prefixes
            digits = _clean_phone(phone_search)
        if digits:
            q = q.filter(db.or_(
            Customer.phone.like(f'%{digits}%'),
            Customer.alt_phone.like(f'%{digits}%'),
        ))
    if current_user.role == 'admin':
        q = q.order_by(Project.updated_at.desc())
    else:
        q = q.order_by(cast(Project.project_code, Integer).desc())

    pagination = q.paginate(page=page, per_page=50, error_out=False)
    project_ids_on_page = [p.id for p in pagination.items]

    pending_pay_excess_ids = set(
    r[0] for r in db.session.query(PaymentExcess.project_id)
    .filter(PaymentExcess.project_id.in_(project_ids_on_page),
            PaymentExcess.status == 'Pending')
    .distinct().all()
    ) if project_ids_on_page else set()

    pending_bank_excess_ids = set(
    r[0] for r in db.session.query(BankExcessReturn.project_id)
    .filter(BankExcessReturn.project_id.in_(project_ids_on_page),
            BankExcessReturn.returned == False)
    .distinct().all()
    ) if project_ids_on_page else set()

    pending_excess_ids = (pending_pay_excess_ids | pending_bank_excess_ids) if _can_see_amounts() else set()
    return render_template('projects.html', projects=pagination.items, pagination=pagination,
                       status_filter=status_filter, search=search,
                       consumer_search=consumer_search,phone_search=phone_search,
                       pending_excess_ids=pending_excess_ids,
                       view_all=view_all)
from sqlalchemy.exc import IntegrityError

COMMISSION_RATES = {3.0: 10000, 5.0: 15000}          # inverter kW -> default commission
COMMISSION_PROJECT_ROLES = ('admin', 'director', 'finance')

COMMISSION_ALLWORKS_ROLES = ('admin', 'finance')


def _can_see_commission():
    return current_user.is_authenticated and current_user.role in COMMISSION_ALLWORKS_ROLES


def _project_commission_total(p):
    """Total commission on one project. A commission shared by several
    projects is split equally, same as _project_commission_summary."""
    return round(sum(float(c.amount or 0) / (len(c.projects) or 1)
                     for c in p.commissions), 2)

def default_commission(kw):
    try:
        return COMMISSION_RATES.get(round(float(kw), 1), 0)
    except (TypeError, ValueError):
        return 0
def _suggested_commission(p):
    """Commission to be paid by default (kW-based). Zero until a payment is recorded."""
    if not p.payments:
        return 0
    return default_commission(p.inverter_capacity_kw)

def _project_commission_summary(proj):
    """Commission for ONE project: total, paid (before/after closure), pending.
    A commission shared by several projects is split equally between them.
    TDS counts as settled, same as in the ledger."""
    total = sum(float(c.amount or 0) / (len(c.projects) or 1) for c in proj.commissions)

    pays = (CoordinatorPayment.query
            .filter_by(project_id=proj.id)
            .order_by(CoordinatorPayment.payment_date).all())
    closed_on = proj.closed_at.date() if proj.closed_at else None

    before = after = 0.0
    for p in pays:
        amt = float(p.amount or 0) + float(p.tds_amount or 0)
        if closed_on and p.payment_date > closed_on:
            after += amt
        else:
            before += amt

    paid = round(before + after, 2)
    return {
        'total': round(total, 2),
        'paid': paid,
        'before': round(before, 2),
        'after': round(after, 2),
        'pending': round(max(0.0, total - paid), 2),
        'closed_on': closed_on,
        'payments': pays,
    }
@app.route('/projects/new', methods=['GET', 'POST'])
@login_required
@roles_required('coordinator', 'admin', 'documents', 'office', 'documents_k', 'director')
@limiter.limit('30 per minute')
def new_project():
    coordinators = User.query.filter(
        User.role.in_(['coordinator', 'director'])
    ).order_by(User.full_name).all()
    customers         = Customer.query.order_by(Customer.name).all()
    doc_staff         = User.query.filter_by(role='documents', is_active=True).all()
    office            = User.query.filter_by(role='office').all()
    documents_k       = User.query.filter_by(role='documents_k').all()
    suggested_code    = next_project_code()
    other_coord_names = _get_other_coord_names()

    def _render(form_data=None):
        return render_template('new_project.html', customers=customers,
                               doc_staff=doc_staff, suggested_code=suggested_code,
                               coordinators=coordinators, office=office,
                               documents_k=documents_k,
                               other_coord_names=other_coord_names,
                               form_data=form_data)

    if request.method == 'POST':
        raw_structure = request.form.get('structure_capacity_kw', '').strip()
        structure_kw  = _safe_float(raw_structure) if raw_structure else None

        manual_code = (_clean(request.form.get('project_code', ''), 20)
                       if current_user.role == 'admin' else '')

        work_category = (request.form.get('work_category')
                         if request.form.get('work_category') in ('Installation', 'Outside')
                         else 'Installation')
        is_outside = (work_category == 'Outside')

        # ── Required-field validation ────────────────────────────────────
        cust_id = request.form.get('customer_id')
        missing = []
        if not cust_id:
            if not _clean_phone(_clean(request.form.get('phone', ''), 20)):
                missing.append('Phone')
            if not _clean(request.form.get('place', ''), 120):
                missing.append('Place')
            if not re.fullmatch(r'\d{6}', _clean(request.form.get('pincode', ''), 10)):
                missing.append('Pincode (6 digits)')
        roof_type_val = request.form.get('roof_type') or ''
        if not is_outside:
            if not roof_type_val:
                missing.append('Roof type')
            elif roof_type_val == 'Other' and not _clean(request.form.get('roof_type_other', ''), 60):
                missing.append('Roof type (other)')
        if not is_outside and _safe_float(request.form.get('total_amount')) <= 0:
            missing.append('Contract amount')
        raw_coord_check = request.form.get('coordinator_id') or ''
        if not raw_coord_check or (raw_coord_check == '__other__'
                                   and not _clean(request.form.get('coordinator_name_other', ''), 120)):
            missing.append('Coordinator')
        if missing:
            flash('Required: ' + ', '.join(missing) + '.', 'danger')
            return _render(_build_form_data())

        if manual_code and Project.query.filter_by(project_code=manual_code).first():
            flash(f'MNRE number {manual_code} is already registered.', 'danger')
            return _render(_build_form_data())

        if not cust_id:
            raw_phone     = _clean(request.form.get('phone', ''), 20)
            raw_alt_phone = _clean(request.form.get('alt_phone', ''), 20)
            raw_email     = _clean(request.form.get('email', ''), 120)

            phone_clean     = _clean_phone(raw_phone)
            alt_phone_clean = _clean_phone(raw_alt_phone)

            if raw_phone and not _validate_phone(phone_clean):
                flash('Phone number must be a valid 10-digit number.', 'danger')
                return _render(_build_form_data())
            if raw_alt_phone and not _validate_phone(alt_phone_clean):
                flash('Alternate phone number must be a valid 10-digit number.', 'danger')
                return _render(_build_form_data())
            if raw_email and not _validate_email_format(raw_email):
                flash('Please enter a valid email address.', 'danger')
                return _render(_build_form_data())

            # ── Block duplicate customer phone numbers ──────────────
            if phone_clean:
                existing_cust = Customer.query.filter_by(phone=phone_clean).first()
                if existing_cust:
                    flash(
                        f'Phone number {phone_clean} is already registered to customer '
                        f'"{existing_cust.name}". Please search for the existing customer '
                        f'instead of creating a duplicate entry.',
                        'danger'
                    )
                    return _render(_build_form_data())

            cust = Customer(
                name       = _clean(request.form.get('customer_name', ''), 120),
                phone      = phone_clean or None,
                alt_phone  = alt_phone_clean or None,
                email      = raw_email or None,
                house_name = _clean(request.form.get('house_name', ''), 120) or None,
                place      = _clean(request.form.get('place', ''), 120) or None,
                post       = _clean(request.form.get('post', ''), 120) or None,
                pincode    = _clean(request.form.get('pincode', ''), 10) or None,
                village    = _clean(request.form.get('village', ''), 120) or None,
                district   = _clean(request.form.get('district', ''), 80) or None,
                taluk      = _clean(request.form.get('taluk', ''), 120) or None,
                sub_co     = request.form.get('sub_co', '').strip() or None,
            )
            _apply_aadhaar_address(cust, request.form)

            try:
                with db.session.begin_nested():
                    db.session.add(cust)
                    db.session.flush()
            except IntegrityError:
                db.session.rollback()
                flash('That phone number was just registered by another request. '
                      'Please search for the existing customer instead.', 'danger')
                return _render(_build_form_data())
            cust_id = cust.id

        # Resolve coordinator
        raw_coord_id     = request.form.get('coordinator_id') or ''
        coord_name_other = _clean(request.form.get('coordinator_name_other', ''), 120)

        if raw_coord_id == '__other__':
            resolved_coord_id   = None
            resolved_coord_name = _normalize_coord_name(coord_name_other) or None
        else:
            resolved_coord_id   = int(raw_coord_id) if raw_coord_id else None
            resolved_coord_name = None

        notes_val = _clean(request.form.get('notes', ''), 2000)

        def _make_project(pcode):
            return Project(
                project_code          = pcode,
                customer_id           = cust_id,
                inverter_capacity_kw  = _safe_float(request.form.get('inverter_capacity_kw')),
                panel_capacity_kw     = _safe_float(request.form.get('panel_capacity_kw')),
                structure_capacity_kw = structure_kw,
                project_type          = request.form['project_type'],
                status                = 'InProgress',
                stage                 = 'Documentation',
                project_subtype       = request.form.get('project_subtype') or None,
                total_amount          = _safe_float(request.form.get('total_amount', 0)),
                coordinator_id        = resolved_coord_id,
                doc_staff_id          = request.form.get('doc_staff_id') or None,
                notes                 = notes_val,
                roof_type             = request.form.get('roof_type') or None,
                roof_type_other       = _clean(request.form.get('roof_type_other', ''), 60) or None,
                inverter_type         = request.form.get('inverter_type') or None,
                coordinator_name      = resolved_coord_name,
                work_category         = work_category,
            )

        proj = None
        if manual_code:
            try:
                with db.session.begin_nested():
                    proj = _make_project(manual_code)
                    db.session.add(proj)
                    db.session.flush()
            except IntegrityError:
                proj = None
                flash(f'MNRE number {manual_code} was just taken by another project. '
                      'Please pick a different number.', 'danger')
                return _render(_build_form_data())
        else:
            candidate = next_project_code() or '1781'
            for _attempt in range(20):
                try:
                    with db.session.begin_nested():
                        proj = _make_project(candidate)
                        db.session.add(proj)
                        db.session.flush()
                    break
                except IntegrityError:
                    proj = None
                    candidate = str(int(candidate) + 1)
            if proj is None:
                db.session.rollback()
                flash('Could not assign an MNRE number — please try again.', 'danger')
                return _render(_build_form_data())

        log_action(proj.id, 'Project created', new_val='Created')
        _save_brands(proj, request.form)

        geo_photo    = request.files.get('geo_photo_1')
        maps_url_raw = _clean(request.form.get('maps_url', ''), 500)
        has_photo    = False
        if (geo_photo and geo_photo.filename) or maps_url_raw:
            tag = ProjectGeoTag(project_id=proj.id, uploaded_by=current_user.id,
                                uploaded_at=datetime.utcnow())
            if geo_photo and geo_photo.filename:
                ext = os.path.splitext(geo_photo.filename)[1].lower()
                if ext in ('.jpg', '.jpeg', '.png'):
                    os.makedirs(GEO_UPLOAD_DIR, exist_ok=True)
                    fname = f'{proj.project_code}_site_{int(datetime.utcnow().timestamp())}{ext}'
                    fpath = os.path.join(GEO_UPLOAD_DIR, fname)
                    geo_photo.save(fpath)
                    tag.site_photo_path = fpath
                    tag.site_photo_uploaded_by = current_user.id
                    tag.site_photo_uploaded_at = datetime.utcnow()
                    has_photo = True
                else:
                    flash('Site photo 1 must be JPG or PNG — photo was skipped.', 'warning')
            if maps_url_raw:
                tag.maps_url = maps_url_raw
                lat, lng = parse_gmaps_coords(maps_url_raw)
                if lat is not None:
                    tag.latitude, tag.longitude, tag.has_gps = lat, lng, True
                else:
                    flash('Maps link saved, but coordinates could not be read from it.', 'warning')
            db.session.add(tag)
            log_action(proj.id, 'Pre-work site photo/location added at project creation',
                       new_val='Photo' if has_photo else 'Location only')

        extra_count = 0
        for idx, field_name in enumerate(('geo_photo_2', 'geo_photo_3'), start=2):
            f = request.files.get(field_name)
            if _save_extra_site_photo(proj.id, f, proj.project_code, idx):
                extra_count += 1
        if extra_count:
            log_action(proj.id, f'{extra_count} additional site photo(s) added at project creation')
        wo_file = request.files.get('work_order')
        if wo_file and wo_file.filename:
            ok, msg, _ = _store_work_order(proj, wo_file)
            if ok:
                log_action(proj.id, 'Signed work order uploaded at project creation',
                           new_val=wo_file.filename)
            else:
                flash(f'Work order not saved: {msg}', 'warning')

        if proj.doc_staff_id:
            create_notification(
                proj.doc_staff_id, proj.id,
                f'You have been assigned to {proj.project_code}-{proj.customer.name} '
                f'({proj.project_type}, {proj.inverter_capacity_kw} kW).', 'task',
            )
        if proj.work_category != 'Outside':
            if proj.project_type == 'Cash':
                notify_onsite_team(
                    proj.id,
                    f'New cash work: {proj.project_code} — {proj.customer.name} '
                    f'({proj.inverter_capacity_kw} kW). Assigned by {current_user.full_name}.',
                    'task')
            elif proj.project_type == 'Loan':
                notify_onsite_team(
                    proj.id,
                    f'New loan work: {proj.project_code} — {proj.customer.name} '
                    f'({proj.inverter_capacity_kw} kW). Awaiting first bank payment before site work begins.',
                    'info')

        db.session.commit()
        flash(f'Project {proj.project_code} created successfully!', 'success')
        return redirect(url_for('project_detail', pid=proj.id))

    return _render()
@app.route('/projects/<int:pid>/edit', methods=['GET', 'POST'])
@login_required
@roles_required('admin', 'coordinator', 'documents','office','documents_k','director')
def edit_project(pid):
    proj = Project.query.get_or_404(pid)

    if current_user.role == 'coordinator' and proj.coordinator_id != current_user.id:
        flash('You can only edit your own projects.', 'danger')
        return redirect(url_for('project_detail', pid=pid))
    if current_user.role in ('documents','documents_k') and proj.doc_staff_id != current_user.id:
        flash('You can only edit projects assigned to you.', 'danger')
        return redirect(url_for('project_detail', pid=pid))
    if proj.status in ('Cancelled', 'Closed') and current_user.role != 'admin':
        flash('Cancelled or closed projects cannot be edited.', 'danger')
        return redirect(url_for('project_detail', pid=pid))

    doc_staff    = User.query.filter_by(role='documents',   is_active=True).all()
    coordinators = User.query.filter(
    User.role.in_(['coordinator', 'director']),
    User.is_active == True
).order_by(User.full_name).all()
    office = User.query.filter_by(role='office',is_active=True).all()
    documents_k=User.query.filter_by(role='documents_k',is_active=True).all()
    other_coord_names = _get_other_coord_names()         

    if request.method == 'POST':
        old_type     = proj.project_type
        old_subtype  = proj.project_subtype
        old_inverter_type = proj.inverter_type
        old_loan_sub = proj.loan_subtype
        old_amount   = float(proj.total_amount or 0)
        old_inverter_capacity_kw  = proj.inverter_capacity_kw
        old_panel_capacity_kw     = proj.panel_capacity_kw
        old_structure_capacity_kw = proj.structure_capacity_kw
        old_type     = proj.project_type
        old_subtype  = proj.project_subtype
        old_inverter_type = proj.inverter_type
        old_loan_sub = proj.loan_subtype
        old_amount   = float(proj.total_amount or 0)

        new_type     = request.form['project_type']
        new_subtype  = request.form.get('project_subtype') or None
        # new_loan_sub = request.form.get('loan_subtype') or None
        if current_user.role == 'coordinator':
            new_amount = float(proj.total_amount or 0)
        elif not _can_see_amounts():
            # docs staff: write-once. They may fill it only if it was never set.
            posted = _safe_float(request.form.get('total_amount'))
            new_amount = old_amount if old_amount > 0 else posted
        else:
            new_amount = _safe_float(request.form.get('total_amount'))

        proj.inverter_capacity_kw = _safe_float(request.form.get('inverter_capacity_kw'))
        proj.panel_capacity_kw    = _safe_float(request.form.get('panel_capacity_kw'))
        raw_structure = request.form.get('structure_capacity_kw', '').strip()
        proj.structure_capacity_kw = _safe_float(raw_structure) if raw_structure else None 
        proj.project_type         = new_type
        proj.project_subtype      = new_subtype
        # proj.loan_subtype         = new_loan_sub
        proj.total_amount         = new_amount
        proj.notes                = _clean(request.form.get('notes', ''), 2000)
        proj.roof_type=request.form.get('roof_type') or None
        proj.roof_type_other = _clean(request.form.get('roof_type_other', ''), 60) or None
        proj.inverter_type = request.form.get('inverter_type') or None
        changes = []
        capacity_changes = []
        if old_inverter_capacity_kw != proj.inverter_capacity_kw:
            capacity_changes.append(
                f'Inverter capacity: {old_inverter_capacity_kw or 0} kW → {proj.inverter_capacity_kw or 0} kW'
            )
        if old_panel_capacity_kw != proj.panel_capacity_kw:
            capacity_changes.append(
            f'Panel capacity: {old_panel_capacity_kw or 0} kW → {proj.panel_capacity_kw or 0} kW'
            )
        if old_structure_capacity_kw != proj.structure_capacity_kw:
            capacity_changes.append(
            f'Structure capacity: {old_structure_capacity_kw or 0} kW → {proj.structure_capacity_kw or 0} kW'
            )

        if capacity_changes:
            onsite_users = User.query.filter_by(role='onsite', is_active=True).all()
            for u in onsite_users:
                create_notification(
            u.id, pid,
            f'{proj.project_code} — {proj.customer.name}: Capacity details updated '
            f'by {current_user.full_name}. {", ".join(capacity_changes)}.',
            'info'
        )

        if current_user.role == 'admin':
            new_created_at = request.form.get('created_at_override')
            if new_created_at:
                try:
                    proj.created_at=datetime.fromisoformat(new_created_at)
                except ValueError:
                    flash('Invalid data format for Created At.','danger')
            new_code = _clean(request.form.get('project_code', ''), 20)
            if new_code and new_code != proj.project_code:
                if Project.query.filter(Project.project_code == new_code, Project.id != pid).first():
                    flash('That MNRE number is already in use.', 'danger')
                    return redirect(url_for('edit_project', pid=pid))
                changes.append(f'MNRE: {proj.project_code} → {new_code}')
                proj.project_code = new_code

        # ── Work category override — admin, documents, office ─────────────
        if current_user.role in ('admin', 'documents', 'office'):
            new_work_category = request.form.get('work_category')
            if new_work_category in ('Installation', 'Outside') and new_work_category != proj.work_category:
                changes.append(f'Work category: {proj.work_category} → {new_work_category}')
                proj.work_category = new_work_category
                if new_work_category == 'Outside':
                    # Outside-work projects don't have a service schedule
                    ServiceRecord.query.filter_by(project_id=pid).delete()

        if current_user.role in ('admin','documents','office','documents_k'):
            raw_phone     = _clean(request.form.get('customer_phone', ''), 20)
            raw_alt_phone = _clean(request.form.get('customer_alt_phone', ''), 20)
            raw_email     = _clean(request.form.get('customer_email', ''), 120)

            phone_clean     = _clean_phone(raw_phone)
            alt_phone_clean = _clean_phone(raw_alt_phone)

            if raw_phone and not _validate_phone(phone_clean):
                flash('Phone number must be a valid 10-digit number.', 'danger')
                return redirect(url_for('edit_project', pid=pid))
            if raw_alt_phone and not _validate_phone(alt_phone_clean):
                flash('Alternate phone number must be a valid 10-digit number.', 'danger')
                return redirect(url_for('edit_project', pid=pid))
            if raw_email and not _validate_email_format(raw_email):
                flash('Please enter a valid email address.', 'danger')
                return redirect(url_for('edit_project', pid=pid))

            proj.customer.name       = _clean(request.form.get('customer_name', proj.customer.name), 120)
            proj.customer.phone      = phone_clean or None
            proj.customer.alt_phone  = alt_phone_clean or None     # ← NEW
            proj.customer.email      = raw_email or None
            proj.customer.house_name = _clean(request.form.get('customer_house_name', ''), 120) or None
            proj.customer.place      = _clean(request.form.get('customer_place', ''), 120) or None
            proj.customer.post       = _clean(request.form.get('customer_post', ''), 120) or None
            proj.customer.pincode    = _clean(request.form.get('customer_pincode', ''), 10) or None
            proj.customer.village    = _clean(request.form.get('customer_village', ''), 120) or None
            proj.customer.district   = _clean(request.form.get('customer_district', ''), 80) or None
            proj.customer.taluk      = _clean(request.form.get('customer_taluk', ''), 120) or None
            proj.customer.sub_co     = request.form.get('customer_sub_co', '').strip() or None
            _apply_aadhaar_address(proj.customer, request.form)
    
            new_stage  = request.form.get('stage')
            new_status = request.form.get('status')
            if new_stage and new_stage != proj.stage:
                changes.append(f'Stage: {proj.stage} → {new_stage}')
                proj.stage = new_stage
                proj.staged_changed_at = datetime.utcnow()
            if new_status and new_status != proj.status:
                changes.append(f'Status: {proj.status} → {new_status}')
                proj.status = new_status
                # ── NEW: create service schedule if it just became Completed/Closed ──
                if proj.status in ('Completed', 'Closed') and proj.work_category != 'Outside':
                    create_service_schedule(proj)
            if 'coordinator_id' in request.form:
                raw_coord_id     = request.form.get('coordinator_id') or None
                coord_name_other = _clean(request.form.get('coordinator_name_other', ''), 120)

                if raw_coord_id == '__other__':
                    if proj.coordinator_id:
                        old_coord = proj.coordinator
                        create_notification(old_coord.id, pid,
                            f'You have been unassigned as coordinator from {proj.project_code} — {proj.customer.name}.', 'info')
                        changes.append(f'Coordinator: {old_coord.full_name} → {coord_name_other}')
                        proj.coordinator_id = None
                    proj.coordinator_name = _normalize_coord_name(coord_name_other) or None   # ← changed

                elif raw_coord_id:
                    new_coord_id = int(raw_coord_id)
                    if proj.coordinator_id != new_coord_id:
                        old_coord = proj.coordinator
                        new_coord = User.query.get(new_coord_id)
                        if old_coord:
                            create_notification(old_coord.id, pid,
                            f'You have been unassigned as coordinator from {proj.project_code} — {proj.customer.name}.', 'info')
                        if new_coord:
                            create_notification(new_coord_id, pid,
                            f'You have been assigned as coordinator for {proj.project_code} — {proj.customer.name}.', 'task')
                            changes.append(
                            f'Coordinator: {old_coord.full_name if old_coord else "None"} → '
                            f'{new_coord.full_name if new_coord else "None"}'
                            )
                        proj.coordinator_id = new_coord_id
                        proj.coordinator_name = None
                elif raw_coord_id == '__clear__':          
                    if proj.coordinator_id:
                        old_coord = proj.coordinator
                        create_notification(old_coord.id, pid,
                            f'You have been unassigned as coordinator from {proj.project_code} — {proj.customer.name}.', 'info')
                        changes.append(f'Coordinator: {old_coord.full_name} → None')
                    proj.coordinator_id = None
                    proj.coordinator_name = None

        if new_amount > float(proj.collected_amount or 0):
            if proj.status == 'Completed' and proj.stage == 'Payment':
                proj.status = 'InProgress'
        if 'doc_staff_id' in request.form:
            new_staff_id = request.form.get('doc_staff_id') or None
            if new_staff_id:
                new_staff_id = int(new_staff_id)
                old_staff    = proj.doc_staff
                if old_staff and old_staff.id != new_staff_id:
                    create_notification(old_staff.id, pid,
                    f'You have been unassigned from {proj.project_code} — {proj.customer.name}.', 'info')
                if proj.doc_staff_id != new_staff_id:
                    create_notification(new_staff_id, pid,
                    f'You have been assigned to {proj.project_code} — {proj.customer.name} '
                    f'({proj.project_type}, {proj.inverter_capacity_kw} kW).', 'task')
                proj.doc_staff_id = new_staff_id
            else:
                proj.doc_staff_id = None

        if old_type != new_type:
            changes.append(f'Type: {old_type} → {new_type}')
        if old_subtype != new_subtype:
            changes.append(f'Subtype: {old_subtype or "None"} → {new_subtype or "None"}')
        if old_inverter_type != proj.inverter_type:
           changes.append(f'Inverter type: {old_inverter_type or "None"} → {proj.inverter_type or "None"}')
        # if old_loan_sub != new_loan_sub:
        #     changes.append(f'Loan type: {old_loan_sub or "None"} → {new_loan_sub or "None"}')
        if abs(old_amount - new_amount) > 0.01:
            changes.append(f'Amount: ₹{old_amount:,.0f} → ₹{new_amount:,.0f}')

        if current_user.role in ('coordinator', 'admin') and changes and proj.doc_staff_id:
            shown = changes if _role_sees_amounts(proj.doc_staff.role) \
                    else [c for c in changes if not c.startswith('Amount:')]
            if shown:
                create_notification(proj.doc_staff_id, pid,
                    f'{proj.project_code} — {proj.customer.name}: Project details edited '
                    f'by {current_user.full_name}. Changes: {", ".join(shown)}.', 'info')
        if current_user.role in ('documents','office','documents_k') and changes and proj.coordinator_id:
            create_notification(proj.coordinator_id, pid,
                f'{proj.project_code} — {proj.customer.name}: Project details edited '
                f'by {current_user.full_name} (docs). Changes: {", ".join(changes)}.', 'info')

        if abs(old_amount - new_amount) > 0.01:
            pending        = new_amount - float(proj.collected_amount or 0)
            payments_users = User.query.filter_by(role='payments', is_active=True).all()
            for u in payments_users:
                msg = (
                    f'{proj.project_code} — {proj.customer.name}: Contract amount revised '
                    f'from ₹{old_amount:,.0f} to ₹{new_amount:,.0f} by {current_user.full_name}. '
                    + (f'Outstanding: ₹{pending:,.0f}.' if pending > 0
                       else f'Already collected ₹{float(proj.collected_amount or 0):,.0f}.')
                )
                create_notification(u.id, pid, msg, 'task' if pending > 0 else 'info')
        # ── Connection details (inline save) ──────────────────────────────────
        
        if 'connection_type' in request.form:
            cd = proj.connection_details or ConnectionDetails(project_id=pid)
            cd.connection_type = request.form.get('connection_type') or None
            cd.category = request.form.get('category') or None
            cd.consumer_number = _clean(request.form.get('consumer_number', ''), 50) or None
            cd.kseb_section = _clean(request.form.get('kseb_section', ''), 100) or None
            ownership_needed           = 'ownership_change_needed' in request.form
            cd.ownership_change_needed = ownership_needed
            cd.ownership_change_status = (
            request.form.get('ownership_change_status', 'Pending')
            if ownership_needed else 'Not Required'
            )
            load_needed              = 'load_clearance_needed' in request.form
            cd.load_clearance_needed = load_needed
            cd.load_clearance_status = (
                request.form.get('load_clearance_status', 'Pending')
            if load_needed else 'Not Required'
            )
            cd.notes      = _clean(request.form.get('cd_notes', ''), 500)
            cd.updated_by = current_user.id
            if not cd.id:
                db.session.add(cd)
        
        # ── Optional PRE-WORK site photo / location update ────────────────
        geo_photo    = request.files.get('geo_photo_1')   # ← was 'geo_photo'
        maps_url_raw = _clean(request.form.get('maps_url', ''), 500)
        if (geo_photo and geo_photo.filename) or maps_url_raw:
            tag = proj.geo_tag or ProjectGeoTag(project_id=pid)
            if geo_photo and geo_photo.filename:
                ext = os.path.splitext(geo_photo.filename)[1].lower()
                if ext in ('.jpg', '.jpeg', '.png'):
                    if tag.site_photo_path and os.path.isfile(tag.site_photo_path):
                        try:
                            os.remove(tag.site_photo_path)
                        except OSError:
                            pass
                    os.makedirs(GEO_UPLOAD_DIR, exist_ok=True)
                    fname = f'{proj.project_code}_site_{int(datetime.utcnow().timestamp())}{ext}'
                    fpath = os.path.join(GEO_UPLOAD_DIR, fname)
                    geo_photo.save(fpath)
                    tag.site_photo_path = fpath
                    tag.site_photo_uploaded_by = current_user.id
                    tag.site_photo_uploaded_at = datetime.utcnow()
                else:
                    flash('Site photo 1 must be JPG or PNG — photo was skipped.', 'warning')
            if maps_url_raw:
                tag.maps_url = maps_url_raw
                lat, lng = parse_gmaps_coords(maps_url_raw)
                if lat is not None:
                    tag.latitude, tag.longitude, tag.has_gps = lat, lng, True
                else:
                    flash('Maps link saved, but coordinates could not be read from it.', 'warning')
            tag.uploaded_by = current_user.id
            tag.uploaded_at = datetime.utcnow()
            if not tag.id:
                db.session.add(tag)
            log_action(pid, 'Pre-work site photo/location updated')

        # ── Additional site photos (2 & 3) ────────────────────────────────
        extra_count = 0
        for idx, field_name in enumerate(('geo_photo_2', 'geo_photo_3'), start=2):
            f = request.files.get(field_name)
            if _save_extra_site_photo(pid, f, proj.project_code, idx):
                extra_count += 1
        if extra_count:
            log_action(pid, f'{extra_count} additional site photo(s) added')
        old_wo_path = None
        wo_file = request.files.get('work_order')
        if wo_file and wo_file.filename:
            if not _wo_allowed(proj, write=True):
                flash('You cannot change the work order for this project.', 'danger')
            else:
                replacing = proj.work_order is not None
                ok, msg, old_wo_path = _store_work_order(proj, wo_file)
                if ok:
                    log_action(pid,'Signed work order replaced' if replacing else 'Signed work order uploaded',
                    new_val=wo_file.filename)
                else:
                    flash(f'Work order not saved: {msg}', 'warning')
        _save_brands(proj, request.form)
        log_action(pid, 'Project edited: ' + (', '.join(changes) if changes else 'details updated'))
        db.session.commit()
        _remove_file(old_wo_path)
        pending = new_amount - float(proj.collected_amount or 0)
        if pending > 0 and _can_see_amounts():
            flash(f'Project updated. Outstanding balance: ₹{pending:,.0f}.', 'success')
        else:
            flash('Project details updated successfully.', 'success')
        return redirect(url_for('project_detail', pid=pid))

    return render_template('edit_project.html', proj=proj,
                           doc_staff=doc_staff, coordinators=coordinators,office=office,
                           documents_k=documents_k,
                           other_coord_names=other_coord_names)

@app.route('/projects/<int:pid>/delete', methods=['POST'])
@login_required
@roles_required('admin')
def delete_project(pid):
    proj = Project.query.get_or_404(pid)
    if proj.is_deleted:
        flash('Project is already deleted.', 'warning')
        return redirect(url_for('project_detail', pid=pid))

    reason = _clean(request.form.get('reason', ''), 500)
    if not reason:
        flash('Please provide a reason for deletion.', 'danger')
        return redirect(url_for('project_detail', pid=pid))

    original_code = proj.project_code
    # Rename off the real MNRE number — the unique constraint on
    # project_code would otherwise block a new project from reusing it.
    freed_code = f'DEL-{original_code}-{int(datetime.utcnow().timestamp())}'

    proj.is_deleted     = True
    proj.deleted_at     = datetime.utcnow()
    proj.deleted_by     = current_user.id
    proj.deleted_reason = f'[Original MNRE: {original_code}] {reason}'
    proj.project_code   = freed_code

    log_action(pid, f'Project deleted by {current_user.full_name}. '
                     f'Original MNRE: {original_code}. Reason: {reason}',
               old_val=proj.status, new_val='Deleted')
    db.session.commit()
    flash(f'Project {original_code} has been deleted. '
          f'MNRE number {original_code} is now free for the next new project.', 'success')
    return redirect(url_for('projects'))

@app.route('/projects/<int:pid>/restore_deleted', methods=['POST'])
@login_required
@roles_required('admin')
def restore_deleted_project(pid):
    proj = Project.query.execution_options(include_deleted=True).filter_by(id=pid).first()
    if proj is None:
        abort(404)
    if not proj.is_deleted:
        flash('Project is not deleted.', 'warning')
        return redirect(url_for('deleted_projects'))

    reason = _clean(request.form.get('reason', ''), 500)

    # Recover the original MNRE number if nobody has taken it since.
    restored_code = proj.project_code
    m = re.match(r'^DEL-(.+)-\d+$', proj.project_code)
    if m:
        candidate = m.group(1)
        taken = Project.query.execution_options(include_deleted=True).filter(
            Project.project_code == candidate, Project.id != pid
        ).first()
        if not taken:
            restored_code = candidate

    proj.project_code   = restored_code
    proj.is_deleted     = False
    proj.deleted_at     = None
    proj.deleted_by     = None
    proj.deleted_reason = None

    log_action(pid, f'Project restored from deletion by {current_user.full_name}. '
                     f'Reason: {reason or "Not provided"}',
               old_val='Deleted', new_val=proj.status)
    db.session.commit()
    flash(f'Project {proj.project_code} has been restored.'
          + ('' if restored_code == (m.group(1) if m else proj.project_code)
             else ' Note: original MNRE number was already reused by another project, kept the deletion-tagged code.'),
          'success')
    return redirect(url_for('deleted_projects'))

@app.route('/admin/deleted_projects')
@login_required
@roles_required('admin')
def deleted_projects():
    projects = (Project.query
                .execution_options(include_deleted=True)
                .filter_by(is_deleted=True)
                .order_by(Project.deleted_at.desc())
                .all())
    return render_template('deleted_projects.html', projects=projects)
@app.route('/projects/<int:pid>/geo_tag/delete_photo', methods=['POST'])
@login_required
@roles_required('admin', 'onsite', 'coordinator', 'documents', 'office', 'documents_k', 'director')
def delete_geo_photo(pid):
    tag = ProjectGeoTag.query.filter_by(project_id=pid).first()
    if tag and tag.photo_path:
        if os.path.isfile(tag.photo_path):
            try:
                os.remove(tag.photo_path)
            except OSError:
                pass
        tag.photo_path = None
        log_action(pid, 'Site photo removed')
        db.session.commit()
        flash('Site photo removed.', 'success')
    else:
        flash('No site photo to remove.', 'warning')
    return redirect(request.referrer or url_for('project_detail', pid=pid))


@app.route('/projects/<int:pid>/geo_tag/delete_location', methods=['POST'])
@login_required
@roles_required('admin', 'onsite', 'coordinator', 'documents', 'office', 'documents_k', 'director')
def delete_geo_location(pid):
    tag = ProjectGeoTag.query.filter_by(project_id=pid).first()
    if tag and tag.has_gps:
        tag.latitude = None
        tag.longitude = None
        tag.has_gps = False
        tag.maps_url = None
        log_action(pid, 'Site location removed')
        db.session.commit()
        flash('Location removed.', 'success')
    else:
        flash('No location to remove.', 'warning')
    return redirect(url_for('edit_project', pid=pid))
@app.route('/projects/<int:pid>/site_visit', methods=['POST'])
@login_required
@roles_required('admin', 'coordinator','director')
def add_site_visit(pid):
    proj = Project.query.get_or_404(pid)
    if proj.status in ('Cancelled', 'OnHold'):
        flash('Cannot schedule a site visit for this project.', 'danger')
        return redirect(url_for('project_detail', pid=pid))
    if proj.site_visits:
        flash('A site visit has already been scheduled for this project.', 'warning')
        return redirect(url_for('project_detail', pid=pid))
    visit = SiteVisit(
        project_id     = pid,
        scheduled_date = date.fromisoformat(request.form['scheduled_date'])
                         if request.form.get('scheduled_date') else date.today(),
        conducted_by   = current_user.id,
        status         = 'Scheduled',
    )
    db.session.add(visit)
    log_action(pid, 'Site visit scheduled', new_val='Scheduled')
    db.session.commit()
    flash('Site visit scheduled.', 'success')
    return redirect(url_for('project_detail', pid=pid))


@app.route('/projects/<int:pid>/site_visit/<int:vid>/complete', methods=['POST'])
@login_required
@roles_required('admin', 'coordinator','director')
def complete_site_visit(vid, pid):
    visit              = SiteVisit.query.get_or_404(vid)
    visit.status       = 'Completed'
    visit.visited_date = date.fromisoformat(request.form['visited_date']) \
                         if request.form.get('visited_date') else date.today()
    visit.observations = _clean(request.form.get('observations', ''), 2000)
    log_action(pid, 'Site visit completed', new_val='Completed')
    db.session.commit()
    flash('Site visit marked complete.', 'success')
    return redirect(url_for('project_detail', pid=pid))

@app.route('/projects/<int:pid>')
@login_required
def project_detail(pid):
    proj        = Project.query.get_or_404(pid)
    stages      = get_document_stages()
    logs        = ProjectLog.query.filter_by(project_id=pid).order_by(ProjectLog.created_at.desc()).all()

    # Commission entries are visible only to admin / finance / director
    if current_user.role not in COMMISSION_PROJECT_ROLES:
        logs = [l for l in logs if 'commission' not in (l.action or '').lower()]
    if not _can_see_amounts():
        logs = _redact_logs_for_docs(logs)

    workers     = Worker.query.filter_by(is_active=True).all()
    all_workers = Worker.query.filter_by(is_active=True).all()
    worker_rate = {str(w.id): float(w.rate_per_day or 0) for w in all_workers}
    notify_pay_id = request.args.get('notify_pay', type=int)
    is_final_pay  = request.args.get('final_pay', type=int) == 1

    wa_confirm_msg  = None
    wa_reminder_msg = None
    wa_complete_msg = None
    wa_just_msg     = None
    if proj.work_category != 'Outside' and proj.customer.phone:
        wa_confirm_msg = _wa_payment_message(proj, 'confirmation')
        if proj.pending_amount and proj.pending_amount > 0.01:
            wa_reminder_msg = _wa_payment_message(proj, 'reminder')
        if proj.total_receivable > 0 and proj.pending_amount <= 0.01:
            wa_complete_msg = _wa_payment_message(proj, 'final')
        if notify_pay_id:
            wa_just_msg = wa_complete_msg if is_final_pay else wa_confirm_msg

    can_see_commission = current_user.role in COMMISSION_PROJECT_ROLES
    comm_summary = _project_commission_summary(proj) if can_see_commission else None

    return render_template('project_detail.html', proj=proj, logs=logs,
                           workers=workers, all_workers=all_workers,
                           worker_rate=worker_rate, today=date.today(),
                           notify_pay_id=notify_pay_id, is_final_pay=is_final_pay,
                           wa_confirm_msg=wa_confirm_msg, wa_reminder_msg=wa_reminder_msg,
                           wa_complete_msg=wa_complete_msg, wa_just_msg=wa_just_msg,
                           pay_locked=_payments_locked(proj),
                           comm_summary=comm_summary,
                           default_commission=(_suggested_commission(proj)
                                               if can_see_commission else 0))
@app.route('/projects/<int:pid>/transformer_capacity', methods=['POST'])
@login_required
@roles_required('admin', 'onsite', 'coordinator', 'documents', 'office', 'documents_k', 'director')
def update_transformer_capacity(pid):
    proj = Project.query.get_or_404(pid)
    old_val = proj.transformer_capacity_kw
    raw = request.form.get('transformer_capacity_kw', '').strip()
    new_val = _safe_float(raw) if raw else None
    proj.transformer_capacity_kw = new_val
    if old_val != new_val:
        log_action(pid, f'Transformer capacity updated: {old_val or 0} kVA → {new_val or 0} kVA',
                   old_val=str(old_val or ''), new_val=str(new_val or ''))
        db.session.commit()
        flash('Transformer capacity updated.', 'success')
    else:
        flash('No change.', 'info')
    return redirect(url_for('project_detail', pid=pid))
@app.route('/projects/<int:pid>/registration_date', methods=['POST'])
@login_required
@roles_required('admin', 'documents', 'documents_k', 'office')
def set_registration_date(pid):
    proj = Project.query.get_or_404(pid)
    back = url_for('project_detail', pid=pid)

    if proj.work_category == 'Outside':
        flash('Registration date does not apply to Outside-work projects.', 'warning')
        return redirect(back)
    if current_user.role in ('documents', 'documents_k') and proj.doc_staff_id != current_user.id:
        flash('This project is not assigned to you.', 'danger')
        return redirect(back)
    if proj.status in ('Cancelled', 'Closed', 'Completed') and current_user.role != 'admin':
        flash('This project is locked.', 'danger')
        return redirect(back)

    raw = request.form.get('registration_date', '').strip()
    old = proj.registration_date

    if not raw:
        proj.registration_date = None
        if old:
            log_action(pid, 'Registration date cleared', old_val=str(old))
            db.session.commit()
        flash('Registration date cleared.', 'warning')
        return redirect(back)

    new = _parse_iso_date(raw)
    if not new:
        flash('Enter a valid date.', 'danger')
        return redirect(back)
    if new > date.today():
        flash('Registration date cannot be in the future.', 'danger')
        return redirect(back)
    if new == old:
        flash('No change.', 'info')
        return redirect(back)

    proj.registration_date = new
    log_action(pid, f'Registration done date set: {new.strftime("%d %b %Y")}',
               old_val=str(old) if old else None, new_val=str(new))

    if proj.onsite_work_done is False:
        due = proj.onsite_deadline
        notify_onsite_team(
            pid,
            f'{proj.project_code} — {proj.customer.name}: Registration done on '
            f'{new.strftime("%d %b %Y")}. Site work must be completed by '
            f'{due.strftime("%d %b %Y")} ({ONSITE_DEADLINE_DAYS} days).',
            'task')

    db.session.commit()
    flash(f'Registration date saved. Site work due by {proj.onsite_deadline.strftime("%d %b %Y")}.', 'success')
    return redirect(back)
# @app.route('/admin/commissions/new', methods=['POST'])
# @login_required
# @roles_required('admin', 'director')
# def new_commission():
#     coord_id = request.form.get('coordinator_id', type=int)
#     amount   = _safe_float(request.form.get('amount'))
#     pids     = request.form.getlist('project_ids')

#     if not coord_id or amount <= 0:
#         flash('Please provide a valid coordinator and amount.', 'danger')
#         return redirect(request.referrer or url_for('dashboard'))

#     coord = User.query.get_or_404(coord_id)
#     basis = 'PerProject' if len(pids) == 1 else ('Bulk' if len(pids) > 1 else 'Manual')

#     comm = CoordinatorCommission(
#         coordinator_id=coord_id, amount=amount,
#         commission_date=date.fromisoformat(request.form['commission_date'])
#                          if request.form.get('commission_date') else date.today(),
#         basis=basis,
#         notes=_clean(request.form.get('notes', ''), 500),
#         created_by=current_user.id,
#     )
#     if pids:
#         comm.projects = Project.query.filter(Project.id.in_(pids)).all()
#     db.session.add(comm)
#     db.session.flush()

#     for pid in pids:
#         log_action(int(pid), f'Commission of ₹{amount:,.0f} recorded for {coord.full_name}',
#                    new_val=str(amount))

#     db.session.commit()
#     flash(f'Commission of ₹{amount:,.0f} added for {coord.full_name}.', 'success')
#     return redirect(request.referrer or url_for('dashboard'))


# @app.route('/admin/commissions')
# @login_required
# @roles_required('admin', 'director')
# def commissions():
#     coord_id = request.args.get('coordinator_id', type=int)
#     status_f = request.args.get('status', '')
#     q = CoordinatorCommission.query.options(
#         joinedload(CoordinatorCommission.coordinator),
#         joinedload(CoordinatorCommission.projects),
#     )
#     if coord_id:
#         q = q.filter_by(coordinator_id=coord_id)
#     if status_f in ('Pending', 'Paid'):
#         q = q.filter_by(status=status_f)
#     records = q.order_by(CoordinatorCommission.commission_date.desc()).all()

#     coordinators = User.query.filter(
#         User.role.in_(['coordinator', 'director']), User.is_active == True
#     ).order_by(User.full_name).all()

#     return render_template('commissions.html', records=records,
#                            coordinators=coordinators, coord_id=coord_id, status_f=status_f)


# @app.route('/admin/commissions/<int:cid>/mark_paid', methods=['POST'])
# @login_required
# @roles_required('admin', 'director')
# def mark_commission_paid(cid):
#     comm = CoordinatorCommission.query.get_or_404(cid)
#     comm.status        = 'Paid'
#     comm.paid_date      = date.fromisoformat(request.form['paid_date']) if request.form.get('paid_date') else date.today()
#     comm.paid_method    = request.form.get('paid_method') or None
#     comm.paid_reference = _clean(request.form.get('paid_reference', ''), 100) or None
#     db.session.commit()
#     flash('Commission marked as paid.', 'success')
#     return redirect(url_for('commissions'))


# @app.route('/admin/commissions/<int:cid>/delete', methods=['POST'])
# @login_required
# @roles_required('admin')
# def delete_commission(cid):
#     comm = CoordinatorCommission.query.get_or_404(cid)
#     db.session.delete(comm)
#     db.session.commit()
#     flash('Commission entry deleted.', 'warning')
#     return redirect(url_for('commissions'))
_LEDGER_RANK = {'Opening': 0, 'BroughtForward': 0, 'Payment': 1, 'TDS': 2, 'Commission': 3}
 
 
class _Party:
    """A ledger holder: a coordinator User (uid set) or a free-text name (uid None)."""
    def __init__(self, uid, full_name):
        self.uid, self.full_name = uid, full_name

    @property
    def key(self):
        return f'u:{self.uid}' if self.uid else f'n:{self.full_name}'


def _coordinator_choices():
    users = (User.query
             .filter(User.role.in_(['coordinator', 'director']), User.is_deleted == False)
             .order_by(User.full_name).all())
    parties = [_Party(u.id, u.full_name) for u in users]
    taken = {p.full_name.lower() for p in parties}
    parties += [_Party(None, n) for n in _get_other_coord_names() if n.lower() not in taken]
    return parties
 
 
def _parse_iso_date(raw, default=None):
    try:
        return date.fromisoformat(raw) if raw else default
    except ValueError:
        return default
 
 
def _resolve_party(key):
    key = (key or '').strip()
    if key.startswith('u:') and key[2:].isdigit():
        u = User.query.filter(User.id == int(key[2:]),
                              User.role.in_(['coordinator', 'director'])).first()
        return _Party(u.id, u.full_name) if u else None
    if key.startswith('n:'):
        name = key[2:].strip().lower()
        for n in _get_other_coord_names():
            if n.lower() == name:
                return _Party(None, n)
    return None


def _party_clause(model, party):
    if party.uid:
        return model.coordinator_id == party.uid
    return db.and_(model.coordinator_id.is_(None),
                   db.func.lower(model.coordinator_name) == party.full_name.lower())


def _party_cols(party):
    return dict(coordinator_id=party.uid,
                coordinator_name=None if party.uid else party.full_name)
@app.route('/projects/<int:pid>/commission_payment', methods=['POST'])
@login_required
@roles_required(*COMMISSION_PROJECT_ROLES)
@limiter.limit('30 per minute')
def add_project_commission_payment(pid):
    proj = Project.query.get_or_404(pid)
    back = url_for('project_detail', pid=pid) + '#commission'

    key = f'u:{proj.coordinator_id}' if proj.coordinator_id else f'n:{proj.coordinator_name or ""}'
    coord = _resolve_party(key)
    if not coord:
        flash('This project has no coordinator to pay.', 'danger')
        return redirect(back)

    amount = _safe_float(request.form.get('amount'))
    tds    = _compute_tds(amount, request.form)
    p_date = _parse_iso_date(request.form.get('payment_date'), date.today())
    summary = _project_commission_summary(proj)

    if amount <= 0:
        flash('Enter a valid amount.', 'danger')
    elif tds > amount:
        flash('TDS cannot be more than the amount paid.', 'danger')
    elif p_date > date.today():
        flash('Payment date cannot be in the future.', 'danger')
    elif amount + tds > summary['pending'] + 0.01:
        flash(f'Only ₹{summary["pending"]:,.0f} commission is pending on this project.', 'danger')
    else:
        db.session.add(CoordinatorPayment(
            **_party_cols(coord), project_id=pid, payment_date=p_date,
            amount=amount, tds_amount=tds,
            method=_clean(request.form.get('method', ''), 50) or None,
            reference_no=_clean(request.form.get('reference_no', ''), 100) or None,
            notes=_clean(request.form.get('notes', ''), 300) or f'MNRE {proj.project_code}',
            created_by=current_user.id))
        phase = 'after closure' if proj.closed_at and p_date > proj.closed_at.date() else 'before closure'
        # log_action(pid, f'Commission paid ₹{amount:,.0f} to {coord.full_name} ({phase})', new_val=str(amount))
        db.session.commit()
        flash(f'₹{amount:,.0f} commission payment recorded ({phase}).', 'success')
    return redirect(back)

def _coord_ledger(coord, start=None, end=None, work_code=None):
    """Ledger rows for ONE coordinator (user or free-text name)."""
    entries = []

    cq = (CoordinatorCommission.query
          .options(selectinload(CoordinatorCommission.projects))
          .filter(_party_clause(CoordinatorCommission, coord)))
    if work_code:
        cq = cq.filter(CoordinatorCommission.projects.any(Project.project_code == work_code))
    for c in cq.all():
        codes = sorted(p.project_code for p in c.projects)
        entries.append({
            'date': c.commission_date, 'kind': 'Commission', 'obj_id': c.id,
            'particulars': 'Commission' + (f' — MNRE {", ".join(codes)}' if codes else ''),
            'vch_type': 'Journal', 'vch_no': str(c.id),
            'dr': 0.0, 'cr': float(c.amount or 0), 'notes': c.notes,
            'codes': ', '.join(codes),
        })

    if not work_code:
        ob = CoordinatorOpeningBalance.query.filter(
            _party_clause(CoordinatorOpeningBalance, coord)).first()
        for p in CoordinatorPayment.query.filter(_party_clause(CoordinatorPayment, coord)).all():
            entries.append({
                'date': p.payment_date, 'kind': 'Payment', 'obj_id': p.id,
                'particulars': f'Paid via {p.method}' if p.method else 'Payment to coordinator',
                'vch_type': 'Payment', 'vch_no': p.reference_no,
                'dr': float(p.amount or 0), 'cr': 0.0, 'notes': p.notes,
            })
            if float(p.tds_amount or 0) > 0:
                entries.append({
                    'date': p.payment_date, 'kind': 'TDS', 'obj_id': p.id,
                    'particulars': 'TDS Payable on Commission 194 H',
                    'vch_type': 'Journal', 'vch_no': None,
                    'dr': float(p.tds_amount), 'cr': 0.0, 'notes': None,
                })
        if ob:
            entries = [e for e in entries if e['date'] >= ob.as_of_date]
            amt = float(ob.amount or 0)
            if amt > 0:
                entries.append({
                    'date': ob.as_of_date, 'kind': 'Opening', 'obj_id': None,
                    'particulars': 'Opening Balance', 'vch_type': None, 'vch_no': None,
                    'dr': amt if ob.side == 'Dr' else 0.0,
                    'cr': amt if ob.side == 'Cr' else 0.0, 'notes': None,
                })

    for e in entries:
        e['rank'] = _LEDGER_RANK[e['kind']]
    entries.sort(key=lambda e: (e['date'], e['rank'], e['obj_id'] or 0))

    rows = []
    if start:
        bf = round(sum(e['cr'] - e['dr'] for e in entries if e['date'] < start), 2)
        entries = [e for e in entries if e['date'] >= start]
        if abs(bf) > 0.005 and not work_code:
            rows.append({
                'date': start, 'kind': 'BroughtForward', 'obj_id': None, 'rank': 0,
                'particulars': 'Balance b/f', 'vch_type': None, 'vch_no': None,
                'dr': abs(bf) if bf < 0 else 0.0, 'cr': bf if bf > 0 else 0.0, 'notes': None,
            })
    if end:
        entries = [e for e in entries if e['date'] <= end]
    rows += entries

    for r in rows:
        r['coord'] = coord.full_name
        r['side'] = 'To' if r['dr'] > 0 else 'By'
    return rows
 
 
def _ledger_totals(rows, work_mode=False):
    tot_dr = round(sum(r['dr'] for r in rows), 2)
    tot_cr = round(sum(r['cr'] for r in rows), 2)
    diff = round(tot_cr - tot_dr, 2)        # > 0: company owes coordinator (Cr balance)
    if work_mode:                            # per-work view has no meaningful balance
        return {'tot_dr': tot_dr, 'tot_cr': tot_cr, 'closing_dr': 0.0, 'closing_cr': 0.0,
                'grand': max(tot_dr, tot_cr), 'balance': None}
    return {
        'tot_dr': tot_dr, 'tot_cr': tot_cr,
        'closing_dr': diff if diff > 0 else 0.0,     # shown in the Debit column, like Tally
        'closing_cr': -diff if diff < 0 else 0.0,
        'grand': max(tot_dr, tot_cr), 'balance': diff,
    }
 
 
COMMISSION_VIEW_ROLES  = ('admin', 'finance', 'director')
COMMISSION_WRITE_ROLES = COMMISSION_VIEW_ROLES             # can add commission / record payments
 
def _paid_split(coord, start=None, end=None, work_code=None):
    """Paid (amount + TDS) split into before / after project closure / unlinked,
    plus the individual payment lines for the KPI popups."""
    q = CoordinatorPayment.query.filter(_party_clause(CoordinatorPayment, coord))
    if work_code:
        q = (q.join(Project, CoordinatorPayment.project_id == Project.id)
              .filter(Project.project_code == work_code))
    else:
        ob = CoordinatorOpeningBalance.query.filter(
            _party_clause(CoordinatorOpeningBalance, coord)).first()
        if ob:
            q = q.filter(CoordinatorPayment.payment_date >= ob.as_of_date)
    if start:
        q = q.filter(CoordinatorPayment.payment_date >= start)
    if end:
        q = q.filter(CoordinatorPayment.payment_date <= end)

    before = after = unlinked = 0.0
    items = []
    for p in q.order_by(CoordinatorPayment.payment_date, CoordinatorPayment.id).all():
        tds = float(p.tds_amount or 0)
        amt = float(p.amount or 0) + tds
        proj = p.project
        if not proj:
            phase = 'unlinked'
            unlinked += amt
        elif proj.closed_at and p.payment_date > proj.closed_at.date():
            phase = 'after'
            after += amt
        else:
            phase = 'before'
            before += amt
        items.append({
            'phase': phase,
            'date': p.payment_date.strftime('%d/%m/%Y'),
            'coord': coord.full_name,
            'text': f'MNRE {proj.project_code}' if proj else 'Not linked to a work',
            'amount': round(amt, 2),
            'note': (f'incl. TDS ₹{tds:,.2f}' if tds else '') +
                    (f' · closed {proj.closed_at.strftime("%d/%m/%Y")}' if proj and proj.closed_at else ''),
        })
    return {'before': round(before, 2), 'after': round(after, 2),
            'unlinked': round(unlinked, 2), 'items': items}
def _unpaid_works(coord, end=None, work_code=None):
    """Works with commission recorded for `coord` where commission > paid (amount + TDS).
    Returns list of dicts, one per work."""
    cq = (CoordinatorCommission.query
          .options(selectinload(CoordinatorCommission.projects))
          .filter(_party_clause(CoordinatorCommission, coord)))
    if end:
        cq = cq.filter(CoordinatorCommission.commission_date <= end)

    share, projs = {}, {}
    for c in cq.all():
        n = len(c.projects) or 1
        for p in c.projects:
            share[p.id] = share.get(p.id, 0.0) + float(c.amount or 0) / n
            projs[p.id] = p
    if not projs:
        return []

    pq = (CoordinatorPayment.query
          .filter(_party_clause(CoordinatorPayment, coord),
                  CoordinatorPayment.project_id.in_(list(projs))))
    if end:
        pq = pq.filter(CoordinatorPayment.payment_date <= end)
    paid = {}
    for pay in pq.all():
        paid[pay.project_id] = paid.get(pay.project_id, 0.0) + \
            float(pay.amount or 0) + float(pay.tds_amount or 0)

    out = []
    for pid, p in projs.items():
        if p.status == 'Cancelled':
            continue
        if work_code and p.project_code != work_code:
            continue
        total = round(share[pid], 2)
        pd_ = round(paid.get(pid, 0.0), 2)
        pending = round(total - pd_, 2)
        if pending <= 0.01:
            continue
        out.append({
            'closed': p.status in ('Closed', 'Completed'),
            'closed_on': p.closed_at.date() if p.closed_at else None,
            'coord': coord.full_name,
            'code': p.project_code,
            'customer': p.customer.name if p.customer else '',
            'commission': total, 'paid': pd_, 'pending': pending,
        })
    out.sort(key=lambda x: int(x['code']) if str(x['code']).isdigit() else 0)
    return out
def _pending_commission_confirmations(selected=None):
    """Projects with at least one payment but no commission recorded yet,
    with the kW-based suggested amount. Respects the coordinator filter."""
    q = (Project.query
         .options(joinedload(Project.customer),
                  joinedload(Project.coordinator),
                  selectinload(Project.payments))
         .filter(Project.status != 'Cancelled',
                 Project.work_category != 'Outside',
                 Project.payments.any(),
                 ~Project.commissions.any()))
    if selected:
        q = q.filter(_party_clause(Project, selected))
    else:
        q = q.filter(db.or_(Project.coordinator_id.isnot(None),
                            Project.coordinator_name.isnot(None)))

    items = []
    for p in q.all():
        amt = _suggested_commission(p)
        if not amt:                       # kW has no default rate -> add manually
            continue
        items.append({
            'project':   p,
            'coord':     p.coordinator.full_name if p.coordinator else (p.coordinator_name or '—'),
            'kw':        p.inverter_capacity_kw,
            'amount':    amt,
            'first_pay': min(pay.payment_date for pay in p.payments),
        })
    items.sort(key=lambda x: int(x['project'].project_code)
               if str(x['project'].project_code).isdigit() else 0)
    return items
def _commission_ledger_context():
    coordinators = _coordinator_choices()
    sel_key  = _clean(request.args.get('coordinator_id', ''), 140)
    work     = _clean(request.args.get('work', ''), 20)
    month    = request.args.get('month', type=int)
    year     = request.args.get('year', type=int) or date.today().year

    if month and not (1 <= month <= 12):
        month = None
    start = end = None
    if month:
        start = date(year, month, 1)
        end   = date(year, month, calendar.monthrange(year, month)[1])

    if work and not Project.query.filter_by(project_code=work).first():
        flash(f'No work found with MNRE number "{work}".', 'warning')
        work = ''
    work_mode = bool(work)

    selected = next((c for c in coordinators if c.key == sel_key), None)
    targets  = [selected] if selected else coordinators

    rows, summary, split_items = [], [], []
    split_total = {'before': 0.0, 'after': 0.0, 'unlinked': 0.0}
    unpaid_items = []
    for c in targets:
        crow = _coord_ledger(c, start, end, work or None)
        if not crow:
            continue
        rows.extend(crow)
        t = _ledger_totals(crow, work_mode)
        sp = _paid_split(c, start, end, work or None)
        for k in split_total:
            split_total[k] += sp[k]
        split_items.extend(sp['items'])
        unpaid_items.extend(_unpaid_works(c, end, work or None))
        summary.append({
            'id': c.key, 'key': c.key, 'name': c.full_name,
            'commission': sum(r['cr'] for r in crow if r['kind'] == 'Commission'),
            'paid':       sum(r['dr'] for r in crow if r['kind'] == 'Payment'),
            'tds':        sum(r['dr'] for r in crow if r['kind'] == 'TDS'),
            'balance':    t['balance'],
            'before': sp['before'], 'after': sp['after'], 'unlinked': sp['unlinked'],
        })
    rows.sort(key=lambda r: (r['date'], r['rank'], r['coord']))

    totals = _ledger_totals(rows, work_mode)
    ob = (CoordinatorOpeningBalance.query.filter(
              _party_clause(CoordinatorOpeningBalance, selected)).first()
          if selected else None)

    # ── KPI popup data (JSON-safe) ───────────────────────────────────────
    def _line(r, amount):
        return {'date': r['date'].strftime('%d/%m/%Y'), 'coord': r['coord'],
                'text': r['particulars'], 'amount': round(amount, 2),
                'note': ' · '.join(x for x in (r.get('vch_no'), r.get('notes')) if x)}

    kpi_detail = {
        'commission': [_line(r, r['cr']) for r in rows if r['kind'] == 'Commission'],
        'paid':       [_line(r, r['dr']) for r in rows if r['kind'] == 'Payment'],
        'tds':        [_line(r, r['dr']) for r in rows if r['kind'] == 'TDS'],
        'before':     [i for i in split_items if i['phase'] == 'before'],
        'after':      [i for i in split_items if i['phase'] == 'after'],
        'unlinked':   [i for i in split_items if i['phase'] == 'unlinked'],
        'balance':    [{'coord': s['name'], 'commission': round(s['commission'], 2),
                        'paid': round(s['paid'], 2), 'tds': round(s['tds'], 2),
                        'balance': round(s['balance'] or 0, 2)} for s in summary],
    }
    def _unpaid_line(x):
        return {'date': x['closed_on'].strftime('%d/%m/%Y') if x['closed_on'] else '—',
                'coord': x['coord'],
                'text': f"MNRE {x['code']} — {x['customer']}",
                'amount': x['pending'],
                'note': f"Commission ₹{x['commission']:,.2f} · Paid ₹{x['paid']:,.2f}"}

    closed_unpaid = [x for x in unpaid_items if x['closed']]
    open_unpaid   = [x for x in unpaid_items if not x['closed']]
    kpi_detail['closed_unpaid'] = [_unpaid_line(x) for x in closed_unpaid]
    kpi_detail['open_unpaid']   = [_unpaid_line(x) for x in open_unpaid]
    unpaid = {
        'closed_n': len(closed_unpaid),
        'closed_amt': round(sum(x['pending'] for x in closed_unpaid), 2),
        'open_n': len(open_unpaid),
        'open_amt': round(sum(x['pending'] for x in open_unpaid), 2),
    }
    pending_conf = _pending_commission_confirmations(selected)
    return dict(
        rows=rows, totals=totals, summary=summary, work_mode=work_mode,
        coordinators=coordinators, selected=selected, work=work,
        month=month, year=year, split=split_total, current_year=date.today().year,
        month_names=list(calendar.month_name)[1:],
        period_label=(f'{calendar.month_name[month]} {year}' if month else 'All time'),
        ob=ob, today=date.today(),
        can_write=current_user.role in COMMISSION_WRITE_ROLES,
        kpi_detail=kpi_detail,unpaid=unpaid,pending_conf=pending_conf,
        pending_conf_total=round(sum(i['amount'] for i in pending_conf), 2),
    )

@app.route('/admin/commission_ledger')
@login_required
@roles_required(*COMMISSION_VIEW_ROLES)
def commission_ledger():
    return render_template('commission_ledger.html', **_commission_ledger_context())
 
@app.route('/admin/commissions')
@login_required
@roles_required(*COMMISSION_VIEW_ROLES)
def commissions():
    # old list page is replaced by the ledger; keeps existing nav links working
    return redirect(url_for('commission_ledger'))
 
 
@app.route('/admin/commissions/new', methods=['POST'])
@login_required
@roles_required('admin', 'director', 'finance')
def new_commission():
    back   = request.referrer or url_for('commission_ledger')
    coord  = _resolve_party(request.form.get('coordinator_id'))
    amount = _safe_float(request.form.get('amount'))
    if not coord or amount <= 0:
        flash('Please provide a valid coordinator and amount.', 'danger')
        return redirect(back)

    projects = []
    ids = [int(p) for p in request.form.getlist('project_ids') if p.isdigit()]
    if ids:
        projects = Project.query.filter(Project.id.in_(ids)).all()
    codes = [c for c in re.split(r'[,\s]+', request.form.get('project_codes', '')) if c]
    if codes:
        found = Project.query.filter(Project.project_code.in_(codes)).all()
        missing = set(codes) - {p.project_code for p in found}
        if missing:
            flash(f'No work found for MNRE number(s): {", ".join(sorted(missing))}.', 'danger')
            return redirect(back)
        projects += [p for p in found if p not in projects]

    c_date = _parse_iso_date(request.form.get('commission_date'), date.today())
    if c_date > date.today():
        flash('Commission date cannot be in the future.', 'danger')
        return redirect(back)

    comm = CoordinatorCommission(
        **_party_cols(coord), amount=amount, commission_date=c_date,
        basis='PerProject' if len(projects) == 1 else ('Bulk' if len(projects) > 1 else 'Manual'),
        notes=_clean(request.form.get('notes', ''), 500) or None,
        created_by=current_user.id,
    )
    comm.projects = projects
    db.session.add(comm)
    # for p in projects:
    #     log_action(p.id, f'Commission of ₹{amount:,.0f} recorded for {coord.full_name}', new_val=str(amount))
    db.session.commit()
    flash(f'Commission of ₹{amount:,.0f} added for {coord.full_name}.', 'success')
    return redirect(back)
@app.route('/admin/commissions/confirm_suggested', methods=['POST'])
@login_required
@roles_required('admin', 'director', 'finance')
@limiter.limit('30 per minute')
def confirm_suggested_commissions():
    back = request.referrer or url_for('commission_ledger')

    only = request.form.get('only', type=int)
    ids = [only] if only else [int(i) for i in request.form.getlist('project_ids') if i.isdigit()]
    if not ids:
        flash('Select at least one work to confirm.', 'warning')
        return redirect(back)

    done = skipped = 0
    total = 0.0
    for pid in ids:
        proj = db.session.get(Project, pid)
        if (not proj or proj.status == 'Cancelled' or proj.work_category == 'Outside'
                or proj.commissions or not proj.payments):
            skipped += 1                       # already has commission, or not eligible
            continue

        key = f'u:{proj.coordinator_id}' if proj.coordinator_id else f'n:{proj.coordinator_name or ""}'
        coord = _resolve_party(key)
        amount = _safe_float(request.form.get(f'amount_{pid}'), _suggested_commission(proj))
        if not coord or amount <= 0:
            skipped += 1
            continue

        comm = CoordinatorCommission(
            **_party_cols(coord), amount=amount, commission_date=date.today(),
            basis='PerProject',
            notes=f'Confirmed from suggested ({proj.inverter_capacity_kw:g} kW) — MNRE {proj.project_code}',
            created_by=current_user.id)
        comm.projects = [proj]
        db.session.add(comm)
        done += 1
        total += amount

    db.session.commit()
    msg = f'{done} commission(s) confirmed (₹{total:,.0f}).'
    if skipped:
        msg += f' {skipped} skipped — already has a commission or is not eligible.'
    flash(msg, 'success' if done else 'warning')
    return redirect(back)
@app.route('/admin/commissions/<int:cid>/edit', methods=['POST'])
@login_required
@roles_required('admin', 'director', 'finance')
def edit_commission(cid):
    back = request.referrer or url_for('commission_ledger')
    comm = CoordinatorCommission.query.get_or_404(cid)

    amount = _safe_float(request.form.get('amount'))
    if amount <= 0:
        flash('Please enter a valid amount.', 'danger')
        return redirect(back)

    c_date = _parse_iso_date(request.form.get('commission_date'), comm.commission_date)
    if c_date > date.today():
        flash('Commission date cannot be in the future.', 'danger')
        return redirect(back)

    codes = [c for c in re.split(r'[,\s]+', request.form.get('project_codes', '')) if c]
    projects = []
    if codes:
        found = Project.query.filter(Project.project_code.in_(codes)).all()
        missing = set(codes) - {p.project_code for p in found}
        if missing:
            flash(f'No work found for MNRE number(s): {", ".join(sorted(missing))}.', 'danger')
            return redirect(back)
        projects = found

    old_amount = float(comm.amount or 0)
    old_date   = comm.commission_date
    old_ids    = {p.id for p in comm.projects}
    who        = comm.coordinator.full_name if comm.coordinator else (comm.coordinator_name or '—')

    comm.amount          = amount
    comm.commission_date = c_date
    comm.notes           = _clean(request.form.get('notes', ''), 500) or None
    comm.projects        = projects
    comm.basis           = ('PerProject' if len(projects) == 1
                            else 'Bulk' if len(projects) > 1 else 'Manual')

    # for pid in old_ids | {p.id for p in projects}:
        # log_action(pid, f'Commission for {who} edited: ₹{old_amount:,.0f} ({old_date}) → '
        #                 f'₹{amount:,.0f} ({c_date})',
        #            old_val=str(old_amount), new_val=str(amount))

    db.session.commit()
    flash('Commission entry updated.', 'success')
    return redirect(back)
 
@app.route('/admin/commissions/<int:cid>/delete', methods=['POST'])
@login_required
@roles_required('admin','director','finance')
def delete_commission(cid):
    comm = CoordinatorCommission.query.get_or_404(cid)
    db.session.delete(comm)
    db.session.commit()
    flash('Commission entry deleted.', 'warning')
    return redirect(request.referrer or url_for('commission_ledger'))
 
 
def _compute_tds(amount, form):
    """TDS (194H) for a payment. MANUAL for now: the user types the rupee amount.
    When it goes automatic, change only this function (e.g. return
    round(amount * TDS_RATE / 100, 2)) — the route and ledger don't need to change."""
    return _safe_float(form.get('tds_amount'))
 
def build_commission_ledger_excel(ctx, output_dir='/tmp'):
    rows, totals   = ctx['rows'], ctx['totals']
    selected       = ctx['selected']
    work_mode      = ctx['work_mode']
    show_coord     = not selected

    headers = (['Date'] + (['Coordinator'] if show_coord else []) +
               ['Particulars', 'Vch Type', 'Vch No.', 'Debit (₹)', 'Credit (₹)', 'Notes'])
    n        = len(headers)
    part_col = headers.index('Particulars') + 1
    dr_col, cr_col = n - 2, n - 1

    wb = Workbook()
    ws = wb.active
    ws.title = 'Commission Ledger'
    _page_setup(ws)
    ws.freeze_panes = 'A6'

    sub = f"{selected.full_name if selected else 'All coordinators'} · {ctx['period_label']}"
    if ctx['work']:
        sub += f" · Work {ctx['work']}"
    titles = [
        ('Power On Plus Solar Solutions', C_HEADER_BG, C_HEADER_FG, 14, False),
        ('Commission Ledger',             C_SUBHDR_BG, C_HEADER_FG, 11, False),
        (sub,                             C_ALT_BG,    '444444',    10, True),
    ]
    for r, (txt, bg_c, fg_c, sz, italic) in enumerate(titles, 1):
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=n)
        c = ws.cell(r, 1)
        c.value, c.fill = txt, _fill(bg_c)
        c.font = _font(bold=not italic, color=fg_c, size=sz, italic=italic)
        c.alignment = _center()
    ws.row_dimensions[1].height = 28
    ws.row_dimensions[2].height = 22
    ws.row_dimensions[4].height = 8

    for col, h in enumerate(headers, 1):
        _style_header_cell(ws.cell(5, col), h)

    row = 6
    for i, r in enumerate(rows):
        bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        vals = [r['date'].strftime('%d-%b-%y')]
        if show_coord:
            vals.append(r['coord'])
        vals += [f"{r['side']} {r['particulars']}", r['vch_type'] or '', r['vch_no'] or '',
                 r['dr'] or None, r['cr'] or None, r['notes'] or '']
        fmts   = [None] * n
        aligns = ['left'] * n
        aligns[0] = 'center'
        fmts[dr_col - 1] = fmts[cr_col - 1] = '#,##0.00'
        aligns[dr_col - 1] = aligns[cr_col - 1] = 'right'
        for col, (v, f, a) in enumerate(zip(vals, fmts, aligns), 1):
            _style_data_cell(ws.cell(row, col), v, bg=bg, align=a, number_fmt=f)
        row += 1

    def _summary_row(label, dr, cr, bg, fg):
        nonlocal row
        for col in range(1, n + 1):
            cell = ws.cell(row, col)
            if col == part_col:
                _style_data_cell(cell, label, bg=bg, fg=fg, bold=True, align='right')
            elif col == dr_col:
                _style_data_cell(cell, dr or None, bg=bg, fg=fg, bold=True, align='right', number_fmt='#,##0.00')
            elif col == cr_col:
                _style_data_cell(cell, cr or None, bg=bg, fg=fg, bold=True, align='right', number_fmt='#,##0.00')
            else:
                cell.fill, cell.border = _fill(bg), _border()
        ws.row_dimensions[row].height = 20
        row += 1

    if rows:
        _summary_row('Total', totals['tot_dr'], totals['tot_cr'], C_TOTAL_BG, C_TOTAL_FG)
        if not work_mode and (totals['closing_dr'] or totals['closing_cr']):
            label = ('To Closing Balance — payable to coordinator' if totals['closing_dr']
                     else 'By Closing Balance — advance with coordinator')
            _summary_row(label, totals['closing_dr'], totals['closing_cr'], 'FFFFFF', '000000')
        _summary_row('', totals['grand'], totals['grand'], C_TOTAL_BG, C_TOTAL_FG)

    widths = [13] + ([22] if show_coord else []) + [44, 14, 12, 16, 16, 30]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    safe = re.sub(r'[^A-Za-z0-9]+', '', selected.full_name) if selected else 'All'
    period = re.sub(r'\s+', '', ctx['period_label']).replace('Alltime', 'AllTime')
    fname = f'CommissionLedger_{safe}_{period}' + (f"_Work{ctx['work']}" if ctx['work'] else '') + '.xlsx'
    path = os.path.join(output_dir, fname)
    wb.save(path)
    return path


@app.route('/admin/commission_ledger/download')
@login_required
@roles_required(*COMMISSION_VIEW_ROLES)
def commission_ledger_download():
    ctx  = _commission_ledger_context()
    path = build_commission_ledger_excel(ctx, tempfile.gettempdir())
    return send_file(path, as_attachment=True, download_name=os.path.basename(path),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
KPI_SHEET_TITLES = {
    'commission': 'Commission earned',
    'paid':       'Payments made',
    'tds':        'TDS deducted',
    'before':     'Paid before closure',
    'after':      'Paid after closure',
    'unlinked':   'Paid (not linked)',
    'closed_unpaid': 'Closed - unpaid',
    'open_unpaid':   'Not closed - unpaid',
    'balance':    'Closing balance',
}


def build_commission_kpi_excel(ctx, keys, output_dir='/tmp'):
    wb = Workbook()
    wb.remove(wb.active)
    selected = ctx['selected']

    sub = f"{selected.full_name if selected else 'All coordinators'} · {ctx['period_label']}"
    if ctx['work']:
        sub += f" · Work {ctx['work']}"

    for key in keys:
        title = KPI_SHEET_TITLES[key]
        data  = ctx['kpi_detail'].get(key, [])
        ws = wb.create_sheet(title[:31])
        _page_setup(ws)
        ws.freeze_panes = 'A6'

        if key == 'balance':
            headers = ['Coordinator', 'Commission (₹)', 'Paid (₹)', 'TDS (₹)', 'Balance (₹)', 'Side']
            fmts    = [None, '#,##0.00', '#,##0.00', '#,##0.00', '#,##0.00', None]
            aligns  = ['left', 'right', 'right', 'right', 'right', 'center']
        else:
            headers = ['Date', 'Coordinator', 'Particulars', 'Notes', 'Amount (₹)']
            fmts    = [None, None, None, None, '#,##0.00']
            aligns  = ['center', 'left', 'left', 'left', 'right']
        n = len(headers)

        titles = [
            ('Power On Plus Solar Solutions', C_HEADER_BG, C_HEADER_FG, 14, False),
            (f'Commission Ledger — {title}',  C_SUBHDR_BG, C_HEADER_FG, 11, False),
            (sub,                             C_ALT_BG,    '444444',    10, True),
        ]
        for r, (txt, bg_c, fg_c, sz, italic) in enumerate(titles, 1):
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=n)
            c = ws.cell(r, 1)
            c.value, c.fill = txt, _fill(bg_c)
            c.font = _font(bold=not italic, color=fg_c, size=sz, italic=italic)
            c.alignment = _center()
        ws.row_dimensions[1].height = 28
        ws.row_dimensions[2].height = 22
        ws.row_dimensions[4].height = 8
        for col, h in enumerate(headers, 1):
            _style_header_cell(ws.cell(5, col), h)

        row = 6
        total = 0.0
        for i, r in enumerate(data):
            bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
            if key == 'balance':
                bal = r['balance']
                side = 'Cr (payable)' if bal > 0.005 else 'Dr (advance)' if bal < -0.005 else 'Nil'
                vals = [r['coord'], r['commission'], r['paid'], r['tds'], abs(bal), side]
            else:
                total += r['amount']
                vals = [r['date'], r['coord'], r['text'], r.get('note') or '', r['amount']]
            for col, (v, f, a) in enumerate(zip(vals, fmts, aligns), 1):
                _style_data_cell(ws.cell(row, col), v, bg=bg, align=a, number_fmt=f)
            ws.row_dimensions[row].height = 17
            row += 1

        if data and key != 'balance':
            for col in range(1, n + 1):
                cell = ws.cell(row, col)
                if col == 1:
                    _style_data_cell(cell, 'TOTAL', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
                elif col == 2:
                    _style_data_cell(cell, f'{len(data)} entries', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True)
                elif col == n:
                    _style_data_cell(cell, total, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True,
                                     align='right', number_fmt='#,##0.00')
                else:
                    cell.fill, cell.border = _fill(C_TOTAL_BG), _border()

        widths = [24, 16, 14, 14, 16, 14] if key == 'balance' else [13, 24, 44, 34, 16]
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w

    safe   = re.sub(r'[^A-Za-z0-9]+', '', selected.full_name) if selected else 'All'
    period = re.sub(r'\s+', '', ctx['period_label'])
    tag    = keys[0].capitalize() if len(keys) == 1 else 'AllKPIs'
    fname  = f'CommissionKPI_{tag}_{safe}_{period}.xlsx'
    path   = os.path.join(output_dir, fname)
    wb.save(path)
    return path


@app.route('/admin/commission_ledger/kpi_download')
@login_required
@roles_required(*COMMISSION_VIEW_ROLES)
def commission_kpi_download():
    key = request.args.get('kpi', '')
    if key == 'all':
        keys = [k for k in KPI_SHEET_TITLES if k != 'unlinked' or _commission_ledger_context()['split']['unlinked']]
    elif key in KPI_SHEET_TITLES:
        keys = [key]
    else:
        flash('Unknown KPI.', 'danger')
        return redirect(url_for('commission_ledger'))

    ctx  = _commission_ledger_context()
    path = build_commission_kpi_excel(ctx, keys, tempfile.gettempdir())
    return send_file(path, as_attachment=True, download_name=os.path.basename(path),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
@app.route('/admin/commissions/payment/new', methods=['POST'])
@login_required
@roles_required('admin', 'director', 'finance')
@limiter.limit('30 per minute')
def add_coordinator_payment():
    back   = request.referrer or url_for('commission_ledger')
    coord  = _resolve_party(request.form.get('coordinator_id'))
    amount = _safe_float(request.form.get('amount'))
    tds    = _compute_tds(amount, request.form)
    if not coord or amount <= 0:
        flash('Please provide a valid coordinator and amount.', 'danger')
        return redirect(back)
    if tds > amount:
        flash('TDS cannot be more than the amount paid.', 'danger')
        return redirect(back)

    p_date = _parse_iso_date(request.form.get('payment_date'), date.today())
    if p_date > date.today():
        flash('Payment date cannot be in the future.', 'danger')
        return redirect(back)

    db.session.add(CoordinatorPayment(
        **_party_cols(coord), payment_date=p_date, amount=amount, tds_amount=tds,
        method=_clean(request.form.get('method', ''), 50) or None,
        reference_no=_clean(request.form.get('reference_no', ''), 100) or None,
        notes=_clean(request.form.get('notes', ''), 300) or None,
        created_by=current_user.id,
    ))
    db.session.commit()
    flash(f'Payment of ₹{amount:,.0f}' + (f' (+ TDS ₹{tds:,.0f})' if tds else '')
          + f' recorded for {coord.full_name}.', 'success')
    return redirect(back)
 
 
@app.route('/admin/commissions/payment/<int:payid>/delete', methods=['POST'])
@login_required
@roles_required('admin','director','finance')
def delete_coordinator_payment(payid):
    pay = CoordinatorPayment.query.get_or_404(payid)
    db.session.delete(pay)
    db.session.commit()
    flash('Payment entry deleted.', 'warning')
    return redirect(request.referrer or url_for('commission_ledger'))
 
 
@app.route('/admin/commissions/opening', methods=['POST'])
@login_required
@roles_required('admin', 'director', 'finance')
def set_coordinator_opening():
    back   = request.referrer or url_for('commission_ledger')
    coord  = _resolve_party(request.form.get('coordinator_id'))
    side   = request.form.get('side')
    as_of  = _parse_iso_date(request.form.get('as_of_date'))
    amount = _safe_float(request.form.get('amount'))
    if not coord or side not in ('Dr', 'Cr') or not as_of:
        flash('Choose a coordinator, side and date for the opening balance.', 'danger')
        return redirect(back)

    ob = CoordinatorOpeningBalance.query.filter(
        _party_clause(CoordinatorOpeningBalance, coord)).first()
    if amount <= 0:
        if ob:
            db.session.delete(ob)
            db.session.commit()
        flash(f'Opening balance cleared for {coord.full_name}.', 'warning')
        return redirect(back)

    if not ob:
        ob = CoordinatorOpeningBalance(**_party_cols(coord))
        db.session.add(ob)
    ob.as_of_date, ob.amount, ob.side, ob.updated_by = as_of, amount, side, current_user.id
    db.session.commit()
    flash(f'Opening balance for {coord.full_name} set to ₹{amount:,.0f} {side} '
          f'as of {as_of.strftime("%d %b %Y")}.', 'success')
    return redirect(back)
@app.route('/projects/<int:pid>/expenses', methods=['POST'])
@login_required
@roles_required('admin', 'documents','office','documents_k')
def update_expense(pid):
    proj         = Project.query.get_or_404(pid)
    expense_type = _clean(request.form.get('expense_type', ''), 50)
    if expense_type not in ('CD Payment', 'Meter', 'Load', 'Additional'):
        flash('Invalid expense type.', 'danger')
        return redirect(url_for('documents', pid=pid))
    amount       = _safe_float(request.form.get('amount'))
    paid_by      = request.form.get('paid_by', 'Customer')
    paid_date    = request.form.get('paid_date')
    notes        = _clean(request.form.get('notes', ''), 500)

    existing = ProjectExpense.query.filter_by(project_id=pid, expense_type=expense_type).first()
    if existing:
        existing.amount    = amount
        existing.paid_by   = paid_by
        existing.paid_date = date.fromisoformat(paid_date) if paid_date else existing.paid_date
        existing.notes     = notes
        existing.recorded_by = current_user.id
    else:
        db.session.add(ProjectExpense(
            project_id=pid, expense_type=expense_type, amount=amount,
            paid_by=paid_by, paid_date=date.fromisoformat(paid_date) if paid_date else None,
            notes=notes, recorded_by=current_user.id,
        ))

    log_action(pid, f'{expense_type} recorded: paid by {paid_by}, ₹{amount:,.0f}', new_val=paid_by)
    if paid_by == 'Company':
        for u in User.query.filter_by(role='payments', is_active=True).all():
            create_notification(u.id, pid,
                f'{proj.project_code} — {proj.customer.name}: {expense_type} of '
                f'₹{amount:,.0f} paid by company. To be recovered from customer.', 'task')
    db.session.commit()
    flash(f'{expense_type} updated.', 'success')
    return redirect(url_for('documents', pid=pid))
@app.route('/projects/<int:pid>/bank_excess/save', methods=['POST'])
@login_required
@roles_required('admin', 'payments')
def save_bank_excess(pid):
    proj = Project.query.get_or_404(pid)
    if proj.project_type != 'Loan':
        flash('Bank excess only applies to Loan projects.', 'danger')
        return redirect(url_for('project_detail', pid=pid))

    exc = proj.bank_excess or BankExcessReturn(project_id=pid)
    new_amount = _safe_float(request.form.get('excess_amount'))
    if exc.id and new_amount < float(exc.adjusted_amount or 0) - 0.01:
        flash(f'₹{float(exc.adjusted_amount):,.0f} is already adjusted to other customers. '
              'Reverse those adjustments before reducing the excess below that.', 'danger')
        return redirect(url_for('project_detail', pid=pid))

    exc.excess_amount  = new_amount
    exc.received_date  = date.fromisoformat(request.form['received_date']) if request.form.get('received_date') else None
    exc.notes          = _clean(request.form.get('notes', ''), 300) or None
    exc.recorded_by    = current_user.id

    if not exc.id:
        db.session.add(exc)

    log_action(pid, f'Bank excess recorded: ₹{float(exc.excess_amount):,.0f}',
               new_val=str(exc.excess_amount))

    for u in User.query.filter_by(role='payments', is_active=True).all():
        if u.id != current_user.id:
            create_notification(u.id, pid,
                f'{proj.project_code} — {proj.customer.name}: Bank excess of '
                f'₹{float(exc.excess_amount):,.0f} recorded. To be returned.', 'task')

    db.session.commit()
    flash(f'Bank excess of ₹{float(exc.excess_amount):,.0f} recorded.', 'success')
    return redirect(url_for('project_detail', pid=pid))
 
 
@app.route('/projects/<int:pid>/bank_excess/return', methods=['POST'])
@login_required
@roles_required('admin', 'payments')
def return_bank_excess(pid):
    exc = BankExcessReturn.query.filter_by(project_id=pid).first_or_404()
    action = request.form.get('action', 'Returned')
    if action not in ('Returned', 'Retained', 'Adjusted'):
        flash('Please choose a valid settlement option.', 'danger')
        return redirect(url_for('project_detail', pid=pid))
    left = exc.remaining
    if exc.returned or left <= 0.01:
        flash('Nothing left to settle on this bank excess.', 'warning')
        return redirect(url_for('project_detail', pid=pid))

    exc.returned            = True
    exc.action               = action
    exc.returned_to          = request.form.get('returned_to') if action == 'Returned' else None
    exc.returned_date        = date.fromisoformat(request.form['returned_date']) if request.form.get('returned_date') else date.today()
    exc.returned_method      = request.form.get('returned_method') or None
    exc.returned_reference   = _clean(request.form.get('returned_reference', ''), 100) or None
    exc.returned_notes       = _clean(request.form.get('returned_notes', ''), 300) or None

    log_action(pid, f'Bank excess settled: ₹{left:,.0f} — {exc.action_label}', new_val=action)
    db.session.flush()
    auto_advance_stage(exc.project)
    db.session.commit()
    flash(f'Bank excess of ₹{left:,.0f} marked as {exc.action_label}.', 'success')
    return redirect(url_for('project_detail', pid=pid))
@app.route('/payment_excess/<int:eid>/settle', methods=['POST'])
@login_required
@roles_required('admin', 'payments')
def settle_payment_excess(eid):
    exc = PaymentExcess.query.get_or_404(eid)
    action = request.form.get('action')
    if action not in ('Returned', 'Retained', 'Adjusted'):
        flash('Please choose a valid settlement option.', 'danger')
        return redirect(url_for('project_detail', pid=exc.project_id))
    left = exc.remaining
    if exc.status != 'Pending' or left <= 0.01:
        flash('Nothing left to settle on this excess.', 'warning')
        return redirect(url_for('project_detail', pid=exc.project_id))

    exc.action               = action
    exc.returned_to          = request.form.get('returned_to') if action == 'Returned' else None
    exc.settlement_method    = request.form.get('settlement_method') or None
    exc.settlement_date      = date.fromisoformat(request.form['settlement_date']) if request.form.get('settlement_date') else date.today()
    exc.settlement_reference = _clean(request.form.get('settlement_reference', ''), 100) or None
    exc.settlement_notes     = _clean(request.form.get('settlement_notes', ''), 300) or None
    exc.status               = 'Settled'
    exc.settled_by           = current_user.id

    log_action(exc.project_id,
        f'Payment excess of ₹{left:,.0f} settled: {exc.action_label}',
        new_val=exc.action)
    db.session.flush()
    auto_advance_stage(exc.project)
    db.session.commit()
    flash(f'Excess of ₹{left:,.0f} marked as {exc.action_label}.', 'success')
    return redirect(url_for('project_detail', pid=exc.project_id))
# def _build_project_ledger(proj):
#     """Tally-style party ledger. Dr = customer owes, Cr = customer paid/credited.
#     Closing balance > 0 → customer owes; < 0 → we hold their excess."""
#     entries = []

#     def add(d, kind, desc, dr=0.0, cr=0.0):
#         entries.append({'date': d, 'kind': kind, 'desc': desc, 'dr': dr, 'cr': cr})

#     created = proj.created_at.date()
#     add(created, 'Contract', 'Contract amount', dr=float(proj.total_amount or 0))

#     for e in proj.expenses:
#         if e.paid_by == 'Company' and float(e.amount or 0) > 0:
#             add(e.paid_date or e.created_at.date(), 'Expense',
#                 f'{e.expense_type} paid by company', dr=float(e.amount))
#             if e.recovered:
#                 add(e.recovered_date or e.updated_at.date(), 'Recovery',
#                     f'{e.expense_type} recovered', cr=float(e.amount))

#     for p in proj.payments:
#         label = f'{p.payment_source} {p.instalment or ""} payment ({p.payment_type})'.replace('  ', ' ')
#         if p.reference_no:
#             label += f' · ref {p.reference_no}'
#         add(p.payment_date, 'Receipt', label, cr=float(p.amount))

#     for w in proj.waivers:
#         add(w.waived_date or w.created_at.date(), 'Write-off', w.reason, cr=float(w.amount))

#     sub = proj.subsidy
#     if sub and sub.status == 'Received':
#         sd = sub.updated_at.date() if sub.updated_at else created
#         if float(sub.customer_share or 0) > 0:
#             add(sd, 'Subsidy', 'Subsidy — customer share', cr=float(sub.customer_share))
#         if float(sub.company_share or 0) > 0:
#             add(sd, 'Subsidy', 'Subsidy — company share', cr=float(sub.company_share))

#     # Settled excess (non-transferred part leaves the ledger as a debit)
#     settled_bank_rows = False
#     for exc in proj.payment_excesses:
#         if exc.status == 'Settled':
#             if exc.source == 'Bank':
#                 settled_bank_rows = True
#             if exc.remaining > 0.01:
#                 add(exc.settlement_date or exc.detected_date, 'Excess', exc.action_label, dr=exc.remaining)
#     be = proj.bank_excess
#     if be and be.returned and not settled_bank_rows and be.remaining > 0.01:
#         add(be.returned_date or created, 'Excess', be.action_label, dr=be.remaining)

#     for a in proj.adjustments_out:
#         if a.status == 'Active':
#             add(a.adjust_date, 'Adjustment',
#                 f'Excess adjusted to {a.to_project.project_code} — {a.to_project.customer.name}',
#                 dr=float(a.amount))
#     for a in proj.adjustments_in:
#         if a.status == 'Active':
#             add(a.adjust_date, 'Adjustment',
#                 f'Adjusted from {a.from_project.project_code} — {a.from_project.customer.name}',
#                 cr=float(a.amount))

#     entries = [e for _, e in sorted(enumerate(entries), key=lambda t: (t[1]['date'], t[0]))]
#     bal = 0.0
#     for e in entries:
#         bal += e['dr'] - e['cr']
#         e['balance'] = round(bal, 2)
#     totals = {'dr': sum(e['dr'] for e in entries), 'cr': sum(e['cr'] for e in entries),
#               'closing': round(bal, 2)}
#     return entries, totals


def _has_active_outgoing_adjustments(proj):
    return any(a.status == 'Active' for a in proj.adjustments_out)


# @app.route('/projects/<int:pid>/ledger')
# @login_required
# @roles_required('admin', 'payments', 'director')
# def project_ledger(pid):
#     proj = Project.query.get_or_404(pid)
#     entries, totals = _build_project_ledger(proj)
#     return render_template('project_ledger.html', proj=proj, entries=entries, totals=totals)


@app.route('/api/adjustment_targets')
@login_required
@roles_required('admin', 'payments')
@limiter.limit('60 per minute')
def api_adjustment_targets():
    q   = _clean(request.args.get('q', ''), 80)
    exclude = request.args.get('exclude', type=int)
    if len(q) < 2:
        return jsonify([])
    query = (Project.query.join(Customer)
             .filter(Project.status.notin_(['Cancelled', 'OnHold']),
                     Project.work_category != 'Outside',
                     Customer.name.ilike(f'%{q}%') | Project.project_code.ilike(f'%{q}%')))
    if exclude:
        query = query.filter(Project.id != exclude)
    out = []
    for p in query.order_by(Project.updated_at.desc()).limit(15).all():
        pend = p.pending_amount
        if pend > 0.01:
            out.append({'code': p.project_code, 'name': p.customer.name, 'pending': round(pend, 2)})
    return jsonify(out)


@app.route('/payment_excess/<int:eid>/adjust', methods=['POST'])
@login_required
@roles_required('admin', 'payments')
@limiter.limit('30 per minute')
def adjust_excess_to_project(eid):
    exc  = PaymentExcess.query.with_for_update().filter_by(id=eid).first_or_404()
    src  = exc.project
    back = url_for('project_detail', pid=src.id)         

    if exc.status != 'Pending' or exc.remaining <= 0.01:
        flash('This excess has nothing left to adjust.', 'warning')
        return redirect(back)

    code   = _clean(request.form.get('target_code', ''), 20)
    target = Project.query.filter_by(project_code=code).first()
    amount = _safe_float(request.form.get('amount'))
    notes  = _clean(request.form.get('notes', ''), 300) or None
    try:
        adj_date = (date.fromisoformat(request.form['adjust_date'])
                    if request.form.get('adjust_date') else date.today())
    except ValueError:
        flash('Invalid date.', 'danger')
        return redirect(back)

    err = None
    if not target:
        err = f'No project found with MNRE number "{code}".'
    elif target.id == src.id:
        err = 'Choose a different project — this excess already belongs to this one.'
    elif target.status in ('Cancelled', 'OnHold') or target.work_category == 'Outside':
        err = 'Target project cannot receive adjustments (cancelled, on hold or outside work).'
    elif amount <= 0:
        err = 'Enter an amount greater than zero.'
    elif adj_date > date.today():
        err = 'Adjustment date cannot be in the future.'
    elif amount > exc.remaining + 0.01:
        err = f'Only ₹{exc.remaining:,.0f} of this excess is left to adjust.'
    elif amount > target.pending_amount + 0.01:
        err = f'{target.project_code} has only ₹{target.pending_amount:,.0f} pending.'
    if err:
        flash(err, 'danger')
        return redirect(back)

    adj = PaymentAdjustment(excess=exc, from_project=src, to_project=target,
                            amount=amount, adjust_date=adj_date, notes=notes,
                            created_by=current_user.id)
    db.session.add(adj)
    exc.adjusted_amount = float(exc.adjusted_amount or 0) + amount

    if exc.remaining <= 0.01:
        exc.status               = 'Settled'
        exc.action               = 'Adjusted'
        exc.returned_to          = None
        exc.settlement_date      = adj_date
        exc.settlement_notes     = 'Fully adjusted to other customer dues (see ledger).'
        exc.settled_by           = current_user.id

    src_tag = f'{src.project_code} — {src.customer.name}'
    tgt_tag = f'{target.project_code} — {target.customer.name}'
    log_action(src.id,    f'Excess ₹{amount:,.0f} adjusted to {tgt_tag}', new_val=str(amount))
    log_action(target.id, f'₹{amount:,.0f} adjusted from {src_tag} excess', new_val=str(amount))
    for u in User.query.filter_by(role='payments', is_active=True).all():
        if u.id != current_user.id:
            create_notification(u.id, target.id,
                f'{tgt_tag}: ₹{amount:,.0f} adjusted from {src_tag} excess.', 'info')

    db.session.flush()
    db.session.expire(target, ['adjustments_in'])
    db.session.expire(src, ['adjustments_out'])
    auto_advance_stage(target)
    auto_advance_stage(src)
    db.session.commit()
    flash(f'₹{amount:,.0f} adjusted from {src.project_code} to {target.project_code}.', 'success')
    return redirect(back)


@app.route('/payment_adjustments/<int:aid>/reverse', methods=['POST'])
@login_required
@roles_required('admin')
def reverse_payment_adjustment(aid):
    adj    = PaymentAdjustment.query.get_or_404(aid)
    reason = _clean(request.form.get('reason', ''), 300)
    back   = request.referrer or url_for('project_detail', pid=adj.from_project_id)

    if adj.status != 'Active':
        flash('This adjustment is already reversed.', 'warning')
        return redirect(back)

    if adj.bank_excess_id:
        be = adj.bank_excess
        if be.returned and be.action != 'Adjusted':
            flash('The remaining bank excess was settled another way — undo that settlement first.', 'danger')
            return redirect(back)
        be.adjusted_amount = max(0, float(be.adjusted_amount or 0) - float(adj.amount))
        if be.returned:
            be.returned = False
            be.action = None
            be.returned_date = be.returned_notes = None
    else:
        exc = adj.excess
        if exc.status == 'Settled' and exc.action != 'Adjusted':
            flash('The remaining excess was settled another way — undo that settlement first.', 'danger')
            return redirect(back)
        exc.adjusted_amount = max(0, float(exc.adjusted_amount or 0) - float(adj.amount))
        if exc.status == 'Settled':
            exc.status = 'Pending'
            exc.action = None
            exc.settlement_date = exc.settlement_notes = exc.settled_by = None

    adj.status         = 'Reversed'
    adj.reversed_by    = current_user.id
    adj.reversed_at    = datetime.utcnow()
    adj.reverse_reason = reason or None

    src, tgt = adj.from_project, adj.to_project
    log_action(src.id, f'Excess adjustment of ₹{float(adj.amount):,.0f} to {tgt.project_code} reversed. '
                       f'Reason: {reason or "Not provided"}', old_val='Active', new_val='Reversed')
    log_action(tgt.id, f'Adjustment of ₹{float(adj.amount):,.0f} from {src.project_code} reversed',
               old_val='Active', new_val='Reversed')

    db.session.flush()
    db.session.expire(tgt, ['adjustments_in'])
    db.session.expire(src, ['adjustments_out', 'bank_excess'])
    if tgt.status in ('Closed', 'Completed') and tgt.pending_amount > 0.01:
        tgt.status, tgt.stage = 'InProgress', 'Payment'
        tgt.staged_changed_at = datetime.utcnow()
    auto_advance_stage(tgt)
    db.session.commit()
    flash('Adjustment reversed.', 'warning')
    return redirect(back)
def _build_project_ledger(proj):
    """Tally-style party ledger. Dr = customer owes, Cr = customer paid/credited.
    Closing balance > 0 → customer owes; < 0 → we hold their excess."""
    entries = []

    def add(d, kind, desc, dr=0.0, cr=0.0):
        entries.append({'date': d, 'kind': kind, 'desc': desc, 'dr': dr, 'cr': cr})

    created = proj.created_at.date()
    add(created, 'Contract', 'Contract amount', dr=float(proj.total_amount or 0))

    for e in proj.expenses:
        if e.paid_by == 'Company' and float(e.amount or 0) > 0:
            add(e.paid_date or e.created_at.date(), 'Expense',
                f'{e.expense_type} paid by company', dr=float(e.amount))
            if e.recovered:
                add(e.recovered_date or e.updated_at.date(), 'Recovery',
                    f'{e.expense_type} recovered', cr=float(e.amount))

    for p in proj.payments:
        label = f'{p.payment_source} {p.instalment or ""} payment ({p.payment_type})'.replace('  ', ' ')
        if p.reference_no:
            label += f' · ref {p.reference_no}'
        add(p.payment_date, 'Receipt', label, cr=float(p.amount))

    for w in proj.waivers:
        add(w.waived_date or w.created_at.date(), 'Write-off', w.reason, cr=float(w.amount))

    sub = proj.subsidy
    if sub and sub.status == 'Received':
        sd = sub.updated_at.date() if sub.updated_at else created
        if float(sub.customer_share or 0) > 0:
            add(sd, 'Subsidy', 'Subsidy — customer share', cr=float(sub.customer_share))
        if float(sub.company_share or 0) > 0:
            add(sd, 'Subsidy', 'Subsidy — company share', cr=float(sub.company_share))

    # Settled excess (non-transferred part leaves the ledger as a debit)
    settled_bank_rows = False
    for exc in proj.payment_excesses:
        if exc.status == 'Settled':
            if exc.source == 'Bank':
                settled_bank_rows = True
            if exc.remaining > 0.01:
                add(exc.settlement_date or exc.detected_date, 'Excess', exc.action_label, dr=exc.remaining)
    be = proj.bank_excess
    if be and be.returned and not settled_bank_rows and be.remaining > 0.01:
        add(be.returned_date or created, 'Excess', be.action_label, dr=be.remaining)

    for a in proj.adjustments_out:
        if a.status == 'Active':
            add(a.adjust_date, 'Adjustment',
                f'Excess adjusted to {a.to_project.project_code} — {a.to_project.customer.name}',
                dr=float(a.amount))
    for a in proj.adjustments_in:
        if a.status == 'Active':
            add(a.adjust_date, 'Adjustment',
                f'Adjusted from {a.from_project.project_code} — {a.from_project.customer.name}',
                cr=float(a.amount))

    entries = [e for _, e in sorted(enumerate(entries), key=lambda t: (t[1]['date'], t[0]))]
    bal = 0.0
    for e in entries:
        bal += e['dr'] - e['cr']
        e['balance'] = round(bal, 2)
    totals = {'dr': sum(e['dr'] for e in entries), 'cr': sum(e['cr'] for e in entries),
              'closing': round(bal, 2)}
    return entries, totals


# def _has_active_outgoing_adjustments(proj):
#     return any(a.status == 'Active' for a in proj.adjustments_out)


@app.route('/projects/<int:pid>/ledger')
@login_required
@roles_required('admin', 'payments', 'director')
def project_ledger(pid):
    proj = Project.query.get_or_404(pid)
    entries, totals = _build_project_ledger(proj)
    return render_template('project_ledger.html', proj=proj, entries=entries, totals=totals)


# @app.route('/api/adjustment_targets')
# @login_required
# @roles_required('admin', 'payments')
# @limiter.limit('60 per minute')
# def api_adjustment_targets():
#     q   = _clean(request.args.get('q', ''), 80)
#     exclude = request.args.get('exclude', type=int)
#     if len(q) < 2:
#         return jsonify([])
#     query = (Project.query.join(Customer)
#              .filter(Project.status.notin_(['Cancelled', 'OnHold']),
#                      Project.work_category != 'Outside',
#                      Customer.name.ilike(f'%{q}%') | Project.project_code.ilike(f'%{q}%')))
#     if exclude:
#         query = query.filter(Project.id != exclude)
#     out = []
#     for p in query.order_by(Project.updated_at.desc()).limit(15).all():
#         pend = p.pending_amount
#         if pend > 0.01:
#             out.append({'code': p.project_code, 'name': p.customer.name, 'pending': round(pend, 2)})
#     return jsonify(out)


# @app.route('/payment_excess/<int:eid>/adjust', methods=['POST'])
# @login_required
# @roles_required('admin', 'payments')
# @limiter.limit('30 per minute')
# def adjust_excess_to_project(eid):
#     exc  = PaymentExcess.query.with_for_update().filter_by(id=eid).first_or_404()
#     src  = exc.project
#     back = url_for('project_detail', pid=src.id) + '#payments'

#     if exc.status != 'Pending' or exc.remaining <= 0.01:
#         flash('This excess has nothing left to adjust.', 'warning')
#         return redirect(back)

#     code   = _clean(request.form.get('target_code', ''), 20)
#     target = Project.query.filter_by(project_code=code).first()
#     amount = _safe_float(request.form.get('amount'))
#     notes  = _clean(request.form.get('notes', ''), 300) or None
#     try:
#         adj_date = (date.fromisoformat(request.form['adjust_date'])
#                     if request.form.get('adjust_date') else date.today())
#     except ValueError:
#         flash('Invalid date.', 'danger')
#         return redirect(back)

#     err = None
#     if not target:
#         err = f'No project found with MNRE number "{code}".'
#     elif target.id == src.id:
#         err = 'Choose a different project — this excess already belongs to this one.'
#     elif target.status in ('Cancelled', 'OnHold') or target.work_category == 'Outside':
#         err = 'Target project cannot receive adjustments (cancelled, on hold or outside work).'
#     elif amount <= 0:
#         err = 'Enter an amount greater than zero.'
#     elif adj_date > date.today():
#         err = 'Adjustment date cannot be in the future.'
#     elif amount > exc.remaining + 0.01:
#         err = f'Only ₹{exc.remaining:,.0f} of this excess is left to adjust.'
#     elif amount > target.pending_amount + 0.01:
#         err = f'{target.project_code} has only ₹{target.pending_amount:,.0f} pending.'
#     if err:
#         flash(err, 'danger')
#         return redirect(back)

#     adj = PaymentAdjustment(excess=exc, from_project=src, to_project=target,
#                             amount=amount, adjust_date=adj_date, notes=notes,
#                             created_by=current_user.id)
#     db.session.add(adj)
#     exc.adjusted_amount = float(exc.adjusted_amount or 0) + amount

#     if exc.remaining <= 0.01:
#         exc.status               = 'Settled'
#         exc.action               = 'Adjusted'
#         exc.returned_to          = None
#         exc.settlement_date      = adj_date
#         exc.settlement_notes     = 'Fully adjusted to other customer dues (see ledger).'
#         exc.settled_by           = current_user.id

#     src_tag = f'{src.project_code} — {src.customer.name}'
#     tgt_tag = f'{target.project_code} — {target.customer.name}'
#     log_action(src.id,    f'Excess ₹{amount:,.0f} adjusted to {tgt_tag}', new_val=str(amount))
#     log_action(target.id, f'₹{amount:,.0f} adjusted from {src_tag} excess', new_val=str(amount))
#     for u in User.query.filter_by(role='payments', is_active=True).all():
#         if u.id != current_user.id:
#             create_notification(u.id, target.id,
#                 f'{tgt_tag}: ₹{amount:,.0f} adjusted from {src_tag} excess.', 'info')

#     db.session.flush()
#     db.session.expire(target, ['adjustments_in'])
#     db.session.expire(src, ['adjustments_out'])
#     auto_advance_stage(target)
#     auto_advance_stage(src)
#     db.session.commit()
#     flash(f'₹{amount:,.0f} adjusted from {src.project_code} to {target.project_code}.', 'success')
#     return redirect(back)


# @app.route('/payment_adjustments/<int:aid>/reverse', methods=['POST'])
# @login_required
# @roles_required('admin')
# def reverse_payment_adjustment(aid):
#     adj    = PaymentAdjustment.query.get_or_404(aid)
#     reason = _clean(request.form.get('reason', ''), 300)
#     back   = request.referrer or url_for('project_detail', pid=adj.from_project_id)

#     if adj.status != 'Active':
#         flash('This adjustment is already reversed.', 'warning')
#         return redirect(back)
#     exc = adj.excess
#     if exc.status == 'Settled' and exc.action != 'Adjusted':
#         flash('The remaining excess was settled another way — undo that settlement first.', 'danger')
#         return redirect(back)

#     adj.status         = 'Reversed'
#     adj.reversed_by    = current_user.id
#     adj.reversed_at    = datetime.utcnow()
#     adj.reverse_reason = reason or None
#     exc.adjusted_amount = max(0, float(exc.adjusted_amount or 0) - float(adj.amount))
#     if exc.status == 'Settled':
#         exc.status = 'Pending'
#         exc.action = None
#         exc.settlement_date = exc.settlement_notes = exc.settled_by = None

#     src, tgt = adj.from_project, adj.to_project
#     log_action(src.id, f'Excess adjustment of ₹{float(adj.amount):,.0f} to {tgt.project_code} reversed. '
#                        f'Reason: {reason or "Not provided"}', old_val='Active', new_val='Reversed')
#     log_action(tgt.id, f'Adjustment of ₹{float(adj.amount):,.0f} from {src.project_code} reversed',
#                old_val='Active', new_val='Reversed')

#     db.session.flush()
#     db.session.expire(tgt, ['adjustments_in'])
#     db.session.expire(src, ['adjustments_out'])
#     if tgt.status in ('Closed', 'Completed') and tgt.pending_amount > 0.01:
#         tgt.status, tgt.stage = 'InProgress', 'Payment'
#         tgt.staged_changed_at = datetime.utcnow()
#     auto_advance_stage(tgt)
#     db.session.commit()
#     flash('Adjustment reversed.', 'warning')
#     return redirect(back)
@app.route('/projects/<int:pid>/bank_excess/adjust', methods=['POST'])
@login_required
@roles_required('admin', 'payments')
@limiter.limit('30 per minute')
def adjust_bank_excess_to_project(pid):
    src  = Project.query.get_or_404(pid)
    exc  = BankExcessReturn.query.with_for_update().filter_by(project_id=pid).first()
    back = url_for('project_detail', pid=src.id)          

    if not exc or exc.returned or exc.remaining <= 0.01:
        flash('This bank excess has nothing left to adjust.', 'warning')
        return redirect(back)
    if PaymentExcess.query.filter_by(project_id=pid, source='Bank', status='Pending').first():
        flash('A pending bank-source excess record also exists for this project (same overshoot). '
              'Adjust from that record in the Excess Payment card instead.', 'danger')
        return redirect(back)

    code   = _clean(request.form.get('target_code', ''), 20)
    target = Project.query.filter_by(project_code=code).first()
    amount = _safe_float(request.form.get('amount'))
    notes  = _clean(request.form.get('notes', ''), 300) or None
    try:
        adj_date = (date.fromisoformat(request.form['adjust_date'])
                    if request.form.get('adjust_date') else date.today())
    except ValueError:
        flash('Invalid date.', 'danger')
        return redirect(back)

    err = None
    if not target:
        err = f'No project found with MNRE number "{code}".'
    elif target.id == src.id:
        err = 'Choose a different project.'
    elif target.status in ('Cancelled', 'OnHold') or target.work_category == 'Outside':
        err = 'Target project cannot receive adjustments (cancelled, on hold or outside work).'
    elif amount <= 0:
        err = 'Enter an amount greater than zero.'
    elif adj_date > date.today():
        err = 'Adjustment date cannot be in the future.'
    elif amount > exc.remaining + 0.01:
        err = f'Only ₹{exc.remaining:,.0f} of this bank excess is left to adjust.'
    elif amount > target.pending_amount + 0.01:
        err = f'{target.project_code} has only ₹{target.pending_amount:,.0f} pending.'
    if err:
        flash(err, 'danger')
        return redirect(back)

    db.session.add(PaymentAdjustment(
        bank_excess=exc, from_project=src, to_project=target,
        amount=amount, adjust_date=adj_date, notes=notes, created_by=current_user.id))
    exc.adjusted_amount = float(exc.adjusted_amount or 0) + amount

    if exc.remaining <= 0.01:
        exc.returned        = True
        exc.action          = 'Adjusted'
        exc.returned_to     = None
        exc.returned_date   = adj_date
        exc.returned_notes  = 'Fully adjusted to other customer dues (see ledger).'

    src_tag = f'{src.project_code} — {src.customer.name}'
    tgt_tag = f'{target.project_code} — {target.customer.name}'
    log_action(src.id,    f'Bank excess ₹{amount:,.0f} adjusted to {tgt_tag}', new_val=str(amount))
    log_action(target.id, f'₹{amount:,.0f} adjusted from {src_tag} bank excess', new_val=str(amount))
    for u in User.query.filter_by(role='payments', is_active=True).all():
        if u.id != current_user.id:
            create_notification(u.id, target.id,
                f'{tgt_tag}: ₹{amount:,.0f} adjusted from {src_tag} bank excess.', 'info')

    db.session.flush()
    db.session.expire(target, ['adjustments_in'])
    db.session.expire(src, ['adjustments_out', 'bank_excess'])
    auto_advance_stage(target)
    auto_advance_stage(src)
    db.session.commit()
    flash(f'₹{amount:,.0f} adjusted from {src.project_code} to {target.project_code}.', 'success')
    return redirect(back)
@app.route('/projects/<int:pid>/expenses/<int:eid>/mark_recovered', methods=['POST'])
@login_required
@roles_required('admin', 'payments')
def mark_expense_recovered(pid, eid):
    expense                    = ProjectExpense.query.get_or_404(eid)
    expense.recovered          = True
    expense.recovered_date     = date.fromisoformat(request.form['recovery_date']) if request.form.get('recovery_date') else date.today()
    expense.recovery_method    = request.form.get('recovery_method') or None
    expense.recovery_reference = _clean(request.form.get('recovery_reference', ''), 100) or None
    expense.recovery_notes     = _clean(request.form.get('recovery_notes', ''), 300) or None
    log_action(pid, f'{expense.expense_type} marked as recovered from customer')
    db.session.commit()
    flash(f'{expense.expense_type} marked as recovered.', 'success')
    return redirect(url_for('project_detail', pid=pid))


@app.route('/projects/<int:pid>/update_status', methods=['POST'])
@login_required
def update_status(pid):
    proj       = Project.query.get_or_404(pid)
    new_status = request.form.get('status')
    new_stage  = request.form.get('stage')
    old_status = proj.status

    if proj.status in ('Cancelled', 'OnHold'):
        flash('Cannot update status of a Cancelled or On Hold project.', 'danger')
        return redirect(url_for('project_detail', pid=pid))
    if proj.status in ('Closed', 'Completed') and current_user.role != 'admin':
        flash('This project is closed. Only admin can change its status.', 'danger')
        return redirect(url_for('project_detail', pid=pid))
    if new_stage:
        proj.stage = new_stage
        if not new_status:
            new_status = STAGE_STATUS_MAP.get(new_stage, proj.status)
    if new_status:
        proj.status = new_status
    if proj.status == 'Completed':
        if not proj.app_install or proj.app_install.status != 'Completed':
            if current_user.role != 'admin':
                flash('Project cannot be marked Completed until App Installation is done.', 'danger')
                proj.status = old_status

    log_action(pid, 'Status updated', old_val=old_status, new_val=proj.status)

    if proj.status in ('Completed', 'Closed') and proj.status != old_status and proj.work_category != 'Outside':
        create_service_schedule(proj)

    db.session.commit()
    flash('Project status updated.', 'success')
    return redirect(url_for('project_detail', pid=pid))

@app.route('/projects/<int:pid>/cancel', methods=['POST'])
@login_required
@roles_required('admin', 'coordinator', 'documents','office','documents_k','director')
def cancel_project(pid):
    proj = Project.query.get_or_404(pid)
    if current_user.role == 'coordinator' and proj.coordinator_id != current_user.id:
        flash('You can only cancel your own projects.', 'danger')
        return redirect(url_for('project_detail', pid=pid))
    if proj.status == 'Cancelled':
        flash('Project is already cancelled.', 'warning')
        return redirect(url_for('project_detail', pid=pid))
    if proj.status == 'Closed':
        flash('Closed projects cannot be cancelled.', 'danger')
        return redirect(url_for('project_detail', pid=pid))

    old_status  = proj.status
    proj.status = 'Cancelled'
    reason      = _clean(request.form.get('reason', ''), 500)
    log_action(pid, f'Project cancelled. Reason: {reason or "No reason provided"}',
               old_val=old_status, new_val='Cancelled')
    if proj.doc_staff_id:
        create_notification(proj.doc_staff_id, pid,
            f'Project {proj.project_code} — {proj.customer.name} has been cancelled.', 'warning')
    if proj.coordinator_id and proj.coordinator_id != current_user.id:
        create_notification(proj.coordinator_id, pid,
            f'Project {proj.project_code} — {proj.customer.name} has been cancelled by {current_user.full_name}.',
            'warning')
    db.session.commit()
    flash(f'Project {proj.project_code} has been cancelled.', 'success')
    return redirect(url_for('project_detail', pid=pid))


@app.route('/projects/<int:pid>/uncancel', methods=['POST'])
@login_required
@roles_required('admin')
def uncancel_project(pid):
    proj = Project.query.get_or_404(pid)
    if proj.status != 'Cancelled':
        flash('Project is not cancelled.', 'warning')
        return redirect(url_for('project_detail', pid=pid))
    reason      = _clean(request.form.get('reason', ''), 500)
    proj.status = 'InProgress' if proj.stage != 'Lead' else 'Lead'
    log_action(pid, f'Project uncancelled. Reason: {reason or "No reason provided"}',
               old_val='Cancelled', new_val=proj.status)
    if proj.coordinator_id:
        create_notification(proj.coordinator_id, pid,
            f'Project {proj.project_code} — {proj.customer.name} has been reinstated by {current_user.full_name}.', 'info')
    if proj.doc_staff_id:
        create_notification(proj.doc_staff_id, pid,
            f'Project {proj.project_code} — {proj.customer.name} has been reinstated.', 'info')
    db.session.commit()
    flash(f'Project {proj.project_code} has been reinstated.', 'success')
    return redirect(url_for('project_detail', pid=pid))


@app.route('/projects/<int:pid>/hold', methods=['POST'])
@login_required
@roles_required('admin', 'coordinator', 'documents','office','documents_k','director')
def hold_project(pid):
    proj = Project.query.get_or_404(pid)
    if current_user.role in ('documents','documents_k') and proj.doc_staff_id != current_user.id:
        flash('You can only put your assigned projects on hold.', 'danger')
        return redirect(url_for('project_detail', pid=pid))
    if proj.status in ('Cancelled', 'Closed', 'Completed'):
        flash(f'Cannot put a {proj.status} project on hold.', 'danger')
        return redirect(url_for('project_detail', pid=pid))

    old_status = proj.status
    reason     = _clean(request.form.get('reason', ''), 500)

    if proj.status == 'OnHold':
        proj.status = 'InProgress'
        log_action(pid, 'Project resumed from On Hold', old_val='OnHold', new_val='InProgress')
        if proj.coordinator_id:
            create_notification(proj.coordinator_id, pid,
                f'Project {proj.project_code} — {proj.customer.name} has been resumed.', 'info')
        flash(f'Project {proj.project_code} resumed.', 'success')
    else:
        proj.status = 'OnHold'
        log_action(pid, f'Project put on hold. Reason: {reason or "No reason provided"}',
                   old_val=old_status, new_val='OnHold')
        if proj.coordinator_id:
            create_notification(proj.coordinator_id, pid,
                f'Project {proj.project_code} — {proj.customer.name} has been put On Hold'
                + (f': {reason}' if reason else '.'), 'warning')
        flash(f'Project {proj.project_code} is now On Hold.', 'warning')

    db.session.commit()
    return redirect(url_for('project_detail', pid=pid))


@app.route('/projects/<int:pid>/assign_doc_staff', methods=['POST'])
@login_required
@roles_required('coordinator','director')
def assign_doc_staff(pid):
    proj         = Project.query.get_or_404(pid)
    new_staff_id = request.form.get('doc_staff_id')
    if not new_staff_id:
        flash('Please select a staff member.', 'danger')
        return redirect(url_for('project_detail', pid=pid))
    new_staff_id = int(new_staff_id)
    old_staff    = proj.doc_staff
    if old_staff and old_staff.id != new_staff_id:
        create_notification(old_staff.id, pid,
            f'You have been unassigned from {proj.project_code} — {proj.customer.name}.', 'info')
    proj.doc_staff_id = new_staff_id
    new_staff = User.query.get(new_staff_id)
    create_notification(new_staff_id, pid,
        f'You have been assigned to {proj.project_code} — {proj.customer.name} '
        f'({proj.project_type}, {proj.inverter_capacity_kw} kW).', 'task')
    log_action(pid, 'Doc staff assigned',
               old_val=old_staff.full_name if old_staff else None,
               new_val=new_staff.full_name if new_staff else None)
    db.session.commit()
    flash(f'{new_staff.full_name} assigned and notified.', 'success')
    return redirect(url_for('project_detail', pid=pid))


@app.route('/coordinator/analytics')
@login_required
@roles_required('coordinator','director')
def coordinator_analytics():
    from collections import Counter

    today          = date.today()
    my_projects    = Project.query.filter_by(coordinator_id=current_user.id).all()
    my_project_ids = [p.id for p in my_projects]

    this_month_count = sum(
        1 for p in my_projects
        if p.created_at.year == today.year and p.created_at.month == today.month
    )

    doc_staff_users = User.query.filter_by(role='documents', is_active=True).all()
    doc_analytics   = []
    for staff in doc_staff_users:
        assigned    = [p for p in my_projects if p.doc_staff_id == staff.id]
        completed   = [p for p in assigned if p.status in ['Completed', 'Closed']]
        inprog      = [p for p in assigned if p.status == 'InProgress']
        not_started = [p for p in assigned if p.status == 'InProgress' and len(p.documents) == 0]
        total_docs  = sum(len(get_expected_docs(p.project_type, p.project_subtype, p.loan_subtype)) for p in assigned)
        done_docs   = sum(get_doc_completion(p)[0] for p in assigned)
        doc_analytics.append({
            'staff': staff, 'assigned': len(assigned), 'completed': len(completed),
            'inprog': len(inprog), 'not_started': len(not_started),
            'total_docs': total_docs, 'done_docs': done_docs,
            'doc_pct': int(done_docs / total_docs * 100) if total_docs > 0 else 0,
        })

    stage_order  = ['Lead','Site Visit','Documentation','Onsite Work','Connection','Subsidy','Payment']
    stage_counts = Counter(p.stage for p in my_projects)
    stage_data   = [{'stage': s, 'count': stage_counts.get(s, 0)} for s in stage_order]

    payments_all = Payment.query.filter(
        Payment.project_id.in_(my_project_ids)).all() if my_project_ids else []

    week_labels, week_projects_data, week_payments_k = [], [], []
    for i in range(11, -1, -1):
        wstart = today - timedelta(weeks=i + 1) + timedelta(days=1)
        wend   = today - timedelta(weeks=i)
        week_labels.append(wstart.strftime('%d %b'))
        week_projects_data.append(sum(1 for p in my_projects if wstart <= p.created_at.date() <= wend))
        week_payments_k.append(round(sum(float(p.amount) for p in payments_all if wstart <= p.payment_date <= wend) / 1000, 1))

    days_in_month     = calendar.monthrange(today.year, today.month)[1]
    month_day_labels  = [str(d) for d in range(1, days_in_month + 1)]
    month_day_projects = [
        sum(1 for p in my_projects if p.created_at.date() == date(today.year, today.month, d))
        for d in range(1, days_in_month + 1)
    ]

    pay_month_labels, pay_month_values = [], []
    for i in range(5, -1, -1):
        month_date = today.replace(day=1)
        for _ in range(i):
            month_date = (month_date - timedelta(days=1)).replace(day=1)
        pay_month_labels.append(month_date.strftime('%b %Y'))
        pay_month_values.append(round(sum(
            float(p.amount) for p in payments_all
            if p.payment_date.year == month_date.year and p.payment_date.month == month_date.month
        ) / 1000, 1))

    trend_inprog, trend_completed, trend_delayed = [], [], []
    for i in range(11, -1, -1):
        snap = today - timedelta(weeks=i)
        trend_inprog.append(sum(1 for p in my_projects if p.status == 'InProgress' and p.created_at.date() <= snap))
        trend_completed.append(sum(1 for p in my_projects if p.status in ['Completed','Closed'] and p.created_at.date() <= snap))
        trend_delayed.append(sum(1 for p in my_projects if p.status == 'Delayed' and p.created_at.date() <= snap))

    chart_data = {
        'week_labels': week_labels, 'week_projects': week_projects_data,
        'week_payments_k': week_payments_k, 'month_day_labels': month_day_labels,
        'month_day_projects': month_day_projects, 'pay_month_labels': pay_month_labels,
        'pay_month_values': pay_month_values,
        'staff_names': [a['staff'].full_name.split()[0] for a in doc_analytics],
        'staff_done': [a['done_docs'] for a in doc_analytics],
        'staff_pending': [a['total_docs'] - a['done_docs'] for a in doc_analytics],
        'trend_inprog': trend_inprog, 'trend_completed': trend_completed,
        'trend_delayed': trend_delayed,
        'stage_labels': [s['stage'] for s in stage_data if s['count'] > 0],
        'stage_counts': [s['count'] for s in stage_data if s['count'] > 0],
    }

    return render_template('coordinator_analytics.html',
        my_projects=my_projects, doc_analytics=doc_analytics,
        unassigned_projects=[p for p in my_projects if not p.doc_staff_id],
        stage_data=stage_data, this_month_count=this_month_count, chart_data=chart_data)


# ─────────────────────────────────────────────────────────────────────────────
# PAYMENTS
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/projects/<int:pid>/add_payment', methods=['POST'])
@login_required
@roles_required('admin', 'payments')
@limiter.limit('30 per minute')
def add_payment(pid):
    proj   = Project.query.get_or_404(pid)
    if proj.stage == 'Lead':
        flash('Payments cannot be recorded while the project is still in Lead stage.', 'danger')
        return redirect(url_for('project_detail', pid=pid))

    amount = _safe_float(request.form.get('amount'))
    if amount <= 0:
        flash('Please enter a valid payment amount greater than zero.', 'danger')
        return redirect(url_for('project_detail', pid=pid))
    source = request.form.get('payment_source', 'Customer')
    is_bank_loan = (source == 'Bank' and proj.project_type == 'Loan')

    if proj.total_amount and float(proj.total_amount) > 0 and not is_bank_loan:
        if float(proj.collected_amount or 0) >= proj.payment_cap - 0.01:
            flash('This project is fully paid. No further payments can be recorded.', 'danger')
            return redirect(url_for('project_detail', pid=pid))

    instalment = None
    if source == 'Bank':
        instalment = request.form.get('instalment')
        existing   = [p.instalment for p in proj.payments if p.payment_source == 'Bank']
        if instalment in existing:
            flash(f'{instalment} bank payment already recorded for this project.', 'danger')
            return redirect(url_for('project_detail', pid=pid))

    # Bank total BEFORE this payment (read before the new row is added)
    bank_before = sum(float(p.amount) for p in proj.payments if p.payment_source == 'Bank')

    pay = Payment(
        project_id=pid, amount=amount,
        payment_type=request.form['payment_type'],
        payment_source=source, instalment=instalment,
        payment_date=date.fromisoformat(request.form['payment_date']),
        reference_no=_clean(request.form.get('reference_no', ''), 80) or None,
        received_by=current_user.id,
        notes=_clean(request.form.get('notes', ''), 500),
    )
    db.session.add(pay)

    # ── Loan + bank payment: anything above the CONTRACT amount is bank excess
    #    (tracked in BankExcessReturn only — no duplicate PaymentExcess). ──────
    applied = amount
    bank_excess_total = 0.0
    if is_bank_loan:
        contract = float(proj.total_amount or 0)
        excess_before     = max(0.0, round(bank_before - contract, 2))
        bank_excess_total = max(0.0, round(bank_before + amount - contract, 2))
        applied = round(amount - (bank_excess_total - excess_before), 2)

    cap           = proj.payment_cap
    prior         = float(proj.collected_amount or 0)
    new_total_raw = prior + applied

    if cap > 0 and new_total_raw > cap + 0.01:
        proj.collected_amount = cap
        excess_amount = round(new_total_raw - cap, 2)
        db.session.add(PaymentExcess(
            project_id=pid, amount=excess_amount, source=source,
            detected_date=pay.payment_date,
            notes=f'Auto-detected on {"Bank" if instalment else "Customer"} payment of '
                  f'₹{amount:,.0f} (ref: {pay.reference_no or "—"}).',
            recorded_by=current_user.id,
        ))
        for u in User.query.filter_by(role='payments', is_active=True).all():
            create_notification(u.id, pid,
                f'{proj.project_code} — {proj.customer.name}: Payment of ₹{excess_amount:,.0f} '
                f'received over the contract amount. Needs settlement.', 'task')
        log_action(pid, f'Excess payment detected: ₹{excess_amount:,.0f}', new_val='Pending')
    else:
        proj.collected_amount = new_total_raw

    # ── Bank excess record (loan) ────────────────────────────────────────────
    if is_bank_loan and bank_excess_total > 0.01:
        be = proj.bank_excess
        if be is None:
            db.session.add(BankExcessReturn(
                project_id=pid, excess_amount=bank_excess_total,
                received_date=pay.payment_date,
                notes='Auto-detected on bank payment.',
                recorded_by=current_user.id,
            ))
            for u in User.query.filter_by(role='payments', is_active=True).all():
                create_notification(u.id, pid,
                    f'{proj.project_code} — {proj.customer.name}: Bank excess of '
                    f'₹{bank_excess_total:,.0f} detected. Needs settlement.', 'task')
            log_action(pid, f'Bank excess detected: ₹{bank_excess_total:,.0f}', new_val='Pending')
        elif not be.returned:
            be.excess_amount = bank_excess_total

    log_action(pid, f"{'Bank' if instalment else 'Customer'} payment recorded: ₹{amount:,.0f}", new_val=str(amount))

    if source == 'Bank' and instalment == 'First':
        notify_onsite_team(pid,
            f'Loan work {proj.project_code} — {proj.customer.name} '
            f'({proj.inverter_capacity_kw} kW): First bank payment of ₹{amount:,.0f} received. ', 'task')

    db.session.flush()
    auto_advance_stage(proj)
    active_reminder = PaymentReminder.query.filter_by(project_id=pid, status='Pending').first()
    if active_reminder:
        active_reminder.status      = 'Done'
        active_reminder.resolved_at = datetime.utcnow()
        active_reminder.resolved_by = current_user.id
    db.session.commit()
    flash(f'Payment of ₹{amount:,.0f} recorded.', 'success')

    if proj.work_category == 'Outside':
        return redirect(url_for('project_detail', pid=pid))

    is_final = (proj.total_receivable > 0 and proj.pending_amount <= 0)
    return redirect(url_for('project_detail', pid=pid,
                             notify_pay=pay.id,
                             final_pay=1 if is_final else 0,
                             _anchor='whatsapp-messages'))
def _payments_locked(proj):
    """Closed/Completed projects: only admin may edit or delete payments."""
    return proj.status in ('Closed', 'Completed') and current_user.role != 'admin'
def _reopen_if_unpaid(proj):
    """Reopen a Closed/Completed project if it is no longer fully paid
    (pending balance, or unsettled excess) after a payment change."""
    if proj.status not in ('Closed', 'Completed'):
        return False

    db.session.flush()
    db.session.expire(proj, ['payments', 'payment_excesses', 'bank_excess'])

    if proj.pending_amount <= 0.01 and not _has_pending_excess(proj):
        return False

    old_status, old_stage = proj.status, proj.stage
    proj.status = 'InProgress'
    proj.stage  = 'Payment'
    proj.staged_changed_at = datetime.utcnow()
    log_action(proj.id,
               f'Auto-reopened: payment changed, balance pending again ({old_stage} → Payment)',
               old_val=old_status, new_val='InProgress')

    code = f'{proj.project_code} — {proj.customer.name}'
    for u in User.query.filter_by(role='payments', is_active=True).all():
        create_notification(u.id, proj.id,
            f'{code}: Reopened — balance of ₹{proj.pending_amount:,.0f} is pending again.', 'task')
    if proj.coordinator_id:
        create_notification(proj.coordinator_id, proj.id,
            f'{code}: Reopened after a payment change. Balance pending.', 'info')
    return True
@app.route('/projects/<int:pid>/payments/<int:pay_id>/edit', methods=['POST'])
@login_required
@roles_required('admin', 'payments')
def edit_payment(pid, pay_id):
    pay  = Payment.query.get_or_404(pay_id)
    proj = Project.query.get_or_404(pid)

    if _payments_locked(proj):
        flash('This project is closed. Only admin can edit its payments.', 'danger')
        return redirect(url_for('project_detail', pid=pid))

    if _has_active_outgoing_adjustments(proj):
        flash('This project has excess adjusted to other customers. Reverse those adjustments before editing payments.', 'danger')
        return redirect(url_for('project_detail', pid=pid))

    old_amount = float(pay.amount)
    new_amount = _safe_float(request.form.get('amount'))

    if new_amount <= 0:
        flash('Amount must be greater than 0.', 'danger')
        return redirect(url_for('project_detail', pid=pid))

    pay.amount       = new_amount
    pay.payment_type = request.form.get('payment_type', pay.payment_type)
    pay.payment_date = date.fromisoformat(request.form['payment_date']) if request.form.get('payment_date') else pay.payment_date
    pay.reference_no = _clean(request.form.get('reference_no', ''), 80) or None
    pay.notes        = _clean(request.form.get('notes', ''), 500)

    db.session.flush()

    log_action(pid, f'Payment edited: ₹{old_amount:,.0f} → ₹{new_amount:,.0f}',
               old_val=str(old_amount), new_val=str(new_amount))

    _reconcile_excess_after_payment_change(proj)
    _reopen_if_unpaid(proj)
    auto_advance_stage(proj)
    db.session.commit()
    flash(f'Payment updated to ₹{new_amount:,.0f}.', 'success')
    return redirect(url_for('project_detail', pid=pid))


@app.route('/projects/<int:pid>/payments/<int:pay_id>/delete', methods=['POST'])
@login_required
@roles_required('admin', 'payments')
def delete_payment(pid, pay_id):
    pay  = Payment.query.get_or_404(pay_id)
    proj = Project.query.get_or_404(pid)

    if _payments_locked(proj):
        flash('This project is closed. Only admin can delete its payments.', 'danger')
        return redirect(url_for('project_detail', pid=pid))

    if _has_active_outgoing_adjustments(proj):
        flash('This project has excess adjusted to other customers. Reverse those adjustments before deleting payments.', 'danger')
        return redirect(url_for('project_detail', pid=pid))

    amount       = float(pay.amount)
    payment_type = pay.payment_type
    db.session.delete(pay)
    db.session.flush()

    log_action(pid, f'Payment deleted: ₹{amount:,.0f} ({payment_type})',
               old_val=str(amount), new_val='Deleted')

    _reconcile_excess_after_payment_change(proj)
    _reopen_if_unpaid(proj)
    auto_advance_stage(proj)
    db.session.commit()
    flash(f'Payment of ₹{amount:,.0f} deleted.', 'warning')
    return redirect(url_for('project_detail', pid=pid))
@app.route('/projects/<int:pid>/loan_details/edit', methods=['POST'])
@login_required
@roles_required('admin')
def edit_loan_details_inline(pid):
    proj = Project.query.get_or_404(pid)
    ld   = proj.loan_detail or LoanDetail(project_id=pid)
    ld.bank_name   = _clean(request.form.get('bank_name', ''), 120) or None
    ld.loan_amount = _safe_float(request.form.get('loan_amount')) or None
    ld.notes       = _clean(request.form.get('notes', ''), 300) or None
    ld.updated_by  = current_user.id
    if not ld.id:
        db.session.add(ld)
    log_action(pid, 'Loan details edited inline',
               new_val=f'{ld.bank_name}, ₹{float(ld.loan_amount or 0):,.0f}')
    db.session.commit()
    flash('Loan details updated.', 'success')
    return redirect(url_for('project_detail', pid=pid))
@app.route('/projects/<int:pid>/bank_advance', methods=['POST'])
@login_required
@roles_required('admin', 'payments')
def save_bank_advance(pid):
    proj = Project.query.get_or_404(pid)
    if proj.project_type != 'Loan':
        flash('Bank advance only applies to Loan projects.', 'danger')
        return redirect(url_for('project_detail', pid=pid))

    adv = proj.bank_advance or CompanyBankAdvance(project_id=pid)
    adv.amount      = _safe_float(request.form.get('amount'))
    adv.paid_date   = date.fromisoformat(request.form['paid_date']) if request.form.get('paid_date') else None
    adv.notes       = _clean(request.form.get('notes', ''), 300) or None
    adv.recorded_by = current_user.id

    if not adv.id:
        db.session.add(adv)

    log_action(pid, f'Company bank advance recorded: ₹{float(adv.amount):,.0f}',
               new_val=str(adv.amount))

    for u in User.query.filter_by(role='payments', is_active=True).all():
        if u.id != current_user.id:
            create_notification(u.id, pid,
                f'{proj.project_code} — {proj.customer.name}: Company paid ₹{float(adv.amount):,.0f} '
                f'as initial bank advance. To be recovered when bank releases payment.', 'task')

    db.session.commit()
    flash(f'Bank advance of ₹{float(adv.amount):,.0f} recorded.', 'success')
    return redirect(url_for('project_detail', pid=pid))


@app.route('/projects/<int:pid>/bank_advance/recover', methods=['POST'])
@login_required
@roles_required('admin', 'payments')
def recover_bank_advance(pid):
    adv = CompanyBankAdvance.query.filter_by(project_id=pid).first_or_404()
    adv.recovered          = True
    adv.recovery_date      = date.fromisoformat(request.form['recovery_date']) if request.form.get('recovery_date') else date.today()
    adv.recovery_method    = request.form.get('recovery_method') or None
    adv.recovery_reference = _clean(request.form.get('recovery_reference', ''), 100) or None
    adv.recovery_notes     = _clean(request.form.get('recovery_notes', ''), 300) or None

    log_action(pid, f'Company bank advance recovered: ₹{float(adv.amount):,.0f}',
               new_val='Recovered')
    db.session.commit()
    flash(f'Bank advance of ₹{float(adv.amount):,.0f} marked as recovered.', 'success')
    return redirect(url_for('project_detail', pid=pid))
@app.route('/payments')
@login_required
@roles_required('admin', 'payments', 'director')
def payments_dashboard():
    page     = request.args.get('page', 1, type=int)
    pay_page = request.args.get('pay_page', 1, type=int)
    per_page = 15

    pay_date_str = _clean(request.args.get('pay_date', ''), 10)
    pay_date = None
    if pay_date_str:
        try:
            pay_date = date.fromisoformat(pay_date_str)
        except ValueError:
            pay_date = None
            pay_date_str = ''
            flash('Invalid date selected.', 'warning')

    all_projects = (Project.query
        .filter(Project.status.notin_(['Cancelled', 'OnHold']))
        .options(joinedload(Project.subsidy),
                 selectinload(Project.expenses),
                 selectinload(Project.waivers),
                 selectinload(Project.payments),
                 selectinload(Project.payment_excesses),
                 selectinload(Project.adjustments_in))
        .all())
 
    total_value     = sum(p.total_receivable for p in all_projects)
    total_collected = sum(p.effective_collected for p in all_projects)
    total_pending   = sum(p.pending_amount for p in all_projects)

    date_total      = None
    recovered_total = None

    if pay_date:
        all_entries = _get_day_entries(pay_date)
        total_entries = len(all_entries)
        start = (pay_page - 1) * per_page
        total_pages = max(1, (total_entries + per_page - 1) // per_page)
        recent_payments = {
            'entries': all_entries[start:start + per_page],
            'total': total_entries, 'page': pay_page, 'pages': total_pages,
        }
        date_total      = sum(e['amount'] for e in all_entries if e['kind'] == 'payment')
        recovered_total = sum(e['amount'] for e in all_entries if e['kind'] == 'expense_recovery')
    
    else:
        pag = (Payment.query
               .order_by(Payment.payment_date.desc(), Payment.created_at.desc())
               .paginate(page=pay_page, per_page=per_page, error_out=False))
        entries = [{
            'kind':      'payment',
            'date':      pay.payment_date,
            'project':   pay.project,
            'amount':    float(pay.amount),
            'label':     pay.payment_type,
            'reference': pay.reference_no or '—',
            'notes':     pay.notes or '—',
        } for pay in pag.items]
        recent_payments = {
            'entries': entries,
            'total':   pag.total,
            'page':    pag.page,
            'pages':   pag.pages,
        }

    pending_projs = Project.query.filter(
        Project.status.notin_(['Closed', 'Cancelled', 'OnHold'])
    ).order_by(Project.updated_at.desc()).paginate(
        page=request.args.get('page', 1, type=int), per_page=20, error_out=False)
    excess_pending, excess_pending_total = _pending_excess_settlements()
    return render_template('payments.html',
        total_collected=total_collected, total_pending=total_pending,
        total_value=total_value, recent_payments=recent_payments,
        pending_projs=pending_projs, page=page, pay_page=pay_page,
        pay_date=pay_date_str, date_total=date_total,
        recovered_total=recovered_total,excess_pending=excess_pending,                                        # ← NEW
        excess_pending_total=excess_pending_total)
@app.route('/projects/<int:pid>/payment_reminder', methods=['POST'])
@login_required
@roles_required('admin', 'payments')
def save_payment_reminder(pid):
    proj = Project.query.get_or_404(pid)
    if proj.work_category == 'Outside':
        flash('Payment reminders are not used for Outside-work projects.', 'danger')
        return redirect(url_for('project_detail', pid=pid) + '#payments')
    promised_date_str = request.form.get('promised_date')
    if not promised_date_str:
        flash('Please choose a date.', 'danger')
        return redirect(url_for('project_detail', pid=pid) + '#payments')

    promised_date = date.fromisoformat(promised_date_str)
    amount = _safe_float(request.form.get('amount')) or None
    notes  = _clean(request.form.get('notes', ''), 300)

    # only one active promise per project — superseding an old one cancels it
    existing = PaymentReminder.query.filter_by(project_id=pid, status='Pending').first()
    if existing:
        existing.status      = 'Cancelled'
        existing.resolved_at = datetime.utcnow()
        existing.resolved_by = current_user.id

    reminder = PaymentReminder(
        project_id=pid, promised_date=promised_date, amount=amount,
        notes=notes, created_by=current_user.id,
    )
    db.session.add(reminder)
    log_action(pid,
        f'Payment reminder set for {promised_date.strftime("%d %b %Y")}'
        + (f' — customer promised ₹{amount:,.0f}' if amount else ''),
        new_val='Pending')
    db.session.commit()
    flash(f'Reminder set for {promised_date.strftime("%d %b %Y")}.', 'success')
    return redirect(url_for('project_detail', pid=pid) + '#payments')


@app.route('/payment_reminders/<int:rid>/dismiss', methods=['POST'])
@login_required
@roles_required('admin', 'payments')
def dismiss_payment_reminder(rid):
    r = PaymentReminder.query.get_or_404(rid)
    if r.status == 'Pending':
        r.status      = 'Cancelled'
        r.resolved_at = datetime.utcnow()
        r.resolved_by = current_user.id
        log_action(r.project_id, 'Payment reminder dismissed', old_val='Pending', new_val='Cancelled')
        db.session.commit()
        flash('Reminder dismissed.', 'success')
    return redirect(request.referrer or url_for('payments_dashboard'))
@app.route('/projects/<int:pid>/waive_balance', methods=['POST'])
@login_required
@roles_required('admin', 'payments')
def waive_balance(pid):
    proj = Project.query.get_or_404(pid)
    back = url_for('project_detail', pid=pid)

    if proj.stage == 'Lead':
        flash('Cannot write off balance before payment stage.', 'danger')
        return redirect(back)

    amount = _safe_float(request.form.get('amount'))
    reason = _clean(request.form.get('reason', ''), 500)

    if amount <= 0:
        flash('Please enter a valid write-off amount greater than zero.', 'danger')
        return redirect(back)
    if not reason:
        flash('Please provide a reason for the write-off.', 'danger')
        return redirect(back)
    if amount > proj.pending_amount + 0.01:
        flash(f'Cannot waive ₹{amount:,.0f} — only ₹{proj.pending_amount:,.0f} is pending.', 'danger')
        return redirect(back)

    waiver = PaymentWaiver(
        project_id=pid, amount=amount, reason=reason,
        waived_by=current_user.id, waived_date=date.today(),
    )
    db.session.add(waiver)
    log_action(pid, f'Balance written off: ₹{amount:,.0f}. Reason: {reason}', new_val=str(amount))

    for u in User.query.filter_by(role='payments', is_active=True).all():
        if u.id != current_user.id:
            create_notification(u.id, pid,
                f'{proj.project_code} — {proj.customer.name}: ₹{amount:,.0f} written off by '
                f'{current_user.full_name}. Reason: {reason}', 'info')

    # Make sure the new waiver is counted before we recompute balances
    db.session.flush()
    db.session.expire(proj, ['waivers'])

    auto_advance_stage(proj)
    db.session.commit()

    # Re-read the balance after the waiver has been counted
    db.session.refresh(proj)
    is_final = proj.total_receivable > 0 and proj.pending_amount <= 0.01

    flash(f'₹{amount:,.0f} written off. New pending balance: ₹{proj.pending_amount:,.0f}.', 'success')

    # Outside-work projects have no WhatsApp card
    if proj.work_category == 'Outside':
        return redirect(back)

    # Same redirect pattern as add_payment, so the "Send now →" banner appears
    return redirect(url_for('project_detail', pid=pid,
                            notify_pay=waiver.id,
                            final_pay=1 if is_final else 0,
                            _anchor='whatsapp-messages'))

@app.route('/projects/<int:pid>/waive_balance/<int:wid>/delete', methods=['POST'])
@login_required
@roles_required('admin','payments')
def delete_waiver(pid, wid):
    w = PaymentWaiver.query.get_or_404(wid)
    amount = float(w.amount)
    db.session.delete(w)
    log_action(pid, f'Balance write-off reversed: ₹{amount:,.0f}', old_val=str(amount), new_val='Reversed')
    db.session.commit()
    flash(f'Write-off of ₹{amount:,.0f} reversed.', 'warning')
    return redirect(url_for('project_detail', pid=pid))

@app.route('/payments/pending_approvals')
@login_required
@roles_required('admin', 'onsite','director')
def pending_approvals():
    cards = JobCard.query.filter_by(status='PendingApproval').order_by(JobCard.closed_at.desc()).all()
    return render_template('pending_approvals.html', cards=cards)


# ─────────────────────────────────────────────────────────────────────────────
# DOCUMENTS
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/projects/<int:pid>/documents', methods=['GET', 'POST'])
@login_required
def documents(pid):
    proj   = Project.query.get_or_404(pid)
    stages = get_document_stages()
    if current_user.role in ('documents','documents_k') and proj.doc_staff_id != current_user.id:
        flash('This project is not assigned to you.', 'danger')
        return redirect(url_for('dashboard'))

    if request.method == 'POST':
        done_before, expected = get_doc_completion(proj)
        was_complete = (expected > 0 and done_before == expected)
        if current_user.role != 'admin' and was_complete:
            flash('All documents are completed and locked.', 'danger')
            return redirect(url_for('documents', pid=pid))

        doc_type = request.form['doc_type']
        status   = request.form.get('status', 'Pending')
        received_date_str = request.form.get('received_date')
        received_date = (
        date.fromisoformat(received_date_str) if received_date_str else date.today()
        )
        existing = Document.query.filter_by(project_id=pid, doc_type=doc_type).first()
        if existing:
            existing.status = status
            if status != 'Pending':
                existing.received_date = received_date
            if request.form.get('notes') is not None:
                existing.notes = _clean(request.form.get('notes', ''), 500)
            log_action(pid, f'Document updated: {doc_type}', new_val=status)
        else:
            db.session.add(Document(
                project_id=pid, doc_type=doc_type, status=status,
                received_date=received_date if status != 'Pending' else None,
                notes=_clean(request.form.get('notes', ''), 500),
            ))
            log_action(pid, f'Document received: {doc_type}', new_val=status)

        if doc_type == 'Feasibility Receipt' and status in ('Received', 'Completed') and proj.work_category != 'Outside':
            if not Notification.query.filter_by(project_id=pid, notif_type='task').filter(
            Notification.message.like('%Structure work%')).first():
                notify_onsite_team(pid,
                f'Feasibility done for {proj.project_code} — {proj.customer.name}. Start structure work.',
                'task')
            log_action(pid, 'Onsite team notified: structure work', new_val='Notified')
        if doc_type == 'KSEB Connection' and status in ('Received', 'Completed'):
            if not AppInstallation.query.filter_by(project_id=pid).first():
                db.session.add(AppInstallation(project_id=pid, status='Pending', scheduled_date=date.today()))
                log_action(pid, 'KSEB connection complete → App Installation queued', new_val='Pending')
                for u in User.query.filter_by(role='service', is_active=True, is_deleted=False).all():
                    create_notification(u.id, pid,
                        f'KSEB connection done for {proj.project_code} — {proj.customer.name}. App installation is ready for assignment.', 'task')

    
        if current_user.role == 'admin' and was_complete and proj.doc_staff_id:
            create_notification(proj.doc_staff_id, pid,
                f'{proj.project_code} - {proj.customer.name}: Admin ({current_user.full_name}) '
                f'edited document "{doc_type}" → {status} after completion.', 'info')

        db.session.flush()
        auto_advance_stage(proj)
        db.session.commit()
        flash(f'{doc_type} — {status}.', 'success')
        return redirect(url_for('documents', pid=pid))

    return render_template('documents.html', proj=proj, stages=stages)

@app.route('/works_status')
@login_required
@roles_required('admin', 'documents','office','documents_k','director')
def works_status():
    from sqlalchemy.orm import joinedload

    projects = (Project.query
    .options(
        joinedload(Project.customer),
        joinedload(Project.documents),
        joinedload(Project.expenses),
        joinedload(Project.coordinator),
        joinedload(Project.doc_staff),
    )
    .filter(Project.status.notin_(['Cancelled', 'OnHold', 'Closed', 'Completed']),
            Project.work_category != 'Outside')
    .order_by(Project.updated_at.desc())
    .all())

    if current_user.role in ('documents','documents_k'):
        projects = [p for p in projects if p.doc_staff_id == current_user.id]

    # ── Doc-staff filter dropdown — only populated/shown for office role ────
    is_office = (current_user.role == 'office')
    can_export = current_user.role in ('admin', 'office', 'director')
    doc_staff_list = []
    if can_export:
        doc_staff_list = User.query.filter(
            User.role.in_(['documents', 'documents_k','office']),
            User.is_active == True
        ).order_by(User.full_name).all()

    KEY_DOCS = [
        'Feasibility Receipt',
        'MNRE',
        'CD Payment Receipt',
        'KSEB Connection',
        'Warranty Card',
    ]

    DONE_STATUSES = {'Received', 'Sent', 'Completed'}

    rows = []
    for p in projects:
        doc_map = {d.doc_type: d.status for d in p.documents}
        rows.append({
            'project':    p,
            'doc_map':    doc_map,
        })

    # Summary counts for cards at top
    def _done(doc_name):
        return sum(
            1 for r in rows
            if r['doc_map'].get(doc_name) in DONE_STATUSES
        )

    dcr_rows = [r for r in rows if r['project'].project_subtype == 'DCR']

    summary = {
        'total':    len(rows),
        'feas':     _done('Feasibility Receipt'),
        'mnre':     sum(1 for r in dcr_rows if r['doc_map'].get('MNRE') in DONE_STATUSES),
        'mnre_tot': len(dcr_rows),
        'cd':       _done('CD Payment Receipt'),
        'kseb':     _done('KSEB Connection'),
        'warr':     _done('Warranty Card'),
    }

    return render_template('works_status.html',
                           rows=rows,
                           key_docs=KEY_DOCS,
                           summary=summary,
                           done_statuses=DONE_STATUSES,
                           doc_staff_list=doc_staff_list,
                           is_office=is_office,can_export=can_export)
WS_KEY_DOCS = [('Feasibility Receipt', 'Feasibility'), ('MNRE', 'MNRE'),
               ('CD Payment Receipt', 'CD Payment'), ('KSEB Connection', 'KSEB'),
               ('Warranty Card', 'Warranty')]
WS_DONE = {'Received', 'Sent', 'Completed'}


def _ws_doc_states(p):
    """{label: 'done' | 'pend' | 'na'} for the five key documents."""
    dm = {d.doc_type: d.status for d in p.documents}
    out = {}
    for doc, label in WS_KEY_DOCS:
        if doc == 'MNRE' and p.project_subtype != 'DCR':
            out[label] = 'na'
        else:
            out[label] = 'done' if dm.get(doc) in WS_DONE else 'pend'
    return out


def build_works_status_excel(projects, staff_list, title, output_dir='/tmp', with_summary=True):
    now = datetime.utcnow()
    staff_ids = [s.id for s in staff_list]

    # last time each staff member did ANYTHING in the system
    last_by_user = {}
    if staff_ids:
        last_by_user = dict(
            db.session.query(ProjectLog.done_by, func.max(ProjectLog.created_at))
            .filter(ProjectLog.done_by.in_(staff_ids))
            .group_by(ProjectLog.done_by).all())

    # last time each project was touched by its own doc staff
    proj_ids = [p.id for p in projects]
    last_by_proj = {}
    if proj_ids and staff_ids:
        last_by_proj = dict(
            db.session.query(ProjectLog.project_id, func.max(ProjectLog.created_at))
            .filter(ProjectLog.project_id.in_(proj_ids),
                    ProjectLog.done_by.in_(staff_ids))
            .group_by(ProjectLog.project_id).all())

    labels = [l for _, l in WS_KEY_DOCS]
    headers = ['MNRE No.', 'Customer', 'Place', 'Type', 'Subtype', 'Doc Staff'] + labels + \
              ['Pending Docs', 'Last Update by Staff (IST)', 'Days Since Update']

    def _titles(ws, subtitle, width):
        _page_setup(ws)
        for r, (txt, bg_c, fg_c, sz, italic) in enumerate([
            ('Power On Plus Solar Solutions', C_HEADER_BG, C_HEADER_FG, 14, False),
            (subtitle, C_SUBHDR_BG, C_HEADER_FG, 11, False),
            (f'Generated: {date.today().strftime("%d %b %Y")}', C_ALT_BG, '444444', 10, True)], 1):
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=width)
            c = ws.cell(r, 1)
            c.value, c.fill = txt, _fill(bg_c)
            c.font = _font(bold=not italic, color=fg_c, size=sz, italic=italic)
            c.alignment = _center()
        ws.row_dimensions[1].height = 28
        ws.row_dimensions[2].height = 22
        ws.row_dimensions[4].height = 8
        ws.row_dimensions[5].height = 30

    def _days_colors(days, bg):
        if days is None:  return C_RED_BG, C_RED_FG
        if days > 14:     return C_RED_BG, C_RED_FG
        if days > 7:      return C_AMBER_BG, C_AMBER_FG
        return bg, '000000'

    def _works_sheet(ws, subtitle, plist):
        _titles(ws, subtitle, len(headers))
        ws.freeze_panes = 'C6'
        for col, h in enumerate(headers, 1):
            _style_header_cell(ws.cell(5, col), h)
        row = 6
        for i, p in enumerate(plist):
            bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
            st = _ws_doc_states(p)
            pending = sum(1 for v in st.values() if v == 'pend')
            lu = last_by_proj.get(p.id)
            days = (now - lu).days if lu else None
            vals = [p.project_code, p.customer.name, p.customer.place or '—',
                    p.project_type, p.project_subtype or '—',
                    p.doc_staff.full_name if p.doc_staff else 'Unassigned']
            vals += ['✓' if st[l] == 'done' else '✗' if st[l] == 'pend' else '—' for l in labels]
            vals += [pending, _ist(lu).strftime('%d %b %Y %H:%M') if lu else 'Never',
                     days if days is not None else '—']
            for col, v in enumerate(vals, 1):
                bg_c, fg_c, aln = bg, '000000', 'center'
                if col in (2, 3, 6):
                    aln = 'left'
                if 7 <= col < 7 + len(labels):
                    if v == '✓':   bg_c, fg_c = C_GREEN_BG, C_GREEN_FG
                    elif v == '✗': bg_c, fg_c = C_RED_BG, C_RED_FG
                if col == 7 + len(labels) and v > 0:
                    bg_c, fg_c = C_AMBER_BG, C_AMBER_FG
                if col == len(vals):
                    bg_c, fg_c = _days_colors(days, bg)
                _style_data_cell(ws.cell(row, col), v, bg=bg_c, fg=fg_c, align=aln)
            ws.row_dimensions[row].height = 17
            row += 1
        for i, w in enumerate([12, 24, 18, 8, 10, 20] + [12] * len(labels) + [12, 22, 12], 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.auto_filter.ref = f'A5:{get_column_letter(len(headers))}{max(row - 1, 6)}'

    by_staff = {s.id: [] for s in staff_list}
    unassigned = []
    for p in projects:
        (by_staff[p.doc_staff_id] if p.doc_staff_id in by_staff else unassigned).append(p)

    wb = Workbook()
    ws0 = wb.active
    used = set()

    def _name(base):
        base = re.sub(r'[\\/*?:\[\]]', '', base)[:28] or 'Sheet'
        n, k = base, 2
        while n in used:
            n = f'{base[:26]} {k}'; k += 1
        used.add(n)
        return n

    if with_summary:
        ws0.title = _name('Summary')
        sh = ['Staff', 'Active Works'] + [f'{l} Pending' for l in labels] + \
             ['Total Pending', 'Completion %', 'Last Activity (IST)', 'Days Inactive']
        _titles(ws0, f'Works Status — Staff Summary ({title})', len(sh))
        ws0.freeze_panes = 'B6'
        for col, h in enumerate(sh, 1):
            _style_header_cell(ws0.cell(5, col), h)
        groups = [(s.full_name, s, by_staff[s.id]) for s in staff_list]
        if unassigned:
            groups.append(('Unassigned', None, unassigned))
        # least active first, so the people to chase are at the top
        def _inactive_key(g):
            lu = last_by_user.get(g[1].id) if g[1] else None
            return lu or datetime.min
        groups.sort(key=_inactive_key)

        row = 6
        for i, (name, s, plist) in enumerate(groups):
            bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
            counts = {l: 0 for l in labels}
            applicable = done = 0
            for p in plist:
                for l, v in _ws_doc_states(p).items():
                    if v == 'na':
                        continue
                    applicable += 1
                    if v == 'done': done += 1
                    else:           counts[l] += 1
            lu = last_by_user.get(s.id) if s else None
            days = (now - lu).days if lu else None
            vals = [name, len(plist)] + [counts[l] for l in labels] + \
                   [sum(counts.values()), (done / applicable) if applicable else 1.0,
                    _ist(lu).strftime('%d %b %Y %H:%M') if lu else ('—' if not s else 'Never'),
                    days if days is not None else ('—' if not s else 'Never')]
            for col, v in enumerate(vals, 1):
                bg_c, fg_c = bg, '000000'
                if s and col == len(vals):
                    bg_c, fg_c = _days_colors(days, bg)
                fmt = '0%' if col == 2 + len(labels) + 2 else None
                _style_data_cell(ws0.cell(row, col), v, bg=bg_c, fg=fg_c,
                                 align='left' if col == 1 else 'center', number_fmt=fmt)
            ws0.row_dimensions[row].height = 18
            row += 1
        for i, w in enumerate([24, 12] + [14] * len(labels) + [13, 13, 22, 13], 1):
            ws0.column_dimensions[get_column_letter(i)].width = w

        _works_sheet(wb.create_sheet(_name('All Works')), f'All Works ({title})', projects)
    else:
        ws0.title = _name('Works')
        _works_sheet(ws0, f'Works Status — {title}', projects)

    if with_summary:
        for s in staff_list:
            if by_staff[s.id]:
                _works_sheet(wb.create_sheet(_name(s.full_name)),
                             f'{s.full_name} — {len(by_staff[s.id])} works', by_staff[s.id])
        if unassigned:
            _works_sheet(wb.create_sheet(_name('Unassigned')), 'Unassigned works', unassigned)

    safe = re.sub(r'[^A-Za-z0-9]+', '', title) or 'Report'
    path = os.path.join(output_dir, f'WorksStatus_{safe}_{date.today().isoformat()}.xlsx')
    wb.save(path)
    return path


@app.route('/works_status/download_excel')
@login_required
@roles_required('admin', 'office', 'director', 'documents', 'documents_k')
def works_status_download_excel():
    staff_param = request.args.get('staff_id', 'all')
    # documents staff may only download their own works
    if current_user.role in ('documents', 'documents_k'):
        staff_param = str(current_user.id)

    projects = (Project.query
        .options(joinedload(Project.customer), joinedload(Project.documents),
                 joinedload(Project.doc_staff))
        .filter(Project.status.notin_(['Cancelled', 'OnHold', 'Closed', 'Completed']),
                Project.work_category != 'Outside')
        .order_by(cast(Project.project_code, Integer).desc())
        .all())

    all_staff = User.query.filter(User.role.in_(['documents', 'documents_k', 'office']),
                                  User.is_active == True).order_by(User.full_name).all()

    if staff_param == 'all':
        path = build_works_status_excel(projects, all_staff, 'All Staff',
                                        tempfile.gettempdir(), with_summary=True)
    elif staff_param == 'unassigned':
        projects = [p for p in projects if not p.doc_staff_id]
        path = build_works_status_excel(projects, [], 'Unassigned',
                                        tempfile.gettempdir(), with_summary=False)
    elif staff_param.isdigit():
        staff = db.session.get(User, int(staff_param))
        if not staff:
            flash('Staff member not found.', 'danger')
            return redirect(url_for('works_status'))
        projects = [p for p in projects if p.doc_staff_id == staff.id]
        path = build_works_status_excel(projects, [staff], staff.full_name,
                                        tempfile.gettempdir(), with_summary=False)
    else:
        flash('Invalid selection.', 'danger')
        return redirect(url_for('works_status'))

    return send_file(path, as_attachment=True, download_name=os.path.basename(path),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
@app.route('/api/projects/<int:pid>/service_visits')
@login_required
def api_project_service_visits(pid):
    records = (ServiceRecord.query
        .filter_by(project_id=pid)
        .order_by(ServiceRecord.visit_number)
        .all())
    annotated = _annotate_service_records(records)
    return jsonify([{
        'id': a['rec'].id,
        'visit_number': a['rec'].visit_number,
        'status': a['rec'].status,
        'state': a['state'],
        'locked': a['locked'],
        'scheduled_date': a['rec'].scheduled_date.isoformat(),
        'completed_date': a['rec'].completed_date.isoformat() if a['rec'].completed_date else None,
        'panel_cleaning': a['rec'].panel_cleaning,
        'notes': a['rec'].notes,
        'technician': a['rec'].technician.full_name if a['rec'].technician else None,
    } for a in annotated])

@app.route('/projects/<int:pid>/connection_details', methods=['POST'])
@login_required
@roles_required('admin', 'documents','office','documents_k')
def update_connection_details(pid):
    proj = Project.query.get_or_404(pid)
    cd   = proj.connection_details or ConnectionDetails(project_id=pid)

    cd.connection_type = request.form.get('connection_type') or None
    cd.category=request.form.get('category') or None
    cd.consumer_number = _clean(request.form.get('consumer_number', ''), 50) or None
    cd.kseb_section = _clean(request.form.get('kseb_section', ''), 100) or None
    ownership_needed         = 'ownership_change_needed' in request.form
    cd.ownership_change_needed = ownership_needed
    cd.ownership_change_status = (
        request.form.get('ownership_change_status', 'Pending')
        if ownership_needed else 'Not Required'
    )

    load_needed              = 'load_clearance_needed' in request.form
    cd.load_clearance_needed = load_needed
    cd.load_clearance_status = (
        request.form.get('load_clearance_status', 'Pending')
        if load_needed else 'Not Required'
    )

    cd.notes      = _clean(request.form.get('notes', ''), 500)
    cd.updated_by = current_user.id

    if not cd.id:
        db.session.add(cd)

    log_action(pid, 'Connection details updated',
               new_val=f'{cd.connection_type}, OC:{cd.ownership_change_status}, LC:{cd.load_clearance_status}')

    # Notify coordinator if something is pending
    pending_items = []
    if ownership_needed and cd.ownership_change_status not in ('Completed', 'Not Required'):
        pending_items.append('Ownership Change')
    if load_needed and cd.load_clearance_status not in ('Completed', 'Not Required'):
        pending_items.append('Load Clearance')
    if pending_items and proj.coordinator_id:
        create_notification(proj.coordinator_id, pid,
            f'{proj.project_code} — {proj.customer.name}: Connection details updated. '
            f'Pending: {", ".join(pending_items)}.', 'info')

    db.session.commit()
    flash('Connection details updated.', 'success')
    return redirect(url_for('documents', pid=pid))
@app.route('/projects/<int:pid>/loan_details', methods=['POST'])
@login_required
@roles_required('admin', 'documents','office','documents_k')
def update_loan_details(pid):
    proj = Project.query.get_or_404(pid)
    if proj.project_type != 'Loan':
        flash('Loan details can only be added to Loan projects.', 'danger')
        return redirect(url_for('documents', pid=pid))
    ld = proj.loan_detail or LoanDetail(project_id=pid)
    ld.bank_name   = _clean(request.form.get('bank_name', ''), 120) or None
    ld.loan_amount = _safe_float(request.form.get('loan_amount')) or None
    ld.notes       = _clean(request.form.get('notes', ''), 300) or None
    ld.updated_by  = current_user.id
    if not ld.id:
        db.session.add(ld)
    log_action(pid, 'Loan details updated',
               new_val=f'{ld.bank_name}, ₹{float(ld.loan_amount or 0):,.0f}')
    db.session.commit()
    flash('Loan details updated.', 'success')
    return redirect(url_for('documents', pid=pid))
@app.route('/projects/<int:pid>/panel_details', methods=['POST'])
@login_required
@roles_required('admin', 'documents', 'onsite','office','documents_k','payments')
def update_panel_details(pid):
    proj = Project.query.get_or_404(pid)
    pd_  = proj.panel_details or PanelDetails(project_id=pid)

    pd_.panel_brand                = _clean(request.form.get('panel_brand', ''), 100) or None
    raw_num                        = request.form.get('num_panels', '')
    pd_.num_panels                 = int(raw_num) if raw_num.strip().isdigit() else None
    pd_.panel_serial_numbers       = _clean(request.form.get('panel_serial_numbers', ''), 2000) or None
    pd_.inverter_serial_number     = _clean(request.form.get('inverter_serial_number', ''), 100) or None
    pd_.net_meter_serial_number    = _clean(request.form.get('net_meter_serial_number', ''), 100) or None
    pd_.energy_meter_serial_number = _clean(request.form.get('energy_meter_serial_number', ''), 100) or None
    pd_.inverter_brand = _clean(request.form.get('inverter_brand', ''), 100) or None
    pd_.app_id          = _clean(request.form.get('app_id', ''), 100) or None          # ← NEW
    pd_.app_password    = _clean(request.form.get('app_password', ''), 100) or None    # ← NEW
    pd_.notes                      = _clean(request.form.get('notes', ''), 1000) or None
    pd_.updated_by                 = current_user.id

    if not pd_.id:
        db.session.add(pd_)

    log_action(pid, 'Panel details updated',
               new_val=f'{pd_.panel_brand}, {pd_.num_panels} panels')
    db.session.commit()
    flash('Panel details saved.', 'success')
    return redirect(url_for('project_detail', pid=pid))
@app.route('/projects/<int:pid>/documents/batch', methods=['POST'])
@login_required
def batch_documents(pid):
    proj = Project.query.get_or_404(pid)
    if current_user.role in ('documents','documents_k') and proj.doc_staff_id != current_user.id:
        flash('This project is not assigned to you.', 'danger')
        return redirect(url_for('dashboard'))
    

    doc_types = request.form.getlist('doc_types')
    status    = request.form.get('status', 'Received')

    for doc_type in doc_types:
        existing = Document.query.filter_by(project_id=pid, doc_type=doc_type).first()
        if existing:
            existing.status = status
            if status != 'Pending':
                existing.received_date = date.today()
        else:
            db.session.add(Document(
                project_id=pid, doc_type=doc_type, status=status,
                received_date=date.today() if status != 'Pending' else None,
            ))
        log_action(pid, f'Batch document update: {doc_type}', new_val=status)

    db.session.flush()
    auto_advance_stage(proj)
    db.session.commit()
    flash(f'{len(doc_types)} documents marked {status}.', 'success')
    return redirect(url_for('documents', pid=pid))
@app.route('/project/<int:pid>/panel-item/<int:item_id>/update', methods=['POST'])
@login_required
def update_panel_item(pid, item_id):
    item = PanelItem.query.get_or_404(item_id)
    item.brand      = request.form['brand']
    item.panel_type = request.form['panel_type']
    item.wattage    = int(request.form.get('wattage') or 0)
    item.quantity   = int(request.form['quantity'])
    db.session.commit()
    return redirect(url_for('onsite_progress', pid=pid))

@app.route('/project/<int:pid>/extra-material/<int:item_id>/update', methods=['POST'])
@login_required
def update_extra_material(pid, item_id):
    mat = ExtraMaterial.query.get_or_404(item_id)
    mat.description    = request.form['description']
    mat.quantity_label = request.form.get('quantity_label', '')
    db.session.commit()
    return redirect(url_for('onsite_progress', pid=pid))

# ─────────────────────────────────────────────────────────────────────────────
# KSEB
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/projects/<int:pid>/kseb', methods=['GET', 'POST'])
@login_required
def kseb(pid):
    proj = Project.query.get_or_404(pid)
    task = proj.kseb_task or KSEBTask(project_id=pid)

    if request.method == 'POST':
        task.stamp_paper     = request.form.get('stamp_paper', task.stamp_paper)
        task.b_class_licence = request.form.get('b_class_licence', task.b_class_licence)
        task.file_sent       = 'file_sent' in request.form
        task.inspection_done = 'inspection_done' in request.form
        task.cd_payment_done = 'cd_payment_done' in request.form
        task.connection_done = 'connection_done' in request.form
        task.meter_available = 'meter_available' in request.form
        task.ae_completed    = 'ae_completed' in request.form
        task.notes           = _clean(request.form.get('notes', ''), 1000)
        if not task.id:
            db.session.add(task)
            db.session.flush()
        log_action(pid, 'KSEB tasks updated')

        if task.connection_done and not AppInstallation.query.filter_by(project_id=pid).first():
            db.session.add(AppInstallation(project_id=pid, status='Pending', scheduled_date=date.today()))
            log_action(pid, 'KSEB connection complete → App Installation queued', new_val='Pending')
            for u in User.query.filter_by(role='service', is_active=True).all():
                create_notification(u.id, pid,
                    f'KSEB connection done for {proj.project_code} — {proj.customer.name} '
                    f'({proj.inverter_capacity_kw} kW). Schedule app installation.', 'task')
        db.session.flush()
        auto_advance_stage(proj)
        db.session.commit()
        flash('KSEB tasks updated.', 'success')
        return redirect(url_for('kseb', pid=pid))

    return render_template('kseb.html', proj=proj, task=task)


# ─────────────────────────────────────────────────────────────────────────────
# WORKERS
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/workers')
@login_required
@roles_required('admin', 'onsite', 'payments','director')
def workers():
    all_workers = Worker.query.options(
        selectinload(Worker.assignments).joinedload(WorkerAssignment.project),
        selectinload(Worker.job_cards).joinedload(JobCard.project),
        selectinload(Worker.job_cards).joinedload(JobCard.closer),
        selectinload(Worker.job_cards).joinedload(JobCard.approver),
        selectinload(Worker.advances).joinedload(WorkerAdvance.project),
        selectinload(Worker.ledger_entries).joinedload(WorkerLedger.recorder),
        selectinload(Worker.weekly_payments),
    ).order_by(Worker.is_active.desc(), Worker.name).all()
    return render_template('workers.html',
        workers=all_workers, today=date.today())
@app.route('/workers/new', methods=['GET', 'POST'])
@login_required
@roles_required('admin', 'onsite')
def new_worker():
    if request.method == 'POST':
        try:
            name  = _clean(request.form.get('name', ''), 100)
            phone = _clean(request.form.get('phone', ''), 20) or None
            skill = _clean(request.form.get('skill', ''), 80) or None
            rate  = _safe_float(request.form.get('rate_per_day', 0))

            if not name:
                flash('Worker name is required.', 'danger')
                return redirect(url_for('new_worker'))

            worker = Worker(name=name, phone=phone, skill=skill, rate_per_day=rate)
            db.session.add(worker)
            db.session.commit()
            # log_admin_action('CREATE_WORKER', target=name)
            flash(f'Worker {name} added successfully.', 'success')
            return redirect(url_for('workers'))
        except Exception as e:
            db.session.rollback()
            flash('An error occurred while adding the worker. Please try again.', 'danger')

    return render_template('new_worker.html')

@app.route('/workers/<int:worker_id>/edit', methods=['GET', 'POST'])
@login_required
@roles_required('admin', 'onsite')
def edit_worker(worker_id):
    worker = Worker.query.get_or_404(worker_id)

    if request.method == 'POST':
        try:
            name  = _clean(request.form.get('name', ''), 100)
            phone = _clean(request.form.get('phone', ''), 20) or None
            skill = _clean(request.form.get('skill', ''), 80) or None
            rate  = _safe_float(request.form.get('rate_per_day', 0))

            if not name:
                flash('Worker name is required.', 'danger')
                return redirect(url_for('edit_worker', worker_id=worker_id))

            old_rate = float(worker.rate_per_day or 0)
            worker.name         = name
            worker.phone        = phone
            worker.skill        = skill
            worker.rate_per_day = rate
            db.session.commit()

            # log_admin_action('EDIT_WORKER', target=name,
                            #  detail=f'rate ₹{old_rate:,.0f}→₹{rate:,.0f}' if abs(old_rate - rate) > 0.01 else '')
            flash(f'Worker {name} updated successfully.', 'success')
            return redirect(url_for('workers'))
        except Exception as e:
            db.session.rollback()
            flash('An error occurred while updating the worker. Please try again.', 'danger')

    return render_template('edit_worker.html', worker=worker)


@app.route('/workers/<int:worker_id>/delete', methods=['POST'])
@login_required
@roles_required('admin')
def delete_worker(worker_id):
    try:
        worker = Worker.query.get_or_404(worker_id)

        active = WorkerAssignment.query.filter_by(
            worker_id=worker_id
        ).filter(WorkerAssignment.status.in_(['Assigned', 'Active'])).first()

        if active:
            flash(
                f'Cannot delete {worker.name} — they have active assignments. '
                f'Complete or unassign them first.', 'danger'
            )
            return redirect(url_for('workers'))

        open_cards = JobCard.query.filter_by(
            worker_id=worker_id
        ).filter(JobCard.status.in_(['Open', 'PendingApproval', 'Approved'])).first()

        if open_cards:
            flash(
                f'Cannot delete {worker.name} — they have open or approved job cards.', 'danger'
            )
            return redirect(url_for('workers'))

        worker.is_active = False
        db.session.commit()
        # log_admin_action('DELETE_WORKER', target=worker.name)
        flash(f'Worker {worker.name} has been deactivated.', 'warning')

    except Exception as e:
        db.session.rollback()
        print("DELETE ERROR:",e)
        flash('An error occurred. Please try again.', 'danger')

    return redirect(url_for('workers'))

@app.route('/workers/<int:worker_id>/restore', methods=['POST'])
@login_required
@roles_required('admin')
def restore_worker(worker_id):
    try:
        worker = Worker.query.get_or_404(worker_id)
        worker.is_active = True
        db.session.commit()
        # log_admin_action('RESTORE_WORKER', target=worker.name)
        flash(f'Worker {worker.name} has been restored.', 'success')
    except Exception as e:
        db.session.rollback()
        flash('An error occurred. Please try again.', 'danger')
    return redirect(url_for('workers'))

@app.route('/projects/<int:pid>/assign_worker', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def assign_worker(pid):
    start    = request.form.get('start_date')
    end      = request.form.get('end_date')
    days     = max((date.fromisoformat(end) - date.fromisoformat(start)).days + 1, 0) if start and end else 0
    phase    = request.form.get('work_phase', 'Structure')

    worker_id = int(request.form['worker_id'])
    wa = WorkerAssignment(project_id=pid, worker_id=worker_id,
        start_date=date.fromisoformat(start) if start else None,
        end_date=date.fromisoformat(end) if end else None,
        days_worked=days, work_phase=phase, status='Assigned')
    db.session.add(wa)

    assigned_worker = Worker.query.get(worker_id)
    db.session.add(JobCard(project_id=pid, worker_id=worker_id,
        work_phase=phase, rate_per_day=assigned_worker.rate_per_day, status='Open'))

    log_action(pid, f'Worker assigned: ID {assigned_worker.name} ({phase})', new_val='Assigned')
    db.session.commit()
    flash('Worker assigned.', 'success')
    return redirect(url_for('onsite_progress', pid=pid))


@app.route('/projects/<int:pid>/unassign_worker/<int:aid>', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def unassign_worker(pid, aid):
    wa = WorkerAssignment.query.get_or_404(aid)
    if wa.status == 'Paid':
        flash('Cannot unassign a worker who has already been paid.', 'danger')
        return redirect(url_for('project_detail', pid=pid))
    for card in JobCard.query.filter_by(project_id=pid, worker_id=wa.worker_id,
            work_phase=wa.work_phase).filter(JobCard.status.in_(['Open','PendingApproval'])).all():
        card.status = 'Voided'
    worker_name = wa.worker.name
    phase       = wa.work_phase
    log_action(pid, f'Worker unassigned: {worker_name} — {phase}', old_val=wa.status)
    db.session.delete(wa)
    db.session.commit()
    flash(f'{worker_name} unassigned from {phase} phase.', 'success')
    return redirect(url_for('onsite_board', pid=pid))


@app.route('/projects/<int:pid>/update_assignment/<int:aid>', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def update_assignment(pid, aid):
    wa        = WorkerAssignment.query.get_or_404(aid)
    new_phase = request.form.get('work_phase', wa.work_phase)
    wa.work_phase = new_phase

    new_status = request.form.get('status', wa.status)
    if new_status == 'Paid' and wa.status != 'Completed':
        flash('Worker must be marked Completed before payment can be recorded.', 'danger')
        return redirect(url_for('project_detail', pid=pid))
    wa.status = new_status

    if new_wid := request.form.get('worker_id'):
        wa.worker_id = int(new_wid)

    log_action(pid, f'Worker assignment updated: {wa.worker.name}', new_val=wa.status)
    db.session.commit()
    flash('Assignment updated.', 'success')
    return redirect(url_for('project_detail', pid=pid))


@app.route('/worker/payment/<int:pay_id>/delete', methods=['POST'])
@login_required
@roles_required('admin')
def delete_worker_payment(pay_id):
    pay    = WorkerWeeklyPayment.query.get_or_404(pay_id)
    worker = pay.worker
    reason = _clean(request.form.get('reason', ''), 500)
    for proj in pay.projects:
        for wa in proj.assignments:
            if wa.worker_id == worker.id and wa.status == 'Paid':
                wa.status = 'Completed'
        log_action(proj.id,
            f'Worker payment voided: {worker.name} — week {pay.week_start}. '
            f'Reason: {reason or "Not provided"}', old_val=str(pay.amount))
    db.session.delete(pay)
    db.session.commit()
    flash(f'Payment for {worker.name} (week {pay.week_start}) voided.', 'warning')
    return redirect(url_for('workers'))


@app.route('/projects/<int:pid>/onsite_progress', methods=['GET', 'POST'])
@login_required
@roles_required('admin', 'onsite')
def onsite_progress(pid):
    proj     = Project.query.get_or_404(pid)
    progress = proj.onsite_progress or OnsiteProgress(project_id=pid)
    all_workers=Worker.query.order_by(Worker.name).all()
    all_stock_items = StockItem.query.filter_by(is_active=True).order_by(
        StockItem.category, StockItem.name).all() 
    delivered_stock_txns = (StockTransaction.query               
        .filter_by(project_id=pid, source='OnsiteDelivery')
        .order_by(StockTransaction.created_at.desc())
        .all())
    if request.method == 'POST':
        
        new_struct  = request.form.get('structure_work_status', progress.structure_work_status)
        new_install = request.form.get('installation_status', '')
        new_elec    = request.form.get('electrical_status', '')

        old_struct  = progress.structure_work_status
        old_install = progress.installation_status or 'NotStarted'
        old_elec    = progress.electrical_status   or 'NotStarted'
        old_materials_delivered = progress.materials_delivered
        progress.important_notes=request.form.get('important_notes',progress.important_notes or '')
        progress.structure_work_status = new_struct
        progress.structure_notes       = _clean(request.form.get('structure_notes', ''), 500)

        progress.installation_status = new_install if new_install and new_install != 'None' else (progress.installation_status or 'NotStarted')
        progress.installation_notes  = _clean(request.form.get('installation_notes', ''), 500)

        progress.electrical_status = new_elec if new_elec and new_elec != 'None' else (progress.electrical_status or 'NotStarted')
        progress.electrical_notes  = _clean(request.form.get('electrical_notes', ''), 500)

        progress.updated_by = current_user.id 
        progress.materials_ordered        = request.form.get('materials_ordered') == 'on'
        progress.materials_ordered_date   = date.fromisoformat(request.form['materials_ordered_date']) if request.form.get('materials_ordered_date') else (progress.materials_ordered_date or date.today())
        progress.materials_delivered      = request.form.get('materials_delivered') == 'on'
        delivered_date_raw = (
            request.form.get('materials_delivered_date_override')
            or request.form.get('materials_delivered_date')
        )
        progress.materials_delivered_date = date.fromisoformat(delivered_date_raw) if delivered_date_raw else (progress.materials_delivered_date or date.today())
        if progress.materials_delivered and not old_materials_delivered:
            for u in User.query.filter_by(role='payments', is_active=True).all():
                create_notification(u.id, pid,
                    f'{proj.project_code} — {proj.customer.name}: Materials delivered to site '
                    f'on {progress.materials_delivered_date.strftime("%d %b %Y")}.', 'info')
            log_action(pid, 'Payments team notified: materials delivered', new_val='Delivered')
        for field, col in [
            ('structure_start_date','structure_start_date'), ('structure_end_date','structure_end_date'),
            ('installation_start_date','installation_start_date'), ('installation_end_date','installation_end_date'),
            ('electrical_start_date','electrical_start_date'), ('electrical_end_date','electrical_end_date'),
        ]:
            if val := request.form.get(field):
                setattr(progress, col, date.fromisoformat(val))

        if not progress.id:
            db.session.add(progress)

        changes = []
        if old_struct  != progress.structure_work_status: changes.append(f'Structure: {old_struct} → {progress.structure_work_status}')
        if old_install != progress.installation_status:   changes.append(f'Installation: {old_install} → {progress.installation_status}')
        if old_elec    != progress.electrical_status:     changes.append(f'Electrical: {old_elec} → {progress.electrical_status}')
        log_action(pid, ('Onsite: ' + ', '.join(changes)) if changes else 'Onsite dates/notes updated')

        if changes:
            for u in User.query.filter_by(role='payments', is_active=True).all():
                create_notification(u.id, pid,
                    f'{proj.project_code} — {proj.customer.name}: Onsite work update — '
                    + ', '.join(changes), 'info')

        db.session.flush()
        auto_advance_stage(proj)
        db.session.commit()
        flash('Onsite progress updated.', 'success')
        return redirect(url_for('onsite_progress', pid=pid))

    return render_template('onsite_progress.html', proj=proj, progress=progress,all_workers=all_workers,all_stock_items=all_stock_items,delivered_stock_txns=delivered_stock_txns,today=date.today())

@app.route('/projects/<int:pid>/onsite_log', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def add_onsite_log(pid):
    note  = _clean(request.form.get('note', ''), 500)
    phase = request.form.get('work_phase', 'Structure')
    if not note:
        flash('Note cannot be empty.', 'danger')
        return redirect(url_for('onsite_progress', pid=pid))
    db.session.add(OnsiteLog(project_id=pid, log_date=date.today(),
        work_phase=phase, note=note, logged_by=current_user.id))
    log_action(pid, f'Onsite log added: {phase}', new_val=note[:60])
    db.session.commit()
    flash('Log entry added.', 'success')
    return redirect(url_for('onsite_progress', pid=pid))


@app.route('/job_card/<int:card_id>/close', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def close_job_card(card_id):
    card = JobCard.query.get_or_404(card_id)
    if card.status != 'Open':
        flash('This job card is not open.', 'danger')
        return redirect(url_for('workers'))
    card.actual_days  = Decimal(request.form['actual_days'])
    card.final_amount = Decimal(request.form['final_amount'])
    card.description  = _clean(request.form.get('description', ''), 300) or None
    card.status       = 'Approved'
    card.closed_at    = datetime.utcnow()
    card.closed_by    = current_user.id
    card.approved_at = datetime.utcnow()
    card.approved_by = current_user.id
 
    last = WorkerLedger.query.filter_by(worker_id=card.worker_id).order_by(WorkerLedger.id.desc()).first()
    prev = float(last.balance_after) if last else 0.0
    db.session.add(WorkerLedger(
        worker_id=card.worker_id, entry_date=date.today(),
        entry_type='Earning', direction='Credit', amount=card.final_amount,
        reference_type='JobCard', reference_id=card.id,
        balance_after=prev + float(card.final_amount), recorded_by=current_user.id,
        notes=f'{card.work_phase} — {card.project.project_code}',
    ))
    log_action(card.project_id,
        f'Job card closed: {card.worker.name} — {card.work_phase} ({card.actual_days} days)',
        new_val=str(card.final_amount))
    db.session.commit()
    flash(f'Job card closed — ₹{card.final_amount:,.0f} added to {card.worker.name}\'s balance.', 'success')
    return redirect(url_for('workers'))


# @app.route('/job_card/<int:card_id>/approve', methods=['POST'])
# @login_required
# @roles_required('admin', 'onsite')
# def approve_job_card(card_id):
#     card = JobCard.query.get_or_404(card_id)
#     if card.status != 'PendingApproval':
#         flash('Card is not pending approval.', 'danger')
#         return redirect(url_for('workers'))
#     card.status      = 'Approved'
#     card.approved_at = datetime.utcnow()
#     card.approved_by = current_user.id

#     last = WorkerLedger.query.filter_by(worker_id=card.worker_id).order_by(WorkerLedger.id.desc()).first()
#     prev = float(last.balance_after) if last else 0.0
#     db.session.add(WorkerLedger(
#         worker_id=card.worker_id, entry_date=date.today(),
#         entry_type='Earning', direction='Credit', amount=card.final_amount,
#         reference_type='JobCard', reference_id=card.id,
#         balance_after=prev + float(card.final_amount), recorded_by=current_user.id,
#         notes=f'{card.work_phase} — {card.project.project_code}',
#     ))
#     log_action(card.project_id, f'Job card approved: {card.worker.name} — {card.work_phase}',
#                new_val=str(card.final_amount))
#     db.session.commit()
#     flash(f'Job card approved. ₹{card.final_amount:,.0f} added to {card.worker.name}\'s balance.', 'success')
#     return redirect(url_for('workers'))


@app.route('/job_card/<int:card_id>/void', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def void_job_card(card_id):
    card = JobCard.query.get_or_404(card_id)
    if card.status == 'Paid':
        flash('Paid job cards cannot be voided.', 'danger')
        return redirect(url_for('workers'))
    old = card.status
    card.status = 'Voided'
    log_action(card.project_id, f'Job card voided: {card.worker.name} — {card.work_phase}',
               old_val=old, new_val='Voided')
    db.session.commit()
    flash(f'Job card for {card.worker.name} voided.', 'warning')
    return redirect(url_for('workers'))


@app.route('/worker/<int:worker_id>/advance', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def give_advance(worker_id):
    worker = Worker.query.get_or_404(worker_id)
    amount = Decimal(request.form['amount'])
    if amount <= 0:
        flash('Amount must be greater than 0.', 'danger')
        return redirect(url_for('workers'))
    given_date = datetime.strptime(request.form['given_date'], '%Y-%m-%d').date()
    notes      = _clean(request.form.get('notes', ''), 300) or None
    advance = WorkerAdvance(worker_id=worker_id, amount=amount,
        given_date=given_date, given_by=current_user.id, notes=notes, status='Outstanding')
    db.session.add(advance)
    db.session.flush()

    last = WorkerLedger.query.filter_by(worker_id=worker_id).order_by(WorkerLedger.id.desc()).first()
    prev = float(last.balance_after) if last else 0.0
    db.session.add(WorkerLedger(
        worker_id=worker_id, entry_date=given_date, entry_type='Advance', direction='Debit',
        amount=amount, reference_type='Advance', reference_id=advance.id,
        balance_after=prev - float(amount), recorded_by=current_user.id,
        notes=notes or f'Advance given on {given_date}',
    ))
    db.session.commit()
    flash(f'Advance of ₹{amount:,.0f} recorded for {worker.name}.', 'success')
    return redirect(url_for('workers'))


@app.route('/worker/<int:worker_id>/settle', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def settle_worker(worker_id):
    worker = Worker.query.get_or_404(worker_id)
    last   = WorkerLedger.query.filter_by(worker_id=worker_id).order_by(WorkerLedger.id.desc()).first()
    current_balance = float(last.balance_after) if last else 0.0
    if current_balance <= 0:
        flash('No balance to settle.', 'warning')
        return redirect(url_for('workers'))

    amount_paid = Decimal(request.form['amount'])
    notes       = _clean(request.form.get('notes', ''), 300) or None
    new_balance = current_balance - float(amount_paid)

    db.session.add(WorkerLedger(
        worker_id=worker_id, entry_date=date.today(), entry_type='Settlement',
        direction='Debit', amount=amount_paid, reference_type='Manual',
        balance_after=new_balance, recorded_by=current_user.id, notes=notes,
    ))

    for advance in WorkerAdvance.query.filter_by(worker_id=worker_id).filter(
            WorkerAdvance.status.in_(['Outstanding','PartiallyRecovered'])).all():
        still_owed = float(advance.amount) - float(advance.recovered_amount)
        if still_owed <= 0:
            continue
        recover = min(still_owed, float(amount_paid))
        advance.recovered_amount = float(advance.recovered_amount) + recover
        advance.status = 'Cleared' if float(advance.recovered_amount) >= float(advance.amount) else 'PartiallyRecovered'

    for jc in JobCard.query.filter_by(worker_id=worker_id, status='Approved').all():
        jc.status = 'Paid'
        log_action(jc.project_id, f'Worker paid (settlement): {worker.name} — {jc.work_phase}',
                   new_val=str(jc.final_amount))

    db.session.commit()
    flash(f'Settlement of ₹{amount_paid:,.0f} recorded for {worker.name}. Remaining balance: ₹{new_balance:,.0f}.', 'success')
    return redirect(url_for('workers'))


@app.route('/ledger/<int:entry_id>/void', methods=['POST'])
@login_required
@roles_required('admin')
def void_ledger_entry(entry_id):
    entry  = WorkerLedger.query.get_or_404(entry_id)
    worker = entry.worker
    last   = WorkerLedger.query.filter_by(worker_id=worker.id).order_by(WorkerLedger.id.desc()).first()
    prev   = float(last.balance_after) if last else 0.0
    reverse_dir = 'Debit' if entry.direction == 'Credit' else 'Credit'
    new_balance = prev - float(entry.amount) if entry.direction == 'Credit' else prev + float(entry.amount)
    db.session.add(WorkerLedger(
        worker_id=worker.id, entry_date=date.today(), entry_type=entry.entry_type,
        direction=reverse_dir, amount=entry.amount, reference_type='Reversal',
        reference_id=entry.id, balance_after=new_balance, recorded_by=current_user.id,
        notes=f'Reversal of entry #{entry.id}',
    ))
    db.session.commit()
    flash(f'Ledger entry #{entry.id} reversed. Balance updated to ₹{new_balance:,.0f}.', 'warning')
    return redirect(url_for('workers'))


@app.route('/advance/<int:advance_id>/recover', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def recover_advance(advance_id):
    advance    = WorkerAdvance.query.get_or_404(advance_id)
    still_owed = float(advance.amount) - float(advance.recovered_amount)
    recover    = min(_safe_float(request.form.get('recover_amount'), still_owed), still_owed)
    advance.recovered_amount = float(advance.recovered_amount) + recover
    advance.status = 'Cleared' if float(advance.recovered_amount) >= float(advance.amount) else 'PartiallyRecovered'
    db.session.commit()
    flash(f'₹{recover:,.0f} marked as recovered from advance.', 'success')
    return redirect(url_for('workers'))
@app.route('/project/<int:pid>/panel-item/add', methods=['POST'])
@login_required
def add_panel_item(pid):
    proj = Project.query.get_or_404(pid)
    item = PanelItem(
        project_id=pid,
        brand=request.form['brand'],
        panel_type=request.form['panel_type'],
        wattage=int(request.form.get('wattage') or 0),
        quantity=int(request.form['quantity']),
    )
    db.session.add(item)
    db.session.flush()
    stock_item_id = request.form.get('stock_item_id', type=int)
    if stock_item_id:
        record_stock_txn(stock_item_id, 'Out', item.quantity, source='PanelItem',
                      project_id=pid, reference_id=item.id,
                      notes=f'Used on {proj.project_code}')
    db.session.add(item); db.session.commit()
    return redirect(url_for('onsite_progress', pid=pid))

@app.route('/project/<int:pid>/panel-item/<int:item_id>/delete', methods=['POST'])
@login_required
def delete_panel_item(pid, item_id):
    item = PanelItem.query.get_or_404(item_id)
    db.session.delete(item); db.session.commit()
    return redirect(url_for('onsite_progress', pid=pid))

@app.route('/project/<int:pid>/extra-material/add', methods=['POST'])
@login_required
def add_extra_material(pid):
    mat = ExtraMaterial(
        project_id=pid,
        description=request.form['description'],
        quantity_label=request.form.get('quantity_label',''),
    )
    db.session.add(mat); db.session.commit()
    return redirect(url_for('onsite_progress', pid=pid))

@app.route('/project/<int:pid>/extra-material/<int:item_id>/delete', methods=['POST'])
@login_required
def delete_extra_material(pid, item_id):
    mat = ExtraMaterial.query.get_or_404(item_id)
    db.session.delete(mat); db.session.commit()
    return redirect(url_for('onsite_progress', pid=pid))

@app.route('/projects/<int:pid>/materials/dispatch/<int:mid>', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def dispatch_material(pid, mid):
    proj     = Project.query.get_or_404(pid)
    material = Material.query.get_or_404(mid)
    material.dispatch_status = 'Dispatched'
    material.dispatch_date   = date.today()
    log_action(pid, f'Material dispatched: {material.item_name}', new_val='Dispatched')
    stock_item_id = request.form.get('stock_item_id', type=int)
    if stock_item_id:
        record_stock_txn(stock_item_id, 'Out', float(material.quantity or 0), source='Material',
                      project_id=pid, reference_id=material.id,
                      notes=f'Dispatched on {proj.project_code}')
    db.session.commit()
    flash(f'{material.item_name} marked as dispatched.', 'success')
    return redirect(url_for('project_detail', pid=pid))

# ── Onsite: mark materials delivered AND deduct stock in one step ─────────────
@app.route('/projects/<int:pid>/onsite_progress/deliver_stock', methods=['POST'])
@login_required
@roles_required('admin', 'onsite','stocks')
def deliver_stock_to_site(pid):
    proj     = Project.query.get_or_404(pid)
    progress = proj.onsite_progress or OnsiteProgress(project_id=pid)
    was_delivered = progress.materials_delivered
    item_ids = request.form.getlist('stock_item_id')
    qtys     = request.form.getlist('stock_qty')

    deducted = []
    for iid, qty_raw in zip(item_ids, qtys):
        qty = _safe_float(qty_raw)
        if not iid or qty <= 0:
            continue
        item = StockItem.query.get(int(iid))
        if not item:
            continue
        if qty > float(item.current_qty or 0):
            flash(f'Not enough stock for {item.display_name} — only '
                  f'{item.current_qty} {item.unit} available.', 'danger')
            return redirect(url_for('onsite_progress', pid=pid))
        record_stock_txn(item.id, 'Out', qty, source='OnsiteDelivery',
                          project_id=pid, notes=f'Delivered on site — {proj.project_code}')
        deducted.append(f'{item.display_name} ({qty} {item.unit})')

    progress.materials_delivered      = True
    progress.materials_delivered_date = (
        date.fromisoformat(request.form['delivered_date'])
        if request.form.get('delivered_date') else date.today()
    )
    if not progress.materials_ordered:
        progress.materials_ordered      = True
        progress.materials_ordered_date = progress.materials_ordered_date or progress.materials_delivered_date
    if not progress.id:
        db.session.add(progress)
    if not was_delivered:
        for u in User.query.filter_by(role='payments', is_active=True).all():
            create_notification(u.id, pid,
                f'{proj.project_code} — {proj.customer.name}: Materials delivered to site'
                + (f' — {", ".join(deducted)}.' if deducted else '.'), 'info')

    log_action(pid, 'Materials delivered to site' +
               (f': {", ".join(deducted)}' if deducted else ' (no stock items selected)'),
               new_val='Delivered')
    log_action(pid, 'Materials delivered to site' +
               (f': {", ".join(deducted)}' if deducted else ' (no stock items selected)'),
               new_val='Delivered')
    db.session.flush()
    auto_advance_stage(proj)
    db.session.commit()
    flash('Materials marked as delivered' +
          (' and deducted from stock.' if deducted else '.'), 'success')
    return redirect(url_for('onsite_progress', pid=pid))
@app.route('/projects/<int:pid>/stock_delivery/<int:tid>/delete', methods=['POST'])
@login_required
@roles_required('admin', 'onsite', 'stocks')
def delete_stock_delivery(pid, tid):
    t = StockTransaction.query.filter_by(
        id=tid, project_id=pid, source='OnsiteDelivery').first_or_404()
    item = t.stock_item
    qty  = float(t.quantity or 0)

    # Put the quantity back into stock via a reversal entry (ledger stays intact)
    new_balance = float(item.current_qty or 0) + qty
    db.session.add(StockTransaction(
        stock_item_id=item.id, txn_type='In', quantity=qty,
        source='DeliveryReversal', project_id=pid, reference_id=t.id,
        notes=f'Delivery removed — {t.project.project_code if t.project else pid}',
        balance_after=new_balance, recorded_by=current_user.id,
    ))
    item.current_qty = new_balance

    # Mark the original as voided so it drops off the delivered list
    t.source = 'OnsiteDeliveryVoided'

    log_action(pid, f'Delivered material removed: {item.display_name} ({qty:g} {item.unit}) — stock restored',
               new_val='Removed')
    db.session.commit()
    flash(f'{item.display_name} removed from delivery. {qty:g} {item.unit} returned to stock.', 'warning')
    return redirect(url_for('onsite_progress', pid=pid))


@app.route('/projects/<int:pid>/materials/reset', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def reset_materials_status(pid):
    proj = Project.query.get_or_404(pid)
    progress = proj.onsite_progress
    if not progress:
        flash('Nothing to reset.', 'warning')
        return redirect(url_for('onsite_progress', pid=pid))

    what = request.form.get('what', 'delivered')   # 'delivered' or 'all'
    progress.materials_delivered      = False
    progress.materials_delivered_date = None
    if what == 'all':
        progress.materials_ordered      = False
        progress.materials_ordered_date = None
    progress.updated_by = current_user.id

    log_action(pid, 'Materials delivery reset' if what == 'delivered'
                    else 'Materials order & delivery reset', new_val='Reset')
    db.session.commit()
    flash('Materials status cleared. You can mark it again with the correct date.', 'warning')
    return redirect(url_for('onsite_progress', pid=pid))

# ── Stocks: manual purchase from a distributor (not tied to a project) ────────
@app.route('/stock/purchase', methods=['GET', 'POST'])
@login_required
@roles_required('admin', 'stocks', 'onsite')
@limiter.limit('30 per minute')
def stock_purchase():
    if request.method == 'GET':
        items = StockItem.query.filter_by(is_active=True).order_by(StockItem.category, StockItem.name).all()
        return render_template('stock_purchase_new.html', items=items)

    item_id  = request.form.get('stock_item_id', type=int)
    qty      = _safe_float(request.form.get('quantity'))
    vendor   = _clean(request.form.get('vendor', ''), 100)
    invoice  = _clean(request.form.get('invoice_no', ''), 60)
    notes_in = _clean(request.form.get('notes', ''), 200)

    if not item_id or qty <= 0:
        flash('Please select an item and enter a valid quantity.', 'danger')
        return redirect(url_for('stock_purchase'))

    item = StockItem.query.get_or_404(item_id)
    parts = [p for p in [f'Vendor: {vendor}' if vendor else '',
                          f'Invoice: {invoice}' if invoice else '',
                          notes_in] if p]
    record_stock_txn(item_id, 'In', qty, source='Purchase', notes=' | '.join(parts) or None)
    db.session.commit()
    flash(f'Purchase of {qty} {item.unit} "{item.display_name}" recorded'
          + (f' from {vendor}.' if vendor else '.'), 'success')
    return redirect(url_for('stock_dashboard'))
# ── Stocks: sale/dispatch to another distributor or buyer (stock out) ─────────
@app.route('/stock/sale', methods=['GET', 'POST'])
@login_required
@roles_required('admin', 'stocks','onsite')
@limiter.limit('30 per minute')
def stock_sale():
    if request.method == 'GET':
        items = StockItem.query.filter_by(is_active=True).order_by(StockItem.category, StockItem.name).all()
        return render_template('stock_sale_new.html', items=items)

    item_id   = request.form.get('stock_item_id', type=int)
    qty       = _safe_float(request.form.get('quantity'))
    sale_type = request.form.get('sale_type', '')
    buyer     = _clean(request.form.get('buyer', ''), 100)
    invoice   = _clean(request.form.get('invoice_no', ''), 60)
    notes_in  = _clean(request.form.get('notes', ''), 200)

    if not item_id or qty <= 0:
        flash('Please select an item and enter a valid quantity.', 'danger')
        return redirect(url_for('stock_sale'))

    if sale_type not in ('B2B', 'B2C'):
        flash('Please select a sale type (B2B or B2C).', 'danger')
        return redirect(url_for('stock_sale'))

    item = StockItem.query.get_or_404(item_id)
    if qty > float(item.current_qty or 0):
        flash(f'Cannot sell {qty} {item.unit} — only {item.current_qty} {item.unit} in stock.', 'danger')
        return redirect(url_for('stock_sale'))

    parts = [p for p in [f'Buyer: {buyer}' if buyer else '',
                          f'Invoice: {invoice}' if invoice else '',
                          notes_in] if p]
    record_stock_txn(item_id, 'Out', qty, source='Sale', sale_type=sale_type,
                      notes=' | '.join(parts) or None)
    db.session.commit()
    flash(f'{sale_type} sale of {qty} {item.unit} "{item.display_name}" recorded'
          + (f' to {buyer}.' if buyer else '.'), 'success')
    return redirect(url_for('stock_dashboard'))
@app.route('/product_replacements')
@login_required
@roles_required('admin', 'stocks','director','payments')
def product_replacements():
    show_archived = request.args.get('archived') == '1'
    cat_search = _clean(request.args.get('cat_q', ''), 100)

    cat_q = ProductCategory.query.filter_by(is_active=True)
    if cat_search:
        cat_q = cat_q.filter(ProductCategory.name.ilike(f'%{cat_search}%'))
    categories = cat_q.order_by(ProductCategory.name).all()

    archived_categories = []
    if show_archived:
        arch_q = ProductCategory.query.filter_by(is_active=False)
        if cat_search:
            arch_q = arch_q.filter(ProductCategory.name.ilike(f'%{cat_search}%'))
        archived_categories = arch_q.order_by(ProductCategory.name).all()

    recent = (ProductReplacement.query
              .order_by(ProductReplacement.created_at.desc())
              .limit(10).all())
    pending_total = ProductReplacement.query.filter_by(status='Pending').count()
    return render_template('product_replacements.html',
        categories=categories, archived_categories=archived_categories,
        show_archived=show_archived, recent=recent, pending_total=pending_total,
        cat_search=cat_search)
@app.route('/product_replacements/category/new', methods=['POST'])
@login_required
@roles_required('admin', 'stocks', 'director','payments')
def new_product_category():
    name = _clean(request.form.get('name', ''), 120)
    if not name:
        flash('Category name is required.', 'danger')
        return redirect(url_for('product_replacements'))
    if ProductCategory.query.filter(db.func.lower(ProductCategory.name) == name.lower()).first():
        flash(f'Category "{name}" already exists.', 'warning')
        return redirect(url_for('product_replacements'))
    cat = ProductCategory(name=name, created_by=current_user.id)
    db.session.add(cat)
    db.session.commit()
    flash(f'Category "{name}" created.', 'success')
    return redirect(url_for('product_replacement_category', cid=cat.id))
@app.route('/product_replacements/category/<int:cid>/edit', methods=['POST'])
@login_required
@roles_required('admin', 'stocks', 'director','payments')
def edit_product_category(cid):
    cat = ProductCategory.query.get_or_404(cid)
    name = _clean(request.form.get('name', ''), 120)
    if not name:
        flash('Category name is required.', 'danger')
        return redirect(request.referrer or url_for('product_replacements'))
    dup = ProductCategory.query.filter(
        db.func.lower(ProductCategory.name) == name.lower(),
        ProductCategory.id != cid
    ).first()
    if dup:
        flash(f'Category "{name}" already exists.', 'warning')
        return redirect(request.referrer or url_for('product_replacements'))
    old_name = cat.name
    cat.name = name
    db.session.commit()
    flash(f'Category renamed from "{old_name}" to "{name}".', 'success')
    return redirect(request.referrer or url_for('product_replacements'))

@app.route('/product_replacements/category/<int:cid>/delete', methods=['POST'])
@login_required
@roles_required('admin','stocks')
def delete_product_category(cid):
    cat = ProductCategory.query.get_or_404(cid)
    cat.is_active = False
    db.session.commit()
    flash(f'Category "{cat.name}" archived.', 'warning')
    return redirect(url_for('product_replacements'))




@app.route('/product_replacements/category/<int:cid>')
@login_required
@roles_required('admin', 'stocks', 'director','payments')
def product_replacement_category(cid):
    cat = ProductCategory.query.get_or_404(cid)
    search = _clean(request.args.get('q', ''), 100)
    status_filter = request.args.get('status', '')
    q = ProductReplacement.query.filter_by(category_id=cid)
    if search:
        q = q.filter(
            ProductReplacement.complaint_id.ilike(f'%{search}%') |
            ProductReplacement.order_id.ilike(f'%{search}%')
        )
    if status_filter in ('Pending', 'Cleared'):
        q = q.filter(ProductReplacement.status == status_filter)
    records = q.order_by(ProductReplacement.replacement_date.desc()).all()
    return render_template('product_replacement_category.html',
        cat=cat, records=records, search=search, status_filter=status_filter, today=date.today())

@app.route('/product_replacements/category/<int:cid>/add', methods=['POST'])
@login_required
@roles_required('admin', 'stocks', 'director','payments')
@limiter.limit('30 per minute')
def add_product_replacement(cid):
    cat = ProductCategory.query.get_or_404(cid)

    complaint_id    = _clean(request.form.get('complaint_id', ''), 60)
    serial_number   = _clean(request.form.get('serial_number', ''), 100)
    purchaser_name  = _clean(request.form.get('purchaser_name', ''), 120)
    purchaser_phone = _clean(request.form.get('purchaser_phone', ''), 20) or None
    order_id        = _clean(request.form.get('order_id', ''), 20) or None
    new_serial      = _clean(request.form.get('new_serial_number', ''), 100) or None
    notes           = _clean(request.form.get('notes', ''), 1000) or None
    rep_date_raw    = request.form.get('replacement_date')

    if not complaint_id or not serial_number or not purchaser_name:
        flash('Complaint ID, serial number and purchaser name are required.', 'danger')
        return redirect(url_for('product_replacement_category', cid=cid))

    rec = ProductReplacement(
        category_id       = cid,
        complaint_id      = complaint_id,
        serial_number     = serial_number,
        replacement_date  = date.fromisoformat(rep_date_raw) if rep_date_raw else date.today(),
        purchaser_name    = purchaser_name,
        purchaser_phone   = purchaser_phone,
        order_id           = order_id,
        new_serial_number = new_serial,
        notes             = notes,
        recorded_by       = current_user.id,
    )
    db.session.add(rec)
    db.session.commit()
    flash(f'Replacement logged for {serial_number}.', 'success')
    return redirect(url_for('product_replacement_category', cid=cid))


@app.route('/product_replacements/<int:rid>/edit', methods=['POST'])
@login_required
@roles_required('admin', 'stocks', 'director','payments')
def edit_product_replacement(rid):
    rec = ProductReplacement.query.get_or_404(rid)

    rec.complaint_id      = _clean(request.form.get('complaint_id', rec.complaint_id), 60)
    rec.serial_number     = _clean(request.form.get('serial_number', rec.serial_number), 100)
    rec.purchaser_name    = _clean(request.form.get('purchaser_name', rec.purchaser_name), 120)
    rec.purchaser_phone   = _clean(request.form.get('purchaser_phone', ''), 20) or None
    rec.order_id           = _clean(request.form.get('order_id', ''), 20) or None
    rec.new_serial_number = _clean(request.form.get('new_serial_number', ''), 100) or None
    rec.notes             = _clean(request.form.get('notes', ''), 1000) or None
    rep_date_raw = request.form.get('replacement_date')
    if rep_date_raw:
        rec.replacement_date = date.fromisoformat(rep_date_raw)

    db.session.commit()
    flash('Replacement record updated.', 'success')
    return redirect(url_for('product_replacement_category', cid=rec.category_id))
@app.route('/product_replacements/<int:rid>/clear', methods=['POST'])
@login_required
@roles_required('admin', 'stocks', 'director','payments')
def mark_replacement_cleared(rid):
    rec = ProductReplacement.query.get_or_404(rid)
    if rec.status == 'Cleared':
        flash('This case is already marked cleared.', 'warning')
        return redirect(url_for('product_replacement_category', cid=rec.category_id))
    rec.status       = 'Cleared'
    rec.cleared_date = date.today()
    rec.cleared_by   = current_user.id
    db.session.commit()
    flash(f'Case for {rec.serial_number} marked as cleared.', 'success')
    return redirect(url_for('product_replacement_category', cid=rec.category_id))


@app.route('/product_replacements/<int:rid>/reopen', methods=['POST'])
@login_required
@roles_required('admin', 'stocks', 'director','payments')
def reopen_replacement_case(rid):
    rec = ProductReplacement.query.get_or_404(rid)
    if rec.status == 'Pending':
        flash('This case is already pending.', 'warning')
        return redirect(url_for('product_replacement_category', cid=rec.category_id))
    rec.status       = 'Pending'
    rec.cleared_date = None
    rec.cleared_by   = None
    db.session.commit()
    flash(f'Case for {rec.serial_number} reopened.', 'warning')
    return redirect(url_for('product_replacement_category', cid=rec.category_id))
@app.route('/product_replacements/category/<int:cid>/restore', methods=['POST'])
@login_required
@roles_required('admin')
def restore_product_category(cid):
    cat = ProductCategory.query.get_or_404(cid)
    cat.is_active = True
    db.session.commit()
    flash(f'Category "{cat.name}" restored.', 'success')
    return redirect(url_for('product_replacements', archived=1))

@app.route('/product_replacements/<int:rid>/delete', methods=['POST'])
@login_required
@roles_required('admin','stocks')
def delete_product_replacement(rid):
    rec = ProductReplacement.query.get_or_404(rid)
    cid = rec.category_id
    db.session.delete(rec)
    db.session.commit()
    flash('Replacement record deleted.', 'warning')
    return redirect(url_for('product_replacement_category', cid=cid))
@app.route('/projects/<int:pid>/materials/update/<int:mid>', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def update_material(pid, mid):
    material = Material.query.get_or_404(mid)
    material.item_name = _clean(request.form.get('item_name', material.item_name), 100)
    material.quantity  = _safe_float(request.form.get('quantity') or 0)
    if request.form.get('dispatch_date'):
        material.dispatch_date = date.fromisoformat(request.form['dispatch_date'])
    material.dispatch_status = request.form.get('dispatch_status', material.dispatch_status)
    if material.dispatch_status == 'Delivered' and not material.received_date:
        material.received_date = date.today()
    material.notes = _clean(request.form.get('notes', ''), 500)
    log_action(pid, f'Material updated: {material.item_name}', new_val=material.dispatch_status)
    db.session.commit()
    flash(f'{material.item_name} updated.', 'success')
    return redirect(url_for('onsite_progress', pid=pid))


@app.route('/projects/<int:pid>/materials/bulk_update', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def bulk_update_materials(pid):
    proj     = Project.query.get_or_404(pid)
    dispatch_status = request.form.get('dispatch_status')
    dispatch_date   = request.form.get('dispatch_date')
    for m in proj.materials:
        m.dispatch_status = dispatch_status
        if dispatch_date:
            m.dispatch_date = date.fromisoformat(dispatch_date)
        if dispatch_status == 'Delivered' and not m.received_date:
            m.received_date = date.today()
    log_action(pid, f'All materials bulk updated to {dispatch_status}')
    db.session.commit()
    flash(f'All materials marked as {dispatch_status}.', 'success')
    return redirect(url_for('onsite_progress', pid=pid))


@app.route('/projects/<int:pid>/materials/add', methods=['POST'])
@login_required
@roles_required('admin', 'onsite')
def add_material(pid):
    proj     = Project.query.get_or_404(pid)
    material = Material(project_id=pid,
        item_name=_clean(request.form['item_name'], 100),
        quantity=_safe_float(request.form.get('quantity') or 0),
        dispatch_status='Pending',
        notes=_clean(request.form.get('notes', ''), 500))
    db.session.add(material)
    log_action(pid, f'Material added: {material.item_name}', new_val='Pending')
    db.session.commit()
    flash(f'{material.item_name} added.', 'success')
    return redirect(url_for('onsite_progress', pid=pid))

#stocks

@app.route('/stock')
@login_required
@roles_required('admin', 'stocks', 'onsite','director')
def stock_dashboard():
    selected_cat = request.args.get('category', '')
    categories = sorted({
        c[0] for c in db.session.query(StockItem.category)
        .filter_by(is_active=True).distinct()
    })
    q = StockItem.query.filter_by(is_active=True)
    if selected_cat:
        q = q.filter_by(category=selected_cat)
    items = q.order_by(StockItem.category, StockItem.brand, StockItem.name).all()
    low_stock = [i for i in items if i.is_low]
    recent_txns = (StockTransaction.query
                   .order_by(StockTransaction.created_at.desc())
                   .limit(15).all())
    recent_site_deliveries = (StockTransaction.query               # ← new
                   .filter_by(source='OnsiteDelivery')
                   .order_by(StockTransaction.created_at.desc())
                   .limit(10).all())
    return render_template('stock_dashboard.html', items=items, categories=categories,
                           selected_cat=selected_cat, low_stock=low_stock,
                           recent_txns=recent_txns,recent_site_deliveries=recent_site_deliveries)
 
 
@app.route('/stock/items')
@login_required
@roles_required('admin', 'stocks','onsite','director')
def manage_stock_items():
    items = StockItem.query.order_by(
        StockItem.is_active.desc(), StockItem.category, StockItem.brand).all()
    categories = sorted({i.category for i in items})
    brands     = sorted({i.brand for i in items if i.brand})
    units      = sorted({i.unit for i in items if i.unit})
    return render_template('stock_items.html', items=items, categories=categories,
                           brands=brands, units=units)
 
 
@app.route('/stock/items/new', methods=['GET', 'POST'])
@login_required
@roles_required('admin', 'stocks','onsite')
@limiter.limit('30 per minute')
def new_stock_item():
    if request.method == 'GET':
        categories = [r[0] for r in db.session.query(StockItem.category).distinct() if r[0]]
        brands     = [r[0] for r in db.session.query(StockItem.brand).distinct() if r[0]]
        units      = [r[0] for r in db.session.query(StockItem.unit).distinct() if r[0]]
        return render_template('stock_item_new.html',
                                categories=categories, brands=brands, units=units)

    category   = _clean(request.form.get('category', ''), 50)
    brand      = _clean(request.form.get('brand', ''), 60) or None
    subtype    = _clean(request.form.get('subtype', ''), 40) or None
    model_name = _clean(request.form.get('model_name', ''), 60) or None
    unit       = _clean(request.form.get('unit', ''), 20) or 'pcs'
    reorder_level = _safe_float(request.form.get('reorder_level', 0))

    raw_names = request.form.get('names', '')
    # dedupe within the pasted list itself, preserve order
    seen = set()
    names = []
    for line in raw_names.splitlines():
        n = _clean(line, 120)
        if n and n.lower() not in seen:
            seen.add(n.lower())
            names.append(n)

    if not category or not names:
        flash('Category and at least one item name are required.', 'danger')
        return redirect(url_for('new_stock_item'))

    created, skipped = [], []
    for name in names:
        dup = StockItem.query.filter_by(
            category=category, brand=brand, model_name=model_name, name=name,
        ).first()
        if dup:
            skipped.append(dup.display_name)
            continue

        item = StockItem(
            category      = category,
            brand         = brand,
            subtype       = subtype,
            model_name    = model_name,
            name          = name,
            unit          = unit,
            reorder_level = reorder_level,
            current_qty   = 0,
            created_by    = current_user.id,
        )
        db.session.add(item)
        created.append(name)

    db.session.commit()

    if created:
        flash(f'{len(created)} item(s) added to the catalog: {", ".join(created)}.', 'success')
    if skipped:
        flash(f'{len(skipped)} item(s) already existed and were skipped: {", ".join(skipped)}.', 'warning')
    if not created and skipped:
        return redirect(url_for('new_stock_item'))

    return redirect(url_for('manage_stock_items'))
@app.route('/stock/items/<int:iid>/edit', methods=['POST'])
@login_required
@roles_required('admin', 'stocks','onsite')
def edit_stock_item(iid):
    item = StockItem.query.get_or_404(iid)
    item.category      = _clean(request.form.get('category', item.category), 50)
    item.brand         = _clean(request.form.get('brand', ''), 60) or None
    item.subtype       = _clean(request.form.get('subtype', ''), 40) or None
    item.model_name    = _clean(request.form.get('model_name', ''), 60) or None
    item.name          = _clean(request.form.get('name', item.name), 120)
    item.unit          = _clean(request.form.get('unit', ''), 20) or 'pcs'
    item.reorder_level = _safe_float(request.form.get('reorder_level', item.reorder_level))
    db.session.commit()
    flash(f'"{item.display_name}" updated.', 'success')
    return redirect(url_for('manage_stock_items'))
 
 
@app.route('/stock/items/<int:iid>/deactivate', methods=['POST'])
@login_required
@roles_required('admin', 'stocks','onsite')
def deactivate_stock_item(iid):
    item = StockItem.query.get_or_404(iid)
    item.is_active = False
    db.session.commit()
    flash(f'"{item.display_name}" deactivated (kept for ledger history).', 'warning')
    return redirect(url_for('manage_stock_items'))
 
 
@app.route('/stock/items/<int:iid>/restore', methods=['POST'])
@login_required
@roles_required('admin', 'stocks','onsite')
def restore_stock_item(iid):
    item = StockItem.query.get_or_404(iid)
    item.is_active = True
    db.session.commit()
    flash(f'"{item.display_name}" restored.', 'success')
    return redirect(url_for('manage_stock_items'))
 
 
@app.route('/stock/adjust', methods=['POST'])
@login_required
@roles_required('admin', 'stocks', 'onsite')
@limiter.limit('30 per minute')
def stock_adjust():
    item_id  = request.form.get('stock_item_id', type=int)
    txn_type = request.form.get('txn_type', 'In')
    qty      = _safe_float(request.form.get('quantity'))
    notes    = _clean(request.form.get('notes', ''), 300)
 
    if not item_id or qty <= 0:
        flash('Please select an item and enter a valid quantity.', 'danger')
        return redirect(url_for('stock_dashboard'))
 
    item = StockItem.query.get_or_404(item_id)
    if txn_type == 'Out' and qty > float(item.current_qty or 0):
        flash(f'Cannot remove {qty} {item.unit} — only {item.current_qty} {item.unit} in stock.', 'danger')
        return redirect(url_for('stock_dashboard'))
 
    record_stock_txn(item_id, txn_type, qty, source='Manual', notes=notes)
    db.session.commit()
    flash(f'{txn_type} of {qty} {item.unit} recorded for "{item.display_name}".', 'success')
    return redirect(url_for('stock_dashboard'))
 
 
@app.route('/stock/items/<int:iid>/ledger')
@login_required
@roles_required('admin', 'stocks','onsite')
def stock_item_ledger(iid):
    item = StockItem.query.get_or_404(iid)
    txns = (StockTransaction.query.filter_by(stock_item_id=iid)
            .order_by(StockTransaction.created_at.desc()).all())
    return render_template('stock_ledger.html', item=item, txns=txns)
 
 
# ── Autocomplete data for the "add item" form (categories/brands/units
#    already in use — the dropdown grows automatically as new ones are added) ──
@app.route('/api/stock_meta')
@login_required
@roles_required('admin', 'stocks','onsite')
def api_stock_meta():
    categories = [c[0] for c in db.session.query(StockItem.category).distinct()]
    brands     = [b[0] for b in db.session.query(StockItem.brand).filter(StockItem.brand.isnot(None)).distinct()]
    units      = [u[0] for u in db.session.query(StockItem.unit).filter(StockItem.unit.isnot(None)).distinct()]
    return jsonify({
        'categories': sorted(categories),
        'brands':     sorted(brands),
        'units':      sorted(units),
    })
@app.route('/api/check_duplicate_phone')
@login_required
def api_check_duplicate_phone():
    raw_phone = request.args.get('phone', '')
    phone_clean = _clean_phone(raw_phone)
    if not phone_clean or not _validate_phone(phone_clean):
        return jsonify({'duplicate': False})

    existing = Customer.query.filter_by(phone=phone_clean).all()
    if not existing:
        return jsonify({'duplicate': False})

    matches = []
    for c in existing:
        codes = [p.project_code for p in c.projects]
        matches.append({
            'name': c.name,
            'place': c.place or '—',
            'projects': codes,
        })
    return jsonify({'duplicate': True, 'matches': matches})
# ─────────────────────────────────────────────────────────────────────────────
# SUBSIDY
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/projects/<int:pid>/subsidy', methods=['GET', 'POST'])
@login_required
def subsidy(pid):
    proj = Project.query.get_or_404(pid)
    sub  = proj.subsidy

    if request.method == 'POST':
        if current_user.role not in ['admin', 'payments', 'documents','office','documents_k']:
            flash('Subsidy can be updated only by payments or documents team', 'danger')
            return redirect(url_for('subsidy', pid=pid))

        if sub is None:
            sub = Subsidy(project_id=pid)
            db.session.add(sub)
            db.session.flush()

        exp        = _safe_float(request.form.get('expected_amount') or sub.expected_amount or 78000)
        new_status = request.form.get('status', sub.status)
        rec        = exp if new_status == 'Received' else _safe_float(request.form.get('received_amount') or sub.received_amount or 0)

        if rec > exp:
            flash(f'Received amount (₹{rec:,.0f}) cannot exceed expected amount (₹{exp:,.0f}).', 'danger')
            return redirect(url_for('subsidy', pid=pid))

        sub.status = new_status
        sub.expected_amount = exp
        sub.received_amount = rec
        sub.notes = _clean(request.form.get('notes', ''), 1000)
        if request.form.get('request_date'):
            sub.request_date = date.fromisoformat(request.form['request_date'])

        customer_share = float(sub.customer_share or 0)
        company_share  = float(sub.company_share  or 0)
        if new_status == 'Received':
            customer_share = _safe_float(request.form.get('customer_share'))
            company_share  = _safe_float(request.form.get('company_share'))
            if abs((customer_share + company_share) - rec) > 0.01:
                flash(f'Customer share (₹{customer_share:,.0f}) + Company share (₹{company_share:,.0f}) '
                      f'must equal received amount (₹{rec:,.0f}).', 'danger')
                return redirect(url_for('subsidy', pid=pid))
        sub.customer_share = customer_share
        sub.company_share  = company_share

        if sub.status == 'Redeemed':
            if proj.coordinator_id:
                create_notification(proj.coordinator_id, pid,
                    f'{proj.project_code} — {proj.customer.name}: Subsidy redeemed. Awaiting receipt.', 'info')
            log_action(pid, 'Subsidy updated: Redeemed', new_val=sub.status)
        elif sub.status == 'Received':
            if proj.coordinator_id:
                create_notification(proj.coordinator_id, pid,
                    f'{proj.project_code} — {proj.customer.name}: Subsidy amount received.', 'info')
            log_action(pid, 'Subsidy updated: Received', new_val=sub.status)

        db.session.flush()
        auto_advance_stage(proj)
        db.session.commit()
        flash('Subsidy record updated.', 'success')
        return redirect(url_for('project_detail', pid=pid) + '#subsidy')

    return render_template('project_detail.html', proj=proj, sub=sub)


# ─────────────────────────────────────────────────────────────────────────────
# APP INSTALLATION
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/installations')
@login_required
@roles_required('admin', 'service', 'documents','office','documents_k','director')
def installations():
    today = date.today()
    query = AppInstallation.query.join(Project).filter(Project.status != 'Cancelled')
    if current_user.role == 'service':
        query = query.filter(AppInstallation.assigned_to == current_user.id)
    all_installs = query.order_by(AppInstallation.created_at.desc()).all()
    pending = [i for i in all_installs if i.status != 'Completed']
    completed = [i for i in all_installs if i.status == 'Completed']
    for item in pending:
        item.days_pending = (today - item.created_at.date()).days
    technicians = User.query.filter_by(role='service', is_active=True, is_deleted=False).order_by(User.full_name).all() if current_user.role == 'admin' else []
    return render_template('installations.html', pending=pending, completed=completed, today=today, technicians=technicians)
@app.route('/installations/map')
@login_required
@roles_required('admin', 'service', 'documents', 'office', 'documents_k', 'director')
def app_install_map():
    q             = _clean(request.args.get('q', ''), 100)
    radius_km     = request.args.get('radius', 15, type=int)
    status_filter = request.args.get('status', 'Pending')
    if status_filter not in ('Pending', 'Completed', 'All'):
        status_filter = 'Pending'

    from sqlalchemy.orm import joinedload
    all_installs = (AppInstallation.query
    .join(Project)
    .options(joinedload(AppInstallation.project)
        .joinedload(Project.geo_tag),
        joinedload(AppInstallation.project)
        .joinedload(Project.customer))
    .filter(Project.status != 'Cancelled',
            Project.work_category != 'Outside')                
    .order_by(AppInstallation.id.desc())
    .all())

    if status_filter == 'Pending':
        installs = [i for i in all_installs if i.status != 'Completed']
    elif status_filter == 'Completed':
        installs = [i for i in all_installs if i.status == 'Completed']
    else:
        installs = all_installs

    geo_installs = [i for i in installs if i.project.geo_tag and i.project.geo_tag.has_gps]
    no_geo       = [i for i in installs if not (i.project.geo_tag and i.project.geo_tag.has_gps)]

    tags_json = [{
        'lat':     i.project.geo_tag.latitude,
        'lng':     i.project.geo_tag.longitude,
        'code':    i.project.project_code,
        'name':    i.project.customer.name,
        'address': i.project.customer.full_address or '—',
        'status':  i.status,
        'url':     url_for('project_detail', pid=i.project_id),
    } for i in geo_installs]

    center = (None, None)
    nearby = []
    if q:
        center = geocode_place(q + ', Kerala, India')
        if center[0]:
            for i in geo_installs:
                dist = haversine_km(center[0], center[1],
                                     i.project.geo_tag.latitude, i.project.geo_tag.longitude)
                if dist <= radius_km:
                    nearby.append((i, round(dist, 1)))
            nearby.sort(key=lambda x: x[1])
        else:
            flash(f'Could not locate "{q}".', 'warning')

    return render_template('app_install_map.html',
        installs=geo_installs, no_geo=no_geo, nearby=nearby,
        tags_json=tags_json, search_q=q, center=center, radius_km=radius_km,
        status_filter=status_filter)

@app.route('/service')
@login_required
@roles_required('admin', 'director', 'service')
def service_management():
    page     = request.args.get('page', 1, type=int)
    per_page = 30
    blocks = _active_blocks()
    search = request.args.get('search', '', type=str).strip().lower()
    coordinator_filter = _clean(request.args.get('coordinator', 'All'), 120) or 'All'
    # ── Completed-by-date lookup (admin only) ──────────────────────────
    cbd_date_str  = _clean(request.args.get('cbd_date', ''), 10)
    cbd_start_str = _clean(request.args.get('cbd_start', ''), 10)
    cbd_end_str   = _clean(request.args.get('cbd_end', ''), 10)
    cbd_records   = []
    cbd_searched  = False

    if current_user.role == 'admin' and (cbd_date_str or (cbd_start_str and cbd_end_str)):
        try:
            cbd_date  = date.fromisoformat(cbd_date_str) if cbd_date_str else None
            cbd_start = date.fromisoformat(cbd_start_str) if cbd_start_str else None
            cbd_end   = date.fromisoformat(cbd_end_str) if cbd_end_str else None
        except ValueError:
            cbd_date = cbd_start = cbd_end = None
            flash('Invalid date provided for completed-by-date search.', 'danger')

        if cbd_date or (cbd_start and cbd_end and cbd_start <= cbd_end):
            cbd_searched = True
            cbd_records = _completed_visits(cbd_date or cbd_start, cbd_date or cbd_end)

    has_service = (db.session.query(Project.id)
        .join(ServiceRecord, ServiceRecord.project_id == Project.id)
        .filter(Project.status.notin_(['Cancelled']))
        .distinct()
        .subquery())

    candidates = (Project.query
        .options(
            joinedload(Project.customer),
            joinedload(Project.coordinator),
            joinedload(Project.subsidy),
            joinedload(Project.bank_excess),
            selectinload(Project.payments),
            selectinload(Project.expenses),
            selectinload(Project.waivers),
            selectinload(Project.payment_excesses),
        )
        .filter(Project.id.in_(has_service))
        .order_by(cast(Project.project_code, Integer))
        .all())

    eligible_projects = [p for p in candidates
                         if p.status not in ('Cancelled', 'OnHold')
                         and p.work_category != 'Outside'
                         and (p.pending_amount <= 0 or p.status == 'Closed')]
    # dropdown options come from ALL eligible projects, before filtering
    coordinator_names = sorted({_svc_coord_name(p) for p in eligible_projects if _svc_coord_name(p)},
                               key=str.lower)
    has_unassigned = any(not _svc_coord_name(p) for p in eligible_projects)

    # works per active block (before coordinator filter)
    block_work_count = {}
    for p in eligible_projects:
        b = _block_for(p, blocks)
        if b:
            block_work_count[b.id] = block_work_count.get(b.id, 0) + 1

    if coordinator_filter != 'All':
        eligible_projects = [p for p in eligible_projects if _matches_coordinator(p, coordinator_filter)]

    # Blocked works stay in the normal list, stats and actions.
    # The block is only an admin/director flag + an optional filter view.
    blocked_projects = [p for p in eligible_projects if _block_for(p, blocks)]

    view = 'blocked' if (request.args.get('view') == 'blocked'
                         and current_user.role in ('admin', 'director')) else ''
    filtered = blocked_projects if view == 'blocked' else eligible_projects

    if search:
        filtered = [p for p in filtered
                    if search in str(p.project_code).lower()
                    or search in (p.customer.name or '').lower()
                    or search in (p.customer.place or '').lower()]
        page = 1

    total = len(filtered)
    start = (page - 1) * per_page
    page_projects = filtered[start:start + per_page]
    total_pages = max(1, (total + per_page - 1) // per_page)

    page_ids = [p.id for p in page_projects]
    all_records = (ServiceRecord.query
        .filter(ServiceRecord.project_id.in_(page_ids))
        .order_by(ServiceRecord.project_id, ServiceRecord.visit_number)
        .all()) if page_ids else []
    records_by_project = {}
    for r in all_records:
        records_by_project.setdefault(r.project_id, []).append(r)

    proj_data = []
    for p in page_projects:
        records   = records_by_project.get(p.id, [])
        annotated = _annotate_service_records(records)
        done    = sum(1 for r in records if r.status == 'Completed')
        over    = sum(1 for r in records if r.status == 'Overdue')
        due     = sum(1 for r in records if r.status == 'Due')
        skipped = sum(1 for r in records if r.status == 'Skipped')
        total_r = len(records)
        pct     = int(done / total_r * 100) if total_r else 0
        next_v  = next((r for r in records if r.status not in ('Completed', 'Skipped')), None)
        next_locked = next(
            (a['locked'] for a in annotated if a['rec'] is next_v), False
        ) if next_v else False

        # Only admin/director ever see the block flag; others get None
        blk = _block_for(p, blocks) if current_user.role in ('admin', 'director') else None

        proj_data.append({
            'project': p, 'records': records, 'annotated': annotated,
            'done': done, 'over': over, 'due': due, 'skipped': skipped,
            'total': total_r, 'pct': pct, 'next': next_v, 'next_locked': next_locked,
            'blocked': blk,
        })

    eligible_ids = [p.id for p in eligible_projects]

    all_service_records = (ServiceRecord.query
        .filter(ServiceRecord.project_id.in_(eligible_ids))
        .order_by(ServiceRecord.project_id, ServiceRecord.visit_number)
        .all()) if eligible_ids else []

    status_counts = {}
    for rec in all_service_records:
        status_counts[rec.status] = status_counts.get(rec.status, 0) + 1

    all_records_by_project = {}
    for rec in all_service_records:
        all_records_by_project.setdefault(rec.project_id, []).append(rec)

    upcoming_projects = 0
    for pid, records in all_records_by_project.items():
        annotated = _annotate_service_records(records)
        next_rec = next(
            (r for r in records if r.status not in ('Completed', 'Skipped')),
            None
        )
        if not next_rec:
            continue

        next_locked = next(
            (a['locked'] for a in annotated if a['rec'] is next_rec),
            False
        )

        if next_rec.status == 'Upcoming' and not next_locked:
            upcoming_projects += 1

    stats = {
        'projects':  len(eligible_projects),
        'overdue':   status_counts.get('Overdue', 0),
        'due':       status_counts.get('Due', 0),
        'completed': status_counts.get('Completed', 0),
        'upcoming':  upcoming_projects,
        'skipped':   status_counts.get('Skipped', 0),
    }

    is_block_admin = current_user.role in ('admin', 'director')

    return render_template('service_management.html',
                           proj_data=proj_data, stats=stats,
                           today=date.today(), page=page, total_pages=total_pages, search=search,
                           cbd_records=cbd_records, cbd_searched=cbd_searched,
                           cbd_date_str=cbd_date_str, cbd_start_str=cbd_start_str,
                           cbd_end_str=cbd_end_str,
                           coordinator_filter=coordinator_filter,
                           coordinator_names=coordinator_names,
                           has_unassigned=has_unassigned,
                           active_blocks=blocks if is_block_admin else [],
                           block_work_count=block_work_count if is_block_admin else {},
                           view=view,
                           blocked_total=len(blocked_projects) if is_block_admin else 0,
                           block_choices=[c for c in _coordinator_choices()
                                          if not any((b.coordinator_id and b.coordinator_id == c.uid) or
                                                     (not b.coordinator_id and c.uid is None and
                                                      (b.coordinator_name or '').lower() == c.full_name.lower())
                                                     for b in blocks)] if is_block_admin else [])

DISPATCH_ROLES = ('admin', 'director')
def _dispatch_teams():
    return ServiceTeam.query.filter_by(is_active=True).order_by(ServiceTeam.id).all()


def _code_sort(r):
    c = str(r['project'].project_code)
    return (0, int(c), '') if c.isdigit() else (1, 0, c)

def _dispatch_date_from_form():
    """Returns (date_or_None, error_or_None). Blank is (None, None)."""
    raw = request.form.get('dispatch_date', '').strip()
    if not raw:
        return None, None
    d = _parse_iso_date(raw)
    if not d:
        return None, 'Enter a valid visit date.'
    if d < date.today():
        return None, 'Visit date cannot be in the past.'
    return d, None

def _dispatch_rows():
    """The NEXT open visit of every eligible project (same eligibility rule as
    service_management). Returns (rows, labels).
    rows   -> [{'rec', 'project', 'place_key', 'block'}]
    labels -> {place_key: display label}  (most common spelling wins)"""
    refresh_service_statuses()

    projects = (Project.query
        .options(joinedload(Project.customer),
                 joinedload(Project.subsidy),
                 joinedload(Project.bank_excess),
                 selectinload(Project.payments),
                 selectinload(Project.expenses),
                 selectinload(Project.waivers),
                 selectinload(Project.payment_excesses),
                 selectinload(Project.adjustments_in))
        .filter(Project.status.notin_(['Cancelled', 'OnHold']),
                Project.work_category != 'Outside',
                Project.id.in_(db.session.query(ServiceRecord.project_id).distinct()))
        .all())
    eligible = {p.id: p for p in projects if p.pending_amount <= 0 or p.status == 'Closed'}
    if not eligible:
        return [], {}

    recs = (ServiceRecord.query
            .filter(ServiceRecord.project_id.in_(list(eligible)),
                    ServiceRecord.status.notin_(['Completed', 'Skipped']))
            .order_by(ServiceRecord.project_id, ServiceRecord.visit_number)
            .all())
    next_rec = {}
    for r in recs:
        next_rec.setdefault(r.project_id, r)          # first open visit = next one

    blocks = _active_blocks()
    rows, spellings = [], {}
    for pid, rec in next_rec.items():
        p = eligible[pid]
        raw = (p.customer.place or '').strip()
        key = re.sub(r'[\s.,\-]+', ' ', raw.lower()).strip()
        spellings.setdefault(key, Counter())[raw] += 1
        rows.append({'rec': rec, 'project': p, 'place_key': key,
                     'block': _block_for(p, blocks)})

    labels = {}
    for key, c in spellings.items():
        best = c.most_common(1)[0][0]
        labels[key] = best.title() if best else 'No place recorded'
    return rows, labels


def _group_by_place(rows, labels, by_count=False):
    groups = {}
    for r in rows:
        groups.setdefault(r['place_key'], []).append(r)
    out = []
    for key, rs in groups.items():
        rs.sort(key=_code_sort)
        out.append({'key': key, 'label': labels.get(key, key), 'rows': rs,
                    'overdue': sum(1 for r in rs if r['rec'].status == 'Overdue')})
    if by_count:
        out.sort(key=lambda g: (-len(g['rows']), g['label'].lower()))
    else:
        out.sort(key=lambda g: g['label'].lower())
    return out


def _dispatch_ids():
    return [int(i) for i in request.form.getlist('record_ids') if i.isdigit()][:2000]


def _dispatch_back():
    show = 'all' if request.form.get('show') == 'all' else 'due'
    tab = request.form.get('tab', 'pool')
    if not re.fullmatch(r'pool|blocked|team\d+', tab):
        tab = 'pool'
    return redirect(url_for('dispatch_board', show=show) + '#' + tab)

@app.route('/service/dispatch')
@login_required
@roles_required(*DISPATCH_ROLES)
def dispatch_board():
    show  = 'all' if request.args.get('show') == 'all' else 'due'
    teams = _dispatch_teams()
    rows, labels = _dispatch_rows()

    pool_rows = [r for r in rows
                 if not r['rec'].assigned_team_id
                 and (show == 'all' or r['rec'].status in ('Overdue', 'Due'))]
    team_rows = {t.id: [r for r in rows if r['rec'].assigned_team_id == t.id] for t in teams}
    blocked_rows = [r for r in rows if r['block']]

    # which teams hold open work in each place (drives the overlap warnings)
    place_teams = {}
    for t in teams:
        for key, n in Counter(r['place_key'] for r in team_rows[t.id]).items():
            place_teams.setdefault(key, []).append({'id': t.id, 'name': t.name, 'count': n})
    overlaps = [{'label': labels.get(k, k), 'teams': v}
                for k, v in sorted(place_teams.items(), key=lambda kv: labels.get(kv[0], kv[0]).lower())
                if len(v) > 1]

    return render_template('service_dispatch.html',
        teams=teams, all_teams=ServiceTeam.query.order_by(ServiceTeam.id).all(),
        team_names={t.id: t.name for t in teams},
        show=show, today=date.today(),
        pool_groups=_group_by_place(pool_rows, labels, by_count=True),
        pool_total=len(pool_rows),
        blocked_groups=_group_by_place(blocked_rows, labels),
        blocked_total=len(blocked_rows),
        team_groups={t.id: _group_by_place(team_rows[t.id], labels) for t in teams},
        team_counts={t.id: len(team_rows[t.id]) for t in teams},
        team_overdue={t.id: sum(1 for r in team_rows[t.id] if r['rec'].status == 'Overdue') for t in teams},
        place_teams=place_teams, overlaps=overlaps)

@app.route('/service/dispatch/assign', methods=['POST'])
@login_required
@roles_required(*DISPATCH_ROLES)
def dispatch_assign():
    team = db.session.get(ServiceTeam, request.form.get('team_id', type=int) or 0)
    ids = _dispatch_ids()
    visit_on, err = _dispatch_date_from_form()
    if not team or not team.is_active:
        flash('Choose a team.', 'danger'); return _dispatch_back()
    if not ids:
        flash('Select at least one work.', 'warning'); return _dispatch_back()
    if err or not visit_on:
        flash(err or 'Choose a visit date.', 'danger'); return _dispatch_back()

    # Row lock + "still unassigned" check: two admins clicking at once can't both win.
    recs = (ServiceRecord.query
            .filter(ServiceRecord.id.in_(ids),
                    ServiceRecord.assigned_team_id.is_(None),
                    ServiceRecord.status.notin_(['Completed', 'Skipped']))
            .with_for_update().all())
    now = datetime.utcnow()
    when = visit_on.strftime('%d %b %Y')
    for r in recs:
        r.assigned_team_id, r.assigned_at = team.id, now
        r.assigned_by, r.sheet_sent_at = current_user.id, None
        r.dispatch_date = visit_on
        log_action(r.project_id,
                   f'Service visit #{r.visit_number} assigned to {team.name} for {when}',
                   new_val=team.name)
    db.session.commit()

    skipped = len(ids) - len(recs)
    flash(f'{len(recs)} work(s) assigned to {team.name} for {when}.'
          + (f' {skipped} skipped — already assigned or no longer open.' if skipped else ''),
          'success' if recs else 'warning')
    return _dispatch_back()


@app.route('/service/dispatch/reassign', methods=['POST'])
@login_required
@roles_required(*DISPATCH_ROLES)
def dispatch_reassign():
    team = db.session.get(ServiceTeam, request.form.get('team_id', type=int) or 0)
    ids = _dispatch_ids()
    visit_on, err = _dispatch_date_from_form()      # blank = keep the current date
    if not team or not team.is_active:
        flash('Choose a team.', 'danger'); return _dispatch_back()
    if not ids:
        flash('Select at least one work.', 'warning'); return _dispatch_back()
    if err:
        flash(err, 'danger'); return _dispatch_back()

    recs = (ServiceRecord.query
            .filter(ServiceRecord.id.in_(ids),
                    ServiceRecord.assigned_team_id.isnot(None),
                    ServiceRecord.assigned_team_id != team.id,
                    ServiceRecord.status.notin_(['Completed', 'Skipped']))
            .with_for_update().all())
    names = {t.id: t.name for t in ServiceTeam.query.all()}
    now = datetime.utcnow()
    for r in recs:
        old = names.get(r.assigned_team_id, '?')
        r.assigned_team_id, r.assigned_at = team.id, now
        r.assigned_by, r.sheet_sent_at = current_user.id, None
        if visit_on:
            r.dispatch_date = visit_on
        log_action(r.project_id, f'Service visit #{r.visit_number} reassigned: {old} → {team.name}',
                   old_val=old, new_val=team.name)
    db.session.commit()

    skipped = len(ids) - len(recs)
    flash(f'{len(recs)} work(s) moved to {team.name}.'
          + (f' {skipped} skipped — not assigned, already with {team.name}, or closed.' if skipped else ''),
          'success' if recs else 'warning')
    return _dispatch_back()

@app.route('/service/dispatch/unassign', methods=['POST'])
@login_required
@roles_required(*DISPATCH_ROLES)
def dispatch_unassign():
    ids = _dispatch_ids()
    if not ids:
        flash('Select at least one work.', 'warning'); return _dispatch_back()

    recs = (ServiceRecord.query
            .filter(ServiceRecord.id.in_(ids),
                    ServiceRecord.assigned_team_id.isnot(None),
                    ServiceRecord.status.notin_(['Completed', 'Skipped']))
            .with_for_update().all())
    names = {t.id: t.name for t in ServiceTeam.query.all()}
    for r in recs:
        old = names.get(r.assigned_team_id, '?')
        r.assigned_team_id = r.assigned_at = r.assigned_by = r.sheet_sent_at = None
        r.dispatch_date = None
        log_action(r.project_id, f'Service visit #{r.visit_number} unassigned from {old}',
                   old_val=old, new_val=None)
    db.session.commit()
    flash(f'{len(recs)} work(s) returned to the unassigned pool.', 'success' if recs else 'warning')
    return _dispatch_back()


@app.route('/service/dispatch/set_date', methods=['POST'])
@login_required
@roles_required(*DISPATCH_ROLES)
def dispatch_set_date():
    ids = _dispatch_ids()
    visit_on, err = _dispatch_date_from_form()
    if not ids:
        flash('Select at least one work.', 'warning'); return _dispatch_back()
    if err or not visit_on:
        flash(err or 'Choose a visit date.', 'danger'); return _dispatch_back()

    recs = (ServiceRecord.query
            .filter(ServiceRecord.id.in_(ids),
                    ServiceRecord.assigned_team_id.isnot(None),
                    ServiceRecord.status.notin_(['Completed', 'Skipped']))
            .with_for_update().all())
    changed = 0
    for r in recs:
        if r.dispatch_date == visit_on:
            continue
        old = r.dispatch_date
        r.dispatch_date, r.sheet_sent_at = visit_on, None
        log_action(r.project_id, f'Service visit #{r.visit_number} team visit date changed',
                   old_val=old, new_val=visit_on)
        changed += 1
    db.session.commit()
    flash(f'Visit date set to {visit_on.strftime("%d %b %Y")} for {changed} work(s).'
          + (' Unassigned works were skipped.' if len(recs) < len(ids) else ''),
          'success' if changed else 'warning')
    return _dispatch_back()

def build_dispatch_excel(teams, rows_by_team, labels, output_dir='/tmp', only_new=False):
    today = date.today()
    headers = ['#', 'MNRE No.', 'Customer', 'Phone', 'Address', 'Inverter (kW)', 'Visit #',
               'Due date', 'Status', 'Visit on', 'Assigned on', 'Days with team', 'Done?', 'Remarks']
    n = len(headers)
    wb = Workbook()
    wb.remove(wb.active)
    used = set()

    def _group_key(r):
        return (r['rec'].dispatch_date or date.max, labels.get(r['place_key'], '').lower(), r['place_key'])

    for t in teams:
        base = (re.sub(r'[\\/*?:\[\]]', '', t.name)[:31] or f'Team {t.id}')
        name = base if base not in used else f'{base[:27]} {t.id}'
        used.add(name)
        ws = wb.create_sheet(name)
        _page_setup(ws)
        ws.freeze_panes = 'A6'

        rows = sorted(rows_by_team.get(t.id, []), key=lambda r: (_group_key(r), _code_sort(r)))
        counts = Counter(_group_key(r) for r in rows)
        subtitle = f'{t.name} — {len(rows)} work(s)' + (' (new since last download)' if only_new else '')
        for i, (txt, bg_c, fg_c, sz, italic) in enumerate([
            ('Power On Plus Solar Solutions', C_HEADER_BG, C_HEADER_FG, 14, False),
            (f'Service Dispatch — {subtitle}', C_SUBHDR_BG, C_HEADER_FG, 11, False),
            (f'Generated: {today.strftime("%d %b %Y")}', C_ALT_BG, '444444', 10, True)], 1):
            ws.merge_cells(start_row=i, start_column=1, end_row=i, end_column=n)
            c = ws.cell(i, 1)
            c.value, c.fill = txt, _fill(bg_c)
            c.font = _font(bold=not italic, color=fg_c, size=sz, italic=italic)
            c.alignment = _center()
        ws.row_dimensions[1].height = 28
        ws.row_dimensions[2].height = 22
        ws.row_dimensions[4].height = 8
        for col, h in enumerate(headers, 1):
            _style_header_cell(ws.cell(5, col), h)

        row, idx, last_key = 6, 0, None
        for r in rows:
            rec, p = r['rec'], r['project']
            visit_on = rec.dispatch_date.strftime('%d %b %Y') if rec.dispatch_date else 'No date'
            key = _group_key(r)
            if key != last_key:
                last_key = key
                ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=n)
                _style_data_cell(ws.cell(row, 1),
                                 f'{visit_on} · {labels.get(r["place_key"], "—")} — {counts[key]} work(s)',
                                 bg=C_ACCENT_BG, bold=True)
                ws.row_dimensions[row].height = 20
                row += 1
            idx += 1
            bg = C_ALT_BG if idx % 2 == 0 else 'FFFFFF'
            status = 'Overdue' if rec.scheduled_date < today else rec.status
            s_bg, s_fg = {'Overdue': (C_RED_BG, C_RED_FG), 'Due': (C_AMBER_BG, C_AMBER_FG)}.get(status, (bg, '000000'))
            days = (today - rec.assigned_at.date()).days if rec.assigned_at else ''
            vals = [idx, p.project_code, p.customer.name, p.customer.phone or '—',
                    p.customer.full_address or p.customer.place or '—',
                    p.inverter_capacity_kw, rec.visit_number,
                    rec.scheduled_date.strftime('%d %b %Y'), status, visit_on,
                    rec.assigned_at.strftime('%d %b %Y') if rec.assigned_at else '—', days, '', '']
            fmts = [None] * 5 + ['0.##'] + [None] * 8
            aligns = ['center', 'center', 'left', 'center', 'left', 'center', 'center',
                      'center', 'center', 'center', 'center', 'center', 'center', 'left']
            for col, (v, f, a) in enumerate(zip(vals, fmts, aligns), 1):
                _style_data_cell(ws.cell(row, col), v,
                                 bg=s_bg if col == 9 else bg, fg=s_fg if col == 9 else '000000',
                                 align=a, number_fmt=f)
            ws.row_dimensions[row].height = 30
            row += 1

        if not rows:
            ws.merge_cells(start_row=6, start_column=1, end_row=6, end_column=n)
            _style_data_cell(ws.cell(6, 1), 'No open works for this team.', align='center')

        for i, w in enumerate([5, 11, 24, 14, 40, 12, 9, 13, 11, 13, 13, 13, 9, 26], 1):
            ws.column_dimensions[get_column_letter(i)].width = w

    path = os.path.join(output_dir, f'ServiceDispatch_{today.isoformat()}{"_new" if only_new else ""}.xlsx')
    wb.save(path)
    return path


@app.route('/service/dispatch/download', methods=['POST'])
@login_required
@roles_required(*DISPATCH_ROLES)
def dispatch_download():
    only_new = request.form.get('scope') == 'new'
    only_team_id = request.form.get('team_id', type=int)
    teams = _dispatch_teams()
    if only_team_id:
        teams = [t for t in teams if t.id == only_team_id]
        if not teams:
            flash('Team not found.', 'danger')
            return redirect(url_for('dispatch_board'))
    rows, labels = _dispatch_rows()

    by_team, picked = {}, []
    for r in rows:
        rec = r['rec']
        if not rec.assigned_team_id or (only_new and rec.sheet_sent_at):
            continue
        if only_team_id and rec.assigned_team_id != only_team_id:
            continue
        by_team.setdefault(rec.assigned_team_id, []).append(r)
        picked.append(rec)
    if not picked:
        flash('Nothing to download — no assigned works'
              + (' that are new since the last download.' if only_new else '.'),
              'warning')
        return redirect(url_for('dispatch_board'))

    path = build_dispatch_excel(teams, by_team, labels, tempfile.gettempdir(), only_new)
    now = datetime.utcnow()
    for rec in picked:                 # "downloaded" == "sent to the team"
        rec.sheet_sent_at = now
    db.session.commit()

    dl_name = os.path.basename(path)
    if only_team_id:
        safe = re.sub(r'[^A-Za-z0-9]+', '', teams[0].name) or f'Team{teams[0].id}'
        dl_name = f'ServiceDispatch_{safe}_{date.today().isoformat()}.xlsx'
    return send_file(path, as_attachment=True, download_name=dl_name,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
@app.route('/service/dispatch/teams/save', methods=['POST'])
@login_required
@roles_required(*DISPATCH_ROLES)
def dispatch_team_save():
    action = request.form.get('action', '')
    name   = _clean(request.form.get('name', ''), 80)
    team   = (db.session.get(ServiceTeam, request.form.get('team_id', type=int) or 0)
              if action != 'add' else None)

    def _dup(exclude_id=None):
        q = ServiceTeam.query.filter(func.lower(ServiceTeam.name) == name.lower())
        if exclude_id:
            q = q.filter(ServiceTeam.id != exclude_id)
        return q.first()

    if action == 'add':
        if not name:
            flash('Enter a team name.', 'danger')
        elif _dup():
            flash(f'A team called "{name}" already exists.', 'warning')
        else:
            db.session.add(ServiceTeam(name=name))
            db.session.commit()
            flash(f'Team "{name}" added.', 'success')
    elif not team:
        flash('Team not found.', 'danger')
    elif action == 'rename':
        if not name:
            flash('Enter a team name.', 'danger')
        elif _dup(team.id):
            flash(f'A team called "{name}" already exists.', 'warning')
        else:
            team.name = name
            db.session.commit()
            flash('Team renamed.', 'success')
    elif action == 'deactivate':
        open_n = ServiceRecord.query.filter(
            ServiceRecord.assigned_team_id == team.id,
            ServiceRecord.status.notin_(['Completed', 'Skipped'])).count()
        if open_n:
            flash(f'{team.name} still has {open_n} open work(s). Move or unassign them first.', 'danger')
        else:
            team.is_active = False
            db.session.commit()
            flash(f'{team.name} deactivated.', 'warning')
    elif action == 'activate':
        team.is_active = True
        db.session.commit()
        flash(f'{team.name} activated.', 'success')
    return redirect(url_for('dispatch_board', teams=1))
def build_dispatch_completed_excel(teams, recs, start, end, output_dir='/tmp'):
    today = date.today()
    period = f'{start.strftime("%d %b %Y")} to {end.strftime("%d %b %Y")}'
    headers = ['MNRE No.', 'Customer', 'Phone', 'Place', 'Visit #', 'Completed',
               'Panel cleaning', 'Recorded by', 'Notes']
    n = len(headers)

    groups = [(t.id, t.name) for t in teams] + [(None, 'No team')]
    known = {t.id for t in teams}
    by_team = {}
    for r in recs:
        key = r.assigned_team_id if r.assigned_team_id in known else None
        by_team.setdefault(key, []).append(r)

    wb = Workbook()
    ws0 = wb.active
    ws0.title = 'Summary'
    used = {'Summary'}

    def _titles(ws, subtitle, width):
        for i, (txt, bg_c, fg_c, sz, italic) in enumerate([
            ('Power On Plus Solar Solutions', C_HEADER_BG, C_HEADER_FG, 14, False),
            (f'Service Completed — {subtitle}', C_SUBHDR_BG, C_HEADER_FG, 11, False),
            (f'Period: {period} · Generated {today.strftime("%d %b %Y")}', C_ALT_BG, '444444', 10, True)], 1):
            ws.merge_cells(start_row=i, start_column=1, end_row=i, end_column=width)
            c = ws.cell(i, 1)
            c.value, c.fill = txt, _fill(bg_c)
            c.font = _font(bold=not italic, color=fg_c, size=sz, italic=italic)
            c.alignment = _center()
        ws.row_dimensions[1].height = 28
        ws.row_dimensions[2].height = 22
        ws.row_dimensions[4].height = 8

    # Summary sheet
    _page_setup(ws0)
    _titles(ws0, 'Summary', 3)
    for col, h in enumerate(['Team', 'Visits completed', 'With panel cleaning'], 1):
        _style_header_cell(ws0.cell(5, col), h)
    row = 6
    for i, (tid, tname) in enumerate(groups):
        rs = by_team.get(tid, [])
        if tid is None and not rs:
            continue
        bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        for col, (v, a) in enumerate(zip([tname, len(rs), sum(1 for x in rs if x.panel_cleaning)],
                                         ['left', 'center', 'center']), 1):
            _style_data_cell(ws0.cell(row, col), v, bg=bg, align=a)
        row += 1
    _style_data_cell(ws0.cell(row, 1), 'TOTAL', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True)
    _style_data_cell(ws0.cell(row, 2), len(recs), bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
    _style_data_cell(ws0.cell(row, 3), sum(1 for x in recs if x.panel_cleaning),
                     bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
    for i, w in enumerate([26, 18, 20], 1):
        ws0.column_dimensions[get_column_letter(i)].width = w

    # One sheet per team
    for tid, tname in groups:
        rs = by_team.get(tid, [])
        if tid is None and not rs:
            continue
        base = re.sub(r'[\\/*?:\[\]]', '', tname)[:31] or 'Team'
        name = base if base not in used else f'{base[:27]} {tid}'
        used.add(name)
        ws = wb.create_sheet(name)
        _page_setup(ws)
        ws.freeze_panes = 'A6'
        _titles(ws, f'{tname} — {len(rs)} visit(s)', n)
        for col, h in enumerate(headers, 1):
            _style_header_cell(ws.cell(5, col), h)
        rs.sort(key=lambda r: (r.completed_date, (r.project.customer.place or '').lower(),
                               int(r.project.project_code) if str(r.project.project_code).isdigit() else 0))
        row = 6
        for i, r in enumerate(rs):
            p = r.project
            bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
            vals = [p.project_code, p.customer.name, p.customer.phone or '—', p.customer.place or '—',
                    r.visit_number, r.completed_date.strftime('%d %b %Y'),
                    'Yes' if r.panel_cleaning else 'No',
                    r.technician.full_name if r.technician else '—', r.notes or '']
            aligns = ['center', 'left', 'center', 'left', 'center', 'center', 'center', 'left', 'left']
            for col, (v, a) in enumerate(zip(vals, aligns), 1):
                _style_data_cell(ws.cell(row, col), v, bg=bg, align=a)
            ws.row_dimensions[row].height = 18
            row += 1
        if not rs:
            ws.merge_cells(start_row=6, start_column=1, end_row=6, end_column=n)
            _style_data_cell(ws.cell(6, 1), 'No completed visits in this period.', align='center')
        for i, w in enumerate([11, 24, 14, 18, 9, 13, 14, 20, 36], 1):
            ws.column_dimensions[get_column_letter(i)].width = w

    path = os.path.join(output_dir, f'ServiceCompleted_{start.isoformat()}_to_{end.isoformat()}.xlsx')
    wb.save(path)
    return path


@app.route('/service/dispatch/completed_download')
@login_required
@roles_required(*DISPATCH_ROLES)
def dispatch_completed_download():
    days  = min(max(request.args.get('days', 7, type=int) or 7, 1), 90)
    end   = date.today()
    start = end - timedelta(days=days - 1)
    recs  = _completed_visits(start, end)
    path = build_dispatch_completed_excel(_dispatch_teams(), recs, start, end, tempfile.gettempdir())
    return send_file(path, as_attachment=True, download_name=os.path.basename(path),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.route('/projects/<int:pid>/service')
@login_required
def project_service(pid):
    refresh_service_statuses()
    proj = Project.query.get_or_404(pid)

    if proj.status in ('Cancelled', 'OnHold'):
        flash('Service schedule is not active for a Cancelled or On Hold project.', 'warning')
        return redirect(url_for('project_detail', pid=pid))
    if proj.work_category == 'Outside':
        flash('Outside-work projects do not have a service schedule.', 'warning')
        return redirect(url_for('project_detail', pid=pid))

    records   = (ServiceRecord.query
               .filter_by(project_id=pid)
               .order_by(ServiceRecord.visit_number).all())
    annotated = _annotate_service_records(records)

    done    = sum(1 for r in records if r.status == 'Completed')
    over    = sum(1 for r in records if r.status == 'Overdue')
    due     = sum(1 for r in records if r.status == 'Due')
    skipped = sum(1 for r in records if r.status == 'Skipped')
    total   = len(records)
    pct     = int(done / total * 100) if total else 0
    next_v  = next((r for r in records if r.status not in ('Completed', 'Skipped')), None)
    next_locked = next(
        (a['locked'] for a in annotated if a['rec'] is next_v), False
    ) if next_v else False

    proj_data = [{
        'project':     proj,
        'records':     records,
        'annotated':   annotated,
        'done':        done,
        'over':        over,
        'due':         due,
        'skipped':     skipped,
        'total':       total,
        'pct':         pct,
        'next':        next_v,
        'next_locked': next_locked,
        'blocked': _block_for(proj)
    }]

    stats = {
        'projects':  1,
        'overdue':   over,
        'due':       due,
        'completed': done,
        'upcoming':  1 if next_v and next_v.status == 'Upcoming' and not next_locked else 0,
        'skipped':   skipped,
    }

    return render_template('service_management.html',
                           proj_data=proj_data, stats=stats,
                           today=date.today(),
                           page=1, total_pages=1, search='',
                           cbd_records=[], cbd_searched=False,
                           cbd_date_str='', cbd_start_str='', cbd_end_str='')
@app.route('/service/<int:sid>/complete', methods=['POST'])
@login_required
@roles_required('admin', 'service')
def complete_service(sid):
    rec = ServiceRecord.query.get_or_404(sid)
    if _service_blocked(rec.project):
        return redirect(request.referrer or url_for('project_service', pid=rec.project_id))

    if rec.status == 'Completed':
        flash('This service visit is already marked complete.', 'warning')
        return redirect(request.referrer or url_for('project_service', pid=rec.project_id))

    if rec.visit_number > 1 and current_user.role != 'admin':
        prev = ServiceRecord.query.filter_by(
            project_id=rec.project_id,
            visit_number=rec.visit_number - 1
        ).first()
        if not prev or prev.status != 'Completed':
            flash('Previous service visit must be completed first.', 'danger')
            return redirect(request.referrer or url_for('project_service', pid=rec.project_id))

    completed_date_str = request.form.get('completed_date', '')
    rec.completed_date = (date.fromisoformat(completed_date_str)
                          if completed_date_str else date.today())

    if rec.completed_date > date.today():
        flash('Completion date cannot be in the future.', 'danger')
        return redirect(request.referrer or url_for('project_service', pid=rec.project_id))

    rec.status         = 'Completed'
    rec.conducted_by   = current_user.id
    rec.panel_cleaning = 'panel_cleaning' in request.form
    rec.notes          = _clean(request.form.get('notes', ''), 1000)

    proj = rec.project
    backfilled_note = ' (backfilled by admin)' if (
        current_user.role == 'admin'
        and rec.completed_date < date.today() - timedelta(days=SERVICE_BACKFILL_FLAG_DAYS)
    ) else ''
    log_action(rec.project_id,
        f'Service visit #{rec.visit_number} completed{backfilled_note} — '
        f'panel cleaning: {"Yes" if rec.panel_cleaning else "No"}',
        new_val='Completed')

    _reschedule_future_visits(rec, rec.completed_date)

    if proj.coordinator_id:
        create_notification(proj.coordinator_id, rec.project_id,
            f'{proj.project_code} — {proj.customer.name}: Service visit #{rec.visit_number} '
            f'completed by {current_user.full_name}.', 'info')

    db.session.commit()
    flash(f'Service visit #{rec.visit_number} marked complete.', 'success')
    return redirect(request.referrer or url_for('project_service', pid=rec.project_id))
@app.route('/service/bulk_complete', methods=['POST'])
@login_required
@roles_required('admin', 'service')
def bulk_complete_service():
    ids                = request.form.getlist('service_ids')
    completed_date_str = request.form.get('completed_date', '')
    panel_cleaning     = 'panel_cleaning' in request.form
    notes              = _clean(request.form.get('notes', ''), 1000)

    if not ids:
        flash('No visits were selected.', 'warning')
        return redirect(url_for('service_management'))

    try:
        completed_date = date.fromisoformat(completed_date_str) if completed_date_str else date.today()
    except ValueError:
        flash('Invalid date.', 'danger')
        return redirect(url_for('service_management'))
    if completed_date > date.today():
        flash('Completion date cannot be in the future.', 'danger')
        return redirect(url_for('service_management'))

    done = skipped_locked = 0
    for sid in ids:
        if not str(sid).isdigit():
            continue
        rec = db.session.get(ServiceRecord, int(sid))
        if not rec or rec.status == 'Completed':
            continue
        if rec.visit_number > 1 and current_user.role != 'admin':
            prev = ServiceRecord.query.filter_by(
                project_id=rec.project_id, visit_number=rec.visit_number - 1).first()
            if not prev or prev.status != 'Completed':
                skipped_locked += 1
                continue

        rec.status         = 'Completed'
        rec.completed_date = completed_date
        rec.conducted_by   = current_user.id
        rec.panel_cleaning = panel_cleaning
        if notes:
            rec.notes = notes
        log_action(rec.project_id,
            f'Service visit #{rec.visit_number} completed via bulk action — '
            f'panel cleaning: {"Yes" if panel_cleaning else "No"}', new_val='Completed')
        _reschedule_future_visits(rec, completed_date)
        done += 1

    db.session.commit()
    msg = f'{done} visit(s) marked complete.'
    if skipped_locked:
        msg += f' {skipped_locked} skipped — previous visit not completed.'
    flash(msg, 'success' if done else 'warning')
    return redirect(url_for('service_management'))

@app.route('/service/<int:sid>/skip', methods=['POST'])
@login_required
@roles_required('admin')
def skip_service(sid):
    rec        = ServiceRecord.query.get_or_404(sid)
    if _service_blocked(rec.project):
        return redirect(request.referrer or url_for('project_service', pid=rec.project_id))    
    old_status = rec.status
    reason     = _clean(request.form.get('reason', ''), 500)
    rec.status = 'Skipped'
    rec.notes  = reason
    log_action(rec.project_id,
        f'Service visit #{rec.visit_number} skipped. Reason: {reason or "None"}',
        old_val=old_status, new_val='Skipped')
    db.session.commit()
    flash(f'Service visit #{rec.visit_number} skipped.', 'warning')
    return redirect(request.referrer or url_for('project_service', pid=rec.project_id))
@app.route('/service/<int:sid>/unskip', methods=['POST'])
@login_required
@roles_required('admin')
def unskip_service(sid):
    rec = ServiceRecord.query.get_or_404(sid)
    if rec.status != 'Skipped':
        flash('This visit is not currently skipped.', 'warning')
        return redirect(request.referrer or url_for('project_service', pid=rec.project_id))

    old_reason = rec.notes
    rec.status = 'Upcoming' if rec.scheduled_date >= date.today() else 'Overdue'
    rec.notes  = None

    log_action(rec.project_id,
        f'Service visit #{rec.visit_number} un-skipped (was skipped: {old_reason or "no reason given"})',
        old_val='Skipped', new_val=rec.status)
    db.session.commit()
    flash(f'Visit #{rec.visit_number} restored to {rec.status}.', 'success')
    return redirect(request.referrer or url_for('project_service', pid=rec.project_id))

@app.route('/service/<int:sid>/reschedule', methods=['POST'])
@login_required
@roles_required('admin', 'service')
def reschedule_service(sid):
    rec           = ServiceRecord.query.get_or_404(sid)
    if _service_blocked(rec.project):
        return redirect(request.referrer or url_for('project_service', pid=rec.project_id))
    new_date_str  = request.form.get('new_date', '')
    if not new_date_str:
        flash('Please provide a new date.', 'danger')
        return redirect(request.referrer or url_for('project_service', pid=rec.project_id))
    old_date           = rec.scheduled_date
    rec.scheduled_date = date.fromisoformat(new_date_str)
    rec.status         = 'Upcoming'
    log_action(rec.project_id, f'Service visit #{rec.visit_number} rescheduled',
               old_val=str(old_date), new_val=str(rec.scheduled_date))
    db.session.commit()
    flash(f'Visit #{rec.visit_number} rescheduled to {rec.scheduled_date.strftime("%d %b %Y")}.', 'success')
    return redirect(request.referrer or url_for('project_service', pid=rec.project_id))
 
@app.route('/api/service_stats')
@login_required
def api_service_stats():
    refresh_service_statuses()
    return jsonify({
        'overdue':         ServiceRecord.query.filter_by(status='Overdue').count(),
        'due':             ServiceRecord.query.filter_by(status='Due').count(),
        'upcoming':        ServiceRecord.query.filter_by(status='Upcoming').count(),
        'completed_total': ServiceRecord.query.filter_by(status='Completed').count(),
    })

def add_installation_history(installation, action, remarks=None, old_status=None, new_status=None):
    db.session.add(InstallationHistory(installation_id=installation.id, user_id=current_user.id, action=action, remarks=remarks, old_status=old_status, new_status=new_status))


@app.route('/installations/<int:installation_id>/assign', methods=['POST'])
@login_required
@roles_required('admin')
def assign_installation(installation_id):
    install = AppInstallation.query.get_or_404(installation_id)
    technician_id = request.form.get('assigned_to', type=int)
    technician = User.query.filter_by(id=technician_id, role='service', is_active=True, is_deleted=False).first()
    if not technician:
        flash('Select a valid active service technician.', 'danger')
        return redirect(url_for('installations'))
    old_status = install.status
    install.assigned_to = technician.id
    install.assigned_by = current_user.id
    if install.status in ('Pending', 'Not Attended', 'Rescheduled'):
        install.status = 'Assigned'
    add_installation_history(install, 'Technician Assigned', f'Assigned to {technician.full_name}', old_status, install.status)
    create_notification(technician.id, install.project_id, f'App installation assigned: {install.project.project_code} — {install.project.customer.name}.', 'task')
    db.session.commit()
    flash('Installation technician assigned.', 'success')
    return redirect(url_for('installations'))


@app.route('/installations/<int:installation_id>')
@login_required
@roles_required('admin', 'service')
def installation_detail(installation_id):
    install = AppInstallation.query.get_or_404(installation_id)
    if current_user.role == 'service' and install.assigned_to != current_user.id:
        abort(403)
    return render_template('installation_detail.html', installation=install)


@app.route('/projects/<int:pid>/installation', methods=['POST'])
@login_required
@roles_required('admin', 'service')
def update_installation(pid):
    proj = Project.query.get_or_404(pid)
    install = proj.app_install or AppInstallation(project_id=pid, status='Pending')
    if current_user.role == 'service' and install.assigned_to != current_user.id:
        abort(403)
    allowed = {'Pending', 'Assigned', 'Scheduled', 'In Progress', 'Completed', 'Not Attended', 'Rescheduled'}
    new_status = request.form.get('status', install.status).strip()
    if new_status not in allowed:
        flash('Invalid installation status.', 'danger')
        return redirect(url_for('project_detail', pid=pid))
    old_status = install.status
    remarks = _clean(request.form.get('notes', ''), 2000)
    scheduled_raw = request.form.get('scheduled_date', '')
    if new_status == 'Scheduled':
        if not scheduled_raw:
            flash('Select the scheduled date.', 'danger')
            return redirect(url_for('project_detail', pid=pid))
        try:
            install.scheduled_date = date.fromisoformat(scheduled_raw)
        except ValueError:
            flash('Invalid scheduled date.', 'danger')
            return redirect(url_for('project_detail', pid=pid))
    if new_status == 'Not Attended':
        if not remarks:
            flash('Reason is required when installation is not attended.', 'danger')
            return redirect(url_for('project_detail', pid=pid))
        install.not_attended_reason = remarks
    if new_status == 'Rescheduled':
        reason = _clean(request.form.get('reschedule_reason', ''), 1000)
        next_raw = request.form.get('next_visit_date', '')
        if not reason or not next_raw:
            flash('Reschedule reason and next visit date are required.', 'danger')
            return redirect(url_for('project_detail', pid=pid))
        try:
            install.next_visit_date = date.fromisoformat(next_raw)
        except ValueError:
            flash('Invalid next visit date.', 'danger')
            return redirect(url_for('project_detail', pid=pid))
        install.reschedule_reason = reason
        install.scheduled_date = install.next_visit_date
    if new_status == 'Completed':
        install.completed_date = date.today()
        install.installed_by = current_user.id
        install.not_attended_reason = None
        log_action(pid, 'App installation completed', old_val=old_status, new_val='Completed')
    install.status = new_status
    install.notes = remarks or install.notes
    if not install.id:
        db.session.add(install)
        db.session.flush()
    add_installation_history(install, 'Installation Updated', remarks or install.reschedule_reason, old_status, new_status)
    db.session.flush()
    if new_status == 'Completed':
        auto_advance_stage(proj)
    db.session.commit()
    flash('Installation record updated.', 'success')
    return redirect(url_for('project_detail', pid=pid))


# ==========================================================
# SERVICE COMPLAINT MANAGEMENT (separate from periodic ServiceRecord)
# ==========================================================

def add_complaint_history(complaint, action, remarks=None, old_status=None, new_status=None):
    db.session.add(ComplaintHistory(complaint_id=complaint.id, user_id=current_user.id, action=action, remarks=remarks, old_status=old_status, new_status=new_status))


@app.route('/complaints')
@login_required
@roles_required('admin', 'onsite', 'service', 'office', 'director')
def complaints():
    query = ServiceComplaint.query.join(Project)
    if current_user.role == 'service':
        query = query.filter(ServiceComplaint.handling_type == 'internal', ServiceComplaint.assigned_to == current_user.id)
    kind = request.args.get('type', '').strip()
    status_filter = request.args.get('status', '').strip()
    search = _clean(request.args.get('q', ''), 100)
    if kind in ('internal', 'utl'):
        query = query.filter(ServiceComplaint.handling_type == kind)
    if status_filter:
        query = query.filter(ServiceComplaint.status == status_filter)
    if search:
        query = query.filter(db.or_(
            Project.project_code.ilike(f'%{search}%'),
            ServiceComplaint.utl_complaint_id.ilike(f'%{search}%'),
    ))
    items = query.order_by(ServiceComplaint.created_at.desc()).limit(500).all()
    return render_template('complaints.html', complaints=items)


@app.route('/complaints/register', methods=['GET', 'POST'])
@login_required
@roles_required('admin', 'onsite')
def register_complaint():
    if request.method == 'POST':
        code = _clean(request.form.get('project_code', ''), 30)
        kind = request.form.get('handling_type', '').strip()
        description = _clean(request.form.get('description', ''), 5000)
        category = _clean(request.form.get('complaint_category', ''), 100)
        priority = request.form.get('priority', 'Normal')
        if kind not in ('internal', 'utl') or not description:
            flash('Select complaint type and enter complaint details.', 'danger')
            return redirect(url_for('register_complaint'))
        project = Project.query.filter_by(project_code=code).first()
        if not project:
            flash('Project / MNRE number not found.', 'danger')
            return redirect(url_for('register_complaint'))
        if priority not in ('Low', 'Normal', 'High', 'Urgent'):
            priority = 'Normal'
        utl_id = None
        registered_date = None
        initial_status = 'Open'
        if kind == 'utl':
            utl_id = _clean(request.form.get('utl_complaint_id', ''), 100)
            if not utl_id:
                flash('Enter the UTL Complaint ID supplied by UTL.', 'danger')
                return redirect(url_for('register_complaint'))
            raw_date = request.form.get('external_registered_date', '')
            if raw_date:
                try:
                    registered_date = date.fromisoformat(raw_date)
                except ValueError:
                    flash('Invalid UTL registration date.', 'danger')
                    return redirect(url_for('register_complaint'))
            initial_status = 'Registered with UTL'
        item = ServiceComplaint(project_id=project.id, handling_type=kind, utl_complaint_id=utl_id,
            complaint_category=category, description=description, priority=priority,
            reported_by=current_user.id, external_registered_date=registered_date,
            status=initial_status, assigned_to=None, assigned_by=None)
        db.session.add(item)
        db.session.flush()
        add_complaint_history(item, 'Complaint Registered', description, None, initial_status)
        db.session.commit()
        flash('Complaint registered.', 'success')
        return redirect(url_for('complaint_detail', complaint_id=item.id))
    return render_template('complaint_register.html')


@app.route('/complaints/<int:complaint_id>')
@login_required
@roles_required('admin', 'onsite', 'service', 'office', 'director')
def complaint_detail(complaint_id):
    item = ServiceComplaint.query.get_or_404(complaint_id)
    if current_user.role == 'service' and (item.handling_type != 'internal' or item.assigned_to != current_user.id):
        abort(403)
    technicians = User.query.filter_by(role='service', is_active=True, is_deleted=False).order_by(User.full_name).all() if current_user.role == 'admin' else []
    return render_template('complaint_detail.html', complaint=item, technicians=technicians)


@app.route('/complaints/<int:complaint_id>/assign', methods=['POST'])
@login_required
@roles_required('admin')
def assign_complaint(complaint_id):
    item = ServiceComplaint.query.get_or_404(complaint_id)
    if item.handling_type != 'internal':
        flash('UTL complaints are not assigned to our technicians.', 'danger')
        return redirect(url_for('complaint_detail', complaint_id=item.id))
    tech = User.query.filter_by(id=request.form.get('assigned_to', type=int), role='service', is_active=True, is_deleted=False).first()
    if not tech:
        flash('Select an active service technician.', 'danger')
        return redirect(url_for('complaint_detail', complaint_id=item.id))
    old = item.status
    item.assigned_to, item.assigned_by, item.status = tech.id, current_user.id, 'Assigned'
    add_complaint_history(item, 'Technician Assigned', f'Assigned to {tech.full_name}', old, item.status)
    create_notification(tech.id, item.project_id, f'New complaint assigned for {item.project.project_code} — {item.project.customer.name}.', 'task')
    db.session.commit()
    flash('Technician assigned.', 'success')
    return redirect(url_for('complaint_detail', complaint_id=item.id))


@app.route('/complaints/<int:complaint_id>/update', methods=['POST'])
@login_required
@roles_required('admin', 'onsite', 'service', 'office', 'director')
def update_complaint(complaint_id):
    item = ServiceComplaint.query.get_or_404(complaint_id)
    if current_user.role == 'service' and (item.handling_type != 'internal' or item.assigned_to != current_user.id):
        abort(403)
    old = item.status
    if item.handling_type == 'utl':
        if current_user.role == 'service':
            abort(403)
        allowed = {'Registered with UTL', 'Waiting for UTL Technician', 'UTL Technician Attended', 'UTL Rescheduled', 'UTL Follow-up', 'UTL Resolved'}
        new_status = request.form.get('status', '').strip()
        notes = _clean(request.form.get('followup_notes', ''), 3000)
        if new_status not in allowed or (new_status == 'UTL Resolved' and not notes):
            flash('Choose a valid UTL status; resolution details are required to close.', 'danger')
            return redirect(url_for('complaint_detail', complaint_id=item.id))
        item.status, item.followup_notes, item.last_followup_date = new_status, notes, date.today()
        if new_status == 'UTL Resolved':
            item.resolved_date, item.resolution_confirmed_by = date.today(), current_user.id
        add_complaint_history(item, 'UTL Follow-up Updated', notes, old, new_status)
    else:
        allowed = {'Assigned', 'Scheduled', 'In Progress', 'Attended - Resolved', 'Attended - Not Resolved', 'Not Attended', 'Rescheduled'}
        new_status = request.form.get('status', '').strip()
        remarks = _clean(request.form.get('remarks', ''), 3000)
        if new_status not in allowed:
            flash('Invalid internal complaint status.', 'danger')
            return redirect(url_for('complaint_detail', complaint_id=item.id))
        if new_status == 'Scheduled':
            raw = request.form.get('scheduled_date', '')
            if not raw:
                flash('Scheduled date is required.', 'danger')
                return redirect(url_for('complaint_detail', complaint_id=item.id))
            try: item.scheduled_date = date.fromisoformat(raw)
            except ValueError:
                flash('Invalid scheduled date.', 'danger')
                return redirect(url_for('complaint_detail', complaint_id=item.id))
        if new_status == 'Not Attended':
            if not remarks:
                flash('Reason is required when the visit is not attended.', 'danger')
                return redirect(url_for('complaint_detail', complaint_id=item.id))
            item.not_attended_reason = remarks
        if new_status == 'Rescheduled':
            reason = _clean(request.form.get('reschedule_reason', ''), 1000)
            raw = request.form.get('next_visit_date', '')
            if not reason or not raw:
                flash('Reschedule reason and next visit date are required.', 'danger')
                return redirect(url_for('complaint_detail', complaint_id=item.id))
            try: item.next_visit_date = date.fromisoformat(raw)
            except ValueError:
                flash('Invalid next visit date.', 'danger')
                return redirect(url_for('complaint_detail', complaint_id=item.id))
            item.reschedule_reason, item.scheduled_date = reason, item.next_visit_date
        if new_status in ('Attended - Resolved', 'Attended - Not Resolved'):
            if not remarks:
                flash('Enter technician visit / resolution remarks.', 'danger')
                return redirect(url_for('complaint_detail', complaint_id=item.id))
            item.attended_date, item.resolution_notes = date.today(), remarks
        if new_status == 'Attended - Resolved':
            item.resolved_date, item.resolution_confirmed_by = date.today(), current_user.id
        add_complaint_history(item, 'Internal Complaint Updated', remarks or item.reschedule_reason, old, new_status)
        item.status = new_status
    db.session.commit()
    flash('Complaint updated.', 'success')
    return redirect(url_for('complaint_detail', complaint_id=item.id))


# ─────────────────────────────────────────────────────────────────────────────
# ADMIN — USER MANAGEMENT
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/admin/users')
@login_required
@roles_required('admin')
def manage_users():
    active_users   = User.query.filter_by(is_deleted=False, is_active=True)\
                               .order_by(User.role, User.full_name).all()
    inactive_users = User.query.filter_by(is_deleted=False, is_active=False)\
                               .order_by(User.role, User.full_name).all()
    deleted_users  = User.query.filter_by(is_deleted=True)\
                               .order_by(User.role, User.full_name).all()
    return render_template('admin_users.html',
        users=active_users,
        inactive_users=inactive_users,
        deleted_users=deleted_users)
@app.route('/admin/users/<int:user_id>/restore', methods=['POST'])
@login_required
@roles_required('admin')
def restore_user(user_id):
    u = User.query.get_or_404(user_id)
    if not u.is_deleted:
        flash('User is not deleted.', 'warning')
        return redirect(url_for('manage_users'))
    u.is_deleted = False
    u.is_active  = True
    u.status     = 'active'
    db.session.commit()
    flash(f'User {u.username} restored successfully.', 'success')
    return redirect(url_for('manage_users'))

VALID_ROLES = ('admin', 'coordinator', 'documents', 'payments', 'onsite', 'service',
               'office', 'documents_k', 'stocks', 'director', 'finance', 'accounts')


def _parse_user_common(form):
    """Shared parsing/validation for new/edit user forms.
    Returns (data_dict, error_message_or_None)."""
    raw_email = _clean(form.get('email', ''), 120).lower()
    raw_phone = _clean(form.get('phone', ''), 20)
    phone_clean = _clean_phone(raw_phone)
    if phone_clean and len(phone_clean) != 10:
        phone_clean = ''

    if not raw_email and not phone_clean:
        return None, 'Please provide at least an email address or a phone number.'
    if raw_email and not _validate_email_format(raw_email):
        return None, 'Please enter a valid email address.'
    if raw_phone and not phone_clean:
        return None, 'Please enter a valid 10-digit phone number.'

    joined_on = None
    if form.get('joined_on'):
        try:
            joined_on = date.fromisoformat(form['joined_on'])
        except ValueError:
            return None, 'Invalid joining date.'

    return {
        'full_name':   _clean(form.get('full_name', ''), 120),
        'raw_email':   raw_email,
        'phone':       phone_clean,
        'designation': _clean(form.get('designation', ''), 80) or None,
        'joined_on':   joined_on,
        'role':        form.get('role', ''),
        'must_change': 'must_change_password' in form,
    }, None


@app.route('/admin/users/new', methods=['GET', 'POST'])
@login_required
@roles_required('admin')
def new_user():
    if request.method == 'POST':
        username = _clean(request.form.get('username', ''), 80).lower()
        password = request.form.get('password', '')
        data, err = _parse_user_common(request.form)

        if not err and not data['full_name']:
            err = 'Full name is required.'
        if not err and not re.match(r'^[a-z0-9_]+$', username):
            err = 'Username may contain only lowercase letters, digits and underscores.'
        if not err and data['role'] not in VALID_ROLES:
            err = 'Please select a valid role.'
        if not err:
            pw_errors = _validate_password(password)
            if pw_errors:
                err = f'Password must contain: {", ".join(pw_errors)}.'
        if not err and User.query.filter_by(username=username).first():
            err = 'Username already taken.'
        if not err and data['phone'] and User.query.filter_by(phone=data['phone']).first():
            err = 'Phone number is already registered.'

        if err:
            flash(err, 'danger')
            return render_template('new_user.html')

        u = User(
            username    = username,
            email       = data['raw_email'] or f'{username}@noemail.local',
            phone       = data['phone'] or None,
            full_name   = data['full_name'],
            role        = data['role'],
            designation = data['designation'],
            joined_on   = data['joined_on'],
            must_change_password = data['must_change'],
        )
        u.set_password(password)
        db.session.add(u)
        db.session.flush()   # need u.id for the photo filename

        photo = request.files.get('photo')
        if photo and photo.filename:
            fname = save_profile_photo(photo, u.id)
            if fname:
                u.photo = fname
            else:
                flash('Photo skipped — use a JPG/PNG/WEBP under 2 MB.', 'warning')

        db.session.commit()
        flash(f'User {u.username} created.', 'success')
        return redirect(url_for('manage_users'))

    return render_template('new_user.html')


@app.route('/admin/users/<int:user_id>/edit', methods=['GET', 'POST'])
@login_required
@roles_required('admin')
def edit_user(user_id):
    u = User.query.get_or_404(user_id)
    is_self = (u.id == current_user.id)

    if request.method == 'POST':
        new_pw = request.form.get('password', '')
        data, err = _parse_user_common(request.form)

        # Username is immutable; role/status of your own account are locked.
        new_role   = u.role if is_self else data['role'] if data else u.role
        new_active = u.is_active if is_self else ('is_active' in request.form)

        if not err and not data['full_name']:
            err = 'Full name is required.'
        if not err and new_role not in VALID_ROLES:
            err = 'Please select a valid role.'
        if not err and data['phone'] and User.query.filter(
                User.phone == data['phone'], User.id != user_id).first():
            err = 'Phone number is already registered.'
        if not err and data['raw_email'] and User.query.filter(
                db.func.lower(User.email) == data['raw_email'],
                User.id != user_id,
                ~User.email.like('%@noemail.local')).first():
            err = 'Email address is already registered.'
        if not err and new_pw:
            pw_errors = _validate_password(new_pw)
            if pw_errors:
                err = f'Password must contain: {", ".join(pw_errors)}.'

        # Never leave the system without an active admin
        if not err and u.role == 'admin' and (new_role != 'admin' or not new_active):
            other_admins = User.query.filter(
                User.role == 'admin', User.is_active == True,
                User.is_deleted == False, User.id != u.id).count()
            if other_admins == 0:
                err = 'This is the only active admin — assign another admin first.'

        if err:
            flash(err, 'danger')
            return render_template('edit_user.html', user=u)

        u.full_name   = data['full_name']
        u.email       = data['raw_email'] or f'{u.username}@noemail.local'
        u.phone       = data['phone'] or None
        u.designation = data['designation']
        u.joined_on   = data['joined_on']

        if not is_self:
            role_changed = (u.role != new_role)
            u.role = new_role
            u.is_active = new_active
            u.status = 'active' if new_active else 'inactive'
            if role_changed:
                create_notification(u.id, None,
                    f'Your role was changed to {new_role} by {current_user.full_name}.', 'info')

        if new_pw:
            u.set_password(new_pw)
            u.reset_login_attempts()
        u.must_change_password = data['must_change'] or bool(new_pw and data['must_change'])

        if request.form.get('remove_photo') and u.photo:
            _delete_profile_photo(u.photo)
            u.photo = None
        photo = request.files.get('photo')
        if photo and photo.filename:
            fname = save_profile_photo(photo, u.id)
            if fname:
                _delete_profile_photo(u.photo)
                u.photo = fname
            else:
                flash('Photo skipped — use a JPG/PNG/WEBP under 2 MB.', 'warning')

        db.session.commit()
        flash(f'User {u.username} updated.', 'success')
        return redirect(url_for('manage_users'))

    return render_template('edit_user.html', user=u)

@app.route('/admin/users/<int:user_id>/delete', methods=['POST'])
@login_required
@roles_required('admin')
def delete_user(user_id):
    u = User.query.get_or_404(user_id)
    if u.id == current_user.id:
        flash('You cannot delete your own account.', 'danger')
        return redirect(url_for('manage_users'))
    u.is_deleted = True
    u.is_active  = False
    u.status     = 'inactive'
    db.session.commit()
    # log_admin_action('DELETE_USER', target=u.username)
    flash(f'User {u.username} deleted. You can restore them from the Deleted Users section.', 'success')
    return redirect(url_for('manage_users'))

@app.route('/admin/users/<int:user_id>/status', methods=['POST'])
@login_required
@roles_required('admin')
def change_user_status(user_id):
    u = User.query.get_or_404(user_id)
    if u.id == current_user.id:
        flash('You cannot change your own status.', 'danger')
        return redirect(url_for('manage_users'))
    if u.is_deleted:
        flash('Cannot change status of a deleted user. Restore them first.', 'danger')
        return redirect(url_for('manage_users'))
    new_status = request.form.get('status')
    if new_status not in ('active', 'inactive'):
        flash('Invalid status.', 'danger')
        return redirect(url_for('manage_users'))
    u.status    = new_status
    u.is_active = (new_status == 'active')
    db.session.commit()
    # log_admin_action('USER_STATUS', target=u.username, detail=new_status)
    flash(f'{u.username} marked as {new_status}.', 'success')
    return redirect(url_for('manage_users'))


@app.route('/admin/analytics')
@login_required
@roles_required('admin', 'director')
def admin_analytics():
    from collections import defaultdict, Counter

    today       = date.today()
    month_start = today.replace(day=1)
    all_projs   = Project.query.all()
    live_projs  = [p for p in all_projs if p.status != 'Cancelled']
    all_pays    = Payment.query.all()

    # ── Trend series ────────────────────────────────────────────────────────
    def _monthly_iter(n):
        result = []
        for i in range(n - 1, -1, -1):
            ref = today.replace(day=1)
            for _ in range(i):
                ref = (ref - timedelta(days=1)).replace(day=1)
            result.append(ref)
        return result

    monthly_refs = _monthly_iter(12)

    weekly_projects, weekly_payments = defaultdict(int), defaultdict(float)

    for i in range(7, -1, -1):
        ws, we = today - timedelta(weeks=i), today - timedelta(weeks=i - 1)
        label = ws.strftime('%d %b')

        weekly_projects[label] = sum(
            1 for p in all_projs
            if ws <= p.created_at.date() < we
        )

        # Ignore payments without a project and payments belonging
        # to Cancelled / OnHold projects.
        weekly_payments[label] = sum(
            float(p.amount or 0)
            for p in all_pays
            if p.project is not None
            and p.project.status not in ['Cancelled', 'OnHold']
            and ws <= p.payment_date < we
        )

    monthly_projects = {
        r.strftime('%b %Y'): sum(
            1 for p in all_projs
            if p.created_at.year == r.year
            and p.created_at.month == r.month
        )
        for r in monthly_refs
    }

    monthly_payments = {
        r.strftime('%b %Y'): sum(
            float(p.amount or 0)
            for p in all_pays
            if p.project is not None
            and p.project.status not in ['Cancelled', 'OnHold']
            and p.payment_date.year == r.year
            and p.payment_date.month == r.month
        )
        for r in monthly_refs
    }

    yearly_projects, yearly_payments = defaultdict(int), defaultdict(float)

    for i in range(4, -1, -1):
        yr = today.year - i

        yearly_projects[str(yr)] = sum(
            1 for p in all_projs
            if p.created_at.year == yr
        )

        yearly_payments[str(yr)] = sum(
            float(p.amount or 0)
            for p in all_pays
            if p.project is not None
            and p.project.status not in ['Cancelled', 'OnHold']
            and p.payment_date.year == yr
        )

    status_counts = Counter(p.status for p in all_projs)
    type_counts   = Counter(p.project_type for p in all_projs)

    # ── LIVE coordinator ranking — recomputed fresh on every page load ──────
    coordinators = User.query.filter(
        User.role.in_(['coordinator', 'director']),
        User.is_active == True
    ).order_by(User.full_name).all()

    coord_ranking = []

    for c in coordinators:
        mine = [
            p for p in live_projs
            if p.coordinator_id == c.id
        ]

        this_month = [
            p for p in mine
            if p.created_at.date() >= month_start
        ]

        active_now = [
            p for p in mine
            if p.status in ('InProgress', 'Delayed', 'Lead', 'Created')
        ]

        closed_m = [
            p for p in this_month
            if p.status == 'Closed'
        ]

        collected_m = sum(
            float(pay.amount or 0)
            for p in mine
            for pay in p.payments
            if pay.payment_date >= month_start
        )

        coord_ranking.append({
            'name':        c.full_name,
            'new_month':   len(this_month),
            'live_active': len(active_now),
            'closed_m':    len(closed_m),
            'delayed':     sum(
                1 for p in mine
                if p.status == 'Delayed'
            ),
            'collected_m': collected_m,
            'total':       len(mine),
        })

    coord_ranking.sort(
        key=lambda r: (r['live_active'], r['new_month']),
        reverse=True
    )

    coord_ranking = coord_ranking[:10]

    for i, r in enumerate(coord_ranking, 1):
        r['rank'] = i

    # ── Documents-staff activity ranking — logged updates, last 30 days ────
    activity_cutoff = datetime.utcnow() - timedelta(days=30)

    doc_staff_all = User.query.filter(
        User.role.in_(list(DOC_STAFF_ROLES) + ['office']),
        User.is_active == True
    ).order_by(User.full_name).all()

    staff_ids = [u.id for u in doc_staff_all]

    log_counts = dict(
        db.session.query(
            ProjectLog.done_by,
            func.count(ProjectLog.id)
        )
        .filter(
            ProjectLog.created_at >= activity_cutoff,
            ProjectLog.done_by.in_(staff_ids)
        )
        .group_by(ProjectLog.done_by)
        .all()
    ) if staff_ids else {}

    doc_activity = []

    for u in doc_staff_all:
        assigned = [
            p for p in live_projs
            if p.doc_staff_id == u.id
        ]

        updates = log_counts.get(u.id, 0)

        if not assigned and not updates:
            continue

        total_docs = sum(
            len(
                get_expected_docs(
                    p.project_type,
                    p.project_subtype,
                    p.loan_subtype
                )
            )
            for p in assigned
        )

        done_docs = sum(
            get_doc_completion(p)[0]
            for p in assigned
        )

        doc_activity.append({
            'name': u.full_name,
            'updates_30d': updates,
            'active_docs': len(assigned),
            'per_project': (
                round(updates / len(assigned), 1)
                if assigned else 0.0
            ),
            'doc_pct': (
                int(done_docs / total_docs * 100)
                if total_docs > 0 else 0
            ),
        })

    doc_activity.sort(
        key=lambda r: r['updates_30d'],
        reverse=True
    )

    for i, r in enumerate(doc_activity, 1):
        r['rank'] = i

    # ── Onsite work analytics ────────────────────────────────────────────────
    onsite_projs = [
        p for p in live_projs
        if p.work_category != 'Outside'
    ]

    PHASE_ORDER = [
        'NotStarted',
        'InProgress',
        'Completed'
    ]

    def _phase_status(p, attr):
        op = p.onsite_progress
        return getattr(op, attr) if op else 'NotStarted'

    struct_counts = {
        k: sum(
            1 for p in onsite_projs
            if _phase_status(p, 'structure_work_status') == k
        )
        for k in PHASE_ORDER
    }

    install_counts = {
        k: sum(
            1 for p in onsite_projs
            if _phase_status(p, 'installation_status') == k
        )
        for k in PHASE_ORDER
    }

    elec_counts = {
        k: sum(
            1 for p in onsite_projs
            if _phase_status(p, 'electrical_status') == k
        )
        for k in PHASE_ORDER
    }

    def _avg_days(attr_start, attr_end):
        spans = []

        for p in onsite_projs:
            op = p.onsite_progress

            if not op:
                continue

            s = getattr(op, attr_start)
            e = getattr(op, attr_end)

            if s and e and e >= s:
                spans.append((e - s).days)

        return (
            round(sum(spans) / len(spans), 1)
            if spans else 0
        )

    avg_days = {
        'structure': _avg_days(
            'structure_start_date',
            'structure_end_date'
        ),
        'installation': _avg_days(
            'installation_start_date',
            'installation_end_date'
        ),
        'electrical': _avg_days(
            'electrical_start_date',
            'electrical_end_date'
        ),
    }

    materials_pending = sum(
        1
        for p in onsite_projs
        for m in p.materials
        if m.dispatch_status != 'Delivered'
    )

    materials_delivered = sum(
        1
        for p in onsite_projs
        for m in p.materials
        if m.dispatch_status == 'Delivered'
    )

    projects_onsite_now = sum(
        1
        for p in onsite_projs
        if _phase_status(p, 'structure_work_status') == 'InProgress'
        or _phase_status(p, 'installation_status') == 'InProgress'
        or _phase_status(p, 'electrical_status') == 'InProgress'
    )

    active_stage_projs = [
        p for p in onsite_projs
        if p.status in ('InProgress', 'Delayed')
    ]

    stage_days = defaultdict(list)

    for p in active_stage_projs:
        stage_days[p.stage].append(p.days_in_stage)

    avg_stage = sorted(
        [
            {
                'stage': s,
                'avg_days': round(sum(v) / len(v), 1),
                'count': len(v)
            }
            for s, v in stage_days.items()
            if v
        ],
        key=lambda r: r['avg_days'],
        reverse=True
    )

    workers = Worker.query.filter_by(
        is_active=True
    ).all()

    worker_stats = []

    for w in workers:
        days = sum(
            float(a.days_worked or 0)
            for a in w.assignments
        )

        earned = sum(
            float(jc.final_amount or 0)
            for jc in w.job_cards
            if jc.status in ('Approved', 'Paid')
        )

        active_now = sum(
            1
            for a in w.assignments
            if a.status in ('Assigned', 'Active')
        )

        if days or earned or active_now:
            worker_stats.append({
                'name': w.name,
                'days': days,
                'earned': earned,
                'active_now': active_now
            })

    worker_stats.sort(
        key=lambda r: r['days'],
        reverse=True
    )

    worker_stats = worker_stats[:10]

    onsite_stats = {
        'struct_counts': struct_counts,
        'install_counts': install_counts,
        'elec_counts': elec_counts,
        'avg_days': avg_days,
        'materials_pending': materials_pending,
        'materials_delivered': materials_delivered,
        'projects_onsite_now': projects_onsite_now,
        'total_onsite': len(onsite_projs),
    }

    chart_data = {
        'weekly_labels': list(weekly_projects.keys()),
        'weekly_projects': list(weekly_projects.values()),
        'weekly_payments': list(weekly_payments.values()),

        'monthly_labels': list(monthly_projects.keys()),
        'monthly_projects': list(monthly_projects.values()),
        'monthly_payments': list(monthly_payments.values()),

        'yearly_labels': list(yearly_projects.keys()),
        'yearly_projects': list(yearly_projects.values()),
        'yearly_payments': list(yearly_payments.values()),

        'status_labels': list(status_counts.keys()),
        'status_counts': list(status_counts.values()),

        'type_labels': list(type_counts.keys()),
        'type_counts': list(type_counts.values()),

        'coord_names': [
            r['name'].split()[0]
            for r in coord_ranking
        ],
        'coord_live': [
            r['live_active']
            for r in coord_ranking
        ],
        'coord_new': [
            r['new_month']
            for r in coord_ranking
        ],
        'coord_closed_m': [
            r['closed_m']
            for r in coord_ranking
        ],

        'doc_activity_names': [
            r['name'].split()[0]
            for r in doc_activity
        ],
        'doc_activity_updates': [
            r['updates_30d']
            for r in doc_activity
        ],

        'struct_labels': PHASE_ORDER,
        'struct_counts': [
            struct_counts[k]
            for k in PHASE_ORDER
        ],

        'install_labels': PHASE_ORDER,
        'install_counts': [
            install_counts[k]
            for k in PHASE_ORDER
        ],

        'elec_labels': PHASE_ORDER,
        'elec_counts': [
            elec_counts[k]
            for k in PHASE_ORDER
        ],

        'avg_stage_labels': [
            r['stage']
            for r in avg_stage
        ],
        'avg_stage_days': [
            r['avg_days']
            for r in avg_stage
        ],

        'worker_names': [
            r['name']
            for r in worker_stats
        ],
        'worker_days': [
            r['days']
            for r in worker_stats
        ],
        'worker_earned': [
            r['earned']
            for r in worker_stats
        ],

        'materials_delivered': onsite_stats[
            'materials_delivered'
        ],
        'materials_pending': onsite_stats[
            'materials_pending'
        ],
    }

    # ── Financial totals ────────────────────────────────────────────────────
    # Payments without a linked project are ignored.
    # Cancelled / OnHold projects are excluded.
    total_collected = sum(
        float(p.amount or 0)
        for p in all_pays
        if p.project is not None
        and p.project.status not in ['Cancelled', 'OnHold']
    )

    total_value = sum(
        float(p.total_amount or 0)
        for p in all_projs
        if p.status not in ['Cancelled', 'OnHold']
    )

    return render_template(
        'admin_analytics.html',
        total_projects=len(all_projs),
        total_collected=total_collected,
        total_value=total_value,
        total_pending=total_value - total_collected,
        chart_data=chart_data,
        coord_ranking=coord_ranking,
        doc_activity=doc_activity,
        onsite_stats=onsite_stats,
        avg_stage=avg_stage,
        worker_stats=worker_stats,
        month_label=today.strftime('%B %Y')
    )

# ─────────────────────────────────────────────────────────────────────────────
# API — JSON ENDPOINTS
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/api/projects')
@login_required
def api_projects():
    projects_list = Project.query.join(Customer).all()
    show = _can_see_amounts()
    rows = []
    for p in projects_list:
        d = {'id': p.id, 'code': p.project_code, 'customer': p.customer.name,
             'status': p.status, 'stage': p.stage,
             'kw': float(p.inverter_capacity_kw), 'type': p.project_type,
             'days_open': p.days_open}
        if show:
            d.update(collected=float(p.collected_amount or 0),
                     total=float(p.total_amount or 0), payment_pct=p.payment_pct)
        rows.append(d)
    return jsonify(rows)


@app.route('/api/dashboard_stats')
@login_required
def api_dashboard_stats():
    stats = {
        'total':     Project.query.count(),
        'inprog':    Project.query.filter_by(status='InProgress').count(),
        'completed': Project.query.filter(Project.status.in_(['Completed', 'Closed'])).count(),
        'delayed':   Project.query.filter_by(status='Delayed').count(),
    }
    if not _can_see_amounts():
        return jsonify(stats)

    money_projects = (Project.query
        .filter(Project.status.notin_(['Cancelled', 'OnHold']))
        .options(joinedload(Project.subsidy),
                 selectinload(Project.expenses),
                 selectinload(Project.waivers),
                 selectinload(Project.payments),
                 selectinload(Project.payment_excesses),
                 selectinload(Project.adjustments_in))
        .all())
    stats['collected'] = sum(p.effective_collected for p in money_projects)
    return jsonify(stats)
 


@app.route('/api/notifications')
@login_required
@limiter.limit('60 per minute')
def api_notifications():
    notifs = Notification.query.options(
        joinedload(Notification.project),
        noload(Notification.user),
    ).filter_by(user_id=current_user.id).order_by(
        Notification.created_at.desc()).limit(20).all()
    notifs = _hide_amount_notifs(notifs)
    return jsonify([{
        'id': n.id, 'message': n.message, 'type': n.notif_type,
        'project_id': n.project_id, 'code': n.project.project_code if n.project else '',
        'created_at': n.created_at.strftime('%d %b %H:%M'),
        'is_read': n.is_read,
        'action_url': n.action_url or (f'/projects/{n.project_id}' if n.project_id else '/dashboard'),
    } for n in notifs])


@app.route('/api/notifications/read/<int:nid>', methods=['POST'])
@login_required
@csrf.exempt
def mark_notification_read(nid):
    n = Notification.query.get_or_404(nid)
    if n.user_id != current_user.id:
        return jsonify({'error': 'forbidden'}), 403
    n.is_read = True
    db.session.commit()
    return jsonify({'ok': True})


@app.route('/api/notifications/read_all', methods=['POST'])
@login_required
@csrf.exempt
def mark_all_read():
    Notification.query.filter_by(user_id=current_user.id, is_read=False).update({'is_read': True})
    db.session.commit()
    return jsonify({'ok': True})


# ─────────────────────────────────────────────────────────────────────────────
# TEMPLATE FILTERS
# ─────────────────────────────────────────────────────────────────────────────
@app.context_processor
def inject_file_helpers():
    return dict(file_exists=lambda p: bool(p) and os.path.isfile(p))
@app.template_filter('inr')
def inr_filter(value):
    try:
        return f'₹{float(value):,.0f}'
    except Exception:
        return '₹0'


@app.template_filter('date_fmt')
def date_fmt(value):
    if not value:
        return '—'
    if isinstance(value, (datetime, date)):
        return value.strftime('%d/%m/%Y')
    return str(value)

@app.template_filter('wa_link')
def wa_link_filter(phone, message):
    """Build a wa.me deep link from a raw phone number + message text."""
    digits = re.sub(r'\D', '', phone or '')
    if len(digits) == 10:
        digits = '91' + digits
    elif len(digits) == 11 and digits.startswith('0'):
        digits = '91' + digits[1:]
    if not digits:
        return '#'
    return f'https://wa.me/{digits}?text={quote_plus(message)}'


def _wa_money(v):
    try:
        return f'₹{float(v or 0):,.0f}'
    except Exception:
        return '₹0'

def _apply_pre_service_logs(project):
    logs = (PreServiceLog.query
            .filter_by(project_id=project.id, applied_record_id=None)
            .order_by(PreServiceLog.service_date, PreServiceLog.id).all())
    if not logs:
        return
    free = (ServiceRecord.query
            .filter(ServiceRecord.project_id == project.id,
                    ServiceRecord.status.notin_(['Completed', 'Skipped']))
            .order_by(ServiceRecord.visit_number).all())

    last = None
    for log, rec in zip(logs, free):          # oldest log -> visit 1, next -> visit 2 ...
        rec.status         = 'Completed'
        rec.completed_date = log.service_date
        rec.conducted_by   = log.recorded_by
        rec.panel_cleaning = log.panel_cleaning
        rec.notes          = ((log.notes or '') + ' [Done before payment closure]').strip()
        log.applied_record_id = rec.id
        log_action(project.id,
            f'Pre-payment service ({log.service_date}) applied to visit #{rec.visit_number}',
            new_val='Completed')
        last = rec

    if last:
        db.session.flush()
        # shift the remaining visits to a fresh 6-month cadence from the last real service
        _reschedule_future_visits(last, last.completed_date)
def _wa_payment_message(proj, kind='confirmation'):
    customer = proj.customer
    lines = ['*Payment Details – Power On Plus Solar Solutions*']
    lines.append(f'MNRE No: {proj.project_code}')
    lines.append(customer.name)
    if customer.place:
        lines.append(customer.place)
    lines.append('')
    lines.append('Dear Customer,')
    lines.append('Greetings from Power On Plus Solar Solutions. We hope you are doing well.')
    lines.append('Please find below the payment details for the ongoing work:')
    lines.append('')
    lines.append(f'Work Amount : {_wa_money(proj.total_amount)}/-')

    # ── Charges ────────────────────────────────────────────────────────────
    # Company-paid charges are added to the total (same as proj.total_receivable).
    # Customer-paid charges are listed for information only and NOT added.
    expense_labels = {
        'CD Payment': 'CD Payment',
        'Meter':      'Meter Charge',
        'Load':       'Load Charge',
        'Additional': 'Additional Charge',
    }
    company_charges = [e for e in proj.expenses
                       if e.paid_by == 'Company' and float(e.amount or 0) > 0]
    customer_charges = [e for e in proj.expenses
                        if e.paid_by == 'Customer' and float(e.amount or 0) > 0]

    for exp in company_charges:
        label = expense_labels.get(exp.expense_type, exp.expense_type)
        tag = ' ✓ Recovered' if exp.recovered else ''
        lines.append(f'{label} : {_wa_money(exp.amount)}/-{tag}')

    if company_charges:
        lines.append(f'Total Amount : {_wa_money(proj.total_receivable)}/-')

    if customer_charges:
        lines.append('')
        lines.append('Paid by you directly (not included in total):')
        for exp in customer_charges:
            label = expense_labels.get(exp.expense_type, exp.expense_type)
            lines.append(f'{label} : {_wa_money(exp.amount)}/-')
        lines.append('')

    recovered_total = proj.recovered_expense_total

    if proj.project_type == 'Loan':
        instalments = proj.bank_instalments
        if 'First' in instalments:
            lines.append(f"Loan first amount credited: {_wa_money(instalments['First'].amount)}/-")
        if 'Second' in instalments:
            lines.append(f"Loan 2nd amount credited: {_wa_money(instalments['Second'].amount)}/-")
        customer_total = sum(float(p.amount) for p in proj.payments
                             if p.payment_source == 'Customer') + recovered_total
        if customer_total > 0:
            lines.append(f'Amount paid by you: {_wa_money(customer_total)}/-')
    else:
        collected = float(proj.collected_amount or 0) + recovered_total
        if collected > 0:
            lines.append(f'Amount received so far: {_wa_money(collected)}/-')

    if kind == 'final':
        if proj.total_waived > 0.01:
            lines.append(f'Discount / written off: {_wa_money(proj.total_waived)}/-')
        lines.append('')
        lines.append('We are happy to inform you that the full amount has now been received. '
                      'Your project is fully paid.')
    else:
        lines.append(f'Balance payable: {_wa_money(proj.pending_amount)}/-')
        lines.append('')
        if kind == 'reminder':
            lines.append('Kindly clear the pending balance at your earliest convenience.')
        else:
            lines.append('Kindly review the above details and proceed with the pending payments '
                          'as per the schedule.')
        lines.append('Please feel free to contact us if you require any clarification.')
        lines.append('')
        lines.append('You may pay via bank transfer or GPay:')
        lines.append('Bank Name : BANK OF BARODA')
        lines.append('Branch: Vavanoor')
        lines.append('A/c No. : 82880200001384')
        lines.append('IFSC Code: BARB0VJVAVA')
        lines.append('A/c. Name: POWER ON PLUS SOLAR INVERTER AND BATTERY')
        lines.append('')
        lines.append('GPay number: 6282124199 (Salim Mattaya)')

    lines.append('')
    lines.append('Thank you for your cooperation.')
    lines.append('')
    lines.append('Best regards,')
    lines.append('Power On Plus Solar Solutions')

    return '\n'.join(lines)

# ─────────────────────────────────────────────────────────────────────────────
# EXCEL REPORT GENERATION  (unchanged from original — omitted for brevity)
# ─────────────────────────────────────────────────────────────────────────────

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

C_HEADER_BG = '1A3C5E'; C_HEADER_FG = 'FFFFFF'
C_SUBHDR_BG = '2E6DA4'; C_SUBHDR_FG = 'FFFFFF'
C_ACCENT_BG = 'D6E4F0'; C_ALT_BG    = 'F2F7FB'
C_TOTAL_BG  = 'FFF3CD'; C_TOTAL_FG  = '856404'
C_BORDER    = 'BFCBD6'
C_GREEN_BG  = 'D4EDDA'; C_GREEN_FG  = '155724'
C_RED_BG    = 'F8D7DA'; C_RED_FG    = '721C24'
C_AMBER_BG  = 'FFF3CD'; C_AMBER_FG  = '856404'
STATUS_COLORS = {
    'Completed': (C_GREEN_BG, C_GREEN_FG), 'Closed': (C_GREEN_BG, C_GREEN_FG),
    'InProgress': ('D1ECF1', '0C5460'),    'Delayed': (C_RED_BG,  C_RED_FG),
    'OnHold': (C_AMBER_BG, C_AMBER_FG),   'Cancelled': ('E2E3E5', '383D41'),
    'Lead': ('E2E3E5', '383D41'),
}

def _fill(h): return PatternFill('solid', start_color=h, fgColor=h)
def _font(bold=False, color='000000', size=10, italic=False):
    return Font(name='Arial', bold=bold, color=color, size=size, italic=italic)
def _border():
    s = Side(style='thin', color=C_BORDER)
    return Border(left=s, right=s, top=s, bottom=s)
def _center(): return Alignment(horizontal='center', vertical='center', wrap_text=True)
def _left():   return Alignment(horizontal='left',   vertical='center', wrap_text=True)
def _right():  return Alignment(horizontal='right',  vertical='center')
def _inr(v):
    try: return float(v or 0)
    except: return 0.0

def _style_header_cell(cell, text, bg=C_HEADER_BG, fg=C_HEADER_FG, size=10, center=True):
    cell.value = text; cell.font = _font(bold=True, color=fg, size=size)
    cell.fill  = _fill(bg); cell.border = _border()
    cell.alignment = _center() if center else _left()

def _style_data_cell(cell, value, bg='FFFFFF', fg='000000', bold=False,
                     align='left', number_fmt=None):
    cell.value = value; cell.font = _font(bold=bold, color=fg)
    cell.fill  = _fill(bg); cell.border = _border()
    cell.alignment = _center() if align == 'center' else (_right() if align == 'right' else _left())
    if number_fmt: cell.number_format = number_fmt

def _page_setup(ws):
    ws.sheet_view.showGridLines = False
    ws.page_setup.orientation   = 'landscape'
    ws.page_setup.paperSize     = ws.PAPERSIZE_A4
    ws.page_setup.fitToPage     = True
    ws.page_setup.fitToWidth    = 1
    ws.page_setup.fitToHeight   = 0
    ws.print_options.horizontalCentered = True


def build_coordinator_monthly_report(coordinator, all_projects, year, month, output_dir='/tmp'):
    month_name  = calendar.month_name[month]
    month_start = date(year, month, 1)
    month_end   = date(year, month, calendar.monthrange(year, month)[1])
    month_projects     = [p for p in all_projects
                           if month_start <= p.created_at.date() <= month_end
                           and p.status not in ('Cancelled',)]
    created_this_month = [p for p in all_projects if p.created_at.year == year and p.created_at.month == month]
    wb = Workbook()
    ws = wb.active; ws.title = 'Summary'; _page_setup(ws); ws.freeze_panes = 'A6'

    for row_h, (r, h) in enumerate([(28,'Power On Plus Solar Solutions'),(22,f'Monthly Work Report — {month_name} {year}'),(18,f'Coordinator: {coordinator.full_name}'),(8,'')], 1):
        ws.merge_cells(f'A{row_h}:H{row_h}')
        c = ws[f'A{row_h}']; c.value = h if h else None
        if row_h == 1:   c.font = _font(bold=True, color=C_HEADER_FG, size=14); c.fill = _fill(C_HEADER_BG)
        elif row_h == 2: c.font = _font(bold=True, color=C_HEADER_FG, size=11); c.fill = _fill(C_SUBHDR_BG)
        elif row_h == 3: c.font = _font(italic=True, color='333333');            c.fill = _fill(C_ALT_BG)
        if row_h < 4: c.alignment = _center()
        ws.row_dimensions[row_h].height = row_h

    ws.row_dimensions[1].height = 28; ws.row_dimensions[2].height = 22
    ws.row_dimensions[3].height = 18; ws.row_dimensions[4].height = 8
    ws.row_dimensions[5].height = 20

    for col, h in enumerate(['New This Month','Active Projects','Completed','Delayed',
                              'Total Value (₹)','Collected (₹)','Pending (₹)','Collection %'], 1):
        _style_header_cell(ws.cell(5, col), h, bg=C_SUBHDR_BG)

    active    = [p for p in month_projects if p.status in ('InProgress','Delayed','Lead','OnHold')]
    completed = [p for p in month_projects if p.status in ('Completed','Closed')]
    delayed   = [p for p in month_projects if p.status == 'Delayed']
    total_val = sum(_inr(p.total_amount) for p in month_projects)
    collected = sum(_inr(p.collected_amount) for p in month_projects)
    pending   = sum(p.pending_amount for p in month_projects)
    pct       = (collected / total_val * 100) if total_val else 0

    ws.row_dimensions[6].height = 20
    for col, (val, fmt) in enumerate(zip(
        [len(created_this_month), len(active), len(completed), len(delayed),
         total_val, collected, pending, pct / 100],
        [None,None,None,None,'₹#,##0','₹#,##0','₹#,##0','0.0%']), 1):
        _style_data_cell(ws.cell(6, col), val, align='center', bold=True, number_fmt=fmt)

    ws.row_dimensions[7].height = 8; ws.row_dimensions[8].height = 20
    for col, h in enumerate(['MNRE No.','Customer','Phone','Place','Sub Co','Type','Subtype','Status',
                              'Contract (₹)','Collected (₹)','Pending (₹)','Doc Staff','Created'], 1):
        _style_header_cell(ws.cell(8, col), h)

    row = 9
    for i, p in enumerate(sorted(month_projects, key=lambda x: x.created_at, reverse=True)):
        bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        s_bg, s_fg = STATUS_COLORS.get(p.status, ('FFFFFF','000000'))
        pend_val = p.pending_amount
        ws.row_dimensions[row].height = 18
        for col, (val, fmt, aln) in enumerate(zip(
            [p.project_code, p.customer.name, p.customer.phone or '—', p.customer.place or '—', p.customer.sub_co or '—',
             p.project_type, p.project_subtype or '—',
              p.status, _inr(p.total_amount), _inr(p.collected_amount), pend_val,
             p.doc_staff.full_name if p.doc_staff else '—', p.created_at.strftime('%d %b %Y')],
            [None,None,None,None,None,None,None,None,'₹#,##0','₹#,##0','₹#,##0',None,None],
            ['center','left','center','center','center','center','center','center','right','right','right','left','center']), 1):
            cell = ws.cell(row, col)
            _style_data_cell(cell, val, bg=s_bg if col==8 else bg, fg=s_fg if col==8 else '000000',
                             align=aln, number_fmt=fmt)
        row += 1

    ws.row_dimensions[row].height = 20
    for col, (val, fmt, aln) in enumerate(zip(
    ['TOTAL', f'{len(month_projects)} projects','','','','','','',total_val,collected,pending,'',''],
    [None,None,None,None,None,None,None,None,'₹#,##0','₹#,##0','₹#,##0',None,None],
    ['center','left','','','','','','','right','right','right','','']), 1):
        cell = ws.cell(row, col)
        if val == '': cell.fill = _fill(C_TOTAL_BG); cell.border = _border(); continue
        _style_data_cell(cell, val, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align=aln or 'center', number_fmt=fmt)

    for i, w in enumerate([12,24,14,8,12,10,16,12,14,14,14,18,13], 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    ws2 = wb.create_sheet('New This Month'); _page_setup(ws2)
    _build_project_sheet(ws2, created_this_month, f'New Projects — {month_name} {year}', coordinator.full_name)
    ws3 = wb.create_sheet('By Stage'); _page_setup(ws3)
    _build_stage_sheet(ws3, month_projects, month_name, year, coordinator.full_name)
    ws4 = wb.create_sheet('Payments'); _page_setup(ws4)
    _build_payments_sheet(ws4, month_projects, month_name, year, coordinator.full_name, month_start, month_end)

    fname = f'Report_{coordinator.username}_{year}_{month:02d}.xlsx'.replace(' ', '_')
    path  = os.path.join(output_dir, fname)
    wb.save(path)
    return path

def _build_project_sheet(ws, projects, title, coord_name):
    ws.merge_cells('A1:L1'); c = ws['A1']; c.value = title
    c.font = _font(bold=True, color=C_HEADER_FG, size=12); c.fill = _fill(C_HEADER_BG); c.alignment = _center()
    ws.merge_cells('A2:L2'); c = ws['A2']; c.value = f'Coordinator: {coord_name}'
    c.font = _font(italic=True, color='444444'); c.fill = _fill(C_ALT_BG); c.alignment = _center()
    ws.row_dimensions[3].height = 8
    for col, h in enumerate(['MNRE No.','Customer','Phone','Place','Sub Co','Type','Subtype','Status',
                              'Contract (₹)','Collected (₹)','Pending (₹)','Doc Staff'], 1):
        _style_header_cell(ws.cell(4, col), h)
    for i, p in enumerate(projects):
        row = i + 5; bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        s_bg, s_fg = STATUS_COLORS.get(p.status, ('FFFFFF','000000'))
        pend = p.pending_amount
        for col, (val, fmt, aln) in enumerate(zip(
    [p.project_code, p.customer.name, p.customer.phone or '—', p.customer.place or '—', p.customer.sub_co or '—',
     p.project_type, p.project_subtype or '—',
     p.status, _inr(p.total_amount), _inr(p.collected_amount), pend,
     p.doc_staff.full_name if p.doc_staff else '—'],
    [None,None,None,None,None,None,None,None,'₹#,##0','₹#,##0','₹#,##0',None],
    ['center','left','center','center','center','center','center','center','right','right','right','left']), 1):
            _style_data_cell(ws.cell(row, col), val,
                bg=s_bg if col==8 else bg, fg=s_fg if col==8 else '000000', align=aln, number_fmt=fmt)
        ws.row_dimensions[row].height = 17
    for i, w in enumerate([12,24,14,8,12,10,16,12,14,14,14,18], 1):
        ws.column_dimensions[get_column_letter(i)].width = w

def _build_stage_sheet(ws, projects, month_name, year, coord_name):
    stages = ['Lead','Site Visit','Documentation','Onsite Work','Connection','Subsidy','Payment']
    ws.merge_cells('A1:D1'); c = ws['A1']; c.value = f'Stage Breakdown — {month_name} {year}'
    c.font = _font(bold=True, color=C_HEADER_FG, size=12); c.fill = _fill(C_HEADER_BG); c.alignment = _center()
    ws.merge_cells('A2:D2'); c = ws['A2']; c.value = f'Coordinator: {coord_name}'
    c.font = _font(italic=True, color='444444'); c.fill = _fill(C_ALT_BG); c.alignment = _center()
    ws.row_dimensions[3].height = 8
    for col, h in enumerate(['Stage','Count','Total Value (₹)','Collected (₹)'], 1):
        _style_header_cell(ws.cell(4, col), h)
    row = 5
    for i, stage in enumerate(stages):
        sp = [p for p in projects if p.stage == stage]
        bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        for col, (val, fmt, aln) in enumerate(zip(
            [stage, len(sp), sum(_inr(p.total_amount) for p in sp), sum(_inr(p.collected_amount) for p in sp)],
            [None,None,'₹#,##0','₹#,##0'], ['left','center','right','right']), 1):
            _style_data_cell(ws.cell(row, col), val, bg=bg, align=aln, number_fmt=fmt)
        ws.row_dimensions[row].height = 17; row += 1
    for col, (val, fmt, aln) in enumerate(zip(
        ['TOTAL', len(projects), sum(_inr(p.total_amount) for p in projects), sum(_inr(p.collected_amount) for p in projects)],
        [None,None,'₹#,##0','₹#,##0'], ['center','center','right','right']), 1):
        _style_data_cell(ws.cell(row, col), val, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align=aln, number_fmt=fmt)
    ws.row_dimensions[row].height = 20
    ws.column_dimensions['A'].width = 20; ws.column_dimensions['B'].width = 10
    ws.column_dimensions['C'].width = 18; ws.column_dimensions['D'].width = 18


def _build_payments_sheet(ws, projects, month_name, year, coord_name, month_start, month_end):
    ws.merge_cells('A1:G1'); c = ws['A1']; c.value = f'Payments — {month_name} {year}'
    c.font = _font(bold=True, color=C_HEADER_FG, size=12); c.fill = _fill(C_HEADER_BG); c.alignment = _center()
    ws.merge_cells('A2:G2'); c = ws['A2']; c.value = f'Coordinator: {coord_name}'
    c.font = _font(italic=True, color='444444'); c.fill = _fill(C_ALT_BG); c.alignment = _center()
    ws.row_dimensions[3].height = 8
    for col, h in enumerate(['MNRE No.','Customer','Date','Amount (₹)','Type','Source','Reference'], 1):
        _style_header_cell(ws.cell(4, col), h)
    all_pays = sorted(
        [(p, pay) for p in projects for pay in p.payments if month_start <= pay.payment_date <= month_end],
        key=lambda x: x[1].payment_date, reverse=True)
    for i, (p, pay) in enumerate(all_pays):
        row = i + 5; bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        for col, (val, fmt, aln) in enumerate(zip(
            [p.project_code, p.customer.name, pay.payment_date.strftime('%d %b %Y'),
             _inr(pay.amount), pay.payment_type, pay.payment_source, pay.reference_no or '—'],
            [None,None,None,'₹#,##0',None,None,None],
            ['center','left','center','right','center','center','center']), 1):
            _style_data_cell(ws.cell(row, col), val, bg=bg, align=aln, number_fmt=fmt)
        ws.row_dimensions[row].height = 17
    if all_pays:
        tr = len(all_pays) + 5; total_amt = sum(_inr(pay.amount) for _, pay in all_pays)
        for col in range(1, 8):
            cell = ws.cell(tr, col)
            if col == 1:   _style_data_cell(cell, 'TOTAL', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
            elif col == 2: _style_data_cell(cell, f'{len(all_pays)} payments', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True)
            elif col == 4: _style_data_cell(cell, total_amt, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='right', number_fmt='₹#,##0')
            else:          cell.fill = _fill(C_TOTAL_BG); cell.border = _border()
        ws.row_dimensions[tr].height = 20
    for i, w in enumerate([12,24,14,16,12,12,18], 1):
        ws.column_dimensions[get_column_letter(i)].width = w


def build_docstaff_monthly_report(staff, all_projects, year, month, output_dir='/tmp'):
    month_name  = calendar.month_name[month]
    month_start = date(year, month, 1)
    month_end   = date(year, month, calendar.monthrange(year, month)[1])
    month_projects     = [p for p in all_projects
                           if month_start <= p.created_at.date() <= month_end
                           and p.status not in ('Cancelled',)]
    created_this_month = [p for p in all_projects if p.created_at.year == year and p.created_at.month == month]
    wb = Workbook(); ws = wb.active; ws.title = 'Summary'; _page_setup(ws); ws.freeze_panes = 'A6'
 
    for r, (txt, bg_c, fg_c, sz) in enumerate([
        ('Power On Plus Solar Solutions', C_HEADER_BG, C_HEADER_FG, 14),
        (f'Documents Staff Monthly Report — {month_name} {year}', C_SUBHDR_BG, C_HEADER_FG, 11),
        (f'Staff: {staff.full_name}', C_ALT_BG, '333333', 10),
        ('', 'FFFFFF', '000000', 10),
    ], 1):
        ws.merge_cells(f'A{r}:H{r}')
        c = ws[f'A{r}']; c.value = txt or None
        c.font = _font(bold=(r<3), color=fg_c, size=sz, italic=(r==3))
        c.fill = _fill(bg_c); c.alignment = _center()
    ws.row_dimensions[1].height = 28; ws.row_dimensions[2].height = 22
    ws.row_dimensions[3].height = 18; ws.row_dimensions[4].height = 8; ws.row_dimensions[5].height = 20
 
    def _doc_done(project, doc_name):
        dm = {d.doc_type: d for d in project.documents}
        return dm.get(doc_name) and dm[doc_name].status in ('Received','Sent','Completed')
 
    completed_p    = [p for p in month_projects if p.status in ('Completed','Closed')]
    inprog_p       = [p for p in month_projects if p.status == 'InProgress']
    delayed_p      = [p for p in month_projects if p.status == 'Delayed']
    feas_done      = sum(1 for p in month_projects if _doc_done(p, 'Feasibility Receipt'))
    cd_done        = sum(1 for p in month_projects if _doc_done(p, 'CD Payment Receipt'))
    conn_done      = sum(1 for p in month_projects if _doc_done(p, 'KSEB Connection'))
    pay_done       = sum(1 for p in month_projects if _doc_done(p, 'Payment Completion'))
    total_work_amt = sum(_inr(p.total_amount) for p in month_projects)
 
    for col, h in enumerate(['Total','New This Month','Completed','In Progress',
                              'Work Amount (₹)','Feasibility','CD Payment','Connection',
                              'Payment Compl.','Delayed'], 1):
        _style_header_cell(ws.cell(5, col), h, bg=C_SUBHDR_BG)
 
    ws.row_dimensions[6].height = 20
    for col, (val, fmt) in enumerate(zip(
        [len(month_projects), len(created_this_month), len(completed_p), len(inprog_p),
         total_work_amt, feas_done, cd_done, conn_done, pay_done, len(delayed_p)],
        [None,None,None,None,'₹#,##0',None,None,None,None,None]), 1):
        _style_data_cell(ws.cell(6, col), val, align='center', bold=True, number_fmt=fmt)
 
    ws.row_dimensions[7].height = 8; ws.row_dimensions[8].height = 20
 
    detail_headers = ['MNRE No.','Customer','Phone','Sub Co','Type','Subtype','Status','Work Amount (₹)',
                       'MNRE','Feasibility','CD Payment','Connection','Payment Compl.',
                       'Coordinator','Created']
    for col, h in enumerate(detail_headers, 1):
        _style_header_cell(ws.cell(8, col), h)
 
    row = 9
    for i, p in enumerate(sorted(month_projects, key=lambda x: x.created_at, reverse=True)):
        bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        s_bg, s_fg = STATUS_COLORS.get(p.status, ('FFFFFF','000000'))
        def _tick(dn): return '✓' if _doc_done(p, dn) else '✗'
        ws.row_dimensions[row].height = 18
        vals   = [p.project_code, p.customer.name, p.customer.phone or '—', p.customer.sub_co or '—', p.project_type, p.project_subtype or '—',
                  p.status, _inr(p.total_amount),
                  _tick('MNRE'), _tick('Feasibility Receipt'), _tick('CD Payment Receipt'),
                  _tick('KSEB Connection'), _tick('Payment Completion'),
                  p.coordinator.full_name if p.coordinator else '—',
                  p.created_at.strftime('%d %b %Y')]
        fmts   = [None,None,None,None,None,None,None,'₹#,##0',None,None,None,None,None,None,None]
        aligns = ['center','left','center','center','center','center','center','right',
                  'center','center','center','center','center','left','center']
        for col, (val, fmt, aln) in enumerate(zip(vals, fmts, aligns), 1):
            cell = ws.cell(row, col)
            tick_cols = (9, 10, 11, 12, 13)   # MNRE, Feasibility, CD Payment, Connection, Payment Compl.
            c_bg = s_bg if col == 7 else (C_GREEN_BG if val == '✓' else C_RED_BG) if col in tick_cols else bg
            c_fg = s_fg if col == 7 else (C_GREEN_FG if val == '✓' else C_RED_FG) if col in tick_cols else '000000'
            _style_data_cell(cell, val, bg=c_bg, fg=c_fg, align=aln, number_fmt=fmt)
        row += 1
 
    mnre_done = sum(1 for p in month_projects if _doc_done(p, 'MNRE'))
    ws.row_dimensions[row].height = 20
    for col in range(1, len(detail_headers) + 1):
        cell = ws.cell(row, col)
        if col == 1:  _style_data_cell(cell, 'TOTAL', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        elif col == 2: _style_data_cell(cell, f'{len(month_projects)} projects', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True)
        elif col == 8: _style_data_cell(cell, total_work_amt, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='right', number_fmt='₹#,##0')
        elif col == 9: _style_data_cell(cell, mnre_done, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        elif col == 10: _style_data_cell(cell, feas_done, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        elif col == 11:_style_data_cell(cell, cd_done,   bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        elif col == 12:_style_data_cell(cell, conn_done, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        elif col == 13:_style_data_cell(cell, pay_done,  bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        else:          cell.fill = _fill(C_TOTAL_BG); cell.border = _border()
 
    col_widths = [12,24,14,12,8,10,12,16,8,10,10,10,10,20,13]
    for i, w in enumerate(col_widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
 
    ws2 = wb.create_sheet('Document Status'); _page_setup(ws2)
    ws2.merge_cells('A1:G1'); c = ws2['A1']; c.value = f'Document Status Detail — {month_name} {year}'
    c.font = _font(bold=True, color=C_HEADER_FG, size=12); c.fill = _fill(C_HEADER_BG); c.alignment = _center()
    ws2.merge_cells('A2:G2'); c = ws2['A2']; c.value = f'Staff: {staff.full_name}'
    c.font = _font(italic=True, color='444444'); c.fill = _fill(C_ALT_BG); c.alignment = _center()
    ws2.row_dimensions[3].height = 8
    for col, h in enumerate(['MNRE No.','Customer','Phone','Document','Status','Received Date','Stage'], 1):
        _style_header_cell(ws2.cell(4, col), h)
    doc_row = 5
    for i, p in enumerate(sorted(month_projects, key=lambda x: x.created_at, reverse=True)):
        expected_docs = get_expected_docs(p.project_type, p.project_subtype, p.loan_subtype)
        doc_map = {d.doc_type: d for d in p.documents}
        bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        for doc_name in expected_docs:
            doc_rec = doc_map.get(doc_name)
            status  = doc_rec.status if doc_rec else 'Pending'
            rec_date = doc_rec.received_date.strftime('%d %b %Y') if doc_rec and doc_rec.received_date else '—'
            d_bg, d_fg = (C_GREEN_BG, C_GREEN_FG) if status in ('Received','Completed','Sent') else (C_RED_BG, C_RED_FG)
            for col, (val, aln) in enumerate(zip(
                [p.project_code, p.customer.name, p.customer.phone or '—', doc_name, status, rec_date, p.stage],
                ['center','left','center','left','center','center','center']), 1):
                _style_data_cell(ws2.cell(doc_row, col), val,
                    bg=d_bg if col==5 else bg, fg=d_fg if col==5 else '000000', align=aln)
            ws2.row_dimensions[doc_row].height = 16; doc_row += 1
    ws2.column_dimensions['A'].width = 12; ws2.column_dimensions['B'].width = 24
    ws2.column_dimensions['C'].width = 14; ws2.column_dimensions['D'].width = 28
    ws2.column_dimensions['E'].width = 12; ws2.column_dimensions['F'].width = 14
    ws2.column_dimensions['G'].width = 16
 
    ws3 = wb.create_sheet('By Stage'); _page_setup(ws3)
    _build_stage_sheet(ws3, month_projects, month_name, year, staff.full_name)
    ws4 = wb.create_sheet('New This Month'); _page_setup(ws4)
    _build_project_sheet(ws4, created_this_month, f'New Projects — {month_name} {year}', staff.full_name)
 
    fname = f'DocsReport_{staff.username}_{year}_{month:02d}.xlsx'.replace(' ', '_')
    path  = os.path.join(output_dir, fname)
    wb.save(path)
    return path
 # ─────────────────────────────────────────────────────────────────────────────
# PAYMENTS-BY-DATE REPORT (Excel + PDF)
# ─────────────────────────────────────────────────────────────────────────────
 
def build_payments_report_excel(entries, pay_date, output_dir='/tmp'):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Payments'
    _page_setup(ws)
    ws.freeze_panes = 'A6'

    subtitle = (f'Payments recorded on {pay_date.strftime("%d %b %Y")}'
                if pay_date else 'All Recorded Payments')
    titles = [
        ('Power On Plus Solar Solutions', C_HEADER_BG, C_HEADER_FG, 14, False, True),
        (subtitle,                        C_SUBHDR_BG, C_HEADER_FG, 11, False, True),
        (f'Generated: {date.today().strftime("%d %b %Y")}', C_ALT_BG, '444444', 10, True, True),
        ('', 'FFFFFF', '000000', 8, False, False),
    ]
    for r, (txt, bg_c, fg_c, sz, italic, center) in enumerate(titles, 1):
        ws.merge_cells(f'A{r}:I{r}')
        c = ws[f'A{r}']
        c.value = txt or None
        c.font  = _font(bold=(not italic and bool(txt)), color=fg_c, size=sz, italic=italic)
        c.fill  = _fill(bg_c)
        if center:
            c.alignment = _center()
    ws.row_dimensions[1].height = 28
    ws.row_dimensions[2].height = 22
    ws.row_dimensions[3].height = 18
    ws.row_dimensions[4].height = 8

    ws.row_dimensions[5].height = 20
    headers = ['Date', 'MNRE No.', 'Customer', 'Phone', 'Amount (₹)', 'Type', 'Source', 'Reference', 'Notes']
    for col, h in enumerate(headers, 1):
        _style_header_cell(ws.cell(5, col), h)

    row = 6
    for i, e in enumerate(entries):
        p = e['project']
        bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        ws.row_dimensions[row].height = 17
        vals = [e['date'].strftime('%d %b %Y'), p.project_code, p.customer.name,
                p.customer.phone or '—', e['amount'], e['label'],
                e['source'], e['reference'], e['notes']]
        fmts   = [None, None, None, None, '₹#,##0', None, None, None, None]
        aligns = ['center', 'center', 'left', 'center', 'right', 'center', 'center', 'center', 'left']
        for col, (val, fmt, aln) in enumerate(zip(vals, fmts, aligns), 1):
            _style_data_cell(ws.cell(row, col), val, bg=bg, align=aln, number_fmt=fmt)
        row += 1

    total_amt = sum(e['amount'] for e in entries)
    ws.row_dimensions[row].height = 20
    for col in range(1, len(headers) + 1):
        cell = ws.cell(row, col)
        if col == 1:
            _style_data_cell(cell, 'TOTAL', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        elif col == 2:
            _style_data_cell(cell, f'{len(entries)} payments', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True)
        elif col == 5:
            _style_data_cell(cell, total_amt, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='right', number_fmt='₹#,##0')
        else:
            cell.fill = _fill(C_TOTAL_BG)
            cell.border = _border()

    col_widths = [13, 12, 24, 14, 14, 10, 10, 18, 30]
    for i, w in enumerate(col_widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    fname = f'Payments_{pay_date.isoformat()}.xlsx' if pay_date else 'Payments_All.xlsx'
    path = os.path.join(output_dir, fname)
    wb.save(path)
    return path


@app.route('/write_offs/download')
@login_required
@roles_required('admin', 'payments', 'director')
def download_write_offs_excel():
    start_str = _clean(request.args.get('start_date', ''), 10)
    end_str   = _clean(request.args.get('end_date', ''), 10)
    search    = _clean(request.args.get('q', ''), 100)

    start_date = end_date = None
    try:
        if start_str:
            start_date = date.fromisoformat(start_str)
        if end_str:
            end_date = date.fromisoformat(end_str)
    except ValueError:
        flash('Invalid date provided.', 'danger')
        return redirect(url_for('write_offs_report'))

    waivers = _get_write_offs(start_date, end_date, search)
    path = build_writeoffs_report_excel(waivers, start_date, end_date, tempfile.gettempdir())
    return send_file(path, as_attachment=True, download_name=os.path.basename(path),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
def build_writeoffs_report_excel(waivers, start_date, end_date, output_dir='/tmp'):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Write-offs'
    _page_setup(ws)
    ws.freeze_panes = 'A6'

    if start_date and end_date:
        subtitle = f'Balance Write-offs — {start_date.strftime("%d %b %Y")} to {end_date.strftime("%d %b %Y")}'
    elif start_date:
        subtitle = f'Balance Write-offs — from {start_date.strftime("%d %b %Y")}'
    elif end_date:
        subtitle = f'Balance Write-offs — up to {end_date.strftime("%d %b %Y")}'
    else:
        subtitle = 'Balance Write-offs — All Time'

    titles = [
        ('Power On Plus Solar Solutions', C_HEADER_BG, C_HEADER_FG, 14, False, True),
        (subtitle,                        C_SUBHDR_BG, C_HEADER_FG, 11, False, True),
        (f'Generated: {date.today().strftime("%d %b %Y")}', C_ALT_BG, '444444', 10, True, True),
        ('', 'FFFFFF', '000000', 8, False, False),
    ]
    for r, (txt, bg_c, fg_c, sz, italic, center) in enumerate(titles, 1):
        ws.merge_cells(f'A{r}:G{r}')
        c = ws[f'A{r}']
        c.value = txt or None
        c.font  = _font(bold=(not italic and bool(txt)), color=fg_c, size=sz, italic=italic)
        c.fill  = _fill(bg_c)
        if center:
            c.alignment = _center()
    ws.row_dimensions[1].height = 28
    ws.row_dimensions[2].height = 22
    ws.row_dimensions[3].height = 18
    ws.row_dimensions[4].height = 8

    ws.row_dimensions[5].height = 20
    headers = ['MNRE No.', 'Customer', 'Phone', 'Amount (₹)', 'Reason', 'Waived By', 'Waived Date']
    for col, h in enumerate(headers, 1):
        _style_header_cell(ws.cell(5, col), h)

    row = 6
    for i, w in enumerate(waivers):
        bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        ws.row_dimensions[row].height = 17
        vals   = [w.project.project_code, w.project.customer.name, w.project.customer.phone or '—', float(w.amount),
                  w.reason, w.waiver.full_name if w.waiver else '—',
                  w.waived_date.strftime('%d %b %Y') if w.waived_date else '—']
        fmts   = [None, None, None, '₹#,##0', None, None, None]
        aligns = ['center', 'left', 'center', 'right', 'left', 'left', 'center']
        for col, (val, fmt, aln) in enumerate(zip(vals, fmts, aligns), 1):
            _style_data_cell(ws.cell(row, col), val, bg=bg, align=aln, number_fmt=fmt)
        row += 1

    total_amount = sum(float(w.amount) for w in waivers)
    ws.row_dimensions[row].height = 20
    for col in range(1, len(headers) + 1):
        cell = ws.cell(row, col)
        if col == 1:
            _style_data_cell(cell, 'TOTAL', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        elif col == 2:
            _style_data_cell(cell, f'{len(waivers)} write-offs', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True)
        elif col == 4:
            _style_data_cell(cell, total_amount, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='right', number_fmt='₹#,##0')
        else:
            cell.fill = _fill(C_TOTAL_BG)
            cell.border = _border()

    col_widths = [12, 24, 14, 14, 40, 20, 14]
    for i, w_ in enumerate(col_widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w_

    fname = 'WriteOffs'
    if start_date:
        fname += f'_{start_date.isoformat()}'
    if end_date:
        fname += f'_to_{end_date.isoformat()}'
    fname += '.xlsx'
    path = os.path.join(output_dir, fname)
    wb.save(path)
    return path
def build_payments_report_pdf(entries, pay_date, output_dir='/tmp'):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm

    fname = f'Payments_{pay_date.isoformat()}.pdf' if pay_date else 'Payments_All.pdf'
    path = os.path.join(output_dir, fname)

    doc = SimpleDocTemplate(path, pagesize=landscape(A4),
                             topMargin=15 * mm, bottomMargin=15 * mm,
                             leftMargin=12 * mm, rightMargin=12 * mm)
    styles = getSampleStyleSheet()
    elements = []

    title_style = styles['Title']
    title_style.textColor = colors.HexColor('#1A3C5E')
    elements.append(Paragraph('Power On Plus Solar Solutions', title_style))

    subtitle = (f'Payments recorded on {pay_date.strftime("%d %b %Y")}'
                if pay_date else 'All Recorded Payments')
    subtitle_style = styles['Heading2']
    subtitle_style.textColor = colors.HexColor('#2E6DA4')
    elements.append(Paragraph(subtitle, subtitle_style))
    elements.append(Paragraph(f'Generated: {date.today().strftime("%d %b %Y")}', styles['Normal']))
    elements.append(Spacer(1, 10))

    data = [['Date', 'MNRE No.', 'Customer', 'Phone', 'Amount (₹)', 'Type', 'Source', 'Reference', 'Notes']]
    total_amt = 0.0
    for e in entries:
        total_amt += e['amount']
        p = e['project']
        data.append([
            e['date'].strftime('%d %b %Y'), p.project_code, p.customer.name,
            p.customer.phone or '—', f"{e['amount']:,.0f}", e['label'],
            e['source'], e['reference'], e['notes'][:60],
        ])
    data.append(['TOTAL', f'{len(entries)} entries', '', '', f'{total_amt:,.0f}', '', '', '', ''])
    table = Table(data, repeatRows=1,
                  colWidths=[22 * mm, 20 * mm, 36 * mm, 22 * mm, 24 * mm, 18 * mm, 18 * mm, 26 * mm, 54 * mm])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1A3C5E')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#BFCBD6')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -2), [colors.white, colors.HexColor('#F2F7FB')]),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#FFF3CD')),
        ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
        ('ALIGN', (4, 1), (4, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    elements.append(table)
    doc.build(elements)
    return path


def _get_day_entries(pay_date):
    """Payments + recovered expenses for a day (or all, if pay_date is None).
    Single source for the dashboard, Excel and PDF."""
    pq = (Payment.query
          .options(joinedload(Payment.project).joinedload(Project.customer))
          .order_by(Payment.payment_date.desc(), Payment.created_at.desc()))
    eq = (ProjectExpense.query
          .options(joinedload(ProjectExpense.project).joinedload(Project.customer))
          .filter(ProjectExpense.recovered == True))
    if pay_date:
        pq = pq.filter(Payment.payment_date == pay_date)
        eq = eq.filter(ProjectExpense.recovered_date == pay_date)

    entries = []
    for pay in pq.all():
        if not pay.project:
            continue
        entries.append({
            'kind': 'payment', 'sort_key': pay.created_at, 'date': pay.payment_date,
            'project': pay.project, 'amount': float(pay.amount),
            'label': pay.payment_type, 'source': pay.payment_source,
            'reference': pay.reference_no or '—', 'notes': pay.notes or '—',
        })
    for exp in eq.all():
        if not exp.project:
            continue
        entries.append({
            'kind': 'expense_recovery', 'sort_key': exp.updated_at,
            'date': exp.recovered_date or exp.updated_at.date(),
            'project': exp.project, 'amount': float(exp.amount or 0),
            'label': f'{exp.expense_type} Recovered', 'source': 'Expense Recovery',
            'reference': exp.recovery_reference or '—', 'notes': exp.notes or '—',
        })
    entries.sort(key=lambda e: (e['date'], e['sort_key'] or datetime.min), reverse=True)
    return entries
def _get_write_offs(start_date=None, end_date=None, search=''):
    q = (PaymentWaiver.query
         .join(Project)
         .join(Customer, Project.customer_id == Customer.id)
         .options(joinedload(PaymentWaiver.project).joinedload(Project.customer),
                  joinedload(PaymentWaiver.waiver)))
    if start_date:
        q = q.filter(PaymentWaiver.waived_date >= start_date)
    if end_date:
        q = q.filter(PaymentWaiver.waived_date <= end_date)
    if search:
        q = q.filter(
            Customer.name.ilike(f'%{search}%') |
            Project.project_code.ilike(f'%{search}%')
        )
    return q.order_by(PaymentWaiver.waived_date.desc()).all()


@app.route('/write_offs')
@login_required
@roles_required('admin', 'payments', 'director')
def write_offs_report():
    return render_template('write_offs_report.html')


@app.route('/write_offs/preview_data')
@login_required
@roles_required('admin', 'payments', 'director')
def write_offs_preview_data():
    start_str = _clean(request.args.get('start_date', ''), 10)
    end_str   = _clean(request.args.get('end_date', ''), 10)
    search    = _clean(request.args.get('q', ''), 100)

    start_date = end_date = None
    try:
        if start_str:
            start_date = date.fromisoformat(start_str)
        if end_str:
            end_date = date.fromisoformat(end_str)
    except ValueError:
        return jsonify({'error': 'invalid date'}), 400

    waivers = _get_write_offs(start_date, end_date, search)
    total_amount = sum(float(w.amount) for w in waivers)

    def _to_dict(w):
        return {
            'code':        w.project.project_code,
            'customer':    w.project.customer.name,
            'amount':      _inr_fmt(w.amount),
            'reason':      w.reason,
            'waived_by':   w.waiver.full_name if w.waiver else '—',
            'waived_date': w.waived_date.strftime('%d %b %Y') if w.waived_date else '—',
        }

    return jsonify({
        'kpis': {
            'Total Write-offs': len(waivers),
            'Total Amount':     _inr_fmt(total_amount),
        },
        'waivers': [_to_dict(w) for w in waivers],
    })

@app.route('/payments/download_excel')
@login_required
@roles_required('admin', 'payments', 'director')
def download_payments_excel():
    pay_date_str = _clean(request.args.get('pay_date', ''), 10)
    pay_date = None
    if pay_date_str:
        try:
            pay_date = date.fromisoformat(pay_date_str)
        except ValueError:
            pay_date = None

    entries = _get_day_entries(pay_date)
    path = build_payments_report_excel(entries, pay_date, tempfile.gettempdir())   
    fname = f'Payments_{pay_date_str}.xlsx' if pay_date_str else 'Payments_All.xlsx'
    return send_file(path, as_attachment=True, download_name=fname,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/payments/download_pdf')
@login_required
@roles_required('admin', 'payments', 'director')
def download_payments_pdf():
    pay_date_str = _clean(request.args.get('pay_date', ''), 10)
    pay_date = None
    if pay_date_str:
        try:
            pay_date = date.fromisoformat(pay_date_str)
        except ValueError:
            pay_date = None

        entries = _get_day_entries(pay_date)
    path = build_payments_report_excel(entries, pay_date, tempfile.gettempdir())  
    fname = f'Payments_{pay_date_str}.pdf' if pay_date_str else 'Payments_All.pdf'
    return send_file(path, as_attachment=True, download_name=fname, mimetype='application/pdf')
def build_excess_report_excel(items, output_dir='/tmp'):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Excess Pending'
    _page_setup(ws)
    ws.freeze_panes = 'A6'

    headers = ['MNRE No.', 'Customer', 'Phone', 'Place', 'Excess From',
               'Amount (₹)', 'Pending Since', 'Days Pending']
    last_col = get_column_letter(len(headers))

    titles = [
        ('Power On Plus Solar Solutions', C_HEADER_BG, C_HEADER_FG, 14, False, True),
        ('Excess Payment Settlement Pending', C_SUBHDR_BG, C_HEADER_FG, 11, False, True),
        (f'Generated: {date.today().strftime("%d %b %Y")}', C_ALT_BG, '444444', 10, True, True),
        ('', 'FFFFFF', '000000', 8, False, False),
    ]
    for r, (txt, bg_c, fg_c, sz, italic, center) in enumerate(titles, 1):
        ws.merge_cells(f'A{r}:{last_col}{r}')
        c = ws[f'A{r}']
        c.value = txt or None
        c.font = _font(bold=(not italic and bool(txt)), color=fg_c, size=sz, italic=italic)
        c.fill = _fill(bg_c)
        if center:
            c.alignment = _center()
    ws.row_dimensions[1].height = 28
    ws.row_dimensions[2].height = 22
    ws.row_dimensions[3].height = 18
    ws.row_dimensions[4].height = 8

    ws.row_dimensions[5].height = 20
    for col, h in enumerate(headers, 1):
        _style_header_cell(ws.cell(5, col), h)

    row = 6
    for i, x in enumerate(items):
        p  = x['project']
        bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        days = x['days']
        if days > 14:
            d_bg, d_fg = C_RED_BG, C_RED_FG
        elif days > 7:
            d_bg, d_fg = C_AMBER_BG, C_AMBER_FG
        else:
            d_bg, d_fg = bg, '000000'

        vals = [p.project_code, p.customer.name, p.customer.phone or '—',
                p.customer.place or '—', ' + '.join(x['kinds']),
                float(x['amount']), x['date'].strftime('%d %b %Y'), days]
        fmts   = [None, None, None, None, None, '₹#,##0', None, '0']
        aligns = ['center', 'left', 'center', 'left', 'center', 'right', 'center', 'center']
        for col, (val, fmt, aln) in enumerate(zip(vals, fmts, aligns), 1):
            _style_data_cell(ws.cell(row, col), val,
                             bg=d_bg if col == 8 else bg,
                             fg=d_fg if col == 8 else '000000',
                             align=aln, number_fmt=fmt)
        ws.row_dimensions[row].height = 17
        row += 1

    total = sum(float(x['amount']) for x in items)
    ws.row_dimensions[row].height = 20
    for col in range(1, len(headers) + 1):
        cell = ws.cell(row, col)
        if col == 1:
            _style_data_cell(cell, 'TOTAL', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        elif col == 2:
            _style_data_cell(cell, f'{len(items)} projects', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True)
        elif col == 6:
            _style_data_cell(cell, total, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True,
                             align='right', number_fmt='₹#,##0')
        else:
            cell.fill = _fill(C_TOTAL_BG)
            cell.border = _border()

    for i, w in enumerate([12, 26, 14, 18, 16, 15, 15, 13], 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    path = os.path.join(output_dir, f'ExcessPending_{date.today().isoformat()}.xlsx')
    wb.save(path)
    return path


@app.route('/payments/excess/download_excel')
@login_required
@roles_required('admin', 'payments', 'director')
def download_excess_excel():
    items, _ = _pending_excess_settlements()
    path = build_excess_report_excel(items, tempfile.gettempdir())
    return send_file(
        path, as_attachment=True,
        download_name=f'ExcessPending_{date.today().isoformat()}.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
# ─────────────────────────────────────────────────────────────────────────────
# REPORT DOWNLOAD ROUTES
# ─────────────────────────────────────────────────────────────────────────────

# ── coordinator_reports route ─────────────────────────────────────────────────
@app.route('/admin/coordinator_reports')
@login_required
@roles_required('admin', 'director','payments','office','finance')
def coordinator_reports():
    coordinators = User.query.filter(
        User.role.in_(['coordinator', 'director']),
        User.is_active == True
    ).order_by(User.full_name).all()
    today = date.today()

    return render_template('coordinator_reports.html',
                           coordinators=coordinators,
                           other_coord_names=_get_other_coord_names(),
                           current_year=today.year,
                           current_month=today.month)
@app.route('/admin/coordinator_reports/download')
@login_required
@roles_required('admin','director','payments','office','finance')
def download_coordinator_report():
    coord_id   = request.args.get('coordinator_id', type=int)
    coord_name = request.args.get('coordinator_name', '').strip()
    year       = request.args.get('year',  type=int)
    month      = request.args.get('month', type=int)

    if not (coord_id or coord_name) or not all([year, month]) or not (1 <= month <= 12):
        flash('Invalid report parameters.', 'danger')
        return redirect(url_for('coordinator_reports'))

    label, coordinator, projects = _resolve_coord_projects(coord_id, coord_name)
    path = build_coordinator_monthly_report(coordinator, projects, year, month, tempfile.gettempdir())
    month_name = calendar.month_name[month]
    return send_file(path, as_attachment=True,
        download_name=f'Report_{coordinator.username}_{month_name}_{year}.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
def _get_other_coord_names():
    """Distinct free-text coordinator names already saved on projects
    (i.e. entered via 'Other (type name)…'), for autocomplete — so a
    user typing 'Mohammed Ali' sees 'Ali Power World' already exists
    and can pick it instead of creating a duplicate."""
    other_names = (
        db.session.query(Project.coordinator_name)
        .filter(Project.coordinator_id.is_(None),
                Project.coordinator_name.isnot(None),
                Project.coordinator_name != '')
        .distinct()
        .all()
    )
    seen = {}
    for (name,) in other_names:
        key = name.strip().lower()
        if key not in seen:
            seen[key] = name.strip()
    return sorted(seen.values(), key=lambda n: n.lower())


def _normalize_coord_name(name):
    """Safety net: if the typed name matches an existing free-text
    coordinator name case/space-insensitively, reuse the exact stored
    casing instead of saving a near-duplicate string."""
    if not name:
        return name
    cleaned = name.strip()
    existing = (
        db.session.query(Project.coordinator_name)
        .filter(Project.coordinator_id.is_(None),
                db.func.lower(db.func.trim(Project.coordinator_name)) == cleaned.lower())
        .first()
    )
    return existing[0] if existing else cleaned
def _resolve_coord_projects(coord_id, coord_name):
    """
    Returns (label_name, projects_queryset_list) for either a User-based
    coordinator (coord_id) or a free-text coordinator_name (coord_name).
    """
    if coord_id:
        coordinator = User.query.get_or_404(coord_id)
        projects = Project.query.filter_by(coordinator_id=coord_id).all()
        return coordinator.full_name, coordinator, projects
    else:
        # Case-insensitive match on coordinator_name
        projects = Project.query.filter(
            Project.coordinator_id == None,
            db.func.lower(Project.coordinator_name) == coord_name.strip().lower()
        ).all()
        # Fake a simple object for templates that expect coordinator.full_name
        class _FakeCoord:
            def __init__(self, name):
                self.full_name = name
                self.username  = name.replace(' ', '_').lower()
        return coord_name.strip(), _FakeCoord(coord_name.strip()), projects

@app.route('/admin/docstaff_reports')
@login_required
@roles_required('admin','director','office')
def docstaff_reports():
    today = date.today()
    return render_template('docstaff_reports.html',
        staff_list=User.query.filter(
            User.role.in_(['documents', 'office','documents_k']),
            User.is_active == True
        ).order_by(User.full_name).all(),
        current_year=today.year,
        current_month=today.month)

@app.route('/admin/docstaff_reports/download')
@login_required
@roles_required('admin','director','office')
def download_docstaff_report():
    staff_id = request.args.get('staff_id', type=int)
    year     = request.args.get('year',     type=int)
    month    = request.args.get('month',    type=int)
    if not all([staff_id, year, month]) or not (1 <= month <= 12):
        flash('Invalid report parameters.', 'danger')
        return redirect(url_for('docstaff_reports'))
    staff = User.query.get_or_404(staff_id)
    if staff.role not in ('documents', 'office','documents_k'):
        flash('Selected user is not a documents or office staff member.', 'danger')
        return redirect(url_for('docstaff_reports'))
    projects   = Project.query.filter_by(doc_staff_id=staff_id).all()
    path       = build_docstaff_monthly_report(staff, projects, year, month, tempfile.gettempdir())
    month_name = calendar.month_name[month]
    return send_file(path, as_attachment=True,
        download_name=f'DocsReport_{staff.username}_{month_name}_{year}.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

# ─────────────────────────────────────────────────────────────────────────────
# REPORT HELPERS  — paste anywhere above the routes, e.g. near _inr()
# ─────────────────────────────────────────────────────────────────────────────

STATUS_COLORS_HTML = {
    'Completed':  ('#d4edda', '#155724'),
    'Closed':     ('#d4edda', '#155724'),
    'InProgress': ('#d1ecf1', '#0c5460'),
    'Delayed':    ('#f8d7da', '#721c24'),
    'OnHold':     ('#fff3cd', '#856404'),
    'Cancelled':  ('#e2e3e5', '#383d41'),
    'Lead':       ('#e2e3e5', '#383d41'),
}

def _project_excess_discount(p):
    cust = bank_pay = 0.0
    for e in p.payment_excesses:
        if e.status != 'Pending':
            continue
        if e.source == 'Customer':
            cust += e.remaining
        else:
            bank_pay += e.remaining
 
    bank_ret = 0.0
    be = p.bank_excess
    if p.project_type == 'Loan' and be and not be.returned:
        bank_ret = be.remaining
 
    pending_excess = cust + max(bank_pay, bank_ret)
    discounted = float(p.total_waived)
    return pending_excess, discounted
def _inr_fmt(v):
    try:
        return f'₹{float(v or 0):,.0f}'
    except Exception:
        return '₹0'


def _doc_done(project, doc_name):
    dm = {d.doc_type: d for d in project.documents}
    return bool(dm.get(doc_name) and dm[doc_name].status in ('Received', 'Sent', 'Completed'))


def _project_to_dict_coord(p):
    bg, fg = STATUS_COLORS_HTML.get(p.status, ('#fff', '#000'))
    return {
        'code':      p.project_code,
        'customer':  p.customer.name,
        'phone':     p.customer.phone or '—',
        'place':     p.customer.place or '—',
        'sub_co':    p.customer.sub_co or '—',
        'inverter_kw': p.inverter_capacity_kw,
        'panel_kw':    p.panel_capacity_kw,
        'type':      p.project_type,
        'subtype':   p.project_subtype or '—',
        'roof':      'Clay Tile (Oodu)' if p.roof_type == 'Clay Tile' else (p.roof_type or '—'),
        'status':    p.status,
        'status_bg': bg,
        'status_fg': fg,
        'contract':  _inr_fmt(p.total_amount),
        'collected': _inr_fmt(p.collected_amount),
        'pending':   _inr_fmt(p.pending_amount),
        'doc_staff': p.doc_staff.full_name if p.doc_staff else '—',
        'created':   p.created_at.strftime('%d %b %Y'),
    }


def _project_to_dict_docstaff(p):
    bg, fg = STATUS_COLORS_HTML.get(p.status, ('#fff', '#000'))
    cd_ = p.connection_details
    load_s = (cd_.load_clearance_status if cd_ and cd_.load_clearance_needed else 'N/A')
    ow_s   = (cd_.ownership_change_status if cd_ and cd_.ownership_change_needed else 'N/A')
    return {
        'code':        p.project_code,
        'customer':    p.customer.name,
        'phone':       p.customer.phone or '—',
        'place':       p.customer.place or '—',
        'sub_co':      p.customer.sub_co or '—',
        'inverter_kw': p.inverter_capacity_kw,
        'panel_kw':    p.panel_capacity_kw,
        'coordinator': p.coordinator.full_name if p.coordinator else (p.coordinator_name or '—'),
        'roof':        'Clay Tile (Oodu)' if p.roof_type == 'Clay Tile' else (p.roof_type or '—'),
        'loan':        p.project_type,
        'load_ow':     f'L:{load_s[:6]} OW:{ow_s[:6]}',
        'type':        p.project_type,
        'subtype':     p.project_subtype or '—',
        'work_amount': _inr_fmt(p.total_amount),
        'status':      p.status,
        'status_bg':   bg,
        'status_fg':   fg,
        'feas':        _doc_done(p, 'Feasibility Receipt'),
        'cd':          _doc_done(p, 'CD Payment Receipt'),
        'conn':        _doc_done(p, 'KSEB Connection'),
        'mnre':        _doc_done(p, 'MNRE'),
        'created':     p.created_at.strftime('%d %b %Y'),
        
    }

# ── Template filter used in print templates ───────────────────────────────────
@app.template_filter('format_inr')
def format_inr_filter(value):
    try:
        return f'₹{int(float(value)):,}'
    except Exception:
        return '₹0'


# ─────────────────────────────────────────────────────────────────────────────
# ALL-WORKS EXCEL BUILDERS
# ─────────────────────────────────────────────────────────────────────────────

def build_allworks_coordinator_report(coordinator, projects, output_dir='/tmp'):
    """Single flat sheet — all coordinator projects, no month filter."""
    wb = Workbook()
    ws = wb.active
    ws.title = 'All Projects'
    _page_setup(ws)
    ws.freeze_panes = 'A6'

    headers = ['MNRE No.', 'Customer', 'Phone', 'Place', 'Sub Co', 'Type', 'Subtype', 'Category', 'Status',
               'Contract (₹)', 'Collected (₹)', 'Pending (₹)',
               'Coordinator', 'Doc Staff', 'Created',
               'Panel Brand', 'Inverter Brand']
    last_col_letter = get_column_letter(len(headers))

    titles = [
        ('Power On Plus Solar Solutions',          C_HEADER_BG, C_HEADER_FG, 14, False, True),
        (f'All Works — {coordinator.full_name}',   C_SUBHDR_BG, C_HEADER_FG, 11, False, True),
        (f'Generated: {date.today().strftime("%d %b %Y")}', C_ALT_BG, '444444', 10, True, True),
        ('', 'FFFFFF', '000000', 8, False, False),
    ]
    for r, (txt, bg_c, fg_c, sz, italic, center) in enumerate(titles, 1):
        ws.merge_cells(f'A{r}:{last_col_letter}{r}')
        c = ws[f'A{r}']
        c.value = txt or None
        c.font  = _font(bold=(not italic and bool(txt)), color=fg_c, size=sz, italic=italic)
        c.fill  = _fill(bg_c)
        if center:
            c.alignment = _center()
    ws.row_dimensions[1].height = 28
    ws.row_dimensions[2].height = 22
    ws.row_dimensions[3].height = 18
    ws.row_dimensions[4].height = 8

    ws.row_dimensions[5].height = 20
    for col, h in enumerate(headers, 1):
        _style_header_cell(ws.cell(5, col), h)

    sorted_projects = sorted(projects, key=lambda x: x.created_at, reverse=True)
    row = 6
    for i, p in enumerate(sorted_projects):
        bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        s_bg, s_fg = STATUS_COLORS.get(p.status, ('FFFFFF', '000000'))
        pend = p.pending_amount
        ws.row_dimensions[row].height = 17
        coord_name = p.coordinator.full_name if p.coordinator else (p.coordinator_name or '—')
        pb, ib = _brands(p)
        vals = [p.project_code, p.customer.name, p.customer.phone or '—', p.customer.place or '—', p.customer.sub_co or '—',
                p.project_type, p.project_subtype or '—', p.work_category, p.status,
                float(p.total_amount or 0), float(p.collected_amount or 0), pend,
                coord_name, p.doc_staff.full_name if p.doc_staff else '—',
                p.created_at.strftime('%d %b %Y'),
                pb, ib]
        fmts   = [None, None, None, None, None, None, None, None, None,
                  '₹#,##0', '₹#,##0', '₹#,##0', None, None, None, None, None]
        aligns = ['center', 'left', 'center', 'left', 'center', 'center', 'center', 'center', 'center',
                  'right', 'right', 'right', 'left', 'left', 'center', 'center', 'center']
        for col, (val, fmt, aln) in enumerate(zip(vals, fmts, aligns), 1):
            _style_data_cell(ws.cell(row, col), val,
                             bg=s_bg if col == 9 else bg,
                             fg=s_fg if col == 9 else '000000',
                             align=aln, number_fmt=fmt)
        row += 1

    total_val  = sum(float(p.total_amount or 0) for p in sorted_projects)
    total_coll = sum(float(p.collected_amount or 0) for p in sorted_projects)
    total_pend = sum(p.pending_amount for p in sorted_projects)
    ws.row_dimensions[row].height = 20
    for col in range(1, len(headers) + 1):
        cell = ws.cell(row, col)
        if col == 1:
            _style_data_cell(cell, 'TOTAL', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        elif col == 2:
            _style_data_cell(cell, f'{len(sorted_projects)} projects', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True)
        elif col == 10:
            _style_data_cell(cell, total_val, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='right', number_fmt='₹#,##0')
        elif col == 11:
            _style_data_cell(cell, total_coll, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='right', number_fmt='₹#,##0')
        elif col == 12:
            _style_data_cell(cell, total_pend, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='right', number_fmt='₹#,##0')
        else:
            cell.fill = _fill(C_TOTAL_BG)
            cell.border = _border()

    col_widths = [12, 24, 14, 16, 12, 8, 10, 12, 12, 14, 14, 14, 20, 20, 13, 16, 16]
    for i, w in enumerate(col_widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    path = os.path.join(output_dir, f'AllWorks_{coordinator.username}.xlsx')
    wb.save(path)
    return path


def build_allworks_docstaff_report(staff, projects, output_dir='/tmp'):
    """Single flat sheet — all projects for a doc staff member, no month filter."""
    wb = Workbook()
    ws = wb.active
    ws.title = 'All Projects'
    _page_setup(ws)
    ws.freeze_panes = 'A6'

    headers = ['MNRE No.', 'Customer', 'Phone', 'Sub Co', 'Type', 'Subtype', 'Status', 'Work Amount (₹)',
               'Feasibility', 'CD Payment', 'MNRE', 'KSEB Conn.', 'Coordinator', 'Created',
               'Panel Brand', 'Inverter Brand']
    last_col_letter = get_column_letter(len(headers))

    titles = [
        ('Power On Plus Solar Solutions',        C_HEADER_BG, C_HEADER_FG, 14, False, True),
        (f'All Works — {staff.full_name}',       C_SUBHDR_BG, C_HEADER_FG, 11, False, True),
        (f'Generated: {date.today().strftime("%d %b %Y")}', C_ALT_BG, '444444', 10, True, True),
        ('', 'FFFFFF', '000000', 8, False, False),
    ]
    for r, (txt, bg_c, fg_c, sz, italic, center) in enumerate(titles, 1):
        ws.merge_cells(f'A{r}:{last_col_letter}{r}')
        c = ws[f'A{r}']
        c.value = txt or None
        c.font  = _font(bold=(not italic and bool(txt)), color=fg_c, size=sz, italic=italic)
        c.fill  = _fill(bg_c)
        if center:
            c.alignment = _center()
    ws.row_dimensions[1].height = 28
    ws.row_dimensions[2].height = 22
    ws.row_dimensions[3].height = 18
    ws.row_dimensions[4].height = 8

    ws.row_dimensions[5].height = 20
    for col, h in enumerate(headers, 1):
        _style_header_cell(ws.cell(5, col), h)

    sorted_projects = sorted(projects, key=lambda x: x.created_at, reverse=True)
    row = 6
    for i, p in enumerate(sorted_projects):
        bg     = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        s_bg, s_fg = STATUS_COLORS.get(p.status, ('FFFFFF', '000000'))
        feas   = _doc_done(p, 'Feasibility Receipt')
        cd     = _doc_done(p, 'CD Payment Receipt')
        conn   = _doc_done(p, 'KSEB Connection')
        mnre   = _doc_done(p, 'MNRE')
        pb, ib = _brands(p)
        ws.row_dimensions[row].height = 17
        vals = [p.project_code, p.customer.name, p.customer.phone or '—', p.customer.sub_co or '—',
                p.project_type, p.project_subtype or '—',
                p.status, _inr(p.total_amount),
                '✓' if feas else '✗',
                '✓' if cd else '✗',
                '✓' if mnre else '✗',
                '✓' if conn else '✗',
                p.coordinator.full_name if p.coordinator else '—',
                p.created_at.strftime('%d %b %Y'),
                pb, ib]
        fmts   = [None, None, None, None, None, None, None, '₹#,##0',
                  None, None, None, None, None, None, None, None]
        aligns = ['center', 'left', 'center', 'center', 'center', 'center', 'center', 'right',
                  'center', 'center', 'center', 'center', 'left', 'center', 'center', 'center']
        for col, (val, fmt, aln) in enumerate(zip(vals, fmts, aligns), 1):
            if col == 7:
                c_bg, c_fg = s_bg, s_fg
            elif col in (9, 10, 11, 12):
                c_bg = C_GREEN_BG if val == '✓' else C_RED_BG
                c_fg = C_GREEN_FG if val == '✓' else C_RED_FG
            else:
                c_bg, c_fg = bg, '000000'
            _style_data_cell(ws.cell(row, col), val, bg=c_bg, fg=c_fg, align=aln, number_fmt=fmt)
        row += 1

    feas_done      = sum(1 for p in sorted_projects if _doc_done(p, 'Feasibility Receipt'))
    cd_done        = sum(1 for p in sorted_projects if _doc_done(p, 'CD Payment Receipt'))
    conn_done      = sum(1 for p in sorted_projects if _doc_done(p, 'KSEB Connection'))
    mnre_done      = sum(1 for p in sorted_projects if _doc_done(p, 'MNRE'))
    total_work_amt = sum(_inr(p.total_amount) for p in sorted_projects)
    ws.row_dimensions[row].height = 20
    for col in range(1, len(headers) + 1):
        cell = ws.cell(row, col)
        if col == 1:
            _style_data_cell(cell, 'TOTAL', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        elif col == 2:
            _style_data_cell(cell, f'{len(sorted_projects)} projects',
                             bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True)
        elif col == 8:
            _style_data_cell(cell, total_work_amt, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='right', number_fmt='₹#,##0')
        elif col == 9:
            _style_data_cell(cell, feas_done, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        elif col == 10:
            _style_data_cell(cell, cd_done, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        elif col == 11:
            _style_data_cell(cell, mnre_done, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        elif col == 12:
            _style_data_cell(cell, conn_done, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        else:
            cell.fill = _fill(C_TOTAL_BG)
            cell.border = _border()

    col_widths = [12, 24, 14, 12, 8, 10, 12, 16, 10, 10, 10, 10, 20, 13, 16, 16]
    for i, w in enumerate(col_widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    path = os.path.join(output_dir, f'AllWorks_Docs_{staff.username}.xlsx')
    wb.save(path)
    return path
def build_allworks_full_report(projects, project_type_filter='All', work_category_filter='All',
                                output_dir='/tmp', month=None, year=None, payment_stage_filter='All',
                                show_commission=False):
    """System-wide all-works sheet. Commission column only when show_commission=True
    (admin / finance)."""
    wb = Workbook()
    ws = wb.active
    ws.title = 'All Works'
    _page_setup(ws)
    ws.freeze_panes = 'A6'

    filter_bits = []
    if payment_stage_filter == 'FirstPending':
        filter_bits.append('First Payment Pending')
    elif payment_stage_filter == 'SecondPending':
        filter_bits.append('Second Payment Pending')
    if project_type_filter != 'All':
        filter_bits.append(project_type_filter)
    if month and year:
        filter_bits.append(f'{calendar.month_name[month]} {year}')
    subtitle = f'All Works — {" · ".join(filter_bits)}' if filter_bits else 'All Works — System Wide'

    show_payments = payment_stage_filter in ('FirstPending', 'SecondPending')

    headers = ['MNRE No.', 'Customer', 'Phone', 'Place', 'Sub Co', 'Type', 'Subtype',
           'Inverter (kW)', 'Panel (kW)', 'Roof', 'Panel Brand', 'Inverter Brand', 'Status',
           'Total Receivable (₹)', 'Collected (₹)', 'Pending (₹)', 'Excess (₹)', 'Discounted (₹)']
    if show_commission:
        headers.append('Commission (₹)')
        headers.append('Commission To Pay (₹)')
    if show_payments:
        headers += ['1st Payment', '2nd Payment']
    headers += ['Coordinator', 'Doc Staff', 'Created']

    STATUS_COL = 13
    CONTRACT_COL, COLLECTED_COL, PENDING_COL = 14, 15, 16
    COMMISSION_COL = 19 if show_commission else None
    COMMISSION_DUE_COL = 20 if show_commission else None

    last_col_letter = get_column_letter(len(headers))

    titles = [
        ('Power On Plus Solar Solutions', C_HEADER_BG, C_HEADER_FG, 14, False, True),
        (subtitle,                        C_SUBHDR_BG, C_HEADER_FG, 11, False, True),
        (f'Generated: {date.today().strftime("%d %b %Y")}', C_ALT_BG, '444444', 10, True, True),
        ('', 'FFFFFF', '000000', 8, False, False),
    ]
    for r, (txt, bg_c, fg_c, sz, italic, center) in enumerate(titles, 1):
        ws.merge_cells(f'A{r}:{last_col_letter}{r}')
        c = ws[f'A{r}']
        c.value = txt or None
        c.font  = _font(bold=(not italic and bool(txt)), color=fg_c, size=sz, italic=italic)
        c.fill  = _fill(bg_c)
        if center:
            c.alignment = _center()
    ws.row_dimensions[1].height = 28
    ws.row_dimensions[2].height = 22
    ws.row_dimensions[3].height = 18
    ws.row_dimensions[4].height = 8

    ws.row_dimensions[5].height = 20
    for col, h in enumerate(headers, 1):
        _style_header_cell(ws.cell(5, col), h)

    sorted_projects = sorted(
        projects,
        key=lambda x: int(x.project_code) if x.project_code.isdigit() else 0,
        reverse=True
    )
    row = 6
    for i, p in enumerate(sorted_projects):
        bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        s_bg, s_fg = STATUS_COLORS.get(p.status, ('FFFFFF', '000000'))
        pend = p.pending_amount
        ws.row_dimensions[row].height = 17
        coord_name = p.coordinator.full_name if p.coordinator else (p.coordinator_name or '—')

        excess, discounted = _project_excess_discount(p)
        pb, ib = _brands(p)
        vals = [p.project_code, p.customer.name, p.customer.phone or '—', p.customer.place or '—', p.customer.sub_co or '—',
        p.project_type, p.project_subtype or '—',
        p.inverter_capacity_kw, p.panel_capacity_kw, p.roof_type_display, pb, ib,
        p.status,
        float(p.total_receivable), float(p.effective_collected), pend, excess, discounted]
        fmts   = [None, None, None, None, None, None, None,
          '0.##', '0.##', None, None, None,
          None, '₹#,##0', '₹#,##0', '₹#,##0', '₹#,##0', '₹#,##0']
        aligns = ['center', 'left', 'center', 'left', 'center', 'center', 'center',
          'center', 'center', 'center', 'center', 'center',
          'center', 'right', 'right', 'right', 'right', 'right']

        if show_commission:
            vals.append(_project_commission_total(p))
            vals.append(_suggested_commission(p))
            fmts += ['₹#,##0', '₹#,##0']
            aligns += ['right', 'right']

        tick_col_indices = []
        if show_payments:
            instalments = p.bank_instalments if p.project_type == 'Loan' else {}
            first_done  = 'First'  in instalments
            second_done = 'Second' in instalments
            tick_col_indices += [len(vals) + 1, len(vals) + 2]
            vals   += ['✓' if first_done else '✗', '✓' if second_done else '✗']
            fmts   += [None, None]
            aligns += ['center', 'center']

        vals   += [coord_name, p.doc_staff.full_name if p.doc_staff else '—',
                   p.created_at.strftime('%d %b %Y')]
        fmts   += [None, None, None]
        aligns += ['left', 'left', 'center']

        for col, (val, fmt, aln) in enumerate(zip(vals, fmts, aligns), 1):
            if col == STATUS_COL:
                c_bg, c_fg = s_bg, s_fg
            elif col in tick_col_indices:
                c_bg = C_GREEN_BG if val == '✓' else C_RED_BG
                c_fg = C_GREEN_FG if val == '✓' else C_RED_FG
            else:
                c_bg, c_fg = bg, '000000'
            _style_data_cell(ws.cell(row, col), val, bg=c_bg, fg=c_fg, align=aln, number_fmt=fmt)
        row += 1

    total_val  = sum(p.total_receivable for p in sorted_projects)
    total_coll = sum(p.effective_collected for p in sorted_projects)
    total_pend = sum(p.pending_amount for p in sorted_projects)
    total_comm = sum(_project_commission_total(p) for p in sorted_projects) if show_commission else 0
    total_due  = sum(_suggested_commission(p) for p in sorted_projects) if show_commission else 0
    ws.row_dimensions[row].height = 20
    for col in range(1, len(headers) + 1):
        cell = ws.cell(row, col)
        if col == 1:
            _style_data_cell(cell, 'TOTAL', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='center')
        elif col == 2:
            _style_data_cell(cell, f'{len(sorted_projects)} projects', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True)
        elif col == CONTRACT_COL:
            _style_data_cell(cell, total_val, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='right', number_fmt='₹#,##0')
        elif col == COLLECTED_COL:
            _style_data_cell(cell, total_coll, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='right', number_fmt='₹#,##0')
        elif col == PENDING_COL:
            _style_data_cell(cell, total_pend, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='right', number_fmt='₹#,##0')
        elif COMMISSION_COL and col == COMMISSION_COL:
            _style_data_cell(cell, total_comm, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='right', number_fmt='₹#,##0')
        elif COMMISSION_DUE_COL and col == COMMISSION_DUE_COL:
            _style_data_cell(cell, total_due, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='right', number_fmt='₹#,##0')
        else:
            cell.fill = _fill(C_TOTAL_BG)
            cell.border = _border()

    col_widths = [12, 24, 14, 16, 12, 8, 10, 12, 11, 16, 16, 16, 12, 14, 14, 14, 12, 12]
    if show_commission:
        col_widths += [14, 16]
    if show_payments:
        col_widths += [12, 12]
    col_widths += [20, 20, 13]
    for i, w in enumerate(col_widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    fname_bits = ['AllWorks_System']
    if payment_stage_filter == 'FirstPending':
        fname_bits.append('FirstPending')
    elif payment_stage_filter == 'SecondPending':
        fname_bits.append('SecondPending')
    elif project_type_filter != 'All':
        fname_bits.append(project_type_filter)
    fname = '_'.join(fname_bits) + '.xlsx'
    path = os.path.join(output_dir, fname)
    wb.save(path)
    return path
# ─────────────────────────────────────────────────────────────────────────────
# NEW ROUTES — paste after the existing download_docstaff_report route
# ─────────────────────────────────────────────────────────────────────────────

# ── Coordinator: all-works Excel ─────────────────────────────────────────────
@app.route('/admin/coordinator_reports/download_all')
@login_required
@roles_required('admin','director','payments','office','finance')
def download_coordinator_report_all():
    coord_id   = request.args.get('coordinator_id', type=int)
    coord_name = request.args.get('coordinator_name', '').strip()

    if not (coord_id or coord_name):
        flash('Please select a coordinator.', 'danger')
        return redirect(url_for('coordinator_reports'))

    label, coordinator, projects = _resolve_coord_projects(coord_id, coord_name)
    path = build_allworks_coordinator_report(coordinator, projects, tempfile.gettempdir())
    return send_file(path, as_attachment=True,
        download_name=f'AllWorks_{coordinator.username}.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
from sqlalchemy.orm import selectinload, joinedload

def _get_all_works_projects(project_type_filter, work_category_filter='All', status_filter='All',
                             month=None, year=None, amount_filter='All', search='',
                             payment_stage_filter='All', coordinator_filter='All',
                             excess_filter='All',
                             doc_staff_filter='All', include_cancelled=False):
    opts = [
        joinedload(Project.customer),
        joinedload(Project.coordinator),
        joinedload(Project.doc_staff),
        joinedload(Project.subsidy),
        joinedload(Project.bank_excess),
        joinedload(Project.panel_details),
        selectinload(Project.expenses),
        selectinload(Project.waivers),
        selectinload(Project.payments),
        selectinload(Project.payment_excesses),
    ]
    if _can_see_commission():
        opts.append(selectinload(Project.commissions).selectinload(CoordinatorCommission.projects))

    q = Project.query.join(Customer).options(*opts)
    if not include_cancelled:
        q = q.filter(Project.status != 'Cancelled')

    if payment_stage_filter in ('FirstPending', 'SecondPending'):
        q = q.filter(Project.project_type == 'Loan')
    elif project_type_filter in ('Cash', 'Loan'):
        q = q.filter(Project.project_type == project_type_filter)

    if work_category_filter in ('Installation', 'Outside'):
        q = q.filter(Project.work_category == work_category_filter)

    status_list = _parse_status_filter(status_filter)
    if status_list:
        q = q.filter(Project.status.in_(status_list))

    if doc_staff_filter == 'none':
        q = q.filter(Project.doc_staff_id.is_(None))
    elif doc_staff_filter and doc_staff_filter.isdigit():
        q = q.filter(Project.doc_staff_id == int(doc_staff_filter))

    if amount_filter == 'Zero':
        q = q.filter(db.or_(Project.total_amount == 0, Project.total_amount.is_(None)))
    elif amount_filter == 'NonZero':
        q = q.filter(Project.total_amount > 0)
    if month and year:
        month_start = date(year, month, 1)
        month_end   = date(year, month, calendar.monthrange(year, month)[1])
        q = q.filter(db.func.date(Project.created_at) >= month_start,
                     db.func.date(Project.created_at) <= month_end)
    if search:
        q = q.filter(
            Customer.name.ilike(f'%{search}%') |
            Project.project_code.ilike(f'%{search}%')
        )

    projects = q.order_by(cast(Project.project_code, Integer).desc()).all()

    if payment_stage_filter == 'FirstPending':
        projects = [p for p in projects if p.next_bank_instalment == 'First']
    elif payment_stage_filter == 'SecondPending':
        projects = [p for p in projects if p.next_bank_instalment == 'Second']

    if coordinator_filter and coordinator_filter != 'All':
        projects = [
            p for p in projects
            if (p.coordinator.full_name if p.coordinator else p.coordinator_name) == coordinator_filter
        ]

    if excess_filter == 'Pending':
        projects = [p for p in projects if _project_excess_discount(p)[0] > 0.01]
    elif excess_filter == 'None':
        projects = [p for p in projects if _project_excess_discount(p)[0] <= 0.01]

    return projects
def _parse_status_filter(status_param):
    """Accepts 'All', a single status key, or a comma-separated list of
    status keys (e.g. 'InProgress,Delayed'). Returns the expanded list of
    actual Project.status values to filter on, or [] for no filter."""
    if not status_param or status_param == 'All':
        return []
    keys = [s.strip() for s in status_param.split(',') if s.strip()]
    statuses = set()
    for k in keys:
        statuses.update(STATUS_FILTER_MAP.get(k, [k]))
    return sorted(statuses)
@app.route('/admin/all_works')
@login_required
@roles_required('admin', 'director', 'payments', 'office','finance')
def all_works_report():
    today = date.today()
    coordinators = User.query.filter(
        User.role.in_(['coordinator', 'director']),
        User.is_active == True
    ).order_by(User.full_name).all()
    coordinator_names = sorted(
        {c.full_name for c in coordinators} | set(_get_other_coord_names())
    )
    doc_staff_list = User.query.filter(
        User.role.in_(['documents', 'documents_k', 'office']),
        User.is_active == True
    ).order_by(User.full_name).all()
    return render_template('all_works_report.html',
        current_year=today.year, current_month=today.month,
        coordinator_names=coordinator_names,
        doc_staff_list=doc_staff_list,
        can_see_commission=_can_see_commission())
@app.route('/admin/all_works/preview_data')
@login_required
@roles_required('admin', 'director', 'payments', 'office','finance')
def all_works_preview_data():
    project_type_filter  = request.args.get('project_type', 'All')
    work_category_filter = request.args.get('work_category', 'All')
    status_filter        = request.args.get('status', 'All')
    amount_filter        = request.args.get('amount_filter', 'All')
    payment_stage_filter = request.args.get('payment_stage', 'All')
    coordinator_filter   = _clean(request.args.get('coordinator', 'All'), 120) or 'All'
    doc_staff_filter     = _clean(request.args.get('doc_staff', 'All'), 10) or 'All'
    excess_filter        = request.args.get('excess', 'All')
    search               = _clean(request.args.get('q', ''), 100)
    month = request.args.get('month', type=int)
    year  = request.args.get('year', type=int)
    want_cancelled = 'Cancelled' in [s.strip() for s in status_filter.split(',')]

    projects = _get_all_works_projects(
        project_type_filter, work_category_filter, status_filter, month, year,
        amount_filter, search, payment_stage_filter, coordinator_filter,
        excess_filter, doc_staff_filter=doc_staff_filter,
        include_cancelled=want_cancelled)

    count_set = _get_all_works_projects(
        project_type_filter, work_category_filter, 'All', month, year,
        amount_filter, search, payment_stage_filter, coordinator_filter,
        excess_filter, doc_staff_filter=doc_staff_filter,
        include_cancelled=True)

    live      = [p for p in projects if p.status not in ('Cancelled', 'OnHold')]
    collected = sum(p.effective_collected for p in live)
    pending   = sum(p.pending_amount for p in live)

    active_count    = sum(1 for p in projects if p.status == 'InProgress')
    delayed_count   = sum(1 for p in count_set if p.status == 'Delayed')
    closed_count    = sum(1 for p in count_set if p.status in ('Closed','Completed'))
    onhold_count    = sum(1 for p in count_set if p.status == 'OnHold')
    cancelled_count = sum(1 for p in count_set if p.status == 'Cancelled')
    grand_total     = len(count_set)

    def _kw(v):
        return f'{v:g}' if v is not None else '—'

    show_comm = _can_see_commission()

    def _to_dict(p):
        bg, fg = STATUS_COLORS_HTML.get(p.status, ('#fff', '#000'))
        is_loan = (p.project_type == 'Loan')
        instalments = p.bank_instalments if is_loan else {}
        excess, discounted = _project_excess_discount(p)
        d = {
            'code':          p.project_code,
            'customer':      p.customer.name,
            'phone':         p.customer.phone or '—',
            'place':         p.customer.place or '—',
            'sub_co':        p.customer.sub_co or '—',
            'type':          p.project_type,
            'subtype':       p.project_subtype or '—',
            'inverter_kw':   _kw(p.inverter_capacity_kw),
            'panel_kw':      _kw(p.panel_capacity_kw),
            'roof':          p.roof_type_display,
            'work_category': p.work_category,
            'status':        p.status,
            'status_bg':     bg,
            'status_fg':     fg,
            'total_receivable': _inr_fmt(p.total_receivable),
            'collected':     _inr_fmt(p.effective_collected),
            'pending':       _inr_fmt(p.pending_amount),
            'first_payment':  ('First'  in instalments) if is_loan else None,
            'second_payment': ('Second' in instalments) if is_loan else None,
            'excess':        _inr_fmt(excess) if excess > 0.01 else '—',
            'discounted':    _inr_fmt(discounted) if discounted > 0.01 else '—',
            'coordinator':   p.coordinator.full_name if p.coordinator else (p.coordinator_name or '—'),
            'doc_staff':     p.doc_staff.full_name if p.doc_staff else '—',
            'created':       p.created_at.strftime('%d %b %Y'),
            'panel_brand':    _brands(p)[0],
            'inverter_brand': _brands(p)[1],
        }
        if show_comm:
            c = _project_commission_total(p)
            d['commission'] = _inr_fmt(c) if c > 0.01 else '—'
            d['commission_due'] = _inr_fmt(_suggested_commission(p))
        return d

    kpis = {
        'Active (In Progress)':    active_count,
        'Delayed':                 delayed_count,
        'Closed':                  closed_count,
        'On Hold':                 onhold_count,
        'Cancelled':               cancelled_count,
        'Grand Total (all works)': grand_total,
        'Collected':               _inr_fmt(collected),
        'Pending':                 _inr_fmt(pending),
    }

    return jsonify({
        'kpis': kpis,
        'projects': [_to_dict(p) for p in projects],
        'payment_stage': payment_stage_filter,
    })
@app.route('/admin/all_works/download')
@login_required
@roles_required('admin', 'director', 'payments', 'office','finance')
def all_works_download():
    project_type_filter   = request.args.get('project_type', 'All')
    work_category_filter  = request.args.get('work_category', 'All')
    status_filter           = request.args.get('status', 'All')
    amount_filter            = request.args.get('amount_filter', 'All')
    payment_stage_filter     = request.args.get('payment_stage', 'All')
    coordinator_filter       = _clean(request.args.get('coordinator', 'All'), 120) or 'All'
    doc_staff_filter         = _clean(request.args.get('doc_staff', 'All'), 10) or 'All'
    excess_filter            = request.args.get('excess', 'All')
    search                    = _clean(request.args.get('q', ''), 100)
    month = request.args.get('month', type=int)
    year  = request.args.get('year', type=int)
    want_cancelled = 'Cancelled' in [s.strip() for s in status_filter.split(',')]
    projects = _get_all_works_projects(project_type_filter, work_category_filter,
                                        status_filter, month, year, amount_filter, search,
                                        payment_stage_filter, coordinator_filter,
                                        excess_filter,
                                        doc_staff_filter=doc_staff_filter,
                                        include_cancelled=want_cancelled)

    effective_type_filter = 'Loan' if payment_stage_filter in ('FirstPending', 'SecondPending') else project_type_filter
    path = build_allworks_full_report(projects, effective_type_filter, work_category_filter,
                                       tempfile.gettempdir(), month, year, payment_stage_filter,
                                       show_commission=_can_see_commission())

    parts = ['AllWorks']
    if payment_stage_filter == 'FirstPending':
        parts.append('FirstPaymentPending')
    elif payment_stage_filter == 'SecondPending':
        parts.append('SecondPaymentPending')
    if effective_type_filter != 'All':
        parts.append(effective_type_filter)
    if work_category_filter != 'All':
        parts.append(work_category_filter)
    if status_filter != 'All':
        parts.append(status_filter)
    if amount_filter == 'Zero':
        parts.append('ZeroAmount')
    elif amount_filter == 'NonZero':
        parts.append('NonZeroAmount')
    if coordinator_filter != 'All':
        parts.append(re.sub(r'[^A-Za-z0-9]+', '', coordinator_filter))
    if doc_staff_filter == 'none':
        parts.append('UnassignedDocs')
    elif doc_staff_filter.isdigit():
        ds = db.session.get(User, int(doc_staff_filter))
        if ds:
            parts.append('Docs_' + re.sub(r'[^A-Za-z0-9]+', '', ds.full_name))
    if excess_filter != 'All':
        parts.append('ExcessPending' if excess_filter == 'Pending' else 'NoExcess')
    if month and year:
        parts.append(f'{calendar.month_abbr[month]}{year}')
    if search:
        parts.append('Search')
    fname = '_'.join(parts) + '.xlsx'

    return send_file(path, as_attachment=True, download_name=fname,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
# ── Doc staff: all-works Excel ───────────────────────────────────────────────
@app.route('/admin/docstaff_reports/download_all')
@login_required
@roles_required('admin','director','office')
def download_docstaff_report_all():
    staff_id = request.args.get('staff_id', type=int)
    if not staff_id:
        flash('Please select a staff member.', 'danger')
        return redirect(url_for('docstaff_reports'))
    staff = User.query.get_or_404(staff_id)
    if staff.role not in ('documents', 'office','documents_k'):
        flash('Selected user is not a documents or office staff member.', 'danger')
        return redirect(url_for('docstaff_reports'))
    projects = Project.query.filter_by(doc_staff_id=staff_id).all()
    path = build_allworks_docstaff_report(staff, projects, tempfile.gettempdir())
    return send_file(path, as_attachment=True,
        download_name=f'AllWorks_Docs_{staff.username}.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ── Coordinator: JSON preview (shared by monthly + all-works) ─────────────────
@app.route('/admin/coordinator_reports/preview_data')
@login_required
@roles_required('admin','director','payments','office','finance')
def coordinator_report_preview_data():
    coord_id   = request.args.get('coordinator_id', type=int)
    coord_name = request.args.get('coordinator_name', '').strip()
    month      = request.args.get('month', type=int)
    year       = request.args.get('year',  type=int)

    if not (coord_id or coord_name):
        return jsonify({'error': 'Missing coordinator'}), 400

    label, coordinator, all_projects = _resolve_coord_projects(coord_id, coord_name)

    if month and year:
        month_start = date(year, month, 1)
        month_end = date(year, month, calendar.monthrange(year, month)[1])
        projects  = [p for p in all_projects
                     if month_start <= p.created_at.date() <= month_end and p.status != 'Cancelled']
    else:
        projects = [p for p in all_projects if p.status != 'Cancelled']

    total_val = sum(float(p.total_amount    or 0) for p in projects)
    collected = sum(float(p.collected_amount or 0) for p in projects)
    pending   = sum(p.pending_amount for p in projects)
    active    = [p for p in projects if p.status in ('InProgress', 'Delayed', 'Lead', 'OnHold')]
    completed = [p for p in projects if p.status in ('Completed', 'Closed')]

    return jsonify({
        'kpis': {
            'Total':     len(projects),
            'Active':    len(active),
            'Completed': len(completed),
            'Value':     _inr_fmt(total_val),
            'Collected': _inr_fmt(collected),
            'Pending':   _inr_fmt(pending),
        },
        'projects': [_project_to_dict_coord(p)
                     for p in sorted(projects, key=lambda x: x.created_at, reverse=True)],
    })


# ── Doc staff: JSON preview (shared by monthly + all-works) ──────────────────
@app.route('/admin/docstaff_reports/preview_data')
@login_required
@roles_required('admin','director','office')
def docstaff_report_preview_data():
    staff_id = request.args.get('staff_id', type=int)
    month    = request.args.get('month', type=int)
    year     = request.args.get('year',  type=int)
    if not staff_id:
        return jsonify({'error': 'Missing staff_id'}), 400
 
    staff        = User.query.get_or_404(staff_id)
    all_projects = Project.query.filter_by(doc_staff_id=staff_id).all()
 
    if month and year:
        month_start = date(year, month, 1)
        month_end = date(year, month, calendar.monthrange(year, month)[1])
        projects  = [p for p in all_projects
                     if month_start <= p.created_at.date() <= month_end and p.status != 'Cancelled']
    else:
        projects = [p for p in all_projects if p.status != 'Cancelled']
    feas_done       = sum(1 for p in projects if _doc_done(p, 'Feasibility Receipt'))
    cd_done         = sum(1 for p in projects if _doc_done(p, 'CD Payment Receipt'))
    conn_done       = sum(1 for p in projects if _doc_done(p, 'KSEB Connection'))
    warr_done       = sum(1 for p in projects if _doc_done(p, 'Warranty Card'))
    completed       = [p for p in projects if p.status in ('Completed', 'Closed')]
    inprog          = [p for p in projects if p.status == 'InProgress']
    total_work_amt  = sum(float(p.total_amount or 0) for p in projects)
 
    return jsonify({
        'kpis': {
            'Total':       len(projects),
            'Completed':   len(completed),
            'In Progress': len(inprog),
            'Work Amount': _inr_fmt(total_work_amt),
            'Feasibility': feas_done,
            'CD Payment':  cd_done,
            'KSEB Conn.':  conn_done,
            'Warranty':    warr_done,
        },
        'projects': [_project_to_dict_docstaff(p)
                     for p in sorted(projects, key=lambda x: x.created_at, reverse=True)],
    })


# ── Coordinator: printable HTML ───────────────────────────────────────────────
@app.route('/admin/coordinator_reports/print')
@login_required
@roles_required('admin','director','payments','office','finance')
def print_coordinator_report():
    coord_id   = request.args.get('coordinator_id', type=int)
    coord_name = request.args.get('coordinator_name', '').strip()
    month      = request.args.get('month', type=int)
    year       = request.args.get('year',  type=int)

    if not (coord_id or coord_name):
        flash('Missing coordinator.', 'danger')
        return redirect(url_for('coordinator_reports'))

    label, coordinator, all_projects = _resolve_coord_projects(coord_id, coord_name)

    if month and year:
        month_start = date(year, month, 1)
        month_end = date(year, month, calendar.monthrange(year, month)[1])
        projects  = [p for p in all_projects
                     if month_start <= p.created_at.date() <= month_end and p.status != 'Cancelled']
        period    = f'{calendar.month_name[month]} {year}'
    else:
        projects = [p for p in all_projects if p.status != 'Cancelled']
        period   = 'All Works'

    projects   = sorted(projects, key=lambda x: x.created_at, reverse=True)
    total_val  = sum(float(p.total_amount    or 0) for p in projects)
    total_coll = sum(float(p.collected_amount or 0) for p in projects)
    total_pend = sum(p.pending_amount for p in projects)

    return render_template('print_coordinator_report.html',
        coordinator=coordinator,
        projects=projects,
        period=period,
        total_val=total_val,
        total_coll=total_coll,
        total_pend=total_pend,
        generated=date.today().strftime('%d %b %Y'),
    )

# ── Doc staff: printable HTML ─────────────────────────────────────────────────
@app.route('/admin/docstaff_reports/print')
@login_required
@roles_required('admin','director','office')
def print_docstaff_report():
    staff_id = request.args.get('staff_id', type=int)
    month    = request.args.get('month', type=int)
    year     = request.args.get('year',  type=int)
    if not staff_id:
        flash('Missing staff member.', 'danger')
        return redirect(url_for('docstaff_reports'))
 
    staff        = User.query.get_or_404(staff_id)
    all_projects = Project.query.filter_by(doc_staff_id=staff_id).all()
 
    if month and year:
        month_start = date(year, month, 1)
        month_end = date(year, month, calendar.monthrange(year, month)[1])
        projects  = [p for p in all_projects
                     if month_start <= p.created_at.date() <= month_end and p.status != 'Cancelled']
        period    = f'{calendar.month_name[month]} {year}'
    else:
        projects = [p for p in all_projects if p.status != 'Cancelled']
        period   = 'All Works'
 
    projects  = sorted(projects, key=lambda x: x.created_at, reverse=True)
    feas_done = sum(1 for p in projects if _doc_done(p, 'Feasibility Receipt'))
    cd_done   = sum(1 for p in projects if _doc_done(p, 'CD Payment Receipt'))
    conn_done = sum(1 for p in projects if _doc_done(p, 'KSEB Connection'))
    mnre_done = sum(1 for p in projects if _doc_done(p, 'MNRE'))
 
    return render_template('print_docstaff_report.html',
        staff=staff,
        projects=projects,
        period=period,
        feas_done=feas_done,
        cd_done=cd_done,
        conn_done=conn_done,
        mnre_done=mnre_done,
        doc_done=_doc_done,
        generated=date.today().strftime('%d %b %Y'),
    )
from flask import abort
from io import BytesIO
@app.route('/coordinator/my_report')
@login_required
def coordinator_my_report():
    if current_user.role not in ('coordinator','director'):
        abort(403)
    now = datetime.now()
    return render_template('coordinator_my_report.html',
        current_month=now.month,
        current_year=now.year)


@app.route('/coordinator/my_report/preview_data')
@login_required
def coordinator_my_report_preview():
    if current_user.role not in ('coordinator','director'):
        abort(403)
    month = request.args.get('month', type=int)
    year  = request.args.get('year',  type=int)

    all_projects = Project.query.filter_by(coordinator_id=current_user.id).all()
    if month and year:
        month_start = date(year, month, 1)
        month_end = date(year, month, calendar.monthrange(year, month)[1])
        projects  = [p for p in all_projects
                     if month_start <= p.created_at.date() <= month_end and p.status != 'Cancelled']
    else:
        projects = [p for p in all_projects if p.status != 'Cancelled']
    total_val = sum(float(p.total_amount    or 0) for p in projects)
    collected = sum(float(p.collected_amount or 0) for p in projects)
    pending   = sum(p.pending_amount for p in projects)
    active    = [p for p in projects if p.status in ('InProgress','Delayed','Lead','OnHold')]
    completed = [p for p in projects if p.status in ('Completed','Closed')]

    return jsonify({
        'kpis': {
            'Total':     len(projects),
            'Active':    len(active),
            'Completed': len(completed),
            'Value':     _inr_fmt(total_val),
            'Collected': _inr_fmt(collected),
            'Pending':   _inr_fmt(pending),
        },
        'projects': [_project_to_dict_coord(p)
                     for p in sorted(projects, key=lambda x: x.created_at, reverse=True)],
    })

@app.route('/coordinator/my_report/download')
@login_required
def coordinator_my_report_download():
    if current_user.role not in ('coordinator','director'):
        abort(403)
    coord = User.query.get_or_404(current_user.id)
    month = request.args.get('month', type=int)
    year  = request.args.get('year',  type=int)
    if not all([month, year]) or not (1 <= month <= 12):
        flash('Invalid parameters.', 'danger')
        return redirect(url_for('coordinator_my_report'))
    projects = Project.query.filter_by(coordinator_id=current_user.id).all()
    path = build_coordinator_monthly_report(coord, projects, year, month, tempfile.gettempdir())
    return send_file(path, as_attachment=True,
        download_name=f"report_{coord.full_name.replace(' ','_')}_{year}_{month:02d}.xlsx",
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/coordinator/my_report/download_all')
@login_required
def coordinator_my_report_download_all():
    if current_user.role not in ('coordinator','director'):
        abort(403)
    coord    = User.query.get_or_404(current_user.id)
    projects = Project.query.filter_by(coordinator_id=current_user.id).all()
    path     = build_allworks_coordinator_report(coord, projects, tempfile.gettempdir())
    return send_file(path, as_attachment=True,
        download_name=f"AllWorks_{coord.username}.xlsx",
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/coordinator/my_report/print')
@login_required
def coordinator_my_report_print():
    coord    = User.query.get_or_404(current_user.id)
    month    = request.args.get('month', type=int)
    year     = request.args.get('year',  type=int)
    projects = Project.query.filter_by(coordinator_id=current_user.id).all()

    if month and year:
        month_start = date(year, month, 1)
        month_end = date(year, month, calendar.monthrange(year, month)[1])
        projects  = [p for p in projects
                     if month_start <= p.created_at.date() <= month_end and p.status != 'Cancelled']
        period    = f'{calendar.month_name[month]} {year}'
    else:
        projects = [p for p in projects if p.status != 'Cancelled']
        period   = 'All Works'

    projects   = sorted(projects, key=lambda x: x.created_at, reverse=True)
    total_val  = sum(float(p.total_amount    or 0) for p in projects)
    total_coll = sum(float(p.collected_amount or 0) for p in projects)
    total_pend = sum(p.pending_amount for p in projects)

    return render_template('print_coordinator_report.html',
        coordinator=coord,
        projects=projects,
        period=period,
        total_val=total_val,
        total_coll=total_coll,
        total_pend=total_pend,
        generated=datetime.now().strftime('%d %b %Y, %I:%M %p'))
from solar_app_software.job_card_excel import build_job_card

@app.route('/job_card')
@login_required
def job_card_page():
    query = _clean(request.args.get('q', ''), 100)
    proj  = None

    if query:
        from sqlalchemy.orm import joinedload
        opts = [
            joinedload(Project.connection_details),
            joinedload(Project.loan_detail),
            joinedload(Project.panel_details),
            joinedload(Project.subsidy),
            joinedload(Project.onsite_progress),
            joinedload(Project.documents),
            joinedload(Project.expenses),
            joinedload(Project.coordinator),
            joinedload(Project.doc_staff),
            joinedload(Project.kseb_task),
        ]
        base = Project.query.options(*opts)
        if current_user.role == 'documents_k':
            base = base.filter(Project.doc_staff_id == current_user.id)

        proj = base.filter_by(project_code=query).first()
        if not proj:
            proj = (base
                    .join(Customer)
                    .filter(Customer.name.ilike(f'%{query}%'))
                    .order_by(Project.updated_at.desc())
                    .first())

    now = datetime.utcnow().strftime('%d-%m-%Y')
    return render_template('job_card.html', proj=proj, query=query, now=now)
 
@app.route('/api/job_card_search')
@login_required
@limiter.limit('60 per minute')
def api_job_card_search():
    q = _clean(request.args.get('q', ''), 80)
    if len(q) < 2:
        return jsonify([])

    query = (Project.query
             .join(Customer)
             .filter(
                 Customer.name.ilike(f'%{q}%') |
                 Project.project_code.ilike(f'%{q}%')
             ))
    if current_user.role == 'documents_k':
        query = query.filter(Project.doc_staff_id == current_user.id)

    results = query.order_by(Project.updated_at.desc()).limit(10).all()

    return jsonify([{
        'code':  p.project_code,
        'name':  p.customer.name,
        'stage': p.stage,
        'status': p.status,
        'kw':    float(p.inverter_capacity_kw),
    } for p in results])

@app.route('/projects/<int:pid>/job_card/download')
@login_required
def download_job_card(pid):
    from solar_app_software.job_card_excel import build_job_card
    from sqlalchemy.orm import joinedload
    import tempfile

    proj = (Project.query
            .options(
                joinedload(Project.connection_details),
                joinedload(Project.loan_detail),
                joinedload(Project.panel_details),
                joinedload(Project.subsidy),
                joinedload(Project.onsite_progress),
                joinedload(Project.documents),
                joinedload(Project.expenses),
                joinedload(Project.coordinator),
                joinedload(Project.doc_staff),
                joinedload(Project.kseb_task),
                joinedload(Project.assignments).joinedload(WorkerAssignment.worker),
            )
            .filter_by(id=pid)
            .first_or_404())
    if current_user.role == 'documents_k' and proj.doc_staff_id != current_user.id:
        flash('This project is not assigned to you.', 'danger')
        return redirect(url_for('job_card_page'))
    path = build_job_card(
        project=proj,
        output_path=os.path.join(
            tempfile.gettempdir(),
            f'JobCard_{proj.project_code}.xlsx'
        )
    )
    return send_file(
        path,
        as_attachment=True,
        download_name=f'JobCard_{proj.project_code}.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
@app.route('/admin/service_records/clear_all', methods=['POST'])
@login_required
@roles_required('admin')
def clear_all_service_records():
    count = ServiceRecord.query.delete()
    db.session.commit()
    log_action(0, f'All service records cleared by {current_user.full_name}: {count} deleted') if count else None
    flash(f'{count} service record(s) deleted. Only payment-completed projects will get fresh schedules from now on.', 'warning')
    return redirect(url_for('service_management'))
# ─────────────────────────────────────────────────────────────────────────────
# DAY BOOK
# ─────────────────────────────────────────────────────────────────────────────
DAYBOOK_ROLES = ('admin', 'finance')


def _parse_daybook_date(v):
    if v is None or v == '':
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    for fmt in ('%d-%b-%y', '%d-%b-%Y', '%d-%m-%Y', '%d/%m/%Y',
                '%d/%m/%y', '%d-%m-%y', '%Y-%m-%d'):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None

def _parse_daybook_date(v):
    if v is None or v == '':
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    for fmt in ('%d-%b-%y', '%d-%b-%Y', '%d-%m-%Y', '%d/%m/%Y',
                '%d/%m/%y', '%d-%m-%y', '%Y-%m-%d'):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None
def _daybook_amount(v):
    if v is None or v == '':
        return 0.0
    if isinstance(v, (int, float)):
        return round(abs(float(v)), 2)
    s = str(v).strip().replace(',', '')
    s = re.sub(r'\s*(Dr|Cr)\.?$', '', s, flags=re.I)
    try:
        return round(abs(float(s)), 2)
    except ValueError:
        return 0.0


def _daybook_text(v, maxlen=255):
    if v is None:
        return None
    if isinstance(v, float):
        v = int(v) if v.is_integer() else v
    return str(v).strip()[:maxlen] or None


def _daybook_qty(v):
    if v is None or v == '':
        return None
    if isinstance(v, (int, float)):
        return f'{float(v):.2f}'
    return str(v).strip()[:50] or None


def _parse_daybook_excel(stream, fallback_date=None):
    """Reads either Day Book layout. `fallback_date` is used only for the new
    layout when the file itself carries no date."""
    grids = _load_daybook_grids(stream)
 
    rows = []
    for _, sheet_rows in grids:                         # old Tally layout first
        parsed = _parse_tally_grid(sheet_rows)
        if parsed is not None:
            rows.extend(parsed)
    if rows:
        return rows
 
    entry_date = _find_sheet_date(grids) or fallback_date
    if not entry_date:
        raise ValueError('This file has no date in it. Pick a date in the upload form and try again.')
    for _, sheet_rows in grids:
        rows.extend(_parse_block_grid(sheet_rows, entry_date))
    if not rows:
        raise ValueError('No entries found — expected Particulars / Vch Type / Vch No. / Debit / Credit columns.')
    return rows

    def _find(prefix):
        return next((i for i, v in enumerate(hdr) if v.startswith(prefix)), None)

    c_date, c_part = _find('date'), _find('particulars')
    c_type, c_no   = _find('vch type'), _find('vch no')
    debit_cols  = [i for i, v in enumerate(hdr) if v == 'debit amount']
    credit_cols = [i for i, v in enumerate(hdr) if v == 'credit amount']
    if not debit_cols or not credit_cols:
        raise ValueError('Could not find "Debit Amount" / "Credit Amount" columns.')

    def _cell(row, idx):
        return row[idx] if idx is not None and idx < len(row) else None

    rows, last_date = [], None
    for r in range(header_row + 1, ws.max_row + 1):
        row = ws[r]
        texts = [str(c.value).strip().lower() for c in row if c.value is not None]
        if not texts or any(t in ('inwards qty', 'outwards qty') for t in texts):
            continue

        d = _parse_daybook_date(_cell(row, c_date))
        if d:
            last_date = d
        particulars = _daybook_text(_cell(row, c_part))
        if not particulars or particulars.lower().startswith('grand total') or not last_date:
            continue

        rows.append({
            'entry_date':   last_date,
            'particulars':  particulars,
            'vch_type':     _daybook_text(_cell(row, c_type), 50),
            'vch_no':       _daybook_text(_cell(row, c_no), 50),
            'debit':        _daybook_amount(_cell(row, debit_cols[0])),
            'credit':       _daybook_amount(_cell(row, credit_cols[0])),
            'inwards_qty':  _daybook_qty(_cell(row, debit_cols[1])) if len(debit_cols) > 1 else None,
            'outwards_qty': _daybook_qty(_cell(row, credit_cols[1])) if len(credit_cols) > 1 else None,
        })
    return rows


def _daybook_key(d, particulars, vch_type, vch_no, debit, credit):
    return (d, (particulars or '').lower(), (vch_type or '').lower(),
            vch_no or '', round(float(debit or 0), 2), round(float(credit or 0), 2))

def _find_sheet_date(grids):
    """New-format files carry the date as text (e.g. '29/09/26') near the top of
    the Sale&Purchase sheet. Look through the first few rows of every sheet."""
    for _, rows in grids:
        for row in rows[:6]:
            for v in row:
                if v is None:
                    continue
                if isinstance(v, (datetime, date)) or re.fullmatch(r'\s*\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\s*', str(v)):
                    d = _parse_daybook_date(v)
                    if d:
                        return d
    return None

def _parse_tally_grid(rows):
    """Old format: one sheet with a Date column. Returns None if this sheet isn't that format."""
    header_row, hdr = None, []
    for i, row in enumerate(rows[:40]):
        vals = [str(c).strip().lower() if c is not None else '' for c in row]
        if 'particulars' in vals and any(v.startswith('date') for v in vals):
            header_row, hdr = i, vals
            break
    if header_row is None:
        return None
 
    def _find(prefix):
        return next((i for i, v in enumerate(hdr) if v.startswith(prefix)), None)
 
    c_date, c_part = _find('date'), _find('particulars')
    c_type, c_no = _find('vch type'), _find('vch no')
    debit_cols = [i for i, v in enumerate(hdr) if v == 'debit amount']
    credit_cols = [i for i, v in enumerate(hdr) if v == 'credit amount']
    if not debit_cols or not credit_cols:
        raise ValueError('Could not find "Debit Amount" / "Credit Amount" columns.')
 
    out, last_date = [], None
    for row in rows[header_row + 1:]:
        texts = [str(c).strip().lower() for c in row if c is not None]
        if not texts or any(t in ('inwards qty', 'outwards qty') for t in texts):
            continue
        d = _parse_daybook_date(_cell(row, c_date))
        if d:
            last_date = d
        particulars = _daybook_text(_cell(row, c_part))
        if not particulars or particulars.lower().startswith('grand total') or not last_date:
            continue
        out.append({
            'entry_date':   last_date,
            'particulars':  particulars,
            'vch_type':     _daybook_text(_cell(row, c_type), 50),
            'vch_no':       _daybook_text(_cell(row, c_no), 50),
            'debit':        _daybook_amount(_cell(row, debit_cols[0])),
            'credit':       _daybook_amount(_cell(row, credit_cols[0])),
            'inwards_qty':  _daybook_qty(_cell(row, debit_cols[1])) if len(debit_cols) > 1 else None,
            'outwards_qty': _daybook_qty(_cell(row, credit_cols[1])) if len(credit_cols) > 1 else None,
        })
    return out
 
 
_SKIP_NAMES = ('opening balance', 'closing balance', 'total', 'total:', 'grand total')
 
 
def _parse_block_grid(rows, entry_date):
    """New format: sheets made of one or more side-by-side blocks, each headed by
    Particulars | Vch Type | Vch No. | Debit | Credit (e.g. Cash, Bank, Sales, Purchase).
    Section titles, opening/closing balances and total rows are skipped."""
    out, blocks = [], []
    for row in rows:
        vals = [str(c).strip().lower() if c is not None else '' for c in row]
 
        if 'particulars' in vals:                       # (re)build column map from header row
            starts = [i for i, v in enumerate(vals) if v == 'particulars']
            blocks = []
            for n, s in enumerate(starts):
                end = starts[n + 1] if n + 1 < len(starts) else len(vals)
                m = {'part': s}
                for i in range(s + 1, end):
                    v = vals[i]
                    if v.startswith('vch type'):
                        m['type'] = i
                    elif v.startswith('vch no'):
                        m['no'] = i
                    elif v.startswith('debit'):
                        m['debit'] = i
                    elif v.startswith('credit'):
                        m['credit'] = i
                blocks.append(m)
            continue
 
        for m in blocks:
            particulars = _daybook_text(_cell(row, m['part']))
            if not particulars or particulars.strip().lower() in _SKIP_NAMES:
                continue
            vch_type = _daybook_text(_cell(row, m.get('type')), 50)
            vch_no = _daybook_text(_cell(row, m.get('no')), 50)
            if not vch_type and not vch_no:             # section titles like "B2B SALE", "CASH"
                continue
            out.append({
                'entry_date':   entry_date,
                'particulars':  particulars,
                'vch_type':     vch_type,
                'vch_no':       vch_no,
                'debit':        _daybook_amount(_cell(row, m.get('debit'))),
                'credit':       _daybook_amount(_cell(row, m.get('credit'))),
                'inwards_qty':  None,
                'outwards_qty': None,
            })
    return out
@app.route('/daybook')
@login_required
@roles_required(*DAYBOOK_ROLES)
def daybook():
    date_str = _clean(request.args.get('date', ''), 10)
    target = date.today()
    if date_str:
        try:
            target = date.fromisoformat(date_str)
        except ValueError:
            flash('Invalid date.', 'warning')
    search = _clean(request.args.get('q', ''), 100)

    q = DayBookEntry.query.filter_by(entry_date=target)
    if search:
        q = q.filter(DayBookEntry.particulars.ilike(f'%{search}%') |
                     DayBookEntry.vch_no.ilike(f'%{search}%') |
                     DayBookEntry.vch_type.ilike(f'%{search}%'))
    entries = q.order_by(DayBookEntry.id).all()

    photos = (DayBookPhoto.query.filter_by(entry_date=target)
              .options(joinedload(DayBookPhoto.uploader))
              .order_by(DayBookPhoto.uploaded_at).all())

    total_debit  = sum(float(e.debit or 0) for e in entries)
    total_credit = sum(float(e.credit or 0) for e in entries)

    recent_dates = (db.session.query(DayBookEntry.entry_date, func.count(DayBookEntry.id))
                    .group_by(DayBookEntry.entry_date)
                    .order_by(DayBookEntry.entry_date.desc())
                    .limit(10).all())

    return render_template('daybook.html', entries=entries, photos=photos, target=target,
                           prev_date=target - timedelta(days=1),
                           next_date=target + timedelta(days=1),
                           search=search, total_debit=total_debit,
                           total_credit=total_credit, recent_dates=recent_dates)

@app.route('/daybook/upload', methods=['POST'])
@login_required
@roles_required(*DAYBOOK_ROLES)
@limiter.limit('20 per minute')
def daybook_upload():
    file = request.files.get('daybook_file')
    if not file or not file.filename:
        flash('Please choose an Excel file.', 'danger')
        return redirect(url_for('daybook'))
    if os.path.splitext(file.filename)[1].lower() not in ('.xlsx', '.xlsm', '.xls'):
        flash('Only .xlsx / .xls files are supported.', 'danger')
        return redirect(url_for('daybook'))

    fallback = _parse_daybook_date(request.form.get('entry_date'))
    try:
        rows = _parse_daybook_excel(file.stream, fallback_date=fallback)
    except Exception as e:
        flash(f'Could not read the file: {e}', 'danger')
        return redirect(url_for('daybook'))

    if not rows:
        flash('No entries found in the file.', 'warning')
        return redirect(url_for('daybook'))

    dates = {r['entry_date'] for r in rows}
    existing = {
        _daybook_key(e.entry_date, e.particulars, e.vch_type, e.vch_no, e.debit, e.credit)
        for e in DayBookEntry.query.filter(DayBookEntry.entry_date.in_(dates)).all()
    }

    added = skipped = 0
    for r in rows:
        key = _daybook_key(r['entry_date'], r['particulars'], r['vch_type'],
                           r['vch_no'], r['debit'], r['credit'])
        if key in existing:
            skipped += 1
            continue
        existing.add(key)
        db.session.add(DayBookEntry(**r, source='Upload',
                                    created_by=current_user.id, updated_by=current_user.id))
        added += 1
    db.session.commit()

    msg = f'{added} entr{"y" if added == 1 else "ies"} imported.'
    if skipped:
        msg += f' {skipped} duplicate(s) skipped.'
    flash(msg, 'success' if added else 'warning')
    return redirect(url_for('daybook', date=max(dates).isoformat()))


@app.route('/daybook/add', methods=['POST'])
@login_required
@roles_required(*DAYBOOK_ROLES)
def daybook_add():
    d = _parse_daybook_date(request.form.get('entry_date'))
    particulars = _clean(request.form.get('particulars', ''), 255)
    if not d or not particulars:
        flash('Date and particulars are required.', 'danger')
        return redirect(url_for('daybook'))
    db.session.add(DayBookEntry(
        entry_date=d, particulars=particulars,
        vch_type=_clean(request.form.get('vch_type', ''), 50) or None,
        vch_no=_clean(request.form.get('vch_no', ''), 50) or None,
        debit=_safe_float(request.form.get('debit')),
        credit=_safe_float(request.form.get('credit')),
        inwards_qty=_clean(request.form.get('inwards_qty', ''), 50) or None,
        outwards_qty=_clean(request.form.get('outwards_qty', ''), 50) or None,
        source='Manual', created_by=current_user.id, updated_by=current_user.id,
    ))
    db.session.commit()
    flash('Entry added.', 'success')
    return redirect(url_for('daybook', date=d.isoformat()))


@app.route('/daybook/<int:eid>/edit', methods=['POST'])
@login_required
@roles_required(*DAYBOOK_ROLES)
def daybook_edit(eid):
    e = DayBookEntry.query.get_or_404(eid)
    d = _parse_daybook_date(request.form.get('entry_date')) or e.entry_date
    particulars = _clean(request.form.get('particulars', ''), 255)
    if not particulars:
        flash('Particulars cannot be empty.', 'danger')
        return redirect(url_for('daybook', date=e.entry_date.isoformat()))
    e.entry_date   = d
    e.particulars  = particulars
    e.vch_type     = _clean(request.form.get('vch_type', ''), 50) or None
    e.vch_no       = _clean(request.form.get('vch_no', ''), 50) or None
    e.debit        = _safe_float(request.form.get('debit'))
    e.credit       = _safe_float(request.form.get('credit'))
    e.inwards_qty  = _clean(request.form.get('inwards_qty', ''), 50) or None
    e.outwards_qty = _clean(request.form.get('outwards_qty', ''), 50) or None
    e.updated_by   = current_user.id
    db.session.commit()
    flash('Entry updated.', 'success')
    return redirect(url_for('daybook', date=d.isoformat()))


@app.route('/daybook/<int:eid>/delete', methods=['POST'])
@login_required
@roles_required(*DAYBOOK_ROLES)
def daybook_delete(eid):
    e = DayBookEntry.query.get_or_404(eid)
    d = e.entry_date
    db.session.delete(e)
    db.session.commit()
    flash('Entry deleted.', 'warning')
    return redirect(url_for('daybook', date=d.isoformat()))
DAYBOOK_PHOTO_DIR = os.environ.get(
    'DAYBOOK_PHOTO_DIR',
    os.path.join(BASE_DIR, 'private_uploads', 'daybook_photos')
)
DAYBOOK_PHOTO_EXTS = ('.jpg', '.jpeg', '.png', '.webp')
DAYBOOK_PHOTO_MAX_MB = 10


@app.route('/daybook/photos/upload', methods=['POST'])
@login_required
@roles_required(*DAYBOOK_ROLES)
@limiter.limit('20 per minute')
def daybook_photo_upload():
    d = _parse_daybook_date(request.form.get('entry_date'))
    if not d:
        flash('Invalid date.', 'danger')
        return redirect(url_for('daybook'))

    files = [f for f in request.files.getlist('photos') if f and f.filename]
    if not files:
        flash('Please choose at least one photo.', 'danger')
        return redirect(url_for('daybook', date=d.isoformat()))

    caption = _clean(request.form.get('caption', ''), 200) or None
    os.makedirs(DAYBOOK_PHOTO_DIR, exist_ok=True)

    saved = skipped = 0
    for f in files:
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in DAYBOOK_PHOTO_EXTS:
            skipped += 1
            continue
        f.stream.seek(0, os.SEEK_END)
        size = f.stream.tell()
        f.stream.seek(0)
        if size > DAYBOOK_PHOTO_MAX_MB * 1024 * 1024:
            skipped += 1
            continue

        fname = f'daybook_{d.isoformat()}_{uuid.uuid4().hex[:12]}{ext}'
        fpath = os.path.join(DAYBOOK_PHOTO_DIR, fname)
        f.save(fpath)
        db.session.add(DayBookPhoto(
            entry_date=d, photo_path=fpath,
            original_name=_clean(f.filename, 200),
            caption=caption, uploaded_by=current_user.id,
        ))
        saved += 1
    db.session.commit()

    if saved:
        msg = f'{saved} photo(s) uploaded.'
        if skipped:
            msg += f' {skipped} skipped (only JPG/PNG/WEBP up to {DAYBOOK_PHOTO_MAX_MB} MB).'
        flash(msg, 'success')
    else:
        flash(f'No photos uploaded. Only JPG/PNG/WEBP up to {DAYBOOK_PHOTO_MAX_MB} MB are allowed.', 'danger')
    return redirect(url_for('daybook', date=d.isoformat()))


@app.route('/daybook/photos/<int:photo_id>')
@login_required
@roles_required(*DAYBOOK_ROLES)
def daybook_photo_view(photo_id):
    photo = DayBookPhoto.query.get_or_404(photo_id)
    if not os.path.isfile(photo.photo_path):
        abort(404)
    return send_file(photo.photo_path)


@app.route('/daybook/photos/<int:photo_id>/download')
@login_required
@roles_required(*DAYBOOK_ROLES)
def daybook_photo_download(photo_id):
    photo = DayBookPhoto.query.get_or_404(photo_id)
    if not os.path.isfile(photo.photo_path):
        abort(404)
    ext = os.path.splitext(photo.photo_path)[1]
    return send_file(photo.photo_path, as_attachment=True,
                     download_name=f'DayBook_{photo.entry_date.isoformat()}_{photo.id}{ext}')


@app.route('/daybook/photos/<int:photo_id>/delete', methods=['POST'])
@login_required
@roles_required(*DAYBOOK_ROLES)
def daybook_photo_delete(photo_id):
    photo = DayBookPhoto.query.get_or_404(photo_id)
    d = photo.entry_date
    if os.path.isfile(photo.photo_path):
        try:
            os.remove(photo.photo_path)
        except OSError:
            pass
    db.session.delete(photo)
    db.session.commit()
    flash('Photo deleted.', 'warning')
    return redirect(url_for('daybook', date=d.isoformat()))

def build_daybook_excel(entries, target, output_dir='/tmp'):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Day Book'
    _page_setup(ws)

    titles = [
        ('Power On Plus Solar Solutions', C_HEADER_BG, C_HEADER_FG, 14, False),
        ('Day Book', C_SUBHDR_BG, C_HEADER_FG, 11, False),
        (f'For {target.strftime("%d-%b-%y")}', C_ALT_BG, '444444', 10, True),
    ]
    for r, (txt, bg_c, fg_c, sz, italic) in enumerate(titles, 1):
        ws.merge_cells(f'A{r}:H{r}')
        c = ws[f'A{r}']
        c.value = txt
        c.font  = _font(bold=not italic, color=fg_c, size=sz, italic=italic)
        c.fill  = _fill(bg_c)
        c.alignment = _center()
    ws.row_dimensions[1].height = 28
    ws.row_dimensions[2].height = 22

    for col, h in enumerate(['Date', 'Particulars', 'Vch Type', 'Vch No.',
                             'Debit Amount', 'Credit Amount', 'Debit Amount', 'Credit Amount'], 1):
        _style_header_cell(ws.cell(5, col), h)
    for col, h in enumerate(['', '', '', '', '', '', 'Inwards Qty', 'Outwards Qty'], 1):
        _style_header_cell(ws.cell(6, col), h, bg=C_SUBHDR_BG)
    ws.freeze_panes = 'A7'

    row = 7
    for i, e in enumerate(entries):
        bg = C_ALT_BG if i % 2 == 0 else 'FFFFFF'
        vals = [e.entry_date.strftime('%d-%b-%y'), e.particulars, e.vch_type or '', e.vch_no or '',
                float(e.debit or 0) or None, float(e.credit or 0) or None,
                e.inwards_qty or '', e.outwards_qty or '']
        fmts = [None, None, None, None, '#,##0.00', '#,##0.00', None, None]
        aligns = ['center', 'left', 'left', 'center', 'right', 'right', 'right', 'right']
        for col, (val, fmt, aln) in enumerate(zip(vals, fmts, aligns), 1):
            _style_data_cell(ws.cell(row, col), val, bg=bg, align=aln, number_fmt=fmt)
        ws.row_dimensions[row].height = 17
        row += 1

    total_d = sum(float(e.debit or 0) for e in entries)
    total_c = sum(float(e.credit or 0) for e in entries)
    for col in range(1, 9):
        cell = ws.cell(row, col)
        if col == 2:
            _style_data_cell(cell, f'Total — {len(entries)} entries', bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True)
        elif col == 5:
            _style_data_cell(cell, total_d, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='right', number_fmt='#,##0.00')
        elif col == 6:
            _style_data_cell(cell, total_c, bg=C_TOTAL_BG, fg=C_TOTAL_FG, bold=True, align='right', number_fmt='#,##0.00')
        else:
            cell.fill = _fill(C_TOTAL_BG)
            cell.border = _border()

    for i, w in enumerate([13, 38, 14, 10, 16, 16, 14, 14], 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    path = os.path.join(output_dir, f'DayBook_{target.isoformat()}.xlsx')
    wb.save(path)
    return path


@app.route('/daybook/download')
@login_required
@roles_required(*DAYBOOK_ROLES)
def daybook_download():
    try:
        target = date.fromisoformat(_clean(request.args.get('date', ''), 10))
    except ValueError:
        flash('Invalid date.', 'danger')
        return redirect(url_for('daybook'))
    entries = (DayBookEntry.query.filter_by(entry_date=target)
               .order_by(DayBookEntry.id).all())
    path = build_daybook_excel(entries, target, tempfile.gettempdir())
    return send_file(path, as_attachment=True,
        download_name=f'DayBook_{target.isoformat()}.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
# ─────────────────────────────────────────────────────────────────────────────
# DB INIT & SEED
# ─────────────────────────────────────────────────────────────────────────────

# def seed_db():
#     if User.query.count() == 0:
#         roles_data = [
#             ('admin',   'admin@poweronplus.in',  'Admin User',    'admin',       'Admin@12345'),
#             ('anita',   'anita@poweronplus.in',  'Anita Nair',    'coordinator', 'Coord@12345'),
#             ('vinod',   'vinod@poweronplus.in',  'Vinod Menon',   'coordinator', 'Coord@12345'),
#             ('sreeja',  'sreeja@poweronplus.in', 'Sreeja K',      'documents',   'Docs@12345'),
#             ('priya',   'priya@poweronplus.in',  'Priya Das',     'documents',   'Docs@12345'),
#             ('rajan',   'pay@poweronplus.in',    'Rajan P',       'payments',    'Pay@12345'),
#             ('suresh',  'onsite@poweronplus.in', 'Suresh K',      'onsite',      'Site@12345'),
#             ('appteam', 'app@poweronplus.in',    'App Team Lead', 'appinstall',  'App@12345'),
#         ]
#         for uname, email, fname, role, pwd in roles_data:
#             u = User(username=uname, email=email, full_name=fname, role=role)
#             u.set_password(pwd)   # hashed via scrypt
#             db.session.add(u)

#         workers_data = [
#             ('Arun K', '9845001111', 'Panel Installation', 1200),
#             ('Biju M', '9845002222', 'Electrical Work',    1200),
#             ('Cijo P', '9845003333', 'Structural Work',    1200),
#         ]
#         for name, phone, skill, rate in workers_data:
#             db.session.add(Worker(name=name, phone=phone, skill=skill, rate_per_day=rate))
#         db.session.commit()
#         print('✓ Database seeded with default users and workers.')

#     if DocumentStage.query.count() == 0:
#         seed_stages = [
#             ('Customer KYC',        'always',    'ID Proof,Pass Book,Electricity Bill',              0),
#             ('Bank / Loan file',    'loan_self', 'GEO Tag Photo,Bank Stamp Paper,Bank File',         1),
#             ('Feasibility',         'always',    'Feasibility Receipt',                              2),
#             ('KSEB filing',         'always',    'KSEB Stamp Paper,B-Class Licence,KSEB File',       3),
#             ('Inspection & conn.',  'always',    'Inspection,CD Payment Receipt,KSEB Connection',    4),
#             ('Subsidy',             'dcr',       'Subsidy Request,Subsidy Redeem',                   5),
#             ('Project closure',     'always',    'Payment Completion,Warranty Card,App Installation',6),
#         ]
#         for name, cond, docs, order in seed_stages:
#             db.session.add(DocumentStage(name=name, condition=cond, docs=docs, sort_order=order))
#         db.session.commit()
#         print('Document stages seeded.')


@app.cli.command('mark_delayed')
def mark_delayed():
    cutoff = datetime.utcnow() - timedelta(days=180)
    stale  = Project.query.filter(Project.status == 'InProgress', Project.created_at <= cutoff).all()
    for proj in stale:
        proj.status = 'Delayed'
    db.session.commit()
    print(f'✓ Marked {len(stale)} project(s) as Delayed.')

import hashlib
import smtplib
import threading
from email.message import EmailMessage
from itsdangerous import URLSafeTimedSerializer, BadSignature   # ships with Flask
 
RESET_TOKEN_MAX_AGE = 3600                                       # seconds
REGISTRATION_ROLES  = [r for r in VALID_ROLES if r != 'admin']   # admins are made from Users, not here
 
 
class RegistrationRequest(db.Model):
    __tablename__ = 'registration_requests'
    id            = db.Column(db.Integer, primary_key=True)
    full_name     = db.Column(db.String(120), nullable=False)
    username      = db.Column(db.String(80),  nullable=False, index=True)
    email         = db.Column(db.String(120), nullable=True)
    phone         = db.Column(db.String(20),  nullable=True)
    password_hash = db.Column(db.String(512), nullable=False)
    note          = db.Column(db.String(300), nullable=True)
    status        = db.Column(db.Enum('Pending', 'Approved', 'Rejected'),
                              nullable=False, default='Pending', index=True)
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)
    reviewed_by   = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    reviewed_at   = db.Column(db.DateTime, nullable=True)
    review_note   = db.Column(db.String(300), nullable=True)
    reviewer      = db.relationship('User', foreign_keys=[reviewed_by])
 
 
# ── Helpers ──────────────────────────────────────────────────────────────────
def _real_email(u):
    return u.email if u.email and not u.email.endswith('@noemail.local') else None
 
 
def _smtp_configured():
    return bool(os.environ.get('SMTP_HOST'))
 
 
_INSECURE_DEV_KEY = 'solar-dev-only-insecure-key-change-me'   # same constant as the fallback in app.py
 
 
def _secret_key_is_safe():
    return app.config['SECRET_KEY'] != _INSECURE_DEV_KEY
 
 
def _public_url(endpoint, **values):
    """Links that go out by email must point at a host a normal browser can open.
    The app subdomain (DESKTOP_HOST) rejects requests without the desktop key, so:
      - PUBLIC_BASE_URL set  -> always use it
      - otherwise            -> use the request host, unless that is DESKTOP_HOST
    Returns None when no safe link can be built; callers must handle that."""
    base = os.environ.get('PUBLIC_BASE_URL', '').rstrip('/')
    if base:
        return base + url_for(endpoint, **values)
    if (request.host or '').split(':', 1)[0].lower() == DESKTOP_HOST:
        app.logger.warning('PUBLIC_BASE_URL is not set and the request came via the desktop host; '
                           'not building an emailed link.')
        return None
    return url_for(endpoint, _external=True, **values)
 
 
def _send_email(to, subject, body):
    """Fire-and-forget so the response time doesn't depend on the mail server."""
    if not to or not _smtp_configured():
        return False
 
    def _worker():
        try:
            msg = EmailMessage()
            msg['Subject'] = subject
            msg['From'] = os.environ.get('MAIL_FROM') or os.environ.get('SMTP_USER', '')
            msg['To'] = to
            msg.set_content(body)
            with smtplib.SMTP(os.environ['SMTP_HOST'],
                              int(os.environ.get('SMTP_PORT', '587')), timeout=10) as s:
                s.starttls()
                if os.environ.get('SMTP_USER'):
                    s.login(os.environ['SMTP_USER'], os.environ.get('SMTP_PASSWORD', ''))
                s.send_message(msg)
        except Exception as ex:
            app.logger.error('Email send failed: %r', ex)
 
    threading.Thread(target=_worker, daemon=True).start()
    return True
 
 
def _reset_serializer():
    return URLSafeTimedSerializer(app.config['SECRET_KEY'], salt='password-reset')
 
 
def _pw_fingerprint(u):
    # Changes whenever the password changes, so a reset link works exactly once.
    return hashlib.sha256((u.password or '').encode()).hexdigest()[:16]
 
 
def make_reset_token(u):
    return _reset_serializer().dumps({'u': u.id, 'f': _pw_fingerprint(u)})
 
 
def load_reset_user(token):
    if not _secret_key_is_safe():
        return None
    try:
        data = _reset_serializer().loads(token, max_age=RESET_TOKEN_MAX_AGE)
    except BadSignature:            # also covers SignatureExpired
        return None
    if not isinstance(data, dict):
        return None
    u = db.session.get(User, data.get('u'))
    if not u or u.is_deleted or not u.is_active or u.status != 'active':
        return None
    if not secrets.compare_digest(str(data.get('f', '')), _pw_fingerprint(u)):
        return None
    return u
 
 
def _admins():
    return User.query.filter_by(role='admin', is_active=True, is_deleted=False).all()
 
 
def _notify_admins_reset_request(u):
    """No email on file (or SMTP not set up): tell admins so they can reset by hand."""
    since = datetime.utcnow() - timedelta(hours=12)
    target = url_for('admin_change_password', user_id=u.id)
    contact = u.phone or _real_email(u) or 'no contact on file'
    for admin in _admins():
        already = Notification.query.filter(
            Notification.user_id == admin.id,
            Notification.notif_type == 'password_reset',
            Notification.is_read == False,
            Notification.created_at >= since,
            Notification.message.like(f'%({u.username})%'),
        ).first()
        if already:
            continue
        db.session.add(Notification(
            user_id=admin.id, project_id=None, notif_type='password_reset',
            message=f'{u.full_name} ({u.username}) asked for a password reset. Contact: {contact}.'[:255],
            action_url=target,
        ))
        send_push_notification(admin.id, 'Password reset requested',
                               f'{u.full_name} needs a password reset.', url=target)
    db.session.commit()
 
 
# ── Forgot / reset password ──────────────────────────────────────────────────
@app.route('/forgot_password', methods=['GET', 'POST'])
@limiter.limit('5 per hour; 3 per minute', methods=['POST'])
def forgot_password():
    if current_user.is_authenticated:
        return redirect(url_for('change_password'))
 
    if request.method == 'POST':
        ident = _clean(request.form.get('identifier', ''), 120).lower()
        if ident:
            matches = User.query.filter(
                User.is_deleted == False, User.is_active == True,
                db.or_(User.username == ident, db.func.lower(User.email) == ident),
            ).all()
            if len(matches) == 1:
                u = matches[0]
                email = _real_email(u)
                link = None
                if email and _smtp_configured() and _secret_key_is_safe():
                    link = _public_url('reset_password', token=make_reset_token(u))
                if link:
                    _send_email(
                        email, 'Reset your Power On Plus password',
                        f'Hi {u.full_name},\n\n'
                        f'Use this link to choose a new password. It works once and expires in 1 hour:\n\n'
                        f'{link}\n\n'
                        f"If you didn't ask for this, ignore this email — your password stays the same.\n")
                else:
                    # No email, no SMTP, unsafe key, or no browser-safe host: an admin resets it by hand.
                    _notify_admins_reset_request(u)
            elif len(matches) > 1:
                app.logger.warning('Password reset: %r matched %d accounts, skipped', ident, len(matches))
 
        # Same answer whether or not an account matched — don't reveal who has one.
        flash("If we found an account, reset instructions are on their way. "
              "If nothing arrives within a few minutes, contact your admin.", 'info')
        return redirect(url_for('login'))
 
    return render_template('forgot_password.html')
 
 
@app.route('/reset_password/<token>', methods=['GET', 'POST'])
@limiter.limit('10 per minute')
def reset_password(token):
    u = load_reset_user(token)
    if not u:
        flash('This reset link is invalid or has expired. Request a new one.', 'danger')
        return redirect(url_for('forgot_password'))
 
    if request.method == 'POST':
        new_pw     = request.form.get('new_password', '')
        confirm_pw = request.form.get('confirm_password', '')
        errors = _validate_password(new_pw)
        if new_pw != confirm_pw:
            flash('The two passwords do not match.', 'danger')
        elif errors:
            flash(f'Password must contain: {", ".join(errors)}.', 'danger')
        else:
            u.set_password(new_pw)
            u.must_change_password = False
            u.reset_login_attempts()
            db.session.commit()
            flash('Password updated. Sign in with your new password.', 'success')
            return redirect(url_for('login'))
 
    return render_template('reset_password.html', token=token, username=u.username)
 
 
# ── Self-registration (goes to an admin for approval) ────────────────────────
@app.route('/register', methods=['GET', 'POST'])
@limiter.limit('5 per hour', methods=['POST'])
def register():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
 
    if request.method == 'POST':
        sent_msg = 'Request sent. An admin will review it — you can sign in once it is approved.'
        if request.form.get('website'):                 # honeypot: bots fill this in
            flash(sent_msg, 'success')
            return redirect(url_for('login'))
 
        full_name = _clean(request.form.get('full_name', ''), 120)
        username  = _clean(request.form.get('username', ''), 80).lower()
        email     = _clean(request.form.get('email', ''), 120).lower()
        phone_raw = _clean(request.form.get('phone', ''), 20)
        phone     = _clean_phone(phone_raw)
        password  = request.form.get('password', '')
        confirm   = request.form.get('confirm_password', '')
        note      = _clean(request.form.get('note', ''), 300) or None
 
        err = None
        if not full_name:
            err = 'Full name is required.'
        elif not re.match(r'^[a-z0-9_]+$', username):
            err = 'Username may contain only lowercase letters, digits and underscores.'
        elif not email and not phone:
            err = 'Add an email address or a phone number.'
        elif email and not _validate_email_format(email):
            err = 'Enter a valid email address.'
        elif phone_raw and (len(phone) != 10 or not _validate_phone(phone)):
            err = 'Enter a valid 10-digit phone number.'
        elif password != confirm:
            err = 'The two passwords do not match.'
        else:
            pw_errors = _validate_password(password)
            if pw_errors:
                err = f'Password must contain: {", ".join(pw_errors)}.'
 
        if not err:
            taken = (
                User.query.filter_by(username=username).first()
                or RegistrationRequest.query.filter_by(username=username, status='Pending').first()
                or (phone and (User.query.filter_by(phone=phone).first()
                               or RegistrationRequest.query.filter_by(phone=phone, status='Pending').first()))
            )
            if taken:
                err = 'That username or phone number is already registered or waiting for approval. Ask an admin for help.'
 
        if err:
            flash(err, 'danger')
            return render_template('register.html', form=request.form)
 
        db.session.add(RegistrationRequest(
            full_name=full_name, username=username,
            email=email or None, phone=phone or None,
            password_hash=generate_password_hash(password, method='scrypt'),
            note=note,
        ))
        target = url_for('admin_registrations')
        for admin in _admins():
            db.session.add(Notification(
                user_id=admin.id, project_id=None, notif_type='registration',
                message=f'{full_name} ({username}) requested access. Review and assign a role.'[:255],
                action_url=target,
            ))
            send_push_notification(admin.id, 'New access request', f'{full_name} requested access.', url=target)
        db.session.commit()
        flash(sent_msg, 'success')
        return redirect(url_for('login'))
 
    return render_template('register.html', form={})
 
 
# ── Admin: review access requests ────────────────────────────────────────────
@app.route('/admin/registrations')
@login_required
@roles_required('admin')
def admin_registrations():
    pending = (RegistrationRequest.query.filter_by(status='Pending')
               .order_by(RegistrationRequest.created_at).all())
    recent = (RegistrationRequest.query.filter(RegistrationRequest.status != 'Pending')
              .order_by(RegistrationRequest.reviewed_at.desc()).limit(20).all())
    return render_template('admin_registrations.html', pending=pending, recent=recent,
                           roles=REGISTRATION_ROLES)
 
 
@app.route('/admin/registrations/<int:rid>/approve', methods=['POST'])
@login_required
@roles_required('admin')
def approve_registration(rid):
    r = RegistrationRequest.query.get_or_404(rid)
    if r.status != 'Pending':
        flash('This request was already reviewed.', 'warning')
        return redirect(url_for('admin_registrations'))
 
    role = request.form.get('role', '')
    if role not in REGISTRATION_ROLES:
        flash('Choose a role before approving.', 'danger')
        return redirect(url_for('admin_registrations'))
 
    # Re-check: someone may have taken the username/phone since the request was made.
    if (User.query.filter_by(username=r.username).first()
            or (r.phone and User.query.filter_by(phone=r.phone).first())):
        flash('That username or phone number is now in use. Reject this request instead.', 'danger')
        return redirect(url_for('admin_registrations'))
 
    u = User(
        username=r.username,
        email=r.email or f'{r.username}@noemail.local',
        phone=r.phone or None,
        full_name=r.full_name,
        role=role,
        password=r.password_hash,            # already hashed with scrypt
        must_change_password=False,          # they chose this password themselves
    )
    db.session.add(u)
    r.status      = 'Approved'
    r.reviewed_by = current_user.id
    r.reviewed_at = datetime.utcnow()
    db.session.commit()
 
    if r.email:
        login_link = _public_url('login')
        _send_email(r.email, 'Your Power On Plus account is ready',
                    f'Hi {r.full_name},\n\nYour account is approved. '
                    f'Sign in with the username "{r.username}" and the password you chose.'
                    + (f'\n\n{login_link}\n' if login_link else '\n'))
    flash(f'{r.full_name} approved as {role}.', 'success')
    return redirect(url_for('admin_registrations'))
 
 
@app.route('/admin/registrations/<int:rid>/reject', methods=['POST'])
@login_required
@roles_required('admin')
def reject_registration(rid):
    r = RegistrationRequest.query.get_or_404(rid)
    if r.status != 'Pending':
        flash('This request was already reviewed.', 'warning')
        return redirect(url_for('admin_registrations'))
    r.status      = 'Rejected'
    r.reviewed_by = current_user.id
    r.reviewed_at = datetime.utcnow()
    r.review_note = _clean(request.form.get('reason', ''), 300) or None
    db.session.commit()
    flash(f'Request from {r.full_name} rejected.', 'warning')
    return redirect(url_for('admin_registrations'))
if __name__ == '__main__':
    with app.app_context():
        db.create_all()
        # seed_db()
    
    debug = os.environ.get('FLASK_ENV') != 'production'
    app.run(debug=debug, port=5000)



