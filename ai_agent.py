"""
Draft reply generation for the support bot.

A single Gemini call returns both the drafted reply AND the extracted
dates/amounts together, in one structured response. This used to be two
separate calls — one for the reply, one for entity extraction — but that
let them disagree with each other: the draft might say "tomorrow" while
the separately-extracted entity correctly resolved to "the day after
tomorrow". One call with one shared understanding of "today" fixes that,
and is faster and cheaper besides.

Everything here stays purely advisory — nothing sends anything to the
customer on its own (see bot.py: every send requires an explicit operator
action).
"""

import asyncio
import json
import os
from datetime import datetime
from pathlib import Path

from google import genai
from google.genai import types

MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 2

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
if not GEMINI_API_KEY:
    raise RuntimeError("GEMINI_API_KEY not found. Check your .env file")

MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-flash-latest")
FAQ_PATH = Path(__file__).parent / "faq.txt"

client = genai.Client(api_key=GEMINI_API_KEY)


def _load_faq() -> str:
    if FAQ_PATH.exists():
        return FAQ_PATH.read_text(encoding="utf-8")
    return ""


RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {
            "type": "string",
            "description": (
                "The drafted reply, ready to send, in the customer's language. "
                "Any relative date/time the customer used (e.g. 'the day after "
                "tomorrow') must appear in the reply as a concrete resolved date "
                "(e.g. 'Sunday, August 16' or a locally natural equivalent), "
                "never repeated back as the vague original phrase."
            ),
        },
        "dates": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "phrase": {"type": "string", "description": "The original phrase, e.g. 'the day after tomorrow'"},
                    "resolved_date": {"type": "string", "description": "Resolved to YYYY-MM-DD"},
                },
                "required": ["phrase", "resolved_date"],
            },
        },
        "booking_slots": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "phrase": {"type": "string", "description": "The original phrase, e.g. 'the day after tomorrow at 1pm'"},
                    "resolved_datetime": {
                        "type": "string",
                        "description": "Resolved to ISO 8601, e.g. '2026-08-16T13:00:00'. Only include when BOTH a date and a specific time are given together — not for date-only or time-only mentions.",
                    },
                },
                "required": ["phrase", "resolved_datetime"],
            },
        },
        "amounts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "phrase": {"type": "string", "description": "The original phrase, e.g. 'two hundred bucks'"},
                    "value": {"type": "string", "description": "Resolved numeric value, e.g. '200'"},
                    "currency": {"type": "string", "description": "Currency if identifiable, else empty string"},
                },
                "required": ["phrase", "value", "currency"],
            },
        },
    },
    "required": ["reply", "dates", "booking_slots", "amounts"],
}


def _build_prompt(history: list[dict], faq_text: str) -> str:
    convo = "\n".join(f"{m['sender']}: {m['text']}" for m in history)
    today = datetime.now().strftime("%Y-%m-%d (%A)")

    prompt = (
        f"Today's date is {today}. You are an experienced, friendly customer "
        "support agent — not a generic chatbot. Write the way a thoughtful "
        "human teammate would: natural phrasing, warm but professional, no "
        "corporate filler like 'I understand your concern' or 'Thank you for "
        "reaching out'. Get straight to being helpful. Vary your sentence "
        "structure — don't default to the same opening every time. Match the "
        "customer's language.\n\n"
        "DATES: if the customer used a relative date/time expression "
        "('tomorrow', 'the day after tomorrow', 'next Monday', 'in an hour'), "
        "resolve it against today's date and use the concrete resolved date "
        "in your reply — never just echo back the vague original wording. "
        "Also list every such date in the 'dates' field of your response, "
        "with both the original phrase and the resolved YYYY-MM-DD date.\n\n"
        "BOOKING SLOTS: if the customer mentions BOTH a date AND a specific "
        "time together (e.g. 'the day after tomorrow at 1pm', 'tomorrow "
        "morning at 10'), also list it separately in 'booking_slots' with "
        "the resolved full datetime (YYYY-MM-DDTHH:MM:SS). Skip this field "
        "for date-only or time-only mentions — only include it when a "
        "specific bookable moment is clearly stated.\n\n"
        "AMOUNTS: similarly, if a monetary amount is mentioned in words "
        "('two hundred bucks'), list it in the 'amounts' field with the "
        "resolved numeric value and currency if identifiable.\n\n"
        "CRITICAL: You have no access to any booking system, calendar, or "
        "database — only the FAQ text and this conversation transcript. "
        "Never invent specific facts that aren't literally present in them: "
        "no made-up confirmation times, order statuses, names of other "
        "staff, or 'I've checked and...' claims. If the customer asks you "
        "to confirm or look up something you have no real data for, say "
        "plainly that you'll need to check and get back to them, or that "
        "you're escalating to a human — never fabricate a plausible-sounding "
        "answer to fill the gap.\n\n"
    )
    if faq_text.strip():
        prompt += f"Knowledge base (use this if relevant):\n{faq_text}\n\n"
    prompt += f"Conversation so far:\n{convo}\n\nDraft your response now."
    return prompt


class DraftGenerationError(Exception):
    pass


async def _call_gemini_with_retry(contents, config=None, max_retries=MAX_RETRIES):
    last_error: Exception | None = None
    for attempt in range(max_retries):
        try:
            kwargs = {"model": MODEL_NAME, "contents": contents}
            if config is not None:
                kwargs["config"] = config
            return client.models.generate_content(**kwargs)
        except Exception as e:
            last_error = e
            is_transient = "503" in str(e) or "429" in str(e) or "UNAVAILABLE" in str(e)
            if is_transient and attempt < max_retries - 1:
                await asyncio.sleep(RETRY_DELAY_SECONDS * (2 ** attempt))
                continue
            raise DraftGenerationError(f"Gemini API call failed: {e}") from e
    raise DraftGenerationError(f"Gemini API call failed after {max_retries} attempts: {last_error}")


async def generate_response(history: list[dict]) -> dict:
    """
    Returns {"reply": str, "dates": [...], "amounts": [...]} in one call,
    so the draft text and the extracted entities are always consistent
    with each other.
    """
    faq_text = _load_faq()
    prompt = _build_prompt(history, faq_text)
    response = await _call_gemini_with_retry(
        prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=RESPONSE_SCHEMA,
        ),
    )
    return json.loads(response.text)
