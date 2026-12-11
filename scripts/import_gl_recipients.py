#!/usr/bin/env python3
"""Idempotently import a private CRE GL recipient manifest into gl_recipients."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import create_app, db
from app.models import GLRecipient

SCHEMA = "tdg-cre-gl-recipient-manifest-v1"


def load_manifest(path: str) -> dict:
    text = sys.stdin.read() if path == "-" else Path(path).read_text()
    data = json.loads(text)
    if data.get("schema") != SCHEMA:
        raise ValueError("unsupported recipient manifest schema")
    claimed_hash = data.get("manifest_sha256")
    payload_for_hash = {k: v for k, v in data.items() if k != "manifest_sha256"}
    actual_hash = hashlib.sha256(
        json.dumps(payload_for_hash, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    if not claimed_hash or claimed_hash != actual_hash:
        raise ValueError("recipient manifest checksum mismatch")
    rows = data.get("rows") or []
    if data.get("count") != len(rows) or not rows:
        raise ValueError("manifest count mismatch or empty rows")
    required = {"campaign_slug", "property_id", "token_digest", "fub_person_id", "property_address"}
    campaign = str(data.get("campaign_slug") or "").strip()
    if not campaign:
        raise ValueError("campaign_slug is required")
    for index, row in enumerate(rows):
        missing = required.difference(row)
        blank = sorted(key for key in required if not str(row.get(key) or "").strip())
        if missing or blank:
            raise ValueError(
                f"row {index} invalid required values; missing={sorted(missing)}, blank={blank}"
            )
        if row["campaign_slug"] != campaign:
            raise ValueError(f"row {index} campaign does not match top-level campaign_slug")
    property_keys = [(r["campaign_slug"], str(r["property_id"])) for r in rows]
    digests = [r["token_digest"] for r in rows]
    if len(set(property_keys)) != len(rows) or len(set(digests)) != len(rows):
        raise ValueError("duplicate property or token digest")
    if any(len(d) != 64 or any(c not in "0123456789abcdef" for c in d) for d in digests):
        raise ValueError("invalid token digest")
    return data


def import_manifest(data: dict) -> dict:
    created = updated = unchanged = 0
    campaign = data["campaign_slug"]
    if data.get("count") != len(data.get("rows") or []):
        raise ValueError("manifest count mismatch")
    if any(item.get("campaign_slug") != campaign for item in data["rows"]):
        raise ValueError("manifest contains mixed campaigns")
    try:
        for item in data["rows"]:
            campaign_slug = item["campaign_slug"]
            property_id = str(item["property_id"])
            row = GLRecipient.query.filter_by(
                campaign_slug=campaign_slug, property_id=property_id
            ).first()
            values = {
                "token_digest": item["token_digest"],
                "fub_person_id": str(item["fub_person_id"]),
                "owner_name": item.get("owner_name") or None,
                "property_address": item["property_address"],
                "city": item.get("city") or None,
                "vertical": item.get("vertical") or "Commercial",
                "campaign_tag": item.get("campaign_tag") or None,
            }
            if row is None:
                db.session.add(GLRecipient(
                    campaign_slug=campaign_slug, property_id=property_id,
                    status="ready", **values
                ))
                created += 1
                continue
            if row.token_digest != item["token_digest"]:
                raise ValueError(
                    f"token rotation refused for {campaign_slug}/{property_id}; printed links must stay stable"
                )
            immutable_drift = {
                key: {"stored": getattr(row, key), "manifest": value}
                for key, value in values.items()
                if getattr(row, key) != value
            }
            if immutable_drift:
                raise ValueError(
                    f"frozen recipient binding drift refused for {campaign_slug}/{property_id}: "
                    f"{sorted(immutable_drift)}"
                )
            unchanged += 1

        db.session.flush()
        cohort = GLRecipient.query.filter_by(campaign_slug=campaign).all()
        if len(cohort) != data["count"]:
            raise RuntimeError(
                f"campaign cohort mismatch before commit: expected {data['count']}, got {len(cohort)}"
            )
        allowed_statuses = {"ready", "inactive", "revoked"}
        invalid_statuses = sorted({row.status for row in cohort}.difference(allowed_statuses))
        if invalid_statuses:
            raise RuntimeError(f"campaign contains invalid recipient statuses: {invalid_statuses}")
        live = sum(row.status == "ready" for row in cohort)
        inactive = len(cohort) - live
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    return {
        "status": "verified" if inactive == 0 else "verified_with_inactive",
        "campaign_slug": campaign,
        "expected": data["count"],
        "live": live,
        "inactive_or_revoked": inactive,
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
        "manifest_sha256": data.get("manifest_sha256"),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", help="path or - for stdin")
    args = parser.parse_args()
    data = load_manifest(args.manifest)
    app = create_app()
    with app.app_context():
        print(json.dumps(import_manifest(data), sort_keys=True))


if __name__ == "__main__":
    main()
