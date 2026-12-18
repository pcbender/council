"""Runs the work a session's chair asked for, outside the chair (see docs/plans/phase-3-real-chairs.md).

The supervisor owns a `Work`. For each request it starts this file as a contained process, which runs the matching
Council command and writes its result as its last act. So a result exists only for a step that ran to its end, and a
process that is gone without one is held for the chair to inspect. Existing Swarm rules decide what is allowed.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import council_process

TASK = "change"  # every run made here holds exactly one Swarm task
MESSAGE_CHARS = 2000
CHAIR_ENV = ("COUNCIL_CHAIRMAN", "COUNCIL_SESSION_DIR", "COUNCIL_SESSION_KEY", "COUNCIL_CHECKPOINT_FILE",
             "COUNCIL_SESSION_WORK")


class Work:
    def __init__(self, session):
        self.folder = Path(session.folder).resolve()
        self.checkout = Path(session.read()["checkout"])
        self.processes = self.folder / "processes"

    def start(self, ident: str, row: dict) -> None:
        log = self.folder / "logs" / f"work-{ident}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if k.upper() not in CHAIR_ENV}
        council_process.start(self.processes, row["key"], [sys.executable, str(Path(__file__).resolve()),
                                                           str(self.folder), ident], self.checkout, env, log=log)

    def alive(self, key: str) -> bool:
        return council_process.running(self.processes, council_process.token(key))

    def stop(self, key: str, grace: float = 5.0) -> bool:
        return council_process.stop(self.processes, council_process.token(key), grace)

    def outcome(self, ident: str) -> dict | None:
        try:
            result = json.loads(_result_path(self.folder, ident).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return None
        return _storable(result) if isinstance(result, dict) and result else None


def _storable(value):
    """Workers and reviewers supply some of this. What the session cannot store exactly would stop every later save."""
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, dict):
        return {_storable(k): _storable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_storable(v) for v in value]
    return None if isinstance(value, float) and not math.isfinite(value) else value


def _result_path(folder: Path, ident: str) -> Path:
    return folder / "work" / f"{ident}.result.json"


def _council(core, checkout: Path, *args: str, work_id: str | None = None) -> tuple[int, str]:
    env = {**os.environ, "COUNCIL_SESSION_WORK": work_id} if work_id is not None else None
    done = subprocess.run([sys.executable, core.__file__, *args], cwd=checkout, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                          env=env)
    print(done.stdout, flush=True)
    return done.returncode, done.stdout.strip()[-MESSAGE_CHARS:]


def _facts(core, run: Path, diff: Path) -> dict:
    """What the run's own records say, whatever the command's exit code was."""
    import council_swarm
    facts: dict = {}
    if (run / core.LEDGER_NAME).exists():
        try:
            ledger = core.load_ledger(run)
            facts["ledger_chair"] = ledger["chair"]
            facts["pending_reconcile"] = [
                {k: o.get(k) for k in ("id", "kind", "member", "epoch", "status", "workspace")}
                for o in core.pending_reconcile(run, ledger)
            ]
        except Exception:
            pass
    task = next((t for t in council_swarm.board(core, run) if t["id"] == TASK), None)
    if task is None:
        return {**facts, "state": None}
    facts.update({k: task.get(k) for k in ("state", "worker", "round", "fingerprint", "question", "worktree",
                                          "independent_review")})
    facts["report"] = str(run / f"{task['unit']}.md")
    if task["state"] in ("review", "approved"):
        shown = subprocess.run(["git", "-C", task["worktree"], "diff", "--cached", "--no-ext-diff", "--no-color"],
                               stdin=subprocess.DEVNULL, capture_output=True, check=True)
        diff.write_bytes(shown.stdout)  # a chair that only reads files cannot ask Git
        facts["diff"] = str(diff)
    return facts


def _step(core, session, ident: str) -> dict:
    s = session.read()
    row, checkout = s["assignments"][ident], Path(s["checkout"])
    if row["status"] != "running":
        raise ValueError("The session is not running this step.")
    kind, details = row["kind"], row["details"]
    run = checkout / ".council" / "runs" / row["run"]
    if kind == "dispatch":
        brief = session.brief_path(ident)
        if hashlib.sha256(brief.read_bytes()).hexdigest() != details["brief_sha256"]:
            raise ValueError("The brief changed after the chair asked for this work.")
        if (run / core.LEDGER_NAME).exists():
            raise ValueError(f"Run {row['run']} already exists; resume or reconcile it instead.")
        run.mkdir(parents=True, exist_ok=True)
        rel_session = session.folder.resolve().relative_to(checkout.resolve()).as_posix()
        code, message = _council(core, checkout, "swarm", "init", "--dir", str(run), "--chairman", row["chair"],
                                 "--session", rel_session, work_id=ident)
        if code:
            return {"exit": code, "message": message, "state": None}
    ledger = core.load_ledger(run)
    diff_path = session.folder / "work" / f"{ident}.diff"
    if kind == "gate":
        facts, record = _facts(core, run, diff_path), run / "gate.json"
        if not facts.get("worktree") or not Path(facts["worktree"]).is_dir():
            raise ValueError("There is no submitted change to gate yet.")
    elif kind == "reconcile_op":
        if not details["note"].strip():
            raise ValueError("A reconcile note cannot be empty.")
        target_epoch = ledger["epoch"] + (1 if ledger["chair"] != row["chair"] else 0)
        if not any(o["id"] == details["op_id"] for o in core.pending_reconcile(run, ledger, epoch=target_epoch)):
            raise ValueError(f"Operation {details['op_id']} does not need reconciliation.")
    elif kind != "dispatch":
        if not (run / f"swarm-{TASK}.json").is_file():
            raise ValueError(f"Run {row['run']} has no Swarm task yet.")
    if ledger["chair"] != row["chair"]:
        ledger = core.session_enter(run, row["chair"], ident)
    owner = ["--dir", str(run), "--chairman", row["chair"], "--epoch", str(ledger["epoch"])]
    if kind == "gate":
        before = record.stat().st_mtime_ns if record.exists() else None
        code, message = _council(core, checkout, "gate", *owner, "--workspace", facts["worktree"], work_id=ident)
        fresh = record.exists() and record.stat().st_mtime_ns != before  # a crashed gate leaves an earlier record
        gate = json.loads(record.read_text(encoding="utf-8")) if fresh else {}
        return {**_facts(core, run, diff_path), "exit": code, "message": message, "gate": gate.get("decision"),
                "gate_fingerprint": gate.get("staged_fingerprint")}
    if kind == "reconcile_op":
        code, message = _council(core, checkout, "chair", "reconcile", *owner, f"--op={details['op_id']}",
                                 f"--note={details['note']}", "--workers-stopped", work_id=ident)
        return {"exit": code, "message": message, **_facts(core, run, diff_path)}
    # `--name=value` keeps text that starts with a dash from being read as a flag.
    flags = {"answer": {"answer": "text"}, "approve": {"fingerprint": "fingerprint"},
             "return": {"fingerprint": "fingerprint", "feedback": "text"}}.get(kind, {})
    args = [f"--{flag}={details[name]}" for flag, name in flags.items()]
    if kind == "dispatch":
        args = [f"--brief={brief}", f"--tier={details['tier']}"]
        if details["member"] != "any":
            args.append(f"--member={details['member']}")
    elif kind == "resume":
        args.append("--workers-stopped")
    code, message = _council(core, checkout, "swarm", kind, *owner, "--task-id", TASK, *args, work_id=ident)
    return {"exit": code, "message": message, **_facts(core, run, diff_path)}


def main(folder: str, ident: str) -> int:
    import council as core
    from council_session import Session
    session = Session(core, Path(folder))
    try:
        result = _step(core, session, ident)
    except Exception as exc:  # a step without a result could not be told from one that still runs
        result = {"exit": None, "error": f"{type(exc).__name__}: {exc}"[:MESSAGE_CHARS]}
    core._write_utf8_atomic(_result_path(session.folder, ident), json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
