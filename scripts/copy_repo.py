#!/usr/bin/env python3
"""The two ends of a worker-canary's copy of a repo. The canary's sandbox writes only the copy, so nothing it plants
there (a .git with hooks, .claude settings, a Makefile, a symlink) reaches the real repo: only the brief's Files come
back, as plain files.

  copy_repo.py make <repo> <task>            print the path of a new private copy, /var/tmp/orchestrate-copy-<time>-
                                             <task>-<random>, made with reflinks where the filesystem allows, every .git
                                             removed (so nothing run in it can reach the real history)
  copy_repo.py back <copy> <repo> <file>...  copy each named repo-relative file from the copy into the repo (a file the
                                             copy no longer has is deleted in the repo). Refused, and nothing written,
                                             if any is not a plain relative path, is under .git, goes through a
                                             symlink on either side, or is not a regular file. Then lists every other
                                             path that differs ("not copied: ...") for the reviewer's scope check.

Exit 0 when done, 2 when refused. Never run anything from the copy: it is untrusted.
"""
import os, re, shutil, stat, subprocess, sys, tempfile, time
from typing import NoReturn

PREFIX = "/var/tmp/orchestrate-copy-"
MAX_FILE = 50 << 20   # a named file over 50 MiB is refused: back reads each one whole


def die(msg) -> NoReturn:
    print(f"copy_repo: {msg}", file=sys.stderr)
    sys.exit(2)


def show(rel):
    """A path from the untrusted copy, printed for the orchestrator: escaped, so a name cannot start a line of its own."""
    return rel if rel.isprintable() else rel.encode("unicode_escape").decode("ascii")


def remove(copy):
    subprocess.run(["chmod", "-R", "u+rwx", "--", copy], capture_output=True)   # the canary may have locked a directory
    shutil.rmtree(copy, ignore_errors=True)


def make(repo, task):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", task):
        die("the task name may hold only letters, digits, - and _")
    repo = os.path.realpath(repo)
    if not os.path.isdir(repo):
        die(f"{repo} is not a directory")
    try:
        copy = tempfile.mkdtemp(prefix=f"{os.path.basename(PREFIX)}{time.strftime('%Y%m%d-%H%M%S')}-{task}-",
                                dir=os.path.dirname(PREFIX))   # mode 0700
    except OSError as e:
        die(f"could not make the copy: {e}")
    try:
        r = subprocess.run(["cp", "-a", "--reflink=auto", "--", repo + "/.", copy + "/"], capture_output=True, text=True)
        if r.returncode:
            raise OSError(f"cp failed: {r.stderr.strip()}")
        for root, dirs, files in os.walk(copy):
            for name in [x for x in dirs + files if x == ".git"]:
                p = os.path.join(root, name)
                shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.unlink(p)
            dirs[:] = [x for x in dirs if x != ".git"]
        os.chmod(copy, 0o700)   # cp -a copied the repo's own mode onto it
    except OSError as e:
        remove(copy)   # never leave a half-made copy, which might still hold a .git
        die(f"could not make the copy: {e}")
    print(copy)


def no_link_below(top, rel):
    """True when no component of top/rel, below top, is a symlink. A missing component ends the walk (True)."""
    p = top
    for part in rel.split("/"):
        p = os.path.join(p, part)
        try:
            if stat.S_ISLNK(os.lstat(p).st_mode):
                return False
        except (FileNotFoundError, NotADirectoryError):
            return True
    return True


def kind(p):
    try:
        st = os.lstat(p)
    except (FileNotFoundError, NotADirectoryError):
        return None, None
    return stat.S_IFMT(st.st_mode), st


def plan(copy, repo, f):
    """What to do with one named file: ("write", data, dst, mode, old_data), ("delete", dst) or ("none",). Dies when refused.
    f is relative to the repo, or an absolute path inside it (briefs give Files that way)."""
    if f.startswith(repo + "/"):
        f = f[len(repo) + 1:]
    parts = f.split("/")
    if not f or f.startswith("/") or any(x in ("", ".", "..") for x in parts) or ".git" in parts:
        die(f"refused '{f}': give a plain relative path, never into .git")
    src, dst = os.path.join(copy, f), os.path.join(repo, f)
    if not no_link_below(copy, f) or not no_link_below(repo, f):
        die(f"refused '{f}': it goes through a symlink in the copy or the repo")
    for i in range(1, len(parts)):
        k, _ = kind(os.path.join(repo, *parts[:i]))
        if k not in (None, stat.S_IFDIR):
            die(f"refused '{f}': {'/'.join(parts[:i])} is not a directory in the repo")
    sk, sst = kind(src)
    dk, dst_st = kind(dst)
    if dk not in (None, stat.S_IFREG):
        die(f"refused '{f}': in the repo it is not a regular file")
    if sk is None:
        return ("delete", dst) if dk else ("none",)
    if sk != stat.S_IFREG:
        die(f"refused '{f}': in the copy it is not a regular file")
    if sst.st_size > MAX_FILE:
        die(f"refused '{f}': over {MAX_FILE >> 20} MiB")
    # Read and write bits stay the repo file's own (0644 for a new file); only the exec bit, which git tracks, comes
    # from the copy, given wherever read is.
    base = stat.S_IMODE(dst_st.st_mode) & 0o666 if dst_st else 0o644
    mode = base | ((base & 0o444) >> 2 if sst.st_mode & 0o100 else 0)
    # Read now, so nothing is written unless every file was readable. NONBLOCK and the fstat catch a file swapped for
    # a FIFO or device since the lstat above.
    with open(src, "rb", opener=lambda p, fl: os.open(p, fl | os.O_NOFOLLOW | os.O_NONBLOCK)) as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            die(f"refused '{f}': in the copy it is not a regular file")
        data = fh.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        die(f"refused '{f}': over {MAX_FILE >> 20} MiB")
    old = None
    if dk:
        with open(dst, "rb") as fh:
            old = fh.read()
    return ("write", data, dst, mode, old)


def differs(copy, repo, named):
    """Paths that differ between copy and repo (type, size or mtime; cp -a kept the mtimes), not in named. Informational:
    a change that keeps size and mtime is missed. shortcut: one walk of each tree; fine for repos, slow on huge ones."""
    out, seen = [], set()
    for root, dirs, files in os.walk(copy, onerror=lambda e: out.append(f"unreadable: {show(os.path.relpath(e.filename, copy))}")):
        for name in dirs + files:
            p = os.path.join(root, name)
            rel = os.path.relpath(p, copy)
            seen.add(rel)
            if rel in named:
                continue
            try:
                a, b = kind(p)[1], kind(os.path.join(repo, rel))[1]
            except OSError:   # a directory the canary left listable but not enterable
                out.append(f"unreadable: {show(rel)}")
                continue
            if a is None:
                continue   # gone since the listing
            if b is None or stat.S_IFMT(a.st_mode) != stat.S_IFMT(b.st_mode) or (
                    stat.S_ISREG(a.st_mode) and (a.st_size, a.st_mtime_ns) != (b.st_size, b.st_mtime_ns)):
                out.append(f"not copied: {show(rel)}")
                if stat.S_ISDIR(a.st_mode):
                    dirs[:] = [x for x in dirs if os.path.join(root, x) != p]   # a new directory: list it once
    for root, dirs, files in os.walk(repo):
        dirs[:] = [x for x in dirs if x != ".git"]
        for name in files:
            rel = os.path.relpath(os.path.join(root, name), repo)
            if rel not in seen and rel not in named:
                out.append(f"not in the copy (left as is): {show(rel)}")
    return out


def back(copy, repo, files):
    if not files:
        die("name the files to copy back (the brief's Files)")
    copy, repo = os.path.normpath(copy), os.path.realpath(repo)
    st = os.lstat(copy) if copy.startswith(PREFIX) and os.path.dirname(copy) == os.path.dirname(PREFIX) else None
    if (not st or os.path.realpath(copy) != copy or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid()
            or st.st_mode & 0o077):
        die(f"{copy} is not a copy made by copy_repo.py make")
    if not os.path.isdir(repo):
        die(f"{repo} is not a directory")
    files = [f[len(repo) + 1:] if f.startswith(repo + "/") else f for f in files]
    try:
        steps = [plan(copy, repo, f) for f in files]   # every file judged before anything is written
    except OSError as e:   # a directory the canary locked, say
        die(f"refused: {e}")
    for f, s in zip(files, steps):
        if s[0] == "write":
            _, data, dst, mode, old = s
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dst), prefix=".copy_repo-")
            with os.fdopen(fd, "wb") as out:
                out.write(data)
            os.chmod(tmp, mode)
            os.replace(tmp, dst)
            print(f"{'created' if old is None else 'unchanged' if old == data else 'updated'}: {f}")
        elif s[0] == "delete":
            os.unlink(s[1])
            print(f"deleted: {f}")
        else:
            print(f"absent in both: {f}")
    for line in differs(copy, repo, set(files)):
        print(line)


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["make"] and len(a) == 3:
        make(a[1], a[2])
    elif a[:1] == ["back"] and len(a) >= 3:
        back(a[1], a[2], a[3:])
    else:
        die("usage: copy_repo.py make <repo> <task> | copy_repo.py back <copy> <repo> <file>...")
