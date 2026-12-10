"""Hermetic test of monitor.monitor_stock against a FAKE Lazada.
Radars are throw-away headless profiles; every request is answered by this
script or aborted. Warm buyers / launcher are recorders. Discord is off."""
import asyncio, datetime, json, sys, tempfile, time, types
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.modules["bot_logger"] = types.SimpleNamespace(setup=lambda *a, **k: None, write_line=lambda *a, **k: None)
sys.path.insert(0, str(PROJECT))

OUT = []
class Rec:
    def __init__(self, o): self.o = o
    def write(self, s):
        if s.strip(): OUT.append((time.monotonic(), s.strip()))
        return self.o.write(s)
    def flush(self): self.o.flush()
    def __getattr__(self, n): return getattr(self.o, n)
sys.stdout = Rec(sys.stdout)

import monitor, ledger, warm_buyer

tmp = Path(tempfile.mkdtemp())
ledger.LEDGER_PATH = tmp / "p.json"; ledger.LOCK_PATH = tmp / "p.lock"
monitor.DISCORD_WEBHOOK_URL = ""
ALERTS = []
async def fake_alert(t): ALERTS.append(t); print(f"[ALERT] {t}")
monitor.alert = fake_alert
LOGIN_CHECKS = []
async def fake_logins(): LOGIN_CHECKS.append(1)
monitor.check_buyer_logins = fake_logins
LAUNCHES = []
async def fake_launch(url, skip_profiles=()): LAUNCHES.append((time.monotonic(), url, tuple(skip_profiles)))
monitor.run_buyer_process = fake_launch

U1 = "https://www.lazada.sg/products/pdp-i111-s222.html"
U2 = "https://www.lazada.sg/products/pdp-i333-s444.html"
ROWS = [warm_buyer.Row("TaskOne", "pA", U1), warm_buyer.Row("TaskTwo", "pB", U2)]
warm_buyer.read_task_rows = lambda: [warm_buyer.Row(r.task_id, r.profile, r.url, r.qty, r.limit) for r in ROWS]

POOLS = []
class DummyPool:
    def __init__(self, p, alert): self.warm, self.triggers, self.started, self.rows = set(), [], False, {}; POOLS.append(self)
    def warm_profiles(self): return set(self.warm)
    def trigger(self, url):
        self.triggers.append((time.monotonic(), url)); return 1 if self.started else 0
    def start_warm_up(self, rows): self.started = True; self.warm = {r.profile for r in rows}
    async def shutdown(self): self.started = False; self.warm = set()
    def summary(self): return "dummy"
warm_buyer.WarmPool = DummyPool

STOCK = {U1: {"want": 0, "other": 0}, U2: {"want": 0, "other": 0}}
HOLD_ONCE = {}     # radar name -> True: next stock call is held + challenge frame shown
CALLS = {}

PDP = """<html><body><h1>fake product</h1><script>
window.lib = {mtop: {request: function(opts, ok, fail) {
  fetch('https://www.lazada.sg/__fake_stock?path=' + encodeURIComponent(opts.data.path))
    .then(r => r.json()).then(j => {
      if (j.hold) {   // like Lazada's anti-bot hook: challenge frame, request never answered
        const f = document.createElement('iframe');
        f.src = 'https://acs-m.lazada.sg/h5/fake/1.0/_____tmd_____/punish?x=1';
        document.body.appendChild(f); return;
      }
      ok({data: {module: j.module}});
    }).catch(e => fail({ret: [String(e)]}));
}}};
</script></body></html>"""

def module_for(url):
    want = url.split("-s")[1].split(".")[0]; s = STOCK[url]
    q = lambda m: {"limit": {"max": m, "min": 1}, "type": "default"}
    return {"product": {"title": f"Fake {want}"},
            "skuInfos": {"0": {"skuId": want, "quantity": q(s["want"])}, want: {"skuId": want, "quantity": q(s["want"])},
                         "999": {"skuId": "999", "quantity": q(s["other"])}}}

def make_route(name):
    async def route(r, req):
        u = req.url
        if "__fake_stock" in u:
            CALLS[name] = CALLS.get(name, 0) + 1
            if HOLD_ONCE.pop(name, False):
                return await r.fulfill(status=200, content_type="application/json", body='{"hold": true}')
            path = u.split("path=")[1]
            from urllib.parse import unquote
            url = unquote(path)
            return await r.fulfill(status=200, content_type="application/json", body=json.dumps({"module": module_for(url)}))
        if "/products/" in u and req.method == "GET":
            return await r.fulfill(status=200, content_type="text/html", body=PDP)
        if "_____tmd_____" in u:
            return await r.fulfill(status=200, content_type="text/html", body="<html><body>challenge</body></html>")
        await r.abort()
    return route

real_ap = monitor.async_playwright
class APWrap:
    def __init__(self): self.cm = real_ap()
    async def __aenter__(self):
        p = await self.cm.__aenter__()
        orig = p.chromium.launch_persistent_context
        async def lpc(**kw):
            name = Path(kw["user_data_dir"]).name
            kw["headless"] = True; kw["service_workers"] = "block"
            ctx = await orig(**kw)
            await ctx.route("**/*", make_route(name))
            return ctx
        p.chromium.launch_persistent_context = lpc
        return p
    async def __aexit__(self, *a): return await self.cm.__aexit__(*a)
monitor.async_playwright = APWrap

monitor.RADAR_PROFILES = [str(tmp / "radarA"), str(tmp / "radarB")]
monitor.FAST_POLL_SECONDS = 0.3
monitor.CHECK_TIMEOUT_SECONDS = 2
monitor.HEARTBEAT_SECONDS = 4

fails = 0
def check(name, cond, extra=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if extra and not cond else ""))
    fails += (not cond)

def said(text, since=0.0):
    return [t for t, s in OUT if t >= since and text in s]

async def wait_for(cond, timeout):
    t = time.monotonic()
    while time.monotonic() - t < timeout:
        if cond(): return time.monotonic() - t
        await asyncio.sleep(0.05)
    return None

def window(inside):
    now = datetime.datetime.now(monitor.SGT)
    if inside:
        a, b = (now - datetime.timedelta(hours=1)).time(), (now + datetime.timedelta(hours=1)).time()
        return [(a, b, a, b)]
    a, b = (now + datetime.timedelta(hours=2)).time(), (now + datetime.timedelta(hours=3)).time()
    return [(a, b, a, b)]

async def run_in_window():
    monitor.WINDOWS = window(True)
    task = asyncio.create_task(monitor.monitor_stock())
    ok = await wait_for(lambda: len(said("checking your variant")) >= 2, 40)
    check("both products report a variant-level check", ok is not None, [s for _, s in OUT[-8:]])
    check("warm buyers started for the window", POOLS and POOLS[-1].started)
    check("no login check at startup inside a window", not LOGIN_CHECKS)
    pool = POOLS[-1]

    # other variant in stock: must NOT fire
    t = time.monotonic(); STOCK[U1]["other"] = 7
    await asyncio.sleep(2.5)
    check("other variant restocked: no buy fired", not [x for x in pool.triggers if x[0] >= t and x[1] == U1])

    # our variant in stock
    t = time.monotonic(); STOCK[U1]["want"] = 50
    lat = await wait_for(lambda: [x for x in pool.triggers if x[0] >= t and x[1] == U1], 5)
    # Buyers fire BEFORE the restock line is printed: give the line a moment.
    await wait_for(lambda: said("RESTOCK DETECTED by", t), 3)
    check(f"our variant restocked: warm buyer fired ({lat}s)", lat is not None and lat < 2)
    check("restock line printed once, with a timestamp", len(said("RESTOCK DETECTED by", t)) == 1
          and said("stock 0 -> 50", t))
    check("no launcher while the profile is warm", not [x for x in LAUNCHES if x[0] >= t])
    await asyncio.sleep(1.5)
    check("still in stock: only one restock line", len(said("RESTOCK DETECTED by", t)) == 1)
    STOCK[U1]["want"] = 0; STOCK[U1]["other"] = 0
    await asyncio.sleep(1.5)
    t = time.monotonic(); STOCK[U1]["want"] = 3
    await wait_for(lambda: said("RESTOCK DETECTED by", t), 5)
    check("sold out then back: detected again", len(said("RESTOCK DETECTED by", t)) == 1)
    STOCK[U1]["want"] = 0

    # radar A's request held behind a challenge: B keeps watching
    a, b = [Path(x).name for x in monitor.RADAR_PROFILES]
    HOLD_ONCE[a] = True
    blocked = await wait_for(lambda: said(f"{a} is blocked") or said(f"radarA is blocked"), 10)
    check(f"held request counted as blocked after the timeout ({blocked}s)", blocked is not None)
    t = time.monotonic(); STOCK[U2]["want"] = 9
    lat = await wait_for(lambda: [x for x in pool.triggers if x[0] >= t and x[1] == U2], 6)
    # Buyers fire BEFORE the restock line is printed: give the line a moment.
    await wait_for(lambda: said("RESTOCK DETECTED by", t), 3)
    check(f"while radar A clears its CAPTCHA, radar B catches a restock ({lat}s)", lat is not None
          and said("RESTOCK DETECTED by", t) and "radarB" in said_text("RESTOCK DETECTED by", t))
    STOCK[U2]["want"] = 0

    # both held: blind notice, then back
    await wait_for(lambda: said("Checking stock again") or True, 0)
    HOLD_ONCE[a] = True; HOLD_ONCE[b] = True
    t = time.monotonic()
    blind = await wait_for(lambda: said("Every radar is clearing a CAPTCHA", t), 20)
    check("both radars stuck: says stock isn't being checked", blind is not None)
    back = await wait_for(lambda: said("Checking stock again after", t), 60)
    check(f"radars recover by themselves ({back}s)", back is not None)
    t2 = time.monotonic()
    await wait_for(lambda: said("💓", t2), monitor.HEARTBEAT_SECONDS + 3)
    hb = said_text("💓", t2)
    check("heartbeat shows checks/min, stock and CAPTCHA counts", "checks/min" in hb and "TaskOne" in hb and "CAPTCHAs:" in hb, hb[:200])
    check("startup says the radars are loading (not a CAPTCHA)", said("Radar browsers are loading") and said("Radar ready. Checking stock."))
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

def said_text(text, since=0.0):
    hits = [s for t, s in OUT if t >= since and text in s]
    return hits[-1] if hits else ""

async def run_outside_window():
    monitor.WINDOWS = window(False)
    monitor.OFF_WINDOW_POLL_SECONDS = 1
    LOGIN_CHECKS.clear()
    for u in STOCK: STOCK[u] = {"want": 0, "other": 0}
    task = asyncio.create_task(monitor.monitor_stock())
    await wait_for(lambda: len(said("checking your variant", time.monotonic() - 30)) >= 2, 40)
    check("outside windows: logins checked at startup", LOGIN_CHECKS)
    pool = POOLS[-1]
    check("outside windows: warm buyers not started", not pool.started)
    t = time.monotonic(); STOCK[U2]["want"] = 4
    lat = await wait_for(lambda: [x for x in LAUNCHES if x[0] >= t and x[1] == U2], 8)
    check(f"outside windows: restock caught and sent to the launcher ({lat}s)", lat is not None)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

async def main():
    await run_in_window()
    await run_outside_window()
    print("\nFAILURES:", fails)

asyncio.run(main())
