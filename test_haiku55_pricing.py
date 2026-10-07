import json
import os
import sys
import tempfile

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
check("sonnet-5-5 at 150k prices exactly as before (no tier leak)",
      close(got_s, (10_000 * 2.0 + 1_000 * 10.0 + 140_000 * 0.20) / 1e6), got_s)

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
lr, _m = report._line_rates(list(report._iter_pairs(SID)), "main")
check("report line carriage rate is the per-request mean, not the first request's tier",
      close(lr["cache_read"], (SHORT["cr"] + 2 * LONG["cr"]) / 3), lr)

print(f"\n{len(FAILS)} failure(s)")
sys.exit(1 if FAILS else 0)
