"""Codex work that is finished is kept when the process hangs, and a real timeout keeps what was said."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import council  # noqa: E402

# Prints the given lines, then exits with the given code or hangs with a child of its own.
STUB = """
import subprocess, sys, time
from pathlib import Path
here = Path(__file__).parent
sys.stdin.read()
(here / "argv").write_text(" ".join(sys.argv[1:]))
print((here / "lines").read_text(encoding="utf-8"), flush=True)
code = (here / "code").read_text()
if code != "hang":
    sys.exit(int(code))
child = subprocess.Popen([sys.executable, "-c",
    "import sys,time\\nwhile True: open(sys.argv[1],'a').write('x'); time.sleep(0.1)", str(here / "beat")])
time.sleep(120)
"""


def said(text, phase="commentary"):
    return {"type": "item.completed", "item": {"type": "agent_message", "text": text, "phase": phase}}


COMMAND = {"type": "item.started", "item": {"type": "command_execution", "command": "git status"}}
FINAL = said("## Changed\nall of it", "final_answer")


class CodexFinishTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "stub.py").write_text(STUB, encoding="utf-8")
        (self.dir / "prompt.md").write_text("Do the task.", encoding="utf-8")

    def run_stub(self, lines, code="hang", timeout=30, grace=1, member="codex"):
        (self.dir / "lines").write_text(
            "\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines), encoding="utf-8")
        (self.dir / "code").write_text(str(code))
        adapter = council.ADAPTERS[member]
        argv = [sys.executable, str(self.dir / "stub.py")]
        with patch.object(adapter, "executable", return_value="stub"), \
                patch.object(adapter, "check_auth", return_value="ready"), \
                patch.object(adapter, "build", return_value=(argv, "Do the task.")), \
                patch.object(council, "FINISH_GRACE", grace):
            return council.run_member(member, self.dir / "prompt.md", self.dir, self.dir, {}, timeout)

    def assert_child_stopped(self):
        beat = self.dir / "beat"
        size = beat.stat().st_size if beat.exists() else 0
        time.sleep(0.6)
        self.assertEqual(size, beat.stat().st_size if beat.exists() else 0)

    def test_finished_turn_that_hangs_is_kept(self):
        result = self.run_stub([said("Working."), COMMAND, FINAL])
        self.assertTrue(result.ok, result.notes)
        self.assertFalse(result.timed_out)
        self.assertEqual("## Changed\nall of it", result.text)
        self.assertEqual("## Changed\nall of it", (self.dir / "codex.raw.md").read_text(encoding="utf-8"))
        self.assertIn("did not exit", " ".join(result.notes))
        self.assertLess(result.seconds, 20)
        self.assertIn("--json", (self.dir / "argv").read_text())
        self.assert_child_stopped()

    def test_finished_turn_is_kept_when_time_runs_out_during_the_grace(self):
        result = self.run_stub([FINAL], timeout=3, grace=60)
        self.assertTrue(result.ok, result.notes)
        self.assertFalse(result.timed_out)

    def test_unfinished_turn_times_out_and_keeps_its_messages(self):
        for lines in ([said("Read the code."), COMMAND, said("Tests are running.")],
                      [said("Read the code."), FINAL, COMMAND],
                      [FINAL, said("A hook sent me back.")]):
            with self.subTest(lines=lines):
                result = self.run_stub(lines, timeout=4)
                self.assertTrue(result.timed_out)
                self.assertFalse(result.ok)
                self.assertTrue(result.text.startswith("(Unfinished: stopped after 4s."), result.text)
                for line in lines:
                    if line is not COMMAND:
                        self.assertIn(line["item"]["text"], result.text)
                self.assertFalse((self.dir / "codex.raw.md").exists())
                self.assert_child_stopped()

    def test_normal_exit(self):
        result = self.run_stub([said("Working."), FINAL, {"type": "turn.completed", "usage": {}}], code=0)
        self.assertTrue(result.ok, result.notes)
        self.assertEqual(("## Changed\nall of it", 0, []), (result.text, result.exit_code, result.notes))

    def test_errors_in_the_stream_are_still_classified(self):
        for message, status in (("You've hit your usage limit. Try again later.", "QUOTA"),
                                ("Your refresh token was revoked.", "AUTH"),
                                ("This content was flagged for possible cybersecurity risk.", "REFUSED"),
                                ("The model is not supported.", "FAILED")):
            with self.subTest(status=status):
                result = self.run_stub([said("The weekly limit reached test is next."),
                                        {"type": "error", "message": message},
                                        {"type": "turn.failed", "error": {"message": message}}], code=1)
                self.assertFalse(result.ok)
                self.assertEqual(status, result.failure_status)

    def test_other_members_keep_partial_output_but_not_a_login_prompt(self):
        result = self.run_stub(["Half an answer"], timeout=3, member="claude")
        self.assertTrue(result.timed_out)
        self.assertIn("Half an answer", result.text)
        result = self.run_stub(["Please log in: https://example.test/?code=secret"], timeout=3, member="claude")
        self.assertTrue(result.timed_out)
        self.assertEqual("", result.text)

    def test_malformed_events_are_ignored(self):
        out = council._codex_output('[]\n{"type": "item.completed", "item": null}\nnull\nlauncher broke\n')
        self.assertEqual((False, "", []), (out.finished, out.answer, out.messages))
        self.assertIn("launcher broke", out.other)


if __name__ == "__main__":
    unittest.main()
