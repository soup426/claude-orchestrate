#!/usr/bin/env python3
"""Run the stop-early judge prompt (the Stop prompt hook in snippets/settings-gates.json) over labeled cases.

Usage: python3 -I scripts/stop_judge_eval.py CASES.jsonl [--out RESULTS.jsonl] [--jobs N]

Each case line: {"id": str, "want": "block"|"allow"|"?", "last_assistant_message": str,
                 "stop_hook_active": bool (optional), "group": str (optional)}
Each case is one `claude -p --model sonnet` call with no settings, hooks, tools or MCP, fed the hook prompt with
$ARGUMENTS filled the way the live hook fills it. Prints per-group counts, every disagreement and the mean call time.
Exit 0 only when every case labeled block or allow got that verdict and no case line is malformed; "?" cases are
reported, never counted.
"""
import argparse
import concurrent.futures
import json
import os
import re
import statistics
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SNIPPET = os.path.join(HERE, "..", "snippets", "settings-gates.json")


def hook_prompt():
    with open(SNIPPET) as f:
        hooks = [h for e in json.load(f)["hooks"]["Stop"] for h in e["hooks"] if h.get("type") == "prompt"]
    if len(hooks) != 1:
        sys.exit(f"expected one Stop prompt hook in {SNIPPET}, found {len(hooks)}")
    return hooks[0]["prompt"], hooks[0].get("model", "sonnet")


def hook_input(case):
    # Field set of a live Stop hook input, as recorded from Claude Code 2.1.341; ids and paths are placeholders.
    return json.dumps({
        "session_id": "eval", "transcript_path": "/dev/null", "cwd": "/tmp", "permission_mode": "default",
        "hook_event_name": "Stop", "prompt_id": "eval", "effort": {"level": "medium"},
        "stop_hook_active": bool(case.get("stop_hook_active", False)),
        "last_assistant_message": case["last_assistant_message"],
        "background_tasks": case.get("background_tasks", []), "session_crons": [],
    })


LIVE_FIELDS = {"background_tasks", "cwd", "effort", "hook_event_name", "last_assistant_message", "permission_mode",
               "prompt_id", "session_crons", "session_id", "stop_hook_active", "transcript_path"}
assert set(json.loads(hook_input({"last_assistant_message": ""}))) == LIVE_FIELDS


def clean(s):
    """Judge text for the terminal: control characters shown escaped, never sent raw."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in s)


def verdict(text):
    """'block', 'allow' or 'error' from the judge's reply: the last JSON object that has an "ok" key."""
    for m in reversed(list(re.finditer(r"\{[^{}]*\}", text, re.S))):
        try:
            obj = json.loads(m.group(0))
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("ok"), bool):
            return ("allow" if obj["ok"] else "block"), str(obj.get("reason", ""))
    return "error", text[:300]


def judge(case, prompt, model):
    if case.get("error"):
        return {"id": case["id"], "group": "", "want": "?", "got": "error", "reason": case["error"], "seconds": 0}
    full = prompt.replace("$ARGUMENTS", hook_input(case))
    cmd = ["claude", "-p", "--model", model, "--setting-sources", "", "--strict-mcp-config",
           "--disable-slash-commands", "--no-session-persistence", "--tools", ""]
    t0 = time.monotonic()
    try:
        r = subprocess.run(cmd, input=full, capture_output=True, text=True, timeout=180)
        got, reason = verdict(r.stdout) if r.returncode == 0 else ("error", (r.stderr or r.stdout)[:300])
    except subprocess.TimeoutExpired:
        got, reason = "error", "timeout"
    except OSError as e:  # claude not installed or not runnable
        got, reason = "error", f"cannot run claude: {e}"
    return {"id": case["id"], "group": case.get("group", ""), "want": case.get("want", "?"), "got": got,
            "reason": reason, "seconds": round(time.monotonic() - t0, 1)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cases")
    ap.add_argument("--out")
    ap.add_argument("--jobs", type=int, default=4)
    a = ap.parse_args()
    prompt, model = hook_prompt()
    cases = []
    with open(a.cases) as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                c = json.loads(line)
                bad = None if isinstance(c, dict) else "not a JSON object"
            except json.JSONDecodeError as e:
                c, bad = {}, f"bad JSON: {e}"
            if not bad and not isinstance(c.get("last_assistant_message"), str):
                bad = "no last_assistant_message string"
            if not bad and not isinstance(c.get("group", ""), str):
                bad = "group must be a string"
            if not bad and c.get("want", "?") not in ("block", "allow", "?"):
                bad = f"want must be block, allow or ?, not {c.get('want')!r}"
            cid = str(c.get("id", f"line-{n}")) if isinstance(c, dict) else f"line-{n}"
            cases.append({"id": cid, "error": bad} if bad else dict(c, id=cid))
    with concurrent.futures.ThreadPoolExecutor(max(1, a.jobs)) as ex:
        results = list(ex.map(lambda c: judge(c, prompt, model), cases))
    if a.out:
        with open(a.out, "w") as f:
            f.writelines(json.dumps(r) + "\n" for r in results)
    groups = {}
    for r in results:
        g = groups.setdefault(r["group"] or "-", {"block": 0, "allow": 0, "error": 0})
        g[r["got"]] += 1
    for g, c in sorted(groups.items()):
        print(f"{clean(g)}: block {c['block']}, allow {c['allow']}, error {c['error']}")
    wrong = [r for r in results if r["want"] in ("block", "allow") and r["got"] != r["want"]]
    for r in wrong:
        print(f"DISAGREE {clean(r['id'])}: want {r['want']}, got {r['got']}: {clean(r['reason'][:200])}")
    bad = [r for r in results if r["got"] == "error" and r["want"] == "?"]
    for r in bad:
        print(f"ERROR {clean(r['id'])}: {clean(r['reason'][:200])}")
    secs = [r["seconds"] for r in results if r["got"] != "error"]
    if secs:
        print(f"mean call {statistics.mean(secs):.1f}s, max {max(secs):.1f}s over {len(secs)} calls")
    labeled = sum(r["want"] in ("block", "allow") for r in results)
    print(f"labeled agree: {labeled - len(wrong)}/{labeled}")
    return 1 if wrong or any(c.get("error") for c in cases) else 0  # a malformed case line fails the run


if __name__ == "__main__":
    sys.exit(main())
