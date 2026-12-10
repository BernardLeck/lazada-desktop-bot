"""launcher.py runs the right tasks.csv rows: only the restocked URL, never a
profile a warm buyer holds (--skip-profile), never timed or max-price rows.
Uses its own temporary tasks.csv; the buy functions are stubs."""
import asyncio, sys, tempfile, types
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.modules["bot_logger"] = types.SimpleNamespace(setup=lambda *a, **k: None, write_line=lambda *a, **k: None)
sys.path.insert(0, str(PROJECT))
import launcher

U1 = "https://www.lazada.sg/products/pdp-i1-s2.html"
U2 = "https://www.lazada.sg/products/pdp-i3-s4.html"
tasks = Path(tempfile.mkdtemp()) / "tasks.csv"
tasks.write_text(
    "task_id,profile_name,url,quantity,limit,start_time,max_price\n"
    f"A,p1,{U1},1,1,,\n"
    f"B,p2,{U1},1,1,,\n"
    f"Timed,p3,{U1},1,1,2026-12-12 00:00:00,\n"
    f"Capped,p4,{U1},1,1,,25.00\n"
    f"Other,p5,{U2},1,1,,\n", encoding="utf-8")
launcher.TASKS_CSV = tasks

ran = []
async def fake_request(task_id, profile, url, qty, limit): ran.append(task_id); return True
async def fake_browser(*a, **k): ran.append("BROWSER")
launcher.execute_buy_request = fake_request
launcher.execute_buy = fake_browser

fails = 0
def check(name, cond, extra=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if not cond else ""))
    fails += (not cond)

def run(*args):
    ran.clear()
    sys.argv = ["launcher.py", "--auto", *args]
    asyncio.run(launcher.run_all_tasks())
    return sorted(ran)

check("only rows for the restocked URL; timed and max-price rows skipped", run("--url", U1) == ["A", "B"], ran)
check("--skip-profile leaves a warm buyer's profile alone", run("--url", U1, "--skip-profile", "p1") == ["B"], ran)
check("several --skip-profile", run("--url", U1, "--skip-profile", "p1", "--skip-profile", "p2") == [], ran)
check("another URL", run("--url", U2) == ["Other"], ran)
print("\nFAILURES:", fails)
