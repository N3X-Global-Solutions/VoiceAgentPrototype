"""Call history: every browser, chat and phone call with its transcript, latency and cost.
A client login sees only its own agents' calls, without provider cost."""

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Session, select

from app.api.deps import call_out, can_see_client
from app.core.db import Agent, CallSession, get_session
from app.core.security import Principal, principal

router = APIRouter(tags=["calls"])


@router.get("/api/calls")
def list_calls(agent_id: str | None = None, limit: int = 50, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    query = select(CallSession).order_by(CallSession.started_at.desc()).limit(max(1, min(limit, 500)))
    if agent_id:
        query = query.where(CallSession.agent_id == agent_id)
    if not who.is_admin:
        query = query.where(CallSession.agent_id.in_(select(Agent.id).where(Agent.client_id == who.client_id)))
    return [call_out(c, who) for c in db.exec(query).all()]


@router.get("/api/calls/{call_id}")
def get_call(call_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    call = db.get(CallSession, call_id)
    agent = db.get(Agent, call.agent_id) if call else None
    if not call or (not who.is_admin and (agent is None or not can_see_client(who, agent.client_id))):
        raise HTTPException(404, "Call not found")
    return call_out(call, who)
