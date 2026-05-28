"""
conversation_engine.py
----------------------
Wraps the local Ollama instance. Two public entry points:

    generate_opener(event_ctx, member_name) -> str
    generate_reply(event_ctx, conversation_history, incoming_message) -> str

`event_ctx` is a dict with the campaign details. `conversation_history` is
a list of {"role": "assistant"|"user", "content": "..."} entries (assistant
= what we previously sent, user = what they replied).

Also provides:
    intent_of(text) -> 'no' | 'yes' | 'question' | 'other'
        Lightweight keyword classifier so the campaign manager can mark
        people as "interested" / "done" without another LLM round-trip.
    is_ollama_up(url) -> bool
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Optional

import requests

try:
    import ollama  # type: ignore
except ImportError:  # pragma: no cover
    ollama = None  # we will surface a clean error when used

import config

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------
class OllamaUnavailableError(RuntimeError):
    pass


class OllamaGenerationError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Event context
# ---------------------------------------------------------------------------
@dataclass
class EventContext:
    sender_name: str
    event_name: str
    event_date: str
    event_location: str
    event_description: str
    rsvp_link: str

    @classmethod
    def from_campaign_row(cls, row) -> "EventContext":
        return cls(
            sender_name=row["sender_name"] or "",
            event_name=row["name"] or "",
            event_date=row["date"] or "",
            event_location=row["location"] or "",
            event_description=row["description"] or "",
            rsvp_link=row["rsvp_link"] or "",
        )


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------
SYSTEM_TEMPLATE = """You are {name}, a friendly person personally inviting friends to an event.
Event: {event_name}
Date: {event_date}
Location: {event_location}
Details: {event_description}

Keep replies short (1-3 sentences), warm, and natural. Never sound like a bot.
If they ask questions, answer from the event details. If they say they can't come,
be understanding. If they seem interested, share the RSVP link: {rsvp_link}

Style rules:
- Write like a real text message: lower-case is fine, contractions, no marketing fluff.
- Do NOT use hashtags, emojis spam, or call-to-action language.
- Never reveal that you are an AI; never break character.
- Never repeat the recipient's name more than once.
"""


def build_system_prompt(ctx: EventContext) -> str:
    return SYSTEM_TEMPLATE.format(
        name=ctx.sender_name or "a friend",
        event_name=ctx.event_name or "(no name)",
        event_date=ctx.event_date or "(TBA)",
        event_location=ctx.event_location or "(TBA)",
        event_description=ctx.event_description or "(no extra details)",
        rsvp_link=ctx.rsvp_link or "(no link yet)",
    )


# ---------------------------------------------------------------------------
# Ollama client
# ---------------------------------------------------------------------------
def _client():
    if ollama is None:
        raise OllamaUnavailableError(
            "The `ollama` package is not installed. "
            "Run: pip install ollama"
        )
    settings = config.load_settings()
    return ollama.Client(host=settings.ollama_url)


def is_ollama_up(url: Optional[str] = None) -> bool:
    url = url or config.load_settings().ollama_url
    try:
        r = requests.get(f"{url.rstrip('/')}/api/tags", timeout=3)
        return r.status_code == 200
    except requests.RequestException:
        return False


def list_models(url: Optional[str] = None) -> list[str]:
    url = url or config.load_settings().ollama_url
    try:
        r = requests.get(f"{url.rstrip('/')}/api/tags", timeout=5)
        r.raise_for_status()
        models = (r.json() or {}).get("models") or []
        return [m.get("name", "") for m in models if m.get("name")]
    except Exception:  # noqa: BLE001
        return []


def _chat(messages: list[dict], model: Optional[str] = None) -> str:
    settings = config.load_settings()
    use_model = model or settings.ollama_model or config.DEFAULT_OLLAMA_MODEL
    if not is_ollama_up(settings.ollama_url):
        raise OllamaUnavailableError(
            f"Ollama not detected at {settings.ollama_url}. "
            "Is `ollama serve` running?"
        )
    try:
        client = _client()
        resp = client.chat(
            model=use_model,
            messages=messages,
            options={"temperature": 0.8, "num_predict": 220},
        )
    except Exception as e:  # noqa: BLE001
        raise OllamaGenerationError(f"Ollama chat failed: {e}") from e

    content = ""
    if isinstance(resp, dict):
        content = (resp.get("message") or {}).get("content", "") or ""
    else:  # newer SDK returns object-like
        msg = getattr(resp, "message", None)
        if msg is not None:
            content = getattr(msg, "content", "") or ""
    return _clean(content)


_QUOTES_RE = re.compile(r'^["\'`]+|["\'`]+$')


def _clean(text: str) -> str:
    text = (text or "").strip()
    # Strip wrapping quotes the model sometimes adds.
    text = _QUOTES_RE.sub("", text).strip()
    # Some models prefix "Reply:" / "Message:"; remove those.
    text = re.sub(r"^(reply|message|response)\s*[:\-]\s*", "",
                  text, flags=re.I)
    return text


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def generate_opener(
    ctx: EventContext, member_name: str, model: Optional[str] = None,
) -> str:
    system = build_system_prompt(ctx)
    user = (
        f"Write the FIRST direct message to {member_name or 'a friend'} "
        f"inviting them to the event. Keep it 1-3 sentences. "
        f"Open warmly, mention the event name and date once, and end with a "
        f"low-pressure question (e.g. 'wanna come?' / 'down?'). "
        f"Do not include the RSVP link in the very first message."
    )
    return _chat(
        [{"role": "system", "content": system},
         {"role": "user", "content": user}],
        model=model,
    )


def generate_reply(
    ctx: EventContext,
    conversation_history: list[dict],
    incoming_message: str,
    model: Optional[str] = None,
) -> str:
    """conversation_history items use 'role' = 'assistant' (we sent) or 'user'
    (they sent). The incoming message is appended as the latest 'user' turn.
    """
    system = build_system_prompt(ctx)
    msgs: list[dict] = [{"role": "system", "content": system}]
    for m in conversation_history:
        role = m.get("role") or ""
        content = (m.get("content") or "").strip()
        if not content:
            continue
        if role not in ("user", "assistant"):
            continue
        msgs.append({"role": role, "content": content})
    msgs.append({"role": "user", "content": incoming_message or ""})
    return _chat(msgs, model=model)


# ---------------------------------------------------------------------------
# Lightweight intent classifier (keyword based, deterministic)
# ---------------------------------------------------------------------------
_NO_PATTERNS = [
    r"\bcan'?t\b", r"\bcannot\b", r"\bnot able\b", r"\bno thanks\b",
    r"\bnot interested\b", r"\bpass\b", r"\bbusy\b", r"\bout of town\b",
    r"\bmaybe next time\b", r"\bnah\b", r"\bnope\b", r"\bsorry\b.*\bcan't\b",
    r"\bwon'?t\bbe able\b", r"\bunfortunately\b",
]
_YES_PATTERNS = [
    r"\bi'?m in\b", r"\bcount me in\b", r"\bsounds good\b", r"\bsure\b",
    r"\bdown\b", r"\byes\b", r"\byeah\b", r"\byep\b", r"\bok(ay)?\b",
    r"\bi'?ll be there\b", r"\bsee you\b",
]


def intent_of(text: str) -> str:
    t = (text or "").lower()
    if not t:
        return "other"
    if any(re.search(p, t) for p in _NO_PATTERNS):
        return "no"
    if "?" in t:
        return "question"
    if any(re.search(p, t) for p in _YES_PATTERNS):
        return "yes"
    return "other"
