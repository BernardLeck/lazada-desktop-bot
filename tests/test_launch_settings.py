"""Launch settings for buyers and radars: real Chrome without a proxy; with a
password proxy, bundled Chromium by default (Chrome drops proxy logins,
2026-12-15), real Chrome only if PROXIED_PROFILES_USE_CHROME is switched on.
No browser is started: the launcher is a recorder."""
import asyncio, sys, types
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.modules["bot_logger"] = types.SimpleNamespace(setup=lambda *a, **k: None, write_line=lambda *a, **k: None)
sys.path.insert(0, str(PROJECT))
import fast_buyer as fb
import monitor

fails = 0
def check(name, cond, extra=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if not cond else ""))
    fails += (not cond)

seen = []
class FakePage:
    async def add_init_script(self, s): pass
class FakeCtx:
    pages = []
    async def new_page(self): return FakePage()
class FakeChromium:
    async def launch_persistent_context(self, **kw): seen.append(kw); return FakeCtx()
p = types.SimpleNamespace(chromium=FakeChromium())
fb.log_task = lambda *a, **k: None

async def no_ready(*a, **k): pass
monitor.get_radar_ready = no_ready

async def main():
    fb.PROXIES = {"profP": "1.2.3.4:12323:u:p"}
    await fb.launch_profile(p, "profP")
    await fb.launch_profile(p, "profH")
    monitor.RADAR_PROXIES = {"radarP": "5.6.7.8:12323:u:p"}
    await monitor.open_radar(p, "radarP", "https://x")
    await monitor.open_radar(p, "radarH", "https://x")
    fb.PROXIES = {"profW": "9.9.9.9:12323"}               # IP-whitelisted: no password
    await fb.launch_profile(p, "profW")
    monitor.RADAR_PROXIES = {"radarW": "8.8.8.8:12323"}
    await monitor.open_radar(p, "radarW", "https://x")
    fb.PROXIED_PROFILES_USE_CHROME = True
    fb.PROXIES = {"profP": "1.2.3.4:12323:u:p"}
    await fb.launch_profile(p, "profP")

asyncio.run(main())
buyer_proxy, buyer_home, radar_proxy, radar_home, buyer_wl, radar_wl, buyer_chrome = seen
check("parse: password proxy", fb.parse_proxy("1.2.3.4:80:u:p") == {"server": "http://1.2.3.4:80", "username": "u", "password": "p"})
check("parse: IP-whitelisted proxy has no login", fb.parse_proxy("1.2.3.4:80") == {"server": "http://1.2.3.4:80"})
check("parse: junk is ignored", all(fb.parse_proxy(x) is None for x in ("", None, "1.2.3.4", "1.2.3.4:http", "a:1:b", "1.2.3.4:80:u:")))
check("buyer with an IP-whitelisted proxy: REAL Chrome, through the proxy, no login",
      buyer_wl.get("channel") == "chrome" and buyer_wl["proxy"] == {"server": "http://9.9.9.9:12323"}, buyer_wl)
check("radar with an IP-whitelisted proxy: REAL Chrome, through the proxy",
      radar_wl.get("channel") == "chrome" and radar_wl["proxy"] == {"server": "http://8.8.8.8:12323"}, radar_wl)
check("buyer with a password proxy: bundled Chromium, through the proxy (default)",
      "channel" not in buyer_proxy and buyer_proxy["proxy"]["server"] == "http://1.2.3.4:12323", buyer_proxy)
check("buyer without a proxy: real Chrome, no proxy", buyer_home.get("channel") == "chrome" and "proxy" not in buyer_home)
check("radar with a password proxy: bundled Chromium, through the proxy",
      "channel" not in radar_proxy and radar_proxy["proxy"]["server"] == "http://5.6.7.8:12323", radar_proxy)
check("radar without a proxy: real Chrome", radar_home.get("channel") == "chrome" and "proxy" not in radar_home)
check("radars still hide Chrome's automation banner", radar_home.get("ignore_default_args") == ["--enable-automation"])
check("switch on: proxied buyer in real Chrome", buyer_chrome.get("channel") == "chrome" and "proxy" in buyer_chrome)
check("profiles open from the bot folder", buyer_home["user_data_dir"] == str(fb.BASE / "profH"))
print("\nFAILURES:", fails)
