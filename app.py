#!/usr/bin/env python3
"""GrabKaro — Terabox + DiskWala link tool (free, no accounts, no paid APIs).

Terabox : anonymous public share-API resolution -> real HLS Play + Download.
DiskWala: real metadata via DiskWala's public API; downloads for DiskWala
          files are provided inside the DiskWala app itself.

Run:  PORT=5000 ./venv/bin/python app.py
"""
import base64
import json
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
from urllib.parse import parse_qs

import requests
from flask import Flask, Response, jsonify, render_template_string, request, send_file, stream_with_context

from ads import AD_SNIPPETS, DIRECT_LINK_URL
from diskwala_resolver import DiskwalaError, resolve_diskwala
from terabox_resolver import (UA, TeraboxError, list_files, resolve_share)
import userstore

BOT_URL = "https://t.me/Grabmyvideobot"

app = Flask(__name__)

CACHE = {}          # token -> {"share": ShareSession, "files": [...], "segments": {}, "created": ts}
CACHE_TTL = 900     # 15 minutes (Terabox sign material expires)

TERABOX_HOSTS = (
    "terabox.com", "terabox.app", "teraboxapp.com", "1024terabox.com",
    "1024tera.com", "terabox.fun", "freeterabox.com", "mirrobox.com",
    "nephobox.com", "4funbox.com", "4funbox.co", "momerybox.com",
    "tibibox.com", "terasharelink.com", "terafileshare.com", "terasharefile.com",
    "teraboxlink.com", "teraboxurl.com", "teraboxshare.com", "dubox.com",
)

QUALITY_TIERS = {"480": "M3U8_AUTO_480", "720": "M3U8_AUTO_720", "1080": "M3U8_AUTO_1080"}


def human_size(n: int) -> str:
    f = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if f < 1024 or unit == "TB":
            return f"{f:.1f} {unit}" if unit != "B" else f"{int(f)} B"
        f /= 1024
    return f"{f:.1f} TB"


def ad_html(key: str, label: str) -> str:
    """Return the real Adsterra snippet for a slot, or a labelled placeholder."""
    snippet = (AD_SNIPPETS.get(key) or "").strip()
    if snippet:
        return f'<div class="ad-live">{snippet}</div>'
    return f'<div class="ad-slot">AD SLOT — {label}</div>'


def render_page(miniapp: bool = False) -> str:
    html = PAGE
    if miniapp:
        html = html.replace("%%AD_TOP%%", ad_html("miniapp_top", "MINI APP TOP"))
        html = html.replace("%%AD_BELOW%%", ad_html("miniapp_below", "MINI APP BELOW"))
        html = html.replace("%%AD_GATE1%%", "").replace("%%AD_GATE2%%", "").replace("%%AD_GATE3%%", "")
        # Mini App pre-roll gate: 3 steps reusing the existing miniapp slots
        # (miniapp_top -> miniapp_below -> miniapp_top). No new ads.py keys.
        html = html.replace("%%AD_MGATE1%%", ad_html("miniapp_top", "MINI APP AD 1 OF 3"))
        html = html.replace("%%AD_MGATE2%%", ad_html("miniapp_below", "MINI APP AD 2 OF 3"))
        html = html.replace("%%AD_MGATE3%%", ad_html("miniapp_top", "MINI APP AD 3 OF 3"))
        html = html.replace("%%AD_BLOG1%%", "").replace("%%AD_BLOG2%%", "")
        html = html.replace("%%VIDEO_AD%%", "")
        html = html.replace("%%SOCIALBAR%%", "")
        html = html.replace("%%EXTRA_HEAD%%",
                            '<script src="https://telegram.org/js/telegram-web-app.js"></script>'
                            '<style>.bot-cta{display:none!important}</style>')
        html = html.replace("%%EXTRA_SCRIPT%%",
                            "<script>window.__MINIAPP__=true;"
                            "if(window.Telegram&&Telegram.WebApp){Telegram.WebApp.ready();Telegram.WebApp.expand();}"
                            "</script>")
    else:
        html = html.replace("%%AD_TOP%%", ad_html("site_top", "TOP BANNER"))
        html = html.replace("%%AD_BELOW%%", ad_html("site_below", "BELOW TOOL"))
        html = html.replace("%%AD_GATE1%%", ad_html("gate_1", "PROCESSING 1"))
        html = html.replace("%%AD_GATE2%%", ad_html("gate_2", "PROCESSING 2"))
        html = html.replace("%%AD_GATE3%%", ad_html("gate_3", "PROCESSING 3"))
        html = html.replace("%%AD_MGATE1%%", "").replace("%%AD_MGATE2%%", "").replace("%%AD_MGATE3%%", "")
        html = html.replace("%%AD_BLOG1%%", ad_html("blog_mid_1", "BLOG AD 1"))
        html = html.replace("%%AD_BLOG2%%", ad_html("blog_mid_2", "BLOG AD 2"))
        html = html.replace("%%VIDEO_AD%%", AD_SNIPPETS.get("site_video", ""))
        html = html.replace("%%SOCIALBAR%%", AD_SNIPPETS.get("site_socialbar", ""))
        html = html.replace("%%EXTRA_HEAD%%", AD_SNIPPETS.get("site_popunder", ""))
        html = html.replace("%%EXTRA_SCRIPT%%",
                            "<script>window.__MINIAPP__=false;"
                            f"window.__DIRECT_LINK__='{DIRECT_LINK_URL}';</script>")
    return html


def detect_platform(url: str) -> str:
    u = url.lower()
    if "diskwala.com" in u:
        return "diskwala"
    if any(h in u for h in TERABOX_HOSTS) or "/s/1" in u:
        return "terabox"
    return "unknown"


# --------------------------------------------------------------------------
# Telegram identity (Mini App) + free-limit / premium paywall.
# The website (/) has no Telegram identity and stays unlimited, as before.
def parse_telegram_user(init_data: str):
    """Extract the user object from Telegram WebApp initData.

    Defensive parsing only (full HMAC signature validation is optional
    for v1): any malformed input simply yields None = anonymous.
    """
    if not init_data:
        return None
    try:
        fields = parse_qs(init_data, strict_parsing=False)
        raw = (fields.get("user") or [""])[0]
        if not raw:
            return None
        u = json.loads(raw)
        tid = int(u["id"])
        return {"id": tid,
                "username": u.get("username", "") or "",
                "first_name": u.get("first_name", "") or ""}
    except Exception:
        return None


def paywall_payload(quota: dict) -> dict:
    plans = []
    for key in ("pack15", "pack30"):
        p = userstore.PLANS[key]
        plans.append({"key": key, "price": p["price"], "days": p["days"],
                      "label": p["label"], "upi_link": userstore.upi_link(key),
                      "bot_link": f"{BOT_URL}?start={key}"})
    return {"platform": "paywall", "quota": quota,
            "upi_id": userstore.UPI_ID, "plans": plans,
            "free_limit": userstore.FREE_LIMIT}


def assemble_mp4(share, file_info, quality="480"):
    """Fetch one file's HLS segments and remux them to an MP4 on disk.

    Returns (tmpdir, mp4_path, filename, size); the caller owns tmpdir
    and must delete it. Used by the /download route and by the bot —
    Mini App downloads are delivered through the bot chat because
    Telegram's in-app webview blocks browser (Content-Disposition)
    downloads, while inline HLS playback works fine there.
    """
    ent = {"share": share, "segments": {}}
    segs = get_segments(ent, file_info["fs_id"], quality)
    name = re.sub(r'[\\/:*?"<>|]', "_", file_info["name"])
    if not name.lower().endswith(".mp4"):
        name = os.path.splitext(name)[0] + ".mp4"
    tmpdir = tempfile.mkdtemp(prefix="grabkaro_")
    ts_path = os.path.join(tmpdir, "in.ts")
    mp4_path = os.path.join(tmpdir, "out.mp4")
    try:
        with open(ts_path, "wb") as fh:
            for seg in segs:
                r = share.session.get(seg["url"], headers={"User-Agent": UA},
                                      stream=True, timeout=60)
                try:
                    for chunk in r.iter_content(1 << 16):
                        fh.write(chunk)
                finally:
                    r.close()
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", ts_path,
                        "-c", "copy", "-movflags", "+faststart",
                        mp4_path], check=True, timeout=1200)
    except Exception:
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise
    return tmpdir, mp4_path, name, os.path.getsize(mp4_path)


def _cache_get(token: str):
    ent = CACHE.get(token)
    if not ent or time.time() - ent["created"] > CACHE_TTL:
        CACHE.pop(token, None)
        return None
    return ent


def get_segments(ent, fs_id: int, quality: str = "480"):
    key = (fs_id, quality)
    if key in ent["segments"]:
        return ent["segments"][key]
    share = ent["share"]
    order = [QUALITY_TIERS.get(quality, "M3U8_AUTO_480"),
             "M3U8_AUTO_1080", "M3U8_AUTO_720", "M3U8_AUTO_480"]
    seen, last_err = set(), None
    for tier in order:
        if tier in seen:
            continue
        seen.add(tier)
        try:
            segs = share.discover_segments(fs_id, tier)
            ent["segments"][key] = segs
            return segs
        except TeraboxError as e:
            last_err = e
    raise last_err or TeraboxError("No stream found for this file.")


# --------------------------------------------------------------------------
@app.get("/health")
def health():
    return jsonify({"ok": True})


@app.get("/upi_qr.png")
def upi_qr():
    """The owner's UPI QR image, shown on the Mini App paywall."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "static_upi_qr.png")
    if not os.path.exists(path):
        return Response("QR not configured.", status=404)
    return send_file(path, mimetype="image/png")


@app.post("/api/resolve")
def api_resolve():
    body = request.get_json(silent=True) or {}
    url = body.get("url", "").strip()
    if not url:
        return jsonify({"error": "Please paste a link first."}), 400
    platform = detect_platform(url)
    # Telegram identity exists only inside the Mini App (initData). The
    # website sends none -> tg_user is None -> unlimited, exactly as before.
    tg_user = parse_telegram_user(body.get("init_data", ""))
    quota = None
    if tg_user and platform == "terabox":
        quota = userstore.check_quota(tg_user["id"], tg_user["username"],
                                      tg_user["first_name"])
        if not quota["allowed"]:
            return jsonify(paywall_payload(quota))
    try:
        if platform == "diskwala":
            return jsonify(resolve_diskwala(url))
        if platform == "terabox":
            share = resolve_share(url)
            files = list_files(share)
            token = secrets.token_urlsafe(9)
            CACHE[token] = {"share": share, "files": files,
                            "segments": {}, "created": time.time(),
                            "tg_user_id": tg_user["id"] if tg_user else None,
                            "counted": False}
            out_files = []
            for f in files:
                item = dict(f)
                item["size_h"] = human_size(f["size"])
                if not f["is_dir"]:
                    item["play_url"] = f"/stream/{token}/{f['fs_id']}.m3u8"
                    item["download_url"] = f"/download/{token}/{f['fs_id']}"
                    if tg_user:
                        # Telegram's webview blocks browser downloads, so
                        # the Mini App's Download button deep-links to the
                        # bot, which delivers the file into the chat.
                        payload = f"dl_{share.surl}_{f['fs_id']}"
                        if len(payload) <= 64:
                            item["bot_download_link"] = f"{BOT_URL}?start={payload}"
                out_files.append(item)
            out = {"platform": "terabox", "token": token, "files": out_files}
            if quota is not None:
                out["quota"] = quota
            return jsonify(out)
    except (TeraboxError, DiskwalaError) as e:
        return jsonify({"error": str(e)}), 422
    except Exception as e:  # keep the API honest but robust
        return jsonify({"error": f"Resolve failed: {e}"}), 500
    return jsonify({"error": "We could not understand that link. Please send a public Terabox or DiskWala share link."}), 400


@app.post("/api/miniapp/consume")
def api_miniapp_consume():
    """Mini App calls this when results unlock (post ad-gate). It only
    CHECKS the quota: the actual file delivery — and with it the download
    counting — happens in the bot chat (Telegram's webview blocks browser
    downloads, so the Mini App Download button deep-links to the bot).
    Blocked users get the paywall payload here."""
    body = request.get_json(silent=True) or {}
    ent = _cache_get(body.get("token", ""))
    if not ent:
        return jsonify({"error": "Link expired, please resolve again."}), 410
    tid = ent.get("tg_user_id")
    if not tid:
        return jsonify({"ok": True, "quota": None})
    quota = userstore.check_quota(tid)
    if not quota["allowed"]:
        return jsonify(paywall_payload(quota)), 402
    return jsonify({"ok": True, "quota": quota})


@app.get("/stream/<token>/<int:fs_id>.m3u8")
def stream_playlist(token, fs_id):
    ent = _cache_get(token)
    if not ent:
        return Response("Link expired, please resolve again.", status=410)
    quality = request.args.get("q", "480")
    try:
        segs = get_segments(ent, fs_id, quality)
    except TeraboxError as e:
        return Response(str(e), status=422)
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:15",
             "#EXT-X-MEDIA-SEQUENCE:0"]
    for seg in segs:
        lines.append(f"#EXTINF:{seg.get('duration', 10.0):.3f},")
        lines.append(f"/seg/{token}/{fs_id}/{seg['index']}")
    lines.append("#EXT-X-ENDLIST")
    return Response("\n".join(lines) + "\n", mimetype="application/vnd.apple.mpegurl")


@app.get("/seg/<token>/<int:fs_id>/<int:idx>")
def seg_proxy(token, fs_id, idx):
    ent = _cache_get(token)
    if not ent:
        return Response("expired", status=410)
    seg = None
    for (fid, _q), segs in ent["segments"].items():
        if fid == fs_id:
            seg = next((s for s in segs if s["index"] == idx), None)
            if seg:
                break
    if not seg:
        return Response("segment not found", status=404)
    share = ent["share"]

    def gen():
        r = share.session.get(seg["url"], headers={"User-Agent": UA},
                              stream=True, timeout=60)
        try:
            for chunk in r.iter_content(1 << 16):
                yield chunk
        finally:
            r.close()

    return Response(stream_with_context(gen()), mimetype="video/MP2T",
                    headers={"Content-Length": str(seg["size"]),
                             "Cache-Control": "public, max-age=3600"})


@app.get("/download/<token>/<int:fs_id>")
def download(token, fs_id):
    ent = _cache_get(token)
    if not ent:
        return Response("Link expired, please resolve again.", status=410)
    # Free-limit backstop for Mini App users: if the post-gate consume
    # step did not count this delivery, enforce + count it right here,
    # at the moment the download actually starts.
    tid = ent.get("tg_user_id")
    if tid and not ent.get("counted"):
        quota = userstore.check_quota(tid)
        if not quota["allowed"]:
            return Response(
                "Free download limit reached (3 per 24 hours). "
                "Please take a Premium pack in the app or the bot "
                "@Grabmyvideobot (/plans) for unlimited downloads.",
                status=402)
        if not quota["premium"]:
            userstore.record_download(tid)
        ent["counted"] = True
    file_info = next((f for f in ent["files"] if f["fs_id"] == fs_id), None)
    if not file_info:
        return Response("file not found", status=404)
    quality = request.args.get("q", "480")
    try:
        segs = get_segments(ent, fs_id, quality)
    except TeraboxError as e:
        return Response(str(e), status=422)
    share = ent["share"]
    name = re.sub(r'[\\/:*?"<>|]', "_", file_info["name"])
    if not name.lower().endswith(".mp4"):
        name = os.path.splitext(name)[0] + ".mp4"

    import tempfile
    tmpdir = tempfile.mkdtemp(prefix="grabkaro_")
    ts_path = os.path.join(tmpdir, "in.ts")
    mp4_path = os.path.join(tmpdir, "out.mp4")
    try:
        # Assemble the full MPEG-TS from the HLS segments (proven path),
        # then remux to MP4 with ffmpeg (stream copy, no re-encode).
        with open(ts_path, "wb") as fh:
            for seg in segs:
                r = share.session.get(seg["url"], headers={"User-Agent": UA},
                                      stream=True, timeout=60)
                try:
                    for chunk in r.iter_content(1 << 16):
                        fh.write(chunk)
                finally:
                    r.close()
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", ts_path,
                        "-c", "copy", "-movflags", "+faststart",
                        mp4_path], check=True, timeout=1200)
    except (requests.RequestException, subprocess.SubprocessError, OSError) as e:
        return Response(f"Download assembly failed: {e}", status=502)

    def gen():
        try:
            with open(mp4_path, "rb") as fh:
                while True:
                    chunk = fh.read(1 << 16)
                    if not chunk:
                        break
                    yield chunk
        finally:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)

    size = os.path.getsize(mp4_path)
    return Response(stream_with_context(gen()), mimetype="video/mp4",
                    headers={"Content-Disposition": f'attachment; filename="{name}"',
                             "Content-Length": str(size)})


# --------------------------------------------------------------------------
PAGE = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Terabox Downloader Online — Diskwala Video Downloader | GrabKaro</title>
<meta name="description" content="Free Terabox Downloader Online: paste a Terabox link, play online and download the video — no app, no login. Diskwala Video Downloader: check Diskwala file details instantly.">
%%EXTRA_HEAD%%
<style>
  * { box-sizing: border-box; }
  body { margin:0; font-family: system-ui, -apple-system, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
         background:#f3f5f9; color:#1e293b; }
  .hero { background: linear-gradient(135deg, #2563eb 0%, #0ea5a4 100%); color:#fff;
          padding: 26px 16px 30px; text-align:center;
          border-radius: 0 0 26px 26px; box-shadow: 0 6px 24px rgba(37,99,235,.28); }
  .hero .brand { font-weight: 800; font-size: 30px; letter-spacing:.3px; }
  .hero .tagline { color:#dbeafe; font-size: 14.5px; margin-top: 6px; line-height:1.5; }
  .hero .pills { margin-top: 12px; }
  .hero .pill { display:inline-block; background: rgba(255,255,255,.18); border:1px solid rgba(255,255,255,.35);
                color:#fff; font-size:12px; font-weight:600; padding: 4px 11px; border-radius: 99px; margin: 2px; }
  .wrap { max-width: 980px; margin: 0 auto; padding: 20px 18px 8px; }
  .tool-col { max-width: 680px; margin: 0 auto; }
  h1 { font-size: 23px; margin: 4px 0 6px; color:#0f172a; line-height:1.3; }
  h2 { font-size: 19px; margin: 22px 0 6px; color:#0f172a; }
  p { color:#475569; line-height:1.6; font-size:14.5px; }
  .ad-slot { border: 2px dashed #c3cede; border-radius: 12px; color:#94a3b8;
             text-align:center; padding: 22px 8px; margin: 14px 0; font-size: 12px;
             letter-spacing: 2px; background:#eef1f6; }
  .ad-live { margin: 14px 0; text-align:center; }
  .tool { background:#ffffff; border:1px solid #e2e8f0;
          border-radius: 16px; padding: 18px 16px; margin-top: 14px;
          box-shadow: 0 8px 28px rgba(15,23,42,.08); }
  .tool label { display:block; font-weight:700; font-size:14px; color:#0f172a; margin-bottom:8px; }
  input[type=text] { width:100%; padding: 13px 14px; border-radius: 11px; border:1.5px solid #cbd5e1;
                     background:#f8fafc; color:#0f172a; font-size:15px; outline:none; }
  input[type=text]:focus { border-color:#2563eb; background:#fff; box-shadow: 0 0 0 3px rgba(37,99,235,.15); }
  button.go { width:100%; margin-top:11px; padding: 14px; border:0; border-radius:11px;
              background: linear-gradient(135deg, #f59e0b, #f97316); color:#fff; font-size:16.5px;
              font-weight:800; cursor:pointer; box-shadow: 0 5px 16px rgba(249,115,22,.35); }
  button.go:disabled { opacity:.55; box-shadow:none; }
  .card { background:#ffffff; border:1px solid #e2e8f0; border-radius:14px;
          padding:12px; margin-top:12px; box-shadow: 0 4px 16px rgba(15,23,42,.06); }
  .card img.thumb { width:100%; border-radius:9px; display:block; }
  .fname { font-weight:700; word-break:break-word; margin:8px 0 2px; color:#0f172a; }
  .fmeta { color:#64748b; font-size:13px; margin-bottom:10px; }
  .row { display:flex; gap:10px; }
  .row a, .row button { flex:1; text-align:center; padding:11px; border-radius:10px;
                        font-weight:700; text-decoration:none; border:0; cursor:pointer; font-size:15px; }
  .play { background:#22c55e; color:#ffffff; box-shadow: 0 4px 12px rgba(34,197,94,.3); }
  .dl { background:#2563eb; color:#ffffff; box-shadow: 0 4px 12px rgba(37,99,235,.3); }
  .open { background:#0ea5a4; color:#ffffff; }
  video { width:100%; border-radius:10px; margin-top:10px; background:#000; display:none; }
  .note { background:#eff6ff; border:1px solid #bfdbfe; color:#1e40af; border-radius:10px;
          padding:10px 12px; font-size:13.5px; margin-top:10px; line-height:1.5; }
  .err { background:#fef2f2; border:1px solid #fecaca; color:#b91c1c; border-radius:10px;
         padding:10px 12px; margin-top:12px; font-size:14px; display:none; }
  .spin { display:none; text-align:center; color:#2563eb; font-weight:600; margin-top:12px; font-size:14px; }
  .bot-cta { display:block; text-align:center; background:#229ed9; color:#fff; font-weight:800;
             padding:14px; border-radius:13px; text-decoration:none; margin:14px 0 4px;
             font-size:16.5px; box-shadow:0 5px 18px rgba(34,158,217,.35); }
  .bot-cta small { display:block; font-weight:500; font-size:12.5px; opacity:.92; margin-top:2px; }
  /* --- ad-gate processing screen (website only) --- */
  #gate { display:none; background:#ffffff; border:1px solid #e2e8f0; border-radius:14px;
          padding:18px 16px; margin-top:12px; text-align:center; }
  #gate h3 { margin:4px 0 10px; font-size:18px; color:#0f172a; }
  .pbar { height:12px; background:#e2e8f0; border-radius:99px; overflow:hidden; }
  .pbar > div { height:100%; width:0%; background:linear-gradient(90deg,#f59e0b,#f97316);
                border-radius:99px; transition:width .25s linear; }
  #gateCount { font-size:32px; font-weight:800; color:#2563eb; margin:8px 0 2px; }
  .gate-sub { color:#64748b; font-size:13px; }
  .warn { color:#dc2626; font-weight:700; font-size:14px; margin:10px 0; }
  #continueBtn { width:100%; padding:14px; border:0; border-radius:11px; font-size:16px;
                 font-weight:800; background:#e2e8f0; color:#94a3b8; cursor:not-allowed; margin-top:6px; }
  #continueBtn.ready { background:#22c55e; color:#fff; cursor:pointer; box-shadow: 0 5px 16px rgba(34,197,94,.35); }
  #botBig { display:none; margin-top:14px; }
  /* --- mini app pre-roll ad-gate (3 short ads, then results unlock) --- */
  #mgate { display:none; background:#ffffff; border:1px solid #e2e8f0; border-radius:14px;
           padding:18px 16px; margin-top:12px; text-align:center; }
  #mgate h3 { margin:4px 0 6px; font-size:18px; color:#0f172a; }
  #mgateStatus { font-size:19px; font-weight:800; color:#2563eb; margin:10px 0 8px; }
  /* --- bottom popup (completion moment) --- */
  #botPopup { position:fixed; left:0; right:0; bottom:0; z-index:50; transform:translateY(110%);
              transition:transform .45s ease; background:#ffffff; border-top:3px solid #229ed9;
              border-radius:18px 18px 0 0; padding:18px 16px 22px; text-align:center;
              box-shadow:0 -8px 30px rgba(15,23,42,.18); max-width:680px; margin:0 auto; }
  #botPopup.show { transform:translateY(0); }
  #botPopup .handle { font-size:21px; font-weight:800; color:#0f172a; }
  #botPopup p { margin:6px 0 12px; }
  #botPopup a.open-bot { display:block; background:#229ed9; color:#fff; font-weight:800;
              padding:13px; border-radius:11px; text-decoration:none; font-size:16px; }
  #botPopup .close-x { position:absolute; top:8px; right:14px; background:none; border:0;
              color:#94a3b8; font-size:20px; cursor:pointer; }
  /* --- blog article (below the tool) --- */
  .article { background:#ffffff; border:1px solid #e2e8f0; border-radius:16px;
             padding: 6px 20px 14px; margin-top: 18px; box-shadow: 0 4px 18px rgba(15,23,42,.05); }
  .article h2 { margin: 26px 0 8px; padding-top: 20px; border-top: 1px solid #e2e8f0;
                font-size: 19.5px; color:#0f172a; line-height:1.35; }
  .article h2:first-child { border-top: 0; padding-top: 8px; margin-top: 14px; }
  .article h3 { font-size: 16px; margin: 18px 0 6px; color:#2563eb; }
  .article p { margin: 8px 0; }
  .article ul, .article ol { color:#475569; line-height:1.65; font-size:14.5px;
                             padding-left: 22px; margin: 8px 0; }
  .article li { margin: 5px 0; }
  .article b, .article strong { color:#0f172a; }
  .article table { width:100%; border-collapse: collapse; margin: 12px 0; font-size: 13.5px; }
  .article th, .article td { border:1px solid #e2e8f0; padding: 8px 10px; text-align:left;
                             color:#475569; line-height:1.45; }
  .article th { background:#eff6ff; color:#0f172a; }
  .article tr:nth-child(even) td { background:#f8fafc; }
  .article .faq-q { font-weight:700; color:#0f172a; margin: 15px 0 4px; font-size:14.5px; }
  .article .step { display:flex; gap:12px; background:#f8fafc; border:1px solid #e2e8f0;
                   border-radius:12px; padding:12px 14px; margin:10px 0; }
  .article .step .num { flex:0 0 auto; width:30px; height:30px; border-radius:50%;
                        background: linear-gradient(135deg, #2563eb, #0ea5a4); color:#fff;
                        font-weight:800; font-size:15px; display:flex; align-items:center; justify-content:center; }
  .article .step p { margin: 3px 0; }
  /* --- quick facts box + guide teaser cards --- */
  .article .facts { background:#eff6ff; border:1px solid #bfdbfe; border-radius:12px;
                    padding: 14px 16px; margin: 16px 0; }
  .article .facts h3 { margin: 0 0 8px; color:#1e40af; font-size:15px; }
  .article .facts table { margin: 0; font-size: 13.5px; }
  .article .facts th, .article .facts td { border: 0; border-bottom: 1px solid #dbeafe;
                    padding: 6px 8px; background: transparent !important; }
  .article .facts tr:last-child th, .article .facts tr:last-child td { border-bottom: 0; }
  .article .facts th { width: 34%; color:#1e40af; }
  .guide-cards { display:grid; grid-template-columns: 1fr; gap: 12px; margin: 14px 0 6px; }
  .guide-card { display:block; background:#f8fafc; border:1px solid #e2e8f0; border-radius:12px;
                padding: 14px 16px; text-decoration:none; }
  .guide-card:hover { border-color:#2563eb; background:#eff6ff; }
  .guide-card .g-title { font-weight:800; color:#0f172a; font-size:15px; line-height:1.4; }
  .guide-card .g-sum { color:#64748b; font-size:13.5px; margin-top: 4px; line-height:1.5; }
  .guide-card .g-go { color:#2563eb; font-weight:700; font-size:13px; margin-top: 6px; }
  @media (min-width: 760px) {
    .article { padding: 10px 36px 20px; }
    .article p, .article ul, .article ol { font-size: 15.5px; }
    .article h2 { font-size: 22px; }
    h1 { font-size: 27px; }
    .guide-cards { grid-template-columns: 1fr 1fr; }
    .hero .brand { font-size: 36px; }
  }
  footer { color:#94a3b8; font-size:12px; text-align:center; padding: 20px 0 10px; line-height:1.6; }
</style>
</head>
<body>
<header class="hero">
  <div class="brand">⬇️ GrabKaro</div>
  <div class="tagline">Free Terabox &amp; DiskWala Link Tool — Play Online or Download in Seconds</div>
  <div class="pills"><span class="pill">Free: 3 Downloads Every 24 Hours</span><span class="pill">No Login</span><span class="pill">No App Needed</span></div>
</header>
<div class="wrap">

  %%AD_TOP%%

  <div class="tool-col">
  <h1>Terabox Downloader Online</h1>
  <p>Paste a Terabox or DiskWala link below to <b>play the video online</b> or
     <b>download</b> it straight to your device. No app to install, no account to
     create — it works right in your browser, with free downloads every day
     (3 downloads per 24 hours) and Premium unlimited plans available.</p>

  <a class="bot-cta" href="https://t.me/Grabmyvideobot" target="_blank" rel="noopener">🚀 Get It Faster on Our Telegram Bot
    <small>@Grabmyvideobot — send a link, get your file right away</small></a>

  <div class="tool">
    <label for="link">Paste your link here</label>
    <input type="text" id="link" placeholder="Paste Terabox / DiskWala link here…" autocomplete="off">
    <button class="go" id="go">▶ Get Video</button>
    <div class="spin" id="spin">⏳ Finding your file… this can take 10–30 seconds.</div>
    <div class="err" id="err"></div>

    <div id="gate">
      <h3>⏳ Processing your link…</h3>
      <div class="pbar"><div id="pfill"></div></div>
      <div id="gateCount">20</div>
      <div class="gate-sub">seconds — your download is being prepared</div>
      <div class="warn">⚠️ If you close this page, you will lose your reward.</div>
      %%AD_GATE1%%
      %%AD_GATE2%%
      %%AD_GATE3%%
      <button id="continueBtn" disabled>🔒 Please wait…</button>
    </div>

    <div id="mgate">
      <h3>🎬 Your video is ready!</h3>
      <div id="mgateStatus">Ad 1 of 3 — your video plays in 8s</div>
      <div class="pbar"><div id="mpfill"></div></div>
      <div class="warn">⚠️ If you close this page, you will lose your reward.</div>
      <div class="mgate-step" id="mgateStep1">%%AD_MGATE1%%</div>
      <div class="mgate-step" id="mgateStep2" style="display:none">%%AD_MGATE2%%</div>
      <div class="mgate-step" id="mgateStep3" style="display:none">%%AD_MGATE3%%</div>
      <div class="gate-sub">Please wait — your video unlocks after the ads.</div>
    </div>

    <div id="results"></div>

    <div id="botBig">
      <a class="bot-cta" href="https://t.me/Grabmyvideobot" target="_blank" rel="noopener">✅ Continue to Telegram Bot
        <small>Download on Telegram — send the link to @Grabmyvideobot and get the file directly</small></a>
    </div>
  </div>
  </div>

  %%AD_BELOW%%

  <div class="article">

  <h2>Terabox Downloader Online — The Easiest Way to Download Videos from a Terabox Link</h2>
  <p>Millions of people share videos on Terabox every day — movies, web series, courses,
     study material and personal recordings. But when someone sends you a Terabox link,
     opening it usually means installing the Terabox app, creating an account and signing
     in before you can watch anything. <b>GrabKaro Terabox Downloader Online</b> removes all
     of that: paste the link, and you can <b>play the video online</b> or <b>download</b> it
     directly in your browser. No app, no login, no fuss.</p>
  <p>If you only need your video, the tool above is all you need. The guide below explains
     how this downloader works, the exact steps to download a Terabox video, how DiskWala
     links are handled, and answers to the questions people ask most often.</p>

  <h2>What Is a Terabox Downloader?</h2>
  <p>A <b>Terabox Downloader</b> is an online tool that takes any public Terabox share link
     and opens the files inside it right in your browser — with the file name, size and
     thumbnail shown for each file. You do not need to visit the Terabox website or open
     the Terabox app. GrabKaro works in the browser on mobile,
     tablet and desktop.</p>
  <p>Terabox itself is a cloud storage service where people store and share large files.
     When someone sends you a Terabox link, it points to a public share page. GrabKaro
     reads that same public link and gives you a direct path to the video — public share
     links are meant to be viewable without an account, so no sign-in is ever required.</p>

  <div class="facts">
    <h3>⚡ Quick Facts</h3>
    <table>
      <tr><th>Platforms</th><td>Terabox (play + download) and DiskWala (file details)</td></tr>
      <tr><th>Cost</th><td>Free: 3 downloads every 24 hours — Premium unlimited plans available (₹21 for 15 days, ₹39 for 30 days)</td></tr>
      <tr><th>Login</th><td>Not needed — works with public share links only</td></tr>
      <tr><th>Devices</th><td>Android, iPhone, Windows and Mac — any modern browser</td></tr>
      <tr><th>Video quality</th><td>480p by default for speed; 720p and 1080p available when the video offers them</td></tr>
      <tr><th>File storage</th><td>None — files travel directly from the original host to your device</td></tr>
    </table>
  </div>

  %%AD_BLOG1%%

  <h2>Features of the GrabKaro Terabox Downloader</h2>
  <ul>
    <li><b>Free Every Day</b> — 3 free downloads every 24 hours, plus Premium unlimited plans (₹21 for 15 days, ₹39 for 30 days) if you need more.</li>
    <li><b>No Login</b> — no Terabox account and no sign-up. Paste the link and you are done.</li>
    <li><b>No App Needed</b> — everything happens in your browser, nothing to install.</li>
    <li><b>Play Online + Download</b> — watch the video in the browser first, then save it if you want it.</li>
    <li><b>Fast Processing</b> — file details usually appear within a few seconds.</li>
    <li><b>Folder Support</b> — if the link points to a whole folder, every file is shown on its own card.</li>
    <li><b>Real File Details</b> — the correct file name, size and thumbnail for every file.</li>
    <li><b>Works on Every Device</b> — Android, iPhone, Windows and Mac, in any modern browser.</li>
    <li><b>Telegram Bot Option</b> — for an even faster route, send the link to @Grabmyvideobot and receive the file there.</li>
  </ul>

  <h2>Why Use an Online Terabox Downloader Instead of the App?</h2>
  <p>The Terabox app is fine if you use Terabox every day. But most people only receive a
     Terabox link once in a while — a movie from a friend, a class recording, a file from a
     Telegram channel — and for a one-off download, installing an app is a lot of friction.
     An <b>online Terabox downloader</b> like GrabKaro is built exactly for that moment:</p>
  <ul>
    <li><b>No installation, no phone storage used</b> — the app takes up space and keeps
        running in the background; this tool lives in your browser tab and is gone when
        you close it.</li>
    <li><b>No account, no sign-in wall</b> — the app asks you to register before it shows
        you the file. A public share link needs no account, and neither does GrabKaro.</li>
    <li><b>No app permissions</b> — nothing here asks for access to your photos, contacts
        or notifications. You paste one link; that is the only thing the tool ever sees.</li>
    <li><b>Works where the app cannot</b> — on a friend's phone, a work laptop, an iPhone,
        or any device where you cannot (or do not want to) install another app.</li>
    <li><b>See before you save</b> — play the video online first and download only if it
        is the file you actually wanted, instead of saving a large file blind.</li>
  </ul>
  <p>In short: if Terabox is your daily cloud drive, the app makes sense. If someone just
     sent you a link and you want the video, the online downloader is the shorter path.</p>

  <h2 id="how-to">How to Download a Terabox Video — Step by Step</h2>
  <div class="step"><div class="num">1</div><p><b>Copy the share link</b> from the Terabox app, WhatsApp, Telegram or wherever you received it. It looks like terabox.com/s/… or 1024terabox.com/s/…</p></div>
  <div class="step"><div class="num">2</div><p><b>Paste the link</b> into the box at the top of this page.</p></div>
  <div class="step"><div class="num">3</div><p>Tap <b>Get Video</b>. A short processing screen appears while the tool fetches the file details from Terabox.</p></div>
  <div class="step"><div class="num">4</div><p>Your file card appears with its name, size and thumbnail. Tap <b>Play</b> to watch it online, or <b>Download</b> to save it to your device.</p></div>
  <div class="step"><div class="num">5</div><p>For a folder link, every file gets its own Play and Download buttons — pick only the files you need.</p></div>
  <p>That is all there is to it. The whole process normally takes under a minute. Download
     speed depends on your internet connection, so a Wi-Fi connection works best for
     large files.</p>

  <h2 id="devices">How to Download Terabox Files on Android, iPhone and PC</h2>
  <p>The steps are the same everywhere — copy the link, paste it here, tap Get Video — but
     where the file lands and how you open it differs a little by device:</p>
  <h3>On Android</h3>
  <ol>
    <li>Open the Terabox link you received and copy the full share link, or copy it straight from the chat where it was sent.</li>
    <li>Open GrabKaro in Chrome (or any Android browser), paste the link and tap <b>Get Video</b>.</li>
    <li>Tap <b>Play</b> to watch online, or <b>Download</b> to save the MP4. The file goes to your <b>Downloads</b> folder and appears in your gallery or file manager.</li>
  </ol>
  <h3>On iPhone and iPad</h3>
  <ol>
    <li>Copy the Terabox share link from the app or chat where you received it.</li>
    <li>Open GrabKaro in <b>Safari</b>, paste the link and tap <b>Get Video</b>.</li>
    <li>Tap <b>Play</b> to watch in the browser, or <b>Download</b> and confirm the download. The video is saved in the <b>Files app → Downloads</b>; from there you can share it or save it to Photos.</li>
  </ol>
  <h3>On Windows and Mac</h3>
  <ol>
    <li>Copy the full Terabox share link.</li>
    <li>Open GrabKaro in Chrome, Edge, Firefox or Safari, paste the link and click <b>Get Video</b>.</li>
    <li>Click <b>Play</b> to preview, or <b>Download</b> — the MP4 is saved to your computer's Downloads folder like any normal file.</li>
  </ol>
  <p>No software, extension or account is needed on any of these devices — if it has a
     browser, it can download.</p>

  <h2 id="diskwala">DiskWala Video Downloader — Check DiskWala File Details Online</h2>
  <p>DiskWala is another popular file-sharing app, and many people search for a
     <b>Diskwala Video Downloader</b> to check the files shared through it. When you paste
     a DiskWala link into the tool above, GrabKaro instantly shows you the file details —
     its <b>name, size, type and uploader</b> — so you can confirm the link points to the
     file you expected before you open it.</p>
  <p>DiskWala provides file downloads inside its own app. So for DiskWala links, this
     tool shows you the complete file details here, along with an <b>Open in DiskWala</b>
     button that takes you straight to the file in the DiskWala app, where you can view
     and download it.</p>

  <h2>Terabox vs DiskWala — What Is the Difference?</h2>
  <table>
    <tr><th>Point</th><th>Terabox</th><th>DiskWala</th></tr>
    <tr><td>File details from a pasted link</td><td>✅ Name, size, thumbnail</td><td>✅ Name, size, type, uploader</td></tr>
    <tr><td>Play online in the browser</td><td>✅ Yes</td><td>Opens in the DiskWala app</td></tr>
    <tr><td>Download</td><td>✅ Yes, right here on GrabKaro</td><td>Available inside the DiskWala app</td></tr>
    <tr><td>Login needed for details?</td><td>❌ No, not for public links</td><td>❌ No</td></tr>
    <tr><td>Folder link support</td><td>✅ Every file listed separately</td><td>Links point to a single file</td></tr>
  </table>
  <p>In short: with a Terabox link, everything happens on this page — play and download
     included. With a DiskWala link, you can check the full file details here and then
     open the file in the DiskWala app in one tap.</p>

  <h2>Supported Terabox Link Types &amp; Mirrors</h2>
  <p>Terabox links come in more shapes than most people realise. GrabKaro handles all of
     the common public ones:</p>
  <ul>
    <li><b>Single-file links</b> — the standard share link that points to one video or file,
        such as <i>terabox.com/s/…</i>. You get one file card with Play and Download.</li>
    <li><b>Folder links</b> — a link that points to a whole shared folder. Every file
        inside is listed on its own card, so you can pick only what you need.</li>
    <li><b>Mirror domains</b> — Terabox runs many mirror domains for the same service, and
        links from any of them work here: terabox.com, 1024terabox.com, 1024tera.com,
        terabox.app, teraboxapp.com, mirrobox.com, nephobox.com, freeterabox.com,
        terabox.fun, 4funbox.com and the other official mirrors.</li>
    <li><b>Links copied from anywhere</b> — a link copied from the Terabox app, a WhatsApp
        or Telegram chat, or a web page all work the same way, as long as it is the
        complete public share link.</li>
    <li><b>DiskWala links</b> — links in the <i>diskwala.com/app/…</i> format are recognised
        too, and show the file's name, size, type and uploader.</li>
  </ul>
  <p>What does not work — on any tool, not just this one — is a link to a private file
     that was never shared, a link that has expired, or a file the owner has deleted.
     If a link fails, ask the sender to share it again as a public link.</p>

  <h2 id="tips">Tips for a Better Download Experience</h2>
  <h3>Supported Link Formats</h3>
  <p>GrabKaro recognises almost all public Terabox share domains — terabox.com,
     1024terabox.com, 1024tera.com, terabox.app, mirrobox.com, nephobox.com and their
     other mirror domains. Always copy the complete link; a partial link will not work.
     Only <b>public share links</b> can be opened — a link to a file inside someone's
     private account cannot be accessed by any tool.</p>
  <h3>Video Quality — 480p, 720p and 1080p</h3>
  <p>GrabKaro downloads the video from its online stream. The default quality is
     <b>480p</b>, because it is the fastest and uses the least mobile data. If you want a
     higher quality, add it to the end of the play or download link — <b>?q=720</b> for
     720p or <b>?q=1080</b> for 1080p. If that quality is not available for a video, the
     tool automatically falls back to the best quality that is. And if a video was
     uploaded to Terabox in low quality, no tool can increase its original quality.</p>
  <h3>Common Mistakes That Stop a Download</h3>
  <ul>
    <li>Copying only part of the link — always copy the full link.</li>
    <li>Using a link to a private or deleted file — such files cannot be opened.</li>
    <li>Closing the page while processing is still running — keep the page open until your download is ready.</li>
    <li>Downloading a very large file on mobile data — Wi-Fi is faster and more stable.</li>
  </ul>

  <h2 id="safety">Is Terabox Downloader Safe to Use?</h2>
  <p>Yes — used the way GrabKaro is built, an online downloader is a safe way to open a
     share link. A few simple facts explain why, and what to keep in mind on any such
     tool:</p>
  <ul>
    <li><b>Nothing to install</b> — the most common way people pick up harmful software is
        by installing unknown downloader apps and APKs. GrabKaro runs entirely in your
        browser, so there is nothing to install and nothing runs on your device.</li>
    <li><b>No login, nothing to leak</b> — the tool never asks for your Terabox password,
        your email or any account details, so there is nothing sensitive to lose. Be
        careful with any site that asks you to "sign in to download" — a public link
        never needs that.</li>
    <li><b>No files stored here</b> — videos travel directly from the original host to
        your device. GrabKaro keeps no copy of anything you download.</li>
    <li><b>Check the file card first</b> — the name, size and thumbnail are shown before
        you download. If a link claims to be one video but the card shows a different
        name or a tiny file size, do not download it — that habit protects you on any
        platform.</li>
    <li><b>Respect the content</b> — download only files you have the right to, and be
        careful about re-sharing other people's private recordings.</li>
  </ul>
  <p>Follow those basics and opening a Terabox or DiskWala link here is as safe as
     opening it anywhere — safer than installing a random app to do the same job.</p>

  <h2 id="faq">FAQ — Frequently Asked Questions</h2>
  <p class="faq-q">Q1. Is the GrabKaro Terabox Downloader really free?</p>
  <p>Yes — GrabKaro is free to use, with no sign-up: you get 3 free downloads every
     24 hours. If you need more, Premium unlimited plans are available — ₹21 for
     15 days or ₹39 for 30 days. To go Premium, open our Telegram bot
     @Grabmyvideobot, choose a plan and pay by UPI; your unlimited plan activates
     as soon as your payment is verified. The ads shown on this page are what help
     keep the free downloads free for everyone.</p>
  <p class="faq-q">Q2. Do I need a Terabox account or login?</p>
  <p>No. Public share links need neither a Terabox account nor any login on GrabKaro.
     Just paste the link and get your video.</p>
  <p class="faq-q">Q3. Why does a download sometimes fail?</p>
  <p>The usual reasons are that the file was deleted, the link is private, or the Terabox
     server is briefly limiting the link with an anti-bot check. Wait a little and try
     again — in most cases the file works on the next attempt. A resolved link also stays
     valid only for a few minutes; if an old result has expired, simply paste the link
     again.</p>
  <p class="faq-q">Q4. Can I download a DiskWala video here?</p>
  <p>DiskWala provides downloads inside its own app, so this page shows you the file
     details — name, size, type and uploader — together with an <b>Open in DiskWala</b>
     button that takes you straight to the file in the app.</p>
  <p class="faq-q">Q5. Does this tool work on mobile?</p>
  <p>Yes. GrabKaro is built for mobile browsers first — Android or iPhone, just open this
     page and paste your link. For an even faster experience, you can also use the
     Telegram bot @Grabmyvideobot.</p>
  <p class="faq-q">Q6. Does GrabKaro store my files?</p>
  <p>No. This tool does not host any files — the video travels directly from the original
     host's server to your device, and nothing is stored here.</p>

  %%AD_BLOG2%%

  <h2>Please Note</h2>
  <p>Download only the files you have the right to download — your own files, or files
     that were shared publicly with you. Sharing copyrighted content without permission
     is not allowed. This tool is only a medium; responsibility for a file rests with the
     person who shared it and the person who downloads it.</p>

  <h2>Disclaimer</h2>
  <p>GrabKaro is an independent online tool. It is not affiliated with Terabox, DiskWala
     or any other service — all names and brands belong to their respective owners and
     are mentioned here only so you can recognise them. All files remain on their
     original hosts; GrabKaro stores nothing. The service is provided as-is, without any
     guarantee.</p>

  <h2>Popular Guides</h2>
  <p>The most-read guides on this page — jump straight to the one you need:</p>
  <div class="guide-cards">
    <a class="guide-card" href="#how-to">
      <div class="g-title">📥 How to Download a Terabox Video — Step by Step</div>
      <div class="g-sum">Copy the link, paste it here, and save your video in under a minute.</div>
      <div class="g-go">Read the guide →</div>
    </a>
    <a class="guide-card" href="#devices">
      <div class="g-title">📱 Download Terabox Files on Android, iPhone and PC</div>
      <div class="g-sum">Device-wise steps, and where your downloaded file lands on each device.</div>
      <div class="g-go">Read the guide →</div>
    </a>
    <a class="guide-card" href="#diskwala">
      <div class="g-title">🎬 DiskWala File Details — How It Works</div>
      <div class="g-sum">Check a DiskWala file's name, size and type online before you open it.</div>
      <div class="g-go">Read the guide →</div>
    </a>
    <a class="guide-card" href="#safety">
      <div class="g-title">🛡️ Is a Terabox Downloader Safe to Use?</div>
      <div class="g-sum">Why no-install and no-login matters, and the checks to make on any tool.</div>
      <div class="g-go">Read the guide →</div>
    </a>
  </div>

  </div>

  <footer>GrabKaro — free Terabox &amp; Diskwala link tool.<br>Files are served by the
  original hosts; we store nothing.</footer>
</div>

<div id="botPopup">
  <button class="close-x" id="popClose" aria-label="Close">✕</button>
  <div style="font-size:26px;">🤖</div>
  <div class="handle">@Grabmyvideobot</div>
  <p>Your download is even faster on Telegram —<br>send the link to the bot and get the file directly.</p>
  <a class="open-bot" href="https://t.me/Grabmyvideobot" target="_blank" rel="noopener">Open Telegram Bot</a>
</div>

%%SOCIALBAR%%
%%EXTRA_SCRIPT%%

<script src="https://cdn.jsdelivr.net/npm/hls.js@1.5.13/dist/hls.min.js"></script>
<script>
const $ = id => document.getElementById(id);
function esc(s){ return String(s||'').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function human(n){ if(!n && n!==0) return ''; const u=['B','KB','MB','GB','TB']; let f=n,i=0;
  while(f>=1024 && i<u.length-1){ f/=1024; i++; } return f.toFixed(1)+' '+u[i]; }

const GATE_SECONDS = 20;
let _pending = null, _pendingErr = null, _resolveDone = false, _countDone = false;

// --- Mini App pre-roll gate: 3 ad steps x ~8s each, then results unlock. ---
// Results are rendered ONLY after the last step finishes; leaving the page
// mid-gate unlocks nothing (same philosophy as the website gate).
const MGATE_STEPS = 3, MGATE_SECONDS = 8;
let _mgateTimer = null;

function runMiniGate(done) {
  const gate = $('mgate');
  gate.style.display = 'block';
  let step = 0;
  const setStatus = left => {
    $('mgateStatus').textContent = 'Ad ' + (step + 1) + ' of ' + MGATE_STEPS +
      ' — your video plays in ' + Math.ceil(left) + 's';
  };
  const showStep = () => {
    for (let i = 1; i <= MGATE_STEPS; i++)
      $('mgateStep' + i).style.display = (i === step + 1) ? 'block' : 'none';
    setStatus(MGATE_SECONDS);
    $('mpfill').style.width = (step / MGATE_STEPS * 100) + '%';
    const t0 = Date.now();
    clearInterval(_mgateTimer);
    _mgateTimer = setInterval(() => {
      const left = Math.max(0, MGATE_SECONDS - (Date.now() - t0) / 1000);
      setStatus(left);
      $('mpfill').style.width = ((step + (1 - left / MGATE_SECONDS)) / MGATE_STEPS * 100) + '%';
      if (left <= 0) {
        clearInterval(_mgateTimer);
        step++;
        if (step < MGATE_STEPS) showStep();
        else { gate.style.display = 'none'; done(); }
      }
    }, 200);
  };
  showStep();
}

function renderResult(data) {
  if (data.platform === 'terabox') renderTerabox(data);
  else if (data.platform === 'diskwala') renderDiskwala(data);
  else if (data.platform === 'paywall') renderPaywall(data);
  else throw new Error('We could not understand that link.');
}

function showQuotaNote(q) {
  if (!q) return;
  const note = document.createElement('div');
  note.className = 'note';
  if (q.admin) {
    note.innerHTML = '👑 <b>Owner account</b> — unlimited downloads, ads off.';
  } else if (q.premium) {
    const d = q.plan_expiry ? new Date(q.plan_expiry * 1000)
      .toLocaleDateString('en-IN', {day:'numeric', month:'short', year:'numeric'}) : '';
    note.innerHTML = '⭐ <b>Premium active</b> — unlimited downloads' +
      (d ? ' (valid till ' + d + ')' : '') + '.';
  } else {
    note.innerHTML = '📊 Free downloads bache: <b>' + q.remaining + '/' +
      (q.remaining + q.used) + '</b> (24 ghante me). Unlimited ke liye /plans ' +
      'bot me dekho, ya limit khatm hone par packs yahi dikhenge.';
  }
  const res = $('results');
  res.insertBefore(note, res.firstChild);
}

function renderPaywall(d) {
  const res = $('results');
  res.innerHTML = '';
  const head = document.createElement('div'); head.className = 'card';
  head.innerHTML = `<div class="fname">🚫 Free downloads khatm ho gaye!</div>
    <div class="fmeta">Har 24 ghante me ${d.free_limit || 3} free downloads milte hain.
    Premium lo — unlimited downloads, bina wait ke.</div>
    <img src="/upi_qr.png" alt="UPI QR code" onerror="this.style.display='none'"
      style="width:210px;max-width:70%;display:block;margin:10px auto 4px;border-radius:10px;">
    <div class="fmeta" style="text-align:center">📷 QR scan karke pay karo — amount pack ke
    hisaab se dalna (₹21 ya ₹39), ya neeche pack ke UPI button se seedha pay karo.</div>`;
  res.appendChild(head);
  (d.plans || []).forEach(p => {
    const card = document.createElement('div'); card.className = 'card';
    card.innerHTML = `
      <div class="fname">⭐ ${esc(p.label)} Unlimited — ₹${p.price}</div>
      <div class="fmeta">UPI ID: <b>${esc(d.upi_id)}</b> · Amount: <b>₹${p.price}</b> (exact yahi bhejna)</div>
      <div class="row">
        <a class="play" href="${esc(p.upi_link)}">💳 UPI se Pay Karo</a>
        <a class="dl" href="${esc(p.bot_link)}" target="_blank" rel="noopener">✅ Paid? Bot me Claim Karo</a>
      </div>
      <div class="note">Payment ke baad dusra button dabakar bot kholo — wahan apna
        <b>UTR / Transaction ID</b> bhejna, admin verify karke tumhara plan activate kar dega.</div>`;
    card.querySelector('.dl').onclick = (e) => {
      if (window.Telegram && Telegram.WebApp && Telegram.WebApp.openTelegramLink) {
        e.preventDefault(); Telegram.WebApp.openTelegramLink(p.bot_link);
      }
    };
    res.appendChild(card);
  });
}

function finishGate() {
  if (!_countDone || !_resolveDone) return;
  $('gate').style.display = 'none';
  $('go').disabled = false;
  if (_pendingErr) {
    const err = $('err');
    err.textContent = '❌ ' + _pendingErr; err.style.display = 'block';
    return;
  }
  renderResult(_pending);
  $('botBig').style.display = 'block';
  $('botPopup').classList.add('show');   // bottom popup = completion moment
}

$('go').onclick = async () => {
  const url = $('link').value.trim();
  const err = $('err'), res = $('results');
  err.style.display = 'none'; res.innerHTML = '';
  $('botBig').style.display = 'none';
  $('botPopup').classList.remove('show');
  if (!url) { err.textContent = 'Please paste a link first.'; err.style.display='block'; return; }
  $('go').disabled = true;
  _pending = null; _pendingErr = null; _resolveDone = false; _countDone = false;
  clearInterval(_mgateTimer); _mgateTimer = null;
  $('mgate').style.display = 'none';

  const fetchPromise = (async () => {
    try {
      const r = await fetch('/api/resolve', {method:'POST',
        headers:{'Content-Type':'application/json'}, body: JSON.stringify({url,
          init_data: (window.Telegram && Telegram.WebApp && Telegram.WebApp.initData) || ''})});
      const data = await r.json();
      if (!r.ok) throw new Error(data.error || 'Something went wrong.');
      _pending = data;
    } catch (e) { _pendingErr = e.message; }
    _resolveDone = true;
  })();

  if (window.__MINIAPP__) {
    // Mini App: resolve first, then the short pre-roll ad-gate (3 x ~8s);
    // the player + download button are revealed only after it completes.
    $('spin').style.display = 'block';
    await fetchPromise;
    $('spin').style.display = 'none';
    if (_pendingErr) {
      $('go').disabled = false;
      err.textContent = '❌ ' + _pendingErr; err.style.display = 'block';
      return;
    }
    if (_pending && _pending.platform === 'paywall') {
      // Free limit already reached — no gate, straight to the packs.
      $('go').disabled = false;
      renderPaywall(_pending);
      return;
    }
    const unlockMiniResults = async () => {
      $('go').disabled = false;
      // Results unlock: check the quota on the server (blocked users
      // get the paywall). The download itself is delivered — and
      // counted — by the bot, because Telegram's webview blocks
      // browser downloads.
      let quota = _pending.quota || null;
      try {
        const r = await fetch('/api/miniapp/consume', {method:'POST',
          headers:{'Content-Type':'application/json'},
          body: JSON.stringify({token: _pending.token})});
        const cd = await r.json();
        if (cd.platform === 'paywall') { renderPaywall(cd); return; }
        if (cd.quota) quota = cd.quota;
      } catch (e) { /* UI check is best-effort; the bot enforces on delivery */ }
      renderResult(_pending);
      showQuotaNote(quota);
    };
    // Owner/admin (server flags quota.admin from the initData user):
    // no pre-roll ad-gate at all — straight to the results.
    if (_pending.quota && _pending.quota.admin) {
      await unlockMiniResults();
      return;
    }
    runMiniGate(unlockMiniResults);
    return;
  }

  // Website: ad-gate processing screen (~20s), resolve runs in background.
  _pending = null; _pendingErr = null; _resolveDone = false; _countDone = false;
  $('gate').style.display = 'block';
  const btn = $('continueBtn');
  btn.disabled = true; btn.classList.remove('ready'); btn.textContent = '🔒 Please wait…';
  const t0 = Date.now();
  const iv = setInterval(() => {
    const left = Math.max(0, GATE_SECONDS - (Date.now() - t0) / 1000);
    $('pfill').style.width = Math.min(100, (1 - left / GATE_SECONDS) * 100) + '%';
    $('gateCount').textContent = Math.ceil(left);
    if (left <= 0) {
      clearInterval(iv);
      _countDone = true;
      if (_resolveDone && !_pendingErr) {
        btn.disabled = false; btn.classList.add('ready');
        btn.textContent = '✅ Continue';
      } else if (_resolveDone && _pendingErr) {
        finishGate();
      } else {
        btn.textContent = '⏳ Finishing…';
        const iv2 = setInterval(() => { if (_resolveDone) { clearInterval(iv2); finishGate(); } }, 300);
      }
      if (_countDone && _resolveDone && !_pendingErr) finishGate();
    }
  }, 200);
  btn.onclick = () => { if (_countDone && _resolveDone && !_pendingErr) finishGate(); };
};

$('popClose').onclick = () => $('botPopup').classList.remove('show');

// Bot -> website deep link: /?url=<link> pre-fills and auto-starts.
window.addEventListener('DOMContentLoaded', () => {
  const q = new URLSearchParams(location.search).get('url');
  if (q) { $('link').value = q; $('go').click(); }
});

function renderTerabox(data) {
  const res = $('results');
  data.files.forEach((f, i) => {
    const card = document.createElement('div'); card.className = 'card';
    if (f.is_dir) {
      card.innerHTML = `<div class="fname">📁 ${esc(f.name)}</div>
        <div class="fmeta">This is a folder — please share a link to a file inside it.</div>`;
    } else {
      // In the Mini App, Download must go through the bot chat (the
      // Telegram webview blocks browser downloads); on the website the
      // direct /download link works as before.
      const useBot = window.__MINIAPP__ && f.bot_download_link;
      card.innerHTML = `
        ${f.thumb ? `<img class="thumb" src="${f.thumb}" alt="">` : ''}
        <div class="fname">🎬 ${esc(f.name)}</div>
        <div class="fmeta">Size: ${f.size_h || human(f.size)}</div>
        <div class="row">
          <button class="play">▶ Play</button>
          <a class="dl" href="${useBot ? f.bot_download_link : f.download_url}"${useBot ? ' target="_blank" rel="noopener"' : ''}>⬇ Download</a>
        </div>
        ${useBot ? '<div class="fmeta">📩 Download dabane par file hamare Telegram bot ki chat me bhej di jayegi.</div>' : ''}
        <video controls playsinline></video>`;
      if (useBot) {
        card.querySelector('.dl').onclick = (e) => {
          if (window.Telegram && Telegram.WebApp && Telegram.WebApp.openTelegramLink) {
            e.preventDefault(); Telegram.WebApp.openTelegramLink(f.bot_download_link);
          }
        };
      } else if (window.__DIRECT_LINK__) {
        // Website download: also open the Adsterra Direct Link in a new
        // tab (the anchor's own href still starts the real download).
        card.querySelector('.dl').addEventListener('click', () => {
          window.open(window.__DIRECT_LINK__, '_blank');
        });
      }
      const vid = card.querySelector('video');
      card.querySelector('.play').onclick = () => {
        vid.style.display = 'block';
        const src = f.play_url;
        if (window.Hls && Hls.isSupported()) {
          const hls = new Hls(); hls.loadSource(src); hls.attachMedia(vid);
        } else { vid.src = src; }
        vid.play();
      };
    }
    res.appendChild(card);
  });
}

function renderDiskwala(d) {
  const res = $('results');
  const card = document.createElement('div'); card.className = 'card';
  card.innerHTML = `
    <div class="fname">🎬 ${esc(d.name)}</div>
    <div class="fmeta">Size: ${human(d.size)} · Type: ${d.type || d.extension}
      ${d.uploader ? ' · Uploader: ' + esc(d.uploader) : ''}</div>
    <div class="row"><a class="open" href="${d.open_url}" target="_blank" rel="noopener">Open in DiskWala</a></div>
    <div class="note">Downloads for DiskWala files are available inside the DiskWala app — tap “Open in DiskWala” to view this file there.</div>`;
  res.appendChild(card);
}
</script>
%%VIDEO_AD%%
</body>
</html>
"""


@app.get("/")
def index():
    return render_page(miniapp=False)


@app.get("/miniapp")
def miniapp():
    """Telegram Mini App version (short 3 x ~8s pre-roll ad-gate, then results)."""
    return render_page(miniapp=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), threaded=True)
