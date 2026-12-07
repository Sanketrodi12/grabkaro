#!/usr/bin/env python3
"""GrabKaro Telegram bot — @Grabmyvideobot ("TeraboxBot").

Long-polling bot built on plain `requests` (no extra dependencies).
The token is read from the TELEGRAM_BOT_TOKEN environment variable —
it is NEVER hardcoded, logged, or printed.

Behaviour:
  /start, /help  -> Hinglish welcome (+ "Open App" button if MINIAPP_URL set)
  Terabox link   -> resolve with the same resolver as the website; reply with
                    file name, size, Play (HLS) + website-download buttons
  DiskWala link  -> real metadata (temp_info) + honest app-only note
  anything else  -> polite hint to send a link

Optional env:
  MINIAPP_URL     public https URL of the Mini App (…/miniapp). When set,
                  /start gets a Web App button and the bot registers the
                  commands (+ the chat menu button) automatically on
                  startup — `bot.py --setup` does the same on demand.
  PUBLIC_BASE_URL public base URL of the website, used for the
                  "Download on Website" button (deep link with ?url=).

Usage:
  TELEGRAM_BOT_TOKEN=... python bot.py            # run the bot
  TELEGRAM_BOT_TOKEN=... python bot.py --setup    # set commands (+ menu btn)
  TELEGRAM_BOT_TOKEN=... python bot.py --simulate # handler test, no chat spam
"""
import os
import re
import sys
import time
from urllib.parse import quote_plus

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from app import detect_platform, human_size          # noqa: E402
from diskwala_resolver import DiskwalaError, resolve_diskwala   # noqa: E402
from terabox_resolver import TeraboxError, list_files, resolve_share  # noqa: E402

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
API = f"https://api.telegram.org/bot{TOKEN}"
MINIAPP_URL = os.environ.get("MINIAPP_URL", "")
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")

URL_RE = re.compile(r'https?://[^\s]+')


def md_safe(s: str) -> str:
    """Strip Telegram-Markdown control chars from dynamic text (file names)."""
    return re.sub(r'[*_`\[\]]', '', str(s))

WELCOME = (
    "👋 Namaste! Main *GrabKaro Bot* hoon.\n\n"
    "📥 *Terabox link pathva, direct download link milto.*\n"
    "Bas Terabox ya DiskWala ka share link yahan bhejo — main file ki details, "
    "Play aur Download ke buttons dunga. No app install, no login!\n\n"
    "DiskWala ke liye: file ki details milengi (download sirf DiskWala app me "
    "hota hai — bot me sach bolta hoon 😊)."
)

HINT = ("🤔 Ye samajh nahi aaya. Mujhe *Terabox* ya *DiskWala* ka share link "
        "bhejo — main turant details + download buttons dunga.")


def api_call(method: str, **params):
    r = requests.post(f"{API}/{method}", json=params, timeout=65)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {data.get('description')}")
    return data["result"]


def start_markup():
    rows = []
    if MINIAPP_URL.startswith("https://"):
        rows.append([{"text": "📲 Open App", "web_app": {"url": MINIAPP_URL}}])
    return {"inline_keyboard": rows} if rows else None


def build_reply(text: str) -> dict:
    """Pure-ish handler: returns {text, reply_markup?, parse_mode?} for a message."""
    m = URL_RE.search(text or "")
    if not m:
        return {"text": HINT, "parse_mode": "Markdown"}
    url = m.group(0)
    platform = detect_platform(url)

    if platform == "diskwala":
        try:
            d = resolve_diskwala(url)
        except DiskwalaError as e:
            return {"text": f"❌ {e}"}
        msg = (f"🎬 *{md_safe(d['name'])}*\n"
               f"📦 Size: {human_size(d['size'])} · Type: {d['type'] or d['extension']}\n")
        if d["uploader"]:
            msg += f"👤 Uploader: {md_safe(d['uploader'])}\n"
        msg += ("\n⚠️ *Sach baat:* DiskWala ka download sirf DiskWala app ke andar "
                "hota hai — web par uska server download block karta hai. "
                "File dekhne ke liye neeche wala button dabao.")
        return {"text": msg, "parse_mode": "Markdown",
                "reply_markup": {"inline_keyboard": [[
                    {"text": "Open in DiskWala", "url": d["open_url"]}]]}}

    if platform == "terabox":
        try:
            share = resolve_share(url)
            files = list_files(share)
        except TeraboxError as e:
            return {"text": f"❌ {e}"}
        videos = [f for f in files if not f["is_dir"]] or files
        lines = ["✅ *Link mil gaya!*\n"]
        buttons = []
        for f in videos[:5]:
            lines.append(f"🎬 *{md_safe(f['name'])}*\n📦 Size: {human_size(f['size'])}")
            stream_url = share.streaming_url(f["fs_id"], "M3U8_AUTO_480")
            row = [{"text": "▶ Play (Stream)", "url": stream_url}]
            if PUBLIC_BASE_URL:
                row.append({"text": "⬇ Download",
                            "url": f"{PUBLIC_BASE_URL}/?url={quote_plus(url)}"})
            buttons.append(row)
        dlink = ""
        try:
            dlink = share.try_dlink()
        except Exception:
            dlink = ""
        if dlink:
            buttons.insert(0, [{"text": "⬇ Direct Download", "url": dlink}])
        if MINIAPP_URL.startswith("https://"):
            buttons.append([{"text": "📲 Open App", "web_app": {"url": MINIAPP_URL}}])
        lines.append("\n▶ *Play* dabao to online dekho (VLC/MX Player me bhi chalega), "
                     "⬇ *Download* se file save karo.")
        out = {"text": "\n".join(lines), "parse_mode": "Markdown"}
        if buttons:
            out["reply_markup"] = {"inline_keyboard": buttons}
        return out

    return {"text": HINT, "parse_mode": "Markdown"}


def send_reply(chat_id: int, reply: dict):
    payload = {"chat_id": chat_id, "text": reply["text"]}
    if reply.get("parse_mode"):
        payload["parse_mode"] = reply["parse_mode"]
    if reply.get("reply_markup"):
        payload["reply_markup"] = reply["reply_markup"]
    api_call("sendMessage", **payload)


def handle_update(update: dict):
    msg = update.get("message") or update.get("edited_message")
    if not msg or "text" not in msg:
        return
    chat_id = msg["chat"]["id"]
    text = msg["text"].strip()
    if text.startswith("/start") or text.startswith("/help"):
        reply = {"text": WELCOME, "parse_mode": "Markdown"}
        mk = start_markup()
        if mk:
            reply["reply_markup"] = mk
        send_reply(chat_id, reply)
        return
    api_call("sendChatAction", chat_id=chat_id, action="typing")
    send_reply(chat_id, build_reply(text))


def setup():
    me = api_call("getMe")
    print(f"getMe OK: @{me.get('username')} ({me.get('first_name')}) id={me.get('id')}")
    api_call("setMyCommands", commands=[
        {"command": "start", "description": "Start — link bhejo, download pao"},
        {"command": "help", "description": "Bot kaise use karein"},
    ])
    print("setMyCommands OK: start, help")
    if MINIAPP_URL.startswith("https://"):
        api_call("setChatMenuButton", menu_button={
            "type": "web_app", "text": "📲 Open App",
            "web_app": {"url": MINIAPP_URL}})
        print(f"setChatMenuButton OK -> {MINIAPP_URL}")
    else:
        print("setChatMenuButton SKIPPED: MINIAPP_URL env not set to an https URL "
              "(set it after the website is deployed, then re-run --setup).")


def auto_setup():
    """Best-effort setup on normal startup: register the /start and /help
    commands and, when MINIAPP_URL is set, the chat menu button. Every step
    is wrapped so a failure is only logged — it never stops the bot."""
    try:
        api_call("setMyCommands", commands=[
            {"command": "start", "description": "Start — link bhejo, download pao"},
            {"command": "help", "description": "Bot kaise use karein"},
        ])
        print("auto-setup: setMyCommands OK (start, help)")
    except Exception as e:
        print(f"auto-setup: setMyCommands failed (continuing): {e}")
    if MINIAPP_URL.startswith("https://"):
        try:
            api_call("setChatMenuButton", menu_button={
                "type": "web_app", "text": "📲 Open App",
                "web_app": {"url": MINIAPP_URL}})
            print(f"auto-setup: setChatMenuButton OK -> {MINIAPP_URL}")
        except Exception as e:
            print(f"auto-setup: setChatMenuButton failed (continuing): {e}")
    else:
        print("auto-setup: menu button skipped (MINIAPP_URL not set)")


def simulate():
    for sample in ("https://1024terabox.com/s/1BafdBgHAcnGtrBGDjw1xnw",
                   "https://www.diskwala.com/app/6b14edbfd1b63d653ed47f0a",
                   "hello bot"):
        print(f"\n### INPUT: {sample}")
        reply = build_reply(sample)
        print(reply["text"][:600])
        if reply.get("reply_markup"):
            print("BUTTONS:", reply["reply_markup"])


def main():
    if not TOKEN:
        sys.exit("TELEGRAM_BOT_TOKEN env var is not set.")
    if "--setup" in sys.argv:
        setup()
        return
    if "--simulate" in sys.argv:
        simulate()
        return
    me = api_call("getMe")
    print(f"Bot live: @{me.get('username')} — polling…")
    auto_setup()
    offset = None
    while True:
        try:
            params = {"timeout": 50, "allowed_updates": ["message"]}
            if offset is not None:
                params["offset"] = offset
            updates = api_call("getUpdates", **params)
            for u in updates:
                offset = u["update_id"] + 1
                try:
                    handle_update(u)
                except Exception as e:
                    print(f"update error: {e}")
        except Exception as e:
            print(f"poll error: {e}")
            time.sleep(3)


if __name__ == "__main__":
    main()
