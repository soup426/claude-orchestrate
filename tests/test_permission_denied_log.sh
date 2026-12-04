#!/usr/bin/env bash
# Tests for hooks/permission_denied_log.py. Usage: bash tests/test_permission_denied_log.sh [hook path]
# The hook records each auto mode denial (who, which tool, why) so refused agent calls can be counted later. It never
# records the tool input, prints nothing and always exits 0.
H=${1:-$(cd "$(dirname "$0")/.." && pwd)/hooks/permission_denied_log.py}
W=$(mktemp -d) || exit 2; trap 'chmod -R u+w "$W" 2>/dev/null; rm -rf "$W"' EXIT
L=$W/.local/state/orchestrate/permission-denied.jsonl
n=0 fails=0
ok() { n=$((n+1)); [ "$2" = "$3" ] || { echo "WRONG $1: want [$3] got [$2]"; fails=$((fails+1)); }; }
fire() { printf '%s' "$1" | HOME=$W python3 -I "$H"; echo "rc=$?"; }
j() { jq -cn --arg r "$2" --arg c "$3" "{session_id:\"s1\",hook_event_name:\"PermissionDenied\",tool_name:\"Bash\",tool_input:{command:\$c},tool_use_id:\"t1\",reason:\$r} + $1"; }

ok "subagent denial: silent, rc 0" "$(fire "$(j '{agent_id:"a1",agent_type:"reviewer"}' "not allowed" "echo TOKEN=abc123")")" "rc=0"
ok "one line written" "$(wc -l < "$L" | tr -d ' ')" 1
ok "fields" "$(tail -1 "$L" | jq -c '{session,agent,tool,reason}')" '{"session":"s1","agent":"reviewer","tool":"Bash","reason":"not allowed"}'
ok "has a timestamp" "$(tail -1 "$L" | jq -r '.ts | test("^20[0-9-]+T")')" true
ok "tool input never logged" "$(grep -c 'TOKEN' "$L")" 0
ok "log is private" "$(stat -c %a "$L")" 600
fire "$(j '{}' "denied" "ls")" >/dev/null
ok "main session is 'main'" "$(tail -1 "$L" | jq -r .agent)" main
fire "$(j '{agent_id:"a1",agent_type:"researcher"}' "blocked: echo TOKEN=abc123 would leak" "echo TOKEN=abc123")" >/dev/null
ok "the command quoted inside the reason is cut out" "$(tail -1 "$L" | jq -r .reason)" "blocked: <command> would leak"
fire "$(j '{}' "$(printf 'x%.0s' $(seq 1 500))" "ls")" >/dev/null
ok "reason capped at 200 chars" "$(tail -1 "$L" | jq -r '.reason | length')" 200
before=$(wc -l < "$L")
ok "non-JSON input: silent, rc 0" "$(fire 'not json')" "rc=0"
ok "a JSON array: silent, rc 0" "$(fire '[]')" "rc=0"
ok "bad input writes nothing" "$(wc -l < "$L")" "$before"
mv "$L" "$L.real"; ln -s "$W/target" "$L"
ok "a symlink at the log path: silent, rc 0" "$(fire "$(j '{}' "denied" "ls")")" "rc=0"
ok "a symlink at the log path is not followed" "$(cat "$W/target" 2>/dev/null | wc -l | tr -d ' ')" 0
rm "$L"; mv "$L.real" "$L"; chmod 644 "$L"; fire "$(j '{}' "denied" "ls")" >/dev/null
ok "an existing wider log is set back to 600" "$(stat -c %a "$L")" 600
rm -rf "$W/fresh"; HOME=$W/fresh python3 -I "$H" <<<"$(j '{}' "denied" "ls")"
ok "a new log directory is private" "$(stat -c %a "$W/fresh/.local/state/orchestrate")" 700
chmod 555 "$W/.local/state/orchestrate"
ok "unwritable log dir: silent, rc 0" "$(fire "$(j '{}' "denied" "ls")")" "rc=0"
echo "permission-denied-log cases=$n fails=$fails"; [ "$fails" -eq 0 ]
