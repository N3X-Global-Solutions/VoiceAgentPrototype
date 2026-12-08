"""Tools VoicePilot gives an agent by itself, used the same way by phone/browser calls
(app.voice.bot) and the chat test (app.api.testing). The client's own APIs (Integrations → Custom
tools, app.integrations.custom_tools) run through the same BuiltinTool shape.

- search_knowledge_base: when the agent's knowledge base is too large to put in the prompt.
- check_availability / book_appointment: when the client connected Google Calendar or Calendly for
  this agent. If both apply, Calendly is used. A booking on a phone call is sent to the client's
  outgoing webhooks (appointment.booked).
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
    wait_message: str = ""  # said while it runs (custom tools)
    custom: bool = False  # one of the client's own APIs (shown in the call's transcript)


def _knowledge_tool(docs: list[KnowledgeDoc]) -> BuiltinTool:
    async def run(args: dict) -> dict:
        return search_result(docs, str(args.get("query", "")))

    return BuiltinTool(SEARCH_TOOL, SEARCH_DESCRIPTION, SEARCH_PARAMETERS, ["query"], run)


BOOKING_PROVIDERS = ("calendly", "google_calendar")  # in order of preference


def calendar_for(db: Session, agent: Agent) -> Integration | None:
    """The connected calendar this agent books into: Calendly (once an event type is chosen), else
    Google Calendar, if the client allowed this agent to book with it."""
    found = {i.provider: i for i in db.exec(select(Integration).where(Integration.client_id == agent.client_id, Integration.provider.in_(BOOKING_PROVIDERS))).all()}
    for provider in BOOKING_PROVIDERS:
        integration = found.get(provider)
        if integration is None or integration.status != "connected":
            continue
        if provider == "calendly" and not integration.settings.get("event_type"):
            continue
        allowed = integration.settings.get("agent_ids") or []
        if not allowed or agent.id in allowed:
            return integration
    return None


def calendar_prompt(calendar: Integration, lead: Lead | None) -> str:
    from app.integrations.google import IST

    today = datetime.now(IST)
    text = (
        "You can book appointments in the business's calendar. When the caller wants a meeting, visit or "
        "appointment: call check_availability (optionally with a day as YYYY-MM-DD), offer two or three of the "
        "times it returns, and when they choose one, call book_appointment with that time's exact start value. "
        "Only offer times check_availability returned, and confirm the booked time back to them. "
        f"Today is {today.strftime('%A')} {today.day} {today.strftime('%B %Y')} (India time)."
    )
    if calendar.provider == "calendly":
        on_file = lead.email if lead is not None and lead.email else ""
        text += " The booking confirmation is emailed to the caller, so book_appointment needs their email address: " + (
            f"use {on_file} unless they give another one."
            if on_file
            else "ask for it once they've picked a time, read it back to confirm the spelling, and pass it as email."
        )
    return text


def _calendar_tools(integration_id: str, provider: str, lead_id: str, call_id: str = "") -> list[BuiltinTool]:
    from app.integrations import calendly, google

    module = calendly if provider == "calendly" else google

    async def check(args: dict) -> dict:
        with Session(engine) as db:
            integration = db.get(Integration, integration_id)
            if integration is None:
                return {"error": "The calendar isn't connected any more."}
            try:
                slots = await module.free_slots(db, integration, str(args.get("day", "") or ""))
            except Exception as e:
                logger.warning(f"Calendar availability failed: {e}")
                return {"error": "The calendar can't be reached right now. Offer to have someone call back to fix a time."}
        if not slots:
            return {"slots": [], "note": "No free times then. Offer another day."}
        return {"slots": [{"start": t.astimezone(google.IST).isoformat(), "time": google.spoken(t)} for t in slots]}

    async def book(args: dict) -> dict:
        with Session(engine) as db:
            integration = db.get(Integration, integration_id)
            lead = db.get(Lead, lead_id) if lead_id else None
            if integration is None:
                return {"booked": False, "reason": "The calendar isn't connected any more."}
            name = str(args.get("name") or "") or (display_name(lead) if lead else "")
            phone, notes, start = lead.phone if lead else "", str(args.get("notes", "") or ""), str(args.get("start", ""))
            try:
                if provider == "calendly":
                    email = str(args.get("email") or "") or (lead.email if lead else "")
                    result = await calendly.book(db, integration, start, name, email, phone, notes)
                else:
                    result = await google.book(db, integration, start, name, phone, notes)
            except Exception as e:
                logger.warning(f"Calendar booking failed: {e}")
                return {"booked": False, "reason": "The booking didn't go through. Offer to have someone call back to confirm a time."}
            if result.get("booked"):
                if lead is not None:
                    lead.fields = {**(lead.fields or {}), "appointment": result["when"]}
                    lead.updated_at = now()
                    db.add(lead)
                from app.integrations import webhooks  # avoids an import cycle at load

                webhooks.notify_booking(db, call_id, lead, {"start": start, "when": result.get("when", ""), "calendar": provider, "name": name, "notes": notes})
                db.commit()
        return result

    book_params = {
        "start": {"type": "string", "description": "The exact 'start' value of the chosen time, from check_availability."},
        "name": {"type": "string", "description": "The caller's name, if you know it."},
        "notes": {"type": "string", "description": "What the appointment is about, in a few words."},
    }
    if provider == "calendly":
        book_params["email"] = {"type": "string", "description": "The caller's email address, for the booking confirmation."}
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
            book_params,
            ["start"],
            book,
        ),
    ]


def builtin_tools(db: Session, agent: Agent, lead: Lead | None, search_docs: list[KnowledgeDoc], call_id: str = "") -> tuple[list[BuiltinTool], list[str]]:
    """The agent's built-in tools for this call, and the prompt sections that explain them."""
    tools: list[BuiltinTool] = []
    prompts: list[str] = []
    if search_docs:
        tools.append(_knowledge_tool(search_docs))
    calendar = calendar_for(db, agent)
    if calendar is not None:
        tools += _calendar_tools(calendar.id, calendar.provider, lead.id if lead else "", call_id)
        prompts.append(calendar_prompt(calendar, lead))
    return tools, prompts
