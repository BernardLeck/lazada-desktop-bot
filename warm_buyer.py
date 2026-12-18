"""
warm_buyer.py  —  buyers that are ready BEFORE the drop

monitor.py starts a WarmPool when the restock window opens:
  * one browser per buyer profile (same profile, proxy and settings as
    fast_buyer.py), login checked through that browser's own session;
  * one tab per tasks.csv row, parked on the product page; the profile's
    first tab does a practice checkout first (Buy Now only — it never places
    an order). One per profile is enough: after it the tab reloads the product
    page, so what the practice warms up (login and anti-bot cookies, a cleared
    CAPTCHA, open connections) is the browser's, shared by all its tabs;
  * a check every 10 minutes that the profile is still logged in.

On a restock signal from the radar, each ready tab:
  1. does Buy Now: the same form POST to checkout.lazada.sg/shipping that
     Lazada's button sends, from the product page;
  2. as soon as the checkout page has its data (window.__initData__), sends
     Place Order as an XHR from inside that page. Lazada's anti-bot script
     hooks XHR on that page and adds its bx-ua / bx-umidtoken headers, exactly
     as for the real button (checked 2026-12-10 with the request intercepted).
     Measured: about 1.2-1.5 s from signal to Place Order sent;
  3. tries again a few times while no order is placed (sold out, high traffic,
     CAPTCHA...), gently: Lazada answered a second checkout 1 s after a
     "sold out" with an anti-bot challenge (2026-12-10). The radar fires the
     task again (after REFIRE_GAP_SECONDS) for as long as it still sees stock.

CAPTCHAs: fast_buyer's automatic solvers get CAPTCHA_AUTO_SECONDS; after that
the window is brought to the front and ONE Discord alert asks you to solve it
there. Parked tabs are checked every 30 s, so a CAPTCHA that pops up before the
drop is reported before the drop. Every wait has a time limit.

Rows whose browser couldn't be opened are left to launcher.py (the old path).
A profile found logged out keeps its window open on Lazada's login page: log in
there and its tasks become ready again within 30 s.

TIMED TASKS (flash sales): a tasks.csv row with a start_time (Singapore time,
e.g. 2026-12-12 00:00:00) is never fired by the radar. Its buyer is opened
TIMED_WARM_MINUTES before, and Buy Now fires at start_time on LAZADA's clock
(clock.py), then retries fast for the first seconds. It fires once.
max_price (optional, any row): the most you'll pay in total, delivery
included. A checkout showing more (e.g. the flash price isn't live yet) is not
ordered: the buyer tries again. Rows with a start_time or max_price are only
bought by warm buyers; launcher.py skips them.
"""
import asyncio
import csv
import datetime
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

import clock
import fast_buyer as fb
import ledger
import notify
import request_buyer as rb
from login_check import GET_USER_URL, logged_in_from_reply

BASE = Path(__file__).resolve().parent
TASKS_CSV = BASE / "tasks.csv"

BUY_WINDOW_SECONDS = 30        # after a restock signal, keep trying this long...
MAX_ATTEMPTS = 6               # ...but at most this many checkouts per signal
RETRY_DELAY_SECONDS = 2.0      # after "sold out" / odd page / CAPTCHA
RETRY_DELAY_FAST_SECONDS = 0.5 # after Lazada refused Place Order (e.g. high traffic)
REFIRE_GAP_SECONDS = 5         # after a signal with no order, wait this long before the next
CHECKOUT_TIMEOUT_SECONDS = 15  # Buy Now -> checkout page with data
PLACE_ORDER_TIMEOUT_SECONDS = 35
CAPTCHA_AUTO_SECONDS = 20      # automatic solvers' share; then you're asked
CAPTCHA_PARK_WAIT_SECONDS = 120  # while warming: how long to wait for a CAPTCHA to be solved
LOGIN_RECHECK_MINUTES = 10     # logged-in profiles
LOGGED_OUT_RECHECK_SECONDS = 30
PRACTICE_CHECKOUT = True       # Buy Now once per profile while warming (never Place Order)
LOGIN_PAGE_URL = "https://member.lazada.sg/user/login"

# Timed tasks
TIMED_WARM_MINUTES = 3         # open the buyer this long before start_time
TIMED_KEEP_SECONDS = 180       # keep it open this long after start_time
TIMED_FIRE_OFFSET_SECONDS = 0.0  # fire Buy Now this long after start (negative = early)
TIMED_LATE_OK_SECONDS = 60     # started late (e.g. monitor began after start_time)? still fire within this
TIMED_WINDOW_SECONDS = 30      # keep trying this long after firing...
TIMED_MAX_ATTEMPTS = 12        # ...at most this many checkouts
TIMED_FAST_ATTEMPTS = 6        # the first few retries come quickly:
TIMED_FAST_DELAY_SECONDS = 0.3 # the sale may open a moment after start_time
SGT = datetime.timezone(datetime.timedelta(hours=8))
_TIME_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M")

# Buy Now exactly as the product page's button does it: a form POST.
_SUBMIT_BUY_NOW_JS = """(bp) => {
    window.__wbMarker = 1;   // gone once the browser is on the next page
    const f = document.createElement('form');
    f.method = 'POST';
    f.action = 'https://checkout.lazada.sg/shipping?spm=a2o42.pdp_revamp.main_page.bottom_bar_main_button';
    f.style.display = 'none';
    const i = document.createElement('input');
    i.type = 'hidden'; i.name = 'buyParams'; i.value = bp;
    f.appendChild(i);
    (document.body || document.documentElement).appendChild(f);
    HTMLFormElement.prototype.submit.call(f);
    return true;
}"""

_PROBE_JS = """() => ({
    marker: !!window.__wbMarker,
    url: location.href,
    init: !!window.__initData__,
    baxia: !!window.baxiaCommon,
    rs: document.readyState,
    text: document.body ? document.body.innerText.slice(0, 400) : ''
})"""

# Place Order as the checkout page's own code sends it (axios = XHR, so the
# anti-bot hook on XHR applies). Result lands in window.__wbPO.
_START_PLACE_ORDER_JS = """(payload) => {
    if (location.hostname !== 'checkout.lazada.sg') return false;
    window.__wbPO = {done: false};
    const fin = (o) => { window.__wbPO = Object.assign({done: true}, o); };
    const x = new XMLHttpRequest();
    x.open('POST', '/placeOrder', true);
    x.setRequestHeader('Content-Type', 'application/json;charset=UTF-8');
    x.setRequestHeader('Accept', 'application/json, text/plain, */*');
    x.timeout = 30000;
    x.onload = () => fin({status: x.status, text: x.responseText});
    x.onerror = () => fin({status: 0, text: '', error: 'network error'});
    x.ontimeout = () => fin({status: 0, text: '', error: 'timeout'});
    x.send(payload);
    return true;
}"""


@dataclass(eq=False)
class Row:
    """One tasks.csv row."""
    task_id: str
    profile: str
    url: str
    qty: int = 1
    limit: int = 1
    page: object = None
    state: str = "new"       # new, ready, buying, paused (logged out), done, failed, removed
    task: object = None      # asyncio.Task of a running buy
    placed_at: float = 0.0
    next_fire_at: float = 0.0  # monotonic time before which a signal is ignored
    captcha_alerted: bool = False
    start_at: object = None    # timed task: epoch seconds, Lazada time (None = restock task)
    max_price: object = None   # most to pay in total (None = no limit)
    problem: str = ""          # a tasks.csv value that couldn't be read: row isn't used
    fire_task: object = None   # timed task: asyncio.Task waiting for start_at
    last_reason: str = ""      # why the last attempt didn't order (for the summary alert)

    @property
    def key(self):
        return (self.task_id, self.profile, self.url)

    @property
    def settings(self):
        return (self.task_id, self.profile, self.url, self.qty, self.limit, self.start_at, self.max_price)

    @property
    def timed(self):
        return self.start_at is not None

    @property
    def start_text(self):
        if not self.timed:
            return ""
        return datetime.datetime.fromtimestamp(self.start_at, SGT).strftime("%d %b %H:%M:%S SGT")


def parse_start_time(text: str):
    """'2026-12-12 00:00:00' (Singapore time) -> epoch seconds. None if empty;
    raises ValueError if it can't be read."""
    text = (text or "").strip()
    if not text:
        return None
    for fmt in _TIME_FORMATS:
        try:
            return datetime.datetime.strptime(text, fmt).replace(tzinfo=SGT).timestamp()
        except ValueError:
            continue
    raise ValueError(f"start_time {text!r} isn't like 2026-12-12 00:00:00")


def parse_price(text):
    """'$12.50' / 'S$1,234.00' / '12.5' -> 12.5. None if empty; ValueError if unreadable."""
    text = str(text or "").strip()
    if not text:
        return None
    m = re.search(r"\d[\d,]*(?:\.\d+)?", text)
    if not m:
        raise ValueError(f"price {text!r} isn't a number")
    return float(m.group(0).replace(",", ""))


def checkout_total(module: dict):
    """The total Lazada shows on a checkout page (delivery included), or None."""
    for c in (module.get("data") or {}).values():
        if isinstance(c, dict) and c.get("tag") == "orderTotal":
            try:
                return parse_price(((c.get("fields") or {}).get("payment") or {}).get("pay"))
            except ValueError:
                return None
    return None


def checkout_titles(module: dict) -> str:
    return ", ".join(str((c.get("fields") or {}).get("title") or "")[:80]
                     for c in (module.get("data") or {}).values()
                     if isinstance(c, dict) and c.get("tag") == "item")


@dataclass(eq=False)
class Profile:
    name: str
    ctx: object = None
    logged_in: object = None  # True / False / None (unknown)
    last_check: float = 0.0
    alerted: bool = False     # "logged out" alert already sent
    opening: bool = False     # browser being launched right now
    practiced: bool = False   # a practice Buy Now worked in this browser (and login)


def read_task_rows() -> list:
    """tasks.csv rows, read the same way launcher.py reads them."""
    rows = []
    try:
        with open(TASKS_CSV, "r", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                url = (r.get("url") or "").strip()
                if not url:
                    continue
                q = (r.get("quantity") or "").strip()
                lim = (r.get("limit") or "").strip()
                row = Row(task_id=(r.get("task_id") or "Task ?").strip(),
                          profile=(r.get("profile_name") or "chrome_profile").strip(),
                          url=url,
                          qty=int(q) if q.isdigit() else 1,
                          limit=int(lim) if lim.isdigit() else 1)
                try:
                    row.start_at = parse_start_time(r.get("start_time"))
                    row.max_price = parse_price(r.get("max_price"))
                except ValueError as e:
                    row.problem = str(e)   # not used: a typo must not turn into a different task
                rows.append(row)
    except FileNotFoundError:
        pass
    return rows


async def _has_captcha(page) -> bool:
    """Any CAPTCHA on the page: a punish page, a reCAPTCHA, a slider — also
    the anti-bot slider dialog Lazada opens over a product page in a frame."""
    try:
        if "punish" in page.url or "_____tmd_____" in page.url:
            return True
        for f in page.frames:
            fu = f.url or ""
            if "punish" in fu or "_____tmd_____" in fu or ("recaptcha" in fu and "anchor" in fu):
                return True
        if await page.locator("iframe[title*='reCAPTCHA'], iframe[src*='recaptcha/api2/anchor']").count() > 0:
            return True
        return await page.locator(", ".join(fb._SLIDER_SELECTORS)).count() > 0
    except Exception:
        return False


async def _auto_solve(page, label: str, seconds: float) -> bool:
    """fast_buyer's automatic solvers, for at most `seconds`. True when clear."""
    async def loop():
        while await _has_captcha(page):
            await fb.handle_captcha(page, label)
            await asyncio.sleep(1)
    try:
        await asyncio.wait_for(loop(), timeout=max(1.0, seconds))
    except asyncio.TimeoutError:
        pass
    except Exception as e:
        fb.log_task(label, f"CAPTCHA solver error: {str(e)[:100]}", "warn")
    return not await _has_captcha(page)


def _ms(t0: float) -> str:
    return f"{(time.perf_counter() - t0) * 1000:.0f} ms"


class WarmPool:
    def __init__(self, playwright, alert):
        """`alert`: async function(text) that prints and posts to Discord."""
        self.p = playwright
        self.alert = alert
        self.profiles: dict = {}
        self.rows: dict = {}
        self._keepalive = None
        self._warm_lock = asyncio.Lock()
        self._warm_task = None
        self.offset = 0.0           # your PC's clock minus Lazada's (clock.py)
        self.offset_known = False

    # ---------------------------------------------------------------- asked by monitor.py
    def warm_profiles(self) -> set:
        """Profiles whose browser this pool holds open (launcher.py can't use them)."""
        return {name for name, pr in self.profiles.items() if pr.ctx is not None or pr.opening}

    def trigger(self, url: str) -> int:
        """Restock signal: start buying on every ready restock row for `url`
        (timed rows fire at their own time, never on a signal). Returns how many started."""
        started = 0
        now = time.monotonic()
        for r in list(self.rows.values()):
            if r.url == url and not r.timed and r.state == "ready" and now >= r.next_fire_at:
                r.state = "buying"
                r.task = asyncio.create_task(self._buy(r))
                started += 1
        return started

    def start_warm_up(self, rows: list) -> None:
        """warm_up() in the background, so the radar keeps polling meanwhile.
        Profiles being opened already count as warm, so launcher.py leaves them alone."""
        async def run():
            try:
                await self.warm_up(rows)
            except Exception as e:
                await self.alert(f"⚠️ Warming the buyers failed: {str(e)[:150]}")
        self._warm_task = asyncio.create_task(run())

    async def _get_past_captcha(self, r: Row, seconds: float, where: str) -> bool:
        """Automatic solvers first; if the CAPTCHA is still there, bring the
        window up, alert once, and wait for it to be solved by hand — all
        within `seconds`. True when the page is clear."""
        if not await _has_captcha(r.page):
            r.captcha_alerted = False
            return True
        deadline = time.monotonic() + seconds
        if await _auto_solve(r.page, r.task_id, min(CAPTCHA_AUTO_SECONDS, seconds)):
            r.captcha_alerted = False
            return True
        await self._ask_for_help(r, where)
        while time.monotonic() < deadline:
            await asyncio.sleep(1)
            if not await _has_captcha(r.page):
                fb.log_task(r.task_id, "CAPTCHA cleared.", "success")
                r.captcha_alerted = False
                return True
        return False

    async def _ask_for_help(self, r: Row, where: str) -> None:
        try:
            await r.page.bring_to_front()
        except Exception:
            pass
        if not r.captcha_alerted:
            r.captcha_alerted = True
            await self.alert(f"⚠️ {r.task_id}: Lazada is showing a CAPTCHA in the {r.profile} window ({where}). "
                             "Please solve it there — this task can't buy until it's cleared.")

    def summary(self) -> str:
        counts = {}
        for r in self.rows.values():
            if r.state != "removed":
                counts[r.state] = counts.get(r.state, 0) + 1
        return ", ".join(f"{n} {s}" for s, n in sorted(counts.items())) or "no tasks"

    # ---------------------------------------------------------------- warming
    async def warm_up(self, rows: list) -> None:
        """Makes the pool match `rows` (tasks.csv): opens what's new, drops
        what's gone. Safe to call again whenever tasks.csv changes."""
        async with self._warm_lock:
            await self._sync_rows(rows)

    async def _sync_rows(self, rows: list) -> None:
        wanted = {r.key: r for r in rows}
        for key, old in list(self.rows.items()):
            if key not in wanted and old.state not in ("removed", "buying"):
                old.state = "removed"
                await self._close_page(old)
        fresh = []
        for key, new in wanted.items():
            old = self.rows.get(key)
            if old is not None and old.state not in ("removed", "failed"):
                old.qty, old.limit, old.max_price = new.qty, new.limit, new.max_price
                if old.start_at != new.start_at:          # start time edited: re-arm
                    old.start_at = new.start_at
                    self._cancel_fire(old)
                    if old.state == "done" and old.timed:
                        old.state = "ready"
            else:
                self.rows[key] = new
                fresh.append(new)
        if any(r.timed for r in wanted.values()):
            await self.refresh_clock()
        if fresh:
            by_profile = {}
            for r in fresh:
                by_profile.setdefault(r.profile, []).append(r)
            fb.log_task("Warm", f"Warming {len(fresh)} task(s) on {len(by_profile)} profile(s)...")
            await asyncio.gather(*(self._warm_profile(name, rs) for name, rs in by_profile.items()))
            fb.log_task("Warm", f"Warm buyers: {self.summary()}", "success")
        await self._close_unused_profiles()
        for r in self.rows.values():
            if r.timed and r.state not in ("removed", "done") and r.fire_task is None:
                r.fire_task = asyncio.create_task(self._fire_at(r))
        if self._keepalive is None or self._keepalive.done():
            self._keepalive = asyncio.create_task(self._keepalive_loop())

    async def _close_unused_profiles(self) -> None:
        """A profile with no task left (e.g. a timed task's moment has passed) closes."""
        for name, pr in list(self.profiles.items()):
            if pr.ctx is None or pr.opening:
                continue
            mine = [r for r in self.rows.values() if r.profile == name and r.state != "removed"]
            if mine:
                continue
            fb.log_task(name, "No tasks left on this profile. Closing its browser.")
            try:
                await pr.ctx.close()
            except Exception:
                pass
            del self.profiles[name]

    # ---------------------------------------------------------------- timed tasks
    async def refresh_clock(self) -> None:
        """Measures your PC's clock against Lazada's (clock.py)."""
        res = await clock.measure_offset()
        if res is None:
            if not self.offset_known:
                fb.log_task("Clock", "Couldn't read Lazada's clock; using this PC's clock as it is.", "warn")
            return
        self.offset, rtt = res
        self.offset_known = True
        fb.log_task("Clock", f"This PC's clock is {abs(self.offset):.3f}s "
                             f"{'ahead of' if self.offset >= 0 else 'behind'} Lazada's (measured in {rtt*1000:.0f} ms).")

    def _cancel_fire(self, r: Row) -> None:
        if r.fire_task is not None and not r.fire_task.done():
            r.fire_task.cancel()
        r.fire_task = None

    async def _fire_at(self, r: Row) -> None:
        """Waits for the row's start time on Lazada's clock, then buys."""
        try:
            fire_server = r.start_at + TIMED_FIRE_OFFSET_SECONDS
            late = (time.time() - self.offset) - fire_server
            if late > TIMED_LATE_OK_SECONDS:
                r.state = "done"
                await self.alert(f"⚠️ Timed task {r.task_id}: its start ({r.start_text}) passed {late:.0f}s ago "
                                 "before its buyer was ready, so it wasn't fired.")
                return
            refreshed = False
            while True:
                left = fire_server - (time.time() - self.offset)
                if left <= 0:
                    break
                if not refreshed and left < 60:           # re-measure the clock just before
                    refreshed = True
                    await self.refresh_clock()
                    continue
                await asyncio.sleep(min(left, 30) if left > 1 else left)
            if r.state != "ready":
                await self.alert(f"⚠️ Timed task {r.task_id} couldn't fire at {r.start_text}: its buyer is "
                                 f"{r.state} (not ready). Check its window.")
                if r.state not in ("buying", "removed"):
                    r.state = "done"
                return
            fb.log_task(r.task_id, f"Start time {r.start_text} reached on Lazada's clock: buying now.", "success")
            r.state = "buying"
            r.task = asyncio.create_task(self._buy(r))
        except asyncio.CancelledError:
            raise

    async def _warm_profile(self, name: str, rows: list) -> None:
        pr = self.profiles.get(name)
        try:
            if pr is None or pr.ctx is None:
                pr = Profile(name, opening=True)
                self.profiles[name] = pr
                fb.log_task(name, "Opening browser for warm buyer...")
                try:
                    pr.ctx = await fb.launch_profile(self.p, name, log_as=name)
                finally:
                    pr.opening = False
                await pr.ctx.add_init_script(fb.STEALTH_FALLBACK_JS)
            for r in rows:
                r.state = "new"
            await self._check_login(pr, announce=True)
            if pr.logged_in is False:
                return   # rows are paused; they resume once the profile logs in
            for r in rows:
                await self._park(pr, r, practice=PRACTICE_CHECKOUT)
        except Exception as e:
            for r in rows:
                r.state = "failed"
            if pr is not None and pr.ctx is not None:
                try:
                    await pr.ctx.close()
                except Exception:
                    pass
                pr.ctx = None
            await self.alert(f"⚠️ Warm buyer for {name} couldn't start ({str(e).splitlines()[0][:120]}). "
                             "Its tasks will use the old launcher path.")

    async def _fetch_login_state(self, pr: Profile):
        """Asks Lazada through this browser's own cookies (no tab is opened).
        True / False, or None when it can't tell."""
        try:
            resp = await pr.ctx.request.get(GET_USER_URL, timeout=15000)
            return logged_in_from_reply(await resp.text())
        except Exception as e:
            fb.log_task(pr.name, f"Login check failed: {str(e)[:80]}", "warn")
            return None

    async def _check_login(self, pr: Profile, announce: bool = False) -> None:
        state = await self._fetch_login_state(pr)
        pr.last_check = time.monotonic()
        if state is False:
            await self._mark_logged_out(pr)
        elif state is True:
            was_out = pr.logged_in is False
            pr.logged_in = True
            if was_out:
                fb.log_task(pr.name, "Logged in. Getting its tasks ready...", "success")
                for r in [x for x in self.rows.values() if x.profile == pr.name and x.state == "paused"]:
                    await self._park(pr, r, practice=PRACTICE_CHECKOUT)
        elif announce:
            fb.log_task(pr.name, "Couldn't tell whether this profile is logged in; warming anyway.", "warn")

    async def _mark_logged_out(self, pr: Profile) -> None:
        """Pauses the profile's idle tasks, alerts once, and opens Lazada's
        login page in its window. The keep-alive resumes them after login."""
        pr.logged_in = False
        pr.practiced = False      # a new login is a new session: practise again
        rows = [r for r in self.rows.values() if r.profile == pr.name and r.state != "removed"]
        for r in rows:
            if r.state in ("new", "ready"):
                r.state = "paused"
        if not pr.alerted:
            pr.alerted = True
            # Not "run login.py": the bot holds this profile open, so a second
            # Chrome on it exits at once (code 21, "profile in use"; 2026-12-18).
            await self.alert(f"⚠️ Warm buyer {pr.name} is LOGGED OUT of Lazada, so its tasks can't buy. "
                             f"Log in in its window, which now shows Lazada's login page; its tasks "
                             f"resume within {LOGGED_OUT_RECHECK_SECONDS}s of logging in. (Don't run "
                             f"login.py while the bot is running: the bot has this profile open.)")
            await self._show_login_page(pr, rows)

    async def _show_login_page(self, pr: Profile, rows: list) -> None:
        try:
            page = await self._page_for(pr, rows[0]) if rows else (pr.ctx.pages[0] if pr.ctx.pages else await pr.ctx.new_page())
            await page.goto(LOGIN_PAGE_URL, wait_until="domcontentloaded", timeout=20000)
            await page.bring_to_front()
        except Exception:
            pass

    async def _page_for(self, pr: Profile, r: Row):
        if r.page is not None and not r.page.is_closed():
            return r.page
        used = {id(x.page) for x in self.rows.values() if x.page is not None and x is not r}
        spare = [pg for pg in pr.ctx.pages if not pg.is_closed() and id(pg) not in used]
        r.page = spare[0] if spare else await pr.ctx.new_page()
        return r.page

    async def _park(self, pr: Profile, r: Row, practice: bool) -> None:
        """Puts the row's tab on its product page, ready for a signal."""
        page = await self._page_for(pr, r)
        await page.goto(r.url, wait_until="domcontentloaded", timeout=30000)
        await self._get_past_captcha(r, CAPTCHA_PARK_WAIT_SECONDS, "while warming up")
        if practice and not pr.practiced:
            t0 = time.perf_counter()
            res = await self._open_checkout(r, from_product_page=True)
            kind = res["kind"]
            if kind == "logged_out":
                r.state = "paused"
                await self._mark_logged_out(pr)
                return
            if kind == "ok":
                note = "checkout works and the item is buyable right now"
            elif kind == "unavailable":
                note = f"checkout works; item not buyable yet ({res['reason'][:80]})"
            elif kind == "challenge":
                note = "got a CAPTCHA (clearing it now, before the drop)"
            else:
                note = f"unexpected reply: {res['reason'][:100]}"
            fb.log_task(r.task_id, f"Practice Buy Now in {_ms(t0)}: {note}",
                        "success" if kind in ("ok", "unavailable") else "warn")
            # Worked: the profile's other tabs skip it. (After a CAPTCHA or an
            # odd reply the next tab practises again, to check it's cleared.)
            pr.practiced = kind in ("ok", "unavailable")
            if kind == "challenge":
                await self._get_past_captcha(r, CAPTCHA_PARK_WAIT_SECONDS, "practice checkout")
            await page.goto(r.url, wait_until="domcontentloaded", timeout=30000)
            await self._get_past_captcha(r, CAPTCHA_PARK_WAIT_SECONDS, "while warming up")
        if self._limit_reached(r):
            r.state = "done"
            fb.log_task(r.task_id, f"Already bought {r.limit} for {r.profile}; nothing more to buy.", "warn")
            return
        r.state = "ready"
        pr.alerted = False
        fb.log_task(r.task_id, f"Ready on {r.profile}, parked on the product page.", "success")

    async def _close_page(self, r: Row) -> None:
        self._cancel_fire(r)
        if r.page is not None:
            try:
                await r.page.close()
            except Exception:
                pass
            r.page = None

    def _limit_reached(self, r: Row) -> bool:
        try:
            return ledger.bought_qty(r.profile, r.url) + r.qty > r.limit
        except ledger.LedgerUnreadable:
            return True   # never buy blind; _buy says why

    # ---------------------------------------------------------------- keep-alive
    async def _keepalive_loop(self) -> None:
        while True:
            await asyncio.sleep(LOGGED_OUT_RECHECK_SECONDS)
            for pr in list(self.profiles.values()):
                if pr.ctx is None:
                    continue
                due = (LOGGED_OUT_RECHECK_SECONDS if pr.logged_in is False
                       else LOGIN_RECHECK_MINUTES * 60)
                if time.monotonic() - pr.last_check < due:
                    continue
                if any(r.state == "buying" for r in self.rows.values() if r.profile == pr.name):
                    continue
                try:
                    await self._check_login(pr)
                except Exception as e:
                    fb.log_task(pr.name, f"Keep-alive error: {str(e)[:100]}", "warn")
            # A CAPTCHA that pops up over a parked tab is reported now, not at the drop.
            for r in list(self.rows.values()):
                if r.state != "ready" or r.page is None or r.page.is_closed():
                    continue
                if await _has_captcha(r.page):
                    await self._ask_for_help(r, "on the parked product page")
                elif r.captcha_alerted:
                    r.captcha_alerted = False
                    fb.log_task(r.task_id, "The CAPTCHA on the parked page is gone.", "success")

    # ---------------------------------------------------------------- buying
    async def _open_checkout(self, r: Row, from_product_page: bool = False) -> dict:
        """Buy Now from the row's tab; waits for the checkout page and reads it.
        Returns request_buyer's classification (kind ok / unavailable /
        logged_out / challenge / unknown); "module" is set when kind is ok."""
        page = r.page
        item_id, sku_id = rb._extract_ids_from_url(r.url)
        if not item_id:
            return {"kind": "unknown", "reason": "can't read itemId/skuId from the task URL"}
        if not from_product_page and "/products/" not in page.url:
            # Back to the product page first, so Buy Now comes from where the
            # real button is. Never with the Back button: going back to a
            # checkout page re-sends its Buy Now POST (seen in testing).
            await page.goto(r.url, wait_until="commit", timeout=15000)
        buy_params = json.dumps({"items": [{"itemId": item_id, "skuId": sku_id,
                                            "quantity": r.qty, "attributes": None}]},
                                separators=(",", ":"))
        await page.evaluate(_SUBMIT_BUY_NOW_JS, buy_params)

        deadline = time.monotonic() + CHECKOUT_TIMEOUT_SECONDS
        parsed_at = None
        while time.monotonic() < deadline:
            try:
                probe = await page.evaluate(_PROBE_JS)
            except Exception:
                await asyncio.sleep(0.02)   # mid-navigation
                continue
            if probe["marker"]:
                await asyncio.sleep(0.02)   # still the old page
                continue
            url = probe["url"]
            if probe["init"]:
                early = rb.classify_before_data(url, "")
                if early:
                    return early
                try:
                    init = json.loads(await page.evaluate("() => JSON.stringify(window.__initData__)"))
                except Exception:
                    await asyncio.sleep(0.02)
                    continue
                res = rb.classify_checkout_data(init)
                res["baxia"] = probe["baxia"]
                return res
            early = rb.classify_before_data(url, probe["text"])
            if early and early["kind"] in ("logged_out", "challenge"):
                return early
            if probe["rs"] != "loading":
                parsed_at = parsed_at or time.monotonic()
                if time.monotonic() - parsed_at > 0.5:   # page done, still no checkout data
                    if early:
                        return early
                    try:
                        return rb.classify_checkout_page(url, await page.content())
                    except Exception:
                        pass
            await asyncio.sleep(0.02)
        return {"kind": "unknown", "reason": f"checkout page didn't load within {CHECKOUT_TIMEOUT_SECONDS}s"}

    async def _buy(self, r: Row) -> None:
        """Runs on a restock signal, or at a timed task's start time.
        Never leaves the row in 'buying'. A timed task fires only once."""
        timed = r.timed
        t_signal = time.perf_counter()
        deadline = time.monotonic() + (TIMED_WINDOW_SECONDS if timed else BUY_WINDOW_SECONDS)
        max_attempts = TIMED_MAX_ATTEMPTS if timed else MAX_ATTEMPTS
        saved_kinds = set()
        attempts = 0
        r.last_reason = ""
        if not timed:
            fb.log_task(r.task_id, "Restock signal: buying...", "success")
        try:
            while attempts < max_attempts and time.monotonic() < deadline:
                attempts += 1
                try:
                    if ledger.bought_qty(r.profile, r.url) + r.qty > r.limit:
                        fb.log_task(r.task_id, f"Limit of {r.limit} reached for {r.profile}. Done.", "warn")
                        r.state = "done"
                        return
                except ledger.LedgerUnreadable as e:
                    r.state = "failed"
                    await self.alert(f"⚠️ {r.task_id}: purchases.json is unreadable ({e}). Not buying until it's fixed.")
                    return
                try:
                    outcome = await self._attempt(r, attempts, saved_kinds, t_signal, deadline)
                except Exception as e:
                    # _attempt handles everything after Place Order is sent, so
                    # an error here happened before it: no order exists.
                    fb.log_task(r.task_id, f"Attempt {attempts} error: {str(e).splitlines()[0][:120]}", "warn")
                    outcome = "retry"
                    if r.page is None or r.page.is_closed():
                        pr = self.profiles.get(r.profile)
                        if pr is None or pr.ctx is None:
                            r.state = "failed"
                            return
                        await self._page_for(pr, r)
                if outcome in ("placed", "unclear", "dry_run"):
                    r.state = "done"
                    return
                if outcome == "logged_out":
                    r.state = "paused"
                    pr = self.profiles.get(r.profile)
                    if pr is not None:
                        await self._mark_logged_out(pr)
                    return
                if outcome == "stuck":    # CAPTCHA not solved in time
                    break
                if outcome == "sold_out" and not timed:
                    # Retrying a sold-out item only invites anti-bot checks (seen
                    # 2026-12-10). The radar fires again if stock really returns.
                    fb.log_task(r.task_id, "Sold out. Not retrying: the radar will fire again if stock returns.", "warn")
                    break
                if timed and attempts < TIMED_FAST_ATTEMPTS:
                    delay = TIMED_FAST_DELAY_SECONDS   # the sale may open a moment late
                elif outcome == "retry_fast":
                    delay = RETRY_DELAY_FAST_SECONDS
                else:
                    delay = RETRY_DELAY_SECONDS
                await asyncio.sleep(delay)
            if timed:
                r.state = "done"
                await self.alert(f"⏱️ Timed task {r.task_id}: no order after {attempts} attempt(s) "
                                 f"in {_ms(t_signal)}. Last: {r.last_reason or 'unknown'}.")
                return
            fb.log_task(r.task_id, f"No order after {attempts} attempt(s) in {_ms(t_signal)}. "
                                   "Back on the product page, ready for the next signal.", "warn")
            try:
                await r.page.goto(r.url, wait_until="domcontentloaded", timeout=30000)
            except Exception:
                pass
            r.next_fire_at = time.monotonic() + REFIRE_GAP_SECONDS
            r.state = "ready"
        finally:
            if r.state == "buying":   # an unexpected error escaped
                r.next_fire_at = time.monotonic() + REFIRE_GAP_SECONDS
                r.state = "done" if timed else "ready"

    async def _attempt(self, r: Row, n: int, saved_kinds: set, t_signal: float, deadline: float) -> str:
        """One Buy Now + Place Order. Returns placed / unclear / dry_run /
        logged_out / retry / retry_fast / stuck."""
        t0 = time.perf_counter()
        res = await self._open_checkout(r)
        kind = res["kind"]
        if kind != "ok":
            saved = ""
            if kind not in saved_kinds:          # keep one page of each kind per signal
                saved_kinds.add(kind)
                try:
                    saved = f" Page saved: {rb._save_debug(r.task_id, f'warm_checkout_{kind}', await r.page.content())}"
                except Exception:
                    pass
            fb.log_task(r.task_id, f"Attempt {n}: checkout not ready ({kind}): {res['reason'][:140]}.{saved}",
                        "error" if kind == "logged_out" else "warn")
            r.last_reason = f"checkout not ready ({kind}): {res['reason'][:100]}"
            if kind == "challenge":
                left = deadline - time.monotonic()
                if left <= 1 or not await self._get_past_captcha(r, left, "during a restock"):
                    return "stuck"
            if kind == "unavailable":
                return "sold_out"
            return "logged_out" if kind == "logged_out" else "retry"

        total = checkout_total(res["module"])
        title = checkout_titles(res["module"])
        total_text = f"${total:.2f}" if total is not None else "unknown"
        fb.log_task(r.task_id, f"Attempt {n}: checkout ready in {_ms(t0)} "
                               f"({_ms(t_signal)} since the {'start' if r.timed else 'signal'}), "
                               f"total {total_text}.", "success")

        # Never pay more than the task allows (e.g. a flash price not live yet).
        if r.max_price is not None:
            if total is None:
                r.last_reason = "couldn't read the checkout total, so the max price can't be checked"
                fb.log_task(r.task_id, f"Not ordering: {r.last_reason}.", "warn")
                return "retry"
            if total > r.max_price + 1e-9:
                r.last_reason = f"total {total_text} is above your max ${r.max_price:.2f}"
                fb.log_task(r.task_id, f"Not ordering: {r.last_reason} (the sale price may not be live yet).", "warn")
                return "retry_fast"

        payload = json.dumps(rb.build_place_order_body(res["module"]), separators=(",", ":"))

        if fb.DRY_RUN:
            fb.log_task(r.task_id, f"[DRY RUN] Would send Place Order now ({len(payload)} bytes). Stopping.", "warn")
            return "dry_run"

        # Give the anti-bot script a moment if it isn't on the page yet.
        if not res.get("baxia"):
            for _ in range(30):
                try:
                    if await r.page.evaluate("() => !!window.baxiaCommon"):
                        break
                except Exception:
                    break
                await asyncio.sleep(0.05)

        # ---- From here an order may be created: never retry blindly. ----
        t1 = time.perf_counter()
        try:
            sent = await r.page.evaluate(_START_PLACE_ORDER_JS, payload)
        except Exception as e:
            await rb._record_unconfirmed(r.task_id, r.profile, r.url, r.qty,
                                         f"page error while sending Place Order ({str(e)[:80]})", source="warm_buyer")
            return "unclear"
        if sent is False:
            fb.log_task(r.task_id, "Checkout page went away before Place Order was sent. Retrying.", "warn")
            return "retry"
        try:
            reply = await self._wait_place_order(r)
            if reply is None:
                await rb._record_unconfirmed(r.task_id, r.profile, r.url, r.qty,
                                             "no reply to Place Order", source="warm_buyer")
                return "unclear"
            result = rb.classify_place_order(int(reply.get("status") or 0), reply.get("text") or "")
            fb.log_task(r.task_id, f"Place Order answered in {_ms(t1)}: HTTP {reply.get('status')} "
                                   f"{reply.get('error') or ''} -> {result['kind']}")
            if result["kind"] == "placed":
                order_id = result["order_id"] or result["checkout_id"]
                link = rb.order_page_link(res["module"], result["order_id"])
                fb.log_task(r.task_id, f"ORDER PLACED ({_ms(t_signal)} after the signal)! "
                                       f"orderId={result['order_id'] or '—'}. Pay with PayNow in this window "
                                       f"or the Lazada app (To Pay).", "success")
                try:
                    ledger.append_order({
                        "url": r.url, "name": r.task_id, "order_id": order_id, "profile": r.profile,
                        "qty": int(r.qty or 1), "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "source": "warm_buyer", "status": "confirmed",
                    })
                except Exception as e:
                    fb.log_task(r.task_id, f"Could not write purchases.json ({e}). Add this order by hand!", "error")
                await notify.order_placed(r.task_id, r.profile, r.url, r.qty, order_id,
                                          source="timed" if r.timed else "warm", link=link,
                                          title=title, price=total_text)
                r.placed_at = time.monotonic()
                if link:
                    try:
                        await r.page.goto(link, wait_until="domcontentloaded", timeout=20000)
                        await r.page.bring_to_front()
                    except Exception:
                        pass
                return "placed"
            saved = rb._save_debug(r.task_id, f"warm_placeorder_{result['kind']}", reply.get("text") or "")
            if result["kind"] in ("rejected", "challenge"):
                fb.log_task(r.task_id, f"Lazada did not take the order ({result['reason'][:140]}). "
                                       f"Reply saved: {saved}. Retrying.", "warn")
                r.last_reason = f"Place Order refused: {result['reason'][:100]}"
                if result["kind"] == "challenge":
                    # No order exists. Open Lazada's challenge (it came as a link in
                    # the reply) so it can be solved in this window, then try again.
                    if result.get("punish_url"):
                        try:
                            await r.page.goto(result["punish_url"], wait_until="domcontentloaded", timeout=15000)
                        except Exception:
                            pass
                    left = deadline - time.monotonic()
                    if left <= 1 or not await self._get_past_captcha(r, left, "at Place Order"):
                        return "stuck"
                    return "retry"
                if result.get("sold_out"):
                    return "sold_out"
                return "retry_fast"   # refused (e.g. high traffic): try again quickly
            await rb._record_unconfirmed(r.task_id, r.profile, r.url, r.qty,
                                         f"{result['reason']} (reply saved: {saved})", source="warm_buyer")
            return "unclear"
        except Exception as e:
            await rb._record_unconfirmed(r.task_id, r.profile, r.url, r.qty,
                                         f"error after sending Place Order ({str(e)[:80]})", source="warm_buyer")
            return "unclear"

    async def _wait_place_order(self, r: Row):
        """The XHR's {status, text} once it finishes; None if the reply was lost."""
        deadline = time.monotonic() + PLACE_ORDER_TIMEOUT_SECONDS
        next_captcha_check = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            try:
                po = await r.page.evaluate("() => window.__wbPO || null")
            except Exception:
                po = None
            if po is None:
                return None          # the page navigated away: reply lost
            if po.get("done"):
                return po
            if time.monotonic() >= next_captcha_check:
                # The anti-bot hook can hold the request behind a CAPTCHA.
                next_captcha_check = time.monotonic() + 1.0
                if await _has_captcha(r.page):
                    left = deadline - time.monotonic()
                    if left > 1:
                        await self._get_past_captcha(r, left, "holding Place Order")
            await asyncio.sleep(0.05)
        return None

    # ---------------------------------------------------------------- closing
    async def shutdown(self) -> None:
        """Window closed: let running buys finish, keep a just-placed order on
        screen a little, then close every buyer browser."""
        if self._keepalive is not None:
            self._keepalive.cancel()
            self._keepalive = None
        if self._warm_task is not None and not self._warm_task.done():
            self._warm_task.cancel()
            await asyncio.gather(self._warm_task, return_exceptions=True)
        for r in self.rows.values():
            self._cancel_fire(r)
        running = [r.task for r in self.rows.values() if r.task is not None and not r.task.done()]
        if running:
            fb.log_task("Warm", f"Waiting for {len(running)} buy(s) to finish before closing...")
            await asyncio.gather(*running, return_exceptions=True)
        recent = [r.placed_at for r in self.rows.values() if r.placed_at]
        if recent:
            left = fb.KEEP_OPEN_AFTER_ORDER_SECONDS - (time.monotonic() - max(recent))
            if left > 0:
                fb.log_task("Warm", f"Keeping buyer windows open {left:.0f}s more for payment...")
                await asyncio.sleep(left)
        for pr in self.profiles.values():
            if pr.ctx is not None:
                try:
                    await pr.ctx.close()
                except Exception:
                    pass
                pr.ctx = None
        self.profiles.clear()
        self.rows.clear()
        fb.log_task("Warm", "Warm buyers closed.")
