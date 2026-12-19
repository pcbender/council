"""Automatic chairman succession with scripted agents and a fake clock: no CLI, network or quota is used."""
from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council  # noqa: E402
from council_session import Session, SessionError  # noqa: E402

HOUR = 3600


class World:
    """Pools and processes that exist outside Council, so they survive a runtime restart."""

    def __init__(self):
        self.now = 1_000_000.0
        self.pools = {}
        self.running = {}  # key -> process name
        self.used_keys = set()
        self.most_chairs = 0

    def chairs(self):
        return [p for p in self.running.values() if p.startswith("chair")]


class MockAgent:
    def __init__(self, world, name, *pools):
        self.world, self.name, self.pools = world, name, pools or (name,)
        for pool in self.pools:
            world.pools.setdefault(pool, {"used": 10, "resets_at": world.now + 5 * HOUR})
        self.auth, self.measured = "ok", True
        self.starts, self.silent, self.helpful, self.unstoppable, self.working = 0, False, True, False, True
        self.briefs, self.asked, self.broken, self.hook = [], [], "", None

    def status(self):
        pools = [{"id": p, **self.world.pools[p], "confidence": "measured"} for p in self.pools]
        return {"auth": self.auth, "pools": pools if self.measured else []}

    def start(self, brief, key):
        if self.broken == "before":
            raise OSError("no such program")
        if key not in self.world.used_keys:
            self.starts += 1
            self.briefs.append(json.loads(brief))
            self.world.used_keys.add(key)
            self.world.running[key] = f"chair-{self.name}-{self.starts}"
            self.world.most_chairs = max(self.world.most_chairs, len(self.world.chairs()))
        if self.hook:
            self.hook()
        if self.broken == "after":
            raise TimeoutError("spawned, then timed out")

    def alive(self, key):
        if self.broken == "alive":
            raise OSError("cannot tell")
        return key in self.world.running

    def request_checkpoint(self, key):
        self.asked.append(key)

    def stop(self, key):
        if not self.unstoppable:
            self.world.running.pop(key, None)
        return key not in self.world.running


class MockWork:
    """Runs requested work as processes of the same world, under the same one-key-one-process rule."""

    def __init__(self, world):
        self.world, self.results, self.starts = world, {}, []
        self.broken, self.unstoppable, self.hook = "", False, None

    def start(self, ident, row):
        if self.hook:
            self.hook("before")
        if self.broken == "start":
            raise OSError("no such program")
        if row["key"] not in self.world.used_keys:
            self.world.used_keys.add(row["key"])
            self.world.running[row["key"]] = "worker"
            self.starts.append(ident)
        if self.hook:
            self.hook("after")

    def alive(self, key):
        if self.broken == "alive":
            raise OSError("cannot tell")
        return key in self.world.running

    def stop(self, key, grace=5.0):
        if self.unstoppable:
            return False
        self.world.used_keys.add(key)
        self.world.running.pop(key, None)
        return True

    def outcome(self, ident):
        return self.results.get(ident)

    def recover(self, ident):
        return None

    def finish(self, session, ident, **result):
        self.world.running.pop(session.read()["assignments"][ident]["key"])
        if result:
            self.results[ident] = result


class SessionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve() / "repo"
        self.repo.mkdir()
        git = ["git", "-C", str(self.repo), "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run([*git, "init", "-q"], check=True, capture_output=True)
        (self.repo / "a.txt").write_text("a\n")
        subprocess.run([*git, "add", "."], check=True, capture_output=True)
        subprocess.run([*git, "commit", "-qm", "init"], check=True, capture_output=True)
        self.world = World()
        self.agents = {n: MockAgent(self.world, n) for n in ("a", "b", "c")}
        self.session = self.create("s1")
        self.work = self.session.work = MockWork(self.world)

    def create(self, name, **limits):
        return Session.create(council, self.repo / ".council" / "sessions" / name, self.repo, "ship the parser",
                              ["a", "b", "c"], constraints=["no new dependencies"],
                              clock=lambda: self.world.now, **limits)

    def test_a_save_waits_for_a_reader_to_close_the_file(self):
        replace, busy = council._replace_file, [PermissionError(13, "in use")] * 3

        def refuse_at_first(src, dst):
            if busy:
                raise busy.pop()
            replace(src, dst)

        with mock.patch("council._replace_file", refuse_at_first), mock.patch("council_session.time.sleep"):
            with self.session._txn() as s:
                s["decisions"].append("kept")
        self.assertEqual(self.session.read()["decisions"], ["kept"])

    def test_a_save_that_stays_refused_fails_and_keeps_the_old_state(self):
        before = self.session.read()
        with mock.patch("council._replace_file", side_effect=PermissionError(13, "in use")), \
                mock.patch("council_session.time.sleep"), self.assertRaises(PermissionError):
            with self.session._txn() as s:
                s["decisions"].append("lost")
        self.assertEqual(self.session.read(), before)
        self.assertEqual(list(self.session.folder.glob(".session.*.tmp")), [])

    def test_a_read_waits_for_a_save_to_finish(self):
        expected, read_text, busy = self.session.read(), Path.read_text, [PermissionError(13, "in use")] * 3

        def refuse_at_first(path, *args, **kwargs):
            if busy:
                raise busy.pop()
            return read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", refuse_at_first), mock.patch("council_session.time.sleep"):
            self.assertEqual(self.session.read(), expected)
        self.assertEqual(busy, [])

    # -- driving ---------------------------------------------------------------
    def step(self, seconds=1):
        """One runtime tick, then whatever live agents would do by themselves."""
        self.world.now += seconds
        state = self.session.tick(self.agents)
        s = self.session.read()
        lease = s["lease"]
        if lease and lease["started"] and lease["key"] in self.world.running:
            agent = self.agents[lease["chair"]]
            if agent.working:
                with contextlib.suppress(SessionError):
                    self.session.renew(lease["chair"], s["epoch"])
            if not lease["acknowledged"] and not agent.silent:
                self.session.acknowledge(lease["chair"], s["epoch"])
            if agent.helpful and (s["transition"] or {}).get("stage") == "CHECKPOINT":
                self.session.checkpoint(lease["chair"], s["epoch"], f"notes from {lease['chair']}")
        return state

    def until(self, state, limit=40, seconds=1):
        for _ in range(limit):
            if self.step(seconds) == state and not (state == "RUNNING" and self.session.read()["transition"]):
                return self.session.read()
        self.fail(f"never reached {state}: {json.dumps(self.session.read()['journal'][-6:], indent=1)}")

    def running_chair(self, name):
        s = self.until("RUNNING")
        self.assertEqual(s["lease"]["chair"], name)
        return name, s["epoch"]

    def exhaust(self, pool, used=95):
        self.world.pools[pool]["used"] = used

    def next_chair(self):
        """Run until the chair changes, then until it is running."""
        epoch = self.session.read()["epoch"]
        for _ in range(40):
            self.step()
            s = self.session.read()
            if s["epoch"] > epoch and s["state"] == "RUNNING":
                return s
        self.fail("no succession")

    def chairs(self):
        return [e["chair"] for e in self.session.read()["journal"] if e["event"] == "chair"]

    # -- succession --------------------------------------------------------------
    def test_proactive_succession_before_quota_runs_out(self):
        self.running_chair("a")
        self.exhaust("a", 91)
        s = self.next_chair()
        self.assertEqual((s["lease"]["chair"], s["epoch"]), ("b", 2))
        self.assertEqual(self.agents["b"].briefs[0]["last_checkpoint"]["notes"], "notes from a")
        self.assertEqual(self.world.chairs(), ["chair-b-1"])  # the retired chair is gone
        self.assertEqual(self.world.most_chairs, 1)

    def test_three_chairs_then_hibernate_then_resume_without_anyone_helping(self):
        self.running_chair("a")
        for pool, after in (("a", "b"), ("b", "c")):
            self.exhaust(pool)
            self.assertEqual(self.next_chair()["lease"]["chair"], after)
        for index, name in enumerate("abc"):
            self.world.pools[name]["resets_at"] = self.world.now + (3 - index) * HOUR  # c recovers first
        self.exhaust("c")
        s = self.until("HIBERNATING")
        self.assertIsNone(s["lease"])
        self.step()
        self.assertEqual(self.world.running, {})  # nothing runs, so nothing is spent, while it waits
        self.assertEqual(s["recovers_at"], self.world.pools["c"]["resets_at"])
        self.assertEqual(self.session.tick(self.agents), "HIBERNATING")
        self.world.now = s["recovers_at"]
        self.world.pools["c"] = {"used": 0, "resets_at": self.world.now + 5 * HOUR}
        s = self.next_chair()
        self.assertEqual((self.chairs(), s["epoch"]), (["a", "b", "c", "c"], 4))

    def test_chair_killed_without_warning(self):
        chair, epoch = self.running_chair("a")
        self.session.add_task(chair, epoch, "t1", "write it")
        self.session.record(chair, epoch, "decisions", "use a hand-written lexer")
        self.world.running.clear()
        s = self.next_chair()
        self.assertEqual(s["lease"]["chair"], "b")
        brief = self.agents["b"].briefs[0]  # no notes existed; the records carry the session
        self.assertEqual((brief["last_checkpoint"], brief["objective"], brief["constraints"], brief["decisions"]),
                         (None, "ship the parser", ["no new dependencies"], ["use a hand-written lexer"]))
        self.assertIn("t1", brief["tasks"])
        self.assertEqual(self.agents["a"].asked, [])

    def test_unhelpful_chair_is_replaced_after_a_time_limit(self):
        self.running_chair("a")
        self.agents["a"].helpful = False
        self.exhaust("a")
        for _ in range(6):
            self.step()
        self.assertEqual(self.session.read()["transition"]["stage"], "CHECKPOINT")
        self.world.now += 120
        self.assertEqual(self.next_chair()["lease"]["chair"], "b")

    def test_incomplete_handoff_moves_on_to_another_successor(self):
        self.running_chair("a")
        self.agents["b"].silent = True
        self.exhaust("a")
        while (self.session.read()["lease"] or {}).get("chair") != "b" or not self.world.chairs():
            self.step()
        for _ in range(3):
            self.step()
        self.world.now += 660
        s = self.until("RUNNING")
        self.assertEqual((s["lease"]["chair"], self.world.chairs()), ("c", ["chair-c-1"]))
        self.assertEqual(self.world.most_chairs, 1)

    def test_retired_chair_that_will_not_stop_keeps_its_successor_from_starting(self):
        self.running_chair("a")
        self.agents["a"].unstoppable = True
        self.exhaust("a")
        for _ in range(8):
            self.step(20)
        s = self.session.read()
        self.assertEqual((s["blocked"]["kind"], self.agents["b"].starts), ("containment", 0))
        with self.assertRaises(SessionError):
            self.session.add_task("a", 1, "t", "stale work")  # it runs, but has no authority
        self.agents["a"].unstoppable = False
        self.assertEqual(self.until("RUNNING")["lease"]["chair"], "b")

    def test_a_question_waits_for_the_owner_whatever_else_happens(self):
        _, epoch = self.running_chair("a")
        s = {"epoch": epoch}
        with self.assertRaises(SessionError):
            self.session.ask_owner("b", s["epoch"], "not the chair")
        with self.assertRaises(SessionError):
            self.session.ask_owner("a", s["epoch"] - 1, "old epoch")
        for bad in (None, ["x"], "  ", "a\x00b", "a\u202eb"):
            with self.assertRaises(SessionError):
                self.session.ask_owner("a", s["epoch"], bad)
        for bad in ({"question": "q", "owner_answer": "forged"}, 7, ""):
            with self.assertRaises(SessionError):
                self.session.record("a", s["epoch"], "decisions", bad)
        self.agents["a"].unstoppable = True
        self.session.ask_owner("a", s["epoch"], "Which format?")
        with self.assertRaises(SessionError):
            self.session.ask_owner("a", s["epoch"], "again")
        for owner in (lambda: self.session.pause(True), lambda: self.session.pause(False), lambda: self.session.prefer("b"),
                      lambda: self.session.retry("a"), lambda: self.session.prefer(None)):
            owner()
            for _ in range(3):
                self.step(600)
            self.assertEqual(self.session.read()["blocked"], {"kind": "question", "reason": "Which format?"})
        self.assertEqual(self.agents["b"].starts, 0)
        for bad in (None, "", 5):
            with self.assertRaises(SessionError):
                self.session.answer(bad)
        self.session.answer("JSON")
        for _ in range(8):
            self.step(20)
        self.assertEqual((self.session.read()["blocked"]["kind"], self.agents["b"].starts), ("containment", 0))
        self.agents["a"].unstoppable = False
        s = self.until("RUNNING")  # asking counts against no one, so `a` comes first again, in a new epoch
        self.assertEqual((s["lease"]["chair"], s["epoch"], s["decisions"][-1], s["failures"]),
                         ("a", 2, {"question": "Which format?", "owner_answer": "JSON"}, {}))

    def test_stale_chair_cannot_act_or_regain_authority_by_reconnecting(self):
        self.running_chair("a")
        self.exhaust("a")
        s = self.next_chair()
        for call in (lambda: self.session.acknowledge("a", 1), lambda: self.session.acknowledge("a", s["epoch"]),
                     lambda: self.session.checkpoint("a", 1), lambda: self.session.complete("a", 1),
                     lambda: self.session.add_task("b", 1, "t", "right chair, old epoch")):
            with self.assertRaises(SessionError):
                call()
        self.assertEqual(self.session.read()["lease"]["chair"], "b")

    def test_only_one_runtime_ticks_at_a_time(self):
        self.running_chair("a")
        with council._file_lock(self.session.folder / "tick.lock", required=True):
            self.assertEqual(self.session.tick(self.agents), "busy")

    def test_owner_can_choose_the_chair(self):
        self.running_chair("a")
        self.session.prefer("c")
        self.assertEqual(self.next_chair()["lease"]["chair"], "c")
        with self.assertRaises(SessionError):
            self.session.prefer("stranger")

    def test_a_choice_that_must_wait_is_explained_and_applies_later(self):
        self.running_chair("a")
        self.world.pools["c"]["used"] = 89.4240252673626  # enough for a chair at work, too much for a new one
        self.session.prefer("c")
        for _ in range(3):
            self.step()
        s = self.session.read()
        self.assertEqual((s["state"], s["lease"]["chair"], s["override"]), ("RUNNING", "a", "c"))
        self.assertRegex(s["resources"]["c"]["reason"], r" at 89\.42%, limit 85%$")
        self.world.pools["c"]["used"] = 5
        self.assertEqual(self.next_chair()["lease"]["chair"], "c")

    def with_run(self, chairs=("a",), authors=(), *, run_name="r1", task="t1"):
        """An open task whose run ledger is a stand-in: these chairs cannot chair a real run."""
        if task not in self.session.read()["tasks"]:
            self.session.add_task("a", 1, task, f"task {task}")
        ledger = {
            "version": 1, "run_id": "rid", "checkout": str(self.repo), "chair": chairs[-1],
            "epoch": len(chairs), "chairs": list(chairs), "authors": list(authors), "offer": None,
            "policy": {"votes": 1, "reviewers": []}, "chair_events": [], "ops": [], "progress": {"git": {}},
            "candidates": [], "worktrees": [],
            "session": {"id": self.session.read()["id"], "folder": f".council/sessions/{self.session.folder.name}",
                        "run": run_name},
        }
        with self.session._txn() as s:
            s["tasks"][task]["run"] = run_name
        folder = self.repo / ".council" / "runs" / run_name
        folder.mkdir(parents=True, exist_ok=True)
        council.save_ledger(folder, ledger)
        (folder / "swarm-change.json").write_text("{}", encoding="utf-8")  # its task began
        return ledger

    def test_a_run_that_never_began_needs_no_reviewers(self):
        self.running_chair("a")
        self.with_run(chairs=("a",), authors=("b",))
        ledger = {"chairs": ["a"], "authors": ["b"], "policy": {"votes": 1}}
        with mock.patch.object(council, "load_ledger", return_value=ledger):
            self.assertEqual(self.session._needed_reviewers(self.session.read()), ["c"])
            (self.repo / ".council" / "runs" / "r1" / "swarm-change.json").unlink()
            self.assertEqual(self.session._needed_reviewers(self.session.read()), [])

    def test_selection_spares_a_member_a_change_still_needs_as_its_reviewer(self):
        self.running_chair("a")
        self.with_run(chairs=("a",), authors=("b",))
        self.world.pools["b"]["used"], self.world.pools["c"]["used"] = 50, 5
        self.exhaust("a")
        ledger = {"chairs": ["a"], "authors": ["b"], "policy": {"votes": 1}}
        with mock.patch.object(council, "load_ledger", return_value=ledger):
            s = self.next_chair()
        self.assertEqual((s["reviewers"], s["lease"]["chair"]), (["c"], "b"))  # c would be chosen otherwise

    def test_a_reviewer_that_is_the_last_one_left_comes_before_one_of_several(self):
        self.running_chair("a")
        self.with_run(chairs=("a",), authors=("b",), run_name="r1", task="t1")
        self.with_run(chairs=("a",), authors=(), run_name="r2", task="t2")
        ledgers = {"r1": {"chairs": ["a"], "authors": ["b"]}, "r2": {"chairs": ["a"], "authors": []}}
        with mock.patch.object(council, "load_ledger",
                               lambda folder: {**ledgers[folder.name], "policy": {"votes": 1}}):
            self.assertEqual(self.session._needed_reviewers(self.session.read()), ["c"])
            with self.session._txn() as s:
                s["released_runs"] = ["r1"]
            self.assertEqual(self.session._needed_reviewers(self.session.read()), ["b", "c"])
            ledgers["r2"]["authors"] = ["b"]
            self.assertEqual(self.session._needed_reviewers(self.session.read()), ["c"])

    # -- resources -----------------------------------------------------------------
    def test_members_on_one_pool_are_exhausted_together(self):
        self.agents = {"a": MockAgent(self.world, "a", "shared"), "b": MockAgent(self.world, "b", "shared"),
                       "c": MockAgent(self.world, "c", "other")}
        self.running_chair("a")
        self.exhaust("shared")
        self.assertEqual(self.next_chair()["lease"]["chair"], "c")
        self.assertEqual(self.agents["b"].starts, 0)

    def test_unknown_quota_is_used_only_after_measured_quota(self):
        self.agents["a"].measured = False
        self.exhaust("b", 80)  # measured, but busier than c
        self.running_chair("c")
        self.exhaust("c")
        self.assertEqual(self.next_chair()["lease"]["chair"], "b")
        self.exhaust("b")
        self.assertEqual(self.next_chair()["lease"]["chair"], "a")

    def test_expired_logins_block_for_the_owner_and_recover_by_themselves(self):
        for agent in self.agents.values():
            agent.auth = "expired"
        s = self.until("BLOCKED")
        self.assertIn("login expired", s["blocked"]["reason"])
        self.agents["b"].auth = "ok"
        self.world.now += 900
        self.assertEqual(self.until("RUNNING")["lease"]["chair"], "b")

    # -- the runtime dies ------------------------------------------------------------
    def test_runtime_restart_at_every_write_recovers_with_one_chair(self):
        """Crash just before and just after each state write of a full succession, then tick from disk."""
        class Crash(BaseException):
            pass

        points = 0
        for after in (False, True):
            for crash_at in range(1, 60):
                self.world = World()
                self.agents = {n: MockAgent(self.world, n) for n in ("a", "b", "c")}
                self.session = self.create(f"crash-{after}-{crash_at}")
                self.running_chair("a")
                self.exhaust("a")
                real, count = Session._save, [0]

                def save(this, s):
                    count[0] += 1
                    if count[0] == crash_at and not after:
                        raise Crash
                    real(this, s)
                    if count[0] == crash_at:
                        raise Crash

                crashed = False
                Session._save = save
                try:
                    self.next_chair()
                except Crash:
                    crashed = True
                finally:
                    Session._save = real
                self.session = Session(council, self.session.folder, lambda: self.world.now)
                s = self.session.read()
                if s["epoch"] == 1 or s["state"] != "RUNNING":
                    s = self.next_chair() if s["epoch"] == 1 else self.until("RUNNING")
                with self.subTest(after=after, crash_at=crash_at):
                    self.assertEqual((s["lease"]["chair"], s["epoch"], self.chairs()), ("b", 2, ["a", "b"]))
                    self.assertEqual((self.world.chairs(), self.world.most_chairs), (["chair-b-1"], 1))
                if not crashed:
                    break
                points += 1
        self.assertGreater(points, 20)

    # -- work --------------------------------------------------------------------------
    def ask_work(self, chair, epoch, task="t1", member="openrouter"):
        if task not in self.session.read()["tasks"]:
            self.session.add_task(chair, epoch, task, task)
        return self.session.request_work(chair, epoch, task, "dispatch", member=member, tier="fast", brief="do it")

    def row(self, ident):
        return self.session.read()["assignments"][ident]

    def created(self, ident):
        """What `swarm init` leaves for a dispatch: these tests never run the real command."""
        row = self.row(ident)
        folder = self.repo / ".council" / "runs" / row["run"]
        folder.mkdir(parents=True, exist_ok=True)
        ledger = {
            "version": 1, "run_id": "rid", "checkout": str(self.repo), "chair": row["chair"],
            "epoch": 1, "chairs": [row["chair"]], "authors": [], "offer": None,
            "policy": {"votes": 1, "reviewers": []}, "chair_events": [], "ops": [], "progress": {"git": {}},
            "candidates": [], "worktrees": [],
            "session": {"id": self.session.read()["id"], "folder": f".council/sessions/{self.session.folder.name}",
                        "run": row["run"]},
        }
        council.save_ledger(folder, ledger)

    def test_uncommitted_work_and_assignments_survive_succession(self):
        chair, epoch = self.running_chair("a")
        for idx, t in enumerate(("t1", "t2", "t3"), 1):
            self.with_run(chairs=("a",), run_name=f"r{idx}", task=t)
        one, two, done = (self.session.request_work(chair, epoch, t, "review") for t in ("t1", "t2", "t3"))
        self.step()
        (self.repo / "a.txt").write_text("uncommitted\n")
        self.exhaust("a")
        self.step()
        with self.assertRaises(SessionError):
            self.ask_work(chair, epoch, "t4")  # quiesced
        self.work.finish(self.session, two)
        self.work.finish(self.session, done, state="review")  # while nobody holds the chair
        s = self.next_chair()
        self.assertEqual((self.repo / "a.txt").read_text(), "uncommitted\n")
        self.assertEqual(s["workspace"], council.git_state(self.repo))
        self.assertEqual([s["assignments"][i]["status"] for i in (one, two, done)],
                         ["running", "interrupted", "reported"])
        self.work.finish(self.session, one, state="review")
        self.step()
        self.assertEqual(self.row(one)["result"], {"state": "review"})
        with self.assertRaisesRegex(SessionError, "reconcile"):
            self.session.request_work("b", s["epoch"], "t2", "review")
        self.session.reconcile("b", s["epoch"], two, "worktree was empty")
        again = self.session.request_work("b", s["epoch"], "t2", "review")
        self.assertEqual(self.row(again)["run"], self.row(two)["run"])
        self.assertEqual(self.work.starts, [one, two, done])

    def test_work_starts_after_its_key_is_recorded_and_the_next_step_continues_its_run(self):
        chair, epoch = self.running_chair("a")
        first = self.ask_work(chair, epoch)
        self.assertEqual((self.row(first)["status"], self.work.starts), ("requested", []))
        self.work.hook = lambda when: self.assertEqual(self.row(first)["status"], "running")
        self.step()
        self.assertEqual(self.session.brief_path(first).read_text(encoding="utf-8"), "do it")
        with self.assertRaisesRegex(SessionError, "reconciled"):
            self.session.request_work(chair, epoch, "t1", "review")
        self.work.finish(self.session, first, state="review", fingerprint="f1")
        self.step()
        self.created(first)
        second = self.session.request_work(chair, epoch, "t1", "approve", fingerprint="f1")
        self.assertEqual((self.row(first)["status"], self.row(second)["run"]), ("closed", self.row(first)["run"]))

    def test_a_helper_that_outlives_its_step_does_not_hold_the_result_back(self):
        chair, epoch = self.running_chair("a")
        ident = self.ask_work(chair, epoch)
        self.step()
        self.work.results[ident] = {"state": "review"}  # its process tree is still there
        self.step()
        self.assertEqual((self.row(ident)["status"], self.row(ident)["key"] in self.world.running), ("reported", False))
        self.assertNotIn("leftover", self.row(ident)["result"])
        self.created(ident)
        ident = self.session.request_work(chair, epoch, "t1", "review")
        self.step()
        self.work.results[ident], self.work.unstoppable = {"state": "review"}, True
        self.step()
        self.assertIn("could not be stopped", self.row(ident)["result"]["leftover"])

    def test_the_owner_may_pause_or_cancel_while_work_is_handled(self):
        chair, epoch = self.running_chair("a")
        self.with_run(chairs=("a",), run_name="r1", task="t1")
        self.with_run(chairs=("a",), run_name="r2", task="t2")
        first = self.session.request_work(chair, epoch, "t1", "review")
        second = self.session.request_work(chair, epoch, "t2", "review")
        self.exhaust("a")
        self.work.hook = lambda when: self.session.pause() if when == "after" else None
        self.assertEqual(self.session.tick(self.agents), "RUNNING")  # the quota is gone, but nothing moves
        self.assertEqual((self.work.starts, self.row(second)["status"]), ([first], "requested"))
        self.assertIsNone(self.session.read()["transition"])
        self.session.pause(False)
        self.work.hook = lambda when: self.session.cancel() if when == "before" else None
        self.assertEqual(self.session.tick(self.agents), "STOPPING")
        self.assertEqual(self.session.tick(self.agents), "CANCELLED")
        self.assertEqual(self.world.running, {})

    def test_a_pause_after_the_claim_keeps_the_work_from_starting(self):
        chair, epoch = self.running_chair("a")
        ident = self.ask_work(chair, epoch)
        step = self.session._work_step
        self.session._work_step = lambda ident: (self.session.pause(), step(ident))[1]
        self.step()
        self.assertEqual((self.row(ident)["status"], self.work.starts), ("running", []))
        self.session._work_step = step
        self.session.pause(False)
        self.step()
        self.assertEqual(self.work.starts, [ident])

    def test_work_that_is_gone_without_proof_is_not_called_lost(self):
        chair, epoch = self.running_chair("a")
        ident = self.ask_work(chair, epoch)
        self.step()
        self.work.finish(self.session, ident)  # no result, and something may have escaped
        self.work.unstoppable = True
        self.step()
        self.assertEqual(self.row(ident)["status"], "running")
        self.work.unstoppable = False
        self.step()
        self.assertEqual(self.row(ident)["status"], "interrupted")

    def test_a_request_states_exactly_its_details(self):
        chair, epoch = self.running_chair("a")
        self.session.add_task(chair, epoch, "t1", "t1")
        good = {"member": "gemini", "tier": "fast", "brief": "x"}
        for kind, details in (("merge", {}), ("dispatch", {**good, "epoch": "2"}), ("dispatch", {"member": "gemini"}),
                              ("dispatch", {**good, "brief": " "}), ("dispatch", {**good, "tier": 1}),
                              ("review", {}), ("answer", {"text": "x" * 20_001})):
            with self.subTest(kind=kind, details=str(details)[:60]), self.assertRaises(SessionError):
                self.session.request_work(chair, epoch, "t1", kind, **details)
        with self.assertRaises(SessionError):
            self.session.request_work(chair, epoch - 1, "t1", "dispatch", **good)
        self.assertEqual(self.session.read()["assignments"], {})

    def test_runtime_that_dies_around_a_launch_starts_the_work_once(self):
        class Died(BaseException):
            pass

        for moment in ("before", "after"):
            with self.subTest(moment=moment):
                chair, epoch = ("a", 1) if self.session.read()["lease"] else self.running_chair("a")
                ident = self.ask_work(chair, epoch, f"t-{moment}")

                def die(when):
                    if when == moment:
                        raise Died

                self.work.hook = die
                with self.assertRaises(Died):
                    self.step()
                self.work.hook = None
                self.session = Session(council, self.session.folder, lambda: self.world.now, self.work)
                self.step()
                self.step()
                self.assertEqual((self.row(ident)["status"], self.row(ident)["launched"]), ("running", True))
                self.assertEqual(self.work.starts.count(ident), 1)
                self.work.finish(self.session, ident, state="review")
                self.step()

    def test_write_steps_serialize_across_runs_while_reads_run_together(self):
        chair, epoch = self.running_chair("a")
        self.with_run(chairs=("a",), run_name="r2", task="t2")
        write_id = self.ask_work(chair, epoch, "t1")
        read_id = self.session.request_work(chair, epoch, "t2", "review")
        self.step()
        self.assertEqual((self.row(write_id)["status"], self.row(read_id)["status"]), ("running", "requested"))
        self.work.finish(self.session, write_id, state="review")
        self.step()
        self.assertEqual(self.row(read_id)["status"], "running")

    def test_commit_requires_plain_text_before_recording_work(self):
        chair, epoch = self.running_chair("a")
        self.with_run()
        before = self.session.read()["assignments"]
        for message in ("ship\0more", "ship\x1b[0m", "ship\u202eexe"):
            with self.subTest(message=message), self.assertRaisesRegex(SessionError, "plain text"):
                self.session.request_work(chair, epoch, "t1", "commit", message=message)
        self.assertEqual(self.session.read()["assignments"], before)

    def test_commit_serializes_with_writes_on_other_runs(self):
        chair, epoch = self.running_chair("a")
        self.with_run()
        self.with_run(run_name="r3", task="t3")
        for details in ({}, {"message": "ok", "branch": "main"}):
            with self.assertRaises(SessionError):
                self.session.request_work(chair, epoch, "t1", "commit", **details)
        commit = self.session.request_work(chair, epoch, "t1", "commit", message="ship")
        other = self.ask_work(chair, epoch, "t2")
        review = self.session.request_work(chair, epoch, "t3", "review")
        self.step()
        self.assertEqual(self.row(commit)["details"], {"message": "ship"})
        self.assertEqual((self.row(commit)["status"], self.row(other)["status"]), ("running", "requested"))
        self.assertEqual(self.row(review)["status"], "requested")
        self.work.finish(self.session, commit, exit=0, commit="a" * 40)
        self.step()
        self.assertEqual(self.row(other)["status"], "running")

    def test_a_task_whose_dispatch_created_no_run_is_dispatched_again_and_existing_run_refuses_redispatch(self):
        chair, epoch = self.running_chair("a")
        ident = self.ask_work(chair, epoch, "t1")
        self.step()
        self.work.finish(self.session, ident, error="swarm init failed")
        self.step()
        with self.assertRaisesRegex(SessionError, "dispatch it again"):
            self.session.request_work(chair, epoch, "t1", "review")
        again = self.ask_work(chair, epoch, "t1")
        self.assertNotEqual(self.row(again)["run"], self.row(ident)["run"])
        self.step()
        self.work.finish(self.session, again, state="review")
        self.step()
        self.created(again)
        (self.repo / ".council" / "runs" / self.row(again)["run"] / "swarm-change.json").write_text("{}")
        with self.assertRaisesRegex(SessionError, "already has run"):
            self.ask_work(chair, epoch, "t1")

    def test_a_task_whose_run_never_began_is_dispatched_again(self):
        chair, epoch = self.running_chair("a")
        ident = self.ask_work(chair, epoch, "t1")
        self.step()
        self.created(ident)  # the run was opened, then Swarm refused the task
        self.work.finish(self.session, ident, exit=2, message="refused", leftover=True)
        self.step()
        again = self.ask_work(chair, epoch, "t1")  # accepted at once, so the chair can wait for it
        with mock.patch.object(self.work, "stop", return_value=False):
            self.step()
        self.assertEqual(self.row(again)["status"], "requested")  # what the first left behind still runs
        self.step()
        self.step()
        self.assertEqual(self.row(again)["status"], "running")
        self.assertNotEqual(self.row(again)["run"], self.row(ident)["run"])
        self.assertEqual(self.session.read()["tasks"]["t1"]["run"], self.row(again)["run"])

    def test_a_step_that_keeps_failing_is_not_repeated_without_end(self):
        chair, epoch = self.running_chair("a")
        self.with_run()

        def attempt(result, text="again"):
            ident = self.session.request_work(chair, epoch, "t1", "return", fingerprint="f", text=text)
            self.step()
            self.work.finish(self.session, ident, **result)
            self.step()

        def refused():
            before = self.session.read()["assignments"]
            with self.assertRaisesRegex(SessionError, "failed 3 times.*reason 3"):
                self.session.request_work(chair, epoch, "t1", "return", fingerprint="f", text="again")
            self.assertEqual(self.session.read()["assignments"], before)

        for n in (1, 2, 3):  # the texts differ, for example in a temporary path
            attempt(dict(error=f"reason {n}"))
        refused()
        attempt(dict(error="reason"), text="something else")  # another step is another attempt
        for n in (1, 2):
            attempt(dict(exit=2, message=f"reason {n}", fingerprint="f1"))
        attempt(dict(exit=2, message="stopped early", fingerprint="f2"))  # the staged work advanced
        for n in (1, 2, 3):
            attempt(dict(exit=2, message=f"reason {n}", fingerprint="f3"))
        refused()
        with self.session._txn() as s:  # the same chair, chosen again later, may try once more
            s["epoch"] = s["lease"]["epoch"] = epoch + 1
        again = self.session.request_work(chair, epoch + 1, "t1", "return", fingerprint="f", text="again")
        with self.session._txn() as s:
            del s["assignments"][again]
            s["epoch"] = s["lease"]["epoch"] = epoch
        self.world.now += 901  # what stood in the way may be gone by now
        with self.session._txn() as s:
            s["lease"]["renewed_at"] = self.world.now
        self.session.request_work(chair, epoch, "t1", "return", fingerprint="f", text="again")

    def test_a_lost_result_does_not_count_as_a_failure_without_progress(self):
        chair, epoch = self.running_chair("a")
        self.with_run()
        for result in (dict(error="busy"), dict(error="no worker"), {}):  # the last one crashed, perhaps after a save
            ident = self.session.request_work(chair, epoch, "t1", "resume")
            self.step()
            self.work.finish(self.session, ident, **result)
            self.step()
        self.assertEqual(self.session.read()["assignments"][ident]["status"], "interrupted")
        self.session.reconcile(chair, epoch, ident, "it had saved a checkpoint")
        self.session.request_work(chair, epoch, "t1", "resume")

    def test_a_start_that_was_not_recorded_does_not_count_as_a_failure_without_progress(self):
        chair, epoch = self.running_chair("a")
        self.with_run()
        for _ in range(2):
            ident = self.session.request_work(chair, epoch, "t1", "resume")
            self.step()
            self.work.finish(self.session, ident, error="busy")
            self.step()
        ident = self.session.request_work(chair, epoch, "t1", "resume")
        self.step()
        self.work.finish(self.session, ident)
        with self.session._txn() as s:  # the supervisor died before it recorded the start
            s["assignments"][ident]["launched"] = False

        def pause(_):  # the owner pauses between the two looks at the session
            with self.session._txn() as s:
                s["paused"] = True

        with mock.patch.object(self.work, "outcome", pause):
            self.step()
        with self.session._txn() as s:
            s["paused"] = False
        self.assertEqual(self.session.read()["assignments"][ident]["status"], "interrupted")
        self.session.reconcile(chair, epoch, ident, "it had saved a checkpoint")
        self.session.request_work(chair, epoch, "t1", "resume")

    def test_a_journaled_operation_counts_as_begun(self):
        chair, epoch = self.running_chair("a")
        self.with_run()
        run = self.repo / ".council" / "runs" / "r1"
        (run / "swarm-change.json").unlink()
        ledger = json.loads((run / "chair.json").read_text(encoding="utf-8"))
        for text in (json.dumps({**ledger, "ops": [{"kind": "task"}]}), "{"):  # or a ledger nobody can read
            (run / "chair.json").write_text(text, encoding="utf-8")
            with self.subTest(text[:1] + text[-1:]), self.assertRaisesRegex(SessionError, "already has run"):
                self.ask_work(chair, epoch, "t1")

    def test_recorded_work_counts_as_begun_whatever_is_left_of_its_files(self):
        chair, epoch = self.running_chair("a")
        records = {"t1": dict(exit=0, state="review"),
                   "t2": dict(error="it broke", state=None, pending_reconcile=[{"kind": "task"}])}
        for task, result in records.items():
            with self.subTest(task):
                self.with_run(run_name=f"run-{task}", task=task)
                ident = self.session.request_work(chair, epoch, task, "resume")
                self.step()
                self.work.finish(self.session, ident, **result)
                self.step()
                folder = self.repo / ".council" / "runs" / f"run-{task}"
                folder.rename(folder.with_name(f"moved-{task}"))
                with self.assertRaisesRegex(SessionError, "already has run"):
                    self.ask_work(chair, epoch, task)

    def test_surviving_records_of_a_worker_count_as_begun(self):
        chair, epoch = self.running_chair("a")
        self.with_run()
        run = self.repo / ".council" / "runs" / "r1"
        (run / "swarm-change.json").rename(run / "swarm-change.task.json")  # Swarm's own record was moved away
        with self.assertRaisesRegex(SessionError, "already has run"):
            self.ask_work(chair, epoch, "t1")
        (run / "swarm-change.task.json").rename(run / "SWARM-CHANGE.JSON")  # Windows finds it under either name
        with self.assertRaisesRegex(SessionError, "already has run"):
            self.ask_work(chair, epoch, "t1")

    def test_a_run_that_cannot_be_read_counts_as_begun(self):
        chair, epoch = self.running_chair("a")
        self.with_run()
        stat = Path.stat

        def refuse(path, **kwargs):
            if path.name == "swarm-change.json":
                raise PermissionError(13, "denied")
            return stat(path, **kwargs)

        with mock.patch.object(Path, "stat", refuse), \
                mock.patch("os.scandir", side_effect=PermissionError(13, "denied")), \
                mock.patch("os.listdir", side_effect=PermissionError(13, "denied")), \
                self.assertRaisesRegex(SessionError, "already has run"):
            self.ask_work(chair, epoch, "t1")

    def test_a_chair_gives_itself_only_fast_work(self):
        chair, epoch = self.running_chair("a")
        self.session.add_task(chair, epoch, "t1", "t1")
        with self.assertRaisesRegex(SessionError, "tier must be fast"):
            self.session.request_work(chair, epoch, "t1", "dispatch", member=chair, tier="standard", brief="do it")
        self.assertIsNone(self.session.read()["tasks"]["t1"].get("run"))
        self.ask_work(chair, epoch, "t1", member=chair)

    def test_stale_epoch_requested_assignment_transitions_to_interrupted(self):
        chair, epoch = self.running_chair("a")
        self.with_run(chairs=("a",), run_name="r1", task="t1")
        first = self.session.request_work(chair, epoch, "t1", "dispatch", member="openrouter", tier="fast",
                                          brief="do it") if False else None
        # Hold t1 behind an active write step on t2, exhaust chair, then verify stale requested expires on tick.
        blocker = self.ask_work(chair, epoch, "t2")
        self.step()
        stale = self.session.request_work(chair, epoch, "t1", "review")
        self.exhaust("a")
        s = self.next_chair()
        self.step()
        self.assertEqual(self.row(stale)["status"], "interrupted")
        self.assertIn("not started before the chair changed", self.row(stale)["result"]["error"])

    def test_work_waiting_behind_a_leftover_does_not_start_once_the_lease_ended(self):
        chair, epoch = self.running_chair("a")
        self.with_run(chairs=("a",), run_name="r1", task="t1")
        first = self.session.request_work(chair, epoch, "t1", "review")
        self.step()
        self.work.unstoppable = True
        self.work.finish(self.session, first, state="review", leftover="a helper would not stop")
        self.step()
        nxt = self.session.request_work(chair, epoch, "t1", "approve", fingerprint="f")
        self.step()
        self.work.unstoppable, self.agents[chair].working = False, False
        self.step(1800)  # the leftover stops in the same tick in which the lease is found to have ended
        self.assertEqual(self.row(nxt)["status"], "requested")  # not even claimed
        self.next_chair()
        self.step()  # the next chair's first tick ends it
        self.assertEqual((self.work.starts, self.row(nxt)["status"]), ([first], "interrupted"))

    def test_a_step_claimed_just_before_the_lease_ended_never_starts(self):
        chair, epoch = self.running_chair("a")
        self.with_run(chairs=("a",), run_name="r1", task="t1")
        ident = self.session.request_work(chair, epoch, "t1", "review")
        probe = self.work.alive

        def late(key):
            self.world.now += 3600
            return probe(key)

        self.work.alive = late
        self.step()
        self.assertEqual((self.work.starts, self.row(ident)["status"]), ([], "interrupted"))

    def test_a_chair_that_steps_down_while_its_step_is_probed_starts_nothing(self):
        chair, epoch = self.running_chair("a")
        ident = self.ask_work(chair, epoch)
        probe = self.work.alive

        def stepping_down(key):
            if self.session.read()["state"] == "RUNNING":
                self.session.step_down(chair, epoch, "its login expired")
            return probe(key)

        self.work.alive = stepping_down
        self.step()
        self.assertEqual(self.work.starts, [])

    def test_an_ended_session_keeps_stopping_what_a_step_left(self):
        chair, epoch = self.running_chair("a")
        self.with_run(chairs=("a",), run_name="r1", task="t1")
        first = self.session.request_work(chair, epoch, "t1", "review")
        self.step()
        self.work.unstoppable = True
        self.work.finish(self.session, first, state="review", leftover="a helper would not stop")
        self.step()
        self.session.cancel()
        self.assertEqual(self.session.tick(self.agents), "STOPPING")
        self.work.unstoppable = False
        self.assertEqual(self.session.tick(self.agents), "CANCELLED")

    def test_session_release_fences_active_work_and_is_crash_idempotent(self):
        chair, epoch = self.running_chair("a")
        self.with_run(chairs=("claude",), run_name="r1", task="t1")
        with self.assertRaisesRegex(SessionError, "End or cancel"):
            self.session.release("r1")
        ident = self.session.request_work(chair, epoch, "t1", "review")
        self.step()
        self.work.unstoppable = True
        self.work.finish(self.session, ident, state="review", leftover="helper")
        self.step()
        self.session.cancel()
        self.assertEqual(self.session.tick(self.agents), "STOPPING")
        with self.assertRaisesRegex(SessionError, "retiring processes"):
            self.session.release("r1")
        self.work.unstoppable = False
        self.assertEqual(self.session.tick(self.agents), "CANCELLED")

        # Simulate crash between saving session.json and clearing chair.json, then retry.
        with mock.patch.object(council, "release_session_run", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                self.session.release("r1")
        self.assertIn("r1", self.session.read()["released_runs"])
        self.assertIsNotNone(council.load_ledger(self.repo / ".council" / "runs" / "r1").get("session"))
        self.session.release("r1")
        self.session.release("r1")  # idempotent repeat
        released = council.load_ledger(self.repo / ".council" / "runs" / "r1")
        self.assertNotIn("session", released)
        self.assertEqual(released["chair_events"][-1]["action"], "release")

    def test_work_that_had_not_started_is_not_started_for_the_next_chair(self):
        chair, epoch = self.running_chair("a")
        asked, claimed = self.ask_work(chair, epoch, "t1"), self.ask_work(chair, epoch, "t2")
        with self.session._txn() as s:  # as a runtime that died between the claim and the launch leaves it
            s["assignments"][claimed]["status"] = "running"
            self.session._begin(s, "owner's choice", "QUIESCE")
        self.exhaust("a")
        s = self.next_chair()
        self.step()
        self.assertEqual((self.row(asked)["status"], self.row(claimed)["status"]), ("interrupted", "interrupted"))
        self.assertEqual(self.work.starts, [])
        self.assertIn("not started", self.row(asked)["result"]["error"])
        self.assertIn(self.row(claimed)["key"], self.world.used_keys)  # fenced: it can never start later
        self.session.reconcile(s["lease"]["chair"], s["epoch"], asked, "never started")

    def test_a_task_is_not_finished_while_its_work_is_open(self):
        chair, epoch = self.running_chair("a")
        ident = self.ask_work(chair, epoch)
        for _ in range(2):  # requested, then running
            with self.assertRaisesRegex(SessionError, "still has work"):
                self.session.finish_task(chair, epoch, "t1", "done")
            self.step()
        self.work.finish(self.session, ident)
        self.step()
        with self.assertRaisesRegex(SessionError, "still has work"):
            self.session.finish_task(chair, epoch, "t1", "done")
        self.session.reconcile(chair, epoch, ident, "nothing was written")
        self.session.finish_task(chair, epoch, "t1", "done")
        self.session.complete(chair, epoch)

    def test_a_long_running_worker_is_left_alone(self):
        chair, epoch = self.running_chair("a")
        ident = self.ask_work(chair, epoch, member="ollama")  # not a chair, so no chair adapter knows it
        for _ in range(30):
            self.step(60)
        self.assertEqual((self.row(ident)["status"], self.session.read()["epoch"]), ("running", epoch))

    def test_cancel_stops_the_work_and_waits_for_proof(self):
        chair, epoch = self.running_chair("a")
        running = self.ask_work(chair, epoch, "t1")
        self.step()
        asked = self.ask_work(chair, epoch, "t2")
        self.work.unstoppable = True
        self.session.cancel()
        self.assertEqual(self.session.tick(self.agents), "STOPPING")
        self.work.unstoppable = False
        self.assertEqual(self.session.tick(self.agents), "CANCELLED")
        self.assertEqual((self.world.running, self.row(running)["status"], self.row(asked)["status"]),
                         ({}, "interrupted", "interrupted"))

    def test_cancel_during_hibernation_and_while_running(self):
        for pool in "abc":
            self.exhaust(pool)
        self.until("HIBERNATING")
        self.session.cancel()
        for pool in "abc":
            self.exhaust(pool, 0)
        self.world.now += 10 * HOUR
        self.assertEqual((self.step(), self.world.running), ("CANCELLED", {}))
        self.session = self.create("s2")
        self.running_chair("a")
        self.session.cancel()
        self.assertEqual((self.step(), self.world.running), ("CANCELLED", {}))

    def test_pause_stops_new_work_and_succession(self):
        chair, epoch = self.running_chair("a")
        self.session.pause()
        self.exhaust("a")
        self.assertEqual((self.step(), self.session.read()["epoch"]), ("RUNNING", 1))
        with self.assertRaises(SessionError):
            self.session.add_task(chair, epoch, "t", "t")
        self.session.pause(False)
        self.assertEqual(self.next_chair()["lease"]["chair"], "b")

    def test_completion_needs_every_task(self):
        chair, epoch = self.running_chair("a")
        self.session.add_task(chair, epoch, "t1", "t1")
        with self.assertRaisesRegex(SessionError, "t1"):
            self.session.complete(chair, epoch)
        self.session.finish_task(chair, epoch, "t1", "done")
        self.session.complete(chair, epoch)
        self.assertEqual((self.step(), self.world.running), ("COMPLETED", {}))

    # -- delegated actions ------------------------------------------------------------------
    def ask(self, chair, epoch, task, action="push", commit="1" * 40, gate=True, **details):
        return self.session.request_action(chair, epoch, task, action, gate_passed=gate, commit=commit, **details)

    def test_ungranted_push_waits_while_other_work_continues_then_blocks(self):
        chair, epoch = self.running_chair("a")
        self.session.add_task(chair, epoch, "t1", "t1")
        self.session.add_task(chair, epoch, "t2", "t2")
        self.session.add_task(chair, epoch, "t3", "after t1", needs=["t1"])
        self.assertEqual(self.ask(chair, epoch, "t1", branch="x")["status"], "queued")
        with self.assertRaises(SessionError):
            self.session.finish_task(chair, epoch, "t1", "done")  # its push still waits
        self.assertEqual(self.step(), "RUNNING")
        self.session.finish_task(chair, epoch, "t2", "done")
        self.assertEqual(self.until("BLOCKED")["blocked"]["kind"], "approval")  # t3 cannot proceed either
        self.step()
        self.assertEqual(self.world.running, {})
        self.session.grant(["push"], tasks=["t1"], limits={"branch": "x"})
        s = self.until("RUNNING")
        self.assertEqual(s["actions"][0]["status"], "approved")

    def test_grant_survives_succession_but_not_a_failed_gate_or_wider_scope(self):
        chair, epoch = self.running_chair("a")
        self.session.add_task(chair, epoch, "t1", "t1", phase="p1")
        self.session.grant(["merge"], phase="p1", limits={"branch": "main"})
        self.session.add_task(chair, epoch, "t2", "added later", phase="p1")
        self.exhaust("a")
        epoch = self.next_chair()["epoch"]
        status = lambda *a, **k: self.ask("b", epoch, *a, **k)["status"]  # noqa: E731
        self.assertEqual(status("t1", "merge", branch="main"), "approved")
        self.assertEqual(status("t2", "merge", branch="main"), "queued")  # not in the phase when it was granted
        self.assertEqual(status("t1", "merge", branch="release"), "queued")
        self.assertEqual(status("t1", "push", branch="main"), "queued")  # merge does not imply push
        for args, details in ((("t1", "merge"), {"gate": False, "branch": "main"}), (("t1", "force_push"), {"branch": "x"}),
                              (("t1", "push"), {"branch": "x", "force": True}), (("t1", "merge"), {}),
                              (("t1", "merge"), {"branch": "main", "commit": ""}), (("nope", "push"), {"branch": "x"})):
            with self.subTest(args=args, details=details), self.assertRaises(SessionError):
                status(*args, **details)

    def test_approval_is_used_once_for_its_commit_while_the_grant_holds(self):
        chair, epoch = self.running_chair("a")
        self.session.add_task(chair, epoch, "t1", "t1")
        use = lambda row, commit="1" * 40: self.session.use_action(chair, epoch, row["id"], commit)  # noqa: E731
        grant = self.session.grant(["push"], tasks=["t1"], limits={"branch": "x"}, expires=self.world.now + HOUR)
        first, second, third = (self.ask(chair, epoch, "t1", branch="x") for _ in range(3))
        with self.assertRaises(SessionError):
            use(first, "2" * 40)
        use(first)
        with self.assertRaises(SessionError):
            use(first)
        for _ in range(5):
            self.world.now += HOUR / 4
            self.session.renew(chair, epoch)
        with self.assertRaisesRegex(SessionError, "expired"):
            use(second)
        self.session.revoke(grant)
        with self.assertRaisesRegex(SessionError, "revoked"):
            use(third)
        self.assertEqual([a["status"] for a in self.session.read()["actions"]], ["used", "queued", "queued"])

    def test_grants_need_explicit_limits_and_spending_is_capped(self):
        chair, epoch = self.running_chair("a")
        self.session.add_task(chair, epoch, "t1", "t1")
        for actions, limits in ((["spend"], {}), (["merge"], {}), (["merge", "release"], {"branch": "main"}),
                                (["spend"], {"amount": 0}), (["push"], {"branch": "x", "amount": 3})):
            with self.subTest(actions=actions, limits=limits), self.assertRaises(SessionError):
                self.session.grant(actions, tasks=["t1"], limits=limits)
        self.session.grant(["spend"], tasks=["t1"], limits={"amount": 5})
        self.assertEqual([self.ask(chair, epoch, "t1", "spend", commit="", amount=n)["status"] for n in (3, 3, 2)],
                         ["approved", "queued", "approved"])

    def test_an_action_limit_is_plain_text_on_one_line(self):
        chair, epoch = self.running_chair("a")
        self.session.add_task(chair, epoch, "t1", "t1")
        for action, name in (("push", "branch"), ("merge", "branch"), ("release", "version")):
            for bad in ("v1\x1b[2K", "v1\rv2", "v1\nv2", "v1\n", "v1\tv2", "v1\u202ev2", "v1\u2028v2", " ", 1):
                with self.subTest(action=action, bad=bad), self.assertRaisesRegex(SessionError, f"A {name} must be"):
                    self.ask(chair, epoch, "t1", action, **{name: bad})
        self.assertEqual(self.session.read()["actions"], [])
        self.assertEqual(self.ask(chair, epoch, "t1", "release", version="v1.2-rc.1")["status"], "queued")
        self.assertEqual(self.ask(chair, epoch, "t1", "push", branch="feature/é")["status"], "queued")

    # -- found by the critique of the first version ---------------------------------------------
    def test_process_is_tracked_even_if_starting_it_fails_or_is_interrupted(self):
        for broken, hook, end in (("after", None, "RUNNING"), ("", "cancel", "CANCELLED"), ("", "pause", "RUNNING")):
            with self.subTest(broken=broken, hook=hook):
                self.world = World()
                self.agents = {n: MockAgent(self.world, n) for n in ("a", "b", "c")}
                self.session = self.create(f"start-{broken}-{hook}")
                self.agents["a"].broken = broken
                self.agents["a"].hook = hook and getattr(self.session, hook)
                for _ in range(8):
                    self.step()
                self.agents["a"].hook = None
                if hook == "pause":
                    self.assertEqual(self.session.read()["epoch"], 1)
                    self.session.pause(False)
                if hook == "cancel":
                    self.assertEqual((self.step(), self.world.running), ("CANCELLED", {}))
                    continue
                s = self.until("RUNNING")
                self.assertEqual((s["lease"]["chair"], self.world.most_chairs), ("b" if broken else "a", 1))
                self.assertEqual(len(self.world.chairs()), 1)

    def test_chair_that_hangs_while_alive_is_replaced(self):
        self.running_chair("a")
        self.agents["a"].working = False
        self.step(1700)
        self.assertEqual(self.session.read()["lease"]["chair"], "a")
        self.world.now += 200
        self.assertEqual(self.next_chair()["lease"]["chair"], "b")
        self.assertEqual(self.world.chairs(), ["chair-b-1"])

    def test_one_failed_probe_changes_nothing_but_persistent_failure_does(self):
        self.running_chair("a")
        self.agents["a"].broken = "alive"
        self.step()
        self.agents["a"].broken = ""
        self.step()
        self.assertEqual((self.session.read()["epoch"], self.session.read()["strikes"]), (1, 0))
        self.agents["a"].broken = "alive"
        self.assertEqual(self.next_chair()["lease"]["chair"], "b")

    def test_chairs_that_never_start_end_in_a_block_not_an_endless_loop(self):
        for agent in self.agents.values():
            agent.broken = "before"
        s = self.until("BLOCKED", limit=400, seconds=200)
        self.assertIn("in a row", s["blocked"]["reason"])
        self.assertLessEqual(s["epoch"], 12)
        self.agents["b"].broken = ""
        self.session.retry("b")
        self.assertEqual(self.until("RUNNING", seconds=300)["lease"]["chair"], "b")

    def test_preferred_chair_that_cannot_start_is_tried_once(self):
        self.running_chair("a")
        self.agents["c"].broken = "before"
        self.session.prefer("c")
        self.next_chair()
        for _ in range(30):
            self.step(100)
        self.assertEqual(self.chairs().count("c"), 1)

    def test_old_checkpoint_does_not_replace_the_final_one(self):
        chair, epoch = self.running_chair("a")
        self.session.checkpoint(chair, epoch, "routine, early")
        self.agents["a"].helpful = False
        self.exhaust("a")
        for _ in range(5):
            self.step()
        self.assertEqual(self.session.read()["transition"]["stage"], "CHECKPOINT")

    def test_successor_needs_headroom_below_the_threshold(self):
        self.running_chair("a")
        self.exhaust("b", 87)
        self.exhaust("c", 40)
        self.exhaust("a")
        self.assertEqual(self.next_chair()["lease"]["chair"], "c")

    def test_cancelled_session_reports_that_it_is_still_stopping(self):
        self.running_chair("a")
        self.agents["a"].unstoppable = True
        self.session.cancel()
        self.assertEqual(self.step(), "STOPPING")
        self.agents["a"].unstoppable = False
        self.assertEqual(self.step(), "CANCELLED")

    # -- found by the independent review -------------------------------------------------------
    def test_expired_or_lost_chair_cannot_renew_itself(self):
        chair, epoch = self.running_chair("a")
        self.world.now += 1800
        for act in (lambda: self.session.renew(chair, epoch), lambda: self.session.checkpoint(chair, epoch, "late")):
            with self.assertRaisesRegex(SessionError, "lease has ended"):
                act()
        self.assertEqual(self.next_chair()["lease"]["chair"], "b")
        self.world.running.clear()
        self.session.tick(self.agents)  # b is recorded as lost, but nobody has replaced it yet
        s = self.session.read()
        self.assertEqual((s["lease"]["chair"], s["transition"]["lost"]), ("b", True))
        with self.assertRaisesRegex(SessionError, "lease has ended"):
            self.session.record("b", s["epoch"], "decisions", "still here")

    def test_names_must_be_text_and_lists_must_be_lists(self):
        chair, epoch = self.running_chair("a")
        self.session.add_task(chair, epoch, "t", "t")
        self.session.add_task(chair, epoch, "1", "one")
        self.session.add_task(chair, epoch, "t1", "t1")
        for act in (lambda: self.session.add_task(chair, epoch, 1, "collides in JSON"),
                    lambda: self.session.add_task(chair, epoch, "t2", "t2", needs="t1"),
                    lambda: self.session.grant(["push"], tasks="t1", limits={"branch": "x"}),
                    lambda: self.session.grant("push", tasks=["t1"], limits={"branch": "x"}),
                    lambda: self.session.grant(["push"], tasks=["t1"], limits={"branch": "x"}, expires=float("nan")),
                    lambda: Session.create(council, self.repo / "s", self.repo, "x", "abc")):
            with self.assertRaises(SessionError):
                act()

    def test_approval_ends_with_its_task_and_needs_a_full_commit_and_a_live_grant(self):
        chair, epoch = self.running_chair("a")
        for task in ("t1", "t2"):
            self.session.add_task(chair, epoch, task, task)
        with self.assertRaisesRegex(SessionError, "full commit"):
            self.ask(chair, epoch, "t1", commit="HEAD", branch="x")
        old = self.session.grant(["push"], tasks=["t1", "t2"], limits={"branch": "x"})
        done, kept = self.ask(chair, epoch, "t1", branch="x"), self.ask(chair, epoch, "t2", branch="x")
        self.session.finish_task(chair, epoch, "t1", "done")
        with self.assertRaises(SessionError):
            self.session.use_action(chair, epoch, done["id"], "1" * 40)
        self.session.revoke(old)
        new = self.session.grant(["push"], tasks=["t2"], limits={"branch": "x"})
        self.session.use_action(chair, epoch, kept["id"], "1" * 40)  # the replacement grant covers it
        self.assertEqual(self.session.read()["actions"][1]["grant"], new)
        self.session.add_task(chair, epoch, "t3", "t3")
        self.session.grant(["push"], tasks=["t3"], limits={"branch": "x"}, expires=0)
        self.assertEqual(self.ask(chair, epoch, "t3", branch="x")["status"], "queued")

    def test_spending_is_summed_exactly(self):
        chair, epoch = self.running_chair("a")
        self.session.add_task(chair, epoch, "t1", "t1")
        self.session.grant(["spend"], tasks=["t1"], limits={"amount": 0.3})
        ask = lambda n: self.ask(chair, epoch, "t1", "spend", commit="", amount=n)["status"]  # noqa: E731
        self.assertEqual([ask(0.1), ask(0.2), ask(0.000001)], ["approved", "approved", "queued"])
        for bad in (1e-17, 0, -1, float("nan"), float("inf"), "x", None, True):
            with self.subTest(bad=bad), self.assertRaises(SessionError):
                ask(bad)

    def test_creation_can_be_repeated_after_a_crash_but_never_overwrites(self):
        folder = self.repo / ".council" / "sessions" / "half"
        folder.mkdir()
        self.assertEqual(self.create("half").read()["state"], "INITIALIZING")
        with self.assertRaisesRegex(SessionError, "already holds"):
            self.create("half")

    def test_successor_is_checked_again_after_a_slow_stop(self):
        self.running_chair("a")
        self.agents["a"].unstoppable = True
        self.exhaust("a")
        for _ in range(12):
            self.step()
        self.assertEqual(self.session.read()["lease"]["chair"], "b")
        self.exhaust("b")
        self.agents["a"].unstoppable = False
        self.assertEqual(self.next_chair()["lease"]["chair"], "c")
        self.assertEqual(self.agents["b"].starts, 0)

    def test_invalid_usage_never_hides_a_spent_pool(self):
        for first, second in (("a", "b"), ("b", "a")):
            readings = {first: {"pools": [{"id": "p", "used": float("nan"), "resets_at": None}]},
                        second: {"pools": [{"id": "p", "used": 100, "resets_at": None}]}}
            for name, reading in readings.items():
                self.agents[name].status = lambda reading=reading: reading
            rows = self.session._observe(self.agents)
            self.assertFalse(rows["a"]["eligible"] or rows["b"]["eligible"])

    def test_dead_worker_does_not_hold_off_a_needed_approval(self):
        chair, epoch = self.running_chair("a")
        ident = self.ask_work(chair, epoch)
        self.step()
        self.ask(chair, epoch, "t1", branch="x")
        self.assertEqual(self.step(), "RUNNING")
        self.work.finish(self.session, ident)
        self.assertEqual(self.until("BLOCKED", seconds=60)["blocked"]["kind"], "approval")

    # -- found by the second review -------------------------------------------------------------
    def to_stage(self, stage):
        for _ in range(20):
            if (self.session.read()["transition"] or {}).get("stage") == stage:
                return self.session.read()
            self.step()
        self.fail(f"never reached {stage}")

    def test_lease_that_ended_while_the_runtime_was_down_is_not_revived(self):
        self.running_chair("a")
        self.exhaust("a")
        old = self.to_stage("RESUME")["epoch"]
        self.world.now += 1800
        self.session.tick(self.agents)
        with self.assertRaises(SessionError):
            self.session.renew("b", old)
        self.assertGreater(self.until("RUNNING")["epoch"], old)

    def test_chair_that_died_during_its_checkpoint_needs_a_new_epoch(self):
        self.running_chair("a")
        self.exhaust("a")
        self.agents["a"].helpful = False
        old = self.to_stage("CHECKPOINT")["epoch"]
        self.world.running.clear()
        self.session.tick(self.agents)
        with self.assertRaises(SessionError):
            self.session.record("a", old, "decisions", "still here")
        self.exhaust("a", 10)  # its quota recovers before the choice is made
        s = self.until("RUNNING")
        self.assertEqual((s["lease"]["chair"], s["epoch"]), ("a", old + 1))

    def test_unused_spending_returns_to_its_grant(self):
        chair, epoch = self.running_chair("a")
        for task in ("t1", "t2"):
            self.session.add_task(chair, epoch, task, task)
        self.session.grant(["spend"], tasks=["t1", "t2"], limits={"amount": 1})
        ask = lambda task: self.ask(chair, epoch, task, "spend", commit="", amount=1)["status"]  # noqa: E731
        self.assertEqual([ask("t1"), ask("t2")], ["approved", "queued"])
        self.session.finish_task(chair, epoch, "t1", "done")
        self.assertEqual([a["status"] for a in self.session.read()["actions"]], ["withdrawn", "approved"])

    def test_newcomer_margin_holds_until_it_has_started(self):
        self.running_chair("a")
        self.agents["a"].unstoppable = True
        self.exhaust("a")
        for _ in range(12):
            self.step()
        self.exhaust("b", 87)
        self.agents["a"].unstoppable = False
        self.assertEqual(self.next_chair()["lease"]["chair"], "c")

    def test_malformed_readings_do_not_stop_recovery_or_hide_exhaustion(self):
        self.running_chair("a")
        real = self.agents["b"].status
        for bad in (None, [], {"pools": 3}, {"pools": [None, {"id": 1}]},
                    {"pools": [{"id": "b", "used": 100, "resets_at": "unknown", "confidence": []}]}):
            self.agents["b"].status = lambda bad=bad: bad
            with self.subTest(bad=bad):
                self.assertEqual(self.step(), "RUNNING")
        self.assertFalse(self.session.read()["resources"]["b"]["eligible"])
        self.world.running.clear()
        self.assertEqual(self.next_chair()["lease"]["chair"], "c")
        self.agents["b"].status = real

    def test_worker_nobody_can_reach_is_held_for_the_chair(self):
        chair, epoch = self.running_chair("a")
        ident = self.ask_work(chair, epoch)
        self.step()
        self.ask(chair, epoch, "t1", branch="x")
        self.work.broken, self.work.unstoppable = "alive", True
        for _ in range(6):
            self.step()
        self.assertEqual(self.row(ident)["status"], "running")  # it may still be writing
        self.work.unstoppable = False
        self.assertEqual(self.until("BLOCKED", seconds=60)["blocked"]["kind"], "approval")
        self.assertEqual(self.row(ident)["status"], "interrupted")

    def test_text_that_changes_when_stored_is_refused_everywhere(self):
        chair, epoch = self.running_chair("a")
        self.session.add_task(chair, epoch, "t1", "t1", phase="p")
        halves, whole = chr(0xD83D) + chr(0xDE00), chr(0x1F600)
        before = self.session.read()
        for attempt in (lambda: self.session.add_task(chair, epoch, halves, "x"),
                        lambda: self.session.add_task(chair, epoch, "t2", "x", phase=halves),
                        lambda: self.session.grant(["push"], tasks=["t1"], limits={"branch": halves}),
                        lambda: self.session.grant(["release"], tasks=["t1"], limits={"version": halves}),
                        lambda: self.session.grant(["push"], tasks=["t1"], limits={"branch": ("x",)})):
            with self.assertRaisesRegex(SessionError, "stored exactly"):
                attempt()
        with self.assertRaisesRegex(SessionError, "must be plain text"):  # refused before it is stored
            self.ask(chair, epoch, "t1", branch=halves)
        self.assertEqual(self.session.read(), before)
        self.session.add_task(chair, epoch, whole, "a real character is fine")

    def test_lease_that_ended_before_the_start_was_recorded_is_not_revived(self):
        self.running_chair("a")
        self.exhaust("a")
        old = self.to_stage("RESTORE")["epoch"]
        while any(p["status"] == "retiring" for p in self.session.read()["processes"]):
            self.step()
        key = self.session.read()["lease"]["key"]
        real, self.session._step = self.session._step, None  # the runtime dies right after the process started
        with self.assertRaises(TypeError):
            self.session.tick(self.agents)
        self.session._step = real
        self.assertIn(key, self.world.running)
        self.session.acknowledge("b", old)
        self.world.now += 1801
        self.session.tick(self.agents)
        with self.assertRaises(SessionError):
            self.session.record("b", old, "decisions", "still here")
        self.assertGreater(self.until("RUNNING")["epoch"], old)

    def test_start_that_outlasts_the_lease_gives_no_authority(self):
        self.running_chair("a")
        self.exhaust("a")
        old, real = self.to_stage("RESTORE")["epoch"], self.agents["b"].start

        def slow(brief, key):
            real(brief, key)
            self.world.now += 1801
        self.agents["b"].start = slow
        self.assertEqual(self.next_chair()["lease"]["chair"], "c")
        with self.assertRaises(SessionError):
            self.session.acknowledge("b", old)

    def test_agent_whose_status_always_fails_does_not_stop_the_others(self):
        for error in (TimeoutError("offline"), PermissionError()):
            def status(error=error):
                raise error
            self.agents["b"].status = status
            self.step()
        self.running_chair("a")
        self.exhaust("a")
        self.assertEqual(self.next_chair()["lease"]["chair"], "c")

    def test_reported_error_without_a_message_is_still_an_error(self):
        self.running_chair("a")
        self.agents["b"].status = lambda: {"error": PermissionError()}
        self.exhaust("a")
        self.assertEqual(self.next_chair()["lease"]["chair"], "c")
        self.assertEqual(self.session.read()["resources"]["b"]["reason"], "PermissionError")

    def test_slow_status_before_a_start_costs_the_successor_nothing(self):
        self.running_chair("a")
        self.exhaust("a")
        self.to_stage("RESTORE")
        real, slow = self.agents["b"].status, [1801, 1801]

        def status():
            if (self.session.read()["transition"] or {}).get("stage") == "RESTORE" and slow:
                self.world.now += slow.pop()
            return real()
        self.agents["b"].status = status
        s = self.until("RUNNING")
        self.assertEqual((slow, s["lease"]["chair"], s["failures"], self.agents["b"].starts), ([], "b", {}, 1))

    def test_long_pool_names_stay_separate(self):
        self.running_chair("a")
        self.agents["a"].status = lambda: {"pools": [{"id": "p" * 500 + "a", "used": 100}]}
        self.agents["b"].status = lambda: {"pools": [{"id": "p" * 500 + "b", "used": 10}]}
        self.assertEqual(self.next_chair()["lease"]["chair"], "b")

    def test_odd_errors_and_numbers_from_one_agent_do_not_stop_a_succession(self):
        self.running_chair("a")
        self.world.running.clear()
        for bad in ({"error": TimeoutError("offline")}, {"error": chr(0xD83D)},
                    {"pools": [{"id": chr(0xD83D), "used": 10 ** 400, "resets_at": 10 ** 400}]}):
            self.agents["b"].status = lambda bad=bad: bad
            with self.subTest(bad=str(bad)[:40]):
                self.step()
                self.assertIn("b", self.session.read()["resources"])
        self.assertEqual(self.until("RUNNING")["lease"]["chair"], "c")

    def test_permanently_slow_unrelated_adapter_does_not_block_restore(self):
        self.running_chair("a")
        self.exhaust("a")

        def slow_fail():
            self.world.now += 1801
            raise TimeoutError("always slow")

        self.agents["c"].status = slow_fail
        s = self.until("RUNNING")
        self.assertEqual(s["lease"]["chair"], "b")
        self.assertNotIn("b", s["failures"])

    def test_lease_expiry_during_pre_start_save_charges_no_failure(self):
        self.running_chair("a")
        self.exhaust("a")
        real_save, seen_saves = self.session._save, [0]

        def slow_save(state):
            real_save(state)
            if ((state.get("transition") or {}).get("stage") == "RESTORE"
                    and state.get("lease") and not state["lease"]["started"]
                    and not any(p["status"] == "retiring" for p in state["processes"])):
                seen_saves[0] += 1
                if seen_saves[0] == 2:
                    self.world.now += 1801

        self.session._save = slow_save
        s = self.until("RUNNING")
        self.assertGreaterEqual(seen_saves[0], 2)
        self.assertEqual(s["lease"]["chair"], "b")
        self.assertNotIn("b", s["failures"])

    def test_successor_reporting_already_exhausted_shared_pool_in_restore_does_not_start(self):
        self.running_chair("a")
        self.agents["c"].status = lambda: {"pools": [{"id": "c", "used": 100, "resets_at": self.world.now + 3600}]}
        self.agents["b"].status = lambda: {"pools": [{"id": "b", "used": 10}]}
        self.exhaust("a")
        self.to_stage("RESTORE")
        self.agents["b"].status = lambda: {"pools": [{"id": "c", "used": 10}]}
        s = self.until("HIBERNATING")
        self.assertEqual(self.agents["b"].starts, 0)
        self.assertEqual(s["state"], "HIBERNATING")

    def test_surrogate_pool_id_does_not_collide_with_replacement_char(self):
        self.running_chair("a")
        self.agents["c"].status = lambda: {"pools": [{"id": "acct" + chr(0xD800), "used": 100}]}
        self.agents["b"].status = lambda: {"pools": [{"id": "acct\ufffd", "used": 10}]}
        self.exhaust("a")
        s = self.until("RUNNING")
        self.assertEqual(s["lease"]["chair"], "b")

    def test_non_builtin_confidence_string_does_not_block_succession(self):
        import collections
        self.running_chair("a")
        self.agents["c"].status = lambda: {
            "pools": [{"id": "p", "used": 1, "confidence": collections.UserString("measured")}]
        }
        self.agents["b"].status = lambda: {"pools": [{"id": "p", "used": 10}]}
        self.exhaust("a")
        s = self.until("RUNNING")
        self.assertEqual(s["lease"]["chair"], "b")

    def test_str_enum_pool_id_matches_plain_string_pool_id(self):
        import enum

        class Pool(str, enum.Enum):
            SHARED = "shared"

        self.running_chair("a")
        self.agents["c"].status = lambda: {"pools": [{"id": Pool.SHARED, "used": 100, "resets_at": self.world.now + 3600}]}
        self.agents["b"].status = lambda: {"pools": [{"id": "shared", "used": 10}]}
        self.exhaust("a")
        s = self.until("HIBERNATING")
        self.assertEqual(self.agents["b"].starts, 0)
        self.assertEqual(s["state"], "HIBERNATING")


if __name__ == "__main__":
    unittest.main()
