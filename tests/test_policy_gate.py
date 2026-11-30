"""Tests for the delegation-of-authority hook. Run: python -m unittest discover -s tests"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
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
        hit = policy_gate.evaluate({"tool_name": "Bash", "cwd": str(self.repo),
                                    "tool_input": {"command": command}})
        return hit[0] if hit else "allow"

    def edit(self, path):
        hit = policy_gate.evaluate({"tool_name": "Edit", "cwd": str(self.repo),
                                    "tool_input": {"file_path": path}})
        return hit[0] if hit else "allow"

    def test_user_installation_is_governance_but_repo_run_notes_are_not(self):
        home = self.repo.parent / "home"
        with patch.object(Path, "home", return_value=home):
            for relative in (".council", ".council/app/scripts/council.py", ".council/app.previous/VERSION",
                             ".council/INSTALL.JSON"):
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
            ("/d/work/../repo", "/d/work/../repo"), ("/d/$repo", "/d/$repo"),
            ("//d/share", "//d/share"), ("/tmp/work", "/tmp/work"), ("D:/work", "D:/work"),
        ):
            with self.subTest(path=raw):
                self.assertEqual(policy_gate.git_bash_cd_path(raw), expected)

    @unittest.skipUnless(os.name == "nt", "Git Bash drive mounts are specific to Windows")
    def test_commit_gate_after_git_bash_cd(self):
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
        sh(self.repo, "git", "checkout", "-q", "main")
        win = str(self.repo).replace("/", "\\")
        self.assertEqual(self.bash(f"git -C {win} commit -m x"), "ask")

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
