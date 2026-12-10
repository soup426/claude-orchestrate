#!/usr/bin/env bash
# Checks the agent files' frontmatter and two prompt rules. Usage: bash tests/test_agents.sh [agents dir]
A=${1:-$(cd "$(dirname "$0")/.." && pwd)/agents}
n=0 fails=0
bad() { echo "WRONG: $1"; fails=$((fails+1)); }
for f in "$A"/*.md; do
  n=$((n+2))
  [ "$(head -n1 "$f")" = "---" ] && [ "$(sed -n '2,$p' "$f" | grep -c '^---$')" -ge 1 ] || { bad "$(basename "$f") has no frontmatter"; continue; }
  e=$(sed -n '2,/^---$/{s/^effort: *//p}' "$f")
  # researcher may run medium (effort trial since 2026-12-09); every other role high or xhigh
  case "$e" in
    high|xhigh) ;;
    medium) [ "$(basename "$f")" = researcher.md ] || bad "$(basename "$f") effort is 'medium', only researcher.md may be medium" ;;
    *) bad "$(basename "$f") effort is '${e:-unset}', want high or xhigh (researcher: medium too)" ;;
  esac
  m=$(sed -n '2,/^---$/{s/^model: *//p}' "$f")
  [ "$m" = sonnet ] || bad "$(basename "$f") model is '${m:-unset}', want sonnet"
done
# sandbox_wrap.py rewrites these roles' Bash calls; auto mode then voids its review of every other call in the
# same response ("gave no verdict"). Web and browser calls must not share a response with Bash.
for r in researcher verifier; do
  n=$((n+1)); grep -q 'Bash call in a response of its own' "$A/$r.md" || bad "$r.md lacks the Bash-alone rule"
done
echo "$((n-fails))/$n passed"
[ "$fails" -eq 0 ]
