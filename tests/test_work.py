"""Requested work runs the real Swarm commands on a real run, with a stub worker and no subscription."""
import contextlib
import io
import json
import os
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_task_mode as fixtures
from test_task_mode import council
from test_swarm import ACCEPT, worker
import council_swarm as swarm
import council_work
from council_session import Session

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

    def ask(self, kind, **details):
        ident = self.session.request_work("claude", 1, "Add hello!", kind, **details)
        with self.session._txn() as s:
            s["assignments"][ident].update(status="running")
        return ident

    def settle(self, ident, result):
        with self.session._txn() as s:
            s["assignments"][ident].update(status="reported", result=result)

    @contextlib.contextmanager
    def workers(self):
        config = council.load_config()
        config["members"]["codex"].update(enabled=True, executable=self.stub("good"), extra_args=[])
        adapter = council.ADAPTERS["codex"]

        def command(core, checkout, *args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = core.dispatch(core.build_parser().parse_args(args), config)
            return code, out.getvalue()[-2000:]

        with patch.object(council, "_roster", return_value=([worker("codex", 10, 15)], [], [])), \
                patch.object(adapter, "check_auth", return_value="stub"), \
                patch.object(adapter, "build", lambda obj, pf, ws, of, **kw: ([obj.executable()],
                                                                             pf.read_text(encoding="utf-8"))), \
                patch.object(swarm, "offer", return_value=ACCEPT), patch.object(council, "_quota_preflight"), \
                patch.object(council_work, "_council", command):
            yield

    def step(self, kind, **details):
        ident = self.ask(kind, **details)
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
