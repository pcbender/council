"""Council sessions: work that outlives any chairman (see docs/plans/chairman-succession.md).

`Session.tick` is the whole runtime step. It observes, takes at most one step and saves, so a runtime that
dies anywhere simply ticks again. Effects on agents are idempotent and happen outside the state lock.
No model is called here. Phase 1: exercised by mock agents only, with no command line yet.

An agent adapter provides:
  status() -> {"auth": "ok"|"expired", "pools": [{"id", "used", "resets_at", "confidence"}]}
  start(brief, key) -> process   the same key returns the same process, never a second one
  alive(process) -> bool
  request_checkpoint(process)
  stop(process) -> bool          True only when the whole process tree is verified gone
"""
from __future__ import annotations

import contextlib
import json
import time
import uuid
from pathlib import Path

STATES = ("INITIALIZING", "RUNNING", "SUCCESSION", "HIBERNATING", "REACTIVATING", "BLOCKED", "COMPLETED", "CANCELLED")
FINAL = ("COMPLETED", "CANCELLED")
ACTIONS = ("merge", "push", "release", "spend")  # what the owner may delegate; anything else never is
MANDATE = {"soft_percent": 90, "checkpoint_seconds": 120, "start_seconds": 180, "stop_seconds": 60,
           "cooldown_seconds": 600, "recheck_seconds": 900}
CONFIDENCE = {"measured": 0, "estimated": 1, "unknown": 2}


class SessionError(RuntimeError):
    pass


def assess(session: dict, readings: dict, now: float) -> dict[str, dict]:
    """Eligibility of each mandated chair. Members that share a pool share its worst reading."""
    pools: dict[str, dict] = {}
    for reading in readings.values():
        for pool in reading.get("pools", ()):
            if pool.get("resets_at") and pool["resets_at"] <= now:
                pool = dict(pool, used=None, confidence="unknown")  # measured before its own reset
            worst = pools.get(pool["id"])
            if worst is None or (pool["used"] or 0) > (worst["used"] or 0):
                pools[pool["id"]] = pool
    rows = {}
    for name in session["mandate"]["chairs"]:
        reading = readings.get(name) or {"error": "no adapter"}
        mine = [pools[p["id"]] for p in reading.get("pools", ())]
        known = [p for p in mine if p["used"] is not None]
        spent = [p for p in known if p["used"] >= session["mandate"]["soft_percent"]]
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
            row.update(kind="quota", reason=f"{', '.join(p['id'] for p in spent)} at {row['used']}%",
                       recovers_at=None if None in resets else max(resets))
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


class Session:
    def __init__(self, core, folder: Path, clock=time.time):
        self.core, self.folder, self.clock = core, Path(folder), clock
        self.path = self.folder / "session.json"

    # -- records ------------------------------------------------------------
    @classmethod
    def create(cls, core, folder: Path, checkout: Path, objective: str, chairs, *, constraints=(),
               clock=time.time, **limits) -> "Session":
        unknown = set(limits) - set(MANDATE)
        if not objective.strip() or not chairs or len(set(chairs)) != len(chairs) or unknown:
            raise SessionError("A session needs an objective, distinct chairs and known limits.")
        self = cls(core, folder, clock)
        self.folder.mkdir(parents=True)
        self._save({"version": 1, "id": uuid.uuid4().hex, "checkout": str(checkout), "state": "INITIALIZING",
                    "objective": objective, "constraints": list(constraints), "decisions": [], "questions": [],
                    "tests": [], "tasks": {}, "assignments": {}, "actions": [], "grants": {}, "reviewers": [],
                    "mandate": {"chairs": list(chairs), **MANDATE, **limits}, "override": None, "paused": False,
                    "epoch": 0, "lease": None, "transition": None, "checkpoint": None, "processes": [],
                    "cooldowns": {}, "resources": {}, "workspace": None, "wake_at": None, "recovers_at": None,
                    "blocked": None, "journal": []})
        return self

    def read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data["version"] != 1 or data["state"] not in STATES:
                raise ValueError("unsupported version or state")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise SessionError(f"Cannot read session {self.path}: {exc}") from exc
        return data

    def _save(self, s: dict) -> None:
        self.core._write_utf8_atomic(self.path, json.dumps(s, indent=1))

    @contextlib.contextmanager
    def _txn(self):
        with self.core._file_lock(self.folder / "session.lock", timeout=60, required=True):
            s = self.read()
            yield s
            self._save(s)

    def _note(self, s: dict, event: str, **details) -> None:
        # In the same file as the state, so history and state can never disagree after a crash.
        s["journal"].append({"at": self.clock(), "event": event, "epoch": s["epoch"], **details})

    @staticmethod
    def _authorize(s: dict, chair: str, epoch: int, *, during_succession: bool = False) -> None:
        lease = s["lease"]
        if s["state"] in FINAL or not lease or (lease["chair"], s["epoch"]) != (chair, epoch):
            raise SessionError(f"{chair} at epoch {epoch} does not hold the chair; stop working on this session.")
        if not during_succession and (s["state"] != "RUNNING" or s["paused"]):
            raise SessionError("No new work starts while the session is paused or changing chairs.")

    # -- the chair's commands -----------------------------------------------
    def acknowledge(self, chair: str, epoch: int) -> None:
        """A started chair says it has restored context and is ready."""
        with self._txn() as s:
            self._authorize(s, chair, epoch, during_succession=True)
            s["lease"]["acknowledged"] = True

    def record(self, chair: str, epoch: int, kind: str, value) -> None:
        if kind not in ("decisions", "questions", "tests"):
            raise SessionError(f"Unknown record: {kind}")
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
            if task in s["tasks"] or not set(needs) <= set(s["tasks"]):
                raise SessionError(f"Task {task} exists or needs an unknown task.")
            s["tasks"][task] = {"title": title, "phase": phase, "needs": list(needs), "status": "open", "result": None}

    def finish_task(self, chair: str, epoch: int, task: str, result: str) -> None:
        with self._txn() as s:
            self._authorize(s, chair, epoch)
            s["tasks"][task].update(status="done", result=result)

    def assign(self, chair: str, epoch: int, task: str, member: str, process: str) -> str:
        with self._txn() as s:
            self._authorize(s, chair, epoch)
            item = s["tasks"].get(task)
            if item is None or item["status"] != "open" or any(s["tasks"][n]["status"] != "done" for n in item["needs"]):
                raise SessionError(f"Task {task} is not ready.")
            if any(a["task"] == task and a["status"] in ("running", "interrupted") for a in s["assignments"].values()):
                raise SessionError(f"Task {task} already has an assignment; reconcile it first.")
            ident = uuid.uuid4().hex
            s["assignments"][ident] = {"task": task, "member": member, "process": process, "epoch": epoch,
                                       "status": "running", "result": None}
            return ident

    def report(self, assignment: str, result: str) -> None:
        """A worker's result belongs to the session, whoever is chair by then. The chair still judges it."""
        with self._txn() as s:
            row = s["assignments"][assignment]
            if row["status"] not in ("running", "interrupted"):
                raise SessionError("This assignment already has an outcome.")
            row.update(status="reported", result=result)

    def complete(self, chair: str, epoch: int) -> None:
        with self._txn() as s:
            self._authorize(s, chair, epoch)
            if left := [t for t, item in s["tasks"].items() if item["status"] != "done"]:
                raise SessionError(f"Unfinished tasks: {', '.join(left)}.")
            self._end(s, "COMPLETED")

    # -- delegated actions ----------------------------------------------------
    def request_action(self, chair: str, epoch: int, task: str, action: str, *, gate_passed: bool, **details) -> str:
        """`approved` when a grant covers it now, else `queued` for the owner. A grant never replaces the gate."""
        if action not in ACTIONS:
            raise SessionError(f"{action} cannot be delegated or requested.")
        if not gate_passed:
            raise SessionError(f"{action} needs a passing gate on the exact change first.")
        with self._txn() as s:
            self._authorize(s, chair, epoch)
            if s["tasks"][task]["status"] == "done":
                raise SessionError(f"Task {task} is done, and its grants ended with it.")
            row = {"id": uuid.uuid4().hex, "task": task, "action": action, "details": details, "status": "queued",
                   "grant": None}
            s["actions"].append(row)
            self._settle(s, row)
            return row["status"]

    def grant(self, actions, *, tasks=(), phase: str | None = None, limits: dict | None = None,
              expires: float | None = None) -> str:
        """Owner only. A phase covers the items it holds now, so later additions need their own grant."""
        with self._txn() as s:
            covered = sorted({*tasks, *(t for t, i in s["tasks"].items() if phase and i["phase"] == phase)})
            if not actions or not set(actions) <= set(ACTIONS) or not covered or not set(covered) <= set(s["tasks"]):
                raise SessionError("A grant names delegable actions and existing work items.")
            if "spend" in actions and not (limits or {}).get("amount"):
                raise SessionError("A spending grant needs an amount.")
            ident = uuid.uuid4().hex
            s["grants"][ident] = {"actions": list(actions), "tasks": covered, "limits": limits or {}, "spent": 0,
                                  "expires": expires, "revoked": False}
            self._note(s, "grant", grant=ident, actions=list(actions), tasks=covered)
            for row in s["actions"]:
                if row["status"] == "queued":
                    self._settle(s, row)
            return ident

    def revoke(self, grant: str) -> None:
        with self._txn() as s:
            s["grants"][grant]["revoked"] = True
            self._note(s, "revoke", grant=grant)

    def _settle(self, s: dict, row: dict) -> None:
        details, amount = row["details"], row["details"].get("amount", 0)
        for ident, g in s["grants"].items():
            if (g["revoked"] or (g["expires"] and g["expires"] <= self.clock()) or row["action"] not in g["actions"]
                    or row["task"] not in g["tasks"]
                    or any(details.get(k) != v for k, v in g["limits"].items() if k != "amount")
                    or (row["action"] == "spend" and (amount <= 0 or g["spent"] + amount > g["limits"]["amount"]))):
                continue
            g["spent"] += amount if row["action"] == "spend" else 0
            row.update(status="approved", grant=ident)
            s["tasks"][row["task"]]["status"] = "open"
            self._note(s, "action", action=row["action"], task=row["task"], grant=ident)
            return
        s["tasks"][row["task"]]["status"] = "waiting"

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

    def _end(self, s: dict, state: str) -> None:
        self._retire(s)
        s.update(state=state, transition=None, wake_at=None, recovers_at=None, blocked=None)
        self._note(s, state.lower())

    # -- the runtime ------------------------------------------------------------
    @staticmethod
    def _retire(s: dict) -> None:
        """End the current chair's authority at once. Its process is stopped, and verified, separately."""
        for p in s["processes"]:
            p["status"] = "retiring" if p["status"] == "running" else p["status"]
        s["lease"] = None

    def _begin(self, s: dict, reason: str, stage: str, state: str = "SUCCESSION") -> None:
        s["transition"] = {"id": uuid.uuid4().hex, "from": (s["lease"] or {}).get("chair"), "reason": reason,
                           "stage": stage, "since": self.clock(), "target": None}
        s.update(state=state, wake_at=None, recovers_at=None, blocked=None)
        self._note(s, "succession", reason=reason)

    def _stage(self, s: dict, stage: str, **changes) -> None:
        s["transition"].update(stage=stage, since=self.clock(), **changes)

    def tick(self, agents: dict) -> str:
        """Advance by at most one step. Only one runtime ticks at a time; another finds it busy."""
        lock = self.core._file_lock(self.folder / "tick.lock", timeout=0, required=True)
        try:
            lock.__enter__()
        except OSError:
            return "busy"
        try:
            self._stop_retired(agents)
            s = self.read()
            if s["state"] not in FINAL and not s["paused"]:
                step = s["transition"]["stage"].lower() if s["transition"] else s["state"].lower()
                getattr(self, f"_on_{step}")(s, agents)
            return self.read()["state"]
        finally:
            lock.__exit__(None, None, None)

    def _stop_retired(self, agents: dict) -> None:
        for p in [p for p in self.read()["processes"] if p["status"] == "retiring"]:
            try:
                gone = agents[p["agent"]].stop(p["process"])
            except Exception:  # an adapter fault is never proof that a writer stopped
                gone = False
            if gone:
                with self._txn() as s:
                    for row in s["processes"]:
                        if row["process"] == p["process"]:
                            row["status"] = "stopped"

    def _observe(self, agents: dict) -> dict[str, dict]:
        readings = {}
        for name, agent in agents.items():
            try:
                readings[name] = agent.status()
            except Exception as exc:
                readings[name] = {"error": f"status failed: {type(exc).__name__}"}
        with self._txn() as s:
            s["resources"] = rows = assess(s, readings, self.clock())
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
        lease = seen["lease"]
        chair, agent = lease["chair"], agents.get(lease["chair"])
        lost = agent is None or not agent.alive(lease["process"])
        row = self._observe(agents).get(chair) or {"eligible": False, "reason": "left the mandate", "kind": "config"}
        with self._step(seen) as s:
            if not s:
                return
            open_tasks = [t for t in s["tasks"].values() if t["status"] != "done"]
            if lost:
                s["cooldowns"][chair] = self.clock() + s["mandate"]["cooldown_seconds"]
                self._begin(s, "chair lost", "SELECT")
            elif not row["eligible"] and row["kind"] != "cooldown":
                self._begin(s, row["reason"], "QUIESCE")
            elif s["override"] not in (None, chair) and s["resources"][s["override"]]["eligible"]:
                self._begin(s, "owner's choice", "QUIESCE")
            elif open_tasks and all(t["status"] == "waiting" for t in open_tasks):
                self._retire(s)
                self._block(s, "approval", "every open work item waits for the owner's approval")

    def _on_quiesce(self, seen, agents):
        with contextlib.suppress(Exception):  # continuity does not depend on the outgoing chair's help
            agents[seen["lease"]["chair"]].request_checkpoint(seen["lease"]["process"])
        with self._step(seen) as s:
            if s:
                self._stage(s, "CHECKPOINT")

    def _on_checkpoint(self, seen, agents):
        lease = seen["lease"]
        alive = agents[lease["chair"]].alive(lease["process"])
        with self._step(seen) as s:
            if s:
                saved = (s["checkpoint"] or {}).get("epoch") == s["epoch"]
                late = self.clock() - s["transition"]["since"] >= s["mandate"]["checkpoint_seconds"]
                if saved or late or not alive:
                    self._stage(s, "SELECT")

    def _on_select(self, seen, agents):
        rows = self._observe(agents)
        workspace = self.core.git_state(Path(seen["checkout"]))
        with self._step(seen) as s:
            if not s:
                return
            s["workspace"] = workspace
            target = select(s, rows)
            if target:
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
        if seen["blocked"]["kind"] == "no_chair":
            return self._on_hibernating(seen, agents)
        with self._step(seen) as s:
            if s and any(t["status"] == "open" for t in s["tasks"].values()):
                self._begin(s, "approval received", "SELECT", "REACTIVATING")

    def _on_transfer(self, seen, agents):
        with self._step(seen) as s:
            if not s:
                return
            t = s["transition"]
            self._retire(s)
            s["epoch"] += 1
            s["lease"] = {"chair": t["target"], "process": None, "acknowledged": False, "since": self.clock()}
            self._note(s, "chair", chair=t["target"], previous=t["from"], reason=t["reason"])
            self._stage(s, "RESTORE")

    def _on_restore(self, seen, agents):
        lease, age = seen["lease"], self.clock() - seen["transition"]["since"]
        chair, failure, process = lease["chair"], None, lease["process"]
        if any(p["status"] == "retiring" for p in seen["processes"]):
            # Authority has moved, but two writers must never share the checkout: keep trying to stop the old one.
            with self._step(seen) as s:
                if s and age >= s["mandate"]["stop_seconds"] and not s["blocked"]:
                    s["blocked"] = {"kind": "containment", "reason": "a retired chair's process will not stop"}
                    self._note(s, "blocked", **s["blocked"])
            return
        if process is None:
            try:
                process = agents[chair].start(self.brief(), f"{seen['id']}:{seen['epoch']}")
            except Exception as exc:
                failure = f"did not start ({type(exc).__name__})"
        elif not agents[chair].alive(process):
            failure = "exited before it was ready"
        elif not lease["acknowledged"] and age >= seen["mandate"]["start_seconds"]:
            failure = "did not become ready"
        with self._step(seen) as s:
            if process and not (s and s["lease"]) and lease["process"] is None:
                # Cancelled or paused while starting: track the new process so that it is stopped.
                with contextlib.suppress(Exception):
                    agents[chair].stop(process)
            if not s:
                return
            if process and lease["process"] is None:
                s["lease"]["process"] = process
                s["processes"].append({"agent": chair, "process": process, "epoch": s["epoch"], "status": "running"})
                s["blocked"] = None
                s["transition"]["since"] = self.clock()
            if failure:
                s["cooldowns"][chair] = self.clock() + s["mandate"]["cooldown_seconds"]
                self._note(s, "chair failed", chair=chair, reason=failure)
                self._retire(s)
                self._stage(s, "SELECT", target=None)
            elif s["lease"]["acknowledged"]:
                self._stage(s, "RESUME")

    def _on_resume(self, seen, agents):
        """Work whose worker vanished is held for the chair to inspect, never replayed."""
        gone = []
        for ident, a in seen["assignments"].items():
            if a["status"] == "running":
                with contextlib.suppress(Exception):
                    if not agents[a["member"]].alive(a["process"]):
                        gone.append(ident)
        with self._step(seen) as s:
            if not s:
                return
            for ident in gone:
                if s["assignments"][ident]["status"] == "running":
                    s["assignments"][ident]["status"] = "interrupted"
            s.update(state="RUNNING", transition=None, blocked=None)
            self._note(s, "running", chair=s["lease"]["chair"])

    def brief(self) -> str:
        """What a new chair needs, built from records alone. Notes are an addition, not a dependency."""
        s = self.read()
        keep = ("objective", "constraints", "decisions", "questions", "tests", "tasks", "assignments", "actions",
                "workspace", "checkout", "epoch")
        return json.dumps({**{k: s[k] for k in keep}, "chair": (s["lease"] or {}).get("chair"),
                           "history": [e for e in s["journal"] if e["event"] == "chair"],
                           "notes": (s["checkpoint"] or {}).get("notes", "")}, indent=1)
