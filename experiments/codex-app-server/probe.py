import json
import os
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
RUNS = os.path.join(HERE, "runs")
SCRATCH = os.environ.get("PROBE_SCRATCH", "/tmp/t4-codex/work")
MODEL = os.environ.get("PROBE_MODEL", "gpt-5.6-luna")
CASE_TIMEOUT = float(os.environ.get("PROBE_TIMEOUT", "240"))

REDACT_KEYS = re.compile(r"^(.*token|email|accountId|account_id|userId|user_id|organization.*|workspace.*|serverName|installationId)$", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
JWT = re.compile(r"eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{5,}")
HOME = os.path.expanduser("~")


def redact(o, key=""):
    if isinstance(o, dict):
        if key == "projects":
            return "<%d project entries redacted>" % len(o)
        return {k.replace(HOME, "~"): redact(v, k) for k, v in o.items() if not k.startswith("projects.")}
    if isinstance(o, list):
        return [redact(v, key) for v in o]
    if isinstance(o, str):
        if key and REDACT_KEYS.search(key) and o:
            return "<redacted>"
        s = EMAIL.sub("<email>", o)
        s = JWT.sub("<jwt>", s)
        s = s.replace(HOME, "~")
        if len(s) > 600:
            s = s[:600] + "…[+%d]" % (len(s) - 600)
        return s
    return o


class Server:
    def __init__(self, case, extra=(), cwd=None, on_request=None):
        self.case = case
        self.cwd = cwd or os.path.join(SCRATCH, case)
        os.makedirs(self.cwd, exist_ok=True)
        self.t0 = time.time()
        self.lines = []
        self.lock = threading.Condition()
        self.wlock = threading.Lock()
        self.next_id = 1
        self.on_request = on_request
        self.dropped = {}
        cmd = ["codex", "app-server", "-c", 'model="%s"' % MODEL, "-c", 'model_reasoning_effort="low"', "-c", 'approval_policy="on-request"', "-c", 'sandbox_mode="read-only"'] + list(extra)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("OPENAI_BASE", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy"))}
        self.log("meta", {"cmd": cmd, "cwd": self.cwd})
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
            if "id" in obj and "method" in obj and self.on_request:
                self.on_request(self, obj)
        self.log("meta", {"stdout_eof": True})

    def _err(self):
        for line in self.p.stderr:
            if line.strip():
                self.log("err", line.strip())

    def send(self, obj):
        with self.wlock:
            self.log("out", obj)
            self.p.stdin.write(json.dumps(obj) + "\n")
            self.p.stdin.flush()

    def request(self, method, params=None):
        rid = self.next_id
        self.next_id += 1
        self.send({"id": rid, "method": method, "params": params or {}})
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
                    if d == "in" and pred(o):
                        return o
                left = end - time.time()
                if left <= 0 or self.p.poll() is not None and not any(pred(o) for _, d, o in self.lines[start:] if d == "in"):
                    if left <= 0:
                        self.log("meta", {"wait_timeout": timeout})
                    return None
                self.lock.wait(min(left, 0.5))

    def mark(self):
        with self.lock:
            return len(self.lines)

    def call(self, method, params=None, timeout=60):
        rid = self.request(method, params)
        return self.wait(lambda o: o.get("id") == rid and "method" not in o, timeout)

    def init(self):
        r = self.call("initialize", {"clientInfo": {"name": "probe", "title": None, "version": "0"}, "capabilities": {"experimentalApi": True, "requestAttestation": False}})
        self.notify("initialized")
        return r

    def turn(self, thread_id, text, wait=True, timeout=120, **kw):
        m = self.mark()
        params = {"threadId": thread_id, "input": [{"type": "text", "text": text, "text_elements": []}]}
        params.update(kw)
        r = self.call("turn/start", params)
        if not wait:
            return r
        done = self.wait(lambda o: o.get("method") == "turn/completed", timeout, start=m)
        return r, done

    def close(self, grace=10):
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(grace)
            self.log("meta", {"exit": self.p.returncode, "after_stdin_close": True})
        except subprocess.TimeoutExpired:
            self.log("meta", {"no_exit_after_stdin_close_s": grace})
            self.p.kill()
            self.p.wait()
            self.log("meta", {"exit": self.p.returncode, "killed": True})
        self.killer.cancel()
        time.sleep(0.2)
        self.save()

    def save(self, name=None):
        path = os.path.join(RUNS, (name or self.case) + ".jsonl")
        noisy = ("item/agentMessage/delta", "item/reasoning/summaryTextDelta", "item/reasoning/textDelta", "item/commandExecution/outputDelta")
        counts = {}
        with open(path, "w") as f:
            for t, d, o in self.lines:
                if d == "in" and isinstance(o, dict) and o.get("method") in noisy:
                    counts[o["method"]] = counts.get(o["method"], 0) + 1
                    if counts[o["method"]] > 3:
                        continue
                if d == "in" and isinstance(o, dict) and o.get("method") in ("rawResponseItem/completed", "rawResponse/completed", "account/rateLimits/updated", "mcpServer/startupStatus/updated", "skills/changed", "app/list/updated"):
                    counts[o["method"]] = counts.get(o["method"], 0) + 1
                    if counts[o["method"]] > 1:
                        continue
                f.write(json.dumps({"t": t, "d": d, "m": redact(o)}) + "\n")
            f.write(json.dumps({"t": None, "d": "note", "m": {"per_method_counts_of_trimmed_types": counts}}) + "\n")
        return path


def msgs(s, start=0, method=None):
    return [o for t, d, o in s.lines[start:] if d == "in" and (method is None or o.get("method") == method)]


def turn_text(done):
    if not done:
        return None
    return [i.get("text") for i in done["params"]["turn"].get("items", []) if i.get("type") == "agentMessage"]


def start_thread(s, **kw):
    params = {"cwd": s.cwd}
    params.update(kw)
    r = s.call("thread/start", params)
    return r["result"]["thread"]["id"] if r and "result" in r else None


def case_A():
    s = Server("A-baseline")
    s.init()
    tid = start_thread(s)
    s.turn(tid, "Reply with exactly: ONE")
    s.turn(tid, "Reply with exactly: TWO")
    s.close()


def after(s, thread_id, text="Reply with exactly: AFTER"):
    return turn_text(s.turn(thread_id, text)[1])


def case_B():
    s = Server("B-slash-as-text")
    s.init()
    tid = start_thread(s)
    for cmd in ["/status", "/model", "/model gpt-6-luna", "/compact", "/new", "/review", "/diff", "/approvals", "/help"]:
        s.turn(tid, cmd)
    after(s, tid)
    s.close()


def case_B2():
    s = Server("B2-methods")
    s.init()
    tid = start_thread(s)
    s.turn(tid, "Reply with exactly: ONE")
    s.call("account/usage/read", {})
    s.call("account/rateLimits/read", {})
    m = s.mark()
    s.call("thread/compact/start", {"threadId": tid})
    s.wait(lambda o: o.get("method") == "thread/compacted", 90, start=m)
    s.wait(lambda o: o.get("method") == "turn/completed", 30, start=m)
    m = s.mark()
    s.call("review/start", {"threadId": tid, "target": {"type": "custom", "instructions": "There is no code. Reply with exactly: REVIEWED"}})
    s.wait(lambda o: o.get("method") == "turn/completed", 120, start=m)
    after(s, tid)
    s.call("thread/start", {"cwd": s.cwd})
    s.call("thread/loaded/list", {})
    s.call("gitDiffToRemote", {"cwd": s.cwd})
    s.close()


def case_C1():
    s = Server("C1-interrupt")
    s.init()
    tid = start_thread(s)
    m = s.mark()
    r = s.turn(tid, "Count from 1 to 400, one number per line, no other text.", wait=False)
    turn_id = r["result"]["turn"]["id"]
    s.wait(lambda o: o.get("method") == "item/agentMessage/delta", 60, start=m)
    time.sleep(1.0)
    s.call("turn/interrupt", {"threadId": tid, "turnId": turn_id})
    s.wait(lambda o: o.get("method") == "turn/completed", 30, start=m)
    after(s, tid)
    s.close()


def case_C2():
    s = Server("C2-model-switch")
    s.init()
    tid = start_thread(s)
    s.turn(tid, "Reply with exactly: ONE")
    s.turn(tid, "Reply with exactly: TWO", model="gpt-6-luna")
    s.turn(tid, "Reply with exactly: THREE")
    s.turn(tid, "Reply with exactly: FOUR", model="not-a-real-model")
    s.call("thread/read", {"threadId": tid})
    s.close()


def case_C3():
    s = Server("C3-sandbox-switch")
    s.init()
    tid = start_thread(s, approvalPolicy="never", sandbox="read-only")
    ask = "Use the shell tool to run exactly this command and nothing else: echo hi > hi.txt . Then reply with the exit status only."
    s.turn(tid, ask)
    s.log("meta", {"hi_txt_exists": os.path.exists(os.path.join(s.cwd, "hi.txt"))})
    s.turn(tid, ask, sandboxPolicy={"type": "workspaceWrite", "writableRoots": [], "networkAccess": False, "excludeTmpdirEnvVar": False, "excludeSlashTmp": False})
    s.log("meta", {"hi_txt_exists": os.path.exists(os.path.join(s.cwd, "hi.txt"))})
    s.turn(tid, "Use the shell tool to run exactly: echo hi . Reply with its output only.", sandboxPolicy={"type": "dangerFullAccess"})
    s.call("thread/read", {"threadId": tid})
    s.close()


def answering(decisions):
    queue = {k: list(v) for k, v in decisions.items()}

    def on_request(srv, obj):
        q = queue.get(obj["method"])
        dec = q.pop(0) if q else "decline"
        srv.respond(obj["id"], {"decision": dec})
    return on_request


def case_D():
    s = Server("D-approvals", on_request=answering({
        "item/commandExecution/requestApproval": ["accept", "decline"],
        "item/fileChange/requestApproval": ["accept", "decline"],
    }))
    s.init()
    tid = start_thread(s, approvalPolicy="untrusted", sandbox="read-only")
    s.turn(tid, "Use the shell tool to run exactly: touch cmd-a.txt . Then reply DONE or FAILED.")
    s.turn(tid, "Use the shell tool to run exactly: touch cmd-b.txt . Then reply DONE or FAILED.")
    s.turn(tid, "Use the apply_patch tool to create file patch-a.txt containing the single line: hi . Then reply DONE or FAILED.")
    s.turn(tid, "Use the apply_patch tool to create file patch-b.txt containing the single line: hi . Then reply DONE or FAILED.")
    s.log("meta", {"files": sorted(os.listdir(s.cwd))})
    s.close()


def mid_turn(case, first, method, delay_after, tool):
    s = Server(case)
    s.init()
    tid = start_thread(s, approvalPolicy="never", sandbox="read-only")
    m = s.mark()
    r = s.turn(tid, first, wait=False)
    turn_id = r["result"]["turn"]["id"]
    trigger = "item/commandExecution/outputDelta" if tool else "item/agentMessage/delta"
    if tool:
        s.wait(lambda o: o.get("method") == "item/started" and o.get("params", {}).get("item", {}).get("type") == "commandExecution", 90, start=m)
    else:
        s.wait(lambda o: o.get("method") == trigger, 90, start=m)
    time.sleep(delay_after)
    params = {"threadId": tid, "input": [{"type": "text", "text": "Also reply with exactly the word SECOND.", "text_elements": []}]}
    if method == "turn/steer":
        params["expectedTurnId"] = turn_id
    s.call(method, params)
    s.wait(lambda o: o.get("method") == "turn/completed", 120, start=m)
    m2 = s.mark()
    extra = s.wait(lambda o: o.get("method") == "turn/started", 25, start=m2)
    if extra:
        s.wait(lambda o: o.get("method") == "turn/completed", 90, start=m2)
    s.call("thread/read", {"threadId": tid, "includeTurns": True})
    s.close()


STORY = "Write a 300-word story about a lighthouse keeper. End it with the word FIRST."
TOOL = "Use the shell tool to run exactly: sleep 6; echo step1 . Then reply with exactly: FIRST-DONE"


def case_E1():
    mid_turn("E1-text-turnstart", STORY, "turn/start", 1.0, False)


def case_E2():
    mid_turn("E2-text-steer", STORY, "turn/steer", 1.0, False)


def case_C4():
    s = Server("C4-approval-switch", on_request=answering({"item/commandExecution/requestApproval": ["accept"]}))
    s.init()
    tid = start_thread(s, approvalPolicy="never", sandbox="workspace-write")
    s.turn(tid, "Use the shell tool to run exactly: touch never.txt . Then reply DONE or FAILED.")
    s.turn(tid, "Use the shell tool to run exactly: touch untrusted.txt . Then reply DONE or FAILED.", approvalPolicy="untrusted")
    s.turn(tid, "Use the shell tool to run exactly: touch sticky.txt . Then reply DONE or FAILED.")
    s.log("meta", {"files": sorted(os.listdir(s.cwd))})
    s.close()


def case_E3():
    mid_turn("E3-tool-turnstart", TOOL, "turn/start", 1.0, True)


def case_E4():
    mid_turn("E4-tool-steer", TOOL, "turn/steer", 1.0, True)


def case_F():
    s = Server("F-streaming")
    s.init()
    tid = start_thread(s, approvalPolicy="never", sandbox="read-only")
    s.turn(tid, "Think briefly about which is larger, 9.11 or 9.9, then use the shell tool to run exactly: for i in 1 2 3; do echo line$i; sleep 1; done . Then answer in two sentences.", effort="medium", summary="detailed")
    s.close()


def case_G():
    s = Server("G-resume-1", cwd=os.path.join(SCRATCH, "G"))
    s.init()
    tid = start_thread(s)
    s.turn(tid, "Remember the codeword PELICAN. Reply with exactly: OK")
    s.close()
    s2 = Server("G-resume-2", cwd=os.path.join(SCRATCH, "G"))
    s2.init()
    s2.call("thread/resume", {"threadId": tid})
    s2.turn(tid, "What was the codeword? Reply with the word only.")
    s2.close()


def case_H():
    s = Server("H-handshake")
    s.init()
    s.call("account/read", {})
    s.call("model/list", {"limit": 50})
    s.call("config/read", {})
    s.close()


CASES = {"H": case_H, "A": case_A, "B": case_B, "B2": case_B2, "C1": case_C1, "C2": case_C2, "C3": case_C3, "C4": case_C4, "D": case_D, "E1": case_E1, "E2": case_E2, "E3": case_E3, "E4": case_E4, "F": case_F, "G": case_G}

if __name__ == "__main__":
    for c in sys.argv[1:] or list(CASES):
        CASES[c]()
        print("done", c, flush=True)
