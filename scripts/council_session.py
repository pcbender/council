"""Council sessions: work that outlives any chairman (see docs/plans/chairman-succession.md).

`Session.tick` is the whole runtime step. It observes, takes at most one step and saves, so a runtime that
dies anywhere simply ticks again. Effects on agents are idempotent and happen outside the state lock.
No model is called here; the command line lives in council_session_cli.py and the loop in council_supervisor.py.

An agent adapter provides:
  status() -> {"auth": "ok"|"expired", "pools": [{"id", "used", "resets_at", "confidence"}]}
  start(brief, key)          the same key never starts a second process
  alive(key) -> bool         False once the chair's program ended, even if it left a helper; stop() covers that
  request_checkpoint(key)    may be repeated for one key after a crash, so it must be harmless to repeat
  stop(key) -> bool          True only when nothing started under key is left, even if start() failed or
                             its caller died. The engine records the key before it calls start().
`Session.work` starts, checks and stops requested work by the same rules; `outcome(id)` is its result, or None.

`gate_passed` is the caller's claim. Whatever wires this to real merges must verify the gate record itself.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import time
import unicodedata
import uuid
from fractions import Fraction
from pathlib import Path

STATES = ("INITIALIZING", "RUNNING", "SUCCESSION", "HIBERNATING", "REACTIVATING", "BLOCKED", "COMPLETED", "CANCELLED")
FINAL = ("COMPLETED", "CANCELLED")
# What the owner may delegate, with the limit each grant must set. Anything else is never delegated.
ACTIONS = {"merge": "branch", "push": "branch", "release": "version", "spend": "amount"}
MANDATE = {"soft_percent": 90, "margin_percent": 5, "checkpoint_seconds": 120, "start_seconds": 660,
           "stop_seconds": 60, "lease_seconds": 1800, "cooldown_seconds": 600, "recheck_seconds": 900}
# One step of work the chair may ask for, with the details each must state. `dispatch` opens the task's run and the
# others continue it. The chair never supplies a path, a flag or an epoch.
WORK = {"dispatch": ("member", "tier", "brief"), "answer": ("text",), "resume": (), "review": (), "gate": (),
        "approve": ("fingerprint",), "return": ("fingerprint", "text"), "reconcile_op": ("op_id", "note"),
        "commit": ("message",)}
REPEATS = 3  # failures of one step in a row, without progress, before a chair must do something else
WRITE_WORK = frozenset({"dispatch", "answer", "resume", "return", "commit"})
STRIKES = 3  # consecutive doubtful observations before a working chair is replaced
FAILURES = 4  # consecutive failures before a member waits for the owner instead of another try
CONFIDENCE = {"measured": 0, "estimated": 1, "unknown": 2}


class SessionError(RuntimeError):
    pass


def _names(values, what: str) -> list[str]:
    """A plain string here would silently become a list of its letters, and 1 would collide with "1" in JSON."""
    values = [] if isinstance(values, str) else list(values)
    if not values or not all(isinstance(v, str) and v.strip() for v in values):
        raise SessionError(f"{what} must be a list of non-empty names.")
    return values


def _micros(amount) -> int:
    """Money as whole millionths, so that sums are exact."""
    try:
        value = Fraction(str(amount)) * 1_000_000
        if value > 0 and value.denominator == 1:
            return int(value)
    except (ValueError, ZeroDivisionError):
        pass
    raise SessionError("An amount must be a positive number with at most six decimals.")


def _finite(value) -> bool:
    """A usable percentage or time. Comparing, unlike math.isfinite, also works for an integer of any size."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) < 1e15


def _plain(value) -> str:
    """Text from outside, safe to store and to show."""
    return str(value)[:500].encode("utf-8", "replace").decode("utf-8")


def _reading(raw) -> dict:
    """An adapter's report, with every malformed part made harmless and valid evidence kept."""
    if not isinstance(raw, dict):
        return {"error": "unreadable status", "pools": []}
    pools = []
    for pool in raw["pools"] if isinstance(raw.get("pools"), (list, tuple)) else ():
        if isinstance(pool, dict) and isinstance(pool.get("id"), str):
            used, resets, trust = pool.get("used"), pool.get("resets_at"), pool.get("confidence", "measured")
            pid = str.encode(pool["id"], "utf-8", "surrogatepass").hex()
            uval = (float(used) if isinstance(used, float) else int(used)) if _finite(used) else None
            rval = (float(resets) if isinstance(resets, float) else int(resets)) if _finite(resets) else None
            conf = next((c for c in CONFIDENCE if uval is not None and trust == c), "unknown")
            pools.append({"id": pid, "label": _plain(pool["id"]), "used": uval, "resets_at": rval, "confidence": conf})
    error = raw.get("error")
    return {"auth": "expired" if raw.get("auth") == "expired" else None, "pools": pools,
            "error": (_plain(error).strip() or type(error).__name__) if error else None}


def assess(session: dict, readings: dict, now: float) -> dict[str, dict]:
    """Eligibility of each mandated chair. Members that share a pool share its worst reading."""
    pools: dict[str, dict] = {}
    for reading in readings.values():
        for pool in reading["pools"]:
            if pool.get("resets_at") and pool["resets_at"] <= now:
                pool = dict(pool, used=None, confidence="unknown")  # measured before its own reset
            worst = pools.get(pool["id"])
            if worst is None or (-1 if pool["used"] is None else pool["used"]) > (
                    -1 if worst["used"] is None else worst["used"]):
                pools[pool["id"]] = pool
    rows, mandate = {}, session["mandate"]
    for name in mandate["chairs"]:
        # A newcomer needs some headroom, or it would hand off again at once. It stays one until it has started.
        lease = session["lease"] or {}
        current = name == lease.get("chair") and lease.get("started")
        limit = mandate["soft_percent"] - (0 if current else mandate["margin_percent"])
        reading = readings.get(name) or {"error": "no adapter"}
        mine = [pools[p["id"]] for p in reading.get("pools", ())]
        known = [p for p in mine if p["used"] is not None]
        spent = [p for p in known if p["used"] >= limit]
        row = {"name": name, "eligible": False, "kind": "", "reason": "", "recovers_at": None,
               "used": max((p["used"] for p in known), default=None),
               "confidence": max((p.get("confidence", "measured") for p in mine), key=CONFIDENCE.get,
                                 default="unknown")}
        cooldown = session["cooldowns"].get(name, 0)
        if reading.get("error"):
            row.update(kind="config", reason=reading["error"])
        elif reading.get("auth") == "expired":
            row.update(kind="auth", reason="login expired")
        elif spent:
            resets = [p.get("resets_at") for p in spent]
            labels = ", ".join(p.get("label") or p["id"] for p in spent)
            row.update(kind="quota", reason=_plain(f"{labels} at {row['used']:.4g}%, limit {limit:g}%"),
                       recovers_at=None if None in resets else max(resets))
        elif session["failures"].get(name, 0) >= FAILURES:
            row.update(kind="failing", reason=f"failed {session['failures'][name]} times in a row as chair")
        elif cooldown > now:
            row.update(kind="cooldown", reason="recently failed as chair", recovers_at=cooldown)
        else:
            row["eligible"] = True
        rows[name] = row
    return rows


def select(session: dict, rows: dict[str, dict]) -> str | None:
    """The next chair. Members the open change still needs as reviewers go last; unknown quota after measured."""
    order = session["mandate"]["chairs"]
    ready = [r for r in rows.values() if r["eligible"]]
    ready.sort(key=lambda r: (r["name"] != session["override"], r["name"] in session["reviewers"],
                              CONFIDENCE[r["confidence"]], r["used"] or 0, order.index(r["name"])))
    return ready[0]["name"] if ready else None


def ready_tasks(session: dict) -> list[str]:
    """Open work that waits neither for another task nor for the owner's approval."""
    tasks, queued = session["tasks"], {a["task"] for a in session["actions"] if a["status"] == "queued"}
    return [t for t, item in tasks.items() if item["status"] == "open" and t not in queued
            and all(tasks[n]["status"] == "done" for n in item["needs"])]


def _patiently(action):
    """Windows refuses to open or replace a file for the moment another process uses it."""
    for attempt in range(40):
        try:
            return action()
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.05)


def _text(value, what: str, *, plain: bool = False) -> None:
    """Refuse a value that is not text. A plain text has no control or format character other than a line break or
    tab, so that it shows the owner exactly what is stored."""
    if not isinstance(value, str) or not value.strip():
        raise SessionError(f"{what} must be text.")
    if plain and any(unicodedata.category(c).startswith("C") for c in value if c not in "\n\t"):
        raise SessionError(f"{what} must be plain text: no control, format or escape characters.")


class Session:
    def __init__(self, core, folder: Path, clock=time.time, work=None):
        self.core, self.folder, self.clock = core, Path(folder), clock
        self.work = work  # runs the requested work; only the supervisor has one (see council_work.Work)
        self.path = self.folder / "session.json"

    # -- records ------------------------------------------------------------
    @classmethod
    def create(cls, core, folder: Path, checkout: Path, objective: str, chairs, *, constraints=(),
               clock=time.time, **limits) -> "Session":
        unknown, chairs = set(limits) - set(MANDATE), _names(chairs, "Chairs")
        if not objective.strip() or len(set(chairs)) != len(chairs) or unknown:
            raise SessionError("A session needs an objective, distinct chairs and known limits.")
        self = cls(core, folder, clock)
        self.folder.mkdir(parents=True, exist_ok=True)  # a crash may have left it without a session
        with core._file_lock(self.folder / "session.lock", timeout=60, required=True):
            if self.path.exists():
                raise SessionError(f"{self.folder} already holds a session.")
            self._save({"version": 1, "id": uuid.uuid4().hex, "checkout": str(checkout), "state": "INITIALIZING",
                        "objective": objective, "constraints": list(constraints), "decisions": [], "questions": [],
                        "tests": [], "tasks": {}, "assignments": {}, "actions": [], "grants": {}, "reviewers": [],
                        "released_runs": [],
                        "mandate": {"chairs": list(chairs), **MANDATE, **limits}, "override": None, "paused": False,
                        "epoch": 0, "lease": None, "transition": None, "checkpoint": None, "processes": [],
                        "cooldowns": {}, "failures": {}, "strikes": 0, "readings": {}, "resources": {}, "workspace": None, "wake_at": None, "recovers_at": None,
                        "blocked": None, "journal": []})
        return self

    def read(self) -> dict:
        try:
            data = json.loads(_patiently(lambda: self.path.read_text(encoding="utf-8")))
            if data["version"] != 1 or data["state"] not in STATES:
                raise ValueError("unsupported version or state")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise SessionError(f"Cannot read session {self.path}: {exc}") from exc
        return data

    def _save(self, s: dict) -> None:
        # Text that changes when stored could come back as another task's or branch's name, and take its grant.
        try:
            data = json.dumps(s, indent=1, ensure_ascii=False, allow_nan=False).encode("utf-8")
            if json.loads(data) != s:
                raise ValueError("it would read back differently")
        except (TypeError, ValueError) as exc:
            raise SessionError(f"This cannot be stored exactly: {exc}") from exc
        tmp = self.path.with_name(f".session.{os.getpid()}.tmp")
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())  # a session must survive a reboot, not only a crash
            _patiently(lambda: self.core._replace_file(tmp, self.path))
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise

    @contextlib.contextmanager
    def _txn(self):
        with self.core._file_lock(self.folder / "session.lock", timeout=60, required=True):
            s = self.read()
            yield s
            self._save(s)

    def _note(self, s: dict, event: str, **details) -> None:
        # In the same file as the state, so history and state can never disagree after a crash.
        s["journal"].append({"at": self.clock(), "event": event, "epoch": s["epoch"], **details})

    def _authorize(self, s: dict, chair: str, epoch: int, *, during_succession: bool = False) -> None:
        if reason := self.core.session_lease_valid(s, chair, epoch, self.clock(),
                                                  during_succession=during_succession):
            raise SessionError(reason)
        s["lease"]["renewed_at"] = self.clock()

    def _expired(self, s: dict) -> bool:
        return self.clock() - s["lease"]["renewed_at"] >= s["mandate"]["lease_seconds"]

    # -- the chair's commands -----------------------------------------------
    def acknowledge(self, chair: str, epoch: int) -> None:
        """A started chair says it has restored context and is ready."""
        with self._txn() as s:
            self._authorize(s, chair, epoch, during_succession=True)
            s["lease"]["acknowledged"] = True

    def renew(self, chair: str, epoch: int) -> None:
        """Any command proves the chair is working; this one does only that."""
        with self._txn() as s:
            self._authorize(s, chair, epoch, during_succession=True)

    def step_down(self, chair: str, epoch: int, reason: str) -> None:
        """The chair cannot go on, for example because its login expired. Another is chosen without waiting for proof."""
        with self._txn() as s:
            self._authorize(s, chair, epoch, during_succession=True)
            self._note(s, "chair stepped down", chair=chair, reason=_plain(reason))
            if s["state"] == "RUNNING":  # during a succession the runtime sees it exit, and acts by stage
                self._failed(s, chair, _plain(reason))
                self._begin(s, _plain(reason), "SELECT")
                s["transition"]["lost"] = True

    def record(self, chair: str, epoch: int, kind: str, value) -> None:
        if kind not in ("decisions", "questions", "tests"):
            raise SessionError(f"Unknown record: {kind}")
        _text(value, "A record")  # objects in `decisions` are the owner's answers, which only `answer` writes
        with self._txn() as s:
            self._authorize(s, chair, epoch, during_succession=True)
            s[kind].append(value)

    def checkpoint(self, chair: str, epoch: int, notes: str = "") -> None:
        with self._txn() as s:
            self._authorize(s, chair, epoch, during_succession=True)
            s["checkpoint"] = {"chair": chair, "epoch": epoch, "at": self.clock(), "notes": notes}

    def add_task(self, chair: str, epoch: int, task: str, title: str, *, phase: str = "", needs=()) -> None:
        with self._txn() as s:
            self._authorize(s, chair, epoch)
            _names([task], "Task ids")
            if isinstance(needs, str) or task in s["tasks"] or not set(needs) <= set(s["tasks"]):
                raise SessionError(f"Task {task} exists or needs an unknown task.")
            s["tasks"][task] = {"title": title, "phase": phase, "needs": list(needs), "status": "open", "result": None}

    def finish_task(self, chair: str, epoch: int, task: str, result: str) -> None:
        with self._txn() as s:
            self._authorize(s, chair, epoch)
            if task not in ready_tasks(s):
                raise SessionError(f"Task {task} is unknown, done, or waits for other work or an approval.")
            if self._unsettled(s, task):
                raise SessionError(f"Task {task} still has work that is running or was not reconciled.")
            s["tasks"][task].update(status="done", result=result)
            for row in s["actions"]:
                if row["task"] == task and row["status"] == "approved":
                    self._release(s, row, "withdrawn")  # the approval ends with its work item
            self._settle_queued(s)

    @staticmethod
    def _unsettled(s: dict, task: str) -> bool:
        return any(a["task"] == task and a["status"] not in ("reported", "closed") for a in s["assignments"].values())

    def request_work(self, chair: str, epoch: int, task: str, kind: str, /, **details) -> str:
        """Record one step of work. The supervisor runs it outside the chair; nothing has started on return.

        Asking for the next step accepts that the chair has read the last one's result."""
        if kind not in WORK or set(details) != set(WORK[kind]) or not all(
                isinstance(v, str) and v.strip() for v in details.values()):
            raise SessionError(f"{kind} is not a step of work, or does not state exactly its details.")
        if kind == "commit":
            _text(details["message"], "A commit message", plain=True)
        if len(details.get("text", "")) > 20_000:
            raise SessionError("Keep an answer or feedback under 20,000 characters.")  # Windows limits a command line
        with self._txn() as s:
            self._authorize(s, chair, epoch)
            if task not in ready_tasks(s):
                raise SessionError(f"Task {task} is not ready.")
            if self._unsettled(s, task):
                raise SessionError(f"Task {task} has work that is running or must be reconciled first.")
            ident, item = uuid.uuid4().hex, s["tasks"][task]
            released = set(s.get("released_runs") or ())
            if kind == "dispatch":
                if item.get("run") and item["run"] in released:
                    raise SessionError(f"Task {task}'s run {item['run']} was released from this session.")
                if details["member"] == chair and details["tier"] != "fast":
                    raise SessionError(f"You are {chair}. Work you give yourself is for small changes: its tier must "
                                       "be fast. Give harder work to another member.")
                if item.get("run") and self._begun(s, item["run"]):
                    raise SessionError(f"Task {task} already has run {item['run']}; resume or reconcile it instead.")
                brief = details.pop("brief").encode("utf-8", "surrogatepass")
                details["brief_sha256"] = hashlib.sha256(brief).hexdigest()
                path = self.brief_path(ident)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(brief)  # before the record, which is what makes it count
                item["run"] = f"{s['id'][:8]}-{ident[:8]}"
            elif not item.get("run"):
                raise SessionError(f"Task {task} has no run yet; dispatch it first.")
            elif item["run"] in released:
                raise SessionError(f"Task {task}'s run {item['run']} was released from this session.")
            elif not (self._run_folder(s, item["run"]) / self.core.LEDGER_NAME).exists():
                raise SessionError(f"Task {task}'s dispatch did not create its run; dispatch it again.")
            if failure := self._repeated_failure(s, task, kind, details):
                raise SessionError(f"This step just failed {REPEATS} times, the last time with: {failure} Do something "
                                   "else, or ask the owner.")
            for row in s["assignments"].values():
                if row["task"] == task and row["status"] == "reported":
                    row["status"] = "closed"
            s["assignments"][ident] = {"task": task, "kind": kind, "details": details, "run": item["run"],
                                       "chair": chair, "epoch": epoch, "since": self.clock(), "status": "requested",
                                       "key": f"{s['id']}:work:{ident}", "launched": False, "doubts": 0,
                                       "result": None}
            return ident

    def brief_path(self, assignment: str) -> Path:
        return self.folder / "work" / f"{assignment}.brief.md"

    def reconcile(self, chair: str, epoch: int, assignment: str, note: str) -> None:
        """The chair inspected what interrupted or reported work left; the task can go on."""
        with self._txn() as s:
            self._authorize(s, chair, epoch)
            row = s["assignments"].get(assignment)
            if row is None or row["status"] not in ("interrupted", "reported") or not note.strip():
                raise SessionError("Only an interrupted or reported assignment is reconciled, with a note.")
            row.update(status="closed", note=note)

    def ask_owner(self, chair: str, epoch: int, question: str) -> None:
        """Stop the session until the owner answers. The chair's part ends here; whoever is chosen then continues."""
        _text(question, "A question", plain=True)
        with self._txn() as s:
            self._authorize(s, chair, epoch)
            if any(a["status"] in ("requested", "running") for a in s["assignments"].values()):
                raise SessionError("Work is still running. Wait for its result before you stop the session.")
            self._retire(s)
            self._block(s, "question", question)

    def complete(self, chair: str, epoch: int) -> None:
        with self._txn() as s:
            self._authorize(s, chair, epoch)
            if left := [t for t, item in s["tasks"].items() if item["status"] != "done"]:
                raise SessionError(f"Unfinished tasks: {', '.join(left)}.")
            self._end(s, "COMPLETED")

    # -- delegated actions ----------------------------------------------------
    def request_action(self, chair: str, epoch: int, task: str, action: str, *, gate_passed: bool, commit: str = "",
                       **details) -> dict:
        """The recorded request: `approved` when a grant covers it now, else `queued` for the owner."""
        if action not in ACTIONS or set(details) != {ACTIONS[action]} or (action != "spend" and not commit):
            raise SessionError(f"{action} cannot be delegated, or does not state exactly its commit and limit.")
        if not gate_passed:
            raise SessionError(f"{action} needs a passing gate on the exact change first.")
        if commit and not re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", commit):
            raise SessionError("Give the full commit ID. A name like HEAD could point elsewhere later.")
        if action == "spend":
            _micros(details["amount"])
        else:  # the owner is shown this inside a command to run
            limit, what = details[ACTIONS[action]], f"A {ACTIONS[action]}"
            _text(limit, what, plain=True)
            if "\t" in limit or limit.splitlines() != [limit]:
                raise SessionError(f"{what} must be on one line, without a tab.")
        with self._txn() as s:
            self._authorize(s, chair, epoch)
            if (s["tasks"].get(task) or {}).get("status") != "open":
                raise SessionError(f"Task {task} is not open, so no grant applies to it.")
            row = {"id": uuid.uuid4().hex, "task": task, "action": action, "commit": commit, "details": details,
                   "status": "queued", "grant": None}
            s["actions"].append(row)
            self._settle(s, row)
            return dict(row)

    def use_action(self, chair: str, epoch: int, action: str, commit: str = "") -> None:
        """Call immediately before acting. An approval works once, for its own commit, while its grant holds."""
        with self._txn() as s:
            self._authorize(s, chair, epoch)
            row = next((a for a in s["actions"] if a["id"] == action and a["status"] == "approved"), None)
            if row is None or row["commit"] != commit:
                raise SessionError("No unused approval for this exact action and commit.")
            if not self._holds(s, s["grants"][row["grant"]], row):
                self._release(s, row, "queued")
                self._settle(s, row)  # another grant may cover it by now
            valid = row["status"] == "approved"
            if valid:
                row["status"] = "used"
            self._note(s, "action used" if valid else "approval lapsed", action=row["action"], task=row["task"])
        if not valid:
            raise SessionError("The grant was revoked or has expired; the action waits for the owner again.")

    def withdraw_action(self, chair: str, epoch: int, action: str) -> None:
        with self._txn() as s:
            self._authorize(s, chair, epoch)
            row = next((a for a in s["actions"] if a["id"] == action and a["status"] == "queued"), None)
            if row is None:
                raise SessionError("No such queued action.")
            row["status"] = "withdrawn"

    def grant(self, actions, *, tasks=(), phase: str | None = None, limits: dict | None = None,
              expires: float | None = None) -> str:
        """Owner only. A phase covers the items it holds now, so later additions need their own grant."""
        limits, actions = limits or {}, _names(actions, "Actions")
        if tasks:
            tasks = _names(tasks, "Tasks")
        if "amount" in limits:
            _micros(limits["amount"])
        if expires is not None and not _finite(expires):
            raise SessionError("An expiry must be a time.")
        with self._txn() as s:
            covered = sorted({*tasks, *(t for t, i in s["tasks"].items() if phase and i["phase"] == phase)})
            if not set(actions) <= set(ACTIONS) or not covered or not set(covered) <= set(s["tasks"]):
                raise SessionError("A grant names delegable actions and existing work items.")
            if set(limits) != {ACTIONS[a] for a in actions} or not all(limits.values()):
                raise SessionError("A grant sets a branch for merge and push, a version for release, an amount for spend.")
            ident = uuid.uuid4().hex
            s["grants"][ident] = {"actions": list(actions), "tasks": covered, "limits": limits, "spent": 0,
                                  "expires": expires, "revoked": False}
            self._note(s, "grant", grant=ident, actions=list(actions), tasks=covered)
            self._settle_queued(s)
            return ident

    def revoke(self, grant: str) -> None:
        with self._txn() as s:
            if grant not in s["grants"]:
                raise SessionError("No such grant.")
            s["grants"][grant]["revoked"] = True
            self._note(s, "revoke", grant=grant)

    def _holds(self, s: dict, grant: dict, row: dict) -> bool:
        name = ACTIONS[row["action"]]
        return (not grant["revoked"] and not (grant["expires"] is not None and grant["expires"] <= self.clock())
                and s["tasks"][row["task"]]["status"] == "open"
                and row["action"] in grant["actions"] and row["task"] in grant["tasks"]
                and (name == "amount" or row["details"][name] == grant["limits"][name]))

    @staticmethod
    def _release(s: dict, row: dict, status: str) -> None:
        """Give back what an unused approval had set aside."""
        if row["action"] == "spend":
            s["grants"][row["grant"]]["spent"] -= _micros(row["details"]["amount"])
        row.update(status=status, grant=None)

    def _settle_queued(self, s: dict) -> None:
        for row in s["actions"]:
            if row["status"] == "queued":
                self._settle(s, row)

    def _settle(self, s: dict, row: dict) -> None:
        amount = _micros(row["details"]["amount"]) if row["action"] == "spend" else 0
        for ident, g in s["grants"].items():
            if self._holds(s, g, row) and (not amount or g["spent"] + amount <= _micros(g["limits"]["amount"])):
                g["spent"] += amount
                row.update(status="approved", grant=ident)
                self._note(s, "action approved", action=row["action"], task=row["task"], grant=ident)
                return

    # -- the owner's controls ---------------------------------------------------
    def cancel(self) -> None:
        with self._txn() as s:
            if s["state"] not in FINAL:
                self._end(s, "CANCELLED")

    def pause(self, paused: bool = True) -> None:
        with self._txn() as s:
            s["paused"] = paused
            self._note(s, "pause" if paused else "unpause")

    def prefer(self, chair: str | None) -> None:
        """Ask for this chair now, if it is eligible; None returns to the normal order."""
        with self._txn() as s:
            if chair is not None and chair not in s["mandate"]["chairs"]:
                raise SessionError(f"{chair} is not in this session's mandate.")
            s["override"] = chair

    def answer(self, text: str) -> None:
        """The owner answers the question that stopped the session. It stays on record as a decision."""
        _text(text, "An answer")
        with self._txn() as s:
            if s["state"] != "BLOCKED" or (s["blocked"] or {}).get("kind") != "question":
                raise SessionError("The session is not waiting for an answer.")
            s["decisions"].append({"question": s["blocked"]["reason"], "owner_answer": text})
            self._begin(s, "the owner answered", "SELECT", "REACTIVATING")

    def retry(self, chair: str) -> None:
        """The owner fixed a member that kept failing."""
        with self._txn() as s:
            s["failures"].pop(chair, None)
            s["cooldowns"].pop(chair, None)
            self._note(s, "retry", chair=chair)

    def release(self, run: str) -> None:
        """Owner only, after the session has ended: release a bound run back to ordinary hand chair control."""
        if not isinstance(run, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", run) or run in (".", ".."):
            raise SessionError(f"Invalid run name: {run!r}")
        with self.core._file_lock(self.folder / "session.lock", timeout=60, required=True):
            s = self.read()
            if s["state"] not in FINAL:
                raise SessionError("End or cancel the session before releasing a run.")
            if any(p.get("status") == "retiring" for p in s.get("processes") or ()):
                raise SessionError("Wait for retiring processes to stop before releasing a run.")
            for row in s["assignments"].values():
                if row["run"] == run and (row["status"] in ("requested", "running") or self._leftover(row)):
                    raise SessionError(f"Run {run} still has active or unstopped work.")
            run_dir = self._run_folder(s, run)
            if not (run_dir / self.core.LEDGER_NAME).exists():
                raise SessionError(f"Run {run} has no chair ledger.")
            ledger = self.core.load_ledger(run_dir)
            binding = ledger.get("session")
            already_released = run in (s.get("released_runs") or ())
            if binding is not None:
                if binding["id"] != s["id"]:
                    raise SessionError(f"Run {run} belongs to session {binding['id']}, not {s['id']}.")
                if any(o["status"] == "running" and self.core.op_live(run_dir, o) for o in ledger["ops"]):
                    raise SessionError(f"Run {run} still has a live operation.")
            elif not already_released:
                raise SessionError(f"Run {run} is not bound to this session.")
            if not already_released:
                s.setdefault("released_runs", []).append(run)
                self._note(s, "run released", run=run)
                self._save(s)
            if binding is not None:
                self.core.release_session_run(run_dir, s["id"])

    def _end(self, s: dict, state: str) -> None:
        self._retire(s)
        for row in s["assignments"].values():
            if row["status"] == "running" or self._leftover(row):
                s["processes"].append({"agent": f"work on {row['task']}", "key": row["key"], "epoch": row["epoch"],
                                       "status": "retiring", "work": True})
            if row["status"] in ("requested", "running"):
                row.update(status="interrupted", result={"error": "the session ended"})
        s.update(state=state, transition=None, wake_at=None, recovers_at=None, blocked=None)
        self._note(s, state.lower())

    # -- the runtime ------------------------------------------------------------
    @staticmethod
    def _retire(s: dict) -> None:
        """End the current chair's authority at once. Its process is stopped, and verified, separately."""
        for p in s["processes"]:
            p["status"] = "retiring" if p["status"] == "open" else p["status"]
        s["lease"] = None

    def _begin(self, s: dict, reason: str, stage: str, state: str = "SUCCESSION") -> None:
        s["transition"] = {"id": uuid.uuid4().hex, "from": (s["lease"] or {}).get("chair"), "reason": reason,
                           "stage": stage, "since": self.clock(), "began": self.clock(), "target": None}
        s.update(state=state, wake_at=None, recovers_at=None, blocked=None, strikes=0)
        self._note(s, "succession", reason=reason)

    def _failed(self, s: dict, chair: str, reason: str) -> None:
        """Each failure in a row waits twice as long, up to a limit where only the owner can help."""
        count = s["failures"][chair] = s["failures"].get(chair, 0) + 1
        s["cooldowns"][chair] = self.clock() + s["mandate"]["cooldown_seconds"] * 2 ** (count - 1)
        self._note(s, "chair failed", chair=chair, reason=reason, count=count)

    @staticmethod
    def _alive(agents: dict, name: str, key: str) -> bool | None:
        """None when the adapter cannot tell, which is neither life nor death."""
        try:
            return bool(agents[name].alive(key))
        except Exception:
            return None

    def _stage(self, s: dict, stage: str, **changes) -> None:
        s["transition"].update(stage=stage, since=self.clock(), **changes)

    def tick(self, agents: dict) -> str:
        """Advance by at most one step. Returns the state, "busy" when another runtime is ticking, or
        "STOPPING" while an ended session still has a process to stop: keep ticking until it is gone."""
        lock = self.core._file_lock(self.folder / "tick.lock", timeout=0, required=True)
        try:
            lock.__enter__()
        except OSError:
            return "busy"
        try:
            self._stop_retired(agents)
            if self.work:
                self._stop_leftovers()
            s = self.read()
            if self.work and s["state"] not in FINAL and not s["paused"]:
                self._run_work(s)
                s = self.read()  # the owner may have ended or paused the session meanwhile
            if s["state"] not in FINAL and not s["paused"]:
                step = s["transition"]["stage"].lower() if s["transition"] else s["state"].lower()
                getattr(self, f"_on_{step}")(s, agents)
            s = self.read()
            stopping = s["state"] in FINAL and any(p["status"] == "retiring" for p in s["processes"])
            return "STOPPING" if stopping else s["state"]
        finally:
            lock.__exit__(None, None, None)

    def _stop_retired(self, agents: dict) -> None:
        for p in [p for p in self.read()["processes"] if p["status"] == "retiring"]:
            try:
                gone = (self.work if p.get("work") else agents[p["agent"]]).stop(p["key"])
            except Exception:  # an adapter fault is never proof that a writer stopped
                gone = False
            if gone:
                with self._txn() as s:
                    for row in s["processes"]:
                        if row["key"] == p["key"]:
                            row["status"] = "stopped"

    def _run_folder(self, s: dict, run: str) -> Path:
        return Path(s["checkout"]) / ".council" / "runs" / run

    def _repeated_failure(self, s: dict, task: str, kind: str, details: dict) -> str:
        """Why this chair's last steps for the task failed, if they were all this one, recently, and left the staged
        work as it was. Otherwise a chair could repeat a hopeless step for as long as its quota lasts. A step whose
        result was lost may have made progress, so it does not count."""
        last = [a for a in s["assignments"].values() if a["task"] == task][-REPEATS:]
        step = (kind, details, s["epoch"])
        results = [a["result"] or {} for a in last if (a["kind"], a["details"], a["epoch"]) == step
                   and self.clock() - a["since"] <= s["mandate"]["recheck_seconds"]]
        if (len(results) < REPEATS or not all(r.get("error") or r.get("exit") for r in results)
                or any(r.get("lost") for r in results)
                or any(r.get("fingerprint") != results[0].get("fingerprint") for r in results)):
            return ""
        return _plain(results[-1].get("error") or results[-1].get("message") or "no reason given")

    def _begun(self, s: dict, run: str) -> bool:
        """Swarm saves its task and the ledger journals the operation before any worker starts, so a run with neither
        never began. Its task can be dispatched again in a new run, which waits like any write step until nothing is
        left of the first."""
        results = [a["result"] or {} for a in s["assignments"].values() if a["run"] == run]
        if any(r.get("state") or r.get("pending_reconcile") for r in results):
            return True
        folder = self._run_folder(s, run)
        try:
            names = [name.lower() for name in os.listdir(folder)]
            return (any(name.startswith("swarm-") and name.endswith(".json") for name in names)
                    or bool(json.loads((folder / self.core.LEDGER_NAME).read_text(encoding="utf-8"))["ops"]))
        except FileNotFoundError:
            return False
        except (OSError, ValueError, LookupError, TypeError):
            return True  # only the certain absence of work allows a second dispatch

    @staticmethod
    def _leftover(row: dict) -> bool:
        """A finished step whose leftover process could not be stopped yet."""
        return bool((row.get("result") or {}).get("leftover")) and not row.get("leftover_stopped")

    def _busy_runs(self, s: dict) -> set[str]:
        """Runs where a step of the session runs, or left a process that is not stopped yet."""
        return {a["run"] for a in s["assignments"].values() if a["status"] == "running" or self._leftover(a)}

    def _stop_leftovers(self) -> None:
        """Keep trying to stop what a finished step left behind; until then its run counts as busy."""
        for ident, row in self.read()["assignments"].items():
            if self._leftover(row):
                try:
                    gone = self.work.stop(row["key"])
                except Exception:
                    gone = False
                if gone:
                    with self._txn() as s:
                        s["assignments"][ident]["leftover_stopped"] = True

    def _needed_reviewers(self, s: dict) -> list[str]:
        """Chairs of the mandate that could still review an open task's change: neither its author nor a past chair of
        its run. Selection takes them last, so that a change keeps its reviewers."""
        released = set(s.get("released_runs") or ())
        needed, critical = set(), set()
        for item in s["tasks"].values():
            if (item["status"] == "done" or not item.get("run") or item["run"] in released
                    or not self._begun(s, item["run"])):
                continue
            try:
                ledger = self.core.load_ledger(self._run_folder(s, item["run"]))
            except Exception:
                continue  # not created yet: nobody is barred
            left = set(s["mandate"]["chairs"]) - {*ledger["chairs"], *ledger["authors"]}
            needed |= left
            if len(left) <= ledger["policy"]["votes"]:
                critical |= left  # every one of them is needed
        return sorted(critical or needed)

    def _run_work(self, seen: dict) -> None:
        """Start requested work and collect what finished, whoever is chair. Work outlives the chair that asked."""
        for ident, row in seen["assignments"].items():
            if row["status"] == "requested":
                with self._txn() as s:
                    cur = s["assignments"][ident]
                    if cur["status"] != "requested":
                        continue
                    if cur["epoch"] != s["epoch"]:
                        cur.update(status="interrupted", result={"error": "not started before the chair changed"})
                        self._note(s, "work interrupted", task=cur["task"], kind=cur["kind"])
                        continue
                    busy = self._busy_runs(s)
                    write_active = any(
                        a["kind"] in WRITE_WORK and (a["status"] == "running" or self._leftover(a))
                        for a in s["assignments"].values()
                    )
                    if (s["state"] != "RUNNING" or s["paused"] or self._expired(s)
                            or (s["transition"] or {}).get("lost") or cur["run"] in busy
                            or (cur["kind"] in WRITE_WORK and busy) or write_active):
                        continue
                    # From here its key counts as used, before anything starts.
                    cur.update(status="running", since=self.clock())
            elif row["status"] != "running":
                continue
            change = self._work_step(ident)
            if change:
                with self._txn() as s:
                    if s["assignments"][ident]["status"] == "running":  # not ended by the owner meanwhile
                        s["assignments"][ident].update(change)
                        if change.get("status"):
                            self._note(s, f"work {change['status']}", task=row["task"], kind=row["kind"])

    def _work_step(self, ident: str) -> dict | None:
        s = self.read()
        row = s["assignments"][ident]
        if row["status"] != "running" or s["paused"]:
            return None  # the owner ended or paused the session meanwhile
        key, lost = row["key"], {"status": "interrupted", "result": {
            "error": "it ended without a result" if row["launched"] else "not started before the chair changed",
            "lost": True}}
        try:
            living = self.work.alive(key)  # asked first: once it is gone, a missing result stays missing
            if result := self.work.outcome(ident):
                # The step is over, but a helper it left, such as a Git daemon, may not be.
                if not self.work.stop(key, grace=0.5):
                    result = dict(result, leftover="a process this step left behind could not be stopped")
                return {"status": "reported", "launched": True, "result": result}
            if living:
                return None if row["launched"] and not row["doubts"] else {"launched": True, "doubts": 0}
            now = self.read() if not row["launched"] else None  # the probes take time: look again after them
            if now and now["assignments"][ident]["status"] == "running" and now["state"] == "RUNNING" \
                    and not now["paused"] and row["epoch"] == now["epoch"] and now["lease"] \
                    and not now["transition"] and not self._expired(now):
                self.work.start(ident, row)  # one key never starts two processes, so a repeat is harmless
                return {"launched": True, "doubts": 0}
        except Exception as exc:
            if row["doubts"] + 1 < STRIKES:
                return {"doubts": row["doubts"] + 1}
            lost["result"]["error"] = f"it could not be started or checked ({type(exc).__name__})"
        # Only proof that nothing runs under the key lets the chair try again; it can never start later either.
        try:
            if not self.work.stop(key):
                return None
        except Exception:
            return None
        try:
            result = self.work.recover(ident)  # whoever is chair by now: it was allowed when it was done
        except Exception:  # it cannot tell yet
            return {"doubts": row["doubts"] + 1} if row["doubts"] + 1 < STRIKES else lost
        return {"status": "reported", "launched": True, "result": result} if result else lost

    def _observe(self, agents: dict, only: str | None = None) -> dict[str, dict]:
        targets = {only: agents[only]} if only is not None and only in agents else ({} if only is not None else agents)
        readings = {}
        for name, agent in targets.items():
            try:
                readings[name] = _reading(agent.status())  # one agent's bad report must not stop the others
            except Exception as exc:
                readings[name] = _reading({"error": f"status failed: {type(exc).__name__}"})
        with self._txn() as s:
            if only is None:
                merged = readings
            else:
                merged = dict(s.get("readings") or {})
                if only in readings:
                    merged[only] = readings[only]
                else:
                    merged.pop(only, None)
            s["readings"] = merged
            s["resources"] = rows = assess(s, merged, self.clock())
            return rows

    @contextlib.contextmanager
    def _step(self, seen: dict):
        """A transaction that applies only if nobody (owner or chair) moved the session meanwhile."""
        with self._txn() as s:
            same = all(s[k] == seen[k] for k in ("state", "epoch", "paused")) and (
                (s["transition"] or {}).get("id") == (seen["transition"] or {}).get("id"))
            yield s if same else None

    def _on_initializing(self, seen, agents):
        with self._step(seen) as s:
            if s:
                self._begin(s, "session started", "SELECT", "INITIALIZING")

    def _on_running(self, seen, agents):
        chair, now = seen["lease"]["chair"], self.clock()
        alive = self._alive(agents, chair, seen["lease"]["key"])
        row = self._observe(agents).get(chair) or {"eligible": False, "reason": "left the mandate", "kind": "config"}
        with self._step(seen) as s:
            if not s:
                return
            # One failed probe proves nothing; the same doubt several times in a row does.
            doubt = "cannot be reached" if alive is None else row["reason"] if row["kind"] in ("config", "auth") else ""
            s["strikes"] = s["strikes"] + 1 if doubt else 0
            if now - s["lease"]["since"] >= s["mandate"]["cooldown_seconds"]:
                s["failures"].pop(chair, None)
            silent = self._expired(s)
            wanted = s["resources"].get(s["override"]) or {}
            ready, running = ready_tasks(s), any(
                a["status"] in ("requested", "running") for a in s["assignments"].values())
            if alive is False or silent or (alive is None and s["strikes"] >= STRIKES):
                reason = "chair stopped responding" if silent else "chair lost"
                self._failed(s, chair, reason)
                self._begin(s, reason, "SELECT")
                s["transition"]["lost"] = True
            elif row["kind"] == "quota" or s["strikes"] >= STRIKES:
                self._begin(s, row["reason"], "QUIESCE")
            elif s["override"] == chair:
                s["override"] = None
            elif wanted.get("eligible"):
                self._begin(s, "owner's choice", "QUIESCE")
            elif not ready and not running and any(a["status"] == "queued" for a in s["actions"]):
                self._retire(s)
                self._block(s, "approval", "every open work item waits for the owner's approval")

    def _on_quiesce(self, seen, agents):
        with contextlib.suppress(Exception):  # continuity does not depend on the outgoing chair's help
            agents[seen["lease"]["chair"]].request_checkpoint(seen["lease"]["key"])
        with self._step(seen) as s:
            if s:
                self._stage(s, "CHECKPOINT")

    def _on_checkpoint(self, seen, agents):
        lease = seen["lease"]
        alive = self._alive(agents, lease["chair"], lease["key"])
        with self._step(seen) as s:
            if s:
                last = s["checkpoint"] or {"epoch": 0, "at": 0}
                saved = last["epoch"] == s["epoch"] and last["at"] >= s["transition"]["began"]
                late = self.clock() - s["transition"]["since"] >= s["mandate"]["checkpoint_seconds"]
                if alive is False:
                    s["transition"]["lost"] = True  # its lease is over, even if its quota recovers
                if saved or late or alive is False:
                    self._stage(s, "SELECT")

    def _on_select(self, seen, agents):
        rows = self._observe(agents)
        try:
            workspace = self.core.git_state(Path(seen["checkout"]))
        except Exception:
            workspace = "unreadable"
        with self._step(seen) as s:
            if not s:
                return
            s["workspace"] = workspace
            s["reviewers"] = self._needed_reviewers(s)
            target = select(s, rows)
            if target and s["lease"] and target == s["lease"]["chair"] and not (
                    s["transition"].get("lost") or self._expired(s)):
                s.update(state="RUNNING", transition=None)  # it recovered, and nobody is better placed
                self._note(s, "running", chair=target)
            elif target:
                self._stage(s, "TRANSFER", target=target)
            else:
                self._retire(s)
                self._sleep(s, rows)

    def _sleep(self, s: dict, rows: dict[str, dict]) -> None:
        """Hibernate if time can fix it, else block on what the owner must fix. Both keep being rechecked."""
        waiting = [r for r in rows.values() if r["kind"] in ("quota", "cooldown")]
        recovers = min((r["recovers_at"] for r in waiting if r["recovers_at"]), default=None)
        if waiting:
            if s["state"] != "HIBERNATING":
                self._note(s, "hibernate", recovers_at=recovers)
            s.update(state="HIBERNATING", transition=None, blocked=None)
        else:
            self._block(s, "no_chair", "; ".join(f"{r['name']}: {r['reason']}" for r in rows.values()))
        later = self.clock() + s["mandate"]["recheck_seconds"]
        s.update(recovers_at=recovers, wake_at=min(later, recovers or later))

    def _block(self, s: dict, kind: str, reason: str) -> None:
        if (s["blocked"] or {}).get("reason") != reason:
            self._note(s, "blocked", kind=kind, reason=reason)
        s.update(state="BLOCKED", transition=None, blocked={"kind": kind, "reason": reason}, wake_at=None)

    def _on_hibernating(self, seen, agents):
        if self.clock() < seen["wake_at"]:
            return
        rows = self._observe(agents)
        with self._step(seen) as s:
            if s and select(s, rows):
                self._begin(s, "a chair is available again", "SELECT", "REACTIVATING")
            elif s:
                self._sleep(s, rows)

    def _on_blocked(self, seen, agents):
        if seen["blocked"]["kind"] == "question":
            return  # only `answer` ends it
        if seen["blocked"]["kind"] == "no_chair":
            return self._on_hibernating(seen, agents)
        with self._step(seen) as s:
            if s and ready_tasks(s):
                self._begin(s, "approval received", "SELECT", "REACTIVATING")

    def _on_transfer(self, seen, agents):
        with self._step(seen) as s:
            if not s:
                return
            t = s["transition"]
            t.pop("lost", None)  # that was the previous chair
            self._retire(s)
            s["epoch"] += 1
            if s["override"] == t["target"]:
                s["override"] = None  # one request, one try
            key = f"{s['id']}:{s['epoch']}"
            s["lease"] = {"chair": t["target"], "key": key, "started": False, "acknowledged": False,
                          "since": self.clock(), "renewed_at": self.clock()}
            # Recorded before anything starts, so no crash or fault can leave a process nobody stops.
            s["processes"].append({"agent": t["target"], "key": key, "epoch": s["epoch"], "status": "open"})
            self._note(s, "chair", chair=t["target"], previous=t["from"], reason=t["reason"])
            self._stage(s, "RESTORE")

    def _on_restore(self, seen, agents):
        lease, age = seen["lease"], self.clock() - seen["transition"]["since"]
        chair, failure = lease["chair"], None
        if any(p["status"] == "retiring" for p in seen["processes"]):
            # Authority has moved, but two writers must never share the checkout: keep trying to stop the old one.
            with self._step(seen) as s:
                if s and age >= s["mandate"]["stop_seconds"] and not s["blocked"]:
                    s["blocked"] = {"kind": "containment", "reason": "a retired chair's process will not stop"}
                    self._note(s, "blocked", **s["blocked"])
            return
        if not lease["started"]:
            row = self._observe(agents, only=chair).get(chair) or {"eligible": False, "reason": "left the mandate"}
            brief = self.brief()
            with self._step(seen) as s:
                if not s:
                    return
                # Stopping the last chair, or reading every quota, can take long enough for either to change. A lease
                # that ended this way, or while the runtime was down, is not the successor's fault.
                reason = "its lease ended before it started" if self._expired(s) else row["reason"]
                if reason or not row["eligible"]:
                    s["blocked"] = None
                    self._note(s, "successor not started", chair=chair, reason=reason)
                    self._retire(s)
                    self._stage(s, "SELECT", target=None)
                    return
            if self._expired(seen):
                with self._step(seen) as s:
                    if s:
                        s["blocked"] = None
                        self._note(s, "successor not started", chair=chair, reason="its lease ended before it started")
                        self._retire(s)
                        self._stage(s, "SELECT", target=None)
                return
            try:
                agents[chair].start(brief, lease["key"])
            except Exception as exc:
                failure = f"did not start ({type(exc).__name__})"
        elif self._alive(agents, chair, lease["key"]) is False:
            failure = "exited before it was ready"
        elif not lease["acknowledged"] and age >= seen["mandate"]["start_seconds"]:
            failure = "did not become ready"
        with self._step(seen) as s:
            if not s:
                return  # paused: the same key finds the same process later. Cancelled: its record is retiring
            s["blocked"] = None
            if not failure and self._expired(s):
                failure = "lease ended before it was ready"
            if failure:
                self._failed(s, chair, failure)
                self._retire(s)
                self._stage(s, "SELECT", target=None)
            elif not lease["started"]:
                s["lease"].update(started=True, renewed_at=self.clock())
                s["transition"]["since"] = self.clock()
            elif s["lease"]["acknowledged"]:
                self._stage(s, "RESUME")

    def _on_resume(self, seen, agents):
        with self._step(seen) as s:
            if not s:
                return
            if self._expired(s):  # the runtime was down too long; only a new epoch may go on
                self._failed(s, s["lease"]["chair"], "lease ended before it could resume")
                self._retire(s)
                self._stage(s, "SELECT", target=None)
                return
            s.update(state="RUNNING", transition=None, blocked=None)
            s["lease"].update(since=self.clock(), renewed_at=self.clock())
            self._note(s, "running", chair=s["lease"]["chair"])

    def brief(self) -> str:
        """What a new chair needs, built from records alone. Notes are an addition, not a dependency."""
        s = self.read()
        keep = ("objective", "constraints", "decisions", "questions", "tests", "tasks", "assignments", "actions",
                "workspace", "checkout", "epoch")
        return json.dumps({**{k: s[k] for k in keep}, "chair": (s["lease"] or {}).get("chair"),
                           "history": [e for e in s["journal"] if e["event"] == "chair"],
                           "last_checkpoint": s["checkpoint"]}, indent=1)  # dated and signed: it may be old
