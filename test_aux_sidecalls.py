#!/usr/bin/env python3
import http.server
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time

STUB_SEEN = []


def _ev(name, data):
    return f"event: {name}\ndata: {json.dumps(data)}\n\n"


def _sse(text, out_tokens=7):
    return "".join([
        _ev("message_start", {"type": "message_start", "message": {
            "id": "msg_up", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 1000, "output_tokens": 0,
                      "cache_read_input_tokens": 20000, "cache_creation_input_tokens": 0}}}),
        _ev("content_block_start", {"type": "content_block_start", "index": 0,
                                    "content_block": {"type": "text", "text": ""}}),
        _ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                    "delta": {"type": "text_delta", "text": text}}),
        _ev("content_block_stop", {"type": "content_block_stop", "index": 0}),
        _ev("message_delta", {"type": "message_delta",
                              "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                              "usage": {"output_tokens": out_tokens}}),
        _ev("message_stop", {"type": "message_stop"}),
    ]).encode()


TITLE_TEXT = "Upload client retry"


class _Stub(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        STUB_SEEN.append({"path": self.path, "body": raw})
        body = json.loads(raw)
        schema = (((body.get("output_config") or {}).get("format") or {}).get("schema") or {})
        if schema.get("required") == ["title"]:
            blob = _sse(json.dumps({"title": TITLE_TEXT}))
        elif not body.get("output_config", {}).get("format") and "Generate a concise" in json.dumps(body.get("system")):
            blob = _sse("Old style title")
        else:
            blob = _sse("Done.")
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

LOG_DIR = tempfile.mkdtemp(prefix="aux-logs-")
os.environ["LOG_DIR"] = LOG_DIR
os.environ["WARMTH_DB"] = os.path.join(tempfile.mkdtemp(prefix="aux-db-"), "w.sqlite")
os.environ.pop("WIRESCOPE_PASSTHROUGH", None)

import logproxy as lp
from proxylab import billing as billing_mod
from proxylab import core as core_mod
from proxylab import hold as hold_mod
from proxylab import meta as meta_mod
from proxylab import pinger as pinger_mod
from proxylab import report as report_mod
from proxylab import status as status_mod
from proxylab import subs as subs_mod
from proxylab import writer as writer_mod
from starlette.testclient import TestClient

core_mod.UPSTREAM = f"http://127.0.0.1:{PORT}"

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "aux_sidecalls")


def fixture(name):
    with open(os.path.join(FIX, name)) as fh:
        return json.load(fh)


TITLE_NAMING = fixture("title-naming.request.json")
TITLE_LEAD = fixture("title-lead.request.json")
SUMMARY = fixture("agent-summary.request.json")
WEBFETCH = fixture("webfetch-aux.request.json")
HDR = fixture("headers.json")

SID = "00000000-0000-4000-8000-0000000000a1"
META = TITLE_NAMING["metadata"]
OLD_TITLE = {"model": "claude-haiku-4-5", "max_tokens": 512, "metadata": META, "tools": [],
             "system": [{"type": "text", "text": "Generate a concise, sentence-case title (3-7 words) "
                                                 "that captures the main topic of this coding session."}],
             "messages": [{"role": "user", "content": "<session>\nfix the build\n</session>"}]}
TOOLS = [{"name": "Bash", "description": "Bash tool.",
          "input_schema": {"type": "object", "properties": {}}}]


def main_turn(text):
    return {"model": "claude-opus-5-5", "max_tokens": 64000, "metadata": META, "stream": True,
            "system": [{"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}],
            "tools": TOOLS, "messages": [{"role": "user", "content": text}]}


SUB_TURN = {**SUMMARY, "messages": SUMMARY["messages"][:-1] + [
    {"role": "user", "content": SUMMARY["messages"][-1]["content"][:-1]}]}

print("[detect]")
check("both title fixtures send tools [] and a title-only json_schema",
      all(f["tools"] == [] and f["output_config"]["format"]["schema"]["required"] == ["title"]
          for f in (TITLE_NAMING, TITLE_LEAD)))
check("'You are naming a coding session' variant: title (no header)",
      meta_mod._transient_kind(TITLE_NAMING) == "title")
check("'Lead with the most specific thing' variant: title (no header)",
      meta_mod._transient_kind(TITLE_LEAD) == "title")
check("both variants: title with the auxiliary header too",
      meta_mod._transient_kind(TITLE_NAMING, request_class="auxiliary") == "title"
      and meta_mod._transient_kind(TITLE_LEAD, request_class="auxiliary") == "title")
no_schema = {k: v for k, v in TITLE_NAMING.items() if k != "output_config"}
no_schema_lead = {k: v for k, v in TITLE_LEAD.items() if k != "output_config"}
check("both new system prefixes still match without structured output",
      meta_mod._is_title_call(no_schema) and meta_mod._is_title_call(no_schema_lead))
check("old 'Generate a concise, sentence-case title' prefix still matches",
      meta_mod._transient_kind(OLD_TITLE) == "title")
odd_sys = {**TITLE_NAMING, "system": [{"type": "text", "text": "Name this."}]}
check("structure alone (no tools + title-only json_schema) is a title call",
      meta_mod._is_title_call(odd_sys))
check("title schema WITH tools is not a title call",
      not meta_mod._is_title_call({**TITLE_NAMING, "tools": TOOLS}))
other_schema = json.loads(json.dumps(TITLE_NAMING))
other_schema["system"] = odd_sys["system"]
other_schema["output_config"]["format"]["schema"]["required"] = ["title", "summary"]
check("a json_schema requiring more than title is not a title call",
      not meta_mod._is_title_call(other_schema))
check("agent progress-summary call: agent_summary (no header)",
      meta_mod._transient_kind(SUMMARY) == "agent_summary")
check("agent progress-summary call: agent_summary with the auxiliary header",
      meta_mod._transient_kind(SUMMARY, request_class="auxiliary") == "agent_summary")
trailing = {**SUMMARY, "messages": SUMMARY["messages"] + [
    {"role": "system", "content": "SubagentStart hook additional context: ok"}]}
check("agent-summary followed by a trailing system message: agent_summary",
      meta_mod._transient_kind(trailing) == "agent_summary")
hinted = json.loads(json.dumps(SUMMARY))
hinted["messages"][-1]["content"].append({"type": "text", "text": "<hints>\nprefer rg\n</hints>"})
check("agent-summary with a trailing hint text block and no header: agent_summary",
      meta_mod._transient_kind(hinted) == "agent_summary")
check("the same subagent history without the summary block: a turn",
      meta_mod._transient_kind(SUB_TURN, request_class="subagent") is None)
check("unknown-shape request with the auxiliary header: auxiliary",
      meta_mod._transient_kind(WEBFETCH, request_class="auxiliary") == "auxiliary")
check("the same request without the header: not a side-call",
      meta_mod._transient_kind(WEBFETCH) is None)
check("side_reply / workflow headers are not side-calls",
      meta_mod._transient_kind(WEBFETCH, request_class="side_reply") is None
      and meta_mod._transient_kind(WEBFETCH, request_class="workflow") is None)
check("main turn with tools and no header: not a side-call",
      meta_mod._transient_kind(main_turn("hi")) is None)

print("[server]")
c = TestClient(lp.app)
BASE = {"content-type": "application/json", "authorization": "Bearer test"}
ROUTE = "/agent/seat-a/anthropic/v1/messages?beta=true"
TURN_EVENTS = []
subs_mod._match = lambda agent, event: ["stub"]
subs_mod.dispatch = lambda event, agent, sid, rid, data, subs=None: (
    TURN_EVENTS.append(data) if event == "turn.completed" else None)


def post(b, extra=None):
    STUB_SEEN.clear()
    TURN_EVENTS.clear()
    r = c.post(ROUTE, content=json.dumps(b).encode(), headers={**BASE, **(extra or {})})
    writer_mod._WRITE_Q.join()
    return r


def newest_path(suffix):
    files = sorted(writer_mod.Path(LOG_DIR).rglob(f"*{suffix}"), key=lambda p: int(p.name.split("-")[0]))
    return files[-1]


def newest(suffix):
    return json.loads(newest_path(suffix).read_text())


def stashed():
    e = pinger_mod._LAST_REQUEST.get(SID)
    return e and e["obj"]["messages"][-1]["content"]


def turns():
    return billing_mod._SESSION_TOTALS[SID].get("turns", 0)


def session_title():
    return status_mod._status_snapshot(session=SID)["sessions"][0]["summary"]


post(main_turn("first real turn"))
check("main turn with no header: stashed as the replayable request", stashed() == "first real turn")
summ = newest(".request.json")["summary"]
rcpt = newest(".response.json")
check("main turn with no header: summary request_class/agent_type null",
      summ["request_class"] is None and summ["agent_type"] is None and summ["sidecall"] is None, summ)
check("main turn with no header: receipt request_class/agent_type null",
      rcpt["request_class"] is None and rcpt["agent_type"] is None, rcpt.get("request_class"))
check("main turn with no header: turn.completed request_class/agent_type null, turn_end true",
      len(TURN_EVENTS) == 1 and TURN_EVENTS[0]["request_class"] is None
      and TURN_EVENTS[0]["agent_type"] is None and TURN_EVENTS[0]["turn_end"], TURN_EVENTS)
check("main turn counts as a turn", turns() == 1, turns())

hold_mod._HOLD_STATE[SID] = {"until": 1000.0, "armed_at": 0.0, "hours": 1.0, "pings": 3,
                             "failures": 0, "last_ping_ts": None, "last_result": None}

post(TITLE_NAMING, HDR["title"])
summ = newest(".request.json")["summary"]
rcpt = newest(".response.json")
check("naming-variant title call: summary sidecall title, request_class auxiliary",
      summ["sidecall"] == "title" and summ["request_class"] == "auxiliary", summ)
check("naming-variant title call: receipt carries sidecall + request_class",
      rcpt["sidecall"] == "title" and rcpt["request_class"] == "auxiliary", rcpt.get("sidecall"))
check("naming-variant title call: turn.completed request_class auxiliary, title_call, not a turn end",
      TURN_EVENTS and TURN_EVENTS[0]["request_class"] == "auxiliary"
      and TURN_EVENTS[0]["title_call"] and not TURN_EVENTS[0]["turn_end"], TURN_EVENTS)
check("naming-variant title harvested as the session title", session_title() == TITLE_TEXT,
      session_title())
check("naming-variant title call leaves _LAST_REQUEST on the real turn", stashed() == "first real turn",
      stashed())
check("naming-variant title call leaves the hold anchor untouched",
      hold_mod._HOLD_STATE[SID]["until"] == 1000.0 and hold_mod._HOLD_STATE[SID]["pings"] == 3)
check("naming-variant title call is not a turn", turns() == 1, turns())

writer_mod._enqueue_meta(SID, title="placeholder")
writer_mod._WRITE_Q.join()
post(TITLE_LEAD)
check("lead-variant title call (no header) harvested as the session title",
      session_title() == TITLE_TEXT, session_title())
check("lead-variant title call leaves _LAST_REQUEST and the hold anchor untouched",
      stashed() == "first real turn" and hold_mod._HOLD_STATE[SID]["until"] == 1000.0)
check("lead-variant title call is not a turn", turns() == 1, turns())

post(OLD_TITLE)
check("old-prefix title call is harvested", session_title() == "Old style title", session_title())
check("old-prefix title call leaves _LAST_REQUEST untouched", stashed() == "first real turn")

post(main_turn("second real turn"))
check("a following real turn replaces _LAST_REQUEST", stashed() == "second real turn", stashed())
check("a following real turn re-anchors the hold", hold_mod._HOLD_STATE[SID]["until"] > 1000.0
      and hold_mod._HOLD_STATE[SID]["pings"] == 0)
check("a following real turn counts", turns() == 2, turns())

print("[auxiliary]")
post(WEBFETCH, HDR["webfetch"])
summ = newest(".request.json")["summary"]
check("unknown-shape auxiliary request: sidecall auxiliary", summ["sidecall"] == "auxiliary", summ)
check("unknown-shape auxiliary request: not stashed, no hold re-anchor, not a turn",
      stashed() == "second real turn" and turns() == 2)
check("unknown-shape auxiliary request: priced under sidecalls.auxiliary",
      (billing_mod._SESSION_TOTALS[SID].get("sidecalls") or {}).get("auxiliary", {}).get("requests") == 1)
post(WEBFETCH)
check("the same request without the header behaves as before (stashed as the main line)",
      stashed() == WEBFETCH["messages"][-1]["content"])

print("[subagent]")
AID = HDR["subagent"]["x-claude-code-agent-id"]
post(SUB_TURN, HDR["subagent"])
summ = newest(".request.json")["summary"]
check("subagent turn: summary carries request_class + agent_type",
      summ["request_class"] == "subagent" and summ["agent_type"] == "general-purpose", summ)
sub = meta_mod._SUBAGENTS[SID][AID]
check("subagent turn: one request on its instance, agent_type recorded",
      sub["requests"] == 1 and sub["agent_type"] == "general-purpose", sub)
body_before = meta_mod._subagent_request(SID, AID)["obj"]
usd_before = billing_mod._SESSION_TOTALS[SID]["by_line"][AID]["est_usd"]
reqs_before = billing_mod._SESSION_TOTALS[SID]["by_line"][AID]["requests"]
turns_before = turns()
meta_mod._SUBAGENTS[SID][AID]["last_seen"] = time.time() - 1000

post(SUMMARY, HDR["agent_summary"])
summ = newest(".request.json")["summary"]
check("agent-summary call: summary sidecall agent_summary, role still the subagent's",
      summ["sidecall"] == "agent_summary" and summ["role"] == "general-purpose"
      and summ["agent_id"] == AID, summ)
check("agent-summary call: not the instance's request body",
      meta_mod._subagent_request(SID, AID)["obj"] is body_before)
check("agent-summary call: /_context sub roster still shows the turn body",
      [s["obj"] for s in meta_mod._subagent_request_objs(SID) if s["key"] == AID][0] is body_before)
check("agent-summary call: not counted in the instance's request count",
      meta_mod._SUBAGENTS[SID][AID]["requests"] == 1, meta_mod._SUBAGENTS[SID][AID]["requests"])
check("agent-summary call: not a turn", turns() == turns_before)
line = billing_mod._SESSION_TOTALS[SID]["by_line"][AID]
check("agent-summary call: billed to its subagent instance",
      line["requests"] == reqs_before + 1 and line["est_usd"] > usd_before, line)
check("agent-summary call: priced apart under sidecalls.agent_summary",
      billing_mod._SESSION_TOTALS[SID]["sidecalls"]["agent_summary"]["requests"] == 1)
st = c.get(f"/_status?session={SID}").json()
row = [s for s in st["sessions"][0]["sub_agents"] if s["key"] == AID][0]
check("/_status sub_agents[]: agent_type + est_usd including the summary call",
      row["agent_type"] == "general-purpose" and row["est_usd"] == round(line["est_usd"], 6), row)
check("agent-summary call: advances its instance's last_active_s",
      row["last_active_s"] is not None and row["last_active_s"] < 500, row.get("last_active_s"))
rep_row = [a for a in c.get(f"/_report?session={SID}").json()["scope"]["agents"]
           if a["agent_id"] == AID][0]
split_row = [ln for ln in report_mod.line_split(report_mod._bust_scan(SID))["lines"]
             if ln["key"] == AID][0]
check("request count agrees across sub_agents[], line_split and scope.agents[]",
      row["requests"] == split_row["requests"] == rep_row["requests"] == 1,
      (row["requests"], split_row["requests"], rep_row["requests"]))
check("line_split and scope.agents[] cost includes the summary call",
      abs(split_row["est_usd"] - line["est_usd"]) < 1e-6
      and abs(rep_row["est_usd"] - line["est_usd"]) < 1e-6 and line["est_usd"] > usd_before,
      (split_row["est_usd"], rep_row["est_usd"], line["est_usd"]))
split = report_mod.line_split(report_mod._bust_scan(SID))
check("line_split total requests equal the sum of its rows",
      split["requests"] == sum(ln["requests"] for ln in split["lines"])
      + split["classifier"]["requests"] + split["keepwarm"]["requests"], split)
check("_capture_scan: the agent-summary call is not a tool-evaluable turn for its subagent",
      status_mod._capture_scan(SID)[0][AID]["evaluable_turns"] == 1,
      status_mod._capture_scan(SID)[0].get(AID))
pairs = report_mod._bust_scan(SID)
sp = [p for p in pairs if (p["summary"] or {}).get("sidecall") == "agent_summary"]
check("agent-summary call: kept out of the bust lineage",
      len(sp) == 1 and not report_mod._is_seat_request(sp[0]))
rep = c.get(f"/_report?session={SID}").json()
dw = [f for f in rep["findings"] if f["id"] == f"deadweight_tools:{AID}"]
d_pairs = list(report_mod._iter_pairs(SID))
d_rates, _ = report_mod._line_rates(report_mod._line_rate_index(d_pairs), AID)
check("deadweight_tools on a sub line: reclaim multiplies by the 2 requests that carried the roster",
      len(dw) == 1 and dw[0]["requests"] == 2
      and dw[0]["reclaimable_tokens"] == 2 * dw[0]["reclaimable_tokens_per_request"] > 0
      and dw[0]["reclaimable_usd"] == report_mod._reclaimable_carriage_usd(
          dw[0]["reclaimable_tokens_per_request"], 2, d_rates,
          write_key=report_mod._line_write_key(d_pairs, AID)), dw)
check("deadweight_tools on a sub line: utilization still counts 1 evaluable turn",
      len(dw) == 1 and dw[0]["evidence"]["evaluable_requests"] == 1, dw and dw[0]["evidence"])
check("_capture_scan: the agent-summary call carried the tools roster",
      status_mod._capture_scan(SID)[0][AID]["carried_requests"] == 2,
      status_mod._capture_scan(SID)[0].get(AID))
check("/_report: REPORT_VERSION moved past 4 for the request-count and reclaim changes",
      rep["report_version"] == 5, rep["report_version"])
ent, _, _ = lp.views._load_last_request_disk(SID, subkey=AID)
check("cold sub view picks the turn, not the agent-summary call",
      ent and ent["obj"]["messages"][-1] == SUB_TURN["messages"][-1])

post({**SUB_TURN, "messages": SUB_TURN["messages"] + [
    {"role": "assistant", "content": "done"}, {"role": "user", "content": "next"}]},
    {"x-claude-code-agent-id": AID})
summ = newest(".request.json")["summary"]
check("subagent turn with no class/type headers: behaves as before",
      summ["sidecall"] is None and summ["request_class"] is None and summ["agent_type"] is None
      and meta_mod._SUBAGENTS[SID][AID]["requests"] == 2
      and meta_mod._subagent_request(SID, AID)["obj"]["messages"][-1]["content"] == "next", summ)
check("agent_type is sticky once seen", meta_mod._SUBAGENTS[SID][AID]["agent_type"] == "general-purpose")

print("[main-line agent_summary]")
FORK_SYS = [{"type": "text", "text": "x-anthropic-billing-header: cc_version=9.9.9.fff; cc_entrypoint=cli;"},
            {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."}]
FORK_TOOLS = TOOLS + [{"name": "Read", "description": "Read tool.",
                       "input_schema": {"type": "object", "properties": {}}}]
fork_turn = {**main_turn("fork parent"), "system": FORK_SYS, "tools": FORK_TOOLS}
post(fork_turn)
fork_turn_path = newest_path(".request.json")
fork_summary = {**fork_turn, "system": [
    {"type": "text", "text": FORK_SYS[0]["text"] + " cc_is_subagent=true;"}, FORK_SYS[1]],
    "messages": fork_turn["messages"] + [
        {"role": "assistant", "content": "working"},
        {"role": "user", "content": [SUMMARY["messages"][-1]["content"][-1]]}]}
post(fork_summary, HDR["agent_summary"])
fs_path = newest_path(".request.json")
fs_summ = json.loads(fs_path.read_text())["summary"]
check("fork-path agent-summary call: classified parent, sidecall agent_summary",
      fs_summ["role"] == "parent" and fs_summ["sidecall"] == "agent_summary", fs_summ)
series = report_mod.bust_series(SID, detail=True)
stems = {t["stem"] for t in series["transitions"]} | {t["from_stem"] for t in series["transitions"]}
check("fork-path agent-summary call: excluded from bust_series",
      fs_path.name[:-len(".request.json")] not in stems
      and fork_turn_path.name[:-len(".request.json")] in stems, sorted(stems))
check("/_session&turn= navigator: a main-line agent_summary with tools and history is not a real call",
      fs_summ["n_tools"] > 1 and fs_summ["n_messages"] > 1 and not lp.views._is_real_call(fs_summ),
      fs_summ)
check("/_session&turn= navigator: the call ordinals skip the main-line agent_summary",
      str(fs_path) not in {str(k["path"]) for k in lp.views._call_ordinals(SID)["calls"]})

print("[main-line request counts]")
main_caps = []
for rf in writer_mod.Path(LOG_DIR).rglob("*.request.json"):
    s_ = json.loads(rf.read_text())["summary"]
    if s_["role"] in ("parent", "unknown", None):
        main_caps.append((s_, json.loads(rf.with_name(rf.name.replace(".request.json", ".response.json"))
                                         .read_text())["billing"].get("est_usd") or 0))
real_main = [s_ for s_, _ in main_caps if not s_["sidecall"]]
side_main = [s_["sidecall"] for s_, _ in main_caps if s_["sidecall"]]
check("main line fixture: 4 real calls and 5 side-calls (3 titles, 1 auxiliary, 1 agent_summary)",
      len(real_main) == 4 and sorted(side_main) == ["agent_summary", "auxiliary", "title", "title", "title"],
      (len(real_main), sorted(side_main)))
split = report_mod.line_split(report_mod._bust_scan(SID))
m_split = [ln for ln in split["lines"] if ln["key"] == "main"][0]
m_scope = [a for a in c.get(f"/_report?session={SID}").json()["scope"]["agents"] if a["line"] == "main"][0]
check("line_split main: requests leave out its side-calls, sidecalls counts them",
      m_split["requests"] == 4 and m_split["sidecalls"] == 5, m_split)
check("scope.agents[] main: requests leave out its side-calls, sidecalls counts them",
      m_scope["requests"] == 4 and m_scope["sidecalls"] == 5, m_scope)
main_usd = sum(u for _, u in main_caps)
check("main line cost still includes its side-calls",
      main_usd > 0 and abs(m_split["est_usd"] - main_usd) < 1e-6 and abs(m_scope["est_usd"] - main_usd) < 1e-6,
      (m_split["est_usd"], m_scope["est_usd"], main_usd))
s_split = [ln for ln in split["lines"] if ln["key"] == AID][0]
s_scope = [a for a in c.get(f"/_report?session={SID}").json()["scope"]["agents"] if a["agent_id"] == AID][0]
check("sub line: sidecalls counts its agent-summary call on both surfaces",
      s_split["sidecalls"] == 1 and s_scope["sidecalls"] == 1, (s_split, s_scope))
check("line_split total requests still equal the sum of its rows",
      split["requests"] == sum(ln["requests"] for ln in split["lines"])
      + split["classifier"]["requests"] + split["keepwarm"]["requests"], split)
panel = lp.views._session_lines_html(SID, split, [])
tot_req = re.search(r'<tr class="total">.*?<td><b>(\d+)</b></td>', panel)
row_reqs = [int(n) for n in re.findall(r'<tr class="[^"]*"><td>.*?</td><td class="dim">.*?</td><td>.*?</td><td>(\d+)</td>', panel)]
check("/_session lines panel: the total row adds up to its rows",
      tot_req is not None and int(tot_req.group(1)) == sum(row_reqs) == split["requests"], (tot_req and tot_req.group(1), row_reqs))

print("[skills tally]")
SK_SID = "00000000-0000-4000-8000-0000000000b2"
SK_DIR = os.path.join(LOG_DIR, SK_SID)
os.makedirs(SK_DIR)
SKILLS_TEXT = ("The following skills are available for use with the Skill tool:\n\n"
               "- deadskill: " + "s" * 4000 + "\n")
SK_BODY = {"model": "claude-opus-5-5", "tools": TOOLS,
           "system": [{"type": "text", "text": "You are Claude Code."}, {"type": "text", "text": SKILLS_TEXT}],
           "messages": [{"role": "user", "content": "go"}]}


def sk_capture(seq, sidecall):
    stem = f"{seq}-{SK_SID}-sk"
    with open(os.path.join(SK_DIR, stem + ".request.json"), "w") as fh:
        json.dump({"seq": seq, "ts": f"2026-10-08T00:00:0{seq}", "body": SK_BODY,
                   "summary": {"role": "general-purpose", "agent_id": "askills", "n_tools": 1,
                               "n_messages": 1, "sidecall": sidecall, "model": "claude-opus-5-5"}}, fh)
    with open(os.path.join(SK_DIR, stem + ".response.json"), "w") as fh:
        json.dump({"status_code": 200, "role": "general-purpose", "model": "claude-opus-5-5",
                   "billing": {"model": "claude-opus-5-5", "billable": True, "est_usd": 0.01,
                               "tokens": {"input_tokens": 100, "cache_read_input_tokens": 20000}},
                   "meta": {"tool_uses": []}}, fh)


sk_capture(1, None)
sk_capture(2, "agent_summary")
sk_tally = status_mod._capture_scan(SK_SID)[1]["askills"]
check("_capture_scan skills: an agent-summary call is not a skill-evaluable turn",
      sk_tally["evaluable_turns"] == 1, sk_tally)
check("_capture_scan skills: the agent-summary call still carried the skills list",
      sk_tally["carried_requests"] == 2, sk_tally)
sk_rep = report_mod.session_report(SK_SID)
sk_dw = [f for f in sk_rep["findings"] if f["id"] == "deadweight_skills:askills"]
check("deadweight_skills: reclaim multiplies by both requests that carried the list",
      len(sk_dw) == 1 and sk_dw[0]["requests"] == 2
      and sk_dw[0]["reclaimable_tokens"] == 2 * sk_dw[0]["reclaimable_tokens_per_request"] > 0
      and sk_dw[0]["evidence"]["evaluable_requests"] == 1, sk_dw)

print()
print(f"{len(FAILS)} failure(s)" if FAILS else "all ok")
sys.exit(1 if FAILS else 0)
