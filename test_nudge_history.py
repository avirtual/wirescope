#!/usr/bin/env python3
import contextlib
import copy
import http.server
import io
import json
import os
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
for _k in ("SWALLOW_EMPTY_NUDGE", "STRIP_ANSWERED_NUDGE", "WIRESCOPE_PASSTHROUGH"):
    os.environ.pop(_k, None)
if "--forward" not in sys.argv:
    os.environ.pop("WIRESCOPE_MACHINE_INPUT_RE", None)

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
        cap = client.get("/_identity").json()["capabilities"]["strip_answered_nudge"]
    sys.stdout.buffer.write(b"CAP:" + json.dumps(cap).encode() + b"FORWARDED:" + out)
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


def strip(messages, routed=True, main=True, trailing=True):
    obj = {"messages": messages}
    before = copy.deepcopy(messages)
    res = t._strip_answered_nudges(obj, PATH, routed=routed, main_line=lambda: main, strip_trailing=trailing)
    assert messages == before, "input messages mutated"
    return obj["messages"], (res or {}).get("counts")


def keeps(messages, counts, **kw):
    return strip(messages, **kw) == (messages, counts)


def removes(messages, expected, n=1):
    return strip(messages) == (expected, {"removed": n}) and strip(expected) == (expected, None)


def status(agent):
    return client.get("/_status").json()["proxy"]["nudge_history"].get(agent)


def forwarded(agent):
    return client.get("/_status").json()["proxy"]["nudge_forwarded"].get(agent)


def record(agent):
    recs = [json.loads(p.read_text()) for p in writer_mod.Path(LOG_DIR).rglob("*.request.json")]
    return max((r for r in recs if r["agent"] == agent), key=lambda r: r["seq"])


def send(name, messages, **kw):
    raw = post(seat(name), {**body(messages, name), **kw})
    return None if raw is None else json.loads(raw)["messages"]


def forget():
    t._NUDGE_PRIOR.clear()
    t._NUDGE_SPENT.clear()


def flat(messages):
    return [b for m in messages for b in t._nudge_content_blocks(m)]


def times(messages, block):
    return sum(b.get("text", "").rstrip("\n") == block["text"].rstrip("\n") for b in flat(messages))


def no_line(messages):
    return not any(t._nudge_is_line_block(b) for b in flat(messages))


def nl(block):
    return {**block, "text": block["text"].rstrip("\n") + "\n"}


canon = warmth_mod._canon_message
FILLER = asst(tx("No response requested."))
RESUME = [user(BOT_A, L), FILLER]

print("[provenance]")
QUOTES = [user(HUMAN), asst(tx("Working.")),
          user(HUMAN, tx("quoted: " + WRAP + "what is this?")), asst(tx(WRAP), tool_use(1)),
          user(tool_result(1, WRAP), HUMAN), asst(tool_use(2)), user(tool_result(2, [tx("out"), tx(WRAP)]), HUMAN),
          {"role": "system", "content": WRAP}, {"role": "system", "content": [tx("hook"), L]},
          {"role": "assistant", "content": NUDGE},
          user(HUMAN, tx(WRAP + "hi")), user(HUMAN, tx("hi " + NUDGE)), user(HUMAN, tx(WRAP + WRAP)),
          user(HUMAN, tx(WRAP.replace("Please", "Now")))]
FIRST = QUOTES + [user(BOT_A, L, BOT_B)]
SECOND = FIRST[:-1] + [user(BOT_A, L, tx(BOT_B["text"])), asst(tx("Handled.")), user(tx("next question"))]
fwd1 = send("accept", FIRST)
rec1 = record("accept")
raw2 = post(seat("accept"), body(SECOND))
fwd2 = json.loads(raw2)["messages"]
check("only the exact line goes; every other copy survives", fwd1 == QUOTES + [user(BOT_A, BOT_B)], fwd1)
check("the later request drops the same line",
      fwd2 == QUOTES + [user(BOT_A, BOT_B)] + SECOND[-2:], fwd2)
check("first forwarded list is a byte-stable prefix of the second",
      [canon(m) for m in fwd2[:len(fwd1)]] == [canon(m) for m in fwd1])
check("capture record counts the exact line only", rec1.get("strip_answered_nudge") == {"removed": 1},
      rec1.get("strip_answered_nudge"))
check("the bare form is removed too", removes([user(BOT_A, tx(NUDGE), BOT_B)], [user(BOT_A, BOT_B)]))

print("[fresh process, old env variable]")
with tempfile.NamedTemporaryFile("w", suffix=".json") as fh:
    json.dump(body(SECOND), fh)
    fh.flush()
    for label, value in (("unset", None), ("set", PATTERN), ("matching nothing", "(?!)"), ("invalid", "([")):
        env = {k: v for k, v in os.environ.items() if k != "WIRESCOPE_MACHINE_INPUT_RE"}
        if value is not None:
            env["WIRESCOPE_MACHINE_INPUT_RE"] = value
        p = subprocess.run([sys.executable, os.path.abspath(__file__), "--forward", fh.name],
                           capture_output=True, env=env)
        cap, _, out = p.stdout.partition(b"FORWARDED:")
        check(f"variable {label}: same bytes, no pattern on /_identity",
              out == raw2 and json.loads(cap[cap.index(b"CAP:") + 4:]) == {"mode": "routed"},
              (cap[-200:], p.stderr[-400:]))

print("[who wrote the input doesn't matter]")
check("human input no longer keeps a line", removes([user(HUMAN, L, BOT_B)], [user(HUMAN, BOT_B)]))
check("'Tool loaded.' no longer keeps a line",
      removes([user(tx("Tool loaded."), L, BOT_B)], [user(tx("Tool loaded."), BOT_B)]))
check("unmatched text no longer keeps a line",
      removes([user(tx("other"), L, BOT_B)], [user(tx("other"), BOT_B)]))
IMG = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}}
check("a line followed only by non-text blocks goes",
      removes([user(BOT_A, L, IMG)], [user(BOT_A, IMG)])
      and removes([user(BOT_A, L, tool_result(1))], [user(BOT_A, tool_result(1))]))
check("a line followed by an assistant message goes, the filler stays",
      removes(RESUME + [user(BOT_B)], [user(BOT_A), FILLER, user(BOT_B)])
      and removes(RESUME, [user(BOT_A), FILLER]))
check("a line followed by a later user message goes",
      removes([user(BOT_A, L), user(BOT_B)], [user(BOT_A), user(BOT_B)]))
check("several lines go at once",
      removes([user(BOT_A, L, L, BOT_B, L), FILLER, user(BOT_C, L)],
              [user(BOT_A, BOT_B), FILLER, user(BOT_C)], 4))
SYS = {"role": "system", "content": "hook"}
check("a trailing system message doesn't hide a trailing line",
      removes([user(BOT_A, L), SYS], [user(BOT_A), SYS])
      and keeps([user(BOT_A, L), SYS], {"left": 1}, trailing=False))

print("[line and delivery]")


def once(got, *blocks):
    return got is not None and no_line(got) and all(times(got, b) == 1 for b in blocks)


for label, history in (("normal flow", []), ("after the resume filler", RESUME)):
    name = "ld" + str(len(history))
    seen_a = [BOT_A] if history else []
    forget()
    first = send(name, [user(tx("[bot:ci] job 1 done"))])
    swallowed = send(name, [user(BOT_A, L)]) is None
    if history:
        got = send(name, history + [user(L, BOT_B)])
    else:
        got = send(name, [user(BOT_A, L, BOT_B)])
    check(f"[line, delivery], {label}, known previous request: delivered once, no line",
          swallowed and once(first, BOT_A) and once(got, BOT_A, BOT_B), got)
    before = send(name + "d", history + [user(BOT_B)])
    after = send(name + "d", history + [user(nl(BOT_B), L)])
    check(f"[delivery, line], {label}, known previous request: answered locally, delivery sent before",
          after is None and once(before, BOT_B, *seen_a), (before, after))
    forget()
    got = send(name + "n", history + [user(L, BOT_B)])
    check(f"[line, delivery], {label}, no proxy history: delivered once, no line",
          once(got, BOT_B, *seen_a), got)
    forget()
    got = send(name + "m", history + [user(nl(BOT_B), L)])
    check(f"[delivery, line], {label}, no proxy history: delivered once, no line",
          once(got, BOT_B, *seen_a) and forwarded(name + "m") == {"no_prior": 1}
          and record(name + "m")["nudge_forwarded"] == {"reason": "no_prior", "line": "removed"}, got)

for label, b in (("with", nl(BOT_B)), ("without", BOT_B)):
    name = "unseen-" + label
    send(name, [user(BOT_A)])
    got = send(name, [user(BOT_A, b, L)])
    check(f"an unseen delivery {label} a newline before a trailing line reaches the model once",
          got == [user(BOT_A, b)] and forwarded(name) == {"differs": 1}, (got, forwarded(name)))
forget()
send("nonl", [user(BOT_B, L)])
check("no newline and no previous request: reason no_prior", forwarded("nonl") == {"no_prior": 1})
raw = body([user(BOT_B, L)])
raw.pop("metadata")
got = post(seat("nosid"), raw)
check("no newline and no session: reason no_session, line gone",
      forwarded("nosid") == {"no_session": 1} and json.loads(got)["messages"] == [user(BOT_B)])
send("ns", [user(tx("[bot:ci] job 1 done"))])
check("not streamed: line gone", send("ns", [user(BOT_A, L)], stream=False) == [user(BOT_A)]
      and forwarded("ns") == {"not_streamed": 1})

print("[reminder-form input]")
send("rem", [user(tx("[bot:ci] job 1 done"))])
check("the line before it is answered locally", send("rem", [user(BOT_A, L)]) is None)
check("the line goes, the reminder stays, nothing counted as forwarded",
      send("rem", [user(BOT_A, L, REM)]) == [user(BOT_A, REM)] and forwarded("rem") is None
      and "nudge_forwarded" not in record("rem") and status("rem") == {"removed": 1, "refused": 0},
      (forwarded("rem"), status("rem")))

print("[refused]")
ALONE = {"string": {"role": "user", "content": WRAP}, "[L]": user(L), "[L, L]": user(L, L)}
for i, (label, msg) in enumerate(ALONE.items()):
    n = len(t._nudge_content_blocks(msg))
    for where, msgs in (("history", [user(BOT_A), asst(tx("ok")), msg, asst(tx("ok")), user(BOT_B)]),
                        ("trailing", [user(BOT_A), asst(tx("ok")), msg])):
        name = f"refused-{i}-{where}"
        b = body(msgs, name)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            out = post(seat(name), b)
        logged = [x for x in buf.getvalue().splitlines() if x.startswith(("[nudge-strip]", "[nudge-forward]"))]
        counted = (status(name) == {"removed": 0, "refused": 1} and forwarded(name) is None if where == "history"
                   else forwarded(name) == {"no_prior": 1}
                   and record(name).get("nudge_forwarded") == {"reason": "no_prior", "line": "kept"})
        check(f"{label} in {where}: forwarded unchanged, counted, on the record",
              out == json.dumps(b).encode() and counted
              and record(name).get("strip_answered_nudge") == {"refused": n},
              (status(name), forwarded(name), record(name).get("strip_answered_nudge")))
        lines_new = 2 if (label, where) == ("[L, L]", "trailing") else 1
        check(f"{label} in {where}: {lines_new} log lines", len(logged) == lines_new, logged)
check("a refused message doesn't stop removal elsewhere",
      strip([user(L), asst(tx("ok")), user(BOT_A, L, BOT_B)])
      == ([user(L), asst(tx("ok")), user(BOT_A, BOT_B)], {"refused": 1, "removed": 1}))

print("[growing conversation]")
M1 = user(BOT_A, L, nl(BOT_B), L)
HIST = [M1, FILLER]
M2 = user(nl(BOT_C), L, REM)
LOOP = HIST + [M2, asst(tool_use(1))]
M3 = user(tool_result(1), L, HUMAN)
D, E = tx("[bot:ci] job 4 done\n"), tx("[bot:ci] job 5 done")
TAIL = LOOP + [M3, asst(tx("Done."))]
STEPS = [([user(tx("[bot:ci] job 1 done"))], True, 0), ([user(BOT_A, L)], False, 0),
         ([user(BOT_A, L, BOT_B)], True, 1), ([M1], False, 1),
         (HIST + [user(BOT_C)], True, 2), (HIST + [user(nl(BOT_C), L)], False, 2),
         (HIST + [M2], True, 3), (LOOP + [user(tool_result(1))], True, 3),
         (LOOP + [user(tool_result(1), L)], False, 3), (LOOP + [user(tool_result(1), L)], True, 3),
         (LOOP + [M3], True, 4), (TAIL + [user(D, L)], True, 4),
         (TAIL + [user(D, L), asst(tx("Done.")), user(E)], True, 5)]


def blocks_of(msg):
    return [canon({**b, "text": b["text"].rstrip("\n")} if b.get("type") == "text" else b)
            for b in msg["content"]]


def is_prefix(a, b):
    last = len(a) - 1
    return ([canon(m) for m in a[:last]] == [canon(m) for m in b[:last]]
            and a[last]["role"] == b[last]["role"]
            and blocks_of(b[last])[:len(a[last]["content"])] == blocks_of(a[last]))


prev = None
for i, (msgs, upstream, total) in enumerate(STEPS):
    got = send("grow", msgs)
    ok = (got is not None) == upstream
    if got is not None:
        ok = ok and no_line(got) and (prev is None or is_prefix(prev, got))
        prev = got
    check(f"step {i}: {'forwarded, no line, extends the last one' if upstream else 'answered locally'}", ok, got)
    check(f"step {i}: {total} history lines counted", (status("grow") or {"removed": 0})["removed"] == total,
          status("grow"))
check("a locally answered request leaves its line in the capture",
      send("cap", [user(tx("[bot:ci] job 1 done"))]) and send("cap", [user(BOT_A, L)]) is None
      and record("cap")["strip_answered_nudge"] == {"left": 1}
      and record("cap")["body"]["messages"][0]["content"][1]["text"] == WRAP)
check("only the trailing lines sent upstream are counted as forwarded",
      forwarded("grow") == {"repeat": 1, "differs": 1}, forwarded("grow"))

print("[count once]")
AFTER = [asst(tool_use(1)), user(tool_result(1))]
for i, (label, start) in enumerate((("[A, L, B]", [user(BOT_A, L, BOT_B)]),
                                    ("resume", RESUME + [user(BOT_B)]),
                                    ("two lines in one message", [user(BOT_A, L, L, BOT_B)]))):
    name = f"once-{i}"
    send(name, start)
    check(f"{label}: counted on the first request", status(name) == {"removed": 1, "refused": 0}, status(name))
    send(name, start + AFTER)
    send(name, start + AFTER + [asst(tx("ok")), user(BOT_C)])
    check(f"{label}: not counted again in a tool loop or a later turn", status(name)["removed"] == 1, status(name))
forget()
send("retry", [user(BOT_A, L)])
send("retry", [user(BOT_A, L)])
check("a retried trailing line is not counted as history",
      status("retry") is None and forwarded("retry") == {"no_prior": 1, "differs": 1}, forwarded("retry"))
LOOPED = [user(BOT_A, L), *AFTER]
send("retry", LOOPED)
send("retry", LOOPED + [asst(tool_use(2)), user(tool_result(2))])
check("it is counted once when it becomes history", status("retry") == {"removed": 1, "refused": 0}, status("retry"))
post(seat("sys"), body([user(BOT_A, L, BOT_B), SYS], "sys"))
check("counted when a system message trails", status("sys") == {"removed": 1, "refused": 0})
ping = {**body([user(BOT_A, L, BOT_B)], "ping"), "max_tokens": 1,
        "tools": [{"name": "Bash", "description": "run", "input_schema": {"type": "object"}}]}
real = json.loads(post(seat("ping"), {**ping, "max_tokens": 64000}))
pinged = json.loads(post(seat("ping"), ping))
check("a ping forwards the same history as the real request and is not counted",
      pinged["messages"] == real["messages"] == [user(BOT_A, BOT_B)] and status("ping")["removed"] == 1)

print("[decision]")
calls = []
orig = t._nudge_swallow_decision


def counting(*a):
    calls.append(a)
    return orig(*a)


t._nudge_swallow_decision = counting
send("dec", [user(tx("[bot:ci] job 1 done"))])
calls.clear()
swallowed = send("dec", [user(BOT_A, L)]) is None
t._nudge_swallow_decision = orig
check("the local answer is decided exactly once per request", swallowed and len(calls) == 1, len(calls))

print("[cache_control]")


def cc(block, marker=CC):
    return {**block, "cache_control": marker}


check("marker moves to the previous block",
      removes([user(BOT_A, cc(L, CC5), BOT_B)], [user(cc(BOT_A, CC5), BOT_B)]))
check("marker on a trailing line moves to the previous block",
      removes([user(BOT_A, cc(L))], [user(cc(BOT_A))]))
check("marker moves to the next block when the previous has one",
      removes([user(cc(BOT_A), cc(L, CC5), BOT_B)], [user(cc(BOT_A), cc(BOT_B, CC5))]))
check("marker moves to the next block when there is no previous",
      removes([user(BOT_A), user(cc(L), BOT_B)], [user(BOT_A), user(cc(BOT_B))]))
check("marker goes when both neighbours have one",
      removes([user(cc(BOT_A), cc(L), cc(BOT_B, CC5))], [user(cc(BOT_A), cc(BOT_B, CC5))]))
check("a marker on another block doesn't move",
      removes([user(cc(BOT_A), L, BOT_B)], [user(cc(BOT_A), BOT_B)]))
check("a refused line keeps its marker", keeps([user(cc(L)), user(BOT_B)], {"refused": 1}))

print("[modes]")
MSGS = [user(BOT_A, L, BOT_B)]
LIVE = [user(BOT_A, L, BOT_B, L)]


def verbatim(path, b, h=None, name="m"):
    return post(path, b, h) == json.dumps(b).encode() and status(name) is None


t.STRIP_ANSWERED_NUDGE = "off"
check("off: received bytes forwarded", verbatim(seat("m"), body(MSGS, "m")))
check("strip off, swallow on: nothing removed, record says kept",
      verbatim(seat("m"), body(LIVE, "m-live")) and "strip_answered_nudge" not in record("m")
      and record("m")["nudge_forwarded"]["line"] == "kept")
t.STRIP_ANSWERED_NUDGE = "routed"
t.SWALLOW_EMPTY_NUDGE = "off"
check("strip on, swallow off: trailing line left, history line removed",
      send("swoff", LIVE) == [user(BOT_A, BOT_B, L)]
      and record("swoff")["strip_answered_nudge"] == {"removed": 1, "left": 1}
      and record("swoff")["nudge_forwarded"] == {"reason": "off", "line": "kept"}, record("swoff"))
t.SWALLOW_EMPTY_NUDGE = "routed"
check("unrouted under routed: received bytes forwarded", verbatim(PATH, body(MSGS, "m"), name="ext"))
t.STRIP_ANSWERED_NUDGE = "all"
check("strip all, swallow routed: unrouted history line removed, trailing left",
      json.loads(post(PATH, body(LIVE, "m-ext")))["messages"] == [user(BOT_A, BOT_B, L)])
t.STRIP_ANSWERED_NUDGE = "routed"
t.PASSTHROUGH = True
check("passthrough: received bytes forwarded", verbatim(seat("m"), body(MSGS, "m")))
t.PASSTHROUGH = False
SUB_SYS = "You are an agent for Claude Code."
check("subagent by system prompt: received bytes forwarded, history and trailing",
      verbatim(seat("m"), body(MSGS, "m-sub", system=SUB_SYS))
      and verbatim(seat("m"), body(LIVE, "m-sub", system=SUB_SYS))
      and record("m")["nudge_forwarded"] == {"reason": "subagent", "line": "kept"})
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


for fn in ("_nudge_classify_lines", "_nudge_drop_blocks", "_nudge_new_history"):
    orig = getattr(t, fn)
    setattr(t, fn, boom)
    ok = verbatim(seat("fail"), body(MSGS, "fail"), name="fail")
    setattr(t, fn, orig)
    check(f"{fn} raising: received bytes forwarded, error recorded",
          ok and "synthetic" in record("fail").get("strip_answered_nudge_error", "")
          and "strip_answered_nudge" not in record("fail"))
orig, t._nudge_swallow_decision = t._nudge_swallow_decision, boom
got = send("decfail", [user(BOT_A, L)])
t._nudge_swallow_decision = orig
check("decision raising: request forwarded, error recorded",
      got == [user(BOT_A)] and "synthetic" in record("decfail").get("nudge_decision_error", ""), got)
orig, t._nudge_count_history = t._nudge_count_history, boom
out = post(seat("fail"), body(MSGS, "fail"))
t._nudge_count_history = orig
check("counter raising: request still forwarded", json.loads(out)["messages"] == [user(BOT_A, BOT_B)])
check("malformed messages don't raise",
      all(strip(m) == (m, None) for m in ("x", [None, {"role": "user"}, user(None, tx(None))]))
      and all(t._strip_answered_nudges(o, PATH, routed=True, main_line=lambda: True, strip_trailing=True) is None
              for o in (None, [], {})))
check("odd entries beside a line are passed over",
      removes([None, {"role": "user"}, user(None, BOT_A, L, BOT_B)],
              [None, {"role": "user"}, user(None, BOT_A, BOT_B)]))

if FAILS:
    print(f"\n{len(FAILS)} FAILED: {FAILS}")
    sys.exit(1)
print("ALL PASS")
