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
import shlex
import subprocess
import sys
from pathlib import Path

MERGE_ASK_LINES = 400
PROTECTED_BRANCHES = {"main", "master"}
OWN_BRANCH_PREFIXES = ("council/", "claude/", "codex/", "agy/", "gemini/")

NEVER_FLAGS = ("danger-full-access", "--dangerously-bypass-approvals-and-sandbox",
               "--dangerously-skip-permissions", "--yolo", "bypasspermissions")
AGENT_CLIS = {"codex", "agy", "claude", "gemini", "ollama"}
CONFIG_NAMES = {"settings.json", "settings.local.json", "hooks.json", "council.config.json",
                "claude.md", "agents.md", "gemini.md", ".gitignore", "package-lock.json",
                "yarn.lock", "pnpm-lock.yaml", "uv.lock", "poetry.lock", "cargo.lock"}
CONFIG_DIRS = {".claude", ".github", ".canto", ".agents", ".agent", ".codex", ".gemini"}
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

# Per-evaluation state: branch switches earlier in a chained command.
_BRANCH_OVERRIDE: dict[str, str] = {}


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
    if (drive and raw == raw.rstrip() and ".." not in raw.split("/")
            and not any(char in raw for char in ":$`*?[")):
        return f"{drive[1]}:/{raw[drive.end():]}"
    return raw


def parts_lower(path: Path) -> list[str]:
    return [x.lower() for x in path.parts]


def is_forgery(path: Path) -> bool:
    name = path.name.lower()
    return name.endswith(".verdict.json") or (
        (name in ("gate.json", "approved.json", "chair.json", "chair.lock") or name.endswith(".oplock"))
        and ".council" in parts_lower(path))


def is_secret(path: Path) -> bool:
    lowered = parts_lower(path)
    name = path.name.lower()
    return (name == "auth.json" and ".codex" in lowered) or name in ("oauth_creds.json",
                                                                       ".credentials.json")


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
            or managed in {(), ("app",), ("app.previous",), ("install.json",)}
            or (name == "config" and lowered[-2:-1] == [".git"]))


def repo_top(cwd: Path) -> Path:
    code, top = git(cwd, "rev-parse", "--show-toplevel")
    return Path(top) if code == 0 and top else cwd


def main_repo(cwd: Path) -> Path:
    """The main checkout, also when cwd is inside a linked worktree."""
    code, common = git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common).parent if code == 0 and common else repo_top(cwd)


def under_council(path: Path, cwd: Path) -> bool:
    council = os.path.normcase(os.path.normpath(str(main_repo(cwd) / ".council")))
    target = os.path.normcase(str(path))
    return target == council or target.startswith(council + os.sep)


# ---------------------------------------------------------------------------
# command splitting
# ---------------------------------------------------------------------------
SEPARATORS = ("&&", "||", "$(", ";", "|", "&", "\n", "(", ")", "{", "}", "`")


def split_segments(command: str) -> tuple[list[str], set[str]]:
    """Split on shell separators outside quotes (a commit message stays one segment)."""
    out, buf, quote, i = [], [], None, 0
    separators = set()
    while i < len(command):
        c = command[i]
        if quote:
            buf.append(c)
            if c == quote:
                quote = None
            i += 1
            continue
        if c in "'\"":
            quote = c
            buf.append(c)
            i += 1
            continue
        # These constructs affect shell scope without splitting the segments we inspect.
        if c == "#" or command.startswith(("<<", "\\\n"), i):
            separators.add(c)
        sep = next((s for s in SEPARATORS if command.startswith(s, i)), None)
        if sep and not (sep == "&" and i > 0 and command[i - 1] in "<>"):  # keep 2>&1 whole
            out.append("".join(buf))
            separators.add(sep)
            buf = []
            i += len(sep)
            continue
        buf.append(c)
        i += 1
    out.append("".join(buf))
    return [s.strip() for s in out if s.strip()], separators


def unbackslash(command: str) -> str:
    """Windows paths use backslashes, which posix shlex would eat. Turn path separators
    into slashes but keep shell escapes (\\" \\' \\$ \\` \\\\)."""
    return re.sub(r"\\(?![\"'$`\\\n])", "/", command)


def split_words(segment: str) -> list[str]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def strip_prefixes(words: list[str]) -> list[str]:
    while words and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0])
                     or words[0].lower() in PREFIX_WORDS):
        words = words[1:]
    return words


def base_name(word: str) -> str:
    name = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return re.sub(r"\.(exe|cmd|bat|ps1)$", "", name)


# ---------------------------------------------------------------------------
# git rules
# ---------------------------------------------------------------------------
def git_parts(words: list[str], cwd: Path):
    """For `git ...` return (cwd, subcommand, args, risky-options) or None."""
    if not words or base_name(words[0]) != "git":
        return None
    i, risky = 1, []
    while i < len(words):
        w = words[i]
        if w == "-C" and i + 1 < len(words):
            target = Path(words[i + 1])
            cwd = target if target.is_absolute() else cwd / target
            i += 2
        elif w == "-c" and i + 1 < len(words):
            if words[i + 1].lower().startswith("alias."):
                risky.append("-c alias.*")
            i += 2
        elif w.startswith(("--git-dir", "--work-tree", "--namespace", "--config-env")):
            risky.append(w.split("=")[0])
            i += 1 if "=" in w else 2
        elif w.startswith("-"):
            i += 1
        else:
            return cwd, w, words[i + 1:], risky
    return None


def current_branch(cwd: Path) -> str:
    key = os.path.normcase(str(repo_top(cwd)))
    if key in _BRANCH_OVERRIDE:
        return _BRANCH_OVERRIDE[key]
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


def check_push(cwd: Path, args: list[str]):
    flags, pos = split_flags(args, {"--repo", "--receive-pack", "--exec", "-o", "--push-option"})
    risky = {"-f", "--force", "--force-with-lease", "--force-if-includes", "--mirror", "--all",
             "--tags", "--delete", "-d", "--prune", "--repo", "--receive-pack", "--exec"}
    if risky.intersection(flags):
        return "ask", "Force, delete, mirror, --all, --tags or --repo pushes need the user's approval (Tier 2)."
    refspecs = pos[1:]
    if not refspecs:
        code, target = git(cwd, "rev-parse", "--abbrev-ref", "@{push}")
        dst = target.split("/", 1)[1] if code == 0 and "/" in target else current_branch(cwd)
        if git(cwd, "config", "--get-regexp", r"^remote\..*\.push$")[0] == 0:
            return "ask", "This repo has remote.*.push refspecs; a bare push may go anywhere (Tier 2)."
        refspecs = [f"{current_branch(cwd)}:{dst}"]
    for spec in refspecs:
        if spec.startswith(("+", ":")):
            return "ask", f"Push refspec {spec} forces or deletes a branch (Tier 2)."
        src, _, dst = spec.partition(":")
        src = src.removeprefix("refs/heads/")
        dst = (dst or src).removeprefix("refs/heads/")
        if src == "HEAD":
            src = current_branch(cwd)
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


def check_git(cwd: Path, sub: str, args: list[str], risky: list[str], command: str, depth: int = 0):
    if risky:
        return "ask", (f"git options {', '.join(risky)} can retarget or redefine the command; "
                       "the user approves (Tier 2).")
    if sub not in GIT_BUILTINS and depth < 3:
        code, expansion = git(cwd, "config", "--get", f"alias.{sub}")
        if code == 0 and expansion:
            if expansion.startswith("!"):
                return "ask", f"`git {sub}` is a shell alias ({expansion}); the user approves (Tier 2)."
            words = split_words(expansion)
            return check_git(cwd, words[0], words[1:] + args, [], command, depth + 1)
    branch = current_branch(cwd)
    real = git(cwd, "rev-parse", "--abbrev-ref", "HEAD")[1]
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
            _BRANCH_OVERRIDE[os.path.normcase(str(repo_top(cwd)))] = new
    if sub == "push":
        return check_push(cwd, args)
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
        return commit_gate(cwd, args, flags, pos, command)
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


def _fingerprint_head(repo: Path) -> str:
    try:
        return _fingerprint_git(repo, "rev-parse", "--verify", "HEAD").strip()
    except subprocess.CalledProcessError as exc:
        # Only a symbolic HEAD whose ref does not exist is unborn. Repository,
        # object and other git errors must propagate rather than use the marker.
        ref = _fingerprint_git(repo, "symbolic-ref", "--quiet", "HEAD").strip()
        if not ref.startswith("refs/heads/"):
            raise exc
        try:
            _fingerprint_git(repo, "show-ref", "--verify", "--quiet", ref)
        except subprocess.CalledProcessError as missing:
            if missing.returncode == 1:
                return "unborn HEAD"
            raise
        raise exc


def _staged_fingerprint(head: str, staged: str) -> str:
    return hashlib.sha256((head + "\0" + staged).encode("utf-8")).hexdigest()


def staged_fingerprint(repo: Path) -> str:
    head = _fingerprint_head(repo)
    staged = _fingerprint_git(repo, "diff", "--cached", "--binary")
    return _staged_fingerprint(head, staged)


def commit_gate(cwd: Path, args, flags, pos, command: str):
    try:
        # The permissive repo helpers fall back to cwd on errors. Here that could
        # hide an enforcement marker in a parent checkout or the main worktree.
        top = Path(_fingerprint_git(cwd, "rev-parse", "--show-toplevel").strip())
        common = Path(_fingerprint_git(cwd, "rev-parse", "--path-format=absolute",
                                       "--git-common-dir").strip())
    except (OSError, subprocess.SubprocessError):
        return "deny", "Council gate: cannot locate repository state. Re-run /council review."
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
        fingerprint = staged_fingerprint(top)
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
    targets = [norm_path(m, cwd) for m in re.findall(r"(?<![0-9&])>>?\s*([^\s|;&<>]+)", segment)]
    head = base_name(words[0]) if words else ""
    if head in WRITE_VERBS or head in DELETE_VERBS or (head == "sed" and any(
            w.startswith("-i") or w == "--in-place" for w in words)):
        targets += [norm_path(w, cwd) for w in words[1:] if not is_switch(w)]
    return targets


def check_segment(segment: str, cwd: Path, command: str, depth: int = 0, *, git_bash: bool = False):
    raw_words = split_words(segment)
    skip = (any(w == "COUNCIL_SKIP=1" for w in raw_words[:3])
            or re.search(r"\$env:COUNCIL_SKIP\s*=", command, re.I) is not None)
    words = strip_prefixes(raw_words)
    if not words:
        return None
    head = base_name(words[0])
    lowered = [w.lower() for w in words]

    # nested shells: bash -c "...", pwsh -Command "...", cmd /c ...
    if head in SHELLS and depth < 3:
        for i, w in enumerate(lowered):
            if w in ("-c", "-command", "/c", "/k") and i + 1 < len(words):
                return check_shell(" ".join(words[i + 1:]), cwd, depth + 1,
                                   git_bash=git_bash and head in ("bash", "sh"))

    if head in AGENT_CLIS or (head.startswith("python") and any("council.py" in w for w in lowered)):
        for w in lowered:
            if any(flag in w for flag in NEVER_FLAGS):
                return "deny", "Sandbox-bypass flags remove the members' fence; the policy never allows them."
    if head in ("py", "council.py") or head.startswith("python"):
        for word, action in zip(lowered, lowered[1:]):
            if base_name(word) == "council.py" and action in ("install", "update", "uninstall"):
                return "ask", "Changing the user's Council installation needs approval (Tier 2)."
        for i, word in enumerate(lowered):
            if base_name(word) == "council.py" and lowered[i + 1:i + 2] == ["chair"] \
                    and lowered[i + 2:i + 3] in (["offer"], ["accept"], ["cancel"]):
                return "ask", "Transferring the council chair needs the user's confirmation (Tier 2)."

    for w in words[1:]:
        if not w.startswith("-") and is_secret(norm_path(w, cwd)):
            return "deny", "Reading or copying CLI credentials is never delegated."

    for target in write_targets(segment, words, cwd):
        if is_forgery(target):
            return "deny", "Council verdict, gate and approval files are written only by council.py."
        if is_secret(target):
            return "deny", "CLI credential files are never touched by the chairman."
        if is_config(target):
            return "ask", f"Writing {target.name} changes config or governance (Tier 2)."

    parts = git_parts(words, cwd)
    if parts:
        return check_git(*parts, "COUNCIL_SKIP=1" if skip else "")
    if head == "gh":
        return check_gh(words)
    if is_install(words):
        return "ask", "Adding, removing or upgrading dependencies needs the user's approval (Tier 2)."
    if head in DELETE_VERBS and any(w.lower() in ("/s", "--recursive") or w.lower().startswith("-rec")
                                    or (re.match(r"^-[a-zA-Z]*[rR]", w) is not None) for w in words[1:]):
        targets = [w for w in words[1:] if not is_switch(w)]
        if not targets or any(not under_council(norm_path(t, cwd), cwd) for t in targets):
            return "ask", "Recursive deletes outside .council/ need the user's approval (Tier 2)."
    return None


CD_WORDS = {"cd", "chdir", "set-location", "sl", "pushd", "push-location"}
BASH_SCOPED_COMMANDS = {"if", "then", "else", "elif", "fi", "for", "while", "until",
                        "do", "done", "case", "select", "pushd", "popd", "!"}


def check_shell(command: str, cwd: Path, depth: int = 0, *, git_bash: bool = False):
    text = unbackslash(command)
    segments, separators = split_segments(text)
    parsed = []
    for segment in segments:
        raw_words = split_words(segment)
        words = strip_prefixes(raw_words)
        head = base_name(words[0]) if words else ""
        parsed.append((segment, raw_words, head, words[1:]))

    # Scoped commands or implicit directory changes can make the checkout ambiguous.
    translate_cd = (git_bash and separators <= {"&&", ";", "\n"}
                    and not any(head in BASH_SCOPED_COMMANDS or (head == "cd" and all(a.startswith("-") for a in args))
                                for _, _, head, args in parsed))
    mixed_lists = "&&" in separators and bool(separators & {";", "\n"})
    strictest = None
    for index, (segment, raw_words, head, args) in enumerate(parsed):
        if head in CD_WORDS:
            dest = [w for w in args if not w.startswith("-")]
            if dest:
                target = dest[0]
                if (translate_cd and (index == 0 or not mixed_lists)
                        and raw_words in (["cd", target], ["cd", "--", target])):
                    target = git_bash_cd_path(target)
                cwd = norm_path(target, cwd)  # later segments run there
            continue
        hit = check_segment(segment, cwd, command, depth, git_bash=git_bash)
        if hit and (strictest is None or (hit[0] == "deny" and strictest[0] != "deny")):
            strictest = hit
    return strictest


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
    _BRANCH_OVERRIDE.clear()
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
            return check_shell(raw_cmd, cmd_cwd)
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
        return check_shell(tool_input.get("command", ""), cwd, git_bash=tool == "Bash" and os.name == "nt")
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
