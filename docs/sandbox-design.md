# Design: run subagent Bash commands in a bubblewrap sandbox

Status: built for the five read-only roles and Explore, with credential files hidden (HIDDEN and ~/.config/orchestrate/hidden-paths, also refused to Read, Grep and Glob) (`hooks/sandbox_wrap.py`, `tests/test_sandbox.sh`); the worker is not
sandboxed. See "What was built" at the end for where the build differs from this proposal. Written 2026-11-24 after an independent critique found that the Bash guard infers writes,
runners and network use from command text: about 9 of 83 refusals in five real sessions were clearly right, and one
verifier got past the guard with a rewritten import. Every new allowance has cost 2 to 4 security review rounds.

## Idea

The agent Bash guard stops guessing. Its PreToolUse hook returns `permissionDecision: "allow"` with an `updatedInput`
whose command is the original wrapped in the memory cap and a sandbox:

```
systemd-run --user --scope --quiet --slice=orchestrate.slice -p MemoryMax=6G -p MemorySwapMax=1G -- \
  bwrap --die-with-parent --new-session --unshare-pid [--unshare-net] \
    --ro-bind / / --ro-bind <user-owned copy of /etc/ssh> /etc/ssh \
    --dev /dev --proc /proc --tmpfs /tmp --tmpfs "$XDG_RUNTIME_DIR" \
    --ro-bind /dev/null /run/docker.sock --ro-bind /dev/null /run/dbus/system_bus_socket \
    --unsetenv DBUS_SESSION_BUS_ADDRESS --unsetenv SSH_AUTH_SOCK \
    --bind <scratchpad> <scratchpad> [--bind <repo> <repo>] \
    -- bash -c '<original command>'
```

The table is the original proposal; "What was built" below is what shipped (the worker is not sandboxed, and the researcher, inspector and verifier share the host network).

| Role | Writable | Network |
|---|---|---|
| worker | its repo, its scratchpad | off by default; on when the brief says so (package installs) |
| reviewer, security, researcher | scratchpad | off (researcher keeps WebFetch, which is not Bash) |
| inspector, verifier | scratchpad | off: ssh still works through masters the planner opened |

Since then the researcher, inspector and verifier keep the network (`NET` in `hooks/sandbox_wrap.py`). The researcher's WebFetch and WebSearch are allowed by `hooks/web_allow.py`, a hook in its frontmatter, so they skip the auto mode classifier: the rewrite of a Bash call in the same response otherwise voids the classifier's verdict on them ("gave no verdict"), which lost about 6 in 10 mixed responses. This adds no new way out, because the researcher's sandboxed `curl` already reaches the same hosts with anything in its context and no classifier review. The residual risk is that a prompt-injected page can steer a fetch without that review. Only a host allowlist for both WebFetch and `curl` would close it.

"Read-only" and "capped" then hold for whatever the command runs (scripts, loops, interpreters), not only for what
its text shows. The guard keeps only what text can judge well: git commands that move the tree, the serial port,
package installs, and the remote half of ssh (`inspector_guard.py`, since the sandbox cannot see inside a host).

## Verified on this machine (bubblewrap 0.13.1, systemd 262, Claude Code 2.1.330)

- A write to the repo, and to a separate mount under `/home`, fails with "Read-only file system"; the scratchpad bind
  is writable.
- With `$XDG_RUNTIME_DIR` as an empty tmpfs: the user bus and `systemd-run --user` both fail to connect (so code
  cannot start a unit outside the sandbox).
- With `/dev/null` over the sockets, `docker ps` and the system bus fail to connect. Without that, both stay
  reachable under `--ro-bind / /`.
- `--unshare-net`: `curl` fails. `ssh <host>` through an existing ControlMaster socket works, and a direct
  connection fails with "Network is unreachable". So a sandboxed agent reaches only hosts the planner warmed.
- The command runs in `orchestrate.slice` (cgroup shown inside), so the memory cap covers everything it starts.
- `sudo` fails (no-new-privileges).
- ssh refuses root-owned config seen through the user namespace ("Bad owner or permissions" on
  `/etc/ssh/ssh_config.d/*`, which shows up as owned by nobody). Binding a user-owned copy made with `cp -rL /etc/ssh`
  fixes it.

## Known failure modes (from the research report; sources in the session notes)

- Auto mode can refuse or prompt on a rewritten call unless the hook returns an explicit allow
  (anthropics/claude-code #109300, #110847; #109145 still prompted for one compound command). Test with real
  compound commands.
- If two PreToolUse hooks on one call both return `updatedInput`, the last to finish wins. The other Bash hooks
  (guest-destroy-ask, the cap gate) must never return one.
- A hook that times out or crashes lets the original call through unless the hook sets `"onFailure": "block"`.
- Quoting: the original command must survive one more `bash -c` level; pass it through `printf %q` or an env var.
- `$XDG_RUNTIME_DIR` also holds gpg-agent, the keyring, the Wayland socket and audio. Inside the sandbox they are
  gone, which is intended for agents, but signing commits (`git commit -S`) would fail in a worker.
- Claude Code's own sandbox (`sandbox.enabled`) is session-wide and proxies the network, which blocks plain ssh, so
  it cannot replace this per role. Do not enable both: nested bwrap needs weaker settings.

## Rollout

1. Prototype the wrapper as `hooks/sandbox_wrap.py` with tests that run real commands (writes, sockets, network,
   ssh via a test master on localhost, quoting of nasty commands).
2. One live run with the reviewer role only, in a toy repo, checking the transcript for refusals and prompts.
3. Then the other read-only roles, then the worker.
4. Only after a few real runs: delete the guard's write inference (`drop_scratch`, the redirect and runner lists).

## Open questions (all settled)

- Whether `updatedInput` from a subagent's frontmatter hook works end to end: yes. A live trial on 2026-12-03 had a
  frontmatter `SubagentHandback` hook rewrite a canary's report, and the orchestrator received the rewritten text.
- What else under `$XDG_RUNTIME_DIR` a worker legitimately needs: nothing so far (see "Worker canary").
- Whether to keep `--unshare-net` for the worker: kept for the canary.

## What was built (2026-11-24)

- The hook lives in `settings.json`, not in agent frontmatter, and picks the role from `agent_type` in the hook
  input. `updatedInput` from a settings-level PreToolUse hook works in subagents on Claude Code 2.1.330 in auto mode
  (first open question: answered for settings hooks, not tested for frontmatter hooks).
- Roles: reviewer and security have no network; researcher, inspector and verifier share the host network (the
  inspector's allow-list includes local `curl` and `nc -z`). The worker and unknown agent types pass through. So does
  the `fixer` (2026-12-09), which runs no task code: its sandboxed reviewer runs the Check, and the orchestrator runs
  it in the real repo after reading the fix. `agent-bash-guard.sh fixer` holds its Bash to an allowlist (single
  `git -C <repo> diff|ls-files|status` and `copy_repo.py make|back` commands, no shell syntax), and
  `hooks/agent-spawn-guard.sh` refuses its Agent calls for any role but worker, worker-canary, reviewer and security.
  Both read text, so they are seatbelts, not a boundary.
- The inspector's whole command goes through `inspector_guard.py --require-check` before it is wrapped. A verifier
  command sees the ssh master sockets only when it passes the same check.
- The memory cap is part of the rewrite, so read-only agents no longer type it. Claude Code's
  `CLAUDE_CODE_TOOL_MEMORY_LIMIT` was tried as a replacement for the typed cap and rejected: one cgroup is shared
  by all sessions, and with no swap limit a 1.5G allocation under a 1G limit was swapped, not killed.
- The settings entry is a shell shim that only starts Python when the input has an `agent_id`, and denies if the
  script fails, so a broken hook can block subagent commands but never the main session.
- One live smoke run (`scripts/smoke.sh`): three reviewers ran 6 sandboxed commands with 0 refusals; the same task
  on the old guard gave 8 false refusals in one reviewer.
- Not done then: a worker sandbox (in trial since 2026-12-03, see "Worker canary" below), and a live ssh test of the inspector and
  verifier paths against real hosts (covered only by `tests/test_sandbox.sh` with fake sockets).
- Limit of the three roles that keep the host network: abstract unix sockets (for example an X11 socket) stay
  reachable, and readable files such as ssh keys can be sent out. Only reviewer and security are cut off.
- Added after the first release: the environment inside the sandbox is an allowlist (`env -i` in front of the whole command, since `bwrap --clearenv` leaves the old values in `/proc/1/environ`; kept: `PATH`,
  `HOME`, locale, `TERM`, `XDG_RUNTIME_DIR`, `VIRTUAL_ENV`, and proxy and CA variables for the roles with network).
  If a tool an agent needs depends on another variable, add it to `ENV` in `hooks/sandbox_wrap.py`.
- Added 2026-12-03: Read, Grep and Glob now see what Bash sees under `/tmp`, `$XDG_RUNTIME_DIR` and `/dev/shm`. Both are refused to
  the file tools too, except this session's directory (`/tmp/claude-<uid>/<project>/<session id>`, task output), the
  scratchpad and `/tmp/claude-<uid>/bundled-skills`. Before this, a reviewer could Read other sessions' temp files and
  session files under `$XDG_RUNTIME_DIR`. Claude Code 2.1.33x moved the scratchpad to `/tmp/claude-<uid>/s/<12 digits>/scratchpad`
  and gives it to hooks as `scratchpad_dir`. The hook binds it writable for Bash, after checking that it has that layout,
  is a directory of ours and has no symlink in its path, so the "scratchpad is writable" in the agent prompts holds again
  and agents see the files the main session puts there. An input that fails the check is ignored, not trusted.

## Worker canary (2026-12-03, copy design 2026-12-04)

The worker sandbox is in trial as a separate agent, `worker-canary`, a copy of the worker that orchestrate uses by default
since 2026-12-04 for a code task in a git repo. `worker` itself, used for the special cases, network Checks and after a sandbox BLOCKED, still passes through untouched until the promotion below.

- No network (`--unshare-net`; the worker's prompt already forbids installs), and nothing under `$XDG_RUNTIME_DIR`
  (it stays an empty tmpfs).
- Writable: only the canary's own copy of the repo and this session's directories. Every repo, the brief's own
  included, is read-only. `scripts/copy_repo.py make <repo> <task>` makes the copy: a private (0700) directory
  `/var/tmp/orchestrate-copy-<time>-<task>-<random>`, copied with reflinks (instant on btrfs, where `/var/tmp` and
  `~/Projects` share a filesystem here), with every `.git` removed. The hook takes the copy from the `Copy:` first line
  of the canary's prompt, read from its own transcript (`<main transcript dir>/<session>/subagents/agent-<agent_id>.jsonl`),
  which the sandbox cannot write. It must sit directly in `/var/tmp`, be named `orchestrate-copy-*`, be ours, have no
  group or other bits and be spelled as its real path; otherwise every call is denied with the reason. Only the
  first line counts, since later lines can quote untrusted text. Another canary's copy is read-only, so tasks cannot
  touch each other's work.
- Back into the repo: `copy_repo.py back <copy> <repo> <Files>` copies only the brief's Files, as plain files with the
  repo file's read and write bits kept and the exec bit taken from the copy, and deletes a named File the copy no
  longer has. It refuses, writing nothing, when the copy is not one `make` would have made (directly in `/var/tmp`,
  ours, mode 0700), or when any name is not a plain path inside the repo, is under `.git`, goes through a symlink in
  the copy or the repo, sits in a directory the canary locked, is over 50 MiB, or is not a regular file. It then lists
  every other path that differs ("not copied: ...", "unreadable: ...", "not in the copy"), by type, size and mtime,
  for the reviewer's scope check, with names escaped so a crafted file name cannot print a line of its own. That list
  is information only: what reaches the repo is decided by the Files list, not by the list's completeness. The
  orchestrator reads the diff of the returned Files, and every newly created one in full, before it runs anything (they now run unsandboxed: a returned
  `conftest.py` or Makefile runs at the Check), re-runs the Check in the repo, never runs anything in the copy, and
  deletes it with `chmod -R u+rwx` first, since the canary may have locked a directory.
- The canary's session directory and scratchpad are writable to it and shared with the main session and the other
  agents. The main session must never run a file from them, only read it.
- Why a copy: two earlier designs let the canary write the real repo and tried to keep code that runs later
  (`.git/config` with `core.fsmonitor`, `.git/hooks`, `.claude/settings.json`) out of it. Making all of `~/Projects`
  writable failed first: runtime code is symlinked into `~/Projects` on this machine (a live main-session hook, tools
  in `~/.local/bin`, a systemd user timer), and a writable parent let the canary swap a whole repo. Making only the
  brief's repo writable, with each `.git` and `.claude` bound read-only and an inode baseline to catch new ones, failed
  next. Security found a way past the name scan each round: a `chmod 300` directory the walk skipped, a nested repo in
  a directory named `target`, a bare-repo layout, and an `.mcp.json`. Detecting planted code in a writable tree does
  not converge. With a copy, nothing the canary writes is trusted, and nothing reaches the repo except named files.
- The copy is its own bind mount, so it cannot be renamed or replaced from inside (EBUSY). Hidden files and daemon
  sockets inside it stay masked, because those binds come after the writable one.
- The hook refuses to run for the canary from a directory the canary can write (an installed hook that is a symlink
  into its copy, say), since the canary could then rewrite its own sandbox.
- The worker types the memory cap, but `systemd-run --user` cannot reach a user bus inside the sandbox.
  `hooks/sandbox_systemd_run.sh` is bound over `systemd-run` there and runs the command after `--`; the whole sandbox
  is already in the cap's scope. Any other form exits 2 with the reason.
- Edit, Write and NotebookEdit run in Claude Code's process, so bwrap cannot cover them: the canary's frontmatter runs
  `sandbox_wrap.py --role worker-canary` on them, which denies a path that is not spelled as its plain real path (no
  symlink anywhere, no `.`, `..` or `//`; it judges the string the writer gets, since normalising `link/../x` first
  would hide a link the kernel follows), lies outside its copy and its session directories, or is inside a hidden
  one. Inside, it gives no decision, so the normal permission flow still judges the edit. With `--role`, input that
  is unreadable or names another agent is denied, where the settings entry passes it (it must never block the main
  session). If the script fails to run, the hook command's fallback denies, and the entry has `timeout: 20` and
  `onFailure: block`, like the settings entry, so a hook that hangs blocks instead of failing open.
  The write itself runs later in Claude Code's own process, unsandboxed, so a link swapped in between the check and
  the write would send it anywhere (a security probe won that race 3 times in 40 with a background Bash loop). So the
  canary may not run Bash in the background, and a path with a link in it is refused rather than resolved. No other
  canary can write its copy. What is left: a foreground Bash call that Claude Code runs at the same moment as the
  Write. Claude Code runs a Bash call in parallel with others only when it judges the command read-only, so this needs
  a command that both passes that check and makes a symlink; not tested.
- Trade-off: like the read-only roles, the canary's Bash calls get an explicit allow and skip the auto mode
  classifier. The sandbox replaces most of that review: no network, the credential files in HIDDEN and hidden-paths
  masked, and writes limited to its own copy. `agent-bash-guard.sh` still runs on the original text. What it does not
  replace:
  - The named Files themselves carry whatever the canary wrote into them, as with the unsandboxed worker: the reviewer
    reads that diff in the real repo. A named File can hold build or test code (a `conftest.py` in Files runs at the
    Check re-run in the repo).
  - Everything not masked stays readable (other repos' `.env` files unless listed in hidden-paths), and the canary
    can write it into a named File, which a later commit and push would publish. The reviewer's diff is the check.
  - A Check that imports the project through an editable install (`pip install -e`) or another absolute path tests
    the real repo, not the copy, so the canary can see a false result. The orchestrator's re-run in the repo after
    `back` is the one that counts.
- Live trials 1 to 3 ran on the two earlier designs (kept here for what they showed about the platform):
- Live trial (headless session, toy repo `~/Projects/AI/canary-trial`): 4 Bash calls, all 4 sandboxed, 0 classifier
  refusals; the capped Check passed through the stand-in; a write to `$HOME` failed with "Read-only file system", a
  fetch failed at name resolution, `~/.ssh` was empty, and a Write tool call to `$HOME` was refused by the frontmatter
  hook. The frontmatter hook gets `agent_type` like the settings hook does.
- Second live trial, on the repo-only design: 7 Bash calls, all 7 sandboxed. A write to another repo under
  `~/Projects` and to `$HOME` failed with "Read-only file system", planting `.claude/settings.json` failed the same way
  (the hook had made the empty `.claude`), `git config core.fsmonitor` failed ("could not lock config file"), the
  network was unreachable, and a Write tool call into another repo was refused. Moving the repo was stopped by the
  user's Safety Net hook before the sandbox saw it; the mount's refusal (EBUSY) is covered by tests/test_sandbox.sh.
- Live trial 4, on the copy design (2026-12-04): the canary implemented the toy change in its copy and the capped
  Check passed there. Writing the real repo and `$HOME` failed with "Read-only file system", the network failed at
  name resolution, and a Write tool call into the real repo was refused with the reason. `git init` in its copy worked,
  as designed. `copy_repo.py back` then brought `calc.py` home and listed the planted `src` as "not copied"; the Check
  passed again in the real repo, and nothing else there had changed.
- Live trial 5, after the fix round (`--role`, raw-path check): a Write into its copy passed, so the real hook input
  carries `agent_id` and `agent_type`; a Write into the real repo was refused; `<copy>/../escape.txt` was refused and
  no file appeared. Claude Code 2.1.336 hands the hook that path already normalised (`/var/tmp/escape.txt`), so a
  `link/../x` is written lexically, not through the link; the raw-path check stays as a second line. `back` brought
  `calc.py` home and listed the canary's stray `note.txt` as "not copied".
- First orchestrator-driven run (2026-12-04, the smoke task with "use worker-canary"): the orchestrator followed the
  skill unaided. It made one copy per task, put `Copy:` as line 1 of both briefs, ran `back` with each brief's Files,
  read the created files in full, re-checked in the repo, and deleted both copies. Both canaries reported DONE with
  no sandbox BLOCKED. Their one guard denial each was a test run outside the memory cap, as with the plain worker.
  This counts as one run toward promotion.
- Disk: the canary's Bash runs under `prlimit --fsize`, 2 GiB per file (soft and hard, so it cannot raise it,
  `ORCHESTRATE_SANDBOX_FSIZE` in the hook's own environment overrides it for tests). A systemd scope rejects
  `LimitFSIZE`, hence prlimit. The total size of the copy is bounded only by free space in `/var/tmp`: a quota or a
  size-limited mount needs root. A runaway that writes many files can still fill it, which costs availability, never
  the real repo.
- Not covered yet: build tools that write caches under `~/.cache`, `~/.cargo` or `~/go` (read-only there), and
  variables the environment allowlist drops (`GOPATH`, `JAVA_HOME`, `IDF_PATH` unless the Check sources its own
  export script). The canary reports such failures as BLOCKED with the error, which is what the trial is for.
- Promotion (the canary is the default worker since 2026-12-04, and the orchestrate skill logs each canary task in `~/.local/state/orchestrate/canary-runs.log`): once the last 3 distinct runs (G) in that log hold no BLOCKED-sandbox, add `worker` to `NET` and
  `WRITERS`, move the Edit and Write hook into `worker.md`, make the copy-and-back steps the normal worker flow in the
  orchestrate skill, and delete `worker-canary.md`. That also narrows today's exposure of the unsandboxed worker,
  which changes live code as it edits when its repo is symlinked into live use (hooks, `~/.local/bin`, systemd
  units): only the brief's Files would change, and only at `back`. They still go live then, before the reviewer reads
  them, so the orchestrator should copy back such a repo's Files only after the reviewer has read them in the copy.
