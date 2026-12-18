"""
request_buyer.py  —  HTTP-based buyer (no browser during checkout)

Flow (checked against a real checkout page and api_capture.json, 2026-12-10):
  1. Load session cookies from the saved Chrome profile (brief headless launch).
  2. Take itemId + skuId from the product URL (pdp-i{itemId}-s{skuId}).
  3. POST https://checkout.lazada.sg/shipping with buyParams — what Buy Now does.
     The reply embeds the whole checkout in `window.__initData__`
     (Lazada "Ultron" protocol 2.0: data / hierarchy / linkage).
  4. DRY_RUN gate (mirrors fast_buyer.py).
  5. POST https://checkout.lazada.sg/placeOrder with JSON
        {"hierarchy": {"structure": ...},
         "data": {},                                   # components we changed: none
         "linkage": {"common": {"compress", "submitParams"}, "signature"}}
     copied from step 3 — exactly what the Place Order button sends.
     Lazada's checkout script reads the reply as
        {"success": true, "checkoutIds": [...], "orderIds": [...]}
     or {"displayMessage": "...", "key": "..."} when it refuses.
     The order is created here, unpaid; payment (PayNow) is picked afterwards
     in Lazada's payment popup or the app's "To Pay" list.

Return value, used by launcher.py:
  True  = stop here: an order was placed, an order MAY have been placed
          (recorded as "unconfirmed" so the browser can't place a second one),
          or DRY_RUN reached checkout.
  False = no order was placed: launcher.py falls back to the browser buyer.
          Everything that goes wrong BEFORE Place Order ends up here, including
          "sold out" — the browser double-checks it, which costs a few seconds
          but never a missed drop.
Pages that make it stop are saved in debug/ so a "sold out" can be checked.

Lazada's anti-bot layer (Baxia) guards /shipping and /placeOrder. A challenge
page from either counts as "no order" and hands over to the browser.
"""

import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
from playwright.async_api import async_playwright

import ledger
import notify
from fast_buyer import DRY_RUN, log_task

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

BASE = Path(__file__).resolve().parent
DEBUG_DIR = BASE / "debug"   # pages saved when request mode stops (they show your address)

_SHIPPING_URL = "https://checkout.lazada.sg/shipping"
_PLACE_ORDER_URL = "https://checkout.lazada.sg/placeOrder"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


# ==========================================
# COOKIE MANAGEMENT
# ==========================================
async def load_cookies(profile_name: str) -> dict:
    """
    Open the saved Chrome profile briefly (headless) to pull live session cookies.
    Returns a flat {name: value} dict.
    """
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            user_data_dir=str(BASE / profile_name),
            headless=True,
            channel="chrome",
            args=["--disable-blink-features=AutomationControlled"],
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://www.lazada.sg/", wait_until="domcontentloaded", timeout=20000)
        try:
            await page.wait_for_function("() => document.cookie.includes('_m_h5_tk')", timeout=5000)
        except Exception:
            pass
        raw = await ctx.cookies("https://www.lazada.sg")
        await ctx.close()
    return {c["name"]: c["value"] for c in raw}


def _make_cookie_jar(cookies: dict) -> httpx.Cookies:
    """Seed an httpx cookie jar so cookies work across all lazada.sg subdomains."""
    jar = httpx.Cookies()
    for name, value in cookies.items():
        for domain in (".lazada.sg", "www.lazada.sg", "checkout.lazada.sg"):
            jar.set(name, value, domain=domain)
    return jar


def _headers(referer: str = "https://www.lazada.sg/") -> dict:
    return {
        "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "accept-language": "en-SG,en-US;q=0.9,en;q=0.8",
        "content-type": "application/x-www-form-urlencoded",
        "origin": "https://www.lazada.sg",
        "referer": referer,
        "user-agent": _UA,
        "x-requested-with": "XMLHttpRequest",
    }


def _place_order_headers(referer: str) -> dict:
    """What the checkout page's own Place Order request (axios) sends."""
    return {
        "accept": "application/json, text/plain, */*",
        "accept-language": "en-SG,en-US;q=0.9,en;q=0.8",
        "content-type": "application/json;charset=UTF-8",
        "origin": "https://checkout.lazada.sg",
        "referer": referer,
        "user-agent": _UA,
    }


# ==========================================
# READING LAZADA'S REPLIES  (pure functions, no network)
# ==========================================
def _extract_ids_from_url(url: str):
    """
    Parse itemId and skuId from the product URL slug.
    Format: /products/pdp-i{itemId}-s{skuId}.html
    Returns (item_id, sku_id) strings, or (None, None).
    """
    m = re.search(r'pdp-i(\d+)-s(\d+)', url)
    if m:
        return m.group(1), m.group(2)
    return None, None


def _is_login_url(text: str) -> bool:
    t = (text or "").lower()
    return "login-signup" in t or "member/login" in t or "/user/login" in t


def _is_challenge(text: str, url: str = "") -> bool:
    """Lazada's anti-bot captcha / punish page (Baxia / x5sec)."""
    return ("rgv587_flag" in text or "_____tmd_____" in text or "x5secdata" in text
            or "_____tmd_____" in url or "/punish" in url)


def _parse_init_data(html: str):
    """The `window.__initData__ = {...}` object the checkout page embeds, or None."""
    m = re.search(r"window\.__initData__\s*=\s*", html)
    if not m:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(html, m.end())
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _item_problem(fields: dict) -> str:
    title = str(fields.get("title") or "item")[:50]
    tip = fields.get("stockTip") or {}
    tip_text = (tip.get("text") or tip.get("tip") or json.dumps(tip)[:120]) if isinstance(tip, dict) else str(tip)[:120]
    bits = [f"stockTip={tip_text}"] if tip else []
    if fields.get("restriction"):
        bits.append(f"restriction={json.dumps(fields.get('restriction'))[:120]}")
    return f"{title}: not buyable ({', '.join(bits) or 'valid=false'})"


def classify_checkout_page(final_url: str, html: str) -> dict:
    """
    Reads the reply to POST /shipping. Returns {"kind": ..., "reason": ..., ...}:
      ok          checkout is ready; "module" holds the checkout data
      logged_out  Lazada answered with its login page
      challenge   anti-bot captcha / punish page
      unavailable Lazada says the item can't be bought now (sold out, limit...)
      unknown     anything else (redirect elsewhere, error, unreadable page)
    """
    body = (html or "").strip()
    early = classify_before_data(final_url, body)
    if early:
        return early
    init = _parse_init_data(body)
    if init is None:
        return {"kind": "unknown", "reason": f"no checkout data in the page (starts {body[:80]!r})"}
    return classify_checkout_data(init)


def classify_before_data(final_url: str, text: str):
    """The checks that don't need the checkout data: login page, anti-bot page,
    redirect away from checkout. Returns a result dict, or None if none apply."""
    if _is_login_url(final_url) or (len(text) < 500 and _is_login_url(text)):
        where = final_url if _is_login_url(final_url) else text
        return {"kind": "logged_out", "reason": f"Lazada answered with its login page ({where[:90]})"}
    if _is_challenge(text, final_url):
        return {"kind": "challenge", "reason": "anti-bot captcha / punish page"}
    host = urlparse(final_url).hostname or ""
    if host != "checkout.lazada.sg":
        return {"kind": "unknown", "reason": f"redirected to {final_url[:120]}"}
    return None


def classify_checkout_data(init: dict) -> dict:
    """Reads window.__initData__ of a checkout page (see classify_checkout_page)."""
    module = init.get("module") or {}
    if init.get("success") is False or not module.get("linkage"):
        err = init.get("errorCode")
        msg = err.get("displayMessage") if isinstance(err, dict) else err
        return {"kind": "unavailable" if msg else "unknown",
                "reason": f"checkout refused: {str(msg or err or 'no checkout data')[:160]}"}

    items = [c.get("fields") or {} for c in (module.get("data") or {}).values()
             if isinstance(c, dict) and c.get("tag") == "item"]
    if not items:
        return {"kind": "unknown", "reason": "checkout page has no item on it"}
    bad = [f for f in items if f.get("valid") is False]
    if bad:
        return {"kind": "unavailable", "reason": "; ".join(_item_problem(f) for f in bad)}

    common = (module.get("linkage") or {}).get("common") or {}
    if not common.get("submitParams") or not module["linkage"].get("signature") \
            or not (module.get("hierarchy") or {}).get("structure"):
        return {"kind": "unknown", "reason": "checkout data is missing submitParams / signature / structure"}
    return {"kind": "ok", "reason": "", "module": module, "items": items}


def build_place_order_body(module: dict) -> dict:
    """The JSON the Place Order button sends, built from the checkout page data."""
    common = module["linkage"]["common"]
    return {
        "hierarchy": {"structure": module["hierarchy"]["structure"]},
        "data": {},
        "linkage": {
            "common": {"compress": common.get("compress", True),
                       "submitParams": common["submitParams"]},
            "signature": module["linkage"]["signature"],
        },
    }


def order_page_link(module: dict, order_id: str) -> str:
    """Lazada's own 'view order' link for the placed order (from orderTotal.backURL)."""
    for c in (module.get("data") or {}).values():
        if isinstance(c, dict) and c.get("tag") == "orderTotal":
            back = (c.get("fields") or {}).get("backURL") or ""
            if back and order_id and "{orderId}" in back:
                return back.replace("{orderId}", order_id)
    return "https://my.lazada.sg/customer/order/index/" if order_id else ""


def classify_place_order(status: int, text: str) -> dict:
    """
    Reads the reply to POST /placeOrder. Returns {"kind": ..., "reason": ...}:
      placed    success with an order / checkout id      -> order exists
      rejected  Lazada said no (displayMessage, success:false, HTTP 4xx)
      challenge anti-bot page: the request never reached the order service
      unclear   anything else -> an order MAY exist
    """
    try:
        body = json.loads(text)
    except ValueError:
        body = None

    if isinstance(body, dict):
        for b in (body, body.get("data"), body.get("module")):
            if not isinstance(b, dict):
                continue
            order_ids = [str(x) for x in (b.get("orderIds") or []) if x]
            checkout_ids = [str(x) for x in (b.get("checkoutIds") or []) if x]
            if b.get("success") is True and (order_ids or checkout_ids):
                return {"kind": "placed", "reason": "",
                        "order_id": order_ids[0] if order_ids else "",
                        "checkout_id": checkout_ids[0] if checkout_ids else ""}
        # Lazada's anti-bot GATEWAY stopped the request before the order service
        # saw it, so no order exists (seen 2026-12-11, mid-restock):
        #   {"ret": ["FAIL_SYS_USER_VALIDATE", "RGV587_ERROR::SM::<'too busy, retry'>"],
        #    "data": {"url": "https://checkout.lazada.sg:443//placeOrder/_____tmd_____/punish?x5secdata=..."}}
        ret = body.get("ret")
        ret_text = "|".join(str(x) for x in ret) if isinstance(ret, list) else str(ret or "")
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        punish_url = str(data.get("url") or "")
        if ("RGV587" in ret_text or "FAIL_SYS_USER_VALIDATE" in ret_text
                or "_____tmd_____" in punish_url or "/punish" in punish_url):
            return {"kind": "challenge", "reason": f"anti-bot check at Place Order ({ret_text[:90]})",
                    "punish_url": punish_url if punish_url.startswith("http") else ""}
        if "FAIL_SYS_TRAFFIC_LIMIT" in ret_text:      # gateway throttling: not processed
            return {"kind": "rejected", "reason": f"Lazada is throttling ({ret_text[:90]})", "sold_out": False}
        err = body.get("errorCode")
        msg = (body.get("displayMessage")
               or (err.get("displayMessage") if isinstance(err, dict) else err)
               or body.get("key"))
        if body.get("success") is False or msg:
            # Lazada's sold-out refusal (seen 2026-12-10):
            # {"key": "P-TRADE-BASIC-INVENTORY-OUT-OF-STOCK", "displayMessage": "Sorry, the product is out of stock."}
            sold_out = ("OUT-OF-STOCK" in str(body.get("key") or "").upper()
                        or "out of stock" in str(msg or "").lower())
            return {"kind": "rejected", "reason": str(msg or "success:false")[:200], "sold_out": sold_out}
        return {"kind": "unclear", "reason": f"reply without an order id: {text[:160]!r}"}

    if _is_challenge(text or ""):
        return {"kind": "challenge", "reason": "anti-bot captcha / punish page"}
    if 400 <= status < 500 and status != 408:
        return {"kind": "rejected", "reason": f"HTTP {status}"}
    return {"kind": "unclear", "reason": f"HTTP {status}, reply starts {(text or '')[:120]!r}"}


def _save_debug(task_id: str, what: str, text: str) -> str:
    """Keeps a page that made request mode stop, so it can be checked later."""
    try:
        DEBUG_DIR.mkdir(exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", task_id)
        path = DEBUG_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}_{safe}_{what}.html"
        path.write_text(text or "", encoding="utf-8")
    except Exception:
        return "(not saved)"
    try:
        return str(path.relative_to(BASE))
    except ValueError:
        return str(path)


def _ms(t0: float) -> str:
    return f"{(time.perf_counter() - t0) * 1000:.0f} ms"


# ==========================================
# MAIN EXECUTE
# ==========================================
async def execute_buy_request(
    task_id: str,
    profile_name: str,
    url: str,
    qty: int,
    limit: int,
) -> bool:
    """
    Attempt a full request-based purchase. See the module docstring for what
    True / False mean. Never raises once Place Order has been sent.
    """
    # Limit guard
    try:
        if ledger.bought_qty(profile_name, url) + qty > limit:
            log_task(task_id, f"Profile '{profile_name}' already at limit of {limit}. Skipping.", "warn")
            return False
    except ledger.LedgerUnreadable as e:
        log_task(task_id, f"purchases.json unreadable ({e}). Skipping.", "error")
        return False

    # ── Step 1: resolve itemId + skuId from URL ──────────────────────────────
    item_id, sku_id = _extract_ids_from_url(url)
    if not item_id or not sku_id:
        log_task(task_id, "Could not parse itemId/skuId from URL. Falling back.", "error")
        return False
    log_task(task_id, f"item={item_id}  sku={sku_id}")

    # ── Step 2: load cookies ──────────────────────────────────────────────────
    log_task(task_id, f"Loading session from {profile_name} (request mode)...")
    t0 = time.perf_counter()
    try:
        cookies = await load_cookies(profile_name)
    except Exception as e:
        log_task(task_id, f"Cookie load failed: {e}", "error")
        return False
    if not cookies:
        log_task(task_id, "Profile has no Lazada cookies at all. Falling back.", "error")
        return False
    log_task(task_id, f"Session loaded in {_ms(t0)}. Opening checkout...")

    jar = _make_cookie_jar(cookies)
    async with httpx.AsyncClient(follow_redirects=True, cookies=jar) as client:

        # ── Step 3: POST to checkout (Buy Now equivalent) ─────────────────────
        buy_params = json.dumps(
            {"items": [{"itemId": item_id, "skuId": sku_id, "quantity": qty, "attributes": None}]},
            separators=(",", ":"),
        )
        t0 = time.perf_counter()
        try:
            resp = await client.post(
                _SHIPPING_URL,
                params={"spm": "a2o42.pdp_revamp.main_page.bottom_bar_main_button"},
                data={"buyParams": buy_params},
                headers=_headers(),
                timeout=15,
            )
        except Exception as e:
            log_task(task_id, f"Checkout POST error: {e}. Falling back.", "error")
            return False

        page = classify_checkout_page(str(resp.url), resp.text)
        kind, reason = page["kind"], page["reason"]
        if kind != "ok":
            saved = _save_debug(task_id, f"checkout_{kind}", resp.text)
            if kind == "logged_out":
                how = (f"With the bot stopped, run: python login.py {profile_name} "
                       f"(or log in in its buyer window during the restock window)")
                log_task(task_id, f"Profile '{profile_name}' is LOGGED OUT ({reason}). {how}", "error")
                await notify.alert(f"⚠️ {task_id}: profile {profile_name} is LOGGED OUT of Lazada, "
                                   f"so it can't buy. {how}")
            elif kind == "unavailable":
                log_task(task_id, f"Lazada says not buyable right now: {reason}. "
                                  f"Browser will double-check. Page saved: {saved}", "warn")
            else:
                log_task(task_id, f"Checkout not reached (HTTP {resp.status_code}, {kind}): {reason}. "
                                  f"Page saved: {saved}", "warn")
            log_task(task_id, "Handing over to the browser buyer.", "warn")
            return False

        titles = ", ".join(str(f.get("title") or "")[:40] for f in page["items"])
        log_task(task_id, f"Checkout ready in {_ms(t0)}: {titles}", "success")
        body = build_place_order_body(page["module"])
        payload = json.dumps(body, separators=(",", ":")).encode("utf-8")

        # ── Step 4: DRY_RUN gate — mirrors the same flag in fast_buyer.py ─────
        if DRY_RUN:
            log_task(task_id, f"[DRY RUN] Checkout reached via requests. Would POST placeOrder "
                              f"({len(payload)} bytes). Stopping before order submit.", "warn")
            return True

        # ── Step 5: place the order ───────────────────────────────────────────
        log_task(task_id, "Placing order (request mode)...")
        t0 = time.perf_counter()
        try:
            order_resp = await client.post(
                _PLACE_ORDER_URL,
                content=payload,
                headers=_place_order_headers(referer=str(resp.url)),
                timeout=httpx.Timeout(30, connect=5),
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
            # The request never reached Lazada: no order, safe to try the browser.
            log_task(task_id, f"Place Order could not connect ({type(e).__name__}). "
                              "No order was sent. Handing over to the browser buyer.", "error")
            return False
        except Exception as e:
            # Sent, but no answer: an order may exist.
            await _record_unconfirmed(task_id, profile_name, url, qty,
                                      f"no reply to Place Order ({type(e).__name__}: {str(e)[:80]})")
            return True

        result = classify_place_order(order_resp.status_code, order_resp.text)
        kind = result["kind"]
        log_task(task_id, f"Place Order answered in {_ms(t0)}: HTTP {order_resp.status_code}, {kind}")

        if kind == "placed":
            order_id = result["order_id"] or result["checkout_id"]
            link = order_page_link(page["module"], result["order_id"])
            log_task(task_id, f"ORDER PLACED via requests! orderId={result['order_id'] or '—'} "
                              f"checkoutId={result['checkout_id'] or '—'}. Pay with PayNow in the Lazada "
                              f"app (To Pay) before it expires.", "success")
            try:
                ledger.append_order({
                    "url": url, "name": task_id, "order_id": order_id,
                    "profile": profile_name, "qty": int(qty or 1),
                    "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "source": "request_buyer", "status": "confirmed",
                })
            except Exception as e:
                log_task(task_id, f"Could not write purchases.json ({e}). Add this order to it by hand!", "error")
            await notify.order_placed(task_id, profile_name, url, qty, order_id, source="request", link=link)
            return True

        saved = _save_debug(task_id, f"placeorder_{kind}", order_resp.text)
        if kind in ("rejected", "challenge"):
            log_task(task_id, f"Lazada did not take the order ({result['reason']}). "
                              f"Reply saved: {saved}. Handing over to the browser buyer.", "warn")
            return False

        await _record_unconfirmed(task_id, profile_name, url, qty, f"{result['reason']} (reply saved: {saved})")
        return True


async def _record_unconfirmed(task_id: str, profile_name: str, url: str, qty: int, why: str,
                              source: str = "request_buyer") -> None:
    """Place Order was sent but the result is unknown. Count it as bought, so
    neither this run nor the browser fallback places a second order."""
    log_task(task_id, f"Place Order outcome UNKNOWN: {why}. Counting it as bought (unconfirmed) "
                      "so no repeat order is placed. Check My Orders; if there is no order, "
                      "delete this entry from purchases.json.", "warn")
    try:
        ledger.append_order({
            "url": url, "name": task_id, "order_id": "", "profile": profile_name,
            "qty": int(qty or 1), "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "source": source, "status": "unconfirmed",
        })
    except Exception as e:
        log_task(task_id, f"Could not write purchases.json ({e}). Add this order to it by hand!", "error")
    await notify.alert(f"⚠️ {task_id} ({profile_name}): Place Order was sent but the result is unknown. "
                       f"Check My Orders for {url}")
