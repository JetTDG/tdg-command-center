"""Signed, leadership-only canonical monthly closing counts from Jet Center."""
import hashlib
import hmac
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone

from flask import Blueprint, jsonify, request
from sqlalchemy import case, func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app import db
from app.models import Agent, Transaction, User
from app.routes.auth import ADMIN_EMAILS

bp = Blueprint('company_production', __name__)
_NONCE = re.compile(r'[a-f0-9]{32}\Z')
_MONTH = re.compile(r'(20\d\d)-(0[1-9]|1[0-2])\Z')
_EMAIL = re.compile(r'[^\s@]{1,100}@[^\s@]{1,150}\Z')
_FIELDS = {'version', 'tenant', 'email', 'metric', 'month', 'timestamp', 'nonce'}


class JetAIReportNonce(db.Model):
    """Shared atomic replay ledger; a migration must install this before registration."""
    __tablename__ = 'jetai_report_nonces'
    tenant = db.Column(db.String(128), primary_key=True)
    nonce = db.Column(db.String(32), primary_key=True)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False, index=True)


def _deny(code, status):
    return jsonify(error=code), status


@bp.post('/api/jetai/reports/company-production')
def company_production():
    key = os.environ.get('JETAI_REPORT_SERVICE_KEY', '')
    tenant = os.environ.get('JETAI_TDG_ORG_PUBLIC_ID', '')
    if len(key) < 32 or not tenant:
        return _deny('unavailable', 503)
    if request.content_length is None or not 0 < request.content_length <= 1024:
        return _deny('invalid_request', 413)
    raw = request.get_data(cache=False)
    if not raw or len(raw) > 1024:
        return _deny('invalid_request', 413)
    signature = 'sha256=' + hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(request.headers.get('X-JetAI-Signature', ''), signature):
        return _deny('unauthorized', 401)
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        return _deny('invalid_request', 400)
    if type(data) is not dict or set(data) != _FIELDS:
        return _deny('invalid_request', 400)
    if type(data['version']) is not int or data['version'] != 1 or data['metric'] != 'company_production':
        return _deny('invalid_request', 400)
    if data['tenant'] != tenant:
        return _deny('not_available', 403)
    email, stamp, nonce, month = (data[k] for k in ('email', 'timestamp', 'nonce', 'month'))
    if (type(email) is not str or not _EMAIL.fullmatch(email) or email != email.strip().lower()
            or type(nonce) is not str or not _NONCE.fullmatch(nonce)
            or type(stamp) is not int or abs(time.time() - stamp) > 60):
        return _deny('unauthorized', 401)
    if type(month) is not str or not _MONTH.fullmatch(month):
        return _deny('invalid_request', 400)
    year, number = map(int, month.split('-'))
    start = date(year, number, 1)
    end = date(year + (number == 12), number % 12 + 1, 1)
    # No future months and at most five years of historical reporting.
    now = datetime.now(timezone.utc)
    if start > now.date().replace(day=1) or year < now.year - 5:
        return _deny('invalid_request', 400)
    if email not in ADMIN_EMAILS:
        return _deny('not_available', 403)
    users = User.query.filter(func.lower(User.email) == email).limit(2).all()
    if len(users) != 1 or users[0].role != 'admin' or not users[0].is_active:
        return _deny('not_available', 403)
    # UNIQUE(tenant, nonce) is an atomic shared-worker guard; commit before
    # reading protected data. Database unavailable or missing table fails closed.
    try:
        # Limit request-path cleanup to 100 rows; never clear a live nonce.
        expired = (JetAIReportNonce.query.filter(JetAIReportNonce.expires_at <= now)
                   .order_by(JetAIReportNonce.expires_at).limit(100).all())
        for row in expired:
            db.session.delete(row)
        db.session.add(JetAIReportNonce(tenant=tenant, nonce=nonce,
                                       expires_at=now + timedelta(seconds=121)))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return _deny('unauthorized', 401)
    except SQLAlchemyError:
        db.session.rollback()
        return _deny('unavailable', 503)
    filters = (Transaction.status == 'Closed', Transaction.close_date >= start,
               Transaction.close_date < end,
               func.coalesce(Transaction.archived, False).is_(False),
               func.coalesce(Transaction.is_import_duplicate, False).is_(False))
    residential_sale = (Transaction.division == 'Residential') & (Transaction.transaction_type.in_(('Buyer', 'Listing')))
    # Group the same canonical rows used for both existing counts. Represent a
    # missing stored division explicitly so no closed row disappears from the sum.
    division_label = func.coalesce(Transaction.division, 'Unspecified')
    grouped = (db.session.query(division_label.label('division'),
                                func.count(Transaction.id),
                                func.coalesce(func.sum(case((residential_sale, 1), else_=0)), 0))
               .filter(*filters).group_by(division_label).order_by(division_label).all())
    by_division = [{'division': division, 'count': count} for division, count, _ in grouped]
    total = sum(bucket['count'] for bucket in by_division)
    residential = sum(sales for _, _, sales in grouped)
    # Match Jet Center's focused leaderboard: primary ID wins over the saved
    # name, then use the saved name for historical rows without an ID. A
    # coagent slot never creates a second credit for a single closing.
    agent_label = func.coalesce(Agent.name, func.nullif(func.trim(Transaction.primary_agent_name), ''), 'Unassigned')
    agent_rows = (db.session.query(Transaction.primary_agent_id, agent_label,
                                   func.count(Transaction.id))
                  .outerjoin(Agent, Transaction.primary_agent_id == Agent.id)
                  .filter(*filters).group_by(Transaction.primary_agent_id, agent_label).all())
    by_agent = [{'agent_id': agent_id, 'agent': name, 'count': count}
                for agent_id, name, count in agent_rows]
    by_agent.sort(key=lambda row: (-row['count'], row['agent'].casefold(),
                                   -1 if row['agent_id'] is None else row['agent_id']))
    response = jsonify(source='Jet Center', month=month, window_start=start.isoformat(),
                       window_end=end.isoformat(), total_closed=total,
                       residential_sales=residential, by_division=by_division,
                       by_agent=by_agent,
                       agent_attribution='One closing per canonical transaction, credited to the primary agent only; coagents are not counted; missing primary agents are Unassigned',
                       definition='Closed by actual close_date, excluding archived and import duplicate rows; residential sales are Buyer/Listing only',
                       as_of=now.isoformat())
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response
