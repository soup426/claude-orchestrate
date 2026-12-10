#!/usr/bin/env bash
# Cases for agent-spawn-guard.sh: the fixer may start only worker, worker-canary, reviewer and security; anything else,
# and input it cannot read, is denied (exit 2).
cd "$(dirname "$0")/.." || exit 2
G=$PWD/hooks/agent-spawn-guard.sh
fails=0
s() { printf '%s' "$1" | "$G" >/dev/null 2>&1; echo $?; }
check() { # name, want exit code, input
  got=$(s "$3"); [ "$got" = "$2" ] || { echo "WRONG $1: want=$2 got=$got"; fails=$((fails+1)); }
}
for t in worker worker-canary reviewer security; do
  check "allow $t" 0 "{\"tool_name\":\"Agent\",\"tool_input\":{\"subagent_type\":\"$t\",\"prompt\":\"x\"}}"
  check "allow $t via Task" 0 "{\"tool_name\":\"Task\",\"tool_input\":{\"subagent_type\":\"$t\",\"prompt\":\"x\"}}"
done
for t in fixer general-purpose Explore fork Worker 'reviewer ' verifier; do
  check "deny $t" 2 "{\"tool_name\":\"Agent\",\"tool_input\":{\"subagent_type\":\"$t\",\"prompt\":\"x\"}}"
done
check "deny fixer via Task"        2 '{"tool_name":"Task","tool_input":{"subagent_type":"fixer"}}'
check "deny missing subagent_type" 2 '{"tool_name":"Agent","tool_input":{"prompt":"x"}}'
check "deny empty subagent_type"   2 '{"tool_name":"Agent","tool_input":{"subagent_type":""}}'
check "deny non-string type"       2 '{"tool_name":"Agent","tool_input":{"subagent_type":["worker"]}}'
check "allow background worker"    0 '{"tool_name":"Agent","tool_input":{"subagent_type":"worker","description":"d","prompt":"x","run_in_background":true}}'
check "deny mode field"            2 '{"tool_name":"Agent","tool_input":{"subagent_type":"worker","prompt":"x","mode":"bypassPermissions"}}'
check "deny model field"           2 '{"tool_name":"Agent","tool_input":{"subagent_type":"reviewer","prompt":"x","model":"opus"}}'
check "deny isolation field"       2 '{"tool_name":"Agent","tool_input":{"subagent_type":"worker","prompt":"x","isolation":"worktree"}}'
check "deny trailing newline"      2 '{"tool_name":"Agent","tool_input":{"subagent_type":"worker\n"}}'
check "deny trailing newlines"     2 '{"tool_name":"Agent","tool_input":{"subagent_type":"worker\n\n\n"}}'
check "deny embedded NUL"          2 '{"tool_name":"Agent","tool_input":{"subagent_type":"wor\u0000ker"}}'
check "deny tool_input not object" 2 '{"tool_name":"Agent","tool_input":"worker"}'
check "deny malformed input"       2 'not json'
check "deny empty input"           2 ''
echo "spawn guard cases done fails=$fails"
[ "$fails" -eq 0 ]
