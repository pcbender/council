"""Process containment with disposable Python programs, never an agent CLI."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import council_process as processes  # noqa: E402


# Bound every sleeper's lifetime independently of the system under test.
SLEEPER = """
import os, time
with open('starts', 'a') as out:
    print(os.getpid(), file=out)
for _ in range(300):
    if os.path.exists("release"):
        break
    time.sleep(.05)
"""
ORPHAN = """
import os, subprocess, sys
from pathlib import Path
Path('parent').write_text(str(os.getpid()))
subprocess.Popen([sys.executable, '-B', '-c', sys.argv[1]])
"""
CALLER = """
import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import council_process as processes
mode = sys.argv[2]
if mode == 'job':
    job = processes._own_job('Test-' + processes.uuid.uuid4().hex)
if mode.startswith('race'):
    Path(mode).touch()
    while not Path('go').exists():
        time.sleep(.01)
if mode == 'crash':
    # The program has begun, but start has not returned to the caller.
    def wait(directory):
        while True:
            time.sleep(1)
    processes._await_launch = wait
try:
    token = processes.start('state', 'key', [sys.executable, '-B', '-c', sys.argv[3]],
                            '.', os.environ, log='out')
except OSError as exc:
    if mode != 'race-stop' or 'stopped' not in str(exc):
        raise
    token = 'stopped'
print(token, flush=True)
"""


def wait_for(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"condition not met within {timeout} seconds")
        time.sleep(.03)


class ProcessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="process test ", dir=SCRIPTS.parent)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.folder = self.base / "state"
        self.log = self.base / "out"
        self.starts = self.base / "starts"
        self.addCleanup(self.cleanup_processes)

    def cleanup_processes(self):
        (self.base / "release").touch()
        if self.folder.exists():
            for directory in self.folder.iterdir():
                if directory.is_dir():
                    processes.stop(self.folder, directory.name, grace=0)
        # Independent fallback for any recorded test child if containment failed.
        if self.starts.exists():
            for line in self.starts.read_text().splitlines():
                pid = int(line)
                if processes._created(pid) is not None:
                    wait_for(lambda: processes._created(pid) is None, 17)

    def launch(self, code=SLEEPER, *args, **kwargs):
        return processes.start(self.folder, "key", [sys.executable, "-B", "-c", code, *args],
                               self.base, kwargs.pop("env", os.environ), log=self.log, **kwargs)

    def caller(self, mode):
        p = subprocess.Popen([sys.executable, "-B", "-c", CALLER, str(SCRIPTS), mode, SLEEPER],
                             cwd=self.base, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(self.end_caller, p)
        return p

    @staticmethod
    def end_caller(p):
        if p.poll() is None:
            p.kill()
        p.wait(timeout=5)

    def result(self, p):
        stdout, _ = p.communicate(timeout=40)
        self.assertEqual(0, p.returncode)
        return stdout.strip()

    def first_pid(self):
        wait_for(lambda: self.starts.exists() and self.starts.read_text().strip())
        return int(self.starts.read_text().splitlines()[0])

    def check_survival(self, mode):
        token = self.result(self.caller(mode))
        pid = self.first_pid()
        self.assertTrue(processes.alive(self.folder, token))
        self.assertIsNotNone(processes._created(pid))
        self.assertTrue(processes.stop(self.folder, token, grace=.5))
        self.assertIsNone(processes._created(pid))
        self.assertFalse(processes.alive(self.folder, token))
        self.assertTrue(processes.stop(self.folder, token))

    def test_caller_exit(self):
        self.check_survival("normal")

    @unittest.skipUnless(os.name == "nt", "Windows job")
    def test_caller_in_non_breakaway_kill_on_close_job(self):
        # _own_job enrolls the caller and sets only KILL_ON_JOB_CLOSE.
        self.check_survival("job")

    def direct_host(self, argv):
        # Exercise containment independently of the caller-to-host WMI handoff.
        directory = self.folder / processes.token("key")
        directory.mkdir(parents=True, exist_ok=True)
        payload = json.dumps([argv, str(self.base), dict(os.environ), "", str(self.log)])
        code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import council_process as processes
processes._host(Path(sys.argv[2]), sys.stdin.buffer.read())
"""
        options = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
                   else {"start_new_session": True})
        host = subprocess.Popen([sys.executable, "-B", "-c", code, str(SCRIPTS), str(directory)],
                                stdin=subprocess.PIPE, **options)
        self.addCleanup(self.end_caller, host)
        with host.stdin:
            host.stdin.write(payload.encode("ascii"))
        return host

    def test_host_crash_with_orphaned_grandchild(self):
        token = processes.token("key")
        host = self.direct_host([sys.executable, "-B", "-c", ORPHAN, SLEEPER])
        pid = self.first_pid()
        parent = int((self.base / "parent").read_text())
        wait_for(lambda: processes._created(parent) is None)
        self.assertTrue(processes.alive(self.folder, token))
        self.end_caller(host)
        self.assertFalse((self.folder / token / "done").exists())
        if os.name == "nt":
            wait_for(lambda: processes._created(pid) is None)
            self.assertFalse(processes.alive(self.folder, token))
            self.assertTrue(processes.stop(self.folder, token, grace=0))
            self.assertTrue(processes.stop(self.folder, token))
        else:
            self.assertIsNotNone(processes._created(pid))
            if sys.platform.startswith("linux"):
                self.assertTrue(processes.alive(self.folder, token))
            self.assertFalse(processes.stop(self.folder, token, grace=0))
            (self.base / "release").touch()
            wait_for(lambda: processes._created(pid) is None)
            self.assertFalse(processes.stop(self.folder, token))

    def test_stop_before_start(self):
        token = processes.token("key")
        self.assertEqual(hashlib.sha256(b"key").hexdigest(), token)
        self.assertFalse(self.folder.exists())
        self.assertTrue(processes.stop(self.folder, token))
        self.assertTrue(processes.stop(self.folder, "key"))
        self.assertFalse(processes.alive(self.folder, token))
        with mock.patch.object(processes.time, "sleep", side_effect=AssertionError("waited")):
            with self.assertRaisesRegex(OSError, "stopped"):
                self.launch()
            with self.assertRaisesRegex(OSError, "stopped"):
                processes.start(self.folder, token, [], self.base, {}, log=self.log)
        # A delayed host from a crashed caller must also lose the claim.
        host = self.direct_host([sys.executable, "-B", "-c", SLEEPER])
        self.assertEqual(0, host.wait(timeout=10))
        self.assertFalse(self.starts.exists())

    def test_concurrent_start_and_stop(self):
        caller = self.caller("race-stop")
        wait_for(lambda: (self.base / "race-stop").exists())
        (self.base / "go").touch()
        token = processes.token("key")
        self.assertTrue(processes.stop(self.folder, token))
        result = self.result(caller)
        if result == "stopped":
            self.assertFalse(self.starts.exists())
        else:
            self.assertEqual(token, result)
            if self.starts.exists():
                # Termination can interrupt the child before its first write.
                for line in self.starts.read_text().splitlines():
                    self.assertIsNone(processes._created(int(line)))
        self.assertFalse(processes.alive(self.folder, token))
        self.assertTrue(processes.stop(self.folder, token))

    def test_start_wins_during_stop(self):
        # Stop observed no record, but another process claims it before os.link.
        claim = processes._claim

        def start_before_claim(directory, record):
            self.assertEqual(directory.name, self.result(self.caller("normal")))
            self.first_pid()
            return claim(directory, record)

        with mock.patch.object(processes, "_claim", start_before_claim):
            self.assertTrue(processes.stop(self.folder, "key", grace=.2))
        self.assertIsNone(processes._created(self.first_pid()))
        self.assertFalse(processes.alive(self.folder, "key"))

    def test_failed_program(self):
        host = self.direct_host([str(self.base / "nonexistent-program")])
        self.assertEqual(0, host.wait(timeout=10))
        with self.assertRaisesRegex(OSError, "could not start"):
            self.launch()
        self.assertFalse(processes.alive(self.folder, "key"))
        self.assertTrue(processes.stop(self.folder, "key"))
        self.assertTrue(processes.stop(self.folder, processes.token("key")))
        self.assertFalse(self.starts.exists())

    def test_crash_before_start_returns(self):
        caller = self.caller("crash")
        pid = self.first_pid()
        self.assertIsNone(caller.poll())
        self.end_caller(caller)
        token = self.launch()
        self.assertTrue(processes.alive(self.folder, token))
        self.assertIsNotNone(processes._created(pid))
        self.assertTrue(processes.stop(self.folder, token, grace=.2))
        self.assertEqual([str(pid)], self.starts.read_text().splitlines())

    def test_race_and_replay_even_after_exit(self):
        callers = [self.caller("race1"), self.caller("race2")]
        wait_for(lambda: all((self.base / p).exists() for p in ("race1", "race2")))
        (self.base / "go").touch()
        one, two = map(self.result, callers)
        self.assertEqual(one, two)
        pid = self.first_pid()
        self.assertEqual(one, self.launch())
        self.assertTrue(processes.stop(self.folder, one, grace=.2))
        self.assertEqual(one, self.launch())
        self.assertFalse(processes.alive(self.folder, one))
        self.assertEqual([str(pid)], self.starts.read_text().splitlines())

    def test_orphan(self):
        token = self.launch(ORPHAN, SLEEPER)
        pid = self.first_pid()
        parent = int((self.base / "parent").read_text())
        wait_for(lambda: processes._created(parent) is None)
        self.assertTrue(processes.alive(self.folder, token))
        wait_for(lambda: not processes.running(self.folder, token))  # only its helper is left
        self.assertTrue(processes.stop(self.folder, token, grace=.2))
        self.assertIsNone(processes._created(pid))

    def test_ignores_polite_request_and_does_not_read_stdin(self):
        token = self.launch("""
import signal
from pathlib import Path
def ignore(*args):
    Path('asked').touch()
signal.signal(getattr(signal, 'SIGBREAK', signal.SIGTERM), ignore)
""" + SLEEPER, stdin_text="x" * 200000)
        pid = self.first_pid()
        start = time.monotonic()
        self.assertTrue(processes.stop(self.folder, token, grace=.5))
        self.assertGreaterEqual(time.monotonic() - start, .45)
        self.assertIsNone(processes._created(pid))
        self.assertTrue((self.base / "asked").exists())

    def test_arguments_environment_input_log(self):
        special = 'two words "double" & %PATH% \\'
        secret = uuid.uuid4().hex + special
        self.log.write_bytes(b"before\n")
        token = self.launch("""
import hashlib, json, os, sys
value = os.environ["TEST_SECRET"]
print(json.dumps([sys.argv[1:], hashlib.sha256(value.encode()).hexdigest(),
                  sys.stdin.buffer.read().decode()]), flush=True)
print("stderr", file=sys.stderr)
""", special, "", "more", env={**os.environ, "TEST_SECRET": secret}, stdin_text="hello \u2603\n")
        wait_for(lambda: not processes.alive(self.folder, token))
        before, data, err = self.log.read_text().splitlines()
        self.assertEqual(("before", "stderr"), (before, err))
        self.assertEqual([[special, "", "more"], hashlib.sha256(secret.encode()).hexdigest(),
                          "hello \u2603\n"], json.loads(data))
        self.assertTrue(processes.stop(self.folder, token))
        for path in self.folder.rglob("*"):
            if path.is_file():
                self.assertNotIn(secret[:32].encode(), path.read_bytes())

    def test_reused_pid(self):
        token = processes.token("key")
        directory = self.folder / token
        directory.mkdir(parents=True)
        pid = os.getpid()
        birth = processes._created(pid)
        stale = birth + 1 if isinstance(birth, int) else birth + "-stale"
        processes._claim(directory, {"pid": pid, "created": stale, "job": uuid.uuid4().hex})
        (directory / "started").touch()
        self.assertFalse(processes.alive(self.folder, token))
        self.assertEqual(os.name == "nt", processes.stop(self.folder, token, grace=0))
        self.assertEqual(birth, processes._created(pid))

    @unittest.skipUnless(os.name == "nt" or sys.platform.startswith("linux"), "boot identity")
    def test_previous_boot(self):
        directory = self.folder / processes.token("key")
        directory.mkdir(parents=True)
        # Reuse a live PID with a pre-boot FILETIME or a different Linux boot ID.
        pid = os.getpid()
        birth = processes._created(pid)
        old = 1 if os.name == "nt" else str(uuid.uuid4()) + ":" + birth.split(":")[1]
        processes._claim(directory, {"pid": pid, "created": old, "job": uuid.uuid4().hex})
        self.assertFalse(processes.alive(self.folder, "key"))
        self.assertTrue(processes.stop(self.folder, "key"))
        self.assertEqual(birth, processes._created(pid))

    @unittest.skipUnless(os.name == "nt", "Windows PID access")
    def test_access_denied_for_reused_pid(self):
        directory = self.folder / processes.token("key")
        directory.mkdir(parents=True)
        processes._claim(directory, {"pid": 123, "created": 1, "job": uuid.uuid4().hex})

        def denied(*args):
            processes.ct.set_last_error(5)
            return None

        with mock.patch.object(processes, "_open_process", denied):
            self.assertFalse(processes.alive(self.folder, "key"))
            self.assertTrue(processes.stop(self.folder, "key"))

    @unittest.skipUnless(os.name == "nt", "Windows job access")
    def test_job_lookup_error_is_not_proof_of_exit(self):
        directory = self.folder / processes.token("key")
        directory.mkdir(parents=True)
        processes._claim(directory, {"pid": os.getpid(), "created": 1, "job": uuid.uuid4().hex})

        def denied(*args):
            processes.ct.set_last_error(5)
            return None

        with mock.patch.object(processes, "_open_job", denied):
            self.assertFalse(processes.stop(self.folder, "key"))
        self.assertFalse((directory / "done").exists())

    @unittest.skipIf(os.name == "nt", "POSIX sessions")
    def test_a_helper_in_a_session_of_its_own_is_no_escape_while_its_parent_stops_it(self):
        token = self.launch("""
import os, signal, subprocess, sys, time
helper = subprocess.Popen([sys.executable, '-B', '-c', sys.argv[1]], start_new_session=True)
def stop(*_):
    helper.kill()
    helper.wait()
    sys.exit()
signal.signal(signal.SIGTERM, stop)
while True:
    time.sleep(1)
""", SLEEPER)
        pid = self.first_pid()
        time.sleep(.5)  # several looks at both
        self.assertTrue(processes.stop(self.folder, token))
        self.assertIsNone(processes._created(pid))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux subreaper")
    def test_escaped_orphan_cannot_be_certified(self):
        token = self.launch("""
import subprocess, sys
subprocess.Popen([sys.executable, '-B', '-c', sys.argv[1]], start_new_session=True)
""", SLEEPER)
        pid = self.first_pid()
        wait_for(lambda: (self.folder / token / "escaped").exists())
        self.assertTrue(processes.alive(self.folder, token))
        self.assertFalse(processes.stop(self.folder, token, grace=.2))
        self.assertIsNone(processes._created(pid))
        self.assertFalse(processes.stop(self.folder, token))


if __name__ == "__main__":
    unittest.main()
