"""Validation and execution for the restricted pi chair's typed tools."""
from __future__ import annotations

import codecs
import contextlib
import functools
import json
import ntpath
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

if sys.flags.isolated:
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import policy_gate

BYTE_CAP = 256 * 1024
LINE_CAP = 2000
SCAN_CAP = 16 * 1024 * 1024
INPUT_CAP = 2 * 1024 * 1024
NON_TEXT = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
CANCELLED = threading.Event()
TERMINATED = False
BRANCH = re.compile(r"council/[A-Za-z0-9_][A-Za-z0-9_./-]*", re.ASCII)
PROTECTED_NAMES = {"chair.json", "chair.lock", "gate.json", "approved.json"}
PROTECTED_SUFFIXES = (".verdict.json", ".task.json", ".meta.json", ".oplock")


class Refused(ValueError):
    """A tool request failed validation."""


def required(condition, reason: str) -> None:
    if not condition:
        raise Refused(reason)


def check_cancelled() -> None:
    required(not TERMINATED and not CANCELLED.is_set(), "Council tool cancelled.")


def real(path: Path) -> Path:
    return Path(os.path.realpath(path, strict=True))


def within(path: Path, parent: Path) -> bool:
    """Compare path components with the host's real-path casing rules."""
    try:
        p, base = (os.path.normcase(os.fspath(item)) for item in (path, parent))
        return os.path.commonpath((p, base)) == base
    except ValueError:
        return False


def path_spelling(value: str) -> str:
    """Refuse device, UNC, drive-relative, and Win32 alias spellings before lookup."""
    required(value and not any(ord(ch) < 32 for ch in value), "Invalid path.")
    portable = value.replace("\\", "/")
    drive, tail = ntpath.splitdrive(portable)
    required(not portable.startswith("//") and not (portable.startswith("/") and os.name == "nt"
                 and not drive), "UNC, device and drive-root-relative paths are refused.")
    if drive:
        required(os.name == "nt" and re.fullmatch(r"[A-Za-z]:", drive) and tail.startswith("/"),
                 "Drive-relative paths are refused.")
    for part in tail.split("/"):
        if part not in {"", ".", ".."}:
            reserved = re.fullmatch(r"(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])",
                                    part.partition(".")[0].rstrip(" "), re.IGNORECASE)
            required(not reserved and not part.endswith((".", " ")) and ":" not in part
                     and not set(part).intersection('<>"|?*'), "Invalid or aliased path component.")
    return portable


def forbidden_read(path: Path) -> bool:
    return (any(part.lower() == ".git" for part in path.parts) or policy_gate.is_secret(path)
            or path.name.lower().startswith(".env")
            or (path.name.lower() == "models.json" and ".pi" in map(str.lower, path.parts)))


def plain_entry(path: Path, missing: bool = False) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing:
            return None
        raise
    required(not stat.S_ISLNK(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & 0x400),
             "Symbolic links and reparse points are refused.")
    return info


def checked_path(root: Path, raw: str, *, missing: bool = False) -> Path:
    path = Path(path_spelling(raw))
    path = Path(os.path.abspath(root / path))
    required(within(path, root), "Path must stay in the checkout.")
    # Start from the canonical root. Refuse links even when they point back into it.
    candidate = root
    for part in path.relative_to(root).parts:
        candidate /= part
        required(not forbidden_read(candidate), "Git metadata and secret paths are refused.")
        info = plain_entry(candidate, missing)
        if info is not None:
            resolved = real(candidate)
            required(within(resolved, root) and not forbidden_read(resolved), "Unsafe resolved path.")
            candidate = resolved
    return candidate


def regular(path: Path) -> os.stat_result:
    info = plain_entry(path)
    required(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Expected a regular, single-link file.")
    return info


def decode_text(data: bytes, *, first: bool = False, clipped: bool = False) -> str:
    required(not NON_TEXT.search(data), "Only text files are supported.")
    encoding = "utf-8-sig" if first else "utf-8"
    try:
        if clipped:
            return codecs.getincrementaldecoder(encoding)().decode(data, final=False)
        return data.decode(encoding)
    except UnicodeDecodeError as exc:
        raise Refused("Only UTF-8 text files are supported.") from exc


def read_text(path: Path, offset: int, limit: int) -> str:
    info = regular(path)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        required(os.path.samestat(info, os.fstat(stream.fileno())) and real(path) == path,
                 "File changed while it was being opened.")
        scanned = 0
        for line in range(offset):
            data = stream.readline(SCAN_CAP - scanned + 1)
            if not data:
                return ""
            scanned += len(data)
            required(scanned <= SCAN_CAP, "Offset exceeds the 16 MB scan limit.")
            decode_text(data, first=line == 0)

        selected = []
        remaining = BYTE_CAP
        for line in range(offset, offset + limit):
            data = stream.readline(remaining + 1)
            if not data:
                return "".join(selected)
            if len(data) > remaining:
                if not selected:
                    text = decode_text(data[:remaining], first=line == 0, clipped=True)
                    return f"{text}\n[Line clipped. Next offset: {line + 1}]"
                return "".join(selected) + f"\n[Output truncated. Next offset: {line}]"
            selected.append(decode_text(data, first=line == 0))
            remaining -= len(data)
        more = stream.peek(1)
    return "".join(selected) + (f"\n[Output truncated. Next offset: {offset + limit}]" if more else "")


def list_names(path: Path) -> str:
    info = plain_entry(path)
    names = []
    byte_count = 0
    truncated = False
    with os.scandir(path) as entries:
        for entry in entries:
            if forbidden_read(Path(entry.path)) or entry.is_symlink():
                continue
            name = entry.name.replace("\r", "\\r").replace("\n", "\\n")
            byte_count += len(name.encode("utf-8")) + 1
            if len(names) == LINE_CAP or byte_count > BYTE_CAP:
                truncated = True
                break
            names.append(name)
    required(os.path.samestat(info, plain_entry(path)) and real(path) == path, "Directory changed during listing.")
    return "\n".join(sorted(names) + (["[Output truncated]"] if truncated else []))


def write_markdown(root: Path, path: Path, content: str) -> str:
    parent = root
    for part in path.parent.relative_to(root).parts:
        parent /= part
        parent.mkdir(exist_ok=True)
        checked_path(root, str(parent))
    if path.exists():
        regular(path)
    fd, staging = tempfile.mkstemp(prefix=".pi-", suffix=".md", dir=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content.encode("utf-8"))
        required(checked_path(root, str(path), missing=True) == path, "Write path changed.")
        os.replace(staging, path)
    finally:
        Path(staging).unlink(missing_ok=True)
    return f"Wrote {path.relative_to(root).as_posix()}"


@contextlib.contextmanager
def windows_job():
    """Keep descendants in a Windows Job even when they outlive their parent."""
    import ctypes
    from ctypes import wintypes as win

    class BasicLimits(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                    ("flags", win.DWORD), ("min_working_set", ctypes.c_size_t),
                    ("max_working_set", ctypes.c_size_t), ("process_limit", win.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", win.DWORD), ("scheduling", win.DWORD)]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("basic", BasicLimits), ("io", ctypes.c_uint64 * 6),
                    ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                    ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, win.LPCWSTR)
    kernel.CreateJobObjectW.restype = win.HANDLE
    kernel.SetInformationJobObject.argtypes = (win.HANDLE, ctypes.c_int, ctypes.c_void_p, win.DWORD)
    kernel.AssignProcessToJobObject.argtypes = (win.HANDLE, win.HANDLE)
    kernel.CloseHandle.argtypes = (win.HANDLE,)
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())

    def assign(process):
        if not kernel.AssignProcessToJobObject(job, int(process._handle)):
            raise ctypes.WinError(ctypes.get_last_error())

    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())  # JobObjectExtendedLimitInformation
        yield assign
    finally:
        kernel.CloseHandle(job)


WINDOWS_JOB_WORKER = (
    "import subprocess, sys\n"
    "if sys.stdin.buffer.read(1) != b'1': sys.exit(1)\n"
    "sys.exit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL, shell=False))\n"
)


@contextlib.contextmanager
def command_process(argv: list[str], cwd: Path, env: dict[str, str] | None, stderr: int):
    if os.name == "nt":
        # The worker cannot spawn the command until it belongs to the job. Closing
        # the job (including on abrupt helper exit) also kills orphaned descendants.
        child = None
        try:
            with windows_job() as assign:
                child = subprocess.Popen([sys.executable, "-I", "-X", "utf8", "-c", WINDOWS_JOB_WORKER, *argv],
                                         cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=stderr, shell=False)
                with child.stdin as ready:
                    try:
                        assign(child)
                        check_cancelled()
                        ready.write(b"1")
                    except BaseException:
                        child.stdout.close()
                        raise
                yield child
        finally:
            if child is not None:
                child.wait(timeout=2)
        return

    child = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=stderr, shell=False, start_new_session=True)
    try:
        yield child
    except BaseException:
        if child.poll() is None:
            # Council handles SIGTERM and in turn cleans up its own member sessions.
            with contextlib.suppress(ProcessLookupError):
                child.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=0.5)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait(timeout=2)
        raise


def run_process(argv: list[str], cwd: Path, timeout: int, env: dict[str, str] | None = None,
                cap: int = BYTE_CAP, *, stderr: int = subprocess.STDOUT) -> tuple[int, bytes, bool]:
    """Drain output within the cap and reap the command tree on timeout or cancellation."""
    deadline = time.monotonic() + timeout
    data = bytearray()
    errors = []
    finished = threading.Event()

    def drain(pipe):
        try:
            with pipe:
                while chunk := pipe.read1(8192):
                    data.extend(chunk[:max(0, cap + 1 - len(data))])
        except OSError as exc:
            errors.append(exc)
        finally:
            finished.set()

    check_cancelled()
    with command_process(argv, cwd, env, stderr) as child:
        threading.Thread(target=drain, args=(child.stdout,), daemon=True).start()
        while True:
            check_cancelled()
            status = child.poll()
            if status is not None and finished.is_set():
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv[0], timeout)
            if finished.is_set():
                CANCELLED.wait(min(0.1, remaining))
            else:
                finished.wait(min(0.1, remaining))
        if errors:
            raise errors[0]
        return status, bytes(data[:cap]), len(data) > cap


GIT_OVERRIDES = {
    "core.fsmonitor": "false",
    "core.hooksPath": os.devnull,
    "core.untrackedCache": "false",
    "format.pretty": "medium",
    "submodule.recurse": "false",
    "maintenance.auto": "false",
    "gc.auto": "0",
    "commit.gpgSign": "false",
    "merge.gpgSign": "false",
    "merge.autoStash": "false",
    "merge.verifySignatures": "false",
    "rerere.enabled": "false",
    "core.splitIndex": "false",
}
SAFE_GIT_KEYS = {"core.autocrlf", "core.eol", "core.safecrlf", "core.longpaths", "core.symlinks", "safe.directory"}
IDENTITY_KEYS = {"user.name", "user.email"}
CONFIG_PATTERN = "^(" + "|".join(re.escape(key) for key in sorted(SAFE_GIT_KEYS | IDENTITY_KEYS)) + ")$"


def absolute_path_entries() -> list[str]:
    return [entry for entry in os.get_exec_path() if os.path.isabs(entry)]


def executable(name: str) -> str:
    # Exclude implicit current-directory lookup and PATH entries relative to the checkout.
    if os.name == "nt" and not Path(name).suffix:
        name += ".exe"
    for entry in absolute_path_entries():
        found = shutil.which(str(Path(entry) / name))
        if found:
            return str(real(Path(found)))
    raise Refused(f"Executable unavailable: {name}")


def git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_PAGER="cat",
               GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1",
               PATH=os.pathsep.join(absolute_path_entries()), NoDefaultCurrentDirectoryInExePath="1")
    return env


@functools.lru_cache(maxsize=4)
def user_git_settings(git: str, home: Path, xdg: Path) -> tuple[tuple[str, str], ...]:
    # The CLI is one process per check/run. Read only fixed keys from system and
    # global files in precedence order, with all includes disabled.
    env = git_env()
    env.pop("GIT_CONFIG_NOSYSTEM")
    env.pop("GIT_CONFIG_GLOBAL")
    # Disable repository discovery even if the user's home is a checkout.
    env.update(GIT_DIR=os.devnull, HOME=str(home), XDG_CONFIG_HOME=str(xdg))
    status, data, truncated = run_process(
        [git, "config", "--no-includes", "--show-scope", "--null", "--get-regexp", CONFIG_PATTERN],
        home, 10, env, cap=64 * 1024, stderr=subprocess.DEVNULL)
    if status == 1 and not data and not truncated:
        return ()  # No matching keys, including when the optional files are absent.
    required(status == 0 and not truncated and data.endswith(b"\0"), "Could not read safe Git preferences.")
    records = data[:-1].decode("utf-8").split("\0")
    required(len(records) % 2 == 0, "Invalid Git preference records.")
    settings = []
    for scope, record in zip(records[::2], records[1::2]):
        key, separator, value = record.partition("\n")
        if (scope in {"system", "global"} and key in SAFE_GIT_KEYS) or (scope == "global" and key in IDENTITY_KEYS):
            settings.append((key, value if separator else "true"))
    return tuple(settings)


def git_settings(git: str, *, identity: bool = False) -> list[tuple[str, str]]:
    home = Path(os.environ.get("HOME") or Path.home())
    if not home.is_absolute() or not home.is_dir():
        home = Path.home()
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    if not xdg.is_absolute():
        xdg = home / ".config"
    settings = [(key, value) for key, value in user_git_settings(git, home, xdg)
                if key in SAFE_GIT_KEYS or (identity and not any(ord(ch) < 32 for ch in value))]
    return settings + list(GIT_OVERRIDES.items())


def council_env() -> dict[str, str]:
    env = dict(git_env(), COUNCIL_PI_RESTRICTED="1", PI_CODING_AGENT="1",
               COUNCIL_CHAIRMAN="pi", COUNCIL_PI_GIT=executable("git"))
    # Council's own Git subprocesses inherit the same fixed configuration as the tool.
    settings = git_settings(env["COUNCIL_PI_GIT"])
    env["GIT_CONFIG_COUNT"] = str(len(settings))
    for i, (key, value) in enumerate(settings):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


def git_command(args: list[str], *, identity: bool = False, display: bool = False) -> list[str]:
    command = [executable("git"), "--no-pager"]
    for key, value in git_settings(command[0], identity=identity):
        command += ["-c", f"{key}={value}"]
    if display:
        command += ["-c", "core.quotePath=false"]
    return command + args


def git_query(cwd: Path, *args: str, cap: int = BYTE_CAP) -> str:
    status, data, truncated = run_process(git_command(list(args)), cwd, 15, git_env(), cap=cap)
    required(status == 0 and not truncated, "Git could not verify the checkout, refs or configuration.")
    return data.decode("utf-8")


def gate_git(cwd: Path, *args: str) -> str:
    if args[0] == "diff":
        args += ("--no-ext-diff", "--no-textconv")
    argv = git_command(list(args))
    status, data, truncated = run_process(argv, cwd, 20, git_env(), cap=64 * 1024 * 1024,
                                          stderr=subprocess.DEVNULL)
    if status or truncated:
        raise subprocess.CalledProcessError(status or 128, argv)
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def audit_git(cwd: Path) -> None:
    # Hooks and fixed behavior are overridden above. Local config can still provide commands,
    # redirect repository IO or introduce other config files. Refuse those keys before Git uses them.
    def records(scope):
        return git_query(cwd, "config", scope, "--no-includes", "--null", "--list").rstrip("\0").split("\0")

    entries = records("--local")
    if any(record.partition("\n")[0].lower() == "extensions.worktreeconfig" for record in entries):
        entries += records("--worktree")
    overrides = {name.lower() for name in GIT_OVERRIDES} | {"extensions.worktreeconfig"}
    for record in entries:
        key = record.partition("\n")[0].lower()
        if key in overrides:
            continue
        required(not key.startswith(("include.", "includeif.", "filter.", "merge.", "alias.",
                                      "fsmonitor.", "trace2.", "gpg.", "pretty.", "extensions."))
                 and not (key.startswith("branch.") and key.endswith(".mergeoptions"))
                 and not (key.startswith("diff.") and key.endswith((".command", ".textconv")))
                 and key not in {"core.worktree", "core.attributesfile", "core.excludesfile",
                                 "core.sshcommand", "core.alternaterefscommand",
                                 "core.alternaterefsprefixes", "core.editor", "sequence.editor", "diff.external"},
                 f"Unsafe Git configuration key: {key}")


def checkout(cwd: str) -> Path:
    current = real(Path(path_spelling(cwd)))
    required(current.is_dir(), "Expected a checkout directory.")
    top = real(Path(git_query(current, "rev-parse", "--show-toplevel").rstrip("\r\n")))
    common = real(Path(git_query(current, "rev-parse", "--path-format=absolute",
                                "--git-common-dir").rstrip("\r\n")))
    required(common.name.lower() == ".git" and real(common.parent / ".git") == common
             and stat.S_ISDIR(plain_entry(common).st_mode), "Expected the main checkout's Git metadata.")
    if top != common.parent:
        require_registration(common.parent, top)
    return common.parent


def require_registration(root: Path, path: Path) -> list[str]:
    required(path.is_dir(), "Expected a Git worktree directory.")
    records = git_query(root, "worktree", "list", "--porcelain", "-z")
    for record in records.split("\0\0"):
        fields = record.split("\0")
        registered = fields[0].removeprefix("worktree ")
        if os.path.normcase(registered.replace("/", os.sep)) == os.path.normcase(str(path)):
            return fields
    raise Refused("Worktree is not registered with the checkout.")


def worktree(root: Path, raw: str) -> tuple[Path, str]:
    path = checked_path(root, raw)
    base = root / ".council" / "worktrees"
    required(path != base and within(path, base), "Expected a Council worktree.")
    fields = require_registration(root, path)
    branch = next((f.removeprefix("branch refs/heads/") for f in fields if f.startswith("branch refs/heads/")), "")
    live_branch = git_query(path, "symbolic-ref", "--quiet", "HEAD").rstrip("\r\n")
    required(BRANCH.fullmatch(branch) and live_branch == f"refs/heads/{branch}",
             "Worktree must be on a council/* branch.")
    required(checkout(str(path)) == root, "Worktree Git metadata does not match this checkout.")
    return path, branch


GIT_FLAGS = {
    "status": {"--short", "-s", "--branch", "-b", "-sb", "-bs", "--porcelain", "--porcelain=v1",
               "--porcelain=v2", "--untracked-files=no", "--untracked-files=normal",
               "--untracked-files=all", "--ignored"},
    "diff": {"--cached", "--staged", "--stat", "--name-only", "--name-status", "--numstat",
             "--shortstat", "--patch", "-p", "--check", "--no-renames", "--find-renames",
             "--word-diff", "--color=never", "--quiet", "--exit-code", "--no-color"},
    "log": {"--oneline", "--graph", "--decorate", "--all", "--stat", "--name-only", "--name-status",
            "--numstat", "--shortstat",
            "--patch", "-p", "--no-patch", "--first-parent", "--reverse", "--no-color"},
    "show": {"--oneline", "--stat", "--name-only", "--name-status", "--patch", "-p", "--no-patch", "-s",
             "--summary", "--no-color"},
    "rev-parse": {"--verify", "--quiet", "-q", "--short", "--abbrev-ref", "--symbolic",
                  "--symbolic-full-name", "--show-toplevel", "--is-inside-work-tree",
                  "--show-prefix", "--show-object-format"},
    "ls-files": {"--cached", "-c", "--modified", "-m", "--others", "--exclude-standard",
                 "--stage", "-s", "--deleted", "-d", "--unmerged", "-u", "--full-name"},
    "merge-base": {"--is-ancestor", "--all", "--octopus", "--independent"},
}
GIT_DENIED = {"-c", "-o", "--exec-path", "--output", "--git-dir", "--work-tree", "--ext-diff", "--textconv"}
DIFF_TOOLS = {"diff", "show", "log"}
GIT_SIZED_FLAGS = {"-n": "--max-count", "--max-count": "--max-count", "-U": "--unified", "--unified": "--unified"}
LOG_DIFF_FLAGS = {"-p", "--patch", "--stat", "--name-only", "--name-status", "--numstat", "--shortstat"}
SECRET_PATHSPECS = [
    ":(top,icase,exclude,glob)**/" + pattern
    for pattern in (".env*", "oauth_creds.json", ".credentials.json", ".codex/**/auth.json",
                    ".pi/**/auth.json", ".pi/**/mcp-auth.json", ".pi/**/models.json", ".git/**")
]


def read_git(root: Path, args: list[str]) -> tuple[Path, list[str]]:
    cwd = root
    if args[:1] == ["-C"]:
        required(len(args) > 2, "Expected -C <checkout path> followed by a Git command.")
        cwd = checked_path(root, args[1])
        args = args[2:]
        if cwd != root:
            base = root / ".council" / "worktrees"
            required(cwd != base and within(cwd, base) and cwd.is_dir(), "Unsafe Git working directory.")
            # Nested repositories and unregistered worktrees cannot supply their own Git config.
            top = real(Path(git_query(cwd, "rev-parse", "--show-toplevel").rstrip("\r\n")))
            if top != root:
                required(top != base and within(top, base), "Git -C must belong to a Council worktree.")
                require_registration(root, top)
            required(checkout(str(cwd)) == root, "Git worktree metadata does not match this checkout.")
    name, *tail = args
    if name == "branch":
        required(tail in ([], ["--list"], ["-a"], ["-v"], ["--show-current"]),
                 "Only Git branch listing is allowed.")
    elif name == "worktree":
        required(tail == ["list"], "Only Git worktree list is allowed.")
    else:
        required(name in GIT_FLAGS, "Git subcommand is not read-only or allowlisted.")
        return cwd, validated_git_args(root, cwd, name, tail)
    return cwd, [name, *tail]


def validated_git_args(root: Path, cwd: Path, name: str, args: list[str]) -> list[str]:
    flags, revisions, paths = [], [], []
    after_separator = False
    remaining = iter(args)
    for arg in remaining:
        if arg.startswith("-") and arg != "--":
            flag = arg.partition("=")[0]
            required(not after_separator and flag not in GIT_DENIED and not arg.startswith("-o"),
                     f"Git option is refused: {arg}")
            if name in DIFF_TOOLS and arg in GIT_SIZED_FLAGS:
                arg = f"{GIT_SIZED_FLAGS[arg]}={next(remaining, '')}"
            if name in {"log", "show"} and arg in {"--format", "--pretty"}:
                value = next(remaining, "")
                required(value and not value.startswith("-"), f"{arg} needs a format value.")
                arg = f"{arg}={value}"
            count_flag = name in DIFF_TOOLS and re.fullmatch(r"(?:-\d+|-n\d+|-U\d+|--max-count=\d+|--unified=\d+)", arg)
            format_flag = name in {"log", "show"} and arg.startswith(("--format=", "--pretty="))
            required(arg in GIT_FLAGS[name] or count_flag or format_flag, f"Git option is refused: {arg}")
            required(not format_flag or not re.search(r"%[+ -]?G", arg),
                     "Git signature format placeholders are refused.")
            flags.append(arg)
        elif arg == "--":
            required(not after_separator, "Duplicate Git path separator.")
            after_separator = True
        elif after_separator or name in {"status", "ls-files"}:
            path = checked_path(root, str(cwd / path_spelling(arg)), missing=True)
            required(within(path, cwd), "Git pathspec must stay under the selected directory.")
            paths.append(path.relative_to(cwd).as_posix())
        else:
            required(re.fullmatch(r"[A-Za-z0-9@_./{}^~+-]+", arg) and not arg.startswith(("/", "\\")),
                     "Unsafe Git revision. Put literal paths after --.")
            if name in DIFF_TOOLS:
                # Resolve revisions before adding '--' so Git cannot interpret them as filenames
                # or enter its implicit no-index mode. This also rules out direct blob reads.
                commits = arg.split("...") if "..." in arg else arg.split("..")
                required(all(commit and not commit.startswith("-") for commit in commits),
                         "Expected a commit or a commit range.")
                for commit in commits:
                    git_query(cwd, "rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}")
            revisions.append(arg)
    if name in DIFF_TOOLS:
        flags.extend(("--no-ext-diff", "--no-textconv", "--ignore-submodules=all", "--no-notes",
                      "--no-show-signature"))
        diff_output = any(flag in LOG_DIFF_FLAGS or flag.startswith(("-U", "--unified=")) for flag in flags)
        if name != "log" or paths or diff_output:
            if name == "log" and not paths:
                flags.extend(("--full-history", "--sparse"))
            return [name, *flags, *revisions, "--", *paths, *SECRET_PATHSPECS]
    if name == "status":
        flags.append("--ignore-submodules=all")
    return [name, *flags, *revisions, *(["--", *paths] if paths or after_separator else [])]


CONSENT = {"--user-confirmed", "--accept-drift", "--workers-stopped", "--acknowledge",
           "--ignore-quota", "--ignore-auth", "--clear-cooldown"}
TRANSFERS = {"offer", "accept", "cancel", "takeover"}
COUNCIL_COMMANDS = {"check", "ask", "consult", "review", "gate", "task", "cleanup", "chair"}
CHAIR_COMMANDS = {"init", "status", "candidates", "checkpoint", "reconcile", "resume", "dispatch", "report"}
COUNCIL_VALUES = {"--chairman", "--member", "--brief", "--workspace", "--backlog", "--dir", "--task-id",
                  "--tier", "--model", "--effort", "--timeout", "--author", "--require", "--base",
                  "--epoch", "--generation", "--block", "--votes", "--reviewers", "--phase", "--next",
                  "--op", "--note", "--acknowledge", "--supersede", "--reason", "--minutes",
                  "--clear-cooldown"}
COUNCIL_SWITCHES = (CONSENT - COUNCIL_VALUES) | {"--json", "--continue", "--discard", "--no-quota",
                                              "--chair-review", "--help", "-h"}


def council_args(root: Path, args: list[str]) -> tuple[list[str], str]:
    cmd, *tail = args
    required(cmd in COUNCIL_COMMANDS, "Council command refused. Run it in your own terminal.")
    actual = [cmd]
    if cmd == "chair":
        if tail[:1] != ["--help"] and tail[:1] != ["-h"]:
            required(tail and tail[0] not in TRANSFERS, "Run chair transfers in your own terminal.")
            required(tail[0] in CHAIR_COMMANDS, "Chair command refused. Run it in your own terminal.")
            actual.append(tail.pop(0))
    approvals = []
    run_dirs = set()
    i = 0
    while i < len(tail):
        key, eq, value = tail[i].partition("=")
        i += 1
        required(key in COUNCIL_VALUES or key in COUNCIL_SWITCHES,
                 f"Unknown Council option {key}; use exact option names.")
        if key in CONSENT:
            approvals.append(key)
        if key in COUNCIL_SWITCHES:
            required(not eq, f"{key} does not take a value.")
            actual.append(key)
            continue
        if not eq:
            required(i < len(tail) and not tail[i].startswith("-"), f"{key} needs a value.")
            value = tail[i]
            i += 1
        if key in {"--brief", "--dir", "--workspace", "--backlog"}:
            path = checked_path(root, value, missing=key == "--dir")
            if key == "--workspace":
                if path != root:
                    worktree(root, str(path))
                audit_git(path)
            elif key == "--backlog":
                regular(path)
            else:
                run_dir = path if key == "--dir" else path.parent
                runs = root / ".council" / "runs"
                required(run_dir != runs and within(run_dir, runs), "Council output must stay in .council/runs.")
                run_dirs.add(run_dir)
                if key == "--brief":
                    regular(path)
            value = str(path)
        elif key == "--base":
            required(re.fullmatch(r"[A-Za-z0-9_@][A-Za-z0-9_@./^~{}+-]*", value), "Unsafe Council base ref.")
        elif key == "--chairman":
            required(value.lower() in {"pi", "auto"}, "This session can only act as the pi chair.")
        actual.append(f"{key}={value}")
    for directory in run_dirs:
        if directory.exists():
            for path in directory.iterdir():
                info = plain_entry(path)
                if not stat.S_ISDIR(info.st_mode):
                    regular(path)
    return actual, ", ".join(sorted(set(approvals)))


def string(value) -> bool:
    return isinstance(value, str) and "\0" not in value


def strings(value) -> bool:
    return isinstance(value, list) and 0 < len(value) <= 128 and all(string(v) and len(v) <= 8192 for v in value)


def natural(value) -> bool:
    return type(value) is int and 0 <= value <= SCAN_CAP


PARAMS = {
    "council": ({"args": strings}, {}),
    "git": ({"args": strings}, {}),
    "git_commit": ({"worktree": string, "message": string}, {}),
    "git_merge": ({"branch": string}, {}),
    "read_file": ({"path": string}, {"offset": natural, "limit": natural}),
    "list_files": ({}, {"path": string}),
    "write_file": ({"path": string, "content": string}, {}),
    "run_tests": ({"worktree": string, "command": string}, {}),
}


def split_test_argv(command: str, cwd: Path) -> list[str]:
    # Match Council's test argv parsing and refuse Windows batch scripts, which the OS can
    # send through cmd.exe even when subprocess shell=False.
    required(command.isprintable(), "Use a single printable test command.")
    args = shlex.split(command, posix=os.name != "nt")
    if os.name == "nt":
        args = [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"') else p for p in args]
    required(args, "Expected a test command.")
    if os.name == "nt":
        name = Path(path_spelling(args[0]))
        if name.is_absolute() or "/" in args[0] or "\\" in args[0]:
            args[0] = str(real(cwd / name))
            required(Path(args[0]).is_file(), "Expected a native test executable.")
        else:
            args[0] = executable(args[0])
        required(Path(args[0]).suffix.lower() in {".exe", ".com"}, "Use a native test executable.")
    return args


def prepare(tool: str, root: Path, params: dict):
    """Return a decision and a callable using only validated, canonical arguments."""
    if tool == "council":
        args, consent = council_args(root, params["args"])
        audit_git(root)
        python, script = (os.environ.get(key) for key in ("COUNCIL_PYTHON", "COUNCIL_SCRIPT"))
        required(python and script and Path(python).is_absolute() and Path(script).is_absolute()
                 and Path(python).is_file() and Path(script).is_file(), "Missing trusted Council launcher paths.")
        env = council_env()
        argv = [python, "-I", "-X", "utf8", script, *args]
        return consent and f"Approve Council flags {consent}?\n{json.dumps(args, ensure_ascii=False)}", (
            lambda: process_result(argv, root, 3600, env))
    if tool in {"git", "git_commit", "git_merge", "run_tests"}:
        return prepare_process(tool, root, params)
    raw = params.get("path", ".")
    if tool == "read_file":
        raw = raw.removeprefix("@")
    path = checked_path(root, raw, missing=tool == "write_file")
    if tool == "read_file":
        offset, limit = params.get("offset", 0), min(params.get("limit", LINE_CAP), LINE_CAP)
        required(limit > 0, "Limit must be positive.")
        contents = read_text(path, offset, limit)
        return "", lambda: result(contents)
    if tool == "list_files":
        required(path.is_dir(), "Expected a directory.")
        return "", lambda: result(list_names(path))
    runs = root / ".council" / "runs"
    name = path.name.lower()
    required(within(path, runs) and path != runs and path.suffix.lower() == ".md"
             and name not in PROTECTED_NAMES and not name.endswith(PROTECTED_SUFFIXES),
             "Only Markdown files under .council/runs may be written.")
    if path.exists():
        regular(path)
    content = params["content"]
    required(len(content.encode("utf-8")) <= BYTE_CAP, "Markdown content exceeds 256 KB.")
    return "", lambda: result(write_markdown(root, path, content))


def prepare_process(tool: str, root: Path, params: dict):
    cwd, ask = root, ""
    if tool == "git":
        cwd, args = read_git(root, params["args"])
    elif tool == "git_merge":
        branch = params["branch"]
        required(BRANCH.fullmatch(branch), "Merge expects a local council/* branch.")
        ref = git_query(root, "symbolic-ref", "--quiet", "HEAD").rstrip("\r\n")
        required(ref.startswith("refs/heads/"), "Merge requires an active branch.")
        current = ref.removeprefix("refs/heads/")
        required(current.lower() not in {"main", "master"}, "Merging into main or master is refused.")
        tip = git_query(root, "show-ref", "--hash", "--verify", f"refs/heads/{branch}").strip()
        args = ["merge", "--no-ff", "--no-edit", "-m", f"Merge {branch}", f"refs/heads/{branch}"]
        ask = f"Merge {branch} ({tip}) into {current} in {root}?"
    else:
        cwd, branch = worktree(root, params["worktree"])
        if tool == "run_tests":
            command = params["command"]
            argv = split_test_argv(command, cwd)
            return f"Run this test command in {cwd} ({branch})?\n{command}", lambda: process_result(argv, cwd, 1800)
        message = params["message"]
        required(message.strip() and len(message) <= 8192, "Expected a non-empty commit message up to 8192 characters.")
        args = ["commit", "-m", message]
    audit_git(cwd)
    if tool == "git_commit":
        gate = policy_gate.commit_gate(cwd, args[1:], ["-m"], [], "git commit", git_read=gate_git)
        if gate is not None:
            raise Refused(gate[1])
    return ask, lambda: process_result(git_command(args, identity=tool != "git", display=tool == "git"),
                                       cwd, 120, git_env())


def result(text: str, ok: bool = True) -> dict:
    return {"ok": ok, "text": text}


def process_result(argv: list[str], cwd: Path, timeout: int, env=None) -> dict:
    status, data, truncated = run_process(argv, cwd, timeout, env)
    text = data.decode("utf-8", errors="replace")
    if truncated:
        text += "\n[Output truncated]"
    if status:
        text = f"Command exited with status {status}.\n{text}"
    return result(text, ok=status == 0)


def handle(mode: str, tool: str, payload) -> dict:
    try:
        required(mode in {"check", "run"} and tool in PARAMS, "Unknown mode or tool.")
        required(isinstance(payload, dict) and set(payload) <= {"cwd", "params", "confirmed"}
                 and string(payload.get("cwd")), "Invalid tool request.")
        params = payload.get("params")
        needed, optional = PARAMS[tool]
        validators = needed | optional
        required(isinstance(params, dict) and needed.keys() <= params.keys() <= validators.keys()
                 and all(validators[k](v) for k, v in params.items()), "Invalid tool parameters.")
        root = checkout(payload["cwd"])
        ask, execute = prepare(tool, root, params)
        if mode == "check":
            return {"decision": "ask" if ask else "allow", "reason": ask or "Council tool allowed."}
        required(not ask or payload.get("confirmed") == ask, "This tool requires confirmation of the current request.")
        check_cancelled()
        return execute()
    except Refused as exc:
        reason = str(exc)
    except Exception as exc:
        reason = f"Tool failed closed ({type(exc).__name__})."
    return failure(mode, reason)


def failure(mode: str, reason: str) -> dict:
    return {"decision": "deny", "reason": reason} if mode == "check" else result(reason, ok=False)


def main() -> None:
    mode, *rest = sys.argv[1:]
    try:
        if os.environ.get("COUNCIL_PI_CANCEL_PIPE") == "1":
            # The extension sends one JSON line and keeps stdin open while waiting.
            # Closing the pipe cancels the helper without losing its Windows job handle.
            data = sys.stdin.buffer.readline(INPUT_CAP + 1)

            def watch_parent():
                with contextlib.suppress(OSError):
                    os.read(sys.stdin.fileno(), 1)
                CANCELLED.set()

            threading.Thread(target=watch_parent, daemon=True).start()
        else:
            data = sys.stdin.buffer.read(INPUT_CAP + 1)
        required(len(data) <= INPUT_CAP, "Tool request is too large.")
        required(len(rest) == 1, "Expected one tool name.")
        output = handle(mode, rest[0], json.loads(data.decode("utf-8")))
    except Exception:
        output = failure(mode, "Invalid tool request.")
    print(json.dumps(output, ensure_ascii=True))


def on_terminate(*_):
    global TERMINATED
    TERMINATED = True


if __name__ == "__main__":
    if os.name != "nt":
        signal.signal(signal.SIGTERM, on_terminate)
    if len(sys.argv) < 2:
        print(json.dumps(failure("", "Expected check or run.")))
    else:
        main()
