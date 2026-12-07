"""Integrations: a client connects Zoho CRM, HubSpot, Salesforce, Google Sheets, Google Calendar or
Calendly (app.integrations).

Connect -> the provider's sign-in -> /api/integrations/{zoho|hubspot|salesforce|google|calendly}/callback -> back
to the Integrations page. The callback is public (the provider sends the browser there) and trusts
only the signed state plus the nonce cookie set by Connect.

HubSpot also calls /api/integrations/hubspot/webhook when contacts change (if the HubSpot app has
webhook subscriptions); it is public too and trusts only HubSpot's request signature.
"""

import json
import re
from contextlib import contextmanager
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from loguru import logger
from pydantic import BaseModel, Field, field_validator
from sqlmodel import Session, select

from app.api.deps import client_or_404
from app.core import crypto
from app.core.db import Agent, Integration, Lead, SyncJob, get_session
from app.core.security import Principal, principal
from app.integrations import calendly, google, hubspot, oauth, salesforce, zoho
from app.integrations.oauth import PROVIDERS, OAuthError, ReconnectNeeded
from app.integrations.sync import sync_now
from app.outreach.leads import OUTCOMES, display_name, now

router = APIRouter(tags=["integrations"])

_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _integration_or_404(db: Session, integration_id: str, who: Principal) -> Integration:
    integration = db.get(Integration, integration_id)
    if integration is None or not (who.is_admin or who.client_id == integration.client_id):
        raise HTTPException(404, "Integration not found")
    return integration


def integration_out(integration: Integration) -> dict:
    data = integration.model_dump(exclude={"secrets"})  # tokens never leave the server
    data["name"] = PROVIDERS[integration.provider]["name"]
    return data


@router.get("/api/integrations")
def list_integrations(client_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    client_or_404(db, who, client_id)
    connected = {i.provider: i for i in db.exec(select(Integration).where(Integration.client_id == client_id)).all()}
    return [
        {"provider": p, "name": info["name"], "available": oauth.available(p), "token": p == "hubspot", "integration": integration_out(connected[p]) if p in connected else None}
        for p, info in PROVIDERS.items()
    ]


# ---------------------------------------------------------------- connecting


class ConnectIn(BaseModel):
    client_id: str


@router.post("/api/integrations/{provider}/connect")
def connect(provider: str, body: ConnectIn, request: Request, response: Response, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    """Where to send the browser to sign in. Sets the nonce cookie the callback checks."""
    if provider not in PROVIDERS:
        raise HTTPException(404, "Unknown integration")
    client_or_404(db, who, body.client_id)
    if not oauth.available(provider):
        raise HTTPException(400, f"{PROVIDERS[provider]['name']} isn't set up on this server yet. Ask your administrator.")
    nonce = oauth.new_nonce()
    response.set_cookie(
        oauth.NONCE_COOKIE,
        nonce,
        max_age=oauth.STATE_TTL_SECS,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
        path="/api/integrations",
    )
    return {"url": oauth.authorize_url(provider, oauth.make_state(body.client_id, provider, nonce), nonce)}


def _back(ok: bool, text: str) -> RedirectResponse:
    from urllib.parse import quote

    target = f"/#/integrations/connected/{text}" if ok else f"/#/integrations/failed/{quote(text, safe='')}"
    resp = RedirectResponse(target, status_code=303)
    resp.delete_cookie(oauth.NONCE_COOKIE, path="/api/integrations")
    return resp


async def _save_connection(db: Session, client_id: str, provider: str, tokens: dict, settings: dict, account: str) -> Integration:
    """Store a new or renewed connection and fill in sensible defaults (shared by the sign-in
    callback and HubSpot's pasted token)."""
    if provider == "hubspot":
        settings = {"auth": "oauth", "missing_scopes": [], **settings}
    integration = db.exec(select(Integration).where(Integration.client_id == client_id, Integration.provider == provider)).first()
    reconnect = integration is not None
    previous_user = (integration.settings or {}).get("user_uri") if integration else None
    previous_hub = (integration.settings or {}).get("hub_id") if integration else None
    previous_org = (integration.settings or {}).get("org_id") if integration else None
    if integration is not None and provider == "hubspot":
        # Signing in and pasting a token replace each other: drop the old tokens so a stale refresh
        # token (or pasted token) doesn't linger. HubSpot's sign-in always gives a fresh refresh token.
        if tokens.get("static"):
            try:
                await oauth.revoke(integration)  # was signed in: let go of that access (no-op if it was a token)
            except Exception as e:
                logger.warning(f"Couldn't revoke the old HubSpot sign-in: {e}")
        integration.secrets = crypto.encrypt({})
    if integration is None:
        integration = Integration(client_id=client_id, provider=provider)
    elif (provider == "hubspot" and previous_hub != settings.get("hub_id")) or (provider == "salesforce" and previous_org != settings.get("org_id")):
        # Another HubSpot account or Salesforce org: start afresh (its records and lists are different).
        reconnect = False
        integration.settings, integration.sync_cursor, integration.last_sync_at, integration.last_sync_result = {}, "", None, {}
        integration.created_at = now()
    oauth.store_connection(integration, tokens, settings, account)
    db.add(integration)
    db.commit()
    db.refresh(integration)
    try:  # fill in the account name and sensible defaults
        if provider == "zoho_crm":
            integration.account = await zoho.org_name(db, integration)
            if not reconnect:
                integration.settings = {**integration.settings, **zoho.default_settings((await zoho.lead_options(db, integration))["statuses"])}
        elif provider == "hubspot" and not reconnect:
            statuses = [s["value"] for s in hubspot.lead_statuses(await hubspot.contact_properties(db, integration))]
            integration.settings = {**integration.settings, **hubspot.default_settings(statuses)}
            db.add(integration)
            db.commit()
            await hubspot.ensure_properties(db, integration)
        elif provider == "salesforce" and not reconnect:
            integration.settings = {**integration.settings, **salesforce.default_settings(await salesforce.lead_statuses(db, integration))}
            db.add(integration)
            db.commit()
            await salesforce.task_values(db, integration)
        elif provider == "google_calendar" and not reconnect:
            integration.settings = {**google.calendar_defaults(), **integration.settings}
        elif provider == "google_sheets" and not reconnect:
            integration.settings = {"write_back": True, "call_existing": False, **integration.settings}
        elif provider == "calendly" and (not reconnect or previous_user != integration.settings.get("user_uri")):
            # New, or another Calendly account: pick the event type for them if there's only one.
            bookable = [t for t in await calendly.event_types(db, integration) if not t["problem"]]
            integration.settings = {**integration.settings, **calendly.defaults(), **(calendly.chosen(bookable[0]) if len(bookable) == 1 else {})}
        db.add(integration)
        db.commit()
    except Exception as e:
        logger.warning(f"{provider} connected, but setup lookups failed: {e}")
        db.rollback()
    db.refresh(integration)
    return integration


@router.get("/api/integrations/{app}/callback")
async def callback(app: str, request: Request, db: Session = Depends(get_session)):
    params = dict(request.query_params)
    nonce = request.cookies.get(oauth.NONCE_COOKIE)
    try:
        state = oauth.read_state(params.get("state", ""), nonce)
        provider, client_id = state["p"], state["c"]
        if PROVIDERS[provider]["app"] != app:
            raise OAuthError("The sign-in came back to the wrong place. Start again.")
        if params.get("error"):
            if params["error"] in ("access_denied", "access-denied") and "denied" in params.get("error_description", "denied"):
                raise OAuthError("Access wasn't allowed, so nothing was connected.")
            detail = params.get("error_description", "")[:200]
            hint = " If your Salesforce admin controls which apps may connect, ask them to allow VoicePilot." if app == "salesforce" else ""
            raise OAuthError(f"The sign-in failed ({params['error']}{': ' + detail if detail else ''}).{hint}")
        if not params.get("code"):
            raise OAuthError("The sign-in didn't complete. Start again.")
        tokens, settings, account = await oauth.exchange_code(provider, params["code"], params, nonce or "")
    except OAuthError as e:
        return _back(False, str(e))
    except httpx.HTTPError as e:
        logger.warning(f"OAuth callback couldn't reach the provider: {e!r}")
        return _back(False, "Couldn't reach the sign-in service just now. Try connecting again in a minute.")

    await _save_connection(db, client_id, provider, tokens, settings, account)
    return _back(True, provider)


class HubSpotTokenIn(BaseModel):
    client_id: str
    token: str = Field(min_length=10, max_length=500)


@router.post("/api/integrations/hubspot/token")
async def connect_hubspot_token(body: HubSpotTokenIn, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    """Connect HubSpot with a private app's access token instead of signing in (works even when the
    server has no HubSpot app set up). The token is checked before anything is saved."""
    client_or_404(db, who, body.client_id)
    token = body.token.strip()
    if not token or any(c.isspace() for c in token):
        raise HTTPException(422, "That doesn't look like an access token. Copy it again from the private app in HubSpot (it starts with “pat-”).")
    try:
        info = await hubspot.check_token(token)
    except hubspot.HubSpotError as e:
        raise HTTPException(422, str(e))
    except httpx.HTTPError as e:
        logger.warning(f"Couldn't reach HubSpot to check a token: {e!r}")
        raise HTTPException(502, "Couldn't reach HubSpot just now. Try again in a minute.")
    integration = await _save_connection(db, body.client_id, "hubspot", {"access_token": token, "static": True}, info["settings"], info["account"])
    return integration_out(integration)


@router.delete("/api/integrations/{integration_id}", status_code=204)
async def disconnect(integration_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    """Disconnect and revoke our access. Leads already imported stay."""
    integration = _integration_or_404(db, integration_id, who)
    await oauth.revoke(integration)
    for job in db.exec(select(SyncJob).where(SyncJob.integration_id == integration.id, SyncJob.status == "pending")).all():
        db.delete(job)
    db.delete(integration)
    db.commit()


# ---------------------------------------------------------------- settings


class ZohoSettings(BaseModel):
    new_statuses: list[str] = Field(default_factory=list, max_length=50)
    recent_days: int = Field(default=0, ge=0, le=30)
    status_map: dict[str, str] = Field(default_factory=dict)
    field_map: dict[str, str] = Field(default_factory=dict)
    add_notes: bool = True

    @field_validator("status_map")
    @classmethod
    def _outcomes(cls, v: dict[str, str]) -> dict[str, str]:
        return {k: s for k, s in v.items() if k in (*OUTCOMES, "unreachable") and s}


class HubSpotSettings(BaseModel):
    source: Literal["all", "list"] = "all"
    list_id: str = Field(default="", max_length=40)
    new_statuses: list[str] = Field(default_factory=list, max_length=50)
    recent_days: int = Field(default=0, ge=0, le=30)
    extra_properties: list[str] = Field(default_factory=list, max_length=hubspot.MAX_EXTRA_PROPERTIES)
    status_map: dict[str, str] = Field(default_factory=dict)
    field_map: dict[str, str] = Field(default_factory=dict)
    log_calls: bool = True
    voicepilot_fields: bool = True
    task_outcomes: list[str] = Field(default_factory=list)
    create_deal: bool = False
    pipeline: str = Field(default="", max_length=60)
    deal_stage: str = Field(default="", max_length=60)
    add_other_leads: bool = True

    @field_validator("status_map")
    @classmethod
    def _outcomes(cls, v: dict[str, str]) -> dict[str, str]:
        return {k: s for k, s in v.items() if k in (*OUTCOMES, "unreachable") and s}

    @field_validator("task_outcomes")
    @classmethod
    def _task_outcomes(cls, v: list[str]) -> list[str]:
        return [k for k in OUTCOMES if k in v]


class SalesforceSettings(BaseModel):
    source: Literal["all", "campaign"] = "all"
    campaign_id: str = Field(default="", max_length=18)
    new_statuses: list[str] = Field(default_factory=list, max_length=50)
    recent_days: int = Field(default=0, ge=0, le=30)
    extra_fields: list[str] = Field(default_factory=list, max_length=salesforce.MAX_EXTRA_FIELDS)
    status_map: dict[str, str] = Field(default_factory=dict)
    field_map: dict[str, str] = Field(default_factory=dict)
    vp_map: dict[str, str] = Field(default_factory=dict)
    log_calls: bool = True
    mark_dnc: bool = True
    rate_hot: bool = False
    task_outcomes: list[str] = Field(default_factory=list)
    member_status: str = Field(default="", max_length=120)
    add_other_leads: bool = True

    @field_validator("status_map")
    @classmethod
    def _outcomes(cls, v: dict[str, str]) -> dict[str, str]:
        return {k: s for k, s in v.items() if k in (*OUTCOMES, "unreachable") and s}

    @field_validator("vp_map")
    @classmethod
    def _ours(cls, v: dict[str, str]) -> dict[str, str]:
        return {k: f for k, f in v.items() if k in salesforce.VP_FIELDS and f}

    @field_validator("task_outcomes")
    @classmethod
    def _task_outcomes(cls, v: list[str]) -> list[str]:
        return [k for k in OUTCOMES if k in v]


class SheetsSettings(BaseModel):
    spreadsheet: str = Field(max_length=500)  # link or id
    tab: str = Field(max_length=200)
    columns: dict[str, str] = Field(default_factory=dict)  # phone, first_name, last_name, full_name, email -> header
    write_back: bool = True
    call_existing: bool = False


class CalendlySettings(BaseModel):
    event_type: str = Field(max_length=300)
    horizon_days: int = Field(default=7, ge=1, le=30)
    agent_ids: list[str] = Field(default_factory=list)


class CalendarSettings(BaseModel):
    calendar_id: str = Field(default="primary", max_length=300)
    duration_minutes: int = Field(default=30, ge=10, le=240)
    day_start: str = "10:00"
    day_end: str = "19:00"
    days: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4, 5])
    horizon_days: int = Field(default=7, ge=1, le=60)
    agent_ids: list[str] = Field(default_factory=list)
    event_title: str = Field(default="Appointment: {name}", max_length=120)

    @field_validator("day_start", "day_end")
    @classmethod
    def _time(cls, v: str) -> str:
        if not _TIME.match(v):
            raise ValueError("Times are HH:MM, e.g. 10:00")
        return v


@contextmanager
def _provider_errors(db: Session, integration: Integration):
    """Turn a provider failure into a clear HTTP error (and flag a connection that needs reconnecting)."""
    try:
        yield
    except ReconnectNeeded as e:
        integration.status, integration.last_error = "error", str(e)
        db.add(integration)
        db.commit()
        raise HTTPException(409, str(e)) from e
    except (zoho.ZohoError, google.GoogleError, calendly.CalendlyError, hubspot.HubSpotError, salesforce.SalesforceError) as e:
        raise HTTPException(422, str(e)) from e
    except httpx.HTTPError as e:
        logger.warning(f"{integration.provider} lookup failed: {e!r}")
        raise HTTPException(502, f"Couldn't reach {PROVIDERS[integration.provider]['name']} right now. Try again in a minute.") from e


def _own_agents(db: Session, integration: Integration, agent_ids: list[str]) -> list[str]:
    mine = {a.id for a in db.exec(select(Agent).where(Agent.client_id == integration.client_id)).all()}
    return [a for a in agent_ids if a in mine]


@router.put("/api/integrations/{integration_id}")
async def update_settings(integration_id: str, body: dict, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    integration = _integration_or_404(db, integration_id, who)
    current = integration.settings or {}
    if integration.provider == "zoho_crm":
        new = ZohoSettings.model_validate(body).model_dump()
    elif integration.provider == "hubspot":
        new = await _hubspot_settings(db, integration, HubSpotSettings.model_validate(body))
    elif integration.provider == "salesforce":
        new = await _salesforce_settings(db, integration, SalesforceSettings.model_validate(body))
    elif integration.provider == "google_sheets":
        parsed = SheetsSettings.model_validate(body)
        sid = google.spreadsheet_id(parsed.spreadsheet)
        if not sid:
            raise HTTPException(422, "Paste the spreadsheet's link (from the browser's address bar).")
        if not parsed.columns.get("phone"):
            raise HTTPException(422, "Choose the column with the phone numbers.")
        new = {"spreadsheet_id": sid, "tab": parsed.tab, "columns": {k: v for k, v in parsed.columns.items() if v}, "write_back": parsed.write_back, "call_existing": parsed.call_existing}
        if sid != current.get("spreadsheet_id") or parsed.tab != current.get("tab"):
            integration.sync_cursor = ""  # another sheet: its existing rows are "existing" again
            integration.last_sync_at = None
    elif integration.provider == "calendly":
        parsed = CalendlySettings.model_validate(body)
        with _provider_errors(db, integration):
            match = next((t for t in await calendly.event_types(db, integration) if t["uri"] == parsed.event_type), None)
        if match is None:
            raise HTTPException(422, "Choose one of your Calendly event types.")
        if match["problem"]:
            raise HTTPException(422, f"“{match['name']}” can't be booked on a call: {match['problem']}")
        new = {**calendly.chosen(match), "horizon_days": parsed.horizon_days, "agent_ids": _own_agents(db, integration, parsed.agent_ids)}
    else:
        parsed = CalendarSettings.model_validate(body)
        if parsed.day_start >= parsed.day_end:
            raise HTTPException(422, "Booking hours must end after they start.")
        new = {**parsed.model_dump(), "agent_ids": _own_agents(db, integration, parsed.agent_ids), "days": sorted({d for d in parsed.days if 0 <= d <= 6})}
    integration.settings = {**current, **new}
    integration.updated_at = now()
    db.add(integration)
    db.commit()
    db.refresh(integration)
    return integration_out(integration)


async def _hubspot_settings(db: Session, integration: Integration, parsed: HubSpotSettings) -> dict:
    """Check the HubSpot settings against the account (list, properties, pipeline) and work out what
    else changes: choosing another list (or all contacts) starts the import afresh."""
    current = integration.settings or {}
    with _provider_errors(db, integration):
        props = {p["name"]: p for p in await hubspot.contact_properties(db, integration)}
        statuses = {st["value"] for st in hubspot.lead_statuses(list(props.values()))}
        new = parsed.model_dump()
        new["status_map"] = {k: v for k, v in parsed.status_map.items() if v in statuses}
        new["new_statuses"] = [st for st in parsed.new_statuses if st == "" or st in statuses]
        new["field_map"] = {k: v for k, v in parsed.field_map.items() if v in props}
        new["field_types"] = {v: props[v].get("type", "") for v in new["field_map"].values()}
        new["extra_properties"] = [p for p in parsed.extra_properties if p in props]
        if parsed.source == "list":
            if not parsed.list_id:
                raise HTTPException(422, "Choose the HubSpot list whose contacts get called.")
            match = next((x for x in await hubspot.contact_lists(db, integration) if x["id"] == parsed.list_id), None)
            if match is None:
                raise HTTPException(422, "That HubSpot list wasn't found. Choose another one.")
            new["list_name"] = match["name"]
            new["list_chosen_at"] = current.get("list_chosen_at", "") if current.get("list_id") == parsed.list_id and current.get("source") == "list" else now().isoformat()
        else:
            new["list_id"], new["list_name"], new["list_chosen_at"] = "", "", ""
        if parsed.create_deal:
            pipeline = next((x for x in await hubspot.deal_pipelines(db, integration) if x["id"] == parsed.pipeline), None)
            if pipeline is None or not any(st["id"] == parsed.deal_stage for st in pipeline["stages"]):
                raise HTTPException(422, "Choose the deal pipeline and stage for new deals.")
        if parsed.voicepilot_fields and not current.get("props_ready"):
            await hubspot.ensure_properties(db, integration)
    if (parsed.source, new["list_id"]) != (current.get("source", "all"), current.get("list_id", "")):
        integration.sync_cursor = ""  # another source: read it from the start
        integration.last_sync_at = None
    elif new["extra_properties"] != current.get("extra_properties", []):
        integration.sync_cursor = ""  # fetch the newly chosen fields for every contact
    return new


async def _salesforce_settings(db: Session, integration: Integration, parsed: SalesforceSettings) -> dict:
    """Check the Salesforce settings against the org (statuses, fields, campaign) and work out what
    else changes: choosing another campaign (or all leads) starts the import afresh."""
    current = integration.settings or {}
    with _provider_errors(db, integration):
        desc = await salesforce.describe(db, integration, "Lead")
        statuses = {st["value"] for st in await salesforce.lead_statuses(db, integration, desc)}
        writable = {f["name"]: f for f in salesforce.writable_fields(desc)}
        readable = {f["name"] for f in salesforce.readable_fields(desc)}
        new = parsed.model_dump()
        new["status_map"] = {k: v for k, v in parsed.status_map.items() if v in statuses}
        new["new_statuses"] = [st for st in parsed.new_statuses if st in statuses]
        plain = salesforce.TEXT_TYPES + salesforce.NUMBER_TYPES
        new["field_map"] = {k: v for k, v in parsed.field_map.items() if v in writable and writable[v]["type"] in plain}
        new["vp_map"] = {k: v for k, v in parsed.vp_map.items() if v in writable and writable[v]["type"] in salesforce.VP_FIELDS[k]}
        chosen = [*new["field_map"].values(), *new["vp_map"].values()]
        twice = next((f for f in chosen if chosen.count(f) > 1), None)
        if twice:
            raise HTTPException(422, f"“{writable[twice]['label']}” is chosen twice. Each Salesforce field can be filled from one thing only.")
        new["field_types"] = {f: {"type": writable[f]["type"], "length": writable[f]["length"]} for f in chosen}
        new["extra_fields"] = [f for f in parsed.extra_fields if f in readable]
        if parsed.rate_hot:
            rating = next((f for f in desc.get("fields", []) if f.get("name") == "Rating"), {})
            new["rate_hot"] = bool(rating.get("updateable")) and any(v.get("value") == "Hot" for v in rating.get("picklistValues") or [])
        if parsed.source == "campaign":
            if not parsed.campaign_id:
                raise HTTPException(422, "Choose the Salesforce campaign whose members get called.")
            match = next((c for c in await salesforce.campaigns(db, integration) if c["id"] == parsed.campaign_id), None)
            if match is None:
                raise HTTPException(422, "That Salesforce campaign wasn't found. Choose another one.")
            new["campaign_name"] = match["name"]
            same = current.get("campaign_id") == parsed.campaign_id and current.get("source") == "campaign"
            new["campaign_chosen_at"] = current.get("campaign_chosen_at", "") if same else now().isoformat()
            if parsed.member_status not in {st["label"] for st in match["statuses"]}:
                new["member_status"] = ""
        else:
            new["campaign_id"], new["campaign_name"], new["campaign_chosen_at"], new["member_status"] = "", "", "", ""
        new["task_values"] = await salesforce.task_values(db, integration)  # kept: looked up once
    if (parsed.source, new["campaign_id"]) != (current.get("source", "all"), current.get("campaign_id", "")):
        integration.sync_cursor = ""  # another source: read it from the start
        integration.last_sync_at = None
    elif new["extra_fields"] != current.get("extra_fields", []):
        integration.sync_cursor = ""  # fetch the newly chosen fields for every lead
    if new["extra_fields"] != current.get("extra_fields", []):
        new["hidden_fields"] = {}  # look again at which fields can be read
    return new


@router.post("/api/integrations/hubspot/webhook", status_code=204)
async def hubspot_webhook(request: Request, db: Session = Depends(get_session)):
    """HubSpot says contacts changed (webhook subscriptions on N3X's HubSpot app). Signed with the
    app's client secret; the affected accounts import within about 30 seconds."""
    body = await request.body()
    uri = hubspot.webhook_url() + (f"?{request.url.query}" if request.url.query else "")
    if not hubspot.valid_signature(request.method, uri, body, request.headers.get("x-hubspot-signature-v3", ""), request.headers.get("x-hubspot-request-timestamp", "")):
        raise HTTPException(401, "Invalid signature")
    try:
        events = json.loads(body or b"[]")
    except ValueError:
        events = []
    hubs = {str(e.get("portalId")) for e in events if isinstance(e, dict) and e.get("portalId") is not None} if isinstance(events, list) else set()
    if not hubs:
        return
    for integration in db.exec(select(Integration).where(Integration.provider == "hubspot", Integration.status == "connected")).all():
        if str((integration.settings or {}).get("hub_id", "")) in hubs:
            hubspot.sync_soon(db, integration)
    db.commit()


@router.get("/api/integrations/{integration_id}/options")
async def options(integration_id: str, spreadsheet: str = "", tab: str = "", who: Principal = Depends(principal), db: Session = Depends(get_session)):
    """What the settings screen offers: Zoho statuses and fields; HubSpot and Salesforce statuses, fields,
    lists or campaigns; a sheet's tabs and headers; calendars; Calendly event types."""
    integration = _integration_or_404(db, integration_id, who)
    with _provider_errors(db, integration):
        if integration.provider == "zoho_crm":
            return await zoho.lead_options(db, integration)
        if integration.provider == "hubspot":
            return await hubspot.options(db, integration)
        if integration.provider == "salesforce":
            return await salesforce.options(db, integration)
        if integration.provider == "google_calendar":
            return {"calendars": await google.calendars(db, integration)}
        if integration.provider == "calendly":
            return {"event_types": await calendly.event_types(db, integration)}
        sid = google.spreadsheet_id(spreadsheet) if spreadsheet else integration.settings.get("spreadsheet_id")
        if not sid:
            return {"title": "", "tabs": [], "tab": "", "headers": []}
        return {"spreadsheet_id": sid, **await google.sheet_info(db, integration, sid, tab or integration.settings.get("tab", ""))}


@router.post("/api/integrations/{integration_id}/sync")
async def sync(integration_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    integration = _integration_or_404(db, integration_id, who)
    if integration.provider in ("google_calendar", "calendly"):
        raise HTTPException(400, "Calendars don't import anything.")
    try:
        result = await sync_now(db, integration)
    except ReconnectNeeded as e:
        raise HTTPException(409, str(e)) from e
    except Exception as e:
        raise HTTPException(422, str(e)[:300]) from e
    return {"result": result, "integration": integration_out(integration)}


@router.get("/api/integrations/{integration_id}/activity")
def activity(integration_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    """Recent write-backs (call results sent to the CRM or sheet)."""
    integration = _integration_or_404(db, integration_id, who)
    jobs = db.exec(select(SyncJob).where(SyncJob.integration_id == integration.id).order_by(SyncJob.created_at.desc()).limit(30)).all()
    leads = {x.id: x for x in db.exec(select(Lead).where(Lead.id.in_([j.lead_id for j in jobs]))).all()} if jobs else {}
    return [{**j.model_dump(), "lead_name": display_name(leads[j.lead_id]) if j.lead_id in leads else "Deleted lead"} for j in jobs]

