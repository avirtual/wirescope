#!/usr/bin/env python3
"""/_costs ledger: live rows, line vocabulary, resumable backfill, grouping, range, 400s."""
import asyncio
import html as html_mod
import itertools
import re
import threading
import json
import os
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

os.environ["LOG_DIR"] = tempfile.mkdtemp(prefix="costs-logs-")
os.environ["WARMTH_DB"] = os.path.join(tempfile.mkdtemp(prefix="costs-db-"), "w.sqlite")
os.environ["WARMTH_LEDGER"] = "0"
os.environ["SUBSCRIBERS"] = "0"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import logproxy as lp                                     # noqa: E402
from proxylab import billing as billing_mod               # noqa: E402
from proxylab import core as core_mod                     # noqa: E402
from proxylab import costs as costs_mod                   # noqa: E402
from proxylab import meta as meta_mod                     # noqa: E402
from proxylab import receipts as receipts_mod             # noqa: E402
from proxylab import store as store_mod                   # noqa: E402
from proxylab import views as views_mod                   # noqa: E402
from proxylab import writer as writer_mod                 # noqa: E402
from starlette.testclient import TestClient               # noqa: E402

PASS = FAIL = 0


def ck(name, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1
        print("  ok   " + name)
    else:
        FAIL += 1
        print(f"  FAIL {name}: got {got!r}, want {want!r}")


def rows(where, args=()):
    con = store_mod.db()
    with store_mod.LOCK:
        cur = con.execute("SELECT * FROM cost_rollup WHERE owner=? AND " + where,
                          (store_mod.OWNER, *args))
        names = [d[0] for d in cur.description]
        return [dict(zip(names, r)) for r in cur.fetchall()]


def summed(rs):
    return {c: (round(sum(r[c] for r in rs), 6) if c == "est_usd" else sum(r[c] for r in rs))
            for c in costs_mod.COUNTERS}


def _ev(name, data):
    return f"event: {name}\ndata: {json.dumps(data)}\n\n"


def anth_sse(stop, model="claude-opus-5-5"):
    return "".join([
        _ev("message_start", {"type": "message_start", "message": {
            "id": "msg_x", "type": "message", "role": "assistant", "model": model,
            "content": [], "stop_reason": None,
            "usage": {"input_tokens": 1000, "output_tokens": 0,
                      "cache_read_input_tokens": 20000,
                      "cache_creation_input_tokens": 3000,
                      "cache_creation": {"ephemeral_5m_input_tokens": 1000,
                                         "ephemeral_1h_input_tokens": 2000}}}}),
        _ev("content_block_start", {"type": "content_block_start", "index": 0,
                                    "content_block": {"type": "text", "text": ""}}),
        _ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                    "delta": {"type": "text_delta", "text": "Done."}}),
        _ev("content_block_stop", {"type": "content_block_stop", "index": 0}),
        _ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop},
                              "usage": {"output_tokens": 70}}),
        _ev("message_stop", {"type": "message_stop"}),
    ]).encode()


def oai_sse(text="All set.", status="completed"):
    frames = [{"type": "response.output_text.delta", "delta": text},
              {"type": "response.completed", "response": {
                  "status": status, "model": "muse-spark-1.3", "id": "resp_1",
                  "usage": {"input_tokens": 1000,
                            "input_tokens_details": {"cached_tokens": 600},
                            "output_tokens": 50,
                            "output_tokens_details": {"reasoning_tokens": 10}}}}]
    return "".join(f"data: {json.dumps(f)}\n\n" for f in frames).encode()


SEQ = itertools.count(1)
ck("importing the proxy pins no cutoff (only a serving lifespan does)",
   costs_mod.backfill_status(), {"state": "absent"})
CUTOFF = costs_mod._cutoff()


def anth(agent, sid, *, role="parent", stop="end_turn", sidecall=None,
         keepwarm=False, is_messages=True, agent_type=None):
    n = next(SEQ)
    out_dir = core_mod._session_dir(sid)
    stem = f"{n:03d}-{agent}-{role}-opus-000000"
    blob = anth_sse(stop) if is_messages else json.dumps({"input_tokens": 4321}).encode()
    receipts_mod.anthropic(
        blob, n=n, ts="000000", agent=agent, role=role, model="claude-opus-5-5",
        session_id=sid, session_key=sid, obj={"model": "claude-opus-5-5", "messages": []},
        title_call=(sidecall == "title"), side_call=(sidecall is not None),
        sidecall=sidecall, is_messages=is_messages, routed=False, out_dir=out_dir,
        stem=stem, status_code=200, resp_headers={}, keepwarm=keepwarm,
        agent_type=agent_type)
    writer_mod._WRITE_Q.join()
    return json.loads((out_dir / f"{stem}.response.json").read_text())


def oai(agent, sid, *, provider="meta", sidecall=None, text="All set."):
    n = next(SEQ)
    out_dir = core_mod._session_dir(sid)
    stem = f"{n:03d}-{agent}-codex-000000"
    receipts_mod.openai(
        oai_sse(text), n=n, ts="000000", agent=agent, model="muse-spark-1.3",
        session_id=sid, session_key=sid, out_dir=out_dir, stem=stem,
        status_code=200, resp_headers={}, provider=provider, sidecall=sidecall)
    writer_mod._WRITE_Q.join()
    return json.loads((out_dir / f"{stem}.response.json").read_text())


print("[0] receipts hand stop_reason to the turn_end pop")
from proxylab import hints as hints_mod                   # noqa: E402
hints_mod.set_hints({"hints": [{"id": "te", "text": "T", "ttl_s": 60, "once": True,
                                "pop_at": "turn_end"}]}, session="pop-sess")
_pop_n = next(SEQ)
hints_mod.inject({"messages": [{"role": "user", "content": "go"}], "tools": [{}]},
                 session_id="pop-sess", req_id=_pop_n)
_SEQ_SAVED, SEQ = SEQ, iter([_pop_n])
rec = anth("pop-a", "pop-sess", stop="tool_use")
SEQ = _SEQ_SAVED
ck("receipt: a 200 + tool_use keeps the latched hint",
   (rec.get("tail_hint_pops") or {}).get("kept_tool_use"), ["te"])
_pop_n = next(SEQ)
hints_mod.inject({"messages": [{"role": "user", "content": "go"},
                               {"role": "assistant", "content": [{"type": "tool_use"}]},
                               {"role": "user", "content": [{"type": "tool_result"}]}],
                  "tools": [{}]}, session_id="pop-sess", req_id=_pop_n)
_SEQ_SAVED, SEQ = SEQ, iter([_pop_n])
rec = anth("pop-a", "pop-sess", stop="end_turn")
SEQ = _SEQ_SAVED
ck("receipt: a 200 + end_turn pops it", (rec.get("tail_hint_pops") or {}).get("popped"),
   ["te"])
ck("receipt: the popped hint is gone", hints_mod._SESSION_HINTS.get("pop-sess"), None)

print("[1] live rows")
rec = anth("live-a", "live-sess-a")
ra = rows("agent=?", ("live-a",))
ck("one anthropic receipt -> one row", len(ra), 1)
bt = rec["billing"]["tokens"]
ck("anthropic row: provider/line/model/session",
   (ra[0]["provider"], ra[0]["line"], ra[0]["model"], ra[0]["session_id"]),
   ("anthropic", "main", "claude-opus-5-5", "live-sess-a"))
ck("anthropic row: tokens are the bill's (write = 5m + 1h)",
   (ra[0]["input_tokens"], ra[0]["output_tokens"], ra[0]["cache_read_tokens"],
    ra[0]["cache_write_tokens"]),
   (bt["input_tokens"], bt["output_tokens"], bt["cache_read_input_tokens"],
    bt["cache_write_5m_tokens"] + bt["cache_write_1h_tokens"]))
ck("anthropic row: est_usd is the stored bill value, turn counted",
   (ra[0]["est_usd"], ra[0]["turns"], ra[0]["requests"], ra[0]["billed_requests"]),
   (rec["billing"]["est_usd"], 1, 1, 1))
ck("est_usd is nonzero (fixture is priced)", rec["billing"]["est_usd"] > 0, True)

mrec = oai("live-m", "live-sess-m")
rm = rows("agent=?", ("live-m",))
ck("one meta receipt -> one row", len(rm), 1)
ck("meta row: provider/line/model",
   (rm[0]["provider"], rm[0]["line"], rm[0]["model"]), ("meta", "main", "muse-spark-1.3"))
ck("meta row: uncached input split from cached, est_usd stored, a turn",
   (rm[0]["input_tokens"], rm[0]["cache_read_tokens"], rm[0]["output_tokens"],
    rm[0]["est_usd"], rm[0]["turns"]),
   (400, 600, 50, mrec["billing"]["est_usd"], 1))

SID = "live-sess-mix"
recs = [anth("live-mix", SID),
        anth("live-mix", SID, stop="tool_use"),
        anth("live-mix", SID, role="general-purpose", agent_type="general-purpose"),
        anth("live-mix", SID, sidecall="title"),
        anth("live-mix", SID, keepwarm=True),
        anth("live-mix", SID, is_messages=False),
        anth("live-mix", SID, stop="max_tokens")]
mix = rows("session_id=?", (SID,))
ref = billing_mod._new_totals()
for r in recs:
    billing_mod._bump(ref, r["billing"], {
        "is_turn": costs_mod._receipt_is_turn(r)})
sess = billing_mod._SESSION_TOTALS[SID]
ck("ledger counters == billing._bump over the same bills",
   summed(mix), {c: ref[c] for c in costs_mod.COUNTERS})
ck("ledger counters == the session totals the receipt path kept",
   summed(mix), {c: sess[c] for c in costs_mod.COUNTERS})
ck("turns: end_turn + max_tokens only", summed(mix)["turns"], 2)
ck("count_tokens counts as a request only",
   (summed(mix)["requests"], summed(mix)["billed_requests"]), (7, 6))

print("[2] line vocabulary")
by_line = {}
for r in mix:
    by_line[r["line"]] = by_line.get(r["line"], 0) + r["requests"]
ck("parent -> main, subagent role -> subagent, sidecall -> sidecall:<kind>, keepwarm",
   by_line, {"main": 4, "subagent": 1, "sidecall:title": 1, "keepwarm": 1})
ck("subagent row keeps its agent_type",
   [r["agent_type"] for r in mix if r["line"] == "subagent"], ["general-purpose"])
ck("unknown role -> main",
   costs_mod._line({"role": "unknown"}), "main")
ck("keepwarm beats sidecall", costs_mod._line({"keepwarm": True, "sidecall": "probe"}),
   "keepwarm")
ck("sidecall beats a subagent role",
   costs_mod._line({"role": "Plan", "sidecall": "classifier"}), "sidecall:classifier")
oai("live-mo", "live-sess-mo", sidecall="goal-reminder")
ck("meta observer side-call -> sidecall:<kind>, never a turn",
   [(r["line"], r["turns"]) for r in rows("agent=?", ("live-mo",))],
   [("sidecall:goal-reminder", 0)])

print("[3] backfill")
cutoff = CUTOFF
OLD = cutoff - 2 * 86400
LOG = core_mod.LOG_DIR


def bill(usd, model="claude-opus-5-5", endpoint="messages"):
    return {"endpoint": endpoint, "billable": True, "model": model,
            "tokens": {"input_tokens": 10, "output_tokens": 20,
                       "cache_read_input_tokens": 300, "cache_write_5m_tokens": None,
                       "cache_write_1h_tokens": None, "cache_write_flat_tokens": 40},
            "est_usd": usd, "unpriced": False}


def fixture(sid, name, rec, mtime=OLD, raw=None):
    d = LOG / sid
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{name}.response.json"
    p.write_text(raw if raw is not None else json.dumps(rec))
    os.utime(p, (mtime, mtime))
    return p


fixture("bf-s1", "001", {"agent": "bf-agent", "role": "parent", "session_id": "bf-s1",
                         "endpoint": "messages", "billing": bill(0.5),
                         "meta": {"stop_reason": "end_turn"}})
fixture("bf-s1", "002", {"agent": "bf-agent", "role": "parent", "session_id": "bf-s1",
                         "endpoint": "messages", "billing": bill(0.25),
                         "meta": {"stop_reason": "tool_use"}})
fixture("bf-s1", "003", {"agent": "bf-agent", "role": "parent", "session_id": "bf-s1",
                         "endpoint": "messages", "billing": bill(0.125),
                         "sidecall": "title", "meta": {"stop_reason": "end_turn"}})
fixture("bf-s1", "004", {"agent": "bf-agent", "role": "parent", "session_id": "bf-s1",
                         "billing": bill(64.0)}, mtime=cutoff + 10)
fixture("bf-s1", "005", None, raw="{not json")
fixture("bf-s2", "001", {"role": "general-purpose", "session_id": "bf-s2",
                         "billing": bill(1.0)})
meta_mod._upsert_session_meta("bf-s2", agent="bf-fallback")
fixture("bf-s3", "001", {"agent": "bf-codex", "provider": "openai", "session_id": "bf-s3",
                         "endpoint": "responses", "billing": bill(2.0, "gpt-5", "responses"),
                         "meta": {"status": "completed", "text": "ok"}})
fixture("bf-s3", "002", {"agent": "bf-codex", "provider": "openai", "endpoint": "models",
                         "stub": True, "body": {}})
fixture("_no-session", "001", {"agent": "bf-nosess", "endpoint": "count_tokens",
                                "billing": {"endpoint": "count_tokens", "est_usd": 0.0}})
fixture("_canary", "001", {"agent": "bf-canary", "billing": bill(128.0)})
(LOG / "stray.response.json").write_text("{}")
live_before = summed(rows("agent LIKE 'live-%'"))


class Crash(Exception):
    pass


def crash_after_first(_s):
    raise Crash()


ck("a crash mid-backfill stops the run (not fatal)",
   costs_mod.backfill(sleep_fn=crash_after_first), None)
st = costs_mod.backfill_status()
ck("...after committing exactly one dir, state still running",
   (st["dirs_done"], st["state"]), (1, "running"))
done = costs_mod.backfill(sleep_fn=lambda s: None)
ck("resume completes", done["state"], "done")
bf = rows("agent LIKE 'bf-%'")
per_agent = {}
for r in bf:
    a = per_agent.setdefault(r["agent"], [0, 0, 0.0])
    a[0] += r["requests"]
    a[1] += r["turns"]
    a[2] += r["est_usd"]
ck("each pre-cutoff receipt counted once; the >= cutoff one skipped; _canary skipped",
   per_agent, {"bf-agent": [3, 1, 0.875], "bf-fallback": [1, 0, 1.0],
               "bf-codex": [1, 1, 2.0], "bf-nosess": [1, 0, 0.0]})
ck("agent falls back to session_meta.agent, role -> subagent",
   [(r["line"], r["session_id"]) for r in bf if r["agent"] == "bf-fallback"],
   [("subagent", "bf-s2")])
ck("absent provider -> anthropic; flat cache write counted",
   ({r["provider"] for r in bf if r["agent"] == "bf-agent"},
    sum(r["cache_write_tokens"] for r in bf if r["agent"] == "bf-agent")),
   ({"anthropic"}, 120))
ck("sidecall receipt -> sidecall line, no turn",
   [(r["line"], r["turns"]) for r in bf if r["agent"] == "bf-agent" and r["line"] != "main"],
   [("sidecall:title", 0)])
ck("hour bucket = receipt mtime", {r["hour"] for r in bf}, {int(OLD // 3600)})
ck("live receipts (mtime >= cutoff) not re-counted by the backfill",
   summed(rows("agent LIKE 'live-%'")), live_before)
ck("corrupt receipt counted bad; the >= cutoff live + fixture receipts skipped",
   (done["files_bad"], done["files_skipped"] >= 1 + len(recs)), (1, True))
ck("files_done == files_total", done["files_done"], done["files_total"])
con = store_mod.db()
with store_mod.LOCK:
    con.execute("UPDATE cost_backfill SET state='running' WHERE owner=?", (store_mod.OWNER,))
    con.commit()
again = costs_mod.backfill(sleep_fn=lambda s: None)
ck("simulated restart: done-set persisted, nothing added",
   (summed(rows("agent LIKE 'bf-%'")), again["dirs_done"]), (summed(bf), done["dirs_done"]))
ck("cutoff persisted once, never moved", again["cutoff"], cutoff)
ck("turn rule follows billing.endpoint: a responses bill without provider is a codex turn",
   costs_mod._receipt_is_turn({"billing": {"endpoint": "responses"},
                               "meta": {"status": "completed", "text": "done"}}), True)
ck("turn rule follows billing.endpoint: a messages bill under provider openai is anthropic's",
   costs_mod._receipt_is_turn({"provider": "openai", "role": "parent",
                               "billing": {"endpoint": "messages"},
                               "meta": {"stop_reason": "end_turn"}}), True)
ck("turn rule: anthropic refusal ends a turn",
   costs_mod._receipt_is_turn({"role": "parent", "billing": {"endpoint": "messages"},
                               "meta": {"stop_reason": "refusal"}}), True)
ck("turn rule: keep-warm / count_tokens / subagent never",
   [costs_mod._receipt_is_turn(r) for r in (
       {"role": "parent", "keepwarm": True, "billing": {"endpoint": "messages"},
        "meta": {"stop_reason": "end_turn"}},
       {"role": "parent", "billing": {"endpoint": "count_tokens"}, "meta": {}},
       {"role": "Plan", "billing": {"endpoint": "messages"},
        "meta": {"stop_reason": "end_turn"}})], [False, False, False])

print("[4] grouping")
T = 1_600_000_000 // 3600 * 3600


def put(agent, usd, sid, role="parent", at=T, model="m-1"):
    r = costs_mod.live_row(agent=agent, session_id=sid, provider="anthropic",
                           bill={"endpoint": "messages", "model": model,
                                 "tokens": {"input_tokens": 1}, "est_usd": usd},
                           stop={"is_turn": role == "parent"}, role=role)
    r["at"] = at
    costs_mod._add_rows([r])


HAND1 = "clodex-clodex.t1920.hand-6a34f53a"
HAND2 = "clodex-clodex.t1914.hand-11111111"
REVIEW = "clodex-clodex.t1919.review-r2-fedc2951"
LEAD = "clodex-wirescope-ade00bfe"
put(HAND1, 1.0, "g-s1")
put(HAND1, 0.5, "g-s1", role="general-purpose")
put(HAND2, 0.25, "g-s2")
put(REVIEW, 2.0, "g-s3")
put(LEAD, 4.0, "g-s4")
put("brief-aave", 8.0, "g-s5")
put("decomment", 0.125, "g-s6")
CLODEX = r"^clodex-(?P<team>[^.]+?)(?:\.t\d+\.(?P<role>[a-z]+).*|-[0-9a-f]{8})?$"
W = {"since": str(T - 3600), "until": str(T + 7200)}
res = costs_mod.query({**W, "group": CLODEX, "split": "line"})
ck("named groups -> key columns", res["group"]["columns"], ["team", "role"])
g = {x["label"]: x for x in res["groups"]}
ck("groups sorted by est_usd desc",
   [x["label"] for x in res["groups"]],
   ["(unmatched)", "wirescope / —", "clodex / review", "clodex / hand"])
ck("non-participating group -> null", g["wirescope / —"]["key"],
   {"team": "wirescope", "role": None})
ck("non-match -> (unmatched)",
   (g["(unmatched)"]["key"]["team"], g["(unmatched)"]["est_usd"],
    sorted(a["agent"] for a in g["(unmatched)"]["top_agents"])),
   ("(unmatched)", 8.125, ["brief-aave", "decomment"]))
hand = g["clodex / hand"]
ck("a category sums its agents",
   (hand["est_usd"], hand["agents"], hand["sessions"], hand["requests"]), (1.75, 2, 2, 3))
ck("top_agents by est_usd", [(a["agent"], a["est_usd"]) for a in hand["top_agents"]],
   [(HAND1, 1.5), (HAND2, 0.25)])
ck("split=line sums equal the group's est_usd",
   (hand["split"], round(sum(hand["split"].values()), 6)),
   ({"main": 1.25, "subagent": 0.5}, hand["est_usd"]))
ck("pct of total", (res["totals"]["est_usd"], g["wirescope / —"]["pct"]), (15.875, 25.2))
res = costs_mod.query({**W, "match": "^clodex-", "group": CLODEX})
ck("match filters totals and groups",
   (res["totals"]["est_usd"], res["totals"]["agents"], res["totals"]["sessions"],
    "(unmatched)" in [x["label"] for x in res["groups"]]), (7.75, 4, 4, False))
res = costs_mod.query({**W, "group": "@line"})
ck("@line dimension", {x["label"]: x["est_usd"] for x in res["groups"]},
   {"main": 15.375, "subagent": 0.5})
res = costs_mod.query({**W, "group": r"^(\w+)-(\w+)"})
ck("unnamed groups -> g1..gN", (res["group"]["columns"], res["groups"][0]["key"]),
   (["g1", "g2"], {"g1": "brief", "g2": "aave"}))
res = costs_mod.query({**W, "group": r"^[a-z]+"})
ck("no groups -> key is the whole match",
   {x["label"]: x["est_usd"] for x in res["groups"]},
   {"brief": 8.0, "clodex": 7.75, "decomment": 0.125})
res = costs_mod.query(W)
ck("default group is the agent name",
   (res["group"]["columns"], len(res["groups"]), res["groups"][0]["label"]),
   (["agent"], 6, "brief-aave"))
for i in range(10):
    put(f"many-{i:02d}", float(i + 1), f"m-s{i}", at=T + 3600)
res = costs_mod.query({**W, "match": "^many-"})
ck("series: top 8 groups + other",
   (res["series"]["groups"][-1], len(res["series"]["groups"]),
    res["series"]["points"][0]["est_usd"][-1]),
   ("other", 9, 3.0))
ck("series points sum to the total",
   round(sum(sum(p["est_usd"]) for p in res["series"]["points"]), 6),
   res["totals"]["est_usd"])

print("[5] range")
T2 = 1_500_000_000 // 3600 * 3600
put("rng-a", 1.0, "r-1", at=T2 - 10 * 86400)
put("rng-a", 2.0, "r-2", at=T2 - 3 * 86400)
put("rng-a", 4.0, "r-3", at=T2 - 3600)
res = costs_mod.query({"match": "^rng-", "since": "7d"}, now=T2)
ck("relative 7d excludes older rows", res["totals"]["est_usd"], 6.0)
ck("default range is 30 days",
   costs_mod.query({"match": "^rng-"}, now=T2)["totals"]["est_usd"], 7.0)
iso_until = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(T2 - 2 * 86400))
res = costs_mod.query({"match": "^rng-", "since": "30d", "until": iso_until}, now=T2)
ck("ISO until excludes later rows", res["totals"]["est_usd"], 3.0)
res = costs_mod.query({"match": "^rng-", "since": str(T2 - 4 * 86400),
                       "until": str(T2 - 2 * 86400)}, now=T2)
ck("epoch since/until window", res["totals"]["est_usd"], 2.0)
ck("24h parses", costs_mod._parse_when("24h", T2, "since"), T2 - 86400)
ck("coverage spans the stored rows", costs_mod.query({}, now=T2)["coverage"]["first_hour"],
   T2 - 10 * 86400)

print("[6] endpoint")
c = TestClient(lp.app)
r = c.get("/_costs", params={"group": "("})
ck("bad group regex -> 400 with the re.error text",
   (r.status_code, "missing )" in r.json().get("error", "")), (400, True))
r = c.get("/_costs", params={"match": "[a-"})
ck("bad match regex -> 400", r.status_code, 400)
r = c.get("/_costs", params={"group": "a" * 501})
ck("pattern over 500 chars -> 400", r.status_code, 400)
r = c.get("/_costs", params={"since": "yesterday-ish"})
ck("unparseable since -> 400", r.status_code, 400)
r = c.get("/_costs", params={"group": "@line", "since": str(T - 3600),
                             "until": str(T + 7200)})
body = r.json()
ck("JSON 200 with costs_version 1, basis and backfill state",
   (r.status_code, body["costs_version"], body["basis"], body["backfill"]["state"]),
   (200, 1, "stored capture-time est_usd", "done"))

c500 = TestClient(lp.app, raise_server_exceptions=False)
for k, v in (("until", "99999999999999999999"), ("since", "99999999w"),
             ("until", "9999-01-01"), ("until", "99999999999999999999999999")):
    ck(f"extreme {k}={v} -> 400, not 500", c500.get("/_costs", params={k: v}).status_code, 400)
try:
    costs_mod._parse_when("99999w", T, "since")
    ck("_parse_when: relative far past -> ValueError", "no error", "ValueError")
except ValueError as e:
    ck("_parse_when: relative far past -> ValueError naming the window",
       "1970-01-01 .. 2100-01-01" in str(e), True)

print("[7] html page")
EVIL = "evil-<script>alert(1)</script>"
put(EVIL, 16.0, "g-s7")
HW = {**W, "html": "1"}
r = c.get("/_costs", params={**HW, "group": CLODEX, "split": "line"})
page = r.text
res = costs_mod.query({**W, "group": CLODEX, "split": "line"})
ck("html=1 -> 200 text/html", (r.status_code, r.headers["content-type"].split(";")[0]),
   (200, "text/html"))
ck("every series group label is on the page",
   [lbl for lbl in res["series"]["groups"] if html_mod.escape(lbl) not in page], [])
ck("named-group key cells render (team, role)",
   ("<td>hand</td>" in page, "<summary>wirescope</summary>" in page), (True, True))
ck("a non-participating group renders as a dash cell",
   '<td><span class="dim">—</span></td>' in page, True)
ck("hostile agent name is escaped, never raw",
   ("evil-&lt;script&gt;alert(1)&lt;/script&gt;" in page, "<script>" in page), (True, False))
ck("each agent links to /_admin?agent=<urlencoded name>",
   (f'href="/_admin?agent={HAND1}"' in page,
    'href="/_admin?agent=evil-%3Cscript%3Ealert%281%29%3C%2Fscript%3E"' in page),
   (True, True))
ck("rows are <details> listing top agents",
   page.count("<details>"), len(res["groups"]))
ck("split columns for the top split values",
   ("line=main</th>" in page, "line=subagent</th>" in page), (True, True))
ck("inline SVG stacked bars, one rect per nonzero series value",
   page.count("<rect "), sum(1 for pt in res["series"]["points"] for v in pt["est_usd"] if v > 0))
ck("form is prefilled from the query string",
   f'name="group" value="{html_mod.escape(CLODEX)}"' in page, True)
ck("generic example pattern links",
   html_mod.escape(urllib.parse.quote_plus(r"^(.*?)(?:-[0-9a-f]{8})?$")) in page, True)
tot = res["totals"]
ck("totals strip carries the total est_usd and sessions",
   (f"${tot['est_usd']:,.2f}" in page, f"sessions <b>{tot['sessions']}</b>" in page), (True, True))
r = c.get("/_costs", params={"html": "1", "group": "(", "match": "[<script>"})
ck("bad regex on the page -> 400 HTML with the error text, params echoed escaped",
   (r.status_code, r.headers["content-type"].split(";")[0],
    "match: unterminated character set" in r.text,
    'value="[&lt;script&gt;"' in r.text, "<script>" in r.text),
   (400, "text/html", True, True, False))
r = c500.get("/_costs", params={"html": "1", "until": "99999999999999999999"})
ck("extreme until on the page -> 400 HTML",
   (r.status_code, r.headers["content-type"].split(";")[0],
    "1970-01-01 .. 2100-01-01" in r.text), (400, "text/html", True))
ck("no backfill banner once done", 'class="banner warn"' in page, False)
con = store_mod.db()
with store_mod.LOCK:
    con.execute("UPDATE cost_backfill SET state='running' WHERE owner=?", (store_mod.OWNER,))
    con.commit()
bst = costs_mod.backfill_status()
page = c.get("/_costs", params=HW).text
ck("backfill banner while not done, progress as dirs_done/dirs_total",
   ('class="banner warn"' in page, f"{bst['dirs_done']}/{bst['dirs_total']} dirs" in page),
   (True, True))
costs_mod.backfill(sleep_fn=lambda s: None)
ck("banner gone once the backfill is done again",
   'class="banner warn"' in c.get("/_costs", params=HW).text, False)
ck("/_admin header links to the costs page", 'href="/_costs?html=1"' in c.get("/_admin").text,
   True)

print("[8] presets")
ck("no presets yet", c.get("/_costs").json()["presets"], [])
r = c.post("/_costs/presets", json={"name": "by line",
                                    "params": "?group=@line&split=model&html=1&token=sekrit"})
ck("save -> 200, params normalised to the query keys (html/token dropped)",
   (r.status_code, r.json()["preset"]["params"]), (200, "group=%40line&split=model"))
ck("JSON lists the preset", [(x["name"], x["params"]) for x in c.get("/_costs").json()["presets"]],
   [("by line", "group=%40line&split=model")])
page = c.get("/_costs", params=HW).text
ck("page lists the preset as a link",
   '<a class="chip" href="/_costs?html=1&amp;group=%40line&amp;split=model" '
   'title="group=%40line&amp;split=model">by line</a>' in page, True)
ck("page has the save-current form carrying the current params",
   ('action="/_costs/presets"' in page,
    f'name="params" value="{html_mod.escape(urllib.parse.urlencode(W))}"' in page), (True, True))
r = c.post("/_costs/presets", json={"name": "by line", "params": "group=@model"})
ck("overwrite keeps one row with the new params",
   [(x["name"], x["params"]) for x in c.get("/_costs").json()["presets"]],
   [("by line", "group=%40model")])
r = c.post("/_costs/presets", data={"name": "form one", "params": "group=@provider"},
           follow_redirects=False)
ck("the page's form post saves and redirects to the preset's page",
   (r.status_code, r.headers.get("location")), (303, "/_costs?html=1&group=%40provider"))
for label, kw in (
        ("missing name", {"json": {"params": "group=@line"}}),
        ("blank name", {"json": {"name": "  ", "params": ""}}),
        ("name over 80 chars", {"json": {"name": "n" * 81, "params": ""}}),
        ("params not a string", {"json": {"name": "x", "params": {"group": "@line"}}}),
        ("params with a bad regex", {"json": {"name": "x", "params": "group=("}}),
        ("body not JSON", {"content": b"{nope", "headers": {"content-type": "application/json"}}),
        ("body a JSON list", {"json": ["x"]})):
    ck(f"bad preset input ({label}) -> 400", c.post("/_costs/presets", **kw).status_code, 400)
r = c.post("/_costs/presets", data={"name": "", "params": "group=@line"})
ck("bad form post -> 400 HTML page", (r.status_code, "name: required" in r.text), (400, True))
ck("80-char name accepted",
   c.post("/_costs/presets", json={"name": "n" * 80, "params": ""}).status_code, 200)
ck("DELETE without name -> 400", c.delete("/_costs/presets").status_code, 400)
r = c.delete("/_costs/presets", params={"name": "by line"})
ck("DELETE removes", (r.status_code, r.json()["removed"]), (200, True))
ck("DELETE of a missing preset -> removed false",
   c.delete("/_costs/presets", params={"name": "by line"}).json()["removed"], False)
ck("after delete the list lacks it",
   sorted(x["name"] for x in c.get("/_costs").json()["presets"]), ["form one", "n" * 80])
con = store_mod.db()
with store_mod.LOCK:
    con.execute("INSERT INTO cost_presets(owner, name, params, created) VALUES(?,?,?,?)",
                ("/elsewhere", "foreign", "group=@line", 0.0))
    con.commit()
ck("presets are scoped by owner",
   "foreign" in [x["name"] for x in c.get("/_costs").json()["presets"]], False)

saved_tok = core_mod.ENDPOINT_TOKEN
core_mod.ENDPOINT_TOKEN = "tok-costs"
try:
    ck("preset routes and the page sit behind the endpoint token gate",
       (c.post("/_costs/presets", json={"name": "x", "params": ""}).status_code,
        c.delete("/_costs/presets", params={"name": "x"}).status_code,
        c.get("/_costs", params={"html": "1"}).status_code,
        c.post("/_costs/presets", params={"token": "tok-costs"},
               json={"name": "gated", "params": ""}).status_code),
       (401, 401, 401, 200))
finally:
    core_mod.ENDPOINT_TOKEN = saved_tok

print("[9] backfill progress and lifespan")


def reopen_backfill():
    con = store_mod.db()
    with store_mod.LOCK:
        con.execute("UPDATE cost_backfill SET state='running' WHERE owner=?",
                    (store_mod.OWNER,))
        con.commit()


fixture("nit2-a", "001", {"agent": "nit2", "session_id": "nit2-a", "billing": bill(0.5)})
fixture("nit2-b", "001", {"agent": "nit2", "session_id": "nit2-b", "billing": bill(0.5)})
reopen_backfill()


def land_in_pending(_s):
    fixture("nit2-b", "002", {"agent": "nit2", "session_id": "nit2-b", "billing": bill(0.5)})


st = costs_mod.backfill(sleep_fn=land_in_pending)
ck("a receipt landing in a still-pending dir keeps files_done <= files_total",
   (st["files_done"] <= st["files_total"], st["files_done"] == st["files_total"]), (True, True))
ck("...and is counted", summed(rows("agent=?", ("nit2",)))["requests"], 3)
fixture("life-a", "001", {"agent": "life", "session_id": "life-a", "billing": bill(0.75)})
reopen_backfill()
started = []
real_start = costs_mod.start_backfill
costs_mod.start_backfill = lambda: started.append(real_start()) or started[-1]
try:
    with TestClient(lp.app) as lc:
        ck("lifespan app serves", lc.get("/_costs").status_code, 200)
finally:
    costs_mod.start_backfill = real_start
ck("the lifespan started the backfill thread",
   [t.name for t in started if t is not None], ["costs-backfill"])
for t in started:
    if t is not None:
        t.join()
ck("...which resumed the backfill: the new pre-cutoff dir counted, state done",
   (summed(rows("agent=?", ("life",)))["est_usd"], costs_mod.backfill_status()["state"]),
   (0.75, "done"))

print("[10] reads never wait on the store lock")
want = costs_mod.query({**W, "group": "@line"})
got = {}


def read_both():
    got["q"] = costs_mod.query({**W, "group": "@line"})
    got["p"] = costs_mod.presets()


store_mod.LOCK.acquire()
try:
    reader = threading.Thread(target=read_both, daemon=True)
    reader.start()
    reader.join(timeout=5)
    stalled = reader.is_alive()
finally:
    store_mod.LOCK.release()
reader.join()
ck("query() and presets() finish while another thread holds store.LOCK",
   (stalled, got.get("q", {}).get("totals"), got.get("p")),
   (False, want["totals"], want["presets"]))

print("[11] page: render off the event loop, 300-row cap")
for i in range(305):
    put(f"cap-{i:03d}", 1.0 + i * 0.01, f"cap-s{i}")
loops = []
real_render = views_mod._render_costs_html


def spy_render(*a, **kw):
    try:
        asyncio.get_running_loop()
        loops.append("event loop")
    except RuntimeError:
        loops.append("worker thread")
    return real_render(*a, **kw)


views_mod._render_costs_html = spy_render
try:
    page = c.get("/_costs", params={**HW, "match": "^cap-", "group": "@agent"}).text
    bad = c.get("/_costs", params={"html": "1", "group": "("})
finally:
    views_mod._render_costs_html = real_render
ck("success and error pages both render in a worker thread",
   (loops, bad.status_code), (["worker thread", "worker thread"], 400))
ck("groups table caps at 300 rows", page.count("<details>"), 300)
ck("one fold line with the count and the summed $ of the rest",
   (page.count("more groups"), '<p class="dim">5 more groups, $5.10</p>' in page), (1, True))
ck("the totals strip still covers every group", "est <b>$768.60</b>" in page, True)
ck("the fold line is absent under the cap",
   "more groups" in c.get("/_costs", params={**HW, "group": "@line"}).text, False)

print("[12] chart on the real time axis")


def local(y, mo, d, h=0):
    return int(time.mktime((y, mo, d, h, 0, 0, 0, 0, -1)))


put("gap-a", 2.0, "gap-1", at=local(2020, 9, 10, 12))
put("gap-a", 3.0, "gap-2", at=local(2020, 9, 12, 12))
res = costs_mod.query({"match": "^gap-", "since": "2020-09-10", "until": "2020-09-13"})
chart = views_mod._costs_chart(res["series"], res["range"])
slot = (views_mod._TL_W - 2 * views_mod._TL_PAD) / 3
xs = sorted({float(x) for x in re.findall(r'<rect x="([\d.]+)"', chart)})
ck("bars sit at their day's slot: day 1 and day 3 of 3, the empty day 2 has none",
   xs, [round(views_mod._TL_PAD + k * slot + slot * 0.1, 1) for k in (0, 2)])
ck("the empty day still gets its axis label",
   [d in chart for d in ("2020-09-10", "2020-09-11", "2020-09-12")], [True, True, True])
ck("no fallback note at the asked bucket", "chart drawn by" in chart, False)
res = costs_mod.query({"match": "^gap-", "since": "2020-09-01", "until": "2020-09-30",
                       "bucket": "hour"})
chart = views_mod._costs_chart(res["series"], res["range"])
ck("hour buckets over 29 days fall back to day and say so",
   ("chart drawn by day" in chart, len(re.findall(r'class="xl"', chart)) <= 12,
    len(re.findall(r'<rect ', chart))), (True, True, 2))

print("[13] preset POST tries JSON first")
r = c.post("/_costs/presets", content=json.dumps({"name": "curl d", "params": "group=@line"}),
           headers={"content-type": "application/x-www-form-urlencoded"})
ck("a JSON body sent as form-urlencoded (curl -d) saves",
   (r.status_code, r.headers["content-type"].split(";")[0],
    [x["params"] for x in costs_mod.presets() if x["name"] == "curl d"]),
   (200, "application/json", ["group=%40line"]))

print("[14] token carried through the page")
saved_tok = core_mod.ENDPOINT_TOKEN
core_mod.ENDPOINT_TOKEN = "tok-costs"
try:
    r = c.get("/_costs", params={**HW, "group": "@line", "token": "tok-costs"})
    page = r.text
    hrefs = [html_mod.unescape(h) for h in re.findall(r'href="([^"]*)"', page)]
    costs_hrefs = [h for h in hrefs if h.startswith("/_costs")]
    ck("page served with the token", r.status_code, 200)
    ck("the query form carries the token as a hidden input",
       '<input type="hidden" name="token" value="tok-costs">' in page, True)
    ck("every /_costs href carries the token",
       (len(costs_hrefs) > 3, [h for h in costs_hrefs if "token=tok-costs" not in h]),
       (True, []))
    ck("the save form posts with the token, its params input without it",
       ('action="/_costs/presets?token=tok-costs"' in page,
        re.search(r'name="params" value="[^"]*token', page) is None), (True, True))
    ck("every link on the page answers 200",
       sorted({c.get(h).status_code for h in costs_hrefs}), [200])
    r = c.post("/_costs/presets", params={"token": "tok-costs"},
               data={"name": "tok form", "params": "group=@model"}, follow_redirects=False)
    ck("the form post redirects with the token",
       (r.status_code, r.headers.get("location")),
       (303, "/_costs?html=1&group=%40model&token=tok-costs"))
    r = c.post("/_costs/presets", params={"token": "tok-costs"},
               data={"name": "", "params": "group=@model"})
    ck("a bad form post's 400 page keeps the token",
       (r.status_code, '<input type="hidden" name="token" value="tok-costs">' in r.text),
       (400, True))
    ck("no stored preset holds the token",
       [x["name"] for x in costs_mod.presets() if "token" in x["params"]], [])
finally:
    core_mod.ENDPOINT_TOKEN = saved_tok

print(f"TOTALS: {PASS} pass, {FAIL} fail, {PASS + FAIL} tests")
sys.exit(1 if FAIL else 0)
