import asyncio
import time
import random
import math
import re
import os
import json
import sys
from playwright.async_api import async_playwright, Page
from rich.console import Console
import datetime

from pathlib import Path

import ledger
import notify
from bot_secrets import load_secrets
import captcha as captcha_mod
import bot_logger

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding='utf-8')

console = Console()
bot_logger.setup("fast_buyer")

# Chrome profiles and screenshots live next to this script, whatever folder
# the bot is started from (otherwise a new, logged-out profile gets created).
BASE = Path(__file__).resolve().parent

def screenshot_path(task_id: str, kind: str) -> str:
    return str(BASE / f"{task_id}_{kind}.png")

# ==========================================
# 🛑 SAFE MODE: Set to True to test without buying
# ==========================================
DRY_RUN = False

# Live mode: after Place Order, keep the window open this long so you can scan
# the PayNow QR (or see what went wrong) before the browser closes.
KEEP_OPEN_AFTER_ORDER_SECONDS = 120

# ==========================================
# 🌐 IPROYAL PROXY CONFIGURATION
# ==========================================
# Lives in secrets.json as "fast_buyer_proxies": {"profile_name": "host:port:user:pass"}
PROXIES = load_secrets().get("fast_buyer_proxies") or {}
# Hosts a proxied profile would load DIRECTLY instead of through its proxy.
# Keep this EMPTY: tried 2026-12-10 with Lazada's file servers
# (*.lazcdn.com, *.alicdn.com, *.slatic.net) to win back the ~1 s a proxy costs
# at checkout, and the very first checkout got an anti-bot slider that then
# failed ("error:8qsKDa") — Lazada's anti-bot scripts come from *.alicdn.com and
# seeing them from a different address than the page breaks the check.
PROXY_DIRECT_HOSTS = ""

# ==========================================
# LEDGER (PURCHASE MEMORY)
# ==========================================
# purchases.json in this folder; reading/writing it safely lives in ledger.py.

def check_limit_reached(profile_name, url, limit, qty=1):
    """True when buying `qty` more would take this profile past `limit`.
    An unreadable purchases.json counts as reached: never buy blind."""
    try:
        return ledger.bought_qty(profile_name, url) + qty > limit
    except ledger.LedgerUnreadable as e:
        log_task(profile_name, f"purchases.json is unreadable ({e}). Not buying until it's fixed.", "error")
        return True

def save_purchase(task_id, profile_name, url, qty, status="confirmed"):
    """Records an order. status "unconfirmed" = Place Order was clicked but the
    QR page wasn't seen; it still counts toward the limit so no repeat order."""
    try:
        ledger.append_order({
            "url": url, "name": task_id, "order_id": "", "profile": profile_name,
            "qty": int(qty or 1), "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "source": "fast_buyer", "status": status,
        })
    except Exception as e:
        log_task(task_id, f"Could not write purchases.json ({e}). Add this order to it by hand!", "error")

# ==========================================
# LOGGING
# ==========================================
def log_task(task_id: str, message: str, level: str = "info"):
    timestamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
    color = {"info": "cyan", "success": "green", "error": "red", "warn": "yellow"}.get(level, "cyan")
    console.print(f"[dim]{timestamp}[/dim] | Lazada SG | [bold {color}]{task_id}[/bold {color}] > {message}")
    bot_logger.write_line(f"{timestamp} | Lazada SG | {task_id} > {message}")

# ==========================================
# STEALTH & SELECTORS
# ==========================================
STEALTH_FALLBACK_JS = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'languages', { get: () => ['en-SG', 'en-US', 'en'] });
window.chrome = window.chrome || {};
window.chrome.runtime = window.chrome.runtime || { OnInstalledReason: {}, OnRestartRequiredReason: {}, PlatformArch: {}, PlatformOs: {}, RequestUpdateCheckStatus: {} };
window.chrome.app = { isInstalled: false };
window.chrome.csi = function() {};
window.chrome.loadTimes = function() {};
"""

_SLIDER_SELECTORS = [
    '[id*="nc_"][id*="n1z"]', '[class*="nc_iconfont"]', '[class*="btn_slide"]',
    '.btn_slide', '[id*="nocaptcha"] [class*="btn"]', '[class*="slider-btn"]',
    '[class*="slide-btn"]', '[class*="drag-btn"]', '[class*="slider"][role="button"]'
]

_RECAPTCHA_PARAMS_JS = r"""
() => {
    const el = document.querySelector('[data-sitekey]');
    if (el) return { version: 2, siteKey: el.getAttribute('data-sitekey') };
    for (const s of document.querySelectorAll('script')) {
        const t = s.textContent || '';
        const m = t.match(/sitekey['":\s]+['"]([^'"]{20,})['"]/);
        if (m) return { version: 2, siteKey: m[1] };
    }
    const fr = document.querySelector('iframe[src*="recaptcha"]');
    if (fr) {
        const m = (fr.src || '').match(/[?&]k=([^&]+)/);
        if (m) return { version: 2, siteKey: m[1] };
    }
    return null;
}
"""

_GEETEST_PARAMS_JS = r"""
() => {
    const btn = document.querySelector('[captchaId]');
    if (btn) return { version: 4, captchaId: btn.getAttribute('captchaId') };
    for (const s of document.querySelectorAll('script')) {
        const t = s.textContent || '';
        const gt = (t.match(/['"]gt['"]\s*:\s*['"]([a-f0-9]{32})['"]/) || [])[1];
        const ch = (t.match(/['"]challenge['"]\s*:\s*['"]([a-z0-9_]{32,})['"]/) || [])[1];
        if (gt && ch) return { version: 3, gt, challenge: ch };
    }
    return null;
}
"""

# ==========================================
# HUMAN MOUSE MOVEMENTS
# ==========================================
async def human_drag_coords(page: Page, start_x: float, start_y: float, end_x: float) -> None:
    distance = end_x - start_x
    sy = start_y
    approach_x = start_x - random.uniform(40, 120)
    approach_y = sy - random.uniform(20, 60)
    await page.mouse.move(approach_x, approach_y, steps=random.randint(6, 12))
    await asyncio.sleep(random.uniform(0.05, 0.1))
    
    await page.mouse.move(start_x + random.uniform(-2, 2), sy + random.uniform(-2, 2), steps=random.randint(4, 7))
    await asyncio.sleep(random.uniform(0.08, 0.15))
    
    await page.mouse.down()
    await asyncio.sleep(random.uniform(0.05, 0.1))
    
    total_steps = random.randint(30, 45)
    total_duration = random.uniform(0.5, 0.8)
    step_delay = total_duration / total_steps
    
    target = distance + random.uniform(5, 10)
    wobble_amp = random.uniform(2, 4)
    
    for i in range(total_steps):
        t = i / total_steps
        eased = 3 * (1 - t)**2 * t * 0.2 + 3 * (1 - t) * t**2 * 0.9 + t**3
        x = start_x + target * eased
        y = sy + math.sin(t * math.pi) * wobble_amp + random.uniform(-1, 1)
        await page.mouse.move(x, y)
        await asyncio.sleep(step_delay * random.uniform(0.8, 1.2))
        
    await asyncio.sleep(random.uniform(0.08, 0.15))
    await page.mouse.up()

async def human_click_at(page: Page, x: float, y: float):
    sx = x + random.uniform(-150, 150)
    sy = y + random.uniform(80, 150)
    cx = (sx + x) / 2 + random.uniform(-40, 40)
    cy = (sy + y) / 2 + random.uniform(-40, 40)
    
    await page.mouse.move(sx, sy)
    steps = random.randint(15, 25)
    for i in range(1, steps + 1):
        t = 1 - (1 - i / steps) ** 2
        px = (1 - t) ** 2 * sx + 2 * (1 - t) * t * cx + t ** 2 * x
        py = (1 - t) ** 2 * sy + 2 * (1 - t) * t * cy + t ** 2 * y
        await page.mouse.move(px, py)
        await asyncio.sleep(random.uniform(0.01, 0.03))
        
    await asyncio.sleep(random.uniform(0.1, 0.2))
    await page.mouse.down()
    await asyncio.sleep(random.uniform(0.05, 0.1))
    await page.mouse.up()

# ==========================================
# THE SOLVERS
# ==========================================
async def solve_slider_dom(page: Page, task_id: str) -> bool:
    log_task(task_id, "Attempting DOM slider solve...", "warn")
    _sel = ", ".join(_SLIDER_SELECTORS)
    slider = await page.query_selector(_sel)
    
    if not slider:
        log_task(task_id, "Slider element not found.", "error")
        return False
        
    try:
        calc_dist = await slider.evaluate("""el => {
            const track = el.closest('.nc_scale') || el.closest('.nc_wrapper') || el.closest('[class*="nc_scale"]') || el.closest('[class*="scale"]') || el.closest('[class*="slider"]') || el.parentElement;
            if (!track) return null;
            const tw = track.getBoundingClientRect().width;
            const hw = el.getBoundingClientRect().width;
            return tw > hw ? Math.round(tw - hw) : null;
        }""")
    except: calc_dist = None
        
    if not calc_dist: calc_dist = 258
        
    box = await slider.bounding_box()
    if not box: return False
        
    start_x = box["x"] + box["width"] / 2
    start_y = box["y"] + box["height"] / 2
    
    log_task(task_id, f"Dragging slider {calc_dist}px...")
    await human_drag_coords(page, start_x, start_y, start_x + calc_dist)
    await asyncio.sleep(1.5)
    
    if "punish" not in page.url and await page.locator(_sel).count() == 0:
        log_task(task_id, "Slider cleared!", "success")
        return True
    return False

async def solve_capsolver(page: Page, task_id: str) -> bool:
    log_task(task_id, f"Solving reCAPTCHA via {captcha_mod.PROVIDER}...", "warn")
    try:
        sitekey = None
        for frame in page.frames:
            try:
                params = await frame.evaluate(_RECAPTCHA_PARAMS_JS)
                if params and params.get("siteKey"):
                    sitekey = params["siteKey"]
                    break
            except: pass
        if not sitekey:
            log_task(task_id, "Could not find sitekey.", "error")
            return False
        token = await captcha_mod.solve_recaptcha_v2(page.url, sitekey)
        if not token:
            return False
        log_task(task_id, "CAPTCHA solved! Injecting...", "success")
        await page.evaluate("""(token) => {
            const ta = document.getElementById('g-recaptcha-response');
            if (ta) { ta.value = token; ta.style.display = 'block'; }
            if (typeof ___grecaptcha_cfg !== 'undefined') {
                Object.values(___grecaptcha_cfg.clients).forEach(c => { if (c.callback) c.callback(token); });
            }
        }""", token)
        await asyncio.sleep(2)
        return True
    except Exception as e:
        log_task(task_id, f"reCAPTCHA solver error: {e}", "error")
    return False

async def solve_geetest_capsolver(page: Page, task_id: str) -> bool:
    log_task(task_id, f"Solving GeeTest via {captcha_mod.PROVIDER}...", "warn")
    try:
        params = await page.evaluate(_GEETEST_PARAMS_JS)
        if not params:
            return False
        sol = await captcha_mod.solve_geetest(page.url, params)
        if not sol:
            return False
        log_task(task_id, "GeeTest solved! Injecting...", "success")
        await page.evaluate("""(sol) => {
            ['validate','seccode','challenge'].forEach(k => {
                document.querySelectorAll(`input[name="geetest_${k}"]`).forEach(i => { i.value = sol[k] || ''; });
            });
            if (window.geetest_callback) window.geetest_callback(sol);
        }""", sol)
        await asyncio.sleep(1)
        return True
    except Exception as e:
        log_task(task_id, f"GeeTest solver error: {e}", "error")
    return False

# ==========================================
# THE MASTER CAPTCHA HANDLER
# ==========================================
async def _find_bframe(page: Page):
    bframe, bframe_el = None, None
    for frame in page.frames:
        if "recaptcha" in (frame.url or "") and "bframe" in (frame.url or ""):
            bframe = frame
            break
    for frame in [page.main_frame] + list(page.frames):
        try:
            el = await frame.query_selector('iframe[src*="bframe"]')
            if el:
                bframe_el = el
                break
        except:
            pass
    return bframe, bframe_el


async def _recaptcha_still_showing(page: Page) -> bool:
    if any("recaptcha" in (f.url or "") and "anchor" in (f.url or "") for f in page.frames):
        return True
    if await page.locator("iframe[title*='reCAPTCHA'], iframe[src*='recaptcha']").count() > 0:
        return True
    return False


async def solve_recaptcha_image_challenge(page: Page, task_id: str) -> bool:
    grid_found = False
    for _ in range(10):
        bframe, bframe_el = await _find_bframe(page)
        if bframe:
            try:
                has_content = await bframe.evaluate(
                    "() => document.querySelectorAll('td').length > 0 || "
                    "document.querySelectorAll('table').length > 0"
                )
                if has_content:
                    grid_found = True
                    break
            except Exception as e:
                log_task(task_id, f"bframe eval error: {type(e).__name__}: {e}", "error")
        await asyncio.sleep(1)

    if not grid_found:
        if bframe:
            try:
                html = await bframe.content()
                log_task(task_id, f"bframe HTML (no grid): {html[:400]}", "error")
            except:
                pass
        return False

    for attempt in range(4):
        bframe, bframe_el = await _find_bframe(page)
        if not bframe:
            return False
        try:
            prompt = await bframe.evaluate("""() => {
                const sels = ['.rc-imageselect-desc-no-canonical', '.rc-imageselect-desc',
                              '[class*="imageselect-desc"]', 'strong'];
                for (const s of sels) {
                    const el = document.querySelector(s);
                    if (el && el.innerText.trim()) return el.innerText.replace(/\\n/g,' ').trim();
                }
                return '';
            }""") or "Select all matching images"
            log_task(task_id, f"Grid round {attempt+1}: '{prompt}'", "warn")

            dims = await bframe.evaluate("""() => {
                const trs = document.querySelectorAll('table tr');
                const tds = trs[0] ? trs[0].querySelectorAll('td') : [];
                return [trs.length || 3, tds.length || 3];
            }""")
            rows, cols = max(1, int(dims[0])), max(1, int(dims[1]))

            grid_el = (await bframe.query_selector('.rc-imageselect-table') or
                       await bframe.query_selector('table') or
                       await bframe.query_selector('.rc-imageselect-payload'))
            if grid_el:
                image_bytes = await grid_el.screenshot()
            elif bframe_el:
                image_bytes = await bframe_el.screenshot()
            else:
                return False

            cells = await captcha_mod.solve_recaptcha_grid(image_bytes, prompt, rows, cols)
            if not cells:
                log_task(task_id, "Grid solver returned no cells.", "error")
                return False

            tiles = (await bframe.query_selector_all('.rc-imageselect-table td') or
                     await bframe.query_selector_all('table td') or
                     await bframe.query_selector_all('td'))
            if tiles:
                for idx in cells:
                    if 1 <= idx <= len(tiles):
                        await tiles[idx - 1].click()
                        await asyncio.sleep(random.uniform(0.4, 0.8))
            elif bframe_el:
                bbox = await bframe_el.bounding_box()
                if bbox:
                    gx0 = bbox['x'] + 0.05 * bbox['width']
                    gy0 = bbox['y'] + 0.20 * bbox['height']
                    gw  = bbox['width'] * 0.90
                    gh  = bbox['height'] * 0.65
                    for idx in cells:
                        r, c = (idx - 1) // cols, (idx - 1) % cols
                        await page.mouse.click(gx0 + (c + 0.5) * gw / cols,
                                               gy0 + (r + 0.5) * gh / rows)
                        await asyncio.sleep(random.uniform(0.4, 0.8))

            await asyncio.sleep(1.5)
            verify = (await bframe.query_selector('#recaptcha-verify-button') or
                      await bframe.query_selector('button[type="submit"]') or
                      await bframe.query_selector('.rc-button-default'))
            if verify:
                await verify.click()

            await asyncio.sleep(5)
            if not await _recaptcha_still_showing(page):
                log_task(task_id, "Image grid solved!", "success")
                return True
            await asyncio.sleep(3)
        except Exception as e:
            log_task(task_id, f"Grid round {attempt+1} error: {type(e).__name__}: {e}", "error")
            return False
    return False


async def handle_captcha(page: Page, task_id: str) -> bool:
    # 1. Check for Slider
    if await page.locator(", ".join(_SLIDER_SELECTORS)).count() > 0 or "punish" in page.url:
        if await solve_slider_dom(page, task_id): return True
        if await solve_geetest_capsolver(page, task_id): return True

    # 2. Check for reCAPTCHA Checkbox
    has_recaptcha = (
        await page.locator("iframe[title*='reCAPTCHA'], iframe[src*='recaptcha/api2/anchor']").count() > 0
        or any("recaptcha" in (f.url or "") and "anchor" in (f.url or "") for f in page.frames)
    )
    if has_recaptcha:
        log_task(task_id, "Found reCAPTCHA checkbox. Attempting human click...", "warn")
        try:
            clicked = False
            for frame in page.frames:
                if "recaptcha" in (frame.url or "") and "anchor" in (frame.url or ""):
                    anchor = await frame.query_selector("#recaptcha-anchor, .recaptcha-checkbox")
                    if anchor:
                        box = await anchor.bounding_box()
                        if box:
                            await human_click_at(page, box["x"] + box["width"]/2, box["y"] + box["height"]/2)
                            clicked = True
                            break
            if not clicked:
                await page.locator("iframe[title*='reCAPTCHA']").first.content_frame().locator(
                    "#recaptcha-anchor, .recaptcha-checkbox").click(timeout=3000)

            await asyncio.sleep(3.0)

            bframe, _ = await _find_bframe(page)
            if bframe:
                log_task(task_id, "Image grid appeared. Solving...", "warn")
                return await solve_recaptcha_image_challenge(page, task_id)
            else:
                log_task(task_id, "Checkbox cleared instantly!", "success")
                return True
        except Exception as e:
            log_task(task_id, f"Checkbox click error: {str(e)[:80]}", "error")

    # 3. Direct image grid fallback (grid loaded without checkbox)
    bframe, _ = await _find_bframe(page)
    if bframe:
        return await solve_recaptcha_image_challenge(page, task_id)

    return False

# ==========================================
# WAITING FOR THE PAGE INSTEAD OF FIXED SLEEPS
# ==========================================
_PRODUCT_PAGE_READY_JS = """() => {
    const t = document.body ? document.body.innerText.toLowerCase() : '';
    return t.includes('buy now') || t.includes('sold out') || t.includes('out of stock')
        || t.includes('set reminder')
        || !!document.querySelector('iframe[src*="recaptcha"], [id*="nc_"], [class*="btn_slide"]');
}"""

async def click_and_wait_for_update(page: Page, locator, task_id: str) -> None:
    """Clicks a checkout option and waits for the checkout update it sends
    (POST /checkout/api/async). If no update starts within 0.5 s, the option
    was already in place. Raises if the click itself fails."""
    started, finished = asyncio.Event(), asyncio.Event()
    def on_request(req):
        if "/checkout/api/async" in req.url:
            started.set()
    def on_done(req):
        if "/checkout/api/async" in req.url:
            finished.set()
    page.on("request", on_request)
    page.on("requestfinished", on_done)
    page.on("requestfailed", on_done)
    try:
        await locator.click(timeout=3000)
        try:
            await asyncio.wait_for(started.wait(), 0.5)
        except asyncio.TimeoutError:
            return
        try:
            await asyncio.wait_for(finished.wait(), 5)
        except asyncio.TimeoutError:
            log_task(task_id, "Checkout update still running after 5 s; carrying on.", "warn")
    finally:
        page.remove_listener("request", on_request)
        page.remove_listener("requestfinished", on_done)
        page.remove_listener("requestfailed", on_done)

# ==========================================
# OPENING A PROFILE (shared with warm_buyer.py)
# ==========================================
def parse_proxy(text):
    """secrets.json proxy -> Playwright proxy settings, or None if empty / unreadable.
         'host:port:user:pass'  proxy with a password
         'host:port'            IP-whitelisted proxy (no password; your home
                                address is allowed in the proxy provider's dashboard)"""
    parts = str(text or "").strip().split(":")
    if not all(parts) or len(parts) not in (2, 4) or not parts[1].isdigit():
        return None
    proxy = {"server": f"http://{parts[0]}:{parts[1]}"}
    if len(parts) == 4:
        proxy.update(username=parts[2], password=parts[3])
    if PROXY_DIRECT_HOSTS:
        proxy["bypass"] = PROXY_DIRECT_HOSTS
    return proxy

def _proxy_label(proxy_config) -> str:
    host = proxy_config["server"].split("//")[1].split(":")[0]
    if "username" not in proxy_config:
        return f"{host} (IP-whitelisted, real Chrome)"
    return f"{host} (password, {'real Chrome' if PROXIED_PROFILES_USE_CHROME else 'Chromium'})"

async def launch_profile(p, profile_name: str, log_as: str = "System"):
    """Opens a profile's own browser window: with its proxy from secrets.json
    when it has one. Returns the persistent context."""
    proxy_config = parse_proxy(PROXIES.get(profile_name))
    if proxy_config:
        log_task(log_as, f"Proxy: {_proxy_label(proxy_config)}", "info")
    return await p.chromium.launch_persistent_context(**browser_launch_settings(profile_name, proxy_config))

# Profiles whose proxy needs a PASSWORD run in bundled Chromium: real Chrome
# does NOT reliably send the proxy's username/password. A one-at-a-time test
# worked (2026-12-11), but on 2026-12-15 14:11 all three warm buyers failed in
# Chrome with ERR_INVALID_AUTH_CREDENTIALS while the same proxies accepted the
# login outside the browser. (Downside of Chromium: Lazada's slider failed
# there even when solved by hand.) IP-whitelisted proxies ("host:port", no
# password) and profiles without a proxy always use real Chrome.
PROXIED_PROFILES_USE_CHROME = False

def browser_launch_settings(user_data_dir_name: str, proxy_config=None, **extra) -> dict:
    """launch_persistent_context() settings shared by buyers and radars."""
    settings = dict(
        user_data_dir=str(BASE / user_data_dir_name),
        headless=False,
        chromium_sandbox=True,   # Playwright turns Chrome's security sandbox off unless asked
        args=["--disable-blink-features=AutomationControlled"],
        **extra,
    )
    if proxy_config:
        settings["proxy"] = proxy_config
    # Real Chrome unless the proxy needs a password (Chrome doesn't reliably send it).
    needs_password = bool(proxy_config) and "username" in proxy_config
    if not needs_password or PROXIED_PROFILES_USE_CHROME:
        settings["channel"] = "chrome"
    return settings

# ==========================================
# CORE EXECUTION ENGINE
# ==========================================
async def execute_buy(task_id: str, profile_name: str, url: str, qty: int, limit: int):
    if check_limit_reached(profile_name, url, limit, qty):
        log_task(task_id, f"Profile '{profile_name}' would go past its limit of {limit}. Skipping.", "warn")
        return

    log_task(task_id, f"Launching profile: {profile_name}")
    order_attempted = False  # True once Place Order was clicked / the QR page seen
    recorded = False         # True once this attempt is in purchases.json

    async with async_playwright() as p:
        try:
            browser = await launch_profile(p, profile_name, log_as=task_id)
            page = browser.pages[0] if browser.pages else await browser.new_page()
            await page.add_init_script(STEALTH_FALLBACK_JS)
            
            log_task(task_id, "Navigating to product...")
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            # Wait until the page shows its buy button, a sold-out notice or a
            # CAPTCHA (about 1 s), instead of a fixed 2 s.
            try:
                await page.wait_for_function(_PRODUCT_PAGE_READY_JS, polling=100, timeout=8000)
            except Exception:
                pass
            
            # Close login popup
            try:
                close_btn = page.locator(".next-dialog-close, [class*='login'] [class*='close']").first
                if await close_btn.is_visible(timeout=2000):
                    await close_btn.click()
                    await asyncio.sleep(0.5)
            except: pass
            
            # Loop to ensure CAPTCHA is cleared
            for _ in range(10):
                has_blocker = False
                if await page.locator("iframe[title*='reCAPTCHA']").count() > 0: has_blocker = True
                elif await page.locator(", ".join(_SLIDER_SELECTORS)).count() > 0: has_blocker = True
                
                if not has_blocker: break
                await handle_captcha(page, task_id)
                await asyncio.sleep(1)

            page_text = await page.evaluate("() => document.body.innerText.toLowerCase()")
            if "set reminder" in page_text or "sold out" in page_text or "out of stock" in page_text:
                log_task(task_id, "Item is SOLD OUT.", "error")
                return

            # Safe Quantity Selection
            try:
                qty_input = page.locator("input.next-input[type='text'], .quantity-input input").first
                if await qty_input.count() > 0:
                    await qty_input.click()
                    await qty_input.fill(str(qty))
                    await page.keyboard.press("Enter")
                    await asyncio.sleep(0.3)
            except: pass

            log_task(task_id, "Clicking Buy Now...")
            try:
                await page.get_by_text("Buy Now", exact=False).first.click(timeout=8000)
            except:
                if await handle_captcha(page, task_id):
                    await page.get_by_text("Buy Now", exact=False).first.click(timeout=8000)
                else:
                    log_task(task_id, "Could not click 'Buy Now'.", "error"); return

            # Up to 0.8 s for checkout to open; if it hasn't, a second Buy Now
            # (variant / quantity popup) may need a click, as before.
            t_end = time.monotonic() + 0.8
            while time.monotonic() < t_end and "checkout" not in page.url:
                await asyncio.sleep(0.05)
            if "checkout" not in page.url:
                try:
                    btns = page.get_by_text("Buy Now", exact=False)
                    if await btns.count() > 1:
                        await btns.nth(1).click(timeout=3000)
                except: pass

            log_task(task_id, "Waiting for Checkout URL...")
            t_end = time.time() + 30
            while time.time() < t_end:
                if "checkout" in page.url: break
                await handle_captcha(page, task_id)
                await asyncio.sleep(0.1)
            
            if "checkout" not in page.url:
                log_task(task_id, "Timeout waiting for checkout URL", "error"); return

            # Select PayNow. No fallback: clicking "some other radio button" can
            # pick a different delivery option or payment method.
            log_task(task_id, "Selecting PayNow...")
            paynow_selected = False
            try:
                # Waits for the checkout update the click triggers (~0.4 s)
                # instead of a fixed 1 s, so Place Order never races it.
                await click_and_wait_for_update(page, page.get_by_text("PayNow Transfer", exact=False).first, task_id)
                paynow_selected = True
            except Exception:
                pass

            if DRY_RUN:
                if not paynow_selected:
                    log_task(task_id, "Could not select PayNow. A live run would stop here.", "warn")
                log_task(task_id, "🛑 [DRY RUN] Reached Checkout! Stopping before Place Order.", "warn")
                await page.screenshot(path=screenshot_path(task_id, "DRYRUN_checkout"))
                await asyncio.sleep(2)
                return

            if not paynow_selected:
                log_task(task_id, "Could not select PayNow. NOT placing the order.", "error")
                await page.screenshot(path=screenshot_path(task_id, "no_paynow"))
                return

            # Traffic Retry Loop
            log_task(task_id, "At Checkout! Clicking Place Order...")
            place_clicked = False
            t_end = time.time() + 15
            while time.time() < t_end:
                try:
                    await page.get_by_text("Place Order", exact=False).first.click(timeout=2000)
                    place_clicked = True
                    order_attempted = True
                    await asyncio.sleep(1)
                    
                    page_text = await page.evaluate("() => document.body.innerText.toLowerCase()")
                    if "try again" in page_text or "high traffic" in page_text or "busy" in page_text:
                        log_task(task_id, "⚠️ High traffic. Tapping Try Again...", "warn")
                        try: await page.get_by_text("Try Again", exact=False).first.click(timeout=1000)
                        except: pass
                        await asyncio.sleep(0.35) 
                        continue
                    else:
                        break 
                except: break
            
            if place_clicked:
                log_task(task_id, "Place Order clicked! Waiting for QR...", "success")
            else:
                log_task(task_id, "Could not click Place Order. Checking the page anyway...", "warn")

            qr_found = False
            t_end = time.time() + 20
            while time.time() < t_end:
                try:
                    page_text = await page.evaluate("() => document.body ? document.body.innerText.toLowerCase() : ''")
                except Exception:
                    page_text = ""  # page is mid-navigation; look again next second
                if "complete payment" in page_text or "save qr" in page_text or "payment amount" in page_text:
                    qr_found = True; break

                if await handle_captcha(page, task_id):
                    log_task(task_id, "Captcha solved after Place Order...", "success")

                await asyncio.sleep(0.25)
            
            if qr_found:
                order_attempted = True
                log_task(task_id, "ORDER PLACED! QR code is on screen.", "success")
                save_purchase(task_id, profile_name, url, qty, status="confirmed")
                await notify.order_placed(task_id, profile_name, url, qty, source="browser")
                recorded = True
            elif place_clicked:
                log_task(task_id, "Place Order was clicked but no QR page within 20s. Counting it as bought "
                                  "so no repeat order is placed. Check My Orders; if there is no order, "
                                  "delete this entry from purchases.json.", "warn")
                save_purchase(task_id, profile_name, url, qty, status="unconfirmed")
                recorded = True
            else:
                log_task(task_id, "No order placed.", "error")

            await page.screenshot(path=screenshot_path(task_id, "QR"))

        except Exception as e:
            log_task(task_id, f"FAILED: {str(e)[:100]}", "error")
            if order_attempted and not recorded:
                log_task(task_id, "Place Order had already been clicked. Counting it as bought (unconfirmed). "
                                  "Check My Orders.", "warn")
                save_purchase(task_id, profile_name, url, qty, status="unconfirmed")
                recorded = True
            try: await page.screenshot(path=screenshot_path(task_id, "error"))
            except: pass
        finally:
            try:
                # Wait BEFORE closing, so the PayNow QR / result stays on screen.
                if order_attempted and not DRY_RUN:
                    log_task(task_id, f"Keeping this window open {KEEP_OPEN_AFTER_ORDER_SECONDS}s "
                                      "so you can pay or check the order...", "info")
                    await asyncio.sleep(KEEP_OPEN_AFTER_ORDER_SECONDS)
            finally:
                if 'browser' in locals():
                    try: await browser.close()
                    except: pass