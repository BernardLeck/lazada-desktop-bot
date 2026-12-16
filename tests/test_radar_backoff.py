"""A radar whose CAPTCHA survives a full clearing round (it reappears even after
the reload) pauses before trying again, longer each time, instead of hammering,
and carries on as soon as the CAPTCHA is gone (e.g. solved by hand). Built on
the fake-Lazada radar harness in test_radar.py."""
import asyncio, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
src = (HERE / "test_radar.py").read_text(encoding="utf-8").rsplit("asyncio.run(main())", 1)[0]
g = {"__name__": "harness", "__file__": str(HERE / "test_radar.py")}
exec(compile(src, "test_radar.py", "exec"), g)
monitor, check, said, wait_for, window = g["monitor"], g["check"], g["said"], g["wait_for"], g["window"]
OUT, PDP, CALLS = g["OUT"], g["PDP"], g["CALLS"]

# While STUCK is on, radar A's product page carries a challenge frame (so it is
# still there after a reload). When STUCK goes off, the page removes the frame
# by itself, as if someone solved it by hand.
STUCK = {"on": False}
HOLD_ALL = {"on": False}   # hold every stock call of radar A (a round asks for all 3 products)
STUCK_PAGE = PDP.replace("</body>", """
<iframe src="https://acs-m.lazada.sg/h5/fake/1.0/_____tmd_____/punish?x=1"></iframe>
<script>setInterval(() => fetch('https://www.lazada.sg/__stuck').then(r => r.json()).then(j => {
  if (!j.stuck) document.querySelectorAll('iframe').forEach(f => f.remove());
}), 500);</script></body>""")
orig_make_route = g["make_route"]
def make_route(name):
    inner = orig_make_route(name)
    async def route(r, req):
        if name == "radarA" and HOLD_ALL["on"] and "__fake_stock" in req.url:
            CALLS[name] = CALLS.get(name, 0) + 1
            return await r.fulfill(status=200, content_type="application/json", body='{"hold": true}')
        if name == "radarA" and "__stuck" in req.url:
            return await r.fulfill(status=200, content_type="application/json",
                                   body='{"stuck": %s}' % ("true" if STUCK["on"] else "false"))
        if name == "radarA" and STUCK["on"] and "/products/" in req.url and req.method == "GET":
            return await r.fulfill(status=200, content_type="text/html", body=STUCK_PAGE)
        return await inner(r, req)
    return route
g["make_route"] = make_route

monitor.RADAR_BACKOFF_SECONDS = 4
monitor.RADAR_BACKOFF_MAX_SECONDS = 8

def times(text, since):
    return [t for t, s in OUT if t >= since and text in s]

async def main():
    monitor.WINDOWS = window(True)
    task = asyncio.create_task(monitor.monitor_stock())
    await wait_for(lambda: len(said("checking your variant")) >= 2, 40)
    t = time.monotonic()
    STUCK["on"] = True
    g["HOLD_ONCE"]["radarA"] = True                       # A gets challenged ... and stays challenged
    def third_round_started():          # 2 pauses, and the round that follows the 2nd one
        paused = times("radarA: still challenged. Trying again", t)
        return len(paused) >= 2 and any(r > paused[1] for r in times("radarA: CAPTCHA. Clearing", t))
    ok = await wait_for(third_round_started, 150)
    check("challenge survives the reload: radar A pauses instead of retrying at once", ok is not None)
    paused = times("radarA: still challenged. Trying again", t)
    retried = times("radarA: CAPTCHA. Clearing", t)
    gaps = []
    for p in paused[:2]:
        nxt = [r for r in retried if r > p]
        if nxt:
            gaps.append(round(nxt[0] - p, 1))
    check(f"pauses between rounds grow: {gaps} (expected >= 4 s, then >= 8 s)",
          len(gaps) == 2 and gaps[0] >= 3.5 and gaps[1] >= 7.5, gaps)
    # False recovery: the challenge leaves the page, but the first check is still
    # held (as on 2026-12-16 14:48). The next rest must stay long, not restart.
    held_at = CALLS.get("radarA", 0)
    HOLD_ALL["on"] = True
    STUCK["on"] = False
    ok = await wait_for(lambda: CALLS.get("radarA", 0) > held_at, 60)
    STUCK["on"] = True                                    # ... and the challenge is back
    await asyncio.sleep(1)
    HOLD_ALL["on"] = False
    t3 = time.monotonic()
    def paused_again():
        p = times("radarA: still challenged. Trying again", t3)
        return p and any(r > p[0] for r in times("radarA: CAPTCHA. Clearing", t3))
    ok = await wait_for(paused_again, 90)
    p = times("radarA: still challenged. Trying again", t3)
    gap = round(min(r for r in times("radarA: CAPTCHA. Clearing", t3) if r > p[0]) - p[0], 1) if ok else None
    check(f"after a false recovery the rest stays at the longest ({gap} s, expected >= 8 s)",
          gap is not None and gap >= 7.5, gap)
    # Solved by hand: the frame disappears; radar A must check stock again.
    before = CALLS.get("radarA", 0)
    STUCK["on"] = False
    back = await wait_for(lambda: CALLS.get("radarA", 0) > before + 2, 60)
    check(f"once the CAPTCHA is gone, radar A checks stock again ({back}s)", back is not None)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

asyncio.run(main())
print("\nFAILURES:", g["fails"])
