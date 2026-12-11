"""
Golden Letter Landing Pages + Analytics
Routes:
  GET  /gl/<slug>          — generic landing page (does not count previews)
  GET  /gl/r/<token>       — recipient-specific landing page
  POST /gl/*/engage        — browser-confirmed, deduplicated scan event
  POST /gl/*/submit        — form submission → DB + FUB
"""
from __future__ import annotations
from flask import Blueprint, render_template, request, redirect, send_file, abort, jsonify
from flask_login import login_required
from datetime import datetime, timedelta
from app import db
from app.models import GLFUBIntent, GLRecipient, GLScan
from app.gl_tracking import (
    client_ip_digest,
    is_automated_user_agent,
    session_digest,
    token_digest,
)
from app.google_token import decode_google_token_json
from app.gl_metrics import (
    build_financial_summary,
    canonical_residential_events,
    commercial_batches_by_slug,
    parse_company_mailings,
)
import os, io, json, hashlib, logging, re, requests as http, uuid

log = logging.getLogger(__name__)

bp = Blueprint('gl', __name__, url_prefix='/gl')

BASE_URL = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "web-production-1adf7.up.railway.app")


@bp.route("/debug/sheets")
def gl_debug_sheets():
    """Unauthenticated debug endpoint — tests Google Sheets connectivity."""
    import os as _os
    result = {"env_var_set": False, "token_parsed": False, "token_expired": None,
              "refresh_ok": None, "sheets_ok": False, "rows_resi": 0,
              "rows_2026": 0, "rows_2025": 0, "area_meta_count": 0, "error": None}
    try:
        _tok = _os.environ.get("GOOGLE_TOKEN_JSON_FOR_RAILWAY", "")
        result["env_var_set"] = bool(_tok)
        result["env_var_len"] = len(_tok)
        if not _tok:
            return jsonify(result)
        _td = decode_google_token_json(_tok)
        result["token_parsed"] = True
        result["token_account"] = _td.get("account", "?")
        result["token_expiry"] = _td.get("expiry", "?")
        from google.oauth2.credentials import Credentials as GC
        import google.auth.transport.requests as _gtr
        _gc = GC.from_authorized_user_info(_td)
        result["token_expired"] = _gc.expired
        result["has_refresh_token"] = bool(_gc.refresh_token)
        if _gc.expired and _gc.refresh_token:
            _gc.refresh(_gtr.Request())
            result["refresh_ok"] = True
        from googleapiclient.discovery import build as gb
        _gsvc = gb("sheets", "v4", credentials=_gc)
        SID = "1nwEtJad8T3iY5OL6bJ4SNy2rdmuxBv0k4ap_UQ03Axo"
        r1 = _gsvc.spreadsheets().values().get(spreadsheetId=SID, range="'Residential GLs Schedule'!A:S").execute().get("values", [])
        r2 = _gsvc.spreadsheets().values().get(spreadsheetId=SID, range="'2026 Company Mailings'!A:N").execute().get("values", [])
        r3 = _gsvc.spreadsheets().values().get(spreadsheetId=SID, range="'2025 Company Mailings'!A:Q").execute().get("values", [])
        result["sheets_ok"] = True
        result["rows_resi"] = len(r1)
        result["rows_2026"] = len(r2)
        result["rows_2025"] = len(r3)
        # count mailable resi rows
        mailable = sum(1 for r in r1[1:] if len(r) > 17 and r[17].strip() and len(r) > 4 and r[4].strip())
        result["mailable_resi_rows"] = mailable
        mailable26 = sum(1 for r in r2[2:] if len(r) > 13 and r[13].strip() and len(r) > 3 and r[3].strip())
        result["mailable_2026_rows"] = mailable26
        mailable25 = sum(1 for r in r3[2:] if len(r) > 14 and r[14].strip() and len(r) > 3 and r[3].strip())
        result["mailable_2025_rows"] = mailable25
    except Exception as e:
        result["error"] = str(e)
    return jsonify(result)

# ── Phone map: slug → (display, e164) ─────────────────────────────────────────
PHONE_MAP = {
    # Macomb County Industrial
    "fraser-industrial":          ("(586) 300-2597", "15863002597"),
    "macomb-industrial":          ("(586) 300-2597", "15863002597"),
    "roseville-industrial":       ("(586) 300-2597", "15863002597"),
    "chesterfield-industrial":    ("(586) 300-2597", "15863002597"),
    # Macomb County Retail
    "fraser-retail":              ("(586) 301-6201", "15863016201"),
    "macomb-retail":              ("(586) 301-6201", "15863016201"),
    # Oakland County Industrial
    "oakland-industrial":         ("(248) 970-9231", "12489702319"),
    "highland-industrial":        ("(248) 970-9231", "12489702319"),
    "white-lake-industrial":      ("(248) 970-9231", "12489702319"),
    "waterford-industrial":       ("(248) 970-9231", "12489702319"),
    "commerce-township-industrial": ("(248) 970-9231", "12489702319"),
    "hazel-park-industrial":      ("(248) 970-9231", "12489702319"),
    "oak-park-industrial":        ("(248) 970-9231", "12489702319"),
    "springfield-twp-industrial": ("(248) 970-9231", "12489702319"),
    "south-lyon-industrial":      ("(248) 970-9231", "12489702319"),
    "independence-twp-industrial": ("(248) 970-9231", "12489702319"),
    # Oakland County Retail
    "west-bloomfield-industrial": ("(248) 970-9231", "12489702319"),
    "royal-oak-industrial":       ("(248) 970-9231", "12489702319"),
    "milford-industrial":         ("(248) 970-9231", "12489702319"),
    "ferndale-industrial":        ("(248) 970-9231", "12489702319"),
    "clarkston-industrial":       ("(248) 970-9231", "12489702319"),
    # Oakland County Retail
    "highland-retail":            ("(248) 629-2036", "12486292036"),
    "oakland-retail":             ("(248) 629-2036", "12486292036"),
    # Wayne County Industrial
    "wayne-industrial":           ("(313) 474-5937", "13134745937"),
    "taylor-industrial":          ("(313) 474-5937", "13134745937"),
    "wyandotte-industrial":       ("(313) 474-5937", "13134745937"),
    "dearborn-industrial":        ("(313) 474-5937", "13134745937"),
    "dearborn-heights-industrial": ("(313) 474-5937", "13134745937"),
    "brownstown-twp-industrial":  ("(313) 474-5937", "13134745937"),
    "northville-industrial":      ("(313) 474-5937", "13134745937"),
    "woodhaven-industrial":       ("(313) 474-5937", "13134745937"),
    "trenton-industrial":         ("(313) 474-5937", "13134745937"),
    "southgate-industrial":       ("(313) 474-5937", "13134745937"),
    "allen-park-industrial":      ("(313) 474-5937", "13134745937"),
    "dearborn-hts-industrial":    ("(313) 474-5937", "13134745937"),
    # Genesee County Industrial
    "flint-industrial":           ("(810) 207-6329", "18102076329"),
    "genesee-industrial":         ("(810) 207-6329", "18102076329"),
    "lapeer-industrial":          ("(810) 207-6329", "18102076329"),
    "lapeer-commercial":          ("(810) 207-6329", "18102076329"),
    # Genesee County Retail
    "flint-retail":               ("(810) 339-8306", "18103398306"),
    "genesee-retail":             ("(810) 339-8306", "18103398306"),
    # Washtenaw County
    "washtenaw-industrial":       ("(734) 821-3877", "17348213877"),
    "dexter-industrial":          ("(734) 821-3877", "17348213877"),
    "ypsilanti-industrial":       ("(734) 821-3877", "17348213877"),
    # Livingston County
    "livingston-industrial":      ("(517) 618-9157", "15176189157"),
    # Dedicated Bryan Besaw three-county Industrial GL team inbox (FUB #62).
    "bay-industrial":             ("(989) 439-8455", "19894398455"),
    "midland-industrial":         ("(989) 439-8455", "19894398455"),
    "saginaw-industrial":         ("(989) 439-8455", "19894398455"),
    "gladwin-industrial":           ("(989) 439-8455", "19894398455"),
    "arenac-industrial":            ("(989) 439-8455", "19894398455"),
    "ogemaw-industrial":            ("(989) 439-8455", "19894398455"),
}
# NO DEFAULT — missing slug = hard failure + alert. Never silently use wrong number.

# Reverse map: e164 digits → slug (for webhook routing)
PHONE_TO_SLUG = {v[1]: k for k, v in PHONE_MAP.items()}
# Genesee and Lapeer share the same inbound line and shared inbox. Phone-only
# replies cannot identify the printed county, so preserve the existing Genesee
# attribution instead of silently changing it when Lapeer is added.
PHONE_TO_SLUG["18102076329"] = "genesee-industrial"
# Phone-only replies cannot identify the printed county QR. Attribute to the
# shared campaign, not erroneously to whichever slug appears last in the map.
PHONE_TO_SLUG["19894398455"] = "bryan-mid-michigan-industrial"

FUB_TAG       = "Commercial Golden Letters"
FUB_BASE      = "https://api.followupboss.com/v1"

# Slug → FUB Shared Inbox ID (SMS routing — first responder wins)
SLUG_INBOX = {
    "fraser-industrial":     45,
    "macomb-industrial":     45,
    "fraser-retail":         48,
    "macomb-retail":         48,
    "flint-industrial":      46,
    "genesee-industrial":    46,
    "lapeer-industrial":     46,
    "lapeer-commercial":     46,
    "flint-retail":          49,
    "genesee-retail":        49,
    "oakland-industrial":    43,
    "highland-industrial":   43,
    "hazel-park-industrial": 43,
    "oak-park-industrial":   43,
    "springfield-twp-industrial": 43,
    "south-lyon-industrial": 43,
    "independence-twp-industrial": 43,
    "oakland-retail":        50,
    "highland-retail":       50,
    "washtenaw-industrial":  51,
    "dexter-industrial":     51,
    "wayne-industrial":      53,
    "livingston-industrial": 54,
    "dearborn-industrial":   53,
    "dearborn-heights-industrial": 53,
    "brownstown-twp-industrial": 53,
    "northville-industrial": 53,
    "woodhaven-industrial":       53,
    "trenton-industrial":         53,
    "southgate-industrial":       53,
    "allen-park-industrial":      53,
    "dearborn-hts-industrial":    53,
    "west-bloomfield-industrial": 43,
    "royal-oak-industrial":       43,
    "milford-industrial":         43,
    "ferndale-industrial":        43,
    "clarkston-industrial":       43,
    "ypsilanti-industrial":       51,
    "bay-industrial":             62,
    "midland-industrial":         62,
    "saginaw-industrial":         62,
    "gladwin-industrial":           62,
    "arenac-industrial":            62,
    "ogemaw-industrial":            62,
}
# New or unowned contacts use the established campaign group routes.
DIRECT_GL_AGENT_BY_SLUG = {}

# Verified recipient QR engagements create an additive task without changing
# contact assignment or pond placement. Lapeer territory belongs to Ryan Ebert.
RECIPIENT_TASK_AGENT_BY_SLUG = {
    "lapeer-commercial": 121,
}

# Slug → FUB CRE Group ID (form submission — round-robin across live members)
SLUG_GROUP = {
    "fraser-industrial":     23,
    "macomb-industrial":     23,
    "oakland-industrial":    22,
    "highland-industrial":   22,
    "flint-industrial":      27,
    "genesee-industrial":    27,
    "lapeer-industrial":     28,
    "lapeer-commercial":     28,
    "livingston-industrial": 25,
    "washtenaw-industrial":  24,
    "wayne-industrial":      26,
    "dearborn-industrial":   26,
    "dearborn-heights-industrial": 26,
    "brownstown-twp-industrial": 26,
    "northville-industrial": 26,
    "springfield-twp-industrial": 22,
    "south-lyon-industrial": 22,
    "independence-twp-industrial": 22,
    "washtenaw-industrial":  24,
    "dexter-industrial":     24,
    "ypsilanti-industrial":  24,
    "woodhaven-industrial":  26,
    "trenton-industrial":    26,
    "southgate-industrial":  26,
    "allen-park-industrial": 26,
    "dearborn-hts-industrial": 26,
    "west-bloomfield-industrial": 22,
    "royal-oak-industrial":  22,
    "milford-industrial":    22,
    "ferndale-industrial":   22,
    "clarkston-industrial":  22,
    "bay-industrial":               32,
    "midland-industrial":           32,
    "saginaw-industrial":           32,
    "gladwin-industrial":           32,
    "arenac-industrial":            32,
    "ogemaw-industrial":            32,
    "bryan-mid-michigan-industrial": 32,
}

# Non-agent pond IDs — eligible for reassignment (VA Support etc.)
NON_AGENT_ASSIGNED_IDS = {6}

# AP ID applied on create or reassignment
CRE_GL_AP_ID = 259


def _lookup(slug: str):
    if slug not in PHONE_MAP:
        # Hard failure — never silently default to wrong number
        import os, requests as _req
        msg = f"🚨 CRE GL MISSING SLUG: '{slug}' has no phone mapping. Landing page will be broken until this is added to PHONE_MAP in gl.py."
        log.error(msg)
        try:
            _req.post("https://discord.com/api/webhooks/placeholder", json={"content": msg}, timeout=5)
        except Exception:
            pass
        raise ValueError(msg)
    phone_display, phone_raw = PHONE_MAP[slug]
    parts = slug.split("-")
    city     = " ".join(p.title() for p in parts[:-1]) if len(parts) > 1 else slug.title()
    vertical = parts[-1].title() if parts else "Commercial"
    return phone_display, phone_raw, city, vertical


def _get_group_members(group_id: int, headers: dict) -> list:
    """Fetch current member IDs from a FUB group (live, no hardcoding)."""
    try:
        r = http.get(f"{FUB_BASE}/groups/{group_id}", headers=headers, timeout=15)
        if r.status_code == 200:
            members = r.json().get("members", r.json().get("users", []))
            return [m["id"] for m in members if m.get("id")]
    except Exception as e:
        log.warning(f"GL: Could not fetch group {group_id} members: {e}")
    return []


def _get_rr_index(group_id: int, member_count: int) -> tuple:
    """Get and advance round-robin index for a group. Stored in gl_rr_state table."""
    try:
        from app.models import GLRoundRobin
        state = GLRoundRobin.query.filter_by(group_id=group_id).first()
        if not state:
            state = GLRoundRobin(group_id=group_id, next_index=0)
            db.session.add(state)
        idx = state.next_index % member_count
        state.next_index = (idx + 1) % member_count
        db.session.commit()
        return idx
    except Exception as e:
        log.warning(f"GL: RR index error for group {group_id}: {e}")
        return 0


def _is_real_agent(assigned_id, assigned_to: str) -> bool:
    """Returns True if the current assignee is a real agent (not a pond/VA)."""
    if not assigned_id:
        return False
    if assigned_id in NON_AGENT_ASSIGNED_IDS:
        return False
    # FUB pond assignments show as None or a system user — check by name patterns
    pond_keywords = ["pond", "va support", "support", "unassigned", "joseph delia", "joe delia"]
    name_lower = (assigned_to or "").lower()
    if any(k in name_lower for k in pond_keywords):
        return False
    return True


def _apply_ap(person_id, headers: dict, slug: str = ""):
    """Apply this campaign's GL Action Plan without changing legacy routes."""
    plan_id = 194 if SLUG_GROUP.get(slug) == 32 else CRE_GL_AP_ID
    try:
        r = http.post(f"{FUB_BASE}/actionPlansPeople",
                      json={"actionPlanId": plan_id, "personId": person_id},
                      headers=headers, timeout=15)
        if r.status_code not in (200, 201):
            log.warning(f"GL: AP apply failed {r.status_code}: {r.text[:100]}")
    except Exception as e:
        log.warning(f"GL: AP apply exception: {e}")


def _normalize_address(addr: str) -> str:
    """
    Normalize an address string for fuzzy comparison.
    Lowercases, expands common abbreviations, strips unit/suite/apt suffixes,
    strips state + zip from the tail, and collapses whitespace.
    """
    import re
    a = addr.lower().strip()
    # Expand abbreviations
    abbrevs = {
        r'\bst\b\.?':   'street',
        r'\bave\b\.?':  'avenue',
        r'\bblvd\b\.?': 'boulevard',
        r'\bdr\b\.?':   'drive',
        r'\brd\b\.?':   'road',
        r'\bln\b\.?':   'lane',
        r'\bct\b\.?':   'court',
        r'\bpl\b\.?':   'place',
        r'\bpkwy\b\.?': 'parkway',
        r'\bhwy\b\.?':  'highway',
        r'\bsq\b\.?':   'square',
        r'\bter\b\.?':  'terrace',
        r'\bcir\b\.?':  'circle',
    }
    for pattern, replacement in abbrevs.items():
        a = re.sub(pattern, replacement, a)
    # Strip unit/suite/apt
    a = re.sub(r'\b(suite|ste|unit|apt|#)\s*[\w-]+', '', a)
    # Strip state abbreviation + zip from tail (e.g. ", MI 48306" or "MI 48306")
    a = re.sub(r',?\s+[a-z]{2}\s+\d{5}(-\d{4})?$', '', a)
    # Collapse whitespace + punctuation
    a = re.sub(r'[,]+', ' ', a)
    a = re.sub(r'\s+', ' ', a).strip()
    return a


def _fub_find_by_address(address: str, headers: dict) -> dict | None:
    """
    Search FUB for an existing contact by address.
    Normalizes both the query address and stored addresses for comparison.
    Returns the first matching person dict, or None.
    """
    import re
    norm_query = _normalize_address(address)
    # Extract street number to anchor the match
    street_num_match = re.match(r'^(\d+)', norm_query)
    street_num = street_num_match.group(1) if street_num_match else None

    # Search FUB by street (first word chunk before any comma)
    search_term = norm_query.split()[0:3]  # "123 main street" → first 3 tokens
    try:
        r = http.get(f"{FUB_BASE}/people",
                     params={"q": " ".join(search_term), "limit": 10},
                     headers=headers, timeout=15)
        if r.status_code != 200:
            return None
        people = r.json().get("people", [])
    except Exception as e:
        log.warning(f"GL: address FUB search error: {e}")
        return None

    for person in people:
        stored_addrs = person.get("addresses", [])
        if not stored_addrs:
            continue
        for addr_obj in stored_addrs:
            raw = addr_obj.get("street") or addr_obj.get("value") or ""
            if not raw:
                continue
            norm_stored = _normalize_address(raw)
            # Must share street number AND enough of the normalized string
            if street_num and not norm_stored.startswith(street_num):
                continue
            # Check at least 80% token overlap
            q_tokens = set(norm_query.split())
            s_tokens = set(norm_stored.split())
            if q_tokens and len(q_tokens & s_tokens) / len(q_tokens) >= 0.8:
                log.info(f"GL: address match — query='{norm_query}' stored='{norm_stored}' personId={person.get('id')}")
                return person
    return None


def _batchdata_enrich(address: str) -> dict:
    """
    Skip-trace an address via BatchData BEFORE creating the FUB contact.
    Returns dict with keys: name, phones (list), emails (list).
    Returns empty dict on any failure — caller falls back to form data.
    Same pattern as gl2_fello_scan_processor.py resi flow.
    """
    try:
        import sys as _sys
        _sys.path.insert(0, "/Users/edentdg/.hermes/scripts")
        from vault_cache_reader import read_credential as _rc
        bd_key = os.environ.get("BATCHDATA_API_KEY") or os.environ.get("EDEN_JET_SHARE__BATCH_DATA_API__CREDENTIAL") or _rc(
            "Eden + Jet Share", "Batch Data API", "credential")
        if not bd_key:
            log.warning("GL: BatchData key not found — skipping pre-enrichment")
            return {}

        # Parse address into structured fields for BatchData
        parts = [p.strip() for p in address.split(",")]
        street = parts[0] if parts else address
        city_   = parts[1].strip() if len(parts) > 1 else ""
        sv      = parts[2].strip().split() if len(parts) > 2 else []
        state_  = sv[0] if sv else "MI"
        zip_    = sv[1] if len(sv) > 1 else ""

        body = {"requests": [{"propertyAddress": {
            "street": street, "city": city_, "state": state_,
            **({"zip": zip_} if zip_ else {})
        }}]}

        bd_headers = {"Authorization": f"Bearer {bd_key}", "Content-Type": "application/json"}
        r = http.post("https://api.batchdata.com/api/v1/property/skip-trace",
                      json=body, headers=bd_headers, timeout=15)
        if r.status_code != 200:
            log.warning(f"GL: BatchData returned {r.status_code}")
            return {}

        persons = r.json().get("results", {}).get("persons", [])
        if not persons or persons[0].get("meta", {}).get("error"):
            log.info(f"GL: BatchData no match for {address}")
            return {}

        p = persons[0]
        # Only accept if address was valid (not a made-up address)
        if not r.json().get("results", {}).get("persons", [{}])[0].get("propertyAddress", {}).get("addressValidity", "Valid") == "Invalid":
            full_name = p.get("name", {}).get("full", "").strip()
            phones = [
                ph.get("number", "") for ph in p.get("phoneNumbers", [])
                if ph.get("number") and len("".join(d for d in ph.get("number","") if d.isdigit())) >= 10
            ][:3]
            emails = [e.get("email", "") for e in p.get("emails", []) if e.get("email")][:2]
            if full_name or phones:
                log.info(f"GL: BatchData enriched '{address}' → '{full_name}' | {len(phones)} phones")
                return {"name": full_name, "phones": phones, "emails": emails}

        return {}
    except Exception as e:
        log.warning(f"GL: BatchData pre-enrichment exception: {e}")
        return {}


def _fub_push(name: str, phone: str, address: str, slug: str, city: str, vertical: str,
              skip_trace_result: dict = None):
    """
    Push a CRE GL form lead to FUB with full routing logic.

    Pre-enrichment (same as resi GL2 pipeline):
      Before any FUB call, attempts BatchData skip-trace on the address.
      If BatchData returns a real name/phones, those are used instead of
      form data — so the contact lands in FUB fully enriched from the start.
      Falls back to form-submitted data (or 'Property Owner' placeholder) on miss.

    skip_trace_result: dict returned by _batchdata_enrich (may be empty {}).
      - Non-empty → skip trace succeeded. Tag: 'COMPLETED Skip Trace CRE GL'
      - Empty     → skip trace ran but found nothing. Tag: 'FAILED Skip Trace CRE GL'
                    Note line added so agents know not to re-run it.

    Dedup order:
      1. Phone match (if phone provided)
      2. Address match (normalized fuzzy — always attempted)

    Routing rules:
      A. Existing contacts keep their assignment and pond placement. Additive fields,
         AP, note, and campaign-routed task only.
      B. New contacts may be created with the approved campaign assignment.
      C. Empty address submissions are rejected by the caller.

    RULE: NEVER mutate ownership or pond placement on an existing contact from this public form.
    Returns (fub_id, status)
    """
    try:
        import sys, base64
        fub_key = os.environ.get("FUB_API_KEY", "")
        if not fub_key:
            try:
                sys.path.insert(0, "/Users/edentdg/.hermes/scripts")
                from vault_cache_reader import read_credential
                fub_key = read_credential("Jet-Automations", "Jet FUb Key 6.3.26", "API Key")
            except Exception:
                pass
        if not fub_key:
            log.warning("GL: FUB key not found")
            return None, "no_key"

        auth_header = base64.b64encode(f"{fub_key}:".encode()).decode()
        headers = {
            "Authorization": f"Basic {auth_header}",
            "Content-Type": "application/json",
            "X-System": "TDG-GL-Landing",
            "X-System-Key": fub_key,
        }

        city_vertical_tag = f"CGL - {city} {vertical}"

        # ── Skip trace tags + note line ───────────────────────────────────────
        # skip_trace_result is None if called without enrichment (legacy path),
        # non-empty dict = enrichment succeeded, empty dict = ran but no match.
        st_result = skip_trace_result or {}
        st_ran = skip_trace_result is not None  # False only if never called
        if st_ran and st_result:
            st_tag = "COMPLETED Skip Trace CRE GL"
            st_note = f"Skip trace ran at submit time — found: {st_result.get('name','') or 'name unknown'} | {len(st_result.get('phones',[]))} phone(s) | {len(st_result.get('emails',[]))} email(s)"
        elif st_ran and not st_result:
            st_tag = "FAILED Skip Trace CRE GL"
            st_note = "Skip trace ran at submit time — no contact info found (likely LLC-owned). Do NOT re-run skip trace manually."
        else:
            st_tag = None
            st_note = None

        all_tags = [FUB_TAG, city_vertical_tag]
        if st_tag:
            all_tags.append(st_tag)

        note_parts = ["Commercial Golden Letter lead via form submission",
                      f"City/Vertical: {city} {vertical}"]
        if address:
            note_parts.append(f"Property Address: {address}")
        if st_note:
            note_parts.append(st_note)
        note_text = " | ".join(note_parts)

        # ── Get group members for round-robin ────────────────────────────────
        group_id = SLUG_GROUP.get(slug)
        direct_agent = DIRECT_GL_AGENT_BY_SLUG.get(slug)
        group_members = _get_group_members(group_id, headers) if group_id else []
        if group_id == 32 and group_members != [99]:
            log.error("GL: CRE Mid Michigan membership unexpected; refusing form write")
            return None, "group_unavailable"
        if not group_members and not direct_agent:
            log.warning(f"GL: No group members found for slug '{slug}' group {group_id}")

        def pick_next_agent():
            if direct_agent:
                return direct_agent
            if not group_members:
                return None
            idx = _get_rr_index(group_id, len(group_members))
            return group_members[idx]

        # ── Step 1: Dedup by phone ───────────────────────────────────────────
        existing = None
        if phone:
            clean_phone = ''.join(c for c in phone if c.isdigit())
            r_check = http.get(f"{FUB_BASE}/people",
                               params={"phone": clean_phone, "limit": 1},
                               headers=headers, timeout=15)
            if r_check.status_code == 200:
                people = r_check.json().get("people", [])
                if people:
                    existing = people[0]
                    log.info(f"GL: Phone match → FUB {existing.get('id')}")

        # ── Step 2: Dedup by address (if no phone match) ─────────────────────
        if not existing and address:
            existing = _fub_find_by_address(address, headers)
            if existing:
                log.info(f"GL: Address match → FUB {existing.get('id')}")

        # ── Helper: extract assignment from a FUB person dict ────────────────
        def _parse_assignment(person: dict):
            assigned_to_raw = person.get("assignedTo")
            assigned_id = (
                person.get("assignedUserId")
                or (assigned_to_raw.get("id") if isinstance(assigned_to_raw, dict) else None)
            )
            assigned_name = (
                assigned_to_raw if isinstance(assigned_to_raw, str)
                else ((assigned_to_raw or {}).get("name", "") if isinstance(assigned_to_raw, dict) else "")
            )
            pond_id = person.get("assignedPondId") or None
            return assigned_id, assigned_name, pond_id

        # ── Existing contact routing ─────────────────────────────────────────
        if existing:
            existing_id = existing.get("id")
            assigned_id, assigned_name, pond_id = _parse_assignment(existing)
            has_real_agent = _is_real_agent(assigned_id, assigned_name)

            # HARD RULE: never overwrite existing FUB data — only ADD.
            # Merge tags: union of what FUB already has + new tags.
            existing_tags = existing.get("tags") or []
            merged_tags = list(dict.fromkeys(existing_tags + all_tags))  # dedup, preserve order

            # Merge addresses: only append if the street isn't already on the contact.
            existing_addrs = existing.get("addresses") or []
            existing_streets = {(a.get("street") or "").lower().strip() for a in existing_addrs}
            addr_to_add = None
            if address and address.lower().strip() not in existing_streets:
                addr_to_add = {"street": address, "type": "property"}
            merged_addrs = existing_addrs + ([addr_to_add] if addr_to_add else [])

            # Merge phones: only append if the number isn't already on the contact.
            existing_phones = existing.get("phones") or []
            existing_phone_vals = {(p.get("value") or "").replace(" ","").replace("-","").replace("(","").replace(")","") for p in existing_phones}
            phone_clean = ''.join(c for c in (phone or "") if c.isdigit())
            phone_to_add = None
            if phone_clean and phone_clean not in existing_phone_vals and not any(phone_clean in v for v in existing_phone_vals):
                phone_to_add = {"value": phone, "type": "mobile"}
            merged_phones = existing_phones + ([phone_to_add] if phone_to_add else [])

            # Public form activity may add fields, tags, a note, AP, and a routed task,
            # but it never mutates existing contact ownership or pond placement.
            update = {"tags": all_tags}
            if addr_to_add:
                update["addresses"] = [addr_to_add]
            if phone_to_add:
                update["phones"] = [phone_to_add]
            r = http.put(
                f"{FUB_BASE}/people/{existing_id}",
                params={"mergeTags": "true", "mergeFields": "true"},
                json=update, headers=headers, timeout=15,
            )
            if r.status_code not in (200, 201):
                raise RuntimeError(f"FUB existing-person merge failed: {r.status_code}")
            _apply_ap(existing_id, headers, slug)
            note_response = http.post(
                f"{FUB_BASE}/notes",
                json={"personId": existing_id, "body": note_text},
                headers=headers, timeout=15,
            )
            if note_response.status_code not in (200, 201):
                raise RuntimeError(f"FUB generic note failed: {note_response.status_code}")
            task_owner = pick_next_agent()
            if task_owner:
                from zoneinfo import ZoneInfo
                address_key = hashlib.sha256(address.encode("utf-8")).hexdigest()[:12]
                task_name = f"[CRE-GL-FORM:{slug}:{address_key}] Follow up: {address}"[:200]
                task_response = http.post(
                    f"{FUB_BASE}/tasks",
                    json={
                        "personId": int(existing_id),
                        "name": task_name,
                        "dueDate": datetime.now(ZoneInfo("America/New_York")).date().isoformat(),
                        "assignedUserId": int(task_owner),
                    },
                    headers=headers, timeout=15,
                )
                if task_response.status_code not in (200, 201):
                    raise RuntimeError(f"FUB generic task failed: {task_response.status_code}")
            status = "tagged_existing_agent" if has_real_agent else "tasked_existing_pond"
            log.info("GL: existing contact %s preserved; task routed to %s", existing_id, task_owner)
            return str(existing_id), status

        # ── Rule D: New contact — create with round-robin assignment ─────────
        next_agent = pick_next_agent()
        inbox_id = SLUG_INBOX.get(slug)

        payload = {
            "tags": all_tags,
            "source": "Commercial Golden Letter",
            "sourceUrl": f"https://gl.tdgcommercialre.com/gl/{slug}",
        }
        if next_agent:
            payload["assignedUserId"] = next_agent
        # Note: sharedInboxId is not supported on people create — removed
        if phone:
            payload["phones"] = [{"value": phone, "type": "mobile"}]
        if address:
            payload["addresses"] = [{"street": address, "type": "property"}]

        # FUB requires at least one identifier — use placeholder when no name/phone
        # so address-only submissions (skip-trace workflow) still get created.
        if name:
            parts = name.strip().split(None, 1)
            payload["firstName"] = parts[0]
            if len(parts) > 1:
                payload["lastName"] = parts[1]
        else:
            payload["firstName"] = "Property"
            payload["lastName"] = "Owner"

        r = http.post(f"{FUB_BASE}/people", json=payload, headers=headers, timeout=15)
        if r.status_code in (200, 201):
            fub_id = r.json().get("id") or r.json().get("person", {}).get("id")
            if fub_id:
                _apply_ap(fub_id, headers, slug)
                http.post(f"{FUB_BASE}/notes",
                          json={"personId": fub_id, "body": note_text},
                          headers=headers, timeout=15)
            log.info(f"GL: Rule D — created FUB {fub_id} assigned to agent {next_agent} + AP")
            return str(fub_id) if fub_id else None, "created"
        elif r.status_code == 409:
            dup_id = r.json().get("id")
            if dup_id:
                http.put(f"{FUB_BASE}/people/{dup_id}",
                         json={"tags": all_tags},
                         headers=headers, timeout=15)
                return str(dup_id), "updated"
        log.warning(f"GL: FUB create failed {r.status_code}: {r.text[:200]}")
        return None, "error"

    except Exception as e:
        log.error(f"GL: FUB push exception: {e}")
        return None, "error"


def _log_event(slug, city, vertical, event_type, name=None, phone=None,
               address=None, fub_id=None, fub_status=None, recipient_id=None,
               session_hash=None, payload_hash=None, quality_status="valid", quality_reason="source_event"):
    """Write a retained, quality-labeled GL event row to the database."""
    try:
        raw_ip = request.access_route[0] if request.access_route else (request.remote_addr or "")
        row = GLScan(
            slug=slug, city=city, vertical=vertical,
            event_type=event_type, name=name, phone=phone, address=address,
            fub_id=fub_id, fub_status=fub_status,
            recipient_id=recipient_id, session_hash=session_hash,
            payload_hash=payload_hash,
            quality_status=quality_status, quality_reason=quality_reason,
            reviewed_at=datetime.utcnow(),
            ip=client_ip_digest(raw_ip),
            user_agent=request.headers.get("User-Agent", "")[:300],
        )
        db.session.add(row)
        db.session.commit()
        return row
    except Exception as e:
        db.session.rollback()
        log.error(f"GL: DB log failed: {e}")
        return None


def _fub_headers():
    """Build FUB headers without exposing credentials in logs or responses."""
    import base64
    fub_key = os.environ.get("FUB_API_KEY", "")
    if not fub_key:
        raise RuntimeError("FUB API key unavailable")
    auth_header = base64.b64encode(f"{fub_key}:".encode()).decode()
    return {
        "Authorization": f"Basic {auth_header}",
        "Content-Type": "application/json",
        "X-System": "TDG-GL-Recipient-Scan",
        "X-System-Key": fub_key,
    }


def _intent_marker(recipient: GLRecipient, kind: str) -> str:
    label = "SCAN" if kind == "note" else "TASK"
    return f"[CRE-GL-{label}:{recipient.campaign_slug}:{recipient.property_id}]"


def _reserve_activation_intents(recipient: GLRecipient) -> list[GLFUBIntent]:
    """Create one durable intent per provider effect. Unique keys make retries local-idempotent."""
    from sqlalchemy.exc import IntegrityError

    for kind in ("tags", "note", "task"):
        key = f"scan:{recipient.campaign_slug}:{recipient.property_id}:{kind}"
        if GLFUBIntent.query.filter_by(intent_key=key).first():
            continue
        try:
            with db.session.begin_nested():
                db.session.add(GLFUBIntent(
                    recipient_id=recipient.id,
                    intent_key=key,
                    kind=kind,
                    state="pending",
                ))
                db.session.flush()
        except IntegrityError:
            pass
    db.session.commit()
    return GLFUBIntent.query.filter_by(recipient_id=recipient.id).order_by(GLFUBIntent.id).all()


def _claim_fub_intent(intent_id: int) -> str | None:
    """Atomically claim one pending or safe-retry intent across Gunicorn workers."""
    attempt_id = str(uuid.uuid4())
    claimed = GLFUBIntent.query.filter(
        GLFUBIntent.id == intent_id,
        GLFUBIntent.state.in_(["pending", "error"]),
    ).update({
        GLFUBIntent.state: "processing",
        GLFUBIntent.attempt_id: attempt_id,
        GLFUBIntent.claimed_at: datetime.utcnow(),
        GLFUBIntent.last_error: None,
    }, synchronize_session=False)
    db.session.commit()
    return attempt_id if claimed == 1 else None


def _set_intent_state(intent_id: int, attempt_id: str, state: str, error: str | None = None) -> bool:
    values = {
        GLFUBIntent.state: state,
        GLFUBIntent.last_error: (error or None)[:1000] if error else None,
    }
    if state == "completed":
        values[GLFUBIntent.completed_at] = datetime.utcnow()
    updated = GLFUBIntent.query.filter_by(id=intent_id, attempt_id=attempt_id).update(
        values, synchronize_session=False
    )
    db.session.commit()
    return updated == 1


def _read_fub_person(recipient: GLRecipient, headers: dict) -> dict:
    response = http.get(
        f"{FUB_BASE}/people/{recipient.fub_person_id}", headers=headers, timeout=15
    )
    if response.status_code != 200:
        raise RuntimeError(f"FUB person read failed: {response.status_code}")
    person = response.json()
    if str(person.get("id")) != str(recipient.fub_person_id):
        raise RuntimeError("FUB person identity mismatch")
    return person


def _task_target_for_recipient(recipient: GLRecipient, headers: dict) -> int:
    """Choose only from the immutable recipient-task route, never mutable contact ownership."""
    direct_agent = RECIPIENT_TASK_AGENT_BY_SLUG.get(recipient.campaign_slug)
    if direct_agent:
        return int(direct_agent)
    group_id = SLUG_GROUP.get(recipient.campaign_slug)
    members = _get_group_members(group_id, headers) if group_id else []
    if not members:
        raise RuntimeError("No live FUB task-routing agent available")
    return int(members[_get_rr_index(group_id, len(members))])


def _process_fub_intent(intent_id: int) -> str:
    """Execute one fenced intent. Ambiguous note/task outcomes are never auto-retried."""
    attempt_id = _claim_fub_intent(intent_id)
    if not attempt_id:
        intent = db.session.get(GLFUBIntent, intent_id)
        return intent.state if intent else "missing"
    intent = db.session.get(GLFUBIntent, intent_id)
    recipient = db.session.get(GLRecipient, intent.recipient_id) if intent else None
    if not intent or not recipient:
        _set_intent_state(intent_id, attempt_id, "error", "recipient missing")
        return "error"

    sending = False
    try:
        headers = _fub_headers()
        person = _read_fub_person(recipient, headers)
        if intent.kind == "tags":
            tags = [tag for tag in (FUB_TAG, recipient.campaign_tag, "CRE GL QR Scan") if tag]
            if not _set_intent_state(intent_id, attempt_id, "sending"):
                return "lost_claim"
            sending = True
            response = http.put(
                f"{FUB_BASE}/people/{recipient.fub_person_id}",
                params={"mergeTags": "true"},
                json={"tags": tags}, headers=headers, timeout=15,
            )
            if response.status_code not in (200, 201):
                raise RuntimeError(f"FUB tag merge failed: {response.status_code}")
        elif intent.kind == "note":
            marker = _intent_marker(recipient, "note")
            response = http.get(
                f"{FUB_BASE}/notes",
                params={"personId": recipient.fub_person_id, "limit": 100},
                headers=headers, timeout=15,
            )
            if response.status_code != 200:
                raise RuntimeError(f"FUB notes read failed: {response.status_code}")
            if any(marker in (item.get("body") or "") for item in response.json().get("notes", [])):
                _set_intent_state(intent_id, attempt_id, "completed")
                return "completed"
            body = (
                f"{marker} Recipient scanned their individual Commercial Golden Letter QR code. "
                f"Property: {recipient.property_address}. Campaign: {recipient.campaign_tag or recipient.campaign_slug}. "
                "This is an intentional scan signal. DNC status does not exclude capture or agent follow-up."
            )
            if not _set_intent_state(intent_id, attempt_id, "sending"):
                return "lost_claim"
            sending = True
            response = http.post(
                f"{FUB_BASE}/notes",
                json={"personId": int(recipient.fub_person_id), "body": body},
                headers=headers, timeout=15,
            )
            if response.status_code not in (200, 201):
                raise RuntimeError(f"FUB note create failed: {response.status_code}")
        elif intent.kind == "task":
            marker = _intent_marker(recipient, "task")
            task_name = f"{marker} Call QR scanner: {recipient.property_address}"[:200]
            response = http.get(
                f"{FUB_BASE}/tasks",
                params={"personId": recipient.fub_person_id, "limit": 100},
                headers=headers, timeout=15,
            )
            if response.status_code != 200:
                raise RuntimeError(f"FUB tasks read failed: {response.status_code}")
            if any((item.get("name") or "") == task_name for item in response.json().get("tasks", [])):
                _set_intent_state(intent_id, attempt_id, "completed")
                return "completed"
            target_agent = _task_target_for_recipient(recipient, headers)
            from zoneinfo import ZoneInfo
            due_date = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
            if not _set_intent_state(intent_id, attempt_id, "sending"):
                return "lost_claim"
            sending = True
            response = http.post(
                f"{FUB_BASE}/tasks",
                json={
                    "personId": int(recipient.fub_person_id),
                    "name": task_name,
                    "dueDate": due_date,
                    "assignedUserId": target_agent,
                },
                headers=headers, timeout=15,
            )
            if response.status_code not in (200, 201):
                raise RuntimeError(f"FUB task create failed: {response.status_code}")
            recipient.assigned_user_id = target_agent
        else:
            raise RuntimeError(f"unsupported FUB intent kind: {intent.kind}")
        _set_intent_state(intent_id, attempt_id, "completed")
        return "completed"
    except Exception as exc:
        # Tag merges are idempotent. Note/task sends are acknowledgement-ambiguous
        # and therefore require readback or human reconciliation, never blind retry.
        state = "error" if intent.kind == "tags" or not sending else "unknown"
        _set_intent_state(intent_id, attempt_id, state, str(exc))
        log.exception("GL FUB intent failed intent_id=%s kind=%s", intent_id, intent.kind)
        return state


def _prepare_stale_intents(recipient_id: int) -> None:
    cutoff = datetime.utcnow() - timedelta(seconds=120)
    snapshots = GLFUBIntent.query.filter_by(recipient_id=recipient_id).filter(
        GLFUBIntent.state.in_(["processing", "sending"]),
        GLFUBIntent.claimed_at <= cutoff,
    ).all()
    for snapshot in snapshots:
        next_state = "error" if snapshot.state == "processing" or snapshot.kind == "tags" else "unknown"
        message = (
            "stale local claim released for safe retry"
            if next_state == "error"
            else "provider outcome unknown after stale send claim"
        )
        GLFUBIntent.query.filter(
            GLFUBIntent.id == snapshot.id,
            GLFUBIntent.attempt_id == snapshot.attempt_id,
            GLFUBIntent.state == snapshot.state,
            GLFUBIntent.claimed_at <= cutoff,
        ).update({
            GLFUBIntent.state: next_state,
            GLFUBIntent.last_error: message,
        }, synchronize_session=False)
    db.session.commit()


def _rollup_recipient_sync(recipient_id: int) -> str:
    recipient = db.session.get(GLRecipient, recipient_id)
    intents = GLFUBIntent.query.filter_by(recipient_id=recipient_id).all()
    states = {intent.state for intent in intents}
    if intents and states == {"completed"}:
        status = "synced"
        recipient.fub_synced_at = datetime.utcnow()
        recipient.fub_sync_error = None
    elif "unknown" in states:
        status = "unknown"
        recipient.fub_sync_error = "One or more FUB effects require readback reconciliation."
    elif "error" in states:
        status = "error"
        recipient.fub_sync_error = "One or more FUB effects failed before confirmation."
    else:
        status = "pending"
    recipient.fub_sync_status = status
    db.session.commit()
    return status


def _activate_recipient_in_fub(recipient_id: int) -> str:
    """Reserve and process uniquely keyed FUB effects without mutating contact ownership."""
    recipient = db.session.get(GLRecipient, recipient_id)
    if not recipient:
        return "missing_recipient"
    intents = _reserve_activation_intents(recipient)
    _prepare_stale_intents(recipient_id)
    for intent in intents:
        refreshed = db.session.get(GLFUBIntent, intent.id)
        if refreshed and refreshed.state in {"pending", "error"}:
            _process_fub_intent(refreshed.id)
    return _rollup_recipient_sync(recipient_id)


def _normalize_submission(raw: dict, *, require_address: bool = False) -> tuple[dict | None, str | None]:
    """Validate before normalization so truncation or Unicode cannot create a different contact."""
    limits = {"name": 120, "phone": 40, "email": 254, "intent": 50, "address": 300}
    raw_values = {key: str(raw.get(key) or "") for key in limits}
    for key, limit in limits.items():
        if len(raw_values[key]) > limit:
            return None, f"{key} is too long"
    values = {key: value.strip() for key, value in raw_values.items()}
    allowed_intents = {"property_evaluation", "considering_selling", "considering_leasing", "question"}
    if values["intent"] not in allowed_intents:
        return None, "invalid intent"
    if require_address and not values["address"]:
        return None, "address is required"
    if values["email"]:
        if not values["email"].isascii():
            return None, "email must use ASCII characters"
        local_part, domain = values["email"].rsplit("@", 1) if values["email"].count("@") == 1 else ("", "")
        labels = domain.split(".")
        valid_local = 1 <= len(local_part) <= 64 and not local_part.startswith(".") and not local_part.endswith(".") and ".." not in local_part and bool(
            re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+", local_part)
        )
        valid_domain = len(domain) <= 253 and len(labels) >= 2 and all(
            1 <= len(label) <= 63 and bool(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label))
            for label in labels
        )
        if not valid_local or not valid_domain:
            return None, "invalid email"
        values["email"] = values["email"].lower()
    if values["phone"]:
        match = re.fullmatch(r"(\+?[0-9(). -]+?)(?:\s?[xX]\s?([0-9]{1,6}))?", values["phone"])
        if not match:
            return None, "invalid phone"
        main_digits = "".join(character for character in match.group(1) if character.isdigit())
        if not 7 <= len(main_digits) <= 15:
            return None, "invalid phone"
    return values, None


def _submission_payload_hash(values: dict) -> str:
    return hashlib.sha256(
        json.dumps(values, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _prepare_stale_form_event(event_id: int) -> None:
    cutoff = datetime.utcnow() - timedelta(seconds=120)
    event = db.session.get(GLScan, event_id)
    if (
        not event
        or event.fub_status not in {"processing", "sending_contact", "sending_note"}
        or not event.fub_claimed_at
        or event.fub_claimed_at > cutoff
    ):
        return
    ambiguous_send = event.fub_status == "sending_note" or (
        event.fub_status == "sending_contact" and event.recipient_id is None
    )
    next_status = "unknown" if ambiguous_send else "retryable_error"
    GLScan.query.filter(
        GLScan.id == event_id,
        GLScan.fub_attempt_id == event.fub_attempt_id,
        GLScan.fub_status == event.fub_status,
        GLScan.fub_claimed_at <= cutoff,
    ).update({GLScan.fub_status: next_status}, synchronize_session=False)
    db.session.commit()


def _claim_form_event(event_id: int) -> str | None:
    _prepare_stale_form_event(event_id)
    attempt_id = str(uuid.uuid4())
    claimed = GLScan.query.filter(
        GLScan.id == event_id,
        GLScan.fub_status.in_(["pending", "retryable_error"]),
    ).update({
        GLScan.fub_status: "processing",
        GLScan.fub_attempt_id: attempt_id,
        GLScan.fub_claimed_at: datetime.utcnow(),
    }, synchronize_session=False)
    db.session.commit()
    return attempt_id if claimed == 1 else None


def _set_form_event_status(
    event_id: int, attempt_id: str, status: str, fub_id: str | None = None
) -> bool:
    values = {GLScan.fub_status: status}
    if fub_id:
        values[GLScan.fub_id] = str(fub_id)
    updated = GLScan.query.filter_by(id=event_id, fub_attempt_id=attempt_id).update(
        values, synchronize_session=False
    )
    db.session.commit()
    return updated == 1


def _complete_recipient_submission_in_fub(
    recipient_id: int, *, form_event_id: int, name: str = "", phone: str = "",
    email: str = "", intent: str = ""
) -> str:
    """Apply one locally reserved form effect; exact replays never create a second provider effect."""
    recipient = db.session.get(GLRecipient, recipient_id)
    if not recipient:
        return "missing_recipient"
    attempt_id = _claim_form_event(form_event_id)
    if not attempt_id:
        event = db.session.get(GLScan, form_event_id)
        return event.fub_status if event else "missing_form_event"
    _activate_recipient_in_fub(recipient_id)
    marker = f"[CRE-GL-SUBMIT:{recipient.campaign_slug}:{recipient.property_id}]"
    phase = "before_contact_write"
    try:
        headers = _fub_headers()
        person = _read_fub_person(recipient, headers)
        update = {
            "tags": [tag for tag in (
                FUB_TAG, recipient.campaign_tag, "CRE GL QR Scan", "CRE GL Full Submission"
            ) if tag]
        }
        if phone:
            update["phones"] = [{"value": phone, "type": "mobile"}]
        if email:
            update["emails"] = [{"value": email, "type": "personal"}]
        if not _set_form_event_status(
            form_event_id, attempt_id, "sending_contact", recipient.fub_person_id
        ):
            return "lost_claim"
        phase = "contact_write"
        response = http.put(
            f"{FUB_BASE}/people/{recipient.fub_person_id}",
            params={"mergeTags": "true", "mergeFields": "true"},
            json=update, headers=headers, timeout=15,
        )
        if response.status_code not in (200, 201):
            raise RuntimeError(f"FUB submission merge failed: {response.status_code}")
        if not _set_form_event_status(
            form_event_id, attempt_id, "contact_synced", recipient.fub_person_id
        ):
            return "lost_claim"
        phase = "before_note_write"

        response = http.get(
            f"{FUB_BASE}/notes",
            params={"personId": recipient.fub_person_id, "limit": 100},
            headers=headers, timeout=15,
        )
        if response.status_code != 200:
            raise RuntimeError(f"FUB notes read failed: {response.status_code}")
        if not any(marker in (item.get("body") or "") for item in response.json().get("notes", [])):
            body = (
                f"{marker} Completed the recipient-specific property evaluation form. "
                f"Property: {recipient.property_address}. Intent: {intent}. "
                f"Submitted name: {name or 'not provided'}. Phone provided: {'yes' if phone else 'no'}. "
                f"Email provided: {'yes' if email else 'no'}."
            )
            if not _set_form_event_status(
                form_event_id, attempt_id, "sending_note", recipient.fub_person_id
            ):
                return "lost_claim"
            phase = "note_write"
            response = http.post(
                f"{FUB_BASE}/notes",
                json={"personId": int(recipient.fub_person_id), "body": body},
                headers=headers, timeout=15,
            )
            if response.status_code not in (200, 201):
                raise RuntimeError(f"FUB submission note failed: {response.status_code}")
        _set_form_event_status(
            form_event_id, attempt_id, "synced", recipient.fub_person_id
        )
        return "synced"
    except Exception as exc:
        status = "unknown" if phase == "note_write" else "retryable_error"
        _set_form_event_status(
            form_event_id, attempt_id, status, recipient.fub_person_id
        )
        log.exception("GL recipient form sync failed recipient_id=%s phase=%s", recipient_id, phase)
        return status


def _recipient_for_token(token: str):
    if not token or len(token) != 43 or not all(c.isalnum() or c in "-_" for c in token):
        return None
    return GLRecipient.query.filter_by(token_digest=token_digest(token), status="ready").first()


def _make_qr(slug: str) -> bytes:
    """Generate a QR code PNG for the landing page URL."""
    import qrcode
    from qrcode.image.pure import PyPNGImage
    url = f"https://{BASE_URL}/gl/{slug}"
    qr = qrcode.QRCode(version=2, error_correction=qrcode.constants.ERROR_CORRECT_M,
                        box_size=10, border=4)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#1a1a1a", back_color="white")
    buf = io.BytesIO()
    img.save(buf)
    buf.seek(0)
    return buf.read()


# ── Routes ─────────────────────────────────────────────────────────────────────

@bp.route("/r/<token>")
def recipient_landing(token):
    """Render an opaque recipient-specific landing page without counting a preview GET."""
    recipient = _recipient_for_token(token)
    if not recipient:
        abort(404)
    phone, phone_raw, city, vertical = _lookup(recipient.campaign_slug)
    response = render_template(
        "gl_landing.html",
        slug=recipient.campaign_slug, city=city, vertical=vertical,
        phone=phone, phone_raw=phone_raw,
        maps_key="",
        recipient_mode=True,
        prefill_address=recipient.property_address,
        form_action=f"/gl/r/{token}/submit",
        engagement_url=f"/gl/r/{token}/engage",
        sms_url=f"/gl/r/{token}/sms",
    )
    from flask import make_response
    result = make_response(response)
    result.headers["Cache-Control"] = "private, no-store"
    result.headers["Pragma"] = "no-cache"
    result.headers["Referrer-Policy"] = "no-referrer"
    result.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    return result


@bp.route("/r/<token>/engage", methods=["POST"])
def recipient_engage(token):
    """Count a browser-confirmed scan once per recipient browser session."""
    recipient = _recipient_for_token(token)
    if not recipient:
        abort(404)
    payload = request.get_json(silent=True) or {}
    nonce = str(payload.get("session_nonce") or "")[:128]
    if not nonce:
        return jsonify({"error": "session_nonce required"}), 400
    digest = session_digest(f"recipient:{recipient.id}", nonce)
    existing = GLScan.query.filter_by(
        recipient_id=recipient.id, event_type="scan", session_hash=digest
    ).first()
    if existing:
        if existing.quality_status == "valid":
            _activate_recipient_in_fub(recipient.id)
        return "", 204

    automated = is_automated_user_agent(request.headers.get("User-Agent", ""))
    now = datetime.utcnow()
    if not automated:
        if recipient.first_engaged_at is None:
            recipient.first_engaged_at = now
        recipient.last_engaged_at = now
    event = _log_event(
        recipient.campaign_slug, recipient.city, recipient.vertical, "scan",
        address=recipient.property_address, fub_id=recipient.fub_person_id,
        recipient_id=recipient.id, session_hash=digest,
        quality_status="excluded" if automated else "valid",
        quality_reason="automated_request" if automated else "identified_recipient_scan",
    )
    if event and not automated:
        _activate_recipient_in_fub(recipient.id)
    return "", 204


@bp.route("/r/<token>/sms", methods=["POST"])
def recipient_sms_tap(token):
    recipient = _recipient_for_token(token)
    if not recipient:
        abort(404)
    automated = is_automated_user_agent(request.headers.get("User-Agent", ""))
    _log_event(
        recipient.campaign_slug, recipient.city, recipient.vertical, "sms_tap",
        address=recipient.property_address, fub_id=recipient.fub_person_id,
        recipient_id=recipient.id,
        quality_status="excluded" if automated else "valid",
        quality_reason="automated_request" if automated else "identified_recipient_sms_tap",
    )
    return "", 204


@bp.route("/<slug>")
def landing(slug):
    phone, phone_raw, city, vertical = _lookup(slug)
    return render_template(
        "gl_landing.html",
        slug=slug, city=city, vertical=vertical,
        phone=phone, phone_raw=phone_raw,
        maps_key=os.environ.get("GOOGLE_MAPS_API_KEY", ""),
        recipient_mode=False,
        prefill_address="",
        form_action=f"/gl/{slug}/submit",
        engagement_url=f"/gl/{slug}/engage",
        sms_url=f"/gl/{slug}/sms",
    )


@bp.route("/<slug>/engage", methods=["POST"])
def generic_engage(slug):
    """Replace raw GET counting with a browser-confirmed, session-deduped event."""
    _, _, city, vertical = _lookup(slug)
    payload = request.get_json(silent=True) or {}
    nonce = str(payload.get("session_nonce") or "")[:128]
    if not nonce:
        return jsonify({"error": "session_nonce required"}), 400
    digest = session_digest(f"generic:{slug}", nonce)
    if GLScan.query.filter_by(slug=slug, event_type="scan", session_hash=digest).first():
        return "", 204
    automated = is_automated_user_agent(request.headers.get("User-Agent", ""))
    _log_event(
        slug, city, vertical, "scan", session_hash=digest,
        quality_status="excluded" if automated else "valid",
        quality_reason="automated_request" if automated else "browser_confirmed_generic_scan",
    )
    return "", 204


@bp.route("/<slug>/sms", methods=["POST"])
def sms_tap(slug):
    """Logs a browser-initiated SMS tap."""
    phone, phone_raw, city, vertical = _lookup(slug)
    automated = is_automated_user_agent(request.headers.get("User-Agent", ""))
    _log_event(
        slug, city, vertical, event_type="sms_tap",
        quality_status="excluded" if automated else "valid",
        quality_reason="automated_request" if automated else "browser_sms_tap",
    )
    return "", 204


@bp.route("/r/<token>/submit", methods=["POST"])
def recipient_submit(token):
    """Reserve one form effect before FUB mutation and reject changed replay payloads."""
    recipient = _recipient_for_token(token)
    if not recipient:
        abort(404)
    values, validation_error = _normalize_submission({
        "name": request.form.get("name", ""),
        "phone": request.form.get("phone", ""),
        "email": request.form.get("email", ""),
        "intent": request.form.get("intent", "property_evaluation"),
        "address": recipient.property_address,
    })
    if validation_error:
        return jsonify({"error": validation_error}), 400
    raw_nonce = request.form.get("session_nonce", "")
    if len(raw_nonce) > 128:
        return jsonify({"error": "session nonce is too long"}), 400
    nonce = raw_nonce.strip()
    if not nonce:
        return jsonify({"error": "browser session required"}), 400
    scan_digest = session_digest(f"recipient:{recipient.id}", nonce)
    valid_scan = GLScan.query.filter_by(
        recipient_id=recipient.id,
        event_type="scan",
        session_hash=scan_digest,
        quality_status="valid",
    ).filter(GLScan.reviewed_at.isnot(None)).first()
    if not valid_scan:
        return jsonify({"error": "verified scan required"}), 400

    digest = session_digest(f"recipient-form:{recipient.id}", nonce)
    payload_hash = _submission_payload_hash(values)
    existing = GLScan.query.filter_by(
        recipient_id=recipient.id, event_type="form_submit", session_hash=digest
    ).first()
    if existing:
        if existing.payload_hash != payload_hash:
            return jsonify({"error": "session payload conflict"}), 409
        if existing.fub_status in {"pending", "retryable_error"}:
            _complete_recipient_submission_in_fub(
                recipient.id, form_event_id=existing.id,
                name=values["name"], phone=values["phone"],
                email=values["email"], intent=values["intent"],
            )
        return redirect(f"/gl/r/{token}?submitted=1")

    event = _log_event(
        recipient.campaign_slug, recipient.city, recipient.vertical, "form_submit",
        name=values["name"] or None, phone=values["phone"] or None,
        address=recipient.property_address,
        fub_id=recipient.fub_person_id, fub_status="pending",
        recipient_id=recipient.id, session_hash=digest, payload_hash=payload_hash,
        quality_status="valid", quality_reason="identified_recipient_full_submission",
    )
    if not event:
        existing = GLScan.query.filter_by(
            recipient_id=recipient.id, event_type="form_submit", session_hash=digest
        ).first()
        if not existing or existing.payload_hash != payload_hash:
            return jsonify({"error": "session payload conflict"}), 409
        return redirect(f"/gl/r/{token}?submitted=1")
    _complete_recipient_submission_in_fub(
        recipient.id, form_event_id=event.id,
        name=values["name"], phone=values["phone"],
        email=values["email"], intent=values["intent"],
    )
    return redirect(f"/gl/r/{token}?submitted=1")


@bp.route("/<slug>/submit", methods=["POST"])
def submit(slug):
    _, _, city, vertical = _lookup(slug)
    values, validation_error = _normalize_submission({
        "name": request.form.get("name", ""),
        "phone": request.form.get("phone", ""),
        "email": request.form.get("email", ""),
        "intent": request.form.get("intent", "property_evaluation"),
        "address": request.form.get("address", ""),
    }, require_address=True)
    if validation_error:
        return jsonify({"error": validation_error}), 400
    raw_nonce = request.form.get("session_nonce", "")
    if len(raw_nonce) > 128:
        return jsonify({"error": "session nonce is too long"}), 400
    nonce = raw_nonce.strip()
    payload_hash = _submission_payload_hash(values)
    form_digest = session_digest(f"generic-form:{slug}", nonce or payload_hash)
    automated = is_automated_user_agent(request.headers.get("User-Agent", ""))
    scan_digest = session_digest(f"generic:{slug}", nonce) if nonce else None
    valid_scan = None
    if scan_digest:
        valid_scan = GLScan.query.filter_by(
            slug=slug, event_type="scan", session_hash=scan_digest, quality_status="valid"
        ).filter(GLScan.reviewed_at.isnot(None)).first()

    existing = GLScan.query.filter_by(
        slug=slug, event_type="form_submit", session_hash=form_digest
    ).first()
    if existing and existing.payload_hash != payload_hash:
        return jsonify({"error": "session payload conflict"}), 409

    if automated or not valid_scan:
        if not existing:
            _log_event(
                slug, city, vertical, event_type="form_submit",
                name=values["name"] or None, phone=values["phone"] or None,
                address=values["address"], fub_status="excluded",
                session_hash=form_digest, payload_hash=payload_hash,
                quality_status="excluded",
                quality_reason="automated_request" if automated else "form_without_browser_engagement",
            )
        return jsonify({"error": "verified browser engagement required"}), 400

    event = existing
    if event and event.fub_status not in {"pending", "retryable_error"}:
        return redirect(f"/gl/{slug}?submitted=1")
    if not event:
        event = _log_event(
            slug, city, vertical, event_type="form_submit",
            name=values["name"] or None, phone=values["phone"] or None,
            address=values["address"], fub_status="pending",
            session_hash=form_digest, payload_hash=payload_hash,
            quality_status="valid", quality_reason="browser_confirmed_generic_submission",
        )
        if not event:
            winner = GLScan.query.filter_by(
                slug=slug, event_type="form_submit", session_hash=form_digest
            ).first()
            if not winner or winner.payload_hash != payload_hash:
                return jsonify({"error": "session payload conflict"}), 409
            if winner.fub_status not in {"pending", "retryable_error"}:
                return redirect(f"/gl/{slug}?submitted=1")
            event = winner

    event_id = event.id
    attempt_id = _claim_form_event(event_id)
    if not attempt_id:
        return redirect(f"/gl/{slug}?submitted=1")
    try:
        enriched = _batchdata_enrich(values["address"])
        name = values["name"] or (enriched or {}).get("name", "")
        phone = values["phone"] or ((enriched or {}).get("phones") or [""])[0]
        if not _set_form_event_status(event_id, attempt_id, "sending_contact"):
            return jsonify({"error": "submission claim lost"}), 409
        fub_id, fub_status = _fub_push(
            name, phone, values["address"], slug, city, vertical,
            skip_trace_result=enriched,
        )
        if not fub_id or fub_status in {"error", "update_failed", "group_unavailable", "no_key"}:
            raise RuntimeError(f"generic FUB push not confirmed: {fub_status}")
        event = db.session.get(GLScan, event_id)
        if event and event.fub_attempt_id == attempt_id:
            event.name = name or None
            event.phone = phone or None
            event.fub_id = str(fub_id) if fub_id else None
            event.fub_status = fub_status
            db.session.commit()
    except Exception:
        db.session.rollback()
        _set_form_event_status(event_id, attempt_id, "unknown")
        log.exception("Generic GL form provider outcome unknown slug=%s", slug)
        return jsonify({"error": "submission captured; provider confirmation pending"}), 503

    log.info("[GL SUBMIT] %s | fub=%s/%s", slug, fub_id, fub_status)
    return redirect(f"/gl/{slug}?submitted=1")


@bp.route("/<slug>/config.json")
def public_route_config(slug):
    """Non-counting readback for Bryan's six county landing-page routes."""
    if slug not in ("bay-industrial", "midland-industrial", "saginaw-industrial", "gladwin-industrial", "arenac-industrial", "ogemaw-industrial"):
        abort(404)
    phone, _, _, _ = _lookup(slug)
    return jsonify({"slug": slug, "phone": phone})


@bp.route("/<slug>/qr.png")
@bp.route("/qr/<slug>.png")
def qr_image(slug):
    """Serve the QR code image for this slug. Used by merge script and email previews."""
    try:
        png = _make_qr(slug)
        return send_file(io.BytesIO(png), mimetype="image/png",
                         download_name=f"qr_{slug}.png")
    except Exception as e:
        log.error(f"GL: QR generation failed: {e}")
        abort(500)


@bp.route("/dashboard")
def dashboard():
    """Golden Letter Analytics Dashboard with full filtering."""
    from sqlalchemy import func
    from datetime import datetime, timedelta

    # ── Query params ──────────────────────────────────────────────────────────
    date_preset = request.args.get('date_preset', 'all')
    date_from   = request.args.get('date_from', '')
    date_to     = request.args.get('date_to', '')
    city_filter = request.args.get('city', '')
    vertical_filter = request.args.get('vertical', '')
    county_filter   = request.args.get('county', '')
    sort_by     = request.args.get('sort_by', 'engagement')

    # ── County map ────────────────────────────────────────────────────────────
    COUNTY_MAP = {
        # Macomb
        "fraser":                  "Macomb",
        "macomb":                  "Macomb",
        "roseville":               "Macomb",
        "chesterfield":            "Macomb",
        # Oakland
        "highland":                "Oakland",
        "oak":                     "Oakland",
        "hazel":                   "Oakland",
        "waterford":               "Oakland",
        "commerce":                "Oakland",
        "springfield":             "Oakland",
        "south":                   "Oakland",
        "independence":            "Oakland",
        "west":                    "Oakland",
        "royal":                   "Oakland",
        "milford":                 "Oakland",
        "ferndale":                "Oakland",
        "clarkston":               "Oakland",
        "madison":                 "Oakland",
        "farmington":              "Oakland",
        "wixom":                   "Oakland",
        "novi":                    "Oakland",
        "auburn":                  "Oakland",
        "pontiac":                 "Oakland",
        "lapeer":                  "Oakland",
        "oakland":                 "Oakland",
        # Wayne
        "wayne":                   "Wayne",
        "taylor":                  "Wayne",
        "wyandotte":               "Wayne",
        "dearborn":                "Wayne",
        "brownstown":              "Wayne",
        "northville":              "Wayne",
        "woodhaven":               "Wayne",
        "trenton":                 "Wayne",
        "southgate":               "Wayne",
        "allen":                   "Wayne",
        "livonia":                 "Wayne",
        "plymouth":                "Wayne",
        "canton":                  "Wayne",
        "westland":                "Wayne",
        "romulus":                 "Wayne",
        # Genesee
        "flint":                   "Genesee",
        "genesee":                 "Genesee",
        # Washtenaw
        "washtenaw":               "Washtenaw",
        "dexter":                  "Washtenaw",
        "ypsilanti":               "Washtenaw",
        "ann":                     "Washtenaw",
        "saline":                  "Washtenaw",
        "scio":                    "Washtenaw",
        # Livingston
        "livingston":              "Livingston",
        "brighton":                "Livingston",
        "howell":                  "Livingston",
    }

    # ── Date bounds ───────────────────────────────────────────────────────────
    now = datetime.utcnow()
    dt_from = None
    dt_to   = None
    if date_preset == '7d':
        dt_from = now - timedelta(days=7)
    elif date_preset == '30d':
        dt_from = now - timedelta(days=30)
    elif date_preset == '90d':
        dt_from = now - timedelta(days=90)
    elif date_preset == 'custom':
        try:
            if date_from: dt_from = datetime.strptime(date_from, '%Y-%m-%d')
            if date_to:   dt_to   = datetime.strptime(date_to,   '%Y-%m-%d').replace(hour=23, minute=59)
        except ValueError:
            pass

    # ── DB query ──────────────────────────────────────────────────────────────
    try:
        q = db.session.query(
            GLScan.slug, GLScan.event_type,
            func.count(GLScan.id).label('cnt'),
            func.min(GLScan.created_at).label('first_seen')
        ).filter(
            GLScan.quality_status == "valid",
            GLScan.reviewed_at.isnot(None),
        )
        if dt_from: q = q.filter(GLScan.created_at >= dt_from)
        if dt_to:   q = q.filter(GLScan.created_at <= dt_to)
        db_rows = q.group_by(GLScan.slug, GLScan.event_type).all()
    except Exception as e:
        log.error(f"GL dashboard DB error: {e}")
        db_rows = []

    # ── Build stats dict ──────────────────────────────────────────────────────
    stats = {}
    first_seen_map = {}
    for slug, event_type, cnt, first_seen in db_rows:
        parts = slug.split('-', 1)
        city     = parts[0].title()
        vertical = parts[1].replace('-', ' ').title() if len(parts) > 1 else 'Commercial'
        county   = COUNTY_MAP.get(parts[0].lower(), 'Unknown')

        # Apply city/vertical/county filters
        if city_filter     and city.lower()     != city_filter.lower():     continue
        if vertical_filter and vertical.lower() != vertical_filter.lower(): continue
        if county_filter   and county.lower()   != county_filter.lower():   continue

        if slug not in stats:
            stats[slug] = dict(slug=slug, city=city, vertical=vertical, county=county,
                               scans=0, sms_taps=0, form_submits=0,
                               calls_in=0, calls_out=0, texts_in=0, texts_out=0,
                               days_live=None)
        if event_type == 'scan':          stats[slug]['scans']        = cnt
        elif event_type == 'sms_tap':     stats[slug]['sms_taps']     = cnt
        elif event_type == 'form_submit': stats[slug]['form_submits'] = cnt

        if first_seen and (slug not in first_seen_map or first_seen < first_seen_map[slug]):
            first_seen_map[slug] = first_seen

    # Days live
    for slug, first_seen in first_seen_map.items():
        if slug in stats:
            stats[slug]['days_live'] = (now - first_seen).days

    # ── FUB activity (calls + texts — not date-filtered, FUB totals only) ────
    # (FUB shared inbox API does not expose texts via API — skipped)
    pass

    # ── Sort ──────────────────────────────────────────────────────────────────
    def sort_key(r):
        if sort_by == 'scans':        return r['scans']
        if sort_by == 'calls_in':     return r['calls_in']
        if sort_by == 'texts_in':     return r['texts_in']
        if sort_by == 'form_submits': return r['form_submits']
        if sort_by == 'conv_rate':
            return (r['form_submits'] / r['scans']) if r['scans'] > 0 else 0
        return r['scans'] + r['sms_taps'] + r['form_submits'] + r['calls_in'] + r['texts_in']

    rows_out = sorted(stats.values(), key=sort_key, reverse=True)

    # ── Totals ────────────────────────────────────────────────────────────────
    totals = dict(scans=0, sms_taps=0, form_submits=0,
                  calls_in=0, calls_out=0, texts_in=0, texts_out=0)
    for r in rows_out:
        for k in totals:
            totals[k] += r.get(k, 0)

    # ── Dropdown options ──────────────────────────────────────────────────────
    all_cities   = sorted({s.split('-')[0].title() for s in PHONE_MAP})
    all_counties = sorted(set(COUNTY_MAP.values()))

    # ── Helper for "remove one filter" links ─────────────────────────────────
    def query_without(keys_csv):
        drop = set(keys_csv.split(','))
        params = {k: v for k, v in request.args.items() if k not in drop and k != 'date_preset' or (k == 'date_preset' and 'date_preset' not in drop)}
        if 'date_preset' in drop:
            params['date_preset'] = 'all'
        return '&'.join(f"{k}={v}" for k, v in params.items())

    from jinja2 import pass_context

    return render_template(
        "gl_dashboard.html",
        rows=rows_out, totals=totals,
        generated_at=now.strftime("%b %d, %Y %H:%M UTC"),
        date_preset=date_preset, date_from=date_from, date_to=date_to,
        city=city_filter, vertical=vertical_filter, county=county_filter,
        sort_by=sort_by,
        all_cities=all_cities, all_counties=all_counties,
        query_without=query_without,
    )


@bp.route("/dashboard/data")
def dashboard_data():
    """JSON endpoint for future auto-refresh."""
    from sqlalchemy import func
    try:
        rows = (db.session.query(GLScan.slug, GLScan.event_type,
                                 func.count(GLScan.id).label('cnt'))
                .filter(
                    GLScan.quality_status == "valid",
                    GLScan.reviewed_at.isnot(None),
                )
                .group_by(GLScan.slug, GLScan.event_type).all())
        stats = {}
        for slug, event_type, cnt in rows:
            stats.setdefault(slug, {})[event_type] = cnt
        return jsonify(stats)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route("/webhook/fub", methods=["POST"])
def webhook_fub():
    """
    FUB textMessageReceived webhook endpoint.
    Receives inbound SMS events and routes the contact via round-robin
    assignment + AP 259, mirroring the form-submission routing logic.
    Always returns 200 so FUB does not retry.
    """
    import base64, sys

    try:
        payload = request.get_json(silent=True) or {}
        data = payload.get("data", {})

        # Only handle inbound texts
        if not data.get("isInbound", False):
            log.info("GL webhook: skipping outbound text")
            return jsonify({"status": "ok", "skipped": "outbound"}), 200

        person_id = data.get("personId")
        if not person_id:
            log.info("GL webhook: no personId in payload, skipping")
            return jsonify({"status": "ok", "skipped": "no_person_id"}), 200

        to_number = data.get("toNumber", "")
        # Strip leading "+" to get raw e164 digits matching PHONE_TO_SLUG keys
        e164_digits = to_number.lstrip("+")
        slug = PHONE_TO_SLUG.get(e164_digits)

        if not slug:
            log.warning(f"GL webhook: no slug found for toNumber={to_number} (e164={e164_digits})")
            return jsonify({"status": "ok", "skipped": "unknown_number"}), 200

        # ── Set up FUB auth ──────────────────────────────────────────────────
        fub_key = os.environ.get("FUB_API_KEY", "")
        if not fub_key:
            try:
                sys.path.insert(0, "/Users/edentdg/.hermes/scripts")
                from vault_cache_reader import read_credential
                fub_key = read_credential("Jet-Automations", "Jet FUb Key 6.3.26", "API Key")
            except Exception:
                pass
        if not fub_key:
            log.warning("GL webhook: FUB key not found — cannot route")
            return jsonify({"status": "ok", "error": "no_key"}), 200

        auth_header = base64.b64encode(f"{fub_key}:".encode()).decode()
        fub_headers = {
            "Authorization": f"Basic {auth_header}",
            "Content-Type": "application/json",
            "X-System": "TDG-GL-Landing",
            "X-System-Key": fub_key,
        }

        # ── Look up contact in FUB ───────────────────────────────────────────
        r_person = http.get(f"{FUB_BASE}/people/{person_id}",
                            headers=fub_headers, timeout=15)
        if r_person.status_code != 200:
            log.warning(f"GL webhook: FUB person lookup failed {r_person.status_code} "
                        f"for personId={person_id}")
            return jsonify({"status": "ok", "error": "person_not_found"}), 200

        contact = r_person.json()
        assigned_to_raw = contact.get("assignedTo")
        existing_assigned_id = (
            contact.get("assignedUserId")
            or (assigned_to_raw.get("id") if isinstance(assigned_to_raw, dict) else None)
        )
        existing_assigned_to = (
            assigned_to_raw if isinstance(assigned_to_raw, str)
            else ((assigned_to_raw or {}).get("name", "") if isinstance(assigned_to_raw, dict) else "")
        )

        # ── Apply routing logic (mirrors _fub_push) ──────────────────────────
        group_id = SLUG_GROUP.get(slug)
        group_members = _get_group_members(group_id, fub_headers) if group_id else []
        direct_agent = DIRECT_GL_AGENT_BY_SLUG.get(slug)
        has_real_agent = _is_real_agent(existing_assigned_id, existing_assigned_to)
        fub_status = "no_action"

        if has_real_agent:
            # Real agent already owns this contact — apply AP only, never reassign
            _apply_ap(person_id, fub_headers, slug)
            fub_status = "ap_applied_existing_agent"
            log.info(f"GL webhook: personId={person_id} slug={slug} — "
                     f"real agent '{existing_assigned_to}', AP applied only")
        else:
            # Pond / unassigned — round-robin assign + AP
            next_agent = direct_agent
            if not next_agent and group_members:
                idx = _get_rr_index(group_id, len(group_members))
                next_agent = group_members[idx]

            if next_agent:
                r_upd = http.put(f"{FUB_BASE}/people/{person_id}",
                                 json={"assignedUserId": next_agent},
                                 headers=fub_headers, timeout=15)
                if r_upd.status_code in (200, 201):
                    fub_status = f"reassigned_to_{next_agent}"
                    log.info(f"GL webhook: personId={person_id} slug={slug} — "
                             f"reassigned to agent {next_agent}")
                else:
                    log.warning(f"GL webhook: reassign failed {r_upd.status_code}: "
                                f"{r_upd.text[:200]}")
                    fub_status = "reassign_failed"
            else:
                fub_status = "no_group_members"
                log.warning(f"GL webhook: no group members for slug={slug} group={group_id}")

            _apply_ap(person_id, fub_headers, slug)

        # ── Log event to DB ──────────────────────────────────────────────────
        parts = slug.split("-", 1)
        city = "Bryan Mid-Michigan (city unknown)" if slug == "bryan-mid-michigan-industrial" else (parts[0].title() if parts else "Unknown")
        vertical = "Industrial" if slug == "bryan-mid-michigan-industrial" else (parts[1].replace("-", " ").title() if len(parts) > 1 else "Commercial")
        _log_event(
            slug, city, vertical,
            event_type="sms_inbound_routed",
            fub_id=str(person_id), fub_status=fub_status,
            quality_status="valid", quality_reason="source_event",
        )

        log.info(f"GL webhook: done — personId={person_id} slug={slug} status={fub_status}")
        return jsonify({"status": "ok"}), 200

    except Exception as exc:
        log.error(f"GL webhook: unexpected error: {exc}")
        # Always return 200 to prevent FUB retries
        return jsonify({"status": "ok", "error": str(exc)}), 200



# ── Authoritative analytics sources ──────────────────────────────────────────

GL_TRACKER_SHEET_ID = "1nwEtJad8T3iY5OL6bJ4SNy2rdmuxBv0k4ap_UQ03Axo"


def _analytics_year() -> int:
    try:
        requested = int(request.args.get("year", datetime.utcnow().year))
    except (TypeError, ValueError):
        requested = datetime.utcnow().year
    return max(2025, min(requested, datetime.utcnow().year + 1))


def _load_company_mailings(year: int) -> list:
    """Load the live year-specific Tracker tab; failures are never rendered as zero."""
    from googleapiclient.discovery import build as goog_build
    from google.oauth2.credentials import Credentials as GCreds
    import google.auth.transport.requests as _gtr

    token = os.environ.get("GOOGLE_TOKEN_JSON_FOR_RAILWAY", "")
    if not token:
        raise RuntimeError("Golden Letter Tracker credential is unavailable")
    credentials = GCreds.from_authorized_user_info(decode_google_token_json(token))
    if credentials.expired and credentials.refresh_token:
        credentials.refresh(_gtr.Request())
    service = goog_build("sheets", "v4", credentials=credentials, cache_discovery=False)
    return service.spreadsheets().values().get(
        spreadsheetId=GL_TRACKER_SHEET_ID,
        range=f"'{year} Company Mailings'!A:S",
    ).execute().get("values", [])


def _gl_financials(division: str, year: int, spend: float) -> dict:
    from app.models import Transaction
    rows = Transaction.query.filter(
        Transaction.lead_source == "Golden Letter",
        Transaction.division == division,
    ).all()
    return build_financial_summary(rows, division=division, year=year, spend=spend)


# ── GL Analytics Dashboard ────────────────────────────────────────────────────

@bp.route("/analytics")
@login_required
def gl_analytics():
    """GL Analytics dashboard — scans by city/vertical with KPI cards + chart data."""
    from sqlalchemy import func, text
    from app.models import GLScan

    # ── Query: totals per slug per event_type ─────────────────────────────────
    rows = db.session.query(
        GLScan.slug,
        GLScan.city,
        GLScan.vertical,
        GLScan.event_type,
        func.count(GLScan.id).label("cnt")
    ).filter(
        GLScan.quality_status == "valid",
        GLScan.reviewed_at.isnot(None),
    ).group_by(
        GLScan.slug, GLScan.city, GLScan.vertical, GLScan.event_type
    ).all()
    raw_event_count = GLScan.query.count()
    valid_event_count = GLScan.query.filter(
        GLScan.quality_status == "valid",
        GLScan.reviewed_at.isnot(None),
    ).count()
    excluded_event_count = GLScan.query.filter_by(quality_status="excluded").count()
    reason_labels = {
        "automated_request": "Automated previews and probes",
        "prelaunch_qa": "Prelaunch and internal QA",
        "prelaunch_test_before_mail_date": "Prelaunch and internal QA",
        "post_submit_redirect": "Post-submit redirects",
        "duplicate_form_submission": "Duplicate form submissions",
        "missing_campaign": "Missing campaign attribution",
    }
    excluded_reason_counts = [
        {
            "reason": reason,
            "label": reason_labels.get(reason, reason.replace("_", " ").title()),
            "count": count,
        }
        for reason, count in (
            db.session.query(GLScan.quality_reason, func.count(GLScan.id))
            .filter(GLScan.quality_status == "excluded")
            .group_by(GLScan.quality_reason)
            .order_by(func.count(GLScan.id).desc())
            .all()
        )
    ]
    identified_recipient_count = db.session.query(
        func.count(func.distinct(GLScan.recipient_id))
    ).filter(
        GLScan.quality_status == "valid",
        GLScan.reviewed_at.isnot(None),
        GLScan.event_type == "scan",
        GLScan.recipient_id.isnot(None),
    ).scalar() or 0
    fub_activated_count = GLRecipient.query.filter_by(fub_sync_status="synced").count()
    recipient_sync_error_count = GLRecipient.query.filter(
        GLRecipient.fub_sync_status.in_(["error", "unknown"])
    ).count()
    form_sync_error_count = GLScan.query.filter(
        GLScan.event_type == "form_submit",
        GLScan.quality_status == "valid",
        GLScan.reviewed_at.isnot(None),
        GLScan.fub_status.in_([
            "pending", "processing", "sending_contact", "sending_note",
            "retryable_error", "unknown",
        ]),
    ).count()
    fub_sync_error_count = recipient_sync_error_count + form_sync_error_count

    # ── Letter counts per slug (from gl_scans meta — we store them at merge time)
    # Build slug → event → count map
    from collections import defaultdict
    slug_events = defaultdict(lambda: defaultdict(int))
    COUNTY_MAP_GL = {
        # Macomb
        "fraser":       "Macomb",
        "roseville":    "Macomb",
        "chesterfield": "Macomb",
        "macomb":       "Macomb",
        "sterling":     "Macomb",
        # Oakland
        "highland":     "Oakland",
        "white":        "Oakland",
        "waterford":    "Oakland",
        "commerce":     "Oakland",
        "oak":          "Oakland",
        "hazel":        "Oakland",
        "springfield":  "Oakland",
        "south":        "Oakland",
        "independence": "Oakland",
        "west":         "Oakland",
        "royal":        "Oakland",
        "milford":      "Oakland",
        "ferndale":     "Oakland",
        "clarkston":    "Oakland",
        "madison":      "Oakland",
        "farmington":   "Oakland",
        "wixom":        "Oakland",
        "novi":         "Oakland",
        "rochester":    "Oakland",
        "lake":         "Oakland",
        "orion":        "Oakland",
        "auburn":       "Oakland",
        "southfield":   "Oakland",
        "pontiac":      "Oakland",
        "troy":         "Oakland",
        # Wayne
        "taylor":       "Wayne",
        "wyandotte":    "Wayne",
        "dearborn":     "Wayne",
        "brownstown":   "Wayne",
        "northville":   "Wayne",
        "woodhaven":    "Wayne",
        "trenton":      "Wayne",
        "southgate":    "Wayne",
        "allen":        "Wayne",
        "livonia":      "Wayne",
        "plymouth":     "Wayne",
        "canton":       "Wayne",
        "westland":     "Wayne",
        "romulus":      "Wayne",
        # Washtenaw
        "washtenaw":    "Washtenaw",
        "dexter":       "Washtenaw",
        "ypsilanti":    "Washtenaw",
        "ann":          "Washtenaw",
        "saline":       "Washtenaw",
        "scio":         "Washtenaw",
        # Genesee
        "flint":        "Genesee",
        "genesee":      "Genesee",
        "grand":        "Genesee",
        "swartz":       "Genesee",
        "burton":       "Genesee",
        "fenton":       "Genesee",
        "flushing":     "Genesee",
        "linden":       "Genesee",
        "goodrich":     "Genesee",
        "clio":         "Genesee",
        "lapeer":       "Lapeer",
        # Livingston
        "livingston":   "Livingston",
        "brighton":     "Livingston",
        "howell":       "Livingston",
    }

    slugs_meta  = {}
    for row in rows:
        slug_events[row.slug][row.event_type] += row.cnt
        city_key = row.slug.split('-')[0].lower() if row.slug else ''
        county = COUNTY_MAP_GL.get(city_key, '')
        slugs_meta[row.slug] = {"city": row.city, "vertical": row.vertical, "county": county}

    # ── Pull city rows from GL Tracker for the batch table ───────────────────
    # Only rows for our 11 generated cities (rows 60–70 in tracker)
    # Columns: B=County, C=City, D=Vertical, G=Letters, S=Mail Date
    # All tracker cities are included dynamically — no hardcoded filter needed.
    # Correct letter counts from regen (actual PDF page counts) — update as new cities are printed.
    LETTER_COUNTS = {
        "fraser-industrial":            179,
        "roseville-industrial":         217,
        "chesterfield-industrial":      138,
        "highland-industrial":           22,
        "white-lake-industrial":         12,
        "waterford-industrial":          96,
        "commerce-township-industrial":  96,
        "oak-park-industrial":          131,
        "hazel-park-industrial":         97,
        "taylor-industrial":            185,
        "wyandotte-industrial":          57,
        "dearborn-industrial":          183,
        "dearborn-heights-industrial":   48,
        "dearborn-hts-industrial":       48,
        "taylor-industrial":            185,
        "woodhaven-industrial":           9,
        "west-bloomfield-industrial":     4,
        "trenton-industrial":            45,
        "springfield-twp-industrial":     2,
        "south-lyon-industrial":         24,
        "independence-twp-industrial":    1,
        "southgate-industrial":          18,
        "royal-oak-industrial":         139,
        "northville-industrial":         39,
        "milford-industrial":            48,
        "ferndale-industrial":          145,
        "clarkston-industrial":           2,
        "allen-park-industrial":         23,
        "ypsilanti-industrial":         129,
    }

    # Pull tracker rows
    _gsvc = None
    try:
        from googleapiclient.discovery import build as goog_build
        from google.oauth2.credentials import Credentials as GCreds
        import os
        _token_env2 = os.environ.get("GOOGLE_TOKEN_JSON_FOR_RAILWAY", "")
        if _token_env2:
            _token_dict2 = decode_google_token_json(_token_env2)
            import google.auth.transport.requests as _gtr2
            _gcreds = GCreds.from_authorized_user_info(_token_dict2)
            if _gcreds.expired and _gcreds.refresh_token:
                _gcreds.refresh(_gtr2.Request())
        else:
            token_path = os.path.expanduser("~/.hermes/google_token.json")
            _gcreds = GCreds.from_authorized_user_file(token_path)
        _gsvc = goog_build("sheets", "v4", credentials=_gcreds)
        _res = _gsvc.spreadsheets().values().get(
            spreadsheetId="1nwEtJad8T3iY5OL6bJ4SNy2rdmuxBv0k4ap_UQ03Axo",
            range="'Commercial GLs Schedule'!B:S"
        ).execute()
        _rows = _res.get("values", [])
    except Exception:
        _rows = []

    import re as _re_cre, datetime as _dt_cre
    def _cre_norm_date(d):
        """Append /YY to bare M/D tokens — CRE sheet uses current year (2026)."""
        if not d:
            return d
        cur_yy = str(_dt_cre.date.today().year)[-2:]
        def _ay(m):
            tok = m.group(0)
            return tok if tok.count('/') >= 2 else tok + '/' + cur_yy
        return _re_cre.sub(r'\d{1,2}/\d{1,2}(?:/\d{2,4})?', _ay, d)

    batch_rows = []
    seen_batch = set()
    for _r in _rows[1:]:
        # Pad the row so trailing empty cells (which Sheets API omits) don't hide mail date
        _r = list(_r) + [''] * max(0, 18 - len(_r))
        _city     = _r[1].strip()
        _vertical = _r[2].strip()
        _letters  = _r[5].strip()
        _maildate = _cre_norm_date(_r[17].strip())
        # Skip blank rows and header-like rows
        if not _city or _city.lower() in ("city", "county", ""):
            continue
        # Skip rows that look like section headers or totals
        if len(_city) < 2 or _city.isdigit():
            continue
        _slug_key = f"{_city.lower().replace(' ', '-')}-{_vertical.lower()}"
        if _slug_key not in seen_batch:
            seen_batch.add(_slug_key)
            # Use regen count if available, else tracker
            _letters_clean = _letters.replace(",", "").split()[0] if _letters else ""
            _count = LETTER_COUNTS.get(_slug_key, int(_letters_clean) if _letters_clean.isdigit() else 0)
            batch_rows.append({
                "city":      _city,
                "vertical":  _vertical,
                "letters":   _count,
                "mail_date": _maildate if _maildate else None,
            })

    # Sort: mailed first (have date), then pending alphabetically
    batch_rows.sort(key=lambda r: (0 if r["mail_date"] else 1, r["city"]))
    total_batch = sum(r["letters"] for r in batch_rows)

    # Authoritative year-specific Company Mailings replaces the legacy partial
    # LETTER_COUNTS map above. The old map remains only as landing-page history;
    # it is never used for dashboard denominators or spend.
    year = _analytics_year()
    data_warning = None
    commercial_mailing = {
        "year": year, "letters_produced": 0, "letters_mailed": 0,
        "unmailed_letters": 0, "spend": 0.0, "batches": [],
    }
    try:
        company_rows = _load_company_mailings(year)
        commercial_mailing = parse_company_mailings(company_rows, year)["Commercial"]
        grouped_batches = commercial_batches_by_slug(commercial_mailing)
        LETTER_COUNTS = {slug: row["letters"] for slug, row in grouped_batches.items()}
        batch_rows = []
        for slug, row in sorted(grouped_batches.items()):
            parts = slug.rsplit("-", 1)
            city = parts[0].replace("-", " ").title()
            vertical = parts[1].title() if len(parts) > 1 else "Commercial"
            batch_rows.append({
                "slug": slug, "city": city, "vertical": vertical,
                "letters": row["letters"], "spend": row["spend"],
                "mail_date": ", ".join(row["mail_dates"]),
            })
            city_key = slug.split("-")[0]
            slugs_meta.setdefault(slug, {
                "city": city, "vertical": vertical,
                "county": COUNTY_MAP_GL.get(city_key, "Other"),
            })
        total_batch = commercial_mailing["letters_mailed"]
    except Exception as exc:
        log.exception("Commercial GL Tracker load failed")
        data_warning = f"Live Golden Letter Tracker unavailable: {exc}"
        LETTER_COUNTS, batch_rows, total_batch = {}, [], 0

    financial = _gl_financials("Commercial", year, commercial_mailing["spend"])

    # Also build county rollup from batch_rows (for the county accordion table)
    # county → {letters, cities[], mail_dates[]}
    _county_map_b = {}
    for _br in batch_rows:
        # Derive county from city name using COUNTY_MAP_GL
        _ck = _br["city"].lower().split()[0] if _br["city"] else ""
        _co = COUNTY_MAP_GL.get(_ck, "Other")
        if _co not in _county_map_b:
            _county_map_b[_co] = {"letters": 0, "cities": [], "mail_dates": []}
        _county_map_b[_co]["letters"] += _br["letters"]
        _county_map_b[_co]["cities"].append(_br)
        if _br["mail_date"]:
            _county_map_b[_co]["mail_dates"].append(_br["mail_date"])


    # ── FUB Calls + Texts — KPI totals only, since first scan per inbox ──────
    # These phone numbers are county-level (shared across cities) so calls/texts
    # are NOT shown in the per-city table — only in the KPI summary cards.
    # Cutoff = earliest QR scan for any slug on that inbox (proxy for "letters
    # arrived in mailboxes"). Inboxes with zero scans = letters not yet delivered,
    # so excluded entirely.
    import base64 as _b64_fub, sys as _sys_fub

    # Build inbox_id → earliest scan datetime from gl_scans table
    _inbox_first_scan = {}
    try:
        _scan_rows = db.session.execute(text("""
            SELECT s.slug, MIN(s.created_at) AS first_scan
            FROM   gl_scans s
            WHERE  s.event_type = 'scan'
              AND  s.quality_status = 'valid'
              AND  s.reviewed_at IS NOT NULL
            GROUP  BY s.slug
        """)).fetchall()
        for _sr in _scan_rows:
            _iid = SLUG_INBOX.get(_sr[0])
            if _iid and _sr[1]:
                _dt = _sr[1]
                if _iid not in _inbox_first_scan or _dt < _inbox_first_scan[_iid]:
                    _inbox_first_scan[_iid] = _dt
    except Exception:
        pass

    _fub_key = os.environ.get("FUB_API_KEY", "")
    if not _fub_key:
        try:
            _sys_fub.path.insert(0, "/Users/edentdg/.hermes/scripts")
            from vault_cache_reader import read_credential as _rc_fub
            _fub_key = _rc_fub("Jet-Automations", "Jet FUb Key 6.3.26", "API Key")
        except Exception:
            pass

    # Shared inbox totals are not campaign-safe: the same inbox may receive
    # unrelated activity. Retain the historical code path disabled; canonical
    # call/text counts below come only from events already attributed to a GL slug.
    inbox_activity = {}
    total_calls = sum(events.get("call", 0) for events in slug_events.values())
    total_texts = sum(events.get("text", 0) for events in slug_events.values())
    if False:  # pragma: no cover - intentionally retired unsafe source
        _fub_auth = _b64_fub.b64encode(f"{_fub_key}:".encode()).decode()
        _fub_hdrs = {
            "Authorization": f"Basic {_fub_auth}",
            "Content-Type": "application/json",
            "X-System": "TDG-GL-Analytics",
            "X-System-Key": _fub_key,
        }
        from datetime import timezone as _tz
        for _iid, _since in _inbox_first_scan.items():
            # Make timezone-aware for comparison
            if _since.tzinfo is None:
                _since = _since.replace(tzinfo=_tz.utc)
            _calls = _texts = 0
            try:
                _rcp = http.get(f"{FUB_BASE}/calls",
                                params={"limit": 200, "sharedInboxId": _iid},
                                headers=_fub_hdrs, timeout=15)
                if _rcp.status_code == 200:
                    from datetime import datetime as _dtm
                    _calls = sum(
                        1 for c in _rcp.json().get("calls", [])
                        if c.get("isIncoming") and c.get("created") and
                        _dtm.fromisoformat(c["created"].replace("Z", "+00:00")) >= _since
                    )
            except Exception:
                pass
            try:
                _rtp = http.get(f"{FUB_BASE}/textMessages",
                                params={"limit": 200, "sharedInboxId": _iid},
                                headers=_fub_hdrs, timeout=15)
                if _rtp.status_code == 200:
                    from datetime import datetime as _dtm
                    _texts = sum(
                        1 for t in _rtp.json().get("textmessages", [])
                        if t.get("isInbound", t.get("isIncoming", False)) and t.get("created") and
                        _dtm.fromisoformat(t["created"].replace("Z", "+00:00")) >= _since
                    )
            except Exception:
                pass
            inbox_activity[_iid] = {"calls": _calls, "texts": _texts}
            total_calls += _calls
            total_texts += _texts

    # ── County rollup: built from LETTER_COUNTS + SLUG_INBOX (no sheet dep) ──
    # This ensures county rows always render even if the Google Sheet call fails.
    # Structure: county → {letters, calls, texts, inbox_id, slugs[]}
    _county_data = {}
    for _slug, _letters in LETTER_COUNTS.items():
        _ck = _slug.split("-")[0].lower()
        _co = COUNTY_MAP_GL.get(_ck, "Other")
        _iid = SLUG_INBOX.get(_slug)
        if _co not in _county_data:
            _county_data[_co] = {
                "letters": 0, "calls": 0, "texts": 0,
                "inbox_id": None, "slugs": [], "inboxes": set()
            }
        _county_data[_co]["letters"] += _letters
        _county_data[_co]["calls"] += slug_events[_slug].get("call", 0)
        _county_data[_co]["texts"] += slug_events[_slug].get("text", 0)
        _county_data[_co]["slugs"].append(_slug)
        if _iid:
            _county_data[_co]["inboxes"].add(_iid)
            if not _county_data[_co]["inbox_id"]:
                _county_data[_co]["inbox_id"] = _iid

    # Attach calls+texts from inbox_activity
    for _co, _cd in _county_data.items():
        for _iid in _cd["inboxes"]:
            _cd["calls"] += inbox_activity.get(_iid, {}).get("calls", 0)
            _cd["texts"] += inbox_activity.get(_iid, {}).get("texts", 0)

    # Build sorted county_rows, include city-level detail from batch_rows for expand
    # Map city-key → batch_row for the expand panel
    _batch_by_slug = {
        f"{r['city'].lower().replace(' ','-')}-{r['vertical'].lower()}": r
        for r in batch_rows
    }
    county_rows = []
    _county_order = ["Macomb", "Oakland", "Wayne", "Genesee", "Lapeer", "Washtenaw", "Livingston", "Other"]
    for _co in _county_order:
        if _co not in _county_data:
            continue
        _cd = _county_data[_co]
        # Build city detail rows for expand panel
        _city_details = []
        for _slug in sorted(set(_cd["slugs"])):
            _br = _batch_by_slug.get(_slug)
            if _br:
                _city_details.append(_br)
            else:
                # Fallback: construct from slug + LETTER_COUNTS
                _parts = _slug.rsplit("-", 1)
                _city_details.append({
                    "city":     _parts[0].replace("-", " ").title() if _parts else _slug,
                    "vertical": _parts[1].title() if len(_parts) > 1 else "",
                    "letters":  LETTER_COUNTS.get(_slug, 0),
                    "mail_date": None,
                })
        # Dedupe city+vertical combos
        _seen_cv = set()
        _deduped = []
        for _c in sorted(_city_details, key=lambda x: x.get("city","")):
            _key = (_c.get("city",""), _c.get("vertical",""))
            if _key not in _seen_cv:
                _seen_cv.add(_key)
                _deduped.append(_c)
        _mail_dates = sorted(set(c["mail_date"] for c in _deduped if c.get("mail_date")))
        _co_letters = _cd["letters"]
        _co_calls   = _cd["calls"]
        _co_texts   = _cd["texts"]
        county_rows.append({
            "county":     _co,
            "letters":    _co_letters,
            "calls":      _co_calls,
            "calls_pct":  round(_co_calls / _co_letters * 100, 1) if _co_letters else 0,
            "texts":      _co_texts,
            "texts_pct":  round(_co_texts / _co_letters * 100, 1) if _co_letters else 0,
            "inbox_id":   _cd["inbox_id"],
            "cities":     _deduped,
            "mail_dates": _mail_dates,
        })

    # ── Build per-slug stats ──────────────────────────────────────────────────
    city_stats = []
    for slug, meta in sorted(slugs_meta.items(), key=lambda x: x[0]):
        events  = slug_events[slug]
        letters = LETTER_COUNTS.get(slug, 0)
        scans   = events.get("scan", 0)
        forms   = events.get("form_submit", 0)
        sms     = events.get("sms_tap", 0)
        calls   = events.get("call", 0)
        texts   = events.get("text", 0)
        emails  = events.get("email", 0)
        city_stats.append({
            "slug":         slug,
            "city":         meta["city"],
            "vertical":     meta["vertical"],
            "county":       meta.get("county", ""),
            "letters":      letters,
            "scans":        scans,
            "forms":        forms,
            "sms":          sms,
            "calls":        calls,
            "texts":        texts,
            "emails":       emails,
            "scan_pct":     round(scans / letters * 100, 1) if letters else None,
            "form_pct":     round(forms / letters * 100, 1) if letters else None,
            "sms_pct":      round(sms   / letters * 100, 1) if letters else None,
            "response_pct": round((forms + sms + calls + texts + emails) / letters * 100, 1) if letters else None,
        })

    # ── Totals ────────────────────────────────────────────────────────────────
    total_letters   = sum(s["letters"] for s in city_stats)
    total_scans     = sum(s["scans"]   for s in city_stats)
    # total_calls and total_texts already accumulated in the FUB block above
    total_forms     = sum(s["forms"]   for s in city_stats)
    total_sms       = sum(s["sms"]     for s in city_stats)
    total_emails    = sum(s["emails"]  for s in city_stats)
    total_responses = total_forms + total_sms + total_calls + total_texts + total_emails

    # ── Weekly trend (last 8 weeks), DB-portable and source-local ─────────────
    from datetime import timedelta as _timedelta
    cutoff = datetime.utcnow() - _timedelta(weeks=8)
    weekly_events = GLScan.query.filter(
        GLScan.created_at >= cutoff,
        GLScan.quality_status == "valid",
        GLScan.reviewed_at.isnot(None),
    ).all()
    weekly_map = defaultdict(lambda: {"scan": 0, "form_submit": 0, "sms_tap": 0})
    for event in weekly_events:
        if event.event_type not in weekly_map["_"]:
            continue
        week = (event.created_at - _timedelta(days=event.created_at.weekday())).date()
        weekly_map[week][event.event_type] += 1
    weekly_map.pop("_", None)

    weeks = sorted(weekly_map)
    chart_labels = [str(week) for week in weeks]
    chart_scans = [weekly_map[week]["scan"] for week in weeks]
    chart_forms = [weekly_map[week]["form_submit"] for week in weeks]
    chart_sms = [weekly_map[week]["sms_tap"] for week in weeks]

    return render_template("gl_analytics.html",
        city_stats=city_stats,
        batch_rows=batch_rows,
        county_rows=county_rows,
        total_batch=total_batch,
        total_letters=total_letters,
        total_scans=total_scans,
        total_forms=total_forms,
        total_sms=total_sms,
        total_calls=total_calls,
        total_texts=total_texts,
        total_responses=total_responses,
        total_emails=total_emails,
        raw_event_count=raw_event_count,
        valid_event_count=valid_event_count,
        excluded_event_count=excluded_event_count,
        excluded_reason_counts=excluded_reason_counts,
        identified_recipient_count=identified_recipient_count,
        fub_activated_count=fub_activated_count,
        fub_sync_error_count=fub_sync_error_count,
        division_name="Commercial",
        year=year,
        mailing=commercial_mailing,
        financial=financial,
        data_warning=data_warning,
        generated_at=datetime.utcnow(),
        scan_pct  =round(total_scans/total_letters*100,1) if total_letters else None,
        form_pct  =round(total_forms/total_letters*100,1) if total_letters else None,
        sms_pct   =round(total_sms/total_letters*100,1)   if total_letters else None,
        calls_pct =round(total_calls/total_letters*100,1) if total_letters else None,
        texts_pct =round(total_texts/total_letters*100,1) if total_letters else None,
        resp_pct  =round(total_responses/total_letters*100,1) if total_letters else None,
        chart_labels=chart_labels,
        chart_scans=chart_scans,
        chart_forms=chart_forms,
        chart_sms=chart_sms,
    )


# ── Detail drill-down endpoints ─────────────────────────────────────────────

FUB_PROFILE_BASE = "https://poweredbyinfinity.followupboss.com/2/people/view"

@bp.route("/analytics/detail")
@login_required
def gl_analytics_detail():
    """
    JSON endpoint: returns individual call/text/email records for CRE GL.
    Query params:
      type  = calls | texts | emails
      inbox = shared inbox ID (for calls/texts) — optional filter
    """
    event_type = request.args.get("type", "calls")
    inbox_id   = request.args.get("inbox", type=int)
    slug_filter = request.args.get("slug", "")

    if event_type in ("scans", "forms"):
        # Scans + form submits are captured directly in gl_scans at the moment
        # of landing-page interaction — no FUB API round-trip needed.
        from app.models import GLScan
        et = "scan" if event_type == "scans" else "form_submit"
        q = GLScan.query.filter(
            GLScan.event_type == et,
            GLScan.quality_status == "valid",
            GLScan.reviewed_at.isnot(None),
        )
        if slug_filter:
            q = q.filter(GLScan.slug == slug_filter)
        rows_s = q.order_by(GLScan.created_at.desc()).limit(300).all()
        results_s = []
        for row in rows_s:
            fub_id = row.fub_id
            results_s.append({
                "name":    row.name or "Unknown",
                "address": row.address or "",
                "agent":   "",
                "date":    row.created_at.strftime("%Y-%m-%d") if row.created_at else "",
                "type":    "Scan" if et == "scan" else "Form Submit",
                "fub_id":  fub_id,
                "fub_url": f"{FUB_PROFILE_BASE}/{fub_id}" if fub_id else "",
            })
        return jsonify(results_s)

    import base64 as _b64d
    _fub_key_d = os.environ.get("FUB_API_KEY", "")
    if not _fub_key_d:
        try:
            import sys as _sd; _sd.path.insert(0, "/Users/edentdg/.hermes/scripts")
            from vault_cache_reader import read_credential as _rcd
            _fub_key_d = _rcd("Jet-Automations", "Jet FUb Key 6.3.26", "API Key")
        except Exception:
            pass
    if not _fub_key_d:
        return jsonify({"error": "FUB key unavailable"}), 500

    _auth_d  = _b64d.b64encode(f"{_fub_key_d}:".encode()).decode()
    _hdrs_d  = {"Authorization": f"Basic {_auth_d}",
                "X-System": "TDG-GL-Detail", "X-System-Key": _fub_key_d}

    results = []

    if event_type == "emails":
        # People tagged "CRE GL Email"
        try:
            r = http.get(f"{FUB_BASE}/people",
                         params={"tags": "CRE GL Email", "limit": 200,
                                 "sort": "updated", "direction": "desc"},
                         headers=_hdrs_d, timeout=20)
            for p in r.json().get("people", []):
                pid   = p.get("id")
                name  = f"{p.get('firstName','')} {p.get('lastName','')}".strip() or "Unknown"
                addrs = p.get("addresses", [])
                addr  = ""
                if addrs and isinstance(addrs[0], dict):
                    a = addrs[0]
                    addr = " ".join(filter(None, [a.get("street",""), a.get("city",""), a.get("state","")]))
                updated = p.get("updated", "")[:10] if p.get("updated") else ""
                results.append({
                    "name": name, "address": addr,
                    "date": updated, "type": "Email",
                    "fub_id": pid,
                    "fub_url": f"{FUB_PROFILE_BASE}/{pid}" if pid else ""
                })
        except Exception as e:
            log.warning(f"GL detail emails: {e}")
    else:
        # Calls or texts across all CRE inbox IDs (or a single slug's phone, if given)
        from app.routes.gl import PHONE_MAP, SLUG_INBOX
        if slug_filter and slug_filter in PHONE_MAP:
            _display_s, _e164_s = PHONE_MAP[slug_filter]
            _iid_s = SLUG_INBOX.get(slug_filter)
            target_inboxes = {_iid_s: {_e164_s}} if _iid_s else {}
        else:
            # Build unique inbox IDs → phones
            inbox_phones = {}  # inbox_id → list of phones
            for slug, (display, e164) in PHONE_MAP.items():
                iid = SLUG_INBOX.get(slug)
                if iid:
                    inbox_phones.setdefault(iid, set()).add(e164)

            target_inboxes = {inbox_id: inbox_phones.get(inbox_id, set())} if inbox_id else inbox_phones

        # Build inbox → first scan datetime (same cutoff used in the KPI counts)
        from sqlalchemy import text as _sqlt
        from datetime import timezone as _tz
        _inbox_first_scan_d = {}
        try:
            _scan_rows_d = db.session.execute(_sqlt("""
                SELECT s.slug, MIN(s.created_at) AS first_scan
                FROM   gl_scans s
                WHERE  s.event_type = 'scan'
                  AND  s.quality_status = 'valid'
                  AND  s.reviewed_at IS NOT NULL
                GROUP  BY s.slug
            """)).fetchall()
            for _sr in _scan_rows_d:
                _iid = SLUG_INBOX.get(_sr[0])
                if _iid and _sr[1]:
                    _dt = _sr[1] if _sr[1].tzinfo else _sr[1].replace(tzinfo=_tz.utc)
                    if _iid not in _inbox_first_scan_d or _dt < _inbox_first_scan_d[_iid]:
                        _inbox_first_scan_d[_iid] = _dt
        except Exception:
            pass

        for iid, phones in target_inboxes.items():
            for phone in phones:
                endpoint = "calls" if event_type == "calls" else "textMessages"
                direction_param = "toNumber" if event_type == "calls" else "toNumber"
                phone_digits = phone.lstrip("1") if len(phone) == 11 else phone
                try:
                    r = http.get(f"{FUB_BASE}/{endpoint}",
                                 params={direction_param: phone_digits, "limit": 100},
                                 headers=_hdrs_d, timeout=15)
                    items = r.json().get("calls" if event_type=="calls" else "textmessages", [])
                    _since_d = _inbox_first_scan_d.get(iid)
                    for item in items:
                        is_in = item.get("isIncoming", item.get("isInbound", False))
                        if not is_in:
                            continue
                        # Apply same first-scan cutoff used in the KPI count
                        if _since_d and item.get("created"):
                            try:
                                from datetime import datetime as _dtm
                                _item_dt = _dtm.fromisoformat(item["created"].replace("Z", "+00:00"))
                                if _item_dt < _since_d:
                                    continue
                            except Exception:
                                pass
                        pid    = item.get("personId")
                        # Get person details
                        person_name, addr, agent = "Unknown", "", ""
                        if pid:
                            try:
                                rp = http.get(f"{FUB_BASE}/people/{pid}", headers=_hdrs_d, timeout=10)
                                pp = rp.json()
                                person_name = f"{pp.get('firstName','')} {pp.get('lastName','')}".strip() or "Unknown"
                                addrs = pp.get("addresses", [])
                                if addrs and isinstance(addrs[0], dict):
                                    a = addrs[0]
                                    addr = " ".join(filter(None, [a.get("street",""), a.get("city",""), a.get("state","")]))
                                agent = pp.get("assignedTo", "")
                            except Exception:
                                pass
                        created = item.get("created", "")[:10] if item.get("created") else ""
                        dur = item.get("duration", 0) or 0
                        results.append({
                            "name": person_name, "address": addr, "agent": agent,
                            "date": created,
                            "type": f"Call ({dur}s)" if event_type=="calls" else "Text",
                            "fub_id": pid,
                            "fub_url": f"{FUB_PROFILE_BASE}/{pid}" if pid else ""
                        })
                except Exception as e:
                    log.warning(f"GL detail {event_type} phone={phone_digits}: {e}")

        # Dedupe by fub_id + date
        seen = set()
        deduped = []
        for r in results:
            key = (r.get("fub_id"), r.get("date"), r.get("type","")[:4])
            if key not in seen:
                seen.add(key)
                deduped.append(r)
        results = sorted(deduped, key=lambda x: x.get("date",""), reverse=True)

    return jsonify(results)


@bp.route("/residential-analytics/detail")
@login_required
def gl_resi_analytics_detail():
    """
    JSON endpoint: returns individual call/text/email records for Resi GL.
    Query params:
      type = calls | texts | emails | scans
      area = mailing area name (optional filter)
    """
    from sqlalchemy import text as sa_text2
    event_type  = request.args.get("type", "calls")
    area_filter = request.args.get("area", "")

    # Map UI type → event_type / source filter in res_gl_scans
    if event_type == "scans":
        et_filter = ("'scan'",)
    elif event_type == "calls":
        et_filter = ("'call'",)
    elif event_type == "texts":
        et_filter = ("'text'",)
    elif event_type == "emails":
        et_filter = ("'email'",)
    else:
        et_filter = ("'call'", "'text'", "'email'", "'gl_contact'")

    conditions = ["event_type IN (" + ",".join(et_filter) + ")"]
    if event_type == "scans":
        conditions.append("source = 'qr_scans'")
    else:
        conditions.append("source IN ('sheet_backfill', 'gl_nightly')")
    params = {}
    if area_filter:
        conditions.append("LOWER(TRIM(area)) = :area")
        params["area"] = area_filter.lower().strip()

    where_clause = " AND ".join(conditions)
    sql = f"""
        SELECT id, scan_date, first_name, last_name, phone, email,
               area, city, county, agent, fub_id, source, event_type, created_at
        FROM   res_gl_scans
        WHERE  {where_clause}
        ORDER  BY scan_date DESC, created_at DESC
        LIMIT  200
    """
    rows = db.session.execute(sa_text2(sql), params).fetchall()

    results = []
    for row in rows:
        fub_id = row[10]
        name = f"{row[2] or ''} {row[3] or ''}".strip() or "Unknown"
        addr = f"{row[7] or ''}, {row[8] or ''}".strip(", ") if (row[7] or row[8]) else ""
        results.append({
            "name":    name,
            "address": addr,
            "agent":   row[9] or "",
            "date":    str(row[1]) if row[1] else "",
            "area":    row[6] or "",
            "source":  row[11] or "",
            "fub_id":  fub_id,
            "fub_url": f"{FUB_PROFILE_BASE}/{fub_id}" if fub_id else ""
        })

    # Match KPI identity rule: one person/contact + event type + date.
    seen = set()
    deduped = []
    for result, row in zip(results, rows):
        identity = result.get("fub_id") or row[4] or row[5] or result.get("name") or row[0]
        key = (str(identity).lower(), event_type, result.get("date"))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(result)

    return jsonify(deduped)


# ── Residential GL Analytics ──────────────────────────────────────────────

# Keywords that flag a row in Company Mailings as CRE (not residential)
_CRE_KEYWORDS = {
    'industrial', 'retail', 'commercial', 'cre', 'property address',
    'over 10.5k', 'under 10.5k', 'over 15k', 'under 15k', 'over 20k',
    'under 20k', 'up to 20k', 'sq ft', 'vacancies',
}

def _is_cre_area(area: str) -> bool:
    a = area.lower()
    return any(kw in a for kw in _CRE_KEYWORDS)


@bp.route("/residential-analytics")
@login_required
def gl_residential_analytics():
    """Residential GL Analytics — QR scans + calls/texts/emails by mailing area."""
    from collections import defaultdict
    from sqlalchemy import text as sa_text

    # ── Phone-area label map (matches gl_nightly_sync.py RESI_PHONE_MAP) ────────
    # This is the canonical grouping: we roll up by area label, NOT by subdivision.
    # Key = normalised area label, value = county
    RESI_AREA_COUNTY = {
        "gl - delta kelly subs":       "Oakland",
        "gl - chris thompson":         "Macomb",
        "gl - secord lake":            "Gladwin",
        "gl - company non-rochester":  "Oakland",
        "gl - company rochester subs": "Oakland",
        "gl - resi eastside":          "Macomb",
    }

    # Legacy multi-tab inputs are intentionally disabled. The live year-specific
    # Company Mailings tab is loaded once below and is the only denominator.
    _gsvc = None
    SHEET_ID = GL_TRACKER_SHEET_ID
    rows_resi_sched, rows_2026, rows_2025 = [], [], []

    # area_meta: normalised_area → {display, letters, mail_date}
    # We accumulate letters/mail_date from both the Schedule tab and Company Mailings.
    # Grouping is by area label (the human-readable name on the sheet).
    area_meta = {}   # normalised → {display, letters, mail_date}

    import re as _re_md

    def _normalize_mail_date(date_str, sheet_year):
        """Append /YY to any M/D token that is missing a year portion."""
        yy = str(sheet_year)[-2:]
        def _add_year(m):
            token = m.group(0)
            if token.count('/') >= 2:
                return token
            return token + '/' + yy
        return _re_md.sub(r'\d{1,2}/\d{1,2}(?:/\d{2,4})?', _add_year, date_str)

    def _merge(key, display, letters, mail_date):
        key = key.lower().strip()
        if key not in area_meta:
            area_meta[key] = {'display': display, 'letters': 0, 'mail_date': ''}
        area_meta[key]['letters'] += letters
        if mail_date and not area_meta[key]['mail_date']:
            area_meta[key]['mail_date'] = mail_date

    # Residential GLs Schedule tab:
    # A(0)=Date, C(2)=County, D(3)=City/Criteria, E(4)=#Addresses, R(17)=Mail Date
    for r in rows_resi_sched[1:]:   # skip header row
        area_raw = r[3].strip() if len(r) > 3 else ''
        if not area_raw:
            continue
        letters_raw = r[4].strip() if len(r) > 4 else ''
        mail_raw    = r[17].strip() if len(r) > 17 else ''
        # Skip if no mail date (not yet mailed)
        if not mail_raw:
            continue
        try:
            letters = int(letters_raw.replace(',', '').split()[0])
        except (ValueError, AttributeError, IndexError):
            letters = 0
        if letters == 0:
            continue
        mail_norm = _normalize_mail_date(mail_raw, 2026)
        _merge(area_raw, area_raw, letters, mail_norm)

    # 2026 Company Mailings: D(3)=area, J(9)=letters, N(13)=mailed
    # C(2)=Commercial or Residential — skip CRE rows
    for r in rows_2026[2:]:
        def _c26(i): return r[i].strip() if len(r) > i else ''
        if _is_cre_area(_c26(3)) or _c26(2).lower() == 'commercial':
            continue
        area_raw    = _c26(3)
        letters_raw = _c26(9)
        mail_raw    = _c26(13)
        if not area_raw or not mail_raw:
            continue
        try:
            letters = int(letters_raw.replace(',', '').split()[0])
        except (ValueError, AttributeError, IndexError):
            letters = 0
        if letters == 0:
            continue
        mail_norm = _normalize_mail_date(mail_raw, 2026)
        _merge(area_raw, area_raw, letters, mail_norm)

    # 2025 Company Mailings: D(3)=area, I(8)=letters, O(14)=mailed (header row 1, totals row 2)
    for r in rows_2025[2:]:
        def _c25(i): return r[i].strip() if len(r) > i else ''
        if _is_cre_area(_c25(3)) or _c25(2).lower() == 'commercial':
            continue
        area_raw    = _c25(3)
        letters_raw = _c25(8)
        mail_raw    = _c25(14)
        if not area_raw or not mail_raw:
            continue
        try:
            letters = int(letters_raw.replace(',', '').split()[0])
        except (ValueError, AttributeError, IndexError):
            letters = 0
        if letters == 0:
            continue
        mail_norm = _normalize_mail_date(mail_raw, 2025)
        _merge(area_raw, area_raw, letters, mail_norm)

    # Replace the legacy multi-tab/2025 accumulation above with the one
    # authoritative year-specific Company Mailings ledger. Only documented
    # mailed rows form the response-rate denominator; produced-but-undated rows
    # remain visible in the financial summary and data-quality note.
    year = _analytics_year()
    data_warning = None
    mailing_data_error = None
    activity_data_error = None
    residential_mailing = {
        "year": year, "letters_produced": 0, "letters_mailed": 0,
        "unmailed_letters": 0, "spend": 0.0, "batches": [],
    }
    area_meta = {}
    try:
        company_rows = _load_company_mailings(year)
        residential_mailing = parse_company_mailings(company_rows, year)["Residential"]
        for batch in residential_mailing["batches"]:
            if not batch["mailed"]:
                continue
            key = batch["area"].lower().strip()
            if key not in area_meta:
                area_meta[key] = {"display": batch["area"], "letters": 0, "mail_date": ""}
            area_meta[key]["letters"] += batch["letters"]
            dates = [d for d in (area_meta[key]["mail_date"], batch["mail_date"]) if d]
            area_meta[key]["mail_date"] = ", ".join(dict.fromkeys(dates))
    except Exception as exc:
        log.exception("Residential GL Tracker load failed")
        data_warning = f"Live Golden Letter Tracker unavailable: {exc}"
        mailing_data_error = data_warning

    financial = _gl_financials("Residential", year, residential_mailing["spend"])

    # ── 2. Canonical scan/call/text/email ledger from res_gl_scans ─────────
    event_rows = db.session.execute(sa_text("""
        SELECT LOWER(TRIM(area)) as area_key, event_type, COUNT(*) as cnt
        FROM   res_gl_scans
        WHERE  area IS NOT NULL AND area != ''
          AND  event_type = 'scan'
          AND  source != 'fello_audit'
        GROUP  BY 1, 2
    """)).fetchall()

    scans_by_area  = defaultdict(int)
    calls_by_area  = defaultdict(int)
    texts_by_area  = defaultdict(int)
    emails_by_area = defaultdict(int)

    for r in event_rows:
        ak  = r[0]
        et  = r[1] or 'scan'
        cnt = r[2]
        if et == 'scan':
            scans_by_area[ak] += cnt

    # Grand totals from DB (all areas, including unattributed)
    total_scans = db.session.execute(sa_text("""
        SELECT COUNT(*)
        FROM   res_gl_scans
        WHERE  event_type = 'scan'
          AND  source != 'fello_audit'
    """)).scalar() or 0
    total_calls  = 0
    total_texts  = 0
    total_emails = 0

    total_fello = db.session.execute(
        sa_text("SELECT COUNT(*) FROM res_gl_scans WHERE source = 'fello_audit'")
    ).scalar() or 0

    # ── 3. Canonical calls/texts/emails ─────────────────────────────────────
    # The database already contains the historical Sheet backfill plus live
    # nightly events. Reading the Sheet again here would duplicate those rows.
    canonical_rows = db.session.execute(sa_text("""
        SELECT id, scan_date, area, event_type, source, fub_id, phone, email,
               first_name, last_name
        FROM res_gl_scans
    """)).mappings().all()
    canonical = canonical_residential_events(canonical_rows)
    scans_by_area = defaultdict(int)
    calls_by_area = defaultdict(int)
    texts_by_area = defaultdict(int)
    emails_by_area = defaultdict(int)
    for area_key, counts in canonical["by_area"].items():
        scans_by_area[area_key] = counts["scan"]
        calls_by_area[area_key] = counts["call"]
        texts_by_area[area_key] = counts["text"]
        emails_by_area[area_key] = counts["email"]
    total_scans = canonical["totals"]["scan"]
    total_fello = canonical["totals"]["fello"]
    total_calls = canonical["totals"]["call"]
    total_texts = canonical["totals"]["text"]
    total_emails = canonical["totals"]["email"]

    # ── 4. Build per-area stats table ─────────────────────────────────────
    area_stats = []
    for key, meta in sorted(area_meta.items(), key=lambda x: x[1]['display']):
        letters = meta['letters']
        scans   = scans_by_area.get(key, 0)
        calls   = calls_by_area.get(key, 0)
        texts   = texts_by_area.get(key, 0)
        emails  = emails_by_area.get(key, 0)
        total_resp = scans + calls + texts + emails
        area_stats.append({
            'area':      meta['display'],
            'letters':   letters,
            'scans':     scans,
            'calls':     calls,
            'texts':     texts,
            'emails':    emails,
            'mail_date': meta['mail_date'],
            'scan_pct':  round(scans / letters * 100, 1) if letters else 0,
            'resp_pct':  round(total_resp / letters * 100, 1) if letters else 0,
        })

    # Parse mail_date string into a sortable timestamp (most recent first as default)
    import re as _re
    def _parse_mail_ts(date_str):
        """Extract the latest date from strings like '7/29/25', '8/12 & 8/19', '1/13/25'."""
        if not date_str:
            return 0
        # Find all date-like tokens: M/D, M/D/YY, M/D/YYYY
        tokens = _re.findall(r'\d{1,2}/\d{1,2}(?:/\d{2,4})?', date_str)
        if not tokens:
            return 0
        best = 0
        for tok in tokens:
            parts = tok.split('/')
            try:
                mo, dy = int(parts[0]), int(parts[1])
                yr = int(parts[2]) if len(parts) > 2 else 99
                if yr < 100:
                    yr += 2000
                best = max(best, yr * 10000 + mo * 100 + dy)
            except (ValueError, IndexError):
                pass
        return best

    for a in area_stats:
        a['mail_date_ts'] = _parse_mail_ts(a['mail_date'])

    # Default sort: most recently mailed first, then by area name
    area_stats.sort(key=lambda x: (-x['mail_date_ts'], x['area']))

    # ── 5. Totals ─────────────────────────────────────────────────────────
    total_letters  = sum(a['letters'] for a in area_stats)
    total_resp_all = total_scans + total_calls + total_texts + total_emails
    unattributed   = total_scans - sum(scans_by_area.values())

    # ── 6. Weekly trend chart ──────────────────────────────────────────────
    try:
        chart_weeks = int(request.args.get('weeks', 16))
    except (ValueError, TypeError):
        chart_weeks = 16
    chart_weeks = max(4, min(chart_weeks, 104))   # clamp 4w – 2yr

    from datetime import date as _date, timedelta as _timedelta
    cutoff = _date.today() - _timedelta(weeks=chart_weeks)
    by_week = defaultdict(lambda: {"scan": 0, "call": 0, "text": 0})
    for day_text, counts in canonical["weekly"].items():
        try:
            day = _date.fromisoformat(day_text[:10])
        except (TypeError, ValueError):
            continue
        if day < cutoff:
            continue
        week = day - _timedelta(days=day.weekday())
        for event_name in ("scan", "call", "text"):
            by_week[week][event_name] += counts[event_name]

    chart_days = sorted(by_week)
    chart_labels = [str(day) for day in chart_days]
    chart_scans = [by_week[day]["scan"] for day in chart_days]
    chart_calls = [by_week[day]["call"] for day in chart_days]
    chart_texts = [by_week[day]["text"] for day in chart_days]

    # ── 7. Batch summary table ─────────────────────────────────────────────
    # Re-use area_meta, sorted by mail_date
    batch_rows = [
        {'area': m['display'], 'letters': m['letters'], 'mail_date': m['mail_date']}
        for m in area_meta.values()
        if m['letters'] > 0
    ]
    batch_rows.sort(key=lambda r: (0 if r['mail_date'] else 1, r['area']))
    total_batch = sum(r['letters'] for r in batch_rows)

    return render_template("gl_residential_analytics.html",
        area_stats      = area_stats,
        batch_rows      = batch_rows,
        total_batch     = total_batch,
        total_letters   = total_letters,
        total_scans     = total_scans,
        total_fello     = total_fello,
        total_calls     = total_calls,
        total_texts     = total_texts,
        total_emails    = total_emails,
        total_resp_all  = total_resp_all,
        unattributed    = unattributed,
        mailing_data_error = mailing_data_error,
        activity_data_error = activity_data_error,
        chart_weeks     = chart_weeks,
        division_name   = "Residential",
        year            = year,
        mailing         = residential_mailing,
        financial       = financial,
        data_warning    = data_warning,
        generated_at    = datetime.utcnow(),
        scan_pct        = round(total_scans / total_letters * 100, 1) if total_letters else None,
        fello_pct       = round(total_fello  / total_letters * 100, 1) if total_letters else None,
        calls_pct       = round(total_calls  / total_letters * 100, 1) if total_letters else None,
        texts_pct       = round(total_texts  / total_letters * 100, 1) if total_letters else None,
        emails_pct      = round(total_emails / total_letters * 100, 1) if total_letters else None,
        resp_pct        = round(total_resp_all / total_letters * 100, 1) if total_letters else None,
        chart_labels    = chart_labels,
        chart_scans     = chart_scans,
        chart_calls     = chart_calls,
        chart_texts     = chart_texts,
    )
