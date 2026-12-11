"""Admin-only, signed non-transactional company projections. No row/person export."""
import math
from datetime import date, datetime, timedelta, timezone

from flask import Blueprint, jsonify
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError

from app import db
from app.models import LeadGenLog, TeamGoal
from app.routes.jetai_agent_reporting import _authorize, _deny, _window

bp = Blueprint('jetai_company_operations', __name__)
_BASE = {'version', 'tenant', 'email', 'metric', 'timestamp', 'nonce'}
_LEAD_FIELDS = ('dials', 'contacts', 'nurtures', 'listing_appts_set',
                'listing_appts_held', 'buyer_appts_set', 'buyer_appts_held')


def _response(tenant, email, **fields):
    body=dict(source='Jet Center', tenant=tenant, email=email,
              as_of=datetime.now(timezone.utc).isoformat(), complete=True)
    body.update(fields)
    response = jsonify(body)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@bp.post('/api/jetai/reports/company-operations-capabilities')
def capabilities():
    """Source-owned, live admin discovery. A source denial means no tools."""
    checked = _authorize(_BASE, 'company_operations_capabilities')
    if type(checked) is not tuple or len(checked) != 3:
        return checked
    _, tenant, email = checked
    return _response(tenant, email, role='admin',
        tools=['center.lead_activity', 'center.team_goals'],
        definition='Current source-authorized company operations capabilities')


@bp.post('/api/jetai/reports/company-lead-activity')
def lead_activity():
    checked = _authorize(_BASE | {'window_start', 'window_end'}, 'company_lead_activity')
    if type(checked) is not tuple or len(checked) != 3:
        return checked
    data, tenant, email = checked
    window = _window(data)
    if window is None or window[1] > datetime.now(timezone.utc).date() + timedelta(days=1):
        return _deny('invalid_request', 400)
    start, end = window
    columns = [getattr(LeadGenLog, field) for field in _LEAD_FIELDS]
    try:
        # Fixed SQL projection only; detect null, negative and nonfinite source values.
        row = (db.session.query(func.count(LeadGenLog.id),
                *[func.count(column) for column in columns],
                *[func.min(column) for column in columns],
                *[func.sum(column) for column in columns])
               .filter(LeadGenLog.log_date >= start, LeadGenLog.log_date < end).one())
        count = row[0]
        if count > 1000000 or any(row[1+i] != count or (count and (row[1+len(columns)+i] is None or row[1+len(columns)+i] < 0))
                                  for i in range(len(columns))):
            return _deny('unavailable', 503)
        totals = {}
        for i, field in enumerate(_LEAD_FIELDS):
            value = row[1+2*len(columns)+i] if count else 0
            if type(value) is not int or value < 0 or value > 1000000000:
                return _deny('unavailable', 503)
            totals[field] = value
    except (SQLAlchemyError, ValueError, TypeError, OverflowError):
        return _deny('unavailable', 503)
    return _response(tenant, email, window_start=data['window_start'],
                     window_end=data['window_end'], log_count=count, totals=totals,
                     definition='Company-wide lead_gen_log activity entries by log_date; end exclusive; entries may repeat per agent/day; no unique lead count or person-level data.')


@bp.post('/api/jetai/reports/company-team-goals')
def team_goals():
    checked = _authorize(_BASE | {'year'}, 'company_team_goals')
    if type(checked) is not tuple or len(checked) != 3:
        return checked
    data, tenant, email = checked
    year = data['year']
    today = date.today()
    if type(year) is not int or not today.year - 5 <= year <= today.year + 1:
        return _deny('invalid_request', 400)
    try:
        rows = TeamGoal.query.filter_by(year=year).limit(2).all()
        if len(rows) != 1:
            return _deny('not_available' if not rows else 'unavailable', 404 if not rows else 503)
        row = rows[0]
        values = (row.gci_goal, row.volume_goal)
        if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 or v > 1000000000000 for v in values):
            return _deny('unavailable', 503)
    except SQLAlchemyError:
        return _deny('unavailable', 503)
    return _response(tenant, email, year=year, gci_goal=float(values[0]),
                     volume_goal=float(values[1]),
                     definition='Stored company annual team goal targets only; not actual production, personal goals or paid income.')


@bp.post('/api/jetai/reports/company-general-discovery')
def general_discovery():
    checked=_authorize(_BASE,'company_general_discovery')
    if type(checked) is not tuple or len(checked)!=3:
        return checked
    _,tenant,email=checked
    from app.routes.jetai_general_query import discover
    try:
        result=discover(email,role='admin')
    except SQLAlchemyError:
        db.session.rollback()
        return _deny('unavailable',503)
    return _response(tenant,email,role='admin',binding='active_allowlisted_admin',**result)


@bp.post('/api/jetai/reports/company-general-query')
def general_query():
    checked=_authorize(_BASE|{'query'},'company_general_query')
    if type(checked) is not tuple or len(checked)!=3:
        return checked
    data,tenant,email=checked
    from app.routes.jetai_general_query import execute
    try:
        result=execute(email,data['query'],role='admin')
    except ValueError:
        return _deny('invalid_request',400)
    except PermissionError:
        return _deny('not_available',403)
    except SQLAlchemyError:
        db.session.rollback()
        return _deny('unavailable',503)
    return _response(tenant,email,role='admin',binding='active_allowlisted_admin',**result)
