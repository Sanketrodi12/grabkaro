#!/usr/bin/env python3
"""Anonymous Terabox share resolver (no account, no cookies of any user).

Flow (adapted from the public share-API flow used by open-source tools):
  1. GET  {base}/wap/share/filelist?surl=<surl>     -> anonymous session cookies + jsToken
  2. GET  {base}/api/shorturlinfo?shorturl=1<surl>  -> sign/timestamp/shareid/uk + file list
  3. (try) POST share verify -> randsk, GET /api/share/list -> dlink (often empty anonymously)
  4. GET  {base}/share/streaming?...                -> HLS segments (polled to discover all)

Only public share metadata is read; no login is involved anywhere.
"""
import random
import re
import time
from urllib.parse import parse_qs, unquote, urlencode, urlparse, urlunparse

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

BASES = [
    "https://www.1024terabox.com",
    "https://www.terabox.com",
    "https://www.1024tera.com",
]

VIDEO_EXTS = (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm",
              ".m4v", ".ts", ".mpg", ".mpeg", ".3gp", ".vob", ".ogv")

ERRNO_MSG = {
    -3: "Share link expired or doesn't exist.",
    -4: "Share link has been revoked by the owner.",
    -6: "Share link expired.",
    -9: "This share is password-protected (not supported).",
    -10: "Rate limited by Terabox, try again in a minute.",
    -14: "Share link not found.",
    460030: "Terabox asked for a verification check (anti-bot). Retry usually works.",
}


class TeraboxError(Exception):
    pass


def _logid() -> str:
    return str(random.randint(400_000_000_000_000_000, 999_999_999_999_999_999))


def extract_surl(url: str) -> str:
    m = re.search(r'/s/1([A-Za-z0-9_-]+)', url)
    if m:
        return m.group(1)
    m = re.search(r'[?&]surl=1?([A-Za-z0-9_-]+)', url)
    if m:
        return m.group(1)
    raise TeraboxError("Could not find a share id in that link.")


def _extract_thumb(file_info: dict) -> str:
    thumbs = file_info.get("thumbs")
    cands = []
    if isinstance(thumbs, dict):
        cands = [thumbs.get(k) for k in ("url3", "url2", "url1") if thumbs.get(k)]
        cands += list((thumbs.get("url") or []))
    elif isinstance(thumbs, list):
        cands = thumbs
    for c in cands:
        if isinstance(c, str) and c.startswith("http"):
            return c
    return ""


class ShareSession:
    """One resolved share: session + sign material + file list."""

    def __init__(self, base: str, session: requests.Session, surl: str,
                 js_token: str, info: dict):
        self.base = base
        self.session = session
        self.surl = surl
        self.js_token = js_token
        self.info = info
        self.shareid = info["shareid"]
        self.uk = info["uk"]
        self.sign = info["sign"]
        self.timestamp = info["timestamp"]

    # -- headers ---------------------------------------------------------
    def headers(self, referer_path: str = "sharing/link") -> dict:
        return {"User-Agent": UA,
                "Referer": f"{self.base}/{referer_path}?surl={self.surl}"}

    # -- dlink attempt (usually empty for anonymous) ---------------------
    def try_dlink(self) -> str:
        s, base = self.session, self.base
        randsk = ""
        verify_urls = [
            f"{base}/share/verify?shareid={self.shareid}&uk={self.uk}"
            f"&sign={self.sign}&timestamp={self.timestamp}",
            f"{base}/api/share/verify?surl=1{self.surl}&t={int(time.time())}"
            f"&channel=chunlei&web=1&app_id=250528&clienttype=0",
        ]
        for url in verify_urls:
            try:
                r = s.post(url, data={"pwd": ""}, headers=self.headers(), timeout=30)
                if r.status_code == 200:
                    try:
                        randsk = r.json().get("randsk", "") or randsk
                    except ValueError:
                        pass
            except requests.RequestException:
                pass
        sekey = randsk or s.cookies.get_dict().get("BDCLND", "")
        if not sekey:
            return ""
        params = {
            "app_id": "250528", "web": "1", "channel": "dubox", "clienttype": "0",
            "jsToken": self.js_token, "dp-logid": _logid(),
            "shareid": self.shareid, "uk": self.uk, "sign": self.sign,
            "timestamp": self.timestamp, "sekey": sekey, "page": "1", "num": "20",
            "order": "time", "shorturl": f"1{self.surl}", "root": "1",
        }
        try:
            r = s.get(f"{base}/api/share/list", params=params,
                      headers=self.headers(), timeout=30)
            data = r.json()
        except (requests.RequestException, ValueError):
            return ""
        if data.get("errno") != 0:
            return ""
        for f in data.get("list", []):
            if f.get("dlink"):
                return f["dlink"]
        return ""

    # -- HLS streaming ----------------------------------------------------
    def streaming_url(self, fs_id: int, quality: str) -> str:
        return f"{self.base}/share/streaming?" + urlencode({
            "uk": str(self.uk), "shareid": str(self.shareid), "type": quality,
            "fid": str(fs_id), "sign": self.sign, "timestamp": str(self.timestamp),
            "jsToken": "", "esl": "1", "isplayer": "1", "ehps": "1",
            "clienttype": "0", "app_id": "250528", "web": "1",
            "channel": "dubox", "dp-logid": _logid(),
        })

    def discover_segments(self, fs_id: int, quality: str = "M3U8_AUTO_480",
                          deadline_s: int = 120) -> list:
        """Poll the streaming endpoint until the full segment list is known.

        Returns [{index, url, size}] sorted by index. Segment URLs carry
        range/len params so each fetch returns exactly one chunk.
        """
        known = {}
        max_idx, streak = -1, 0
        deadline = time.monotonic() + deadline_s
        reqs = 0
        while reqs < 100 and time.monotonic() < deadline:
            reqs += 1
            url = self.streaming_url(fs_id, quality)
            try:
                text = self.session.get(url, headers=self.headers(), timeout=30).text.strip()
            except requests.RequestException:
                time.sleep(0.3)
                continue
            if not text.startswith("#EXTM3U"):
                time.sleep(0.1)
                continue
            last_dur = None
            for line in text.split("\n"):
                line = line.strip()
                if line.startswith("#EXTINF:"):
                    try:
                        last_dur = float(line.split(":", 1)[1].split(",", 1)[0])
                    except ValueError:
                        last_dur = None
                    continue
                if not line or line.startswith("#"):
                    continue
                p = parse_qs(urlparse(line).query, keep_blank_values=True)
                try:
                    ts_size = int(p.get("ts_size", ["0"])[0])
                except ValueError:
                    ts_size = 0
                m = re.search(r'_(\d+)_ts/', urlparse(line).path)
                if ts_size <= 0 or not m:
                    continue
                idx = int(m.group(1))
                if idx not in known:
                    p["range"] = [f"0-{ts_size - 1}"]
                    p["len"] = [str(ts_size)]
                    full = urlunparse(urlparse(line)._replace(
                        query=urlencode({k: v[0] for k, v in p.items()})))
                    known[idx] = {"index": idx, "url": full, "size": ts_size,
                                  "duration": last_dur or max(1.0, ts_size / (256 * 1024))}
            cur_max = max(known) if known else -1
            if cur_max > max_idx:
                max_idx, streak = cur_max, 0
            else:
                streak += 1
            if known and min(known) <= 1 and len(known) == max(known) - min(known) + 1:
                if streak >= 4:
                    break
            if reqs >= min(100, max(30, (max_idx + 1) * 3)):
                break
        if not known:
            raise TeraboxError(
                "Could not discover any video chunks (link may be expired or geo-blocked).")
        return [known[k] for k in sorted(known)]


def _get_js_token(session: requests.Session, base: str, surl: str) -> str:
    url = f"{base}/wap/share/filelist?surl={surl}&clearCache=1"
    r = session.get(url, headers={"User-Agent": UA,
                                  "Referer": f"{base}/wap/share/filelist?surl={surl}"},
                    timeout=60)
    html = r.text
    m = re.search(r'fn%28%22([A-Fa-f0-9]+)%22%29', html)
    if m:
        return m.group(1)
    m = re.search(r'eval\(decodeURIComponent\(`([^`]+)`\)\)', html)
    if m:
        m2 = re.search(r'fn\("([A-Fa-f0-9]+)"\)', unquote(m.group(1)))
        if m2:
            return m2.group(1)
    m = re.search(r'fn\("([A-Fa-f0-9]{20,})"\)', html)
    if m:
        return m.group(1)
    raise TeraboxError("jsToken not found on the share page (link may be dead).")


def _shorturlinfo(session, base, surl, js_token) -> dict:
    params = {
        "app_id": "250528", "shorturl": f"1{surl}", "root": "1",
        "web": "1", "channel": "dubox", "clienttype": "0",
        "jsToken": js_token, "t": str(int(time.time())), "dp-logid": _logid(),
    }
    r = session.get(f"{base}/api/shorturlinfo", params=params,
                    headers={"User-Agent": UA,
                             "Accept": "application/json, text/plain, */*",
                             "Referer": f"{base}/wap/share/filelist?surl={surl}",
                             "Origin": base}, timeout=60)
    return r.json()


def resolve_share(url: str, tries: int = 4) -> ShareSession:
    """Resolve a public Terabox share link anonymously (retries across mirrors)."""
    surl = extract_surl(url)
    last_err = "unknown"
    for attempt in range(tries):
        base = BASES[attempt % len(BASES)]
        try:
            session = requests.Session()
            token = _get_js_token(session, base, surl)
            info = _shorturlinfo(session, base, surl, token)
            errno = info.get("errno", -999)
            if errno == 0:
                return ShareSession(base, session, surl, token, info)
            last_err = ERRNO_MSG.get(errno, f"Terabox errno={errno}")
            if errno in (-3, -4, -6, -9, -14):
                break  # dead link — retrying won't help
        except TeraboxError as e:
            last_err = str(e)
        except requests.RequestException as e:
            last_err = f"network: {e}"
        time.sleep(1.5)
    raise TeraboxError(last_err)


def list_files(share: ShareSession) -> list:
    out = []
    for f in share.info.get("list", []):
        name = f.get("server_filename", "unknown")
        out.append({
            "fs_id": int(f.get("fs_id", 0)),
            "name": name,
            "size": int(f.get("size", 0)),
            "is_dir": bool(int(f.get("isdir", 0))),
            "is_video": name.rsplit(".", 1)[-1].lower() in
                        tuple(e.lstrip(".") for e in VIDEO_EXTS),
            "thumb": _extract_thumb(f),
        })
    return out
