"""Runtime supervisor for Council sessions (no model and no agent involved).

The supervisor only calls ``session.tick`` and waits (see docs/plans/chairman-succession.md).
"""
from __future__ import annotations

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
        path = folder / "runtime.log"
        try:
            if path.stat().st_size >= LOG_BYTES:
                os.replace(path, folder / "runtime.log.1")
        except FileNotFoundError:
            pass
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{_utc(now)} {text}\n")
    except Exception:
        pass


def _write_status(session, status):
    try:
        folder = Path(session.folder)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "runtime.json"
        temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        temp.write_text(json.dumps(status, sort_keys=True), encoding="utf-8")
        os.replace(temp, path)
    except Exception:
        pass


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
        if due:
            _write_status(session, status)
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
