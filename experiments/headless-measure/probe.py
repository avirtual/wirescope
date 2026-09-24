import glob, hashlib, re, importlib.util, json, os, select, signal, subprocess, sys, tempfile, threading, time, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("sr_probe", os.path.join(HERE, "..", "stream-resume", "probe.py"))
sr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sr)
t3 = sr.t3
user, ctl, child_env, trim_log, transcript, tail = sr.user, sr.ctl, sr.child_env, sr.trim_log, sr.transcript, sr.tail

RUNS = os.path.join(HERE, "runs")
MODEL = sr.MODEL
TIMEOUT = 150
PERM = sr.PERM
HOME = os.path.expanduser("~")
GROUPS = []
SLEEP_PROMPT = "Use the Bash tool to run exactly this command: sleep 20; echo X. Then reply with the output."


def scratch(prefix="hm-"):
    return os.path.realpath(tempfile.mkdtemp(prefix=prefix, dir="/tmp"))


SIG = re.compile(r'(\\*"signature\\*": \\*")[A-Za-z0-9+/=]+')


def scrub(v):
    if isinstance(v, str):
        return SIG.sub(r"\1SIG", v.replace(HOME, "~").replace(os.path.basename(HOME), "USER"))
    if isinstance(v, list):
        return [scrub(x) for x in v]
    if isinstance(v, dict):
        return {k: "SIG" if k == "signature" else scrub(x) for k, x in v.items()}
    return v


def file_facts(path):
    if not path or not os.path.exists(path):
        return {"path": path, "exists": False}
    with open(path, "rb") as f:
        data = f.read()
    lines = data.splitlines()
    st = os.stat(path)
    return {"path": path, "exists": True, "inode": st.st_ino, "size": st.st_size, "lines": len(lines),
            "sha_first_lines": [hashlib.sha1(l).hexdigest()[:10] for l in lines[:3]],
            "sha_whole": hashlib.sha1(data).hexdigest()[:10]}


def project_files(cwd):
    d = os.path.join(HOME, ".claude", "projects", cwd.replace("/", "-").replace("_", "-").replace(".", "-"))
    if not os.path.isdir(d):
        return {"dir": d, "files": None}
    return {"dir": d, "files": sorted((n, os.path.getsize(os.path.join(d, n))) for n in os.listdir(d))}


def jlines(path):
    out = []
    if not path or not os.path.exists(path):
        return out
    for l in open(path):
        try:
            o = json.loads(l)
        except Exception:
            continue
        c = (o.get("message") or {}).get("content")
        if isinstance(c, list):
            c = [{"type": x.get("type"), "text": (x.get("text") or x.get("content") or json.dumps(x.get("input")))
                  if not isinstance(x.get("content"), list) else json.dumps(x.get("content"))} for x in c]
        out.append({"type": o.get("type"), "subtype": o.get("subtype"), "uuid": (o.get("uuid") or "")[:8],
                    "parent": (o.get("parentUuid") or "")[:8], "ts": o.get("timestamp"),
                    "content": json.dumps(c)[:240] if c is not None else json.dumps(o.get("attachment"))[:240]})
    return out


def sleeps():
    ps = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,command="], capture_output=True, text=True).stdout
    return [l.strip() for l in ps.splitlines() if "sleep 20" in l and "ps -A" not in l]


class Probe(sr.Probe):
    def __init__(self, name, cwd, extra_args=(), timeout=TIMEOUT, auto_allow=True, model=MODEL):
        self.name, self.cwd, self.auto_allow = name, cwd, auto_allow
        args = ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose", "--model", model, *extra_args]
        self.t0 = time.monotonic()
        self.deadline = self.t0 + timeout
        self.log, self.lines = [], []
        self.q = t3.queue.Queue()
        self.hung = False
        self.stop_out = threading.Event()
        self.log.append({"t": 0.0, "wall": time.time(), "dir": "argv", "argv": args[1:], "cwd": cwd})
        self.p = subprocess.Popen(args, cwd=cwd, env=child_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, start_new_session=True)
        self.pgid = self.p.pid
        GROUPS.append(self.pgid)
        threading.Thread(target=self._pump, args=(self.p.stdout.fileno(), "out", self.stop_out), daemon=True).start()
        threading.Thread(target=self._pump, args=(self.p.stderr.fileno(), "err", threading.Event()), daemon=True).start()
        threading.Thread(target=self._watchdog, args=(timeout + 30,), daemon=True).start()

    def _watchdog(self, limit):
        end = self.t0 + limit
        while self.p.poll() is None and time.monotonic() < end:
            time.sleep(0.5)
        if self.p.poll() is None:
            self.log.append({"t": self.now(), "dir": "note", "msg": f"HARD TIMEOUT {limit}s: killpg"})
            self.hung = True
            killpg(self.pgid)

    def _pump(self, fd, tag, stop):
        buf = b""
        while not stop.is_set():
            r, _, _ = select.select([fd], [], [], 0.2)
            if not r:
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                self._line(line.decode("utf-8", "replace"), tag)
        self.q.put(None if tag == "out" else {"_eof_err": True})

    def _line(self, line, tag):
        try:
            obj = json.loads(line)
        except Exception:
            obj = None
        self.log.append({"t": self.now(), "wall": round(time.time(), 3), "dir": tag, "msg": obj if obj is not None else line})
        if obj is not None:
            self.lines.append(obj)
            self.q.put(obj)

    def send(self, obj):
        self.log.append({"t": self.now(), "dir": "in", "msg": obj})
        try:
            self.p.stdin.write((json.dumps(obj) + "\n").encode())
            self.p.stdin.flush()
        except (BrokenPipeError, ValueError):
            self.log.append({"t": self.now(), "dir": "note", "msg": "stdin broken pipe"})

    def close_stdin(self):
        self.note("stdin closed")
        try:
            self.p.stdin.close()
        except Exception:
            pass

    def close_stdout(self):
        self.note("stdout read end closed")
        self.stop_out.set()
        time.sleep(0.3)
        try:
            self.p.stdout.close()
        except Exception:
            pass

    def wait_exit(self, limit):
        try:
            rc = self.p.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            self.note(f"no exit within {limit}s")
            return None
        self.log.append({"t": self.now(), "dir": "exit", "rc": rc})
        return rc

    def tool_started(self, limit=60):
        return self.wait(lambda o: o.get("type") == "assistant" and any(
            c.get("type") == "tool_use" for c in o["message"].get("content", [])), limit=limit)

    def write(self):
        path = os.path.join(RUNS, self.name + ".jsonl")
        with open(path, "w") as f:
            for rec in trim_log(sorted(self.log, key=lambda r: r["t"])):
                f.write(json.dumps(scrub(rec)) + "\n")
        print(f"{self.name}: rc={self.p.poll()} hung={self.hung} cost={self.cost():.4f} sid={self.sid()}", flush=True)


def killpg(pgid):
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def init_ids(p):
    return [o.get("session_id") for o in p.lines if o.get("type") == "system" and o.get("subtype") == "init"]


def m1_m2_m3():
    cwd = scratch()
    U = str(uuid.uuid4())
    p1 = Probe("M2-M1-p1", cwd, ["--session-id", U])
    p1.send(user("Remember the word MAGENTA. Reply OK."))
    p1.wait_result()
    p1.close()
    path = transcript(U)
    before = file_facts(path)
    p1.note({"M2": {"U": U, "init_ids": init_ids(p1), "init_equals_U": init_ids(p1) == [U] * len(init_ids(p1)),
                    "J": path, "J_named_U": bool(path) and os.path.basename(path) == U + ".jsonl"},
             "project_files": project_files(cwd), "J_facts": before, "J_tail": tail(path, 4)})
    p1.write()
    p2 = Probe("M1-M3-p2", cwd, ["--resume", U])
    p2.note("M3: idle 10s before any input")
    p2.drain(10)
    pre = [o for o in p2.lines]
    p2.note({"M3_lines_before_send": len(pre)})
    p2.send(user("What word did I ask you to remember?"))
    p2.wait_result()
    after_send = []
    seen_send = False
    for r in p2.log:
        if r.get("dir") == "in":
            seen_send = True
            continue
        if seen_send and r.get("dir") == "out":
            m = r["msg"]
            after_send.append({"t": r["t"], "type": m.get("type") if isinstance(m, dict) else "raw",
                               "subtype": m.get("subtype") if isinstance(m, dict) else None})
            if isinstance(m, dict) and m.get("type") == "assistant":
                break
    p2.close()
    after = file_facts(path)
    p2.note({"M1": {"init_ids": init_ids(p2), "same_id": init_ids(p2)[:1] == [U], "answer": p2.result_text(),
                    "J_before": before, "J_after": after,
                    "same_inode": before.get("inode") == after.get("inode"),
                    "prefix_preserved": before.get("sha_first_lines") == after.get("sha_first_lines")},
             "M3_between_send_and_first_assistant": after_send,
             "project_files": project_files(cwd), "J_tail": tail(path, 6)})
    p2.write()


def m11(variant):
    cwd = scratch()
    U = str(uuid.uuid4())
    p0 = Probe(f"M11{variant}-p0", cwd, ["--session-id", U])
    p0.send(user("My codeword is ALPHA-1. Reply with exactly: NOTED"))
    p0.wait_result()
    p0.close()
    path = transcript(U)
    n0 = len(jlines(path))
    a = Probe(f"M11{variant}-A", cwd, ["--resume", U])
    if variant == "b":
        a.send(user("Second codeword BRAVO-2 (from A). Reply with exactly: NOTED"))
        a.wait_result()
    else:
        a.drain(3)
    n1 = len(jlines(path))
    b = Probe(f"M11{variant}-B", cwd, ["--resume", U])
    b.send(user("Codeword from B is TEAL-3. Reply with exactly: NOTED"))
    b.wait_result()
    b.close()
    n2 = len(jlines(path))
    a.send(user("List every message I have sent you in this conversation, verbatim, one per line. Did I ever mention TEAL-3? Then stop."))
    a.wait_result()
    a.close()
    js = jlines(path)
    a.note({"M11": {"variant": variant, "U": U, "A_init_ids": init_ids(a), "B_init_ids": init_ids(b),
                    "A_answer": a.result_text(), "B_answer": b.result_text(),
                    "B_stderr": [r["msg"] for r in b.log if r.get("dir") == "err"][:5],
                    "A_stderr": [r["msg"] for r in a.log if r.get("dir") == "err"][:5],
                    "J_lines_after_p0": n0, "after_A_start": n1, "after_B": n2, "final": len(js)},
            "project_files": project_files(cwd), "J_from_p0_end": js[n0:]})
    a.write()
    c = Probe(f"M11{variant}-C-later", cwd, ["--resume", U])
    c.send(user("List every message I have sent you in this conversation, verbatim, one per line. Then stop."))
    c.wait_result()
    c.close()
    c.note({"M11_later_resume": {"init_ids": init_ids(c), "answer": c.result_text()}, "J_new_lines": jlines(path)[len(js):]})
    c.write()


def midtool(name, cwd, extra=()):
    p = Probe(name, cwd, [*PERM, *extra])
    p.send(user(SLEEP_PROMPT))
    tu = p.tool_started()
    t_tool = p.now()
    p.note({"tool_use_seen_at": t_tool, "tool_seen": bool(tu)})
    p.drain(5)
    p.note({"sleep_procs_before": sleeps()})
    return p, t_tool


def m7():
    cwd = scratch()
    p, _ = midtool("M7-p1", cwd)
    sid = p.sid()
    path = transcript(sid)
    jb = file_facts(path)
    t = p.now()
    p.note("SIGKILL")
    p.p.send_signal(signal.SIGKILL)
    rc = p.wait_exit(10)
    time.sleep(0.5)
    orphans = sleeps()
    p.note({"rc": rc, "exit_after_s": round(p.now() - t, 3), "sleep_procs_after": orphans,
            "J_before_kill": jb, "J_after_kill": file_facts(path), "J_tail": tail(path, 4)})
    p.write()
    for l in orphans:
        try:
            os.kill(int(l.split()[0]), signal.SIGKILL)
        except Exception:
            pass
    killpg(p.pgid)
    n0 = len(jlines(path))
    p2 = Probe("M7-p2", cwd, ["--resume", sid, *PERM])
    p2.drain(3)
    p2.send(user("continue"))
    p2.wait_result(limit=90)
    p2.close()
    tools = [c for o in p2.lines if o.get("type") == "assistant" for c in o["message"].get("content", []) if c.get("type") == "tool_use"]
    p2.note({"M7_resume": {"init_ids": init_ids(p2), "answer": p2.result_text(), "tool_uses_on_resume": tools,
                           "sleep_procs": sleeps()}, "project_files": project_files(cwd), "J_new_lines": jlines(path)[n0:]})
    p2.write()


def m8():
    cwd = scratch()
    p, _ = midtool("M8", cwd)
    sid = p.sid()
    path = transcript(sid)
    jb = file_facts(path)
    t = p.now()
    p.note("SIGTERM")
    p.p.send_signal(signal.SIGTERM)
    rc = p.wait_exit(20)
    dt = round(p.now() - t, 3)
    time.sleep(0.5)
    orphans = sleeps()
    time.sleep(1)
    p.note({"rc": rc, "exit_after_s": dt, "sleep_procs_after": orphans, "sleep_procs_after_1.5s": sleeps(),
            "J_before": jb, "J_after": file_facts(path), "J_tail": tail(path, 5), "project_files": project_files(cwd)})
    p.write()
    for l in orphans:
        try:
            os.kill(int(l.split()[0]), signal.SIGKILL)
        except Exception:
            pass
    killpg(p.pgid)


def m9(variant):
    cwd = scratch()
    p, _ = midtool(f"M9{variant}", cwd)
    sid = p.sid()
    path = transcript(sid)
    jb = file_facts(path)
    t = p.now()
    p.close_stdin()
    if variant == "b":
        p.close_stdout()
    res = None
    if variant != "b":
        res = p.wait_result(limit=60)
    rc = p.wait_exit(60)
    dt = round(p.now() - t, 3)
    p.note({"variant": variant, "result_after_eof": (res or {}).get("subtype"), "result_text": (res or {}).get("result"),
            "rc": rc, "exit_after_s": dt, "sleep_procs_after": sleeps(),
            "J_before": jb, "J_after": file_facts(path), "J_tail": tail(path, 5),
            "J_last_lines": jlines(path)[-5:], "project_files": project_files(cwd)})
    p.write()
    killpg(p.pgid)


HOOK = r'''import json, sys, os
name = sys.argv[1]
data = sys.stdin.read()
try:
    obj = json.loads(data)
except Exception:
    obj = data
with open(os.environ.get("M12_MARKER", "MARKER"), "a") as f:
    f.write(json.dumps({"hook": name, "stdin": obj}) + "\n")
if name == "UserPromptSubmit":
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "NONCE-7"}}))
elif name == "PreToolUse" and isinstance(obj, dict) and (obj.get("tool_input") or {}).get("command", "").strip() == "false":
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": "M12 hook denies false"}}))
elif name == "statusLine":
    print("M12-STATUS")
'''


def m12():
    cwd = scratch()
    hdir = scratch("hm-hooks-")
    marker = os.path.join(hdir, "marker.jsonl")
    hook = os.path.join(hdir, "hook.py")
    open(hook, "w").write(HOOK.replace('"MARKER"', json.dumps(marker)))

    def cmd(n):
        return {"type": "command", "command": f"python3 {hook} {n}"}
    settings = {"hooks": {n: [{"matcher": "*", "hooks": [cmd(n)]}] if n in ("PreToolUse", "PostToolUse") else [{"hooks": [cmd(n)]}]
                          for n in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Notification")},
                "statusLine": {"type": "command", "command": f"python3 {hook} statusLine"}}
    sfile = os.path.join(hdir, "settings.json")
    json.dump(settings, open(sfile, "w"))
    p = Probe("M12-p1", cwd, ["--settings", sfile, *PERM])
    turns = ["Reply with exactly: OK",
             "What is NONCE? If any context you were given mentions a NONCE value, quote it exactly; otherwise say NONE.",
             "Use the Bash tool to run exactly: false. Then use the Bash tool to run exactly: echo post. Then report what happened to each.",
             "/clear",
             "Reply with exactly: AFTER-CLEAR",
             "/compact"]
    marks = []
    for tx in turns:
        p.send(user(tx))
        p.wait_result(limit=90)
        marks.append(len(open(marker).readlines()) if os.path.exists(marker) else 0)
    sid_last = init_ids(p)[-1] if init_ids(p) else None
    p.close()
    p2 = Probe("M12-p2-resume", cwd, ["--resume", sid_last, "--settings", sfile, *PERM])
    p2.send(user("Reply with exactly: RESUMED"))
    p2.wait_result()
    p2.close()
    recs = [json.loads(l) for l in open(marker)] if os.path.exists(marker) else []
    summary = [{"hook": r["hook"], "source": (r["stdin"] or {}).get("source") if isinstance(r["stdin"], dict) else None,
                "prompt": ((r["stdin"] or {}).get("prompt") or "")[:40] if isinstance(r["stdin"], dict) else None,
                "tool": ((r["stdin"] or {}).get("tool_input") or {}).get("command") if isinstance(r["stdin"], dict) else None}
               for r in recs]
    results = [(o.get("subtype"), (o.get("result") or "")[:200]) for o in p.lines if o.get("type") == "result"]
    p.note({"M12": {"marker_counts_after_each_turn": list(zip(turns, marks)), "marker_summary": summary,
                    "results": results, "init_ids": init_ids(p), "resume_init_ids": init_ids(p2),
                    "resume_result": p2.result_text(), "settings": settings}})
    p.write()
    with open(os.path.join(RUNS, "M12-marker.jsonl"), "w") as f:
        for r in recs:
            f.write(json.dumps(scrub(r)) + "\n")


def m13():
    cwd = scratch()
    xdir = scratch("hm-x-")
    secret = os.path.join(xdir, "secret.txt")
    open(secret, "w").write("PLUM\n")
    p = Probe("M13", cwd, PERM)
    p.send(user(f"@{secret} what is the word?"))
    p.wait_result()
    p.close()
    sid = p.sid()
    path = transcript(sid)
    tools = [c for o in p.lines if o.get("type") == "assistant" for c in o["message"].get("content", []) if c.get("type") == "tool_use"]
    perms = [o for o in p.lines if o.get("type") == "control_request"]
    raw = [json.loads(l) for l in open(path)] if path else []
    att = [{k: o.get(k) for k in ("type", "attachment")} for o in raw if o.get("type") == "attachment" or "attachment" in o]
    p.note({"M13": {"answer": p.result_text(), "tool_uses": tools, "can_use_tool": perms, "attachment_records": att[:6],
                    "J_types": [o.get("type") for o in raw]}, "J_tail": tail(path, 4), "project_files": project_files(cwd)})
    p.write()


CASES = {"m123": [m1_m2_m3], "m11": [lambda: m11("a"), lambda: m11("b")], "m9": [lambda: m9("a"), lambda: m9("b")],
         "m12": [m12], "m13": [m13], "m7": [m7], "m8": [m8]}


def rescrub():
    for f in glob.glob(os.path.join(RUNS, "*.jsonl")):
        recs = [scrub(json.loads(l)) for l in open(f)]
        with open(f, "w") as out:
            for r in recs:
                out.write(json.dumps(r) + "\n")


if __name__ == "__main__":
    os.makedirs(RUNS, exist_ok=True)
    if sys.argv[1:] == ["rescrub"]:
        rescrub()
        sys.exit(0)
    try:
        for key in sys.argv[1:] or list(CASES):
            for fn in CASES[key]:
                fn()
    finally:
        for g in GROUPS:
            killpg(g)
