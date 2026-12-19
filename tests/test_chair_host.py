"""The chair host with a scripted model, on a real session and engine. Stub programs stand in for the three CLIs."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import test_session as engine
from test_session import council
import council_agents
import council_chair
import council_process
from council_chair import Host, Turn, parse
from council_session import Session, SessionError

STUB = r"""
import json, os, re, sys, time
mode, home = sys.argv[1], os.path.dirname(os.path.abspath(__file__))
if sys.argv[2:4] == ["auth", "status"]:
    print("claude.ai subscription"); sys.exit()
text = sys.stdin.read()
turn = re.findall(r"This turn's ID is (\w+)", text)[-1]
with open(os.path.join(home, "seen.jsonl"), "a") as out:
    out.write(json.dumps({"pid": os.getpid(), "env": sorted(os.environ), "argv": sys.argv[2:]}) + "\n")
if mode == "auth":
    sys.exit("Error: not logged in")
if mode == "quota":
    sys.exit("Error: usage limit reached")
if mode == "slow":
    time.sleep(60)
if mode == "broken":
    print('{"turn": "'); sys.exit(1)
first = '"decisions": []' in text
print(json.dumps({"turn": turn, "ops": [{"op": "record", "kind": "decisions", "text": "start small"}] if first else [],
                  "checkpoint": "noted", "next": "complete"}))
"""


def answer(turn, *ops, then="wait", note="so far so good"):
    return Turn(json.dumps({"turn": turn, "ops": list(ops), "checkpoint": note, "next": then}), "answered")


def add(task="t1", **more):
    return {"op": "add_task", "task": task, "title": task, **more}


def dispatch(task="t1", **more):
    return {"op": "dispatch", "task": task, "member": "any", "tier": "fast", "brief": "do it", **more}


class HostTest(unittest.TestCase):
    create = engine.SessionTest.create
    row = engine.SessionTest.row
    exhaust = engine.SessionTest.exhaust

    def setUp(self):
        engine.SessionTest.setUp(self)
        self.prompts, self.logs, self.on_tick = [], [], None
        self.session.tick(self.agents)
        while not (self.session.read()["lease"] or {}).get("started"):
            self.tick()

    def tick(self, _seconds=1):
        """The host's only pause between turns. The supervisor gets its tick here."""
        self.world.now += 1
        if self.on_tick:
            self.on_tick()
        self.session.tick(self.agents)

    def host(self, *script, **options):
        """`script` holds one function per turn: it gets the turn's ID and returns the reply."""
        steps = iter(script)

        def model(text, turn, seconds):
            self.prompts.append(text)
            return next(steps, lambda turn: self.fail("one turn too many"))(turn)

        key = self.session.read()["lease"]["key"]
        return Host(self.session, key, model, poll=0.01, log=self.logs.append, **options)

    def run_host(self, *script, **options):
        clock = SimpleNamespace(sleep=self.tick, monotonic=time.monotonic, time=time.time)
        with mock.patch.object(council_chair, "time", clock):
            return self.host(*script, **options).run()

    def ident(self):
        return next(iter(self.session.read()["assignments"]))

    def reasons(self):
        return [e["reason"] for e in self.session.read()["journal"] if e["event"] == "chair stepped down"]

    def test_a_task_from_start_to_finish(self):
        ticks = []

        def worker():  # takes 20 ticks, in which no model may run
            ticks.append(len(self.prompts))
            if len(ticks) == 25:
                self.work.finish(self.session, self.ident(), state="review", diff="the-diff", fingerprint="f" * 64)

        def first(turn):
            self.assertFalse(self.session.read()["lease"]["acknowledged"])
            self.on_tick = worker
            return answer(turn, add(), dispatch(), note="sent t1 out")

        code = self.run_host(
            first,
            lambda turn: answer(turn, {"op": "finish_task", "task": "t1", "result": "done"}, then="complete"))
        s = self.session.read()
        self.assertEqual((code, s["state"], s["tasks"]["t1"]["status"], set(ticks)), (0, "COMPLETED", "done", {1}))
        self.assertIn("the-diff", self.prompts[1])
        self.assertIn("sent t1 out", self.prompts[1])
        self.assertEqual((self.work.starts, len(self.prompts)), ([self.ident()], 2))

    def test_a_long_wait_costs_no_turn_and_keeps_the_chair(self):
        minute, waited = 60, []
        with self.session._txn() as s:
            s["mandate"]["lease_seconds"] = 5 * minute  # so 20 minutes without renewals would lose the chair
        before = self.session.read()["lease"]

        def worker():  # each tick stands for a minute
            s = self.session.read()
            row = next(iter(s["assignments"].values()), None)
            if row is None or row["status"] != "running":
                return
            waited.append(self.world.now)
            self.assertEqual((len(self.prompts), s["state"], s["epoch"], s["transition"], s["lease"]["key"]),
                             (1, "RUNNING", 1, None, before["key"]))
            self.assertFalse(self.session._expired(s))
            if waited[-1] - waited[0] >= 20 * minute:
                self.on_tick = None
                self.work.finish(self.session, self.ident(), state="review")
                return
            self.world.now += minute - 1
            deadline = time.monotonic() + 10
            while self.session.read()["lease"]["renewed_at"] != self.world.now and time.monotonic() < deadline:
                time.sleep(0.01)  # only the keeper renews it: the main thread is here
            self.assertEqual(self.session.read()["lease"]["renewed_at"], self.world.now)

        def first(turn):
            self.on_tick = worker
            return answer(turn, add(), dispatch())

        with mock.patch.object(council_chair, "RENEW_SECONDS", 0):  # renew at every poll
            code = self.run_host(
                first,
                lambda turn: answer(turn, {"op": "finish_task", "task": "t1", "result": "done"}, then="complete"))
        s = self.session.read()
        self.assertEqual((code, s["state"], s["epoch"], len(self.prompts)), (0, "COMPLETED", 1, 2))
        self.assertEqual((len(waited), waited[-1] - waited[0]), (21, 20 * minute))
        self.assertEqual([agent.starts for agent in self.agents.values()], [1, 0, 0])
        self.assertEqual((len(self.work.starts), s["failures"]), (1, {}))

    def test_an_answer_must_fit_exactly(self):
        good = {"turn": "t", "ops": [add(needs=["t0"], phase="")], "checkpoint": "c", "next": "wait"}
        self.assertEqual(parse("Here it is:\n```json\n" + json.dumps(good) + "\n```", "t")["ops"],
                         [{"op": "add_task", "task": "t1", "title": "t1", "needs": ["t0"]}])
        bad = [("turn's ID", {"turn": "old"}), ("exactly turn", {"epoch": 2}), ("at least", None),
               ("one of", {"next": "stop"}), ("checkpoint", {"checkpoint": " "}), ("20 operations", {"ops": [add()] * 21}),
               ("`op`", {"ops": ["add_task"]}), ("`op`", {"ops": [{"op": "push"}]}), ("`op`", {"ops": [{"op": []}]}),
               ("no field epoch", {"ops": [dispatch(epoch=3)]}), ("no field workspace", {"ops": [dispatch(workspace="x")]}),
               ("no field gate_passed", {"ops": [{"op": "gate", "task": "t", "gate_passed": True}]}),
               ("needs title", {"ops": [{"op": "add_task", "task": "t"}]}),
               ("`member`", {"ops": [dispatch(member="--yolo")]}), ("`member`", {"ops": [dispatch(member=["any"])]}),
               ("`brief`", {"ops": [dispatch(brief="x" * 20_001)]}), ("`brief`", {"ops": [dispatch(brief="a\0b")]}),
               ("`brief`", {"ops": [dispatch(brief=7)]}), ("`needs`", {"ops": [add(needs="t0")]}),
               ("`needs`", {"ops": [add(needs=[1])]}), ("surrogates", {"ops": [add(title="\ud800")]})]
        for reason, change in bad:
            with self.subTest(reason=reason, change=str(change)[:60]):
                if change is None:
                    for text in ("", "I could not", json.dumps(good)[:-9], "[]", '{"turn": NaN}', "{" * 9000 + "}"):
                        with self.assertRaises(ValueError):
                            parse(text, "t")
                else:
                    with self.assertRaisesRegex(ValueError, reason):
                        parse(json.dumps({**good, **change}), "t")

    def test_an_unusable_answer_changes_nothing_and_is_explained(self):
        code = self.run_host(
            lambda turn: answer("another", add("never")),
            lambda turn: Turn("", "unusable", "the 'command' permission was denied"),
            lambda turn: answer(turn, add(), {"op": "record", "kind": "tests", "text": "ok"}, then="continue"),
            lambda turn: answer(turn, dispatch("missing"), add("later"), then="continue"),
            lambda turn: answer(turn, then="continue"),
            lambda turn: answer(turn, then="wait"))
        s = self.session.read()
        self.assertEqual((code, list(s["tasks"]), s["tests"]), (1, ["t1"], ["ok"]))
        for number, text in ((1, "this turn's ID"), (2, "permission was denied"), (4, "Operation 1 (`dispatch`) was refused"),
                             (5, "without changing anything")):
            self.assertIn(text, self.prompts[number])
        self.assertNotIn("About your last turn", self.prompts[3])
        self.assertIn("3 turns in a row", self.reasons()[0])
        self.assertIn("nothing is running", self.reasons()[0])

    def test_commit_and_action_fields(self):
        commit = {"op": "commit", "task": "t1", "message": "--amend"}
        action = {"op": "request_action", "task": "t1", "action": "push", "limit": "main"}
        for op in (dict(commit, message=" "), dict(commit, message="x" * (council_chair.TEXT + 1)),
                   dict(commit, branch="main"), dict(action, action="spend"), dict(action, limit=1),
                   dict(action, commit="a" * 40), dict(action, gate_passed=True)):
            with self.subTest(op=op), self.assertRaises(ValueError):
                parse(answer("t", op).text, "t")
        with mock.patch.object(self.session, "request_work") as req:
            self.assertEqual(self.run_host(lambda turn: answer(turn, commit, then="continue"),
                                           lambda turn: answer(turn, then="complete")), 0)
        req.assert_called_once_with("a", 1, "t1", "commit", message="--amend")

    def test_action_uses_newest_successful_finished_commit_for_this_task(self):
        host = self.host()
        self.session.acknowledge(host.chair, host.epoch)
        while self.session.read()["state"] != "RUNNING":
            self.tick()
        self.session.add_task(host.chair, host.epoch, "t1", "one")

        def request(action):
            op = {"op": "request_action", "task": "t1", "action": action, "limit": "v1"}
            host._operate(parse(answer("t", op).text, "t")["ops"][0])

        good = {"task": "t1", "kind": "commit", "status": "reported",
                "result": {"exit": 0, "commit": "a" * 40, "gate": "PASS"}}
        bad = {"running": dict(good, status="running"), "other": dict(good, task="t2"),
               "gate": dict(good, kind="gate"), "failed": dict(good, result=dict(good["result"], exit=1)),
               "short": dict(good, result=dict(good["result"], commit="deadbee")),
               "missing": dict(good, result={"exit": 0, "commit": "b" * 40}),
               "revise": dict(good, result=dict(good["result"], gate="REVISE"))}
        with self.session._txn() as s:
            s["assignments"] = bad
        with self.assertRaisesRegex(SessionError, "successful commit"):
            request("push")
        self.assertEqual(self.session.read()["actions"], [])
        with self.session._txn() as s:
            latest = dict(good, status="closed", result=dict(good["result"], commit="c" * 64))
            s["assignments"] = {"old": good, "latest": latest, **bad}
        for action, field in (("push", "branch"), ("merge", "branch"), ("release", "version")):
            request(action)
            row = self.session.read()["actions"][-1]
            self.assertEqual((row["action"], row["details"], row["commit"], row["status"]),
                             (action, {field: "v1"}, "c" * 64, "queued"))

    def test_reconcile_op_is_parsed_and_dispatched(self):
        with mock.patch.object(self.session, "request_work") as req:
            code = self.run_host(
                lambda turn: answer(turn, {"op": "reconcile_op", "task": "t1", "op_id": "op123",
                                           "note": "checked worktree"}, then="continue"),
                lambda turn: answer(turn, then="complete"))
        self.assertEqual(code, 0)
        req.assert_called_once_with("a", 1, "t1", "reconcile_op", op_id="op123", note="checked worktree")

    def test_a_chair_that_cannot_go_on_is_replaced_at_once(self):
        for outcome, note in (("login", "login expired"), ("quota", "quota used up (100%)"), ("slow", "too slow")):
            with self.subTest(outcome):
                self.assertEqual(self.run_host(lambda turn: answer(turn, add(f"{outcome}-task"), then="continue"),
                                               lambda turn: Turn("", outcome, note)), 1)
                s = self.session.read()
                self.assertEqual((s["state"], s["transition"]["reason"], self.reasons()[-1]), ("SUCCESSION", note, note))
                before = s["epoch"]
                while not (lease := self.session.read()["lease"] or {}).get("started") or self.session.read()["epoch"] == before:
                    self.tick()
                self.assertNotEqual(lease["chair"], s["transition"]["from"])
        self.assertEqual(self.world.most_chairs, 1)

    def test_the_instructions_and_the_refusal_show_the_shape_of_an_operation(self):
        import re
        shown = re.findall(r'\{"op": [^}]+\}', council_chair.RULES)
        self.assertTrue(shown)
        for example in shown:
            council_chair._operation(json.loads(example))  # what the rules show is valid
        for wrong in ({"resume": "t1"}, {"kind": "resume", "task": "t1"}):  # as live models wrote it
            with self.assertRaisesRegex(ValueError, '"op": "resume"'):
                council_chair._operation(wrong)

    def test_operations_wait_out_a_pause(self):
        pauses = []

        def unpause():
            pauses.append(self.session.read()["tasks"])
            if len(pauses) == 5:
                self.on_tick = None
                self.session.pause(False)

        def second(turn):
            self.session.pause()
            self.on_tick = unpause
            return answer(turn, add("t2"), then="complete")

        def third(turn):
            self.session.cancel()
            return answer(turn, add("t3"))

        self.assertEqual(self.run_host(lambda turn: answer(turn, add(), then="continue"), second, third), 0)
        self.assertEqual([list(p) for p in pauses], [["t1"]] * 5)
        self.assertEqual(list(self.session.read()["tasks"]), ["t1", "t2"])
        self.assertIn("The session is not complete: Unfinished tasks", self.prompts[2])

    def test_a_pause_at_the_moment_of_an_operation_is_not_a_refusal(self):
        add_task, calls = self.session.add_task, []

        def paused_first(*args, **kw):
            calls.append(kw["task"])
            if len(calls) == 1:
                self.session.pause()
                self.on_tick = lambda: self.session.pause(False)
            add_task(*args, **kw)

        with mock.patch.object(self.session, "add_task", paused_first):
            self.run_host(lambda turn: answer(turn, add(), then="continue"),
                          lambda turn: self.session.cancel() or answer(turn))
        self.assertEqual((calls, list(self.session.read()["tasks"])), (["t1", "t1"], ["t1"]))
        self.assertNotIn("About your last turn", self.prompts[1])

    def test_a_chair_that_stepped_down_has_no_authority_left(self):
        host = self.host()
        while self.session.read()["state"] != "RUNNING":
            self.session.acknowledge("a", 1)
            self.tick()
        host._step_down("enough")
        with self.assertRaises(engine.SessionError):
            self.session.renew("a", 1)

    def test_a_succession_in_the_middle_of_a_turn(self):
        def second(turn):
            began = self.session.read()["checkpoint"]["at"]
            self.world.now += 5
            self.exhaust("a")
            for _ in range(2):
                self.session.tick(self.agents)
            deadline = time.monotonic() + 10
            while self.session.read()["checkpoint"]["at"] == began and time.monotonic() < deadline:
                time.sleep(0.01)  # the keeper saves it while the model still thinks
            saved = self.session.read()["checkpoint"]
            self.assertEqual((saved["notes"], saved["at"] > began), ("one task", True))
            return answer(turn, add("too late"))

        self.assertEqual(self.run_host(lambda turn: answer(turn, add(), then="continue", note="one task"), second), 0)
        s = self.session.read()
        self.assertEqual((s["epoch"], list(s["tasks"]), self.world.most_chairs), (2, ["t1"], 1))

    def test_the_lease_is_renewed_only_while_the_host_is_healthy(self):
        def renewed(stuck):
            host = self.host()
            if stuck:
                host.stuck_at = 0
            self.world.now += 100
            with mock.patch.object(council_chair, "RENEW_SECONDS", 0), host._keeper():
                deadline = time.monotonic() + (0.5 if stuck else 10)
                while self.session.read()["lease"]["renewed_at"] != self.world.now and time.monotonic() < deadline:
                    time.sleep(0.01)
            return self.session.read()["lease"]["renewed_at"] == self.world.now

        self.assertTrue(renewed(False))
        self.assertFalse(renewed(True))

    def test_the_keeper_goes_on_after_a_turn_that_took_too_long(self):
        host = self.host()
        host.stuck_at = 0
        with mock.patch.object(council_chair, "RENEW_SECONDS", 0), host._keeper():
            time.sleep(0.2)
            self.world.now += 100
            host.stuck_at = float("inf")
            deadline = time.monotonic() + 10
            while self.session.read()["lease"]["renewed_at"] != self.world.now and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(self.session.read()["lease"]["renewed_at"], self.world.now)

    def test_a_question_stops_the_session_until_the_owner_answers(self):
        def second(turn):
            self.tick()  # the worker starts
            self.work.finish(self.session, self.ident(), state="review")
            return answer(turn)

        code = self.run_host(
            lambda turn: answer(turn, add(), dispatch(), {"op": "ask_owner", "question": "Too early?"}), second,
            lambda turn: answer(turn, {"op": "ask_owner", "question": "Which format?"}, add("never")))
        self.assertEqual((code, list(self.session.read()["tasks"])), (0, ["t1"]))
        self.assertIn("Work is still running", self.prompts[1])
        for _ in range(50):
            self.world.now += 600
            self.assertEqual(self.session.tick(self.agents), "BLOCKED")  # t1 could go on, but the owner was asked
        self.assertEqual(self.session.read()["blocked"], {"kind": "question", "reason": "Which format?"})
        self.assertEqual((self.world.chairs(), self.session.read()["failures"]), ([], {}))
        with self.assertRaises(engine.SessionError):
            self.session.answer(" ")
        self.session.answer("JSON")
        with self.assertRaises(engine.SessionError):
            self.session.answer("twice")
        with self.session._txn() as s:  # blocked for another reason: an answer must not lift that
            before = dict(s)
            s.update(state="BLOCKED", transition=None, blocked={"kind": "approval", "reason": "x"})
        with self.assertRaises(engine.SessionError):
            self.session.answer("go on")
        with self.session._txn() as s:
            s.update(before)
        while not (self.session.read()["lease"] or {}).get("started"):
            self.tick()
        self.run_host(lambda turn: self.session.cancel() or answer(turn))
        self.assertIn('"owner_answer": "JSON"', self.prompts[-1])
        self.assertEqual(self.session.read()["epoch"], 2)

    def test_a_host_without_the_chair_does_nothing(self):
        host = self.host()
        self.session.cancel()
        self.assertEqual((host.run(), self.prompts), (0, []))


class CliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        (self.home / "stub.py").write_text(STUB)

    def program(self, mode):
        path = self.home / (f"{mode}.cmd" if os.name == "nt" else mode)
        path.write_text(f'@"{sys.executable}" "{self.home / "stub.py"}" {mode} %*\r\n' if os.name == "nt" else
                        f'#!/bin/sh\nexec "{sys.executable}" "{self.home / "stub.py"}" {mode} "$@"\n')
        path.chmod(0o755)
        return str(path)

    def turn(self, member, mode, seconds=30, *, expired=False, used=None, named="m"):
        config = council.load_config()
        config["members"][member].update(enabled=True, executable=self.program(mode), extra_args=[], model=named, tiers={})
        snapshot = {"status": "live", "observed_at": time.time(), "buckets": [] if used is None else [
            {"id": "account", "label": "Account", "scope": "account", "models": [],
             "windows": [{"duration_minutes": 300, "used_percent": used, "exhausted": False,
                          "resets_at": time.time() + 9000}]}]}
        model = council_chair.CliModel(council, config, member, "fast", self.home, self.home / "turns", 90)
        adapter = council.ADAPTERS[member]
        with mock.patch.object(adapter, "check_auth", return_value="stub"), \
                mock.patch.object(adapter, "build", lambda self_, prompt, ws, out, **kw: (
                    [self_.executable()], prompt.read_text(encoding="utf-8"))), \
                mock.patch.object(council, "record_usage") as usage, \
                mock.patch.object(council, "confirm_runtime_auth") as confirm, \
                mock.patch.object(council, "auth_block", return_value={"state": "expired"} if expired else None), \
                mock.patch.object(council, "_quota_snapshot", return_value=snapshot):
            reply = model("\nThis turn's ID is abc123.", "abc123", seconds)
        self.assertEqual(usage.call_args.args[2].quota_hit, reply.outcome == "quota")  # or every command avoids it
        self.assertEqual((usage.call_count, confirm.call_count), (1, 1 if mode == "auth" else 0))
        return reply

    def test_each_cli_and_outcome(self):
        for member in ("claude", "codex", "gemini"):
            for mode, options, outcome in (
                    ("good", {}, "answered"), ("broken", {}, "unusable"),
                    ("auth", {"expired": True}, "login"), ("auth", {}, "unusable"),
                    ("quota", {"used": 97}, "quota"), ("quota", {"used": 97, "named": None}, "quota"),
                    ("quota", {"used": 20}, "unusable"), ("quota", {}, "unusable"),
                    ("slow", {"seconds": 1}, "slow")):
                with self.subTest(member=member, mode=mode, **options):
                    reply = self.turn(member, mode, **options)
                    self.assertEqual(reply.outcome, outcome, reply)
                    if outcome == "answered":
                        self.assertEqual(parse(reply.text, "abc123")["next"], "complete")
                    elif outcome == "unusable":
                        self.assertTrue(reply.note)

    def started(self, mode):
        """A session whose only chair is a real host process with a stub for Claude's CLI."""
        repo = self.home / "repo"
        repo.mkdir()
        (self.home / ".council").mkdir()
        (self.home / ".council" / "council.config.json").write_text(json.dumps(
            {"members": {"claude": {"executable": self.program(mode)}}}))
        (self.home / "status.json").write_text('{"auth": "ok", "pools": []}')
        (self.home / "agents.json").write_text(json.dumps({"agents": {"claude": {
            "argv": [sys.executable, council_chair.__file__, "--tier", "fast"], "status_file": "status.json"}}}))
        session = Session.create(council, repo / ".council" / "sessions" / "s", repo, "decide", ["claude"])
        env = mock.patch.dict(os.environ, {"USERPROFILE": str(self.home), "HOME": str(self.home),
                                           "ANTHROPIC_API_KEY": "secret", "COUNCIL_CHAIRMAN": "codex"})
        env.start()
        self.addCleanup(env.stop)
        agents = council_agents.load_agents(self.home / "agents.json", session)
        self.assertNotIn("ANTHROPIC_API_KEY", agents["claude"].env())
        return session, agents

    def test_a_host_stopped_in_the_middle_of_a_turn_leaves_nothing_behind(self):
        session, agents = self.started("slow")
        deadline = time.monotonic() + 60
        while not (self.home / "seen.jsonl").exists() and time.monotonic() < deadline:
            session.tick(agents)
            time.sleep(0.1)
        pid = json.loads((self.home / "seen.jsonl").read_text())["pid"]
        self.assertIsNotNone(council_process._created(pid))
        session.cancel()
        while session.tick(agents) == "STOPPING" and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual([p["status"] for p in session.read()["processes"]], ["stopped"])
        self.assertIsNone(council_process._created(pid))

    def test_the_whole_host_as_a_process_under_the_engine(self):
        session, agents = self.started("good")
        try:
            deadline = time.monotonic() + 90
            while session.tick(agents) not in ("COMPLETED", "CANCELLED") and time.monotonic() < deadline:
                time.sleep(0.1)
            s = session.read()
            logs = "".join(p.read_text(errors="replace") for p in (session.folder / "logs").glob("*.log"))
            self.assertEqual((s["state"], s["decisions"], s["epoch"]), ("COMPLETED", ["start small"], 1), logs)
            self.assertEqual(s["checkpoint"]["notes"], "noted")
            self.assertTrue(all(p["status"] == "stopped" for p in s["processes"]), s["processes"])
            seen = [json.loads(line) for line in (self.home / "seen.jsonl").read_text().splitlines()]
            self.assertEqual(len(seen), 1)
            self.assertFalse([k for k in seen[0]["env"] if k.upper().startswith("COUNCIL_") or "API_KEY" in k.upper()])
            argv = seen[0]["argv"]
            self.assertEqual(argv[argv.index("--tools") + 1], "Read,Glob,Grep")
            self.assertTrue({"--restricted", "--strict-mcp-config"} <= set(argv))
            self.assertNotIn("plan", argv)
        finally:
            session.cancel()
            for _ in range(20):
                if session.tick(agents) != "STOPPING":
                    break


if __name__ == "__main__":
    unittest.main()
