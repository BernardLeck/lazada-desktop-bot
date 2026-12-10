"""
Runs every test in this folder (each in its own process) and prints a summary:

    python tests/run_all.py            (all, a few minutes)
    python tests/run_all.py launcher   (only files whose name contains "launcher")

The tests use throw-away headless browsers and a fake Lazada built from
synthetic data (fixtures.py): no real profile, account, secrets.json,
purchases.json or Discord message is touched, and nothing is ever ordered.
Run them after changing the bot, before trusting it with a drop.
"""
import re
import subprocess
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
HERE = Path(__file__).resolve().parent


def main() -> int:
    wanted = sys.argv[1:]
    tests = [t for t in sorted(HERE.glob("test_*.py")) if not wanted or any(w in t.name for w in wanted)]
    bad = 0
    for t in tests:
        t0 = time.time()
        try:
            p = subprocess.run([sys.executable, "-I", "-u", str(t)], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=900)
            out, code = p.stdout + p.stderr, p.returncode
        except subprocess.TimeoutExpired as e:
            out, code = str(e.stdout or "") + "\n(timed out after 15 min)", -1
        passed = len(re.findall(r"(?:^|\r)PASS ", out, re.M))
        found = re.findall(r"FAILURES: (\d+)", out)
        ok = code == 0 and found and int(found[-1]) == 0
        print(f"{t.name:26} {'ok' if ok else 'FAILED':7} {passed:3} passed   ({time.time() - t0:.0f}s)", flush=True)
        if not ok:
            bad += 1
            for line in re.findall(r"FAIL [^\r\n]*", out)[:10]:
                print("     ", line)
            if not found:
                print("      didn't finish. Last output:\n" + out[-1500:])
    print(f"\n{len(tests) - bad} of {len(tests)} test files passed." if tests else "No tests matched.")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
