"""Supervisor loop tests: fake session, fake clock and fake sleep (no waiting or agents)."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council  # noqa: E402
import council_supervisor as supervisor  # noqa: E402

START = 1_700_000_000.0
TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z ")


class FakeClock:
    def __init__(self, now=START):
        self.now = now
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class FakeSession:
    def __init__(self, folder, ticks, records=None, read_errors=None):
        self.folder = Path(folder)
        self.ticks = list(ticks)
        self.records = list(records) if records is not None else []
        self.read_errors = list(read_errors) if read_errors is not None else []
        self.tick_calls = 0
        self.read_calls = 0
        self.agent_batches = []

    def tick(self, agents):
        self.tick_calls += 1
        self.agent_batches.append(agents)
        step = self.ticks.pop(0) if self.ticks else "COMPLETED"
        if callable(step):
            step = step(self)
        if isinstance(step, BaseException):
            raise step
        return step

    def read(self):
        self.read_calls += 1
        if self.read_errors:
            raise self.read_errors.pop(0)
        if self.records:
            return self.records.pop(0)
        return {"state": "RUNNING", "wake_at": None, "paused": False}


def read_status(session):
    return json.loads((session.folder / "runtime.json").read_text(encoding="utf-8"))


def log_lines(session):
    return (session.folder / "runtime.log").read_text(encoding="utf-8").splitlines()


class PauseTests(unittest.TestCase):
    def test_defaults_per_state(self):
        expected = {
            "SUCCESSION": 1.0,
            "INITIALIZING": 1.0,
            "REACTIVATING": 1.0,
            "STOPPING": 1.0,
            "RUNNING": 15.0,
            "BLOCKED": 60.0,
            "HIBERNATING": 60.0,
        }
        for state, wait in expected.items():
            with self.subTest(state=state):
                record = {"paused": False, "wake_at": None}
                self.assertEqual(supervisor.pause_before_next(state, record, 1000.0, None), wait)

    def test_paused_waits_five_seconds(self):
        record = {"paused": True, "wake_at": None}
        self.assertEqual(supervisor.pause_before_next("RUNNING", record, 1000.0, None), 5.0)
        self.assertEqual(supervisor.pause_before_next("HIBERNATING", record, 1000.0, None), 5.0)

    def test_hibernating_waits_until_wake_but_caps_at_limit(self):
        record = {"paused": False, "wake_at": 1000.0 + 3600.0}
        self.assertEqual(supervisor.pause_before_next("HIBERNATING", record, 1000.0, None), 60.0)
        record["wake_at"] = 1000.0 + 7.5
        self.assertEqual(supervisor.pause_before_next("HIBERNATING", record, 1000.0, None), 7.5)
        record["wake_at"] = 1000.0 - 5.0
        self.assertEqual(supervisor.pause_before_next("HIBERNATING", record, 1000.0, None), 1.0)
        record["wake_at"] = 1000.0
        self.assertEqual(supervisor.pause_before_next("HIBERNATING", record, 1000.0, None), 1.0)

    def test_hibernating_wake_in_past_waits_one_second(self):
        record = {"paused": False, "wake_at": 900.0}
        self.assertEqual(supervisor.pause_before_next("HIBERNATING", record, 1000.0, None), 1.0)
        self.assertEqual(
            supervisor.pause_before_next("HIBERNATING", record, 1000.0, {"HIBERNATING": 0.25}),
            0.25,
        )

    def test_valid_limits_override_defaults(self):
        limits = {"RUNNING": 3, "HIBERNATING": 20, "PAUSED": 2, "BLOCKED": 0.5}
        self.assertEqual(supervisor.pause_before_next("RUNNING", {"paused": False}, 0.0, limits), 3.0)
        self.assertEqual(supervisor.pause_before_next("PAUSED", {"paused": True}, 0.0, limits), 2.0)
        self.assertEqual(supervisor.pause_before_next("BLOCKED", {"paused": False}, 0.0, limits), 0.5)
        record = {"paused": False, "wake_at": 100000.0}
        self.assertEqual(supervisor.pause_before_next("HIBERNATING", record, 0.0, limits), 20.0)

    def test_invalid_limits_fall_back_to_defaults(self):
        limits = {
            "RUNNING": 0,
            "BLOCKED": -1,
            "SUCCESSION": "1",
            "INITIALIZING": float("nan"),
            "REACTIVATING": float("inf"),
            "STOPPING": True,
            "HIBERNATING": None,
            "PAUSED": 0,
            "running": 2,
        }
        record = {"paused": False, "wake_at": None}
        expected = {
            "SUCCESSION": 1.0,
            "INITIALIZING": 1.0,
            "REACTIVATING": 1.0,
            "STOPPING": 1.0,
            "RUNNING": 15.0,
            "BLOCKED": 60.0,
            "HIBERNATING": 60.0,
        }
        for state, wait in expected.items():
            with self.subTest(state=state):
                self.assertEqual(supervisor.pause_before_next(state, record, 0.0, limits), wait)
        paused = {"paused": True, "wake_at": None}
        self.assertEqual(supervisor.pause_before_next("RUNNING", paused, 0.0, limits), 5.0)

    def test_never_zero_negative_or_nan(self):
        for wake_at in (0.0, -100.0, float("nan"), float("inf"), float("-inf"), None):
            record = {"paused": False, "wake_at": wake_at}
            wait = supervisor.pause_before_next("HIBERNATING", record, 1000.0, None)
            self.assertTrue(wait > 0.0 and wait != float("inf") and wait == wait)
        record = {"paused": False, "wake_at": 100000.0}
        limits = {"HIBERNATING": float("nan"), "RUNNING": float("inf")}
        for state in ("HIBERNATING", "RUNNING"):
            wait = supervisor.pause_before_next(state, record, 0.0, limits)
            self.assertTrue(wait > 0.0 and wait != float("inf") and wait == wait)


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)

    def run_with(self, session, clock=None, make_agents=None, **kwargs):
        clock = clock or FakeClock()
        if make_agents is None:
            make_agents = lambda: object()
        code = supervisor.run(session, make_agents, clock=clock.time, sleep=clock.sleep, **kwargs)
        return code, clock

    def test_completed_returns_zero_and_writes_status_atomically(self):
        clock = FakeClock()
        session = FakeSession(self.folder, ["RUNNING", "COMPLETED"])
        code, _ = self.run_with(session, clock)
        self.assertEqual(code, 0)
        self.assertEqual(session.tick_calls, 2)
        self.assertEqual(clock.sleeps, [15.0])
        status = read_status(session)
        self.assertEqual(
            set(status), {"pid", "started_at", "last_tick_at", "state", "errors_in_a_row", "next_tick_at"}
        )
        self.assertEqual(status["pid"], os.getpid())
        self.assertEqual(status["started_at"], START)
        self.assertEqual(status["last_tick_at"], START + 15.0)
        self.assertEqual(status["state"], "COMPLETED")
        self.assertEqual(status["errors_in_a_row"], 0)
        self.assertIsNone(status["next_tick_at"])
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["runtime.json", "runtime.log"])

    def test_final_status_is_written_when_a_reader_closes_the_file(self):
        session = FakeSession(self.folder, ["RUNNING", "CANCELLED"])
        replace, busy = os.replace, []

        def refuse_at_first(src, dst):
            if json.loads(Path(src).read_text(encoding="utf-8"))["state"] == "CANCELLED" and len(busy) < 3:
                busy.append(dst)
                raise PermissionError(13, "in use")
            replace(src, dst)

        with mock.patch.object(supervisor.os, "replace", refuse_at_first), \
                mock.patch.object(supervisor.time, "sleep"):
            self.run_with(session)
        self.assertEqual(len(busy), 3)
        self.assertEqual(read_status(session)["state"], "CANCELLED")

    def test_a_refused_status_is_written_again_at_the_next_tick(self):
        session = FakeSession(self.folder, ["SUCCESSION", "SUCCESSION"])
        replace, refused = os.replace, []

        def refuse_first_tick(src, dst):
            if len(refused) < 20:
                refused.append(dst)
                raise PermissionError(13, "in use")
            replace(src, dst)

        with mock.patch.object(supervisor.os, "replace", refuse_first_tick), \
                mock.patch.object(supervisor.time, "sleep"):
            self.run_with(session, max_ticks=2)
        self.assertEqual(len(refused), 20)
        self.assertEqual(list(self.folder.glob("*.tmp")), [])
        # The second tick comes one second later, long before a routine refresh is due.
        self.assertEqual(read_status(session)["last_tick_at"], START + 1.0)

    def test_an_interrupted_retry_leaves_no_temporary_file(self):
        session = FakeSession(self.folder, ["RUNNING"])
        with mock.patch.object(supervisor.os, "replace", side_effect=PermissionError(13, "in use")), \
                mock.patch.object(supervisor.time, "sleep", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            supervisor._write_status(session, {"state": "RUNNING"})
        self.assertEqual(list(self.folder.glob("*.tmp")), [])

    def test_a_status_held_by_the_writer_is_read_again(self):
        supervisor.status_path(self.folder).write_text(json.dumps({"state": "RUNNING"}), encoding="utf-8")
        read, busy = Path.read_text, []

        def refuse_at_first(path, *args, **kwargs):
            if len(busy) < 3:
                busy.append(path)
                raise PermissionError(13, "in use")
            return read(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", refuse_at_first), mock.patch.object(supervisor.time, "sleep"):
            self.assertEqual(supervisor.read_status(self.folder), {"state": "RUNNING"})
        self.assertEqual(len(busy), 3)
        with mock.patch.object(Path, "read_text", side_effect=PermissionError(13, "denied")), \
                mock.patch.object(supervisor.time, "sleep") as sleep:
            self.assertIsNone(supervisor.read_status(self.folder))  # a lasting refusal still ends
        self.assertLess(sleep.call_count, 20)

    def test_cancelled_returns_zero(self):
        session = FakeSession(self.folder, ["CANCELLED"])
        code, clock = self.run_with(session)
        self.assertEqual(code, 0)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(read_status(session)["state"], "CANCELLED")
        self.assertEqual(len(log_lines(session)), 1)
        self.assertIn("STATE CANCELLED", log_lines(session)[0])

    def test_fast_states_poll_every_second_and_stopping_keeps_ticking(self):
        for state in ("SUCCESSION", "INITIALIZING", "REACTIVATING", "STOPPING"):
            with self.subTest(state=state):
                folder = self.folder / state
                folder.mkdir()
                session = FakeSession(folder, [state, "COMPLETED"])
                code, clock = self.run_with(session)
                self.assertEqual(code, 0)
                self.assertEqual(clock.sleeps, [1.0])
        folder = self.folder / "stopping_more"
        folder.mkdir()
        session = FakeSession(folder, ["STOPPING", "STOPPING", "COMPLETED"])
        code, clock = self.run_with(session)
        self.assertEqual(code, 0)
        self.assertEqual(session.tick_calls, 3)
        self.assertEqual(clock.sleeps, [1.0, 1.0])
        states = [line for line in log_lines(session) if " STATE " in line]
        self.assertEqual([line.split(" STATE ", 1)[1] for line in states], ["STOPPING", "COMPLETED"])

    def test_running_and_blocked_poll_intervals(self):
        session = FakeSession(self.folder, ["RUNNING", "BLOCKED", "COMPLETED"])
        code, clock = self.run_with(session)
        self.assertEqual(code, 0)
        self.assertEqual(clock.sleeps, [15.0, 60.0])

    def test_wakes_early_for_cancel_during_long_hibernation(self):
        clock = FakeClock()
        wake_at = clock.now + 36000.0
        records = [{"state": "HIBERNATING", "wake_at": wake_at, "paused": False}]
        session = FakeSession(self.folder, ["HIBERNATING", "CANCELLED"], records=records)
        code, _ = self.run_with(session, clock)
        self.assertEqual(code, 0)
        self.assertEqual(clock.sleeps, [60.0])
        self.assertEqual(session.tick_calls, 2)

    def test_paused_record_uses_paused_poll(self):
        records = [{"state": "RUNNING", "wake_at": None, "paused": True}]
        session = FakeSession(self.folder, ["RUNNING", "COMPLETED"], records=records)
        code, clock = self.run_with(session)
        self.assertEqual(code, 0)
        self.assertEqual(clock.sleeps, [5.0])

    def test_limits_reach_the_loop(self):
        session = FakeSession(self.folder, ["RUNNING", "COMPLETED"])
        code, clock = self.run_with(session, limits={"RUNNING": 2.5})
        self.assertEqual(code, 0)
        self.assertEqual(clock.sleeps, [2.5])

    def test_first_tick_busy_returns_three_at_once(self):
        calls = []

        def make_agents():
            calls.append(1)
            return object()

        session = FakeSession(self.folder, ["busy", "COMPLETED"])
        code, clock = self.run_with(session, make_agents=make_agents)
        self.assertEqual(code, 3)
        self.assertEqual(session.tick_calls, 1)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(len(calls), 1)
        self.assertFalse((self.folder / "runtime.json").exists())
        self.assertFalse((self.folder / "runtime.log").exists())

    def test_first_tick_busy_beats_max_ticks(self):
        session = FakeSession(self.folder, ["busy"])
        code, clock = self.run_with(session, max_ticks=1)
        self.assertEqual(code, 3)
        self.assertEqual(session.tick_calls, 1)
        self.assertEqual(clock.sleeps, [])

    def test_later_busy_waits_and_retries(self):
        session = FakeSession(self.folder, ["RUNNING", "busy", "busy", "COMPLETED"])
        code, clock = self.run_with(session)
        self.assertEqual(code, 0)
        self.assertEqual(session.tick_calls, 4)
        self.assertEqual(clock.sleeps, [15.0, 15.0, 15.0])
        states = [line.split(" STATE ", 1)[1] for line in log_lines(session) if " STATE " in line]
        self.assertEqual(states, ["RUNNING", "COMPLETED"])

    def test_busy_refreshes_status_every_thirty_seconds_with_last_state(self):
        seen = []

        def busy_check(session):
            path = session.folder / "runtime.json"
            seen.append(path.exists())
            if path.exists():
                path.unlink()
            return "busy"

        session = FakeSession(self.folder, ["RUNNING", busy_check, busy_check])
        code, clock = self.run_with(session, max_ticks=3)
        self.assertEqual(code, 4)
        self.assertEqual(seen, [True, False])
        status = read_status(session)
        self.assertEqual(status["state"], "RUNNING")
        self.assertEqual(status["errors_in_a_row"], 0)
        self.assertEqual(status["next_tick_at"], START + 45.0)

    def test_state_change_forces_status_refresh(self):
        seen = []

        def blocked_after_delete(session):
            path = session.folder / "runtime.json"
            if path.exists():
                path.unlink()
            return "BLOCKED"

        def completed_check(session):
            seen.append(read_status(session))
            return "COMPLETED"

        session = FakeSession(self.folder, ["RUNNING", blocked_after_delete, completed_check])
        code, clock = self.run_with(session)
        self.assertEqual(code, 0)
        self.assertEqual(clock.sleeps, [15.0, 60.0])
        self.assertEqual(seen[0]["state"], "BLOCKED")
        self.assertEqual(seen[0]["next_tick_at"], START + 15.0 + 60.0)

    def test_error_count_change_forces_status_refresh(self):
        seen = []

        def delete_and_raise(session):
            path = session.folder / "runtime.json"
            if path.exists():
                path.unlink()
            raise RuntimeError("boom")

        def completed_check(session):
            seen.append(read_status(session))
            return "COMPLETED"

        session = FakeSession(self.folder, ["RUNNING", delete_and_raise, completed_check])
        code, clock = self.run_with(session)
        self.assertEqual(code, 0)
        self.assertEqual(clock.sleeps, [15.0, 1.0])
        self.assertEqual(seen[0]["state"], "RUNNING")
        self.assertEqual(seen[0]["errors_in_a_row"], 1)
        self.assertEqual(seen[0]["next_tick_at"], START + 15.0 + 1.0)

    def test_clock_moving_backwards_refreshes_status(self):
        clock = FakeClock()
        seen = []

        def jump_back_and_delete(session):
            path = session.folder / "runtime.json"
            if path.exists():
                path.unlink()
            clock.now = START - 5.0
            return "RUNNING"

        def check(session):
            seen.append(read_status(session))
            return "COMPLETED"

        session = FakeSession(self.folder, ["RUNNING", jump_back_and_delete, check])
        code, _ = self.run_with(session, clock)
        self.assertEqual(code, 0)
        self.assertEqual(seen[0]["state"], "RUNNING")

    def test_max_ticks_counts_attempts_including_failures_and_busy(self):
        session = FakeSession(self.folder, ["RUNNING"] * 10)
        code, clock = self.run_with(session, max_ticks=3)
        self.assertEqual(code, 4)
        self.assertEqual(session.tick_calls, 3)
        self.assertEqual(clock.sleeps, [15.0, 15.0])

        folder = self.folder / "errors"
        folder.mkdir()
        session = FakeSession(folder, [RuntimeError("x")] * 10)
        code, clock = self.run_with(session, max_ticks=4)
        self.assertEqual(code, 4)
        self.assertEqual(session.tick_calls, 4)
        self.assertEqual(clock.sleeps, [1.0, 2.0, 4.0])

        folder = self.folder / "busy"
        folder.mkdir()
        session = FakeSession(folder, ["RUNNING", "busy", "busy"])
        code, clock = self.run_with(session, max_ticks=3)
        self.assertEqual(code, 4)
        self.assertEqual(session.tick_calls, 3)

        folder = self.folder / "zero"
        folder.mkdir()
        session = FakeSession(folder, ["RUNNING"])
        code, clock = self.run_with(session, max_ticks=0)
        self.assertEqual(code, 4)
        self.assertEqual(session.tick_calls, 0)
        self.assertEqual(clock.sleeps, [])

    def test_error_storm_then_recovery_exact_backoff(self):
        ticks = [RuntimeError(f"boom {i}") for i in range(10)] + ["COMPLETED"]
        session = FakeSession(self.folder, ticks)
        code, clock = self.run_with(session)
        self.assertEqual(code, 0)
        self.assertEqual(session.tick_calls, 11)
        self.assertEqual(
            clock.sleeps, [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 64.0, 128.0, 256.0, 300.0]
        )
        status = read_status(session)
        self.assertEqual(status["errors_in_a_row"], 0)
        self.assertEqual(status["state"], "COMPLETED")
        errors = [line for line in log_lines(session) if " ERROR " in line]
        self.assertEqual(len(errors), 10)

    def test_backoff_resets_after_successful_tick(self):
        seen = []

        def blocked(session):
            seen.append(read_status(session))
            return "BLOCKED"

        ticks = ["RUNNING", RuntimeError("a"), blocked, RuntimeError("b"), "COMPLETED"]
        session = FakeSession(self.folder, ticks)
        code, clock = self.run_with(session)
        self.assertEqual(code, 0)
        self.assertEqual(clock.sleeps, [15.0, 1.0, 60.0, 1.0])
        self.assertEqual(seen[0]["state"], "RUNNING")
        self.assertEqual(seen[0]["errors_in_a_row"], 1)

    def test_backoff_grows_when_read_keeps_failing(self):
        session = FakeSession(self.folder, ["RUNNING"] * 5 + ["COMPLETED"])

        def fail_read():
            raise RuntimeError("read down")

        session.read = fail_read
        code, clock = self.run_with(session)
        self.assertEqual(code, 0)
        self.assertEqual(clock.sleeps, [1.0, 2.0, 4.0, 8.0, 16.0])
        self.assertEqual(read_status(session)["errors_in_a_row"], 0)

    def test_error_text_is_sanitized_and_truncated(self):
        message = "line one\nline two\r\n" + "x" * 500
        session = FakeSession(self.folder, [ValueError(message), "COMPLETED"])
        code, _ = self.run_with(session)
        self.assertEqual(code, 0)
        lines = log_lines(session)
        error_lines = [line for line in lines if " ERROR " in line]
        self.assertEqual(len(error_lines), 1)
        detail = error_lines[0].split(" ERROR ", 1)[1]
        self.assertLessEqual(len(detail), 300)
        self.assertNotIn("\n", detail)
        self.assertNotIn("\r", detail)
        self.assertTrue(detail.startswith("ValueError: line one line two "))
        for line in lines:
            self.assertRegex(line, TIMESTAMP)

    def test_utc_timestamp_comes_from_clock(self):
        session = FakeSession(self.folder, ["COMPLETED"])
        self.run_with(session)
        self.assertTrue(log_lines(session)[0].startswith("2023-11-14T22:13:20Z STATE COMPLETED"))

    def test_state_change_logged_once_per_change(self):
        session = FakeSession(self.folder, ["RUNNING", "RUNNING", "BLOCKED", "BLOCKED", "COMPLETED"])
        code, clock = self.run_with(session)
        self.assertEqual(code, 0)
        self.assertEqual(clock.sleeps, [15.0, 15.0, 60.0, 60.0])
        lines = log_lines(session)
        self.assertEqual(len(lines), 3)
        states = [line.split(" STATE ", 1)[1] for line in lines]
        self.assertEqual(states, ["RUNNING", "BLOCKED", "COMPLETED"])
        for line in lines:
            self.assertRegex(line, TIMESTAMP)

    def test_make_agents_called_once_and_again_after_error(self):
        calls = []

        def make_agents():
            calls.append(len(calls) + 1)
            return f"agents{calls[-1]}"

        ticks = ["RUNNING", RuntimeError("x"), "RUNNING", "COMPLETED"]
        session = FakeSession(self.folder, ticks)
        code, clock = self.run_with(session, make_agents=make_agents)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [1, 2])
        self.assertEqual(session.agent_batches, ["agents1", "agents1", "agents2", "agents2"])
        self.assertEqual(clock.sleeps, [15.0, 1.0, 15.0])

    def test_make_agents_failure_does_not_end_loop(self):
        calls = []

        def make_agents():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("no agents")
            return "ok"

        session = FakeSession(self.folder, ["COMPLETED"])
        code, clock = self.run_with(session, make_agents=make_agents)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [1, 1])
        self.assertEqual(session.tick_calls, 1)
        self.assertEqual(clock.sleeps, [1.0])
        self.assertEqual(read_status(session)["state"], "COMPLETED")

    def test_read_failure_does_not_end_loop(self):
        session = FakeSession(
            self.folder, ["RUNNING", "COMPLETED"], read_errors=[ValueError("bad read")]
        )
        code, clock = self.run_with(session)
        self.assertEqual(code, 0)
        self.assertEqual(session.tick_calls, 2)
        self.assertEqual(clock.sleeps, [1.0])
        lines = log_lines(session)
        self.assertTrue(any(" ERROR ValueError: bad read" in line for line in lines))
        self.assertTrue(any(" STATE RUNNING" in line for line in lines))
        self.assertTrue(any(" STATE COMPLETED" in line for line in lines))

    def test_keyboard_interrupt_and_system_exit_end_the_loop(self):
        for error in (KeyboardInterrupt, SystemExit):
            with self.subTest(error=error.__name__):
                folder = self.folder / error.__name__
                folder.mkdir()
                session = FakeSession(folder, [error("stop")])
                clock = FakeClock()
                with self.assertRaises(error):
                    self.run_with(session, clock)
                self.assertEqual(session.tick_calls, 1)
                self.assertEqual(clock.sleeps, [])

    def test_read_only_folder_does_not_stop_the_loop(self):
        blocked = self.folder / "not-a-folder"
        blocked.write_text("file", encoding="utf-8")
        session = FakeSession(blocked, ["RUNNING", RuntimeError("x"), "COMPLETED"])
        code, clock = self.run_with(session)
        self.assertEqual(code, 0)
        self.assertEqual(session.tick_calls, 3)
        self.assertEqual(clock.sleeps, [15.0, 1.0])

    def test_log_write_failure_does_not_stop_the_loop(self):
        (self.folder / "runtime.log").mkdir()
        session = FakeSession(self.folder, ["RUNNING", "COMPLETED"])
        code, clock = self.run_with(session)
        self.assertEqual(code, 0)
        self.assertEqual(session.tick_calls, 2)
        self.assertEqual(read_status(session)["state"], "COMPLETED")

    def test_log_rotation_replaces_older_file_at_one_megabyte(self):
        log = self.folder / "runtime.log"
        old = self.folder / "runtime.log.1"
        big = b"a" * (1024 * 1024)
        log.write_bytes(big)
        old.write_bytes(b"older")
        session = FakeSession(self.folder, ["COMPLETED"])
        code, _ = self.run_with(session)
        self.assertEqual(code, 0)
        self.assertEqual(old.read_bytes(), big)
        current = log.read_bytes()
        self.assertLess(len(current), 1000)
        self.assertIn(b"STATE COMPLETED", current)

    def test_log_not_rotated_below_one_megabyte(self):
        log = self.folder / "runtime.log"
        log.write_bytes(b"a" * (1024 * 1024 - 1))
        session = FakeSession(self.folder, ["COMPLETED"])
        code, _ = self.run_with(session)
        self.assertEqual(code, 0)
        self.assertFalse((self.folder / "runtime.log.1").exists())
        self.assertGreater(log.stat().st_size, 1024 * 1024)
        self.assertIn(b"STATE COMPLETED", log.read_bytes())

    def test_status_next_tick_at_on_running_and_error(self):
        session = FakeSession(self.folder, ["RUNNING"])
        code, _ = self.run_with(session, max_ticks=1)
        self.assertEqual(code, 4)
        status = read_status(session)
        self.assertEqual(status["state"], "RUNNING")
        self.assertEqual(status["last_tick_at"], START)
        self.assertEqual(status["next_tick_at"], START + 15.0)
        self.assertEqual(status["errors_in_a_row"], 0)

        folder = self.folder / "err"
        folder.mkdir()
        session = FakeSession(folder, [RuntimeError("x")])
        code, _ = self.run_with(session, max_ticks=1)
        self.assertEqual(code, 4)
        status = read_status(session)
        self.assertIsNone(status["state"])
        self.assertEqual(status["errors_in_a_row"], 1)
        self.assertEqual(status["last_tick_at"], START)
        self.assertEqual(status["next_tick_at"], START + 1.0)

    def test_status_and_lock_helpers(self):
        self.assertIsNone(supervisor.read_status(self.folder))
        self.assertFalse(supervisor.lock_held(council, self.folder))
        self.assertFalse(supervisor.lock_path(self.folder).exists())

        supervisor.status_path(self.folder).write_text("{bad", encoding="utf-8")
        self.assertIsNone(supervisor.read_status(self.folder))
        supervisor.status_path(self.folder).write_text("[1, 2]", encoding="utf-8")
        self.assertIsNone(supervisor.read_status(self.folder))
        supervisor.status_path(self.folder).write_text(json.dumps({"state": "RUNNING"}), encoding="utf-8")
        self.assertEqual(supervisor.read_status(self.folder), {"state": "RUNNING"})

        with supervisor.acquire_lock(council, self.folder, timeout=0.1):
            self.assertTrue(supervisor.lock_held(council, self.folder))
            with self.assertRaises(TimeoutError):
                with supervisor.acquire_lock(council, self.folder, timeout=0.05):
                    pass
        self.assertFalse(supervisor.lock_held(council, self.folder))


if __name__ == "__main__":
    unittest.main()
