#!/bin/sh
# GrabKaro container entrypoint.
# The website always runs. The Telegram bot runs in the background
# alongside it ONLY when TELEGRAM_BOT_TOKEN is set in the environment;
# without a token the bot simply stays off and the website runs alone.
if [ -n "$TELEGRAM_BOT_TOKEN" ]; then
  echo "start.sh: TELEGRAM_BOT_TOKEN is set — starting Telegram bot in background"
  python bot.py &
else
  echo "start.sh: TELEGRAM_BOT_TOKEN not set — website only, bot disabled"
fi
exec python app.py
