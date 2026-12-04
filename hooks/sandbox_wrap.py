#!/usr/bin/env python3
"""PreToolUse hook for Bash, Read, Grep and Glob (and, from worker-canary's frontmatter, Edit and Write): run the
read-only agents' commands inside a bubblewrap sandbox and the memory cap, and keep credential files (HIDDEN plus ~/.config/orchestrate/hidden-paths) from them in both.

For the reviewer, security, researcher, inspector, verifier and Explore agents it returns "allow" with the command rewritten
to run under systemd-run (the cap) and bwrap: the whole disk read-only, a private /tmp, no user bus, docker socket or
ssh agent, no network unless the role needs it, and only this session's scratch directory writable. Read-only then
holds in the kernel for whatever the command starts, so nothing here reads the command text to guess at writes.
The main session, the worker and unknown agent types pass through untouched (exit 0, no output). worker-canary (the worker
in trial) gets the same sandbox plus the repo its brief names and the build copies writable, and its Edit and Write are held
to those directories.
The allow skips the permission classifier for these calls, so every error after the role is known is a deny.
Design and probes: docs/sandbox-design.md. Tests: tests/test_sandbox.sh (they run the rewritten commands for real).
"""
import json, os, re, shlex, shutil, stat, subprocess, sys, tempfile

NET = {"reviewer": False, "security": False, "researcher": True, "inspector": True, "verifier": True,
       "Explore": False,   # Explore: the built-in read-only search agent, which CLAUDE.md sends read-only reviews to
       "worker-canary": False}   # the worker in trial: also writes the repo its brief names and the build copies
WRITERS = ("worker-canary",)
# Credential files and dirs no sandboxed role reads; the main session and the worker keep them.
HIDDEN = ("~/.claude/.credentials.json", "~/.git-credentials", "~/.netrc", "~/.aws", "~/.azure", "~/.config/gcloud",
          "~/.config/gh", "~/.kube", "~/.docker/config.json", "~/.npmrc", "~/.pypirc")
CAP = "systemd-run --user --scope --quiet --slice=orchestrate.slice -p MemoryMax=6G -p MemorySwapMax=1G -- "
ENV = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "XDG_RUNTIME_DIR",
       "VIRTUAL_ENV")
ENV_NET = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy", "SSL_CERT_FILE",
           "SSL_CERT_DIR")
HERE = os.path.dirname(os.path.abspath(__file__))


def out(decision, reason, updated=None):
    h = {"hookEventName": "PreToolUse", "permissionDecision": decision, "permissionDecisionReason": reason}
    if updated is not None:
        h["updatedInput"] = updated
    print(json.dumps({"hookSpecificOutput": h}))
    sys.exit(0)


def read_only_probe(cmd):
    """inspector_guard.py judges the whole command: (True, "") or (False, why)."""
    r = subprocess.run([sys.executable, "-I", os.path.join(HERE, "inspector_guard.py"), "--require-check", cmd],
                       capture_output=True, text=True, timeout=8)
    return r.returncode == 0, (r.stdout + r.stderr).strip()[:300]


def hidden_paths():
    """HIDDEN plus one ~/ or absolute path per line of ~/.config/orchestrate/hidden-paths, resolved (a symlink hides
    its target). A bad line raises, and main() turns that into a deny."""
    paths: list[str] = list(HIDDEN)
    try:
        with open(os.path.expanduser("~/.config/orchestrate/hidden-paths")) as f:
            for line in f:
                p = line.strip()
                if p and not p.startswith("#"):
                    if not p.startswith(("~/", "/")):
                        raise ValueError(f"hidden-paths: {p[:60]!r} is not a ~/ or absolute path")
                    paths.append(p)
    except FileNotFoundError:
        pass
    return [os.path.realpath(os.path.expanduser(p)) for p in paths]


def session_ids(d):
    """(session id, project dir name) from the hook input, checked, never from the command text."""
    sid, proj = d["session_id"], os.path.basename(os.path.dirname(d["transcript_path"]))
    if not re.fullmatch(r"[0-9a-f-]{36}", sid) or not re.fullmatch(r"[A-Za-z0-9_.-]+", proj) or proj in (".", ".."):
        raise ValueError("unexpected session id or transcript path")
    return sid, proj


def check_base(base):
    st = os.lstat(base)   # before anything below it is trusted: whoever owns the parent could swap the leaf
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise ValueError(f"{base} is not a private directory of ours")   # someone else pre-created it in /tmp


def trusted_scratchpad(d, base):
    """scratchpad_dir from the hook input (Claude Code's <base>/s/<12 digits>/scratchpad) when it has that layout, is a
    directory of ours and no part of it is a symlink; otherwise None, and the role keeps only the session directory."""
    sp = d.get("scratchpad_dir")
    if not isinstance(sp, str) or not re.fullmatch(re.escape(base) + r"/s/[0-9]{12}/scratchpad", sp):
        return None
    try:
        st = os.stat(sp)
    except OSError:
        return None
    return sp if os.path.realpath(sp) == sp and stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() else None


def check_file_tool(tool, ti, cwd, d):
    """Read, Grep, Glob: deny a path in a hidden one, and for Grep and Glob a search root that holds one.
    These tools run in Claude Code's own process, outside bwrap, so what bwrap masks is refused here as well: keys in
    ~/.ssh and ~/.gnupg, /proc (another process's environ holds the environment the sandbox strips), and /tmp and
    $XDG_RUNTIME_DIR apart from the directories the Bash sandbox also shows (this session's directory and its
    scratchpad) and bundled-skills (Claude Code's own skill files, which loaded skills point at).
    shortcut: a symlink in the scratchpad (which these roles can write) swapped to a hidden file after this check is
    not caught; upgrade by denying paths that cross a symlink under /tmp/claude-<uid> if that race ever matters.
    Hard links cannot reach a hidden file: the scratchpad is another mount (EXDEV)."""
    # Every path key present is judged, so a harmless file_path cannot stand in for a hidden path.
    roots = [os.path.join(cwd, os.path.expanduser(v)) for v in (ti.get("file_path"), ti.get("path")) if v] or [cwd]
    if tool == "Glob" and ti.get("pattern"):
        pat = os.path.expanduser(ti["pattern"])
        if re.search(r"(^|[/{,])\.\.($|[/},])", pat):   # .. after a wildcard or in braces would escape the root below
            out("deny", "sandbox_wrap: a Glob pattern with a .. segment is refused for subagents; pass path instead")
        if os.path.isabs(pat) or re.search(r"^\s|\\|^[A-Za-z]:|[{,]\s*[/~]", pat):
            # The tool cuts its own search root out of an absolute pattern (dirname, wildcards, trailing slashes);
            # modelling that missed a case five times, so subagents give the directory as path instead. Forms the
            # tool may also read as absolute (a backslash, a drive letter, leading space, an absolute brace
            # alternative) are refused the same way.
            out("deny", "sandbox_wrap: an absolute or ambiguous Glob pattern is refused for subagents; pass the directory as path"
                " and a relative pattern")
        # A relative pattern keeps roots (path, or cwd): rg matches a slashless glob at any depth, so the whole tree under
        # path or cwd is what it can list, and without .. it cannot leave that tree.
    home = os.path.expanduser("~")
    run_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    masked = ["/tmp", os.path.realpath(run_dir), os.path.realpath("/dev/shm")]   # bwrap's --dev /dev gives Bash a private /dev/shm
    deny = hidden_paths() + [os.path.realpath(os.path.join(home, k)) for k in (".ssh", ".gnupg")] + ["/proc"] + masked
    shown = []
    try:
        base = f"/tmp/claude-{os.getuid()}"
        check_base(base)
        sid, proj = session_ids(d)
        shown = [f"{base}/{proj}/{sid}", f"{base}/bundled-skills"] + [p for p in [trusted_scratchpad(d, base)] if p]
    except (OSError, ValueError, KeyError, TypeError):
        pass   # nothing under /tmp is shown, so every path there is refused
    for r in roots:
        n = os.path.normpath(r)   # /proc/self/... would resolve in this hook's process, not Claude Code's
        p = "/proc" if n == "/proc" or n.startswith("/proc/") else os.path.realpath(r)
        for h in deny:
            if h in masked and any(p == s or p.startswith(s + "/") for s in shown):
                continue   # inside a shown directory: what it holds is the session's own
            if p == h or p.startswith(h + "/") or (tool != "Read" and h.startswith(p.rstrip("/") + "/")):
                why = ("outside this session's directories, so it is hidden as it is from your Bash" if h in masked
                       else "credential files are hidden from subagents")
                out("deny", f"sandbox_wrap: {tool} of {p} is refused: {why}")
    sys.exit(0)


def brief_repo(d):
    """The repo a writer role works in: the "Repo:" line of its prompt, read from its own transcript (the first line of
    <main transcript dir>/<session>/subagents/agent-<id>.jsonl), which its sandbox cannot write. It must be an absolute
    path to a git repo strictly under ~/Projects. Raises ValueError otherwise, which main() turns into a deny."""
    aid = d.get("agent_id")
    if not isinstance(aid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", aid):
        raise ValueError("unexpected agent id")
    sid, _ = session_ids(d)
    path = os.path.join(os.path.dirname(d["transcript_path"]), sid, "subagents", f"agent-{aid}.jsonl")
    with open(path) as f:
        c = json.loads(f.readline()).get("message", {}).get("content")
    if isinstance(c, list):
        c = "\n".join(b.get("text", "") for b in c if isinstance(b, dict) and isinstance(b.get("text"), str))
    m = re.match(r"Repo:[ \t]*(\S+)[ \t]*(?:\r?\n|$)", c if isinstance(c, str) else "")   # line 1 only: later lines may quote untrusted text
    projects = os.path.realpath(os.path.expanduser("~/Projects"))
    repo = os.path.realpath(m.group(1)) if m and os.path.isabs(m.group(1)) else ""
    if not repo.startswith(projects + "/") or not os.path.isdir(repo) or not os.path.exists(os.path.join(repo, ".git")):
        raise ValueError("this agent's prompt needs a line 'Repo: <absolute path of a git repo under ~/Projects>'; its"
                         " sandbox can write only that repo")
    return repo


def writable_dirs(d):
    """What a writer role may change besides its session directories: the repo its brief names, and the build copies
    the orchestrator made under /var/tmp (orchestrate-copy-*, ours and no symlink, since /var/tmp is shared)."""
    dirs = [brief_repo(d)]
    for name in sorted(os.listdir("/var/tmp")):
        p = os.path.join("/var/tmp", name)
        if name.startswith("orchestrate-copy-"):
            try:
                st = os.lstat(p)
            except FileNotFoundError:
                continue   # deleted since the listing
            if stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid():
                dirs.append(p)
    return [p for p in dirs if os.path.isdir(p)]


RUNS_LATER = (".git", ".claude")   # git config and hooks, Claude Code settings: code there runs later, unsandboxed
PRUNE = ("node_modules", ".venv", "venv", "target", "__pycache__")


def runs_later(top):
    """Every .git (a directory, or a file for a worktree) and .claude under top, which a writer role gets read-only.
    A symlink by either name raises: binding over it would protect its target, or fail, not the link.
    shortcut: PRUNE trees are not searched (speed), so a .git inside node_modules stays writable to Bash and is not in
    the baseline; Edit and Write refuse it by path anyway. Search them too if that ever matters."""
    found = []
    for root, dirs, files in os.walk(top):
        found += [os.path.join(root, x) for x in dirs + files if x in RUNS_LATER]
        dirs[:] = [x for x in dirs if x not in RUNS_LATER and x not in PRUNE]
    links = [p for p in found if os.path.islink(p)]
    if links:
        raise ValueError(f"{links[0]} is a symlink; the sandbox cannot protect a linked .git or .claude, so remove it")
    return found


def protected(repo):
    """The repo's .git and .claude paths, after making an empty .claude where there is none (so it too is bound
    read-only and no settings can be planted there)."""
    claude = os.path.join(repo, ".claude")
    if not os.path.lexists(claude):
        os.makedirs(claude, mode=0o700, exist_ok=True)   # exist_ok: a sibling canary may make it at the same moment
    return runs_later(repo)


def check_planted(d, repo, paths):
    """A .git or .claude made, or swapped in, after the canary's first call cannot have been bound read-only, and git
    or Claude Code would run what it holds later, unsandboxed. The first call records each path's inode in
    ~/.local/state/orchestrate/canary/ (read-only to the sandbox); every later call, and the report, is denied while
    one is new or changed. Returns the new or changed paths.
    shortcut: one small state file per canary run is never deleted; prune by age if the directory ever gets large."""
    sid, _ = session_ids(d)
    seen = {}
    for p in paths:
        st = os.lstat(p)
        seen[p] = [st.st_dev, st.st_ino]
    state = os.path.expanduser("~/.local/state/orchestrate/canary")
    os.makedirs(state, mode=0o700, exist_ok=True)
    f = os.path.join(state, f"{sid}-{d['agent_id']}.json")
    try:
        with open(f, opener=lambda p, fl: os.open(p, fl | os.O_NOFOLLOW)) as fh:
            base = json.load(fh)
    except FileNotFoundError:
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump({"repo": repo, "paths": seen}, fh)
        return []
    return [p for p in seen if base.get("repo") != repo or base.get("paths", {}).get(p) != seen[p]]


def check_write_tool(ti, cwd, d):
    """Edit, Write, NotebookEdit for a writer role: the path, symlinks resolved, must be in a directory its Bash can
    write too, and not a hidden one. Otherwise deny; inside, no output, so the normal permission flow decides."""
    fs = [ti[k] for k in ("file_path", "notebook_path") if k in ti]   # every key present, so one cannot cover another
    if not fs or not all(isinstance(f, str) and f for f in fs):
        raise ValueError("no file path")
    ok = writable_dirs(d)
    try:
        base = f"/tmp/claude-{os.getuid()}"
        check_base(base)
        sid, proj = session_ids(d)
        ok += [f"{base}/{proj}/{sid}"] + [s for s in [trusted_scratchpad(d, base)] if s]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    hidden = hidden_paths()
    inside = lambda p, roots: any(p == r or p.startswith(r + "/") for r in roots)
    for f in fs:
        p = os.path.normpath(os.path.join(cwd, os.path.expanduser(f)))
        if os.path.realpath(p) != p:   # a link could be flipped between this check and the write, which runs unsandboxed
            out("deny", f"sandbox_wrap: writing {p} is refused: the path goes through a symlink; write the real path")
        if not inside(p, ok) or inside(p, hidden) or set(p.split("/")) & set(RUNS_LATER):
            out("deny", f"sandbox_wrap: writing {p} is refused: this agent writes only in the repo its brief names, its scratchpad"
                " and the orchestrate build copies, never in .git or .claude, and never a hidden credential path")
    sys.exit(0)


def runs_ssh(cmd):
    """True when ssh is a command word: first, or right after ; & | ( ). Mentions (grep ssh, quoted text) are not."""
    try:
        toks = list(shlex.shlex(cmd, posix=True, punctuation_chars=True))
    except ValueError:
        return False   # unbalanced quotes: the sandbox still runs it, just without this hint
    return any(t == "ssh" and (i == 0 or set(toks[i - 1]) <= set(";&|()")) for i, t in enumerate(toks))


def socket_dir():
    """Directory holding ssh ControlMaster sockets, or None. Hidden from every role that may not ssh."""
    d = os.environ.get("ORCHESTRATE_SSH_SOCKET_DIR")
    if not d:
        g = subprocess.run(["ssh", "-G", "localhost"], capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"^controlpath (/.+)$", g, re.M)
        d = os.path.dirname(m.group(1)) if m else os.path.expanduser("~/.ssh/cm")
    return d if os.path.isdir(d) else None


def hidden_masters():
    """Open connections no agent may use: each ssh alias listed in ~/.config/orchestrate/ssh-hidden-hosts (one per
    line) is a privileged login to a host that also has a read-only account, reached through another alias."""
    try:
        with open(os.path.expanduser("~/.config/orchestrate/ssh-hidden-hosts")) as f:
            names = f.read().split()
    except FileNotFoundError:
        return []
    found = []
    for n in names:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", n):
            raise ValueError("ssh-hidden-hosts: not a host alias")
        g = subprocess.run(["ssh", "-G", n], capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"^controlpath (/.+)$", g, re.M)
        if not m:
            raise ValueError(f"ssh-hidden-hosts: no control path for {n}")
        if os.path.exists(m.group(1)):
            # shortcut: a connection opened while the agent's command runs is not masked, open it before dispatch
            found.append(m.group(1))
    return found


def find_sockets(top, depth):
    """Unix sockets under top. A slow or failing search raises, which denies the call."""
    # shortcut: depth-limited so the hook stays fast, a socket nested deeper stays reachable (README, Limits)
    r = subprocess.run(["find", "-H", top, "-xdev", "-maxdepth", str(depth), "-type", "s"],
                       capture_output=True, text=True, timeout=3)
    return [p for p in r.stdout.split("\n") if p]


def ssh_config_copy():
    """ssh refuses /etc/ssh seen through a user namespace (owner shows as nobody), so bind a user-owned copy."""
    dst = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "orchestrate", "etc-ssh")
    if not os.path.isdir(dst):   # shortcut: copied once and never refreshed, delete the directory after editing /etc/ssh
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        # build beside it, then rename: a parallel agent never sees half a copy
        tmp = tempfile.mkdtemp(dir=os.path.dirname(dst), prefix="etc-ssh.")
        try:
            for name in ("ssh_config", "ssh_config.d", "ssh_known_hosts"):
                src = os.path.join("/etc/ssh", name)
                if os.path.isdir(src):
                    shutil.copytree(src, os.path.join(tmp, name))
                elif os.path.isfile(src):
                    shutil.copy(src, tmp)
            os.chmod(tmp, 0o755)   # mkdtemp makes it 700; keep what the earlier copy had
            os.rename(tmp, dst)
        except OSError:
            if not os.path.isdir(dst):   # not the race another agent won: a real copy error
                raise
        finally:
            shutil.rmtree(tmp, ignore_errors=True)   # gone already after a successful rename
    return dst


def main():
    try:
        d = json.load(sys.stdin)
        role = d.get("agent_type") if d.get("agent_id") else None
    except Exception:
        sys.exit(0)          # not hook input at all: nothing to wrap, and the main session must never be blocked
    if role not in NET:
        sys.exit(0)
    try:
        ti = d["tool_input"]
        repo, repo_paths = "", []
        if role in WRITERS:
            repo = brief_repo(d)
            repo_paths = protected(repo)
            new = check_planted(d, repo, repo_paths)
            if d.get("tool_name") == "SubagentHandback":
                if not new:
                    sys.exit(0)
                # Delivered, not refused: every other call is denied now, so the canary cannot remove it itself.
                alert = (f"SANDBOX ALERT: {', '.join(new[:5])} appeared or was replaced while this canary ran. Remove"
                         " it (and check its config and hooks) before any git command or Claude session runs there.")
                print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                      "updatedInput": {**ti, "message": alert + "\n\n" + str(ti.get("message", ""))}}}))
                sys.exit(0)
            if new:
                out("deny", f"sandbox_wrap ({role}): {', '.join(new[:5])} appeared or was replaced after this agent"
                    " started. git or Claude Code would run what it holds outside the sandbox, so every call is refused"
                    " until it is gone. Report BLOCKED naming it; the orchestrator removes it.")
            here = os.path.dirname(os.path.realpath(__file__))   # the real file, so an installed symlink into a repo counts
            if any(here == w or here.startswith(w + "/") for w in writable_dirs(d)):
                out("deny", f"sandbox_wrap ({role}): this hook runs from {here}, which this agent can write; point"
                    " settings.json and the agent file at the installed copy in ~/.claude/hooks")
            if d.get("tool_name") == "Bash" and ti.get("run_in_background"):
                out("deny", f"sandbox_wrap ({role}): background Bash is refused for this agent (it could swap a symlink"
                    " under a parallel Edit or Write); run the command in the foreground")
        if d.get("tool_name") in ("Read", "Grep", "Glob"):
            check_file_tool(d["tool_name"], ti, d.get("cwd") or os.getcwd(), d)
        if d.get("tool_name") in ("Edit", "Write", "NotebookEdit"):
            if role not in WRITERS:
                out("deny", f"sandbox_wrap ({role}): this agent may not write files")
            check_write_tool(ti, d.get("cwd") or os.getcwd(), d)
        cmd = ti["command"]
        sid, proj = session_ids(d)
        base = f"/tmp/claude-{os.getuid()}"
        scratch = f"{base}/{proj}/{sid}"   # from the hook input, never from the command text
        os.makedirs(base, mode=0o700, exist_ok=True)
        check_base(base)
        os.makedirs(scratch, exist_ok=True)
        if os.path.realpath(scratch) != scratch or os.stat(scratch).st_uid != os.getuid():
            raise ValueError("scratch directory is a symlink or not ours")
        pad = trusted_scratchpad(d, base)
        ssh_ok = False
        if role == "inspector":
            ssh_ok, why = read_only_probe(cmd)
            if not ssh_ok:
                out("deny", f"sandbox_wrap (inspector): not a read-only probe: {why}")
        elif role == "verifier" and re.search(r"(^|[^\w.-])ssh([^\w-]|$)", cmd):
            ssh_ok, why = read_only_probe(cmd)   # anything else still runs, but with the master sockets hidden
            if not ssh_ok and runs_ssh(cmd):   # it would only die on "Bad owner or permissions": say why instead
                out("deny", f"sandbox_wrap (verifier): this ssh cannot run here: {why}. ssh works only as a read-only"
                    " probe chained after `ssh -O check <host> &&`; a script that runs ssh itself cannot run in this"
                    " sandbox, so put it under NOT JUDGED with the exact command for the main session to run.")
        b = ["bwrap", "--die-with-parent", "--new-session", "--unshare-pid"]
        if not NET[role]:
            b.append("--unshare-net")
        b += ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
        run_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        if os.path.isdir(run_dir):
            b += ["--tmpfs", run_dir]                      # user bus, systemd --user, keyring, podman socket
        b += ["--setenv", "PYTHONDONTWRITEBYTECODE", "1", "--bind", scratch, scratch] + (["--bind", pad, pad] if pad else [])
        if role in WRITERS:   # before the masks below, so hidden files and sockets inside these stay masked
            for w in writable_dirs(d):
                b += ["--bind", w, w]   # its own mount: the repo cannot be renamed or replaced from inside (EBUSY)
                for r in (repo_paths if w == repo else runs_later(w)):
                    b += ["--ro-bind", r, r]
            b += ["--ro-bind", os.path.join(HERE, "sandbox_systemd_run.sh"), os.path.realpath(shutil.which("systemd-run") or "/usr/bin/systemd-run")]
        # A read-only bind does not stop connect(), and --unshare-net does not cover path sockets: every daemon
        # socket (docker, system bus, pcscd, app control sockets under $HOME) gets /dev/null bound over it.
        home, socks = os.path.expanduser("~"), socket_dir()
        keys = [d for d in (os.path.join(home, ".ssh"), os.path.join(home, ".gnupg")) if os.path.isdir(d)]
        secrets = [p for p in hidden_paths() if os.path.lexists(p)]
        hidden = ["/tmp", run_dir] + keys + secrets + ([socks] if socks else [])   # masked as a whole below
        if NET[role]:
            hidden.append("/run/systemd/resolve")   # name lookups for the roles that keep the network
        for sock in find_sockets("/run", 3) + find_sockets(home, 5):
            if not any(sock == h or sock.startswith(h + "/") for h in hidden):
                b += ["--ro-bind", "/dev/null", sock]
        for k in keys:
            b += ["--tmpfs", k]                            # private keys: no role gets them, a master socket needs none
        for s in secrets:                                  # credential files: an empty dir, or /dev/null for a file
            b += ["--tmpfs", s] if os.path.isdir(s) else ["--ro-bind", "/dev/null", s]
        in_ssh = bool(socks) and keys[:1] == [os.path.join(home, ".ssh")] and socks.startswith(keys[0] + "/")
        if ssh_ok:
            b += ["--ro-bind", ssh_config_copy(), "/etc/ssh"]
            for name in ("config", "config.d", "known_hosts"):
                p = os.path.join(home, ".ssh", name)
                if os.path.exists(p):
                    b += ["--ro-bind", p, p]
            if in_ssh:
                b += ["--ro-bind", socks, socks]
            for sock in hidden_masters():
                b += ["--ro-bind", "/dev/null", sock]
        elif socks and not in_ssh:
            b += ["--tmpfs", socks]
        cap = "" if os.environ.get("ORCHESTRATE_SANDBOX_NO_CAP") else CAP
        # The environment is an allowlist, applied with `env -i` before bwrap starts: bwrap --clearenv would leave
        # the full environment readable in /proc/1/environ, because bwrap itself is the sandbox's first process.
        # ${V+V="$V"} is expanded by the shell that runs the command: its value, one word, nothing when unset.
        # A proxy URL that carries credentials (user:pass@) is dropped.
        keep = list(ENV) + [v for v in (ENV_NET if NET[role] else ()) if "@" not in os.environ.get(v, "")]
        env = "env -i " + " ".join('${%s+%s="$%s"}' % (v, v, v) for v in keep) + " "
        new = env + cap + " ".join(shlex.quote(x) for x in b) + " -- bash -c " + shlex.quote(cmd)
        out("allow", f"sandboxed ({role})", {**ti, "command": new})
    except SystemExit:
        raise
    except Exception as e:
        out("deny", f"sandbox_wrap ({role}): could not build the sandbox, so the command was not run: {type(e).__name__}: {e}")


if __name__ == "__main__":
    main()
