#!/usr/bin/env python3
"""PreToolUse hook (researcher frontmatter, matcher WebFetch|WebSearch): allow the researcher's web calls itself.

sandbox_wrap.py rewrites every Bash call of the researcher (updatedInput). When a response holds that Bash call and a
web call, auto mode voids its review of the web call ("gave no verdict ... another call in this response was
changed"), and the call is lost. A hook allow needs no classifier verdict, so nothing can void it. The researcher's
Bash already reaches the network inside the sandbox without classifier review, so this opens no new way out.
Anything else (other roles, the main session, other tools, bad input) gets no output: normal permission checks run.
"""
import json, sys

ALLOW = {"researcher": ("WebFetch", "WebSearch")}

try:
    d = json.load(sys.stdin)
    role = d.get("agent_type") if d.get("agent_id") else None   # agent_type alone also marks a --agent main session
    tool = d.get("tool_name")
    allowed = isinstance(role, str) and tool in ALLOW.get(role, ())
except Exception:
    sys.exit(0)
if allowed:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                             "permissionDecisionReason": f"web_allow ({role})"}}))
