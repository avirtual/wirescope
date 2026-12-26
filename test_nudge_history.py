#!/usr/bin/env python3
import contextlib
import copy
import http.server
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading

STUB_SEEN = []
PATTERN = r"\[bot:(?!from human\])"


def _ev(name, data):
    return f"event: {name}\ndata: {json.dumps(data)}\n\n"


EMPTY_SSE = "".join([
    _ev("message_start", {"type": "message_start", "message": {
        "id": "msg_up", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
        "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 5, "output_tokens": 0}}}),
    _ev("message_delta", {"type": "message_delta",
                          "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                          "usage": {"output_tokens": 3}}),
    _ev("message_stop", {"type": "message_stop"}),
]).encode()


class _Stub(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        STUB_SEEN.append(self.rfile.read(int(self.headers.get("content-length") or 0)))
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(EMPTY_SSE)))
        self.end_headers()
        self.wfile.write(EMPTY_SSE)


with socket.socket() as _s:
    _s.bind(("127.0.0.1", 0))
    PORT = _s.getsockname()[1]
_srv = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), _Stub)
threading.Thread(target=_srv.serve_forever, daemon=True).start()

LOG_DIR = tempfile.mkdtemp(prefix="nudgehist-logs-")
os.environ["LOG_DIR"] = LOG_DIR
os.environ["WARMTH_DB"] = os.path.join(tempfile.mkdtemp(prefix="nudgehist-db-"), "w.sqlite")
os.environ["WIRESCOPE_MACHINE_INPUT_RE"] = PATTERN
for _k in ("SWALLOW_EMPTY_NUDGE", "STRIP_ANSWERED_NUDGE", "WIRESCOPE_PASSTHROUGH"):
    os.environ.pop(_k, None)

import logproxy as lp  # noqa: E402
from proxylab import core as core_mod  # noqa: E402
from proxylab import transforms as t  # noqa: E402
from proxylab import warmth as warmth_mod  # noqa: E402
from proxylab import writer as writer_mod  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

core_mod.UPSTREAM = f"http://127.0.0.1:{PORT}"
client = TestClient(lp.app)
HDRS = {"content-type": "application/json", "authorization": "Bearer test"}
CC = {"type": "ephemeral", "ttl": "1h"}
CC5 = {"type": "ephemeral"}


def seat(name):
    return f"/agent/{name}/anthropic/v1/messages?beta=true"


def body(messages, sid="s", system="You are Claude Code, a synthetic parent."):
    return {"model": "claude-opus-5-5", "max_tokens": 64000, "stream": True,
            "metadata": {"user_id": json.dumps({"device_id": "d", "account_uuid": "a",
                                                "session_id": sid})},
            "system": [{"type": "text", "text": system}], "messages": messages}


def post(path, b, h=None):
    STUB_SEEN.clear()
    client.post(path, content=json.dumps(b).encode(), headers={**HDRS, **(h or {})})
    writer_mod._WRITE_Q.join()
    return STUB_SEEN[0] if STUB_SEEN else None


if len(sys.argv) == 3 and sys.argv[1] == "--forward":
    with open(sys.argv[2]) as fh, contextlib.redirect_stdout(io.StringIO()):
        out = post(seat("accept"), json.load(fh))
    sys.stdout.buffer.write(b"FORWARDED:" + out)
    sys.stdout.flush()
    os._exit(0)

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def tx(text, **kw):
    return {"type": "text", "text": text, **kw}


def user(*blocks):
    return {"role": "user", "content": list(blocks)}


def asst(*blocks):
    return {"role": "assistant", "content": list(blocks)}


def tool_use(i):
    return {"type": "tool_use", "id": f"toolu_{i}", "name": "Bash", "input": {"command": "true"}}


def tool_result(i, content="ok"):
    return {"type": "tool_result", "tool_use_id": f"toolu_{i}", "content": content}


NUDGE = t.NUDGE_TEXT
WRAP = f"<system-reminder>\n{NUDGE}\n</system-reminder>\n"
L = tx(WRAP)
BOT_A, BOT_B, BOT_C = tx("[bot:ci] job 1 done\n"), tx("[bot:ci] job 2 done"), tx("[bot:ci] job 3 done")
HUMAN = tx("please look at this\n")
REM = tx("<system-reminder>\nsynthetic context\n</system-reminder>\n")
PATH = "/v1/messages?beta=true"


def strip(messages, routed=True, main=True):
    obj = {"messages": messages}
    before = copy.deepcopy(messages)
    res = t._strip_answered_nudges(obj, PATH, routed=routed, main_line=lambda: main)
    assert messages == before, "input messages mutated"
    return obj["messages"], (res or {}).get("counts")


def keeps(messages, counts):
    return strip(messages) == (messages, counts)


def removes(messages, expected):
    return strip(messages) == (expected, {"removed": 1})


def status(agent):
    return client.get("/_status").json()["proxy"]["nudge_history"].get(agent)


def record(agent):
    recs = [json.loads(p.read_text()) for p in writer_mod.Path(LOG_DIR).rglob("*.request.json")]
    return max((r for r in recs if r["agent"] == agent), key=lambda r: r["seq"])


print("[acceptance]")
FIRST = [user(HUMAN),
         asst(tx("Working.")),
         user(tx("[bot:ci] early\n"), L),
         asst(tx("Visible answer.")),
         user(tx("quoted: " + WRAP + "what is this?")),
         asst(tool_use(1)),
         user(tool_result(1, WRAP)),
         asst(tx("Explained.")),
         user(BOT_A, L, BOT_B)]
SECOND = FIRST[:-1] + [user(BOT_A, L, tx(BOT_B["text"])),
                       asst(tx("Handled.")),
                       user(tx("next question"))]
EXPECT_1 = FIRST[:-1] + [user(BOT_A, BOT_B)]
fwd1 = json.loads(post(seat("accept"), body(FIRST)))["messages"]
rec1 = record("accept")
raw2 = post(seat("accept"), body(SECOND))
fwd2 = json.loads(raw2)["messages"]
canon = warmth_mod._canon_message
check("only the eligible line disappears, everything else survives", fwd1 == EXPECT_1, fwd1)
check("the later request drops the same line", fwd2 == EXPECT_1 + SECOND[-2:], fwd2)
check("first forwarded list is a byte-stable prefix of the second",
      [canon(m) for m in fwd2[:len(fwd1)]] == [canon(m) for m in fwd1])
check("capture record counts every line block", rec1.get("strip_answered_nudge") == {"left": 1, "removed": 1},
      rec1.get("strip_answered_nudge"))
with tempfile.NamedTemporaryFile("w", suffix=".json") as fh:
    json.dump(body(SECOND), fh)
    fh.flush()
    p = subprocess.run([sys.executable, os.path.abspath(__file__), "--forward", fh.name],
                       capture_output=True)
check("a fresh process forwards the same bytes",
      p.stdout.partition(b"FORWARDED:")[2] == raw2, p.stderr[-400:])

print("[growing message]")
B_NL = tx(BOT_B["text"] + "\n")
post(seat("grow"), body([user(tx("[bot:ci] job 1 done"))], "grow"))
check("first line answered locally", post(seat("grow"), body([user(BOT_A, L)], "grow")) is None)
g1 = post(seat("grow"), body([user(BOT_A, L, BOT_B)], "grow"))
check("L1 removed", json.loads(g1)["messages"] == [user(BOT_A, BOT_B)])
check("counted once", status("grow") == {"removed": 1, "not_eligible": 0, "refused": 0}, status("grow"))
check("second line answered locally", post(seat("grow"), body([user(BOT_A, L, B_NL, L)], "grow")) is None)
check("a locally answered request counts nothing", status("grow")["removed"] == 1, status("grow"))
g2 = post(seat("grow"), body([user(BOT_A, L, B_NL, L, BOT_C)], "grow"))
check("L1 and L2 removed", json.loads(g2)["messages"] == [user(BOT_A, B_NL, BOT_C)])
check("/_status counts 2 removed", status("grow")["removed"] == 2, status("grow"))
LATER = [user(BOT_A, L, B_NL, L, BOT_C), asst(tool_use(1)), user(tool_result(1))]
post(seat("grow"), body(LATER, "grow"))
check("a line in an older message is removed again but not counted again",
      record("grow")["strip_answered_nudge"] == {"removed": 2} and status("grow")["removed"] == 2,
      status("grow"))
post(seat("grow"), body([user(BOT_A, L, B_NL, L, REM)], "grow-other"))
check("an answered line behind a newer unanswered one is not counted again",
      len(STUB_SEEN) == 1 and status("grow")["removed"] == 2, status("grow"))
post(seat("sys"), body([user(BOT_A, L, BOT_B), {"role": "system", "content": "hook"}], "sys"))
check("counted when a system message trails", status("sys") == {"removed": 1, "not_eligible": 0, "refused": 0})
post(seat("human"), body([user(HUMAN, L, BOT_B)], "human"))
check("a human's line is counted as not_eligible",
      status("human") == {"removed": 0, "not_eligible": 1, "refused": 0}, status("human"))
ping = {**body([user(BOT_A, L, BOT_B)], "ping"), "max_tokens": 1,
        "tools": [{"name": "Bash", "description": "run", "input_schema": {"type": "object"}}]}
real = json.loads(post(seat("ping"), {**ping, "max_tokens": 64000}))
pinged = json.loads(post(seat("ping"), ping))
check("a ping forwards the same history as the real request",
      pinged["messages"] == real["messages"] == [user(BOT_A, BOT_B)])
check("a ping is not counted", status("ping")["removed"] == 1, status("ping"))

print("[attribution]")
check("human input keeps its line", keeps([user(HUMAN, L, BOT_B)], {"not_eligible": 1}))
check("human text that the pattern excludes keeps its line",
      keeps([user(tx("[bot:from human] hi\n"), L, BOT_B)], {"not_eligible": 1}))
check("mixed human and machine input keeps the line",
      keeps([user(BOT_A, HUMAN, L, BOT_B)], {"not_eligible": 1})
      and keeps([user(HUMAN, BOT_A, L, BOT_B)], {"not_eligible": 1}))
check("a human message mid-turn after a tool_result keeps the line",
      keeps([user(BOT_A), asst(tool_use(1)), user(tool_result(1), HUMAN), asst(tool_use(2)),
             user(tool_result(2), L, BOT_B)], {"not_eligible": 1}))
check("a human message mid-turn before a tool_result keeps the line",
      keeps([user(BOT_A), asst(tool_use(1)), user(HUMAN, tool_result(1), L, BOT_B)], {"not_eligible": 1}))
MID = "The user sent a new message while you were working:\n"
PASTE = "\n\n<pasted_content id=\"ab12\">\n"
for label, prefix in (("pasted_content", PASTE), ("the mid-turn sentence", MID),
                      ("both", MID + PASTE), ("both, other order", PASTE + MID)):
    w, h = tx(prefix + BOT_A["text"]), tx(prefix + HUMAN["text"])
    check(f"machine input wrapped in {label}: removed", removes([user(w, L, BOT_B)], [user(w, BOT_B)]))
    check(f"human input wrapped in {label}: kept", keeps([user(h, L, BOT_B)], {"not_eligible": 1}))
check("no input found keeps the line", keeps([user(REM, L, BOT_B)], {"not_eligible": 1})
      and keeps([user(L, BOT_B)], {"not_eligible": 1}))
saved = t.MACHINE_INPUT_RE, t.MACHINE_INPUT_STATE
t.MACHINE_INPUT_RE = re.compile(r"x*!")
check("a match may not reach past character 200",
      t._nudge_is_machine_input(PASTE + "x" * 199 + "!") and not t._nudge_is_machine_input("x" * 200 + "!"))
for source, state, logged in (("", "unset", 0), ("([", "invalid", 1)):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        t.MACHINE_INPUT_RE, t.MACHINE_INPUT_STATE = t._compile_machine_input_re(source)
    cap = client.get("/_identity").json()["capabilities"]["strip_answered_nudge"]
    check(f"pattern {state}: nothing removed, on /_identity, {logged} log lines",
          keeps([user(BOT_A, L, BOT_B)], {"not_eligible": 1})
          and cap == {"mode": "routed", "pattern": state} and buf.getvalue().count("\n") == logged,
          (cap, buf.getvalue()))
t.MACHINE_INPUT_RE, t.MACHINE_INPUT_STATE = saved
check("/_identity with a valid pattern", client.get("/_identity").json()["capabilities"][
    "strip_answered_nudge"] == {"mode": "routed", "pattern": "set"})

print("[condition 1]")
IMG = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}}
check("a line that is last stays", keeps([user(BOT_A, L)], {"left": 1}))
check("a line followed only by neutral blocks stays",
      keeps([user(BOT_A, L, REM, IMG, tool_result(1))], {"left": 1}))
check("a line followed by an assistant message stays",
      keeps([user(BOT_A, L), asst(tx("hi")), user(BOT_B)], {"left": 1}))
check("a line followed by input in the next user message stays",
      keeps([user(BOT_A, L), user(BOT_B)], {"left": 1}))
check("input behind a neutral block answers the line",
      removes([user(BOT_A, L, REM, BOT_B)], [user(BOT_A, REM, BOT_B)]))
check("changed forms are not line blocks",
      all(strip([user(BOT_A, tx(x), BOT_B)]) == ([user(BOT_A, tx(x), BOT_B)], None)
          for x in ("hi " + NUDGE, WRAP + "hi", WRAP + WRAP, WRAP.replace("Please", "Now"))))
check("the bare form is removed too", removes([user(BOT_A, tx(NUDGE), BOT_B)], [user(BOT_A, BOT_B)]))

print("[walk-back]")
LOOP = [user(BOT_A), asst(tool_use(1)), user(tool_result(1)), {"role": "system", "content": "hook"},
        asst(tx("checking"), tool_use(2))]
check("a tool loop and system messages between input and line are passed over; tool_result stays",
      removes(LOOP + [user(tool_result(2), L, BOT_B)], LOOP + [user(tool_result(2), BOT_B)]))
DONE = [user(HUMAN), asst(tx("Done."))]
check("an earlier finished turn with human input doesn't count",
      removes(DONE + [user(BOT_A, L, BOT_B)], DONE + [user(BOT_A, BOT_B)]))
check("an assistant message with string content finishes a turn",
      removes([user(HUMAN), {"role": "assistant", "content": "Done."}, user(BOT_A, L, BOT_B)],
              [user(HUMAN), {"role": "assistant", "content": "Done."}, user(BOT_A, BOT_B)]))
check("human input without a finished turn in between counts",
      keeps([user(HUMAN), user(BOT_A, L, BOT_B)], {"not_eligible": 1}))
check("string content is read as input",
      keeps([{"role": "user", "content": "hello"}, user(BOT_A, L, BOT_B)], {"not_eligible": 1}))
check("the previous line bounds the walk",
      strip([user(HUMAN, L, BOT_A, L, BOT_B)])
      == ([user(HUMAN, L, BOT_A, BOT_B)], {"not_eligible": 1, "removed": 1}))
check("no input since the previous line keeps the second",
      strip([user(BOT_A, L, L, BOT_B)]) == ([user(BOT_A, L, BOT_B)], {"removed": 1, "not_eligible": 1}))

print("[tool search]")
REF = {"type": "tool_reference", "tool_name": "SyntheticTool"}
FOUND = tool_result(1, [REF, REF])
SEARCH = [user(BOT_A), asst(tool_use(1))]
for text in ("Tool loaded.", "Tool loaded.\n"):
    LOADED = tx(text)
    check(f"{text!r} after a tool search is neutral and survives",
          removes(SEARCH + [user(FOUND, LOADED, L, BOT_B)], SEARCH + [user(FOUND, LOADED, BOT_B)])
          and removes(SEARCH + [user(FOUND, LOADED), asst(tool_use(2)), user(tool_result(2), L, BOT_B)],
                      SEARCH + [user(FOUND, LOADED), asst(tool_use(2)), user(tool_result(2), BOT_B)]))
    for label, content in (("text", "ok"), ("empty list", []), ("mixed list", [REF, tx("x")]),
                           ("text block list", [tx("x")])):
        check(f"{text!r} after a tool_result with {label} content is input",
              keeps(SEARCH + [user(tool_result(1, content), LOADED, L, BOT_B)], {"not_eligible": 1}))
    check(f"{text!r} as the first block of a message is input",
          keeps([user(BOT_A), user(LOADED, L, BOT_B)], {"not_eligible": 1})
          and keeps(SEARCH + [user(FOUND), user(LOADED, L, BOT_B)], {"not_eligible": 1}))
    check(f"{text!r} not directly after the tool search result is input",
          keeps(SEARCH + [user(FOUND, REM, LOADED, L, BOT_B)], {"not_eligible": 1}))
    check(f"{text!r} from a tool search doesn't answer the line",
          keeps([user(BOT_A, L, FOUND, LOADED)], {"left": 1}))
check("other text after a tool search is input",
      keeps(SEARCH + [user(FOUND, tx("Tool loaded. Thanks"), L, BOT_B)], {"not_eligible": 1}))

print("[structure]")
check("line as its own user message, string and list, is unchanged",
      keeps([user(BOT_A), {"role": "user", "content": WRAP}, user(BOT_B)], {"left": 1})
      and keeps([user(BOT_A), user(L), user(BOT_B)], {"left": 1}))
check("a line that is the first block goes and the message keeps its input",
      removes([user(BOT_A), user(L, BOT_B)], [user(BOT_A), user(BOT_B)]))

print("[cache_control]")


def cc(block, marker=CC):
    return {**block, "cache_control": marker}


check("marker moves to the previous block",
      removes([user(BOT_A, cc(L, CC5), BOT_B)], [user(cc(BOT_A, CC5), BOT_B)]))
check("marker moves to the next block when the previous has one",
      removes([user(cc(BOT_A), cc(L, CC5), BOT_B)], [user(cc(BOT_A), cc(BOT_B, CC5))]))
check("marker moves to the next block when there is no previous",
      removes([user(BOT_A), user(cc(L), BOT_B)], [user(BOT_A), user(cc(BOT_B))]))
check("marker goes when both neighbours have one",
      removes([user(cc(BOT_A), cc(L), cc(BOT_B, CC5))], [user(cc(BOT_A), cc(BOT_B, CC5))]))
check("a marker on another block doesn't move",
      removes([user(cc(BOT_A), L, BOT_B)], [user(cc(BOT_A), BOT_B)]))
check("a human's line keeps its marker", keeps([user(HUMAN, cc(L), BOT_B)], {"not_eligible": 1}))

print("[modes]")
MSGS = [user(BOT_A, L, BOT_B)]


def verbatim(path, b, h=None, name="m"):
    return post(path, b, h) == json.dumps(b).encode() and status(name) is None


t.STRIP_ANSWERED_NUDGE = "off"
check("off: received bytes forwarded", verbatim(seat("m"), body(MSGS, "m")))
t.STRIP_ANSWERED_NUDGE = "routed"
check("unrouted under routed: received bytes forwarded", verbatim(PATH, body(MSGS, "m"), name="ext"))
t.STRIP_ANSWERED_NUDGE = "all"
check("all: unrouted line removed", json.loads(post(PATH, body(MSGS, "m")))["messages"] == [user(BOT_A, BOT_B)])
t.STRIP_ANSWERED_NUDGE = "routed"
t.PASSTHROUGH = True
check("passthrough: received bytes forwarded", verbatim(seat("m"), body(MSGS, "m")))
t.PASSTHROUGH = False
check("subagent by system prompt: received bytes forwarded",
      verbatim(seat("m"), body(MSGS, "m-sub", system="You are an agent for Claude Code.")))
writer_mod._SESSION_MAIN_FP.clear()
FP_SYS = "x-anthropic-billing-header: cc_version=2.1.358.abc; cc_entrypoint=cli;\nYou are Claude Code."
flagged = body(MSGS, "m-id", system=FP_SYS)
before = verbatim(seat("m"), flagged, {"x-claude-code-agent-id": "sub-1"})
check("fingerprint of the synthetic billing header parses", writer_mod._billing_fingerprint(flagged))
writer_mod._SESSION_MAIN_FP["m-id"] = writer_mod._billing_fingerprint(flagged)
check("subagent by agent id: left alone whatever the session memory holds",
      before and verbatim(seat("m"), flagged, {"x-claude-code-agent-id": "sub-1"}))
check("side call: received bytes forwarded",
      verbatim(seat("m"), body(MSGS, "m-side"), {"x-claude-code-request-class": "auxiliary"}))
check("count_tokens: received bytes forwarded",
      verbatim("/agent/m/anthropic/v1/messages/count_tokens", body(MSGS, "m-count")))
check("no line: received bytes forwarded, nothing recorded",
      verbatim(seat("m"), body([user(BOT_A, BOT_B)], "m-none")) and "strip_answered_nudge" not in record("m"))

print("[fail-open]")


def boom(*a, **k):
    raise RuntimeError("synthetic")


for fn in ("_nudge_classify_lines", "_nudge_drop_blocks"):
    orig = getattr(t, fn)
    setattr(t, fn, boom)
    ok = verbatim(seat("fail"), body(MSGS, "fail"), name="fail")
    setattr(t, fn, orig)
    check(f"{fn} raising: received bytes forwarded, error recorded",
          ok and "synthetic" in record("fail").get("strip_answered_nudge_error", "")
          and "strip_answered_nudge" not in record("fail"))
orig, t._nudge_count_history = t._nudge_count_history, boom
out = post(seat("fail"), body(MSGS, "fail"))
t._nudge_count_history = orig
check("counter raising: request still forwarded", json.loads(out)["messages"] == [user(BOT_A, BOT_B)])
check("malformed messages don't raise",
      all(t._strip_answered_nudges(o, PATH, routed=True, main_line=lambda: True) is None
          for o in (None, [], {}, {"messages": "x"}, {"messages": [None, {"role": "user"}, user(None, tx(None))]})))
check("odd entries beside a line are passed over",
      removes([None, user(None, BOT_A, L, BOT_B)], [None, user(None, BOT_A, BOT_B)]))

if FAILS:
    print(f"\n{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("ALL PASS")
