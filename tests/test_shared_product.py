"""Several buyers on ONE product (tasks.csv rows with the same URL on different
profiles), as set up on 2026-12-16: every product on all three profiles, 9 rows.
One restock signal fires that product's 3 buyers, each buys once on its own
account, the other products are left alone, all three products restocking at
once means 3 buys at once in each browser, and when only one unit is left the
others stop without retrying.
Same hermetic fake Lazada as test_warm_buyer.py: throw-away profiles, nothing
reaches Lazada, Discord and the ledger are local."""
import asyncio, json, sys, tempfile, time, types
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures as fx
sys.modules["bot_logger"] = types.SimpleNamespace(setup=lambda *a, **k: None, write_line=lambda *a, **k: None)
sys.path.insert(0, str(PROJECT))
from playwright.async_api import async_playwright
import fast_buyer as fb
import ledger, notify
import request_buyer as rb
import warm_buyer as wb

ETB = "https://www.lazada.sg/products/pdp-i7001-s7002.html"
UPC_N = "https://www.lazada.sg/products/pdp-i8001-s8002.html"
UPC_D = "https://www.lazada.sg/products/pdp-i9001-s9002.html"
PDP = "<html><body><h1>Fake product</h1><button>Buy Now</button></body></html>"
OOS = {"key": "P-TRADE-BASIC-INVENTORY-OUT-OF-STOCK", "errorCodeParams": [],
       "displayMessage": "Sorry, the product is out of stock.", "bizParams": {}}

tmp = Path(tempfile.mkdtemp())
ledger.LEDGER_PATH = tmp / "purchases.json"; ledger.LOCK_PATH = tmp / "purchases.json.lock"
rb.DEBUG_DIR = tmp / "debug"
ALERTS, ORDERS = [], []
async def fake_alert(t): ALERTS.append(t)
async def fake_order(*a, **k): ORDERS.append((a, k))
notify.alert = fake_alert; notify.order_placed = fake_order

UNITS = {"left": 99}                      # units Lazada will still sell
COUNT = {"shipping": {}, "placeorder": {}, "orders": 0}

def fake_lazada_for(profile):
    async def route(r, req):
        u = req.url
        if "/shipping" in u and req.method == "POST":
            COUNT["shipping"][profile] = COUNT["shipping"].get(profile, 0) + 1
            return await r.fulfill(status=200, content_type="text/html", body=fx.CHECKOUT_OK)
        if "/placeOrder" in u and "_____tmd_____" not in u:
            COUNT["placeorder"][profile] = COUNT["placeorder"].get(profile, 0) + 1
            if UNITS["left"] <= 0:
                body = OOS
            else:
                UNITS["left"] -= 1
                COUNT["orders"] += 1
                n = COUNT["orders"]
                body = {"success": True, "checkoutIds": [f"C-{n}"], "orderIds": [f"O-{n}"]}
            return await r.fulfill(status=200, content_type="application/json", body=json.dumps(body))
        if req.method == "GET" and ("lazada.sg/products/" in u or "order-detail" in u):
            return await r.fulfill(status=200, content_type="text/html", body=PDP if "/products/" in u else "<html><body>fake</body></html>")
        await r.abort()
    return route

async def logged_in(self, pr):
    return True
wb.WarmPool._fetch_login_state = logged_in

fails = 0
def check(name, cond, extra=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if extra and not cond else ""))
    fails += (not cond)

async def idle(pool, timeout=60):
    t = time.monotonic()
    while any(r.state == "buying" for r in pool.rows.values()) and time.monotonic() - t < timeout:
        await asyncio.sleep(0.1)

def reset(pool, units):
    ledger.LEDGER_PATH.unlink(missing_ok=True)
    UNITS["left"] = units
    COUNT["shipping"].clear(); COUNT["placeorder"].clear(); COUNT["orders"] = 0
    ALERTS.clear(); ORDERS.clear()
    for r in pool.rows.values():
        r.state, r.next_fire_at, r.captcha_alerted = "ready", 0.0, False

def states(pool):
    return {r.task_id: r.state for r in pool.rows.values()}

async def main():
    p1, p2, p3 = (str(tmp / n) for n in ("profile_1", "profile_2", "profile_3"))
    async with async_playwright() as p:
        orig = p.chromium.launch_persistent_context
        async def lpc(**kw):
            kw["service_workers"] = "block"; kw["headless"] = True
            ctx = await orig(**kw)
            await ctx.route("**/*", fake_lazada_for(kw["user_data_dir"]))
            return ctx
        p.chromium.launch_persistent_context = lpc
        fb.KEEP_OPEN_AFTER_ORDER_SECONDS = 2
        pool = wb.WarmPool(p, fake_alert)
        # Like tasks.csv now: every product on all three profiles.
        profs = {p1: "P1", p2: "P2", p3: "P3"}
        rows = [wb.Row(f"{name} {profs[pr]}", pr, url)
                for name, url in (("Delta ETB", ETB), ("Night UPC", UPC_N), ("Day UPC", UPC_D)) for pr in profs]
        etb = rows[:3]
        upcs = rows[3:]

        # 1. warm-up: one browser per profile, a tab per row, a practice per row
        pool.start_warm_up(rows); await pool._warm_task
        check("warm-up: all 9 rows ready", all(r.state == "ready" for r in rows), states(pool))
        check("warm-up: one browser per profile (3), not per row", len(pool.profiles) == 3, list(pool.profiles))
        check("warm-up: ONE practice Buy Now per profile (not per tab), never Place Order",
              COUNT["shipping"] == {p1: 1, p2: 1, p3: 1} and not COUNT["placeorder"], COUNT)
        check("each profile holds 3 tabs, one per product", len({id(r.page) for r in rows}) == 9
              and all(sum(r.profile == pr for r in rows) == 3 for pr in profs))

        # 1b. a task added later to a profile that already practised: parked, no practice
        COUNT["shipping"].clear()
        extra = wb.Row("Extra P1", p1, "https://www.lazada.sg/products/pdp-i6001-s6002.html")
        await pool.warm_up(rows + [extra])
        check("task added later: ready without another practice", extra.state == "ready"
              and not COUNT["shipping"], (extra.state, COUNT["shipping"]))
        await pool.warm_up(rows)                       # and removed again
        check("task removed again", extra.state == "removed", extra.state)

        # 2. plenty of stock: one signal -> all three buy ETB, once each
        reset(pool, units=99)
        started = pool.trigger(ETB); await idle(pool)
        o = ledger.read_ledger()["orders"]
        check("one ETB signal starts all 3 ETB buyers", started == 3, started)
        check("all 3 ETB rows done", all(r.state == "done" for r in etb), states(pool))
        check("3 orders, one per profile, all for ETB",
              len(o) == 3 and sorted(x["profile"] for x in o) == sorted([p1, p2, p3])
              and all("pdp-i7001" in x["url"] and x["status"] == "confirmed" for x in o), o)
        check("exactly one Place Order per profile", COUNT["placeorder"] == {p1: 1, p2: 1, p3: 1}, COUNT["placeorder"])
        check("3 order messages to Discord", len(ORDERS) == 3, len(ORDERS))
        check("UPC rows untouched", all(r.state == "ready" for r in upcs), states(pool))
        check("limit: another ETB signal starts nobody", pool.trigger(ETB) == 0)

        # 3. all three products restock in the same round: 3 buys at once in each browser
        reset(pool, units=99)
        started = pool.trigger(ETB) + pool.trigger(UPC_N) + pool.trigger(UPC_D); await idle(pool)
        o = ledger.read_ledger()["orders"]
        check("all 3 products at once: 9 buyers start", started == 9, started)
        check("9 confirmed orders: each profile got each product once",
              len(o) == 9 and len({(x["profile"], x["url"]) for x in o}) == 9
              and all(x["status"] == "confirmed" for x in o), [(x["profile"][-9:], x["url"][-20:]) for x in o])
        check("each profile placed exactly 3 orders", COUNT["placeorder"] == {p1: 3, p2: 3, p3: 3}, COUNT["placeorder"])
        check("all 9 rows done", all(r.state == "done" for r in rows), states(pool))

        # 4. only ONE unit: one buyer gets it, the other two stop on "out of stock"
        reset(pool, units=1)
        pool.trigger(ETB); await idle(pool)
        o = ledger.read_ledger()["orders"]
        done = [r for r in etb if r.state == "done"]
        check("1 unit: exactly one order, confirmed", len(o) == 1 and o[0]["status"] == "confirmed", o)
        check("1 unit: the winner is done, the other two back to ready", len(done) == 1
              and sum(r.state == "ready" for r in etb) == 2, states(pool))
        check("1 unit: the other two stop after Lazada's out-of-stock reply (no retries)",
              sum(COUNT["placeorder"].values()) == 3, COUNT["placeorder"])
        check("1 unit: nothing unconfirmed in the ledger", not [x for x in o if x["status"] != "confirmed"], o)
        losers = [r for r in etb if r.state == "ready"]
        check("1 unit: the two that missed can be fired again after the refire gap",
              all(0 < r.next_fire_at - time.monotonic() <= wb.REFIRE_GAP_SECONDS for r in losers))

        await pool.shutdown()
    print("\nFAILURES:", fails)

asyncio.run(main())
