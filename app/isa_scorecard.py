"""Validated, read-only projection of an ISA weekly packet for the agent scorecard.

The collector lives outside Jet Center. A publisher must validate and commit its
packet before this module can display it; requests never call FUB or Sheets.
"""
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text

_ET = ZoneInfo('America/New_York')


def _date(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError('invalid date') from exc


def validate_packet(raw):
    """Return a minimal validated presentation payload, never company-wide rows."""
    if not isinstance(raw, dict):
        raise ValueError('packet must be an object')
    try:
        start = _date(raw['week_start'])
        if start.weekday() != 0:
            raise ValueError('week_start must be Monday')
        end = start + timedelta(days=6)
        if raw['period'] != f'{start.isoformat()} to {end.isoformat()} ET':
            raise ValueError('period mismatch')
        names = raw['names']
        handoffs = raw['tagged_client_agent_assignments']
        appointments = raw['linked_appointment_created_records']
        offers = raw['verified_tagged_offer_rows']
        tracker = raw['offer_tracker_week_rows']
        unmatched = raw['unresolved_offer_rows']
        signed, pending, closed = (raw[k] for k in ('signed_ids', 'pending_ids', 'closed_ids'))
        current = raw['current_tagged_count']
        audit = raw['assignment_audit_count']
        coverage = raw['historical_tag_snapshot_coverage']
        if not isinstance(names, dict) or not names or not all(
            str(pid).isdigit() and str(name).strip() for pid, name in names.items()
        ):
            raise ValueError('invalid cohort names')
        if not all(isinstance(x, list) for x in (handoffs, appointments, offers, tracker, unmatched, signed, pending, closed)):
            raise ValueError('invalid event lists')
        if not all(isinstance(x, int) and not isinstance(x, bool) and x >= 0 for x in (current, audit, coverage)):
            raise ValueError('invalid coverage')
        if audit < len(names) or coverage > current:
            raise ValueError('incomplete audit')
        tracker_ids = {int(x) for x in tracker}
        unmatched_ids = {int(x) for x in unmatched}
        offer_ids = {int(x['row']) for x in offers}
        if len(tracker_ids) != len(tracker) or len(unmatched_ids) != len(unmatched) or len(offer_ids) != len(offers):
            raise ValueError('duplicate tracker row')
        if (offer_ids & unmatched_ids or offer_ids | unmatched_ids != tracker_ids):
            raise ValueError('incomplete tracker reconciliation')
        if any(len(set(ids)) != len(ids) for ids in (signed, pending, closed)):
            raise ValueError('duplicate transaction milestone')
        seen = set()
        safe_handoffs = []
        for row in handoffs:
            pid = str(row['pid'])
            d = _date(row['date'])
            if pid not in names or pid in seen or not start <= d <= end or not row['agent']:
                raise ValueError('invalid tagged handoff')
            seen.add(pid)
            safe_handoffs.append({'pid': pid, 'name': names[pid], 'date': d.isoformat(), 'agent': str(row['agent'])})
        safe_appointments = []
        appointment_ids = set()
        for row in appointments:
            pid = str(row['pid'])
            created = _date(row['date'])
            appointment_id = int(row['id'])
            if (pid not in names or not start <= created <= end or appointment_id in appointment_ids
                    or not row.get('creator')):
                raise ValueError('invalid linked appointment')
            appointment_ids.add(appointment_id)
            safe_appointments.append({'pid': pid, 'name': names[pid], 'id': appointment_id,
                                      'date': created.isoformat(), 'scheduled': _date(row['scheduled']).isoformat(),
                                      'creator': str(row['creator'])})
        safe_offers = []
        for row in offers:
            pid = str(row['pid'])
            if pid not in names or not row.get('matchMethod'):
                raise ValueError('offer identity not verified')
            detail = row.get('detail') or {}
            safe_offers.append({'row': int(row['row']), 'pid': pid, 'name': names[pid],
                                'address': str(detail.get('address') or ''), 'agent': str(detail.get('agent') or '')})
        # Current/last-observed processing stage is a separate projection from
        # weekly events. The collector may supply it once all cohort records
        # are reconciled; an absent field is not represented as a known zero.
        clients = raw.get('cohort_clients')
        safe_clients = None
        if clients is not None:
            if (not isinstance(clients, list) or len(clients) != len(names)
                    or {str(x['pid']) for x in clients} != set(names)):
                raise ValueError('incomplete client projection')
            safe_clients = []
            for row in clients:
                pid = str(row['pid'])
                if (not isinstance(row, dict) or row.get('name') != names[pid]
                        or not isinstance(row.get('name'), str)):
                    raise ValueError('invalid client projection')
                agent = row.get('agent')
                if agent is not None and (not isinstance(agent, str) or len(agent) > 120):
                    raise ValueError('invalid receiving agent')
                safe_row = {'pid': pid, 'name': names[pid], 'agent': agent}
                for key in ('handoff', 'offer', 'signed', 'pending', 'closed'):
                    value = row.get(key)
                    if value is not None:
                        parsed = _date(value)
                        if parsed > end:
                            raise ValueError('future client processing stage')
                        value = parsed.isoformat()
                    safe_row[key] = value
                safe_clients.append(safe_row)
        return {'week_start': start.isoformat(), 'period': raw['period'],
                'metrics': {'handoffs_week': len(safe_handoffs), 'appointments_created_week': len(safe_appointments),
                            'offers_week': len(safe_offers),
                            'signed_week': len(signed), 'pending_week': len(pending), 'closed_week': len(closed)},
                'tagged_client_agent_assignments': safe_handoffs,
                'linked_appointment_created_records': safe_appointments,
                'verified_tagged_offer_rows': safe_offers,
                'signed_ids': list(signed), 'pending_ids': list(pending), 'closed_ids': list(closed),
                'current_tagged_count': current, 'cohort_clients': safe_clients}
    except (KeyError, TypeError, AttributeError, OverflowError) as exc:
        raise ValueError('invalid ISA packet') from exc


def load_latest_snapshot(db_session, today):
    """Choose the newest valid completed week, returning None for no evidence."""
    try:
        if hasattr(db_session, 'get_bind'):
            rows = db_session.execute(text('SELECT week_start, collected_at, payload_json FROM isa_scorecard_snapshots ORDER BY week_start DESC, collected_at DESC LIMIT 20')).fetchall()
        else:
            rows = db_session.execute('SELECT week_start, collected_at, payload_json FROM isa_scorecard_snapshots ORDER BY week_start DESC, collected_at DESC LIMIT 20').fetchall()
    except Exception:
        return None
    for week_start, collected_at, payload_json in rows:
        try:
            start = _date(str(week_start))
            collected = datetime.fromisoformat(str(collected_at))
            if collected.tzinfo is None:
                raise ValueError('timestamp without timezone')
            if (start + timedelta(days=7) > today or collected.astimezone(_ET).date() > today
                    or (today - collected.astimezone(_ET).date()).days > 10):
                continue
            data = validate_packet(json.loads(payload_json))
            if data['week_start'] != start.isoformat() or data['cohort_clients'] is None:
                continue
            data['collected_at'] = str(collected_at)
            data['freshness_days'] = (today - collected.astimezone(_ET).date()).days
            return data
        except (ValueError, TypeError, KeyError):
            continue
    return None
