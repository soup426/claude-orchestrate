#!/usr/bin/env bash
# PreToolUse hook (Agent|Task) in the fixer's frontmatter. Claude Code ignores an Agent(type) allowlist in a subagent's
# tools line, so this keeps the fixer's Agent calls to the four roles its loop needs, with no extra fields (mode, model,
# isolation). A seatbelt, not a boundary: a fixer steered by injected text can still start a worker with any prompt.
# jq decides the exact match (no shell capture, which would drop trailing newlines and NULs). Fails closed: input it
# cannot read, or a missing jq, is a deny (exit 2, reason on stderr).
jq -e '.tool_input | type == "object"
  and (.subagent_type | IN("worker", "worker-canary", "reviewer", "security"))
  and ((keys - ["description", "prompt", "subagent_type", "run_in_background"]) | length == 0)' >/dev/null 2>&1 && exit 0
echo "agent-spawn-guard (fixer): you may start only worker, worker-canary, reviewer or security (exact subagent_type), with only description, prompt, subagent_type and run_in_background. Do the round with those, or stop and report RESULT: STUCK." >&2
exit 2
