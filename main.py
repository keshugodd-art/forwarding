#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TELEGRAM FORWARDER - FINAL DEPLOYMENT
Control panel + robust MIME-based scanner forwarding to CHECKER BOT ID.
"""

import sys
import os
import asyncio
import sqlite3
import random
import logging
from datetime import datetime, timedelta
from pathlib import Path

sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

# ========== INSTALL TELETHON ==========
try:
    from telethon import TelegramClient, events
    from telethon.sessions import StringSession
    from telethon.tl.types import DocumentAttributeFilename
    from telethon.errors import FloodWaitError
except ImportError:
    import subprocess
    subprocess.check_call([sys.executable, "-m", "pip", "install", "telethon", "--quiet"])
    from telethon import TelegramClient, events
    from telethon.sessions import StringSession
    from telethon.tl.types import DocumentAttributeFilename
    from telethon.errors import FloodWaitError

# ========== CONFIG ==========
API_ID = 2040
API_HASH = 'b18441a1ff607e10a989891a5462e627'

SESSION_STRING = '1BVtsOJYBu5e3_w2tzyQKDivSrxpr_tl4EdFbl4aYy2Y6JNdha62NHJrXi4K5VjSR3wEte_bKK67XIuAIckXGN4z3KtFPlXcr3cX0-AHSYyCixqz7P7uNw2Tmil4keLyVSkgDHFr7rQDxuGol9K2AYUyMDjRvCAaWIZTJQ_1t4Jlcn1pJGDfcS2fcpNTpGrsURCPHGSIs61RsO8JvFb2u3xty_-qoqtSkBnTq6Dc0bWM60FzT4Vg1UsdfgoLEqjaENqqRaDk0QB07v6yEPNA49BB1UP6Bm1hxcy4cgItxcY8UwYsUH1th3tDlvCpe_s9DFi63MePXc7BSKlMmzxvs-6KtMYQS5Ak='

CONTROL_BOT_TOKEN = '8904895394:AAH6rz5AJVIwWIPYMKnIrQkVAf81mSTO6cY'
CHECKER_BOT_ID = 8872438487

# Time window for "latest" files (in minutes)
# If you want it to catch files uploaded within the last X minutes.
TIME_WINDOW_MINUTES = 60

# State control
forwarding_enabled = True
STATE_START_TIME = datetime.now()

# ========== DATABASE ==========
DB_PATH = Path('forwarded.db')
conn = sqlite3.connect(DB_PATH)
c = conn.cursor()
c.execute('CREATE TABLE IF NOT EXISTS files (id TEXT PRIMARY KEY, time TEXT, filename TEXT, size INTEGER)')
conn.commit()

def is_forwarded(file_id):
    c.execute('SELECT 1 FROM files WHERE id = ?', (file_id,))
    return c.fetchone() is not None

def mark_forwarded(file_id, filename, size):
    c.execute('INSERT OR IGNORE INTO files (id, time, filename, size) VALUES (?, ?, ?, ?)', 
              (file_id, datetime.now().isoformat(), filename, size))
    conn.commit()

def get_stats():
    count = c.execute('SELECT COUNT(*) FROM files').fetchone()[0]
    last = c.execute('SELECT filename, time, size FROM files ORDER BY time DESC LIMIT 1').fetchone()
    return count, last

# ========== MAIN ==========
async def main():
    print("\n📡 Connecting with session...", flush=True)
    
    user = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
    
    try:
        await user.start()
    except Exception as e:
        print(f"❌ Connection failed: {e}", flush=True)
        return
    
    me = await user.get_me()
    print(f"✅ Userbot logged in: {me.first_name} [ID: {me.id}]", flush=True)
    
    print("🤖 Connecting control bot...", flush=True)
    control = TelegramClient('control', API_ID, API_HASH)
    await control.start(bot_token=CONTROL_BOT_TOKEN)
    bot_me = await control.get_me()
    print(f"✅ Control bot connected: @{bot_me.username}", flush=True)
    
    # Ensure we have the checker bot entity resolved
    try:
        checker_entity = await user.get_input_entity(CHECKER_BOT_ID)
        print(f"🎯 Checker bot resolved: ID {CHECKER_BOT_ID}", flush=True)
    except Exception as e:
        print(f"⚠️ Checker bot resolution failed: {e}", flush=True)
        print("We'll try to resolve it dynamically during forwarding.", flush=True)
        checker_entity = None

    # ========== SCAN & FORWARD FUNCTION ==========
    async def scan_and_forward(user_client):
        if not forwarding_enabled:
            return
            
        print("🔍 Scanning dialogs...", flush=True)
        try:
            dialogs = await user_client.get_dialogs()
            # We only look at channels and groups (not private chats)
            channels = [d for d in dialogs if d.is_channel or d.is_group]
            
            since = datetime.now() - timedelta(minutes=TIME_WINDOW_MINUTES)
            
            for dialog in channels:
                try:
                    count = 0
                    
                    # Fetch recent messages
                    async for msg in user_client.iter_messages(dialog.entity, limit=50, offset_date=since):
                        if not msg.document:
                            continue
                        
                        mime = msg.document.mime_type or ''
                        # Check for txt by MIME or extension
                        is_txt = mime.endswith('txt') or mime.endswith('plain')
                        if not is_txt:
                            continue
                        
                        if msg.document.size > 50 * 1024 * 1024:
                            continue
                        
                        file_name = None
                        for attr in msg.document.attributes:
                            if isinstance(attr, DocumentAttributeFilename):
                                file_name = attr.file_name
                                break
                        if not file_name:
                            # Fallback if no filename attribute
                            file_name = f"file_{msg.id}.txt"
                        
                        file_id = f"{dialog.id}_{msg.id}_{file_name}"
                        
                        if is_forwarded(file_id):
                            continue
                        
                        count += 1
                        print(f"📄 Found: {file_name} ({msg.document.size/1024:.1f}KB) from {dialog.name}", flush=True)
                        
                        try:
                            target = checker_entity or await user_client.get_input_entity(CHECKER_BOT_ID)
                            await user_client.forward_messages(target, messages=[msg.id], from_peer=dialog.entity)
                            mark_forwarded(file_id, file_name, msg.document.size)
                            print(f"✅ Forwarded: {file_name}", flush=True)
                        except Exception as e:
                            print(f"❌ Forward failed: {e}", flush=True)
                        
                        await asyncio.sleep(random.uniform(0.5, 1.5))
                    
                    if count > 0:
                        print(f"📤 Forwarded {count} files from {dialog.name}", flush=True)
                        
                except FloodWaitError as e:
                    print(f"⏳ Flood wait: {e.seconds}s", flush=True)
                    await asyncio.sleep(e.seconds + 1)
                except Exception as e:
                    print(f"❌ Error on {dialog.name}: {e}", flush=True)
                    
        except Exception as e:
            print(f"💥 Scan error: {e}", flush=True)

    # ========== SCANNER LOOP ==========
    async def scanner_loop():
        print("🔄 Scanner loop started", flush=True)
        while True:
            try:
                await scan_and_forward(user)
                delay = random.randint(5, 10)
                await asyncio.sleep(delay)
            except Exception as e:
                print(f"💥 Scanner loop error: {e}", flush=True)
                await asyncio.sleep(10)

    # ========== COMMAND HANDLER ==========
    @control.on(events.NewMessage)
    async def handle_commands(event):
        global forwarding_enabled
        text = event.raw_text or ""
        if not text.startswith("/"):
            return
            
        cmd = text.split()[0].lower()
        
        if cmd == '/status':
            count, last = get_stats()
            status = "ON" if forwarding_enabled else "OFF"
            await event.reply(
                f"**STATUS**\n"
                f"Forwarding: **{status}**\n"
                f"Total forwarded: {count}\n"
                f"Last file: {last[0] if last else 'None'}\n"
                f"Uptime since: {STATE_START_TIME.strftime('%Y-%m-%d %H:%M')}\n"
                f"Checker ID: `{CHECKER_BOT_ID}`"
            )
        
        elif cmd == '/on':
            forwarding_enabled = True
            await event.reply("🟢 Forwarding **ON**")
            
        elif cmd == '/off':
            forwarding_enabled = False
            await event.reply("🔴 Forwarding **OFF**")
        
        elif cmd == '/stats':
            count, last = get_stats()
            await event.reply(
                f"**STATS**\n"
                f"Total: {count} files\n"
                f"Last: {last[0] if last else 'None'}\n"
                f"Size: {last[2]/1024:.1f}KB" if last else ""
            )
            
        elif cmd == '/last':
            count, last = get_stats()
            if last:
                await event.reply(f"Last: `{last[0]}`\nTime: {last[1]}\nSize: {last[2]/1024:.1f}KB")
            else:
                await event.reply("No files forwarded yet.")
        
        elif cmd == '/scan':
            await event.reply("🔍 Forcing manual scan...")
            await scan_and_forward(user)
            await event.reply("✅ Manual scan complete")
            
        elif cmd == '/purge':
            c.execute('DELETE FROM files')
            conn.commit()
            await event.reply("🗑️ Dedupe database cleared.")
            
        elif cmd == '/help':
            await event.reply(
                "**CONTROL PANEL**\n"
                "/status — current state\n"
                "/on — enable auto-forwarding\n"
                "/off — disable auto-forwarding\n"
                "/scan — trigger manual scan\n"
                "/stats — counters\n"
                "/last — last forwarded file\n"
                "/purge — clear dedupe database\n"
                "/help — this menu"
            )
        else:
            await event.reply("Unknown command — /help")

    # ========== START ==========
    print("\n" + "=" * 50, flush=True)
    print("✅ ALL SYSTEMS READY", flush=True)
    print(f"📤 Target Checker ID: {CHECKER_BOT_ID}", flush=True)
    print(f"🎯 Control Bot: @{bot_me.username}", flush=True)
    print("=" * 50, flush=True)
    
    asyncio.create_task(scanner_loop())
    
    print("🎧 Listening for commands...", flush=True)
    await control.run_until_disconnected()

# ========== RUN ==========
if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n🛑 Stopped", flush=True)
    except Exception as e:
        print(f"💀 Fatal: {e}", flush=True)
        import traceback
        traceback.print_exc()
