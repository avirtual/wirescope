"""/_admin subagent rows: recent ones listed, older ones folded into one line."""
import sys, time
from proxylab import views

FAILS = 0
def ck(name, got, want):
    global FAILS
    ok = got == want
    FAILS += not ok
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f": got {got!r}, want {want!r}"))

now = time.time()
subs = [{"key": str(h), "last_seen": now - h * 3600, "est_usd": 0.5} for h in (30, 1, 50, 2, 3, 5, 8, 12, 80)]
shown, hidden = views._admin_subs(subs, now)
ck("at most MAX_SHOWN, newest first", [s["key"] for s in shown], ["1", "2", "3", "5", "8"])
ck("rest folded, newest first", [s["key"] for s in hidden], ["12", "30", "50", "80"])
ck("nothing lost", len(shown) + len(hidden), len(subs))
old = [{"key": "a", "last_seen": now - 2 * 86400}]
ck("older than max age is hidden even when few", views._admin_subs(old, now), ([], old))
ck("empty", views._admin_subs([], now), ([], []))
print(f"TOTALS: {5 - FAILS} pass, {FAILS} fail, 5 tests")
sys.exit(1 if FAILS else 0)
