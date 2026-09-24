import glob, json, os, signal, subprocess, sys, tempfile, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "stream-control"))
import probe as t3
from probe import user, ctl, child_env, trim_log

RUNS = os.path.join(HERE, "runs")
MODEL = t3.MODEL
TIMEOUT = 120
PERM = ["--permission-prompts", "host", "--permission-prompt-tool", "stdio"]
ASK = "What was the first message I sent you in this conversation? Quote it exactly, then stop."
LIVE = []


def scratch():
    return os.path.realpath(tempfile.mkdtemp(prefix="sr-", dir="/tmp"))


def transcript(sid):
    hits = glob.glob(os.path.expanduser(f"~/.claude/projects/*/{sid}.jsonl"))
    return hits[0] if hits else None


def tail(path, n=3, cap=400):
    if not path or not os.path.exists(path):
        return {"path": path, "exists": False}
    with open(path) as f:
        lines = f.readlines()
    out = []
    for l in lines[-n:]:
        try:
            o = json.loads(l)
            out.append({k: o.get(k) for k in ("type", "subtype", "uuid", "parentUuid", "sessionId") if k in o} |
                       {"content": json.dumps((o.get("message") or {}).get("content"))[:cap]})
        except Exception:
            out.append(l[:cap])
    st = os.stat(path)
    return {"path": path, "exists": True, "lines": len(lines), "size": st.st_size, "mtime": st.st_mtime, "tail": out}


class Probe(t3.Probe):
    def __init__(self, name, cwd, extra_args=(), timeout=TIMEOUT, auto_allow=True):
        self.name = name
        self.cwd = cwd
        self.auto_allow = auto_allow
        args = ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose", "--model", MODEL, *extra_args]
        self.t0 = time.monotonic()
        self.deadline = self.t0 + timeout
        self.log, self.lines = [], []
        self.q = t3.queue.Queue()
        self.hung = False
        self.log.append({"t": 0.0, "wall": time.time(), "dir": "argv", "argv": args[1:], "cwd": cwd})
        self.p = subprocess.Popen(args, cwd=cwd, env=child_env(), stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
        LIVE.append(self.p)
        threading.Thread(target=self._read, args=(self.p.stdout, "out"), daemon=True).start()
        threading.Thread(target=self._read, args=(self.p.stderr, "err"), daemon=True).start()

    def note(self, msg):
        self.log.append({"t": self.now(), "dir": "note", "msg": msg})

    def _read(self, f, tag):
        for line in f:
            line = line.rstrip("\n")
            try:
                obj = json.loads(line)
            except Exception:
                obj = None
            self.log.append({"t": self.now(), "wall": round(time.time(), 3), "dir": tag,
                             "msg": obj if obj is not None else line})
            if obj is not None:
                self.lines.append(obj)
                self.q.put(obj)
        self.q.put(None if tag == "out" else {"_eof_err": True})

    def wait(self, pred, limit=None):
        def p2(o):
            if (self.auto_allow and o.get("type") == "control_request"
                    and o.get("request", {}).get("subtype") == "can_use_tool"):
                self.send({"type": "control_response", "response": {
                    "subtype": "success", "request_id": o["request_id"],
                    "response": {"behavior": "allow", "updatedInput": o["request"].get("input", {})}}})
            return pred(o)
        return super().wait(p2, limit)

    def drain(self, s):
        return self.wait(lambda o: False, limit=s)

    def sid(self):
        ids = [o.get("session_id") for o in self.lines if o.get("type") == "system" and o.get("subtype") == "init"]
        return ids[0] if ids else None

    def result_text(self):
        rs = [o for o in self.lines if o.get("type") == "result"]
        return rs[-1].get("result") if rs else None

    def signal(self, sig, grace=15):
        self.note(f"sending {signal.Signals(sig).name} to pid {self.p.pid}")
        self.p.send_signal(sig)
        try:
            rc = self.p.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            self.hung = True
            self.p.kill()
            rc = self.p.wait()
            self.note("KILLED: did not exit within grace")
        time.sleep(0.3)
        self.log.append({"t": self.now(), "dir": "exit", "rc": rc})
        self.write()
        return rc

    def write(self):
        path = os.path.join(RUNS, self.name + ".jsonl")
        with open(path, "w") as f:
            for rec in trim_log(sorted(self.log, key=lambda r: r["t"])):
                f.write(json.dumps(rec) + "\n")
        print(f"{self.name}: rc={self.log[-1].get('rc')} hung={self.hung} cost={self.cost():.4f} "
              f"sid={self.sid()} -> {path}", flush=True)


def resume(name, cwd, sid, extra=(), idle=6, ask=ASK, **kw):
    p = Probe(name, cwd, ["--resume", sid, *extra], **kw)
    p.note(f"idle {idle}s before any input, to see what is emitted at start")
    p.drain(idle)
    p.send(user(ask))
    p.wait_result(limit=60)
    return p


def facts(p, label):
    p.note({"label": label, "init_session_ids": [o.get("session_id") for o in p.lines if o.get("subtype") == "init"],
            "result_session_ids": [o.get("session_id") for o in p.lines if o.get("type") == "result"],
            "answer": p.result_text()})


def first_turn(name, cwd, word, extra=(), **kw):
    p = Probe(name, cwd, extra, **kw)
    p.send(user(f"My codeword is {word}. Reply with exactly: NOTED"))
    p.wait_result()
    return p


def case1():
    cwd = scratch()
    p1 = first_turn("1-clean-p1", cwd, "PELICAN-71")
    sid = p1.sid()
    p1.close()
    p1.note({"transcript": tail(transcript(sid))})
    p1.write()
    p2 = resume("1-clean-p2", cwd, sid)
    facts(p2, "resume after clean exit")
    p2.note({"transcript": tail(transcript(sid))})
    p2.close()


def case2():
    cwd = scratch()
    p1 = first_turn("2-fork-p1", cwd, "HERON-52")
    sid = p1.sid()
    p1.close()
    before = tail(transcript(sid))
    p2 = resume("2-fork-p2", cwd, sid, ["--fork-session"],
                ask="Remember a second codeword FORKONLY-9. " + ASK)
    facts(p2, "fork")
    new = p2.sid()
    p2.close()
    p2.note({"orig_before_fork": before, "orig_after_fork": tail(transcript(sid)), "fork_file": tail(transcript(new))})
    p2.write()
    p3 = resume("2-fork-p3-orig", cwd, sid,
                ask="List every message I have sent you in this conversation, verbatim, then stop. Did I ever mention FORKONLY-9?")
    facts(p3, "original after fork")
    p3.close()


FILLER = " ".join(f"Line {i}: the quick brown fox jumps over the lazy dog near the river bank." for i in range(400))


def usage_in(o):
    u = o.get("usage") or {}
    return {k: u.get(k) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")}


def case3():
    cwd = scratch()
    p1 = Probe("3-compact-p1", cwd)
    p1.send(user(f"My codeword is OSPREY-33. Here is some filler text to ignore: {FILLER} Reply with exactly: NOTED"))
    p1.wait_result()
    p1.send(user("Reply with exactly: TWO"))
    r2 = p1.wait_result()
    p1.note({"turn2_usage": usage_in(r2 or {})})
    p1.send(user("/compact"))
    p1.wait_result(limit=90)
    sid = p1.sid()
    p1.close()
    p1.note({"transcript": tail(transcript(sid))})
    p1.write()
    p2 = resume("3-compact-p2", cwd, sid,
                ask="What was the first message I sent you in this conversation, and what codeword did I give you? Quote exactly what you can see, then stop.")
    r = [o for o in p2.lines if o.get("type") == "result"]
    p2.note({"resume_turn1_usage": usage_in(r[-1]) if r else None})
    facts(p2, "resume after compact")
    p2.close()


def case4():
    cwd = scratch()
    p1 = first_turn("4-clear-p1", cwd, "EGRET-14")
    sid = p1.sid()
    p1.send(user("/clear"))
    p1.wait_result(limit=30)
    resets = [o for o in p1.lines if o.get("type") == "conversation_reset"]
    new = resets[0]["new_conversation_id"] if resets else None
    p1.close()
    p1.note({"old": sid, "new": new, "old_file": tail(transcript(sid)), "new_file": tail(transcript(new)) if new else None})
    p1.write()
    p2 = resume("4-clear-p2-old", cwd, sid)
    facts(p2, "resume OLD id after clear")
    p2.close()
    if new:
        p3 = resume("4-clear-p3-new", cwd, new)
        facts(p3, "resume NEW id after clear")
        p3.close()


def case4b():
    cwd = scratch()
    p1 = first_turn("4b-clear-turn-p1", cwd, "EGRET-15")
    sid = p1.sid()
    p1.send(user("/clear"))
    p1.wait_result(limit=30)
    resets = [o for o in p1.lines if o.get("type") == "conversation_reset"]
    new = resets[0]["new_conversation_id"] if resets else None
    p1.send(user("My post-clear codeword is TERN-88. Reply with exactly: NOTED"))
    p1.wait_result()
    p1.close()
    p1.note({"old": sid, "new": new, "old_file": tail(transcript(sid)), "new_file": tail(transcript(new)) if new else None})
    p1.write()
    if new:
        p2 = resume("4b-clear-turn-p2-new", cwd, new,
                    ask="List every message I have sent you in this conversation, verbatim, then stop. Did I ever mention EGRET-15?")
        facts(p2, "resume NEW id after clear plus one turn")
        p2.close()
    p3 = resume("4b-clear-turn-p3-old", cwd, sid,
                ask="List every message I have sent you in this conversation, verbatim, then stop. Did I ever mention TERN-88?")
    facts(p3, "resume OLD id after clear plus one turn")
    p3.close()


def case4c(cwd, sid):
    p = resume("4c-clear-postinit-id", cwd, sid,
               ask="List every message I have sent you in this conversation, verbatim, then stop. Did I ever mention EGRET-15?")
    facts(p, "resume the post-clear init session_id")
    p.close()


def case5(sig, tag):
    cwd = scratch()
    p1 = Probe(f"5-{tag}-p1", cwd, PERM, auto_allow=False)
    p1.send(user(f"My codeword is PLOVER-{tag}. Reply with exactly: NOTED"))
    p1.wait_result()
    sid = p1.sid()
    p1.send(user("Use the Write tool to create the file killme.txt containing the word hi. Then reply DONE."))
    req = p1.wait(lambda o: o.get("type") == "control_request" and o.get("request", {}).get("subtype") == "can_use_tool", limit=60)
    p1.note({"pending_request": bool(req), "transcript_before_kill": tail(transcript(sid))})
    p1.drain(2)
    p1.signal(sig)
    p1.note({"transcript_after_kill": tail(transcript(sid), n=4), "scratch": sorted(os.listdir(cwd))})
    p1.write()
    p2 = Probe(f"5-{tag}-p2", cwd, ["--resume", sid, *PERM])
    p2.note("idle 8s before any input")
    p2.drain(8)
    p2.send(user("What was the first message I sent you in this conversation, and what was the last thing I asked you to do? Did it happen? Quote exactly, then stop."))
    p2.wait_result(limit=60)
    p2.note({"scratch": sorted(os.listdir(cwd)), "transcript": tail(transcript(sid), n=4)})
    facts(p2, f"resume after {tag}")
    p2.close()


def case6():
    cwd = scratch()
    p = first_turn("6-transcript", cwd, "AVOCET-6")
    sid = p.sid()
    path = transcript(sid)
    p.drain(2)
    lsof = subprocess.run(["lsof", "-p", str(p.p.pid)], capture_output=True, text=True).stdout
    p.note({"idle_lsof_jsonl": [l for l in lsof.splitlines() if ".jsonl" in l or ".claude" in l][:20],
            "idle_lsof_count": len(lsof.splitlines())})
    samples, stop = [], threading.Event()

    def watch():
        last = None
        while not stop.is_set():
            try:
                st = os.stat(path)
                cur = (st.st_size, st.st_mtime)
            except Exception:
                cur = None
            if cur != last:
                samples.append({"t": p.now(), "wall": round(time.time(), 3), "size": cur and cur[0], "mtime": cur and cur[1]})
                last = cur
            time.sleep(0.02)

    th = threading.Thread(target=watch, daemon=True)
    th.start()
    p.send(user("Use the Bash tool to run exactly: echo alpha. Then use the Bash tool to run exactly: echo beta. "
                "Then write the numbers from 1 to 60, one per line, each followed by its English name."))
    p.wait(lambda o: o.get("type") == "assistant", limit=30)
    lsof2 = subprocess.run(["lsof", "-p", str(p.p.pid)], capture_output=True, text=True).stdout
    p.note({"midturn_lsof_jsonl": [l for l in lsof2.splitlines() if ".jsonl" in l][:20]})
    p.wait_result()
    time.sleep(1)
    stop.set()
    th.join()
    p.note({"transcript_path": path, "size_changes": samples})
    p.close()


def case7(tag, cancel):
    cwd = scratch()
    p = Probe(f"7-{tag}", cwd, [*PERM, "--replay-user-messages"])
    init = p.wait(lambda o: False, limit=0.1)
    p.send(user("Do these steps in order. Step 1: use the Bash tool to run exactly: sleep 6; echo step1. "
                "Step 2: reply with exactly: FIRST-DONE."))
    p.wait(lambda o: o.get("type") == "assistant" and any(c.get("type") == "tool_use" for c in o["message"].get("content", [])), limit=40)
    p.sleep(0.5)
    p.send(user("Second message: reply with exactly: SECOND"))
    req = {"subtype": "interrupt"}
    if cancel:
        req["cancel_queued"] = True
    p.send(ctl("int-1", **req))
    p.wait(lambda o: o.get("type") == "control_response" and o.get("response", {}).get("request_id") == "int-1", limit=15)
    p.wait_result(limit=30)
    p.send(user("Second message: reply with exactly: SECOND"))
    p.drain(40)
    caps = [o.get("capabilities") for o in p.lines if o.get("subtype") == "init"][:1]
    seconds = sum(1 for o in p.lines if o.get("type") == "assistant"
                  for c in o["message"].get("content", []) if c.get("type") == "text" and "SECOND" in c.get("text", ""))
    p.note({"capabilities": caps, "assistant_SECOND_count": seconds,
            "results": [(o.get("subtype"), o.get("result")) for o in p.lines if o.get("type") == "result"]})
    p.close()


CASES = {
    "1": [case1], "2": [case2], "3": [case3], "4": [case4], "4b": [case4b],
    "4c": [lambda: case4c("/private/tmp/sr-qjq_0pbb", "c3f605eb-3e35-4f5d-9a40-c1bfe055cc95")],
    "5": [lambda: case5(signal.SIGTERM, "TERM"), lambda: case5(signal.SIGKILL, "KILL")],
    "6": [case6],
    "7": [lambda: case7("interrupt", False), lambda: case7("interrupt-cancel_queued", True)],
}


if __name__ == "__main__":
    os.makedirs(RUNS, exist_ok=True)
    try:
        for key in sys.argv[1:] or list(CASES):
            for fn in CASES[key]:
                fn()
    finally:
        for proc in LIVE:
            if proc.poll() is None:
                proc.kill()
