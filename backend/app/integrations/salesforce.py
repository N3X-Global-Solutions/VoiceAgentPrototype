"""Salesforce: a client's leads (or one campaign's members) come in as leads, and every call goes back.

Import (every SYNC_INTERVAL_SECS and "Sync now"; Salesforce has no webhooks an app like this can use
without setup inside each org, so imports poll):
- Either all open leads (not converted), or the members of one Salesforce campaign (leads and
  contacts), which then works as the call queue.
- All leads: leads created after connecting whose Lead Status is one of `new_statuses` (default: the
  org's default status, usually "Open - Not Contacted") arrive as "new", so campaigns call them. Leads
  already in Salesforce come in as "existing" (not called), except those created in the last
  `recent_days` days before connecting.
- One campaign: people added to the campaign after it was chosen arrive as "new". Earlier members
  arrive as "existing", except those added in the last `recent_days`.
- Records ticked "Do Not Call" in Salesforce are marked do-not-call here and never called. Records
  without a phone number are skipped.
- Records are matched by Salesforce id, then by phone. Known leads get their details updated, but an
  import never changes their status in VoicePilot.
- `extra_fields`: more Lead fields copied onto the lead as {{variables}}.

Write back (after each answered call's analysis, or when a campaign gives up on a lead). Each step
runs once, even if the job is retried (the job's `progress`):
- the lead's Lead Status from the outcome (`status_map`), Rating "Hot" for an interested caller
  (`rate_hot`), captured details into the Lead fields the client mapped (`field_map`), and
  VoicePilot's own details (outcome, summary, last called, attempts, call-back time, appointment)
  into Lead fields the client picked (`vp_map`); "Do Not Call" ticked when the caller asks
  (`mark_dnc`, leads and contacts);
- the call as a completed Task of type Call on the lead or contact (outcome, summary, duration);
- a follow-up Task for the record's owner, for the outcomes in `task_outcomes`, due the next working
  morning with a reminder;
- in campaign mode, the campaign member's status after an answered call (`member_status`).
Leads that aren't from Salesforce (inbound callers, leads added here) are found by phone or email, or
added as a new Salesforce lead after an answered call (`add_other_leads`). A lead that was converted
in Salesforce gets its activities on the contact it became; its lead fields are left alone.

Fields Salesforce refuses on a write (a value its picklist doesn't allow, a field the user can't edit)
are left out and the write is tried again, so one bad mapping doesn't stop the call being logged.

A lead's external_id is "salesforce:<org id>:<record id>" (ids starting 00Q are leads, 003 contacts).
Record ids belong to one org, so a lead from another org is never written to the org connected now.
"""

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from loguru import logger
from sqlmodel import Session, select

from app.core import config
from app.core.db import CallSession, Integration, Lead
from app.integrations.google import IST
from app.integrations.hubspot import OUTCOME_LABEL, _call_lines, _next_work_morning, _number, _our_number
from app.integrations.oauth import ReconnectNeeded, request
from app.outreach.leads import aware, display_name, field_key, normalize_phone, now

V = config.SALESFORCE_API_VERSION
LEAD, CONTACT = "00Q", "003"  # record id prefixes

LEAD_FIELDS = ["Id", "FirstName", "LastName", "Phone", "MobilePhone", "Email", "Company", "Title", "City", "State", "Country", "Website", "LeadSource", "Industry", "Status", "DoNotCall", "CreatedDate", "SystemModstamp"]
LEAD_DETAILS = {"Company": "company", "Title": "title", "City": "city", "State": "state", "Country": "country", "Website": "website", "LeadSource": "lead_source", "Industry": "industry"}
CONTACT_FIELDS = ["Id", "FirstName", "LastName", "Phone", "MobilePhone", "Email", "Title", "MailingCity", "MailingState", "MailingCountry", "DoNotCall", "CreatedDate", "SystemModstamp", "Account.Name"]
CONTACT_DETAILS = {"Account.Name": "company", "Title": "title", "MailingCity": "city", "MailingState": "state", "MailingCountry": "country"}
ALWAYS = {"Id", "LastName", "CreatedDate", "SystemModstamp"}  # every user can read these
# Not worth offering as {{variables}}.
SYSTEM_FIELDS = {"IsDeleted", "MasterRecordId", "LastModifiedDate", "LastViewedDate", "LastReferencedDate", "LastActivityDate", "PhotoUrl", "Jigsaw", "JigsawContactId", "CleanStatus", "IsUnreadByOwner", "IsConverted", "ConvertedDate", "EmailBouncedDate", "EmailBouncedReason", "IndividualId"}

MAX_RECORDS = 4000  # per sync; the rest come in the next one
OVERLAP = timedelta(minutes=1)  # look back a little: a change can be saved with a slightly earlier time
MAX_EXTRA_FIELDS = 20
ID_IN_CHUNK = 200

DEFAULT_NEW_STATUSES = ["Open - Not Contacted"]
# Salesforce's standard Lead Status values; only those that exist in the client's org are used.
DEFAULT_STATUS_MAP = {
    "interested": "Working - Contacted",
    "callback": "Working - Contacted",
    "no_decision": "Working - Contacted",
    "not_interested": "Closed - Not Converted",
    "wrong_number": "Closed - Not Converted",
    "do_not_call": "Closed - Not Converted",
}
DEFAULT_TASK_OUTCOMES = ["interested", "callback"]

TEXT_TYPES = ("string", "textarea", "phone", "email", "url")
NUMBER_TYPES = ("double", "int", "currency", "percent", "long")
# VoicePilot's own details, and the kinds of Lead field each may go into.
VP_FIELDS = {
    "outcome": TEXT_TYPES + ("picklist",),
    "summary": ("string", "textarea"),
    "last_called": ("datetime", "date"),
    "attempts": NUMBER_TYPES,
    "callback_time": ("string", "textarea"),
    "appointment": ("string", "textarea"),
}

_ID = re.compile(r"^[A-Za-z0-9]{15,18}$")


class SalesforceError(Exception):
    def __init__(self, message: str, status: int = 0, code: str = "", fields: list[str] | None = None, errors: list[dict] | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.fields = fields or []
        self.errors = errors or []


class RecordGone(LookupError):
    """The lead or contact was deleted (or merged away) in Salesforce: retrying won't help."""


# ---------------------------------------------------------------- API plumbing


def _check(resp, what: str):
    if resp.status_code < 300:
        try:
            return resp.json() if resp.content else {}
        except ValueError:
            return {}
    try:
        body = resp.json()
    except ValueError:
        body = None
    errors = [e for e in (body if isinstance(body, list) else [body]) if isinstance(e, dict)]
    first = errors[0] if errors else {}
    code = str(first.get("errorCode") or first.get("error") or "")
    message = "; ".join(str(e.get("message") or e.get("error_description")) for e in errors if e.get("message") or e.get("error_description")) or resp.text[:200] or str(resp.status_code)
    fields = [f for e in errors for f in (e.get("fields") or []) if isinstance(f, str)]
    if resp.status_code == 401:
        raise ReconnectNeeded("Salesforce access was revoked or expired. Connect again.")
    if code in ("API_DISABLED_FOR_ORG", "API_CURRENTLY_DISABLED"):
        raise SalesforceError(
            "Salesforce doesn't allow API access for this org or user. Professional Edition needs Salesforce's API add-on, and the user who connected needs the “API Enabled” permission.",
            resp.status_code,
            code,
        )
    if code == "REQUEST_LIMIT_EXCEEDED":
        raise SalesforceError("This Salesforce org has used up its daily API limit. VoicePilot tries again later.", resp.status_code, code)
    if resp.status_code == 404 or code in ("NOT_FOUND", "ENTITY_IS_DELETED"):
        raise SalesforceError(f"Salesforce {what}: not found ({message[:200]})", 404, code)
    if resp.status_code == 403:
        raise SalesforceError(f"Salesforce didn't allow this ({what}). The user who connected needs access to it. Details: {message[:200]}", 403, code, fields)
    raise SalesforceError(f"Salesforce {what} failed ({resp.status_code}): {message[:300]}", resp.status_code, code, fields, errors)


async def _api(db: Session, integration: Integration, method: str, path: str, what: str, **kwargs):
    """A REST call. `path` is under /services/data/<version>, or a full /services/... path (next pages)."""
    instance = (integration.settings or {}).get("instance_url")
    if not instance:
        raise ReconnectNeeded("Salesforce didn't say where the org is. Connect again.")
    url = f"{instance}{path}" if path.startswith("/services/") else f"{instance}/services/data/{V}{path}"
    return _check(await request(db, integration, method, url, **kwargs), what)


async def _query(db: Session, integration: Integration, soql: str, what: str, limit: int = MAX_RECORDS) -> list[dict]:
    """The rows of a SOQL query, following Salesforce's pages, up to `limit`."""
    body = await _api(db, integration, "GET", "/query", what, params={"q": soql})
    rows = list(body.get("records") or [])
    while not body.get("done", True) and body.get("nextRecordsUrl") and len(rows) < limit:
        body = await _api(db, integration, "GET", body["nextRecordsUrl"], what)
        rows += body.get("records") or []
    return rows[:limit]


def _q(value: str) -> str:
    """A SOQL string literal."""
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def _id(value: str) -> str:
    """A record id as a SOQL literal (refuses anything that isn't an id)."""
    if not _ID.match(str(value)):
        raise SalesforceError(f"Not a Salesforce id: {str(value)[:40]}")
    return f"'{value}'"


def _dt(value) -> datetime | None:
    if not value:
        return None
    try:
        return aware(datetime.fromisoformat(str(value)))
    except ValueError:
        return None


def _soql_time(when: datetime) -> str:
    return aware(when).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get(rec: dict, path: str):
    """A field from a query row; "Account.Name" reads the related record."""
    head, _, rest = path.partition(".")
    value = rec.get(head)
    return (value or {}).get(rest) if rest else value


def _obj(rid: str) -> str:
    return "Contact" if rid.startswith(CONTACT) else "Lead"


def external_id(integration: Integration, rid: str) -> str:
    return f"salesforce:{integration.settings.get('org_id', '')}:{rid}"


def record_id(integration: Integration, lead: Lead) -> str | None:
    """The lead's record id in the connected org, or None."""
    if not lead.external_id.startswith("salesforce:"):
        return None
    org, _, rid = lead.external_id.removeprefix("salesforce:").partition(":")
    return rid if rid and _ID.match(rid) and org == str(integration.settings.get("org_id", "")) else None


def record_url(integration: Integration, lead: Lead) -> str:
    """The lead's page in Salesforce (Lightning), or ""."""
    rid = record_id(integration, lead)
    instance = (integration.settings or {}).get("instance_url", "")
    if not rid or not instance:
        return ""
    host = instance.replace(".my.salesforce.com", ".lightning.force.com")
    return f"{host}/lightning/r/{_obj(rid)}/{rid}/view"


# ---------------------------------------------------------------- settings screen


async def describe(db: Session, integration: Integration, obj: str) -> dict:
    return await _api(db, integration, "GET", f"/sobjects/{obj}/describe", f"{obj} lookup")


async def lead_statuses(db: Session, integration: Integration, lead_desc: dict | None = None) -> list[dict]:
    """The org's active Lead Status values, without the "converted" ones (only conversion sets those)."""
    desc = lead_desc or await describe(db, integration, "Lead")
    field = next((f for f in desc.get("fields", []) if f.get("name") == "Status"), {})
    values = [{"value": v["value"], "label": v.get("label") or v["value"], "default": bool(v.get("defaultValue"))} for v in field.get("picklistValues") or [] if v.get("active", True) and v.get("value")]
    converted: set[str] = set()
    for soql in ("SELECT ApiName, MasterLabel FROM LeadStatus WHERE IsConverted = true", "SELECT MasterLabel FROM LeadStatus WHERE IsConverted = true"):
        try:
            converted = {str(r.get(k)) for r in await _query(db, integration, soql, "lead status lookup", limit=100) for k in ("ApiName", "MasterLabel") if r.get(k)}
            break
        except SalesforceError:
            continue
    return [v for v in values if v["value"] not in converted]


def _field_info(f: dict) -> dict:
    return {"name": f["name"], "label": f.get("label") or f["name"], "type": f.get("type", ""), "length": int(f.get("length") or 0)}


def writable_fields(lead_desc: dict) -> list[dict]:
    """Lead fields VoicePilot may fill in (text, numbers, dates, picklists)."""
    out = [
        _field_info(f)
        for f in lead_desc.get("fields", [])
        if f.get("updateable") and not f.get("calculated") and not f.get("autoNumber") and f.get("name") not in ("Status", "Rating", "DoNotCall") and f.get("type") in TEXT_TYPES + NUMBER_TYPES + ("datetime", "date", "picklist")
    ]
    return sorted(out, key=lambda x: x["label"].lower())


def readable_fields(lead_desc: dict) -> list[dict]:
    """Lead fields that can come in as {{variables}} (beyond the ones always imported)."""
    skip = set(LEAD_FIELDS) | SYSTEM_FIELDS
    out = [
        {"name": f["name"], "label": f.get("label") or f["name"]}
        for f in lead_desc.get("fields", [])
        if f.get("name") not in skip and f.get("type") not in ("id", "reference", "address", "location", "base64", "encryptedstring")
    ]
    return sorted(out, key=lambda x: x["label"].lower())


async def campaigns(db: Session, integration: Integration) -> list[dict]:
    """The org's campaigns (newest 200), with the member statuses each one has."""
    rows = await _query(db, integration, "SELECT Id, Name, IsActive, NumberOfLeads, NumberOfContacts FROM Campaign ORDER BY CreatedDate DESC LIMIT 200", "campaign lookup", limit=200)
    statuses: dict[str, list[dict]] = {}
    if rows:
        ids = ",".join(_id(r["Id"]) for r in rows)
        for st in await _query(db, integration, f"SELECT CampaignId, Label, HasResponded FROM CampaignMemberStatus WHERE CampaignId IN ({ids}) ORDER BY SortOrder", "campaign status lookup", limit=3000):
            statuses.setdefault(st["CampaignId"], []).append({"label": st.get("Label") or "", "responded": bool(st.get("HasResponded"))})
    out = [
        {
            "id": r["Id"],
            "name": r.get("Name") or r["Id"],
            "active": bool(r.get("IsActive")),
            "size": int(r.get("NumberOfLeads") or 0) + int(r.get("NumberOfContacts") or 0),
            "statuses": statuses.get(r["Id"], []),
        }
        for r in rows
    ]
    return sorted(out, key=lambda c: (not c["active"], c["name"].lower()))


async def options(db: Session, integration: Integration) -> dict:
    """Everything the settings screen offers. Campaigns are an optional extra: if Salesforce refuses
    them, the rest still works and the reason is shown."""
    desc = await describe(db, integration, "Lead")
    rating = next((f for f in desc.get("fields", []) if f.get("name") == "Rating"), {})
    out: dict = {
        "statuses": await lead_statuses(db, integration, desc),
        "fields": writable_fields(desc),
        "properties": readable_fields(desc),
        "campaigns": [],
        "has_hot": bool(rating.get("updateable")) and any(v.get("value") == "Hot" for v in rating.get("picklistValues") or []),
        "problems": [],
        "org_id": integration.settings.get("org_id", ""),
    }
    try:
        out["campaigns"] = await campaigns(db, integration)
    except SalesforceError as e:
        out["problems"].append(f"Campaigns aren't available: {e}")
    return out


def default_settings(statuses: list[dict]) -> dict:
    values = {s["value"] for s in statuses}
    new = [s["value"] for s in statuses if s["value"] in DEFAULT_NEW_STATUSES] or [s["value"] for s in statuses if s.get("default")]
    return {
        "source": "all",
        "campaign_id": "",
        "campaign_name": "",
        "campaign_chosen_at": "",
        "new_statuses": new,
        "recent_days": 0,
        "extra_fields": [],
        "status_map": {k: v for k, v in DEFAULT_STATUS_MAP.items() if v in values},
        "field_map": {},
        "vp_map": {},
        "field_types": {},
        "log_calls": True,
        "mark_dnc": True,
        "rate_hot": False,
        "task_outcomes": list(DEFAULT_TASK_OUTCOMES),
        "member_status": "",
        "add_other_leads": True,
    }


async def task_values(db: Session, integration: Integration) -> dict:
    """The org's Task status and priority values for "done", "open", "high" and "normal" (orgs can
    rename them). Kept in the settings."""
    known = (integration.settings or {}).get("task_values")
    if known:
        return known
    out = {"done": "Completed", "open": "Not Started", "high": "High", "normal": "Normal"}
    try:
        statuses = await _query(db, integration, "SELECT MasterLabel, IsClosed, IsDefault FROM TaskStatus ORDER BY SortOrder", "task status lookup", limit=100)
        closed = [r["MasterLabel"] for r in statuses if r.get("IsClosed") and r.get("MasterLabel")]
        opened = [r for r in statuses if not r.get("IsClosed") and r.get("MasterLabel")]
        if closed:
            out["done"] = "Completed" if "Completed" in closed else closed[0]
        if opened:
            out["open"] = next((r["MasterLabel"] for r in opened if r.get("IsDefault")), opened[0]["MasterLabel"])
        priorities = await _query(db, integration, "SELECT MasterLabel, IsHighPriority, IsDefault FROM TaskPriority ORDER BY SortOrder", "task priority lookup", limit=100)
        out["high"] = next((r["MasterLabel"] for r in priorities if r.get("IsHighPriority")), out["high"])
        out["normal"] = next((r["MasterLabel"] for r in priorities if r.get("IsDefault")), out["normal"])
    except SalesforceError as e:
        logger.info(f"Salesforce task values lookup failed, using the standard ones: {e}")
    integration.settings = {**integration.settings, "task_values": out}
    db.add(integration)
    db.commit()
    return out


# ---------------------------------------------------------------- import


def _wanted(integration: Integration, obj: str) -> list[str]:
    if obj == "Contact":
        return list(CONTACT_FIELDS)
    extra = [f for f in (integration.settings.get("extra_fields") or []) if f not in LEAD_FIELDS][:MAX_EXTRA_FIELDS]
    return LEAD_FIELDS + extra


async def _fields(db: Session, integration: Integration, obj: str, refresh: bool) -> str:
    """The fields to read: ours and the client's extras, without those the connected user can't see
    (a query naming one fails). Which are hidden is kept in the settings and looked up again when a
    query fails."""
    hidden = dict(integration.settings.get("hidden_fields") or {})
    if refresh:
        names = {f["name"] for f in (await describe(db, integration, obj)).get("fields", [])}
        # "Account.Name" needs the AccountId field.
        hidden[obj] = [f for f in _wanted(integration, obj) if f not in ALWAYS and (f.split(".")[0] + "Id" if "." in f else f) not in names]
        integration.settings = {**integration.settings, "hidden_fields": hidden}
        db.add(integration)
    skip = set(hidden.get(obj) or [])
    return ",".join(f for f in _wanted(integration, obj) if f not in skip)


async def _read(db: Session, integration: Integration, obj: str, build: Callable[[str], str], what: str) -> list[dict]:
    """Rows of a query built from the readable fields (looked up again once if a field is refused)."""
    for attempt in range(2):
        fields = await _fields(db, integration, obj, refresh=attempt == 1)
        try:
            return await _query(db, integration, build(fields), what)
        except SalesforceError as e:
            if attempt or e.code != "INVALID_FIELD":
                raise
    return []


def _window(cursor: str) -> tuple[str, datetime | None]:
    """The SOQL condition for rows changed since `cursor` ("<time>" or "<time>|<last id>"), and the
    time up to which known rows were already handled."""
    stamp, _, last = cursor.partition("|")
    since = _dt(stamp)
    if since is None:
        return "", None
    if last and _ID.match(last):  # part-way through many changes saved at the same moment
        t = _soql_time(since)
        return f"(SystemModstamp > {t} OR (SystemModstamp = {t} AND Id > {_id(last)}))", None
    return f"SystemModstamp >= {_soql_time(since - OVERLAP)}", since


def _next_cursor(rows: list[dict], capped: bool, old: str) -> str:
    if capped and rows:
        return f"{_soql_time(_dt(rows[-1]['SystemModstamp']) or now())}|{rows[-1]['Id']}"  # carry on from here
    stamps = [t for t in (_dt(r.get("SystemModstamp")) for r in rows) if t]
    previous = _dt(old.partition("|")[0])
    newest = max([*stamps, *([previous] if previous else [])], default=None)
    return _soql_time(newest) if newest else ""


def _text(value) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return str(value).strip()


def _details(integration: Integration, obj: str, rec: dict) -> dict:
    mapping = CONTACT_DETAILS if obj == "Contact" else LEAD_DETAILS
    details = {key: _text(_get(rec, f))[:500] for f, key in mapping.items() if _get(rec, f) not in (None, "")}
    if obj == "Lead":
        for name in integration.settings.get("extra_fields") or []:
            if rec.get(name) not in (None, "") and not isinstance(rec.get(name), dict):
                details[field_key(name.removesuffix("__c"))] = _text(rec[name])[:500]
        details["crm_status"] = rec.get("Status") or ""
    return {k: v for k, v in details.items() if v}


def _store(db: Session, integration: Integration, items: list[tuple[str, dict, datetime | None]], is_new: Callable[[str, dict, datetime | None], bool], skip_seen: datetime | None = None) -> dict:
    """Add or update a lead for each Salesforce record (with when it joined the campaign, in campaign
    mode). skip_seen: known records not changed since then were handled by the previous sync."""
    prefix = f"salesforce:{integration.settings.get('org_id', '')}:"
    leads = db.exec(select(Lead).where(Lead.client_id == integration.client_id)).all()
    known = {x.external_id: x for x in leads if x.external_id.startswith(prefix)}
    by_phone = {x.phone: x for x in leads}
    result = {"fetched": len(items), "added": 0, "new": 0, "updated": 0, "no_phone": 0}
    stamp = now()
    for obj, rec, joined in items:
        rid = str(rec.get("Id") or "")
        if not rid:
            continue
        external = prefix + rid
        phone = normalize_phone(rec.get("MobilePhone") or "") or normalize_phone(rec.get("Phone") or "")
        lead = known.get(external) or (by_phone.get(phone) if phone else None)
        if lead is not None and skip_seen and (_dt(rec.get("SystemModstamp")) or stamp) <= skip_seen:
            continue  # seen in the previous sync (the look-back overlap)
        first_name, last_name = (rec.get("FirstName") or "").strip(), (rec.get("LastName") or "").strip()
        details = _details(integration, obj, rec)
        dnc = bool(rec.get("DoNotCall"))
        if lead is not None:
            lead.first_name = first_name or lead.first_name
            lead.last_name = last_name or lead.last_name
            lead.email = (rec.get("Email") or "").strip() or lead.email
            lead.fields = {**(lead.fields or {}), **details}
            lead.do_not_call = lead.do_not_call or dnc  # Salesforce says don't call: respect it
            if not lead.external_id or (lead.external_id.startswith("salesforce:") and not lead.external_id.startswith(prefix)):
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
        new = is_new(obj, rec, joined) and not dnc
        lead = Lead(
            client_id=integration.client_id,
            phone=phone,
            first_name=first_name,
            last_name=last_name,
            email=(rec.get("Email") or "").strip(),
            source="crm",
            external_id=external,
            fields=details,
            do_not_call=dnc,
            status="new" if new else "existing",
        )
        db.add(lead)
        by_phone[phone] = lead
        known[external] = lead
        result["added"] += 1
        result["new"] += int(new)
    return result


async def import_leads(db: Session, integration: Integration) -> dict:
    """Fetch leads (all open ones, or one campaign's members) and add/update them as VoicePilot leads."""
    if not integration.settings.get("org_id"):
        raise ReconnectNeeded("Salesforce didn't say which org is connected. Connect again.")
    if integration.settings.get("source") == "campaign":
        return await _import_campaign(db, integration)
    return await _import_all(db, integration)


async def _import_all(db: Session, integration: Integration) -> dict:
    settings = integration.settings
    condition, seen = _window(integration.sync_cursor)
    where = " AND ".join(x for x in ("IsConverted = false", condition) if x)
    rows = await _read(db, integration, "Lead", lambda f: f"SELECT {f} FROM Lead WHERE {where} ORDER BY SystemModstamp ASC, Id ASC LIMIT {MAX_RECORDS}", "lead import")
    new_statuses = set(settings.get("new_statuses", DEFAULT_NEW_STATUSES))
    threshold = aware(integration.created_at) - timedelta(days=int(settings.get("recent_days", 0)), minutes=5)

    def is_new(_obj: str, rec: dict, _joined: datetime | None) -> bool:
        return (rec.get("Status") or "") in new_statuses and (_dt(rec.get("CreatedDate")) or now()) >= threshold

    result = _store(db, integration, [("Lead", r, None) for r in rows], is_new, skip_seen=seen)
    integration.sync_cursor = _next_cursor(rows, len(rows) >= MAX_RECORDS, integration.sync_cursor)
    db.add(integration)
    db.commit()
    return result


async def _import_campaign(db: Session, integration: Integration) -> dict:
    settings = integration.settings
    campaign = str(settings.get("campaign_id") or "")
    if not campaign:
        return {"fetched": 0, "added": 0, "new": 0, "updated": 0, "no_phone": 0, "skipped": "Choose a Salesforce campaign in Settings."}
    head, _, cursor = integration.sync_cursor.partition("|")
    if head != f"campaign:{campaign}":
        cursor = ""
    if not await _query(db, integration, f"SELECT Id FROM Campaign WHERE Id = {_id(campaign)}", "campaign lookup", limit=1):
        raise SalesforceError("The chosen Salesforce campaign no longer exists. Choose another campaign in Settings.", 404)
    condition, _ = _window(cursor)
    where = " AND ".join(x for x in (f"CampaignId = {_id(campaign)}", condition) if x)
    members = await _query(db, integration, f"SELECT Id, LeadId, ContactId, CreatedDate, SystemModstamp FROM CampaignMember WHERE {where} ORDER BY SystemModstamp ASC, Id ASC LIMIT {MAX_RECORDS}", "campaign import")

    joined: dict[str, datetime | None] = {}
    ids: dict[str, list[str]] = {"Lead": [], "Contact": []}
    for m in members:
        rid = m.get("ContactId") or m.get("LeadId")  # a converted lead's member row also names its contact
        if not rid or rid in joined:
            continue
        joined[rid] = _dt(m.get("CreatedDate"))
        ids[_obj(rid)].append(rid)
    records: list[tuple[str, dict, datetime | None]] = []
    for obj, wanted in ids.items():
        for i in range(0, len(wanted), ID_IN_CHUNK):
            chunk = ",".join(_id(x) for x in wanted[i : i + ID_IN_CHUNK])
            rows = await _read(db, integration, obj, lambda f, obj=obj, chunk=chunk: f"SELECT {f} FROM {obj} WHERE Id IN ({chunk})", "campaign import")
            records += [(obj, r, joined.get(r.get("Id"))) for r in rows]

    chosen = _dt(settings.get("campaign_chosen_at")) or aware(integration.created_at)
    threshold = chosen - timedelta(days=int(settings.get("recent_days", 0)), minutes=5)
    result = _store(db, integration, records, lambda _o, _r, when: (when or now()) >= threshold)
    result["fetched"] = len(members)
    integration.sync_cursor = f"campaign:{campaign}|{_next_cursor(members, len(members) >= MAX_RECORDS, cursor)}"
    db.add(integration)
    db.commit()
    return result


# ---------------------------------------------------------------- write back


async def _write(db: Session, integration: Integration, method: str, path: str, data: dict, what: str, keep: set[str] = frozenset(), headers: dict | None = None) -> tuple[dict, list[str]]:
    """Create or update a record. Fields Salesforce refuses (a value it doesn't accept, a field the
    user can't edit) are left out and the write is tried once more. Returns (response, fields left out)."""
    skipped: list[str] = []
    while True:
        try:
            return await _api(db, integration, method, path, what, json=data, headers=headers or {}), skipped
        except SalesforceError as e:
            bad = [f for f in e.fields if f in data and f not in keep]
            if e.status != 400 or not bad or skipped:
                raise
            skipped += bad
            data = {k: v for k, v in data.items() if k not in bad}
            if not data:
                return {}, skipped


def _phone_terms(phone: str) -> list[str]:
    digits = phone.lstrip("+")
    terms = {digits}
    if phone.startswith("+91") and len(digits) == 12:
        terms.add(digits[2:])
    return sorted(terms)


async def find_record(db: Session, integration: Integration, lead: Lead) -> str | None:
    """A lead (not converted) or contact with the lead's phone number or email address."""
    sosl = f"FIND {{{' OR '.join(_phone_terms(lead.phone))}}} IN PHONE FIELDS RETURNING Lead(Id, Phone, MobilePhone WHERE IsConverted = false), Contact(Id, Phone, MobilePhone)"
    body = await _api(db, integration, "GET", "/search", "lookup by phone", params={"q": sosl})
    found = body.get("searchRecords", []) if isinstance(body, dict) else body if isinstance(body, list) else []
    for rec in found:
        if lead.phone in (normalize_phone(rec.get("MobilePhone") or ""), normalize_phone(rec.get("Phone") or "")):
            return rec["Id"]
    email = lead.email.strip()
    if email:
        for obj, extra in (("Lead", " AND IsConverted = false"), ("Contact", "")):
            rows = await _query(db, integration, f"SELECT Id FROM {obj} WHERE Email = {_q(email)}{extra} LIMIT 1", "lookup by email", limit=1)
            if rows:
                return rows[0]["Id"]
    return None


def _duplicate_of(error: SalesforceError) -> str | None:
    """The existing record a Salesforce duplicate rule matched, if it blocked a new lead."""
    for err in error.errors:
        for match in (err.get("duplicateResult") or {}).get("matchResults") or []:
            for rec in match.get("matchRecords") or []:
                rid = str((rec.get("record") or {}).get("Id") or "")
                if rid.startswith((LEAD, CONTACT)):
                    return rid
    return None


async def create_lead(db: Session, integration: Integration, lead: Lead) -> str:
    data = {
        "FirstName": lead.first_name[:40] if lead.last_name else "",
        "LastName": (lead.last_name or lead.first_name or lead.phone)[:80],
        "Company": ((lead.fields or {}).get("company") or "[not provided]")[:255],
        "Phone": lead.phone,
        "Email": lead.email.strip(),
        "LeadSource": "Phone Inquiry",
        "Description": "Added by VoicePilot after a phone call.",
    }
    try:
        body, _ = await _write(
            db,
            integration,
            "POST",
            "/sobjects/Lead",
            {k: v for k, v in data.items() if v},
            "adding the lead",
            keep={"LastName", "Company"},
            headers={"Sforce-Duplicate-Rule-Header": "allowSave=true"},  # duplicate alerts don't block it
        )
    except SalesforceError as e:
        existing = _duplicate_of(e)
        if existing:
            return existing  # a duplicate rule blocked it: use the record it matched
        raise
    if not body.get("id"):
        raise SalesforceError("Salesforce didn't add the lead.")
    return str(body["id"])


async def _brief(db: Session, integration: Integration, rid: str) -> dict:
    """The record's owner, and for a lead whether it was converted (and into which contact)."""
    obj = _obj(rid)
    fields = "Id, OwnerId" + (", IsConverted, ConvertedContactId" if obj == "Lead" else "")
    rows = await _query(db, integration, f"SELECT {fields} FROM {obj} WHERE Id = {_id(rid)}", "record lookup", limit=1)
    if not rows:
        raise RecordGone(f"The {obj.lower()} was deleted in Salesforce.")
    return rows[0]


def _value(value, info: dict | None):
    """A value in the form the Lead field takes, or None if it can't be."""
    kind, length = (info or {}).get("type", "string"), int((info or {}).get("length") or 0)
    if kind in NUMBER_TYPES:
        number = _number(str(value)) if not isinstance(value, int | float) else str(value)
        if not number:
            return None
        return int(float(number)) if kind in ("int", "long") else float(number)
    if kind == "datetime":
        return aware(value).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z") if isinstance(value, datetime) else None
    if kind == "date":
        return aware(value).astimezone(IST).date().isoformat() if isinstance(value, datetime) else None
    text = _text(value)
    return text[: length or 255] or None


def _lead_fields(settings: dict, lead: Lead, call: CallSession | None, analysis: dict, outcome: str, answered: bool) -> dict:
    """Captured details (`field_map`) and VoicePilot's own details (`vp_map`) for the Lead's fields."""
    types = settings.get("field_types") or {}
    values: dict = {}
    captured = analysis.get("fields") or {}
    for capture, field in (settings.get("field_map") or {}).items():
        text = str(captured.get(capture) or "").strip()
        value = _value(text, types.get(field)) if text and field else None
        if value is not None:
            values[field] = value
    called = aware(lead.last_called_at) or (aware(call.started_at) if call else None) or now()
    ours = {"outcome": OUTCOME_LABEL.get(outcome, outcome), "attempts": lead.attempts, "last_called": called}
    if answered:
        ours.update(summary=analysis.get("summary", ""), callback_time=analysis.get("callback_time", ""))
    if (lead.fields or {}).get("appointment"):
        ours["appointment"] = lead.fields["appointment"]
    for key, field in (settings.get("vp_map") or {}).items():
        value = _value(ours[key], types.get(field)) if field and ours.get(key) not in (None, "") else None
        if value is not None:
            values[field] = value
    return values


async def write_back(db: Session, integration: Integration, lead: Lead, call: CallSession | None, kind: str, progress: dict) -> str:
    """Update Salesforce after a call. `progress` records finished steps (kept on the job), so a retry
    after a partial failure doesn't log the call or create the task twice. Returns what was done."""
    settings = integration.settings
    analysis = (call.analysis if call else None) or {}
    answered = kind == "call_result"
    outcome = "unreachable" if not answered else analysis.get("outcome", "")
    label = OUTCOME_LABEL.get(outcome, outcome or "call")
    done: list[str] = progress.setdefault("done", [])  # what earlier attempts of this job already did

    rid = progress.get("record") or record_id(integration, lead)
    if not rid:
        if lead.external_id.startswith("salesforce:"):
            return "Skipped: this lead came from a different Salesforce org."
        if lead.external_id or lead.source in ("crm", "sheets"):
            return "Skipped: this lead isn't from Salesforce."
        if not settings.get("add_other_leads", True):
            return "Skipped: this lead isn't from Salesforce (adding other callers is turned off)."
        rid = await find_record(db, integration, lead)
        if not rid:
            if not answered:
                return "Skipped: not in Salesforce, and never answered."
            rid = await create_lead(db, integration, lead)
            done.append("lead added to Salesforce")
        lead.external_id = external_id(integration, rid)
        db.add(lead)
        db.commit()
    progress["record"] = rid

    brief = await _brief(db, integration, rid)
    obj, target = _obj(rid), rid
    if obj == "Lead" and brief.get("IsConverted"):
        # Converted: the person is a contact now. Activities go there; the lead can't be changed.
        target, obj = str(brief.get("ConvertedContactId") or ""), "Contact"
        if not target:
            raise RecordGone("The lead was converted in Salesforce, without a contact to log the call on.")

    # 1. The record: Lead Status, Rating, mapped details, VoicePilot's details, Do Not Call.
    if not progress.get("fields"):
        data: dict = {}
        status = (settings.get("status_map") or {}).get(outcome) if obj == "Lead" else None
        if obj == "Lead":
            if status:
                data["Status"] = status
            if settings.get("rate_hot") and outcome == "interested":
                data["Rating"] = "Hot"
            data.update(_lead_fields(settings, lead, call, analysis, outcome, answered))
        if settings.get("mark_dnc", True) and outcome == "do_not_call":
            data["DoNotCall"] = True
        if data:
            try:
                _, skipped = await _write(db, integration, "PATCH", f"/sobjects/{obj}/{target}", data, f"{obj.lower()} update")
            except SalesforceError as e:
                if e.status == 404:
                    raise RecordGone(f"The {obj.lower()} was deleted in Salesforce.") from e
                raise
            kept = {k for k in data if k not in skipped}
            if "Status" in kept:
                done.append(f"Lead Status → {status}")
            if "Rating" in kept:
                done.append("rated Hot")
            if "DoNotCall" in kept:
                done.append("marked Do Not Call")
            updated = len(kept - {"Status", "Rating", "DoNotCall"})
            if updated:
                done.append(f"{updated} field{'s' if updated > 1 else ''} updated")
            if skipped:
                done.append(f"Salesforce didn't accept {', '.join(skipped)}")
        progress["fields"] = True

    # 2. The call, as a completed Task of type Call on the lead or contact.
    if settings.get("log_calls", True) and not progress.get("call"):
        values = await task_values(db, integration)
        started = aware(call.started_at) if call else now()
        inbound = call is not None and call.direction == "inbound"
        lines = _call_lines(lead, call, analysis, outcome, answered)
        our_number = _our_number(db, call)
        if our_number:
            lines.append(f"{'Called' if inbound else 'From'} VoicePilot number: {our_number}")
        task = {
            "WhoId": target,
            "Subject": (f"VoicePilot call: {label}" if answered else "VoicePilot call: no answer")[:255],
            "Status": values["done"],
            "Priority": values["normal"],
            "ActivityDate": started.astimezone(IST).date().isoformat(),
            "TaskSubtype": "Call",
            "CallType": "Inbound" if inbound else "Outbound",
            "CallDurationInSeconds": int(call.duration_secs) if call else 0,
            "CallDisposition": (label if answered else "No answer")[:255],
            "Description": "\n".join(x for x in lines if x)[:32000],
        }
        created, _ = await _write(db, integration, "POST", "/sobjects/Task", task, "call logging", keep={"WhoId", "Subject"})
        progress["call"] = str(created.get("id") or "done")
        done.append("call logged")

    # 3. A follow-up task for the record's owner.
    if answered and outcome in (settings.get("task_outcomes") or []) and not progress.get("task"):
        values = await task_values(db, integration)
        due = _next_work_morning()
        name = display_name(lead)
        subject = {"callback": f"Call back {name}", "interested": f"Follow up with {name}: interested"}.get(outcome, f"Follow up with {name} ({label.lower()})")
        lines = [analysis.get("summary", ""), f"Asked to be called back: {analysis['callback_time']}" if analysis.get("callback_time") else "", f"Phone: {lead.phone}"]
        task = {
            "WhoId": target,
            "Subject": subject[:255],
            "Status": values["open"],
            "Priority": values["high"],
            "ActivityDate": due.date().isoformat(),
            "IsReminderSet": True,
            "ReminderDateTime": due.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "Description": "\n".join(x for x in lines if x)[:32000],
        }
        owner = str(brief.get("OwnerId") or "")
        if owner.startswith("005"):  # a user (a lead owned by a queue can't own a task)
            task["OwnerId"] = owner
        created, _ = await _write(db, integration, "POST", "/sobjects/Task", task, "follow-up task", keep={"WhoId", "Subject"})
        progress["task"] = str(created.get("id") or "done")
        done.append("follow-up task created")

    # 4. Campaign mode: the campaign member's status.
    campaign = settings.get("campaign_id") if settings.get("source") == "campaign" else ""
    if answered and campaign and settings.get("member_status") and not progress.get("member"):
        who = f"LeadId = {_id(rid)}" if _obj(rid) == "Lead" else f"ContactId = {_id(rid)}"
        if target != rid:
            who = f"({who} OR ContactId = {_id(target)})"
        rows = await _query(db, integration, f"SELECT Id FROM CampaignMember WHERE CampaignId = {_id(campaign)} AND {who} LIMIT 1", "campaign member lookup", limit=1)
        if rows:
            _, skipped = await _write(db, integration, "PATCH", f"/sobjects/CampaignMember/{rows[0]['Id']}", {"Status": settings["member_status"]}, "campaign member update")
            done.append("campaign status not changed (Salesforce didn't accept it)" if skipped else f"campaign status → {settings['member_status']}")
        progress["member"] = True

    if not done:
        return "Nothing to update (no mapping for this outcome)."
    text = ", ".join(done)
    return text[0].upper() + text[1:]
