"""Error-guard tests, on top of the fake-Lazada radar harness (test_radar_fake.py):
 1. an unexpected error in one radar round is logged and the radar carries on;
 2. if monitor_stock crashes, main() alerts and restarts it (Ctrl+C still stops)."""
import asyncio, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
src = (HERE / "test_radar.py").read_text(encoding="utf-8")
src = src.rsplit("asyncio.run(main())", 1)[0]
g = {"__name__": "harness", "__file__": str(HERE / "test_radar.py")}
exec(compile(src, "test_radar.py", "exec"), g)
monitor, STOCK, U1, POOLS = g["monitor"], g["STOCK"], g["U1"], g["POOLS"]
said, wait_for, window, check = g["said"], g["wait_for"], g["window"], g["check"]

async def guard_test():
    monitor.WINDOWS = window(True)
    real = monitor.check_for_captcha
    boom = {"armed": False, "fired": 0}
    async def flaky(page):
        if boom["armed"]:
            boom["armed"] = False; boom["fired"] += 1
            raise RuntimeError("Execution context was destroyed (injected)")
        return await real(page)
    monitor.check_for_captcha = flaky
    task = asyncio.create_task(monitor.monitor_stock())
    await wait_for(lambda: len(said("checking your variant")) >= 2, 40)
    boom["armed"] = True
    ok = await wait_for(lambda: said("Radar round failed, carrying on"), 10)
    check("an error in one round is logged, not fatal", ok is not None and not task.done())
    t = time.monotonic(); STOCK[U1]["want"] = 5
    pool = POOLS[-1]
    lat = await wait_for(lambda: [x for x in pool.triggers if x[0] >= t and x[1] == U1], 6)
    check(f"after the error the radar still catches a restock ({lat}s)", lat is not None)
    task.cancel(); await asyncio.gather(task, return_exceptions=True)
    monitor.check_for_captcha = real

asyncio.run(guard_test())

# main(): crash -> alert -> restart; second run ends normally
calls, alerts, sleeps = [], [], []
async def fake_monitor():
    calls.append(1)
    if len(calls) == 1:
        raise ValueError("boom (injected)")
async def fake_alert(t): alerts.append(t)
monitor.monitor_stock = fake_monitor
monitor.alert = fake_alert
real_sleep = monitor.time.sleep
monitor.time.sleep = lambda s: sleeps.append(s)
monitor.main()
monitor.time.sleep = real_sleep
check("crash -> one alert, restart after 10 s, second run ends normally",
      len(calls) == 2 and len(alerts) == 1 and "crashed" in alerts[0] and sleeps == [10], (calls, alerts, sleeps))
print("\nFAILURES:", g["fails"])
