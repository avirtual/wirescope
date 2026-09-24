# headless-measure: clodex headless-seat MEASURE rows M1-M3, M7-M9, M11-M13

CLI under test: `claude` 2.1.281 (Claude Code), checked before the runs.
Rows come from clodex `docs/explorations/headless-seats.md` §0.5 at commit 81c83b7b; t5 (`../stream-resume`) already covered M4, M5, M6 and M10.
Harness: `probe.py` loads t5's `../stream-resume/probe.py` (which imports t3's `../stream-control/probe.py`) and subclasses its `Probe`.
It adds: every child in its own process group (`start_new_session`), a watchdog that `killpg`s the group at 180 s, a select-based stdout/stderr pump so the read end of stdout can be closed (M9b), `ps` snapshots of the `sleep 20` process, inode/sha facts for the transcript, and scrubbing of the home dir, the username and thinking signatures from `runs/`.
Every process: `claude -p --input-format stream-json --output-format stream-json --verbose --model claude-haiku-4-5-20251001 [extra]`, cwd a fresh `/tmp/hm-*` dir, `CLAUDE*`/`ANTHROPIC*` env stripped, no proxy.
Tool rows (M7, M8, M9, M12, M13) add `--permission-prompts host --permission-prompt-tool stdio` and auto-allow `can_use_tool`; no bypassPermissions.
`python3 probe.py <case>` reproduces a case (`m123 m11 m9 m7 m8 m12 m13`); `python3 probe.py rescrub` re-applies the scrubber to `runs/`.
Every `runs/*.jsonl` line carries `t` (seconds since spawn) and, for stdout/stderr lines, `wall`; `system/thinking_tokens` lines are dropped and counted.
Transcript J: `~/.claude/projects/<realpath cwd with / _ . mapped to ->/<session_id>.jsonl`.
Total spend, summed from each run's final cumulative `total_cost_usd`: $0.1927 over the runs kept in `runs/`, plus $0.0639 for a first M11 pair that was re-run with an extra later-resume step (overwritten), about $0.26 in all.
Every row is ONE run, except M11, which was run twice per variant with the same outcome (first pair overwritten; its facts match the kept runs).

## Findings

| id | what we did | what came back | verdict |
|---|---|---|---|
| M2 | P1 `--session-id U` (fresh uuid4), stream-json input, one turn "Remember the word MAGENTA. Reply OK.", close S | `init.session_id` = U (`c61b403a…`); result/`session_id` = U; the only file in the project dir is `U.jsonl` (22 lines, 118786 B); rc 0 | `--session-id` is honoured with stream-json input; J is `U.jsonl` |
| M1 | P2 `--resume U` after P1 exited, idle 10 s, "What word did I ask you to remember?" | answer "MAGENTA"; P2 `init.session_id` = U; same file, same inode (822781408), the first 3 lines byte-identical (sha), 22 → 32 lines, 118786 → 125187 B; still one file in the project dir | resume APPENDS to J in place; no new file, no copied history |
| M3 | P2 of M1: 10 s idle, then one turn | before the send: exactly one O line, `system/status` `{status:null, permissionMode:"default"}` at t=0.605; no init, no history replay. After the send (t=10.002): `system/init` at +39 ms, then only `system/thinking_tokens` lines, then the first `assistant` at +1.11 s | a resumed seat prints one status line and nothing else until input; `init` arrives only with the first turn |
| M11 | U seeded with ALPHA-1. (a) A `--resume U` idle; B `--resume U` turn TEAL-3, exits; A turn "list my messages, did I mention TEAL-3?". (b) same, but A takes a turn (BRAVO-2) before B. Then (both) C `--resume U` lists messages | no lock, no refusal, no stderr, both rc 0, all inits = U. J is a single file, appended by both; B's user line and A's next user line both have `parentUuid` = the last line THAT process had seen (a: B's and A's user lines share `parentUuid` 280d2e1c from p0's turn, a fork in the uuid tree; b: A's second user parents to A's own BRAVO-2 reply, skipping B's TEAL-3 branch). A's model: (a) "No, you did not mention TEAL-3", lists only ALPHA-1 and its own question; (b) lists ALPHA-1, BRAVO-2 and its question, and says "Yes, you mentioned TEAL-3 in your most recent message" (the words appear in its own question). C, resuming later, follows A's branch: lists ALPHA-1 (+BRAVO-2) and A's question, never TEAL-3 | the orphan trap is real and silent: two writers interleave into one J, forming a branch; each process keeps its in-memory history; a later resume follows the last-written leaf, so B's turn is orphaned |
| M9 | Bash `sleep 20; echo X`; at tool_use+5 s close S, keep reading O | the tool finishes (`task_notification` status completed at t=22.4, `tool_result` "X"), the model answers, `result/success` "…X…", then exit rc 0 at 16.6 s after the EOF; `sleep` gone; J grows 18 → 27 lines and ends assistant text, `last-prompt`, `cost-state` | stdin EOF is NOT an abort: the in-flight turn completes, then the CLI exits cleanly |
| M9b | as M9 but close S and the read end of O | no EPIPE death: exit rc 0 at 18.7 s after the close (about when the turn would finish); J identical in shape to M9 (27 lines, ends with the final assistant text, `last-prompt`, `cost-state`); `sleep` gone | with the parent gone the orphan finishes the turn and writes it to J, then exits 0; the host never saw that output |
| M7 | as M9, SIGKILL at tool_use+5 s; kill the orphans; `--resume`, idle 3 s, send "continue" | rc -9 within 10 ms. J unchanged by the kill (18 lines, same sha) and ends on the `tool_use`. The shell (`zsh -c … sleep 20; echo X`, own pgid) and its `sleep 20` survive, reparented to pid 1 (orphaned). On resume + "continue": J gets the synthetic `tool_result` "[Tool call interrupted: …outcome is unknown…]" and the synthetic assistant "No response requested.", then the model RE-RUNS `sleep 20; echo X` (a new tool_use id) and answers "The output is: **X**" | SIGKILL leaves the Bash child running as an orphan; resume closes the dangling tool_use as an error and the model re-runs the tool on "continue" |
| M8 | as M7 with SIGTERM, no resume | exit rc 143 at 0.56 s. Before exiting it emits `task_notification` status "stopped" and a `user` `tool_result` is_error "Exit code 137" on O; J gets that `tool_result` (18 → 25 lines, ends `tool_result`, 2 attachments, `last-prompt`, `atis-latch`). No `sleep` process remains at +0.5 s or +1.5 s | SIGTERM is graceful: it kills the Bash child and records a real error result in J |
| M12 | `--settings <file>` with SessionStart, UserPromptSubmit (emits `additionalContext` "NONCE-7"), PreToolUse (denies Bash `false`), PostToolUse, Notification, `statusLine`; each appends its stdin to a marker. Turns: plain, "what is NONCE?", Bash false + echo post, `/clear`, a turn, `/compact`, close; then `--resume <post-clear id>` one turn | fired: SessionStart `startup`, `clear`, `compact`, `resume`; UserPromptSubmit on each typed turn (not on `/clear`/`/compact`); PreToolUse for `false` and `echo post`; PostToolUse for `echo post` only. Never fired: Notification, `statusLine`. The model answered "NONCE-7". The deny held: "The command was denied by a PreToolUse hook (M12 hook denies false)". SessionStart hooks also surface on O as `system/hook_started` + `hook_response` (`hook_name` "SessionStart:startup" etc.) | hooks work under `-p` via `--settings`; every SessionStart source is observed; `additionalContext` reaches the model; deny holds; `statusLine` never runs headless |
| M13 | `/tmp/hm-x-*/secret.txt` = "PLUM"; send "@/private/tmp/hm-x-…/secret.txt what is the word?" | answer "The word in that file is **PLUM**." with zero `tool_use` and zero `can_use_tool`; J has an `attachment` record `{type:"file", filename:<path>, content:{type:"text", file:{filePath, content:"PLUM\n", numLines:2,…}}, displayPath:"../hm-x-…/secret.txt"}` | `@path` in a stream-json user message is attached as in the TTY; no Read call |

## Excerpts

M2/M1 files (J before and after resume):
```
M2  init_ids ["c61b403a-469c-4b31-9e24-38644ef22742"]  init_equals_U true  J_named_U true
    project_files [["c61b403a-….jsonl", 118786]]
M1  J_before {inode 822781408, size 118786, lines 22, sha_first_lines [01ea1a64d6,a9e39bc1dc,8a8ca9ae07]}
    J_after  {inode 822781408, size 125187, lines 32, sha_first_lines [01ea1a64d6,a9e39bc1dc,8a8ca9ae07]}
    answer "MAGENTA"
```

M3 (P2):
```
 0.605 out system/status {"status":null,"permissionMode":"default"}
10.002 in  user "What word did I ask you to remember?"
10.041 out system/init session_id c61b403a-…
10.694-10.968 out system/thinking_tokens ×N
11.115 out assistant
11.154 out result success "MAGENTA"
```

M11a, J from p0's end (uuid <- parentUuid):
```
user      0202883c <- 280d2e1c  "Codeword from B is TEAL-3…"          (B)
assistant 50142101 <- 1bb59de8  "NOTED"                              (B)
user      0b8c9eda <- 280d2e1c  "List every message… TEAL-3?"        (A: same parent as B's)
assistant f7d511d2 <- 1f061c81  "1. My codeword is ALPHA-1… No, you did not mention TEAL-3."
C later:  user 77d85ff7 <- f7d511d2 ; answer lists ALPHA-1 and A's two questions only
```

M11b:
```
user d2815bce <- 4ed275b1  "Codeword from B is TEAL-3…"   (B, child of A's BRAVO-2 reply)
user 59c49994 <- 4ed275b1  "List every message…"          (A, same parent)
A answer: "…ALPHA-1…BRAVO-2…List every message… Yes, you mentioned TEAL-3 in your most recent message."
```

M9 (S closed at 7.292):
```
 5.367 out system/task_started tool_use_id toolu_01PY…
 7.292 note stdin closed
22.378 out system/task_notification status "completed"
22.383 out user tool_result "X"
23.516 out result success "The command completed successfully. The output is: X"
23.855 exit 0
```

M9b: `7.62 stdin closed`, `7.62 stdout read end closed`, `26.293 exit 0`; J tail: assistant "The output is:\n```\nX\n```", `last-prompt`, `cost-state`.

M7:
```
7.442 SIGKILL   7.451 exit -9
sleep_procs_before 99917 ppid 99814 (claude) zsh -c … sleep 20; echo X ; 99919 sleep 20
sleep_procs_after  99917 ppid 1 …                                    ; 99919 sleep 20
J after kill: unchanged, last line assistant tool_use Bash "sleep 20; echo X"
resume J new lines: user tool_result "[Tool call interrupted: the session ended before this call's result was recorded, …]"
                    assistant "No response requested." ; user "continue" ; assistant tool_use Bash "sleep 20; echo X" (new id)
                    user tool_result "X" ; … result "The output is: **X**"
```

M8:
```
7.505 SIGTERM
7.509 out system/task_notification status "stopped"
7.514 out user tool_result is_error "Exit code 137"
8.063 exit 143
sleep_procs_after [] ; J 18 → 25 lines, tail tool_result "Exit code 137", attachment ×2, last-prompt, atis-latch
```

M12 marker order (`runs/M12-marker.jsonl`):
```
SessionStart startup | UPS "Reply with exactly: OK" | UPS "What is NONCE?…" | UPS "Use the Bash tool…"
PreToolUse false | PreToolUse echo post | PostToolUse echo post
SessionStart clear | UPS "Reply with exactly: AFTER-CLEAR" | SessionStart compact
(resume process) SessionStart resume | UPS "Reply with exactly: RESUMED"
```

M13: `result "The word in that file is **PLUM**."`, `tool_uses []`, `can_use_tool []`, J `attachment {type:"file", filename:"/private/tmp/hm-x-…/secret.txt", content:{…"content":"PLUM\n"…}}`.

## Inferred, not observed

- Every row except M11 is one run.
- M9b: "no EPIPE death" rests on rc 0 at about turn-completion time; whether the CLI got EPIPE and ignored it, or never wrote to O after the close, was not traced.
- M7: the orphan outlives the CLI because Bash runs in its own process group (pgid = the zsh pid), so a host that kills only the CLI's group leaves it running; a host must reap it or send SIGTERM first. Whether the orphan would have finished and written anywhere was not checked (the harness killed it).
- M7: the re-run on "continue" is the model's choice after the synthetic error result, not a CLI replay; a different prompt may not re-run.
- M8: "Exit code 137" suggests the CLI SIGKILLs the Bash child on SIGTERM; not traced.
- M11: the "later resume follows the last-written leaf" reading rests on C listing A's branch in both variants; which leaf is chosen when the last write is B's was not tried.
- M11b: A's "Yes, you mentioned TEAL-3" is the model reading its own question; its message list has no TEAL-3 turn.
- M12: PostToolUse did not fire for the denied `false` (expected, no tool ran). Notification never fired; nothing in these turns should need a notification, so "Notification never fires headless" is NOT established. `statusLine` never ran in 23 s of activity. `/clear` produced `SessionStart clear` with the NEW id `a21784fe…` in its stdin.
- M12 used `--settings` on top of the user's own `~/.claude/settings.json`, which has its own UserPromptSubmit, SessionEnd and statusLine entries; those were not disabled, so the marker proves only our hooks ran.
- M3: t5 reported "nothing"; here one `system/status` line appeared at 0.6 s. t5 noted the same line appears in some of its runs, so it is probably always present or racy with the reader.
