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
CHAIR_ENV = ("COUNCIL_CHAIRMAN", "COUNCIL_SESSION_DIR", "COUNCIL_SESSION_KEY", "COUNCIL_CHECKPOINT_FILE")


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


def _council(core, checkout: Path, *args: str) -> tuple[int, str]:
    done = subprocess.run([sys.executable, core.__file__, *args], cwd=checkout, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
    print(done.stdout, flush=True)
    return done.returncode, done.stdout.strip()[-MESSAGE_CHARS:]


def _facts(core, run: Path, diff: Path) -> dict:
    """What the run's own records say, whatever the command's exit code was."""
    import council_swarm
    task = next((t for t in council_swarm.board(core, run) if t["id"] == TASK), None)
    if task is None:
        return {"state": None}
    facts = {k: task.get(k) for k in ("state", "worker", "round", "fingerprint", "question", "worktree",
                                      "independent_review")}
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
    kind, details = row["kind"], row["details"]
    run = checkout / ".council" / "runs" / row["run"]
    if kind == "dispatch":
        brief = session.brief_path(ident)
        if hashlib.sha256(brief.read_bytes()).hexdigest() != details["brief_sha256"]:
            raise ValueError("The brief changed after the chair asked for this work.")
        if not (run / "chair.json").exists():
            run.mkdir(parents=True, exist_ok=True)
            code, message = _council(core, checkout, "swarm", "init", "--dir", str(run), "--chairman", row["chair"])
            if code:
                return {"exit": code, "message": message, "state": None}
    ledger = core.load_ledger(run)
    if ledger["chair"] != row["chair"]:
        raise ValueError(f"{ledger['chair']} still leads run {row['run']}, not {row['chair']}.")
    record = (s.get("runs") or {}).get(row["run"]) or {}
    if record.get("problem") or ledger["offer"] or (record.get("chair"), record.get("epoch")) != (
            ledger["chair"], ledger["epoch"]):
        raise ValueError(f"Run {row['run']} is not as the session recorded it; the session must settle it first.")
    # The chair asked for this step after reading the last one's result, and the session stopped the processes of
    # every earlier step, so what they left in the run counts as inspected.
    if any(a["run"] == row["run"] and (a.get("result") or {}).get("leftover") and not a.get("leftover_stopped")
           for a in s["assignments"].values()):
        raise ValueError("A process an earlier step left in this run still runs.")
    core.settle_session_run(run, row["chair"], ledger["epoch"],
                            f"{row['chair']} read the result before it asked for {kind}")
    owner = ["--dir", str(run), "--chairman", row["chair"], "--epoch", str(ledger["epoch"])]
    if kind == "gate":
        facts, record = _facts(core, run, session.folder / "work" / f"{ident}.diff"), run / "gate.json"
        if not facts.get("worktree") or not Path(facts["worktree"]).is_dir():
            raise ValueError("There is no submitted change to gate yet.")
        before = record.stat().st_mtime_ns if record.exists() else None
        code, message = _council(core, checkout, "gate", *owner, "--workspace", facts["worktree"])
        fresh = record.exists() and record.stat().st_mtime_ns != before  # a crashed gate leaves an earlier record
        gate = json.loads(record.read_text(encoding="utf-8")) if fresh else {}
        return {**facts, "exit": code, "message": message, "gate": gate.get("decision"),
                "gate_fingerprint": gate.get("staged_fingerprint")}
    # `--name=value` keeps text that starts with a dash from being read as a flag.
    flags = {"answer": {"answer": "text"}, "approve": {"fingerprint": "fingerprint"},
             "return": {"fingerprint": "fingerprint", "feedback": "text"}}.get(kind, {})
    args = [f"--{flag}={details[name]}" for flag, name in flags.items()]
    if kind == "dispatch":
        args = [f"--brief={brief}", f"--tier={details['tier']}"]
        if details["member"] != "any":
            args.append(f"--member={details['member']}")
    code, message = _council(core, checkout, "swarm", kind, *owner, "--task-id", TASK, *args)
    return {"exit": code, "message": message, **_facts(core, run, session.folder / "work" / f"{ident}.diff")}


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
