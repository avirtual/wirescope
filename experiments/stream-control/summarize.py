import json, sys
def short(m):
    t = m.get("type"); st = m.get("subtype")
    if t == "system" and st == "init":
        return f"init model={m.get('model')} permissionMode={m.get('permissionMode')} slash_commands={len(m.get('slash_commands') or [])}"
    if t == "assistant":
        c = m["message"].get("content", [])
        parts = [(x.get("type"), (x.get("text") or x.get("name") or "")[:80], x.get("input")) for x in c if x.get("type") != "thinking"]
        return f"assistant model={m['message'].get('model')} {parts}" if parts else None
    if t == "result":
        return f"result {st} is_error={m.get('is_error')} cost={m.get('total_cost_usd')} turns={m.get('num_turns')} stop={m.get('stop_reason')} out_tok={(m.get('usage') or {}).get('output_tokens')} result={str(m.get('result'))[:160]!r} errors={m.get('errors')}"
    if t == "stream_event":
        return None
    if t == "system" and st == "thinking_tokens":
        return None
    return json.dumps(m)[:400]
for path in sys.argv[1:]:
    print("#####", path)
    se = 0
    for l in open(path):
        r = json.loads(l); m = r.get("msg")
        if isinstance(m, dict):
            if m.get("type") == "stream_event":
                se += 1
                continue
            s = short(m) if r["dir"] == "out" else json.dumps(m)[:300]
            if s: print(r["t"], r["dir"], s)
        else:
            print(r["t"], r["dir"], str(m or r.get("argv") or r.get("rc"))[:300])
    if se: print("stream_events:", se)
