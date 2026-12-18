"""login.py on a profile another Chrome already holds (as when the bot's buyer
window is open, 2026-12-18) says so plainly instead of a Playwright traceback.
Uses a throw-away profile held open by this test; nothing reaches Lazada
(login.py exits before it loads any page)."""
import asyncio, subprocess, sys, tempfile
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
from playwright.async_api import async_playwright
import login

fails = 0
def check(name, cond, extra=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if extra and not cond else ""))
    fails += (not cond)

check("Chrome's 'profile in use' exit is recognised",
      login.profile_in_use("<process did exit: exitCode=21, signal=null>"))
check("Playwright's 'browser has been closed' is recognised",
      login.profile_in_use("TargetClosedError: Target page, context or browser has been closed"))
check("other launch errors are not", not login.profile_in_use("Executable doesn't exist at C:\\chrome.exe"))

async def main():
    prof = Path(tempfile.mkdtemp()) / "held_profile"
    async with async_playwright() as p:
        held = await p.chromium.launch_persistent_context(str(prof), headless=True, channel="chrome")
        try:
            r = await asyncio.to_thread(
                subprocess.run, [sys.executable, "-I", str(PROJECT / "login.py"), str(prof)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
        finally:
            await held.close()
    out = r.stdout + r.stderr
    check("login.py on a profile in use: exits with an error code", r.returncode == 1, r.returncode)
    check("... and says the profile is already open", "already open in another Chrome window" in out, out[-400:])
    check("... with no Python traceback", "Traceback" not in out, out[-400:])

asyncio.run(main())
print("\nFAILURES:", fails)
