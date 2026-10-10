#!/usr/bin/env python3
import contextlib
import copy
import http.server
import io
import json
import os
import socket
import sys
import tempfile
import threading

STUB_SEEN = []


def _sse():
    def ev(name, data):
        return f"event: {name}\ndata: {json.dumps(data)}\n\n"
    return "".join([
        ev("message_start", {"type": "message_start", "message": {
            "id": "msg_up", "type": "message", "role": "assistant", "model": "claude-fable-5-1",
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 0,
                      "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}}),
        ev("content_block_start", {"type": "content_block_start", "index": 0,
                                   "content_block": {"type": "text", "text": ""}}),
        ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                   "delta": {"type": "text_delta", "text": "ok"}}),
        ev("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ev("message_delta", {"type": "message_delta",
                             "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                             "usage": {"output_tokens": 1}}),
        ev("message_stop", {"type": "message_stop"}),
    ]).encode()


class _Stub(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        STUB_SEEN.append(raw)
        blob = _sse()
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("content-length", str(len(blob)))
        self.end_headers()
        self.wfile.write(blob)


with socket.socket() as _s:
    _s.bind(("127.0.0.1", 0))
    PORT = _s.getsockname()[1]
_srv = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), _Stub)
threading.Thread(target=_srv.serve_forever, daemon=True).start()

LOG_DIR = tempfile.mkdtemp(prefix="tm-logs-")
os.environ["LOG_DIR"] = LOG_DIR
os.environ["WARMTH_DB"] = os.path.join(tempfile.mkdtemp(prefix="tm-db-"), "w.sqlite")
os.environ.pop("WIRESCOPE_PASSTHROUGH", None)
os.environ.pop("WS_OMIT_DEFAULT", None)
os.environ.pop("WS_SPAWN_DIRECTIVES", None)

import logproxy as lp
from proxylab import core as core_mod
from proxylab import transforms as transforms_mod
from proxylab import writer as writer_mod
from starlette.testclient import TestClient

core_mod.UPSTREAM = f"http://127.0.0.1:{PORT}"

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "teammate")


def fixture(name):
    with open(os.path.join(FIX, name)) as fh:
        return json.load(fh)


SPAWN = fixture("teammate-spawn.request.json")
OLD_SECTION = fixture("claudemd-section-2.1.263.json")["text"]
HDR = fixture("headers.json")
PROMPT_IDX = 3
OPEN_TAG = SPAWN["messages"][0]["content"][PROMPT_IDX]["text"].split("\n", 1)[0]
CLOSE_TAG = "</teammate-message>"
NAMES = ["Agent", "Bash", "Edit", "Read", "SendMessage", "Skill", "WebFetch", "WebSearch", "Write"]

c = TestClient(lp.app)
BASE = {"content-type": "application/json", "authorization": "Bearer test"}
ROUTE = "/agent/seat-a/anthropic/v1/messages?beta=true"
_SEQ = [0]


def spawn(directives, session=None, wrapped=True):
    o = copy.deepcopy(SPAWN)
    _SEQ[0] += 1
    sid = session or f"00000000-0000-4000-8000-{_SEQ[0]:012d}"
    meta = json.loads(o["metadata"]["user_id"])
    meta["session_id"] = meta["parent_session_id"] = sid
    o["metadata"]["user_id"] = json.dumps(meta, separators=(",", ":"))
    b = o["messages"][0]["content"][PROMPT_IDX]
    b["text"] = b["text"].replace("@@DIRECTIVES@@", directives)
    if not wrapped:
        b["text"] = b["text"].split("\n", 1)[1].replace("\n" + CLOSE_TAG + "\n", "\n")
    return o


def post(body, agent_id=None):
    STUB_SEEN.clear()
    out = io.StringIO()
    hdrs = {**BASE, **HDR}
    if agent_id:
        hdrs["x-claude-code-agent-id"] = agent_id
    elif agent_id is False:
        hdrs = dict(BASE)
    with contextlib.redirect_stdout(out):
        r = c.post(ROUTE, content=json.dumps(body).encode(), headers=hdrs)
        writer_mod._WRITE_Q.join()
    sys.stdout.write("".join(f"    | {line}\n" for line in out.getvalue().splitlines()
                             if line.startswith("[wirescope]")))
    sent = STUB_SEEN[-1] if STUB_SEEN else b""
    files = sorted(writer_mod.Path(LOG_DIR).rglob("*.request.json"),
                   key=lambda p: int(p.name.split("-")[0]))
    return r, sent, json.loads(sent) if sent else {}, json.loads(files[-1].read_text()), out.getvalue()


def sid_of(o):
    return json.loads(o["metadata"]["user_id"])["session_id"]


def ignored_unknown(rec, out):
    return [e for e in rec.get("ws_directives_ignored") or [] if e["reason"] == "unknown directive"] + [
        line for line in loud(out) if "(unknown directive)" in line]


def compacted(o):
    m0 = o["messages"][0]["content"]
    m0[PROMPT_IDX] = {"type": "text", "text": "This session is being continued from a previous conversation."}
    o["messages"].append({"role": "assistant", "content": [{"type": "text", "text": "ok"}]})
    o["messages"].append({"role": "user", "content": [{"type": "text", "text": "carry on"}]})
    return o


def blocks(fwd):
    return [b["text"] for b in fwd["messages"][0]["content"]]


def prompt(fwd):
    return next(t for t in blocks(fwd) if t.startswith("<teammate-message"))


def loud(out):
    return [line for line in out.splitlines() if line.startswith("[wirescope] directive ignored")]


def has_claudemd(fwd):
    return any("Contents of <repo>/CLAUDE.md" in t for t in blocks(fwd))


def has_email(fwd):
    return any("# userEmail" in t for t in blocks(fwd))


print("[wire shape]")
check("fixture prompt block opens with the teammate tag on its own line, closes at its end",
      OPEN_TAG.startswith("<teammate-message ") and OPEN_TAG.endswith(">")
      and SPAWN["messages"][0]["content"][PROMPT_IDX]["text"].rstrip().endswith(CLOSE_TAG))
check("the CLAUDE.md block is its own messages[0] reminder",
      SPAWN["messages"][0]["content"][0]["text"].startswith(
          "<system-reminder>\nCodebase and user instructions are shown below."))

print("[parse through the wrapper]")
for tag in (OPEN_TAG, '<teammate-message summary="s" teammate_id="t" color="blue">', "<teammate-message>"):
    t = f"{tag}\n[wirescope:omit useremail]\nbody\n{CLOSE_TAG}"
    check(f"directive read after {tag[:40]}…", writer_mod._parse_leading_pairs(t) == [("omit", "useremail")])
check("a single-line teammate message is not an opening tag",
      writer_mod._parse_leading_pairs(f"<teammate-message teammate_id=\"x\">hi{CLOSE_TAG}\n"
                                      "[wirescope:omit useremail]") == [])
check("a directive in front of the wrapper tag is still read (strict head)",
      writer_mod._parse_leading_pairs("[wirescope:omit useremail]\n" + OPEN_TAG + "\nbody") == [("omit", "useremail")])
check("another tag at the head does not open the head",
      writer_mod._parse_leading_pairs("<other-message a=\"b\">\n[wirescope:omit useremail]\nx") == [])

print("[forwarded body: omit + tools + agent-name inside the wrapper]")
DIRS = ("[wirescope:agent-name spec-drafter-x]\n[wirescope:omit claudemd,useremail]\n"
        "[wirescope:tools Read,Grep,Glob,Bash,Write]\n")
DIRS_BODY = spawn(DIRS)
r, sent, fwd, rec, out = post(DIRS_BODY)
check("200 from the stub", r.status_code == 200, r.status_code)
check("omit claudemd removes the CLAUDE.md block", not has_claudemd(fwd), blocks(fwd)[:1])
check("omit useremail removes the email section", not has_email(fwd))
check("omit claudemd: relocate places no marker, none forwarded in messages[0]",
      "env_relocate" not in rec
      and not any(b.get("cache_control") for b in fwd["messages"][0]["content"]),
      (rec.get("env_relocate"), [b.get("cache_control") for b in fwd["messages"][0]["content"]]))
check("ws_omit records both as omitted, nothing missed",
      rec.get("ws_omit", {}).get("omitted") == ["claudemd", "useremail"]
      and rec["ws_omit"].get("missed") == [], rec.get("ws_omit"))
check("tools allowlist trims tools[] to the named tools that exist",
      [t["name"] for t in fwd["tools"]] == ["Bash", "Read", "Write"], [t["name"] for t in fwd["tools"]])
check("agent-name resolves from the wrapped spawn",
      writer_mod._subagent_marker_name(spawn(DIRS)) == "spec-drafter-x")
SUBS = c.get(f"/_status?session={sid_of(DIRS_BODY)}").json()["sessions"][0].get("sub_agents") or []
check("/_status sub_agents[] display_name is the directive label, not the header's",
      [s.get("display_name") for s in SUBS] == ["spec-drafter-x"], SUBS)
check("directive lines are gone from the forwarded body", "[wirescope:" not in json.dumps(fwd["messages"]))
check("forwarded prompt keeps the open + close tags byte-identical",
      prompt(fwd).startswith(OPEN_TAG + "\nYou draft a ticket spec")
      and prompt(fwd).endswith("\n" + CLOSE_TAG + "\n"), prompt(fwd)[:120])
check("forwarded prompt equals the no-directive prompt", prompt(fwd) == prompt(post(spawn(""))[2]))
check("nothing ignored, no warning line", "ws_directives_ignored" not in rec and not loud(out),
      (rec.get("ws_directives_ignored"), out))

print("[replace claudemd on the new block]")
r, sent, fwd, rec, out = post(spawn("[wirescope:replace claudemd Follow only docs/LEAN.md]\n"))
cm = blocks(fwd)[0]
check("the block stays in place and its body is the one-liner",
      cm == "<system-reminder>\nFollow only docs/LEAN.md\n</system-reminder>", cm[:160])
check("replace is recorded, the email section is untouched",
      rec["ws_omit"].get("replaced") == ["claudemd"] and has_email(fwd), rec.get("ws_omit"))

print("[old # claudeMd section shape still omits]")
o = spawn("[wirescope:omit claudemd]\n")
o["messages"][0]["content"][0]["text"] = OLD_SECTION
r, sent, fwd, rec, out = post(o)
check("the # claudeMd section is gone and # userEmail survives",
      "# claudeMd" not in blocks(fwd)[0] and "# userEmail" in blocks(fwd)[0]
      and "placeholder rule one" not in blocks(fwd)[0], blocks(fwd)[0][:200])
check("recorded as omitted", rec["ws_omit"].get("omitted") == ["claudemd"], rec.get("ws_omit"))

print("[wrapped spawn with no directives]")
plain = spawn("")
raw_in = json.dumps(plain).encode()
r, sent, fwd, rec, out = post(plain)
check("the teammate prompt block forwards byte-identical",
      prompt(fwd) == plain["messages"][0]["content"][PROMPT_IDX]["text"])
fwd_m0 = fwd["messages"][0]["content"]
check("relocate marks the CLAUDE.md run's last block (userEmail), nothing else",
      rec.get("env_relocate", {}).get("bundle_marker") == "added"
      and fwd_m0[1].pop("cache_control", None) == {"type": "ephemeral"}, rec.get("env_relocate"))
check("messages[] otherwise forwards byte-identical",
      json.dumps(fwd["messages"]) == json.dumps(plain["messages"]))
transforms_mod.PASSTHROUGH = True
r, sent, fwd_pt, rec_pt, out = post(spawn(""))
transforms_mod.PASSTHROUGH = False
check("WIRESCOPE_PASSTHROUGH: no relocate, CLAUDE.md run forwarded unmarked",
      "env_relocate" not in rec_pt
      and json.dumps(fwd_pt["messages"]) == json.dumps(plain["messages"]), rec_pt.get("env_relocate"))
check("tools[] forwards untouched", fwd["tools"] == plain["tools"])
check("no ws_* transform recorded, no warning",
      not any(k in rec for k in ("ws_omit", "ws_tools", "ws_strip_spawn", "ws_directives_ignored"))
      and not loud(out), [k for k in rec if k.startswith("ws")])

print("[directive after a non-directive line]")
late = spawn("Some preface line.\n[wirescope:omit useremail]\n")
base = spawn("Some preface line.\n")
r, sent, fwd_late, rec, out = post(late)
fwd_base = post(base)[2]
check("not applied: the email section is still forwarded", has_email(fwd_late))
check("recorded as not at head",
      rec.get("ws_directives_ignored") == [{"directive": "[wirescope:omit useremail]",
                                            "reason": "not at head"}], rec.get("ws_directives_ignored"))
check("one stdout line names it",
      len(loud(out)) == 1 and "[wirescope:omit useremail] (not at head)" in loud(out)[0], out)
check("forwarded body equals the same spawn without the late directive, apart from that line",
      json.dumps(fwd_late["messages"]).replace("[wirescope:omit useremail]\\n", "")
      == json.dumps(fwd_base["messages"]) and fwd_late["tools"] == fwd_base["tools"])
check("the late line is left in the forwarded text", "[wirescope:omit useremail]" in prompt(fwd_late))

print("[unknown directive at the head]")
r, sent, fwd, rec, out = post(spawn("[wirescope:omit useremail]\n[wirescope:frobnicate on]\n"))
check("reported as unknown directive",
      rec.get("ws_directives_ignored") == [{"directive": "[wirescope:frobnicate on]",
                                            "reason": "unknown directive"}], rec.get("ws_directives_ignored"))
check("stdout line names it", any("[wirescope:frobnicate on] (unknown directive)" in l for l in loud(out)), out)
check("the known directive beside it still applies", not has_email(fwd))

print("[no match: printed once per line + target]")
SID_NM = "00000000-0000-4000-8000-0000000000aa"
nm = spawn("[wirescope:omit useremail]\n", session=SID_NM)
nm["messages"][0]["content"].pop(1)
outs, recs = [], []
for _ in range(2):
    r, sent, fwd, rec, out = post(nm, agent_id="nm-line@session-00000000")
    outs.append(loud(out))
    recs.append(rec.get("ws_directives_ignored"))
want = [{"directive": "omit useremail", "reason": "no match"}]
check("recorded as no match on both requests", recs == [want, want], recs)
check("stdout line on the first request only",
      len(outs[0]) == 1 and "omit useremail (no match)" in outs[0][0] and outs[1] == [], outs)
r, sent, fwd, rec, out = post(nm, agent_id="other-line@session-00000000")
check("a different agent line in the same session prints its own line once", len(loud(out)) == 1, out)
_cap = transforms_mod._WS_NO_MATCH_CAP
transforms_mod._WS_NO_MATCH_CAP = 2
for i in range(3):
    post(nm, agent_id=f"evict-{i}@session-00000000")
check("the no-match bookkeeping evicts the oldest line past the cap",
      list(transforms_mod._WS_NO_MATCH_SEEN) == [(SID_NM, "evict-1@session-00000000", "useremail"),
                                                 (SID_NM, "evict-2@session-00000000", "useremail")],
      list(transforms_mod._WS_NO_MATCH_SEEN))
transforms_mod._WS_NO_MATCH_CAP = _cap

print("[every consumed verb is a known directive]")
for d in ("agent-name probe", "omit useremail", "keep useremail", "replace useremail short",
          "tools Read", "strip-tools Bash", "keep-tools Bash", "keep-mcp x", "strip-thinking off"):
    r, sent, fwd, rec, out = post(spawn(f"[wirescope:{d}]\n"))
    check(f"[wirescope:{d}] at the head is not reported unknown", not ignored_unknown(rec, out),
          (rec.get("ws_directives_ignored"), out))

print("[later message / tool_result]")
later = spawn("")
later["messages"] += [
    {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "Read",
                                       "input": {"file_path": "x"}}]},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1",
         "content": f"{OPEN_TAG}\n[wirescope:omit useremail]\n[wirescope:bogus x]\n{CLOSE_TAG}\n"
                    "<system-reminder>\nCodebase and user instructions are shown below. quoted\n</system-reminder>"},
        {"type": "text", "text": f"{OPEN_TAG}\n[wirescope:omit claudemd,useremail]\n[wirescope:frobnicate on]\n"
                                 f"more work\n{CLOSE_TAG}\n"},
        {"type": "text", "text": "<system-reminder>\nCodebase and user instructions are shown below. later\n"
                                 "</system-reminder>"}]}]
r, sent, fwd, rec, out = post(later)
check("nothing reported", "ws_directives_ignored" not in rec and not loud(out),
      (rec.get("ws_directives_ignored"), out))
check("nothing applied: CLAUDE.md block and email kept", has_claudemd(fwd) and has_email(fwd))
check("the mid-conversation teammate message forwards unchanged",
      fwd["messages"][2]["content"][1] == later["messages"][2]["content"][1])
active = copy.deepcopy(later)
active["messages"][0] = spawn("[wirescope:omit claudemd]\n")["messages"][0]
r, sent, fwd, rec, out = post(active)
check("under an active omit claudemd, the messages[0] CLAUDE.md block is dropped",
      not has_claudemd(fwd) and rec["ws_omit"].get("omitted") == ["claudemd"], rec.get("ws_omit"))
check("under an active omit, the tool_result quoting the CLAUDE.md opener is untouched",
      fwd["messages"][2]["content"][0] == active["messages"][2]["content"][0])
check("under an active omit, a later user block opening like the CLAUDE.md block survives",
      fwd["messages"][2]["content"][2] == active["messages"][2]["content"][2], fwd["messages"][2]["content"])
check("under an active omit, the mid-conversation directives apply nothing and report nothing",
      has_email(fwd) and fwd["messages"][2]["content"][1] == active["messages"][2]["content"][1]
      and "ws_directives_ignored" not in rec and not loud(out), (rec.get("ws_directives_ignored"), out))

print("[unwrapped spawn]")
r, sent, fwd, rec, out = post(spawn(DIRS, wrapped=False))
check("unwrapped prompt has no tag", not blocks(spawn(DIRS, wrapped=False))[PROMPT_IDX].startswith("<"))
check("omit claudemd,useremail + tools apply as before (plus the claudemd block fix)",
      not has_claudemd(fwd) and not has_email(fwd)
      and [t["name"] for t in fwd["tools"]] == ["Bash", "Read", "Write"])
check("directives stripped; prompt starts at its first prose line",
      blocks(fwd)[PROMPT_IDX - 2].startswith("You draft a ticket spec"), blocks(fwd))
check("a late directive in an unwrapped prompt is still ignored",
      writer_mod._ws_spawn_pairs(spawn("Preface.\n[wirescope:omit useremail]\n", wrapped=False)) == [])
check("strip of an unwrapped head matches the pre-change behaviour (leading blanks dropped)",
      writer_mod._ws_strip_leading_directives("\n\n[wirescope:omit x]\n\nbody\n") == ("body\n", 1))

print("[teammate is a subagent: operator default]")
TM_DIRS = "[wirescope:omit claudemd]\n[wirescope:tools Read,Bash]\n"
TM_AID = "drafter@session-00000000"
t1 = spawn(TM_DIRS)
check("the teammate spawn carries no cc_is_subagent flag",
      "cc_is_subagent" not in json.dumps(t1["system"]) and "cc_is_subagent" not in json.dumps(HDR))
r, sent, fwd, rec, out = post(t1, agent_id=TM_AID)
check("turn 1: omit claudemd + tools apply",
      not has_claudemd(fwd) and [t["name"] for t in fwd["tools"]] == ["Bash", "Read"],
      (blocks(fwd)[:1], [t["name"] for t in fwd["tools"]]))
t2 = compacted(spawn("", session=sid_of(t1)))
check("post-compact body carries no spawn block, same fingerprint as turn 1",
      not writer_mod._ws_spawn_pairs(t2)
      and writer_mod._billing_fingerprint(t2) == writer_mod._billing_fingerprint(t1))
r, sent, fwd, rec, out = post(t2, agent_id=TM_AID)
check("a wrapped spawn's directives are not remembered for a later unwrapped turn",
      has_claudemd(fwd) and fwd["tools"] == t2["tools"] and "ws_omit" not in rec,
      (rec.get("ws_omit"), [t["name"] for t in fwd["tools"]]))

print("[teammate-wrapped spawn directives are final]")
RS_AID = "respawned@session-00000000"
first = spawn("[wirescope:tools Read]\n")
r, sent, fwd, rec, out = post(first, agent_id=RS_AID)
check("a wrapped teammate turn with directives applies them",
      [t["name"] for t in fwd["tools"]] == ["Read"], [t["name"] for t in fwd["tools"]])
second = spawn("", session=sid_of(first))
check("the same-name respawn carries the first instance's fingerprint",
      writer_mod._billing_fingerprint(second) == writer_mod._billing_fingerprint(first))
r, sent, fwd, rec, out = post(second, agent_id=RS_AID)
check("a same-name wrapped respawn with no directives forwards the full tools[]",
      fwd["tools"] == second["tools"], [t["name"] for t in fwd["tools"]])


def task_sub(directives, session=None):
    o = spawn(directives, session=session, wrapped=False)
    o["system"][0]["text"] += " cc_is_subagent=true;"
    return o


TASK_AID = "a1b2c3d4e5f60718"
ts1 = task_sub(TM_DIRS)
r, sent, fwd, rec, out = post(ts1, agent_id=TASK_AID)
check("CLI Task subagent turn 1: omit claudemd + tools apply",
      not has_claudemd(fwd) and [t["name"] for t in fwd["tools"]] == ["Bash", "Read"],
      [t["name"] for t in fwd["tools"]])
ts2 = task_sub("", session=sid_of(ts1))
check("CLI Task continuation is unwrapped, directive-less, same fingerprint",
      writer_mod._billing_is_subagent(ts2) and not writer_mod._ws_spawn_pairs(ts2)
      and writer_mod._billing_fingerprint(ts2) == writer_mod._billing_fingerprint(ts1))
r, sent, fwd, rec, out = post(ts2, agent_id=TASK_AID)
check("CLI Task subagent: same-fingerprint directive-less turn replays omit claudemd",
      not has_claudemd(fwd) and rec.get("ws_omit", {}).get("omitted") == ["claudemd"], rec.get("ws_omit"))
check("CLI Task subagent: same-fingerprint directive-less turn replays the tool trim",
      [t["name"] for t in fwd["tools"]] == ["Bash", "Read"], [t["name"] for t in fwd["tools"]])
check("CLI Task subagent: replayed omit claudemd leaves no relocate marker in messages[0]",
      "env_relocate" not in rec
      and not any(b.get("cache_control") for b in fwd["messages"][0]["content"]),
      (rec.get("env_relocate"), [b.get("cache_control") for b in fwd["messages"][0]["content"]]))

transforms_mod.WS_OMIT_DEFAULT = ["useremail"]
r, sent, fwd, rec, out = post(spawn(""), agent_id=TM_AID)
check("WS_OMIT_DEFAULT: a teammate turn with no directives has useremail stripped",
      not has_email(fwd) and rec.get("ws_omit", {}).get("omitted") == ["useremail"], rec.get("ws_omit"))
leak = spawn(TM_DIRS, wrapped=False)
post(leak, agent_id=TM_AID)
post(spawn("", session=sid_of(leak)), agent_id=False)
check("the main-line turn recorded the session's main fingerprint",
      writer_mod._SESSION_MAIN_FP.get(sid_of(leak)) == writer_mod._billing_fingerprint(leak))
r, sent, fwd, rec, out = post(compacted(spawn("", session=sid_of(leak))), agent_id=TM_AID)
check("a main-fingerprint turn with a stale agent-id gets no default omit",
      has_email(fwd), rec.get("ws_omit"))
check("a main-fingerprint turn with a stale agent-id gets no sticky replay",
      has_claudemd(fwd) and fwd["tools"] == leak["tools"] and "ws_omit" not in rec,
      (rec.get("ws_omit"), [t["name"] for t in fwd["tools"]]))
transforms_mod.WS_OMIT_DEFAULT = []

print("[system body: directive on the first line of a system block]")
PROSE = SPAWN["system"][2]["text"].lstrip("\n")


def body_spawn(block2):
    o = spawn("")
    o["system"][2]["text"] = block2
    return o


def sys_blocks(fwd):
    return [b["text"] for b in fwd["system"]]


def parsed_eq_stripped(body, rec):
    return len(writer_mod._ws_body_pairs(body)) == (rec.get("ws_strip") or {}).get("stripped", 0)


l1 = body_spawn("[wirescope:omit useremail]\n" + PROSE)
r, sent, fwd, rec, out = post(l1)
check("block-2 line-1 omit useremail: parse count equals ws_strip.stripped",
      parsed_eq_stripped(l1, rec), (writer_mod._ws_body_pairs(l1), rec.get("ws_strip")))
check("block-2 line-1 omit useremail: # userEmail is gone from the forwarded body",
      not has_email(fwd), blocks(fwd)[1][:160])
check("block-2 line-1 omit useremail: ws_omit.omitted == ['useremail']",
      (rec.get("ws_omit") or {}).get("omitted") == ["useremail"], rec.get("ws_omit"))
check("block-2 line-1 omit useremail: the directive line is stripped from the wire",
      "[wirescope:" not in json.dumps(fwd["system"]) and sys_blocks(fwd)[2] == PROSE
      and rec.get("ws_strip") == {"stripped": 1, "blocks": [2]},
      (rec.get("ws_strip"), sys_blocks(fwd)[2][:80]))
check("block-2 line-1 omit useremail: nothing ignored, no warning line",
      "ws_directives_ignored" not in rec and not loud(out), (rec.get("ws_directives_ignored"), out))

named = body_spawn("[wirescope:agent-name body-line1-x]\n" + PROSE)
r, sent, fwd, rec, out = post(named)
SUBS = c.get(f"/_status?session={sid_of(named)}").json()["sessions"][0].get("sub_agents") or []
check("block-2 line-1 agent-name: /_status display_name equals the label",
      [s.get("display_name") for s in SUBS] == ["body-line1-x"], SUBS)
check("block-2 line-1 agent-name: the directive line is stripped from the wire",
      "[wirescope:" not in json.dumps(fwd["system"]), sys_blocks(fwd)[2][:80])

first, rest = PROSE.split("\n", 1)
for tag, block2 in (("newline-led", "\n[wirescope:omit useremail]\n" + PROSE),
                    ("after-prose", first + "\n[wirescope:omit useremail]\n" + rest),
                    ("mid-block", first + "\n[wirescope:omit useremail]\nmore prose\n"),
                    ("upper-case", "[WIRESCOPE:omit useremail]\n" + PROSE)):
    bs = body_spawn(block2)
    r, sent, fwd, rec, out = post(bs)
    check(f"{tag} body directive: parse count equals ws_strip.stripped",
          parsed_eq_stripped(bs, rec), (writer_mod._ws_body_pairs(bs), rec.get("ws_strip")))
    check(f"{tag} body directive still parses and omits",
          not has_email(fwd) and (rec.get("ws_omit") or {}).get("omitted") == ["useremail"],
          rec.get("ws_omit"))
    check(f"{tag} body directive is stripped from the wire",
          "wirescope:" not in json.dumps(fwd["system"]).lower(), rec.get("ws_strip"))

for line in ("[w\u0131rescope:omit useremail]", "[wirescope:\u017ftrip-tools Bash]"):
    check(f"non-ASCII case fold does not parse as a directive: {line!r}",
          writer_mod._ws_directive_pairs(line) == [], writer_mod._ws_directive_pairs(line))
dotless = "[w\u0131rescope:omit useremail]\n" + PROSE
dl = body_spawn(dotless)
r, sent, fwd, rec, out = post(dl)
check("dotless-i body line: not a directive, nothing omitted",
      has_email(fwd) and "ws_omit" not in rec, rec.get("ws_omit"))
check("dotless-i body line: stays on the wire, parse count equals ws_strip.stripped",
      sys_blocks(fwd)[2] == dotless and parsed_eq_stripped(dl, rec), (rec.get("ws_strip"), sys_blocks(fwd)[2][:80]))

inline = "foo [wirescope:omit useremail]\n" + PROSE
r, sent, fwd, rec, out = post(body_spawn(inline))
check("leading text on the same line: not a directive, nothing omitted",
      has_email(fwd) and "ws_omit" not in rec, rec.get("ws_omit"))
check("leading text on the same line: the line stays on the wire",
      sys_blocks(fwd)[2] == inline and "ws_strip" not in rec, rec.get("ws_strip"))

print()
print(f"{len(FAILS)} failure(s)" if FAILS else "all ok")
sys.exit(1 if FAILS else 0)
