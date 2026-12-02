"""Calendly: agents offer free times from one of the client's Calendly event types and book the
caller into it during the call (Calendly's Scheduling API, POST /invitees). Calendly applies the
event type's own rules (hours, buffers, daily limits) and sends its usual confirmation email and
reminders, so a booking needs the caller's email address.

Settings: event_type (URI) plus its name, duration and link for display; horizon_days; agent_ids
(empty = every agent of the client).
"""

import re
from datetime import UTC, datetime, timedelta

from loguru import logger
from sqlmodel import Session

from app.core.db import Integration
from app.integrations.google import IST, day_window, spoken, spread
from app.integrations.oauth import request
from app.outreach.leads import now

API = "https://api.calendly.com"
TIMEZONE = "Asia/Kolkata"  # callers are in India; times are offered in India time
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
CONFERENCE = {"zoom_conference", "google_conference", "microsoft_teams_conference", "webex_conference", "gotomeeting_conference"}
LOCATION_TEXT = {
    "physical": "In person",
    "outbound_call": "Phone call (you call them)",
    "inbound_call": "Phone call (they call you)",
    "ask_invitee": "Caller chooses",
    "custom": "Custom",
    "zoom_conference": "Zoom",
    "google_conference": "Google Meet",
    "microsoft_teams_conference": "Microsoft Teams",
    "webex_conference": "Webex",
    "gotomeeting_conference": "GoTo Meeting",
}
# An optional "anything to share?" question gets the agent's note about what the meeting is for.
NOTES_QUESTION = re.compile(r"share|prepare|anything|note|agenda|discuss|reason|about|message|details", re.I)


class CalendlyError(Exception):
    pass


def _check(resp, what: str) -> dict:
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code >= 300:
        details = "; ".join(d.get("message", "") for d in body.get("details") or [] if isinstance(d, dict) and d.get("message"))
        message = details or body.get("message") or body.get("title") or str(resp.status_code)
        if resp.status_code == 429:
            message = "Calendly's request limit was reached; try again later"
        elif resp.status_code == 403:
            message = f"not allowed ({message}). Connect Calendly again and allow every permission"
        raise CalendlyError(f"Calendly {what} failed: {message}")
    return body


def defaults() -> dict:
    return {"event_type": "", "horizon_days": 7, "agent_ids": []}


def _uuid(uri: str) -> str:
    return uri.rstrip("/").rsplit("/", 1)[-1]


def _utc(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _questions(et: dict) -> list[dict]:
    return [q for q in et.get("custom_questions") or [] if q.get("enabled", True)]


# ---------------------------------------------------------------- event types


def _summary(et: dict) -> dict:
    """An event type as the settings screen shows it, with why it can't be booked on a call (if so)."""
    problem = ""
    if et.get("is_paid"):
        problem = "Takes a payment, which Calendly only allows on its own booking page."
    elif et.get("booking_method") == "poll":
        problem = "A meeting poll, not a bookable event."
    else:
        blocking = [q.get("name", "") for q in _questions(et) if q.get("required") and q.get("type") != "phone_number"]
        if blocking:
            problem = f"Has required questions the agent can't answer ({', '.join(blocking)[:120]}). Make them optional in Calendly."
    kinds = [loc.get("kind", "") for loc in et.get("locations") or []]
    return {
        "uri": et.get("uri", ""),
        "name": et.get("name") or "Untitled",
        "duration": int(et.get("duration") or 0),
        "scheduling_url": et.get("scheduling_url", ""),
        "location": " or ".join(LOCATION_TEXT.get(k, k.replace("_", " ")) for k in kinds) or "Not set",
        "problem": problem,
    }


def chosen(summary: dict) -> dict:
    """The settings stored for the event type a client picked."""
    return {"event_type": summary["uri"], "event_type_name": summary["name"], "duration": summary["duration"], "scheduling_url": summary["scheduling_url"]}


async def event_types(db: Session, integration: Integration) -> list[dict]:
    """The signed-in user's active event types (one-off meetings left out)."""
    out: list[dict] = []
    token = ""
    for _ in range(5):  # up to 500
        params = {"user": integration.settings.get("user_uri", ""), "active": "true", "count": 100, **({"page_token": token} if token else {})}
        body = _check(await request(db, integration, "GET", f"{API}/event_types", params=params), "event type list")
        out += [_summary(et) for et in body.get("collection", []) if et.get("type", "StandardEventType") == "StandardEventType"]
        token = (body.get("pagination") or {}).get("next_page_token") or ""
        if not token:
            break
    return out


# ---------------------------------------------------------------- availability and booking


async def _available(db: Session, integration: Integration, start: datetime, end: datetime) -> list[datetime]:
    params = {"event_type": integration.settings["event_type"], "start_time": _utc(start), "end_time": _utc(end)}
    body = _check(await request(db, integration, "GET", f"{API}/event_type_available_times", params=params), "availability check")
    times = [datetime.fromisoformat(x["start_time"].replace("Z", "+00:00")) for x in body.get("collection", []) if x.get("status", "available") == "available" and x.get("start_time")]
    return sorted(times)


async def free_slots(db: Session, integration: Integration, day: str = "", limit: int = 6) -> list[datetime]:
    horizon_days = min(int(integration.settings.get("horizon_days", 7)), 30)  # Calendly allows 31 days per lookup
    start, end = day_window(day, now() + timedelta(minutes=5), now() + timedelta(days=horizon_days))
    if start >= end:
        return []
    slots = await _available(db, integration, start, end)
    return slots[:limit] if day else spread(slots, limit)


def _location(et: dict, phone: str) -> dict | None:
    """The meeting location to send: one of the event type's own (Calendly rejects anything else)."""
    options = et.get("locations") or []
    if not options or et.get("pooling_type") == "round_robin":
        return None
    # "We'll call you on this number" needs the caller's number (unknown in browser and chat tests).
    usable = [o for o in options if phone or o.get("kind") != "outbound_call"]
    if not usable:
        return {"kind": "outbound_call"}  # book() explains that the number is needed
    # On a phone call, a call-back on their number fits best when the event type offers it.
    loc = next((o for o in usable if o.get("kind") == "outbound_call"), None) or usable[0]
    kind = loc.get("kind", "")
    if kind == "outbound_call":
        return {"kind": kind, "location": phone}
    if kind == "ask_invitee":
        return {"kind": kind, "location": phone or "Phone call"}
    if kind in CONFERENCE:
        return {"kind": kind}
    value = loc.get("location") or loc.get("phone_number")
    return {"kind": kind, **({"location": value} if value else {})}


def _answers(et: dict, phone: str, notes: str) -> list[dict]:
    out, noted = [], False
    for q in _questions(et):
        answer = ""
        if q.get("type") == "phone_number" and phone:
            answer = phone
        elif q.get("type") in ("string", "text") and notes and not noted and NOTES_QUESTION.search(q.get("name", "")):
            answer, noted = notes, True
        if answer:
            out.append({"question": q["name"], "answer": answer[:1000], "position": q.get("position", 0)})
    return out


async def book(db: Session, integration: Integration, start_text: str, name: str, email: str, phone: str, notes: str) -> dict:
    try:
        start = datetime.fromisoformat(start_text.strip().replace("Z", "+00:00"))
    except ValueError:
        return {"booked": False, "reason": "Use one of the 'start' values from check_availability."}
    if start.tzinfo is None:
        start = start.replace(tzinfo=IST)
    if start <= now():
        return {"booked": False, "reason": "That time has passed. Offer a time from check_availability."}
    email = re.sub(r"\s+", "", email or "")
    if not EMAIL.match(email):
        return {
            "booked": False,
            "reason": "Calendly needs the caller's email address to send the invitation. Ask for it, read it back to confirm, then call book_appointment again with the email.",
        }
    s = integration.settings
    et = _check(await request(db, integration, "GET", f"{API}/event_types/{_uuid(s['event_type'])}"), "event type lookup").get("resource") or {}
    if et.get("active") is False:
        return {"booked": False, "reason": "This meeting type is switched off in Calendly. Offer to have someone call back to fix a time."}
    location = _location(et, phone)
    if location and location["kind"] == "outbound_call" and not phone:
        return {"booked": False, "reason": "This meeting type needs the caller's phone number, which isn't known on this call. Offer to have someone call back."}
    body: dict = {
        "event_type": s["event_type"],
        "start_time": _utc(start),
        "invitee": {"name": (name or "Phone caller")[:100], "email": email, "timezone": TIMEZONE},
        "tracking": {"utm_source": "VoicePilot", "utm_medium": "phone call"},
    }
    if location:
        body["location"] = location
    if answers := _answers(et, phone, notes):
        body["questions_and_answers"] = answers
    resp = await request(db, integration, "POST", f"{API}/invitees", json=body)
    if resp.status_code < 300:
        invitee = (resp.json() if resp.content else {}).get("resource") or {}
        return {"booked": True, "when": spoken(start), "email": email, "event": invitee.get("event", "")}
    if resp.status_code == 429:
        return {"booked": False, "reason": "Calendly's booking limit for today was reached. Offer to have someone call back to confirm the time."}
    # Usually the time was just taken; otherwise pass on what Calendly said (e.g. a bad email).
    try:
        still_free = start in await _available(db, integration, max(start - timedelta(minutes=1), now() + timedelta(seconds=30)), start + timedelta(minutes=1))
    except Exception:
        still_free = True
    if not still_free:
        return {"booked": False, "reason": "That time was just taken. Check availability again and offer another time."}
    try:
        _check(resp, "booking")
    except CalendlyError as e:
        logger.warning(f"Calendly booking for client {integration.client_id} refused: {e}")
        return {"booked": False, "reason": f"{e}. If it's about the email, ask for it again; otherwise offer to have someone call back to confirm a time."}
    return {"booked": False, "reason": "The booking didn't go through. Offer to have someone call back to confirm a time."}
