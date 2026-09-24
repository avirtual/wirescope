# codex-app-server: can `codex app-server` replace the codex TTY?

CLI under test: `codex-cli 0.155.1`.
Every run: `codex app-server -c model="gpt-5.6-luna" -c model_reasoning_effort="low" -c approval_policy="on-request" -c sandbox_mode="read-only"`, one fresh empty dir under `/tmp/t4-codex/work/<case>` as cwd, stdin held open as a live pipe, JSON-RPC-style lines (`{id, method, params}` requests, `{method, params}` notifications, no `jsonrpc` field) on stdin/stdout.
Per-thread overrides (`approvalPolicy`, `sandbox`) are sent on `thread/start` where a case needs them.
`gpt-5.6-luna` was the cheapest model `model/list` offered ("Older fast and efficient model"); `gpt-6-luna` was used as the switch target in C.
Only the cwd was neutral: user-level `~/.codex` loaded in every run (a `sessionStart` hook in `~/.codex/hooks.json` ran on each thread's first turn, and a `node_repl` MCP server started with each thread).
`probe.py <case>` reproduces a case (`H A B B2 C1 C2 C3 D E1 E2 E3 E4 F G`; no argument runs all); `summarize.py runs/X.jsonl` prints a one-line-per-event view.
Each case has a hard timeout (`PROBE_TIMEOUT`, default 240 s) that kills the child; no case hit it.
Transcripts in `runs/` are trimmed at write time: after the first 3 of each delta type and the first of each noisy status type, later ones are dropped and counted in a trailing `note` line; strings are capped at 600 chars; the email, server name, installation id, home path and the `projects.*` trust list from `config/read` are redacted.
The schema (2.9 MB of TS, 4.3 MB of JSON Schema) is not saved: regenerate it with `codex app-server generate-ts --out DIR` or `codex app-server generate-json-schema --out DIR`.

Methods used: `initialize`, `initialized` (notification), `account/read`, `model/list`, `config/read`, `thread/start`, `thread/resume`, `thread/read`, `thread/loaded/list`, `thread/compact/start`, `turn/start`, `turn/steer`, `turn/interrupt`, `review/start`, `account/usage/read`, `account/rateLimits/read`, `gitDiffToRemote`; server requests answered: `item/commandExecution/requestApproval`, `item/fileChange/requestApproval`.

## Findings

| case | what we sent | what came back | verdict |
|---|---|---|---|
| H handshake | `initialize {clientInfo, capabilities:{experimentalApi:true}}`, `initialized`, `account/read`, `model/list`, `config/read` | `initialize` result carries only `userAgent`, `codexHome`, `platformFamily`, `platformOs`: no server capability list, no model, no account. `account/read` → `{account:{type:"chatgpt", email, planType:"plus"}}`. `model/list` → 7 models (`gpt-6-astra` isDefault, `gpt-6-sol`, `gpt-6-luna`, `gpt-5.6-sol/terra/luna`, `gpt-5.5`) with efforts, modalities, service tiers. `config/read` → effective merged config incl. our `-c` overrides | works; capabilities are discovered by calling methods, not announced |
| A baseline | `thread/start {cwd}`, then `turn/start` "ONE", then "TWO" on the same thread, then stdin close | `thread/start` result: thread object plus effective `model`, `approvalPolicy`, `sandbox`, `reasoningEffort`. Each turn: `turn/start` response in ~5 ms (`status:"inProgress"`), `turn/started`, `item/started`/`completed` for the echoed `userMessage`, `agentMessage` deltas, `item/completed agentMessage`, `thread/tokenUsage/updated`, `thread/status/changed idle`, `turn/completed`. Answers "ONE", "TWO". Exit 0 about 15 ms after stdin close | works |
| B slash commands as text | `/status /model "/model gpt-6-luna" /compact /new /review /diff /approvals /help` each as a `turn/start` text, then "Reply with exactly: AFTER" | Every one became a normal model turn (billed): `/status` → "No active goal or task…"; `/model` → "Model: GPT-5."; `/model gpt-6-luna` → "I can't switch…"; `/compact` → "Context compacted…" with no compaction item (false); `/new` → "New conversation started…" with the same thread id (false); `/review` and `/diff` → model ran `git status`/`git diff` shell commands itself; `/approvals` → "no pending approval requests"; `/help` → a model-invented command list. AFTER answered normally | not executed: plain text to the model, which sometimes claims an effect that did not happen |
| B2 equivalents as methods | `account/usage/read`, `account/rateLimits/read`, `thread/compact/start`, `review/start {target:{type:"custom"}}`, `thread/start` (second), `thread/loaded/list`, `gitDiffToRemote` | usage → lifetime/daily token buckets; rateLimits → primary 5h / secondary 7d `usedPercent`, credits. compact → `{}` then `item/started`/`completed contextCompaction`, `tokenUsage` (total 4620), `turn/completed` with no items; NO `thread/compacted` notification within 90 s (the probe waited for it). review → `enteredReviewMode`, `exitedReviewMode`, `agentMessage "REVIEWED"`, `turn/completed`. second `thread/start` → new id; `loaded/list` lists both. `gitDiffToRemote` in a non-repo → error -32600. AFTER answered after all of these | methods exist and work for compact, review, new thread, status/usage, model (see C2); diff is `gitDiffToRemote` or `turn/diff/updated` |
| C1 interrupt | `turn/interrupt {threadId, turnId}` ~1 s after the first `agentMessage` delta of a count-to-400 turn | response `{}` and `turn/completed status:"interrupted"` in the same ms (7.169 s), no error item; next turn answered "AFTER" | works |
| C2 model switch | `turn/start {…, model:"gpt-6-luna"}` on turn 2; turn 3 without `model`; turn 4 with `model:"not-a-real-model"` | turn 2: `thread/settings/updated` with `model:"gpt-6-luna"` before `turn/started`; `last` input tokens jump 13914 → 19195 (cache miss). Turn 3 has no settings update (the override sticks). Bad model: `thread/settings/updated` accepts it, `warning` "Model metadata … not found", `error` 400 "not supported when using Codex with a ChatGPT account", `turn/completed status:"failed"`; `thread/read` then reports `model:"not-a-real-model"` | works, sticky for later turns; no validation up front, a bad model poisons the thread until overridden |
| C3 sandbox switch | `thread/start {approvalPolicy:"never", sandbox:"read-only"}`; turn "run `echo hi > hi.txt`"; same turn with `sandboxPolicy:{type:"workspaceWrite",…}`; turn "run `echo hi`" with `sandboxPolicy:{type:"dangerFullAccess"}` | read-only: model answered "1", `hi.txt` absent, and NO `commandExecution` item appeared on the wire although output tokens show a tool call. workspaceWrite: `thread/settings/updated`, `commandExecution … completed`, answer "0", `hi.txt` exists. dangerFullAccess: `thread/settings/updated`, `echo hi` completed, answer "hi" | works, effect real; a command the sandbox blocked is invisible to the client |
| D approvals | `thread/start {approvalPolicy:"untrusted", sandbox:"read-only"}`; 2 `touch` turns, 2 `apply_patch` turns; answers accept, decline, accept, decline | Server REQUEST `item/commandExecution/requestApproval {id:0, kind:"command", threadId, turnId, itemId, command, cwd, commandActions, proposedExecpolicyAmendment, availableDecisions:["accept",{acceptWithExecpolicyAmendment…},"cancel"]}` right after `item/started commandExecution`; reply `{id:0, result:{decision:"accept"}}` → `serverRequest/resolved`, command completed, file made. `decline` (not in `availableDecisions`) accepted → item `declined`, model says FAILED. `item/fileChange/requestApproval {threadId, turnId, itemId, reason:null, grantRoot:null}` (no path: the diff is on the preceding `item/started fileChange`); accept → file written plus `turn/diff/updated` with a git diff; decline → item `declined`. Final files: `cmd-a.txt patch-a.txt` | works; the request is a server→client JSON-RPC request with an id |
| E1 mid-turn `turn/start`, text turn | 2nd `turn/start` "Also reply with exactly the word SECOND" 0.5 s after the 1st message item of a 300-word-story turn | the response returns the SAME turn id, still `inProgress`. The story finished (ending "FIRST."), then `item/completed userMessage` SECOND inside the same turn, then `agentMessage "SECOND"`, ONE `turn/completed` whose items are [user, reasoning, story, user, SECOND]; no 2nd `turn/started` in the next 25 s | queued into the running turn after the current message, and answered |
| E2 mid-turn `turn/steer`, text turn | same with `turn/steer {expectedTurnId}` | response `{turnId}` (same turn); identical outcome to E1: story ends "FIRST.", then SECOND answered, one `turn/completed` | same as E1 |
| E3 mid-turn `turn/start`, tool turn | 2nd `turn/start` 1 s after `item/started commandExecution` for `sleep 6; echo step1` | same turn id returned; the command ran to completion (`outputDelta 'step1\n'`), then `userMessage` SECOND at the tool boundary, then `agentMessage "SECOND"` and `turn/completed`. The model never said "FIRST-DONE"; the turn's final answer is only SECOND | folded in at the tool boundary; the 1st task's final reply was dropped, the 2nd message was answered, no separate turn |
| E4 mid-turn `turn/steer`, tool turn | same with `turn/steer` | same as E3: step1 ran, SECOND injected after the tool result, answer "SECOND" only, one `turn/completed`, no FIRST-DONE | same as E3 |
| F streaming | `turn/start {effort:"medium", summary:"detailed"}`: think, run a 3-line `echo; sleep 1` loop, answer | `item/reasoning/summaryPartAdded` + `summaryTextDelta` (1 delta, the summary title); `item/agentMessage/delta` at token granularity (43 deltas in the turn); `item/commandExecution/outputDelta` one per line about 1 s apart, but only line2 (9.70 s) and line3 (10.71 s) arrived; line1 never reached the wire, and the completed item's `aggregatedOutput` is also `"line2\nline3\n"`, while the model's answer quotes line1, line2 and line3; `item/started`/`completed` bracket every item with full final content; `thread/tokenUsage/updated` after each model call with `total` and `last` (input, cached, output, reasoning); `account/rateLimits/updated` after each call. Reasoning `content` stayed empty (no `reasoning/textDelta`) | works, enough for a live viewport, except the first command output line was lost to the client (one run); usage per model call, not dollars |
| G resume | server 1: `thread/start`, "Remember PELICAN", stdin close. Server 2 (new process, same cwd): `thread/resume {threadId}`, "What was the codeword?" | resume → thread object with history, `thread/tokenUsage/updated` restored to the old totals, `thread/goal/cleared`, `deprecationNotice` (full-history hydration deprecated, use `excludeTurns`). Answer "PELICAN" | works |

No run hung; every process exited 0 within ~20 ms of stdin close.
Cost: the protocol reports tokens, not dollars.
Across all committed runs the summed thread totals are 690,370 input tokens (555,264 cached), 2,669 output tokens (493 reasoning); the ChatGPT-plan rate limit showed primary 0% / weekly 10% `usedPercent` before and after, i.e. below one percentage point.

## Excerpts

A, a turn (trimmed ids):
```
>> {"id":3,"method":"turn/start","params":{"threadId":"01a0d36c-…","input":[{"type":"text","text":"Reply with exactly: ONE","text_elements":[]}]}}
<< {"id":3,"result":{"turn":{"id":"01a0d36c-c652-…","items":[],"status":"inProgress",…}}}
<< {"method":"turn/started",…}
<< {"method":"item/started","params":{"item":{"type":"agentMessage","id":"msg_06a9…","text":"","phase":"final_answer"},…}}
<< {"method":"item/agentMessage/delta","params":{"itemId":"msg_06a9…","delta":"ONE"}}
<< {"method":"thread/tokenUsage/updated","params":{"tokenUsage":{"total":{"totalTokens":13917,"inputTokens":13912,"cachedInputTokens":11008,"outputTokens":5,"reasoningOutputTokens":0},"last":{…},"modelContextWindow":…}}}
<< {"method":"turn/completed","params":{"turn":{"items":[{"type":"agentMessage","text":"ONE"}],"status":"completed",…}}}
```

C1, interrupt:
```
7.164 >> {"id":4,"method":"turn/interrupt","params":{"threadId":"01a0d36d-ca49-…","turnId":"01a0d36d-cac7-…"}}
7.169 << {"id":4,"result":{}}
7.169 << turn/completed status=interrupted err=None items=[]
```

D, command approval round trip:
```
8.622 << {"method":"item/commandExecution/requestApproval","id":0,"params":{"kind":"command","itemId":"exec-e002…","command":"/bin/zsh -lc 'touch cmd-a.txt'","cwd":"/tmp/t4-codex/work/D-approvals","proposedExecpolicyAmendment":["touch","cmd-a.txt"],"availableDecisions":["accept",{"acceptWithExecpolicyAmendment":{"execpolicy_amendment":["touch","cmd-a.txt"]}},"cancel"]}}
8.622 >> {"id":0,"result":{"decision":"accept"}}
8.623 << {"method":"serverRequest/resolved","params":{"requestId":0}}
14.336 >> {"id":1,"result":{"decision":"decline"}}
14.337 << item/completed commandExecution declined "/bin/zsh -lc 'touch cmd-b.txt'"
```

D, file-change approval:
```
21.112 << item/started fileChange inProgress [{"path":"/tmp/t4-codex/work/D-approvals/patch-a.txt","kind":{"type":"add"},"diff":"hi\n"}]
21.113 << {"method":"item/fileChange/requestApproval","id":2,"params":{"itemId":"exec-c97c…","reason":null,"grantRoot":null}}
21.113 >> {"id":2,"result":{"decision":"accept"}}
21.181 << turn/diff/updated {"diff":"diff --git a/patch-a.txt b/patch-a.txt\nnew file mode 100644…"}
```

E3, mid-turn input during a tool call:
```
9.106  << item/started commandExecution inProgress "/bin/zsh -lc 'sleep 6; echo step1'"
10.112 >> {"id":4,"method":"turn/start","params":{…"text":"Also reply with exactly the word SECOND."}}
10.112 << {"id":4,"result":{"turn":{"id":"01a0d36f-d747-…",…"status":"inProgress"}}}   (same id as turn 1)
14.976 << item/commandExecution/outputDelta 'step1\n'
14.982 << item/completed userMessage "Also reply with exactly the word SECOND."
17.200 << item/completed agentMessage "SECOND"
17.233 << turn/completed status=completed items=[agentMessage SECOND]
```

C2, bad model:
```
9.230 << thread/settings/updated {…"model":"not-a-real-model"…}
9.230 << warning {"message":"Model metadata for `not-a-real-model` not found. Defaulting to fallback metadata…"}
9.747 << error {"error":{"message":"…The 'not-a-real-model' model is not supported when using Codex with a ChatGPT account."},"willRetry":…}
9.751 << turn/completed status=failed
```
