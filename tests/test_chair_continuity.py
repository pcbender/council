"""Chair recovery, legacy ledgers and retirement of the Pi host."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council  # noqa: E402

PASS = '```json\n{"verdict": "pass", "findings": []}\n```'
REAL_LOAD_CONFIG = council.load_config
# Variables that would let a nested CLI detect its host; a "neutral terminal" has none of them.
CHAIR_ENV = ("COUNCIL_CHAIRMAN", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AI_AGENT", "PI_CODING_AGENT")
CHAIR_ENV_PREFIXES = ("CODEX_", "ANTIGRAVITY_")


def sh(cwd, *args):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


def neutral_env() -> dict:
    return {k: v for k, v in os.environ.items()
            if k not in CHAIR_ENV and not k.startswith(CHAIR_ENV_PREFIXES)}


def ledger_record(**changes) -> dict:
    record = {"version": 1, "run_id": "r" * 32, "checkout": "/repo", "chair": "claude", "chairs": ["claude"],
              "epoch": 1, "offer": None, "authors": [], "worktrees": [],
              "policy": {"votes": 1, "reviewers": []}, "ops": [], "progress": {}, "candidates": []}
    record.update(changes)
    return record


class ChairHostUnitTest(unittest.TestCase):
    def test_retired_host_is_not_selectable(self):
        self.assertIsNone(council.detect_chairman({"AI_AGENT": "pi"}))
        with self.assertRaises(ValueError):
            council.resolve_chairman("pi")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            council.build_parser().parse_args(["chair", "launch", "pi"])

    def test_ledger_valid_with_a_pi_chair_and_old_ledgers(self):
        self.assertTrue(council.ledger_valid(ledger_record()))  # written before chair hosts existed
        self.assertTrue(council.ledger_valid(ledger_record(chair="pi", chairs=["gemini", "pi"], epoch=2)))
        self.assertTrue(council.ledger_valid(ledger_record(chair="pi", chairs=["pi"])))
        self.assertFalse(council.ledger_valid(ledger_record(chair="ollama", chairs=["ollama"])))
        self.assertFalse(council.ledger_valid(ledger_record(chair="pi", chairs=["pi", "gemini"])))

    def test_no_successor_from_old_configuration(self):
        with tempfile.TemporaryDirectory() as home:
            config = Path(home) / ".council/council.config.json"
            config.parent.mkdir()
            config.write_text(json.dumps({"chair_hosts": {"pi": {"enabled": True}}}))
            self.assertEqual(council.load_config(Path(home))["chair_hosts"], {})
        self.assertEqual(council.rank_candidates(ledger_record(), {"pi": {"eligible": True}}), [])

    def test_a_pi_entry_in_members_never_becomes_a_reviewer(self):
        # Defence in depth for configs built without load_config (tests, older callers).
        config = json.loads(json.dumps(council.DEFAULT_CONFIG))
        config["members"]["pi"] = {"enabled": True}
        self.assertNotIn("pi", council._enabled_reviewers(config, set()))
        self.assertEqual(sorted(council._enabled_reviewers(config, {"gemini"})), ["claude", "codex"])

    def test_ledger_valid_refuses_pi_as_reviewer_or_chair_reviewer(self):
        self.assertFalse(council.ledger_valid(ledger_record(policy={"votes": 1, "reviewers": ["pi"]})))
        self.assertFalse(council.ledger_valid(ledger_record(
            chair="pi", chairs=["pi"], policy={"votes": 1, "reviewers": [], "chair_review": True})))
        # A cloud chair's chair-review opt-in survives a later transfer to pi.
        self.assertTrue(council.ledger_valid(ledger_record(
            chair="pi", chairs=["gemini", "pi"], epoch=2,
            policy={"votes": 1, "reviewers": [], "chair_review": True})))


class ChairContinuityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name).resolve()
        (root / "elsewhere").mkdir()
        env = neutral_env()
        env.update({k: str(root / "elsewhere") for k in ("TEMP", "TMP", "TMPDIR")})
        env["COUNCIL_STATE_PATH"] = str(root / "state.json")
        env_patch = patch.dict(os.environ, env, clear=True)  # a neutral terminal: no chair variables
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.repo = root / "repo"
        self.repo.mkdir()
        sh(self.repo, "git", "init", "-q", "-b", "main")
        sh(self.repo, "git", "config", "user.email", "t@t")
        sh(self.repo, "git", "config", "user.name", "t")
        (self.repo / ".gitignore").write_text(".council/\n")
        (self.repo / "a.txt").write_text("a\n")
        sh(self.repo, "git", "add", ".")
        sh(self.repo, "git", "commit", "-qm", "init")
        sh(self.repo, "git", "checkout", "-q", "-b", "claude/work")
        self.run_dir = self.repo / ".council" / "runs" / "c1"
        self.run_dir.mkdir(parents=True)
        (self.run_dir / "brief.md").write_text("question\n")
        (self.run_dir / "task.md").write_text("# Task\n\n## Allowed paths\n- src/**\n")
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)

        self.config = json.loads(json.dumps(council.DEFAULT_CONFIG))
        self.config["delegates"] = {}
        patches = [patch.object(council, "load_config", side_effect=lambda *a, **k: self.config),
                   patch.object(council, "probe_quota", return_value=council._quota_unavailable(
                       "unsupported", "stub quota probe"))]
        for adapter in council.ADAPTERS.values():
            patches += [patch.object(adapter, "executable", return_value="stub"),
                        patch.object(adapter, "check_auth", return_value="stub auth")]
        patches.append(patch.object(council, "run_member", side_effect=self.fake_member))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def fake_member(self, name, prompt_file, workspace, out_dir, cfg, timeout, write=False, **kwargs):
        self.assertNotEqual(name, "pi", "pi must never be dispatched")
        return council.RunResult(member=name, ok=True, text=PASS, exit_code=0)

    # -- helpers -----------------------------------------------------------
    def cli(self, *argv):
        out = io.StringIO()
        with patch.object(sys, "argv", ["council.py", *map(str, argv)]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = council.main()
        return code, out.getvalue()

    def ok(self, *argv):
        code, out = self.cli(*argv)
        self.assertEqual(code, 0, out)
        return out

    def refused(self, text, *argv):
        code, out = self.cli(*argv)
        self.assertEqual(code, 2, out)
        self.assertIn(text, out)
        return out

    def chair(self, action, *extra):
        return ("chair", action, "--dir", self.run_dir, *extra)

    def own(self, chair, epoch):
        return ("--chairman", chair, "--epoch", epoch)

    def ledger(self):
        return json.loads((self.run_dir / "chair.json").read_text(encoding="utf-8"))

    def status(self):
        return json.loads(self.ok(*self.chair("status", "--json")))

    def dead_gemini_chair(self):
        """A ledgered run whose chair, gemini, ran out of quota at epoch 1."""
        self.ok(*self.chair("init", "--chairman", "gemini"))
        self.ok("chair", "report", "--member", "gemini", "--reason", "quota")
        self.assertEqual((self.ledger()["chair"], self.ledger()["epoch"]), ("gemini", 1))

    def test_old_pi_run_can_transfer_out_but_never_back(self):
        self.ok(*self.chair("init", "--chairman", "gemini"))
        ledger = self.ledger()
        ledger.update(chair="pi", chairs=["pi"])
        (self.run_dir / "chair.json").write_text(json.dumps(ledger), encoding="utf-8")
        self.assertEqual(self.status()["chair"], "pi")
        self.ok(*self.chair("takeover", *self.own("pi", 1), "--to", "claude", "--user-confirmed"))
        self.assertEqual(self.ledger()["chairs"], ["pi", "claude"])
        self.refused("retired chair", *self.chair("takeover", *self.own("claude", 2),
                                                   "--to", "pi", "--user-confirmed"))

    def hand_to_claude(self):
        self.ok(*self.chair("offer", *self.own("gemini", 1), "--to", "claude", "--user-confirmed"))
        return self.chair("accept", *self.own("claude", 1), "--offer", self.ledger()["offer"]["id"], "--user-confirmed")

    def test_takeover_while_two_workers_run(self):
        self.dead_gemini_chair()
        old, new = self.own("gemini", 1), self.own("claude", 2)
        task, brief = self.run_dir / "task.md", self.run_dir / "brief.md"
        third = self.run_dir / "new-task.md"
        third.write_text(task.read_text() + "\nA distinct task.\n")
        original_record = self.run_dir / "codex.task.json"
        original_record.write_text('{"status":"DONE"}')
        progress = None

        def run_task(member, owner=old, source=task, *extra):
            return ("task", "--member", member, "--brief", source, *owner, *extra)

        def check_superseded(member):
            op = next(o for o in self.ledger()["ops"] if o["member"] == member and o["epoch"] == 1)
            self.assertEqual(op["status"], "superseded")
            report, record = map(Path, op["artifacts"])
            self.assertTrue(report.is_file())
            record = json.loads(record.read_text(encoding="utf-8"))
            self.assertEqual((record["status"], record["epoch"], record["violations"]), ("SUPERSEDED", 1, []))
            self.assertIsNone(record["staged_fingerprint"])
            self.assertEqual(council.git(Path(op["workspace"]), "diff", "--cached"), "")
            self.assertEqual({Path(p).name for p in op["private_artifacts"]},
                             {f"op-{op['id']}.raw.md", f"op-{op['id']}.task-prompt.md"})
            self.assertEqual(self.ledger()["progress"], progress)
            return op["id"]

        def during(name, prompt_file, workspace, out_dir, cfg, timeout, write=False, **kwargs):
            nonlocal progress
            if write:
                (workspace / "src").mkdir()
                (workspace / "src" / "change.py").write_text("value = 1\n")
            if write and workspace.name == "c1-codex":
                code, out = self.cli(*run_task("claude"))
                self.assertEqual(code, 1, out)
                self.assertIn("SUPERSEDED", out)
                check_superseded("claude")
            elif write and workspace.name == "c1-claude":
                live = set(self.status()["running"])
                self.assertEqual(len(live), 2)
                accept = self.hand_to_claude()
                changed = self.repo / "changed-during-offer.txt"
                changed.write_text("main checkout change")
                self.refused("--accept-drift", *accept)
                changed.unlink()
                self.ok(*accept)
                status = self.status()
                self.assertEqual({o["id"] for o in status["adopted"]}, live)
                self.assertTrue(all(o["live"] and o["id"] in o["reconcile"] for o in status["adopted"]))
                for cmd in (("review", "--member", "gemini", "--brief", brief, *new),
                            ("gate", "--dir", self.run_dir, *new),
                            ("cleanup", "--dir", self.run_dir, *new)):
                    self.assertTrue(all(i in self.refused("Adopted operations", *cmd) for i in live))
                self.refused("Adopted operations", *run_task("claude", new, task, "--continue"))
                self.refused("Adopted operations", "ask", "--member", "codex", "--brief", brief,
                             "--workspace", workspace, *new)
                op_id = next(iter(live))
                self.refused("still running", *self.chair("reconcile", *new, "--op", op_id,
                                                          "--note", "early", "--workers-stopped"))
                self.ok("ask", "--member", "codex", "--brief", brief, *new)
                self.ok("consult", "--member", "codex", "--brief", brief, *new)
                self.ok(*run_task("codex", new, third, "--task-id", "next"))
                self.ok(*self.chair("checkpoint", *new, "--next", "inspect old worktrees"))
                progress = self.ledger()["progress"]
            raw = out_dir / f"{kwargs['unit']}.raw.md"
            raw.write_text(workspace.name if write else "successor answer")
            return self.fake_member(name, prompt_file, workspace, out_dir, cfg, timeout)

        with patch.object(council, "run_member", side_effect=during):
            code, out = self.cli(*run_task("codex"))
        self.assertEqual(code, 1, out)
        self.assertIn("SUPERSEDED", out)
        self.assertEqual(self.ledger()["chairs"], ["gemini", "claude"])
        self.assertEqual(original_record.read_text(), '{"status":"DONE"}')
        self.assertEqual((self.run_dir / "codex.raw.md").read_text(), "successor answer")
        for name in ("claude.task.json", "codex.task-prompt.md", "gate.json"):
            self.assertFalse((self.run_dir / name).exists())
        self.assertFalse(list(self.run_dir.glob("*.verdict.json")))
        self.assertFalse((self.repo / ".council" / "approved.json").exists())
        ids = [check_superseded(member) for member in ("codex", "claude")]
        self.assertEqual({o["id"] for o in self.status()["needs_reconcile"]}, set(ids))
        for op_id in ids:
            self.refused(op_id, "review", "--member", "gemini", "--brief", brief, *new)
            self.ok(*self.chair("reconcile", *new, "--op", op_id, "--note", "inspected", "--workers-stopped"))
        self.assertEqual(self.status()["adopted"], [])
        self.assertEqual(self.status()["needs_reconcile"], [])
        progress_artifacts = set(self.ledger()["progress"]["artifacts"])
        for op in self.ledger()["ops"]:
            if op["id"] in ids:
                self.assertTrue(progress_artifacts.isdisjoint(Path(p).name for p in op["artifacts"]))

    def test_pi_is_refused_wherever_work_is_dispatched_or_counted(self):
        brief, task = self.run_dir / "brief.md", self.run_dir / "task.md"
        for kind in ("ask", "consult", "review"):
            with self.subTest(kind=kind):
                self.refused("retired chair", kind, "--member", "pi", "--brief", brief)
        self.refused("retired chair", "task", "--member", "pi", "--brief", task)
        self.assertFalse((self.repo / ".council" / "worktrees").exists())
        self.refused("retired chair", "gate", "--dir", self.run_dir, "--require", "pi")
        self.refused("retired chair", "gate", "--dir", self.run_dir, "--require", "PI")
        self.refused("retired chair", "gate", "--dir", self.run_dir, "--author", "codex,pi")
        self.refused("retired chair", "gate", "--dir", self.run_dir, "--author", "PI")
        self.refused("retired chair", *self.chair("init", "--chairman", "claude", "--reviewers", "pi"))
        self.refused("retired chair", *self.chair("init", "--chairman", "claude", "--reviewers", "PI"))
        self.refused("retired chair", *self.chair("init", "--chairman", "claude", "--author", "pi"))
        self.refused("retired chair", *self.chair("init", "--chairman", "claude", "--author", "PI"))
        self.refused("Unknown chairman", *self.chair("init", "--chairman", "pi", "--chair-review"))
        self.assertFalse((self.run_dir / "chair.json").exists())
