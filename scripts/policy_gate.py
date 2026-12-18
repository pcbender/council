#!/usr/bin/env python3
"""Claude Code PreToolUse hook: the chairman's delegation-of-authority policy.

Tier 0/1 actions (local, disposable work; pushing its own feature branch; draft PRs)
are allowed silently. Tier 2 actions return "ask", so Claude Code prompts the person
(on their phone over Remote Control) and only they can approve. "Never" actions are
denied outright. The policy itself is in SKILL.md.

It also keeps the council commit gate (formerly commit_gate.py): in a repo with a
`.council/enforce-commit-gate` file, `git commit` needs a passing council review of the
exact staged diff. `COUNCIL_SKIP=1` no longer bypasses silently; it asks the person.

Wire it to Bash, PowerShell, Edit, Write, MultiEdit, NotebookEdit and Read (see README).
Output: nothing (allow), or a JSON permission decision on stdout.

This is a guardrail against mistakes, not a sandbox: it classifies commands with simple
parsing, so an agent determined to evade it could (e.g. by writing a script and running
it). The member sandboxes and council.py's after-run checks do not depend on it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

MERGE_ASK_LINES = 400
PROTECTED_BRANCHES = {"main", "master"}
OWN_BRANCH_PREFIXES = ("council/", "claude/", "codex/", "agy/", "gemini/", "pi/")

NEVER_FLAGS = ("danger-full-access", "--dangerously-bypass-approvals-and-sandbox",
               "--dangerously-skip-permissions", "--yolo", "bypasspermissions")
AGENT_CLIS = {"codex", "agy", "claude", "gemini", "ollama", "pi"}
CONFIG_NAMES = {"settings.json", "settings.local.json", "hooks.json", "council.config.json",
                "claude.md", "agents.md", "gemini.md", ".gitignore", "package-lock.json",
                "yarn.lock", "pnpm-lock.yaml", "uv.lock", "poetry.lock", "cargo.lock"}
CONFIG_DIRS = {".claude", ".github", ".canto", ".agents", ".agent", ".codex", ".gemini", ".pi"}
SHELLS = {"bash", "sh", "zsh", "pwsh", "powershell", "cmd"}
PREFIX_WORDS = {"env", "command", "sudo", "exec", "time", "nohup", "&", ".", "call", "builtin"}
WRITE_VERBS = {"set-content", "sc", "out-file", "add-content", "ac", "tee", "tee-object", "cp",
               "copy", "copy-item", "cpi", "mv", "move", "move-item", "mi", "new-item", "ni",
               "truncate", "touch", "install", "ln", "new-itemproperty"}
DELETE_VERBS = {"rm", "rmdir", "del", "erase", "rd", "remove-item", "ri"}
GIT_BUILTINS = set("""add am annotate apply archive bisect blame branch bundle cat-file check-attr
check-ignore checkout cherry cherry-pick citool clean clone commit config count-objects describe
diff difftool fetch filter-branch format-patch fsck gc grep gui hash-object help init log ls-files
ls-remote ls-tree merge merge-base mergetool mv name-rev notes pull push range-diff rebase reflog
remote repack replace request-pull reset restore rev-list rev-parse revert rm shortlog show
show-branch show-ref sparse-checkout stash status submodule switch symbolic-ref tag update-index
update-ref verify-commit version whatchanged worktree write-tree maintenance var""".split())
GIT_VALUE_OPTS = {
    "commit": {"-m", "-F", "-C", "-c", "--author", "--date", "-t", "--template", "--cleanup",
               "--trailer", "--fixup", "--squash", "--message", "--file", "--reuse-message",
               "--reedit-message"},
    "merge": {"-m", "-F", "-X", "-s", "--strategy", "--strategy-option", "--message", "--file"},
    "checkout": {"-b", "-B", "--orphan"},
    "switch": {"-c", "-C", "--orphan"},
    "rebase": {"--onto", "-X", "-s", "--strategy", "--strategy-option", "-x", "--exec"},
    "tag": {"-m", "-F", "--message", "--file", "-u"},
    "restore": {"-s", "--source"},
    "worktree": {"-b", "-B", "--reason"},
}
GH_READ_ACTIONS = {"view", "list", "status", "diff", "checks", "download", "watch", "browse"}

GIT_SAFE_UNKNOWN_CWD = set("""status log diff difftool show rev-parse rev-list ls-files ls-tree
ls-remote cat-file describe shortlog blame annotate grep name-rev show-ref show-branch
verify-commit whatchanged version help var check-ignore check-attr count-objects range-diff
merge-base fetch init clone""".split())
GIT_REPO_ENV = set("""GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE GIT_OBJECT_DIRECTORY
GIT_NAMESPACE GIT_ALTERNATE_OBJECT_DIRECTORIES""".split())
UNKNOWN_REPO = ("deny", "Council gate: cannot locate repository state "
                        "(use a literal git -C <path> or re-run /council review).")


def decision(kind: str, reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": kind,
                                   "permissionDecisionReason": reason}}


def git(cwd: Path, *args) -> tuple[int, str]:
    try:
        done = subprocess.run(["git", "-C", str(cwd), *args], text=True, encoding="utf-8",
                              errors="replace", capture_output=True, check=False, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return done.returncode, done.stdout.strip()


# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------
def norm_path(raw: str, cwd: Path) -> Path:
    """Absolute, normalised path. Strips quotes and NTFS alternate-data-stream suffixes."""
    p = raw.strip().strip("'\"").replace("\\", "/")
    p = re.sub(r"(?<=.)(?<!^[A-Za-z]):[^/]*$", "", p)  # foo.json::$DATA -> foo.json
    p = os.path.expanduser(p)
    path = Path(p)
    if not path.is_absolute():
        path = cwd / path
    return Path(os.path.normpath(str(path)))


def git_bash_cd_path(raw: str) -> str:
    """Translate a literal drive mount without collapsing Bash's directory traversal."""
    drive = re.match(r"^/([A-Za-z])(?:/+|\Z)", raw)
    if drive and not any(char in raw for char in ":$`*?["):
        return f"{drive[1]}:/{raw[drive.end():]}"
    return raw


def _component(part: str) -> str:
    # Windows ignores case and drops trailing dots and spaces: "SESSION.JSON. " names session.json.
    return part.lower().rstrip(". ") or part.lower()


def parts_lower(path: Path) -> list[str]:
    return [_component(x) for x in path.parts]


def is_forgery(path: Path) -> bool:
    try:
        resolved = path.resolve()  # a junction or link can hide the folders below
    except (OSError, RuntimeError, ValueError):
        resolved = path
    return _forged(path) or (resolved != path and _forged(resolved))


def _forged(path: Path) -> bool:
    name, parts = _component(path.name), parts_lower(path)
    in_session = any(a == ".council" and b == "sessions" for a, b in zip(parts, parts[1:]))
    return name.endswith(".verdict.json") or (
        (name in ("gate.json", "approved.json", "chair.json", "chair.lock") or name.endswith(".oplock"))
        and ".council" in parts) or (
        # A session's record, its locks and the results of its work: only Council writes them.
        in_session and (name == "session.json" or name.endswith((".lock", ".result.json"))))


def is_secret(path: Path) -> bool:
    lowered = parts_lower(path)
    name = path.name.lower()
    return ((name == "auth.json" and (".codex" in lowered or ".openrouter" in lowered))
            or (name in ("auth.json", "mcp-auth.json") and ".pi" in lowered)
            or name in ("oauth_creds.json", ".credentials.json"))


def is_config(path: Path) -> bool:
    lowered = parts_lower(path)
    name = path.name.lower()
    state = Path.home().resolve() / ".council"
    try:
        managed = tuple(part.lower() for part in path.resolve().relative_to(state).parts[:1])
    except (OSError, ValueError, RuntimeError):
        managed = None
    return (name in CONFIG_NAMES or name.startswith(".env") or any(d in lowered for d in CONFIG_DIRS)
            or (".git" in lowered and "hooks" in lowered)
            or managed in {(), ("app",), ("app.previous",), ("install.json",), ("pi-policy",)}
            or (name == "config" and lowered[-2:-1] == [".git"]))


def repo_top(cwd: Path) -> Path:
    code, top = git(cwd, "rev-parse", "--show-toplevel")
    return Path(top) if code == 0 and top else cwd


def main_repo(cwd: Path) -> Path:
    """The main checkout, also when cwd is inside a linked worktree."""
    code, common = git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common).parent if code == 0 and common else repo_top(cwd)


def under_council(path: Path, cwd: Path) -> bool:
    # Compare real paths: Git names the main checkout by its long name while a hook's cwd may use
    # a Windows 8.3 short name (C:/Users/RUNNER~1/...). realpath expands both (a missing tail
    # stays as spelled) and resolves links, so a link out of .council/ does not count as inside.
    council = os.path.normcase(os.path.realpath(main_repo(cwd) / ".council"))
    target = os.path.normcase(os.path.realpath(path))
    return target == council or target.startswith(council + os.sep)


# ---------------------------------------------------------------------------
# command splitting
# ---------------------------------------------------------------------------
SEPARATORS = ("&&", "||", ";", "|", "&", "\n", "(", ")", "{", "}")
STRAIGHT_SEPARATORS = {"", "&&", ";", "\n"}
NAME = r"[A-Za-z_][A-Za-z0-9_]*"
BACKTICK = "\x60"


@dataclass
class Segment:
    text: str
    separator: str
    uncertain: bool
    substitutions: list[str]
    malformed: bool = False
    heredoc_bodies: list[str] = field(default_factory=list)


@dataclass
class ShellWord:
    raw: str
    value: str


def shell_escape(text: str, i: int, quote: str, dialect: str) -> bool:
    if i + 1 >= len(text) or quote == "'":
        return False
    if quote == "$'":
        return text[i] == "\\"
    if dialect == "posix":
        return text[i] == "\\" and (not quote or text[i + 1] in '"\\$\x60\n')
    if dialect == "powershell":
        return text[i] == BACKTICK
    return not quote and text[i] == "^"


def quote_width(text: str, i: int, quote: str, dialect: str) -> int:
    """Return the width of a quote delimiter, POSIX $'...', or doubled PowerShell quote."""
    if not quote and dialect == "posix" and text.startswith("$'", i):
        return 2
    if quote == "$'":
        return 1 if text[i] == "'" else 0
    char = text[i]
    if char not in ("\"" if dialect == "cmd" else "'\"") or (quote and char != quote):
        return 0
    return 2 if dialect == "powershell" and quote and text[i:i + 2] == char * 2 else 1


def toggle_quote(text: str, i: int, width: int, quote: str) -> str:
    if width == 2 and not quote and text.startswith("$'", i):
        return "$'"
    if width == 1:
        return "" if quote else text[i]
    return quote


def expansion_at(text: str, i: int, quote: str, dialect: str) -> str:
    if quote in ("'", "$'") or dialect == "cmd":
        return ""
    if text.startswith(("\x24(", "\x24{"), i):
        return text[i:i + 2]
    return BACKTICK if dialect == "posix" and text[i] == BACKTICK else ""


def heredoc_at(text: str, start: int) -> tuple[int, str, bool, bool] | None:
    if not text.startswith("<<", start) or text.startswith("<<<", start):
        return None
    if start and text[start - 1] == "<":
        return None
    strip_tabs = text.startswith("<<-", start)
    i = start + (3 if strip_tabs else 2)
    while i < len(text) and text[i] in " \t":
        i += 1
    if i == len(text) or text[i] == "#":
        return None
    begin, quote, quoted = i, "", False
    while i < len(text):
        char = text[i]
        if not quote and char in " \t\r\n;&|<>()":
            break
        if shell_escape(text, i, quote, "posix"):
            quoted |= text[i + 1] != "\n"
            i += 2
            continue
        if quote_width(text, i, quote, "posix"):
            quote = "" if quote else char
            quoted = True
        i += 1
    if quote or i == begin:
        return None
    words = lex_words(text[begin:i].replace("\\\n", ""), "posix")
    return (i, words[0].value, strip_tabs, quoted) if words else None


def consume_heredoc(text: str, start: int, delimiter: str, strip_tabs: bool
                    ) -> tuple[int, str, bool]:
    i = start
    while i < len(text):
        newline = text.find("\n", i)
        end = len(text) if newline < 0 else newline
        line = text[i:end].removesuffix("\r")
        if (line.lstrip("\t") if strip_tabs else line) == delimiter:
            body = text[start:i]
            if strip_tabs:
                body = re.sub(r"^\t+", "", body, flags=re.MULTILINE)
            return min(end + 1, len(text)), body, True
        i = end + 1
    return len(text), text[start:], False


def heredoc_substitutions(body: str) -> tuple[list[str], bool, bool]:
    commands, complete, mutates = [], True, False
    i = 0
    while i < len(body):
        if body[i] == "\\" and i + 1 < len(body) and body[i + 1] in "\\$`\n":
            i += 2
            continue
        opener = expansion_at(body, i, "", "posix")
        if opener:
            end, inner, closed = scan_expansion(body, i, opener, "posix", 0)
            raw = body[i:end]
            simple = re.fullmatch(r"\$\{" + NAME + r"\}", raw) is not None
            mutates |= raw.startswith("$((") or (opener == "${" and not simple)
            commands.extend(inner)
            complete &= closed
            i = end
        else:
            i += 1
    return commands, complete, mutates


def powershell_herestring(text: str, start: int) -> tuple[int, list[str], bool] | None:
    if not text.startswith(("@'", '@"'), start):
        return None
    if start and text[start - 1] not in " \t=,(;":
        return None
    quote = text[start + 1]
    line_end = start + 2
    if text.startswith("\r\n", line_end):
        body_start = line_end + 2
    elif text.startswith("\n", line_end):
        body_start = line_end + 1
    else:
        return None
    closer = quote + "@"
    i = body_start
    while i < len(text):
        newline = text.find("\n", i)
        end = len(text) if newline < 0 else newline
        line = text[i:end].removesuffix("\r")
        if line == closer:
            body = text[body_start:i]
            inner, complete = [], True
            if quote == '"':
                k = 0
                while k < len(body):
                    if body[k] == BACKTICK and k + 1 < len(body):
                        k += 2
                        continue
                    if body.startswith("$(", k):
                        k, nested, closed = scan_expansion(body, k, "$(", "powershell", 0)
                        inner.extend(nested)
                        complete &= closed
                        continue
                    k += 1
            return i + 2, inner, complete
        i = len(text) if newline < 0 else newline + 1
    return len(text), [], False


def scan_expansion(text: str, start: int, opener: str, dialect: str, depth: int
                   ) -> tuple[int, list[str], bool] | None:
    """Keep expansions opaque in the outer word while finding executable substitutions."""
    ender = {"$(": ")", "((": ")", "(": ")", "\x24{": "}", BACKTICK: BACKTICK}[opener]
    start_body = start + len(opener)
    arithmetic = dialect == "posix" and (opener == "((" or text.startswith("$((", start))
    shell_body = opener != "${" and not arithmetic
    quote, parens = "", 0
    inner, heredocs = [], []
    complete = True
    i = start_body
    while i < len(text):
        char = text[i]
        if shell_escape(text, i, quote, dialect):
            i += 2
            continue
        if dialect == "powershell" and not quote and shell_body and text.startswith("<#", i):
            end = text.find("#>", i + 2)
            if end < 0:
                return len(text), inner if not shell_body else [text[start_body:]], False
            i = end + 2
            continue
        if (not quote and ender == ")" and char == "#"
                and (i == start_body or text[i - 1] in " \t\r\n;&|()")):
            newline = text.find("\n", i)
            i = len(text) if newline < 0 else newline
            continue
        if char == ender and (not quote or opener == BACKTICK) and not parens:
            if opener == "((":
                if not text.startswith("))", i):
                    return None
                return i + 2, inner, complete and not quote
            if shell_body:
                inner = [text[start_body:i]]
            return i + 1, inner, complete and not quote and not heredocs
        if dialect == "posix" and not quote and shell_body:
            if char == "<" and (heredoc := heredoc_at(text, i)):
                i, *spec = heredoc
                heredocs.append(spec)
                continue
            if char == "\n" and heredocs:
                i += 1
                for delimiter, strip_tabs, _ in heredocs:
                    i, _, found = consume_heredoc(text, i, delimiter, strip_tabs)
                    complete &= found
                heredocs.clear()
                continue
        if dialect == "powershell" and not quote and shell_body and (hs := powershell_herestring(text, i)):
            i, nested_commands, closed = hs
            inner.extend(nested_commands)
            complete &= closed
            continue
        width = quote_width(text, i, quote, dialect)
        if width:
            quote = toggle_quote(text, i, width, quote)
            i += width
            continue
        # Parameter expansion has operator-specific quote rules. Inspect its
        # substitutions conservatively, even when the operator word is quoted.
        nested = expansion_at(text, i, "" if opener == "\x24{" else quote, dialect)
        if nested:
            if depth >= 32:
                break
            i, nested_commands, closed = scan_expansion(text, i, nested, dialect, depth + 1)
            inner.extend(nested_commands)
            complete &= closed
            continue
        if not quote and ender == ")":
            if char == "(":
                parens += 1
            if char == ")" and parens:
                parens -= 1
        i += 1
    if opener == "((":
        return None
    return i, inner if not shell_body else [text[start_body:i]], False


def split_segments(command: str, dialect: str) -> list[Segment]:
    out, buf, substitutions, heredoc_bodies = [], [], [], []
    heredocs = []
    quote, uncertain, i = "", False, 0
    malformed = False
    while i < len(command):
        char = command[i]
        if shell_escape(command, i, quote, dialect):
            escaped = command[i + 1]
            if escaped != "\n":
                buf.append(command[i:i + 2])
            i += 2
            continue
        width = quote_width(command, i, quote, dialect)
        if width:
            quote = toggle_quote(command, i, width, quote)
            buf.append(command[i:i + width])
            i += width
            continue
        if not quote and dialect == "powershell" and command.startswith("<#", i):
            end = command.find("#>", i + 2)
            if end < 0:
                malformed = True
                uncertain = True
                break
            buf.append(" ")
            i = end + 2
            continue
        if not quote and dialect == "powershell" and (hs := powershell_herestring(command, i)):
            end, inner, closed = hs
            buf.append('"$()"')
            substitutions.extend(inner)
            uncertain |= not closed or bool(inner)
            malformed |= not closed
            i = end
            continue
        if (not quote and dialect == "posix" and command.startswith("((", i)
                and (not buf or buf[-1].isspace())):
            arith = scan_expansion(command, i, "((", "posix", 0)
            if arith is not None:
                end, inner, closed = arith
                buf.append("(( ))")
                substitutions.extend(inner)
                uncertain = True
                malformed |= not closed
                i = end
                continue
        opener = expansion_at(command, i, quote, dialect)
        if not quote and char == "(" and dialect == "powershell" and any(
                not piece.isspace() for piece in buf):
            opener = "("
        if opener:
            end, inner, closed = scan_expansion(command, i, opener, dialect, 0)
            raw = command[i:end]
            simple = re.fullmatch(r"\$\{" + NAME + r"\}", raw)
            env_ref = dialect == "powershell" and re.fullmatch(
                r"\$\{env:" + NAME + r"\}", raw, re.I)
            buf.append(raw if simple or env_ref else "$()")
            # POSIX arithmetic can assign variables in the parent shell.
            arithmetic = dialect == "posix" and raw.startswith("$((")
            uncertain |= not closed or arithmetic or (opener == "${" and not (simple or env_ref))
            malformed |= not closed
            substitutions.extend(inner)
            i = end
            continue
        if not quote:
            if char == "#" and dialect != "cmd" and (not buf or buf[-1].isspace()):
                end = command.find("\n", i)
                i = len(command) if end < 0 else end
                if end < 0:
                    break
                char = "\n"
            if dialect == "posix" and char == "<" and (heredoc := heredoc_at(command, i)):
                end, delimiter, strip_tabs, quoted = heredoc
                heredocs.append((delimiter, strip_tabs, quoted, substitutions, heredoc_bodies))
                buf.append(" ")
                i = end
                continue
            sep = next((s for s in SEPARATORS if command.startswith(s, i)), "")
            if sep == "&" and (
                    (i and command[i - 1] in "<>")
                    or (dialect == "posix" and command.startswith("&>", i))
                    or (dialect == "powershell" and not any(not p.isspace() for p in buf))):
                sep = ""  # keep 2>&1, &>file, and PowerShell '& cmd' call prefix whole
            if sep in ("{", "}") and dialect == "posix":
                boundaries = " \t\r\n;&|()"
                if (i and command[i - 1] not in boundaries
                        or i + 1 < len(command) and command[i + 1] not in boundaries):
                    sep = ""  # Bash recognizes braces as reserved words only on their own.
            if sep:
                out.append(Segment("".join(buf), sep, uncertain, substitutions, malformed, heredoc_bodies))
                buf, substitutions, heredoc_bodies, uncertain, malformed = [], [], [], False, False
                i += len(sep)
                if sep == "\n" and heredocs:
                    for delimiter, strip_tabs, quoted, commands, bodies in heredocs:
                        i, body, found = consume_heredoc(command, i, delimiter, strip_tabs)
                        bodies.append(body)
                        malformed |= not found
                        uncertain |= not found
                        if not quoted:
                            inner, closed, mutates = heredoc_substitutions(body)
                            commands.extend(inner)
                            malformed |= not closed
                            uncertain |= not closed or mutates
                    if malformed:
                        out[-1].malformed = True
                    heredocs.clear()
                continue
        buf.append(char)
        i += 1
    malformed |= bool(heredocs) or bool(quote)
    out.append(Segment("".join(buf), "", uncertain or malformed,
                       substitutions, malformed, heredoc_bodies))
    return out


def lex_words(text: str, dialect: str) -> list[ShellWord]:
    words, buf = [], []
    start, quote, i = 0, "", 0
    while i < len(text):
        char = text[i]
        if not quote and char.isspace():
            if i > start:
                words.append(ShellWord(text[start:i], "".join(buf)))
            buf, start = [], i + 1
        elif shell_escape(text, i, quote, dialect):
            i += 1
            if text[i] != "\n":
                buf.append(text[i])
        else:
            width = quote_width(text, i, quote, dialect)
            if width == 2 and quote:
                buf.append(char)
                i += 1
            elif width:
                quote = toggle_quote(text, i, width, quote)
                i += width - 1
            else:
                buf.append(char)
        i += 1
    if i > start:
        words.append(ShellWord(text[start:i], "".join(buf)))
    return words


def strip_prefixes(words: list[str]) -> list[str]:
    while words and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*\+?=", words[0])
                     or re.match(r"^\$env:[A-Za-z_][A-Za-z0-9_]*\+?=", words[0], re.I)
                     or words[0].lower() in PREFIX_WORDS):
        words = words[1:]
    return words


def base_name(word: str) -> str:
    name = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return re.sub(r"\.(exe|cmd|bat|ps1)$", "", name)


# ---------------------------------------------------------------------------
# git rules
# ---------------------------------------------------------------------------
POSIX_RESERVED = set("""HOME PWD OLDPWD IFS UID EUID PPID RANDOM SECONDS LINENO SHLVL
CDPATH PATH OPTIND OPTARG SHELLOPTS EPOCHSECONDS EPOCHREALTIME FUNCNAME GROUPS DIRSTACK PIPESTATUS
HISTCMD COMP_WORDBREAKS TMOUT POSIXLY_CORRECT""".split())
POWERSHELL_RESERVED = set("""null home pwd pid args input true false psscriptroot pscommandpath
psitem host error shellid psedition psversiontable lastexitcode matches profile executioncontext
ofs outputencoding erroractionpreference pshome iswindows islinux ismacos""".split())
POSIX_ASSIGN = re.compile(r"(" + NAME + r")=")


def literal_assignments(words: list[ShellWord], dialect: str) -> dict[str, str]:
    if not words:
        return {}
    if dialect == "powershell":
        statement = " ".join(w.raw for w in words)
        match = re.fullmatch(r"\$(" + NAME + r""")\s*=\s*("(?:[^"]|"")*"|'(?:[^']|'')*')""",
                             statement)
        if match:
            name = match[1].lower()
            value = lex_words(match[2], dialect)[0].value
            if (name not in POWERSHELL_RESERVED and name.upper() not in POSIX_RESERVED
                    and not name.startswith(("git_", "council_", "bash"))
                    and BACKTICK not in match[2] and literal_value(value)):
                return {name: value}
        return {}
    if dialect != "posix":
        return {}

    bindings = {}
    assignments = words[1:] if words[0].raw == "export" else words
    for word in assignments:
        match = POSIX_ASSIGN.match(word.raw)
        if not match:
            return {}
        name = match[1]
        value = word.value[match.end():]
        if (name in POSIX_RESERVED or name.startswith(("BASH", "GIT_", "COUNCIL_"))
                or not literal_value(value) or "\\" in word.raw
                or has_unquoted(word.raw[match.end():], "<>", dialect)):
            return {}
        bindings[name] = value
    return bindings


def literal_value(value: str) -> bool:
    # A POSIX assignment expands "~" only at the start of its value or after ":"; elsewhere it is
    # literal, as in Windows short names such as C:/Users/RUNNER~1. PowerShell never expands it here.
    return (bool(value) and not any(char in value for char in "$\x60%\r\n\0")
            and not value.startswith("~") and ":~" not in value)


def has_unquoted(raw: str, chars: str, dialect: str) -> bool:
    quote = ""
    i = 0
    while i < len(raw):
        if shell_escape(raw, i, quote, dialect):
            i += 2
            continue
        width = quote_width(raw, i, quote, dialect)
        if width:
            quote = toggle_quote(raw, i, width, quote)
        elif not quote and raw[i] in chars:
            return True
        i += width or 1
    return False


def checkout_operand(word: ShellWord, bindings: dict[str, str], dialect: str, *,
                     home_known: bool = True) -> str | None:
    raw = word.raw
    if has_unquoted(raw, "<>", dialect) or (dialect == "powershell" and raw.startswith("@")):
        return None
    quoted = raw.startswith('"') and raw.endswith('"')
    spelling = raw[1:-1] if quoted else raw
    path_separator = r"[/\\]" if dialect == "powershell" else "/"
    match = re.fullmatch(r"\$(?:(" + NAME + r")|\{(" + NAME + r")\})"
                         r"(" + path_separator + r".*)?", spelling)
    if match:
        name = match[1] or match[2]
        value = bindings.get(name.lower() if dialect == "powershell" else name)
        if value is not None:
            if dialect == "posix" and not quoted and any(c.isspace() or c in "*?[" for c in value):
                return None
            suffix = match[3] or ""
            if any(c in suffix for c in '$\x60%"\'\r\n') or (not quoted and any(c in suffix for c in "*?[{")):
                return None
            if dialect == "posix" and "\\" in suffix:
                return None
            return value + suffix

    tilde = dialect == "posix" and home_known and (raw == "~" or raw.startswith("~/"))
    # Keep shell syntax out of path normalization, even when a later component is "..".
    quote = ""
    i = 1 if tilde else 0
    while i < len(raw):
        char = raw[i]
        if shell_escape(raw, i, quote, dialect):
            if dialect == "powershell" or raw[i + 1] in "$\x60%":
                return None
            i += 2
            continue
        width = quote_width(raw, i, quote, dialect)
        if width == 1:
            quote = "" if quote else char
        elif quote != "'" and (char in "$\x60" or (char == "%" and "%" in raw[i + 1:])):
            return None
        elif not quote and dialect == "posix" and (char in "*?[{}" or (char == "~" and i == 0)):
            return None  # "~" expands only at the start of a word (~/ is handled above)
        i += width or 1
    if tilde:
        return str(Path.home()) + word.value[1:]
    return word.value


def change_checkout(cwd: Path, cwd_known: bool, target: str | None, *,
                    git_bash: bool, translate_mount: bool, cd: bool = False) -> tuple[Path, bool]:
    if target is None or "\0" in target or (cd and (not target or target.startswith("-"))):
        return cwd, False
    if not target:
        return cwd, cwd_known  # Git ignores an empty -C.
    if git_bash and target.startswith("/") and not target.startswith("//"):
        translated = git_bash_cd_path(target) if translate_mount else target
        if target == translated:
            return cwd, False
        target = translated
    path = Path(target)
    if not path.is_absolute():
        if not cwd_known or path.drive:
            return cwd, False
        path = cwd / path

    try:
        if ".." in path.parts:
            # Check the actual traversal before resolving away any components.
            current = Path(path.anchor)
            for part in path.parts[1:]:
                current /= part
                if not current.is_dir():
                    return cwd, False
            physical = path.resolve(strict=True)
            if cd and Path(os.path.normpath(path)).resolve(strict=True) != physical:
                return cwd, False  # Logical and physical cd modes disagree.
            path = physical
        return (path, True) if path.is_dir() else (cwd, False)
    except (OSError, RuntimeError):
        return cwd, False


def strip_redirections(lexed: list[ShellWord]) -> list[ShellWord]:
    out = []
    i = 0
    while i < len(lexed):
        raw = lexed[i].raw
        if re.match(r"^(?:&>>?|[0-9]*(?:>>?|<<?|[<>]&))$", raw):
            i += 2
            continue
        if re.match(r"^(?:&>>?|[0-9]*(?:>>?|<<?|[<>]&))\S", raw):
            i += 1
            continue
        out.append(lexed[i])
        i += 1
    return out


def strip_git_redirections(words: list[str], lexed: list[ShellWord]) -> list[str]:
    return [w.value for w in strip_redirections([ShellWord(l.raw, w) for w, l in zip(words, lexed)])]


def has_unresolved_expansion(word: ShellWord, dialect: str) -> bool:
    return checkout_operand(word, {}, dialect, home_known=False) is None


RISKY_GIT_CONFIG_KEYS = {
    "core.worktree", "core.hookspath", "core.sshcommand", "core.fsmonitor", "core.gitproxy",
    "credential.helper", "include.path",
}


def safe_git_config_arg(word: ShellWord, dialect: str) -> bool:
    if not has_unresolved_expansion(word, dialect):
        return True
    raw = word.raw
    if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
        key, eq, _ = raw[1:-1].partition("=")
        quoted_val = True
    else:
        key, eq, val = raw.partition("=")
        quoted_val = (val.startswith('"') and val.endswith('"')) or dialect == "powershell"
    if not eq or not quoted_val or not re.fullmatch(r"[A-Za-z0-9_.-]+", key):
        return False
    lowered = key.lower()
    return (not lowered.startswith(("alias.", "includeif."))
            and lowered not in RISKY_GIT_CONFIG_KEYS)


def git_parts(words: list[str], lexed: list[ShellWord], cwd: Path, cwd_known: bool,
              bindings: dict[str, str], dialect: str, git_bash: bool, translate_mount: bool,
              risky: list[str], *, home_known: bool = True):
    """Extract Git's command and apply its global -C options in order."""
    if not words or base_name(words[0]) != "git":
        return None
    i = 1
    while i < len(words):
        w = words[i]
        if w == "-C" and i + 1 < len(words):
            target = checkout_operand(lexed[i + 1], bindings, dialect, home_known=home_known)
            cwd, cwd_known = change_checkout(cwd, cwd_known, target, git_bash=git_bash,
                                             translate_mount=translate_mount)
            i += 2
        elif w.startswith("-C") and w != "-C":
            raw = lexed[i].raw
            target = (checkout_operand(ShellWord(raw[2:], w[2:]), bindings, dialect, home_known=home_known)
                      if raw.startswith("-C") else None)
            cwd, cwd_known = change_checkout(cwd, cwd_known, target, git_bash=git_bash,
                                             translate_mount=translate_mount)
            i += 1
        elif w == "-c" and i + 1 < len(words):
            if words[i + 1].lower().startswith("alias."):
                risky.append("-c alias.*")
            elif not safe_git_config_arg(lexed[i + 1], dialect):
                sub = "commit" if "commit" in words[i + 2:] else "-c"
                return cwd, False, sub, [], risky
            i += 2
        elif w.startswith(("--git-dir", "--work-tree", "--namespace", "--config-env")):
            risky.append(w.split("=")[0])
            i += 1 if "=" in w else 2
        elif has_unresolved_expansion(lexed[i], dialect):
            sub = "commit" if "commit" in words[i:] else "$unresolved"
            return cwd, False, sub, [], risky
        elif w.startswith("-"):
            i += 1
        else:
            return cwd, cwd_known, w, strip_git_redirections(words[i + 1:], lexed[i + 1:]), risky
    return None


def current_branch(cwd: Path, branch_override: dict[str, str]) -> str:
    key = os.path.normcase(str(repo_top(cwd)))
    if key in branch_override:
        return branch_override[key]
    return git(cwd, "rev-parse", "--abbrev-ref", "HEAD")[1]


def own_branch(name: str) -> bool:
    return name.startswith(OWN_BRANCH_PREFIXES) and name not in PROTECTED_BRANCHES


def is_pushed(cwd: Path, branch: str) -> bool:
    code, out = git(cwd, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/remotes")
    return code == 0 and branch in out.splitlines()


def split_flags(args: list[str], value_opts: set[str]) -> tuple[list[str], list[str]]:
    """Expand short clusters (-fu -> -f -u) and separate flags from positionals,
    skipping the values of options in value_opts."""
    flags, pos, skip = [], [], False
    for a in args:
        if skip:
            skip = False
            continue
        if a.startswith("--"):
            name = a.split("=")[0]
            flags.append(name)
            if name in value_opts and "=" not in a:
                skip = True
        elif a.startswith("-") and len(a) > 1:
            for j, ch in enumerate(a[1:]):
                flags.append("-" + ch)
                if "-" + ch in value_opts:
                    if j == len(a) - 2:
                        skip = True
                    break
        else:
            pos.append(a)
    return flags, pos


def check_push(cwd: Path, args: list[str], branch_override: dict[str, str]):
    flags, pos = split_flags(args, {"--repo", "--receive-pack", "--exec", "-o", "--push-option"})
    risky = {"-f", "--force", "--force-with-lease", "--force-if-includes", "--mirror", "--all",
             "--tags", "--delete", "-d", "--prune", "--repo", "--receive-pack", "--exec"}
    if risky.intersection(flags):
        return "ask", "Force, delete, mirror, --all, --tags or --repo pushes need the user's approval (Tier 2)."
    refspecs = pos[1:]
    if not refspecs:
        code, target = git(cwd, "rev-parse", "--abbrev-ref", "@{push}")
        dst = target.split("/", 1)[1] if code == 0 and "/" in target else current_branch(cwd, branch_override)
        if git(cwd, "config", "--get-regexp", r"^remote\..*\.push$")[0] == 0:
            return "ask", "This repo has remote.*.push refspecs; a bare push may go anywhere (Tier 2)."
        refspecs = [f"{current_branch(cwd, branch_override)}:{dst}"]
    for spec in refspecs:
        if spec.startswith(("+", ":")):
            return "ask", f"Push refspec {spec} forces or deletes a branch (Tier 2)."
        src, _, dst = spec.partition(":")
        src = src.removeprefix("refs/heads/")
        dst = (dst or src).removeprefix("refs/heads/")
        if src == "HEAD":
            src = current_branch(cwd, branch_override)
        if dst == "HEAD":
            dst = src
        if dst in PROTECTED_BRANCHES:
            return "ask", f"Pushing to {dst} needs the user's approval (Tier 2)."
        if not own_branch(dst):
            return "ask", (f"Pushing to {dst}, which is not a delegated council/chairman branch, "
                           "needs the user's approval (Tier 2).")
    return None


def merge_size(cwd: Path, ref: str) -> int:
    code, out = git(cwd, "diff", "--numstat", "--no-renames", f"HEAD...{ref}")
    if code:
        return 0
    return sum(int(p) for row in out.splitlines() for p in row.split("\t")[:2] if p.isdigit())


def check_git(cwd: Path, cwd_known: bool, sub: str, args: list[str], risky: list[str],
              command: str, branch_override: dict[str, str], depth: int = 0):
    if sub == "commit" and (not cwd_known or any(
            option in GIT_REPO_ENV or option in ("--git-dir", "--work-tree") for option in risky)):
        return UNKNOWN_REPO
    if risky:
        return "ask", (f"git options {', '.join(risky)} can retarget or redefine the command; "
                       "the user approves (Tier 2).")
    if not cwd_known:
        if sub not in GIT_SAFE_UNKNOWN_CWD:
            return "ask", f"Cannot locate the checkout for git {sub}; the user approves (Tier 2)."
        return None
    elif sub not in GIT_BUILTINS and depth < 3:
        code, expansion = git(cwd, "config", "--get", f"alias.{sub}")
        if code == 0 and expansion:
            if expansion.startswith("!"):
                return "ask", f"`git {sub}` is a shell alias ({expansion}); the user approves (Tier 2)."
            words = [word.value for word in lex_words(expansion, "posix")]
            if words:
                return check_git(cwd, cwd_known, words[0], words[1:] + args, [], command,
                                 branch_override, depth + 1)
    branch = current_branch(cwd, branch_override) if cwd_known else ""
    real = git(cwd, "rev-parse", "--abbrev-ref", "HEAD")[1] if cwd_known else ""
    on_protected = branch in PROTECTED_BRANCHES or real in PROTECTED_BRANCHES
    if real in PROTECTED_BRANCHES:
        branch = real
    flags, pos = split_flags(args, GIT_VALUE_OPTS.get(sub, set()))

    if sub in ("checkout", "switch"):
        new = None
        if {"-b", "-B", "-c", "-C"} & set(flags):
            for i, a in enumerate(args):
                if a in ("-b", "-B", "-c", "-C") and i + 1 < len(args):
                    new = args[i + 1]
                    if a in ("-B", "-C") and new in PROTECTED_BRANCHES:
                        return "ask", f"`git {sub} {a} {new}` force-resets {new} (Tier 2)."
        elif pos and "--" not in args and git(cwd, "rev-parse", "--verify", "--quiet",
                                              f"refs/heads/{pos[0]}")[0] == 0:
            new = pos[0]
        if new:
            code, top = git(cwd, "rev-parse", "--show-toplevel")
            if code == 0 and top:
                branch_override[os.path.normcase(str(Path(top)))] = new
    if sub == "push":
        return check_push(cwd, args, branch_override)
    if on_protected and sub in ("merge", "rebase", "cherry-pick", "revert", "am", "pull",
                                "commit", "reset", "apply"):
        return "ask", f"`git {sub}` while {branch} is checked out changes {branch} (Tier 2)."
    if sub in ("update-ref", "filter-branch", "filter-repo", "replace", "reflog") and \
            not (sub == "reflog" and (not pos or pos[0] == "show")):
        return "ask", f"`git {sub}` rewrites refs or history directly (Tier 2)."
    if sub == "symbolic-ref" and len(pos) >= 2:
        return "ask", "`git symbolic-ref` with a target rewrites HEAD (Tier 2)."
    if sub == "merge" and pos:
        lines = sum(merge_size(cwd, ref) for ref in pos)
        if lines > MERGE_ASK_LINES:
            return "ask", (f"Merging {' '.join(pos)} brings in {lines} changed lines (over "
                           f"{MERGE_ASK_LINES}); the user approves merges that large (Tier 2).")
    if sub == "rebase" and is_pushed(cwd, branch):
        return "ask", "Rebasing a branch that has been pushed rewrites shared history (Tier 2)."
    if sub == "reset" and "--hard" in flags and is_pushed(cwd, branch):
        return "ask", "`git reset --hard` on a pushed branch can lose work (Tier 2)."
    if sub == "branch":
        if {"-D", "-d", "--delete", "-m", "-M", "--move", "-f", "--force", "-c", "-C",
                "--copy"} & set(flags):
            if not pos or any(not n.startswith("council/") or n in PROTECTED_BRANCHES for n in pos):
                return "ask", ("Deleting, renaming, copying or force-moving branches the council "
                               "did not create needs the user's approval (Tier 2).")
    if sub == "tag" and {"-d", "--delete", "-f", "--force"} & set(flags):
        return "ask", "Deleting or moving tags needs the user's approval (Tier 2)."
    if sub == "worktree" and pos[:1] in (["remove"], ["move"]):
        targets = pos[1:]
        if not targets or any(not under_council(norm_path(t, cwd), cwd) for t in targets):
            return "ask", "Removing or moving a worktree the council did not create needs the user's approval (Tier 2)."
    if sub == "clean" and ("-f" in flags or "--force" in flags) and not under_council(norm_path(".", cwd), cwd):
        return "ask", "`git clean -f` deletes untracked files in the main checkout (Tier 2)."
    if sub in ("checkout", "restore") and any(p.rstrip("/") in (".", ":", "*", ":/*", "") for p in pos) \
            and not (sub == "restore" and {"--staged", "-S"} & set(flags) and not {"--worktree", "-W"} & set(flags)) \
            and not under_council(norm_path(".", cwd), cwd):
        return "ask", "Discarding local changes across the main checkout needs the user's approval (Tier 2)."
    if sub == "rm" and ({"-r"} & set(flags)) and any(
            not under_council(norm_path(p, cwd), cwd) for p in pos):
        return "ask", "`git rm -r` outside .council/ deletes tracked files (Tier 2)."
    if sub == "stash" and pos[:1] in (["drop"], ["clear"]):
        return "ask", "Dropping stashes loses work (Tier 2)."
    if sub == "config" and ({"--global", "--system"} & set(flags)) and not (
            {"--get", "--get-all", "--get-regexp", "--list", "-l", "--show-origin"} & set(flags)):
        if len(pos) >= 2 or {"--unset", "--unset-all", "--add", "--replace-all", "--edit", "-e"} & set(flags):
            return "ask", "Changing global git config needs the user's approval (Tier 2)."
    if sub == "commit":
        return commit_gate(cwd, args, flags, pos, command, cwd_known=cwd_known)
    return None


# Keep these staged fingerprint helpers identical to council.py. Unlike git(),
# they preserve diff whitespace and propagate failures instead of returning "".
def _fingerprint_git(repo: Path, *args) -> str:
    argv = ["git", "-C", str(repo), *args]
    done = subprocess.run(argv, text=True, encoding="utf-8", errors="replace",
                          capture_output=True, check=False, timeout=20)
    if done.returncode:
        raise subprocess.CalledProcessError(done.returncode, argv, done.stdout, done.stderr)
    return done.stdout


def _fingerprint_head(repo: Path, git_read=None) -> str:
    git_read = git_read or _fingerprint_git
    try:
        return git_read(repo, "rev-parse", "--verify", "HEAD").strip()
    except subprocess.CalledProcessError as exc:
        # Only a symbolic HEAD whose ref does not exist is unborn. Repository,
        # object and other git errors must propagate rather than use the marker.
        ref = git_read(repo, "symbolic-ref", "--quiet", "HEAD").strip()
        if not ref.startswith("refs/heads/"):
            raise exc
        try:
            git_read(repo, "show-ref", "--verify", "--quiet", ref)
        except subprocess.CalledProcessError as missing:
            if missing.returncode == 1:
                return "unborn HEAD"
            raise
        raise exc


def _staged_fingerprint(head: str, staged: str) -> str:
    return hashlib.sha256((head + "\0" + staged).encode("utf-8")).hexdigest()


def staged_fingerprint(repo: Path, git_read=None) -> str:
    git_read = git_read or _fingerprint_git
    head = _fingerprint_head(repo, git_read)
    staged = git_read(repo, "diff", "--cached", "--binary")
    return _staged_fingerprint(head, staged)


def commit_gate(cwd: Path, args, flags, pos, command: str, *, cwd_known: bool = True, git_read=None):
    if not cwd_known:
        return UNKNOWN_REPO
    git_read = git_read or _fingerprint_git
    try:
        # The permissive repo helpers fall back to cwd on errors. Here that could
        # hide an enforcement marker in a parent checkout or the main worktree.
        top = Path(git_read(cwd, "rev-parse", "--show-toplevel").strip())
        common = Path(git_read(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    except (OSError, subprocess.SubprocessError):
        return UNKNOWN_REPO
    markers = (top / ".council" / "enforce-commit-gate",
               common.parent / ".council" / "enforce-commit-gate")
    if not any(m.is_file() for m in markers):
        return None  # gate not enabled for this repo (run folders alone don't enable it)
    unsafe = {"-a", "--all", "-i", "--include", "-o", "--only", "--amend", "-p", "--patch",
              "--interactive", "--pathspec-from-file"} & set(flags)
    if unsafe or pos:
        return "deny", ("Council gate: commit exactly the reviewed staged change; no -a, --include, "
                        "--only, --amend, --patch or pathspecs.")
    if command == "COUNCIL_SKIP=1":  # set by check_segment from an env prefix, not message text
        return "ask", "COUNCIL_SKIP=1 bypasses the council commit gate; the user decides (Tier 2)."
    stamp = top / ".council" / "approved.json"
    try:
        fingerprint = staged_fingerprint(top, git_read)
    except (OSError, subprocess.SubprocessError):
        return "deny", "Council gate: cannot read repository state. Re-run /council review."
    if not stamp.is_file():
        return "deny", "Council gate: no passing council review here. Run /council review first."
    try:
        approved = json.loads(stamp.read_text(encoding="utf-8"), parse_constant=int)
    except (OSError, ValueError, RecursionError):
        approved = {}
    if not isinstance(approved, dict) or approved.get("staged_fingerprint") != fingerprint:
        return "deny", ("Council gate: the staged change differs from what the council approved. "
                        "Re-run /council review.")
    # The main checkout behind a linked worktree; other git layouts have only their own top level.
    home = common.parent if common.name.lower() == ".git" else top
    if not chair_stamp_current(approved, top, home):
        return "deny", ("Council gate: the approval does not belong to the run's current chair epoch "
                        "(transfer pending or done, or ledger unreadable). Re-run review and gate.")
    return None


def _same_path(a, b) -> bool:
    return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))


def _is_link_or_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    if hasattr(path, "is_junction") and path.is_junction():
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _valid_session_binding(binding, run_name: str) -> list[str] | None:
    if not isinstance(binding, dict) or set(binding) != {"id", "folder", "run"}:
        return None
    sid, folder, run = binding.get("id"), binding.get("folder"), binding.get("run")
    if not (isinstance(sid, str) and sid and isinstance(folder, str) and "\\" not in folder
            and ":" not in folder and "\0" not in folder and run == run_name):
        return None
    parts = folder.split("/")
    if len(parts) != 3 or parts[:2] != [".council", "sessions"]:
        return None
    name = parts[2]
    if not name or name in (".", "..") or name.endswith((".", " ")):
        return None
    return parts


def chair_stamp_current(approved: dict, top: Path, home: Path) -> bool:
    """A stamp from a chair-ledgered run is valid only for that run and its current epoch, in the
    main checkout `home` or a task worktree the run recorded (`top` is where the commit happens)."""
    if not {"run", "run_id", "epoch"} & set(approved):
        # Legacy stamp, unless its run was ledgered after the approval was minted.
        source = approved.get("source")
        return not (isinstance(source, str) and any(
            (Path(source).parent / name).exists() for name in ("chair.json", "chair.lock")))
    try:
        run, run_id, epoch = approved["run"], approved["run_id"], approved["epoch"]
        if not (isinstance(run, str) and Path(run).is_absolute() and isinstance(run_id, str) and run_id
                and type(epoch) is int and _same_path(Path(run).parent, home / ".council" / "runs")):
            return False
        ledger = json.loads((Path(run) / "chair.json").read_text(encoding="utf-8"))
        owned = [home, *ledger.get("worktrees", []),
                 *(op["workspace"] for op in ledger["ops"] if op["kind"] == "task" and not op.get("removed"))]
        if "chair_review" in approved:
            # A pass that counted a headless chair review lapses once that chair authors anything.
            chair = approved["chair_review"]
            if not (ledger["policy"].get("chair_review") is True and ledger["chairs"] == [chair]
                    and chair not in ledger["authors"]):
                return False
        binding = ledger.get("session")
        if binding is not None:
            parts = _valid_session_binding(binding, Path(run).name)
            if not parts:
                return False
            council_dir = home / ".council"
            sessions_dir = council_dir / "sessions"
            session_dir = sessions_dir / parts[2]
            session_file = session_dir / "session.json"
            if any(_is_link_or_reparse(p) for p in (council_dir, sessions_dir, session_dir, session_file)):
                return False
            s = json.loads(session_file.read_text(encoding="utf-8"))
            lease = s.get("lease")
            if not (isinstance(s, dict) and s.get("version") == 1 and s.get("id") == binding["id"]
                    and Path(run).name not in (s.get("released_runs") or ())
                    and s.get("state") == "RUNNING" and not s.get("paused")
                    and not (s.get("transition") or {}).get("lost")
                    and isinstance(lease, dict) and lease.get("chair") == ledger["chair"]
                    and time.time() - lease["renewed_at"] < s["mandate"]["lease_seconds"]):
                return False
            if ("session_id" in approved or "session_epoch" in approved) and (
                    approved.get("session_id") != s["id"] or approved.get("session_epoch") != s["epoch"]):
                return False
        elif "session_id" in approved or "session_epoch" in approved:
            return False
        return (ledger["epoch"] == epoch and ledger["run_id"] == run_id and ledger["offer"] is None
                and _same_path(ledger["checkout"], home) and any(_same_path(top, p) for p in owned))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        return False


# ---------------------------------------------------------------------------
# other shell rules
# ---------------------------------------------------------------------------
def check_gh(words: list[str]):
    if len(words) < 3:
        return None
    group, action = words[1], words[2]
    if group == "pr":
        if action in ("merge", "ready", "close", "reopen", "review"):
            return "ask", f"`gh pr {action}` needs the user's approval (Tier 2)."
        if action == "create" and not {"--draft", "-d"} & set(words):
            return "ask", "Only draft PRs are delegated; a ready PR needs the user's approval (Tier 2)."
    if group == "issue" and action not in GH_READ_ACTIONS:
        return "ask", f"`gh issue {action}` posts or changes things on GitHub (Tier 2)."
    if group in ("repo", "release", "secret", "variable", "workflow", "ruleset", "label", "gist",
                 "run", "cache", "codespace", "ssh-key", "gpg-key", "auth", "extension"):
        if action not in GH_READ_ACTIONS:
            return "ask", f"`gh {group} {action}` changes GitHub settings or state (Tier 2)."
    if group == "api":
        method, fields = "GET", False
        for i, w in enumerate(words[2:], start=2):
            nxt = words[i + 1] if i + 1 < len(words) else ""
            if w in ("-X", "--method"):
                method = nxt.upper()
            elif w.startswith("--method="):
                method = w.split("=", 1)[1].upper()
            elif w.startswith("-X") and len(w) > 2:
                method = w[2:].upper()
            elif w in ("-f", "-F", "--field", "--raw-field", "--input") or \
                    w.startswith(("--field=", "--raw-field=", "--input=")) or \
                    (re.match(r"^-[fF].", w) is not None):
                fields = True
        if method != "GET" or fields:
            return "ask", "Writing `gh api` calls change GitHub state (Tier 2)."
    return None


def is_install(words: list[str]) -> bool:
    head = base_name(words[0])
    toks = [w.lower() for w in words[1:]]
    if "--" in toks:
        toks = toks[:toks.index("--")]  # arguments passed through to a script
    verbs = [t for t in toks if not t.startswith("-")]
    verb = verbs[0] if verbs else ""
    if head in ("npm", "pnpm", "yarn", "bun"):
        # the verb may follow an option value: npm --prefix web install
        return bool({"i", "install", "add", "up", "update", "upgrade", "remove", "uninstall",
                     "rm"} & set(verbs[:2])) and not (verb in ("run", "test", "exec", "x", "dlx"))
    if head in ("pip", "pip3") or (head == "uv" and toks[:1] == ["pip"]):
        return bool({"install", "uninstall"} & set(toks))
    if re.match(r"^(py|python[\d.]*)$", head) and "-m" in toks:
        rest = toks[toks.index("-m") + 1:]
        return rest[:1] == ["pip"] and bool({"install", "uninstall"} & set(rest))
    if head == "uv" and verb == "sync" and {"--upgrade", "-u", "--upgrade-package", "-P"} & set(toks):
        return True
    if head in ("uv", "poetry", "pdm", "cargo", "go", "gem", "composer"):
        return verb in ("add", "remove", "update", "upgrade", "install", "get", "require", "lock")
    if head in ("winget", "choco", "scoop", "brew", "apt", "apt-get"):
        return verb in ("install", "upgrade", "uninstall", "remove")
    if head == "dotnet":
        return toks[:2] in (["add", "package"], ["remove", "package"])
    return head in ("install-module", "install-package", "update-module")


def is_switch(word: str) -> bool:
    """A flag (-x, --x) or a cmd.exe switch (/s, /q). Absolute paths are not switches."""
    return word.startswith("-") or re.fullmatch(r"/[A-Za-z?]", word) is not None


def write_targets(segment: str, words: list[str], cwd: Path) -> list[Path]:
    targets = [norm_path(expand_home_prefix(m), cwd)
               for m in re.findall(r"(?<![0-9<])(?:&>>?|(?<!&)>>?)(?![&])\s*([^\s|;&<>]+)", segment)]
    head = base_name(words[0]) if words else ""
    if head in WRITE_VERBS or head in DELETE_VERBS or (head == "sed" and any(
            w.startswith("-i") or w == "--in-place" for w in words)):
        targets += [norm_path(expand_home_prefix(w), cwd) for w in words[1:] if not is_switch(w)]
    return targets


def expand_home_prefix(raw: str) -> str:
    p = raw.strip().strip("'\"")
    match = re.match(
        r"^(?:\$(?:HOME|USERPROFILE|env:HOME|env:USERPROFILE)"
        r"|\$\{(?:HOME|USERPROFILE|env:HOME|env:USERPROFILE)\})(?=[/\\]|\Z)",
        p, re.I)
    if match:
        return str(Path.home()) + p[match.end():]
    pwd_match = re.match(r"^(?:\$PWD|\$\{PWD\})(?=[/\\]|\Z)", p)
    if pwd_match:
        return "." + p[pwd_match.end():]
    return raw


def lexical_cd_target(raw_dest: str, bindings: dict[str, str], dialect: str, git_bash: bool) -> str | None:
    p = expand_home_prefix(raw_dest).strip().strip("'\"")
    if not p or p == "-":
        return None
    sep = r"[/\\]" if dialect == "powershell" else "/"
    match = re.match(r"^\$(?:(" + NAME + r")|\{(" + NAME + r")\})(?=" + sep + r"|\Z)", p)
    if match:
        key = (match[1] or match[2])
        bound = bindings.get(key.lower() if dialect == "powershell" else key)
        if bound:
            p = bound + p[match.end():]
    if git_bash and p.startswith("/") and not p.startswith("//"):
        p = git_bash_cd_path(p)
    return p


@dataclass
class ShellContext:
    dialect: str = "posix"
    git_bash: bool = False
    shell_depth: int = 0
    subst_depth: int = 0
    repo_env: set[str] = field(default_factory=set)
    branch_override: dict[str, str] = field(default_factory=dict)

    def nested(self, *, dialect: str | None = None, git_bash: bool | None = None,
               shell_depth: int | None = None, subst_depth: int | None = None,
               repo_env: set[str] | None = None) -> ShellContext:
        return ShellContext(
            dialect=self.dialect if dialect is None else dialect,
            git_bash=self.git_bash if git_bash is None else git_bash,
            shell_depth=self.shell_depth if shell_depth is None else shell_depth,
            subst_depth=self.subst_depth if subst_depth is None else subst_depth,
            repo_env=(self.repo_env.copy() if repo_env is None else repo_env),
            branch_override=self.branch_override,
        )


@dataclass
class ShellState:
    """Tracks checkout and variable-binding certainty left-to-right across a shell command.

    Binding invalidation (`invalidate_bindings`):
    - Any nested shell (`shell_depth > 0`) or command substitution (`subst_depth > 0`).
    - Subshells `( )`, brace groups `{ }`, background `&`, `||`, or PowerShell pipelines/captures.
    - Complex parameter expansion (`${W:=...}`), arithmetic (`$((...))`, `((...))`), or `--%`.
    - Any command outside the `keeps_tracking` allowlist, or an unsupported `cd` form.
    - Conditional bindings (`cmd && W=...`) expire at the next `;` or newline (`end_statement`).

    Checkout invalidation (`invalidate_checkout` / `cwd_known = False`):
    - Malformed syntax (unclosed quotes, unterminated heredocs/block comments).
    - Scoped keywords (`if`, `while`, `for`, `case`, `pushd`, `popd`, `source`, `.`, `eval`, `!`).
    - `cd` inside a pipeline, after `||`, in an ambiguous scope, or to an unresolved/missing target.
    - Conditional `cd` (`cmd && cd ...`, or `cd ... || non_exit`) at the next `;` or newline.
    """
    cwd: Path
    path_cwd: Path
    cwd_known: bool = True
    tracking: bool = True
    home_known: bool = True
    scope_ambiguous: bool = False
    in_pipeline: bool = False
    previous_separator: str = ""
    conditional_cd: bool = False
    pending_or_after_cd: bool = False
    list_changed_cwd: bool = False
    location_touched: bool = False
    bindings: dict[str, str] = field(default_factory=dict)
    conditional_vars: set[str] = field(default_factory=set)
    uncertain_syntax: bool = False

    def invalidate_bindings(self) -> None:
        self.tracking = False
        self.bindings.clear()
        self.conditional_vars.clear()

    def invalidate_checkout(self) -> None:
        self.cwd_known = False
        self.invalidate_bindings()

    def enter_ambiguous_scope(self) -> None:
        self.uncertain_syntax = True
        self.scope_ambiguous = True
        self.invalidate_checkout()

    def end_statement(self) -> None:
        for name in self.conditional_vars:
            self.bindings.pop(name, None)
        self.conditional_vars.clear()
        if self.pending_or_after_cd or self.conditional_cd:
            self.cwd_known = False
            self.conditional_cd = False
            self.pending_or_after_cd = False
        self.list_changed_cwd = False
        self.previous_separator = ""


def substitution_heredocs(substitutions: list[str], dialect: str) -> list[str]:
    bodies = []
    for sub_cmd in substitutions:
        for seg in split_segments(sub_cmd, dialect):
            bodies.extend(seg.heredoc_bodies)
    return bodies


def expand_special_vars(raw: str, state: ShellState) -> str:
    p = expand_home_prefix(raw)
    stripped = p.strip().strip("'\"")
    match = re.match(r"^(?:\$PWD|\$\{PWD\})(?=[/\\]|\Z)", stripped)
    if match:
        return str(state.path_cwd) + stripped[match.end():]
    return p


def check_segment_paths(segment_text: str, lexed: list[ShellWord], state: ShellState):
    candidate_cwds = [state.path_cwd] if state.path_cwd == state.cwd else [state.path_cwd, state.cwd]
    all_words = [word.value for word in lexed]
    stripped_all = strip_prefixes(all_words)
    path_hit = None
    for dcwd in candidate_cwds:
        for target in write_targets(segment_text, [expand_special_vars(w, state) for w in stripped_all], dcwd):
            if is_forgery(target):
                return "deny", "Council verdict, gate and approval files are written only by council.py."
            if is_secret(target):
                return "deny", "CLI credential files are never touched by the chairman."
            if is_config(target):
                path_hit = ("ask", f"Writing {target.name} changes config or governance (Tier 2).")
    return path_hit


def is_shell_command_flag(head: str, flag: str) -> bool:
    if flag in ("-c", "-command", "/c", "/k"):
        return True
    return head in ("bash", "sh", "zsh") and re.fullmatch(r"-[a-z]*c", flag) is not None


def check_shell_invocation(head: str, words: list[str], clean_lexed: list[ShellWord],
                           lexed: list[ShellWord], state: ShellState, ctx: ShellContext,
                           local_env: set[str], heredoc_bodies: list[str],
                           substitutions: list[str]):
    if ctx.shell_depth >= 3:
        return "ask", "Deeply nested shell commands need the user's approval (Tier 2)."
    nested_dialect = "posix" if head in ("bash", "sh", "zsh") else (
        "cmd" if head == "cmd" else "powershell")
    nested_ctx = ctx.nested(
        dialect=nested_dialect,
        git_bash=ctx.git_bash and head in ("bash", "sh"),
        shell_depth=ctx.shell_depth + 1,
        repo_env=ctx.repo_env | local_env,
    )
    lowered = [w.lower() for w in words]
    for i, w in enumerate(lowered):
        if is_shell_command_flag(head, w) and i + 1 < len(words):
            arg_tokens = clean_lexed[len(clean_lexed) - len(words) + i + 1:]
            dynamic = any("$()" in tok.value or has_unresolved_expansion(tok, ctx.dialect)
                          for tok in arg_tokens)
            joined = " ".join(words[i + 1:])
            if dynamic:
                bodies = heredoc_bodies + substitution_heredocs(substitutions, ctx.dialect)
                hits = [_run_check_shell(joined, state.cwd, False, nested_ctx,
                                         path_cwd=state.path_cwd, home_known=state.home_known)]
                hits.extend(_run_check_shell(body, state.cwd, False, nested_ctx,
                                             path_cwd=state.path_cwd, home_known=state.home_known)
                            for body in bodies)
                if not bodies:
                    hits.append(("ask", f"`{words[0]} {words[i]}` with a dynamic command string needs approval (Tier 2)."))
                return _strictest(hits)
            return _run_check_shell(joined, state.cwd, state.cwd_known, nested_ctx,
                                    path_cwd=state.path_cwd, home_known=state.home_known)

    if heredoc_bodies:
        return _strictest([
            _run_check_shell(body, state.cwd, False, nested_ctx,
                             path_cwd=state.path_cwd, home_known=state.home_known)
            for body in heredoc_bodies
        ])
    has_input_redir = any(re.match(r"^[0-9]*<", tok.raw) for tok in lexed)
    if state.in_pipeline or has_input_redir:
        return "ask", f"Piping or redirecting commands into `{words[0]}` needs the user's approval (Tier 2)."
    return None


COUNCIL_INSTALL_ACTIONS = {"install", "update", "uninstall"}
COUNCIL_CHAIR_ACTIONS = {"handoff", "offer", "accept", "cancel", "takeover"}
COUNCIL_SESSION_OWNER_ACTIONS = {
    "start", "supervise", "pause", "unpause", "cancel", "prefer", "retry", "grant", "revoke",
    "answer", "release",
}


def council_command(words: list[str], lexed: list[ShellWord], dialect: str) -> list[list[str]]:
    """Lowercase arguments after each mention of council.py or `-m council` in a Python command.

    Launchers differ in the options they take before the script (`py -3`, `py exec`, `python -B`), so any mention
    counts. A false match only asks the user.
    """
    if dialect == "powershell":
        words = [word for i, word in enumerate(words) if i >= len(lexed) or lexed[i].raw != "--%"]
    words = [word.lower() for word in words if word != "--"]
    if not words or not (base_name(words[0]) in ("council.py", "py", "pyw", "pymanager")
                         or base_name(words[0]).startswith("python")):
        return []
    found = []
    for i, word in enumerate(words):
        if base_name(word) == "council.py":
            found.append(words[i + 1:])
        elif match := re.fullmatch(r"-[a-z]*?m(.*)", word):
            module, rest = (match[1], words[i + 1:]) if match[1] else ("".join(words[i + 1:i + 2]), words[i + 2:])
            if module in ("council", "scripts.council"):
                found.append(rest)
    return found


def check_council(commands: list[list[str]]) -> tuple[str, str] | None:
    for args in commands:
        if args and args[0] in COUNCIL_INSTALL_ACTIONS:
            return "ask", "Changing the user's Council installation needs approval (Tier 2)."
        if args[:1] == ["chair"] and len(args) > 1 and args[1] in COUNCIL_CHAIR_ACTIONS:
            return "ask", "Transferring the council chair needs the user's confirmation (Tier 2)."
        if args[:1] == ["session"] and len(args) > 1 and args[1] in COUNCIL_SESSION_OWNER_ACTIONS:
            return "ask", "Controlling a Council session needs the user's confirmation (Tier 2)."
    return None


def check_segment(segment: Segment, lexed: list[ShellWord], state: ShellState, ctx: ShellContext,
                  command: str, *, translate_mount: bool, local_env: set[str],
                  heredoc_bodies: list[str], path_hit: tuple[str, str] | None):
    candidate_cwds = [state.path_cwd] if state.path_cwd == state.cwd else [state.path_cwd, state.cwd]
    clean_lexed = strip_redirections(lexed)
    cwd_known = state.cwd_known
    while clean_lexed and (
            (ctx.dialect == "posix" and clean_lexed[0].value in POSIX_PREFIX_KEYWORDS)
            or (ctx.dialect == "powershell" and clean_lexed[0].value.lower() in POWERSHELL_PREFIX_KEYWORDS)):
        clean_lexed = clean_lexed[1:]
        cwd_known = False
    raw_words = [word.value for word in clean_lexed]
    skip = (any(w == "COUNCIL_SKIP=1" for w in raw_words[:3])
            or re.search(r"\$env:COUNCIL_SKIP\s*=", command, re.I) is not None)
    words = strip_prefixes(raw_words)
    if not words:
        return path_hit
    head = base_name(words[0])
    lowered = [w.lower() for w in words]
    cmd_lexed = clean_lexed[len(raw_words) - len(words):]

    if head in SHELLS:
        return _strictest([path_hit, check_shell_invocation(
            head, words, clean_lexed, lexed, state, ctx, local_env,
            heredoc_bodies, segment.substitutions)])
    if (head in ("source", "eval", "invoke-expression", "iex") or raw_words[0] == ".") and heredoc_bodies:
        nested_ctx = ctx.nested(shell_depth=ctx.shell_depth + 1, repo_env=ctx.repo_env | local_env)
        return _strictest([path_hit, *[
            _run_check_shell(body, state.cwd, False, nested_ctx,
                             path_cwd=state.path_cwd, home_known=state.home_known)
            for body in heredoc_bodies
        ]])

    council_commands = council_command(words, cmd_lexed, ctx.dialect)
    if head in AGENT_CLIS or council_commands or (
            head.startswith("python") and any("council.py" in w for w in lowered)):
        for w in lowered:
            if any(flag in w for flag in NEVER_FLAGS):
                return "deny", "Sandbox-bypass flags remove the members' fence; the policy never allows them."

    path_words = words[1:] + [word.raw for word in lexed if re.match(r"^[A-Za-z]:\\", word.raw)]
    for w in path_words:
        if not w.startswith("-"):
            expanded = expand_special_vars(w, state)
            if any(is_secret(norm_path(expanded, dcwd)) for dcwd in candidate_cwds):
                return "deny", "Reading or copying CLI credentials is never delegated."

    if council_hit := check_council(council_commands):
        return _strictest([path_hit, council_hit])

    parts = git_parts(words, cmd_lexed, state.cwd, cwd_known,
                      state.bindings, ctx.dialect, ctx.git_bash, translate_mount,
                      sorted(ctx.repo_env | local_env), home_known=state.home_known)
    if parts:
        return _strictest([path_hit, check_git(*parts, "COUNCIL_SKIP=1" if skip else "", ctx.branch_override)])
    if path_hit:
        return path_hit
    if head == "gh":
        return check_gh(words)
    if is_install(words):
        return "ask", "Adding, removing or upgrading dependencies needs the user's approval (Tier 2)."
    if head in DELETE_VERBS and any(w.lower() in ("/s", "--recursive") or w.lower().startswith("-rec")
                                    or (re.match(r"^-[a-zA-Z]*[rR]", w) is not None) for w in words[1:]):
        targets = [w for w in words[1:] if not is_switch(w)]
        if not targets:
            return "ask", "Recursive deletes outside .council/ need the user's approval (Tier 2)."
        for t in targets:
            expanded = expand_home_prefix(t)
            is_abs = Path(os.path.expanduser(expanded.strip("'\""))).is_absolute()
            if not cwd_known and not is_abs:
                return "ask", "Recursive deletes outside .council/ need the user's approval (Tier 2)."
            check_cwds = [state.cwd] if (cwd_known and state.path_cwd == state.cwd) else candidate_cwds
            if any(not under_council(norm_path(expanded, dcwd), dcwd) for dcwd in check_cwds):
                return "ask", "Recursive deletes outside .council/ need the user's approval (Tier 2)."
    return path_hit


CD_WORDS = {"cd", "chdir", "set-location", "sl", "pushd", "push-location"}
BASH_SCOPED_COMMANDS = {"if", "then", "else", "elif", "fi", "for", "while", "until",
                        "do", "done", "case", "select", "pushd", "popd", "!"}
POSIX_PREFIX_KEYWORDS = {"if", "then", "elif", "else", "while", "until", "do", "!", "coproc"}
POWERSHELL_PREFIX_KEYWORDS = {"else", "do", "!"}
SAFE_SET_OPTIONS = {"errexit", "nounset", "pipefail", "xtrace", "noglob", "allexport"}
POSIX_READONLY_COMMANDS = {"echo", "true", ":", "ls", "head", "tail", "cat", "grep",
                           "wc", "stat", "test", "[", "pwd", "date", "whoami", "uname"}


def keeps_tracking(dialect: str, head: str, words: list[str], prefixes: list[str],
                   cmd_lexed: list[ShellWord] | None = None) -> bool:
    allowed_prefixes = ([], ["COUNCIL_SKIP=1"]) + ((["&"],) if dialect == "powershell" else ())
    if prefixes not in allowed_prefixes:
        return False
    if (head in CD_WORDS and not (prefixes and prefixes != ["&"])) or (
            head == "git" and words[0].lower() in ("git", "git.exe")):
        return True
    if prefixes:
        return False
    if dialect == "posix":
        if words[0] in POSIX_READONLY_COMMANDS:
            return True
        if words[0] == "printf":
            if cmd_lexed and any(has_unresolved_expansion(tok, dialect) for tok in cmd_lexed[1:]):
                return False
            return not any(w == "-v" or (w.startswith("-") and not w.startswith("--") and "v" in w[1:])
                           for w in words[1:])
        if words[0] == "set" and words[1:]:
            return all((w.startswith(("-", "+")) and w not in ("--", "-"))
                       or (i > 1 and words[i - 1].startswith(("-", "+"))
                           and words[i - 1].endswith("o") and w in SAFE_SET_OPTIONS)
                       for i, w in enumerate(words[1:], start=1))
    if dialect == "powershell":
        return head in ("write-host", "write-output") and not any(w.startswith("-") for w in words[1:])
    return False


def touches_home(segment: str, raw_words: list[str], words: list[str], dialect: str) -> bool:
    if dialect == "posix":
        if any(w.startswith(("HOME=", "HOME+=")) for w in raw_words):
            return True
        if words and words[0] in ("export", "declare", "typeset", "local", "readonly", "unset", "read"):
            return any(w == "HOME" or w.startswith(("HOME=", "HOME+=")) for w in words[1:])
        return False
    if dialect == "powershell":
        return re.search(
            r"\$(?:env:|global:|script:|local:)?home\b|\$\{env:home\}|\$env:userprofile\b"
            r"|env:\\?(?:home|userprofile)\b", segment, re.I) is not None
    return False


def repo_environment(prefixes: list[str], dialect: str) -> set[str]:
    names = set()
    for prefix in prefixes:
        name, equals, _ = prefix.partition("=")
        name = name.removesuffix("+")
        if dialect == "powershell" and name.lower().startswith("$env:"):
            name = name[5:].upper()
        if equals and name in GIT_REPO_ENV:
            names.add(name)
    return names


def declared_repo_environment(segment: str, words: list[str], dialect: str) -> set[str]:
    if dialect == "posix" and words and words[0] in (
            "export", "declare", "typeset", "local", "readonly"):
        return {word.split("=", 1)[0].removesuffix("+") for word in words[1:]} & GIT_REPO_ENV
    if dialect == "powershell":
        assignment = re.match(r"\s*\$(?:env:(" + NAME + r")|\{env:(" + NAME + r")\})\s*\+?=",
                              segment, re.I)
        if assignment:
            return {(assignment[1] or assignment[2]).upper()} & GIT_REPO_ENV
        if words and base_name(words[0]) in ("set-item", "si", "new-item", "ni"):
            return {match[1].upper() for word in words[1:]
                    if (match := re.fullmatch(r"(?:-(?:Literal)?Path:)?env:\\?(" + NAME + ")",
                                               word, re.I))} & GIT_REPO_ENV
    return set()


def propagate_powershell_substate(state: ShellState, sub_state: ShellState) -> None:
    state.home_known &= sub_state.home_known
    if (sub_state.location_touched or sub_state.path_cwd != state.path_cwd
            or sub_state.cwd != state.cwd or (state.cwd_known and not sub_state.cwd_known)):
        state.location_touched = True
        state.path_cwd = sub_state.path_cwd
        state.invalidate_checkout()


def apply_powershell_capture(rhs: str, state: ShellState, ctx: ShellContext):
    state.invalidate_bindings()
    rhs_ctx = ctx.nested(subst_depth=ctx.subst_depth + 1, repo_env=ctx.repo_env)
    hit, sub_state = _run_check_shell_state(
        rhs, state.cwd, state.cwd_known, rhs_ctx,
        path_cwd=state.path_cwd, home_known=state.home_known)
    propagate_powershell_substate(state, sub_state)
    return hit


def apply_cd_segment(segment: Segment, words: list[str], clean_lexed: list[ShellWord],
                     prefixes: list[str], state: ShellState, ctx: ShellContext,
                     *, translate_mount: bool) -> None:
    state.location_touched = True
    raw_operands = words[1:]
    if raw_operands and raw_operands[0] == "--":
        raw_operands = raw_operands[1:]
    elif (ctx.dialect == "powershell" and len(raw_operands) >= 2
          and raw_operands[0].lower() in ("-path", "-literalpath")):
        raw_operands = raw_operands[1:]
    non_switch = [w for w in raw_operands if not w.startswith("-")]
    if non_switch and (lex_dest := lexical_cd_target(
            non_switch[0], state.bindings, ctx.dialect, ctx.git_bash)):
        state.path_cwd = norm_path(lex_dest, state.path_cwd)

    if (state.in_pipeline or segment.separator == "|"
            or state.previous_separator == "||" or not translate_mount):
        state.invalidate_checkout()
        return

    cd_spelling = words[0] if ctx.dialect == "posix" else words[0].lower()
    operands = clean_lexed[1:] if not prefixes and cd_spelling in CD_WORDS else []
    if operands and operands[0].value == "--":
        operands = operands[1:]
    elif (ctx.dialect == "powershell" and len(operands) == 2
          and operands[0].value.lower() in ("-path", "-literalpath")):
        operands = operands[1:]
    state.conditional_cd |= state.previous_separator == "&&"
    state.list_changed_cwd = True
    supported = (len(operands) == 1 and bool(operands[0].value)
                 and not operands[0].value.startswith("-"))
    target = None
    if supported:
        target = checkout_operand(operands[0], state.bindings, ctx.dialect, home_known=state.home_known)
        if ctx.dialect == "powershell" and target and (
                target.startswith("~") or any(c in target for c in "*?[")):
            target = None
    state.cwd, state.cwd_known = change_checkout(
        state.cwd, state.cwd_known, target, git_bash=ctx.git_bash,
        translate_mount=translate_mount, cd=True)
    if state.cwd_known:
        state.path_cwd = state.cwd
    if not supported:
        state.invalidate_bindings()
    if segment.separator == "||":
        state.pending_or_after_cd = True


def _run_check_shell(command: str, cwd: Path, cwd_known: bool, ctx: ShellContext, *,
                     path_cwd: Path | None = None, home_known: bool = True):
    return _run_check_shell_state(command, cwd, cwd_known, ctx,
                                  path_cwd=path_cwd, home_known=home_known)[0]


def _run_check_shell_state(command: str, cwd: Path, cwd_known: bool, ctx: ShellContext, *,
                           path_cwd: Path | None = None,
                           home_known: bool = True) -> tuple[tuple[str, str] | None, ShellState]:
    resolved_cwd = cwd.absolute()
    state = ShellState(
        cwd=resolved_cwd,
        path_cwd=(path_cwd or resolved_cwd).absolute(),
        cwd_known=cwd_known,
        tracking=ctx.shell_depth == 0 and ctx.subst_depth == 0,
        home_known=home_known,
    )
    segments = split_segments(command, ctx.dialect)
    pipeline_heredocs: list[str] = []
    strictest = None
    for segment in segments:
        state.uncertain_syntax |= segment.uncertain
        straight = segment.separator in STRAIGHT_SEPARATORS
        seg_sep_ambiguous = segment.separator in ("&", "(", ")", "{", "}")
        if segment.malformed:
            strictest = _strictest([strictest, UNKNOWN_REPO])
            state.cwd_known = False
            state.scope_ambiguous = True
        if (state.scope_ambiguous or seg_sep_ambiguous or state.uncertain_syntax
                or (ctx.dialect == "powershell" and segment.substitutions)):
            state.invalidate_bindings()

        # Substitutions execute before the outer command; in PowerShell $(...) and (...)
        # run in the caller's scope so location changes persist into the outer segment.
        if segment.substitutions:
            if ctx.subst_depth >= 16:
                strictest = _strictest([strictest, UNKNOWN_REPO])
                state.cwd_known = False
            else:
                sub_ctx = ctx.nested(
                    subst_depth=ctx.subst_depth + 1,
                    repo_env=ctx.repo_env if ctx.dialect == "powershell" else ctx.repo_env.copy(),
                )
                for inner in segment.substitutions:
                    sub_hit, sub_state = _run_check_shell_state(
                        inner, state.cwd, state.cwd_known, sub_ctx,
                        path_cwd=state.path_cwd, home_known=state.home_known)
                    strictest = _strictest([strictest, sub_hit])
                    if ctx.dialect == "powershell":
                        propagate_powershell_substate(state, sub_state)

        active_heredocs = pipeline_heredocs + segment.heredoc_bodies
        lexed = lex_words(segment.text, ctx.dialect)
        path_hit = check_segment_paths(segment.text, lexed, state)
        strictest = _strictest([strictest, path_hit])
        if strictest and strictest[0] == "deny":
            return strictest, state
        clean_lexed = strip_redirections(lexed)
        has_redirections = len(clean_lexed) != len(lexed)
        while clean_lexed and (
                (ctx.dialect == "posix" and clean_lexed[0].value in POSIX_PREFIX_KEYWORDS)
                or (ctx.dialect == "powershell" and clean_lexed[0].value.lower() in POWERSHELL_PREFIX_KEYWORDS)):
            state.enter_ambiguous_scope()
            clean_lexed = clean_lexed[1:]
        raw_words = [word.value for word in clean_lexed]
        # A newline immediately after &&, ||, or | (including after a stripped comment)
        # continues the operator rather than ending the statement.
        if (not lexed and segment.separator == "\n"
                and (state.previous_separator in ("&&", "||", "|") or state.in_pipeline)):
            continue
        if ctx.dialect == "powershell" and any(word.raw == "--%" for word in lexed):
            state.invalidate_bindings()
        words = strip_prefixes(raw_words)
        head = base_name(words[0]) if words else ""
        prefixes = raw_words[:len(raw_words) - len(words)]
        if touches_home(segment.text, raw_words, words, ctx.dialect):
            state.home_known = False
        local_env = repo_environment(prefixes, ctx.dialect)
        if not words:
            ctx.repo_env.update(local_env)
        ctx.repo_env.update(declared_repo_environment(segment.text, words, ctx.dialect))

        if state.pending_or_after_cd and (raw_words or lexed):
            is_shell_exit = (ctx.dialect == "posix" and not prefixes
                             and words[:1] in (["exit"], ["return"])
                             and segment.separator in ("", ";", "\n"))
            if is_shell_exit:
                state.pending_or_after_cd = False
                state.conditional_cd = False
            else:
                state.cwd_known = False
                state.conditional_cd = True
                state.pending_or_after_cd = False

        is_ps_pref = (not has_redirections and ctx.dialect == "powershell" and re.fullmatch(
            r"\s*\$ErrorActionPreference\s*=\s*(['\"])(?:Stop|Continue|SilentlyContinue|Inquire|Ignore)\1\s*",
            segment.text, re.I) is not None)
        assignments = None if is_ps_pref else (
            {} if has_redirections else literal_assignments(lexed, ctx.dialect))
        if assignments is None:
            pass
        elif assignments:
            if state.tracking and not state.in_pipeline and straight and state.previous_separator != "||":
                state.bindings.update(assignments)
                if state.previous_separator == "&&":
                    state.conditional_vars.update(assignments)
            else:
                for name in assignments:
                    state.bindings.pop(name, None)
        elif ctx.dialect == "powershell" and (ps_assign := re.match(
                r"^\s*\$(?:[A-Za-z_][A-Za-z0-9_]*:)?(" + NAME + r")\s*\+?=\s*(.+)$",
                segment.text, re.S)):
            strictest = _strictest([strictest, apply_powershell_capture(ps_assign[2], state, ctx)])
        elif raw_words or lexed:
            cmd_lexed = clean_lexed[len(raw_words) - len(words):]
            if not words or not keeps_tracking(ctx.dialect, head, words, prefixes, cmd_lexed):
                state.invalidate_bindings()
            translate_mount = not state.scope_ambiguous and not seg_sep_ambiguous and not state.uncertain_syntax
            if head in BASH_SCOPED_COMMANDS:
                state.enter_ambiguous_scope()
            if head in CD_WORDS:
                apply_cd_segment(segment, words, clean_lexed, prefixes, state, ctx,
                                 translate_mount=translate_mount)
            else:
                if head in ("pop-location", "eval", "source", "invoke-expression", "iex") or (
                        raw_words and raw_words[0] == "."):
                    state.location_touched = True
                    state.cwd_known = False
                hit = check_segment(segment, lexed, state, ctx, command,
                                    translate_mount=translate_mount, local_env=local_env,
                                    heredoc_bodies=active_heredocs, path_hit=path_hit)
                strictest = _strictest([strictest, hit])

        if seg_sep_ambiguous:
            state.scope_ambiguous = True
            state.invalidate_bindings()
        elif not straight and not (ctx.dialect == "posix" and segment.separator == "|"):
            state.invalidate_bindings()
        state.in_pipeline = segment.separator == "|"
        pipeline_heredocs = active_heredocs if state.in_pipeline else []
        if segment.separator == "||" and state.list_changed_cwd:
            state.pending_or_after_cd = True
        if raw_words or lexed or segment.separator in (";", "\n"):
            if segment.separator in (";", "\n"):
                state.end_statement()
            elif raw_words or lexed:
                state.previous_separator = segment.separator
    return strictest, state


def check_shell(command: str, cwd: Path, cwd_known: bool = True, depth: int = 0, *,
                path_cwd: Path | None = None, subst_depth: int = 0, dialect: str = "posix",
                git_bash: bool = False, repo_env: set[str] | None = None,
                branch_override: dict[str, str] | None = None, home_known: bool = True):
    ctx = ShellContext(
        dialect=dialect,
        git_bash=git_bash,
        shell_depth=depth,
        subst_depth=subst_depth,
        repo_env=set() if repo_env is None else repo_env,
        branch_override={} if branch_override is None else branch_override,
    )
    return _run_check_shell(command, cwd, cwd_known, ctx, path_cwd=path_cwd, home_known=home_known)


def check_file_tool(raw: str, cwd: Path):
    if not raw:
        return None
    path = norm_path(raw, cwd)
    if is_forgery(path):
        return "deny", "Council verdict, gate and approval files are written only by council.py."
    if is_secret(path):
        return "deny", "CLI credential files are never edited by the chairman."
    if is_config(path):
        return "ask", f"Editing {path.name} changes config or governance (Tier 2)."
    return None


def agy_decision(hit: tuple[str, str] | None) -> dict:
    if hit is None:
        return {"decision": "allow"}
    kind, reason = hit
    # Use force_ask for Tier 2 so cached "Always Allow" grants don't skip approval.
    return {"decision": "force_ask" if kind == "ask" else "deny", "reason": reason}


AGY_PATH_KEYS = ("Path", "TargetFile", "AbsolutePath", "file_path", "path")
AGY_WRITE_TOOLS = ("edit_file", "write_file", "multi_edit",
                   "write_to_file", "replace_file_content", "multi_replace_file_content")
AGY_READ_TOOLS = ("read_file", "view_file")


def _agy_extract_paths(args: dict, tool_name: str) -> tuple[list[str] | None, tuple[str, str] | None]:
    present = [args[k] for k in AGY_PATH_KEYS if k in args and args[k] is not None]
    if not present:
        return None, ("ask", f"{tool_name} has no recognised target path; the user approves (Tier 2).")
    paths: list[str] = []
    for val in present:
        if not isinstance(val, str) or not val.strip():
            return None, ("ask", f"{tool_name} has a malformed or empty target path; the user approves (Tier 2).")
        paths.append(val)
    return paths, None


def _strictest(hits: list[tuple[str, str] | None]) -> tuple[str, str] | None:
    out = None
    for h in hits:
        if h and (out is None or (h[0] == "deny" and out[0] != "deny")):
            out = h
    return out


def evaluate(payload: dict):
    cwd = Path(payload.get("cwd") or ".")

    # Antigravity (agy) PreToolUse format: {"toolCall": {"name": ..., "args": {...}}, "cwd": ...}
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        t_name = str(tool_call.get("name") or "")
        raw_args = tool_call.get("args")
        if raw_args is not None and not isinstance(raw_args, dict):
            return ("ask", f"{t_name} has malformed non-object arguments; the user approves (Tier 2).")
        args = raw_args or {}
        if t_name == "run_command":
            raw_cmd = args.get("CommandLine") if "CommandLine" in args else args.get("command")
            if not isinstance(raw_cmd, str) or not raw_cmd.strip():
                return ("ask", "run_command has no recognised command string; the user approves (Tier 2).")
            raw_cwd = args.get("Cwd") if "Cwd" in args else args.get("cwd")
            if raw_cwd is not None and (not isinstance(raw_cwd, str) or not raw_cwd.strip()):
                return ("ask", "run_command has a malformed Cwd; the user approves (Tier 2).")
            cmd_cwd = norm_path(raw_cwd, cwd) if isinstance(raw_cwd, str) else cwd
            dialect = "powershell" if os.name == "nt" else "posix"
            return check_shell(raw_cmd, cmd_cwd, dialect=dialect)
        if t_name in AGY_WRITE_TOOLS:
            paths, err = _agy_extract_paths(args, t_name)
            if err or paths is None:
                return err
            return _strictest([check_file_tool(p, cwd) for p in paths])
        if t_name in AGY_READ_TOOLS:
            paths, err = _agy_extract_paths(args, t_name)
            if err or paths is None:
                return err
            for p in paths:
                if is_secret(norm_path(p, cwd)):
                    return ("deny", "Reading CLI credentials is never delegated.")
        return None

    # Claude Code PreToolUse format: {"tool_name": ..., "tool_input": {...}, "cwd": ...}
    tool = payload.get("tool_name", "")
    tool_input = payload.get("tool_input") or {}
    if tool in ("Bash", "PowerShell"):
        dialect = "posix" if tool == "Bash" else "powershell"
        return check_shell(tool_input.get("command", ""), cwd, dialect=dialect,
                           git_bash=tool == "Bash" and os.name == "nt")
    if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        return check_file_tool(tool_input.get("file_path") or tool_input.get("notebook_path") or "", cwd)
    if tool == "Read" and is_secret(norm_path(tool_input.get("file_path") or "", cwd)):
        return "deny", "Reading CLI credentials is never delegated."
    return None


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read().lstrip("\ufeff"))
    except (json.JSONDecodeError, ValueError):
        return 0
    if not isinstance(payload, dict):
        return 0
    hit = evaluate(payload)
    if isinstance(payload.get("toolCall"), dict):
        print(json.dumps(agy_decision(hit)))
        return 0
    if hit:
        print(json.dumps(decision(*hit)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
