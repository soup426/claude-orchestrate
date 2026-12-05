#!/usr/bin/env python3
"""Classify a Bash command by what it does on a remote host. Prints one word:

  none     nothing runs on a host: ssh/scp/rsync/sftp only appear as text (a grep pattern, a commit message, a
           heredoc into cat) or as a local ssh action (-G, -V, -O check/exit/stop)
  inline   ssh runs a one-line command whose whole text is in the command itself
  carries  everything else that names a remote command

It is an allowlist. A command is none or inline only when every segment (split at ; && || | & and newlines) is
one of these shapes, and nothing else in the command can feed or run a remote command:
  - `[timeout ...] ssh [allowlisted flags] host 'remote command'`, with no local stdin (no pipe into it, no <, no
    here-document or here-string) and no local expansion in the remote command, whose remote command does not
    redirect into a file, tee, base64, curl, wget, dd, or pipe into a shell or interpreter
  - a data command (grep, cat, head, jq, git without a `!` alias, sed without its e command, ...)
  - an assignment, a `for NAME in WORDS` header, a keyword (if, then, do, done, ...), or any other command whose
    own words never mention ssh, scp, rsync or sftp, which reads no local stdin, and which comes after no
    assignment, for list or written file holding a remote command (it might run that)
Groups, subshells, functions, case, while and until, process substitution, `<&`, a variable as the command word,
a parse error and a command over MAX_LEN characters are all "carries". A $(...) or backtick is classified on its
own, and is "carries" when its segment has stdin. main-bash-cap-gate.sh asks before a "carries" command while
review is owed.
"""
import os
import re
import sys

WORD = re.compile(r"(^|[^A-Za-z0-9_.-])(ssh|scp|rsync|sftp|ssh-copy-id)([^A-Za-z0-9_-]|$)")
ANY_REMOTE = re.compile(r"ssh|scp|rsync|sftp")  # for unknown commands: any substring counts (-cscp, --ssh=...)
RANK = {"none": 0, "inline": 1, "carries": 2}
OPS = sorted([";;", ";", "&&", "&", "||", "|&", "|", "<<<", "<<-", "<<", "<>", "<&", "<", ">>", ">&", ">|", ">",
              "&>>", "&>", "(", ")"], key=len, reverse=True)
SEPS = {";;", ";", "&&", "&", "||", "|&", "|", "(", ")"}
REDIRS = {"<<<", "<<-", "<<", "<>", "<&", "<", ">>", ">&", ">|", ">", "&>>", "&>"}
MAX_LEN = 8000  # longer commands are "carries" unparsed, so padding cannot push the hook past its timeout
ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.S)
KEYWORDS = {"if", "then", "elif", "else", "fi", "do", "done", "!", "time"}
COMPOUND = {"while", "until", "case", "esac", "select", "function", "coproc", "{", "}"}
DATA = {"cat", "grep", "egrep", "fgrep", "rg", "ugrep", "echo", "printf", "head", "tail", "cut", "sort", "uniq", "wc",
        "tr", "diff", "ls", "stat", "jq", "true", "false", "test", "[", "column", "nl", "tac", "tee", "cmp", "comm",
        "ssh-keygen", "ssh-add", "basename", "dirname", "realpath", "readlink", "date", "sleep", "pwd", "cd", "less"}
# commands that run another command given as an argument
RUNNERS = re.compile(r"eval|source|\.|(ba|z|da|k|c|tc|fi)?sh|busybox|python[0-9.]*|perl|ruby|node|nodejs|deno|php|lua"
                     r"|awk|gawk|mawk|xargs|parallel|watch|su|sudo|doas|env|nohup|setsid|exec|flock|tmux|screen"
                     r"|systemd-run|script|timeout|nice|ionice|stdbuf|chronic|builtin|command|time|at|batch")
# ssh flags: no value, allowed (no forwarding, no agent or X11 forwarding, no subsystem)
SSH_FLAGS = set("46CfgKkMNnqTtvxy")
SSH_VALUE_OK = set("plicmbE")  # port, login, identity, cipher, MAC, bind address, log file
SSH_O_KEYS = {"batchmode", "connecttimeout", "controlpath", "controlmaster", "controlpersist", "serveraliveinterval",
              "serveralivecountmax", "stricthostkeychecking", "userknownhostsfile", "globalknownhostsfile",
              "loglevel", "identitiesonly", "identityfile", "port", "user", "hostname", "hostkeyalias",
              "hostkeyalgorithms", "pubkeyacceptedalgorithms", "pubkeyacceptedkeytypes", "passwordauthentication",
              "pubkeyauthentication", "kbdinteractiveauthentication", "preferredauthentications",
              "connectionattempts", "requesttty", "addressfamily", "compression", "tcpkeepalive", "updatehostkeys",
              "checkhostip", "visualhostkey", "numberofpasswordprompts", "clearallforwardings",
              "exitonforwardfailure"}
# Inside a remote command string: content written or fetched on the host. tee, base64, curl ... count in command
# position only (after a separator or quote, optionally behind a wrapper with up to 4 arguments and a /path/), so
# `pacman -Q curl` or `command -v curl` stays inline. Possessive quantifiers keep it linear on long whitespace.
_WRAP = (r"(?:(?:sudo|doas|nohup|timeout|env|exec|command(?!\s++-[vV])|time|stdbuf|nice|ionice|xargs|busybox|setsid"
         r"|chronic)(?:\s++[^\s;&|]++){0,4}?\s++)?")
_PATH = r"(?:[\w.-]*+/)*+"
REMOTE_CARRY = re.compile(
    r"<<|/dev/stdin|/dev/fd/0|/proc/self/fd/0"
    r"|(?:^|[;&|(`\"'{]|--|\b(?:then|do|else)\b)\s*+" + _WRAP + _PATH + r"(?:tee|sponge|base64|xxd|curl|wget|dd)\b"
    r"|\|&?[\s({]*+" + _WRAP + _PATH
    + r"(?:(?:ba|z|da|k|c|tc|fi)?sh|busybox|python[0-9.]*|perl|ruby|node|nodejs|deno|php|lua)\b")
# GNU sed runs a command with its e command (`1e cmd`) or the e flag of s (`s/a/b/ge`): catch both, loosely
SED_EXEC = re.compile(r"[/|#,:@!_][gpIiMm0-9w]*e[gpIiMm0-9w]*(?![A-Za-z])|(?:^|[;{}\n0-9$/\s])\s*e(?:\s|$|;)")
SED_LOOSE_E = re.compile(r"(?<![A-Za-z])e(?![A-Za-z])")  # for a sed fed by stdin: any lone e may be its e command
# options that make a data command run a program (rg --pre, sort --compress-program, ugrep --filter, git -c)
# git subcommands that only read or record locally: an ssh word in their arguments is text (a message, a pattern)
GIT_SAFE = {"commit", "log", "grep", "show", "status", "diff", "add", "tag", "branch", "checkout", "switch", "stash",
            "blame", "shortlog", "restore", "rm", "mv", "reset", "describe", "rev-parse", "ls-files"}
EXEC_OPTS = {"--pre", "--compress-program", "--filter", "--config", "--exec", "--upload-pack", "--receive-pack",
             "--open-files-in-pager", "--ext-diff", "--textconv"}
_END = r"(?![^\s;&|])"
HARMLESS_REDIR = re.compile(r"[0-9]*>&[0-9-]" + _END + r"|[0-9]*>>?\s*/dev/null" + _END + r"|&>\s*/dev/null" + _END)


class Unparsed(Exception):
    pass


def lex(text):
    """Shell words and operators. A word is a dict: v (value with quotes removed), exp (a local $ or backtick
    expansion outside single quotes), subs (text of each $(...) and `...`), fd (a digit glued to a redirect).
    A here-document's body is attached to its << operator token as 'body'."""
    toks, cur, pending, i, n = [], None, [], 0, len(text)

    def word():
        nonlocal cur
        if cur is None:
            cur = {"v": "", "exp": False, "subs": [], "op": False}
        return cur

    def flush():
        nonlocal cur
        if cur is not None:
            toks.append(cur)
            cur = None

    def dq_end(k):  # text[k] == '"' inside $(...): the index after its closing quote
        k += 1
        while k < n:
            ch = text[k]
            if ch == "\\":
                k += 2
            elif ch == '"':
                return k + 1
            elif text.startswith("$(", k):
                k = subst(k + 2, ")")[1]
            elif ch == "`":
                k = subst(k + 1, "`")[1]
            else:
                k += 1
        raise Unparsed("unterminated double quote in a substitution")

    def subst(j, close):  # j at the first char after "$(" or "`": returns (inner text, index after the closer)
        depth, k = 1, j
        while k < n:
            ch = text[k]
            if close == "`":
                if ch == "\\":
                    k += 2
                    continue
                if ch == "`":
                    return text[j:k], k + 1
            else:
                if ch == "'":
                    if k > j and text[k - 1] == "$":
                        raise Unparsed("$'...' in a substitution")
                    e = text.find("'", k + 1)
                    if e < 0:
                        raise Unparsed("quote")
                    k = e + 1
                    continue
                if ch == "\\":
                    k += 2
                    continue
                if ch == '"':
                    k = dq_end(k)  # a ")" inside double quotes does not close the substitution
                    continue
                if ch == "#" and (k == j or text[k - 1] in " \t\n;|&("):
                    raise Unparsed("comment in a substitution")  # bash skips it, and a ")" in it does not count
                if re.match(r"case\b", text[k:]) and (k == j or text[k - 1] in " \t\n;|&("):
                    raise Unparsed("case in a substitution")  # its arms end in ")"
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        return text[j:k], k + 1
            k += 1
        raise Unparsed("unterminated substitution")

    def dollar(j, w, in_dq=False):  # text[j] == "$": consume an expansion into word w, return the next index
        w["exp"] = True
        if j + 1 < n and text[j + 1] == "'" and in_dq:
            w["v"] += "$"  # inside double quotes `$'` is a literal dollar and quote
            return j + 1
        if j + 1 < n and text[j + 1] == "'":  # ANSI-C $'...': backslash escapes, \' does not end it
            k = j + 2
            while k < n and text[k] != "'":
                k += 2 if text[k] == "\\" else 1
            if k >= n:
                raise Unparsed("unterminated $'...'")
            w["v"] += text[j:k + 1]  # kept as an expansion: it may decode to anything, `ssh` included
            return k + 1
        if j + 1 < n and text[j + 1] == "(":
            inner, e = subst(j + 2, ")")
            w["subs"].append(inner)
            w["v"] += text[j:e]
            return e
        w["v"] += "$"
        return j + 1

    def heredocs(j):  # j just after a newline: read the bodies of the pending here-documents
        nonlocal pending
        for op, delim in pending:
            lines = []
            while True:
                if j >= n:
                    raise Unparsed("unterminated here-document")
                e = text.find("\n", j)
                e = n if e < 0 else e
                line = text[j:e]
                j = e + 1
                if (line.lstrip("\t") if op["v"] == "<<-" else line) == delim:
                    break
                lines.append(line)
            op["body"] = "\n".join(lines)
        pending = []
        return j

    while i < n:
        ch = text[i]
        if ch in " \t":
            flush()
            i += 1
        elif ch == "\n":
            flush()
            toks.append({"v": ";", "op": True, "nl": True})
            i = heredocs(i + 1) if pending else i + 1
        elif ch == "#" and cur is None:
            e = text.find("\n", i)
            i = n if e < 0 else e
        elif any(text.startswith(o, i) for o in OPS):
            o = next(o for o in OPS if text.startswith(o, i))
            if cur is not None and cur["v"].isdigit() and not cur["exp"] and o in REDIRS:
                cur["fd"] = True
            flush()
            t = {"v": o, "op": True}
            toks.append(t)
            i += len(o)
            if o in ("<<", "<<-"):
                while i < n and text[i] in " \t":
                    i += 1
                m = re.match(r"(['\"]?)([^\s'\";&|<>()]+)\1", text[i:])
                if not m:
                    raise Unparsed("here-document without a delimiter")
                t["quoted"] = bool(m.group(1))  # an unquoted body still runs its $(...) and backticks
                pending.append((t, m.group(2)))
                i += m.end()
        elif text.startswith("\\\n", i):
            i += 2  # a line continuation joins the lines, as in bash
        elif ch == "\\":
            word()["v"] += text[i + 1:i + 2]
            i += 2
        elif ch == "'":
            e = text.find("'", i + 1)
            if e < 0:
                raise Unparsed("unterminated single quote")
            word()["v"] += text[i + 1:e]
            i = e + 1
        elif ch == '"':
            w, i = word(), i + 1
            while True:
                if i >= n:
                    raise Unparsed("unterminated double quote")
                c = text[i]
                if c == '"':
                    i += 1
                    break
                if c == "\\" and i + 1 < n and text[i + 1] in '"\\$`\n':
                    w["v"] += "" if text[i + 1] == "\n" else text[i + 1]
                    i += 2
                elif c == "$":
                    i = dollar(i, w, in_dq=True)
                elif c == "`":
                    inner, i = subst(i + 1, "`")
                    w["exp"] = True
                    w["subs"].append(inner)
                else:
                    w["v"] += c
                    i += 1
        elif ch == "$":
            i = dollar(i, word())
        elif ch == "`":
            inner, i = subst(i + 1, "`")
            w = word()
            w["exp"] = True
            w["subs"].append(inner)
        else:
            w = word()
            w["v"] += ch
            if ch in "{*?[":
                w["glob"] = True  # unquoted brace or glob: bash may turn it into other words
            i += 1
    flush()
    if pending:
        raise Unparsed("here-document with no body")
    return toks


def worst(*classes):
    return max(classes, key=lambda c: RANK[c], default="none")


HOSTISH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@:-]*")  # a literal host: no space, glob, quote or leading dash


def safe_var(w, safe):
    """`"$h"` or `$h` where h was set in this command only to HOSTISH literals (`for h in a b`, `h=box1`)."""
    m = re.fullmatch(r"\$\{?([A-Za-z_]\w*)\}?", w["v"])
    return bool(m and m.group(1) in safe and not w["subs"])


def ssh_class(rest, stdin, safe=frozenset()):
    """rest: the words after `ssh`, redirects removed. Allowlisted flags only, flag clusters read letter by letter."""
    if stdin:
        return "carries"
    k, local_only = 0, False
    while k < len(rest) and rest[k]["v"].startswith("-") and rest[k]["v"] != "--":
        a = rest[k]["v"]
        if rest[k]["exp"] or a.startswith("--"):
            return "carries"
        k += 1
        j = 1
        while j < len(a):
            c = a[j]
            if c in SSH_FLAGS:
                j += 1
                continue
            if c in "GV":
                local_only, j = True, j + 1  # print the config, or the version: nothing runs on the host
                continue
            if c in SSH_VALUE_OK or c in "oO":
                if j + 1 < len(a):
                    val = a[j + 1:]
                elif k < len(rest):
                    val, k = rest[k]["v"], k + 1
                else:
                    return "carries"
                if c == "o" and re.split(r"[\s=]", val.strip(), maxsplit=1)[0].lower() not in SSH_O_KEYS:
                    return "carries"
                if c == "O":
                    if val not in ("check", "exit", "stop"):
                        return "carries"
                    local_only = True
                break
            return "carries"  # -R -L -D -W -J -F -A -X -s ... : forwards, proxies, configs or subsystems
    if local_only:
        return "none"
    if any(w["exp"] or w.get("glob") for w in rest[:k]):
        return "carries"  # an option value from an expansion, brace or glob: word-split into anything
    if k < len(rest) and rest[k]["v"] == "--":
        k += 1
    if k >= len(rest) or ((rest[k]["exp"] or rest[k].get("glob")) and not safe_var(rest[k], safe)):
        return "carries"  # no host, or a host from an expansion (word-split into options and a command)
    remote = rest[k + 1:]
    if remote and (remote[0]["v"].startswith("-") or remote[0].get("glob")):
        return "carries"  # OpenSSH still reads options after the host (`ssh h -L ...`, `ssh h {-R,...}`)
    if any(w["exp"] for w in remote):
        return "carries"
    # quotes and backslashes inside the remote text only hide words from the patterns (`t""ee`, `\tee`)
    text = re.sub(r"\\|''|\"\"", "", " ".join(w["v"] for w in remote))
    if "\n" in text or REMOTE_CARRY.search(text) or ">" in HARMLESS_REDIR.sub("", text):
        return "carries"  # a multi-line script, or a remote write
    return "inline"


def segment_class(seg, piped, after_ssh, depth, state):
    """One simple command. piped: a pipe ends here. after_ssh: the command left of that pipe is ssh, so the
    stdin is host output, not local content. state["remote_data"]: an earlier segment stored text naming a remote
    command (an assignment, a for list, a file written by echo or cat), which any later unknown command may run."""
    result, stdin, explicit, wrote, extra, args, k = "none", piped, False, False, [], [], 0
    while k < len(seg):
        t = seg[k]
        if not t["op"]:
            if not t.get("fd"):
                args.append(t)
            k += 1
            continue
        v, tgt = t["v"], (seg[k + 1] if k + 1 < len(seg) and not seg[k + 1]["op"] else None)
        if v in ("<<", "<<-"):
            body = t.get("body", "")
            if not t.get("quoted") and ("$(" in body or "`" in body) and WORD.search(body):
                return "carries"  # an unquoted here-document runs its substitutions
            stdin = explicit = True
            extra.append(body)
            k += 1
            continue
        if tgt is None or v in ("<&", "<>"):
            return "carries"  # <(...), >(...), <&N or a redirect with no plain target
        if v in ("<", "<<<"):
            if v == "<<<" or tgt["v"] != "/dev/null" or tgt["exp"]:
                stdin = explicit = True
            if v == "<<<":
                extra.append(tgt["v"])
        elif v in (">", ">>", ">|", "&>", "&>>") and tgt["v"] != "/dev/null":
            wrote = True
        args_or_target = tgt
        for sub in args_or_target["subs"]:
            result = worst(result, classify(sub, depth + 1))
        k += 2
    for w in args:
        for sub in w["subs"]:
            if stdin and WORD.search(sub):
                return "carries"  # a $(...) reads the same stdin as its command
            result = worst(result, classify(sub, depth + 1))
    if stdin and args and args[0]["v"] in KEYWORDS | {"for"}:
        return "carries"  # stdin on `done`, `fi`, or a pipe into `if`/`for`: it feeds the whole compound
    i, prefix_remote, prefix_exp = 0, False, False
    while i < len(args) and ((args[i]["v"] in KEYWORDS and not args[i]["exp"]) or ASSIGN.fullmatch(args[i]["v"])):
        name, _, val = args[i]["v"].partition("=")
        for sub in args[i]["subs"]:
            val = val.replace(sub, "")  # `out=$(ssh h ...)` stores host output; the $(...) was classified above
        if args[i]["v"] not in KEYWORDS and ANY_REMOTE.search(val):
            state["remote_data"] = True  # `cmd='ssh h ...'`: a later command may run it
            prefix_remote = True  # `GIT_PAGER='ssh h ...' git log`: or this one, through its environment
        if args[i]["v"] not in KEYWORDS:
            safe = state.setdefault("safe", set())
            (safe.add if HOSTISH.fullmatch(val) and not args[i]["exp"] else safe.discard)(name)
        if args[i]["v"] not in KEYWORDS and args[i]["exp"]:
            prefix_exp = True  # `LC_X=$(cat f) ssh h ...`: ssh may send the value (SendEnv)
        i += 1  # an assignment's $(...) was classified above
    if i == len(args):
        return result
    v = args[i]["v"]
    if args[i]["exp"] or v in COMPOUND:
        return "carries"
    if v == "for":
        if any(WORD.search(w["v"]) for w in args[i + 1:]):
            state["remote_data"] = True
        if i + 2 < len(args) and args[i + 2]["v"] == "in":  # `for h in a b`: h is safe as a host if every word is
            items, safe = args[i + 3:], state.setdefault("safe", set())
            ok = items and all(HOSTISH.fullmatch(w["v"]) and not w["exp"] and not w.get("glob") for w in items)
            (safe.add if ok else safe.discard)(args[i + 1]["v"])
        return result  # `for x in WORDS`: data
    if v == "timeout":
        i += 1
        while i < len(args) and args[i]["v"].startswith("-"):
            i += 2 if args[i]["v"] in ("-s", "-k", "--signal", "--kill-after") else 1
        i += 1
    elif v == "command":
        if i + 1 < len(args) and args[i + 1]["v"] in ("-v", "-V"):
            return result  # only looks the name up
        i += 1
    if i >= len(args) or args[i]["exp"]:
        return "carries"
    base = os.path.basename(args[i]["v"])
    rest = args[i + 1:]
    if base != "ssh" and (base not in DATA or base == "printf"):
        state.pop("safe", None)  # declare, read, printf -v, export...: any of them may reset a host variable
    text = " ".join(w["v"] for w in args[i:]) + "\n" + "\n".join(extra)
    if prefix_remote and base != "ssh":
        return "carries"
    if base == "ssh":
        return "carries" if prefix_exp else worst(result, ssh_class(rest, stdin, state.get("safe", frozenset())))
    if base in ("scp", "rsync", "sftp", "ssh-copy-id"):
        return "carries"
    if base in DATA or base in ("sed", "git"):
        if base in ("git", "sed", "sort", "rg", "ugrep", "less") and state.get("remote_data") \
                and any(w["exp"] for w in rest):
            return "carries"  # `x='push ssh://h/r'; git $x`: the stored text becomes its arguments
        if base in ("sed", "sort", "rg", "ugrep") and state.get("remote_data"):
            return "carries"  # `echo 'ssh h ..' > x; sed e x`, `rg --pre ./x`: it may run the stored text
        for j, w in enumerate(rest):  # an option that runs a program: `rg --pre 'ssh h'`, `git grep -O'ssh ...'`
            v = w["v"]
            short = base == "git" and v[:2] in ("-c", "-O")
            opt = next((o for o in EXEC_OPTS if v == o or v.startswith(o + "=")), None)
            if short or opt:
                val = v + " " + (rest[j + 1]["v"] if j + 1 < len(rest) else "")
                if ANY_REMOTE.search(val) or state.get("remote_data"):
                    return "carries"
        if base == "sed" and WORD.search(text) and SED_EXEC.search(text):
            return "carries"
        if base == "sed" and stdin and (SED_LOOSE_E.search(" ".join(w["v"] for w in rest))
                                        or any(w["v"].startswith(("-f", "--file")) for w in rest)):
            return "carries"  # `... | sed e` runs each input line as a command: its script decides, not its words
        if base == "tee" and any(not w["v"].startswith("-") for w in rest):
            wrote = True
        if base == "sort" and any(w["v"].startswith(("-o", "--output")) for w in rest):
            wrote = True
        if base == "sed" and any(w["v"].startswith(("-i", "--in-place", "-w")) for w in rest):
            wrote = True
        if base == "git" and WORD.search(text):
            j = 0
            while j < len(rest) and rest[j]["v"].startswith("-"):
                j += 2 if rest[j]["v"] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
            if j >= len(rest) or rest[j]["v"] not in GIT_SAFE:
                return "carries"  # push to ssh://, submodule foreach, rebase -x, aliases: may reach a host
        if wrote and WORD.search(text):
            state["remote_data"] = True  # `echo 'ssh h ...' > x.sh`: a later command may run the file
        return result
    # any other command: it may run whatever its words, its stdin or earlier stored text hold
    if ANY_REMOTE.search(text) or state.get("remote_data"):
        return "carries"
    if stdin and not (piped and after_ssh and not explicit and not RUNNERS.fullmatch(base)):
        return "carries"
    if RUNNERS.fullmatch(base) and any(w["exp"] for w in rest):
        return "carries"  # `eval "$cmd"`, `bash -c "$s"`: the command it runs is only known at run time
    return result


def classify(text, depth=0):
    if not WORD.search(text):
        return "none"
    if depth > 6 or len(text) > MAX_LEN:
        return "carries"
    try:
        toks = lex(text.replace("\r", ""))
    except (Unparsed, RecursionError):
        return "carries"
    result, seg, piped, prev_ssh, state = "none", [], False, False, {}
    for t in toks + [{"v": ";", "op": True}]:
        if not (t["op"] and t["v"] in SEPS):
            seg.append(t)
            continue
        if t["v"] in ("(", ")", ";;"):
            return "carries"  # subshells, groups by parentheses, functions, case arms, (( ))
        if not seg:
            if piped and t.get("nl"):
                continue  # `a |<newline> b`: the pipe carries over the newline
            if t["v"] in ("|", "|&"):
                return "carries"
            piped = False
            continue
        result = worst(result, segment_class(seg, piped, prev_ssh, depth, state))
        words = [w for w in seg if not w["op"] and not w.get("fd")]
        first = next((w["v"] for w in words if not (w["v"] in KEYWORDS or ASSIGN.fullmatch(w["v"]))), "")
        prev_ssh = os.path.basename(first) == "ssh"
        if t["v"] in ("|", "|&") and not prev_ssh:
            # text naming a remote command flows down the pipe (into tee, sort -o, a file): a later command may run it
            seg_text = " ".join(w["v"] for w in words) + " " + " ".join(o.get("body", "") for o in seg if o["op"])
            if WORD.search(seg_text):
                state["remote_data"] = True
        piped, seg = t["v"] in ("|", "|&"), []
    return result


if __name__ == "__main__":
    print(classify(sys.argv[1] if len(sys.argv) > 1 else sys.stdin.read()))
