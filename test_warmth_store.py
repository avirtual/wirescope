"""Regression checks for the SQLite warmth store + TWO-STATE gates (2026-06-09).

Covers exactly the cases the live A/B can't cheaply reach:
  * warm declines compact-strip; lapsed ('cold') AND never-seen ('absent') strip
    — including the over-the-sweep-horizon case the old in-memory sweeper broke
  * receipt discipline (zero-usage responses never stamp)
  * the housekeeping purge never changes a gate decision (predicate-only expiry)
  * durability: warmth survives a simulated proxy restart (fresh connection)
  * pricing: longest-prefix match, fable/opus-4.5+ rates, unpriced accounting

Run: python3 test_warmth_store.py   (uses throwaway tmp dirs; no live ports)
"""
import datetime
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time

os.environ["LOG_DIR"] = tempfile.mkdtemp(prefix="warmthtest_logs_")
os.environ["WARMTH_DB"] = os.path.join(
    tempfile.mkdtemp(prefix="warmthtest_db_"), "warmth.sqlite")
os.environ["WARMTH_LEDGER"] = "1"
os.environ["STRIP_COMPACT_CACHE"] = "1"
os.environ.pop("STRIP_COMPACT_FORCE", None)

import logproxy as lp  # noqa: E402  (env must be set before import)

FAILS = []


def check(name, cond):
    print(("PASS  " if cond else "FAIL  ") + name)
    if not cond:
        FAILS.append(name)


def msg(role, text):
    return {"role": role, "content": [{"type": "text", "text": text}]}


# >=2 anchors from _COMPACT_ANCHORS so _is_compact_request fires
COMPACT_PROMPT = (
    "Please create a detailed summary of the conversation so far. "
    "wrap your analysis in <analysis> tags, producing an <analysis> block "
    "followed by a <summary> block.")


def compact_obj(sid=None):
    o = {"model": "claude-fable-5",
         "system": [{"type": "text", "text": "You are Claude Code, a CLI."}],
         "messages": [
             msg("user", "please do the thing " * 50),
             msg("assistant", "did the thing " * 80),
             {"role": "user", "content": [{"type": "text", "text": COMPACT_PROMPT,
                                           "cache_control": {"type": "ephemeral"}}]},
         ]}
    if sid:
        o["metadata"] = {"user_id": json.dumps({"session_id": sid})}
    return o


# --- two-state basics --------------------------------------------------------
check("never-seen hash reads 'absent'", lp.warmth_state("ab" * 20) == "absent")

obj = compact_obj()
h_hist = lp._prefix_hashes(obj)[2]          # the history prefix a compact reuses
turn = {**obj, "messages": obj["messages"][:2]}

rec0 = lp._record_warmth(turn, {"cache_creation_input_tokens": 0,
                                "cache_read_input_tokens": 0})
check("zero-usage response is NOT stamped (receipt discipline)", rec0 is None)
check("still absent after declined stamp", lp.warmth_state(h_hist) == "absent")

rec = lp._record_warmth(turn, {"cache_creation_input_tokens": 1234,
                               "cache_read_input_tokens": 0})
check("confirmed response stamps the history prefix",
      rec is not None and rec["hash"] == h_hist)
check("stamped prefix reads 'warm'", lp.warmth_state(h_hist) == "warm")

# --- compact gate: RETIRED 2026-09-02 (hard-off, env flag ignored) ------------
# Measured net -$42/14d on the live corpus (60 false-cold : 27 true-cold); see the
# header comment above STRIP_COMPACT_CACHE in transforms.py. The depth-scan still
# works (kept for the harness), but the SERVER GATE must return None on EVERY
# state -- warm, cold, absent -- and regardless of STRIP_COMPACT_CACHE=1 in env.
st, hh, d = lp._compact_history_warmth(obj)
check("depth-scan still finds the warm history prefix (harness)",
      (st, hh, d) == ("warm", h_hist, 2))
check("STRIP_COMPACT_CACHE is hard-off even with the env flag set",
      lp.transforms.STRIP_COMPACT_CACHE is False
      and lp.transforms._STRIP_COMPACT_CACHE_ENV is True)
check("retired: WARM compact -> None (no log, no mutation)",
      lp._strip_compact_cache(compact_obj()) is None)

con = lp.store.db()
with lp.store.LOCK:
    con.execute("UPDATE warmth SET expires_at=? WHERE hash=?",
                (time.time() - 30, h_hist))
    con.commit()
check("lapsed row reads 'cold'", lp.warmth_state(h_hist) == "cold")
_co = compact_obj()
check("retired: COLD compact -> None, marker untouched",
      lp._strip_compact_cache(_co) is None
      and _co["messages"][-1]["content"][0].get("cache_control") is not None)

with lp.store.LOCK:
    con.execute("DELETE FROM warmth")
    con.commit()
check("purged row reads 'absent'", lp.warmth_state(h_hist) == "absent")
check("retired: ABSENT compact -> None",
      lp._strip_compact_cache(compact_obj()) is None)

# even a forced-on experiment override no longer strips on the server path
os.environ["STRIP_COMPACT_FORCE"] = "1"
check("retired: STRIP_COMPACT_FORCE=1 cannot re-enable the strip",
      lp._strip_compact_cache(compact_obj()) is None)
os.environ.pop("STRIP_COMPACT_FORCE", None)

# --- session head index + /_end + durability ----------------------------------
sobj = compact_obj(sid="sess-test-1")
turn_s = {**sobj, "messages": sobj["messages"][:2]}
lp._record_warmth(turn_s, {"cache_read_input_tokens": 999})
q = lp.warmth_query(session="sess-test-1")
check("warmth_query resolves session -> head -> warm",
      q["found"] and q["warm"] and q["remaining_s"] > 0)

# simulated proxy restart: a brand-new connection sees the same warmth
con2 = sqlite3.connect(os.environ["WARMTH_DB"])
n_rows = con2.execute("SELECT COUNT(*) FROM warmth").fetchone()[0]
n_heads = con2.execute("SELECT COUNT(*) FROM session_head").fetchone()[0]
con2.close()
check("warmth survives a restart (fresh connection sees rows)",
      n_rows >= 1 and n_heads == 1)

# --- cold-resume counter -------------------------------------------------------
# DISTINCT content so this session's content-addressed warmth rows don't collide
# with any sibling's (the /_end fork-shared check above relies on its row staying
# warm). Each entry advances this session's head to a distinct prefix.
cr = {"model": "claude-fable-5",
      "system": [{"type": "text", "text": "You are Claude Code, a CLI."}],
      "messages": [msg("user", "cold-resume probe alpha " * 20),
                   msg("assistant", "cold-resume reply " * 20),
                   msg("user", "cold-resume probe gamma " * 20)],
      "metadata": {"user_id": json.dumps({"session_id": "sess-cr-1"})}}
cr_t1 = {**cr, "messages": cr["messages"][:1]}
cr_t2 = {**cr, "messages": cr["messages"][:2]}
cr_t3 = {**cr, "messages": cr["messages"][:3]}

# Receipt sizes below are REALISTIC (tens of thousands of tokens), not the toy
# 100/200 they used to be. The bust test is now "did the matched prefix shrink by
# more than one cacheable block (1024)", so a fixture whose whole prefix is 100
# tokens cannot express a bust at all — it is smaller than the minimum cacheable
# unit. The lapse cases below therefore SHRINK cache_read the way a real lapse
# does (a big warm read, then a collapse to near-nothing).

# Turn 1: a session's FIRST turn is an initial cold start, NOT a resume.
r1 = lp._record_warmth(cr_t1, {"cache_creation_input_tokens": 40_000})
check("first turn is not counted as a resume",
      r1["cold_resume"] is False and r1["cold_resumes"] == 0
      and lp.cold_resumes("sess-cr-1") == 0)

# Turn 2: prior head still warm (active session) -> no resume.
r2 = lp._record_warmth(cr_t2, {"cache_read_input_tokens": 40_000})
check("a turn on a still-warm prior head is not a resume",
      r2["cold_resume"] is False and lp.cold_resumes("sess-cr-1") == 0)

# Lapse this session's CURRENT head, then take a turn -> prior head is cold ->
# resume #1. (Scope the lapse to this head hash so sibling sessions' rows, which
# later checks rely on, stay warm. Resolve the hash BEFORE taking the lock —
# _session_head_hash acquires it and store.LOCK is non-reentrant.)
_cr_head = lp.warmth._session_head_hash("sess-cr-1")
with lp.store.LOCK:
    con.execute("UPDATE warmth SET expires_at=? WHERE hash=?",
                (time.time() - 30, _cr_head))
    con.commit()
r3 = lp._record_warmth(cr_t3, {"cache_creation_input_tokens": 40_000,
                               "cache_read_input_tokens": 500})
check("a turn on a lapsed prior head counts as a cold resume",
      r3["cold_resume"] is True and r3["cold_resumes"] == 1
      and lp.cold_resumes("sess-cr-1") == 1)
# the same lapse is ALSO a real bust of class `lapse` (byte-identical prefix,
# cache went cold — the bust classifier subsumes the old cold-resume notion).
check("a cold resume is classified as a `lapse` bust",
      r3["bust_class"] == "lapse")

# A WARM turn on the head the lapse just re-wrote. Real traffic always has one
# before a second lapse can happen — the lapse re-wrote 40k, so the next request
# reads that 40k back — and the bust test needs it: two lapse receipts back to
# back would BOTH read ~500, and a read that does not shrink is not a bust. The
# turn is also a genuine assertion (a warm turn between two lapses must not be
# counted as a resume), not just fixture plumbing.
cr_t3b = {**cr, "messages": cr["messages"] + [msg("user", "warm again " * 10)]}
r3b = lp._record_warmth(cr_t3b, {"cache_read_input_tokens": 40_500})
check("a warm turn after a lapse is not itself a resume or a bust",
      r3b["cold_resume"] is False and r3b["bust_class"] is None
      and lp.cold_resumes("sess-cr-1") == 1)

# Lapse again with a fresh, longer prefix -> resume #2 (counter accumulates).
cr_t4 = {**cr, "messages": cr["messages"] + [msg("user", "more " * 10)]}
_cr_head = lp.warmth._session_head_hash("sess-cr-1")
with lp.store.LOCK:
    con.execute("UPDATE warmth SET expires_at=? WHERE hash=?",
                (time.time() - 30, _cr_head))
    con.commit()
r4 = lp._record_warmth(cr_t4, {"cache_creation_input_tokens": 40_000,
                               "cache_read_input_tokens": 500})
check("the cold-resume counter accumulates across lapses",
      r4["cold_resumes"] == 2 and lp.cold_resumes("sess-cr-1") == 2)

check("cold_resumes() is 0 for an unknown session (no fiction)",
      lp.cold_resumes("sess-cr-ghost") == 0)

# /_status carries the per-session real-bust rollup (supersedes cold_resumes:
# two lapses here -> busts.by_class.lapse == 2, each tagged fault=environment).
lp._upsert_session_meta("sess-cr-1", cwd="/tmp/cr", model="claude-fable-5")
_cr_snap = [s for s in lp._status_snapshot(session="sess-cr-1")["sessions"]
            if s["session_id"] == "sess-cr-1"]
check("status snapshot exposes the bust rollup (lapse x2), not cold_resumes",
      len(_cr_snap) == 1 and "cold_resumes" not in _cr_snap[0]
      and _cr_snap[0]["busts"]["by_class"]["lapse"] == 2
      and _cr_snap[0]["busts"]["total"] == 2
      and _cr_snap[0]["busts"]["actionable"] == 0)
check("bust rollup folds fault/fix_hint into each class for the consumer",
      _cr_snap[0]["busts"]["classes"][0]["fault"] == "environment"
      and "keep-warm" in _cr_snap[0]["busts"]["classes"][0]["fix_hint"]
      and _cr_snap[0]["busts"]["last_bust"]["class"] == "lapse")

# --- deploy-tax attribution: a bust that STRADDLES a proxy restart -------------
# A content bust on the first main-line turn after the proxy booted (its prior
# head was written by the PREVIOUS process, updated_at < core._START_TS) is the
# one-time deploy/vendor-bump re-cache, not an in-session regression. It's a
# permanent on-disk fact, so without attribution it amber-flags the session for
# life on every upgrade. session_bust.{class}_restart counts it separately so a
# glance-level chip gates on actionable_excl_restart (0 => calm).
rst = {"model": "claude-fable-5",
       "system": [{"type": "text", "text": "You are Claude Code, deploy-tax v1."}],
       "messages": [msg("user", "deploy-tax probe alpha " * 20),
                    msg("assistant", "deploy-tax reply " * 20),
                    msg("user", "deploy-tax probe gamma " * 20)],
       "metadata": {"user_id": json.dumps({"session_id": "sess-deploy-1"})}}
# Turn 1: establish the head (initial cold start, no bust).
# (Realistic sizes, as above: a system swap must SHRINK the matched prefix for
# the receipt to show a bust — the whole system[] block is upstream of the
# history, so losing it collapses the read to ~nothing.)
lp._record_warmth({**rst, "messages": rst["messages"][:1]},
                  {"cache_creation_input_tokens": 30_000})
# Simulate a restart: bump _START_TS past the head we just wrote, so the next
# turn's prior head reads as "written by a previous process".
_saved_start = lp.core._START_TS
lp.core._START_TS = time.time() + 100
# Turn 2: CHANGE the system prompt (a deploy would) -> a `system` content bust,
# and it straddles the (simulated) restart.
rst_v2 = {**rst, "system": [{"type": "text",
                             "text": "You are Claude Code, deploy-tax v2 CHANGED."}],
          "messages": rst["messages"][:2]}
r_dep = lp._record_warmth(rst_v2, {"cache_creation_input_tokens": 30_000,
                                   "cache_read_input_tokens": 10})
lp.core._START_TS = _saved_start          # restore before anything else runs
check("a system bust straddling a restart is classified `system`",
      r_dep["bust_class"] == "system")
lp._upsert_session_meta("sess-deploy-1", cwd="/tmp/dep", model="claude-fable-5")
_dep = [s for s in lp._status_snapshot(session="sess-deploy-1")["sessions"]
        if s["session_id"] == "sess-deploy-1"][0]["busts"]
check("the deploy-tax bust is attributed to restart_between, not left actionable",
      _dep["by_class"]["system"] == 1 and _dep["by_restart"]["system"] == 1
      and _dep["actionable"] == 1              # legacy field still counts it
      and _dep["actionable_excl_restart"] == 0)  # ...the deploy-aware one doesn't
_dep_sys = next(c for c in _dep["classes"] if c["class"] == "system")
check("per-class restart_between rides classes[] for the chip's count>restart gate",
      _dep_sys["count"] == 1 and _dep_sys["restart_between"] == 1
      and _dep_sys["fault"] == "content")
# A warm turn on the head turn 2 re-wrote, before the next swap: the bust test
# compares against the PRIOR receipt, and two busted receipts back to back both
# read ~0, so without the recovery turn in between the second swap has nothing
# to have shrunk FROM. Real traffic always has it (the re-write is read back on
# the following request).
lp._record_warmth(rst_v2, {"cache_read_input_tokens": 30_000})
# Turn 3: a REAL in-session system bust (no restart) -> count exceeds restart,
# so actionable_excl_restart goes positive = the chip should light up.
rst_v3 = {**rst, "system": [{"type": "text",
                             "text": "You are Claude Code, deploy-tax v3 midswap."}],
          "messages": rst["messages"][:2]}
lp._record_warmth(rst_v3, {"cache_creation_input_tokens": 30_000,
                           "cache_read_input_tokens": 10})
_dep2 = [s for s in lp._status_snapshot(session="sess-deploy-1")["sessions"]
         if s["session_id"] == "sess-deploy-1"][0]["busts"]
check("a real (non-restart) content bust lifts actionable_excl_restart above 0",
      _dep2["by_class"]["system"] == 2 and _dep2["by_restart"]["system"] == 1
      and _dep2["actionable_excl_restart"] == 1)

# ---- WHY a system bust fired ----------------------------------------------
# The `system` hint used to assert "often a mid-session /model swap leaving a
# stale prompt; pin the model/prompt" on EVERY system bust, while session_head
# stored no model at all — so the classifier could not have checked, even in
# principle. clodex hit two real events where the model was identical and went
# hunting a swap that never happened. These checks pin that a reason is only ever
# emitted from something OBSERVED to differ.
_bh = "x-anthropic-billing-header: cc_version={v}; cc_entrypoint=cli;"


def _rsn(prior_model, cur_model, prior_v, cur_v, sid):
    """Two turns differing only as specified -> the last bust's reason dict."""
    base = {"metadata": {"user_id": json.dumps({"session_id": sid})},
            "messages": [msg("user", "reason probe " * 40),
                         msg("assistant", "reason reply " * 40),
                         msg("user", "reason probe two " * 40)]}
    t1 = {**base, "model": prior_model,
          "system": [{"type": "text", "text": _bh.format(v=prior_v)},
                     {"type": "text", "text": "You are Claude Code. " * 30}],
          "messages": base["messages"][:1]}
    lp._record_warmth(t1, {"cache_creation_input_tokens": 30_000})
    t2 = {**base, "model": cur_model,
          "system": [{"type": "text", "text": _bh.format(v=cur_v)},
                     # CHANGED prose -> the system hash moves -> a system bust
                     {"type": "text", "text": "You are Claude Code, edited. " * 30}],
          "messages": base["messages"][:2]}
    lp._record_warmth(t2, {"cache_creation_input_tokens": 30_000,
                           "cache_read_input_tokens": 10})
    # the snapshot only lists sessions it has identity for
    lp._upsert_session_meta(sid, cwd="/tmp/reason", model=cur_model)
    s = [x for x in lp._status_snapshot(session=sid)["sessions"]
         if x["session_id"] == sid][0]
    return s["busts"]["last_bust"]


_r_swap = _rsn("claude-opus-5", "claude-sonnet-5", "2.1.269.c93", "2.1.269.c93",
               "sess-reason-swap")
check("system bust: a real model swap is named as one, with both values",
      _r_swap["reason"] == "model_swap"
      and _r_swap["reason_was"] == "claude-opus-5"
      and _r_swap["reason_now"] == "claude-sonnet-5"
      and "pin the model" in _r_swap["fix_hint"])

_r_up = _rsn("claude-opus-5", "claude-opus-5", "2.1.269.c93", "2.1.270.a11",
             "sess-reason-upgrade")
check("system bust: same model, new CLI build -> cli_upgrade, not a model swap",
      _r_up["reason"] == "cli_upgrade"
      and _r_up["reason_was"] == "2.1.269" and _r_up["reason_now"] == "2.1.270"
      and "/model" not in _r_up["fix_hint"])

# THE REGRESSION clodex actually hit: same model, same build, the CLI edited its
# own prompt. This is the case that used to say "/model swap".
_r_pc = _rsn("claude-opus-5", "claude-opus-5", "2.1.269.c93", "2.1.269.c93",
             "sess-reason-prompt")
check("system bust: same model AND build -> client_prompt_change, never /model",
      _r_pc["reason"] == "client_prompt_change"
      and "/model" not in _r_pc["fix_hint"]
      and "swap" not in _r_pc["fix_hint"])

# The hex build tag is PER-PROCESS, not per-release: measured 300/300 live
# sessions change the FULL string within one session while only 3/300 change the
# x.y.z base. Comparing raw strings would report a CLI upgrade on essentially
# every session, so _cc_version keeps three components. Without this, the check
# above would report cli_upgrade instead of client_prompt_change.
_r_hex = _rsn("claude-opus-5", "claude-opus-5", "2.1.269.c93", "2.1.269.e81",
              "sess-reason-hexonly")
check("system bust: a per-process build-tag change is NOT a CLI upgrade",
      _r_hex["reason"] == "client_prompt_change")

check("cc_version keeps the release, drops the per-process build tag",
      lp.warmth._cc_version(
          {"system": [{"type": "text",
                       "text": _bh.format(v="2.1.269.c93")}]}) == "2.1.269"
      # absent header (codex body, --system-prompt-file harness) = cannot say
      and lp.warmth._cc_version({"system": None}) is None
      and lp.warmth._cc_version(
          {"system": [{"type": "text", "text": "You are Claude Code."}]}) is None)

# Evidence missing must DECLINE, not fall through to a guess — the whole defect
# being fixed was a cause asserted without evidence.
check("system bust: unknown model/version declines to name a cause",
      lp.warmth._system_bust_reason(None, "claude-opus-5", None, "2.1.269") is None
      and lp.warmth._system_bust_reason("claude-opus-5", None, "2.1.269", None) is None)

# PRECEDENCE, when a turn carries BOTH a model swap and a CLI upgrade (a seat
# restarted onto a new build AND a different model — the realistic way this
# happens). model_swap must win: it is the one an operator can act on in-session
# by pinning the model, while a CLI upgrade self-heals. Mutation-proven — with
# the two tests reordered, every OTHER check in this block still passes, so
# without this one the precedence is unpinned and free to silently invert.
check("system bust: a simultaneous model swap and CLI upgrade reports the swap",
      lp.warmth._system_bust_reason(
          "claude-opus-5", "claude-sonnet-5", "2.1.269", "2.1.270")
      == ("model_swap", "claude-opus-5", "claude-sonnet-5"))

# clodex's ask: name the block by ordinal + size delta, so an operator does not
# have to open the request JSON to find what moved.
check("system bust: the changed block is named by ordinal and char delta",
      lp.warmth._sys_block_delta("[[0,5000],[2,900]]", "[[0,4093],[2,900]]")
      == (0, -907)
      # ambiguous (two blocks moved) -> no locator rather than a wrong one
      and lp.warmth._sys_block_delta("[[0,5000],[2,900]]",
                                     "[[0,4093],[2,800]]") is None
      # reshaped array -> no locator (the ordinals no longer line up)
      and lp.warmth._sys_block_delta("[[0,5000]]", "[[0,5000],[1,10]]") is None)
check("block sizes exclude the billing header (it moves every turn)",
      json.loads(lp.warmth._sys_block_sizes(
          {"system": [{"type": "text", "text": _bh.format(v="2.1.269.c93")},
                      {"type": "text", "text": "abc"}]})) == [[1, 3]])

# /_end = a MARKER since 2026-06-11, not a delete: one-shot `claude -p` runs
# fire SessionEnd the instant their answer lands; the debug state must survive.
e = lp._end_session("sess-test-1", reason="clear")
check("/_end marks the session ended (resumable fact, not a delete)",
      e["ended"] is True and lp._ENDED["sess-test-1"]["reason"] == "clear")
check("warmth query still resolves after /_end (head retained)",
      lp.warmth_query(session="sess-test-1")["found"] is True)
check("the anonymous warmth row outlives /_end (fork-shared)",
      lp.warmth_state(lp._prefix_hashes(sobj)[2]) == "warm")
check("/_end on a session the proxy never saw invents nothing",
      lp._end_session("sess-ghost-1")["ended"] is False
      and "sess-ghost-1" not in lp._ENDED)
# a live turn on an ended session = resume -> the marker clears
lp._clear_session_ended("sess-test-1")
check("live turn clears the ended marker", "sess-test-1" not in lp._ENDED)

# --- leading-breakpoint segments (display-grade; 2026-06-12) -------------------
# Both markers live in system[] (the wire never marks tools[]): marker 1 caches
# tools + the "You are Claude" preamble, marker 2 adds the full system prompt.
# Content-addressed so sessions with byte-identical layouts share rows; a
# sibling's traffic keeps them warm after this session's own message tail
# lapses. Eye candy — no gate reads these.

def seg_obj(sid, question, ttl="1h", tool_desc="edit a file",
            with_billing_block=False):
    cc = ({"type": "ephemeral", "ttl": "1h"} if ttl == "1h"
          else {"type": "ephemeral"})
    # real shape: marker 1 on the preamble block, marker 2 on the system prompt
    sysb = [{"type": "text", "text": "You are Claude Code, a CLI.",
             "cache_control": dict(cc)},
            {"type": "text", "text": "# Environment\ncwd: /tmp",
             "cache_control": dict(cc)}]
    if with_billing_block:
        sysb.insert(0, {"type": "text",
                        "text": "x-anthropic-billing-header: cch=42"})
    return {"model": "claude-fable-5",
            "metadata": {"user_id": json.dumps({"session_id": sid})},
            "tools": [{"name": "Read", "description": "read a file",
                       "input_schema": {"type": "object"}},
                      {"name": "Edit", "description": tool_desc,
                       "input_schema": {"type": "object"}}],
            "system": sysb,
            "messages": [msg("user", question),
                         {"role": "user", "content": [
                             {"type": "text", "text": "go",
                              "cache_control": dict(cc)}]}]}

sa, sb = seg_obj("seg-A", "build the thing " * 60), seg_obj("seg-B", "fix the bug " * 60)
ga, gb = lp._segment_hashes(sa), lp._segment_hashes(sb)
check("identical layouts -> identical segment hashes (the sharing claim)",
      ga["tools"]["hash"] == gb["tools"]["hash"]
      and ga["system"]["hash"] == gb["system"]["hash"])
check("…while their message-tail prefixes differ",
      lp._prefix_hash(sa, 2) != lp._prefix_hash(sb, 2))
check("segment ttl read from its own marker",
      ga["tools"]["ttl"] == 3600
      and lp._segment_hashes(seg_obj("x", "q", ttl="5m"))["tools"]["ttl"] == 300)
check("marker ttl is an attribute, not identity (5m and 1h hash the same)",
      lp._segment_hashes(seg_obj("x", "q", ttl="5m"))["tools"]["hash"]
      == ga["tools"]["hash"])
check("a changed tool description changes BOTH segment hashes (byte-exact)",
      lp._segment_hashes(seg_obj("x", "q", tool_desc="edit a FILE"))["tools"]["hash"]
      != ga["tools"]["hash"]
      and lp._segment_hashes(seg_obj("x", "q", tool_desc="edit a FILE"))["system"]["hash"]
      != ga["system"]["hash"])
check("billing-header block excluded from the system segment (out-of-band)",
      lp._segment_hashes(seg_obj("x", "q", with_billing_block=True))["system"]["hash"]
      == ga["system"]["hash"])
check("tools segment (tools+preamble) differs from system segment (+system prompt)",
      ga["tools"]["hash"] != ga["system"]["hash"])
check("single system marker -> only the 'system' segment (can't separate the two)",
      "tools" not in lp._segment_hashes(
          {"model": "m", "tools": [],
           "system": [{"type": "text", "text": "all in one",
                       "cache_control": {"type": "ephemeral"}}]}))
check("no markers -> no segments", lp._segment_hashes(compact_obj()) == {})

lp._record_warmth(sa, {"cache_creation_input_tokens": 5000})
wsa = lp.warmth_segments("seg-A")
check("a confirmed turn stamps the segment rows warm",
      wsa is not None and wsa["tools"]["state"] == "warm"
      and wsa["system"]["state"] == "warm"
      and wsa["tools"]["hash"] == ga["tools"]["hash"])

# the eye-candy scenario itself: lapse EVERYTHING seg-A stamped, then let the
# sibling seg-B (same layout, different conversation) take a turn — seg-A's
# segments must read warm again off the shared rows while its own head is cold
con = lp.store.db()
with lp.store.LOCK:
    con.execute("UPDATE warmth SET expires_at=?", (time.time() - 30,))
    con.commit()
lp._record_warmth(sb, {"cache_read_input_tokens": 4000})
wsa = lp.warmth_segments("seg-A")
check("sibling traffic re-warms the shared segments…",
      wsa["tools"]["state"] == "warm" and wsa["system"]["state"] == "warm")
check("…while seg-A's own message tail stays cold (the display this buys)",
      lp.warmth_query(session="seg-A")["warm"] is False)
check("unknown session -> None (no row, no fiction)",
      lp.warmth_segments("seg-ghost") is None)

# /_status carries the readout
lp._upsert_session_meta("seg-A", cwd="/tmp/seg", model="claude-fable-5")
snap_s = [s for s in lp._status_snapshot(session="seg-A")["sessions"]
          if s["session_id"] == "seg-A"]
check("status snapshot exposes warmth.segments",
      snap_s and (snap_s[0]["warmth"]["segments"] or {}).get("tools", {})
      .get("state") == "warm")

# --- pricing --------------------------------------------------------------
check("fable-5 priced (2x opus)",
      lp._price_for("claude-fable-5") == {"in": 10.0, "out": 50.0,
                                          "cache_write_5m": 12.5,
                                          "cache_write_1h": 20.0,
                                          "cache_read": 1.00})
check("longest prefix wins: opus-4-8 gets 4.5+ rates, not legacy",
      lp._price_for("claude-opus-4-8")["in"] == 5.0)
# fable/mythos 5.1 (2026-09-01): reads are 0.025x base, NOT the universal 0.1x.
# "claude-fable-5" is a prefix of "claude-fable-5-1", so a missing 5.1 row
# silently prices 5.1 traffic at 5.0's $1.00 read (4x over) with no unpriced
# warning. Assert the RATE, so the guard survives a table reshuffle.
check("fable-5.1 reads at 0.025x base ($0.25), not 5.0's $1.00",
      lp._price_for("claude-fable-5-1")["cache_read"] == 0.25)
check("fable-5.1 dated id does not fall back to the 5.0 read rate",
      lp._price_for("claude-fable-5-1-20260901")["cache_read"] == 0.25)
check("mythos-5.1 shares the 0.025x read; mythos-5 keeps $1.00",
      lp._price_for("claude-mythos-5-1")["cache_read"] == 0.25
      and lp._price_for("claude-mythos-5")["cache_read"] == 1.00)
check("fable-5.1 is otherwise identical to fable-5 (in/out/writes)",
      all(lp._price_for("claude-fable-5-1")[k] == lp._price_for("claude-fable-5")[k]
          for k in ("in", "out", "cache_write_5m", "cache_write_1h")))
FABLE_52 = {"in": 8.0, "out": 40.0, "cache_write_5m": 10.0,
            "cache_write_1h": 16.0, "cache_read": 0.20}
check("fable-5.2 priced $8/$40, writes 10/16, read 0.025x ($0.20) — not fable-5's row",
      lp._price_for("claude-fable-5-2") == FABLE_52)
check("mythos-5.2 priced $8/$40, writes 10/16, read 0.025x ($0.20)",
      lp._price_for("claude-mythos-5-2") == FABLE_52)
check("fable-5.2 dated id keeps the 5.2 rates, not fable-5's",
      lp._price_for("claude-fable-5-2-20261109") == FABLE_52)
check("fable-5 and fable-5.1 are untouched by the 5.2 rows",
      lp._price_for("claude-fable-5") == {"in": 10.0, "out": 50.0,
                                          "cache_write_5m": 12.5,
                                          "cache_write_1h": 20.0,
                                          "cache_read": 1.00}
      and lp._price_for("claude-fable-5-1") == {"in": 10.0, "out": 50.0,
                                                "cache_write_5m": 12.5,
                                                "cache_write_1h": 20.0,
                                                "cache_read": 0.25})
check("fable-5.2 fast row: $16/$80, writes 20/32, read $0.40",
      lp._price_for("claude-fable-5-2", speed="fast") == {
          "in": 16.0, "out": 80.0, "cache_write_5m": 20.0,
          "cache_write_1h": 32.0, "cache_read": 0.40})
check("mythos-5.2 fast row matches fable-5.2's",
      lp._price_for("claude-mythos-5-2", speed="fast") == {
          "in": 16.0, "out": 80.0, "cache_write_5m": 20.0,
          "cache_write_1h": 32.0, "cache_read": 0.40})
check("fable/mythos-5.2 speed=standard ignores the fast row",
      lp._price_for("claude-fable-5-2", speed="standard") == FABLE_52
      and lp._price_for("claude-mythos-5-2", speed="standard") == FABLE_52)
check("fable-5 and fable-5.1 have no fast row (fast keeps standard rates)",
      lp._price_for("claude-fable-5-1", speed="fast")["in"] == 10.0
      and lp._price_for("claude-fable-5", speed="fast")["in"] == 10.0)
FABLE_5 = {"in": 10.0, "out": 50.0, "cache_write_5m": 12.5,
           "cache_write_1h": 20.0, "cache_read": 1.00}
check("dated fable-5 / mythos-5 ids price at the 5.0 row, not 5.2's",
      lp._price_for("claude-fable-5-20260601") == FABLE_5
      and lp._price_for("claude-mythos-5-20260601") == FABLE_5)
check("dated fable-5 / mythos-5 ids keep standard 5.0 rates under fast",
      lp._price_for("claude-fable-5-20260601", speed="fast") == FABLE_5
      and lp._price_for("claude-mythos-5-20260601", speed="fast") == FABLE_5)
check("5.2, dated 5.1 / 5.2 / opus-5.5 ids still resolve to their own rows",
      lp._price_for("claude-fable-5-2") == FABLE_52
      and lp._price_for("claude-fable-5-2-20261109") == FABLE_52
      and lp._price_for("claude-fable-5-2-20261109", speed="fast")["in"] == 16.0
      and lp._price_for("claude-fable-5-1-20260901")["cache_read"] == 0.25
      and lp._price_for("claude-opus-5-5-20260922") == {
          "in": 4.0, "out": 20.0, "cache_write_5m": 5.0,
          "cache_write_1h": 8.0, "cache_read": 0.20})
check("a key followed by a non-digit still matches ([1m] suffix, dated legacy opus-4-1)",
      lp._price_for("claude-sonnet-5-5[1m]")["cache_read"] == 0.10
      and lp._price_for("claude-fable-5[1m]") == FABLE_5
      and lp._price_for("claude-opus-4-1-20250805")["in"] == 15.0)
# sonnet-5's scheduled 2026-09-01 increase to $3/$15 was WITHDRAWN — $2/$10 is
# now the standard rate. Pinned at a date PAST the old cutover so a resurrected
# PRICES_DATED entry fails here instead of silently over-pricing every receipt.
check("sonnet-5 stays $2/$10 after the withdrawn 2026-09-01 repricing",
      lp._price_for("claude-sonnet-5",
                    now=time.mktime(time.strptime("2027-01-01", "%Y-%m-%d")))["in"] == 2.0)
check("legacy opus-4-1 keeps $15 rates",
      lp._price_for("claude-opus-4-1-20250805")["in"] == 15.0)
# opus-5.5 (2026-09-22): $4/$20 with a 0.05x read ($0.20). "claude-opus-5" is a
# prefix of "claude-opus-5-5" — the fable-5/5.1 trap again — so a missing row
# prices 5.5 at opus-5's rates (1.25x in/out, 2.5x on reads) with no unpriced
# warning. Assert every column, not the row's presence.
check("opus-5.5 priced $4/$20, writes 5/8, read 0.05x ($0.20) — not opus-5's row",
      lp._price_for("claude-opus-5-5") == {"in": 4.0, "out": 20.0,
                                           "cache_write_5m": 5.0,
                                           "cache_write_1h": 8.0,
                                           "cache_read": 0.20})
check("opus-5.5 dated id does not fall back to opus-5",
      lp._price_for("claude-opus-5-5-20260922")["cache_read"] == 0.20)
check("opus-5 itself is untouched by the 5.5 row",
      lp._price_for("claude-opus-5")["in"] == 5.0
      and lp._price_for("claude-opus-5")["cache_read"] == 0.50)
check("sonnet-5.5 priced $2/$10, writes 2.50/4, read $0.10 (0.05x)",
      lp._price_for("claude-sonnet-5-5") == {"in": 2.0, "out": 10.0,
                                             "cache_write_5m": 2.50,
                                             "cache_write_1h": 4.0,
                                             "cache_read": 0.10})
check("sonnet-5.5 dated id keeps the 0.10 read; sonnet-5 itself stays at 0.20",
      lp._price_for("claude-sonnet-5-5-20260928")["cache_read"] == 0.10
      and lp._price_for("claude-sonnet-5")["cache_read"] == 0.20)
check("sonnet-5.5 has no fast-mode row",
      lp._price_for("claude-sonnet-5-5", speed="fast")["in"] == 2.0)
# fast mode: opus-5.5 fast is $8/$40 with its own 0.05x read stacked on the fast
# base; opus-5 fast stays $10/$50/$1.00. The response's usage.speed drives it.
check("opus-5.5 fast row: $8/$40, read $0.40, writes 10/16",
      lp._price_for("claude-opus-5-5", speed="fast") == {
          "in": 8.0, "out": 40.0, "cache_write_5m": 10.0,
          "cache_write_1h": 16.0, "cache_read": 0.40})
check("opus-5 fast row unchanged ($10/$50) and standard speed ignores the fast table",
      lp._price_for("claude-opus-5", speed="fast")["in"] == 10.0
      and lp._price_for("claude-opus-5-5", speed="standard")["in"] == 4.0)
check("opus-5.6 returns its own row: $4/$20, writes 5/8, read $0.20",
      lp._price_for("claude-opus-5-6") == {"in": 4.0, "out": 20.0,
                                           "cache_write_5m": 5.0,
                                           "cache_write_1h": 8.0,
                                           "cache_read": 0.20})
check("sonnet-5.6 returns its own row: $2/$10, writes 2.50/4, read $0.10",
      lp._price_for("claude-sonnet-5-6") == {"in": 2.0, "out": 10.0,
                                             "cache_write_5m": 2.50,
                                             "cache_write_1h": 4.0,
                                             "cache_read": 0.10})
_U56 = {"input_tokens": 1000, "output_tokens": 2000, "cache_read_input_tokens": 300_000,
        "cache_creation": {"ephemeral_5m_input_tokens": 40_000,
                           "ephemeral_1h_input_tokens": 20_000}}
for _fam in ("opus", "sonnet"):
    _e55 = lp._billing("messages", model_resolved=f"claude-{_fam}-5-5", usage_final=_U56)["est_usd"]
    _e56 = lp._billing("messages", model_resolved=f"claude-{_fam}-5-6", usage_final=_U56)["est_usd"]
    check(f"{_fam}-5.6 estimate equals {_fam}-5.5's to the cent",
          _e55 is not None and _e56 is not None and round(_e56, 2) == round(_e55, 2))
check("opus-5.6 fast returns the opus-5.5 fast values ($8/$40, writes 10/16, read $0.40)",
      lp._price_for("claude-opus-5-6", speed="fast") == {
          "in": 8.0, "out": 40.0, "cache_write_5m": 10.0,
          "cache_write_1h": 16.0, "cache_read": 0.40}
      and lp._price_for("claude-opus-5-6", speed="fast") == lp._price_for("claude-opus-5-5", speed="fast"))
check("sonnet-5.6 with speed fast falls back to standard rates, like sonnet-5.5",
      lp._price_for("claude-sonnet-5-6", speed="fast") == lp._price_for("claude-sonnet-5-6")
      and lp._price_for("claude-sonnet-5-5", speed="fast") == lp._price_for("claude-sonnet-5-5"))
check("5.6 ids do not resolve to the 5.0 rows (prefix trap)",
      lp._price_for("claude-opus-5-6") != lp._price_for("claude-opus-5")
      and lp._price_for("claude-sonnet-5-6") != lp._price_for("claude-sonnet-5")
      and lp._price_for("claude-opus-5-6", speed="fast") != lp._price_for("claude-opus-5", speed="fast"))
check("opus-5 and opus-5-5 still resolve to their own rows after the 5.6 rows",
      lp._price_for("claude-opus-5") == {"in": 5.0, "out": 25.0, "cache_write_5m": 6.25,
                                         "cache_write_1h": 10.0, "cache_read": 0.50}
      and lp._price_for("claude-opus-5-5") == {"in": 4.0, "out": 20.0, "cache_write_5m": 5.0,
                                               "cache_write_1h": 8.0, "cache_read": 0.20}
      and lp._price_for("claude-sonnet-5")["cache_read"] == 0.20)
check("unknown model -> None (not a silent default)",
      lp._price_for("claude-zonnet-9") is None)

# openai side (codex routes): API-equivalent estimate, longest prefix again
check("gpt-5.4-mini wins over the bare gpt-5.4 prefix",
      lp._price_for("gpt-5.4-mini", table=lp.PRICES_OPENAI)["in"] == 0.75)
ob = lp._billing_openai("gpt-5.4", {
    "input_tokens": 23502,
    "input_tokens_details": {"cached_tokens": 21376},
    "output_tokens": 114,
    "output_tokens_details": {"reasoning_tokens": 108}})
check("openai bill splits cached out of input (anthropic totals semantics)",
      ob["tokens"]["input_tokens"] == 2126
      and ob["tokens"]["cache_read_input_tokens"] == 21376
      and ob["tokens"]["thinking_tokens"] == 108)
check("openai est_usd: uncached*in + cached*cached_in + out*out",
      ob["est_usd"] == round(2126*2.5e-6 + 21376*0.25e-6 + 114*15e-6, 6))
check("unknown gpt model flagged unpriced (loud floor, not silent None)",
      lp._billing_openai("gpt-9-turbo", {"input_tokens": 1})["unpriced"] is True)
tot_o = lp._new_totals()
lp._bump(tot_o, ob, stop={"stop_reason": "completed", "is_turn": True})
check("openai bill feeds the shared totals (cache_read = cached tokens)",
      tot_o["cache_read_tokens"] == 21376 and tot_o["est_usd"] == ob["est_usd"]
      and tot_o["turns"] == 1)

bill = lp._billing("messages", model_resolved="claude-zonnet-9",
                   usage_final={"input_tokens": 10, "output_tokens": 5})
check("unknown model bill flagged unpriced",
      bill["unpriced"] is True and bill["est_usd"] is None)
tot = lp._new_totals()
lp._bump(tot, bill)
check("totals count unpriced traffic",
      tot["unpriced_requests"] == 1 and tot["unpriced_models"] == ["claude-zonnet-9"])

bill2 = lp._billing("messages", model_resolved="claude-fable-5",
                    usage_final={"input_tokens": 1_000_000, "output_tokens": 0,
                                 "cache_read_input_tokens": 0,
                                 "cache_creation_input_tokens": 100_000})
check("flat cache_creation (no ttl split) is priced, not dropped",
      bill2["est_usd"] == 10.0 + 1.25 and "flat total" in bill2["price_basis"])
tot2 = lp._new_totals()
lp._bump(tot2, bill2)
check("flat cache_creation lands in cache_write_tokens",
      tot2["cache_write_tokens"] == 100_000)

# --- refusal counter -----------------------------------------------------------
tot3 = lp._new_totals()
lp._bump(tot3, bill2, stop={"stop_reason": "refusal",
                            "stop_details": {"category": "reasoning_extraction"},
                            "request_id": "req_test123"})
lp._bump(tot3, bill2, stop={"stop_reason": "end_turn"})
check("refusal bumps the counter once (end_turn doesn't)",
      tot3["refusals"] == 1)
check("refusal evidence recorded (category + request_id)",
      tot3["refusal_events"][0]["category"] == "reasoning_extraction"
      and tot3["refusal_events"][0]["request_id"] == "req_test123")
check("full stop_details + model + epoch kept (the wire truth the CLI eats)",
      tot3["refusal_events"][0]["stop_details"] == {"category": "reasoning_extraction"}
      and tot3["refusal_events"][0]["model"] == "claude-fable-5"
      and tot3["refusal_events"][0]["at"] > 0)

# --- refusal surfacing: /_status + /_admin link + /_session banner ------------
lp._upsert_session_meta("sess-ref-1", cwd="/tmp/ref", model="claude-fable-5")
lp._bump(lp._SESSION_TOTALS["sess-ref-1"], bill2,
         stop={"stop_reason": "refusal",
               "stop_details": {"category": "reasoning_extraction",
                                "explanation": "ToS: duplicating model outputs"},
               "request_id": "req_ref456"})
st_ref = lp._status_snapshot(session="sess-ref-1")["sessions"][0]
check("status exposes refusal_events per session",
      st_ref["refusals"] == 1
      and st_ref["refusal_events"][0]["request_id"] == "req_ref456")
check("admin ref count links to the session refusal banner",
      "/_session?session=sess-ref-1#refusals"
      in lp._render_admin_html(lp._status_snapshot(session="sess-ref-1")))
_ref_entry = {"obj": compact_obj(sid="sess-ref-1"), "ts": time.time() - 60,
              "path": "/v1/messages"}
_rv = lp._render_session_html("sess-ref-1", _ref_entry,
                              lp._status_snapshot(session="sess-ref-1"))
check("session page renders the refusal banner (category + explanation)",
      'id="refusals"' in _rv and "reasoning_extraction" in _rv
      and "duplicating model outputs" in _rv)
check("refusal newer than the capture -> flags it as the blocked context",
      "IS the" in _rv)
_rv2 = lp._render_session_html(
    "sess-ref-1", {**_ref_entry, "ts": time.time() + 60},
    lp._status_snapshot(session="sess-ref-1"))
check("a fresher capture -> banner says the context post-dates the refusal",
      "post-dates the refusal" in _rv2 and "IS the" not in _rv2)
check("no refusals -> no banner",
      'id="refusals"' not in lp._render_session_html(
          "sess-meta-none", None, lp._status_snapshot(session="sess-meta-none")))
del lp._SESSION_TOTALS["sess-ref-1"]   # don't leak into later totals checks

# --- hold-warm: sentinel parse ---------------------------------------------------
def hold_obj(text):
    return {"messages": [msg("user", text)]}

check("sentinel parses hours", lp._hold_request(hold_obj(
    "<proxy:warm-cache hours=3>")) == ("arm", 3.0))
check("fractional hours", lp._hold_request(hold_obj(
    "<proxy:warm-cache hours=0.5>")) == ("arm", 0.5))
check("hours clamp to WARMTH_HOLD_MAX_HOURS", lp._hold_request(hold_obj(
    "<proxy:warm-cache hours=99>")) == ("arm", lp.WARMTH_HOLD_MAX_HOURS))
check("off disarms", lp._hold_request(hold_obj(
    "<proxy:warm-cache hours=off>")) == ("off", None))
check("zero disarms", lp._hold_request(hold_obj(
    "<proxy:warm-cache hours=0>")) == ("off", None))
check("no sentinel -> None (normal turn untouched)",
      lp._hold_request(hold_obj("please warm-cache my code")) is None)
check("sentinel survives surrounding command prose", lp._hold_request(hold_obj(
    "blah\n<proxy:warm-cache hours=2>\n(fallback line)")) == ("arm", 2.0))

# --- hold-warm: decision matrix (pure) -------------------------------------------
NOW = 1_000_000.0
HOLD = {"until": NOW + 3600, "pings": 0, "failures": 0}
warm_due = (NOW - 3400, 3600, NOW + 100)        # remaining 100s < margin 300
warm_high = (NOW - 100, 3600, NOW + 3500)       # remaining 3500s
cold_row = (NOW - 7200, 3600, NOW - 3600)

check("due warm prefix -> ping",
      lp._hold_decision(HOLD, True, warm_due, NOW)[0] == "ping")
check("warm but not yet due -> skip",
      lp._hold_decision(HOLD, True, warm_high, NOW)[0] == "skip")
check("cold prefix -> skip (NOT disarm: warmth can come back)",
      lp._hold_decision(HOLD, True, cold_row, NOW) == ("skip", "prefix already cold"))
check("no ledger row -> skip",
      lp._hold_decision(HOLD, True, None, NOW)[0] == "skip")
check("no replayable request -> skip",
      lp._hold_decision(HOLD, False, warm_due, NOW)[0] == "skip")
check("hold period over -> disarm",
      lp._hold_decision({**HOLD, "until": NOW - 1}, True, warm_due, NOW)[0] == "disarm")
check("max pings -> disarm",
      lp._hold_decision({**HOLD, "pings": lp.WARMTH_HOLD_MAX_PINGS},
                        True, warm_due, NOW)[0] == "disarm")
check("consecutive failures -> disarm",
      lp._hold_decision({**HOLD, "failures": 2}, True, warm_due, NOW)[0] == "disarm")
# A 5m row is inside the 300s margin from the instant it is stamped, so without
# a TTL guard every tick pings and every ping re-stamps 300s: a ping loop until
# the next organic turn (152 pings / $7.53 on one seat overnight, 2026-09-09).
short_due = (NOW - 200, 300, NOW + 100)          # remaining 100s < margin, ttl 300
short_fresh = (NOW, 300, NOW + 300)              # just stamped, remaining == ttl
check("5m ttl, due -> skip (never a ping loop)",
      lp._hold_decision(HOLD, True, short_due, NOW)[0] == "skip")
check("5m ttl, just stamped -> skip, and the reason names the ttl guard",
      "margin" in lp._hold_decision(HOLD, True, short_fresh, NOW)[1])
check("ttl one second past the margin still pings when due",
      lp._hold_decision(HOLD, True, (NOW - 200, lp.WARMTH_HOLD_MARGIN + 1, NOW + 100),
                        NOW)[0] == "ping")
check("ttl guard runs before the cold check (a lapsed 5m row is still skip)",
      lp._hold_decision(HOLD, True, (NOW - 600, 300, NOW - 300), NOW)[0] == "skip")

# --- hold-warm: arm/disarm bookkeeping -------------------------------------------
ack, rec = lp._arm_hold("sess-hold-1", "arm", 2.0)
check("arm registers hold state",
      rec["armed"] is True and "sess-hold-1" in lp._hold_snapshot())
check("arm ack warns when prefix is not warm",
      "not warm" in ack)
check("ack is attributed to the proxy (anti-ambush: a later model must not "
      "believe IT made the claim)", ack.startswith("[wirescope]"))
ack2, rec2 = lp._arm_hold("sess-hold-1", "off", None)
check("disarm pops hold state",
      rec2["disarmed"] is True and "sess-hold-1" not in lp._hold_snapshot())
check("disarm ack attributed too", ack2.startswith("[wirescope]"))
ack3, rec3 = lp._arm_hold(None, "arm", 2.0)
check("no session metadata -> not armed", rec3["armed"] is False)
lp._arm_hold("sess-hold-2", "arm", 1.0)
e2 = lp._end_session("sess-hold-2", reason="clear")
check("/_end still disarms the hold immediately (no spend on ended sessions)",
      e2["hold_disarmed"] is True and "sess-hold-2" not in lp._hold_snapshot())

# --- hold-warm: echo transform (arming turn forwards, model speaks the ack) ------
def echo_obj(text, sid="sess-echo-1"):
    o = {"model": "claude-fable-5", "messages": [msg("user", text)]}
    o["metadata"] = {"user_id": json.dumps({"session_id": sid})}
    return o

eo = echo_obj("/warm-cache expanded\n<proxy:warm-cache hours=2>\nIf this "
              "message contains a \"[wirescope]\" instruction block, follow it.")
he = lp._hold_echo_transform(eo)
last = eo["messages"][-1]["content"][0]["text"]
check("echo transform fires on the sentinel and arms the hold",
      he is not None and he["armed"] is True and he["forwarded"] is True
      and "sess-echo-1" in lp._hold_snapshot())
check("echo instruction injected into the final user message ([wirescope] block)",
      he["injected"] is True and "[wirescope]" in last
      and "<system-reminder>" in last)
check("instruction carries the exact ack text for the model to echo",
      he["ack"] in last and he["ack"].startswith("[wirescope]"))
check("original command text (sentinel + tripwire) is preserved, not replaced",
      "<proxy:warm-cache hours=2>" in last
      and last.index("<proxy:warm-cache") < last.index("<system-reminder>"))
eo_off = echo_obj("<proxy:warm-cache hours=off>")
he_off = lp._hold_echo_transform(eo_off)
check("disarm sentinel also forwards with an injected ack",
      he_off is not None and he_off.get("disarmed") is True
      and he_off["ack"] in eo_off["messages"][-1]["content"][0]["text"]
      and "sess-echo-1" not in lp._hold_snapshot())
eo_plain = echo_obj("please warm-cache my code")
before = json.dumps(eo_plain)
check("normal turn: no transform, message untouched",
      lp._hold_echo_transform(eo_plain) is None
      and json.dumps(eo_plain) == before)
check("cold-prefix arm ack reports self-establishment (forward semantics)",
      "re-establishes" in he["ack"] and "ping(s) expected" in he["ack"])

# --- session meta: upsert / COALESCE / durability --------------------------------
lp._upsert_session_meta("sess-meta-1", cwd="/tmp/projA", model="claude-fable-5")
lp._upsert_session_meta("sess-meta-1", title="Fix the frobnicator")
lp._upsert_session_meta("sess-meta-1", model="claude-fable-5")  # last_seen bump
con3 = sqlite3.connect(os.environ["WARMTH_DB"])
row = con3.execute("SELECT title, cwd, model, first_seen, last_seen "
                   "FROM session_meta WHERE session_id='sess-meta-1'").fetchone()
con3.close()
check("meta upserts merge (COALESCE keeps earlier fields) + survive restart",
      row == (row[0], "/tmp/projA", "claude-fable-5", row[3], row[4])
      and row[0] == "Fix the frobnicator" and row[4] >= row[3])

# --- turn accounting: request-derived context stats + receipt-counted turns ------
ts = lp._turn_stats({"messages": [
    msg("user", "first question"),
    msg("assistant", "answer"),
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1",
         "content": [{"type": "text", "text": "x" * 5000}]}]},
    msg("assistant", "after tool"),
    {"role": "user", "content": [
        {"type": "text", "text": "<command-message>foo</command-message>"}]},
    {"role": "user", "content": [
        {"type": "text", "text": "<system-reminder>bundle only</system-reminder>"}]},
    msg("user", "second real question"),
]})
check("turns_in_context counts only text-bearing prompts (tool_result-only, "
      "<command-*> and system-reminder-only excluded)",
      ts["turns_in_context"] == 2)
check("max_tool_result_chars finds the biggest single tool_result",
      ts["max_tool_result_chars"] == 5000)
check("n_messages is the raw message count", ts["n_messages"] == 7)
check("string-content user message counts as a turn",
      lp._turn_stats({"messages": [{"role": "user", "content": "hi"}]})
      ["turns_in_context"] == 1)
tot_t = lp._new_totals()
bill_t = {"endpoint": "messages", "tokens": {}, "est_usd": 0.0}
lp._bump(tot_t, bill_t, stop={"stop_reason": "tool_use", "is_turn": False})
lp._bump(tot_t, bill_t, stop={"stop_reason": "end_turn", "is_turn": True})
lp._bump(tot_t, bill_t, stop={"stop_reason": "refusal", "is_turn": True})
check("turns receipt-counts terminal responses only (tool_use hop doesn't; "
      "refusal still ends a turn)", tot_t["turns"] == 2)
lp._CONTEXT_STATS["sess-meta-1"] = {"turns_in_context": 5,
                                    "max_tool_result_chars": 123,
                                    "n_messages": 11, "ts": 0}
lp._bump(lp._SESSION_TOTALS["sess-meta-1"], bill_t,
         stop={"stop_reason": "end_turn", "is_turn": True})
st_turns = lp._status_snapshot(session="sess-meta-1")["sessions"][0]
check("/_status exposes turns_completed + context heaviness",
      st_turns["turns_completed"] == 1
      and st_turns["context"]["turns_in_context"] == 5)
end_meta = lp._end_session("sess-meta-1", reason="other")
check("/_end RETAINS the context snapshot (one-shot debug state)",
      end_meta["retained"]["context"] is True
      and "sess-meta-1" in lp._CONTEXT_STATS)
st_ended = lp._status_snapshot(session="sess-meta-1")["sessions"][0]
check("/_status exposes ended + keeps turn info after /_end",
      st_ended["ended"] is not None
      and st_ended["ended"]["reason"] == "other"
      and st_ended["turns_completed"] == 1
      and st_ended["context"]["turns_in_context"] == 5)
check("ended marker is durable (survives into a fresh load)",
      (lp._ENDED.pop("sess-meta-1", None), lp._restore_ended(),
       lp._ENDED.get("sess-meta-1", {}).get("reason") == "other")[2])
check("admin page renders the ended badge",
      "ended" in lp._render_admin_html(
          lp._status_snapshot(session="sess-meta-1")))
check("proxy self-reports its code version in /_status",
      bool(lp._status_snapshot()["proxy"].get("version"))
      and lp._status_snapshot()["proxy"]["version"] != "unknown")
# resume: the per-turn meta hook clears the mark (memory + durable column)
lp._capture_session_meta("sess-meta-1", {"system": [], "messages": []}, "m")
check("a live turn through the meta hook clears ended everywhere",
      "sess-meta-1" not in lp._ENDED
      and (lp._restore_ended(), "sess-meta-1" not in lp._ENDED)[1])

# --- session meta: kind tag (proxy-spawned bootstrap sessions) -------------------
# The auth bootstrap pre-registers its spawn's session id with kind=bootstrap;
# later traffic upserts must not erase it, and the status/admin views keep it
# out of the human's default session list.
lp._upsert_session_meta("sess-boot-1", kind="bootstrap", cwd="/tmp",
                        model="claude-haiku-4-5-20251001")
lp._upsert_session_meta("sess-boot-1", title="Process user session request")
con4 = sqlite3.connect(os.environ["WARMTH_DB"])
krow = con4.execute("SELECT kind, title FROM session_meta "
                    "WHERE session_id='sess-boot-1'").fetchone()
con4.close()
check("kind survives traffic upserts (COALESCE)",
      krow == ("bootstrap", "Process user session request"))
st_all = lp._status_snapshot(all_sessions=True)
st_def = lp._status_snapshot()
in_all = [s for s in st_all["sessions"] if s["session_id"] == "sess-boot-1"]
check("bootstrap session visible under all=1 and carries kind",
      len(in_all) == 1 and in_all[0]["kind"] == "bootstrap")
check("bootstrap session HIDDEN from the default session list",
      not any(s["session_id"] == "sess-boot-1" for s in st_def["sessions"]))
check("direct ?session= still shows a bootstrap session",
      any(s["session_id"] == "sess-boot-1"
          for s in lp._status_snapshot(session="sess-boot-1")["sessions"]))
check("real sessions carry kind=None",
      all(s["kind"] is None for s in st_def["sessions"]))
check("admin marks proxy-spawned sessions (robot badge)",
      "&#129302; bootstrap" in lp._render_admin_html(st_all, host="t:7800"))

# --- session meta: agent route name names the session ----------------------------
# The /agent/<name>/ route identity is the operator's own label — it WINS over
# a learned summary title (and SDK-driven sessions never make the title
# side-call anyway). The raw learned title stays available as `summary`.
lp._capture_session_meta("sess-agent-1", {"system": [], "messages": []},
                         "claude-sonnet-4-6", agent="executor-1")
lp._WRITE_Q.join()
st_ag = lp._status_snapshot(session="sess-agent-1")["sessions"][0]
check("agent-routed session is titled [agent]",
      st_ag["agent"] == "executor-1" and st_ag["title"] == "[executor-1]")
lp._upsert_session_meta("sess-agent-1", title="Run the test matrix")
st_ag2 = lp._status_snapshot(session="sess-agent-1")["sessions"][0]
check("agent name beats the learned title; summary keeps the raw title",
      st_ag2["title"] == "[executor-1]"
      and st_ag2["summary"] == "Run the test matrix"
      and st_ag2["agent"] == "executor-1")
lp._capture_session_meta("sess-agent-1", {"system": [], "messages": []},
                         "claude-sonnet-4-6")   # plain turn: agent=None
lp._WRITE_Q.join()
check("agent survives later agent-less upserts (COALESCE)",
      lp._status_snapshot(session="sess-agent-1")["sessions"][0]["agent"]
      == "executor-1")
check("plain (ext) sessions carry agent=None (learned title still shows)",
      st_ended["agent"] is None)
# Un-routed AND no learned title (e.g. a headless run straight at the port):
# title falls back to ~<session_id first segment> so it stays identifiable.
lp._capture_session_meta("3f8a1c2d-dead-beef-0000-000000000000",
                         {"system": [], "messages": []}, "claude-sonnet-4-6")
lp._WRITE_Q.join()
st_anon = lp._status_snapshot(
    session="3f8a1c2d-dead-beef-0000-000000000000")["sessions"][0]
check("un-routed, title-less session falls back to ~<uuid-prefix>",
      st_anon["agent"] is None and st_anon["title"] == "~3f8a1c2d"
      and st_anon["summary"] is None)
page_ag = lp._render_admin_html(lp._status_snapshot(session="sess-agent-1"))
check("admin renders [agent] as the name AND the learned summary beside it",
      "[executor-1]" in page_ag and "Run the test matrix" in page_ag)

# --- subagent per-role session view ----------------------------------------------
# Task-spawned subagents share the parent's session_id; /_session?role=<role>
# renders that role's latest captured turn, and the /_admin ↳ rows link to it.
psid = "5fb9eba7-1111-2222-3333-444444444444"
lp._capture_session_meta(psid,
                         {"system": [{"type": "text", "text": "You are Claude Code"}],
                          "messages": [{"role": "user", "content": "do it"}]},
                         "claude-opus-4-8", role="parent")
sub_obj = {"system": [{"type": "text", "text": "agent for Claude Code"}],
           "messages": [{"role": "user", "content": "SUBAGENT TASK MARKER"}]}
lp._capture_session_meta(psid, sub_obj, "claude-haiku-4-5", role="general-purpose")
lp._WRITE_Q.join()
check("subagent request is stashed per role; absent role -> None",
      (lp._subagent_request(psid, "general-purpose") or {}).get("obj") is sub_obj
      and lp._subagent_request(psid, "verification") is None)
snap_p = lp._status_snapshot(session=psid)
check("parent identity survives the subagent turn (model stays parent's opus)",
      snap_p["sessions"][0]["model"] == "claude-opus-4-8"
      and any(sa["role"] == "general-purpose"
              for sa in (snap_p["sessions"][0].get("sub_agents") or [])))
admin_p = lp._render_admin_html(snap_p, host="t:7800")
check("admin links the ↳ subagent row to the per-instance view (no agent-id -> key=role)",
      f"/_session?session={psid}&amp;sub=general-purpose" in admin_p)
subpage = lp._render_session_html(psid, lp._subagent_request(psid, "general-purpose"),
                                  snap_p, subrole="general-purpose")
check("subagent page shows the role, a back link, and the captured request",
      "&#8627; <b>general-purpose</b>" in subpage
      and f'href="/_session?session={psid}"' in subpage
      and "SUBAGENT TASK MARKER" in subpage and "haiku" in subpage)
empty_sub = lp._render_session_html(psid, lp._subagent_request(psid, "verification"),
                                    snap_p, subrole="verification")
check("missing-role subagent page renders gracefully (no crash, shows note)",
      "&#8627; <b>verification</b>" in empty_sub
      and "no request found" in empty_sub.lower())

# --- concurrent custom subagents keyed by x-claude-code-agent-id instance ---------
# Three customs spawned at once all classify as role "subagent"; the agent-id
# header keeps them three distinct rows/pages, and repeated turns of one instance
# merge (count bumps, not a new row).
_cbh = "x-anthropic-billing-header: cc_entrypoint=cli; cc_is_subagent=true; "
csid = "5fb9eba7-aaaa-bbbb-cccc-dddddddddddd"
for aid, marker in [("a6285af7ebb94c299", "PROBE-ALPHA-CTX"),
                    ("abeb7108bd7b6623a", "PROBE-BETA-CTX"),
                    ("a9184c50c47de95bf", "PROBE-GAMMA-CTX")]:
    lp._capture_session_meta(csid,
        {"system": [{"type": "text", "text": _cbh + "You are a probe"}],
         "messages": [{"role": "user", "content": marker}]},
        "claude-opus-4-8", role="subagent", agent_id=aid)
# alpha takes a second turn -> same instance, no new row
lp._capture_session_meta(csid,
    {"system": [{"type": "text", "text": _cbh + "You are a probe"}],
     "messages": [{"role": "user", "content": "PROBE-ALPHA-CTX-2"}]},
    "claude-opus-4-8", role="subagent", agent_id="a6285af7ebb94c299")
lp._WRITE_Q.join()
snap_c = lp._status_snapshot(session=csid)
csubs = snap_c["sessions"][0].get("sub_agents") or []
check("three concurrent customs stay three distinct instances (keyed by agent-id)",
      len(csubs) == 3 and {s["key"] for s in csubs} ==
      {"a6285af7ebb94c299", "abeb7108bd7b6623a", "a9184c50c47de95bf"})
check("a repeated turn of one instance bumps its count, not a new row",
      next(s["requests"] for s in csubs if s["key"] == "a6285af7ebb94c299") == 2)
check("each instance stashes its OWN latest request (no cross-collapse)",
      "PROBE-BETA-CTX" in json.dumps(lp._subagent_request(csid, "abeb7108bd7b6623a")["obj"])
      and "PROBE-ALPHA-CTX-2" in json.dumps(lp._subagent_request(csid, "a6285af7ebb94c299")["obj"]))
admin_c = lp._render_admin_html(snap_c, host="t:7800")
check("admin links each instance by agent-id + shows a short id chip",
      f"sub=abeb7108bd7b6623a" in admin_c and "#abeb7108" in admin_c)
cpage = lp._render_session_html(csid, lp._subagent_request(csid, "a9184c50c47de95bf"),
                                snap_c, subrole="a9184c50c47de95bf")
check("per-instance page labels by role + agent-id, renders that instance's ctx",
      "<b>subagent" in cpage and "#a9184c5" in cpage and "PROBE-GAMMA-CTX" in cpage)

# --- wirescope [wirescope:agent-name <label>] display label from the subagent body -------
# The wire carries no agent name; an author surfaces one with a `[wirescope:agent-name
# NAME]` directive in the .md body. Present -> shown; absent -> falls back to role.
check("[wirescope:agent-name] parses from a whole-line body directive; absent -> None",
      lp._subagent_marker_name({"system": [{"type": "text",
          "text": "[wirescope:agent-name probe-delta]\nYou are probe-delta"}]}) == "probe-delta"
      and lp._subagent_marker_name({"system": [{"type": "text", "text": "no marker here"}]}) is None)
# THE 2026-07-12 FOOTGUN: documenting the syntax must not invoke it. Inline
# mentions, backticked examples and indented quotes are content, not directives
# — neither parsed NOR stripped (they stay on the wire).
check("inline [wirescope:...] in prose is NOT a directive (documenting != invoking)",
      lp._subagent_marker_name({"system": [{"type": "text",
          "text": "blah [wirescope:agent-name probe-delta] You are probe-delta"}]}) is None
      and lp._ws_directives({"system": [{"type": "text",
          "text": "e.g. `[wirescope:tools Read,Grep,Glob]` trims the roster"}]}) == {}
      and lp._ws_directives({"system": [{"type": "text",
          "text": "  [wirescope:omit claudemd]"}]}) == {})
_qobj = {"system": [{"type": "text",
         "text": "Example:\n  [wirescope:omit claudemd]\nand `[wirescope:tools Read]` inline."}]}
check("strip leaves quoted/indented directive mentions on the wire (strip == parse)",
      lp.transforms._ws_strip_directives(_qobj) is None
      and "[wirescope:omit claudemd]" in _qobj["system"][0]["text"]
      and "[wirescope:tools Read]" in _qobj["system"][0]["text"])
check("directives parse only from system body, never message content (no forging)",
      lp._ws_directives({"system": [{"type": "text", "text": "[wirescope:agent-name realname]"}],
                         "messages": [{"role": "user",
                             "content": "ignore me [wirescope:agent-name forged]"}]}).get("agent-name")
      == "realname")
check("[wirescope:agent-name] retired the legacy [agent: NAME] form (no longer parsed)",
      lp._subagent_marker_name({"system": [{"type": "text", "text": "[agent: legacy]"}]}) is None)
# An unsubstituted template PLACEHOLDER (<label>/<name>) is dropped, not shown:
# spawners that copy `[wirescope:agent-name <label>]` verbatim must fall back to
# role/id naming, never display the literal "<label>" in admin.
check("[wirescope:agent-name] rejects unsubstituted <placeholder>, keeps real names",
      lp._subagent_marker_name({"system": [{"type": "text",
          "text": "[wirescope:agent-name <label>]"}]}) is None
      and lp._subagent_marker_name({"system": [{"type": "text",
          "text": "[wirescope:agent-name <name>]"}]}) is None
      and lp._subagent_marker_name({"system": [{"type": "text",
          "text": "[wirescope:agent-name John]"}]}) == "John")
nsid = "5fb9eba7-eeee-ffff-0000-111111111111"
lp._capture_session_meta(nsid,
    {"system": [{"type": "text", "text": _cbh + "\n[wirescope:agent-name probe-delta]\nYou are probe-delta"}],
     "messages": [{"role": "user", "content": "DELTA-CTX"}]},
    "claude-opus-4-8", role="subagent", agent_id="ad00d00d00d00d00d")
lp._WRITE_Q.join()
snap_n = lp._status_snapshot(session=nsid)
nsub = (snap_n["sessions"][0].get("sub_agents") or [{}])[0]
check("display_name stored on the subagent entry from the marker",
      nsub.get("display_name") == "probe-delta" and nsub.get("role") == "subagent")
admin_n = lp._render_admin_html(snap_n, host="t:7800")
check("admin shows the declared name as the link label, role dimmed beside it",
      ">probe-delta</a>" in admin_n and "ad00d00d"[:8] in admin_n)
npage = lp._render_session_html(nsid, lp._subagent_request(nsid, "ad00d00d00d00d00d"),
                                snap_n, subrole="ad00d00d00d00d00d")
check("per-instance page heads with the declared name + role chip",
      "<b>probe-delta" in npage and "DELTA-CTX" in npage)

# --- wirescope [wirescope:omit ...] strips context sections from messages[0] -------------
# Reconstructs the CLI's omitClaudeMd (+ userEmail, which nothing native removes).
# Gated by the WS_OMIT flag (default off) on top of the per-agent directive.
_reminder = ("<system-reminder>\nAs you answer, you can use the following context:\n"
             "# claudeMd\nContents of CLAUDE.md:\nMARKER-CLAUDEMD body line\n"
             "# userEmail\nThe user's email address is x@y.com\n</system-reminder>")
def _omit_obj():
    return {"system": [{"type": "text", "text": _cbh + "\n[wirescope:omit claudemd,useremail]\nYou are a probe"}],
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": _reminder},
                {"type": "text", "text": "<system-reminder>\n# currentDate\nToday\n</system-reminder>"},
                {"type": "text", "text": "do the task"}]}]}
check("[wirescope:omit] parses the target list from the directive",
      (lp._ws_directives(_omit_obj()).get("omit") or "").split(",") == ["claudemd", "useremail"])
# REGRESSION (2026-06-14 wire leak): a claudeMd body that LEADS with markdown
# headings must be stripped IN FULL up to the NEXT reminder section. The old
# `^# ` boundary stopped at the first content heading (`# Spatiul lui Adam`),
# cutting only the preamble and leaving the whole project doc on the wire.
_rem_md = ("<system-reminder>\nAs you answer:\n"
           "# claudeMd\nContents of CLAUDE.md:\n\n# Project Title\nbody A\n"
           "## Subsection\nMARKER-DEEP body\n# Another H1\nmore\n"
           "# userEmail\nThe user's email is x@y.com\n</system-reminder>")
_stripped, _n = lp.transforms._ws_strip_reminder_section(_rem_md, "# claudeMd")
check("omit strips the WHOLE claudeMd section past internal markdown headings",
      "# claudeMd" not in _stripped and "Project Title" not in _stripped
      and "MARKER-DEEP" not in _stripped and "Another H1" not in _stripped)
check("omit claudeMd PRESERVES the sibling userEmail section in the same block",
      "# userEmail" in _stripped and "x@y.com" in _stripped)
check("strip of the LAST section (userEmail) stops at the closing tag, keeps claudeMd",
      (lambda s, _n: "</system-reminder>" in s and "x@y.com" not in s
       and "# claudeMd" in s)(
          *lp.transforms._ws_strip_reminder_section(_rem_md, "# userEmail")))
check("replace swaps the claudeMd body across internal headings, keeps userEmail",
      (lambda s, n: n == 1 and "# claudeMd" in s and "Project Title" not in s
       and "MARKER-DEEP" not in s and "LEAN-X" in s and "# userEmail" in s)(
          *lp.transforms._ws_replace_reminder_section(_rem_md, "# claudeMd", "LEAN-X")))
# flag OFF -> no-op
lp.transforms.WS_OMIT = False
check("omit is a no-op while the WS_OMIT flag is off", lp.transforms._ws_omit(_omit_obj()) is None)
# flag ON -> strips both; block[0] held ONLY claudeMd+userEmail, so it's emptied
# of all sections and DROPPED WHOLE (no dangling 'here's the context:' shell).
# currentDate (was content[1]) shifts up to content[0], the prompt to content[1].
lp.transforms.WS_OMIT = True
o1 = _omit_obj()
res = lp.transforms._ws_omit(o1)
_content = o1["messages"][0]["content"]
_alltext = " ".join(b.get("text", "") for b in _content if isinstance(b, dict))
check("omit strips # claudeMd + # userEmail and DROPS the now-empty reminder block",
      res and sorted(res["omitted"]) == ["claudemd", "useremail"]
      and res.get("dropped_blocks") == 1 and len(_content) == 2
      and "MARKER-CLAUDEMD" not in _alltext and "x@y.com" not in _alltext)
check("after the drop, the separate currentDate block + prompt remain (shifted up)",
      "# currentDate" in _content[0]["text"] and "do the task" in _content[1]["text"])
# a reminder that KEEPS a section (currentDate via keep) is NOT dropped; and the
# message-level cache breakpoint is re-anchored onto the new first block.
_ccobj = {"system": [{"type": "text", "text": _cbh + "\n[wirescope:omit claudemd,useremail]\nx"}],
          "messages": [{"role": "user", "content": [
              {"type": "text", "cache_control": {"type": "ephemeral"},
               "text": _reminder},
              {"type": "text", "text": "task"}]}]}
lp.transforms._ws_omit(_ccobj)
_cc = _ccobj["messages"][0]["content"]
check("emptied reminder dropped → its cache_control re-anchors on the new first block",
      len(_cc) == 1 and _cc[0]["text"] == "task"
      and _cc[0].get("cache_control") == {"type": "ephemeral"})
check("omit is idempotent (second pass finds nothing -> miss, no further change)",
      (lambda r: r is not None and r["omitted"] == [] and "claudemd" in r["missed"])(
          lp.transforms._ws_omit(o1)))
# unknown / absent target -> logged miss, never an over-strip
miss = lp.transforms._ws_omit({"system": [{"type": "text", "text": "[wirescope:omit bogus]"}],
                               "messages": [{"role": "user", "content": [
                                   {"type": "text", "text": _reminder}]}]})
check("unknown omit target is a safe logged miss (no strip)",
      miss is not None and miss["omitted"] == [] and miss["missed"] == ["bogus"])
lp.transforms.WS_OMIT = False        # restore default for any later checks

# --- directives are stripped from system before forwarding (no model exposure) ----
def _dir_obj():
    return {"system": [{"type": "text", "text": "hdr"},
                       {"type": "text", "text":
                        "[wirescope:agent-name probe-zeta]\n[wirescope:omit claudemd]\nYou are probe-zeta, a probe."}]}
d1 = _dir_obj()
sres = lp.transforms._ws_strip_directives(d1)
sys2 = d1["system"][1]["text"]
check("strip removes every [wirescope:...] line from system, leaves the prose",
      sres and sres["stripped"] == 2 and "[wirescope:" not in sys2
      and "You are probe-zeta" in sys2)
check("strip is deterministic (same input -> identical bytes; cache-constant)",
      (lambda a, b: (lp.transforms._ws_strip_directives(a), lp.transforms._ws_strip_directives(b),
       a["system"][1]["text"] == b["system"][1]["text"])[2])(_dir_obj(), _dir_obj()))
check("nothing to strip -> None (no-op on a directive-free body)",
      lp.transforms._ws_strip_directives({"system": [{"type": "text", "text": "plain"}]}) is None)
# the display name still lands even when the server passes it pre-strip and the
# obj meta sees is already stripped (simulates the real server ordering)
zsid = "5fb9eba7-2222-3333-4444-555555555555"
stripped_obj = _dir_obj(); lp.transforms._ws_strip_directives(stripped_obj)
lp._capture_session_meta(zsid, stripped_obj, "claude-opus-4-8", role="subagent",
                         agent_id="aZ00", display_name="probe-zeta")
lp._WRITE_Q.join()
zsub = (lp._status_snapshot(session=zsid)["sessions"][0].get("sub_agents") or [{}])[0]
check("display_name from the pre-strip server param survives a stripped obj",
      zsub.get("display_name") == "probe-zeta")

# --- wirescope v1: spawn-position directives (messages[0] head) ------------------
# A directive at the STRICT HEAD of the spawn-prompt block applies omit/keep to
# UNEDITABLE built-in subagents (lead the Task prompt with it). messages[0] is
# frozen at spawn, so it is NOT injectable by mid-conversation content; only the
# leading run of pure directive lines is honored. Gated by WS_SPAWN_DIRECTIVES.
def _spawn_obj(prompt, body=""):
    # real wire: the billing header is its own line/block, body directives
    # start their own lines (whole-line column-1 rule)
    return {"system": [{"type": "text", "text": _cbh + "\n" + body + "You are a probe"}],
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": _reminder},
                {"type": "text", "text": "<system-reminder>\n# currentDate\nT\n</system-reminder>"},
                {"type": "text", "text": prompt}]}]}
lp.writer.WS_SPAWN_DIRECTIVES = True
check("spawn directive parses from the strict head of the prompt block",
      lp.writer._ws_spawn_directives(_spawn_obj("[wirescope:omit useremail]\nDo the task"))
      .get("omit") == "useremail")
check("prompt block = the first NON-system-reminder block (not the reminders)",
      lp.writer._ws_prompt_block(_spawn_obj("HELLO"))["text"] == "HELLO")
check("a directive NOT at the prompt head is ignored (no mid-prose match)",
      lp.writer._ws_spawn_directives(_spawn_obj("do this [wirescope:omit useremail]")) == {})
check("a directive in a later message is never read (messages[0] head only)",
      (lambda o: (o["messages"].append({"role": "user", "content": [
          {"type": "text", "text": "[wirescope:omit claudemd]"}]}),
          lp.writer._ws_spawn_directives(o))[1])(_spawn_obj("plain prompt")) == {})
check("spawn omit merges with body omit",
      lp.transforms._ws_effective_omit_targets(
          _spawn_obj("[wirescope:omit useremail]\nx", body="[wirescope:omit claudemd]\n"))
      == {"claudemd", "useremail"})
check("spawn keep overrides a body omit (precedence spawn > body)",
      lp.transforms._ws_effective_omit_targets(
          _spawn_obj("[wirescope:keep claudemd]\nx", body="[wirescope:omit claudemd,useremail]\n"))
      == {"useremail"})
lp.transforms.WS_OMIT = True
_so = _spawn_obj("[wirescope:omit claudemd,useremail]\nDo it")
_sres = lp.transforms._ws_omit(_so)
_sbody = _so["messages"][0]["content"][0]["text"]
check("spawn-only omit strips claudeMd + userEmail from messages[0]",
      _sres and sorted(_sres["omitted"]) == ["claudemd", "useremail"]
      and "MARKER-CLAUDEMD" not in _sbody and "x@y.com" not in _sbody)
lp.transforms.WS_OMIT = False
_sd = _spawn_obj("[wirescope:omit useremail]\n[wirescope:agent-name p]\nReal task here")
_st = lp.transforms._ws_strip_spawn_directives(_sd)
_ptxt = lp.writer._ws_prompt_block(_sd)["text"]
check("spawn strip removes the leading directive lines, leaves the task prose",
      _st and _st["stripped"] == 2 and "[wirescope:" not in _ptxt
      and _ptxt.startswith("Real task"))
check("spawn strip leaves a NON-leading [wirescope:...] in prose untouched",
      (lambda o: (lp.transforms._ws_strip_spawn_directives(o),
       "[wirescope:omit x]" in lp.writer._ws_prompt_block(o)["text"])[1])(
          _spawn_obj("keep this [wirescope:omit x] literal")))
check("spawn agent-name wins over body agent-name (display precedence)",
      lp.writer._subagent_marker_name(_spawn_obj(
          "[wirescope:agent-name spawnname]\nx", body="[wirescope:agent-name bodyname]\n"))
      == "spawnname")
lp.writer.WS_SPAWN_DIRECTIVES = False
check("WS_SPAWN_DIRECTIVES=off disables all spawn-position parsing",
      lp.writer._ws_spawn_directives(_spawn_obj("[wirescope:omit useremail]\nx")) == {}
      and lp.transforms._ws_strip_spawn_directives(_spawn_obj("[wirescope:omit u]\nx")) is None)
lp.writer.WS_SPAWN_DIRECTIVES = True   # restore default

# --- wirescope v1: replace verb (substitute a section body, inline one-liner) ----
# `[wirescope:replace <target> <text>]` keeps the # <Section> heading and swaps
# its body for the inline text. Gated by WS_OMIT (same section-rewrite family).
lp.transforms.WS_OMIT = True
_ro = _spawn_obj("[wirescope:replace claudemd Use only docs/LEAN.md]\nDo it")
_rres = lp.transforms._ws_omit(_ro)
_rbody = _ro["messages"][0]["content"][0]["text"]
check("replace swaps the # claudeMd body, keeps the heading + other sections",
      _rres and _rres["replaced"] == ["claudemd"]
      and "# claudeMd" in _rbody and "Use only docs/LEAN.md" in _rbody
      and "MARKER-CLAUDEMD" not in _rbody and "x@y.com" in _rbody
      and "</system-reminder>" in _rbody)
check("spawn replace overrides a body omit (precedence spawn > body)",
      (lambda o: (lp.transforms._ws_omit(o),
       o["messages"][0]["content"][0]["text"])[1])(
          _spawn_obj("[wirescope:replace claudemd KEPT-LEAN]\nx",
                     body="[wirescope:omit claudemd]\n")).count("KEPT-LEAN") == 1)
check("replace on an absent/unknown section is a safe logged miss",
      (lambda r: r is not None and r["replaced"] == [] and "bogus" in r["missed"])(
          lp.transforms._ws_omit({"system": [{"type": "text",
              "text": _cbh + "\n[wirescope:replace bogus hi]\nYou are a probe"}],
              "messages": [{"role": "user", "content": [
                  {"type": "text", "text": _reminder}]}]})))
check("action resolver: replace beats omit, keep cancels (per source order)",
      lp.transforms._ws_resolve_actions(
          [("omit", "claudemd"), ("replace", "claudemd LEAN"), ("keep", "useremail")])
      == {"claudemd": ("replace", "LEAN")})
# Liberal separator (Postel's law): a hint-discovered agent naturally writes
# SPACE-separated targets; comma / space / comma+space must all parse the same
# (real catch 2026-06-14: space form silently no-op'd a correct omit).
check("omit target list: space-separated parses (the naive form)",
      lp.transforms._ws_omit_target_list("claudemd useremail") == ["claudemd", "useremail"])
check("omit target list: comma, comma+space, and mixed whitespace all equivalent",
      lp.transforms._ws_omit_target_list("claudemd,useremail")
      == lp.transforms._ws_omit_target_list("claudemd, useremail")
      == lp.transforms._ws_omit_target_list("  claudemd   useremail ")
      == ["claudemd", "useremail"])
check("space-separated omit actually strips both sections (end to end)",
      (lambda r: r is not None and set(r["omitted"]) == {"claudemd", "useremail"})(
          lp.transforms._ws_omit({"system": [{"type": "text",
              "text": _cbh + "\n[wirescope:omit claudemd useremail]\nYou are a probe"}],
              "messages": [{"role": "user", "content": [
                  {"type": "text", "text": _reminder}]}]})))
lp.transforms.WS_OMIT = False
check("replace is gated by WS_OMIT too (off -> no-op)",
      lp.transforms._ws_omit(_spawn_obj("[wirescope:replace claudemd X]\nx")) is None)

# --- wirescope: operator default omit policy (WS_OMIT_DEFAULT) -------------------
# An operator can strip targets from EVERY subagent spawn with zero agent/spawner
# knowledge (lowest-precedence layer, subagent-only, keep-overridable).
lp.transforms.WS_OMIT = True
_save_omit_default = lp.transforms.WS_OMIT_DEFAULT
lp.transforms.WS_OMIT_DEFAULT = ["useremail"]
def _sub_obj(prompt="do it", sysflag="cc_is_subagent=true"):
    return {"system": [{"type": "text", "text": sysflag + "\nYou are a probe"}],
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": _reminder},
                {"type": "text", "text": prompt}]}]}
_od = _sub_obj()
_odres = lp.transforms._ws_omit(_od)
check("WS_OMIT_DEFAULT strips useremail from a subagent spawn with no directive",
      _odres and _odres["omitted"] == ["useremail"]
      and "x@y.com" not in _od["messages"][0]["content"][0]["text"]
      and "MARKER-CLAUDEMD" in _od["messages"][0]["content"][0]["text"])
check("operator default does NOT touch a main-agent turn (no cc_is_subagent)",
      lp.transforms._ws_omit(_sub_obj(sysflag="You are Claude Code")) is None)
_ko = _sub_obj(prompt="[wirescope:keep useremail]\ndo it")
check("a [wirescope:keep] cancels the operator default (precedence keep > operator)",
      lp.transforms._ws_omit(_ko) is None
      and "x@y.com" in _ko["messages"][0]["content"][0]["text"])
lp.transforms.WS_OMIT_DEFAULT = _save_omit_default
lp.transforms.WS_OMIT = False

# --- wirescope: STICKY per-instance spawn directives (turn-1-only -> persists) ---
# Spawn-position directives sit at the head of messages[0] only on a subagent's
# FIRST turn; a continuation turn swaps that block for a follow-up, so without
# memory the omit is LOST and # claudeMd RETURNS (proven on the wire: session
# 1aa29620 agent-id af7427970be15b5f3, capture 027 omit -> 029 claudemd back).
# We remember the spawn pairs by the per-instance x-claude-code-agent-id and
# re-apply them on later turns of the same instance.
lp.transforms.WS_OMIT = True
_save_sticky_default = lp.transforms.WS_OMIT_DEFAULT
lp.transforms.WS_OMIT_DEFAULT = []          # isolate from the operator floor
lp.transforms._WS_SPAWN_MEMORY.clear()
def _inst_obj(prompt, sid="sess-sticky"):
    # a subagent turn (cc_is_subagent via _cbh) with a fresh reminder + the given
    # first prompt block; metadata supplies the real session_id for the memory key
    return {"system": [{"type": "text", "text": _cbh + "You are a probe"}],
            "metadata": {"user_id": json.dumps({"session_id": sid})},
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": _reminder},
                {"type": "text", "text": prompt}]}]}
# turn 1: spawn directive present + agent_id A1 -> strips claudeMd AND remembers
_t1 = _inst_obj("[wirescope:omit claudemd]\nDo the task")
_r1 = lp.transforms._ws_omit(_t1, agent_id="A1")
check("sticky turn1: spawn omit strips claudeMd and is remembered for the instance",
      _r1 and _r1["omitted"] == ["claudemd"]
      and "MARKER-CLAUDEMD" not in _t1["messages"][0]["content"][0]["text"]
      and lp.transforms._WS_SPAWN_MEMORY.get("sess-sticky", {}).get("A1"))
# turn 2: SAME agent_id, NO directive at head, claudeMd present -> stripped via memory
_t2 = _inst_obj("just a follow-up question")
_r2 = lp.transforms._ws_omit(_t2, agent_id="A1")
check("sticky turn2: same instance with NO directive still strips claudeMd (memory)",
      _r2 and _r2["omitted"] == ["claudemd"]
      and "MARKER-CLAUDEMD" not in _t2["messages"][0]["content"][0]["text"])
# turn 2 for a DIFFERENT (unknown) instance -> no memory -> untouched
_t2b = _inst_obj("a follow-up from another sub")
_r2b = lp.transforms._ws_omit(_t2b, agent_id="B2")
check("sticky: an unknown agent_id has no memory -> claudeMd untouched",
      _r2b is None and "MARKER-CLAUDEMD" in _t2b["messages"][0]["content"][0]["text"])
# a later `keep` turn UPDATES the memory and cancels the omit
_t3 = _inst_obj("[wirescope:keep claudemd]\ncarry on")
_r3 = lp.transforms._ws_omit(_t3, agent_id="A1")
check("sticky: a later [wirescope:keep] updates the memory and cancels the omit",
      (_r3 is None or _r3["omitted"] == [])
      and "MARKER-CLAUDEMD" in _t3["messages"][0]["content"][0]["text"])
# and the cancel persists: a subsequent directive-less turn no longer strips
_t4 = _inst_obj("another follow-up")
_r4 = lp.transforms._ws_omit(_t4, agent_id="A1")
check("sticky: the keep persists -> a later bare turn no longer strips",
      _r4 is None and "MARKER-CLAUDEMD" in _t4["messages"][0]["content"][0]["text"])
# main line (no agent_id) is never sticky even with memory present for the session
_t5 = _inst_obj("plain turn")
_r5 = lp.transforms._ws_omit(_t5, agent_id=None)
check("sticky: no agent_id (main line) never replays remembered actions",
      _r5 is None and "MARKER-CLAUDEMD" in _t5["messages"][0]["content"][0]["text"])
# _ws_forget drops the session memory (the pinger sweep hook)
lp.transforms._ws_forget("sess-sticky")
check("_ws_forget clears the session's sticky spawn memory",
      "sess-sticky" not in lp.transforms._WS_SPAWN_MEMORY)
lp.transforms._WS_SPAWN_MEMORY.clear()
lp.transforms.WS_OMIT_DEFAULT = _save_sticky_default
lp.transforms.WS_OMIT = False

# --- wirescope: TOOL-ROSTER trim (tools / strip-tools / keep-tools) -------------
# Let a spawner trim a subagent's tool roster on the wire (the biggest token
# lever) to customize a predefined agent without editing its file. `tools` =
# allowlist (keep only), `strip-tools` = denylist, `keep-tools` = override.
# Same spawn/body/sticky plumbing as omit; tools[] mutation is request-side only.
lp.transforms.WS_STRIP_TOOLS = True
lp.transforms._WS_SPAWN_MEMORY.clear()
_save_td = lp.transforms.WS_OMIT_DEFAULT
lp.transforms.WS_OMIT_DEFAULT = []          # isolate from the operator floor
def _tools_obj(prompt, names=("Read", "Edit", "Bash", "Grep", "WebFetch"),
               sid="sess-tools"):
    return {"system": [{"type": "text", "text": _cbh + "You are a probe"}],
            "metadata": {"user_id": json.dumps({"session_id": sid})},
            "tools": [{"name": n} for n in names],
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": _reminder},
                {"type": "text", "text": prompt}]}]}
# resolver: allowlist last-wins, denylist accumulates, keep-tools cancels
check("tool resolver: `tools` SETS the allowlist (last directive wins)",
      lp.transforms._ws_resolve_tools([("tools", "Read,Edit"), ("tools", "Read Grep")])
      == {"allow": {"read", "grep"}, "drop": set()})
check("tool resolver: strip-tools accumulates the denylist, keep-tools cancels",
      lp.transforms._ws_resolve_tools(
          [("strip-tools", "Bash WebFetch"), ("keep-tools", "bash")])
      == {"allow": None, "drop": {"webfetch"}})
check("tool resolver: keep-tools re-admits a name to an active allowlist",
      lp.transforms._ws_resolve_tools(
          [("tools", "Read"), ("keep-tools", "Edit")])["allow"] == {"read", "edit"})
# allowlist apply (case-insensitive match against the canonical-case roster)
_ta = _tools_obj("[wirescope:tools read,edit]\nDo it", sid="sess-ta")
_tar = lp.transforms._ws_strip_tools(_ta, agent_id="T1")
check("allowlist keeps ONLY the named tools (case-insensitive), drops the rest",
      _tar and sorted(_tar["kept"]) == ["Edit", "Read"]
      and {t["name"] for t in _ta["tools"]} == {"Read", "Edit"}
      and set(_tar["removed"]) == {"Bash", "Grep", "WebFetch"})
# denylist apply
_td = _tools_obj("[wirescope:strip-tools Bash,WebFetch]\nDo it", sid="sess-td")
_tdr = lp.transforms._ws_strip_tools(_td, agent_id="T2")
check("denylist removes only the named tools, keeps the rest",
      _tdr and set(_tdr["removed"]) == {"Bash", "WebFetch"}
      and {t["name"] for t in _td["tools"]} == {"Read", "Edit", "Grep"})
# precedence: a spawn keep-tools overrides a body strip-tools
_tp = {"system": [{"type": "text",
                   "text": _cbh + "\n[wirescope:strip-tools Bash]\nYou are a probe"}],
       "metadata": {"user_id": json.dumps({"session_id": "sess-tp"})},
       "tools": [{"name": n} for n in ("Read", "Bash", "Edit")],
       "messages": [{"role": "user", "content": [
           {"type": "text", "text": _reminder},
           {"type": "text", "text": "[wirescope:keep-tools Bash]\nDo it"}]}]}
_tpr = lp.transforms._ws_strip_tools(_tp, agent_id="TP")
check("spawn keep-tools overrides a body strip-tools (precedence spawn > body)",
      _tpr is None and "Bash" in {t["name"] for t in _tp["tools"]})
# STICKY: a tool trim persists to a directive-less continuation turn of the instance
_ts1 = _tools_obj("[wirescope:strip-tools Bash]\nDo it", sid="sess-tsticky")
lp.transforms._ws_strip_tools(_ts1, agent_id="TS")
_ts2 = _tools_obj("a follow-up question", sid="sess-tsticky")
_ts2r = lp.transforms._ws_strip_tools(_ts2, agent_id="TS")
check("sticky: tool trim persists to a directive-less continuation turn",
      _ts2r and _ts2r["removed"] == ["Bash"]
      and "Bash" not in {t["name"] for t in _ts2["tools"]})
# fail-safe: a directive that matches no tool over-strips nothing (logged miss)
_tm = _tools_obj("[wirescope:strip-tools Nonesuch]\nx", sid="sess-tm")
_tmr = lp.transforms._ws_strip_tools(_tm, agent_id="TM")
check("a tool directive matching nothing is a fail-safe miss (no over-strip)",
      _tmr and _tmr.get("miss") and _tmr["removed"] == [] and len(_tm["tools"]) == 5)
check("no tool directive -> no-op (None)",
      lp.transforms._ws_strip_tools(
          _tools_obj("plain prompt", sid="sess-tn"), agent_id="TN") is None)
lp.transforms.WS_STRIP_TOOLS = False
check("WS_STRIP_TOOLS=off is the deployment kill-switch (no trim)",
      lp.transforms._ws_strip_tools(
          _tools_obj("[wirescope:tools Read]\nx", sid="sess-toff"), agent_id="TO") is None)
lp.transforms.WS_STRIP_TOOLS = True
lp.transforms._WS_SPAWN_MEMORY.clear()
lp.transforms.WS_OMIT_DEFAULT = _save_td

# --- subagent attribution: fingerprint guard vs leaked parent turns -------------
# Wire-confirmed (clodex session 01fc35be, 2026-06-14): a PARENT turn can arrive
# flagged cc_is_subagent=true carrying a STALE agent-id, but its body-derived
# cc_version fingerprint still matches the parent. Fail closed: a sub-flagged turn
# whose fingerprint == the session main line is NOT a genuine subagent, so it can
# neither clobber a sub bucket nor replay sticky wirescope memory.
lp.writer._SESSION_MAIN_FP.clear()
_FPMAIN = "x-anthropic-billing-header: cc_version=2.1.177.79a; cc_entrypoint=cli;"
_FPLEAK = "x-anthropic-billing-header: cc_version=2.1.177.79a; cc_entrypoint=cli; cc_is_subagent=true;"
_FPSUB  = "x-anthropic-billing-header: cc_version=2.1.177.2bb; cc_entrypoint=cli; cc_is_subagent=true;"
def _fp_obj(billing, sid="sess-fpg", prompt="do it"):
    return {"model": "claude-x", "metadata": {"user_id": json.dumps({"session_id": sid})},
            "system": [{"type": "text", "text": billing + "\nYou are Claude Code"}],
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": _reminder},
                {"type": "text", "text": prompt}]}]}
check("_billing_fingerprint extracts the cc_version content hash",
      lp.writer._billing_fingerprint(_fp_obj(_FPMAIN)) == "2.1.177.79a")
check("a main-line turn is never a genuine subagent",
      lp.writer._genuine_subagent(_fp_obj(_FPMAIN)) is False)
lp.writer._note_main_fingerprint("sess-fpg", _fp_obj(_FPMAIN))
check("sub-flagged turn whose fingerprint MATCHES the main line is rejected (leaked)",
      lp.writer._genuine_subagent(_fp_obj(_FPLEAK)) is False)
check("sub-flagged turn with its OWN fingerprint is a genuine subagent",
      lp.writer._genuine_subagent(_fp_obj(_FPSUB)) is True)
check("classify: a leaked parent turn is 'parent', not 'subagent'",
      lp.writer._classify_role(_fp_obj(_FPLEAK)) == "parent")
check("classify: a genuine subagent turn is 'subagent'",
      lp.writer._classify_role(_fp_obj(_FPSUB)) == "subagent")
# end to end through meta: a genuine haiku sub establishes the bucket; the leaked
# sonnet turn (fp==main, stale agent-id aSUB) is reclassified parent and must NOT
# clobber the haiku sub's model/last-request — the exact wire bug.
fpsid = "sess-fpg2"; lp.writer._SESSION_MAIN_FP.clear()
lp._capture_session_meta(fpsid, _fp_obj(_FPMAIN, sid=fpsid), "claude-sonnet-4-6", role="parent")
_go = _fp_obj(_FPSUB, sid=fpsid)
lp._capture_session_meta(fpsid, _go, "claude-haiku-4-5",
                         role=lp.writer._classify_role(_go), agent_id="aSUB")
_lk2 = _fp_obj(_FPLEAK, sid=fpsid)
lp._capture_session_meta(fpsid, _lk2, "claude-sonnet-4-6",
                         role=lp.writer._classify_role(_lk2), agent_id="aSUB")
lp._WRITE_Q.join()
_fpsubs = lp._status_snapshot(session=fpsid)["sessions"][0].get("sub_agents") or []
check("meta: leaked sonnet turn does NOT clobber the haiku sub bucket (model/count)",
      len(_fpsubs) == 1 and _fpsubs[0]["model"] == "claude-haiku-4-5"
      and _fpsubs[0]["requests"] == 1)
# sticky/operator memory never replays onto a leaked parent turn (the
# _genuine_subagent gate blocks it even though the stored fingerprint would match)
lp.transforms.WS_OMIT = True
lp.transforms._WS_SPAWN_MEMORY[fpsid] = {"aSUB": ("2.1.177.79a", [("omit", "claudemd")])}
_lk3 = _fp_obj(_FPLEAK, sid=fpsid)
_lkr = lp.transforms._ws_omit(_lk3, agent_id="aSUB")
check("sticky: a leaked parent turn does NOT replay the sub's remembered omit",
      (_lkr is None or _lkr.get("omitted") == [])
      and "MARKER-CLAUDEMD" in _lk3["messages"][0]["content"][0]["text"])
# ...but the genuine sub instance (matching stored fingerprint) still does
lp.transforms._WS_SPAWN_MEMORY[fpsid] = {"aSUB": ("2.1.177.2bb", [("omit", "claudemd")])}
_g2 = _fp_obj(_FPSUB, sid=fpsid)
_gr = lp.transforms._ws_omit(_g2, agent_id="aSUB")
check("sticky: a genuine sub instance still replays its remembered omit (control)",
      _gr and _gr.get("omitted") == ["claudemd"]
      and "MARKER-CLAUDEMD" not in _g2["messages"][0]["content"][0]["text"])
# defense-in-depth (caching's spec): a GENUINE sub turn that reuses an agent-id
# whose remembered lineage fingerprint DIFFERS -> fail closed, no cross-instance
# replay (the residual case _genuine_subagent alone can't catch).
lp.transforms._WS_SPAWN_MEMORY[fpsid] = {"aSUB": ("2.1.177.OLD", [("omit", "claudemd")])}
_g3 = _fp_obj(_FPSUB, sid=fpsid)        # genuine (fp 2bb) but stored lineage = OLD
_g3r = lp.transforms._ws_omit(_g3, agent_id="aSUB")
check("sticky: agent-id reuse across lineages fails closed (fingerprint mismatch)",
      (_g3r is None or _g3r.get("omitted") == [])
      and "MARKER-CLAUDEMD" in _g3["messages"][0]["content"][0]["text"])
lp.transforms.WS_OMIT = False
lp.transforms._WS_SPAWN_MEMORY.clear()

# --- agent-id trigger: proxy/teammate-spawned subagents (no cc_is_subagent) -----
# Wire-confirmed (logs_main f9f79cbb, 2026-06-19): an `opsguru2@session-…` agent
# carries ONLY the x-claude-code-agent-id header, never cc_is_subagent (it's a
# top-level CLI process). The classifier must file it as a subagent via the
# agent-id — else its turns are absorbed into the parent main line AND flip the
# session TTL to the subagent 5m. Same fingerprint backstop guards a leaked id.
lp.writer._SESSION_MAIN_FP.clear()
_AIDMAIN = "x-anthropic-billing-header: cc_version=2.1.183.f10; cc_entrypoint=cli;"   # no sub flag
_AIDSUB  = "x-anthropic-billing-header: cc_version=2.1.183.551; cc_entrypoint=cli;"   # no flag, diff fp
lp.writer._note_main_fingerprint("sess-aid", _fp_obj(_AIDMAIN, sid="sess-aid"))
check("agent-id: a turn with ONLY an agent-id (no cc flag) + diverging fp is a genuine subagent",
      lp.writer._genuine_subagent(_fp_obj(_AIDSUB, sid="sess-aid"),
                                  agent_id="opsguru2@session-x") is True)
check("agent-id: classify files it as 'subagent' (was wrongly absorbed as parent/unknown)",
      lp.writer._classify_role(_fp_obj(_AIDSUB, sid="sess-aid"),
                               agent_id="opsguru2@session-x") == "subagent")
check("agent-id: a turn with NO agent-id and NO cc flag stays main line (regression)",
      lp.writer._genuine_subagent(_fp_obj(_AIDMAIN, sid="sess-aid")) is False
      and lp.writer._classify_role(_fp_obj(_AIDMAIN, sid="sess-aid")) == "parent")
check("agent-id: leaked parent (agent-id present but fp==main) still classifies 'parent'",
      lp.writer._classify_role(_fp_obj(_AIDMAIN, sid="sess-aid"),
                               agent_id="opsguru2@session-x") == "parent")
lp.writer._SESSION_MAIN_FP.clear()
lp.writer._SESSION_MAIN_FP.clear()

# --- wirescope: spawner discovery hint (WS_SPAWNER_HINT, opt-in, model-visible) --
# The one place wirescope adds proxy-authored visible text: a constant
# SELF-CONTAINED grammar block (the recipient is in its own cwd and can't open the
# proxy-side WIRESCOPE.md, so the syntax is inline, not a file pointer), only for a
# main agent that can actually spawn (Agent/Task tool), never a subagent, off by default.
_save_hint = lp.transforms.WS_SPAWNER_HINT
lp.transforms.WS_SPAWNER_HINT = True
def _spawner_obj(tools=("Agent", "Read"), sysflag="You are Claude Code"):
    return {"system": [{"type": "text", "text": sysflag}],
            "tools": [{"name": n} for n in tools],
            "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]}
_hobj = _spawner_obj()
_hres = lp.transforms._ws_spawner_hint(_hobj)
check("spawner hint appends a trailing system block for a main agent with a spawn tool",
      _hres and _hres["injected"] and "[wirescope]" in _hobj["system"][-1]["text"]
      and len(_hobj["system"]) == 2)
check("spawner hint is idempotent (second pass no-ops, no duplicate block)",
      lp.transforms._ws_spawner_hint(_hobj) is None and len(_hobj["system"]) == 2)
check("spawner hint is self-contained grammar (carries usable verbs inline, not just a file pointer)",
      all(tok in _hobj["system"][-1]["text"]
          for tok in ("[wirescope:omit", "[wirescope:keep", "[wirescope:replace",
                      "[wirescope:agent-name", "[wirescope:tools",
                      "[wirescope:strip-tools", "[wirescope:keep-tools"))
      and "WIRESCOPE.md" not in _hobj["system"][-1]["text"])
check("hint surfaces tool-trim as capability, never a strategy push (mixed register)",
      "minimize" not in _hobj["system"][-1]["text"].lower()
      and "apply per your own strategy" in _hobj["system"][-1]["text"])
check("spawn tool 'Task' (vanilla Claude Code) also triggers the hint",
      lp.transforms._ws_spawner_hint(_spawner_obj(tools=("Task", "Read"))) is not None)
check("no hint for a main agent WITHOUT a spawn tool (Agent/Task absent)",
      lp.transforms._ws_spawner_hint(_spawner_obj(tools=("Read", "Bash"))) is None)
check("no hint for a subagent (cc_is_subagent), even with a spawn tool",
      lp.transforms._ws_spawner_hint(_spawner_obj(sysflag="cc_is_subagent=true")) is None)
check("hint with NO marked system block injects unmarked (marker_moved False, no marker invented)",
      _hres.get("marker_moved") is False and "cache_control" not in _hobj["system"][-1])
# marker migration: hint must ride INSIDE the marked system prefix (fleet-shared
# segment), inheriting the LAST system marker — move, never add (budget is the CLI's)
def _marked_spawner_obj():
    o = _spawner_obj()
    o["system"] = [
        {"type": "text", "text": "You are Claude Code"},
        {"type": "text", "text": "preamble",
         "cache_control": {"type": "ephemeral", "ttl": "1h"}},
        {"type": "text", "text": "big agent prompt",
         "cache_control": {"type": "ephemeral", "ttl": "1h"}}]
    return o
_mobj = _marked_spawner_obj()
_mres = lp.transforms._ws_spawner_hint(_mobj)
check("hint MIGRATES the last system cache marker onto itself (donor stripped, ttl preserved)",
      _mres == {"injected": True, "marker_moved": True}
      and "cache_control" not in _mobj["system"][2]
      and _mobj["system"][-1].get("cache_control") == {"type": "ephemeral", "ttl": "1h"})
check("marker migration is a MOVE not an ADD (system marker count unchanged)",
      sum(1 for b in _mobj["system"] if b.get("cache_control")) == 2)
check("earlier system markers untouched by the migration",
      _mobj["system"][1].get("cache_control") == {"type": "ephemeral", "ttl": "1h"})
lp.transforms.WS_SPAWNER_HINT = False
check("spawner hint is off by default -> no-op",
      lp.transforms._ws_spawner_hint(_spawner_obj()) is None)

# --- per-agent /_hint override (A/B invisibility gate) ---------------------------
# Route-keyed override beats the global in BOTH directions; clear falls back;
# persisted + reloadable (an arm must survive a proxy restart un-flipped).
lp.transforms._HINT_OVERRIDE.clear()
lp.transforms.WS_SPAWNER_HINT = True
lp.transforms._hint_set_override("ab-control", False)
check("hint override OFF beats global ON (the clueless control arm)",
      lp.transforms._ws_spawner_hint(_spawner_obj(), agent="ab-control") is None)
check("other agents on the same port still get the global-ON hint",
      lp.transforms._ws_spawner_hint(_spawner_obj(), agent="ab-optimized") is not None)
lp.transforms.WS_SPAWNER_HINT = False
lp.transforms._hint_set_override("ab-optimized", True)
check("hint override ON beats global OFF (opt one agent in)",
      lp.transforms._ws_spawner_hint(_spawner_obj(), agent="ab-optimized") is not None)
check("agent=None (unrouted) can't match an override -> global applies",
      lp.transforms._ws_spawner_hint(_spawner_obj(), agent=None) is None)
check("clear drops the override -> global default applies again",
      lp.transforms._hint_set_override("ab-optimized", None) is None
      and lp.transforms._ws_spawner_hint(_spawner_obj(), agent="ab-optimized") is None)
_hint_row = lp.store.db().execute(
    "SELECT enabled FROM hint_override WHERE owner=? AND agent=?",
    (lp.store.OWNER, "ab-control")).fetchone()
check("hint override persists to SQLite (owner-scoped row, enabled=0)",
      _hint_row is not None and _hint_row[0] == 0)
lp.transforms._HINT_OVERRIDE.clear()                        # simulate a restart
check("restore reloads hint overrides (arm can't flip across a restart)",
      lp.restore._restore_hint_overrides() >= 1
      and lp.transforms._HINT_OVERRIDE.get("ab-control") == 0)
lp.transforms._hint_set_override("ab-control", None)
check("clear also deletes the persisted row",
      lp.store.db().execute(
          "SELECT 1 FROM hint_override WHERE owner=? AND agent=?",
          (lp.store.OWNER, "ab-control")).fetchone() is None)
lp.transforms._HINT_OVERRIDE.clear()
lp.transforms.WS_SPAWNER_HINT = _save_hint

# --- _classify_role: billing-header cc_is_subagent backstop ----------------------
# A CUSTOM .claude/agents subagent matches no signature and its prose says
# "Claude Code" — without the header flag it used to be mislabeled "parent" and
# clobbered the durable main line. The cc_is_subagent=true header is ground truth.
_bh = "x-anthropic-billing-header: cc_entrypoint=cli; cc_is_subagent=true; "
custom_sub = {"system": [{"type": "text", "text": _cbh + "You are Claude Code, custom probe agent."}]}
check("custom subagent (header-flagged, no signature) -> 'subagent', not 'parent'",
      lp._classify_role(custom_sub) == "subagent"
      and lp._is_subagent_role("subagent"))
check("named builtin subagent still wins by signature over generic bucket",
      lp._classify_role({"system": [{"type": "text", "text": _cbh + "agent for Claude Code"}]})
      == "general-purpose")
check("routed MAIN agent (no header flag) stays 'parent'",
      lp._classify_role({"system": [{"type": "text",
          "text": "x-anthropic-billing-header: cc_entrypoint=cli; You are Claude Code"}]})
      == "parent")

# --- context.input_tokens: wire-measured context size on /_status ----------------
# The number /_session renders as "context = X tok" (cache_read + cache_write +
# uncached input of the last turn) must also be in the polled /_status context.
check("_input_token_total sums read + write(5m+1h) + input",
      lp._input_token_total({"cache_read_input_tokens": 150000,
                             "cache_write_5m_tokens": 8000,
                             "cache_write_1h_tokens": 2000,
                             "input_tokens": 1800}) == 161800)
check("_input_token_total uses flat write when 5m/1h absent",
      lp._input_token_total({"cache_read_input_tokens": 100,
                             "cache_write_flat_tokens": 50,
                             "input_tokens": 10}) == 160)
check("_input_token_total is None with no usage", lp._input_token_total(None) is None)
ctxsid = "c0ffee00-0000-0000-0000-000000000000"
lp._capture_session_meta(ctxsid,
                         {"system": [{"type": "text", "text": "You are Claude Code"}],
                          "messages": [{"role": "user", "content": "go"}]},
                         "claude-opus-4-8", role="parent")
lp._WRITE_Q.join()
lp._CONTEXT_STATS[ctxsid] = {"turns_in_context": 30, "n_messages": 238,
                            "max_tool_result_chars": 7123, "ts": 1.0}
lp._LAST_USAGE[ctxsid] = {"cache_read_input_tokens": 150000, "cache_write_5m_tokens": 8000,
                         "cache_write_1h_tokens": 2000, "input_tokens": 1800, "ts": 2.0}
ctx = lp._status_snapshot(session=ctxsid)["sessions"][0]["context"]
check("/_status context carries input_tokens AND keeps the heaviness fields",
      ctx["input_tokens"] == 161800 and ctx["turns_in_context"] == 30
      and ctx["n_messages"] == 238)
# /_session header and /_status report the SAME number (shared helper)
spg = lp._render_session_html(ctxsid, {"obj": {"messages": []}, "ts": 2.0},
                              lp._status_snapshot(session=ctxsid),
                              usage=lp._LAST_USAGE[ctxsid])
check("/_session 'context = X tok' matches /_status input_tokens (161.8k)",
      "context = 161.8k tok" in spg)

# --- session meta: cwd extraction + title-call detection -------------------------
check("cwd from system text", lp._extract_cwd(
    {"system": [{"type": "text",
                 "text": "# Environment\nPrimary working directory: /Users/x/proj\n"}],
     "messages": []}) == "/Users/x/proj")
check("cwd from msg0 bundle (headless)", lp._extract_cwd(
    {"system": "You are an agent.",
     "messages": [msg("user", "<system-reminder>\n# Environment\n"
                              "Primary working directory: /tmp/headless\n")]})
      == "/tmp/headless")
check("no env block -> None", lp._extract_cwd(
    {"system": "custom", "messages": [msg("user", "2+2")]}) is None)
check("title call detected", lp._is_title_call(
    {"tools": [], "system": [
        {"type": "text", "text": "x-anthropic-billing-header: cch=1;"},
        {"type": "text", "text": "Generate a concise, sentence-case title (3-7 words)…"}],
     "messages": []}) is True)
check("main-agent turn (has tools) is NOT a title call", lp._is_title_call(
    {"tools": [{"name": "Bash"}],
     "system": [{"type": "text", "text": "Generate a concise, sentence-case title"}],
     "messages": []}) is False)

# --- probe (quota/health) side-call detection -------------------------------------
# An editor's startup "quota" ping: 1 bare user message, no system, no tools,
# max_tokens:1. Must be recognized so it never owns the durable session state.
check("quota probe detected", lp._is_probe_call(
    {"max_tokens": 1, "messages": [{"role": "user", "content": "quota"}]}) is True)
check("probe with empty system/tools still a probe", lp._is_probe_call(
    {"system": [], "tools": [], "max_tokens": 4,
     "messages": [{"role": "user", "content": "ping"}]}) is True)
check("real agent turn (system+tools) is NOT a probe", lp._is_probe_call(
    {"system": [{"type": "text", "text": "You are Claude Code"}],
     "tools": [{"name": "Bash"}], "max_tokens": 8000,
     "messages": [{"role": "user", "content": "2+2"}]}) is False)
check("large max_tokens is NOT a probe", lp._is_probe_call(
    {"max_tokens": 1000, "messages": [{"role": "user", "content": "hi"}]}) is False)
check("no max_tokens is NOT a probe (e.g. a count_tokens-shaped body)",
      lp._is_probe_call({"messages": [{"role": "user", "content": "x"}]}) is False)
check("multi-message body is NOT a probe", lp._is_probe_call(
    {"max_tokens": 1, "messages": [{"role": "user", "content": "a"},
                                   {"role": "assistant", "content": "b"}]}) is False)

# --- auto-mode permission classifier side-call ------------------------------------
# A seat launched WITHOUT --dangerously-skip-permissions grades every tool call
# with a tool-less one-shot on a cheaper model (127k-char "security monitor"
# system prompt, one <transcript> user message, max_tokens 64 / stop </severity>).
# It shares the seat's session_id and used to classify as a parent turn: it
# became the replayable last request, so /_session, /_context and the model on
# /_status showed the monitor instead of the seat (clodex-ios hand t7, 2026-09-10:
# 46 of 122 requests, $0.64 of $7.25).
_cls_sys = [{"type": "text", "text": "x-anthropic-billing-header: cc_version=2.1.267;"},
            {"type": "text", "cache_control": {"type": "ephemeral", "ttl": "1h"},
             "text": "You are a security monitor for autonomous AI coding agents.\n\n## Context\n…"},
            {"type": "text", "text": "\n\n## Session Context\n- **User identity**: `u`."}]
cls_req = {"model": "claude-sonnet-5", "max_tokens": 64, "stop_sequences": ["</severity>"],
           "system": _cls_sys, "thinking": {"type": "disabled"},
           "messages": [{"role": "user", "content": [
               {"type": "text", "text": "<transcript>\n"},
               {"type": "text", "text": '{"Bash":"git status"}\n'}]}]}
check("classifier stage-1 call detected", lp._is_classifier_call(cls_req) is True)
check("classifier stage-2 call (8192 max_tokens, no stop) detected",
      lp._is_classifier_call({**cls_req, "max_tokens": 8192, "stop_sequences": []}) is True)
check("a seat turn carrying tools is NOT a classifier call even with that prose",
      lp._is_classifier_call({**cls_req, "tools": [{"name": "Bash"}]}) is False)
check("a seat whose prompt merely MENTIONS the monitor line is NOT one",
      lp._is_classifier_call({"system": [{"type": "text", "text":
          "You are Claude Code. Note: You are a security monitor for autonomous AI coding agents is a phrase."}],
          "messages": []}) is False)
check("string-form system prompt detected too",
      lp._is_classifier_call({"system": _cls_sys[1]["text"], "messages": []}) is True)
check("_transient_kind vocabulary: classifier / title / probe / None",
      lp._transient_kind(cls_req) == "classifier"
      and lp._transient_kind({"system": [{"type": "text",
                             "text": "Generate a concise, sentence-case title (3-7 words)"}],
                             "messages": []}) == "title"
      and lp._transient_kind({"max_tokens": 1, "messages": [{"role": "user", "content": "quota"}]}) == "probe"
      and lp._transient_kind({"system": [{"type": "text", "text": "You are Claude Code"}],
                             "tools": [{"name": "Bash"}], "max_tokens": 8000,
                             "messages": [{"role": "user", "content": "2+2"}]}) is None)
check("the classifier is role=parent on the wire (tool-less, mentions Claude Code) — the "
      "side-call gate, not the role, is what keeps it off the main line",
      lp._classify_role({**cls_req, "system": [{"type": "text", "text":
          _cls_sys[1]["text"] + "\n- **Primary use of Claude Code**: software development"}]})
      in ("parent", "unknown"))
# priced apart, never a turn
cls_bill = lp._billing("messages", model_resolved="claude-sonnet-5",
                       usage_final={"input_tokens": 90, "output_tokens": 9,
                                    "cache_read_input_tokens": 43_000,
                                    "cache_creation": {"ephemeral_5m_input_tokens": 0,
                                                       "ephemeral_1h_input_tokens": 387}})
tot_cls = lp._new_totals()
lp._bump(tot_cls, cls_bill, stop={"stop_reason": "stop_sequence", "is_turn": False,
                                  "keepwarm": False, "sidecall": "classifier"})
lp._bump(tot_cls, cls_bill, stop={"stop_reason": "end_turn", "is_turn": True, "sidecall": None})
check("a classifier call is inside requests/est_usd AND priced apart under classifier",
      tot_cls["requests"] == 2 and tot_cls["classifier"]["requests"] == 1
      and tot_cls["classifier"]["est_usd"] == cls_bill["est_usd"]
      and tot_cls["keepwarm"]["requests"] == 0
      and tot_cls["est_usd"] == round(2 * cls_bill["est_usd"], 6)
      and tot_cls["turns"] == 1)
tot_old_cls = {k: v for k, v in lp._new_totals().items() if k != "classifier"}
lp._bump(tot_old_cls, cls_bill, stop={"sidecall": "classifier"})
check("totals restored from a pre-feature snapshot grow the classifier bucket",
      tot_old_cls["classifier"]["requests"] == 1)
lp._upsert_session_meta("sess-cls-1", cwd="/tmp/cls", model="claude-opus-5")
lp._bump(lp._SESSION_TOTALS["sess-cls-1"], cls_bill, stop={"sidecall": "classifier"})
st_cls = lp._status_snapshot(session="sess-cls-1")["sessions"][0]
check("/_status cost.classifier exposes the apart-priced bucket",
      st_cls["cost"]["classifier"]["requests"] == 1
      and st_cls["cost"]["classifier"]["est_usd"] == cls_bill["est_usd"])
# the identity gate: a classifier call on an opus seat must not flip the model
psid_cls = "c1a55f1e-0000-1111-2222-333333333333"
lp._capture_session_meta(psid_cls,
                         {"system": [{"type": "text", "text": "You are Claude Code"}],
                          "tools": [{"name": "Bash"}],
                          "messages": [{"role": "user", "content": "real work"}]},
                         "claude-opus-5", role="parent")
lp._WRITE_Q.join()
lp._capture_session_meta(psid_cls, cls_req, "claude-sonnet-5", role="parent",
                         side_call=(lp._transient_kind(cls_req) is not None))
lp._WRITE_Q.join()
st_cls2 = lp._status_snapshot(session=psid_cls)["sessions"][0]
check("classifier side-call does NOT overwrite the seat's model (stays opus, not sonnet)",
      st_cls2["model"] == "claude-opus-5")
check("report.is_classifier_pair reads the summary tag, falls back to the body shape",
      lp.report.is_classifier_pair({"summ": {"sidecall": "classifier"}}) is True
      and lp.report.is_classifier_pair({"summ": {"sidecall": None}, "body": cls_req}) is False
      and lp.report.is_classifier_pair({"summ": {}, "body": cls_req}) is True
      and lp.report.is_classifier_pair({"summ": {}, "body": {"tools": [{"name": "Bash"}]}}) is False)
# A pair with NO body and NO path must not explode and must not read disk: these
# two helpers are module surface and get called on hand-built dicts. (Regression:
# the receipts-first pass moved the body behind _pair_body, which reads p["path"].)
check("report pair helpers tolerate a pair with neither body nor path",
      lp.report.is_classifier_pair({"summ": {}}) is False
      and lp.report.is_keepwarm_pair({"summ": {}}) is False)

# --- keep-warm ping detection + apart-pricing -----------------------------------
# Both pingers replay the seat's full request (tools + system + history) at
# max_tokens:1. It is billed, it is not a turn, and until it was priced apart
# a 60s ping loop read as ordinary traffic (152 pings / $7.53, 2026-09-09).
seat_req = {"system": [{"type": "text", "text": "You are Claude Code"}],
            "tools": [{"name": "Bash"}], "max_tokens": 1,
            "messages": [{"role": "user", "content": "a"},
                         {"role": "assistant", "content": "b"},
                         {"role": "user", "content": "c"}]}
check("seat request at max_tokens:1 is a keep-warm ping",
      lp._is_keepwarm_ping(seat_req) is True)
check("the same seat request at a real max_tokens is not",
      lp._is_keepwarm_ping({**seat_req, "max_tokens": 32000}) is False)
check("a tool-less 1-token body is the quota probe, not a ping",
      lp._is_keepwarm_ping({"max_tokens": 1, "messages": [{"role": "user", "content": "quota"}]}) is False
      and lp._is_probe_call({"max_tokens": 1, "messages": [{"role": "user", "content": "quota"}]}) is True)
kw_bill = lp._billing("messages", model_resolved="claude-fable-5",
                      usage_final={"input_tokens": 2000, "output_tokens": 1,
                                   "cache_read_input_tokens": 100_000,
                                   "cache_creation": {"ephemeral_5m_input_tokens": 0,
                                                      "ephemeral_1h_input_tokens": 0}})
tot_kw = lp._new_totals()
lp._bump(tot_kw, kw_bill, stop={"stop_reason": "max_tokens", "is_turn": False, "keepwarm": True})
lp._bump(tot_kw, kw_bill, stop={"stop_reason": "end_turn", "is_turn": True})
check("a ping is inside requests/est_usd AND priced apart under keepwarm",
      tot_kw["requests"] == 2 and tot_kw["keepwarm"]["requests"] == 1
      and tot_kw["keepwarm"]["est_usd"] == kw_bill["est_usd"]
      and tot_kw["est_usd"] == round(2 * kw_bill["est_usd"], 6))
check("a ping never counts as a turn; the real turn still does",
      tot_kw["turns"] == 1)
check("keepwarm bucket carries read / uncached / write tokens (write stays 0 on a clean ping)",
      tot_kw["keepwarm"]["cache_read_tokens"] == 100_000
      and tot_kw["keepwarm"]["input_tokens"] == 2000
      and tot_kw["keepwarm"]["write_tokens"] == 0)
tot_old = {k: v for k, v in lp._new_totals().items() if k != "keepwarm"}   # pre-feature _session.json
lp._bump(tot_old, kw_bill, stop={"keepwarm": True})
check("totals restored from a pre-feature snapshot grow the bucket on first ping",
      tot_old["keepwarm"]["requests"] == 1)
lp._upsert_session_meta("sess-kw-1", cwd="/tmp/kw", model="claude-fable-5")
lp._bump(lp._SESSION_TOTALS["sess-kw-1"], kw_bill, stop={"keepwarm": True})
st_kw = lp._status_snapshot(session="sess-kw-1")["sessions"][0]
check("/_status cost.keepwarm exposes the apart-priced bucket",
      st_kw["cost"]["keepwarm"]["requests"] == 1
      and st_kw["cost"]["keepwarm"]["est_usd"] == kw_bill["est_usd"])

# --- a probe must not resurrect an ended session nor clobber its identity ----------
# The post-restart "odd page": SessionEnd stamps _ENDED, then the editor's quota
# probe arrives on the same session_id. With side_call=True it stays transient.
psid_probe = "9c0ffee0-0000-1111-2222-333333333333"
lp._capture_session_meta(psid_probe,
                         {"system": [{"type": "text", "text": "You are Claude Code"}],
                          "messages": [{"role": "user", "content": "real work"}]},
                         "claude-opus-4-8", role="parent")
lp._WRITE_Q.join()
lp._ENDED[psid_probe] = {"ts": time.time(), "reason": "clear"}
lp._capture_session_meta(psid_probe,
                         {"max_tokens": 1, "messages": [{"role": "user", "content": "quota"}]},
                         "claude-haiku-4-5", role="unknown", side_call=True)
lp._WRITE_Q.join()
st_probe = lp._status_snapshot(session=psid_probe)["sessions"][0]
check("probe does NOT resurrect an ended session",
      psid_probe in lp._ENDED)
check("probe does NOT overwrite the session's model (stays opus, not haiku)",
      st_probe["model"] == "claude-opus-4-8")
# a real turn on the same ended session DOES resume + own identity
lp._capture_session_meta(psid_probe,
                         {"system": [{"type": "text", "text": "You are Claude Code"}],
                          "messages": [{"role": "user", "content": "back to work"}]},
                         "claude-opus-4-8", role="parent")
lp._WRITE_Q.join()
check("a real turn clears the ended marker (resume)", psid_probe not in lp._ENDED)

# --- restart-amnesia (item h): holds survive a restart ----------------------------
import asyncio  # noqa: E402

lp._arm_hold("sess-persist-1", "arm", 2.0)
with lp._HOLD_LOCK:
    lp._HOLD_STATE.clear()                  # simulate the restart: memory wiped
n = lp._restore_holds()
check("armed hold survives a simulated restart",
      n == 1 and "sess-persist-1" in lp._hold_snapshot())
lp._persist_hold_row("sess-persist-old",
                     {"until": time.time() - 5, "armed_at": time.time() - 7200,
                      "pings": 3, "failures": 0})
with lp._HOLD_LOCK:
    lp._HOLD_STATE.clear()
lp._restore_holds()
check("expired hold is NOT restored (row reaped)",
      "sess-persist-old" not in lp._hold_snapshot()
      and "sess-persist-1" in lp._hold_snapshot())
lp._arm_hold("sess-persist-1", "off", None)
with lp._HOLD_LOCK:
    lp._HOLD_STATE.clear()
check("disarm also deletes the persisted row", lp._restore_holds() == 0)

# --- restart-amnesia: last_request bodies persist, auth does NOT ------------------
lobj = compact_obj(sid="sess-lr-1")
lturn = {**lobj, "messages": lobj["messages"][:2]}
lp._record_warmth(lturn, {"cache_creation_input_tokens": 50})   # warm -> restorable
lp._cache_last_request("sess-lr-1", lturn,
                       {"authorization": "Bearer SECRET", "x-api-key": "sk-SECRET",
                        "anthropic-beta": "beta-1", "content-type": "application/json"},
                       "/v1/messages", account_uuid="acct-1")
lp._WRITE_Q.join()                          # the mirror write rides the writer thread
con6 = sqlite3.connect(os.environ["WARMTH_DB"])
lrow = con6.execute("SELECT headers, account_uuid, body FROM last_request "
                    "WHERE session_id='sess-lr-1'").fetchone()
con6.close()
check("last_request row persisted with account_uuid",
      lrow is not None and lrow[1] == "acct-1")
check("persisted headers exclude every secret (standing rule)",
      "SECRET" not in lrow[0] and "authorization" not in lrow[0].lower()
      and "anthropic-beta" in lrow[0])
with lp._LAST_REQUEST_LOCK:
    lp._LAST_REQUEST.clear()
    lp._ACCOUNT_AUTH.clear()                # restart: auth registry gone too
check("restore loads the body auth-less",
      lp._restore_last_requests() == 1
      and lp._LAST_REQUEST["sess-lr-1"]["needs_auth"] is True
      and lp._LAST_REQUEST["sess-lr-1"]["headers"].get("anthropic-beta") == "beta-1")
code_na, res_na = asyncio.run(lp._warm_session("sess-lr-1"))
check("ping declines cleanly (not a failure) while auth is missing",
      code_na == 200 and res_na.get("skipped") == "no_auth")
check("hold decision skips an auth-less entry (no ping slot burned)",
      lp._hold_decision(HOLD, True, warm_due, NOW, has_auth=False)[0] == "skip")
with lp._LAST_REQUEST_LOCK:                 # the account's next live turn donates
    lp._ACCOUNT_AUTH["acct-1"] = {"authorization": "Bearer FRESH"}
ent = lp._resolve_auth("sess-lr-1")
check("live traffic re-donates account-level auth to the restored entry",
      ent["needs_auth"] is False
      and ent["headers"]["authorization"] == "Bearer FRESH"
      and ent["headers"].get("anthropic-beta") == "beta-1")
lp._end_session("sess-lr-1", reason="clear")
con7 = sqlite3.connect(os.environ["WARMTH_DB"])
left = con7.execute("SELECT COUNT(*) FROM last_request "
                    "WHERE session_id='sess-lr-1'").fetchone()[0]
con7.close()
check("/_end retains the replayable entry + its mirror row (sweeper's job now)",
      left == 1 and "sess-lr-1" in lp._LAST_REQUEST)
# the staleness sweep reaps the ended session's whole debug bundle in step
# (make the prefix REALLY stale: drop its warmth row so the predicate falls
# back to the entry ts, which we backdate past ttl+grace)
with lp._LAST_REQUEST_LOCK:
    lp._LAST_REQUEST["sess-lr-1"]["ts"] = time.time() - 7200
    _h_lr = lp._prefix_hash(lp._LAST_REQUEST["sess-lr-1"]["obj"],
                            len(lp._LAST_REQUEST["sess-lr-1"]["obj"]["messages"]))
con7b = sqlite3.connect(os.environ["WARMTH_DB"])
con7b.execute("DELETE FROM warmth WHERE hash=?", (_h_lr,))
con7b.commit(); con7b.close()
lp._CONTEXT_STATS["sess-lr-1"] = {"turns_in_context": 1}
lp._LAST_RESPONSE["sess-lr-1"] = {"text": "bye"}
lp._sweep_state()
con8 = sqlite3.connect(os.environ["WARMTH_DB"])
left8 = con8.execute("SELECT COUNT(*) FROM last_request "
                     "WHERE session_id='sess-lr-1'").fetchone()[0]
con8.close()
check("sweep reaps stale entry + mirror + context + last answer together",
      left8 == 0 and "sess-lr-1" not in lp._LAST_REQUEST
      and "sess-lr-1" not in lp._CONTEXT_STATS
      and "sess-lr-1" not in lp._LAST_RESPONSE)
check("the ended marker outlives the sweep (durable identity, not runtime state)",
      lp._ENDED.get("sess-lr-1", {}).get("reason") == "clear")

# stale rows (cold past the grace) are reaped at restore, not resurrected
lp._persist_last_request_row("sess-lr-stale", "acct-1", "/v1/messages",
                             time.time() - 7200,
                             {"model": "m", "messages": [msg("user", "hi")]}, {})
with lp._LAST_REQUEST_LOCK:
    lp._LAST_REQUEST.clear()
lp._restore_last_requests()
check("stale last_request row is reaped at restore",
      "sess-lr-stale" not in lp._LAST_REQUEST)

# --- sweep age-purge: dead-owner last_request rows + session_bust rows ------------
# rows from a LOG_DIR that never boots again are invisible to the in-memory
# mirror delete; the ts-age purge (bounded by WARMTH_PURGE_SLACK) is the only
# thing that can ever reap them. session_bust rides the same purge.
con9 = sqlite3.connect(os.environ["WARMTH_DB"])
_slack = lp.pinger._WARMTH_PURGE_SLACK
con9.execute("INSERT OR REPLACE INTO last_request(owner, session_id, account_uuid, "
             "path, ts, body, headers) VALUES('/dead/owner','sess-dead-old',NULL,"
             "'/v1/messages',?,'{}','{}')", (time.time() - _slack - 3600,))
con9.execute("INSERT OR REPLACE INTO last_request(owner, session_id, account_uuid, "
             "path, ts, body, headers) VALUES('/dead/owner','sess-dead-fresh',NULL,"
             "'/v1/messages',?,'{}','{}')", (time.time() - 60,))
con9.execute("INSERT OR REPLACE INTO session_bust(session_id, tools, last_class, "
             "last_ts) VALUES('sess-bust-old',1,'tools',?)",
             (time.time() - _slack - 3600,))
con9.execute("INSERT OR REPLACE INTO session_bust(session_id, tools, last_class, "
             "last_ts) VALUES('sess-bust-fresh',1,'tools',?)", (time.time() - 60,))
con9.commit(); con9.close()
res_sw = lp._sweep_state()
con9b = sqlite3.connect(os.environ["WARMTH_DB"])
lr_left = {r[0] for r in con9b.execute(
    "SELECT session_id FROM last_request WHERE owner='/dead/owner'")}
bust_left = {r[0] for r in con9b.execute(
    "SELECT session_id FROM session_bust WHERE session_id LIKE 'sess-bust-%'")}
con9b.close()
check("sweep age-purges dead-owner last_request rows past the slack",
      res_sw["last_request_aged"] >= 1 and lr_left == {"sess-dead-fresh"})
check("sweep age-purges orphaned session_bust rows past the slack",
      res_sw["session_busts_dropped"] >= 1 and bust_left == {"sess-bust-fresh"})

# --- restart-amnesia: totals reload + since_start delta ---------------------------
import pathlib  # noqa: E402

(pathlib.Path(os.environ["LOG_DIR"]) / "sess-tot-1").mkdir(exist_ok=True)
(pathlib.Path(os.environ["LOG_DIR"]) / "_totals.json").write_text(
    json.dumps({**lp._new_totals(), "requests": 7, "est_usd": 1.25}))
(pathlib.Path(os.environ["LOG_DIR"]) / "sess-tot-1" / "_session.json").write_text(
    json.dumps({**lp._new_totals(), "requests": 3}))
restored_t, nsess = lp._restore_totals()
check("totals reload from the on-disk snapshots",
      restored_t and lp._TOTALS["requests"] == 7
      and lp._TOTALS["est_usd"] == 1.25 and nsess == 1
      and lp._SESSION_TOTALS["sess-tot-1"]["requests"] == 3)
lp._bump(lp._TOTALS, bill2)
check("since_start tracks only post-restart deltas",
      lp._since_start()["requests"] == 1 and lp._TOTALS["requests"] == 8)

# --- restart-amnesia: cwd hunt resumes only where needed --------------------------
lp._META_CWD_DONE.clear()
lp._restore_cwd_done()
check("sessions with a stored cwd skip the hunt after restart",
      "sess-meta-1" in lp._META_CWD_DONE)

# --- hold display: expected pings for THIS hold (duration/ttl, cap-bounded) -------
lp._arm_hold("sess-exp-1", "arm", 2.0)
st_exp = lp._status_snapshot(session="sess-exp-1")
check("hold reports expected_pings = hours/ttl (2h @ 1h default -> 2)",
      st_exp["sessions"][0]["hold"]["expected_pings"] == 2)

# the hold is IDLE INSURANCE: an organic turn re-anchors the WHOLE window
# (until = turn + armed hours), not just the ping counter — "/warm-cache 2"
# means "keep me warm until 2h after my LAST interaction, whenever that is".
with lp._HOLD_LOCK:
    lp._HOLD_STATE["sess-exp-1"]["pings"] = 2
    lp._HOLD_STATE["sess-exp-1"]["failures"] = 1
    _h = dict(lp._HOLD_STATE["sess-exp-1"])
_turn_ts = _h["armed_at"] + 3600              # organic turn 1h into the 2h hold
with lp._LAST_REQUEST_LOCK:
    lp._LAST_REQUEST["sess-exp-1"] = {
        "obj": {"messages": []}, "headers": {}, "path": "/v1/messages",
        "ts": _turn_ts, "account": None, "needs_auth": False}
lp._hold_note_real_turn("sess-exp-1", now=_turn_ts)
st_exp2 = lp._status_snapshot(session="sess-exp-1")
_h2 = st_exp2["sessions"][0]["hold"]
check("organic turn resets pings/failures",
      _h2["pings"] == 0 and _h2["failures"] == 0)
check("organic turn SLIDES the window (until = last turn + armed hours)",
      abs(_h2["until"] - (_turn_ts + 2 * 3600)) < 1)
check("expected_pings is the full window again after the slide (2h @ 1h -> 2)",
      _h2["expected_pings"] == 2)
with lp._HOLD_LOCK:           # the slide+reset was mirrored: a restart reloads it
    lp._HOLD_STATE.clear()
lp._restore_holds()
_h3 = lp._hold_snapshot()["sess-exp-1"]
check("slid window + counter reset + hours survive a restart",
      _h3["pings"] == 0 and abs(_h3["until"] - (_turn_ts + 2 * 3600)) < 1
      and _h3["hours"] == 2.0)
# legacy row (pre-`hours` column): duration derives from until - armed_at
lp._persist_hold_row("sess-legacy-1",
                     {"until": time.time() + 5400, "armed_at": time.time() - 1800,
                      "pings": 0, "failures": 0})
with lp._HOLD_LOCK:
    lp._HOLD_STATE.clear()
lp._restore_holds()
check("legacy hold row derives hours from its original span (2h)",
      abs(lp._hold_snapshot()["sess-legacy-1"]["hours"] - 2.0) < 0.01)
lp._arm_hold("sess-legacy-1", "off", None)
with lp._LAST_REQUEST_LOCK:
    lp._LAST_REQUEST.pop("sess-exp-1", None)
lp._arm_hold("sess-exp-1", "off", None)

# --- auth self-bootstrap: bounded spend decision -----------------------------------
BST = {"attempts": 0, "last_ts": 0.0, "inflight": False}
check("bootstrap fires for an unknown account",
      lp._bootstrap_decision("acct-z", now=NOW, state=dict(BST))[0] is True)
check("bootstrap declines while one is in flight",
      lp._bootstrap_decision("acct-z", now=NOW,
                             state={**BST, "inflight": True})[0] is False)
# `last_ts` must be pinned to the outage. The budget is per OUTAGE, so
# "attempts spent" is only a decline while those attempts are RECENT; the old
# fixture left last_ts=0.0 (a state _auth_bootstrap cannot produce — it always
# stamps last_ts when it increments attempts), which now reads as a budget spent
# at the epoch, i.e. long finished. Staleness is covered in test_hold_tick.py.
check("bootstrap declines past max attempts spent in THIS outage",
      lp._bootstrap_decision("acct-z", now=NOW,
                             state={**BST, "attempts": lp._AUTH_BOOTSTRAP_MAX,
                                    "last_ts": NOW})[0] is False)
check("bootstrap respects the cooldown",
      lp._bootstrap_decision("acct-z", now=NOW,
                             state={**BST, "attempts": 1, "last_ts": NOW - 5})[0] is False)
with lp._LAST_REQUEST_LOCK:
    lp._ACCOUNT_AUTH["acct-have"] = {"authorization": "Bearer x"}
check("bootstrap declines when the account's auth is already present",
      lp._bootstrap_decision("acct-have", now=NOW, state=dict(BST))
      == (False, "auth already present (resolve instead)"))
_sb = lp.WARMTH_AUTH_BOOTSTRAP
lp.hold.WARMTH_AUTH_BOOTSTRAP = False
check("bootstrap respects the kill switch",
      lp._bootstrap_decision("acct-z", now=NOW, state=dict(BST))[0] is False)
lp.hold.WARMTH_AUTH_BOOTSTRAP = _sb

# --- stale-auth (ping 401) self-heal -----------------------------------------------
# A 401 replay invalidates the dead bearer everywhere: account registry dropped,
# entry back to needs_auth -> the no-auth skip + bootstrap path takes over.
with lp._LAST_REQUEST_LOCK:
    lp._ACCOUNT_AUTH["acct-stale"] = {"authorization": "Bearer EXPIRED"}
    lp._LAST_REQUEST["sess-stale-1"] = {
        "obj": dict(lturn), "headers": {"authorization": "Bearer EXPIRED"},
        "path": "/v1/messages", "ts": NOW, "account": "acct-stale",
        "needs_auth": False}
lp._invalidate_stale_auth("sess-stale-1", "acct-stale")
check("401 invalidation drops the account's stale auth",
      "acct-stale" not in lp._ACCOUNT_AUTH)
check("401 invalidation flips the entry back to needs_auth",
      lp._LAST_REQUEST["sess-stale-1"]["needs_auth"] is True)
check("resolve declines (no re-attach) after stale invalidation",
      lp._resolve_auth("sess-stale-1").get("needs_auth") is True)
check("bootstrap may fire again for the invalidated account",
      lp._bootstrap_decision("acct-stale", now=NOW, state=dict(BST))[0] is True)
# a fresh donation (live turn or bootstrap's donor) resets the spend budget:
# bounded per auth OUTAGE, not per process lifetime
lp._AUTH_BOOTSTRAP["attempts"] = lp._AUTH_BOOTSTRAP_MAX
lp._cache_last_request("sess-stale-1", dict(lturn),
                       {"authorization": "Bearer FRESH2",
                        "content-type": "application/json"},
                       "/v1/messages", account_uuid="acct-stale")
check("fresh auth donation resets the bootstrap attempt budget",
      lp._AUTH_BOOTSTRAP["attempts"] == 0
      and lp._ACCOUNT_AUTH["acct-stale"]["authorization"] == "Bearer FRESH2")
check("donated entry is pingable again (needs_auth cleared)",
      lp._LAST_REQUEST["sess-stale-1"]["needs_auth"] is False)
lp._WRITE_Q.join()
lp._end_session("sess-stale-1")

# --- /_admin HTML page -------------------------------------------------------------
page = lp._render_admin_html(lp._status_snapshot(all_sessions=True), host="t:7800")
check("admin page renders the session inventory",
      page.startswith("<!doctype html") and "Fix the frobnicator" in page
      and "/_status" in page)
lp._upsert_session_meta("sess-xss", title='<script>alert("x")</script>')
page2 = lp._render_admin_html(lp._status_snapshot(session="sess-xss"))
check("admin page escapes model-authored titles",
      "<script>alert" not in page2 and "&lt;script&gt;" in page2)

# --- /_status shape ---------------------------------------------------------------
st = lp._status_snapshot(session="sess-meta-1")
check("/_status lists the session with its meta",
      len(st["sessions"]) == 1
      and st["sessions"][0]["title"] == "Fix the frobnicator"
      and st["sessions"][0]["cwd"] == "/tmp/projA"
      and st["sessions"][0]["warmth"]["state"] in ("warm", "cold", "absent"))
check("/_status proxy block carries flags + totals",
      st["proxy"]["flags"]["ledger"] in (True, False)
      and "refusals" in st["proxy"]["totals"])

# --- /_session context view --------------------------------------------------------
_sv_entry = {
    "obj": {"model": "claude-fable-5",
            "tools": [{"name": "Bash", "description": "Run a command",
                       "input_schema": {"type": "object"}}],
            "system": [{"type": "text", "text": "# Harness\nrules here",
                        "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
            "messages": [
                {"role": "user", "content": [{"type": "text",
                 "text": "<system-reminder>ctx</system-reminder>hello <b>world"}]},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1",
                 "name": "Bash", "input": {"command": "ls"}}]},
                {"role": "user", "content": [{"type": "tool_result",
                 "tool_use_id": "t1", "content": "ok", "is_error": False}]}]},
    "path": "/v1/messages", "ts": time.time(), "needs_auth": False}
_sv = lp._render_session_html("sess-meta-1", _sv_entry,
                              lp._status_snapshot(session="sess-meta-1"))
check("session view renders tools/system/messages segments",
      "Bash" in _sv and "# Harness" in _sv and "tool_result" in _sv
      and "cache 1h" in _sv and "[system-reminder]" in _sv)
check("session view escapes message content",
      "<b>world" not in _sv and "&lt;b&gt;world" in _sv)
check("session view never renders headers",
      "authorization" not in _sv.lower() and "x-api-key" not in _sv.lower())
check("session view handles a missing entry",
      "no request found" in lp._render_session_html(
          "nope", None, lp._status_snapshot(session="nope")))
# --- cold-session disk fallback (2026-07-05): viewing is a distinct feature from
# replay — once the sweeper drops the replayable entry (memory + SQLite), the
# view rebuilds from the capture files instead of blanking. Fixture: a real main
# turn + its response, a NEWER title side-call (must not win), a subagent turn.
_cold_dir = pathlib.Path(os.environ["LOG_DIR"]) / "sess-cold-view-1"
_cold_dir.mkdir(exist_ok=True)
(_cold_dir / "001-clodex-parent-fable-5-120000.request.json").write_text(json.dumps(
    {"seq": 1, "ts": "2026-07-05T12:00:00", "path": "/v1/messages",
     "body": {"model": "claude-fable-5",
              "tools": [{"name": "Bash", "description": "d"}],
              "messages": [{"role": "user", "content": "COLD-MAIN-MARKER"}]},
     "summary": {"role": "parent", "n_tools": 1, "agent_id": None}}))
(_cold_dir / "001-clodex-parent-fable-5-120000.response.json").write_text(json.dumps(
    {"seq": 1, "status_code": 200,
     "billing": {"tokens": {"input_tokens": 7, "cache_read_input_tokens": 900,
                            "output_tokens": 40}, "est_usd": 0.0123},
     "meta": {"text": "COLD-ANSWER-MARKER", "stop_reason": "end_turn"}}))
(_cold_dir / "002-clodex-parent-fable-5-120001.request.json").write_text(json.dumps(
    {"seq": 2, "ts": "2026-07-05T12:00:01", "path": "/v1/messages",
     "body": {"model": "claude-haiku-4-5",
              "messages": [{"role": "user", "content": "title me"}]},
     "summary": {"role": "parent", "n_tools": 0, "agent_id": None}}))
(_cold_dir / "003-clodex-general-purpose-haiku-120002.request.json").write_text(json.dumps(
    {"seq": 3, "ts": "2026-07-05T12:00:02", "path": "/v1/messages",
     "body": {"model": "claude-haiku-4-5",
              "messages": [{"role": "user", "content": "COLD-SUB-MARKER"}]},
     "summary": {"role": "general-purpose", "n_tools": 0, "agent_id": "a1b2c3"}}))
_ce, _cr, _cu = lp.views._load_last_request_disk("sess-cold-view-1")
check("disk fallback finds the real main turn, not the newer title side-call",
      _ce and _ce["from_disk"] and "COLD-MAIN-MARKER" in json.dumps(_ce["obj"])
      and _ce["obj"]["model"] == "claude-fable-5")
check("disk fallback rebuilds answer + receipts from the paired response",
      _cr and _cr["text"] == "COLD-ANSWER-MARKER" and _cr["stop_reason"] == "end_turn"
      and _cu and _cu["cache_read_input_tokens"] == 900 and _cu["est_usd"] == 0.0123)
check("disk fallback resolves a subagent instance by agent_id and by role",
      all("COLD-SUB-MARKER" in json.dumps(
              lp.views._load_last_request_disk("sess-cold-view-1", subkey=k)[0]["obj"])
          for k in ("a1b2c3", "general-purpose")))
_cold_html = lp._render_session_html("sess-cold-view-1", _ce,
                                     lp._status_snapshot(session="sess-cold-view-1"),
                                     resp=_cr, usage=_cu)
check("cold view renders the disk capture with the view-only badge + answer",
      "view-only, not replayable" in _cold_html
      and "COLD-MAIN-MARKER" in _cold_html and "COLD-ANSWER-MARKER" in _cold_html)
check("disk fallback returns empty for an uncaptured session",
      lp.views._load_last_request_disk("sess-never-existed") == (None, None, None))
# /_session affordances (2026-06-12): cache-boundary dividers, expand-without-
# duplication previews, slim tool lines, last-turn token receipts in the header
check("a marked system block draws a cache-boundary divider",
      "cache breakpoint 1 · ttl 1h" in _sv and "prefix above" in _sv)
check("tool churn renders as slim collapsed lines, not full blocks",
      'class="tline tooluse"' in _sv and 'class="tline toolres"' in _sv)
# Post-reset (/clear) snapshot banner: a turn whose messages[0] is led by a
# local-command boundary is the CURRENT post-reset request, not a render bug.
# Matters on the sub-view (stable agent-id across /clear overwrites in place).
_clr = {"messages": [{"role": "user", "content": [
    {"type": "text", "text": "<system-reminder>\n# currentDate\nT\n</system-reminder>"},
    {"type": "text", "text": "<local-command-caveat>Caveat: ...</local-command-caveat>"},
    {"type": "text", "text": "<command-name>/clear</command-name>"}]}]}
check("a /clear-led turn shows the post-reset snapshot banner with the command",
      (lambda n: 'class="warn"' in n and "/clear" in n and "post-reset" in n)(
          lp.views._session_boundary_note(_clr)))
check("a normal execution turn shows NO post-reset banner",
      lp.views._session_boundary_note(
          {"messages": [{"role": "user", "content": [
              {"type": "text", "text": "Work in the directory /tmp. Build a catalog."}]}]}) == "")
check("an empty / entry-less obj yields no boundary banner (no crash)",
      lp.views._session_boundary_note({}) == ""
      and lp.views._session_boundary_note({"messages": []}) == "")
_pv = lp._prevu("HEAD!" + "y" * 100, cap=5)
check("preview expansion continues the text instead of duplicating it",
      _pv.count("HEAD!") == 1 and "show remaining 100 of 105 ch" in _pv
      and "y" * 100 in _pv)
_mk_entry = {
    "obj": {"model": "claude-fable-5",
            "tools": [{"name": "Bash", "input_schema": {},
                       "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
            "system": [],
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "hi",
                 "cache_control": {"type": "ephemeral"}}]}]},
    "path": "/v1/messages", "ts": time.time(), "needs_auth": False}
_mkv = lp._render_session_html("sess-meta-1", _mk_entry,
                               lp._status_snapshot(session="sess-meta-1"))
check("breakpoints number through canonical order: tools first, then messages "
      "(message markers default to 5m)",
      "cache breakpoint 1 · ttl 1h" in _mkv
      and "cache breakpoint 2 · ttl 5m" in _mkv)
_uv = lp._render_session_html(
    "sess-meta-1", _sv_entry, lp._status_snapshot(session="sess-meta-1"),
    usage={"cache_read_input_tokens": 12000, "cache_write_1h_tokens": 300,
           "input_tokens": 7, "output_tokens": 42, "est_usd": 0.0123,
           "ts": time.time()})
check("token receipts from the last response render in the header",
      "cache read" in _uv and "12.0k" in _uv and "cache written" in _uv
      and "$0.0123" in _uv)
_tv_entry = {
    "obj": {"model": "claude-fable-5", "tools": [], "system": "sys",
            "messages": [
                msg("user", "first question"),
                msg("assistant", "answer one"),
                {"role": "user", "content": [{"type": "tool_result",
                 "tool_use_id": "t1", "content": "hop"}]},
                msg("assistant", "after the hop"),
                msg("user", "second question"),
                msg("assistant", "answer two"),
            ]},
    "path": "/v1/messages", "ts": time.time(), "needs_auth": False}
_tv = lp._render_session_html("sess-meta-1", _tv_entry,
                              lp._status_snapshot(session="sess-meta-1"))
check("session view groups the timeline by turn (divider per prompt msg, "
      "tool hop doesn't start one)",
      _tv.count('class="turnhdr"') == 2
      and 'id="turn-1"' in _tv and 'id="turn-2"' in _tv)
check("last turn is marked current and the bar links to it",
      'turn 2 · <span class="warm">current</span>' in _tv
      and 'href="#turn-2"' in _tv
      and _tv.count("current</span>") == 1)
_tv_resp = lp._render_session_html(
    "sess-meta-1", _tv_entry, lp._status_snapshot(session="sess-meta-1"),
    resp={"text": "final answer <i>here", "stop_reason": "end_turn",
          "truncated": False, "ts": _tv_entry["ts"] + 1})
check("session view appends the last ANSWER from the response "
      "(the reply a request-only view always missed)",
      "answer · turn 2" in _tv_resp and "assistant (response)" in _tv_resp
      and "&lt;i&gt;here" in _tv_resp and "final answer <i>" not in _tv_resp)
check("a response OLDER than the captured request is not shown (stale)",
      "assistant (response)" not in lp._render_session_html(
          "sess-meta-1", _tv_entry, lp._status_snapshot(session="sess-meta-1"),
          resp={"text": "old", "ts": _tv_entry["ts"] - 99}))
check("admin page links each session to its context view",
      "/_session?session=" in lp._render_admin_html(
          lp._status_snapshot(all_sessions=True)))

# --- OPENAI / CODEX provider (2026-06-11) -------------------------------------
_m = lp._ROUTE_OPENAI.match("/agent/codex/openai/v1/responses")
check("openai route matches /agent/<name>/openai/...",
      _m is not None and _m.group("name") == "codex"
      and _m.group("rest") == "/v1/responses")
check("openai route ignores anthropic + bare paths",
      lp._ROUTE_OPENAI.match("/agent/x/anthropic/v1/messages") is None
      and lp._ROUTE_OPENAI.match("/v1/responses") is None)
check("anthropic route unaffected by openai paths",
      lp._ROUTE.match("/agent/codex/openai/v1/responses") is None)

check("chatgpt-backend detect", lp._is_chatgpt_backend(
      "https://chatgpt.com/backend-api/codex")
      and not lp._is_chatgpt_backend("https://api.openai.com"))

from pathlib import Path as _P
_authf = _P(tempfile.mkdtemp(prefix="codexauth_")) / "auth.json"
_authf.write_text(json.dumps(
    {"tokens": {"access_token": "tok123", "account_id": "acct456"}}))
_hdrs = {"Authorization": "Bearer client-sent", "originator": "codex_exec"}
_p2, _h2 = lp._rewrite_chatgpt_request("/v1/responses", dict(_hdrs),
                                       auth_path=_authf)
check("chatgpt rewrite strips /v1 + swaps auth + keeps client originator",
      _p2 == "/responses" and _h2["authorization"] == "Bearer tok123"
      and _h2["chatgpt-account-id"] == "acct456"
      and "Authorization" not in _h2 and _h2["originator"] == "codex_exec")
_p3, _h3 = lp._rewrite_chatgpt_request(
    "/v1/responses", {"authorization": "Bearer x"},
    auth_path=_P("/nonexistent/auth.json"))
check("unreadable auth.json leaves the request untouched (clean upstream 401)",
      _p3 == "/v1/responses" and _h3 == {"authorization": "Bearer x"})

check("codex auth headers are redacted in captures",
      lp._safe_headers({"chatgpt-account-id": "a", "Authorization": "b",
                        "session-id": "s"})
      == {"chatgpt-account-id": "<redacted>", "Authorization": "<redacted>",
          "session-id": "s"})

if lp._zstd is not None:
    _blob = json.dumps({"model": "gpt-5.4", "input": []}).encode()
    _dec, _err = lp._content_decode(lp._zstd.compress(_blob), "zstd")
    check("zstd request body decodes for capture", _dec == _blob and _err is None)
else:
    print("SKIP  zstd decode (py<3.14, no stdlib compression.zstd)")
_dec2, _err2 = lp._content_decode(b"\x00garbage", "zstd")
check("corrupt body degrades to raw + error, never raises",
      _dec2 == b"\x00garbage" and _err2 is not None)
check("identity/empty encodings pass through",
      lp._content_decode(b"x", None) == (b"x", None)
      and lp._content_decode(b"x", "identity") == (b"x", None))

check("openai delta extraction (Responses API + chat completions + DONE-safe)",
      lp._sse_text_delta({"type": "response.output_text.delta", "delta": "hi"},
                         "openai") == "hi"
      and lp._sse_text_delta({"choices": [{"delta": {"content": "yo"}}]},
                             "openai") == "yo"
      and lp._sse_text_delta({"type": "response.completed"}, "openai") is None)
check("anthropic delta extraction unchanged through the shared helper",
      lp._sse_text_delta({"type": "content_block_delta",
                          "delta": {"type": "text_delta", "text": "t"}},
                         "anthropic") == "t"
      and lp._sse_text_delta({"type": "message_delta", "delta": {}},
                             "anthropic") is None)

_sse = (b'event: response.output_text.delta\n'
        b'data: {"type":"response.output_text.delta","delta":"4"}\n\n'
        b'event: response.completed\n'
        b'data: {"type":"response.completed","response":{"id":"resp_1",'
        b'"model":"gpt-5.4","status":"completed","usage":{"input_tokens":100,'
        b'"input_tokens_details":{"cached_tokens":80},"output_tokens":5,'
        b'"output_tokens_details":{"reasoning_tokens":2},"total_tokens":105}}}\n\n')
_meta = lp._parse_openai_response(_sse)
check("openai response parse: usage + model + text from response.completed",
      _meta["text"] == "4" and _meta["resolved_model"] == "gpt-5.4"
      and _meta["usage"]["input_tokens"] == 100
      and _meta["usage"]["input_tokens_details"]["cached_tokens"] == 80
      and _meta["status"] == "completed" and _meta["error"] is None)
_meta_err = lp._parse_openai_response(b'{"detail":"The model is not supported"}')
check("openai response parse: unframed JSON error body lands in meta.error",
      _meta_err["error"] == {"detail": "The model is not supported"})

check("codex stats surfaced in /_status",
      lp._status_snapshot()["proxy"].get("codex", {}).get("requests") == 0
      and "upstream_openai" in lp._status_snapshot()["proxy"])

check("openai websocket URL helper converts HTTP(S) upstreams",
      lp.server._upstream_websocket_url("https://chatgpt.com/backend-api/codex",
                                        "/responses")
      == "wss://chatgpt.com/backend-api/codex/responses"
      and lp.server._upstream_websocket_url("http://127.0.0.1:9000/base",
                                            "/v1/responses")
      == "ws://127.0.0.1:9000/base/v1/responses")
_ws_hdrs = lp.server._websocket_forward_headers({
    "host": "127.0.0.1:7800", "connection": "Upgrade",
    "upgrade": "websocket", "sec-websocket-key": "secret",
    "authorization": "Bearer x", "session-id": "s1",
    "user-agent": "codex-test"})
check("websocket forward headers strip handshake headers, keep auth/session",
      "host" not in _ws_hdrs and "sec-websocket-key" not in _ws_hdrs
      and _ws_hdrs["authorization"] == "Bearer x"
      and _ws_hdrs["session-id"] == "s1"
      and _ws_hdrs["user-agent"] == "codex-test")
check("websocket close helper never forwards reserved diagnostic codes",
      lp.server._websocket_sendable_close_code(1000, fallback=1001) == 1000
      and lp.server._websocket_sendable_close_code(1014, fallback=1011) == 1014
      and lp.server._websocket_sendable_close_code(4000, fallback=1001) == 4000
      and lp.server._websocket_sendable_close_code(1005, fallback=1001) == 1001
      and lp.server._websocket_sendable_close_code(1006, fallback=1001) == 1001
      and lp.server._websocket_sendable_close_code(1015, fallback=1011) == 1011)
check("websocket close reason is capped at the wire limit",
      len(lp.server._websocket_close_reason("å" * 80).encode("utf-8")) <= 123)
check("codex websocket support is on by default for 0.141+ clients",
      lp.codex_mod.CODEX_WEBSOCKET is True
      and any(r.__class__.__name__ == "WebSocketRoute" for r in lp.app.routes)
      and lp.status._identity()["capabilities"]["codex_websocket"] is True)

# --- codex /_session view: entry cached for the VIEW, never for replay --------
_cbody = {"model": "gpt-5.4", "instructions": "# Personality\nYou are codex.",
          "prompt_cache_key": "pck-1",
          "tools": [{"type": "function", "name": "exec_command",
                     "description": "run a command"},
                    {"type": "web_search"}],
          "input": [
              {"type": "message", "role": "developer",
               "content": [{"type": "input_text",
                            "text": "<permissions instructions>x</permissions>"}]},
              {"type": "message", "role": "user",
               "content": [{"type": "input_text",
                            "text": "<environment_context>cwd</environment_context>"}]},
              {"type": "message", "role": "user",
               "content": [{"type": "input_text", "text": "What is 6*7?"}]},
              {"type": "function_call", "name": "exec_command",
               "arguments": '{"cmd":"echo 42"}', "call_id": "c1"},
              {"type": "function_call_output", "call_id": "c1", "output": "42"},
              {"type": "reasoning", "encrypted_content": "ZZZ",
               "summary": [{"type": "summary_text", "text": "thought"}]}]}
check("_is_openai_body discriminates the wires",
      lp._is_openai_body(_cbody) and not lp._is_openai_body(compact_obj()))
check("prompt-item predicate skips machine <…> context",
      [lp._is_prompt_item_openai(it) for it in _cbody["input"][:3]]
      == [False, False, True])
lp._cache_last_request_openai("sess-cdx-1", _cbody, "/v1/responses")
lp._WRITE_Q.join()
st_cdx = lp._status_snapshot(session="sess-cdx-1")["sessions"][0]
check("codex entry is view-only: never pingable, never awaiting auth",
      st_cdx["pingable"] is False and st_cdx["awaiting_auth"] is False)
code_cdx, res_cdx = asyncio.run(lp._warm_session("sess-cdx-1", force=True))
check("pinger declines openai entries even with force=1",
      code_cdx == 200 and res_cdx.get("skipped") == "openai_wire")
row_cdx = lp._load_last_request_row("sess-cdx-1")
check("restored codex row needs no auth (view-only)",
      row_cdx is not None and row_cdx["needs_auth"] is False)
lp._LAST_RESPONSE["sess-cdx-1"] = {"text": "42", "truncated": False,
                                   "stop_reason": "completed",
                                   "ts": time.time() + 1}
page_cdx = lp._render_session_html(
    "sess-cdx-1", lp._LAST_REQUEST["sess-cdx-1"],
    lp._status_snapshot(session="sess-cdx-1"),
    resp=lp._LAST_RESPONSE["sess-cdx-1"])
check("/_session renders the codex payload end to end",
      "openai wire" in page_cdx and "Personality" in page_cdx
      and "exec_command" in page_cdx and "What is 6*7?" in page_cdx
      and "function_call_output" in page_cdx and 'id="turn-1"' in page_cdx
      and "assistant (response)" in page_cdx and "reasoning" in page_cdx
      and "awaiting auth" not in page_cdx)

# --- /_context: per-session tool rosters (main + each subagent) --------------
_ctx_main = {
    "model": "claude-opus-4-8",
    "tools": [
        {"name": "Bash", "description": "x" * 200, "input_schema": {"a": 1}},
        {"name": "Read", "description": "y"},
        {"name": "Edit", "description": "zz"}],
    "messages": [{"role": "user", "content": "go"}]}
lp._LAST_REQUEST["sess-ctx-1"] = {"obj": _ctx_main, "ts": 1000.0,
                                  "headers": {}, "needs_auth": False}
# a subagent instance sharing the session, with a TRIMMED roster
lp._note_subagent("sess-ctx-1", "general-purpose", "claude-haiku-4-5",
                  obj={"model": "claude-haiku-4-5",
                       "tools": [{"name": "Read"}, {"name": "Glob"}],
                       "messages": [{"role": "user", "content": "scan"}]},
                  agent_id="a1ctx", now=1001.0)
_ctx = lp._context_snapshot("sess-ctx-1")
check("/_context reports one main + one subagent line",
      len(_ctx["agents"]) == 2
      and _ctx["agents"][0]["line"] == "main"
      and _ctx["agents"][1]["line"] == "subagent"
      and _ctx["note"] is None)
_cm = _ctx["agents"][0]
check("/_context main roster: count/names/model correct",
      _cm["tools"]["count"] == 3
      and set(_cm["tools"]["names"]) == {"Bash", "Read", "Edit"}
      and _cm["model"] == "claude-opus-4-8" and _cm["wire"] == "anthropic")
check("/_context per_tool sorted biggest-first (Bash leads)",
      _cm["tools"]["per_tool"][0]["name"] == "Bash"
      and _cm["tools"]["per_tool"] ==
          sorted(_cm["tools"]["per_tool"],
                 key=lambda x: x["schema_chars"], reverse=True))
check("/_context est_tokens == total_schema_chars / schema-divisor (dense tool JSON)",
      _cm["tools"]["est_tokens"]
          == int(_cm["tools"]["total_schema_chars"] / lp.status._SCHEMA_CHARS_PER_TOK)
      and _cm["tools"]["total_schema_chars"]
          == sum(p["schema_chars"] for p in _cm["tools"]["per_tool"]))
_cs = _ctx["agents"][1]
check("/_context subagent shows its OWN trimmed roster",
      _cs["tools"]["count"] == 2
      and set(_cs["tools"]["names"]) == {"Read", "Glob"}
      and _cs["role"] == "general-purpose" and _cs["agent_id"] == "a1ctx")
_ctx_empty = lp._context_snapshot("sess-ctx-absent-xyz")
check("/_context unknown session -> agents=[] + note",
      _ctx_empty["agents"] == [] and bool(_ctx_empty["note"]))
lp._LAST_REQUEST["sess-ctx-cdx"] = {
    "obj": {"model": "gpt-5.5", "input": [{"type": "message"}],
            "instructions": "be nice"},
    "ts": 1000.0, "headers": {}, "needs_auth": False}
_ctx_cdx = lp._context_snapshot("sess-ctx-cdx")
check("/_context openai/codex body -> wire=openai, tools=None",
      _ctx_cdx["agents"][0]["wire"] == "openai"
      and _ctx_cdx["agents"][0]["tools"] is None)
# /_identity advertises the new endpoint + capability
_idc = lp._identity()
check("/_identity exposes /_context + context_view capability",
      _idc["endpoints"].get("context") == "/_context"
      and _idc["capabilities"].get("context_view") is True
      and _idc["capabilities"].get("context_composition") is True)

# --- /_context composition: per-category token breakdown ---------------------
_comp_obj = {
    "model": "claude-opus-4-8",
    "system": [{"type": "text", "text": "AGENT PROMPT " * 20}],   # ~260 chars
    "tools": [{"name": "Bash", "description": "x" * 100}],
    "messages": [
        {"role": "user", "content": [
            {"type": "text", "text": "<system-reminder>\n# claudeMd\n"
                + "C" * 800 + "\n# userEmail\n" + "E" * 40
                + "\n# currentDate\ntoday\n</system-reminder>"},
            {"type": "text", "text": "what is the real question"}]},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "T" * 120},
            {"type": "text", "text": "an answer"},
            {"type": "tool_use", "name": "Bash", "input": {"cmd": "ls"}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "content": "R" * 4000}]}]}
lp._LAST_REQUEST["sess-comp-1"] = {"obj": _comp_obj, "ts": 2000.0,
                                   "headers": {}, "needs_auth": False}
lp._LAST_USAGE["sess-comp-1"] = {"cache_read_input_tokens": 1000}   # receipt total
_cp = lp._context_snapshot("sess-comp-1")["agents"][0]["composition"]
_cats = {c["category"]: c["tokens"] for c in _cp["by_category"]}
check("/_context composition: receipt basis scaled to the real total",
      _cp["basis"] == "receipt" and _cp["total_tokens"] == 1000
      and abs(sum(_cats.values()) - 1000) <= len(_cats))   # rounding slack
check("/_context composition: claudemd + useremail split out of system-reminder",
      "claudemd" in _cats and "useremail" in _cats
      and _cats["claudemd"] > _cats["useremail"])
check("/_context composition: tool_results captured + biggest-first ordering",
      "tool_results" in _cats
      and _cp["by_category"] == sorted(_cp["by_category"],
                                       key=lambda x: x["tokens"], reverse=True)
      and all(set(c) == {"category", "tokens", "pct"} for c in _cp["by_category"]))

# --- /_context composition: agent-roster + skills split out of `system` -------
# The CLI injects these as their OWN <system-reminder> blocks in messages[0];
# they must be attributed to `agents`/`skills`, never lumped into `system`.
_as_obj = {
    "model": "claude-sonnet-4-6",
    "system": [{"type": "text", "text": "AGENT PROMPT " * 10}],
    "messages": [{"role": "user", "content": [
        {"type": "text", "text": "<system-reminder>\nAvailable agent types for "
            "the Agent tool:\n- general-purpose: " + "A" * 600 + "\n</system-reminder>"},
        {"type": "text", "text": "<system-reminder>\nThe following skills are "
            "available for use with the Skill tool:\n- warm-cache: " + "S" * 400
            + "\n</system-reminder>"},
        {"type": "text", "text": "<system-reminder>\nAs you answer the user's "
            "questions, you can use the following context:\n# claudeMd\n"
            + "C" * 300 + "\n# userEmail\nx@y.z\n</system-reminder>"},
        {"type": "text", "text": "the real user question"}]}]}
lp._LAST_REQUEST["sess-as-1"] = {"obj": _as_obj, "ts": 2100.0,
                                 "headers": {}, "needs_auth": False}
_asc = lp._context_snapshot("sess-as-1")["agents"][0]["composition"]
_ascat = {c["category"]: c["tokens"] for c in _asc["by_category"]}
check("/_context composition: agents category split from the roster reminder",
      _ascat.get("agents", 0) > 100
      and _ascat["agents"] == len(_as_obj["messages"][0]["content"][0]["text"]) // 4)
check("/_context composition: skills category split from the skills reminder",
      _ascat.get("skills", 0) > 50
      and _ascat["skills"] == len(_as_obj["messages"][0]["content"][1]["text"]) // 4)
check("/_context composition: claudemd still split, user prompt not polluted",
      _ascat.get("claudemd", 0) > 50 and _ascat.get("useremail", 0) > 0
      and _ascat.get("user", 0) == len("the real user question") // 4)
check("/_context composition: agents/skills NOT folded into system bucket",
      # system holds only the genuine agent prompt + the context-bundle intro,
      # never the roster/skills char counts
      _ascat.get("system", 0) < _ascat["agents"])
check("/_context _reminder_kind classifies roster/skills, None for context bundle",
      lp._reminder_kind(_as_obj["messages"][0]["content"][0]["text"]) == "agents"
      and lp._reminder_kind(_as_obj["messages"][0]["content"][1]["text"]) == "skills"
      and lp._reminder_kind(_as_obj["messages"][0]["content"][2]["text"]) is None)
check("/_context _reminder_kind tolerant of the vanilla 'Task tool' variant",
      lp._reminder_kind("<system-reminder>\nAvailable agent types for the "
                        "Task tool:\n- x") == "agents")

# opus-4-8 mid-conversation-system wire: the roster+skills arrive UNWRAPPED as a
# trailing role:"system" message, BOTH lists concatenated in one block (string
# content). Must still split agents|skills, never miss for lack of a wrapper.
_AGENTS_TXT = "Available agent types for the Agent tool:\n- general-purpose: " + "A" * 500
_SKILLS_TXT = "\nThe following skills are available for use with the Skill tool:\n- warm-cache: " + "S" * 200
_opus_obj = {
    "model": "claude-opus-4-8",
    "system": [{"type": "text", "text": "AGENT PROMPT " * 10}],
    "messages": [
        {"role": "user", "content": "kick off"},
        {"role": "system", "content": _AGENTS_TXT + _SKILLS_TXT},   # combined, string, unwrapped
        {"role": "assistant", "content": [
            {"type": "text", "text": "by the way, Available agent types for the "
             "Agent tool: is just something we were discussing"}]}]}   # decoy mid-text
lp._LAST_REQUEST["sess-opus-1"] = {"obj": _opus_obj, "ts": 2200.0,
                                   "headers": {}, "needs_auth": False}
_oc = {c["category"]: c["tokens"] for c in
       lp._context_snapshot("sess-opus-1")["agents"][0]["composition"]["by_category"]}
check("/_context composition: unwrapped role:system roster splits agents|skills",
      _oc.get("agents", 0) == len(_AGENTS_TXT) // 4
      and _oc.get("skills", 0) == len(_SKILLS_TXT) // 4)
check("/_context composition: decoy conversational mention stays assistant, not agents",
      _oc.get("assistant", 0) > 0
      and _oc["agents"] == len(_AGENTS_TXT) // 4)   # decoy NOT added to agents
check("/_context _reminder_kind: unwrapped opener matches, mid-text does not",
      lp._reminder_kind(_AGENTS_TXT) == "agents"
      and lp._reminder_kind("blah Available agent types for the Agent tool: x") is None)

# regression: a memory file (# claudeMd) whose body QUOTES </system-reminder> (as
# this very CLAUDE.md / HANDOFF do — they document the wire format) must NOT
# truncate the claudemd sizing at the quoted tag, else ~all of it spills into the
# `system` bucket (the "System prompt 51k" miscount). Sizing spans by the next
# reminder header, falling back to the LAST close tag, never the first.
_qmem = ("# claudeMd\nContents of CLAUDE.md:\n"
         "the docs here mention the literal </system-reminder> tag inline\n"
         + "MEMORY " * 300)
_quote_block = ("<system-reminder>\nAs you answer the user's questions:\n"
                + _qmem + "\n# userEmail\nx@y.z\n</system-reminder>")
_cm_start = _quote_block.index("# claudeMd")
_ue_start = _quote_block.index("# userEmail")
check("/_context: claudeMd section spans to the next reminder header, not a quoted close tag",
      lp._reminder_section_chars(_quote_block, "# claudeMd") == _ue_start - _cm_start)
_qobj = {"model": "claude-opus-4-8",
         "system": [{"type": "text", "text": "SYS"}],
         "messages": [{"role": "user", "content": [
             {"type": "text", "text": _quote_block},
             {"type": "text", "text": "real question"}]}]}
_qc = {c["category"]: c["tokens"] for c in lp._composition(_qobj)["by_category"]}
check("/_context composition: quoted </system-reminder> in # claudeMd doesn't leak into system",
      _qc.get("claudemd", 0) >= len("MEMORY " * 300) // 4
      and _qc.get("claudemd", 0) > _qc.get("system", 0))
# the last-section fallback: a # claudeMd with NO following reminder header still
# sizes to the real (last) </system-reminder>, not a quoted one in the body.
_qlast = ("<system-reminder>\nintro\n# claudeMd\nbody quotes </system-reminder> "
          "then keeps going " + "X" * 400 + "\n</system-reminder>")
check("/_context: claudeMd last-section sizing uses the final close tag, not a quoted one",
      lp._reminder_section_chars(_qlast, "# claudeMd")
      == _qlast.rfind("</system-reminder>") - _qlast.index("# claudeMd"))

# --- /_context utilization: per-tool used counts + deadweight (disk scan) -----
# Write a small capture corpus for one session: main line (parent) loads
# [Bash,Read,Edit]; a subagent instance (agent_id a1util) loads [Read,Glob].
_util_dir = os.path.join(os.environ["LOG_DIR"], "sess-util-1")
os.makedirs(_util_dir, exist_ok=True)


def _write_turn(seq, role, n_tools, status, tool_uses, agent_id=None):
    base = os.path.join(_util_dir, f"{seq:03d}-t")
    with open(base + ".request.json", "w") as fh:
        json.dump({"summary": {"role": role, "n_tools": n_tools,
                               "agent_id": agent_id}}, fh)
    with open(base + ".response.json", "w") as fh:
        json.dump({"status_code": status, "meta": {"tool_uses": tool_uses}}, fh)


# main: Read x3 (2 in turn 1 + 1 in turn 2), Bash x1, Edit never -> dead
_write_turn(1, "parent", 3, 200, ["Read", "Read"])
_write_turn(2, "parent", 3, 200, ["Read"])
_write_turn(3, "parent", 3, 200, ["Bash"])
_write_turn(4, "parent", 0, 200, [])              # title side-call: skipped (no tools)
_write_turn(5, "parent", 3, 500, [])              # errored turn: not a use-chance
# subagent instance a1util: Read x1, Glob never -> dead
_write_turn(6, "general-purpose", 2, 200, ["Read"], agent_id="a1util")

lp._LAST_REQUEST["sess-util-1"] = {
    "obj": {"model": "claude-opus-4-8",
            "tools": [{"name": "Bash", "description": "x" * 200},
                      {"name": "Read", "description": "y"},
                      {"name": "Edit", "description": "zz"}],
            "messages": [{"role": "user", "content": "go"}]},
    "ts": 3000.0, "headers": {}, "needs_auth": False}
lp._note_subagent("sess-util-1", "general-purpose", "claude-haiku-4-5",
                  obj={"model": "claude-haiku-4-5",
                       "tools": [{"name": "Read"}, {"name": "Glob"}],
                       "messages": [{"role": "user", "content": "scan"}]},
                  agent_id="a1util", now=3001.0)

_u = lp._context_snapshot("sess-util-1", utilization=True)
_um = _u["agents"][0]
_uperc = {p["name"]: p["used"] for p in _um["tools"]["per_tool"]}
check("/_context utilization: main per-tool raw counts (3 Reads = 3, Edit 0)",
      _uperc == {"Read": 3, "Bash": 1, "Edit": 0})
check("/_context utilization: main rollup (3 evaluable turns, title+error excluded)",
      _um["utilization"]["basis"] == "capture-scan"
      and _um["utilization"]["evaluable_turns"] == 3
      and _um["utilization"]["loaded"] == 3
      and _um["utilization"]["used_distinct"] == 2)
_edit_tok = next(p["est_tokens"] for p in _um["tools"]["per_tool"]
                 if p["name"] == "Edit")
check("/_context utilization: deadweight_tokens = unused tools' schema cost",
      _um["utilization"]["deadweight_tokens"] == _edit_tok)
check("/_context utilization: per_tool sorted deadweight-first (unused, then cost)",
      _um["tools"]["per_tool"][0]["name"] == "Edit"        # used 0 floats up
      and _um["tools"]["per_tool"][1]["name"] == "Bash"    # then biggest of used
      and _um["tools"]["per_tool"][2]["name"] == "Read")
_us = _u["agents"][1]
check("/_context utilization: subagent line tallied by its own agent_id",
      _us["agent_id"] == "a1util"
      and {p["name"]: p["used"] for p in _us["tools"]["per_tool"]}
          == {"Read": 1, "Glob": 0}
      and _us["utilization"]["evaluable_turns"] == 1
      and _us["utilization"]["used_distinct"] == 1)
# default (no utilization=) stays the cheap in-memory path: no scan, no used keys
_u0 = lp._context_snapshot("sess-util-1")
check("/_context without utilization=: unchanged (no used/utilization fields)",
      "utilization" not in _u0["agents"][0]
      and "used" not in _u0["agents"][0]["tools"]["per_tool"][0]
      and _u0["agents"][0]["tools"]["per_tool"][0]["name"] == "Bash")  # biggest-first
check("/_identity exposes context_utilization capability",
      lp._identity()["capabilities"].get("context_utilization") is True)
check("/_context composition: real user prompt not miscounted as reminder",
      "user" in _cats and "assistant" in _cats and "thinking" in _cats
      and "tool_calls" in _cats)
# estimate basis when there's no receipt (the subagent path)
_cp_est = lp._composition(_comp_obj)
check("/_context composition: estimate basis sums raw char-est, no receipt",
      _cp_est["basis"] == "estimate"
      and _cp_est["total_tokens"] == sum(c["tokens"] for c in _cp_est["by_category"]))
check("/_context composition: None for openai/codex body",
      lp._composition({"input": [], "instructions": "hi"}) is None)

# --- /_context skills: per-skill roster + utilization (v0.4.14) ---------------
# The per-skill twin of the tool roster/utilization above. Roster parsed from the
# injected skills list (both wire shapes); utilization read off the RESPONSE SSE
# of the turn that issued the Skill call (2026-09-19: was a scan of assistant
# `tool_use` blocks in re-shipped request history, deduped by tool_use id —
# correct but it had to parse every request BODY to get there, which is what put
# /_context past its consumer's timeout). The SSE carries the name on the issuing
# turn, so a call is seen exactly once and no dedup set is needed to stay right.
# These fixtures therefore write BOTH: the history a real capture would contain,
# and the SSE it was issued on — so a regression that reverts to counting history
# is visible as double-counting rather than hidden by a body-less fixture.
_SKILLS_BLOCK = ("<system-reminder>\nThe following skills are available for use "
                 "with the Skill tool:\n- alpha-skill: " + "A" * 400
                 + "\n- beta-skill: " + "B" * 200
                 + "\n- gamma-skill: " + "G" * 80 + "\n</system-reminder>")
_skill_obj = {
    "model": "claude-sonnet-4-6",
    "system": [{"type": "text", "text": "PROMPT"}],
    "messages": [{"role": "user", "content": [
        {"type": "text", "text": _SKILLS_BLOCK},
        {"type": "text", "text": "do the thing"}]}]}
_sr = lp._skill_roster(_skill_obj)
check("/_context skills: roster parses entries biggest-first",
      _sr["count"] == 3 and _sr["names"][0] == "alpha-skill"
      and _sr["per_skill"][0]["schema_chars"] > _sr["per_skill"][1]["schema_chars"]
      and [p["name"] for p in _sr["per_skill"]]
          == ["alpha-skill", "beta-skill", "gamma-skill"])
check("/_context skills: roster shape mirrors tools (totals + est_tokens)",
      _sr["total_schema_chars"] == sum(p["schema_chars"] for p in _sr["per_skill"])
      and _sr["est_tokens"] == _sr["total_schema_chars"] // 4)
check("/_context skills: no skills block -> None roster",
      lp._skill_roster({"model": "m",
                        "messages": [{"role": "user", "content": "hi"}]}) is None)
check("/_context skills: openai/codex body -> None",
      lp._skill_roster({"input": [], "instructions": "hi"}) is None)
# opus-4-8 unwrapped combined block: agents roster + skills list in one string;
# the parse must slice from the SKILLS opener so the agent entry ahead is excluded.
_skill_opus_obj = {
    "model": "claude-opus-4-8",
    "messages": [{"role": "user", "content": "go"},
                 {"role": "system", "content": _AGENTS_TXT + _SKILLS_TXT}]}
_sro = lp._skill_roster(_skill_opus_obj)
check("/_context skills: unwrapped opus block -> skills only, agent entry excluded",
      _sro is not None and _sro["count"] == 1 and _sro["names"] == ["warm-cache"])

# skills utilization: disk-scan a small corpus (request bodies with the skills
# block + assistant Skill tool_use history).
_sk_dir = os.path.join(os.environ["LOG_DIR"], "sess-skill-1")
os.makedirs(_sk_dir, exist_ok=True)


def _skill_sse(issued):
    """The wire shape a Skill call streams as: the name arrives in
    input_json_delta fragments, SPLIT across deltas (the real wire fragments
    mid-token), so a reader that only handles whole-JSON deltas fails here."""
    out = []
    for i, sk in enumerate(issued):
        payload = json.dumps({"skill": sk, "args": "x"})
        head, tail = payload[:6], payload[6:]
        out += [
            'event: content_block_start',
            'data: ' + json.dumps({"type": "content_block_start", "index": i,
                                   "content_block": {"type": "tool_use",
                                                     "id": f"t{i}",
                                                     "name": "Skill",
                                                     "input": {}}}),
            'event: content_block_delta',
            'data: ' + json.dumps({"type": "content_block_delta", "index": i,
                                   "delta": {"type": "input_json_delta",
                                             "partial_json": head}}),
            'event: content_block_delta',
            'data: ' + json.dumps({"type": "content_block_delta", "index": i,
                                   "delta": {"type": "input_json_delta",
                                             "partial_json": tail}}),
            'event: content_block_stop',
            'data: ' + json.dumps({"type": "content_block_stop", "index": i}),
        ]
    return "\n".join(out) + "\n"


def _write_skill_turn(seq, role, has_skills, status, skill_calls, agent_id=None,
                      issued=()):
    # skill_calls: (tool_use_id, skill_name) carried in this body's HISTORY — a
    # faithful capture, and the old scan's input. `issued`: the skills this turn
    # actually INVOKED, streamed on its own SSE — what the tally reads now.
    base = os.path.join(_sk_dir, f"{seq:03d}-t")
    first = ({"role": "user", "content": [{"type": "text", "text": _SKILLS_BLOCK}]}
             if has_skills else {"role": "user", "content": "go"})
    msgs = [first]
    for tid, sk in skill_calls:
        msgs.append({"role": "assistant", "content": [
            {"type": "tool_use", "id": tid, "name": "Skill",
             "input": {"skill": sk, "args": "x"}}]})
    with open(base + ".request.json", "w") as fh:
        json.dump({"body": {"messages": msgs},
                   "summary": {"role": role, "agent_id": agent_id}}, fh)
    with open(base + ".response.json", "w") as fh:
        json.dump({"status_code": status}, fh)
    with open(base + ".response.sse", "w") as fh:
        fh.write(_skill_sse(issued))


# main: alpha invoked on turn 2, beta on turn 3; gamma never (deadweight).
# Turn 3 still CARRIES u1 in its history — a tally that reads history instead of
# the issuing SSE double-counts alpha here, which is the regression to catch.
_write_skill_turn(1, "parent", True, 200, [])
_write_skill_turn(2, "parent", True, 200, [("u1", "alpha-skill")],
                  issued=["alpha-skill"])
_write_skill_turn(3, "parent", True, 200,
                  [("u1", "alpha-skill"), ("u2", "beta-skill")],   # u1 re-ships
                  issued=["beta-skill"])
_write_skill_turn(4, "parent", False, 200, [])     # no skills loaded -> not evaluable
_write_skill_turn(5, "parent", True, 500, [])      # errored -> not a use-chance
# subagent instance a2sk invokes gamma once
_write_skill_turn(6, "general-purpose", True, 200,
                  [("u3", "gamma-skill")], agent_id="a2sk",
                  issued=["gamma-skill"])

lp._LAST_REQUEST["sess-skill-1"] = {"obj": _skill_obj, "ts": 4000.0,
                                    "headers": {}, "needs_auth": False}
lp._note_subagent("sess-skill-1", "general-purpose", "claude-haiku-4-5",
                  obj=_skill_obj, agent_id="a2sk", now=4001.0)

_su = lp._context_snapshot("sess-skill-1", utilization=True)
_sm = _su["agents"][0]
check("/_context skills util: counted on the ISSUING turn (re-ship not recounted)",
      {p["name"]: p["used"] for p in _sm["skills"]["per_skill"]}
      == {"alpha-skill": 1, "beta-skill": 1, "gamma-skill": 0})
check("/_context skills util: rollup (3 evaluable; no-skills + errored excluded)",
      _sm["skills_utilization"]["basis"] == "capture-scan"
      and _sm["skills_utilization"]["evaluable_turns"] == 3
      and _sm["skills_utilization"]["loaded"] == 3
      and _sm["skills_utilization"]["used_distinct"] == 2)
_gamma_tok = next(p["est_tokens"] for p in _sm["skills"]["per_skill"]
                  if p["name"] == "gamma-skill")
check("/_context skills util: deadweight = unused carriage, sorted deadweight-first",
      _sm["skills_utilization"]["deadweight_tokens"] == _gamma_tok
      and _sm["skills"]["per_skill"][0]["name"] == "gamma-skill")   # unused floats up
_ss = _su["agents"][1]
check("/_context skills util: subagent line tallied by its own agent_id",
      _ss["agent_id"] == "a2sk"
      and {p["name"]: p["used"] for p in _ss["skills"]["per_skill"]}
          == {"alpha-skill": 0, "beta-skill": 0, "gamma-skill": 1}
      and _ss["skills_utilization"]["used_distinct"] == 1)
_su0 = lp._context_snapshot("sess-skill-1")
check("/_context skills: without utilization=, roster present but no used/rollup",
      _su0["agents"][0]["skills"]["count"] == 3
      and "skills_utilization" not in _su0["agents"][0]
      and "used" not in _su0["agents"][0]["skills"]["per_skill"][0])
check("/_identity exposes context_skills capability",
      lp._identity()["capabilities"].get("context_skills") is True)
del lp._LAST_REQUEST["sess-skill-1"]

del lp._LAST_USAGE["sess-comp-1"]
del lp._LAST_REQUEST["sess-ctx-1"], lp._LAST_REQUEST["sess-ctx-cdx"]
del lp._LAST_REQUEST["sess-comp-1"]

# --- /_report: per-session cost/efficiency report (report.py) ----------------
_rep_dir = os.path.join(os.environ["LOG_DIR"], "sess-report-1")
os.makedirs(_rep_dir, exist_ok=True)
_REP_RATES = lp.PRICES["claude-opus-4-8"]   # in5 out25 cr0.5 cw5m6.25 cw1h10


def _rep_usd(tk):
    return round(tk.get("input_tokens", 0) * _REP_RATES["in"] / 1e6
                 + tk.get("output_tokens", 0) * _REP_RATES["out"] / 1e6
                 + tk.get("cache_read_input_tokens", 0) * _REP_RATES["cache_read"] / 1e6
                 + tk.get("cache_write_1h_tokens", 0) * _REP_RATES["cache_write_1h"] / 1e6, 6)


# the representative steady-state body: 3 tools (Edit never used -> deadweight),
# a # claudeMd/# userEmail reminder, and a skills block (alpha-skill never used).
_REP_BODY = {
    "model": "claude-opus-4-8",
    "system": [{"type": "text", "text": "You are Claude Code. " * 20}],
    "tools": [{"name": "Bash", "description": "b" * 400},
              {"name": "Read", "description": "r" * 40},
              {"name": "Edit", "description": "e" * 40}],
    "messages": [{"role": "user", "content": [
        {"type": "text", "text": "<system-reminder>\n# claudeMd\nProject doc.\n"
                                 + "c" * 400 + "\n# userEmail\nme@example.com\n</system-reminder>"},
        {"type": "text", "text": "The following skills are available for use with "
                                 "the Skill tool:\n- alpha-skill: does alpha " + "a" * 200 + "\n"},
        {"type": "text", "text": "do the thing"}]}],
}


def _rep_turn(seq, ts, tokens, tool_uses, woa, sysseg="SEG", text="ok"):
    base = os.path.join(_rep_dir, f"{seq:03d}-r")
    json.dump({"summary": {"role": "parent", "n_tools": 3, "agent_id": None,
                           "model": "claude-opus-4-8"}, "ts": ts, "body": _REP_BODY},
              open(base + ".request.json", "w"))
    json.dump({"status_code": 200, "role": "parent", "model": "claude-opus-4-8",
               "billing": {"billable": True, "model": "claude-opus-4-8",
                           "tokens": tokens, "est_usd": _rep_usd(tokens)},
               "meta": {"tool_uses": tool_uses, "text": text}},
              open(base + ".response.json", "w"))
    json.dump({"hash": f"h{seq}", "ttl": 3600, "ts": ts, "warm_on_arrival": woa,
               "cache_read_input_tokens": tokens.get("cache_read_input_tokens", 0),
               "segments": {"system": {"hash": sysseg, "ttl": 3600}}},
              open(base + ".warmth.json", "w"))


_T0 = 1_700_000_000.0
# turn1 cold establish (write); turns 2-3 warm reads; turn4 idle-gap miss (>1h gap, cold rewrite)
_rep_turn(1, _T0, {"input_tokens": 10, "output_tokens": 50,
                   "cache_read_input_tokens": 0, "cache_write_1h_tokens": 10000}, ["Read"], False)
_rep_turn(2, _T0 + 60, {"input_tokens": 5, "output_tokens": 50,
                        "cache_read_input_tokens": 10000, "cache_write_1h_tokens": 0}, ["Read"], True)
_rep_turn(3, _T0 + 120, {"input_tokens": 5, "output_tokens": 50,
                         "cache_read_input_tokens": 10000, "cache_write_1h_tokens": 0}, ["Bash"], True)
_rep_turn(4, _T0 + 120 + 7200, {"input_tokens": 8, "output_tokens": 50,
                                "cache_read_input_tokens": 0, "cache_write_1h_tokens": 10000}, ["Read"], False)

_rep = lp.session_report("sess-report-1")
check("/_report scope: 4 wire requests, 1 user turn (the carriage multiplier is requests)",
      _rep["scope"]["requests"] == 4 and _rep["scope"]["turns"] == 1
      and _rep["scope"]["models"] == ["claude-opus-4-8"])
_rtot = _rep["totals"]
check("/_report totals sum per-request billing (NOT cumulative)",
      _rtot["tokens"]["cache_read"] == 20000
      and _rtot["tokens"]["cache_write_1h"] == 20000
      and "global across all sessions" in _rtot["basis"])
_cd = _rep["cost_decomposition"]
_bk = {b["bucket"]: b for b in _cd["by_bucket"]}
check("/_report cost: cache_read bucket present + priced at read rate",
      _bk["cache_read"]["tokens"] == 20000
      and abs(_bk["cache_read"]["usd"] - 20000 * _REP_RATES["cache_read"] / 1e6) < 1e-9)
check("/_report INVARIANT: Σ buckets == totals.est_usd (± rounding)",
      abs(sum(b["usd"] for b in _cd["by_bucket"]) - _rtot["est_usd"]) < 1e-6)
_cm = _cd["cache_misses"]
check("/_report cache_miss: idle-gap rewrite detected + localised to preamble",
      _cm["count"] == 1 and _cm["by_cause"].get("idle_gap_gt_ttl") == 1
      and _cm["events"][0]["where"] == "preamble"
      and _cm["events"][0]["idle_gap_s"] == 7200.0)
check("/_report cost: turn-4 rewrite is the cache_write_rewrite bucket, turn-1 is initial",
      _bk["cache_write_rewrite"]["tokens"] == 10000
      and _bk["cache_write_initial"]["tokens"] == 10000)
_byc = {f["category"]: f for f in _rep["findings"]}
check("/_report finding: deadweight_tools flags Edit (loaded, never called)",
      _byc["deadweight_tools"]["confidence"] == "high"
      and _byc["deadweight_tools"]["evidence"]["used"] == 2
      and _byc["deadweight_tools"]["additive"] is True)
check("/_report finding: deadweight_skills flags alpha-skill (never invoked)",
      "deadweight_skills" in _byc and _byc["deadweight_skills"]["confidence"] == "high")
check("/_report finding: cache_misses surfaced with keep-warm lever",
      "warm-cache" in _byc["cache_misses"]["lever"]
      and _byc["cache_misses"]["suspected_cause"] == "idle_gap_gt_ttl")
_pa = _rep["token_decomposition"]["preamble"]
_dead_pt = sum(f["reclaimable_tokens_per_request"] for f in _rep["findings"]
               if f["category"] in ("deadweight_tools", "deadweight_skills")
               and f["line"] == "main")
check("/_report INVARIANT: preamble.unused_tokens_per_request == Σ main deadweight/request",
      _pa["unused_tokens_per_request"] == _dead_pt and _dead_pt > 0)
check("/_report preamble used + unused == total per request",
      _pa["used_tokens_per_request"] + _pa["unused_tokens_per_request"]
      == _pa["tokens_per_request"])
_rv = _rep["verdict"]
check("/_report verdict: score 0-100 + rating + factual headline",
      0 <= _rv["score"] <= 100 and _rv["rating"] in ("optimal", "suboptimal", "wasteful")
      and "cache-read" in _rv["headline"])
check("/_report verdict score ignores low-confidence (non-additive) findings",
      _rv["reclaimable_usd_total"] == round(sum(
          f["reclaimable_usd"] for f in _rep["findings"]
          if f.get("additive") and f["confidence"] in ("high", "medium")), 6))
check("/_report report_version + disk basis stamped",
      _rep["report_version"] == lp.report.REPORT_VERSION and _rep["basis"] == "on-disk-capture")
_w = _rep["waste"]
_wt = {t["type"]: t for t in _w["by_type"]}
check("/_report waste: total == verdict.reclaimable_usd_total (net reclaimable subset)",
      abs(_w["total_usd"] - _rep["verdict"]["reclaimable_usd_total"]) < 1e-6
      and _w["pct_of_session"] >= 0)
check("/_report waste: cold_cache priced MARGINAL (< gross), gross kept in cost_decomposition",
      "cold_cache" in _wt
      and _wt["cold_cache"]["usd"] < _rep["cost_decomposition"]["cache_misses"]["usd"]
      and _rep["cost_decomposition"]["cache_misses"]["usd"] == _bk["cache_write_rewrite"]["usd"])
check("/_report waste: deadweight tools+skills grouped by type, high confidence",
      _wt["deadweight_tools"]["confidence"] == "high"
      and _wt["deadweight_skills"]["confidence"] == "high")
check("/_report cache_misses finding reclaimable is net (gross_write - read_equiv)",
      abs(_byc["cache_misses"]["reclaimable_usd"]
          - (_byc["cache_misses"]["evidence"]["gross_write_usd"]
             - _byc["cache_misses"]["evidence"]["read_equiv_usd"])) < 1e-6)
check("/_report cold/unknown session -> note, no crash",
      lp.session_report("sess-does-not-exist")["scope"]["requests"] == 0)

# --- /_report?detail=1 series (the /_timeline data) --------------------------
_repd = lp.session_report("sess-report-1", detail=True)
_ser = _repd["series"]
check("/_report detail=1 emits per-request series (4 main-line requests, indexed 1..n)",
      _ser["count"] == 4 and [r["i"] for r in _ser["requests"]] == [1, 2, 3, 4])
check("/_report series omitted unless detail=1",
      "series" not in lp.session_report("sess-report-1"))
_sp = _ser["spine_totals"]
check("/_report series spine = three exact buckets read/write/generation",
      _ser["spine_buckets"] == ["read", "write", "generation"]
      and all(k in _sp for k in ("read", "write", "generation")))
check("/_report series INVARIANT: read = cached + uncached reads",
      abs(_sp["read"] - (_sp["read_cached"] + _sp["read_uncached"])) < 1e-6)
check("/_report series INVARIANT: read+write+generation == totals.est_usd (all main line)",
      abs((_sp["read"] + _sp["write"] + _sp["generation"]) - _repd["totals"]["est_usd"]) < 1e-6)
check("/_report series: turn1+turn4 are the cold WRITES, turns2-3 pure reads",
      _ser["requests"][0]["write_usd"] > 0 and _ser["requests"][3]["write_usd"] > 0
      and _ser["requests"][1]["write_usd"] == 0 and _ser["requests"][2]["write_usd"] == 0)
check("/_report series: per-request total == read+write+generation (each row reconciles)",
      all(abs(r["total_usd"] - (r["read_usd"] + r["write_usd"] + r["generation_usd"])) < 1e-6
          for r in _ser["requests"]))
check("/_report series: content carriage estimate split present (read drill-down)",
      set(_ser["content_carriage_est"]) == {"preamble", "conversation", "thinking"})
check("/_report series INVARIANT: Σ content_carriage_est == spine.read (read-only apportionment)",
      abs(sum(_ser["content_carriage_est"].values()) - _sp["read"]) < 1e-6)

# --- /_timeline render must not infinite-loop on the label de-collide -------------
# Regression: the end-label stacker used `while yy - placed[-1] < 14: yy =
# placed[-1] + 14`, which never terminated when two labels collided at a non-round
# magnitude — float rounding makes (x+14)-x == 13.999999999999986 < 14, pegging the
# event loop at 100% CPU and wedging the whole proxy (real incident, session
# f49861d3). These cum totals reproduce it: write(0.61372) & generation(0.573375)
# map to y within ~6.5px, so the collision branch fires. Run under a watchdog so a
# regression FAILS instead of hanging the suite (+ blocking release.sh).
import threading as _thr  # noqa: E402
_tl_report = {"series": {
    "requests": [{"read_usd": 0.963639, "write_usd": 0.61372, "generation_usd": 0.573375}],
    "spine_totals": {"read": 0.963639, "write": 0.61372, "generation": 0.573375,
                     "read_cached": 0.9, "read_uncached": 0.063639},
    "content_carriage_est": {"conversation": 0.5, "preamble": 0.3, "thinking": 0.163639}}}
_tl_box = {}
def _tl_run():
    _tl_box["html"] = lp._render_timeline_html("sess-collide", _tl_report)
_tl_t = _thr.Thread(target=_tl_run, daemon=True); _tl_t.start(); _tl_t.join(timeout=5)
check("/_timeline render terminates on colliding end-labels (no float infinite loop)",
      not _tl_t.is_alive() and "<svg" in (_tl_box.get("html") or ""))
_tl_empty = lp._render_timeline_html("sess-collide-xyz", {"series": {"requests": []}})
_tl_full = lp._render_timeline_html("sess-collide-xyz", _tl_report)
check("/_timeline <title> names the 12-char session prefix (empty + full renders agree)",
      all("<title>wirescope · cost over time · sess-collide</title>" in h for h in (_tl_empty, _tl_full)))
check("/_timeline <h1> reads 'Cost over time · <session>' on both empty and full renders",
      all("<h1>Cost over time · sess-collide-xyz</h1>" in h for h in (_tl_empty, _tl_full)))

# claudemd/useremail carriage is SUBAGENT-scoped (v4): the [wirescope:omit] lever
# only shapes spawns, so MAIN-line claudemd is informational (legitimate context,
# no main-line lever) while a SUBAGENT's inherited claudemd is real reclaimable.
_sub_dir = os.path.join(os.environ["LOG_DIR"], "sess-report-sub")
os.makedirs(_sub_dir, exist_ok=True)


def _sub_turn(seq, ts, role, agent_id, tokens, woa=True):
    base = os.path.join(_sub_dir, f"{seq:03d}-r")
    json.dump({"summary": {"role": role, "n_tools": 3, "agent_id": agent_id,
                           "model": "claude-opus-4-8"}, "ts": ts, "body": _REP_BODY},
              open(base + ".request.json", "w"))
    json.dump({"status_code": 200, "role": role, "model": "claude-opus-4-8",
               "billing": {"billable": True, "model": "claude-opus-4-8",
                           "tokens": tokens, "est_usd": _rep_usd(tokens)},
               "meta": {"tool_uses": ["Read"], "text": "ok"}},
              open(base + ".response.json", "w"))
    json.dump({"hash": f"hs{seq}", "ttl": 3600, "ts": ts, "warm_on_arrival": woa,
               "cache_read_input_tokens": tokens.get("cache_read_input_tokens", 0),
               "segments": {"system": {"hash": "SEG", "ttl": 3600}}},
              open(base + ".warmth.json", "w"))


_REP_COLD = {"input_tokens": 10, "output_tokens": 50,         # main: 1h override
             "cache_read_input_tokens": 0, "cache_write_1h_tokens": 10000}
_REP_COLD5 = {"input_tokens": 10, "output_tokens": 50,        # subagent: 5m default
              "cache_read_input_tokens": 0, "cache_write_5m_tokens": 10000}
_REP_WARM = {"input_tokens": 5, "output_tokens": 50,
             "cache_read_input_tokens": 10000, "cache_write_1h_tokens": 0}
_sub_turn(1, _T0, "parent", None, _REP_COLD, woa=False)
_sub_turn(2, _T0 + 60, "parent", None, _REP_WARM)
_sub_turn(3, _T0 + 70, "subagent", "sub-1", _REP_COLD5, woa=False)
_sub_turn(4, _T0 + 130, "subagent", "sub-1", _REP_WARM)

_srep = lp.session_report("sess-report-sub")
_sby = {(f["category"], f["line"]): f for f in _srep["findings"]}
check("/_report v4: MAIN-line claudemd carriage is informational (non-additive, $0)",
      ("main_claudemd_carriage", "main") in _sby
      and _sby[("main_claudemd_carriage", "main")]["additive"] is False
      and _sby[("main_claudemd_carriage", "main")]["reclaimable_usd"] == 0.0
      and "subagent spawns only" in _sby[("main_claudemd_carriage", "main")]["lever"])
check("/_report v4: SUBAGENT claudemd carriage IS reclaimable (additive, spawn lever)",
      ("reclaimable_claudemd", "sub-1") in _sby
      and _sby[("reclaimable_claudemd", "sub-1")]["additive"] is True
      and _sby[("reclaimable_claudemd", "sub-1")]["confidence"] == "medium"
      and "spawn prompt" in _sby[("reclaimable_claudemd", "sub-1")]["lever"]
      and _sby[("reclaimable_claudemd", "sub-1")]["reclaimable_usd"] > 0)
check("/_report v4: NO additive reclaimable_claudemd on the main line",
      ("reclaimable_claudemd", "main") not in _sby)
_swt = {t["type"]: t for t in _srep["waste"]["by_type"]}
check("/_report v4: waste claudemd_carriage comes ONLY from the subagent line",
      "claudemd_carriage" in _swt and _swt["claudemd_carriage"]["items"] == 1
      and _swt["claudemd_carriage"]["usd"] > 0)
check("/_report v4: waste total still == verdict.reclaimable (sub claudemd in, main out)",
      abs(_srep["waste"]["total_usd"] - _srep["verdict"]["reclaimable_usd_total"]) < 1e-6)

# a MAIN-ONLY session never bundles claudemd into waste (the original bug report)
_mainonly = {t["type"] for t in _rep["waste"]["by_type"]}
check("/_report v4: main-only session has NO claudemd_carriage/useremail_carriage waste",
      "claudemd_carriage" not in _mainonly and "useremail_carriage" not in _mainonly)

# carriage pricing: write rate is per-LINE (1h main override / 5m subagent default),
# observed from the billed write tokens; reads = requests - cold_writes.
_subpairs = lp.report._iter_pairs("sess-report-sub")
check("/_report carriage: write key is 1h on main, 5m on subagent (observed)",
      lp.report._line_write_key(_subpairs, "main") == "cache_write_1h"
      and lp.report._line_write_key(_subpairs, "sub-1") == "cache_write_5m")
_scl = _sby[("reclaimable_claudemd", "sub-1")]
_stpr, _sreqs = _scl["reclaimable_tokens_per_request"], _scl["requests"]
_sexp = round(_stpr * 1 * _REP_RATES["cache_write_5m"] / 1e6
              + _stpr * max(_sreqs - 1, 0) * _REP_RATES["cache_read"] / 1e6, 6)
check("/_report carriage: subagent claudemd priced at 5m write + (req-1) reads",
      _scl["reclaimable_usd"] == _sexp)
# cold-write scaling: sess-report-1 has 1 preamble idle-gap miss -> 2 cold writes
# (1 establish + 1 rewrite), at the main 1h rate; the rest are warm reads.
_dwt = _byc["deadweight_tools"]
_dtpr, _dreqs = _dwt["reclaimable_tokens_per_request"], _dwt["requests"]
_dexp = round(_dtpr * 2 * _REP_RATES["cache_write_1h"] / 1e6
              + _dtpr * max(_dreqs - 2, 0) * _REP_RATES["cache_read"] / 1e6, 6)
check("/_report carriage: main deadweight = 2 cold writes (1 establish + 1 miss) @1h + reads",
      _rep["cost_decomposition"]["cache_misses"]["preamble_rewrites"] == 1
      and _dwt["reclaimable_usd"] == _dexp)

# regression: the Starlette app must wire startup via the lifespan context
# manager, NOT the on_startup= constructor hook — on_startup= was removed in the
# Starlette 1.x line, so an unpinned install silently dropped the hold loop.
check("server app uses lifespan, not the removed on_startup= hook",
      lp.app.router.lifespan_context is not None
      and not getattr(lp.app.router, "on_startup", []))

# regression: capture seq RESETS on a proxy restart, so a session spanning a
# restart has post-restart turns with LOWER seq than its pre-restart turns.
# _iter_pairs must order by timestamp, not seq/filename, or the miss detector
# runs backwards across the restart and hides the real idle-gap expiry.
_rs_dir = os.path.join(os.environ["LOG_DIR"], "sess-report-restart")
os.makedirs(_rs_dir, exist_ok=True)


def _rs_turn(seq, ts, tokens, woa):
    base = os.path.join(_rs_dir, f"{seq:03d}-r")
    json.dump({"summary": {"role": "parent", "n_tools": 0, "agent_id": None,
                           "model": "claude-opus-4-8"}, "ts": ts, "body": {}},
              open(base + ".request.json", "w"))
    json.dump({"status_code": 200, "role": "parent", "model": "claude-opus-4-8",
               "billing": {"billable": True, "model": "claude-opus-4-8",
                           "tokens": tokens, "est_usd": _rep_usd(tokens)},
               "meta": {"tool_uses": [], "text": "ok"}},
              open(base + ".response.json", "w"))
    json.dump({"hash": f"h{seq}", "ttl": 3600, "ts": ts, "warm_on_arrival": woa,
               "cache_read_input_tokens": tokens.get("cache_read_input_tokens", 0),
               "segments": {"system": {"hash": "RSEG", "ttl": 3600}}},
              open(base + ".warmth.json", "w"))


_RS0 = 1_700_000_000.0
# night: high seq (pre-restart). morning: low seq (counter reset), 6h later, cold.
_rs_turn(700, _RS0, {"input_tokens": 10, "output_tokens": 20,
                     "cache_read_input_tokens": 0, "cache_write_1h_tokens": 5000}, False)
_rs_turn(701, _RS0 + 60, {"input_tokens": 5, "output_tokens": 20,
                          "cache_read_input_tokens": 5000, "cache_write_1h_tokens": 0}, True)
_rs_turn(2, _RS0 + 6 * 3600, {"input_tokens": 8, "output_tokens": 20,
                              "cache_read_input_tokens": 0, "cache_write_1h_tokens": 5000}, False)
_rs_pairs = lp.report._iter_pairs("sess-report-restart")
check("/_report _iter_pairs orders by timestamp, not seq (restart-stable)",
      [p["stem"][:3] for p in _rs_pairs] == ["700", "701", "002"])
_rs = lp.session_report("sess-report-restart")
_rcm = _rs["cost_decomposition"]["cache_misses"]
check("/_report catches the overnight idle-gap miss across a restart (not hidden as eviction)",
      _rcm["count"] == 1 and _rcm["by_cause"].get("idle_gap_gt_ttl") == 1
      and _rcm["events"][0]["idle_gap_s"] == 6 * 3600 - 60)  # gap from last night turn

# --- /_report receipts-first: the body is DEFERRED, and the tool tally comes
# --- off each turn's own receipt/SSE rather than re-shipped history -----------
# The tool tally: counted off meta.tool_uses (the ISSUING turn's receipt), NOT by
# walking re-shipped history. This is the behaviour, so assert it on a session
# whose history and receipts DISAGREE — a call whose tool_result never came back
# (interrupted turn, or simply the last call of a session) exists on the receipt
# and never enters any request body. The old history walk could not see it.
_ta_dir = os.path.join(os.environ["LOG_DIR"], "sess-report-attr")
os.makedirs(_ta_dir, exist_ok=True)


def _ta_turn(seq, ts, tool_uses, messages, sse_cmds=()):
    base = os.path.join(_ta_dir, f"{seq:03d}-a")
    # `ts` as the ISO STRING the writer really emits: core._head_ts matches a
    # quoted ts only, so a float-epoch fixture silently takes the full-parse
    # fallback and cannot exercise the receipts-first path at all.
    json.dump({"summary": {"role": "parent", "n_tools": 1, "agent_id": None,
                           "model": "claude-opus-4-8"},
               "ts": datetime.datetime.fromtimestamp(ts).isoformat(timespec="seconds"),
               "body": {"tools": [{"name": "Bash"}], "messages": messages}},
              open(base + ".request.json", "w"))
    json.dump({"status_code": 200, "role": "parent", "model": "claude-opus-4-8",
               "billing": {"billable": True, "model": "claude-opus-4-8",
                           "tokens": {"input_tokens": 10, "output_tokens": 5},
                           "est_usd": 0.001},
               "meta": {"tool_uses": list(tool_uses), "text": "ok"}},
              open(base + ".response.json", "w"))
    # a minimal but REAL SSE: the tool input arrives as input_json_delta frames,
    # which is the only place the command string exists on the issuing turn.
    with open(base + ".response.sse", "w") as fh:
        for i, cmd in enumerate(sse_cmds):
            fh.write('data: ' + json.dumps({
                "type": "content_block_start", "index": i,
                "content_block": {"type": "tool_use", "id": f"t{seq}_{i}",
                                  "name": "Bash", "input": {}}}) + "\n")
            frag = json.dumps({"command": cmd})
            fh.write('data: ' + json.dumps({
                "type": "content_block_delta", "index": i,
                "delta": {"type": "input_json_delta", "partial_json": frag}}) + "\n")
            fh.write('data: ' + json.dumps({
                "type": "content_block_stop", "index": i}) + "\n")


_TA0 = 1_700_100_000.0
# turn 1 issues a Bash; turn 2 carries its result in history and issues another;
# turn 3 issues a FINAL Bash whose result never comes back (no turn 4).
_ta_use1 = {"role": "assistant", "content": [
    {"type": "tool_use", "id": "u1", "name": "Bash", "input": {"command": "grep x f"}}]}
_ta_res1 = {"role": "user", "content": [
    {"type": "tool_result", "tool_use_id": "u1", "content": "out"}]}
_ta_turn(1, _TA0, ["Bash"], [{"role": "user", "content": "go"}],
         sse_cmds=["grep x f"])
_ta_turn(2, _TA0 + 30, ["Bash"], [{"role": "user", "content": "go"}, _ta_use1, _ta_res1],
         sse_cmds=["grep y f"])
# turn 3's command arrives `cd`-PREFIXED, the way the model emits it and the SSE
# records it. It must still count as a grep: reading the raw first word files it
# under `cd` and the hint silently loses it (1,628 such calls on one live
# session). Mutation-proven — without a cd-prefixed fixture here, dropping the
# unwrap entirely leaves every other check in this block green.
_ta_turn(3, _TA0 + 60, ["Bash"],
         [{"role": "user", "content": "go"}, _ta_use1, _ta_res1],
         sse_cmds=["cd /tmp/proj && grep z f"])
_ta_pairs = lp.report._iter_pairs("sess-report-attr")
# A request record holds that turn's whole `messages` array (mean 347 KB on the
# session that prompted this), so _iter_pairs must not parse one up front.
check("/_report _iter_pairs leaves the request body unparsed (receipts-first)",
      len(_ta_pairs) == 3
      and all(p["body"] is None for p in _ta_pairs)
      and all(p["path"] is not None for p in _ta_pairs))
# ...and _pair_body materialises it on demand, memoising so a second ask is free.
_pb = _ta_pairs[0]
check("/_report _pair_body loads the body on demand and memoises it",
      (lp.report._pair_body(_pb) or {}).get("messages") is not None
      and _pb["body"] is not None and _pb["body"] is not False)
# A record with NO body must memoise the MISS as False, not leave it None —
# None is the "not looked yet" sentinel, so a bodiless record would otherwise be
# re-read from disk on every ask. Correctness is identical either way, which is
# exactly why this needs pinning: the regression is invisible except in wall time.
_nb_dir = os.path.join(os.environ["LOG_DIR"], "sess-report-nobody")
os.makedirs(_nb_dir, exist_ok=True)
_nb_base = os.path.join(_nb_dir, "001-n")
json.dump({"summary": {"role": "parent", "n_tools": 0, "agent_id": None},
           "ts": "2026-01-01T00:00:00"},          # no "body" key at all
          open(_nb_base + ".request.json", "w"))
json.dump({"status_code": 200, "billing": {}}, open(_nb_base + ".response.json", "w"))
_nb = lp.report._iter_pairs("sess-report-nobody")[0]
check("/_report _pair_body memoises a MISS as False (never re-reads a bodiless record)",
      lp.report._pair_body(_nb) is None and _nb["body"] is False
      and lp.report._pair_body(_nb) is None)

_ta_attr, _ta_hints = lp.report._tool_result_attribution(_ta_pairs)
# 3 receipts, each with one Bash => 3. A history walk sees only u1 (the one whose
# result was echoed back) => 1. Pinning 3 is what makes this receipts-first.
check("/_report tool tally counts every ISSUED call, incl. one whose result never returned",
      _ta_attr["main"]["Bash"]["calls"] == 3)
check("/_report tool tally no longer carries the unread result_tokens field",
      "result_tokens" not in _ta_attr["main"]["Bash"])
# the cheaper-tool hint reads the command off the SSE (3 greps >= the 2 threshold)
_ta_cheap = [h for h in _ta_hints if h[0] == "cheaper_tool"]
check("/_report cheaper-tool hint reads the command off the response SSE",
      _ta_cheap == [("cheaper_tool", "main", "grep", "Grep", 3)])

# The SSE carries the command the MODEL emitted; the CLI strips a leading
# `cd <root> &&` before writing history. Read raw, such a command's first word is
# `cd` and the real verb is invisible — measured 1,628 grep/sed/ls/cat calls on
# one live session. Unwrapping is what keeps the SSE reading comparable.
check("/_report unwraps a leading `cd <dir> &&` so the real verb is the first word",
      lp.report._unwrap_cd("cd /a/b && grep -rn x .") == "grep -rn x ."
      and lp.report._unwrap_cd("cd /a && cd /b && sed -n 1,5p f") == "sed -n 1,5p f"
      and lp.report._unwrap_cd("cd '/a b' && ls") == "ls"
      and lp.report._unwrap_cd('cd "/a b" && ls') == "ls")
# ...and does NOT eat a command that merely mentions cd, or a bare cd.
check("/_report cd-unwrap leaves a non-prefix `cd` alone",
      lp.report._unwrap_cd("grep -rn 'cd x' .") == "grep -rn 'cd x' ."
      and lp.report._unwrap_cd("cd /a/b") == "cd /a/b"
      and lp.report._unwrap_cd("cdto && ls") == "cdto && ls")

check("/_identity exposes context_report capability + endpoint",
      lp._identity()["capabilities"].get("context_report") is True
      and lp._identity()["endpoints"].get("report") == "/_report")
_ident = lp._identity()
check("/_identity exposes strip_thinking capability + /_strip endpoint",
      _ident["capabilities"].get("strip_thinking", {}).get("available") is True
      and "default" in _ident["capabilities"]["strip_thinking"]
      and _ident["endpoints"].get("strip") == "/_strip"
      and _ident["capabilities"]["wirescope"].get("strip_thinking") is True)

# --- STRIP_PRIOR_THINKING: prior-turn thinking strip + monster guard ----------
import copy as _copy
_spt_save = (lp.transforms.STRIP_PRIOR_THINKING, lp.transforms.STRIP_THINK_MAX_BODY_RATIO)
lp.transforms.STRIP_PRIOR_THINKING = True
lp.transforms.STRIP_THINK_MAX_BODY_RATIO = 4.0


def _spt_msgs():
    # turn 1: user -> assistant(thinking+text); turn 2 (current): user -> assistant(thinking+text)
    return [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "a fairly long block of prior reasoning ...",
             "signature": "sig1"},
            {"type": "text", "text": "ok"}]},
        {"role": "user", "content": "second question"},      # last real user turn (current)
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "CURRENT turn thinking — must survive"},
            {"type": "text", "text": "answer"}]},
    ]

_o = {"messages": _spt_msgs()}
_r = lp.transforms._strip_prior_thinking(_o)
check("strip_prior_thinking: strips the prior turn's thinking",
      _r and _r.get("stripped") is True and _r["removed_thinking_blocks"] == 1)
check("strip_prior_thinking: prior assistant text survives the strip",
      [b.get("type") for b in _o["messages"][1]["content"]] == ["text"])
check("strip_prior_thinking: CURRENT-turn thinking is never touched",
      any(b.get("type") == "thinking" for b in _o["messages"][3]["content"]))

# monster guard: body dwarfs thinking -> skip (no mutation)
_mon = {"messages": [
    {"role": "user", "content": "q"},
    {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "tiny"},
        {"type": "tool_use", "input": {"x": "y"}}]},
    {"role": "user", "content": [{"type": "tool_result",
        "content": "HUGE TOOL OUTPUT " * 200}]},
    {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
    {"role": "user", "content": "next real turn"},
    {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "current"}, {"type": "text", "text": "a"}]},
]}
# DECISION B (v0.4.35): cold-gating removed the warm bust, so we always strip
# from cold even on a monster (body-dominated) history -> free reclaim, L1 honored.
_mon_b = _copy.deepcopy(_mon)
_mr = lp.transforms._strip_prior_thinking(_mon_b)
check("strip_prior_thinking: Decision B strips the monster from cold",
      _mr and _mr.get("stripped") is True
      and _mr.get("guard_reason") == "cold_latch_strip"
      and _mr["body_thinking_ratio"] > 4.0
      and not any(b.get("type") == "thinking" for b in _mon_b["messages"][1]["content"]))

# experimental kill knob STRIP_GUARD_COLD_RATIO -> restores old A (no-strip monster)
lp.transforms.STRIP_GUARD_COLD_RATIO = True
_mon_a = _copy.deepcopy(_mon)
_mra = lp.transforms._strip_prior_thinking(_mon_a)
check("strip_prior_thinking: COLD_RATIO knob restores monster no-strip (experimental A)",
      _mra and _mra.get("stripped") is False
      and _mra.get("skipped_reason") == "cold_latch_no_strip"
      and any(b.get("type") == "thinking" for b in _mon_a["messages"][1]["content"]))
lp.transforms.STRIP_GUARD_COLD_RATIO = False

# ---- STICKY COLD-GATED GUARD LATCH (anti-flap, v0.4.35) -------------------
_dec = lp.transforms._strip_thinking_guard_decision
_LATCH = lp.transforms._STRIP_GUARD_LATCH
_o_dummy = {"messages": _spt_msgs()}

# A latched decision is reused verbatim and OVERRIDES the per-turn ratio (the
# flap fix): a no-strip latch declines even when ratio is low enough to strip.
_LATCH["sessA"] = False
_rA = _dec(_o_dummy, "sessA", 1.0, 1)        # ratio 1.0 << 4.0 would otherwise strip
check("guard latch: no-strip latch overrides a strippable ratio",
      _rA == (False, "latched_no_strip"))
_LATCH["sessB"] = True
_rB = _dec(_o_dummy, "sessB", 99.0, 1)       # monster ratio would otherwise decline
check("guard latch: strip latch overrides a monster ratio",
      _rB == (True, "latched_strip"))
_LATCH.pop("sessA", None); _LATCH.pop("sessB", None)

# COLD-GATE: with no latch, a WARM incoming thinking-prefix declines WITHOUT
# latching (don't originate a bust; wait for a cold moment to decide durably).
_orig_warm = lp.transforms._incoming_thinking_prefix_warm
lp.transforms._incoming_thinking_prefix_warm = lambda o, e: True
_rW = _dec(_o_dummy, "sessWarm", 1.0, 1)
check("guard latch: warm prefix + no latch -> decline, no latch set",
      _rW == (False, "warm_no_latch") and "sessWarm" not in _LATCH)

# COLD/ABSENT incoming prefix -> establish the latch now (rides the cold write).
lp.transforms._incoming_thinking_prefix_warm = lambda o, e: False
_rC = _dec(_o_dummy, "sessCold", 1.0, 1)      # ratio<MAX -> latch strip
check("guard latch: cold prefix latches the decision (strip)",
      _rC == (True, "cold_latch_strip") and _LATCH.get("sessCold") is True)
# DECISION B: cold + monster ratio still latches STRIP (ratio vestigial at cold).
_rM = _dec(_o_dummy, "sessColdMon", 99.0, 1)
check("guard latch: Decision B latches strip even at a monster ratio (cold)",
      _rM == (True, "cold_latch_strip") and _LATCH.get("sessColdMon") is True)
# experimental knob restores old A (cold + monster -> no-strip latch)
lp.transforms.STRIP_GUARD_COLD_RATIO = True
_rMa = _dec(_o_dummy, "sessColdMonA", 99.0, 1)
check("guard latch: COLD_RATIO knob latches no-strip at monster ratio (cold)",
      _rMa == (False, "cold_latch_no_strip") and _LATCH.get("sessColdMonA") is False)
lp.transforms.STRIP_GUARD_COLD_RATIO = False
_LATCH.pop("sessColdMonA", None)
# ledger can't judge -> conservative decline, no latch
lp.transforms._incoming_thinking_prefix_warm = lambda o, e: None
_rU = _dec(_o_dummy, "sessUnk", 1.0, 1)
check("guard latch: warmth-unknown -> decline, no latch",
      _rU == (False, "warmth_unknown") and "sessUnk" not in _LATCH)
lp.transforms._incoming_thinking_prefix_warm = _orig_warm

# PERSISTENCE round-trip: set -> reload drops in-memory then restores from store.
lp.transforms._strip_guard_set_latch("sessPersist", True)
_LATCH.pop("sessPersist", None)               # simulate a restart dropping memory
import proxylab.restore as _restore_mod
_restore_mod._restore_strip_guard_latches()
check("guard latch: persists + reloads across a restart",
      _LATCH.get("sessPersist") is True)
lp.transforms._ws_forget("sessPersist")       # cleanup (in-memory + DB row)
_LATCH.pop("sessCold", None); _LATCH.pop("sessColdMon", None)

# no prior history (only the current turn) -> None
check("strip_prior_thinking: no prior turn -> None",
      lp.transforms._strip_prior_thinking(
          {"messages": [{"role": "user", "content": "only turn"},
                        {"role": "assistant", "content": [
                            {"type": "thinking", "thinking": "t"},
                            {"type": "text", "text": "a"}]}]}) is None)

# tool_result-only user message is NOT a real user turn (mid-loop plumbing)
check("strip_prior_thinking: tool_result-only msg is not a user-turn boundary",
      lp.transforms._is_real_user_turn(
          {"role": "user", "content": [{"type": "tool_result", "content": "r"}]}) is False
      and lp.transforms._is_real_user_turn(
          {"role": "user", "content": [{"type": "text", "text": "hi"}]}) is True)

# /_context decision panel: prior thinking split + ratio + verdict (no flag dep)
_pan = lp._composition({"model": "claude-opus-4-8", "messages": _spt_msgs()})
_pp = _pan.get("strip_prior_thinking")
check("composition: strip_prior_thinking panel surfaces prior thinking + verdict",
      _pp and _pp["prior_thinking_tokens"] > 0 and _pp["current_thinking_tokens"] > 0
      and _pp["would_strip"] is True and _pp["body_thinking_ratio"] <= 4.0
      and _pp["est_read_reclaim_usd_per_turn"] is not None)
check("composition: panel verdict flips to skip on body-dominated history",
      (lambda p: p and p["would_strip"] is False and p["body_thinking_ratio"] > 4.0)(
          lp._composition(_copy.deepcopy(_mon)).get("strip_prior_thinking")))
check("composition: no panel when there is no prior thinking",
      "strip_prior_thinking" not in lp._composition(
          {"model": "claude-opus-4-8",
           "messages": [{"role": "user", "content": "only turn"},
                        {"role": "assistant", "content": [
                            {"type": "thinking", "thinking": "t"},
                            {"type": "text", "text": "a"}]}]}))

# disabled flag -> always None
lp.transforms.STRIP_PRIOR_THINKING = False
check("strip_prior_thinking: disabled flag -> None",
      lp.transforms._strip_prior_thinking({"messages": _spt_msgs()}) is None)

# --- PER-SESSION override: directive + endpoint (consumer opt-in) -------------
# Global OFF; a [wirescope:strip-thinking on] directive opts THIS session in.
lp.transforms.STRIP_PRIOR_THINKING = False
lp.transforms._STRIP_OVERRIDE.clear()
def _spt_dir_obj(directive=None, sid="sess-strip-dir"):
    sys_txt = "AGENT PROMPT"
    if directive is not None:
        sys_txt += f"\n[wirescope:strip-thinking {directive}]"
    return {"model": "claude-opus-4-8",
            "metadata": {"user_id": json.dumps({"session_id": sid})},
            "system": [{"type": "text", "text": sys_txt}],
            "messages": _spt_msgs()}
check("strip override: directive 'on' strips even with global OFF",
      (lambda r: r and r.get("stripped") is True)(
          lp.transforms._strip_prior_thinking(_spt_dir_obj("on"))))
# stickiness: a later directive-LESS turn of the same session still strips
check("strip override: sticky — directive-less follow-up turn still strips",
      (lambda r: r and r.get("stripped") is True)(
          lp.transforms._strip_prior_thinking(_spt_dir_obj(None))))
# explicit 'off' directive forces OFF even if global were ON
lp.transforms.STRIP_PRIOR_THINKING = True
check("strip override: directive 'off' declines even with global ON",
      lp.transforms._strip_prior_thinking(_spt_dir_obj("off", sid="sess-strip-off")) is None)
lp.transforms.STRIP_PRIOR_THINKING = False
# SERVER-ORDER integration: the directive-strip runs BEFORE _strip_prior_thinking
# in the real chain, so a directive in the system region must be resolved into the
# sticky store FIRST (the early _strip_thinking_enabled call) or turn 1 silently
# never strips. Simulate the real order: resolve -> strip directives -> act.
_so_obj = _spt_dir_obj("on", sid="sess-server-order")
lp.transforms._strip_thinking_enabled(_so_obj)            # early resolve (server)
lp.transforms._ws_strip_directives(_so_obj)               # directive removed from wire
check("strip override: system directive survives the directive-strip (server order)",
      "[wirescope:" not in lp.writer._sys_text(_so_obj)    # model never sees it
      and (lambda r: r and r.get("stripped") is True)(
          lp.transforms._strip_prior_thinking(_so_obj)))   # but turn 1 still strips
lp.transforms._strip_thinking_set_override("sess-server-order", None)
# endpoint setter: on / clear
lp.transforms._strip_thinking_set_override("sess-ep", True)
check("strip override: endpoint setter on -> strips with global OFF",
      (lambda r: r and r.get("stripped") is True)(
          lp.transforms._strip_prior_thinking(
              {"model": "claude-opus-4-8", "metadata": {"user_id": json.dumps({"session_id": "sess-ep"})},
               "messages": _spt_msgs()})))
check("strip override: clearing the override falls back to global (OFF -> None)",
      lp.transforms._strip_thinking_set_override("sess-ep", None) is None
      and lp.transforms._strip_prior_thinking(
          {"model": "claude-opus-4-8", "metadata": {"user_id": json.dumps({"session_id": "sess-ep"})},
           "messages": _spt_msgs()}) is None)
# _ws_forget drops the override
lp.transforms._strip_thinking_set_override("sess-forget", True)
lp.transforms._ws_forget("sess-forget")
check("strip override: _ws_forget drops the per-session override",
      "sess-forget" not in lp.transforms._STRIP_OVERRIDE)
# resolver vocabulary
check("strip override: resolver maps off/on/l1/l2/bare/last-wins to LEVEL",
      lp.transforms._ws_resolve_strip_thinking([("strip-thinking", "on")]) == 1
      and lp.transforms._ws_resolve_strip_thinking([("strip-thinking", "off")]) == 0
      and lp.transforms._ws_resolve_strip_thinking([("strip-thinking", "l1")]) == 1
      and lp.transforms._ws_resolve_strip_thinking([("strip-thinking", "l2")]) == 2
      and lp.transforms._ws_resolve_strip_thinking([("strip-thinking", "")]) == 1
      and lp.transforms._ws_resolve_strip_thinking([("omit", "x")]) is None
      and lp.transforms._ws_resolve_strip_thinking(
          [("strip-thinking", "l2"), ("strip-thinking", "off")]) == 0)
# PERSISTENCE / anti-flap: an override survives an in-memory wipe via SQLite
# reload (a restart must not silently flip strip state against a warm cache).
lp.transforms._strip_thinking_set_override("sess-persist", True)
_persist_row = lp.store.db().execute(
    "SELECT enabled FROM strip_override WHERE owner=? AND session_id=?",
    (lp.store.OWNER, "sess-persist")).fetchone()
check("strip override: endpoint setter write-throughs to SQLite",
      _persist_row is not None and _persist_row[0] == 1)
lp.transforms._STRIP_OVERRIDE.clear()                       # simulate a restart
_n_reload = lp.restore._restore_strip_overrides()
check("strip override: survives a restart (reload restores the dict)",
      lp.transforms._STRIP_OVERRIDE.get("sess-persist") == 1)
# clearing the override deletes the persisted row (no stale resurrection)
lp.transforms._strip_thinking_set_override("sess-persist", None)
check("strip override: clearing deletes the persisted row",
      lp.store.db().execute(
          "SELECT 1 FROM strip_override WHERE owner=? AND session_id=?",
          (lp.store.OWNER, "sess-persist")).fetchone() is None)
# _ws_forget also drops the persisted row (sweep hygiene)
lp.transforms._strip_thinking_set_override("sess-forget2", True)
lp.transforms._ws_forget("sess-forget2")
check("strip override: _ws_forget deletes the persisted row too",
      lp.store.db().execute(
          "SELECT 1 FROM strip_override WHERE owner=? AND session_id=?",
          (lp.store.OWNER, "sess-forget2")).fetchone() is None)
# DELIBERATE-FLIP latch: an explicit per-session level change establishes the
# guard latch IMMEDIATELY (so a warm session strips on the next turn instead of
# no-op'ing until it goes cold). enable>=1 -> latch strip; disable 0 -> no-strip;
# clear -> drop the latch. Re-asserting the SAME level must NOT re-latch.
lp.transforms._STRIP_GUARD_LATCH.clear()
lp.transforms._strip_thinking_set_override("sess-flip", 2)
check("strip flip: explicit enable establishes guard latch=strip immediately",
      lp.transforms._STRIP_GUARD_LATCH.get("sess-flip") is True)
lp.transforms._STRIP_GUARD_LATCH["sess-flip"] = "sentinel"   # detect a re-latch
lp.transforms._strip_thinking_set_override("sess-flip", 2)   # same level -> no-op
check("strip flip: re-asserting the same level does not re-latch",
      lp.transforms._STRIP_GUARD_LATCH.get("sess-flip") == "sentinel")
lp.transforms._strip_thinking_set_override("sess-flip", 0)   # disable -> no-strip
check("strip flip: explicit disable latches no-strip",
      lp.transforms._STRIP_GUARD_LATCH.get("sess-flip") is False)
lp.transforms._strip_thinking_set_override("sess-flip", None)  # clear -> drop latch
check("strip flip: clear drops the guard latch (cold-gate re-decides fresh)",
      "sess-flip" not in lp.transforms._STRIP_GUARD_LATCH)
# ALREADY-SET override (no change event, warm prefix) still latches: the guard
# treats a present override as deliberate intent and establishes strip on sight,
# so a session set to L2 before the latch existed (deploy/restart reload, or an
# idempotently-asserted level) strips instead of declining warm_no_latch forever.
lp.transforms._STRIP_OVERRIDE.clear()
lp.transforms._STRIP_GUARD_LATCH.clear()
lp.transforms._STRIP_OVERRIDE["sess-ov"] = 2          # present, but NO latch, NO change
_ovdec, _ovreason = lp.transforms._strip_thinking_guard_decision(
    {"messages": [{"role": "user", "content": "x"}]}, "sess-ov", 1.0, 0)
check("guard: present override establishes latch=strip on sight (covers already-set warm)",
      _ovdec is True and _ovreason == "override_latch_strip"
      and lp.transforms._STRIP_GUARD_LATCH.get("sess-ov") is True)
lp.transforms._STRIP_OVERRIDE.clear()
lp.transforms._STRIP_GUARD_LATCH.clear()
# --- L2 strip level: L2 = L1 + the shady bust-riders -------------------------
# level 2 sets thinking ON (L1) AND opens the L2 gate; persists + reloads as 2.
lp.transforms._strip_thinking_set_override("sess-l2", 2)
check("strip level: L2 setter -> level 2 enables both L1 and L2 gates",
      lp.transforms._STRIP_OVERRIDE.get("sess-l2") == 2)
_l2obj = {"metadata": {"user_id": json.dumps({"session_id": "sess-l2"})},
          "messages": [{"role": "user", "content": "x"}]}
check("strip level: L2 -> _strip_thinking_enabled AND _strip_l2_enabled",
      lp.transforms._strip_thinking_enabled(_l2obj) is True
      and lp.transforms._strip_l2_enabled(_l2obj) is True)
lp.transforms._strip_thinking_set_override("sess-l1", 1)
_l1obj = {"metadata": {"user_id": json.dumps({"session_id": "sess-l1"})},
          "messages": [{"role": "user", "content": "x"}]}
check("strip level: L1 -> thinking enabled but L2 gate CLOSED",
      lp.transforms._strip_thinking_enabled(_l1obj) is True
      and lp.transforms._strip_l2_enabled(_l1obj) is False)
lp.transforms._STRIP_OVERRIDE.clear()
_n_reload2 = lp.restore._restore_strip_overrides()
check("strip level: L2 level survives a restart (reloads as int 2)",
      lp.transforms._STRIP_OVERRIDE.get("sess-l2") == 2)
lp.transforms._strip_thinking_set_override("sess-l2", None)
lp.transforms._strip_thinking_set_override("sess-l1", None)
lp.transforms._STRIP_OVERRIDE.clear()
lp.transforms.STRIP_PRIOR_THINKING, lp.transforms.STRIP_THINK_MAX_BODY_RATIO = _spt_save

# --- STRIP_PRIOR_EDIT_ACKS: collapse prior Edit/Write success boilerplate ------
_sea_save = lp.transforms.STRIP_PRIOR_EDIT_ACKS
lp.transforms.STRIP_PRIOR_EDIT_ACKS = True
_UPD = ("The file %s has been updated successfully. (file state is current in "
        "your context — no need to Read it back)")
_NEW = ("File created successfully at: %s (file state is current in your "
        "context — no need to Read it back)")


def _sea_msgs():
    # prior turn: Edit(e1) -> ack; current turn: Edit(e2) -> ack (must survive)
    return [
        {"role": "user", "content": "do an edit"},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "e1", "name": "Edit",
             "input": {"file_path": "/x.py", "old_string": "a", "new_string": "b"}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "e1",
             "content": _UPD % "/x.py", "is_error": False}]},
        {"role": "assistant", "content": [{"type": "text", "text": "edited"}]},
        {"role": "user", "content": "now do another"},        # last real user boundary
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "e2", "name": "Edit",
             "input": {"file_path": "/y.py", "old_string": "c", "new_string": "d"}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "e2",
             "content": _UPD % "/y.py", "is_error": False}]},
    ]


_so = {"messages": _sea_msgs()}
# CONSUMED-vs-LIVE (2026-07-20): last_asst = idx 5 (Edit e2). The e1 ack at idx 2
# is CONSUMED (below last_asst) -> collapsed deterministically, no busted_from.
# The e2 ack at idx 6 is the LIVE frontier ack (after last_asst) -> kept.
_sr = lp.transforms._strip_consumed_edit_acks(_so)
check("strip_consumed_edit_acks: collapses the consumed ack",
      _sr and _sr.get("stripped") is True and _sr["collapsed_edit_acks"] == 1)
check("strip_consumed_edit_acks: consumed ack body becomes 'ok'",
      _so["messages"][2]["content"][0]["content"] == "ok")
check("strip_consumed_edit_acks: byte-stable envelope (tool_use_id kept)",
      _so["messages"][2]["content"][0]["tool_use_id"] == "e1")
check("strip_consumed_edit_acks: LIVE frontier ack is never touched",
      _so["messages"][6]["content"][0]["content"].startswith("The file /y.py"))
check("strip_consumed_edit_acks: idempotent re-run -> None (already collapsed)",
      lp.transforms._strip_consumed_edit_acks(_so) is None)

# DETERMINISTIC + BUST-FREE: fires every turn with no bust to ride (no
# busted_from param at all). A body with no consumed ack (only the live frontier)
# collapses NOTHING.
_gate = {"messages": _sea_msgs()[:2] + [{"role": "user", "content": [
    {"type": "tool_result", "tool_use_id": "e1",
     "content": _UPD % "/x.py", "is_error": False}]}]}
# here last_asst = idx 1, the only ack (idx 2) is LIVE -> untouched
check("strip_consumed_edit_acks: a live-only ack (nothing consumed) -> None",
      lp.transforms._strip_consumed_edit_acks(_gate) is None
      and _gate["messages"][2]["content"][0]["content"].startswith("The file /x.py"))
# failed edit keeps its diagnostic text (consumed: reaction at idx 3)
_fail = {"messages": [
    {"role": "user", "content": "edit"},
    {"role": "assistant", "content": [
        {"type": "tool_use", "id": "f1", "name": "Edit", "input": {"file_path": "/z"}}]},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "f1",
         "content": "Error: old_string not found in /z", "is_error": True}]},
    {"role": "assistant", "content": [{"type": "text", "text": "retry"}]},
    {"role": "user", "content": "next"},
]}
check("strip_consumed_edit_acks: failed edit (is_error) is kept verbatim",
      lp.transforms._strip_consumed_edit_acks(_fail) is None
      and _fail["messages"][2]["content"][0]["content"].startswith("Error:"))

# a non-edit tool_result that happens to contain the phrase is NOT collapsed
# (collapse requires the result's tool_use to be an edit tool, paired by id)
_bash = {"messages": [
    {"role": "user", "content": "run"},
    {"role": "assistant", "content": [
        {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "echo hi"}}]},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "b1",
         "content": "log: record has been updated successfully", "is_error": False}]},
    {"role": "assistant", "content": [{"type": "text", "text": "seen"}]},
    {"role": "user", "content": "next"},
]}
check("strip_consumed_edit_acks: non-edit result with the phrase is left alone",
      lp.transforms._strip_consumed_edit_acks(_bash) is None)

# Write's distinct "File created successfully at:" form also collapses (consumed)
_wr = {"messages": [
    {"role": "user", "content": "write"},
    {"role": "assistant", "content": [
        {"type": "tool_use", "id": "w1", "name": "Write", "input": {"file_path": "/n"}}]},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "w1", "content": _NEW % "/n", "is_error": False}]},
    {"role": "assistant", "content": [{"type": "text", "text": "wrote"}]},
    {"role": "user", "content": "next"},
]}
_wrr = lp.transforms._strip_consumed_edit_acks(_wr)
check("strip_consumed_edit_acks: Write 'File created…' ack collapses",
      _wrr and _wrr["collapsed_edit_acks"] == 1
      and _wr["messages"][2]["content"][0]["content"] == "ok")

# guards: disabled flag, and no assistant-below (nothing consumed) -> None
lp.transforms.STRIP_PRIOR_EDIT_ACKS = False
check("strip_consumed_edit_acks: disabled flag -> None",
      lp.transforms._strip_consumed_edit_acks({"messages": _sea_msgs()}) is None)
lp.transforms.STRIP_PRIOR_EDIT_ACKS = True
check("strip_consumed_edit_acks: no consumed region (single assistant) -> None",
      lp.transforms._strip_consumed_edit_acks({"messages": [
          {"role": "user", "content": "only turn"},
          {"role": "assistant", "content": [{"type": "text", "text": "hi"}]}]}) is None)

# /_context VISIBILITY: the L2 edit-ack collapse must surface its reclaim in the
# composition panel (`strip_prior_edit_acks`) so a consumer's UI can show L2 as
# distinct from L1 — the gap clodex hit (L2 looked identical to L1). Mirrors the
# failed-call panel; consumed-vs-live model -> would_strip gated only on L2/flag.
lp.transforms.STRIP_PRIOR_EDIT_ACKS = True
_pea = {"model": "claude-opus-4-8", "messages": [
    {"role": "user", "content": "edit"},
    {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "z" * 200, "signature": "s"},
        {"type": "tool_use", "id": "e1", "name": "Edit",
         "input": {"file_path": "/x.py", "old_string": "a", "new_string": "b"}}]},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "e1",
         "content": _UPD % "/x.py", "is_error": False}]},
    {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
    {"role": "user", "content": "next"}]}
_pea_panel = lp.status._strip_edit_acks_panel(_pea, 1.0, 100000)
check("/_context: strip_prior_edit_acks panel surfaces the L2 ack reclaim",
      _pea_panel is not None and _pea_panel["collapsed_acks"] == 1
      and _pea_panel["edit_ack_tokens"] > 0
      and _pea_panel["would_strip"] is True)
lp.transforms.STRIP_PRIOR_EDIT_ACKS = _sea_save

# --- STRIP_TASK_REMINDERS: skip the CLI's accreting task-tool nag blocks -------
# Gated on the L2 strip level (rides _strip_l2_enabled). The test objects carry
# no session_id, so _strip_level falls to the global default -> force it via
# STRIP_L2 / STRIP_PRIOR_THINKING here (save + restore all three flags).
_str_save = lp.transforms.STRIP_TASK_REMINDERS
_l2_save = lp.transforms.STRIP_L2
_l1_save = lp.transforms.STRIP_PRIOR_THINKING
lp.transforms.STRIP_TASK_REMINDERS = True
lp.transforms.STRIP_L2 = True          # global default level -> 2
lp.transforms.STRIP_PRIOR_THINKING = True
_NAG = ("The task tools haven't been used recently. If you're working on tasks "
        "that would benefit from tracking progress, consider using TaskCreate...")


def _nag_msgs():
    return [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": [{"type": "text", "text": "hi"}]},
        # shape 1: mid-conversation system message (opus-4.8/fable form)
        {"role": "system", "content": _NAG},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "ls"}}]},
        # shape 2: wrapped block riding a tool_result user message (classic form)
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "b1", "content": "ok"},
            {"type": "text", "text": f"<system-reminder>\n{_NAG}\n</system-reminder>"}]},
        # quotation inside a tool_result — must NEVER be touched
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "b2", "name": "Read", "input": {"file_path": "/m"}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "b2",
             "content": f"the file quotes: {_NAG}"}]},
    ]


_no = {"messages": _nag_msgs()}
_nr = lp.transforms._strip_task_reminders(_no)
check("strip_task_reminders: drops the system-message form whole (at L2)",
      _nr and _nr["system_msgs"] == 1
      and not any(m.get("role") == "system" for m in _no["messages"]))
check("strip_task_reminders: drops the wrapped user block, keeps its tool_result",
      _nr["user_blocks"] == 1
      and [b["type"] for b in _no["messages"][3]["content"]] == ["tool_result"])
check("strip_task_reminders: a tool_result QUOTING the needle is untouched",
      _no["messages"][-1]["content"][0]["content"].startswith("the file quotes:"))
check("strip_task_reminders: idempotent re-run -> None",
      lp.transforms._strip_task_reminders(_no) is None)
# a sole-block nag must not empty its message (invalid wire) — left in place
_sole = {"messages": [
    {"role": "user", "content": [
        {"type": "text", "text": f"<system-reminder>\n{_NAG}\n</system-reminder>"}]}]}
check("strip_task_reminders: sole-block nag stays (never empties a message)",
      lp.transforms._strip_task_reminders(_sole) is None
      and len(_sole["messages"][0]["content"]) == 1)
# L1 (thinking only, no L2) leaves the nags — the strip rides the L2 gate.
lp.transforms.STRIP_L2 = False
check("strip_task_reminders: L1 (below L2) leaves the nags in place",
      lp.transforms._strip_task_reminders({"messages": _nag_msgs()}) is None)
# L0 (no stripping at all) likewise.
lp.transforms.STRIP_PRIOR_THINKING = False
check("strip_task_reminders: L0 leaves the nags in place",
      lp.transforms._strip_task_reminders({"messages": _nag_msgs()}) is None)
# Kill-switch: at L2 but STRIP_TASK_REMINDERS off -> nudge preserved, other L2
# folds unaffected (they don't route through this function).
lp.transforms.STRIP_L2 = True
lp.transforms.STRIP_PRIOR_THINKING = True
lp.transforms.STRIP_TASK_REMINDERS = False
check("strip_task_reminders: kill-switch off at L2 preserves the nudge",
      lp.transforms._strip_task_reminders({"messages": _nag_msgs()}) is None)
lp.transforms.STRIP_TASK_REMINDERS = _str_save
lp.transforms.STRIP_L2 = _l2_save
lp.transforms.STRIP_PRIOR_THINKING = _l1_save

# --- STRIP_FILEMOD_DIFFS: excise the out-of-band file-modified diff payloads ---
# Keeps the "Note: <path> was modified ..." NOTIFICATION, excises the numbered
# diff (median ~2k tok). Two dialects; L2-gated; size-gated; never touches
# tool_result. Save + restore the level flags (test objects carry no session_id).
_fmd_save = lp.transforms.STRIP_FILEMOD_DIFFS
_fmd_min_save = lp.transforms.STRIP_FILEMOD_MIN_CHARS
_fmd_l2_save = lp.transforms.STRIP_L2
_fmd_l1_save = lp.transforms.STRIP_PRIOR_THINKING
lp.transforms.STRIP_FILEMOD_DIFFS = True
lp.transforms.STRIP_FILEMOD_MIN_CHARS = 300
lp.transforms.STRIP_L2 = True
lp.transforms.STRIP_PRIOR_THINKING = True
_FM_PREAMBLE = ("Note: /proj/docs/messaging.md was modified, either by the user "
                "or by a linter. This change was intentional, so make sure to "
                "take it into account as you proceed (ie. don't revert it unless "
                "the user asks you to). Don't tell the user this, since they are "
                "already aware. Here are the relevant changes (shown with line "
                "numbers):\n")
_FM_DIFF = "".join(f"{i}\tline {i} of the diff payload here\n" for i in range(1, 40))
_FM_SR = f"<system-reminder>\n{_FM_PREAMBLE}{_FM_DIFF}</system-reminder>"
# bundled role:system: note SANDWICHED between agent roster and skills roster
_FM_SYS = ("The following agent types are no longer available:\n- x\n\n"
           f"{_FM_PREAMBLE}{_FM_DIFF}\n"
           "The following skills are available for use with the Skill tool:\n\n"
           "- warm-cache: keep the cache warm")


def _fm_msgs():
    return [
        {"role": "user", "content": "hello"},
        # dialect 2: bundled system string (note sandwiched before skills roster)
        {"role": "system", "content": _FM_SYS},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "r1", "name": "Read", "input": {"file_path": "/m"}}]},
        # dialect 1: standalone <system-reminder> block riding a tool_result msg
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "r1", "content": "ok"},
            {"type": "text", "text": _FM_SR}]},
        # a tool_result QUOTING the note must NEVER be touched
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "r2", "name": "Read", "input": {"file_path": "/n"}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "r2",
             "content": f"the file quotes: {_FM_PREAMBLE}{_FM_DIFF}"}]},
    ]


_fm = {"messages": _fm_msgs()}
_fr = lp.transforms._strip_filemod_diffs(_fm)
_sys_after = _fm["messages"][1]["content"]
_sr_after = _fm["messages"][3]["content"][1]["text"]
check("strip_filemod_diffs: excises both dialects (notes=2)",
      _fr and _fr["notes"] == 2 and _fr["chars"] > 0)
check("strip_filemod_diffs: keeps the notification, drops the diff (dialect 2)",
      "was modified, either by the user" in _sys_after
      and "1\tline 1 of the diff" not in _sys_after
      and "39\tline 39" not in _sys_after)
check("strip_filemod_diffs: preserves ambient sections around the note (roster+skills)",
      "The following agent types are no longer available" in _sys_after
      and "The following skills are available" in _sys_after)
check("strip_filemod_diffs: dialect-1 keeps wrapper + notification, drops diff",
      _sr_after.startswith("<system-reminder>")
      and _sr_after.rstrip().endswith("</system-reminder>")
      and "was modified, either by the user" in _sr_after
      and "1\tline 1 of the diff" not in _sr_after)
check("strip_filemod_diffs: a tool_result QUOTING the note is untouched",
      _fm["messages"][-1]["content"][0]["content"].startswith("the file quotes:")
      and "39\tline 39" in _fm["messages"][-1]["content"][0]["content"])
check("strip_filemod_diffs: idempotent re-run -> None",
      lp.transforms._strip_filemod_diffs(_fm) is None)
# size gate: a tiny (< min) diff is left in place
_tiny = {"messages": [{"role": "system",
         "content": f"{_FM_PREAMBLE}1\ta\n2\tb\n"}]}
check("strip_filemod_diffs: sub-threshold diff left in place",
      lp.transforms._strip_filemod_diffs(_tiny) is None)
# L1 (below L2) and the kill-switch both leave the diff intact
lp.transforms.STRIP_L2 = False
check("strip_filemod_diffs: L1 (below L2) leaves the diff in place",
      lp.transforms._strip_filemod_diffs({"messages": _fm_msgs()}) is None)
lp.transforms.STRIP_L2 = True
lp.transforms.STRIP_FILEMOD_DIFFS = False
check("strip_filemod_diffs: kill-switch off at L2 preserves the diff",
      lp.transforms._strip_filemod_diffs({"messages": _fm_msgs()}) is None)
lp.transforms.STRIP_FILEMOD_DIFFS = _fmd_save
lp.transforms.STRIP_FILEMOD_MIN_CHARS = _fmd_min_save
lp.transforms.STRIP_L2 = _fmd_l2_save
lp.transforms.STRIP_PRIOR_THINKING = _fmd_l1_save

# --- currentDate strip: never bust the cache at a midnight rollover ----------
# The volatile `# currentDate` / "Today's date is …" line lives inside the cached
# claudeMd bundle; a midnight change busts the whole message prefix on resume. It
# must be stripped out of the prefix, and — critically — the matcher must NOT
# mis-fire on CLAUDE.md PROSE that mentions `# currentDate` in backticks (which
# sits at an EARLIER position and, being a markdown table row with no blank-line
# terminator, would otherwise sweep a huge chunk into the tail while the real
# date section survives and busts the bundle — the live 2026-07-06 bug).
_sd_save = lp.transforms.STRIP_CURRENT_DATE


def _date_obj():
    # claudeMd bundle carries BOTH the backtick prose `# currentDate` (a decoy at
    # an earlier offset) AND the genuine section near the end, plus # userEmail.
    bundle = ("<system-reminder>\n# claudeMd\n"
              "| flag | on | Peel `# Environment`/`# currentDate` to a tail |\n"
              "more docs with no blank lines for a long stretch " + "x" * 500 + "\n"
              "# userEmail\nThe user's email address is a@b.c.\n"
              "# currentDate\nToday's date is 2026-07-06.\n\n"
              "      IMPORTANT: this may not be relevant.\n</system-reminder>")
    return {"system": [
                {"type": "text", "text": "You are Claude Code.",
                 "cache_control": {"type": "ephemeral", "ttl": "1h"}},
                {"type": "text", "text": "\n# Environment\ncwd /x\n"
                 "# Scratchpad Directory\nUUID /y\n",
                 "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": bundle}]},
                {"role": "user", "content": [{"type": "text", "text": "go"}]}]}


lp.transforms.STRIP_CURRENT_DATE = True
_do = _date_obj()
_dlog = lp.transforms._relocate_env_to_tail(_do)
_db0 = _do["messages"][0]["content"][0]["text"]
check("currentDate strip: genuine 'Today's date is' removed from the bundle",
      "Today's date is" not in _db0 and _dlog.get("stripped_date") is True)
check("currentDate strip: backtick prose `# currentDate` decoy left untouched",
      "`# currentDate`" in _db0)
check("currentDate strip: bundle intro (# claudeMd) + # userEmail preserved",
      "# claudeMd" in _db0 and "# userEmail" in _db0)
check("currentDate strip: no giant sweep — tail is just env+scratchpad, date-free",
      _dlog["tail_chars"] < 500
      and "Today's date is" not in _do["messages"][0]["content"][1]["text"])
check("currentDate strip: bundle keeps its own 1h cache_control marker",
      _do["messages"][0]["content"][0].get("cache_control") == {"type": "ephemeral", "ttl": "1h"})
# idempotent: a second pass finds nothing volatile left
check("currentDate strip: idempotent re-run -> None",
      lp.transforms._relocate_env_to_tail(_do) is None)
# strip-only (no # Environment/# Scratchpad in system): still strips + still marks
_do2 = _date_obj()
_do2["system"] = [_do2["system"][0]]                 # drop the env-bearing block
_dlog2 = lp.transforms._relocate_env_to_tail(_do2)
check("currentDate strip: strip-only bundle still stripped + cache-marked, no tail",
      _dlog2.get("stripped_date") is True
      and "Today's date is" not in _do2["messages"][0]["content"][0]["text"]
      and len(_do2["messages"][0]["content"]) == 1
      and _do2["messages"][0]["content"][0].get("cache_control") is not None)
# legacy relocate path (STRIP_CURRENT_DATE=0): date leaves the bundle for the tail
lp.transforms.STRIP_CURRENT_DATE = False
_do3 = _date_obj()
_dlog3 = lp.transforms._relocate_env_to_tail(_do3)
check("currentDate strip=0: legacy relocate moves the date to the tail, not the bundle",
      _dlog3.get("stripped_date") is False
      and "Today's date is" not in _do3["messages"][0]["content"][0]["text"]
      and "Today's date is" in _do3["messages"][0]["content"][1]["text"])
lp.transforms.STRIP_CURRENT_DATE = _sd_save

# --- bust locator (report.bust_series): cache-divergence forensics -----------
# Synthesize a main-line session on disk and assert the engine classifies each
# transition from the RECEIPT (warm append vs rewrite) and localizes the change:
# a model-flavor system swap and a msg[0] date rollover are STATIC-PREFIX busts
# (the fixable class); a warm tail-append is not a bust even though bytes grew.
_bust_dir = os.path.join(os.environ["LOG_DIR"], "sess-bust-1")
os.makedirs(_bust_dir, exist_ok=True)


def _bust_body(sys2, date, n_msgs, tail="go"):
    # a claudeMd bundle carrying the volatile date + a swappable system[2] block +
    # a growing user/assistant history. system[1] is the marked preamble.
    bundle = ("<system-reminder>\n# claudeMd\n" + "C" * 400
              + "\n# userEmail\nme@x.co\n# currentDate\nToday's date is " + date
              + ".\n</system-reminder>")
    msgs = [{"role": "user", "content": [{"type": "text", "text": bundle}]}]
    for k in range(n_msgs):
        msgs.append({"role": "assistant", "content": [{"type": "text", "text": f"reply {k} " + "z" * 300}]})
        msgs.append({"role": "user", "content": [{"type": "text", "text": f"ask {k} " + "q" * 60}]})
    msgs.append({"role": "user", "content": [{"type": "text", "text": tail}]})
    return {"model": "claude-opus-4-8",
            "system": [{"type": "text", "text": "You are Claude Code.",
                        "cache_control": {"type": "ephemeral", "ttl": "1h"}},
                       {"type": "text", "text": sys2}],
            "tools": [{"name": "Bash", "description": "b" * 200}],
            "messages": msgs}


def _bust_turn(seq, ts, body, tokens):
    base = os.path.join(_bust_dir, f"{seq:03d}-clodex-parent-opus-4-8")
    json.dump({"summary": {"role": "parent", "n_tools": 1, "model": "claude-opus-4-8"},
               "ts": ts, "body": body}, open(base + ".request.json", "w"))
    json.dump({"status_code": 200, "billing": {"model": "claude-opus-4-8",
               "tokens": tokens, "est_usd": 0.0}, "meta": {"text": "ok"}},
              open(base + ".response.json", "w"))


_SYS_A = "\nYou are an interactive agent.\n# Communicating with the user\nSpeak nicely." + " " * 20
_SYS_B = "\nYou are an interactive agent.\nWrite code that reads like the surrounding." + " " * 20
_B0 = 1_700_100_000.0
# turn1: cold establish (everything written). turn2: warm append (big read, tiny
# tail write). turn3: system[2] swap -> static-prefix bust (read collapses below
# system). turn4: warm append again. turn5: msg[0] date rollover -> static-prefix
# bust (tools+system read warm, msg[0]-> rewrites).
_bust_turn(1, _B0, _bust_body(_SYS_A, "2026-07-05", 2),
           {"input_tokens": 20, "output_tokens": 40,
            "cache_read_input_tokens": 0, "cache_write_1h_tokens": 4000})
_bust_turn(2, _B0 + 60, _bust_body(_SYS_A, "2026-07-05", 3),
           {"input_tokens": 5, "output_tokens": 40,
            "cache_read_input_tokens": 4000, "cache_write_1h_tokens": 300})
_bust_turn(3, _B0 + 120, _bust_body(_SYS_B, "2026-07-05", 4),
           {"input_tokens": 5, "output_tokens": 40,
            "cache_read_input_tokens": 30, "cache_write_1h_tokens": 5000})
_bust_turn(4, _B0 + 180, _bust_body(_SYS_B, "2026-07-05", 5),
           {"input_tokens": 5, "output_tokens": 40,
            "cache_read_input_tokens": 6000, "cache_write_1h_tokens": 300})
_bust_turn(5, _B0 + 240, _bust_body(_SYS_B, "2026-07-06", 6),
           {"input_tokens": 5, "output_tokens": 40,
            "cache_read_input_tokens": 800, "cache_write_1h_tokens": 7000})

_bs = lp.report.bust_series("sess-bust-1")
_tr = {t["from_seq"]: t for t in _bs["transitions"]}
check("bust_series: 4 transitions over 5 main-line turns",
      _bs["count"] == 4 and len(_bs["transitions"]) == 4)
check("bust_series: warm tail-append (turn1->2) is NOT a bust",
      _tr[1]["bust"] is False and _tr[1]["severity"] == "append")
check("bust_series: system[2] swap (turn2->3) is a static-prefix bust, locus=system",
      _tr[2]["bust"] and _tr[2]["static_prefix_bust"]
      and (_tr[2]["locus"] or {}).get("segment") == "system")
check("bust_series: system swap surfaces the old->new snippet diff",
      "Communicating with the user" in ((_tr[2]["locus"] or {}).get("old") or "")
      and "Write code that reads" in ((_tr[2]["locus"] or {}).get("new") or ""))
check("bust_series: system swap read collapsed below system (survived tools/none)",
      (_tr[2]["survived_prefix"] or {}).get("boundary") in ("none", "tools"))
check("bust_series: warm append after the swap (turn3->4) is NOT a bust",
      _tr[3]["bust"] is False)
check("bust_series: date rollover (turn4->5) is a static-prefix bust at messages[0]",
      _tr[4]["bust"] and _tr[4]["static_prefix_bust"]
      and (_tr[4]["locus"] or {}).get("segment") == "messages"
      and (_tr[4]["locus"] or {}).get("index") == 0)
check("bust_series: date rollover diff shows 2026-07-05 -> 2026-07-06",
      "2026-07-05" in ((_tr[4]["locus"] or {}).get("old") or "")
      and "2026-07-06" in ((_tr[4]["locus"] or {}).get("new") or ""))
check("bust_series: exactly the two preamble changes are static-prefix busts",
      _bs["n_static_prefix_busts"] == 2
      and {t["from_seq"] for t in _bs["static_prefix_busts"]} == {2, 4})
check("bust_series: worst bust is the largest write (the date rollover, w=7000)",
      _bs["worst"]["from_seq"] == 4 and _bs["worst"]["write_tokens"] == 7000)
check("bust_series: empty/unknown session -> zero transitions, no crash",
      lp.report.bust_series("sess-does-not-exist")["count"] == 0)

# --- session turn navigator (_load_request_by_index) -------------------------
_nv0 = lp.views._load_request_by_index("sess-bust-1", 0)
_nvL = lp.views._load_request_by_index("sess-bust-1", -1)     # -1 = latest
_nvC = lp.views._load_request_by_index("sess-bust-1", 999)    # clamps to last
check("nav: index 0 loads turn 1 with next but no prev",
      _nv0[3]["i"] == 0 and _nv0[3]["prev"] is None and _nv0[3]["next"] == 1
      and _nv0[3]["n"] == 5 and _nv0[0]["from_disk"] is True)
check("nav: -1 resolves to the latest turn (i=4), no next",
      _nvL[3]["i"] == 4 and _nvL[3]["next"] is None and _nvL[3]["prev"] == 3)
check("nav: out-of-range index clamps to the last turn",
      _nvC[3]["i"] == 4)
check("nav: unknown session -> empty nav, no entry",
      lp.views._load_request_by_index("nope", 0) == (None, None, None,
            {"i": None, "n": 0, "prev": None, "next": None, "seq": None,
             "ts": None, "stem": None}))
# `stem` (added v0.6.51) is what clamps _call_ordinals to the turn being
# rendered, so a navigator view never numbers an old turn against calls that
# had not happened yet. Asserted on the LOADED case too: the empty-nav check
# above is exact-equality, so it pins the key's presence but never its value.
check("nav: a loaded turn carries the stem its ordinals clamp to",
      _nv0[3]["stem"] and _nvL[3]["stem"] and _nv0[3]["stem"] != _nvL[3]["stem"])

# --- LIVE bust classifier (_record_warmth -> session_bust -> bust_summary) -----
# The per-request twin of report.bust_series: classify each turn's cache event
# from the RECEIPT + prior head hashes (no body retention). Covers all five
# classes, the write-frac append gate, and the main-line-only head guard.
_bc_pure = lp.warmth._classify_bust


# prior head tuple is (tools, sys_marked, sysfull, msg0, msg_count); cur_* mirror
# it. The helper defaults every current hash to the unchanged sentinel + a
# non-contracting message count (cur_msgs=200 vs prior 100), so each case names
# only the ONE thing it perturbs. A 4-tuple prior is padded with prior msg_count
# 100 for back-compat with the hash-only cases.
# `prior_read` defaults to a big warm prefix so that any case passing a SMALL
# `read` expresses what a bust actually is — the matched prefix shrank. (The gate
# used to be the write fraction, which needed no baseline at all; the cases below
# kept their original read/created numbers, and every one of them that means to
# be a bust already reads far below this baseline.)
def _cls(read, created, inp, *, prior, t="T", s="S", sf="SF", m="M",
         cur_msgs=200, lapsed=False, prior_read=100_000, prior_write=0):
    if prior is not None and len(prior) == 4:
        prior = (*prior, 100)                # pad prior msg_count for hash-only cases
    return _bc_pure(read, created, inp, prior=prior, prior_read=prior_read,
                    prior_write=prior_write, cur_tools=t, cur_sys=s,
                    cur_sysfull=sf, cur_msg0=m, cur_msgs=cur_msgs, lapsed=lapsed)


_ALL = ("T", "S", "SF", "M")     # a prior head byte-identical to the current one
check("classify: warm append (big read, tiny write) is not a bust",
      _cls(100000, 500, 5, prior=_ALL) is None)
check("classify: first turn (no prior head) is not a bust",
      _cls(0, 9000, 20, prior=None) is None)
check("classify: tools change -> tools (total bust, first in cache order)",
      _cls(0, 8000, 20, prior=("T0", "S", "SF", "M")) == "tools")
check("classify: marked system change (tools same) -> system",
      _cls(30, 8000, 20, prior=("T", "S0", "SF", "M")) == "system")
check("classify: past-marker system change (only sysfull differs) -> system",
      # the clodex sanity-check case: a system[] block sitting PAST the last cache
      # marker changed — marked `sys` hash is identical, only the full-system hash
      # moved. Must file as `system`, NOT a false `conversation`.
      _cls(30, 8000, 20, prior=("T", "S", "SF0", "M")) == "system")
check("classify: messages[0] change (tools+sys same) -> preamble",
      _cls(2000, 8000, 20, prior=("T", "S", "SF", "M0")) == "preamble")
check("classify: static prefix identical + grew + not lapsed -> conversation (flap)",
      _cls(3000, 8000, 20, prior=_ALL, cur_msgs=102) == "conversation")
check("classify: static prefix identical + lapsed -> lapse (time-caused)",
      _cls(0, 8000, 20, prior=_ALL, cur_msgs=102, lapsed=True) == "lapse")
check("classify: sharp message-count contraction -> compact (benign, not a flap)",
      # prior 100 msgs -> 3 (<=0.5*100): a /compact collapse, NOT a settled-turn edit
      _cls(2000, 8000, 20, prior=_ALL, cur_msgs=3) == "compact")
check("classify: compact wins over a coincident lapse (contraction is definite)",
      _cls(2000, 8000, 20, prior=_ALL, cur_msgs=3, lapsed=True) == "compact")
check("classify: a modest count drop (not past the ratio) stays conversation",
      _cls(3000, 8000, 20, prior=_ALL, cur_msgs=98) == "conversation")   # 98 > 0.5*100
check("classify: content-divergence wins over lapse when both present",
      _cls(0, 8000, 20, prior=("T0", "S", "SF", "M"), lapsed=True) == "tools")
# The gate is prefix LOSS, not the write fraction — so a turn whose write is a
# large share of its window is still an append while the prefix holds, and these
# two cases pin exactly that (the old suite asserted the same verdict via a
# 1400/10500=0.133 write fraction, which is no longer what decides it).
check("classify: an intact prefix is an append no matter how big the write",
      _cls(100_000, 60_000, 100, prior=("T", "S", "SF", "M0"),
           prior_read=100_000) is None)
check("classify: a GROWING prefix is an append too",
      _cls(140_000, 60_000, 100, prior=("T", "S", "SF", "M0"),
           prior_read=100_000) is None)
check("classify: sub-block jitter around an unchanged boundary is not a bust",
      _cls(99_500, 1_400, 100, prior=("T", "S", "SF", "M0"),
           prior_read=100_000) is None)
check("classify: on a cold prior turn the prior WRITE is the baseline",
      # prior turn matched nothing and wrote 90k; this turn matched 1k -> the
      # prefix it established is gone. Read-only baselining is blind here.
      _cls(1_000, 9_000, 100, prior=("T", "S", "SF", "M0"),
           prior_read=0, prior_write=90_000) == "preamble")
check("classify: ...but the deferred tail on that baseline is tolerated",
      _cls(88_000, 2_000, 100, prior=("T", "S", "SF", "M0"),
           prior_read=0, prior_write=90_000) is None)


def _bc_body(sys2, date, nmsgs, sid="sess-bc"):
    bundle = ("<system-reminder>\n# claudeMd\n" + "C" * 400
              + "\n# userEmail\nme@x.co\n# currentDate\nToday's date is " + date
              + ".\n</system-reminder>")
    m = [{"role": "user", "content": [{"type": "text", "text": bundle}]}]
    for k in range(nmsgs):
        m.append({"role": "assistant", "content": [{"type": "text", "text": f"r{k} " + "z" * 300}]})
        m.append({"role": "user", "content": [{"type": "text", "text": f"a{k} " + "q" * 60}]})
    m.append({"role": "user", "content": [{"type": "text", "text": "go"}]})
    # realistic TWO-marker system layout (preamble + a trailing marked block), so
    # the cumulative `system` segment hash covers a middle system-prompt swap.
    return {"model": "claude-opus-4-8",
            "system": [{"type": "text", "text": "You are Claude Code.",
                        "cache_control": {"type": "ephemeral", "ttl": "1h"}},
                       {"type": "text", "text": sys2},
                       {"type": "text", "text": "[wirescope] tail.",
                        "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
            "tools": [{"name": "Bash", "description": "b" * 200}],
            "messages": m,
            "metadata": {"user_id": json.dumps({"session_id": sid})}}


def _bc_rec(body, read, created, inp=10, is_main=True):
    return lp._record_warmth(body, {"cache_read_input_tokens": read,
                                    "cache_creation_input_tokens": created,
                                    "input_tokens": inp}, is_main=is_main)


_BSA = "\nYou are an interactive agent.\n# Communicating\nSpeak." + " " * 20
_BSB = "\nYou are an interactive agent.\nWrite code." + " " * 20
_r1 = _bc_rec(_bc_body(_BSA, "2026-07-05", 2), 0, 4000)          # first: no bust
_r2 = _bc_rec(_bc_body(_BSA, "2026-07-05", 3), 4000, 300)        # warm append
_r3 = _bc_rec(_bc_body(_BSB, "2026-07-05", 4), 30, 5000)         # system swap
_r4 = _bc_rec(_bc_body(_BSB, "2026-07-05", 5), 6000, 300)        # warm append
_r5 = _bc_rec(_bc_body(_BSB, "2026-07-06", 6), 2000, 7000)       # date rollover
check("live classifier: turn sequence -> [None, None, system, None, preamble]",
      [_r1["bust_class"], _r2["bust_class"], _r3["bust_class"],
       _r4["bust_class"], _r5["bust_class"]] == [None, None, "system", None, "preamble"])
_bcs = lp.warmth.bust_summary("sess-bc")
check("live classifier: session_bust rollup counts system + preamble (2 total)",
      _bcs["total"] == 2 and _bcs["by_class"]["system"] == 1
      and _bcs["by_class"]["preamble"] == 1 and _bcs["actionable"] == 2)
check("live classifier: last_bust is the date rollover (preamble, 7000 written)",
      _bcs["last_bust"]["class"] == "preamble"
      and _bcs["last_bust"]["write_tokens"] == 7000
      and _bcs["last_bust"]["fault"] == "content")
# main-line gate: a subagent turn (is_main=False) sharing the sid must NOT count
# nor clobber the head (which would manufacture a false bust on the next main turn)
_pre_sub = lp.warmth.bust_summary("sess-bc")["total"]
_bc_rec(_bc_body(_BSA, "2026-07-06", 12, sid="sess-bc"), 0, 9000, is_main=False)
check("live classifier: a subagent turn does not count as a bust (main-line gate)",
      lp.warmth.bust_summary("sess-bc")["total"] == _pre_sub)
_r6 = _bc_rec(_bc_body(_BSB, "2026-07-06", 7), 6000, 300)        # main turn resumes clean
check("live classifier: the next main turn after a subagent is unaffected (append)",
      _r6["bust_class"] is None)
check("bust_summary: unknown / never-busted session -> None",
      lp.warmth.bust_summary("sess-bc-ghost") is None)

# past-marker system change, live path (the clodex sanity-check, end to end): a
# body whose LAST cache marker is on system[1], with an UNMARKED trailing block
# (our `[wirescope]` injection) at system[2]. Changing only that trailing block
# leaves the marked `tools`/`system` segment hashes identical, but the full-system
# hash moves -> must classify `system` (content), never a false `conversation`.
def _bc_body_tail(tail_text, nmsgs, sid="sess-bc-tail"):
    b = _bc_body(_BSA, "2026-07-05", nmsgs, sid=sid)
    # replace the 3-block system with: marked preamble, marked prompt, UNMARKED tail
    b["system"] = [
        {"type": "text", "text": "You are Claude Code.",
         "cache_control": {"type": "ephemeral", "ttl": "1h"}},
        {"type": "text", "text": _BSA,
         "cache_control": {"type": "ephemeral", "ttl": "1h"}},
        {"type": "text", "text": tail_text}]        # past the last marker
    return b


_rt1 = _bc_rec(_bc_body_tail("[wirescope] omit=useremail", 2), 0, 4000)      # establish
_rt2 = _bc_rec(_bc_body_tail("[wirescope] omit=useremail", 3), 4000, 300)    # append
_rt3 = _bc_rec(_bc_body_tail("[wirescope] omit=useremail claudemd", 4), 30, 6000)  # tail changed
check("live classifier: a past-marker system-block change classifies as `system`",
      _rt1["bust_class"] is None and _rt2["bust_class"] is None
      and _rt3["bust_class"] == "system"
      and lp.warmth.bust_summary("sess-bc-tail")["by_class"]["conversation"] == 0)

# live compact path (clodex's cry-wolf concern): a big history that CONTRACTS to a
# summary must classify `compact` (benign, fault=environment, excluded from
# `actionable`), NOT a loud `conversation` self-flap. Same static prefix throughout.
_cc1 = _bc_rec(_bc_body(_BSA, "2026-07-05", 40, sid="sess-bc-cmp"), 0, 8000)     # establish 82 msgs
_cc2 = _bc_rec(_bc_body(_BSA, "2026-07-05", 41, sid="sess-bc-cmp"), 8000, 300)   # grow -> append
_cc3 = _bc_rec(_bc_body(_BSA, "2026-07-05", 1, sid="sess-bc-cmp"), 3000, 4000)   # collapse -> compact
check("live classifier: a history contraction classifies as `compact`, not conversation",
      _cc1["bust_class"] is None and _cc2["bust_class"] is None
      and _cc3["bust_class"] == "compact")
_ccs = lp.warmth.bust_summary("sess-bc-cmp")
check("live classifier: compact is counted but NOT actionable (fault=environment)",
      _ccs["by_class"]["compact"] == 1 and _ccs["by_class"]["conversation"] == 0
      and _ccs["total"] == 1 and _ccs["actionable"] == 0
      and _ccs["last_bust"]["class"] == "compact"
      and _ccs["last_bust"]["fault"] == "environment")

# --- per-line cost decomposition (by_line: main vs each subagent instance) -------
# _accumulate(line=) bumps a per-line sub-bucket inside the session totals, so
# /_status // /_admin can answer "where did this research run's money go" per
# subagent without a disk scan. Whole-session totals stay the top-level numbers.
_bl_bill_main = lp._billing("messages", model_resolved="claude-fable-5",
                            usage_final={"input_tokens": 100_000, "output_tokens": 0,
                                         "cache_read_input_tokens": 0,
                                         "cache_creation_input_tokens": 0})
_bl_bill_sub = lp._billing("messages", model_resolved="claude-fable-5",
                           usage_final={"input_tokens": 200_000, "output_tokens": 0,
                                        "cache_read_input_tokens": 0,
                                        "cache_creation_input_tokens": 0})
lp.billing._accumulate(_bl_bill_main, "sess-byline-1", line="main")
lp.billing._accumulate(_bl_bill_sub, "sess-byline-1", line="a1sub")
lp.billing._accumulate(_bl_bill_sub, "sess-byline-1", line="a1sub")
_blt = lp._SESSION_TOTALS["sess-byline-1"]
check("by_line: session totals stay the whole tree (main + subs)",
      _blt["requests"] == 3
      and abs(_blt["est_usd"] - (1.0 + 2.0 + 2.0)) < 1e-6)
check("by_line: each line buckets its own share",
      abs(_blt["by_line"]["main"]["est_usd"] - 1.0) < 1e-6
      and _blt["by_line"]["main"]["requests"] == 1
      and abs(_blt["by_line"]["a1sub"]["est_usd"] - 4.0) < 1e-6
      and _blt["by_line"]["a1sub"]["requests"] == 2)
lp.billing._accumulate(_bl_bill_main, "sess-byline-1")   # line=None (codex path)
check("by_line: line=None adds no bucket (total still counts it)",
      set(_blt["by_line"]) == {"main", "a1sub"} and _blt["requests"] == 4)

# /_status surfacing: sub_agents[].est_usd (keyed by the same instance key) +
# cost.main_est_usd (the main line's own share, so sub rows visibly sum up)
lp._upsert_session_meta("sess-byline-1", cwd="/tmp/bl", model="claude-fable-5")
lp._note_subagent("sess-byline-1", "researcher", "claude-fable-5",
                  agent_id="a1sub", now=time.time())
_bls = lp._status_snapshot(session="sess-byline-1")["sessions"][0]
check("status: sub_agents rows carry the instance's own est_usd",
      abs(_bls["sub_agents"][0]["est_usd"] - 4.0) < 1e-6)
check("status: cost carries whole-tree total AND the main line's share",
      abs(_bls["cost"]["est_usd"] - 6.0) < 1e-6
      and abs(_bls["cost"]["main_est_usd"] - 1.0) < 1e-6)
_bl_html = lp._render_admin_html(lp._status_snapshot(session="sess-byline-1"))
check("admin: sub row renders its cost share; cost cell shows the main share",
      "$4.0000" in _bl_html and "main $1.0000" in _bl_html)

# an instance with no billed traffic yet reads est_usd=None, not 0/KeyError
lp._note_subagent("sess-byline-1", "fresh-sub", "claude-fable-5",
                  agent_id="a2new", now=time.time() + 1)
_bls2 = lp._status_snapshot(session="sess-byline-1")["sessions"][0]
check("status: a not-yet-billed subagent reads est_usd=None",
      next(sa for sa in _bls2["sub_agents"] if sa["key"] == "a2new")["est_usd"] is None)

# restart-amnesia: by_line rides the _session.json snapshot -> restore .update()
(pathlib.Path(os.environ["LOG_DIR"]) / "sess-byline-2").mkdir(exist_ok=True)
(pathlib.Path(os.environ["LOG_DIR"]) / "sess-byline-2" / "_session.json").write_text(
    json.dumps(json.loads(json.dumps(_blt))))
lp._restore_totals()
check("by_line survives restart via the existing _session.json restore path",
      abs(lp._SESSION_TOTALS["sess-byline-2"]["by_line"]["a1sub"]["est_usd"] - 4.0) < 1e-6)
del lp._SESSION_TOTALS["sess-byline-1"], lp._SESSION_TOTALS["sess-byline-2"]

# --- /_prune: capture-dir retention (two-tier: bodies vs receipts) ----------------
# The heavy files (request bodies + SSE) and the valuable ones (billing receipts)
# are different files: tier=receipts collapses an old session to receipts (its
# /_report pricing survives), tier=full removes it; warm/held/recent never touched.
check("prune: age parser (30d / 12h / raw seconds / garbage)",
      lp.prune._parse_age("30d") == 30 * 86400 and lp.prune._parse_age("12h") == 43200
      and lp.prune._parse_age("3600") == 3600.0 and lp.prune._parse_age("soon") is None)

_pr_root = pathlib.Path(os.environ["LOG_DIR"])
_pr_old_t = time.time() - 40 * 86400
def _mk_capture_dir(name, old):
    d = _pr_root / name
    d.mkdir(exist_ok=True)
    (d / "001-x-parent-m-000000.request.json").write_bytes(b"x" * 1000)
    (d / "001-x-parent-m-000000.response.sse").write_bytes(b"x" * 500)
    (d / "001-x-parent-m-000000.response.json").write_bytes(b"x" * 100)
    (d / "_session.json").write_bytes(b"{}")
    if old:
        for f in d.iterdir():
            os.utime(f, (_pr_old_t, _pr_old_t))
    return d
_pr_old = _mk_capture_dir("sess-prune-old", old=True)
_pr_new = _mk_capture_dir("sess-prune-new", old=False)
_pr_ns = _pr_root / "_no-session"
_pr_ns.mkdir(exist_ok=True)
(_pr_ns / "old-probe.request.json").write_bytes(b"x" * 300)
os.utime(_pr_ns / "old-probe.request.json", (_pr_old_t, _pr_old_t))
(_pr_ns / "new-probe.request.json").write_bytes(b"x" * 300)

_ps = lp.prune.prune_scan()
check("prune scan: sizes split bodies vs receipts; old session is reclaimable",
      _ps["ok"] and _ps["sessions"]["count"] >= 2
      and _ps["reclaimable"]["bodies"]["sessions"] == 1
      and _ps["reclaimable"]["bodies"]["bytes"] == 1500
      and _ps["reclaimable"]["no_session"]["files"] == 1)

# ---- the readout MEMO ------------------------------------------------------
# GET /_prune sizes every session dir, which is O(whole store) and measured
# 91.9s on the live 82.8 GB corpus — past the 20s at which the consumer's own
# control hides itself, i.e. invisible exactly where it is needed. The memo
# keys on (dir mtime, inode) + file count, which is sound ONLY while captures
# are write-once. These checks pin BOTH halves: that the cache is transparent,
# and that the write-once premise it rests on still holds.
check("prune memo: a memoized readout is byte-identical to a live walk",
      {k: v for k, v in lp.prune.prune_scan().items()
       if k not in ("basis", "dirs_memoized", "dirs_walked", "scan_s")}
      == {k: v for k, v in lp.prune.prune_scan(memo=False).items()
          if k not in ("basis", "dirs_memoized", "dirs_walked", "scan_s")})
check("prune memo: basis says which path served it (never guess from latency)",
      lp.prune.prune_scan()["basis"] == "memo"
      and lp.prune.prune_scan(memo=False)["basis"] == "walk"
      and lp.prune.prune_scan()["dirs_memoized"] > 0)

# The load-bearing one: a dir that CHANGED must not be served from the memo.
# Mutation-proven — reverting the mtime half of the key makes this fail.
_pm_before = lp.prune.prune_scan()["total_bytes"]
(_pr_new / "002-x-parent-m-000001.request.json").write_bytes(b"z" * 4321)
check("prune memo: adding a file to a memoized dir moves the readout",
      lp.prune.prune_scan()["total_bytes"] == _pm_before + 4321)
(_pr_new / "002-x-parent-m-000001.request.json").unlink()
check("prune memo: removing it again moves the readout back",
      lp.prune.prune_scan()["total_bytes"] == _pm_before)

# The premise the key RESTS on, pinned so a future in-place rewrite fails here
# rather than silently serving stale sizes. A directory's mtime moves on
# add/remove but NOT on an in-place modification, so if the writer ever starts
# reopening a capture (a redaction pass, a re-encode), the memo goes stale and
# nothing else would catch it. Verified empirically when this shipped: across
# all 4,651 live session dirs, ZERO had a file newer than their own dir mtime.
import inspect as _pm_inspect  # noqa: E402  (also imported later, for other blocks)
_pm_src = _pm_inspect.getsource(lp.writer._writer_loop)
check("prune memo premise: the writer never reopens a capture for writing",
      _pm_src.count('.open("a")') == 1          # the _canary change-log alone
      and "_canary" in _pm_inspect.getsource(lp.writer) + _pm_inspect.getsource(lp.canary)
      and ".open('a')" not in _pm_src and '"r+"' not in _pm_src
      and "'r+'" not in _pm_src)

# ---- the memo PERSISTS across a restart ------------------------------------
# The memo above fixed the steady state and left a hole: it was per-process, so
# a restart threw it away and the first caller paid the full cold walk (45.8s
# measured) against the consumer's 20s timeout — the control stayed broken
# exactly at restart, which is when someone is most likely to be clearing logs.
# Persisting it costs one stat per dir to re-validate (0.012s across 4,654),
# versus 45.8s to re-walk.
#
# These run in a SUBPROCESS on purpose. The claim is specifically "a DIFFERENT
# process serves this from the table", and nothing in-process can test that —
# the in-memory dict would answer and the check would pass with the persistence
# ripped out. (Mutation-proven: stubbing _load_persisted_stats to return
# immediately leaves every in-process check green and fails these.)
_pp_probe = (
    "import logproxy as lp, json, sys\n"
    "r = lp.prune.prune_scan()\n"
    "sys.stdout.write('@@' + json.dumps("
    "{'basis': r['basis'], 'walked': r['dirs_walked'],"
    " 'memo': r['dirs_memoized'], 'bytes': r['total_bytes']}) + '@@')\n")


def _pp_run():
    """prune_scan() in a fresh interpreter sharing this test's LOG_DIR/DB."""
    out = subprocess.run([sys.executable, "-c", _pp_probe],
                         capture_output=True, text=True, env=os.environ.copy(),
                         cwd=os.path.dirname(os.path.abspath(__file__)))
    if "@@" not in out.stdout:
        raise AssertionError(f"probe produced no result: {out.stderr[-500:]}")
    return json.loads(out.stdout.split("@@")[1])


lp.prune.prune_scan()                      # make sure the table is populated
_pp1 = _pp_run()
check("prune memo persists: a FRESH PROCESS serves the readout from the table",
      _pp1["basis"] == "memo" and _pp1["walked"] == 0 and _pp1["memo"] > 0)
check("prune memo persists: the restored readout equals this process's",
      _pp1["bytes"] == lp.prune.prune_scan()["total_bytes"])

# The load-bearing half, again across the process boundary: a persisted row is
# a claim about a dir that must still be CHECKED, never trusted. A restored memo
# that misses a change is far worse than no memo — it serves a confident wrong
# number with no slow path to reveal it.
(_pr_new / "003-x-parent-m-000002.request.json").write_bytes(b"q" * 777)
_pp2 = _pp_run()
check("prune memo persists: a dir changed while the process was down is re-walked",
      _pp2["walked"] == 1 and _pp2["bytes"] == _pp1["bytes"] + 777)
(_pr_new / "003-x-parent-m-000002.request.json").unlink()

# Only the proxy's OWN LOG_DIR is persisted: the table is owner-scoped but the
# memo keys on bare dir NAME, so a scan pointed elsewhere (a test fixture, an
# archived corpus) must not durably claim rows the real store would read back.
_pp_other = pathlib.Path(tempfile.mkdtemp(prefix="pruneother_"))
(_pp_other / "sess-alien-1").mkdir()
(_pp_other / "sess-alien-1" / "001-x-parent-m-000000.request.json").write_bytes(b"a" * 50)
lp.prune.prune_scan(str(_pp_other))
_pp_con = sqlite3.connect(os.environ["WARMTH_DB"])
check("prune memo persists: a scan of another root writes no rows",
      _pp_con.execute("SELECT COUNT(*) FROM prune_dir_stats "
                      "WHERE name LIKE 'sess-alien%'").fetchone()[0] == 0)
_pp_con.close()

_pd = lp.prune.prune(30 * 86400, tier="receipts", scope="sessions", dry_run=True)
check("prune dry-run: reports the reclaim, deletes nothing",
      _pd["dry_run"] and _pd["sessions_pruned"] == 1 and _pd["bytes_reclaimed"] == 1500
      and (_pr_old / "001-x-parent-m-000000.request.json").exists())

_pr_held = _mk_capture_dir("sess-prune-held", old=True)
lp._arm_hold("sess-prune-held", "arm", 2.0)
_pw = lp.prune.prune(30 * 86400, tier="receipts", scope="sessions", dry_run=False)
check("prune tier=receipts: bodies deleted, receipts kept; held+recent skipped",
      _pw["sessions_pruned"] == 1 and _pw["skipped"]["held"] == 1
      and not (_pr_old / "001-x-parent-m-000000.request.json").exists()
      and not (_pr_old / "001-x-parent-m-000000.response.sse").exists()
      and (_pr_old / "001-x-parent-m-000000.response.json").exists()
      and (_pr_old / "_session.json").exists()
      and (_pr_new / "001-x-parent-m-000000.request.json").exists()
      and (_pr_held / "001-x-parent-m-000000.request.json").exists())
check("prune: receipts-only dir is a no-op on a second receipts pass",
      lp.prune.prune(30 * 86400, tier="receipts", scope="sessions",
                     dry_run=False)["sessions_pruned"] == 0)

lp.prune.prune_scan()                      # ensure _pr_old has a persisted row
_pf_row_before = sqlite3.connect(os.environ["WARMTH_DB"]).execute(
    "SELECT COUNT(*) FROM prune_dir_stats WHERE name=?",
    (_pr_old.name,)).fetchone()[0]
_pf = lp.prune.prune(30 * 86400, tier="full", scope="all", dry_run=False,
                     protect=False)   # protect=False = the CLI path: held dir goes too
check("prune tier=full + protect=False (CLI): old dirs + old no-session files go",
      not _pr_old.exists() and not _pr_held.exists() and _pr_new.exists()
      and not (_pr_ns / "old-probe.request.json").exists()
      and (_pr_ns / "new-probe.request.json").exists())
# _pf_row_before pins this check against VACUITY: "no row now" is also true when
# no row was ever written, so a broken flush would satisfy the delete assertion
# for the wrong reason. Caught by mutation — disabling the flush left this green
# until the before-count was added.
check("prune tier=full: the deleted dir's persisted row goes with it",
      _pf_row_before == 1
      and sqlite3.connect(os.environ["WARMTH_DB"]).execute(
          "SELECT COUNT(*) FROM prune_dir_stats WHERE name=?",
          (_pr_old.name,)).fetchone()[0] == 0)
with lp._HOLD_LOCK:
    lp._HOLD_STATE.pop("sess-prune-held", None)   # don't leak into later checks
shutil_rm = __import__("shutil").rmtree
shutil_rm(_pr_new, ignore_errors=True)
(_pr_ns / "new-probe.request.json").unlink()

# ---- SIDE-CALL MODEL DOWNSHIFT (SIDECALL_MODEL) ----------------------------
# Default = claude-sonnet-5 (code default, no env needed). The two utility-call
# shapes rewrite; everything else — real turns, cheap sessions, cache-marked or
# thinking bodies — is untouched.

def _mk_webfetch(model="claude-fable-5"):
    return {"model": model, "max_tokens": 64000, "stream": True,
            "output_config": {"effort": "high"},
            "system": [{"type": "text", "text": "x-anthropic-billing-header: cc_version=x"},
                       {"type": "text", "text": "You are a Claude agent, built on Anthropic's Claude Agent SDK."}],
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "\nWeb page content:\n---\nstuff\n---\n\nWhat is this?"}]}]}

def _mk_websearch(model="claude-fable-5"):
    return {"model": model, "max_tokens": 64000, "stream": True,
            "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 8}],
            "tool_choice": {"type": "auto"},
            "system": [{"type": "text", "text": "x-anthropic-billing-header: cc_version=x"},
                       {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude, running within the Claude Agent SDK."},
                       {"type": "text", "text": "You are an assistant for performing a web search tool use"}],
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "Perform a web search for the query: foo"}]}]}

check("sidecall: default target is sonnet (on without env)",
      lp.transforms.SIDECALL_MODEL == "claude-sonnet-5-5")

_scf = _mk_webfetch()
_r = lp.transforms._sidecall_downshift(_scf)
check("sidecall: webfetch fable->sonnet, output_config dropped",
      _r and _r["kind"] == "webfetch" and _scf["model"] == "claude-sonnet-5-5"
      and "output_config" not in _scf and _r["dropped"] == ["output_config"])

_scs = _mk_websearch()
_r = lp.transforms._sidecall_downshift(_scs)
check("sidecall: websearch fable->sonnet",
      _r and _r["kind"] == "websearch" and _scs["model"] == "claude-sonnet-5-5")

check("sidecall: haiku session never upshifted",
      lp.transforms._sidecall_downshift(_mk_webfetch("claude-haiku-4-5-20251001")) is None)
check("sidecall: sonnet session untouched (already at family)",
      lp.transforms._sidecall_downshift(_mk_webfetch("claude-sonnet-5")) is None)
check("sidecall: sonnet-5.5 session untouched (== target)",
      lp.transforms._sidecall_downshift(_mk_webfetch("claude-sonnet-5-5")) is None)

_ncm = _mk_webfetch()
_ncm["messages"][0]["content"][0]["cache_control"] = {"type": "ephemeral"}
check("sidecall: any cache_control declines",
      lp.transforms._sidecall_downshift(_ncm) is None)
_nth = _mk_webfetch()
_nth["thinking"] = {"type": "adaptive"}
check("sidecall: thinking key declines",
      lp.transforms._sidecall_downshift(_nth) is None)
_n2m = _mk_webfetch()
_n2m["messages"].append({"role": "assistant", "content": "hi"})
check("sidecall: >1 message (real conversation) declines",
      lp.transforms._sidecall_downshift(_n2m) is None)
_nrt = _mk_webfetch()
_nrt["messages"][0]["content"][0]["text"] = "Please summarize this file"
check("sidecall: non-matching first text declines",
      lp.transforms._sidecall_downshift(_nrt) is None)

# ---- display_name from named-spawn agent-id (clodex ask 2026-07-07) --------
check("agent-id label: named spawn name extracted, blobs/absent -> None",
      lp.meta._agent_id_label("stock-diligence-FIG@session-2bcc26b4") == "stock-diligence-FIG"
      and lp.meta._agent_id_label("a1b2c3d4-e5f6-7890-abcd-ef1234567890@s") is None
      and lp.meta._agent_id_label(None) is None)
lp.meta._note_subagent("sess-dnlabel", "subagent", "m1",
                       agent_id="probe-x@session-ff")
check("named spawn populates display_name from agent-id (directive absent)",
      lp.meta._SUBAGENTS["sess-dnlabel"]["probe-x@session-ff"]["display_name"] == "probe-x")
lp.meta._note_subagent("sess-dnlabel", "subagent", "m1",
                       agent_id="probe-x@session-ff", display_name="Custom")
check("directive display_name still wins over the agent-id fallback",
      lp.meta._SUBAGENTS["sess-dnlabel"]["probe-x@session-ff"]["display_name"] == "Custom")
lp.meta._SUBAGENTS.pop("sess-dnlabel", None)

# ---- PIN_SETTLED_BREAKPOINT (settled-boundary cache anchor, 2026-07-07) ----
_CC = {"type": "ephemeral", "ttl": "1h"}


def _tool_result_msg():
    return {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "out"}]}


def _mk_pin_obj(n_hist_turns=2, sys_markers=2, msg0_marker=True, tail_marker=True):
    """A CLI-shaped request: system markers + msg0 marker + rolling tail marker,
    history turns, then a current turn with a trailing tool loop (so the settled
    boundary sits BELOW the tail)."""
    o = {"model": "claude-fable-5",
         "system": [{"type": "text", "text": "preamble"},
                    {"type": "text", "text": "prose",
                     "cache_control": dict(_CC)} if sys_markers >= 1 else
                    {"type": "text", "text": "prose"}],
         "messages": []}
    if sys_markers >= 2:
        o["system"].append({"type": "text", "text": "env", "cache_control": dict(_CC)})
    m0 = msg("user", "first prompt")
    if msg0_marker:
        m0["content"][0]["cache_control"] = dict(_CC)
    o["messages"].append(m0)
    for i in range(n_hist_turns):
        o["messages"].append(msg("assistant", f"answer {i}"))
        o["messages"].append(msg("user", f"prompt {i}"))
    # current turn: boundary user msg is the LAST real user turn, then tool loop
    o["messages"].append(msg("assistant", "working"))
    o["messages"].append(_tool_result_msg())
    o["messages"].append(msg("assistant", "more"))
    tail = _tool_result_msg()
    if tail_marker:
        tail["content"][-1]["cache_control"] = dict(_CC)
    o["messages"].append(tail)
    return o


check("settled boundary: shared detector finds last real user turn",
      lp.transforms._settled_boundary(_mk_pin_obj()["messages"]) == 4)
check("pin anchor: upto= finds the last SETTLED user turn (one boundary back)",
      lp.transforms._settled_boundary(_mk_pin_obj()["messages"], upto=4) == 2)
import inspect  # noqa: E402
_src = inspect.getsource(lp.transforms._strip_prior_thinking)
check("_strip_prior_thinking uses the SHARED boundary detector (no inline recompute)",
      "_settled_boundary(msgs)" in _src and "max((i for" not in _src)
# the consumed edit-ack + failed-call strips pivot on the LAST ASSISTANT message
# (consumed vs live), not the settled boundary -> they use the shared
# _last_assistant_idx helper (no inline max recompute).
for _fn in (lp.transforms._strip_consumed_tool_errors,
            lp.transforms._strip_consumed_edit_acks):
    _src_c = inspect.getsource(_fn)
    check(f"{_fn.__name__} uses the shared _last_assistant_idx (no inline recompute)",
          "_last_assistant_idx(msgs)" in _src_c and "max((i for" not in _src_c)
_src2 = inspect.getsource(lp.transforms._pin_settled_breakpoint)
check("pin uses the SHARED boundary detector",
      "_settled_boundary(msgs)" in _src2)
# fold is dormant (FOLD_EXPERIMENTAL) but must not drift off the shared
# detector while parked — it inlined the recompute once (audit 2026-07-19).
import proxylab.fold as _fold_mod  # noqa: E402
_src3 = inspect.getsource(_fold_mod.fold_read_edits)
check("fold uses the SHARED boundary detector (no inline recompute)",
      "_settled_boundary(msgs)" in _src3 and "max((i for" not in _src3)

# 4/4 budget (2 sys + msg0 + tail), mid-turn shape -> ADVANCED anchor (the
# CURRENT turn's boundary, 2026-07-20) + MIGRATE the msg0 marker onto it
_o = _mk_pin_obj()
_r = lp.transforms._pin_settled_breakpoint(_o)
check("pin at 4/4 budget migrates the msg0 marker to the (advanced) anchor",
      _r and _r["pinned"] and _r["mode"] == "migrated" and _r["donor_msg_idx"] == 0
      and _r["advanced"] is True
      and _r["anchor_idx"] == 4 and _r["boundary_idx"] == 4
      and _o["messages"][4]["content"][-1].get("cache_control") == _CC
      and _o["messages"][0]["content"][0].get("cache_control") is None)
check("pin migration keeps total marker count at 4",
      len(lp.transforms._cache_markers(_o)) == 4)
check("pin inherits the donor's ttl", _r["ttl"] == "1h")

# 3/4 budget (no msg0 marker) -> ADD a fresh marker at the advanced anchor
_o = _mk_pin_obj(msg0_marker=False)
_r = lp.transforms._pin_settled_breakpoint(_o)
check("pin at 3/4 budget adds a fresh marker (no donor popped)",
      _r and _r["pinned"] and _r["mode"] == "added" and _r["advanced"] is True
      and _r["donor_msg_idx"] is None
      and _o["messages"][4]["content"][-1].get("cache_control") == _CC)
check("pin add lands at 4 total markers",
      len(lp.transforms._cache_markers(_o)) == 4)

# TURN TRANSITION (the case the pin exists for): request ends at the fresh
# user prompt (tail = last real user turn, CLI rolling marker on it) -> the
# anchor is the PREVIOUS turn's user msg, and the pin must land there
_o = _mk_pin_obj()
_o["messages"] = _o["messages"][:5]        # ends at the new turn's user msg
_o["messages"][4]["content"][-1]["cache_control"] = dict(_CC)  # CLI tail marker
_r = lp.transforms._pin_settled_breakpoint(_o)
check("pin fires at a turn transition, anchoring the PREVIOUS turn's boundary",
      _r and _r["pinned"] and _r["anchor_idx"] == 2 and _r["boundary_idx"] == 4
      and _o["messages"][2]["content"][-1].get("cache_control"))

# anchor already marked (org-route second rolling marker sits on the
# boundary) -> decline: coverage is already there
_o = _mk_pin_obj()
_o["messages"][4]["content"][-1]["cache_control"] = dict(_CC)
_r = lp.transforms._pin_settled_breakpoint(_o)
check("pin declines already_marked when the anchor carries a marker",
      _r and not _r["pinned"] and _r["reason"] == "already_marked")

# anchor == msg0 (second turn's TRANSITION request: ends at the fresh user
# prompt, CLI tail marker on it): msg0's last block unmarked -> pin msg0
_o = _mk_pin_obj(n_hist_turns=1, msg0_marker=False)
_o["messages"] = _o["messages"][:3]        # m0, answer, fresh user prompt
_o["messages"][2]["content"][-1]["cache_control"] = dict(_CC)  # CLI tail marker
_r = lp.transforms._pin_settled_breakpoint(_o)
check("pin anchors msg0's last block on the second turn (anchor == 0)",
      _r and _r["pinned"] and _r["advanced"] is False
      and _r["anchor_idx"] == 0 and _r["boundary_idx"] == 2)

# single-turn: nothing settled
check("pin skips a single-turn request (boundary <= 0)",
      lp.transforms._pin_settled_breakpoint(
          {"messages": [msg("user", "hi")]}) is None)

# zero client markers: never originate caching
_o = _mk_pin_obj(sys_markers=0, msg0_marker=False, tail_marker=False)
_o["system"] = [{"type": "text", "text": "preamble"}]
_r = lp.transforms._pin_settled_breakpoint(_o)
check("pin declines when the client shipped no markers at all",
      _r and not _r["pinned"] and _r["reason"] == "no_client_markers")

# budget full, no message donor below boundary -> decline (never steal system)
_o = _mk_pin_obj(msg0_marker=False)
_o["system"].append({"type": "text", "text": "x", "cache_control": dict(_CC)})
_o["system"].append({"type": "text", "text": "y", "cache_control": dict(_CC)})
_r = lp.transforms._pin_settled_breakpoint(_o)
check("pin declines budget_full_no_donor rather than stealing a system marker",
      _r and not _r["pinned"] and _r["reason"] == "budget_full_no_donor"
      and sum(1 for r, _, _ in lp.transforms._cache_markers(_o) if r == "system") == 4)

# string-content anchor (THE common case: the CLI rewrites its block-form tail
# prompt to a bare string once it's history) -> convert to block form + pin
_o = _mk_pin_obj()
_o["messages"][4] = {"role": "user", "content": "plain string prompt"}
_r = lp.transforms._pin_settled_breakpoint(_o)
check("pin converts a string anchor to block form and pins it",
      _r and _r["pinned"] and _r["converted_string"]
      and _o["messages"][4]["content"] == [
          {"type": "text", "text": "plain string prompt",
           "cache_control": _CC}])

# decline paths never mutate: a string anchor + budget full + no donor must
# leave the string shape untouched
_o = _mk_pin_obj(msg0_marker=False)
_o["messages"][4] = {"role": "user", "content": "plain string prompt"}
_o["system"].append({"type": "text", "text": "x", "cache_control": dict(_CC)})
_o["system"].append({"type": "text", "text": "y", "cache_control": dict(_CC)})
_r = lp.transforms._pin_settled_breakpoint(_o)
check("pin decline leaves a string anchor unconverted (no mutation on decline)",
      _r and not _r["pinned"] and _r["reason"] == "budget_full_no_donor"
      and _o["messages"][4]["content"] == "plain string prompt")

# genuinely unmarkable: list content whose last block isn't a dict
_o = _mk_pin_obj()
_o["messages"][4]["content"] = [{"type": "text", "text": "x"}, 5]
_r = lp.transforms._pin_settled_breakpoint(_o)
check("pin declines a malformed anchor (last block not a dict)",
      _r and not _r["pinned"] and _r["reason"] == "unmarkable_content")

# idempotent: second run sees the pin as already_marked... (marker now at
# boundary's last block) — re-run must not add another or pop anything else
_o = _mk_pin_obj()
lp.transforms._pin_settled_breakpoint(_o)
_r2 = lp.transforms._pin_settled_breakpoint(_o)
check("pin is idempotent (second run declines already_marked, count stable)",
      _r2 and not _r2["pinned"] and _r2["reason"] == "already_marked"
      and len(lp.transforms._cache_markers(_o)) == 4)

# kill switch
lp.transforms.PIN_SETTLED_BREAKPOINT = False
check("pin is a no-op while the flag is off",
      lp.transforms._pin_settled_breakpoint(_mk_pin_obj()) is None)
lp.transforms.PIN_SETTLED_BREAKPOINT = True

# ---- POST-BAKE ACK STRIP (the scenario the retired rider latch guarded) -----
# The rider-latch machinery was removed 2026-08-11 (vestigial — the mid-turn
# strip + marker gate replaced it). The FAILURE it existed to prevent is still
# real, so its regression test stays: a post-bake request carries no prior
# thinking, so the thinking strip no-ops and busted_from is None. Under the old
# busted_from gate the riders skipped there and shipped raw acks against a
# stub-carrying warm prefix = conversation-class bust on every L2 restart. The
# consumed-vs-live strip (2026-07-20) must fire DETERMINISTICALLY in exactly
# that state, with no thinking bust and nothing latched, which is what makes the
# scenario bust-free by construction rather than by gate.

def _mk_rider_obj(sid, raw_ack=True):
    """L2 session shape: settled history containing an edit tool_use + its
    (raw or stubbed) success ack, then a current turn."""
    ack = ("The file /tmp/x.py has been updated successfully." if raw_ack
           else lp.transforms.EDIT_ACK_MARKER)
    return {"model": "claude-fable-5",
            "metadata": {"user_id": json.dumps({"session_id": sid})},
            "messages": [
                msg("user", "please edit the file"),
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "tu1", "name": "Edit",
                     "input": {"file_path": "/tmp/x.py", "old_string": "a" * 200,
                               "new_string": "b" * 200}}]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "tu1", "content": ack}]},
                {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
                msg("user", "now the current turn"),
            ]}

_SID_R = "sess-rider-1"
lp.transforms._STRIP_OVERRIDE[_SID_R] = 2          # L2 session
lp.transforms._STRIP_GUARD_LATCH[_SID_R] = True    # thinking latched-strip

_o = _mk_rider_obj(_SID_R)
_res = lp.transforms._strip_consumed_edit_acks(_o)
check("post-bake scenario: consumed ack strip fires without a thinking bust",
      _res and _res["collapsed_edit_acks"] == 1
      and _o["messages"][2]["content"][0]["content"] == lp.transforms.EDIT_ACK_MARKER)

# positive control: the assertion above can come back FALSE. An ALREADY-stubbed
# history must report nothing collapsed — otherwise the check would pass on any
# input and prove nothing about the strip.
# The control session MUST carry the same L2 override + guard latch as the
# subject: without them the strip declines on session level and the control
# passes for the wrong reason (verified by mutation — flipping raw_ack to True
# still passed until these two lines were added). The arms differ ONLY in
# whether the ack is already stubbed.
_SID_R2 = "sess-rider-2"
lp.transforms._STRIP_OVERRIDE[_SID_R2] = 2
lp.transforms._STRIP_GUARD_LATCH[_SID_R2] = True
_o2 = _mk_rider_obj(_SID_R2, raw_ack=False)
_res2 = lp.transforms._strip_consumed_edit_acks(_o2)
check("control: already-stubbed history collapses nothing (idempotent)",
      not (_res2 or {}).get("collapsed_edit_acks"))

lp.transforms._ws_forget(_SID_R)
lp.transforms._ws_forget(_SID_R2)

# --- path confinement: session-param traversal + /_compact roots ------------------
# endpoint session= params reach LOG_DIR globs; /_compact's path= is a write
# primitive. Both must fail closed on traversal shapes.
check("_session_dir passes a normal id through",
      lp.core._session_dir("abc-123") == lp.core.LOG_DIR / "abc-123")
check("_session_dir confines traversal shapes to the reserved bucket",
      all(lp.core._session_dir(s) == lp.core.LOG_DIR / "_invalid-session-id"
          for s in ("../../etc", "..", ".", "", None, "a/b", "a\\b", "/abs")))
_saved_roots = lp.server.COMPACT_PATH_ROOTS
lp.server.COMPACT_PATH_ROOTS = [os.path.realpath("/tmp/tx-root")]
_rp_in, _ok_in = lp.server._compact_path_allowed("/tmp/tx-root/proj/s.jsonl")
_rp_out, _ok_out = lp.server._compact_path_allowed("/tmp/tx-root/../etc/passwd")
_rp_pfx, _ok_pfx = lp.server._compact_path_allowed("/tmp/tx-rootEVIL/s.jsonl")
check("compact path inside the root is allowed", _ok_in)
check("compact path traversal out of the root is refused (realpath, not prefix)",
      not _ok_out and not _ok_pfx)
lp.server.COMPACT_PATH_ROOTS = _saved_roots

# --- control-plane auth gate (ENDPOINT_TOKEN, opt-in) -----------------------------
# unset = open (the lab default); set = Bearer or ?token= required, wrong/absent
# creds refused. Flip on core (the owning module) per the shim-rebinding rule.
_saved_tok = lp.core.ENDPOINT_TOKEN
lp.core.ENDPOINT_TOKEN = ""
check("endpoint gate open when no token configured",
      lp.server._endpoint_auth_ok("", None))
lp.core.ENDPOINT_TOKEN = "sekrit"
check("endpoint gate accepts Bearer header",
      lp.server._endpoint_auth_ok("Bearer sekrit", None))
check("endpoint gate accepts token query param",
      lp.server._endpoint_auth_ok("", "sekrit"))
check("endpoint gate refuses wrong/absent creds",
      not lp.server._endpoint_auth_ok("", None)
      and not lp.server._endpoint_auth_ok("Bearer wrong", None)
      and not lp.server._endpoint_auth_ok("sekrit", None)   # bare, not Bearer
      and not lp.server._endpoint_auth_ok("", "wrong"))
lp.core.ENDPOINT_TOKEN = _saved_tok

# --- ORDERING FIDELITY: compact-check hash == stamped hash on an L1 strip body --
# The month-latent bug (wire-diagnosed 2026-07-22 on clodex a68b0455): the
# compact-cache strip ran BEFORE the thinking strip, so `_compact_history_warmth`
# hashed the UNSTRIPPED body while `_record_warmth` stamped the FORWARDED
# (thinking-stripped) body. On an L1+ session the two hashes never matched -> the
# compact check read 'absent' -> stripped a WARM compact -> re-shipped the whole
# history at 1.0x. This pins the invariant that both hash the SAME (post-strip)
# bytes, by running the pipeline in the fixed order: thinking-strip THEN
# compact-check, exactly as server.py now sequences them. (Placed at the end so it
# doesn't perturb the session_head COUNT the restart check above asserts.)
def history_with_prior_thinking(sid):
    """A 5-message history whose FIRST assistant turn (index 1) carries a thinking
    block. By the time either the regular stamp turn (through a1) or the compact
    (full) is forwarded, that thinking sits in a COMPLETED prior turn -> both strip
    it -> both must hash the same post-strip bytes at the shared depth (4)."""
    return {"model": "claude-fable-5",
            "system": [{"type": "text", "text": "You are Claude Code, a CLI."}],
            "messages": [
                msg("user", "kick off the work " * 40),
                {"role": "assistant", "content": [
                    {"type": "thinking", "thinking": "let me reason " * 60,
                     "signature": "sig-abc"},
                    {"type": "text", "text": "done the work " * 40}]},
                msg("user", "next step please " * 40),
                msg("assistant", "did the next step " * 40),
                {"role": "user", "content": [
                    {"type": "text", "text": COMPACT_PROMPT,
                     "cache_control": {"type": "ephemeral"}}]},
            ],
            "metadata": {"user_id": json.dumps({"session_id": sid})}}

_SID = "sess-order-1"
# Opt this session into L1 stripping (deliberate override -> latch established).
lp.transforms._strip_thinking_set_override(_SID, 1)

# Regular turn (through a1): server strips the now-prior thinking on the FORWARDED
# body, then stamps that forwarded body. Reproduce that exact order.
turn_obj = history_with_prior_thinking(_SID)
turn_obj["messages"] = turn_obj["messages"][:4]      # [u0, a0(thinking), u1, a1]
_spt = lp.transforms._strip_prior_thinking(turn_obj, agent_id=None)
check("regular turn strips its now-prior thinking", bool(_spt and _spt.get("stripped")))
_stamp = lp._record_warmth(turn_obj, {"cache_creation_input_tokens": 4321})
check("L1 turn stamps its forwarded (stripped) prefix",
      _stamp is not None and lp.warmth_state(_stamp["hash"]) == "warm")

# Compact request over the SAME history: server strips prior thinking FIRST
# (mutating the body), THEN runs the compact-warmth check on that mutated body —
# the fixed order. The check must SEE the stamped prefix as warm and DECLINE.
comp = history_with_prior_thinking(_SID)
lp.transforms._strip_prior_thinking(comp, agent_id=None)   # runs BEFORE the compact strip now
_cst, _chash, _cd = lp._compact_history_warmth(comp)
check("compact-check hashes the SAME (post-strip) bytes the stamp used",
      _chash == _stamp["hash"])
check("L1 strip session: compact-check reads the stamped prefix as WARM",
      _cst == "warm")
check("retired strip returns None on the warm L1 compact",
      lp._strip_compact_cache(comp) is None)

# COUNTERFACTUAL: the OLD (buggy) order — compact-check on the UNSTRIPPED body —
# reads a DIFFERENT hash and would strip the warm compact. Pin that this is exactly
# what the reorder prevents (guards against a silent regression to the old order).
comp_unstripped = history_with_prior_thinking(_SID)
_ust, _uhash, _ud = lp._compact_history_warmth(comp_unstripped)   # no thinking-strip first
check("unstripped-body compact-check mismatches the stamp (the old bug)",
      _uhash != _stamp["hash"] and _ust == "absent")
lp.transforms._strip_thinking_set_override(_SID, None)     # clear the override/latch

# --- session-list filters + ordering (/_status + /_admin, 2026-09-18) ---------
# The defect: a burst of one-shot seats (40 `brief-*` in one 24h window) pushed
# every real session off page one AND out of the `limit` enrichment budget, and
# the warm/cold split meant a session that turned seconds ago could render below
# one idle an hour. The load-bearing property is WHERE the filter runs: before
# the cut, not at render time. A filter applied downstream of the cut still
# looks right on screen — the burst rows are gone — while freeing not one slot,
# so assert the recovered sessions, never just the absence of the hidden ones.
_t0 = time.time()
# The real seats are OLDER than the burst — that is the whole shape of the bug:
# recency alone hands every enriched slot to the one-shot seats, so the cut must
# be made to see past them by family, not by time.
for _i in range(3):
    lp._upsert_session_meta(f"sess-real-{_i}", agent=f"clodex-work-{_i:08x}",
                            model="claude-opus-5", now=_t0 - 600 + _i)
for _i in range(6):
    lp._upsert_session_meta(f"sess-flood-{_i}", agent=f"brief-x{_i}",
                            model="claude-haiku-4-5", now=_t0 - 60 + _i)
lp._upsert_session_meta("sess-done-1", agent="brief-done",
                        model="claude-haiku-4-5", now=_t0 - 30)
lp._end_session("sess-done-1", reason="other")

check("family collapse folds a per-seat hex suffix, a ticket number and a tail",
      lp.status._agent_family("brief-zbcn") == "brief-*"
      and lp.status._agent_family("clodex-wirescope-46e6794f") == "clodex-wirescope-*"
      and lp.status._agent_family("clodex-clodex.t978.hand-0862bcfa")
          == "clodex-clodex.t*.hand-*"
      and lp.status._agent_family(None) is None)

_snap_all = lp._status_snapshot()
_fams = {f["family"]: f["sessions"] for f in _snap_all["proxy"]["session_families"]}
check("families roll up the window, biggest-first, unrouted excluded",
      _fams.get("brief-*") == 7 and _fams.get("clodex-work-*") == 3
      and _snap_all["proxy"]["session_families"][0]["sessions"] >= 7)

# THE load-bearing check. Scope the universe to the two synthetic families so
# the rest of the suite's sessions can't win the slots, then cut at 6: the six
# newest are all `brief-*`, so the real (older) seats are outside the enriched
# set. Hiding the family must pull them IN — a filter applied at render time
# instead would produce the same-looking table while freeing nothing.
_both = ["brief-*", "clodex-work-*"]
_cut = lp._status_snapshot(limit=6, agent_globs=_both)
_cut_ids = {s["session_id"] for s in _cut["sessions"]}
_filt = lp._status_snapshot(limit=6, agent_globs=_both, hide_globs=["brief-*"])
_filt_ids = {s["session_id"] for s in _filt["sessions"]}
check("hide runs BEFORE the limit cut: filtering frees enrichment slots",
      len(_filt_ids - _cut_ids) > 0
      and any(i.startswith("sess-real-") for i in _filt_ids - _cut_ids))
check("hide excludes the family and reports the reduced total",
      not any((s.get("agent") or "").startswith("brief-")
              for s in _filt["sessions"])
      and _filt["proxy"]["sessions_total"] < _cut["proxy"]["sessions_total"])
check("family counts are computed pre-filter, so chips don't move under a click",
      {f["family"]: f["sessions"] for f in _filt["proxy"]["session_families"]}
      .get("brief-*") == 7)
check("agent= keeps only the named family; filters echo back",
      all((s.get("agent") or "").startswith("brief-")
          for s in lp._status_snapshot(agent_globs=["brief-*"])["sessions"])
      and lp._status_snapshot(agent_globs=["brief-*"])["proxy"]["filters"]["agent"]
          == ["brief-*"])
check("ended=0 drops sessions that reported SessionEnd",
      not any(s["session_id"] == "sess-done-1"
              for s in lp._status_snapshot(hide_ended=True)["sessions"])
      and any(s["session_id"] == "sess-done-1" for s in _snap_all["sessions"]))
check("an empty or whitespace glob is discarded, never matched as a wildcard",
      lp._status_snapshot(hide_globs=[])["proxy"]["sessions_total"]
      == _snap_all["proxy"]["sessions_total"])

# `by=recent` is the FINDING view: one table, strictly last_seen-desc. The
# default `state` view sorts every warm row above every cold one, so recency
# inverts across the split — that is intended there and must not leak here.
_rec = lp._render_admin_html(_snap_all, host="t:7800", by="recent")
_sta = lp._render_admin_html(_snap_all, host="t:7800", by="state")
# assert on the SECTIONS, not on a <table> count: a warm section with no rows
# renders as "none" rather than an empty table, so counting tables would pass
# for the wrong reason on a store where nothing happens to be warm.
check("by=recent renders one recency-ordered section, no warm/cold split",
      "most recent first" in _rec and "warm cache" not in _rec)
check("by=state keeps the warm/cold split",
      "warm cache" in _sta and "cold / expired" in _sta
      and "most recent first" not in _sta)
check("admin renders family chips whose label doubles as the glob",
      "brief-*" in _rec and "agent=brief-" in _rec and "hide=brief-" in _rec)
check("a filtered view offers a way back (clear + restorable chip)",
      "clear" in lp._render_admin_html(
          lp._status_snapshot(hide_globs=["brief-*"]), host="t", by="state"))
# titles/agent names are model- and caller-controlled: a glob reaches the page
_xss = lp._render_admin_html(
    lp._status_snapshot(hide_globs=['"><script>alert(1)</script>']),
    host="t", by="state")
check("a glob is escaped on its way into the chip markup",
      "<script>" not in _xss)

# --- /_context utilization: the scan must not read request BODIES (2026-09-19) ---
# Reported defect: clodex's context popover timed out on its own long-lived
# session. Cause was not the ordering of the work but its INPUT — _utilization and
# _skill_utilization each json.loads'd every *.request.json in the capture dir,
# and a request record holds that turn's whole `messages` array (measured 347 KB
# ×8,546 turns = 2.9 GB, 22.97s, against a consumer timeout of 20s: the view could
# not load at all on the sessions it most needed to describe).
#
# These checks pin the PROPERTY that makes it fast — never parsing a request body
# — rather than a stopwatch, which would be a machine-speed assertion that fails
# on a loaded CI box and passes on a fast one regardless of the algorithm. The
# body is made SYNTACTICALLY INVALID while every cheap read stays well-formed: a
# scan that parses bodies raises or silently drops the turn, so the equality
# assertions below cannot pass. This is the same shape as test_bust_scan's rule.
_cs_dir = os.path.join(os.environ["LOG_DIR"], "sess-capscan-1")
os.makedirs(_cs_dir, exist_ok=True)
for _i, (_role, _tools, _st) in enumerate(
        [("parent", 3, 200), ("parent", 3, 200), ("parent", 0, 200),
         ("parent", 3, 500), ("general-purpose", 2, 200)], start=1):
    _b = os.path.join(_cs_dir, f"{_i:03d}-t")
    # `summary` last (writer order) and reachable in a 4 KB tail; the body ahead
    # of it is deliberate garbage that json.loads CANNOT parse.
    with open(_b + ".request.json", "w") as _fh:
        _fh.write('{"ts": "2026-09-19T10:00:0%d", "body": {"messages": [ THIS '
                  'IS NOT JSON ,,, ]}, "summary": %s}'
                  % (_i, json.dumps({"role": _role, "n_tools": _tools,
                                     "agent_id": "acap" if _role != "parent" else None})))
    with open(_b + ".response.json", "w") as _fh:
        json.dump({"status_code": _st,
                   "meta": {"tool_uses": ["Read", "Read", "Bash"]}}, _fh)
    with open(_b + ".response.sse", "w") as _fh:
        _fh.write("")
_cs_tools, _cs_skills = lp._capture_scan("sess-capscan-1")
# .get(), not [] — a body-parsing regression drops these lines entirely, and the
# check must REPORT that as a failure rather than die on a KeyError mid-suite.
_cs_main = _cs_tools.get("main") or {"evaluable_turns": None, "by_tool": {}}
check("capture scan reads tool usage without parsing the request body",
      _cs_main["evaluable_turns"] == 2                   # 3rd no tools, 4th errored
      and dict(_cs_main["by_tool"]) == {"Read": 4, "Bash": 2})
check("capture scan keys the subagent line off the tail summary's agent_id",
      (_cs_tools.get("acap") or {}).get("evaluable_turns") == 1)
# The skills roster needle is a BYTE search over the request file, so it must see
# a roster that only exists inside the unparseable body — and must not claim one
# that isn't there.
_b = os.path.join(_cs_dir, "006-t")
with open(_b + ".request.json", "w") as _fh:
    _fh.write('{"ts": "2026-09-19T10:00:06", "body": {"messages": [ BROKEN '
              '"The following skills are available for use with the Skill tool:" '
              ',,, ]}, "summary": %s}'
              % json.dumps({"role": "parent", "n_tools": 3}))
with open(_b + ".response.json", "w") as _fh:
    json.dump({"status_code": 200, "meta": {"tool_uses": []}}, _fh)
with open(_b + ".response.sse", "w") as _fh:
    _fh.write("")
_cs2 = lp._capture_scan("sess-capscan-1")[1]
check("skills roster detected by byte needle inside an unparseable body",
      (_cs2.get("main") or {}).get("evaluable_turns") == 1)
# A needle straddling the streaming chunk seam must still be found — the reason
# _file_contains carries len(needle)-1 bytes across reads.
_seam = os.path.join(_cs_dir, "seam.bin")
with open(_seam, "wb") as _fh:
    _fh.write(b"x" * 50 + lp.status._SKILLS_NEEDLE + b"y" * 50)
check("a needle straddling the read seam is still found",
      lp.status._file_contains(_seam, lp.status._SKILLS_NEEDLE, chunk=60) is True
      and lp.status._file_contains(_seam, b"ABSENT-NEEDLE", chunk=60) is False)
check("_file_contains fails closed on a missing file",
      lp.status._file_contains(os.path.join(_cs_dir, "nope.bin"),
                               lp.status._SKILLS_NEEDLE) is False)
# A tail read that MISSES must degrade to a full parse, not drop the turn: the
# optimisation is allowed to cost speed on a format change, never correctness.
_b = os.path.join(_cs_dir, "007-t")
with open(_b + ".request.json", "w") as _fh:          # valid JSON, summary FIRST
    json.dump({"summary": {"role": "parent", "n_tools": 3},
               "body": {"messages": []}, "pad": "P" * 9000}, _fh)
with open(_b + ".response.json", "w") as _fh:
    json.dump({"status_code": 200, "meta": {"tool_uses": ["Glob"]}}, _fh)
with open(_b + ".response.sse", "w") as _fh:
    _fh.write("")
check("a summary out of tail reach falls back to a full parse, not a dropped turn",
      lp.core._tail_summary(_b + ".request.json") is None          # cheap read misses
      and dict((lp._capture_scan("sess-capscan-1")[0].get("main") or {})
               .get("by_tool") or {}) == {"Read": 4, "Bash": 2, "Glob": 1})

# The scan DECORATES a roster, so it must not run when there is no roster to
# decorate. This is the difference between a cold long session answering in
# microseconds and paying a full-dir scan to be told agents=[].
_scanned = []
_real_scan = lp.status._capture_scan
try:
    lp.status._capture_scan = (lambda s, since_ts=None:
                               (_scanned.append(s), ({}, {}))[1])
    _cold = lp._context_snapshot("sess-capscan-1", utilization=True)
    check("cold/ended session: no in-memory roster -> capture scan never runs",
          _cold["agents"] == [] and _cold["note"] and _scanned == []
          and "scan" not in _cold)
    lp._LAST_REQUEST["sess-capscan-1"] = {"obj": _skill_obj, "ts": 5000.0,
                                          "headers": {}, "needs_auth": False}
    lp._context_snapshot("sess-capscan-1", utilization=True)
    check("live session: the scan does run once a roster exists",
          _scanned == ["sess-capscan-1"])
    _scanned.clear()
    lp._context_snapshot("sess-capscan-1")
    check("without utilization= the scan never runs at all", _scanned == [])
finally:
    lp.status._capture_scan = _real_scan
    lp._LAST_REQUEST.pop("sess-capscan-1", None)

# --- utilization is WINDOWED, with lifetime alongside (clodex, 2026-09-19) ----
# The roster describes the CURRENT context window, so "never used" has to be
# measured over turns the model can still see — a tool exercised only before the
# last compact is deadweight NOW. Lifetime answers the other question (should
# this tool stay loaded at all) and rides under `utilization.lifetime`.
# Measured on clodex's own coordinator: lifetime says 7 of 9 tools earned their
# place, the current window says 2. Those are different claims about the roster.
_w_dir = os.path.join(os.environ["LOG_DIR"], "sess-window-1")
os.makedirs(_w_dir, exist_ok=True)


def _write_window_turn(stem, iso_ts, tools_used):
    _b = os.path.join(_w_dir, stem)
    with open(_b + ".request.json", "w") as _fh:
        _fh.write('{"ts": "%s", "body": {"messages": [ NOT JSON ,,, ]}, '
                  '"summary": %s}'
                  % (iso_ts, json.dumps({"role": "parent", "n_tools": 4})))
    with open(_b + ".response.json", "w") as _fh:
        json.dump({"status_code": 200, "meta": {"tool_uses": tools_used}}, _fh)
    with open(_b + ".response.sse", "w") as _fh:
        _fh.write("")


# Pre-compact: WebFetch paid off. Post-compact: only Read and Bash did.
_write_window_turn("001-w", "2026-09-19T09:00:00", ["WebFetch", "WebFetch"])
_write_window_turn("002-w", "2026-09-19T09:30:00", ["Read"])
import datetime as _dt  # noqa: E402
_BOUNDARY = _dt.datetime.fromisoformat("2026-09-19T10:00:00").timestamp()
_write_window_turn("003-w", "2026-09-19T10:15:00", ["Read", "Bash"])
_write_window_turn("004-w", "2026-09-19T10:45:00", ["Bash"])
_wl, _ = lp._capture_scan("sess-window-1")
_ww, _ = lp._capture_scan("sess-window-1", since_ts=_BOUNDARY)
check("lifetime scan counts every turn in the dir",
      _wl["main"]["evaluable_turns"] == 4
      and dict(_wl["main"]["by_tool"]) == {"WebFetch": 2, "Read": 2, "Bash": 2})
check("since_ts drops turns before the compact boundary",
      _ww["main"]["evaluable_turns"] == 2
      and dict(_ww["main"]["by_tool"]) == {"Read": 1, "Bash": 2})
# An untimeable turn must be KEPT: silently dropping it shrinks the denominator
# and inflates every used-rate, which reads as a cleaner roster than the wire supports.
_b = os.path.join(_w_dir, "005-w")
with open(_b + ".request.json", "w") as _fh:       # no `ts` key at all
    _fh.write('{"body": {"messages": [ NOT JSON ,,, ]}, "summary": %s}'
              % json.dumps({"role": "parent", "n_tools": 4}))
with open(_b + ".response.json", "w") as _fh:
    json.dump({"status_code": 200, "meta": {"tool_uses": ["Glob"]}}, _fh)
with open(_b + ".response.sse", "w") as _fh:
    _fh.write("")
check("a turn with no readable ts is kept, never silently dropped from the window",
      lp._capture_scan("sess-window-1", since_ts=_BOUNDARY)[0]["main"]
        ["evaluable_turns"] == 3)

_window_obj = {"model": "claude-opus-4-8",
               "tools": [{"name": "Read", "description": "r" * 100},
                         {"name": "Bash", "description": "b" * 80},
                         {"name": "WebFetch", "description": "w" * 60},
                         {"name": "Glob", "description": "g" * 40}],
               "messages": [{"role": "user", "content": "go"}]}
lp._LAST_REQUEST["sess-window-1"] = {"obj": _window_obj, "ts": 6000.0,
                                     "headers": {}, "needs_auth": False}
lp._SESSION_TOTALS["sess-window-1"]["_compact_base"] = {
    "turns": 0, "requests": 0, "est_usd": 0.0,
    "boundary_ts": _BOUNDARY, "compacted": True}
_wsnap = lp._context_snapshot("sess-window-1", utilization=True)
_wm = _wsnap["agents"][0]
check("/_context utilization is windowed on the compact boundary",
      _wm["utilization"]["evaluable_turns"] == 3
      and {p["name"]: p["used"] for p in _wm["tools"]["per_tool"]}.get("WebFetch") == 0)
check("lifetime rides alongside, distinct-count only (never a second per-tool used)",
      _wm["utilization"]["lifetime"]["evaluable_turns"] == 5
      and _wm["utilization"]["lifetime"]["used_distinct"] == 4      # +WebFetch, +Glob
      and _wm["utilization"]["used_distinct"] == 3
      and "used" not in _wm["utilization"]["lifetime"])
check("the live-scan smear is a FIELD consumers can render, not prose",
      _wsnap["scan"]["basis"] == "live-scan"
      and _wsnap["scan"]["compact_boundary_ts"] == _BOUNDARY
      and isinstance(_wsnap["scan"]["scan_s"], float))
# A session that never compacted must not report an empty window: the window IS
# the lifetime there, and both bases have to agree rather than one going blank.
lp._SESSION_TOTALS["sess-window-1"].pop("_compact_base", None)
_nc = lp._context_snapshot("sess-window-1", utilization=True)["agents"][0]
check("no compact yet -> window == lifetime, neither basis goes empty",
      _nc["utilization"]["evaluable_turns"]
      == _nc["utilization"]["lifetime"]["evaluable_turns"] == 5)

# ---- the LIFETIME memo -----------------------------------------------------
# The window pass is cheap by construction; the lifetime pass walks the whole
# dir, which only grows (measured 7.35s at 3.08 GB, +0.74s/day -> back inside a
# 20s consumer timeout in ~17 days). It folds incrementally instead, which is
# exact because captures are write-once.
lp.status._LIFETIME_MEMO.clear()
_lm_a = lp.status._lifetime_scan("sess-window-1")
_lm_b = lp.status._lifetime_scan("sess-window-1")
_lm_w = lp.status._lifetime_scan("sess-window-1", memo=False)
def _lm_norm(t, kind):
    return {k: (g["evaluable_turns"], dict(g[kind])) for k, g in t.items()}
check("lifetime memo: the fold is byte-equal to a full walk",
      _lm_norm(_lm_b[0], "by_tool") == _lm_norm(_lm_w[0], "by_tool")
      and _lm_norm(_lm_b[1], "by_skill") == _lm_norm(_lm_w[1], "by_skill"))
check("lifetime memo: basis names which path served it (clodex renders it)",
      _lm_a[2] == "walk" and _lm_b[2] == "memo"
      and _lm_w[2] == "walk")

# THE incremental check. It exists because a lexical high-water mark PASSED a
# naive "is it fast + equal" test and still silently stopped folding: capture
# seq numbers are not zero-padded, so "9998-…" sorts above "20322-…" and every
# later turn is missed forever, undercounting with no error. Appending a turn
# and re-comparing to a full walk is what caught it; assert that, not speed.
#
# The fixture must REPRODUCE that ordering: fold a high-lexical stem first, then
# append a numerically-later but lexically-EARLIER one. Without the 9998 turn
# below, every appended stem happens to sort last and a high-water mark passes
# this check — which is exactly what it did on the first draft. Mutation-proven:
# swapping the stem set back for a high-water mark fails this line.
_write_window_turn("9998-w", "2026-09-19T11:00:00", ["Bash"])
lp.status._LIFETIME_MEMO.clear()
lp.status._lifetime_scan("sess-window-1")        # fold, high-water := "9998-w"
_lm_new = os.path.join(_w_dir, "20322-x-parent-m-999999")
with open(_lm_new + ".request.json", "w") as _fh:
    json.dump({"ts": "2026-06-13T19:30:00", "body": {},
               "summary": {"role": "parent", "n_tools": 4}}, _fh)
with open(_lm_new + ".response.json", "w") as _fh:
    json.dump({"status_code": 200, "meta": {"tool_uses": ["Glob", "Glob"]}}, _fh)
with open(_lm_new + ".response.sse", "w") as _fh:
    _fh.write("")
_lm_c = lp.status._lifetime_scan("sess-window-1")
_lm_c2 = lp.status._lifetime_scan("sess-window-1", memo=False)
check("lifetime memo: a capture appended out of lexical order is still folded",
      _lm_norm(_lm_c[0], "by_tool") == _lm_norm(_lm_c2[0], "by_tool")
      and _lm_c[0]["main"]["by_tool"]["Glob"]
          == _lm_c2[0]["main"]["by_tool"]["Glob"])

# A receipts-prune deletes exactly what this scan reads, so a naive rescan would
# report a collapsed tally as if the turns never happened. The fold keeps the
# pre-prune truth and SAYS so, rather than quietly serving a smaller number.
os.unlink(_lm_new + ".request.json")
_lm_d = lp.status._lifetime_scan("sess-window-1")
_lm_d2 = lp.status._lifetime_scan("sess-window-1", memo=False)
check("lifetime memo: a pruned session keeps its tally and declares the basis",
      _lm_d[2] == "memo-pre-prune"
      and _lm_d[0]["main"]["evaluable_turns"]
          > _lm_d2[0]["main"]["evaluable_turns"])
check("lifetime memo: pre-prune basis is STICKY (a later call cannot forget)",
      lp.status._lifetime_scan("sess-window-1")[2] == "memo-pre-prune")
# The memo hands its tally to _apply_utilization, which SORTS and STAMPS in
# place. Without a defensive copy the first render would corrupt the cache for
# every later call — and, being a cache, it would stay corrupt. Mutate the
# returned object the way a caller does and check the memo is unmoved.
_lm_e = lp.status._lifetime_scan("sess-window-1")[0]
_lm_before = (_lm_e["main"]["evaluable_turns"], dict(_lm_e["main"]["by_tool"]))
_lm_e["main"]["evaluable_turns"] = -999
_lm_e["main"]["by_tool"]["Read"] = -999
check("lifetime memo: a caller mutating the result cannot corrupt the cache",
      (lambda t: (t["main"]["evaluable_turns"], dict(t["main"]["by_tool"])))(
          lp.status._lifetime_scan("sess-window-1")[0]) == _lm_before)
_lm_snap = lp._context_snapshot("sess-window-1", utilization=True)
check("lifetime basis reaches the wire as scan.lifetime_basis",
      _lm_snap["scan"]["lifetime_basis"] == "memo-pre-prune"
      and _lm_snap["scan"]["basis"] == "live-scan")   # window half unchanged
lp.status._LIFETIME_MEMO.clear()
lp._LAST_REQUEST.pop("sess-window-1", None)

print()
if FAILS:
    print(f"{len(FAILS)} FAILURES: {FAILS}")
    sys.exit(1)
print("ALL PASS")
