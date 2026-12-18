"""Tests for the delegation-of-authority hook. Run: python -m unittest discover -s tests"""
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import policy_gate  # noqa: E402
import council  # noqa: E402


def sh(cwd, *args):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


class PolicyGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        sh(self.repo, "git", "init", "-q", "-b", "main")
        sh(self.repo, "git", "config", "user.email", "t@t")
        sh(self.repo, "git", "config", "user.name", "t")
        (self.repo / "a.txt").write_text("a\n")
        sh(self.repo, "git", "add", ".")
        sh(self.repo, "git", "commit", "-qm", "init")
        sh(self.repo, "git", "checkout", "-q", "-b", "claude/work")

    def tearDown(self):
        self.tmp.cleanup()

    def bash(self, command):
        hit = self.shell(command)
        return hit[0] if hit else "allow"

    def shell(self, command, tool="Bash"):
        return policy_gate.evaluate({"tool_name": tool, "cwd": str(self.repo),
                                     "tool_input": {"command": command}})

    def edit(self, path):
        hit = policy_gate.evaluate({"tool_name": "Edit", "cwd": str(self.repo),
                                    "tool_input": {"file_path": path}})
        return hit[0] if hit else "allow"

    def test_chair_takeover_asks_for_the_same_confirmation_as_other_transfers(self):
        expected = self.shell("python scripts/council.py chair offer --user-confirmed")
        self.assertEqual(expected[0], "ask")
        self.assertEqual(self.shell("python scripts/council.py chair takeover --user-confirmed"), expected)

    def test_session_owner_commands_ask_and_chair_or_status_allow(self):
        owner_actions = ("start", "supervise", "pause", "unpause", "cancel",
                         "prefer", "retry", "grant", "revoke", "answer", "release")
        for action in owner_actions:
            for cmd in (
                f"python scripts/council.py session {action} --dir .council/sessions/s1 --user-confirmed",
                f'py -3 "path with spaces/council.py" session {action} --dir .council/sessions/s1',
                f'"~/.council/app/scripts/council.py" session {action}',
            ):
                with self.subTest(action=action, cmd=cmd):
                    hit = self.shell(cmd)
                    self.assertIsNotNone(hit)
                    self.assertEqual(hit[0], "ask")
            with self.subTest(action=action, tool="PowerShell"):
                hit = self.shell(f'python scripts/council.py session {action} --dir .council/sessions/s1', "PowerShell")
                self.assertIsNotNone(hit)
                self.assertEqual(hit[0], "ask")

        allowed_actions = (
            "status", "ack", "renew", "checkpoint", "record", "add-task", "finish-task",
            "reconcile", "request", "use-action", "withdraw-action", "complete",
        )
        for action in allowed_actions:
            with self.subTest(allowed_action=action):
                self.assertEqual(self.bash(f"python scripts/council.py session {action} --dir .council/sessions/s1"),
                                 "allow")
                self.assertIsNone(self.shell(f"python scripts/council.py session {action} --dir .council/sessions/s1",
                                             "PowerShell"))

        # The hook does not recognize grants yet: pushing to main still asks even with a session grant present.
        session_dir = self.repo / ".council" / "sessions" / "s1"
        session_dir.mkdir(parents=True)
        (session_dir / "session.json").write_text(json.dumps({
            "grants": {"g1": {"actions": ["push"], "tasks": ["t1"], "limits": {"branch": "main"}, "revoked": False}},
        }), encoding="utf-8")
        self.assertEqual(self.bash("git push origin main"), "ask")

    def test_council_subcommand_spellings_module_options_quotes_and_stop_parsing(self):
        owner_actions = ("start", "supervise", "pause", "unpause", "cancel",
                         "prefer", "retry", "grant", "revoke", "answer", "release")
        chair_actions = ("handoff", "offer", "accept", "cancel", "takeover")
        install_actions = ("install", "update", "uninstall")

        bash_prefixes = (
            "python -m council",
            "python -B -u -m council",
            "python -Bm council",
            "python -mcouncil",
            "python -m scripts.council",
            "py -3 -m council",
            "py -3.12-arm64 -m council",
            "python -B -u council.py",
            "python -W ignore -X utf8 scripts/council.py",
            'python -B -u "scripts/council.py"',
            'python -m "council"',
            '"py" "-3" "-m" "council"',
            "py exec scripts/council.py",
            "py exec -3.14 -m council",
            "pymanager exec scripts/council.py",
            "python -- scripts/council.py",
        )
        ps_prefixes = (
            "python -m council",
            "py -3 -m council",
            "python -B -u council.py",
            "python scripts/council.py --%",
            "python --% scripts/council.py",
            "python -B --% -m council",
            "python -m council --%",
            '& "python.exe" -B --% "scripts/council.py"',
        )

        for action in owner_actions:
            for prefix in bash_prefixes:
                cmd = f"{prefix} session {action} --dir .council/sessions/s1 --user-confirmed"
                with self.subTest(tool="Bash", action=action, cmd=cmd):
                    hit = self.shell(cmd, "Bash")
                    self.assertIsNotNone(hit)
                    self.assertEqual(hit[0], "ask")
            for cmd in (
                f'python -B -u "scripts/council.py" "session" "{action}" --dir .council/sessions/s1',
                f'python -m "council" \'session\' \'{action}\' --dir .council/sessions/s1',
            ):
                with self.subTest(tool="Bash", quoted=True, action=action, cmd=cmd):
                    hit = self.shell(cmd, "Bash")
                    self.assertIsNotNone(hit)
                    self.assertEqual(hit[0], "ask")
            for prefix in ps_prefixes:
                cmd = f"{prefix} session {action} --dir .council/sessions/s1 --user-confirmed"
                with self.subTest(tool="PowerShell", action=action, cmd=cmd):
                    hit = self.shell(cmd, "PowerShell")
                    self.assertIsNotNone(hit)
                    self.assertEqual(hit[0], "ask")
            for cmd in (
                f"python scripts/council.py session --% {action} --dir .council/sessions/s1",
                f'python scripts/council.py --% "session" "{action}" --dir .council/sessions/s1',
            ):
                with self.subTest(tool="PowerShell", split_stop=True, action=action, cmd=cmd):
                    hit = self.shell(cmd, "PowerShell")
                    self.assertIsNotNone(hit)
                    self.assertEqual(hit[0], "ask")

        for action in chair_actions:
            for tool, cmd in (
                ("Bash", f"python -m council chair {action} --user-confirmed"),
                ("Bash", f"py -3 -m council chair {action} --user-confirmed"),
                ("Bash", f"python -B -u council.py chair {action} --user-confirmed"),
                ("Bash", f'python -m "council" "chair" "{action}"'),
                ("Bash", f"py exec scripts/council.py chair {action} --user-confirmed"),
                ("PowerShell", f"python scripts/council.py --% chair {action} --user-confirmed"),
                ("PowerShell", f"python -m council --% chair {action} --user-confirmed"),
            ):
                with self.subTest(group="chair", tool=tool, action=action, cmd=cmd):
                    hit = self.shell(cmd, tool)
                    self.assertIsNotNone(hit)
                    self.assertEqual(hit[0], "ask")

        for action in install_actions:
            for tool, cmd in (
                ("Bash", f"python -m council {action}"),
                ("Bash", f"py -3 -m council {action}"),
                ("Bash", f"python -B -u council.py {action}"),
                ("Bash", f'python -m "council" "{action}"'),
                ("Bash", f"py exec scripts/council.py {action}"),
                ("PowerShell", f"python scripts/council.py --% {action}"),
                ("PowerShell", f"python --% scripts/council.py {action}"),
                ("PowerShell", f"python -m council --% {action}"),
            ):
                with self.subTest(group="install", tool=tool, action=action, cmd=cmd):
                    hit = self.shell(cmd, tool)
                    self.assertIsNotNone(hit)
                    self.assertEqual(hit[0], "ask")

        # Allow cases: session status and chair's own session commands remain prompt-free across spellings.
        allowed_session = (
            "status", "ack", "renew", "checkpoint", "record", "add-task", "finish-task",
            "reconcile", "request", "use-action", "withdraw-action", "complete",
        )
        for action in allowed_session:
            for tool, cmd in (
                ("Bash", f"python -m council session {action} --dir .council/sessions/s1"),
                ("Bash", f"py -3 -m council session {action} --dir .council/sessions/s1"),
                ("Bash", f"python -B -u council.py session {action} --dir .council/sessions/s1"),
                ("Bash", f"py exec scripts/council.py session {action} --dir .council/sessions/s1"),
                ("PowerShell", f"python scripts/council.py --% session {action} --dir .council/sessions/s1"),
                ("PowerShell", f"python -m council --% session {action} --dir .council/sessions/s1"),
            ):
                with self.subTest(allowed=action, tool=tool, cmd=cmd):
                    self.assertIsNone(self.shell(cmd, tool))

        # A credential path stays denied. The approval prompt for the Council command must not replace that.
        for command in ("session supervise --dir s1 --agents {} --user-confirmed", "chair takeover --notes {}",
                        "install --target {}"):
            for tool in ("Bash", "PowerShell"):
                cmd = "python scripts/council.py " + command
                with self.subTest(tool=tool, credentials=command):
                    self.assertEqual(self.shell(cmd.format(".codex/auth.json"), tool)[0], "deny")
                    self.assertEqual(self.shell(cmd.format("agents.json"), tool)[0], "ask")

        # Benign arguments mentioning owner words do not trigger a false positive.
        self.assertIsNone(self.shell(
            'python -m council session record --dir s1 --chairman claude --epoch 1 decisions "council.py session cancel"',
            "Bash",
        ))
        self.assertIsNone(self.shell(
            'python scripts/council.py --% session record --dir s1 --chairman claude --epoch 1 decisions "session cancel"',
            "PowerShell",
        ))
        self.assertIsNone(self.shell("python -m council chair status --dir .council/runs/r1", "Bash"))
        self.assertIsNone(self.shell("python scripts/council.py --% chair status --dir .council/runs/r1", "PowerShell"))

    def test_user_installation_is_governance_but_repo_run_notes_are_not(self):
        home = self.repo.parent / "home"
        with patch.object(Path, "home", return_value=home):
            for relative in (".council", ".council/app/scripts/council.py", ".council/app.previous/VERSION",
                             ".council/INSTALL.JSON", ".council/pi-policy/hash/pi_chair_tools.py"):
                self.assertEqual(self.edit(str(home / relative)), "ask")
            self.assertEqual(self.edit(".council/runs/current/brief.md"), "allow")
            self.assertEqual(self.bash('python "~/.council/app/scripts/council.py" update'), "ask")
            self.assertEqual(self.bash('py -3 "~/.council/app/scripts/council.py" uninstall'), "ask")
            self.assertEqual(self.bash('"~/.council/app/scripts/council.py" install'), "ask")

    # Tier 0 / 1: allowed silently
    def test_tier0_and_tier1_allowed(self):
        for cmd in ("git status", "git commit -m x", "git checkout -b council/t-codex",
                    "git push -u origin claude/work", "git push origin council/x-codex",
                    "git push", "gh pr create --draft --title t --body b",
                    "git worktree add .council/worktrees/x -b council/x",
                    "git worktree remove --force .council/worktrees/x",
                    "git branch -D council/x-codex", "rm -rf .council/worktrees/x",
                    "python council/scripts/council.py gate --dir .council/runs/x",
                    "cat .council/runs/x/gate.json", "gh pr view 3", "gh api repos/o/r/pulls"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd), "allow")

    # Tier 2: ask the user
    def test_tier2_asks(self):
        for cmd in ("git push origin main", "git push --force", "git push -f origin claude/work",
                    "git push origin +claude/work", "git push origin :claude/old",
                    "git push origin feature/other", "git push --delete origin claude/work",
                    "gh pr merge 3", "gh pr ready 3", "gh pr create --title t --body b",
                    "git branch -D feature/x", "git tag -d v1", "npm install left-pad",
                    "pip install requests", "python -m pip install x", "rm -rf src",
                    "git clean -fd", "git checkout -- .", "git config --global user.name x",
                    "gh repo edit --visibility public",
                    "gh api -X DELETE repos/o/r"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd), "ask")

    def test_main_branch_actions_ask(self):
        sh(self.repo, "git", "checkout", "-q", "main")
        for cmd in ("git commit -m x", "git merge claude/work", "git push", "git rebase claude/work",
                    "git reset --hard HEAD~1"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd), "ask")

    def test_git_dash_c_uses_that_repo(self):
        sh(self.repo, "git", "checkout", "-q", "main")
        other = Path(self.tmp.name) / "wt"
        sh(self.repo, "git", "worktree", "add", "-q", "-b", "council/t-codex", str(other))
        self.assertEqual(self.bash(f'git -C "{other}" commit -m x'), "allow")
        self.assertEqual(self.bash("git commit -m x"), "ask")

    def test_large_merge_asks(self):
        sh(self.repo, "git", "checkout", "-q", "-b", "council/big-codex")
        (self.repo / "big.txt").write_text("x\n" * 401)
        sh(self.repo, "git", "add", ".")
        sh(self.repo, "git", "commit", "-qm", "big")
        sh(self.repo, "git", "checkout", "-q", "claude/work")
        self.assertEqual(self.bash("git merge --no-ff council/big-codex"), "ask")
        sh(self.repo, "git", "checkout", "-q", "-b", "council/small-codex")
        (self.repo / "small.txt").write_text("x\n" * 10)
        sh(self.repo, "git", "add", ".")
        sh(self.repo, "git", "commit", "-qm", "small")
        sh(self.repo, "git", "checkout", "-q", "claude/work")
        self.assertEqual(self.bash("git merge --no-ff council/small-codex"), "allow")

    def test_review_round_bypasses_are_caught(self):
        # Findings from the first council review of this hook.
        for cmd in ("git status\ngit push origin main", "bash -c \"git push origin main\"",
                    "git checkout main && git commit -m x", "git -c alias.ship=push ship origin main",
                    "git --git-dir /other/.git push origin claude/work", "git push -fu origin claude/work",
                    "git push --repo=origin main", "git branch -f main HEAD~1", "git update-ref refs/heads/main HEAD",
                    "gh api --method=DELETE repos/o/r", "gh api -XDELETE repos/o/r", "gh api repos/o/r -fname=x",
                    "py -m pip install requests", "npm --prefix web install left-pad",
                    "rm -rf .council/../src", "git worktree remove .council/../important",
                    "Set-Content C:/Users/x/.claude/settings.json '{}'", "echo x > .gitignore",
                    "& git push origin main", "git stash drop"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd), "ask")
        for cmd in ("cat ~/.codex/./auth.json", "type C:\\Users\\x\\.codex\\auth.json"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd), "deny")
        self.assertEqual(self.edit(str(self.repo / ".council" / "approved.json::$DATA")), "deny")

    def test_pi_config_and_credentials(self):
        self.assertTrue(policy_gate.is_secret(self.repo / ".openrouter" / "auth.json"))
        pi = self.repo / ".Pi" / "agent"
        for name in ("auth.json", "MCP-AUTH.JSON"):
            with self.subTest(name=name):
                self.assertTrue(policy_gate.is_secret(pi / name))
        self.assertFalse(policy_gate.is_secret(self.repo / "auth.json"))
        self.assertTrue(policy_gate.is_config(pi / "custom.json"))
        self.assertIn("pi", policy_gate.AGENT_CLIS)
        self.assertIn("pi/", policy_gate.OWN_BRANCH_PREFIXES)

    def test_review_round_false_positives_fixed(self):
        for cmd in ("git log -S 'danger-full-access'", "gh repo view", "gh workflow view build",
                    "gh secret list", "git config --global --get user.name",
                    "git commit -m \"fix (parser)\"", "python -m pytest -q", "npm run build"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd), "allow")

    def test_round2_findings(self):
        for cmd in ("git checkout -B main", "git switch -C main", "rm --recursive src",
                    "rm -rf .council/worktrees/x /etc", "npm --prefix web install left-pad",
                    "uv lock --upgrade", "git checkout -- ./", "echo x > .env",
                    "git -C . stash drop"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd), "ask")
        for cmd in ("git branch -m council/a council/b", "git restore --staged .",
                    "npm test -- update", "git commit -m \"a; git push origin main\"",
                    "git commit -m 'x' 2>&1", "uv sync"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd), "allow")

    def test_round2_codex_findings(self):
        self.assertEqual(self.bash("git rm -r src"), "ask")
        self.assertEqual(self.bash("uv sync --upgrade"), "ask")
        # bare push goes to @{push}: a claude/ branch tracking origin/main pushes to main
        remote = Path(self.tmp.name) / "remote.git"
        sh(self.tmp.name, "git", "init", "-q", "--bare", str(remote))
        sh(self.repo, "git", "remote", "add", "origin", str(remote))
        sh(self.repo, "git", "push", "-q", "origin", "main")
        sh(self.repo, "git", "config", "push.default", "upstream")
        sh(self.repo, "git", "branch", "-q", "--set-upstream-to=origin/main")
        self.assertEqual(self.bash("git push"), "ask")
        # a failing checkout earlier in the chain doesn't hide that we're on main
        sh(self.repo, "git", "checkout", "-q", "main")
        self.assertEqual(self.bash("git checkout -b claude/work; git reset --hard HEAD~1"), "ask")

    def test_commit_gate_pathspec_from_file(self):
        (self.repo / ".council").mkdir()
        (self.repo / ".council" / "enforce-commit-gate").write_text("")
        self.assertEqual(self.bash("git commit --pathspec-from-file=p.txt -m x"), "deny")

    def test_cd_is_tracked(self):
        other = Path(self.tmp.name) / "other"
        other.mkdir()
        sh(other, "git", "init", "-q", "-b", "main")
        sh(other, "git", "config", "user.email", "t@t")
        sh(other, "git", "config", "user.name", "t")
        (other / "x").write_text("x")
        sh(other, "git", "add", ".")
        sh(other, "git", "commit", "-qm", "i")
        self.assertEqual(self.bash(f'cd "{other}" && git commit -m x'), "ask")
        self.assertEqual(self.bash("git commit -m x"), "allow")

    def test_git_bash_drive_mount_spelling(self):
        for raw, expected in (
            ("/d", "d:/"), ("/D/", "D:/"), ("/d//work tree", "d:/work tree"),
            ("/d/work/../repo", "d:/work/../repo"), ("/d/$repo", "/d/$repo"),
            ("//d/share", "//d/share"), ("/tmp/work", "/tmp/work"), ("D:/work", "D:/work"),
        ):
            with self.subTest(path=raw):
                self.assertEqual(policy_gate.git_bash_cd_path(raw), expected)

    @unittest.skipUnless(os.name == "nt", "Git Bash drive mounts are specific to Windows")
    def test_commit_gate_after_git_bash_cd(self):
        # Some sandboxes place temporary directories inside the real checkout.
        # An ignored cd must leave this test outside its fixture repository.
        ceiling = patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": self.repo.parent.parent.as_posix()})
        ceiling.start()
        self.addCleanup(ceiling.stop)
        subdir = self.repo / "subdir with spaces"
        subdir.mkdir()
        mount = f"/{subdir.drive[0].lower()}{subdir.as_posix()[2:]}"
        payload = {"tool_name": "Bash", "cwd": str(Path(self.tmp.name)),
                   "tool_input": {"command": f'cd "{mount}" && git commit -m x'}}
        self.assertIsNone(policy_gate.evaluate(payload))
        for command in (f'cd -- "{mount}"; git commit -m x',
                        f"""bash -c 'cd "{mount}" && git commit -m x'"""):
            with self.subTest(command=command):
                self.assertIsNone(policy_gate.evaluate({**payload, "tool_input": {"command": command}}))

        for command in (f'(cd "{mount}"); git commit -m x',
                        f'false && cd "{mount}"; git commit -m x',
                        f'if false; then\ncd "{mount}"\nfi; git commit -m x',
                        f'cd "{mount}" && cd - && git commit -m x',
                        f'cat <<EOF\ncd "{mount}"\nEOF\ngit commit -m x',
                        f'# comment; cd "{mount}"\ngit commit -m x',
                        f'cd "{mount}/missing/.." && git commit -m x'):
            with self.subTest(command=command):
                kind, reason = policy_gate.evaluate({**payload, "tool_input": {"command": command}})
                self.assertEqual(kind, "deny")
                self.assertIn("cannot locate repository state", reason)

        gate = self.repo / ".council"
        gate.mkdir()
        (gate / "enforce-commit-gate").touch()
        kind, reason = policy_gate.evaluate(payload)
        self.assertEqual(kind, "deny")
        self.assertIn("no passing council review", reason)

        (gate / "approved.json").write_text(json.dumps({
            "staged_fingerprint": council.staged_fingerprint(self.repo),
        }), encoding="utf-8")
        self.assertIsNone(policy_gate.evaluate(payload))

        (self.repo / "a.txt").write_text("updated\n")
        sh(self.repo, "git", "add", "a.txt")
        kind, reason = policy_gate.evaluate(payload)
        self.assertEqual(kind, "deny")
        self.assertIn("staged change differs", reason)

        native_payload = {**payload, "tool_name": "PowerShell"}
        kind, reason = policy_gate.evaluate(native_payload)
        self.assertEqual(kind, "deny")
        self.assertIn("cannot locate repository state", reason)

    def test_council_skip_in_message_is_not_a_bypass(self):
        (self.repo / ".council").mkdir()
        (self.repo / ".council" / "enforce-commit-gate").write_text("")
        self.assertEqual(self.bash('git commit -am "fix COUNCIL_SKIP=1"'), "deny")

    def test_worktree_paths_count_as_council(self):
        wt = self.repo / ".council" / "worktrees" / "t-codex"
        wt.parent.mkdir(parents=True)
        sh(self.repo, "git", "worktree", "add", "-q", "-b", "council/t-codex", str(wt))
        self.assertEqual(self.bash(f'git -C "{wt}" clean -fd'), "allow")
        self.assertEqual(self.bash(f'git -C "{wt}" checkout -- .'), "allow")

    def test_windows_paths(self):
        if os.name != "nt":
            self.skipTest("Native Windows paths require a drive")
        sh(self.repo, "git", "checkout", "-q", "main")
        hit = self.shell(f'git -C "{self.repo}\\" commit -m x', "PowerShell")
        self.assertEqual(hit[0], "ask")

    def test_shell_variables_select_the_protected_checkout(self):
        main = Path(self.tmp.name) / "main checkout"
        sh(self.repo, "git", "worktree", "add", "-q", str(main), "main")
        (main / "sub").mkdir()
        path = main.as_posix()
        for tool, command in (
            ("Bash", f'W="{path}"; git -C "$W" commit -m x'),
            ("Bash", f'export W="{path}" && cd "$W" && git commit -m x'),
            ("Bash", f'W="{path}"\ncd -- "$W" && git commit -m x'),
            ("Bash", f'W="{path}"; cd "$W" && git commit -m x'),
            ("Bash", f'W="{path}"; git -C "${{W}}" commit -m x'),
            ("Bash", f'W="{path}"; git -C "$W/sub" commit -m x'),
            ("Bash", f'W="{path}"; git -C "$W" -C sub commit -m x'),
            ("Bash", f'W="{path}" SUB=sub; git -C "$W" -C $SUB -C .. commit -m x'),
            ("Bash", f'W="{path}"; git -C"$W" commit -m x'),
            ("Bash", f'git -C"{path}" commit -m x'),
            ("Bash", f'W="{path}"; git -C "$W" commit -m "<< EOF"'),
            ("Bash", f'W="{path}"; git -C "$W" commit -m "$(date)"'),
            ("Bash", f'W="{path}"; git -C "$W" commit -m x 2>&1 | tail -3'),
            ("Bash", f'W="{path}"; git -C "$W" commit -m x || echo failed'),
            ("Bash", f'cd "{path}" && git log | head && git commit -m x'),
            ("Bash", f'cd "{path}" && git commit -m x || echo failed'),
            ("Bash", f'cd "{path}" 2>/dev/null && git commit -m x'),
            ("Bash", f'set -euo pipefail; W="{path}"; echo start; git -C "$W" commit -m x'),
            ("Bash", f'W="{path}"; git -C "$W" diff --stat | tail -3; git -C "$W" commit -m x'),
            ("Bash", f'W="{path}"; ls; git -C "$W" commit -m x'),
            ("Bash", f'W="{path}"; git -C \\\n"$W" commit -m x'),
            ("Bash", f'W="{path}"; git -C "$W" commit -m a \\\n -m b'),
            ("Bash", f'cd "{path}" &>/dev/null && git commit -m x'),
            ("Bash", f'W="{path}"; git -C "$W" -c user.email="$EMAIL" commit -m x'),
            ("PowerShell", f'$W="{path}"; & git -C $W commit -m x'),
            ("Bash", f'cd "{path}" || exit 1; git commit -m x'),
            ("Bash", f'cd "{path}" || return 1; git commit -m x'),
            ("Bash", f'# commit the fix\ncd "{path}" && git commit -m x'),
            ("Bash", f'W="{path}"; # comment\n git -C "$W" commit -m x'),
            ("Bash", f'W="{path}"; git -C "$W" commit -F - <<\'EOF\'\nmsg\nEOF'),
            ("Bash", f'git diff --quiet && W="{path}" && git -C "$W" commit -m x'),
            ("PowerShell", f'git status && $W="{path}" && git -C $W commit -m x'),
            ("Bash", f'W="{path}"; git -C "$W" commit -m x # trailing comment'),
            ("Bash", rf'git status -- \"; W="{path}"; git -C "$W" commit -m x'),
            ("PowerShell", f'$W = "{path}"; git -C $W commit -m x'),
            ("PowerShell", f'$ErrorActionPreference = "Stop"; $W = "{path}"; Write-Host go; git -C $W commit -m x'),
            ("PowerShell", f'Set-Location -Path "{path}"; git commit -m x'),
            ("PowerShell", f'Set-Location -LiteralPath "{path}"; git commit -m x'),
            ("PowerShell", f"$W='{path}'; git -C $w/sub commit -m x"),
            ("PowerShell", f'$W = "{path}"; git -C $W commit -m x || Write-Host failed'),
            ("PowerShell", f"$W = \"{path}\"; git -C $W commit -m @'\nit's (a fix; echo ok\n'@"),
        ):
            with self.subTest(tool=tool, command=command):
                kind, reason = self.shell(command, tool)
                self.assertEqual(kind, "ask")
                self.assertIn("while main is checked out", reason)
        with patch.object(Path, "home", return_value=Path(self.tmp.name)):
            for command in ('cd ~/"main checkout" && git commit -m x',
                            'cd ~/main\\ checkout && git commit -m x',
                            'git -C ~/"main checkout" commit -m x'):
                with self.subTest(command=command):
                    kind, reason = self.shell(command, "Bash")
                    self.assertEqual(kind, "ask")
                    self.assertIn("while main is checked out", reason)
            for command in ('HOME=/elsewhere; cd ~/"main checkout" && git commit -m x',
                            'cd "~/main checkout" && git commit -m x'):
                with self.subTest(command=command):
                    kind, reason = self.shell(command, "Bash")
                    self.assertEqual(kind, "deny")
                    self.assertIn("cannot locate repository state", reason)
        agy_command = f'$W = "{path}"; git -C $W commit' if os.name == "nt" else (
            f'W="{path}"; git -C "$W" commit')
        hit = policy_gate.evaluate({"cwd": str(self.repo), "toolCall": {
            "name": "run_command", "args": {"CommandLine": agy_command}}})
        self.assertEqual(hit[0], "ask")

    def test_shell_variables_select_and_enforce_the_reviewed_worktree(self):
        worktree = self.repo / ".council" / "worktrees" / "variable checkout"
        worktree.parent.mkdir(parents=True)
        sh(self.repo, "git", "worktree", "add", "-q", "-b", "council/variable", str(worktree))
        gate = worktree / ".council"
        gate.mkdir()
        (gate / "enforce-commit-gate").touch()
        path = worktree.as_posix()
        commands = [
            ("Bash", f'W="{path}"; git -C "$W" commit -m x'),
            ("Bash", f'W="{path}"; git -C "$W" commit -m "$(date)"'),
            ("Bash", f'''W="{path}"; git -C "$W" commit -m "$(cat <<'EOF'
don't break :( and "unmatched quotes
EOF
)"'''),
            ("Bash", f"W=\"{path}\"; git -C \"$W\" commit -F - <<'EOF'\nmsg\nEOF"),
            ("Bash", f'cd "{path}" && git diff --cached | head && git commit -m x'),
            ("Bash", f'cd "{path}" && echo msg | git commit -F -'),
            ("PowerShell", f'$W="{path}"; git -C $w commit -m x'),
            ("PowerShell", f'cd "{path}"; git diff --cached | Select-Object -First 5; git commit -m x'),
        ]
        if os.name == "nt":
            mount = f"/{worktree.drive[0].lower()}{path[2:]}"
            commands.extend([
                ("Bash", f'W="{mount}"; git -C "$W" -C . commit -m x'),
                ("Bash", f'W="{mount}"; cd "$W" && git commit -m x'),
                ("Bash", f'cd "{mount}" && git commit -m x 2>&1 | tail -3'),
                ("Bash", f'git -C "{mount}" commit -m x'),
                ("Bash", f'git -C "{mount}" commit \\\n -m x'),
                ("Bash", f"git -C \"{mount}\" commit -F - <<'EOF'\nmsg\nEOF"),
            ])

        def assert_denied(expected):
            for tool, command in commands:
                with self.subTest(tool=tool, command=command, reason=expected):
                    kind, reason = self.shell(command, tool)
                    self.assertEqual(kind, "deny")
                    self.assertIn(expected, reason)

        assert_denied("no passing council review")
        (gate / "approved.json").write_text(json.dumps({
            "staged_fingerprint": council.staged_fingerprint(worktree),
        }), encoding="utf-8")
        for tool, command in commands:
            with self.subTest(tool=tool, command=command):
                self.assertIsNone(self.shell(command, tool))
        (worktree / "a.txt").write_text("restaged\n", encoding="utf-8")
        sh(worktree, "git", "add", "a.txt")
        assert_denied("staged change differs")

    def test_heredocs_keep_later_commands_visible_and_check_only_expanded_bodies(self):
        message = """$(cat <<'EOF'
don't break :(
"unmatched double quote
EOF
)"""
        hit = self.shell(f'git commit -m "{message}" && git push origin main')
        self.assertEqual(hit[0], "ask")
        self.assertIn("Pushing to main", hit[1])

        gate = self.repo / ".council"
        gate.mkdir()
        (gate / "enforce-commit-gate").touch()
        hit = self.shell(f'git status -- "{message}" && git commit -m x')
        self.assertEqual(hit[0], "deny")
        self.assertIn("no passing council review", hit[1])

        for delimiter in ("'EOF'", '"EOF"', r"\EOF", "EOF"):
            with self.subTest(delimiter=delimiter):
                command = (f"cat <<-{delimiter} <<'SECOND' # comment\n"
                           "\tdon't break :(\n\t$(git push origin main)\n\tEOF\n"
                           '"another unmatched quote\nSECOND\n')
                hit = self.shell(command)
                self.assertEqual(hit[0] if hit else "allow", "ask" if delimiter == "EOF" else "allow")
        command = """git status -- "$(cat <<EOF
don't break :( ${W:-$(git push origin main)}
EOF
)" """
        self.assertEqual(self.bash(command), "ask")
        for command in ("git status <<EOF\nunterminated\n",
                        'git commit -m "$(cat \'unterminated) && git push origin main'):
            with self.subTest(command=command):
                hit = self.shell(command)
                self.assertEqual(hit[0], "deny")
                self.assertIn("cannot locate repository state", hit[1])

    def test_conditional_assignments_expire_after_the_and_chain(self):
        main = Path(self.tmp.name) / "conditional main"
        sh(self.repo, "git", "worktree", "add", "-q", str(main), "main")
        for tool, initial, conditional, commit in (
                ("Bash", f'W="{main.as_posix()}"', f'W="{self.repo.as_posix()}"', 'git -C "$W" commit'),
                ("PowerShell", f'$W="{main.as_posix()}"', f'$w="{self.repo.as_posix()}"', 'git -C $W commit')):
            for separator in (";", "\n"):
                for op in ("&&", "&&\n", "&& # comment\n", "||", "||\n"):
                    command = f"{initial}; git status {op}{conditional}{separator}{commit}"
                    with self.subTest(tool=tool, command=command):
                        hit = self.shell(command, tool)
                        self.assertEqual(hit[0], "deny")
                        self.assertIn("cannot locate repository state", hit[1])
            self.assertIsNone(self.shell(f"{initial}; git status && {conditional} && {commit}", tool))

    @unittest.skipUnless(os.name == "nt", "8.3 short names are specific to Windows")
    def test_council_paths_match_when_the_cwd_is_a_short_name(self):
        # Git reports the main checkout by its long name; a hook cwd may be the 8.3 short name
        # (GitHub's runner temp folder is C:/Users/RUNNER~1/...). Both must agree on .council.
        import ctypes
        buffer = ctypes.create_unicode_buffer(1024)
        if not ctypes.windll.kernel32.GetShortPathNameW(str(self.repo.parent), buffer, 1024) \
                or buffer.value.lower() == str(self.repo.parent).lower():
            self.skipTest("this volume does not generate 8.3 short names")
        short_repo = Path(buffer.value) / "repo"
        for command in ("git worktree remove --force .council/worktrees/x", "rm -rf .council/worktrees/x"):
            with self.subTest(command=command):
                hit = policy_gate.evaluate({"tool_name": "Bash", "cwd": str(short_repo),
                                            "tool_input": {"command": command}})
                self.assertIsNone(hit)

    def test_windows_short_names_resolve_but_leading_tildes_do_not(self):
        # Windows reports some paths by 8.3 short name (C:/Users/RUNNER~1/...). A "~" inside a
        # word is literal in Bash and PowerShell, so those checkouts must resolve like any other.
        short = Path(self.tmp.name) / "RUNNER~1" / "short"
        short.parent.mkdir()
        sh(self.repo, "git", "worktree", "add", "-q", "-b", "short-name", str(short), "main")
        path = short.as_posix()
        for tool, command in (("Bash", f'W="{path}"; git -C "$W" commit -m x'),
                              ("Bash", f'W={path}; git -C "$W" commit -m x'),
                              ("Bash", f"git -C {path} commit -m x"),
                              ("PowerShell", f'$W="{path}"; git -C $W commit -m x')):
            with self.subTest(tool=tool, command=command):
                self.assertIsNone(self.shell(command, tool))
        # Where Bash would expand "~", the checkout stays unknown and the gate fails closed.
        for command in ("W=~/x; git -C \"$W\" commit -m x", "W=a:~/x; git -C \"$W\" commit -m x",
                        "git -C ~user/x commit -m x"):
            with self.subTest(command=command):
                hit = self.shell(command)
                self.assertEqual(hit[0], "deny")
                self.assertIn("cannot locate repository state", hit[1])

    def test_unknown_checkouts_fail_closed_across_dialects(self):
        path = self.repo.as_posix()
        # A known cwd would permit the commit. Each unknown checkout must deny.
        posix = [
            "git -C ${UNSET} commit",
            "git -C $(pwd) commit",
            "git -C $(printf .) commit",
            "git -C \x60pwd\x60 commit",
            'git -C "$W/.." commit',
            'cd "$W/.." && git commit',
            f"W='{path}'; git -C '$W' commit",
            rf'W="{path}"; git -C \$W commit',
            f'W="{path}" git -C "$W" commit',
            f'W="{path}"; W=/bad git -C "$W" commit',
            f'W="{path}"; bash -c \'git -C "$W" commit\'',
            f'bash -c \'W="{path}"; git -C "$W" commit\'',
            'W="/a b"; git -C $W commit',
            'W="/a*"; git -C $W commit',
            f'W="{path}" | git -C "$W" commit',
            f'W="{path}"; git -C "$W" commit &',
            f'W="{path}"; unset W; git -C "$W" commit',
            f'W="{path}"; false && cd "$W"; git commit',
            f'false && cd "{path}"; git commit',
            f'false &&\ncd "{path}"\ngit commit',
            f'false && # comment\ncd "{path}"\ngit commit',
            f'true || cd "{path}"; git commit',
            f'true ||\ncd "{path}"\ngit commit',
            f'true |\ncd "{path}"\ngit commit',
            f'cd "{path}" && false || git commit',
            f'cd "{path}" || echo failed; git commit',
            f'cd "{path}" | git commit',
            f'echo x | cd "{path}"; git commit',
            f'((cd "{path}"); git commit)',
            f'if false; then cd "{path}"; cd "{path}"; git commit; fi',
            'if true; then git -C nope commit -m x; fi',
            'while true; do git -C nope commit -m x; done',
            '! git -C nope commit -m x',
            'coproc git -C nope commit -m x',
            '>log git -C nope commit -m x',
            f'W="{path}"; cat <<EOF\n$((W=1))\nEOF\ngit -C "$W" commit',
            f'W="{path}"; F=-v; printf $F W /other; git -C "$W" commit',
            f'W="-C {path}"; git $W commit',
            'git -c "$UNSET" commit',
            'cd ~otheruser/repo && git commit',
            f'W="{path}"; git -C "${{W:-.}}" commit',
            f'W="{path}"; git -C "$W" commit -m "${{OTHER:=x}}"',
            f'W="{path}"; git -C "$W" commit -m "$((W=1))"',
            f'HOME="{path}"; git -C "$HOME" commit',
            'git -C"$UNSET" commit',
            'git -C "$UNSET" commit > .gitignore',
            'git -C missing/.. commit',
            'cd missing/.. && git commit',
            'cd -; git commit',
            'cd --unknown .; git commit',
            'cd some other; git commit',
            'cd; git commit',
            'cd "$UNSET"; cd .; git -C . commit',
            'git -C "$UNSET" -C . commit',
            'cmd /c "git -C %UNSET% commit"',
        ]
        powershell = [
            'git -C ${UNSET} commit',
            'git -C $(Get-Location) commit',
            'git -C (Get-Location) commit',
            'git -C "$W/.." commit',
            'cd "$W/.."; git commit',
            f'$W="{path}"; git -C "$W.foo" commit',
            f'$W="{path}"; git -C \x60$W commit',
            f'$W="{path}"; git -C \'$W\' commit',
            f'$global:W="{path}"; git -C $W commit',
            f'$W="{path}"; pwsh -Command \'git -C "$W" commit\'',
            f'$W="{path}"; git -C $W commit -m "$($W = \'other\')"',
            f'$W="{path}"; git -C $W commit -m @"\n$($W = \'other\')\n"@',
            f'$W="-C {path}"; git $W commit',
            f'true || cd "{path}"; git commit',
            f'true ||\ncd "{path}"\ngit commit',
            f'false &&\ncd "{path}"\ngit commit',
            f'Write-Output x |\ncd "{path}"\ngit commit',
            '$r = git -C nope commit -m x',
            f'$null = Set-Location "{path}"; git commit -m x',
            f'$W="{path}"; Write-Output other -OutVariable W; git -C $W commit -m x',
            f"$W = @'\n{path}\n'@; git -C $W commit -m x",
            f'$W="{path}"; git -C"$UNSET" commit',
        ]
        for tool, commands in (("Bash", posix), ("PowerShell", powershell)):
            for command in commands:
                with self.subTest(tool=tool, command=command):
                    kind, reason = self.shell(command, tool)
                    self.assertEqual(kind, "deny")
                    self.assertIn("cannot locate repository state", reason)
        for command in (f'cd "$UNSET"; cd "{path}"; git commit',
                        f'git -C "$UNSET" -C "{path}" commit',
                        f'W="{path}"; cd "$UNSET"; git -C "$W" commit'):
            with self.subTest(command=command):
                self.assertIsNone(self.shell(command))
        with patch.dict(os.environ, {"UNSET": path}):
            self.assertEqual(self.bash('git -C "$UNSET" commit'), "deny")

    def test_unknown_checkout_git_decisions_and_substitution_commands(self):
        for sub in ("reset --hard", "merge x", "push origin claude/work", "checkout main",
                    "read-tree --reset -u HEAD", "checkout-index -a", "update-index --refresh",
                    "sparse-checkout init", "submodule update", "bisect start", "add a.txt", "mv a.txt b.txt"):
            hit = self.shell(f'git -C "$UNSET" {sub}')
            self.assertEqual(hit[0], "ask")
            self.assertIn("Cannot locate the checkout", hit[1])
        for sub in ("status", "log", "diff", "show", "rev-parse", "fetch", "init", "clone"):
            self.assertIsNone(self.shell(f'git -C "$UNSET" {sub}'))
        for tool, command in (
                ("Bash", "git diff --cached | head && git commit -m x"),
                ("Bash", "echo msg | git commit -F -"),
                ("Bash", "git log | head; git commit -m x"),
                ("Bash", "echo $((1<<3))"),
                ("Bash", "(( x = 1 << 3 ))"),
                ("Bash", "(( (1 + 2) << 3 )) && git commit -m x"),
                ("PowerShell", "git diff --cached | Select-Object -First 5; git commit -m x"),
                ("PowerShell", '"msg" | git commit -F -'),
                ("PowerShell", "Set-Content a.txt @'\nit's (a fix; git push origin main\n'@"),
        ):
            with self.subTest(tool=tool, command=command):
                self.assertIsNone(self.shell(command, tool))
        for tool, command in (
                ("Bash", 'W="status"; git $W'),
                ("Bash", 'W="commit"; git "$W" -m x'),
                ("Bash", "if true; then git push origin main; fi"),
                ("Bash", "(( $(git push origin main) << 1 ))"),
                ("PowerShell", '$r = git push origin main'),
                ("PowerShell", "Set-Content a.txt @\"\n$(git push origin main)\n\"@"),
        ):
            with self.subTest(tool=tool, command=command):
                self.assertEqual(self.shell(command, tool)[0], "ask")
        for command in ('git -C $(git push origin main) status',
                        'git -C \x60git push origin main\x60 status',
                        'git -C "${W:-$(git push origin main)}" status',
                        'git commit -m "$(git push origin main)"',
                        'echo $($($(bash -c "git push origin main")))',
                        'bash -c "bash -c \'bash -c \\"bash -c echo\\" \'"'):
            with self.subTest(command=command):
                self.assertEqual(self.bash(command), "ask")
        self.assertEqual(self.bash("git checkout main && git commit"), "ask")
        self.assertEqual(self.bash("git commit"), "allow")
        sh(self.repo, "git", "checkout", "-q", "main")
        self.assertEqual(self.bash("git -C. commit"), "ask")

    def test_git_repository_environment_overrides_ask(self):
        for name in policy_gate.GIT_REPO_ENV:
            for tool, prefix in (
                ("Bash", f'{name}=elsewhere git'),
                ("Bash", f'export {name}=elsewhere; git'),
                ("PowerShell", f'$env:{name.lower()} = "elsewhere"; git'),
            ):
                with self.subTest(tool=tool, prefix=prefix):
                    kind, reason = self.shell(f"{prefix} commit", tool)
                    self.assertEqual(kind, "deny")
                    self.assertIn("cannot locate repository state", reason)
                    kind, reason = self.shell(f"{prefix} push origin claude/work", tool)
                    self.assertEqual(kind, "ask")
                    self.assertIn(name, reason)
        for tool, prefix in (
                ("Bash", "declare -x GIT_DIR=/x; git"),
                ("Bash", "GIT_DIR+=x git"),
                ("Bash", "export GIT_DIR+=/x; git"),
                ("Bash", "typeset -x GIT_WORK_TREE=/x; git"),
                ("Bash", "local -x GIT_DIR=/x; git"),
                ("Bash", "readonly GIT_DIR=/x; git"),
                ("Bash", "export -p GIT_DIR=/x; git"),
                ("Bash", "env GIT_DIR=/x git"),
                ("Bash", "git --git-dir=/x"),
                ("Bash", "git --work-tree /x"),
                ("PowerShell", '${env:GIT_DIR}="/x"; git'),
                ("PowerShell", '$env:GIT_DIR += "/x"; git'),
                ("PowerShell", '${env:GIT_DIR} += "/x"; git'),
                ("PowerShell", "Set-Item Env:GIT_DIR /x; git"),
                ("PowerShell", r"si -LiteralPath Env:\GIT_DIR -Value /x; git"),
                ("PowerShell", "New-Item Env:GIT_DIR -Value /x; git"),
                ("PowerShell", r"ni Env:\GIT_DIR -Value /x; git"),
        ):
            with self.subTest(tool=tool, prefix=prefix):
                kind, reason = self.shell(f"{prefix} commit", tool)
                self.assertEqual(kind, "deny")
                self.assertIn("cannot locate repository state", reason)
                self.assertEqual(self.shell(f"{prefix} push origin claude/work", tool)[0], "ask")
        kind, reason = self.shell('GIT_DIR=elsewhere git -C "$UNSET" commit')
        self.assertEqual(kind, "deny")
        self.assertIn("cannot locate repository state", reason)

    def test_lexical_path_cwd_and_powershell_captures(self):
        for tool, command in (
                ("Bash", "(cd .council && echo '{}' > approved.json)"),
                ("Bash", "mkdir -p .council/runs/x && cd .council/runs/x && echo '{}' > gate.json"),
                ("Bash", 'cd "$HOME/.codex" && cat auth.json'),
                ("PowerShell", r"cd $env:USERPROFILE\.codex; Get-Content auth.json"),
                ("PowerShell", "mkdir .council/runs/x; cd .council/runs/x; Set-Content gate.json '{}'"),
                ("PowerShell", "$(cd .council); Set-Content approved.json '{}'"),
                ("PowerShell", f'$(Set-Location "{self.repo.as_posix()}"); git commit -m x'),
                ("PowerShell", f'Write-Output (cd "{self.repo.as_posix()}"); git commit -m x'),
                ("PowerShell", f'$x = $(cd "{self.repo.as_posix()}"); git commit -m x'),
        ):
            with self.subTest(tool=tool, command=command):
                self.assertEqual(self.shell(command, tool)[0], "deny")
        self.assertEqual(self.bash('cd "$UNSET" && rm -rf .council/x'), "ask")

        self.assertIsNone(self.shell("$b = git branch --show-current", "PowerShell"))
        self.assertIsNone(self.shell("$out = git commit -m x", "PowerShell"))
        self.assertIsNone(self.shell("bash scripts/install.sh", "Bash"))
        self.assertIsNone(self.shell("bash scripts/pre-commit.sh && git commit -m x", "Bash"))
        self.assertIsNone(self.shell("pwsh -File scripts/run.ps1", "PowerShell"))
        self.assertIsNone(self.shell('git -c user.email="$EMAIL" commit -m x', "Bash"))
        self.assertEqual(self.shell('cd "$UNSET"; $out = git commit -m x', "PowerShell")[0], "deny")
        sh(self.repo, "git", "checkout", "-q", "main")
        self.assertEqual(self.shell("$out = git commit -m x", "PowerShell")[0], "ask")
        sh(self.repo, "git", "checkout", "-q", "claude/work")
        (self.repo / ".council").mkdir()
        (self.repo / ".council" / "enforce-commit-gate").touch()
        kind, reason = self.shell("$out = git commit -m x", "PowerShell")
        self.assertEqual(kind, "deny")
        self.assertIn("no passing council review", reason)

        for tool, command in (
                ("Bash", "bash <<'EOF'\ngit commit -m x\nEOF"),
                ("Bash", "cat <<'EOF' | bash\ngit commit -m x\nEOF"),
                ("Bash", "bash -c \"$(cat <<'EOF'\ngit commit -m x\nEOF\n)\""),
                ("Bash", "bash -lc 'git commit -m x'"),
                ("Bash", "echo $'it\\'s'; git -C \"$U\" commit -m x"),
                ("Bash", 'bash -c "echo x > $PWD/.council/approved.json"'),
                ("Bash", 'bash -c "cat $HOME/.codex/auth.json"'),
                ("Bash", "export X=1 > .council/approved.json"),
                ("PowerShell", "$x = '{\"staged_fingerprint\":\"f\"}' > .council/approved.json"),
                ("PowerShell", "<# note #>; git commit -m x"),
                ("PowerShell", "<#\nmulti\n#>; git commit -m x"),
                ("PowerShell", "<# unterminated; git commit -m x"),
        ):
            with self.subTest(tool=tool, command=command):
                self.assertEqual(self.shell(command, tool)[0], "deny")

        for tool, command in (
                ("Bash", "sh -s <<EOF\ngit push --force origin main\nEOF"),
                ("Bash", "cat <<'EOF' | bash\ngit push --force origin main\nEOF"),
                ("Bash", "bash -c \"$(cat <<'EOF'\ngit push --force origin main\nEOF\n)\""),
                ("Bash", "bash -lc 'git push --force origin main'"),
                ("Bash", "export X=1 > .claude/settings.json"),
                ("Bash", "W=a >.gitignore"),
                ("PowerShell", "$x = '1' > .claude/settings.json"),
                ("PowerShell", "<# note #>; git push --force origin main"),
                ("PowerShell", "<#\nmulti\n#>; git push --force origin main"),
        ):
            with self.subTest(tool=tool, command=command):
                self.assertEqual(self.shell(command, tool)[0], "ask")

    def test_commit_gate_blocks_unreviewed_variants(self):
        (self.repo / ".council").mkdir()
        (self.repo / ".council" / "enforce-commit-gate").write_text("")
        for cmd in ("git commit --include b.txt -m x", "git commit --amend --no-edit",
                    "git commit -m x a.txt", "git commit -o a.txt -m x"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd), "deny")

    def test_chained_commands_take_the_strictest(self):
        self.assertEqual(self.bash("git add a.txt && git push origin main"), "ask")
        self.assertEqual(self.bash("git status; codex exec --sandbox danger-full-access -"), "deny")

    # Never
    def test_never_denied(self):
        for cmd in ("codex exec --dangerously-bypass-approvals-and-sandbox -",
                    "agy --print x --dangerously-skip-permissions",
                    "codex exec -s danger-full-access -", "cat ~/.codex/auth.json",
                    "echo {} > .council/runs/x/codex.verdict.json",
                    "Set-Content .council/approved.json '{}'",
                    "cp fake.json .council/runs/x/gate.json"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(cmd), "deny")

    def test_file_tools(self):
        self.assertEqual(self.edit(str(self.repo / "src" / "app.py")), "allow")
        self.assertEqual(self.edit(str(self.repo / ".claude" / "settings.json")), "ask")
        self.assertEqual(self.edit(str(self.repo / ".github" / "workflows" / "ci.yml")), "ask")
        self.assertEqual(self.edit(str(self.repo / ".gitignore")), "ask")
        self.assertEqual(self.edit(str(self.repo / "council" / "council.config.json")), "ask")
        self.assertEqual(self.edit(str(self.repo / ".council" / "runs" / "x" / "gemini.verdict.json")), "deny")
        session = self.repo / ".council" / "sessions" / "s1"
        for name in ("session.json", "session.lock", "tick.lock", "supervisor.lock", "work/0a.result.json"):
            with self.subTest(name=name):
                self.assertEqual(self.edit(str(session / name)), "deny")
        for name in ("work/0a.brief.md", "logs/chair.log", "notes.json"):
            with self.subTest(name=name):
                self.assertEqual(self.edit(str(session / name)), "allow")
        # Windows drops trailing dots and spaces, and a junction can hide the folders: the same files either way.
        for spelled in (session / "SESSION.JSON.", session / "session.json. ", self.repo / ".council." / "sessions" /
                        "s1" / "session.json", self.repo / ".council" / "runs" / "x" / "chair.json."):
            with self.subTest(spelled=str(spelled)):
                self.assertEqual(self.edit(str(spelled)), "deny")
        if os.name == "nt":
            session.mkdir(parents=True, exist_ok=True)
            alias = self.repo / "alias"
            subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(self.repo / ".council")], check=True,
                           capture_output=True)
            self.assertEqual(self.edit(str(alias / "sessions" / "s1" / "session.json")), "deny")

    def test_chair_stamp_current_checks_session_binding(self):
        run = self.repo / ".council" / "runs" / "r1"
        run.mkdir(parents=True)
        session_dir = self.repo / ".council" / "sessions" / "s1"
        session_dir.mkdir(parents=True)
        now = time.time()
        ledger = {
            "version": 1, "run_id": "r" * 32, "checkout": str(self.repo), "chair": "claude",
            "chairs": ["claude"], "epoch": 1, "offer": None, "authors": [],
            "policy": {"votes": 1, "reviewers": []}, "ops": [], "progress": {}, "candidates": [],
            "session": {"id": "sess1", "folder": ".council/sessions/s1", "run": "r1"},
        }
        (run / "chair.json").write_text(json.dumps(ledger), encoding="utf-8")
        session_data = {
            "version": 1, "id": "sess1", "state": "RUNNING", "paused": False, "epoch": 1,
            "transition": None, "released_runs": [],
            "mandate": {"lease_seconds": 1800},
            "lease": {"chair": "claude", "renewed_at": now},
        }
        (session_dir / "session.json").write_text(json.dumps(session_data), encoding="utf-8")
        approved = {"run": str(run), "run_id": "r" * 32, "epoch": 1,
                    "session_id": "sess1", "session_epoch": 1}
        self.assertTrue(policy_gate.chair_stamp_current(approved, self.repo, self.repo))
        for label, mutate in (
            ("transferred", lambda s: s.update(epoch=2, lease={"chair": "gemini", "renewed_at": now})),
            ("paused", lambda s: s.update(paused=True)),
            ("expired", lambda s: s.update(lease={"chair": "claude", "renewed_at": now - 3600})),
            ("cancelled", lambda s: s.update(state="CANCELLED", lease=None)),
            ("released_in_session", lambda s: s.update(released_runs=["r1"])),
        ):
            with self.subTest(case=label):
                bad = json.loads(json.dumps(session_data))
                mutate(bad)
                (session_dir / "session.json").write_text(json.dumps(bad), encoding="utf-8")
                self.assertFalse(policy_gate.chair_stamp_current(approved, self.repo, self.repo))
        # Released ledger without session binding rejects old session-stamped approved.json, accepts fresh hand stamp.
        ledger.pop("session")
        (run / "chair.json").write_text(json.dumps(ledger), encoding="utf-8")
        self.assertFalse(policy_gate.chair_stamp_current(approved, self.repo, self.repo))
        self.assertTrue(policy_gate.chair_stamp_current({"run": str(run), "run_id": "r" * 32, "epoch": 1},
                                                        self.repo, self.repo))

    # Commit gate (kept from commit_gate.py)
    def test_commit_gate(self):
        (self.repo / ".council").mkdir()
        (self.repo / "b.txt").write_text("b\n")
        sh(self.repo, "git", "add", "b.txt")
        self.assertEqual(self.bash("git commit -m x"), "allow")  # run folders alone don't enable it
        (self.repo / ".council" / "enforce-commit-gate").write_text("")
        self.assertEqual(self.bash("git commit -m x"), "deny")  # no approval yet
        self.assertEqual(self.bash("git commit -am x"), "deny")
        self.assertEqual(self.bash("COUNCIL_SKIP=1 git commit -m x"), "ask")
        fp = council.staged_fingerprint(self.repo)
        (self.repo / ".council" / "approved.json").write_text(json.dumps({"staged_fingerprint": fp}))
        self.assertEqual(self.bash("git commit -m x"), "allow")
        (self.repo / "c.txt").write_text("c\n")
        sh(self.repo, "git", "add", "c.txt")
        self.assertEqual(self.bash("git commit -m x"), "deny")  # restaged after approval

    def test_hook_output_shape(self):
        done = subprocess.run([sys.executable, str(Path(policy_gate.__file__))],
                              input=json.dumps({"tool_name": "Bash", "cwd": str(self.repo),
                                                "tool_input": {"command": "gh pr merge 1"}}),
                              capture_output=True, text=True)
        out = json.loads(done.stdout)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")
        done = subprocess.run([sys.executable, str(Path(policy_gate.__file__))],
                              input=json.dumps({"tool_name": "Bash", "cwd": str(self.repo),
                                                "tool_input": {"command": "git status"}}),
                              capture_output=True, text=True)
        self.assertEqual(done.stdout.strip(), "")
        self.assertEqual(done.returncode, 0)

    def test_agy_hook_protocol_and_multi_chairman_branches(self):
        # Delegated feature branches for all chairman CLIs are allowed
        for branch in ("codex/feat", "agy/feat", "gemini/feat"):
            with self.subTest(branch=branch):
                self.assertEqual(self.bash(f"git push origin {branch}"), "allow")

        # Antigravity (agy) PreToolUse payloads via subprocess
        def run_agy(tool_name, **args):
            payload = {"cwd": str(self.repo), "toolCall": {"id": "1", "name": tool_name, "args": args}}
            done = subprocess.run([sys.executable, str(Path(policy_gate.__file__))],
                                  input=json.dumps(payload), capture_output=True, text=True)
            self.assertEqual(done.returncode, 0)
            return json.loads(done.stdout)

        self.assertEqual(run_agy("run_command", CommandLine="git status"), {"decision": "allow"})
        ask_out = run_agy("run_command", CommandLine="git push origin main")
        self.assertEqual(ask_out["decision"], "force_ask")
        deny_out = run_agy("read_file", Path="~/.codex/auth.json")
        self.assertEqual(deny_out["decision"], "deny")
        cfg_out = run_agy("edit_file", Path=str(self.repo / ".agents" / "hooks.json"))
        self.assertEqual(cfg_out["decision"], "force_ask")
        verdict_out = run_agy("write_file", Path=str(self.repo / ".council" / "runs" / "r1" / "codex.verdict.json"))
        self.assertEqual(verdict_out["decision"], "deny")

        # Additional regression tests for policy gate decisions
        cases = [
            ("write_to_file", {"TargetFile": str(self.repo / "src" / "ok.py")}, "allow"),
            ("view_file", {"AbsolutePath": str(self.repo / "a.txt")}, "allow"),
            ("write_to_file", {"TargetFile": str(self.repo / ".council" / "approved.json")}, "deny"),
            ("replace_file_content", {"TargetFile": str(self.repo / ".claude" / "settings.json")}, "force_ask"),
            ("multi_replace_file_content", {"file_path": str(self.repo / ".gitignore")}, "force_ask"),
            ("view_file", {"AbsolutePath": "~/.codex/auth.json"}, "deny"),
            ("write_file", {}, "force_ask"),
            ("view_file", {}, "force_ask"),
            ("run_command", {}, "force_ask"),
            # Key-shadowing attempt: benign Path + protected TargetFile must take strictest (deny)
            ("write_to_file", {"Path": str(self.repo / "src" / "ok.py"),
                               "TargetFile": str(self.repo / ".council" / "approved.json")}, "deny"),
            ("view_file", {"Path": str(self.repo / "a.txt"),
                           "AbsolutePath": "~/.codex/auth.json"}, "deny"),
        ]
        for tool_name, kwargs, expected in cases:
            with self.subTest(tool=tool_name, kwargs=kwargs):
                self.assertEqual(run_agy(tool_name, **kwargs)["decision"], expected)

        # Malformed non-object args fail closed
        bad_payload = {"cwd": str(self.repo), "toolCall": {"id": "1", "name": "run_command", "args": "bad"}}
        bad_done = subprocess.run([sys.executable, str(Path(policy_gate.__file__))],
                                  input=json.dumps(bad_payload), capture_output=True, text=True)
        self.assertEqual(json.loads(bad_done.stdout)["decision"], "force_ask")

        # Temporary repo on main branch (inside self.tmp, with local git identity set)
        main_repo = Path(self.tmp.name) / "main_only"
        main_repo.mkdir()
        sh(main_repo, "git", "init", "-q", "-b", "main")
        sh(main_repo, "git", "config", "user.email", "t@t")
        sh(main_repo, "git", "config", "user.name", "t")
        (main_repo / "initial.txt").write_text("initial\n")
        sh(main_repo, "git", "add", ".")
        sh(main_repo, "git", "commit", "-qm", "init")
        self.assertEqual(run_agy("run_command", CommandLine="git commit -m x", Cwd=str(main_repo))["decision"], "force_ask")
        self.assertEqual(run_agy("run_command", CommandLine="git commit -m x", cwd="../main_only")["decision"], "force_ask")


if __name__ == "__main__":
    unittest.main()
