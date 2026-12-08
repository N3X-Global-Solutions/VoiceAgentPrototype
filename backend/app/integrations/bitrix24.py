"""Bitrix24 CRM through the client's own inbound webhook: no app, no sign-in.

Connecting: the client creates an inbound webhook in their Bitrix24 (Developer resources → Other →
Inbound webhook) with the permissions CRM (required), Telephony (to log calls) and Users (optional),
and pastes its URL, https://<portal>/rest/<user id>/<secret>/. check_webhook() tries it before it is
saved. The URL is a password: it is stored encrypted and never sent back to the browser. When the
client deletes the webhook or changes its permissions, Bitrix24 refuses it and the card asks for a
new one.

Import (every SYNC_INTERVAL_SECS, "Sync now", and ~20 s after a Bitrix24 outbound-webhook event):
- Leads: leads created after connecting whose status is one of `new_statuses` (default: the first
  status, usually "Unprocessed") arrive as "new", so campaigns call them. Leads already in Bitrix24
  come in as "existing" (not called), except those created in the last `recent_days` days.
- Deals in one pipeline (`category_id`): the same, by deal stage (`new_stages`). The phone number is
  the deal's contact's (or else its company's).
- Records are matched by Bitrix24 id, then by phone. Known leads get their details updated, but an
  import never changes their status in VoicePilot. Records without a phone number are skipped.
- `extra_fields`: more fields copied onto the lead as {{variables}} (custom UF_CRM_BUDGET -> {{budget}}).

Write back (after each answered call's analysis, or when a campaign gives up on a lead). Each step
runs once, even if the job is retried (the job's `progress`):
- the lead's status (`status_map`) or the deal's stage (`stage_map`) from the outcome, and captured
  details into the fields the client mapped (`field_map`);
- a timeline comment with the outcome, summary and details (`add_comment`);
- the call in Bitrix24's call log, attached to the record, with its duration and result, and the
  transcript (`log_calls`, `attach_transcript`; needs the Telephony permission);
- a follow-up to-do for the record's responsible person, for the outcomes in `task_outcomes`;
- a deal for an interested lead that has none yet (`create_deal`, `deal_category`, `deal_stage`).
Leads that aren't from Bitrix24 (inbound callers, leads added here) are found in Bitrix24 by phone
(leads, then contacts), or added as new leads if they answered (`add_other_leads`).

A lead's external_id is "bitrix24:<portal>:<L|D|C>:<id>" (lead, deal or contact). Ids belong to one
portal, so a lead from another portal is never written to the one connected now.
"""

import asyncio
import hmac
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx
from loguru import logger
from sqlmodel import Session, select

from app.core import crypto, netguard
from app.core.db import CallSession, Integration, Lead, PhoneLine
from app.integrations.google import IST
from app.integrations.oauth import ReconnectNeeded
from app.outreach.leads import aware, display_name, field_key, normalize_phone, now

WEBHOOK_URL = re.compile(r"^https://([a-z0-9.-]+\.[a-z]{2,})(?::\d{2,5})?/rest/(\d+)/([A-Za-z0-9_]+)/?$", re.IGNORECASE)
PAGE = 50  # Bitrix24 list methods return 50 records a page
MAX_PAGES = 40  # 2,000 changed records per sync
OVERLAP = timedelta(minutes=2)
EVENT_DELAY_SECS = 20
MAX_EXTRA_FIELDS = 20
REQUIRED_SCOPES = ["crm"]
OPTIONAL_SCOPES = ["telephony", "user"]

LEAD_SELECT = ["ID", "TITLE", "NAME", "LAST_NAME", "PHONE", "EMAIL", "STATUS_ID", "DATE_CREATE", "DATE_MODIFY", "COMPANY_TITLE", "POST", "SOURCE_ID", "OPPORTUNITY", "CURRENCY_ID", "ADDRESS_CITY", "ASSIGNED_BY_ID"]
DEAL_SELECT = ["ID", "TITLE", "STAGE_ID", "CATEGORY_ID", "CONTACT_ID", "COMPANY_ID", "DATE_CREATE", "DATE_MODIFY", "OPPORTUNITY", "CURRENCY_ID", "SOURCE_ID", "ASSIGNED_BY_ID"]
DETAILS = {"TITLE": "crm_title", "COMPANY_TITLE": "company", "POST": "job_title", "SOURCE_ID": "lead_source", "OPPORTUNITY": "amount", "CURRENCY_ID": "currency", "ADDRESS_CITY": "city"}
PLAIN_TYPES = ("string", "double", "integer", "url")  # fields captured details can be written into
OWNER_TYPE = {"L": 1, "D": 2, "C": 3}  # Bitrix24 CRM entity type ids
ENTITY_NAME = {"L": "lead", "D": "deal", "C": "contact"}

OUTCOME_LABEL = {
    "interested": "Interested",
    "callback": "Call back",
    "not_interested": "Not interested",
    "no_decision": "No decision",
    "wrong_number": "Wrong number",
    "do_not_call": "Do not call",
    "unreachable": "No answer",
}
DEFAULT_TASK_OUTCOMES = ["interested", "callback"]
# Bitrix24's standard lead statuses; only those that exist in the client's portal are used.
DEFAULT_STATUS_MAP = {"interested": "IN_PROCESS", "callback": "IN_PROCESS", "not_interested": "JUNK", "wrong_number": "JUNK", "do_not_call": "JUNK"}


class BitrixError(Exception):
    def __init__(self, message: str, code: str = "", status: int = 0):
        super().__init__(message)
        self.code = code
        self.status = status


class RecordGone(LookupError):
    """The Bitrix24 record was deleted: retrying won't help."""


# ---------------------------------------------------------------- the webhook


def parse_webhook(url: str) -> tuple[str, str, str]:
    """(portal domain, user id, base URL ending in /) from a pasted inbound webhook URL. Pasted
    method names (…/crm.lead.list.json) are trimmed off."""
    text = url.strip()
    text = re.sub(r"/[a-z]+(\.[a-z_]+)+(\.json|\.xml)?/?(\?.*)?$", "/", text, flags=re.IGNORECASE)
    match = WEBHOOK_URL.match(text)
    if not match:
        raise BitrixError("That isn't an inbound webhook URL. In Bitrix24 open Developer resources → Other → Inbound webhook, and copy the whole “Webhook to call REST API” address (https://your-portal.bitrix24.com/rest/1/abc123…/).")
    domain, user_id = match.group(1).lower(), match.group(2)
    parts = urlsplit(text)
    return domain, user_id, f"https://{parts.netloc.lower()}{parts.path.rstrip('/')}/"


def _webhook(integration: Integration) -> str:
    base = crypto.decrypt(integration.secrets).get("webhook", "")
    if not base:
        raise ReconnectNeeded("Bitrix24 isn't connected. Paste the inbound webhook URL again.")
    return base


def _error(status: int, body: dict, what: str) -> Exception:
    code = str(body.get("error") or status)
    detail = str(body.get("error_description") or "")[:300]
    upper = code.upper()
    if upper == "INSUFFICIENT_SCOPE":  # Bitrix24 sends this with a 401 too
        return BitrixError(f"The Bitrix24 webhook doesn't have the permission needed for {what}. Edit the webhook in Bitrix24, tick the permission, and save.", code, status)
    if status == 401 or upper in ("NO_AUTH_FOUND", "INVALID_CREDENTIALS", "INVALID_TOKEN", "EXPIRED_TOKEN", "PORTAL_DELETED", "ERROR_BITRIX24_PORTAL_DELETED", "WRONG_AUTH_TYPE"):
        return ReconnectNeeded("Bitrix24 stopped accepting the webhook (it was deleted, or its permissions changed). Paste a new inbound webhook URL.")
    if upper in ("ACCESS_DENIED", "ERROR_ACCESS_DENIED"):
        return BitrixError(f"Bitrix24 refused {what}: {detail or 'access denied'}. The webhook's user may not have access, or your Bitrix24 plan may not include REST webhooks.", code, status)
    if upper in ("ERROR_METHOD_NOT_FOUND", "METHOD_NOT_FOUND"):
        return BitrixError(f"Your Bitrix24 doesn't support {what}.", code, status)
    if "NOT FOUND" in detail.upper() or upper == "NOT_FOUND":
        return RecordGone(f"The record was deleted in Bitrix24 ({what}).")
    return BitrixError(f"Bitrix24 {what} failed: {detail or code}", code, status)


async def call(base: str, method: str, params: dict | None = None, what: str = "") -> dict:
    """One Bitrix24 REST call through the webhook. Returns the whole response ({result, next,
    total}); waits and retries when Bitrix24 says we're going too fast (about 2 calls a second)."""
    what = what or method
    for attempt in range(4):
        async with httpx.AsyncClient(timeout=30) as http:
            resp = await http.post(f"{base}{method}.json", json=params or {})
        try:
            body = resp.json() if resp.content else {}
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        limited = resp.status_code == 503 or str(body.get("error", "")).upper() in ("QUERY_LIMIT_EXCEEDED", "OPERATION_TIME_LIMIT")
        if limited and attempt < 3:
            await asyncio.sleep(1.0 + attempt)
            continue
        if limited:
            raise BitrixError("Bitrix24 asked VoicePilot to slow down. Trying again shortly.", "QUERY_LIMIT_EXCEEDED", 503)
        if resp.status_code >= 500:
            raise BitrixError(f"Bitrix24 is having trouble ({resp.status_code}). Trying again shortly.", "", resp.status_code)
        if resp.status_code >= 300 or "error" in body:
            raise _error(resp.status_code, body, what)
        if resp.status_code == 200 and not body:
            raise BitrixError(f"Bitrix24 sent an empty answer to {what}. Check the webhook URL.")
        return body
    raise BitrixError("Bitrix24 didn't answer.")


async def _api(integration: Integration, method: str, params: dict | None = None, what: str = ""):
    return (await call(_webhook(integration), method, params, what)).get("result")


async def _list(integration: Integration, method: str, params: dict, what: str, max_pages: int = MAX_PAGES) -> tuple[list[dict], bool]:
    """All pages of a list method (up to max_pages). Returns (records, capped)."""
    base = _webhook(integration)
    items: list[dict] = []
    start = 0
    for page in range(max_pages):
        body = await call(base, method, {**params, "start": start}, what)
        result = body.get("result") or []
        items += result if isinstance(result, list) else []
        nxt = body.get("next")
        if nxt is None or not result:
            return items, False
        start = int(nxt)
        if page < max_pages - 1:
            await asyncio.sleep(0.4)
    return items, True


async def check_webhook(url: str) -> dict:
    """Try a pasted webhook URL. Returns {settings, account, base}; raises BitrixError saying
    what's wrong (not a webhook, not accepted, missing CRM permission)."""
    domain, user_id, base = parse_webhook(url)
    try:
        await netguard.check_public_url(base)
    except netguard.UnsafeUrl as e:
        raise BitrixError(f"VoicePilot can't reach that address: {e}") from e
    try:
        scopes = (await call(base, "scope", what="checking the webhook")).get("result") or []
    except ReconnectNeeded as e:
        raise BitrixError("Bitrix24 didn't accept this webhook. Copy its URL again (the whole address, including the code after /rest/<number>/), or create a new inbound webhook.") from e
    except httpx.HTTPError as e:
        raise BitrixError(f"Couldn't reach {domain}. Check the address and try again.") from e
    if not isinstance(scopes, list):
        scopes = []
    missing = [s for s in REQUIRED_SCOPES if s not in scopes]
    if missing:
        raise BitrixError("This webhook doesn't have the CRM permission. Edit it in Bitrix24, tick “CRM (crm)”, save, and paste the URL again.")
    user: dict = {}
    try:
        user = (await call(base, "profile", what="reading the webhook's user")).get("result") or {}
    except BitrixError as e:
        logger.info(f"Bitrix24 profile lookup failed: {e}")
    name = " ".join(x for x in (user.get("NAME"), user.get("LAST_NAME")) if x).strip()
    settings = {
        "portal": domain,
        "user_id": user_id,
        "user_name": name,
        "scopes": sorted(scopes),
        "missing_scopes": [s for s in OPTIONAL_SCOPES if s not in scopes],
        "is_admin": bool(user.get("ADMIN")),
    }
    return {"settings": settings, "account": domain, "base": base}


# ---------------------------------------------------------------- ids and links


def external_id(integration: Integration, kind: str, record_id: str) -> str:
    return f"bitrix24:{integration.settings.get('portal', '')}:{kind}:{record_id}"


def record_of(integration: Integration, lead: Lead) -> tuple[str, str] | None:
    """(kind, id) of the lead's record in the connected portal, or None."""
    if not lead.external_id.startswith("bitrix24:"):
        return None
    parts = lead.external_id.split(":")
    if len(parts) != 4 or parts[1] != integration.settings.get("portal") or parts[2] not in OWNER_TYPE:
        return None
    return parts[2], parts[3]


def record_url(integration: Integration | None, lead: Lead) -> str:
    """The record's page in Bitrix24, or ""."""
    if integration is None:
        return ""
    found = record_of(integration, lead)
    if not found:
        return ""
    return f"https://{integration.settings['portal']}/crm/{ENTITY_NAME[found[0]]}/details/{found[1]}/"


# ---------------------------------------------------------------- settings screen


async def statuses(integration: Integration, entity_id: str) -> list[dict]:
    rows = await _api(integration, "crm.status.list", {"order": {"SORT": "ASC"}, "filter": {"ENTITY_ID": entity_id}}, "reading statuses") or []
    return [{"value": r["STATUS_ID"], "label": r.get("NAME") or r["STATUS_ID"], "semantics": ((r.get("EXTRA") or {}).get("SEMANTICS") or "")} for r in rows if r.get("STATUS_ID")]


def stage_entity(category_id: str) -> str:
    return "DEAL_STAGE" if str(category_id or "0") == "0" else f"DEAL_STAGE_{category_id}"


async def pipelines(integration: Integration) -> list[dict]:
    """Deal pipelines with their stages."""
    cats: list[dict] = []
    try:
        result = await _api(integration, "crm.category.list", {"entityTypeId": 2}, "reading deal pipelines") or {}
        cats = [{"id": str(c["id"]), "name": c.get("name") or "Pipeline"} for c in result.get("categories") or []]
    except BitrixError:
        result = await _api(integration, "crm.dealcategory.list", {}, "reading deal pipelines") or []
        cats = [{"id": "0", "name": "General"}] + [{"id": str(c["ID"]), "name": c.get("NAME") or "Pipeline"} for c in result]
    if not any(c["id"] == "0" for c in cats):
        cats.insert(0, {"id": "0", "name": "General"})
    for c in cats:
        c["stages"] = await statuses(integration, stage_entity(c["id"]))
    return cats


def _field_label(name: str, f: dict) -> str:
    return str(f.get("formLabel") or f.get("listLabel") or f.get("title") or name)


async def fields(integration: Integration, entity: str) -> list[dict]:
    raw = await _api(integration, f"crm.{entity}.fields", {}, "reading fields") or {}
    out = []
    for name, f in raw.items():
        if not isinstance(f, dict):
            continue
        out.append({"name": name, "label": _field_label(name, f), "type": f.get("type", ""), "writable": not f.get("isReadOnly") and not f.get("isMultiple") and f.get("type") in PLAIN_TYPES, "multiple": bool(f.get("isMultiple"))})
    return sorted(out, key=lambda x: (not x["name"].startswith("UF_"), x["label"].lower()))


async def users(integration: Integration) -> list[dict]:
    rows, _ = await _list(integration, "user.get", {"FILTER": {"ACTIVE": True}}, "reading users", max_pages=10)
    return sorted(({"id": str(u["ID"]), "name": " ".join(x for x in (u.get("NAME"), u.get("LAST_NAME")) if x) or u.get("EMAIL") or str(u["ID"])} for u in rows), key=lambda u: u["name"].lower())


async def options(integration: Integration) -> dict:
    """What the Bitrix24 settings screen offers. Lookups Bitrix24 refuses (users without the Users
    permission) are listed in `problems` instead of failing the whole screen."""
    problems: list[str] = []
    out = {
        "lead_statuses": await statuses(integration, "STATUS"),
        "pipelines": await pipelines(integration),
        "lead_fields": await fields(integration, "lead"),
        "deal_fields": await fields(integration, "deal"),
        "users": [],
        "portal": integration.settings.get("portal", ""),
        "scopes": integration.settings.get("scopes", []),
    }
    if "user" in out["scopes"]:
        try:
            out["users"] = await users(integration)
        except BitrixError as e:
            logger.info(f"Bitrix24 users lookup failed: {e}")
            problems.append("users")
    out["problems"] = problems
    return out


def default_settings(lead_statuses: list[dict], pipelines_: list[dict]) -> dict:
    values = {s["value"] for s in lead_statuses}
    first = [lead_statuses[0]["value"]] if lead_statuses else ["NEW"]
    general = next((p for p in pipelines_ if p["id"] == "0"), pipelines_[0] if pipelines_ else {"stages": []})
    return {
        "source": "leads",
        "category_id": "0",
        "new_statuses": ["NEW"] if "NEW" in values else first,
        "new_stages": [general["stages"][0]["value"]] if general["stages"] else [],
        "recent_days": 0,
        "extra_fields": [],
        "status_map": {k: v for k, v in DEFAULT_STATUS_MAP.items() if v in values},
        "stage_map": {},
        "field_map": {},
        "add_comment": True,
        "log_calls": True,
        "attach_transcript": True,
        "task_outcomes": list(DEFAULT_TASK_OUTCOMES),
        "task_responsible": "",
        "create_deal": False,
        "deal_category": "0",
        "deal_stage": "",
        "add_other_leads": True,
    }


# ---------------------------------------------------------------- import


def _dt(value) -> datetime | None:
    if not value:
        return None
    try:
        return aware(datetime.fromisoformat(str(value)))
    except ValueError:
        return None


def _iso(when: datetime) -> str:
    return aware(when).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _phone(record: dict) -> str | None:
    """The best phone number on a record (mobile first)."""
    items = [p for p in record.get("PHONE") or [] if isinstance(p, dict) and p.get("VALUE")]
    items.sort(key=lambda p: 0 if p.get("VALUE_TYPE") == "MOBILE" else 1)
    for p in items:
        phone = normalize_phone(str(p["VALUE"]))
        if phone:
            return phone
    return None


def _email(record: dict) -> str:
    items = [e for e in record.get("EMAIL") or [] if isinstance(e, dict) and e.get("VALUE")]
    return str(items[0]["VALUE"]).strip()[:200] if items else ""


def _details(settings: dict, record: dict, status_label: str) -> dict:
    out = {key: str(record[f]).strip()[:500] for f, key in DETAILS.items() if record.get(f) not in (None, "", "0.00")}
    for name in settings.get("extra_fields") or []:
        value = record.get(name)
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value if v not in (None, ""))
        if value not in (None, "", False):
            out[field_key(name.removeprefix("UF_CRM_"))] = str(value).strip()[:500]  # UF_CRM_BUDGET -> {{budget}}
    if status_label:
        out["crm_status"] = status_label
    return {k: v for k, v in out.items() if v}


def _store(db: Session, integration: Integration, items: list[dict], cursor: datetime | None) -> dict:
    """Add or update a lead per imported record. items: {kind, id, phone, first, last, email, details,
    new, modified}. Known records not changed since `cursor` were handled by the previous sync."""
    prefix = f"bitrix24:{integration.settings.get('portal', '')}:"
    leads = db.exec(select(Lead).where(Lead.client_id == integration.client_id)).all()
    known = {x.external_id: x for x in leads if x.external_id.startswith(prefix)}
    by_phone = {x.phone: x for x in leads}
    result = {"fetched": len(items), "added": 0, "new": 0, "updated": 0, "no_phone": 0}
    stamp = now()
    for it in items:
        external = f"{prefix}{it['kind']}:{it['id']}"
        phone = it["phone"]
        lead = known.get(external) or (by_phone.get(phone) if phone else None)
        if lead is not None and cursor and it["modified"] and it["modified"] <= cursor:
            continue
        if lead is not None:
            lead.first_name = it["first"] or lead.first_name
            lead.last_name = it["last"] or lead.last_name
            lead.email = it["email"] or lead.email
            lead.fields = {**(lead.fields or {}), **it["details"]}
            if not lead.external_id or (lead.external_id.startswith("bitrix24:") and not lead.external_id.startswith(prefix)):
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
        lead = Lead(
            client_id=integration.client_id,
            phone=phone,
            first_name=it["first"],
            last_name=it["last"],
            email=it["email"],
            source="crm",
            external_id=external,
            fields=it["details"],
            status="new" if it["new"] else "existing",
        )
        db.add(lead)
        by_phone[phone] = lead
        known[external] = lead
        result["added"] += 1
        result["new"] += int(it["new"])
    return result


async def import_records(db: Session, integration: Integration) -> dict:
    """Fetch leads (or one pipeline's deals) changed since the last sync and add/update them."""
    settings = integration.settings or {}
    if not settings.get("portal"):
        raise ReconnectNeeded("Bitrix24 isn't connected. Paste the inbound webhook URL again.")
    source = settings.get("source", "leads")
    head, _, mark = integration.sync_cursor.partition("|")
    scope = "leads" if source == "leads" else f"deals:{settings.get('category_id', '0')}"
    cursor = _dt(mark) if head == scope else None
    since = cursor - OVERLAP if cursor else None
    threshold = aware(integration.created_at) - timedelta(days=int(settings.get("recent_days", 0)), minutes=5)
    extra = [f for f in settings.get("extra_fields") or []][:MAX_EXTRA_FIELDS]
    flt: dict = {">=DATE_MODIFY": _iso(since)} if since else {}
    order = {"DATE_MODIFY": "ASC", "ID": "ASC"}
    items: list[dict] = []

    if source == "leads":
        labels = {s["value"]: s["label"] for s in await statuses(integration, "STATUS")}
        new_statuses = set(settings.get("new_statuses") or ["NEW"])
        records, capped = await _list(integration, "crm.lead.list", {"order": order, "filter": flt, "select": list(dict.fromkeys(LEAD_SELECT + extra))}, "lead import")
        for r in records:
            created = _dt(r.get("DATE_CREATE")) or now()
            items.append(
                {
                    "kind": "L",
                    "id": str(r["ID"]),
                    "phone": _phone(r),
                    "first": (r.get("NAME") or "").strip()[:80],
                    "last": (r.get("LAST_NAME") or "").strip()[:80],
                    "email": _email(r),
                    "details": _details(settings, r, labels.get(r.get("STATUS_ID") or "", "")),
                    "new": (r.get("STATUS_ID") or "") in new_statuses and created >= threshold,
                    "modified": _dt(r.get("DATE_MODIFY")),
                }
            )
    else:
        category = str(settings.get("category_id", "0"))
        labels = {s["value"]: s["label"] for s in await statuses(integration, stage_entity(category))}
        new_stages = set(settings.get("new_stages") or [])
        records, capped = await _list(integration, "crm.deal.list", {"order": order, "filter": {**flt, "CATEGORY_ID": category}, "select": list(dict.fromkeys(DEAL_SELECT + extra))}, "deal import")
        people = await _people(integration, "contact", {str(r["CONTACT_ID"]) for r in records if r.get("CONTACT_ID")})
        companies = await _people(integration, "company", {str(r["COMPANY_ID"]) for r in records if r.get("COMPANY_ID") and not people.get(str(r.get("CONTACT_ID") or ""))})
        for r in records:
            person = people.get(str(r.get("CONTACT_ID") or "")) or {}
            company = companies.get(str(r.get("COMPANY_ID") or "")) or {}
            created = _dt(r.get("DATE_CREATE")) or now()
            details = _details(settings, r, labels.get(r.get("STAGE_ID") or "", ""))
            if company.get("TITLE"):
                details.setdefault("company", str(company["TITLE"])[:500])
            items.append(
                {
                    "kind": "D",
                    "id": str(r["ID"]),
                    "phone": _phone(person) or _phone(company),
                    "first": (person.get("NAME") or "").strip()[:80],
                    "last": (person.get("LAST_NAME") or "").strip()[:80],
                    "email": _email(person) or _email(company),
                    "details": details,
                    "new": (r.get("STAGE_ID") or "") in new_stages and created >= threshold,
                    "modified": _dt(r.get("DATE_MODIFY")),
                }
            )

    result = _store(db, integration, items, cursor)
    newest = max([d for d in (it["modified"] for it in items) if d] + ([cursor] if cursor else []), default=None)
    if capped and cursor and newest and newest <= cursor:
        newest = cursor + OVERLAP + timedelta(seconds=1)  # a bulk change bigger than one sync: step past it
        logger.warning(f"Bitrix24 import for client {integration.client_id}: too many changes at one time; skipping ahead")
    integration.sync_cursor = f"{scope}|{_iso(newest)}" if newest else f"{scope}|"
    db.add(integration)
    db.commit()
    return result


async def _people(integration: Integration, entity: str, ids: set[str]) -> dict[str, dict]:
    """Contacts or companies by id (phone, email, name), 50 at a time."""
    out: dict[str, dict] = {}
    wanted = sorted(i for i in ids if i and i != "0")
    select_ = ["ID", "NAME", "LAST_NAME", "PHONE", "EMAIL"] if entity == "contact" else ["ID", "TITLE", "PHONE", "EMAIL"]
    for i in range(0, len(wanted), PAGE):
        rows = await _api(integration, f"crm.{entity}.list", {"filter": {"@ID": wanted[i : i + PAGE]}, "select": select_}, f"{entity} lookup") or []
        out.update({str(r["ID"]): r for r in rows})
    return out


# ---------------------------------------------------------------- instant import (Bitrix24 outbound webhook)


def event_url(integration: Integration) -> str:
    from app.core import config

    base = config.OAUTH_REDIRECT_BASE or config.PUBLIC_BASE_URL
    return f"{base}/api/integrations/bitrix24/event/{integration.id}" if base else ""


def valid_event(integration: Integration, token: str) -> bool:
    saved = crypto.decrypt(integration.secrets).get("event_token", "")
    return bool(saved and token and hmac.compare_digest(saved, token))


def sync_soon(db: Session, integration: Integration) -> None:
    """Bitrix24 said a lead or deal changed: import in about 20 s instead of at the next check."""
    target = now() + timedelta(seconds=EVENT_DELAY_SECS)
    pending = _dt(integration.settings.get("sync_soon_at"))
    last = aware(integration.last_sync_at)
    if pending and (last is None or pending > last) and pending <= target:
        return
    integration.settings = {**integration.settings, "sync_soon_at": _iso(target)}
    db.add(integration)


def sync_due(integration: Integration, stamp: datetime) -> bool:
    if integration.provider != "bitrix24":
        return False
    pending = _dt((integration.settings or {}).get("sync_soon_at"))
    last = aware(integration.last_sync_at)
    return bool(pending and pending <= stamp and (last is None or pending > last))


# ---------------------------------------------------------------- write back


def _phone_variants(phone: str) -> list[str]:
    digits = phone.lstrip("+")
    out = {phone, digits}
    if phone.startswith("+91") and len(digits) == 12:
        local = digits[2:]
        out |= {local, f"0{local}", f"+91 {local}", f"+91 {local[:5]} {local[5:]}", f"{local[:5]} {local[5:]}"}
    return sorted(out)


async def find_record(integration: Integration, lead: Lead) -> tuple[str, str] | None:
    """A lead (then a contact) in Bitrix24 with this caller's phone number or email."""
    for kind, entity in (("L", "LEAD"), ("C", "CONTACT")):
        for comm, values in (("PHONE", _phone_variants(lead.phone)), ("EMAIL", [lead.email.strip()] if lead.email.strip() else [])):
            if not values:
                continue
            found = await _api(integration, "crm.duplicate.findbycomm", {"type": comm, "values": values[:20], "entity_type": entity}, "looking up the caller") or {}
            ids = found.get(entity) if isinstance(found, dict) else None
            if ids:
                return kind, str(max(int(i) for i in ids))  # the newest
    return None


async def create_lead(integration: Integration, lead: Lead) -> str:
    name = display_name(lead)
    fields = {
        "TITLE": f"VoicePilot call: {name}"[:250],
        "NAME": lead.first_name,
        "LAST_NAME": lead.last_name,
        "PHONE": [{"VALUE": lead.phone, "VALUE_TYPE": "MOBILE"}],
        "SOURCE_ID": "CALL",
        "SOURCE_DESCRIPTION": "VoicePilot AI phone call",
    }
    if lead.email.strip():
        fields["EMAIL"] = [{"VALUE": lead.email.strip(), "VALUE_TYPE": "WORK"}]
    return str(await _api(integration, "crm.lead.add", {"fields": {k: v for k, v in fields.items() if v}, "params": {"REGISTER_SONET_EVENT": "Y"}}, "adding the lead"))


def _number(value: str) -> str | None:
    match = re.search(r"-?\d[\d,]*(\.\d+)?", value)
    return match.group(0).replace(",", "") if match else None


def _our_number(db: Session, call: CallSession | None) -> str:
    if call is None or not call.line_id:
        return ""
    line = db.get(PhoneLine, call.line_id)
    return line.number if line else ""


def _next_work_morning() -> datetime:
    day = datetime.now(IST).date() + timedelta(days=1)
    if day.weekday() == 6:
        day += timedelta(days=1)
    return datetime(day.year, day.month, day.day, 10, 0, tzinfo=IST)


def _summary_lines(lead: Lead, call: CallSession | None, analysis: dict, outcome: str, answered: bool) -> list[str]:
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
    return [x for x in lines if x]


def _bb(text: str) -> str:
    """Plain text for a Bitrix24 comment (its BB-code tags can't be injected)."""
    return text.replace("[", "(").replace("]", ")")


async def _record(integration: Integration, kind: str, rid: str) -> dict:
    method = {"L": "crm.lead.get", "D": "crm.deal.get", "C": "crm.contact.get"}[kind]
    try:
        return await _api(integration, method, {"id": rid}, f"reading the {ENTITY_NAME[kind]}") or {}
    except RecordGone as e:
        raise RecordGone(f"The {ENTITY_NAME[kind]} was deleted in Bitrix24.") from e


def _transcript(call: CallSession) -> list[dict]:
    out = []
    t = 0
    for turn in call.transcript or []:
        role, text = turn.get("role"), str(turn.get("text", "")).strip()
        if role in ("user", "agent") and text:
            length = max(2, len(text) // 15)
            out.append({"SIDE": "Client" if role == "user" else "User", "START_TIME": t, "STOP_TIME": t + length, "MESSAGE": text[:2000]})
            t += length
    return out[:300]


async def write_back(db: Session, integration: Integration, lead: Lead, call: CallSession | None, kind: str, progress: dict) -> str:
    """Update Bitrix24 after a call. `progress` records finished steps (kept on the job), so a retry
    after a partial failure doesn't log the call or create the to-do twice. Returns what was done."""
    settings = integration.settings
    analysis = (call.analysis if call else None) or {}
    answered = kind == "call_result"
    outcome = "unreachable" if not answered else analysis.get("outcome", "")
    label = OUTCOME_LABEL.get(outcome, outcome or "call")
    done: list[str] = progress.setdefault("done", [])

    found = tuple(progress["record"].split(":", 1)) if progress.get("record") else record_of(integration, lead)
    if not found:
        if lead.external_id.startswith("bitrix24:"):
            return "Skipped: this lead came from a different Bitrix24 portal."
        if lead.external_id or lead.source in ("crm", "sheets"):
            return "Skipped: this lead isn't from Bitrix24."
        if not settings.get("add_other_leads", True):
            return "Skipped: this lead isn't from Bitrix24 (adding other callers is turned off)."
        found = await find_record(integration, lead)
        if not found:
            if not answered:
                return "Skipped: not in Bitrix24, and never answered."
            found = ("L", await create_lead(integration, lead))
            done.append("lead added to Bitrix24")
        lead.external_id = external_id(integration, found[0], found[1])
        db.add(lead)
        db.commit()
    rkind, rid = found
    progress["record"] = f"{rkind}:{rid}"
    record: dict | None = None

    # 1. Status or stage, and mapped details.
    if not progress.get("fields"):
        update: dict = {}
        if rkind == "L" and (status := (settings.get("status_map") or {}).get(outcome)):
            update["STATUS_ID"] = status
        if rkind == "D" and (stage := (settings.get("stage_map") or {}).get(outcome)):
            record = record or await _record(integration, rkind, rid)
            if str(record.get("CATEGORY_ID", "0")) == str(settings.get("category_id", "0")):
                update["STAGE_ID"] = stage  # stages belong to one pipeline
        mapped = 0
        if rkind != "C":
            types = settings.get("field_types") or {}
            captured = analysis.get("fields") or {}
            for capture, fname in ((settings.get("field_map") or {}).get(ENTITY_NAME[rkind], {}) or {}).items():
                value = str(captured.get(capture) or "").strip()
                if not value or not fname:
                    continue
                if types.get(fname) in ("double", "integer"):
                    value = _number(value) or ""
                    if types.get(fname) == "integer" and value:
                        value = str(int(float(value)))
                    if not value:
                        continue
                update[fname] = value[:2000]
                mapped += 1
        if update:
            method = {"L": "crm.lead.update", "D": "crm.deal.update"}[rkind]
            await _api(integration, method, {"id": rid, "fields": update, "params": {"REGISTER_SONET_EVENT": "Y"}}, f"updating the {ENTITY_NAME[rkind]}")
            if "STATUS_ID" in update:
                done.append(f"status → {update['STATUS_ID']}")
            if "STAGE_ID" in update:
                done.append(f"stage → {update['STAGE_ID']}")
            if mapped:
                done.append(f"{mapped} field{'s' if mapped > 1 else ''} updated")
        progress["fields"] = True

    # 2. A comment on the record's timeline.
    if settings.get("add_comment", True) and not progress.get("comment"):
        title = f"VoicePilot AI call: {label}" if answered else "VoicePilot AI call: no answer"
        text = _bb(title + "\n" + "\n".join(_summary_lines(lead, call, analysis, outcome, answered)))
        progress["comment"] = str(await _api(integration, "crm.timeline.comment.add", {"fields": {"ENTITY_ID": int(rid), "ENTITY_TYPE": ENTITY_NAME[rkind], "COMMENT": text[:6000]}}, "adding the timeline comment") or "done")
        done.append("comment added")

    # 3. The call in Bitrix24's call log (Telephony permission).
    can_log = "telephony" in (settings.get("scopes") or [])
    if settings.get("log_calls", True) and can_log and call is not None and not progress.get("call_done"):
        bind_kind, bind_id = rkind, rid
        if rkind == "D":  # calls attach to a lead, contact or company; a deal's go on its contact
            record = record or await _record(integration, rkind, rid)
            bind_kind, bind_id = ("C", str(record.get("CONTACT_ID"))) if record.get("CONTACT_ID") else ("", "")
        if not progress.get("call_id"):
            started = aware(call.started_at) or now()
            reg = {
                "USER_ID": int(settings.get("call_user_id") or settings.get("user_id") or 1),
                "PHONE_NUMBER": lead.phone,
                "CALL_START_DATE": started.astimezone(IST).isoformat(timespec="seconds"),
                "TYPE": 2 if call.direction == "inbound" else 1,
                "SHOW": 0,
                "CRM_CREATE": 0,
                "LINE_NUMBER": _our_number(db, call),
            }
            if bind_kind:
                reg.update(CRM_ENTITY_TYPE={"L": "LEAD", "C": "CONTACT"}[bind_kind], CRM_ENTITY_ID=int(bind_id))
            result = await _api(integration, "telephony.externalcall.register", {k: v for k, v in reg.items() if v not in ("", None)}, "logging the call")
            progress["call_id"] = str((result or {}).get("CALL_ID") or "")
        if progress.get("call_id"):
            code = "200" if answered else {"busy": "486", "failed": "603"}.get(call.status, "304")
            await _api(
                integration,
                "telephony.externalcall.finish",
                {"CALL_ID": progress["call_id"], "USER_ID": int(settings.get("call_user_id") or settings.get("user_id") or 1), "DURATION": int(call.duration_secs or 0), "STATUS_CODE": code, "ADD_TO_CHAT": 0},
                "logging the call",
            )
            if answered and settings.get("attach_transcript", True) and (messages := _transcript(call)):
                try:
                    await _api(integration, "telephony.externalCall.attachTranscription", {"CALL_ID": progress["call_id"], "MESSAGES": messages}, "attaching the transcript")
                except BitrixError as e:
                    logger.info(f"Bitrix24 transcript not attached: {e}")
            done.append("call logged")
        progress["call_done"] = True

    # 4. A follow-up to-do for the responsible person.
    if answered and outcome in (settings.get("task_outcomes") or []) and not progress.get("task"):
        record = record or await _record(integration, rkind, rid)
        name = display_name(lead)
        title = {"callback": f"Call back {name}", "interested": f"Follow up with {name}: interested"}.get(outcome, f"Follow up with {name} ({label.lower()})")
        lines = [analysis.get("summary", ""), f"Asked to be called back: {analysis['callback_time']}" if analysis.get("callback_time") else "", f"Phone: {lead.phone}"]
        todo = {
            "ownerTypeId": OWNER_TYPE[rkind],
            "ownerId": int(rid),
            "deadline": _next_work_morning().isoformat(timespec="seconds"),
            "title": _bb(title)[:250],
            "description": _bb("\n".join(x for x in lines if x))[:4000],
        }
        responsible = settings.get("task_responsible") or record.get("ASSIGNED_BY_ID")
        if responsible:
            todo["responsibleId"] = int(responsible)
        try:
            progress["task"] = str(await _api(integration, "crm.activity.todo.add", todo, "adding the follow-up") or "done")
            done.append("follow-up to-do added")
        except BitrixError as e:
            if e.code.upper() not in ("ERROR_METHOD_NOT_FOUND", "METHOD_NOT_FOUND"):
                raise
            progress["task"] = "unsupported"
            done.append("follow-up not added (this Bitrix24 is too old for to-dos)")

    # 5. A deal for an interested lead that has none yet.
    if answered and outcome == "interested" and rkind == "L" and settings.get("create_deal") and settings.get("deal_stage") and not progress.get("deal"):
        existing = await _api(integration, "crm.deal.list", {"filter": {"LEAD_ID": int(rid)}, "select": ["ID"]}, "checking for a deal") or []
        if existing:
            progress["deal"] = "exists"
            done.append("deal not added (the lead already has one)")
        else:
            record = record or await _record(integration, rkind, rid)
            deal = {
                "TITLE": (f"{display_name(lead)} – {record['COMPANY_TITLE']}" if record.get("COMPANY_TITLE") else display_name(lead))[:250],
                "CATEGORY_ID": int(settings.get("deal_category") or 0),
                "STAGE_ID": settings["deal_stage"],
                "LEAD_ID": int(rid),
                "ASSIGNED_BY_ID": record.get("ASSIGNED_BY_ID"),
                "COMMENTS": _bb(analysis.get("summary", ""))[:2000],
                "SOURCE_ID": record.get("SOURCE_ID") or "CALL",
            }
            progress["deal"] = str(await _api(integration, "crm.deal.add", {"fields": {k: v for k, v in deal.items() if v not in ("", None)}}, "adding the deal") or "done")
            done.append("deal created")

    if not done:
        return "Nothing to update (no mapping for this outcome)."
    text = ", ".join(done)
    return text[0].upper() + text[1:]
