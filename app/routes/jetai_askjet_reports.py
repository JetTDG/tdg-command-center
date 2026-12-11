"""Signed, Admin-scoped JetAI transaction and pending reports."""
import hashlib
import hmac
import json
import os
import re
import time
from datetime import datetime, timezone
from flask import Blueprint, jsonify, request
from sqlalchemy import func
from app import db
from app.models import Agent, Transaction, User
from app.routes.auth import ADMIN_EMAILS

bp=Blueprint("jetai_askjet_reports",__name__)
_EMAIL=re.compile(r"^[^\s@]{1,100}@[^\s@]{1,150}$")
_NONCE=re.compile(r"^[a-f0-9]{32}$")

@bp.post('/api/jetai/reports/company-transactions')
def company_transactions():
    """Search current operational records, with complete match count and pages."""
    if request.content_length is None or request.content_length > 2048:
        return jsonify(error='invalid_request'), 413
    key = os.environ.get('JETAI_REPORT_SERVICE_KEY', '')
    tenant = os.environ.get('JETAI_TDG_ORG_PUBLIC_ID', '')
    if len(key) < 32 or not tenant:
        return jsonify(error='unavailable'), 503
    raw = request.get_data(cache=False)
    expected = 'sha256=' + hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(request.headers.get('X-JetAI-Signature', ''), expected):
        return jsonify(error='unauthorized'), 401
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return jsonify(error='invalid_request'), 400
    if type(data) is not dict or set(data) != {'version','tenant','email','metric','timestamp','nonce','query','offset'}:
        return jsonify(error='invalid_request'), 400
    if type(data['version']) is not int or data['version'] != 1 or data['tenant'] != tenant or data['metric'] != 'company_transactions':
        return jsonify(error='not_available'), 403
    email, stamp, nonce, query, offset = (data[k] for k in ('email','timestamp','nonce','query','offset'))
    if (type(email) is not str or not _EMAIL.fullmatch(email) or email != email.strip().lower()
        or type(stamp) is not int or abs(time.time()-stamp)>60
        or type(nonce) is not str or not _NONCE.fullmatch(nonce)
        or type(query) is not str or not query.strip() or len(query)>256 or any(ord(c)<32 for c in query)
        or type(offset) is not int or not 0<=offset<10000000):
        return jsonify(error='invalid_request'), 400
    if email not in ADMIN_EMAILS:
        return jsonify(error='not_available'), 403
    users=User.query.filter(func.lower(User.email)==email).limit(2).all()
    if len(users)!=1 or users[0].role!='admin' or not users[0].is_active:
        return jsonify(error='not_available'), 403
    recent=query.strip().casefold() in ('recent transactions','latest transactions','all transactions')
    tokens=[] if recent else re.findall(r'[a-z0-9]+',query.casefold())
    if not tokens and not recent:
        return jsonify(error='invalid_request'), 400
    tokens=[t[:-1] if len(t)>3 and t.endswith('s') else t for t in tokens]
    # Parameterized prefix matching over token boundaries, not SQL from chat.
    def searchable(column):
        value=func.lower(func.coalesce(column,''))
        for punctuation in ',.-/()':value=func.replace(value,punctuation,' ')
        return ' '+value
    from sqlalchemy import or_
    address,agent=searchable(Transaction.address),searchable(Agent.name)
    filters=[Transaction.archived.is_(False)]
    filters.extend(or_(address.like('% '+token+'%'),agent.like('% '+token+'%')) for token in tokens)
    base=db.session.query(Transaction.id,Transaction.address,Agent.name,Transaction.transaction_type,
        Transaction.status,Transaction.under_contract_date,Transaction.projected_close_date,
        Transaction.close_date,Transaction.sale_price,Transaction.list_price).outerjoin(Agent,Transaction.agent_id==Agent.id).filter(*filters)
    total=base.count()
    matches=base.order_by(Transaction.created_at.desc(),Transaction.id.desc()).offset(offset).limit(10).all() if recent else base.order_by(Transaction.id.desc()).offset(offset).limit(10).all()
    next_offset=offset+len(matches) if offset+len(matches)<total else None
    result=jsonify(source='Jet Center',tenant=tenant,email=email,as_of=datetime.now(timezone.utc).isoformat(),
        total=total,offset=offset,next_offset=next_offset,truncated=next_offset is not None,ambiguous=total>1,
        rows=[dict(id=r[0],address=r[1],agent=r[2],transaction_type=r[3],current_status=r[4],
            under_contract_date=r[5].isoformat() if r[5] else None,
            projected_close_date=r[6].isoformat() if r[6] else None,
            close_date=r[7].isoformat() if r[7] else None,sale_price=r[8],list_price=r[9]) for r in matches])
    result.headers['Cache-Control']='no-store'
    result.headers['X-Content-Type-Options']='nosniff'
    return result


@bp.post('/api/jetai/reports/company-pending-count')
def company_pending_count():
    key = os.environ.get('JETAI_REPORT_SERVICE_KEY', '')
    tenant = os.environ.get('JETAI_TDG_ORG_PUBLIC_ID', '')
    raw = request.get_data(cache=False)
    signature = request.headers.get('X-JetAI-Signature', '')
    if not key or len(key) < 32 or not tenant or len(raw) > 1024 or not raw:
        return jsonify(error='unavailable'), 503
    expected = 'sha256=' + hmac.new(key.encode('utf-8'), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return jsonify(error='unauthorized'), 401
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return jsonify(error='invalid_request'), 400
    if not isinstance(payload, dict) or set(payload) != {'version', 'tenant', 'email', 'metric', 'timestamp', 'nonce'}:
        return jsonify(error='invalid_request'), 400
    if payload['version'] != 1 or payload['metric'] != 'company_pending_count' or payload['tenant'] != tenant:
        return jsonify(error='not_available'), 403
    timestamp, nonce, email = payload['timestamp'], payload['nonce'], payload['email']
    if (isinstance(timestamp, bool) or not isinstance(timestamp, int) or abs(time.time() - timestamp) > 60
            or not isinstance(nonce, str) or not _NONCE.fullmatch(nonce)
            or not isinstance(email, str) or not _EMAIL.fullmatch(email)
            or email != email.strip().lower()):
        return jsonify(error='invalid_request'), 400
    # The code allowlist can revoke access before the next Google login updates
    # the persisted role. This endpoint must be stricter than a stale session.
    if email not in ADMIN_EMAILS:
        return jsonify(error='not_available'), 403
    users = User.query.filter(func.lower(User.email) == email).limit(2).all()
    if len(users) != 1 or users[0].role != 'admin' or not users[0].is_active:
        return jsonify(error='not_available'), 403
    current = Transaction.query.filter_by(status='Pending', archived=False).count()
    dated = Transaction.query.filter(
        Transaction.status == 'Pending', Transaction.archived.is_(False),
        Transaction.projected_close_date.isnot(None),
        db.extract('year', Transaction.projected_close_date) == datetime.now(timezone.utc).year,
    ).count()
    undated = Transaction.query.filter_by(status='Pending', archived=False, projected_close_date=None).count()
    return jsonify({
        'count': current, 'dashboard_year_count': dated,
        'missing_projected_close_date': undated,
        'year': datetime.now(timezone.utc).year,
        'as_of': datetime.now(timezone.utc).isoformat(),
        'source': 'Jet Center',
        'definition': 'Non-archived transactions with status Pending',
    })


@bp.post('/api/jetai/reports/company-pending-details')
def company_pending_details():
    """Bounded current Pending rows with the count endpoint's exact membership rule."""
    if request.content_length is None or request.content_length > 1024:
        return jsonify(error='invalid_request'), 413
    key = os.environ.get('JETAI_REPORT_SERVICE_KEY', '')
    tenant = os.environ.get('JETAI_TDG_ORG_PUBLIC_ID', '')
    raw = request.get_data(cache=False)
    if not key or len(key) < 32 or not tenant:
        return jsonify(error='unavailable'), 503
    if not raw or len(raw) > 1024:
        return jsonify(error='invalid_request'), 413
    signature = request.headers.get('X-JetAI-Signature', '')
    expected = 'sha256=' + hmac.new(key.encode('utf-8'), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return jsonify(error='unauthorized'), 401
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return jsonify(error='invalid_request'), 400
    if type(payload) is not dict or set(payload) != {
        'version', 'tenant', 'email', 'metric', 'limit', 'timestamp', 'nonce'
    }:
        return jsonify(error='invalid_request'), 400
    if (type(payload['version']) is not int or payload['version'] != 1
            or payload['metric'] != 'company_pending_details' or payload['tenant'] != tenant):
        return jsonify(error='not_available'), 403
    timestamp, nonce, email, limit = (payload['timestamp'], payload['nonce'],
                                       payload['email'], payload['limit'])
    if (type(timestamp) is not int or abs(time.time() - timestamp) > 60
            or type(nonce) is not str or not _NONCE.fullmatch(nonce)
            or type(email) is not str or not _EMAIL.fullmatch(email)
            or email != email.strip().lower()
            or type(limit) is not int or not 1 <= limit <= 50):
        return jsonify(error='invalid_request'), 400
    if email not in ADMIN_EMAILS:
        return jsonify(error='not_available'), 403
    users = User.query.filter(func.lower(User.email) == email).limit(2).all()
    if len(users) != 1 or users[0].role != 'admin' or not users[0].is_active:
        return jsonify(error='not_available'), 403
    # Match company_pending_count: duplicate imports are included; only status
    # and archived state determine membership. Project columns, never models.
    filters = (Transaction.status == 'Pending', Transaction.archived.is_(False))
    total = Transaction.query.filter(*filters).count()
    matches = (db.session.query(Transaction.id, Transaction.address, Agent.name,
                                Transaction.transaction_type, Transaction.status,
                                Transaction.under_contract_date, Transaction.projected_close_date,
                                Transaction.close_date, Transaction.sale_price, Transaction.list_price)
               .outerjoin(Agent, Transaction.agent_id == Agent.id)
               .filter(*filters).order_by(Transaction.id.desc()).limit(limit).all())
    response = jsonify({
        'total': total, 'limit': limit, 'truncated': total > len(matches),
        'source': 'Jet Center', 'definition': 'Non-archived transactions with status Pending',
        'as_of': datetime.now(timezone.utc).isoformat(),
        'rows': [{
            'id': row[0], 'address': row[1], 'agent': row[2],
            'transaction_type': row[3], 'current_status': row[4],
            'under_contract_date': row[5].isoformat() if row[5] else None,
            'projected_close_date': row[6].isoformat() if row[6] else None,
            'close_date': row[7].isoformat() if row[7] else None,
            'sale_price': row[8], 'list_price': row[9],
        } for row in matches],
    })
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

