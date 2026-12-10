"""Purchase ledger (purchases.json) used by fast_buyer.py.

Format (the same one the archived lazbot_buyer.py used, so it still works if
that bot is ever brought back):
    {"orders": [{"url", "name", "order_id", "profile", "qty", "ts", ...}, ...]}

A row with "profile": null counts against EVERY profile (a purchase we can't
attribute must not become a licence to buy again).

Writes re-read the file, append, and replace it atomically (temp file + rename)
while holding a lock file, so two buyers finishing together can't overwrite
each other and a crash mid-write can't leave a half-written ledger.
"""
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

BASE = Path(__file__).resolve().parent
LEDGER_PATH = BASE / "purchases.json"
LOCK_PATH = BASE / "purchases.json.lock"


class LedgerUnreadable(Exception):
    """purchases.json exists but can't be parsed."""


def _migrate(raw: dict) -> dict:
    """Converts the two old shapes into {"orders": [...]}."""
    orders = []
    for key, rec in raw.items():
        if not isinstance(rec, dict):
            continue
        if str(key).startswith("http"):
            # lazbot_buyer's legacy {url: {...}} rows: no profile -> count for everyone
            orders.append({
                "url": key, "name": rec.get("name", ""), "order_id": rec.get("order_id", ""),
                "profile": None, "qty": int(rec.get("qty", 1) or 1), "ts": rec.get("ts", ""),
            })
        else:
            # fast_buyer's old {profile: {url: qty}} rows
            for url, qty in rec.items():
                if isinstance(qty, (int, float)) and qty > 0:
                    orders.append({"url": url, "name": "", "order_id": "", "profile": key,
                                   "qty": int(qty), "ts": ""})
    return {"orders": orders}


def read_ledger() -> dict:
    """Returns {"orders": [...]}. Raises LedgerUnreadable if the file is corrupt."""
    if not LEDGER_PATH.exists():
        return {"orders": []}
    try:
        raw = json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        raise LedgerUnreadable(str(e)) from e
    if not isinstance(raw, dict):
        raise LedgerUnreadable("top level is not a JSON object")
    if isinstance(raw.get("orders"), list):
        return raw
    return _migrate(raw)


def bought_qty(profile: str, url: str) -> int:
    """Units of `url` already ordered by `profile` (unattributed rows included)."""
    n = 0
    for o in read_ledger().get("orders", []):
        if o.get("url") == url and o.get("profile") in (None, profile):
            n += int(o.get("qty", 1) or 1)
    return n


@contextmanager
def _locked(timeout: float = 10.0, stale_after: float = 30.0):
    deadline = time.time() + timeout
    while True:
        try:
            os.close(os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except FileExistsError:
            try:
                if time.time() - LOCK_PATH.stat().st_mtime > stale_after:
                    LOCK_PATH.unlink(missing_ok=True)  # left behind by a crashed run
                    continue
            except FileNotFoundError:
                continue
            if time.time() > deadline:
                raise TimeoutError(f"{LOCK_PATH.name} busy for over {timeout:.0f}s")
            time.sleep(0.05)
    try:
        yield
    finally:
        LOCK_PATH.unlink(missing_ok=True)


def _write_atomic(data: dict) -> None:
    tmp = LEDGER_PATH.with_name(f"{LEDGER_PATH.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    for _ in range(20):
        try:
            os.replace(tmp, LEDGER_PATH)
            return
        except PermissionError:
            time.sleep(0.05)  # Windows: another process is reading the file right now
    os.replace(tmp, LEDGER_PATH)


def _append(order: dict) -> dict:
    try:
        data = read_ledger()
    except LedgerUnreadable as e:
        backup = LEDGER_PATH.with_name(f"purchases.corrupt-{time.strftime('%Y%m%d-%H%M%S')}.json")
        os.replace(LEDGER_PATH, backup)
        print(f"[ledger] purchases.json was unreadable ({e}). Kept it as {backup.name} "
              f"and started a new one. Copy any old orders back by hand.")
        data = {"orders": []}
    data.setdefault("orders", []).append(order)
    _write_atomic(data)
    return data


def append_order(order: dict) -> dict:
    """Adds one order to purchases.json; returns the whole ledger as written."""
    try:
        with _locked():
            return _append(order)
    except TimeoutError:
        print("[ledger] Lock busy for 10s. Writing anyway so the order isn't lost.")
        return _append(order)
