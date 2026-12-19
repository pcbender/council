"""Requested work runs the real Swarm commands on a real run, with a stub worker and no subscription."""
import contextlib
import io
import json
import os
import subprocess
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_task_mode as fixtures
from test_task_mode import council
from test_swarm import ACCEPT, worker
import council_chair
import council_process
import council_swarm as swarm
import council_work
from council_session import Session

BRIEF = "# Task\nAdd hello.\n\n## Allowed paths\n- src/**\n"


class WorkTest(unittest.TestCase):
    stub = fixtures.TaskModeTest.stub
    tearDown = fixtures.TaskModeTest.tearDown

    def setUp(self):
        fixtures.TaskModeTest.setUp(self)
        self.session = Session.create(council, self.repo / ".council" / "sessions" / "s", self.repo, "ship",
                                      ["claude", "gemini", "codex"])
        with self.session._txn() as s:  # a running chair, without a supervisor
            s.update(state="RUNNING", epoch=1)
            s["lease"] = {"chair": "claude", "key": "k", "started": True, "acknowledged": True,
                          "since": time.time(), "renewed_at": time.time()}
        self.session.add_task("claude", 1, "Add hello!", "Add hello")  # not a valid Swarm task id
        repeats = patch("council_session.REPEATS", 1000)  # these tests repeat a failing step on purpose
        repeats.start()
        self.addCleanup(repeats.stop)

    def ask(self, kind, chair=None, epoch=None, **details):
        s = self.session.read()
        chair = chair or s["lease"]["chair"]
        epoch = s["epoch"] if epoch is None else epoch
        ident = self.session.request_work(chair, epoch, "Add hello!", kind, **details)
        with self.session._txn() as st:
            st["assignments"][ident].update(status="running")
        return ident

    def settle(self, ident, result):
        with self.session._txn() as s:
            s["assignments"][ident].update(status="reported", result=result)

    def hand_over(self, chair, epoch):
        with self.session._txn() as s:
            s.update(epoch=epoch, state="RUNNING", paused=False, transition=None)
            s["lease"] = {"chair": chair, "key": f"k-{epoch}", "started": True, "acknowledged": True,
                          "since": time.time(), "renewed_at": time.time()}

    def run_folder(self):
        return self.repo / ".council" / "runs" / self.session.read()["tasks"]["Add hello!"]["run"]

    def run_ledger(self):
        return council.load_ledger(self.run_folder())

    @contextlib.contextmanager
    def workers(self, *enabled):
        enabled = enabled or ("codex",)
        config = council.load_config()
        roster = []
        orig_run_member = council.run_member

        def run_member_or_review(member, prompt_file, workspace, run_dir, cfg, timeout, *, write=False, **kwargs):
            if write:
                return orig_run_member(member, prompt_file, workspace, run_dir, cfg, timeout, write=True, **kwargs)
            return council.RunResult(member=member, ok=True, text=json.dumps({"verdict": "pass"}))

        patches = contextlib.ExitStack()
        with patches:
            for name in enabled:
                config["members"][name].update(enabled=True, executable=self.stub("good"), extra_args=[])
                adapter = council.ADAPTERS[name]
                patches.enter_context(patch.object(adapter, "check_auth", return_value="stub"))
                patches.enter_context(patch.object(
                    adapter, "build", lambda obj, pf, ws, of, **kw: ([obj.executable()], pf.read_text(encoding="utf-8"))))
                row = worker(name, 10, 15)
                row["profiles"]["fast"] = dict(row["profiles"]["standard"])
                roster.append(row)
            patches.enter_context(patch.object(council, "load_config", return_value=config))
            patches.enter_context(patch.object(council, "run_member", side_effect=run_member_or_review))

            def command(core, checkout, *args, work_id=None):
                out = io.StringIO()
                env_ctx = patch.dict(os.environ, {"COUNCIL_SESSION_WORK": work_id}) if work_id else contextlib.nullcontext()
                with env_ctx, contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    code = core.dispatch(core.build_parser().parse_args(args), config)
                return code, out.getvalue()[-2000:]

            patches.enter_context(patch.object(council, "_roster", return_value=(roster, [], [])))
            patches.enter_context(patch.object(swarm, "offer", return_value=ACCEPT))
            patches.enter_context(patch.object(council, "_quota_preflight"))
            patches.enter_context(patch.object(council_work, "_council", command))
            yield config

    def step(self, kind, **details):
        ident = self.ask(kind, **details)
        council_work.main(str(self.session.folder), ident)
        result = council_work.Work(self.session).outcome(ident)
        self.settle(ident, result)
        return result

    def commit_fixture(self):
        """Real linked Git worktree, with the records normally left by dispatch and gate."""
        dispatch = self.ask("dispatch", member="any", tier="standard", brief=BRIEF)
        self.settle(dispatch, {"exit": 0})
        s = self.session.read()
        name = s["assignments"][dispatch]["run"]
        run = self.repo / ".council" / "runs" / name
        run.mkdir()
        wt = self.repo / ".council" / "worktrees" / f"{name}-swarm-change"
        fixtures.sh(self.repo, "git", "worktree", "add", "-qb", f"council/{wt.name}", str(wt))
        base = council._fingerprint_head(wt)
        (wt / "a.txt").write_bytes(b"hello\0world")
        fixtures.sh(wt, "git", "add", "a.txt")
        council.save_ledger(run, {
            "version": 1, "run_id": "rid", "checkout": str(self.repo), "chair": "claude", "epoch": 1,
            "chairs": ["claude"], "authors": ["codex"], "offer": None, "policy": {"votes": 1, "reviewers": []},
            "chair_events": [], "ops": [], "progress": {"git": {}}, "candidates": [], "worktrees": [str(wt)],
            "session": {"id": s["id"], "folder": ".council/sessions/s", "run": name},
        })
        fp = council.staged_fingerprint(wt)
        task = dict(id="change", unit="swarm-change", worker="codex", chair="claude", tier="standard", round=1,
                    state="approved", history=[], base=base, branch=f"council/{wt.name}", worktree=str(wt),
                    fingerprint=fp)
        (run / "swarm-change.json").write_text(json.dumps(task), encoding="utf-8")
        gate = dict(decision="pass", staged_fingerprint=fp, run_id="rid", epoch=1, session_id=s["id"], session_epoch=1)
        (run / "gate.json").write_text(json.dumps(gate), encoding="utf-8")
        return wt, run / "gate.json", base

    def test_commit_success_and_recovery_after_result_loss(self):
        wt, gate, base = self.commit_fixture()
        fp = council.staged_fingerprint(wt)
        tree = council.git(wt, "write-tree", check=True).strip()
        (wt / "a.txt").write_text("unstaged")
        ident = self.ask("commit", message="--amend\n\nA message with quotes \" and $HOME")
        with patch.object(council_work.subprocess, "run", wraps=council_work.subprocess.run) as run:
            result = council_work._step(council, self.session, ident)  # crash before main writes the result
        commits = [call for call in run.call_args_list if "commit-tree" in call.args[0]]
        self.assertEqual([call.args[0] for call in commits], [[council._git_executable(), "-C", str(wt),
                                                               "commit-tree", "--no-gpg-sign", tree, "-p", base,
                                                               "-F", "-"]])
        for call in run.call_args_list:
            self.assertGreater(call.kwargs.get("timeout") or 0, 0, call.args[0])
        self.assertTrue(commits[0].kwargs["input"].startswith(b"--amend\n"))
        self.assertIsNone(council_work.Work(self.session).outcome(ident))
        head = council._fingerprint_head(wt)
        self.assertRegex(head, r"^[0-9a-f]{40}([0-9a-f]{24})?$")
        self.assertEqual((result["exit"], result["commit"], result["gate"], result["gate_fingerprint"],
                          result["branch"]), (0, head, "PASS", fp, f"council/{wt.name}"))
        self.assertEqual(council.git(wt, "rev-parse", "HEAD^", "HEAD^{tree}").splitlines(), [base, tree])
        self.assertEqual(council.git(wt, "log", "-1", "--format=%B").strip(),
                         f'--amend\n\nA message with quotes " and $HOME\n\nCouncil-Work: {ident}\n'
                         f'Council-Session: {self.session.read()["id"]}')
        self.assertEqual((wt / "a.txt").read_text(), "unstaged")
        council_work.main(str(self.session.folder), ident)
        self.assertEqual(council_work.Work(self.session).outcome(ident)["commit"], head)
        self.assertEqual(council._fingerprint_head(wt), head)

        fixtures.sh(wt, "git", "add", "a.txt")
        fixtures.sh(wt, "git", "commit", "-qm", "later")
        later = council._fingerprint_head(wt)
        self.assertEqual(council_work._step(council, self.session, ident)["commit"], head)
        evidence = json.loads(gate.read_text())
        evidence["staged_fingerprint"] = council.staged_fingerprint(wt)
        gate.write_text(json.dumps(evidence))
        with self.assertRaisesRegex(ValueError, "gate fingerprint"):
            council_work._step(council, self.session, ident)
        self.assertEqual(council._fingerprint_head(wt), later)

    def test_commit_recovery_after_reconciling_interrupted_assignment(self):
        wt, _, base = self.commit_fixture()
        first = self.ask("commit", message="ship")
        published = council_work._step(council, self.session, first)
        self.assertIsNone(council_work.Work(self.session).outcome(first))
        with self.session._txn() as s:
            s["assignments"][first].update(status="interrupted", result={"error": "lost result"})
        self.session.reconcile("claude", 1, first, "Check Git for the original commit")
        second = self.ask("commit", message="retry")
        self.assertNotEqual(first, second)
        for status in ("closed", "interrupted", "reported"):
            with self.subTest(status=status):
                with self.session._txn() as s:
                    s["assignments"][first]["status"] = status
                self.assertEqual(council_work._step(council, self.session, second), published)
        self.assertEqual(council.git(wt, "rev-list", f"{base}..HEAD").splitlines(), [published["commit"]])

    def killed_commit(self, *, published, message="ship"):
        """A commit step whose process died just before or just after it published, and so left no result."""
        class Killed(BaseException):
            """Not an Exception, so that `main` writes no result, as when its process dies."""

        ident = self.ask("commit", message=message)
        fingerprint_git, write = council._fingerprint_git, council._write_utf8_atomic

        def die_at_publication(repo, *args):
            if args[0] == "update-ref" and not published:
                raise Killed
            return fingerprint_git(repo, *args)

        def die_at_the_result(target, text, **kwargs):
            if target == council_work._result_path(self.session.folder, ident):
                raise Killed
            return write(target, text, **kwargs)

        with patch.object(council, "_fingerprint_git", side_effect=die_at_publication), \
                patch.object(council, "_write_utf8_atomic", side_effect=die_at_the_result), self.assertRaises(Killed):
            council_work.main(str(self.session.folder), ident)

        # What its process host leaves: a spent key whose command ended. The engine had seen it start.
        self.session.work = work = council_work.Work(self.session)
        key = self.session.read()["assignments"][ident]["key"]
        entry = work.processes / council_process.token(key)
        entry.mkdir(parents=True)
        (entry / "host.json").write_text(json.dumps({"pid": 1, "created": 0}), encoding="utf-8")
        for flag in ("started", "exited", "done"):
            (entry / flag).touch()
        with self.session._txn() as s:
            s["assignments"][ident]["launched"] = True
        return ident

    def tick_work(self, ident):
        self.session._run_work(self.session.read())
        return self.session.read()["assignments"][ident]

    def assert_interrupted(self, row):
        self.assertEqual((row["status"], row["result"]),
                         ("interrupted", {"error": "it ended without a result", "lost": True}))

    def test_a_published_commit_whose_result_was_lost_is_recorded_whoever_is_chair_by_then(self):
        for chair in ("claude", "gemini"):  # the same chair after a restart, or its successor
            with self.subTest(chair):
                wt, _, base = self.commit_fixture()
                ident = self.killed_commit(published=True)
                head = council._fingerprint_head(wt)
                self.assertNotEqual(head, base)
                self.hand_over(chair, 2)
                row = self.tick_work(ident)
                self.assertEqual((row["status"], row["epoch"]), ("reported", 1))
                self.assertEqual({k: row["result"].get(k) for k in ("exit", "commit", "branch", "gate")},
                                 {"exit": 0, "commit": head, "branch": f"council/{wt.name}", "gate": "PASS"})
                self.assertEqual(row["result"]["gate_fingerprint"],
                                 json.loads((self.run_folder() / "gate.json").read_text())["staged_fingerprint"])
                host = council_chair.Host.__new__(council_chair.Host)
                host.session, host.chair, host.epoch = self.session, chair, 2
                host._operate({"op": "request_action", "task": "Add hello!", "action": "merge", "limit": "main"})
                self.assertEqual([(a["status"], a["commit"]) for a in self.session.read()["actions"]],
                                 [("queued", head)])
                self.assertEqual(council.git(wt, "rev-list", f"{base}..HEAD").split(), [head])
            self.tearDown()
            self.doCleanups()
            self.setUp()

    def test_a_commit_that_was_never_published_stays_interrupted_after_a_handover(self):
        wt, _, base = self.commit_fixture()
        ident = self.killed_commit(published=False)
        self.hand_over("gemini", 2)
        self.assert_interrupted(self.tick_work(ident))
        self.assertEqual(council._fingerprint_head(wt), base)

    def test_a_lost_commit_is_found_below_later_commits_but_not_on_a_rewritten_or_deleted_branch(self):
        for change, status in (("later", "reported"), ("rewritten", "interrupted"), ("deleted", "interrupted")):
            with self.subTest(change):
                wt, _, base = self.commit_fixture()
                ident = self.killed_commit(published=True)
                if change == "later":
                    fixtures.sh(wt, "git", "commit", "-q", "--allow-empty", "-m", "later")
                elif change == "rewritten":
                    fixtures.sh(wt, "git", "reset", "-q", "--soft", base)
                else:
                    fixtures.sh(wt, "git", "checkout", "-q", "--detach")
                    fixtures.sh(wt, "git", "branch", "-qD", f"council/{wt.name}")
                self.assertEqual(self.tick_work(ident)["status"], status)
            self.tearDown()
            self.doCleanups()
            self.setUp()

    def test_a_lost_commit_is_looked_for_only_once_nothing_of_the_step_runs(self):
        self.commit_fixture()
        ident = self.killed_commit(published=True)
        with patch.object(self.session.work, "stop", return_value=False), \
                patch.object(council, "_fingerprint_git", side_effect=AssertionError("too early")):
            row = self.tick_work(ident)
        self.assertEqual((row["status"], row["doubts"], row["result"]), ("running", 0, None))
        self.assertEqual(self.tick_work(ident)["status"], "reported")

    def test_an_unreadable_repository_is_asked_again_before_a_commit_counts_as_lost(self):
        self.commit_fixture()
        broken = subprocess.CalledProcessError(128, "git", "", "cannot read")
        ident = self.killed_commit(published=True)
        with patch.object(council, "_fingerprint_git", side_effect=broken):
            self.assertEqual([(r["status"], r["doubts"]) for r in (self.tick_work(ident), self.tick_work(ident))],
                             [("running", 1), ("running", 2)])
            with self.session._txn() as s:
                kept = dict(s["assignments"][ident])
            self.assert_interrupted(self.tick_work(ident))
        with self.session._txn() as s:  # Git answers at the last attempt instead
            s["assignments"][ident] = kept
        self.assertEqual(self.tick_work(ident)["status"], "reported")

    def test_a_damaged_publication_record_never_stands_for_a_commit(self):
        wt, _, _ = self.commit_fixture()
        ident = self.killed_commit(published=True)
        record = council_work._published_path(self.session.folder, ident)
        good = json.loads(record.read_text(encoding="utf-8"))
        with self.session._txn() as s:
            kept = dict(s["assignments"][ident])
        for text in ("", "[]", *(json.dumps({**good, **bad}) for bad in (
                {"commit": "HEAD"}, {"commit": None}, {"branch": "main"}, {"branch": None}))):
            with self.subTest(text[:60]):
                record.write_text(text, encoding="utf-8")
                with self.session._txn() as s:
                    s["assignments"][ident] = dict(kept)
                self.assert_interrupted(self.tick_work(ident))

    def test_a_retry_that_found_the_commit_and_lost_its_own_result_is_recorded_too(self):
        wt, _, base = self.commit_fixture()
        first = self.killed_commit(published=True)
        with patch.object(self.session.work, "recover", return_value=None):
            self.assert_interrupted(self.tick_work(first))
        self.session.reconcile("claude", 1, first, "try again")
        second = self.killed_commit(published=True, message="again")
        self.hand_over("gemini", 2)
        row = self.tick_work(second)
        self.assertEqual((row["status"], row["result"].get("commit")), ("reported", council._fingerprint_head(wt)))
        self.assertEqual(len(council.git(wt, "rev-list", f"{base}..HEAD").split()), 1)

    def test_commit_killed_before_it_publishes_is_made_once_by_the_next_assignment(self):
        wt, _, base = self.commit_fixture()
        branch = f"council/{wt.name}"
        first = self.killed_commit(published=False)
        work = self.session.work
        self.assertEqual(council.git(wt, "rev-parse", branch, check=True).strip(), base)
        self.session._run_work(self.session.read())
        row = self.session.read()["assignments"][first]
        self.assertEqual((row["status"], row["result"]),
                         ("interrupted", {"error": "it ended without a result", "lost": True}))

        self.session.reconcile("claude", 1, first, "The branch has no commit of it")
        second = self.ask("commit", message="ship")
        council_work.main(str(self.session.folder), second)
        result = work.outcome(second)
        self.assertEqual(result["exit"], 0, result)
        self.assertEqual(council.git(wt, "rev-list", f"{base}..{branch}", check=True).split(), [result["commit"]])
        self.assertEqual(council.git(wt, "log", "--format=%(trailers:key=Council-Work,valueonly)", branch,
                                     check=True).split(), [second])

    def test_commit_recovery_rejects_merge_with_same_first_parent_diff(self):
        wt, _, base = self.commit_fixture()
        ident = self.ask("commit", message="ship")
        tree = council.git(wt, "write-tree", check=True).strip()
        side = council.git(wt, "commit-tree", tree, "-p", base, "-m", "side", check=True).strip()
        merge = council.git(wt, "commit-tree", tree, "-p", base, "-p", side, "-m",
                            f"merge\n\nCouncil-Work: {ident}", check=True).strip()
        fixtures.sh(wt, "git", "update-ref", "HEAD", merge, base)
        with self.assertRaisesRegex(ValueError, "exactly one parent"):
            council_work._step(council, self.session, ident)
        self.assertEqual(council._fingerprint_head(wt), merge)

    def test_commit_requires_a_task_and_its_worktree(self):
        wt, gate, base = self.commit_fixture()
        task = gate.parent / "swarm-change.json"
        record = json.loads(task.read_text(encoding="utf-8"))
        task.unlink()
        self.assertIn("no submitted change", self.step("commit", message="ship")["error"])
        for worktree in (None, 1, str(self.repo)):
            with self.subTest(worktree=worktree):
                task.write_text(json.dumps(dict(record, worktree=worktree)), encoding="utf-8")
                error = self.step("commit", message="ship")["error"]
                self.assertIn("ValueError", error)
                self.assertIn("owned by the run" if worktree == str(self.repo) else "no submitted change", error)

        task.write_text(json.dumps(record), encoding="utf-8")
        txn = council.session_ledger_txn

        def remove_before_lock(run):
            task.unlink()
            return txn(run)

        with patch.object(council, "session_ledger_txn", side_effect=remove_before_lock):
            self.assertIn("no submitted change", self.step("commit", message="ship")["error"])
        self.assertEqual(council._fingerprint_head(wt), base)

    def test_commit_requires_matching_gate_and_unchanged_index(self):
        wt, gate, base = self.commit_fixture()
        evidence = json.loads(gate.read_text())
        gate.unlink()
        self.assertIn("gate.json", self.step("commit", message="ship")["error"])
        for field in ("run_id", "epoch", "session_id", "session_epoch"):
            with self.subTest(missing=field):
                gate.write_text(json.dumps({k: v for k, v in evidence.items() if k != field}))
                self.assertIn(field, self.step("commit", message="ship")["error"])
        for field, value in (("decision", "REVISE"), ("run_id", "other"), ("epoch", 2),
                             ("session_id", "other"), ("session_epoch", 3)):
            with self.subTest(field=field):
                gate.write_text(json.dumps({**evidence, field: value}))
                self.assertIn("PASS" if field == "decision" else field, self.step("commit", message="ship")["error"])
        gate.write_text(json.dumps(evidence))
        (wt / "a.txt").write_text("drift")
        fixtures.sh(wt, "git", "add", "a.txt")
        self.assertIn("fingerprint", self.step("commit", message="ship")["error"])
        self.assertEqual(council._fingerprint_head(wt), base)

    def test_commit_refusal_before_lazy_entry_preserves_approvals(self):
        wt, gate, base = self.commit_fixture()
        task = gate.parent / "swarm-change.json"
        record = dict(json.loads(task.read_text()), history=[{"action": "approve", "epoch": 1}])
        task.write_text(json.dumps(record))
        before = self.run_ledger()
        self.hand_over("gemini", 2)
        with patch.object(council, "session_enter") as enter:
            self.assertIn("gate again as the current chair", self.step("commit", message="ship")["error"])
            gate.write_text('{"decision":"REVISE"}')
            self.assertIn("PASS", self.step("commit", message="ship")["error"])
            gate.unlink()
            self.assertIn("gate.json", self.step("commit", message="ship")["error"])
            fixtures.sh(wt, "git", "switch", "--detach")
            self.assertIn("detached", self.step("commit", message="ship")["error"])
            enter.assert_not_called()
        self.assertEqual(self.run_ledger(), before)
        self.assertEqual(json.loads(task.read_text()), record)
        self.assertEqual(council._fingerprint_head(wt), base)

    def test_commit_requires_council_branch(self):
        wt, _, base = self.commit_fixture()
        fixtures.sh(wt, "git", "switch", "--detach")
        self.assertIn("detached", self.step("commit", message="ship")["error"])
        fixtures.sh(wt, "git", "switch", "-c", "feature")
        self.assertIn("council/", self.step("commit", message="ship")["error"])
        self.assertEqual(council._fingerprint_head(wt), base)

    def test_commit_pins_verified_tree_against_concurrent_staging(self):
        wt, _, base = self.commit_fixture()
        approved = council.git(wt, "write-tree", check=True).strip()
        check = council_work._check_tree

        def stage_late(*args):
            check(*args)
            (wt / "a.txt").write_text("another writer")
            fixtures.sh(wt, "git", "add", "a.txt")

        with patch.object(council_work, "_check_tree", side_effect=stage_late):
            result = self.step("commit", message="ship")
        self.assertEqual(result["exit"], 0, result)
        self.assertEqual(council.git(wt, "rev-parse", "HEAD^", "HEAD^{tree}").splitlines(), [base, approved])
        self.assertEqual(council.git(wt, "show", ":a.txt"), "another writer")

    def test_commit_refuses_branch_switch_during_preparation(self):
        wt, _, base = self.commit_fixture()
        check = council_work._check_tree

        def switch_late(*args):
            check(*args)
            fixtures.sh(wt, "git", "switch", "-c", "council/other")

        with patch.object(council_work, "_check_tree", side_effect=switch_late):
            self.assertIn("branch or HEAD changed", self.step("commit", message="ship")["error"])
        self.assertEqual(council._fingerprint_head(wt), base)

    def test_commit_branch_switch_after_last_authority_check(self):
        wt, _, base = self.commit_fixture()
        check = council.check_session_authority
        calls = 0

        def switch_at_update(*args, **kwargs):
            nonlocal calls
            state = check(*args, **kwargs)
            calls += 1
            if calls == 2:
                fixtures.sh(wt, "git", "switch", "main")
            return state

        with patch.object(council, "check_session_authority", side_effect=switch_at_update):
            result = self.step("commit", message="ship")
        self.assertEqual(council._fingerprint_head(wt), base)
        self.assertEqual(council.git(wt, "rev-parse", f"council/{wt.name}").strip(), base)
        self.assertIn("council/", result["error"])

    def test_commit_refuses_lease_expiring_during_final_branch_lookup(self):
        wt, _, base = self.commit_fixture()
        ident = self.ask("commit", message="ship")
        state = self.session.read()
        now = state["lease"]["renewed_at"]
        check = council.check_session_authority
        branch = council_work._commit_branch
        reads = 0

        def lookup(*args):
            nonlocal reads, now
            reads += 1
            if reads == 2:
                now += state["mandate"]["lease_seconds"]
            return branch(*args)

        def admit(*args, **kwargs):
            return check(*args, **kwargs, now=now)

        with patch.object(council_work, "_commit_branch", side_effect=lookup), \
                patch.object(council, "check_session_authority", side_effect=admit):
            with self.assertRaisesRegex(ValueError, "lease"):
                council_work._step(council, self.session, ident)
        self.assertEqual(council._fingerprint_head(wt), base)

    def test_commit_rechecks_authority(self):
        wt, _, base = self.commit_fixture()
        ident = self.ask("commit", message="ship")
        initial = self.session.read()
        # History and diff checks can outlast a lease, even while both locks are held.
        now = initial["lease"]["renewed_at"]
        times = iter([now, now + initial["mandate"]["lease_seconds"]])
        check = council.check_session_authority

        def admit(*args, **kwargs):
            return check(*args, **kwargs, now=next(times))

        with patch.object(council, "check_session_authority", side_effect=admit):
            with self.assertRaisesRegex(ValueError, "lease"):
                council_work._step(council, self.session, ident)
        self.assertEqual(council._fingerprint_head(wt), base)
        for update, reason in ((dict(paused=True), "paused"), (dict(epoch=2), "chair"),
                               (dict(lease=dict(initial["lease"], renewed_at=0)), "lease"),
                               (dict(released_runs=[initial["assignments"][ident]["run"]]), "released")):
            with self.subTest(reason=reason):
                with self.session._txn() as s:
                    s.update(initial, **update)
                with self.assertRaisesRegex(ValueError, reason):
                    council_work._step(council, self.session, ident)
                self.assertEqual(council._fingerprint_head(wt), base)

    def test_a_change_from_dispatch_to_gate(self):
        with self.workers():
            first = self.step("dispatch", member="any", tier="standard", brief=BRIEF)
            self.assertEqual((first["exit"], first["state"], first["worker"]), (0, "review", "codex"), first)
            self.assertIn("hello", Path(first["diff"]).read_text(encoding="utf-8"))
            stale = self.step("approve", fingerprint="0" * 64)
            self.assertEqual((stale["exit"], stale["state"]), (2, "review"))
            again = self.step("return", fingerprint=first["fingerprint"], text="--user-confirmed is not a flag here")
            self.assertEqual((again["exit"], again["round"]), (0, 2), again)
            done = self.step("approve", fingerprint=again["fingerprint"])
            self.assertEqual((done["exit"], done["state"]), (0, "approved"), done)
            gate = self.step("gate")
            self.assertNotEqual(gate["gate"], "pass")  # nobody independent has reviewed it
            self.assertEqual((gate["gate_fingerprint"], gate["state"]), (done["fingerprint"], "approved"), gate)
            with patch.object(council_work, "_council", return_value=(1, "Traceback")):
                self.assertIsNone(self.step("gate")["gate"])  # not the record of the gate before it
            with patch.object(council_work, "_facts", return_value={"state": None}):
                self.assertIn("no submitted change", self.step("gate")["error"])

    def test_text_and_numbers_from_workers_cannot_stop_the_session_from_saving(self):
        ident = self.ask("dispatch", member="any", tier="standard", brief=BRIEF)
        path = council_work._result_path(self.session.folder, ident)
        path.write_text('{"question": "a\\ud800b", "findings": [{"line": NaN, "\\udfff": -Infinity}], "round": 1}',
                        encoding="utf-8")
        result = council_work.Work(self.session).outcome(ident)
        self.settle(ident, result)
        self.assertEqual(self.session.read()["assignments"][ident]["result"],
                         {"question": "a?b", "findings": [{"line": None, "?": None}], "round": 1})

    def test_work_is_refused_when_its_brief_changed_or_its_run_has_another_chair(self):
        with self.workers():
            ident = self.ask("dispatch", member="any", tier="standard", brief=BRIEF)
            self.session.brief_path(ident).write_text(BRIEF + "- **\n", encoding="utf-8")
            council_work.main(str(self.session.folder), ident)
            result = council_work.Work(self.session).outcome(ident)
            self.assertIn("brief changed", result["error"])
            self.settle(ident, result)
            self.step("dispatch", member="any", tier="standard", brief=BRIEF)
            ident = self.ask("review")
            with self.session._txn() as s:
                s["assignments"][ident]["chair"] = "gemini"
            council_work.main(str(self.session.folder), ident)
            self.assertIn("does not hold the chair", council_work.Work(self.session).outcome(ident)["error"])

    def test_mid_worker_succession_and_pause_preserve_submission(self):
        for change in ("transfer", "pause"):
            with self.subTest(change=change):
                self.tearDown()
                self.setUp()
                with self.workers():
                    orig_task = council.cmd_task
                    calls = []

                    def during_task(args, config):
                        calls.append(args.member)
                        code = orig_task(args, config)
                        if change == "transfer":
                            self.hand_over("gemini", 2)
                        else:
                            self.session.pause(True)
                        return code

                    with patch.object(council, "cmd_task", side_effect=during_task):
                        res = self.step("dispatch", member="any", tier="standard", brief=BRIEF)
                    self.assertEqual((res["exit"], res["state"], res["worker"], calls), (0, "review", "codex", ["codex"]))
                    self.assertEqual(self.run_ledger()["chair"], "claude")

    def test_mid_review_succession_preserves_verdict_and_proof(self):
        with self.workers("claude", "gemini", "codex"):
            first = self.step("dispatch", member="claude", tier="fast", brief=BRIEF)
            self.assertEqual((first["exit"], first["state"], first["independent_review"]["verdict"]),
                             (0, "review", "pass"))
            # Run an explicit review where session transfers mid-run_member: proof must still save.
            orig_run = council.cmd_run

            def during_review(args, config, kind="review"):
                code = orig_run(args, config, kind=kind)
                self.hand_over("gemini", 2)
                return code

            with patch.object(council, "cmd_run", side_effect=during_review):
                rev = self.step("review")
            self.assertEqual((rev["exit"], rev["independent_review"]["epoch"], rev["independent_review"]["run_id"]),
                             (0, 1, self.run_ledger()["run_id"]))

    def test_lazy_entry_refusals_atomicity_and_succession_to_gate(self):
        with self.workers("claude", "gemini", "codex"):
            # claude chairs & authors fast task; gemini reviews at epoch 1; codex remains eligible.
            first = self.step("dispatch", member="claude", tier="fast", brief=BRIEF)
            self.assertEqual(first["state"], "review")
            done = self.step("approve", fingerprint=first["fingerprint"])
            self.assertEqual(done["state"], "approved")
            self.hand_over("gemini", 2)

            # Precondition failure before entry leaves run at claude epoch 1.
            bad_gate = self.ask("gate")
            with patch.object(council_work, "_facts", return_value={"state": None}):
                council_work.main(str(self.session.folder), bad_gate)
            err = council_work.Work(self.session).outcome(bad_gate)["error"]
            self.settle(bad_gate, {"error": err})
            self.assertIn("no submitted change", err)
            self.assertEqual((self.run_ledger()["chair"], self.run_ledger()["epoch"]), ("claude", 1))

            # Simulated crash inside session_enter leaves claude epoch 1 intact, then retry succeeds.
            rev_id = self.ask("review")
            with patch.object(council, "save_ledger", side_effect=RuntimeError("crash")):
                council_work.main(str(self.session.folder), rev_id)
            self.assertEqual((self.run_ledger()["chair"], self.run_ledger()["epoch"]), ("claude", 1))
            council_work.main(str(self.session.folder), rev_id)
            rev = council_work.Work(self.session).outcome(rev_id)
            self.settle(rev_id, rev)
            self.assertEqual((rev["exit"], rev["independent_review"]["reviewer"], rev["independent_review"]["epoch"]),
                             (0, "codex", 2))
            ledger = self.run_ledger()
            self.assertEqual((ledger["chair"], ledger["epoch"], ledger["chairs"]), ("gemini", 2, ["claude", "gemini"]))
            self.assertEqual(ledger["chair_events"][-1]["action"], "session")
            # Epoch 1 approval became void; gemini re-approves and gates cleanly.
            self.assertEqual(rev["state"], "review")
            reapproved = self.step("approve", fingerprint=first["fingerprint"])
            self.assertEqual((reapproved["exit"], reapproved["state"]), (0, "approved"))
            gated = self.step("gate")
            self.assertEqual((gated["exit"], gated["gate"], gated["gate_fingerprint"]),
                             (0, "pass", first["fingerprint"]))

            # Reviewer-exhaustion refusal: entering codex (last remaining reviewer) is refused without mutating ledger.
            self.hand_over("codex", 3)
            exhausted = self.step("gate")
            self.assertIn("0 eligible reviewer", exhausted["error"])
            self.assertEqual((self.run_ledger()["chair"], self.run_ledger()["epoch"]), ("gemini", 2))

    def test_same_chair_return_preserves_epoch_and_approvals(self):
        with self.workers("claude", "gemini", "codex"):
            first = self.step("dispatch", member="claude", tier="fast", brief=BRIEF)
            approved = self.step("approve", fingerprint=first["fingerprint"])
            self.assertEqual(approved["state"], "approved")
            self.hand_over("gemini", 2)  # gemini never touches this run
            self.hand_over("claude", 3)
            gated = self.step("gate")
            self.assertEqual((gated["exit"], gated["gate"], self.run_ledger()["epoch"]), (0, "pass", 1))
            committed = self.step("commit", message="Add hello")
            self.assertEqual(committed["exit"], 0, committed)
            self.assertEqual(committed["commit"], council._fingerprint_head(Path(first["worktree"])))

    def test_bound_run_refuses_hand_commands_wrong_kind_unbound_work_and_ollama_test_cmd(self):
        with self.workers("claude", "gemini", "codex"):
            first = self.step("dispatch", member="any", tier="standard", brief=BRIEF)
            run_name = self.session.read()["tasks"]["Add hello!"]["run"]
            run_dir = self.repo / ".council" / "runs" / run_name
            cfg = council.load_config()

            for argv in (
                ["chair", "offer", "--dir", str(run_dir), "--chairman", "claude", "--epoch", "1", "--to", "gemini", "--user-confirmed"],
                ["chair", "accept", "--dir", str(run_dir), "--chairman", "gemini", "--epoch", "1", "--user-confirmed"],
                ["chair", "cancel", "--dir", str(run_dir), "--chairman", "claude", "--epoch", "1", "--user-confirmed"],
                ["chair", "takeover", "--dir", str(run_dir), "--chairman", "claude", "--epoch", "1", "--to", "gemini", "--user-confirmed"],
                ["chair", "handoff", "--chairman", "claude", "--to", "gemini", "--notes", str(self.session.brief_path(next(iter(self.session.read()["assignments"])))), "--dir", str(run_dir), "--epoch", "1", "--user-confirmed"],
            ):
                with self.subTest(argv=argv[:2]):
                    with self.assertRaisesRegex(council.ChairError, "belongs to session"):
                        council._cmd_chair(council.build_parser().parse_args(argv), cfg)

            # Wrong-kind assignment and closed assignment replay refused.
            rev_id = self.ask("review")
            with patch.dict(os.environ, {"COUNCIL_SESSION_WORK": rev_id}):
                with self.assertRaisesRegex(council.ChairError, "cannot authorize approve"):
                    council.authorize(self.run_ledger(), council.build_parser().parse_args(
                        ["swarm", "approve", "--dir", str(run_dir), "--task-id", "change",
                         "--chairman", "claude", "--epoch", "1", "--fingerprint", first["fingerprint"]]),
                        op_kind="approve")
            self.settle(rev_id, {"state": "review"})
            with patch.dict(os.environ, {"COUNCIL_SESSION_WORK": rev_id}):
                with self.assertRaisesRegex(council.ChairError, "is not running"):
                    council.authorize(self.run_ledger(), council.build_parser().parse_args(
                        ["swarm", "review", "--dir", str(run_dir), "--task-id", "change",
                         "--chairman", "claude", "--epoch", "1"]), op_kind="review")

            # Unbound run with COUNCIL_SESSION_WORK refused.
            ordinary = self.repo / ".council" / "runs" / "ordinary"
            ordinary.mkdir(parents=True)
            self.assertEqual(council.dispatch(council.build_parser().parse_args(
                ["chair", "init", "--dir", str(ordinary), "--chairman", "claude", "--votes", "1"]), cfg), 0)
            with patch.dict(os.environ, {"COUNCIL_SESSION_WORK": rev_id}):
                with self.assertRaisesRegex(council.ChairError, "unbound or released"):
                    council.authorize(council.load_ledger(ordinary), council.build_parser().parse_args(
                        ["chair", "checkpoint", "--dir", str(ordinary), "--chairman", "claude", "--epoch", "1"]),
                        op_kind="checkpoint")

            # chair init --session refuses when session paused.
            self.session.add_task("claude", 1, "t2", "second task")
            paused_id = self.session.request_work("claude", 1, "t2", "dispatch", member="any",
                                                  tier="standard", brief=BRIEF)
            with self.session._txn() as st:
                st["assignments"][paused_id].update(status="running")
            self.session.pause(True)
            new_run = self.repo / ".council" / "runs" / self.session.read()["assignments"][paused_id]["run"]
            new_run.mkdir(parents=True)
            with patch.dict(os.environ, {"COUNCIL_SESSION_WORK": paused_id}):
                with self.assertRaisesRegex(council.ChairError, "paused"):
                    council._cmd_chair(council.build_parser().parse_args(
                        ["chair", "init", "--dir", str(new_run), "--chairman", "claude", "--votes", "1",
                         "--session", ".council/sessions/s"]), cfg)
            self.assertFalse((new_run / "chair.json").exists())

            # Ollama session-bound run disables brief ## Test command.
            self.session.pause(False)
            with self.workers("codex") as cfg_o:
                cfg_o["delegates"] = {"ollama": {"enabled": True, "model": "qwen"}}
                with patch.object(council, "run_ollama_task", return_value=council.RunResult(member="ollama", ok=False)) as mock_ol, \
                        patch.object(council, "_roster", return_value=([], [{"name": "ollama", "status": "ready", "usage": {"runs_5h": 0, "cooldown_remaining_s": 0}}], [])):
                    brief_with_test = run_dir / "ol-brief.md"
                    brief_with_test.write_text("# Task\n## Allowed paths\n- src/**\n\n## Test command\necho bad\n", encoding="utf-8")
                    with patch.dict(os.environ, {"COUNCIL_SESSION_WORK": paused_id}), \
                            patch.object(council, "authorize", return_value=self.session.read()), \
                            patch.object(council, "chair_operation", return_value=contextlib.nullcontext({"id": "op1", "epoch": 1, "run_id": "r", "workspace": str(self.repo)})), \
                            patch.object(council, "publishing", return_value=contextlib.nullcontext((self.run_ledger(), True))):
                        council.cmd_task(council.build_parser().parse_args(
                            ["task", "--member", "ollama", "--brief", str(brief_with_test),
                             "--chairman", "claude", "--epoch", "1", "--ignore-quota"]), cfg_o)
                    self.assertFalse(mock_ol.call_args.kwargs["allow_test_cmd"])

    def test_reconcile_op_and_resume_workers_stopped(self):
        with self.workers("claude", "codex", "gemini"):
            first = self.step("dispatch", member="claude", tier="fast", brief=BRIEF)
            run_name = self.session.read()["tasks"]["Add hello!"]["run"]
            run_dir = self.repo / ".council" / "runs" / run_name
            with council.ledger_txn(run_dir) as ledger:
                op = next(o for o in ledger["ops"] if o["kind"] == "task")
                op["status"] = "interrupted"
                council.save_ledger(run_dir, ledger)
            # Mark Swarm task running (without a completed generation-1 archive) to exercise --workers-stopped on resume.
            import shutil
            shutil.rmtree(run_dir / "checkpoints" / "change" / "1")
            task_path = run_dir / "swarm-change.json"
            t = swarm.read_task(council, task_path)
            t["state"] = "running"
            swarm.save(council, task_path, t)

            facts = council_work._facts(council, run_dir, self.session.folder / "work" / "f.diff")
            self.assertEqual([o["id"] for o in facts["pending_reconcile"]], [op["id"]])
            resumed_early = self.step("resume")
            self.assertEqual(resumed_early["exit"], 2)
            self.assertIn("reconcile", resumed_early["message"])
            rec = self.step("reconcile_op", op_id=op["id"], note="checked interrupted worktree")
            self.assertEqual((rec["exit"], rec["pending_reconcile"]), (0, []))
            resumed = self.step("resume")
            self.assertEqual((resumed["exit"], resumed["state"], resumed["round"]), (0, "review", 2))

    def test_ended_session_release_fences_and_enables_hand_commands(self):
        with self.workers("claude", "gemini", "codex"):
            first = self.step("dispatch", member="any", tier="standard", brief=BRIEF)
            run_name = self.session.read()["tasks"]["Add hello!"]["run"]
            run_dir = self.repo / ".council" / "runs" / run_name
            cfg = council.load_config()
            stale_id = self.ask("gate")
            self.settle(stale_id, {"state": "review"})
            self.session.cancel()
            self.session.release(run_name)

            # Delayed step with COUNCIL_SESSION_WORK on the released run is refused.
            with patch.dict(os.environ, {"COUNCIL_SESSION_WORK": stale_id}):
                with self.assertRaisesRegex(council.ChairError, "unbound or released"):
                    council.authorize(self.run_ledger(), council.build_parser().parse_args(
                        ["gate", "--dir", str(run_dir), "--chairman", "claude", "--epoch", "1",
                         "--workspace", first["worktree"]]), op_kind="gate")

            # Hand chair offer + accept now works on the released run.
            with patch.object(council, "probe_members", return_value={"gemini": {
                    "name": "gemini", "eligible": True, "reason": "", "last_success": 0.0, "auth": "ok", "quota": 1}}):
                self.assertEqual(council._cmd_chair(council.build_parser().parse_args(
                    ["chair", "offer", "--dir", str(run_dir), "--chairman", "claude", "--epoch", "1",
                     "--to", "gemini", "--user-confirmed"]), cfg), 0)
                offer_id = council.load_ledger(run_dir)["offer"]["id"]
                self.assertEqual(council._cmd_chair(council.build_parser().parse_args(
                    ["chair", "accept", "--dir", str(run_dir), "--chairman", "gemini", "--epoch", "1",
                     "--offer", offer_id, "--user-confirmed"]), cfg), 0)
            self.assertEqual((self.run_ledger()["chair"], self.run_ledger()["epoch"]), ("gemini", 2))

    def test_an_unexpected_error_still_gives_a_result(self):
        ident = self.ask("dispatch", member="any", tier="standard", brief=BRIEF)
        with patch.object(council_work, "_council", side_effect=TypeError("surprise")):
            council_work.main(str(self.session.folder), ident)
        self.assertEqual(council_work.Work(self.session).outcome(ident)["error"], "TypeError: surprise")

    def test_a_real_process_publishes_its_result_and_never_runs_twice(self):
        ident = self.ask("dispatch", member="any", tier="standard", brief=BRIEF)
        self.session.brief_path(ident).write_text("changed", encoding="utf-8")  # refused before any command runs
        work, row = council_work.Work(self.session), self.session.read()["assignments"][ident]
        self.assertFalse(work.alive(row["key"]))
        self.assertIsNone(work.outcome(ident))
        with patch.dict(os.environ, {"COUNCIL_SESSION_KEY": "chair-key"}):
            work.start(ident, row)
        deadline = time.time() + 60
        while work.alive(row["key"]) and time.time() < deadline:
            time.sleep(0.1)
        path = council_work._result_path(self.session.folder, ident)
        self.assertIn("brief changed", json.loads(path.read_text(encoding="utf-8"))["error"])
        path.unlink()
        work.start(ident, row)  # a repeat after a crash
        self.assertFalse(work.alive(row["key"]))
        self.assertIsNone(work.outcome(ident))
        self.assertTrue(work.stop(row["key"]))

    def test_commit_and_its_recovery_work_under_mnemonic_prefixes(self):
        fixtures.sh(self.repo, "git", "config", "diff.mnemonicPrefix", "true")
        wt, _, base = self.commit_fixture()
        self.assertIn("diff --git c/a.txt i/a.txt", council.git(wt, "diff", "--cached", "--binary"))
        first = self.ask("commit", message="ship")
        published = council_work._step(council, self.session, first)  # its result is lost
        self.assertEqual(published["commit"], council._fingerprint_head(wt))
        with self.session._txn() as s:
            s["assignments"][first].update(status="interrupted", result={"error": "lost result"})
        self.session.reconcile("claude", 1, first, "Check Git for the original commit")
        second = self.ask("commit", message="retry")
        self.assertEqual(council_work._step(council, self.session, second), published)
        self.assertEqual(council.git(wt, "rev-list", f"{base}..HEAD").splitlines(), [published["commit"]])

    def test_tree_check_leaves_the_index_alone_and_raises_when_git_fails(self):
        wt, _, base = self.commit_fixture()
        fp = council.staged_fingerprint(wt)
        tree = council.git(wt, "write-tree", check=True).strip()
        index = Path(council.git(wt, "rev-parse", "--path-format=absolute", "--git-path", "index", check=True).strip())
        before = index.read_bytes()
        council_work._check_tree(council, wt, base, tree, fp)
        with self.assertRaisesRegex(ValueError, "gate fingerprint"):
            council_work._check_tree(council, wt, base, f"{base}^{{tree}}", fp)
        with self.assertRaises(council_work.subprocess.CalledProcessError):
            council_work._check_tree(council, wt, base, "0" * 40, fp)
        self.assertEqual(index.read_bytes(), before)

    def test_commit_refuses_another_council_branch_at_the_same_base(self):
        wt, _, base = self.commit_fixture()
        fixtures.sh(wt, "git", "switch", "-c", "council/other")
        self.assertIn("branch or HEAD changed", self.step("commit", message="ship")["error"])
        self.assertEqual(council.git(wt, "rev-parse", "council/other", f"council/{wt.name}").splitlines(), [base, base])

    def test_commit_refuses_a_task_without_a_council_branch(self):
        wt, gate, base = self.commit_fixture()
        path = gate.parent / "swarm-change.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        records = [dict(record, branch=b) for b in (None, 1, "", "main")]
        records.append({k: v for k, v in record.items() if k != "branch"})
        for bad in records:
            with self.subTest(branch=bad.get("branch", "missing")):
                path.write_text(json.dumps(bad), encoding="utf-8")
                self.assertIn("no valid council/ branch", self.step("commit", message="ship")["error"])
        self.assertEqual(council._fingerprint_head(wt), base)

    def test_commit_refuses_a_worktree_of_another_repository(self):
        wt, gate, base = self.commit_fixture()
        branch, fp = f"council/{wt.name}", json.loads(gate.read_text())["staged_fingerprint"]
        is_link = council._is_link_or_reparse
        with patch.object(council, "_is_link_or_reparse", side_effect=lambda p: Path(p).name == ".git" or is_link(p)):
            self.assertIn("owned by the run", self.step("commit", message="ship")["error"])

        other = self.repo.parent / "other"
        fixtures.sh(self.repo.parent, "git", "clone", "-q", str(self.repo), str(other))
        fixtures.sh(self.repo, "git", "worktree", "remove", "--force", str(wt))

        def refused():
            (wt / "a.txt").write_bytes(b"hello\0world")
            fixtures.sh(wt, "git", "add", "a.txt")
            self.assertEqual(council.staged_fingerprint(wt), fp)  # everything else matches the gate
            self.assertIn("owned by the run", self.step("commit", message="ship")["error"])
            self.assertEqual(council._fingerprint_head(wt), base)

        with self.subTest("a worktree of another checkout"):
            fixtures.sh(other, "git", "worktree", "add", "-qb", branch, str(wt))
            refused()
        with self.subTest("a checkout of its own"):
            fixtures.sh(other, "git", "worktree", "remove", "--force", str(wt))
            fixtures.sh(self.repo.parent, "git", "clone", "-q", str(self.repo), str(wt))
            fixtures.sh(wt, "git", "switch", "-qC", branch, base)
            refused()

    def test_commit_assignment_cannot_enter_a_run(self):
        _, gate, _ = self.commit_fixture()
        ident = self.ask("commit", message="ship")
        before = self.run_ledger()
        with self.assertRaisesRegex(council.ChairError, "cannot authorize enter"):
            council.session_enter(gate.parent, "claude", ident)
        self.assertEqual(self.run_ledger(), before)


if __name__ == "__main__":
    unittest.main()
