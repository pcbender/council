"""Durability, placement and command integration for local production events."""
from __future__ import annotations

import contextlib
from concurrent.futures import ThreadPoolExecutor
import io
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council  # noqa: E402
import council_events as events  # noqa: E402


def payload(attempt=None):
    return dict(attempt_id=attempt or str(uuid.uuid4()), event_type="dispatch.finished",
                member="codex", kind="ask")


GROUP_DEADLINE = 35  # seconds for one group of writer processes, and so for each of their waits for the lock


def group_lock(path, timeout, **kwargs):
    """The production lock, with a wait that only the group's own deadline ends: on a slow disk, eight writers can
    need longer than the production timeout."""
    return council._file_lock(path, timeout=GROUP_DEADLINE, **kwargs)


def append_group(repo, start, index, fail=False):
    rows = [payload(f"{index}/{item}") for item in range(1 if fail else 50)]
    if fail:
        # The production row is invalid, but the failure sink is writable.
        rows[0]["seconds"] = float("nan")
    start.wait(30)
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        written = events.emit_all(repo, rows, file_lock=group_lock, git_executable="git")
    if written != [not fail] * len(rows) or err.getvalue().count("production event not recorded") != int(fail):
        raise AssertionError(err.getvalue())


def hold_lock(path, ready, release):
    with council._file_lock(path, required=True):
        ready.set()
        if not release.wait(30):
            raise RuntimeError("test did not release production lock")


class FileLockWaitTest(unittest.TestCase):
    """How `_file_lock` waits for a held lock, on a fake clock."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="council-lock-")
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "held.lock"
        self.enterContext(council._file_lock(self.path, required=True))

    def wait(self, timeout, wall_step):
        """Time out on the held lock while the wall clock jumps by `wall_step` at each reading; return the delays."""
        now, wall, delays = 0.0, 1e9, []

        def wall_clock():
            nonlocal wall
            wall += wall_step
            return wall

        def sleep(seconds):
            nonlocal now
            now += seconds
            delays.append(seconds)
            if now > timeout + 1e-6:
                raise AssertionError(f"waited {now} s for a timeout of {timeout} s")

        with patch.object(council.time, "monotonic", side_effect=lambda: now), \
                patch.object(council.time, "time", side_effect=wall_clock), \
                patch.object(council.time, "sleep", side_effect=sleep), \
                self.assertRaises(TimeoutError) as caught:
            with council._file_lock(self.path, timeout=timeout, required=True):
                self.fail("took a held lock")
        self.assertEqual(str(caught.exception), f"Timed out waiting for lock {self.path}")
        return delays

    def test_wait_is_bounded_and_jittered_when_the_wall_clock_jumps(self):
        for wall_step in (0, -3600, 3600):
            with self.subTest(wall_step=wall_step):
                delays = self.wait(10, wall_step)
                self.assertAlmostEqual(sum(delays), 10, places=5)
                full = delays[:-2]  # the last ones are cut to the time that remains
                self.assertGreaterEqual(min(full), council.LOCK_MIN_DELAY)
                self.assertLessEqual(max(delays), council.LOCK_MAX_DELAY)
                self.assertGreater(len(set(full)), len(full) // 2)  # they vary
                self.assertLess(len(delays), 10 / council.LOCK_MIN_DELAY / 4)  # and do not become a busy loop

    def test_zero_timeout_is_one_attempt_without_a_sleep(self):
        self.assertEqual(self.wait(0, 0), [])


class EventTest(unittest.TestCase):
    def setUp(self):
        temp_root = Path(tempfile.gettempdir()).resolve()
        self.assertNotEqual(temp_root, Path(__file__).resolve().parents[1],
                            "Tests need a system or worker temporary directory")
        temp = tempfile.TemporaryDirectory(prefix="council-events-", dir=temp_root)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo"
        self.state = self.root / "state.json"
        self.other = self.root / "outside"
        self.other.mkdir()
        self.run_dir = self.other / "run"
        self.run_dir.mkdir()
        self.brief = self.run_dir / "brief.md"
        self.brief.write_text("PRIVATE-PROMPT\n\n## Allowed paths\n- change.txt\n", encoding="utf-8")
        self.config = json.loads(json.dumps(council.DEFAULT_CONFIG))
        self.config["delegates"] = {"ollama": {"enabled": True}}
        env = {k: v for k, v in os.environ.items()
               if k not in ("COUNCIL_CHAIRMAN", "COUNCIL_PI_RESTRICTED", "CLAUDECODE",
                            "CLAUDE_CODE_ENTRYPOINT", "AI_AGENT", "PI_CODING_AGENT")
               and not k.startswith(("CODEX_", "ANTIGRAVITY_"))}
        env.update(TEMP=str(self.other), TMP=str(self.other), TMPDIR=str(self.other),
                   COUNCIL_STATE_PATH=str(self.state), GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CEILING_DIRECTORIES=str(self.root))
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.enterContext(patch.object(council, "run_member", side_effect=self.stub))
        self.enterContext(patch.object(council, "run_ollama_task", side_effect=self.ollama))
        self.enterContext(patch.object(council, "probe_quota",
                                       return_value=council._quota_unavailable("unsupported", "stub")))
        for adapter in council.ADAPTERS.values():
            self.enterContext(patch.object(adapter, "executable", return_value="stub"))
            self.enterContext(patch.object(adapter, "check_auth", return_value="stub auth"))

    def git(self, *args, repo=None):
        return subprocess.run(["git", "-C", str(repo or self.repo), *map(str, args)],
                              capture_output=True, check=True)

    def init_repo(self, ignore=".council/\n", separate=False):
        self.repo.mkdir()
        extra = ("--separate-git-dir", self.root / "metadata") if separate else ()
        self.git("init", "-q", "-b", "main", *extra)
        if separate:
            self.git("config", "core.worktree", self.repo)
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        (self.repo / ".gitignore").write_text(ignore, encoding="utf-8")
        (self.repo / "initial.txt").write_text("initial\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "initial")

    def stub(self, name, prompt_file, workspace, out_dir, cfg, timeout, write=False, **kwargs):
        if write:
            (workspace / "change.txt").write_text("PRIVATE-CONTENT", encoding="utf-8")
        return council.RunResult(name, True, text="PRIVATE-OUTPUT", stderr="PRIVATE-STDERR",
                                 exit_code=0, started_at=123.0)

    def ollama(self, brief, workspace, allowed, cfg, **kwargs):
        return self.stub("ollama", None, workspace, None, cfg, None, write=True)

    def cli(self, *argv):
        args = council.build_parser().parse_args(list(map(str, argv)))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            result = council.dispatch(args, self.config)
        return result, err.getvalue()

    def dispatch(self, kind="ask", workspace=None, member="codex", extra=()):
        return self.cli(kind, "--brief", self.brief, "--workspace", workspace or self.repo,
                        "--member", member, "--ignore-auth", "--ignore-quota", *extra)

    def emit(self, row):
        return events.emit(self.repo, row, file_lock=council._file_lock, git_executable="git")

    def read(self):
        return events.read_events(self.repo / events.LOG)

    def start_group(self, fail=False):
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(8)
        processes = [ctx.Process(target=append_group, args=(self.repo, barrier, i, fail)) for i in range(8)]
        self.addCleanup(self.stop_processes, processes)
        for process in processes:
            process.start()
        deadline = time.monotonic() + GROUP_DEADLINE
        for process in processes:
            process.join(max(0, deadline - time.monotonic()))
            self.assertEqual(process.exitcode, 0)

    @staticmethod
    def stop_processes(processes):
        for process in processes:
            if process.is_alive():
                process.terminate()
            if process.pid is not None:
                process.join(5)

    def test_concurrent_processes_append_400_lines(self):
        self.init_repo()
        self.start_group()
        raw = (self.repo / events.LOG).read_bytes()
        self.assertTrue(raw.endswith(b"\n"))
        rows = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual(len(rows), 400)
        self.assertEqual(len({row["event_id"] for row in rows}), 400)
        self.assertFalse(any(self.read()[1].values()))

    def test_duplicate_partial_and_new_schema(self):
        self.init_repo()
        row = payload()
        self.assertTrue(self.emit(row))
        self.assertTrue(self.emit(row))
        path = self.repo / events.LOG
        first, second = map(json.loads, path.read_bytes().splitlines())
        self.assertEqual(first["event_id"], second["event_id"])
        self.assertEqual(self.read(), ([first], dict(duplicates=1, malformed=0, unsupported=0,
                                                     trailing_partial=0)))
        with path.open("ab") as stream:
            stream.write(b'{"broken"')
        self.assertEqual(self.read()[1]["trailing_partial"], 1)
        self.assertTrue(self.emit(payload()))
        with path.open("ab") as stream:
            for extra in (dict(first, event_id="with-extension", extension="optional"),
                          dict(first, schema_version=2)):
                stream.write(json.dumps(extra).encode() + b"\n")
        rows, counts = self.read()
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0], first)
        self.assertNotIn("extension", rows[-1])
        self.assertEqual(counts, dict(duplicates=1, malformed=1, unsupported=1, trailing_partial=0))

    def test_location_primary_subdir_linked_and_no_repository(self):
        self.init_repo()
        self.check_location()

    def test_location_separate_git_dir(self):
        self.init_repo(separate=True)
        self.check_location()

    def test_separate_git_dir_without_primary_backlink_warns_from_linked_checkout(self):
        self.init_repo(separate=True)
        linked = self.root / "linked"
        self.git("worktree", "add", "--detach", linked)
        self.git("config", "--unset", "core.worktree")
        code, err = self.dispatch(workspace=linked)
        self.assertEqual(code, 0)
        self.assertEqual(err.splitlines(), [
            f"council: production event not recorded: cannot determine the main checkout for {linked}"])
        self.assertFalse((linked / events.LOG.parent).exists())
        self.assertFalse((self.repo / events.LOG.parent).exists())

    def test_git_timeout_visibly_skips_resolution_and_ignore_check(self):
        self.init_repo()
        timeout = subprocess.TimeoutExpired("git", 10, stderr=b"PRIVATE-STDERR")
        with patch.object(events.subprocess, "run", side_effect=timeout) as run:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertIsNone(events.resolve_primary_checkout(self.repo, "git"))
                self.assertFalse(self.emit(payload()))
        self.assertEqual([call.kwargs["timeout"] for call in run.call_args_list], [10, 10])
        self.assertEqual(err.getvalue().splitlines(), [
            f"council: production event not recorded: cannot determine the main checkout for {self.repo}",
            f"council: production event not recorded ({self.repo / events.LOG}): TimeoutExpired",
        ])
        self.assertFalse((self.repo / events.LOG.parent).exists())

    def check_location(self):
        subdir = self.repo / "subdir"
        subdir.mkdir()
        linked = self.root / "linked worktree"
        self.git("worktree", "add", "--detach", linked)
        for workspace in (self.repo, subdir, linked, self.other):
            self.assertEqual(self.dispatch(workspace=workspace), (0, ""))
        rows, counts = self.read()
        self.assertEqual(len(rows), 3)
        self.assertFalse(any(counts.values()))
        for path in (linked, subdir, self.other):
            self.assertFalse((path / events.LOG.parent).exists())
        for row in rows:
            self.assertEqual(row["run_ref"], self.run_dir.name)
            self.assertIsNotNone(row["attempt_id"])
            self.assertTrue(all(row[key] is None for key in ("run_id", "epoch", "op_id", "chair")))

    def test_unignored_and_partially_ignored_write_nothing(self):
        self.init_repo(ignore="")
        for ignore in ("", events.LOG.as_posix() + "\n"):
            (self.repo / ".gitignore").write_text(ignore, encoding="utf-8")
            code, err = self.dispatch()
            self.assertEqual(code, 0)
            self.assertEqual(err.splitlines(), [
                f"council: production event not recorded: .council/ is not Git-ignored in {self.repo}"])
            self.assertFalse((self.repo / ".council").exists())

    def test_bare_checkout_warns(self):
        self.repo.mkdir()
        self.git("init", "--bare", "-q")
        code, err = self.dispatch()
        self.assertEqual(code, 0)
        self.assertEqual(err.splitlines(), [
            f"council: production event not recorded: cannot determine the main checkout for {self.repo}"])

    def test_distinct_unledgered_retries_and_ollama_continue_rounds(self):
        self.init_repo()
        for _ in range(2):
            self.assertEqual(self.dispatch(), (0, ""))
        def ollama(*args, **kwargs):
            result = self.ollama(*args, **kwargs)
            result.started_at = None
            return result
        with patch.object(council, "run_ollama_task", side_effect=ollama):
            for extra in ((), ("--continue",), ("--continue",)):
                code, err = self.dispatch("task", member="ollama", extra=extra)
                self.assertEqual(code, 0, err)
        rows, counts = self.read()
        self.assertFalse(any(counts.values()))
        finished = [row for row in rows if row["event_type"] == "dispatch.finished"]
        self.assertEqual(len(finished), 5)
        self.assertEqual(len(rows), 8)
        self.assertEqual(len({uuid.UUID(row["attempt_id"]) for row in finished}), 5)
        self.assertTrue(all(uuid.UUID(row["attempt_id"]).version == 4 for row in finished))
        self.assertTrue(all(uuid.UUID(row["event_id"]).version == 5 for row in rows))
        record = json.loads((self.run_dir / "ollama.task.json").read_text(encoding="utf-8"))
        for dispatch, classified in zip(rows[2::2], rows[3::2], strict=True):
            self.assertEqual(classified["attempt_id"], dispatch["attempt_id"])
            self.assertNotEqual(classified["event_id"], dispatch["event_id"])
            self.assertIsNone(dispatch["started_at"])
            self.assertIsNone(dispatch["task_status"])
            self.assertEqual(classified["task_status"], record["status"])
            self.assertEqual(classified["staged_fingerprint"], record["staged_fingerprint"])
        self.assertEqual(rows[-1]["violation_count"], len(record["violations"]))
        self.assertEqual(rows[-1]["files_changed"], len(record["files"]))
        self.assertEqual(rows[-1]["lines_changed"], record["lines_changed"])

    def test_failed_sinks_preserve_command_artifacts_and_privacy(self):
        self.init_repo()
        self.enterContext(patch.dict(os.environ, {"EVENT_TEST_PRIVATE_ENV": "PRIVATE-ENVIRONMENT"}))
        with patch.object(events, "emit_all", return_value=[]):
            consult_code, _ = self.dispatch("consult")
            consult_artifacts = {name: (self.run_dir / name).read_bytes()
                                 for name in ("codex.md", "codex.meta.json")}
            self.assertEqual(self.dispatch("task", extra=("--task-id", "first"))[0], 0)
            task_code, _ = self.dispatch("task", extra=("--task-id", "first", "--continue"))
        task_record = self.run_dir / "first-codex.task.json"
        task_report = self.run_dir / "first-codex.md"
        baseline_record = json.loads(task_record.read_bytes())
        baseline_report = task_report.read_bytes()
        self.assertEqual((consult_code, task_code), (0, 0))
        (self.repo / events.LOG.parent).mkdir(parents=True)
        (self.repo / events.LOG).mkdir()  # A real open failure on both Windows and POSIX.
        code, err = self.dispatch("consult")
        self.assertEqual(code, consult_code)
        self.assertEqual(err.count("production event not recorded"), 1)
        for name, baseline in consult_artifacts.items():
            self.assertEqual((self.run_dir / name).read_bytes(), baseline)
        code, err = self.dispatch("task", extra=("--task-id", "first", "--continue"))
        self.assertEqual(code, task_code, err)
        self.assertEqual(err.count("production event not recorded"), 2)
        record = json.loads(task_record.read_bytes())
        self.assertEqual(set(record), set(baseline_record))
        self.assertEqual(record["status"], "DONE")
        del record["created_at"], baseline_record["created_at"]
        self.assertEqual(record, baseline_record)
        self.assertEqual(task_report.read_bytes(), baseline_report)
        failure_bytes = (self.repo / events.FAILURES).read_bytes()
        self.assertEqual(len(failure_bytes.splitlines()), 3)
        for line in failure_bytes.splitlines():
            self.assertEqual(set(json.loads(line)),
                             {"event_id", "event_type", "attempt_id", "reason", "recorded_at"})
        (self.repo / events.LOG).rmdir()
        code, err = self.dispatch("task", extra=("--task-id", "first", "--continue"))
        self.assertEqual(code, task_code, err)
        self.assertNotIn(b"PRIVATE-", failure_bytes + (self.repo / events.LOG).read_bytes())
        (self.repo / events.LOG).unlink()
        (self.repo / events.LOG).mkdir()
        (self.repo / events.FAILURES).unlink()
        (self.repo / events.FAILURES).mkdir()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertFalse(self.emit(payload()))
        self.assertEqual(err.getvalue().count("production event not recorded"), 1)

    def test_concurrent_failures_each_have_a_record(self):
        self.init_repo()
        self.start_group(fail=True)
        rows = [json.loads(line) for line in (self.repo / events.FAILURES).read_bytes().splitlines()]
        self.assertEqual(len(rows), 8)
        self.assertEqual(len({row["event_id"] for row in rows}), 8)
        self.assertFalse((self.repo / events.LOG).exists())

    def test_production_lock_timeout_waits_once_and_records_both_failures(self):
        self.init_repo()
        ctx = multiprocessing.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        target = self.repo / events.LOG.with_suffix(".lock")
        process = ctx.Process(target=hold_lock, args=(target, ready, release))
        process.start()
        self.addCleanup(self.stop_processes, [process])
        try:
            self.assertTrue(ready.wait(10))
            rows = [payload(), dict(payload(), event_type="task.classified")]
            start = time.monotonic()
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(events.emit_all(self.repo, rows, file_lock=council._file_lock,
                                                 git_executable="git"), [False, False])
            elapsed = time.monotonic() - start
            self.assertGreaterEqual(elapsed, 9.5)
            self.assertLess(elapsed, 19)
            self.assertEqual(err.getvalue().splitlines(), [
                f"council: production event not recorded ({self.repo / events.LOG}): TimeoutError"] * 2)
            failures = [json.loads(line) for line in (self.repo / events.FAILURES).read_bytes().splitlines()]
            self.assertEqual([(row["attempt_id"], row["event_type"], row["reason"]) for row in failures],
                             [(row["attempt_id"], row["event_type"], "TimeoutError") for row in rows])
            self.assertFalse((self.repo / events.LOG).exists())
        finally:
            release.set()
        process.join(5)
        self.assertEqual(process.exitcode, 0)

    def test_review_preserves_meta_and_verdict(self):
        self.init_repo()
        (self.repo / "initial.txt").write_text("changed\n", encoding="utf-8")
        with patch.object(events, "emit_all", return_value=[]):
            self.assertEqual(self.dispatch("review"), (0, ""))
        artifacts = {name: (self.run_dir / name).read_bytes()
                     for name in ("codex.meta.json", "codex.verdict.json")}
        self.assertEqual(self.dispatch("review"), (0, ""))
        for name, baseline in artifacts.items():
            self.assertEqual((self.run_dir / name).read_bytes(), baseline)
        rows, counts = self.read()
        self.assertFalse(any(counts.values()))
        self.assertEqual([(row["event_type"], row["kind"]) for row in rows],
                         [("dispatch.finished", "review")])

    def init_ledger(self):
        self.init_repo()
        self.run_dir = self.repo / ".council" / "runs" / "ledgered"
        self.run_dir.mkdir(parents=True)
        brief = self.run_dir / self.brief.name
        brief.write_bytes(self.brief.read_bytes())
        self.brief = brief
        self.assert_code(0, "chair", "init", "--dir", self.run_dir, "--chairman", "claude")

    def assert_code(self, expected, *argv):
        code, err = self.cli(*argv)
        self.assertEqual(code, expected, err)

    def takeover(self):
        self.assert_code(0, "chair", "takeover", "--dir", self.run_dir, "--chairman", "claude",
                         "--epoch", "1", "--to", "gemini", "--user-confirmed")

    def test_adopted_task_uses_original_producing_operation(self):
        self.init_ledger()
        old = ("--chairman", "claude", "--epoch", "1")
        new = ("--chairman", "gemini", "--epoch", "2")

        def during(*args, **kwargs):
            if kwargs.get("write"):
                self.takeover()
            return self.stub(*args, **kwargs)

        with patch.object(council, "run_member", side_effect=during):
            code, err = self.dispatch("task", extra=old)
            self.assertEqual(code, 1, err)
        self.assertEqual(self.dispatch(extra=new), (0, ""))
        ledger = council.load_ledger(self.run_dir)
        old_op, new_op = ledger["ops"]
        self.assertEqual(old_op["status"], "superseded")
        self.assertIn(old_op["id"], {op_id for event in ledger["chair_events"]
                                    for op_id in event.get("adopted", [])})
        rows, _ = self.read()
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1]["task_status"], "SUPERSEDED")
        for row, op, chair in zip(rows, (old_op, old_op, new_op), ("claude", "claude", "gemini"), strict=True):
            self.assertEqual(row["epoch"], op["epoch"])
            self.assertEqual(row["op_id"], op["id"])
            self.assertEqual((row["run_ref"], row["run_id"], row["chair"]),
                             (self.run_dir.name, ledger["run_id"], chair))
            self.assertEqual(row["attempt_id"], f"{ledger['run_id']}/{op['id']}")
        self.assertEqual(len({row["event_id"] for row in rows}), 3)

    def test_gate_and_takeover_while_production_lock_is_held(self):
        self.init_ledger()
        target = self.repo / events.LOG.with_suffix(".lock")
        ctx = multiprocessing.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        process = ctx.Process(target=hold_lock, args=(target, ready, release))
        process.start()
        self.addCleanup(self.stop_processes, [process])
        self.assertTrue(ready.wait(10))
        entering = threading.Event()
        lock = council._file_lock

        @contextlib.contextmanager
        def observed(path, *args, **kwargs):
            if path == target:
                entering.set()
            with lock(path, *args, **kwargs):
                yield

        with patch.object(council, "_file_lock", side_effect=observed), ThreadPoolExecutor(1) as pool:
            owner = ("--chairman", "claude", "--epoch", "1")
            running = pool.submit(self.dispatch, "task", extra=owner)
            try:
                self.assertTrue(entering.wait(8), running.exception() if running.done() else None)
                with lock(self.run_dir / council.LEDGER_LOCK, timeout=0.1, required=True):
                    ledger = council.load_ledger(self.run_dir)
                    op = ledger["ops"][0]
                    self.assertEqual(op["status"], "done")
                    self.assertFalse(council.op_live(self.run_dir, op))
                    self.assertTrue((self.run_dir / "codex.task.json").is_file())
                start = time.monotonic()
                self.assert_code(1, "gate", "--dir", self.run_dir, "--workspace", self.repo, *owner)
                self.takeover()
                self.assertLess(time.monotonic() - start, 8)
                self.assertFalse(running.done())
            finally:
                release.set()
            self.assertEqual(running.result(timeout=5)[0], 0)
        process.join(5)
        self.assertEqual(process.exitcode, 0)
        self.assertEqual(len(self.read()[0]), 2)

    def test_dispatch_event_survives_publication_error(self):
        self.init_ledger()
        with patch.object(council, "publish_operation_inputs", side_effect=council.ChairError("test failure")):
            code, err = self.dispatch("task", extra=("--chairman", "claude", "--epoch", "1"))
        self.assertEqual(code, 2, err)
        self.assertIn("test failure", err)
        rows, _ = self.read()
        self.assertEqual([row["event_type"] for row in rows], ["dispatch.finished"])
        self.assertFalse((self.run_dir / "codex.task.json").exists())

    def test_unexpected_emitter_error_preserves_command_return_code(self):
        self.init_repo()
        with patch.object(events, "emit_all", side_effect=RuntimeError("PRIVATE-DETAIL")) as emit:
            code, err = self.dispatch("consult")
        emit.assert_called_once()
        self.assertEqual(code, 0)
        self.assertTrue((self.run_dir / "codex.meta.json").is_file())
        self.assertEqual(err.splitlines(), ["council: production event not recorded: RuntimeError"])

    def test_keyboard_interrupt_during_publication_skips_emission(self):
        self.init_ledger()
        with patch.object(council, "publish_operation_inputs", side_effect=KeyboardInterrupt), \
                patch.object(council._DispatchEvents, "emit") as emit:
            with self.assertRaises(KeyboardInterrupt):
                self.dispatch("task", extra=("--chairman", "claude", "--epoch", "1"))
        emit.assert_not_called()

    def test_event_retention_is_independent_of_state_pruning(self):
        self.init_repo()
        origin = datetime(2025, 1, 1, tzinfo=timezone.utc)
        retained = 0
        final = origin + timedelta(days=30)
        for index in range(100):
            when = origin + timedelta(days=30 * index / 99)
            with patch.object(council.time, "time", return_value=when.timestamp()), \
                    patch.object(events, "_time", return_value=when.isoformat()):
                self.assertEqual(self.dispatch(), (0, ""))
            retained += when >= final - timedelta(days=7)
        rows, _ = self.read()
        self.assertEqual(len(rows), 100)
        self.assertEqual((rows[0]["recorded_at"], rows[-1]["recorded_at"]),
                         (origin.isoformat(), final.isoformat()))
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(set(state), {"history", "cooldowns", "auth"})
        self.assertEqual(len(state["history"]), retained)
        history_row = state["history"][-1]
        self.assertEqual(set(history_row), {"target", "kind", "tier", "model", "ok", "quota_hit", "seconds", "ts"})
        state["history"] = [dict(history_row, ts=final.timestamp() + i) for i in range(510)]
        self.state.write_text(json.dumps(state), encoding="utf-8")
        with patch.object(council.time, "time", return_value=final.timestamp() + 511):
            self.assertEqual(self.dispatch(), (0, ""))
        updated = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(len(updated["history"]), 500)
        self.assertEqual(updated["history"][0], state["history"][11])
        self.assertEqual(len(self.read()[0]), 101)
