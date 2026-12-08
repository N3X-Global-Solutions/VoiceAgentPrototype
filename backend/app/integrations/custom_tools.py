"""Custom tools: the client's own APIs that agents call during calls (Integrations → Custom tools),
for example "check an order's status".

A tool is one HTTP request (method, URL, headers). During the conversation the AI model fills in the
tool's parameters (the details the agent collects, e.g. order_id), and we send them:
  - inside the URL wherever it has {{order_id}} (URL-encoded), and
  - the rest as query parameters (GET, DELETE) or as a JSON body (POST, PUT, PATCH).
Other {{placeholders}} in the URL or header values come from the call: {{phone}} (the caller's or
called number), {{name}}, {{first_name}}, {{last_name}}, {{email}}, the lead's custom fields,
{{call_id}} and {{agent_id}}. {{name|fallback}} works as in prompts.

What comes back goes to the AI model, cut to MAX_RESULT_CHARS (it is re-sent every turn). Only public
URLs are called (app.core.netguard), redirects aren't followed, and at most MAX_RESPONSE_BYTES of an
answer is read.

The client chooses which agents may use each tool (all_agents / agent_ids) and can turn a tool off.
Header values marked secret are encrypted at rest and never sent back to the browser.

Tools used to live in each agent's config ("tools"); migrate_agent_tools() moves those here once.
"""

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import quote

import httpx
from loguru import logger
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlmodel import Session, select

from app.core import crypto, netguard
from app.core.db import Agent, CustomTool, Lead, engine
from app.outreach.builtin_tools import BuiltinTool
from app.outreach.knowledge import SEARCH_TOOL
from app.outreach.leads import lead_variables, now

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
BODY_METHODS = ("POST", "PUT", "PATCH")
PARAM_TYPES = ("string", "number", "integer", "boolean")
# Names the agent already uses for its own tools.
RESERVED_NAMES = {"end_call", SEARCH_TOOL, "check_availability", "book_appointment"}
NAME_PATTERN = r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$"
HEADER_PATTERN = r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,100}$"  # an HTTP header name (RFC 9110 token)
FORBIDDEN_HEADERS = {"host", "content-length", "transfer-encoding", "connection", "content-type"}
MAX_TOOLS_PER_CLIENT = 50
MAX_RESULT_CHARS = 4000  # what the AI model gets back
MAX_RESPONSE_BYTES = 256 * 1024  # what we read from the client's server
TEST_RESPONSE_CHARS = 20000  # what the "Try it" panel shows
USER_AGENT = "VoicePilot-Tools/1.0"
_PLACEHOLDER = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:\|([^}]*))?\}\}")
# Header names whose values are secret, for tools moved from agents' configs.
_SECRET_HINTS = ("auth", "token", "key", "secret", "password", "cookie", "signature", "session")


class ToolError(ValueError):
    """A tool definition that can't be saved, with a message for the client."""


# ---------------------------------------------------------------- definitions


class ToolParam(BaseModel):
    """A detail the agent collects from the caller and sends, e.g. order_id."""

    name: str = Field(pattern=NAME_PATTERN)
    type: Literal["string", "number", "integer", "boolean"] = "string"
    description: str = Field(default="", max_length=300)
    required: bool = True
    enum: list[str] = Field(default_factory=list, max_length=30)  # allowed values, if only some are

    @field_validator("enum")
    @classmethod
    def _clean_enum(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(v.strip()[:100] for v in values if v.strip()))


class ToolHeader(BaseModel):
    name: str = Field(pattern=HEADER_PATTERN)
    value: str = Field(default="", max_length=4000)  # blank for a saved secret = keep it
    secret: bool = False

    @field_validator("value")
    @classmethod
    def _one_line(cls, value: str) -> str:
        if "\n" in value or "\r" in value:
            raise ValueError("Header values must be on one line")
        return value.strip()


class ToolIn(BaseModel):
    name: str = Field(pattern=NAME_PATTERN)
    description: str = Field(min_length=1, max_length=1000)
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "POST"
    url: str = Field(min_length=8, max_length=2000)
    headers: list[ToolHeader] = Field(default_factory=list, max_length=20)
    parameters: list[ToolParam] = Field(default_factory=list, max_length=20)
    timeout_secs: float = Field(default=8.0, ge=1, le=30)
    wait_message: str = Field(default="", max_length=200)
    enabled: bool = True
    all_agents: bool = True
    agent_ids: list[str] = Field(default_factory=list, max_length=200)

    @field_validator("headers", "parameters", mode="before")
    @classmethod
    def _drop_blank_rows(cls, rows):
        """Rows left empty in the editor are ignored rather than rejected."""
        if isinstance(rows, list):
            return [r for r in rows if not isinstance(r, dict) or str(r.get("name", "")).strip()]
        return rows

    @field_validator("url")
    @classmethod
    def _http_url(cls, url: str) -> str:
        url = url.strip()
        if not re.match(r"^https?://[^\s/?#]+", url, re.IGNORECASE):
            raise ValueError("The URL must start with https:// (or http://) and a server name")
        if any(c.isspace() for c in url):
            raise ValueError("The URL can't contain spaces")
        return url

    @field_validator("description", "wait_message")
    @classmethod
    def _strip(cls, text: str) -> str:
        return text.strip()

    @model_validator(mode="after")
    def _consistent(self) -> "ToolIn":
        if self.name in RESERVED_NAMES:
            raise ValueError(f"“{self.name}” is used by the agent itself. Choose another name.")
        names = [p.name for p in self.parameters]
        if len(names) != len(set(names)):
            raise ValueError("Each detail the agent collects needs a different name")
        headers = [h.name.lower() for h in self.headers]
        if len(headers) != len(set(headers)):
            raise ValueError("Each header can only be added once")
        if bad := sorted(set(headers) & FORBIDDEN_HEADERS):
            raise ValueError(f"The {bad[0]} header is set automatically. Remove it.")
        if not self.all_agents and not self.agent_ids:
            raise ValueError("Choose at least one agent, or let all agents use the tool")
        return self


def _looks_secret(header: str) -> bool:
    lowered = header.lower()
    return any(hint in lowered for hint in _SECRET_HINTS)


def store(tool: CustomTool, data: ToolIn) -> None:
    """Copy a checked definition onto the row. A secret header sent blank keeps its saved value."""
    saved = crypto.decrypt(tool.secrets)
    secrets: dict[str, str] = {}
    headers: list[dict] = []
    for h in data.headers:
        key = h.name.lower()
        if h.secret:
            value = h.value or saved.get(key, "")
            if not value:
                raise ToolError(f"Enter a value for the {h.name} header.")
            secrets[key] = value
            headers.append({"name": h.name, "value": "", "secret": True})
        else:
            headers.append({"name": h.name, "value": h.value, "secret": False})
    tool.name = data.name
    tool.description = data.description
    tool.method = data.method
    tool.url = data.url
    tool.headers = headers
    tool.secrets = crypto.encrypt(secrets)
    tool.parameters = [p.model_dump() for p in data.parameters]
    tool.timeout_secs = data.timeout_secs
    tool.wait_message = data.wait_message
    tool.enabled = data.enabled
    tool.all_agents = data.all_agents
    tool.agent_ids = [] if data.all_agents else list(dict.fromkeys(data.agent_ids))
    tool.updated_at = now()


def tool_out(tool: CustomTool) -> dict:
    """The tool for the browser: secret header values are never included, only whether one is set."""
    saved = crypto.decrypt(tool.secrets)
    data = tool.model_dump(exclude={"secrets"})
    data["headers"] = [
        {"name": h["name"], "value": "" if h.get("secret") else h.get("value", ""), "secret": bool(h.get("secret")), "has_value": bool(saved.get(h["name"].lower())) if h.get("secret") else bool(h.get("value"))}
        for h in tool.headers or []
    ]
    return data


def definition(tool: CustomTool) -> dict:
    """A plain snapshot of what's needed to call the tool (taken when a call starts)."""
    return {
        "id": tool.id,
        "name": tool.name,
        "method": tool.method,
        "url": tool.url,
        "headers": list(tool.headers or []),
        "parameters": list(tool.parameters or []),
        "timeout_secs": tool.timeout_secs,
    }


def draft_definition(data: ToolIn, saved: CustomTool | None) -> tuple[dict, dict]:
    """(definition, secrets) for testing a tool that may not be saved yet. Blank secret headers use
    the saved tool's values."""
    old = crypto.decrypt(saved.secrets) if saved is not None else {}
    secrets = {h.name.lower(): (h.value or old.get(h.name.lower(), "")) for h in data.headers if h.secret}
    return (
        {
            "id": saved.id if saved else "",
            "name": data.name,
            "method": data.method,
            "url": data.url,
            "headers": [{"name": h.name, "value": "" if h.secret else h.value, "secret": h.secret} for h in data.headers],
            "parameters": [p.model_dump() for p in data.parameters],
            "timeout_secs": data.timeout_secs,
        },
        secrets,
    )


def schema(parameters: list[dict]) -> tuple[dict, list[str]]:
    """(JSON Schema properties, required names) for the AI model."""
    properties: dict[str, dict] = {}
    required: list[str] = []
    for p in parameters:
        prop: dict = {"type": p.get("type") or "string"}
        if p.get("description"):
            prop["description"] = p["description"]
        if p.get("enum"):
            prop["enum"] = list(p["enum"])
        properties[p["name"]] = prop
        if p.get("required", True):
            required.append(p["name"])
    return properties, required


# ---------------------------------------------------------------- calling a tool


@dataclass
class CallContext:
    """What we know about the conversation the tool is used in."""

    call_id: str = ""
    agent_id: str = ""
    variables: dict[str, str] = field(default_factory=dict)  # the lead's details, call_id, agent_id


def _coerce(value, kind: str):
    """The AI model sometimes sends "3" for a number, 42 for text, or "yes" for a boolean."""
    try:
        if kind == "string" and isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
        if kind == "integer" and not isinstance(value, bool):
            return int(float(value))
        if kind == "number" and not isinstance(value, bool):
            number = float(value)
            return int(number) if number.is_integer() and "." not in str(value) else number
        if kind == "boolean" and not isinstance(value, bool):
            return str(value).strip().lower() in ("true", "yes", "1", "y")
    except (TypeError, ValueError):
        pass
    return value


def _fill(text: str, args: dict, variables: dict[str, str], used: set[str], encode: bool) -> str:
    def one(m: re.Match) -> str:
        key, fallback = m.group(1), (m.group(2) or "").strip()
        if key in args and args[key] not in (None, ""):
            used.add(key)
            value = args[key]
            value = json.dumps(value) if isinstance(value, bool) else str(value)
        else:
            value = variables.get(key) or fallback
        return quote(value, safe="") if encode else value

    return _PLACEHOLDER.sub(one, text)


@dataclass
class Prepared:
    method: str
    url: str
    headers: dict[str, str]
    params: dict | None
    body: dict | None


def prepare(definition: dict, secrets: dict, args: dict, ctx: CallContext) -> Prepared | str:
    """The request to send, or a message for the AI model when a required detail is missing."""
    params = {p["name"]: p for p in definition["parameters"]}
    clean = {k: _coerce(v, params[k].get("type", "string")) for k, v in (args or {}).items() if k in params and v not in (None, "")}
    missing = [name for name, p in params.items() if p.get("required", True) and name not in clean]
    if missing:
        return f"Ask the caller for: {', '.join(m.replace('_', ' ') for m in missing)}. Then use this tool again."
    variables = {**ctx.variables, "call_id": ctx.call_id, "agent_id": ctx.agent_id}
    used: set[str] = set()
    url = _fill(definition["url"], clean, variables, used, encode=True)
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json, text/plain;q=0.9, */*;q=0.5"}
    if ctx.call_id:
        headers["X-VoicePilot-Call-Id"] = ctx.call_id
    if ctx.agent_id:
        headers["X-VoicePilot-Agent-Id"] = ctx.agent_id
    for h in definition["headers"]:
        raw = secrets.get(h["name"].lower(), "") if h.get("secret") else h.get("value", "")
        headers[h["name"]] = _fill(raw, {}, variables, set(), encode=False)
    rest = {k: v for k, v in clean.items() if k not in used}
    method = definition["method"]
    if method in BODY_METHODS:
        return Prepared(method, url, headers, None, rest)
    return Prepared(method, url, headers, rest or None, None)


async def _read(resp: httpx.Response, limit: int) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    size = 0
    async for chunk in resp.aiter_bytes():
        chunks.append(chunk)
        size += len(chunk)
        if size >= limit:
            return b"".join(chunks)[:limit], True
    return b"".join(chunks), False


def _decode(raw: bytes, content_type: str):
    text = raw.decode("utf-8", errors="replace")
    if "json" in content_type or text.lstrip()[:1] in ("{", "["):
        try:
            return json.loads(text)
        except ValueError:
            pass
    return text


def _for_model(name: str, status: int, body, truncated: bool) -> dict:
    result: dict = {"ok": 200 <= status < 300, "status_code": status, "response": body}
    if status >= 500 or status in (401, 403):
        result["error"] = f"The {name} service isn't working right now. Apologise and offer another way to help."
    text = json.dumps(result, ensure_ascii=False, default=str)
    if truncated or len(text) > MAX_RESULT_CHARS:
        shown = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, default=str)
        cut = {"ok": result["ok"], "status_code": status, "truncated": True, "response": shown[: MAX_RESULT_CHARS - 300]}
        if "error" in result:
            cut["error"] = result["error"]
        result = cut
    return result


@dataclass
class Outcome:
    result: dict  # what the AI model gets
    ok: bool  # False: the service is broken (can't connect, timed out, 401/403, 5xx)
    error: str = ""  # why, for the client (never shown to the caller)
    status_code: int | None = None
    duration_ms: int = 0
    request: dict = field(default_factory=dict)  # method, url, body (no secret headers)
    response_text: str = ""
    content_type: str = ""


async def execute(definition: dict, secrets: dict, args: dict, ctx: CallContext) -> Outcome:
    """Make the tool's request. Never raises: problems come back as a result the AI model can use."""
    name = definition["name"]
    unavailable = {"ok": False, "error": f"The {name} service is unavailable right now. Apologise and offer another way to help."}
    prepared = prepare(definition, secrets, args, ctx)
    if isinstance(prepared, str):
        return Outcome({"ok": False, "error": prepared}, ok=True)
    request = {"method": prepared.method, "url": prepared.url, "params": prepared.params, "body": prepared.body}
    try:
        await netguard.check_public_url(prepared.url, allow_demo=True)
    except netguard.UnsafeUrl as e:
        return Outcome(unavailable, ok=False, error=f"Blocked: {e}", request=request)
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=definition.get("timeout_secs") or 8.0, follow_redirects=False) as client:
            async with client.stream(prepared.method, prepared.url, params=prepared.params, json=prepared.body, headers=prepared.headers) as resp:
                raw, truncated = await _read(resp, MAX_RESPONSE_BYTES)
                status, content_type = resp.status_code, resp.headers.get("content-type", "")
                location = resp.headers.get("location", "")
                request["url"] = str(resp.request.url)
    except httpx.TimeoutException:
        took = round((time.perf_counter() - started) * 1000)
        return Outcome(unavailable, ok=False, error=f"No answer within {definition.get('timeout_secs') or 8:g} seconds.", duration_ms=took, request=request)
    except httpx.HTTPError as e:
        took = round((time.perf_counter() - started) * 1000)
        return Outcome(unavailable, ok=False, error=f"Couldn't connect: {e.__class__.__name__}.", duration_ms=took, request=request)
    took = round((time.perf_counter() - started) * 1000)
    body = _decode(raw, content_type)
    result = _for_model(name, status, body, truncated)
    broken = status >= 500 or status in (401, 403) or 300 <= status < 400
    error = ""
    if 300 <= status < 400:
        error = f"The server redirected to {location or 'another address'}. Use the final URL in the tool."
        result = unavailable
    elif broken:
        error = f"The server answered {status}{' (check the API key or token header)' if status in (401, 403) else ''}."
    return Outcome(
        result,
        ok=not broken,
        error=error,
        status_code=status,
        duration_ms=took,
        request=request,
        response_text=raw.decode("utf-8", errors="replace")[:TEST_RESPONSE_CHARS],
        content_type=content_type,
    )


def _record(tool_id: str, outcome: Outcome) -> None:
    with Session(engine) as db:
        tool = db.get(CustomTool, tool_id)
        if tool is None:
            return
        tool.last_used_at = now()
        tool.last_status = "ok" if outcome.ok else "error"
        tool.last_error = "" if outcome.ok else outcome.error[:300]
        db.add(tool)
        db.commit()


async def record_use(tool_id: str, outcome: Outcome) -> None:
    """Remember the last result on the tool, so the card can show a broken tool. Best effort."""
    if not tool_id:
        return
    try:
        await asyncio.to_thread(_record, tool_id, outcome)
    except Exception as e:
        logger.warning(f"Couldn't record the use of tool {tool_id}: {e}")


# ---------------------------------------------------------------- tools on a call


def tools_for_agent(db: Session, agent: Agent) -> list[CustomTool]:
    """The client's tools this agent may use, turned on."""
    tools = db.exec(select(CustomTool).where(CustomTool.client_id == agent.client_id, CustomTool.enabled.is_(True)).order_by(CustomTool.created_at)).all()
    return [t for t in tools if t.all_agents or agent.id in (t.agent_ids or [])]


def names_by_agent(db: Session, client_id: str, agent_ids: list[str]) -> dict[str, list[str]]:
    """Each agent's custom tool names (turned on), for the agents list."""
    tools = db.exec(select(CustomTool).where(CustomTool.client_id == client_id, CustomTool.enabled.is_(True)).order_by(CustomTool.created_at)).all()
    return {a: [t.name for t in tools if t.all_agents or a in (t.agent_ids or [])] for a in agent_ids}


def call_tools(db: Session, agent: Agent, lead: Lead | None, call_id: str = "") -> list[BuiltinTool]:
    """The agent's custom tools for one call or chat test, ready to run. Definitions and secrets are
    read once here, so edits apply from the next call."""
    ctx = CallContext(call_id=call_id, agent_id=agent.id, variables=lead_variables(lead))
    out: list[BuiltinTool] = []
    for tool in tools_for_agent(db, agent):
        snapshot, secrets = definition(tool), crypto.decrypt(tool.secrets)
        properties, required = schema(snapshot["parameters"])

        async def run(args: dict, snapshot=snapshot, secrets=secrets) -> dict:
            outcome = await execute(snapshot, secrets, args, ctx)
            if not outcome.ok:
                logger.warning(f"[{ctx.call_id or 'chat'}] Tool {snapshot['name']} failed: {outcome.error}")
            await record_use(snapshot["id"], outcome)
            return outcome.result

        out.append(BuiltinTool(tool.name, tool.description, properties, required, run, wait_message=tool.wait_message, custom=True))
    return out


# ---------------------------------------------------------------- moving tools out of agent configs


def _converted(raw: dict) -> dict | None:
    """An old per-agent HTTP tool ({name, description, method, url, headers, parameters, required,
    timeout_secs}) as a CustomTool's fields, or None if it can't be used."""
    name = str(raw.get("name") or "").strip()
    url = str(raw.get("url") or "").strip()
    if not re.match(NAME_PATTERN, name) or not re.match(r"^https?://", url):
        return None
    required = set(raw.get("required") or [])
    parameters = []
    for pname, spec in (raw.get("parameters") or {}).items():
        if not re.match(NAME_PATTERN, str(pname)):
            continue
        spec = spec if isinstance(spec, dict) else {}
        kind = spec.get("type") if spec.get("type") in PARAM_TYPES else "string"
        enum = [str(x) for x in spec.get("enum", []) if str(x).strip()] if isinstance(spec.get("enum"), list) else []
        parameters.append({"name": pname, "type": kind, "description": str(spec.get("description", ""))[:300], "required": pname in required, "enum": enum[:30]})
    headers = {str(k): str(v) for k, v in (raw.get("headers") or {}).items() if re.match(HEADER_PATTERN, str(k)) and str(k).lower() not in FORBIDDEN_HEADERS}
    return {
        "name": name[:64],
        "description": (str(raw.get("description") or "").strip() or name.replace("_", " "))[:1000],
        "method": raw.get("method") if raw.get("method") in METHODS else "POST",
        "url": url[:2000],
        "headers": headers,
        "parameters": parameters,
        "timeout_secs": min(30.0, max(1.0, float(raw.get("timeout_secs") or 8.0))),
    }


def migrate_agent_tools() -> int:
    """Move HTTP tools from agents' configs to the client's custom tools (once: the configs lose
    their "tools" key). The same tool on several agents becomes one tool for those agents; a
    different tool with a name that's taken gets a number added. Returns how many tools were moved."""
    moved = 0
    with Session(engine) as db:
        agents = db.exec(select(Agent).order_by(Agent.created_at)).all()
        by_signature: dict[tuple[str, str], CustomTool] = {}
        for agent in agents:
            config = dict(agent.config or {})
            if "tools" not in config:
                continue
            old = config.pop("tools") or []
            taken = {t.name for t in db.exec(select(CustomTool).where(CustomTool.client_id == agent.client_id)).all()}
            for raw in old if isinstance(old, list) else []:
                fields = _converted(raw) if isinstance(raw, dict) else None
                if fields is None:
                    logger.warning(f"Agent {agent.id}: an old tool couldn't be moved (no valid name or URL): {str(raw)[:200]}")
                    continue
                signature = (agent.client_id, json.dumps({k: v for k, v in fields.items() if k != "description"}, sort_keys=True))
                same = by_signature.get(signature)
                if same is not None:
                    if agent.id not in same.agent_ids:
                        same.agent_ids = [*same.agent_ids, agent.id]
                    db.add(same)
                    continue
                name, n = fields["name"], 2
                while name in taken or name in RESERVED_NAMES:
                    name = f"{fields['name'][:60]}_{n}"
                    n += 1
                taken.add(name)
                secrets = {k.lower(): v for k, v in fields["headers"].items() if _looks_secret(k)}
                tool = CustomTool(
                    client_id=agent.client_id,
                    name=name,
                    description=fields["description"],
                    method=fields["method"],
                    url=fields["url"],
                    headers=[{"name": k, "value": "" if _looks_secret(k) else v, "secret": _looks_secret(k)} for k, v in fields["headers"].items()],
                    secrets=crypto.encrypt(secrets),
                    parameters=fields["parameters"],
                    timeout_secs=fields["timeout_secs"],
                    all_agents=False,
                    agent_ids=[agent.id],
                )
                db.add(tool)
                by_signature[signature] = tool
                moved += 1
            agent.config = config  # a new dict, so the change is saved
            db.add(agent)
        db.commit()
    if moved:
        logger.info(f"Moved {moved} agent tool(s) to Integrations → Custom tools")
    return moved
