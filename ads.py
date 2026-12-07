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
  miniapp_top     - Telegram Mini App, banner at top
  miniapp_below   - Telegram Mini App, banner/native below the tool

NOTE: ads cannot run inside Telegram bot *chat messages* (Telegram does not
allow third-party ad code there) — ads run on the website + Mini App only.
"""

AD_SNIPPETS = {
    "site_top": "",
    "site_below": "",
    "site_socialbar": "",
    "gate_1": "",
    "gate_2": "",
    "gate_3": "",
    "miniapp_top": "",
    "miniapp_below": "",
}
