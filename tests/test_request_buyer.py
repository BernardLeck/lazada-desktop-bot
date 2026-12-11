"""Tests for request_buyer / login_check against synthetic Lazada data. Every HTTP request goes to a
fake transport; nothing reaches Lazada or Discord."""
import asyncio, json, sys, types, tempfile
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures as fx
sys.modules["bot_logger"] = types.SimpleNamespace(setup=lambda *a, **k: None, write_line=lambda *a, **k: None)
sys.path.insert(0, str(PROJECT))

import httpx
import request_buyer as rb
import login_check as lc
import ledger

fails = 0
def check(name, cond, extra=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if extra and not cond else ""))
    fails += (not cond)

ship = fx.CHECKOUT_OK
SHIP_URL = "https://checkout.lazada.sg/shipping?spm=a2o42.pdp_revamp.main_page.bottom_bar_main_button"
captured = fx.CAPTURED_PLACE_ORDER_SHAPE

# ---- checkout page classification
r = rb.classify_checkout_page(SHIP_URL, ship)
check("real in-stock checkout page -> ok", r["kind"] == "ok", r.get("reason"))
body = rb.build_place_order_body(r["module"])
check("placeOrder body top keys match capture", list(body) == list(captured), f"{list(body)} vs {list(captured)}")
check("linkage keys match capture", list(body["linkage"]) == list(captured["linkage"]))
check("linkage.common keys match capture", list(body["linkage"]["common"]) == list(captured["linkage"]["common"]))
check("hierarchy keys match capture", list(body["hierarchy"]) == list(captured["hierarchy"]))
norm = lambda s: sorted(k.split("_")[0].split("#")[0] for k in s)
check("structure component kinds match capture", norm(body["hierarchy"]["structure"]) == norm(captured["hierarchy"]["structure"]))
check("data is empty like capture", body["data"] == captured["data"] == {})
check("submitParams/signature copied verbatim",
      body["linkage"]["common"]["submitParams"] == r["module"]["linkage"]["common"]["submitParams"]
      and body["linkage"]["signature"] == r["module"]["linkage"]["signature"])
check("no anti-bot false positive on normal page", not rb._is_challenge(ship, SHIP_URL))

check("bare login URL body -> logged_out",
      rb.classify_checkout_page(SHIP_URL, "https://pages.lazada.sg/wow/gcp/sg/member/login-signup")["kind"] == "logged_out")
check("redirect to member login -> logged_out",
      rb.classify_checkout_page("https://member.lazada.sg/user/login?redirect=x", "<html>login</html>")["kind"] == "logged_out")
punish = fx.CHALLENGE_REPLY
check("saved punish page -> challenge", rb.classify_checkout_page(SHIP_URL, punish)["kind"] == "challenge")
check("redirect to product page -> unknown (falls back, not 'sold out')",
      rb.classify_checkout_page("https://www.lazada.sg/products/pdp-i1-s2.html", "<html></html>")["kind"] == "unknown")
check("page without checkout data -> unknown", rb.classify_checkout_page(SHIP_URL, "<html>hi</html>")["kind"] == "unknown")

oos = ship.replace('"valid":true', '"valid":false', 1)
r2 = rb.classify_checkout_page(SHIP_URL, oos)
check("item valid=false -> unavailable", r2["kind"] == "unavailable", r2.get("reason"))
err_page = 'x<script>window.__initData__ = {"module":null,"success":false,"errorCode":{"displayMessage":"Sold out"}};</script>'
r3 = rb.classify_checkout_page(SHIP_URL, err_page)
check("success:false with message -> unavailable + reason", r3["kind"] == "unavailable" and "Sold out" in r3["reason"], r3)

link = rb.order_page_link(r["module"], "12345")
check("order link built from backURL", "12345" in link and "{orderId}" not in link, link)

# ---- placeOrder reply classification
cpo = rb.classify_place_order
check("success + ids -> placed", cpo(200, '{"success":true,"checkoutIds":["c1"],"orderIds":["o1"]}')["kind"] == "placed")
check("placed carries order id", cpo(200, '{"success":true,"checkoutIds":["c1"],"orderIds":["o1"]}')["order_id"] == "o1")
check("nested module success -> placed", cpo(200, '{"module":{"success":true,"checkoutIds":["c1"]}}')["kind"] == "placed")
check("displayMessage -> rejected", cpo(200, '{"success":false,"displayMessage":"High traffic","key":"X"}')["kind"] == "rejected")
check("success true but no ids -> unclear", cpo(200, '{"success":true}')["kind"] == "unclear")
check("punish html -> challenge", cpo(200, punish)["kind"] == "challenge")
check("HTTP 403 -> rejected", cpo(403, "Forbidden")["kind"] == "rejected")
check("HTTP 502 html -> unclear", cpo(502, "<html>bad gateway</html>")["kind"] == "unclear")
check("empty 200 -> unclear", cpo(200, "")["kind"] == "unclear")
gw = cpo(200, json.dumps(fx.PLACE_ORDER_GATEWAY_BLOCK))
check("anti-bot gateway block (real shape, 2026-12-11) -> challenge, not unclear", gw["kind"] == "challenge", gw)
check("gateway block keeps the challenge link", "_____tmd_____" in gw.get("punish_url", ""), gw)
check("gateway throttling -> rejected (nothing processed)",
      cpo(200, '{"ret":["FAIL_SYS_TRAFFIC_LIMIT::busy"],"data":{}}')["kind"] == "rejected")
check("plain SUCCESS ret without ids -> still unclear", cpo(200, '{"ret":["SUCCESS::ok"],"data":{}}')["kind"] == "unclear")

# ---- login_check reply parsing (replies saved from the live check)
check("getUser logged-in reply -> True", lc.logged_in_from_reply(fx.GETUSER_LOGGED_IN) is True)
check("getUser anonymous reply -> False", lc.logged_in_from_reply(fx.GETUSER_ANON) is False)
check("garbage reply -> None", lc.logged_in_from_reply("<html>") is None)

# ---- full execute_buy_request against a fake Lazada
tmp = Path(tempfile.mkdtemp())
ledger.LEDGER_PATH = tmp / "purchases.json"; ledger.LOCK_PATH = tmp / "purchases.json.lock"
rb.DEBUG_DIR = tmp / "debug"
sent = {"alerts": [], "orders": []}
async def fake_alert(t): sent["alerts"].append(t)
async def fake_order(*a, **k): sent["orders"].append((a, k))
rb.notify.alert = fake_alert; rb.notify.order_placed = fake_order
async def fake_cookies(p): return {"lzd_sid": "x", "_m_h5_tk": "y"}
rb.load_cookies = fake_cookies
rb.DRY_RUN = False

RealClient = httpx.AsyncClient
def run_case(place_order_behaviour, shipping_text=ship, url="https://www.lazada.sg/products/pdp-i3136170438-s21360658686.html"):
    calls = []
    def handler(req):
        calls.append(str(req.url))
        if req.url.path == "/shipping":
            return httpx.Response(200, text=shipping_text)
        if req.url.path == "/placeOrder":
            calls.append(("body", json.loads(req.content)))
            return place_order_behaviour(req)
        raise AssertionError(f"unexpected request {req.url}")
    class FakeClient(RealClient):
        def __init__(self, *a, **k):
            k["transport"] = httpx.MockTransport(handler); super().__init__(*a, **k)
    rb.httpx.AsyncClient = FakeClient
    try:
        ledger.LEDGER_PATH.unlink(missing_ok=True)
        sent["alerts"].clear(); sent["orders"].clear()
        res = asyncio.run(rb.execute_buy_request("T1", "profX", url, 1, 1))
        rows = ledger.read_ledger()["orders"]
        return res, rows, calls
    finally:
        rb.httpx.AsyncClient = RealClient

res, rows, calls = run_case(lambda r: httpx.Response(200, json={"success": True, "checkoutIds": ["c9"], "orderIds": ["o9"]}))
check("placed -> True, ledger confirmed with order id", res is True and len(rows) == 1 and rows[0]["status"] == "confirmed" and rows[0]["order_id"] == "o9", (res, rows))
check("placed -> order webhook sent with link", len(sent["orders"]) == 1 and "o9" in sent["orders"][0][1].get("link", ""))
body_sent = [c for c in calls if isinstance(c, tuple)][0][1]
check("placeOrder body sent == built body", list(body_sent) == ["hierarchy", "data", "linkage"])

res, rows, _ = run_case(lambda r: httpx.Response(200, json={"success": False, "displayMessage": "High traffic"}))
check("rejected -> False (browser fallback), no ledger row", res is False and rows == [], (res, rows))

res, rows, _ = run_case(lambda r: httpx.Response(200, text=punish))
check("challenge on placeOrder -> False, no ledger row", res is False and rows == [], (res, rows))

res, rows, _ = run_case(lambda r: httpx.Response(200, json=fx.PLACE_ORDER_GATEWAY_BLOCK))
check("gateway block on Place Order -> False (browser takes over), NOTHING in the ledger", res is False and rows == [], (res, rows))

res, rows, _ = run_case(lambda r: httpx.Response(200, json={"success": True}))
check("unclear -> True (no fallback), ledger unconfirmed, alert", res is True and rows and rows[0]["status"] == "unconfirmed" and sent["alerts"], (res, rows))

def read_timeout(r): raise httpx.ReadTimeout("slow", request=r)
res, rows, _ = run_case(read_timeout)
check("read timeout after sending -> True, unconfirmed", res is True and rows and rows[0]["status"] == "unconfirmed", (res, rows))

def connect_fail(r): raise httpx.ConnectError("down", request=r)
res, rows, _ = run_case(connect_fail)
check("connect error (never sent) -> False, no ledger row", res is False and rows == [], (res, rows))

res, rows, calls = run_case(lambda r: httpx.Response(500), shipping_text="https://pages.lazada.sg/wow/gcp/sg/member/login-signup")
check("logged out -> False, alert, placeOrder never called", res is False and sent["alerts"] and not any("placeOrder" in str(c) for c in calls), (res, calls))

res, rows, calls = run_case(lambda r: httpx.Response(500), shipping_text=oos)
check("unavailable -> False (browser double-checks), no placeOrder", res is False and not any("placeOrder" in str(c) for c in calls))
check("unavailable page saved for evidence", any((tmp / "debug").glob("*checkout_unavailable*")))

rb.DRY_RUN = True
res, rows, calls = run_case(lambda r: httpx.Response(500))
check("DRY_RUN -> True, placeOrder never called", res is True and not any("placeOrder" in str(c) for c in calls))

print("\nFAILURES:", fails)
