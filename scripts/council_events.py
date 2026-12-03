"""Local, append-only production events. Command decisions never read these logs."""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid


LOG = Path(".council/events/production-v1.jsonl")
FAILURES = LOG.with_name("write-failures.jsonl")
CREATED_PATHS = (LOG, LOG.with_suffix(".lock"), FAILURES, FAILURES.with_suffix(".lock"))
MAX_LINE = 64 * 1024
EVENT_NAMESPACE = uuid.UUID("a242ee5e-9b76-4ea1-af05-6eb411a26233")
VERSION_FILE = Path(__file__).resolve().parents[1] / "VERSION"
TASK_FIELDS = ("task_status", "violation_count", "files_changed", "lines_changed", "staged_fingerprint")
EVENT_FIELDS = frozenset((
    "schema_version", "attempt_id", "event_id", "event_type", "recorded_at", "council_version",
    "run_ref", "run_id", "epoch", "chair", "op_id", "unit", "task_id", "member", "kind", "tier",
    "model_requested", "model_used", "effort", "started_at", "seconds", "ok", "timed_out",
    "quota_hit", "auth_problem", "refused", "exit_code", "failure_status", *TASK_FIELDS,
))


def _git(executable, checkout, *args, **kwargs):
    return subprocess.run([executable, "-C", str(checkout), *args], capture_output=True,
                          timeout=10, **kwargs)


def resolve_primary_checkout(workspace: Path, git_executable: str) -> Path | None:
    """Return the first Git worktree, or None if there is no repository."""
    try:
        listing = _git(git_executable, workspace, "worktree", "list", "--porcelain", "-z")
        if listing.returncode == 0:
            first = listing.stdout.split(b"\0\0", 1)[0].split(b"\0")
            if first[0].startswith(b"worktree ") and b"bare" not in first:
                path = Path(os.fsdecode(first[0][len(b"worktree "):]))
                args = ("rev-parse", "--path-format=absolute", "--git-common-dir",
                        "--absolute-git-dir", "--show-toplevel")
                source = _git(git_executable, workspace, *args)
                if path.is_absolute() and source.returncode == 0:
                    common, git_dir, top = map(Path, os.fsdecode(source.stdout).splitlines())
                    if path == common:
                        # With a separate Git directory, Git can list the metadata directory
                        # itself. Linked worktrees need a backlink from the common config.
                        if git_dir == common:
                            path = top
                        else:
                            configured = _git(git_executable, workspace, f"--git-dir={common}", "config",
                                              "--local", "--path", "--get", "core.worktree")
                            if configured.returncode == 0:
                                path = common / os.fsdecode(configured.stdout).rstrip("\r\n")
                    if path.is_dir():
                        home = _git(git_executable, path, *args)
                        if home.returncode == 0:
                            home_common, home_git_dir, home_top = map(Path, os.fsdecode(home.stdout).splitlines())
                            if common.resolve() == home_common.resolve() == home_git_dir.resolve() and (
                                    path.resolve() == home_top.resolve()):
                                return path.resolve()
        elif _git(git_executable, workspace, "rev-parse", "--git-dir").returncode != 0:
            return None
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        pass
    print(f"council: production event not recorded: cannot determine the main checkout for {workspace}",
          file=sys.stderr)
    return None


def _ignored(checkout: Path, git_executable: str) -> bool:
    paths = [LOG.parent.as_posix() + "/", *(path.as_posix() for path in CREATED_PATHS)]
    parent = LOG.parent.parent
    if not (checkout / parent).is_dir():
        paths.append(parent.as_posix() + "/")
    expected = {path.encode("ascii") for path in paths}
    result = _git(git_executable, checkout, "check-ignore", "-z", "--stdin",
                  input=b"\0".join(sorted(expected)) + b"\0")
    return result.returncode == 0 and set(result.stdout.split(b"\0")[:-1]) == expected


def _time() -> str:
    return datetime.now(timezone.utc).isoformat()


def _append(path: Path, record: dict) -> None:
    """Append and sync a record while the caller holds the file's lock."""
    row = dict(record, recorded_at=_time())
    line = (json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    if len(line) > MAX_LINE:
        raise ValueError("event exceeds 64 KiB")
    sync_parent = os.name == "posix" and not path.exists()
    with path.open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell():
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                stream.write(b"\n")
        stream.write(line)
        stream.flush()
        os.fsync(stream.fileno())
    if sync_parent:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def emit(checkout: Path, payload: dict, *, file_lock, git_executable: str) -> bool:
    """Append one event to the checkout, preserving the caller's result on failure."""
    return emit_all(checkout, [payload], file_lock=file_lock, git_executable=git_executable)[0]


def emit_all(checkout: Path, payloads: list[dict], *, file_lock, git_executable: str) -> list[bool]:
    path = checkout / LOG
    try:
        ignored = _ignored(checkout, git_executable)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"council: production event not recorded ({path}): {type(exc).__name__}", file=sys.stderr)
        return [False] * len(payloads)
    if not ignored:
        print(f"council: production event not recorded: .council/ is not Git-ignored in {checkout}",
              file=sys.stderr)
        return [False] * len(payloads)
    written = []
    lock_timed_out = False
    for payload in payloads:
        ok, lock_timed_out = _emit(path, payload, file_lock, lock_timed_out)
        written.append(ok)
    return written


def _emit(path: Path, payload: dict, file_lock, lock_timed_out: bool) -> tuple[bool, bool]:
    identity = None
    acquiring_lock = False
    try:
        attempt_id, event_type = payload["attempt_id"], payload["event_type"]
        event_id = str(uuid.uuid5(EVENT_NAMESPACE, f"{attempt_id}/{event_type}"))
        identity = dict(event_id=event_id, event_type=event_type, attempt_id=attempt_id)
        if not lock_timed_out:
            fields = {key: payload.get(key) for key in EVENT_FIELDS}
            fields.update(identity, schema_version=1,
                          council_version=VERSION_FILE.read_text(encoding="utf-8").strip())
            acquiring_lock = True
            with file_lock(path.with_suffix(".lock"), timeout=10.0, required=True):
                acquiring_lock = False
                _append(path, fields)
            return True, False
    except (OSError, ValueError, TypeError, KeyError) as exc:
        reason = type(exc).__name__
        lock_timed_out |= acquiring_lock and isinstance(exc, TimeoutError)
    else:
        reason = "TimeoutError"
    print(f"council: production event not recorded ({path}): {reason}", file=sys.stderr)
    if identity is not None:
        failure = path.with_name(FAILURES.name)
        with contextlib.suppress(OSError, ValueError, TypeError):
            with file_lock(failure.with_suffix(".lock"), timeout=10.0, required=True):
                _append(failure, dict(identity, reason=reason))
    return False, lock_timed_out


def _invalid_constant(token: str):
    raise ValueError(f"Invalid JSON constant: {token}")


def read_events(path: Path | str) -> tuple[list[dict], dict[str, int]]:
    """Read complete lines, returning events and counts. A missing log is empty."""
    counts = dict(duplicates=0, malformed=0, unsupported=0, trailing_partial=0)
    events = {}
    try:
        stream = open(path, "rb")
    except FileNotFoundError:
        return [], counts
    with stream:
        for line in stream:
            if not line.endswith(b"\n"):
                counts["trailing_partial"] += 1
                break
            try:
                row = (json.loads(line.decode("utf-8"), parse_constant=_invalid_constant)
                       if len(line) <= MAX_LINE else None)
            except (ValueError, RecursionError):
                row = None
            if not isinstance(row, dict) or type(row.get("schema_version")) is not int:
                counts["malformed"] += 1
            elif row["schema_version"] > 1:
                counts["unsupported"] += 1
            elif row["schema_version"] != 1 or not isinstance(row.get("event_id"), str) or not row["event_id"]:
                counts["malformed"] += 1
            elif row["event_id"] in events:
                counts["duplicates"] += 1
            else:
                events[row["event_id"]] = {key: value for key, value in row.items() if key in EVENT_FIELDS}
    return list(events.values()), counts
