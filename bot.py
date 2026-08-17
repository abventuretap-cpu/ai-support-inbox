"""
AI Support Inbox — a Telegram customer support bot with human-in-the-loop
AI-drafted replies.

Concept: customers message the bot as usual. The bot forwards each message
to an operators group along with an AI-generated draft reply. An operator
reviews it and decides — send as-is, edit first, or handle manually.
Nothing ever reaches the customer without explicit operator action.

This mirrors the review pattern used by tools like Cloudflare's
Agentic Inbox (AI drafts, human confirms before sending) — adapted here
to a Telegram support workflow instead of email.

Stack: aiogram 3.x + Google Gemini API + SQLite (see database.py).
"""

import asyncio
import logging
import os
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from dotenv import load_dotenv

load_dotenv()  # must run BEFORE importing ai_agent — it reads env vars at import time

import database as db
from ai_agent import generate_response, DraftGenerationError
from crm_integration import sync_resolved_conversation, sync_booking

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger(__name__)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
if not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN not found. Check your .env file")

OPERATORS_CHAT_ID = os.getenv("OPERATORS_CHAT_ID")
if not OPERATORS_CHAT_ID:
    raise RuntimeError(
        "OPERATORS_CHAT_ID not found. Check your .env file — "
        "see README for how to get a group chat ID."
    )
OPERATORS_CHAT_ID = int(OPERATORS_CHAT_ID)

bot = Bot(token=TELEGRAM_BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())


class OperatorStates(StatesGroup):
    editing_reply = State()


def format_entities(entities: dict) -> str:
    """Formats detected dates/amounts/booking slots as a short line, or '' if nothing found."""
    parts = []
    for d in entities.get("dates", []):
        parts.append(f"📅 \"{d['phrase']}\" → {d['resolved_date']}")
    for b in entities.get("booking_slots", []):
        parts.append(f"🗓️ \"{b['phrase']}\" → {b['resolved_datetime']}")
    for a in entities.get("amounts", []):
        currency = f" {a['currency']}" if a.get("currency") else ""
        parts.append(f"💰 \"{a['phrase']}\" → {a['value']}{currency}")
    return "\n".join(parts)


def review_keyboard(customer_chat_id: int, booking_slots: list[dict] | None = None) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text="✅ Send as-is", callback_data=f"send:{customer_chat_id}"),
            InlineKeyboardButton(text="✏️ Edit & send", callback_data=f"edit:{customer_chat_id}"),
        ],
        [InlineKeyboardButton(text="🔇 Handle manually", callback_data=f"manual:{customer_chat_id}")],
    ]
    if booking_slots:
        # Only the first detected slot gets a button — keeps the keyboard
        # simple; a message rarely has more than one bookable moment.
        slot = booking_slots[0]["resolved_datetime"]
        label = slot.replace("T", " ")[:16]  # "2026-08-16 13:00", compact for the button
        rows.append([InlineKeyboardButton(text=f"📅 Book {label}", callback_data=f"book:{customer_chat_id}:{slot}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- Customer-facing side ----------

async def _safe_generate_response(history: list[dict]) -> dict:
    try:
        return await generate_response(history)
    except DraftGenerationError as e:
        logger.error(f"Draft generation failed: {e}")
        return {
            "reply": "(AI draft unavailable — please write a reply manually.)",
            "dates": [],
            "booking_slots": [],
            "amounts": [],
        }


@dp.message(CommandStart(), F.chat.type == "private", F.chat.id != OPERATORS_CHAT_ID)
async def customer_start(message: Message) -> None:
    db.upsert_conversation(message.chat.id, message.from_user.full_name)
    await message.answer(
        "👋 Hi! Send us your question and our team will get back to you shortly."
    )


@dp.message(F.chat.type == "private", F.chat.id != OPERATORS_CHAT_ID, F.text)
async def customer_message(message: Message) -> None:
    """A customer wrote something — save it, draft a reply, hand off to operators."""
    customer_chat_id = message.chat.id
    customer_name = message.from_user.full_name

    db.upsert_conversation(customer_chat_id, customer_name, is_customer_message=True)
    db.add_message(customer_chat_id, "customer", message.text)
    db.release_conversation(customer_chat_id)  # a new message reopens the conversation for claiming

    history = db.get_history(customer_chat_id)

    result = await _safe_generate_response(history)
    draft = result["reply"]

    db.add_message(customer_chat_id, "ai_draft", draft)

    entities_line = format_entities(result)
    entities_block = f"\n\n{entities_line}" if entities_line else ""

    notification = (
        f"💬 <b>New message from {customer_name}</b> (id: {customer_chat_id})\n\n"
        f"<b>Customer wrote:</b>\n{message.text}\n\n"
        f"<b>🤖 Suggested reply:</b>\n{draft}"
        f"{entities_block}"
    )
    await bot.send_message(
        OPERATORS_CHAT_ID,
        notification,
        parse_mode="HTML",
        reply_markup=review_keyboard(customer_chat_id, result.get("booking_slots")),
    )


def _format_processing_time(seconds: float | None) -> str:
    if seconds is None:
        return ""
    if seconds < 60:
        return f" ({int(seconds)}s)"
    minutes = int(seconds // 60)
    return f" ({minutes}m)"


def _fire_crm_sync(customer_chat_id: int, action: str, operator_name: str, final_reply: str) -> None:
    """
    Fires the HubSpot sync as a background task so a CRM hiccup can never
    delay the actual customer-facing reply, which has already been sent
    by the time this is called.
    """
    conv = db.get_conversation(customer_chat_id)
    customer_name = conv.customer_name if conv else "Unknown"

    history = db.get_history(customer_chat_id, limit=2)
    last_customer_msg = next((m["text"] for m in reversed(history) if m["sender"] == "customer"), "")

    note_text = (
        f"[Telegram Support Bot]\n"
        f"Customer asked: {last_customer_msg}\n"
        f"Resolved by {operator_name} ({action})\n"
        f"Reply sent: {final_reply}"
    )

    task = asyncio.create_task(sync_resolved_conversation(customer_chat_id, customer_name, note_text))
    task.add_done_callback(
        lambda t: t.exception() and logger.warning(f"CRM sync task failed: {t.exception()}")
    )


# ---------- Operator-facing side ----------

@dp.callback_query(F.data.startswith("send:"))
async def handle_send_as_is(callback: CallbackQuery) -> None:
    customer_chat_id = int(callback.data.split(":", 1)[1])
    operator = callback.from_user

    if not db.claim_conversation(customer_chat_id, operator.id, operator.full_name):
        conv = db.get_conversation(customer_chat_id)
        await callback.answer(f"Already handled by {conv.claimed_by_operator_name}", show_alert=True)
        return

    full_history = db.get_history(customer_chat_id)
    draft_messages = [m for m in full_history if m["sender"] == "ai_draft"]
    draft_text = draft_messages[-1]["text"] if draft_messages else None

    if not draft_text:
        await callback.answer("Couldn't find the draft text — try 'Edit & send' instead.", show_alert=True)
        return

    await bot.send_message(customer_chat_id, draft_text)
    db.add_message(customer_chat_id, "operator", draft_text)
    processing_time = db.record_response(customer_chat_id, operator.full_name, "sent_as_is")
    _fire_crm_sync(customer_chat_id, "sent_as_is", operator.full_name, draft_text)

    await callback.message.edit_text(
        callback.message.html_text + f"\n\n✅ <b>RESOLVED</b> — sent as-is by {operator.full_name}"
        f"{_format_processing_time(processing_time)}",
        parse_mode="HTML",
        reply_markup=None,
    )
    await callback.answer("Sent!")


@dp.callback_query(F.data.startswith("edit:"))
async def handle_edit_request(callback: CallbackQuery, state: FSMContext) -> None:
    customer_chat_id = int(callback.data.split(":", 1)[1])
    operator = callback.from_user

    if not db.claim_conversation(customer_chat_id, operator.id, operator.full_name):
        conv = db.get_conversation(customer_chat_id)
        await callback.answer(f"Already handled by {conv.claimed_by_operator_name}", show_alert=True)
        return

    await state.update_data(
        customer_chat_id=customer_chat_id,
        origin_message_id=callback.message.message_id,
        origin_card_text=callback.message.html_text,
    )
    await state.set_state(OperatorStates.editing_reply)

    await callback.message.edit_text(
        callback.message.html_text + f"\n\n✏️ <i>{operator.full_name} is editing a reply...</i>",
        parse_mode="HTML",
        reply_markup=None,
    )
    await callback.message.reply(
        f"✏️ {operator.full_name}, send your reply text now — it will go straight to the customer."
    )
    await callback.answer()


@dp.message(StateFilter(OperatorStates.editing_reply), F.chat.id == OPERATORS_CHAT_ID, F.text)
async def handle_edited_reply(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    customer_chat_id = data["customer_chat_id"]
    origin_message_id = data.get("origin_message_id")
    origin_card_text = data.get("origin_card_text", "")

    await bot.send_message(customer_chat_id, message.text)
    db.add_message(customer_chat_id, "operator", message.text)
    processing_time = db.record_response(customer_chat_id, message.from_user.full_name, "edited")
    _fire_crm_sync(customer_chat_id, "edited", message.from_user.full_name, message.text)

    await message.reply(f"✅ Sent to customer by {message.from_user.full_name}")

    if origin_message_id:
        resolved_note = (
            f"\n\n✅ <b>RESOLVED</b> — edited & sent by {message.from_user.full_name}"
            f"{_format_processing_time(processing_time)}"
        )
        try:
            await bot.edit_message_text(
                chat_id=OPERATORS_CHAT_ID,
                message_id=origin_message_id,
                text=origin_card_text + resolved_note,
                parse_mode="HTML",
            )
        except Exception:
            logger.warning("Could not update the original card message — it may have been deleted.")

    await state.clear()


@dp.callback_query(F.data.startswith("book:"))
async def handle_book_slot(callback: CallbackQuery) -> None:
    _, customer_chat_id_str, slot_iso = callback.data.split(":", 2)
    customer_chat_id = int(customer_chat_id_str)
    operator = callback.from_user

    conv = db.get_conversation(customer_chat_id)
    customer_name = conv.customer_name if conv else "Unknown"

    booked = db.create_booking(slot_iso, customer_chat_id, customer_name)
    if not booked:
        await callback.answer(
            "⚠️ This slot is already booked by someone else — pick a different time.",
            show_alert=True,
        )
        return

    # 1-hour default duration for the CRM meeting — adjust to your business
    # if slots are a different length.
    start_dt = datetime.fromisoformat(slot_iso)
    end_dt = start_dt + timedelta(hours=1)

    hubspot_synced = await sync_booking(customer_chat_id, customer_name, start_dt.isoformat(), end_dt.isoformat())
    crm_note = " (synced to HubSpot calendar)" if hubspot_synced else ""

    label = slot_iso.replace("T", " ")[:16]
    await callback.message.reply(f"📅 Booked: {label} for {customer_name}{crm_note}")
    await callback.answer(f"Booked {label}!")


@dp.callback_query(F.data.startswith("manual:"))
async def handle_manual_takeover(callback: CallbackQuery) -> None:
    customer_chat_id = int(callback.data.split(":", 1)[1])
    operator = callback.from_user

    if not db.claim_conversation(customer_chat_id, operator.id, operator.full_name):
        conv = db.get_conversation(customer_chat_id)
        await callback.answer(f"Already handled by {conv.claimed_by_operator_name}", show_alert=True)
        return

    processing_time = db.record_response(customer_chat_id, operator.full_name, "manual")
    _fire_crm_sync(customer_chat_id, "manual", operator.full_name, "(handled outside the bot)")

    await callback.message.edit_text(
        callback.message.html_text + f"\n\n✅ <b>RESOLVED</b> — claimed by {operator.full_name}, handled manually"
        f"{_format_processing_time(processing_time)}",
        parse_mode="HTML",
        reply_markup=None,
    )
    await callback.answer("Claimed. Reply to the customer directly if you have another channel set up.")


# ---------- Operator utility commands ----------

@dp.message(Command("history"), F.chat.id == OPERATORS_CHAT_ID)
async def cmd_history(message: Message) -> None:
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Usage: /history <customer name or keyword>")
        return

    results = db.search_conversations(parts[1])
    if not results:
        await message.answer("No matching conversations found.")
        return

    lines = ["🔍 <b>Matching conversations:</b>"]
    for r in results:
        lines.append(f"• {r['customer_name']} (id: {r['customer_chat_id']}) — {r['status']}, last: {r['last_message_at'][:16]}")
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("stats"), F.chat.id == OPERATORS_CHAT_ID)
async def cmd_stats(message: Message) -> None:
    stats = db.get_stats()
    avg_time = stats["avg_processing_time_seconds"]
    avg_time_str = _format_processing_time(avg_time).strip(" ()") if avg_time else "n/a"
    acceptance = stats["ai_draft_acceptance_rate"]
    acceptance_str = f"{acceptance:.0%}" if acceptance is not None else "n/a"

    text = (
        "📊 <b>Support stats</b>\n\n"
        f"Total conversations: {stats['total_conversations']}\n"
        f"Closed: {stats['closed_conversations']}\n"
        f"Avg. response time: {avg_time_str}\n"
        f"AI draft accepted as-is: {acceptance_str}"
    )
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("close"), F.chat.id == OPERATORS_CHAT_ID)
async def cmd_close(message: Message) -> None:
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Usage: /close <customer_chat_id> (shown in the notification)")
        return
    db.close_conversation(int(parts[1]))
    await message.answer(f"Conversation {parts[1]} marked as closed.")


async def main() -> None:
    db.init_db()
    logger.info("AI Support Inbox bot starting...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
