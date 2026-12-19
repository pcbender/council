"""Runtime supervisor for Council sessions (no model and no agent involved).

The supervisor only calls ``session.tick`` and waits (see docs/plans/chairman-succession.md).

Process containment limit: on Windows, ``council_process`` gives each key its own private
WMI-launched job object, so killing a detached supervisor does not kill the chairs it started.
On Linux, ``council_process`` sets ``PR_SET_CHILD_SUBREAPER`` on a detached supervisor's host,
which adopts orphaned chair hosts started under it; stopping the supervisor's host via
``council_process.stop`` can therefore signal those chair hosts (and mark the supervisor host
as escaped), while killing only the supervisor Python process leaves them running.
"""
from __future__ import annotations

import contextlib
import json
import math
import os
import time
from datetime import datetime, timezone
from pathlib import Path

DEFAULTS = {
    "SUCCESSION": 1.0,
    "INITIALIZING": 1.0,
    "REACTIVATING": 1.0,
    "STOPPING": 1.0,
    "RUNNING": 15.0,
    "BLOCKED": 60.0,
    "HIBERNATING": 60.0,
    "PAUSED": 5.0,
}
FINAL = ("COMPLETED", "CANCELLED")
REFRESH_SECONDS = 30.0
LOG_BYTES = 1024 * 1024
MAX_BACKOFF = 300.0
LOCK_NAME = "supervisor.lock"
STATUS_NAME = "runtime.json"
LOG_NAME = "runtime.log"


def lock_path(folder: Path | str) -> Path:
    return Path(folder) / LOCK_NAME


def status_path(folder: Path | str) -> Path:
    return Path(folder) / STATUS_NAME


def read_status(folder: Path | str) -> dict | None:
    """Return the parsed supervisor status file, or None if missing or unreadable."""
    for attempt in range(10):
        try:
            data = json.loads(status_path(folder).read_text(encoding="utf-8"))
        except PermissionError:  # Windows: the supervisor is replacing the file
            if attempt < 9:
                time.sleep(0.05)
        except (OSError, UnicodeError, ValueError):
            return None
        else:
            return data if isinstance(data, dict) else None
    return None


@contextlib.contextmanager
def acquire_lock(core, folder: Path | str, timeout: float = 0.2):
    """Hold the session's OS supervisor lock for the life of the supervisor loop."""
    with core._file_lock(lock_path(folder), timeout=timeout, required=True):
        yield


def lock_held(core, folder: Path | str) -> bool:
    """Return True if another process currently holds the session's supervisor OS lock."""
    path = lock_path(folder)
    if not path.exists():
        return False
    try:
        with core._file_lock(path, timeout=0, required=True, create=False):
            return False
    except TimeoutError:
        return True
    except OSError:
        return False


def _limit(limits, key, default):
    if not isinstance(limits, dict):
        return default
    value = limits.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return float(value)


def pause_before_next(state, record, now, limits):
    """Seconds to wait before the next tick; always positive and finite."""
    key = "PAUSED" if record.get("paused") else state
    if key not in DEFAULTS:
        return 1.0
    wait = _limit(limits, key, DEFAULTS[key])
    if key == "HIBERNATING":
        wake_at = record.get("wake_at")
        if isinstance(wake_at, (int, float)) and not isinstance(wake_at, bool) and math.isfinite(wake_at):
            remaining = wake_at - now
            if math.isfinite(remaining):
                wait = min(wait, max(1.0, remaining))
    if not math.isfinite(wait) or wait <= 0:
        return 1.0
    return float(wait)


def _backoff(errors):
    return float(min(MAX_BACKOFF, 2 ** min(errors - 1, 20)))


def _utc(now):
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_error(exc):
    text = f"{type(exc).__name__}: {exc}"
    for old, new in (("\r\n", " "), ("\r", " "), ("\n", " ")):
        text = text.replace(old, new)
    return text[:300]


def _log(session, now, text):
    try:
        folder = Path(session.folder)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / LOG_NAME
        try:
            if path.stat().st_size >= LOG_BYTES:
                os.replace(path, folder / f"{LOG_NAME}.1")
        except FileNotFoundError:
            pass
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{_utc(now)} {text}\n")
    except Exception:
        pass


def _write_status(session, status) -> bool:
    """False when the file still holds the previous status, so that the caller tries again."""
    temp = None
    try:
        folder = Path(session.folder)
        folder.mkdir(parents=True, exist_ok=True)
        path = status_path(folder)
        temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        temp.write_text(json.dumps(status, sort_keys=True), encoding="utf-8")
        for attempt in range(20):
            try:
                os.replace(temp, path)
                return True
            except PermissionError:  # Windows: a reader briefly holds the file open
                if attempt < 19:
                    time.sleep(0.05)
    except Exception:
        pass
    finally:  # also when a retry is interrupted; after a successful replace there is nothing left to remove
        if temp is not None:
            with contextlib.suppress(OSError):
                temp.unlink()
    return False


def run(session, make_agents, *, clock=time.time, sleep=time.sleep, limits=None, max_ticks=None):
    """Tick the session until it finishes; return a process exit code."""
    started_at = clock()
    status = {
        "pid": os.getpid(),
        "started_at": started_at,
        "last_tick_at": None,
        "state": None,
        "errors_in_a_row": 0,
        "next_tick_at": None,
    }
    written = {"at": None, "state": None, "errors": None}

    def flush(now, force=False):
        age = None if written["at"] is None else now - written["at"]
        due = (force or written["at"] is None or status["state"] != written["state"]
               or status["errors_in_a_row"] != written["errors"]
               or age < 0 or age >= REFRESH_SECONDS)
        if due and _write_status(session, status):
            written.update(at=now, state=status["state"], errors=status["errors_in_a_row"])

    agents = None
    attempts = 0
    errors = 0
    last_state = None

    while True:
        if max_ticks is not None and attempts >= max_ticks:
            return 4
        attempts += 1
        try:
            if agents is None:
                agents = make_agents()
            result = session.tick(agents)
            now = clock()
            if result == "busy":
                if attempts == 1:
                    return 3
                state = last_state
            else:
                state = result
                if state != last_state:
                    _log(session, now, f"STATE {state}")
                    last_state = state
            if result in FINAL:
                status.update(last_tick_at=now, state=state, errors_in_a_row=0, next_tick_at=None)
                flush(now, force=True)
                return 0
            record = session.read()
            delay = pause_before_next(state, record, now, limits)
            errors = 0
            status.update(last_tick_at=now, state=state, errors_in_a_row=0, next_tick_at=now + delay)
            flush(now)
        except Exception as exc:
            agents = None
            errors += 1
            now = clock()
            _log(session, now, f"ERROR {_clean_error(exc)}")
            delay = _backoff(errors)
            status.update(last_tick_at=now, state=last_state, errors_in_a_row=errors,
                          next_tick_at=now + delay)
            flush(now)
        if max_ticks is not None and attempts >= max_ticks:
            return 4
        sleep(delay)
