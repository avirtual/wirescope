# stream-control: can stream-json input replace the TTY?

CLI under test: `claude` 2.1.281 (Claude Code), binary `~/.local/share/claude/versions/2.1.281`.
Every run: `claude -p --input-format stream-json --output-format stream-json --verbose --model claude-haiku-4-5-20251001 [extra]`, fresh empty temp cwd, `CLAUDE*`/`ANTHROPIC*` env vars stripped (so no proxy, no parent-session leakage), stdin held open as a live pipe.
Only the cwd was neutral: user-level `~/.claude` config (settings, synced skills such as `anthropic-skills:*`, any user allow rules) loaded in every run.
`probe.py <case>` reproduces a case (`A B B2 C1 C2 C3 C4 D D2 D3 E E2 E3 F`, or `B:/cmd` for one slash command; no argument runs every case once); `summarize.py runs/X.jsonl` prints a one-line-per-event view.
Transcripts in `runs/` are trimmed at write time: `system/thinking_tokens` lines dropped (counted in a trailing note), init `tools`/`skills`/`mcp_servers` dropped, rate-limit events reduced to their status, strings capped at 600 chars.
`total_cost_usd` in `result` is cumulative per process, so a run's cost is its last result's value.

## Findings

| case | what we sent | what came back | verdict |
|---|---|---|---|
| A baseline | 2 user msgs, 1 process, then stdin close | `system/init` before each turn (re-emitted per turn); `assistant` "ONE", `result/success`; same for "TWO"; exit 0 about 1s after stdin close | works |
| A init | — | `slash_commands` lists 62 entries incl. `clear compact config context model usage` and plugin skills `anthropic-skills:*`; NOT listed: `cost help status`. Separate `terminal_slash_commands: [doctor, color, focus, reload-plugins]`. `capabilities` includes `interrupt_receipt_v1`, `interrupt_cancel_queued_v1`, `msg_lifecycle_v1` | informational |
| B `/context` | user text `/context` | `assistant` model `<synthetic>` with a markdown context table; `result/success` num_turns 0, cost 0 | works, executed locally |
| B `/cost` | `/cost` | `<synthetic>` "You are currently using your subscription…" with session/week % used; num_turns 0, cost 0 | works, local (not in init list, still runs) |
| B `/usage` | `/usage` | identical text to `/cost`; no menu, no hang; cost 0 | works, local, prints and returns |
| B `/model` (bare) | `/model` | `<synthetic>` "Current model: `Haiku 4.5` (effort: high)\nUsage: /model <name>. Available: …"; cost 0 | works, prints and returns (no picker) |
| B `/model haiku` | `/model haiku` | `<synthetic>` "Set model to `Haiku 4.5` for this session only"; cost 0. In B2, `/model sonnet` then a prompt: next `init.model` and `message.model` = `claude-sonnet-5` | works, effect real |
| B `/help` | `/help` | `<synthetic>` "/help isn't available in this environment."; cost 0 | error (text), no hang |
| B `/status` | `/status` | `<synthetic>` "/status isn't available in this environment."; cost 0 | error (text), no hang |
| B `/config` | `/config` | `<synthetic>` "Usage: /config key=value [key=value ...]" + key list; cost 0 | works as key=value setter, prints and returns (no menu) |
| B `/compact` (empty session) | `/compact` first | `<synthetic>` "Error: No messages to compact"; cost 0 | error (text) |
| B2 `/compact` after a turn | turn, then `/compact` | `system/status` "compacting", 13s later `system/status compact_result:"success"`, `system/compact_boundary` (pre 15292 → post 1383 tokens), the summary as a `user` msg, `user` `<local-command-stdout>Compacted </local-command-stdout>` (isReplay), `result/success` num_turns 0; cumulative cost rose $0.00825 → $0.01666 while `result.usage` shows 0 | works, local, billed (summary call) |
| B `/clear` | `/clear` | new message type `conversation_reset` {`new_conversation_id`, `trigger:"clear"`}, fresh `init`, `result/success` cost 0 | works, local |
| B plugin skill | `/anthropic-skills:docs` | real model turn (ToolSearch tool call, then "The docs skill is now loaded…"); num_turns 2, $0.0206 | works, becomes a model turn (billed) |
| B follow-up | "Reply with exactly: AFTER" after every B command | answered "AFTER" in all 11 runs | no command left the process wedged |
| C interrupt | `control_request {subtype:"interrupt"}` 2s into a long turn | `control_response success {still_queued:[]}` within 1 ms, then `user` "[Request interrupted by user]", `result/error_during_execution` is_error true, `errors:["[ede_diagnostic] …"]`; the next user msg answered normally | works |
| C set_model | `{subtype:"set_model", model:"claude-sonnet-4-5"}` between turns | `user` `<local-command-stdout>Set model to …` (isReplay) then `control_response success` with no `response` body; next turn `init.model` claude-sonnet-4-5, `message.model` claude-sonnet-4-5-20250929 | works, effect real |
| C set_model bad | `model:"not-a-real-model"` | `control_response error` "Model 'not-a-real-model' not found", `error_code:"catalog_unknown"` | error, clean |
| C set_permission_mode | `mode:"nonsense"` / `"bypassPermissions"` / `"acceptEdits"` | error `invalid_mode` (lists the valid modes) / error `bypass_not_launched` / success `{mode:"acceptEdits"}` plus `system/status` with `permissionMode:"acceptEdits"`; next `init.permissionMode` acceptEdits; then a Write (auto-denied under `default` in D-permission-host-write) succeeded with no prompt and the file exists | works, effect real; bypass refused unless launched with the flag |
| D `--permission-prompts host` only | prompts needing Bash `echo` (runs/D-permission-host), Write (runs/D-permission-host-write); a Bash `touch` run behaved like `echo` but its transcript was discarded | Bash ran with no prompt at all; Write was auto-denied: `system/permission_denied` + error `tool_result` "…you haven't granted it yet."; NO `can_use_tool` on stdout | no prompt reaches the host |
| D `--permission-prompts host --permission-prompt-tool stdio` | Write, answered allow; Write, answered deny | `control_request {subtype:"can_use_tool", tool_name, display_name, input, description, permission_suggestions:[{type:"setMode",mode:"acceptEdits",destination:"session"}], tool_use_id}`; allow reply → file created; deny reply → error `tool_result` with our message text, model says DENIED; file absent | works |
| E mid-turn input (denied tool) | msg 2 sent 1.5s into a turn that went on to call Write | ONE `result`, num_turns 2, no second `result` in the following 40s: msg 2 was folded into the running turn after msg 1's Write was permission-denied; the model answered "SECOND" and msg 1's task did not complete | folded into the running turn |
| E3 mid-turn input (allowed tools, `--permission-prompt-tool stdio --replay-user-messages`) | 3-step prompt (Bash `sleep 6; echo step1`, Write, reply FIRST-DONE); msg 2 sent 1s after the Bash tool_use | msg 2 replayed (`isReplay`) right after the Bash `tool_result`, inside turn 1; the model saw it (its thinking names it), finished steps 2-3, answered "FIRST-DONE"; ONE `result` num_turns 3; no second `result` and no "SECOND" in the following 40s | folded into the running turn at the tool boundary; msg 2 never got its own turn |
| E2 mid-turn input (text-only, `--tools ""`) | msg 2 sent while msg 1 still generating | msg 1 finished in full with its own `result`, then a fresh `init` and msg 2 answered with its own `result` | queued until after turn 1 |
| F `--replay-user-messages --include-partial-messages` | 1 prompt, then `/cost` | replay: each stdin user msg echoed back as `type:"user"` with `isReplay:true`, `uuid`, `timestamp` (emitted when the turn starts, not on receipt); partial: `stream_event` wrapping raw API events `message_start`, `content_block_start/delta/stop` (thinking_delta, signature_delta, text_delta), `message_delta` (usage), `message_stop`; plus `system/status` "requesting" before each API call | works |

No run hung; every process exited 0 within ~1s of stdin close.
Total spend across all committed runs: $0.5157 (sum of each run's final cumulative `total_cost_usd`); a few discarded exploratory runs are not included (see report).

## Excerpts

A, init (trimmed):
```
{"type":"system","subtype":"init","model":"claude-haiku-4-5-20251001","permissionMode":"default","slash_commands":["design",…,"clear","color","compact","config","output-style","context","effort",…,"model",…,"usage",…,"anthropic-skills:docs",…],"terminal_slash_commands":["doctor","color","focus","reload-plugins"],"claude_code_version":"2.1.281","capabilities":["interrupt_receipt_v1","interrupt_cancel_queued_v1","msg_lifecycle_v1",…]}
```

B, a local command (all local ones share this shape):
```
out {"type":"assistant","message":{"model":"<synthetic>","content":[{"type":"text","text":"/status isn't available in this environment."}]}}
out {"type":"result","subtype":"success","num_turns":0,"total_cost_usd":0,"result":"/status isn't available in this environment."}
```

B, `/clear`:
```
out {"type":"conversation_reset","new_conversation_id":"f4e5ec04-…","trigger":"clear","user_message_uuid":"365fff01-…"}
out {"type":"result","subtype":"success","num_turns":0,"total_cost_usd":0,"result":""}
```

B2, `/compact` after a turn:
```
1.973  out {"type":"system","subtype":"status","status":"compacting"}
14.921 out {"type":"system","subtype":"status","status":null,"compact_result":"success"}
14.924 out {"type":"system","subtype":"compact_boundary","compact_metadata":{"trigger":"manual","pre_tokens":15292,"post_tokens":1383,"duration_ms":12946}}
14.924 out {"type":"user","message":{"content":"<local-command-stdout>Compacted </local-command-stdout>"},"isReplay":true}
14.933 out {"type":"result","subtype":"success","num_turns":0,"total_cost_usd":0.01665575}
```

C, interrupt:
```
3.936 in  {"type":"control_request","request_id":"int-1","request":{"subtype":"interrupt"}}
3.936 out {"type":"control_response","response":{"subtype":"success","request_id":"int-1","response":{"still_queued":[]}}}
3.937 out {"type":"user","message":{"content":[{"type":"text","text":"[Request interrupted by user]"}]}}
3.95  out {"type":"result","subtype":"error_during_execution","is_error":true,"errors":["[ede_diagnostic] result_type=user last_content_type=n/a stop_reason=null"]}
```

C, set_model:
```
3.664 in  {"type":"control_request","request_id":"sm-1","request":{"subtype":"set_model","model":"claude-sonnet-4-5"}}
4.759 out {"type":"user","message":{"content":"<local-command-stdout>Set model to `claude-sonnet-4-5`</local-command-stdout>"},"isReplay":true}
4.759 out {"type":"control_response","response":{"subtype":"success","request_id":"sm-1"}}
7.861 out {"type":"assistant","message":{"model":"claude-sonnet-4-5-20250929","content":[{"type":"text","text":"TWO"}]}}
8.258 out {"type":"control_response","response":{"subtype":"error","request_id":"sm-2","error":"Model 'not-a-real-model' not found","error_code":"catalog_unknown"}}
```

C, set_permission_mode:
```
out {"type":"control_response","response":{"subtype":"error","request_id":"pm-0","error":"Cannot set permission mode: must be one of acceptEdits, auto, bypassPermissions, default, dontAsk, plan","error_code":"invalid_mode"}}
out {"type":"control_response","response":{"subtype":"error","request_id":"pm-1","error":"Cannot set permission mode to bypassPermissions because the session was not launched with --dangerously-skip-permissions","error_code":"bypass_not_launched"}}
out {"type":"control_response","response":{"subtype":"success","request_id":"pm-2","response":{"mode":"acceptEdits"}}}
out {"type":"system","subtype":"status","status":null,"permissionMode":"acceptEdits"}
out {"type":"assistant","message":{"content":[{"type":"tool_use","name":"Write","input":{"file_path":"…/probe-mode.txt","content":"hi"}}]}}
out {"type":"user","message":{"content":[{"type":"tool_result","content":"File created successfully at: …/probe-mode.txt …"}]}}
note scratch files: probe-mode.txt
```

D, `--permission-prompts host` without `--permission-prompt-tool stdio`:
```
4.148 out {"type":"system","subtype":"permission_denied","tool_name":"Write","message":"Claude requested permissions to write to …/probe-allow.txt, but you haven't granted it yet."}
```

D, with `--permission-prompt-tool stdio`:
```
3.964 out {"type":"control_request","request_id":"8922ab04-…","request":{"subtype":"can_use_tool","tool_name":"Write","display_name":"Write","input":{"file_path":"…/probe-allow.txt","content":"hi"},"description":"probe-allow.txt","permission_suggestions":[{"type":"setMode","mode":"acceptEdits","destination":"session"}],"tool_use_id":"toolu_013T…"}}
3.964 in  {"type":"control_response","response":{"subtype":"success","request_id":"8922ab04-…","response":{"behavior":"allow","updatedInput":{"file_path":"…/probe-allow.txt","content":"hi"}}}}
3.97  out {"type":"user","message":{"content":[{"type":"tool_result","content":"File created successfully at: …/probe-allow.txt …"}]}}
6.754 in  {"type":"control_response","response":{"subtype":"success","request_id":"11563739-…","response":{"behavior":"deny","message":"Denied by probe host."}}}
6.758 out {"type":"user","message":{"content":[{"type":"tool_result","content":"Denied by probe host.","is_error":true}]}}
note  scratch files: probe-allow.txt
```

E, denied-tool turn (msg 2 folded in):
```
2.304  in  {"type":"user","message":{"content":"Second message: reply with exactly: SECOND"}}
10.206 out assistant tool_use Write numbers.txt
10.21  out {"type":"system","subtype":"permission_denied","tool_name":"Write",…}
11.54  out {"type":"assistant","message":{"content":[{"type":"text","text":"SECOND"}]}}
11.561 out {"type":"result","subtype":"success","num_turns":2,"result":"SECOND"}
```

E3, allowed-tool turn (msg 2 folded in, never answered on its own):
```
4.436  in  {"type":"user","message":{"content":"Second message: reply with exactly: SECOND"}}
9.6    out {"type":"user","message":{"content":[{"type":"tool_result","content":"step1"}]}}
9.611  out {"type":"user","message":{"content":"Second message: reply with exactly: SECOND"},"isReplay":true}
12.673 out assistant thinking "…But I also received a message asking me to reply with \"SECOND\"…"
13.764 out {"type":"control_request","request":{"subtype":"can_use_tool","tool_name":"Write",…}}
15.685 out {"type":"result","subtype":"success","num_turns":3,"result":"FIRST-DONE"}
55.688 note wait timed out at t=55.7s
```

E2, text-only turn (msg 2 queued):
```
9.943  in  {"type":"user","message":{"content":"Second message: reply with exactly: SECOND"}}
14.339 out {"type":"result","subtype":"success","result":"1 one\n2 two\n3 three…"}
15.296 out {"type":"user","message":{"content":"Second message: reply with exactly: SECOND"},"isReplay":true}
15.332 out {"type":"result","subtype":"success","result":"SECOND"}
```

F, replay + partial:
```
1.529 out {"type":"user","message":{"content":"Reply with exactly: ONE"},"uuid":"6af3cc2c-…","timestamp":"…","isReplay":true}
      out {"type":"stream_event","event":{"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"ONE"}}}
```

## Request shapes, from the bundle

Found by searching the 2.1.281 binary with Python `re` (ugrep refused the context-window regex).
- Control handler dispatches on `k.request.subtype==="interrupt"` (reads `k.request.cancel_queued===!0`), `"set_model"` (`X1r`: `model` must be a string, optional `system_prompt` non-empty string), `"set_permission_mode"` (`U.mode`, optional `U.ultraplan`; errors `invalid_mode`), `"initialize"` (`sdkMcpServers`, `webSearchIsolationExemptMcpServers` arrays of strings), plus `set_cwd`, `end_session` and others.
- Response builders: `{type:"control_response",response:{subtype:"success",request_id,response}}` and `{…subtype:"error",request_id,error,error_code?}`.
- The host-side permission request is `request({subtype:"can_use_tool",tool_name,display_name,input,description?,permission_suggestions,blocked_path,decision_reason,…})`.
- Other subtypes present in the bundle include `get_context_usage`, `set_max_thinking_tokens`, `reload_plugins`, `rename_session`, `stop_task`, `get_settings`, `update_settings`, `side_question`; none of them were tried.
- `--permission-prompt-tool stdio` is the literal value the cloud path accepts (`permissionPromptTool:({permissionPromptTool:e})=>e==="stdio"?…`); the flag is hidden from `--help`.

## Inferred, not observed

- Why Bash `echo`/`touch` ran with no prompt in default mode (D, first run): not investigated; a safe-command classifier or a user-level allow rule are both guesses.
- `interrupt` with `cancel_queued:true`, and interrupting a turn that has a user message queued behind it: not tried.
- Behaviour of the interactive TTY-only commands in `terminal_slash_commands` (`doctor`, `color`, `focus`, `reload-plugins`): not tried.
- Whether a mid-turn message ever gets its own turn when the running turn keeps calling tools: in E and E3 it did not, but E3 is one run and the model chose to finish the original task.
- Transcripts written before the harness logged `wait timed out` notes (all except C-set_permission_mode and E3) show a stalled wait only as a time gap.
