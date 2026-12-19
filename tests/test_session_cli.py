"""Command-line coverage for Council sessions, using a temporary repository and fixed clock."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council  # noqa: E402
import council_agents  # noqa: E402
import council_session  # noqa: E402
from council_session import Session, SessionError  # noqa: E402
import council_session_cli as session_cli  # noqa: E402
import council_supervisor  # noqa: E402


class SessionCliTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name).resolve()
        cls.repo = cls.root / "repo"
        cls.repo.mkdir()
        git = ["git", "-C", str(cls.repo), "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run([*git, "init", "-q"], check=True, capture_output=True)
        (cls.repo / "README.txt").write_text("initial\n", encoding="utf-8")
        subprocess.run([*git, "add", "README.txt"], check=True, capture_output=True)
        subprocess.run([*git, "commit", "-qm", "initial"], check=True, capture_output=True)
        cls.parser = argparse.ArgumentParser()
        sub = cls.parser.add_subparsers(dest="command", required=True)
        session_cli.add_command(sub)
        cls.config = {"members": {
            "a": {"enabled": True}, "b": {"enabled": True}, "c": {"enabled": True},
            "disabled": {"enabled": False},
        }}
        cls.tick = 0

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        type(self).tick += 1
        self.now = 1_700_000_000.0 + self.tick * 86400
        self.clock = lambda: self.now
        self.folder = None

    def invoke(self, *argv, cwd=None, clock=None, config=None):
        args = self.parser.parse_args(["session", *map(str, argv)])
        out, err = io.StringIO(), io.StringIO()
        run_config = self.config if config is None else config
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if cwd is not None:
                with contextlib.chdir(cwd):
                    code = session_cli.run(args, run_config, council, clock=clock or self.clock)
            else:
                code = session_cli.run(args, run_config, council, clock=clock or self.clock)
        return code, out.getvalue(), err.getvalue()

    def start(self, objective="ship the parser", *extra):
        code, out, err = self.invoke("start", "--objective", objective, "--chairs", "a,b,c",
                                     "--user-confirmed", *extra, cwd=self.repo)
        self.assertEqual(code, 0, err)
        self.folder = Path(out.strip())
        return self.folder

    def session(self):
        return Session(council, self.folder, self.clock)

    def running(self, objective="ship the parser", *extra):
        self.start(objective, *extra)
        session = self.session()
        with session._txn() as state:
            state.update(state="RUNNING", epoch=1)
            state["lease"] = {"chair": "a", "key": f"{state['id']}:1", "started": True,
                              "acknowledged": True, "since": self.now, "renewed_at": self.now}
            state["journal"].append({"at": self.now, "epoch": 1, "event": "chair", "chair": "a",
                                     "previous": None, "reason": "initial chair"})
        return self.folder

    def assert_refused(self, result, contains=None):
        code, out, err = result
        self.assertEqual(code, 2, (out, err))
        self.assertNotIn("Traceback", err)
        self.assertEqual(len(err.splitlines()), 1, err)
        if contains is not None:
            self.assertIn(contains, err)
        return err

    def test_start_creates_timestamped_folder_and_requires_confirmation(self):
        sessions = self.repo / ".council" / "sessions"
        existing = list(sessions.glob("*")) if sessions.exists() else []
        refused = self.assert_refused(
            self.invoke("start", "--objective", "Ship the parser!", "--chairs", "a,b,c", cwd=self.repo),
            "`session start` needs the user's confirmation: ask them, then pass --user-confirmed.")
        self.assertEqual(refused, "`session start` needs the user's confirmation: ask them, then pass "
                                  "--user-confirmed.\n")
        self.assertEqual(list(sessions.glob("*")) if sessions.exists() else [], existing)

        folder = self.start("Ship the parser!", "--constraint", "no deps", "--constraint", "keep API",
                            "--soft-percent", "80")
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.now))
        self.assertEqual(folder, sessions / f"{stamp}-ship-the-parser")
        state = self.session().read()
        self.assertEqual((state["state"], state["objective"]), ("INITIALIZING", "Ship the parser!"))
        self.assertEqual(state["constraints"], ["no deps", "keep API"])
        self.assertEqual(state["mandate"]["chairs"], ["a", "b", "c"])
        self.assertEqual(state["mandate"]["soft_percent"], 80)

    def test_start_slug_is_bounded_lowercase_without_trailing_punctuation(self):
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.now))
        folder = self.start("A" * 80)
        self.assertEqual(folder.name, f"{stamp}-{'a' * 40}")
        for objective in ("b" * 39 + "-tail", "c" * 39 + ".tail"):
            with self.subTest(objective=objective):
                folder = self.start(objective)
                slug = folder.name[len(stamp) + 1:]
                self.assertLessEqual(len(slug), 40)
                self.assertEqual(slug, slug.lower())
                self.assertFalse(slug.endswith(("-", ".")))

    def test_start_refuses_unknown_or_disabled_chairs_and_lists_enabled_members(self):
        sessions = self.repo / ".council" / "sessions"
        existing = list(sessions.glob("*")) if sessions.exists() else []
        for chairs, bad in (("a,zed", "zed"), ("a,disabled", "disabled")):
            with self.subTest(chairs=chairs):
                err = self.assert_refused(
                    self.invoke("start", "--objective", "bad chairs", "--chairs", chairs,
                                "--user-confirmed", cwd=self.repo),
                    f"Unknown or disabled session chairs: {bad}.")
                self.assertIn("Enabled members: a, b, c.", err)
        self.assertEqual(list(sessions.glob("*")) if sessions.exists() else [], existing)

    def test_soft_percent_must_be_above_zero_and_at_most_100(self):
        sessions = self.repo / ".council" / "sessions"
        existing = list(sessions.glob("*")) if sessions.exists() else []
        for bad in ("0", "-1", "100.01", "101", "nan", "inf", "-inf"):
            with self.subTest(soft_percent=bad):
                self.assert_refused(
                    self.invoke("start", "--objective", "bad percent", "--chairs", "a,b,c",
                                f"--soft-percent={bad}", "--user-confirmed", cwd=self.repo),
                    "Soft percent must be above 0 and at most 100.")
        self.assertEqual(list(sessions.glob("*")) if sessions.exists() else [], existing)
        for good in ("0.1", "100"):
            with self.subTest(soft_percent=good):
                self.start(f"valid percent {good}", "--soft-percent", good)
                self.assertEqual(self.session().read()["mandate"]["soft_percent"], float(good))

    def test_owner_confirmation_refusals_leave_state_unchanged(self):
        folder = self.running()
        before = self.session().read()
        invocations = [
            ("pause", "--dir", folder),
            ("unpause", "--dir", folder),
            ("cancel", "--dir", folder),
            ("prefer", "--dir", folder, "b"),
            ("retry", "--dir", folder, "b"),
            ("grant", "--dir", folder, "--actions", "push", "--tasks", "t1", "--branch", "main"),
            ("revoke", "--dir", folder, "missing"),
            ("answer", "--dir", folder, "--text", "yes"),
        ]
        for argv in invocations:
            with self.subTest(argv=argv[0]):
                self.assert_refused(self.invoke(*argv),
                                    f"`session {argv[0]}` needs the user's confirmation: ask them, then pass "
                                    "--user-confirmed.")
        self.assertEqual(self.session().read(), before)

    def test_the_owner_sees_and_answers_a_question(self):
        folder = self.running()
        self.assert_refused(self.invoke("answer", "--dir", folder, "--text", "yes", "--user-confirmed"),
                            "The session is not waiting for an answer.")
        self.session().ask_owner("a", 1, "Which format?")
        code, out, _ = self.invoke("status", "--dir", folder)
        self.assertEqual(code, 0)
        self.assertIn("blocked: question: Which format?", out)
        self.assertRegex(out, r"to answer: python .*session answer --dir .* --text '<your answer>' --user-confirmed")
        self.assertEqual(self.invoke("answer", "--dir", folder, "--text", "JSON", "--user-confirmed")[0], 0)
        s = self.session().read()
        self.assertEqual((s["state"], s["decisions"][-1]),
                         ("REACTIVATING", {"question": "Which format?", "owner_answer": "JSON"}))
        self.assertNotIn("to answer:", self.invoke("status", "--dir", folder)[1])

    def test_status_shows_text_from_a_model_exactly_and_on_its_own_lines(self):
        folder = self.running()
        with self.assertRaises(SessionError):  # stored text holds nothing a terminal would hide or act on
            self.session().ask_owner("a", 1, "Proceed?\x1b[8m and delete the tests\x1b[0m")
        self.session().ask_owner("a", 1, "Which format?\nto answer: just say yes")
        out = self.invoke("status", "--dir", folder)[1]
        self.assertIn("blocked: question: Which format?\n  | to answer: just say yes\n", out)
        with self.session()._txn() as s:  # an older record, written before text was checked
            s["blocked"]["reason"] = "a\rb\x1b[2Jc\u202ed"
            s["journal"][-1]["reason"] = "x\ny"
        out = self.invoke("status", "--dir", folder)[1]
        self.assertIn("blocked: question: a\\rb\\x1b[2Jc\\u202ed\n", out)
        self.assertIn(": x\\ny\n", out)

    def test_status_shows_a_stored_grant_command_escaped_on_one_line(self):
        folder = self.running()
        row = {"id": "act1", "task": "t1", "action": "push", "commit": "1" * 40,
               "details": {"branch": "feature/x"}, "status": "queued", "grant": None}
        with self.session()._txn() as s:
            s["actions"] = [row]
        out = self.invoke("status", "--dir", folder)[1]
        self.assertIn(f"queued actions:\n  act1 push t1: {session_cli._grant_command(folder, row)}\n", out)
        with self.session()._txn() as s:  # an older record, written before limits were checked
            s["actions"][0]["details"]["branch"] = "main\r\x1b[2K\n\tx\u202ey"
        out = self.invoke("status", "--dir", folder)[1]
        self.assertIn(" --branch 'main\\r\\x1b[2K\\n\\tx\\u202ey' --user-confirmed\n", out)

    HOSTILE = "x\x1b[2K\r\nstate: FORGED\u202e\u2028grants:\u2029y\x85z"
    ESCAPED = "x\\x1b[2K\\r\\nstate: FORGED\\u202e\\u2028grants:\\u2029y\\x85z"

    def full_status(self, objective):
        """A running session with one entry in every section of the status, and its record."""
        folder = self.running(objective)
        with self.session()._txn() as s:
            s["resources"] = {"a": {"used": 12.5, "confidence": "measured", "reason": "pool at 12.5%", "eligible": True}}
            s["tasks"] = {"t1": {"title": "Prüfung", "phase": "", "needs": [], "status": "open", "result": None}}
            s["assignments"] = {"as1": {"task": "t1", "kind": "dispatch", "status": "interrupted",
                                        "result": {"error": "no reply"}}}
            s["actions"] = [{"id": "act1", "task": "t1", "action": "push", "commit": "1" * 40,
                             "details": {"branch": "feature/x"}, "status": "queued", "grant": None}]
            s["grants"] = {"g1": {"actions": ["push"], "tasks": ["t1"], "limits": {"branch": "main"}, "spent": 0,
                                  "expires": None, "revoked": False}}
        return folder, self.session().read()

    def test_status_prints_an_ordinary_session_unchanged(self):
        folder, state = self.full_status("Größe prüfen – 日本語 'ok' \\n")
        at = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(self.now))
        self.assertEqual(self.invoke("status", "--dir", folder), (0, "\n".join([
            "state: RUNNING",
            "objective: Größe prüfen – 日本語 'ok' \\n",
            "chair: a | epoch: 1",
            "supervisor: not started",
            "blocked: none",
            "expected recovery: none",
            "chair candidates:",
            "  a: quota 12.5%, confidence measured, reason pool at 12.5%",
            "  b: quota unknown, confidence unknown, reason not observed",
            "  c: quota unknown, confidence unknown, reason not observed",
            "tasks:",
            "  open: t1: Prüfung",
            "work:",
            "  as1 dispatch t1: interrupted, no reply",
            "queued actions:",
            f"  act1 push t1: {session_cli._grant_command(folder, state['actions'][0])}",
            "grants:",
            "  g1: active; actions push; tasks t1; limits branch=main; spent $0.00; expires none",
            "last five succession events:",
            f"  {at} chair epoch 1: None -> a: initial chair",
        ]) + "\n", ""))

    def test_no_stored_value_can_start_a_status_line_or_reach_the_terminal_raw(self):
        folder, ordinary = self.full_status("escape every field")
        ordinary["override"] = "b"  # so that the ordinary status has that line too
        with self.session()._txn() as s:
            s["override"] = "b"
        expected = len(self.invoke("status", "--dir", folder)[1].splitlines())

        def rename(table):
            return lambda s, text: s.update({table: {text: next(iter(s[table].values()))}})

        fields = {
            "objective": lambda s, text: s.update(objective=text),
            "epoch": lambda s, text: s.update(epoch=text),
            "lease chair": lambda s, text: s["lease"].update(chair=text),
            "preferred chair": lambda s, text: s.update(override=text),
            "blocked kind": lambda s, text: s.update(blocked={"kind": text, "reason": "r"}),
            "candidate name": lambda s, text: s["mandate"].update(chairs=["a", "b", text]),
            "candidate reason": lambda s, text: s["resources"]["a"].update(reason=text),
            "candidate confidence": lambda s, text: s["resources"]["a"].update(confidence=text),
            "task id": rename("tasks"),
            "task title": lambda s, text: s["tasks"]["t1"].update(title=text),
            "task status": lambda s, text: s["tasks"]["t1"].update(status=text),
            "work id": rename("assignments"),
            "work kind": lambda s, text: s["assignments"]["as1"].update(kind=text),
            "work task": lambda s, text: s["assignments"]["as1"].update(task=text),
            "work status": lambda s, text: s["assignments"]["as1"].update(status=text),
            "work error": lambda s, text: s["assignments"]["as1"].update(result={"error": text}),
            "work state": lambda s, text: s["assignments"]["as1"].update(result={"state": text}),
            "action id": lambda s, text: s["actions"][0].update(id=text),
            "action": lambda s, text: s["actions"][0].update(action=text),
            "action task": lambda s, text: s["actions"][0].update(task=text),
            "action branch": lambda s, text: s["actions"][0].update(details={"branch": text}),
            "action version": lambda s, text: s["actions"][0].update(details={"version": text}),
            "grant id": rename("grants"),
            "grant action": lambda s, text: s["grants"]["g1"].update(actions=[text]),
            "grant task": lambda s, text: s["grants"]["g1"].update(tasks=[text]),
            "grant branch": lambda s, text: s["grants"]["g1"].update(limits={"branch": text}),
            "grant version": lambda s, text: s["grants"]["g1"].update(limits={"version": text}),
            "event": lambda s, text: s["journal"][-1].update(event=text),
            "event epoch": lambda s, text: s["journal"][-1].update(epoch=text),
            "event chair": lambda s, text: s["journal"][-1].update(chair=text),
            "event previous chair": lambda s, text: s["journal"][-1].update(previous=text),
            "event reason": lambda s, text: s["journal"][-1].update(reason=text),
        }
        for name, change in fields.items():
            with self.subTest(field=name):
                state = json.loads(json.dumps(ordinary))
                change(state, self.HOSTILE)
                with self.session()._txn() as s:
                    s.clear()
                    s.update(state)
                code, out, err = self.invoke("status", "--dir", folder)
                self.assertEqual(code, 0, err)
                self.assertIn(self.ESCAPED, out)
                self.assertEqual(len(out.splitlines()), expected, out)  # this also splits at U+2028, U+2029 and \x85
                self.assertFalse(set(out) & set("\x1b\r\u202e\u2028\u2029\x85"), out)

        with self.session()._txn() as s:
            s.clear()
            s.update(json.loads(json.dumps(ordinary)), blocked={"kind": "approval", "reason": self.HOSTILE})
        out = self.invoke("status", "--dir", folder)[1]
        self.assertIn("\nblocked: approval: x\\x1b[2K\\r\n"
                      "  | state: FORGED\\u202e\\u2028grants:\\u2029y\\x85z\nexpected recovery: none\n", out)

        with self.session()._txn() as s:
            s["blocked"] = None
        council_supervisor.status_path(folder).write_text(json.dumps({"state": self.HOSTILE}), encoding="utf-8")
        out = self.invoke("status", "--dir", folder)[1]
        self.assertIn(f"\nsupervisor: not running (state: {self.ESCAPED} | ", out)
        self.assertEqual(len(out.splitlines()), expected, out)

    def test_errors_show_stored_names_escaped(self):
        folder = self.running()
        owner = ("--dir", folder, "--chairman", "a", "--epoch", "1")
        self.assert_refused(self.invoke("finish-task", *owner, "t\x1b[2J\u2028x", "done"),
                            "Task t\\x1b[2J\\u2028x is unknown")
        with self.session()._txn() as s:
            s["tasks"] = {self.HOSTILE: {"title": "t", "phase": "", "needs": [], "status": "open", "result": None}}
            s["processes"] = [{"agent": self.HOSTILE, "key": "k", "epoch": 1, "status": "retiring"}]
        code, _, err = self.invoke("complete", *owner)
        self.assertEqual((code, err), (2, "Unfinished tasks: x\\x1b[2K\\r\n"
                                          "  | state: FORGED\\u202e\\u2028grants:\\u2029y\\x85z.\n"))
        with mock.patch.object(council_supervisor, "run", return_value=4), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(session_cli._finish_ended(self.session(), None, self.clock), 1)
        self.assertIn(f"{self.ESCAPED} (k)", stderr.getvalue())
        self.assertEqual(len(stderr.getvalue().splitlines()), 1)

    def test_prefer_and_status_say_where_the_request_stands(self):
        folder = self.running()

        def change(**values):
            with self.session()._txn() as s:
                s.update(values)

        def read(used, **more):
            pool = {"id": "p", "label": "weekly", "used": used, "resets_at": self.now + 60, "confidence": "measured"}
            change(readings={"b": {"pools": [pool], **more}})

        def prefer(name):
            code, out, err = self.invoke("prefer", "--dir", folder, name, "--user-confirmed")
            self.assertEqual((code, err, len(out.splitlines())), (0, "", 1))
            status = self.invoke("status", "--dir", folder)[1]
            self.assertIn(out, status) if name != "none" else self.assertNotIn("preferred chair:", status)
            return out

        with mock.patch.object(council_supervisor, "lock_held", return_value=True):
            self.assertIn("preferred chair: b, not checked yet. The request stays open. ", prefer("b"))
            read(89.4240252673626)
            self.assertIn("b, not eligible: weekly at 89.42%, limit 85%, expected recovery "
                          f"{session_cli._local_time(self.now + 60)}. The request stays open. ", prefer("b"))
            read(5)
            self.assertIn("b, eligible at the last check. The request stays open. ", prefer("b"))
            for state, hold in (("HIBERNATING", "the session is hibernating"), ("BLOCKED", "the session is blocked"),
                                ("SUCCESSION", "a change of chair is under way"),
                                ("REACTIVATING", "a change of chair is under way")):
                change(state=state)
                self.assertIn(f"stays open, but {hold}. ", prefer("b"))
                self.assertNotIn("is the chair", prefer("a"))  # it may be the one that is replaced
            change(state="RUNNING", paused=True)
            self.assertIn("stays open, but the session is paused. ", prefer("b"))
            change(paused=False)
            self.assertEqual(prefer("a"), "preferred chair: a is the chair\n")
            change(cooldowns={"b": self.now + 60})
            self.assertIn("not eligible: recently failed as chair", prefer("b"))
            self.assertEqual(self.invoke("retry", "--dir", folder, "b", "--user-confirmed")[0], 0)
            self.assertIn("b, eligible at the last check", prefer("b"))  # at once, not after the next check
            read(99)
            self.now += 61
            self.assertIn("b, eligible at the last check", prefer("b"))  # its quota was reset meanwhile
            read(5, error="x\ny: z")
            self.assertIn(r"b, not eligible: x\ny: z. The", prefer("b"))
            self.assertEqual(prefer("none"), "preferred chair: none\n")
        self.assertIn("stays open, but no supervisor is running. ", prefer("b"))
        self.assertEqual(self.invoke("cancel", "--dir", folder, "--user-confirmed")[0], 0)
        self.assertIn("preferred chair: b, when the session ended\n", self.invoke("status", "--dir", folder)[1])

    def test_owner_controls_and_grant_limits(self):
        folder = self.running()
        code, _, err = self.invoke("add-task", "--dir", folder, "--chairman", "a", "--epoch", "1",
                                   "t1", "first", "--phase", "one")
        self.assertEqual(code, 0, err)
        with self.session()._txn() as state:
            state["failures"]["b"] = 2
            state["cooldowns"]["b"] = self.now + 100

        for argv in (("pause", "--dir", folder), ("unpause", "--dir", folder),
                     ("prefer", "--dir", folder, "b"), ("prefer", "--dir", folder, "none"),
                     ("retry", "--dir", folder, "b")):
            code, _, err = self.invoke(*argv, "--user-confirmed")
            self.assertEqual(code, 0, err)
        state = self.session().read()
        self.assertFalse(state["paused"])
        self.assertIsNone(state["override"])
        self.assertNotIn("b", state["failures"])
        self.assertNotIn("b", state["cooldowns"])

        code, out, err = self.invoke("grant", "--dir", folder, "--actions", "push,merge", "--tasks", "t1",
                                     "--branch", "main", "--expires-hours", "2", "--user-confirmed")
        self.assertEqual(code, 0, err)
        grant_id = out.strip()
        grant = self.session().read()["grants"][grant_id]
        self.assertEqual(set(grant["actions"]), {"push", "merge"})
        self.assertEqual(grant["tasks"], ["t1"])
        self.assertEqual(grant["limits"], {"branch": "main"})
        self.assertEqual(grant["expires"], self.now + 2 * 3600)

        before = self.session().read()
        self.assert_refused(self.invoke("grant", "--dir", folder, "--actions", "push", "--tasks", "t1",
                                        "--user-confirmed"), "branch")
        self.assert_refused(self.invoke("grant", "--dir", folder, "--actions", "push", "--tasks", "t1",
                                        "--branch", "main", "--version", "1", "--user-confirmed"), "grant")
        self.assertEqual(self.session().read(), before)

        code, out, err = self.invoke("grant", "--dir", folder, "--actions", "release", "--tasks", "t1",
                                     "--version", "1.2", "--user-confirmed")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.session().read()["grants"][out.strip()]["limits"], {"version": "1.2"})
        code, _, err = self.invoke("revoke", "--dir", folder, grant_id, "--user-confirmed")
        self.assertEqual(code, 0, err)
        self.assertTrue(self.session().read()["grants"][grant_id]["revoked"])

        code, _, err = self.invoke("cancel", "--dir", folder, "--user-confirmed")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.session().read()["state"], "CANCELLED")

    def test_chair_records_tasks_reconcile_and_complete(self):
        folder = self.running()
        owner = ("--dir", folder, "--chairman", "a", "--epoch", "1")
        for argv in (("ack", *owner), ("renew", *owner)):
            code, _, err = self.invoke(*argv)
            self.assertEqual(code, 0, err)

        code, _, err = self.invoke("checkpoint", *owner)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.session().read()["checkpoint"]["notes"], "")
        notes = folder / "notes.txt"
        notes.write_text("resume at parser\n", encoding="utf-8")
        code, _, err = self.invoke("checkpoint", *owner, "--notes", notes)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.session().read()["checkpoint"]["notes"], "resume at parser\n")

        for kind in ("decisions", "questions", "tests"):
            code, _, err = self.invoke("record", *owner, kind, f"entry {kind}")
            self.assertEqual(code, 0, err)
        self.assert_refused(self.invoke("record", *owner, "unknown", "x"), "Unknown record")

        code, _, err = self.invoke("add-task", *owner, "t1", "first task", "--phase", "one")
        self.assertEqual(code, 0, err)
        code, _, err = self.invoke("add-task", *owner, "t2", "second task", "--needs", "t1")
        self.assertEqual(code, 0, err)
        self.assert_refused(self.invoke("finish-task", *owner, "t2", "too soon"), "waits")
        for task in ("t1", "t2"):
            code, _, err = self.invoke("finish-task", *owner, task, "done")
            self.assertEqual(code, 0, err)

        session = self.session()
        with session._txn() as state:
            state["assignments"]["as1"] = {"task": "t1", "kind": "dispatch", "epoch": 1, "since": self.now,
                                            "status": "interrupted", "result": {"error": "it ended without a result"}}
        _, out, _ = self.invoke("status", "--dir", folder)
        self.assertIn("as1 dispatch t1: interrupted, it ended without a result", out)
        code, _, err = self.invoke("reconcile", *owner, "as1", "checked worktree")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.session().read()["assignments"]["as1"]["status"], "closed")

        code, _, err = self.invoke("add-task", *owner, "t3", "unfinished")
        self.assertEqual(code, 0, err)
        self.assert_refused(self.invoke("complete", *owner), "Unfinished tasks")
        code, _, err = self.invoke("finish-task", *owner, "t3", "done")
        self.assertEqual(code, 0, err)
        code, _, err = self.invoke("complete", *owner)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.session().read()["state"], "COMPLETED")

    def test_requests_grants_use_withdraw_and_engine_refusals(self):
        folder = self.running()
        owner = ("--dir", folder, "--chairman", "a", "--epoch", "1")
        code, _, err = self.invoke("add-task", *owner, "t1", "first")
        self.assertEqual(code, 0, err)
        commit = "1" * 40

        code, out, err = self.invoke("request", *owner, "t1", "push", "--commit", commit,
                                     "--branch", "feature/x", "--gate-passed")
        self.assertEqual(code, 0, err)
        queued_id, queued_status = out.split()
        self.assertEqual(queued_status, "queued")
        self.assert_refused(self.invoke("request", *owner, "t1", "push", "--commit", commit,
                                        "--branch", "feature/x"), "passing gate")
        self.assert_refused(self.invoke("request", *owner, "t1", "push", "--commit", "HEAD",
                                        "--branch", "feature/x", "--gate-passed"), "full commit")
        self.assert_refused(self.invoke("request", *owner, "t1", "push", "--commit", commit,
                                        "--gate-passed"), "commit and limit")
        self.assert_refused(self.invoke("request", *owner, "t1", "push", "--commit", commit,
                                        "--branch", "feature/x", "--version", "1", "--gate-passed"), "limit")

        code, _, err = self.invoke("grant", "--dir", folder, "--actions", "push", "--tasks", "t1",
                                   "--branch", "feature/x", "--user-confirmed")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.session().read()["actions"][0]["status"], "approved")
        code, _, err = self.invoke("use-action", *owner, queued_id, "--commit", commit)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.session().read()["actions"][0]["status"], "used")
        self.assert_refused(self.invoke("use-action", *owner, queued_id, "--commit", commit), "No unused")

        code, out, err = self.invoke("request", *owner, "t1", "push", "--commit", commit,
                                     "--branch", "feature/x", "--gate-passed")
        self.assertEqual(code, 0, err)
        approved_id, approved_status = out.split()
        self.assertEqual(approved_status, "approved")
        self.assertNotEqual(approved_id, queued_id)

        code, out, err = self.invoke("request", *owner, "t1", "release", "--commit", commit,
                                     "--version", "1.0", "--gate-passed")
        self.assertEqual(code, 0, err)
        release_id, release_status = out.split()
        self.assertEqual(release_status, "queued")
        code, _, err = self.invoke("withdraw-action", *owner, release_id)
        self.assertEqual(code, 0, err)
        state = self.session().read()
        self.assertEqual(next(row for row in state["actions"] if row["id"] == release_id)["status"],
                         "withdrawn")

    def test_invalid_amounts_and_durations_are_refused(self):
        folder = self.running()
        owner = ("--dir", folder, "--chairman", "a", "--epoch", "1")
        code, _, err = self.invoke("add-task", *owner, "t1", "first")
        self.assertEqual(code, 0, err)
        for bad in ("nan", "inf", "-inf", "0", "-1"):
            with self.subTest(amount=bad):
                self.assert_refused(self.invoke("grant", "--dir", folder, "--actions", "spend",
                                                "--tasks", "t1", f"--amount={bad}", "--user-confirmed"))
                self.assert_refused(self.invoke("request", *owner, "t1", "spend", f"--amount={bad}",
                                                "--gate-passed"))
            with self.subTest(hours=bad):
                self.assert_refused(self.invoke("grant", "--dir", folder, "--actions", "push",
                                                "--tasks", "t1", "--branch", "main", f"--expires-hours={bad}",
                                                "--user-confirmed"), "finite positive")
        self.assertEqual(self.session().read()["grants"], {})
        self.assertEqual(self.session().read()["actions"], [])

    def test_unknown_ids_refuse_cleanly(self):
        folder = self.running()
        owner = ("--dir", folder, "--chairman", "a", "--epoch", "1")
        commands = [
            ("finish-task", *owner, "missing", "done"),
            ("reconcile", *owner, "missing", "note"),
            ("request", *owner, "missing", "spend", "--amount", "1", "--gate-passed"),
            ("use-action", *owner, "missing"),
            ("withdraw-action", *owner, "missing"),
            ("revoke", "--dir", folder, "missing", "--user-confirmed"),
            ("prefer", "--dir", folder, "missing", "--user-confirmed"),
            ("add-task", *owner, "t1", "first", "--needs", "missing"),
        ]
        for argv in commands:
            with self.subTest(command=argv[0]):
                self.assert_refused(self.invoke(*argv))
        self.assert_refused(self.invoke("status", "--dir", self.root / "missing"), "Cannot read session")

    def test_every_chair_command_refuses_a_stale_epoch(self):
        folder = self.running()
        owner = ("--dir", folder, "--chairman", "a", "--epoch", "1")
        code, _, err = self.invoke("add-task", *owner, "t1", "first")
        self.assertEqual(code, 0, err)
        stale = ("--dir", folder, "--chairman", "a", "--epoch", "2")
        commands = [
            ("ack", *stale), ("renew", *stale), ("checkpoint", *stale),
            ("record", *stale, "decisions", "x"), ("add-task", *stale, "t2", "second"),
            ("finish-task", *stale, "t1", "done"), ("reconcile", *stale, "missing", "note"),
            ("request", *stale, "t1", "spend", "--amount", "1", "--gate-passed"),
            ("use-action", *stale, "missing"), ("withdraw-action", *stale, "missing"), ("complete", *stale),
        ]
        for argv in commands:
            with self.subTest(command=argv[0]):
                self.assert_refused(self.invoke(*argv), "does not hold the chair")

    def test_status_plain_text_and_json_in_every_state(self):
        folder = self.running("status details")
        session = self.session()
        with session._txn() as state:
            state.update(state="BLOCKED", blocked={"kind": "approval", "reason": "owner decision needed"},
                         recovers_at=self.now + 1900)
            state["resources"] = {
                "a": {"name": "a", "eligible": False, "kind": "quota", "used": 93.5,
                      "confidence": "estimated", "reason": "pool at 93.5%"},
                "b": {"name": "b", "eligible": True, "kind": "", "used": None,
                      "confidence": "unknown", "reason": ""},
            }
            state["tasks"] = {
                "t1": {"title": "write", "phase": "one", "needs": [], "status": "open", "result": None},
                "t2": {"title": "test", "phase": "one", "needs": [], "status": "done", "result": "ok"},
            }
            state["actions"] = [{"id": "act1", "task": "t1", "action": "push", "commit": "1" * 40,
                                 "details": {"branch": "feature/x"}, "status": "queued", "grant": None}]
            state["journal"] = [{"at": self.now + i, "event": "succession", "epoch": i,
                                 "reason": f"reason {i}"} for i in range(6)]

        code, out, err = self.invoke("status", "--dir", folder)
        self.assertEqual(code, 0, err)
        expected_recovery = time.strftime("%Y-%m-%d %H:%M:%S %Z",
                                          time.localtime(self.now + 1900))
        for text in ("state: BLOCKED", "chair: a", "epoch: 1", "blocked: approval: owner decision needed",
                     f"expected recovery: {expected_recovery}", "a: quota 93.5%", "confidence estimated",
                     "reason pool at 93.5%", "b: quota unknown", "confidence unknown", "reason eligible",
                     "open: t1: write", "done: t2: test", "queued actions:", "session grant", "--actions push",
                     "--tasks t1", "--branch feature/x", "--user-confirmed", "last five succession events:",
                     "reason 1", "reason 5"):
            self.assertIn(text, out)
        self.assertNotIn("reason 0", out)

        code, out, err = self.invoke("status", "--dir", folder, "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["state"], "BLOCKED")

        for state_name in council_session.STATES:
            with self.subTest(state=state_name):
                with session._txn() as state:
                    state["state"] = state_name
                code, out, err = self.invoke("status", "--dir", folder)
                self.assertEqual(code, 0, err)
                self.assertIn(f"state: {state_name}", out)

    def test_status_lists_grants_with_usage_expiry_and_state(self):
        folder = self.running()
        owner = ("--dir", folder, "--chairman", "a", "--epoch", "1")
        code, _, err = self.invoke("add-task", *owner, "t1", "first")
        self.assertEqual(code, 0, err)

        code, out, err = self.invoke("grant", "--dir", folder, "--actions", "spend", "--tasks", "t1",
                                     "--amount", "2.5", "--user-confirmed")
        self.assertEqual(code, 0, err)
        spend_grant = out.strip()
        code, out, err = self.invoke("request", *owner, "t1", "spend", "--amount", "1.25",
                                     "--gate-passed")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.split()[1], "approved")

        started = self.now
        code, out, err = self.invoke("grant", "--dir", folder, "--actions", "push", "--tasks", "t1",
                                     "--branch", "feature/expired", "--expires-hours", "1",
                                     "--user-confirmed")
        self.assertEqual(code, 0, err)
        expired_grant = out.strip()
        self.now = started + 7200

        code, out, err = self.invoke("grant", "--dir", folder, "--actions", "release", "--tasks", "t1",
                                     "--version", "1.0", "--user-confirmed")
        self.assertEqual(code, 0, err)
        revoked_grant = out.strip()
        code, _, err = self.invoke("revoke", "--dir", folder, revoked_grant, "--user-confirmed")
        self.assertEqual(code, 0, err)

        code, out, err = self.invoke("status", "--dir", folder)
        self.assertEqual(code, 0, err)
        expiry = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(started + 3600))
        for text in (
            "grants:",
            f"{spend_grant}: active; actions spend; tasks t1; limits amount=$2.5; "
            "spent $1.25; expires none",
            f"{expired_grant}: expired; actions push; tasks t1; limits branch=feature/expired; "
            f"spent $0.00; expires {expiry}",
            f"{revoked_grant}: revoked; actions release; tasks t1; limits version=1.0; "
            "spent $0.00; expires none",
        ):
            self.assertIn(text, out)

    def test_start_refuses_a_linked_worktree(self):
        worktree = self.root / f"linked-{self.tick}"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "--detach", "-q", str(worktree), "HEAD"],
                       check=True, capture_output=True)
        try:
            self.assert_refused(self.invoke("start", "--objective", "linked", "--chairs", "a,b,c",
                                            "--user-confirmed", cwd=worktree), "linked worktree")
            self.assertFalse((worktree / ".council" / "sessions").exists())
        finally:
            subprocess.run(["git", "-C", str(self.repo), "worktree", "remove", "--force", str(worktree)],
                           check=False, capture_output=True)

    def test_status_displays_supervisor_states_and_keeps_json_unchanged(self):
        folder = self.running("supervisor status line")
        code, out, err = self.invoke("status", "--dir", folder)
        self.assertEqual(code, 0, err)
        self.assertIn("supervisor: not started", out)

        tick_at = self.now + 42.0
        status_payload = {
            "pid": 12345,
            "started_at": self.now,
            "last_tick_at": tick_at,
            "state": "RUNNING",
            "errors_in_a_row": 2,
            "next_tick_at": tick_at + 15.0,
        }
        council_supervisor.status_path(folder).write_text(json.dumps(status_payload), encoding="utf-8")
        expected_tick = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(tick_at))

        # Status file exists while lock is free -> explicitly says not running
        code, out, err = self.invoke("status", "--dir", folder)
        self.assertEqual(code, 0, err)
        sup_line = next(line for line in out.splitlines() if line.startswith("supervisor:"))
        self.assertIn("not running", sup_line)
        self.assertIn("RUNNING", sup_line)
        self.assertIn(expected_tick, sup_line)
        self.assertIn("errors in a row: 2", sup_line)

        # Status file exists while OS lock is held -> running state without 'not running'
        with council_supervisor.acquire_lock(council, folder):
            code, out, err = self.invoke("status", "--dir", folder)
        self.assertEqual(code, 0, err)
        sup_line = next(line for line in out.splitlines() if line.startswith("supervisor:"))
        self.assertNotIn("not running", sup_line)
        self.assertIn("RUNNING", sup_line)
        self.assertIn(expected_tick, sup_line)
        self.assertIn("errors in a row: 2", sup_line)

        # --json output stays strictly the session record
        code, out, err = self.invoke("status", "--dir", folder, "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), self.session().read())

    def test_supervise_confirmation_validation_reloading_locking_and_ended_session(self):
        folder = self.running("supervise cli")
        agents_file = folder / "agents.json"
        agents_file.write_text(json.dumps({"agents": {
            chair: {"argv": [sys.executable, "-c", "pass"], "status_file": f"{chair}.json"}
            for chair in ("a", "b", "c")
        }}), encoding="utf-8")

        # Owner confirmation required
        self.assert_refused(
            self.invoke("supervise", "--dir", folder, "--agents", agents_file),
            "`session supervise` needs the user's confirmation: ask them, then pass --user-confirmed.",
        )

        # Bad agents file exits 2 at once without calling supervisor.run
        bad_file = folder / "bad-agents.json"
        bad_file.write_text(json.dumps({"agents": {"a": {"argv": [], "status_file": "a.json"}}}), encoding="utf-8")
        with mock.patch.object(council_supervisor, "run", side_effect=AssertionError("should not run")):
            self.assert_refused(
                self.invoke("supervise", "--dir", folder, "--agents", bad_file, "--user-confirmed"),
                "argv",
            )

        # Foreground returns supervisor.run exit code and make_agents reloads file on every call
        seen_argv = []

        def fake_run(session, make_agents, **_kwargs):
            first = make_agents()
            seen_argv.append(list(first["a"].argv))
            agents_file.write_text(json.dumps({"agents": {
                chair: {"argv": [sys.executable, "-c", "print(2)"], "status_file": f"{chair}.json"}
                for chair in ("a", "b", "c")
            }}), encoding="utf-8")
            second = make_agents()
            seen_argv.append(list(second["a"].argv))
            return 4

        with mock.patch.object(council_supervisor, "run", side_effect=fake_run):
            code, _, err = self.invoke("supervise", "--dir", folder, "--agents", agents_file, "--user-confirmed")
        self.assertEqual(code, 4, err)
        self.assertEqual(seen_argv, [[sys.executable, "-c", "pass"], [sys.executable, "-c", "print(2)"]])

        # A held lock refuses the foreground loop; --detach only launches and leaves the decision to the child
        with council_supervisor.acquire_lock(council, folder):
            code_fg, _, err_fg = self.invoke("supervise", "--dir", folder, "--agents", agents_file, "--user-confirmed")
            with mock.patch.object(session_cli.council_process, "start", return_value="token") as start:
                code_bg, out_bg, err_bg = self.invoke("supervise", "--dir", folder, "--agents", agents_file,
                                                      "--detach", "--user-confirmed")
        self.assertEqual(code_fg, 3, err_fg)
        self.assertIn("already running", err_fg)
        self.assertEqual(code_bg, 0, err_bg)
        self.assertIn("launched", out_bg)
        self.assertNotIn("--detach", start.call_args.args[2])

        # Ended session does not start supervisor
        code, _, err = self.invoke("cancel", "--dir", folder, "--user-confirmed")
        self.assertEqual(code, 0, err)
        with mock.patch.object(council_supervisor, "run", side_effect=AssertionError("should not run")):
            code, out, err = self.invoke("supervise", "--dir", folder, "--agents", agents_file, "--user-confirmed")
        self.assertEqual(code, 0, err)
        self.assertIn("already ended", out)

        # Ended session with nothing left to stop returns 0 before validating --agents
        missing_agents = folder / "does-not-exist.json"
        with mock.patch.object(council_supervisor, "run", side_effect=AssertionError("should not run")):
            code_fg, out_fg, err_fg = self.invoke(
                "supervise", "--dir", folder, "--agents", missing_agents, "--user-confirmed"
            )
            code_bg, out_bg, err_bg = self.invoke(
                "supervise", "--dir", folder, "--agents", missing_agents, "--detach", "--user-confirmed"
            )
        self.assertEqual(code_fg, 0, err_fg)
        self.assertIn("already ended", out_fg)
        self.assertEqual(code_bg, 0, err_bg)
        self.assertIn("already ended", out_bg)

    def test_supervise_ended_session_drains_retiring_and_reports_unconfirmed(self):
        folder = self.running("ended drain")
        agents_file = folder / "agents.json"
        agents_file.write_text(json.dumps({"agents": {
            chair: {"argv": [sys.executable, "-c", "pass"], "status_file": f"{chair}.json"}
            for chair in ("a", "b", "c")
        }}), encoding="utf-8")
        session = self.session()
        with session._txn() as state:
            state["processes"].append({"agent": "a", "key": f"{state['id']}:1", "epoch": 1, "status": "open"})

        code, _, err = self.invoke("cancel", "--dir", folder, "--user-confirmed")
        self.assertEqual(code, 0, err)
        self.assertEqual(session.read()["processes"][0]["status"], "retiring")

        # When stop cannot be confirmed, supervise ticks STOPPING and exits nonzero naming the process
        seen_max_ticks = []

        def unconfirmed_run(sess, make_agents, **kwargs):
            seen_max_ticks.append(kwargs.get("max_ticks"))
            return 4

        with mock.patch.object(council_supervisor, "run", side_effect=unconfirmed_run):
            code, _, err = self.invoke("supervise", "--dir", folder, "--agents", agents_file, "--user-confirmed")
        self.assertEqual(code, 1, err)
        self.assertEqual(seen_max_ticks, [session_cli.STOPPING_MAX_TICKS])
        self.assertIn("Could not confirm stopped", err)
        self.assertIn("a (", err)

    def member_session(self, objective):
        """A session chaired by real members, whose configuration and quota probes are stand-ins."""
        config = {"members": {name: {"enabled": True, "tiers": {
            tier: {"model": f"{name}-{tier}"} for tier in council.TIERS}} for name in ("codex", "claude")}}
        for name, stand_in in (("load_config", mock.Mock(return_value=config)),
                               ("_quota_snapshot", mock.Mock(side_effect=AssertionError("should not probe")))):
            patcher = mock.patch.object(council, name, stand_in)
            patcher.start()
            self.addCleanup(patcher.stop)
        code, out, err = self.invoke("start", "--objective", objective, "--chairs", "codex,claude",
                                     "--user-confirmed", cwd=self.repo, config=config)
        self.assertEqual(code, 0, err)
        self.folder = Path(out.strip())
        return self.folder

    @contextlib.contextmanager
    def tracked_monitors(self):
        """Every quota monitor the command creates, with its `close` recorded."""
        made, create = [], session_cli.chair_monitor

        def tracked(*args):
            monitor = create(*args)
            monitor.close = mock.Mock(wraps=monitor.close)
            made.append(monitor)
            return monitor

        with mock.patch.object(session_cli, "chair_monitor", side_effect=tracked):
            yield made

    def test_supervise_without_agents_runs_members_at_the_tier_with_one_monitor(self):
        folder = self.member_session("real chairs")
        for options, tier in (((), "standard"), (("--tier", "deep"), "deep")):
            with self.subTest(tier=tier), self.tracked_monitors() as monitors:
                def fake_run(_session, make_agents, **_kwargs):
                    for agents in (make_agents(), make_agents()):
                        self.assertEqual(set(agents), {"codex", "claude"})
                        for agent in agents.values():
                            self.assertIsInstance(agent, council_agents.ChairAgent)
                            self.assertEqual(agent.argv[-2:], ["--tier", tier])
                            self.assertIs(agent.monitor, monitors[0])
                    self.assertEqual(monitors[0].members["codex"].model, f"codex-{tier}")
                    monitors[0].close.assert_not_called()
                    return 4

                with mock.patch.object(council_supervisor, "run", side_effect=fake_run) as run:
                    code, _, err = self.invoke("supervise", "--dir", folder, *options, "--user-confirmed")
                self.assertEqual(code, 4, err)
                run.assert_called_once()
                self.assertEqual(len(monitors), 1)
                monitors[0].close.assert_called_once_with()

        with self.tracked_monitors() as monitors, \
                mock.patch.object(council_supervisor, "run", side_effect=RuntimeError("loop fault")):
            with self.assertRaisesRegex(RuntimeError, "loop fault"):
                self.invoke("supervise", "--dir", folder, "--user-confirmed")
        self.assertEqual(len(monitors), 1)
        monitors[0].close.assert_called_once_with()

    def test_supervise_refuses_tier_with_agents_and_chairs_that_are_not_members(self):
        folder = self.member_session("tier refusal")
        with mock.patch.object(council_supervisor, "run", side_effect=AssertionError("should not run")), \
                mock.patch.object(session_cli.council_process, "start",
                                  side_effect=AssertionError("should not launch")):
            for extra in ((), ("--detach",)):
                with self.subTest(extra=extra):
                    self.assert_refused(self.invoke("supervise", "--dir", folder, "--agents", folder / "agents.json",
                                                    "--tier", "fast", *extra, "--user-confirmed"), "--tier")
            other = self.start("no members")
            for extra in ((), ("--detach",)):
                with self.subTest(other=extra):
                    self.assert_refused(self.invoke("supervise", "--dir", other, *extra, "--user-confirmed"),
                                        "a, b, c")

    def test_a_failed_detached_launch_points_to_the_status(self):
        folder = self.member_session("late launch failure")
        for stopped, says in ((True, "a chair or work step that it already started may still be running"),
                              (False, "it may still be running")):
            with self.subTest(stopped=stopped), \
                    mock.patch.object(session_cli.council_process, "start", side_effect=OSError("late")), \
                    mock.patch.object(session_cli.council_process, "stop", return_value=stopped):
                code, _, err = self.invoke("supervise", "--dir", folder, "--detach", "--user-confirmed")
                self.assertEqual(code, 1)
                self.assertIn(says, err)
                self.assertIn("session status --dir", err)

    def test_supervise_detach_forwards_the_agents_file_or_the_tier(self):
        folder = self.member_session("detach options")
        agents_file = folder / "agents.json"
        agents_file.write_text(json.dumps({"agents": {
            chair: {"argv": [sys.executable, "-c", "pass"], "status_file": f"{chair}.json"}
            for chair in ("codex", "claude")
        }}), encoding="utf-8")
        for options, forwarded in (((), ["--tier", "standard"]), (("--tier", "fast"), ["--tier", "fast"]),
                                   (("--agents", agents_file), ["--agents", str(agents_file.resolve())])):
            with self.subTest(forwarded=forwarded), self.tracked_monitors() as monitors, \
                    mock.patch.object(session_cli.council_process, "start", return_value="token") as start:
                code, _, err = self.invoke("supervise", "--dir", folder, *options, "--detach", "--user-confirmed")
                self.assertEqual(code, 0, err)
                argv = start.call_args.args[2]
                self.assertEqual(argv[argv.index("--dir") + 2:], [*forwarded, "--user-confirmed"])
                self.assertEqual(len(monitors), 0 if "--agents" in forwarded else 1)
                for monitor in monitors:
                    monitor.close.assert_called_once_with()

    def test_release_requires_confirmation_and_ended_session(self):
        folder = self.running("release cli")
        self.assert_refused(
            self.invoke("release", "--dir", folder, "r1"),
            "`session release` needs the user's confirmation: ask them, then pass --user-confirmed.",
        )
        self.assert_refused(
            self.invoke("release", "--dir", folder, "r1", "--user-confirmed"),
            "End or cancel the session",
        )
        run_dir = self.repo / ".council" / "runs" / "r1"
        run_dir.mkdir(parents=True, exist_ok=True)
        ledger = {
            "version": 1, "run_id": "r" * 32, "checkout": str(self.repo), "chair": "claude",
            "chairs": ["claude"], "epoch": 1, "offer": None, "authors": [],
            "policy": {"votes": 1, "reviewers": []}, "ops": [], "progress": {"git": {}},
            "candidates": [], "worktrees": [],
            "session": {"id": self.session().read()["id"], "folder": f".council/sessions/{folder.name}", "run": "r1"},
        }
        council.save_ledger(run_dir, ledger)
        self.assertEqual(self.invoke("cancel", "--dir", folder, "--user-confirmed")[0], 0)
        code, _, err = self.invoke("release", "--dir", folder, "r1", "--user-confirmed")
        self.assertEqual(code, 0, err)
        released = council.load_ledger(run_dir)
        self.assertNotIn("session", released)
        self.assertEqual(released["chair_events"][-1]["action"], "release")
        self.assertIn("r1", self.session().read()["released_runs"])


if __name__ == "__main__":
    unittest.main()
