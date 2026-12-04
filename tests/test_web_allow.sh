#!/usr/bin/env bash
# Tests for hooks/web_allow.py. Usage: bash tests/test_web_allow.sh [hook path]
# The hook lets the researcher's WebFetch and WebSearch through without the auto mode classifier, because
# sandbox_wrap.py rewrites any Bash call in the same response and auto mode then voids its verdict on them.
H=${1:-$(cd "$(dirname "$0")/.." && pwd)/hooks/web_allow.py}
n=0 fails=0
decide() {  # decide <raw stdin>: prints allow, pass (no output) or other:<output>
  local out; out=$(printf '%s' "$1" | python3 -I "$H" 2>/dev/null); local rc=$?
  if [ -z "$out" ] && [ "$rc" = 0 ]; then echo pass
  elif [ "$rc" = 0 ] && [ "$(jq -r '.hookSpecificOutput.permissionDecision' <<<"$out" 2>/dev/null)" = allow ] \
       && [ "$(jq -r '.hookSpecificOutput | has("updatedInput")' <<<"$out")" = false ]; then echo allow
  else echo "other:rc=$rc:$out"; fi
}
t() { n=$((n+1)); got=$(decide "$2"); [ "$got" = "$1" ] || { echo "WRONG want $1 got $got: $3"; fails=$((fails+1)); }; }
j() { printf '{"session_id":"s","hook_event_name":"PreToolUse","tool_name":"%s","tool_input":{"url":"https://example.com"}%s}' "$1" "$2"; }
t allow "$(j WebFetch ',"agent_id":"a1","agent_type":"researcher"')" "researcher WebFetch"
t allow "$(j WebSearch ',"agent_id":"a1","agent_type":"researcher"')" "researcher WebSearch"
t pass "$(j WebFetch ',"agent_id":"a1","agent_type":"Explore"')" "Explore keeps auto mode review (no network role)"
t pass "$(j WebFetch ',"agent_id":"a1","agent_type":"reviewer"')" "reviewer"
t pass "$(j WebFetch ',"agent_id":"a1","agent_type":"security"')" "security"
t pass "$(j WebFetch ',"agent_id":"a1","agent_type":"worker"')" "worker"
t pass "$(j WebFetch ',"agent_id":"a1","agent_type":"general-purpose"')" "general-purpose"
t pass "$(j WebFetch ',"agent_id":"a1","agent_type":"verifier"')" "verifier (Playwright is a separate decision)"
t pass "$(j WebFetch ',"agent_type":"researcher"')" "agent_type without agent_id is the main session (--agent), not a subagent"
t pass "$(j WebFetch '')" "main session"
t pass "$(j Bash ',"agent_id":"a1","agent_type":"researcher"')" "researcher Bash is sandbox_wrap's job"
t pass "$(j Read ',"agent_id":"a1","agent_type":"researcher"')" "researcher Read"
t pass "$(j mcp__playwright__browser_navigate ',"agent_id":"a1","agent_type":"researcher"')" "other tools"
t pass "$(j WebFetchX ',"agent_id":"a1","agent_type":"researcher"')" "tool name must match exactly"
t pass "$(j WebFetch ',"agent_id":"a1","agent_type":"researcher2"')" "agent type must match exactly"
t pass "$(j WebFetch ',"agent_id":"a1","agent_type":["researcher"]')" "a non-string agent type falls through"
t pass 'not json' "garbage input falls through to normal review"
t pass '[]' "a JSON array falls through"
t pass '' "empty input falls through"
echo "$((n-fails))/$n passed"
[ "$fails" -eq 0 ]
