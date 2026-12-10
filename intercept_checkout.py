"""
intercept_checkout.py  —  one-time network capture tool

Run this ONCE with a live product that you can actually buy through, then
manually click Buy Now → Checkout → Place Order inside the browser window.
Press Enter when done.  Every relevant API call is saved to api_capture.json.

Usage:
    python intercept_checkout.py <profile_name> <product_url>
    python intercept_checkout.py chrome_profile https://www.lazada.sg/products/...

What to do with the output:
    Open api_capture.json and look at the "api" column in order.
    Compare with the endpoint names hardcoded in request_buyer.py and
    update them if they differ.  You only ever need to run this once.
"""

import asyncio
import json
import sys
from pathlib import Path
from playwright.async_api import async_playwright

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = Path(__file__).resolve().parent
OUT_PATH = BASE / "api_capture.json"

# Any URL containing one of these strings gets captured.
_CAPTURE_PATTERNS = [
    "/api/mtop/request",
    "/cart/api/",
    "/checkout/api/",
    "lazada.sg/api/",
    "checkout.lazada.sg",
    "cart.lazada.sg",
]


def _parse_mtop_api(url_or_body: str) -> str:
    """Extract api= from a query string or a JSON POST body."""
    # Query-string format: ...&api=mtop.xxx&...
    for part in url_or_body.split("&"):
        if part.startswith("api="):
            return part[4:]
    # JSON body format: {"api":"mtop.xxx",...}
    try:
        import json as _json
        obj = _json.loads(url_or_body)
        if isinstance(obj, dict) and obj.get("api"):
            return str(obj["api"])
    except Exception:
        pass
    return ""


async def run():
    if len(sys.argv) < 3:
        print("Usage: python intercept_checkout.py <profile_name> <product_url>")
        print("Example: python intercept_checkout.py chrome_profile https://www.lazada.sg/products/...")
        return

    profile = sys.argv[1]
    url = sys.argv[2]
    captured: list[dict] = []

    async with async_playwright() as p:
        browser = await p.chromium.launch_persistent_context(
            user_data_dir=str(BASE / profile),
            headless=False,
            channel="chrome",
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = browser.pages[0] if browser.pages else await browser.new_page()

        def _should_capture(u: str) -> bool:
            # Capture anything on lazada.sg or its subdomains
            return "lazada.sg" in u and "mmstat.com" not in u and "google.com" not in u and "alipay.com" not in u

        async def on_request(req):
            if not _should_capture(req.url):
                return
            post = req.post_data or ""
            # Try URL query string first; fall back to POST body (m.lazada.sg format)
            api_name = _parse_mtop_api(req.url) or _parse_mtop_api(post)
            entry = {
                "seq": len(captured) + 1,
                "api": api_name,
                "method": req.method,
                "url": req.url,
                "post_data": post,
                "response_ret": None,
                "response_data_keys": [],
            }
            captured.append(entry)
            label = entry["api"] or req.url[:70]
            print(f"  [{entry['seq']:02d}] {req.method} {label}")

        async def on_response(resp):
            if not _should_capture(resp.url):
                return
            for entry in reversed(captured):
                if entry["url"] == resp.url and entry["response_ret"] is None:
                    try:
                        body = await resp.json()
                        entry["response_ret"] = (body.get("ret") or [])[:2]
                        entry["response_data_keys"] = list((body.get("data") or {}).keys())[:20]
                    except Exception:
                        entry["response_ret"] = [f"http_{resp.status}"]
                    break

        page.on("request", on_request)
        page.on("response", on_response)

        await page.goto(url, wait_until="domcontentloaded")

        print(f"\n📡  Intercepting — profile: {profile}")
        print("    Click through  Buy Now → Checkout → Place Order  in the browser.")
        print("    Press Enter HERE when you are done.\n")

        try:
            input("Press Enter to save and exit > ")
        except (EOFError, KeyboardInterrupt):
            print("\nWaiting 60 s for you to finish in the browser...")
            await asyncio.sleep(60)

        # Close browser first so any in-flight requests finish firing
        # before we snapshot the captured list.
        await browser.close()
        await asyncio.sleep(0.5)

        OUT_PATH.write_text(json.dumps(captured, indent=2), encoding="utf-8")

        print(f"\n✅  Saved {len(captured)} calls to {OUT_PATH.name}\n")
        print(f"{'#':>3}  {'API / URL':60}  {'ret'}")
        print("-" * 80)
        for e in captured:
            label = (e["api"] or e["url"])[:60]
            ret = (e["response_ret"] or ["?"])[0]
            print(f"{e['seq']:>3}  {label:60}  {ret}")


if __name__ == "__main__":
    asyncio.run(run())
