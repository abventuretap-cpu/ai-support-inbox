"""
HubSpot CRM integration — logs resolved conversations as Contacts + Notes.

This is intentionally optional: if HUBSPOT_ACCESS_TOKEN isn't set, the bot
runs exactly as before, CRM-free. When it is set, every resolved
conversation gets synced so a real sales/support team sees it inside the
CRM they already use — not just as Telegram chat history.

Uses HubSpot's CRM API v3 directly over HTTP (no SDK dependency) so the
exact requests being made are fully visible in this one file — useful
both for debugging and for a client reviewing what the integration
actually does.

Docs: https://developers.hubspot.com/docs/api/crm/contacts
"""

import logging
import os

import aiohttp

logger = logging.getLogger(__name__)

HUBSPOT_ACCESS_TOKEN = os.getenv("HUBSPOT_ACCESS_TOKEN")
HUBSPOT_ENABLED = bool(HUBSPOT_ACCESS_TOKEN)

BASE_URL = "https://api.hubapi.com"
TELEGRAM_ID_PROPERTY = "telegram_chat_id"  # custom contact property — see README for setup


class CRMSyncError(Exception):
    pass


def _headers() -> dict:
    return {
        "Authorization": f"Bearer {HUBSPOT_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }


async def _find_contact_by_telegram_id(session: aiohttp.ClientSession, chat_id: int) -> str | None:
    search_body = {
        "filterGroups": [
            {"filters": [{"propertyName": TELEGRAM_ID_PROPERTY, "operator": "EQ", "value": str(chat_id)}]}
        ]
    }
    async with session.post(
        f"{BASE_URL}/crm/v3/objects/contacts/search", json=search_body, headers=_headers()
    ) as resp:
        if resp.status != 200:
            raise CRMSyncError(f"Contact search failed: {resp.status} {await resp.text()}")
        data = await resp.json()

    results = data.get("results", [])
    return results[0]["id"] if results else None


async def _create_contact(session: aiohttp.ClientSession, chat_id: int, customer_name: str) -> str:
    body = {
        "properties": {
            "firstname": customer_name,
            TELEGRAM_ID_PROPERTY: str(chat_id),
        }
    }
    async with session.post(
        f"{BASE_URL}/crm/v3/objects/contacts", json=body, headers=_headers()
    ) as resp:
        if resp.status not in (200, 201):
            raise CRMSyncError(f"Contact creation failed: {resp.status} {await resp.text()}")
        data = await resp.json()
    return data["id"]


async def _log_note(session: aiohttp.ClientSession, contact_id: str, note_text: str) -> None:
    body = {
        "properties": {
            "hs_note_body": note_text,
            "hs_timestamp": _now_ms(),
        },
        "associations": [
            {
                "to": {"id": contact_id},
                "types": [
                    {"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 202}  # note-to-contact
                ],
            }
        ],
    }
    async with session.post(
        f"{BASE_URL}/crm/v3/objects/notes", json=body, headers=_headers()
    ) as resp:
        if resp.status not in (200, 201):
            raise CRMSyncError(f"Note creation failed: {resp.status} {await resp.text()}")


async def _create_meeting(
    session: aiohttp.ClientSession,
    contact_id: str,
    title: str,
    start_iso: str,
    end_iso: str,
) -> str:
    """
    Creates a Meeting engagement associated with a contact.

    Note: this logs the meeting inside the CRM record's timeline — it does
    NOT automatically appear in a synced Google/Outlook calendar unless
    the HubSpot account owner has Calendar Sync configured separately.
    That's a HubSpot platform limitation, not something this integration
    can work around from the API side.
    """
    from datetime import datetime

    # HubSpot's meeting time properties expect Unix ms (a "long"), not an
    # ISO string — unlike hs_timestamp on notes. Convert here.
    start_ms = int(datetime.fromisoformat(start_iso).timestamp() * 1000)
    end_ms = int(datetime.fromisoformat(end_iso).timestamp() * 1000)

    body = {
        "properties": {
            "hs_timestamp": _now_ms(),
            "hs_meeting_title": title,
            "hs_meeting_start_time": start_ms,
            "hs_meeting_end_time": end_ms,
            "hs_meeting_outcome": "SCHEDULED",
        },
        "associations": [
            {
                "to": {"id": contact_id},
                "types": [
                    {"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 200}  # meeting-to-contact
                ],
            }
        ],
    }
    async with session.post(
        f"{BASE_URL}/crm/v3/objects/meetings", json=body, headers=_headers()
    ) as resp:
        if resp.status not in (200, 201):
            raise CRMSyncError(f"Meeting creation failed: {resp.status} {await resp.text()}")
        data = await resp.json()
    return data["id"]


def _now_ms() -> int:
    import time
    return int(time.time() * 1000)


async def sync_resolved_conversation(chat_id: int, customer_name: str, note_text: str) -> None:
    """
    Upserts a contact by Telegram chat ID and logs a note with the
    conversation summary. Fails silently (logs a warning) rather than
    raising — a CRM hiccup should never block the actual customer-facing
    flow, which has already completed by the time this runs.
    """
    if not HUBSPOT_ENABLED:
        return

    try:
        async with aiohttp.ClientSession() as session:
            contact_id = await _find_contact_by_telegram_id(session, chat_id)
            if not contact_id:
                contact_id = await _create_contact(session, chat_id, customer_name)
            await _log_note(session, contact_id, note_text)
        logger.info(f"Synced conversation for chat {chat_id} to HubSpot (contact {contact_id})")
    except Exception as e:
        logger.warning(f"HubSpot sync failed for chat {chat_id}: {e}")


async def sync_booking(chat_id: int, customer_name: str, start_iso: str, end_iso: str) -> bool:
    """
    Upserts a contact and creates a Meeting engagement for a confirmed
    booking. Returns True on success, False on failure (logged as a
    warning) — the booking itself is already safely recorded in the local
    database by this point, so a HubSpot failure here doesn't lose the
    booking, just the CRM visibility of it.
    """
    if not HUBSPOT_ENABLED:
        return False

    try:
        async with aiohttp.ClientSession() as session:
            contact_id = await _find_contact_by_telegram_id(session, chat_id)
            if not contact_id:
                contact_id = await _create_contact(session, chat_id, customer_name)
            await _create_meeting(session, contact_id, "Booked via Telegram Support Bot", start_iso, end_iso)
        logger.info(f"Synced booking for chat {chat_id} to HubSpot (contact {contact_id})")
        return True
    except Exception as e:
        logger.warning(f"HubSpot booking sync failed for chat {chat_id}: {e}")
        return False
