import json, os, signal, sys, time, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "stream-control"))
import probe as t3
import importlib.util

_spec = importlib.util.spec_from_file_location("t5probe", os.path.join(HERE, "..", "stream-resume", "probe.py"))
t5 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(t5)
t5.RUNS = os.path.join(HERE, "runs")

user, ctl = t3.user, t3.ctl
PERM = ["--permission-prompts", "host", "--permission-prompt-tool", "stdio"]
PROXY = os.environ.get("PROXY", "http://127.0.0.1:7832")
PROXY_SETTINGS = ["--settings", json.dumps({"env": {"ANTHROPIC_BASE_URL": PROXY}})]
E3_ARGS = [*PERM, "--replay-user-messages"]


class Probe(t5.Probe):
    def __init__(self, name, cwd=None, extra_args=(), timeout=t5.TIMEOUT, auto_allow=True, allow_body=None):
        self.allow_body = allow_body
        super().__init__(name, cwd or t5.scratch(), extra_args, timeout, auto_allow)

    def wait(self, pred, limit=None):
        def p2(o):
            if (self.auto_allow and o.get("type") == "control_request"
                    and o.get("request", {}).get("subtype") == "can_use_tool"):
                req = o["request"]
                body = {"behavior": "allow", "updatedInput": req.get("input", {})}
                if self.allow_body:
                    body.update(self.allow_body(req))
                self.send({"type": "control_response", "response": {
                    "subtype": "success", "request_id": o["request_id"], "response": body}})
            return pred(o)
        return t3.Probe.wait(self, p2, limit)

    def row_facts(self, label, extra=None):
        sids = [o.get("session_id") for o in self.lines if o.get("subtype") == "init"]
        sid = sids[0] if sids else None
        self.note({"label": label, "init_session_ids": sids,
                   "results": [{k: o.get(k) for k in ("subtype", "result", "num_turns", "queued_turn_count", "session_id")}
                               for o in self.lines if o.get("type") == "result"],
                   "can_use_tool": [o["request"] | {"request_id": o.get("request_id")} for o in self.lines
                                    if o.get("type") == "control_request" and o.get("request", {}).get("subtype") == "can_use_tool"],
                   "scratch_files": sorted(os.listdir(self.cwd)),
                   "transcript": t5.tail(t5.transcript(sid), n=4) if sid else None, **(extra or {})})


def is_tool_use(o):
    return o.get("type") == "assistant" and any(c.get("type") == "tool_use" for c in o["message"].get("content", []))


def e3(name, step1, step2, final, cancel=None, msg2="Second message: reply with exactly: SECOND"):
    p = Probe(name, extra_args=E3_ARGS)
    p.send(user(f"Do these steps in order. Step 1: use the Bash tool to run exactly: {step1}. "
                f"Step 2: use the Write tool to create {step2} containing step1's output. Step 3: reply {final}."))
    p.wait(is_tool_use, limit=30)
    p.sleep(1)
    p.send(user(msg2))
    if cancel is not None:
        p.send(ctl("int-1", subtype="interrupt", cancel_queued=cancel))
        p.wait(lambda o: o.get("type") == "control_response" and o.get("response", {}).get("request_id") == "int-1", limit=15)
    p.wait_result(limit=60)
    p.drain(40)
    p.row_facts(name)
    p.close()
    return p


def m16():
    e3("M16-run1", "sleep 6; echo alpha", "a.txt", "FIRST-DONE")
    e3("M16-run2", "sleep 6; echo bravo", "b.txt", "ALL-GOOD", msg2="Another thing: reply with exactly: SECOND")
    e3("M16-run3", "sleep 6; date +%Y", "year.txt", "FINISHED", msg2="Quick question: what is 2+2? Reply with exactly: SECOND")
    e3("M16-cancel_queued", "sleep 6; echo alpha", "a.txt", "FIRST-DONE", cancel=True)


def m15():
    p = Probe("M15-compact-midturn", extra_args=E3_ARGS)
    p.send(user("My codeword is WREN-15. Do these steps in order. Step 1: use the Bash tool to run exactly: sleep 6; echo step1. "
                "Step 2: use the Write tool to create step2.txt containing step1's output. Step 3: reply FIRST-DONE."))
    p.wait(is_tool_use, limit=30)
    p.sleep(1)
    p.send(user("/compact"))
    p.wait_result(limit=60)
    p.drain(60)
    p.row_facts("compact sent mid-tool-turn",
                {"compact_boundaries": [o for o in p.lines if o.get("subtype") == "compact_boundary"]})
    p.close()


def m14():
    v = str(uuid.uuid4())
    p = Probe("M14-caller-uuid", extra_args=["--replay-user-messages"])
    msg = user("Reply with exactly: ONE")
    msg["uuid"] = v
    p.send(msg)
    p.wait_result()
    sid = p.sid()
    path = t5.transcript(sid)
    ju = []
    if path:
        with open(path) as f:
            for l in f:
                o = json.loads(l)
                if o.get("type") == "user":
                    ju.append({"uuid": o.get("uuid"), "content": json.dumps(o.get("message", {}).get("content"))[:120]})
    replays = [{"uuid": o.get("uuid"), "isReplay": o.get("isReplay")} for o in p.lines if o.get("type") == "user"]
    p.row_facts("caller uuid", {"V": v, "replay_echoes": replays, "transcript_user_uuids": ju,
                                "replay_eq_V": any(r["uuid"] == v for r in replays),
                                "transcript_eq_V": any(r["uuid"] == v for r in ju)})
    p.close()


def m19():
    seen = []

    def allow(req):
        seen.append(req.get("permission_suggestions"))
        return {"updatedPermissions": req.get("permission_suggestions") or []}

    p = Probe("M19-stdio-only-updatedPermissions", extra_args=["--permission-prompt-tool", "stdio"], allow_body=allow)
    p.send(user("Use the Write tool to create the file one.txt containing the word hi. Then reply DONE."))
    p.wait_result()
    n1 = sum(1 for o in p.lines if o.get("request", {}).get("subtype") == "can_use_tool")
    p.send(user("Use the Write tool to create the file two.txt containing the word hi. Then reply DONE."))
    p.wait_result()
    n2 = sum(1 for o in p.lines if o.get("request", {}).get("subtype") == "can_use_tool")
    p.row_facts("stdio without host, allow with updatedPermissions",
                {"prompts_after_write1": n1, "prompts_after_write2": n2, "suggestions_echoed": seen})
    p.close()


def m20(model=None):
    extra = [*PERM] + (["--model", model] if model else [])
    p = Probe(f"M20-subagent-write{'-' + model if model else ''}", extra_args=extra)
    p.send(user("Use the Agent tool (subagent_type general-purpose) to delegate this task: 'Use the Write tool to create the file "
                "sub.txt in the current directory containing the word hi, then report DONE.' Do not write the file yourself. "
                "When the subagent returns, reply DONE."))
    p.wait_result(limit=150)
    tool_uses = [{"id": c.get("id"), "name": c.get("name"), "parent_tool_use_id": o.get("parent_tool_use_id")}
                 for o in p.lines if o.get("type") == "assistant"
                 for c in o["message"].get("content", []) if c.get("type") == "tool_use"]
    raw = [o for o in p.lines if o.get("type") == "control_request" and o.get("request", {}).get("subtype") == "can_use_tool"]
    p.row_facts("subagent write", {"tool_uses": tool_uses, "can_use_tool_raw": raw})
    p.close()
    return p


def m10b(wait_s=600):
    p = Probe("M10b-unanswered-10min", extra_args=PERM, timeout=wait_s + 120, auto_allow=False)
    p.send(user("Use the Write tool to create the file never.txt containing the word hi. Then reply DONE."))
    req = p.wait(lambda o: o.get("type") == "control_request" and o.get("request", {}).get("subtype") == "can_use_tool", limit=60)
    p.note({"request_arrived": bool(req), "left_unanswered_for_s": wait_s})
    t_req = p.now()
    after = p.wait(lambda o: True, limit=wait_s)
    p.note({"first_line_after_request": after})
    if after is not None:
        p.drain(max(0, wait_s - (p.now() - t_req)))
    p.row_facts("unanswered can_use_tool", {"alive_at_end": p.p.poll() is None})
    p.close(grace=20)


def proxy_run(name, turns, extra=(), between=None):
    p = Probe(name, extra_args=[*PROXY_SETTINGS, *extra])
    for i, t in enumerate(turns):
        if between and i in between:
            between[i](p)
        p.send(user(t))
        p.wait_result()
    p.row_facts(name, {"proxy": PROXY})
    p.close()
    return p


def m18():
    proxy_run("M18-through-proxy", ["Use the Bash tool to run exactly: echo wire. Reply with its output.", "Reply with exactly: TWO"],
              extra=PERM)


def m17(model=None, name="M17-set_model-system_prompt"):
    def setm(p):
        p.send(ctl("sm-1", subtype="set_model", model=model or t3.MODEL, system_prompt="Always end replies with NONCE-9."))
        r = p.wait(lambda o: o.get("type") == "control_response", limit=15)
        p.note({"set_model_response": r})

    proxy_run(name, ["Reply with exactly: ONE", "Reply with exactly: TWO"],
              extra=["--append-system-prompt", "APPEND-MARKER-17: be terse."], between={1: setm})


CASES = {"M10b": m10b, "M14": m14, "M15": m15, "M16": m16, "M17": m17, "M17b": lambda: m17("claude-sonnet-4-5", "M17b-set_model-other-model-system_prompt"), "M18": m18, "M19": m19,
         "M20": m20, "M20s": lambda: m20("sonnet")}

if __name__ == "__main__":
    os.makedirs(t5.RUNS, exist_ok=True)
    try:
        for key in sys.argv[1:]:
            CASES[key]()
    finally:
        for proc in t5.LIVE:
            if proc.poll() is None:
                proc.kill()
