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
  - a data command (grep, cat, head, jq, ...). sed, git, sort, rg, ugrep, grep (it may be ugrep under another
    name) and less can run a program or write a file through their options or script, so when their own words
    name ssh, or ssh text was stored earlier in the command, they pass only in a plain form (a sed script, read
    left to right, of print, delete and s commands with plain flags; git commit, log, show, diff, status or add with
    allowlisted options; rg, ugrep, grep and sort without a program option), with no word that could become an
    option (see risky: an expansion whose value may come from this command, a brace, a glob after a file write; a
    git commit -m message may be a quoted expansion). git, rg, ugrep, grep and less never pass once the command has
    stored ssh text and some segment wrote a file, as the file may be their config. A sed fed by stdin always needs
    a plain script
  - an assignment, a `for NAME in WORDS` header, a keyword (if, then, do, done, ...), or any other command whose
    own words never mention ssh, scp, rsync or sftp, which reads no local stdin, and which comes after no
    assignment, for list or data command whose text names ssh (it might run that text from a variable or file)
A segment "wrote" (seg_writes) if it has an output redirect, runs any command outside READ_ONLY, or uses a
READ_ONLY one in a writing form. An inline ssh after such a segment is "carries": the file may be ssh's config (a
Host block with a ProxyCommand or a forward), under any spelling of its path. A $(...) with no ssh word is still
scanned for writes, and a command with a `for` loop is read twice, since the body runs again. An inline ssh after
an assignment from an expansion (`LC_ALL=$(cat f)`, export, printf -v, a for list, `${x:=...}`) is "carries" too,
as ssh may send the variable (SendEnv), when the variable may be exported (see exp_assign). A here-document
delimiter other than a plain or wholly quoted word (`<<\\EOF`, `<<E"O"F`), and a backslash at the end of a line
in an unquoted here-document, are parse errors: bash would end the body somewhere else.
Groups, subshells, functions, case, while and until, process substitution, `<&`, a variable, glob or brace as the
command word, a parse error and a command over MAX_LEN characters are all "carries". A $(...) or backtick is
classified on its own, and is "carries" when its segment has stdin. main-bash-cap-gate.sh asks before a "carries"
command while review is owed.
Known limit: it reads the text, so a name hidden by quoting (s''sh) or built at run time with no ssh, scp, rsync or
sftp word in the command is "none", as it never reaches the gate's own ssh match either.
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
SSH_VALUE_OK = set("plicmb")  # port, login, identity, cipher, MAC, bind address (not -E: it writes a log file)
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
# grep may be ugrep under another name (a wrapper or alias), which has --filter and --config
COMPLEX = {"sed", "git", "sort", "rg", "ugrep", "less", "grep", "egrep", "fgrep"}
# tools that read a config file another segment could have written: .git/config and hooks, RIPGREP_CONFIG_PATH,
# ugrep's config, LESSOPEN
CONFIG_READERS = {"git", "rg", "ugrep", "less", "grep", "egrep", "fgrep"}
# commands that write no file through their own arguments; any other command may (an output redirect always does).
# sort, uniq, sed, git and the grep family count only in the forms seg_writes checks. estate-warm, the author's
# connection warmer, only opens ssh control masters.
READ_ONLY = {"cat", "grep", "egrep", "fgrep", "rg", "ugrep", "echo", "printf", "head", "tail", "cut", "wc", "tr",
             "diff", "ls", "stat", "jq", "true", "false", "test", "[", "[[", "column", "nl", "tac", "cmp", "comm",
             "ssh-add", "basename", "dirname", "realpath", "readlink", "date", "sleep", "pwd", "cd", "sort", "uniq",
             "sed", "git", "ssh", "for", "estate-warm", "set", "export", "unset", ":", "hostname", "uptime", "uname",
             "id", "whoami", "ping", "dig", "ss", "df", "du", "ps", "free", "which", "type", "find"}
FIND_WRITES = re.compile(r"-(?:exec|execdir|ok|okdir|delete|fprint|fprint0|fprintf|fls)")
# variables bash sets from the command itself: $_ (the last word of the previous command), positional ones (set --)
SHELL_SET = re.compile(r"\$\{?(?:_|BASH_[A-Z]+|REPLY|FUNCNAME|OPTARG|MAPFILE|[@*0-9])")
# `${x:=v}`, `${x=v}` assign as they expand, and `$((x=1))` too
EXPANSION_ASSIGN = re.compile(r"\$\{!?([A-Za-z_][A-Za-z0-9_]*)?[^}]*=|\$\(\([^)]*(?:[^=!<>]=[^=]|\+\+|--)")


# expansions that only read a variable: $x, $1, ${x}, ${x:-w}, ${x#p}, ${x%p}, ${x/p/r}, ${x^}, ${x,}
PLAIN_EXP = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*|[0-9?#$!-]"
                       r"|\{[A-Za-z_][A-Za-z0-9_]*(?:(?::?[-=?+]|##?|%%?|//?|\^\^?|,,?)[^}$`]*)?\})")
SUBSCRIPT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\[[^\]]*[A-Za-z_$]")  # a[x]: bash evaluates x in a name
ARITH_TESTS = {"-eq", "-ne", "-lt", "-le", "-gt", "-ge"}  # `[[ x -eq 1 ]]` evaluates x
CODE = re.compile(r"\$\(|`")  # stored text that an arithmetic context would run
# the text of a `$((...))` the lexer kept as a substitution: `(` arithmetic `)`, no command syntax or substitution
ARITH = re.compile(r"\((?:[0-9A-Za-z_+*/%^~!=<>?:,.#\s-]|\$(?!\()|\([^()$`]*\))*\)")


def evaluates(w, state):
    """The word may make bash evaluate a variable's value as code: an expansion other than a plain read, arithmetic
    naming a variable, a subscript naming one (even quoted: test -v 'a[x]'), or after declare/typeset/local an
    assignment from a name (`declare -i y; y=x`)."""
    v = w["v"]
    if any(re.search(r"[A-Za-z_]", a) for a in w.get("arith", [])):
        return True
    if SUBSCRIPT.search(v) and not ASSIGN.fullmatch(v):  # `x='a[$(..)]'` only stores the text
        return True
    if state.get("declared") and ASSIGN.fullmatch(v) and re.search(r"[A-Za-z_]", v.partition("=")[2]):
        return True
    if not w["exp"]:
        return False
    for sub in w.get("subs", []):  # a $(...) is classified on its own
        v = v.replace("$(" + sub + ")", "").replace("`" + sub + "`", "")
    for a in w.get("arith", []):
        v = v.replace("$(" + a + ")", "")
    return "$" in PLAIN_EXP.sub("", v)


def exp_assign(name, state):
    """A variable set from an expansion. ssh sends only exported ones (SendEnv), so mark it only if it may be
    exported: set -a was seen, `export NAME` appears anywhere in the command (before or after), it is in the
    environment already, its name is upper case (the profile may have exported it), or it starts with LC_ or LANG
    (the usual SendEnv patterns, `LC_x` too). An empty name (`$((x=1))`, an odd form) counts."""
    state.setdefault("exp_names", set()).add(name)
    if state.get("allexport") or not name or name in os.environ or not re.search(r"[a-z]", name) \
            or name.startswith(("LC_", "LANG")) or name in state.get("exported", ()):
        state["exp_assigned"] = True


def export_names(words, state):
    """`export NAME`: a name assigned from an expansion earlier or later in the command is sent too."""
    for w in words:
        name = w["v"].partition("=")[0]
        state.setdefault("exported", set()).add(name)
        if name in state.get("exp_names", ()) or w["exp"]:
            state["exp_assigned"] = True
OUT_REDIRS = {">", ">>", ">|", ">&", "&>", "&>>", "<>"}
# long options of rg, ugrep, grep and sort that run a program or load options, matched by any abbreviation
RUN_OPTS = ("--pre", "--pre-glob", "--compress-program", "--filter", "--hostname-bin", "--pager", "--files0-from",
            "--config")
# git with ssh text in its words: only these subcommands, with no global options and only these options
GIT_PLAIN_SUBS = {"commit", "log", "show", "diff", "status", "add"}
GIT_PLAIN_OPT = re.compile(r"-(?:[qamvsnp]|am|[0-9]+|-(?:quiet|amend|no-edit|oneline|stat|name-only|name-status|all"
                           r"|graph|decorate|grep|author|since|until|(?:grep|author|since|until|format|pretty)=.*))",
                           re.S)
# a sed script fed by stdin: s commands with plain flags, addresses, and commands that only print or delete
SED_S = re.compile(r"s(?P<d>[^\\\n\sA-Za-z0-9])(?:\\.|(?!(?P=d))[^\\])*+(?P=d)(?:\\.|(?!(?P=d))[^\\])*+(?P=d)"
                   r"[gpIiMm0-9]*", re.S)  # possessive, and a backslash only as an escape: no backtracking
SED_ADDR = re.compile(r"[0-9]+(?:~[0-9]+)?|\$|/(?:\\.|[^/\\])*/[IM]*", re.S)
SED_ADDR2 = re.compile(r"[+~][0-9]+")
SED_SIMPLE = set("pdnNgGhHx=}")  # commands that only print, delete, move lines or close a block


def risky(w, state):
    """A word that could become an option at run time. Shell state does not persist between Bash tool calls, so a
    plain $VAR the command never set comes from the user's profile, and a glob can only match a file named like an
    option if the command wrote one. Otherwise: an unquoted expansion (it word-splits), a quoted one at the start of
    the word, a $(...), ${...} or $'...' (their value is in the command), and any brace (it expands its own text)."""
    touched = state.get("assigned") or state.get("remote_data") or state.get("wrote")
    if w["exp"] and SHELL_SET.search(w["v"]):
        return True  # `echo --pre=sh; rg ssh $_ f`: bash sets these from the command itself
    if w["exp"]:
        if not (w["subs"] or "${" in w["v"] or "$'" in w["v"] or touched):
            return False
        return bool(w.get("uq") or w.get("glob")) or w["v"][:1] in ("", "-", "$", "`")
    if not w.get("glob"):
        return False
    return "{" in w["v"] or bool(state.get("wrote"))


def sed_script_plain(s):
    """Read a sed script left to right, as sed does: every command must be one that cannot run or write anything."""
    if "[" in s:
        return False  # in a bracket expression the delimiter does not end the regex: `s/[/]//ge` is an e flag
    i, n = 0, len(s)

    def blanks(i):
        while i < n and s[i] in " \t":
            i += 1
        return i

    while True:
        while i < n and s[i] in " \t\n;":
            i += 1
        if i >= n:
            return True
        m = SED_ADDR.match(s, i)
        if m:
            i = blanks(m.end())
            if i < n and s[i] == ",":
                m = SED_ADDR.match(s, blanks(i + 1)) or SED_ADDR2.match(s, blanks(i + 1))
                if not m:
                    return False
                i = blanks(m.end())
            if i < n and s[i] == "!":
                i = blanks(i + 1)
        if i >= n:
            return False
        c = s[i]
        if c == "{":
            i += 1
            continue  # a block opens: the next command may follow at once
        if c in SED_SIMPLE:
            i += 1
        elif c in "qQl":
            i = blanks(i + 1)
            while i < n and s[i].isdigit():
                i += 1  # exit code or line length
        elif c == "s":
            m = SED_S.match(s, i)
            if not m:
                return False
            i = m.end()
        else:
            return False  # e, w, r, R, W, a, i, c, y, b, t, :, #, F, z, v and anything unknown
        i = blanks(i)
        if i < n and s[i] not in ";\n}":
            return False  # `s/a/b/ e`, `p w f`: text after a command that is not a separator


def tool_plain(base, rest, state):
    """A COMPLEX tool used only in ways that cannot run a program: then ssh text in its words is just text."""
    if base in CONFIG_READERS and state.get("remote_data") and state.get("wrote"):
        return False  # the file written may be their config: .git/config, a hook, RIPGREP_CONFIG_PATH, ugrep's
    if base == "sed":
        return sed_plain(rest, state)
    if base == "git":
        return git_plain(rest, state)
    if base == "less":
        return False
    for w in rest:  # rg, ugrep, sort: short flags and long options other than RUN_OPTS
        if risky(w, state):
            return False  # `x='--pre=ssh'; rg $x ...`
        name = w["v"].split("=", 1)[0]
        if name.startswith("---") or (name.startswith("--") and len(name) > 2 and any(o.startswith(name)
                                                                                        for o in RUN_OPTS)):
            return False  # ugrep reads a config file from ---FILE as from --config=FILE
    return True


def git_plain(rest, state):
    if not rest or rest[0]["v"] not in GIT_PLAIN_SUBS or risky(rest[0], state):
        return False
    for j, w in enumerate(rest[1:], 1):
        if risky(w, state) and not (rest[0]["v"] == "commit" and w["exp"] and not w.get("uq") and not w.get("glob")
                             and rest[j - 1]["v"] in ("-m", "-am", "--message")):
            return False  # a quoted expansion only as a commit message: `git commit -m "$(cat <<'EOF' ...)"`
    return all(GIT_PLAIN_OPT.fullmatch(w["v"]) for w in rest[1:] if w["v"].startswith("-"))


def sed_plain(rest, state):
    """Options -n -E -r -u -z -s and -e, and scripts whose every command only prints, deletes or substitutes."""
    if any(risky(w, state) for w in rest):
        return False  # `sed -n "$x"`: the script, or an option, is only known at run time
    scripts, j = [], 0
    while j < len(rest):
        v = rest[j]["v"]
        if v in ("-e", "--expression"):
            if j + 1 >= len(rest):
                return False
            scripts.append(rest[j + 1])
            j += 2
            continue
        if v.startswith("-"):
            if not re.fullmatch(r"-[nEruzsi]+|--(?:quiet|silent|regexp-extended|unbuffered|null-data|separate"
                                r"|in-place)", v):
                return False  # -f, -w, --file, --expression=...: read a script from a file, or hide the script
        elif not scripts:
            scripts.append(rest[j])  # the first operand is the script, the rest are input files
        j += 1
    # no expansion anywhere in a script: "s/a/$y/" becomes an e flag when y='x/e'
    return bool(scripts) and all(not w["exp"] and sed_script_plain(w["v"]) for w in scripts)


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
        if not in_dq:
            w["uq"] = True  # unquoted: its value is word-split, so one word can become several options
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
            if text[j + 2:j + 3] == "(" and ARITH.fullmatch(inner) \
                    and not re.search(r"[A-Za-z0-9_]\s+[A-Za-z_$]", inner):
                w.setdefault("arith", []).append(inner)  # `$((60*5))`: arithmetic, not a command to classify
            else:
                w["subs"].append(inner)  # a backtick `(cmd)` has the same text: only a `$((` is arithmetic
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
                if not op.get("quoted") and (len(line) - len(line.rstrip("\\"))) % 2:
                    # bash joins `E\` and `OF` in an unquoted body before it looks for the delimiter
                    raise Unparsed("backslash-newline in an unquoted here-document")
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
                m = re.match(r"(['\"]?)([A-Za-z0-9_.-]+)\1(?=[\s;&|<>()]|$)", text[i:])
                if not m:  # `<<\EOF`, `<<E"O"F`: bash's delimiter differs from the text, so where the body ends too
                    raise Unparsed("here-document delimiter this lexer does not read as bash does")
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
                    w["v"] += "`"  # marks where the output lands, for risky()
                    w["subs"].append(inner)
                else:
                    w["v"] += c
                    i += 1
        elif ch == "$":
            i = dollar(i, word())
        elif ch == "`":
            inner, i = subst(i + 1, "`")
            w = word()
            w["exp"] = w["uq"] = True  # unquoted: its output is word-split
            w["v"] += "`"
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


def ssh_class(rest, stdin):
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
    if k >= len(rest) or rest[k]["exp"] or rest[k].get("glob"):
        # no host, or a host from an expansion. Even `for h in a b; do ssh "$h"` asks: loops, conditionals, IFS and
        # prefix assignments make "h only ever holds a plain host" unprovable from the text (review 2026-12-04)
        return "carries"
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
    result, stdin, explicit, extra, args, k, targets, bodies = "none", piped, False, [], [], 0, [], []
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
            if not t.get("quoted") and ("$(" in body or "`" in body):
                if WORD.search(body):
                    return "carries"  # an unquoted here-document runs its substitutions
                state["wrote"] = True  # and one may write a file (ssh's config) for a later inline ssh
            if not t.get("quoted"):
                bodies.append({"v": body, "exp": True, "subs": []})  # its expansions are evaluated too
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
        args_or_target = tgt
        targets.append(tgt)
        for sub in args_or_target["subs"]:
            result = worst(result, classify(sub, depth + 1, state))
        k += 2
    # Once the command stored text that can hold code, bash may run it from any evaluating expansion: arithmetic
    # ($((x)), $[x], ${a[x]}, ${s:x}, [[ x -eq 1 ]], `y=x` after declare -i), indirection (${!x}), prompt
    # expansion (${x@P}), a subscript in a name (test -v a[x], printf -v a[x]). Rather than list them, any
    # expansion beyond the plain forms counts: `x='a[$(ssh h id)]'; echo ${!x}`
    lead, lead_remote = 0, False  # this command's own assignments store first: `x='a[$(ssh h id)]' y=${!x}`
    while lead < len(args) and ASSIGN.fullmatch(args[lead]["v"]):
        val = args[lead]["v"].partition("=")[2]
        if args[lead]["exp"] or CODE.search(val):
            state["stored_code"] = True
        lead_remote = lead_remote or bool(ANY_REMOTE.search(val))
        lead += 1
    # `command test -v "$x"` and `builtin printf -v ...` run the same builtin
    cmd = next((w["v"] for w in args[lead:] if w["v"] not in KEYWORDS | {"command", "builtin"}), "")
    names_var = (cmd in ("test", "[", "[[") and any(w["v"] in ("-v", "-R") for w in args)) \
        or (cmd == "printf" and any(w["v"].startswith("-v") for w in args)) or cmd == "unset"
    if state.get("stored_code") and (
            any(evaluates(w, state) for w in args + targets + bodies)
            or (names_var and any(w["exp"] for w in args[lead:]))  # `test -v "$x"`: the value is a name, a[...]
            or (args[:1] and args[0]["v"] == "[[" and any(w["v"] in ARITH_TESTS for w in args))):
        if state.get("remote_data") or lead_remote:
            return "carries"
        state["wrote"] = True  # the stored command may write a file, ssh's config say
    for w in args:
        for sub in w["subs"]:
            if stdin and WORD.search(sub):
                return "carries"  # a $(...) reads the same stdin as its command
            result = worst(result, classify(sub, depth + 1, state))
    if stdin and args and args[0]["v"] in KEYWORDS | {"for"}:
        return "carries"  # stdin on `done`, `fi`, or a pipe into `if`/`for`: it feeds the whole compound
    i, prefix_remote, prefix_exp = 0, False, False
    while i < len(args) and ((args[i]["v"] in KEYWORDS and not args[i]["exp"]) or ASSIGN.fullmatch(args[i]["v"])):
        val = args[i]["v"].partition("=")[2]
        for sub in args[i]["subs"]:  # `out=$(ssh h ...)` stores host output; the $(...) was classified above
            val = val.replace("$(" + sub + ")", "").replace("`" + sub + "`", "")
        if args[i]["v"] not in KEYWORDS:
            state["assigned"] = True  # a later $NAME may hold a value from this command (see risky)
            if args[i]["exp"] or CODE.search(val):
                state["stored_code"] = True  # an arithmetic context would run it: `x='a[$(touch c)]'`
            if args[i]["exp"]:
                exp_assign(args[i]["v"].partition("=")[0], state)  # `LC_ALL=$(cat f); ssh h ...`
        if args[i]["v"] not in KEYWORDS and ANY_REMOTE.search(val):
            state["remote_data"] = True  # `cmd='ssh h ...'`: a later command may run it
            prefix_remote = True  # `GIT_PAGER='ssh h ...' git log`: or this one, through its environment
        if args[i]["v"] not in KEYWORDS and args[i]["exp"]:
            prefix_exp = True  # `LC_X=$(cat f) ssh h ...`: ssh may send the value (SendEnv)
        i += 1  # an assignment's $(...) was classified above
    if i == len(args):
        return result
    v = args[i]["v"]
    if args[i]["exp"] or v in COMPOUND or (args[i].get("glob") and v not in ("[", "[[")):
        return "carries"  # a glob or brace command word hides its name: `/usr/bin/ss[h]`, `{ss,}h`
    if v == "for":
        state["assigned"] = state["loop"] = True  # classify() reads the body a second time
        if any(w["exp"] or CODE.search(w["v"]) for w in args[i + 1:]):
            state["stored_code"] = True
        if i + 1 < len(args) and any(w["exp"] for w in args[i + 2:]):
            exp_assign(args[i + 1]["v"], state)
        if any(WORD.search(w["v"]) for w in args[i + 1:]):
            state["remote_data"] = True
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
    if i >= len(args) or args[i]["exp"] or (args[i].get("glob") and args[i]["v"] not in ("[", "[[")):
        return "carries"
    base = os.path.basename(args[i]["v"])
    rest = args[i + 1:]
    text = " ".join(w["v"] for w in args[i:]) + "\n" + "\n".join(extra)
    if prefix_remote and base != "ssh":
        return "carries"
    if base == "ssh":
        if prefix_exp:
            return "carries"
        c = ssh_class(rest, stdin)
        if c == "inline" and (state.get("wrote") or state.get("exp_assigned")):
            # an earlier segment wrote a file, maybe ssh's config (its Host block applies here), or set a variable
            # from an expansion, which ssh may send (SendEnv LC_*)
            return "carries"
        return worst(result, c)
    if base in ("scp", "rsync", "sftp", "ssh-copy-id"):
        return "carries"
    if base in ("declare", "typeset", "local", "readonly"):
        state["declared"] = True  # `declare -i y`: a later `y=x` evaluates x (see evaluates)
    if base in ("export", "set") or (base == "printf" and any(w["v"].startswith("-v") for w in rest)):
        state["assigned"] = True  # `set -- --pre=sh`, `printf -v x ...`, `export x=...` set variables
        if any(w["exp"] or CODE.search(w["v"]) for w in rest):
            state["stored_code"] = True
        if base == "set" and any(w["v"] == "allexport" or re.fullmatch(r"-[A-Za-z]*a[A-Za-z]*", w["v"])
                                 for w in rest):
            state["allexport"] = True  # `set -a`: every later assignment is exported
        if base == "export":
            export_names(rest, state)
        if base == "printf" and any(w["exp"] for w in rest):
            k = next((n for n, w in enumerate(rest) if w["v"].startswith("-v")), 0)
            name = rest[k]["v"][2:] or (rest[k + 1]["v"] if k + 1 < len(rest) else "")
            exp_assign(name, state)
    if base in DATA or base in COMPLEX:
        # COMPLEX tools can run a program or write a file through their options or script (sed e and w, git -c
        # and aliases, rg --pre, sort --compress-program, ...). Rather than list those, any ssh text in their own
        # words, or stored earlier, asks; git keeps an exact allowlist for commit messages and log searches.
        if base in COMPLEX and (ANY_REMOTE.search(text) or state.get("remote_data")) \
                and not tool_plain(base, rest, state):
            return "carries"
        if base == "sed" and stdin and not sed_plain(rest, state):
            return "carries"  # `... | sed 's/^/ /ge'` would run each input line: only plain scripts read stdin
        if WORD.search(text):
            # `echo 'ssh h ..' > x`, `sed -Ei`, `sort -ro`, `sed w`, `--output=`, `uniq - f`: too many ways for a data
            # command to store the text in a file, so any later command that may run one asks
            state["remote_data"] = True
        return result
    # any other command: it may run whatever its words, its stdin or earlier stored text hold
    if ANY_REMOTE.search(text) or state.get("remote_data"):
        return "carries"
    if stdin and not (piped and after_ssh and not explicit and not RUNNERS.fullmatch(base)):
        return "carries"
    if RUNNERS.fullmatch(base) and any(w["exp"] for w in rest):
        return "carries"  # `eval "$cmd"`, `bash -c "$s"`: the command it runs is only known at run time
    return result


def seg_writes(seg, words, state):
    """The segment may write a file: an output redirect to anything but /dev/null or an fd, or any command outside
    READ_ONLY, or a READ_ONLY one in a writing form (sort -o, uniq IN OUT, sed -i or a w command, git outside its
    plain form, ugrep --save-config). words: its words from the command word on; `command` and `timeout` are judged
    by the command they run."""
    for k, t in enumerate(seg):
        if t["op"] and t["v"] in OUT_REDIRS:
            tgt = seg[k + 1]["v"] if k + 1 < len(seg) and not seg[k + 1]["op"] else ""
            if tgt != "/dev/null" and not (t["v"] == ">&" and re.fullmatch(r"[0-9]+|-", tgt)):
                return True
    names, i = [w["v"] for w in words], 0
    if names[:1] == ["command"]:
        i = 1
    elif names[:1] == ["timeout"]:
        i = 1
        while i < len(names) and names[i].startswith("-"):
            i += 2 if names[i] in ("-s", "-k", "--signal", "--kill-after") else 1
        i += 1  # the duration
    if i >= len(names):
        return False
    base, rest, opts = os.path.basename(names[i]), words[i + 1:], names[i + 1:]
    if names[:1] == ["command"] and base in ("-v", "-V"):
        return False  # only looks the name up
    if base not in READ_ONLY:
        return True
    if base == "find":
        return any(FIND_WRITES.match(n) for n in opts)
    short = [n for n in opts if n.startswith("-") and not n.startswith("--")]
    if base == "sort":
        return any(n.startswith("--o") for n in opts) or any("o" in n for n in short)
    if base == "uniq":
        return len([n for n in opts if not n.startswith("-")]) > 1  # an option value counts too: errs to "writes"
    if base == "sed":
        return any(n.startswith("--i") for n in opts) or any("i" in n for n in short) or not sed_plain(rest, state)
    if base == "git":
        return not git_plain(rest, state)
    if base in ("grep", "egrep", "fgrep", "rg", "ugrep"):
        return any(n.startswith("--sa") for n in opts)  # ugrep --save-config
    return False


def scan_writes(text, depth, state):
    """For a $(...) with no ssh word: classify skips it, but a file it writes (ssh's config, say) still counts."""
    try:
        toks = lex(text.replace("\r", ""))
    except (Unparsed, RecursionError):
        state["wrote"] = True
        return
    seg = []
    for t in toks + [{"v": ";", "op": True}]:
        if not (t["op"] and t["v"] in SEPS):
            seg.append(t)
            continue
        words = [w for w in seg if not w["op"] and not w.get("fd")]
        j = next((n for n, w in enumerate(words) if not (w["v"] in KEYWORDS or ASSIGN.fullmatch(w["v"]))), len(words))
        if seg and seg_writes(seg, words[j:], state):
            state["wrote"] = True
        for w in seg:
            for sub in w.get("subs", []):
                classify(sub, depth + 1, state)
        seg = []


def classify(text, depth=0, state=None):
    """state is shared with the enclosing command when text is a $(...): ssh text stored outside it reaches the
    commands inside, and text stored inside reaches the commands after it. A command with a `for` loop is read
    twice, as the loop runs its body again: a write late in the body precedes the next pass's earlier commands."""
    state = {} if state is None else state
    if depth > 6 or len(text) > MAX_LEN:
        return "carries"
    if not WORD.search(text) and not state.get("remote_data"):
        if depth:
            scan_writes(text, depth, state)
        return "none"
    try:
        toks = lex(text.replace("\r", ""))
    except (Unparsed, RecursionError):
        return "carries"
    result = segments(toks, depth, state)
    if state.get("loop") and result != "carries":
        result = worst(result, segments(toks, depth, state))
    return result


def segments(toks, depth, state):
    result, seg, piped, prev_ssh = "none", [], False, False
    for t in toks + [{"v": ";", "op": True}]:
        # `${x:=v}`, `${x=v}`, `$((x=1))` assign as they expand: in an unquoted or double-quoted word, or the body
        # of an unquoted here-document (not in single-quoted remote text)
        src = t.get("body", "") if t["op"] and not t.get("quoted") else (t["v"] if not t["op"] and t["exp"] else "")
        for m in EXPANSION_ASSIGN.finditer(src):
            state["assigned"] = state["stored_code"] = True  # `echo ${x:=--pre=sh}; rg ssh $x f`
            exp_assign(m.group(1) or "", state)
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
        j = next((n for n, w in enumerate(words) if not (w["v"] in KEYWORDS or ASSIGN.fullmatch(w["v"]))), len(words))
        if seg_writes(seg, words[j:], state):
            state["wrote"] = True  # set after the segment: its own check sees only earlier writes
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
