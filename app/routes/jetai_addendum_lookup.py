"""Signed, requester-bound Buyer/Seller Addendum contract-date lookup.

The HMAC authenticates JetAI transport, NOT the requested user. The source
re-resolves an active Center principal and transaction ownership on each call.
"""
import hashlib
import hmac
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

from flask import Blueprint, jsonify, request
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app import db
from app.models import Agent, Transaction, User
from app.routes.auth import ADMIN_EMAILS
from app.routes.company_production import JetAIReportNonce

bp = Blueprint('jetai_addendum_lookup', __name__)
PATH = '/api/jetai/addendum/under-contract-date'
_EMAIL = re.compile(r'[^\s@]{1,100}@[^\s@]{1,150}\Z')
_NONCE = re.compile(r'[a-f0-9]{32}\Z')
_FIELDS = {'version', 'tenant', 'email', 'timestamp', 'nonce', 'address', 'side'}
_SIDES = {'Buyer': 'Buyer', 'Seller': 'Listing'}
_TYPES = {'st': 'street', 'street': 'street', 'dr': 'drive', 'drive': 'drive',
          'rd': 'road', 'road': 'road', 'ave': 'avenue', 'avenue': 'avenue',
          'ln': 'lane', 'lane': 'lane', 'ct': 'court', 'court': 'court',
          'way': 'way', 'wy': 'way'}


def _identity(address):
    """Conservative full street, city, ZIP identity, with or without commas."""
    raw = str(address or '').strip().lower()
    parts = [part.strip() for part in raw.split(',')]
    if len(parts) >= 3:
        words = re.findall(r'[a-z0-9]+', parts[0])
        zipcode = re.search(r'\b\d{5}(?:-\d{4})?\b', parts[-1])
        city = re.findall(r'[a-z0-9]+', ' '.join(parts[1:-1]))
    elif len(parts) == 1:
        tokens = re.findall(r'[a-z0-9]+', raw)
        if len(tokens) < 6 or tokens[-2] != 'mi' or not re.fullmatch(r'\d{5}', tokens[-1]):
            return None
        prefix = tokens[:-2]
        street_end = next((i for i in range(2, len(prefix)-1) if prefix[i] in _TYPES), None)
        if street_end is None:
            return None
        words, city = prefix[:street_end+1], prefix[street_end+1:]
        zipcode = re.search(r'\b\d{5}\b', tokens[-1])
    else:
        return None
    if not zipcode or not 3 <= len(words) <= 8 or not words[0].isdigit() or words[-1] not in _TYPES or not city:
        return None
    city = ['township' if w == 'twp' else w for w in city]
    return (words[0], ' '.join([*words[1:-1], _TYPES[words[-1]]]),
            zipcode.group()[:5], ' '.join(city))


def _deny(code, status):
    response = jsonify(error=code)
    response.headers['Cache-Control'] = 'no-store'
    return response, status


@bp.post(PATH)
def lookup_contract_date():
    key = os.environ.get('JETAI_REPORT_SERVICE_KEY', '')
    tenant = os.environ.get('JETAI_TDG_ORG_PUBLIC_ID', '')
    if len(key) < 32 or not tenant:
        return _deny('unavailable', 503)
    if request.content_length is None or not 0 < request.content_length <= 2048:
        return _deny('invalid_request', 413)
    raw = request.get_data(cache=False)
    expected = 'sha256=' + hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()
    if len(raw) > 2048 or not hmac.compare_digest(
            request.headers.get('X-JetAI-Signature', ''), expected):
        return _deny('unauthorized', 401)
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return _deny('invalid_request', 400)
    if type(data) is not dict or set(data) != _FIELDS:
        return _deny('invalid_request', 400)
    email, stamp, nonce, address, side = (
        data[k] for k in ('email', 'timestamp', 'nonce', 'address', 'side'))
    if (type(data['version']) is not int or data['version'] != 1 or
        data['tenant'] != tenant or type(email) is not str or
        not _EMAIL.fullmatch(email) or email != email.strip().lower() or
        type(stamp) is not int or abs(time.time() - stamp) > 60 or
        type(nonce) is not str or not _NONCE.fullmatch(nonce) or
        type(address) is not str or not 1 <= len(address) <= 300 or
        address != address.strip() or any(ord(c) < 32 or ord(c) == 127 for c in address) or
        type(side) is not str or side not in _SIDES):
        return _deny('invalid_request', 400)
    # Do not accept a caller-supplied agent ID, role, transaction ID, or owner.
    users = User.query.filter(func.lower(User.email) == email).limit(2).all()
    if len(users) != 1 or users[0].is_active is not True:
        return _deny('not_available', 403)
    user = users[0]
    admin = user.role == 'admin' and email in ADMIN_EMAILS
    if not admin:
        if user.role != 'agent' or user.agent_id is None:
            return _deny('not_available', 403)
        agent = db.session.get(Agent, user.agent_id)
        if (agent is None or agent.status != 'Active' or not agent.name or
            (agent.email and agent.email.strip().casefold() != email)):
            return _deny('not_available', 403)
        # An ID assigned to multiple active login accounts is not a unique grant.
        if User.query.filter(User.agent_id == agent.id, User.role == 'agent',
                             User.is_active.is_(True)).limit(2).count() != 1:
            return _deny('ambiguous_agent', 409)
    elif user.role != 'admin':
        return _deny('not_available', 403)
    now = datetime.now(timezone.utc)
    try:
        for expired in (JetAIReportNonce.query.filter(JetAIReportNonce.expires_at <= now)
                        .order_by(JetAIReportNonce.expires_at).limit(100).all()):
            db.session.delete(expired)
        db.session.add(JetAIReportNonce(tenant=tenant, nonce=nonce,
                                       expires_at=now + timedelta(seconds=121)))
        db.session.commit()  # DB unique constraint provides cross-worker replay protection.
    except IntegrityError:
        db.session.rollback()
        return _deny('unauthorized', 401)
    except SQLAlchemyError:
        db.session.rollback()
        return _deny('unavailable', 503)
    # Exact normalized full-address identity, never substring/fuzzy matching.
    # A primary-agent ID is authoritative when populated; legacy agent_id is
    # admitted only when primary_agent_id is absent. No name-only/co-agent match.
    submitted = _identity(address)
    if submitted is None:
        return _deny('invalid_address', 400)
    rows = (Transaction.query.filter(
        func.lower(func.trim(Transaction.address)).like(submitted[0] + ' %'),
        Transaction.transaction_type == _SIDES[side],
        func.lower(func.trim(Transaction.status)) == 'pending',
        func.coalesce(Transaction.archived, False).is_(False),
        func.coalesce(Transaction.is_import_duplicate, False).is_(False))
        .order_by(Transaction.id).all())
    rows = [row for row in rows if _identity(row.address) == submitted]
    if not admin:
        rows = [row for row in rows if row.primary_agent_id == agent.id or
                (row.primary_agent_id is None and row.agent_id == agent.id)]
    candidates = [{'transaction_id': row.id,
                   'under_contract_date': row.under_contract_date.isoformat()
                   if row.under_contract_date else None} for row in rows]
    response = jsonify(source='Jet Center', tenant=tenant, address=address,
                       side=side, candidates=candidates, count=len(candidates),
                       ambiguous=len(candidates) > 1,
                       under_contract_date=(candidates[0]['under_contract_date']
                                            if len(candidates) == 1 else None),
                       as_of=datetime.now(timezone.utc).isoformat())
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response
