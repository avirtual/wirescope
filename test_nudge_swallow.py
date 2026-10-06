#!/usr/bin/env python3
import http.server
import json
import os
import socket
import sys
import tempfile
import threading

STUB_SEEN = []


def _ev(name, data):
    return f"event: {name}\ndata: {json.dumps(data)}\n\n"


THINKING_ONLY_SSE = "".join([
    _ev("message_start", {"type": "message_start", "message": {
        "id": "msg_up", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
        "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 5, "output_tokens": 0, "cache_read_input_tokens": 4096}}}),
    _ev("content_block_start", {"type": "content_block_start", "index": 0,
                                "content_block": {"type": "thinking", "thinking": "", "signature": ""}}),
    _ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                "delta": {"type": "thinking_delta", "thinking": "hmm"}}),
    _ev("content_block_stop", {"type": "content_block_stop", "index": 0}),
    _ev("message_delta", {"type": "message_delta",
                          "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                          "usage": {"output_tokens": 3}}),
    _ev("message_stop", {"type": "message_stop"}),
]).encode()


class _Stub(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        STUB_SEEN.append({"path": self.path, "body": raw})
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(THINKING_ONLY_SSE)))
        self.end_headers()
        self.wfile.write(THINKING_ONLY_SSE)


with socket.socket() as _s:
    _s.bind(("127.0.0.1", 0))
    PORT = _s.getsockname()[1]
_srv = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), _Stub)
threading.Thread(target=_srv.serve_forever, daemon=True).start()

LOG_DIR = tempfile.mkdtemp(prefix="nudge-logs-")
os.environ["LOG_DIR"] = LOG_DIR
os.environ["WARMTH_DB"] = os.path.join(tempfile.mkdtemp(prefix="nudge-db-"), "w.sqlite")
os.environ.pop("SWALLOW_EMPTY_NUDGE", None)
os.environ.pop("WIRESCOPE_PASSTHROUGH", None)

import logproxy as lp  # noqa: E402
from proxylab import core as core_mod  # noqa: E402
from proxylab import hints as hints_mod  # noqa: E402
from proxylab import report as report_mod  # noqa: E402
from proxylab import transforms as t  # noqa: E402
from proxylab import writer as writer_mod  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

core_mod.UPSTREAM = f"http://127.0.0.1:{PORT}"

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


NUDGE = t.NUDGE_TEXT
PATH = "/v1/messages?beta=true"
SID = "5e55a0a1-0000-4000-8000-00000000abcd"
META = {"user_id": json.dumps({"device_id": "dev", "account_uuid": "acct",
                               "session_id": SID})}
CC = {"type": "ephemeral", "ttl": "1h"}


HIST = [{"role": "user", "content": [{"type": "text", "text": "do the thing"}]},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "plan", "signature": "s0"},
                                          {"type": "text", "text": "On it."}]}]
TOOL_USE = {"type": "tool_use", "id": "toolu_01Gb", "name": "Bash",
            "input": {"command": "echo x >> journal.md"}}
TOOL_RESULT = {"tool_use_id": "toolu_01Gb", "type": "tool_result",
               "content": "(Bash completed with no output)", "is_error": False}
NUDGE_BLOCK = {"type": "text", "text": NUDGE, "cache_control": CC}
DM = "[agent:from clodex] ticket t1434 landed"


def req(messages, stream=True, system="You are Claude Code, Anthropic's official CLI."):
    b = {"model": "claude-opus-5-5", "max_tokens": 64000, "metadata": META,
         "system": [{"type": "text", "text": system}], "messages": messages}
    if stream is not None:
        b["stream"] = stream
    return b


def with_cc(msg):
    c = msg["content"]
    if isinstance(c, str):
        return {**msg, "content": [{"type": "text", "text": c, "cache_control": CC}]}
    return {**msg, "content": c[:-1] + [{**c[-1], "cache_control": CC}]}


PRIOR_TOOL = req(HIST + [{"role": "assistant", "content": [TOOL_USE]},
                         {"role": "user", "content": [TOOL_RESULT]}])
NUDGE_TOOL = req(HIST + [{"role": "assistant", "content": [TOOL_USE]},
                         {"role": "user", "content": [TOOL_RESULT, NUDGE_BLOCK]}])
PRIOR_DM = req(HIST + [{"role": "user", "content": DM}])
NUDGE_DM = req(HIST + [{"role": "user", "content": [{"type": "text", "text": DM + "\n"}, NUDGE_BLOCK]}])
PRIOR_TXT_TOOL = req(HIST + [{"role": "assistant", "content": [
                                 {"type": "text", "text": "Both tickets are still open."}, TOOL_USE]},
                             {"role": "user", "content": [TOOL_RESULT]},
                             {"role": "system", "content": "First privately list what you need next."}])
NUDGE_TXT_TOOL = req(HIST + [{"role": "assistant", "content": [
                                 {"type": "text", "text": "Both tickets are still open."},
                                 {**TOOL_USE, "cache_control": CC}]},
                             {"role": "user", "content": [TOOL_RESULT, NUDGE_BLOCK]}])


def decide(prior, cand, sid=SID, routed=True):
    t._NUDGE_PRIOR.clear()
    if prior is not None:
        t._nudge_note_forwarded(t._nudge_pre(prior, PATH, routed), SID)
    return t._nudge_swallow_decision(t._nudge_pre(cand, PATH, routed), sid)


print("[match]")
check("tool_result tail after the prior main-line request: swallowed",
      decide(PRIOR_TOOL, NUDGE_TOOL) == {"tail": "tool_result"})
check("bundled [agent:from] text + NUDGE equal to the prior last message: swallowed",
      decide(PRIOR_DM, NUDGE_DM) == {"tail": "bundled"})
check("text+tool_use assistant, prior had a trailing system message: swallowed",
      decide(PRIOR_TXT_TOOL, NUDGE_TXT_TOOL) == {"tail": "tool_result"})
check("bare nudge string after the prior request: swallowed",
      decide(PRIOR_DM, req(HIST + [{"role": "user", "content": DM},
                                   {"role": "user", "content": NUDGE}])) == {"tail": "bare"})
check("cache_control moved and string content vs text block: still equal",
      decide(req(HIST[:1] + [with_cc(HIST[1])] + [{"role": "user", "content": DM}]),
             NUDGE_DM) == {"tail": "bundled"})

print("[forward]")
check("no previous request: forwarded", decide(None, NUDGE_TOOL) is None)
check("previous request is another session's: forwarded",
      decide(PRIOR_TOOL, NUDGE_TOOL, sid="other-session") is None)
check("candidate differs in history: forwarded",
      decide(PRIOR_TOOL, req([{"role": "user", "content": [{"type": "text", "text": "do another thing"}]}]
                             + NUDGE_TOOL["messages"][1:])) is None)
check("candidate differs in the tool_result: forwarded",
      decide(PRIOR_TOOL, req(HIST + [{"role": "assistant", "content": [TOOL_USE]},
                                     {"role": "user", "content": [{**TOOL_RESULT, "content": "changed"},
                                                                  NUDGE_BLOCK]}])) is None)
check("bundled text differs from the prior last message: forwarded",
      decide(PRIOR_DM, req(HIST + [{"role": "user", "content": [
          {"type": "text", "text": DM + " and more\n"}, NUDGE_BLOCK]}])) is None)
check("bundled text without the CLI's newline join: forwarded",
      decide(PRIOR_DM, req(HIST + [{"role": "user", "content": [
          {"type": "text", "text": DM}, NUDGE_BLOCK]}])) is None)
check("extra system-reminder block before the nudge: forwarded",
      decide(PRIOR_TOOL, req(HIST + [{"role": "assistant", "content": [TOOL_USE]},
                                     {"role": "user", "content": [
                                         TOOL_RESULT,
                                         {"type": "text", "text": "<system-reminder>\nx\n</system-reminder>\n"},
                                         NUDGE_BLOCK]}])) is None)
typed = req(PRIOR_DM["messages"] + [{"role": "assistant", "content": [{"type": "text", "text": "Noted."}]},
                                    {"role": "user", "content": NUDGE}])
check("user types the literal NUDGE after an assistant reply with text: forwarded",
      decide(PRIOR_DM, typed) is None)
check("system message new in the nudge request before a bare nudge: forwarded",
      decide(PRIOR_DM, req(PRIOR_DM["messages"] + [{"role": "system", "content": "new"},
                                                   {"role": "user", "content": NUDGE}])) is None)
check("nudge with a suffix in the same block: forwarded",
      decide(PRIOR_TOOL, req(HIST + [{"role": "assistant", "content": [TOOL_USE]},
                                     {"role": "user", "content": [
                                         TOOL_RESULT, {"type": "text", "text": NUDGE + " also: hi"}]}])) is None)
check("nudge with a prefix in the same block: forwarded",
      decide(PRIOR_TOOL, req(HIST + [{"role": "assistant", "content": [TOOL_USE]},
                                     {"role": "user", "content": [
                                         TOOL_RESULT, {"type": "text", "text": "hi\n" + NUDGE}]}])) is None)
check("count_tokens path: forwarded",
      t._nudge_pre(NUDGE_TOOL, "/v1/messages/count_tokens", True) is None)
check("non-stream request: forwarded (the CLI rejects an empty non-stream reply)",
      decide(PRIOR_TOOL, {**NUDGE_TOOL, "stream": False}) is None
      and decide(PRIOR_TOOL, {k: v for k, v in NUDGE_TOOL.items() if k != "stream"}) is None)

print("[trailing system]")
FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "nudge")


def fixture(name):
    with open(os.path.join(FIX, name + ".request.json")) as fh:
        return json.load(fh)


SS_PRIOR, SS_NUDGE = fixture("sessionstart.prior"), fixture("sessionstart.nudge")
UPS_PRIOR, UPS_NUDGE = fixture("userpromptsubmit.prior"), fixture("userpromptsubmit.nudge")
check("wire fixtures end in a system message after the user message carrying NUDGE",
      all(r["messages"][-1]["role"] == "system" for r in (SS_PRIOR, SS_NUDGE, UPS_PRIOR, UPS_NUDGE))
      and all(r["messages"][-2]["content"][-1]["text"] == NUDGE for r in (SS_NUDGE, UPS_NUDGE)))
check("SessionStart hook context trailing the nudge (wire 27163/27166): swallowed",
      decide(SS_PRIOR, SS_NUDGE) == {"tail": "bundled"})
check("UserPromptSubmit hook context trailing the nudge (wire 18389/18390): swallowed",
      decide(UPS_PRIOR, UPS_NUDGE) == {"tail": "bundled"})
HOOK = {"role": "system", "content": "PostToolUse:Bash hook additional context: ok"}
check("tool_result tail with a trailing system message: swallowed",
      decide(req(PRIOR_TOOL["messages"] + [HOOK]), req(NUDGE_TOOL["messages"] + [HOOK]))
      == {"tail": "tool_result"})
check("bare nudge with a trailing system message: swallowed",
      decide(PRIOR_DM, req(HIST + [{"role": "user", "content": DM},
                                   {"role": "user", "content": NUDGE}, HOOK])) == {"tail": "bare"})
ss_user = SS_NUDGE["messages"][-2]
ss_changed = {**SS_NUDGE, "messages": SS_NUDGE["messages"][:-2] + [
    {**ss_user, "content": ss_user["content"][:-2] + [
        {"type": "text", "text": ss_user["content"][-2]["text"][:-1] + " and more\n"},
        ss_user["content"][-1]]},
    SS_NUDGE["messages"][-1]]}
check("trailing system, user message differs from the prior beyond NUDGE: forwarded",
      "candidate" in t._nudge_pre(ss_changed, PATH, True) and decide(SS_PRIOR, ss_changed) is None)
tr_changed = req(HIST + [{"role": "assistant", "content": [TOOL_USE]},
                          {"role": "user", "content": [{**TOOL_RESULT, "content": "changed"}, NUDGE_BLOCK]},
                          HOOK])
check("trailing system, tool_result differs from the prior: forwarded",
      "candidate" in t._nudge_pre(tr_changed, PATH, True)
      and decide(req(PRIOR_TOOL["messages"] + [HOOK]), tr_changed) is None)
check("trailing system after a user message without NUDGE: no candidate",
      "candidate" not in t._nudge_pre(SS_PRIOR, PATH, True))
check("trailing system, non-stream: forwarded",
      decide(SS_PRIOR, {**SS_NUDGE, "stream": False}) is None)

print("[flag]")
check("default mode is routed", t.SWALLOW_EMPTY_NUDGE == "routed", t.SWALLOW_EMPTY_NUDGE)
check("routed + unrouted request: forwarded", decide(PRIOR_TOOL, NUDGE_TOOL, routed=False) is None)
t.SWALLOW_EMPTY_NUDGE = "off"
check("flag off: forwarded", decide(PRIOR_TOOL, NUDGE_TOOL) is None)
t.SWALLOW_EMPTY_NUDGE = "all"
check("all + unrouted request: swallowed",
      decide(PRIOR_TOOL, NUDGE_TOOL, routed=False) == {"tail": "tool_result"})
t.SWALLOW_EMPTY_NUDGE = "routed"
t.PASSTHROUGH = True
check("PASSTHROUGH: forwarded", decide(PRIOR_TOOL, NUDGE_TOOL) is None)
t.PASSTHROUGH = False
t._NUDGE_PRIOR.clear()


def parse_sse(blob):
    msg = None
    names = []
    for chunk in blob.decode().split("\n\n"):
        if not chunk.strip():
            continue
        lines = dict(line.split(": ", 1) for line in chunk.split("\n"))
        names.append(lines["event"])
        d = json.loads(lines["data"])
        if d["type"] == "message_start":
            msg = dict(d["message"])
        elif d["type"] == "content_block_start":
            msg["content"].append(d["content_block"])
        elif d["type"] == "message_delta":
            msg["stop_reason"] = d["delta"]["stop_reason"]
            msg["stop_sequence"] = d["delta"]["stop_sequence"]
            msg["usage"]["output_tokens"] = d["usage"]["output_tokens"]
    return names, msg


print("[synthetic response]")
names, msg = parse_sse(t._synth_empty_end_turn_sse("claude-opus-5-5", "msg_nudgeswallow_000007"))
check("SSE event grammar: message_start, message_delta, message_stop",
      names == ["message_start", "message_delta", "message_stop"], names)
check("SSE parses to an empty end_turn assistant message",
      msg["role"] == "assistant" and msg["content"] == [] and msg["stop_reason"] == "end_turn"
      and msg["stop_sequence"] is None and msg["id"] == "msg_nudgeswallow_000007"
      and msg["model"] == "claude-opus-5-5", msg)
check("SSE usage all zero", all(v == 0 for v in msg["usage"].values()), msg["usage"])
js = json.loads(json.dumps(t._synth_empty_end_turn_message("claude-opus-5-5", "msg_nudgeswallow_000008")))
check("non-stream JSON is an empty end_turn assistant message",
      js == {"id": "msg_nudgeswallow_000008", "type": "message", "role": "assistant",
             "model": "claude-opus-5-5", "content": [], "stop_reason": "end_turn",
             "stop_sequence": None,
             "usage": {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
                       "cache_creation_input_tokens": 0}}, js)

print("[server]")
c = TestClient(lp.app)
hdrs = {"content-type": "application/json", "authorization": "Bearer test"}
ROUTE = "/agent/seat-a/anthropic/v1/messages?beta=true"


def post(path, b, h=hdrs):
    STUB_SEEN.clear()
    r = c.post(path, content=json.dumps(b).encode(), headers=h)
    writer_mod._WRITE_Q.join()
    return r


r = post(ROUTE, NUDGE_TOOL)
check("routed nudge with no previous request: forwarded upstream", len(STUB_SEEN) == 1, len(STUB_SEEN))

post(ROUTE, PRIOR_TOOL)
stash = t._NUDGE_PRIOR.get(SID)
r = post(ROUTE, NUDGE_TOOL)
check("routed nudge: 200 event-stream", r.status_code == 200
      and r.headers.get("content-type", "").startswith("text/event-stream"), r.status_code)
_, smsg = parse_sse(r.content)
check("routed nudge: response is empty end_turn",
      smsg and smsg["content"] == [] and smsg["stop_reason"] == "end_turn"
      and smsg["id"].startswith("msg_nudgeswallow_"), smsg)
check("routed nudge: upstream NOT called", STUB_SEEN == [], len(STUB_SEEN))
check("swallowed request does not update the prior state", t._NUDGE_PRIOR.get(SID) == stash)
rec = [json.loads(p.read_text()) for p in writer_mod.Path(LOG_DIR).rglob("*.response.json")]
rec = [x for x in rec if "nudge_swallowed" in x]
check("receipt carries nudge_swallowed {upstream_called:false, id, tail}",
      len(rec) == 1 and rec[0]["nudge_swallowed"] == {
          "upstream_called": False, "synthetic_message_id": smsg["id"], "tail": "tool_result"}
      and rec[0]["billing"] is None and rec[0]["agent"] == "seat-a", rec)
sse_files = list(writer_mod.Path(LOG_DIR).rglob("*.response.sse"))
check("synthetic .response.sse written", any(p.read_bytes() == r.content for p in sse_files))

st = c.get("/_status").json()
check("/_status proxy.nudge_swallowed counts per agent",
      st["proxy"].get("nudge_swallowed") == {"seat-a": 1}, st["proxy"].get("nudge_swallowed"))
check("swallowed turn is not a cache bust in bust_series",
      report_mod.bust_series(SID)["n_busts"] == 0, report_mod.bust_series(SID)["n_busts"])
r = post(ROUTE, NUDGE_TOOL)
check("identical repeat nudge after a swallow: forwarded upstream", len(STUB_SEEN) == 1, len(STUB_SEEN))
ident = c.get("/_identity").json()
check("/_identity capabilities.swallow_empty_nudge", ident["capabilities"].get("swallow_empty_nudge") == "routed",
      ident["capabilities"].get("swallow_empty_nudge"))

post("/v1/messages?beta=true", PRIOR_TOOL)
r = post("/v1/messages?beta=true", NUDGE_TOOL)
_, fmsg = parse_sse(r.content)
check("unrouted nudge under routed: forwarded upstream",
      len(STUB_SEEN) == 1 and fmsg and fmsg["id"] == "msg_up", (len(STUB_SEEN), fmsg))

SUB_SID = "5e55a0a1-0000-4000-8000-00000000beef"
SUB_META = {"user_id": json.dumps({"device_id": "dev", "account_uuid": "acct", "session_id": SUB_SID})}
sub_prior = {**req(PRIOR_TOOL["messages"], system="You are an agent for Claude Code."), "metadata": SUB_META}
sub_nudge = {**req(NUDGE_TOOL["messages"], system="You are an agent for Claude Code."), "metadata": SUB_META}
post(ROUTE, sub_prior)
check("subagent-line request is not stashed as prior", SUB_SID not in t._NUDGE_PRIOR)
post(ROUTE, sub_nudge)
check("nudge after a subagent-line previous request: forwarded upstream", len(STUB_SEEN) == 1, len(STUB_SEEN))

post(ROUTE, PRIOR_DM)
post(ROUTE, typed)
check("typed literal NUDGE after a text reply: forwarded upstream", len(STUB_SEEN) == 1, len(STUB_SEEN))
check("counter unchanged by forwarded requests",
      c.get("/_status").json()["proxy"].get("nudge_swallowed") == {"seat-a": 1})

post(ROUTE, PRIOR_TOOL)
t.DELIVER_PROTOTYPE = True
t._DELIVER_QUEUE[SID] = ["[agent:from peer] queued dm"]
post(ROUTE, NUDGE_TOOL)
check("nudge carrying a DELIVER_PROTOTYPE injected dm: forwarded upstream",
      len(STUB_SEEN) == 1 and b"queued dm" in STUB_SEEN[0]["body"], len(STUB_SEEN))
t.DELIVER_PROTOTYPE = False

hints_mod.set_hints({"hints": [{"id": "nudge-tail", "text": "tail hint text"}]}, agent="seat-a")
post(ROUTE, PRIOR_TOOL)
check("tail hint lands after the last block of the forwarded request",
      len(STUB_SEEN) == 1
      and "tail hint text" in json.loads(STUB_SEEN[0]["body"])["messages"][-1]["content"][-1]["text"])
post(ROUTE, NUDGE_TOOL)
check("nudge with a tail hint set: swallowed (match is on the pre-transform body)",
      STUB_SEEN == [], len(STUB_SEEN))
hints_mod.clear_hints(agent="seat-a")

if FAILS:
    print(f"\n{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("ALL PASS")
