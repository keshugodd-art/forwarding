#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TELEGRAM FORWARDER - GOD TIER DEBUG BUILD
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
from telethon.utils import get_peer_id

# ================================================================
# CONFIG
# ================================================================

API_ID   = int(os.getenv("API_ID",   "37897922"))
API_HASH = os.getenv("API_HASH",     "6761ebe743a7389115a99af249cbbae6")

SESSION_STRING = os.getenv(
    "SESSION_STRING",
    "1BVtsOJYBuxd0PJ6fyF6zsCyM-coXv0N5PY7yIINvv6EvahJsfeBGgIYWQ-cHrhu9A1txsqJcCRgm4WosrB9fHzRfY2geo5D_7-G8BJBEdqka4YqnKXxpabj4HeGjnbRtiQshucIV6yeFjN_lK0Kr2iOByPc0BRNz1FdLRpXbAG_10cau1o11BRQpneGYsrvY9r6-O8q3So7MOIqh-fzJ47-QR7oaRZ3o8yB2ShFXo7mG0Bmv1eIqbMGODgvYZYqCJD55vDyuAEckWZLkNrl0mohBRe5uyLxMDc5NfRdoR-y9lEVoysT2PP0RRsoQf53qIAuCSTgJaH1c6dPK-OOxr3fZ9o4s1t8="
)

CONTROL_BOT_TOKEN = os.getenv("CONTROL_BOT_TOKEN", "8904895394:AAGM0yqOQVQwaNmMqldk5Sb_TL0R882m7EI")
TARGET_BOT_TOKEN  = os.getenv("TARGET_BOT_TOKEN",  "9166293038:AAGI2NwTXVwTX-7Ndu7dQCOtHTzkLxabd4M")

SOURCE_CHANNEL_USERNAME = os.getenv("SOURCE_CHANNEL_USERNAME", "MeowLeakRepost")
SOURCE_CHANNEL_ID       = int(os.getenv("SOURCE_CHANNEL_ID", "4477855734"))

MAX_SIZE_BYTES = 50 * 1024 * 1024
POLL_INTERVAL  = 10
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
# STATE
# ================================================================

DEFAULT_STATE = {
    "forwarding_enabled": True,
    "seen_file_ids": [],
    "forwarded_count": 0,
    "last_forward_ts": None,
    "last_forward_name": None,
    "last_forward_size": None,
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
            log.warning(f"state load failed: {e}")
    return dict(DEFAULT_STATE)

def save_state(state: dict) -> None:
    try:
            STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log.warning(f"state save failed: {e}")

STATE = load_state()

def mark_seen(file_id: str) -> None:
    STATE["seen_file_ids"].append(file_id)
    if len(STATE["seen_file_ids"]) > 20000:
        STATE["seen_file_ids"] = STATE["seen_file_ids"][-20000:]
    save_state(STATE)

def is_seen(file_id: str) -> bool:
    return file_id in STATE["seen_file_ids"]

# ================================================================
# HELPERS
# ================================================================

TXT_NAME_RE = re.compile(r"\.txt$", re.IGNORECASE)
TXT_MIME_RE = re.compile(r"text/plain", re.IGNORECASE)

def file_meta_from_message(msg) -> dict | None:
    media = msg.media
    if media is None:
        return None

    if isinstance(media, MessageMediaDocument) and media.document:
        doc = media.document
        file_name = ""
        for attr in doc.attributes:
            if isinstance(attr, DocumentAttributeFilename):
                file_name = attr.file_name or ""
                break
        
        mime = getattr(doc, "mime_type", "") or ""
        is_txt = bool(TXT_NAME_RE.search(file_name)) or bool(TXT_MIME_RE.search(mime))

        return {
            "kind": "document",
            "file_id": str(doc.id),
            "file_name": file_name or "(no name)",
            "file_size": doc.size or 0,
            "mime": mime,
            "is_txt": is_txt,
            "is_under_50mb": (doc.size or 0) <= MAX_SIZE_BYTES,
        }

    if isinstance(media, MessageMediaPhoto):
        return {"kind": "photo", "file_id": None, "file_name": "photo", "mime": "image/jpeg"}
    
    mime = getattr(media, "mime_type", "unknown")
    return {"kind": type(media).__name__, "file_id": None, "file_name": "unknown_media", "mime": mime}

def human_size(n) -> str:
    if n is None:
        return "-"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"

def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

# ================================================================
# CLIENTS
# ================================================================

user_client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
bot_client  = TelegramClient("control_bot_session", API_ID, API_HASH)

SOURCE_ENTITY     = None
TARGET_BOT_ENTITY = None
TARGET_BOT_USERNAME = ""

# ================================================================
# RESOLVE
# ================================================================

async def resolve_source(client) -> None:
    global SOURCE_ENTITY
    try:
        # Force resolve EXACTLY by username to avoid ID confusion
        ent = await client.get_entity(SOURCE_CHANNEL_USERNAME)
        SOURCE_ENTITY = ent
        log.info(f"!!! WATCHING CHANNEL: '{getattr(ent,'title','?')}' @{SOURCE_CHANNEL_USERNAME} raw_id={ent.id} !!!")
    except Exception as e:
        log.error(f"FATAL: Could not resolve @{SOURCE_CHANNEL_USERNAME}. Are you sure your account is in it? {e}")
        sys.exit(1)

async def get_target_bot_identity():
    tmp = TelegramClient(StringSession(), API_ID, API_HASH)
    await tmp.start(bot_token=TARGET_BOT_TOKEN)
    me = await tmp.get_me()
    await tmp.disconnect()
    return me

async def resolve_target_bot(client) -> None:
    global TARGET_BOT_ENTITY, TARGET_BOT_USERNAME
    me = await get_target_bot_identity()
    true_id   = me.id
    TARGET_BOT_USERNAME = me.username or ""
    log.info(f"TARGET BOT: @{TARGET_BOT_USERNAME} id={true_id}")

    try:
        await client.send_message(true_id, "/start")
        await asyncio.sleep(1)
    except: pass

    async for d in client.iter_dialogs():
        if d.is_user and getattr(d.entity, "bot", False) and d.entity.id == true_id:
            TARGET_BOT_ENTITY = d.entity
            return
    raise RuntimeError(f"Target bot @{TARGET_BOT_USERNAME} not in dialogs. Send it a /start manually.")

# ================================================================
# FORWARD
# ================================================================

async def forward_txt(msg, source_tag: str = "live") -> bool:
    meta = file_meta_from_message(msg)
    if not meta:
        return False
    if meta["kind"] != "document":
        # We only log skips for documents to avoid spam, unless manual
        if source_tag == "manual":
            log.info(f"[{source_tag}] skip: {meta['kind']} (msg {msg.id})")
        return False
    if not meta["is_txt"]:
        if source_tag == "manual":
            log.info(f"[{source_tag}] skip: not .txt '{meta['file_name']}' mime={meta.get('mime','?')}")
        return False
    if not meta["is_under_50mb"]:
        log.info(f"[{source_tag}] skip: >50MB '{meta['file_name']}'")
        return False
    if is_seen(meta["file_id"]):
        log.info(f"[{source_tag}] skip: dup '{meta['file_name']}'")
        return False

    try:
        await user_client.forward_messages(
            entity=TARGET_BOT_ENTITY,
            messages=msg.id,
            from_peer=SOURCE_ENTITY,
        )
        mark_seen(meta["file_id"])
        STATE["forwarded_count"] += 1
        STATE["last_forward_ts"]   = now_iso()
        STATE["last_forward_name"] = meta["file_name"]
        STATE["last_forward_size"] = meta["file_size"]
        save_state(STATE)
        log.info(f"=============================================")
        log.info(f"✅ [{source_tag}] SUCCESSFULLY FORWARDED: '{meta['file_name']}'")
        log.info(f"=============================================")
        return True
    except FloodWaitError as e:
        await asyncio.sleep(e.seconds)
        return False
    except Exception as e:
        log.error(f"forward failed: {e}")
        return False

# ================================================================
# LIVE HANDLER (LOGS EVERYTHING)
# ================================================================

@user_client.on(events.NewMessage())
async def on_new_message(event):
    try:
        # 1. Log ANY incoming message globally to prove the userbot is alive
        chat_name = "Unknown"
        if event.is_channel: chat_name = f"Channel({event.chat_id})"
        elif event.is_private: chat_name = f"Private({event.chat_id})"
        elif event.is_group: chat_name = f"Group({event.chat_id})"
        
        # We only want to spam logs for the target channel to not flood
        if event.chat_id == getattr(SOURCE_ENTITY, "id", None) or event.chat_id == -1000000000000 - getattr(SOURCE_ENTITY, "id", 0):
            log.info(f"⚡ LIVE EVENT in WATCHED CHANNEL: type={type(event.message.media).__name__ if event.media else 'text'} (msg {event.message.id})")
            if event.media:
                await forward_txt(event.message, source_tag="live")
    except Exception as e:
        log.error(f"live handler error: {e}")

# ================================================================
# POLLER
# ================================================================

async def forward_loop() -> None:
    log.info("polling loop active")
    while True:
        try:
            if STATE["forwarding_enabled"] and SOURCE_ENTITY:
                # Fetch 10 most recent
                async for msg in user_client.iter_messages(SOURCE_ENTITY, limit=10):
                    if msg.media:
                        await forward_txt(msg, source_tag="poll")
        except Exception as e:
            log.error(f"poll error: {e}")
        await asyncio.sleep(POLL_INTERVAL)

# ================================================================
# CONTROL BOT
# ================================================================

AUTHORIZED_IDS = set()

def authorized(user_id: int) -> bool:
    if not AUTHORIZED_IDS: return True
    return user_id in AUTHORIZED_IDS

@bot_client.on(events.NewMessage(pattern=r"^/(\w+)"))
async def on_command(event):
    try:
        if not authorized(event.sender_id):
            return
        cmd = event.pattern_match.group(1).lower()

        if cmd == "help":
            await event.reply("Commands: /status /on /off /stats /last /rescan /purge /sendtest /debug")
        
        elif cmd == "status":
            await event.reply(
                f"**STATUS**\n"
                f"forwarding: {'ON' if STATE['forwarding_enabled'] else 'OFF'}\n"
                f"source: {getattr(SOURCE_ENTITY,'title','?')}\n"
                f"target: @{TARGET_BOT_USERNAME}\n"
                f"seen files: {len(STATE['seen_file_ids'])}\n"
                f"uptime: {STATE['started_at']}\n"
            )
        
        elif cmd == "on":
            STATE["forwarding_enabled"] = True
            save_state(STATE)
            await event.reply("ON")
            
        elif cmd == "off":
            STATE["forwarding_enabled"] = False
            save_state(STATE)
            await event.reply("OFF")
        
        elif cmd == "sendtest":
            await event.reply("uploading test file to source channel...")
            try:
                # Create a dummy txt
                with open("test.txt", "w") as f:
                    f.write("This is a test file generated by the bot.")
                
                # Upload to source
                msg = await user_client.send_file(
                    SOURCE_ENTITY, 
                    "test.txt", 
                    caption="Bot Test File"
                )
                await event.reply("Test file uploaded to channel. Watch logs.")
                # Give it a second, then try to forward
                await asyncio.sleep(2)
                await forward_txt(msg, source_tag="manual_test")
                
                os.remove("test.txt")
            except Exception as e:
                await event.reply(f"Test failed: {e}")

        elif cmd == "rescan":
            await event.reply("rescanning last 50 messages…")
            try:
                async for msg in user_client.iter_messages(SOURCE_ENTITY, limit=50):
                    if msg.media:
                        await forward_txt(msg, source_tag="manual")
                await event.reply("rescan done")
            except Exception as e:
                await event.reply(f"rescan failed: {e}")
                
        elif cmd == "purge":
            STATE["seen_file_ids"] = []
            save_state(STATE)
            await event.reply("dedupe list cleared")
            
        elif cmd == "debug":
            await event.reply("scanning…")
            lines = []
            async for msg in user_client.iter_messages(SOURCE_ENTITY, limit=10):
                meta = file_meta_from_message(msg)
                if not meta:
                    lines.append(f"msg {msg.id}: no media")
                elif meta["kind"] != "document":
                    lines.append(f"msg {msg.id}: {meta['kind']}")
                else:
                    tag = "OK" if (meta['is_txt'] and meta['is_under_50mb']) else "SKIP"
                    lines.append(f"msg {msg.id}: {meta['kind']} '{meta['file_name']}' ({meta['mime']}) -> {tag}")
            await event.reply(f"```\n" + "\n".join(lines) + "\n```")
            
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
    log.info(f"control bot online")

async def main():
    await startup()
    loop_task = asyncio.create_task(forward_loop())
    log.info("running")
    await asyncio.gather(
        user_client.run_until_disconnected(),
        bot_client.run_until_disconnected(),
        loop_task,
    )

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
