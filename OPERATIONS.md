# OPERATIONS — how to run, deploy, and test proxy-lab

Pull this when you're about to touch the running proxy, cut a release, or run the
test/A-B tooling. It is **not** auto-read every turn (deliberately — port/pid/deploy
facts change often, and an auto-read doc busts msg0 on every edit). Durable
*conclusions* live in `CLAUDE.md`; the *current runtime truth* (which instance owns
:7800 right this moment, live pid/tag, in-flight experiment state) lives in
`HANDOFF.local.md`.

## Who owns :7800 (deployment model)

**:7800 is CLODEX-MANAGED-VENDORED** (the model since 2026-07-03).
clodex runs a vendored wirescope snapshot from `wb-wrap-ui/vendor/wirescope` in a
managed venv, detached, surviving GUI restarts.
`/_identity` → `"vX.Y.Z (vendored)"`; pidfile + logs under
`~/Library/Application Support/clodex/wirescope/` (captures in `.../logs/`, warmth
DB alongside).
To confirm which model is actually live, check the cwd of the :7800 LISTEN pid:
`vendor/wirescope` = managed (correct); `proxy-lab/releases/…` = a rogue hand-run
(wrong — see the 2026-07-15 incident in HANDOFF).

**Release → deploy flow under this model:**
Cutting a release here does NOT reach :7800.
clodex must re-run its own `vendor-wirescope.sh` against the new tag (pushed to
origin `avirtual/wirescope`), then a GUI restart self-applies the bump.
**That script lives in the CLODEX repo (`wb-wrap-ui`), not here — this repo cannot
run it and must not try.** Vendoring is clodex's action on clodex's timeline; a
GUI restart busts every warm prefix Bogdan has open, so it is his call to schedule,
not something a release here should imply.
So: tag + push the release, then **tell clodex** which tag to vendor, and name the
surface you touched so they can diff it rather than spot-check.
`run_release.sh` plays NO part in a prod deploy under this model — it starts a
hand-run instance, which is the thing you don't want on :7800. It still serves
dev/scratch ports.

**Legacy hand-run release model (pre-2026-07-03, still valid for dev/scratch):**
`./release.sh vX.Y.Z <commit>` (`main`, `HEAD` or a sha — REQUIRED, no default) cuts a release — clean tree + CHANGELOG entry + test suite gated, tags, builds
a `releases/<tag>` worktree, flips the `releases/current` symlink.
`./run_release.sh` starts an instance from `releases/current` (default `PORT=7800`,
`LOG_DIR`/`WARMTH_DB`/`OUT` pinned to the lab root; all three overridable, and off
:7800 an explicit `LOG_DIR` is REQUIRED so a scratch arm can't write into the
frozen `logs_main` corpus).
**Do not hand-run :7800 while clodex manages it** — you'll collide with the managed
instance and revert the model (that's exactly the Jul-2026 rogue-instance bug).

**Ownership guard (v0.6.50).** `run_release.sh` chains to `restart_proxy.sh`, whose
first act is `kill` on whatever LISTENS on `$PORT` — under the managed model that
pid is clodex's proxy, so the bare script was a foot-gun that took the live proxy
and every warm prefix with it. It now refuses unless the listener's cwd is inside
this lab: ours → proceed, no listener → proceed, anything else (including a cwd it
cannot read) → refuse, fail closed. `RUN_RELEASE_FORCE=1` overrides once you've
decided the kill is right; `RUN_RELEASE_CHECK_ONLY=1` runs only the guard.
The guard reads ownership from the LISTENER, not from config, so it stays correct
if the deployment model changes again.

## Launching proxies (dev / scratch ports)

Proxies launch via `./start_proxy.sh` / `./restart_proxy.sh` (nohup+disown → PPID 1).
A `run_in_background` Bash job dies with the CLI — never launch the proxy that way.
`start` refuses a bound port; `restart` kills + starts.
Script defaults add `WARMTH_BLOCK_COLD_PING=1 WARMTH_LOG_FILE=1
WS_SPAWNER_HINT=1 WS_OMIT_DEFAULT=useremail STRIP_MCP_SERVERS=claude_design`, via
`${VAR-default}` so an explicit 0/empty sticks — note this means every scratch arm
also strips the `claude_design` connector unless you pass `STRIP_MCP_SERVERS=`.
The wirescope flags are ON by canonical-script default (a fresh clone needs no
release.env) but stay OFF in CODE (library embeddings/tests unaffected).
`start_proxy.sh` also sources `release.env` (gitignored, per-machine — fills only
keys not already set, so caller env wins); `release.env.example` is the tracked
template.

**Scratch/experiment arm** = a scratch port from the dev tree:
`PORT=7802 LOG_DIR=logs_scratch <flags> ./start_proxy.sh`.
⚠️ `restart_proxy.sh` defaults `LOG_DIR=logs_main` — do NOT use it for scratch ports
(it writes into the frozen :7800 archive). Kill + `start_proxy.sh` with an explicit
LOG_DIR instead.
Sanity: `curl -s localhost:7800/_status` or `localhost:7800/_admin`.

**Teardown — HARD RULE:** to stop a proxy, target ONLY its listener PID via
`lsof -nP -tiTCP:$PORT -sTCP:LISTEN` (the `-sTCP:LISTEN` filter is essential) or a
pidfile — NEVER a bare `lsof -ti tcp:$PORT`, which also returns CLIENT sockets and
can take down clodex + the whole Electron app. Prefer the scripts (they already
filter to the listener). Signal nothing outside your own proxy process.

## Other ports / corpora

Other local ports may be in use by the operator — leave non-:7800 ports alone unless
they're your own scratch arm (e.g. a legacy logproxy writing to `logs/` — don't
touch `logs/`).
Restarts are safe-ish (state persists; only a credentials gap, which the auth
bootstrap closes) but avoid mid-experiment.
**This Claude Code session does NOT route through :7800** — drills must set
`ANTHROPIC_BASE_URL` explicitly; scratch ports have no SessionEnd hook.

Capture dirs: under the managed model, live captures go to
`~/Library/Application Support/clodex/wirescope/logs/`.
`logs_main` is the FROZEN hand-run archive (do not expect it to grow; it briefly
took live traffic Jul 12–15 during the rogue-instance window).

**DO NOT PRUNE `logs_main`** (17 GB, 796 sessions, 2026-06-09 → 07-15). Bogdan's
call, 2026-08-11, and it is a KEEP decision on the merits — not a deferral, and
not the test-fixture coupling that had been blocking it. Two independent reasons,
either sufficient:
1. **It is the BEFORE arm of every longitudinal comparison** ("how it is vs how it
   was"). It spans v0.1.0 → ~v0.6.3x, i.e. the proxy before most of the transform
   stack existed, against the same operator, box and workload as today's traffic.
   That control cannot be re-created at any price: the code that wrote it is
   tagged and re-runnable, but the 2026-06 sessions are not.
2. Three suites replay it (`test_fold.py`'s 67-session replay, `test_hints.py`,
   and `test_bust_scan.py`'s corpus invariants), and `release.sh` symlinks it into
   the release worktree — so the release gate is weaker without it.

`--older-than 30d` would take **14.49 GB of the 17 GB**, and every capture in here
is older than 30 days, so an age-based prune reads as routine hygiene and is
actually the whole archive. The prune tooling exists and works; this corpus is
simply not what it is for. Point it at live capture dirs instead.

**Provenance is by DATE, not by stamp:** captures carry model/agent/session/billing
but NO proxy version, and this dir is frozen, so a version stamp added now could
not label it retroactively. Date the sessions against `git tag --sort=creatordate`
to know which release wrote a given day. If a longitudinal claim ever needs the
proxy version inline, stamp it in the writer MID-record — `ts` is the 2nd key and
`summary` is the last, and v0.6.48's fast `/_bust` scan reads both by byte offset
(200-byte head, 4 KB tail).
`logs` = :7799.
Old experiment captures live in `logs_archive/` (logs_live, logs_chatty,
logs_compact_warmth, logs_inject, logs_codexprobe, …; retired port→corpus map in
archive-2026-06-11).
All gitignored.
Git since 2026-06-09; commit after meaningful changes.

## Client integration

Client integration ships with the proxy in `client/` (warm-cache command, statusline,
cache-expiry + cache-state hooks, settings.example.json, install.sh + README).
These are the canonical copies — edit there, cut a release to ship.

**What is actually wired on this machine** (verified 2026-08-11 — `client/` ships more
than is installed, so don't read the list above as the running config):

| Piece | State |
|---|---|
| `~/.claude/commands/warm-cache.md` | **installed** — symlink through `releases/current` (→ v0.6.49), resolves. |
| SessionEnd → `/_end` hook | **installed** user-level in `~/.claude/settings.json`, pinned to :7800. Scratch ports rely on the sweeper instead. |
| statusline | **not ours** — `~/.claude/statusline-workbench.sh` → `agent-workbench`. `client/status-line.sh` is shipped but not installed. |
| `cache-expiry-hook.sh`, `cache-state-hook.sh` | shipped, **not installed** (no hook entry references them). |
| repo `.claude/` | **empty.** Nothing here references `releases/current/client/...`, so the "wiring upgrades with releases" property holds only for the warm-cache symlink. |

Installing the rest is `client/install.sh` + `client/settings.example.json`; nothing
depends on it (everything fails soft — proxy down ⇒ statusline renders `cache ∅`,
hooks exit 0).

### Muse (Meta) seats

No client files ship for muse; the whole integration is the route (`INTEGRATION.md` Step 2).
Per-seat settings live under `$XDG_CONFIG_HOME/muse/settings.json`, so a fleet gives each seat its own config dir the way it gives claude seats a `CLAUDE_CONFIG_DIR`.
Launch env: `UPSTREAM_META` (default `https://api.meta.ai/v1`; the `/muse-code/*` product passthrough goes to its scheme+host, override with `UPSTREAM_META_ORIGIN`).
Learned prices persist in `LOG_DIR/_meta_catalog.json` and reload at boot.
The capture fixtures under `fixtures/muse/` came from `muse exec --provider meta --base-url http://127.0.0.1:<port>/agent/probe` against a local stub; the live A/B against Meta's real endpoint ran 2026-09-22 on a subscription account (see CHANGELOG / CLAUDE.md feature row).

**Seat-launch facts for a wrapper (all read off muse 1.3.0-R3401.1, 2026-09-22, by running the binary, not from --help):**
- `--session-id <UUID>` exists ONLY on `muse exec`. The interactive TUI rejects it (`unexpected argument '--session-id'`) and has no `--session-name` either; the TUI mints its own UUIDv7 and the wrapper learns it after the fact from the runtime registry `~/.local/share/muse/runtime/muse/sessions/<sid>.json` (written at launch, carries `session_id`, `session_name`, `pid`) or `~/.local/share/muse/session-index.db` (`sessions` table). The transcript path is always `$XDG_DATA_HOME/muse/sessions/YYYY/MM/DD/<sid>/session.jsonl`.
- `--permission-profile <ID>` accepts four built-ins (`:read-only`, `:ask-me`, `:auto-review`, `:unrestricted`) plus user-named profiles from `settings.json`. `:read-only` = filesystem `:minimal`/`:root`/`:workspace_roots` all `read`, network `restricted`, approval `on_request`, reviewer `human` — so headless it HANGS on the first bash call waiting for an approval that never comes (live: `approval_wait.effect.started` then `cancelled` on SIGTERM). The flag is mutually exclusive with `--yolo` AND `--approval-mode`. The headless read-only cap is therefore a user profile extending the built-in:
  `{"schema_version":1,"permissions":{"schema_version":1,"profiles":{"reviewer":{"extends":":read-only","approval":"allow_all","reviewer":"none"}}}}` in the seat's `settings.json`, launched with `--permission-profile reviewer`. Live-verified: `cat` runs, `echo > file` fails inside the tool (`Operation not permitted`), `write_file` returns `tool policy denied filesystem write`; the run completes. The four dimensions are `filesystem`, `local_command_network`, `approval`, `reviewer`; the inheritance key is `extends` (not `parent`/`inherits`); a parentless profile must define all four; nothing may extend `:unrestricted`.
- Transcript shape: one JSON record per line, `{payload_type, payload, record_type, sequence, stream:{kind:"session",id}}`; the assistant text is `payload_type:"runtime.session"` with `payload.kind:"run"` and `payload.event.kind:"assistant_message_committed"` (`.text`), usage is `event.kind:"model_completed"`, the prompt is `runtime.user_intent.accepted`. Some lines are wrapper frames (`retained_frame:"session_permission_transaction"` with `children[].record_json` as an embedded JSON string; `omitted_live_only` markers) — a parser must accept both. `muse exec --json` streams the same records on stdout.

## Test suites (gate every release)

`release.sh` runs **every `test_*.py` in the repo root** (glob, since 2026-07-19 — a new suite is gated the day it lands; before that an explicit six-suite list had silently omitted test_bake/test_pot).
All are offline script-style suites (`python3 test_X.py`, exit 0 + `ALL PASS`; not pytest).

**There is deliberately no list of them here.** One lived here and drifted twice — it omitted `test_bake`/`test_pot` (which is why the gate became a glob in the first place), and by 2026-08-11 it was 5 suites short again. A hand-maintained enumeration of a globbed set is a second source of truth that only ever decays, and the version that decays silently is the one in the doc nobody runs. So:

```sh
ls test_*.py                                   # what the gate runs, always current
head -8 test_<name>.py                         # what that suite is for
grep -l "<thing you touched>" test_*.py        # which suite covers your edit
```

Every suite opens with a docstring stating **what defect it guards** (several also say what the *previous* version of the check failed to catch — worth reading before you add a case). That is the authoritative description; run the one whose area you edited, and `./release.sh` runs all of them regardless.

## Offline analysis + A/B proof tooling

These read a capture dir offline and never touch a running proxy, so they are safe against the live `LOG_DIR`.

`analyze_tools.py` — offline tool-utilization ledger: `python3 analyze_tools.py <dir> --by role|session`. Prices deadweight (the live per-session twin is `/_context?utilization=1`).

`digest_session.py` — mechanical (no-LLM) session digest for handoff or skim: `python3 digest_session.py <transcript.jsonl | capture_dir> [-o out.md] [--last N] [--thinking] [--full] [--utc]`. Renders one `## ` heading per real user prompt with a chronological one-line-per-event body: the model's own text trimmed to 300 chars, tool calls as `Bash: <description>` / `Edit /path (+N/-M chars)` / `Write /path (N lines)` (never the payload), tool failures and large results flagged, and the clodex intent traffic parsed into `→ dm to X` / `← dm from X` / `✔ ticket tNNN closed` / `exec name → result` lines; the header counts tools, peers and tickets over the whole session. Compresses ~2,000:1 (47 MB transcript → 875 KB full, 9 KB with `--last 6`). On a capture dir it walks the main-line requests in order and stamps each message with its debut request, so it recovers the full history across compacts and real timestamps (a request carries no per-message time); the walk tolerates the settled-history rewrites that are not edits (reminder blocks dropped, block→string, marker moves, tool_result folds, trailing tail hints, tool-less side-calls), because keying on raw bytes read 2,159 of 4,820 turns as compacts. `--last N` is the handoff mode: header over everything, body for the last N prompts only.

`analyze_busts.py` — corpus-wide cache-bust ledger: `python3 analyze_busts.py [--logs DIR] [--since DAYS] [--session ID] [--top N] [--json rows.json] [--min-usd X]`. Runs `report.bust_series` (the /_bust engine) over every session in a capture root and aggregates by fault owner, class, recurring pattern (locus label + old→new snippet with digits blanked, so a date rollover on two days is one row), agent, session, and by what the PROXY did on the busted request (the transform logs captured next to `body`: marker gate mode, pin reason, compact-strip firing). Pricing is marginal, `(paid rate − read rate)` at the receipt's own TTL, so a class's line reads as "what a warm run would have saved". Read the docstring for what a row is and what it cannot see (cold boots are analyze_prefix.py's job). First run (2026-09-09, 3 days) found three classifier defects and one live proxy defect, all fixed the same day; treat a class that dominates the ledger as a question about the classifier first and the wire second. Since v0.6.65 it ends with a keep-warm ping ledger (`--no-pings` to skip, `--pings-json rows.json` to dump): pings per seat priced as cached read / uncached tail / write, dirty pings (a write, or >4k uncached) named, and ping LOOPS (≥5 BILLED pings ≤120 s apart, no organic turn between) listed with duration, cost and stash TTL — a loop means a hold is pinging a prefix whose TTL is inside the ping margin (the 5m compact-stash case, 152 pings/$7.53 in one night, 2026-09-09). Since 2026-09-22 a run of ≥3 consecutive FAILED pings at the same spacing is reported apart as a ping BURST: identical on the clock, opposite meaning — a burst is the keeper's decline path under an upstream outage, costs $0, and what you read off it is how many attempts remained when the TTL ran out (three seats × five 529s over a 240 s window inside a 300 s margin that morning; one expired prefix cost $2.93 to re-write). Keeping both in one table would file a keeper that retries FASTER near expiry as a new loop, i.e. report the hardening as the defect. Pings are recognised by `summary.keepwarm` on v0.6.65+ captures and by the wire shape (tools + `max_tokens:1`) on older ones, so the ledger prices history.

`analyze_waits.py` — wait-polling ledger: `python3 analyze_waits.py [--logs DIR] [--since YYYY-MM-DD[THH:MM]] [--only SUBSTR] [--text-noise N] [--out rows.json] [--print-top N]`. Finds runs of ≥3 consecutive tool-only assistant turns repeating a near-identical read-only wait shape (date, sleep, ps/pgrep, jobs, git status, curl, or a byte-identical Read/ls/cat of the same file) with no edit and no incoming input between, prices each run from the receipts in its message range (paired by stem), and reports prevalence, run lengths, shapes, what the run was waiting for, and how often the seat used the correct alternatives (`run_in_background`, `[agent:exec clodex-monitor]`, a single blocking in-shell wait). Test/build commands are classed as retry loops and excluded. `--text-noise 400` is the honest cost view (a short "still waiting" sentence does not break a run); the default 40 is the strict view. `--since` keys on a session's FIRST capture, so a re-run after a prompt change measures only seats spawned after it. First run 2026-09-09: 6/470 hand sessions (1.3%), $28, 53M tokens re-read, every run waiting on the seat's OWN run-tests digest; clodex moved the "end your turn" instruction directly under the exec line at 11:54. Re-run 2026-09-16 (`--since 2026-09-09T11:54`): the placement did NOT hold — 5/232 hand sessions, 25 runs, $63.18, i.e. $0.060 -> $0.272 per hand session. **Read the PER-CHANNEL split, not the total**: attribute each run to the nearest preceding async launch (background-Bash result string, run-tests exec, Agent launch) within ~120 messages of its first poll turn, since a prompt line under ONE launch site leaves the others untouched — the fix's own channel stayed flat ($0.041 -> $0.047/session) while waits on a spawned subagent went $0.0003 -> $0.176 and on a `run_in_background` Bash $0.012 -> $0.050. Clodex answered with hooks (t935, live at the 2026-09-16 16:06:45 +03:00 relaunch): PreToolUse denies the 3rd identical consecutive Bash call from a ticket hand, PostToolUse appends an end-your-turn line after an Agent launch or a background Bash. It counts Bash only, so Read-tool re-reads and cat/tail alternation on one path are a known uncovered shape.

`analyze_churn.py` — read/edit churn ledger: `python3 analyze_churn.py <dir> [--by tool|session] [--top N] [--bash]`. Ranks tool_results by re-carriage cost — how much a result costs *per turn* to keep re-shipping in the cached prefix, which is the number that decides whether a transform is worth writing. Detects the `STRIP_PRIOR_READS` marker so a pre-stripped corpus is reported rather than silently miscounted.

`analyze_truncations.py` — mid-stream truncation rate, and optional attribution of cuts to an externally-recorded event log: `python3 analyze_truncations.py <dir> [--events FILE] [--eligible-from ISO]`. Read the docstring before quoting any number out of it: it records the four predicate passes (every wrong one *inflated* the rate) and the three denominator traps, because the analysis is almost entirely in choosing what counts, not in the counting. Runs a randomization negative control by default and warns when the observed count sits inside the chance band. Baseline 2026-08-11: **173/76,768 = 0.226%** of started streams never finish.

**Reviewer-corpus tooling** (four scripts behind `REVIEWER_OPTIMIZATION.md`, which answers "can a richer bootstrap buy the reviewer fewer requests?" — verdict: no, and the reason is relevance, not cost). All four take `--logs DIR` and default to the live clodex capture dir, so they run against any corpus, not just the one they were written for:
- `analyze_reviewer.py` — the corpus walk + lever pricing (~10 min); `--json OUT` emits one row per session, which is what the other scripts consume.
- `reviewer_stats.py rows.json` — distributions over those rows (percentiles by nearest rank, not interpolated — at n=64 an interpolated p90 invents a session that does not exist).
- `reviewer_output.py` — splits the output bill into the final deliverable vs per-round loop output, using `output_tokens_details.thinking_tokens` off the wire.
- `reviewer_batchable.py` — classifies adjacent round pairs as batchable or causally DEPENDENT (next call's target appears in the prior result), so "just batch them" is priced against what was actually independent.

**A/B proof harness (transforms vs verbatim passthrough):**
- `ab_run.py "PROMPT" --a-url … --a-dir … --b-url … --b-dir … -n N -o run.json` —
  drives the SAME `claude -p` task through two arms N times (A then B per rep),
  records each `claude --output-format json` session_id + CLI cost cross-check into a
  manifest. Probes `/_identity` to warn if the control arm isn't actually passthrough.
- `ab_analyze.py DIR_A DIR_B [--last N|--since 30m|--manifest run.json]` — prices both
  corpora from the captured `billing` blocks (real wire tokens + TTL-correct est_$,
  NOT the CLI's under-report), side-by-side with deltas, split main vs subagent, plus
  the treatment's fired-transform tally. Headline = carriage % and $ % vs the control.
- Control arm = a second port from THIS binary started with `WIRESCOPE_PASSTHROUGH=1`
  + its own `LOG_DIR` (no clone — zero code drift).
