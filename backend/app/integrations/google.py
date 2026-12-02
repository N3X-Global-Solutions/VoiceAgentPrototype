"""Google Sheets and Google Calendar.

Sheets: a client points us at one tab of a spreadsheet. Its rows become leads (phone column
required). The first sync brings existing rows in as "existing" (not called) unless the client
chose to call them; rows added later arrive as "new". After a call, the row gets "Call status",
"Call summary" and "Last called" columns filled in (added to the header if missing).

Calendar: agents get two tools on calls, check_availability and book_appointment, against one of
the client's calendars, within its booking hours (India time). (Calendly works the same way for the
agent; see app.integrations.calendly.)
"""

import re
import string
from datetime import UTC, datetime, timedelta, timezone
from urllib.parse import quote

from sqlmodel import Session, select

from app.core.db import CallSession, Integration, Lead
from app.integrations.oauth import request
from app.outreach.leads import field_key, normalize_phone, now

SHEETS_API = "https://sheets.googleapis.com/v4"
CALENDAR_API = "https://www.googleapis.com/calendar/v3"
IST = timezone(timedelta(hours=5, minutes=30))
MAX_ROWS = 5000
WRITE_HEADERS = {"status": "Call status", "summary": "Call summary", "called": "Last called"}
OUTCOME_TEXT = {
    "interested": "Interested",
    "callback": "Call back",
    "not_interested": "Not interested",
    "no_decision": "No decision",
    "wrong_number": "Wrong number",
    "do_not_call": "Do not call",
    "unreachable": "No answer",
}


class GoogleError(Exception):
    pass


def _check(resp, what: str) -> dict:
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code >= 300:
        message = (body.get("error") or {}).get("message") if isinstance(body.get("error"), dict) else body.get("error")
        if resp.status_code == 404:
            message = "not found, or this Google account can't open it"
        elif resp.status_code == 403:
            message = f"no permission ({message or 'access denied'})"
        raise GoogleError(f"Google {what} failed: {message or resp.status_code}")
    return body


# ---------------------------------------------------------------- Sheets


def spreadsheet_id(value: str) -> str | None:
    """The id from a spreadsheet link (…/spreadsheets/d/<id>/edit) or the id itself."""
    match = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]{20,})", value) or re.fullmatch(r"\s*([A-Za-z0-9_-]{20,})\s*", value)
    return match.group(1) if match else None


def _a1(tab: str, cells: str = "") -> str:
    """A1 notation for a tab, e.g. 'Leads 2024'!A1:ZZ (quotes in the name are doubled)."""
    name = "'" + tab.replace("'", "''") + "'"
    return f"{name}!{cells}" if cells else name


def _range(tab: str, cells: str = "") -> str:
    """The same, for a URL path."""
    return quote(_a1(tab, cells), safe="")


def column_letter(index: int) -> str:
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = string.ascii_uppercase[rem] + letters
    return letters


async def sheet_info(db: Session, integration: Integration, sid: str, tab: str = "") -> dict:
    """The spreadsheet's title and tabs, and the header row of `tab` (or the first tab)."""
    meta = _check(await request(db, integration, "GET", f"{SHEETS_API}/spreadsheets/{sid}", params={"fields": "properties.title,sheets.properties.title"}), "spreadsheet lookup")
    tabs = [s["properties"]["title"] for s in meta.get("sheets", [])]
    chosen = tab if tab in tabs else (tabs[0] if tabs else "")
    headers: list[str] = []
    if chosen:
        body = _check(await request(db, integration, "GET", f"{SHEETS_API}/spreadsheets/{sid}/values/{_range(chosen, '1:1')}"), "header read")
        headers = [str(h).strip() for h in (body.get("values") or [[]])[0]]
    return {"title": meta.get("properties", {}).get("title", ""), "tabs": tabs, "tab": chosen, "headers": headers}


async def _rows(db: Session, integration: Integration) -> list[list[str]]:
    s = integration.settings
    body = _check(await request(db, integration, "GET", f"{SHEETS_API}/spreadsheets/{s['spreadsheet_id']}/values/{_range(s['tab'], f'A1:ZZ{MAX_ROWS + 1}')}"), "sheet read")
    return [[str(c).strip() for c in row] for row in body.get("values", [])]


def _index(headers: list[str], name: str) -> int:
    lowered = [h.lower() for h in headers]
    return lowered.index(name.lower()) if name and name.lower() in lowered else -1


async def import_rows(db: Session, integration: Integration) -> dict:
    s = integration.settings
    if not s.get("spreadsheet_id") or not s.get("tab") or not (s.get("columns") or {}).get("phone"):
        return {"skipped": "Choose the spreadsheet, tab and phone column first."}
    rows = await _rows(db, integration)
    if not rows:
        return {"fetched": 0, "added": 0, "new": 0, "updated": 0, "no_phone": 0}
    headers, data = rows[0], rows[1:]
    cols = s["columns"]
    idx = {k: _index(headers, cols.get(k, "")) for k in ("phone", "first_name", "last_name", "full_name", "email")}
    if idx["phone"] < 0:
        raise GoogleError(f"The phone column \"{cols['phone']}\" isn't in the sheet's first row any more.")
    skip = {i for i in idx.values() if i >= 0} | {_index(headers, h) for h in WRITE_HEADERS.values()}
    first = not integration.sync_cursor
    call_existing = bool(s.get("call_existing"))
    by_phone = {x.phone: x for x in db.exec(select(Lead).where(Lead.client_id == integration.client_id)).all()}
    result = {"fetched": len(data), "added": 0, "new": 0, "updated": 0, "no_phone": 0}
    stamp = now()

    def cell(row: list[str], i: int) -> str:
        return row[i] if 0 <= i < len(row) else ""

    for row in data:
        if not any(row):
            continue
        phone = normalize_phone(cell(row, idx["phone"]))
        if not phone:
            result["no_phone"] += 1
            continue
        first_name, last_name = cell(row, idx["first_name"]), cell(row, idx["last_name"])
        if not first_name and not last_name and idx["full_name"] >= 0:
            first_name, _, last_name = cell(row, idx["full_name"]).partition(" ")
        details = {field_key(h): cell(row, i)[:500] for i, h in enumerate(headers) if i not in skip and h and cell(row, i)}
        lead = by_phone.get(phone)
        if lead is not None:
            lead.first_name = first_name or lead.first_name
            lead.last_name = last_name or lead.last_name
            lead.email = cell(row, idx["email"]) or lead.email
            lead.fields = {**(lead.fields or {}), **details}
            lead.updated_at = stamp
            db.add(lead)
            result["updated"] += 1
            continue
        is_new = call_existing or not first
        lead = Lead(
            client_id=integration.client_id,
            phone=phone,
            first_name=first_name.strip(),
            last_name=last_name.strip(),
            email=cell(row, idx["email"]),
            source="sheets",
            fields=details,
            status="new" if is_new else "existing",
        )
        db.add(lead)
        by_phone[phone] = lead
        result["added"] += 1
        result["new"] += int(is_new)
    integration.sync_cursor = stamp.isoformat()
    db.add(integration)
    db.commit()
    return result


async def write_back_row(db: Session, integration: Integration, lead: Lead, call: CallSession | None, kind: str) -> str:
    """Fill the lead's row: call status, summary, when it was called."""
    s = integration.settings
    if not s.get("write_back", True):
        return "Skipped: writing back to the sheet is off."
    rows = await _rows(db, integration)
    if not rows:
        return "Skipped: the sheet is empty."
    headers = rows[0]
    phone_i = _index(headers, (s.get("columns") or {}).get("phone", ""))
    if phone_i < 0:
        raise GoogleError("The phone column isn't in the sheet any more.")
    row_number = next((n for n, row in enumerate(rows[1:], start=2) if phone_i < len(row) and normalize_phone(row[phone_i]) == lead.phone), None)
    if row_number is None:
        return f"Skipped: {lead.phone} isn't in the sheet any more."
    updates = []
    cols: dict[str, int] = {}
    for key, title in WRITE_HEADERS.items():
        i = _index(headers, title)
        if i < 0:  # add the column header after the last one
            i = len(headers)
            headers = [*headers, title]
            updates.append({"range": _a1(s["tab"], f"{column_letter(i)}1"), "values": [[title]]})
        cols[key] = i
    analysis = (call.analysis if call else None) or {}
    outcome = "unreachable" if kind == "unreachable" else analysis.get("outcome", "")
    called = (call.ended_at or call.started_at) if call else now()
    values = {
        "status": OUTCOME_TEXT.get(outcome, outcome or "Called"),
        "summary": analysis.get("summary", "") if kind == "call_result" else "",
        "called": (called.replace(tzinfo=UTC) if called.tzinfo is None else called).astimezone(IST).strftime("%d %b %Y, %I:%M %p"),
    }
    for key, i in cols.items():
        updates.append({"range": _a1(s["tab"], f"{column_letter(i)}{row_number}"), "values": [[values[key]]]})
    body = {"valueInputOption": "RAW", "data": updates}
    _check(await request(db, integration, "POST", f"{SHEETS_API}/spreadsheets/{s['spreadsheet_id']}/values:batchUpdate", json=body), "sheet update")
    return f"Row {row_number} updated: {values['status']}"


# ---------------------------------------------------------------- Calendar


def calendar_defaults() -> dict:
    return {
        "calendar_id": "primary",
        "duration_minutes": 30,
        "day_start": "10:00",
        "day_end": "19:00",
        "days": [0, 1, 2, 3, 4, 5],
        "horizon_days": 7,
        "agent_ids": [],  # empty = every agent of the client
        "event_title": "Appointment: {name}",
    }


async def calendars(db: Session, integration: Integration) -> list[dict]:
    body = _check(await request(db, integration, "GET", f"{CALENDAR_API}/users/me/calendarList", params={"minAccessRole": "writer"}), "calendar list")
    return [{"id": c["id"], "name": c.get("summary", c["id"]), "primary": bool(c.get("primary"))} for c in body.get("items", [])]


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def spoken(when: datetime) -> str:
    local = when.astimezone(IST)
    hour = local.strftime("%I").lstrip("0")
    minutes = "" if local.minute == 0 else f":{local.minute:02d}"
    return f"{local.strftime('%A')} {local.day} {local.strftime('%B')}, {hour}{minutes} {local.strftime('%p')}"


def _candidates(settings: dict, start: datetime, end: datetime) -> list[datetime]:
    """Slot start times inside booking hours between start and end."""
    length = int(settings.get("duration_minutes", 30))
    step = 30 if length >= 30 else length
    open_m, close_m = _minutes(settings.get("day_start", "10:00")), _minutes(settings.get("day_end", "19:00"))
    out = []
    day = start.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    while day < end:
        if day.weekday() in settings.get("days", [0, 1, 2, 3, 4, 5]):
            m = open_m
            while m + length <= close_m:
                slot = day + timedelta(minutes=m)
                if slot >= start and slot + timedelta(minutes=length) <= end:
                    out.append(slot)
                m += step
        day += timedelta(days=1)
    return out


async def _busy(db: Session, integration: Integration, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    cal = integration.settings.get("calendar_id", "primary")
    body = _check(
        await request(db, integration, "POST", f"{CALENDAR_API}/freeBusy", json={"timeMin": start.isoformat(), "timeMax": end.isoformat(), "timeZone": "Asia/Kolkata", "items": [{"id": cal}]}),
        "availability check",
    )
    busy = (body.get("calendars", {}).get(cal) or {}).get("busy", [])
    return [(datetime.fromisoformat(b["start"].replace("Z", "+00:00")), datetime.fromisoformat(b["end"].replace("Z", "+00:00"))) for b in busy]


def day_window(day: str, earliest: datetime, horizon: datetime) -> tuple[datetime, datetime]:
    """The time range to look for free slots in: one day (YYYY-MM-DD, India time) or all of it."""
    try:
        d = datetime.strptime(day[:10], "%Y-%m-%d").replace(tzinfo=IST) if day else None
    except ValueError:
        d = None
    return (max(earliest, d), min(horizon, d + timedelta(days=1))) if d else (earliest, horizon)


async def free_slots(db: Session, integration: Integration, day: str = "", limit: int = 6) -> list[datetime]:
    s = integration.settings
    length = timedelta(minutes=int(s.get("duration_minutes", 30)))
    start, end = day_window(day, now() + timedelta(hours=1), now() + timedelta(days=int(s.get("horizon_days", 7))))
    if start >= end:
        return []
    busy = await _busy(db, integration, start, end)
    slots = [t for t in _candidates(s, start, end) if not any(t < b_end and t + length > b_start for b_start, b_end in busy)]
    return slots[:limit] if day else spread(slots, limit)


def spread(slots: list[datetime], limit: int) -> list[datetime]:
    """Up to `limit` times spread over the coming days (two a day) instead of one morning's worth."""
    if len(slots) <= limit:
        return slots
    picked, per_day = [], {}
    for t in slots:
        key = t.astimezone(IST).date()
        if per_day.get(key, 0) < 2:
            picked.append(t)
            per_day[key] = per_day.get(key, 0) + 1
        if len(picked) >= limit:
            break
    return picked


async def book(db: Session, integration: Integration, start_text: str, name: str, phone: str, notes: str) -> dict:
    s = integration.settings
    try:
        start = datetime.fromisoformat(start_text.strip().replace("Z", "+00:00"))
    except ValueError:
        return {"booked": False, "reason": "Use one of the 'start' values from check_availability."}
    if start.tzinfo is None:
        start = start.replace(tzinfo=IST)
    length = timedelta(minutes=int(s.get("duration_minutes", 30)))
    if start not in _candidates(s, start - timedelta(minutes=1), start + length + timedelta(minutes=1)) or start < now() or start > now() + timedelta(days=int(s.get("horizon_days", 7))):
        return {"booked": False, "reason": "That time is outside booking hours. Offer a time from check_availability."}
    if any(start < b_end and start + length > b_start for b_start, b_end in await _busy(db, integration, start, start + length)):
        return {"booked": False, "reason": "That slot was just taken. Check availability again and offer another time."}
    title = (s.get("event_title") or "Appointment: {name}").replace("{name}", name or phone or "caller")
    description = "\n".join(x for x in [f"Name: {name}" if name else "", f"Phone: {phone}" if phone else "", f"Notes: {notes}" if notes else "", "Booked on a call by the VoicePilot voice agent."] if x)
    event = _check(
        await request(
            db,
            integration,
            "POST",
            f"{CALENDAR_API}/calendars/{quote(s.get('calendar_id', 'primary'), safe='')}/events",
            json={
                "summary": title[:200],
                "description": description,
                "start": {"dateTime": start.astimezone(IST).isoformat(), "timeZone": "Asia/Kolkata"},
                "end": {"dateTime": (start + length).astimezone(IST).isoformat(), "timeZone": "Asia/Kolkata"},
            },
        ),
        "booking",
    )
    return {"booked": True, "when": spoken(start), "event_id": event.get("id", "")}
