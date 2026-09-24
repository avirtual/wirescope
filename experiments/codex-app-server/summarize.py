import json
import sys

SKIP = {"mcpServer/startupStatus/updated", "account/rateLimits/updated", "remoteControl/status/changed", "hook/started", "hook/completed", "skills/changed", "app/list/updated"}


def short(m):
    if "method" in m:
        p = m.get("params", {})
        meth = m["method"]
        if meth in SKIP:
            return None
        if meth.endswith("Delta") or meth.endswith("/delta"):
            return "%s %r" % (meth, p.get("delta"))
        item = p.get("item")
        if item:
            extra = item.get("text") or item.get("command") or item.get("changes") or item.get("content") or item.get("summary")
            return "%s %s %s %s" % (meth, item.get("type"), item.get("status", ""), json.dumps(extra)[:200])
        if meth == "turn/completed":
            t = p["turn"]
            return "turn/completed status=%s err=%s items=%s" % (t["status"], t.get("error"), [(i["type"], i.get("text", "")[:80]) for i in t.get("items", [])])
        if meth == "thread/tokenUsage/updated":
            return "tokenUsage last=%s" % json.dumps(p["tokenUsage"]["last"])
        tag = "REQ id=%s " % m["id"] if "id" in m else ""
        return tag + meth + " " + json.dumps(p)[:300]
    if "result" in m:
        return "resp id=%s %s" % (m["id"], json.dumps(m["result"])[:300])
    if "error" in m:
        return "ERR id=%s %s" % (m["id"], json.dumps(m["error"])[:300])
    return json.dumps(m)[:300]


for path in sys.argv[1:]:
    print("##", path)
    for line in open(path):
        r = json.loads(line)
        m = r["m"]
        if r["d"] == "out":
            print(r["t"], ">>", json.dumps(m)[:300])
        elif r["d"] == "in":
            s = short(m)
            if s:
                print(r["t"], "<<", s)
        elif r["d"] in ("meta", "note"):
            print(r["t"], "--", json.dumps(m)[:300])
