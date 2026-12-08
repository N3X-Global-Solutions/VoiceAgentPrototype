"""The agent's own end_call tool, shared by the voice pipeline and the text-chat test. Other tools
(knowledge search, calendar booking, the client's custom tools) come from app.outreach.runtime."""

from app.agents.models import AgentConfig

END_CALL_DESCRIPTION = (
    "Hang up the call. Use it only after the caller clearly says goodbye, asks to end the call, "
    "or confirms they need nothing else. Never use it right after the caller answers your question "
    "or shares information: reply to them instead."
)


def openai_tools(cfg: AgentConfig) -> list[dict]:
    """The agent's own tool definitions (end_call) in OpenAI chat-completions format."""
    if not cfg.end_call_enabled:
        return []
    return [{"type": "function", "function": {"name": "end_call", "description": END_CALL_DESCRIPTION, "parameters": {"type": "object", "properties": {}, "required": []}}}]
