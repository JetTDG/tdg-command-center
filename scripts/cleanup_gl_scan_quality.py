#!/usr/bin/env python3
"""Idempotently quality-label retained legacy CRE GL events without deleting evidence."""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import create_app, db
from app.gl_tracking import classify_legacy_event
from app.models import GLScan


def apply_cleanup() -> dict:
    pending = GLScan.query.filter(GLScan.reviewed_at.is_(None)).order_by(GLScan.created_at, GLScan.id).all()
    reviewed_at = datetime.utcnow()
    forms = []

    for row in pending:
        status, reason = classify_legacy_event(
            row.event_type, row.slug, row.user_agent, row.created_at
        )
        row.quality_status = status
        row.quality_reason = reason
        row.reviewed_at = reviewed_at
        if row.event_type == "form_submit":
            forms.append(row)

    # Collapse accidental rapid duplicate submissions for the same address.
    prior_form = {}
    for row in forms:
        if row.quality_status != "valid":
            continue
        key = (row.slug, (row.address or "").strip().lower())
        prior = prior_form.get(key)
        if prior and row.created_at and prior.created_at:
            if 0 <= (row.created_at - prior.created_at).total_seconds() <= 10:
                row.quality_status = "excluded"
                row.quality_reason = "duplicate_form_submission"
                continue
        prior_form[key] = row

    # The old form redirected back to the GET landing page and created a second
    # scan within seconds. Retain the row but do not count the redirect as a scan.
    all_forms = GLScan.query.filter_by(event_type="form_submit").all()
    for row in pending:
        if row.event_type != "scan" or row.quality_status != "valid" or not row.created_at:
            continue
        for form in all_forms:
            if not form.created_at:
                continue
            if row.slug != form.slug or (row.user_agent or "") != (form.user_agent or ""):
                continue
            seconds = (row.created_at - form.created_at).total_seconds()
            if 0 <= seconds <= 5:
                row.quality_status = "excluded"
                row.quality_reason = "post_submit_redirect"
                break

    db.session.commit()
    all_rows = GLScan.query.all()
    return {
        "reviewed_this_run": len(pending),
        "total_rows": len(all_rows),
        "quality": dict(sorted(Counter(r.quality_status for r in all_rows).items())),
        "reasons": dict(sorted(Counter(r.quality_reason for r in all_rows).items())),
        "valid_events": dict(sorted(Counter(
            r.event_type for r in all_rows if r.quality_status == "valid"
        ).items())),
        "excluded_events": dict(sorted(Counter(
            r.event_type for r in all_rows if r.quality_status == "excluded"
        ).items())),
    }


if __name__ == "__main__":
    import json

    app = create_app()
    with app.app_context():
        print(json.dumps(apply_cleanup(), sort_keys=True))
