"""Swarm uses the real task worktree and a stub CLI. No subscription access."""
import contextlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_task_mode as fixtures
from test_task_mode import council
import council_swarm as swarm

ACCEPT = dict(decision="ACCEPT", understanding="implement", plan="edit", verification="test")


def worker(name, five, week, status="healthy"):
    profile = dict(status=status, model=None, bucket_ids=["account"], worst_used_percent=max(five, week),
                   weekly_used_percent=week)
    return dict(name=name, status="ready", profiles={"standard": profile},
                usage=dict(runs_5h=0, cooldown_remaining_s=0),
                quota=dict(buckets=[dict(id="account", windows=[dict(duration_minutes=300, used_percent=five)])]))


class Routing(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        state = patch.object(council, "_state_file", return_value=Path(temp.name) / "state.json")
        state.start()
        self.addCleanup(state.stop)

    def test_auto_model_uses_observed_quota(self):
        row = worker("gemini", 25, 100, "unknown")
        row["profiles"]["standard"].update(observed_model="auto-model", bucket_ids=[])
        row["quota"].update(status="live", observed_at=swarm.time.time())
        bucket = row["quota"]["buckets"][0]
        bucket.update(scope="group", models=["auto-model"])
        bucket["windows"].append(dict(duration_minutes=10080, used_percent=100))
        with patch.object(council, "_roster", return_value=([row], [], [])):
            result, = swarm.capacity(council, {"members": {"gemini": {}}}, "codex", "standard")
        self.assertEqual(result["excluded"], "exhausted")
        self.assertEqual(result["weekly_used_percent"], 100)

    def test_chosen_model_uses_its_own_quota(self):
        row = worker("claude", 10, 10)
        row["quota"].update(status="live", observed_at=swarm.time.time(), buckets=[
            dict(id=name, scope="model", models=[name],
                 windows=[dict(duration_minutes=10080, used_percent=used)])
            for name, used in (("sonnet", 10), ("opus", 100))])
        def check(member):
            with patch.object(council, "_roster", return_value=([row], [], [])):
                return swarm.capacity(council, {"members": {"claude": {}}}, "codex", "standard",
                                      task=dict(settings=dict(member=member, model="opus", effort=None)))[0]
        self.assertEqual(check("claude")["excluded"], "exhausted")
        self.assertEqual(check("claude")["model"], "opus")
        self.assertIsNone(check("gemini")["excluded"])

    def test_capacity(self):
        rows = [worker("codex", 0, 0), worker("claude", 5, 78), worker("gemini", 45, 20)]
        with patch.object(council, "_roster", return_value=(rows, [], [])):
            def pool():
                return swarm.capacity(council, {}, "codex", "standard")
            self.assertEqual(pool()[0]["name"], "gemini")
            self.assertEqual(pool()[0]["five_hour_used_percent"], 45)
            self.assertEqual(pool()[-1]["excluded"], "orchestrator")
            with swarm.worker_lock(council, "gemini"):
                self.assertEqual(pool()[0]["name"], "claude")
            rows[1]["status"] = "auth-expired"
            rows[2] = worker("gemini", 100, 40, "exhausted")
            self.assertTrue(all(w["excluded"] for w in pool()))

    def test_reservation_race_and_tier_preferences(self):
        cloud = worker("gemini", 10, 15)
        cloud["profiles"]["fast"] = cloud["profiles"]["deep"] = cloud["profiles"]["standard"]
        local = dict(name="ollama", usage=cloud["usage"], status="ready")
        with patch.object(council, "_roster", return_value=([cloud], [local], [])):
            fast = swarm.capacity(council, {}, "codex", "fast")
            deep = swarm.capacity(council, {}, "codex", "deep")
            self.assertEqual(fast[0]["name"], "ollama")
            self.assertEqual(deep[0]["name"], "gemini")
            with contextlib.ExitStack() as first, contextlib.ExitStack() as second:
                self.assertEqual(swarm.assign(council, fast, None, first), "ollama")
                with self.assertRaises(ValueError):
                    swarm.assign(council, fast, "ollama", second)
                self.assertEqual(swarm.assign(council, fast, None, second), "gemini")
                self.assertTrue(all(w["excluded"] for w in swarm.capacity(council, {}, "codex", "fast")))
            self.assertFalse(any(w["excluded"] for w in swarm.capacity(council, {}, "codex", "fast")))

    def test_gasgauge(self):
        with patch("http.client.HTTPConnection") as client:
            response = client.return_value.getresponse.return_value
            response.status = 200
            data = dict(ok=True, spend7d=0, spend7dKind="estimate", credits=dict(balance=15), key="private")
            def query():
                response.read.return_value = json.dumps(dict(providers=dict(openrouter=data)))
                return swarm.openrouter()
            self.assertIsNone(query()["spend7d"])
            data.update(spend7d=4.5, spend7dKind="tracker")
            self.assertEqual(query(), dict(spend7d=4.5, source="tracker", balance=15, lifetimeSpend=None))
            response.status = 503
            self.assertIsNone(query())


class Workflow(unittest.TestCase):
    setUp = fixtures.TaskModeTest.setUp
    tearDown = fixtures.TaskModeTest.tearDown
    stub = fixtures.TaskModeTest.stub

    def test_review_and_revise(self):
        self.cycle(False)

    def test_ledger_ownership(self):
        self.cycle(True)

    def cycle(self, ledger):
        config = council.load_config()
        config["members"]["codex"].update(enabled=True, executable=self.stub("good"), extra_args=[])
        if ledger:
            init = council.build_parser().parse_args(["chair", "init", "--dir", str(self.run_dir),
                                                       "--chairman", "claude"])
            self.assertEqual(council.dispatch(init, config), 0)
        adapter = council.ADAPTERS["codex"]
        def build(obj, pf, ws, of, **kwargs):
            return [obj.executable()], pf.read_text(encoding="utf-8")

        def call(action, *extra, chair="claude"):
            args = council.build_parser().parse_args(["swarm", action, "--dir", str(self.run_dir),
                "--task-id", "hello", "--chairman", chair, *(["--epoch", "1"] if ledger else []), *extra])
            return council.dispatch(args, config)

        with patch.object(council, "_roster", return_value=([worker("codex", 10, 15)], [], [])), \
                patch.object(adapter, "check_auth", return_value="stub"), patch.object(adapter, "build", build), \
                patch.object(swarm, "offer", return_value=ACCEPT), \
                patch.object(council, "_quota_preflight") as preflight:
            self.assertEqual(call("dispatch", "--brief", str(self.run_dir / "task.md")), 0)
            self.assertEqual(preflight.call_args.args[4:], ((), (), 0))
            task, = swarm.board(council, self.run_dir)
            self.assertEqual(task["state"], "review")
            fp = ("--fingerprint", task["fingerprint"])
            self.assertEqual(call("approve", *fp, chair="gemini"), 2)
            if ledger:
                self.assertEqual(call("approve", *fp, "--epoch", "2"), 2)
            else:
                with patch.object(council, "cmd_task", return_value=2):
                    self.assertEqual(call("return", *fp, "--feedback", "Check again"), 2)
                self.assertEqual(next(swarm.board(council, self.run_dir))["state"], "review")
            self.assertEqual(call("approve", "--fingerprint", "old"), 2)
            self.assertEqual(call("return", *fp, "--feedback", "Verify greeting"), 0)
            self.assertIn("Verify greeting", (self.run_dir / "swarm-hello.task-prompt.md").read_text())
            task, = swarm.board(council, self.run_dir)
            self.assertEqual(task["round"], 2)
            wt = Path(task["worktree"])
            (wt / "extra").touch()
            self.assertEqual(call("approve", *fp), 2)
            (wt / "extra").unlink()
            self.assertEqual(call("approve", *fp), 0)
            self.assertEqual(next(swarm.board(council, self.run_dir))["state"], "approved")
            (wt / "src/hello.py").write_text("changed")
            self.assertEqual(next(swarm.board(council, self.run_dir))["state"], "changed")
            self.assertFalse((self.repo / "src/hello.py").exists())
