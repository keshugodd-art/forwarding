#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TELEGRAM FORWARDER - FINAL SAVED MESSAGES BUILD
"""

import asyncio
import json
import logging
import os
import re
import signal
import sys
from datetime import datetime, timezone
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

API_ID   = 37897922
API_HASH = '6761ebe743a7389115a99af249cbbae6'

SESSION_STRING = '1BVtsOJYBuxd0PJ6fyF6zsCyM-coXv0N5PY7yIINvv6EvahJsfeBGgIYWQ-cHrhu9A1txsqJcCRgm4WosrB9fHzRfY2geo5D_7-G8BJBEdqka4YqnKXxpabj4HeGjnbRtiQshucIV6yeFjN_lK0Kr2iOByPc0BRNz1FdLRpXbAG_10cau1o11BRQpneGYsrvY9r6-O8q3So7MOIqh-fzJ47-QR7oaRZ3o8yB2ShFXo7mG0Bmv1eIqbMGODgvYZYqCJD55vDyuAEckWZLkNrl0mohBRe5uyLxMDc5NfRdoR-y9lEVoysT2PP0RRsoQf53qIAuCSTgJaH1c6dPK-OOxr3fZ9o4s1t8='

CONTROL_BOT_TOKEN = '8904895394:AAGM0yqOQVQwaNmMqldk5Sb_TL0R882m7EI'
TARGET_BOT_USERNAME = 'xboxkaizencheckerbot'

SOURCE_CHANNEL_USERNAME = 'MeowLeakRepost'

MAX_SIZE_BYTES = 50 * 1024 * 1024
POLL_INTERVAL  = 10
STATE_FILE     = Path('./state.json')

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
# STATE
# ================================================================

DEFAULT_STATE = {
    "forwarding_enabled": True,
    "seen_file_ids": [],
    "forwarded_count": 0,
    "last_forward_ts": None,
    "last_forward_name": None,
    "started_at": datetime.now(timezone.utc).isoformat(),
}

def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            for k, v in DEFAULT_STATE.items():
                data.setdefault(k, v)
            return data
        except Exception as e:
            log.warning(f"State load failed: {e}")
    return dict(DEFAULT_STATE)

def save_state(state: dict) -> None:
    try:
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log.warning(f"State save failed: {e}")

STATE = load_state()

def mark_seen(file_id: str) -> None:
    STATE["seen_file_ids"].append(file_id)
    if len(STATE["seen_file_ids"]) > 10000:
        STATE["seen_file_ids"] = STATE["seen_file_ids"][-10000:]
    save_state(STATE)

def is_seen(file_id: str) -> bool:
    return file_id in STATE["seen_file_ids"]

# ================================================================
# FILE FILTERING
# ================================================================

def is_valid_txt(msg) -> bool:
    if not isinstance(msg.media, MessageMediaDocument) or not msg.media.document:
        return False
    
    doc = msg.media.document
    if doc.size > MAX_SIZE_BYTES:
        return False
        
    file_name = ""
    for attr in doc.attributes:
        if isinstance(attr, DocumentAttributeFilename):
            file_name = attr.file_name or ""
            break
            
    mime = getattr(doc, "mime_type", "") or ""
    if not (file_name.lower().endswith(".txt") or mime == "text/plain"):
        return False
        
    return True

# ================================================================
# CLIENTS
# ================================================================

user_client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
bot_client  = TelegramClient("control_bot_session", API_ID, API_HASH)

SOURCE_ENTITY = None
TARGET_ENTITY = None

# ================================================================
# FORWARD FUNCTION (via Saved Messages)
# ================================================================

async def forward_txt(msg, tag="live"):
    if not STATE["forwarding_enabled"]:
        return
        
    if not is_valid_txt(msg):
        return
        
    doc = msg.media.document
    file_id = str(doc.id)
    
    if is_seen(file_id):
        log.info(f"[{tag}] Skip: Already forwarded (ID: {file_id})")
        return

    if not TARGET_ENTITY:
        log.error("Target entity not resolved yet. Cannot forward.")
        return

    try:
        # 1. Send to Saved Messages
        saved_msg = await user_client.send_message("me", msg)
        
        # 2. Forward from Saved Messages to Target Bot
        await user_client.forward_messages(
            entity=TARGET_ENTITY,
            messages=saved_msg.id,
            from_peer="me"
        )
        
        mark_seen(file_id)
        STATE["forwarded_count"] += 1
        STATE["last_forward_ts"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        
        fname = "unknown.txt"
        for attr in doc.attributes:
            if isinstance(attr, DocumentAttributeFilename):
                fname = attr.file_name
                break
        STATE["last_forward_name"] = fname
        save_state(STATE)
        
        log.info(f"✅ [{tag}] FORWARDED: {fname} ({doc.size/1024:.1f}KB) via Saved Messages")
        
    except FloodWaitError as e:
        log.warning(f"FloodWait: Sleeping {e.seconds}s")
        await asyncio.sleep(e.seconds)
    except Exception as e:
        log.error(f"❌ Forward failed: {e}")

# ================================================================
# LIVE HANDLER & POLLER
# ================================================================

@user_client.on(events.NewMessage(chats=SOURCE_CHANNEL_USERNAME))
async def on_new_message(event):
    try:
        if event.media:
            await forward_txt(event.message, tag="live")
    except Exception as e:
        log.error(f"Live handler error: {e}")

async def poll_loop():
    log.info("Poller started")
    while True:
        try:
            if STATE["forwarding_enabled"] and SOURCE_ENTITY:
                async for msg in user_client.iter_messages(SOURCE_ENTITY, limit=20):
                    if msg.media:
                        await forward_txt(msg, tag="poll")
        except Exception as e:
            log.error(f"Poll error: {e}")
        await asyncio.sleep(POLL_INTERVAL)

# ================================================================
# CONTROL BOT
# ================================================================

@bot_client.on(events.NewMessage(pattern=r"^/(\w+)"))
async def on_command(event):
    try:
        cmd = event.pattern_match.group(1).lower()
        
        if cmd == "status":
            status = "ON" if STATE["forwarding_enabled"] else "OFF"
            await event.reply(
                f"**STATUS**\n"
                f"Forwarding: **{status}**\n"
                f"Source: @{SOURCE_CHANNEL_USERNAME}\n"
                f"Target: @{TARGET_BOT_USERNAME}\n"
                f"Forwarded: {STATE['forwarded_count']} files\n"
                f"Seen files: {len(STATE['seen_file_ids'])}\n"
                f"Last File: {STATE['last_forward_name'] or 'None'}"
            )
        elif cmd == "on":
            STATE["forwarding_enabled"] = True
            save_state(STATE)
            await event.reply("Forwarding **ON**")
        elif cmd == "off":
            STATE["forwarding_enabled"] = False
            save_state(STATE)
            await event.reply("Forwarding **OFF**")
        elif cmd == "purge":
            STATE["seen_file_ids"] = []
            save_state(STATE)
            await event.reply("Dedupe database cleared.")
        elif cmd == "restart":
            await event.reply("Bot is running continuously.")
        elif cmd == "test":
            await event.reply("🔍 Looking for your test.txt in bot DM...")
            # Scan bot DM for a txt file
            found = False
            async for msg in bot_client.iter_messages(event.chat_id, limit=20):
                if msg.document and is_valid_txt(msg):
                    await event.reply("✅ Found test.txt. Forwarding via Saved Messages...")
                    # Hop 1: Bot DM -> Saved Messages (via Userbot)
                    # We need to download and re-upload because bot can't forward its own DM to userbot easily.
                    # Actually, userbot can just copy it.
                    try:
                        # Download from bot DM
                        file_path = await bot_client.download_media(msg)
                        # Upload to Saved Messages
                        saved_msg = await user_client.send_file("me", file_path)
                        # Forward to Target
                        await user_client.forward_messages(
                            entity=TARGET_ENTITY,
                            messages=saved_msg.id,
                            from_peer="me"
                        )
                        await event.reply("✅ Test successful! File forwarded to target bot.")
                        os.remove(file_path)
                        found = True
                        break
                    except Exception as e:
                        await event.reply(f"❌ Test failed during hop: {e}")
                        found = True
                        break
            
            if not found:
                await event.reply("❌ No .txt file found in recent bot DMs. Drop a test.txt here and try again.")
        elif cmd == "help":
            await event.reply("Commands: /status /on /off /purge /restart /test /help")
    except Exception as e:
        log.error(f"Command error: {e}")

# ================================================================
# STARTUP
# ================================================================

async def startup():
    log.info("Starting userbot...")
    await user_client.start()
    me = await user_client.get_me()
    log.info(f"Userbot logged in as: {me.first_name} (ID: {me.id})")

    # Resolve Source Channel
    global SOURCE_ENTITY
    try:
        SOURCE_ENTITY = await user_client.get_entity(SOURCE_CHANNEL_USERNAME)
        log.info(f"Source resolved: '{SOURCE_ENTITY.title}' (@{SOURCE_CHANNEL_USERNAME})")
    except Exception as e:
        log.error(f"Failed to resolve source channel @{SOURCE_CHANNEL_USERNAME}: {e}")

    # Resolve Target Bot
    global TARGET_ENTITY
    try:
        await user_client.get_dialogs()
        TARGET_ENTITY = await user_client.get_entity(TARGET_BOT_USERNAME)
        log.info(f"Target resolved: @{TARGET_BOT_USERNAME} (ID: {TARGET_ENTITY.id})")
    except Exception as e:
        log.error(f"Failed to resolve target bot @{TARGET_BOT_USERNAME}: {e}")
        log.warning("Will retry resolution in background...")

    # Start Control Bot
    log.info("Starting control bot...")
    await bot_client.start(bot_token=CONTROL_BOT_TOKEN)
    bot_me = await bot_client.get_me()
    log.info(f"Control bot online: @{bot_me.username}")

    # Notify Operator
    try:
        await bot_client.send_message(
            me.id,
            f"**FORWARDER ONLINE**\nSource: @{SOURCE_CHANNEL_USERNAME}\nTarget: @{TARGET_BOT_USERNAME}\nStatus: {'ON' if STATE['forwarding_enabled'] else 'OFF'}"
        )
    except Exception:
        pass

async def main():
    await startup()
    
    async def target_retry_loop():
        global TARGET_ENTITY
        while not TARGET_ENTITY:
            await asyncio.sleep(10)
            try:
                TARGET_ENTITY = await user_client.get_entity(TARGET_BOT_USERNAME)
                log.info(f"Target resolved on retry: @{TARGET_BOT_USERNAME} (ID: {TARGET_ENTITY.id})")
            except Exception:
                pass

    loop_task = asyncio.create_task(poll_loop())
    retry_task = asyncio.create_task(target_retry_loop())
    
    log.info("All systems running.")
    await asyncio.gather(
        user_client.run_until_disconnected(),
        bot_client.run_until_disconnected(),
        loop_task,
        retry_task
    )

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Shutting down.")
    except Exception as e:
        log.exception(f"Fatal error: {e}")
