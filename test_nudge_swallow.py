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
        "usage": {"input_tokens": 5, "output_tokens": 0}}}),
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


def body(prev_content, last_content, stream=True):
    b = {"model": "claude-opus-5-5", "max_tokens": 64000, "metadata": META,
         "messages": [{"role": "user", "content": [{"type": "text", "text": "do the thing"}]},
                      {"role": "assistant", "content": prev_content},
                      {"role": "user", "content": last_content}]}
    if stream is not None:
        b["stream"] = stream
    return b


TOOL_USE_ONLY = [{"type": "tool_use", "id": "toolu_01Gb", "name": "Bash",
                  "input": {"command": "echo x >> journal.md"}, "cache_control": CC}]
THINKING_ONLY = [{"type": "thinking", "thinking": "nothing to say", "signature": "sig"}]
TOOL_RESULT = {"tool_use_id": "toolu_01Gb", "type": "tool_result",
               "content": "(Bash completed with no output)", "is_error": False}
NUDGE_BLOCK = {"type": "text", "text": NUDGE, "cache_control": CC}

TOOL_TAIL = body(TOOL_USE_ONLY, [TOOL_RESULT, NUDGE_BLOCK])
BARE_STR = body(THINKING_ONLY, NUDGE)

print("[match]")
check("tool_result+nudge after tool_use-only assistant: swallowed",
      t._nudge_swallow_decision(TOOL_TAIL, PATH, True) == {"tail": "tool_result"})
check("bare nudge string after thinking-only assistant: swallowed",
      t._nudge_swallow_decision(BARE_STR, PATH, True) == {"tail": "bare"})
check("bare nudge block after thinking-only assistant: swallowed",
      t._nudge_swallow_decision(body(THINKING_ONLY, [NUDGE_BLOCK]), PATH, True) == {"tail": "bare"})
check("thinking stripped to an empty assistant list: swallowed",
      t._nudge_swallow_decision(body([], [NUDGE_BLOCK]), PATH, True) == {"tail": "bare"})
check("redacted_thinking + empty text + tool_use assistant: swallowed",
      t._nudge_swallow_decision(body([{"type": "redacted_thinking", "data": "x"},
                                      {"type": "text", "text": "  \n"}] + TOOL_USE_ONLY,
                                     [TOOL_RESULT, NUDGE_BLOCK]), PATH, True) == {"tail": "tool_result"})

print("[forward]")
check("real input text before the nudge: forwarded",
      t._nudge_swallow_decision(body(THINKING_ONLY, [
          {"type": "text", "text": "[agent:from clodex] ticket t1434 landed"}, NUDGE_BLOCK]),
          PATH, True) is None)
check("system-reminder before the nudge: forwarded",
      t._nudge_swallow_decision(body(TOOL_USE_ONLY, [
          TOOL_RESULT, {"type": "text", "text": "<system-reminder>\nfile changed\n</system-reminder>"},
          NUDGE_BLOCK]), PATH, True) is None)
check("image before the nudge: forwarded",
      t._nudge_swallow_decision(body(THINKING_ONLY, [
          {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}},
          NUDGE_BLOCK]), PATH, True) is None)
check("previous assistant has non-empty text: forwarded",
      t._nudge_swallow_decision(body([{"type": "text", "text": "Both tickets are open."}] + TOOL_USE_ONLY,
                                     [TOOL_RESULT, NUDGE_BLOCK]), PATH, True) is None)
check("previous assistant string content non-empty: forwarded",
      t._nudge_swallow_decision(body("hello", NUDGE), PATH, True) is None)
check("nudge with a suffix in the same block: forwarded",
      t._nudge_swallow_decision(body(THINKING_ONLY, [{"type": "text", "text": NUDGE + " also: hi"}]),
                                PATH, True) is None)
check("nudge with a prefix in the same block: forwarded",
      t._nudge_swallow_decision(body(THINKING_ONLY, [{"type": "text", "text": "hi\n" + NUDGE}]),
                                PATH, True) is None)
check("nudge string with a suffix: forwarded",
      t._nudge_swallow_decision(body(THINKING_ONLY, NUDGE + "!"), PATH, True) is None)
check("nudge not last block: forwarded",
      t._nudge_swallow_decision(body(TOOL_USE_ONLY, [NUDGE_BLOCK, TOOL_RESULT]), PATH, True) is None)
check("last message not user: forwarded",
      t._nudge_swallow_decision({"stream": True, "messages": [
          {"role": "user", "content": NUDGE}, {"role": "assistant", "content": []}]},
          PATH, True) is None)
check("count_tokens path: forwarded",
      t._nudge_swallow_decision(TOOL_TAIL, "/v1/messages/count_tokens", True) is None)
check("non-stream request: forwarded (CLI rejects an empty non-stream reply)",
      t._nudge_swallow_decision(body(THINKING_ONLY, NUDGE, stream=False), PATH, True) is None
      and t._nudge_swallow_decision(body(THINKING_ONLY, NUDGE, stream=None), PATH, True) is None)

print("[flag]")
check("default mode is routed", t.SWALLOW_EMPTY_NUDGE == "routed", t.SWALLOW_EMPTY_NUDGE)
check("routed + unrouted request: forwarded",
      t._nudge_swallow_decision(TOOL_TAIL, PATH, False) is None)
t.SWALLOW_EMPTY_NUDGE = "off"
check("flag off: forwarded", t._nudge_swallow_decision(TOOL_TAIL, PATH, True) is None)
t.SWALLOW_EMPTY_NUDGE = "all"
check("all + unrouted request: swallowed",
      t._nudge_swallow_decision(TOOL_TAIL, PATH, False) == {"tail": "tool_result"})
t.SWALLOW_EMPTY_NUDGE = "routed"
t.PASSTHROUGH = True
check("PASSTHROUGH: forwarded", t._nudge_swallow_decision(TOOL_TAIL, PATH, True) is None)
t.PASSTHROUGH = False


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
STUB_SEEN.clear()
r = c.post("/agent/seat-a/anthropic/v1/messages?beta=true",
           content=json.dumps(TOOL_TAIL).encode(), headers=hdrs)
writer_mod._WRITE_Q.join()
check("routed nudge: 200 event-stream", r.status_code == 200
      and r.headers.get("content-type", "").startswith("text/event-stream"), r.status_code)
_, smsg = parse_sse(r.content)
check("routed nudge: response is empty end_turn",
      smsg and smsg["content"] == [] and smsg["stop_reason"] == "end_turn"
      and smsg["id"].startswith("msg_nudgeswallow_"), smsg)
check("routed nudge: upstream NOT called", STUB_SEEN == [], len(STUB_SEEN))
receipts = [p for p in writer_mod.Path(LOG_DIR).rglob("*.response.json")]
rec = [json.loads(p.read_text()) for p in receipts]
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
ident = c.get("/_identity").json()
check("/_identity capabilities.swallow_empty_nudge", ident["capabilities"].get("swallow_empty_nudge") == "routed",
      ident["capabilities"].get("swallow_empty_nudge"))

STUB_SEEN.clear()
r = c.post("/v1/messages?beta=true", content=json.dumps(TOOL_TAIL).encode(), headers=hdrs)
writer_mod._WRITE_Q.join()
_, fmsg = parse_sse(r.content)
check("unrouted nudge under routed: forwarded upstream",
      len(STUB_SEEN) == 1 and fmsg and fmsg["id"] == "msg_up", (len(STUB_SEEN), fmsg))

STUB_SEEN.clear()
real = body(THINKING_ONLY, [{"type": "text", "text": "[agent:from clodex] hi"}, NUDGE_BLOCK])
r = c.post("/agent/seat-a/anthropic/v1/messages?beta=true", content=json.dumps(real).encode(), headers=hdrs)
writer_mod._WRITE_Q.join()
check("routed nudge bundled with real input: forwarded upstream", len(STUB_SEEN) == 1, len(STUB_SEEN))
check("counter unchanged by forwarded requests",
      c.get("/_status").json()["proxy"].get("nudge_swallowed") == {"seat-a": 1})

if FAILS:
    print(f"\n{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("ALL PASS")
