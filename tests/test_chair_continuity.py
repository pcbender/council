"""Chair continuity: `pi` as a chair-only host and the recovery drill for a quota-dead chair.

Stub members and a stub pi executable only: no real CLI, provider or network is used, and the pi
stub is located but never run.
"""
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
    def test_detect_chairman_explicit_and_implicit_pi(self):
        self.assertEqual(council.detect_chairman({"COUNCIL_CHAIRMAN": "pi"}), "pi")
        self.assertEqual(council.detect_chairman({"COUNCIL_CHAIRMAN": " PI "}), "pi")
        self.assertEqual(council.detect_chairman({"AI_AGENT": "pi"}), "pi")
        self.assertEqual(council.detect_chairman({"AI_AGENT": "pi", "PI_CODING_AGENT": "true"}), "pi")
        self.assertIsNone(council.detect_chairman({"PI_CODING_AGENT": "true"}))
        self.assertIsNone(council.detect_chairman({"AI_AGENT": "other"}))

    def test_nested_cli_in_a_pi_shell_is_not_mistaken_for_pi(self):
        leaked = {"AI_AGENT": "pi", "PI_CODING_AGENT": "true"}
        self.assertEqual(council.detect_chairman({**leaked, "CLAUDECODE": "1"}), "claude")
        self.assertEqual(council.detect_chairman({**leaked, "CLAUDE_CODE_ENTRYPOINT": "cli"}), "claude")
        self.assertEqual(council.detect_chairman({**leaked, "CODEX_THREAD_ID": "t1"}), "codex")
        self.assertEqual(council.detect_chairman({**leaked, "ANTIGRAVITY_CLI": "1"}), "gemini")
        # An explicit choice still wins over every inference.
        self.assertEqual(council.detect_chairman({**leaked, "COUNCIL_CHAIRMAN": "codex"}), "codex")

    def test_resolve_chairman_accepts_pi(self):
        self.assertEqual(council.resolve_chairman("pi"), "pi")
        self.assertEqual(council.resolve_chairman("Pi"), "pi")
        self.assertEqual(council.resolve_chairman("auto", {"AI_AGENT": "pi"}), "pi")
        with self.assertRaises(ValueError) as caught:
            council.resolve_chairman("ollama")
        self.assertIn("pi", str(caught.exception))

    def test_ledger_valid_with_a_pi_chair_and_old_ledgers(self):
        self.assertTrue(council.ledger_valid(ledger_record()))  # written before chair hosts existed
        self.assertTrue(council.ledger_valid(ledger_record(chair="pi", chairs=["gemini", "pi"], epoch=2)))
        self.assertTrue(council.ledger_valid(ledger_record(chair="pi", chairs=["pi"])))
        self.assertFalse(council.ledger_valid(ledger_record(chair="ollama", chairs=["ollama"])))
        self.assertFalse(council.ledger_valid(ledger_record(chair="pi", chairs=["pi", "gemini"])))

    def test_rank_candidates_never_counts_pi_as_a_reviewer(self):
        def row(name, **extra):
            return {"name": name, "eligible": True, "auth": "unknown", "quota": "unverified",
                    "last_success": 0.0, "reason": "", **extra}

        rows = {n: row(n) for n in council.CLOUD_MEMBERS}
        rows["pi"] = row("pi", host_only=True)
        for ledger in (ledger_record(chair="gemini", chairs=["gemini"], policy={"votes": 2, "reviewers": []}),
                       ledger_record(chair="pi", chairs=["gemini", "pi"], epoch=2)):
            with self.subTest(chair=ledger["chair"]):
                ranked = council.rank_candidates(ledger, rows)
                self.assertNotIn(ledger["chair"], [c["name"] for c in ranked])
                for c in ranked:
                    self.assertNotIn("pi", c["reviewers"])
        ranked = council.rank_candidates(ledger_record(chair="gemini", chairs=["gemini"],
                                                       policy={"votes": 2, "reviewers": []}), rows)
        pi = next(c for c in ranked if c["name"] == "pi")
        self.assertTrue(pi["eligible"] and pi["host_only"] and pi["meets_policy"])
        self.assertEqual(sorted(pi["reviewers"]), ["claude", "codex"])
        # pi is the metered fallback: with votes=1 every member also meets policy, so they rank first.
        ranked = council.rank_candidates(ledger_record(chair="gemini", chairs=["gemini"],
                                                       policy={"votes": 1, "reviewers": []}), rows)
        self.assertEqual(ranked[-1]["name"], "pi")
        # ...but pi wins when it is the only successor that keeps the policy satisfiable.
        ranked = council.rank_candidates(ledger_record(chair="gemini", chairs=["gemini"],
                                                       policy={"votes": 2, "reviewers": []}), rows)
        self.assertEqual(ranked[0]["name"], "pi")
        # ...and when it is the only eligible successor.
        busy = dict(rows, codex=row("codex", eligible=False), claude=row("claude", eligible=False))
        ranked = council.rank_candidates(ledger_record(chair="gemini", chairs=["gemini"],
                                                       policy={"votes": 2, "reviewers": []}), busy)
        self.assertEqual(ranked[0]["name"], "pi")
        # Even a row that lost its host_only flag is not counted.
        rows["pi"] = row("pi")
        for c in council.rank_candidates(ledger_record(chair="gemini", chairs=["gemini"]), rows):
            self.assertNotIn("pi", c["reviewers"])

    def test_chair_hosts_config_is_merged_and_a_non_object_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".council").mkdir()
            path = home / ".council" / "council.config.json"
            default = REAL_LOAD_CONFIG(home)
            self.assertFalse(default["chair_hosts"]["pi"]["enabled"])
            path.write_text(json.dumps({"chair_hosts": {"pi": {"enabled": True, "executable": "pi.cmd"}}}))
            merged = REAL_LOAD_CONFIG(home)
            self.assertEqual(merged["chair_hosts"]["pi"], {"enabled": True, "executable": "pi.cmd",
                                                           "model": None, "thinking": None})
            self.assertEqual(set(merged["members"]), set(council.CLOUD_MEMBERS))
            for bad in ([], "pi", 1, None):
                with self.subTest(chair_hosts=bad):
                    path.write_text(json.dumps({"chair_hosts": bad}))
                    with self.assertRaises(ValueError) as caught:
                        REAL_LOAD_CONFIG(home)
                    self.assertIn("chair_hosts", str(caught.exception))
            # pi can never be configured as a voting member or a delegate.
            for group in ("members", "delegates"):
                for name in ("pi", "PI"):
                    with self.subTest(group=group, name=name):
                        path.write_text(json.dumps({group: {name: {"enabled": True}}}))
                        with self.assertRaises(ValueError) as caught:
                            REAL_LOAD_CONFIG(home)
                        self.assertIn("chair host only", str(caught.exception))

    def test_windows_runnable_extensions(self):
        self.assertTrue(council._windows_runnable(r"C:\bin\pi.CMD", ".COM;.EXE;.BAT;.CMD"))
        self.assertTrue(council._windows_runnable(r"C:\bin\pi.exe", ""))  # empty PATHEXT → defaults
        self.assertFalse(council._windows_runnable(r"C:\repo\SKILL.md", ".COM;.EXE;.BAT;.CMD"))
        self.assertFalse(council._windows_runnable(r"C:\bin\pi", ".COM;.EXE;.BAT;.CMD"))

    @unittest.skipUnless(os.name == "nt", "Windows extension check")
    def test_old_windows_which_accepting_a_doc_still_leaves_pi_unusable(self):
        # Python 3.11 on Windows returns an explicit path to any existing file from which().
        with tempfile.TemporaryDirectory() as tmp:
            doc = Path(tmp) / "SKILL.md"
            doc.write_text("# not a program\n")
            with patch.object(council.shutil, "which", return_value=str(doc)):
                self.assertIsNone(council.host_executable("pi", {"executable": str(doc)}))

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

        # A stub pi executable: located by path, never run.
        bin_dir = root / "bin"
        bin_dir.mkdir()
        self.pi_exe = bin_dir / ("pi.cmd" if os.name == "nt" else "pi")
        self.pi_exe.write_text("exit 1\n")
        self.pi_exe.chmod(0o755)  # on POSIX, which() only accepts an executable file
        self.config = json.loads(json.dumps(council.DEFAULT_CONFIG))
        self.config["delegates"] = {}
        self.config["chair_hosts"]["pi"] = {"enabled": True, "executable": str(self.pi_exe)}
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

    def hand_to_pi(self):
        self.ok(*self.chair("offer", *self.own("gemini", 1), "--to", "pi", "--user-confirmed"))
        return self.chair("accept", *self.own("pi", 1), "--offer", self.ledger()["offer"]["id"], "--user-confirmed")

    def test_transfers_refuse_inside_a_pi_session(self):
        self.dead_gemini_chair()
        before = self.ledger()
        with patch.dict(os.environ, {"PI_CODING_AGENT": "true"}):
            for argv in (self.chair("offer", *self.own("gemini", 1), "--to", "pi", "--user-confirmed"),
                         self.chair("accept", *self.own("pi", 1), "--offer", "x", "--user-confirmed"),
                         self.chair("cancel", *self.own("gemini", 1), "--user-confirmed"),
                         self.chair("takeover", *self.own("gemini", 1), "--to", "codex", "--user-confirmed")):
                with self.subTest(action=argv[1]):
                    self.refused("own terminal", *argv)
            self.assertEqual(self.ledger(), before)
            self.ok(*self.chair("status"))
        self.ok(*self.chair("offer", *self.own("gemini", 1), "--to", "pi", "--user-confirmed"))

    # -- the drill ---------------------------------------------------------
    def test_quota_dead_gemini_chair_hands_to_pi_from_neutral_terminal(self):
        self.assertIsNone(council.detect_chairman())  # really a neutral terminal
        self.dead_gemini_chair()

        status = self.status()
        candidates = {c["name"]: c for c in status["candidates"]}
        self.assertEqual(set(candidates), {"codex", "claude", "pi"})
        self.assertTrue(candidates["pi"]["eligible"], candidates["pi"])
        self.assertTrue(candidates["pi"]["host_only"])
        self.assertEqual(candidates["pi"]["auth"], "unknown")
        for c in status["candidates"]:
            self.assertNotIn("pi", c["reviewers"])
        self.assertIn("[chair host only]", self.ok(*self.chair("status")))

        self.ok(*self.hand_to_pi())

        ledger = self.ledger()
        self.assertEqual((ledger["chair"], ledger["epoch"]), ("pi", 2))
        self.assertEqual(ledger["chairs"], ["gemini", "pi"])
        self.assertTrue(council.ledger_valid(ledger))
        status = self.status()
        self.assertEqual((status["chair"], status["epoch"]), ("pi", 2))
        self.assertNotIn("pi", [c["name"] for c in status["candidates"]])
        self.assertIn("chair pi epoch 2", self.ok(*self.chair("status")))

        # The old chair is fenced; the new one works with the enabled cloud members as its peers.
        self.refused("Stale", "consult", "--member", "codex", "--brief", self.run_dir / "brief.md",
                     *self.own("gemini", 1))
        self.ok("consult", "--member", "codex", "--brief", self.run_dir / "brief.md", *self.own("pi", 2))
        self.refused("chair host only", "consult", "--member", "pi", "--brief", self.run_dir / "brief.md",
                     *self.own("pi", 2))
        self.ok(*self.chair("checkpoint", *self.own("pi", 2), "--phase", "consult", "--next", "review"))

    def test_takeover_while_two_workers_run(self):
        self.dead_gemini_chair()
        old, new = self.own("gemini", 1), self.own("pi", 2)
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
                accept = self.hand_to_pi()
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
                self.ok("consult", "--member", "claude", "--brief", brief, *new)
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
        self.assertEqual(self.ledger()["chairs"], ["gemini", "pi"])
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

    def test_quota_dead_gemini_takeover_command_from_neutral_terminal(self):
        for successor in ("pi", "claude"):
            with self.subTest(successor=successor):
                self.assertIsNone(council.detect_chairman())
                self.dead_gemini_chair()
                self.ok(*self.chair("takeover", *self.own("gemini", 1), "--to", successor, "--user-confirmed"))
                ledger = self.ledger()
                self.assertEqual((ledger["chair"], ledger["epoch"], ledger["offer"]), (successor, 2, None))
                offer, accept = ledger["chair_events"]
                self.assertEqual((offer["action"], accept["action"], offer["id"]),
                                 ("offer", "accept", accept["id"]))
                (self.run_dir / "chair.json").unlink()

    # -- refusals: pi never votes, reviews or runs work -----------------------
    def test_pi_is_refused_wherever_work_is_dispatched_or_counted(self):
        brief, task = self.run_dir / "brief.md", self.run_dir / "task.md"
        for kind in ("ask", "consult", "review"):
            with self.subTest(kind=kind):
                self.refused("chair host only", kind, "--member", "pi", "--brief", brief)
        self.refused("chair host only", "task", "--member", "pi", "--brief", task)
        self.assertFalse((self.repo / ".council" / "worktrees").exists())
        self.refused("chair host only", "gate", "--dir", self.run_dir, "--require", "pi")
        self.refused("chair host only", "gate", "--dir", self.run_dir, "--require", "PI")
        self.refused("chair host only", "gate", "--dir", self.run_dir, "--author", "codex,pi")
        self.refused("chair host only", "gate", "--dir", self.run_dir, "--author", "PI")
        self.refused("chair host only", *self.chair("init", "--chairman", "claude", "--reviewers", "pi"))
        self.refused("chair host only", *self.chair("init", "--chairman", "claude", "--reviewers", "PI"))
        self.refused("chair host only", *self.chair("init", "--chairman", "claude", "--author", "pi"))
        self.refused("chair host only", *self.chair("init", "--chairman", "claude", "--author", "PI"))
        self.refused("never reviews", *self.chair("init", "--chairman", "pi", "--chair-review"))
        self.assertFalse((self.run_dir / "chair.json").exists())

    def test_pi_chair_peers_are_the_enabled_cloud_members(self):
        out = self.ok(*self.chair("init", "--chairman", "pi"))
        self.assertIn("votes=3", out)
        ledger = self.ledger()
        self.assertEqual((ledger["chair"], ledger["chairs"]), ("pi", ["pi"]))
        self.ok("consult", "--member", "claude", "--brief", self.run_dir / "brief.md", *self.own("pi", 1))
        self.refused("chair host only", "review", "--member", "pi", "--brief", self.run_dir / "brief.md",
                     *self.own("pi", 1))
        self.refused("chair host only", "task", "--member", "pi", "--brief", self.run_dir / "task.md",
                     *self.own("pi", 1))

    # -- availability, reports and check -------------------------------------
    def test_chair_hosts_disabled_by_default_gives_no_pi_row(self):
        self.config["chair_hosts"]["pi"]["enabled"] = False
        self.assertNotIn("pi", council.probe_members(self.config))
        del self.config["chair_hosts"]  # a config built before chair hosts existed
        self.assertNotIn("pi", council.probe_members(self.config))
        self.ok(*self.chair("init", "--chairman", "gemini"))
        self.assertNotIn("pi", [c["name"] for c in self.status()["candidates"]])
        self.refused("not enabled", *self.chair("offer", *self.own("gemini", 1), "--to", "pi", "--user-confirmed"))
        check = json.loads(self.ok("check", "--json", "--no-quota"))
        self.assertEqual(check["chair_hosts"], [])

    def test_host_availability_reasons(self):
        state = council.load_state()
        self.assertEqual(council.host_availability("pi", {"enabled": False}, state)["reason"], "disabled")
        missing = council.host_availability("pi", {"enabled": True, "executable": str(self.root / "nope")}, state)
        self.assertFalse(missing["eligible"])
        self.assertIn("not found", missing["reason"])
        # An existing file that is not executable (e.g. a doc) never makes pi a successor.
        doc = self.root / "SKILL.md"
        doc.write_text("# not a program\n")
        not_exe = council.host_availability("pi", {"enabled": True, "executable": str(doc)}, state)
        self.assertFalse(not_exe["eligible"])
        self.assertIn("not found", not_exe["reason"])
        found = council.host_availability("pi", self.config["chair_hosts"]["pi"], state)
        self.assertTrue(found["eligible"] and found["host_only"])
        self.assertEqual(found["auth"], "unknown")

    def test_reports_on_pi_are_honoured_and_cleared(self):
        self.ok("chair", "report", "--member", "pi", "--reason", "quota")
        row = council.probe_members(self.config)["pi"]
        self.assertFalse(row["eligible"])
        self.assertIn("cooldown", row["reason"])
        self.ok("check", "--clear-cooldown", "pi", "--no-quota")
        self.assertTrue(council.probe_members(self.config)["pi"]["eligible"])

        self.ok("chair", "report", "--member", "pi", "--reason", "auth")
        row = council.probe_members(self.config)["pi"]
        # Council never checks pi's credentials: auth stays unknown, the reported block still bars it.
        self.assertEqual((row["eligible"], row["auth"], row["auth_blocked"]), (False, "unknown", True))
        check = json.loads(self.cli("check", "--chairman", "pi", "--json", "--no-quota")[1])
        self.assertTrue(check["chair_hosts"][0]["auth_blocked"])
        self.ok("check", "--clear-cooldown", "pi", "--no-quota")
        self.assertTrue(council.probe_members(self.config)["pi"]["eligible"])
        self.refused("Unknown member", "chair", "report", "--member", "nobody", "--reason", "quota")

    def test_check_lists_pi_as_chair_host_only(self):
        out = self.ok("check", "--chairman", "pi", "--no-quota")
        line = next(l for l in out.splitlines() if l.startswith("pi "))
        self.assertIn("ready", line)
        self.assertIn(str(self.pi_exe), line)
        self.assertIn("[chair host only; OpenRouter-billed]", line)
        self.assertNotIn("Chairman pi is unavailable", out)
        check = json.loads(self.ok("check", "--chairman", "pi", "--json", "--no-quota"))
        self.assertEqual(check["chairman"], "pi")
        self.assertEqual([h["name"] for h in check["chair_hosts"]], ["pi"])
        self.assertEqual((check["chair_hosts"][0]["status"], check["chair_hosts"][0]["role_kind"]),
                         ("ready", "chairman"))
        self.assertFalse(check["chair_hosts"][0]["auth_blocked"])
        self.assertEqual(set(check["voting_members"]), set(council.CLOUD_MEMBERS))
        self.assertNotIn("pi", [m["name"] for m in check["members"]])

        self.config["chair_hosts"]["pi"]["executable"] = str(self.root / "missing-pi")
        out = self.cli("check", "--chairman", "pi", "--no-quota")[1]
        line = next(l for l in out.splitlines() if l.startswith("pi "))
        self.assertIn("NOT READY", line)
        self.assertIn("not found", line)
        self.assertIn("Chairman pi is unavailable", out)


if __name__ == "__main__":
    unittest.main()
