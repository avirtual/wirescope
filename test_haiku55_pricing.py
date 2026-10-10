import json
import os
import sys
import tempfile
from pathlib import Path

os.environ["LOG_DIR"] = tempfile.mkdtemp(prefix="haiku55_logs_")
os.environ["WARMTH_DB"] = os.path.join(tempfile.mkdtemp(prefix="haiku55_db_"), "w.sqlite")

from proxylab import billing  # noqa: E402
from proxylab import core as core_mod  # noqa: E402
from proxylab import report  # noqa: E402
from proxylab import status  # noqa: E402

FAILS = []

SHORT = {"in": 0.10, "out": 0.50, "w5": 0.125, "w1": 0.20, "cr": 0.01}
LONG = {"in": 0.50, "out": 2.50, "w5": 0.625, "w1": 1.00, "cr": 0.05}


def check(name, cond, got=None):
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else f"  got={got!r}"))
    if not cond:
        FAILS.append(name)


def close(a, b):
    return a is not None and abs(a - b) < 3e-6


def usage(inp=0, out=0, cr=0, w5=0, w1=0):
    return {"input_tokens": inp, "output_tokens": out, "cache_read_input_tokens": cr,
            "cache_creation_input_tokens": w5 + w1,
            "cache_creation": {"ephemeral_5m_input_tokens": w5, "ephemeral_1h_input_tokens": w1}}


def expect(rates, inp=0, out=0, cr=0, w5=0, w1=0):
    return (inp * rates["in"] + out * rates["out"] + cr * rates["cr"]
            + w5 * rates["w5"] + w1 * rates["w1"]) / 1e6


def est(model, u):
    return billing._billing("messages", model_resolved=model, usage_final=u)["est_usd"]


H = "claude-haiku-5-5"

u_short = dict(inp=50_000, out=2_000, cr=40_000, w5=9_999)
got = est(H, usage(**u_short))
check("99,999 prompt tokens prices at short rates", close(got, expect(SHORT, **u_short)), got)
check("haiku-5-5 is priced (not unpriced)",
      billing._billing("messages", model_resolved=H, usage_final=usage(**u_short))["unpriced"] is False)

u_long = dict(inp=50_000, out=2_000, cr=40_000, w5=10_001)
got = est(H, usage(**u_long))
check("100,001 prompt tokens prices at long rates on every category",
      close(got, expect(LONG, **u_long)), got)
no_out = est(H, usage(**{**u_long, "out": 0}))
check("long request bills OUTPUT at the long rate (2.50), not the short one",
      close(got - no_out, 2_000 * 2.50 / 1e6), got - no_out)

u_cached = dict(inp=2_000, out=500, cr=99_000)
got = est(H, usage(**u_cached))
check("mostly-cached request (2,000 in + 99,000 read = 101,000) crosses the tier",
      close(got, expect(LONG, **u_cached)), got)

u_1h = dict(inp=1_000, out=100, cr=50_000, w1=60_000)
got = est(H, usage(**u_1h))
no_w1 = est(H, usage(**{**u_1h, "w1": 0, "cr": 110_000}))
check("1h write tokens in a long request price at 1.00/MTok",
      close(got, expect(LONG, **u_1h)) and close(got - no_w1, 60_000 * (1.00 - 0.05) / 1e6), got)

u_flat = {"input_tokens": 1_000, "output_tokens": 100, "cache_read_input_tokens": 0,
          "cache_creation_input_tokens": 100_000}
got = est(H, u_flat)
check("flat cache_creation total (no TTL split) counts toward the prompt and crosses",
      close(got, expect(LONG, inp=1_000, out=100, w5=100_000)), got)

u_150 = dict(inp=10_000, out=1_000, cr=140_000)
got_o = est("claude-opus-5-5", usage(**u_150))
got_s = est("claude-sonnet-5-5", usage(**u_150))
check("opus-5-5 at 150k prices exactly as before (no tier leak)",
      close(got_o, (10_000 * 4.0 + 1_000 * 20.0 + 140_000 * 0.20) / 1e6), got_o)
check("sonnet-5-5 at 150k prices at its own short rates (no tier leak)",
      close(got_s, (10_000 * 2.0 + 1_000 * 10.0 + 140_000 * 0.10) / 1e6), got_s)

N_CR = 1_000_000
got_cr55 = est("claude-sonnet-5-5", usage(cr=N_CR))
check("claude-sonnet-5-5 cache reads bill at $0.10/MTok",
      close(got_cr55, N_CR * 0.10 / 1e6), got_cr55)
got_cr5 = est("claude-sonnet-5", usage(cr=N_CR))
check("claude-sonnet-5 cache reads still bill at $0.20/MTok (no prefix carry-over)",
      close(got_cr5, N_CR * 0.20 / 1e6), got_cr5)

DATED = "claude-haiku-5-5-20261007"
check("dated haiku-5-5 id prices at haiku-5-5 short rates",
      close(est(DATED, usage(**u_short)), expect(SHORT, **u_short)))
check("dated haiku-5-5 id applies the long tier",
      close(est(DATED, usage(**u_long)), expect(LONG, **u_long)))

check("haiku-4 is untouched by the tier at 150k",
      close(est("claude-haiku-4-5-20251001", usage(**u_150)),
            (10_000 * 1.0 + 1_000 * 5.0 + 140_000 * 0.10) / 1e6))

try:
    billing._price_for(H, None, None, None, 150_000)
    positional = True
except TypeError:
    positional = False
check("prompt_tokens is keyword-only (a positional slot fails loudly)", positional is False)

_THINK = "t" * 400_000
_BODY = {"model": H, "system": [{"type": "text", "text": "sys"}],
         "messages": [{"role": "user", "content": "hi"},
                      {"role": "assistant", "content": [{"type": "thinking", "thinking": _THINK,
                                                         "signature": "s"},
                                                        {"type": "text", "text": "ok"}]},
                      {"role": "user", "content": "next"}]}
for total, rates, label in ((150_000, LONG, "long"), (50_000, SHORT, "short")):
    panel = status._composition(_BODY, total)["strip_prior_thinking"]
    tok = panel["prior_thinking_tokens"]
    check(f"/_context thinking-reclaim panel at {total:,} window prices reads at the {label} rate",
          panel["est_read_reclaim_usd_per_turn"] == round(tok / 1e6 * rates["cr"], 4),
          panel["est_read_reclaim_usd_per_turn"])

SID = "sess-haiku55"
_dir = core_mod.LOG_DIR / SID
_dir.mkdir(parents=True)
_REQ_BODY = {"model": H, "system": [{"type": "text", "text": "You are Claude Code."}],
             "tools": [{"name": "Read", "description": "r" * 40}],
             "messages": [{"role": "user", "content": [{"type": "text", "text": "go"}]}]}
T0 = 1_700_000_000.0


def turn(seq, ts, u, woa):
    base = _dir / f"{seq:03d}-r"
    bill = billing._billing("messages", model_resolved=H, usage_final=usage(**u))
    (base.parent / (base.name + ".request.json")).write_text(json.dumps(
        {"summary": {"role": "parent", "n_tools": 1, "agent_id": None, "model": H},
         "ts": ts, "body": _REQ_BODY}))
    (base.parent / (base.name + ".response.json")).write_text(json.dumps(
        {"status_code": 200, "role": "parent", "model": H, "billing": bill,
         "meta": {"tool_uses": ["Read"], "text": "ok"}}))
    (base.parent / (base.name + ".warmth.json")).write_text(json.dumps(
        {"hash": f"h{seq}", "ttl": 3600, "ts": ts, "warm_on_arrival": woa,
         "cache_read_input_tokens": u.get("cr", 0),
         "segments": {"system": {"hash": "SEG", "ttl": 3600}}}))


t1 = dict(inp=1_000, out=100, w1=20_000)
t2 = dict(inp=500, out=200, cr=20_000, w1=90_000)
t3 = dict(inp=800, out=300, w1=110_000)
turn(1, T0, t1, False)
turn(2, T0 + 60, t2, True)
turn(3, T0 + 60 + 7_200, t3, False)
exp = [expect(SHORT, **t1), expect(LONG, **t2), expect(LONG, **t3)]

rep = report.session_report(SID, detail=True)
cd = rep["cost_decomposition"]
check("report disk path: cost_decomposition re-prices each receipt with the tier",
      close(cd["total_usd"], sum(exp)), cd["total_usd"])
check("report disk path: cost buckets still sum to totals.est_usd",
      close(sum(b["usd"] for b in cd["by_bucket"]), rep["totals"]["est_usd"]))
reqs = rep["series"]["requests"]
check("report disk path: /_timeline series prices each request at its own tier",
      len(reqs) == 3 and all(close(r["total_usd"], e) for r, e in zip(reqs, exp)),
      [r["total_usd"] for r in reqs])
miss = [f for f in rep["findings"] if f["category"] == "cache_misses"]
check("report cache_misses: read-equivalent priced at the missed request's long read rate",
      len(miss) == 1 and close(miss[0]["evidence"]["read_equiv_usd"], 110_000 * LONG["cr"] / 1e6),
      miss and miss[0]["evidence"])
lr, _m = report._line_rates(report._line_rate_index(list(report._iter_pairs(SID))), "main")
check("report line carriage rate is the per-request mean, not the first request's tier",
      close(lr["cache_read"], (SHORT["cr"] + 2 * LONG["cr"]) / 3), lr)

u_edge = dict(inp=50_000, out=2_000, cr=40_000, w5=10_000)
got = est(H, usage(**u_edge))
check("exactly 100,000 prompt tokens prices at short rates", close(got, expect(SHORT, **u_edge)), got)
check("_price_for at exactly 100,000 returns the short row",
      billing._price_for(H, prompt_tokens=100_000)["in"] == SHORT["in"])

_PAD = "p" * 200_000
_PANEL_BODY = {"model": H, "system": [{"type": "text", "text": "sys"}],
               "messages": [{"role": "user", "content": "hi"},
                            {"role": "assistant", "content": [
                                {"type": "tool_use", "id": "e1", "name": "Edit",
                                 "input": {"file_path": "/a.py", "old_string": "a", "new_string": "b"}},
                                {"type": "tool_use", "id": "b1", "name": "Bash",
                                 "input": {"command": _PAD}}]},
                            {"role": "user", "content": [
                                {"type": "tool_result", "tool_use_id": "e1",
                                 "content": "The file /a.py has been updated successfully. " + _PAD},
                                {"type": "tool_result", "tool_use_id": "b1", "is_error": True,
                                 "content": "failed " + _PAD}]},
                            {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
                            {"role": "user", "content": "next"}]}
for total, rates, label in ((150_000, LONG, "long"), (50_000, SHORT, "short")):
    comp = status._composition(_PANEL_BODY, total)
    for key in ("strip_prior_tool_errors", "strip_prior_edit_acks"):
        panel = comp.get(key) or {}
        tok = panel.get("read_reclaim_tokens_per_turn") or 0
        check(f"/_context {key} panel at {total:,} window prices reads at the {label} rate",
              tok > 0 and panel["est_read_reclaim_usd_per_turn"] == round(tok / 1e6 * rates["cr"], 4),
              panel.get("est_read_reclaim_usd_per_turn"))

import analyze_busts
import analyze_infoloads

LONG_TOK = {"input_tokens": 500, "cache_read_input_tokens": 0, "cache_write_1h_tokens": 110_000}
m_b, g_b, _ = analyze_busts.price_bust({"write_tokens": 110_000, "uncached_input": 0},
                                       {"billing": {"model": H, "tokens": LONG_TOK}}, billing)
check("analyze_busts.price_bust prices a >100k haiku-5-5 receipt at the long tier",
      close(g_b, round(110_000 * LONG["w1"] / 1e6, 4)) and close(m_b, round(110_000 * (LONG["w1"] - LONG["cr"]) / 1e6, 4)),
      (m_b, g_b))

_PING_ROOT = tempfile.mkdtemp(prefix="haiku55_pings_")
_pd = os.path.join(_PING_ROOT, "sess-ping")
os.makedirs(_pd)
with open(os.path.join(_pd, "001-sess-parent.request.json"), "w") as fh:
    json.dump({"ts": "2026-10-08T00:00:00", "body": {"model": H, "max_tokens": 1},
               "summary": {"role": "parent", "keepwarm": True, "n_tools": 1, "model": H}}, fh)
with open(os.path.join(_pd, "001-sess-parent.response.json"), "w") as fh:
    json.dump({"status_code": 200, "billing": {"model": H, "tokens": {
        "input_tokens": 10, "cache_read_input_tokens": 120_000}}}, fh)
prow = analyze_busts.scan_pings(_PING_ROOT, 0, None, report, billing)
check("analyze_busts.scan_pings prices a >100k haiku-5-5 ping read at the long tier",
      len(prow) == 1 and close(prow[0]["read_usd"], 120_000 * LONG["cr"] / 1e6), prow)

rt = analyze_infoloads.rates_for({"billing": {"model": H, "tokens": LONG_TOK, "est_usd": 0.1}}, billing)
check("analyze_infoloads.rates_for gives a >100k haiku-5-5 receipt its long rates",
      close(rt["r_read"] * 1e6, LONG["cr"]) and close(rt["r_write"] * 1e6, LONG["w1"])
      and close(rt["r_in"] * 1e6, LONG["in"]) and close(rt["r_out"] * 1e6, LONG["out"]), rt)

_LT = {"input_tokens": 1_000, "cache_read_input_tokens": 140_000}
_ST = {"input_tokens": 1_000, "cache_read_input_tokens": 20_000}
idx = report._line_rate_index([
    {"line": "main", "model": H, "tokens": _LT},
    {"line": "main", "model": H, "tokens": {}},
    {"line": "main", "model": H, "tokens": _LT},
    {"line": "sub-a", "model": H, "tokens": _ST},
    {"line": "sub-a", "model": H, "tokens": _LT},
])
check("line mean rate leaves out a pair with empty tokens (a 429 / swallowed / shortcircuit)",
      close(idx[("main", H)]["cache_read"], LONG["cr"]), idx.get(("main", H)))
check("one index call carries every line's own mean",
      close(idx[("sub-a", H)]["cache_read"], (SHORT["cr"] + LONG["cr"]) / 2), idx.get(("sub-a", H)))
_orig_idx, _idx_calls = report._line_rate_index, []
report._line_rate_index = lambda pairs: _idx_calls.append(1) or _orig_idx(pairs)
try:
    _rep_n = report.session_report(SID)
finally:
    report._line_rate_index = _orig_idx
check("one session report builds the line rate index once, not once per line or finding",
      len(_idx_calls) == 1 and _rep_n["findings"] is not None, _idx_calls)
check("_line_rates reads a line's mean and model off the index",
      report._line_rates(idx, "sub-a") == (idx[("sub-a", H)], H)
      and report._line_rates(idx, "nope") == (None, None))

from proxylab import meta
_orig_pt = billing._prompt_tokens
billing._prompt_tokens = lambda t: 4242
try:
    shared = meta._input_token_total({"input_tokens": 1})
finally:
    billing._prompt_tokens = _orig_pt
check("meta._input_token_total is billing._prompt_tokens (one definition)", shared == 4242, shared)
check("meta._input_token_total is still None with no usage", meta._input_token_total(None) is None)

import contextlib
import io
import re

import ab_analyze
import analyze_churn
import analyze_tools


def _corpus(name, files):
    root = tempfile.mkdtemp(prefix=f"haiku55_{name}_")
    d = os.path.join(root, "sess-1")
    os.makedirs(d)
    for fname, obj in files.items():
        with open(os.path.join(d, fname), "w") as fh:
            json.dump(obj, fh)
    return root


def _run_main(mod, argv):
    old, out = sys.argv, io.StringIO()
    sys.argv = [mod.__file__, *argv]
    try:
        with contextlib.redirect_stdout(out):
            mod.main()
    finally:
        sys.argv = old
    return out.getvalue()


_AB_LONG = {"input_tokens": 2_000, "output_tokens": 500, "cache_read_input_tokens": 99_000}
for toks, rates, label in ((_AB_LONG, LONG, "long"),
                           ({**_AB_LONG, "cache_read_input_tokens": 98_000}, SHORT, "short")):
    arm = ab_analyze._scan_arm([Path(_corpus("ab", {"001-r.response.json": {
        "status_code": 200, "role": "parent",
        "billing": {"billable": True, "endpoint": "messages", "model": H,
                    "tokens": toks, "est_usd": None}}})) / "sess-1"])
    want = expect(rates, inp=toks["input_tokens"], out=500, cr=toks["cache_read_input_tokens"])
    check(f"ab_analyze re-prices a haiku-5-5 receipt without est_usd at the {label} tier",
          arm["tot"]["unpriced"] == 0 and close(arm["tot"]["est_usd"], want), arm["tot"])

_DEAD_TOOL = {"name": "Dead", "description": "d" * 280_000,
              "input_schema": {"type": "object", "properties": {}}}
_DEAD_TOK = int(len(json.dumps(_DEAD_TOOL)) / analyze_tools.CHARS_PER_TOK)
_tool_files = {}
for i in range(3):
    _tool_files[f"00{i}-r.request.json"] = {"summary": {"role": "parent"},
                                            "body": {"model": H, "tools": [_DEAD_TOOL],
                                                     "messages": [{"role": "user", "content": "go"}]}}
    _tool_files[f"00{i}-r.response.json"] = {"status_code": 200, "meta": {"tool_uses": []},
                                             "billing": {"model": H, "tokens": {
                                                 "input_tokens": 1_000,
                                                 "cache_read_input_tokens": 120_000 if i else 20_000}}}
out = _run_main(analyze_tools, [_corpus("tools", _tool_files)])
m = re.search(r"of which deadweight ~\$([0-9.]+)", out)
want = round(_DEAD_TOK * (SHORT["cr"] + 2 * LONG["cr"]) / 1e6, 4)
check("analyze_tools prices each request's deadweight at that request's haiku-5-5 tier",
      m is not None and float(m.group(1)) == want and "UNPRICED" not in out, (m and m.group(1), want))

_READ_BODY = "r" * 400_000
_ACK = "The file /b.py has been updated successfully. " + "k" * 40_000
_churn_req = {"summary": {"role": "parent", "session_id": "sess-churn"},
              "body": {"model": H, "tools": [{"name": "Read"}],
                       "messages": [
                           {"role": "user", "content": "go"},
                           {"role": "assistant", "content": [
                               {"type": "tool_use", "id": "r1", "name": "Read",
                                "input": {"file_path": "/a.py"}},
                               {"type": "tool_use", "id": "e1", "name": "Edit",
                                "input": {"file_path": "/b.py", "old_string": "x", "new_string": "y"}}]},
                           {"role": "user", "content": [
                               {"type": "tool_result", "tool_use_id": "r1", "content": _READ_BODY},
                               {"type": "tool_result", "tool_use_id": "e1", "content": _ACK}]}]}}
for cr, rates, label in ((120_000, LONG, "long"), (20_000, SHORT, "short")):
    out = _run_main(analyze_churn, [_corpus("churn", {
        "001-r.request.json": _churn_req,
        "001-r.response.json": {"status_code": 200, "billing": {"model": H, "tokens": {
            "input_tokens": 1_000, "cache_read_input_tokens": cr}}}})])
    bet = re.search(r"BET ceiling \(abandoned\)\s*:\s*[0-9,]+ tok\s*= ~\$([0-9.]+) cached \.\. \$([0-9.]+)", out)
    tok = len(_READ_BODY) // analyze_churn.CHARS_PER_TOK
    check(f"analyze_churn prices a haiku-5-5 session's read churn at the {label} tier",
          bet is not None and float(bet.group(1)) == round(tok * rates["cr"] / 1e6, 4)
          and float(bet.group(2)) == round(tok * rates["in"] / 1e6, 4), bet and bet.groups())
    ack = re.search(r"cold re-carry\): ~\$([0-9.]+) cached \.\. \$([0-9.]+)", out)
    atok = len(_ACK) // analyze_churn.CHARS_PER_TOK
    check(f"analyze_churn prices a haiku-5-5 snapshot's ack carriage at the {label} tier",
          ack is not None and float(ack.group(1)) == round(atok * rates["cr"] / 1e6, 4)
          and float(ack.group(2)) == round(atok * rates["in"] / 1e6, 4), ack and ack.groups())

_snaps = {}
for i, (cr, model) in enumerate(((120_000, H), (20_000, H))):
    src = Path(_corpus(f"rates{i}", {"001-r.response.json": {"billing": {"model": model, "tokens": {
        "input_tokens": 1_000, "cache_read_input_tokens": cr}}}})) / "sess-1" / "001-r.request.json"
    _snaps[i] = (None, model, src)
_w = analyze_churn._snapshot_rates(_snaps)
_want_cr = (121_000 * LONG["cr"] + 21_000 * SHORT["cr"]) / 142_000
check("analyze_churn._snapshot_rates weights each snapshot's rate by its prompt tokens",
      abs(_w["cache_read"] - _want_cr) < 1e-12
      and abs(_w["in"] - (121_000 * LONG["in"] + 21_000 * SHORT["in"]) / 142_000) < 1e-12, _w)

import reviewer_levers

_rl = reviewer_levers.price(DATED)
check("reviewer_levers.price resolves a dated haiku-5-5 id to haiku-5-5 rates, not the opus-5 fallback",
      all(abs(a - b * 1e-6) < 1e-15 for a, b in zip(_rl, (SHORT["in"], SHORT["out"], SHORT["w5"], SHORT["cr"]))), _rl)
_rl_long = reviewer_levers.price(DATED, 121_000)
check("reviewer_levers.price applies the haiku-5-5 long tier over 100k prompt tokens",
      all(abs(a - b * 1e-6) < 1e-15 for a, b in zip(_rl_long, (LONG["in"], LONG["out"], LONG["w5"], LONG["cr"]))),
      _rl_long)
_rl_edge = reviewer_levers.price(DATED, 100_000)
check("reviewer_levers.price keeps short rates at exactly 100,000 prompt tokens",
      all(abs(a - b * 1e-6) < 1e-15 for a, b in zip(_rl_edge, (SHORT["in"], SHORT["out"], SHORT["w5"], SHORT["cr"]))),
      _rl_edge)
_rl_u = {"input_tokens": 2_000, "cache_read_input_tokens": 97_500,
         "cache_creation_input_tokens": 1_000, "output_tokens": 500}
_rl_round = reviewer_levers.Round(DATED, _rl_u, None, 0, True)
_rl_want = expect(LONG, inp=2_000, out=500, cr=97_500, w5=1_000)
check("reviewer_levers.Round.cost prices a 100.5k-prompt haiku-5-5 round at the long tier (1k writes cross it)",
      close(_rl_round.cost(), _rl_want), (_rl_round.cost(), _rl_want))
check("reviewer_levers.Round.bucket prices at the same tier as cost",
      close(sum(_rl_round.bucket().values()), _rl_want), _rl_round.bucket())
_rl_none = reviewer_levers.price("no-such-model")
_op = billing.PRICES["claude-opus-5"]
check("reviewer_levers.price still falls back to opus-5 for an unpriced model",
      _rl_none == (_op["in"] * 1e-6, _op["out"] * 1e-6, _op["cache_write_5m"] * 1e-6, _op["cache_read"] * 1e-6),
      _rl_none)

print(f"\n{len(FAILS)} failure(s)")
sys.exit(1 if FAILS else 0)
