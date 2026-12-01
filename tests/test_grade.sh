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
printf 'CFG=%s TOK=%s\n' "${CLAUDE_CONFIG_DIR-unset}" "${CLAUDE_CODE_OAUTH_TOKEN-unset}" > "$d/auth"
[ -n "${CLAUDE_CONFIG_DIR-}" ] && find "$CLAUDE_CONFIG_DIR" -mindepth 1 > "$d/cfgfiles"
pwd > "$d/cwd"
find . -mindepth 1 | sort > "$d/files"
echo $$ > "$d/pid"
[ -n "${FAKE_SLEEP-}" ] && exec sleep "$FAKE_SLEEP"
echo "SCORE: ${FAKE_SCORE:-80}/100"
printf 'report body%s\n' "${FAKE_EXTRA-}"
EOF
# Fake x2t: parses params.xml as real XML (so bad escaping fails) and writes a PDF where m_sFileTo says.
mkdir -p "$W/x2t"
cat > "$W/x2t/x2t" <<'EOF'
#!/usr/bin/env bash
exec python3 -I -c 'import sys, xml.etree.ElementTree as E; open(E.parse(sys.argv[1]).find("m_sFileTo").text, "w").write("%PDF-1.4 fake")' "$1"
EOF
chmod +x "$W/bin/claude" "$W/x2t/x2t"
# A throwaway HOME, so the real ~/.config/grade/oauth-token never takes part; UTF-8 for the $'\u..' inputs.
export FAKE_LOG=$W/log GRADE_CLAUDE=$W/bin/claude GRADE_X2T=$W/x2t/x2t GRADE_FONTS=$W/fonts HOME=$W/home LC_ALL=C.UTF-8
unset CLAUDE_CONFIG_DIR CLAUDE_CODE_OAUTH_TOKEN GRADE_TOKEN_FILE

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
ok "no token file: login config used as is" '[ "$(cat "$r/auth")" = "CFG=unset TOK=unset" ]'
ok "no token file: says the email will reach the grader" '[[ $out == *"no token file"* ]]'

# 1c. Bidi overrides, C1 controls (as characters and as a raw byte) are stripped too, ordinary text survives.
rm -rf "$W"/log/run.*
out=$(FAKE_EXTRA=$' x\u202ey\u2066z\u0085w\x9bv é' bash "$G" "$W/in/assign" "$W/in/work/essay.md" 2>/dev/null)
bad=$(printf %s "$out" | python3 -I -c 'import sys, re; t = sys.stdin.buffer.read(); print(len(re.findall("[\u0080-\u009f\u202a-\u202e\u2066-\u2069]", t.decode("utf-8", "replace"))) + t.count(b"\x9b"))')
ok "bidi and C1 characters stripped" '[ "$bad" -eq 0 ] && [[ $out == *"report body xyzwv é"* || $out == *"report body xyzw"*"v é"* ]]'

# 1d. With a token file: an empty config dir outside the packet, the token only in the environment.
rm -rf "$W"/log/run.*
printf 'fake-token-123\n' > "$W/token"; chmod 600 "$W/token"
out=$(GRADE_TOKEN_FILE=$W/token bash "$G" "$W/in/assign" "$W/in/work/essay.md" 2>&1); rc=$?
r=$(echo "$W"/log/run.*)
cfg=$(sed -n 's/^CFG=\([^ ]*\) .*/\1/p' "$r/auth")
ok "token run exits 0" '[ "$rc" -eq 0 ]'
ok "token passed in the environment, newline trimmed" '[[ $(cat "$r/auth") == *" TOK=fake-token-123" ]]'
ok "token never in argv" '! command grep -q fake-token "$r/argv"'
ok "config dir is set, empty, and outside the packet" '[ "$cfg" != unset ] && [ ! -s "$r/cfgfiles" ] && [[ $cfg != "$(cat "$r/cwd")"* ]]'
ok "config dir removed afterwards" '[ ! -e "$cfg" ]'
ok "mode 600 token: no warnings" '[[ $out != *"no token file"* && $out != *"readable by"* ]]'
chmod 604 "$W/token"
out=$(GRADE_TOKEN_FILE=$W/token bash "$G" "$W/in/assign" "$W/in/work/essay.md" 2>&1)
ok "other-readable token warns" '[[ $out == *"readable by"* && $out != *fake-token* ]]'
chmod 600 "$W/token"; mkdir -p "$W/home/.config/grade"; ln -s "$W/token" "$W/home/.config/grade/oauth-token"
rm -rf "$W"/log/run.*
out=$(bash "$G" "$W/in/assign" "$W/in/work/essay.md" 2>&1); rc=$?
r=$(echo "$W"/log/run.*)
ok "default path, symlinked 600 token: used, no warnings" '[ "$rc" -eq 0 ] && [[ $(cat "$r/auth") == *" TOK=fake-token-123" && $out != *"readable by"* ]]'
rm "$W/home/.config/grade/oauth-token"
rm -rf "$W"/log/run.*
out=$(GRADE_TOKEN_FILE=$W/typo-token bash "$G" "$W/in/assign" "$W/in/work/essay.md" 2>&1); rc=$?
ok "GRADE_TOKEN_FILE set but missing fails before any grader" '[ "$rc" -ne 0 ] && [[ $out == *typo-token* ]] && ! compgen -G "$W/log/run.*" >/dev/null'
printf 'bad token with spaces\n' > "$W/badtoken"
out=$(GRADE_TOKEN_FILE=$W/badtoken bash "$G" "$W/in/assign" "$W/in/work/essay.md" 2>&1); rc=$?
ok "malformed token file fails without printing it" '[ "$rc" -ne 0 ] && [[ $out != *"bad token"* ]]'

# 1e. TERM while graders run: both graders stop and the temp folder goes.
rm -rf "$W"/log/run.*
FAKE_SLEEP=30 bash "$G" -n 2 "$W/in/assign" "$W/in/work/essay.md" >/dev/null 2>&1 & gp=$!
for _ in $(seq 50); do [ "$(compgen -G "$W/log/run.*/pid" | wc -l)" -eq 2 ] && break; sleep 0.1; done
tdir=$(dirname "$(dirname "$(cat "$(compgen -G "$W/log/run.*/cwd" | head -1)")")")   # cwd is <tmp>/pN/grade.X
kill -TERM "$gp"; wait "$gp" 2>/dev/null; sleep 0.3
alive=0; for p in "$W"/log/run.*/pid; do kill -0 "$(cat "$p")" 2>/dev/null && alive=$((alive+1)); done
ok "TERM stops both graders" '[ "$alive" -eq 0 ]'
ok "TERM removes the temp folder ($tdir)" '[[ $tdir == /tmp/grade.* ]] && [ ! -e "$tdir" ]'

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
