"""Kill-and-recover tests for Council sessions with real supervisor and chair processes.

Each scenario starts a real supervisor process (a small driver around
``council_supervisor.run``) and real chair processes through ``ProcessAgent``.
Chairs write their own start, heartbeat and end evidence so exclusivity and
process identity are checked from the chairs' evidence, not only session state.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
COUNCIL_PY = SCRIPTS / "council.py"
CHAIR_SCRIPT = Path(__file__).resolve().with_name("session_chair.py")
sys.path.insert(0, str(SCRIPTS))

import council  # noqa: E402
import council_process  # noqa: E402
import council_supervisor  # noqa: E402
from council_session import Session  # noqa: E402

MANDATE_LIMITS = {
    "soft_percent": 90,
    "margin_percent": 5,
    "checkpoint_seconds": 15.0,
    "start_seconds": 10.0,
    "stop_seconds": 5.0,
    "lease_seconds": 60.0,
    "cooldown_seconds": 30.0,
    "recheck_seconds": 0.4,
}
SUPERVISOR_LIMITS = {
    "INITIALIZING": 0.05,
    "SUCCESSION": 0.05,
    "RUNNING": 0.05,
    "REACTIVATING": 0.05,
    "HIBERNATING": 0.05,
    "BLOCKED": 0.05,
    "PAUSED": 0.05,
    "STOPPING": 0.05,
}
DEFAULT_CONTROL = {
    "ack": True,
    "exit_before_ack": False,
    "checkpoint": True,
    "renew": True,
    "poll_seconds": 0.03,
    "heartbeat_seconds": 0.1,
    "renew_seconds": 1.0,
    "max_lifetime": 120.0,
}

SUPERVISOR_DRIVER = r"""
import json
import os
from pathlib import Path
import sys
import time

SCRIPTS_DIR = Path(sys.argv[7])
sys.path.insert(0, str(SCRIPTS_DIR))
import council
import council_agents
import council_supervisor
from council_session import Session

FOLDER = Path(sys.argv[1])
AGENTS_FILE = Path(sys.argv[2])
TARGET = sys.argv[3]
READY_PATH = Path(sys.argv[4]) if sys.argv[4] else None
RELEASE_PATH = Path(sys.argv[5]) if sys.argv[5] else None
LIMITS = json.loads(sys.argv[6]) if sys.argv[6] else {}


def write_ready(info):
    tmp = READY_PATH.with_name(READY_PATH.name + "." + str(os.getpid()) + ".tmp")
    tmp.write_text(json.dumps(info), encoding="utf-8")
    os.replace(tmp, READY_PATH)


def wait_for_release():
    deadline = time.monotonic() + 180.0
    while time.monotonic() < deadline:
        if RELEASE_PATH is not None and RELEASE_PATH.exists():
            return
        time.sleep(0.03)
    os._exit(5)


def matches_target(state):
    if not TARGET or TARGET == "after_launch" or READY_PATH is None:
        return False
    kind, _, value = TARGET.partition(":")
    if kind == "state":
        return state.get("state") == value and not state.get("transition")
    if kind == "stage":
        # The first chair passes through the same stages while the session is INITIALIZING.
        return state.get("state") == "SUCCESSION" and (state.get("transition") or {}).get("stage") == value
    return False


class HookedSession(Session):
    def tick(self, agents):
        result = super().tick(agents)
        if READY_PATH is not None and not READY_PATH.exists():
            state = self.read()
            if matches_target(state):
                write_ready({
                    "pid": os.getpid(),
                    "result": result,
                    "state": state.get("state"),
                    "stage": (state.get("transition") or {}).get("stage"),
                    "epoch": state.get("epoch"),
                    "lease": state.get("lease"),
                    "transition": state.get("transition"),
                })
                wait_for_release()
        return result


class LaunchHook:
    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def start(self, brief, key):
        token = self.inner.start(brief, key)
        if READY_PATH is not None and not READY_PATH.exists():
            write_ready({"pid": os.getpid(), "key": key, "token": token,
                         "chair": getattr(self.inner, "name", None)})
            wait_for_release()
        return token


def main():
    session = Session(council, FOLDER)

    def make_agents():
        agents = council_agents.load_agents(AGENTS_FILE, session)
        if TARGET == "after_launch":
            return {name: LaunchHook(agent) for name, agent in agents.items()}
        return agents

    try:
        with council_supervisor.acquire_lock(council, FOLDER, timeout=10):
            return council_supervisor.run(HookedSession(council, FOLDER), make_agents, limits=LIMITS)
    except Exception:
        import traceback
        traceback.print_exc()
        return 9


if __name__ == "__main__":
    sys.exit(main())
"""


def process_alive(pid: int, created) -> bool:
    return bool(pid) and created is not None and council_process._created(pid) == created


def hard_kill(pid: int, created) -> None:
    if not pid or pid == os.getpid() or created is None:
        return
    if os.name == "nt":
        import ctypes as ct
        from ctypes.wintypes import BOOL, DWORD, HANDLE, LPVOID

        kernel = ct.WinDLL("kernel32", use_last_error=True)
        open_proc = kernel.OpenProcess
        open_proc.restype = HANDLE
        open_proc.argtypes = (DWORD, BOOL, DWORD)
        get_times = kernel.GetProcessTimes
        get_times.restype = BOOL
        get_times.argtypes = (HANDLE, LPVOID, LPVOID, LPVOID, LPVOID)
        terminate = kernel.TerminateProcess
        terminate.restype = BOOL
        terminate.argtypes = (HANDLE, DWORD)
        close_handle = kernel.CloseHandle
        close_handle.restype = BOOL
        close_handle.argtypes = (HANDLE,)
        handle = open_proc(0x101001, False, pid)
        if not handle:
            return
        try:
            times = [ct.c_ulonglong() for _ in range(4)]
            if get_times(handle, *(ct.byref(t) for t in times)) and times[0].value == created:
                terminate(handle, 1)
        finally:
            close_handle(handle)
        return
    if council_process._created(pid) != created:
        return
    sig = getattr(signal, "SIGKILL", signal.SIGTERM)
    with contextlib.suppress(OSError, ProcessLookupError):
        os.kill(pid, sig)


def retry(action, errors, timeout=5.0):
    """Windows refuses to open or replace a file for the moment another process uses it."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return action()
        except errors:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def read_json(path: Path) -> dict:
    return retry(lambda: json.loads(path.read_text(encoding="utf-8")), (OSError, ValueError))


def write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        retry(lambda: os.replace(tmp, path), PermissionError)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def read_evidence(evidence_dir: Path) -> list[dict]:
    records = []
    for start in sorted(evidence_dir.glob("*.start.json")):
        data = read_json(start)
        alive_path = evidence_dir / (start.name[:-len(".start.json")] + ".alive.json")
        alive = read_json(alive_path) if alive_path.is_file() else {}
        data["heartbeat_ns"] = alive.get("heartbeat_ns") or data["started_ns"]
        data["ended_ns"] = alive.get("ended_ns")
        data["reason"] = alive.get("reason")
        data["peers"] = alive.get("peers")
        data["last_alive_ns"] = data["ended_ns"] if data["ended_ns"] is not None else data["heartbeat_ns"]
        records.append(data)
    records.sort(key=lambda row: row["started_ns"])
    return records


class Supervisor:
    def __init__(self, proc, created, ready_path, release_path, log_path):
        self.proc = proc
        self.pid = proc.pid
        self.created = created
        self.ready_path = ready_path
        self.release_path = release_path
        self.log_path = log_path

    def alive(self):
        return self.proc.poll() is None

    def log(self):
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def release(self):
        self.release_path.write_text("release\n", encoding="utf-8")

    def kill_and_wait(self):
        hard_kill(self.pid, self.created)
        if self.proc.poll() is None:
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        deadline = time.monotonic() + 5.0
        while process_alive(self.pid, self.created) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not process_alive(self.pid, self.created), (
            f"supervisor {self.pid} still alive after kill\n{self.log()}")


class Scenario:
    def __init__(self, test, name, chairs=("codex", "claude"), limits=None):
        self.test = test
        self.name = name
        self.chairs = list(chairs)
        self.folder = test.repo / ".council" / "sessions" / name
        mandate = dict(MANDATE_LIMITS)
        mandate.update(limits or {})
        Session.create(council, self.folder, test.repo, f"recover {name}", self.chairs,
                       constraints=["keep records across chairs"], **mandate)
        test.sessions.append(self.folder)
        test.evidence_dirs.append(test.root / f"evidence-{name}")
        self.cfg = test.root / f"cfg-{name}"
        self.cfg.mkdir(parents=True, exist_ok=True)
        self.evidence_dir = test.root / f"evidence-{name}"
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        self.status_files = {}
        self.control_files = {}
        agents = {}
        for chair in self.chairs:
            status = self.cfg / f"{chair}.status.json"
            control = self.cfg / f"{chair}.control.json"
            self.status_files[chair] = status
            self.control_files[chair] = control
            write_json_atomic(control, dict(DEFAULT_CONTROL))
            self.write_status_file(chair, used=10)
            agents[chair] = {
                "argv": [sys.executable, "-B", str(CHAIR_SCRIPT), str(control), str(self.evidence_dir)],
                "status_file": str(status.resolve()),
            }
        self.agents_file = self.cfg / "agents.json"
        self.agents_file.write_text(json.dumps({"agents": agents}), encoding="utf-8")
        self.sups = []
        self.max_epoch = 0
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.closed:
            return False
        for sup in self.sups:
            if sup.proc.poll() is None:
                with contextlib.suppress(Exception):
                    sup.kill_and_wait()
        with contextlib.suppress(Exception):
            session = Session(council, self.folder)
            if session.read()["state"] not in ("CANCELLED", "COMPLETED"):
                session.cancel()
        proc_dir = self.folder / "processes"
        if proc_dir.is_dir():
            for entry in sorted(proc_dir.iterdir()):
                if entry.is_dir():
                    with contextlib.suppress(Exception):
                        council_process.stop(proc_dir, entry.name, grace=1.0)
        return False

    def run_council(self, *args, timeout=45.0):
        return self.test.run_council(*args, timeout=timeout)

    def write_status_file(self, chair, used=10, resets_at=None, auth="ok"):
        if resets_at is None:
            resets_at = time.time() + 3600.0
        write_json_atomic(self.status_files[chair], {
            "auth": auth,
            "pools": [{
                "id": f"{chair}-pool",
                "used": used,
                "resets_at": resets_at,
                "confidence": "measured" if used is not None else "unknown",
            }],
        })

    def set_status(self, chair, used=10, resets_at=None, auth="ok"):
        self.write_status_file(chair, used=used, resets_at=resets_at, auth=auth)

    def set_control(self, chair, **changes):
        path = self.control_files[chair]
        data = {}
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(path.read_text(encoding="utf-8"))
        data.update(changes)
        write_json_atomic(path, data)

    def start_supervisor(self, label="sup", target="", limits=None):
        ready = self.test.root / f"{self.name}-{label}-ready.json"
        release = self.test.root / f"{self.name}-{label}-release.json"
        log_path = self.test.root / f"{self.name}-{label}.log"
        handle = open(log_path, "wb")
        self.test.log_handles.append(handle)
        cmd = [
            sys.executable, "-B", str(self.test.supervisor_script),
            str(self.folder), str(self.agents_file), target,
            str(ready) if target else "", str(release),
            json.dumps(limits if limits is not None else SUPERVISOR_LIMITS), str(SCRIPTS),
        ]
        proc = subprocess.Popen(cmd, cwd=str(self.test.other_cwd), env=self.test.env(),
                                stdout=handle, stderr=subprocess.STDOUT)
        created = council_process._created(proc.pid)
        sup = Supervisor(proc, created, ready, release, log_path)
        self.sups.append(sup)
        self.test.supervisors.append(sup)
        if created is None:
            proc.wait(timeout=10)
            raise AssertionError(f"supervisor exited immediately (code {proc.returncode}):\n{sup.log()}")
        return sup

    def checked_state(self):
        state = Session(council, self.folder).read()
        epoch = state["epoch"]
        if epoch < self.max_epoch:
            self.test.fail(f"epoch decreased from {self.max_epoch} to {epoch} in scenario {self.name}")
        self.max_epoch = epoch
        return state

    def describe(self, state):
        lease = state.get("lease") or {}
        transition = state.get("transition") or {}
        lines = [
            f"scenario={self.name} state={state.get('state')} epoch={state.get('epoch')} "
            f"stage={transition.get('stage')} chair={lease.get('chair')} "
            f"started={lease.get('started')} acknowledged={lease.get('acknowledged')}",
        ]
        try:
            records = read_evidence(self.evidence_dir)
            summary = ", ".join(
                f"{r['chair']}/{r['epoch']} pid={r['pid']} "
                f"{'ended' if r['ended_ns'] is not None else 'open'}"
                for r in records)
            lines.append("evidence: " + (summary or "none"))
        except Exception as exc:
            lines.append(f"evidence unreadable: {exc}")
        for sup in self.sups:
            tail = sup.log().strip().splitlines()[-15:]
            lines.append(f"supervisor {sup.pid} rc={sup.proc.poll()}:\n  " + "\n  ".join(tail))
        return "\n".join(lines)

    def wait(self, predicate, timeout=30.0, message="condition not met"):
        deadline = time.monotonic() + timeout
        last = None
        while True:
            last = self.checked_state()
            if predicate(last):
                return last
            if time.monotonic() >= deadline:
                raise AssertionError(f"{message} within {timeout}s\n{self.describe(last)}")
            time.sleep(0.03)

    def evidence(self):
        return read_evidence(self.evidence_dir)

    def has_start(self, chair, epoch):
        return any(r["chair"] == chair and r["epoch"] == epoch for r in self.evidence())

    def record_for(self, chair, epoch, records=None):
        records = self.evidence() if records is None else records
        matches = [r for r in records if r["chair"] == chair and r["epoch"] == epoch]
        self.test.assertEqual(
            len(matches), 1,
            f"expected one start record for {chair} epoch {epoch}, got {len(matches)}: "
            + ", ".join(f"pid={r['pid']}" for r in matches))
        return matches[0]

    def seed_records(self, state):
        lease = state["lease"]
        chair, epoch = lease["chair"], state["epoch"]
        session = Session(council, self.folder)
        session.add_task(chair, epoch, "t1", "survive the handoff")
        session.record(chair, epoch, "decisions", "use deterministic stages")
        seeded = self.checked_state()
        self.test.assertEqual(seeded["tasks"]["t1"]["title"], "survive the handoff")
        self.test.assertIn("use deterministic stages", seeded["decisions"])

    def kill_chair(self, record):
        pid = record["pid"]
        created = record["created"]
        self.test.assertIsNotNone(created, f"no OS process identity for chair {record.get('chair')} pid {pid}")
        hard_kill(pid, created)
        token = council_process.token(record["key"])
        self.wait(lambda state: not process_alive(pid, created)
                  and not council_process.alive(self.folder / "processes", token), timeout=15.0,
                  message=f"chair {record.get('chair')} pid {pid} did not exit after kill")

    def release_all(self):
        for sup in self.sups:
            with contextlib.suppress(OSError):
                sup.release()

    def assert_records_survived(self, final_state, records):
        self.test.assertEqual(final_state["tasks"]["t1"]["title"], "survive the handoff")
        self.test.assertIn("use deterministic stages", final_state["decisions"])
        self.test.assertGreaterEqual(len(records), 2)
        for record in records[1:]:
            brief = record["brief"]
            self.test.assertIn("t1", brief.get("tasks", {}),
                               f"{record['chair']} epoch {record['epoch']} brief lost the task")
            self.test.assertEqual(brief["tasks"]["t1"]["title"], "survive the handoff")
            self.test.assertIn("use deterministic stages", brief.get("decisions", []),
                               f"{record['chair']} epoch {record['epoch']} brief lost the decision")

    def assert_exactly_one_process_per_key(self, records, state):
        groups = {}
        for record in records:
            groups.setdefault(record["key"], []).append(record)
        rows = state["processes"]
        self.test.assertEqual(len(rows), len({row["key"] for row in rows}),
                              "the session recorded the same process key more than once")
        self.test.assertEqual(set(groups), {row["key"] for row in rows},
                              "chair start evidence and recorded process keys disagree")
        by_key = {record["key"]: record for record in records}
        for row in rows:
            record = by_key[row["key"]]
            self.test.assertEqual(row["agent"], record["chair"])
            self.test.assertEqual(row["epoch"], record["epoch"])
        for key, group in groups.items():
            self.test.assertEqual(
                len(group), 1,
                f"key {key} started {len(group)} chair processes: "
                + ", ".join(f"pid={r['pid']}" for r in group))
            record = group[0]
            self.test.assertEqual(record["token"], hashlib.sha256(key.encode("utf-8")).hexdigest())
            self.test.assertTrue(key.endswith(f":{record['epoch']}"), f"key {key} does not match epoch {record['epoch']}")

    def assert_exclusive(self, records):
        self.test.assertGreaterEqual(len(records), 1)
        for record in records:
            self.test.assertIsNotNone(record.get("created"),
                                      f"chair {record['chair']} epoch {record['epoch']} wrote no process identity")
            self.test.assertIsNotNone(record.get("pid"))
            # A chair killed before its first heartbeat leaves no peer list; its successor still reports it.
            self.test.assertFalse(record["peers"], f"{record['chair']} epoch {record['epoch']} started while "
                                                   f"another chair was alive: {record['peers']}")
            self.test.assertGreaterEqual(record["heartbeat_ns"], record["started_ns"])
            if record["ended_ns"] is not None:
                self.test.assertGreaterEqual(record["ended_ns"], record["heartbeat_ns"])
        for prev, nxt in zip(records, records[1:]):
            self.test.assertGreaterEqual(
                nxt["started_ns"], prev["last_alive_ns"],
                f"chair processes overlapped: {prev['chair']} epoch {prev['epoch']} pid {prev['pid']} "
                f"alive until {prev['last_alive_ns']} then {nxt['chair']} epoch {nxt['epoch']} "
                f"pid {nxt['pid']} started {nxt['started_ns']}")

    def assert_epoch_history(self, records, final_state):
        journal_epochs = [row["epoch"] for row in final_state["journal"]]
        self.test.assertEqual(journal_epochs, sorted(journal_epochs), "journal epoch decreased")
        chair_epochs = [row["epoch"] for row in final_state["journal"] if row.get("event") == "chair"]
        self.test.assertEqual(chair_epochs, sorted(chair_epochs))
        self.test.assertEqual(len(chair_epochs), len(set(chair_epochs)), "a chair epoch repeated")
        record_epochs = [record["epoch"] for record in records]
        self.test.assertEqual(record_epochs, sorted(record_epochs), "chair start order does not follow epochs")
        self.test.assertEqual(record_epochs, chair_epochs, "chair evidence does not match session chair history")
        self.test.assertGreaterEqual(final_state["epoch"], max(chair_epochs, default=0))
        self.test.assertEqual(final_state["epoch"], self.max_epoch, "watcher missed the final epoch")

    def assert_stale_refused(self, chair, epoch):
        res = self.run_council("session", "renew", "--dir", self.folder, "--chairman", chair, "--epoch", str(epoch))
        combined = (res.stdout or "") + (res.stderr or "")
        self.test.assertNotEqual(res.returncode, 0,
                                 f"stale command from {chair} epoch {epoch} was accepted: {combined}")
        self.test.assertTrue(
            any(text in combined for text in ("does not hold the chair", "lease has ended", "changing chairs")),
            f"stale refusal did not explain itself: {combined!r}")

    def assert_no_process_left(self, state):
        self.test.assertEqual(state["state"], "CANCELLED")
        for row in state["processes"]:
            token = council_process.token(row["key"])
            self.test.assertFalse(council_process.alive(self.folder / "processes", token),
                                  f"process for {row['key']} is still alive")
            self.test.assertEqual(row["status"], "stopped", f"process row was not verified stopped: {row}")
        for record in self.evidence():  # independent of what council_process reports
            self.test.assertFalse(process_alive(record["pid"], record["created"]),
                                  f"{record['chair']} epoch {record['epoch']} pid {record['pid']} is still alive")
        self.test.assertFalse(council_supervisor.lock_held(council, self.folder), "supervisor lock is still held")
        for sup in self.sups:
            self.test.assertIsNotNone(sup.proc.poll(), f"supervisor pid {sup.pid} is still running")

    def cancel_and_wait(self):
        survivors = [sup for sup in self.sups if sup.proc.poll() is None]
        res = self.run_council("session", "cancel", "--dir", self.folder, "--user-confirmed")
        self.test.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
        self.release_all()

        def settled(state):
            if state["state"] != "CANCELLED":
                return False
            if any(sup.proc.poll() is None for sup in survivors):
                return False
            if council_supervisor.lock_held(council, self.folder):
                return False
            return not any(
                council_process.alive(self.folder / "processes", council_process.token(row["key"]))
                for row in state["processes"])

        state = self.wait(settled, timeout=40.0,
                          message="supervisor or chair processes did not end after cancel")
        for sup in survivors:
            self.test.assertEqual(sup.proc.returncode, 0, f"supervisor {sup.pid} failed:\n{sup.log()}")
        self.assert_no_process_left(state)
        self.closed = True
        return state


class SessionRecoveryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="council recovery test ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "isolated home"
        self.home.mkdir()
        self.repo = self.root / "checkout"
        self.repo.mkdir()
        self.other_cwd = self.root / "other cwd"
        self.other_cwd.mkdir()
        git = ["git", "-C", str(self.repo), "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run([*git, "init", "-q"], check=True, capture_output=True, timeout=20.0)
        (self.repo / "README.txt").write_text("initial\n", encoding="utf-8")
        subprocess.run([*git, "add", "README.txt"], check=True, capture_output=True, timeout=20.0)
        subprocess.run([*git, "commit", "-qm", "initial"], check=True, capture_output=True, timeout=20.0)
        self.supervisor_script = self.root / "supervisor_driver.py"
        self.supervisor_script.write_text(SUPERVISOR_DRIVER, encoding="utf-8")
        self.sessions = []
        self.evidence_dirs = []
        self.supervisors = []
        self.log_handles = []
        self.addCleanup(self.cleanup_processes)

    def env(self):
        base = dict(os.environ)
        base["HOME"] = str(self.home)
        base["USERPROFILE"] = str(self.home)
        base["PYTHONDONTWRITEBYTECODE"] = "1"
        return base

    def run_council(self, *args, timeout=45.0):
        return subprocess.run(
            [sys.executable, "-B", str(COUNCIL_PY), *map(str, args)],
            cwd=str(self.other_cwd), env=self.env(),
            capture_output=True, text=True, timeout=timeout,
        )

    def cleanup_processes(self):
        failures = []
        for sup in self.supervisors:
            try:
                if sup.proc.poll() is None:
                    sup.proc.kill()
                sup.proc.wait(timeout=10)
                if process_alive(sup.pid, sup.created):
                    hard_kill(sup.pid, sup.created)
                    deadline = time.monotonic() + 5.0
                    while process_alive(sup.pid, sup.created) and time.monotonic() < deadline:
                        time.sleep(0.02)
                    if process_alive(sup.pid, sup.created):
                        failures.append(f"supervisor pid {sup.pid} still alive")
            except Exception as exc:
                failures.append(f"supervisor pid {sup.pid}: {exc}")
        for handle in self.log_handles:
            with contextlib.suppress(Exception):
                handle.close()
        for folder in self.sessions:
            proc_dir = folder / "processes"
            if not proc_dir.is_dir():
                continue
            for entry in sorted(proc_dir.iterdir()):
                if not entry.is_dir():
                    continue
                try:
                    ok = council_process.stop(proc_dir, entry.name, grace=1.0)
                    still_alive = council_process.alive(proc_dir, entry.name)
                    if not ok or still_alive:
                        failures.append(
                            f"process {folder.name}/{entry.name}: stop={ok} alive={still_alive}")
                except Exception as exc:
                    failures.append(f"process {folder.name}/{entry.name}: {exc}")
            if council_supervisor.lock_held(council, folder):
                failures.append(f"supervisor lock still held for {folder}")
        for evidence_dir in self.evidence_dirs:
            try:
                for record in read_evidence(evidence_dir):
                    pid, created = record["pid"], record["created"]
                    if process_alive(pid, created):
                        failures.append(f"chair {record['key']} pid {pid} survived its stop")
                        hard_kill(pid, created)
                        deadline = time.monotonic() + 5.0
                        while process_alive(pid, created) and time.monotonic() < deadline:
                            time.sleep(0.02)
            except Exception as exc:
                failures.append(f"evidence {evidence_dir.name}: {exc}")
        if failures:
            self.fail("Failed to stop test processes:\n" + "\n".join(failures))

    def test_chair_killed_while_running_is_replaced_at_higher_epoch(self):
        with Scenario(self, "chair-killed-running") as scene:
            scene.start_supervisor(label="sup")
            first = scene.wait(
                lambda s: s["state"] == "RUNNING" and not s.get("transition")
                and scene.has_start("codex", 1),
                message="initial chair did not reach RUNNING")
            scene.seed_records(first)
            scene.kill_chair(scene.record_for("codex", 1))
            second = scene.wait(
                lambda s: s["state"] == "RUNNING" and not s.get("transition")
                and s["epoch"] == 2 and s["lease"]["chair"] == "claude"
                and scene.has_start("claude", 2),
                message="killed chair was not replaced by claude at epoch 2")
            self.assertGreater(second["epoch"], first["epoch"])
            scene.assert_stale_refused("codex", 1)
            canceled = scene.cancel_and_wait()
            records = scene.evidence()
            scene.assert_exactly_one_process_per_key(records, canceled)
            scene.assert_exclusive(records)
            scene.assert_records_survived(canceled, records)
            scene.assert_epoch_history(records, canceled)
            self.assertEqual([(r["chair"], r["epoch"]) for r in records],
                             [("codex", 1), ("claude", 2)])

    def test_quota_soft_threshold_checkpoints_and_succeeds_orderly(self):
        with Scenario(self, "quota-checkpoint") as scene:
            scene.start_supervisor(label="sup")
            first = scene.wait(
                lambda s: s["state"] == "RUNNING" and not s.get("transition")
                and scene.has_start("codex", 1),
                message="initial chair did not reach RUNNING")
            scene.seed_records(first)
            scene.set_status("codex", used=95)
            second = scene.wait(
                lambda s: s["state"] == "RUNNING" and not s.get("transition")
                and s["epoch"] == 2 and s["lease"]["chair"] == "claude"
                and scene.has_start("claude", 2),
                message="quota crossing did not hand off to claude at epoch 2")
            checkpoint = second["checkpoint"]
            self.assertIsNotNone(checkpoint, "no checkpoint was saved before the orderly handoff")
            self.assertEqual((checkpoint["chair"], checkpoint["epoch"]), ("codex", 1))
            self.assertIn("handoff notes from codex at epoch 1", checkpoint["notes"])
            records = scene.evidence()
            codex = scene.record_for("codex", 1, records)
            claude = scene.record_for("claude", 2, records)
            self.assertTrue((scene.folder / "checkpoints" / codex["token"]).is_file(),
                            "the checkpoint request marker was never written")
            self.assertEqual(claude["brief"]["last_checkpoint"]["notes"], checkpoint["notes"])
            self.assertEqual(codex["reason"], "stopped", "the engine did not stop the outgoing chair")
            scene.assert_stale_refused("codex", 1)
            canceled = scene.cancel_and_wait()
            records = scene.evidence()
            scene.assert_exactly_one_process_per_key(records, canceled)
            scene.assert_exclusive(records)
            scene.assert_records_survived(canceled, records)
            scene.assert_epoch_history(records, canceled)

    def test_quota_succession_proceeds_when_chair_ignores_checkpoint(self):
        with Scenario(self, "quota-ignore-checkpoint", limits={"checkpoint_seconds": 1.5}) as scene:
            scene.set_control("codex", checkpoint=False)
            scene.start_supervisor(label="sup")
            first = scene.wait(
                lambda s: s["state"] == "RUNNING" and not s.get("transition")
                and scene.has_start("codex", 1),
                message="initial chair did not reach RUNNING")
            scene.seed_records(first)
            scene.set_status("codex", used=95)
            second = scene.wait(
                lambda s: s["state"] == "RUNNING" and not s.get("transition")
                and s["epoch"] == 2 and s["lease"]["chair"] == "claude"
                and scene.has_start("claude", 2),
                message="succession did not proceed when the chair ignored the checkpoint request")
            self.assertIsNone(second["checkpoint"], "the ignoring chair should not have saved a checkpoint")
            records = scene.evidence()
            codex = scene.record_for("codex", 1, records)
            claude = scene.record_for("claude", 2, records)
            self.assertTrue((scene.folder / "checkpoints" / codex["token"]).is_file(),
                            "the checkpoint request marker was never written")
            self.assertIsNone(claude["brief"]["last_checkpoint"])
            self.assertEqual(codex["reason"], "stopped", "the engine did not stop the outgoing chair")
            canceled = scene.cancel_and_wait()
            records = scene.evidence()
            scene.assert_exactly_one_process_per_key(records, canceled)
            scene.assert_exclusive(records)
            scene.assert_records_survived(canceled, records)
            scene.assert_epoch_history(records, canceled)

    def test_supervisor_killed_at_each_stage_recovers(self):
        targets = ("state:RUNNING", "stage:QUIESCE", "stage:CHECKPOINT", "stage:SELECT",
                   "stage:TRANSFER", "stage:RESTORE", "stage:RESUME")
        for target in targets:
            with self.subTest(target=target):
                self.run_supervisor_kill_at(target)

    def run_supervisor_kill_at(self, target):
        kind, _, value = target.partition(":")
        with Scenario(self, f"stage-{value}") as scene:
            sup1 = scene.start_supervisor(label="sup1", target=target)
            if kind == "state":
                ready_condition = (
                    lambda s: s["state"] == "RUNNING" and not s.get("transition")
                    and scene.has_start("codex", 1) and sup1.ready_path.is_file())
            else:
                ready_condition = (
                    lambda s: s["state"] == "RUNNING" and not s.get("transition")
                    and scene.has_start("codex", 1))
            first = scene.wait(ready_condition, message=f"initial chair did not reach RUNNING before {target}")
            scene.seed_records(first)
            if kind == "state":
                sup1.kill_and_wait()
                self.assertFalse(council_supervisor.lock_held(council, scene.folder))
                codex = scene.record_for("codex", 1)
                self.assertTrue(process_alive(codex["pid"], codex["created"]),
                                "the chair did not survive its supervisor")
                scene.kill_chair(codex)
            else:
                scene.set_status("codex", used=95)
                scene.wait(lambda s: sup1.ready_path.is_file(), timeout=30.0,
                           message=f"supervisor driver did not reach {target}")
                ready = json.loads(sup1.ready_path.read_text(encoding="utf-8"))
                self.assertEqual(ready["pid"], sup1.pid)
                self.assertEqual(ready["stage"], value)
                snapshot = scene.checked_state()
                self.assertEqual(snapshot["state"], "SUCCESSION")
                self.assertEqual(snapshot["transition"]["stage"], value)
                sup1.kill_and_wait()
                self.assertFalse(council_supervisor.lock_held(council, scene.folder))
            scene.start_supervisor(label="sup2")
            second = scene.wait(
                lambda s: s["state"] == "RUNNING" and not s.get("transition")
                and s["epoch"] == 2 and s["lease"]["chair"] == "claude"
                and scene.has_start("claude", 2),
                message=f"replacement supervisor did not finish the succession from {target}")
            self.assertGreater(second["epoch"], first["epoch"])
            scene.assert_stale_refused("codex", 1)
            canceled = scene.cancel_and_wait()
            records = scene.evidence()
            scene.assert_exactly_one_process_per_key(records, canceled)
            scene.assert_exclusive(records)
            scene.assert_records_survived(canceled, records)
            scene.assert_epoch_history(records, canceled)
            self.assertEqual([(r["chair"], r["epoch"]) for r in records],
                             [("codex", 1), ("claude", 2)])

    def test_chair_killed_during_checkpoint_and_successor_killed_during_restore(self):
        # With these limits and no checkpoint, only noticing that the process is gone moves the session on.
        with Scenario(self, "killed-checkpoint-restore", chairs=("codex", "claude", "gemini"),
                      limits={"checkpoint_seconds": 90.0, "start_seconds": 90.0}) as scene:
            scene.set_control("codex", checkpoint=False)
            scene.set_control("claude", ack=False)
            sup = scene.start_supervisor(label="sup", target="stage:CHECKPOINT")
            first = scene.wait(
                lambda s: s["state"] == "RUNNING" and not s.get("transition")
                and scene.has_start("codex", 1),
                message="initial chair did not reach RUNNING")
            scene.seed_records(first)
            scene.set_status("codex", used=95)
            scene.wait(lambda s: sup.ready_path.is_file(), timeout=30.0,
                       message="supervisor driver did not reach CHECKPOINT")
            at_checkpoint = scene.checked_state()
            self.assertEqual(at_checkpoint["state"], "SUCCESSION")
            self.assertEqual(at_checkpoint["transition"]["stage"], "CHECKPOINT")
            self.assertEqual(at_checkpoint["lease"]["chair"], "codex")
            scene.kill_chair(scene.record_for("codex", 1))
            sup.release()
            scene.wait(
                lambda s: (s.get("transition") or {}).get("stage") == "RESTORE"
                and s["lease"] is not None and s["lease"]["chair"] == "claude"
                and s["lease"]["started"] and scene.has_start("claude", 2),
                timeout=30.0, message="claude was not started during RESTORE")
            at_restore = scene.checked_state()
            self.assertEqual(at_restore["state"], "SUCCESSION")
            self.assertEqual(at_restore["transition"]["stage"], "RESTORE")
            self.assertFalse(at_restore["lease"]["acknowledged"], "claude acknowledged before it was killed")
            scene.kill_chair(scene.record_for("claude", 2))
            second = scene.wait(
                lambda s: s["state"] == "RUNNING" and not s.get("transition")
                and s["epoch"] == 3 and s["lease"]["chair"] == "gemini"
                and scene.has_start("gemini", 3),
                timeout=30.0, message="gemini did not take over after the failed claude start")
            self.assertIsNone(second["checkpoint"])
            self.assertEqual([(row["chair"], row["reason"]) for row in second["journal"]
                              if row["event"] == "chair failed"], [("claude", "exited before it was ready")])
            self.assertEqual(second["failures"].get("claude"), 1)
            self.assertGreater(second["cooldowns"].get("claude", 0), time.time())
            scene.assert_stale_refused("codex", 1)
            scene.assert_stale_refused("claude", 2)
            canceled = scene.cancel_and_wait()
            records = scene.evidence()
            scene.assert_exactly_one_process_per_key(records, canceled)
            scene.assert_exclusive(records)
            scene.assert_records_survived(canceled, records)
            scene.assert_epoch_history(records, canceled)
            self.assertEqual([(r["chair"], r["epoch"]) for r in records],
                             [("codex", 1), ("claude", 2), ("gemini", 3)])

    def test_supervisor_killed_after_launch_before_start_recorded_does_not_relaunch(self):
        with Scenario(self, "kill-after-launch") as scene:
            sup1 = scene.start_supervisor(label="sup1")
            first = scene.wait(
                lambda s: s["state"] == "RUNNING" and not s.get("transition")
                and scene.has_start("codex", 1),
                message="initial chair did not reach RUNNING")
            scene.seed_records(first)
            sup1.kill_and_wait()
            scene.set_status("codex", used=95)
            sup2 = scene.start_supervisor(label="sup2", target="after_launch")
            scene.wait(lambda s: sup2.ready_path.is_file() and scene.has_start("claude", 2),
                       timeout=30.0, message="the successor was not launched")
            ready = json.loads(sup2.ready_path.read_text(encoding="utf-8"))
            self.assertEqual(ready["pid"], sup2.pid)
            successor_key = ready["key"]
            self.assertTrue(successor_key.endswith(":2"))
            mid = scene.checked_state()
            self.assertEqual(mid["state"], "SUCCESSION")
            self.assertEqual(mid["transition"]["stage"], "RESTORE")
            self.assertEqual(mid["lease"]["chair"], "claude")
            self.assertFalse(mid["lease"]["started"],
                             "the start was recorded before the supervisor was killed")
            launched = [r for r in scene.evidence() if r["key"] == successor_key]
            self.assertEqual(len(launched), 1)
            born = launched[0]
            sup2.kill_and_wait()
            self.assertTrue(process_alive(born["pid"], born["created"]),
                            "the successor chair did not survive the supervisor kill")
            scene.start_supervisor(label="sup3")
            second = scene.wait(
                lambda s: s["state"] == "RUNNING" and not s.get("transition")
                and s["epoch"] == 2 and s["lease"]["chair"] == "claude"
                and scene.has_start("claude", 2),
                timeout=30.0, message="the restarted supervisor did not resume the successor")
            after = scene.evidence()
            same_key = [r for r in after if r["key"] == successor_key]
            self.assertEqual(
                len(same_key), 1,
                "the restarted supervisor launched a second process for the same key: "
                + ", ".join(f"pid={r['pid']}" for r in same_key))
            self.assertEqual(same_key[0]["pid"], born["pid"])
            self.assertEqual(same_key[0]["instance"], born["instance"])
            self.assertEqual(len([p for p in second["processes"] if p["key"] == successor_key]), 1)
            scene.assert_stale_refused("codex", 1)
            canceled = scene.cancel_and_wait()
            records = scene.evidence()
            scene.assert_exactly_one_process_per_key(records, canceled)
            scene.assert_exclusive(records)
            scene.assert_records_survived(canceled, records)
            scene.assert_epoch_history(records, canceled)

    def test_hibernate_supervisor_kill_restart_and_reactivation_after_reset(self):
        with Scenario(self, "hibernate-restart") as scene:
            sup1 = scene.start_supervisor(label="sup1", target="state:HIBERNATING")
            first = scene.wait(
                lambda s: s["state"] == "RUNNING" and not s.get("transition")
                and scene.has_start("codex", 1),
                message="initial chair did not reach RUNNING")
            scene.seed_records(first)
            far_reset = time.time() + 600.0
            scene.set_status("codex", used=95, resets_at=far_reset)
            scene.set_status("claude", used=95, resets_at=far_reset)
            scene.wait(lambda s: sup1.ready_path.is_file(), timeout=30.0,
                       message="supervisor driver did not reach HIBERNATING")
            hibernating = scene.checked_state()
            self.assertEqual(hibernating["state"], "HIBERNATING")
            self.assertIsNone(hibernating["lease"])
            self.assertEqual(hibernating["recovers_at"], far_reset)
            sup1.kill_and_wait()
            self.assertFalse(council_supervisor.lock_held(council, scene.folder))
            self.assertEqual(scene.checked_state()["state"], "HIBERNATING")
            sup2 = scene.start_supervisor(label="sup2")

            def ticked(_):
                status = council_supervisor.read_status(scene.folder) or {}
                return (status.get("pid"), status.get("state")) == (sup2.pid, "HIBERNATING")

            scene.wait(ticked, timeout=20.0, message="restarted supervisor did not tick in HIBERNATING")
            self.assertFalse(scene.has_start("codex", 2), "a chair started before the reset passed")
            reset_at = time.time() + 2.0
            for chair in ("codex", "claude"):
                scene.set_status(chair, used=95, resets_at=reset_at)
            second = scene.wait(
                lambda s: s["state"] == "RUNNING" and not s.get("transition")
                and s["epoch"] == 2 and s["lease"]["chair"] == "codex"
                and scene.has_start("codex", 2),
                timeout=30.0, message="chair was not reactivated after the reset")
            self.assertGreater(second["epoch"], first["epoch"])
            self.assertTrue(any(row.get("event") == "hibernate" for row in second["journal"]))
            reactivated = [row["at"] for row in second["journal"] if row["event"] == "chair"][-1]
            self.assertGreaterEqual(reactivated, reset_at, "a chair was reactivated before the reset")
            records = scene.evidence()
            self.assertEqual([(r["chair"], r["epoch"]) for r in records],
                             [("codex", 1), ("codex", 2)])
            self.assertEqual(records[0]["reason"], "stopped", "the engine did not stop the chair before hibernating")
            scene.assert_stale_refused("codex", 1)
            canceled = scene.cancel_and_wait()
            records = scene.evidence()
            scene.assert_exactly_one_process_per_key(records, canceled)
            scene.assert_exclusive(records)
            scene.assert_records_survived(canceled, records)
            scene.assert_epoch_history(records, canceled)

    def test_cancel_during_succession_ends_all_chairs_and_supervisor(self):
        with Scenario(self, "cancel-during-succession", limits={"checkpoint_seconds": 8.0}) as scene:
            sup = scene.start_supervisor(label="sup", target="stage:RESUME")
            first = scene.wait(
                lambda s: s["state"] == "RUNNING" and not s.get("transition")
                and scene.has_start("codex", 1),
                message="initial chair did not reach RUNNING")
            scene.seed_records(first)
            scene.set_status("codex", used=95)
            scene.wait(lambda s: sup.ready_path.is_file() and scene.has_start("claude", 2),
                       timeout=30.0, message="supervisor driver did not reach RESUME stage")
            at_resume = scene.checked_state()
            self.assertEqual(at_resume["state"], "SUCCESSION")
            self.assertEqual(at_resume["transition"]["stage"], "RESUME")
            self.assertEqual(at_resume["epoch"], 2)
            self.assertEqual(at_resume["lease"]["chair"], "claude")
            self.assertTrue(at_resume["lease"]["acknowledged"])
            claude = scene.record_for("claude", 2)
            self.assertTrue(process_alive(claude["pid"], claude["created"]))
            self.assertTrue(council_process.alive(scene.folder / "processes",
                                                  council_process.token(claude["key"])))
            res = scene.run_council("session", "cancel", "--dir", scene.folder, "--user-confirmed")
            self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
            after_cancel = scene.checked_state()
            self.assertEqual(after_cancel["state"], "CANCELLED")
            scene.release_all()
            scene.wait(lambda s: sup.proc.poll() is not None, timeout=30.0,
                       message="supervisor did not exit after cancel during succession")
            self.assertEqual(sup.proc.returncode, 0, sup.log())
            canceled = scene.checked_state()
            scene.assert_no_process_left(canceled)
            records = scene.evidence()
            scene.assert_exactly_one_process_per_key(records, canceled)
            scene.assert_exclusive(records)
            self.assertEqual([(r["chair"], r["epoch"]) for r in records],
                             [("codex", 1), ("claude", 2)])
            for record in records:
                self.assertEqual(record["reason"], "stopped",
                                 f"the engine did not stop {record['chair']} epoch {record['epoch']}")
            scene.assert_records_survived(canceled, records)
            scene.assert_epoch_history(records, canceled)
            scene.assert_stale_refused("codex", 1)
            scene.assert_stale_refused("claude", 2)
            scene.closed = True


if __name__ == "__main__":
    unittest.main()
