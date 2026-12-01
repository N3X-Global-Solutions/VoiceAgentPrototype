"""Knowledge base: documents a client's agents answer from (app.outreach.knowledge)."""

import base64
import binascii
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from app.api.deps import client_or_404
from app.core.db import Agent, KnowledgeDoc, get_session
from app.core.security import Principal, principal
from app.outreach import knowledge
from app.outreach.leads import now

router = APIRouter(tags=["knowledge base"])


class DocIn(BaseModel):
    kind: Literal["text", "file", "url"] = "text"
    title: str = Field(default="", max_length=160)
    content: str = Field(default="", max_length=knowledge.MAX_DOC_CHARS)  # text
    filename: str = Field(default="", max_length=200)  # file
    data_base64: str = ""  # file
    url: str = Field(default="", max_length=2000)  # url
    all_agents: bool = True
    agent_ids: list[str] = Field(default_factory=list)


class DocUpdate(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    content: str = Field(max_length=knowledge.MAX_DOC_CHARS)
    all_agents: bool = True
    agent_ids: list[str] = Field(default_factory=list)


def _doc_or_404(db: Session, doc_id: str, who: Principal) -> KnowledgeDoc:
    doc = db.get(KnowledgeDoc, doc_id)
    if doc is None or not (who.is_admin or who.client_id == doc.client_id):
        raise HTTPException(404, "Document not found")
    return doc


def _agents(db: Session, client_id: str, all_agents: bool, agent_ids: list[str]) -> list[str]:
    if all_agents:
        return []
    mine = {a.id for a in db.exec(select(Agent).where(Agent.client_id == client_id)).all()}
    chosen = [a for a in dict.fromkeys(agent_ids) if a in mine]
    if not chosen:
        raise HTTPException(422, "Pick at least one agent, or use it for all agents.")
    return chosen


def doc_out(doc: KnowledgeDoc, full: bool = False) -> dict:
    data = doc.model_dump()
    if not full:
        data["content"] = doc.content[:400]
    return data


@router.get("/api/knowledge")
def list_docs(client_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    client_or_404(db, who, client_id)
    docs = db.exec(select(KnowledgeDoc).where(KnowledgeDoc.client_id == client_id).order_by(KnowledgeDoc.created_at.desc())).all()
    agents = db.exec(select(Agent).where(Agent.client_id == client_id)).all()
    # Per agent: how much knowledge it gets, and whether that fits in its prompt or is searched.
    usage = []
    for agent in agents:
        size = sum(d.chars for d in docs if d.all_agents or agent.id in (d.agent_ids or []))
        usage.append({"agent_id": agent.id, "chars": size, "mode": "none" if size == 0 else "prompt" if size <= knowledge.KB_PROMPT_CHARS else "search"})
    return {
        "items": [doc_out(d) for d in docs],
        "agents": usage,
        "limits": {"prompt_chars": knowledge.KB_PROMPT_CHARS, "doc_chars": knowledge.MAX_DOC_CHARS, "client_chars": knowledge.MAX_CLIENT_CHARS},
    }


@router.get("/api/knowledge/{doc_id}")
def get_doc(doc_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    return doc_out(_doc_or_404(db, doc_id, who), full=True)


@router.post("/api/clients/{client_id}/knowledge", status_code=201)
async def add_doc(client_id: str, body: DocIn, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    client_or_404(db, who, client_id)
    title, source = body.title.strip(), ""
    if body.kind == "text":
        content = knowledge.clean_text(body.content)
    elif body.kind == "file":
        try:
            data = base64.b64decode(body.data_base64, validate=True)
        except (binascii.Error, ValueError) as e:
            raise HTTPException(422, "The file couldn't be read. Try again.") from e
        content = knowledge.extract_file(body.filename, data)
        source = body.filename
        title = title or body.filename.rsplit(".", 1)[0]
    else:
        page_title, content = await knowledge.fetch_url(body.url.strip())
        source = body.url.strip()
        title = title or page_title
    content = content[: knowledge.MAX_DOC_CHARS]
    knowledge.check_sizes(db, client_id, content)
    doc = KnowledgeDoc(
        client_id=client_id,
        title=(title or "Untitled")[:160],
        kind=body.kind,
        source=source,
        content=content,
        chars=len(content),
        all_agents=body.all_agents,
        agent_ids=_agents(db, client_id, body.all_agents, body.agent_ids),
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return doc_out(doc, full=True)


@router.put("/api/knowledge/{doc_id}")
def update_doc(doc_id: str, body: DocUpdate, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    doc = _doc_or_404(db, doc_id, who)
    content = knowledge.clean_text(body.content)
    knowledge.check_sizes(db, doc.client_id, content, replacing=doc.id)
    doc.title = body.title.strip()
    doc.content = content
    doc.chars = len(content)
    doc.all_agents = body.all_agents
    doc.agent_ids = _agents(db, doc.client_id, body.all_agents, body.agent_ids)
    doc.updated_at = now()
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return doc_out(doc, full=True)


@router.delete("/api/knowledge/{doc_id}", status_code=204)
def delete_doc(doc_id: str, who: Principal = Depends(principal), db: Session = Depends(get_session)):
    db.delete(_doc_or_404(db, doc_id, who))
    db.commit()
