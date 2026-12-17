"""Live quota readings for session chairs (see docs/plans/phase-3-real-chairs.md, "Quota").

Probes use no model turns but can take seconds, so they run in background threads and `reading` answers at once
from the last live snapshot and the shared history. `council_registry` judges how much an ageing snapshot is worth.
"""
from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from pathlib import Path

import council_registry
from council_session import _patiently

DUE_SECONDS = 180.0
SOON_SECONDS = 60.0  # near the threshold, and after a failed probe
NEAR_SECONDS = 10 * 60.0
HUNG_SECONDS = 60.0
HISTORY_NAME = "quota-history.json"


class _Member:
    def __init__(self, account: str, model: str):
        self.account, self.model = account, model
        self.snapshot, self.expired = None, False
        self.begun = self.ended = self.live = 0  # numbers of the last probe that began, ended and gave a live reading
        self.running, self.since, self.tried = 0, 0.0, None


class QuotaMonitor:
    def __init__(self, folder, members: dict, probe, *, soft_percent=90, clock=time.time, log=None):
        self.path = Path(folder) / HISTORY_NAME
        self.probe, self.soft_percent, self.clock = probe, soft_percent, clock
        self.log = log or (lambda text: None)
        self.members = {}
        for name, row in members.items():
            if not all(isinstance(row.get(k), str) and row[k].strip() for k in ("account", "model")):
                raise ValueError(f"{name} needs an account and a model.")  # shared buckets are matched by model
            self.members[name] = _Member(row["account"], row["model"])
        self._changed, self._saving, self._closed = threading.Condition(), threading.Lock(), False
        try:
            history = json.loads(_patiently(lambda: self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            history = []
        self.history = history if isinstance(history, list) else []

    def reading(self, name: str) -> dict:
        """What is known now, for `council_session`. Never waits for a probe."""
        with self._changed:
            row, now = self.members[name], self.clock()
            result = self._read(name, now)
            if (row.tried is None or not 0 <= now - row.tried < self._interval(row, result, now)
                    or any(p["last_reset"] is not None and row.tried < p["last_reset"] for p in result["pools"])):
                self._begin(name)
            return result

    def refresh(self, name: str, timeout: float) -> bool:
        """True when a probe that began after this call gave a live reading within `timeout` seconds."""
        deadline = time.monotonic() + timeout
        with self._changed:
            row = self.members[name]
            wanted = row.begun + 1
            while row.ended < wanted:
                left = deadline - time.monotonic()
                if self._closed or left <= 0:
                    return False
                self._begin(name)
                self._changed.wait(min(left, 1.0))  # look again, in case the probe hangs and must be replaced
            return row.live >= wanted

    def close(self) -> None:
        """Nothing is probed or written after this returns. A hung probe is left behind, not waited for."""
        with self._changed:
            self._closed = True
            self._changed.notify_all()
        with self._saving:
            pass

    # The methods below are called with the lock held, except `_run` and `_save`.
    def _read(self, name: str, now: float) -> dict:
        row = self.members[name]
        result = council_registry.reading(name, row.account, row.model, row.snapshot, self.history, now)
        return dict(result, auth="expired") if row.expired else result

    def _interval(self, row: _Member, result: dict, now: float) -> float:
        if row.live < row.ended:
            return SOON_SECONDS
        for pool in result["pools"]:
            full_at = council_registry.exhausts_at(self.history, pool["id"], self.soft_percent, now)
            if (pool["used"] or 0) >= self.soft_percent or (full_at is not None and full_at <= now + NEAR_SECONDS):
                return SOON_SECONDS
        return DUE_SECONDS

    def _begin(self, name: str) -> None:
        row, now = self.members[name], self.clock()
        if self._closed or (row.running and 0 <= now - row.since <= HUNG_SECONDS):
            return
        row.begun += 1  # a hung probe keeps its old number, so its late result is ignored
        row.running, row.since = row.begun, now
        threading.Thread(target=self._run, args=(name, row.begun), name=f"quota-{name}", daemon=True).start()

    def _run(self, name: str, number: int) -> None:
        row = self.members[name]
        try:
            snapshot = self.probe(name)
            seen = council_registry.reading(name, row.account, row.model, snapshot, (), self.clock())
            expired = seen["auth"] == "expired"
            works = not expired and isinstance(snapshot, dict) and snapshot.get("status") == "live"
            # A live answer without this model's pools must not replace one that had them.
            live = works and any(p["confidence"] == "measured" for p in seen["pools"])
        except Exception as exc:
            snapshot, expired, works, live = None, False, False, False
            self.log(f"quota probe for {name} failed ({type(exc).__name__})")
        with self._changed:
            if row.running != number:
                return
            row.running, row.ended, row.tried = 0, number, self.clock()
            if live:
                row.snapshot, row.live = snapshot, number
                self.history = council_registry.remember(self.history, self._read(name, row.tried), row.tried)
            # Only a live answer proves a login works again; a failed probe says nothing about it.
            row.expired = expired or (row.expired and not works)
            self._changed.notify_all()
        if live:
            self._save()

    def _save(self) -> None:
        with self._saving:  # one writer at a time, each with the newest history
            with self._changed:
                if self._closed:
                    return
                history = self.history
            temp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                temp.write_text(json.dumps(history), encoding="utf-8")
                _patiently(lambda: os.replace(temp, self.path))
            except (OSError, ValueError) as exc:
                self.log(f"quota history was not saved ({type(exc).__name__})")
                with contextlib.suppress(OSError):
                    temp.unlink()
