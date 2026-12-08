"""Helpers shared by the API routers: lookups that respect who is signed in, and payloads.

A client login may only touch its own client's records. Anything else answers 404 (not 403), so a
client can't even learn whether another client's agent, number or call exists.
"""

from fastapi import HTTPException
from sqlmodel import Session, select
from sqlalchemy.orm import object_session

from app.agents.models import AgentConfig
from app.core import accounts
from app.core.db import Agent, CallSession, Client, PhoneLine
from app.core.security import Principal
from app.integrations import custom_tools
from app.providers.factory import missing_keys_message
from app.telephony.lines import line_out

# Fields of a call that only the administrator sees: provider cost and which providers ran it.
ADMIN_ONLY_CALL_FIELDS = ("cost_inr", "cost_breakdown", "providers")


def can_see_client(who: Principal, client_id: str) -> bool:
    return who.is_admin or who.client_id == client_id


def client_or_404(db: Session, who: Principal, client_id: str) -> Client:
    client = db.get(Client, client_id)
    if client is None or not can_see_client(who, client.id):
        raise HTTPException(404, "Client not found")
    return client


def agent_or_404(db: Session, agent_id: str, who: Principal | None = None) -> Agent:
    """The agent; with `who`, only if that account may see it. (who=None is for internal callers.)"""
    agent = db.get(Agent, agent_id)
    if not agent or (who is not None and not can_see_client(who, agent.client_id)):
        raise HTTPException(404, "Agent not found")
    return agent


def line_or_404(db: Session, line_id: str, who: Principal) -> PhoneLine:
    line = db.get(PhoneLine, line_id)
    if not line or not can_see_client(who, line.client_id):
        raise HTTPException(404, "Phone number not found")
    return line


def call_out(call: CallSession, who: Principal) -> dict | CallSession:
    if who.is_admin:
        return call
    data = call.model_dump()
    for key in ADMIN_ONLY_CALL_FIELDS:
        data[key] = None
    return data


def require_provider_keys(agent: Agent, who: Principal) -> None:
    """Refuse a call up front if the agent's providers have no API key, instead of a silent call."""
    message = missing_keys_message(AgentConfig.model_validate(agent.config))
    if message:
        if not who.is_admin:  # clients don't see provider names or server settings
            message = "Calls with this agent aren't available right now. Contact your administrator."
        raise HTTPException(400, message)


def agent_out(agent: Agent, tool_names: list[str] | None = None) -> dict:
    """Agent with its config normalized, so agents saved before a new setting existed get its
    default, and the names of the custom tools it may use (Integrations → Custom tools)."""
    if tool_names is None:
        with_tools = custom_tools.names_by_agent(object_session(agent), agent.client_id, [agent.id]) if object_session(agent) else {}
        tool_names = with_tools.get(agent.id, [])
    return {**agent.model_dump(), "config": AgentConfig.model_validate(agent.config).model_dump(), "tool_names": tool_names}


def client_payload(db: Session, client: Client, who: Principal) -> dict:
    agents = db.exec(select(Agent).where(Agent.client_id == client.id).order_by(Agent.created_at)).all()
    phone_lines = db.exec(select(PhoneLine).where(PhoneLine.client_id == client.id).order_by(PhoneLine.created_at)).all()
    tools = custom_tools.names_by_agent(db, client.id, [a.id for a in agents])
    payload = {
        **client.model_dump(),
        "contact_email": client.contact_email or "",
        "agents": [agent_out(a, tools.get(a.id, [])) for a in agents],
        "phone_lines": [line_out(x) for x in phone_lines],
    }
    if who.is_admin:  # portal logins (with any temporary password) are for the admin only
        payload["logins"] = [accounts.login_out(x) for x in accounts.logins_of(db, client.id)]
    return payload
