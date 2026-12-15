"""Loads tokens, keys and proxy logins from secrets.json (next to this file),
so they never have to be written into the .py files.

Keys used by launcher.py / monitor.py / fast_buyer.py / captcha.py:
    captcha_provider             "capsolver" / "2captcha" / "capmonster"
    capsolver_api_key, 2captcha_api_key, capmonster_api_key
    monitor_discord_webhook_url  Discord webhook for alerts and orders
                                 (falls back to discord_webhook_url)
    fast_buyer_proxies           buyer profiles: {"chrome_profile_1": "<proxy>", ...}
    radar_proxies                optional, radars: {"radar_profile_2": "<proxy>"}
    disabled_proxies             parked entries the bot ignores

    <proxy> is either
        "host:port:user:pass"   proxy with a password -> profile runs in bundled
                                Chromium (real Chrome drops proxy passwords)
        "host:port"             IP-whitelisted proxy (your home address allowed in
                                the provider's dashboard) -> profile runs in real Chrome
"""
import json
from pathlib import Path

BASE = Path(__file__).resolve().parent
SECRETS_PATH = BASE / "secrets.json"


def load_secrets() -> dict:
    try:
        data = json.loads(SECRETS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        print(f"[secrets] {SECRETS_PATH} not found - running without API keys.")
    except Exception as e:
        print(f"[secrets] Could not read {SECRETS_PATH}: {e} - running without API keys.")
    return {}
