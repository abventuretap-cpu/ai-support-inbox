# AI Support Inbox — Telegram Support Bot with Human-in-the-Loop AI Drafts

A Telegram customer support bot where an AI agent drafts a reply to every
incoming customer message, but a human operator always reviews and
approves it before anything is sent. Nothing reaches the customer
automatically.

## Problem it solves

Support teams spend most of their time writing repetitive replies from
scratch. This bot gives operators a ready draft for every message — pulled
from conversation history and a simple FAQ knowledge base — so they can
approve, tweak, or override it in seconds instead of typing from zero,
while staying fully in control of what customers actually receive.

## How it works

1. A customer messages the bot.
2. The bot saves the message and asks Gemini to draft a reply, using the
   conversation history and an editable FAQ file as context.
3. The draft is posted to a private operators group, along with the
   original message and three actions: **Send as-is**, **Edit & send**,
   or **Handle manually**.
4. Whichever operator acts first claims the conversation — this prevents
   two operators answering the same customer at once.
5. The bot relays the operator's final message (AI draft or edited text)
   back to the customer.

## Why this design (not a fully autonomous bot)

Fully automated AI replies are risky for real support: wrong answers,
tone problems, or promises the business can't keep. This follows the same
pattern used by tools like Cloudflare's Agentic Inbox — the AI prepares,
a human decides. It's a safer, more realistic sell for a support-automation
client than "an AI that replies on its own."

## Stack

- **aiogram 3.x** — async Telegram bot framework, with FSM for the
  "type your edited reply" flow
- **Google Gemini API** (`google-genai`) — draft generation grounded in
  conversation history + FAQ context
- **SQLite** (`database.py`) — conversation and message history, survives
  restarts, no external database server needed
- **Docker** — containerized for deployment on any hosting provider

## Running locally

```bash
git clone <repo>
cd support-bot
pip install -r requirements.txt
cp .env.example .env
# fill in TELEGRAM_BOT_TOKEN, GEMINI_API_KEY, and OPERATORS_CHAT_ID in .env
python bot.py
```

Edit `faq.txt` with real business info — the bot picks up changes on the
next message, no restart needed.

## Operator commands (in the operators group)

- `/history <name or keyword>` — search past conversations
- `/close <customer_chat_id>` — mark a conversation as resolved

## CRM integration

Includes a working example integration with HubSpot (`crm_integration.py`) —
resolved conversations are logged as Contacts + Notes via HubSpot's REST
API. The same pattern (authenticate, find-or-create a contact, log an
activity) applies directly to Pipedrive, Salesforce, Bitrix24, or a
custom in-house system — swapping the HTTP calls in that one file is
normally all that's needed to point it at a different CRM.

## Possible extensions for a client project

- Multiple specialized knowledge bases (e.g. billing vs technical support)
- Analytics: response time, AI-draft acceptance rate
- Escalation rules (auto-flag urgent keywords)
- Support for WhatsApp Business API or a web chat widget — the AI-draft
  and human-review logic here is not Telegram-specific and can be adapted
  to other channels with the same core flow
