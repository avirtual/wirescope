import json
import os
import sys
import tempfile

os.environ["LOG_DIR"] = tempfile.mkdtemp(prefix="cmdblock_logs_")
os.environ["WARMTH_DB"] = os.path.join(tempfile.mkdtemp(prefix="cmdblock_db_"), "w.sqlite")

from proxylab import report
from proxylab import status
from proxylab import transforms as t

FAILS = []


def check(name, cond, got=None):
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else f"  got={got!r}"))
    if not cond:
        FAILS.append(name)


def _cc(ttl="1h"):
    return {"type": "ephemeral", "ttl": ttl}


CLAUDEMD = ("<system-reminder>\nCodebase and user instructions are shown below. Be sure to adhere "
            "to these instructions. IMPORTANT: These instructions OVERRIDE any default behavior and "
            "you MUST follow them exactly as written.\n\n"
            "Contents of /Users/u/.claude/CLAUDE.md (user's private global instructions for all "
            "projects):\n\nbe terse\n\n"
            "Contents of /Users/u/wt-feature-x/CLAUDE.md (project instructions, checked into the "
            "codebase):\n\n# Project rules\nrules " + "r" * 400 + "\n</system-reminder>")
USEREMAIL = ("<system-reminder>\nAs you answer the user's questions, you can use the following "
             "context:\n# userEmail\nThe user's email address is a@b.c.\n\nClaude Code attached "
             "this context automatically.\n</system-reminder>\n")
PROMPT = "fix the build"
OLD_BUNDLE = ("<system-reminder>\nAs you answer the user's questions, you can use the following "
              "context:\n# claudeMd\nCodebase and user instructions are shown below.\n\n"
              "Contents of /Users/u/wt-feature-x/CLAUDE.md (project instructions):\n\nrules\n"
              "# userEmail\nThe user's email address is a@b.c.\n"
              "# currentDate\nToday's date is 2026-10-10.\n\n</system-reminder>")


def _new_shape(env=True, sys_markers=2, msg_markers=1, tools_marker=False, useremail=True,
               claudemd=CLAUDEMD):
    prompt_sys = "Big prompt.\n# Other\nprose"
    if env:
        prompt_sys = ("Big prompt.\n# Environment\ncwd: /Users/u/wt-feature-x\n"
                      "# Scratchpad Directory\n/tmp/uuid-1\n# Other\nprose")
    sysb = [{"type": "text", "text": "x-anthropic-billing-header: cc"},
            {"type": "text", "text": "You are Claude Code."},
            {"type": "text", "text": prompt_sys}]
    if sys_markers >= 1:
        sysb[1]["cache_control"] = _cc()
    if sys_markers >= 2:
        sysb[2]["cache_control"] = _cc()
    tools = [{"name": "Bash", "description": "run", "input_schema": {}}]
    if tools_marker:
        tools[0]["cache_control"] = _cc()
    m0 = [{"type": "text", "text": claudemd}]
    if useremail:
        m0.append({"type": "text", "text": USEREMAIL})
    m0.append({"type": "text", "text": PROMPT})
    msgs = [{"role": "user", "content": m0}]
    for i in range(1, 6):
        msgs.append({"role": "user" if i % 2 == 0 else "assistant",
                     "content": [{"type": "text", "text": f"turn {i}"}]})
    if msg_markers >= 1:
        msgs[-1]["content"][-1]["cache_control"] = _cc()
    if msg_markers >= 2:
        msgs[2]["content"][-1]["cache_control"] = _cc()
    return {"model": "claude-opus-5-5", "system": sysb, "tools": tools, "messages": msgs}


def _old_shape():
    o = _new_shape()
    o["messages"][0]["content"] = [{"type": "text", "text": OLD_BUNDLE},
                                   {"type": "text", "text": PROMPT}]
    return o


def _texts(o):
    return [b.get("text") for b in o["messages"][0]["content"]]


def _cats(o):
    return {c["category"]: c["tokens"] for c in status._composition(o)["by_category"]}


def test_detector():
    check("detector: standalone block", t._claudemd_block_shape(CLAUDEMD) == "standalone")
    check("detector: old # claudeMd section", t._claudemd_block_shape(OLD_BUNDLE) == "section")
    check("detector: userEmail block is not CLAUDE.md", t._claudemd_block_shape(USEREMAIL) is None)
    check("detector: prose mentioning the opener mid-text is not the block",
          t._claudemd_block_shape("see: <system-reminder>\nCodebase and user instructions are "
                                  "shown below.") is None)
    check("detector: non-string", t._claudemd_block_shape(None) is None)


def test_composition_new_shape():
    o = _new_shape(env=False)
    cats = _cats(o)
    check("composition new shape: whole CLAUDE.md block -> claudemd",
          cats.get("claudemd") == len(CLAUDEMD) // 4, cats)
    check("composition new shape: userEmail section -> useremail",
          cats.get("useremail", 0) > 0, cats)
    sys_chars = sum(len(b["text"]) for b in o["system"])
    ue_rest = len(USEREMAIL) - status._reminder_section_chars(USEREMAIL, "# userEmail")
    check("composition new shape: system holds only system[] + the userEmail wrapper",
          cats.get("system") == (sys_chars + ue_rest) // 4, cats)


def test_composition_old_shape():
    cats = _cats(_old_shape())
    cm = status._reminder_section_chars(OLD_BUNDLE, "# claudeMd")
    check("composition old shape: # claudeMd section still -> claudemd",
          cats.get("claudemd") == cm // 4, cats)


def test_relocate_new_shape():
    o = _new_shape()
    log = t._relocate_env_to_tail(o)
    tx = _texts(o)
    check("relocate new: has_claudemd", log and log["has_claudemd"] is True, log)
    check("relocate new: order CLAUDE.md, userEmail, tail, prompt",
          tx[0].startswith("<system-reminder>\nCodebase and user") and tx[1] == USEREMAIL
          and "# Environment" in tx[2] and "# Scratchpad Directory" in tx[2] and tx[3] == PROMPT, tx)
    c = o["messages"][0]["content"]
    check("relocate new: marker on the run's LAST block (userEmail), ttl mirrored",
          c[1].get("cache_control") == _cc() and log["bundle_marker"] == "added", log)
    check("relocate new: no marker on the CLAUDE.md block or the tail",
          not c[0].get("cache_control") and not c[2].get("cache_control"))
    check("relocate new: both pathstamps deduped",
          "Contents of /" not in tx[0] and tx[0].count("Contents of CLAUDE.md") == 2
          and "pathstamp" in log["moved"], log)
    check("relocate new: env left system",
          "# Environment" not in o["system"][2]["text"])
    check("relocate new: 4 markers total", len(t._cache_markers(o)) == 4)


def test_relocate_new_shape_idempotent_and_deterministic():
    a, b = _new_shape(), _new_shape()
    t._relocate_env_to_tail(a)
    t._relocate_env_to_tail(b)
    check("relocate new: same input bytes -> same output bytes",
          json.dumps(a) == json.dumps(b))
    snap = json.dumps(a)
    again = t._relocate_env_to_tail(a)
    check("relocate new: re-application is a no-op",
          again is None and json.dumps(a) == snap, again)


def test_relocate_new_shape_nothing_to_move():
    cm = CLAUDEMD.replace("/Users/u/.claude/", "").replace("/Users/u/wt-feature-x/", "")
    o = _new_shape(env=False, claudemd=cm)
    log = t._relocate_env_to_tail(o)
    c = o["messages"][0]["content"]
    check("relocate new, nothing relocated: bundle marker still placed",
          log and log["moved"] == [] and log["bundle_marker"] == "added"
          and c[1].get("cache_control") == _cc(), log)
    check("relocate new, nothing relocated: no tail inserted", len(c) == 3)


def test_relocate_new_shape_no_useremail():
    o = _new_shape(useremail=False)
    t._relocate_env_to_tail(o)
    c = o["messages"][0]["content"]
    check("relocate new, no userEmail: tail right after CLAUDE.md, marker on CLAUDE.md",
          "# Environment" in c[1]["text"] and c[0].get("cache_control") == _cc()
          and not c[1].get("cache_control"))


def test_relocate_new_shape_budget():
    o = _new_shape(msg_markers=2)
    log = t._relocate_env_to_tail(o)
    c = o["messages"][0]["content"]
    check("budget 4 (2 sys + 2 msg): donor migrated onto userEmail, still 4",
          log["bundle_marker"] == "migrated" and c[1].get("cache_control")
          and not o["messages"][2]["content"][-1].get("cache_control")
          and len(t._cache_markers(o)) == 4, log)
    o = _new_shape(tools_marker=True)
    log = t._relocate_env_to_tail(o)
    c = o["messages"][0]["content"]
    check("budget 4 (2 sys + tools + tail): marker skipped, relocation still applied",
          log["bundle_marker"] == "skipped_budget_full" and not c[0].get("cache_control")
          and not c[1].get("cache_control") and "# Environment" in c[2]["text"]
          and len(t._cache_markers(o)) == 4, log)
    o = _new_shape()
    o["messages"][0]["content"][0]["cache_control"] = _cc()
    log = t._relocate_env_to_tail(o)
    check("CLI-marked CLAUDE.md block: already_marked, no second marker in the run",
          log["bundle_marker"] == "already_marked"
          and not o["messages"][0]["content"][1].get("cache_control"), log)


def test_relocate_old_shape_unchanged():
    o = _old_shape()
    log = t._relocate_env_to_tail(o)
    c = o["messages"][0]["content"]
    check("relocate old: tail right after the bundle, marker on the bundle",
          "# Environment" in c[1]["text"] and c[0].get("cache_control") == _cc()
          and c[2]["text"] == PROMPT and log["bundle_marker"] == "added", log)
    check("relocate old: date stripped, pathstamp deduped, userEmail kept",
          "Today's date" not in c[0]["text"] and "Contents of CLAUDE.md" in c[0]["text"]
          and "# userEmail" in c[0]["text"])


def _no_stamp(cm=CLAUDEMD):
    return cm.replace("/Users/u/.claude/", "").replace("/Users/u/wt-feature-x/", "")


def _with_prompt(o, prompt):
    o["messages"][0]["content"][-1]["text"] = prompt
    return o


def _msg0_marked(o):
    return [i for i, b in enumerate(o["messages"][0]["content"]) if b.get("cache_control")]


def test_relocate_new_shape_date_scope():
    cm = _no_stamp().replace("# Project rules\n", "# Project rules\n# currentDate\nkeep this heading\n")
    o = _new_shape(env=False, claudemd=cm)
    t._relocate_env_to_tail(o)
    tx = _texts(o)
    check("date scope: column-0 # currentDate in CLAUDE.md prose kept byte-for-byte",
          tx[0] == cm, tx[0][-200:])
    ue = USEREMAIL.replace("a@b.c.\n", "a@b.c.\n# currentDate\nToday's date is 2026-10-10.\n")
    o = _new_shape(env=False, claudemd=cm)
    o["messages"][0]["content"][1]["text"] = ue
    log = t._relocate_env_to_tail(o)
    tx = _texts(o)
    check("date scope: currentDate section in the run's userEmail block stripped",
          "Today's date" not in tx[1] and "# currentDate" not in tx[1] and "# userEmail" in tx[1]
          and log["stripped_date"] is True and tx[0] == cm and len(tx) == 3, tx)
    saved = t.STRIP_CURRENT_DATE
    t.STRIP_CURRENT_DATE = False
    try:
        o = _new_shape(env=False, claudemd=cm)
        o["messages"][0]["content"][1]["text"] = ue
        t._relocate_env_to_tail(o)
        tx = _texts(o)
    finally:
        t.STRIP_CURRENT_DATE = saved
    check("date scope, STRIP_CURRENT_DATE=0: userEmail's date relocated to the tail",
          "Today's date" not in tx[1] and tx[2].count("Today's date is 2026-10-10.") == 1
          and tx[0] == cm and tx[3] == PROMPT, tx)
    o = _new_shape(env=False, claudemd=cm, useremail=False)
    t._relocate_env_to_tail(o)
    check("date scope, no userEmail: CLAUDE.md prose still untouched", _texts(o)[0] == cm)


def test_relocate_ws_claudemd_no_marker():
    o = _with_prompt(_new_shape(), "[wirescope:omit claudemd]\n" + PROMPT)
    log = t._relocate_env_to_tail(o)
    tx = _texts(o)
    check("ws omit claudemd: env still relocated, no marker in messages[0]",
          "# Environment" in tx[2] and "# Environment" not in o["system"][2]["text"]
          and _msg0_marked(o) == [] and len(t._cache_markers(o)) == 3, log)
    t._ws_omit(o)
    c = o["messages"][0]["content"]
    check("ws omit claudemd, after omit: forwarded userEmail carries no marker",
          len(c) == 3 and c[0]["text"] == USEREMAIL and not any(b.get("cache_control") for b in c),
          _texts(o))
    o = _with_prompt(_new_shape(), "[wirescope:replace claudemd be brief]\n" + PROMPT)
    t._relocate_env_to_tail(o)
    check("ws replace claudemd: no marker in messages[0]", _msg0_marked(o) == [])
    o = _with_prompt(_new_shape(msg_markers=2), "[wirescope:omit claudemd]\n" + PROMPT)
    t._relocate_env_to_tail(o)
    check("ws omit claudemd at budget: donor keeps its marker, none migrated",
          o["messages"][2]["content"][-1].get("cache_control") == _cc() and _msg0_marked(o) == [])
    o = _with_prompt(_new_shape(), "[wirescope:omit useremail]\n" + PROMPT)
    t._relocate_env_to_tail(o)
    check("ws omit useremail only: marker still added", _msg0_marked(o) == [1])
    o = _with_prompt(_new_shape(), "[wirescope:omit claudemd]\n[wirescope:keep claudemd]\n" + PROMPT)
    t._relocate_env_to_tail(o)
    check("ws omit then keep claudemd: marker still added", _msg0_marked(o) == [1])
    saved = t.WS_OMIT
    t.WS_OMIT = False
    try:
        o = _with_prompt(_new_shape(), "[wirescope:omit claudemd]\n" + PROMPT)
        t._relocate_env_to_tail(o)
    finally:
        t.WS_OMIT = saved
    check("ws omit claudemd with WS_OMIT=0 (omit will not run): marker still added",
          _msg0_marked(o) == [1])
    o = _new_shape()
    o["system"][1]["text"] += "\n[wirescope:omit claudemd]"
    o["messages"].insert(0, {"role": "user", "content": "This session is being continued."})
    o["messages"].insert(1, {"role": "assistant", "content": [{"type": "text", "text": "ok"}]})
    t._relocate_env_to_tail(o)
    t._ws_omit(o)
    c = o["messages"][2]["content"]
    check("ws omit claudemd, bundle past messages[0] (omit cannot drop it): marker still added",
          c[0]["text"] == CLAUDEMD.replace("/Users/u/.claude/", "").replace("/Users/u/wt-feature-x/", "")
          and c[1].get("cache_control") == _cc(), [b.get("cache_control") for b in c])
    o = _old_shape()
    o["messages"][0]["content"][1]["text"] = "[wirescope:omit claudemd]\n" + PROMPT
    t._relocate_env_to_tail(o)
    check("ws omit claudemd, old shape: unchanged, bundle still marked", _msg0_marked(o) == [0])


def test_relocate_ws_claudemd_sticky_agent():
    meta = {"user_id": json.dumps({"session_id": "sess-t27-sticky"})}
    o1 = _with_prompt(_new_shape(), "[wirescope:omit claudemd]\n" + PROMPT)
    o1["metadata"] = meta
    t._relocate_env_to_tail(o1, agent_id="agent-t27")
    o2 = _new_shape()
    o2["metadata"] = meta
    o2["messages"][0]["content"][-1]["text"] = "continue"
    t._relocate_env_to_tail(o2, agent_id="agent-t27")
    check("ws omit claudemd, continuation turn of the same agent: no marker",
          _msg0_marked(o2) == [], _msg0_marked(o2))
    o3 = _new_shape()
    o3["metadata"] = meta
    t._relocate_env_to_tail(o3)
    check("ws omit claudemd remembered per agent only: main line still marked",
          _msg0_marked(o3) == [1])


def test_block_label():
    check("report label: standalone block", report._block_label({"type": "text", "text": CLAUDEMD})
          == "claudeMd bundle")
    check("report label: old section", report._block_label({"type": "text", "text": OLD_BUNDLE})
          == "claudeMd bundle")
    check("report label: userEmail block stays a reminder",
          report._block_label({"type": "text", "text": USEREMAIL}) == "system-reminder")


if __name__ == "__main__":
    test_detector()
    test_composition_new_shape()
    test_composition_old_shape()
    test_relocate_new_shape()
    test_relocate_new_shape_idempotent_and_deterministic()
    test_relocate_new_shape_nothing_to_move()
    test_relocate_new_shape_no_useremail()
    test_relocate_new_shape_budget()
    test_relocate_old_shape_unchanged()
    test_relocate_new_shape_date_scope()
    test_relocate_ws_claudemd_no_marker()
    test_relocate_ws_claudemd_sticky_agent()
    test_block_label()
    if FAILS:
        print(f"{len(FAILS)} FAILED")
        sys.exit(1)
    print("ALL CLAUDEMD-BLOCK TESTS PASSED")
