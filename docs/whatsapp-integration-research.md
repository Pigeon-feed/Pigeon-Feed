# WhatsApp Integration — Research Note (Not Planned, Not Implemented)

**Status:** Researched only. **Not** planned for implementation, and **not** being built
right now. This document exists so that, when the time is right, we can start from this
research instead of re-doing it.

**Last researched:** 2026-08-18

---

## Why this was researched

The goal was a WhatsApp bot that behaves like the Telegram side of the bot: a **per-user,
personalized** job feed. Instead of blasting a user the whole raw list of jobs (the feed
produces thousands per day), each user would get only the jobs that match their preferences,
through the same onboarding + matching logic already used for Telegram.

## Decision: do not build it now

We are intentionally **not** implementing a WhatsApp bot at this stage. Reasons:

1. **Not enough Telegram users yet.** The personalized matching is the product. It is not
   proven at scale on Telegram, so adding a third delivery surface is premature.
2. **WhatsApp is not clearly a better option right now.** The free / no-verification paths
   carry real ban risk, and the official path costs money and needs business verification.
3. **The core matching logic needs more work first.** Improvements to scoring, onboarding,
   and delivery on the existing Telegram/Discord paths come before a new platform.

When Telegram usage is healthy and the core logic is solid, revisit this note.

---

## Context: the two integrations we already have

- **Telegram (personalized).** `bot/telegram_service/broadcaster.py` fans a job out to its
  category subscribers, ranks each user by a 7-signal soft score, gates by a per-user source
  bar + relevance floor, de-dups via a `pushed` ledger, and sends through an outbox with
  anti-spam (first message in a window rings, the rest are silent). Onboarding is a 6-step
  button wizard that captures category, location, experience, job type, match breadth, and an
  optional free-text "ideal role" → semantic vector.
- **Discord (broadcast).** `bot/discord_service/discord_broadcaster.py` applies one hard filter
  (internship, or experience ≤ `DISCORD_MAX_EXP_YEARS`, default 2) and routes the job to one
  category channel. No per-user data, no onboarding, no personalization.

The bot is structured so delivery is a **separate layer per platform** (`TelegramBroadcaster`,
`DiscordBroadcaster`). A future `WhatsAppBroadcaster` would slot into the same place and reuse
the scoring/onboarding unchanged — only the send step differs.

---

## WhatsApp research findings

### Hard constraint: every WhatsApp identity needs a phone number

There is **no numberless WhatsApp**. Every account is registered to a phone number. In 2026
WhatsApp is adding **usernames** (reservable now, rolling out later in the year), but Meta's
own docs and press confirm a username only *hides* the number from other users — you still must
register with a real number. No open-source project can remove this; it is the protocol identity.

So any WhatsApp delivery requires *some* number. The question is only which number, and how to
keep it safe.

### Option A — Meta WhatsApp Business Cloud API (official)

- API access is free, but **sending is metered**. Since 2025-07-01 Meta charges per message.
- Free only for: service messages (replies inside the 24h window after a user messages you),
  utility/authentication templates sent inside an open service window, and Free Entry Point
  windows (72h). A business-initiated job alert outside a window needs a pre-approved template,
  which is billed. India rates roughly ₹0.13 (utility) / ₹0.86 (marketing) per message.
- Requires: a Meta Business account, **business verification (1–5 business days, needs
  GST/incorporation docs)**, a **separate business phone number** (a Cloud API number cannot be
  your personal WhatsApp), and template approval (24–48h).
- New accounts capped at 250 unique business-initiated recipients per 24h until verified.
- **Verdict:** does not meet the free + immediate + proactive-alert goal. Keep as a future
  paid/production option only.

### Option B — Own-number unofficial clients (no Meta verification, no per-message fee)

These link an **existing personal/business number** as a device via QR / pairing code and speak
WhatsApp Web's protocol. No verification, no templates, no per-message cost.

- **Baileys** (Node, WebSocket, no browser) — light, MIT, actively maintained (~950k weekly
  downloads). **Best free pick.** Needs a small Node process; the Python bot would call it over
  a local REST bridge, or a hosted gateway (see C) instead.
- **whatsapp-web.js** (Node, drives a real Chromium per session) — heavier, and 2025–26
  community ban reports are worse than Baileys. Less ideal.
- **Ban risk is real.** Own-number automation breaks WhatsApp's Terms of Service. Risk tracks
  behavior: bulk/cold outbound, identical spam, thousands/day, data-center IPs, headless Chrome
  → high risk. Small volume, human-paced, replies-to-inbound, residential IP, actively-used
  number → lower risk.

### Option C — Hosted own-number gateways (no Meta verification, flat monthly fee)

They run the WhatsApp Web connection for you; you call a REST API from Python (clean fit with
the existing `BotClient`). Still own-number, so ToS/ban risk remains, but no browser to baby-sit.

- Whapi.Cloud: free-forever sandbox (too small — ~150 msgs/day, 5 active chats/month); paid
  ~$29/mo unlimited.
- Chatmaid: free sandbox forever; ~$7.99/mo flat, unlimited.
- Maytapi: $24/mo per phone; 3-day trial.
- WSAPI: open-source self-host free, or managed ~$5/mo.
- **Verdict:** cheapest low-infra path if ~$8–29/mo is acceptable later.

### Protect the personal number: dedicated throwaway number

This is the universal recommendation from every source reviewed. **Never use the personal
number for the bot.**

- Buy a **cheap prepaid SIM or eSIM on a real mobile carrier** (India ~₹100–200 with Aadhaar
  eKYC). Register a fresh WhatsApp account on it; link Baileys/gateway to *that* number.
- If it is banned, you lose a ₹100 SIM. Personal account, contacts, and history stay safe.
- **VoIP numbers (Google Voice, Twilio, online virtual numbers) are blocked** by WhatsApp's
  carrier lookup — use a real carrier SIM/eSIM, not VoIP.

### Make delivery safe: per-user digest, not per-job message

The biggest real risk is volume, not the library. A user subscribed to all categories could
match hundreds of jobs a day; one message per job is the spammy, bot-like pattern WhatsApp bans.

- Bundle all jobs matched for one user into **one digest message every few hours** (or daily),
  ranked list + links. Turns ~300 messages into ~1–8 per user per day — cuts the spam signal
  by ~100x and looks human.
- Stagger digests across users so the one sending number is not bursting.
- Reuses the matching/ranking unchanged; only the broadcaster's send step changes. This is the
  main lever that makes the own-number approach viable for a college-mate circle.

### Numberless alternatives (avoid WhatsApp entirely)

If the goal is "jobs pushed to me personally" without any number or ban risk:

- **Web app + Web Push (PWA):** free, no number. Users subscribe, get personalized job cards
  and push notifications on phone/browser. Essentially "Telegram rebuilt on the web." Matching
  logic is fully reusable; add a small frontend + websocket/SSE + push. Best numberless path.
- **Email:** free, no number, but less instant and clutters inboxes.
- **RSS/Atom feed:** free, no number; users use any feed reader.

### WhatsApp Channels (free broadcast, not personalized)

One-way broadcast inside WhatsApp; followers do not see the admin number; no per-message fee;
**no API automation in 2026** (you post from the app). One message to all followers — not
per-user matching. The Discord-style option, not the Telegram-style one. Still needs a dedicated
number to create the channel.

---

## Integration fit (for when we revisit)

- Add `bot/whatsapp_service/whatsapp_broadcaster.py` mirroring `TelegramBroadcaster` /
  `DiscordBroadcaster`. Reuse scoring + onboarding; only the send step differs.
- For Baileys: run a small Node service holding the socket, expose a local REST endpoint, call
  it from Python (same shape as the feed→bot `BotClient`).
- For a gateway: call its REST API straight from Python, no Node.
- Deliver as **per-user digests**, paced, on a **dedicated SIM**.

## Recommendation for later

- If it must be $0: **Baileys on a dedicated prepaid SIM + per-user digests.**
- If ~$8/mo for zero infra is fine: **Chatmaid / WSAPI REST gateway.**
- If zero ban risk matters more than WhatsApp itself: **web PWA + Web Push.**
- Skip the Meta Cloud API until there is a real, paying, verified need.

## Sources reviewed

Meta pricing/docs (Cloud API, phone numbers), Unipile/DeepClick/Sendblue/PayPerWA pricing
write-ups, wwebjs + Baileys repos and issue threads (ban reports 2025–26), Blueticks own-number
guides, Whapi/Chatmaid/Maytapi/WSAPI pricing, OpenClaw/LumaDock/Moltbot/Clawdbot dedicated-number
guidance, WhatsApp usernames announcement (BBC/CNBC/Verge/Engadget, 2026), WhatsApp Channels FAQ.
