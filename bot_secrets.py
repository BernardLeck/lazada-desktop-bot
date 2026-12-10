"""Loads tokens, keys and proxy logins from secrets.json (next to this file),
so they never have to be written into the .py files.

Keys used by launcher.py / monitor.py / fast_buyer.py:
    capsolver_api_key            CapSolver key
    monitor_discord_webhook_url  Discord webhook for monitor.py alerts
                                 (falls back to discord_webhook_url)
    fast_buyer_proxies           {"profile_name": "host:port:user:pass"}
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
