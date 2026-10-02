#!/usr/bin/env python3
import datetime, json, os, re, shutil, sys, tempfile
from pathlib import Path

os.environ["LOG_DIR"] = tempfile.mkdtemp(prefix="sessov-logs-")
os.environ["WARMTH_DB"] = os.path.join(tempfile.mkdtemp(prefix="sessov-db-"), "w.sqlite")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import logproxy as lp                                     # noqa: E402
from proxylab import core as core_mod                     # noqa: E402
from starlette.testclient import TestClient               # noqa: E402

PASS = FAIL = 0
C = TestClient(lp.app)


def ck(desc, got, want):
    global PASS, FAIL
    if got == want:
        print(f"  ok   — {desc}"); PASS += 1
    else:
        print(f"  FAIL — {desc}\n         got {got!r}, want {want!r}"); FAIL += 1


def pre(desc, cond):
    global FAIL
    if not cond:
        print(f"  BROKEN PRECONDITION — {desc}"); FAIL += 1
        return False
    return True


class Capture:
    def __init__(self, sid):
        self.sid = sid
        self.dir = core_mod.LOG_DIR / sid
        self.dir.mkdir(parents=True)
        self.seq = 0

    def req(self, ts, usd, *, role="parent", agent_id=None, sidecall=None,
            keepwarm=False, read=50_000, write=1_000, text="hi", n_msgs=4,
            model="claude-opus-5"):
        self.seq += 1
        tools = [] if sidecall else [{"name": "Bash", "input_schema": {}}]
        msgs = [{"role": "user" if i % 2 == 0 else "assistant",
                 "content": f"{text} {i}"} for i in range(1 if sidecall else n_msgs)]
        stem = f"{self.seq:05d}-a-{role}-{self.seq:06d}"
        iso = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%dT%H:%M:%S")
        rec = {"seq": self.seq, "ts": iso, "agent": "a", "method": "POST",
               "path": "/v1/messages", "client": None, "request_headers": {},
               "body": {"model": model, "messages": msgs, "tools": tools,
                        "system": [], **({"max_tokens": 1} if keepwarm else {})},
               "summary": {"keepwarm": keepwarm, "sidecall": sidecall,
                           "model": model, "session_id": self.sid, "role": role,
                           "n_messages": len(msgs), "n_tools": len(tools),
                           "tool_names": [t["name"] for t in tools],
                           "agent_id": agent_id}}
        (self.dir / f"{stem}.request.json").write_text(json.dumps(rec))
        (self.dir / f"{stem}.response.json").write_text(json.dumps({
            "seq": self.seq, "status_code": 200, "session_id": self.sid,
            "billing": {"model": model, "est_usd": usd, "tokens": {
                "cache_read_input_tokens": read, "cache_write_5m_tokens": write,
                "input_tokens": 0, "output_tokens": 100}},
            "meta": {}}))
        return stem


def page(sid, qs=""):
    r = C.get(f"/_session?session={sid}{qs}")
    return r.status_code, r.text


def rows(html):
    m = re.search(r'<table class="lines">(.*?)</table>', html, re.S)
    if not m:
        return None
    out = []
    for tr in re.findall(r'<tr class="([^"]*)">(.*?)</tr>', m.group(1), re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", tr[1], re.S)
        out.append({"cls": tr[0], "name": re.sub(r"<[^>]+>|&#8627;", "", cells[0]).strip(),
                    "cell0": cells[0], "agent": cells[1],
                    "req": int(re.sub(r"<[^>]+>", "", cells[3])),
                    "usd": float(re.sub(r"<[^>]+>", "", cells[4]).lstrip("$"))})
    return out


def bust_chip(html):
    m = re.search(r'<span class="bustc[^"]*">(.*?)</span>', html, re.S)
    return m.group(1) if m else None


def two_sub_session(sid):
    cap = Capture(sid)
    for k in range(5):
        cap.req(1000.0 + k * 20, 0.5, text="main")
    cap.req(1005.0, 0.25, sidecall="classifier", model="claude-sonnet-5")
    cap.req(1025.0, 0.25, sidecall="classifier", model="claude-sonnet-5")
    cap.req(1045.0, 0.1, keepwarm=True)
    for k in range(2):
        cap.req(1010.0 + k * 20, 1.25, role="general-purpose",
                agent_id="aaaa1111bbbb2222c", text="SUB-ONE-MARK")
        cap.req(1012.0 + k * 20, 0.75, role="Explore",
                agent_id="cccc3333dddd4444e", text="SUB-TWO-MARK")
    return cap


def test_one_row_per_subagent_with_its_cost():
    cap = two_sub_session("11111111-0000-0000-0000-000000000001")
    code, html = page(cap.sid)
    ck("page renders", code, 200)
    rs = rows(html)
    if not pre("the subagent panel rendered", rs is not None):
        return
    subs = [r for r in rs if r["cls"] == "subrow"]
    ck("one row per subagent line", [(r["name"], r["req"], r["usd"]) for r in subs],
       [("general-purpose", 2, 2.5), ("Explore", 2, 1.5)])
    ck("each row shows its short agent-id", [r["agent"] for r in subs],
       ["#aaaa1111", "#cccc3333"])
    ck("each row links to its &sub= page",
       [re.search(r'sub=([^"]+)"', r["cell0"]).group(1) for r in subs],
       ["aaaa1111bbbb2222c", "cccc3333dddd4444e"])
    main = next(r for r in rs if r["name"] == "main")
    ck("the main row carries the main line minus its side-calls", (main["req"], main["usd"]),
       (5, 2.5))
    side = {r["cls"]: (r["req"], r["usd"]) for r in rs if r["cls"] in ("classifier", "keepwarm")}
    ck("classifier and keepwarm rows are carved out", side,
       {"classifier": (2, 0.5), "keepwarm": (1, 0.1)})


def test_rows_sum_to_the_session_total():
    cap = Capture("11111111-0000-0000-0000-000000000002")
    for k in range(3):
        cap.req(2000.0 + k * 10, 0.5)
        cap.req(2001.0 + k * 10, 1.25, role="general-purpose", agent_id="a1a1a1a1a1a1a1a1a")
        cap.req(2002.0 + k * 10, 2.0, role="general-purpose", agent_id="b2b2b2b2b2b2b2b2b")
        cap.req(2003.0 + k * 10, 0.25, sidecall="classifier")
    _, html = page(cap.sid)
    rs = rows(html)
    if not pre("the subagent panel rendered", rs is not None):
        return
    body = [r for r in rs if r["cls"] != "total"]
    total = next(r for r in rs if r["cls"] == "total")
    ck("no keepwarm row when there were no pings", any(r["cls"] == "keepwarm" for r in rs), False)
    ck("row costs sum to the total row", round(sum(r["usd"] for r in body), 2), total["usd"])
    ck("row requests sum to the total row", sum(r["req"] for r in body), total["req"])
    ck("the total is every receipt on disk", (total["req"], total["usd"]), (12, 12.0))
    ck("the summary states the session total", "$12.00 total" in html, True)


def test_rows_sum_to_the_total_when_naive_rounding_drifts():
    cap = Capture("11111111-0000-0000-0000-000000000007")
    cap.req(7000.0, 1.004)
    cap.req(7001.0, 1.004, role="general-purpose", agent_id="f7f7f7f7f7f7f7f7f")
    cap.req(7002.0, 1.004, sidecall="classifier")
    _, html = page(cap.sid)
    rs = rows(html)
    if not pre("the subagent panel rendered", rs is not None):
        return
    body = [r for r in rs if r["cls"] != "total"]
    total = next(r for r in rs if r["cls"] == "total")
    if not pre("naive per-row rounding would drift here",
               round(sum(round(1.004, 2) for _ in body), 2) != round(3 * 1.004, 2)):
        return
    ck("the total is the true total to the cent", total["usd"], 3.01)
    ck("the column adds up to it exactly", round(sum(r["usd"] for r in body), 2), total["usd"])
    ck("the leftover cent lands on one row only", sorted(r["usd"] for r in body),
       [1.0, 1.0, 1.01])


def test_named_spawn_keeps_its_name_when_cold():
    cap = Capture("11111111-0000-0000-0000-000000000008")
    cap.req(8000.0, 0.5)
    cap.req(8001.0, 0.5, role="general-purpose", agent_id="scout@session-8")
    _, html = page(cap.sid)
    rs = rows(html) or []
    ck("the row is labelled by the name in its agent id",
       [r["name"] for r in rs if r["cls"] == "subrow"], ["scout"])


def test_many_subagents_fold_the_panel():
    few = Capture("11111111-0000-0000-0000-000000000009")
    many = Capture("11111111-0000-0000-0000-00000000000a")
    for cap, n in ((few, lp.views.ADMIN_SUB_MAX_SHOWN), (many, lp.views.ADMIN_SUB_MAX_SHOWN + 1)):
        cap.req(9000.0, 0.5)
        for k in range(n):
            cap.req(9001.0 + k, 0.5, role="general-purpose", agent_id=f"{k:017x}")
    _, h_few = page(few.sid)
    _, h_many = page(many.sid)
    ck("up to the cap the panel opens", '<details class="lines" open>' in h_few, True)
    ck("past it the panel folds", '<details class="lines">' in h_many, True)
    ck("folded, it still lists every subagent",
       len([r for r in rows(h_many) or [] if r["cls"] == "subrow"]),
       lp.views.ADMIN_SUB_MAX_SHOWN + 1)


def test_sub_link_loads_a_body_on_a_cold_session():
    cap = two_sub_session("11111111-0000-0000-0000-000000000006")
    _, html = page(cap.sid)
    href = re.search(r'href="(/_session\?session=[^"]+&amp;sub=aaaa1111bbbb2222c)"', html)
    if not pre("the panel links the first subagent", href is not None):
        return
    r = C.get(href.group(1).replace("&amp;", "&"))
    ck("the linked subagent page renders its captured body",
       (r.status_code, "SUB-ONE-MARK" in r.text, "SUB-TWO-MARK" in r.text), (200, True, False))
    ck("and is not the empty-capture page", "no request found" in r.text, False)


def test_no_subagents_renders_no_panel():
    cap = Capture("11111111-0000-0000-0000-000000000003")
    cap.req(3000.0, 0.5)
    cap.req(3010.0, 0.5)
    cap.req(3015.0, 0.25, sidecall="classifier")
    _, html = page(cap.sid)
    ck("no subagent table", rows(html), None)
    ck("no panel wrapper either", 'class="lines"' in html, False)


def test_zero_busts_renders_zero():
    cap = Capture("11111111-0000-0000-0000-000000000004")
    for k in range(4):
        cap.req(4000.0 + k * 10, 0.5, read=50_000 + k * 1_000, n_msgs=4 + 2 * k)
    _, html = page(cap.sid)
    ck("the head says 0 busts", bust_chip(html), "<b>0</b> busts")


def test_n_busts_counted_and_linked_to_the_first():
    cap = Capture("11111111-0000-0000-0000-000000000005")
    cap.req(5000.0, 0.5, read=50_000, n_msgs=4)
    cap.req(5005.0, 0.25, sidecall="classifier")
    cap.req(5010.0, 0.5, read=50_000, n_msgs=6)
    cap.req(5015.0, 0.25, sidecall="classifier")
    first = cap.req(5020.0, 0.5, read=1_000, write=80_000, n_msgs=8)
    cap.req(5030.0, 0.5, read=81_000, n_msgs=10)
    cap.req(5040.0, 0.5, read=2_000, write=90_000, n_msgs=12)
    cap.req(5012.0, 1.0, role="general-purpose", agent_id="e5e5e5e5e5e5e5e5e")
    _, html = page(cap.sid)
    chip = bust_chip(html) or ""
    ck("the head counts both busts", re.sub(r"<[^>]+>", "", chip), "2 busts")
    link = re.search(r'href="[^"]*&turn=(\d+)"', chip)
    if not pre("the count links into the turn navigator", link is not None):
        return
    ck("the link is the first bust's navigator index, side-calls included",
       int(link.group(1)), 4)
    r = C.get(f"/_session?session={cap.sid}&turn={link.group(1)}")
    ck("the navigator lands on that bust turn",
       (r.status_code, "seq " + first.split("-")[0].lstrip("0") in r.text,
        "static-prefix bust" in r.text or "history rewrite" in r.text),
       (200, True, True))
    ck("and its bar counts the same busts", "<b class=\"warn\">2</b> busts" in r.text, True)


def test_count_without_loci_reads_no_bodies():
    from proxylab import report as report_mod
    cap = Capture("11111111-0000-0000-0000-00000000000b")
    cap.req(6000.0, 0.5, read=50_000, n_msgs=4)
    cap.req(6010.0, 0.5, read=1_000, write=80_000, n_msgs=6)
    cap.req(6020.0, 0.5, read=81_000, n_msgs=8)
    cap.req(6030.0, 0.5, read=2_000, write=90_000, n_msgs=10)
    full = report_mod.bust_series(cap.sid, detail=False)
    scan = report_mod._bust_scan(cap.sid)
    lean = report_mod.bust_series(cap.sid, detail=False, scan=scan, loci=False)
    if not pre("the fixture has busts", full["n_busts"] == 2):
        return
    ck("same bust count", lean["n_busts"], full["n_busts"])
    ck("same bust stems", [t["stem"] for t in lean["busts"]],
       [t["stem"] for t in full["busts"]])
    ck("no body was parsed", [p["body"] for p in scan], [None] * len(scan))


def main():
    try:
        for fn in (test_one_row_per_subagent_with_its_cost,
                   test_rows_sum_to_the_session_total,
                   test_rows_sum_to_the_total_when_naive_rounding_drifts,
                   test_named_spawn_keeps_its_name_when_cold,
                   test_many_subagents_fold_the_panel,
                   test_sub_link_loads_a_body_on_a_cold_session,
                   test_no_subagents_renders_no_panel,
                   test_zero_busts_renders_zero,
                   test_n_busts_counted_and_linked_to_the_first,
                   test_count_without_loci_reads_no_bodies):
            print(f"\n{fn.__name__}:")
            fn()
    finally:
        shutil.rmtree(core_mod.LOG_DIR, ignore_errors=True)
    print(f"\n{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
