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
        self.session = Session.create(council, self.repo / ".council" / "sessions" / "s", self.repo, "ship",
                                      ["claude", "gemini", "codex"])
        with self.session._txn() as s:  # a running chair, without a supervisor
            s.update(state="RUNNING", epoch=1)
            s["lease"] = {"chair": "claude", "key": "k", "started": True, "acknowledged": True,
                          "since": time.time(), "renewed_at": time.time()}
        self.session.add_task("claude", 1, "Add hello!", "Add hello")  # not a valid Swarm task id

    def ask(self, kind, chair=None, epoch=None, **details):
        s = self.session.read()
        chair = chair or s["lease"]["chair"]
        epoch = s["epoch"] if epoch is None else epoch
        ident = self.session.request_work(chair, epoch, "Add hello!", kind, **details)
        with self.session._txn() as st:
            st["assignments"][ident].update(status="running")
        return ident

    def settle(self, ident, result):
        with self.session._txn() as s:
            s["assignments"][ident].update(status="reported", result=result)

    def hand_over(self, chair, epoch):
        with self.session._txn() as s:
            s.update(epoch=epoch, state="RUNNING", paused=False, transition=None)
            s["lease"] = {"chair": chair, "key": f"k-{epoch}", "started": True, "acknowledged": True,
                          "since": time.time(), "renewed_at": time.time()}

    def run_ledger(self):
        return council.load_ledger(self.repo / ".council" / "runs" / self.session.read()["tasks"]["Add hello!"]["run"])

    @contextlib.contextmanager
    def workers(self, *enabled):
        enabled = enabled or ("codex",)
        config = council.load_config()
        roster = []
        orig_run_member = council.run_member

        def run_member_or_review(member, prompt_file, workspace, run_dir, cfg, timeout, *, write=False, **kwargs):
            if write:
                return orig_run_member(member, prompt_file, workspace, run_dir, cfg, timeout, write=True, **kwargs)
            return council.RunResult(member=member, ok=True, text=json.dumps({"verdict": "pass"}))

        patches = contextlib.ExitStack()
        with patches:
            for name in enabled:
                config["members"][name].update(enabled=True, executable=self.stub("good"), extra_args=[])
                adapter = council.ADAPTERS[name]
                patches.enter_context(patch.object(adapter, "check_auth", return_value="stub"))
                patches.enter_context(patch.object(
                    adapter, "build", lambda obj, pf, ws, of, **kw: ([obj.executable()], pf.read_text(encoding="utf-8"))))
                row = worker(name, 10, 15)
                row["profiles"]["fast"] = dict(row["profiles"]["standard"])
                roster.append(row)
            patches.enter_context(patch.object(council, "load_config", return_value=config))
            patches.enter_context(patch.object(council, "run_member", side_effect=run_member_or_review))

            def command(core, checkout, *args, work_id=None):
                out = io.StringIO()
                env_ctx = patch.dict(os.environ, {"COUNCIL_SESSION_WORK": work_id}) if work_id else contextlib.nullcontext()
                with env_ctx, contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    code = core.dispatch(core.build_parser().parse_args(args), config)
                return code, out.getvalue()[-2000:]

            patches.enter_context(patch.object(council, "_roster", return_value=(roster, [], [])))
            patches.enter_context(patch.object(swarm, "offer", return_value=ACCEPT))
            patches.enter_context(patch.object(council, "_quota_preflight"))
            patches.enter_context(patch.object(council_work, "_council", command))
            yield config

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
            self.assertIn("does not hold the chair", council_work.Work(self.session).outcome(ident)["error"])

    def test_mid_worker_succession_and_pause_preserve_submission(self):
        for change in ("transfer", "pause"):
            with self.subTest(change=change):
                self.tearDown()
                self.setUp()
                with self.workers():
                    orig_task = council.cmd_task
                    calls = []

                    def during_task(args, config):
                        calls.append(args.member)
                        code = orig_task(args, config)
                        if change == "transfer":
                            self.hand_over("gemini", 2)
                        else:
                            self.session.pause(True)
                        return code

                    with patch.object(council, "cmd_task", side_effect=during_task):
                        res = self.step("dispatch", member="any", tier="standard", brief=BRIEF)
                    self.assertEqual((res["exit"], res["state"], res["worker"], calls), (0, "review", "codex", ["codex"]))
                    self.assertEqual(self.run_ledger()["chair"], "claude")

    def test_mid_review_succession_preserves_verdict_and_proof(self):
        with self.workers("claude", "gemini", "codex"):
            first = self.step("dispatch", member="claude", tier="fast", brief=BRIEF)
            self.assertEqual((first["exit"], first["state"], first["independent_review"]["verdict"]),
                             (0, "review", "pass"))
            # Run an explicit review where session transfers mid-run_member: proof must still save.
            orig_run = council.cmd_run

            def during_review(args, config, kind="review"):
                code = orig_run(args, config, kind=kind)
                self.hand_over("gemini", 2)
                return code

            with patch.object(council, "cmd_run", side_effect=during_review):
                rev = self.step("review")
            self.assertEqual((rev["exit"], rev["independent_review"]["epoch"], rev["independent_review"]["run_id"]),
                             (0, 1, self.run_ledger()["run_id"]))

    def test_lazy_entry_refusals_atomicity_and_succession_to_gate(self):
        with self.workers("claude", "gemini", "codex"):
            # claude chairs & authors fast task; gemini reviews at epoch 1; codex remains eligible.
            first = self.step("dispatch", member="claude", tier="fast", brief=BRIEF)
            self.assertEqual(first["state"], "review")
            done = self.step("approve", fingerprint=first["fingerprint"])
            self.assertEqual(done["state"], "approved")
            self.hand_over("gemini", 2)

            # Precondition failure before entry leaves run at claude epoch 1.
            bad_gate = self.ask("gate")
            with patch.object(council_work, "_facts", return_value={"state": None}):
                council_work.main(str(self.session.folder), bad_gate)
            err = council_work.Work(self.session).outcome(bad_gate)["error"]
            self.settle(bad_gate, {"error": err})
            self.assertIn("no submitted change", err)
            self.assertEqual((self.run_ledger()["chair"], self.run_ledger()["epoch"]), ("claude", 1))

            # Simulated crash inside session_enter leaves claude epoch 1 intact, then retry succeeds.
            rev_id = self.ask("review")
            with patch.object(council, "save_ledger", side_effect=RuntimeError("crash")):
                council_work.main(str(self.session.folder), rev_id)
            self.assertEqual((self.run_ledger()["chair"], self.run_ledger()["epoch"]), ("claude", 1))
            council_work.main(str(self.session.folder), rev_id)
            rev = council_work.Work(self.session).outcome(rev_id)
            self.settle(rev_id, rev)
            self.assertEqual((rev["exit"], rev["independent_review"]["reviewer"], rev["independent_review"]["epoch"]),
                             (0, "codex", 2))
            ledger = self.run_ledger()
            self.assertEqual((ledger["chair"], ledger["epoch"], ledger["chairs"]), ("gemini", 2, ["claude", "gemini"]))
            self.assertEqual(ledger["chair_events"][-1]["action"], "session")
            # Epoch 1 approval became void; gemini re-approves and gates cleanly.
            self.assertEqual(rev["state"], "review")
            reapproved = self.step("approve", fingerprint=first["fingerprint"])
            self.assertEqual((reapproved["exit"], reapproved["state"]), (0, "approved"))
            gated = self.step("gate")
            self.assertEqual((gated["exit"], gated["gate"], gated["gate_fingerprint"]),
                             (0, "pass", first["fingerprint"]))

            # Reviewer-exhaustion refusal: entering codex (last remaining reviewer) is refused without mutating ledger.
            self.hand_over("codex", 3)
            exhausted = self.step("gate")
            self.assertIn("0 eligible reviewer", exhausted["error"])
            self.assertEqual((self.run_ledger()["chair"], self.run_ledger()["epoch"]), ("gemini", 2))

    def test_same_chair_return_preserves_epoch_and_approvals(self):
        with self.workers("claude", "gemini", "codex"):
            first = self.step("dispatch", member="claude", tier="fast", brief=BRIEF)
            approved = self.step("approve", fingerprint=first["fingerprint"])
            self.assertEqual(approved["state"], "approved")
            self.hand_over("gemini", 2)  # gemini never touches this run
            self.hand_over("claude", 3)
            gated = self.step("gate")
            self.assertEqual((gated["exit"], gated["gate"], self.run_ledger()["epoch"]), (0, "pass", 1))

    def test_bound_run_refuses_hand_commands_wrong_kind_unbound_work_and_ollama_test_cmd(self):
        with self.workers("claude", "gemini", "codex"):
            first = self.step("dispatch", member="any", tier="standard", brief=BRIEF)
            run_name = self.session.read()["tasks"]["Add hello!"]["run"]
            run_dir = self.repo / ".council" / "runs" / run_name
            cfg = council.load_config()

            for argv in (
                ["chair", "offer", "--dir", str(run_dir), "--chairman", "claude", "--epoch", "1", "--to", "gemini", "--user-confirmed"],
                ["chair", "accept", "--dir", str(run_dir), "--chairman", "gemini", "--epoch", "1", "--user-confirmed"],
                ["chair", "cancel", "--dir", str(run_dir), "--chairman", "claude", "--epoch", "1", "--user-confirmed"],
                ["chair", "takeover", "--dir", str(run_dir), "--chairman", "claude", "--epoch", "1", "--to", "gemini", "--user-confirmed"],
                ["chair", "handoff", "--chairman", "claude", "--to", "gemini", "--notes", str(self.session.brief_path(next(iter(self.session.read()["assignments"])))), "--dir", str(run_dir), "--epoch", "1", "--user-confirmed"],
            ):
                with self.subTest(argv=argv[:2]):
                    with self.assertRaisesRegex(council.ChairError, "belongs to session"):
                        council._cmd_chair(council.build_parser().parse_args(argv), cfg)

            # Wrong-kind assignment and closed assignment replay refused.
            rev_id = self.ask("review")
            with patch.dict(os.environ, {"COUNCIL_SESSION_WORK": rev_id}):
                with self.assertRaisesRegex(council.ChairError, "cannot authorize approve"):
                    council.authorize(self.run_ledger(), council.build_parser().parse_args(
                        ["swarm", "approve", "--dir", str(run_dir), "--task-id", "change",
                         "--chairman", "claude", "--epoch", "1", "--fingerprint", first["fingerprint"]]),
                        op_kind="approve")
            self.settle(rev_id, {"state": "review"})
            with patch.dict(os.environ, {"COUNCIL_SESSION_WORK": rev_id}):
                with self.assertRaisesRegex(council.ChairError, "is not running"):
                    council.authorize(self.run_ledger(), council.build_parser().parse_args(
                        ["swarm", "review", "--dir", str(run_dir), "--task-id", "change",
                         "--chairman", "claude", "--epoch", "1"]), op_kind="review")

            # Unbound run with COUNCIL_SESSION_WORK refused.
            ordinary = self.repo / ".council" / "runs" / "ordinary"
            ordinary.mkdir(parents=True)
            self.assertEqual(council.dispatch(council.build_parser().parse_args(
                ["chair", "init", "--dir", str(ordinary), "--chairman", "claude", "--votes", "1"]), cfg), 0)
            with patch.dict(os.environ, {"COUNCIL_SESSION_WORK": rev_id}):
                with self.assertRaisesRegex(council.ChairError, "unbound or released"):
                    council.authorize(council.load_ledger(ordinary), council.build_parser().parse_args(
                        ["chair", "checkpoint", "--dir", str(ordinary), "--chairman", "claude", "--epoch", "1"]),
                        op_kind="checkpoint")

            # chair init --session refuses when session paused.
            self.session.add_task("claude", 1, "t2", "second task")
            paused_id = self.session.request_work("claude", 1, "t2", "dispatch", member="any",
                                                  tier="standard", brief=BRIEF)
            with self.session._txn() as st:
                st["assignments"][paused_id].update(status="running")
            self.session.pause(True)
            new_run = self.repo / ".council" / "runs" / self.session.read()["assignments"][paused_id]["run"]
            new_run.mkdir(parents=True)
            with patch.dict(os.environ, {"COUNCIL_SESSION_WORK": paused_id}):
                with self.assertRaisesRegex(council.ChairError, "paused"):
                    council._cmd_chair(council.build_parser().parse_args(
                        ["chair", "init", "--dir", str(new_run), "--chairman", "claude", "--votes", "1",
                         "--session", ".council/sessions/s"]), cfg)
            self.assertFalse((new_run / "chair.json").exists())

            # Ollama session-bound run disables brief ## Test command.
            self.session.pause(False)
            with self.workers("codex") as cfg_o:
                cfg_o["delegates"] = {"ollama": {"enabled": True, "model": "qwen"}}
                with patch.object(council, "run_ollama_task", return_value=council.RunResult(member="ollama", ok=False)) as mock_ol, \
                        patch.object(council, "_roster", return_value=([], [{"name": "ollama", "status": "ready", "usage": {"runs_5h": 0, "cooldown_remaining_s": 0}}], [])):
                    brief_with_test = run_dir / "ol-brief.md"
                    brief_with_test.write_text("# Task\n## Allowed paths\n- src/**\n\n## Test command\necho bad\n", encoding="utf-8")
                    with patch.dict(os.environ, {"COUNCIL_SESSION_WORK": paused_id}), \
                            patch.object(council, "authorize", return_value=self.session.read()), \
                            patch.object(council, "chair_operation", return_value=contextlib.nullcontext({"id": "op1", "epoch": 1, "run_id": "r", "workspace": str(self.repo)})), \
                            patch.object(council, "publishing", return_value=contextlib.nullcontext((self.run_ledger(), True))):
                        council.cmd_task(council.build_parser().parse_args(
                            ["task", "--member", "ollama", "--brief", str(brief_with_test),
                             "--chairman", "claude", "--epoch", "1", "--ignore-quota"]), cfg_o)
                    self.assertFalse(mock_ol.call_args.kwargs["allow_test_cmd"])

    def test_reconcile_op_and_resume_workers_stopped(self):
        with self.workers("claude", "codex", "gemini"):
            first = self.step("dispatch", member="claude", tier="fast", brief=BRIEF)
            run_name = self.session.read()["tasks"]["Add hello!"]["run"]
            run_dir = self.repo / ".council" / "runs" / run_name
            with council.ledger_txn(run_dir) as ledger:
                op = next(o for o in ledger["ops"] if o["kind"] == "task")
                op["status"] = "interrupted"
                council.save_ledger(run_dir, ledger)
            # Mark Swarm task running (without a completed generation-1 archive) to exercise --workers-stopped on resume.
            import shutil
            shutil.rmtree(run_dir / "checkpoints" / "change" / "1")
            task_path = run_dir / "swarm-change.json"
            t = swarm.read_task(council, task_path)
            t["state"] = "running"
            swarm.save(council, task_path, t)

            facts = council_work._facts(council, run_dir, self.session.folder / "work" / "f.diff")
            self.assertEqual([o["id"] for o in facts["pending_reconcile"]], [op["id"]])
            resumed_early = self.step("resume")
            self.assertEqual(resumed_early["exit"], 2)
            self.assertIn("reconcile", resumed_early["message"])
            rec = self.step("reconcile_op", op_id=op["id"], note="checked interrupted worktree")
            self.assertEqual((rec["exit"], rec["pending_reconcile"]), (0, []))
            resumed = self.step("resume")
            self.assertEqual((resumed["exit"], resumed["state"], resumed["round"]), (0, "review", 2))

    def test_ended_session_release_fences_and_enables_hand_commands(self):
        with self.workers("claude", "gemini", "codex"):
            first = self.step("dispatch", member="any", tier="standard", brief=BRIEF)
            run_name = self.session.read()["tasks"]["Add hello!"]["run"]
            run_dir = self.repo / ".council" / "runs" / run_name
            cfg = council.load_config()
            stale_id = self.ask("gate")
            self.settle(stale_id, {"state": "review"})
            self.session.cancel()
            self.session.release(run_name)

            # Delayed step with COUNCIL_SESSION_WORK on the released run is refused.
            with patch.dict(os.environ, {"COUNCIL_SESSION_WORK": stale_id}):
                with self.assertRaisesRegex(council.ChairError, "unbound or released"):
                    council.authorize(self.run_ledger(), council.build_parser().parse_args(
                        ["gate", "--dir", str(run_dir), "--chairman", "claude", "--epoch", "1",
                         "--workspace", first["worktree"]]), op_kind="gate")

            # Hand chair offer + accept now works on the released run.
            with patch.object(council, "probe_members", return_value={"gemini": {
                    "name": "gemini", "eligible": True, "reason": "", "last_success": 0.0, "auth": "ok", "quota": 1}}):
                self.assertEqual(council._cmd_chair(council.build_parser().parse_args(
                    ["chair", "offer", "--dir", str(run_dir), "--chairman", "claude", "--epoch", "1",
                     "--to", "gemini", "--user-confirmed"]), cfg), 0)
                offer_id = council.load_ledger(run_dir)["offer"]["id"]
                self.assertEqual(council._cmd_chair(council.build_parser().parse_args(
                    ["chair", "accept", "--dir", str(run_dir), "--chairman", "gemini", "--epoch", "1",
                     "--offer", offer_id, "--user-confirmed"]), cfg), 0)
            self.assertEqual((self.run_ledger()["chair"], self.run_ledger()["epoch"]), ("gemini", 2))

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
