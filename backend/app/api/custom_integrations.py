"""Integrations → Custom tools and Webhooks: connect any app, not only the built-in ones.

Custom tools (app.integrations.custom_tools): the client's own APIs that agents call during calls,
each with the agents allowed to use it, and a "Try it" request before saving.

Webhooks (app.integrations.webhooks):
- incoming: URLs with a secret token that other apps POST leads to. The public endpoint is
  /api/hooks/<token> (outside the sign-in; trusted only with the token in the URL);
- outgoing: the client's URLs that call results, missed calls, bookings and campaign updates are
  sent to, signed with each webhook's secret, with a delivery log, test events and resend.

Every route checks that the record is the signed-in client's own (404 otherwise).
"""

import json
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from loguru import logger
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from sqlalchemy import delete, func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.api.deps import client_or_404
from app.core import crypto, netguard
from app.core.db import Agent, CustomTool, IncomingWebhook, OutgoingWebhook, WebhookDelivery, get_session
from app.core.security import Principal, principal
from app.integrations import custom_tools, webhooks
from app.integrations.custom_tools import ToolError, ToolHeader, ToolIn
from app.outreach.leads import now

router = APIRouter(tags=["custom integrations"])


def _own_agents(db: Session, client_id: str, agent_ids: list[str]) -> list[str]:
    mine = {a.id for a in db.exec(select(Agent).where(Agent.client_id == client_id)).all()}
    return [a for a in dict.fromkeys(agent_ids) if a in mine]


def _validation_message(e: ValidationError) -> str:
    first = e.errors()[0]
    where = ".".join(str(x) for x in first.get("loc", ()) if not isinstance(x, int))
    message = str(first.get("msg", "Invalid value")).removeprefix("Value error, ")
    return f"{message} ({where})" if where and "(" not in message else message


async def _check_url(url: str, *, allow_demo: bool = False) -> None:
    """Refuse a URL that points at this server or a private network, up front."""
    if "{{" in url.split("?", 1)[0].split("://", 1)[-1].split("/", 1)[0]:
        raise HTTPException(422, "The server name in the URL can't contain {{placeholders}}.")
    probe = custom_tools._PLACEHOLDER.sub("x", url)
    try:
        await netguard.check_public_url(probe, allow_demo=allow_demo)
    except netguard.UnsafeUrl as e:
        raise HTTPException(422, str(e)) from e


# ================================================================ custom tools


def _tool_or_404(db: Session, tool_id: str, who: Principal) -> CustomTool:
    tool = db.get(CustomTool, tool_id)
    if tool is None or not (who.is_admin or who.client_id == tool.client_id):
        raise HTTPException(404, "Tool not found")
    return tool


def _parse_tool(body: dict) -> ToolIn:
    try:
        return ToolIn.model_validate(body)
    except ValidationError as e:
        raise HTTPException(422, _validation_message(e)) from e


async def _save_tool(db: Session, tool: CustomTool, data: ToolIn) -> dict:
    await _check_url(data.url, allow_demo=True)
    data.agent_ids = _own_agents(db, tool.client_id, data.agent_ids)
    if not data.all_agents and not data.agent_ids:
        raise HTTPException(422, "Choose at least one agent, or let all agents use the tool.")
    taken = db.exec(select(CustomTool.id).where(CustomTool.client_id == tool.client_id, CustomTool.name == data.name, CustomTool.id != tool.id)).first()
    if taken:
        raise HTTPException(409, f"You already have a tool called {data.name}. Choose another name.")
    try:
        custom_tools.store(tool, data)
    except ToolError as e:
        raise HTTPException(422, str(e)) from e
    if tool.url != data.url or not tool.enabled:
        tool.last_status, tool.last_error = "", ""
    db.add(tool)
    try:
        db.commit()
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(409, f"You already have a tool called {data.name}. Choose another name.") from e
    db.refresh(tool)
    return custom_tools.tool_out(tool)


@router.get("/api/clients/{client_id}/tools")
def list_tools(client_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    client_or_404(db, who, client_id)
    tools = db.exec(select(CustomTool).where(CustomTool.client_id == client_id).order_by(CustomTool.created_at)).all()
    return [custom_tools.tool_out(t) for t in tools]


@router.post("/api/clients/{client_id}/tools", status_code=201)
async def add_tool(client_id: str, body: dict, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    client_or_404(db, who, client_id)
    data = _parse_tool(body)
    count = db.exec(select(func.count()).select_from(CustomTool).where(CustomTool.client_id == client_id)).one()
    if count >= custom_tools.MAX_TOOLS_PER_CLIENT:
        raise HTTPException(422, f"You can have up to {custom_tools.MAX_TOOLS_PER_CLIENT} tools. Delete one you no longer use first.")
    return await _save_tool(db, CustomTool(client_id=client_id, name=data.name), data)


@router.put("/api/tools/{tool_id}")
async def update_tool(tool_id: str, body: dict, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    tool = _tool_or_404(db, tool_id, who)
    return await _save_tool(db, tool, _parse_tool(body))


@router.delete("/api/tools/{tool_id}", status_code=204)
def delete_tool(tool_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    db.delete(_tool_or_404(db, tool_id, who))
    db.commit()


class ToolTestIn(BaseModel):
    tool: dict
    tool_id: str = ""  # a saved tool: its secret header values are used for headers left blank
    arguments: dict = Field(default_factory=dict)


@router.post("/api/clients/{client_id}/tools/test")
async def test_tool(client_id: str, body: ToolTestIn, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    """Send the tool's request once with the given details (saved or not), and show what came back
    and what the agent would get. Nothing is saved."""
    client_or_404(db, who, client_id)
    draft = {"description": "Test", "all_agents": True, **body.tool}
    draft["name"] = str(draft.get("name") or "").strip() or "test_tool"
    data = _parse_tool(draft)
    saved = None
    if body.tool_id:
        saved = db.get(CustomTool, body.tool_id)
        if saved is None or saved.client_id != client_id:
            raise HTTPException(404, "Tool not found")
    definition, secrets = custom_tools.draft_definition(data, saved)
    if missing := [h.name for h in data.headers if h.secret and not secrets.get(h.name.lower())]:
        raise HTTPException(422, f"Enter a value for the {missing[0]} header.")
    await _check_url(data.url, allow_demo=True)
    ctx = custom_tools.CallContext(call_id="test", agent_id="", variables={"phone": "+919876543210", "name": "Test Caller", "first_name": "Test", "last_name": "Caller"})
    outcome = await custom_tools.execute(definition, secrets, body.arguments, ctx)
    return {
        "ok": outcome.ok,
        "error": outcome.error,
        "status_code": outcome.status_code,
        "duration_ms": outcome.duration_ms,
        "request": outcome.request,
        "content_type": outcome.content_type,
        "response_text": outcome.response_text,
        "result": outcome.result,
    }


# ================================================================ webhooks


class HeaderRows(BaseModel):
    headers: list[ToolHeader] = Field(default_factory=list, max_length=20)

    @field_validator("headers", mode="before")
    @classmethod
    def _drop_blank(cls, rows):
        if isinstance(rows, list):
            return [r for r in rows if not isinstance(r, dict) or str(r.get("name", "")).strip()]
        return rows


class IncomingIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    mapping: dict[str, str] = Field(default_factory=dict)
    update_existing: bool = True
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip() or "Incoming leads"

    @field_validator("mapping")
    @classmethod
    def _known(cls, mapping: dict[str, str]) -> dict[str, str]:
        out = {}
        for key, path in mapping.items():
            if key not in webhooks.MAPPABLE:
                raise ValueError(f"Unknown lead detail: {key}")
            path = path.strip()[:200]
            if path:
                out[key] = path
        return out


class OutgoingIn(HeaderRows):
    name: str = Field(min_length=1, max_length=80)
    url: str = Field(min_length=10, max_length=2000)
    events: list[str] = Field(min_length=1, max_length=20)
    all_agents: bool = True
    agent_ids: list[str] = Field(default_factory=list, max_length=200)
    include_transcript: bool = True
    enabled: bool = True

    @field_validator("url")
    @classmethod
    def _https(cls, url: str) -> str:
        url = url.strip()
        if not (url.lower().startswith("https://") or (netguard.ALLOW_PRIVATE_URLS and url.lower().startswith("http://"))):
            raise ValueError("Use an https:// URL, so call details are encrypted on the way")
        if any(c.isspace() for c in url) or "{{" in url:
            raise ValueError("The URL can't contain spaces or {{placeholders}}")
        return url

    @field_validator("events")
    @classmethod
    def _events(cls, events: list[str]) -> list[str]:
        unknown = [e for e in events if e not in webhooks.EVENTS]
        if unknown:
            raise ValueError(f"Unknown event: {unknown[0]}")
        return list(dict.fromkeys(events))

    @model_validator(mode="after")
    def _agents(self) -> "OutgoingIn":
        names = [h.name.lower() for h in self.headers]
        if len(names) != len(set(names)):
            raise ValueError("Each header can only be added once")
        if any(n.startswith("x-voicepilot-") or n in custom_tools.FORBIDDEN_HEADERS or n == "user-agent" for n in names):
            raise ValueError("That header is set by VoicePilot. Remove it.")
        if not self.all_agents and not self.agent_ids:
            raise ValueError("Choose at least one agent, or send events from all agents")
        return self


def incoming_out(hook: IncomingWebhook) -> dict:
    data = hook.model_dump(exclude={"secrets", "token_hash"})
    data["url"] = webhooks.incoming_url(hook)
    return data


def outgoing_out(hook: OutgoingWebhook) -> dict:
    saved = crypto.decrypt(hook.secrets).get("headers") or {}
    data = hook.model_dump(exclude={"secrets"})
    data["headers"] = [
        {"name": h["name"], "value": "" if h.get("secret") else h.get("value", ""), "secret": bool(h.get("secret")), "has_value": bool(saved.get(h["name"].lower())) if h.get("secret") else bool(h.get("value"))}
        for h in hook.headers or []
    ]
    return data


def delivery_out(d: WebhookDelivery) -> dict:
    return d.model_dump(exclude={"dedupe_key"})


def _incoming_or_404(db: Session, hook_id: str, who: Principal) -> IncomingWebhook:
    hook = db.get(IncomingWebhook, hook_id)
    if hook is None or not (who.is_admin or who.client_id == hook.client_id):
        raise HTTPException(404, "Webhook not found")
    return hook


def _outgoing_or_404(db: Session, hook_id: str, who: Principal) -> OutgoingWebhook:
    hook = db.get(OutgoingWebhook, hook_id)
    if hook is None or not (who.is_admin or who.client_id == hook.client_id):
        raise HTTPException(404, "Webhook not found")
    return hook


def _too_many(db: Session, client_id: str) -> None:
    count = db.exec(select(func.count()).select_from(IncomingWebhook).where(IncomingWebhook.client_id == client_id)).one()
    count += db.exec(select(func.count()).select_from(OutgoingWebhook).where(OutgoingWebhook.client_id == client_id)).one()
    if count >= webhooks.MAX_WEBHOOKS_PER_CLIENT:
        raise HTTPException(422, f"You can have up to {webhooks.MAX_WEBHOOKS_PER_CLIENT} webhooks. Delete one you no longer use first.")


@router.get("/api/clients/{client_id}/webhooks")
def list_webhooks(client_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    client_or_404(db, who, client_id)
    incoming = db.exec(select(IncomingWebhook).where(IncomingWebhook.client_id == client_id).order_by(IncomingWebhook.created_at)).all()
    outgoing = db.exec(select(OutgoingWebhook).where(OutgoingWebhook.client_id == client_id).order_by(OutgoingWebhook.created_at)).all()
    return {
        "incoming": [incoming_out(h) for h in incoming],
        "outgoing": [outgoing_out(h) for h in outgoing],
        "events": [{"id": k, "label": v[0], "description": v[1]} for k, v in webhooks.EVENTS.items()],
        "default_events": webhooks.DEFAULT_EVENTS,
        "public_base": webhooks.base_url(),
    }


# ---------------------------------------------------------------- incoming


def _new_token(hook: IncomingWebhook) -> None:
    token = webhooks.new_secret("whin")
    hook.token_hash = webhooks.token_hash(token)
    hook.secrets = crypto.encrypt({"token": token})


@router.post("/api/clients/{client_id}/webhooks/incoming", status_code=201)
def add_incoming(client_id: str, body: IncomingIn, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    client_or_404(db, who, client_id)
    _too_many(db, client_id)
    hook = IncomingWebhook(client_id=client_id, name=body.name, mapping=body.mapping, update_existing=body.update_existing, enabled=body.enabled, token_hash="")
    _new_token(hook)
    db.add(hook)
    db.commit()
    db.refresh(hook)
    return incoming_out(hook)


@router.put("/api/webhooks/incoming/{hook_id}")
def update_incoming(hook_id: str, body: IncomingIn, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    hook = _incoming_or_404(db, hook_id, who)
    hook.name, hook.mapping, hook.update_existing, hook.enabled = body.name, body.mapping, body.update_existing, body.enabled
    hook.updated_at = now()
    db.add(hook)
    db.commit()
    db.refresh(hook)
    return incoming_out(hook)


@router.post("/api/webhooks/incoming/{hook_id}/rotate")
def rotate_incoming(hook_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    """A new URL: the old one stops working at once (e.g. it was shared by mistake)."""
    hook = _incoming_or_404(db, hook_id, who)
    _new_token(hook)
    hook.updated_at = now()
    db.add(hook)
    db.commit()
    db.refresh(hook)
    return incoming_out(hook)


@router.delete("/api/webhooks/incoming/{hook_id}", status_code=204)
def delete_incoming(hook_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    db.delete(_incoming_or_404(db, hook_id, who))
    db.commit()


async def _body(request: Request) -> tuple[object, bytes]:
    """The request's data (JSON, or a form as a flat dict) and its raw bytes."""
    if int(request.headers.get("content-length") or 0) > webhooks.MAX_BODY_BYTES:
        raise HTTPException(413, f"Send at most {webhooks.MAX_BODY_BYTES // 1024} KB per request.")
    raw = await request.body()
    if len(raw) > webhooks.MAX_BODY_BYTES:
        raise HTTPException(413, f"Send at most {webhooks.MAX_BODY_BYTES // 1024} KB per request.")
    ctype = request.headers.get("content-type", "").lower()
    if "multipart/form-data" in ctype:
        form = await request.form()
        return {k: v for k, v in form.multi_items() if isinstance(v, str)}, raw
    if "x-www-form-urlencoded" in ctype:
        pairs = parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=False)
        return {k: (v[0] if len(v) == 1 else v) for k, v in pairs.items()}, raw
    if not raw.strip():
        raise HTTPException(422, "The request has no body. Send the lead as JSON, e.g. {\"phone\": \"+919876543210\", \"name\": \"Asha\"}.")
    try:
        return json.loads(raw), raw
    except ValueError as e:
        raise HTTPException(422, "The body isn't valid JSON (or a form post).") from e


def _hook_for(db: Session, token: str) -> IncomingWebhook:
    hook = webhooks.find_incoming(db, token)
    if hook is None:
        raise HTTPException(404, "Unknown webhook URL. Copy it again from VoicePilot (Integrations → Webhooks).")
    if not hook.enabled:
        raise HTTPException(403, "This webhook URL is turned off in VoicePilot.")
    return hook


@router.get("/api/hooks/{token}")
def incoming_check(token: str, db: Session = Depends(get_session)):
    """Some apps check a webhook URL with a GET before using it."""
    hook = _hook_for(db, token)
    return {"ok": True, "name": hook.name, "message": "Send leads to this URL with POST (JSON or a form)."}


@router.post("/api/hooks/{token}")
async def incoming_receive(token: str, request: Request, db: Session = Depends(get_session)):
    """Leads from another app (public: trusted only with the token in the URL)."""
    hook = _hook_for(db, token)
    if webhooks.rate_limited(hook.id):
        raise HTTPException(429, f"Too many requests: at most {webhooks.RATE_LIMIT} a minute. Send several leads in one request instead.")
    try:
        data, raw = await _body(request)
    except HTTPException as e:
        hook.received += 1
        hook.last_received_at = now()
        hook.last_error = str(e.detail)[:300]
        hook.recent = [{"at": now().isoformat(), "ok": False, "created": 0, "updated": 0, "skipped": 0, "error": hook.last_error}, *(hook.recent or [])][: webhooks.RECENT]
        db.add(hook)
        db.commit()
        raise
    status, answer = webhooks.receive(db, hook, data, raw)
    return JSONResponse(answer, status_code=status)


# ---------------------------------------------------------------- outgoing


def _store_outgoing(db: Session, hook: OutgoingWebhook, body: OutgoingIn) -> None:
    stored = crypto.decrypt(hook.secrets)
    saved = stored.get("headers") or {}
    secrets: dict[str, str] = {}
    headers: list[dict] = []
    for h in body.headers:
        key = h.name.lower()
        if h.secret:
            value = h.value or saved.get(key, "")
            if not value:
                raise HTTPException(422, f"Enter a value for the {h.name} header.")
            secrets[key] = value
            headers.append({"name": h.name, "value": "", "secret": True})
        else:
            headers.append({"name": h.name, "value": h.value, "secret": False})
    agent_ids = _own_agents(db, hook.client_id, body.agent_ids)
    if not body.all_agents and not agent_ids:
        raise HTTPException(422, "Choose at least one agent, or send events from all agents.")
    hook.name, hook.url, hook.events = body.name.strip() or "My webhook", body.url, body.events
    hook.all_agents, hook.agent_ids = body.all_agents, [] if body.all_agents else agent_ids
    hook.include_transcript, hook.enabled = body.include_transcript, body.enabled
    hook.headers = headers
    hook.secrets = crypto.encrypt({"signing_secret": stored.get("signing_secret") or webhooks.new_secret("whsec"), "headers": secrets})
    hook.updated_at = now()


@router.post("/api/clients/{client_id}/webhooks/outgoing", status_code=201)
async def add_outgoing(client_id: str, body: OutgoingIn, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    client_or_404(db, who, client_id)
    _too_many(db, client_id)
    await _check_url(body.url)
    hook = OutgoingWebhook(client_id=client_id, name=body.name, url=body.url)
    _store_outgoing(db, hook, body)
    db.add(hook)
    db.commit()
    db.refresh(hook)
    return {**outgoing_out(hook), "signing_secret": crypto.decrypt(hook.secrets).get("signing_secret", "")}


@router.put("/api/webhooks/outgoing/{hook_id}")
async def update_outgoing(hook_id: str, body: OutgoingIn, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    hook = _outgoing_or_404(db, hook_id, who)
    await _check_url(body.url)
    changed_url = hook.url != body.url
    _store_outgoing(db, hook, body)
    if changed_url:
        hook.last_status, hook.last_error = "", ""
    db.add(hook)
    db.commit()
    db.refresh(hook)
    return outgoing_out(hook)


@router.delete("/api/webhooks/outgoing/{hook_id}", status_code=204)
def delete_outgoing(hook_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    hook = _outgoing_or_404(db, hook_id, who)
    db.exec(delete(WebhookDelivery).where(WebhookDelivery.webhook_id == hook.id))
    db.delete(hook)
    db.commit()


@router.post("/api/webhooks/outgoing/{hook_id}/secret")
def reveal_secret(hook_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    """The signing secret, to check signatures on the receiving side (POST, so it isn't cached)."""
    hook = _outgoing_or_404(db, hook_id, who)
    return {"signing_secret": crypto.decrypt(hook.secrets).get("signing_secret", "")}


@router.post("/api/webhooks/outgoing/{hook_id}/rotate")
def rotate_secret(hook_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    """A new signing secret: events from now on are signed with it."""
    hook = _outgoing_or_404(db, hook_id, who)
    stored = crypto.decrypt(hook.secrets)
    stored["signing_secret"] = webhooks.new_secret("whsec")
    hook.secrets = crypto.encrypt(stored)
    hook.updated_at = now()
    db.add(hook)
    db.commit()
    return {"signing_secret": stored["signing_secret"]}


class TestEventIn(BaseModel):
    event: str = "call.completed"


@router.post("/api/webhooks/outgoing/{hook_id}/test")
async def test_outgoing(hook_id: str, body: TestEventIn, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    """Send a sample event now (marked "test": true) and show what the client's server answered."""
    hook = _outgoing_or_404(db, hook_id, who)
    if body.event not in webhooks.EVENTS:
        raise HTTPException(422, "Unknown event")
    delivery = await webhooks.send_test(db, hook, body.event)
    return {"delivery": delivery_out(delivery), "webhook": outgoing_out(hook)}


@router.get("/api/webhooks/outgoing/{hook_id}/deliveries")
def list_deliveries(hook_id: str, status: str = "", who: Principal = Depends(principal), db: Session = Depends(get_session)):
    hook = _outgoing_or_404(db, hook_id, who)
    query = select(WebhookDelivery).where(WebhookDelivery.webhook_id == hook.id)
    if status in ("pending", "done", "failed"):
        query = query.where(WebhookDelivery.status == status)
    rows = db.exec(query.order_by(WebhookDelivery.created_at.desc()).limit(50)).all()
    counts = dict(db.exec(select(WebhookDelivery.status, func.count()).where(WebhookDelivery.webhook_id == hook.id).group_by(WebhookDelivery.status)).all())
    return {"items": [delivery_out(d) for d in rows], "counts": {s: counts.get(s, 0) for s in ("pending", "done", "failed")}}


@router.post("/api/webhook-deliveries/{delivery_id}/resend")
def resend_delivery(delivery_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    delivery = db.get(WebhookDelivery, delivery_id)
    if delivery is None or not (who.is_admin or who.client_id == delivery.client_id):
        raise HTTPException(404, "Delivery not found")
    if delivery.status == "pending" and delivery.attempts == 0:
        return delivery_out(delivery)
    hook = db.get(OutgoingWebhook, delivery.webhook_id)
    if hook is None:
        raise HTTPException(404, "Webhook not found")
    if not hook.enabled:
        raise HTTPException(422, "Turn the webhook on first.")
    webhooks.resend(db, delivery)
    logger.info(f"Webhook delivery {delivery.id} queued again by {who.email}")
    db.refresh(delivery)
    return delivery_out(delivery)
