"""
discord_monitor.py  —  Discord inbound monitor

Watches configured Discord channels for restock pings from other bots.
When a Lazada SG product URL appears in any message or embed, fires the buyer.

Setup (one-time):
  1. Go to https://discord.com/developers/applications → New Application → Bot
  2. Copy the bot token → paste into secrets.json "discord_bot_token"
  3. Under Bot → Privileged Gateway Intents → enable "Message Content Intent"
  4. Under OAuth2 → URL Generator → scope "bot" → permission "Read Messages"
     → open the generated URL to invite the bot to your server
  5. Enable Developer Mode in Discord (Settings → Advanced → Developer Mode)
     then right-click the channel you want to monitor → Copy Channel ID
  6. Add channel IDs to secrets.json "discord_monitor_channels": [1234567890, ...]

Run alongside monitor.py:
    python discord_monitor.py
"""

import asyncio
import datetime
import re
import sys
from pathlib import Path

import discord
from rich.console import Console

from bot_secrets import load_secrets
from monitor import run_buyer_process

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

console = Console()
BASE = Path(__file__).resolve().parent
SGT = datetime.timezone(datetime.timedelta(hours=8))

_s = load_secrets()
BOT_TOKEN: str = _s.get("discord_bot_token", "")
MONITOR_CHANNELS: set[int] = {int(c) for c in (_s.get("discord_monitor_channels") or [])}

_LAZADA_RE = re.compile(r'https?://(?:www\.)?lazada\.sg/products/[^\s<>"\')\]]+')

# URL → running buyer task. Prevents launching a second buyer while the first is active.
_buyer_runs: dict[str, asyncio.Task] = {}


def _log(msg: str, level: str = "info") -> None:
    ts = datetime.datetime.now(SGT).strftime("%H:%M:%S")
    color = {"info": "cyan", "success": "green", "error": "red", "warn": "yellow"}.get(level, "cyan")
    console.print(f"[dim]{ts}[/dim] | Discord | [bold {color}]{msg}[/bold {color}]")


def _extract_urls(message: discord.Message) -> list[str]:
    """Find all Lazada SG product URLs in a message's text and all embed fields."""
    found: set[str] = set()

    for url in _LAZADA_RE.findall(message.content or ""):
        found.add(url.rstrip(".,;)>"))

    for embed in message.embeds:
        sources = [
            embed.url or "",
            embed.description or "",
            (embed.author.url if embed.author else "") or "",
            (embed.image.url if embed.image else "") or "",
            *[f.value for f in embed.fields],
        ]
        for text in sources:
            for url in _LAZADA_RE.findall(text):
                found.add(url.rstrip(".,;)>"))

    return list(found)


intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)


@client.event
async def on_ready() -> None:
    _log(f"Logged in as {client.user}. Watching {len(MONITOR_CHANNELS)} channel(s).", "success")


@client.event
async def on_message(message: discord.Message) -> None:
    if not MONITOR_CHANNELS or message.channel.id not in MONITOR_CHANNELS:
        return
    if message.author == client.user:
        return

    urls = _extract_urls(message)
    if not urls:
        return

    for url in urls:
        running = _buyer_runs.get(url)
        if running is not None and not running.done():
            _log(f"Buyer already running for {url[-40:]} — skipping duplicate.", "warn")
            continue

        _log(f"Ping from {message.author.display_name}: {url[-50:]}", "success")
        _buyer_runs[url] = asyncio.create_task(run_buyer_process(url))


def main() -> None:
    if not BOT_TOKEN:
        _log('discord_bot_token is empty in secrets.json. See setup instructions at the top of this file.', "error")
        return
    if not MONITOR_CHANNELS:
        _log('discord_monitor_channels is empty in secrets.json. Add at least one channel ID.', "error")
        return

    _log(f"Starting — {len(MONITOR_CHANNELS)} channel(s) configured...")
    client.run(BOT_TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
