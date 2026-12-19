"""Offline assignment, budget and continuity tests."""
import contextlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_task_mode as fixtures
from test_swarm import ACCEPT, council, swarm, worker
import council_budget as money


class Admission(unittest.TestCase):
    def setUp(self):
        ctx = contextlib.ExitStack()
        self.addCleanup(ctx.close)
        self.folder = Path(ctx.enter_context(tempfile.TemporaryDirectory()))
        ctx.enter_context(patch.object(council, "_state_file", return_value=self.folder / "state.json"))
        self.balance = ctx.enter_context(patch.object(money, "balance", return_value=20_000_000))
        self.bank = money.Budget(council, self.folder, "one")
        self.body = {"max_output_tokens": 4096}

    def test_cross_task_reservations_and_incomplete_charge(self):
        with patch.object(money, "estimate", return_value=300000), patch.dict(money.LIMITS, task=500_000):
            first = self.bank.reserve("key", self.body)
            with self.assertRaisesRegex(money.BudgetError, "task"):
                money.Budget(council, self.folder, "one").reserve("key", self.body)
            other = money.Budget(council, self.folder, "two")
            second = other.reserve("key", self.body)
            self.assertEqual(other.report()["run"]["reserved"], .60)
            self.bank.settle(first, .01)
            with self.assertRaisesRegex(money.BudgetError, "Unconfirmed"):
                other.settle(second, None)
            self.assertEqual(other.report()["run"]["uncertain"], .30)
            self.assertEqual(other.report()["run"]["remaining"], 9.69)
            self.balance.return_value = 5_200_000
            with self.assertRaisesRegex(money.BudgetError, "retain"):
                self.bank.reserve("key", self.body)

    def test_limits_and_windows(self):
        self.assertEqual({k:v["limit"] for k,v in self.bank.report().items()},
                         dict(task=3, run=10, day=15, week=50, month=50))
        for field in money.LIMITS:
            with self.subTest(field=field), patch.dict(money.LIMITS, {field: 10}):
                with self.assertRaisesRegex(money.BudgetError, field):
                    self.bank.reserve("key", self.body)
        with patch.object(money, "estimate", return_value=400_000), patch.dict(money.LIMITS, task=500_000):
            token = self.bank.reserve("key", self.body)
            self.assertTrue(self.bank.report()["task"]["warning"])
            self.bank.settle(token, .39)
        with patch.object(time, "time", return_value=time.time()+40*86400):
            report = self.bank.report()
            self.assertEqual(report["task"]["spent"], .39)
            for field in ("day", "week", "month"):
                self.assertEqual(report[field]["spent"], 0)

    def test_floor_counts_charges_the_balance_may_not_show_yet(self):
        with self.assertRaisesRegex(money.BudgetError, "run and a task"):
            money.Budget(council, self.folder, None).reserve("key", self.body)
        for task in (("one",), chr(0xD83D) + chr(0xDE00), " "):
            with self.subTest(task=repr(task)), self.assertRaisesRegex(money.BudgetError, "run and a task"):
                money.Budget(council, self.folder, task).reserve("key", self.body)
        self.balance.return_value = 5_200_000
        with patch.object(money, "estimate", return_value=120_000):
            self.bank.settle(self.bank.reserve("key", self.body), .12)
            with self.assertRaisesRegex(money.BudgetError, "retain"):
                self.bank.reserve("key", self.body)
            now = time.time()
            with patch.object(time, "time", return_value=now + 601):  # by now the balance shows it
                unconfirmed = self.bank.reserve("key", self.body)
                with self.assertRaisesRegex(money.BudgetError, "Unconfirmed"):
                    self.bank.settle(unconfirmed, None)
            with patch.object(time, "time", return_value=now + 2 * 86400), \
                    self.assertRaisesRegex(money.BudgetError, "retain"):
                self.bank.reserve("key", self.body)

    def test_routing_and_reset(self):
        cfg = {"delegates": {"openrouter": {"auto_assign": True}}}
        paid = dict(name="openrouter", status="ready", usage=dict(runs_5h=0, cooldown_remaining_s=0))
        cloud = worker("claude", 85, 20, "near")
        cloud["profiles"]["deep"] = cloud["profiles"]["standard"]
        with patch.object(council, "_roster", return_value=([cloud], [paid], [])):
            def rank(tier="standard"):
                return swarm.capacity(council, cfg, "codex", tier)
            self.assertEqual(rank()[0]["name"], "openrouter")
            cloud["quota"]["buckets"][0]["windows"][0]["resets_at"] = time.time()+600
            self.assertEqual(rank()[0]["name"], "claude")
            cloud["profiles"]["standard"].update(weekly_used_percent=93, worst_used_percent=93)
            self.assertTrue(rank()[1]["excluded"])
            self.assertEqual(rank("deep")[0]["name"], "claude")
            cloud["profiles"]["standard"].update(worst_used_percent=95)
            self.assertTrue(rank("deep")[1]["excluded"])


class Cycle(unittest.TestCase):
    setUp = fixtures.TaskModeTest.setUp
    tearDown = fixtures.TaskModeTest.tearDown

    def configure(self, replies, run):
        scope = contextlib.ExitStack()
        self.addCleanup(scope.close)
        self.config = council.load_config()
        rows = [worker("claude", 1, 2), worker("gemini", 10, 15), worker("codex", 3, 4)]
        for row in rows:
            row["profiles"]["fast"] = row["profiles"]["standard"]
        scope.enter_context(patch.object(council, "_roster", return_value=(rows, [], [])))
        scope.enter_context(patch.object(council, "_quota_preflight"))
        scope.enter_context(patch.object(council, "run_member", side_effect=run))
        self.offer = scope.enter_context(patch.object(swarm, "offer", side_effect=replies))

    def call(self, action, *args):
        extra = ["--epoch", "1"] if (self.run_dir / "chair.json").exists() else []
        options = council.build_parser().parse_args(["swarm", action, "--dir", str(self.run_dir),
            "--task-id", "demo", "--chairman", "codex", *extra, *map(str, args)])
        return council.dispatch(options, self.config)

    def task(self):
        return next(swarm.board(council, self.run_dir))

    def test_read_only_handshake_and_mid_task_question(self):
        calls = []
        def run(name, prompt, wt, *args, **kwargs):
            calls.append(kwargs["write"])
            if not kwargs["write"]:
                self.assertFalse(wt.is_relative_to(self.repo))
                return council.RunResult(name, True, text=json.dumps(ACCEPT))
            if len(calls) == 2:
                (wt/"x.txt").write_text("started")
                return council.RunResult(name, True, text='{"decision":"QUESTION","question":"Which format?"}')
            self.assertEqual((wt/"x.txt").read_text(), "started")
            self.assertIn("plain text", prompt.read_text())
            return council.RunResult(name, True, text="finished")
        real_offer = swarm.offer
        self.configure([], run)
        self.offer.side_effect = real_offer
        self.assertEqual(self.call("dispatch", "--brief", self.run_dir/"task.md"), 0)
        self.assertEqual(self.task()["state"], "question")
        self.assertEqual(self.call("answer", "--answer", "plain text"), 0)
        self.assertEqual(calls, [False, True, False, True])
        self.assertEqual(self.task()["state"], "review")

    def test_abandoned_controller_preserves_untracked_file(self):
        def run(name, prompt, wt, *args, **kwargs):
            if name == "claude":
                (wt/"x.txt").write_text("interrupted")
                raise KeyboardInterrupt
            self.assertEqual(name, "gemini")
            self.assertEqual((wt/"x.txt").read_text(), "interrupted")
            return council.RunResult(name, True, text="verified")
        self.configure([ACCEPT, ACCEPT], run)
        with self.assertRaises(KeyboardInterrupt):
            self.call("dispatch", "--brief", self.run_dir/"task.md")
        self.assertEqual(self.task()["state"], "interrupted")
        self.assertEqual(self.call("resume"), 2)
        self.assertEqual(self.call("resume", "--workers-stopped"), 0)
        self.assertEqual(self.task()["state"], "review")

    def test_question_decline_then_accept(self):
        def run(name, prompt, wt, *args, **kwargs):
            self.assertEqual(name, "gemini")
            self.assertIn("Use UTF8", prompt.read_text())
            (wt/"x.txt").write_text("ok")
            return council.RunResult(member=name, ok=True, text="ok")
        self.configure([dict(decision="QUESTION", question="Which encoding?", proposed_scope="x.txt"),
                        dict(decision="DECLINE", reason="capacity"), ACCEPT], run)
        self.assertEqual(self.call("dispatch","--brief",self.run_dir/"task.md"),0)
        task = self.task()
        self.assertEqual(task["state"],"question")
        self.assertFalse(Path(task["workspace"]).exists())
        narrow = self.run_dir/"new.md"
        narrow.write_text("Text\n## Allowed paths\n- x.txt\n")
        self.assertEqual(self.call("answer","--answer","Use UTF8","--brief",narrow),0)
        task = self.task()
        self.assertEqual(task["allowed_paths"],["x.txt"])
        self.assertEqual(task["generation"],3)
        self.assertEqual(task["authors"],["gemini"])
        self.assertEqual(task["state"],"review")

    def test_swarm_init_preserves_one_vote_and_never_publishes_false_failure(self):
        def run(name, prompt, wt, *args, **kwargs):
            if kwargs.get("write"):
                (wt/"x.txt").write_text("done")
                return council.RunResult(member=name, ok=True, text="ok")
            return council.RunResult(member=name, ok=True, text=json.dumps({"verdict":"pass"}))
        self.configure([ACCEPT], run)
        common = ["--dir", str(self.run_dir), "--chairman", "codex"]
        init = council.build_parser().parse_args(["swarm", "init", *common])
        self.assertEqual(council.dispatch(init, self.config), 0)
        ledger = council.load_ledger(self.run_dir)
        self.assertEqual(ledger["policy"]["votes"], 1)
        states = []
        save = swarm.save
        def observe(core, path, data):
            save(core, path, data)
            if path.name == "swarm-demo.json":
                states.append(data["state"])
        with patch.object(swarm, "save", side_effect=observe):
            self.assertEqual(self.call("dispatch", "--brief", self.run_dir/"task.md"), 0)
        self.assertNotIn("failed", states)
        self.assertEqual(states[-1], "review")
        self.assertEqual(swarm.reserved_reviewers(council, self.config,
                         council.load_ledger(self.run_dir)), ["gemini"])
        gate = council.build_parser().parse_args(["gate", *common, "--epoch", "1",
            "--workspace", self.task()["workspace"], "--author", "claude"])
        self.assertEqual(council.dispatch(gate, self.config), 1)
        self.assertEqual(self.call("review"), 0)
        self.assertEqual(council.dispatch(gate, self.config), 0)

    def test_checkpoint_error_publishes_failure(self):
        def run(name, prompt, wt, *args, **kwargs):
            (wt/"x.txt").write_text("done")
            return council.RunResult(member=name, ok=True, text="ok")
        self.configure([ACCEPT], run)
        with patch.object(swarm, "checkpoint", side_effect=ValueError("bad checkpoint")):
            self.assertEqual(self.call("dispatch", "--brief", self.run_dir/"task.md"), 2)
        self.assertEqual(self.task()["state"], "failed")

    def test_ledgered_failure_reassigns_same_workspace(self):
        work = []
        def run(name, prompt, wt, *args, **kwargs):
            work.append(wt)
            if name == "claude":
                (wt/"x.txt").write_text("first")
                return council.RunResult(member=name, ok=False, timed_out=True, text="partial")
            self.assertEqual((wt/"x.txt").read_text(),"first")
            self.assertIn("partial",prompt.read_text())
            (wt/"x.txt").write_text("done")
            return council.RunResult(member=name, ok=True, text="ok")
        self.configure([ACCEPT,ACCEPT],run)
        init = council.build_parser().parse_args(["chair","init","--dir",str(self.run_dir),"--chairman","codex"])
        self.assertEqual(council.dispatch(init,self.config),0)
        self.assertEqual(council.load_ledger(self.run_dir)["policy"]["votes"], 2)
        self.assertEqual(self.call("dispatch","--brief",self.run_dir/"task.md"),0)
        task = self.task()
        self.assertEqual(work, [Path(task["workspace"])]*2)
        self.assertEqual(task["authors"],["claude","gemini"])
        self.assertEqual(council._infer_task_authors(self.run_dir,work[0]),{"gemini","claude"})
        self.assertTrue((self.run_dir/"checkpoints/demo/1/work.patch").is_file())
        self.assertEqual(task["state"],"review")

    def test_chosen_model_and_effort_persist_across_rounds(self):
        used = []
        def run(name, prompt, wt, *args, **kwargs):
            used.append((name, kwargs["write"], kwargs["model"], kwargs["effort"]))
            if not kwargs["write"]:
                return council.RunResult(member=name, ok=True, text=json.dumps(ACCEPT))
            (wt/"x.txt").write_text(f"round {len(used)}")
            return council.RunResult(member=name, ok=True, text="ok")
        real_offer = swarm.offer
        self.configure([], run)
        self.offer.side_effect = real_offer
        self.assertEqual(self.call("dispatch", "--member", "claude", "--model", "opus", "--effort", "max",
                                   "--brief", self.run_dir/"task.md"), 0)
        self.assertEqual(self.task()["settings"], dict(member="claude", model="opus", effort="max"))
        self.assertEqual(self.call("return", "--fingerprint", self.task()["fingerprint"],
                                   "--feedback", "Fix it"), 0)
        self.assertEqual(used, [("claude", write, "opus", "max") for write in (False, True)] * 2)

    def test_fallback_worker_uses_its_own_tier(self):
        used = []
        def run(name, prompt, wt, *args, **kwargs):
            used.append((name, kwargs["model"], kwargs["effort"]))
            (wt/"x.txt").write_text("done")
            return council.RunResult(member=name, ok=True, text="ok")
        self.configure([dict(decision="DECLINE", reason="capacity"), ACCEPT], run)
        self.assertEqual(self.call("dispatch", "--member", "claude", "--model", "opus", "--effort", "max",
                                   "--brief", self.run_dir/"task.md"), 0)
        self.assertEqual(used, [("gemini", *council.resolve_tier(self.config["members"]["gemini"], "standard"))])

    def test_effort_alone_keeps_the_tier_model(self):
        used = []
        def run(name, prompt, wt, *args, **kwargs):
            used.append((kwargs["model"], kwargs["effort"]))
            (wt/"x.txt").write_text("done")
            return council.RunResult(member=name, ok=True, text="ok")
        self.configure([ACCEPT], run)
        self.assertEqual(self.call("dispatch", "--member", "claude", "--effort", "high",
                                   "--brief", self.run_dir/"task.md"), 0)
        tier_model, _ = council.resolve_tier(self.config["members"]["claude"], "standard")
        self.assertEqual(used, [(tier_model, "high")])

    def test_invalid_settings_start_nothing(self):
        self.configure([], None)
        for flags in (["--model", "opus"], ["--effort", "high"], ["--member", "claude", "--model", " "],
                      ["--member", "claude", "--effort", ""], ["--member", "ollama", "--effort", "high"]):
            with self.subTest(flags=flags):
                self.assertEqual(self.call("dispatch", *flags, "--brief", self.run_dir/"task.md"), 2)
                self.assertFalse((self.run_dir/"swarm-demo.json").exists())
        self.offer.assert_not_called()

    def test_review_settings_and_automatic_chair_review(self):
        def run(name, prompt, wt, *args, **kwargs):
            if kwargs.get("write"):
                (wt / "x.txt").write_text("done")
            return council.RunResult(name, True, text='{"verdict":"pass"}', model_used=kwargs["model"])

        self.configure([ACCEPT], run)
        with patch.object(council, "cmd_run", wraps=council.cmd_run) as dispatch, \
                patch.object(swarm, "capacity", wraps=swarm.capacity) as capacity:
            self.assertEqual(self.call("dispatch", "--member", "codex", "--tier", "fast", "--effort", "low",
                                       "--brief", self.run_dir / "task.md"), 0)
            auto = dispatch.call_args.args[0]
            self.assertEqual((auto.member, auto.tier, auto.model, auto.effort), ("claude", "standard", None, None))
            self.assertEqual(self.task()["independent_review"]["model"],
                             council.resolve_tier(self.config["members"]["claude"], "standard")[0])
            for flag in ("--model", "--effort"):
                self.assertEqual(self.call("review", flag, "custom"), 2)
            self.assertEqual(dispatch.call_count, 1)
            self.assertEqual(self.call("review", "--member", "gemini", "--tier", "deep",
                                       "--model", "gemini-custom", "--effort", "max"), 0)
            self.assertEqual(capacity.call_args.args[3], "deep")
            manual = dispatch.call_args.args[0]
            self.assertEqual((manual.member, manual.tier, manual.model, manual.effort),
                             ("gemini", "deep", "gemini-custom", "max"))
            self.assertEqual(self.task()["independent_review"]["model"], "gemini-custom")

    def test_chair_requires_independent_pass(self):
        verdict = ["revise","pass"]
        def run(name, prompt, wt, *args, **kwargs):
            if name == "codex":
                (wt/"x.txt").write_text("done")
                return council.RunResult(member=name, ok=True, text="ok")
            self.assertEqual(name,"claude")
            return council.RunResult(member=name, ok=True, text=json.dumps({"verdict":verdict.pop(0)}))
        self.configure([ACCEPT],run)
        self.assertEqual(self.call("dispatch","--member","codex","--brief",self.run_dir/"task.md"),2)
        self.assertEqual(self.call("dispatch","--member","codex","--tier","fast","--brief",self.run_dir/"task.md"),1)
        fp = self.task()["fingerprint"]
        self.assertEqual(self.call("approve","--fingerprint",fp),2)
        self.assertEqual(self.call("review","--member","codex"),2)
        self.assertEqual(self.call("review","--member","claude"),0)
        self.assertEqual(self.call("approve","--fingerprint",fp),0)
