#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TELEGRAM FORWARDER - userbot watches source channel,
forwards .txt <= 50MB to target bot.
Control bot: /status /on /off /restart /stats /last /rescan /purge /debug /help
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
# CONFIG  — no guessed usernames. none.
# ================================================================

API_ID   = int(os.getenv("API_ID",   "37897922"))
API_HASH = os.getenv("API_HASH",     "6761ebe743a7389115a99af249cbbae6")

SESSION_STRING = os.getenv(
    "SESSION_STRING",
    "1BVtsOJYBuxd0PJ6fyF6zsCyM-coXv0N5PY7yIINvv6EvahJsfeBGgIYWQ-cHrhu9A1txsqJcCRgm4WosrB9fHzRfY2geo5D_7-G8BJBEdqka4YqnKXxpabj4HeGjnbRtiQshucIV6yeFjN_lK0Kr2iOByPc0BRNz1FdLRpXbAG_10cau1o11BRQpneGYsrvY9r6-O8q3So7MOIqh-fzJ47-QR7oaRZ3o8yB2ShFXo7mG0Bmv1eIqbMGODgvYZYqCJD55vDyuAEckWZLkNrl0mohBRe5uyLxMDc5NfRdoR-y9lEVoysT2PP0RRsoQf53qIAuCSTgJaH1c6dPK-OOxr3fZ9o4s1t8="
)

CONTROL_BOT_TOKEN = os.getenv("CONTROL_BOT_TOKEN", "8904895394:AAGM0yqOQVQwaNmMqldk5Sb_TL0R882m7EI")
TARGET_BOT_TOKEN  = os.getenv("TARGET_BOT_TOKEN",  "9166293038:AAGI2NwTXVwTX-7Ndu7dQCOtHTzkLxabd4M")

# only used if you explicitly set the env var. otherwise resolved from token.
TARGET_BOT_USER_OVERRIDE = os.getenv("TARGET_BOT_USER", "").strip()

SOURCE_CHANNEL_USERNAME = os.getenv("SOURCE_CHANNEL_USERNAME", "MeowLeakRepost")
SOURCE_CHANNEL_ID       = int(os.getenv("SOURCE_CHANNEL_ID", "4477855734"))

MAX_SIZE_BYTES = 50 * 1024 * 1024
POLL_INTERVAL  = 15
POLL_BATCH     = 100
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
            log.warning(f"state load failed: {e} — fresh start")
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
        return {
            "kind": "document",
            "file_id": str(doc.id),
            "file_name": file_name,
            "file_size": doc.size or 0,
            "is_txt": bool(TXT_NAME_RE.search(file_name)),
            "is_under_50mb": (doc.size or 0) <= MAX_SIZE_BYTES,
        }

    if isinstance(media, MessageMediaPhoto):
        return {"kind": "photo", "file_id": None}

    return {"kind": "other", "file_id": None}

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
SOURCE_PEER_ID    = None      # the -100... form
TARGET_BOT_ENTITY = None
TARGET_BOT_USERNAME = ""

# ================================================================
# RESOLVE SOURCE
# ================================================================

async def resolve_source(client) -> None:
    global SOURCE_ENTITY, SOURCE_PEER_ID
    candidates = []
    if SOURCE_CHANNEL_USERNAME:
        candidates.append(SOURCE_CHANNEL_USERNAME)
    candidates.append(SOURCE_CHANNEL_ID)
    for c in candidates:
        try:
            ent = await client.get_entity(c)
            SOURCE_ENTITY = ent
            SOURCE_PEER_ID = get_peer_id(ent)
            log.info(f"source resolved: '{getattr(ent,'title','?')}' raw_id={ent.id} peer_id={SOURCE_PEER_ID}")
            return
        except Exception as e:
            log.warning(f"source resolve failed for {c}: {e}")
    raise RuntimeError(
        "Could not resolve source channel. Set SOURCE_CHANNEL_USERNAME env to exact @handle."
    )

# ================================================================
# RESOLVE TARGET BOT — by token, no guessing
# ================================================================

async def get_target_bot_identity():
    """Start throwaway client on target token, read true identity, disconnect."""
    tmp = TelegramClient(StringSession(), API_ID, API_HASH)
    await tmp.start(bot_token=TARGET_BOT_TOKEN)
    me = await tmp.get_me()
    await tmp.disconnect()
    return me  # has .id and .username

async def resolve_target_bot(client) -> None:
    global TARGET_BOT_ENTITY, TARGET_BOT_USERNAME

    # read identity straight from the token
    me = await get_target_bot_identity()
    true_id   = me.id
    true_uname = me.username or ""
    TARGET_BOT_USERNAME = true_uname
    log.info(f"target bot identity from token: @{true_uname} id={true_id}")

    # explicit override path
    if TARGET_BOT_USER_OVERRIDE:
        try:
            ent = await client.get_entity(TARGET_BOT_USER_OVERRIDE)
            TARGET_BOT_ENTITY = ent
            log.info(f"target bot (override): @{getattr(ent,'username','?')} id={ent.id}")
            return
        except Exception as e:
            log.warning(f"override resolve failed: {e}, falling through")

    # make sure a dialog exists
    try:
        await client.send_message(true_id, "/start")
        await asyncio.sleep(2)
    except Exception as e:
        log.warning(f"couldn't ping target bot: {e}")

    # find in dialogs by true id
    async for d in client.iter_dialogs():
        if d.is_user and getattr(d.entity, "bot", False) and d.entity.id == true_id:
            TARGET_BOT_ENTITY = d.entity
            log.info(f"target bot resolved from dialogs: @{getattr(d.entity,'username','?')} id={d.entity.id}")
            return

    raise RuntimeError(
        f"Target bot id={true_id} @{true_uname} not found in userbot dialogs. "
        f"Try sending /start to it manually once from your account, then redeploy."
    )

# ================================================================
# FORWARD
# ================================================================

async def forward_txt(msg, source_tag: str = "live") -> bool:
    meta = file_meta_from_message(msg)
    if not meta:
        return False
    if meta["kind"] != "document":
        log.info(f"[{source_tag}] skip: {meta['kind']} (msg {msg.id})")
        return False
    if not meta["is_txt"]:
        log.info(f"[{source_tag}] skip: not .txt '{meta['file_name']}' (msg {msg.id})")
        return False
    if not meta["is_under_50mb"]:
        log.info(f"[{source_tag}] skip: >50MB '{meta['file_name']}' ({human_size(meta['file_size'])})")
        return False
    if is_seen(meta["file_id"]):
        log.info(f"[{source_tag}] skip: dup '{meta['file_name']}' id={meta['file_id']}")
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
        log.info(f"[{source_tag}] FORWARDED '{meta['file_name']}' ({human_size(meta['file_size'])})")
        return True
    except FloodWaitError as e:
        log.warning(f"floodwait {e.seconds}s")
        await asyncio.sleep(e.seconds)
        return False
    except RPCError as e:
        log.error(f"forward RPC error: {e}")
        return False
    except Exception as e:
        log.error(f"forward failed: {e}")
        return False

# ================================================================
# POLLER  (robust — no last_id trap)
# ================================================================

async def forward_loop() -> None:
    log.info("poller started")
    while True:
        try:
            if STATE["forwarding_enabled"] and SOURCE_ENTITY is not None:
                async for msg in user_client.iter_messages(SOURCE_ENTITY, limit=POLL_BATCH):
                    if msg.media:
                        await forward_txt(msg, source_tag="poll")
        except Exception as e:
            log.error(f"poll error: {e}")
        await asyncio.sleep(POLL_INTERVAL)

# ================================================================
# LIVE HANDLER  (peer_id comparison — bulletproof)
# ================================================================

@user_client.on(events.NewMessage())
async def on_new_message(event):
    try:
        if not STATE["forwarding_enabled"]:
            return
        if SOURCE_PEER_ID is None:
            return
        peer = event.message.peer_id
        chan_id = getattr(peer, "channel_id", None)
        if chan_id is None or chan_id != SOURCE_ENTITY.id:
            return
        if not event.media:
            return
        await forward_txt(event.message, source_tag="live")
    except Exception as e:
        log.error(f"live handler error: {e}")

# ================================================================
# CONTROL BOT
# ================================================================

AUTHORIZED_IDS = set()

def authorized(user_id: int) -> bool:
    if not AUTHORIZED_IDS:
        return True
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
        "/restart — soft restart loop\n"
        "/debug — scan + explain every message\n"
        "/help — this message"
    )

async def debug_scan() -> str:
    lines = []
    count = 0
    async for msg in user_client.iter_messages(SOURCE_ENTITY, limit=20):
        count += 1
        meta = file_meta_from_message(msg)
        if not meta:
            lines.append(f"msg {msg.id}: no media")
            continue
        if meta["kind"] != "document":
            lines.append(f"msg {msg.id}: {meta['kind']}")
            continue
        tag = []
        if not meta["is_txt"]: tag.append("not_txt")
        if not meta["is_under_50mb"]: tag.append(">50MB")
        if is_seen(meta["file_id"]): tag.append("seen")
        status = "OK" if not tag else ",".join(tag)
        lines.append(f"msg {msg.id}: '{meta['file_name']}' {human_size(meta['file_size'])} → {status}")
    if count == 0:
        return "no messages in channel"
    return "\n".join(lines[:15])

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
            await event.reply(
                f"**STATUS**\n"
                f"forwarding: {'ON' if STATE['forwarding_enabled'] else 'OFF'}\n"
                f"source: {getattr(SOURCE_ENTITY,'title','?')} (peer {SOURCE_PEER_ID})\n"
                f"target: @{TARGET_BOT_USERNAME} (id {getattr(TARGET_BOT_ENTITY,'id','?')})\n"
                f"seen files: {len(STATE['seen_file_ids'])}\n"
                f"uptime since: {STATE['started_at']}\n"
            )
        elif cmd == "on":
            STATE["forwarding_enabled"] = True
            save_state(STATE)
            await event.reply("forwarding **ON**")
        elif cmd == "off":
            STATE["forwarding_enabled"] = False
            save_state(STATE)
            await event.reply("forwarding **OFF**")
        elif cmd == "stats":
            await event.reply(
                f"**STATS**\n"
                f"forwarded: {STATE['forwarded_count']}\n"
                f"last ts: {STATE['last_forward_ts'] or 'never'}\n"
                f"last name: {STATE['last_forward_name'] or '-'}\n"
                f"last size: {human_size(STATE['last_forward_size'])}\n"
            )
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
        elif cmd == "restart":
            await event.reply("poller is already looping — state preserved")
        elif cmd == "debug":
            await event.reply("scanning…")
            try:
                txt = await debug_scan()
                await event.reply(f"```\n{txt}\n```")
            except Exception as e:
                await event.reply(f"debug failed: {e}")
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

    try:
        await bot_client.send_message(
            me.id,
            f"**FORWARDER ONLINE**\n"
            f"source: {getattr(SOURCE_ENTITY,'title','?')}\n"
            f"target: @{TARGET_BOT_USERNAME} (id {getattr(TARGET_BOT_ENTITY,'id','?')})\n"
            f"forwarding: {'ON' if STATE['forwarding_enabled'] else 'OFF'}\n"
            f"boot: {now_iso()}\n"
        )
    except Exception as e:
        log.warning(f"boot notify failed: {e}")

async def shutdown(sig):
    log.info(f"shutting down ({sig})…")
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
        log.info("interrupted")
    except Exception as e:
        log.exception(f"fatal: {e}")
        sys.exit(1)
