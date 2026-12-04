#!/usr/bin/env bash
# Tests for hooks/sandbox_wrap.py. They run the rewritten commands for real, so "read-only" is checked in the kernel,
# not by reading the wrapper's text. Usage: bash tests/test_sandbox.sh [path/to/sandbox_wrap.py]
# Needs bubblewrap with user namespaces; without it the suite prints SKIP and passes (CI sets REQUIRE_SANDBOX=1, which turns the skip into a failure).
H=${1:-$(cd "$(dirname "$0")/.." && pwd)/hooks/sandbox_wrap.py}
command -v jq >/dev/null || { echo "jq required"; exit 2; }
bwrap --ro-bind / / true 2>/dev/null || { echo "sandbox: SKIP (bubblewrap cannot create a sandbox here)"; [ -z "${REQUIRE_SANDBOX:-}" ]; exit; }   # CI sets REQUIRE_SANDBOX=1: a skip there is a failure
systemd-run --user --scope --quiet true 2>/dev/null || export ORCHESTRATE_SANDBOX_NO_CAP=1   # no user session: test the sandbox without the cap
fails=0; n=0
uid=$(id -u); proj=sandbox-test-$$; sid=11111111-2222-3333-4444-555555555555
S=/tmp/claude-$uid/$proj/$sid; mkdir -p "$S/scratchpad"
padid=$(printf '00000%07d' $$); P=/tmp/claude-$uid/s/$padid/scratchpad; mkdir -p "$P"   # the newer scratchpad layout, given as scratchpad_dir
W=$(mktemp -d "$HOME/.sandbox-test-XXXXXX")           # a directory under $HOME that must stay read-only
socks=$W/cm; mkdir -p "$socks"; : > "$socks/master-socket"
export ORCHESTRATE_SSH_SOCKET_DIR=$socks
VC=/var/tmp/orchestrate-copy-sbtest-$$; VO=/var/tmp/sbtest-other-$$   # a build copy the worker may write, and a /var/tmp path it may not
trap 'rm -rf "$W" "$VC" "$VO" "/tmp/claude-$uid/$proj" "/tmp/claude-$uid/s/$padid" "/tmp/claude-$uid/s/9${padid:1}" "/tmp/sandbox-other-$$" "/tmp/sandbox-other-$$.d"' EXIT

hook() {   # $1 role ("" = main session), $2 command -> the hook's raw output; SP overrides scratchpad_dir ("" = none)
  jq -n --arg r "$1" --arg c "$2" --arg s "$sid" --arg t "$HOME/.claude/projects/$proj/$sid.jsonl" --arg sp "${SP-$P}" \
    '{session_id:$s, transcript_path:$t, tool_name:"Bash", tool_input:{command:$c, timeout:5000}} + (if $sp=="" then {} else {scratchpad_dir:$sp} end) + (if $r=="" then {} else {agent_id:"a1", agent_type:$r} end)' | python3 -I "$H"
}
wrapped() { hook "$1" "$2" | jq -r '.hookSpecificOutput.updatedInput.command // empty'; }
run() { local w; w=$(wrapped "$1" "$2"); [ -n "$w" ] || { echo "NOT-WRAPPED"; return 99; }; bash -c "$w" 2>&1; }
ok() { n=$((n+1)); if [ "$2" = "$3" ]; then :; else fails=$((fails+1)); echo "WRONG $1: want [$3] got [$2]"; fi; }
has() { n=$((n+1)); case $2 in *"$3"*) ;; *) fails=$((fails+1)); echo "WRONG $1: [$3] not in [${2:0:300}]";; esac; }
hasnt() { n=$((n+1)); case $2 in *"$3"*) fails=$((fails+1)); echo "WRONG $1: [$3] found";; esac; }

# 1. Who is wrapped: only the five read-only roles and Explore. The main session, the worker and unknown agents pass untouched.
ok "main session untouched" "$(hook "" "echo hi")" ""
ok "worker untouched" "$(hook worker "echo hi")" ""
ok "unknown agent untouched" "$(hook general-purpose "echo hi")" ""
ok "Explore is wrapped (read-only search agent)" "$(hook Explore "echo hi" | jq -r .hookSpecificOutput.permissionDecision)" allow
for r in reviewer security researcher inspector verifier; do
  out=$(hook "$r" "echo hi")
  ok "$r decision" "$(jq -r .hookSpecificOutput.permissionDecision <<<"$out")" allow
  ok "$r keeps other input fields" "$(jq -r .hookSpecificOutput.updatedInput.timeout <<<"$out")" 5000
  ok "$r runs" "$(run "$r" "echo hi")" hi
done

# 2. Writes: nothing outside the session directory, whatever the spelling.
run reviewer "echo x > $W/a" >/dev/null;                               ok "redirect into home" "$(ls "$W" | tr '\n' ' ')" "cm "
run reviewer "python3 -c \"open('$W/b','w').write('x')\"" >/dev/null;  ok "write from an interpreter" "$(ls "$W" | tr '\n' ' ')" "cm "
run security "touch $W/c; cp /etc/hostname $W/d; mkdir $W/e" >/dev/null; ok "touch, cp, mkdir" "$(ls "$W" | tr '\n' ' ')" "cm "
: > "$W/keep"; run researcher "rm -f $W/keep" >/dev/null;              ok "rm" "$(ls "$W" | tr '\n' ' ')" "cm keep "; rm -f "$W/keep"
git -C "$W" init -q r && echo one > "$W/r/f" && git -C "$W/r" add f && git -C "$W/r" -c user.name=t -c user.email=t@t commit -qm one && echo two > "$W/r/f"
run reviewer "git -C $W/r stash" >/dev/null;                           ok "git stash leaves the tree alone" "$(cat "$W/r/f")" two
has "read-only git works" "$(run reviewer "git -C $W/r status --short; git -C $W/r diff --stat")" " M f"
ok "scratch write works" "$(run reviewer "echo data > $S/scratchpad/out.txt && cat $S/scratchpad/out.txt")" data
ok "scratch write is real" "$(cat "$S/scratchpad/out.txt")" data
ok "/tmp is private" "$(run reviewer "touch /tmp/sandbox-test-$$; echo \$?"; ls /tmp/sandbox-test-$$ 2>/dev/null)" 0

# 3. Quoting and exit codes: the original command arrives unchanged.
c='for i in 1 2; do echo "it'"'"'s $i" | sed '"'"'s/it/IT/'"'"'; done; x="a  b"; echo "$x" `echo tick` $(echo sub)'
ok "quotes, loops, expansions" "$(run reviewer "$c")" "$(bash -c "$c")"
c=$'cat <<\'EOF\'\nline "one" $HOME\nline \'two\'\nEOF'
ok "here-doc" "$(run reviewer "$c")" "$(bash -c "$c")"
run reviewer "exit 3" >/dev/null; ok "exit code" "$?" 3

# 4. Network: off for reviewer and security; shared for researcher, verifier and inspector (its allow-list has curl GET and nc -z).
host_net=$(readlink /proc/self/ns/net)
for r in reviewer security Explore; do n=$((n+1)); [ "$(run "$r" "readlink /proc/self/ns/net")" != "$host_net" ] || { fails=$((fails+1)); echo "WRONG $r: shares the host network"; }; done
for r in researcher inspector verifier; do ok "$r network" "$(run "$r" "readlink /proc/self/ns/net")" "$host_net"; done

# 5. Ways out of a read-only root: the user bus, docker, the ssh agent, devices.
ok "runtime dir is empty" "$(run reviewer 'ls -A "$XDG_RUNTIME_DIR" | wc -l')" 0
ok "no bus, no agent in env" "$(run reviewer 'echo "[$DBUS_SESSION_BUS_ADDRESS][$SSH_AUTH_SOCK]"')" "[][]"
export ORCH_TEST_SECRET=s3cret   # stands in for an API token in the Claude Code process environment
for r in reviewer researcher; do ok "$r: environment is an allowlist" "$(run "$r" 'echo "[$ORCH_TEST_SECRET][$HOME][${PATH:+path}][$PYTHONDONTWRITEBYTECODE]"')" "[][$HOME][path][1]"; done
for r in reviewer researcher; do ok "$r: the secret is not in the sandbox's first process either" "$(run "$r" "tr '\\0' '\\n' < /proc/1/environ | grep -c ORCH_TEST_SECRET")" 0; done
# A master-socket directory inside ~/.ssh (the usual ControlPath): bound back for the ssh roles only, without the keys.
F=$W/fh; mkdir -p "$F/.ssh/cm"; : > "$F/.ssh/config"; : > "$F/.ssh/id_test"; : > "$F/.ssh/cm/sock"
ok "inspector: config and sockets come back, keys do not" "$(HOME=$F ORCHESTRATE_SSH_SOCKET_DIR=$F/.ssh/cm run inspector "ls -A $F/.ssh $F/.ssh/cm" | tr '\n' ' ')" "$F/.ssh: cm config  $F/.ssh/cm: sock "
ok "researcher: nothing comes back" "$(HOME=$F ORCHESTRATE_SSH_SOCKET_DIR=$F/.ssh/cm run researcher "ls -A $F/.ssh | wc -l")" 0
mkdir -p "$F/.config/orchestrate" "$F/bin"; : > "$F/.ssh/cm/sock2"; echo rooty > "$F/.config/orchestrate/ssh-hidden-hosts"
printf '#!/bin/sh\n[ "$2" = rooty ] && echo "controlpath %s/.ssh/cm/sock" || echo "controlpath %s/.ssh/cm/none"\n' "$F" "$F" > "$F/bin/ssh"; chmod +x "$F/bin/ssh"
ok "inspector: a listed host's open connection is masked, the others stay" "$(PATH=$F/bin:$PATH HOME=$F ORCHESTRATE_SSH_SOCKET_DIR=$F/.ssh/cm run inspector "stat -c %F $F/.ssh/cm/sock $F/.ssh/cm/sock2" | tr '\n' ' ')" "character special file regular empty file "
echo "bad name!" > "$F/.config/orchestrate/ssh-hidden-hosts"
has "inspector: an unreadable list denies" "$(PATH=$F/bin:$PATH HOME=$F ORCHESTRATE_SSH_SOCKET_DIR=$F/.ssh/cm hook inspector "true")" '"permissionDecision": "deny"'
rm "$F/.config/orchestrate/ssh-hidden-hosts"
# Credential files: hidden from every sandboxed role, the network roles above all (defaults plus the user's list).
mkdir -p "$F/.aws" "$F/.config/gh" "$F/.claude" "$F/mine"
for p in .git-credentials .claude/.credentials.json .aws/credentials .config/gh/hosts.yml mine/key; do echo tok > "$F/$p"; done
echo ok > "$F/plain"; printf '# my own\n~/mine\n' > "$F/.config/orchestrate/hidden-paths"
for r in reviewer security researcher verifier; do
  hasnt "$r: credential files do not read" "$(HOME=$F run "$r" "cat $F/.git-credentials $F/.claude/.credentials.json" 2>&1)" tok
  ok "$r: credential dirs are empty" "$(HOME=$F run "$r" "ls -A $F/.aws $F/.config/gh $F/mine" | tr -d '\n')" "$F/.aws:$F/.config/gh:$F/mine:"
done
hasnt "inspector: credential file does not read" "$(HOME=$F ORCHESTRATE_SSH_SOCKET_DIR=$F/.ssh/cm run inspector "cat $F/.git-credentials" 2>&1)" tok
ok "researcher: other files stay readable" "$(HOME=$F run researcher "cat $F/plain")" ok
# The same paths through the Read, Grep and Glob tools, which no bwrap covers.
tool() {   # $1 role ("" = main session), $2 tool name, $3 tool_input JSON, [$4 cwd] -> permissionDecision or "none"
  jq -n --arg r "$1" --arg t "$2" --argjson i "$3" --arg c "${4:-/tmp}" --arg s "$sid" --arg p "$F/.claude/projects/$proj/$sid.jsonl" --arg sp "${SP-$P}" \
    '{session_id:$s, transcript_path:$p, cwd:$c, tool_name:$t, tool_input:$i} + (if $sp=="" then {} else {scratchpad_dir:$sp} end) + (if $r=="" then {} else {agent_id:"a1", agent_type:$r} end)' \
    | HOME=$F python3 -I "$H" | jq -rs '.[0].hookSpecificOutput.permissionDecision // "none"'
}
ok "researcher: Read of a credential file is denied" "$(tool researcher Read "{\"file_path\":\"$F/.git-credentials\"}")" deny
ok "reviewer: Read inside a hidden dir is denied" "$(tool reviewer Read "{\"file_path\":\"$F/.aws/credentials\"}")" deny
ok "reviewer: Read of a listed path is denied" "$(tool reviewer Read "{\"file_path\":\"$F/mine/key\"}")" deny
ok "researcher: Grep over the home that holds them is denied" "$(tool researcher Grep "{\"pattern\":\"tok\",\"path\":\"$F\"}")" deny
ok "researcher: Glob inside a hidden dir is denied" "$(tool researcher Glob "{\"pattern\":\"*\",\"path\":\"$F/.config/gh\"}")" deny
ok "researcher: Read of an ordinary file passes" "$(tool researcher Read "{\"file_path\":\"$F/plain\"}")" none
ok "researcher: Grep with no path is judged from cwd (/tmp is hidden)" "$(tool researcher Grep '{"pattern":"x"}')" deny
ok "main session: Read of a credential file is untouched" "$(tool "" Read "{\"file_path\":\"$F/.git-credentials\"}")" none
mkdir -p "$F/.gnupg"; : > "$F/.gnupg/pubring.kbx"   # the Read tool runs outside bwrap, so what bwrap masks must be refused here too
ok "researcher: Read of an ssh key is denied" "$(tool researcher Read "{\"file_path\":\"$F/.ssh/id_test\"}")" deny
ok "inspector: Read of an ssh key is denied" "$(tool inspector Read "{\"file_path\":\"$F/.ssh/id_test\"}")" deny
ok "researcher: Read of ~/.gnupg is denied" "$(tool researcher Read "{\"file_path\":\"$F/.gnupg/pubring.kbx\"}")" deny
ok "researcher: Read under /proc (the parent's environment) is denied" "$(tool researcher Read '{"file_path":"/proc/1/environ"}')" deny
ok "researcher: an absolute Glob pattern into a hidden dir is refused" "$(tool researcher Glob "{\"pattern\":\"$F/.aws/*\"}")" deny
ok "researcher: an absolute Glob pattern over the home is refused" "$(tool researcher Glob "{\"pattern\":\"$F/*/credentials\"}")" deny
ok "researcher: an absolute Glob pattern is refused whatever path says" "$(tool researcher Glob "{\"pattern\":\"$F/.ssh/*\",\"path\":\"/tmp\"}")" deny
ok "researcher: an absolute pattern with a wildcard in a segment (.ss*) is refused" "$(tool researcher Glob "{\"pattern\":\"$F/.ss*/*\"}")" deny
ok "researcher: an absolute pattern with a wildcard high up (/ho*) is refused" "$(tool researcher Glob '{"pattern":"/ho*/x/.ssh/*"}')" deny
mkdir -p "$F/sub"
ok "researcher: a relative Glob pattern with .. is judged from its path" "$(tool researcher Glob "{\"pattern\":\"../.gnupg/*\",\"path\":\"$F/sub\"}")" deny
ok "researcher: /proc/self/cwd is refused before it resolves" "$(tool researcher Read '{"file_path":"/proc/self/cwd/plain"}')" deny
# Absolute Glob patterns are refused outright: the tool cuts its own search root out of them (dirname, wildcards,
# trailing slashes), and five rounds of modelling that each missed a case. A relative pattern plus path is judged whole.
ok "researcher: an absolute Glob pattern is refused, even in a project dir" "$(tool researcher Glob "{\"pattern\":\"$F/sub/pla*\"}" "$F")" deny
ok "researcher: an absolute literal with a trailing slash is refused" "$(tool researcher Glob "{\"pattern\":\"$F/id_test/\"}" "$F/sub")" deny
ok "researcher: a ~ pattern is absolute, so refused" "$(tool researcher Glob '{"pattern":"~/sub/*"}' "$F/sub")" deny
ok "researcher: the same search as a relative pattern with path passes" "$(tool researcher Glob "{\"pattern\":\"pla*\",\"path\":\"$F/sub\"}" "$F")" none
ok "researcher: a relative Glob is judged by the whole tree it searches (cwd = home)" "$(tool researcher Glob '{"pattern":"sub/*"}' "$F")" deny
ok "researcher: a slashless name matches at any depth, so it is judged from cwd" "$(tool researcher Glob '{"pattern":"id_test"}' "$F")" deny
ok "researcher: a slashless name from a project dir passes" "$(tool researcher Glob '{"pattern":"id_test"}' "$F/sub")" none
ok "researcher: an absolute pattern with no wildcard searches its dir at any depth" "$(tool researcher Glob "{\"pattern\":\"$F/id_test\"}")" deny
ok "researcher: an absolute literal pattern in a project dir is refused too" "$(tool researcher Glob "{\"pattern\":\"$F/sub/README.md\"}")" deny
ok "researcher: .. after a wildcard is refused" "$(tool researcher Glob '{"pattern":"*/../.ssh/*"}' "$F/sub")" deny
ok "researcher: .. inside braces is refused" "$(tool researcher Glob '{"pattern":"{../.ssh,x}/*"}' "$F/sub")" deny
ok "researcher: a relative Glob in a project passes" "$(tool researcher Glob "{\"pattern\":\"**/*.py\",\"path\":\"$F/sub\"}")" none
ok "researcher: a harmless file_path does not hide a hidden path" "$(tool researcher Grep "{\"pattern\":\"x\",\"file_path\":\"$F/sub\",\"path\":\"$F/.ssh\"}")" deny
ok "researcher: an absolute alternative in braces is refused" "$(tool researcher Glob "{\"pattern\":\"{$F/.ssh/*,a}\",\"path\":\"$F/sub\"}")" deny
ok "researcher: a backslash pattern is refused" "$(tool researcher Glob '{"pattern":"\\\\x\\\\*"}' "$F/sub")" deny
ok "researcher: a drive-letter pattern is refused" "$(tool researcher Glob '{"pattern":"C:/x/*"}' "$F/sub")" deny
ok "researcher: a pattern with leading whitespace is refused" "$(tool researcher Glob '{"pattern":" /x/*"}' "$F/sub")" deny
ok "researcher: braces of relative names still pass" "$(tool researcher Glob '{"pattern":"src/*.{py,sh}"}' "$F/sub")" none
ok "researcher: a relative pattern with path elsewhere passes" "$(tool researcher Glob "{\"pattern\":\"pla*\",\"path\":\"$F/sub\"}")" none
ok "worker: Read is untouched (it is not sandboxed)" "$(tool worker Read "{\"file_path\":\"$F/.git-credentials\"}")" none
# /tmp and $XDG_RUNTIME_DIR, which bwrap masks for Bash: hidden from the file tools too, except this session's own
# directory, the scratchpad_dir Claude Code gives in the hook input (checked, never trusted blindly) and bundled-skills.
O=/tmp/sandbox-other-$$; echo tok > "$O"; mkdir -p "$O.d" "$W/run/uwsm"; echo tok > "$W/run/uwsm/env_session.conf"
ok "reviewer: Read of another /tmp file is denied" "$(tool reviewer Read "{\"file_path\":\"$O\"}")" deny
ok "researcher: Read under XDG_RUNTIME_DIR is denied" "$(XDG_RUNTIME_DIR=$W/run tool researcher Read "{\"file_path\":\"$W/run/uwsm/env_session.conf\"}")" deny
ok "reviewer: Grep over /tmp/claude-uid is denied (it holds other sessions)" "$(tool reviewer Grep "{\"pattern\":\"x\",\"path\":\"/tmp/claude-$uid\"}")" deny
ok "reviewer: Glob over /tmp is denied" "$(tool reviewer Glob '{"pattern":"*","path":"/tmp"}' "$F/sub")" deny
ok "researcher: Grep with no path from a project dir passes" "$(tool researcher Grep '{"pattern":"x"}' "$F/sub")" none
ok "reviewer: Read in this session's directory passes (task output)" "$(tool reviewer Read "{\"file_path\":\"$S/tasks/x.output\"}")" none
ok "reviewer: Read in scratchpad_dir passes" "$(tool reviewer Read "{\"file_path\":\"$P/brief.md\"}")" none
ok "researcher: Grep over scratchpad_dir passes" "$(tool researcher Grep "{\"pattern\":\"x\",\"path\":\"$P\"}")" none
ok "researcher: Read of a bundled skill file passes" "$(tool researcher Read "{\"file_path\":\"/tmp/claude-$uid/bundled-skills/v/h/claude-api/shared/x.md\"}")" none
ok "reviewer: .. out of the session directory is denied" "$(tool reviewer Read "{\"file_path\":\"$S/tasks/../../x\"}")" deny
ok "reviewer: Grep over scratchpad_dir/.. is denied" "$(tool reviewer Grep "{\"pattern\":\"x\",\"path\":\"$P/..\"}")" deny
ok "reviewer: // spelling into /tmp is denied" "$(tool reviewer Read "{\"file_path\":\"/$O\"}")" deny
ok "reviewer: Read under /dev/shm is denied" "$(tool reviewer Read '{"file_path":"/dev/shm/x"}')" deny
ln -sfn "$O" "$P/link"
ok "reviewer: a scratchpad symlink out to /tmp is denied" "$(tool reviewer Read "{\"file_path\":\"$P/link\"}")" deny
ok "reviewer: a scratchpad_dir outside the layout is not trusted" "$(SP=$O.d tool reviewer Read "{\"file_path\":\"$O.d/x\"}")" deny
ln -sfn "/tmp/claude-$uid/s/$padid" "/tmp/claude-$uid/s/9${padid:1}"
ok "reviewer: a scratchpad_dir reached through a symlink is not trusted" "$(SP=/tmp/claude-$uid/s/9${padid:1}/scratchpad tool reviewer Read "{\"file_path\":\"/tmp/claude-$uid/s/9${padid:1}/scratchpad/x\"}")" deny
ok "main session: Read of /tmp is untouched" "$(tool "" Read "{\"file_path\":\"$O\"}")" none
ok "worker: Read of /tmp is untouched" "$(tool worker Read "{\"file_path\":\"$O\"}")" none
ok "Bash: scratchpad_dir is writable" "$(run reviewer "echo pad > $P/b.txt && cat $P/b.txt"; cat "$P/b.txt" 2>/dev/null)" "pad
pad"
SP=$O.d run reviewer "echo x > $O.d/w" >/dev/null; ok "Bash: an untrusted scratchpad_dir is not bound" "$(ls -A "$O.d" | wc -l)" 0
printf 'relative/path\n' > "$F/.config/orchestrate/hidden-paths"
ok "a hidden-paths line that is not ~/ or absolute denies" "$(HOME=$F hook reviewer "true" | jq -r .hookSpecificOutput.permissionDecision)" deny
rm "$F/.config/orchestrate/hidden-paths"
ok "no systemd user manager" "$(run reviewer 'systemd-run --user --scope --quiet true 2>/dev/null; echo $?' | tail -1 | tr -d 0)" "1"
[ -S /run/docker.sock ] && ok "docker socket masked" "$(run reviewer 'test -S /run/docker.sock; echo $?')" 1
# A daemon socket under $HOME: a read-only bind alone would still let connect() through.
python3 -c "import socket,time; s=socket.socket(socket.AF_UNIX); s.bind('$W/app.sock'); s.listen(1); time.sleep(120)" & spid=$!
for i in 1 2 3 4 5 6 7 8 9 10; do [ -S "$W/app.sock" ] && break; sleep 0.2; done
conn="python3 -c \"import socket; s=socket.socket(socket.AF_UNIX); s.connect('$W/app.sock'); print('CONNECTED')\" 2>&1 | tail -1"
ok "the test socket is live" "$(bash -c "$conn")" CONNECTED
for r in reviewer researcher verifier; do hasnt "$r cannot connect to a socket under home" "$(run "$r" "$conn")" CONNECTED; done
kill "$spid" 2>/dev/null; rm -f "$W/app.sock"
if [ -d "$HOME/.ssh" ]; then   # private keys: hidden from every role, the config stays for the roles that may ssh
  for r in reviewer researcher verifier; do ok "$r: ~/.ssh is empty" "$(run "$r" 'ls -A ~/.ssh | wc -l')" 0; done
  ok "inspector: no private keys" "$(run inspector 'ls -A ~/.ssh | grep -c -v -x -e config -e config.d -e known_hosts -e cm')" 0
fi
ok "no serial devices" "$(run reviewer 'ls /dev | grep -c -E "ttyUSB|ttyACM|sd[a-z]|nvme"')" 0

# 6. ssh master sockets: hidden unless the role may ssh, and for the verifier only when the whole command is a probe.
ok "reviewer: sockets hidden" "$(run reviewer "ls -A $socks | wc -l")" 0
ok "researcher: sockets hidden" "$(run researcher "ls -A $socks | wc -l")" 0
ok "verifier, ordinary command: sockets hidden" "$(run verifier "ls -A $socks | wc -l")" 0
ok "inspector: sockets visible" "$(run inspector "ls -A $socks")" master-socket
probe="ssh -O check atlas && ssh -o BatchMode=yes atlas 'cat /etc/hostname'"
hasnt "verifier probe: sockets visible" "$(wrapped verifier "$probe")" "--tmpfs $socks"
has "verifier script: sockets hidden" "$(wrapped verifier "python3 deploy_check.py")" "--tmpfs $socks"
# A verifier command that runs ssh but is no probe would only die on "Bad owner or permissions": refuse it with the reason.
out=$(hook verifier "ssh atlas 'rm -rf /srv/x'")
ok "verifier ssh that is no probe is denied" "$(jq -r .hookSpecificOutput.permissionDecision <<<"$out")" deny
has "verifier ssh deny gives the probe's reason" "$(jq -r .hookSpecificOutput.permissionDecisionReason <<<"$out")" "ssh -O check atlas"
has "verifier: ssh the hook cannot see still runs with sockets hidden" "$(wrapped verifier "bash -c 'ssh atlas rm x'")" "--tmpfs $socks"
ok "verifier ssh after a pipe is denied" "$(hook verifier "echo x | ssh atlas 'cat'" | jq -r .hookSpecificOutput.permissionDecision)" deny
ok "verifier: a command that only mentions ssh still runs" "$(hook verifier "grep -c ssh /nonexistent > /tmp/o" | jq -r .hookSpecificOutput.permissionDecision)" allow
ok "verifier: an ssh word inside quotes still runs" "$(hook verifier "echo 'x; ssh atlas' > /tmp/o" | jq -r .hookSpecificOutput.permissionDecision)" allow

# 7. The inspector is still checked whole by inspector_guard.py before anything runs.
out=$(hook inspector "ssh atlas 'systemctl restart nginx'")
ok "inspector write is denied" "$(jq -r .hookSpecificOutput.permissionDecision <<<"$out")" deny
ok "inspector deny has no rewrite" "$(jq -r '.hookSpecificOutput.updatedInput // "none"' <<<"$out")" none
ok "inspector local write is denied" "$(hook inspector "rm -rf /tmp/x" | jq -r .hookSpecificOutput.permissionDecision)" deny
ok "inspector probe is allowed" "$(hook inspector "$probe" | jq -r .hookSpecificOutput.permissionDecision)" allow

# 8. The cap: every wrapped command runs in the slice.
if [ -z "${ORCHESTRATE_SANDBOX_NO_CAP:-}" ]; then
  has "runs in orchestrate.slice" "$(run reviewer "cat /proc/self/cgroup")" "orchestrate.slice"
  has "cap flags" "$(wrapped reviewer "true")" "MemoryMax="
fi

# 8b. worker-canary (the worker in trial): only the repo its brief names (the "Repo:" line of its prompt, read from its
# own transcript) and its build copies are writable, the rest read-only, no network, credentials hidden, and the typed
# memory-cap prefix runs the command directly (the whole sandbox is in the cap).
mkdir -p "$F/Projects/r" "$F/Projects/other" "$F/Projects/notgit" "$VC" "$VO"; git -C "$F/Projects/r" init -q; git -C "$F/Projects/other" init -q
ln -sfn "$F/plain" "$F/Projects/r/out-link"
brief() {   # the canary's prompt, as the first line of its transcript next to the main session's
  mkdir -p "$F/.claude/projects/$proj/$sid/subagents"
  jq -cn --arg c "$1" '{type:"user",isSidechain:true,message:{role:"user",content:$c}}' > "$F/.claude/projects/$proj/$sid/subagents/agent-a1.jsonl"
}
brief "Repo: $F/Projects/r
Goal: x"
ok "worker-canary is wrapped" "$(HOME=$F hook worker-canary "echo hi" | jq -r .hookSpecificOutput.permissionDecision)" allow
ok "worker-canary: writes in its repo" "$(HOME=$F run worker-canary "echo w > $F/Projects/r/a.py && cat $F/Projects/r/a.py"; cat "$F/Projects/r/a.py" 2>/dev/null)" "w
w"
HOME=$F run worker-canary "echo x > $F/x; echo x > $F/.bashrc" >/dev/null; ok "worker-canary: the rest of home is read-only" "$(ls "$F/x" "$F/.bashrc" 2>/dev/null)" ""
HOME=$F run worker-canary "echo x > $F/Projects/other/a.py; mkdir $F/Projects/new" >/dev/null; ok "worker-canary: other repos and ~/Projects itself are read-only" "$(ls "$F/Projects/other/a.py" "$F/Projects/new" 2>/dev/null)" ""
HOME=$F run worker-canary "mv $F/Projects/r $F/Projects/r.old" >/dev/null; ok "worker-canary: its repo cannot be swapped out" "$(ls -d "$F/Projects/r.old" 2>/dev/null)" ""
HOME=$F run worker-canary "echo x >> $F/Projects/r/out-link" >/dev/null; ok "worker-canary: a symlink out of the repo does not write" "$(cat "$F/plain")" ok
for b in "Goal: no repo line" "Repo: $F/Projects/notgit" "Repo: $F/Projects" "Repo: $F" "Repo: Projects/r" "Repo: $F/Projects/r/../../x"; do
  brief "$b"; ok "worker-canary: brief '${b//$F/HOME}' is refused" "$(HOME=$F hook worker-canary "true" | jq -r .hookSpecificOutput.permissionDecision)" deny
done
brief "Goal: x"; ok "worker-canary: a refused brief also refuses Write" "$(tool worker-canary Write "{\"file_path\":\"$F/Projects/r/b.py\"}")" deny
mkdir -p "$F/.claude/projects/$proj/$sid/subagents"; jq -cn --arg c "Repo: $F/Projects/r" '{type:"user",message:{role:"user",content:[{type:"text",text:$c}]}}' > "$F/.claude/projects/$proj/$sid/subagents/agent-a1.jsonl"
ok "worker-canary: a prompt given as text blocks works" "$(HOME=$F hook worker-canary "true" | jq -r .hookSpecificOutput.permissionDecision)" allow
brief "Repo: $F/Projects/r"
ok "worker-canary: writes an orchestrate build copy" "$(HOME=$F run worker-canary "echo b > $VC/f && cat $VC/f")" b
HOME=$F run worker-canary "echo x > $VO/f" >/dev/null; ok "worker-canary: other /var/tmp paths are read-only" "$(ls "$VO")" ""
n=$((n+1)); [ "$(HOME=$F run worker-canary "readlink /proc/self/ns/net")" != "$host_net" ] || { fails=$((fails+1)); echo "WRONG worker-canary: shares the host network"; }
hasnt "worker-canary: credential files do not read" "$(HOME=$F run worker-canary "cat $F/.git-credentials $F/.aws/credentials" 2>&1)" tok
ok "worker-canary: the capped form runs its command" "$(HOME=$F run worker-canary "systemd-run --user --scope --quiet --slice=orchestrate.slice -p MemoryMax=6G -p MemorySwapMax=1G -- bash -c 'cd $F/Projects/r && echo capped'")" capped
has "worker-canary: systemd-run without -- says why" "$(HOME=$F run worker-canary "systemd-run --user true; echo rc=\$?")" "rc=2"
ok "reviewer still has no systemd-run" "$(HOME=$F run reviewer 'systemd-run --user --scope --quiet -- true 2>/dev/null; echo $?' | tail -1 | tr -d 0)" "1"
ok "worker-canary: Write in its repo passes" "$(tool worker-canary Write "{\"file_path\":\"$F/Projects/r/b.py\"}")" none
ok "worker-canary: Write in another repo is denied" "$(tool worker-canary Write "{\"file_path\":\"$F/Projects/other/b.py\"}")" deny
ok "worker-canary: Edit of a relative path in its repo passes" "$(tool worker-canary Edit '{"file_path":"b.py"}' "$F/Projects/r")" none
ok "worker-canary: Write in the scratchpad passes" "$(tool worker-canary Write "{\"file_path\":\"$P/brief.md\"}")" none
ok "worker-canary: Write in a build copy passes" "$(tool worker-canary Write "{\"file_path\":\"$VC/g\"}")" none
ok "worker-canary: Edit outside ~/Projects is denied" "$(tool worker-canary Edit "{\"file_path\":\"$F/.bashrc\"}")" deny
ok "worker-canary: Write through a symlink out of ~/Projects is denied" "$(tool worker-canary Write "{\"file_path\":\"$F/Projects/r/out-link\"}")" deny
ok "worker-canary: .. out of ~/Projects is denied" "$(tool worker-canary Write "{\"file_path\":\"$F/Projects/r/../../x\"}")" deny
ok "worker-canary: Write to /tmp is denied" "$(tool worker-canary Write '{"file_path":"/tmp/x"}')" deny
ok "worker-canary: Write to other /var/tmp paths is denied" "$(tool worker-canary Write "{\"file_path\":\"$VO/f\"}")" deny
ok "worker-canary: NotebookEdit outside is denied" "$(tool worker-canary NotebookEdit "{\"notebook_path\":\"$F/n.ipynb\"}")" deny
ok "worker-canary: Read of a credential file is denied" "$(tool worker-canary Read "{\"file_path\":\"$F/.git-credentials\"}")" deny
ok "worker-canary: every path key is judged, not only the first" "$(tool worker-canary NotebookEdit "{\"file_path\":\"$F/Projects/r/a\",\"notebook_path\":\"$F/n.ipynb\"}")" deny
ok "reviewer: a write tool sent to the hook is denied" "$(tool reviewer Write "{\"file_path\":\"$P/x\"}")" deny
has "worker-canary: an empty command after -- says why" "$(HOME=$F run worker-canary "systemd-run --user --scope -- ; echo rc=\$?")" "rc=2"
# Code that runs later outside the sandbox (.git config and hooks, .claude settings) stays read-only inside the repo.
newagent() { rm -rf "$F/.local/state/orchestrate/canary"; }   # a fresh canary: its first call records the repo's .git and .claude
mkdir -p "$F/Projects/r/deep/a/b/c/d/e/f/g/sub"; git -C "$F/Projects/r/deep/a/b/c/d/e/f/g/sub" init -q
mkdir -p "$F/Projects/r/wt"; echo "gitdir: $F/Projects/r/.git" > "$F/Projects/r/wt/.git"
newagent
HOME=$F run worker-canary "echo x >> $F/Projects/r/.git/config; echo x > $F/Projects/r/.git/hooks/post-checkout; mkdir -p $F/Projects/r/.claude; echo x > $F/Projects/r/.claude/settings.json; echo x >> $F/Projects/r/wt/.git; echo x >> $F/Projects/r/deep/a/b/c/d/e/f/g/sub/.git/config" >/dev/null
ok "worker-canary: .git, .claude and a .git file stay read-only, at any depth" "$(grep -c '^x$' "$F/Projects/r/.git/config" "$F/Projects/r/wt/.git" "$F/Projects/r/deep/a/b/c/d/e/f/g/sub/.git/config" | cut -d: -f2 | tr -d '\n'; ls "$F/Projects/r/.git/hooks/post-checkout" "$F/Projects/r/.claude/settings.json" 2>/dev/null)" "000"
ok "worker-canary: a missing .claude is created empty, so it is read-only too" "$(ls -A "$F/Projects/r/.claude" | wc -l)" 0
ok "worker-canary: read-only git still works" "$(HOME=$F run worker-canary "git -C $F/Projects/r status --short >/dev/null; echo rc=\$?")" "rc=0"
ok "worker-canary: Write into .git is denied" "$(tool worker-canary Write "{\"file_path\":\"$F/Projects/r/.git/hooks/pre-commit\"}")" deny
ok "worker-canary: Edit of .claude settings is denied" "$(tool worker-canary Edit "{\"file_path\":\"$F/Projects/r/.claude/settings.json\"}")" deny
mkdir -p "$F/Projects/r/h"; cp "$H" "$F/Projects/r/h/sandbox_wrap.py"
ok "worker-canary: a hook copy the worker could rewrite refuses to run" "$(HOME=$F H=$F/Projects/r/h/sandbox_wrap.py hook worker-canary "true" | jq -r .hookSpecificOutput.permissionDecision)" deny
mkdir -p "$F/hk"; ln -s "$F/Projects/r/h/sandbox_wrap.py" "$F/hk/sandbox_wrap.py"
ok "worker-canary: an installed hook that links into its repo refuses to run" "$(HOME=$F H=$F/hk/sandbox_wrap.py hook worker-canary "true" | jq -r .hookSpecificOutput.permissionDecision)" deny
rm -rf "$F/Projects/r/h"
# A .git or .claude that appears or is swapped after the canary's first call (it cannot be bound read-only in advance)
# denies every later call and its report, until it is gone.
ok "worker-canary: baseline call passes" "$(HOME=$F hook worker-canary "true" | jq -r .hookSpecificOutput.permissionDecision)" allow
HOME=$F run worker-canary "git init -q $F/Projects/r/src" >/dev/null
has "worker-canary: a new nested .git denies the next call" "$(HOME=$F hook worker-canary "true" | jq -r .hookSpecificOutput.permissionDecisionReason)" "r/src/.git"
rep=$(jq -n --arg s "$sid" --arg t "$F/.claude/projects/$proj/$sid.jsonl" '{session_id:$s, transcript_path:$t, cwd:"/tmp", tool_name:"SubagentHandback", tool_input:{message:"STATUS: DONE"}, agent_id:"a1", agent_type:"worker-canary"}' | HOME=$F python3 -I "$H")
ok "worker-canary: its report still goes through (the canary cannot rm -r what it planted)" "$(jq -r .hookSpecificOutput.permissionDecision <<<"$rep")" allow
has "worker-canary: ... with an alert naming the path on top" "$(jq -r .hookSpecificOutput.updatedInput.message <<<"$rep" | head -1)" "SANDBOX ALERT"
has "worker-canary: ... and the report kept below it" "$(jq -r .hookSpecificOutput.updatedInput.message <<<"$rep")" "STATUS: DONE"
rm -rf "$F/Projects/r/src"
ok "worker-canary: once it is gone, calls pass again" "$(HOME=$F hook worker-canary "true" | jq -r .hookSpecificOutput.permissionDecision)" allow
ok "worker-canary: a clean report passes untouched" "$(tool worker-canary SubagentHandback '{"message":"STATUS: DONE"}')" none
HOME=$F run worker-canary "cd $F/Projects/r/deep/a/b/c/d/e/f/g && mv sub sub.old && mkdir sub && git init -q sub" >/dev/null
ok "worker-canary: a nested repo swapped for a new one is denied" "$(HOME=$F hook worker-canary "true" | jq -r .hookSpecificOutput.permissionDecision)" deny
rm -rf "$F/Projects/r/deep/a/b/c/d/e/f/g/sub"; mv "$F/Projects/r/deep/a/b/c/d/e/f/g/sub.old" "$F/Projects/r/deep/a/b/c/d/e/f/g/sub"
ok "worker-canary: put back, calls pass" "$(HOME=$F hook worker-canary "true" | jq -r .hookSpecificOutput.permissionDecision)" allow
mkdir -p "$F/Projects/r/dl"; ln -s "$F/nowhere" "$F/Projects/r/dl/.git"; newagent
ok "worker-canary: a .git symlink is refused, not followed" "$(HOME=$F hook worker-canary "true" | jq -r .hookSpecificOutput.permissionDecision)" deny
rm -rf "$F/Projects/r/dl"
mkdir -p "$F/Projects/r3"; git -C "$F/Projects/r3" init -q; ln -s sub/x "$F/Projects/r3/.claude"; brief "Repo: $F/Projects/r3"; newagent
ok "worker-canary: a .claude symlink in its repo is refused" "$(HOME=$F hook worker-canary "true" | jq -r .hookSpecificOutput.permissionDecision)" deny
brief "Goal: x
Repo: $F/Projects/r"; ok "worker-canary: only the prompt's first line counts as Repo" "$(HOME=$F hook worker-canary "true" | jq -r .hookSpecificOutput.permissionDecision)" deny
rm "$F/.claude/projects/$proj/$sid/subagents/agent-a1.jsonl"
ok "worker-canary: no transcript to read the brief from is refused" "$(HOME=$F hook worker-canary "true" | jq -r .hookSpecificOutput.permissionDecision)" deny
brief "Repo: $F/Projects/r"; newagent
mkdir -p "$F/Projects/r/realdir"; ln -s realdir "$F/Projects/r/ldir"
ok "worker-canary: Write through a symlinked directory, even inside the repo, is denied" "$(tool worker-canary Write "{\"file_path\":\"$F/Projects/r/ldir/f\"}")" deny
bg=$(jq -n --arg s "$sid" --arg t "$F/.claude/projects/$proj/$sid.jsonl" '{session_id:$s, transcript_path:$t, tool_name:"Bash", tool_input:{command:"sleep 1", run_in_background:true}, agent_id:"a1", agent_type:"worker-canary"}' | HOME=$F python3 -I "$H" | jq -r .hookSpecificOutput.permissionDecision)
ok "worker-canary: background Bash is denied" "$bg" deny
ok "worker: Write still passes untouched" "$(tool worker Write "{\"file_path\":\"$F/.bashrc\"}")" none

# 9. Failing closed: a subagent call the hook cannot process is denied, never passed through unwrapped.
ok "broken input is denied" "$(echo '{"agent_id":"a1","agent_type":"reviewer","tool_input":"oops"}' | python3 -I "$H" | jq -r .hookSpecificOutput.permissionDecision)" deny
ok "missing session is denied" "$(echo '{"agent_id":"a1","agent_type":"reviewer","tool_input":{"command":"true"}}' | python3 -I "$H" | jq -r .hookSpecificOutput.permissionDecision)" deny
ok "odd session id is denied" "$(jq -n '{agent_id:"a",agent_type:"reviewer",session_id:"../../x",transcript_path:"/h/.claude/projects/p/x.jsonl",tool_input:{command:"true"}}' | python3 -I "$H" | jq -r .hookSpecificOutput.permissionDecision)" deny
ok "unparseable input for the main session passes" "$(echo 'not json' | python3 -I "$H"; echo "rc=$?")" "rc=0"

echo "sandbox cases=$n fails=$fails"
[ "$fails" -eq 0 ]
