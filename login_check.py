"""
login_check.py  —  is each buyer profile still logged in to Lazada?

Asks Lazada itself (member.lazada.sg/user/api/getUser) from inside each
profile's own Chrome. Cookies alone can't tell: a logged-out profile still
carries lzd_sid / lzd_uid / _m_h5_tk.

monitor.py runs this at startup and when the restock window opens, and alerts
on Discord for any profile that is logged out. To check by hand:

    python login_check.py              (every profile in tasks.csv)
    python login_check.py chrome_profile_1
"""
import asyncio
import csv
import json
import sys
from pathlib import Path

from playwright.async_api import async_playwright

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = Path(__file__).resolve().parent
TASKS_CSV = BASE / "tasks.csv"
GET_USER_URL = "https://member.lazada.sg/user/api/getUser"


def profiles_in_tasks() -> list[str]:
    """Profile names used in tasks.csv, in order, without repeats."""
    names = []
    try:
        with open(TASKS_CSV, "r", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                names.append((row.get("profile_name") or "chrome_profile").strip())
    except FileNotFoundError:
        pass
    return list(dict.fromkeys(n for n in names if n))


def logged_in_from_reply(text: str):
    """getUser reply -> True (logged in), False (logged out), None (can't tell)."""
    try:
        body = json.loads(text)
    except ValueError:
        return None
    if not isinstance(body, dict) or body.get("success") is not True:
        return None
    return body.get("module") is not None


async def check_login(profile_name: str) -> tuple:
    """Returns (logged_in, detail). logged_in is True, False, or None when the
    check itself failed (e.g. the profile is already open in another window)."""
    try:
        async with async_playwright() as p:
            ctx = await p.chromium.launch_persistent_context(
                user_data_dir=str(BASE / profile_name),
                headless=True,
                channel="chrome",
                args=["--disable-blink-features=AutomationControlled"],
            )
            try:
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                await page.goto(GET_USER_URL, wait_until="domcontentloaded", timeout=20000)
                text = await page.evaluate("() => document.body ? document.body.innerText : ''")
            finally:
                await ctx.close()
    except Exception as e:
        return None, f"could not open the profile ({str(e).splitlines()[0][:100]})"

    state = logged_in_from_reply(text)
    if state is None:
        return None, f"unexpected reply from Lazada: {text[:80]!r}"
    return state, ""


async def check_profiles(profiles: list[str]) -> dict:
    """{profile: (logged_in, detail)} for every profile, checked in parallel."""
    results = await asyncio.gather(*(check_login(p) for p in profiles))
    return dict(zip(profiles, results))


async def _main():
    profiles = sys.argv[1:] or profiles_in_tasks()
    if not profiles:
        print("No profiles to check (tasks.csv is empty or missing).")
        return
    for name, (ok, detail) in (await check_profiles(profiles)).items():
        if ok is True:
            print(f"  OK          {name}")
        elif ok is False:
            print(f"  LOGGED OUT  {name}   -> run: python login.py {name}")
        else:
            print(f"  UNKNOWN     {name}   ({detail})")


if __name__ == "__main__":
    asyncio.run(_main())
