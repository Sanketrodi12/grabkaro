#!/usr/bin/env python3
"""GrabKaro Telegram bot — @Grabmyvideobot ("TeraboxBot").

Long-polling bot built on plain `requests` (no extra dependencies).
The token is read from the TELEGRAM_BOT_TOKEN environment variable —
it is NEVER hardcoded, logged, or printed.

Behaviour:
  /start         -> Hinglish welcome (+ "Open App" button if MINIAPP_URL set)
  /help          -> short usage text; /plans -> Premium packs;
  /status        -> caller's plan + downloads left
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
  TELEGRAM_BOT_TOKEN=... python bot.py --setup    # set profile + commands (+ menu btn)
  TELEGRAM_BOT_TOKEN=... python bot.py --simulate # handler test, no chat spam
"""
import os
import re
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from app import assemble_mp4, detect_platform, human_size   # noqa: E402
from diskwala_resolver import DiskwalaError, resolve_diskwala   # noqa: E402
from terabox_resolver import TeraboxError, list_files, resolve_share  # noqa: E402
import userstore                                     # noqa: E402

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
API = f"https://api.telegram.org/bot{TOKEN}"
MINIAPP_URL = os.environ.get("MINIAPP_URL", "")
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
IST = timezone(timedelta(hours=5, minutes=30))

# Ad step before free-tier deliveries: a short "preparing" message with
# one button to this URL, then a brief wait. Owner-swappable via env.
# Fallback is the Adsterra Direct Link "GrabKaro Direct Link" (32736534),
# wired 2026-12-08 so the sponsor step earns per click.
BOT_AD_URL = os.environ.get("BOT_AD_URL", "").strip() \
    or "https://auctionr.org/4/ffe2af8ffca634c06448843491c26657"
AD_WAIT_SECONDS = 6
BOT_MAX_SEND_BYTES = 50 * 1000 * 1000   # Telegram bot file-send cap (~50 MB)

# ---------------------------------------------------------------------------
# Public bot profile — applied from code by setup() / auto_setup()
# (setMyName / setMyShortDescription / setMyDescription / setMyCommands).
# Idempotent: Telegram simply overwrites with the same values on re-run.
# NOTE: a profile PHOTO cannot be set through the Bot API — the owner sets
# it once via BotFather (/setuserpic) using bot_profile.png in this folder.
BOT_NAME = "GrabKaro — Terabox Downloader"
BOT_SHORT_DESCRIPTION = ("Download Terabox videos instantly ⚡ Send a link, "
                         "get the video here. Free: 3 downloads/day.")
BOT_DESCRIPTION = (
    "GrabKaro downloads Terabox videos for you — just send any Terabox "
    "link and the video arrives right here in chat.\n\n"
    "✅ Free: 3 downloads every 24 hours\n"
    "💎 Premium unlimited: ₹21 / 15 days · ₹39 / 30 days\n"
    "🌐 Website: https://grabkaro.onrender.com"
)
BOT_COMMANDS = [
    {"command": "start", "description": "Start / send a Terabox link"},
    {"command": "plans", "description": "See Premium plans"},
    {"command": "status", "description": "My plan & downloads left"},
    {"command": "help", "description": "How to use GrabKaro"},
]

URL_RE = re.compile(r'https?://[^\s]+')


def md_safe(s: str) -> str:
    """Strip Telegram-Markdown control chars from dynamic text (file names)."""
    return re.sub(r'[*_`\[\]]', '', str(s))

WELCOME = (
    "👋 Namaste! Main *GrabKaro Bot* hoon.\n\n"
    "📥 *Terabox link pathva, video seedha yahi chat me milto.*\n"
    "Bas Terabox ya DiskWala ka share link yahan bhejo — main video khud "
    "isi chat me bhej dunga. No app install, no login!\n\n"
    "🆓 Free me har 24 ghante me *3 downloads* milte hain. "
    "⭐ Unlimited chahiye to /plans dekho — ₹21 me 15 din, ₹39 me 30 din.\n\n"
    "DiskWala ke liye: file ki details milengi (download sirf DiskWala app me "
    "hota hai — bot me sach bolta hoon 😊)."
)

HINT = ("🤔 Ye samajh nahi aaya. Mujhe *Terabox* ya *DiskWala* ka share link "
        "bhejo — main turant details + download buttons dunga.")

HELP_TEXT = (
    "❓ *GrabKaro kaise use karein*\n\n"
    "1️⃣ Koi bhi *Terabox link* copy karo\n"
    "2️⃣ Link yahi chat me bhej do\n"
    "3️⃣ Video seedha isi chat me aa jayega — download karke save kar lo 🎬\n\n"
    "🆓 Free: har 24 ghante me *3 downloads*\n"
    "⭐ Premium (unlimited) ke liye: /plans\n"
    "📊 Apna plan aur bache hue downloads dekhne ke liye: /status\n"
    "🌐 Website: https://grabkaro.onrender.com"
)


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


# --------------------------------------------------------------------------
# Free limit + Premium packs (manual UPI payment, admin approval)
def fmt_date(ts) -> str:
    return datetime.fromtimestamp(int(ts), IST).strftime("%d %b %Y")


def quota_line(quota: dict) -> str:
    """One-line status shown to the user after a delivered download."""
    if quota.get("admin"):
        return ("\n\n👑 *Owner account* — unlimited downloads, "
                "koi limit nahi, koi ads nahi.")
    if quota["premium"]:
        return (f"\n\n⭐ *Premium active hai* — unlimited downloads "
                f"(valid till {fmt_date(quota['plan_expiry'])}).")
    return (f"\n\n📊 Free downloads bache: *{quota['remaining']}"
            f"/{userstore.FREE_LIMIT}* (24 ghante me). "
            "Unlimited ke liye /plans dekho.")


def status_reply(user: dict) -> dict:
    """/status — the user's current plan + downloads left."""
    quota = userstore.check_quota(user["telegram_id"],
                                  user.get("username", ""),
                                  user.get("first_name", ""))
    if quota.get("admin"):
        text = ("👑 *Owner account*\n"
                "⭐ Unlimited downloads — koi limit nahi, koi ads nahi.")
    elif quota["premium"]:
        text = ("⭐ *Premium active hai*\n"
                "💎 Unlimited downloads — valid till "
                f"*{fmt_date(quota['plan_expiry'])}*.")
    else:
        text = ("🆓 *Free plan*\n"
                f"📊 Downloads bache: *{quota['remaining']}"
                f"/{userstore.FREE_LIMIT}* (24 ghante me)\n"
                "⭐ Unlimited ke liye /plans dekho — ₹21 me 15 din, "
                "₹39 me 30 din.")
    return {"text": text, "parse_mode": "Markdown"}


def paywall_reply() -> dict:
    p15, p30 = userstore.PLANS["pack15"], userstore.PLANS["pack30"]
    text = (
        "🚫 *Free downloads khatm ho gaye!*\n"
        f"Tumne pichhle 24 ghante me {userstore.FREE_LIMIT} free downloads "
        "use kar liye hain. Thoda wait karo, ya Premium lo — bilkul sasta hai:\n\n"
        "⭐ *Premium — Unlimited Downloads*\n"
        f"• ₹{p15['price']} — {p15['label']} unlimited\n"
        f"• ₹{p30['price']} — {p30['label']} unlimited\n\n"
        "👇 Neeche apna pack chuno:"
    )
    return {"text": text, "parse_mode": "Markdown",
            "reply_markup": {"inline_keyboard": [[
                {"text": f"₹{p15['price']} — {p15['label']}",
                 "callback_data": "pack:pack15"},
                {"text": f"₹{p30['price']} — {p30['label']}",
                 "callback_data": "pack:pack30"},
            ]]}}


def payment_reply(plan: str) -> dict:
    p = userstore.PLANS[plan]
    text = (
        f"⭐ *{p['label']} Unlimited — ₹{p['price']}*\n\n"
        "💳 *Payment karo (UPI — PhonePe / GPay / Paytm):*\n"
        f"UPI ID: `{userstore.UPI_ID}`\n"
        f"Amount: *₹{p['price']}* (exact yahi bhejna)\n\n"
        f"📲 UPI link (tap karke pay karo):\n{userstore.upi_link(plan)}\n\n"
        "✅ Payment ke baad apna *UTR / Transaction ID* yahi chat me bhejo "
        "(12-digit number hota hai, payment app ke history me milega). "
        "Admin verify karke tumhara plan activate kar dega. 🙏"
    )
    return {"text": text, "parse_mode": "Markdown"}


QR_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "static_upi_qr.png")


def send_photo_file(chat_id: int, path: str, caption: str = "") -> bool:
    """Upload a local image to a chat (multipart — separate from the
    JSON-based api_call). Failures are logged, never fatal."""
    try:
        with open(path, "rb") as fh:
            r = requests.post(f"{API}/sendPhoto",
                              data={"chat_id": chat_id, "caption": caption},
                              files={"photo": fh}, timeout=30)
        return bool(r.json().get("ok"))
    except Exception as e:
        print(f"sendPhoto failed: {e}")
        return False


def send_payment_pack(chat_id: int, plan: str):
    """Payment instructions + the owner's UPI QR photo (if present)."""
    send_reply(chat_id, payment_reply(plan))
    if os.path.exists(QR_PATH):
        p = userstore.PLANS[plan]
        send_photo_file(chat_id, QR_PATH,
                        caption=(f"📷 Scan karke pay karo — ₹{p['price']} "
                                 f"({p['label']} Unlimited). "
                                 "Payment ke baad UTR yahi chat me bhejo. ✅"))


# --------------------------------------------------------------------------
# Video delivery into the chat (direct bot flow + Mini App deep links).
# Telegram's webview blocks browser downloads, so the file itself is
# assembled (HLS -> MP4, the website's proven path) and sent with
# sendVideo. The download is counted at successful delivery.
def send_chat_file(chat_id: int, path: str, method: str = "sendVideo",
                   caption: str = "") -> bool:
    """Upload a local file via sendVideo / sendDocument (multipart)."""
    field = "video" if method == "sendVideo" else "document"
    data = {"chat_id": chat_id, "caption": caption}
    if method == "sendVideo":
        data["supports_streaming"] = "true"
    try:
        with open(path, "rb") as fh:
            r = requests.post(f"{API}/{method}", data=data,
                              files={field: fh}, timeout=600)
        return bool(r.json().get("ok"))
    except Exception as e:
        print(f"{method} failed: {e}")
        return False


def _website_fallback_text(source_url: str) -> str:
    if PUBLIC_BASE_URL:
        return ("\n🌐 Website se download karo — link ko *Chrome* me kholo:\n"
                f"{PUBLIC_BASE_URL}/?url={quote_plus(source_url)}")
    return "\n🌐 Ye file website (grabkaro) se download karo — link Chrome me kholo."


def deliver_video(chat_id: int, user: dict, quota: dict, share,
                  file_info: dict, source_url: str,
                  with_ad_step: bool) -> bool:
    """Assemble one file and send it into the chat. Returns True iff the
    file was delivered (only then is the download counted).

    Free users on the direct flow first get the short ad step
    ("⏳ Preparing your video…" + one sponsor button + ~6s wait);
    Premium users — and Mini App deep-link deliveries, whose users
    already saw the in-app ad-gate — skip it.
    """
    if with_ad_step and not quota["premium"]:
        send_reply(chat_id, {
            "text": ("⏳ *Preparing your video…*\n"
                     "Video ready ho raha hai — tab tak hamare sponsor ko "
                     "ek visit de do 👇\n"
                     "(Video kuch hi seconds me yahi chat me aa jayega.)"),
            "parse_mode": "Markdown",
            "reply_markup": {"inline_keyboard": [[
                {"text": "🌐 Visit Sponsor", "url": BOT_AD_URL}]]}})
        time.sleep(AD_WAIT_SECONDS)
    try:
        api_call("sendChatAction", chat_id=chat_id, action="upload_video")
    except Exception:
        pass
    tmpdir = None
    try:
        tmpdir, mp4_path, name, size = assemble_mp4(share, file_info)
    except Exception as e:
        print(f"assemble failed: {e}")
        send_reply(chat_id, {"text": ("❌ Video prepare nahi ho paya. "
                                      "Thodi der baad phir try karo."
                                      + _website_fallback_text(source_url)),
                             "parse_mode": "Markdown"})
        return False
    try:
        if size > BOT_MAX_SEND_BYTES:
            send_reply(chat_id, {"text": (
                "⚠️ Ye file Telegram ki limit (50 MB) se badi hai, isliye "
                "chat me nahi bhej sakta."
                + _website_fallback_text(source_url)),
                "parse_mode": "Markdown"})
            return False
        caption = (f"🎬 {md_safe(name)}\n📦 Size: {human_size(size)}\n\n"
                   f"🌐 {BOT_AD_URL}")
        ok = send_chat_file(chat_id, mp4_path, "sendVideo", caption)
        if not ok:
            ok = send_chat_file(chat_id, mp4_path, "sendDocument", caption)
        if not ok:
            send_reply(chat_id, {"text": ("❌ Video bhejne me dikkat aayi."
                                          + _website_fallback_text(source_url)),
                                 "parse_mode": "Markdown"})
            return False
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
    # Delivered — count it now (Premium is never counted).
    after = quota if quota["premium"] else userstore.record_download(
        user["telegram_id"])
    send_reply(chat_id, {"text": "✅ *Download bhej diya!*" + quota_line(after),
                         "parse_mode": "Markdown"})
    return True


def handle_bot_download(chat_id: int, user: dict, payload: str):
    """Mini App deep link: /start dl_<surl>_<fs_id> — deliver that exact
    file into this chat (the webview cannot download it itself)."""
    rest = payload[3:]
    surl, _, fs_str = rest.rpartition("_")
    if not surl or not fs_str.isdigit():
        send_reply(chat_id, {"text": "❌ Ye download link samajh nahi aaya. "
                                     "Mini App se phir try karo, ya Terabox "
                                     "link seedha yahi bhejo.",
                             "parse_mode": "Markdown"})
        return
    quota = userstore.check_quota(user["telegram_id"],
                                  user.get("username", ""),
                                  user.get("first_name", ""))
    if not quota["allowed"]:
        send_reply(chat_id, paywall_reply())
        return
    url = f"https://1024terabox.com/s/1{surl}"
    try:
        share = resolve_share(url)
        files = list_files(share)
    except TeraboxError as e:
        send_reply(chat_id, {"text": f"❌ {e}"})
        return
    file_info = next((f for f in files
                      if f["fs_id"] == int(fs_str) and not f["is_dir"]), None)
    if not file_info:
        send_reply(chat_id, {"text": "❌ File is share me nahi mili (link "
                                     "expire ho gaya hoga). Terabox link "
                                     "phir se bhejo.",
                             "parse_mode": "Markdown"})
        return
    deliver_video(chat_id, user, quota, share, file_info, url,
                  with_ad_step=False)


def forward_claim_to_admin(claim: dict) -> bool:
    """Send the claim to the admin chat with Approve / Reject buttons.
    If the admin chat is not known yet, the claim stays queued and is
    delivered the moment the admin first messages the bot."""
    admin_chat = userstore.get_admin_chat_id()
    if not admin_chat:
        print(f"claim #{claim['id']}: admin chat not known yet — queued.")
        return False
    p = userstore.PLANS[claim["plan"]]
    text = (
        f"💰 *New payment claim #{claim['id']}*\n"
        f"👤 User: {md_safe(claim.get('username') or '-')} "
        f"(id {claim['telegram_id']})\n"
        f"📦 Plan: {p['label']} — ₹{claim['amount']}\n"
        f"🧾 UTR: `{md_safe(claim['utr'])}`\n\n"
        "Payment apne UPI app me verify karke Approve ya Reject karo."
    )
    try:
        api_call("sendMessage", chat_id=admin_chat,
                 text=text, parse_mode="Markdown",
                 reply_markup={"inline_keyboard": [[
                     {"text": "✅ Approve",
                      "callback_data": f"claim:approve:{claim['id']}"},
                     {"text": "❌ Reject",
                      "callback_data": f"claim:reject:{claim['id']}"},
                 ]]})
        userstore.mark_claim_forwarded(claim["id"])
        return True
    except Exception as e:
        print(f"claim #{claim['id']}: admin forward failed: {e}")
        return False


def register_admin(chat_id: int, sender: dict) -> bool:
    """If this sender is the owner/admin, remember this chat for claim
    delivery and flush any claims that were queued before he arrived."""
    if not userstore.is_admin_user(sender.get("id"),
                                   sender.get("username", "")):
        return False
    userstore.record_admin_chat(chat_id, sender.get("id"))
    for claim in userstore.unforwarded_claims():
        forward_claim_to_admin(claim)
    return True


def handle_claim_text(user: dict, utr_text: str) -> dict:
    """A plain-text message while a pack is selected = the UTR claim."""
    plan = user.get("awaiting_plan") or ""
    if plan not in userstore.PLANS:
        return {"text": HINT, "parse_mode": "Markdown"}
    claim = userstore.create_claim(user["telegram_id"], user.get("username", ""),
                                   plan, utr_text)
    forward_claim_to_admin(claim)
    p = userstore.PLANS[plan]
    return {"text": (f"✅ *Claim mil gaya!* (#{claim['id']})\n"
                     f"Plan: {p['label']} — ₹{claim['amount']}\n"
                     "Admin payment verify karke plan activate karega — "
                     "thoda wait karo, yahi chat me confirmation milega. 🙏"),
            "parse_mode": "Markdown"}


def handle_callback(cq: dict):
    """Inline-button taps: pack selection (users) + claim decisions (admin)."""
    data = cq.get("data") or ""
    sender = cq.get("from") or {}
    uid = sender.get("id")
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id", uid)
    register_admin(chat_id, sender)

    def answer(text=""):
        try:
            api_call("answerCallbackQuery", callback_query_id=cq["id"],
                     text=text)
        except Exception as e:
            print(f"answerCallbackQuery failed: {e}")

    if data.startswith("pack:"):
        plan = data.split(":", 1)[1]
        if plan not in userstore.PLANS:
            answer("Ye pack available nahi hai.")
            return
        userstore.get_or_create_user(uid, sender.get("username", ""),
                                     sender.get("first_name", ""))
        userstore.set_awaiting_plan(uid, plan)
        answer("Pack select ho gaya — payment details dekho 👇")
        send_payment_pack(chat_id, plan)
        return

    if data.startswith("claim:"):
        register_admin(chat_id, sender)
        if not userstore.is_admin_user(uid, sender.get("username", "")):
            answer("Sirf admin hi ye kar sakta hai.")
            return
        parts = data.split(":")
        if len(parts) != 3:
            answer("Samajh nahi aaya.")
            return
        action, claim_id = parts[1], int(parts[2])
        result = userstore.decide_claim(claim_id, approve=(action == "approve"))
        if not result:
            answer("Claim pehle hi decide ho chuka hai.")
            return
        claim, cuser = result
        answer("Approve ho gaya ✅" if action == "approve" else "Reject ho gaya ❌")
        # Mark the admin message so the decision is visible in the chat.
        try:
            verdict = ("✅ APPROVED" if action == "approve" else "❌ REJECTED")
            api_call("editMessageText", chat_id=chat_id,
                     message_id=msg["message_id"],
                     text=f"{msg.get('text', '')}\n\n— {verdict}",
                     parse_mode="Markdown")
        except Exception as e:
            print(f"editMessageText failed: {e}")
        # Notify the user.
        if action == "approve":
            note = ("🎉 *Premium activate ho gaya!*\n"
                    f"⭐ Unlimited downloads — valid till "
                    f"*{fmt_date(cuser['plan_expiry'])}*.\n"
                    "Ab jitna chaaho download karo! 🚀")
        else:
            note = ("❌ *Payment verify nahi hua.*\n"
                    "Tumhara claim reject ho gaya hai. Agar payment sach me "
                    "hua hai to sahi UTR ke saath phir se /plans se claim "
                    "karo, ya thoda wait karke dobara try karo.")
        try:
            api_call("sendMessage", chat_id=claim["telegram_id"], text=note,
                     parse_mode="Markdown")
        except Exception as e:
            print(f"claim #{claim_id}: user notify failed: {e}")
        return

    answer()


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
    if "callback_query" in update:
        handle_callback(update["callback_query"])
        return
    msg = update.get("message") or update.get("edited_message")
    if not msg or "text" not in msg:
        return
    chat_id = msg["chat"]["id"]
    text = msg["text"].strip()
    sender = msg.get("from") or {}
    uid = sender.get("id", chat_id)
    user = userstore.get_or_create_user(uid, sender.get("username", ""),
                                        sender.get("first_name", ""))
    # Owner/admin discovery: the first time the admin messages the bot,
    # this chat becomes the claim-delivery address (queued claims flush).
    register_admin(chat_id, sender)

    if text.startswith("/start"):
        param = text.split(maxsplit=1)[1].strip() if " " in text else ""
        if param.startswith("dl_"):      # Mini App download deep link
            handle_bot_download(chat_id, user, param)
            return
        if param in userstore.PLANS:      # pack deep link from the Mini App
            userstore.set_awaiting_plan(uid, param)
            send_payment_pack(chat_id, param)
            return
        reply = {"text": WELCOME, "parse_mode": "Markdown"}
        mk = start_markup()
        if mk:
            reply["reply_markup"] = mk
        send_reply(chat_id, reply)
        return
    if text.startswith("/help"):
        reply = {"text": HELP_TEXT, "parse_mode": "Markdown"}
        mk = start_markup()
        if mk:
            reply["reply_markup"] = mk
        send_reply(chat_id, reply)
        return
    if text.startswith("/plans"):
        send_reply(chat_id, paywall_reply())
        return
    if text.startswith("/status"):
        send_reply(chat_id, status_reply(user))
        return
    if text.startswith("/cancel"):
        userstore.set_awaiting_plan(uid, "")
        send_reply(chat_id, {"text": "👍 Cancel ho gaya. Link bhejo, "
                                     "download shuru karte hain!",
                             "parse_mode": "Markdown"})
        return

    m = URL_RE.search(text)
    if not m:
        # Plain text while a pack is selected = UTR / transaction id claim.
        if user.get("awaiting_plan"):
            send_reply(chat_id, handle_claim_text(user, text))
            return
        send_reply(chat_id, {"text": HINT, "parse_mode": "Markdown"})
        return

    platform = detect_platform(m.group(0))
    if platform == "terabox":
        # PRIMARY FLOW: the bot itself delivers the video into the chat
        # (ad step first for free users). Free limit: 3 / rolling 24h.
        quota = userstore.check_quota(uid, sender.get("username", ""),
                                      sender.get("first_name", ""))
        if not quota["allowed"]:
            send_reply(chat_id, paywall_reply())
            return
        api_call("sendChatAction", chat_id=chat_id, action="typing")
        try:
            share = resolve_share(m.group(0))
            files = list_files(share)
        except TeraboxError as e:
            send_reply(chat_id, {"text": f"❌ {e}"})
            return
        videos = [f for f in files if not f["is_dir"]] or files
        if not videos:
            send_reply(chat_id, {"text": "❌ Is link me koi file nahi mili."})
            return
        delivered = deliver_video(chat_id, user, quota, share, videos[0],
                                  m.group(0), with_ad_step=True)
        if delivered and len(videos) > 1:
            send_reply(chat_id, {
                "text": (f"ℹ️ Is link me kul {len(videos)} files hain — "
                         "pehli file bhej di hai. Baaki files ke liye "
                         "Mini App ya website use karo."),
                "parse_mode": "Markdown"})
        return

    api_call("sendChatAction", chat_id=chat_id, action="typing")
    send_reply(chat_id, build_reply(text))


def _profile_steps():
    """The Bot API calls that make up the public profile, in order."""
    return [
        ("setMyName", lambda: api_call("setMyName", name=BOT_NAME)),
        ("setMyShortDescription", lambda: api_call(
            "setMyShortDescription", short_description=BOT_SHORT_DESCRIPTION)),
        ("setMyDescription", lambda: api_call(
            "setMyDescription", description=BOT_DESCRIPTION)),
        ("setMyCommands", lambda: api_call(
            "setMyCommands", commands=BOT_COMMANDS)),
    ]


def apply_profile():
    """Apply the bot's public profile (name, short + full description,
    command list). Idempotent — safe to run on every startup / --setup.
    A profile photo is NOT part of this: the Bot API cannot set one."""
    for label, fn in _profile_steps():
        fn()
        print(f"profile: {label} OK")


def setup():
    me = api_call("getMe")
    print(f"getMe OK: @{me.get('username')} ({me.get('first_name')}) id={me.get('id')}")
    apply_profile()
    print("setMyCommands OK: start, plans, status, help")
    if MINIAPP_URL.startswith("https://"):
        api_call("setChatMenuButton", menu_button={
            "type": "web_app", "text": "📲 Open App",
            "web_app": {"url": MINIAPP_URL}})
        print(f"setChatMenuButton OK -> {MINIAPP_URL}")
    else:
        print("setChatMenuButton SKIPPED: MINIAPP_URL env not set to an https URL "
              "(set it after the website is deployed, then re-run --setup).")


def auto_setup():
    """Best-effort setup on normal startup: apply the public profile
    (name, descriptions, commands) and, when MINIAPP_URL is set, the
    chat menu button. Every step is wrapped so a failure is only
    logged — it never stops the bot."""
    for label, fn in _profile_steps():
        try:
            fn()
            print(f"auto-setup: {label} OK")
        except Exception as e:
            print(f"auto-setup: {label} failed (continuing): {e}")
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
            params = {"timeout": 50,
                      "allowed_updates": ["message", "callback_query"]}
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
