"""
Synthetic Lazada pages and replies for the tests — built here from scratch, so
no real name, address, phone, payment method or session data is in the repo.

They copy the SHAPE of what Lazada really sent on 2026-12-10:
  * checkout page: window.__initData__ = {"module": {data, hierarchy, linkage}}
    ("Ultron" protocol 2.0), items with `valid`, orderTotal with `payment.pay`
  * Place Order body (from a recorded real order): {hierarchy:{structure},
    data:{}, linkage:{common:{compress, submitParams}, signature}}
  * anti-bot challenge reply: JS redirect to .../_____tmd_____/punish + rgv587_flag
  * sold-out refusal: {"key": "P-TRADE-BASIC-INVENTORY-OUT-OF-STOCK", ...}
"""
import base64
import gzip
import hashlib
import json

ITEM_ID, SKU_ID = "3136170438", "21360658686"
PRODUCT_URL = f"https://www.lazada.sg/products/pdp-i{ITEM_ID}-s{SKU_ID}.html"
TOTAL = "$4.49"

# Component kinds as in the real page / recorded Place Order (hashes made up).
_STRUCTURE = {
    "root_10000": ["container_10008"],
    "container_10008": ["leftContainer_10009", "rightContainer_10010"],
    "leftContainer_10009": ["addressV2_DELIVERY#2", "package_0001"],
    "package_0001": ["delivery_0001", "item_0001"],
    "rightContainer_10010": ["paymentCard_11021", "orderSummary_10005", "orderTotal_1"],
    "addressV2_DELIVERY#2": [],
    "orderSummary_10005": [],
    "orderTotal_1": [],
}


def _submit_params() -> str:
    raw = json.dumps({"terminal": {"platform": "pc"}, "nameSpace": "test", "userAssign": {}}).encode()
    b64 = base64.b64encode(gzip.compress(raw)).decode()
    return "^^$$" + hashlib.md5(raw).hexdigest() + "{$_$}" + b64


def _init_data(valid: bool = True, total: str = TOTAL) -> dict:
    data = {
        "item_0001": {"tag": "item", "fields": {
            "title": "Test USB-C Cable (synthetic)", "itemId": ITEM_ID,
            "sku": {"skuId": SKU_ID, "skuText": "Black, 1M"},
            "quantity": {"quantity": 1}, "valid": valid, "stockTip": {}, "restriction": False}},
        "orderTotal_1": {"tag": "orderTotal", "fields": {
            "payment": {"pay": total, "title": "Total:"},
            "backURL": "https://my-m.lazada.sg/order/order-detail?wh_weex=true&tradeOrderId={orderId}"}},
        "addressV2_DELIVERY#2": {"tag": "addressV2", "fields": {
            "name": "Test Buyer", "phone": "80000000", "address": "1 Test Street, Singapore 000000"}},
        "paymentCard_11021": {"tag": "paymentCard", "fields": {"paymentMethodList": {}}},
        "delivery_0001": {"tag": "delivery", "fields": {}},
        "package_0001": {"tag": "package", "fields": {}},
        "orderSummary_10005": {"tag": "orderSummary", "fields": {}},
        "root_10000": {"tag": "root", "fields": {}},
        "container_10008": {"tag": "container", "fields": {}},
        "leftContainer_10009": {"tag": "leftContainer", "fields": {}},
        "rightContainer_10010": {"tag": "rightContainer", "fields": {}},
    }
    return {
        "module": {
            "endpoint": {"mode": "PC", "protocolVersion": "2.0"},
            "reload": True,
            "data": data,
            "hierarchy": {"component": [], "root": "root_10000", "structure": _STRUCTURE},
            "linkage": {
                "common": {"compress": True, "queryParams": "q=test", "submitParams": _submit_params()},
                "input": [], "request": [], "signature": "0123456789abcdef0123456789abcdef", "submitref": "test",
            },
        },
        "success": True, "errorCode": None, "retry": False, "repeated": False, "notSuccess": False,
    }


def checkout_page(valid: bool = True, total: str = TOTAL) -> str:
    init = json.dumps(_init_data(valid, total), separators=(",", ":"))
    return ("<!DOCTYPE html><html><head><title>Checkout (synthetic)</title></head><body>"
            f"<h1>checkout</h1><script>window.__initData__ = {init};</script></body></html>")


CHECKOUT_OK = checkout_page()
CHECKOUT_SOLDOUT = checkout_page(valid=False)

# The anti-bot reply to POST /shipping (shape of the real one).
CHALLENGE_REPLY = (
    '<script>sessionStorage.x5referer = window.location.href;var url = window.location.protocol + '
    '"//checkout.lazada.sg//shipping/_____tmd_____/punish?x5secdata=TESTDATA&x5step=1";'
    'window.location.replace(url);window._config_ = {"action":"captcha"};</script><!--rgv587_flag:sm-->'
)

GETUSER_LOGGED_IN = json.dumps({"module": {"id": 1, "name": "Test User"}, "success": True, "errorCode": None,
                                "retry": False, "repeated": False, "notSuccess": False})
GETUSER_ANON = json.dumps({"module": None, "success": True, "errorCode": None,
                           "retry": False, "repeated": False, "notSuccess": False})

PLACE_ORDER_OUT_OF_STOCK = {
    "key": "P-TRADE-BASIC-INVENTORY-OUT-OF-STOCK", "errorCodeParams": [],
    "logMessage": "ErrorCode: <P-TRADE-BASIC-INVENTORY-OUT-OF-STOCK> , ErrorCode message: <null>",
    "displayMessage": "Sorry, the product is out of stock.", "bizParams": {},
}

# Lazada's anti-bot GATEWAY blocking Place Order mid-restock (shape of the real
# reply, 2026-12-11; message text and token made up). No order exists.
PLACE_ORDER_GATEWAY_BLOCK = {
    "ret": ["FAIL_SYS_USER_VALIDATE", "RGV587_ERROR::SM::too busy, please retry later (synthetic)"],
    "data": {"url": "https://checkout.lazada.sg:443//placeOrder/_____tmd_____/punish?x5secdata=TESTDATA&x5step=1"},
}

# Shape of the Place Order body the real button sent (recorded order, values removed).
CAPTURED_PLACE_ORDER_SHAPE = {
    "hierarchy": {"structure": {k: [] for k in _STRUCTURE}},
    "data": {},
    "linkage": {"common": {"compress": True, "submitParams": "x"}, "signature": "x"},
}
