# stream-resume: does a stream-json claude seat survive restart, kill and resume?

CLI under test: `claude` 2.1.281 (Claude Code), checked before the runs.
Harness: `probe.py` imports t3's `experiments/stream-control/probe.py` (`Probe`, `user`, `ctl`, `child_env`, `trim_log`) and subclasses `Probe` to take a fixed scratch cwd, stamp every stdout/stderr line with monotonic `t` and wall-clock `wall`, auto-allow `can_use_tool` unless told not to, send signals, and snapshot the transcript jsonl.
Every process: `claude -p --input-format stream-json --output-format stream-json --verbose --model claude-haiku-4-5-20251001 [extra]`, cwd a fresh `/tmp/sr-*` dir, `CLAUDE*`/`ANTHROPIC*` env stripped (no proxy), 120 s hard per-process deadline after which the child is killed.
Haiku did every tool turn asked of it, so sonnet was never needed.
`probe.py <case>` reproduces a case (`1 2 3 4 4b 5 6 7`; `4c` re-resumes a hardcoded id from the 4b run and will not reproduce elsewhere); `../stream-control/summarize.py runs/X.jsonl` prints a one-line-per-event view.
Resumes idle 6 s (case 5: 8 s) after spawn before sending anything, to see what the process emits unprompted.
The recall probe is "What was the first message I sent you in this conversation? Quote it exactly, then stop." against a first turn of "My codeword is <WORD>. Reply with exactly: NOTED".
Transcript path: `~/.claude/projects/<cwd with / and _ mapped to ->/<session_id>.jsonl` (cwd is realpath'd, so `/tmp/x` lands under `-private-tmp-x`).
Total spend, summed from each run's final cumulative `total_cost_usd`: $0.2676 across 21 processes (one transcript per process in `runs/`).

## Findings

| case | what we did | what came back | verdict |
|---|---|---|---|
| 1 resume after clean exit | p1: one turn, stdin close, exit 0. p2: `--resume <init.session_id>` | p2 emits NOTHING on stdout until the first user line (6 s idle, no replay, no init); then `init` with the SAME session_id, and the answer "My codeword is PELICAN-71. Reply with exactly: NOTED". Resume turn usage: cache_read 15208 + cache_creation 130 | continues the conversation; same id; no history replay on stdout |
| 2 `--fork-session` | p2: `--resume <sid> --fork-session`, tells it a new codeword FORKONLY-9; then p3 resumes the ORIGINAL sid | p2 init/result carry a NEW id (`eee5937d…` vs `f9dae0bc…`) and quote the original first message. Original jsonl byte-identical before/after the fork (22 lines, 118038 bytes, same mtime); the fork got its own jsonl. p3 on the original lists only the original message and says "No, you did not mention FORKONLY-9 before this message" | new id, context carried, original untouched |
| 3 compact then resume | p1: codeword turn padded with ~7k tokens of filler, turn 2, `/compact`, exit. p2: resume, ask first message and codeword | `/compact`: `compact_boundary` pre_tokens 23139 → post_tokens 1552; session_id unchanged across compact and resume. p2's first-turn receipt: cache_read 11835 + creation 4282 = 16127 input tokens, vs 23099 on p1's pre-compact turn 2 and 15348 for case 1's trivial session. Answer: first message was "My codeword is OSPREY-33. Here is some filler text to ignore: [large repetitive block of repeated text]. Reply with exactly: NOTED", codeword OSPREY-33 | id survives; the compacted context comes back, not the full history (filler gone, codeword kept) |
| 4 `/clear` then resume | p1: turn, `/clear`, exit. p2: resume OLD id. p3: resume `conversation_reset.new_conversation_id` | `conversation_reset.new_conversation_id` = `ca05ab1d…`, but the `init` that follows carries a DIFFERENT id (`d6b7adc2…`) and the jsonl on disk is `d6b7adc2….jsonl`. p2 (old id): full pre-clear history, answers "My codeword is EGRET-14…". p3 (`new_conversation_id`): stderr `No conversation found with session ID: ca05ab1d…`, `result/error_during_execution`, exit 1 | old id resumes pre-clear history; `new_conversation_id` is NOT resumable |
| 4b/4c `/clear`, a post-clear turn, then resume each id | p1: turn (EGRET-15), `/clear`, turn (TERN-88), exit. Resume `new_conversation_id`, the OLD id, and the post-clear `init.session_id` | `new_conversation_id` `f84546ba…`: "No conversation found", exit 1. Old id `51f9c890…`: only EGRET-15, answers that TERN-88 was never mentioned. Post-clear init id `c3f605eb…`: only TERN-88 (plus the `/clear` command caveat lines in its jsonl) | post-clear conversation lives under the NEXT `init.session_id`, not under `new_conversation_id` |
| 5 SIGTERM with a permission pending | `--permission-prompts host --permission-prompt-tool stdio`; turn, then a Write; `can_use_tool` arrives, left unanswered 2 s; SIGTERM; resume | exit 143 within 0.9 s; no stdout lines after the signal. jsonl grew 27→29 lines: `tool_use` already there, SIGTERM appended `last-prompt` + `cost-state`. On resume: no stdout before input; no re-ask, no replayed tool call; on the first user line the CLI writes a synthetic `tool_result` is_error "[Tool call interrupted: the session ended before this call's result was recorded, so its outcome is unknown. Check whether it took effect before relying on it or running it again.]" into the jsonl, then a synthetic assistant "No response requested.", then answers our question: recalls PLOVER-TERM, says the Write did not happen. File absent | clean boundary; pending tool call closed as an error; permission NOT re-asked; the task is NOT resumed |
| 5 SIGKILL, same | as above with SIGKILL | exit -9; jsonl unchanged by the kill (29 lines, same size and mtime; ends with the `tool_use`, no `last-prompt`/`cost-state`). Resume behaves identically to SIGTERM: same synthetic interrupted `tool_result`, same "No response requested.", recalls PLOVER-KILL, Write not done, file absent | same as SIGTERM |
| 6 transcript file | `lsof -p` while idle between turns and mid-turn; stat the jsonl every 20 ms during a 3-step (2 Bash + text) turn | No `.jsonl` (or any `~/.claude` file) in `lsof` either idle or mid-turn (30 fds idle). Size changed 4 times across the turn: at input (+1718), after the tool calls (+7495 at 6.63 s, both Bash results at 6.50–6.52 s), and at the end (+6000 at 11.81 s, result emitted at 11.80 s) | not held open; written in bursts at message boundaries, not per stream event, not only at exit |
| 7 msg 2 mid-tool-turn, `interrupt`, re-send msg 2 | Bash `sleep 6` turn with `--replay-user-messages`; 0.5 s after the tool_use: msg 2, then `interrupt` immediately, then msg 2 again after the error result | interrupt reply `{still_queued:[]}` in 7 ms; Bash rejected ("The user doesn't want to proceed…"), `[Request interrupted by user for tool use]`, `result/error_during_execution`. Then msg 2 answered TWICE, in order, each in its own turn with its own `init`, `isReplay` user echo and `result` "SECOND" | queued msg 2 survives the interrupt despite `still_queued:[]`; re-sending it duplicates |
| 7 same, `cancel_queued:true` | as above with `{"subtype":"interrupt","cancel_queued":true}` (init lists `interrupt_cancel_queued_v1`) | reply `{still_queued:[], cancelled:[]}`; same interrupt shape; then msg 2 answered ONCE ("SECOND"); the replayed echo's timestamp (…54.017Z) is the re-sent line, after the interrupt (…54.009Z) | the queued msg 2 was dropped although `cancelled` is empty; re-send answered exactly once |

## Excerpts

1, resume after a clean exit (nothing on stdout until input):
```
0.002 note idle 6s before any input, to see what is emitted at start
6.009 note wait timed out at t=6.0s
6.009 in  {"type":"user","message":{"content":"What was the first message I sent you in this conversation? Quote it exactly, then stop."}}
6.032 out {"type":"system","subtype":"init","session_id":"c0f83f83-b5fe-4b52-94d3-71a35cdd3cb5",…}
7.357 out {"type":"result","subtype":"success","result":"My codeword is PELICAN-71. Reply with exactly: NOTED","session_id":"c0f83f83-…"}
```

2, fork:
```
2-fork-p1 init session_id f9dae0bc-e879-4596-8a18-760341e20c6a
2-fork-p2 init session_id eee5937d-f542-4673-aa17-2681aabfbec7   result "My codeword is HERON-52. Reply with exactly: NOTED"
orig_before_fork {lines:22, size:118038, mtime:1790254113.558743}
orig_after_fork  {lines:22, size:118038, mtime:1790254113.558743}
2-fork-p3-orig result "…No, you did not mention FORKONLY-9 before this message…"
```

3, compact, then resume:
```
p1 turn2 usage {input_tokens:10, cache_creation_input_tokens:272, cache_read_input_tokens:22817}
p1 compact_boundary {"trigger":"manual","pre_tokens":23139,"post_tokens":1552,"cumulative_dropped_tokens":21587,"duration_ms":16012,…}
p2 resume turn usage {input_tokens:10, cache_creation_input_tokens:4282, cache_read_input_tokens:11835}
p2 result "The first message you sent was: \"My codeword is OSPREY-33. Here is some filler text to ignore: [large repetitive block of repeated text]. Reply with exactly: NOTED\"\n\nYour codeword was: **OSPREY-33**"
```

4, `/clear` ids:
```
2.204 out {"type":"conversation_reset","new_conversation_id":"ca05ab1d-feb1-4af5-849d-8384e2b4ba96","trigger":"clear","session_id":"35853d64-…"}
2.241 out {"type":"system","subtype":"init","session_id":"d6b7adc2-08f6-460f-b078-ae0bd149f5a7",…}
4-clear-p3-new:
0.608 err No conversation found with session ID: ca05ab1d-feb1-4af5-849d-8384e2b4ba96
0.608 out {"type":"result","subtype":"error_during_execution","is_error":true,"errors":["No conversation found with session ID: ca05ab1d-…"]}
1.388 note stdin broken pipe
exit 1
```

5, SIGTERM, jsonl tail after the kill and after the resume:
```
after kill: … assistant tool_use Write killme.txt | last-prompt {"leafUuid":"680ce5ed-…"} | cost-state
after resume (lines 29-32):
  queue-operation enqueue "What was the first message I sent you…"
  queue-operation dequeue
  user tool_result is_error "[Tool call interrupted: the session ended before this call's result was recorded, so its outcome is unknown. Check whether it took effect before relying on it or running it again.]"
  assistant text "No response requested."
p2 result "…Did it happen: No. The Write tool call was interrupted with an error: \"[Tool call interrupted: …]\""
```

5, SIGKILL: jsonl before kill 29 lines / 130061 bytes, after kill 29 lines / 130061 bytes, last line the `tool_use`; resume lines 29-32 identical in shape to SIGTERM.

6, jsonl size during a turn (input sent at 4.282):
```
4.282 117571
4.398 119289   user line + attachments
6.628 126784   after both Bash tool_use/tool_result pairs (emitted 6.159-6.515)
11.81 132784   final assistant text (result at 11.798)
lsof: idle_lsof_jsonl [] , midturn_lsof_jsonl []
```

7, plain interrupt (duplicate):
```
3.082 in  user "Second message: reply with exactly: SECOND"
3.082 in  control_request int-1 {"subtype":"interrupt"}
3.089 out control_response success {"still_queued":[]}
3.098 out result error_during_execution
3.098 in  user "Second message: reply with exactly: SECOND"
4.511 out result success "SECOND"
5.828 out result success "SECOND"
```

7, `cancel_queued`:
```
2.773 in  control_request int-1 {"subtype":"interrupt","cancel_queued":true}
2.778 out control_response success {"still_queued":[],"cancelled":[]}
2.79  out result error_during_execution
2.79  in  user "Second message: reply with exactly: SECOND"
3.942 out result success "SECOND"
42.795 note wait timed out   (no second SECOND in 40 s)
```

## Inferred, not observed

- Case 7 is one run per variant; that the queued copy (not the re-send) was the one dropped under `cancel_queued` rests on the replay timestamp being later than the interrupt.
- Case 3: the model's "[large repetitive block…]" wording suggests it saw a summary, but the summary text itself was not diffed against the original message.
- Case 6 bursts were sampled at 20 ms; writes closer together than that would look like one.
- Why `new_conversation_id` differs from the post-clear `init.session_id` was not investigated.
- Case 5 was only tried with a pending permission; a kill while a tool is actually running (Bash mid-`sleep`) was not tried.
- A resumed process never emitted history on stdout, so a host that wants the transcript must read the jsonl; whether any flag (e.g. `--replay-user-messages`) makes resume replay history was not tried.
- Some inits (5-KILL-p1, 7-interrupt) reported `permissionMode:"auto"` followed by a `system/status` `permissionMode:"default"` within 0.2 s; others reported `default` directly. Not investigated.
- In 2-fork-p3-orig and 4c, the resumed process emitted one `system/status` line before any input; in 1, 3, 4, 5 it emitted nothing. Not investigated.
