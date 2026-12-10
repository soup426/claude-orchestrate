#!/usr/bin/env bash
# Tests for the stop-early judge: the Stop prompt hook in snippets/settings-gates.json.
# Usage: bash tests/test_stop_judge.sh
# Offline: the snippet holds one Stop prompt hook on Sonnet with the wording the design needs.
# Live (STOP_JUDGE_LIVE=1, calls Claude once per fixture): scripts/stop_judge_eval.py must agree with every
# label in tests/fixtures/stop_judge.jsonl.
cd "$(dirname "$0")/.." || exit 2
S=snippets/settings-gates.json
n=0 fails=0
ok() { n=$((n+1)); [ "$1" = 0 ] || { echo "WRONG: $2"; fails=$((fails+1)); }; }

hook=$(jq -c '[.hooks.Stop[].hooks[] | select(.type == "prompt")] | if length == 1 then .[0] else empty end' "$S" 2>/dev/null)
[ -n "$hook" ]; ok $? "exactly one Stop prompt hook in $S"
p=$(jq -r '.prompt // ""' <<<"$hook")
[ "$(jq -r '.model // ""' <<<"$hook")" = sonnet ]; ok $? "model is sonnet (never the default background model)"
t=$(jq -r '.timeout // 0' <<<"$hook"); t=${t:-0}; [ "$t" -ge 20 ] && [ "$t" -le 60 ]; ok $? "timeout between 20 and 60 seconds"
for w in '$ARGUMENTS' 'last_assistant_message' 'stop_hook_active' 'wait-list' 'login' 'touch' 'only the user' \
         'safety hook' 'scope limit' 'background' 'never the user'"'"'s go' '"ok": true' '"ok": false'; do
  grep -qiF -- "$w" <<<"$p"; ok $? "prompt mentions: $w"
done
# The review gate must still be there: the judge is added beside it, not instead of it.
jq -e '[.hooks.Stop[].hooks[] | select(.command? // "" | test("review-stop-gate"))] | length == 1' "$S" >/dev/null 2>&1
ok $? "review-stop-gate entry kept"
[ -f tests/fixtures/stop_judge.jsonl ] && jq -e -s 'length >= 10 and all(.want == "block" or .want == "allow")' tests/fixtures/stop_judge.jsonl >/dev/null 2>&1
ok $? "fixtures exist, 10 or more, each labeled block or allow"

# Malformed cases and a missing claude binary give error rows and exit 1, never a traceback (no model is called).
W=$(mktemp -d) || exit 2; trap 'rm -rf "$W"' EXIT
printf '%s\n' 'not json' '{"id":"no-msg","want":"block"}' '{"id":"bad-want","want":"Block","last_assistant_message":"x"}' \
  '{"id":"bad-group","group":["x"],"want":"allow","last_assistant_message":"x"}' \
  '{"id":"ok-shape","want":"allow","last_assistant_message":"done"}' > "$W/bad.jsonl"
out=$(PATH=/nonexistent "$(command -v python3)" -I scripts/stop_judge_eval.py "$W/bad.jsonl" 2>&1); rc=$?
[ "$rc" = 1 ] && ! grep -q Traceback <<<"$out" && [ "$(grep -c '^ERROR ' <<<"$out")" = 4 ] && grep -q 'DISAGREE ok-shape' <<<"$out"
ok $? "malformed cases and missing claude: 4 ERROR rows, 1 DISAGREE, exit 1, no traceback"

if [ "${STOP_JUDGE_LIVE:-0}" = 1 ]; then
  python3 -I scripts/stop_judge_eval.py tests/fixtures/stop_judge.jsonl; ok $? "live: judge agrees with every fixture label"
fi
echo "stop judge: $((n - fails))/$n passed"
[ "$fails" -eq 0 ]
