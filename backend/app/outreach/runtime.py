"""What an agent knows on a particular call: its config with the lead's {{variables}} filled in, a
note about who it's talking to, its knowledge base and built-in tools (knowledge search, calendar).
Used by voice calls and the chat test."""

from dataclasses import dataclass

from sqlmodel import Session

from app.agents.models import AgentConfig
from app.core.db import Agent, Lead
from app.outreach.builtin_tools import BuiltinTool, builtin_tools
from app.outreach.knowledge import knowledge_for, docs_for_agent
from app.outreach.leads import lead_variables, render

_RENDERED = ("greeting", "instructions", "goodbye_message", "nudge_message", "repeat_message")


@dataclass
class CallSetup:
    cfg: AgentConfig  # with {{variables}} filled in
    system_prompt: str
    tools: list[BuiltinTool]  # knowledge-base search, calendar booking...


def _about(lead: Lead, direction: str) -> str:
    values = lead_variables(lead)
    lines = [f"- {label}: {values[key]}" for key, label in (("name", "Name"), ("phone", "Phone"), ("email", "Email")) if values.get(key)]
    lines += [f"- {k.replace('_', ' ')}: {v}" for k, v in (lead.fields or {}).items() if v not in (None, "")]
    if lead.summary:
        lines.append(f"- Last conversation: {lead.summary}")
    if lead.callback_time:
        lines.append(f"- They asked to be called back: {lead.callback_time}")
    if not lines:
        return ""
    who = "You are calling this person." if direction == "outbound" else "This person is calling you."
    return (
        f"About the person on this call (from the business's records). {who} Use their name naturally. "
        "Don't read these details out unless they help.\n" + "\n".join(lines)
    )


def prepare_call(db: Session, agent: Agent, cfg: AgentConfig, lead: Lead | None = None, direction: str = "inbound") -> CallSetup:
    values = lead_variables(lead)
    cfg = cfg.model_copy(update={k: render(getattr(cfg, k), values) for k in _RENDERED})
    sections = [cfg.system_prompt()]
    if lead is not None and (about := _about(lead, direction)):
        sections.append(about)
    knowledge = knowledge_for(docs_for_agent(db, agent))
    if knowledge.prompt:
        sections.append(knowledge.prompt)
    tools, tool_prompts = builtin_tools(db, agent, lead, knowledge.search_docs)
    # A tool the client defined with the same name wins over ours.
    tools = [t for t in tools if t.name not in {x.name for x in cfg.tools}]
    sections += tool_prompts
    return CallSetup(cfg=cfg, system_prompt="\n\n".join(sections), tools=tools)
