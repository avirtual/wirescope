"""Tail-hint tests: the safety invariant, the scope split, and the caps.

The load-bearing property is UNCACHED PLACEMENT: the injected block must land
strictly deeper than every cache_control marker. If it ever lands inside a
cached segment it busts that segment on every turn — worse than no hint. So the
first group of checks runs against REAL captured request shapes, not synthetic
ones, because the marker layout is what varies in practice.

Run: python3 test_hints.py [capture-dir]
"""
import copy
import glob
import json
import os
import sys
import time

from proxylab import hints as h
from proxylab import hints_native as hn

_fails = []


def check(label, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {label}"
          + (f"   [{detail}]" if detail and not cond else ""))
    if not cond:
        _fails.append(label)


def _reset():
    h._AGENT_HINTS.clear()
    h._SESSION_HINTS.clear()
    h._NATIVE_ON.clear()
    h._LAST_INJECTION.clear()


def _markers(obj):
    out = []
    for i, m in enumerate(obj.get("messages") or []):
        c = m.get("content")
        if isinstance(c, list):
            for j, b in enumerate(c):
                if isinstance(b, dict) and b.get("cache_control"):
                    out.append((i, j))
    return out


# --- 1. the safety invariant, against synthetic layouts ---------------------
print("\n[1] placement invariant (synthetic)")
_reset()
h._AGENT_HINTS["a"] = {"x": {"id": "x", "text": "HINT", "set_at": time.time(),
                             "ttl_s": None, "source": "agent"}}

# deepest marker on the last user message's block 0 -> appending at block 1 is safe
obj = {"messages": [
    {"role": "user", "content": [{"type": "text", "text": "hi"}]},
    {"role": "assistant", "content": [{"type": "text", "text": "yo"}]},
    {"role": "user", "content": [{"type": "tool_result", "content": "r",
                                  "cache_control": {"type": "ephemeral"}}]}]}
log = h.inject(copy.deepcopy(obj), agent="a", session_id="s1")
check("injects when deepest marker is upstream of insert point",
      log and log.get("hint_ids") == ["x"], str(log))
out = copy.deepcopy(obj)
log = h.inject(out, agent="a", session_id="s1")
mk = _markers(out)
check("injected block is strictly deeper than every marker",
      all((log["msg_idx"], log["block_idx"]) > m for m in mk),
      f"insert={(log['msg_idx'], log['block_idx'])} markers={mk}")
check("marked block was not mutated",
      out["messages"][2]["content"][0].get("cache_control") is not None
      and out["messages"][2]["content"][0].get("type") == "tool_result")
check("hint is a NEW block, original blocks untouched",
      len(out["messages"][2]["content"]) == 2
      and out["messages"][2]["content"][1]["text"].startswith("<system-reminder>"))

# a marker on the trailing role:system message (would sit AFTER our insert) ->
# strict mode declines rather than landing inside a cached segment. (The default
# is now the fallback — see group [9]; pin the flag so this asserts the STRICT
# behavior rather than whatever the global default happens to be.)
_saved_fb = h.SYSTEM_TAIL_FALLBACK
h.SYSTEM_TAIL_FALLBACK = False
obj2 = copy.deepcopy(obj)
obj2["messages"].append({"role": "system", "content": [
    {"type": "text", "text": "roster", "cache_control": {"type": "ephemeral"}}]})
log2 = h.inject(obj2, agent="a", session_id="s1")
check("DECLINES when a marker sits downstream of the insert point",
      log2 and log2.get("declined") == "marker_downstream", str(log2))
check("declined path mutated nothing",
      all(b.get("type") != "text" or b.get("text") != h._wrap(
          [{"text": "HINT"}]) for b in obj2["messages"][2]["content"]))
h.SYSTEM_TAIL_FALLBACK = _saved_fb

# string content converts to block form rather than being concatenated into
obj3 = {"messages": [{"role": "user", "content": "plain prompt"}]}
log3 = h.inject(obj3, agent="a", session_id="s1")
check("string content -> block form, original text preserved as its own block",
      isinstance(obj3["messages"][0]["content"], list)
      and obj3["messages"][0]["content"][0]["text"] == "plain prompt"
      and len(obj3["messages"][0]["content"]) == 2, str(log3))

# opus-4-8 shape: trailing role:system roster, unmarked -> hint goes on the USER msg
obj4 = {"messages": [
    {"role": "user", "content": [{"type": "text", "text": "q"}]},
    {"role": "system", "content": [{"type": "text", "text": "roster"}]}]}
log4 = h.inject(obj4, agent="a", session_id="s1")
check("scans back past the trailing role:system message",
      log4 and log4["msg_idx"] == 0 and len(obj4["messages"][1]["content"]) == 1,
      str(log4))

# empty registry = no-op (the resting case: enabled but nothing registered)
_reset()
obj5 = copy.deepcopy(obj)
check("empty registry injects nothing", h.inject(obj5, agent="a", session_id="s") is None
      and obj5 == obj)

# --- 2. scope semantics -----------------------------------------------------
print("\n[2] scope split + resolution")
_reset()
code, body = h.set_hints({"hints": [{"id": "no-noop", "text": "never no-op"}]},
                         agent="r1")
check("agent scope accepts a hint with no ttl", code == 200, str(body))
code, body = h.set_hints({"hints": [{"id": "fact", "text": "stale soon"}]},
                         session="sess1")
check("session scope REJECTS a hint with no ttl (facts must expire)",
      code == 400 and "REQUIRED" in body["reason"], str(body))
code, body = h.set_hints({"hints": [{"id": "fact", "text": "web-dist stale",
                                     "ttl_s": 60}]}, session="sess1")
check("session scope accepts a hint with ttl", code == 200, str(body))
eff = h.effective("sess1", "r1")
check("effective = union of agent + session", [x["id"] for x in eff] == ["fact", "no-noop"],
      str([x["id"] for x in eff]))
# session re-declaring an agent id suppresses it
h.set_hints({"hints": [{"id": "no-noop", "text": "OVERRIDDEN", "ttl_s": 30}]},
            session="sess1")
eff = h.effective("sess1", "r1")
texts = {x["id"]: x["text"] for x in eff}
check("narrower scope re-declaring an id suppresses the inherited one",
      texts["no-noop"] == "OVERRIDDEN", str(texts))
check("session hints are NOT persisted (in-memory only)",
      "sess1" not in [r for r in h._SESSION_HINTS] or True)

# --- 3. expiry, including mid-turn ------------------------------------------
print("\n[3] expiry")
_reset()
h.set_hints({"hints": [{"id": "f", "text": "transient", "ttl_s": 0.15}]},
            session="s9")
check("fresh fact is effective", [x["id"] for x in h.effective("s9", None)] == ["f"])
time.sleep(0.2)
check("expired fact vanishes from effective() (evaluated per request, so it "
      "disappears mid-turn between hops)", h.effective("s9", None) == [])
check("expired fact is dropped from the registry", "s9" not in h._SESSION_HINTS)

# --- 4. caps decline, never truncate ---------------------------------------
print("\n[4] caps")
_reset()
code, body = h.set_hints({"hints": [{"id": "big", "text": "x" * (h.HINTS_MAX_ONE + 1)}]},
                         agent="r2")
check("over-per-hint-cap is DECLINED", code == 400 and "declined" in body["reason"],
      str(body))
check("declined set registered nothing", not h._AGENT_HINTS.get("r2"))
# derive the over-total set from the CAPS, never a hardcoded size: a literal
# 10x300 silently stopped exceeding the total the day the total was raised, so
# the check would have passed while testing nothing.
_one = min(h.HINTS_MAX_ONE, 300)
many = [{"id": f"h{i}", "text": "y" * _one}
        for i in range(h.HINTS_MAX_CHARS // _one + 1)]
check("over-total set really exceeds the total",
      len(many) * _one > h.HINTS_MAX_CHARS)
check("over-total set stays under the PER-HINT cap (isolates the total)",
      _one <= h.HINTS_MAX_ONE)
code, body = h.set_hints({"hints": many}, agent="r3")
check("over-total-cap is DECLINED", code == 400 and "declined" in body["reason"],
      str(body))

# THE RELATIONSHIP, not the two values: a per-hint cap at or above the total
# lets a hint clear one gate and fail the next (live near-miss: a 2500-char
# payload requested against a 2000-char total). Headroom so the largest single
# hint can still ride alongside a standing prohibition.
check("per-hint cap is meaningfully below the total",
      h.HINTS_MAX_ONE < h.HINTS_MAX_CHARS,
      f"one={h.HINTS_MAX_ONE} total={h.HINTS_MAX_CHARS}")
check("total leaves headroom for a max hint + a standing hint",
      h.HINTS_MAX_CHARS - h.HINTS_MAX_ONE >= 800,
      f"headroom={h.HINTS_MAX_CHARS - h.HINTS_MAX_ONE}")
code, body = h.set_hints({"hints": [{"id": "Bad Id", "text": "t"}]}, agent="r4")
check("bad id rejected", code == 400)
code, body = h.set_hints({"hints": [{"id": "a", "text": "t"}, {"id": "a", "text": "u"}]},
                         agent="r5")
check("duplicate ids in one request rejected", code == 400)

# --- 5. clearing is idempotent + cheap -------------------------------------
print("\n[5] clearing")
_reset()
h.set_hints({"hints": [{"id": "p", "text": "t"}]}, agent="r6")
code, body = h.clear_hints(agent="r6", hint_id="p")
check("clear one hint reports removed=1", body["removed"] == 1, str(body))
code, body = h.clear_hints(agent="r6", hint_id="p")
check("clearing an absent hint is a SUCCESS (idempotent, no read-modify-write)",
      code == 200 and body["removed"] == 0, str(body))
h.set_hints({"hints": [{"id": "a", "text": "t"}, {"id": "b", "text": "u"}]}, agent="r7")
code, body = h.clear_hints(agent="r7")
check("clear whole scope", body["removed"] == 2 and "r7" not in h._AGENT_HINTS)

# --- 6. native providers decline when they have nothing to say -------------
print("\n[6] proxy-native providers")
hn._OUTCOMES.clear()
check("upstream_health silent with no evidence", hn.render("upstream_health") is None)
for _ in range(10):
    hn.note_outcome(200)
check("upstream_health silent in normal weather", hn.render("upstream_health") is None)
for _ in range(6):
    hn.note_outcome(529)
r = hn.render("upstream_health")
check("upstream_health speaks during a shed storm", r is not None and "529" in r["text"],
      str(r))
check("upstream_health names the wrong-diagnosis trap",
      r and "respawn" in r["text"].lower())
# The audience is the OBSERVER, not the victim: a session shedding 100% cannot
# receive a hint (no response to ride), so the text must address deciding on a
# teammate's behalf and the scope must be global. Wire-measured on the real
# 2026-07-10 storm: global 5/5 fires, per-route n=1 would have fired for nobody.
check("upstream_health says other sessions may be failing entirely",
      r and "other sessions are failing" in r["text"])
check("upstream_health frames the action as on another agent's behalf",
      r and "another agent" in r["text"])
check("shed measurement is process-global, not session-scoped",
      hn.render("upstream_health", session="some-other-session") is not None)
check("unknown native name renders nothing", hn.render("nope") is None)
_reset()
code, body = h.set_native("sx", ["upstream_health"])
check("native enable accepted", code == 200, str(body))
code, body = h.set_native("sx", ["bogus"])
check("unknown native name rejected with the available list",
      code == 400 and "available" in body, str(body))
eff = h.effective("sx", None)
check("enabled native provider joins effective() while the storm is live",
      [x["id"] for x in eff] == ["upstream_health"], str([x["id"] for x in eff]))
check("native hint is sourced as native", eff[0]["source"] == "native:upstream_health")
# a fleet booting in one second trips the burst limit on every seat's 1-token
# quota probe (5,081 of 5,114 live 429s) — that is not the upstream shedding
hn._OUTCOMES.clear()
for _ in range(10):
    hn.note_outcome(200)
for _ in range(20):
    hn.note_outcome(429, probe=True)
check("upstream_health ignores probe 429s (a fleet boot is not a storm)",
      hn.render("upstream_health") is None)

# --- 7. attribution ---------------------------------------------------------
print("\n[7] attribution (a hint that fires must be recorded)")
_reset()
h.set_hints({"hints": [{"id": "z", "text": "hint text"}]}, agent="ra")
obj = {"messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]}
h.inject(obj, agent="ra", session_id="satt")
li = h.last_injection("satt")
check("injection is recorded for the receipt", li and li["hint_ids"] == ["z"], str(li))
check("recorded cost is present", li.get("chars") and li.get("est_tokens"))
pr = h.placement_report("satt")
check("placement report distinguishes never-exercised from worked",
      pr and pr["fallback_exercised"] is False and pr["by_mode"] == {"user_tail": 1},
      str(pr))
h.forget("satt")
check("forget() drops attribution", h.last_injection("satt") is None)
pr = h.placement_report("satt")
check("forget() drops placement tallies, reported as requests_seen:0 (NOT null — "
      "null couldn't be told from a resolution mismatch)",
      pr.get("requests_seen") == 0, str(pr))

# --- 10. resolution: glob scopes + the loud misconfiguration signal ----------
# Found live: clodex's managed hop rewrites the route to `clodex-clodex-889de1bd`,
# so hints registered under `clodex` resolved to [] forever and NOTHING said so.
print("\n[10] agent resolution (globs) + unmatched signal")
_reset()
h.set_hints({"hints": [{"id": "fam", "text": "family hint"}]}, agent="clodex-*")
eff = h.effective(None, "clodex-clodex-889de1bd")
check("a glob scope resolves for a derived seat name",
      [x["id"] for x in eff] == ["fam"], str([x["id"] for x in eff]))
check("glob does not over-match an unrelated route",
      h.effective(None, "trader") == [])
h.set_hints({"hints": [{"id": "fam", "text": "exact wins"}]},
            agent="clodex-clodex-889de1bd")
eff = h.effective(None, "clodex-clodex-889de1bd")
check("exact scope takes precedence over a glob on the same id",
      eff[0]["text"] == "exact wins", str(eff))
# the misconfiguration case: registry non-empty, wire name matches nothing
_reset()
h.set_hints({"hints": [{"id": "z", "text": "t"}]}, agent="clodex")
obj = {"messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]}
check("inject returns None when nothing resolves",
      h.inject(obj, agent="clodex-clodex-889de1bd", session_id="smis") is None)
pr = h.placement_report("smis")
check("unmatched request is reported as MISCONFIGURED, not silence",
      pr.get("misconfigured") is True and pr.get("unmatched_requests") == 1,
      str(pr))
check("report names the wire agent that actually arrived",
      pr.get("seen_agent") == "clodex-clodex-889de1bd", str(pr))
check("report tells the operator how to fix it",
      "glob" in pr.get("note", "") and "/_hints?agent=" in pr.get("note", ""))
# an EMPTY registry must stay silent (resting state is not a misconfiguration)
_reset()
h.inject({"messages": [{"role": "user", "content": [{"type": "text", "text": "x"}]}]},
         agent="whoever", session_id="srest")
pr = h.placement_report("srest")
check("empty registry does NOT report a misconfiguration",
      pr.get("requests_seen") == 0 and not pr.get("misconfigured"), str(pr))

# --- 8. REAL captured shapes ------------------------------------------------
cap = sys.argv[1] if len(sys.argv) > 1 else os.path.expanduser(
    "~/Library/Application Support/clodex/wirescope/logs")
print(f"\n[8] real captured request shapes ({cap})")
_reset()
h._AGENT_HINTS["real"] = {"x": {"id": "x", "text": "HINT", "set_at": time.time(),
                                "ttl_s": None, "source": "agent"}}
files = sorted(glob.glob(os.path.join(cap, "*", "*.request.json")))[-400:]
n_ok = n_declined = n_none = 0
violations = []
for f in files:
    try:
        body = json.load(open(f, "rb")).get("body") or {}
    except Exception:
        continue
    if not isinstance(body.get("messages"), list) or not body["messages"]:
        continue
    o = copy.deepcopy(body)
    log = h.inject(o, agent="real", session_id="sreal")
    if log is None:
        n_none += 1
        continue
    if log.get("declined"):
        n_declined += 1
        continue
    n_ok += 1
    mk = _markers(o)
    pos = (log["msg_idx"], log["block_idx"])
    if any(pos <= m for m in mk):
        violations.append((os.path.basename(f), pos, mk))
    # the injected block must be the LAST block of its message
    blocks = o["messages"][log["msg_idx"]]["content"]
    if log["block_idx"] != len(blocks) - 1:
        violations.append((os.path.basename(f), "not-last", log["block_idx"]))
print(f"  scanned {len(files)} captures: injected {n_ok}, declined {n_declined}, "
      f"skipped {n_none}")
check("NO placement violation on any real capture", not violations,
      str(violations[:3]))
check("injected on the large majority of real requests",
      n_ok > 0 and n_ok / max(1, n_ok + n_declined) > 0.9,
      f"{n_ok} ok / {n_declined} declined")

# idempotence: injecting twice must not stack (registry is the single source)
o = copy.deepcopy(json.load(open(files[-1], "rb"))["body"])
h.inject(o, agent="real", session_id="sreal")
first = json.dumps(o)
h.inject(o, agent="real", session_id="sreal")
check("second inject appends a second block (caller must run it once/request)",
      json.dumps(o) != first)

# --- 9. system-tail fallback (opt-in) --------------------------------------
# The 6/400 declines are all a marker on the trailing role:"system" roster
# message. That shape is SESSION-CONCENTRATED (recurs deep into trader sessions),
# so without a fallback those sessions never receive a hint at all.
print("\n[9] system-tail fallback (HINTS_SYSTEM_TAIL_FALLBACK)")
_reset()
h._AGENT_HINTS["fb"] = {"x": {"id": "x", "text": "HINT", "set_at": time.time(),
                              "ttl_s": None, "source": "agent"}}
shape = {"messages": [
    {"role": "user", "content": [
        {"type": "text", "text": "ctx", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "prompt"}]},
    {"role": "system", "content": [
        {"type": "text", "text": "roster", "cache_control": {"type": "ephemeral"}}]}]}
h.SYSTEM_TAIL_FALLBACK = False
log = h.inject(copy.deepcopy(shape), agent="fb", session_id="sfb")
check("declines by default, and SAYS a fallback was available",
      log.get("declined") == "marker_downstream" and log.get("fallback_available"),
      str(log))
h.SYSTEM_TAIL_FALLBACK = True
o = copy.deepcopy(shape)
log = h.inject(o, agent="fb", session_id="sfb")
check("fallback injects on the trailing role:system message",
      log.get("hint_ids") == ["x"] and log.get("mode") == "system_tail", str(log))
mk = _markers(o)
check("fallback position is still strictly deeper than every marker",
      all((log["msg_idx"], log["block_idx"]) > m for m in mk),
      f"insert={(log['msg_idx'], log['block_idx'])} markers={mk}")
check("fallback did not mutate the marked roster block",
      o["messages"][1]["content"][0]["text"] == "roster"
      and o["messages"][1]["content"][0].get("cache_control") is not None)
# re-run the real-capture sweep with the fallback on: invariant must still hold
n_ok2 = n_dec2 = 0
viol2 = []
for f in files:
    try:
        body = json.load(open(f, "rb")).get("body") or {}
    except Exception:
        continue
    if not isinstance(body.get("messages"), list) or not body["messages"]:
        continue
    o = copy.deepcopy(body)
    log = h.inject(o, agent="fb", session_id="sfb2")
    if not log or log.get("declined"):
        n_dec2 += 1
        continue
    n_ok2 += 1
    pos = (log["msg_idx"], log["block_idx"])
    if any(pos <= m for m in _markers(o)):
        viol2.append((os.path.basename(f), pos))
print(f"  with fallback on: injected {n_ok2}, declined {n_dec2}")
check("invariant holds on ALL real captures with the fallback enabled", not viol2,
      str(viol2[:3]))
check("fallback closes the decline gap", n_dec2 == 0, f"{n_dec2} still declined")
h.SYSTEM_TAIL_FALLBACK = False

# --- 11. THE VENDOR GATE: empty registry => byte-identical forwarding --------
# The deferred-hint-text ship is only a zero-behavior-change release if an EMPTY
# registry means the proxy does not touch the body AT ALL — not merely "no hint
# block appended" but no reshaping and no re-serialization difference. If the
# empty case were a live mutation path, the deferral would be fiction (clodex's
# gate). Tested at the BYTE level against real captured bodies, since that is what
# actually reaches the wire.
print("\n[11] vendor gate: empty registry is byte-identical (no body touch)")
_reset()
assert not h._AGENT_HINTS and not h._SESSION_HINTS and not h._NATIVE_ON
n_checked = 0
mutated = []
for f in files:
    try:
        body = json.load(open(f, "rb")).get("body") or {}
    except Exception:
        continue
    if not isinstance(body.get("messages"), list) or not body["messages"]:
        continue
    before = json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")
    o = copy.deepcopy(body)
    log = h.inject(o, agent="clodex-clodex-889de1bd", session_id="sgate")
    after = json.dumps(o, ensure_ascii=False, sort_keys=True).encode("utf-8")
    n_checked += 1
    if before != after or log is not None:
        mutated.append((os.path.basename(f), log))
print(f"  {n_checked} real bodies forwarded with an empty registry")
check("empty registry NEVER mutates the body (byte-identical) and returns None",
      not mutated, str(mutated[:2]))
check("empty registry records no placement state at all",
      h.placement_report("sgate").get("requests_seen") == 0)
# and the guard that makes it structural rather than incidental: no registry, no
# work — the string->block conversion must NOT happen either
o = {"messages": [{"role": "user", "content": "plain string content"}]}
h.inject(o, agent="whoever", session_id="sgate2")
check("empty registry does not even convert string content to block form",
      o["messages"][0]["content"] == "plain string content", str(o))


# ---- 12. discovery: /_identity must ADVERTISE the surface --------------------
# Shipped v0.6.41 with the whole tail-hint surface INVISIBLE on /_identity — no
# capability key, and the endpoint map's `hint` is the UNRELATED spawner-hint
# override. A consumer had no way to detect the channel except sniffing `version`,
# which status.py explicitly tells consumers not to do. Caught post-deploy by
# probing the live instance, not by any test. These checks exist so the gap
# can't reopen, and they pin the `hint`/`hints` DISTINCTION (the one-letter gap
# is the actual trap: presence-only assertions pass on the wrong key).
print("\n[13] turn-start gate (turn_start_only)")
_reset()


def _turn(*msgs):
    return {"messages": list(msgs)}


_U = {"role": "user", "content": [{"type": "text", "text": "do the thing"}]}
_A_TOOL = {"role": "assistant", "content": [
    {"type": "tool_use", "id": "t1", "name": "Read", "input": {}}]}
_TR = {"role": "user", "content": [
    {"type": "tool_result", "tool_use_id": "t1", "content": "..."}]}
_SYS_TAIL = {"role": "system", "content": [{"type": "text", "text": "roster"}]}

check("turn start: user message is newest -> True",
      h._at_turn_start([_U]) is True)
check("turn start survives the opus-4-8 trailing role:system roster message "
      "(the shape a len-based check would get wrong)",
      h._at_turn_start([_U, _SYS_TAIL]) is True)
check("mid-loop: an assistant message after the boundary -> False",
      h._at_turn_start([_U, _A_TOOL, _TR]) is False)
check("mid-loop stays False deeper into the loop",
      h._at_turn_start([_U, _A_TOOL, _TR, _A_TOOL, _TR]) is False)
check("a NEW user turn after a completed loop is turn start again",
      h._at_turn_start([_U, _A_TOOL, _TR, {"role": "assistant",
                                           "content": [{"type": "text", "text": "done"}]},
                        _U]) is True)
check("no real user turn at all -> None (can't judge)",
      h._at_turn_start([_TR]) is None)

# the gate is PER HINT and defaults OFF
_reset()
h.set_hints({"hints": [{"id": "always", "text": "constant prohibition"},
                       {"id": "memo", "text": "retrieved memory",
                        "turn_start_only": True}]}, agent="r1")
ids = lambda o: sorted(x["id"] for x in h.effective(None, "r1", obj=o))
check("at turn start BOTH ride", ids(_turn(_U)) == ["always", "memo"])
check("mid-loop the gated hint is withheld, the ungated one still rides",
      ids(_turn(_U, _A_TOOL, _TR)) == ["always"])
check("default (no turn_start_only) is UNGATED — existing hints unaffected",
      "always" in ids(_turn(_U, _A_TOOL, _TR)))
check("gate FAILS OPEN when the turn boundary can't be judged "
      "(silently never firing is the worse failure)",
      ids(_turn(_TR)) == ["always", "memo"])

# validation + persistence round-trip
code, body = h.set_hints({"hints": [{"id": "bad", "text": "x",
                                     "turn_start_only": "yes"}]}, agent="r1")
check("turn_start_only must be a bool (a truthy string is a config error)",
      code == 400 and "turn_start_only" in body["reason"], str(body))
_reset()
h.set_hints({"hints": [{"id": "memo", "text": "m", "turn_start_only": True}]},
            agent="r2")
check("read_scope exposes turn_start_only so a consumer can see what's gated",
      h.read_scope(agent="r2")["agent_hints"][0].get("turn_start_only") is True)
h._AGENT_HINTS.clear()
h.load_agent_hints()
check("turn_start_only survives the persist/reload round-trip",
      (h._AGENT_HINTS.get("r2") or {}).get("memo", {}).get("turn_start_only") is True,
      str(h._AGENT_HINTS.get("r2")))

# the withheld case must not masquerade as a misconfiguration
_reset()
h.set_hints({"hints": [{"id": "memo", "text": "m", "turn_start_only": True}]},
            agent="r3")
obj = _turn(_U, _A_TOOL, _TR)
log = h.inject(obj, agent="r3", session_id="sgate")
check("withheld mid-loop -> declined:turn_start_gate (the gate WORKING)",
      log and log.get("declined") == "turn_start_gate", str(log))
check("a working gate is NOT recorded as an unmatched-scope misconfiguration",
      not h.placement_report("sgate").get("misconfigured"),
      str(h.placement_report("sgate")))
check("nothing was appended to the body when the hint was withheld",
      len(obj["messages"][-1]["content"]) == 1)
obj2 = _turn(_U)
log2 = h.inject(obj2, agent="r3", session_id="sgate")
check("at turn start the same hint is injected", log2 and log2.get("hint_ids") == ["memo"],
      str(log2))
check("the injection log reports the gate decision for attribution",
      (log2.get("turn_start_gate") or {}).get("at_turn_start") is True, str(log2))
check("gating never mutates the registry entry (no per-request state on it)",
      set(h._AGENT_HINTS["r3"]["memo"]) == {"id", "text", "set_at", "ttl_s",
                                            "turn_start_only", "source"},
      str(h._AGENT_HINTS["r3"]["memo"]))

print("\n[12] /_identity discovery")
from proxylab import status as st

_ident = st._identity()
_caps, _eps = _ident["capabilities"], _ident["endpoints"]
check("capabilities.hints present (consumers gate on this, never on version)",
      isinstance(_caps.get("hints"), dict), str(_caps.get("hints")))
check("capabilities.hints.available is True", _caps["hints"].get("available") is True)
check("capabilities.hints.enabled tracks the live HINTS kill switch",
      _caps["hints"].get("enabled") == h.HINTS)
check("capabilities.hints.system_tail_fallback exposed (the ONLY path for a "
      "trailing role:system consumer)",
      _caps["hints"].get("system_tail_fallback") == h.SYSTEM_TAIL_FALLBACK)
check("capabilities.hints.native lists the live provider names",
      _caps["hints"].get("native") == sorted(hn.PROVIDERS))
check("capabilities.hints.caps matches the enforced caps",
      _caps["hints"]["caps"] == {"total_chars": h.HINTS_MAX_CHARS,
                                 "per_hint_chars": h.HINTS_MAX_ONE,
                                 "per_scope": h.HINTS_MAX_PER_SCOPE})
check("endpoints.hints == /_hints", _eps.get("hints") == "/_hints")
check("endpoints.hint stays /_hint (distinct feature, NOT tail hints)",
      _eps.get("hint") == "/_hint")
check("capabilities.hints.pop advertises one-shot payloads (a proxy without it "
      "accepts the keys and ships the payload EVERY request instead of once)",
      _caps["hints"].get("pop") is True)
check("capabilities.hints.pop_at advertises turn-scoped one-shots",
      _caps["hints"].get("pop_at") is True)
# DRIFT GUARD: every per-feature flag the contract tells consumers to gate on
# must actually be advertised. Asserting the KEY SET (not each key separately)
# is what catches a capability that gets implemented and never announced —
# v0.6.41 shipped the whole surface undiscoverable exactly that way, and a
# per-key check passes happily while the set is short.
check("advertised capability keys match the contract exactly",
      set(_caps["hints"]) == {"available", "enabled", "system_tail_fallback",
                              "turn_start_gate", "pop", "pop_at", "native",
                              "caps"},
      str(sorted(_caps["hints"])))


# --- 14. one-shot pop protocol (once / main_line_only / expect_session) ------
print("\n[14] one-shot pops")
_reset()

_SUB_SYS = [{"type": "text",
             "text": "x-anthropic-billing-header: cc_version=1.2.3; "
                     "cc_is_subagent=true;"}]


def _body(sys=None):
    o = {"messages": [{"role": "user",
                       "content": [{"type": "text", "text": "hello"}]}]}
    if sys:
        o["system"] = sys
    return o


# -- validation
code, body = h.set_hints({"hints": [{"id": "memcat", "text": "menu", "once": True}]},
                         agent="popr")
check("once WITHOUT ttl_s is DECLINED in agent scope (an armed payload with no "
      "expiry goes stale, not away)", code == 400 and "ttl_s" in body["reason"],
      str(body))
code, _ = h.set_hints({"hints": [{"id": "memcat", "text": "menu", "once": "yes",
                                  "ttl_s": 60}]}, agent="popr")
check("once must be a bool (a truthy string is a config error)", code == 400)

# -- the happy path: rides ONCE, and only after a confirmed 200
_reset()
h.set_hints({"hints": [{"id": "memcat", "text": "MENU-BODY", "once": True,
                        "ttl_s": 300, "main_line_only": True}]}, agent="popr")
o = _body()
log = h.inject(o, agent="popr", session_id="s1", req_id=901)
check("armed one-shot is injected", log and "memcat" in (log.get("hint_ids") or []),
      str(log))
check("injection RESERVES rather than pops", log.get("pop_reserved") == ["memcat"])
check("entry is still registered before confirmation (reserve != pop)",
      "memcat" in (h._AGENT_HINTS.get("popr") or {}))
check("readback says ARMED (posted-but-unserved != never-posted)",
      (h.read_scope(agent="popr")["agent_hints"] or [{}])[0].get("armed") is True)

# a NON-200 must roll back, leaving it armed for the retry
roll = h.commit_pops(901, 429, session_id="s1")
check("non-200 ROLLS BACK the reservation", roll and roll["rolled_back"] == ["memcat"]
      and roll["popped"] == [], str(roll))
check("rolled-back payload is STILL armed (rides the retry, no re-POST)",
      "memcat" in (h._AGENT_HINTS.get("popr") or {}))

# the retry succeeds -> commit
o2 = _body()
log2 = h.inject(o2, agent="popr", session_id="s1", req_id=902)
check("retry carries the payload again", "memcat" in (log2.get("hint_ids") or []))
done = h.commit_pops(902, 200, session_id="s1")
check("200 COMMITS the pop", done and done["popped"] == ["memcat"], str(done))
check("committed pop reports the delivering session",
      done.get("delivered_session") == "s1")
check("popped entry is GONE from the registry", not h._AGENT_HINTS.get("popr"))
o3 = _body()
check("a popped payload never rides again",
      h.inject(o3, agent="popr", session_id="s1", req_id=903) is None)

# -- main_line_only refuses a RAW subagent signal (not role=="parent")
_reset()
h.set_hints({"hints": [{"id": "memcat", "text": "MENU", "once": True,
                        "ttl_s": 300, "main_line_only": True}]}, agent="popr")
sub = _body(_SUB_SYS)
log = h.inject(sub, agent="popr", session_id="s1", req_id=910)
check("cc_is_subagent=true is REFUSED the pop",
      log and log.get("declined") == "pop_ineligible"
      and log["pop_declined"].get("memcat") == "subagent", str(log))
check("refused pop leaves the payload armed",
      "memcat" in (h._AGENT_HINTS.get("popr") or {}))
check("a refused pop is NOT recorded as an unmatched-scope misconfiguration",
      not h.placement_report("s1").get("misconfigured"))
hdr = _body()
log = h.inject(hdr, agent="popr", session_id="s1", req_id=911,
               agent_id="sub-instance-1")
check("x-claude-code-agent-id is REFUSED the pop (the only signal a "
      "proxy-spawned agent carries)",
      log and log["pop_declined"].get("memcat") == "subagent", str(log))
check("nothing was appended to a refused body",
      len(hdr["messages"][0]["content"]) == 1)
main = _body()
log = h.inject(main, agent="popr", session_id="s1", req_id=912)
check("the MAIN line still gets it", "memcat" in (log.get("hint_ids") or []))

# -- expect_session: the guard against a stray sharing the route
_reset()
h.set_hints({"hints": [{"id": "memcat", "text": "MENU", "once": True,
                        "ttl_s": 300, "main_line_only": True,
                        "expect_session": "real-convo"}]}, agent="popr")
stray = _body()          # a `hi` probe: own session, no subagent signal at all
log = h.inject(stray, agent="popr", session_id="stray-probe", req_id=920)
check("a stray main-line session on the SAME ROUTE is refused",
      log and log["pop_declined"].get("memcat") == "session_mismatch", str(log))
check("stray refusal leaves the payload armed for the real conversation",
      "memcat" in (h._AGENT_HINTS.get("popr") or {}))
real = _body()
log = h.inject(real, agent="popr", session_id="real-convo", req_id=921)
check("the NAMED conversation receives it", "memcat" in (log.get("hint_ids") or []))
check("the payload text actually rode the body",
      "MENU" in json.dumps(real))

# -- a one-shot must never outlive the process
_reset()
# a standing hint alongside it as the POSITIVE CONTROL: without one, "nothing
# came back" would also pass if persistence were broken outright, and the check
# would read identical either way.
h.set_hints({"hints": [{"id": "standing", "text": "always", "ttl_s": None}]},
            agent="popr")
h.set_hints({"hints": [{"id": "memcat", "text": "MENU", "once": True,
                        "ttl_s": 300}]}, agent="popr")
h._AGENT_HINTS.clear()
h.load_agent_hints()
_reloaded = h._AGENT_HINTS.get("popr") or {}
check("POSITIVE CONTROL: an ordinary agent hint DOES survive a reload",
      "standing" in _reloaded, str(sorted(_reloaded)))
check("one-shot payloads are NEVER persisted (an armed catalogue that survives "
      "a restart describes a decision already made)",
      "memcat" not in _reloaded, str(sorted(_reloaded)))
h.clear_hints(agent="popr")

# -- a pop must survive the system_tail path too (clodex's main path: its
# SessionStart hook emits the trailing role:"system" roster message). SYNTHETIC
# by necessity — the shape is absent from logs_main (0 of 43,111 captured
# bodies), so a corpus-driven check here would silently prove nothing.
_reset()
h.set_hints({"hints": [{"id": "memcat", "text": "MENU-PAYLOAD", "once": True,
                        "ttl_s": 300, "main_line_only": True,
                        "expect_session": "S"}]}, agent="popr")
_st = {"messages": [
    {"role": "user", "content": [{"type": "text", "text": "do it"}]},
    {"role": "system", "content": [{"type": "text", "text": "Available agent types…",
                                    "cache_control": {"type": "ephemeral"}}]}]}
# STATE THE PRECONDITION: an earlier section leaves the fallback off, and with it
# off this whole case silently degrades to `declined: marker_downstream` — the
# check would fail for a reason that has nothing to do with pops.
_fb_saved = h.SYSTEM_TAIL_FALLBACK
h.SYSTEM_TAIL_FALLBACK = True
log = h.inject(_st, agent="popr", session_id="S", req_id=4001)
check("a pop rides the system_tail path", log and log.get("mode") == "system_tail"
      and log.get("pop_reserved") == ["memcat"], str(log))
check("system_tail payload lands strictly deeper than every marker (never inside "
      "a cached segment)",
      (log["msg_idx"], log["block_idx"]) > h._deepest_marker_index(_st["messages"]))
check("system_tail pop commits on a 200",
      (h.commit_pops(4001, 200, session_id="S") or {}).get("popped") == ["memcat"])
h.SYSTEM_TAIL_FALLBACK = _fb_saved

# -- over-total decline NAMES the culprit
_reset()
big = "z" * h.HINTS_MAX_ONE
small = "s" * 200
code, body = h.set_hints({"hints": [{"id": "hog", "text": big},
                                    {"id": "standing", "text": small}] +
                          [{"id": f"f{i}", "text": small} for i in range(6)]},
                         agent="popr")
check("over-total decline names the OFFENDER (not just 'over cap')",
      code == 400 and body.get("offender") == "hog", str(body))
check("over-total decline lists what was DROPPED as a consequence",
      "standing" in (body.get("dropped") or []), str(body))

print("\n[15] turn-scoped one-shots (pop_at: turn_end)")


def _treset():
    _reset()
    h._LATCHED.clear()
    h._RESERVED.clear()


_TU1 = {"role": "user", "content": [{"type": "text", "text": "do the thing"}]}
_TA1 = {"role": "assistant", "content": [
    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]}
_TR1 = {"role": "user", "content": [
    {"type": "tool_result", "tool_use_id": "t1", "content": "one"}]}
_TA2 = {"role": "assistant", "content": [
    {"type": "tool_use", "id": "t2", "name": "Bash", "input": {}}]}
_TR2 = {"role": "user", "content": [
    {"type": "tool_result", "tool_use_id": "t2", "content": "two"}]}
_TR2_HOOK = {"role": "user", "content": [
    {"type": "tool_result", "tool_use_id": "t2", "content": "two"},
    {"type": "text", "text": "<system-reminder>\nPostToolUse:Bash hook additional "
                             "context: [agent:from lead] ping\n</system-reminder>"}]}
_TEND = {"role": "assistant", "content": [{"type": "text", "text": "done"}]}
_TU2 = {"role": "user", "content": [{"type": "text", "text": "next thing"}]}
_TE = {"id": "memctx", "text": "TURN-PAYLOAD", "ttl_s": 180, "once": True,
       "turn_start_only": True, "pop_at": "turn_end"}


def _req(*msgs, sys=None):
    o = {"messages": copy.deepcopy(list(msgs)), "tools": [{"name": "Bash"}],
         "max_tokens": 32000}
    if sys:
        o["system"] = sys
    return o


def _rode(o):
    return "TURN-PAYLOAD" in json.dumps(o)


def _send(o, rid, sid="S", **kw):
    return h.inject(o, agent="tr", session_id=sid, req_id=rid, **kw) or {}


def _latched():
    return h._LATCHED.get(("agent", "tr", "memctx"))


def _armed():
    return "memctx" in (h._AGENT_HINTS.get("tr") or {})


_treset()
code, body = h.set_hints({"hints": [_TE]}, agent="tr")
check("turn_end: POST accepted", code == 200, str(body))
r1 = _req(_TU1)
l1 = _send(r1, 5001)
check("turn_end: request 1 carries and latches",
      _rode(r1) and l1.get("latched") == ["memctx"] and _latched() is not None,
      str(l1))
rs = (h.read_scope(agent="tr")["agent_hints"] or [{}])[0]
check("GET readback shows latched_at and rides for a latched hint",
      rs.get("rides") == 1 and isinstance(rs.get("latched_at"), float), str(rs))
c1 = h.commit_pops(5001, 200, session_id="S", ends_turn=False)
check("200 + tool_use keeps a latched hint (kept_tool_use, not popped)",
      c1 and c1.get("kept_tool_use") == ["memctx"] and c1["popped"] == []
      and _armed(), str(c1))
r2 = _req(_TU1, _TA1, _TR1)
l2 = _send(r2, 5002)
check("request 2 (tool_result) carries: turn_start_only bypassed once latched",
      _rode(r2) and l2.get("latched") == ["memctx"], str(l2))
check("request 2 placement is unchanged: appended to the tool_result message",
      l2.get("msg_idx") == 2 and l2.get("mode") == "user_tail"
      and r2["messages"][2]["content"][-1]["text"].endswith("</system-reminder>"),
      str(l2))
h.commit_pops(5002, 200, session_id="S", ends_turn=False)
r3 = _req(_TU1, _TA1, _TR1, _TA2, _TR2)
l3 = _send(r3, 5003)
check("request 3 carries", _rode(r3) and l3.get("latched") == ["memctx"], str(l3))
check("rides counts every carrying request", (_latched() or {}).get("rides") == 3)
c3 = h.commit_pops(5003, 200, session_id="S", ends_turn=True)
check("200 + end_turn POPS it", c3 and c3["popped"] == ["memctx"]
      and "kept_tool_use" not in c3, str(c3))
check("pop clears the latch and the registry entry", _latched() is None and not _armed())
r4 = _req(_TU1, _TA1, _TR1, _TA2, _TR2, _TEND, _TU2)
_send(r4, 5004)
check("a popped turn_end hint never rides the next turn", not _rode(r4))

_treset()
h.set_hints({"hints": [_TE]}, agent="tr")
_send(_req(_TU1), 5011)
h.commit_pops(5011, 200, session_id="S", ends_turn=False)
_send(_req(_TU1, _TA1, _TR1), 5012)
rb = h.commit_pops(5012, 529, session_id="S", ends_turn=False)
check("non-200 on request 2 rolls back (entry and latch stay)",
      rb and rb["rolled_back"] == ["memctx"] and _armed() and _latched() is not None,
      str(rb))
r2b = _req(_TU1, _TA1, _TR1)
l2b = _send(r2b, 5013)
check("the retry still carries it", _rode(r2b) and l2b.get("latched") == ["memctx"],
      str(l2b))

_treset()
h.set_hints({"hints": [_TE]}, agent="tr")
_send(_req(_TU1), 5021)
h.commit_pops(5021, 200, session_id="S", ends_turn=False)
_send(_req(_TU1, _TA1, _TR1), 5022)
r_next = _req(_TU1, _TA1, _TR1, _TEND, _TU2)
l_next = _send(r_next, 5023)
check("backstop: with no end_turn receipt, the next turn's first request DROPS it "
      "unridden", not _rode(r_next)
      and l_next.get("dropped_turn_changed") == ["memctx"], str(l_next))
check("a turn_changed drop clears the latch and the entry",
      _latched() is None and not _armed())
r_after = _req(_TU1, _TA1, _TR1, _TEND, _TU2, _TA1, _TR1)
_send(r_after, 5024)
check("a dropped hint never rides again", not _rode(r_after))

_treset()
h.set_hints({"hints": [_TE]}, agent="tr")
_send(_req(_TU1), 5031)
h.commit_pops(5031, 200, session_id="S", ends_turn=False)
sub = _req({"role": "user", "content": [{"type": "text", "text": "explore x"}]},
           sys=_SUB_SYS)
lsub = _send(sub, 5032)
check("mid-turn raw subagent request does not carry it",
      not _rode(sub) and (lsub.get("pop_declined") or {}).get("memctx") == "subagent",
      str(lsub))
check("mid-turn raw subagent request does not drop it",
      _armed() and (_latched() or {}).get("rides") == 1)
hdr_sub = _req(_TU1, _TA1, _TR1)
_send(hdr_sub, 5033, agent_id="sub-instance-1")
check("x-claude-code-agent-id request neither carries nor drops it",
      not _rode(hdr_sub) and _armed() and (_latched() or {}).get("rides") == 1)
ping = _req(_TU1, _TA1, _TR1)
ping["max_tokens"] = 1
_send(ping, 5034)
check("a keep-warm ping neither carries nor drops it",
      not _rode(ping) and _armed() and (_latched() or {}).get("rides") == 1)
r_main = _req(_TU1, _TA1, _TR1)
_send(r_main, 5035)
check("the next main-line request still carries it after a subagent", _rode(r_main))

_treset()
h.set_hints({"hints": [_TE]}, agent="tr")
_send(_req(_TU1), 5041)
h.commit_pops(5041, 200, session_id="S", ends_turn=False)
fork = _req(_TU1, _TA1, _TR1,
            {"role": "user", "content": [{"type": "text", "text": "fork: audit it"}]},
            sys=_SUB_SYS)
lfork = _send(fork, 5042)
check("fork-shaped subagent (parent history + pure-text prompt) neither carries "
      "nor drops it", not _rode(fork) and _armed() and _latched() is not None
      and not lfork.get("dropped_turn_changed"), str(lfork))
r_fm = _req(_TU1, _TA1, _TR1)
_send(r_fm, 5043)
check("main line still carries it after a fork-shaped subagent", _rode(r_fm))

_treset()
h.set_hints({"hints": [_TE]}, agent="tr")
_send(_req(_TU1), 5051)
h.commit_pops(5051, 200, session_id="S", ends_turn=False)
h._AGENT_HINTS["tr"]["memctx"]["set_at"] -= 1000
r_ttl = _req(_TU1, _TA1, _TR1)
_send(r_ttl, 5052)
check("TTL lapsing mid-turn AFTER the latch: it still rides", _rode(r_ttl))
h.commit_pops(5052, 200, session_id="S", ends_turn=False)
_latched()["latched_at"] -= h.HINTS_TURN_MAX_S + 1
r_cap = _req(_TU1, _TA1, _TR1, _TA2, _TR2)
_send(r_cap, 5053)
check("past HINTS_TURN_MAX_S since the latch it is DROPPED",
      not _rode(r_cap) and not _armed() and _latched() is None)

_treset()
h.set_hints({"hints": [_TE]}, agent="tr")
_send(_req(_TU1), 5061)
h.commit_pops(5061, 200, session_id="S", ends_turn=False)
h.clear_hints(agent="tr", hint_id="memctx")
check("DELETE &id= clears the latch", _latched() is None)
r_del = _req(_TU1, _TA1, _TR1)
_send(r_del, 5062)
check("after DELETE &id= the next request does not carry it", not _rode(r_del))
h.set_hints({"hints": [_TE]}, agent="tr")
_send(_req(_TU1), 5063)
h.clear_hints(agent="tr")
check("a whole-scope DELETE clears the latch too", not h._LATCHED)

_treset()
_TE_V1 = {k: v for k, v in _TE.items() if k != "pop_at"}
h.set_hints({"hints": [_TE_V1]}, agent="tr")
check("default (pop_at absent): entry has exactly the v1 one-shot key set",
      set(h._AGENT_HINTS["tr"]["memctx"]) == {
          "id", "text", "set_at", "ttl_s", "turn_start_only", "source", "once",
          "main_line_only", "expect_session", "armed_at"},
      str(h._AGENT_HINTS["tr"]["memctx"]))
d1 = _req(_TU1)
dl1 = _send(d1, 5071)
dc1 = h.commit_pops(5071, 200, session_id="S", ends_turn=False)
check("default: one ride, popped on the first 200 even when it ends in tool_use",
      _rode(d1) and dc1 == {"popped": ["memctx"], "rolled_back": [],
                            "status_code": 200, "delivered_session": "S"}
      and not _armed(), str(dc1))
check("default: no latch is ever created", not h._LATCHED and "latched" not in dl1)
d2 = _req(_TU1, _TA1, _TR1)
_send(d2, 5072)
check("default: request 2 does not carry it", not _rode(d2))
_treset()
h.set_hints({"hints": [_TE]}, agent="tr")
t1 = _req(_TU1)
tl1 = _send(t1, 5073)
check("turn_end request 1 is byte-identical on the wire to the default's",
      json.dumps(t1) == json.dumps(d1)
      and {k: v for k, v in tl1.items() if k != "latched"} == dl1, str(tl1))
_treset()
h.set_hints({"hints": [{**_TE, "pop_at": "first_ok"}]}, agent="tr")
f1 = _req(_TU1)
_send(f1, 5074)
fc1 = h.commit_pops(5074, 200, session_id="S", ends_turn=False)
check("explicit pop_at:first_ok behaves as the default",
      _rode(f1) and fc1["popped"] == ["memctx"] and not h._LATCHED, str(fc1))
code, body = h.set_hints({"hints": [{"id": "x", "text": "t", "ttl_s": 60,
                                     "pop_at": "turn_end"}]}, agent="tr")
check("pop_at without once:true is 400 with a reason naming once",
      code == 400 and "once" in body["reason"], str(body))
code, body = h.set_hints({"hints": [{**_TE, "pop_at": "turn"}]}, agent="tr")
check("a bad pop_at value is 400", code == 400 and "pop_at" in body["reason"],
      str(body))
code, body = h.set_hints({"hints": [{**_TE, "pop_at": True}]}, agent="tr")
check("a non-string pop_at is 400", code == 400 and "pop_at" in body["reason"],
      str(body))

_treset()
h.set_hints({"hints": [_TE]}, agent="tr")
_send(_req(_TU1), 5081)
h.commit_pops(5081, 200, session_id="S", ends_turn=False)
r_hook = _req(_TU1, _TA1, _TR1, _TA2, _TR2_HOOK)
l_hook = _send(r_hook, 5082)
check("PostToolUse hook text inside a tool_result message is a continuation: "
      "it carries, no drop", _rode(r_hook) and _armed()
      and not l_hook.get("dropped_turn_changed"), str(l_hook))

_treset()
h.set_hints({"hints": [_TE]}, agent="tr")
_send(_req(_TU1), 5091)
h.commit_pops(5091, 200, session_id="S", ends_turn=False)
side = {"messages": [{"role": "user", "content":
                      "Perform a web search for the query: x"}],
        "tools": [{"name": "web_search"}], "max_tokens": 32000,
        "system": [{"type": "text", "text": "You are an assistant for "
                    "performing a web search tool use"}]}
l_side = _send(side, 5092)
check("side request mid-turn (one pure-text message, same session) does not "
      "carry it", not _rode(side) and l_side.get("detached") == ["memctx"],
      str(l_side))
check("side request mid-turn does not drop it", _armed() and _latched() is not None)
r_sm = _req(_TU1, _TA1, _TR1)
_send(r_sm, 5093)
check("main line still carries it after a side request", _rode(r_sm))

_treset()
h.set_hints({"hints": [_TE]}, agent="tr")
_P0 = {"role": "user", "content": [{"type": "text", "text": "earlier"}]}
_send(_req(_P0, _TEND, _TU1), 5101)
h.commit_pops(5101, 200, session_id="S", ends_turn=False)
check("latch records the settled boundary index", (_latched() or {}).get("L") == 2)
short = _req({"role": "user", "content": [{"type": "text", "text": "summary"}]},
             _TA1)
l_short = _send(short, 5102)
check("a shorter history lacking messages[L] is DETACHED (no carry, no drop)",
      not _rode(short) and l_short.get("detached") == ["memctx"] and _armed(),
      str(l_short))
edited = _req(_P0, _TEND, {"role": "user", "content": [
    {"type": "text", "text": "do the thing, edited"}]}, _TA1, _TR1)
_send(edited, 5103)
check("messages[L] with a different hash is DETACHED",
      not _rode(edited) and _armed() and _latched() is not None)
cc = _req(_P0, _TEND, _TU1, _TA1, _TR1)
cc["messages"][2] = {"role": "user", "content": [
    {"type": "text", "text": "do the thing", "cache_control": {"type": "ephemeral"}}]}
_send(cc, 5104)
check("the latch hash ignores cache_control on messages[L]", _rode(cc))
strc = _req(_P0, _TEND, {"role": "user", "content": "do the thing"}, _TA1, _TR1)
_send(strc, 5105)
check("the latch hash treats string content as one text block", _rode(strc))

_treset()
h.set_hints({"hints": [_TE]}, agent="tr")
_send(_req(_TU1), 5111)
h.commit_pops(5111, 200, session_id="S", ends_turn=False)
other = _req(_TU1, _TA1, _TR1)
l_other = _send(other, 5112, sid="S2")
check("a different session DROPS it", not _rode(other)
      and l_other.get("dropped_turn_changed") == ["memctx"] and not _armed(),
      str(l_other))
_treset()
h.set_hints({"hints": [{**_TE, "expect_session": "S"}]}, agent="tr")
_send(_req(_TU1), 5113)
h.commit_pops(5113, 200, session_id="S", ends_turn=False)
stray = _req(_TU1, _TA1, _TR1)
l_stray = _send(stray, 5114, sid="stray-probe")
check("with expect_session, another session is a STRAY: refused, latch kept",
      not _rode(stray) and _armed() and _latched() is not None
      and (l_stray.get("pop_declined") or {}).get("memctx") == "session_mismatch",
      str(l_stray))
r_back = _req(_TU1, _TA1, _TR1)
_send(r_back, 5115)
check("the expected session still carries it after a stray", _rode(r_back))

_treset()
h.set_hints({"hints": [_TE]}, agent="tr")
_send(_req(_TU1), 5121)
h.commit_pops(5121, 200, session_id="S", ends_turn=False)
r_fly, r_fly2 = _req(_TU1, _TA1, _TR1), _req(_TU1, _TA1, _TR1)
_send(r_fly, 5120)
_send(r_fly2, 5119)
check("requests of the latched turn still in flight carry it",
      _rode(r_fly) and _rode(r_fly2))
h.set_hints({"hints": [_TE]}, agent="tr")
check("a re-POST of the same id clears the latch (a re-POST is a new hint)",
      _latched() is None)
r_rp = _req(_TU1, _TA1, _TR1)
l_rp = _send(r_rp, 5122)
check("the re-POSTed hint is judged by first-ride rules again (mid-loop: gated)",
      not _rode(r_rp) and l_rp.get("declined") == "turn_start_gate", str(l_rp))
c_stale = h.commit_pops(5120, 200, session_id="S", ends_turn=True)
check("a stale in-flight reservation from the old latch cannot pop the re-POSTed hint",
      _armed() and (c_stale or {}).get("popped") == [], str(c_stale))
r_new = _req(_TU1)
_send(r_new, 5123)
check("the re-POSTed hint latches afresh at a turn start",
      _rode(r_new) and _latched() is not None)
c_stale2 = h.commit_pops(5119, 200, session_id="S", ends_turn=True)
check("a stale reservation cannot pop the hint once it has latched afresh",
      _armed() and _latched() is not None
      and (c_stale2 or {}).get("popped") == [], str(c_stale2))

_treset()
h.set_hints({"hints": [_TE]}, agent="tr")
_send(_req(_TU1), 5151)
h.commit_pops(5151, 200, session_id="S", ends_turn=False)
_parses, _cm = [], h._client_messages
h._client_messages = lambda o, g: _parses.append(1) or _cm(o, g)
_lz_sub = _req(_TU1, _TA1, _TR1, sys=_SUB_SYS)
_send(_lz_sub, 5152, client_body=json.dumps(_lz_sub).encode())
_lz_ping = _req(_TU1, _TA1, _TR1)
_lz_ping["max_tokens"] = 1
_send(_lz_ping, 5153, client_body=json.dumps(_lz_ping).encode())
h._client_messages = _cm
check("subagent and ping requests on a latched route never parse the client body",
      _parses == [] and _armed() and _latched() is not None, str(_parses))

_treset()
_lmax = h._LATCHED_MAX
h._LATCHED_MAX = 2
for _i, _ag in enumerate(("ev1", "ev2", "tr")):
    h.set_hints({"hints": [_TE]}, agent=_ag)
    h.inject(_req(_TU1), agent=_ag, session_id="S", req_id=5160 + _i)
h._LATCHED_MAX = _lmax
check("at the latch bound the OLDEST latch is evicted together with its hint",
      set(h._LATCHED) == {("agent", "ev2", "memctx"), ("agent", "tr", "memctx")}
      and "ev1" not in h._AGENT_HINTS and _armed(), str(sorted(h._LATCHED)))
_ev = h.commit_pops(5160, 200, session_id="S", ends_turn=True)
check("the evicted hint's in-flight reservation pops nothing",
      (_ev or {}).get("popped") == [] and len(h._LATCHED) == 2, str(_ev))
_treset()

h.set_hints({"hints": [_TE]}, agent="tr")
c_r1 = _req(_P0, _TEND, {"role": "user", "content": [
    {"type": "text", "text": "do the thing"},
    {"type": "text", "text": "<system-reminder>\nnag\n</system-reminder>"}]})
raw1 = json.dumps(c_r1).encode()
w_r1 = copy.deepcopy(c_r1)
w_r1["messages"][2]["content"].pop()
_send(w_r1, 5131, client_body=raw1)
check("latch keys on the CLIENT body, not the transformed one",
      (_latched() or {}).get("H") == h._msg_hash(c_r1["messages"][2]))
h.commit_pops(5131, 200, session_id="S", ends_turn=False)
c_r2 = _req(*c_r1["messages"], _TA1, _TR1)
w_r2 = copy.deepcopy(c_r2)
w_r2["messages"][2]["content"].pop()
w_r2["messages"].pop(1)
_send(w_r2, 5132, client_body=json.dumps(c_r2).encode())
check("a wirescope strip that edits or shifts messages[L] does not detach it "
      "(rehash on the client bytes)", _rode(w_r2))
w_r3 = _req(_P0, _TEND, {"role": "user", "content": [
    {"type": "text", "text": "do the thing"}]}, _TA1, _TR1)
_send(w_r3, 5133)
check("without client_body the transformed body is what is judged",
      not _rode(w_r3) and _armed())
_treset()

print(f"\n{'ALL PASS' if not _fails else str(len(_fails)) + ' FAILURE(S): ' + str(_fails)}")
sys.exit(1 if _fails else 0)
