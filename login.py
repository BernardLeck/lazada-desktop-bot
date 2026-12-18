import asyncio
import sys
import time
from pathlib import Path
from playwright.async_api import async_playwright

if sys.platform == "win32":
    # Without this, the emoji below crash print() when output goes to a file or pipe.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PROFILE_NAME = sys.argv[1] if len(sys.argv) > 1 else "chrome_profile"
# Profiles live next to this script (where the bot looks for them), whatever
# folder you run it from.
PROFILE_DIR = Path(__file__).resolve().parent / PROFILE_NAME

async def main():
    print("\n" + "=" * 50)
    print(f"  Lazada Login Helper - Profile: {PROFILE_NAME}")
    print(f"  Folder: {PROFILE_DIR}")
    print("=" * 50)
    print("  1. A Chrome window will open.")
    print("  2. Log in to your Lazada account (scan QR or type password).")
    print("  3. Once you see your account name on the homepage, come back here.")
    print("=" * 50 + "\n")

    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch_persistent_context(
                user_data_dir=str(PROFILE_DIR),
                headless=False,
                channel="chrome",
                chromium_sandbox=True,  # Playwright turns Chrome's security sandbox off unless asked
                args=["--disable-blink-features=AutomationControlled"]
            )
        except Exception as e:
            if profile_in_use(str(e)):
                print(f"❌ {PROFILE_NAME} is already open in another Chrome window, most likely the bot's.\n"
                      "   Chrome lets only one window use a profile at a time.\n"
                      "   While the bot is running: log in in that buyer window (it shows Lazada's login page).\n"
                      "   Or stop the bot (Ctrl+C) and run this again.\n")
                sys.exit(1)
            raise
        page = browser.pages[0] if browser.pages else await browser.new_page()
        await page.goto("https://www.lazada.sg/")
        
        print("Waiting for you to log in...")
        try:
            input("Press Enter HERE once you are logged in and can see your account > ")
        except (EOFError, KeyboardInterrupt):
            print("\nWaiting 60 seconds for you to log in...")
            await asyncio.sleep(60)

        # --- CRITICAL FIX: PROMOTE SESSION COOKIES TO PERSISTENT ---
        try:
            cookies = await context_cookies(browser)
            far_future = int(time.time()) + 365 * 24 * 3600
            promoted = []
            for c in cookies:
                if c.get("expires", -1) == -1:  # session cookie -> make it persist
                    ss = c.get("sameSite")
                    promoted.append({
                        "name": c["name"], "value": c["value"],
                        "domain": c["domain"], "path": c.get("path", "/"),
                        "expires": far_future,
                        "httpOnly": c.get("httpOnly", False),
                        "secure": c.get("secure", False),
                        "sameSite": ss if ss in ("Strict", "Lax", "None") else "Lax",
                    })
            if promoted:
                await browser.add_cookies(promoted)
                print(f"\n[OK] Promoted {len(promoted)} session cookie(s) to persistent.")
        except Exception as e:
            print(f"\n(Cookie step skipped: {e})")

        await browser.close()
        print(f"\n✅ Session saved for {PROFILE_NAME}! You can now run the bot.\n")

def profile_in_use(error_text: str) -> bool:
    """Chrome exits at once with code 21 ("profile in use") when another
    Chrome already has this profile open; Playwright then reports the browser
    as closed (seen 2026-12-18, with the bot's buyer window open)."""
    return "exitCode=21" in error_text or "has been closed" in error_text


async def context_cookies(context):
    return await context.cookies()

if __name__ == "__main__":
    asyncio.run(main())