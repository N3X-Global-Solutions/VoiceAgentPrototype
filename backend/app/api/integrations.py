"""Integrations: a client connects Zoho CRM, HubSpot, Salesforce, Bitrix24, Google Sheets, Google
Calendar, Calendly or Slack (app.integrations).

Connect -> the provider's sign-in -> /api/integrations/{zoho|hubspot|salesforce|google|calendly}/callback -> back
to the Integrations page. The callback is public (the provider sends the browser there) and trusts
only the signed state plus the nonce cookie set by Connect.

HubSpot also calls /api/integrations/hubspot/webhook when contacts change (if the HubSpot app has
webhook subscriptions); it is public too and trusts only HubSpot's request signature.

Bitrix24 is connected with the client's own inbound webhook URL (no sign-in), and may call
/api/integrations/bitrix24/event/<integration id> when leads or deals change (a Bitrix24 outbound
webhook the client creates); trusted only with the application token the client pasted.

Slack calls /api/integrations/slack/{interactive|commands|events} (buttons on call summaries, the
/voicepilot command, app removed); public, and trusted only with Slack's request signature.
"""

import json
import re
from urllib.parse import parse_qs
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
from app.core.db import Agent, CallSession, Integration, Lead, PhoneLine, SyncJob, get_session
from app.core.security import Principal, principal
from app.integrations import bitrix24, calendly, google, hubspot, oauth, salesforce, slack, zoho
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
    if integration.provider == "bitrix24":
        data["event_url"] = bitrix24.event_url(integration)
        data["settings"] = {**(data.get("settings") or {}), "event_token_set": bool(crypto.decrypt(integration.secrets).get("event_token"))}
    return data


@router.get("/api/integrations")
def list_integrations(client_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    client_or_404(db, who, client_id)
    connected = {i.provider: i for i in db.exec(select(Integration).where(Integration.client_id == client_id)).all()}
    return [
        {"provider": p, "name": info["name"], "available": oauth.available(p), "token": p == "hubspot", "webhook": p == "bitrix24", "integration": integration_out(connected[p]) if p in connected else None}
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
    if provider == "bitrix24":
        raise HTTPException(400, "Bitrix24 connects with an inbound webhook URL from your Bitrix24, not by signing in.")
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
    previous_team = (integration.settings or {}).get("team_id") if integration else None
    previous_portal = (integration.settings or {}).get("portal") if integration else None
    if integration is not None and provider == "bitrix24":
        # A new webhook replaces the old one; the instant-import token stays for the same portal.
        kept = crypto.decrypt(integration.secrets).get("event_token") if previous_portal == settings.get("portal") else None
        integration.secrets = crypto.encrypt({"event_token": kept} if kept else {})
        integration.status = "connected"
    if integration is not None and provider == "slack":
        integration.secrets = crypto.encrypt({})  # a new install's token replaces the old one
        integration.status = "connected"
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
    elif (
        (provider == "hubspot" and previous_hub != settings.get("hub_id"))
        or (provider == "salesforce" and previous_org != settings.get("org_id"))
        or (provider == "slack" and previous_team != settings.get("team_id"))
        or (provider == "bitrix24" and previous_portal != settings.get("portal"))
    ):
        # Another HubSpot account or Salesforce org: start afresh (its records and lists are different).
        reconnect = False
        integration.settings, integration.sync_cursor, integration.last_sync_at, integration.last_sync_result = {}, "", None, {}
        integration.created_at = now()
    oauth.store_connection(integration, tokens, settings, account)
    db.add(integration)
    db.commit()
    db.refresh(integration)
    try:  # fill in the account name and sensible defaults
        if provider == "slack" and not reconnect:
            integration.settings = {**slack.default_settings(), **integration.settings}
        elif provider == "bitrix24" and not reconnect:
            defaults = bitrix24.default_settings(await bitrix24.statuses(integration, "STATUS"), await bitrix24.pipelines(integration))
            integration.settings = {**defaults, **integration.settings}
        elif provider == "zoho_crm":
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


class BitrixWebhookIn(BaseModel):
    client_id: str
    url: str = Field(min_length=20, max_length=400)


@router.post("/api/integrations/bitrix24/webhook")
async def connect_bitrix24(body: BitrixWebhookIn, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    """Connect Bitrix24 with the inbound webhook URL the client created in its own Bitrix24. The URL
    is checked (reachable, accepted, CRM permission) before anything is saved."""
    client_or_404(db, who, body.client_id)
    try:
        info = await bitrix24.check_webhook(body.url)
    except bitrix24.BitrixError as e:
        raise HTTPException(422, str(e)) from e
    except httpx.HTTPError as e:
        logger.warning(f"Couldn't reach Bitrix24 to check a webhook: {e!r}")
        raise HTTPException(502, "Couldn't reach your Bitrix24 just now. Try again in a minute.") from e
    integration = await _save_connection(db, body.client_id, "bitrix24", {"webhook": info["base"]}, info["settings"], info["account"])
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


class BitrixSettings(BaseModel):
    source: Literal["leads", "deals"] = "leads"
    category_id: str = Field(default="0", max_length=12)
    new_statuses: list[str] = Field(default_factory=list, max_length=50)
    new_stages: list[str] = Field(default_factory=list, max_length=50)
    recent_days: int = Field(default=0, ge=0, le=30)
    extra_fields: list[str] = Field(default_factory=list, max_length=bitrix24.MAX_EXTRA_FIELDS)
    status_map: dict[str, str] = Field(default_factory=dict)
    stage_map: dict[str, str] = Field(default_factory=dict)
    field_map: dict[str, dict[str, str]] = Field(default_factory=dict)  # "lead" | "deal" -> {capture: field}
    add_comment: bool = True
    log_calls: bool = True
    attach_transcript: bool = True
    call_user_id: str = Field(default="", max_length=12)
    task_outcomes: list[str] = Field(default_factory=list)
    task_responsible: str = Field(default="", max_length=12)
    create_deal: bool = False
    deal_category: str = Field(default="0", max_length=12)
    deal_stage: str = Field(default="", max_length=60)
    add_other_leads: bool = True
    event_token: str = Field(default="", max_length=200)  # "" = keep the saved one
    clear_event_token: bool = False

    @field_validator("status_map", "stage_map")
    @classmethod
    def _outcomes(cls, v: dict[str, str]) -> dict[str, str]:
        return {k: s for k, s in v.items() if k in (*OUTCOMES, "unreachable") and s}

    @field_validator("task_outcomes")
    @classmethod
    def _task_outcomes(cls, v: list[str]) -> list[str]:
        return [k for k in OUTCOMES if k in v]

    @field_validator("call_user_id", "task_responsible", "category_id", "deal_category")
    @classmethod
    def _ids(cls, v: str) -> str:
        return v if v.isdigit() else ""


class SlackSettings(BaseModel):
    channel: str = Field(default="", max_length=30)
    post_answered: bool = True
    outcomes: list[str] = Field(default_factory=lambda: list(OUTCOMES))
    post_unanswered: Literal["never", "final", "every"] = "final"
    directions: list[str] = Field(default_factory=lambda: list(slack.DIRECTIONS))
    agent_ids: list[str] = Field(default_factory=list, max_length=200)
    routes: dict[str, str] = Field(default_factory=dict)
    hot_outcomes: list[str] = Field(default_factory=lambda: list(slack.DEFAULTS["hot_outcomes"]))
    mentions: list[str] = Field(default_factory=list, max_length=20)
    dm_users: list[str] = Field(default_factory=list, max_length=20)
    show_fields: bool = True
    transcript: bool = False
    buttons: bool = True
    mask_phone: bool = False
    campaign_updates: bool = True
    alerts: bool = True
    alerts_channel: str = Field(default="", max_length=30)
    digest: bool = False
    digest_time: str = "19:00"
    digest_channel: str = Field(default="", max_length=30)
    slash_calls: bool = False
    call_agent_id: str = Field(default="", max_length=40)
    call_line_id: str = Field(default="", max_length=40)

    @field_validator("outcomes", "hot_outcomes")
    @classmethod
    def _outcomes(cls, v: list[str]) -> list[str]:
        return [k for k in OUTCOMES if k in v]

    @field_validator("directions")
    @classmethod
    def _directions(cls, v: list[str]) -> list[str]:
        return [d for d in slack.DIRECTIONS if d in v]

    @field_validator("routes")
    @classmethod
    def _routes(cls, v: dict[str, str]) -> dict[str, str]:
        return {k: c for k, c in v.items() if k in (*OUTCOMES, "missed") and c}

    @field_validator("mentions")
    @classmethod
    def _mentions(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(m for m in v if m in slack.SPECIAL_MENTIONS or slack.USER_ID.match(m) or slack.GROUP_ID.match(m)))

    @field_validator("dm_users")
    @classmethod
    def _people(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(u for u in v if slack.USER_ID.match(u)))

    @field_validator("digest_time")
    @classmethod
    def _time(cls, v: str) -> str:
        if not _TIME.match(v):
            raise ValueError("Times are HH:MM, e.g. 19:00")
        return v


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
    except (zoho.ZohoError, google.GoogleError, calendly.CalendlyError, hubspot.HubSpotError, salesforce.SalesforceError, bitrix24.BitrixError, bitrix24.RecordGone, slack.SlackError, slack.SlackRefused) as e:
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
    elif integration.provider == "slack":
        new = await _slack_settings(db, integration, SlackSettings.model_validate(body))
    elif integration.provider == "bitrix24":
        new = await _bitrix_settings(db, integration, BitrixSettings.model_validate(body))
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


async def _bitrix_settings(db: Session, integration: Integration, parsed: BitrixSettings) -> dict:
    """Check the Bitrix24 settings against the portal (statuses, pipeline stages, fields) and work
    out what else changes: another source or pipeline starts the import afresh."""
    current = integration.settings or {}
    with _provider_errors(db, integration):
        lead_statuses = {st["value"] for st in await bitrix24.statuses(integration, "STATUS")}
        lines = {p["id"]: p for p in await bitrix24.pipelines(integration)}
        lead_fields = {f["name"]: f for f in await bitrix24.fields(integration, "lead")}
        deal_fields = {f["name"]: f for f in await bitrix24.fields(integration, "deal")} if parsed.source == "deals" or parsed.create_deal else {}
    new = parsed.model_dump(exclude={"event_token", "clear_event_token"})
    new["status_map"] = {k: v for k, v in parsed.status_map.items() if v in lead_statuses}
    new["new_statuses"] = [st for st in parsed.new_statuses if st in lead_statuses]
    if parsed.source == "deals":
        line = lines.get(parsed.category_id or "0")
        if line is None:
            raise HTTPException(422, "Choose the deal pipeline whose deals get called.")
        stages = {st["value"] for st in line["stages"]}
        new["category_name"] = line["name"]
        new["new_stages"] = [st for st in parsed.new_stages if st in stages]
        new["stage_map"] = {k: v for k, v in parsed.stage_map.items() if v in stages}
        if not new["new_stages"]:
            raise HTTPException(422, "Choose at least one deal stage that means “call this deal”.")
    else:
        new["category_id"], new["category_name"], new["new_stages"], new["stage_map"] = current.get("category_id", "0"), "", current.get("new_stages", []), {}
        if not new["new_statuses"]:
            raise HTTPException(422, "Choose at least one lead status that means “call this lead”.")
    readable = lead_fields if parsed.source == "leads" else deal_fields
    new["extra_fields"] = [f for f in parsed.extra_fields if f in readable]
    field_map: dict[str, dict[str, str]] = {}
    types: dict[str, str] = {}
    for entity, known in (("lead", lead_fields), ("deal", deal_fields)):
        chosen = {k: v for k, v in (parsed.field_map.get(entity) or {}).items() if v in known and known[v]["writable"]}
        if chosen:
            field_map[entity] = chosen
            types.update({v: known[v]["type"] for v in chosen.values()})
    new["field_map"], new["field_types"] = field_map, types
    if parsed.create_deal:
        line = lines.get(parsed.deal_category or "0")
        if line is None or not any(st["value"] == parsed.deal_stage for st in line["stages"]):
            raise HTTPException(422, "Choose the pipeline and stage for new deals.")
    if (parsed.source, new["category_id"]) != (current.get("source", "leads"), current.get("category_id", "0")):
        integration.sync_cursor = ""  # another source: read it from the start
        integration.last_sync_at = None
    elif new["extra_fields"] != current.get("extra_fields", []):
        integration.sync_cursor = ""  # fetch the newly chosen fields for every record
    if parsed.event_token.strip() or parsed.clear_event_token:
        stored = crypto.decrypt(integration.secrets)
        if parsed.clear_event_token:
            stored.pop("event_token", None)
        else:
            stored["event_token"] = parsed.event_token.strip()
        integration.secrets = crypto.encrypt(stored)
    return new


@router.post("/api/integrations/bitrix24/event/{integration_id}")
async def bitrix24_event(integration_id: str, request: Request, db: Session = Depends(get_session)):
    """A Bitrix24 outbound webhook (the client's own) says a lead or deal was added or changed. The
    request must carry the application token the client pasted in VoicePilot; the import then runs
    within about 20 seconds."""
    raw = await request.body()
    if "json" in request.headers.get("content-type", ""):
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            data = {}
        token = str(((data.get("auth") or {}) if isinstance(data, dict) else {}).get("application_token", ""))
    else:
        token = _form(raw).get("auth[application_token]", "")
    integration = db.get(Integration, integration_id)
    if integration is None or integration.provider != "bitrix24" or not bitrix24.valid_event(integration, token):
        raise HTTPException(401, "Unknown webhook or wrong application token")
    if integration.status == "connected":
        bitrix24.sync_soon(db, integration)
        db.commit()
    return {"ok": True}


async def _slack_settings(db: Session, integration: Integration, parsed: SlackSettings) -> dict:
    """Check the Slack settings against the workspace (channels VoicePilot can post in) and the
    client's own agents and numbers, and join the chosen public channels."""
    if not parsed.channel:
        raise HTTPException(422, "Choose the channel VoicePilot posts to.")
    with _provider_errors(db, integration):
        found = {c["id"]: c for c in await slack.channels(db, integration)}
    new = parsed.model_dump()
    chosen = {parsed.channel, parsed.alerts_channel, parsed.digest_channel, *parsed.routes.values()} - {""}
    for cid in chosen:
        c = found.get(cid)
        if c is None:
            raise HTTPException(422, "A chosen Slack channel wasn't found. It may be archived, or private without VoicePilot in it. Choose again.")
        if c["private"] and not c["member"]:
            raise HTTPException(422, f"VoicePilot isn't in #{c['name']}. Type /invite @VoicePilot in that channel, then save again.")
    new["channel_name"] = found[parsed.channel]["name"]
    new["agent_ids"] = _own_agents(db, integration, parsed.agent_ids)
    if parsed.call_agent_id and not _own_agents(db, integration, [parsed.call_agent_id]):
        new["call_agent_id"] = ""
    line = db.get(PhoneLine, parsed.call_line_id) if parsed.call_line_id else None
    if line is None or line.client_id != integration.client_id:
        new["call_line_id"] = ""
    if parsed.slash_calls and not (new["call_agent_id"] and new["call_line_id"]):
        raise HTTPException(422, "Choose the agent and phone number for calls started from Slack.")
    if (parsed.digest, parsed.digest_time) != ((integration.settings or {}).get("digest"), (integration.settings or {}).get("digest_time")):
        new["digest_last"] = ""  # a new time today still posts today
        if parsed.digest and now().astimezone(google.IST).strftime("%H:%M") >= parsed.digest_time:
            new["digest_last"] = now().astimezone(google.IST).date().isoformat()  # starts tomorrow
    for cid in chosen:
        if not found[cid]["private"] and not found[cid]["member"]:
            await slack.join(db, integration, cid)
    integration.last_error = ""
    return new


@router.post("/api/integrations/{integration_id}/test")
async def send_test(integration_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    """Slack: post a sample message to the chosen channel now."""
    integration = _integration_or_404(db, integration_id, who)
    if integration.provider != "slack":
        raise HTTPException(400, "Only Slack can send a test message.")
    try:
        with _provider_errors(db, integration):
            message = await slack.send_test(db, integration)
    except LookupError as e:
        raise HTTPException(422, str(e)) from e
    return {"message": message, "integration": integration_out(integration)}


async def _slack_body(request: Request) -> bytes:
    body = await request.body()
    if not slack.valid_signature(body, request.headers.get("x-slack-request-timestamp", ""), request.headers.get("x-slack-signature", "")):
        raise HTTPException(401, "Invalid signature")
    return body


def _form(body: bytes) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}


@router.post("/api/integrations/slack/interactive")
async def slack_interactive(request: Request, db: Session = Depends(get_session)):
    """Buttons on VoicePilot's Slack messages. Answered at once; the work happens right after."""
    body = await _slack_body(request)
    try:
        payload = json.loads(_form(body).get("payload", "{}"))
    except ValueError:
        return Response(status_code=200)
    if payload.get("type") != "block_actions":
        return Response(status_code=200)
    teams = {(payload.get("team") or {}).get("id", ""), (payload.get("enterprise") or {}).get("id", "") if payload.get("enterprise") else ""}
    user = (payload.get("user") or {}).get("id", "")
    channel = (payload.get("channel") or {}).get("id", "") or (payload.get("container") or {}).get("channel_id", "")
    thread_ts = (payload.get("message") or {}).get("ts", "") or (payload.get("container") or {}).get("message_ts", "")
    response_url = payload.get("response_url", "")
    for action in payload.get("actions") or []:
        action_id, value = action.get("action_id", ""), action.get("value", "")
        if action_id == "vp_open" or not value:
            continue  # a link button: Slack opens it
        integration = _slack_owner(db, teams, action_id, value)
        if integration is None:
            await slack.respond(response_url, "This VoicePilot item isn't available any more.")
            continue
        if action_id == "vp_call_back":
            slack.in_background(slack.call_back(integration.id, value, user, channel, thread_ts, response_url))
        elif action_id == "vp_dnc":
            slack.in_background(slack.mark_dnc(integration.id, value, user, channel, thread_ts, response_url))
        elif action_id == "vp_call_lead":
            slack.in_background(slack.call_lead(integration.id, value, user, response_url))
    return Response(status_code=200)


def _slack_owner(db: Session, teams: set[str], action_id: str, value: str) -> Integration | None:
    """The connection the clicked item belongs to: same Slack workspace and same VoicePilot client."""
    if action_id == "vp_call_back":
        call = db.get(CallSession, value)
        agent = db.get(Agent, call.agent_id) if call else None
        client_id = agent.client_id if agent else None
    else:
        lead = db.get(Lead, value)
        client_id = lead.client_id if lead else None
    return next((i for i in slack.workspaces(db, teams) if i.client_id == client_id and i.status == "connected"), None)


@router.post("/api/integrations/slack/commands")
async def slack_command(request: Request, db: Session = Depends(get_session)):
    """/voicepilot in Slack."""
    form = _form(await _slack_body(request))
    found = [i for i in slack.workspaces(db, {form.get("team_id", ""), form.get("enterprise_id", "")}) if i.status == "connected"]
    if not found:
        return {"response_type": "ephemeral", "text": "This Slack workspace isn't connected to VoicePilot any more. Connect it again from VoicePilot → Integrations."}
    if len({i.client_id for i in found}) > 1:
        return {"response_type": "ephemeral", "text": "This Slack workspace is connected to more than one VoicePilot account, so /voicepilot can't tell which one you mean. Disconnect it from the account you don't use."}
    try:
        return await slack.command(db, found[0], form.get("text", ""), form.get("user_id", ""), form.get("response_url", ""))
    except Exception as e:
        logger.warning(f"/voicepilot failed: {e!r}")
        return {"response_type": "ephemeral", "text": "Something went wrong. Try again in a minute."}


@router.post("/api/integrations/slack/events")
async def slack_events(request: Request, db: Session = Depends(get_session)):
    """Slack's Events API: the URL check, and VoicePilot being removed from a workspace."""
    body = await _slack_body(request)
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        return Response(status_code=200)
    if data.get("type") == "url_verification":
        return {"challenge": data.get("challenge", "")}
    event = data.get("event") or {}
    if data.get("type") == "event_callback" and event.get("type") in ("app_uninstalled", "tokens_revoked"):
        if event.get("type") == "tokens_revoked" and not (event.get("tokens") or {}).get("bot"):
            return Response(status_code=200)  # only someone's user token: the bot still works
        slack.removed_from_workspace(db, {data.get("team_id", ""), data.get("enterprise_id") or ""})
    return Response(status_code=200)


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
        if integration.provider == "slack":
            return await slack.options(db, integration)
        if integration.provider == "bitrix24":
            return await bitrix24.options(integration)
        sid = google.spreadsheet_id(spreadsheet) if spreadsheet else integration.settings.get("spreadsheet_id")
        if not sid:
            return {"title": "", "tabs": [], "tab": "", "headers": []}
        return {"spreadsheet_id": sid, **await google.sheet_info(db, integration, sid, tab or integration.settings.get("tab", ""))}


@router.post("/api/integrations/{integration_id}/sync")
async def sync(integration_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    integration = _integration_or_404(db, integration_id, who)
    if integration.provider in ("google_calendar", "calendly", "slack"):
        raise HTTPException(400, f"{PROVIDERS[integration.provider]['name']} doesn't import anything.")
    try:
        result = await sync_now(db, integration)
    except ReconnectNeeded as e:
        raise HTTPException(409, str(e)) from e
    except Exception as e:
        raise HTTPException(422, str(e)[:300]) from e
    return {"result": result, "integration": integration_out(integration)}


@router.get("/api/integrations/{integration_id}/activity")
def activity(integration_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    """Recent write-backs (call results sent to the CRM or sheet) or Slack posts."""
    integration = _integration_or_404(db, integration_id, who)
    jobs = db.exec(select(SyncJob).where(SyncJob.integration_id == integration.id).order_by(SyncJob.created_at.desc()).limit(30)).all()
    leads = {x.id: x for x in db.exec(select(Lead).where(Lead.id.in_([j.lead_id for j in jobs]))).all()} if jobs else {}
    titles = {"campaign": "Campaign update", "alert": "Integration alert", "digest": "Daily summary"}

    def title(j: SyncJob) -> str:
        if j.lead_id in leads:
            return display_name(leads[j.lead_id])
        if j.kind in titles:
            return titles[j.kind]
        call = db.get(CallSession, j.call_id) if j.call_id else None
        return call.phone_number if call and not j.lead_id else "Deleted lead"

    return [{**{k: v for k, v in j.model_dump().items() if k != "progress"}, "lead_name": title(j)} for j in jobs]

