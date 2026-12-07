"""HubSpot CRM: a client's contacts come in as leads, and every call goes back to HubSpot.

Import (every SYNC_INTERVAL_SECS, "Sync now", and about 30 s after a HubSpot webhook):
- Either all contacts, or the contacts in one HubSpot list (segment) the client picks.
- All contacts: contacts created after connecting whose Lead status is one of `new_statuses`
  (default: none set, or New) arrive as "new", so campaigns call them. Contacts that were already in
  HubSpot come in as "existing" (not called), except those created in the last `recent_days` days
  before connecting.
- One list: contacts added to the list after it was chosen arrive as "new", whatever their Lead
  status. Members from before arrive as "existing", except those added in the last `recent_days`.
- Contacts are matched by HubSpot id, then by phone. Known leads get their details updated, but an
  import never changes their status in VoicePilot. Contacts without a phone number are skipped.
- `extra_properties`: more HubSpot properties copied onto the lead as {{variables}}.

Write back (after each answered call's analysis, or when a campaign gives up on a lead). Each step
runs once, even if the job is retried (the job's `progress`):
- the contact's Lead status from the outcome (`status_map`), and captured details into the HubSpot
  properties the client mapped (`field_map`);
- VoicePilot's own contact properties (last outcome, summary, last called, attempts, call-back time,
  appointment) in a "VoicePilot" property group, so the client can filter, build lists and report;
- the call on the contact's timeline (a Call activity with outcome, summary, duration and numbers);
- a follow-up task for the contact's owner, for the outcomes in `task_outcomes`;
- a deal for an interested contact that has no deal yet (`create_deal`, `pipeline`, `deal_stage`).
Leads that aren't from HubSpot (inbound callers, leads added here) are found in HubSpot by phone or
email, or added as new contacts if they answered (`add_other_leads`), then written back the same way.

Connecting: either the client signs in (N3X's OAuth app), or pastes the access token of a private app
they create in their own HubSpot account with the scopes in TOKEN_SCOPES (check_token). Both reach the
same API with a bearer token, so everything below works the same either way.

A lead's external_id is "hubspot:<hub id>:<contact id>". Contact ids belong to one HubSpot account,
so a lead from another account is never written to the account connected now.
"""

import asyncio
import base64
import hashlib
import hmac
import html
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
from loguru import logger
from sqlmodel import Session, select

from app.core import config
from app.core.db import CallSession, Integration, Lead, PhoneLine
from app.integrations.google import IST
from app.integrations.oauth import ReconnectNeeded, request
from app.outreach.leads import aware, display_name, field_key, normalize_phone, now

API = "https://api.hubapi.com"
V = config.HUBSPOT_API_VERSION

CONTACT_PROPS = ["firstname", "lastname", "email", "phone", "mobilephone", "company", "jobtitle", "city", "state", "country", "website", "hs_lead_status", "createdate", "lastmodifieddate"]
DETAIL_PROPS = ["company", "jobtitle", "city", "state", "country", "website"]  # copied onto the lead as {{variables}}
PAGE = 200  # search page size (HubSpot's maximum)
MAX_PAGES = 25  # 5,000 changed contacts per sync; HubSpot search stops at 10,000
LIST_PAGE = 250
LIST_MAX_PAGES = 20
OVERLAP_MS = 2 * 60 * 1000  # HubSpot search can lag a little behind recent changes, so look back a bit
WEBHOOK_DELAY_SECS = 30  # after a webhook, give HubSpot search time to see the new contact
MAX_EXTRA_PROPERTIES = 20

DEFAULT_NEW_STATUSES = ["", "NEW"]  # "" = no Lead status set
# HubSpot's standard Lead status values; only those that exist in the client's account are used.
DEFAULT_STATUS_MAP = {
    "interested": "IN_PROGRESS",
    "callback": "BAD_TIMING",
    "not_interested": "UNQUALIFIED",
    "no_decision": "CONNECTED",
    "wrong_number": "UNQUALIFIED",
    "do_not_call": "UNQUALIFIED",
    "unreachable": "ATTEMPTED_TO_CONTACT",
}
STATUS_LABEL = {
    "NEW": "New",
    "OPEN": "Open",
    "IN_PROGRESS": "In Progress",
    "OPEN_DEAL": "Open Deal",
    "UNQUALIFIED": "Unqualified",
    "ATTEMPTED_TO_CONTACT": "Attempted to Contact",
    "CONNECTED": "Connected",
    "BAD_TIMING": "Bad Timing",
}
DEFAULT_TASK_OUTCOMES = ["interested", "callback"]
OUTCOME_LABEL = {
    "interested": "Interested",
    "callback": "Call back",
    "not_interested": "Not interested",
    "no_decision": "No decision",
    "wrong_number": "Wrong number",
    "do_not_call": "Do not call",
    "unreachable": "No answer",
}

# HubSpot's default call outcomes (hs_call_disposition takes these ids, not the labels).
DISPOSITION = {
    "connected": "f240bbac-87c9-4f6e-bf70-924b57d47db7",
    "no_answer": "73a0d17f-1163-4015-bdd5-ec830791da20",
    "wrong_number": "17b47fee-58de-441e-a44c-c6300d46f273",
}
# HubSpot-defined association types (from the activity or deal to the contact).
CALL_TO_CONTACT, TASK_TO_CONTACT, DEAL_TO_CONTACT = 194, 204, 3

GROUP = "voicepilot"
VOICEPILOT_PROPS = [
    {
        "name": "voicepilot_last_outcome",
        "label": "VoicePilot last call outcome",
        "type": "enumeration",
        "fieldType": "select",
        "description": "How the last VoicePilot AI call with this contact ended.",
        "options": [{"label": OUTCOME_LABEL[k], "value": k, "displayOrder": i, "hidden": False} for i, k in enumerate(OUTCOME_LABEL)],
    },
    {"name": "voicepilot_last_summary", "label": "VoicePilot call summary", "type": "string", "fieldType": "textarea", "description": "Summary of the last answered VoicePilot AI call."},
    {"name": "voicepilot_last_called", "label": "VoicePilot last called", "type": "datetime", "fieldType": "date", "description": "When VoicePilot last called this contact."},
    {"name": "voicepilot_call_attempts", "label": "VoicePilot call attempts", "type": "number", "fieldType": "number", "description": "Calls VoicePilot has placed to this contact."},
    {"name": "voicepilot_callback_time", "label": "VoicePilot call-back time", "type": "string", "fieldType": "text", "description": "When the contact asked to be called back, in their words."},
    {"name": "voicepilot_appointment", "label": "VoicePilot appointment", "type": "string", "fieldType": "text", "description": "Appointment booked during a VoicePilot AI call."},
]


# What a private app needs ticked for VoicePilot (the OAuth app's scopes without "oauth").
TOKEN_SCOPES = [
    "crm.objects.contacts.read",
    "crm.objects.contacts.write",
    "crm.schemas.contacts.read",
    "crm.schemas.contacts.write",
    "crm.lists.read",
    "crm.objects.deals.read",
    "crm.objects.deals.write",
]
# Without these, nothing works; the others only switch off lists, deals or VoicePilot's fields.
TOKEN_ESSENTIAL = ["crm.objects.contacts.read", "crm.objects.contacts.write", "crm.schemas.contacts.read"]


class HubSpotError(Exception):
    def __init__(self, message: str, status: int = 0, category: str = ""):
        super().__init__(message)
        self.status = status
        self.category = category


class ContactGone(LookupError):
    """The HubSpot contact was deleted or merged away: retrying won't help."""


# ---------------------------------------------------------------- API plumbing


def _check(resp, what: str) -> dict:
    if resp.status_code < 300 and not resp.content:
        return {}
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {"results": body} if isinstance(body, list) else {}
    if resp.status_code < 300:
        return body
    category = str(body.get("category") or body.get("status") or "")
    message = str(body.get("message") or resp.text[:200] or resp.status_code)
    if resp.status_code == 401:
        raise ReconnectNeeded("HubSpot access was revoked or expired. Connect again.")
    if resp.status_code == 403 or category == "MISSING_SCOPES":
        raise HubSpotError(f"HubSpot didn't allow this ({what}): the connection is missing a permission. Disconnect HubSpot and connect it again. Details: {message[:200]}", resp.status_code, category)
    raise HubSpotError(f"HubSpot {what} failed ({resp.status_code}): {message[:300]}", resp.status_code, category)


async def _api(db: Session, integration: Integration, method: str, path: str, what: str, **kwargs) -> dict:
    """A HubSpot API call; waits and retries when HubSpot says we're going too fast (429)."""
    for attempt in range(3):
        resp = await request(db, integration, method, f"{API}{path}", **kwargs)
        if resp.status_code != 429 or attempt == 2:
            break
        try:
            wait = float(resp.headers.get("Retry-After") or 1.5)
        except ValueError:
            wait = 1.5
        await asyncio.sleep(min(max(wait, 0.5), 10))
    return _check(resp, what)


def _ms(value) -> int | None:
    """HubSpot date-times arrive as ISO strings or epoch milliseconds."""
    if value in (None, ""):
        return None
    text = str(value)
    if text.isdigit():
        return int(text)
    try:
        return int(datetime.fromisoformat(text).timestamp() * 1000)
    except ValueError:
        return None


def _dt(value) -> datetime | None:
    ms = _ms(value)
    return datetime.fromtimestamp(ms / 1000, UTC) if ms is not None else None


def _iso(when: datetime) -> str:
    return aware(when).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def external_id(integration: Integration, contact_id: str) -> str:
    return f"hubspot:{integration.settings.get('hub_id', '')}:{contact_id}"


def contact_id(integration: Integration, lead: Lead) -> str | None:
    """The lead's contact id in the connected HubSpot account, or None."""
    if not lead.external_id.startswith("hubspot:"):
        return None
    hub, _, cid = lead.external_id.removeprefix("hubspot:").partition(":")
    return cid if cid and hub == str(integration.settings.get("hub_id", "")) else None


# ---------------------------------------------------------------- connecting with a private app token


async def check_token(token: str) -> dict:
    """Check a private app access token the client pasted. Returns the connection's settings (hub id,
    scopes) and a label; raises HubSpotError saying what's wrong (not accepted, missing scopes)."""
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=20) as http:
        # Which account the token belongs to.
        info: dict = {}
        for path in ("/account-info/v3/details", f"/account-info/{V}/details"):
            resp = await http.get(f"{API}{path}", headers=headers)
            if resp.status_code == 401:
                raise HubSpotError("HubSpot didn't accept this token. Copy the private app's access token again (it starts with “pat-”) and paste the whole of it.", 401)
            if resp.status_code < 300:
                info = resp.json()
                break
        hub_id = str(info.get("portalId") or "")
        # Which scopes the private app has (best effort: if HubSpot won't say, the checks below still run).
        scopes: list[str] = []
        try:
            look = await http.post(f"{API}/oauth/v2/private-apps/get/access-token-info", json={"tokenKey": token})
            if look.status_code < 300:
                data = look.json()
                scopes = [str(x) for x in data.get("scopes") or []]
                hub_id = hub_id or str(data.get("hubId") or "")
        except (httpx.HTTPError, ValueError):
            pass
        if not hub_id:
            raise HubSpotError("HubSpot didn't say which account this token belongs to. Check that it's a private app's access token, then try again.")
        missing = [x for x in TOKEN_SCOPES if x not in scopes] if scopes else []
        if any(x in TOKEN_ESSENTIAL for x in missing):
            raise HubSpotError(f"The private app is missing scopes VoicePilot needs: {', '.join(missing)}. Tick them on the app's Scopes tab in HubSpot, save, and paste the token again.")
        if not scopes:
            # Couldn't read the scopes: try what VoicePilot does all the time instead.
            for method, path, kwargs, scope in (
                ("GET", f"/crm/properties/{V}/contacts", {}, "crm.schemas.contacts.read"),
                ("POST", f"/crm/objects/{V}/contacts/search", {"json": {"limit": 1, "properties": ["email"]}}, "crm.objects.contacts.read"),
            ):
                resp = await http.request(method, f"{API}{path}", headers=headers, **kwargs)
                if resp.status_code in (401, 403):
                    raise HubSpotError(f"The private app can't do what VoicePilot needs (missing the {scope} scope at least). Tick these scopes on its Scopes tab in HubSpot: {', '.join(TOKEN_SCOPES)}.", resp.status_code)
    settings = {"hub_id": hub_id, "hub_domain": "", "user": "", "scopes": scopes, "auth": "token", "missing_scopes": missing}
    return {"settings": settings, "account": f"HubSpot account {hub_id}"}


# ---------------------------------------------------------------- settings screen


async def contact_properties(db: Session, integration: Integration) -> list[dict]:
    return (await _api(db, integration, "GET", f"/crm/properties/{V}/contacts", "property lookup")).get("results", [])


def lead_statuses(props: list[dict]) -> list[dict]:
    for p in props:
        if p.get("name") == "hs_lead_status":
            return [{"value": o["value"], "label": o.get("label") or o["value"]} for o in p.get("options", []) if o.get("value") and not o.get("hidden")]
    return []


def _writable(p: dict) -> bool:
    meta = p.get("modificationMetadata") or {}
    return not (p.get("hidden") or p.get("calculated") or meta.get("readOnlyValue"))


def _own(p: dict) -> bool:
    """A property worth offering: not one of HubSpot's internal hs_ ones, and not ours."""
    name = p.get("name", "")
    return not name.startswith(("hs_", f"{GROUP}_")) and not p.get("hidden")


async def contact_lists(db: Session, integration: Integration) -> list[dict]:
    """The account's contact lists (segments), for "call the contacts in this list"."""
    out: list[dict] = []
    offset = 0
    for _ in range(4):
        body = await _api(
            db,
            integration,
            "POST",
            f"/crm/lists/{V}/search",
            "list lookup",
            json={"objectTypeId": "0-1", "processingTypes": ["MANUAL", "DYNAMIC", "SNAPSHOT"], "additionalProperties": ["hs_list_size"], "count": 500, "offset": offset},
        )
        for item in body.get("lists", []):
            if str(item.get("objectTypeId", "0-1")) != "0-1" or item.get("listId") is None:
                continue
            size = str((item.get("additionalProperties") or {}).get("hs_list_size") or "")
            out.append({"id": str(item["listId"]), "name": item.get("name") or f"List {item['listId']}", "type": item.get("processingType", ""), "size": int(size) if size.isdigit() else None})
        if not body.get("hasMore"):
            break
        offset = int(body.get("offset") or offset + 500)
    return sorted(out, key=lambda x: x["name"].lower())


async def deal_pipelines(db: Session, integration: Integration) -> list[dict]:
    body = await _api(db, integration, "GET", f"/crm/pipelines/{V}/deals", "pipeline lookup")
    return [
        {
            "id": str(p["id"]),
            "label": p.get("label") or str(p["id"]),
            "stages": [{"id": str(s["id"]), "label": s.get("label") or str(s["id"])} for s in sorted(p.get("stages", []), key=lambda s: s.get("displayOrder", 0)) if not s.get("archived")],
        }
        for p in sorted(body.get("results", []), key=lambda p: p.get("displayOrder", 0))
        if not p.get("archived")
    ]


async def options(db: Session, integration: Integration) -> dict:
    """Everything the settings screen offers. Lists and pipelines are optional extras: if HubSpot
    refuses one of them, the rest still works and the reason is shown."""
    props = await contact_properties(db, integration)
    out: dict = {
        "statuses": lead_statuses(props),
        "fields": sorted(
            ({"name": p["name"], "label": p.get("label") or p["name"], "type": p.get("type", "")} for p in props if _own(p) and _writable(p) and p.get("type") in ("string", "number") and p.get("fieldType") not in ("file", "html")),
            key=lambda f: f["label"].lower(),
        ),
        "properties": sorted(
            ({"name": p["name"], "label": p.get("label") or p["name"]} for p in props if _own(p) and p["name"] not in CONTACT_PROPS),
            key=lambda f: f["label"].lower(),
        ),
        "lists": [],
        "pipelines": [],
        "problems": [],
        "hub_id": integration.settings.get("hub_id", ""),
    }
    for key, fn in (("lists", contact_lists), ("pipelines", deal_pipelines)):
        try:
            out[key] = await fn(db, integration)
        except HubSpotError as e:
            out["problems"].append(str(e))
    return out


def default_settings(statuses: list[str]) -> dict:
    return {
        "source": "all",
        "list_id": "",
        "list_name": "",
        "list_chosen_at": "",
        "new_statuses": [s for s in DEFAULT_NEW_STATUSES if s == "" or s in statuses],
        "recent_days": 0,
        "extra_properties": [],
        "status_map": {k: v for k, v in DEFAULT_STATUS_MAP.items() if v in statuses},
        "field_map": {},
        "field_types": {},
        "log_calls": True,
        "voicepilot_fields": True,
        "task_outcomes": list(DEFAULT_TASK_OUTCOMES),
        "create_deal": False,
        "pipeline": "",
        "deal_stage": "",
        "add_other_leads": True,
    }


async def ensure_properties(db: Session, integration: Integration) -> None:
    """Create the VoicePilot property group and contact properties (once; existing ones are kept)."""
    try:
        await _api(db, integration, "POST", f"/crm/properties/{V}/contacts/groups", "property setup", json={"name": GROUP, "label": "VoicePilot", "displayOrder": -1})
    except HubSpotError as e:
        if e.status != 409:
            raise
    existing = {p.get("name") for p in await contact_properties(db, integration)}
    for prop in VOICEPILOT_PROPS:
        if prop["name"] in existing:
            continue
        try:
            await _api(db, integration, "POST", f"/crm/properties/{V}/contacts", "property setup", json={**prop, "groupName": GROUP})
        except HubSpotError as e:
            if e.status != 409:
                raise
    integration.settings = {**integration.settings, "props_ready": True}
    db.add(integration)
    db.commit()


# ---------------------------------------------------------------- import


def _props_to_fetch(settings: dict) -> list[str]:
    extra = [p for p in settings.get("extra_properties") or [] if p not in CONTACT_PROPS][:MAX_EXTRA_PROPERTIES]
    return CONTACT_PROPS + extra


def _details(settings: dict, props: dict) -> dict:
    details = {k: str(props[k]).strip()[:500] for k in DETAIL_PROPS if props.get(k) not in (None, "")}
    for name in settings.get("extra_properties") or []:
        if props.get(name) not in (None, ""):
            details[field_key(name)] = str(props[name]).strip()[:500]
    status = props.get("hs_lead_status") or ""
    details["crm_status"] = STATUS_LABEL.get(status, status)
    return {k: v for k, v in details.items() if v}


def _store(db: Session, integration: Integration, items: list[tuple[dict, datetime | None]], is_new: Callable[[dict, datetime | None], bool], skip_seen_ms: int = 0) -> dict:
    """Add or update a lead for each HubSpot contact (with when it joined the list, in list mode).
    skip_seen_ms: known contacts not changed since then were handled by the previous sync."""
    prefix = f"hubspot:{integration.settings.get('hub_id', '')}:"
    leads = db.exec(select(Lead).where(Lead.client_id == integration.client_id)).all()
    known = {x.external_id: x for x in leads if x.external_id.startswith(prefix)}
    by_phone = {x.phone: x for x in leads}
    result = {"fetched": len(items), "added": 0, "new": 0, "updated": 0, "no_phone": 0}
    stamp = now()
    for rec, joined in items:
        props = rec.get("properties") or {}
        cid = str(rec.get("id") or props.get("hs_object_id") or "")
        if not cid:
            continue
        external = prefix + cid
        phone = normalize_phone(props.get("mobilephone") or "") or normalize_phone(props.get("phone") or "")
        lead = known.get(external) or (by_phone.get(phone) if phone else None)
        if lead is not None and skip_seen_ms and (_ms(props.get("lastmodifieddate")) or 0) <= skip_seen_ms:
            continue  # seen in the previous sync (the look-back overlap)
        first_name, last_name = (props.get("firstname") or "").strip(), (props.get("lastname") or "").strip()
        details = _details(integration.settings, props)
        if lead is not None:
            lead.first_name = first_name or lead.first_name
            lead.last_name = last_name or lead.last_name
            lead.email = (props.get("email") or "").strip() or lead.email
            lead.fields = {**(lead.fields or {}), **details}
            if not lead.external_id or (lead.external_id.startswith("hubspot:") and not lead.external_id.startswith(prefix)):
                lead.external_id = external
                known[external] = lead
            if phone and phone != lead.phone and phone not in by_phone:
                by_phone.pop(lead.phone, None)
                lead.phone = phone
                by_phone[phone] = lead
            lead.updated_at = stamp
            db.add(lead)
            result["updated"] += 1
            continue
        if not phone:
            result["no_phone"] += 1
            continue
        new = is_new(props, joined)
        lead = Lead(
            client_id=integration.client_id,
            phone=phone,
            first_name=first_name,
            last_name=last_name,
            email=(props.get("email") or "").strip(),
            source="crm",
            external_id=external,
            fields=details,
            status="new" if new else "existing",
        )
        db.add(lead)
        by_phone[phone] = lead
        known[external] = lead
        result["added"] += 1
        result["new"] += int(new)
    return result


async def import_contacts(db: Session, integration: Integration) -> dict:
    """Fetch contacts (all of them, or one list's) and add/update them as VoicePilot leads."""
    if not integration.settings.get("hub_id"):
        raise ReconnectNeeded("HubSpot didn't say which account is connected. Connect again.")
    if integration.settings.get("source") == "list":
        return await _import_list(db, integration)
    return await _import_all(db, integration)


async def _import_all(db: Session, integration: Integration) -> dict:
    settings = integration.settings
    cursor = int(integration.sync_cursor) if integration.sync_cursor.isdigit() else 0
    since = max(cursor - OVERLAP_MS, 0) if cursor else 0
    body: dict = {"sorts": [{"propertyName": "lastmodifieddate", "direction": "ASCENDING"}], "properties": _props_to_fetch(settings), "limit": PAGE}
    if since:
        body["filterGroups"] = [{"filters": [{"propertyName": "lastmodifieddate", "operator": "GTE", "value": str(since)}]}]
    records: list[dict] = []
    after = None
    capped = False
    for page in range(MAX_PAGES):
        data = await _api(db, integration, "POST", f"/crm/objects/{V}/contacts/search", "contact import", json={**body, **({"after": after} if after else {})})
        records += data.get("results", [])
        after = ((data.get("paging") or {}).get("next") or {}).get("after")
        if not after:
            break
        capped = page == MAX_PAGES - 1
        await asyncio.sleep(0.25)  # HubSpot allows about five searches a second per account

    new_statuses = set(settings.get("new_statuses", DEFAULT_NEW_STATUSES))
    threshold = aware(integration.created_at) - timedelta(days=int(settings.get("recent_days", 0)), minutes=5)

    def is_new(props: dict, _joined: datetime | None) -> bool:
        created = _dt(props.get("createdate")) or now()
        return (props.get("hs_lead_status") or "") in new_statuses and created >= threshold

    result = _store(db, integration, [(r, None) for r in records], is_new, skip_seen_ms=cursor)
    newest = max([cursor, *(_ms((r.get("properties") or {}).get("lastmodifieddate")) or 0 for r in records)])
    if capped and newest <= cursor:
        # Over 5,000 contacts changed within the same moment (a bulk import): step past them.
        newest = cursor + OVERLAP_MS + 1
        logger.warning(f"HubSpot import for client {integration.client_id}: too many changes at one time; skipping ahead")
    integration.sync_cursor = str(newest) if newest else ""
    db.add(integration)
    db.commit()
    return result


async def _import_list(db: Session, integration: Integration) -> dict:
    settings = integration.settings
    list_id = str(settings.get("list_id") or "")
    if not list_id:
        return {"fetched": 0, "added": 0, "new": 0, "updated": 0, "no_phone": 0, "skipped": "Choose a HubSpot list in Settings."}
    head, _, token = integration.sync_cursor.partition("|")
    if head != f"list:{list_id}":
        token = ""
    fresh = not token  # reading the list from the start: refresh known contacts' details too
    members: list[tuple[str, datetime | None]] = []
    restarted = False
    page = 0
    while page < LIST_MAX_PAGES:
        params = {"limit": LIST_PAGE, **({"after": token} if token else {})}
        try:
            data = await _api(db, integration, "GET", f"/crm/lists/{V}/{list_id}/memberships/join-order", "list import", params=params)
        except HubSpotError as e:
            if e.status == 404:
                raise HubSpotError("The chosen HubSpot list no longer exists. Choose another list in Settings.", 404) from e
            if e.status == 400 and token and not restarted:
                token, restarted, fresh = "", True, True  # the saved place in the list is no longer valid: start over
                members.clear()
                continue
            raise
        page += 1
        members += [(str(r["recordId"]), _dt(r.get("membershipTimestamp"))) for r in data.get("results", []) if r.get("recordId") is not None]
        nxt = ((data.get("paging") or {}).get("next") or {}).get("after")
        if not nxt:
            break  # the saved place stays on this last page, which is read again next time for newcomers
        token = str(nxt)

    prefix = f"hubspot:{settings.get('hub_id', '')}:"
    known = {x.external_id for x in db.exec(select(Lead).where(Lead.client_id == integration.client_id, Lead.external_id.startswith(prefix))).all()}
    joined_at = dict(members)
    unknown = [rid for rid in joined_at if fresh or prefix + rid not in known]
    contacts: list[dict] = []
    for i in range(0, len(unknown), 100):
        data = await _api(
            db,
            integration,
            "POST",
            f"/crm/objects/{V}/contacts/batch/read",
            "contact import",
            json={"properties": _props_to_fetch(settings), "inputs": [{"id": rid} for rid in unknown[i : i + 100]]},
        )
        contacts += data.get("results", [])

    chosen = _dt(settings.get("list_chosen_at")) or aware(integration.created_at)
    threshold = chosen - timedelta(days=int(settings.get("recent_days", 0)), minutes=5)
    result = _store(db, integration, [(c, joined_at.get(str(c.get("id")))) for c in contacts], lambda _p, joined: (joined or now()) >= threshold)
    result["fetched"] = len(members)
    integration.sync_cursor = f"list:{list_id}|{token}"
    db.add(integration)
    db.commit()
    return result


# ---------------------------------------------------------------- webhooks


def webhook_url() -> str:
    return f"{config.OAUTH_REDIRECT_BASE}/api/integrations/hubspot/webhook"


def valid_signature(method: str, uri: str, body: bytes, signature: str, timestamp: str) -> bool:
    """HubSpot's v3 request signature: base64 HMAC-SHA256 of method + URI + body + timestamp, keyed
    with the app's client secret. Requests older than five minutes are refused (replays)."""
    secret = config.HUBSPOT_CLIENT_SECRET
    if not (secret and signature and timestamp.isdigit()):
        return False
    if abs(time.time() * 1000 - int(timestamp)) > 5 * 60 * 1000:
        return False
    message = method.upper().encode() + uri.encode() + body + timestamp.encode()
    expected = base64.b64encode(hmac.new(secret.encode(), message, hashlib.sha256).digest()).decode()
    return hmac.compare_digest(expected, signature)


def sync_soon(db: Session, integration: Integration) -> None:
    """Something changed in HubSpot: import in about 30 s rather than at the next regular check."""
    target = now() + timedelta(seconds=WEBHOOK_DELAY_SECS)
    pending = _dt(integration.settings.get("sync_soon_at"))
    last = aware(integration.last_sync_at)
    if pending and (last is None or pending > last) and pending <= target:
        return  # already due soon
    integration.settings = {**integration.settings, "sync_soon_at": _iso(target)}
    db.add(integration)


def sync_due(integration: Integration, stamp: datetime) -> bool:
    """A webhook asked for an import that hasn't run yet, and its time has come."""
    pending = _dt((integration.settings or {}).get("sync_soon_at"))
    last = aware(integration.last_sync_at)
    return bool(pending and pending <= stamp and (last is None or pending > last))


# ---------------------------------------------------------------- write back


def _phone_variants(phone: str) -> list[str]:
    """How a number may be typed in HubSpot (it keeps phone numbers as entered)."""
    digits = phone.lstrip("+")
    out = {phone, digits}
    if phone.startswith("+91") and len(digits) == 12:
        local = digits[2:]
        out |= {local, f"0{local}", f"+91 {local}", f"+91 {local[:5]} {local[5:]}", f"{local[:5]} {local[5:]}", f"+91-{local}", f"91 {local}"}
    return sorted(out)


async def find_contact(db: Session, integration: Integration, lead: Lead) -> str | None:
    variants = _phone_variants(lead.phone)
    groups = [{"filters": [{"propertyName": prop, "operator": "IN", "values": variants}]} for prop in ("mobilephone", "phone")]
    if lead.email:
        groups.append({"filters": [{"propertyName": "email", "operator": "EQ", "value": lead.email.strip().lower()}]})
    data = await _api(db, integration, "POST", f"/crm/objects/{V}/contacts/search", "contact lookup", json={"filterGroups": groups, "properties": ["email"], "limit": 1})
    found = data.get("results") or []
    return str(found[0]["id"]) if found else None


async def create_contact(db: Session, integration: Integration, lead: Lead) -> str:
    props = {"phone": lead.phone, "firstname": lead.first_name, "lastname": lead.last_name, "email": lead.email.strip()}
    props = {k: v for k, v in props.items() if v}
    for attempt in range(2):
        try:
            return str((await _api(db, integration, "POST", f"/crm/objects/{V}/contacts", "adding the contact", json={"properties": props}))["id"])
        except HubSpotError as e:
            existing = re.search(r"Existing ID:\s*(\d+)", str(e))
            if e.status == 409 and existing:
                return existing.group(1)  # the email address is already on a contact
            if e.status == 400 and "email" in props and attempt == 0 and "email" in str(e).lower():
                props.pop("email")  # HubSpot refused the email address: add the contact without it
                continue
            raise
    raise HubSpotError("HubSpot didn't add the contact.")


def _number(value: str) -> str | None:
    match = re.search(r"-?\d[\d,]*(\.\d+)?", value)
    return match.group(0).replace(",", "") if match else None


def _our_number(db: Session, call: CallSession | None) -> str:
    if call is None or not call.line_id:
        return ""
    line = db.get(PhoneLine, call.line_id)
    return line.number if line else ""


def _next_work_morning() -> datetime:
    """10:00 India time on the next day that isn't a Sunday: when follow-up tasks are due."""
    day = datetime.now(IST).date() + timedelta(days=1)
    if day.weekday() == 6:
        day += timedelta(days=1)
    return datetime(day.year, day.month, day.day, 10, 0, tzinfo=IST)


def _html(lines: list[str]) -> str:
    return "<br>".join(html.escape(x) for x in lines if x)


def _call_lines(lead: Lead, call: CallSession | None, analysis: dict, outcome: str, answered: bool) -> list[str]:
    if not answered:
        return [f"No answer after {lead.attempts} {'try' if lead.attempts == 1 else 'tries'}."]
    lines = [analysis.get("summary", ""), f"Outcome: {OUTCOME_LABEL.get(outcome, outcome)}"]
    if analysis.get("callback_time"):
        lines.append(f"Call back: {analysis['callback_time']}")
    if (lead.fields or {}).get("appointment"):
        lines.append(f"Appointment: {lead.fields['appointment']}")
    lines += [f"{k.replace('_', ' ').capitalize()}: {v}" for k, v in (analysis.get("fields") or {}).items()]
    if call is not None:
        lines.append(f"Call: {call.direction}, {int(call.duration_secs // 60)}m {int(call.duration_secs % 60):02d}s")
    return lines


async def _contact_brief(db: Session, integration: Integration, cid: str) -> dict:
    """The contact's owner, company and deals (for the follow-up task and the deal)."""
    try:
        body = await _api(db, integration, "GET", f"/crm/objects/{V}/contacts/{cid}", "contact lookup", params={"properties": "hubspot_owner_id,company", "associations": "deals"})
    except HubSpotError as e:
        if e.status == 404:
            raise ContactGone("The contact was deleted in HubSpot.") from e
        raise
    props = body.get("properties") or {}
    deals = (((body.get("associations") or {}).get("deals") or {}).get("results")) or []
    return {"owner": props.get("hubspot_owner_id") or "", "company": props.get("company") or "", "deals": deals}


def _association(cid: str, type_id: int) -> list[dict]:
    return [{"to": {"id": cid}, "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": type_id}]}]


async def write_back(db: Session, integration: Integration, lead: Lead, call: CallSession | None, kind: str, progress: dict) -> str:
    """Update HubSpot after a call. `progress` records finished steps (kept on the job), so a retry
    after a partial failure doesn't log the call or create the task twice. Returns what was done."""
    settings = integration.settings
    analysis = (call.analysis if call else None) or {}
    answered = kind == "call_result"
    outcome = "unreachable" if not answered else analysis.get("outcome", "")
    label = OUTCOME_LABEL.get(outcome, outcome or "call")
    done: list[str] = progress.setdefault("done", [])  # what earlier attempts of this job already did

    cid = progress.get("contact") or contact_id(integration, lead)
    if not cid:
        if lead.external_id.startswith("hubspot:"):
            return "Skipped: this lead came from a different HubSpot account."
        if lead.external_id or lead.source in ("crm", "sheets"):
            return "Skipped: this lead isn't from HubSpot."
        if not settings.get("add_other_leads", True):
            return "Skipped: this lead isn't from HubSpot (adding other callers is turned off)."
        cid = await find_contact(db, integration, lead)
        if not cid:
            if not answered:
                return "Skipped: not in HubSpot, and never answered."
            cid = await create_contact(db, integration, lead)
            done.append("contact added to HubSpot")
        lead.external_id = external_id(integration, cid)
        db.add(lead)
        db.commit()
    progress["contact"] = cid

    # 1. Contact properties: Lead status, mapped details, VoicePilot's fields.
    if not progress.get("props"):
        props: dict[str, str] = {}
        status = (settings.get("status_map") or {}).get(outcome)
        if status:
            props["hs_lead_status"] = status
        captured = analysis.get("fields") or {}
        types = settings.get("field_types") or {}
        mapped = 0
        for capture, prop in (settings.get("field_map") or {}).items():
            value = str(captured.get(capture) or "").strip()
            if not value or not prop:
                continue
            if types.get(prop) == "number":
                value = _number(value) or ""
                if not value:
                    continue
            props[prop] = value[:1000]
            mapped += 1
        vp_problem = ""
        if settings.get("voicepilot_fields", True) and not settings.get("props_ready"):
            try:
                await ensure_properties(db, integration)
                settings = integration.settings
            except HubSpotError as e:
                vp_problem = str(e)
        if settings.get("voicepilot_fields", True) and settings.get("props_ready"):
            called = aware(lead.last_called_at) or (aware(call.started_at) if call else None) or now()
            props.update({"voicepilot_last_called": str(int(called.timestamp() * 1000)), "voicepilot_call_attempts": str(lead.attempts)})
            if outcome:
                props["voicepilot_last_outcome"] = outcome
            if answered:
                props["voicepilot_last_summary"] = analysis.get("summary", "")[:2000]
                props["voicepilot_callback_time"] = analysis.get("callback_time", "")[:250]
            if (lead.fields or {}).get("appointment"):
                props["voicepilot_appointment"] = str(lead.fields["appointment"])[:250]
        if props:
            path = f"/crm/objects/{V}/contacts/{cid}"
            try:
                await _api(db, integration, "PATCH", path, "contact update", json={"properties": props})
            except HubSpotError as e:
                if e.status == 404:
                    raise ContactGone("The contact was deleted in HubSpot.") from e
                if e.status != 400 or "voicepilot_" not in str(e):
                    raise
                # VoicePilot's fields were deleted in HubSpot: add them back, or update without them.
                try:
                    await ensure_properties(db, integration)
                except HubSpotError as again:
                    vp_problem = str(again)
                    props = {k: v for k, v in props.items() if not k.startswith(f"{GROUP}_")}
                if props:
                    await _api(db, integration, "PATCH", path, "contact update", json={"properties": props})
            if status:
                done.append(f"Lead status → {STATUS_LABEL.get(status, status)}")
            if mapped:
                done.append(f"{mapped} field{'s' if mapped > 1 else ''} updated")
        if vp_problem:
            done.append("VoicePilot fields not saved (HubSpot didn't allow adding them)")
        progress["props"] = True

    # 2. The call on the contact's timeline.
    if settings.get("log_calls", True) and not progress.get("call"):
        ours, theirs = _our_number(db, call), lead.phone
        inbound = call is not None and call.direction == "inbound"
        call_props = {
            "hs_timestamp": _iso(aware(call.started_at) if call else now()),
            "hs_call_title": f"VoicePilot call: {label}" if answered else "VoicePilot call: no answer",
            "hs_call_body": _html(_call_lines(lead, call, analysis, outcome, answered)),
            "hs_call_direction": "INBOUND" if inbound else "OUTBOUND",
            "hs_call_status": "COMPLETED" if answered else "NO_ANSWER",
            "hs_call_disposition": DISPOSITION["wrong_number" if outcome == "wrong_number" else "connected" if answered else "no_answer"],
            "hs_call_duration": str(int((call.duration_secs if call else 0) * 1000)),
            "hs_call_from_number": theirs if inbound else ours,
            "hs_call_to_number": ours if inbound else theirs,
        }
        created = await _api(db, integration, "POST", f"/crm/objects/{V}/calls", "call logging", json={"properties": {k: v for k, v in call_props.items() if v}, "associations": _association(cid, CALL_TO_CONTACT)})
        progress["call"] = str(created.get("id") or "done")
        done.append("call logged")

    brief: dict | None = None

    # 3. A follow-up task for the contact's owner.
    if answered and outcome in (settings.get("task_outcomes") or []) and not progress.get("task"):
        brief = brief or await _contact_brief(db, integration, cid)
        name = display_name(lead)
        subject = {"callback": f"Call back {name}", "interested": f"Follow up with {name}: interested"}.get(outcome, f"Follow up with {name} ({label.lower()})")
        lines = [analysis.get("summary", ""), f"Asked to be called back: {analysis['callback_time']}" if analysis.get("callback_time") else "", f"Phone: {lead.phone}"]
        task = {
            "hs_timestamp": _iso(_next_work_morning()),
            "hs_task_subject": subject[:250],
            "hs_task_body": _html(lines),
            "hs_task_status": "NOT_STARTED",
            "hs_task_priority": "HIGH" if outcome in ("interested", "callback") else "MEDIUM",
            "hs_task_type": "CALL",
        }
        if brief["owner"]:
            task["hubspot_owner_id"] = brief["owner"]
        created = await _api(db, integration, "POST", f"/crm/objects/{V}/tasks", "task", json={"properties": task, "associations": _association(cid, TASK_TO_CONTACT)})
        progress["task"] = str(created.get("id") or "done")
        done.append("follow-up task created")

    # 4. A deal for an interested contact that has none yet.
    if answered and outcome == "interested" and settings.get("create_deal") and settings.get("pipeline") and settings.get("deal_stage") and not progress.get("deal"):
        brief = brief or await _contact_brief(db, integration, cid)
        if brief["deals"]:
            progress["deal"] = "exists"
            done.append("deal not added (the contact already has one)")
        else:
            name = display_name(lead)
            deal = {
                "dealname": (f"{name} – {brief['company']}" if brief["company"] else name)[:250],
                "pipeline": settings["pipeline"],
                "dealstage": settings["deal_stage"],
                "description": analysis.get("summary", "")[:2000],
            }
            if brief["owner"]:
                deal["hubspot_owner_id"] = brief["owner"]
            created = await _api(db, integration, "POST", f"/crm/objects/{V}/0-3", "deal", json={"properties": {k: v for k, v in deal.items() if v}, "associations": _association(cid, DEAL_TO_CONTACT)})
            progress["deal"] = str(created.get("id") or "done")
            done.append("deal created")

    if not done:
        return "Nothing to update (no mapping for this outcome)."
    text = ", ".join(done)
    return text[0].upper() + text[1:]
