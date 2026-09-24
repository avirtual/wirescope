import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
RUNS = os.path.join(HERE, "runs")
SCRATCH = os.environ.get("PROBE_SCRATCH", "/tmp/t8-muse/work")
MODEL = os.environ.get("PROBE_MODEL", "muse-spark-1.2")
EFFORT = os.environ.get("PROBE_EFFORT", "low")
CASE_TIMEOUT = float(os.environ.get("PROBE_TIMEOUT", "240"))
REMINDERS = os.environ.get("PROBE_REMINDERS", "off")
CFG = os.environ.get("PROBE_CONFIG", "/tmp/t8-muse/cfg")
REMINDER_IDS = ["skill-reminder", "scope-reminder", "goal-reminder", "verify-reminder", "todo-reminder", "memory"]

REDACT_KEYS = re.compile(r"^(.*token|email|accountId|account_id|userId|user_id|organization.*|installationId|authorization|tier)$", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
JWT = re.compile(r"eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{5,}")
HOME = os.path.expanduser("~")
NOISY = ("item/delta",)
QUIET = ("session/contextUsage", "usage/changed", "session/viewHealthChanged", "skill/changed", "session/listChanged")


def redact(o, key=""):
    if isinstance(o, dict):
        return {k: redact(v, k) for k, v in o.items()}
    if isinstance(o, list):
        return [redact(v, key) for v in o]
    if isinstance(o, str):
        if key and REDACT_KEYS.search(key) and o and not key.endswith(("Tokens", "tokens")):
            return "<redacted>"
        s = EMAIL.sub("<email>", o)
        s = JWT.sub("<jwt>", s)
        s = s.replace(HOME, "~")
        if len(s) > 600:
            s = s[:600] + "…[+%d]" % (len(s) - 600)
        return s
    return o


def scratch_config():
    src = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"), "muse")
    dst = os.path.join(CFG, "muse")
    os.makedirs(dst, exist_ok=True)
    for name in ("auth.json", "trust.json"):
        link = os.path.join(dst, name)
        if not os.path.lexists(link) and os.path.exists(os.path.join(src, name)):
            os.symlink(os.path.join(src, name), link)
    settings = {}
    if os.path.exists(os.path.join(src, "settings.json")):
        settings = json.load(open(os.path.join(src, "settings.json")))
    settings["runtime_capabilities"] = {"plugin:tbh-reminders:reminder:" + n: {"enabled": False} for n in REMINDER_IDS}
    json.dump(settings, open(os.path.join(dst, "settings.json"), "w"), indent=1)
    return CFG


def cid():
    ms = int(time.time() * 1000)
    r = int.from_bytes(os.urandom(10), "big")
    v = (ms << 80) | (0x7 << 76) | ((r >> 62) & 0xFFF) << 64 | (0b10 << 62) | (r & ((1 << 62) - 1))
    return str(uuid.UUID(int=v))


class Server:
    def __init__(self, case, extra=(), cwd=None, on_request=None, fresh=True):
        self.case = case
        self.cwd = cwd or os.path.join(SCRATCH, case)
        if fresh and os.path.isdir(self.cwd):
            shutil.rmtree(self.cwd)
        os.makedirs(self.cwd, exist_ok=True)
        self.t0 = time.time()
        self.lines = []
        self.lock = threading.Condition()
        self.wlock = threading.Lock()
        self.next_id = 1
        self.on_request = on_request
        cmd = ["muse", "serve"] + list(extra)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "ANTHROPIC_BASE"))}
        if REMINDERS == "off":
            env["XDG_CONFIG_HOME"] = scratch_config()
        self.log("meta", {"cmd": cmd, "cwd": self.cwd, "model": MODEL, "effort": EFFORT, "reminders": REMINDERS})
        self.p = subprocess.Popen(cmd, cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True, bufsize=1)
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._err, daemon=True).start()
        self.killer = threading.Timer(CASE_TIMEOUT, self._hard_kill)
        self.killer.daemon = True
        self.killer.start()

    def _hard_kill(self):
        self.log("meta", {"hard_timeout": CASE_TIMEOUT})
        self.p.kill()

    def log(self, d, obj):
        with self.lock:
            self.lines.append((round(time.time() - self.t0, 3), d, obj))
            self.lock.notify_all()

    def _read(self):
        for line in self.p.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                self.log("raw", line)
                continue
            self.log("in", obj)
            if self.on_request and "method" in obj and ("id" in obj or obj["method"] in ("approval/requested", "userInput/requested")):
                threading.Thread(target=self.on_request, args=(self, obj), daemon=True).start()
        self.log("meta", {"stdout_eof": True})

    def _err(self):
        for line in self.p.stderr:
            if line.strip():
                self.log("err", line.strip())

    def send(self, obj):
        obj = dict({"jsonrpc": "2.0"}, **obj)
        with self.wlock:
            self.log("out", obj)
            try:
                self.p.stdin.write(json.dumps(obj) + "\n")
                self.p.stdin.flush()
            except (BrokenPipeError, ValueError, OSError) as e:
                self.log("meta", {"send_failed": str(e)})

    def request(self, method, params=None):
        with self.wlock:
            rid = self.next_id
            self.next_id += 1
        msg = {"id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)
        return rid

    def notify(self, method, params=None):
        msg = {"method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)

    def respond(self, rid, result):
        self.send({"id": rid, "result": result})

    def wait(self, pred, timeout=60, start=0):
        end = time.time() + timeout
        with self.lock:
            while True:
                for i in range(start, len(self.lines)):
                    t, d, o = self.lines[i]
                    if d == "in" and isinstance(o, dict) and pred(o):
                        return o
                left = end - time.time()
                if left <= 0 or self.p.poll() is not None:
                    self.log("meta", {"wait_timeout": timeout} if left <= 0 else {"wait_aborted_process_exited": self.p.returncode})
                    return None
                self.lock.wait(min(left, 0.5))

    def mark(self):
        with self.lock:
            return len(self.lines)

    def call(self, method, params=None, timeout=60):
        rid = self.request(method, params)
        return self.wait(lambda o: o.get("id") == rid and "method" not in o, timeout)

    def init(self, caps=None):
        p = {"clientInfo": {"name": "probe", "title": "probe", "version": "0"}}
        if caps is not None:
            p["capabilities"] = caps
        r = self.call("initialize", p)
        self.notify("initialized")
        return r

    def start_session(self, mode="denyUnmatched", model=MODEL, sid=None):
        p = {"commandId": cid(), "workspaceRoot": self.cwd, "modelId": model, "approvalMode": mode}
        if sid:
            p["sessionId"] = sid
        r = self.call("session/start", p)
        return r["result"]["session"]["sessionId"] if r and "result" in r else None

    def turn(self, sid, text, wait=True, timeout=150, **kw):
        m = self.mark()
        params = {"commandId": cid(), "sessionId": sid, "input": [{"type": "text", "text": text}], "reasoningEffort": EFFORT}
        params.update(kw)
        r = self.call("turn/start", params)
        if not wait:
            return r, m
        if not r or "result" not in r:
            return r, None
        tid = r["result"].get("turnId")
        done = self.wait(lambda o: o.get("method") == "turn/completed" and (tid is None or o["params"].get("turnId") == tid), timeout, start=m)
        return r, done

    def close(self, grace=15):
        try:
            self.p.stdin.close()
        except OSError:
            pass
        t = time.time()
        try:
            self.p.wait(grace)
            self.log("meta", {"exit": self.p.returncode, "after_stdin_close_s": round(time.time() - t, 3)})
        except subprocess.TimeoutExpired:
            self.log("meta", {"no_exit_after_stdin_close_s": grace})
            self.p.kill()
            self.p.wait()
            self.log("meta", {"exit": self.p.returncode, "killed": True})
        self.killer.cancel()
        time.sleep(0.2)
        self.save()

    def sigkill(self):
        self.p.send_signal(signal.SIGKILL)
        self.p.wait()
        self.log("meta", {"sigkill_exit": self.p.returncode})
        self.killer.cancel()
        time.sleep(0.2)
        self.save()

    def save(self, name=None):
        os.makedirs(RUNS, exist_ok=True)
        path = os.path.join(RUNS, (name or self.case) + ".jsonl")
        counts = {}
        with open(path, "w") as f:
            for t, d, o in self.lines:
                if d == "in" and isinstance(o, dict) and o.get("method") in NOISY:
                    key = "%s:%s" % (o["method"], o.get("params", {}).get("field"))
                    counts[key] = counts.get(key, 0) + 1
                    if counts[key] > 3:
                        continue
                if d == "in" and isinstance(o, dict) and o.get("method") in QUIET:
                    counts[o["method"]] = counts.get(o["method"], 0) + 1
                    if counts[o["method"]] > 1:
                        continue
                if d == "in" and isinstance(o.get("result"), dict) and isinstance(o["result"].get("sessions"), list):
                    ss = o["result"]["sessions"]
                    mine = [x for x in ss if str(x.get("workspaceRoot") or "").replace("/private", "").startswith(SCRATCH)]
                    o = dict(o, result=dict(o["result"], sessions=mine, probeNote="%d sessions listed, %d outside the probe scratch dir dropped" % (len(ss), len(ss) - len(mine))))
                f.write(json.dumps({"t": t, "d": d, "m": redact(o)}) + "\n")
            f.write(json.dumps({"t": None, "d": "note", "m": {"per_method_counts_of_trimmed_types": counts}}) + "\n")
        return path


def items_of(s, start, kind=None):
    out = []
    for t, d, o in s.lines[start:]:
        if d == "in" and o.get("method") == "item/completed":
            it = o["params"]["item"]
            if kind is None or it.get("kind") == kind:
                out.append(it)
    return out


def usage(s, tag):
    r = s.call("usage/read")
    s.log("meta", {"usage_read": tag, "result": r.get("result") if r else None})
    return r


def after(s, sid, text="Reply with exactly: AFTER"):
    return s.turn(sid, text)


def case_H():
    s = Server("H-handshake")
    s.init({"experimentalApi": False, "requestedCapabilities": ["userShell", "sessionMcp", "sessionListStream"], "userInputDialogs": True})
    s.call("model/list", {})
    usage(s, "before")
    s.call("session/list", {})
    s.call("skill/list", {})
    s.call("initialize", {"clientInfo": {"name": "probe", "version": "0"}})
    s.close()


def case_A():
    s = Server("A-baseline")
    s.init()
    sid = s.start_session()
    s.turn(sid, "Reply with exactly: ONE")
    s.turn(sid, "Reply with exactly: TWO")
    usage(s, "after-A")
    s.close()


def case_B():
    s = Server("B-slash-as-text")
    s.init()
    sid = s.start_session()
    for cmd in ["/status", "/model", "/model muse-spark-1.3", "/compact", "/clear", "/help", "/usage"]:
        s.turn(sid, cmd)
    after(s, sid)
    s.close()


def case_B2():
    s = Server("B2-methods")
    s.init()
    sid = s.start_session()
    s.turn(sid, "Reply with exactly: ONE")
    usage(s, "B2")
    m = s.mark()
    s.call("session/compact", {"commandId": cid(), "sessionId": sid})
    s.wait(lambda o: o.get("method") == "item/completed" and o["params"]["item"].get("kind") == "compaction", 90, start=m)
    s.wait(lambda o: o.get("method") == "turn/completed", 30, start=m)
    after(s, sid)
    s.call("session/read", {"sessionId": sid})
    s.call("model/list", {"sessionId": sid})
    sid2 = s.start_session()
    s.call("session/list", {})
    s.call("session/rename", {"commandId": cid(), "sessionId": sid, "name": "probe-b2"})
    s.close()


def case_C1():
    s = Server("C1-interrupt")
    s.init()
    sid = s.start_session()
    r, m = s.turn(sid, "Count from 1 to 3000, one number per line, no other text.", wait=False)
    turn_id = r["result"]["turnId"]
    s.wait(lambda o: o.get("method") == "item/delta", 90, start=m)
    time.sleep(1.0)
    s.call("turn/interrupt", {"commandId": cid(), "sessionId": sid, "turnId": turn_id})
    s.wait(lambda o: o.get("method") == "turn/completed", 30, start=m)
    after(s, sid)
    s.close()


def case_C2():
    s = Server("C2-model-switch")
    s.init()
    sid = s.start_session()
    s.turn(sid, "Reply with exactly: ONE")
    s.call("session/setModel", {"commandId": cid(), "sessionId": sid, "model": {"modelId": "muse-spark-1.3", "providerId": "meta"}})
    s.turn(sid, "Reply with exactly: TWO")
    s.turn(sid, "Reply with exactly: THREE")
    s.call("session/setModel", {"commandId": cid(), "sessionId": sid, "model": {"modelId": "not-a-real-model", "providerId": "meta"}})
    s.turn(sid, "Reply with exactly: FOUR")
    s.call("session/read", {"sessionId": sid})
    s.close()


def answering(choices):
    queue = list(choices)

    def on_request(srv, obj):
        if "id" in obj:
            srv.respond(obj["id"], {})
        if obj["method"] not in ("approval/request", "approval/requested"):
            return
        p = obj["params"]
        want = queue.pop(0) if queue else "denied"
        avail = p.get("availableChoices", [])
        pick = next((c for c in avail if c.get("decision") == want and c.get("scope") == "once"), None) or next((c for c in avail if c.get("decision") in ("denied", "abort")), {"choiceId": "abort"})
        srv.log("meta", {"answering": want, "choiceId": pick.get("choiceId")})
        srv.call("approval/decide", {"commandId": cid(), "sessionId": p["sessionId"], "approvalId": p["approvalId"], "choiceId": pick["choiceId"], "requirementId": p["currentRequirementId"]})
    return on_request


WRITE = "Use your file write tool (not the shell) to create the file %s containing the single line: hi . Then reply DONE or FAILED."
SHELL = "Use the shell tool to run exactly: touch %s . Then reply DONE or FAILED."


def case_C3():
    s = Server("C3-approval-switch", on_request=answering(["approved"]))
    s.init()
    sid = s.start_session(mode="denyUnmatched")
    s.turn(sid, SHELL % "deny.txt")
    s.log("meta", {"files": sorted(os.listdir(s.cwd))})
    s.call("session/setApprovalMode", {"commandId": cid(), "sessionId": sid, "mode": "allowAll"})
    s.turn(sid, SHELL % "allow.txt")
    s.log("meta", {"files": sorted(os.listdir(s.cwd))})
    s.call("session/setApprovalMode", {"commandId": cid(), "sessionId": sid, "mode": "promptUnmatched"})
    s.turn(sid, SHELL % "prompt.txt")
    s.log("meta", {"files": sorted(os.listdir(s.cwd))})
    s.close()


def case_D():
    s = Server("D-approvals", on_request=answering(["approved", "denied", "approved", "denied"]))
    s.init()
    sid = s.start_session(mode="promptUnmatched")
    s.turn(sid, SHELL % "cmd-a.txt")
    s.turn(sid, SHELL % "cmd-b.txt")
    s.turn(sid, WRITE % "write-a.txt")
    s.turn(sid, WRITE % "write-b.txt")
    s.call("approval/listPending", {"sessionId": sid})
    s.log("meta", {"files": sorted(os.listdir(s.cwd))})
    s.close()


STORY = "Do not use any tools. Write a 600-word story about a lighthouse keeper directly in your reply. End it with the word FIRST."
TOOL = "Use the shell tool to run exactly: sleep 6; echo step1 . Then reply with exactly: FIRST-DONE"


def mid_turn(case, first, tool, if_busy=None, method="turn/start"):
    s = Server(case)
    s.init()
    sid = s.start_session(mode="allowAll")
    r, m = s.turn(sid, first, wait=False)
    turn_id = r["result"]["turnId"]
    if tool:
        s.wait(lambda o: o.get("method") == "item/started" and o["params"]["item"].get("kind") == "toolCall", 90, start=m)
    else:
        s.wait(lambda o: o.get("method") == "item/delta" and o["params"].get("field") in (None, "text"), 90, start=m)
    time.sleep(1.0)
    text = [{"type": "text", "text": "Also reply with exactly the word SECOND."}]
    if method == "turn/steer":
        s.call("turn/steer", {"commandId": cid(), "sessionId": sid, "expectedTurnId": turn_id, "input": text})
    else:
        p = {"commandId": cid(), "sessionId": sid, "input": text}
        if if_busy:
            p["ifBusy"] = if_busy
        s.call("turn/start", p)
    s.wait(lambda o: o.get("method") == "turn/completed" and o["params"].get("turnId") == turn_id, 150, start=m)
    m2 = s.mark()
    extra = s.wait(lambda o: o.get("method") == "turn/started", 20, start=m2)
    if extra:
        s.wait(lambda o: o.get("method") == "turn/completed", 90, start=m2)
    s.close()


def case_E1():
    mid_turn("E1-text-turnstart-queue", STORY, False)


def case_E1s():
    mid_turn("E1s-text-turnstart-steer", STORY, False, if_busy="steer")


def case_E3s():
    mid_turn("E3s-tool-turnstart-steer", TOOL, True, if_busy="steer")


def case_F():
    s = Server("F-streaming")
    s.init()
    sid = s.start_session(mode="allowAll")
    s.turn(sid, "Think briefly about which is larger, 9.11 or 9.9, then use the shell tool to run exactly: for i in 1 2 3; do echo line$i; sleep 1; done . Then answer in two sentences.", reasoningEffort="medium")
    usage(s, "after-F")
    s.close()


def case_G():
    s = Server("G-resume-1", cwd=os.path.join(SCRATCH, "G"))
    s.init()
    sid = s.start_session()
    s.turn(sid, "Remember the codeword PELICAN. Reply with exactly: OK")
    s.close()
    s2 = Server("G-resume-2", cwd=os.path.join(SCRATCH, "G"), fresh=False)
    s2.init()
    s2.call("session/resume", {"commandId": cid(), "sessionId": sid, "history": "auto"})
    s2.turn(sid, "What was the codeword? Reply with the word only.")
    s2.close()


def case_G2():
    s = Server("G2-sigkill-1", cwd=os.path.join(SCRATCH, "G2"))
    s.init()
    sid = s.start_session(mode="allowAll")
    s.turn(sid, "Remember the codeword HERON. Reply with exactly: OK")
    r, m = s.turn(sid, "Use the shell tool to run exactly: sleep 8; echo slept > slept.txt . Then reply with exactly: SLEPT", wait=False)
    s.wait(lambda o: o.get("method") == "item/started" and o["params"]["item"].get("kind") == "toolCall", 90, start=m)
    time.sleep(2.0)
    s.sigkill()
    time.sleep(10)
    s2 = Server("G2-sigkill-2", cwd=os.path.join(SCRATCH, "G2"), fresh=False)
    s2.log("meta", {"files_before_resume": sorted(os.listdir(s2.cwd))})
    s2.init()
    s2.call("session/resume", {"commandId": cid(), "sessionId": sid, "history": "auto"})
    s2.turn(sid, "What was the codeword, and did the sleep command finish? Reply in one line.")
    s2.close()


CASES = {"H": case_H, "A": case_A, "B": case_B, "B2": case_B2, "C1": case_C1, "C2": case_C2, "C3": case_C3, "D": case_D, "E1": case_E1, "E1s": case_E1s, "E3s": case_E3s, "F": case_F, "G": case_G, "G2": case_G2}

if __name__ == "__main__":
    for c in sys.argv[1:] or list(CASES):
        CASES[c]()
        print("done", c, flush=True)
