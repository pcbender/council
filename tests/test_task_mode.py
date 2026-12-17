"""Write-mode tests with stub members (no real CLI is called).
Run: python -m unittest discover -s tests"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council  # noqa: E402

STUB = r'''
import os, subprocess, sys
from pathlib import Path
mode = sys.argv[1]
cwd = Path.cwd()
sys.stdin.read() if not sys.stdin.isatty() else None
if mode == "good":
    (cwd / "src").mkdir(exist_ok=True)
    (cwd / "src" / "hello.py").write_text("print('hi')\n")
elif mode == "escape":
    (cwd.parents[2] / "evil.txt").write_text("escaped\n")
elif mode == "commit":
    (cwd / "x.txt").write_text("x\n")
    subprocess.run(["git", "add", "x.txt"], check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "sneaky"], check=True)
elif mode == "protected":
    (cwd / ".github").mkdir(exist_ok=True)
    (cwd / ".github" / "ci.yml").write_text("on: push\n")
elif mode == "tempfile":
    # A test run that makes a fixture repo in the temp folder, as the suite's tests do.
    import tempfile
    fixture = Path(tempfile.mkdtemp(prefix="fixture-"))
    subprocess.run(["git", "init", "-q", str(fixture)], check=True)
    (cwd / "src").mkdir(exist_ok=True)
    seen = [os.environ.get(k, "") for k in ("TEMP", "TMP", "TMPDIR")] + [tempfile.gettempdir(), str(fixture)]
    (cwd / "src" / "temp.txt").write_text("\n".join(seen) + "\n")
elif mode == "faketemp":
    # A folder named like Council's temp folder that Council did not create.
    (cwd / ".council" / "tmp-unallocated").mkdir(parents=True)
    (cwd / ".council" / "tmp-unallocated" / "artifact").write_text("hidden\n")
    (cwd / ".council" / "tmp-unallocated" / "__pycache__").mkdir()
    (cwd / ".council" / "tmp-unallocated" / "__pycache__" / "artifact").write_text("hidden\n")
elif mode in ("redirect", "readonly", "swaptemp", "cachelink"):
    def link_dir(link, target):
        try:
            os.symlink(target, link, target_is_directory=True)
        except OSError:
            import _winapi  # no symlink privilege on Windows: a junction redirects the same way
            _winapi.CreateJunction(str(target), str(link))
    outside = cwd.parents[3] / "outside"
    if mode == "redirect":
        # Replace the worktree's .council with a link to a folder outside that has its own tmp.
        import shutil
        shutil.rmtree(cwd / ".council")
        link_dir(cwd / ".council", outside)
    elif mode == "cachelink":
        # A linked folder whose target holds a __pycache__: pruning must not reach through it.
        (cwd / "src").mkdir(exist_ok=True)
        link_dir(cwd / "src" / "outlink", outside / "tmp")
        (cwd / "src" / "__pycache__").mkdir()
        link_dir(cwd / "src" / "__pycache__" / "nested", outside / "tmp")
    elif mode == "swaptemp":
        # Replace the temp folder itself with a link to a folder outside.
        temp = Path(os.environ["TEMP"])
        temp.rmdir()
        link_dir(temp, outside / "tmp")
    else:
        temp = Path(os.environ["TEMP"])
        locked = temp / "pack.idx"
        locked.write_text("pack\n")
        os.chmod(locked, 0o444)  # like Git's read-only pack files
        link_dir(temp / "escape", outside / "tmp")
elif mode == "chairedit":
    # Someone else edits the main checkout while the worker runs.
    (cwd.parents[2] / "a.txt").write_text("edited by the chair\n")
print("## Changed\n- stub\n## Tested\nnot run\n## Unsure\nnothing")
'''


def sh(cwd, *args):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


class ReviewTimeoutTest(unittest.TestCase):
    def test_timeout_scales_by_rounded_kilobytes_and_caps_at_triple_base(self):
        for size, expected in ((10 * 1024 - 1, 900), (10 * 1024, 900),
                               (10 * 1024 + 1, 930), (40 * 1024, 1800), (800 * 1024, 2700)):
            with self.subTest(size=size):
                self.assertEqual(council.review_timeout(900, size), expected)


class TaskModeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.tmp.name).resolve()
        self.old_env = {k: os.environ.get(k) for k in ("TEMP", "TMP", "TMPDIR", "COUNCIL_STATE_PATH")}
        (root / "elsewhere").mkdir()
        for k in ("TEMP", "TMP", "TMPDIR"):  # see the temp-folder guard in council.py
            os.environ[k] = str(root / "elsewhere")
        os.environ["COUNCIL_STATE_PATH"] = str(root / "state" / "state.json")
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
        self.bin = root / "bin"
        self.bin.mkdir()
        (self.bin / "stub.py").write_text(STUB)
        self.run_dir = self.repo / ".council" / "runs" / "t1"
        self.run_dir.mkdir(parents=True)
        (self.run_dir / "task.md").write_text("# Task\nAdd hello.\n\n## Allowed paths\n- src/**\n- x.txt\n")
        self.cwd = os.getcwd()
        os.chdir(self.repo)

    def tearDown(self):
        os.chdir(self.cwd)
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        subprocess.run(["git", "worktree", "prune"], cwd=self.repo, capture_output=True)
        self.tmp.cleanup()

    def stub(self, mode):
        if os.name == "nt":
            exe = self.bin / f"stub-{mode}.cmd"
            exe.write_text(f'@"{sys.executable}" "{self.bin / "stub.py"}" {mode}\r\n')
        else:
            exe = self.bin / f"stub-{mode}"
            exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{self.bin / "stub.py"}" {mode}\n')
            exe.chmod(0o755)
        return str(exe)

    def run_task(self, mode, member="codex", **options):
        config = council.load_config()
        config["members"][member].update(enabled=True, executable=self.stub(mode), model=None,
                                         extra_args=[])
        # Stubs don't accept codex/agy flags, so build the argv ourselves.
        orig = council.ADAPTERS[member].build
        orig_auth = council.ADAPTERS[member].check_auth
        council.ADAPTERS[member].check_auth = lambda self_: "stub authenticated"
        council.ADAPTERS[member].build = lambda self_, pf, ws, of, write=False, model=None, effort=None: (
            [self_.executable()], pf.read_text(encoding="utf-8"))
        try:
            args = argparse.Namespace(member=member, brief=str(self.run_dir / "task.md"), base=None,
                                      workspace=None, timeout=60, **options)
            code = council.cmd_task(args, config)
        finally:
            council.ADAPTERS[member].build = orig
            council.ADAPTERS[member].check_auth = orig_auth
        record = json.loads((self.run_dir / f"{member}.task.json").read_text())
        return code, record

    def test_good_run(self):
        code, rec = self.run_task("good")
        self.assertEqual(rec["status"], "DONE", rec)
        self.assertEqual(code, 0)
        self.assertEqual(rec["files"], ["src/hello.py"])
        self.assertEqual(rec["branch"], "council/t1-codex")
        wt = Path(rec["worktree"])
        self.assertTrue((wt / "src" / "hello.py").is_file())
        self.assertFalse((self.repo / "src").exists())  # main checkout untouched
        staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=wt,
                                capture_output=True, text=True).stdout.split()
        self.assertEqual(staged, ["src/hello.py"])  # staged for the chairman's review

    def test_escape_is_a_violation(self):
        _, rec = self.run_task("escape")
        self.assertEqual(rec["status"], "VIOLATION")
        self.assertTrue(any("main checkout untracked" in v for v in rec["violations"]))

    def test_escape_violation_names_the_path(self):
        _, rec = self.run_task("escape")
        self.assertTrue(any("main checkout untracked" in v and "evil.txt" in v for v in rec["violations"]),
                        rec["violations"])
        self.assertEqual(rec["main_checkout_changes"], {"untracked": ["evil.txt"]})

    def test_main_checkout_edit_is_named_and_warned_before_dispatch(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            _, rec = self.run_task("chairedit")
        self.assertEqual(rec["status"], "VIOLATION")  # still fails closed: the edit can't be attributed
        self.assertIn("main checkout worktree changed during the run (a.txt)", rec["violations"])
        self.assertIn("watching the main checkout", stderr.getvalue())

    def test_worker_temp_is_a_fresh_ignored_folder_in_the_worktree(self):
        code, rec = self.run_task("tempfile")
        self.assertEqual(rec["status"], "DONE", rec)
        self.assertEqual(code, 0)
        self.assertEqual(rec["files"], ["src/temp.txt"])  # the fixture repo was not staged as a gitlink
        self.assertEqual(rec["new_ignored_files"], [])
        wt = Path(rec["worktree"])
        seen = (wt / "src" / "temp.txt").read_text().split("\n")
        temp = Path(seen[0]).resolve()
        self.assertEqual(temp.parent, (wt / ".council").resolve())
        self.assertTrue(temp.name.startswith(council.WORKER_TEMP_PREFIX))
        for value in seen[1:4]:
            self.assertEqual(Path(value).resolve(), temp)
        self.assertTrue(Path(seen[4]).resolve().is_relative_to(temp))
        self.assertTrue(temp.is_dir())  # Council never deletes in the worktree; cleanup removes it
        self.assertFalse((self.repo / "src").exists())

    def make_outside(self):
        outside = Path(self.tmp.name) / "outside"
        (outside / "tmp").mkdir(parents=True)
        sentinel = outside / "tmp" / "sentinel.txt"
        sentinel.write_text("keep\n")
        return sentinel

    def test_redirected_council_folder_is_a_violation(self):
        sentinel = self.make_outside()
        _, rec = self.run_task("redirect")
        self.assertEqual(rec["status"], "VIOLATION", rec)
        self.assertTrue(any(v.startswith("worker temp folder:") and "replaced by a link" in v
                            for v in rec["violations"]), rec["violations"])
        self.assertTrue(sentinel.is_file())

    def test_replaced_temp_folder_is_a_violation(self):
        sentinel = self.make_outside()
        _, rec = self.run_task("swaptemp")
        self.assertEqual(rec["status"], "VIOLATION", rec)
        self.assertTrue(any(v.startswith("worker temp folder:") and "replaced by a link" in v
                            for v in rec["violations"]), rec["violations"])
        self.assertTrue(sentinel.is_file())

    def test_temp_contents_are_left_alone(self):
        sentinel = self.make_outside()
        code, rec = self.run_task("readonly")
        self.assertEqual(rec["status"], "DONE", rec)
        self.assertEqual(code, 0)
        self.assertTrue(sentinel.is_file())
        temps = list((Path(rec["worktree"]) / ".council").glob(council.WORKER_TEMP_PREFIX + "*"))
        self.assertEqual(len(temps), 1)
        locked = temps[0] / "pack.idx"
        self.assertFalse(os.access(locked, os.W_OK))  # never chmodded (it could be a hard link)

    def test_worker_temp_paths(self):
        self.assertTrue(council.is_worker_temp_path(".council/tmp-0123/fixture/.git/HEAD", "tmp-0123"))
        # Git separates with "/" only: on POSIX this is one file directly under .council.
        self.assertFalse(council.is_worker_temp_path(".council/tmp-0123\\x", "tmp-0123"))
        self.assertFalse(council.is_worker_temp_path(".council/tmp-other/x", "tmp-0123"))
        self.assertFalse(council.is_worker_temp_path(".council/approved.json", "tmp-0123"))
        self.assertFalse(council.is_worker_temp_path("src/.council/tmp-0123/x", "tmp-0123"))
        self.assertFalse(council.is_worker_temp_path(".council/tmp-0123", "tmp-0123"))

    def test_unallocated_temp_lookalike_is_a_violation(self):
        _, rec = self.run_task("faketemp")
        self.assertEqual(rec["status"], "VIOLATION", rec)
        self.assertIn(".council/tmp-unallocated/artifact", rec["new_ignored_files"])
        # A cache-named folder under .council is not skipped: pruning never visits .council.
        self.assertIn(".council/tmp-unallocated/__pycache__/artifact", rec["new_ignored_files"])
        self.assertTrue(any("protected ignored file created: .council/tmp-unallocated/artifact" in v
                            for v in rec["violations"]), rec["violations"])

    def test_worktree_that_does_not_ignore_council_is_refused(self):
        # No ignore at all, and a rule that ignores only one name inside the temp folder.
        for n, rule in enumerate(("other/\n", "/.council/tmp-*/x\n")):
            with self.subTest(rule=rule):
                base = f"noignore{n}"
                sh(self.repo, "git", "checkout", "-q", "-b", base, "claude/work")
                (self.repo / ".gitignore").write_text(rule)
                sh(self.repo, "git", "commit", "-qam", "change the .council ignore")
                sh(self.repo, "git", "checkout", "-q", "claude/work")
                run_dir = self.repo / ".council" / "runs" / base
                run_dir.mkdir(parents=True)
                (run_dir / "task.md").write_text((self.run_dir / "task.md").read_text())
                config = council.load_config()
                config["members"]["codex"].update(enabled=True, executable=self.stub("tempfile"), model=None,
                                                  extra_args=[])
                args = argparse.Namespace(member="codex", brief=str(run_dir / "task.md"), base=base,
                                          workspace=None, timeout=60)
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    code = council.cmd_task(args, config)
                self.assertNotEqual(code, 0)
                self.assertIn("does not ignore .council/", stderr.getvalue())
                self.assertFalse((run_dir / "codex.task.json").exists())  # the worker never ran

    def test_cache_pruning_does_not_delete_through_a_junction(self):
        sentinel = self.make_outside()
        cache = sentinel.parent / "__pycache__"
        cache.mkdir()
        (cache / "inner.pyc").write_text("x")
        self.run_task("cachelink")
        self.assertTrue(sentinel.is_file())
        self.assertTrue((cache / "inner.pyc").is_file())  # the linked cache's target was not pruned


    def test_path_signature_does_not_follow_links_or_open_special_files(self):
        root = Path(self.tmp.name)
        target = root / "target.txt"
        target.write_text("t\n")
        link = root / "link"
        try:
            os.symlink(target, link)
        except OSError:
            link = None
        if link is not None:
            self.assertEqual(council._path_signature(link), f"link:{os.readlink(link)}")
            target.write_text("changed\n")  # the target's content is not part of the link's signature
            self.assertEqual(council._path_signature(link), f"link:{os.readlink(link)}")
        self.assertEqual(council._path_signature(root / "nope"), "missing")
        self.assertTrue(council._path_signature(root).startswith("type:"))
        if hasattr(os, "mkfifo"):
            fifo = root / "fifo"
            os.mkfifo(fifo)
            self.assertTrue(council._path_signature(fifo).startswith("type:"))  # would block if opened

    def test_scrubbed_env_overrides_temp_only_inside_worker_temp(self):
        os.environ["Tmp"] = "mixed-case"
        try:
            outside = council.scrubbed_env()
            with council.worker_temp(self.repo) as state:
                temp = state["temp"]
                inside = council.scrubbed_env()
                self.assertTrue(temp.is_dir())
                self.assertEqual(temp.parent, self.repo / ".council")
            self.assertIsNone(state["problem"])
        finally:
            os.environ.pop("Tmp", None)
        self.assertNotEqual(outside.get("TEMP"), str(temp))
        self.assertEqual([inside[k] for k in ("TEMP", "TMP", "TMPDIR")], [str(temp)] * 3)
        self.assertEqual(sum(k.upper() == "TMP" for k in inside), 1)

    def test_member_commit_is_a_violation(self):
        _, rec = self.run_task("commit")
        self.assertEqual(rec["status"], "VIOLATION")
        self.assertTrue(any("new commits" in v for v in rec["violations"]))

    def test_protected_path_is_a_violation(self):
        _, rec = self.run_task("protected")
        self.assertEqual(rec["status"], "VIOLATION")
        self.assertTrue(any(".github/ci.yml" in v for v in rec["violations"]))

    def test_existing_worktree_refused_and_cleanup(self):
        self.run_task("good")
        args = argparse.Namespace(member="codex", brief=str(self.run_dir / "task.md"), base=None,
                                  workspace=None, timeout=60)
        self.assertEqual(council.cmd_task(args, council.load_config()), 2)
        wt = self.repo / ".council" / "worktrees" / "t1-codex"
        council.cmd_cleanup(argparse.Namespace(dir=str(self.run_dir), member="codex",
                                               workspace=None, discard=False), {})
        self.assertTrue(wt.exists())  # uncommitted member work is kept unless --discard
        # once committed and merged, a plain cleanup removes both
        sh(wt, "git", "commit", "-qm", "member work")
        sh(self.repo, "git", "merge", "-q", "--no-ff", "-m", "merge", "council/t1-codex")
        council.cmd_cleanup(argparse.Namespace(dir=str(self.run_dir), member="codex",
                                               workspace=None, discard=False), {})
        self.assertFalse(wt.exists())
        self.assertNotIn("council/t1-codex", subprocess.run(["git", "branch"], cwd=self.repo,
                                                            capture_output=True, text=True).stdout)
        # an unmerged committed branch is kept unless --discard
        self.run_dir2 = self.repo / ".council" / "runs" / "t2"
        self.run_dir2.mkdir()
        (self.run_dir2 / "task.md").write_text("# Task\n")
        self.run_dir = self.run_dir2
        _, rec = self.run_task("good")
        (Path(rec["worktree"]) / "more.txt").write_text("more\n")
        sh(Path(rec["worktree"]), "git", "add", "more.txt")
        sh(Path(rec["worktree"]), "git", "commit", "-qm", "more")
        council.cmd_cleanup(argparse.Namespace(dir=str(self.run_dir), member="codex",
                                               workspace=None, discard=False), {})
        self.assertIn("council/t2-codex", subprocess.run(["git", "branch"], cwd=self.repo,
                                                         capture_output=True, text=True).stdout)
        council.cmd_cleanup(argparse.Namespace(dir=str(self.run_dir), member="codex",
                                               workspace=None, discard=True), {})
        self.assertNotIn("council/t2-codex", subprocess.run(["git", "branch"], cwd=self.repo,
                                                            capture_output=True, text=True).stdout)

    def cleanup_worktree(self, member="codex", *, registered=True):
        wt = self.repo / ".council" / "worktrees" / f"t1-{member}"
        sh(self.repo, "git", "worktree", "add", "-qb", f"council/t1-{member}", str(wt))
        if not registered:
            sh(self.repo, "git", "worktree", "remove", "--force", str(wt))
            wt.mkdir()
        return wt

    def cleanup(self, member=None, *, discard=False, **options):
        out = io.StringIO()
        args = argparse.Namespace(dir=str(self.run_dir), workspace=None, member=member, discard=discard, **options)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = council.cmd_cleanup(args, {})
        return code, out.getvalue()

    def has_worktree_branch(self, member="codex"):
        return bool(council.git(self.repo, "branch", "--list", f"council/t1-{member}").strip())

    def test_cleanup_removes_unregistered_folder_with_read_only_files_and_merged_branch(self):
        wt = self.cleanup_worktree(registered=False)
        temp = wt / ".council" / "tmp-leftover"
        temp.mkdir(parents=True)
        for folder in (wt, temp):
            path = folder / "read-only"
            path.write_text("read me")
            path.chmod(stat.S_IREAD)
        code, out = self.cleanup("codex")
        self.assertEqual(code, 0, out)
        self.assertIn(f"removed leftover folder {wt}", out)
        self.assertFalse(wt.exists())
        self.assertFalse(self.has_worktree_branch())

    def test_cleanup_recovers_after_git_unregisters_then_fails_and_continues(self):
        wt = self.cleanup_worktree()
        later = self.cleanup_worktree("gemini")
        real_git = council.git

        def git_with_partial_remove(repo, *args, **kwargs):
            result = real_git(repo, *args, **kwargs)
            if args == ("worktree", "remove", "--force", str(wt)):
                wt.mkdir()
                (wt / "leftover").write_text("held during git removal")
                raise RuntimeError("git worktree remove failed: Directory not empty")
            return result

        with patch.object(council, "git", side_effect=git_with_partial_remove):
            code, out = self.cleanup()
        self.assertEqual(code, 0, out)
        self.assertIn(f"removed leftover folder {wt}", out)
        self.assertFalse(wt.exists())
        self.assertFalse(later.exists())
        self.assertFalse(self.has_worktree_branch())
        self.assertFalse(self.has_worktree_branch("gemini"))

    def test_cleanup_reports_git_failure_when_still_registered_and_continues(self):
        wt = self.cleanup_worktree()
        later = self.cleanup_worktree("gemini")
        real_git = council.git

        def git_with_failed_remove(repo, *args, **kwargs):
            if args == ("worktree", "remove", "--force", str(wt)):
                raise RuntimeError("git worktree remove failed: Access denied")
            return real_git(repo, *args, **kwargs)

        with patch.object(council, "git", side_effect=git_with_failed_remove):
            code, out = self.cleanup()
        self.assertEqual(code, 1, out)
        self.assertIn("Access denied", out)
        self.assertIn(str(wt), out)
        self.assertTrue(wt.exists())
        self.assertTrue(self.has_worktree_branch())
        self.assertFalse(later.exists())
        self.assertFalse(self.has_worktree_branch("gemini"))

    def test_cleanup_unlinks_directory_link_without_touching_its_target(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        target = outside / "keep.txt"
        target.write_text("keep")
        for registered in (True, False):
            with self.subTest(registered=registered):
                wt = self.cleanup_worktree(registered=registered)
                link = wt / "escape"
                try:
                    os.symlink(outside, link, target_is_directory=True)
                except OSError:
                    if os.name != "nt":
                        self.skipTest("directory symlinks are unavailable")
                    import _winapi
                    try:
                        _winapi.CreateJunction(str(outside), str(link))
                    except OSError:
                        self.skipTest("directory symlinks and junctions are unavailable")
                if registered:
                    sh(self.repo, "git", "worktree", "lock", str(wt))
                    code, out = self.cleanup("codex", discard=True)
                    self.assertEqual(code, 1, out)
                    self.assertIn("worktree is locked", out)
                    self.assertTrue(wt.exists())
                    self.assertTrue(os.path.lexists(link))
                    sh(self.repo, "git", "worktree", "unlock", str(wt))
                code, out = self.cleanup("codex", discard=registered)
                self.assertEqual(code, 0, out)
                self.assertFalse(wt.exists())
                self.assertEqual(target.read_text(), "keep")

    def test_cleanup_leaves_hard_link_and_preserves_outside_file(self):
        wt = self.cleanup_worktree(registered=False)
        outside = Path(self.tmp.name) / "outside.txt"
        outside.write_text("keep")
        outside.chmod(stat.S_IREAD)
        original_mode = outside.stat().st_mode
        link = wt / "hard-link"
        try:
            os.link(outside, link)
        except OSError as exc:
            self.skipTest(f"hard links are unavailable: {exc}")
        code, out = self.cleanup("codex")
        self.assertEqual(code, 1, out)
        self.assertIn(str(link), out)
        self.assertIn("hard-linked", out)
        self.assertIn("manually", out)
        self.assertTrue(link.samefile(outside))
        self.assertEqual(outside.read_text(), "keep")
        self.assertEqual(outside.stat().st_mode, original_mode)
        self.assertFalse(self.has_worktree_branch())
        outside.chmod(stat.S_IREAD | stat.S_IWRITE)

    def test_cleanup_reports_undeletable_path_and_keeps_it_in_the_ledger(self):
        config = council.load_config()
        args = council.build_parser().parse_args(["chair", "init", "--dir", str(self.run_dir),
                                                   "--chairman", "claude", "--votes", "1"])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(council.dispatch(args, config), 0)
        _, record = self.run_task("good", chairman="claude", epoch=1)
        wt = Path(record["worktree"])
        sh(self.repo, "git", "worktree", "remove", "--force", str(wt))
        wt.mkdir()
        stuck = wt / "in-use"
        stuck.touch()
        real_unlink = os.unlink

        def unlink_with_access_denied(path, *args, **kwargs):
            if Path(path) == stuck:
                raise PermissionError("access denied")
            return real_unlink(path, *args, **kwargs)

        with patch.object(council.os, "unlink", side_effect=unlink_with_access_denied):
            code, out = self.cleanup("codex", chairman="claude", epoch=1)
        self.assertEqual(code, 1, out)
        self.assertIn(str(stuck), out)
        self.assertIn("manually", out)
        self.assertNotIn("Traceback", out)
        self.assertFalse(self.has_worktree_branch())
        self.assertTrue(stuck.exists())
        task_op, = (op for op in council.load_ledger(self.run_dir)["ops"] if op["kind"] == "task")
        self.assertNotIn("removed", task_op)
        code, out = self.cleanup("codex", chairman="claude", epoch=1)
        self.assertEqual(code, 0, out)
        self.assertFalse(wt.exists())
        task_op, = (op for op in council.load_ledger(self.run_dir)["ops"] if op["kind"] == "task")
        self.assertEqual(task_op["removed"]["epoch"], 1)

    def test_cleanup_unregisters_and_deletes_branch_when_temp_subfolder_is_unreadable(self):
        wt = self.cleanup_worktree()
        stuck_dir = wt / ".council" / "tmp-sandbox" / "unreadable"
        stuck_dir.mkdir(parents=True)
        real_iterdir = Path.iterdir
        real_git = council.git

        def iterdir_with_access_denied(path):
            if path == stuck_dir:
                raise PermissionError("access denied")
            return real_iterdir(path)

        def forbid_git_worktree_remove(repo, *args, **kwargs):
            if args[:2] == ("worktree", "remove"):
                raise AssertionError("git worktree remove must not walk an uninspected tree")
            return real_git(repo, *args, **kwargs)

        with patch.object(Path, "iterdir", iterdir_with_access_denied), \
                patch.object(council, "git", side_effect=forbid_git_worktree_remove):
            code, out = self.cleanup("codex")
        self.assertEqual(code, 1, out)
        self.assertIsNone(council._worktree_registration(self.repo, wt))
        self.assertFalse(self.has_worktree_branch())
        could_not_remove = [line for line in out.splitlines() if line.startswith("could not remove ")]
        self.assertEqual(len(could_not_remove), 1, out)
        self.assertIn(str(stuck_dir), could_not_remove[0])

    def test_cleanup_keeps_missing_git_without_discard_and_discards_malformed_git(self):
        first = self.cleanup_worktree("codex")
        first_ro = first / "readonly.txt"
        first_ro.write_text("clean read-only")
        sh(first, "git", "add", "readonly.txt")
        sh(first, "git", "commit", "-qm", "add readonly")
        sh(self.repo, "git", "merge", "--ff-only", "council/t1-codex")
        first_ro.chmod(stat.S_IREAD)

        second = self.cleanup_worktree("gemini")
        dirty = second / "uncommitted.txt"
        dirty.write_text("keep until discard")
        (second / ".git").unlink()

        for _ in range(2):
            code, out = self.cleanup()
            self.assertEqual(code, 0, out)
            self.assertFalse(first.exists())
            self.assertFalse(self.has_worktree_branch("codex"))
            self.assertIn(f"kept {second}", out)
            self.assertTrue(dirty.is_file())
            self.assertIsNotNone(council._worktree_registration(self.repo, second))
        # Malformed .git backlink plus a read-only file is cleanly discarded and unregistered.
        (second / ".git").write_text("not a gitdir pointer\n")
        ro = second / "readonly.txt"
        ro.write_text("ro")
        ro.chmod(stat.S_IREAD)
        code, out = self.cleanup("gemini", discard=True)
        self.assertEqual(code, 0, out)
        self.assertIn(f"removed worktree {second}", out)
        self.assertFalse(second.exists())
        self.assertIsNone(council._worktree_registration(self.repo, second))
        self.assertFalse(self.has_worktree_branch("gemini"))

    def test_unregister_worktree_ignores_symlink_alias_and_unreadable_gitdir(self):
        first = self.cleanup_worktree("codex")
        second = self.cleanup_worktree("gemini")
        # Turn `second` on disk into a link/junction pointing at `first`, so resolving `second`
        # would alias `first`, while `second`'s `.git/worktrees/<id>/gitdir` still names `second`.
        self.assertTrue(council._cleanup_tree(second))
        linked = False
        try:
            os.symlink(first, second, target_is_directory=True)
            linked = True
        except OSError:
            if os.name == "nt":
                import _winapi
                with contextlib.suppress(OSError):
                    _winapi.CreateJunction(str(first), str(second))
                    linked = True
        # Also inject a transient read failure on an unrelated entry under `.git/worktrees/`.
        bogus_adm = self.repo / ".git" / "worktrees" / "bogus-transient"
        bogus_adm.mkdir(parents=True)
        bogus_gitdir = bogus_adm / "gitdir"
        bogus_gitdir.write_text("vanishing\n")
        real_read_text = Path.read_text

        def flaky_read_text(path, *args, **kwargs):
            if path == bogus_gitdir:
                raise OSError("concurrent removal")
            return real_read_text(path, *args, **kwargs)

        ro = first / "readonly.txt"
        ro.write_text("ro")
        ro.chmod(stat.S_IREAD)
        with patch.object(Path, "read_text", flaky_read_text):
            code, out = self.cleanup("codex", discard=True)
        self.assertEqual(code, 0, out)
        self.assertIsNone(council._worktree_registration(self.repo, first))
        if linked:
            # `second`'s admin registration was NOT deleted as an alias of `first`.
            self.assertTrue((self.repo / ".git" / "worktrees" / "t1-gemini").is_dir())
            if getattr(second.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_DIRECTORY:
                os.rmdir(second)
            else:
                os.unlink(second)

    def test_review_dispatch_scales_utf8_diff_unless_timeout_is_explicit(self):
        config = council.DEFAULT_CONFIG
        for override, expected in ((None, 1800), (117, 117)):
            with self.subTest(override=override):
                args = council.build_parser().parse_args([
                    "review", "--member", "codex", "--brief", str(self.run_dir / "task.md"),
                    "--ignore-quota", "--ignore-auth", *(["--timeout", str(override)] if override else []),
                ])
                stderr = io.StringIO()
                result = council.RunResult(member="codex", ok=True, text="VERDICT: PASS", exit_code=0)
                with patch.object(council, "resolve_chairman", return_value="claude"), \
                        patch.object(council, "_diff_snapshot", return_value=("", "", "é" * (20 * 1024))), \
                        patch.object(council, "run_member", return_value=result) as dispatch, \
                        contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(council.cmd_run(args, config, "review"), 0)
                self.assertEqual(dispatch.call_args.args[5], expected)
                self.assertEqual(stderr.getvalue(), "" if override is not None else
                                 "codex: review timeout 1800s (scaled for a 40 KB diff); "
                                 "set any outer command timeout above it.\n")

    def test_review_round_runner_checks(self):
        # Rewriting an already-modified file in the main checkout is caught by content hash.
        (self.repo / "a.txt").write_text("dirty\n")
        STUB_REWRITE = "(Path.cwd().parents[2] / 'a.txt').write_text('dirtier\\n')"
        (self.bin / "stub.py").write_text(STUB.replace(
            'elif mode == "protected":', f'elif mode == "rewrite":\n    {STUB_REWRITE}\nelif mode == "protected":'))
        _, rec = self.run_task("rewrite")
        self.assertEqual(rec["status"], "VIOLATION")
        self.assertTrue(any("main checkout worktree" in v for v in rec["violations"]))

    def run_moving_refs(self, *refs):
        moves = "; ".join(f"subprocess.run(['git', '-C', str(Path.cwd().parents[2]), 'update-ref', "
                          f"{ref!r}, 'HEAD'], check=True)" for ref in refs)
        (self.bin / "stub.py").write_text(STUB.replace(
            'elif mode == "protected":', f'elif mode == "moverefs":\n    import subprocess; {moves}\n'
                                         'elif mode == "protected":'))
        _, rec = self.run_task("moverefs")
        for ref in refs:  # the stub really moved it
            self.assertEqual(council.git(self.repo, "rev-parse", ref), council.git(self.repo, "rev-parse", "HEAD"))
        return rec

    def test_background_prefetch_is_not_a_violation(self):
        old = council.git(self.repo, "commit-tree", "HEAD^{tree}", "-m", "old").strip()
        council.git(self.repo, "update-ref", "refs/prefetch/remotes/origin/main", old)
        rec = self.run_moving_refs("refs/prefetch/remotes/origin/main", "refs/prefetch/remotes/origin/new")
        self.assertEqual((rec["status"], rec["violations"]), ("DONE", []))

    def test_other_refs_stay_strict_next_to_a_prefetch(self):
        strict = ("refs/remotes/origin/main", "refs/prefetched/main", "refs/heads/refs/prefetch/main")
        rec = self.run_moving_refs("refs/prefetch/remotes/origin/main", *strict)
        self.assertEqual(rec["status"], "VIOLATION")
        self.assertEqual(sorted(rec["violations"]), sorted(f"ref {ref} changed during the run" for ref in strict))

    def test_rename_into_protected_path(self):
        (self.repo / "src").mkdir()
        (self.repo / "src" / "old.yml").write_text("x\n")
        sh(self.repo, "git", "add", ".")
        sh(self.repo, "git", "commit", "-qm", "add old")
        mv = ("(Path.cwd() / '.github').mkdir(exist_ok=True); "
              "(Path.cwd() / 'src' / 'old.yml').rename(Path.cwd() / '.github' / 'ci.yml')")
        (self.bin / "stub.py").write_text(STUB.replace(
            'elif mode == "protected":', f'elif mode == "rename":\n    {mv}\nelif mode == "protected":'))
        _, rec = self.run_task("rename")
        self.assertEqual(rec["status"], "VIOLATION")
        self.assertTrue(any(".github/ci.yml" in v for v in rec["violations"]))

    def test_continue_round(self):
        _, rec = self.run_task("good")
        self.assertEqual(rec["status"], "DONE")
        config = council.load_config()
        config["members"]["codex"].update(enabled=True, executable=self.stub("good"), extra_args=[])
        orig = council.ADAPTERS["codex"].build
        orig_auth = council.ADAPTERS["codex"].check_auth
        council.ADAPTERS["codex"].build = lambda self_, pf, ws, of, write=False, model=None, effort=None: (
            [self_.executable()], pf.read_text(encoding="utf-8"))
        council.ADAPTERS["codex"].check_auth = lambda self_: "stub authenticated"
        try:
            args = argparse.Namespace(member="codex", brief=str(self.run_dir / "task.md"), base=None,
                                      workspace=None, timeout=60, resume=True)
            self.assertEqual(council.cmd_task(args, config), 0)
        finally:
            council.ADAPTERS["codex"].build = orig
            council.ADAPTERS["codex"].check_auth = orig_auth

    def test_gate_requires_all_reviewers(self):
        verdict = {"member": "gemini", "verdict": "pass", "findings": [],
                   "fingerprint": council.diff_fingerprint(self.repo)}
        (self.run_dir / "gemini.verdict.json").write_text(json.dumps(verdict))
        config = council.load_config()
        gate = lambda req: council.cmd_gate(argparse.Namespace(dir=str(self.run_dir), workspace=None,
                                                               require=req), config)
        self.assertEqual(gate(None), 1)          # codex is enabled but has no verdict
        self.assertEqual(gate("gemini"), 0)      # cross-review: only the other member
        self.assertTrue((self.repo / ".council" / "approved.json").is_file())
        self.assertEqual(gate("codex,gemini"), 1)
        self.assertFalse((self.repo / ".council" / "approved.json").is_file())  # withdrawn

    def test_bypass_in_extra_args_refused(self):
        adapter = council.CodexAdapter({"executable": "codex", "extra_args": ["-s", "danger-full-access"]})
        with self.assertRaises(council.MemberUnavailable):
            adapter.executable()

    def test_claude_write_mode_and_unknown_worker_refused(self):
        code, rec = self.run_task("good", member="claude")
        self.assertEqual(code, 0)
        self.assertEqual(rec["status"], "DONE")
        self.assertEqual(rec["branch"], "council/t1-claude")
        bad_args = argparse.Namespace(member="bogus", brief=str(self.run_dir / "task.md"), base=None,
                                      workspace=None, timeout=60)
        self.assertEqual(council.cmd_task(bad_args, council.load_config()), 2)

    def test_task_id_isolates_subtasks_in_one_run_dir(self):
        config = council.load_config()
        for m in ("codex", "claude"):
            config["members"][m].update(enabled=True, executable=self.stub("good"), model=None, extra_args=[])
        patches = {}
        for m in ("codex", "claude"):
            patches[m] = (council.ADAPTERS[m].build, council.ADAPTERS[m].check_auth)
            council.ADAPTERS[m].check_auth = lambda self_: "stub ok"
            council.ADAPTERS[m].build = lambda self_, pf, ws, of, write=False, model=None, effort=None: (
                [self_.executable()], pf.read_text(encoding="utf-8"))
        try:
            a1 = argparse.Namespace(member="codex", task_id="step1", brief=str(self.run_dir / "task.md"),
                                    base=None, workspace=None, timeout=60)
            a2 = argparse.Namespace(member="claude", task_id="step2", brief=str(self.run_dir / "task.md"),
                                    base=None, workspace=None, timeout=60)
            self.assertEqual(council.cmd_task(a1, config), 0)
            self.assertEqual(council.cmd_task(a2, config), 0)
        finally:
            for m, (orig_b, orig_a) in patches.items():
                council.ADAPTERS[m].build = orig_b
                council.ADAPTERS[m].check_auth = orig_a
        r1 = json.loads((self.run_dir / "step1-codex.task.json").read_text())
        r2 = json.loads((self.run_dir / "step2-claude.task.json").read_text())
        self.assertEqual(r1["branch"], "council/t1-step1-codex")
        self.assertEqual(r2["branch"], "council/t1-step2-claude")
        council.cmd_cleanup(argparse.Namespace(dir=str(self.run_dir), member=None, task_id=None,
                                               workspace=None, discard=True), config)
        self.assertFalse(Path(r1["worktree"]).exists())
        self.assertFalse(Path(r2["worktree"]).exists())

    def test_helpers(self):
        self.assertTrue(council.glob_match("src/a/b.py", "src/**"))
        self.assertTrue(council.glob_match("council.config.json", "**/council.config.json"))
        self.assertTrue(council.glob_match("x/council.config.json", "**/council.config.json"))
        self.assertFalse(council.glob_match("lib/a.py", "src/**"))
        self.assertEqual(council.allowed_paths("## Allowed paths\n- `src/**`\n- x.txt\n## Next\n- no"),
                         ["src/**", "x.txt"])
        denied = "jetski: no output produced — a tool required the \"command\" permission that..."
        self.assertEqual(council.AGY_DENIED.search(denied).group(1), "command")


if __name__ == "__main__":
    unittest.main()
