"""Hermetic test of warm_buyer against a FAKE Lazada: every request from the
browser is answered locally (product page, checkout, Place Order, punish
page) or aborted. A throw-away browser profile is used; none of the user's
profiles are opened and nothing reaches Lazada. Discord/ledger are local."""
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

USB = "https://www.lazada.sg/products/pdp-i3136170438-s21360658686.html"
SHIP_OK = fx.CHECKOUT_OK
SHIP_SOLDOUT = fx.CHECKOUT_SOLDOUT
SHIP_PUNISH = fx.CHALLENGE_REPLY   # /shipping reply: JS redirect to the punish page
PDP = "<html><body><h1>Fake product</h1><button>Buy Now</button></body></html>"

tmp = Path(tempfile.mkdtemp())
ledger.LEDGER_PATH = tmp / "purchases.json"; ledger.LOCK_PATH = tmp / "purchases.json.lock"
rb.DEBUG_DIR = tmp / "debug"
ALERTS, ORDERS = [], []
async def fake_alert(t): ALERTS.append(t); print("   [ALERT]", t[:150])
async def fake_order(*a, **k): ORDERS.append((a, k)); print("   [ORDER WEBHOOK]", a[:5], k)
notify.alert = fake_alert; notify.order_placed = fake_order

MODE = {"ship": "ok", "po": "success"}
PO = {"success": {"success": True, "checkoutIds": ["C-1"], "orderIds": ["O-1"]},
      "rejected": {"success": False, "displayMessage": "High traffic (fake)"},
      "unclear": {"success": True},
      "gateway": fx.PLACE_ORDER_GATEWAY_BLOCK,
      # Lazada's real sold-out refusal, 2026-12-10
      "oos": {"key": "P-TRADE-BASIC-INVENTORY-OUT-OF-STOCK", "errorCodeParams": [],
              "logMessage": "ErrorCode: <P-TRADE-BASIC-INVENTORY-OUT-OF-STOCK> , ErrorCode message: <null>",
              "displayMessage": "Sorry, the product is out of stock.", "bizParams": {}}}
COUNT = {"shipping": [], "placeorder": 0, "lazada_leaks": 0}

async def fake_lazada(route, request):
    u = request.url
    if "/shipping" in u and request.method == "POST":
        COUNT["shipping"].append(round(time.monotonic(), 2))
        body = {"ok": SHIP_OK, "soldout": SHIP_SOLDOUT, "punish": SHIP_PUNISH}[MODE["ship"]]
        return await route.fulfill(status=200, content_type="text/html", body=body)
    if "/placeOrder" in u and "_____tmd_____" not in u:   # the challenge link also contains /placeOrder
        COUNT["placeorder"] += 1
        return await route.fulfill(status=200, content_type="application/json", body=json.dumps(PO[MODE["po"]]))
    if "_____tmd_____/punish" in u:
        return await route.fulfill(status=200, content_type="text/html", body="<html><body>Please slide to verify (fake)</body></html>")
    if request.method == "GET" and ("lazada.sg/products/" in u or "order-detail" in u or "/user/login" in u):
        return await route.fulfill(status=200, content_type="text/html", body=PDP if "/products/" in u else "<html><body>fake</body></html>")
    if "lazada" in u:
        COUNT["lazada_leaks"] += 0  # aborted below: never leaves the machine
    await route.abort()

LOGIN = {}
async def fake_login_state(self, pr):
    return LOGIN.get(pr.name, True)
wb.WarmPool._fetch_login_state = fake_login_state

def st(pool):
    return "; ".join(f"{r.task_id}={r.state}" for r in pool.rows.values())

async def idle(pool, timeout=60):
    t = time.monotonic()
    while any(r.state == "buying" for r in pool.rows.values()) and time.monotonic() - t < timeout:
        await asyncio.sleep(0.1)
    return time.monotonic() - t

fails = 0
def check(name, cond, extra=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if extra and not cond else ""))
    fails += (not cond)

def reset(row, ship="ok", po="success"):
    ledger.LEDGER_PATH.unlink(missing_ok=True)
    MODE["ship"], MODE["po"] = ship, po
    row.state, row.next_fire_at, row.captcha_alerted = "ready", 0.0, False
    COUNT["shipping"].clear(); COUNT["placeorder"] = 0; ALERTS.clear(); ORDERS.clear()

async def main():
    profA = str(tmp / "profA"); profB = str(tmp / "profB")
    async with async_playwright() as p:
        orig = p.chromium.launch_persistent_context
        async def lpc(**kw):
            kw["service_workers"] = "block"; kw["headless"] = True
            ctx = await orig(**kw)
            await ctx.route("**/*", fake_lazada)
            return ctx
        p.chromium.launch_persistent_context = lpc
        wb.LOGGED_OUT_RECHECK_SECONDS = 2
        fb.KEEP_OPEN_AFTER_ORDER_SECONDS = 2
        wb.CAPTCHA_AUTO_SECONDS = 2
        pool = wb.WarmPool(p, fake_alert)
        row = wb.Row("T1", profA, USB)

        # 1. warm-up (background) + practice checkout
        pool.start_warm_up([row]); await pool._warm_task
        check("warm-up: row ready after practice checkout", row.state == "ready", st(pool))
        check("practice did Buy Now once, never Place Order", len(COUNT["shipping"]) == 1 and COUNT["placeorder"] == 0)
        check("profile counted as warm", profA in pool.warm_profiles())

        # 2. DRY_RUN
        fb.DRY_RUN = True; reset(row)
        t = time.monotonic(); pool.trigger(USB); await idle(pool)
        check("dry run: done, no Place Order", row.state == "done" and COUNT["placeorder"] == 0, (row.state, COUNT))
        fb.DRY_RUN = False

        # 3. rejected -> fast retries, then refire gap
        reset(row, po="rejected"); wb.MAX_ATTEMPTS = 2
        pool.trigger(USB); await idle(pool)
        check("rejected x2: back to ready, 2 Place Orders, nothing in ledger",
              row.state == "ready" and COUNT["placeorder"] == 2 and not ledger.read_ledger()["orders"], (row.state, COUNT))
        check("refire gap: immediate re-trigger ignored", pool.trigger(USB) == 0)

        # 4. unclear -> unconfirmed, no retry
        reset(row, po="unclear"); wb.MAX_ATTEMPTS = 3
        pool.trigger(USB); await idle(pool)
        o = ledger.read_ledger()["orders"]
        check("unclear: done after ONE Place Order, ledger unconfirmed, alert",
              row.state == "done" and COUNT["placeorder"] == 1 and o and o[0]["status"] == "unconfirmed" and ALERTS, (row.state, COUNT, o))

        # 5. success
        reset(row, po="success")
        t = time.monotonic(); pool.trigger(USB); took = await idle(pool)
        o = ledger.read_ledger()["orders"]
        check("success: done, ledger confirmed O-1 source warm_buyer",
              row.state == "done" and o and o[0]["status"] == "confirmed" and o[0]["order_id"] == "O-1" and o[0]["source"] == "warm_buyer", (row.state, o))
        check("success: order webhook with link to the order", ORDERS and "O-1" in ORDERS[0][1].get("link", ""))
        check("success: tab now on the order page", "order-detail" in row.page.url, row.page.url)
        check("limit: trigger after the order does nothing", pool.trigger(USB) == 0)
        print(f"   (signal -> order, fake Lazada with no anti-bot script: {took:.2f}s)")

        # 6. sold out at checkout -> stop at once (no retries), radar may fire again after the gap
        reset(row, ship="soldout"); wb.MAX_ATTEMPTS = 3
        pool.trigger(USB); await idle(pool)
        check("sold out at checkout: ONE Buy Now, no Place Order, back to ready",
              row.state == "ready" and len(COUNT["shipping"]) == 1 and COUNT["placeorder"] == 0, (row.state, COUNT))
        check("sold out: can be fired again after the refire gap",
              pool.trigger(USB) == 0 and 0 < row.next_fire_at - time.monotonic() <= wb.REFIRE_GAP_SECONDS)

        # 6b. Lazada's real "out of stock" Place Order refusal -> stop, no retry
        reset(row, po="oos"); wb.MAX_ATTEMPTS = 3
        pool.trigger(USB); await idle(pool)
        check("real out-of-stock refusal: ONE Place Order, no retry, nothing in ledger",
              row.state == "ready" and COUNT["placeorder"] == 1 and len(COUNT["shipping"]) == 1
              and not ledger.read_ledger()["orders"], (row.state, COUNT))

        # 6c. Lazada's anti-bot GATEWAY blocks Place Order (real reply shape, 2026-12-11):
        #     no order exists -> nothing in the ledger, challenge opened, retried once solved
        reset(row, po="gateway"); wb.MAX_ATTEMPTS = 3; wb.BUY_WINDOW_SECONDS = 20
        seen = {}
        async def solver():
            while COUNT["placeorder"] < 1:
                await asyncio.sleep(0.05)
            await asyncio.sleep(1.0)
            seen["url"] = row.page.url
            seen["ledger"] = ledger.read_ledger()["orders"]
            MODE["po"] = "success"
            await asyncio.sleep(2)
            await row.page.goto(USB)          # "solved": the challenge page goes away
        h = asyncio.create_task(solver())
        pool.trigger(USB); await idle(pool); await h
        check("gateway block: challenge opened in the buyer's tab", "_____tmd_____" in seen.get("url", ""), seen)
        check("gateway block: NOTHING written to purchases.json", seen.get("ledger") == [], seen)
        o = ledger.read_ledger()["orders"]
        check("gateway block, then solved: tried again and ordered",
              row.state == "done" and COUNT["placeorder"] == 2 and o and o[0]["status"] == "confirmed", (row.state, COUNT, o))

        # 7. CAPTCHA nobody solves -> bounded, one alert
        reset(row, ship="punish"); wb.BUY_WINDOW_SECONDS = 8
        t = time.monotonic(); pool.trigger(USB); took = await idle(pool)
        check(f"unsolved CAPTCHA: gives up within the window ({took:.1f}s), back to ready",
              row.state == "ready" and took < wb.BUY_WINDOW_SECONDS + 6, (row.state, took))
        check("unsolved CAPTCHA: exactly one alert asking for help",
              len([a for a in ALERTS if "CAPTCHA" in a]) == 1, ALERTS)

        # 8. CAPTCHA solved by a person -> order goes through
        reset(row, ship="punish"); wb.BUY_WINDOW_SECONDS = 20
        async def human():
            await asyncio.sleep(4)
            MODE["ship"] = "ok"
            await row.page.goto(USB)        # "solving" = the challenge page goes away
        h = asyncio.create_task(human())
        pool.trigger(USB); took = await idle(pool); await h
        o = ledger.read_ledger()["orders"]
        check(f"CAPTCHA solved by hand: order placed ({took:.1f}s)", row.state == "done" and o and o[0]["status"] == "confirmed", (row.state, o))

        # 9. keep-alive notices a CAPTCHA over a parked tab
        reset(row)
        await row.page.goto("https://checkout.lazada.sg//shipping/_____tmd_____/punish?x5secdata=fake")
        await asyncio.sleep(wb.LOGGED_OUT_RECHECK_SECONDS * 2 + 1)
        check("keep-alive: CAPTCHA on parked tab reported once", len([a for a in ALERTS if "parked" in a]) == 1, ALERTS)

        # 10. logged-out profile: paused, then resumes after login
        LOGIN[profB] = False
        rowB = wb.Row("T2", profB, USB)
        await pool.warm_up([row, rowB])
        check("logged out: paused + one alert + login page", rowB.state == "paused"
              and len([a for a in ALERTS if "LOGGED OUT" in a]) == 1 and "/user/login" in rowB.page.url, (rowB.state, ALERTS))
        LOGIN[profB] = True
        await asyncio.sleep(wb.LOGGED_OUT_RECHECK_SECONDS * 2 + 3)
        check("after login: ready again", rowB.state == "ready", rowB.state)

        t = time.monotonic(); await pool.shutdown()
        check(f"shutdown quick ({time.monotonic()-t:.1f}s) and empty", not pool.rows and not pool.profiles)
    print("\nFAILURES:", fails)

asyncio.run(main())
