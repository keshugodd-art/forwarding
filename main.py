# main.py — telegram forwarder, userbot + control panel, Railway-ready
# session string is hardcoded — no env var required for it.
import asyncio
import io
import logging
import os
import sqlite3
import sys
import time
from collections import deque

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message as AiogramMessage
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeFilename

# ---------------- config ----------------
API_ID = 37897922
API_HASH = "6761ebe743a7389115a99af249cbbae6"
PHONE = "+918810425806"

# baked-in session string — do not share
SESSION_STRING = "1BVtsOJYBuxd0PJ6fyF6zsCyM-coXv0N5PY7yIINvv6EvahJsfeBGgIYWQ-cHrhu9A1txsqJcCRgm4WosrB9fHzRfY2geo5D_7-G8BJBEdqka4YqnKXxpabj4HeGjnbRtiQshucIV6yeFjN_lK0Kr2iOByPc0BRNz1FdLRpXbAG_10cau1o11BRQpneGYsrvY9r6-O8q3So7MOIqh-fzJ47-QR7oaRZ3o8yB2ShFXo7mG0Bmv1eIqbMGODgvYZYqCJD55vDyuAEckWZLkNrl0mohBRe5uyLxMDc5NfRdoR-y9lEVoysT2PP0RRsoQf53qIAuCSTgJaH1c6dPK-OOxr3fZ9o4s1t8="

ADMIN_ID = 8627710307
CONTROL_BOT_TOKEN = "8904895394:AAGM0yqOQVQwaNmMqldk5Sb_TL0R882m7EI"
CHANNEL_USERNAME = "MeowLeakRepost"
TARGET_BOT_ID = 9166293038
PORT = int(os.getenv("PORT", "8080"))
MAX_SIZE = 50 * 1024 * 1024  # 50 MiB
SCAN_ON_START = 200
DB_PATH = "/tmp/forwarder.db"
PUBLIC_DOMAIN = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()

# ---------------- runtime state ----------------
START_TS = time.time()
STATE = {
    "running": True,
    "started_at": START_TS,
    "forwarded_total": 0,
    "rejected_total": 0,
    "last_file": None,
    "last_forwarded_at": None,
    "last_forwarded_size": None,
}
LOG_RING = deque(maxlen=200)


class RingHandler(logging.Handler):
    def emit(self, record):
        try:
            LOG_RING.append(self.format(record))
        except Exception:
            pass


def setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    logging.getLogger().addHandler(RingHandler())


log = logging.getLogger("forwarder")

# ---------------- dedup ----------------
def db_init():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS forwarded (
            file_uid TEXT PRIMARY KEY,
            msg_id INTEGER,
            size INTEGER,
            ts INTEGER
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS rejected (
            file_uid TEXT PRIMARY KEY,
            msg_id INTEGER,
            reason TEXT,
            ts INTEGER
        )"""
    )
    conn.commit()
    return conn


DB = db_init()


def seen(uid: str) -> bool:
    cur = DB.execute("SELECT 1 FROM forwarded WHERE file_uid=?", (uid,))
    return cur.fetchone() is not None


def record(uid: str, msg_id: int, size: int):
    DB.execute(
        "INSERT OR REPLACE INTO forwarded VALUES(?,?,?,?)",
        (uid, msg_id, size, int(time.time())),
    )
    DB.commit()


def record_rejected(uid: str, msg_id: int, reason: str):
    DB.execute(
        "INSERT OR REPLACE INTO rejected VALUES(?,?,?,?)",
        (uid, msg_id, reason, int(time.time())),
    )
    DB.commit()


def dedup_reset() -> int:
    n = DB.execute("SELECT COUNT(*) FROM forwarded").fetchone()[0]
    DB.execute("DELETE FROM forwarded")
    DB.commit()
    return n

# ---------------- helpers ----------------
def is_txt(doc) -> bool:
    mime = (doc.mime_type or "").lower()
    fname = ""
    for attr in doc.attributes or []:
        if isinstance(attr, DocumentAttributeFilename):
            fname = attr.file_name.lower()
    return fname.endswith(".txt") or mime == "text/plain"


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{n}B"
        n /= 1024
    return f"{n}B"


def uptime() -> str:
    s = int(time.time() - START_TS)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}h{m}m{sec}s"

# ---------------- telethon userbot ----------------
tg = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)


async def resolve_channel():
    try:
        return await tg.get_entity(f"@{CHANNEL_USERNAME}")
    except Exception as e:
        log.warning("channel by username failed: %s", e)
        try:
            return await tg.get_entity(int(CHANNEL_USERNAME))
        except Exception as e2:
            log.error("channel resolve failed entirely: %s", e2)
            return None


async def join_channel(entity):
    try:
        from telethon.tl.functions.channels import JoinChannelRequest
        await tg(JoinChannelRequest(entity))
        log.info("joined channel %s", getattr(entity, "title", entity.id))
    except Exception as e:
        log.info("join skipped (already in / private): %s", e)


async def forward_doc(client, target_peer, msg):
    buf = io.BytesIO()
    await client.download_media(msg, file=buf)
    buf.seek(0)
    fname = None
    for attr in msg.document.attributes or []:
        if isinstance(attr, DocumentAttributeFilename):
            fname = attr.file_name
    await client.send_file(
        target_peer,
        buf,
        file_name=fname or f"file_{msg.id}.txt",
        force_document=True,
    )


async def handle_message(event):
    if not STATE["running"]:
        return
    msg = event.message
    if not msg.document:
        return
    doc = msg.document

    if not is_txt(doc):
        STATE["rejected_total"] += 1
        record_rejected(doc.id, msg.id, "not_txt")
        log.info("reject msg=%s reason=not_txt mime=%s", msg.id, doc.mime_type)
        return

    if doc.size > MAX_SIZE:
        STATE["rejected_total"] += 1
        record_rejected(doc.id, msg.id, "too_big")
        log.info("reject msg=%s reason=too_big size=%s", msg.id, human(doc.size))
        return

    uid = doc.id
    if seen(uid):
        log.info("skip msg=%s uid=%s already_forwarded", msg.id, uid)
        return

    target = await tg.get_entity(TARGET_BOT_ID)
    try:
        await forward_doc(tg, target, msg)
    except Exception as e:
        log.error("forward failed msg=%s err=%s", msg.id, e)
        return

    record(uid, msg.id, doc.size)
    STATE["forwarded_total"] += 1
    STATE["last_file"] = f"msg={msg.id} size={human(doc.size)}"
    STATE["last_forwarded_at"] = int(time.time())
    STATE["last_forwarded_size"] = doc.size
    log.info("forwarded msg=%s uid=%s size=%s", msg.id, uid, human(doc.size))


async def startup_scan(entity):
    log.info("startup scan: last %s msgs in %s", SCAN_ON_START, CHANNEL_USERNAME)
    try:
        async for msg in tg.iter_messages(entity, limit=SCAN_ON_START):
            if msg.document and is_txt(msg.document) and msg.document.size <= MAX_SIZE:
                uid = msg.document.id
                if not seen(uid):
                    try:
                        target = await tg.get_entity(TARGET_BOT_ID)
                        await forward_doc(tg, target, msg)
                        record(uid, msg.id, msg.document.size)
                        STATE["forwarded_total"] += 1
                        STATE["last_file"] = f"msg={msg.id} size={human(msg.document.size)}"
                        STATE["last_forwarded_at"] = int(time.time())
                        STATE["last_forwarded_size"] = msg.document.size
                        log.info("backfill forwarded msg=%s uid=%s", msg.id, uid)
                    except Exception as e:
                        log.error("backfill forward failed msg=%s err=%s", msg.id, e)
    except Exception as e:
        log.error("startup scan failed: %s", e)


async def run_userbot():
    await tg.start()
    me = await tg.get_me()
    log.info("userbot up as %s id=%s", me.username or me.first_name, me.id)
    entity = await resolve_channel()
    if entity is None:
        log.error("channel not found, exiting userbot loop")
        return
    await join_channel(entity)
    tg.add_event_handler(handle_message, events.NewMessage(chats=entity))
    await startup_scan(entity)
    await tg.run_until_disconnected()

# ---------------- control panel bot (aiogram) ----------------
dp = Dispatcher()


def admin_only(func):
    async def wrapper(msg: AiogramMessage, *a, **kw):
        if msg.from_user and msg.from_user.id == ADMIN_ID:
            return await func(msg, *a, **kw)
        await msg.answer("not your bench.")
    wrapper.__name__ = func.__name__
    return wrapper


def status_text() -> str:
    running = "ON" if STATE["running"] else "OFF"
    last_at = (
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(STATE["last_forwarded_at"]))
        if STATE["last_forwarded_at"] else "never"
    )
    return (
        f"forwarder: {running}\n"
        f"uptime: {uptime()}\n"
        f"channel: @{CHANNEL_USERNAME}\n"
        f"target bot: {TARGET_BOT_ID}\n"
        f"forwarded: {STATE['forwarded_total']}\n"
        f"rejected: {STATE['rejected_total']}\n"
        f"last: {STATE['last_file'] or 'none'} @ {last_at}\n"
        f"limit: {human(MAX_SIZE)} .txt only"
    )


@dp.message(Command("start", "help", "menu"))
@admin_only
async def cmd_help(msg: AiogramMessage):
    await msg.answer(
        "control panel\n\n"
        "/status — current state\n"
        "/on /off — toggle forwarding\n"
        "/restart — hard restart container\n"
        "/stats — counters\n"
        "/last — last forwarded file\n"
        "/list — last 20 forwarded uids\n"
        "/dedup_reset — wipe dedup (files can resend)\n"
        "/ping — liveness\n"
        "/log — last 40 log lines\n"
        "/info — config\n"
        "/health — internal health check\n"
    )


@dp.message(Command("status"))
@admin_only
async def cmd_status(msg: AiogramMessage):
    await msg.answer(status_text())


@dp.message(Command("on"))
@admin_only
async def cmd_on(msg: AiogramMessage):
    STATE["running"] = True
    log.info("forwarding turned ON by admin")
    await msg.answer("forwarding ON.")


@dp.message(Command("off"))
@admin_only
async def cmd_off(msg: AiogramMessage):
    STATE["running"] = False
    log.info("forwarding turned OFF by admin")
    await msg.answer("forwarding OFF — monitoring continues, no sends.")


@dp.message(Command("restart"))
@admin_only
async def cmd_restart(msg: AiogramMessage):
    await msg.answer("restarting container…")
    await asyncio.sleep(0.5)
    os._exit(0)


@dp.message(Command("stats"))
@admin_only
async def cmd_stats(msg: AiogramMessage):
    row = DB.execute(
        "SELECT COUNT(*), COALESCE(SUM(size),0) FROM forwarded"
    ).fetchone()
    await msg.answer(
        f"forwarded_total: {STATE['forwarded_total']}\n"
        f"rejected_total: {STATE['rejected_total']}\n"
        f"dedup_rows: {row[0]}\n"
        f"bytes_moved: {human(row[1])}\n"
        f"uptime: {uptime()}"
    )


@dp.message(Command("last"))
@admin_only
async def cmd_last(msg: AiogramMessage):
    if not STATE["last_file"]:
        await msg.answer("no forwards yet.")
        return
    at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(STATE["last_forwarded_at"]))
    await msg.answer(f"last: {STATE['last_file']}\nat: {at}")


@dp.message(Command("list"))
@admin_only
async def cmd_list(msg: AiogramMessage):
    rows = DB.execute(
        "SELECT file_uid, msg_id, size, ts FROM forwarded ORDER BY ts DESC LIMIT 20"
    ).fetchall()
    if not rows:
        await msg.answer("empty.")
        return
    lines = []
    for uid, mid, size, ts in rows:
        lines.append(
            f"{time.strftime('%m-%d %H:%M', time.localtime(ts))} "
            f"msg={mid} {human(size)} uid={uid[:14]}…"
        )
    await msg.answer("\n".join(lines))


@dp.message(Command("dedup_reset"))
@admin_only
async def cmd_dedup_reset(msg: AiogramMessage):
    n = dedup_reset()
    log.info("dedup reset, wiped %s rows", n)
    await msg.answer(f"dedup cleared. {n} rows removed.")


@dp.message(Command("ping"))
@admin_only
async def cmd_ping(msg: AiogramMessage):
    await msg.answer(f"pong. {uptime()}")


@dp.message(Command("log"))
@admin_only
async def cmd_log(msg: AiogramMessage):
    if not LOG_RING:
        await msg.answer("no log yet.")
        return
    tail = list(LOG_RING)[-40:]
    text = "\n".join(tail)
    if len(text) > 3800:
        text = text[-3800:]
    await msg.answer(f"```\n{text}\n```", parse_mode="Markdown")


@dp.message(Command("info"))
@admin_only
async def cmd_info(msg: AiogramMessage):
    me = await tg.get_me() if tg.is_connected() else None
    who = f"@{me.username}" if (me and me.username) else (str(me.id) if me else "disconnected")
    await msg.answer(
        f"userbot: {who}\n"
        f"api_id: {API_ID}\n"
        f"phone: {PHONE}\n"
        f"channel: @{CHANNEL_USERNAME}\n"
        f"target bot id: {TARGET_BOT_ID}\n"
        f"limit: {human(MAX_SIZE)}\n"
        f"db: {DB_PATH}"
    )


@dp.message(Command("health"))
@admin_only
async def cmd_health(msg: AiogramMessage):
    connected = tg.is_connected()
    await msg.answer(
        f"userbot_connected: {connected}\n"
        f"db_ok: {'yes' if DB else 'no'}\n"
        f"uptime: {uptime()}"
    )


@dp.message(F.text.startswith("/"))
@admin_only
async def cmd_unknown(msg: AiogramMessage):
    await msg.answer("unknown command. /help for the panel.")

# ---------------- web (railway health) ----------------
async def web_health(_req):
    return web.json_response(
        {
            "ok": True,
            "uptime": uptime(),
            "forwarded": STATE["forwarded_total"],
            "running": STATE["running"],
        }
    )


async def run_web():
    app = web.Application()
    app.router.add_get("/", web_health)
    app.router.add_get("/health", web_health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("web health on :%s", PORT)


async def self_ping():
    if not PUBLIC_DOMAIN:
        log.info("self_ping disabled (no RAILWAY_PUBLIC_DOMAIN)")
        return
    import aiohttp
    url = f"https://{PUBLIC_DOMAIN}/health"
    async with aiohttp.ClientSession() as s:
        while True:
            try:
                async with s.get(url, timeout=10) as r:
                    log.info("self_ping %s -> %s", url, r.status)
            except Exception as e:
                log.warning("self_ping fail: %s", e)
            await asyncio.sleep(240)

# ---------------- entry ----------------
async def main():
    setup_logging()
    ctrl_bot = Bot(token=CONTROL_BOT_TOKEN)
    await ctrl_bot.send_message(
        ADMIN_ID, "forwarder starting… /help for the panel."
    )
    asyncio.create_task(run_userbot(), name="userbot")
    asyncio.create_task(run_web(), name="web")
    asyncio.create_task(self_ping(), name="self_ping")
    log.info("control panel online")
    await dp.start_polling(ctrl_bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("shutdown")