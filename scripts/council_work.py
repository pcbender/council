"""Runs the work a session's chair asked for, outside the chair (see docs/plans/phase-3-real-chairs.md).

The supervisor owns a `Work`. For each request it starts this file as a contained process, which runs the matching
Council command and writes its result as its last act. So a result exists only for a step that ran to its end, and a
process that is gone without one is held for the chair to inspect. The exception is a commit that it did publish: its
result is recorded from the note made just before. Existing Swarm rules decide what is allowed.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import council_process

TASK = "change"  # every run made here holds exactly one Swarm task
MESSAGE_CHARS = 2000
CHAIR_ENV = ("COUNCIL_CHAIRMAN", "COUNCIL_SESSION_DIR", "COUNCIL_SESSION_KEY", "COUNCIL_CHECKPOINT_FILE",
             "COUNCIL_SESSION_WORK")


class Work:
    def __init__(self, session):
        self.core = session.core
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

    def recover(self, ident: str) -> dict | None:
        """The result of a commit step that published its commit and then died. Ask only once nothing of it runs.

        The step noted the exact commit after its last checks, so this grants nothing: it only finds out whether that
        commit reached the branch. An error means that Git cannot tell."""
        try:
            result = json.loads(_published_path(self.folder, ident).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return None
        commit, branch = (result.get("commit"), result.get("branch")) if isinstance(result, dict) else (None, None)
        if (not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", commit)
                or not isinstance(branch, str) or not branch.startswith("council/")):
            return None
        ref = f"refs/heads/{branch}"
        try:
            self.core._fingerprint_git(self.checkout, "show-ref", "--verify", "--quiet", ref)
            self.core._fingerprint_git(self.checkout, "merge-base", "--is-ancestor", commit, ref)
        except subprocess.CalledProcessError as exc:
            if exc.returncode == 1:  # no such branch, or the commit is not on it
                return None
            raise
        return _storable(result)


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


def _published_path(folder: Path, ident: str) -> Path:
    return folder / "work" / f"{ident}.published.result.json"  # the policy gate protects every `.result.json`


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


def _check_tree(core, wt: Path, parent: str, tree: str, fingerprint: str) -> None:
    """Reconstruct exactly the HEAD and cached binary diff seen by staged_fingerprint.

    Only a cached diff has its prefixes under diff.mnemonicPrefix, so the tree goes through an index of its own."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp).resolve() / "index")}
        for args in (("read-tree", tree), ("diff", "--cached", "--binary", parent, "--")):
            # Decoded as in core._fingerprint_git, which takes no environment.
            done = subprocess.run([core._git_executable(), "-C", str(wt), *args], text=True, encoding="utf-8",
                                  errors="replace", capture_output=True, check=True, timeout=20, env=env)
    if core._staged_fingerprint(parent, done.stdout) != fingerprint:
        raise ValueError("The commit tree does not match the gate fingerprint.")


def _commit_branch(core, wt: Path, expected: str) -> None:
    """Refuse a worktree that is not on its task's own branch."""
    try:
        name = core._fingerprint_git(wt, "symbolic-ref", "--quiet", "HEAD")
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:
            raise
        name = ""
    if not name.strip().startswith("refs/heads/council/"):
        raise ValueError("Commit requires a council/ branch, not a detached HEAD or another branch.")
    if name.strip() != f"refs/heads/{expected}":
        raise ValueError("The worktree's branch or HEAD changed; it is not on the task's recorded branch.")


def _passed_gate(run: Path, ledger: dict, s: dict) -> str:
    try:
        gate = json.loads((run / "gate.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("A readable gate.json is required before commit.") from exc
    if not isinstance(gate, dict) or gate.get("decision") not in ("pass", "PASS"):
        raise ValueError("Commit requires a PASS gate.")
    for key, expected in (("run_id", ledger["run_id"]), ("epoch", ledger["epoch"]),
                          ("session_id", s["id"]), ("session_epoch", s["epoch"])):
        if type(gate.get(key)) is not type(expected) or gate[key] != expected:
            raise ValueError(f"Gate {key} is missing or stale; gate again as the current chair.")
    fingerprint = gate.get("staged_fingerprint")
    if not isinstance(fingerprint, str) or not fingerprint:
        raise ValueError("The gate has no staged fingerprint.")
    return fingerprint


def _assignment_commits(core, wt: Path, revisions: str, assignments: set[str]):
    """Read the ID, sole parent and tree from the same commit as the actual Git trailer."""
    log = core._fingerprint_git(wt, "log", "-z", "--no-show-signature",
                                "--format=%H %P %T%n%(trailers:key=Council-Work,valueonly)", revisions, "--")
    for entry in log.split("\0"):
        header, _, trailers = entry.partition("\n")
        matches = assignments.intersection(trailers.splitlines())
        if matches:
            ids = header.split()
            if len(ids) != 3:
                raise ValueError("A session commit must have exactly one parent.")
            yield matches, ids[0], ids[1], ids[2]


def _commit_task(core, run: Path, ledger: dict) -> tuple[Path, str, str]:
    """The task's worktree, base commit and branch, once the worktree is proven to be the run's own."""
    import council_swarm
    path = run / f"swarm-{TASK}.json"
    task = council_swarm.read_task(core, path) if path.is_file() else {}
    worktree = task.get("worktree")
    if not isinstance(worktree, str) or not worktree or not Path(worktree).is_dir():
        raise ValueError("There is no submitted change to commit yet.")
    wt = Path(worktree)
    if (not any(core._same_path(wt, p) for p in core.recorded_worktrees(ledger))
            or core._is_link_or_reparse(wt)
            or core._is_link_or_reparse(wt / ".git") or not (wt / ".git").is_file()
            or not core._same_path(wt, core._fingerprint_git(wt, "rev-parse", "--show-toplevel").strip())
            or (main := core.main_checkout(wt, timeout=20)) is None
            or not core._same_path(main, ledger["checkout"])):
        raise ValueError("This is not a task worktree owned by the run.")
    base = task.get("base")
    if not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", base):
        raise ValueError("The Swarm task has no valid base commit.")
    branch = task.get("branch")
    if not isinstance(branch, str) or not branch.startswith("council/"):
        raise ValueError("The Swarm task has no valid council/ branch.")
    return wt, base, branch


def _commit(core, session, run: Path, ledger: dict, ident: str) -> dict:
    with core.session_ledger_txn(run) as current:
        if not current.get("session") or core._session_dir_from_ledger(current) != session.folder.resolve():
            raise ValueError("This run is unbound, released or belongs to another session.")
        if current["epoch"] != ledger["epoch"] or current["chair"] != ledger["chair"] or current["offer"]:
            raise ValueError("Stale run epoch or pending chair transfer.")
        s = session.read()

        def admit():
            core.check_session_authority(s, session_id=current["session"]["id"], run_name=run.name,
                                         chair=current["chair"], ident=ident, op_kind="commit")

        admit()
        wt, base, branch = _commit_task(core, run, current)
        _commit_branch(core, wt, branch)
        fingerprint = _passed_gate(run, current, s)
        # A lost result is reconciled and retried under a fresh assignment ID.
        row = s["assignments"][ident]
        candidates = {ident}
        for prior, work in s["assignments"].items():
            if prior == ident:
                break
            if (work["kind"] == "commit" and work["task"] == row["task"] and work["run"] == row["run"]
                    and work["status"] in ("interrupted", "reported", "closed")):
                candidates.add(prior)

        def note(commit):
            """What `Work.recover` needs if this process dies before its result is written."""
            result = {"exit": 0, "commit": commit, "branch": branch, "gate": "PASS", "gate_fingerprint": fingerprint}
            path = _published_path(session.folder, ident)
            core._write_utf8_atomic(path, json.dumps(result, indent=1))
            with open(path, "r+b") as fh:
                os.fsync(fh.fileno())  # the branch may survive a power failure, so this must too
            return result

        revisions = f"{base}..refs/heads/{branch}"
        for matches, commit, parent, tree in _assignment_commits(core, wt, revisions, candidates):
            try:
                _check_tree(core, wt, parent, tree, fingerprint)
            except ValueError:
                if ident in matches:
                    raise
                continue  # an earlier assignment may belong to a different gated change
            result = note(commit)
            break
        else:
            if core.staged_fingerprint(wt) != fingerprint:
                raise ValueError("The staged fingerprint changed since the gate passed.")
            tree = core._fingerprint_git(wt, "write-tree").strip()
            parent = core._fingerprint_head(wt)
            _check_tree(core, wt, parent, tree, fingerprint)
            message = row["details"]["message"]
            body = f"{message.rstrip()}\n\nCouncil-Work: {ident}\nCouncil-Session: {s['id']}\n"
            try:
                core._fingerprint_git(wt, "rev-parse", "--verify", "--quiet", "MERGE_HEAD")
            except subprocess.CalledProcessError as exc:
                if exc.returncode != 1:
                    raise
            else:
                raise ValueError("A session commit cannot complete a merge.")
            # Build and verify the object before publishing it. Never let Git resolve
            # a different index or follow a concurrent switch of HEAD at publication.
            git = [core._git_executable(), "-C", str(wt)]
            admit()  # the lease can expire while reading history and hashing the change
            # Supervisor commits use commit-tree, so repository commit hooks do not run.
            created = subprocess.run([*git, "commit-tree", "--no-gpg-sign", tree, "-p", parent, "-F", "-"],
                                     input=body.encode("utf-8"), capture_output=True, check=True, timeout=20)
            commit = created.stdout.decode("ascii").strip()
            created_info = next(_assignment_commits(core, wt, f"{commit}^!", {ident}), None)
            if created_info != ({ident}, commit, parent, tree):
                raise ValueError("The new commit's trailer, parent or tree differs from the verified change.")
            result = note(commit)
            _commit_branch(core, wt, branch)  # it may have been switched during commit preparation
            admit()  # recheck after the last potentially slow Git read, just before publication
            core._fingerprint_git(wt, "update-ref", "--no-deref", f"refs/heads/{branch}", commit, parent)
        return result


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
    if kind == "commit":
        try:
            ledger = core.load_ledger(run)
            if ledger["chair"] != row["chair"]:
                wt, _, branch = _commit_task(core, run, ledger)
                _commit_branch(core, wt, branch)
                _passed_gate(run, ledger, s)
                # Entering would advance the run epoch and invalidate even a currently matching gate.
                raise ValueError("The run has another chair. Please gate again as the current chair.")
            return _commit(core, session, run, ledger, ident)
        except subprocess.CalledProcessError as exc:
            error = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else exc.stderr
            raise ValueError(f"Git refused the commit step: {error or exc}") from exc
        except (core.ChairError, OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(str(exc)) from exc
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
            raise ValueError(f"Run {row['run']} has no Swarm task: its dispatch was refused before any work began. "
                             "Dispatch the task again.")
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
