"""Requested work runs the real Swarm commands on a real run, with a stub worker and no subscription."""
import contextlib
import io
import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_task_mode as fixtures
from test_task_mode import council
from test_swarm import ACCEPT, worker
import council_swarm as swarm
import council_work
from council_session import Session, SessionError

BRIEF = "# Task\nAdd hello.\n\n## Allowed paths\n- src/**\n"


class WorkTest(unittest.TestCase):
    stub = fixtures.TaskModeTest.stub
    tearDown = fixtures.TaskModeTest.tearDown

    def setUp(self):
        fixtures.TaskModeTest.setUp(self)
        self.session = Session.create(council, self.repo / ".council" / "sessions" / "s", self.repo, "ship", ["claude"])
        with self.session._txn() as s:  # a running chair, without a supervisor
            s.update(state="RUNNING", epoch=1)
            s["lease"] = {"chair": "claude", "key": "k", "started": True, "acknowledged": True,
                          "since": time.time(), "renewed_at": time.time()}
        self.session.add_task("claude", 1, "Add hello!", "Add hello")  # not a valid Swarm task id

    def ask(self, kind, chair="claude", epoch=1, **details):
        ident = self.session.request_work(chair, epoch, "Add hello!", kind, **details)
        with self.session._txn() as s:
            s["assignments"][ident].update(status="running")
        return ident

    def settle(self, ident, result):
        with self.session._txn() as s:
            s["assignments"][ident].update(status="reported", result=result)

    @contextlib.contextmanager
    def workers(self, release=None):
        config = council.load_config()
        config["members"]["codex"].update(enabled=True, executable=self.stub("good"), extra_args=[])
        adapter = council.ADAPTERS["codex"]
        # With `release`, the worker waits for that file before it makes its change.
        held = [] if release is None else [sys.executable, "-c", "import pathlib, subprocess, sys, time\n"
                                           "while not pathlib.Path(sys.argv[1]).exists(): time.sleep(0.05)\n"
                                           "sys.exit(subprocess.call(sys.argv[2:]))", str(release),
                                           sys.executable, str(self.bin / "stub.py"), "good"]

        def command(core, checkout, *args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = core.dispatch(core.build_parser().parse_args(args), config)
            return code, out.getvalue()[-2000:]

        with patch.object(council, "_roster", return_value=([worker("codex", 10, 15)], [], [])), \
                patch.object(adapter, "check_auth", return_value="stub"), \
                patch.object(adapter, "build", lambda obj, pf, ws, of, **kw: (held or [obj.executable()],
                                                                             pf.read_text(encoding="utf-8"))), \
                patch.object(swarm, "offer", return_value=ACCEPT), patch.object(council, "_quota_preflight"), \
                patch.object(council_work, "_council", command):
            yield

    def step(self, kind, **details):
        ident = self.ask(kind, **details)
        return self.finish(ident)

    def finish(self, ident):
        council_work.main(str(self.session.folder), ident)
        result = council_work.Work(self.session).outcome(ident)
        self.settle(ident, result)
        return result

    def test_a_change_from_dispatch_to_gate(self):
        with self.workers():
            first = self.step("dispatch", member="any", tier="standard", brief=BRIEF)
            self.assertEqual((first["exit"], first["state"], first["worker"]), (0, "review", "codex"), first)
            self.assertIn("hello", Path(first["diff"]).read_text(encoding="utf-8"))
            stale = self.step("approve", fingerprint="0" * 64)
            self.assertEqual((stale["exit"], stale["state"]), (2, "review"))
            again = self.step("return", fingerprint=first["fingerprint"], text="--user-confirmed is not a flag here")
            self.assertEqual((again["exit"], again["round"]), (0, 2), again)
            done = self.step("approve", fingerprint=again["fingerprint"])
            self.assertEqual((done["exit"], done["state"]), (0, "approved"), done)
            gate = self.step("gate")
            self.assertNotEqual(gate["gate"], "pass")  # nobody independent has reviewed it
            self.assertEqual((gate["gate_fingerprint"], gate["state"]), (done["fingerprint"], "approved"), gate)
            with patch.object(council_work, "_council", return_value=(1, "Traceback")):
                self.assertIsNone(self.step("gate")["gate"])  # not the record of the gate before it
            with patch.object(council_work, "_facts", return_value={"state": None}):
                self.assertIn("no submitted change", self.step("gate")["error"])

    def hand_over(self, chair, epoch):
        """What a transfer records, without a supervisor; the next tick then moves the runs."""
        with self.session._txn() as s:
            s.update(epoch=epoch)
            s["lease"].update(chair=chair)
        self.session._follow(self.session.read())
        return self.session.read()

    def run_ledger(self):
        return council.load_ledger(self.repo / ".council" / "runs" / self.session.read()["tasks"]["Add hello!"]["run"])

    def test_a_run_follows_the_session_chair_once_its_running_work_finished(self):
        release = Path(self.tmp.name) / "release"
        with self.workers(release):
            first = self.ask("dispatch", member="any", tier="standard", brief=BRIEF)
            worker = threading.Thread(target=council_work.main, args=(str(self.session.folder), first))
            worker.start()
            try:
                run = self.session.read()["tasks"]["Add hello!"]["run"]
                deadline = time.time() + 60
                while time.time() < deadline and not ((self.repo / ".council" / "runs" / run / "chair.json").exists()
                                                      and self.run_ledger()["ops"]):
                    time.sleep(0.05)
                s = self.hand_over("gemini", 2)  # the dispatch is still running
                self.assertEqual((self.run_ledger()["chair"], s["runs"][run]["chair"]), ("claude", "claude"))
                self.assertFalse(self.session._follows(s, run))  # no step of gemini starts in it yet
            finally:
                release.touch()
                worker.join(60)
            result = council_work.Work(self.session).outcome(first)
            self.assertEqual((result["state"], result["worker"]), ("review", "codex"), result)  # published
            self.settle(first, result)
            s = self.hand_over("gemini", 2)
            ledger = self.run_ledger()
            self.assertEqual((ledger["chair"], ledger["epoch"], ledger["chairs"]), ("gemini", 2, ["claude", "gemini"]))
            self.assertEqual((s["runs"][run], self.session._unfollowed(s)),
                             ({"first": "claude", "chair": "gemini", "epoch": 2}, []))
            self.assertEqual([e["adopted"] for e in s["journal"] if e["event"] == "run moved"], [[]])
            with self.assertRaises(SessionError):
                self.ask("approve", fingerprint=result["fingerprint"])  # claude, epoch 1: the session refuses
            old = self.ask("approve", "gemini", 2, fingerprint=result["fingerprint"])
            with self.session._txn() as s:  # as if a step of the old chair got this far
                s["assignments"][old]["chair"] = "claude"
            self.assertIn("gemini still leads", self.finish(old)["error"])
            done = self.finish(self.ask("approve", "gemini", 2, fingerprint=result["fingerprint"]))
            self.assertEqual((done["exit"], done["state"]), (0, "approved"), done)
            gate = self.finish(self.ask("gate", "gemini", 2))
            self.assertEqual(gate["gate_fingerprint"], done["fingerprint"], gate)
            s = self.hand_over("gemini", 3)  # chosen again: the run and its approval stay as they are
            self.assertEqual((self.run_ledger()["epoch"], self.run_ledger()["chairs"]), (2, ["claude", "gemini"]))
            self.assertEqual(self.finish(self.ask("gate", "gemini", 3))["gate_fingerprint"], done["fingerprint"])

        # A crash after the move but before the session recorded it: the next tick only records it.
        folder = self.repo / ".council" / "runs" / run
        council.follow_session(folder, session=s["id"], epoch=3, target="claude", first="claude",
                               workers_stopped=True, rows={})
        s = self.hand_over("claude", 3)
        self.assertEqual((self.run_ledger()["epoch"], s["runs"][run]["epoch"]), (3, 3))
        # A change made outside the session stops the run from following, and says so.
        with patch.object(council, "probe_members", return_value={"codex": {
                "name": "codex", "eligible": True, "reason": "", "last_success": 0.0, "auth": "ok", "quota": 1}}):
            self.assertEqual(council.dispatch(council.build_parser().parse_args(
                ["chair", "takeover", "--dir", str(folder), "--to", "codex", "--chairman", "claude", "--epoch", "3",
                 "--user-confirmed", "--accept-drift", "--workers-stopped"]), council.load_config()), 0)
        s = self.hand_over("claude", 4)
        self.assertIn("changed outside the session", s["runs"][run]["problem"])
        self.assertEqual(self.session._unfollowed(s), [run])
        self.assertEqual(self.run_ledger()["chair"], "codex")
        # Back to the session's chair by hand: same name, another epoch. The session's steps refuse the run.
        with patch.object(council, "probe_members", return_value={"claude": {
                "name": "claude", "eligible": True, "reason": "", "last_success": 0.0, "auth": "ok", "quota": 1}}):
            self.assertEqual(council.dispatch(council.build_parser().parse_args(
                ["chair", "takeover", "--dir", str(folder), "--to", "claude", "--chairman", "codex", "--epoch", "4",
                 "--user-confirmed", "--accept-drift", "--workers-stopped"]), council.load_config()), 0)
        with self.session._txn() as s:
            s["runs"][run].pop("problem")  # even when the session missed it
        before = self.run_ledger()
        refused = self.finish(self.ask("gate", "claude", 4))
        self.assertIn("not as the session recorded it", refused["error"])
        self.assertEqual(self.run_ledger(), before)

    def test_what_an_earlier_step_left_is_settled_before_the_next_one(self):
        with self.workers():
            first = self.step("dispatch", member="any", tier="standard", brief=BRIEF)
            folder = self.repo / ".council" / "runs" / self.session.read()["tasks"]["Add hello!"]["run"]
            with council.ledger_txn(folder) as ledger:  # as if its worker had died during the step
                op = next(o for o in ledger["ops"] if o["kind"] == "task")
                op["status"] = "interrupted"
                council.save_ledger(folder, ledger)
            self.assertEqual(len(council.pending_reconcile(folder, self.run_ledger())), 1)
            self.assertEqual(council.settle_session_run(folder, "gemini", 1, "not the chair"), [])
            self.assertEqual(council.settle_session_run(folder, "claude", 2, "not its epoch"), [])
            done = self.step("approve", fingerprint=first["fingerprint"])
            self.assertEqual(council.pending_reconcile(folder, self.run_ledger()), [])
            reconciled = next(o for o in self.run_ledger()["ops"] if o["id"] == op["id"])["reconciled"]
            self.assertEqual(reconciled["note"], "claude read the result before it asked for approve")
            self.assertEqual(done["exit"], 0, done)
            with self.session._txn() as s:  # a step that left a process nobody could stop
                s["assignments"][next(iter(s["assignments"]))]["result"]["leftover"] = "still there"
            self.assertIn("still runs", self.step("gate")["error"])

    def test_text_and_numbers_from_workers_cannot_stop_the_session_from_saving(self):
        ident = self.ask("dispatch", member="any", tier="standard", brief=BRIEF)
        path = council_work._result_path(self.session.folder, ident)
        path.write_text('{"question": "a\\ud800b", "findings": [{"line": NaN, "\\udfff": -Infinity}], "round": 1}',
                        encoding="utf-8")
        result = council_work.Work(self.session).outcome(ident)
        self.settle(ident, result)
        self.assertEqual(self.session.read()["assignments"][ident]["result"],
                         {"question": "a?b", "findings": [{"line": None, "?": None}], "round": 1})

    def test_work_is_refused_when_its_brief_changed_or_its_run_has_another_chair(self):
        with self.workers():
            ident = self.ask("dispatch", member="any", tier="standard", brief=BRIEF)
            self.session.brief_path(ident).write_text(BRIEF + "- **\n", encoding="utf-8")
            council_work.main(str(self.session.folder), ident)
            result = council_work.Work(self.session).outcome(ident)
            self.assertIn("brief changed", result["error"])
            self.settle(ident, result)
            self.step("dispatch", member="any", tier="standard", brief=BRIEF)
            ident = self.ask("review")
            with self.session._txn() as s:
                s["assignments"][ident]["chair"] = "gemini"
            council_work.main(str(self.session.folder), ident)
            self.assertIn("claude still leads", council_work.Work(self.session).outcome(ident)["error"])

    def test_an_unexpected_error_still_gives_a_result(self):
        ident = self.ask("dispatch", member="any", tier="standard", brief=BRIEF)
        with patch.object(council_work, "_council", side_effect=TypeError("surprise")):
            council_work.main(str(self.session.folder), ident)
        self.assertEqual(council_work.Work(self.session).outcome(ident)["error"], "TypeError: surprise")

    def test_a_real_process_publishes_its_result_and_never_runs_twice(self):
        ident = self.ask("dispatch", member="any", tier="standard", brief=BRIEF)
        self.session.brief_path(ident).write_text("changed", encoding="utf-8")  # refused before any command runs
        work, row = council_work.Work(self.session), self.session.read()["assignments"][ident]
        self.assertFalse(work.alive(row["key"]))
        self.assertIsNone(work.outcome(ident))
        with patch.dict(os.environ, {"COUNCIL_SESSION_KEY": "chair-key"}):
            work.start(ident, row)
        deadline = time.time() + 60
        while work.alive(row["key"]) and time.time() < deadline:
            time.sleep(0.1)
        path = council_work._result_path(self.session.folder, ident)
        self.assertIn("brief changed", json.loads(path.read_text(encoding="utf-8"))["error"])
        path.unlink()
        work.start(ident, row)  # a repeat after a crash
        self.assertFalse(work.alive(row["key"]))
        self.assertIsNone(work.outcome(ident))
        self.assertTrue(work.stop(row["key"]))


if __name__ == "__main__":
    unittest.main()
