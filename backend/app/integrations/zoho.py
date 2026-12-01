"""Zoho CRM: import a client's leads, and write call results back.

Import (every SYNC_INTERVAL_SECS, and "Sync now"):
- First sync: leads already in Zoho arrive as "existing" (not called automatically), except those
  created in the last `recent_days` days with a "new" status, if the client chose that.
- Later syncs: leads created in Zoho after connecting, with a status in `new_statuses` (default:
  none set, or "Not Contacted"), arrive as "new", so campaigns (always-on ones within minutes) call them.
- Leads are matched by Zoho record id, then by phone. Known leads get their details updated; their
  status in VoicePilot never changes because of an import.

Write back (after each answered call's analysis, or when a campaign gives up on a lead):
- Lead Status from the outcome (`status_map`), a Note with the summary, and captured details into
  the Zoho fields the client mapped (`field_map`).
"""

import os
from datetime import datetime, timedelta

from sqlmodel import Session, select

from app.core.db import CallSession, Integration, Lead
from app.integrations.oauth import request
from app.outreach.leads import aware, field_key, normalize_phone, now

API_VERSION = os.getenv("ZOHO_CRM_API_VERSION", "v7")
LEAD_FIELDS = ["First_Name", "Last_Name", "Full_Name", "Phone", "Mobile", "Email", "Company", "Lead_Source", "Lead_Status", "City", "State", "Description", "Created_Time", "Modified_Time"]
# Copied onto the lead as {{variables}} (snake_case of the Zoho name).
DETAIL_FIELDS = ["Company", "Lead_Source", "City", "State", "Description"]
MAX_RECORDS_PER_SYNC = 2000  # 10 pages of 200

DEFAULT_NEW_STATUSES = ["", "Not Contacted"]  # "" = no status set
# Zoho's standard Lead Status values; only those that exist in the client's CRM are used.
DEFAULT_STATUS_MAP = {
    "interested": "Pre-Qualified",
    "callback": "Contact in Future",
    "not_interested": "Not Qualified",
    "no_decision": "Contacted",
    "wrong_number": "Junk Lead",
    "do_not_call": "Lost Lead",
    "unreachable": "Attempted to Contact",
}

OUTCOME_LABEL = {
    "interested": "Interested",
    "callback": "Call back",
    "not_interested": "Not interested",
    "no_decision": "No decision",
    "wrong_number": "Wrong number",
    "do_not_call": "Do not call",
    "unreachable": "No answer",
}


class ZohoError(Exception):
    pass


def _url(integration: Integration, path: str) -> str:
    return f"{integration.settings['api_domain']}/crm/{API_VERSION}/{path.lstrip('/')}"


def _check(resp, what: str) -> dict:
    if resp.status_code in (204, 304):
        return {}
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code >= 300:
        message = body.get("message") or body.get("code") or resp.text[:200]
        raise ZohoError(f"Zoho {what} failed ({resp.status_code}): {message}")
    return body


async def org_name(db: Session, integration: Integration) -> str:
    body = _check(await request(db, integration, "GET", _url(integration, "org")), "organisation lookup")
    org = (body.get("org") or [{}])[0]
    return org.get("company_name") or org.get("domain_name") or "Zoho CRM"


async def lead_options(db: Session, integration: Integration) -> dict:
    """The client's Lead Status values and fields, for the settings screen."""
    body = _check(await request(db, integration, "GET", _url(integration, "settings/fields"), params={"module": "Leads"}), "fields lookup")
    statuses: list[str] = []
    fields = []
    for f in body.get("fields", []):
        if f.get("api_name") == "Lead_Status":
            statuses = [v.get("actual_value") or v.get("display_value") for v in f.get("pick_list_values", []) if (v.get("actual_value") or v.get("display_value")) not in (None, "-None-")]
        if f.get("data_type") in ("text", "textarea", "picklist", "integer", "currency", "double", "date", "datetime", "email", "phone", "website") and not f.get("read_only"):
            fields.append({"api_name": f["api_name"], "label": f.get("field_label", f["api_name"]), "type": f.get("data_type")})
    return {"statuses": statuses, "fields": fields}


def default_settings(statuses: list[str]) -> dict:
    return {
        "new_statuses": [s for s in DEFAULT_NEW_STATUSES if s == "" or s in statuses],
        "recent_days": 0,
        "status_map": {k: v for k, v in DEFAULT_STATUS_MAP.items() if v in statuses},
        "field_map": {},
        "add_notes": True,
    }


def _zoho_time(value: str | None) -> datetime | None:
    try:
        return aware(datetime.fromisoformat(value)) if value else None
    except ValueError:
        return None


async def import_leads(db: Session, integration: Integration) -> dict:
    """Fetch leads created or changed since the last sync and add/update them as VoicePilot leads."""
    settings = integration.settings
    first = not integration.sync_cursor
    new_statuses = set(settings.get("new_statuses", DEFAULT_NEW_STATUSES))
    recent = now() - timedelta(days=int(settings.get("recent_days", 0)))
    connected_at = aware(integration.created_at) - timedelta(minutes=5)
    params = {"fields": ",".join(LEAD_FIELDS), "per_page": 200, "sort_by": "Modified_Time", "sort_order": "desc" if first else "asc"}
    # Ask from a second before the last change seen, so a lead changed in that same second isn't
    # missed; records already handled are skipped below.
    since = _zoho_time(integration.sync_cursor)
    headers = {"If-Modified-Since": (since - timedelta(seconds=1)).isoformat()} if since else {}

    records: list[dict] = []
    for page in range(1, MAX_RECORDS_PER_SYNC // 200 + 1):
        body = _check(await request(db, integration, "GET", _url(integration, "Leads"), params={**params, "page": page}, headers=headers), "lead import")
        records.extend(body.get("data", []))
        if not (body.get("info") or {}).get("more_records"):
            break

    known = {x.external_id: x for x in db.exec(select(Lead).where(Lead.client_id == integration.client_id, Lead.external_id.startswith("zoho:"))).all()}
    by_phone = {x.phone: x for x in db.exec(select(Lead).where(Lead.client_id == integration.client_id)).all()}
    result = {"fetched": len(records), "added": 0, "new": 0, "updated": 0, "no_phone": 0}
    cursor = integration.sync_cursor
    stamp = now()
    for rec in records:
        modified = rec.get("Modified_Time") or ""
        if modified and (not cursor or (_zoho_time(modified) or stamp) > (_zoho_time(cursor) or stamp)):
            cursor = modified
        phone = normalize_phone(rec.get("Mobile") or "") or normalize_phone(rec.get("Phone") or "")
        external = f"zoho:{rec.get('id')}"
        lead = known.get(external) or (by_phone.get(phone) if phone else None)
        if since and lead is not None and (_zoho_time(modified) or stamp) <= since:
            continue  # seen in the previous sync (the one-second overlap)
        first_name, last_name = (rec.get("First_Name") or "").strip(), (rec.get("Last_Name") or "").strip()
        if not first_name and not last_name and rec.get("Full_Name"):
            first_name, _, last_name = rec["Full_Name"].strip().partition(" ")
        details = {field_key(k): str(rec[k]).strip()[:500] for k in DETAIL_FIELDS if rec.get(k) not in (None, "")}
        details["crm_status"] = rec.get("Lead_Status") or ""
        if lead is not None:
            lead.first_name = first_name or lead.first_name
            lead.last_name = last_name or lead.last_name
            lead.email = (rec.get("Email") or "").strip() or lead.email
            lead.fields = {**(lead.fields or {}), **{k: v for k, v in details.items() if v}}
            if not lead.external_id:
                lead.external_id = external
            if phone and phone != lead.phone and phone not in by_phone:
                del by_phone[lead.phone]
                lead.phone = phone
                by_phone[phone] = lead
            lead.updated_at = stamp
            db.add(lead)
            result["updated"] += 1
            continue
        if not phone:
            result["no_phone"] += 1
            continue
        created = _zoho_time(rec.get("Created_Time")) or stamp
        status_ok = (rec.get("Lead_Status") or "") in new_statuses
        is_new = status_ok and (created >= recent if first else created >= connected_at)
        lead = Lead(
            client_id=integration.client_id,
            phone=phone,
            first_name=first_name,
            last_name=last_name,
            email=(rec.get("Email") or "").strip(),
            source="crm",
            external_id=external,
            fields={k: v for k, v in details.items() if v},
            status="new" if is_new else "existing",
        )
        db.add(lead)
        by_phone[phone] = lead
        known[external] = lead
        result["added"] += 1
        result["new"] += int(is_new)
    integration.sync_cursor = cursor or stamp.isoformat()
    db.add(integration)
    db.commit()
    return result


async def write_back(db: Session, integration: Integration, lead: Lead, call: CallSession | None, kind: str) -> str:
    """Update the Zoho lead after a call. Returns what was written (for the activity log)."""
    if not lead.external_id.startswith("zoho:"):
        return "Skipped: this lead isn't from Zoho."
    record_id = lead.external_id.removeprefix("zoho:")
    settings = integration.settings
    analysis = (call.analysis if call else None) or {}
    outcome = "unreachable" if kind == "unreachable" else analysis.get("outcome", "")
    done: list[str] = []

    data: dict = {"id": record_id}
    status = (settings.get("status_map") or {}).get(outcome)
    if status:
        data["Lead_Status"] = status
    captured = analysis.get("fields") or {}
    for capture, zoho_field in (settings.get("field_map") or {}).items():
        if captured.get(capture) and zoho_field:
            data[zoho_field] = captured[capture][:250]
    if len(data) > 1:
        body = _check(await request(db, integration, "PUT", _url(integration, "Leads"), json={"data": [data]}), "lead update")
        row = (body.get("data") or [{}])[0]
        if row.get("status") == "error":
            raise ZohoError(f"Zoho refused the update: {row.get('message')} {row.get('details') or ''}".strip())
        done.append(f"status → {status}" if status else "fields updated")
        if len(data) > (2 if status else 1):
            done.append(f"{len(data) - (2 if status else 1)} field(s) updated")

    if kind == "call_result" and settings.get("add_notes", True) and analysis.get("summary"):
        lines = [analysis["summary"]]
        if analysis.get("callback_time"):
            lines.append(f"Call back: {analysis['callback_time']}")
        lines += [f"{k.replace('_', ' ').capitalize()}: {v}" for k, v in captured.items()]
        if call is not None:
            lines.append(f"Call: {call.direction}, {int(call.duration_secs // 60)}m {int(call.duration_secs % 60):02d}s")
        note = {"Note_Title": f"VoicePilot call: {OUTCOME_LABEL.get(outcome, outcome or 'call')}", "Note_Content": "\n".join(lines)[:4000]}
        body = _check(await request(db, integration, "POST", _url(integration, f"Leads/{record_id}/Notes"), json={"data": [note]}), "note")
        row = (body.get("data") or [{}])[0]
        if row.get("status") == "error":
            raise ZohoError(f"Zoho refused the note: {row.get('message')}")
        done.append("note added")
    return ", ".join(done).capitalize() if done else "Nothing to update (no mapping for this outcome)."
