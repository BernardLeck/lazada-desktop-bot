"""
clock.py  —  Lazada's server clock, for timed tasks

Lazada's own time API (mtop.common.getTimestamp) answers in milliseconds.
We take a few samples and keep the one with the fastest round trip:

    offset = your PC's time - Lazada's time      (seconds; + = your PC is ahead)

so Lazada's "now" is time.time() - offset, and a sale starting at Lazada time T
starts at local time T + offset. Measured 2026-12-10: this PC was +0.26 s ahead.
"""
import time

import httpx

TIME_URL = "https://acs-m.lazada.sg/h5/mtop.common.gettimestamp/1.0/"


async def measure_offset(samples: int = 5):
    """Returns (offset_seconds, round_trip_seconds), or None if Lazada didn't answer."""
    best = None
    async with httpx.AsyncClient(timeout=5) as client:
        for _ in range(samples):
            t0 = time.time()
            try:
                r = await client.get(TIME_URL)
                t1 = time.time()
                server = int(r.json()["data"]["t"]) / 1000
            except Exception:
                continue
            rtt = t1 - t0
            offset = (t0 + rtt / 2) - server
            if best is None or rtt < best[1]:
                best = (offset, rtt)
    return best
