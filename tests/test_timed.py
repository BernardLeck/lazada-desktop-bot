"""Hermetic test of TIMED tasks + max_price against a FAKE Lazada (throw-away
headless profiles; every request answered here or aborted). The fake
checkout shows a "full" price before the sale starts and the sale price after."""
import asyncio, json, sys, tempfile, time, types
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures as fx
sys.modules["bot_logger"] = types.SimpleNamespace(setup=lambda *a, **k: None, write_line=lambda *a, **k: None)
sys.path.insert(0, str(PROJECT))
from playwright.async_api import async_playwright
import fast_buyer as fb
import ledger, notify, clock
import request_buyer as rb
import warm_buyer as wb

URL = "https://www.lazada.sg/products/pdp-i3136170438-s21360658686.html"
SHIP = fx.CHECKOUT_OK
assert SHIP.count('"pay":"$4.49"') == 1
PDP = "<html><body><h1>fake product</h1></body></html>"
OFFSET = 0.5                       # pretend this PC is 0.5 s ahead of Lazada

tmp = Path(tempfile.mkdtemp())
ledger.LEDGER_PATH = tmp / "p.json"; ledger.LOCK_PATH = tmp / "p.lock"
rb.DEBUG_DIR = tmp / "debug"
ALERTS, ORDERS = [], []
async def fake_alert(t): ALERTS.append(t); print("   [ALERT]", t[:160])
async def fake_order(*a, **k): ORDERS.append((a, k)); print("   [ORDER]", a[:5], {x: k[x] for x in ("title", "price", "source")})
notify.alert = fake_alert; notify.order_placed = fake_order; rb.notify.alert = fake_alert
async def fake_offset(samples=5): return (OFFSET, 0.004)
clock.measure_offset = fake_offset
async def logged_in(self, pr): return True
wb.WarmPool._fetch_login_state = logged_in
fb.DRY_RUN = False
fb.KEEP_OPEN_AFTER_ORDER_SECONDS = 1
wb.PRACTICE_CHECKOUT = True

STATE = {"sale_at": None, "sale_delay": 0.0, "full": "$9.99", "sale": "$4.49"}
POSTS, PLACES = [], []

def server_now(): return time.time() - OFFSET

async def route(r, req):
    u = req.url
    if "/shipping" in u and req.method == "POST":
        now = server_now(); POSTS.append(now)
        live = STATE["sale_at"] is not None and now >= STATE["sale_at"] + STATE["sale_delay"]
        price = STATE["sale"] if live else STATE["full"]
        return await r.fulfill(status=200, content_type="text/html", body=SHIP.replace('"pay":"$4.49"', f'"pay":"{price}"'))
    if "/placeOrder" in u:
        PLACES.append(server_now())
        return await r.fulfill(status=200, content_type="application/json",
                               body=json.dumps({"success": True, "checkoutIds": ["C-9"], "orderIds": ["O-9"]}))
    if req.method == "GET" and ("/products/" in u or "order-detail" in u or "/user/login" in u):
        return await r.fulfill(status=200, content_type="text/html", body=PDP)
    await r.abort()

fails = 0
def check(name, cond, extra=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if extra and not cond else ""))
    fails += (not cond)

async def until(cond, timeout):
    t = time.monotonic()
    while time.monotonic() - t < timeout:
        if cond(): return True
        await asyncio.sleep(0.05)
    return False

def reset():
    ledger.LEDGER_PATH.unlink(missing_ok=True)
    POSTS.clear(); PLACES.clear(); ALERTS.clear(); ORDERS.clear()

async def main():
    async with async_playwright() as p:
        orig = p.chromium.launch_persistent_context
        async def lpc(**kw):
            kw["service_workers"] = "block"; kw["headless"] = True
            ctx = await orig(**kw)
            await ctx.route("**/*", route)
            return ctx
        p.chromium.launch_persistent_context = lpc
        prof = str(tmp / "profA")

        # parsing
        check("start_time read as Singapore time", wb.parse_start_time("2026-12-12 00:00:00") == 1797004800.0)
        check("day-first dates (Excel style) read too", wb.parse_start_time("12/12/2026 00:00") == 1797004800.0)
        bad = None
        try: wb.parse_start_time("tomorrow")
        except ValueError as e: bad = str(e)
        check("unreadable start_time is an error, not silently ignored", bad is not None)
        check("prices read from $ / S$ / commas", (wb.parse_price("$12.50"), wb.parse_price("S$1,234.00")) == (12.5, 1234.0))

        # 1. fires on Lazada's clock, refuses full price, buys at the sale price
        reset()
        pool = wb.WarmPool(p, fake_alert)
        start = server_now() + 8
        STATE.update(sale_at=start, sale_delay=0.6)          # sale price shows up 0.6 s late
        row = wb.Row("Flash1", prof, URL, start_at=start, max_price=5.0)
        await pool.warm_up([row])
        check("timed row warmed (practice Buy Now at full price, no order)", row.state == "ready" and len(POSTS) == 1 and not PLACES)
        check("radar signal does not fire a timed row", pool.trigger(URL) == 0)
        pre = len(POSTS)
        await until(lambda: row.state == "done", 30)
        first = POSTS[pre] - start if len(POSTS) > pre else None
        check(f"first Buy Now at the start on Lazada's clock ({first:+.3f}s)" if first is not None else "first Buy Now sent",
              first is not None and -0.05 <= first <= 0.25, first)
        check("full price refused, then ordered at the sale price", len(PLACES) == 1 and PLACES[0] >= start + 0.6, PLACES)
        o = ledger.read_ledger()["orders"]
        check("ledger: confirmed order", o and o[0]["status"] == "confirmed" and o[0]["order_id"] == "O-9")
        check("order message carries title and $4.49", ORDERS and ORDERS[0][1]["price"] == "$4.49" and ORDERS[0][1]["title"]
              and ORDERS[0][1]["source"] == "timed")
        gaps = [round(b - a, 2) for a, b in zip(POSTS[pre:], POSTS[pre + 1:])]
        check(f"retries right after the start are fast {gaps}", gaps and all(g < 1.5 for g in gaps))
        await pool.shutdown()

        # 2. price never drops: no order, one summary alert
        reset()
        wb.TIMED_WINDOW_SECONDS, wb.TIMED_MAX_ATTEMPTS = 6, 5
        pool = wb.WarmPool(p, fake_alert)
        start = server_now() + 4
        STATE.update(sale_at=None)
        row = wb.Row("Flash2", prof, URL, start_at=start, max_price=5.0)
        await pool.warm_up([row])
        await until(lambda: row.state == "done", 30)
        check("price never drops: NO Place Order at all", not PLACES, PLACES)
        check("price never drops: one summary alert saying why",
              len([a for a in ALERTS if "Flash2" in a and "above your max" in a]) == 1, ALERTS)
        await pool.shutdown()

        # 3. started late (within 60 s): fires at once; too late: doesn't
        reset()
        pool = wb.WarmPool(p, fake_alert)
        STATE.update(sale_at=server_now() - 30, sale_delay=0)
        late = wb.Row("Late30", prof, URL, start_at=server_now() - 30, max_price=5.0)
        stale = wb.Row("Late120", prof, URL + "?x", start_at=server_now() - 120, max_price=5.0)
        await pool.warm_up([late, stale])
        await until(lambda: late.state == "done" and stale.state == "done", 30)
        check("30 s late: still fired and ordered", PLACES and ledger.read_ledger()["orders"])
        check("120 s late: not fired, alert says so", any("Late120" in a and "wasn't fired" in a for a in ALERTS))
        await pool.shutdown()

        # 4. buyer not ready at the start (logged out): alert, no buy
        reset()
        pool = wb.WarmPool(p, fake_alert)
        start = server_now() + 4
        row = wb.Row("NotReady", prof, URL, start_at=start, max_price=5.0)
        await pool.warm_up([row])
        row.state = "paused"
        await asyncio.sleep(5.5)
        check("not ready at the start: alert, nothing sent",
              any("NotReady" in a and "couldn't fire" in a for a in ALERTS) and len(POSTS) == 1, (ALERTS, len(POSTS)))
        await pool.shutdown()

        # 5. start time edited in tasks.csv: re-armed for the new time
        reset()
        pool = wb.WarmPool(p, fake_alert)
        STATE.update(sale_at=None)
        row = wb.Row("Edit", prof, URL, start_at=server_now() + 300, max_price=5.0)
        await pool.warm_up([row])
        new_start = server_now() + 4
        STATE.update(sale_at=new_start, sale_delay=0)
        await pool.warm_up([wb.Row("Edit", prof, URL, start_at=new_start, max_price=5.0)])
        await until(lambda: pool.rows[row.key].state == "done", 20)
        check("edited start time: fires at the new time", PLACES and abs(PLACES[0] - new_start) < 3, PLACES)
        await pool.shutdown()
    print("\nFAILURES:", fails)

asyncio.run(main())
