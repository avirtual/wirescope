import json
import sys

SKIP = {"session/contextUsage", "usage/changed", "session/viewHealthChanged", "skill/changed", "session/listChanged"}


def short(m):
    if "method" in m:
        p = m.get("params", {})
        meth = m["method"]
        if meth in SKIP:
            return None
        tag = "REQ id=%s " % m["id"] if "id" in m else ""
        if meth == "item/delta":
            return "item/delta %s %r" % (p.get("field"), p.get("delta"))
        item = p.get("item")
        if item:
            extra = item.get("text") or item.get("commandText") or item.get("args") or item.get("message") or item.get("toolName")
            return "%s %s %s %s %s" % (meth, item.get("kind"), item.get("status", ""), item.get("toolName", ""), json.dumps(extra)[:200])
        if meth == "turn/completed":
            return "turn/completed %s terminal=%s reason=%s err=%s usage=%s" % (p.get("turnId"), p.get("terminal"), p.get("reason"), json.dumps(p.get("error")), json.dumps(p.get("usage")))
        if meth == "session/tokenUsage":
            return "tokenUsage model=%s usage=%s" % (p.get("modelId"), json.dumps(p.get("usage")))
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
        elif r["d"] in ("meta", "note", "err", "raw"):
            print(r["t"], "--", r["d"], json.dumps(m)[:300])
