# headless-measure-b: MEASURE rows M10b, M14-M20 for clodex headless seats

Source of the rows: clodex commit 81c83b7b, `docs/explorations/headless-seats.md` §0.5.
CLI under test: `claude` 2.1.281 (Claude Code), checked before the runs; M16a/M16b ran later on 2.1.282, the version each run's first note records.
Harness: `probe.py` loads t5's `../stream-resume/probe.py` (which itself imports t3's `../stream-control/probe.py`) and subclasses its `Probe` so an auto-allow can carry extra response fields (M19) and every run ends with a `row_facts` note (init ids, every `result` with `queued_turn_count`, every `can_use_tool`, scratch files, transcript tail).
Every process: `claude -p --input-format stream-json --output-format stream-json --verbose --model claude-haiku-4-5-20251001 [extra]`, cwd a fresh `/tmp/sr-*` dir, `CLAUDE*`/`ANTHROPIC*` env stripped.
`probe.py <row>` reproduces a row (`M10b M14 M15 M16 M16a M16b M17 M17b M18 M19 M20`); `../stream-control/summarize.py runs/X.jsonl` prints a one-line-per-event view.
Haiku did everything, including the M20 subagent; sonnet was used only in M17b, as the `set_model` target.
M17/M18 ran through a scratch wirescope on :7832 (dev tree `v0.6.74-17-gda217e0`), started with `PORT=7832 LOG_DIR=/tmp/t7-proxy-logs ./start_proxy.sh` and the canonical-script flags zeroed (`WS_OMIT_DEFAULT= STRIP_MCP_SERVERS= STRIP_PRIOR_EDIT_ACKS=0 WS_SPAWNER_HINT=0 WARMTH_BLOCK_COLD_PING=0 WARMTH_LOG_FILE=0`), the CLI pointed at it with `--settings '{"env":{"ANTHROPIC_BASE_URL":"http://127.0.0.1:7832"}}'`.
:7812 (the ticket's port) was already bound by a docker process, so it was not used; :7832 was free before, and free again after the listener pid was killed.
Wirescope's `request.json` `body` is the body as RECEIVED from the CLI (parsed before any transform), so the M17 diff below is the CLI's own output; the proxy's `system_strip`/`env_relocate` then altered what went upstream, which does not bear on M17.
Init ids, scratch files and the transcript (J) tail for every row are in the `row_facts` note near the end of each `runs/*.jsonl`, not repeated in the table.
Capture dir not committed; home-dir paths in `runs/` rewritten to `~/`.
Total spend, summed from each run's final cumulative `total_cost_usd`: $0.4797 across 12 processes; M16a+M16b added $0.0540 (0.0408 + 0.0132) across 2 processes.

## Findings

| id | what we did | what came back | verdict |
|---|---|---|---|
| M10b | `--permission-prompts host --permission-prompt-tool stdio`, a Write prompt, `can_use_tool` never answered; waited 600 s, then closed stdin | `can_use_tool` at t=2.4 s; the only stdout line in the next 600 s was one `rate_limit_event`; no `result`, no timeout error, process alive at t=602 s; jsonl frozen at the `tool_use` (mtime of t=2.5 s). On stdin close: synthetic `tool_result` is_error "Tool permission request failed: AbortError: Tool permission stream closed before response received", the model says it could not write, `result/success`, exit 0; file absent | no self-timeout within 10 min; the request waits forever; stdin close is what aborts it (single run) |
| M14 | `--replay-user-messages`; user line carrying `uuid: V` | replay echo `uuid === V` (`isReplay:true`), and the transcript's user record `uuid === V` | caller uuid honoured on the wire and on disk (single run) |
| M15 | E3-style turn (Bash `sleep 6`, Write, reply) with `--replay-user-messages`; `/compact` sent 1 s after the Bash `tool_use` | `/compact` was NOT replayed/folded in; turn 1 ran to completion (Bash, Write allowed, "FIRST-DONE.", `result` num_turns 3, `queued_turn_count` 0); then immediately `status: compacting`, 20.4 s later `init`, `compact_boundary` (pre 16806 → post 1661 tokens), the summary user line, `<local-command-stdout>Compacted </local-command-stdout>`, and a second `result/success` num_turns 0 result "" | executed after the turn, as its own queued command with its own result (single run) |
| M16 | E3 three times (different Bash commands, file names, final words, msg-2 wording), msg 2 sent 1 s after the Bash `tool_use`; then E3 with `interrupt {cancel_queued:true}` right after msg 2 | runs 1-3: msg 2 replayed right after the Bash `tool_result`, inside turn 1; exactly ONE `result` per run, `num_turns` 3, `queued_turn_count` 0 in every result; msg 2 never got its own `result` in the following 40 s. Run 1 and 3 answered the original final word (FIRST-DONE, FINISHED); run 2 finished steps 1-2 then answered "SECOND" instead of "ALL-GOOD". cancel_queued: reply `{still_queued:[], cancelled:[]}` in 4 ms; Bash rejected, `[Request interrupted by user for tool use]`, `result/error_during_execution` `queued_turn_count` 0; msg 2 never answered in 40 s; exit rc 1 on stdin close | fold repeats 3/3 and `queued_turn_count` is always 0; which message the model answers varies (2/3 original, 1/3 msg 2); `cancel_queued` drops msg 2 while reporting `cancelled:[]` (cancel run single; control is t5 row 7 in `../stream-resume/README.md`, where a plain `interrupt` sent right after msg 2 left msg 2 alive and answered) |
| M16a | claude **2.1.282**; `--replay-user-messages --include-partial-messages`, `--settings` with a PreToolUse hook on `Bash` (appends stdin JSON to a marker file, prints `permissionDecision: allow`, exits 0), default tool set; turn 1: three separate Bash calls (`sleep 3; echo A`/`B`/`C`) one at a time, then "THIRD-DONE"; msg 2 "Also reply with exactly the word SECOND" sent at the Bash A `tool_result` (6.773 s), before the Bash B `tool_use` (8.338 s) | 1 `init`, 1 `result` (success, `num_turns` 4, "THIRD-DONE", `queued_turn_count` 0); no other queue-like field anywhere. msg 2 was NOT replayed before Bash B: its replay came at 11.369 s, right after the Bash B `tool_result` (11.363 s) and before the Bash C `tool_use` (14.323 s). The next thinking saw it and set it aside: "The system reminder is showing me that the user sent a new message saying 'Also reply with exactly the word SECOND'. … I should continue with my original task and complete step 3 first"; the final thinking: "the original instructions took priority". SECOND was never answered; nothing more in the next 30 s. Hook fired 3 times, once per Bash call (A, B, C, each with its `tool_use_id`) | fold holds with a hook and 3 Bash calls: msg 2 is injected at the next tool-result boundary after the one it arrived at (not the one it arrived at), there is ONE `result`, and `queued_turn_count` stays 0 (single run) |
| M16b | claude **2.1.282**; same flags and hook as M16a, default tool set (NOT `--tools ""`); turn 1: a ~300-word lighthouse story, no tools; msg 2 sent 1.0 s after the first text delta (3.077 s), while the text was still streaming (last delta at 7.48 s) | 2 `init`s, 2 `result`s: turn 1 finished the whole story (`result` 7.539 s, `num_turns` 1, `queued_turn_count` 0), then a new `init` (7.547 s), msg 2 replayed (8.183 s), thinking "The user is asking me to reply with exactly the word SECOND", text "SECOND", second `result` (8.622 s, `num_turns` 1, `queued_turn_count` 0). No other queue-like field. Hook fired 0 times | a text-only turn with tools loaded does NOT fold: msg 2 waits and becomes its own turn with its own `init` and `result`; `queued_turn_count` is 0 on both `result`s, even the one that ended while msg 2 was waiting (single run) |
| M17 | through :7832, `--append-system-prompt "APPEND-MARKER-17: be terse."`; turn ONE; `set_model {model:<current haiku>, system_prompt:"Always end replies with NONCE-9."}`; turn TWO. M17b: same, but `set_model` to `claude-sonnet-4-5` | `set_model` → `control_response` success (no body). M17: the next request's `system` is byte-identical to the previous one apart from the billing header's cc_version hash: 3 blocks (billing, SDK identity, 13341-char default prompt ending in the APPEND marker). NONCE-9 appears in no captured request, not in the transcript, and the reply was "TWO" with no NONCE-9. M17b: same, the model switched (request model `claude-sonnet-4-5`) but system unchanged, no NONCE-9 | `system_prompt` on `set_model` is IGNORED: neither replaced whole, nor replaced the append part, nor appended (two runs) |
| M18 | through :7832, `--permission-prompts host --permission-prompt-tool stdio`; turn 1 Bash `echo wire`, turn 2 "Reply with exactly: TWO" | 3 `/v1/messages?beta=true` requests (tool_use, end_turn, end_turn), all under the CLI's session id; headers `user-agent: claude-cli/2.1.281 (external, sdk-cli)`, `x-app: cli`, `x-claude-code-session-id: <sid>`; entrypoint appears only in the system block 0 billing line `cc_entrypoint=sdk-cli`; system block 1 is "You are a Claude agent, built on Anthropic's Claude Agent SDK." (M17's had "…Claude Code…, running within the Claude Agent SDK." because of `--append-system-prompt`). `/_status` shows the session with `agent: null`, `title: "~<sid8>"`, `cwd` the scratch dir, `turns_completed: 2`, `requests: 3`, `wire: anthropic`, warmth `warm` ttl 3600, `since_compact.turns 2` | seen and attributed as an unnamed ext session; entrypoint is `sdk-cli`, not `cli` (single run) |
| M19 | `--permission-prompt-tool stdio` WITHOUT `--permission-prompts host`; Write one.txt, allow with `updatedPermissions: [<the suggestion>]` = `[{type:setMode, mode:acceptEdits, destination:session}]`; then Write two.txt | `can_use_tool` arrived for the first Write (suggestion as above); after the allow the CLI emitted `system/status permissionMode: acceptEdits`, and the next `init` carries `permissionMode: acceptEdits`; the second Write ran with NO `can_use_tool`; both files exist | prompts arrive without `--permission-prompts host`; the suggestion applied via `updatedPermissions` switches the session to acceptEdits and a second Write is not prompted (single run) |
| M20 | `--permission-prompts host --permission-prompt-tool stdio`; main agent told to delegate a Write of sub.txt to an Agent-tool general-purpose subagent | the Agent `tool_use` `toolu_01QJ…` started a BACKGROUND task (`task_started` `is_backgrounded:true`, `task_id a5f44e134b9cb96a5`); the subagent's Write produced `can_use_tool` with `tool_use_id: toolu_018v…` (the subagent's own Write id, whose assistant message carries `parent_tool_use_id: toolu_01QJ…`) and `agent_id: "a5f44e134b9cb96a5"` (= the task_id); no parent field on the request itself. Allowed → sub.txt written. The main turn's `result` came BEFORE the subagent finished ("Agent is working… in the background"); the `task_notification completed` arrived 1.2 s after the permission, still before the process exited. After stdin close (t=5.216), the `task_notification` woke the main agent, which ran an unprompted turn (a new `init` at t=6.42) and emitted a second `result/success` (num_turns 1, 'DONE') at t=7.54 before exiting 0 | `can_use_tool` arrives for subagent tools, keyed by the subagent's `tool_use_id` plus `agent_id` = the task id; parent link only via the task/assistant stream; a background subagent's completion produces a turn and a `result` that no user message caused, which breaks 1:1 send-to-result pairing (single run, haiku) |

## Excerpts

M10b, unanswered for 10 minutes (wall = epoch s):
```
2.400   1790255743.748 out control_request can_use_tool Write never.txt tool_use_id toolu_015ji8wa4J8Ji13dWZm9bJeC
        (one rate_limit_event, then nothing)
602.405 note wait timed out at t=602.4s   alive_at_end: true, results: []
602.740 note stdin closed
602.746 1790256344.098 out user tool_result is_error "Tool permission request failed: AbortError: Tool permission stream closed before response received"
605.147 1790256346.498 out result success
605.939 exit 0
```

M14:
```
0.001 in  {"type":"user","message":{"role":"user","content":"Reply with exactly: ONE"},"uuid":"8b2e405c-6d10-4ec6-ae8a-0176e08ce8e3"}
1.746 out {"type":"user",…,"uuid":"8b2e405c-6d10-4ec6-ae8a-0176e08ce8e3","timestamp":"2026-09-24T13:15:44.608Z","isReplay":true}
transcript user uuids: ["8b2e405c-6d10-4ec6-ae8a-0176e08ce8e3"]
```

M15, `/compact` mid-tool-turn:
```
 3.083 out assistant tool_use Bash "sleep 6; echo step1"
 4.085 in  user "/compact"
 9.239 out user tool_result "step1"          (no replay of /compact here)
11.069 out control_request can_use_tool Write step2.txt → allowed
11.999 out result success num_turns 3 "FIRST-DONE." queued_turn_count 0
12.002 out system status compacting
32.450 out system init; system compact_boundary {trigger:manual, pre_tokens:16806, post_tokens:1661, duration_ms:20435}
32.450 out user "<local-command-stdout>Compacted </local-command-stdout>"
32.451 out result success num_turns 0 result ""
```

M16, the three fold runs (msg 2 replay lands after the Bash result, one result each):
```
run1  4.059 in msg2 | 9.229 out REPLAY msg2 | 13.111 result success num_turns 3 "FIRST-DONE" queued_turn_count 0
run2  3.507 in msg2 | 8.680 out REPLAY msg2 | 13.429 result success num_turns 3 "SECOND"     queued_turn_count 0
run3  3.600 in msg2 | 8.772 out REPLAY msg2 | 12.754 result success num_turns 3 "FINISHED"   queued_turn_count 0
```
M16, `cancel_queued`:
```
3.823 in  user "Second message: reply with exactly: SECOND"
3.824 in  control_request {"subtype":"interrupt","cancel_queued":true}
3.828 out control_response {"still_queued":[],"cancelled":[]}
3.837 out user tool_result "The user doesn't want to proceed with this tool use…"
3.838 out user "[Request interrupted by user for tool use]"
3.841 out result error_during_execution num_turns 3 queued_turn_count 0
43.846 note wait timed out   (no SECOND)
44.403 exit 1
```

M17, captured `system` blocks (text lengths; request 005 is a `max_tokens:1` "Hi" probe the CLI sends after `set_model`, with a 2-block Claude Code system and no tools):
```
004 turn ONE  haiku  [74 billing cc_version=2.1.281.4f8; cc_entrypoint=sdk-cli, 94 "…Claude Code…running within the Claude Agent SDK.", 13341 "…APPEND-MARKER-17: be terse."]
set_model sm-1 {"model":"claude-haiku-4-5-20251001","system_prompt":"Always end replies with NONCE-9."} → success
005 probe     haiku  [74, 57 "You are Claude Code, Anthropic's official CLI for Claude."]  messages "Hi"  max_tokens 1
006 turn TWO  haiku  [74 …4f8, 94, 13341 …APPEND-MARKER-17]  identical to 004 → reply "TWO"
M17b: 007 haiku [74,94,13341] | 008 sonnet-4-5 probe [74,57] | 009 sonnet-4-5 [74,94,13341] → reply "TWO"
grep NONCE-9 over the whole capture dir and the M17 transcript: 0 hits
```

M18, one captured request (auth headers redacted by wirescope; account and device ids omitted here):
```
POST /v1/messages?beta=true
user-agent: claude-cli/2.1.281 (external, sdk-cli)
x-app: cli
x-claude-code-session-id: 9ae9f91f-ad7c-4d4c-9efb-339fca5d4855
anthropic-beta: oauth-2025-04-20,interleaved-thinking-2025-05-14,thinking-token-count-2026-05-13,context-management-2025-06-27,prompt-caching-scope-2026-01-05,claude-code-20250219,advisor-tool-2026-03-01,extended-cache-ttl-2025-04-11
system[0]: "x-anthropic-billing-header: cc_version=2.1.281.606; cc_entrypoint=sdk-cli;"
system[1]: "You are a Claude agent, built on Anthropic's Claude Agent SDK."  (cache_control ephemeral ttl 1h)
responses: 001 stop_reason tool_use, 002 end_turn, 003 end_turn (SSE: message_start … message_stop)
/_status?session=9ae9f91f…: agent null, title "~9ae9f91f", turns_completed 2, cost.requests 3, est_usd 0.074026, warmth warm ttl_s 3600
```

M19:
```
2.887 out can_use_tool Write one.txt permission_suggestions [{"type":"setMode","mode":"acceptEdits","destination":"session"}]
2.887 in  allow + "updatedPermissions":[{"type":"setMode","mode":"acceptEdits","destination":"session"}]
2.889 out system status permissionMode "acceptEdits"
3.968 out system init permissionMode "acceptEdits"
5.678 out user tool_result "File created successfully at: …/two.txt"   (no can_use_tool before it)
```

M20:
```
3.502 out system task_started task_id a5f44e134b9cb96a5 tool_use_id toolu_01QJnpY6UHjq8N6MXNSfuZc9 subagent_type general-purpose is_backgrounded true
      out assistant (parent_tool_use_id toolu_01QJnpY6UHjq8N6MXNSfuZc9) tool_use Write id toolu_018vK4R2HUMA6k35mMrpzCqX
5.204 out control_request can_use_tool Write sub.txt tool_use_id toolu_018vK4R2HUMA6k35mMrpzCqX agent_id a5f44e134b9cb96a5
5.204 in  allow
5.205 out result success num_turns 2 "Agent is working on creating sub.txt in the background. I'll wait for it to complete."
5.216 note stdin closed
6.378 out system task_notification status completed
6.420 out system init
7.520 out assistant text "DONE"   (parent_tool_use_id null: main agent, unprompted)
7.538 out result success num_turns 1 "DONE"
8.287 exit 0
```

## Open / inferred
- Every row except M16's fold (3 runs) and M17 (2 runs) rests on a single run.
- M10b shows no timeout within 600 s; a longer built-in timeout is not excluded.
- M18: the doc row says "run A" (t3's `case_a`, two plain turns); the probe ran a Bash turn plus a text turn with `--permission-prompts host --permission-prompt-tool stdio` instead.
- M20: the unprompted second turn and `result` after the subagent's `task_notification` rest on one run, observed after stdin was closed; whether the extra turn also happens with stdin still open was not tested.
- M16's cancel run exited rc 1 on stdin close, where t5's equivalent exited 0; not investigated.
- M20: the subagent was backgrounded by the CLI's own choice; a foreground subagent was not forced, so whether its `can_use_tool` carries the same `agent_id` is untested.
- M18 does not show a `cc_entrypoint` header; the entrypoint is only inside the system billing line, and the "wire turn events Clodex's tee keys on" are read here as the SSE `message_start`/`message_stop` + `stop_reason`.
- M16a/M16b ran on 2.1.282, all other rows on 2.1.281. M16a matches the earlier fold. M16b is the first `queued_turn_count` reading for a text turn, and its split into two turns matches E2 (`../stream-control`, `--tools ""`), so loading the tools did not change it. A 2.1.281-vs-2.1.282 difference is untested either way.
- M16a: msg 2 arrived 0.0 s after the Bash A `tool_result` and was held until after Bash B, so a boundary seems to be missed when input lands during the `requesting` status that follows a tool result. That reading rests on one run.
- The M16a/M16b hook also printed `permissionDecision: allow`, so no permission path was exercised. No `can_use_tool` was seen, because no `--permission-prompt-tool` flag was passed.
