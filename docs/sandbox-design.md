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

## Open questions

- Whether `updatedInput` from a subagent's frontmatter hook works end to end on this version (evidence so far is a
  bug report that used it, not a test).
- What else under `$XDG_RUNTIME_DIR` a worker legitimately needs (settled for the canary: nothing; see "Worker canary").
- Whether to keep `--unshare-net` for the worker by default (it blocks `pip install` and `npm install`). Settled for the canary: kept.

## What was built (2026-11-24)

- The hook lives in `settings.json`, not in agent frontmatter, and picks the role from `agent_type` in the hook
  input. `updatedInput` from a settings-level PreToolUse hook works in subagents on Claude Code 2.1.330 in auto mode
  (first open question: answered for settings hooks, not tested for frontmatter hooks).
- Roles: reviewer and security have no network; researcher, inspector and verifier share the host network (the
  inspector's allow-list includes local `curl` and `nc -z`). The worker and unknown agent types pass through.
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

## Worker canary (2026-12-03)

The worker sandbox is in trial as a separate agent, `worker-canary`, a copy of the worker that the planner uses only
when named. `worker` itself still passes through untouched until the canary has done real orchestrate tasks.

- Settled the two open questions: no network (`--unshare-net`; the worker's prompt already forbids installs), and
  nothing under `$XDG_RUNTIME_DIR` (it stays an empty tmpfs).
- Writable: only the repo the brief names, this session's directories, and `/var/tmp/orchestrate-copy-*` build copies
  that are ours and not symlinks. The hook takes the repo from the `Repo:` line of the canary's prompt, read from the
  first line of its own transcript (`<main transcript dir>/<session>/subagents/agent-<agent_id>.jsonl`), which the
  sandbox cannot write. It must be an absolute path to a git repo strictly under `~/Projects`; otherwise every call
  is denied with the reason. Only the prompt's first line counts, since later lines can quote untrusted text.
  Orchestrate's worker prompt is `Repo: <R>` and then the brief path, for this.
  The first design made all of `~/Projects` writable, and a security review showed why that fails: this machine has
  runtime code symlinked into `~/Projects` (a live main-session PreToolUse hook, tools in `~/.local/bin`, a systemd
  user timer), and a writable parent let the canary swap a whole repo for a copy with planted git hooks.
- The repo is its own bind mount, so it cannot be renamed or replaced from inside (EBUSY). Hidden files and daemon
  sockets inside it stay masked, because those binds come after the writable one (sockets are found to depth 5 under
  `$HOME`, as for the other roles, so a deeper one stays reachable). Masks are computed when the call starts, so a
  hidden file created during the call is not masked.
- Read-only inside the repo: every `.git` (a directory, or the file of a worktree) and every `.claude`, at any depth
  outside `node_modules`, `.venv`, `venv`, `target` and `__pycache__`. Code there runs later, unsandboxed:
  `core.fsmonitor` in `.git/config` runs on a plain `git status`, and `.git/hooks` and `.claude/settings.json` hooks
  run in the main session. A repo with no `.claude` gets an empty one, made by the hook before the call (git does not
  show an empty directory), so that it too is bound read-only. Read-only git still works. A `.git` or `.claude`
  that is a symlink is refused (every call denied with the path), since a bind would protect its target, not it.
- New or swapped ones: bwrap can only bind what exists, so `git init` in a subdirectory, or renaming a directory that
  holds a nested repo and putting a new one in its place, cannot be stopped in the call itself. The hook records each
  `.git` and `.claude` path with its inode at the canary's first call, in `~/.local/state/orchestrate/canary/`
  (read-only to the sandbox), and denies every later Bash, Edit and Write call while one is new or has another
  inode. The canary then cannot remove it, so its report (a `SubagentHandback` hook in its frontmatter) is
  delivered with a `SANDBOX ALERT` line naming the path on top, for the orchestrator to remove it. git status does
  not show a nested `.git` inside a tracked directory, which is why the reviewer's SCOPE line cannot be the check.
- The hook refuses to run for the canary from a directory the canary can write (a settings entry pointing at a repo
  checkout under `~/Projects` instead of `~/.claude/hooks`), since the canary could then rewrite its own sandbox.
- The worker types the memory cap, but `systemd-run --user` cannot reach a user bus inside the sandbox.
  `hooks/sandbox_systemd_run.sh` is bound over `systemd-run` there and runs the command after `--`; the whole sandbox
  is already in the cap's scope. Any other form exits 2 with the reason.
- Edit, Write and NotebookEdit run in Claude Code's process, so bwrap cannot cover them: the canary's frontmatter runs
  `sandbox_wrap.py` on them, which denies a path that goes through any symlink, lies outside the writable
  directories or inside a hidden one, or has a `.git` or `.claude` component. Inside, it gives no decision, so the
  normal permission flow still judges the edit. If the script fails to run, the hook command's fallback denies.
  The write itself runs later in Claude Code's own process, unsandboxed, so a link swapped in between the check and
  the write would send it anywhere (a security probe won that race 3 times in 40 with a background Bash loop). So the
  canary may not run Bash in the background, and a path with a link in it is refused rather than resolved. What is
  left: another canary working in the same repo at the same moment could still swap one in.
- Trade-off: like the read-only roles, the canary's Bash calls get an explicit allow and skip the auto mode
  classifier. The sandbox replaces most of that review: no network, the credential files in HIDDEN and hidden-paths
  masked, and writes limited to its own repo, with that repo's `.git` and `.claude` read-only. `agent-bash-guard.sh`
  still runs on the original text. What it does not replace:
  - Inside its repo the canary can change any file, not only its brief's Files. The per-task reviewer's SCOPE line
    (files changed outside Files, untracked ones included) is what catches that; a new path that `.gitignore` hides
    does not show there.
  - Every `/var/tmp/orchestrate-copy-*` build copy is writable by every canary, so one task could change another
    task's copy, which the orchestrator later builds. Copies hold no `.git`, and the build runs in the cap like any
    Check, but it is not isolated per task.
  - Everything not masked stays readable (other repos' `.env` files unless listed in hidden-paths), and the canary
    can copy it into its repo, which a later commit and push would publish. The SCOPE line is again the check.
  - Planted code outside `.git` and `.claude` (a Makefile, a `conftest.py`, a package script, an `.envrc`) still runs
    when someone builds or enters the repo later, as with the unsandboxed worker. So does code in the repo that is
    symlinked into live use elsewhere: a worker briefed on such a repo changes live code, sandbox or not.
  - A canary that creates thousands of `.git` or `.claude` directories slows its own later calls or overflows their
    argument list; that only breaks its own sandbox.
- Live trial (headless session, toy repo `~/Projects/AI/canary-trial`): 4 Bash calls, all 4 sandboxed, 0 classifier
  refusals; the capped Check passed through the stand-in; a write to `$HOME` failed with "Read-only file system", a
  fetch failed at name resolution, `~/.ssh` was empty, and a Write tool call to `$HOME` was refused by the frontmatter
  hook. The frontmatter hook gets `agent_type` like the settings hook does.
- Second live trial, on the repo-only design: 7 Bash calls, all 7 sandboxed. A write to another repo under
  `~/Projects` and to `$HOME` failed with "Read-only file system", planting `.claude/settings.json` failed the same way
  (the hook had made the empty `.claude`), `git config core.fsmonitor` failed ("could not lock config file"), the
  network was unreachable, and a Write tool call into another repo was refused. Moving the repo was stopped by the
  user's Safety Net hook before the sandbox saw it; the mount's refusal (EBUSY) is covered by tests/test_sandbox.sh.
- Not covered yet: build tools that write caches under `~/.cache`, `~/.cargo` or `~/go` (read-only there), and
  variables the environment allowlist drops (`GOPATH`, `JAVA_HOME`, `IDF_PATH` unless the Check sources its own
  export script). The canary reports such failures as BLOCKED with the error, which is what the trial is for.
- Promotion: once a few real orchestrate tasks ran on the canary without a sandbox BLOCKED, add `worker` to `NET` and
  `WRITERS`, move the Edit and Write hook into `worker.md`, and delete `worker-canary.md`.
