"""Monitor-level test of timed tasks on the fake-Lazada radar harness:
 - only timed tasks: no radar opened; buyer warmed before start, closed after;
 - a row with an unreadable start_time is reported and not used;
 - mixed: radar watches restock tasks only; timed row added to the warm buyers when due."""
import asyncio, datetime, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
src = (HERE / "test_radar.py").read_text(encoding="utf-8")
src = src.rsplit("asyncio.run(main())", 1)[0]
g = {"__name__": "harness", "__file__": str(HERE / "test_radar.py")}
exec(compile(src, "test_radar.py", "exec"), g)
monitor, warm_buyer, POOLS, LOGIN_CHECKS = g["monitor"], g["warm_buyer"], g["POOLS"], g["LOGIN_CHECKS"]
said, wait_for, window, check, U1, U2 = g["said"], g["wait_for"], g["window"], g["check"], g["U1"], g["U2"]

CALLS = []
DummyPool = warm_buyer.WarmPool
class RecPool(DummyPool):
    def start_warm_up(self, rows):
        CALLS.append(("warm", time.time(), sorted(r.task_id for r in rows)))
        super().start_warm_up(rows)
    async def shutdown(self):
        CALLS.append(("shutdown", time.time(), []))
        await super().shutdown()
warm_buyer.WarmPool = RecPool

ROWS = []
def read_rows():
    out = []
    for r in ROWS:
        c = warm_buyer.Row(r.task_id, r.profile, r.url, r.qty, r.limit)
        c.start_at, c.max_price, c.problem = r.start_at, r.max_price, r.problem
        out.append(c)
    return out
warm_buyer.read_task_rows = read_rows
warm_buyer.TIMED_WARM_MINUTES = 0.25      # 15 s
warm_buyer.TIMED_KEEP_SECONDS = 5

async def only_timed():
    monitor.WINDOWS = window(False)
    LOGIN_CHECKS.clear(); CALLS.clear()
    start = time.time() + 25
    bad = warm_buyer.Row("Typo", "pX", U2); bad.problem = "start_time 'tomorow' isn't like 2026-12-12 00:00:00"
    ROWS[:] = [warm_buyer.Row("Flash", "pT", U1, start_at=start, max_price=5.0), bad]
    n_radar_before = len([1 for _, s in g["OUT"] if "Radar ready" in s])
    task = asyncio.create_task(monitor.monitor_stock())
    ok = await wait_for(lambda: [c for c in CALLS if c[0] == "warm"], 40)
    warm = [c for c in CALLS if c[0] == "warm"]
    check("unreadable start_time reported, row not used", said("Typo: start_time") and all("Typo" not in c[2] for c in CALLS))
    check("logins checked at startup (nothing warm yet)", LOGIN_CHECKS)
    check(f"timed buyer warmed {start - warm[0][1]:.0f}s before the start" if warm else "timed buyer warmed",
          ok is not None and warm[0][2] == ["Flash"] and 0 < start - warm[0][1] <= 16)
    closed = await wait_for(lambda: [c for c in CALLS if c[0] == "shutdown"], 30)
    sd = [c for c in CALLS if c[0] == "shutdown"]
    check("closed after its keep time", closed is not None and sd[0][1] >= start + 5)
    check("no radar opened when there are only timed tasks",
          len([1 for _, s in g["OUT"] if "Radar ready" in s]) == n_radar_before)
    task.cancel(); await asyncio.gather(task, return_exceptions=True)

async def mixed():
    monitor.WINDOWS = window(True)
    CALLS.clear()
    start = time.time() + 30
    ROWS[:] = [warm_buyer.Row("Restock1", "pA", U1), warm_buyer.Row("Flash", "pT", U2, start_at=start, max_price=5.0)]
    task = asyncio.create_task(monitor.monitor_stock())
    await wait_for(lambda: said("checking your variant", time.monotonic() - 40), 40)
    check("radar watches the restock task only", said_text("Radar:").startswith("📡 Radar: 1 products"))
    first = CALLS[0] if CALLS else None
    check("window open: warm buyers for the restock task only", first and first[2] == ["Restock1"], CALLS)
    ok = await wait_for(lambda: any(c[0] == "warm" and c[2] == ["Flash", "Restock1"] for c in CALLS), 40)
    check("timed task joins the warm buyers when due", ok is not None, CALLS)
    task.cancel(); await asyncio.gather(task, return_exceptions=True)

def said_text(text):
    hits = [s for _, s in g["OUT"] if text in s]
    return hits[-1] if hits else ""

async def main():
    await only_timed()
    await mixed()
    print("\nFAILURES:", g["fails"])

asyncio.run(main())
