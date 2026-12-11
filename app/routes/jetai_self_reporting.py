"""Signed requester-self Jet Center aggregates; isolated candidate, not serving code."""
import hashlib
import hmac
import json
import math
import os
import re
import time
from datetime import date, datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from flask import Blueprint, jsonify, request
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from app import db
from app.models import Agent, Transaction, User, LeadGenLog, BusinessPlan, AgentConversionStats, DocEnvelope
from app.routes.company_production import JetAIReportNonce
from app.routes.jetai_agent_reporting import _agent_slots, _window

bp = Blueprint('jetai_self_reporting', __name__)
PATH = '/api/jetai/reports/self'
CAPABILITIES_PATH = '/api/jetai/reports/self-capabilities'
# Source-owned resource policy. A new resource must declare its exact wire
# arguments, explicit role and projection; no caller-provided column or filter.
RESOURCE_POLICY = {
    'general_discovery': ('agent', 'snapshot', ()),
    'general_query': ('agent', 'general', ()),
    'capabilities': ('agent', 'snapshot', ()),
    'closed_units': ('agent', 'window', ('count',)),
    'closed_listings': ('agent', 'window', ('count',)),
    'pending': ('agent', 'snapshot', ('count',)),
    'lead_activity': ('agent', 'window', ('dials', 'contacts', 'nurtures',
        'listing_appts_set', 'listing_appts_held', 'listings_signed',
        'buyer_appts_set', 'buyer_appts_held', 'buyers_signed', 'untyped_appts',
        'written_offers', 'showings', 'open_houses', 'hours')),
    'lead_activity_entries': ('agent', 'entries', ('id', 'log_date', 'lead_source',
        'dials', 'contacts', 'nurtures', 'listing_appts_set', 'listing_appts_held',
        'listings_signed', 'buyer_appts_set', 'buyer_appts_held', 'buyers_signed',
        'untyped_appts', 'written_offers', 'showings', 'open_houses', 'hours')),
    'business_plan_goals': ('agent', 'year', ('listing_unit_goal', 'buyer_unit_goal',
        'total_unit_goal', 'listing_appts_set_goal', 'buyer_appts_set_goal', 'gci_goal')),
    'conversion_stats': ('agent', 'snapshot', ('listing_appts_set', 'listing_appts_held',
        'listings_signed', 'listings_closed', 'buyer_appts_set', 'buyer_appts_held',
        'buyers_signed', 'buyers_closed')),
    'document_status': ('agent', 'snapshot', ('total','awaiting_agent_signature',
        'awaiting_client_signature','completed','voided','declined','other_or_missing')),
    'transaction_details': ('agent', 'details', ('id', 'status', 'transaction_type',
        'address', 'close_date', 'projected_close_date')),
}
_EMAIL = re.compile(r'[^\s@]{1,100}@[^\s@]{1,150}\Z')
_NONCE = re.compile(r'[a-f0-9]{32}\Z')


def _deny(code, status):
    return jsonify(error=code), status


def _signed():
    key = os.environ.get('JETAI_REPORT_SERVICE_KEY', '')
    tenant = os.environ.get('JETAI_TDG_ORG_PUBLIC_ID', '')
    if len(key) < 32 or not tenant:
        return None, _deny('unavailable', 503)
    if request.content_length is None or not 0 < request.content_length <= 2048:
        return None, _deny('invalid_request', 413)
    raw = request.get_data(cache=False)
    if not raw or len(raw) > 2048 or not hmac.compare_digest(
            request.headers.get('X-JetAI-Signature', ''),
            'sha256=' + hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()):
        return None, _deny('unauthorized', 401)
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        return None, _deny('invalid_request', 400)
    common = {'version', 'tenant', 'email', 'resource', 'timestamp', 'nonce'}
    policy = (RESOURCE_POLICY.get(data['resource']) if type(data) is dict and
              type(data.get('resource')) is str else None)
    fields = {'snapshot': common, 'window': common | {'window_start','window_end'},
              'year': common | {'year'}, 'details': common | {'status','address',
                  'date_field','window_start','window_end','page','page_size'},
              'entries': common | {'window_start','window_end','page','page_size'},
              'general': common | {'query'}}
    if (type(data) is not dict or
        policy is None or set(data) != fields[policy[1]] or
        data.get('version') != 1 or type(data.get('version')) is not int or
        data.get('tenant') != tenant or type(data.get('resource')) is not str or
        policy[0] != 'agent'):
        return None, _deny('invalid_request', 400)
    email, stamp, nonce = (data[k] for k in ('email', 'timestamp', 'nonce'))
    if (type(email) is not str or not _EMAIL.fullmatch(email) or email != email.strip().lower() or
        type(stamp) is not int or abs(time.time()-stamp) > 60 or
        type(nonce) is not str or not _NONCE.fullmatch(nonce) or
        (policy[1] == 'window' and _window(data) is None) or
        (policy[1] == 'entries' and (_window(data) is None or
            type(data['page']) is not int or not 1 <= data['page'] <= 100 or
            type(data['page_size']) is not int or not 1 <= data['page_size'] <= 15)) or
        (policy[1] == 'details' and not _valid_details(data)) or
        (policy[1] == 'year' and (type(data['year']) is not int or
            not 2020 <= data['year'] <= datetime.now(timezone.utc).year + 1))):
        return None, _deny('invalid_request', 400)
    # A current-year question must not silently include future-dated records.
    if policy[1] in ('window','entries') and _window(data)[1] > datetime.now(ZoneInfo('America/Detroit')).date() + timedelta(days=1):
        return None, _deny('invalid_request', 400)
    if policy[1] == 'details' and data['window_end'] is not None:
        today = datetime.now(ZoneInfo('America/Detroit')).date()
        last = date.fromisoformat(data['window_end'])
        limit = today + timedelta(days=731) if data['date_field'] == 'projected_close_date' else today + timedelta(days=1)
        if last > limit:
            return None, _deny('invalid_request', 400)
    users = User.query.filter(func.lower(User.email) == email).limit(2).all()
    if (len(users) != 1 or users[0].role != 'agent' or users[0].is_active is not True or
            not users[0].agent_id):
        return None, _deny('not_available', 403)
    agent = db.session.get(Agent, users[0].agent_id)
    if (agent is None or agent.status != 'Active' or
            not agent.name or not agent.name.strip() or
            (agent.email and agent.email.strip().casefold() != email)):
        return None, _deny('not_available', 403)
    # An agent ID shared by two active login principals is not a unique
    # requester-to-agent grant, even if one login matches Agent.email.
    if User.query.filter(User.agent_id == agent.id, User.role == 'agent',
                         User.is_active.is_(True)).limit(2).count() != 1:
        return None, _deny('ambiguous_agent', 409)
    # Secondary/member allocation slots have names but no agent IDs. Hold when
    # that name is not unique; otherwise a second agent's slot could be counted.
    if Agent.query.filter(func.lower(Agent.name) == agent.name.casefold()).limit(2).count() != 1:
        return None, _deny('ambiguous_agent', 409)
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
        return None, _deny('unauthorized', 401)
    except SQLAlchemyError:
        db.session.rollback()
        return None, _deny('unavailable', 503)
    return (data, tenant, email, agent), None

@bp.post(CAPABILITIES_PATH)
def self_capabilities():
    """Discover self reads only after current, unique source-side binding."""
    checked, denial = _signed()
    if denial is not None:
        return denial
    data, tenant, email, agent = checked
    if data['resource'] != 'capabilities':
        return _deny('invalid_request', 400)
    response = jsonify(source='Jet Center', tenant=tenant, email=email,
        resource='capabilities', role='agent', agent_id=agent.id,
        binding='unique_active_user_agent', complete=True,
        tools=[name for name in RESOURCE_POLICY if name not in
               ('capabilities','general_discovery','general_query')],
        definition='Current source-authorized requester-self resources; each read is reauthorized',
        as_of=datetime.now(timezone.utc).isoformat())
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@bp.post('/api/jetai/reports/general-discovery')
def general_discovery():
    checked, denial = _signed()
    if denial is not None:
        return denial
    data, tenant, email, agent = checked
    if data['resource'] != 'general_discovery':
        return _deny('invalid_request', 400)
    from app.routes.jetai_general_query import discover
    response = jsonify(source='Jet Center', tenant=tenant, email=email,
        role='agent', agent_id=agent.id, binding='unique_active_user_agent',
        complete=True, **discover(email), as_of=datetime.now(timezone.utc).isoformat())
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.post('/api/jetai/reports/general-query')
def general_query():
    checked, denial = _signed()
    if denial is not None:
        return denial
    data, tenant, email, agent = checked
    if data['resource'] != 'general_query':
        return _deny('invalid_request', 400)
    from app.routes.jetai_general_query import execute
    try:
        result = execute(email, data['query'])
    except ValueError:
        return _deny('invalid_request', 400)
    except PermissionError:
        return _deny('not_available', 403)
    except SQLAlchemyError:
        db.session.rollback()
        return _deny('unavailable', 503)
    response = jsonify(source='Jet Center', tenant=tenant, email=email,
        role='agent', agent_id=agent.id, binding='unique_active_user_agent',
        **result)
    response.headers['Cache-Control'] = 'no-store'
    return response


def _valid_details(data):
    if (type(data['status']) is not str or data['status'] not in
            ('Any', 'Active', 'Pending', 'Closed') or
            type(data['address']) is not str or len(data['address']) > 100 or
            any(ord(c) < 32 for c in data['address']) or
            type(data['date_field']) is not str or data['date_field'] not in
            ('close_date', 'projected_close_date', 'signed_date', 'under_contract_date') or
            type(data['page']) is not int or not 1 <= data['page'] <= 100 or
            type(data['page_size']) is not int or not 1 <= data['page_size'] <= 25):
        return False
    if (data['window_start'] is None) != (data['window_end'] is None):
        return False
    if data['window_start'] is None:
        return True
    if data['date_field'] != 'projected_close_date':
        return _window(data) is not None
    try:
        start, end = (date.fromisoformat(data[key]) for key in ('window_start','window_end'))
    except (TypeError, ValueError):
        return False
    return (all(value.isoformat() == data[key] for value, key in
                ((start, 'window_start'), (end, 'window_end'))) and
            1 <= (end-start).days <= 366 and
            start <= datetime.now(ZoneInfo('America/Detroit')).date() + timedelta(days=730))


def _transaction_details(data, tenant, email, agent):
    query = Transaction.query.filter(
        func.coalesce(Transaction.archived, False).is_(False),
        func.coalesce(Transaction.is_import_duplicate, False).is_(False))
    if data['status'] != 'Any':
        query = query.filter(Transaction.status == data['status'])
    if data['window_start'] is not None:
        start, end = date.fromisoformat(data['window_start']), date.fromisoformat(data['window_end'])
        field = getattr(Transaction, data['date_field'])  # fixed validated enum
        query = query.filter(field >= start, field < end)
    address = data['address'].strip().casefold()
    offset = (data['page'] - 1) * data['page_size']
    total, rows = 0, []
    # Complete source scan: no sampling or partial total. The source controls
    # order, ownership, filtering and the exact public field projection.
    for row in query.order_by(Transaction.id).yield_per(500):
        if not any(matched for matched, _ in _agent_slots(row, agent)):
            continue
        if address and address not in (row.address or '').casefold():
            continue
        if offset <= total < offset + data['page_size']:
            rows.append(dict(id=row.id, status=row.status, transaction_type=row.transaction_type,
                address=row.address, close_date=row.close_date.isoformat() if row.close_date else None,
                projected_close_date=row.projected_close_date.isoformat() if row.projected_close_date else None))
        total += 1
    result = jsonify(source='Jet Center', tenant=tenant, email=email,
        resource='transaction_details', agent_id=agent.id, agent=agent.name,
        binding='unique_active_user_agent', role='agent', complete=True,
        status=data['status'], address=data['address'], date_field=data['date_field'],
        window_start=data['window_start'], window_end=data['window_end'],
        page=data['page'], page_size=data['page_size'], total=total,
        has_more=offset + len(rows) < total, rows=rows,
        definition='Canonical non-archived, non-import-duplicate self allocation transactions; exact total across all matching rows; ID ascending',
        as_of=datetime.now(timezone.utc).isoformat())
    result.headers['Cache-Control'] = 'no-store'
    result.headers['X-Content-Type-Options'] = 'nosniff'
    return result


def _lead_entries(data, tenant, email, agent):
    start, end = _window(data)
    query = LeadGenLog.query.filter(LeadGenLog.agent_id == agent.id,
        LeadGenLog.log_date >= start, LeadGenLog.log_date < end)
    total = query.count()
    if total > 1000000:
        return _deny('unavailable', 503)
    rows = query.order_by(LeadGenLog.log_date.desc(), LeadGenLog.id.desc()).limit(
        data['page_size']).offset((data['page']-1)*data['page_size']).all()
    fields = RESOURCE_POLICY['lead_activity_entries'][2]
    projected = []
    for row in rows:
        if row.log_date is None or type(row.id) is not int or row.id <= 0:
            return _deny('unavailable', 503)
        entry = {name: getattr(row, name) for name in fields}
        entry['log_date'] = row.log_date.isoformat()
        if (row.lead_source is not None and
            (type(row.lead_source) is not str or len(row.lead_source) > 50 or
             any(ord(c) < 32 for c in row.lead_source)) or
            any(value is not None and (type(value) not in (int, float) or
                not math.isfinite(value) or value < 0 or value > 10000000 or
                (name != 'hours' and type(value) is not int))
                for name, value in entry.items() if name not in ('id','log_date','lead_source'))):
            return _deny('unavailable', 503)
        projected.append(entry)
    result = jsonify(source='Jet Center', tenant=tenant, email=email,
        resource='lead_activity_entries', agent_id=agent.id, agent=agent.name,
        binding='unique_active_user_agent', role='agent', complete=True,
        window_start=data['window_start'], window_end=data['window_end'],
        page=data['page'], page_size=data['page_size'], total=total,
        has_more=data['page']*data['page_size'] < total, rows=projected,
        definition='Self-owned lead generation entries by log date, newest first; end exclusive; exact matching total; no notes or lead identities',
        as_of=datetime.now(timezone.utc).isoformat())
    result.headers['Cache-Control'] = 'no-store'
    result.headers['X-Content-Type-Options'] = 'nosniff'
    return result

@bp.post(PATH)
def self_report():
    checked, denial = _signed()
    if denial is not None:
        return denial
    data, tenant, email, agent = checked
    resource = data['resource']
    if resource in ('capabilities','general_discovery','general_query'):
        return _deny('invalid_request', 400)
    policy = RESOURCE_POLICY[resource]
    if resource == 'transaction_details':
        return _transaction_details(data, tenant, email, agent)
    if resource == 'lead_activity_entries':
        return _lead_entries(data, tenant, email, agent)
    if resource == 'document_status':
        fields=policy[2]
        values=dict.fromkeys(fields,0)
        counts=(db.session.query(DocEnvelope.stage,func.count(DocEnvelope.id))
            .filter(func.lower(func.trim(DocEnvelope.agent_email))==email)
            .group_by(DocEnvelope.stage).all())
        for stage, count in counts:
            if type(count) is not int or count < 0 or count > 1000000:
                return _deny('unavailable',503)
            values['total']+=count
            values[stage if stage in fields[1:-1] else 'other_or_missing']+=count
        if values['total'] > 1000000:
            return _deny('unavailable',503)
        result=jsonify(source='Jet Center',tenant=tenant,email=email,resource=resource,
            window_start=None,window_end=None,year=None,agent_id=agent.id,agent=agent.name,
            binding='unique_active_user_agent',role='agent',complete=True,
            projection=values,definition='Recorded Jet Center DocEnvelope stage counts for rows with this agent exact email; not a live DocuSign status or all documents ever signed; no parties, subjects or envelope identifiers',
            as_of=datetime.now(timezone.utc).isoformat())
        result.headers['Cache-Control']='no-store'
        result.headers['X-Content-Type-Options']='nosniff'
        return result
    if resource in ('lead_activity', 'business_plan_goals', 'conversion_stats'):
        if resource == 'lead_activity':
            start, end = _window(data)
            projection = db.session.query(*(
                func.coalesce(func.sum(getattr(LeadGenLog, field)), 0)
                for field in policy[2])).filter(
                    LeadGenLog.agent_id == agent.id, LeadGenLog.log_date >= start,
                    LeadGenLog.log_date < end).one()
            definition = 'Sum of self-owned recorded lead-generation activity by log date; hours may be fractional; no notes or lead identities'
        elif resource == 'business_plan_goals':
            plans = BusinessPlan.query.with_entities(*(
                getattr(BusinessPlan, field) for field in policy[2])).filter(
                    BusinessPlan.agent_id == agent.id, BusinessPlan.year == data['year']).limit(2).all()
            if len(plans) > 1:
                return _deny('ambiguous_plan', 409)
            if not plans:
                return _deny('not_available', 404)
            projection = plans[0]
            definition = 'Self-owned annual unit, appointment and GCI goals from the saved business plan; no plan notes or client records'
        else:
            stats = AgentConversionStats.query.filter_by(agent_id=agent.id).limit(2).all()
            if len(stats) != 1 or stats[0].computed_at is None:
                return _deny('not_available', 404)
            computed = stats[0].computed_at
            if computed.tzinfo is None:
                computed = computed.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - computed > timedelta(days=7) or
                    computed - datetime.now(timezone.utc) > timedelta(minutes=1)):
                return _deny('stale_source', 503)
            projection = tuple(getattr(stats[0], name) for name in policy[2])
            definition = 'Self-owned nightly trailing-window conversion counts computed ' + computed.isoformat() + '; no person-level lead records'
        # A nullable goal without a value is not a verified zero. Preserve it.
        if resource in ('business_plan_goals', 'conversion_stats'):
            values = dict(zip(policy[2], projection))
        else:
            values = dict(zip(policy[2], (
                round(float(v or 0), 2) if field == 'hours' else int(v or 0)
                for field, v in zip(policy[2], projection))))
        if resource == 'lead_activity' and any(
                not math.isfinite(value) or value < 0 or value > 10000000
                for value in values.values()):
            return _deny('unavailable', 503)
        if resource == 'business_plan_goals' and any(
                value is not None and (type(value) not in (int,float) or
                not math.isfinite(value) or value < 0 or value > 1000000000)
                for value in values.values()):
            return _deny('unavailable', 503)
        result = jsonify(source='Jet Center', tenant=tenant, email=email, resource=resource,
            window_start=data.get('window_start'), window_end=data.get('window_end'),
            year=data.get('year'), agent_id=agent.id, agent=agent.name,
            binding='unique_active_user_agent', role='agent', complete=True,
            projection=values, definition=definition, as_of=datetime.now(timezone.utc).isoformat())
        result.headers['Cache-Control'] = 'no-store'
        result.headers['X-Content-Type-Options'] = 'nosniff'
        return result
    query = Transaction.query.filter(
        func.coalesce(Transaction.archived, False).is_(False),
        func.coalesce(Transaction.is_import_duplicate, False).is_(False))
    if resource == 'pending':
        query = query.filter(Transaction.status == 'Pending')
    else:
        start, end = _window(data)
        query = query.filter(Transaction.status == 'Closed',
                             Transaction.close_date >= start, Transaction.close_date < end)
    if resource == 'closed_listings':
        query = query.filter(Transaction.transaction_type.in_(('Listing','CRE Listing')))
    count = 0
    for row in query.yield_per(1000):
        # Canonical allocation participation, not a display-name-only owner lookup.
        slots = _agent_slots(row, agent)
        if resource == 'closed_listings':
            credited = slots[0][0]
        else:
            credited = any(matched for matched, _ in slots)
        if credited:
            count += 1
    definition = {
        'closed_units': 'One canonical Closed transaction per matched agent allocation; actual close date; archived and import duplicates excluded',
        'closed_listings': 'One canonical Closed Listing or CRE Listing transaction primarily credited to this agent; actual close date; archived and import duplicates excluded',
        'pending': 'One current non-archived, non-import-duplicate Pending transaction per matched agent allocation',
    }[resource]
    result = jsonify(source='Jet Center', tenant=tenant, email=email, resource=resource,
        window_start=data.get('window_start'), window_end=data.get('window_end'),
        agent_id=agent.id, agent=agent.name, binding='unique_active_user_agent',
        role='agent', complete=True, count=count, definition=definition,
        as_of=datetime.now(timezone.utc).isoformat())
    result.headers['Cache-Control'] = 'no-store'
    result.headers['X-Content-Type-Options'] = 'nosniff'
    return result
