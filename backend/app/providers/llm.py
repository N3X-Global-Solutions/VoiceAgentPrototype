"""One-off AI-model requests outside calls (chat tests, translation, after-call analysis): cost
metering and JSON replies. The chat test keeps its own request loop in app.api.testing."""

import json
import re

import httpx
from loguru import logger
from sqlmodel import Session

from app.core.db import UsageCharge
from app.providers import catalog
from app.providers.factory import chat_request


class LLMError(Exception):
    pass


def record_llm_charge(db: Session, provider: str, usage: dict, source: str, agent_id: str = "") -> float:
    """Record what one completion cost against the provider (Usage page). Returns the cost in INR."""
    prices = catalog.part(provider, "llm")["prices"]
    prompt = usage.get("prompt_tokens") or 0
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    completion = usage.get("completion_tokens") or 0
    cost = (
        max(prompt - cached, 0) / 1e6 * prices["input"].rate
        + cached / 1e6 * prices["cached"].rate
        + completion / 1e6 * prices["output"].rate
    )
    try:
        db.add(UsageCharge(provider=provider, source=source, agent_id=agent_id, amount_inr=round(cost, 6), input_tokens=prompt, output_tokens=completion))
        db.commit()
    except Exception as e:  # metering must never break the job itself
        db.rollback()
        logger.warning(f"Could not record {source} usage: {e}")
    return cost


async def complete(provider: str, messages: list[dict], *, temperature: float = 0.2, max_tokens: int = 400) -> dict:
    """One chat completion without tools. Returns the raw OpenAI-style response; raises LLMError."""
    url, headers, extra = chat_request(provider)
    payload = {"messages": messages, "temperature": temperature, "max_tokens": max_tokens, **extra}
    async with httpx.AsyncClient(timeout=45) as client:
        for attempt in range(2):  # one retry for a transient overload / rate limit
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code in (429, 503) and attempt == 0:
                continue
            break
    if resp.status_code >= 300:
        raise LLMError(f"AI provider error {resp.status_code}: {resp.text[:300]}")
    return resp.json()


def reply_text(data: dict) -> str:
    return (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""


def parse_json_reply(text: str) -> dict:
    """The JSON object in a model reply, tolerating code fences, a thinking block or extra words."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    text = text.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise LLMError(f"No JSON in the reply: {text[:200]}")
    try:
        value = json.loads(text[start : end + 1])
    except json.JSONDecodeError as e:
        raise LLMError(f"Could not parse the reply: {e}") from e
    if not isinstance(value, dict):
        raise LLMError("The reply is not a JSON object")
    return value
