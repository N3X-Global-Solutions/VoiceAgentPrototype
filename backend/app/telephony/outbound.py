"""Placing outbound calls (the Phone playground, a lead's "Call now", campaigns) and learning how
calls that never reached the agent ended: no answer, busy or failed.

Each call gets a signed status-callback URL that the provider calls when the call ends. Calls that
connect to the agent are finished by the voice pipeline instead; if a provider never reports back,
sweep_stale_dials() marks a call that is still "dialing" after DIAL_TIMEOUT_SECS as not answered.
"""

import hmac
from datetime import timedelta
from urllib.parse import urlencode

from fastapi import HTTPException
from sqlmodel import Session, select

from app.core import config
from app.core.db import Agent, CallSession, PhoneLine
from app.core.security import sign_value
from app.outreach.leads import aware, finish_unconnected_call, now
from app.telephony import providers as telephony

DIAL_TIMEOUT_SECS = 150  # ringing plus the provider's call flow; longer than any real answer delay


def status_url(call_id: str) -> str:
    if not config.PUBLIC_BASE_URL.startswith("https://"):
        return ""
    return f"{config.PUBLIC_BASE_URL}/telephony/status/{call_id}?{urlencode({'sig': sign_value(call_id)})}"


def valid_status_signature(call_id: str, sig: str) -> bool:
    return hmac.compare_digest(sig.encode(), sign_value(call_id).encode())


async def place_call(
    db: Session,
    agent: Agent,
    to: str,
    *,
    line: PhoneLine | None = None,
    provider: str | None = None,
    lead_id: str = "",
    campaign_id: str = "",
) -> CallSession:
    """Create the call record and dial. If dialling fails, the record is marked failed (and its
    lead/campaign entry updated) before the HTTPException is re-raised. Commits as it goes, so no
    database lock is held while waiting on the provider."""
    call = CallSession(
        agent_id=agent.id,
        agent_version=agent.version,
        channel=line.provider if line else provider or "",
        direction="outbound",
        phone_number=to,
        line_id=line.id if line else "",
        lead_id=lead_id,
        campaign_id=campaign_id,
        status="dialing",
    )
    db.add(call)
    db.commit()
    db.refresh(call)
    callback = status_url(call.id)
    try:
        if line:
            sid = await telephony.dial_line(line, to, agent.id, call.id, callback)
        elif provider == "twilio":
            sid = await telephony.dial_twilio(to, agent.id, call.id, callback)
        else:
            sid = await telephony.dial_exotel(to, agent.id, call.id, callback)
    except HTTPException as e:
        db.refresh(call)
        finish_unconnected_call(db, call, "failed", str(e.detail))
        db.commit()
        raise
    db.refresh(call)
    call.provider_call_id = sid
    db.add(call)
    db.commit()
    return call


# Provider words for how a call ended, for calls that never reached the agent.
_BUSY = {"busy", "user_busy", "call_rejected", "rejected"}
_NO_ANSWER = {"no-answer", "no_answer", "noanswer", "timeout", "no_user_response", "originator_cancel"}
_FAILED = {"failed", "canceled", "cancelled", "cancel", "unallocated_number", "invalid_number_format"}
_FINAL = _BUSY | _NO_ANSWER | _FAILED | {"completed", "normal_clearing"}


def apply_provider_status(db: Session, call_id: str, data: dict[str, str]) -> None:
    """Exotel (Status), Twilio (CallStatus) or Plivo (CallStatus, HangupCause) reporting the end of
    a call. Only changes calls still "dialing": answered calls are finished by the voice pipeline."""
    status = (data.get("Status") or data.get("CallStatus") or "").strip().lower()
    cause = (data.get("HangupCause") or data.get("hangup_cause") or "").strip().lower()
    words = {status, cause} - {""}
    if not words & _FINAL:
        return  # ringing, in-progress...: not the end yet
    call = db.get(CallSession, call_id)
    if call is None or call.status != "dialing":
        return
    if words & _BUSY:
        finish_unconnected_call(db, call, "busy")
    elif words & _NO_ANSWER:
        finish_unconnected_call(db, call, "no_answer")
    elif words & _FAILED:
        finish_unconnected_call(db, call, "failed", f"The call could not be connected ({cause or status}).")
    else:  # "completed" but the agent's audio never connected
        finish_unconnected_call(db, call, "failed", "The call was answered, but the agent's audio stream never connected. Check the number's call flow.")
    db.commit()


def sweep_stale_dials(db: Session) -> int:
    """Calls still "dialing" long after they were placed never connected: mark them not answered."""
    cutoff = now() - timedelta(seconds=DIAL_TIMEOUT_SECS)
    stale = [c for c in db.exec(select(CallSession).where(CallSession.status == "dialing")).all() if aware(c.started_at) < cutoff]
    for call in stale:
        finish_unconnected_call(db, call, "no_answer")
    if stale:
        db.commit()
    return len(stale)
