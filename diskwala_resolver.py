#!/usr/bin/env python3
"""DiskWala public metadata resolver.

DiskWala's own public API (used by its web app) returns file metadata for a
share code without any login:
    POST https://udapi.diskwala.com/api/v1/file/temp_info  {"id": "<code>"}

NOTE (verified 2026-12-07): the actual file bytes are NOT downloadable
outside the DiskWala app — the download endpoint
(https://ddudapidd.diskwala.com/api/v1/download/<id>) rejects web requests
with 400 "Missing Appicrypt header" (an app-only secret). This module
therefore returns metadata only, and the UI labels that honestly.
"""
import re

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
API = "https://udapi.diskwala.com/api/v1/file/temp_info"


class DiskwalaError(Exception):
    pass


def extract_code(url: str) -> str:
    m = re.search(r'diskwala\.com/(?:app|video|file|c)/([A-Za-z0-9_-]+)', url)
    if m:
        return m.group(1)
    m = re.search(r'\b([a-f0-9]{24})\b', url)
    if m:
        return m.group(1)
    raise DiskwalaError("Could not find a DiskWala file code in that link.")


def resolve_diskwala(url: str) -> dict:
    code = extract_code(url)
    try:
        r = requests.post(API, json={"id": code},
                          headers={"User-Agent": UA}, timeout=30)
    except requests.RequestException as e:
        raise DiskwalaError(f"Network error: {e}")
    if r.status_code != 200:
        raise DiskwalaError(f"DiskWala API returned HTTP {r.status_code} "
                            "(file may be deleted).")
    try:
        data = r.json()
    except ValueError:
        raise DiskwalaError("DiskWala returned an unreadable response "
                            "(file may be deleted).")
    fi = data.get("fileInfo") or {}
    if not fi:
        raise DiskwalaError("File not found on DiskWala (link may be deleted).")
    up = data.get("uploader") or {}
    return {
        "platform": "diskwala",
        "code": code,
        "name": fi.get("name", "unknown"),
        "size": int(fi.get("size", 0)),
        "type": fi.get("type", ""),
        "extension": fi.get("extension", ""),
        "uploader": up.get("name", ""),
        "open_url": f"https://www.diskwala.com/app/{code}",
        "downloadable": False,
        "note": ("DiskWala files can only be downloaded inside the DiskWala app. "
                 "DiskWala blocks web downloads (its server demands an app-only "
                 "secret header), so no website can honestly give a direct "
                 "DiskWala download button."),
    }
