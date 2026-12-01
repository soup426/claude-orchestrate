#!/usr/bin/env bash
# Tests for scripts/grade with a fake claude and a fake x2t. Usage: bash tests/test_grade.sh [grade path]
G=${1:-$(cd "$(dirname "$0")/.." && pwd)/scripts/grade}
W=$(mktemp -d) || exit 2; trap 'rm -rf "$W"' EXIT
n=0 fails=0
ok() { n=$((n+1)); if eval "$2"; then :; else echo "WRONG: $1"; fails=$((fails+1)); fi; }

# Fake claude: logs argv, the isolation env, its cwd and every file it can see, then prints a report.
mkdir -p "$W/bin" "$W/log"
cat > "$W/bin/claude" <<'EOF'
#!/usr/bin/env bash
d=$(mktemp -d "$FAKE_LOG/run.XXXXXX")
printf '%s\n' "$@" > "$d/argv"
printf 'MDS=%s MEM=%s\n' "${CLAUDE_CODE_DISABLE_CLAUDE_MDS-}" "${CLAUDE_CODE_DISABLE_AUTO_MEMORY-}" > "$d/env"
pwd > "$d/cwd"
find . -mindepth 1 | sort > "$d/files"
echo "SCORE: ${FAKE_SCORE:-80}/100"
echo "report body"
EOF
# Fake x2t: parses params.xml as real XML (so bad escaping fails) and writes a PDF where m_sFileTo says.
mkdir -p "$W/x2t"
cat > "$W/x2t/x2t" <<'EOF'
#!/usr/bin/env bash
exec python3 -I -c 'import sys, xml.etree.ElementTree as E; open(E.parse(sys.argv[1]).find("m_sFileTo").text, "w").write("%PDF-1.4 fake")' "$1"
EOF
chmod +x "$W/bin/claude" "$W/x2t/x2t"
export FAKE_LOG=$W/log GRADE_CLAUDE=$W/bin/claude GRADE_X2T=$W/x2t/x2t GRADE_FONTS=$W/fonts

# Inputs, plus a secret beside them that must never reach the packet.
mkdir -p "$W/in/work/sub" "$W/in/assign"
echo "Write 500 words on X. Rubric: thesis 50, evidence 50." > "$W/in/assign/assignment.md"
echo "rubric" > "$W/in/assign/rubric.txt"
echo "my essay" > "$W/in/work/essay.md"
echo "appendix" > "$W/in/work/sub/appendix.txt"
echo "PK fake docx" > "$W/in/report.docx"
echo "SECRET" > "$W/in/secret.txt"
mkdir -p "$W/outside/docs"; echo "OUTSIDE" > "$W/outside/docs/key.txt"
ln -s "$W/in/secret.txt" "$W/in/work/link.txt"        # file link inside a passed folder: dropped
ln -s "$W/outside" "$W/in/work/sub/lnk"                # nested dir link: dropped
mkfifo "$W/in/work/sub/pipe"                           # special file: dropped
ln -s "$W/in/work/essay.md" "$W/in/top-link.md"        # a link the user passed by name: followed
mkdir -p "$W/in/work/.git" "$W/in/work/sub/.git"         # dotfiles at any depth inside a passed folder: dropped
echo d > "$W/in/work/.hidden"; echo d > "$W/in/work/.git/cfg"; echo d > "$W/in/work/sub/.hidden"; echo d > "$W/in/work/sub/.git/cfg"

# 1. One grader: isolation flags, env, neutral cwd, only the given files.
out=$(bash "$G" "$W/in/assign" "$W/in/work" "$W/in/report.docx" 2>&1); rc=$?
ok "exit 0 on a normal run (rc=$rc, out: $out)" '[ "$rc" -eq 0 ]'
runs=("$W"/log/run.*)
ok "exactly one grader run" '[ ${#runs[@]} -eq 1 ]'
r=${runs[0]}
for flag in -p --setting-sources --strict-mcp-config --disable-slash-commands --no-session-persistence --system-prompt-file --tools; do
  ok "flag $flag passed" 'command grep -qx -- "$flag" "$r/argv"'
done
ok "setting sources is empty" '[ "$(command grep -A1 -x -- --setting-sources "$r/argv" | tail -1)" = "" ]'
ok "tools are read-only (Read, Glob, Grep only)" '[ "$(command grep -A1 -x -- --tools "$r/argv" | tail -1)" = "Read,Glob,Grep" ]'
ok "no Bash, Edit, Write or Web tools" '! command grep -qE "Bash|Edit|Write|Web" "$r/argv"'
ok "CLAUDE.md and auto-memory disabled by env" '[ "$(cat "$r/env")" = "MDS=1 MEM=1" ]'
ok "cwd is a neutral grade.* dir" '[[ $(cat "$r/cwd") =~ /grade\.[A-Za-z0-9]+$ ]] && [[ $(cat "$r/cwd") != *claude* ]]'
ok "assignment files present" 'command grep -qx "./assignment/assignment.md" "$r/files" && command grep -qx "./assignment/rubric.txt" "$r/files"'
ok "work files present, subdir kept" 'command grep -qx "./work/essay.md" "$r/files" && command grep -qx "./work/sub/appendix.txt" "$r/files"'
ok "docx converted to pdf, original removed" 'command grep -qx "./work/report.pdf" "$r/files" && ! command grep -q "report.docx" "$r/files"'
ok "nothing else in the packet" '[ "$(command grep -cvE "^\./(assignment|work)(/|$)" "$r/files")" -eq 0 ]'
ok "links and special files inside a passed folder dropped" '! command grep -qE "link\.txt|lnk|pipe" "$r/files"'
ok "nothing from outside the folders copied in" '! command grep -qE "secret|key\.txt" "$r/files"'
ok "dotfiles at any depth dropped" '! command grep -qE "/\.(hidden|git)" "$r/files"'
ok "dropped entries named on stderr" '[[ $out == *link.txt* && $out == *lnk* && $out == *pipe* ]]'
ok "permission mode dontAsk" '[ "$(command grep -A1 -x -- --permission-mode "$r/argv" | tail -1)" = dontAsk ]'
ok "report printed" '[[ $out == *"SCORE: 80/100"* && $out == *"report body"* ]]'
ok "packet deleted afterwards" '[ ! -e "$(cat "$r/cwd")" ]'
ok "system prompt file is the grader prompt" '[[ $(command grep -A1 -x -- --system-prompt-file "$r/argv" | tail -1) == */grader.md ]]'

# 1b. A link passed by name is followed, an odd docx name converts, control characters are stripped from the report.
rm -rf "$W"/log/run.*
echo "PK" > "$W/in/we&ird <x>.docx"
out=$(FAKE_SCORE=$'70\e[31m' bash "$G" "$W/in/assign" "$W/in/top-link.md" "$W/in/we&ird <x>.docx" 2>&1); rc=$?
r=$(echo "$W"/log/run.*)
esc=$(printf %s "$out" | tr -cd '\033' | wc -c)
ok "top-level link copied as a real file" 'command grep -qx "./work/top-link.md" "$r/files"'
ok "name with & < > converts (rc=$rc)" '[ "$rc" -eq 0 ] && command grep -qx "./work/we&ird <x>.pdf" "$r/files"'
ok "escape characters stripped from the report" '[ "$esc" -eq 0 ] && [[ $out == *"SCORE: 70"* ]]'

# 2. -n 2: two separate runs and a score summary.
rm -rf "$W"/log/run.*
out=$(bash "$G" -n 2 "$W/in/assign/assignment.md" "$W/in/work/essay.md" 2>&1); rc=$?
runs=("$W"/log/run.*)
ok "-n 2 exits 0" '[ "$rc" -eq 0 ]'
ok "-n 2 gives two runs" '[ ${#runs[@]} -eq 2 ]'
ok "-n 2 prints both reports and a summary line" '[ "$(command grep -c "^SCORE: 80/100" <<<"$out")" -eq 2 ] && command grep -q "^Scores: 80/100, 80/100" <<<"$out"'
ok "the two runs had different packets" '[ "$(cat "${runs[0]}/cwd")" != "$(cat "${runs[1]}/cwd")" ]'

# 3. Errors. Every one must also leave no temp folder behind.
rm -rf "$W"/log/run.*
before=$(ls -d /tmp/grade.* 2>/dev/null | wc -l)
mkdir -p "$W/in/empty"
out=$(bash "$G" "$W/in/assign" "$W/in/empty" 2>&1); rc=$?
ok "empty work folder fails with a message" '[ "$rc" -ne 0 ] && [[ $out == *"no work files"* ]]'
out=$(bash "$G" "$W/in/assign" "$W/in/nope.md" 2>&1); rc=$?
ok "missing work file fails" '[ "$rc" -ne 0 ] && [[ $out == *nope.md* ]]'
ok "missing file means no grader ran" '! compgen -G "$W/log/run.*" >/dev/null'
out=$(bash "$G" "$W/in/assign" 2>&1); rc=$?
ok "one argument is a usage error" '[ "$rc" -eq 2 ]'
out=$(bash "$G" -n 9 "$W/in/assign" "$W/in/work" 2>&1); rc=$?
ok "-n out of range is a usage error" '[ "$rc" -eq 2 ]'
mkdir -p "$W/in/dup1" "$W/in/dup2"; echo a > "$W/in/dup1/same.md"; echo b > "$W/in/dup2/same.md"
out=$(bash "$G" "$W/in/assign" "$W/in/dup1/same.md" "$W/in/dup2/same.md" 2>&1); rc=$?
ok "two work files with the same name fail" '[ "$rc" -ne 0 ] && [[ $out == *same.md* ]]'
printf '#!/usr/bin/env bash\nexit 1\n' > "$W/x2t/x2t"
out=$(bash "$G" "$W/in/assign" "$W/in/report.docx" 2>&1); rc=$?
ok "failed conversion fails the run" '[ "$rc" -ne 0 ] && [[ $out == *report.docx* ]]'
ok "no temp folder left after the failing runs" '[ "$(ls -d /tmp/grade.* 2>/dev/null | wc -l)" -eq "$before" ]'

echo "$n checks, $fails failed"
[ "$fails" -eq 0 ]
