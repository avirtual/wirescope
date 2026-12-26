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

WRAP = f"<system-reminder>\n{NUDGE}\n</system-reminder>"
WRAP_BLOCK = {"type": "text", "text": WRAP}


def tool_req(*tail, messages_after=(), **kw):
    return req(HIST + [{"role": "assistant", "content": [TOOL_USE]},
                       {"role": "user", "content": [TOOL_RESULT, *tail]}, *messages_after], **kw)


def text_block(text):
    return {"type": "text", "text": text}


print("[wrapped form]")
WRAP_TOOL = tool_req(WRAP_BLOCK)
check("wrapped after a tool_result: swallowed", decide(PRIOR_TOOL, WRAP_TOOL) == {"tail": "tool_result"})
check("wrapped with cache_control: swallowed",
      decide(PRIOR_TOOL, tool_req({**WRAP_BLOCK, "cache_control": CC})) == {"tail": "tool_result"})
check("wrapped bundled after text ending in a newline: swallowed",
      decide(PRIOR_DM, req(HIST + [{"role": "user", "content": [text_block(DM + "\n"), WRAP_BLOCK]}]))
      == {"tail": "bundled"})
check("wrapped as its own user message, string: swallowed",
      decide(PRIOR_DM, req(PRIOR_DM["messages"] + [{"role": "user", "content": WRAP}])) == {"tail": "bare"})
check("wrapped as its own user message, list: swallowed",
      decide(PRIOR_DM, req(PRIOR_DM["messages"] + [{"role": "user", "content": [WRAP_BLOCK]}]))
      == {"tail": "bare"})
check("wrapped with a trailing system message: swallowed",
      decide(PRIOR_TOOL, tool_req(WRAP_BLOCK, messages_after=[HOOK])) == {"tail": "tool_result"})
check("wrapped without inner newlines: swallowed",
      decide(PRIOR_TOOL, tool_req(text_block(WRAP.replace("\n", "")))) == {"tail": "tool_result"})
UNKNOWN_FORMS = {
    "extra text inside the tags": WRAP.replace(NUDGE, NUDGE + " Also: hi."),
    "text after the closing tag": WRAP + "\nhi",
    "text before the opening tag": "hi\n" + WRAP,
    "two reminders in one block": WRAP + "\n" + WRAP,
    "a second, different reminder in the block": WRAP + "\n<system-reminder>\nother\n</system-reminder>",
    "unclosed tag": WRAP.replace("</system-reminder>", ""),
}
for label, text in UNKNOWN_FORMS.items():
    check(f"wrapped, {label}: forwarded", decide(PRIOR_TOOL, tool_req(text_block(text))) is None)
check("wrapped, previous request differs: forwarded", decide(PRIOR_DM, WRAP_TOOL) is None)
check("wrapped, no previous request: forwarded", decide(None, WRAP_TOOL) is None)
check("wrapped, not streamed: forwarded", decide(PRIOR_TOOL, {**WRAP_TOOL, "stream": False}) is None)
check("wrapped, unrouted: forwarded", decide(PRIOR_TOOL, WRAP_TOOL, routed=False) is None)
check("wrapped, preceding text without a newline: forwarded",
      decide(PRIOR_DM, req(HIST + [{"role": "user", "content": [text_block(DM), WRAP_BLOCK]}])) is None)
decide(PRIOR_TOOL, WRAP_TOOL)
check("wrapped, repeat after a swallow: forwarded",
      t._nudge_swallow_decision(t._nudge_pre(WRAP_TOOL, PATH, True), SID) is None)

print("[detection]")
LONG_QUOTE = "x" * 400 + NUDGE
check("detected: bare, wrapped and reworded lines",
      all(t._nudge_seen(tool_req(text_block(x)), PATH) for x in
          (NUDGE, WRAP, "<note>[Your previous response had no visible output, sorry.]</note>")))
check("detected: line in a trailing system message",
      t._nudge_seen(tool_req(messages_after=[HOOK, {"role": "system", "content": WRAP}, HOOK]), PATH))
OTHER_REMINDER = text_block("<system-reminder>\nother\n</system-reminder>\n")
check("not detected: line followed by the user's next input",
      not t._nudge_seen(tool_req(WRAP_BLOCK, text_block("hi")), PATH)
      and not t._nudge_seen(tool_req(WRAP_BLOCK, text_block("hi"), OTHER_REMINDER), PATH))
check("not detected: line followed by a non-text block",
      not t._nudge_seen(tool_req(WRAP_BLOCK, TOOL_RESULT), PATH))
check("not detected: line followed by input between two reminders in one block",
      not t._nudge_seen(tool_req(WRAP_BLOCK, text_block(OTHER_REMINDER["text"] + "hi\n"
                                                        + OTHER_REMINDER["text"])), PATH))
CHANGED_FORM = text_block(WRAP.replace("Please", "Now"))
check("not detected: exact line followed only by other reminder blocks",
      not t._nudge_seen(tool_req(WRAP_BLOCK, OTHER_REMINDER), PATH)
      and not t._nudge_seen(tool_req(WRAP_BLOCK, OTHER_REMINDER, OTHER_REMINDER), PATH))
check("detected: changed form followed only by other reminder blocks",
      t._nudge_seen(tool_req(CHANGED_FORM, OTHER_REMINDER), PATH)
      and t._nudge_seen(tool_req(CHANGED_FORM, OTHER_REMINDER, OTHER_REMINDER), PATH))
pad = t._NUDGE_MARK_MAX_CHARS - len(NUDGE)
check("detection cap is 400 characters inclusive",
      t._nudge_seen(tool_req(text_block("x" * pad + NUDGE)), PATH)
      and not t._nudge_seen(tool_req(text_block("x" * (pad + 1) + NUDGE)), PATH))
check("not detected: line only in an earlier message",
      not t._nudge_seen(req(WRAP_TOOL["messages"] + [{"role": "assistant", "content": "ok"},
                                                     {"role": "user", "content": "next"}]), PATH))
check("not detected: line quoted by a trailing assistant message or a tool_result",
      not t._nudge_seen(req(HIST + [{"role": "assistant", "content": NUDGE}]), PATH)
      and not t._nudge_seen(req(HIST + [{"role": "user", "content": [{**TOOL_RESULT, "content": NUDGE}]}]), PATH))
check("not detected: count_tokens, malformed bodies",
      not any(t._nudge_seen(b, p) for b, p in (
          (WRAP_TOOL, "/v1/messages/count_tokens"), (None, PATH), ([], PATH), ({"messages": "x"}, PATH),
          ({"messages": [None]}, PATH), ({"messages": [{"role": "user", "content": [None, {"type": "text"}]}]}, PATH))))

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

hints_mod.set_hints({"hints": [{"id": "nudge-tail", "text": "tail hint text"}]}, agent="seat-a")
post(ROUTE, PRIOR_TOOL)
check("tail hint lands after the last block of the forwarded request",
      len(STUB_SEEN) == 1
      and "tail hint text" in json.loads(STUB_SEEN[0]["body"])["messages"][-1]["content"][-1]["text"])
post(ROUTE, NUDGE_TOOL)
check("nudge with a tail hint set: swallowed (match is on the pre-transform body)",
      STUB_SEEN == [], len(STUB_SEEN))
hints_mod.clear_hints(agent="seat-a")

print("[server: wrapped form and forward counter]")


def sess(b, sid):
    if sid is None:
        return {k: v for k, v in b.items() if k != "metadata"}
    return {**b, "metadata": {"user_id": json.dumps({"device_id": "dev", "account_uuid": "acct",
                                                     "session_id": sid})}}


def forwarded(agent):
    return c.get("/_status").json()["proxy"]["nudge_forwarded"].get(agent)


def records(agent):
    out = [json.loads(p.read_text()) for p in writer_mod.Path(LOG_DIR).rglob("*.request.json")]
    return sorted((x for x in out if x["agent"] == agent), key=lambda x: x["seq"])


def seat(name):
    return f"/agent/{name}/anthropic/v1/messages?beta=true"


check("/_identity capabilities.nudge_forwarded", ident["capabilities"].get("nudge_forwarded") is True)

post(seat("w-ok"), sess(PRIOR_TOOL, "w-ok"))
r = post(seat("w-ok"), sess(WRAP_TOOL, "w-ok"))
_, wmsg = parse_sse(r.content)
check("wrapped line: answered locally, upstream NOT called",
      STUB_SEEN == [] and wmsg["content"] == [] and wmsg["id"].startswith("msg_nudgeswallow_"), wmsg)
check("wrapped line: counted as swallowed, not as forwarded",
      c.get("/_status").json()["proxy"]["nudge_swallowed"].get("w-ok") == 1 and forwarded("w-ok") is None
      and all("nudge_forwarded" not in x for x in records("w-ok")))
post(seat("w-ok"), sess(WRAP_TOOL, "w-ok"))
check("reason repeat", len(STUB_SEEN) == 1 and forwarded("w-ok") == {"repeat": 1}, forwarded("w-ok"))
post(seat("w-ok"), sess(WRAP_TOOL, "w-ok"))
check("after the forwarded repeat the reason is differs",
      forwarded("w-ok") == {"repeat": 1, "differs": 1}, forwarded("w-ok"))

SUB_SYS = "You are an agent for Claude Code."
CASES = [
    ("not_streamed", PRIOR_TOOL, {**WRAP_TOOL, "stream": False}, "r-stream"),
    ("no_session", None, WRAP_TOOL, None),
    ("no_prior", None, WRAP_TOOL, "r-noprior"),
    ("differs", PRIOR_DM, WRAP_TOOL, "r-differs"),
    ("subagent", None, tool_req(WRAP_BLOCK, system=SUB_SYS), "r-sub"),
    ("off", PRIOR_TOOL, WRAP_TOOL, "r-off"),
] + [("unknown_form", PRIOR_TOOL, tool_req(text_block(x)), f"r-form{i}")
     for i, x in enumerate(UNKNOWN_FORMS.values())] + [
    ("unknown_form", PRIOR_TOOL, tool_req(CHANGED_FORM, OTHER_REMINDER), "r-reminder")]
for i, (reason, prior, cand, sid) in enumerate(CASES):
    name = f"case-{i}"
    if prior is not None:
        post(seat(name), sess(prior, sid))
    t.SWALLOW_EMPTY_NUDGE = "off" if reason == "off" else "routed"
    post(seat(name), sess(cand, sid))
    t.SWALLOW_EMPTY_NUDGE = "routed"
    recs = records(name)
    line = "kept" if reason in ("subagent", "off", "unknown_form") else "removed"
    check(f"reason {reason} (case {i}): forwarded, counted once, on the capture record",
          len(STUB_SEEN) == 1 and forwarded(name) == {reason: 1}
          and recs[-1].get("nudge_forwarded") == {"reason": reason, "line": line} and "body" in recs[-1]
          and all("nudge_forwarded" not in x for x in recs[:-1]),
          (len(STUB_SEEN), forwarded(name), [x.get("nudge_forwarded") for x in recs]))

before = (forwarded("ext") or {}).get("unrouted", 0)
post("/v1/messages?beta=true", sess(WRAP_TOOL, "r-unrouted"))
check("reason unrouted", len(STUB_SEEN) == 1 and forwarded("ext") == {"unrouted": before + 1}, forwarded("ext"))

t.PASSTHROUGH = True
post(seat("pass"), sess(WRAP_TOOL, "r-pass"))
t.PASSTHROUGH = False
check("passthrough counts as off", len(STUB_SEEN) == 1 and forwarded("pass") == {"off": 1}, forwarded("pass"))

ANSWERED = [text_block(DM + "\n"), text_block(WRAP + "\n")]
NEXT_TURN = req(HIST + [{"role": "user", "content": ANSWERED + [text_block("second turn")]}])
post(seat("next"), sess(PRIOR_DM, "r-next"))
post(seat("next"), sess(req(HIST + [{"role": "user", "content": [ANSWERED[0], WRAP_BLOCK]}]), "r-next"))
check("next-turn flow: first wrapped line swallowed", STUB_SEEN == [], len(STUB_SEEN))
post(seat("next"), sess(NEXT_TURN, "r-next"))
check("next-turn flow: input after the answered line is forwarded, not counted",
      len(STUB_SEEN) == 1 and forwarded("next") is None, (len(STUB_SEEN), forwarded("next")))
post(seat("next"), sess(req(HIST + [{"role": "user", "content": ANSWERED + [
    text_block("second turn\n"), WRAP_BLOCK]}]), "r-next"))
check("next-turn flow: new wrapped line swallowed, 2 swallowed and 0 forwarded",
      STUB_SEEN == [] and c.get("/_status").json()["proxy"]["nudge_swallowed"].get("next") == 2
      and forwarded("next") is None, (len(STUB_SEEN), forwarded("next")))

TOOLS = [{"name": "Bash", "description": "run", "input_schema": {"type": "object"}}]
QUIET = {
    "keep-warm ping carrying the line": (seat("quiet"), {**WRAP_TOOL, "tools": TOOLS, "max_tokens": 1}, hdrs),
    "side call carrying the line": (seat("quiet"), WRAP_TOOL,
                                    {**hdrs, "x-claude-code-request-class": "auxiliary"}),
    "count_tokens carrying the line": ("/agent/quiet/anthropic/v1/messages/count_tokens", WRAP_TOOL, hdrs),
    "long message quoting the line": (seat("quiet"), tool_req(text_block(LONG_QUOTE)), hdrs),
    "later request with the line only in history": (
        seat("quiet"), req(WRAP_TOOL["messages"] + [{"role": "assistant", "content": "ok"},
                                                    {"role": "user", "content": "next"}]), hdrs),
}
for label, (path, body, h) in QUIET.items():
    post(path, sess(body, "r-quiet"), h)
    check(f"{label}: forwarded, not counted",
          len(STUB_SEEN) == 1 and forwarded("quiet") is None
          and "nudge_forwarded" not in records("quiet")[-1], (len(STUB_SEEN), forwarded("quiet")))


def boom(*a, **k):
    raise RuntimeError("synthetic")


post(seat("fail"), sess(WRAP_TOOL, "r-fail"))
good = STUB_SEEN[0]["body"]
for fn in ("_nudge_seen", "_nudge_forward_reason", "_nudge_count_forwarded"):
    orig = getattr(t, fn)
    setattr(t, fn, boom)
    r = post(seat("fail"), sess(WRAP_TOOL, "r-fail"))
    setattr(t, fn, orig)
    check(f"{fn} raising: forwarded with identical bytes",
          r.status_code == 200 and len(STUB_SEEN) == 1 and STUB_SEEN[0]["body"] == good
          and forwarded("fail") == {"no_prior": 1}, (r.status_code, len(STUB_SEEN), forwarded("fail")))

if FAILS:
    print(f"\n{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("ALL PASS")
