import asyncio
import time
import traceback
import datetime
import httpx
import sys
import random
from pathlib import Path
from playwright.async_api import async_playwright
from bot_secrets import load_secrets
import captcha as captcha_mod
from login_check import check_profiles, profiles_in_tasks

if sys.platform == "win32":
    # Without this, the emoji below crash print() when output goes to a file or pipe.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import bot_logger
bot_logger.setup("monitor")
# Imported after the log is set up, so buyer output lands in the monitor's log.
import ledger
import warm_buyer
# CAPTCHA helpers shared with the buyers (one copy, in fast_buyer.py). The radar
# keeps its own slider list and image-grid solver: they differ on purpose.
from fast_buyer import STEALTH_FALLBACK_JS, human_drag_coords, _find_bframe, solve_geetest_capsolver

# Every file is looked up next to this script, whatever folder you start it from.
BASE = Path(__file__).resolve().parent
TASKS_CSV = BASE / "tasks.csv"

# ==========================================
# 1. CONFIGURATION
# ==========================================
# Keys live in secrets.json, not in code (see bot_secrets.py).
_SECRETS = load_secrets()
RADAR_PROXIES = _SECRETS.get("radar_proxies") or {}   # optional, see open_radar()
DISCORD_WEBHOOK_URL = (_SECRETS.get("monitor_discord_webhook_url")
                       or _SECRETS.get("discord_webhook_url") or "")

SGT = datetime.timezone(datetime.timedelta(hours=8))

# Alert (console + Discord) after this many failed checks in a row on one product.
FAIL_ALERT_AFTER = 20
# Alert after this many CAPTCHA rounds in a row that didn't clear.
CAPTCHA_ALERT_AFTER = 3
# While stock lasts, start launcher.py again for the same product at most this
# often (it only runs for tasks without a warm buyer).
LAUNCHER_RESTART_GAP = 20

# Restock windows (SGT). Inside one, the warm buyers are open and ready and the
# radar checks every WINDOW_POLL_SECONDS, or FAST_POLL_SECONDS in its fast part
# (kill zone). Add a line for another daily window. This list is the ONLY place
# they're set.     (start,               end,                 fast start,          fast end)
WINDOWS = [
    (datetime.time(12, 30), datetime.time(15, 30), datetime.time(12, 50), datetime.time(14, 15)),
]
# 3 s, not 1.5 s: Lazada challenges a radar after ~95 checks. At 1.5 s (93
# checks/min) a radar lasted ~1 min after clearing on 2026-12-16, when clearing
# took minutes, and all radars were blind for 19 min. Half the rate = half the
# challenges, for ~0.75 s later detection on average.
FAST_POLL_SECONDS = 3.0
WINDOW_POLL_SECONDS = 10.0
# Outside every window the radar still checks each product this often, so a
# restock at an unusual hour is caught (it's bought through launcher.py, the
# cold path: warm buyers only run inside windows). 0 = don't check outside them.
OFF_WINDOW_POLL_SECONDS = 60

# Radar browsers. They take turns, so each asks Lazada less often, and while
# one clears a CAPTCHA the others keep watching. Lazada gives each browser
# session a budget of roughly 100 checks before challenging it (2026-12-11: each
# of two radars was challenged every 2.1 min like clockwork, the third product
# of a round always the one held), so more radars = each challenged less often
# and far fewer moments when all are blind. New profiles are created on first
# run and need no login or proxy. Use ["radar_profile"] for a single radar.
RADAR_PROFILES = ["radar_profile", "radar_profile_2", "radar_profile_3"]
# A stock check with no answer within this counts as blocked: Lazada's anti-bot
# check can hold the request open forever (seen 2026-12-10).
CHECK_TIMEOUT_SECONDS = 12
# A radar still challenged after a full clearing round (5 tries + reload) waits
# this long before trying again, doubling each time up to the maximum.
RADAR_BACKOFF_SECONDS = 60
RADAR_BACKOFF_MAX_SECONDS = 600
# One status line this often inside a window (10x less often outside);
# stock changes are printed as they happen.
HEARTBEAT_SECONDS = 60

def _now_sgt():
    return datetime.datetime.now(SGT).time()

def is_drop_time():
    t = _now_sgt()
    return any(start <= t <= end for start, end, _, _ in WINDOWS)

def is_kill_zone():
    t = _now_sgt()
    return any(fast_start <= t <= fast_end for _, _, fast_start, fast_end in WINDOWS)

def windows_text():
    return ", ".join(f"{s:%H:%M}-{e:%H:%M} (fast {fs:%H:%M}-{fe:%H:%M})" for s, e, fs, fe in WINDOWS)




_SLIDER_SELECTORS = [
    '[id*="nc_"][id*="n1z"]', '[class*="nc_iconfont"]', '[class*="btn_slide"]',
    '.btn_slide', '[id*="nocaptcha"] [class*="btn"]', '[class*="slider-btn"]'
]

# ==========================================
# SOLVERS
# ==========================================




# ==========================================
# IMAGE GRID CHALLENGE SOLVER
# ==========================================


async def solve_recaptcha_image_challenge(page, task_id: str) -> bool:
    """Solve reCAPTCHA image grid (enterprise + v2). Handles up to 4 rounds."""
    # Wait up to 10s for the bframe to have grid content (use broad selectors)
    bframe, bframe_el = None, None
    for _ in range(10):
        bframe, bframe_el = await _find_bframe(page)
        if bframe:
            try:
                has_content = await bframe.evaluate(
                    "() => document.querySelectorAll('td').length > 0 || "
                    "document.querySelectorAll('table').length > 0"
                )
                if has_content:
                    break
            except Exception as e:
                print(f"  [{task_id}] bframe eval error: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(1)
    else:
        # (It used to print 600 characters of the challenge page here each time:
        # 372 times on 2026-12-16, most of a 743 KB log.)
        urls = [(f.url or "")[:80] for f in page.frames if "recaptcha" in (f.url or "")]
        print(f"  [{task_id}] No grid content in bframe after 10s. Frames: {urls}", flush=True)
        return False

    for attempt in range(4):
        # Re-find each round (bframe can reload between rounds)
        bframe, bframe_el = await _find_bframe(page)
        if not bframe:
            print(f"  [{task_id}] bframe lost on round {attempt+1}", flush=True)
            return False

        try:
            # Get prompt — try multiple selectors for enterprise + v2
            prompt = await bframe.evaluate("""() => {
                const sels = [
                    '.rc-imageselect-desc-no-canonical',
                    '.rc-imageselect-desc',
                    '[class*="imageselect-desc"]',
                    'strong'
                ];
                for (const s of sels) {
                    const el = document.querySelector(s);
                    if (el && el.innerText.trim()) return el.innerText.replace(/\\n/g,' ').trim();
                }
                return '';
            }""") or "Select all matching images"
            print(f"  [{task_id}] Round {attempt+1}: '{prompt}'", flush=True)

            # Grid dimensions
            dims = await bframe.evaluate("""() => {
                const trs = document.querySelectorAll('table tr');
                const tds = trs[0] ? trs[0].querySelectorAll('td') : [];
                return [trs.length || 3, tds.length || 3];
            }""")
            rows, cols = max(1, int(dims[0])), max(1, int(dims[1]))

            # Screenshot the grid (try specific element, fall back to full bframe_el)
            grid_el = (await bframe.query_selector('.rc-imageselect-table') or
                       await bframe.query_selector('table') or
                       await bframe.query_selector('.rc-imageselect-payload'))
            if grid_el:
                image_bytes = await grid_el.screenshot()
            elif bframe_el:
                image_bytes = await bframe_el.screenshot()
            else:
                print(f"  [{task_id}] Nothing to screenshot on round {attempt+1}", flush=True)
                return False

            cells = await captcha_mod.solve_recaptcha_grid(image_bytes, prompt, rows, cols)
            if not cells:
                print(f"  [{task_id}] Grid API no cells (round {attempt+1})", flush=True)
                return False
            print(f"  [{task_id}] Clicking tiles: {cells}", flush=True)

            # Click tiles: element-based first, coordinate fallback second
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
                    # Estimate grid occupies middle 70% of height (title + buttons take ~30%)
                    gx0 = bbox['x'] + 0.05 * bbox['width']
                    gy0 = bbox['y'] + 0.20 * bbox['height']
                    gw  = bbox['width']  * 0.90
                    gh  = bbox['height'] * 0.65
                    for idx in cells:
                        r, c = (idx - 1) // cols, (idx - 1) % cols
                        await page.mouse.click(
                            gx0 + (c + 0.5) * gw / cols,
                            gy0 + (r + 0.5) * gh / rows
                        )
                        await asyncio.sleep(random.uniform(0.4, 0.8))

            await asyncio.sleep(1.5)
            verify = (await bframe.query_selector('#recaptcha-verify-button') or
                      await bframe.query_selector('button[type="submit"]') or
                      await bframe.query_selector('.rc-button-default'))
            if verify:
                await verify.click()
                print(f"  [{task_id}] Clicked VERIFY (round {attempt+1})", flush=True)
            else:
                print(f"  [{task_id}] VERIFY button not found (round {attempt+1})", flush=True)

            await asyncio.sleep(5)
            if not await check_for_captcha(page):
                print(f"  [{task_id}] Captcha cleared after {attempt+1} round(s)!", flush=True)
                return True

            await asyncio.sleep(3)
            print(f"  [{task_id}] New round incoming...", flush=True)

        except Exception as e:
            print(f"  [{task_id}] Error on round {attempt+1}: {type(e).__name__}: {e}", flush=True)
            return False

    print(f"  [{task_id}] Max rounds (4) reached", flush=True)
    return False


# ==========================================
# UNIVERSAL CAPTCHA CLEARER
# ==========================================
async def check_for_captcha(page):
    for sel in _SLIDER_SELECTORS:
        if await page.locator(sel).count() > 0: return True
    if await page.locator("iframe[title*='reCAPTCHA'], iframe[src*='recaptcha/api2/anchor']").count() > 0: return True
    # Lazada wraps the reCAPTCHA in its own modal iframe, so the anchor frame is
    # nested and invisible to the main-frame locator. Scan the full frame tree instead.
    if any("recaptcha" in (f.url or "") and "anchor" in (f.url or "") for f in page.frames):
        return True
    # Lazada's anti-bot dialog loads its challenge from a "punish" URL in a frame.
    if any("_____tmd_____" in (f.url or "") or "/punish" in (f.url or "") for f in page.frames):
        return True
    page_text = await page.evaluate("() => document.body ? document.body.innerText.toLowerCase() : ''")
    if "not a robot" in page_text or "drag the slider" in page_text: return True
    return False

async def handle_monitor_captcha(page, url=None):
    print("  -> Trying the automatic CAPTCHA solvers...", flush=True)
    _sel = ", ".join(_SLIDER_SELECTORS)
    for _ in range(5):
        # 1. Slider: dynamic distance + human movement
        slider = await page.query_selector(_sel)
        if slider:
            print("  -> Solving Slider...", flush=True)
            try:
                calc_dist = await slider.evaluate("""el => {
                    const track = el.closest('.nc_scale') || el.closest('.nc_wrapper') ||
                                  el.closest('[class*="nc_scale"]') || el.closest('[class*="scale"]') ||
                                  el.closest('[class*="slider"]') || el.parentElement;
                    if (!track) return null;
                    const tw = track.getBoundingClientRect().width;
                    const hw = el.getBoundingClientRect().width;
                    return tw > hw ? Math.round(tw - hw) : null;
                }""")
            except:
                calc_dist = None
            if not calc_dist:
                calc_dist = 258
            box = await slider.bounding_box()
            if box:
                sx = box["x"] + box["width"] / 2
                sy = box["y"] + box["height"] / 2
                await human_drag_coords(page, sx, sy, sx + calc_dist)
                await asyncio.sleep(1.5)
                if not await check_for_captcha(page):
                    return True
            # GeeTest fallback when DOM drag didn't clear it
            if await solve_geetest_capsolver(page, "Radar"):
                return True

        # 2. reCAPTCHA — three detection layers, innermost wins:
        #   a) main-frame locator (direct iframe in main DOM)
        #   b) full page.frames scan (catches anchor frame nested inside Lazada's
        #      own modal iframe, which is the common Lazada bot-check structure)
        #   c) main-frame text fallback
        recaptcha_iframe = page.locator("iframe[title*='reCAPTCHA'], iframe[src*='recaptcha/api2/anchor']")
        has_recaptcha = await recaptcha_iframe.count() > 0
        if not has_recaptcha:
            has_recaptcha = any("recaptcha" in (f.url or "") and "anchor" in (f.url or "")
                                for f in page.frames)
        if not has_recaptcha:
            body = await page.evaluate("() => document.body ? document.body.innerText.toLowerCase() : ''")
            has_recaptcha = "not a robot" in body or "check if you are" in body
        if has_recaptcha:
            # Step 1: always try clicking the checkbox first — fastest path when
            # Google's risk score is low enough to pass without a visual challenge.
            print("  -> reCAPTCHA detected. Clicking checkbox...", flush=True)
            for frame in page.frames:
                fu = frame.url or ""
                if "recaptcha" in fu and "anchor" in fu:
                    try:
                        anchor = frame.locator("#recaptcha-anchor")
                        if await anchor.count() > 0:
                            await anchor.click(timeout=5000)
                            await asyncio.sleep(3)
                            if not await check_for_captcha(page):
                                print("  -> reCAPTCHA cleared by checkbox!", flush=True)
                                return True
                            # Checkbox triggered an image challenge — solve it by
                            # clicking the actual tiles via the solver API.
                            print("  -> Image challenge appeared. Solving grid...", flush=True)
                            if await solve_recaptcha_image_challenge(page, "Radar"):
                                await asyncio.sleep(2)
                                if not await check_for_captcha(page):
                                    print("  -> Image challenge cleared!", flush=True)
                                    return True
                                print("  -> Grid solve incomplete. Retrying checkbox...", flush=True)
                                # Don't fall through to slow token API — loop back and
                                # re-click the checkbox (challenge may be expired/reset)
                                continue
                    except Exception as _ce:
                        print(f"  -> Checkbox failed: {_ce}", flush=True)
                    break

        await asyncio.sleep(2)
        if not await check_for_captcha(page):
            return True

    # Fix 3: navigate back to product page instead of reloading
    target = url or page.url
    print("⚠️ Reloading page to reset captcha state...", flush=True)
    await page.goto(target, wait_until="domcontentloaded")
    await asyncio.sleep(12)
    return False

# ==========================================
# LAZADA API LOGIC
# ==========================================
_MTOP_QUERY_JS = r"""async (payload) => {
    const {url, ua} = payload;
    const u = new URL(url);
    const clean = u.origin + u.pathname;
    const uri = u.pathname.replace(/^\/products\//, '').replace(/\.html$/, '');
    const data = { deviceType: 'pc', path: clean, uri: uri, headerParams: JSON.stringify({'user-agent': ua}), cookieParams: '{}', requestParams: '{}' };
    const r = await new Promise((resolve, reject) => {
        const ret = window.lib.mtop.request({api: 'mtop.global.detail.web.getDetailInfo', v: '1.0', data: data, method: 'POST', dataType: 'json', timeout: 8000}, resolve, reject);
        if (ret && typeof ret.then === 'function') ret.then(resolve, reject);
    }).catch(e => ({__rejected: true, ret: (e && e.ret) ? e.ret : [String(e)]}));

    const retStr = Array.isArray(r.ret) ? r.ret.join('|') : String(r.ret || '');
    if (r.__rejected) return {err: retStr || 'rejected'};

    let mod = null;
    try {
        const rawMod = (r.data && r.data.module) ? r.data.module : null;
        mod = (typeof rawMod === 'string') ? JSON.parse(rawMod) : rawMod;
    } catch (e) { return {err: 'parse'}; }
    if (!mod || !mod.skuInfos) return {err: 'no_module'};
    const title = ((mod.product || {}).title || '').slice(0, 140);

    // The task's own variant: the -s<skuId> in its URL. skuInfos is keyed by
    // skuId (plus "0", a copy of the selected one).
    const m = u.pathname.match(/-s(\d+)/);
    const want = m ? m[1] : '';
    const infos = mod.skuInfos;
    const pick = want ? (infos[want] || Object.values(infos).find(v => v && String(v.skuId) === want)) : null;
    const q = pick && pick.quantity && pick.quantity.limit;
    if (q && typeof q.max === 'number') {
        return {max: q.max, in_stock: q.max > 0, variant: true, sku: want, title: title, url: url};
    }

    // Variant not in Lazada's data: whole product, as before.
    let best = 0, sawSku = false;
    for (const k of Object.keys(infos)) {
        const qq = (infos[k] || {}).quantity;
        if (!qq || !qq.limit) continue;
        sawSku = true;
        const mx = qq.limit.max;
        if (typeof mx === 'number' && mx > best) best = mx;
    }
    if (!sawSku) return {err: 'no_sku'};
    return {max: best, in_stock: best > 0, variant: false, sku: want, title: title, url: url};
}"""

async def check_product(page, url, ua):
    """One stock check. Returns a dict whose "state" is in_stock / out (with
    "max", "variant", "title") or error / blocked (with "why")."""
    call = asyncio.ensure_future(page.evaluate(_MTOP_QUERY_JS, {"url": url, "ua": ua}))
    try:
        done, _ = await asyncio.wait({call}, timeout=CHECK_TIMEOUT_SECONDS)
    finally:
        if not call.done():
            # Held (or shutting down): let it finish, or fail when the page
            # reloads, without an "exception never retrieved" in the log.
            call.add_done_callback(lambda f: f.cancelled() or f.exception())
    if not done:
        return {"state": "blocked", "url": url,
                "why": f"no answer within {CHECK_TIMEOUT_SECONDS}s (held by an anti-bot check?)"}
    try:
        res = call.result()
    except Exception as e:
        return {"state": "error", "url": url, "why": str(e).splitlines()[0][:150]}
    if res.get("err"):
        err = str(res["err"])
        return {"state": "blocked" if "TIMEOUT" in err else "error", "url": url, "why": err[:150]}
    res["state"] = "in_stock" if res.get("in_stock") else "out"
    return res

# ==========================================
# ALERTS (so a radar that can't see stock never fails silently)
# ==========================================
async def alert(text):
    """Prints `text` and posts it to the Discord webhook (if one is set)."""
    print(f"\n{text}", flush=True)
    if not DISCORD_WEBHOOK_URL or "YOUR_WEBHOOK" in DISCORD_WEBHOOK_URL:
        return
    try:
        async with httpx.AsyncClient() as client:
            await client.post(DISCORD_WEBHOOK_URL, json={"content": text}, timeout=10)
    except Exception as e:
        print(f"[Discord] Alert not sent: {e}", flush=True)

async def check_buyer_logins():
    """Asks Lazada whether every buyer profile in tasks.csv is still logged in,
    and alerts for any that isn't: a logged-out profile can't buy anything."""
    profiles = profiles_in_tasks()
    if not profiles:
        return
    print(f"\n🔑 Checking that {len(profiles)} buyer profile(s) are logged in...", flush=True)
    results = await check_profiles(profiles)
    for name, (ok, detail) in results.items():
        if ok is False:
            await alert(f"⚠️ Buyer profile {name} is LOGGED OUT of Lazada, so its tasks can't buy. "
                        f"Log in in its buyer window when the restock window opens (it will show "
                        f"Lazada's login page), or stop the bot, run: python login.py {name}, and "
                        f"start the bot again.")
        elif ok is None:
            await alert(f"⚠️ Couldn't check whether buyer profile {name} is logged in: {detail}")
    if all(ok is True for ok, _ in results.values()):
        print(f"✅ All {len(results)} buyer profiles are logged in.", flush=True)

_background_tasks = set()

def background(coro):
    """Runs `coro` without waiting for it (and keeps it alive until done)."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task

async def post_restock(title, url):
    if not DISCORD_WEBHOOK_URL or "YOUR_WEBHOOK" in DISCORD_WEBHOOK_URL:
        return
    try:
        async with httpx.AsyncClient() as client:
            await client.post(DISCORD_WEBHOOK_URL, json={"content": f"🚨 **RESTOCK DETECTED** 🚨\n**Product:** {title}\n**Link:** {url}"}, timeout=10)
    except Exception as e:
        print(f"[Discord] Restock alert not sent: {e}")

class StreakAlert:
    """One alert after `after` failures in a row, and one when it works again."""
    def __init__(self, after):
        self.after, self.count, self.alerted = after, 0, False

    async def failed(self, problem):
        self.count += 1
        if self.count == self.after:
            self.alerted = True
            await alert(f"⚠️ {problem}")

    async def worked(self, recovered):
        if self.alerted:
            await alert(f"✅ {recovered}")
        self.count, self.alerted = 0, False

# ==========================================
# RUNNER
# ==========================================
def ts():
    return datetime.datetime.now(SGT).strftime("%H:%M:%S.%f")[:-3]

async def run_buyer_process(url, skip_profiles=()):
    """Starts launcher.py for `url` (the cold path). `skip_profiles`: profiles a
    warm buyer already holds open, which the launcher must leave alone."""
    print(f"\n🚀 {ts()} Launching buyer for: {url}")
    args = [sys.executable, str(BASE / "launcher.py"), "--auto", "--url", url]
    for prof in skip_profiles:
        args += ["--skip-profile", prof]
    process = await asyncio.create_subprocess_exec(
        *args, cwd=str(BASE), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    while True:
        line = await process.stdout.readline()
        if not line: break
        print(f"  [BUYER] {line.decode('utf-8', errors='replace').strip()}")
    await process.wait()

def limit_reached(row):
    """True when this task row has nothing left to buy (or the ledger can't be read)."""
    try:
        return ledger.bought_qty(row.profile, row.url) + row.qty > row.limit
    except ledger.LedgerUnreadable:
        return True

# ==========================================
# RADAR BROWSERS
# ==========================================
class Radar:
    """One radar browser: a product page used to ask Lazada for stock."""
    def __init__(self, name, ctx, page):
        self.name, self.ctx, self.page = name, ctx, page
        self.ua = ""
        self.fixing = None    # asyncio.Task getting it ready / clearing a CAPTCHA
        self.captchas = 0     # CAPTCHAs met since start (heartbeat)
        self.failed_rounds = 0  # CAPTCHA rounds failed since its last good check (sets the rest)
        self.streak = StreakAlert(CAPTCHA_ALERT_AFTER)

    @property
    def ready(self):
        return self.fixing is None or self.fixing.done()

    def start_fixing(self, url):
        if self.ready:
            self.fixing = asyncio.create_task(get_radar_ready(self, url))


async def open_radar(p, name, first_url):
    # Optional: secrets.json "radar_proxies": {"radar_profile_2": "host:port:user:pass"}.
    # (Lazada budgets checks per browser session, so a proxy isn't needed for that.)
    proxy = warm_buyer.fb.parse_proxy(RADAR_PROXIES.get(name))
    if proxy:
        print(f"📡 {name} uses its own proxy: {warm_buyer.fb._proxy_label(proxy)}.", flush=True)
    ctx = await p.chromium.launch_persistent_context(**warm_buyer.fb.browser_launch_settings(
        name, proxy, ignore_default_args=["--enable-automation"]))
    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
    await page.add_init_script(STEALTH_FALLBACK_JS)
    radar = Radar(name, ctx, page)
    radar.fixing = asyncio.create_task(get_radar_ready(radar, first_url, fresh=True))
    return radar


async def get_radar_ready(radar, url, fresh=False):
    """Clears any CAPTCHA on this radar and waits for Lazada's page script.
    Runs in the background, so the other radar keeps watching meanwhile."""
    while True:
        try:
            if fresh:
                await radar.page.goto(url, wait_until="domcontentloaded")
                await asyncio.sleep(5)
                fresh = False
            while await check_for_captcha(radar.page):
                radar.captchas += 1
                print(f"\n🤖 {ts()} {radar.name}: CAPTCHA. Clearing it while the other radar keeps watching...", flush=True)
                if await handle_monitor_captcha(radar.page, url):
                    await radar.streak.worked(f"Radar {radar.name} is past the CAPTCHA and checking stock again.")
                    break
                await radar.streak.failed(f"Radar {radar.name} is stuck on a CAPTCHA. Please solve it in its window.")
                if await check_for_captcha(radar.page):
                    # Still challenged after a full round and a reload. Clicking
                    # again at once only adds failed challenges (2026-12-16: 371
                    # in 37 min, none passed): give Lazada a rest, longer each time.
                    radar.failed_rounds += 1
                    pause = min(RADAR_BACKOFF_MAX_SECONDS, RADAR_BACKOFF_SECONDS * 2 ** (radar.failed_rounds - 1))
                    print(f"\n💤 {ts()} {radar.name}: still challenged. Trying again in {pause // 60:.0f} min "
                          "(you can solve it in its window meanwhile).", flush=True)
                    waited = 0
                    while waited < pause and await check_for_captcha(radar.page):   # solved by hand? go on
                        await asyncio.sleep(5)
                        waited += 5
            for _ in range(15):
                if await radar.page.evaluate("() => !!(window.lib && window.lib.mtop)"):
                    radar.ua = await radar.page.evaluate("() => navigator.userAgent")
                    return
                await asyncio.sleep(1)
            print(f"\n⚠️ {ts()} {radar.name}: Lazada's page script (lib.mtop) didn't load in 15s. Reloading...", flush=True)
            fresh = True
        except Exception as e:
            print(f"\n⚠️ {ts()} {radar.name}: {str(e).splitlines()[0][:120]}. Retrying in 5s...", flush=True)
            await asyncio.sleep(5)
            fresh = True

# ==========================================
# MAIN MONITOR LOOP
# ==========================================
async def monitor_stock():
    warned = set()

    def split(rows):
        """(restock rows, timed rows); rows with an unreadable value are left out."""
        for r in rows:
            if r.problem and r.key not in warned:
                warned.add(r.key)
                print(f"\n⚠️ {ts()} tasks.csv row {r.task_id}: {r.problem}. This row is NOT used until it's fixed.", flush=True)
        good = [r for r in rows if not r.problem]
        return [r for r in good if not r.timed], [r for r in good if r.timed]

    all_rows = warm_buyer.read_task_rows()
    restock_rows, timed_rows = split(all_rows)
    urls = list(dict.fromkeys(r.url for r in restock_rows))   # the radar watches restock tasks only
    if not restock_rows and not timed_rows:
        print("tasks.csv has no usable tasks.")
        return

    def label(url):
        names = [r.task_id for r in all_rows if r.url == url]
        return "/".join(names) if names else url.split("/products/")[-1][:30]

    def active_rows():
        """Tasks that need a warm buyer right now: restock tasks inside a window,
        timed tasks from TIMED_WARM_MINUTES before their start to TIMED_KEEP_SECONDS after."""
        now = time.time()
        act = list(restock_rows) if is_drop_time() else []
        for r in timed_rows:
            if r.start_at - warm_buyer.TIMED_WARM_MINUTES * 60 <= now <= r.start_at + warm_buyer.TIMED_KEEP_SECONDS:
                act.append(r)
        return act

    def print_tasks():
        if urls:
            print(f"📡 Radar: {len(urls)} products, {len(RADAR_PROFILES)} radar browser(s). "
                  f"Windows (SGT): {windows_text()}. Outside them: "
                  + (f"every {OFF_WINDOW_POLL_SECONDS}s (launcher path)." if OFF_WINDOW_POLL_SECONDS else "not checked."))
        for r in timed_rows:
            cap = f", max ${r.max_price:.2f}" if r.max_price is not None else ", NO max price"
            print(f"⏱️ Timed task {r.task_id} on {r.profile}: {r.start_text}{cap}. "
                  f"Its buyer opens {warm_buyer.TIMED_WARM_MINUTES} min before.")

    print_tasks()
    # With no buyer open yet, nothing holds the profiles, so check their logins now.
    if not active_rows():
        await check_buyer_logins()

    async with async_playwright() as p:
        radars = []

        async def ensure_radars():
            if not urls or radars:
                return
            for name in RADAR_PROFILES:
                try:
                    radars.append(await open_radar(p, name, urls[0]))
                except Exception as e:
                    await alert(f"⚠️ Radar {name} couldn't start ({str(e).splitlines()[0][:120]}).")
            if not radars:
                await alert("⚠️ No radar browser could start. The radar is NOT watching for restocks.")

        await ensure_radars()
        if urls and not radars and not timed_rows:
            return

        last_csv_reload = time.time()
        # url -> asyncio.Task running the launcher for it. Keeping the task here
        # (a) stops a second launcher starting while the first is still buying
        # (same Chrome profiles, risk of a repeat order) and (b) keeps a
        # reference so Python can't garbage-collect the task mid-run.
        buyer_runs = {}
        launcher_started = {}  # url -> time.time() of the last launcher start
        check_streaks = {}  # url -> StreakAlert for failed stock checks
        # Warm buyers: logged-in browsers parked on the products while needed.
        pool = warm_buyer.WarmPool(p, alert)
        stock_seen = set()  # urls in stock right now: one alert per restock, not per poll
        last_stock = {}     # url -> last stock number seen (printed when it changes)
        variant_noted = set()
        turn = 0
        blind_since = None
        ever_checked = False
        beat = {"t": time.time(), "checks": 0}
        was_drop_time = False
        last_active = []    # settings of the rows the pool was last asked to hold
        loop_errors = StreakAlert(5)

        while True:
            drop_time = is_drop_time()
            if time.time() - last_csv_reload > 10:
                new_rows = warm_buyer.read_task_rows()
                if [r.settings for r in new_rows] != [r.settings for r in all_rows]:
                    all_rows = new_rows
                    restock_rows, timed_rows = split(all_rows)
                    urls = list(dict.fromkeys(r.url for r in restock_rows))
                    print(f"\n🔄 {ts()} tasks.csv changed!")
                    print_tasks()
                    await ensure_radars()
                    last_active = None          # re-sync the warm buyers below
                last_csv_reload = time.time()

            # Warm buyers: open what's needed now, close what isn't.
            if drop_time and not was_drop_time:
                print(f"\n🔥 {ts()} Restock window open: warming up buyers in the background...")
            elif was_drop_time and not drop_time:
                print(f"\n🌙 {ts()} Restock window closed.")
            was_drop_time = drop_time
            act = active_rows()
            act_settings = sorted(r.settings for r in act)
            if act_settings != last_active:
                before = {s[0] for s in (last_active or []) if s[5] is not None}
                now_timed = {r.task_id for r in act if r.timed}
                for name in sorted(now_timed - before):
                    r = next(x for x in act if x.task_id == name)
                    print(f"\n⏱️ {ts()} Timed task {name} starts {r.start_text}: opening its buyer now.", flush=True)
                for name in sorted(before - now_timed):
                    print(f"\n⏱️ {ts()} Timed task {name} is over: closing its buyer.", flush=True)
                if act:
                    pool.start_warm_up(act)     # in the background: the radar keeps polling
                elif last_active:
                    print(f"\n🌙 {ts()} No task needs a warm buyer now: closing them...", flush=True)
                    await pool.shutdown()
                last_active = act_settings

            if not urls or not radars or (not drop_time and not OFF_WINDOW_POLL_SECONDS):
                upcoming = sorted((r for r in timed_rows if r.start_at > time.time()), key=lambda r: r.start_at)
                nxt = ""
                if upcoming:
                    left = upcoming[0].start_at - time.time()
                    nxt = f" Next timed task: {upcoming[0].task_id} in {int(left // 3600)}h{int(left % 3600 // 60):02d}m."
                print(f"💤 {ts()} {'No restock tasks to watch.' if not urls else 'Outside the restock windows.'}"
                      f"{nxt} Waiting...   ", end="\r")
                await asyncio.sleep(60 if not timed_rows else 10); continue
            poll_speed = (FAST_POLL_SECONDS if is_kill_zone()
                          else WINDOW_POLL_SECONDS if drop_time else OFF_WINDOW_POLL_SECONDS)

            radar = None
            try:
                # Pick the next radar that isn't busy with a CAPTCHA.
                ready = [r for r in radars if r.ready]
                if not ready:
                    if blind_since is None:
                        blind_since = time.time()
                        print(f"\n⏸️ {ts()} " + ("Every radar is clearing a CAPTCHA: stock isn't being checked right now."
                                                 if ever_checked else "Radar browsers are loading..."), flush=True)
                    await asyncio.sleep(0.5); continue
                if blind_since is not None:
                    print(f"\n▶️ {ts()} " + (f"Checking stock again after {time.time() - blind_since:.0f}s."
                                             if ever_checked else "Radar ready. Checking stock."), flush=True)
                    blind_since = None
                ever_checked = True
                radar = ready[turn % len(ready)]
                turn += 1

                if await check_for_captcha(radar.page):
                    radar.start_fixing(urls[0])
                    continue

                results = await asyncio.gather(*(check_product(radar.page, url, radar.ua) for url in urls))
                beat["checks"] += len(urls)

                # Fire the warm buyers BEFORE anything else this round: on
                # 2026-12-10 two units were gone ~1.4 s after the radar saw them.
                fired_now = {}
                for url, res in zip(urls, results):
                    if res["state"] == "in_stock":
                        fired_now[url] = pool.trigger(url)
                if any(fired_now.values()):
                    await asyncio.sleep(0)      # let the buyers send Buy Now right away

                for url, res in zip(urls, results):
                    streak = check_streaks.setdefault(url, StreakAlert(FAIL_ALERT_AFTER))
                    if res["state"] in ("error", "blocked"):
                        print(f"\n⚠️ {ts()} {radar.name}: check failed for {label(url)}: {res['why']}", flush=True)
                        await streak.failed(f"Radar can't check {url}: {FAIL_ALERT_AFTER} checks in a row "
                                            f"failed. Last error: {res['why']}")
                        continue
                    await streak.worked(f"Radar is checking {url} again.")
                    if url not in variant_noted:
                        variant_noted.add(url)
                        print(f"\n🔎 {ts()} {label(url)}: " + (f"checking your variant (sku {res.get('sku')})."
                              if res.get("variant") else "variant not in Lazada's data, so checking the whole product."))
                    if last_stock.get(url) != res.get("max"):
                        if url in last_stock:
                            print(f"\n📦 {ts()} {label(url)}: stock {last_stock[url]} -> {res.get('max')}", flush=True)
                        last_stock[url] = res.get("max")

                if any(r["state"] in ("in_stock", "out") for r in results):
                    # A real answer. (After a reload the challenge can be gone from
                    # the page yet still block the first check, as on 2026-12-16:
                    # that must not restart the rests at 1 min.)
                    radar.failed_rounds = 0
                if any(r["state"] == "blocked" for r in results) or await check_for_captcha(radar.page):
                    print(f"\n🚨 {ts()} {radar.name} is blocked. Clearing it in the background...", flush=True)
                    radar.start_fixing(urls[0])
                    # Answers it did get this round still count below.

                # No cool-down: the radar keeps watching while buyers work, so a
                # buyer that missed can be fired again while stock lasts.
                for url, res in zip(urls, results):
                    if res["state"] == "out":
                        stock_seen.discard(url)
                        continue
                    if res["state"] != "in_stock":   # check failed: keep what we knew
                        continue
                    first = url not in stock_seen
                    stock_seen.add(url)

                    fired = fired_now.get(url, 0)   # warm buyers were fired at the top of the round
                    url_rows = [r for r in restock_rows if r.url == url]
                    warm = pool.warm_profiles() & {r.profile for r in url_rows}
                    # launcher.py can't enforce a max price, so those rows are warm-only.
                    cold_rows = [r for r in url_rows if r.profile not in warm and r.max_price is None
                                 and not limit_reached(r)]
                    launched = False
                    running = buyer_runs.get(url)
                    if cold_rows and (running is None or running.done()) \
                            and time.time() - launcher_started.get(url, 0) > LAUNCHER_RESTART_GAP:
                        buyer_runs[url] = asyncio.create_task(run_buyer_process(url, skip_profiles=sorted(warm)))
                        launcher_started[url] = time.time()
                        launched = True

                    if first:
                        how = []
                        if fired:
                            how.append(f"{fired} warm buyer(s) fired")
                        if launched:
                            how.append("launcher started for " + ", ".join(sorted({r.profile for r in cold_rows})))
                        print(f"\n🚨 {ts()} RESTOCK DETECTED by {radar.name}: {res.get('title')} -> "
                              f"{'; '.join(how) or 'no buyer free (all busy, paused or done)'}", flush=True)
                        # In the background: setting up the web request took ~0.3 s
                        # and held up the buyers (2026-12-10).
                        background(post_restock(res.get("title"), res.get("url")))
                    elif fired or launched:
                        print(f"\n🔁 {ts()} Still in stock: fired {fired} warm buyer(s) again"
                              + ("; launcher restarted" if launched else ""), flush=True)

                every = HEARTBEAT_SECONDS if drop_time else HEARTBEAT_SECONDS * 10
                if time.time() - beat["t"] >= every:
                    mins = (time.time() - beat["t"]) / 60
                    stock = " | ".join(f"{label(u)} {last_stock.get(u, '?')}" for u in urls)
                    caps = ", ".join(f"{r.name} {r.captchas}" + ("" if r.ready else " (clearing)") for r in radars)
                    where = "fast" if is_kill_zone() else "in window" if drop_time else "outside windows"
                    upcoming = sorted((r for r in timed_rows if r.start_at > time.time()), key=lambda r: r.start_at)
                    nxt = ""
                    if upcoming:
                        left = upcoming[0].start_at - time.time()
                        nxt = f" · next timed: {upcoming[0].task_id} in {int(left // 3600)}h{int(left % 3600 // 60):02d}m"
                    print(f"\n💓 {ts()} radar {where}: {beat['checks'] / mins:.0f} checks/min · stock: {stock} · "
                          f"CAPTCHAs: {caps} · warm buyers: {pool.summary() if pool.rows else 'closed'}{nxt}", flush=True)
                    beat.update(t=time.time(), checks=0)

            except Exception as e:
                # One bad round (e.g. a page navigating mid-check) must not stop the radar.
                print(f"\n⚠️ {ts()} Radar round failed, carrying on: {type(e).__name__}: "
                      f"{str(e).splitlines()[0][:150] if str(e) else ''}", flush=True)
                traceback.print_exc()
                await loop_errors.failed("The radar keeps hitting errors (5 rounds in a row). Check the log.")
                if radar is not None and urls:
                    radar.start_fixing(urls[0])
                await asyncio.sleep(1)
                continue
            await loop_errors.worked("The radar is running normally again.")
            await asyncio.sleep(poll_speed)

def main():
    """Runs the monitor; if it ever crashes, logs why, alerts, and restarts it."""
    while True:
        try:
            asyncio.run(monitor_stock())
            return                      # ended on its own (e.g. no usable tasks)
        except KeyboardInterrupt:
            print("\nStopped (Ctrl+C).")
            return
        except Exception as e:
            traceback.print_exc()
            msg = (f"💥 The monitor crashed ({type(e).__name__}: {str(e).splitlines()[0][:120] if str(e) else ''}). "
                   "Restarting it in 10 s. Details are in the log.")
            print(f"\n{ts()} {msg}", flush=True)
            try:
                asyncio.run(alert(msg))
            except Exception:
                pass
            try:
                time.sleep(10)
            except KeyboardInterrupt:
                print("\nStopped (Ctrl+C).")
                return


if __name__ == "__main__":
    main()