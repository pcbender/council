"""Read-only evidence report (roadmap A-1): one table per record class, no cross-record linkage.

`council report` never writes, creates, locks, renames or deletes anything, and never takes a lock
to test liveness. Each figure derives from single files: each is stat-ed, read, parsed and stat-ed
again, and reread when it changed (up to MAX_ATTEMPTS). The production event logs are append-only
and are read once, up to their size at the first stat. A figure that could not be observed (a
folder that could not be listed, a log that could not be read consistently) is reported as unknown,
never as 0. Linkage between record classes (task, review, gate, event) is not provable from legacy
artifacts (backlog B-25), so it is reported as unknown until increment 2's versioned records.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import fnmatch
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import sys
import threading

import council_events

if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _CreateFileW = _kernel32.CreateFileW
    _CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                             wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    _CreateFileW.restype = wintypes.HANDLE
    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = (wintypes.HANDLE,)
    _CloseHandle.restype = wintypes.BOOL
    _GetVolumeInformationByHandleW = _kernel32.GetVolumeInformationByHandleW
    _GetVolumeInformationByHandleW.argtypes = (
        wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD)
    _GetVolumeInformationByHandleW.restype = wintypes.BOOL
    _INVALID_HANDLE = wintypes.HANDLE(-1).value
    _GENERIC_READ = 0x80000000
    _FILE_SHARE_READ_WRITE_DELETE = 0x1 | 0x2 | 0x4
    _OPEN_EXISTING = 3
    _FILE_ATTRIBUTE_NORMAL = 0x80
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_SUPPORTS_POSIX_UNLINK_RENAME = 0x00000400


REPORT_SCHEMA = "council-report/1"
MAX_ATTEMPTS = 3
RUNS = Path(".council/runs")
STATEMENT = "Each figure reflects files as read; runs are independent; no cross-record claims are made."
LATEST_ROUND = "latest round only"
JOURNALED = "journaled, not proof of dispatch"
LATEST_GATE = "latest gate only; not linked to a task"
OUTCOMES = ("ok", "failed", "timed_out", "quota", "auth", "refused", "unknown")
# A true flag decides a failed outcome even when other flags are missing (older records); the
# order matches RunResult.failure_status (REFUSED, AUTH, QUOTA), then timeouts.
FAILURE_FLAGS = (("refused", "refused"), ("auth_problem", "auth"), ("quota_hit", "quota"),
                 ("timed_out", "timed_out"))
GATE_DECISIONS = ("PASS", "REVISE", "REJECT", "PAUSED")
FINAL_VERDICTS = ("PASS", "REVISE", "REJECT")
OBSERVABLE_LOG = ("present", "absent")
LIMITATIONS = (
    "Verdict and gate files keep only the latest round; earlier rounds are not on disk.",
    "Archived records (<name>.before-<op_id>) have unresolved provenance: the suffix names the operation "
    "that displaced them, not the one that produced them. They are inventoried, not counted.",
    "Ledger review operations are journaled before dispatch and may have aborted.",
    "The write-failure count is a lower bound; event coverage is unknown.",
    "The event log is not tamper-evident: worker processes can reach it (until F-010).",
    ".council/ is a single local copy, not a backup.",
)
UNKNOWN = (
    ("first-pass acceptance", "Verdict and gate files keep only the latest round, and no ordered gate or "
     "test-cycle evidence exists; answerable with increment 2's ordered gate events."),
    ("task-gate linkage", "gate.json records no gate workspace and the gate journals no operation; "
     "deferred to increment 2's versioned gate record."),
    ("task-review linkage", "Review operations are journaled before dispatch and carry the working "
     "fingerprint, not the task record's staged fingerprint; deferred to increment 2."),
    ("event coverage", "No independent instrumentation boundary is recorded: the first event does not mark "
     "the start of coverage and write failures are a lower bound; deferred to increment 2."),
    ("integration", "Merge commits are not yet recorded (increment 2)."),
    ("release", "Tagged releases are not yet recorded (increment 2)."),
    ("customer value", "Product-owner feedback records do not exist yet (F-009)."),
)

_SUPERSEDED = re.compile(r".+\.superseded-[^.]+\.json")
_ARCHIVED = re.compile(r"(?P<base>.+)\.before-(?P<op>[^.]+)")


# -- file access (module-level so tests can patch them) ------------------------------------------

def _stat(path: Path):
    return os.stat(path)


def _fstat(fd: int):
    return os.fstat(fd)


def _supports_posix_replace(directory: Path) -> bool:
    """Confirm the volume supports POSIX unlink/rename before opening a live ledger handle."""
    if os.name != "nt":
        return True
    try:
        handle = _CreateFileW(os.fspath(directory), 0, _FILE_SHARE_READ_WRITE_DELETE, None,
                              _OPEN_EXISTING, _FILE_FLAG_BACKUP_SEMANTICS, None)
    except OSError:
        return False
    if handle is None or handle == _INVALID_HANDLE:
        return False
    try:
        flags = wintypes.DWORD()
        ok = _GetVolumeInformationByHandleW(handle, None, 0, None, None, ctypes.byref(flags), None, 0)
        return bool(ok and (flags.value & _FILE_SUPPORTS_POSIX_UNLINK_RENAME))
    finally:
        _CloseHandle(handle)


def _open_shared(path: Path):
    """A binary read stream that never blocks writers: on Windows it shares read, write and delete,
    so a concurrent preserve_artifact() rename or atomic replacement succeeds while it is open."""
    if os.name != "nt":
        return open(path, "rb")
    handle = _CreateFileW(os.fspath(path), _GENERIC_READ, _FILE_SHARE_READ_WRITE_DELETE, None,
                          _OPEN_EXISTING, _FILE_ATTRIBUTE_NORMAL, None)
    if handle is None or handle == _INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _CloseHandle(handle)
        raise
    return open(fd, "rb")


def _enumerate(root: Path, errors: list) -> list[Path]:
    """Every file under root, in whatever order the filesystem returns them."""
    found = []
    for dirpath, _dirs, names in os.walk(root, onerror=errors.append):
        found.extend(Path(dirpath, name) for name in names)
    return found


def _scan_root(root: Path) -> tuple[list[str], list[Path]] | None:
    """Collect run folder names and top-level files in one scan; ([], []) when absent, None on error."""
    try:
        with os.scandir(root) as entries:
            runs, top_files = [], []
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    runs.append(entry.name)
                else:
                    top_files.append(Path(entry.path))
            return runs, top_files
    except FileNotFoundError:
        return [], []
    except OSError:
        return None


def _parse_json(data: bytes):
    """Strict JSON: NaN and Infinity are rejected, as council_events.read_events() does."""
    return json.loads(data.decode("utf-8"), parse_constant=council_events._invalid_constant)


def _changed(before, after) -> bool:
    return (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)


def _same_identity(first, second) -> bool:
    """Compare (st_dev, st_ino) when both stat results expose an inode."""
    a, b = getattr(first, "st_ino", None), getattr(second, "st_ino", None)
    if not a or not b:
        return True
    return (getattr(first, "st_dev", None), a) == (getattr(second, "st_dev", None), b)


def _read_file(path: Path, parse: bool) -> dict:
    """Stat, read once, parse, stat again; reread a changed or unparseable file, up to MAX_ATTEMPTS."""
    outcome = dict(record=None, reason="unreadable", size=None, sha256=None)
    for _ in range(MAX_ATTEMPTS):
        try:
            before = _stat(path)
            with _open_shared(path) as stream:
                opened = _fstat(stream.fileno())
                data = stream.read()
            record = None
            if parse:
                try:
                    record = _parse_json(data)
                except (UnicodeDecodeError, ValueError, RecursionError):
                    record = None
            after = _stat(path)  # after parsing, so a rewrite during parsing is caught too
        except OSError:
            outcome.update(reason="unreadable", size=None, sha256=None)
            continue
        outcome.update(size=len(data), sha256=hashlib.sha256(data).hexdigest())
        if (_changed(before, after) or len(data) != after.st_size
                or not _same_identity(before, opened) or not _same_identity(opened, after)):
            outcome["reason"] = "unstable"
            continue
        if not parse:
            return dict(outcome, reason=None)
        if isinstance(record, dict):
            return dict(outcome, record=record, reason=None)
        outcome["reason"] = "invalid"
    return outcome


def _read_log(path: Path) -> tuple[dict, bytes | None]:
    """Read an append-only log once, bounded by its size at the first stat.

    Returns (info, data). A missing log is absent (b""). Appends after the first stat are not read;
    a log that shrank or was replaced meanwhile is `unstable` and its data is withheld (None).
    """
    try:
        before = _stat(path)
    except FileNotFoundError:
        return dict(status="absent", bytes=None, grew_during_read=False), b""
    except OSError:
        return dict(status="unreadable", bytes=None, grew_during_read=False), None
    try:
        with _open_shared(path) as stream:
            data = stream.read(before.st_size)
        after = _stat(path)
    except FileNotFoundError:
        return dict(status="unstable", bytes=None, grew_during_read=False), None
    except OSError:
        return dict(status="unreadable", bytes=None, grew_during_read=False), None
    same_file = all(getattr(before, field, None) == getattr(after, field, None) for field in ("st_dev", "st_ino"))
    if (len(data) != before.st_size or after.st_size < before.st_size
            or (after.st_size == before.st_size and after.st_mtime_ns != before.st_mtime_ns) or not same_file):
        return dict(status="unstable", bytes=None, grew_during_read=False), None
    return dict(status="present", bytes=len(data), grew_during_read=after.st_size > before.st_size), data


def _parse_events(data: bytes) -> tuple[list[dict], dict]:
    """council_events.read_events() over an in-memory prefix.

    read_events() is the one parser for the event log; it opens a path or a file descriptor, so the
    prefix is fed to it through an anonymous pipe. Nothing touches the filesystem.
    """
    read_fd, write_fd = os.pipe()

    def feed():
        with contextlib.suppress(OSError), open(write_fd, "wb") as sink:
            sink.write(data)

    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    try:
        return council_events.read_events(read_fd)
    finally:
        writer.join()


def _parse_failures(data: bytes) -> dict:
    """Count failure records (they carry no schema_version, so read_events() does not apply)."""
    counts = dict(records=0, malformed=0, trailing_partial_line=0, by_reason={})
    for line in io.BytesIO(data):
        if not line.endswith(b"\n"):
            counts["trailing_partial_line"] += 1
            break
        try:
            row = _parse_json(line)
        except (UnicodeDecodeError, ValueError, RecursionError):
            row = None
        if isinstance(row, dict):
            counts["records"] += 1
            reason = _text(row.get("reason")) or "unknown"
            counts["by_reason"][reason] = counts["by_reason"].get(reason, 0) + 1
        else:
            counts["malformed"] += 1
    return counts


# -- classification ------------------------------------------------------------------------------

def classify(name: str) -> str | None:
    """The evidence record class of a run-folder file name, or None for non-evidence."""
    if name == "chair.json":
        return "ledger"
    if name == "gate.json":
        return "gate"
    for suffix, record_class in ((".verdict.json", "verdict"), (".meta.json", "meta"), (".task.json", "task")):
        if name.endswith(suffix) and len(name) > len(suffix):
            return record_class
    if _SUPERSEDED.fullmatch(name):
        return "superseded"
    return None


def archived_class(name: str) -> tuple[str, str] | None:
    """(record class, displacing operation) for `<evidence name>.before-<op_id>`, else None."""
    match = _ARCHIVED.fullmatch(name)
    if match and (record_class := classify(match["base"])):
        return record_class, match["op"]
    return None


# -- figures -------------------------------------------------------------------------------------

def _text(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _outcome(row: dict) -> str:
    ok = row.get("ok")
    if ok is True:
        return "ok"
    if ok is not False:
        return "unknown"
    missing = False
    for field, bucket in FAILURE_FLAGS:
        value = row.get(field)
        if value is True:
            return bucket
        if value is not False:
            missing = True
    return "unknown" if missing else "failed"


def _number(value) -> float | None:
    """A finite, non-negative duration, or None (unknown) for anything else, however large."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:  # an integer beyond the float range
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _distribution(values: list[float], unknown: int) -> dict:
    values = sorted(values)
    figure = dict(n=len(values), unknown=unknown, median=None, p90=None)
    if values:
        middle = len(values) // 2
        if len(values) % 2:
            median = values[middle]
        else:  # a + (b - a) / 2 cannot overflow where (a + b) / 2 can
            low, high = values[middle - 1], values[middle]
            median = low + (high - low) / 2
        figure.update(median=round(float(median), 3),
                      p90=round(float(values[max(0, math.ceil(0.9 * len(values)) - 1)]), 3))
    return figure


def _sort_key(key: tuple) -> tuple:
    return tuple((value is None, value or "") for value in key)


def _bump(counts: dict, key: str, by: int = 1) -> None:
    counts[key] = counts.get(key, 0) + by


def _completion(items, key_names: tuple[str, ...], model_field: str) -> dict:
    """Worker-completion rows: items are (key tuple, record, source path)."""
    groups = {}
    for key, row, source in items:
        group = groups.setdefault(key, dict(n=0, outcomes=dict.fromkeys(OUTCOMES, 0), seconds=[],
                                            seconds_unknown=0, models={}, models_unknown=0, sources=set()))
        group["n"] += 1
        group["outcomes"][_outcome(row)] += 1
        seconds = _number(row.get("seconds"))
        if seconds is None:
            group["seconds_unknown"] += 1
        else:
            group["seconds"].append(seconds)
        model = _text(row.get(model_field))
        if model is None:
            group["models_unknown"] += 1
        else:
            _bump(group["models"], model)
        group["sources"].add(source)
    rows, total = [], dict(n=0, unknown=0, outcomes=dict.fromkeys(OUTCOMES, 0), seconds=[], seconds_unknown=0,
                           sources=set())
    for key in sorted(groups, key=_sort_key):
        group = groups[key]
        rows.append(dict(
            zip(key_names, key), n=group["n"], unknown=group["outcomes"]["unknown"], outcomes=group["outcomes"],
            seconds=_distribution(group["seconds"], group["seconds_unknown"]),
            model_used=dict(n=group["n"] - group["models_unknown"], unknown=group["models_unknown"],
                            counts=group["models"]),
            sources=sorted(group["sources"])))
        total["n"] += group["n"]
        total["seconds"] += group["seconds"]
        total["seconds_unknown"] += group["seconds_unknown"]
        total["sources"] |= group["sources"]
        for outcome, count in group["outcomes"].items():
            total["outcomes"][outcome] += count
    total["unknown"] = total["outcomes"]["unknown"]
    total["seconds"] = _distribution(total.pop("seconds"), total.pop("seconds_unknown"))
    total["sources"] = sorted(total["sources"])
    return dict(rows=rows, total=total)


def _integrity(items) -> dict:
    """Integrity rows by member: items are (member, status, violations, origin, source)."""
    groups = {}
    for member, status, violations, origin, source in items:
        group = groups.setdefault(member, dict(n=0, unknown=0, statuses={}, origins={}, violations=dict(
            n=0, unknown=0, total=0, records_with_violations=0), sources=set()))
        group["n"] += 1
        if status is None:
            group["unknown"] += 1
        else:
            _bump(group["statuses"], status)
        if origin is not None:
            _bump(group["origins"], origin)
        if violations is None:
            group["violations"]["unknown"] += 1
        else:
            group["violations"]["n"] += 1
            group["violations"]["total"] += violations
            group["violations"]["records_with_violations"] += bool(violations)
        group["sources"].add(source)
    rows, sources = [], set()
    total = dict(n=0, unknown=0, statuses={}, violations=dict(n=0, unknown=0, total=0, records_with_violations=0))
    for member in sorted(groups, key=lambda m: _sort_key((m,))):
        group = groups[member]
        row = dict(group, member=member, sources=sorted(group["sources"]))
        if not row["origins"]:
            row.pop("origins")
        rows.append(row)
        sources |= group["sources"]
        total["n"] += group["n"]
        total["unknown"] += group["unknown"]
        for status, count in group["statuses"].items():
            _bump(total["statuses"], status, count)
        for field in total["violations"]:
            total["violations"][field] += group["violations"][field]
    total["sources"] = sorted(sources)
    return dict(rows=rows, total=total)


def _tally(items, key_name: str, counts_name: str) -> dict:
    """Rows of counts per key: items are (key, value or None for unknown, source path)."""
    groups = {}
    for key, value, source in items:
        group = groups.setdefault(key, {"n": 0, "unknown": 0, counts_name: {}, "sources": set()})
        group["n"] += 1
        if value is None:
            group["unknown"] += 1
        else:
            _bump(group[counts_name], value)
        group["sources"].add(source)
    rows = [dict(groups[key], **{key_name: key, "sources": sorted(groups[key]["sources"])})
            for key in sorted(groups, key=lambda k: _sort_key((k,)))]
    total = {"n": sum(row["n"] for row in rows), "unknown": sum(row["unknown"] for row in rows), counts_name: {},
             "sources": sorted({source for row in rows for source in row["sources"]})}
    for row in rows:
        for value, count in row[counts_name].items():
            _bump(total[counts_name], value, count)
    return dict(rows=rows, total=total)


def _violations(record: dict, field: str) -> int | None:
    value = record.get(field)
    if field == "violations":
        return len(value) if isinstance(value, list) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _status(value) -> str | None:
    return value.upper() if _text(value) else None


def _gate_decision(record: dict) -> str | None:
    decision = _status(record.get("decision"))
    if decision == "REJECT":
        return decision
    paused = record.get("paused")
    if isinstance(paused, list) and paused:
        return "PAUSED"
    return decision if decision in ("PASS", "REVISE") else None


def _event_section(source: str, note: str, log_status: str, figures: dict) -> dict:
    """An event table; when the log could not be read consistently, its counts are unknown (None)."""
    if log_status not in OBSERVABLE_LOG:
        figures = dict(rows=[], total=dict(n=None, unknown=None, sources=[]))
    return dict(source=source, note=note, log_status=log_status, observable=log_status in OBSERVABLE_LOG,
                **figures)


# -- report --------------------------------------------------------------------------------------

def _relative(checkout: Path, path: Path) -> str:
    return path.relative_to(checkout).as_posix()


def build_report(checkout: Path, run_glob: str | None = None) -> dict:
    """The deterministic `report` object for one main checkout. Reads only."""
    checkout = Path(checkout)
    root = checkout / RUNS
    runs_rel = RUNS.as_posix()

    def selected(run: str | None) -> bool:
        return not run_glob or (run is not None and fnmatch.fnmatchcase(run, run_glob))

    walk_errors, paths, unlisted = [], [], set()
    scanned = _scan_root(root)
    run_names = scanned[0] if scanned is not None else None
    runs = sorted(run for run in (run_names or []) if selected(run))
    for run in runs:
        run_dir = root / run
        before_errs = len(walk_errors)
        found = _enumerate(run_dir, walk_errors)
        if not found and len(walk_errors) == before_errs and not run_dir.is_dir():
            unlisted.add(f"{runs_rel}/{run}")
        paths.extend(found)
    if not run_glob and scanned is not None:
        paths.extend(scanned[1])

    # Listing failures: a missing path is a definite absence; anything else leaves figures unknown.
    for error in walk_errors:
        if isinstance(error, FileNotFoundError):
            try:
                rel_err = _relative(checkout, Path(error.filename))
                if rel_err == runs_rel:
                    continue
            except (TypeError, ValueError):
                continue
        try:
            unlisted.add(_relative(checkout, Path(error.filename)))
        except (TypeError, ValueError):
            unlisted.add(runs_rel)
    root_unlisted = run_names is None or runs_rel in unlisted
    if root_unlisted:
        unlisted.add(runs_rel)
    unlisted = {rel for rel in unlisted
                if rel == runs_rel or (len(rel.split("/")) >= 3 and selected(rel.split("/")[2]))}
    unlisted_runs = {rel.split("/")[2] for rel in unlisted if rel != runs_rel}
    complete = not unlisted

    files, records = [], {name: [] for name in ("ledger", "gate", "verdict", "meta", "task", "superseded")}
    for rel, path in sorted((_relative(checkout, path), path) for path in paths):
        parts = rel.split("/")
        run = parts[2] if len(parts) > 3 else None
        if not selected(run):
            continue
        name = parts[-1]
        top_level = len(parts) == 4
        record_class = classify(name) if top_level else None
        archived = archived_class(name) if top_level and record_class is None else None
        entry = dict(path=rel, run=run, status="non-evidence", record_class=record_class)
        if archived:
            # The file name decides the archive status; a read failure is recorded beside it.
            read = _read_file(path, parse=False)
            entry.update(record_class=archived[0], status="archived", provenance="unresolved",
                         displaced_by_op=archived[1], size=read["size"], sha256=read["sha256"])
            if read["reason"]:
                entry.update(read_error=read["reason"], size=None, sha256=None)
        elif record_class == "ledger" and not _supports_posix_replace(path.parent):
            entry.update(status="malformed", reason="unreadable", size=None, sha256=None)
        elif record_class:
            read = _read_file(path, parse=True)
            entry.update(size=read["size"], sha256=read["sha256"])
            if read["reason"]:
                entry.update(status="malformed", reason=read["reason"])
            else:
                entry["status"] = "used"
                records[record_class].append((run, name, rel, read["record"]))
        files.append(entry)

    # Snapshot: inventory, in-flight ledger operations, logs, digest.
    by_status = dict.fromkeys(("used", "archived", "non-evidence", "malformed"), 0)
    malformed_reasons = {}
    for entry in files:
        by_status[entry["status"]] += 1
        if entry["status"] == "malformed":
            _bump(malformed_reasons, entry["reason"])
    archived_files = [entry for entry in files if entry["status"] == "archived"]

    def named(name):  # a run folder's own file of this name, whatever its status
        return [entry for entry in files if entry["path"].count("/") == 3 and entry["path"].endswith("/" + name)]

    ledger_files, gate_files = named("chair.json"), named("gate.json")
    ledgered = {entry["run"] for entry in ledger_files}
    populated = {entry["run"] for entry in files}

    # Operation status is read independently of kind: a running operation of unknown kind is in flight.
    in_flight, journaled_items, ops_total, ops_status_unknown, ops_unknown_kind = [], [], 0, 0, 0
    ledgers_unknown = sum(entry["status"] == "malformed" for entry in ledger_files)
    for run, _name, rel, ledger in records["ledger"]:
        ops = ledger.get("ops")
        if not isinstance(ops, list):
            ledgers_unknown += 1
            continue
        for op in ops:
            ops_total += 1
            op = op if isinstance(op, dict) else {}
            kind, status = _text(op.get("kind")), _text(op.get("status"))
            if kind is None:
                ops_unknown_kind += 1
            if status is None:
                ops_status_unknown += 1
            elif status == "running":
                in_flight.append(dict(run=run, op_id=_text(op.get("id")), kind=kind,
                                      member=_text(op.get("member")), source=rel))
            if kind == "review":
                journaled_items.append((_text(op.get("member")), status, rel))
    in_flight.sort(key=lambda op: _sort_key((op["run"], op["op_id"])))

    events_path, failures_path = checkout / council_events.LOG, checkout / council_events.FAILURES
    events_rel, failures_rel = _relative(checkout, events_path), _relative(checkout, failures_path)
    events_info, events_data = _read_log(events_path)
    events_ok = events_info["status"] in OBSERVABLE_LOG
    events, event_counts = _parse_events(events_data) if events_data else ([], None)
    event_counts = event_counts or dict(duplicates=0, malformed=0, unsupported=0, trailing_partial=0)
    by_type = {}
    for event in events:
        _bump(by_type, _text(event.get("event_type")) or "unknown")
    event_log = dict(events_info, path=events_rel, sources=[events_rel])
    if events_ok:
        event_log.update(
            n=len(events), events=len(events), by_type=by_type,
            unknown=event_counts["malformed"] + event_counts["unsupported"] + event_counts["trailing_partial"],
            duplicates_collapsed=event_counts["duplicates"], unsupported=event_counts["unsupported"],
            malformed=event_counts["malformed"], trailing_partial_line=event_counts["trailing_partial"])
    else:
        event_log.update(dict.fromkeys(("n", "unknown", "events", "by_type", "duplicates_collapsed", "unsupported",
                                        "malformed", "trailing_partial_line")))

    failures_info, failures_data = _read_log(failures_path)
    write_failures = dict(failures_info, path=failures_rel, sources=[failures_rel], lower_bound=True)
    if failures_info["status"] in OBSERVABLE_LOG:
        counts = _parse_failures(failures_data)
        write_failures.update(counts, n=counts["records"],
                              unknown=counts["malformed"] + counts["trailing_partial_line"])
    else:
        write_failures.update(dict.fromkeys(("n", "unknown", "records", "malformed", "trailing_partial_line",
                                             "by_reason")))

    manifest = [[entry["path"], entry.get("size"), entry.get("sha256")] for entry in files if entry["record_class"]]
    digest = hashlib.sha256(json.dumps(
        dict(files=manifest, logs=[[events_rel, event_log["bytes"]], [failures_rel, write_failures["bytes"]]]),
        sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()

    known_runs = set(runs) - unlisted_runs
    if root_unlisted:
        runs_figure = dict(n=None, unknown=None, ledgered=None, legacy=None, empty=None)
    else:
        runs_figure = dict(n=len(runs), unknown=len(set(runs) & unlisted_runs),
                           ledgered=len(ledgered & known_runs), legacy=len(known_runs - ledgered),
                           empty=len(known_runs - populated))
    snapshot = dict(
        runs=dict(runs_figure, sources=[runs_rel],
                  note="a run with a folder that could not be listed is unknown, not ledgered, legacy or empty"),
        files=dict(n=len(files), unknown=0 if complete else None, by_status=by_status,
                   malformed_reasons=malformed_reasons, sources=[runs_rel], note="per-file inventory in `files`"),
        enumeration_complete=complete,
        unlisted_directories=sorted(unlisted),
        archived=dict(n=len(archived_files), unknown=0 if complete else None, provenance="unresolved",
                      fingerprint_failures=sum("read_error" in entry for entry in archived_files),
                      note="excluded from tables 1-4", sources=[entry["path"] for entry in archived_files]),
        in_flight=dict(n=ops_total, unknown=ops_status_unknown, running=len(in_flight),
                       ledgers=dict(n=len(ledger_files), unknown=ledgers_unknown),
                       label="ledger status running; liveness not tested", operations=in_flight,
                       sources=[entry["path"] for entry in ledger_files]),
        event_log=event_log,
        write_failures=write_failures,
        digest=f"sha256:{digest}",
    )

    # Event tables: the event log only, never joined with the artifact tables.
    selected_events = [event for event in events if selected(_text(event.get("run_ref")))]
    dispatches = [((_text(e.get("member")), _text(e.get("kind")), _text(e.get("tier"))), e, events_rel)
                  for e in selected_events if e.get("event_type") == "dispatch.finished"]
    classified = [(_text(e.get("member")), _status(e.get("task_status")), _violations(e, "violation_count"),
                   None, events_rel) for e in selected_events if e.get("event_type") == "task.classified"]

    # Artifact tables: current records only; archived records are inventoried above, never counted.
    meta_items = [((_text(record.get("member")) or name.removesuffix(".meta.json"),), record, rel)
                  for _run, name, rel, record in records["meta"]]
    task_items = [(_text(record.get("member")), _status(record.get("status")), _violations(record, "violations"),
                   origin, rel)
                  for record_class, origin in (("task", "current"), ("superseded", "superseded"))
                  for _run, _name, rel, record in records[record_class]]
    verdict_items = [(run, _text(record.get("member")) or name.removesuffix(".verdict.json"),
                      _status(record.get("verdict")), rel) for run, name, rel, record in records["verdict"]]
    verdicts = _tally([(reviewer, verdict if verdict in FINAL_VERDICTS else None, rel)
                       for _run, reviewer, verdict, rel in verdict_items],
                      "reviewer", "verdicts")
    verdicts["runs"] = [dict(run=run, reviewer=reviewer, verdict=verdict or "unknown", source=rel)
                        for run, reviewer, verdict, rel in sorted(verdict_items, key=_sort_key)]
    journaled = _tally(journaled_items, "member", "statuses")

    # Every gate.json found counts toward n; a malformed one is an unknown decision.
    gate_records = {rel: record for _run, _name, rel, record in records["gate"]}
    gate_runs, gate_counts = [], dict.fromkeys(GATE_DECISIONS, 0)
    for entry in gate_files:
        record = gate_records.get(entry["path"])
        decision = _gate_decision(record) if record is not None else None
        if decision:
            gate_counts[decision] += 1
        gate_runs.append(dict(run=entry["run"], decision=decision or "unknown", source=entry["path"]))
    gated = {entry["run"] for entry in gate_files}

    return {
        "schema": REPORT_SCHEMA,
        "statement": STATEMENT,
        "run_filter": run_glob,
        "limitations": list(LIMITATIONS),
        "snapshot": snapshot,
        "worker_completion_artifacts": dict(
            source="current *.meta.json", complete=complete, **_completion(meta_items, ("member",), "model_used")),
        "worker_completion_events": _event_section(
            "dispatch.finished events", "event log only; not joined with worker_completion_artifacts",
            event_log["status"], _completion(dispatches, ("member", "kind", "tier"), "model_used")),
        "integrity_artifacts": dict(source="current *.task.json and *.superseded-*.json", complete=complete,
                                    **_integrity(task_items)),
        "integrity_events": _event_section(
            "task.classified events", "event log only; not joined with integrity_artifacts",
            event_log["status"], _integrity(classified)),
        "verification": dict(
            verdicts=dict(label=LATEST_ROUND, source="*.verdict.json", complete=complete, **verdicts),
            journaled_reviews=dict(label=JOURNALED, source="chair.json review operations", complete=complete,
                                   **journaled, ledgers=dict(n=len(ledger_files), unknown=ledgers_unknown),
                                   operations_of_unknown_kind=ops_unknown_kind),
        ),
        "gate_decisions": dict(
            label=LATEST_GATE, source="gate.json", complete=complete, n=len(gate_runs),
            unknown=sum(row["decision"] == "unknown" for row in gate_runs), decisions=gate_counts, runs=gate_runs,
            sources=[row["source"] for row in gate_runs],
            malformed_gate_files=sum(entry["status"] == "malformed" for entry in gate_files),
            runs_without_gate_file=None if root_unlisted else len(known_runs - gated),
            runs_not_listed=None if root_unlisted else len(set(runs) & unlisted_runs)),
        "unknown": [dict(item=item, value="unknown", reason=reason) for item, reason in UNKNOWN],
        "files": files,
    }


# -- rendering -----------------------------------------------------------------------------------

def render_json(report: dict, generated_at: str | None = None) -> str:
    stamp = generated_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    return json.dumps({"generated_at": stamp, "report": report}, sort_keys=True, indent=2, allow_nan=False)


def _n(value) -> str:
    """A count, or `unknown` when it could not be observed."""
    return "unknown" if value is None else str(value)


def _counts(counts: dict, keys=None) -> str:
    keys = keys or sorted(counts)
    return ", ".join(f"{key.replace('_', ' ')} {counts.get(key, 0)}" for key in keys) or "none"


def _seconds(figure: dict) -> str:
    def value(number):
        return "-" if number is None else f"{number:g}s"
    return (f"seconds n={figure['n']} unknown={figure['unknown']} median {value(figure['median'])} "
            f"p90 {value(figure['p90'])}")


def _label(value) -> str:
    return "unknown" if value is None else str(value)


def _unobservable(section: dict) -> list[str]:
    return [f"  n=unknown unknown=unknown (event log {section['log_status']}; not observable)"]


def _completion_lines(section: dict, key_names) -> list[str]:
    if section.get("observable") is False:
        return _unobservable(section)
    lines = []
    for row in section["rows"]:
        key = " / ".join(f"{name} {_label(row[name])}" if name != "member" else _label(row[name])
                         for name in key_names)
        model = row["model_used"]
        lines.append(f"  {key}: n={row['n']} unknown={row['unknown']} | {_counts(row['outcomes'], OUTCOMES[:-1])} "
                     f"| {_seconds(row['seconds'])} | model n={model['n']} unknown={model['unknown']}")
    total = section["total"]
    lines.append(f"  total: n={total['n']} unknown={total['unknown']} | {_counts(total['outcomes'], OUTCOMES[:-1])} "
                 f"| {_seconds(total['seconds'])}")
    return lines


def _integrity_lines(section: dict) -> list[str]:
    if section.get("observable") is False:
        return _unobservable(section)
    lines = []
    for row in [*section["rows"], dict(section["total"], member="total")]:
        violations = row["violations"]
        lines.append(f"  {_label(row['member'])}: n={row['n']} unknown={row['unknown']} | {_counts(row['statuses'])} "
                     f"| violations {violations['total']} in {violations['records_with_violations']} records "
                     f"(n={violations['n']} unknown={violations['unknown']})")
    return lines


def _log_line(title: str, log: dict, detail: str) -> str:
    if log["status"] == "present":
        return (f"  {title}: present, n={log['n']} unknown={log['unknown']} ({detail}); {log['bytes']} bytes read"
                + ("; later appends not included" if log["grew_during_read"] else ""))
    if log["status"] == "absent":
        return f"  {title}: absent, n=0 unknown=0"
    return f"  {title}: {log['status']}; n=unknown unknown=unknown (could not be read consistently)"


def render_text(report: dict, checkout: Path | None = None) -> str:
    snap = report["snapshot"]
    lines = ["Council report (read-only)", report["statement"]]
    if checkout is not None:
        lines.append(f"Main checkout: {checkout}")
    if report["run_filter"]:
        lines.append(f"Runs matching: {report['run_filter']} (event tables filtered by run_ref)")
    runs, files, archived = snap["runs"], snap["files"], snap["archived"]
    lines += ["", "Snapshot",
              f"  Runs: n={_n(runs['n'])} unknown={_n(runs['unknown'])} (ledgered {_n(runs['ledgered'])}, "
              f"legacy {_n(runs['legacy'])}, empty {_n(runs['empty'])})",
              f"  Files: n={files['n']} unknown={_n(files['unknown'])} "
              f"({_counts(files['by_status'], ('used', 'archived', 'non-evidence', 'malformed'))}"
              + (f"; malformed: {_counts(files['malformed_reasons'])}" if files["malformed_reasons"] else "") + ")",
              f"  Archived records: n={archived['n']} unknown={_n(archived['unknown'])}, provenance unresolved; "
              f"excluded from tables 1-4; fingerprint failures {archived['fingerprint_failures']}"]
    if snap["unlisted_directories"]:
        lines.append(f"  Directories that could not be listed: {', '.join(snap['unlisted_directories'])}; "
                     "artifact counts below are lower bounds")
    flight = snap["in_flight"]
    lines.append(f"  In-flight operations ({flight['label']}): running {flight['running']} | operations "
                 f"n={flight['n']} unknown={flight['unknown']} | ledgers n={flight['ledgers']['n']} "
                 f"unknown={flight['ledgers']['unknown']}")
    by_run = {}
    for op in flight["operations"]:
        by_run.setdefault(op["run"], []).append(f"{_label(op['op_id'])} {_label(op['kind'])} {_label(op['member'])}")
    lines += [f"    {run}: {'; '.join(ops)}" for run, ops in by_run.items()]
    log = snap["event_log"]
    lines.append(_log_line("Event log", log, "" if log["status"] != "present" else (
        f"{_counts(log['by_type'])}; duplicates collapsed {log['duplicates_collapsed']}, unsupported "
        f"{log['unsupported']}, malformed {log['malformed']}, trailing partial line {log['trailing_partial_line']}")))
    failures = snap["write_failures"]
    lines.append(_log_line("Write failures (lower bound)", failures, "" if failures["status"] != "present" else (
        f"malformed {failures['malformed']}, trailing partial line {failures['trailing_partial_line']}")))
    lines.append(f"  Snapshot digest: {snap['digest']}")

    incomplete = "" if snap["enumeration_complete"] else "; incomplete listing, counts are lower bounds"
    lines += ["", f"1. Worker completion (artifacts: current *.meta.json{incomplete})"]
    lines += _completion_lines(report["worker_completion_artifacts"], ("member",))
    lines += ["", "1b. Worker completion (events: dispatch.finished; not joined with 1)"]
    lines += _completion_lines(report["worker_completion_events"], ("member", "kind", "tier"))
    lines += ["", f"2. Integrity validation (artifacts: *.task.json, *.superseded-*.json{incomplete})"]
    lines += _integrity_lines(report["integrity_artifacts"])
    lines += ["", "2b. Integrity validation (events: task.classified; not joined with 2)"]
    lines += _integrity_lines(report["integrity_events"])

    verification = report["verification"]
    verdicts, journaled = verification["verdicts"], verification["journaled_reviews"]
    lines += ["", f"3. Verification: final verdicts per reviewer ({verdicts['label']}{incomplete})"]
    for row in [*verdicts["rows"], dict(verdicts["total"], reviewer="total")]:
        lines.append(f"  {row['reviewer']}: n={row['n']} unknown={row['unknown']} | {_counts(row['verdicts'])}")
    per_run = {}
    for row in verdicts["runs"]:
        per_run.setdefault(row["run"], []).append(f"{row['reviewer']} {row['verdict']} ({row['source']})")
    if per_run:
        lines.append("  per run:")
        lines += [f"    {run}: {', '.join(entries)}" for run, entries in per_run.items()]
    lines.append(f"3. Verification: review operations in chair.json ({journaled['label']}{incomplete}); "
                 f"ledgers n={journaled['ledgers']['n']} unknown={journaled['ledgers']['unknown']}, "
                 f"operations of unknown kind {journaled['operations_of_unknown_kind']}")
    for row in [*journaled["rows"], dict(journaled["total"], member="total")]:
        lines.append(f"  {_label(row['member'])}: n={row['n']} unknown={row['unknown']} | {_counts(row['statuses'])}")

    gates = report["gate_decisions"]
    lines += ["", f"4. Acceptance: final gate decision per run ({gates['label']}{incomplete})",
              f"  runs with a gate.json: n={gates['n']} unknown={gates['unknown']} | "
              f"{_counts(gates['decisions'], GATE_DECISIONS)} | no gate file {_n(gates['runs_without_gate_file'])}, "
              f"malformed gate file {gates['malformed_gate_files']}, runs not listed {_n(gates['runs_not_listed'])}"]
    lines += [f"    {row['run']}: {row['decision']}" for row in gates["runs"]]

    lines += ["", "Unknown"]
    lines += [f"  {row['item']}: unknown. {row['reason']}" for row in report["unknown"]]
    lines += ["", "Limitations"] + [f"  - {text}" for text in report["limitations"]]
    return "\n".join(lines) + "\n"


# -- command -------------------------------------------------------------------------------------

def add_command(sub) -> None:
    parser = sub.add_parser("report", help="read-only evidence report over this repository's run artifacts "
                                           "and production events")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--run", metavar="GLOB", help="only run folders whose name matches this glob")


def run(args, *, git_executable: str, workspace: Path | None = None) -> int:
    workspace = Path.cwd() if workspace is None else workspace
    # resolve_primary_checkout() words its own warning for telemetry; this command words its own.
    with contextlib.redirect_stderr(io.StringIO()):
        checkout = council_events.resolve_primary_checkout(workspace, git_executable)
    if checkout is None:
        print(f"council report: cannot determine the main checkout for {workspace}; run it inside a Git "
              "repository.", file=sys.stderr)
        return 2
    report = build_report(checkout, getattr(args, "run", None))
    if getattr(args, "json", False):
        print(render_json(report))
    else:
        print(render_text(report, checkout), end="")
    return 0
