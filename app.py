#!/usr/bin/env python3
"""GrabKaro — Terabox + DiskWala link tool (free, no accounts, no paid APIs).

Terabox : anonymous public share-API resolution -> real HLS Play + Download.
DiskWala: real metadata via DiskWala's public API; download is app-only
          (DiskWala blocks web downloads) and the UI says so honestly.

Run:  PORT=5000 ./venv/bin/python app.py
"""
import base64
import os
import re
import secrets
import subprocess
import threading
import time

import requests
from flask import Flask, Response, jsonify, render_template_string, request, stream_with_context

from ads import AD_SNIPPETS
from diskwala_resolver import DiskwalaError, resolve_diskwala
from terabox_resolver import (UA, TeraboxError, list_files, resolve_share)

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
        html = html.replace("%%SOCIALBAR%%", AD_SNIPPETS.get("site_socialbar", ""))
        html = html.replace("%%EXTRA_HEAD%%", "")
        html = html.replace("%%EXTRA_SCRIPT%%", "<script>window.__MINIAPP__=false;</script>")
    return html


def detect_platform(url: str) -> str:
    u = url.lower()
    if "diskwala.com" in u:
        return "diskwala"
    if any(h in u for h in TERABOX_HOSTS) or "/s/1" in u:
        return "terabox"
    return "unknown"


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


@app.post("/api/resolve")
def api_resolve():
    url = (request.get_json(silent=True) or {}).get("url", "").strip()
    if not url:
        return jsonify({"error": "Link paste karo pehle."}), 400
    platform = detect_platform(url)
    try:
        if platform == "diskwala":
            return jsonify(resolve_diskwala(url))
        if platform == "terabox":
            share = resolve_share(url)
            files = list_files(share)
            token = secrets.token_urlsafe(9)
            CACHE[token] = {"share": share, "files": files,
                            "segments": {}, "created": time.time()}
            out_files = []
            for f in files:
                item = dict(f)
                item["size_h"] = human_size(f["size"])
                if not f["is_dir"]:
                    item["play_url"] = f"/stream/{token}/{f['fs_id']}.m3u8"
                    item["download_url"] = f"/download/{token}/{f['fs_id']}"
                out_files.append(item)
            return jsonify({"platform": "terabox", "token": token, "files": out_files})
    except (TeraboxError, DiskwalaError) as e:
        return jsonify({"error": str(e)}), 422
    except Exception as e:  # keep the API honest but robust
        return jsonify({"error": f"Resolve failed: {e}"}), 500
    return jsonify({"error": "Ye link samajh nahi aaya. Terabox ya DiskWala ka public share link bhejo."}), 400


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
PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Terabox Downloader Online — Diskwala Video Downloader | GrabKaro</title>
<meta name="description" content="Free Terabox Downloader Online: paste a Terabox link, play online and download the video — no app, no login. Diskwala Video Downloader: check Diskwala file details instantly.">
%%EXTRA_HEAD%%
<style>
  * { box-sizing: border-box; }
  body { margin:0; font-family: system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif;
         background:#0f1420; color:#eef2f7; }
  .wrap { max-width: 560px; margin: 0 auto; padding: 14px; }
  h1 { font-size: 22px; margin: 10px 0 4px; }
  h2 { font-size: 18px; margin: 22px 0 6px; }
  p { color:#b9c4d4; line-height:1.55; font-size:14.5px; }
  .brand { font-weight: 800; font-size: 15px; letter-spacing:.4px; color:#ffd34d; }
  .ad-slot { border: 2px dashed #3d4b66; border-radius: 10px; color:#7f8ea8;
             text-align:center; padding: 22px 8px; margin: 12px 0; font-size: 12px;
             letter-spacing: 2px; background:#131a29; }
  .tool { background:#182136; border:1px solid #2a3556;
          border-radius: 14px; padding: 16px; margin-top: 10px; }
  input[type=text] { width:100%; padding: 13px; border-radius: 10px; border:1px solid #33436b;
                     background:#0f1626; color:#fff; font-size:15px; }
  button.go { width:100%; margin-top:10px; padding: 13px; border:0; border-radius:10px;
              background:#ffb300; color:#1a1405; font-size:16px; font-weight:700; cursor:pointer; }
  button.go:disabled { opacity:.55; }
  .card { background:#141d31; border:1px solid #2a3556; border-radius:12px;
          padding:12px; margin-top:12px; }
  .card img.thumb { width:100%; border-radius:8px; display:block; }
  .fname { font-weight:700; word-break:break-word; margin:8px 0 2px; }
  .fmeta { color:#9fb0c9; font-size:13px; margin-bottom:10px; }
  .row { display:flex; gap:10px; }
  .row a, .row button { flex:1; text-align:center; padding:11px; border-radius:9px;
                        font-weight:700; text-decoration:none; border:0; cursor:pointer; font-size:15px; }
  .play { background:#22c55e; color:#06280f; }
  .dl { background:#3b82f6; color:#eaf2ff; }
  .open { background:#33436b; color:#eaf2ff; }
  video { width:100%; border-radius:10px; margin-top:10px; background:#000; display:none; }
  .note { background:#2a2113; border:1px solid #6b5518; color:#ffd98a; border-radius:10px;
          padding:10px 12px; font-size:13.5px; margin-top:10px; line-height:1.5; }
  .err { background:#33161a; border:1px solid #7a2430; color:#ffb3ba; border-radius:10px;
         padding:10px 12px; margin-top:12px; font-size:14px; display:none; }
  .spin { display:none; text-align:center; color:#ffd34d; margin-top:12px; font-size:14px; }
  .bot-cta { display:block; text-align:center; background:#229ed9; color:#fff; font-weight:800;
             padding:14px; border-radius:12px; text-decoration:none; margin:14px 0 4px;
             font-size:16.5px; box-shadow:0 4px 18px rgba(34,158,217,.35); }
  .bot-cta small { display:block; font-weight:500; font-size:12.5px; opacity:.9; margin-top:2px; }
  /* --- ad-gate processing screen (website only) --- */
  #gate { display:none; background:#182136; border:1px solid #2a3556; border-radius:14px;
          padding:18px 16px; margin-top:12px; text-align:center; }
  #gate h3 { margin:4px 0 10px; font-size:18px; }
  .pbar { height:12px; background:#0f1626; border-radius:99px; overflow:hidden; border:1px solid #33436b; }
  .pbar > div { height:100%; width:0%; background:linear-gradient(90deg,#ffb300,#ff7847);
                border-radius:99px; transition:width .25s linear; }
  #gateCount { font-size:30px; font-weight:800; color:#ffd34d; margin:8px 0 2px; }
  .warn { color:#ff9d9d; font-weight:700; font-size:14px; margin:10px 0; }
  #continueBtn { width:100%; padding:14px; border:0; border-radius:10px; font-size:16px;
                 font-weight:800; background:#33436b; color:#8fa2c0; cursor:not-allowed; margin-top:6px; }
  #continueBtn.ready { background:#22c55e; color:#06280f; cursor:pointer; }
  #botBig { display:none; margin-top:14px; }
  /* --- bottom popup (completion moment) --- */
  #botPopup { position:fixed; left:0; right:0; bottom:0; z-index:50; transform:translateY(110%);
              transition:transform .45s ease; background:#182136; border-top:2px solid #229ed9;
              border-radius:18px 18px 0 0; padding:18px 16px 22px; text-align:center;
              box-shadow:0 -8px 30px rgba(0,0,0,.5); max-width:560px; margin:0 auto; }
  #botPopup.show { transform:translateY(0); }
  #botPopup .handle { font-size:21px; font-weight:800; color:#fff; }
  #botPopup p { margin:6px 0 12px; }
  #botPopup a.open-bot { display:block; background:#229ed9; color:#fff; font-weight:800;
              padding:13px; border-radius:10px; text-decoration:none; font-size:16px; }
  #botPopup .close-x { position:absolute; top:8px; right:14px; background:none; border:0;
              color:#8fa2c0; font-size:20px; cursor:pointer; }
  footer { color:#66788f; font-size:12px; text-align:center; padding: 18px 0 8px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="brand">⬇️ GrabKaro</div>

  %%AD_TOP%%

  <h1>Terabox Downloader Online</h1>
  <p>Terabox ya DiskWala ka link paste karo — video <b>online play</b> karo aur
     <b>download</b> karo. No app, no login, bilkul free. Ye tool sach me kaam karta hai:
     file ki asli details aur asli download, koi nakli button nahi.</p>

  <a class="bot-cta" href="https://t.me/Grabmyvideobot" target="_blank" rel="noopener">🚀 Get it faster on our Telegram Bot
    <small>@Grabmyvideobot — link bhejo, seedha download pao, bina wait</small></a>

  <div class="tool">
    <input type="text" id="link" placeholder="Paste Terabox / DiskWala link here…" autocomplete="off">
    <button class="go" id="go">▶ Get Video</button>
    <div class="spin" id="spin">⏳ File dhundh rahe hain… 10-30 second lag sakte hain.</div>
    <div class="err" id="err"></div>

    <div id="gate">
      <h3>⏳ Processing your link…</h3>
      <div class="pbar"><div id="pfill"></div></div>
      <div id="gateCount">20</div>
      <div style="color:#9fb0c9;font-size:13px;">seconds — aapka download taiyaar ho raha hai</div>
      <div class="warn">⚠️ If you close this page, you will lose your reward.</div>
      %%AD_GATE1%%
      %%AD_GATE2%%
      %%AD_GATE3%%
      <button id="continueBtn" disabled>🔒 Please wait…</button>
    </div>

    <div id="results"></div>

    <div id="botBig">
      <a class="bot-cta" href="https://t.me/Grabmyvideobot" target="_blank" rel="noopener">✅ Continue to Telegram Bot
        <small>Download on Telegram — no waiting, seedha file pao @Grabmyvideobot par</small></a>
    </div>
  </div>

  %%AD_BELOW%%

  <h2>Diskwala Video Downloader</h2>
  <p>DiskWala link paste karne par file ki asli details (name, size, type) turant milti hain.
     Ek sach baat: <b>DiskWala apni files ka download sirf apne app ke andar deta hai</b> —
     uska server web download ko block karta hai (app-only secret check). Isliye yahan
     DiskWala ke liye koi nakli download button nahi dikhega — jo site aapko DiskWala ka
     "direct download" bolti hai, wo jhooth bol rahi hai ya sirf ads dikha rahi hai.
     File dekhne ke liye "Open in DiskWala" dabao.</p>

  <h2>Kaise use karein?</h2>
  <p>1. Terabox / DiskWala app ya chat se share link copy karo.<br>
     2. Upar box me paste karke <b>Get Video</b> dabao.<br>
     3. Terabox video ke liye <b>Play</b> se online dekho ya <b>Download</b> se save karo.
     Folder wale link me har file ke alag buttons milenge.</p>

  <h2>Note</h2>
  <p>Sirf wahi files download karo jinka haq tumhare paas hai. Ye tool koi file host nahi
     karta — video seedha Terabox ke server se tumhare phone tak aata hai.</p>

  <footer>GrabKaro — free Terabox &amp; Diskwala link tool. Files are served by the
  original hosts; we store nothing.</footer>
</div>

<div id="botPopup">
  <button class="close-x" id="popClose" aria-label="Close">✕</button>
  <div style="font-size:26px;">🤖</div>
  <div class="handle">@Grabmyvideobot</div>
  <p>Tumhara download Telegram par aur bhi fast milega —<br>bot ko link bhejo, seedha file pao.</p>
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

function renderResult(data) {
  if (data.platform === 'terabox') renderTerabox(data);
  else if (data.platform === 'diskwala') renderDiskwala(data);
  else throw new Error('Ye link samajh nahi aaya.');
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
  if (!url) { err.textContent = 'Pehle link paste karo.'; err.style.display='block'; return; }
  $('go').disabled = true;

  const fetchPromise = (async () => {
    try {
      const r = await fetch('/api/resolve', {method:'POST',
        headers:{'Content-Type':'application/json'}, body: JSON.stringify({url})});
      const data = await r.json();
      if (!r.ok) throw new Error(data.error || 'Kuch gadbad ho gayi.');
      _pending = data;
    } catch (e) { _pendingErr = e.message; }
    _resolveDone = true;
  })();

  if (window.__MINIAPP__) {
    // Mini App: direct flow, no ad-gate.
    $('spin').style.display = 'block';
    await fetchPromise;
    $('spin').style.display = 'none';
    $('go').disabled = false;
    if (_pendingErr) { err.textContent = '❌ ' + _pendingErr; err.style.display = 'block'; }
    else renderResult(_pending);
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
        <div class="fmeta">Folder hai — andar ki file ka alag link bhejo.</div>`;
    } else {
      card.innerHTML = `
        ${f.thumb ? `<img class="thumb" src="${f.thumb}" alt="">` : ''}
        <div class="fname">🎬 ${esc(f.name)}</div>
        <div class="fmeta">Size: ${f.size_h || human(f.size)}</div>
        <div class="row">
          <button class="play">▶ Play</button>
          <a class="dl" href="${f.download_url}">⬇ Download</a>
        </div>
        <video controls playsinline></video>`;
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
    <div class="note">⚠️ Sach ye hai: DiskWala download sirf apne app me deta hai — web
    download uska server block karta hai. Isliye yahan koi nakli Download button nahi hai.</div>`;
  res.appendChild(card);
}
</script>
</body>
</html>
"""


@app.get("/")
def index():
    return render_page(miniapp=False)


@app.get("/miniapp")
def miniapp():
    """Telegram Mini App version of the same tool (direct flow, no ad-gate)."""
    return render_page(miniapp=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), threaded=True)
