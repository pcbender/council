"""Restricted chair policy and CLI tests."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import pi_chair_tools as tools


class PiChairToolsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="Council Pi Tools ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.wt = self.root / ".council" / "worktrees" / "one"
        self.wt.mkdir(parents=True)
        self.run_dir = self.root / ".council" / "runs" / "sample"
        self.run_dir.mkdir(parents=True)
        self.stub = patch.object(tools, "checkout", return_value=self.root)
        self.stub.start()
        self.addCleanup(self.stub.stop)
        env = patch.dict(os.environ, {"COUNCIL_PYTHON": sys.executable, "COUNCIL_SCRIPT": str(SCRIPTS / "council.py")})
        env.start()
        self.addCleanup(env.stop)

    def request(self, tool, mode="check", confirmed=False, **params):
        if confirmed is True:
            confirmed = self.request(tool, **params)["reason"]
        return tools.handle(mode, tool, {"cwd": str(self.root), "params": params, "confirmed": confirmed})

    def decision(self, expected, tool, **params):
        response = self.request(tool, **params)
        self.assertEqual(response["decision"], expected, response)
        return response["reason"]

    def git_query(self, cwd, *args, **_kwargs):
        if args[:2] == ("worktree", "list"):
            return f"worktree {self.wt.as_posix()}\0HEAD 0123\0branch refs/heads/council/example\0\0"
        if args[:2] == ("symbolic-ref", "--quiet"):
            return "refs/heads/council/integration\n" if cwd == self.root else "refs/heads/council/example\n"
        return ""

    def fixture_git(self, *args, cwd=None, data=None):
        return subprocess.run(
            [tools.executable("git"), "-c", "user.name=Pi test", "-c", "user.email=pi@example.test", *args],
            cwd=cwd or self.root, input=data, check=True, capture_output=True, env=tools.git_env()).stdout.strip()

    def fixture_commit(self, contents, subject, *parents):
        entries = []
        for name, content in contents.items():
            blob = self.fixture_git("hash-object", "-w", "--stdin", data=content.encode("utf-8"))
            entries.append(b"100644 blob " + blob + b"\t" + name.encode("utf-8") + b"\0")
        tree = self.fixture_git("mktree", "-z", data=b"".join(entries)).decode("ascii")
        parent_args = [item for parent in parents for item in ("-p", parent)]
        return self.fixture_git("commit-tree", tree, *parent_args, "-m", subject).decode("ascii")

    def test_council_exact_flags_and_output_paths(self):
        with patch.object(tools, "audit_git"):
            self.decision("allow", "council", args=["check", "--json"])
            self.decision("allow", "council", args=["chair", "status", "--dir", str(self.run_dir)])
            self.decision("ask", "council", args=["check", "--clear-cooldown=all"])
            for flag in sorted(tools.CONSENT):
                value = ["value"] if flag in tools.COUNCIL_VALUES else []
                self.decision("ask", "council", args=["check", flag, *value])
            for command in (["install"], ["update"], ["uninstall"], ["build-release"], ["chair", "launch"],
                            *(["chair", action] for action in tools.TRANSFERS), ["check", "--ignore-a"]):
                with self.subTest(command=command):
                    self.decision("deny", "council", args=command)
            self.decision("deny", "council", args=["gate", "--dir", "."])
            self.decision("deny", "council", args=["ask", "--workspace", "../"])
            self.decision("deny", "council", args=["chair", "checkpoint", "--chairman=codex"])
            with patch.object(tools, "process_result", return_value=tools.result("done")) as run:
                args = ["check", "--clear-cooldown=all"]
                self.assertFalse(self.request("council", "run", args=args)["ok"])
                run.assert_not_called()
                self.assertTrue(self.request("council", "run", confirmed=True, args=args)["ok"])
                argv, cwd, timeout, env = run.call_args.args
                self.assertEqual(argv, [sys.executable, "-I", "-X", "utf8", str(SCRIPTS / "council.py"), *args])
                self.assertEqual((cwd, timeout), (self.root, 3600))
                self.assertEqual(env["COUNCIL_PI_RESTRICTED"], "1")

    def test_git_allowlisted_argv_and_environment(self):
        safe = (["status", "--short"], ["diff", "--stat"], ["log", "-2"], ["show", "HEAD"],
                ["rev-parse", "--show-toplevel"], ["ls-files", "--others"], ["merge-base", "HEAD", "HEAD~1"],
                ["branch"], ["branch", "-a"], ["branch", "-v"], ["branch", "--list"],
                ["branch", "--show-current"], ["worktree", "list"])
        denied = (["-c", "core.pager=none", "status"], ["--exec-path"], ["status", "--output=where"],
                  ["diff", "-o", "file"], ["log", "-oFile"], ["show", "--output", "file"],
                  ["diff", "--ext-diff"], ["log", "--textconv"], ["rev-parse", "--git-dir"],
                  ["status", "--work-tree=elsewhere"], ["diff", "--no-index", "a", "b"],
                  ["show", "HEAD:.env"], ["branch", "new"], ["worktree", "remove", "a"],
                  ["diff", "--", "../outside"], ["diff", "--", ":(glob)**"], ["rev-parse", "--parseopt"],
                  ["show", "--pretty=format:%G?"], ["log", "--format", "%GS"],
                  ["log", "--pretty=format:%+G?"],
                  ["-C", "elsewhere", "status"])
        with patch.object(tools, "git_query", side_effect=self.git_query), patch.object(tools, "audit_git"):
            for expected, commands in (("allow", safe), ("deny", denied)):
                for argv in commands:
                    with self.subTest(argv=argv):
                        self.decision(expected, "git", args=argv)
            with patch.object(tools, "executable", return_value="git"), \
                 patch.object(tools, "process_result", return_value=tools.result("done")) as run, \
                 patch.object(tools, "git_settings", return_value=[]), \
                 patch.dict(os.environ, {"GIT_EXTERNAL_DIFF": "unset me", "GIT_DIR": "unset me",
                                         "PATH": os.pathsep.join((str(self.root), "relative", ".", ""))}):
                self.assertTrue(self.request("git", "run", args=["show", "HEAD"])["ok"])
                argv, _, _, env = run.call_args.args
                self.assertIn("--no-ext-diff", argv)
                self.assertIn("--no-textconv", argv)
                self.assertEqual(env["GIT_PAGER"], "cat")
                self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
                self.assertNotIn("GIT_EXTERNAL_DIFF", env)
                self.assertNotIn("GIT_DIR", env)
                self.assertEqual(env["PATH"], str(self.root))

    def test_git_config_audit(self):
        for key in ("filter.custom.process", "merge.custom.driver", "include.path",
                    "branch.council/integration.mergeoptions", "core.worktree", "pretty.hidden"):
            with self.subTest(key=key), patch.object(tools, "git_query", return_value=f"{key}\nvalue\0"):
                self.decision("deny", "git", args=["status"])
        with patch.object(tools, "git_query", return_value="core.fsmonitor\ntrue\0"):
            self.decision("allow", "git", args=["status"])

    def test_commit_merge_and_tests(self):
        with patch.object(tools, "git_query", side_effect=self.git_query), patch.object(tools, "audit_git"), \
             patch.object(tools.policy_gate, "commit_gate", return_value=None) as gate:
            self.decision("allow", "git_commit", worktree=str(self.wt), message="changes")
            self.decision("deny", "git_commit", worktree=str(self.root), message="changes")
            self.decision("deny", "git_commit", worktree=str(self.wt), message="")
            gate.return_value = ("ask", "Run this in your terminal.")
            self.decision("deny", "git_commit", worktree=str(self.wt), message="changes")
            gate.return_value = None
            self.decision("ask", "git_merge", branch="council/example")
            self.decision("deny", "git_merge", branch="refs/heads/council/example")
            self.decision("deny", "git_merge", branch="main")
            command = "python -B -V"
            self.assertIn(command, self.decision("ask", "run_tests", worktree=str(self.wt), command=command))
            self.decision("deny", "run_tests", worktree=str(self.root), command=command)
            with patch.object(tools, "git_command", side_effect=lambda a, **_: a), \
                 patch.object(tools, "process_result", return_value=tools.result("done")) as run:
                self.request("git_commit", "run", worktree=str(self.wt), message="-a")
                self.assertEqual(run.call_args.args[:2], (["commit", "-m", "-a"], self.wt))
                self.assertFalse(self.request("git_merge", "run", branch="council/example")["ok"])
                self.assertTrue(self.request("git_merge", "run", confirmed=True, branch="council/example")["ok"])
                self.assertEqual(run.call_args.args[:2],
                                 (["merge", "--no-ff", "--no-edit", "-m", "Merge council/example",
                                   "refs/heads/council/example"], self.root))
                original = self.decision("ask", "git_merge", branch="council/example")
                run.reset_mock()
                with patch.object(tools, "git_query", side_effect=["refs/heads/other\n", "new-tip\n"]):
                    self.assertFalse(self.request("git_merge", "run", confirmed=original,
                                                  branch="council/example")["ok"])
                    run.assert_not_called()
            with patch.object(tools, "run_process", return_value=(0, b"ok", False)) as run:
                command += " && echo literal"
                self.assertFalse(self.request("run_tests", "run", worktree=str(self.wt), command=command)["ok"])
                run.assert_not_called()
                self.assertTrue(self.request("run_tests", "run", confirmed=True, worktree=str(self.wt),
                                             command=command)["ok"])
                argv, cwd, timeout, _ = run.call_args.args
                self.assertEqual(argv[1:], ["-B", "-V", "&&", "echo", "literal"])
                self.assertEqual((cwd, timeout), (self.wt, 1800))
        for branch in ("main", "master", "Main", None):
            with self.subTest(branch=branch):
                state = (patch.object(tools, "git_query", return_value=f"refs/heads/{branch}\n") if branch else
                         patch.object(tools, "git_query", side_effect=tools.Refused("Detached HEAD")))
                with state:
                    self.decision("deny", "git_merge", branch="council/example")

    def test_git_log_preserves_merges_and_filters_secret_diffs(self):
        self.stub.stop()
        self.fixture_git("init", "--quiet", "--initial-branch=integration")
        initial = self.fixture_commit({"visible.md": "base\n"}, "base")
        left = self.fixture_commit({"visible.md": "left\n"}, "left", initial)
        right_files = {"other.md": "right\n", ".env": "secret marker\n"}
        right = self.fixture_commit({"visible.md": "base\n", **right_files}, "right", initial)
        head = self.fixture_commit({"visible.md": "left\n", **right_files}, "merge child", left, right)
        self.fixture_git("update-ref", "HEAD", head)

        output = self.request("git", "run", args=["log", "--oneline", "-1"])
        self.assertTrue(output["ok"], output)
        self.assertEqual(output["text"].splitlines()[0].split(maxsplit=1)[1], "merge child")
        for option in ("-p", "--patch", "--stat", "--name-only", "--name-status", "--numstat",
                       "--shortstat", "-U0", "--unified=1"):
            with self.subTest(option=option):
                argv = tools.validated_git_args(self.root, self.root, "log", ["--oneline", option])
                self.assertIn("--full-history", argv)
                self.assertIn("--sparse", argv)
                self.assertIn(tools.SECRET_PATHSPECS[0], argv)
        for options in (["-p"], ["--name-only"]):
            output = self.request("git", "run", args=["log", "--oneline", *options])
            self.assertTrue(output["ok"], output)
            self.assertTrue(output["text"].splitlines()[0].endswith("merge child"), output)
            self.assertNotIn(".env", output["text"])
            self.assertNotIn("secret marker", output["text"])
            if options == ["-p"]:
                self.assertIn("+left", output["text"])
        self.assertNotIn("--", tools.validated_git_args(self.root, self.root, "log", ["--oneline", "-1"]))

        for options in ([], ["-p"]):
            with self.subTest(options=options):
                args = ["log", "--oneline", *options, "--", "visible.md"]
                expected = self.fixture_git(*args).decode("utf-8").splitlines()
                output = self.request("git", "run", args=args)
                self.assertTrue(output["ok"], output)
                self.assertEqual(output["text"].splitlines(), expected)
                if not options:
                    self.assertEqual([line.split(maxsplit=1)[1] for line in expected], ["left", "base"])

    def test_git_commit_uses_current_gate_approval(self):
        self.stub.stop()
        self.fixture_git("init", "--quiet", "--initial-branch=integration")
        head = self.fixture_commit({"base.md": "base\n"}, "base")
        self.fixture_git("update-ref", "HEAD", head)
        self.fixture_git("update-ref", "refs/heads/council/example", head)
        self.fixture_git("worktree", "add", "--no-checkout", str(self.wt), "council/example")
        self.fixture_git("read-tree", "HEAD", cwd=self.wt)
        staged = self.fixture_git("hash-object", "-w", "--stdin", cwd=self.wt, data=b"reviewed\n")
        self.fixture_git("update-index", "--add", "--cacheinfo", "100644", staged.decode(), "café.md", cwd=self.wt)
        params = {"worktree": str(self.wt), "message": "commit reviewed stage"}

        self.decision("allow", "git_commit", **params)
        marker = self.root / ".council" / "enforce-commit-gate"
        marker.touch()
        self.assertIn("no passing council review", self.decision("deny", "git_commit", **params))
        with patch.object(tools, "process_result") as run:
            self.assertFalse(self.request("git_commit", "run", **params)["ok"])
            run.assert_not_called()

        stamp = self.wt / ".council" / "approved.json"
        stamp.parent.mkdir()
        fingerprint = tools.policy_gate.staged_fingerprint(self.wt)
        stamp.write_text(json.dumps({"staged_fingerprint": fingerprint}), encoding="utf-8")
        self.decision("allow", "git_commit", **params)
        with patch.object(tools, "process_result", return_value=tools.result("committed")) as run:
            self.assertTrue(self.request("git_commit", "run", **params)["ok"])
            self.assertEqual(run.call_args.args[0][-3:], ["commit", "-m", params["message"]])
        self.fixture_git("update-index", "--force-remove", "café.md", cwd=self.wt)
        self.assertIn("differs from what the council approved", self.decision("deny", "git_commit", **params))

    def test_only_safe_git_preferences_pass_through(self):
        self.fixture_git("init", "--quiet")
        self.fixture_git("config", "--local", "safe.directory", "/pi-local-config")
        home = self.root / "home"
        xdg = home / "xdg"
        global_file = xdg / "git" / "config"
        global_file.parent.mkdir(parents=True)
        included = home / "included"
        included.write_text("[safe]\n  directory = /pi-ignored-include\n", encoding="utf-8")
        global_file.write_text("[core]\n  eol = lf\n  autocrlf = false\n[include]\n  path = ~/included\n",
                               encoding="utf-8")
        (home / ".gitconfig").write_text(
            "[core]\n  autocrlf = input\n  safecrlf = warn\n  longpaths\n  symlinks = false\n"
            "[safe]\n  directory = /safe/one\n  directory = /safe/two\n"
            "[diff]\n  external = unexpected\n[pretty]\n  format = %G?\n[user]\n  name = Local User\n",
            encoding="utf-8")
        with patch.dict(os.environ, {"HOME": str(home), "XDG_CONFIG_HOME": str(xdg),
                                     "GIT_CONFIG_GLOBAL": str(included)}):
            safe = tools.git_command(["status"])
            for value in ("core.eol=lf", "core.autocrlf=false", "core.autocrlf=input", "core.safecrlf=warn",
                          "core.longpaths=true", "core.symlinks=false", "safe.directory=/safe/one",
                          "safe.directory=/safe/two"):
                self.assertIn(value, safe)
            self.assertLess(safe.index("core.autocrlf=false"), safe.index("core.autocrlf=input"))
            self.assertNotIn("diff.external=unexpected", safe)
            self.assertNotIn("pretty.format=%G?", safe)
            self.assertNotIn("safe.directory=/pi-ignored-include", safe)
            self.assertNotIn("safe.directory=/pi-local-config", safe)
            self.assertNotIn("user.name=Local User", safe)
            self.assertEqual(tools.git_env()["GIT_CONFIG_GLOBAL"], os.devnull)
            self.assertIn("user.name=Local User", tools.git_command(["commit"], identity=True))

    def test_paths_secrets_and_revalidation(self):
        file = self.run_dir / "notes.md"
        file.write_text("one\ncafé\nthree\n", encoding="utf-8", newline="\n")
        self.decision("allow", "read_file", path=f"@{file}")
        self.assertEqual(self.request("read_file", "run", path=str(file), offset=1, limit=2)["text"], "café\nthree\n")
        self.decision("allow", "list_files")
        self.decision("deny", "list_files", path=str(file))
        self.decision("allow", "write_file", path=".council/runs/new/report.md", content="café")
        self.assertTrue(self.request("write_file", "run", path=".council/runs/new/report.md", content="café")["ok"])
        self.assertEqual((self.root / ".council/runs/new/report.md").read_text(encoding="utf-8"), "café")
        for raw in ("../outside", "@../outside", ".git/config", ".GIT/config", "C:drive-relative",
                    "\\\\?\\C:\\Windows\\system.ini", "\\\\server\\share\\one", "/c/Windows/system.ini",
                    "notes.md:stream", "NUL.md", "notes.md.", ".pi/auth.json", ".pi/mcp-auth.json", ".env"):
            with self.subTest(raw=raw):
                self.decision("deny", "read_file", path=raw)
        for name in ("chair.json", "chair.lock", "gate.json", "approved.json", "x.verdict.json", "x.task.json",
                     "x.meta.json", "x.oplock", "../notes.md", "notes.md."):
            self.decision("deny", "write_file", path=str(self.run_dir / name) if name != "../notes.md" else
                          ".council/runs/../notes.md", content="forged")
        self.decision("deny", "write_file", path="notes.md", content="outside")
        self.decision("allow", "read_file", path=str(file))
        file.unlink()
        self.assertFalse(self.request("read_file", "run", path=str(file))["ok"])
        self.decision("deny", "read_file", path="somewhere", limit=True)
        with patch.object(tools, "prepare", side_effect=RuntimeError("bug")):
            self.decision("deny", "list_files")
            self.assertFalse(self.request("list_files", "run")["ok"])

    def test_links_are_refused(self):
        target = self.run_dir / "target.md"
        target.write_text("untouched", encoding="utf-8")
        alias = self.run_dir / "alias.md"
        try:
            alias.symlink_to(target)
        except OSError as exc:
            self.skipTest(f"OS refused links: {exc}")
        self.decision("deny", "write_file", path=str(alias), content="unsafe")
        self.decision("deny", "read_file", path=str(alias))
        self.assertEqual(target.read_text(encoding="utf-8"), "untouched")
        directory_alias = self.root / "alias"
        directory_alias.symlink_to(self.run_dir, target_is_directory=True)
        self.decision("deny", "list_files", path=str(directory_alias))
        self.decision("deny", "read_file", path=str(directory_alias / target.name))

    def test_hardlinks_are_refused(self):
        target = self.run_dir / "target.md"
        target.write_text("untouched", encoding="utf-8")
        alias = self.run_dir / "alias.md"
        try:
            os.link(target, alias)
        except OSError as exc:
            self.skipTest(f"OS refused hardlinks: {exc}")
        self.decision("deny", "read_file", path=str(alias))
        self.decision("deny", "write_file", path=str(alias), content="unsafe")

    @unittest.skipUnless(os.name == "nt", "Junctions are Windows-specific")
    def test_junction_and_case(self):
        import _winapi

        target = self.run_dir / "Case.md"
        target.write_text("case", encoding="utf-8")
        self.assertEqual(self.request("read_file", "run", path=str(target.with_name("CASE.md")))["text"], "case")
        alias = self.run_dir / "junction"
        try:
            _winapi.CreateJunction(str(self.run_dir), str(alias))
        except (AttributeError, OSError) as exc:
            self.skipTest(f"OS refused junctions: {exc}")
        self.addCleanup(alias.rmdir)
        self.decision("deny", "list_files", path=str(alias))
        self.decision("deny", "read_file", path=str(alias / target.name))
        self.decision("deny", "write_file", path=str(alias / target.name), content="unsafe")

    def test_output_caps_and_binary(self):
        file = self.run_dir / "large.md"
        file.write_bytes(b"x" * (tools.BYTE_CAP + 1))
        output = self.request("read_file", "run", path=str(file))["text"]
        self.assertEqual(output, "x" * tools.BYTE_CAP + "\n[Line clipped. Next offset: 1]")
        file.write_bytes(b"line\n" * (tools.LINE_CAP + 1))
        self.assertEqual(self.request("read_file", "run", path=str(file))["text"].count("line"), tools.LINE_CAP)
        file.write_bytes(b"\0binary")
        self.decision("deny", "read_file", path=str(file))
        self.assertFalse(self.request("read_file", "run", path=str(file))["ok"])
        with patch.object(tools, "LINE_CAP", 2):
            for index in range(3):
                (self.run_dir / f"{index}.md").touch()
            result = self.request("list_files", "run", path=str(self.run_dir))
            self.assertEqual(len(result["text"].splitlines()), 3)
            self.assertIn("[Output truncated]", result["text"])
        cmd = [sys.executable, "-B", "-c", "print('x' * 400000)"]
        result = tools.process_result(cmd, self.root, 10)
        self.assertEqual(result["text"], "x" * tools.BYTE_CAP + "\n[Output truncated]")

    def test_read_file_pages_past_initial_byte_cap(self):
        file = self.run_dir / "paged.md"
        line = "café " * 200 + "\r\n"
        file.write_bytes((line * 500 + "last line\n").encode("utf-8"))
        first = self.request("read_file", "run", path=str(file))["text"]
        page_size = tools.BYTE_CAP // len(line.encode("utf-8"))
        self.assertEqual(first, line * page_size + f"\n[Output truncated. Next offset: {page_size}]")
        self.assertEqual(self.request("read_file", "run", path=str(file), offset=500)["text"], "last line\n")
        self.assertEqual(self.request("read_file", "run", path=str(file), offset=501)["text"], "")
        self.assertEqual(self.request("read_file", "run", path=str(file), offset=500, limit=1)["text"], "last line\n")
        with patch.object(tools, "SCAN_CAP", 4096):
            self.assertIn("scan limit", self.decision("deny", "read_file", path=str(file), offset=5))
        file.write_bytes(b"line\n" * (tools.LINE_CAP + 1))
        page = self.request("read_file", "run", path=str(file))["text"]
        self.assertIn(f"Next offset: {tools.LINE_CAP}", page)
        self.assertEqual(self.request("read_file", "run", path=str(file), offset=tools.LINE_CAP)["text"], "line\n")

    def process_tree_fixture(self, *, parent_exits):
        started = self.root / "started"
        release = self.root / "release"
        leaked = self.root / "leaked"
        grandchild = (
            "import sys, time\nfrom pathlib import Path\n"
            "started, release, leaked = map(Path, sys.argv[1:])\n"
            "started.touch()\n"
            "for _ in range(200):\n"
            "    if release.exists():\n"
            "        leaked.touch(); break\n"
            "    time.sleep(0.05)\n"
        )
        args = [sys.executable, "-I", "-c", grandchild, str(started), str(release), str(leaked)]
        script = f"import subprocess\nchild = subprocess.Popen({args!r})\n"
        if not parent_exits:
            script += "child.wait()\n"
        return script, started, release, leaked

    def test_timeout_reaps_grandchild_after_parent_exits(self):
        script, started, release, leaked = self.process_tree_fixture(parent_exits=True)
        with self.assertRaises(subprocess.TimeoutExpired):
            tools.run_process([sys.executable, "-I", "-c", script], self.root, 2)
        self.assertTrue(started.exists())
        release.touch()
        time.sleep(0.25)
        self.assertFalse(leaked.exists())

    def test_cancelling_cli_reaps_council_grandchild(self):
        self.fixture_git("init", "--quiet")
        script, started, release, leaked = self.process_tree_fixture(parent_exits=False)
        fake_council = self.root / "fake_council.py"
        fake_council.write_text(script, encoding="utf-8")
        argv = [sys.executable, "-I", "-X", "utf8", str(SCRIPTS / "pi_chair_tools.py"), "run", "council"]
        env = dict(tools.git_env(), COUNCIL_PI_CANCEL_PIPE="1", COUNCIL_SCRIPT=str(fake_council))
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=env, cwd=self.root) as proc:
            payload = {"cwd": str(self.root), "params": {"args": ["check"]}}
            proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            proc.stdin.flush()
            try:
                deadline = time.monotonic() + 10
                while not started.exists() and proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(started.exists())
            finally:
                proc.stdin.close()
                proc.stdin = None
                stdout, stderr = proc.communicate(timeout=10)
        result = json.loads(stdout)
        self.assertEqual(proc.returncode, 0, stderr)
        self.assertFalse(result["ok"], result)
        self.assertIn("cancelled", result["text"])
        release.touch()
        time.sleep(0.25)
        self.assertFalse(leaked.exists())

    def test_real_cli_utf8_and_git_status(self):
        subprocess.run(["git", "init", "--quiet", str(self.root)], check=True, capture_output=True)
        payload = {"cwd": str(self.root), "params": {"path": "@café.md"}}
        (self.root / "café.md").write_text("café!", encoding="utf-8")
        cli = [sys.executable, "-I", "-X", "utf8", str(SCRIPTS / "pi_chair_tools.py")]
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}

        def call(mode, name, request):
            return subprocess.run([*cli, mode, name], input=request, capture_output=True, env=env, check=True).stdout

        response = call("run", "read_file", json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        self.assertEqual(json.loads(response), {"ok": True, "text": "café!"})
        response = call("check", "read_file", b"\xff")
        self.assertEqual(json.loads(response)["decision"], "deny")
        payload["params"] = {"args": ["status", "--short"]}
        response = json.loads(call("run", "git", json.dumps(payload).encode("utf-8")))
        self.assertTrue(response["ok"], response)
        self.assertIn("café.md", response["text"])
        payload["params"] = {"args": ["diff", "--stat"]}
        response = json.loads(call("run", "git", json.dumps(payload).encode("utf-8")))
        self.assertTrue(response["ok"], response)
        payload["params"] = {"args": ["-C", str(self.wt), "rev-parse", "--show-toplevel"]}
        response = json.loads(call("run", "git", json.dumps(payload).encode("utf-8")))
        self.assertTrue(response["ok"], response)
        self.assertEqual(Path(response["text"].strip()).resolve(), self.root)
        payload["params"] = {"args": ["chair", "--help"]}
        response = json.loads(call("run", "council", json.dumps(payload).encode("utf-8")))
        self.assertTrue(response["ok"], response)
        self.assertIn("usage:", response["text"])


if __name__ == "__main__":
    unittest.main()
