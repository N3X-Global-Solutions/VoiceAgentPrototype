"""Tools VoicePilot gives an agent by itself (besides the HTTP tools in its config), used the same
way by phone/browser calls (app.voice.bot) and the chat test (app.api.testing):

- search_knowledge_base: when the agent's knowledge base is too large to put in the prompt.
- check_availability / book_appointment: when the client connected Google Calendar for this agent.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from loguru import logger
from sqlmodel import Session, select

from app.core.db import Agent, Integration, KnowledgeDoc, Lead, engine
from app.outreach.knowledge import SEARCH_DESCRIPTION, SEARCH_PARAMETERS, SEARCH_TOOL, search_result
from app.outreach.leads import display_name, now


@dataclass
class BuiltinTool:
    name: str
    description: str
    parameters: dict
    required: list[str]
    run: Callable[[dict], Awaitable[dict]]


def _knowledge_tool(docs: list[KnowledgeDoc]) -> BuiltinTool:
    async def run(args: dict) -> dict:
        return search_result(docs, str(args.get("query", "")))

    return BuiltinTool(SEARCH_TOOL, SEARCH_DESCRIPTION, SEARCH_PARAMETERS, ["query"], run)


def calendar_for(db: Session, agent: Agent) -> Integration | None:
    integration = db.exec(select(Integration).where(Integration.client_id == agent.client_id, Integration.provider == "google_calendar")).first()
    if integration is None or integration.status != "connected":
        return None
    allowed = integration.settings.get("agent_ids") or []
    return integration if not allowed or agent.id in allowed else None


def calendar_prompt() -> str:
    from app.integrations.google import IST

    today = datetime.now(IST)
    return (
        "You can book appointments in the business's calendar. When the caller wants a meeting, visit or "
        "appointment: call check_availability (optionally with a day as YYYY-MM-DD), offer two or three of the "
        "times it returns, and when they choose one, call book_appointment with that time's exact start value. "
        "Only offer times check_availability returned, and confirm the booked time back to them. "
        f"Today is {today.strftime('%A')} {today.day} {today.strftime('%B %Y')} (India time)."
    )


def _calendar_tools(integration_id: str, lead_id: str) -> list[BuiltinTool]:
    from app.integrations import google

    async def check(args: dict) -> dict:
        with Session(engine) as db:
            integration = db.get(Integration, integration_id)
            if integration is None:
                return {"error": "The calendar isn't connected any more."}
            try:
                slots = await google.free_slots(db, integration, str(args.get("day", "") or ""))
            except Exception as e:
                logger.warning(f"Calendar availability failed: {e}")
                return {"error": "The calendar can't be reached right now. Offer to have someone call back to fix a time."}
        if not slots:
            return {"slots": [], "note": "No free times then. Offer another day."}
        return {"slots": [{"start": t.isoformat(), "time": google.spoken(t)} for t in slots]}

    async def book(args: dict) -> dict:
        with Session(engine) as db:
            integration = db.get(Integration, integration_id)
            lead = db.get(Lead, lead_id) if lead_id else None
            if integration is None:
                return {"booked": False, "reason": "The calendar isn't connected any more."}
            name = str(args.get("name") or "") or (display_name(lead) if lead else "")
            try:
                result = await google.book(db, integration, str(args.get("start", "")), name, lead.phone if lead else "", str(args.get("notes", "") or ""))
            except Exception as e:
                logger.warning(f"Calendar booking failed: {e}")
                return {"booked": False, "reason": "The booking didn't go through. Offer to have someone call back to confirm a time."}
            if result.get("booked") and lead is not None:
                lead.fields = {**(lead.fields or {}), "appointment": result["when"]}
                lead.updated_at = now()
                db.add(lead)
                db.commit()
        return result

    return [
        BuiltinTool(
            "check_availability",
            "Find free appointment times in the business's calendar. Returns times with a 'start' value to book.",
            {"day": {"type": "string", "description": "Optional day to check, as YYYY-MM-DD. Leave empty for the next few days."}},
            [],
            check,
        ),
        BuiltinTool(
            "book_appointment",
            "Book an appointment at a time the caller chose from check_availability.",
            {
                "start": {"type": "string", "description": "The exact 'start' value of the chosen time, from check_availability."},
                "name": {"type": "string", "description": "The caller's name, if you know it."},
                "notes": {"type": "string", "description": "What the appointment is about, in a few words."},
            },
            ["start"],
            book,
        ),
    ]


def builtin_tools(db: Session, agent: Agent, lead: Lead | None, search_docs: list[KnowledgeDoc]) -> tuple[list[BuiltinTool], list[str]]:
    """The agent's built-in tools for this call, and the prompt sections that explain them."""
    tools: list[BuiltinTool] = []
    prompts: list[str] = []
    if search_docs:
        tools.append(_knowledge_tool(search_docs))
    calendar = calendar_for(db, agent)
    if calendar is not None:
        tools += _calendar_tools(calendar.id, lead.id if lead else "")
        prompts.append(calendar_prompt())
    return tools, prompts
