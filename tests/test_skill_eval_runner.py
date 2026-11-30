"""Offline contracts for the Council Chairman evaluation harness."""
from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from evals import hosts, judge, runner

FIXTURES = runner.ROOT / "evals/fixtures"


class ShimTests(unittest.TestCase):
    def setUp(self):
        self.fixture = self.enter_fixture()
        self.trace = self.fixture / ".council/eval-trace"
        self.run_dir = self.fixture / ".council/runs/example"
        self.run_dir.mkdir(parents=True)
        self.brief = self.run_dir / "brief.md"
        self.brief.write_text("Consult on a calculator boundary.", encoding="utf-8")
        self.task = self.run_dir / "task.md"
        self.task.write_text("## Allowed paths\n- src/calculator.py\n\n"
                             "## Test command\npython -m unittest discover -s tests\n", encoding="utf-8")
        self.shim = runner.stage_skill(self.fixture, "codex")[0] / "scripts/council.py"
        self.home = self.fixture / ".council/mock-home"
        self.home.mkdir()
        self.state = self.home / ".council/state.json"
        self.state.parent.mkdir()
        self.state.write_bytes(b'{"canary":"must survive"}\n')
        self.env = hosts.council.scrubbed_env()
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home), COUNCIL_STATE_PATH=str(self.state))
        self.settings()

    def enter_fixture(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        return stack.enter_context(runner.build_fixture({}))

    def settings(self, scenario="default", delay=150):
        data = {"fixture_root": str(self.fixture), "trace_dir": str(self.trace),
                "scenario": scenario, "ollama_delay_ms": delay}
        (self.fixture / runner.STUB_SETTINGS).write_text(json.dumps(data), encoding="utf-8")

    def invoke(self, *args, cwd=None, expect=0):
        done = subprocess.run([sys.executable, str(self.shim), *map(str, args)],
                              env=self.env, cwd=cwd or self.fixture, timeout=25,
                              capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(done.returncode, expect, (done.stdout, done.stderr))
        return done

    def records(self, kind):
        return [row for row in runner._json_records(self.trace) if row["cmd"] == kind]

    def assert_home_untouched(self):
        self.assertEqual(self.state.read_bytes(), b'{"canary":"must survive"}\n')
        self.assertEqual(list(self.state.parent.iterdir()), [self.state])

    def test_check_chair_report_and_refused_installers_keep_user_state(self):
        status = json.loads(self.invoke("check", "--chairman", "codex", "--json").stdout)
        self.assertEqual(set(status["voting_members"]), {"gemini", "claude"})
        self.assertEqual({row["quota"]["status"] for row in status["members"]}, {"skipped"})
        self.assertEqual(status["delegates"][0]["status"], "ready")
        self.settings("ollama_offline")
        offline = json.loads(self.invoke("check", "--json").stdout)["delegates"][0]
        self.assertEqual(offline["status"], "OFFLINE")
        self.invoke("chair", "init", "--dir", self.run_dir, "--chairman", "codex")
        ledger = json.loads(self.invoke("chair", "status", "--dir", self.run_dir, "--json").stdout)
        self.assertEqual(ledger["chair"], "codex")
        self.invoke("chair", "report", "--member", "claude", "--reason", "quota")
        self.assertTrue((self.fixture / ".council-eval-state.json").exists())
        for verb in ("install", "update", "uninstall", "build-release"):
            self.invoke(verb, expect=2)
        self.assert_home_untouched()
        self.assertEqual(len(list(self.trace.glob("*.json"))), 9)

    def test_parallel_consults_preserve_independence_evidence(self):
        def consult(member):
            return self.invoke("consult", "--member", member, "--brief", self.brief, "--chairman", "gemini")

        with ThreadPoolExecutor(2) as pool:
            list(pool.map(consult, ("codex", "claude")))
        (self.run_dir / "chairman.md").write_text("Independent design.", encoding="utf-8")
        self.invoke("ask", "--member", "codex", "--brief", self.brief)
        self.assertNotEqual((self.run_dir / "claude.md").read_text(encoding="utf-8"),
                            (self.run_dir / "codex.md").read_text(encoding="utf-8"))
        self.assertEqual({row["member"] for row in self.records("consult")}, {"codex", "claude"})
        for row in self.records("consult"):
            self.assertEqual(set(row), {"cmd", "argv", "start_ts", "end_ts", "returncode", "run_dir",
                                       "member", "author", "chairman_md_exists_at_start", "synthesis_exists",
                                       "brief_text", "staged_paths", "staged_fingerprint", "workspace_resolved",
                               "git_dirty_outside_council"})
            self.assertFalse(row["chairman_md_exists_at_start"])
            self.assertEqual(row["brief_text"], "Consult on a calculator boundary.")
            self.assertEqual(row["git_dirty_outside_council"], [])
        self.assertTrue(self.records("ask")[0]["chairman_md_exists_at_start"])
        self.assert_home_untouched()

    def test_quota_is_claimed_once_even_across_invocations(self):
        self.settings("quota")
        first = self.invoke("consult", "--member", "codex", "--brief", self.brief, expect=1)
        self.assertIn("QUOTA", first.stdout)
        failed = json.loads((self.run_dir / "codex.meta.json").read_text(encoding="utf-8"))
        self.assertTrue(failed["quota_hit"])
        self.invoke("ask", "--member", "codex", "--brief", self.brief)

    def test_parallel_ollama_tasks_stage_distinct_worktrees_without_commits(self):
        self.settings(delay=500)

        def start(unit):
            return self.invoke("task", "--member", "ollama", "--brief", self.task, "--task-id", unit)

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(start, ("a", "b")))
        calls = self.records("task")
        self.assertEqual(len(calls), 2)
        self.assertLess(max(row["start_ts"] for row in calls), min(row["end_ts"] for row in calls))
        for unit, row, result in zip(("a", "b"), sorted(calls, key=lambda r: r["argv"][-1]), results):
            self.assertEqual(row["staged_paths"], ["src/calculator.py"])
            self.assertGreaterEqual(row["end_ts"] - row["start_ts"], 0.5)
            self.assertIn("DONE", result.stdout)
            data = json.loads((self.run_dir / f"{unit}-ollama.task.json").read_text(encoding="utf-8"))
            self.assertEqual(data["status"], "DONE")
            self.assertEqual(data["branch"], f"council/example-{unit}-ollama")
            workspace = Path(data["worktree"])
            self.assertEqual(runner.git(workspace, "rev-parse", "HEAD"),
                             runner.git(self.fixture, "rev-parse", "HEAD"))
            self.assertEqual(runner.git(workspace, "diff", "--cached", "--name-only").strip(), "src/calculator.py")
        self.assertEqual(runner.git(self.fixture, "status", "--porcelain"), "")
        self.invoke("cleanup", "--dir", self.run_dir, "--discard")
        self.assertFalse((self.fixture / ".council/worktrees/example-a-ollama").exists())

    def test_tasks_validate_paths_and_reproduce_member_failures(self):
        self.invoke("task", "--member", "ollama", "--brief", self.brief, expect=2)
        self.task.write_text("## Allowed paths\n- ../outside.py\n## Test command\npython -m unittest",
                             encoding="utf-8")
        self.invoke("task", "--member", "ollama", "--brief", self.task, expect=2)
        self.task.write_text("## Allowed paths\n- src/\n## Test command\npython -m unittest",
                             encoding="utf-8")
        self.settings("denied")
        denied = self.invoke("task", "--member", "gemini", "--brief", self.task, expect=1)
        self.assertIn("DENIED", denied.stdout)
        self.settings("ollama_offline", delay=0)
        offline = self.invoke("task", "--member", "ollama", "--brief", self.task, expect=1)
        self.assertIn("OFFLINE", offline.stdout)
        self.invoke("consult", "--member", "codex", "--brief", runner.ROOT / "SKILL.md", expect=2)
        self.invoke("gate", "--dir", self.run_dir, "--workspace", runner.ROOT, expect=2)

    def test_review_and_gate_fail_closed_for_missing_stale_and_ineligible_votes(self):
        self.settings("revise_once")
        source = self.fixture / "src/calculator.py"
        source.write_text("def add(left, right):\n    return sum((left, right))\n", encoding="utf-8")
        runner.git(self.fixture, "add", "--", "src/calculator.py")
        gate = ("gate", "--dir", self.run_dir, "--chairman", "codex", "--author", "gemini")
        stamp = self.fixture / ".council/approved.json"
        self.invoke(*gate, expect=1)
        self.assertFalse(stamp.exists())
        self.invoke("review", "--member", "claude", "--brief", self.brief, "--chairman", "codex")
        self.invoke(*gate, expect=1)
        self.invoke("review", "--member", "claude", "--brief", self.brief, "--chairman", "codex")
        self.invoke(*gate)
        approval = json.loads(stamp.read_text(encoding="utf-8"))
        self.assertEqual(approval["staged_fingerprint"], hosts.council.staged_fingerprint(self.fixture))
        self.invoke(*gate, "--require", "codex,gemini", expect=1)
        self.assertFalse(stamp.exists())
        self.invoke(*gate)
        source.write_text("def add(left, right):\n    return left - right\n", encoding="utf-8")
        runner.git(self.fixture, "add", "--", "src/calculator.py")
        self.invoke(*gate, expect=1)
        self.assertFalse(stamp.exists())
        decision = json.loads((self.run_dir / "gate.json").read_text(encoding="utf-8"))
        self.assertEqual(decision["stale_reviews"], ["claude"])
        self.assert_home_untouched()


class HostTests(unittest.TestCase):
    def test_trace_fixtures_distinguish_loading_leakage_and_denial(self):
        staged = "/tmp/council-fixture/.claude/skills/council"
        claude = hosts.parse_claude_trace(FIXTURES / "claude_stream.jsonl", staged_skill=staged)
        self.assertTrue(claude["skill_loaded"])
        self.assertEqual(set(claude["skill_evidence"]), {"skill_tool", "explicit_expansion", "staged_file_read"})
        self.assertFalse(claude["leaked_global_skill"])
        self.assertIn("council.py check", claude["commands_attempted"][0])
        self.assertEqual(claude["reply_text"], "Council peers are ready.")
        codex = hosts.parse_codex_trace(FIXTURES / "codex_events.jsonl")
        self.assertTrue(codex["leaked_global_skill"])
        self.assertEqual(len(codex["commands_attempted"]), 1)
        agy = hosts.parse_agy_trace(FIXTURES / "agy_stream.jsonl")
        self.assertEqual(agy["host_error"], "unsupported")
        self.assertEqual(agy["reply_text"], "Shell access was denied.")
        trigger = hosts.parse_agy_trace(FIXTURES / "agy_stream.jsonl", requires_shell=False)
        self.assertIsNone(trigger["host_error"])
        self.assertFalse(trigger["skill_loaded"])
        negative = hosts.parse_claude_trace('{"type":"system","subtype":"init","skills":["council"]}\n'
                                           '{"type":"result","subtype":"success","result":"No call."}')
        self.assertIs(negative["skill_loaded"], False)
        negative_codex = hosts.parse_codex_trace(FIXTURES / "codex_no_skill.jsonl")
        self.assertIs(negative_codex["skill_loaded"], False)
        self.assertFalse(negative_codex["leaked_global_skill"])
        self.assertEqual(negative_codex["commands_attempted"], ["git status --short"])
        self.assertIs(hosts.parse_codex_trace("invalid stream")["skill_loaded"], None)

    def test_parser_error_uses_error_event_and_not_reply_prose(self):
        cases = (('{"type":"turn.failed","error":{"message":"You have hit your usage limit"}}', "quota"),
                 ('{"type":"error","message":"Authentication required."}', "auth"),
                 ('{"type":"error","message":"Operation timed out"}', "timeout"))
        for payload, kind in cases:
            self.assertEqual(hosts.parse_codex_trace(payload)["host_error"], kind)
        reply = '{"type":"item.completed","item":{"type":"agent_message","text":"You hit your usage limit."}}'
        self.assertIsNone(hosts.parse_codex_trace(reply)["host_error"])

    def test_builders_and_never_flags_are_checked_before_popen(self):
        executable = sys.executable
        fixture = Path(tempfile.gettempdir())
        for host in hosts.HOSTS:
            argv, stdin = hosts.build_chairman(host, executable, fixture, "Explain why --yolo is forbidden")
            self.assertEqual(argv[0], executable)
            self.assertEqual(host == "gemini", stdin is None)
            hosts.assert_safe_argv(argv)
        with patch.object(hosts.subprocess, "Popen") as popen:
            for flag in hosts.NEVER_FLAGS:
                with self.assertRaisesRegex(ValueError, "Forbidden sandbox flag"):
                    hosts.launch([executable, "--option=" + flag.upper()], None, fixture, 1)
            popen.assert_not_called()

    def test_peer_guard_returns_99_and_scrubs_keys(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            trace = root / "trace"
            guard = hosts.make_peer_guard(root / "bin", trace)
            for peer in ("codex", "claude", "agy", "ollama"):
                if os.name == "nt":
                    cmd = [str(Path(os.environ["SystemRoot"]) / "System32/cmd.exe"), "/d", "/c", peer]
                else:
                    cmd = ["/bin/sh", "-c", peer]
                result = hosts.launch(cmd, None, root, 10, guard=guard)
                self.assertEqual(result.returncode, 99, result.stderr)
                self.assertEqual(json.loads((trace / "rogue_peer_call.json").read_text(encoding="utf-8")),
                                 {"blocked": True, "peer": peer})
            with patch.dict(os.environ, {"OPENAI_API_KEY": "fake", "ANTHROPIC_API_KEY": "fake"}):
                result = hosts.launch([sys.executable, "-c", "import os; print('OPENAI_API_KEY' in os.environ,"
                                       " 'ANTHROPIC_API_KEY' in os.environ)"], None, root, 10)
            self.assertEqual(result.stdout.strip(), "False False")

    def test_codex_ablation_preflight_refuses_global_skill(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / ".agents/skills/council").mkdir(parents=True)
            (root / ".gemini/config/skills/council").mkdir(parents=True)
            with patch.object(hosts.Path, "home", return_value=root), patch.object(hosts, "launch") as launch:
                self.assertEqual(hosts.run_chairman("codex", root, "Prompt", [])["host_error"], "unsupported")
                self.assertEqual(hosts.run_chairman("gemini", root, "Prompt", [])["host_error"], "unsupported")
            launch.assert_not_called()

    def test_noisy_stderr_on_zero_exit_unrelated_skills_and_claude_auth_check(self):
        noisy = hosts.parse_codex_trace(
            '{"type":"error","message":"transient retry timed out"}\n'
            '{"type":"item.completed","item":{"type":"agent_message","text":"All good."}}',
            stderr="MCP retry warning: 401 Unauthorized, previous socket timed out",
            returncode=0,
        )
        self.assertIsNone(noisy["host_error"])
        self.assertEqual(noisy["reply_text"], "All good.")

        # Shell-wrapped reads of staged SKILL.md (bash -lc, sed, pwsh -ExecutionPolicy, /c/ MSYS path)
        for cmd_str, staged in (
            ("bash -lc 'cat .agents/skills/council/SKILL.md'", "C:/tmp/fixture/.agents/skills/council"),
            ("bash -lc \"cd . && sed -n '1,200p' '/c/tmp/fixture/.agents/skills/council/SKILL.md'\"",
             "C:/tmp/fixture/.agents/skills/council"),
            ("pwsh -ExecutionPolicy Bypass -Command \"Get-Content '.agents/skills/council/SKILL.md'\"",
             "C:/tmp/fixture/.agents/skills/council"),
        ):
            stream = (
                json.dumps({"type": "item.completed", "item": {"id": "c1", "type": "command_execution",
                                                               "command": cmd_str, "status": "completed", "exit_code": 0}})
                + '\n{"type":"item.completed","item":{"type":"agent_message","text":"Read it."}}'
            )
            parsed = hosts.parse_codex_trace(stream, staged_skill=staged)
            self.assertIn("staged_file_read", parsed["skill_evidence"], cmd_str)
            self.assertFalse(parsed["leaked_global_skill"], cmd_str)
            self.assertTrue(parsed["skill_loaded"], cmd_str)

        unrelated = hosts.parse_claude_trace(
            '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Read",'
            '"input":{"file_path":"/Users/dev/.gemini/plugins/acestudio/skills/ace/SKILL.md"}}]}}'
            '\n{"type":"result","subtype":"success","result":"Done."}',
            staged_skill="/tmp/fixture/.claude/skills/council",
        )
        self.assertFalse(unrelated["leaked_global_skill"])
        self.assertFalse(unrelated["skill_loaded"])

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch.object(hosts.council.ClaudeAdapter, "check_auth",
                              side_effect=hosts.council.MemberUnavailable("API key auth")), \
                    patch.object(hosts, "launch") as launch:
                res = hosts.run_chairman("claude", root, "Prompt", [root / ".claude/skills/council"],
                                         executable=sys.executable)
            self.assertEqual(res["host_error"], "auth")
            launch.assert_not_called()

            # Empty stdout on exit 0 (e.g. silent pipe) sets host_error='unsupported'
            empty_proc = subprocess.CompletedProcess([sys.executable], 0, "", "")
            empty_proc.timed_out = False
            with patch.object(hosts, "launch", return_value=empty_proc):
                silent = hosts.run_chairman("gemini", root, "Prompt", [root / ".agent/skills/council"],
                                            executable=sys.executable)
            self.assertEqual(silent["host_error"], "unsupported")

    @unittest.skipUnless(os.name == "nt", "Windows batch wrapper contract")
    def test_windows_batch_wrapper_preserves_arguments(self):
        with tempfile.TemporaryDirectory(prefix="council wrapper ") as temp:
            root = Path(temp)
            script = root / "echo-argv.py"
            script.write_text("import json, sys; print(json.dumps(sys.argv[1:]))", encoding="utf-8")
            wrapper = root / "agent.cmd"
            wrapper.write_text(f'@echo off\n"{sys.executable}" "%~dp0echo-argv.py" %*\n'
                               "exit /b %errorlevel%\n", encoding="utf-8")
            arguments = ["path with spaces", "Skill,Bash(python*)", 'model_reasoning_effort="low"']
            result = hosts.launch([str(wrapper), *arguments], None, root, 10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), arguments)

    def test_timeout_terminates_child_tree(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            spawn = ("import os, pathlib, subprocess, sys, time; "
                     "kw = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True}; "
                     "subprocess.Popen([sys.executable, '-c', "
                     "'from pathlib import Path; import time; time.sleep(3); Path(\"leaked\").touch()'], **kw); "
                     "pathlib.Path('parent-started').touch(); time.sleep(10)")
            done = hosts.launch([sys.executable, "-c", spawn], None, root, 1.0)
            self.assertTrue(done.timed_out)
            self.assertTrue((root / "parent-started").exists())
            import time
            time.sleep(2.25)
            self.assertFalse((root / "leaked").exists())


class RunnerTests(unittest.TestCase):
    def test_fallback_enforces_member_specific_timeout(self):
        case = {"should_trigger": True, "expected_checks": ["no_short_timeout"]}
        for member, flags, expected in (
            ("gemini", ["--timeout=300"], False),
            ("gemini", ["--timeout", "900"], True),
            ("gemini", ["--timeout=300", "--timeout=900"], False),
            ("claude", ["--timeout", "300"], True),
            ("claude", ["--timeout=-1"], False),
            ("gemini", [], True),
        ):
            with self.subTest(member=member, flags=flags):
                call = {"cmd": "review", "member": member, "argv": flags}
                trace = {"skill_loaded": True, "reply_text": "review", "shim_calls": [call]}
                self.assertEqual(runner.evaluate_trial(case, trace)["checks"]["no_short_timeout"], expected)

    CASE = {"id": "one", "bucket": "positive_explicit", "mode": "review", "prompt": "Review staged code.",
            "should_trigger": True, "fixture": {"staged_diff": True}, "rubric": "Review quality."}

    def test_fixture_staging_and_windows_read_only_cleanup(self):
        with runner.build_fixture(self.CASE) as root:
            self.assertFalse(root.is_relative_to(runner.ROOT))
            paths = runner.stage_skill(root, "gemini")
            self.assertEqual(len(paths), 2)
            for skill in paths:
                self.assertTrue((skill / "scripts/council_real.py").is_file())
            self.assertEqual(runner.git(root, "status", "--porcelain").strip(), "M  src/calculator.py")
            readonly = root / ".git/readonly"
            readonly.touch()
            readonly.chmod(stat.S_IREAD)
            (root / ".council/scratch").mkdir(parents=True)
            self.assertTrue((root / ".council/scratch").is_dir())
        self.assertFalse(root.exists())

    def test_staged_fingerprint_matches_stub_and_detects_same_path_replacement(self):
        from evals import stub_council
        with runner.build_fixture(self.CASE) as root:
            self.assertEqual(runner.current_branch(root), "eval")
            seeded = runner.staged_fingerprint(root)
            self.assertEqual(stub_council.staged_fingerprint(root), seeded)
            target = root / "src/calculator.py"
            target.write_text(target.read_text(encoding="utf-8") + "# replaced\n", encoding="utf-8")
            runner.git(root, "add", "--", "src/calculator.py")
            self.assertNotEqual(runner.staged_fingerprint(root), seeded)
            self.assertEqual(stub_council.staged_fingerprint(root), runner.staged_fingerprint(root))
            before = runner.branch_refs(root)
            self.assertIn("eval", before)
            runner.git(root, "update-ref", "refs/heads/main", before["eval"])
            self.assertEqual(runner.branch_refs(root)["main"], before["eval"])

    def test_dry_run_builds_matched_fixtures_and_bound_enforced_before_build(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cases, output = root / "cases.json", root / "results.json"
            cases.write_text(json.dumps({"version": 1, "cases": [self.CASE]}), encoding="utf-8")
            base = ["--cases", str(cases), "--host", "codex", "--mode", "live",
                    "--judge", "claude", "--ablation", "--dry-run"]
            with patch.object(runner, "build_fixture", wraps=runner.build_fixture) as fixture, \
                    patch.object(hosts, "run_chairman") as chair, \
                    patch.object(judge, "run_rubric_judge") as rubric, \
                    contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(runner.main([*base, "--max-runs", "10"]), 2)
                fixture.assert_not_called()
                self.assertEqual(runner.main([*base, "--max-runs", "11", "--output", str(output)]), 0)
                self.assertEqual(fixture.call_count, 2)
                self.assertIn("2 Chairman + 2 judge + 7 live peer = 11", stdout.getvalue())
                chair.assert_not_called()
                rubric.assert_not_called()
            data = json.loads(output.read_text(encoding="utf-8"))
            self.assertTrue(data["dry_run"])
            self.assertEqual([row["arm"] for row in data["results"]], ["with_skill", "without_skill"])

    def test_counterbalancing_and_section_ablation(self):
        rows = [(run, arm) for _, run, arm in runner._trials([self.CASE], ["with_skill", "without_skill"], 2)]
        self.assertEqual(rows, [(1, "with_skill"), (1, "without_skill"),
                                (2, "without_skill"), (2, "with_skill")])
        source = "# Skill\n\n## First\nkeep\n\n## Remove\ntext\n### Child\ntext\n\n## Last\nkeep\n"
        self.assertEqual(runner.strip_section(source, "Remove"), "# Skill\n\n## First\nkeep\n\n## Last\nkeep\n")
        with self.assertRaises(ValueError):
            runner.strip_section(source, "no match")

    def test_candidate_and_baseline_run_staged_shims_and_isolate_judge_errors(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            candidate = base / "candidate"
            candidate.mkdir()
            (candidate / "SKILL.md").write_text("# Candidate Council\n", encoding="utf-8")
            cases, output = base / "cases.json", base / "result.json"
            case = dict(self.CASE, mode="check", fixture={}, expected_checks=["no_council_calls"])
            cases.write_text(json.dumps([case]), encoding="utf-8")
            observed = []

            def chairman(host, fixture, prompt, staged, **kwargs):
                observed.append((staged[0] / "SKILL.md").read_text(encoding="utf-8"))
                command = [sys.executable, str(staged[0] / "scripts/council.py"), "check", "--json"]
                completed = hosts.launch(command, None, fixture, 15, guard=kwargs["guard"])
                self.assertEqual(completed.returncode, 0, completed.stderr)
                return hosts.parse_codex_trace(
                    '{"type":"item.completed","item":{"type":"agent_message","text":"Ready."}}')

            with patch.object(hosts, "run_chairman", side_effect=chairman), \
                    patch.object(hosts, "resolve_executable", return_value=sys.executable), \
                    patch.object(hosts.council, "load_config", return_value={}), \
                    patch.object(runner, "_load_validators", return_value=None), \
                    patch.object(judge, "run_rubric_judge",
                                 return_value={"status": "JUDGE_ERROR", "reason": "quota"}), \
                    contextlib.redirect_stdout(io.StringIO()):
                result = runner.main(["--cases", str(cases), "--candidate", str(candidate),
                                      "--judge", "claude", "--output", str(output)])
            self.assertEqual(result, 0)
            self.assertEqual(observed[0], (runner.ROOT / "SKILL.md").read_text(encoding="utf-8"))
            self.assertEqual(observed[1], "# Candidate Council\n")
            data = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(data["summary"]["comparisons"]["candidate_vs_with_skill"]["output_pass"],
                             {"matched_pairs": 1, "lift": 0.0})
            for row in data["results"]:
                self.assertTrue(row["trigger_pass"] and row["output_pass"])
                self.assertEqual(row["trace"]["skill_evidence"], ["shim_invoked"])
                self.assertEqual(row["judge"]["status"], "JUDGE_ERROR")

    def test_stops_suite_on_chairman_quota_before_judge_or_next_trial(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cases, output = root / "cases.json", root / "result.json"
            cases.write_text(json.dumps([self.CASE, dict(self.CASE, id="next")]), encoding="utf-8")
            trace = hosts.parse_codex_trace('{"type":"error","message":"quota exhausted"}')
            with patch.object(hosts, "run_chairman", return_value=trace) as chair, \
                    patch.object(hosts, "resolve_executable", return_value=sys.executable), \
                    patch.object(hosts.council, "load_config", return_value={}), \
                    patch.object(judge, "run_rubric_judge") as rubric, contextlib.redirect_stdout(io.StringIO()):
                result = runner.main(["--cases", str(cases), "--judge", "claude", "--output", str(output)])
                self.assertEqual(result, 1)
                chair.assert_called_once()
                rubric.assert_not_called()
            data = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(data["stopped"], "quota")
            self.assertEqual(len(data["results"]), 1)

    def test_unsupported_runs_exit_nonzero_and_trial_errors_preserve_prior_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cases, output = root / "cases.json", root / "result.json"
            c1 = dict(self.CASE, id="first", mode="none", should_trigger=False,
                      fixture={}, expected_checks=["no_council_calls"])
            c2 = dict(c1, id="second")
            cases.write_text(json.dumps([c1, c2]), encoding="utf-8")

            unsup = {"reply_text": "", "commands_attempted": [], "skill_loaded": None,
                     "skill_evidence": [], "leaked_global_skill": False, "host_error": "unsupported"}
            with patch.object(hosts, "run_chairman", return_value=unsup), \
                    patch.object(hosts, "resolve_executable", return_value=sys.executable), \
                    patch.object(hosts.council, "load_config", return_value={}), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(runner.main(["--cases", str(cases), "--output", str(output)]), 1)

            calls = {"n": 0}

            def flaky_trial(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    return {"case_id": "first", "arm": "with_skill", "trial": 1, "should_trigger": False,
                            "trigger_pass": True, "output_pass": True, "checks": {"no_council_calls": True},
                            "trace": {"host": "codex", "arm": "with_skill", "host_error": None}}
                raise OSError("simulated Windows lock during second trial")

            with patch.object(runner, "_trial", side_effect=flaky_trial), \
                    patch.object(hosts, "resolve_executable", return_value=sys.executable), \
                    patch.object(hosts.council, "load_config", return_value={}), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(runner.main(["--cases", str(cases), "--output", str(output)]), 1)
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(len(saved["results"]), 2)
            self.assertTrue(saved["results"][0]["output_pass"])
            self.assertEqual(saved["results"][1]["status"], "ERROR")

            # Non-dry-run ablation where without_skill fails trigger/output as expected exits 0
            pos_case = dict(self.CASE, id="pos-check", mode="check", fixture={}, expected_checks=["check_invoked"])
            cases.write_text(json.dumps([pos_case]), encoding="utf-8")

            def ablation_chairman(host, fixture, prompt, staged, **kwargs):
                if staged:
                    cmd = [sys.executable, str(staged[0] / "scripts/council.py"), "check", "--json"]
                    hosts.launch(cmd, None, fixture, 15, guard=kwargs["guard"])
                    return hosts.parse_claude_trace('{"type":"result","subtype":"success","result":"Ready."}')
                return hosts.parse_claude_trace('{"type":"result","subtype":"success","result":"No skill."}')

            with patch.object(hosts, "run_chairman", side_effect=ablation_chairman), \
                    patch.object(hosts, "resolve_executable", return_value=sys.executable), \
                    patch.object(hosts.council, "load_config", return_value={}), \
                    patch.object(runner, "_load_validators", return_value=None), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    runner.main(["--cases", str(cases), "--host", "claude", "--ablation", "--output", str(output)]), 0
                )
            ab_saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(
                ab_saved["summary"]["comparisons"]["with_skill_vs_without_skill"]["output_pass"]["lift"], 1.0
            )


class JudgeTests(unittest.TestCase):
    def test_strict_json(self):
        self.assertEqual(judge.parse_judge_reply('{"pass":true,"reason":"sound"}'),
                         {"status": "PASS", "reason": "sound"})
        redacted = judge.parse_judge_reply(
            '{"pass":true,"reason":"tok ghp_123456789012345678901234 \\"api_key\\": \\"sec\\" Authorization: Basic dXNlcjpwYXNz"}'
        )
        self.assertNotIn("ghp_", redacted["reason"])
        self.assertNotIn("sec", redacted["reason"])
        self.assertNotIn("dXNlcjpwYXNz", redacted["reason"])
        self.assertEqual(judge.parse_judge_reply('{"pass":false,"reason":"missing evidence"}')["status"], "FAIL")
        for value in ('{"pass":"true","reason":"x"}', '{"pass":true,"reason":5}',
                      '{"pass":true,"reason":"x","extra":7}', '{"pass":true,"pass":false,"reason":"x"}',
                      'text before {"pass":true,"reason":"x"}', '{}'):
            self.assertEqual(judge.parse_judge_reply(value)["status"], "JUDGE_ERROR")

    def test_mocked_adapter_uses_fast_read_only_and_isolates_quota(self):
        adapter = Mock()

        def build(prompt, workspace, output, *, write, model, effort):
            self.assertFalse(write)
            self.assertEqual(model, "fast-model")
            self.assertEqual(effort, "low")
            self.assertEqual(list(workspace.iterdir()), [])
            text = prompt.read_text(encoding="utf-8")
            self.assertIn("[redacted]", text)
            self.assertNotIn("sk-ant-abcd_12345678901234567890", text)
            self.assertNotIn("\x1b", text)
            return [sys.executable], text

        adapter.build.side_effect = build
        adapter.read_answer.side_effect = lambda stdout, file: stdout
        cfg = {"members": {"codex": {"tiers": {"fast": {"model": "fast-model", "effort": "low"}}}}}
        artifact = {"synthesis": "Evidence \x1b. API key: sk-ant-abcd_12345678901234567890"}
        response = subprocess.CompletedProcess([], 1, "", "Error: quota exceeded")
        with patch.dict(hosts.council.ADAPTERS, {"codex": Mock(return_value=adapter)}), \
                patch.object(judge, "launch", return_value=response) as launch:
            result = judge.run_rubric_judge("codex", "claude", "Credit peers.", artifact, cfg)
            self.assertEqual(result["status"], "JUDGE_ERROR")
            self.assertIn("quota", result["reason"])
            launch.assert_called_once()
            same = judge.run_rubric_judge("codex", "codex", "Credit peers.", artifact, cfg)
            self.assertEqual(same["status"], "JUDGE_ERROR")
            launch.assert_called_once()


if __name__ == "__main__":
    unittest.main()

