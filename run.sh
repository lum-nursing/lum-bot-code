#!/usr/bin/env bash
# LUM Nursing bot launcher
cd "$(dirname "$0")"
python3 -m pip install -q -r requirements.txt
# token order: BOT_TOKEN env > config.json
exec python3 bot.py
