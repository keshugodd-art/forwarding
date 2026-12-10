#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TELEGRAM FORWARDER - userbot watches MeowLeak, forwards .txt <50MB to check bot.
Bot control panel: /status /on /off /restart /stats /last /rescan /purge /help
"""

import asyncio
import json
import logging
import os
import re
import signal
import sys
from datetime import datetime
from pathlib import Path

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.types import (
    MessageMediaDocument, MessageMediaPhoto, DocumentAttributeFilename,
)
from telethon.errors import FloodWaitError, RPCError

# ================================================================
# CONFIG
# ================================================================

API_ID   = int(os.getenv("API_ID",   "37897922"))
API_HASH = os.getenv("API_HASH",     "6761ebe743a7389115a99af249cbbae6")
PHONE    = os.getenv("PHONE",        "+918810425806")

SESSION_STRING = os.getenv(
    "SESSION_STRING",
    "1BVtsOJYBuxd0PJ6fyF6zsCyM-coXv0N5PY7yIINvv6EvahJsfeBGgIYWQ-cHrhu9A1txsqJcCRgm4WosrB9fHzRfY2geo5D_7-G8BJBEdqka4YqnKXxpabj4HeGjnbRtiQshucIV6yeFjN_lK0Kr2iOByPc0BRNz1FdLRpXbAG_10cau1o11BRQpneGYsrvY9r6-O8q3So7MOIqh-fzJ47-QR7oaRZ3o8yB2ShFXo7mG0Bmv1eIqbMGODgvYZYqCJD55vDyuAEckWZLkNrl0mohBRe5uyLxMDc5NfRdoR-y9lEVoysT2PP0RRsoQf53qIAuCSTgJaH1c6dPK-OOxr3fZ9o4s1t8="
)

CONTROL_BOT_TOKEN = os.getenv("CONTROL_BOT_TOKEN", "8904895394:AAGM0yqOQVQwaNmMqldk5Sb_TL0R882m7EI")
TARGET_BOT_TOKEN  = os.getenv("TARGET_BOT_TOKEN",  "9166293038:AAGI2NwTXVwTX-7Ndu7dQCOtHTzkLxabd4M")
TARGET_BOT_USER   = os.getenv("TARGET_BOT_USER",   "XboxCheckerBot")  # resolved dynamically if wrong

SOURCE_CHANNEL_USERNAME = os.getenv("SOURCE_CHANNEL_USERNAME", "MeowLeakRepost")
SOURCE_CHANNEL_ID       = int(os.getenv("SOURCE_CHANNEL_ID", "4477855734"))

MAX_SIZE_BYTES = 50 * 1024 * 1024      # 50 MB hard limit
POLL_INTERVAL  = 5                     # seconds between scans (backstop)
STATE_FILE     = Path(os.getenv("STATE_FILE", "./state.json"))

# ================================================================
# LOGGING
# ================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("forwarder")

# ================================================================
# STATE  (dedupe + toggles + stats)
# ================================================================

DEFAULT_STATE = {
    "forwarding_enabled": True,
    "seen_file_ids": [],          # list of file unique ids already forwarded
    "forwarded_count": 0,
    "last_forward_ts": None,
    "last_forward_name": None,
    "last_forward_size": None,
    "started_at": datetime.utcnow().isoformat(),
}

def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            for k, v in DEFAULT_STATE.items():
                data.setdefault(k, v)
            return data
        except Exception as e:
            log.warning(f"state load failed: {e} — starting fresh")
    return dict(DEFAULT_STATE)

def save_state(state: dict) -> None:
    try:
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log.warning(f"state save failed: {e}")

STATE = load_state()

def mark_seen(file_id: str) -> None:
    STATE["seen_file_ids"].append(file_id)
    # cap dedupe list at 10k to keep memory sane
    if len(STATE["seen_file_ids"]) > 10000:
        STATE["seen_file_ids"] = STATE["seen_file_ids"][-10000:]
    save_state(STATE)

def is_seen(file_id: str) -> bool:
    return file_id in STATE["seen_file_ids"]

# ================================================================
# HELPERS
# ================================================================

TXT_NAME_RE = re.compile(r"\.txt$", re.IGNORECASE)

def file_meta_from_message(msg) -> dict | None:
    """Return dict of file meta if msg is a document/photo with a file name."""
    media = msg.media
    if media is None:
        return None

    file_name = None
    file_size = None
    file_id   = None

    if isinstance(media, MessageMediaDocument) and media.document:
        doc = media.document
        file_id   = str(doc.id)
        file_size = doc.size
        for attr in doc.attributes:
            if isinstance(attr, DocumentAttributeFilename):
                file_name = attr.file_name
                break
    elif isinstance(media, MessageMediaPhoto):
        # photos can't be .txt — reject early
        return {"kind": "photo", "file_id": str(media.photo.id) if media.photo else None}
    else:
        return None

    return {
        "kind": "document",
        "file_id": file_id,
        "file_name": file_name or "",
        "file_size": file_size or 0,
        "is_txt": bool(TXT_NAME_RE.search(file_name or "")),
        "is_under_50mb": (file_size or 0) <= MAX_SIZE_BYTES,
    }

def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"

def now_iso() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")

# ================================================================
# TELETHON CLIENTS
# ================================================================

user_client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
bot_client  = TelegramClient("control_bot_session", API_ID, API_HASH)

# these get filled at startup
SOURCE_ENTITY = None
TARGET_BOT_ENTITY = None

# ================================================================
# RESOLVE ENTITIES
# ================================================================

async def resolve_source(client) -> None:
    """Find MeowLeak channel — try username, then raw id variants."""
    global SOURCE_ENTITY
    candidates = []
    if SOURCE_CHANNEL_USERNAME:
        candidates.append(SOURCE_CHANNEL_USERNAME)
    # Channel id 4477855734 is too short to be a real -100 id.
    # Try markups anyway — but username is the reliable path.
    candidates.append(SOURCE_CHANNEL_ID)
    for c in candidates:
        try:
            ent = await client.get_entity(c)
            SOURCE_ENTITY = ent
            log.info(f"source resolved: {getattr(ent,'title',c)} id={ent.id}")
            return
        except Exception as e:
            log.warning(f"source resolve failed for {c}: {e}")
    raise RuntimeError(
        "Could not resolve source channel. Set SOURCE_CHANNEL_USERNAME to "
        "the exact @username of the MeowLeak channel your account is in."
    )

async def resolve_target_bot(client) -> None:
    global TARGET_BOT_ENTITY
    # try configured username first, then look at dialogs
    try:
        TARGET_BOT_ENTITY = await client.get_entity(TARGET_BOT_USER)
        log.info(f"target bot resolved: @{TARGET_BOT_USER} id={TARGET_BOT_ENTITY.id}")
        return
    except Exception:
        pass
    # scan dialogs for a bot matching the token name pattern
    async for d in client.iter_dialogs():
        if d.is_user and getattr(d.entity, "bot", False):
            uname = (getattr(d.entity, "username", "") or "").lower()
            if "check" in uname or "xbox" in uname:
                TARGET_BOT_ENTITY = d.entity
                log.info(f"target bot matched in dialogs: @{uname} id={d.entity.id}")
                return
    raise RuntimeError(
        "Could not resolve target bot. Set TARGET_BOT_USER to its @username."
    )

# ================================================================
# FORWARDING
# ================================================================

async def forward_txt(msg) -> bool:
    """Forward a .txt document to the target bot. Returns True on success."""
    meta = file_meta_from_message(msg)
    if not meta:
        return False
    if meta.get("kind") != "document":
        log.info("skip: not a document")
        return False
    if not meta["is_txt"]:
        log.info(f"skip: not .txt ({meta['file_name']})")
        return False
    if not meta["is_under_50mb"]:
        log.info(f"skip: over 50MB ({human_size(meta['file_size'])})")
        return False
    if is_seen(meta["file_id"]):
        log.info(f"skip: already forwarded ({meta['file_id']})")
        return False

    try:
        await user_client.forward_messages(
            entity=TARGET_BOT_ENTITY,
            messages=msg.id,
            from_peer=SOURCE_ENTITY,
        )
        mark_seen(meta["file_id"])
        STATE["forwarded_count"] += 1
        STATE["last_forward_ts"] = now_iso()
        STATE["last_forward_name"] = meta["file_name"]
        STATE["last_forward_size"] = meta["file_size"]
        save_state(STATE)
        log.info(f"FORWARDED: {meta['file_name']} ({human_size(meta['file_size'])})")
        return True
    except FloodWaitError as e:
        log.warning(f"floodwait {e.seconds}s — sleeping")
        await asyncio.sleep(e.seconds)
        return False
    except RPCError as e:
        log.error(f"forward RPC error: {e}")
        return False
    except Exception as e:
        log.error(f"forward failed: {e}")
        return False

async def forward_loop() -> None:
    """Backstop poller — catches anything the live event handler missed."""
    last_id = 0
    while True:
        try:
            if STATE["forwarding_enabled"]:
                async for msg in user_client.iter_messages(SOURCE_ENTITY, limit=20):
                    if msg.id <= last_id:
                        break
                    if msg.media:
                        await forward_txt(msg)
                msgs = await user_client.get_messages(SOURCE_ENTITY, limit=1)
                if msgs:
                    last_id = max(last_id, msgs[0].id)
        except Exception as e:
            log.error(f"poll loop error: {e}")
        await asyncio.sleep(POLL_INTERVAL)

# ================================================================
# LIVE HANDLER  (fires the instant a new file lands)
# ================================================================

@user_client.on(events.NewMessage(chats=None))
async def on_new_message(event):
    try:
        if not STATE["forwarding_enabled"]:
            return
        if event.chat_id != getattr(SOURCE_ENTITY, "id", None):
            return
        if not event.media:
            return
        await forward_txt(event.message)
    except Exception as e:
        log.error(f"live handler error: {e}")

# ================================================================
# CONTROL BOT — commands
# ================================================================

AUTHORIZED_IDS = set()  # filled at startup with the account owner's own id

def authorized(user_id: int) -> bool:
    if not AUTHORIZED_IDS:
        return True  # fail-open until we learn our own id
    return user_id in AUTHORIZED_IDS

def help_text() -> str:
    return (
        "**FORWARDER CONTROL PANEL**\n\n"
        "/status — full state\n"
        "/on — enable forwarding\n"
        "/off — disable forwarding\n"
        "/stats — counters\n"
        "/last — last forwarded file\n"
        "/rescan — re-scan channel now\n"
        "/purge — clear dedupe list\n"
        "/restart — soft restart of the loop\n"
        "/help — this message\n"
    )

@bot_client.on(events.NewMessage(pattern=r"^/(\w+)"))
async def on_command(event):
    try:
        if not authorized(event.sender_id):
            await event.reply("not authorized")
            return
        cmd = event.pattern_match.group(1).lower()

        if cmd == "help":
            await event.reply(help_text())
        elif cmd == "status":
            txt = (
                f"**STATUS**\n"
                f"forwarding: {'ON' if STATE['forwarding_enabled'] else 'OFF'}\n"
                f"source: {getattr(SOURCE_ENTITY,'title','?')}\n"
                f"target: @{TARGET_BOT_USER}\n"
                f"seen files: {len(STATE['seen_file_ids'])}\n"
                f"uptime since: {STATE['started_at']}\n"
            )
            await event.reply(txt)
        elif cmd == "on":
            STATE["forwarding_enabled"] = True
            save_state(STATE)
            await event.reply("forwarding **ON**")
        elif cmd == "off":
            STATE["forwarding_enabled"] = False
            save_state(STATE)
            await event.reply("forwarding **OFF**")
        elif cmd == "stats":
            txt = (
                f"**STATS**\n"
                f"forwarded: {STATE['forwarded_count']}\n"
                f"last ts: {STATE['last_forward_ts'] or 'never'}\n"
                f"last name: {STATE['last_forward_name'] or '-'}\n"
                f"last size: {human_size(STATE['last_forward_size']) if STATE['last_forward_size'] else '-'}\n"
            )
            await event.reply(txt)
        elif cmd == "last":
            if STATE["last_forward_name"]:
                await event.reply(
                    f"last: `{STATE['last_forward_name']}` "
                    f"({human_size(STATE['last_forward_size'])}) at {STATE['last_forward_ts']}"
                )
            else:
                await event.reply("nothing forwarded yet")
        elif cmd == "rescan":
            await event.reply("rescanning…")
            try:
                async for msg in user_client.iter_messages(SOURCE_ENTITY, limit=20):
                    if msg.media:
                        await forward_txt(msg)
                await event.reply("rescan done")
            except Exception as e:
                await event.reply(f"rescan failed: {e}")
        elif cmd == "purge":
            STATE["seen_file_ids"] = []
            save_state(STATE)
            await event.reply("dedupe list cleared")
        elif cmd == "restart":
            await event.reply("soft restarting loop…")
            # backstop loop already runs forever; no hard restart needed
            await event.reply("loop running, forwarding state preserved")
        else:
            await event.reply("unknown command — /help")
    except Exception as e:
        log.error(f"command error: {e}")

# ================================================================
# STARTUP
# ================================================================

async def startup():
    log.info("starting userbot…")
    await user_client.start()
    me = await user_client.get_me()
    log.info(f"userbot logged in: {me.first_name} id={me.id}")
    AUTHORIZED_IDS.add(me.id)

    await resolve_source(user_client)
    await resolve_target_bot(user_client)

    log.info("starting control bot…")
    await bot_client.start(bot_token=CONTROL_BOT_TOKEN)
    bot_me = await bot_client.get_me()
    log.info(f"control bot online: @{bot_me.username}")

    # notify the operator once at boot
    try:
        await bot_client.send_message(
            me.id,
            f"**FORWARDER ONLINE**\n"
            f"source: {getattr(SOURCE_ENTITY,'title','?')}\n"
            f"target: @{TARGET_BOT_USER}\n"
            f"forwarding: {'ON' if STATE['forwarding_enabled'] else 'OFF'}\n"
            f"boot: {now_iso()}\n"
        )
    except Exception as e:
        log.warning(f"boot notify failed: {e}")

async def shutdown(sig):
    log.info(f"received {sig}, shutting down…")
    await user_client.disconnect()
    await bot_client.disconnect()
    save_state(STATE)
    sys.exit(0)

async def main():
    await startup()
    loop_task = asyncio.create_task(forward_loop())
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            asyncio.get_event_loop().add_signal_handler(sig, lambda s=sig: asyncio.create_task(shutdown(s)))
        except NotImplementedError:
            pass
    log.info("running — press ctrl+c to stop")
    await asyncio.gather(
        user_client.run_until_disconnected(),
        bot_client.run_until_disconnected(),
        loop_task,
    )

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("interrupted")
    except Exception as e:
        log.exception(f"fatal: {e}")
        sys.exit(1)
