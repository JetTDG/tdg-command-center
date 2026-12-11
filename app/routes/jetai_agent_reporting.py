"""Signed, admin-requester-bound complete agent production and scoped Pending reads."""
import hashlib
import hmac
import json
import math
import os
import re
import time
from datetime import date, datetime, timedelta, timezone

from flask import Blueprint, jsonify, request
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from app import db
from app.models import Agent, Transaction, User
from app.routes.auth import ADMIN_EMAILS
from app.routes.company_production import JetAIReportNonce
from app.transaction_metrics import recognized_volume

bp = Blueprint('jetai_agent_reporting', __name__)
_EMAIL = re.compile(r'[^\s@]{1,100}@[^\s@]{1,150}\Z')
_NONCE = re.compile(r'[a-f0-9]{32}\Z')
_ISO = re.compile(r'\d{4}-\d{2}-\d{2}\Z')

def _deny(code, status):
    return jsonify(error=code), status

def _authorize(fields, metric):
    """Return (payload, tenant, email) or a denial response; nonce shared across workers/routes."""
    key = os.environ.get('JETAI_REPORT_SERVICE_KEY', '')
    tenant = os.environ.get('JETAI_TDG_ORG_PUBLIC_ID', '')
    if len(key) < 32 or not tenant:
        return _deny('unavailable', 503)
    if request.content_length is None or not 0 < request.content_length <= 2048:
        return _deny('invalid_request', 413)
    raw = request.get_data(cache=False)
    if not raw or len(raw) > 2048:
        return _deny('invalid_request', 413)
    expected = 'sha256=' + hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(request.headers.get('X-JetAI-Signature', ''), expected):
        return _deny('unauthorized', 401)
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        return _deny('invalid_request', 400)
    if type(data) is not dict or set(data) != fields or type(data['version']) is not int or data['version'] != 1 or data['metric'] != metric:
        return _deny('invalid_request', 400)
    if data['tenant'] != tenant:
        return _deny('not_available', 403)
    email, stamp, nonce = (data[k] for k in ('email', 'timestamp', 'nonce'))
    if (type(email) is not str or not _EMAIL.fullmatch(email) or email != email.strip().lower()
        or type(stamp) is not int or abs(time.time() - stamp) > 60
        or type(nonce) is not str or not _NONCE.fullmatch(nonce)):
        return _deny('unauthorized', 401)
    if email not in ADMIN_EMAILS:
        return _deny('not_available', 403)
    users = User.query.filter(func.lower(User.email) == email).limit(2).all()
    if len(users) != 1 or users[0].role != 'admin' or not users[0].is_active:
        return _deny('not_available', 403)
    now = datetime.now(timezone.utc)
    try:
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
    return data, tenant, email

def _agent(name):
    if type(name) is not str or not name or len(name) > 100 or name != name.strip() or any(ord(c) < 32 for c in name):
        return None, _deny('invalid_request', 400)
    rows = Agent.query.filter(func.lower(Agent.name) == name.casefold()).limit(2).all()
    if len(rows) != 1:
        return None, _deny('ambiguous_agent' if rows else 'not_available', 409 if rows else 404)
    return rows[0], None

def _window(data):
    a, b = data.get('window_start'), data.get('window_end')
    if type(a) is not str or type(b) is not str or not _ISO.fullmatch(a) or not _ISO.fullmatch(b):
        return None
    try:
        start, end = date.fromisoformat(a), date.fromisoformat(b)
    except ValueError:
        return None
    if not 1 <= (end - start).days <= 366 or start > datetime.now(timezone.utc).date():
        return None
    return start, end

def _agent_slots(row, agent):
    """Allocation membership, not the transaction's legacy owner/agent_id."""
    name = agent.name.casefold()
    primary = (row.primary_agent_id == agent.id or
               (row.primary_agent_id is None and
                (row.primary_agent_name or '').strip().casefold() == name))
    return [(primary, row.primary_agent_gci)] + [
        ((slot_name or '').strip().casefold() == name, amount)
        for slot_name, amount in ((row.secondary_agent_name, row.secondary_agent_gci),
                                  (row.member3_name, row.member3_gci),
                                  (row.member4_name, row.member4_gci))]

@bp.post('/api/jetai/reports/company-production-agent')
def agent_closed_production():
    fields = {'version','tenant','email','metric','timestamp','nonce','window_start','window_end','agent'}
    checked = _authorize(fields, 'company_production')
    if type(checked) is not tuple or len(checked) != 3:
        return checked
    data, tenant, email = checked
    window = _window(data)
    if window is None:
        return _deny('invalid_request', 400)
    agent, denial = _agent(data['agent'])
    if denial:
        return denial
    start, end = window
    rows = (Transaction.query
            .filter(Transaction.status == 'Closed',
                    func.coalesce(Transaction.archived, False).is_(False),
                    func.coalesce(Transaction.is_import_duplicate, False).is_(False),
                    Transaction.close_date >= start, Transaction.close_date < end))
    units = 0
    volume = gci = fees = 0.0
    for row in rows.yield_per(1000):
        if not any(valid for valid, _ in _agent_slots(row, agent)):
            continue
        amount = recognized_volume(row.transaction_type, row.sale_price)
        values = (amount, float(row.gci or 0), float(row.transaction_fee or 0))
        if not all(math.isfinite(v) for v in values):
            return _deny('unavailable', 503)
        units += 1
        volume += values[0]
        gci += values[1]
        fees += values[2]
    response = jsonify(source='Jet Center', tenant=tenant, email=email, agent=data['agent'],
        window_start=data['window_start'], window_end=data['window_end'], units=units,
        recognized_volume=round(volume,2), commission_gci=round(gci,2),
        transaction_fees=round(fees,2), company_revenue=round(gci+fees,2), complete=True,
        definition='Closed non-archived non-import-duplicate transactions by actual close date; agent scope is matching primary, secondary, member3 or member4 allocation slot; one unit per transaction; referral volume is zero',
        as_of=datetime.now(timezone.utc).isoformat())
    response.headers['Cache-Control']='no-store'
    return response

@bp.post('/api/jetai/reports/company-financial-production')
def company_financial_production():
    """Canonical company totals; agent slots affect allocated GCI, never units."""
    fields = {'version', 'tenant', 'email', 'metric', 'timestamp', 'nonce',
              'window_start', 'window_end', 'division', 'attribution'}
    checked = _authorize(fields, 'company_financial_production')
    if type(checked) is not tuple or len(checked) != 3:
        return checked
    data, tenant, email = checked
    window = _window(data)
    if (window is None or type(data['division']) is not str
            or data['division'] not in ('*', 'Residential', 'Commercial')
            or type(data['attribution']) is not str
            or data['attribution'] not in ('primary', 'production')):
        return _deny('invalid_request', 400)
    start, end = window
    query = Transaction.query.filter(
        Transaction.status == 'Closed',
        func.coalesce(Transaction.archived, False).is_(False),
        func.coalesce(Transaction.is_import_duplicate, False).is_(False),
        Transaction.close_date >= start, Transaction.close_date < end)
    if data['division'] != '*':
        query = query.filter(Transaction.division == data['division'])
    units = missing = zero = missing_prices = 0
    volume = gci = fees = allocated = 0.0
    for row in query.yield_per(1000):
        recognized = recognized_volume(row.transaction_type, row.sale_price)
        values = (recognized, float(row.gci or 0), float(row.transaction_fee or 0))
        if not all(math.isfinite(value) for value in values):
            return _deny('unavailable', 503)
        units += 1
        missing_prices += row.sale_price is None
        volume += values[0]
        gci += values[1]
        fees += values[2]
        slots = [(row.primary_agent_id is not None or bool((row.primary_agent_name or '').strip())
                  or row.primary_agent_gci is not None, row.primary_agent_gci)]
        if data['attribution'] == 'production':
            slots.extend((bool((name or '').strip()) or amount is not None, amount)
                         for name, amount in ((row.secondary_agent_name, row.secondary_agent_gci),
                                              (row.member3_name, row.member3_gci),
                                              (row.member4_name, row.member4_gci)))
        for populated, amount in slots:
            if not populated:
                continue
            if amount is None:
                missing += 1
                continue
            value = float(amount)
            if not math.isfinite(value):
                return _deny('unavailable', 503)
            allocated += value
            zero += value == 0
    response = jsonify(
        source='Jet Center', tenant=tenant, email=email,
        window_start=data['window_start'], window_end=data['window_end'],
        division=data['division'], attribution=data['attribution'], units=units,
        recognized_volume=round(volume, 2), commission_gci=round(gci, 2),
        transaction_fees=round(fees, 2), company_revenue=round(gci + fees, 2),
        personal_earned_gci=round(allocated, 2),
        personal_gci_basis='stored_agent_allocations_not_paid',
        missing_personal_gci_slots=missing, zero_personal_gci_slots=zero,
        missing_sale_prices=missing_prices, complete=True,
        definition=('One unit and recognized volume per canonical Closed transaction by actual '
                    'close date, excluding archived and import duplicates; referral volume is zero. '
                    'Division * includes missing/other stored divisions. Attribution affects only '
                    'stored agent GCI slots: primary includes primary slot; production includes '
                    'primary, secondary, member3, member4. Missing populated slots are disclosed; '
                    'earned allocations are not paid cash.'),
        as_of=datetime.now(timezone.utc).isoformat())
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@bp.post('/api/jetai/reports/agent-financial-production')
def agent_financial_production():
    fields={'version','tenant','email','metric','timestamp','nonce','window_start','window_end',
            'agent','division','attribution'}
    checked=_authorize(fields,'agent_financial_production')
    if type(checked) is not tuple or len(checked)!=3:
        return checked
    data,tenant,email=checked
    window=_window(data)
    if window is None or data['division'] not in ('*','Residential','Commercial') or data['attribution'] not in ('primary','production'):
        return _deny('invalid_request',400)
    agent,denial=_agent(data['agent'])
    if denial:
        return denial
    start,end=window
    query=Transaction.query.filter(Transaction.status=='Closed',
          func.coalesce(Transaction.archived,False).is_(False),
          func.coalesce(Transaction.is_import_duplicate,False).is_(False),
          Transaction.close_date>=start,Transaction.close_date<end)
    if data['division']!='*':
        query=query.filter(Transaction.division==data['division'])
    units=missing=zero=0
    volume=gci=fees=personal=0.0
    for row in query.yield_per(1000):
        slots=_agent_slots(row, agent)
        matched=[amount for valid,amount in slots if valid]
        if data['attribution']=='primary' and not slots[0][0]:
            continue
        if data['attribution']=='production' and not matched:
            continue
        values=(recognized_volume(row.transaction_type,row.sale_price),float(row.gci or 0),float(row.transaction_fee or 0))
        if not all(math.isfinite(v) for v in values):
            return _deny('unavailable',503)
        units+=1;volume+=values[0];gci+=values[1];fees+=values[2]
        for amount in matched:
            if amount is None:
                missing+=1
            elif not math.isfinite(float(amount)):
                return _deny('unavailable',503)
            else:
                personal+=float(amount)
                zero+=float(amount)==0
    response=jsonify(source='Jet Center',tenant=tenant,email=email,agent=data['agent'],
        window_start=data['window_start'],window_end=data['window_end'],division=data['division'],
        attribution=data['attribution'],units=units,recognized_volume=round(volume,2),
        commission_gci=round(gci,2),transaction_fees=round(fees,2),company_revenue=round(gci+fees,2),
        personal_earned_gci=round(personal,2),personal_gci_basis='stored_agent_allocations_not_paid',
        missing_personal_gci_slots=missing,zero_personal_gci_slots=zero,complete=True,
        definition='Closed canonical transactions by actual close date; personal earned GCI sums matching stored agent allocation slots, not paid cash; missing allocation slots are reported',
        as_of=datetime.now(timezone.utc).isoformat())
    response.headers['Cache-Control']='no-store'
    return response

@bp.post('/api/jetai/reports/agent-closed-listings')
def agent_closed_listings():
    fields={'version','tenant','email','metric','timestamp','nonce','window_start','window_end','agent'}
    checked=_authorize(fields,'agent_closed_listings')
    if type(checked) is not tuple or len(checked)!=3:return checked
    data,tenant,email=checked
    window=_window(data)
    if window is None:return _deny('invalid_request',400)
    agent,denial=_agent(data['agent'])
    if denial:return denial
    start,end=window
    query=(Transaction.query.filter(Transaction.status=='Closed',
        Transaction.transaction_type.in_(('Listing','CRE Listing')),
        func.coalesce(Transaction.archived,False).is_(False),
        func.coalesce(Transaction.is_import_duplicate,False).is_(False),
        Transaction.close_date>=start,Transaction.close_date<end)
        .order_by(Transaction.id))
    by_type={'Listing':0,'CRE Listing':0}
    for row in query.yield_per(1000):
        if (row.primary_agent_id==agent.id or
            (row.primary_agent_id is None and (row.primary_agent_name or '').strip().casefold()==agent.name.casefold()) or
            any((name or '').strip().casefold()==agent.name.casefold()
                for name in (row.secondary_agent_name,row.member3_name,row.member4_name))):
            by_type[row.transaction_type]+=1
    response=jsonify(source='Jet Center',tenant=tenant,email=email,agent=data['agent'],
        window_start=data['window_start'],window_end=data['window_end'],
        count=sum(by_type.values()),by_type=by_type,complete=True,
        definition='Closed listing-side Listing or CRE Listing transactions by actual close date; distinct non-archived non-import-duplicate records with matched agent allocation slot; excludes buyer and lease representation',
        as_of=datetime.now(timezone.utc).isoformat())
    response.headers['Cache-Control']='no-store'
    return response

@bp.post('/api/jetai/reports/agent-pending')
def agent_pending():
    fields={'version','tenant','email','metric','timestamp','nonce','agent'}
    checked=_authorize(fields,'agent_pending')
    if type(checked) is not tuple or len(checked)!=3:
        return checked
    data,tenant,email=checked
    agent,denial=_agent(data['agent'])
    if denial:return denial
    # Match the Jet Center company Pending card's status/archive membership;
    # include each attributed transaction once, not one row per person-slot.
    rows=(Transaction.query.filter(Transaction.status=='Pending',Transaction.archived.is_(False))
          .order_by(Transaction.id))
    count=missing_price=0;volume=0.0
    for row in rows.yield_per(1000):
        if not (row.agent_id==agent.id or row.primary_agent_id==agent.id or
                (row.primary_agent_id is None and (row.primary_agent_name or '').strip().casefold()==agent.name.casefold()) or
                any((name or '').strip().casefold()==agent.name.casefold() for name in (row.secondary_agent_name,row.member3_name,row.member4_name))):
            continue
        count+=1
        if row.sale_price is None:missing_price+=1
        else:
            amount=recognized_volume(row.transaction_type,row.sale_price)
            if not math.isfinite(amount):return _deny('unavailable',503)
            volume+=amount
    response=jsonify(source='Jet Center',tenant=tenant,email=email,agent=data['agent'],
        status='Pending',count=count,known_volume=round(volume,2),missing_sale_prices=missing_price,
        complete=True,definition='Current non-archived Pending transactions matching agent ID or stored participant name; each transaction counted once; known volume excludes referral types and missing sale prices',
        as_of=datetime.now(timezone.utc).isoformat())
    response.headers['Cache-Control']='no-store'
    return response
