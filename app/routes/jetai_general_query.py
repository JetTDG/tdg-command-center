"""Source-owned, bounded relational reads for a verified Jet Center requester.

The model chooses a dataset, projection, filters and aggregation; it cannot choose
an owner, arbitrary SQL, table name, join, expression or unreviewed field.
Transport authentication and tenant binding belong to the signed route.
"""
from dataclasses import dataclass
from datetime import date, datetime, timezone, timedelta
import math
from typing import Callable

from sqlalchemy import and_, func, or_, true
from sqlalchemy.sql.sqltypes import Boolean, Date, DateTime, Float, Integer, Numeric

from app import db
from app.models import (Agent, BusinessPlan, LeadGenLog, Transaction, User,
                        DocEnvelope, AgentConversionStats, TeamGoal,
                        ZillowSyncRun, ZillowLeadAlert, ConversionLead,
                        ZillowZhlFollowup)
from app.routes.auth import ADMIN_EMAILS


@dataclass(frozen=True)
class Dataset:
    model: object
    fields: tuple[str, ...]
    owner_filter: Callable
    definition: str
    available: Callable = lambda agent, email: True
    aggregate_only: bool = False


def _transaction_owner(agent, email):
    name = agent.name.strip().casefold()
    return and_(
        func.coalesce(Transaction.archived, False).is_(False),
        func.coalesce(Transaction.is_import_duplicate, False).is_(False),
        or_(Transaction.primary_agent_id == agent.id,
            and_(Transaction.primary_agent_id.is_(None),
                 func.lower(func.trim(Transaction.primary_agent_name)) == name),
            func.lower(func.trim(Transaction.secondary_agent_name)) == name,
            func.lower(func.trim(Transaction.member3_name)) == name,
            func.lower(func.trim(Transaction.member4_name)) == name))


def _conversion_population(attribution, agent):
    """Match the browser Conversion defaults for this attribution, not all FUB people."""
    family = (ConversionLead.original_source_family if attribution == 'original'
              else ConversionLead.current_source_family)
    conditions = [ConversionLead.is_soi.is_(False),
                  or_(ConversionLead.is_bulk.is_(False), family.is_(None),
                      family != 'Bulk Import')]
    if agent is not None:
        owner = (ConversionLead.original_agent_id if attribution == 'original'
                 else ConversionLead.current_agent_id)
        conditions.append(owner == agent.id)
    return and_(*conditions)


def _conversion_fresh(attribution, agent):
    newest = db.session.query(func.max(ConversionLead.last_synced_at)).filter(
        _conversion_population(attribution, agent)).scalar()
    if newest is None:
        return False
    # SQLite supplies naive UTC datetimes; do not silently call an old source live.
    if newest.tzinfo is None:
        newest = newest.replace(tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - newest
    return -timedelta(minutes=1) <= age <= timedelta(days=7)


def _conversion_dataset(attribution):
    family = attribution + '_source_family'
    return Dataset(ConversionLead,
        ('lead_received_at', family, 'side', 'lead_type', 'contacted_at',
         'appointment_set_at', 'appointment_held_at', 'signed_at',
         'pending_at', 'closed_at', 'last_synced_at'),
        lambda agent, email: _conversion_population(attribution, agent),
        ('Recorded FUB person-level conversion cohort, ' + attribution +
         ' agent attribution; SOI and Bulk Import family excluded per browser default; '
         'count non-null milestone dates for person milestones, not Center production. '
         'Aggregate-only, not a live FUB status; last_synced_at is source freshness.'),
        # An absent or stale source is unavailable, never a verified zero.
        lambda agent, email: _conversion_fresh(attribution, agent),
        True)


def _allowed_dimensions(name, spec):
    if name in ('conversion_original', 'conversion_current'):
        return (name.split('_')[1] + '_source_family', 'side', 'lead_type')
    return spec.fields


def _allowed_filters(name, spec):
    if name in ('conversion_original', 'conversion_current'):
        return _allowed_dimensions(name, spec) + ('lead_received_at',)
    return spec.fields


# Every registered dataset has a source-owned owner predicate and a reviewed
# projection. The registry is extensible; its contents are not a count of canned
# questions. Internal user, nonce, audit, SMS, and access-control tables are not
# exposed as data merely because they are stored in the same database.
DATASETS = {
    'transactions': Dataset(Transaction,
        ('id','status','sub_status','transaction_type','division','lead_type',
         'lead_source','address','location','signed_date','mls_live_date',
         'expiry_date','under_contract_date','projected_close_date','close_date',
         'list_price','adj_list_price','sale_price','gci','units','paid',
         'inspection_date','appraisal_date','year','month'),
        _transaction_owner,
        'Canonical non-archived, non-import-duplicate self allocation transactions'),
    'lead_activity': Dataset(LeadGenLog,
        ('id','log_date','lead_source','hours','dials','contacts','nurtures',
         'listing_appts_set','listing_appts_held','listings_signed','buyer_appts_set',
         'buyer_appts_held','buyers_signed','untyped_appts','written_offers',
         'showings','open_houses'),
        lambda agent, email: LeadGenLog.agent_id == agent.id,
        'Self-owned lead generation log, not CRM lead identities'),
    'business_plans': Dataset(BusinessPlan,
        ('id','year','listing_unit_goal','buyer_unit_goal','total_unit_goal',
         'gci_goal','avg_sale_price','listing_appts_set_goal','buyer_appts_set_goal'),
        lambda agent, email: BusinessPlan.agent_id == agent.id,
        'Self-owned saved business plan fields; unset goals remain null'),
    'conversion_stats': Dataset(AgentConversionStats,
        ('id','computed_at','listing_appts_set','listing_appts_held',
         'listings_signed','listings_closed','buyer_appts_set','buyer_appts_held',
         'buyers_signed','buyers_closed','listing_held_rate','listing_signed_rate',
         'listing_close_rate','buyer_held_rate','buyer_signed_rate',
         'buyer_close_rate','avg_list_price','avg_buy_price'),
        lambda agent, email: and_(AgentConversionStats.agent_id == agent.id,
            AgentConversionStats.computed_at >= datetime.now(timezone.utc)-timedelta(days=7)),
        'Self-agent conversion snapshot only when computed within seven days; not live FUB activity',
        lambda agent, email: db.session.query(AgentConversionStats.id).filter(
            AgentConversionStats.agent_id == agent.id,
            AgentConversionStats.computed_at >= datetime.now(timezone.utc)-timedelta(days=7)
        ).limit(1).first() is not None),
    'conversion_original': _conversion_dataset('original'),
    'zillow_followups': Dataset(ZillowZhlFollowup,
        ('first_showing_at','deadline_at','status','source_complete',
         'evidence_channel','evidence_at','last_verified_at'),
        lambda agent,email: ZillowZhlFollowup.agent_id == agent.id,
        'Self-agent Zillow follow-up aggregate status and timeliness evidence only; incomplete source and unverified status are not timely successes; not live FUB and no client identity',
        aggregate_only=True),
}


# Separate admin registry: its signed route and live allowlist are required.
# A model cannot turn an agent grant into company scope with an argument.
ADMIN_DATASETS = {
    name: Dataset(spec.model,
        spec.fields + (('is_import_duplicate','primary_agent_id','agent_id')
                       if name=='transactions' else
                       ('agent_id',) if name in ('lead_activity','business_plans','conversion_stats')
                       else ()),
        (lambda agent,email: func.coalesce(Transaction.archived,False).is_(False))
        if name=='transactions' else
        (lambda agent,email: AgentConversionStats.computed_at >=
             datetime.now(timezone.utc)-timedelta(days=7))
        if name=='conversion_stats' else
        (lambda agent,email: _conversion_population(name.split('_')[1], None))
        if name in ('conversion_original','conversion_current') else
        (lambda agent,email:true()),
        ('Company non-archived transaction rows including import duplicates; '
         'filter is_import_duplicate false for canonical production; allocation slots '
         'require source-specific attribution' if name=='transactions'
         else 'Company authorized '+spec.definition),
        (lambda agent,email: db.session.query(AgentConversionStats.id).filter(
             AgentConversionStats.computed_at >= datetime.now(timezone.utc)-timedelta(days=7)
         ).limit(1).first() is not None) if name=='conversion_stats' else
        (lambda agent,email:True) if name=='zillow_followups' else
        spec.available,
        spec.aggregate_only)
    for name,spec in DATASETS.items()
}
ADMIN_DATASETS['conversion_current'] = Dataset(
    ConversionLead, _conversion_dataset('current').fields,
    lambda agent,email: _conversion_population('current', None),
    'Company authorized current-attribution recorded FUB conversion cohort; aggregate-only, not live FUB status',
    lambda agent,email: _conversion_fresh('current', None), True)
ADMIN_DATASETS['zillow_followups'] = Dataset(
    ZillowZhlFollowup, DATASETS['zillow_followups'].fields,
    lambda agent,email:true(),
    'Recorded admin-visible Zillow first-showing follow-up evidence; excludes client identity',
    aggregate_only=False)
ADMIN_DATASETS.update({
    'document_envelopes': Dataset(DocEnvelope,
        ('id','doc_type','source','division','ds_status','stage',
         'property_address','agent_name','agent_status',
         'party_status','party2_status','broker_status','total_signers',
         'has_two_clients','created_at','sent_at','completed_at','last_synced_at'),
        lambda agent,email:true(),
        'Recorded admin-visible Jet Center envelope metadata, not live DocuSign status or complete DocuSign history'),
    'agent_roster': Dataset(Agent,
        ('id','name','role','agent_type','status','start_month','created_at'),
        lambda agent,email:true(), 'Company agent roster; no compensation or login fields'),
    'team_goals': Dataset(TeamGoal,
        ('id','year','gci_goal','volume_goal','updated_at'),
        lambda agent,email:true(), 'Saved company annual goal targets, not actual production'),
    'zillow_sync_runs': Dataset(ZillowSyncRun,
        ('id','source_started_at','source_completed_at','imported_at','status',
         'dashboard_count','worksheet_count','row_count','cell_count'),
        lambda agent,email:true(), 'Company Zillow import metadata; not a current lead count'),
    'zillow_lead_alerts': Dataset(ZillowLeadAlert,
        ('id','received_at','agent_id','agent_name','property_address',
         'city','price','qualifying_reason','slack_notified_at','created_at'),
        lambda agent,email:true(), 'Recorded company Zillow lead alerts; excludes client identity'),
})


def _principal(email):
    if type(email) is not str or email != email.strip().lower():
        raise PermissionError('Requester unavailable')
    users = User.query.filter(func.lower(User.email) == email).limit(2).all()
    if (len(users) != 1 or users[0].role != 'agent' or users[0].is_active is not True
            or not users[0].agent_id):
        raise PermissionError('Requester unavailable')
    agent = db.session.get(Agent, users[0].agent_id)
    if (agent is None or agent.status != 'Active' or not agent.name
            or not agent.name.strip() or
            (agent.email and agent.email.strip().casefold() != email)):
        raise PermissionError('Requester unavailable')
    if (User.query.filter(User.agent_id == agent.id, User.role == 'agent',
                          User.is_active.is_(True)).limit(2).count() != 1 or
            Agent.query.filter(func.lower(Agent.name) == agent.name.casefold()).limit(2).count() != 1):
        raise PermissionError('Requester ambiguous')
    return agent


def _admin_principal(email):
    if type(email) is not str or email != email.strip().lower() or email not in ADMIN_EMAILS:
        raise PermissionError('Company requester unavailable')
    users=User.query.filter(func.lower(User.email)==email).limit(2).all()
    if len(users)!=1 or users[0].role!='admin' or users[0].is_active is not True:
        raise PermissionError('Company requester unavailable')
    return None


def discover(email, *, role='agent'):
    try:
        if role not in ('agent','admin'):
            raise PermissionError('Role unavailable')
        agent = _principal(email) if role=='agent' else _admin_principal(email)
    except PermissionError:
        return {'datasets': {}}
    datasets=DATASETS if role=='agent' else ADMIN_DATASETS
    return {'datasets': {name: {'fields':list(spec.fields),
                'definition':spec.definition, 'operators':['eq','ne','gte','gt','lte','lt','contains','is_null'],
                'aggregates':['count','sum','avg','min','max'],
                'aggregate_only':spec.aggregate_only,
                'group_fields':list(_allowed_dimensions(name,spec)),
                'filter_fields':list(_allowed_filters(name,spec))}
            for name,spec in datasets.items() if spec.available(agent,email)}}


def _field(spec, name):
    if type(name) is not str or name not in spec.fields:
        raise ValueError('Field unavailable')
    return getattr(spec.model, name)


def _value(column, value):
    kind = column.property.columns[0].type
    if isinstance(kind, Boolean):
        if type(value) is not bool:
            raise ValueError('Invalid boolean')
        return value
    if isinstance(kind, (Date, DateTime)):
        if type(value) is not str or len(value) != 10:
            raise ValueError('Date must be an ISO day')
        day = date.fromisoformat(value)
        if day.isoformat() != value:
            raise ValueError('Invalid date')
        return datetime.combine(day, datetime.min.time()) if isinstance(kind, DateTime) else day
    if isinstance(kind, (Integer, Float, Numeric)):
        if type(value) not in (int,float) or not math.isfinite(value):
            raise ValueError('Invalid number')
        return value
    if type(value) is not str or len(value) > 120 or any(ord(c) < 32 for c in value):
        raise ValueError('Invalid text')
    return value


def _project(value):
    if isinstance(value, (date,datetime)):
        return value.isoformat()
    if type(value) is float and not math.isfinite(value):
        raise ValueError('Invalid source value')
    return value


def execute(email, proposal, *, role='agent'):
    if role not in ('agent','admin'):
        raise PermissionError('Role unavailable')
    agent = _principal(email) if role=='agent' else _admin_principal(email)
    datasets=DATASETS if role=='agent' else ADMIN_DATASETS
    required={'dataset','fields','filters','group_by','metrics','page','page_size'}
    optional={'sort_by','sort_desc'}
    if (type(proposal) is not dict or not required <= set(proposal) <= required|optional
            or (('sort_by' in proposal) != ('sort_desc' in proposal))):
        raise ValueError('Invalid query contract')
    dataset = proposal['dataset']
    if type(dataset) is not str or dataset not in datasets:
        raise PermissionError('Dataset unavailable')
    spec = datasets[dataset]
    if not spec.available(agent,email):
        raise PermissionError('Dataset not available')
    fields, filters, groups, metrics = (proposal[x] for x in
        ('fields','filters','group_by','metrics'))
    if (any(type(v) is not list for v in (fields,filters,groups,metrics)) or
            len(fields)>12 or len(filters)>8 or len(groups)>2 or len(metrics)>4 or
            type(proposal['page']) is not int or not 1 <= proposal['page'] <= 100 or
            type(proposal['page_size']) is not int or not 1 <= proposal['page_size'] <= 25):
        raise ValueError('Query bounds exceeded')
    if len(set(fields)) != len(fields) or len(set(groups)) != len(groups):
        raise ValueError('Duplicate field')
    for name in fields+groups:
        _field(spec,name)
    if any(name not in _allowed_dimensions(dataset,spec) for name in groups):
        raise ValueError('Grouping field unavailable')
    if bool(metrics) != bool(groups) and not metrics and groups:
        raise ValueError('Grouping requires metrics')
    if metrics and fields:
        raise ValueError('Aggregate and raw fields cannot be mixed')
    if spec.aggregate_only and not metrics:
        raise ValueError('This cohort permits aggregates only')
    query = db.session.query(spec.model).filter(spec.owner_filter(agent,email))
    for item in filters:
        if type(item) is not dict or set(item) != {'field','op','value'}:
            raise ValueError('Invalid filter')
        col = _field(spec,item['field'])
        if item['field'] not in _allowed_filters(dataset,spec):
            raise ValueError('Filter field unavailable')
        op = item['op']
        if op not in ('eq','ne','gte','gt','lte','lt','contains','is_null'):
            raise ValueError('Invalid operator')
        if op == 'is_null':
            if type(item['value']) is not bool:
                raise ValueError('Invalid null filter')
            query=query.filter(col.is_(None) if item['value'] else col.is_not(None))
            continue
        val = _value(col,item['value'])
        if op == 'contains':
            if not isinstance(val,str) or len(val)<2:
                raise ValueError('Invalid substring')
            # Escape SQL LIKE wildcards; substring is data, not a pattern.
            query = query.filter(col.ilike('%'+val.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%',escape='\\'))
        else:
            query = query.filter(getattr(col,{'eq':'__eq__','ne':'__ne__',
                'gte':'__ge__','gt':'__gt__','lte':'__le__','lt':'__lt__'}[op])(val))
    if metrics:
        columns = [_field(spec,x) for x in groups]
        labels = list(groups)
        for item in metrics:
            if type(item) is not dict or set(item) != {'op','field','name'}:
                raise ValueError('Invalid metric')
            op,name = item['op'],item['name']
            if (op not in ('count','sum','avg','min','max') or type(name) is not str
                    or not name.isidentifier() or len(name)>30 or name in labels):
                raise ValueError('Invalid metric')
            col = _field(spec,item['field'])
            if op in ('sum','avg') and not isinstance(col.property.columns[0].type,
                                                   (Integer,Float,Numeric)):
                raise ValueError('Non-numeric metric')
            columns.append(getattr(func,op)(col).label(name))
            labels.append(name)
        query = query.with_entities(*columns)
        if groups:
            query = query.group_by(*[_field(spec,x) for x in groups])
        total = query.count()
        if total>10000:
            raise ValueError('Too many groups')
        if 'sort_by' in proposal:
            if proposal['sort_by'] not in labels or type(proposal['sort_desc']) is not bool:
                raise ValueError('Invalid aggregate ordering')
            order=columns[labels.index(proposal['sort_by'])]
            order=order.desc() if proposal['sort_desc'] else order.asc()
            query=query.order_by(order,*[_field(spec,x) for x in groups])
        else:
            query=query.order_by(*[_field(spec,x) for x in groups])
        rows = query.limit(
            proposal['page_size']).offset((proposal['page']-1)*proposal['page_size']).all() if groups else query.all()
        out = [dict(zip(labels,[_project(v) for v in row])) for row in rows]
        if not groups:
            total = 1
    else:
        if not fields:
            raise ValueError('Select fields required')
        total = query.count()
        if total>1000000:
            raise ValueError('Result count exceeds cap')
        if 'sort_by' in proposal:
            sort=_field(spec,proposal['sort_by'])
            if type(proposal['sort_desc']) is not bool:
                raise ValueError('Invalid ordering direction')
            sort=sort.desc() if proposal['sort_desc'] else sort.asc()
            query=query.order_by(sort,spec.model.id)
        else:
            query=query.order_by(spec.model.id)
        rows = query.limit(proposal['page_size']).offset(
            (proposal['page']-1)*proposal['page_size']).all()
        out = [{name:_project(getattr(row,name)) for name in fields} for row in rows]
    return {'dataset':dataset,'fields':groups+([m['name'] for m in metrics] if metrics else fields),
            'rows':out,'total':total,'page':proposal['page'],'page_size':proposal['page_size'],
            'has_more':proposal['page']*proposal['page_size']<total,
            'complete':True,'definition':spec.definition,
            'as_of':datetime.now(timezone.utc).isoformat()}
