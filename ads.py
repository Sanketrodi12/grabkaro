"""Adsterra ad snippets — THE single place to paste the publisher codes.

How to go live (takes 5 minutes, see REPORT.md for the full steps):
  1. Sign up at adsterra.com as a Publisher and add this website.
  2. Create ad units (banner / native / social bar) for the site.
  3. Copy each unit's code and paste it as the value of the matching key below.
  4. Restart the app — the ads go live on BOTH the website and the Mini App.

While a value is empty (""), the site shows a clearly labelled placeholder
box ("AD SLOT") in that position instead, so the layout never breaks.

Keys:
  site_top        - website, banner above the tool
  site_below      - website, banner/native below the tool
  site_socialbar  - website, Adsterra Social Bar script (site-wide, optional)
  gate_1/2/3      - website, the 3 slots on the "Processing your link..."
                    ad-gate screen (the main ad-view moment)
  blog_mid_1      - website, banner/native inside the blog article,
                    after the first couple of sections
  blog_mid_2      - website, banner/native inside the blog article,
                    near the end
  site_video      - website, floating video ad script (rendered at the
                    end of the page; nothing shows while it is empty)
  miniapp_top     - Telegram Mini App, banner at top
  miniapp_below   - Telegram Mini App, banner/native below the tool

NOTE: ads cannot run inside Telegram bot *chat messages* (Telegram does not
allow third-party ad code there) — ads run on the website + Mini App only.

LIVE CODES (added 2026-12-07, Adsterra site ID 6260117, adult ads ON):
Adsterra allows only ONE unit per format/size per website, so some slots
reuse a unit's code (same domain — stats combine):
  site_top      = Banner 728x90 (32711858) desktop + 320x50 (32711859) mobile
  site_below    = Native Banner (32711939)
  site_socialbar= Social Bar (32711999)
  gate_1        = Banner 300x250 (32712053)
  gate_2        = Banner 468x60 (32712136)
  gate_3        = Banner 160x300 (32712195)
  blog_mid_1    = reuses 300x250 (32712053)
  blog_mid_2    = Banner 160x600 (32712218)
  site_video    = EMPTY — Adsterra offers no video format for this site
                  (only Popunder, Native, Banner, Smartlink, Social Bar)
  miniapp_top   = reuses 320x50 (32711859)
  miniapp_below = reuses 300x250 (32712053)
"""

_BANNER_728x90 = '''<script>
  atOptions = {
    'key' : '891195264c59b6bdce3baa6ef528592b',
    'format' : 'iframe',
    'height' : 90,
    'width' : 728,
    'params' : {}
  };
</script>
<script data-cfasync="false" src="https://bellnewyork.org/22/891195264c59b6bdce3baa6ef528592b"></script>'''

_BANNER_320x50 = '''<script>
  atOptions = {
    'key' : 'f67ad8cbb415ef613548dab9637c2da0',
    'format' : 'iframe',
    'height' : 50,
    'width' : 320,
    'params' : {}
  };
</script>
<script data-cfasync="false" src="https://bellnewyork.org/22/f67ad8cbb415ef613548dab9637c2da0"></script>'''

_BANNER_300x250 = '''<script>
  atOptions = {
    'key' : 'bce3cc3a0ec030bdf47436f448f35971',
    'format' : 'iframe',
    'height' : 250,
    'width' : 300,
    'params' : {}
  };
</script>
<script data-cfasync="false" src="https://bellnewyork.org/22/bce3cc3a0ec030bdf47436f448f35971"></script>'''

_NATIVE = '''<script async fetchpriority="high" data-cfasync="false" src="https://bellnewyork.org/21/acea403f818538eba4d4b5a53988f0d3"></script>
<div id="container-acea403f818538eba4d4b5a53988f0d3"></div>'''

_SOCIALBAR = '''<script data-cfasync="false" src="https://bellnewyork.org/14/b93cdd83eda45b4e6f73f49608d6257d"></script>'''

# Popunder (placement 32736474, "GrabKaro Popunder", added 2026-12-08).
# Site-level script — goes in <head> of the WEBSITE only (not the Mini App).
# This is the format that pays per page visit (CPM), unlike banners.
_POPUNDER = '''<script data-cfasync="false" src="https://accountut.com/1/3f70162f1d91d5e8223e6d4feb02ae73"></script>'''

# Adsterra Direct Link / Smartlink "GrabKaro Direct Link" (ID 32736534,
# added 2026-12-08). Opened in a new tab when a website visitor clicks
# Download, and used as the bot's free-tier "Visit Sponsor" step
# (bot.py reads it as the BOT_AD_URL fallback).
DIRECT_LINK_URL = "https://auctionr.org/4/ffe2af8ffca634c06448843491c26657"

_BANNER_468x60 = '''<script>
  atOptions = {
    'key' : 'd75ce53acd4d52b756077ceceb5c4a10',
    'format' : 'iframe',
    'height' : 60,
    'width' : 468,
    'params' : {}
  };
</script>
<script data-cfasync="false" src="https://bellnewyork.org/22/d75ce53acd4d52b756077ceceb5c4a10"></script>'''

_BANNER_160x300 = '''<script>
  atOptions = {
    'key' : '6aee3fefefd8e8ea330de7524e894a1a',
    'format' : 'iframe',
    'height' : 300,
    'width' : 160,
    'params' : {}
  };
</script>
<script data-cfasync="false" src="https://bellnewyork.org/22/6aee3fefefd8e8ea330de7524e894a1a"></script>'''

_BANNER_160x600 = '''<script>
  atOptions = {
    'key' : 'cfb0e20528c148a8a5a86c66001c7cf8',
    'format' : 'iframe',
    'height' : 600,
    'width' : 160,
    'params' : {}
  };
</script>
<script data-cfasync="false" src="https://bellnewyork.org/22/cfb0e20528c148a8a5a86c66001c7cf8"></script>'''

_SITE_TOP = (
    '<style>.ad-mob{display:none}@media(max-width:760px)'
    '{.ad-desk{display:none}.ad-mob{display:block}}</style>'
    '<div class="ad-desk">' + _BANNER_728x90 + '</div>'
    '<div class="ad-mob">' + _BANNER_320x50 + '</div>'
)

AD_SNIPPETS = {
    "site_top": _SITE_TOP,
    "site_below": _NATIVE,
    "site_socialbar": _SOCIALBAR,
    "gate_1": _BANNER_300x250,
    "gate_2": _BANNER_468x60,
    "gate_3": _BANNER_160x300,
    "blog_mid_1": _BANNER_300x250,
    "blog_mid_2": _BANNER_160x600,
    "site_video": "",
    "site_popunder": _POPUNDER,
    "miniapp_top": _BANNER_320x50,
    "miniapp_below": _BANNER_300x250,
}
