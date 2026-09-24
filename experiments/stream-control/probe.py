import json, os, queue, subprocess, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
RUNS = os.path.join(HERE, "runs")
MODEL = "claude-haiku-4-5-20251001"
TIMEOUT = 90


def child_env():
    env = {k: v for k, v in os.environ.items()
           if not (k.startswith("CLAUDE") or k.startswith("ANTHROPIC") or k == "AI_AGENT")}
    return env


def user(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def ctl(rid, **request):
    return {"type": "control_request", "request_id": rid, "request": request}


def _cap(v, n=600):
    if isinstance(v, str):
        return v if len(v) <= n else v[:n] + f"...[+{len(v) - n} chars]"
    if isinstance(v, list):
        return [_cap(x, n) for x in v]
    if isinstance(v, dict):
        return {k: _cap(x, n) for k, x in v.items()}
    return v


def trim_log(log):
    out, thinking = [], 0
    for rec in log:
        m = rec.get("msg")
        if isinstance(m, dict) and m.get("type") == "system" and m.get("subtype") == "thinking_tokens":
            thinking += 1
            continue
        if isinstance(m, dict) and m.get("type") == "system" and m.get("subtype") == "init":
            m = {k: v for k, v in m.items() if k not in ("tools", "mcp_servers", "skills", "messaging_socket_path")}
        if isinstance(m, dict) and m.get("type") == "rate_limit_event":
            m = {"type": "rate_limit_event", "status": (m.get("rate_limit_info") or {}).get("status")}
        if isinstance(m, dict):
            m = _cap(m)
        out.append({**rec, "msg": m} if "msg" in rec else rec)
    if thinking:
        out.append({"t": out[-1]["t"], "dir": "note", "msg": f"dropped {thinking} system/thinking_tokens lines"})
    return out


class Probe:
    def __init__(self, name, extra_args=(), timeout=TIMEOUT):
        self.name = name
        self.cwd = tempfile.mkdtemp(prefix="sc-")
        args = ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose", "--model", MODEL, *extra_args]
        self.t0 = time.monotonic()
        self.deadline = self.t0 + timeout
        self.log = []
        self.lines = []
        self.q = queue.Queue()
        self.log.append({"t": 0.0, "dir": "argv", "argv": args[1:]})
        self.p = subprocess.Popen(args, cwd=self.cwd, env=child_env(), stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        threading.Thread(target=self._read, args=(self.p.stdout, "out"), daemon=True).start()
        threading.Thread(target=self._read, args=(self.p.stderr, "err"), daemon=True).start()
        self.hung = False

    def now(self):
        return round(time.monotonic() - self.t0, 3)

    def _read(self, f, tag):
        for line in f:
            line = line.rstrip("\n")
            try:
                obj = json.loads(line)
            except Exception:
                obj = None
            rec = {"t": self.now(), "dir": tag, "msg": obj if obj is not None else line}
            self.log.append(rec)
            if obj is not None:
                self.lines.append(obj)
                self.q.put(obj)
        self.q.put(None if tag == "out" else {"_eof_err": True})

    def send(self, obj):
        self.log.append({"t": self.now(), "dir": "in", "msg": obj})
        try:
            self.p.stdin.write(json.dumps(obj) + "\n")
            self.p.stdin.flush()
        except BrokenPipeError:
            self.log.append({"t": self.now(), "dir": "note", "msg": "stdin broken pipe"})

    def wait(self, pred, limit=None):
        end = self.deadline if limit is None else min(self.deadline, time.monotonic() + limit)
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return self._timed_out(end)
            try:
                obj = self.q.get(timeout=left)
            except queue.Empty:
                return self._timed_out(end)
            if obj is None:
                return None
            if isinstance(obj, dict) and obj.get("_eof_err"):
                continue
            if pred(obj):
                return obj

    def _timed_out(self, end):
        self.log.append({"t": self.now(), "dir": "note", "msg": f"wait timed out at t={round(end - self.t0, 1)}s"})
        return None

    def wait_result(self, limit=None):
        return self.wait(lambda o: o.get("type") == "result", limit)

    def sleep(self, s):
        time.sleep(s)

    def close(self, grace=20):
        self.log.append({"t": self.now(), "dir": "note", "msg": "stdin closed"})
        try:
            self.p.stdin.close()
        except Exception:
            pass
        try:
            rc = self.p.wait(timeout=max(1, min(grace, self.deadline - time.monotonic() + grace)))
        except subprocess.TimeoutExpired:
            self.hung = True
            self.p.kill()
            rc = self.p.wait()
            self.log.append({"t": self.now(), "dir": "note", "msg": "KILLED on timeout"})
        time.sleep(0.2)
        self.log.append({"t": self.now(), "dir": "exit", "rc": rc})
        self.write()
        return rc

    def cost(self):
        return max([o.get("total_cost_usd") or 0 for o in self.lines if o.get("type") == "result"] or [0])

    def write(self):
        path = os.path.join(RUNS, self.name + ".jsonl")
        with open(path, "w") as f:
            for rec in trim_log(sorted(self.log, key=lambda r: r["t"])):
                f.write(json.dumps(rec) + "\n")
        print(f"{self.name}: rc={self.log[-1].get('rc')} hung={self.hung} cost={self.cost():.4f} -> {path}")


def case_a():
    p = Probe("A-baseline")
    p.send(user("Reply with exactly: ONE"))
    p.wait_result()
    p.send(user("Reply with exactly: TWO"))
    p.wait_result()
    p.close()


def case_b(cmd):
    safe = cmd.strip("/").replace(" ", "_").replace(":", "_") or "x"
    p = Probe("B-" + safe, timeout=60)
    p.send(user(cmd))
    r = p.wait_result(limit=40)
    if r is None:
        p.log.append({"t": p.now(), "dir": "note", "msg": "no result in 40s; sending follow-up"})
        p.send(user("Reply with exactly: FOLLOWUP"))
        r = p.wait_result(limit=15)
        if r is None:
            p.send(ctl("int-1", subtype="interrupt"))
            p.wait_result(limit=10)
    else:
        p.send(user("Reply with exactly: AFTER"))
        p.wait_result(limit=30)
    p.close()


def case_c_interrupt():
    p = Probe("C-interrupt")
    p.send(user("Write the numbers from 1 to 400, one per line, each followed by its English name."))
    p.wait(lambda o: o.get("type") == "assistant", limit=30)
    p.sleep(2)
    p.send(ctl("int-1", subtype="interrupt"))
    p.wait(lambda o: o.get("type") == "control_response", limit=15)
    p.wait_result(limit=20)
    p.send(user("Reply with exactly: AFTER"))
    p.wait_result(limit=30)
    p.close()


def case_c_interrupt_partial():
    p = Probe("C-interrupt-partial", extra_args=["--include-partial-messages"])
    p.send(user("Write the numbers from 1 to 400, one per line, each followed by its English name."))
    p.wait(lambda o: o.get("type") == "stream_event", limit=30)
    p.sleep(2)
    p.send(ctl("int-1", subtype="interrupt"))
    p.wait(lambda o: o.get("type") == "control_response", limit=15)
    p.wait_result(limit=20)
    p.send(user("Reply with exactly: AFTER"))
    p.wait_result(limit=30)
    p.close()


def case_c_set_model():
    p = Probe("C-set_model")
    p.send(user("Reply with exactly: ONE"))
    p.wait_result()
    p.send(ctl("sm-1", subtype="set_model", model="claude-sonnet-4-5"))
    p.wait(lambda o: o.get("type") == "control_response", limit=15)
    p.send(user("Reply with exactly: TWO"))
    p.wait_result()
    p.send(ctl("sm-2", subtype="set_model", model="not-a-real-model"))
    p.wait(lambda o: o.get("type") == "control_response", limit=15)
    p.close()


def case_c_set_permission_mode():
    p = Probe("C-set_permission_mode", extra_args=["--permission-prompts", "host"])
    p.send(ctl("pm-0", subtype="set_permission_mode", mode="nonsense"))
    p.wait(lambda o: o.get("type") == "control_response", limit=15)
    p.send(ctl("pm-1", subtype="set_permission_mode", mode="bypassPermissions"))
    resp = p.wait(lambda o: o.get("type") == "control_response", limit=15)
    if resp and resp.get("response", {}).get("subtype") == "error":
        p.send(ctl("pm-2", subtype="set_permission_mode", mode="acceptEdits"))
        p.wait(lambda o: o.get("type") == "control_response", limit=15)
    p.send(user("Use the Write tool to create the file probe-mode.txt containing the word hi. Then reply DONE."))
    answer_prompts(p, [])
    p.log.append({"t": p.now(), "dir": "note", "msg": "scratch files: " + ",".join(sorted(os.listdir(p.cwd)))})
    p.close()


def answer_prompts(p, decisions):
    decisions = list(decisions)
    while True:
        o = p.wait(lambda o: o.get("type") == "result" or
                   (o.get("type") == "control_request" and o.get("request", {}).get("subtype") == "can_use_tool"))
        if o is None or o.get("type") == "result":
            return o
        req = o["request"]
        d = decisions.pop(0) if decisions else "deny"
        if d == "allow":
            body = {"behavior": "allow", "updatedInput": req.get("input", {})}
        else:
            body = {"behavior": "deny", "message": "Denied by probe host."}
        p.send({"type": "control_response",
                "response": {"subtype": "success", "request_id": o["request_id"], "response": body}})


def case_d():
    p = Probe("D-permission-host", extra_args=["--permission-prompts", "host"])
    p.send(user("Use the Bash tool to run exactly: echo probe-allow. Reply with its output."))
    answer_prompts(p, ["allow"])
    p.send(user("Use the Bash tool to run exactly: echo probe-deny. Reply with its output, or say DENIED if it was refused."))
    answer_prompts(p, ["deny"])
    p.close()


def case_e():
    p = Probe("E-midturn-input")
    p.send(user("Write the numbers from 1 to 150, one per line, each followed by its English name."))
    p.wait(lambda o: o.get("type") == "system" and o.get("subtype") == "init", limit=30)
    p.sleep(1.5)
    p.send(user("Second message: reply with exactly: SECOND"))
    p.wait_result()
    p.wait_result(limit=40)
    p.close()


def case_f():
    p = Probe("F-replay-partial", extra_args=["--replay-user-messages", "--include-partial-messages"])
    p.send(user("Reply with exactly: ONE"))
    p.wait_result()
    p.send(user("/cost"))
    p.wait_result(limit=20)
    p.close()




def case_b_stateful():
    p = Probe("B-compact-after-turn-and-model-switch")
    p.send(user("Reply with exactly: ONE"))
    p.wait_result()
    p.send(user("/compact"))
    p.wait_result(limit=60)
    p.send(user("/model sonnet"))
    p.wait_result(limit=15)
    p.send(user("Reply with exactly: TWO"))
    p.wait_result(limit=30)
    p.close()




def case_d_write(name="D-permission-host-write", args=("--permission-prompts", "host")):
    p = Probe(name, extra_args=args)
    p.send(user("Use the Write tool to create the file probe-allow.txt containing the word hi. Then reply DONE."))
    answer_prompts(p, ["allow"])
    p.send(user("Use the Write tool to create the file probe-deny.txt containing the word hi. Reply DONE, or DENIED if it was refused. Do not retry."))
    answer_prompts(p, ["deny"])
    p.log.append({"t": p.now(), "dir": "note", "msg": "scratch files: " + ",".join(sorted(os.listdir(p.cwd)))})
    p.close()


def case_e_tool_allowed():
    p = Probe("E-midturn-input-tool-allowed", extra_args=["--permission-prompts", "host", "--permission-prompt-tool", "stdio",
                                                          "--replay-user-messages"])
    p.send(user("Do these steps in order. Step 1: use the Bash tool to run exactly: sleep 6; echo step1. "
                "Step 2: use the Write tool to create step2.txt containing step1's output. Step 3: reply FIRST-DONE."))
    p.wait(lambda o: o.get("type") == "assistant" and any(c.get("type") == "tool_use" for c in o["message"].get("content", [])), limit=30)
    p.sleep(1)
    p.send(user("Second message: reply with exactly: SECOND"))
    answer_prompts(p, ["allow"] * 6)
    p.wait_result(limit=40)
    p.log.append({"t": p.now(), "dir": "note", "msg": "scratch files: " + ",".join(sorted(os.listdir(p.cwd)))})
    p.close()


def case_e_textonly():
    p = Probe("E-midturn-input-textonly", extra_args=["--replay-user-messages", "--tools", ""])
    p.send(user("Without using any tools, write the numbers from 1 to 150 inline in the reply, one per line, each followed by its English name."))
    p.wait(lambda o: o.get("type") == "assistant", limit=30)
    p.send(user("Second message: reply with exactly: SECOND"))
    p.wait_result()
    p.wait_result(limit=40)
    p.close()


CASES = {
    "A": [case_a],
    "B": [lambda c=c: case_b(c) for c in ["/context", "/cost", "/usage", "/model", "/model haiku", "/help",
                                            "/compact", "/clear", "/config", "/status",
                                            "/anthropic-skills:docs"]],
    "B2": [case_b_stateful],
    "C1": [case_c_interrupt],
    "C2": [case_c_interrupt_partial],
    "C3": [case_c_set_model],
    "C4": [case_c_set_permission_mode],
    "D": [case_d],
    "D2": [case_d_write],
    "D3": [lambda: case_d_write("D-permission-stdio-write", ("--permission-prompts", "host", "--permission-prompt-tool", "stdio"))],
    "E": [case_e],
    "E2": [case_e_textonly],
    "E3": [case_e_tool_allowed],
    "F": [case_f],
}


if __name__ == "__main__":
    os.makedirs(RUNS, exist_ok=True)
    for key in sys.argv[1:] or list(CASES):
        if key.startswith("B:"):
            case_b(key[2:])
            continue
        for fn in CASES[key]:
            fn()

