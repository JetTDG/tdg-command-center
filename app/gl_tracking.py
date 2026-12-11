"""Quality classification and opaque-token helpers for CRE Golden Letter tracking."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime

AUTOMATION_UA_RE = re.compile(
    r"(bot|crawler|spider|preview|slurp|facebookexternalhit|facebot|twitterbot|"
    r"discordbot|whatsapp|telegram|curl/|wget|python-requests|python-urllib|"
    r"python-httpx|headless|uptime|monitor|checkly|lighthouse|go-http-client)",
    re.IGNORECASE,
)

# These campaign routes were exercised in production before the batch was mailed.
# The rows remain in gl_scans for audit, but they are not prospect activity.
PRELAUNCH_UNMAILED_SLUGS = {"lapeer-commercial"}
PRELAUNCH_CUTOFFS = {
    "bay-industrial": datetime(2026, 11, 11),
    "midland-industrial": datetime(2026, 11, 11),
    "saginaw-industrial": datetime(2026, 11, 11),
    "gladwin-industrial": datetime(2026, 11, 11),
    "arenac-industrial": datetime(2026, 11, 11),
    "ogemaw-industrial": datetime(2026, 11, 11),
}


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def session_digest(scope: str, nonce: str) -> str:
    return hashlib.sha256(f"{scope}|{nonce}".encode("utf-8")).hexdigest()


def client_ip_digest(ip: str) -> str:
    if not ip:
        return ""
    # gl_scans.ip is VARCHAR(60). Keep the algorithm label plus 212 bits of
    # one-way digest so PostgreSQL can persist the privacy-reduced value.
    return "sha256:" + hashlib.sha256(ip.encode("utf-8")).hexdigest()[:53]


def is_automated_user_agent(user_agent: str | None) -> bool:
    ua = (user_agent or "").strip()
    return not ua or ua == "Mozilla/5.0" or bool(AUTOMATION_UA_RE.search(ua))


def classify_legacy_event(
    event_type: str,
    slug: str,
    user_agent: str | None,
    created_at: datetime | None = None,
) -> tuple[str, str]:
    """Conservative, deterministic cleanup contract for retained legacy rows."""
    if not (slug or "").strip():
        return "excluded", "missing_campaign"
    if event_type in {"scan", "form_submit", "sms_tap"} and is_automated_user_agent(user_agent):
        return "excluded", "automated_request"
    if slug in PRELAUNCH_UNMAILED_SLUGS:
        return "excluded", "prelaunch_test_unmailed_campaign"
    cutoff = PRELAUNCH_CUTOFFS.get(slug)
    if cutoff and created_at and created_at < cutoff:
        return "excluded", "prelaunch_test_before_mail_date"
    return "valid", "source_event"
