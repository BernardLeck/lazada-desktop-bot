"""
captcha.py  —  unified CAPTCHA solver

Supported providers (set "captcha_provider" in secrets.json):
  "capsolver"   https://capsolver.com
  "2captcha"    https://2captcha.com
  "capmonster"  https://capmonster.cloud

All three support reCAPTCHA v2, image grid challenges, and GeeTest.
Swap providers by changing one key in secrets.json — no code changes needed.
"""

import asyncio
import base64
import re
import httpx
from bot_secrets import load_secrets

_s = load_secrets()
PROVIDER    = (_s.get("captcha_provider") or "capsolver").lower()
_KEYS = {
    "capsolver":  _s.get("capsolver_api_key",  ""),
    "2captcha":   _s.get("2captcha_api_key",   ""),
    "capmonster": _s.get("capmonster_api_key", ""),
}

# CapSolver and CapMonster share the same task-based JSON API format.
_TASK_API = {
    "capsolver":  "https://api.capsolver.com",
    "capmonster": "https://api.capmonster.cloud",
}

# ==========================================
# TASK-BASED API  (CapSolver / CapMonster)
# ==========================================
async def _task_api_solve(provider: str, task: dict) -> str | None:
    base = _TASK_API[provider]
    key  = _KEYS[provider]
    async with httpx.AsyncClient() as client:
        resp = await client.post(f"{base}/createTask",
                                 json={"clientKey": key, "task": task}, timeout=30)
        data = resp.json()
        if data.get("errorId") != 0:
            print(f"  [captcha/{provider}] createTask error: {data.get('errorCode')} — {data.get('errorDescription')}", flush=True)
            return None
        tid = data["taskId"]
        for _ in range(30):
            await asyncio.sleep(2)
            r = await client.post(f"{base}/getTaskResult",
                                  json={"clientKey": key, "taskId": tid}, timeout=30)
            res = r.json()
            if res.get("status") == "ready":
                return res.get("solution") or {}
    print(f"  [captcha/{provider}] task {tid} timed out after 60s", flush=True)
    return None


# ==========================================
# 2CAPTCHA API  (older REST style)
# ==========================================
async def _2captcha_solve(params: dict) -> str | None:
    key = _KEYS["2captcha"]
    async with httpx.AsyncClient() as client:
        in_resp = await client.post("https://2captcha.com/in.php",
                                    data={"key": key, **params}, timeout=30)
        text = in_resp.text
        if not text.startswith("OK|"):
            print(f"  [captcha/2captcha] in.php error: {text[:120]}", flush=True)
            return None
        captcha_id = text.split("|")[1]
        for _ in range(30):
            await asyncio.sleep(2)
            res = await client.get("https://2captcha.com/res.php",
                                   params={"key": key, "action": "get", "id": captcha_id},
                                   timeout=30)
            if res.text.startswith("OK|"):
                return res.text.split("|")[1]
            if res.text != "CAPCHA_NOT_READY":
                return None
    return None


# ==========================================
# PUBLIC INTERFACE  (tries all providers in fallback order)
# ==========================================
def _provider_order() -> list[str]:
    """Configured provider first, then the other two with valid keys."""
    others = [p for p in ("capsolver", "capmonster", "2captcha") if p != PROVIDER and _KEYS.get(p)]
    return [PROVIDER] + others


async def _solve_recaptcha_v2_with(provider: str, site_url: str, site_key: str) -> str | None:
    if provider in ("capsolver", "capmonster"):
        sol = await _task_api_solve(provider, {
            "type": "ReCaptchaV2TaskProxyLess",
            "websiteURL": site_url,
            "websiteKey": site_key,
        })
        return (sol or {}).get("gRecaptchaResponse")
    if provider == "2captcha":
        return await _2captcha_solve({
            "method": "userrecaptcha",
            "googlekey": site_key,
            "pageurl": site_url,
        })
    return None


async def _solve_geetest_with(provider: str, site_url: str, params: dict) -> dict | None:
    if provider in ("capsolver", "capmonster"):
        if params.get("version") == 4:
            task = {
                "type": "GeetestTaskProxyLess",
                "websiteURL": site_url,
                "geetestApiServerSubdomain": "gcaptcha4.geetest.com",
                "version": 4,
                "initParameters": {"captcha_id": params["captchaId"]},
            }
        else:
            task = {
                "type": "GeetestTaskProxyLess",
                "websiteURL": site_url,
                "gt": params["gt"],
                "challenge": params["challenge"],
            }
        return await _task_api_solve(provider, task)
    if provider == "2captcha":
        if params.get("version") == 4:
            token = await _2captcha_solve({
                "method": "geetest_v4",
                "captcha_id": params["captchaId"],
                "pageurl": site_url,
            })
        else:
            token = await _2captcha_solve({
                "method": "geetest",
                "gt": params["gt"],
                "challenge": params["challenge"],
                "pageurl": site_url,
            })
        return {"validate": token} if token else None
    return None


async def solve_recaptcha_v2(site_url: str, site_key: str) -> str | None:
    """Returns a gRecaptchaResponse token. Tries all configured providers in fallback order."""
    for provider in _provider_order():
        result = await _solve_recaptcha_v2_with(provider, site_url, site_key)
        if result:
            if provider != PROVIDER:
                print(f"  [captcha] {PROVIDER} failed — solved via {provider}", flush=True)
            return result
    return None


async def solve_geetest(site_url: str, params: dict) -> dict | None:
    """
    params must contain either:
      v3: {"version": 3, "gt": "...", "challenge": "..."}
      v4: {"version": 4, "captchaId": "..."}
    Returns the solution dict. Tries all configured providers in fallback order.
    """
    for provider in _provider_order():
        result = await _solve_geetest_with(provider, site_url, params)
        if result:
            if provider != PROVIDER:
                print(f"  [captcha] {PROVIDER} failed — solved via {provider}", flush=True)
            return result
    return None


def _grid_keyword(prompt: str) -> str:
    """'Select all squares with motorcycles' → 'motorcycles' (for CapSolver's ML model)."""
    cleaned = re.sub(
        r'^(?:select all (?:squares|images) with|please click each image containing)\s*',
        '', prompt, flags=re.IGNORECASE
    ).rstrip('.').strip()
    return cleaned or prompt


async def _solve_grid_with(provider: str, b64: str, prompt: str, rows: int, cols: int) -> list[int] | None:
    """Returns 1-indexed cell numbers to click, or None on failure."""
    if provider == "capsolver":
        # CapSolver ML model only recognises a narrow set of object types.
        # Try it, but failures are silent — 2captcha human workers are the
        # reliable fallback for anything CapSolver doesn't support.
        sol = await _task_api_solve(provider, {
            "type": "ReCaptchaV2Classification",
            "image": b64,
            "question": _grid_keyword(prompt),
        })
        if sol and sol.get("objects"):
            return sol["objects"]
    elif provider == "capmonster":
        return None  # no grid task type
    elif provider == "2captcha":
        # JSON API — human workers solve any image type in 15–60 s
        key = _KEYS["2captcha"]
        async with httpx.AsyncClient() as client:
            resp = await client.post("https://api.2captcha.com/createTask",
                                     json={"clientKey": key, "task": {
                                         "type": "GridTask",
                                         "body": b64,
                                         "comment": prompt,
                                         "rows": rows,
                                         "columns": cols,
                                     }}, timeout=30)
            data = resp.json()
            if data.get("errorId") != 0:
                print(f"  [captcha/2captcha] GridTask error: {data.get('errorCode')} — {data.get('errorDescription')}", flush=True)
                return None
            tid = data["taskId"]
            for _ in range(60):  # poll every 1 s instead of 2 s (faster detection)
                await asyncio.sleep(1)
                r = await client.post("https://api.2captcha.com/getTaskResult",
                                      json={"clientKey": key, "taskId": tid}, timeout=30)
                res = r.json()
                if res.get("status") == "ready":
                    sol = res.get("solution", {})
                    return sol.get("click") or sol.get("objects")
        print(f"  [captcha/2captcha] grid timed out", flush=True)
    return None


async def solve_recaptcha_grid(image_bytes: bytes, prompt: str, rows: int = 3, cols: int = 3) -> list[int] | None:
    """Send reCAPTCHA image grid to solvers. 2captcha is tried first for grids
    since CapSolver's ML only covers a narrow set of object types."""
    b64 = base64.b64encode(image_bytes).decode()
    # Put 2captcha first for grid tasks — human workers handle everything
    grid_order = ["2captcha"] + [p for p in _provider_order() if p != "2captcha"]
    for provider in grid_order:
        result = await _solve_grid_with(provider, b64, prompt, rows, cols)
        if result:
            if provider != PROVIDER:
                print(f"  [captcha] {PROVIDER} failed grid — solved via {provider}", flush=True)
            return result
    return None


def api_key() -> str:
    """Returns the active provider's key — useful for callers that need it raw."""
    return _KEYS.get(PROVIDER, "")
