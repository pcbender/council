"""agy read mode: a linked worktree also gets the main checkout as a read-only dir."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council  # noqa: E402


def sh(cwd, *args):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


class AgyReadDirsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.repo = (root / "repo").resolve()
        self.repo.mkdir()
        sh(self.repo, "git", "init", "-q")
        sh(self.repo, "git", "config", "user.email", "t@example.com")
        sh(self.repo, "git", "config", "user.name", "t")
        (self.repo / "a.txt").write_text("a\n")
        sh(self.repo, "git", "add", ".")
        sh(self.repo, "git", "commit", "-qm", "init")
        self.wt = (root / "wt").resolve()
        sh(self.repo, "git", "worktree", "add", "-q", str(self.wt))
        self.prompt = root / "run" / "prompt.md"
        self.prompt.parent.mkdir()
        self.prompt.write_text("brief")
        self.adapter = council.GeminiAgyAdapter({"executable": sys.executable})

    def tearDown(self):
        subprocess.run(["git", "-C", str(self.repo), "worktree", "remove", "--force", str(self.wt)],
                       capture_output=True)
        self.tmp.cleanup()

    def dirs(self, workspace):
        argv, _ = self.adapter.build(self.prompt, workspace, self.prompt.parent / "out.md")
        self.assertEqual(argv[-2:], ["--sandbox", "--disable-slash-commands"])
        self.assertNotIn("--mode", argv)
        return [Path(argv[i + 1]).resolve() for i, a in enumerate(argv) if a == "--add-dir"]

    def test_worktree_adds_main_checkout(self):
        self.assertEqual(council.main_checkout(self.wt), self.repo)
        self.assertEqual(self.dirs(self.wt), [self.wt, self.prompt.parent.resolve(), self.repo])

    def test_main_checkout_adds_nothing_extra(self):
        self.assertIsNone(council.main_checkout(self.repo))
        self.assertEqual(self.dirs(self.repo), [self.repo, self.prompt.parent.resolve()])

    def test_backlog_grants_only_the_run_directory(self):
        with patch.object(council, "_run_plain") as launch:
            launch.return_value = subprocess.CompletedProcess([], 0, "1. Fix the bug", "")
            result = council.run_member("gemini", self.prompt, None, self.prompt.parent,
                                        {"executable": sys.executable}, 900)
        self.assertTrue(result.ok)
        argv, _, cwd, timeout = launch.call_args.args
        dirs = [argv[i + 1] for i, flag in enumerate(argv) if flag == "--add-dir"]
        self.assertEqual(dirs, [str(self.prompt.parent)])
        self.assertFalse(cwd.is_relative_to(self.repo))
        self.assertEqual(timeout, 900)

    def test_manifest_lists_tracked_paths_and_fits_inline_budget(self):
        (self.repo / "untracked.txt").write_text("untracked")
        for index in range(30):
            (self.repo / f"tracked-long-name-{index:02}.txt").write_text("tracked")
        sh(self.repo, "git", "add", "--all", "--", ":!untracked.txt")
        manifest = council._gemini_file_manifest(self.repo, limit=350)
        self.assertLessEqual(len(manifest), 350)
        self.assertIn("a.txt", manifest)
        self.assertIn("truncated", manifest)
        self.assertNotIn("untracked.txt", manifest)

    def test_plain_timeout_invokes_process_tree_cleanup(self):
        argv = [sys.executable, "-c", "import time; time.sleep(10)"]
        with patch.object(council, "_kill_tree", wraps=council._kill_tree) as cleanup:
            with self.assertRaises(subprocess.TimeoutExpired):
                council._run_plain(argv, None, self.repo, 0.1)
        cleanup.assert_called_once()
        self.assertIsNotNone(cleanup.call_args.args[0].poll())

    @unittest.skipIf(os.name == "nt", "POSIX signal semantics")
    def test_plain_cancellation_terminates_the_separate_session(self):
        child = ("from pathlib import Path; import time; Path('ready').touch(); "
                 "time.sleep(1.5); Path('survived').touch()")
        runner = ("from pathlib import Path; import council, sys; "
                  "council._run_plain([sys.executable, '-c', sys.argv[1]], None, Path.cwd(), 10)")
        launch = ("import sys; sys.path.insert(0, sys.argv.pop(1)); " + runner)
        with subprocess.Popen([sys.executable, "-c", launch, str(Path(council.__file__).parent), child],
                              cwd=self.repo) as process:
            deadline = time.monotonic() + 5
            try:
                while not (self.repo / "ready").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue((self.repo / "ready").exists())
                process.send_signal(signal.SIGTERM)
                self.assertEqual(process.wait(timeout=5), 128 + signal.SIGTERM)
            finally:
                if process.poll() is None:
                    process.kill()
        time.sleep(1.6)
        self.assertFalse((self.repo / "survived").exists())

    @unittest.skipUnless(os.name == "nt", "Windows command-line limit")
    def test_windows_task_omits_optional_manifest_when_escaped_argv_is_too_long(self):
        base = "Task details\n" + "\U0001f41b" * 15900
        manifest = '\n"' + "x" * 1600 + '"\n'
        self.prompt.write_text(base, encoding="utf-8")
        out = self.prompt.parent / "out.md"
        with patch.object(council, "_gemini_file_manifest", return_value=manifest):
            argv, _ = self.adapter.build(self.prompt, self.wt, out, write=True)
        self.assertEqual(argv[2], base)
        self.assertTrue(council._windows_argv_fits(argv))
        argv[2] += manifest
        self.assertFalse(council._windows_argv_fits(argv))
        self.prompt.write_text(base + manifest, encoding="utf-8")
        with self.assertRaisesRegex(council.MemberUnavailable, "Windows command-line limit"):
            self.adapter.build(self.prompt, self.wt, out, write=True)

    def test_pty_retry_shares_the_plain_attempt_deadline(self):
        plain = subprocess.CompletedProcess([], 0, "", "")
        for finished, retry_budget in ((103.5, 6.5), (110.0, None)):
            with self.subTest(finished=finished), patch.object(council.time, "monotonic",
                    side_effect=(100.0, finished)), patch.object(council, "_run_plain", return_value=plain), \
                    patch.object(council, "_run_pty", return_value=("answer", 0)) as retry:
                result = council.run_member("gemini", self.prompt, self.repo, self.prompt.parent,
                                            {"executable": sys.executable}, 10)
            if retry_budget is None:
                self.assertTrue(result.timed_out)
                retry.assert_not_called()
            else:
                self.assertTrue(result.ok)
                self.assertEqual(retry.call_args.args[-1], retry_budget)

    @unittest.skipUnless(os.name == "nt", "Windows pywinpty fallback")
    def test_windows_pty_timeout_can_interrupt_a_blocking_read(self):
        stopped = threading.Event()

        def read(_size):
            stopped.wait(5)
            raise EOFError

        terminal = SimpleNamespace(read=read, terminate=lambda force: stopped.set())
        argv = ["agy.exe", "--print", 'Rank this "quoted" title\nand the following item']
        with patch.object(council, "_kill_tree") as cleanup:
            def spawn(command, **_kwargs):
                self.assertEqual(command, argv)
                return terminal

            winpty = SimpleNamespace(PtyProcess=SimpleNamespace(spawn=spawn))
            with patch.dict(sys.modules, {"winpty": winpty}):
                with self.assertRaises(subprocess.TimeoutExpired):
                    council._run_pty(argv, self.repo, 0.1)
        cleanup.assert_called_once_with(terminal)
        self.assertTrue(stopped.is_set())

    @unittest.skipIf(os.name == "nt", "POSIX signal semantics")
    def test_deferred_cancellation_restores_previous_handlers(self):
        previous = signal.getsignal(signal.SIGHUP)
        with self.assertRaises(SystemExit) as terminated:
            with council._member_cancel_signals():
                signal.raise_signal(signal.SIGHUP)
                raise OSError("spawn failed")
        self.assertEqual(terminated.exception.code, 128 + signal.SIGHUP)
        self.assertEqual(signal.getsignal(signal.SIGHUP), previous)

    def test_write_mode_unchanged(self):
        argv, _ = self.adapter.build(self.prompt, self.wt, self.prompt.parent / "out.md", write=True)
        dirs = [argv[i + 1] for i, a in enumerate(argv) if a == "--add-dir"]
        self.assertEqual(dirs, [str(self.wt)])

    def test_bare_review_pins_standard_in_argv_quota_event_and_verdict(self):
        args = council.build_parser().parse_args(["review", "--member", "gemini", "--brief", str(self.prompt),
                                                   "--workspace", str(self.repo)])
        preset = council.DEFAULT_CONFIG["members"]["gemini"]["tiers"]["standard"]
        done = subprocess.CompletedProcess([], 0, '{"verdict":"pass"}', "")
        with patch.object(council.GeminiAgyAdapter, "executable", return_value="agy"), \
                patch.object(council, "_quota_preflight") as preflight, \
                patch.object(council, "_run_plain", return_value=done) as launch, \
                patch.object(council, "_state_file", return_value=self.prompt.parent / "state.json"), \
                patch.object(council.council_events, "emit_all") as emit, patch("builtins.print") as output:
            self.assertEqual(council.dispatch(args, council.DEFAULT_CONFIG), 0)
        argv = launch.call_args.args[0]
        self.assertEqual(argv[argv.index("--model") + 1], preset["model"])
        self.assertEqual(argv[argv.index("--effort") + 1], preset["effort"])
        self.assertEqual(preflight.call_args.args[3], preset["model"])
        event, = emit.call_args.args[1]
        self.assertEqual((event["tier"], event["model_used"]), ("standard", preset["model"]))
        verdict = json.loads((self.prompt.parent / "gemini.verdict.json").read_text())
        self.assertEqual(verdict["model"], preset["model"])
        self.assertIn(preset["model"], output.call_args.args[0])

    def test_tier_model_and_effort_flags_across_adapters(self):
        out = self.prompt.parent / "out.md"
        # Gemini (agy)
        argv, _ = self.adapter.build(self.prompt, self.repo, out, model="gemini-pro", effort="high")
        self.assertIn("--model", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-pro")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")

        # Codex
        codex = council.CodexAdapter({"executable": sys.executable})
        c_argv, stdin_text = codex.build(self.prompt, self.repo, out, write=True, model="o3", effort="high")
        self.assertEqual(stdin_text, "brief")
        self.assertEqual(c_argv[c_argv.index("--sandbox") + 1], "workspace-write")
        self.assertEqual(c_argv[c_argv.index("--model") + 1], "o3")
        self.assertIn('model_reasoning_effort="high"', c_argv)

        # Claude read & confined write mode
        claude = council.ClaudeAdapter({"executable": sys.executable})
        cl_read, _ = claude.build(self.prompt, self.wt, out, write=False, model="sonnet", effort="medium")
        self.assertEqual(cl_read[cl_read.index("--permission-mode") + 1], "plan")
        read_dirs = [Path(cl_read[i + 1]).resolve() for i, a in enumerate(cl_read) if a == "--add-dir"]
        self.assertIn(self.repo, read_dirs)

        cl_write, _ = claude.build(self.prompt, self.wt, out, write=True, model="opus", effort="high")
        self.assertIn("--restricted", cl_write)
        self.assertEqual(cl_write[cl_write.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(cl_write[cl_write.index("--permission-prompts") + 1], "none")
        write_dirs = [cl_write[i + 1] for i, a in enumerate(cl_write) if a == "--add-dir"]
        self.assertEqual(write_dirs, [str(self.wt)])
        self.assertEqual(cl_write[cl_write.index("--model") + 1], "opus")
        self.assertEqual(cl_write[cl_write.index("--effort") + 1], "high")

    def test_resolve_tier_precedence(self):
        cfg = {
            "model": "base-model",
            "tiers": {
                "fast": {"model": "fast-model", "effort": "low"},
                "deep": {"model": None, "effort": "high"},
            },
        }
        self.assertEqual(council.resolve_tier(cfg), ("base-model", None))
        self.assertEqual(council.resolve_tier(cfg, tier="fast"), ("fast-model", "low"))
        self.assertEqual(council.resolve_tier(cfg, tier="deep"), ("base-model", "high"))
        self.assertEqual(council.resolve_tier(cfg, tier="fast", model="custom", effort="max"),
                         ("custom", "max"))


if __name__ == "__main__":
    unittest.main()
