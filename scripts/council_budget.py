"""Cross-process OpenRouter admission. Amounts on disk are integer microdollars."""
from __future__ import annotations

import hashlib
import http.client
import json
import math
import re
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

SCALE = 1_000_000
LIMITS = dict(task=3_000_000, run=10_000_000, day=15_000_000, week=50_000_000, month=50_000_000)
FLOOR = 5 * SCALE


class BudgetError(ValueError):
    pass


def amount(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise BudgetError("Missing or invalid OpenRouter cost.")
    return math.ceil(value * SCALE)


def balance(key):
    connection = http.client.HTTPSConnection("openrouter.ai", timeout=8)
    try:
        connection.request("GET", "/api/v1/credits", headers={"Authorization": "Bearer " + key})
        response = connection.getresponse()
        if response.status != 200:
            raise BudgetError("OpenRouter balance unavailable.")
        data = json.loads(response.read(65536))["data"]
        return amount(data["total_credits"]) - amount(data["total_usage"])
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as exc:
        raise BudgetError("OpenRouter balance unavailable.") from exc
    finally:
        connection.close()


def estimate(body):
    # Price ceilings in USD per million tokens. Reserve one prompt token per
    # encoded byte plus framing overhead, and the entire output allowance.
    body["provider"] = {"max_price": {"prompt": 1, "completion": 4, "request": 0}}
    return len(json.dumps(body).encode()) + 8192 + 4 * body["max_output_tokens"]


class Budget:
    def __init__(self, core, folder, task_id):
        self.core = core
        self.path = core._state_file().parent / "swarm" / "budget.json"
        self.run = hashlib.sha256(str(Path(folder).resolve()).casefold().encode()).hexdigest() if folder else None
        self.task = task_id

    def _lock(self):
        return self.core._file_lock(self.path.with_suffix(".lock"), required=True)

    def _read(self):
        try:
            entries = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if not isinstance(entries, dict) or any(
                not isinstance(e, dict) or not {"run", "task", "at", "amount", "state"} <= e.keys()
                or e["state"] not in ("reserved", "spent", "uncertain")
                or type(e["amount"]) is not int or e["amount"] < 0
                or type(e["at"]) not in (int, float) for e in entries.values()):
            raise BudgetError("Invalid budget ledger. Paid dispatch paused.")
        return entries

    def _save(self, entries):
        self.core._write_utf8_atomic(self.path, json.dumps(entries, separators=(",", ":")))

    def _totals(self, entries):
        now = time.time()
        today = datetime.fromtimestamp(now).date()
        totals = {k: dict(spent=0, reserved=0, uncertain=0) for k in LIMITS
                  if (k != "run" or self.run) and (k != "task" or self.task)}
        for e in entries.values():
            day = datetime.fromtimestamp(e["at"]).date()
            applies = dict(task=e["run"] == self.run and e["task"] == self.task,
                           run=e["run"] == self.run, day=day == today, week=now-e["at"] < 604800,
                           month=(day.year, day.month) == (today.year, today.month))
            for k, values in totals.items():
                if applies[k] or (e["state"] == "reserved" and k in ("day", "week", "month")):
                    values[e["state"]] += e["amount"]
        return totals

    def report(self):
        with self._lock():
            totals = self._totals(self._read())
        return {k: {**{field: n / SCALE for field, n in values.items()}, "limit": LIMITS[k] / SCALE,
                    "remaining": max(0, LIMITS[k] - sum(values.values())) / SCALE,
                    "warning": sum(values.values()) * 4 >= LIMITS[k] * 3} for k, values in totals.items()}

    def reserve(self, key, body):
        # An ID that changes when stored would never match its own earlier charges.
        if not self.run or not isinstance(self.task, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", self.task):
            raise BudgetError("A paid request needs a run and a task ID as Swarm creates it.")
        cost = estimate(body)
        with self._lock():
            entries = self._read()
            totals = self._totals(entries)
            for scope, values in totals.items():
                projected = sum(values.values()) + cost
                if projected > LIMITS[scope]:
                    raise BudgetError(f"OpenRouter {scope} budget would be exceeded.")
                if projected * 4 >= LIMITS[scope] * 3:
                    print(f"OpenRouter {scope} budget at least 75% committed.", file=sys.stderr)
            # The provider's balance can lag: charges just settled, or never confirmed, may be missing from it.
            unseen = totals["week"]["reserved"] + totals["week"]["uncertain"] + sum(
                e["amount"] for e in entries.values() if e["state"] == "spent" and time.time() - e["at"] < 600)
            if balance(key) - unseen - cost < FLOOR:
                raise BudgetError("OpenRouter must retain $5 in credits.")
            token = uuid.uuid4().hex
            entries[token] = dict(run=self.run, task=self.task, at=time.time(), amount=cost, state="reserved")
            self._save(entries)
        return token

    def settle(self, token, cost):
        with self._lock():
            entries = self._read()
            entry = entries[token]
            if entry["state"] != "reserved":
                raise BudgetError("Reservation already settled.")
            try:
                actual = amount(cost)
            except BudgetError:
                entry.update(state="uncertain", at=time.time())
                self._save(entries)
                raise BudgetError("Unconfirmed charge. Reservation counted conservatively.")
            exceeded = actual > entry["amount"]
            entry.update(state="spent", amount=actual, at=time.time())
            self._save(entries)
            if exceeded:
                raise BudgetError("Reported cost exceeded reservation. Paid round stopped.")
