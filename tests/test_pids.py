"""Every stop command runs inside a new, private repository of disposable children."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import council
import council_pids as pids
import council_process as process


class Agents(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "COUNCIL_"))}
        env.update(HOME=str(self.root), USERPROFILE=str(self.root), GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1")
        clean = patch.dict(os.environ, env, clear=True)
        clean.start()
        self.addCleanup(clean.stop)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        self.exclude = self.root / ".git/info/exclude"
        self.exclude.write_text(".council/\n")
        self.folder = self.root / ".council/agents"
        self.run_dir = self.root / ".council/runs/first"
        self.run_dir.mkdir(parents=True)
        self.assertEqual(pids._folder(self.root), self.folder)

    def child(self, code="import time; time.sleep(25)"):
        proc = subprocess.Popen([sys.executable, "-c", code], cwd=self.root, start_new_session=os.name != "nt")

        def cleanup():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)

        self.addCleanup(cleanup)
        return proc

    def record(self, child, role="worker", run=None, **kw):
        return pids._record(self.folder, child.pid, process.created(child.pid), "python",
                            role=role, member="codex", workspace=str(self.root),
                            run=str(run or self.run_dir), op=kw.get("op"), task_id=kw.get("task_id"))

    def cli(self, *args, expected=0):
        result = subprocess.run([sys.executable, str(SCRIPTS / "council.py"), "agents", *args],
                                cwd=self.root, capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout

    def test_lifecycle(self):
        # The provider waits for its own entry, saving what it saw before it exits.
        for kind in ("success", "failure", "timeout"):
            with self.subTest(kind=kind):
                seen = self.root / "seen"
                seen.unlink(missing_ok=True)
                code = """
from pathlib import Path
import time, sys
while not (files := list(Path('.council/agents').glob('*.json'))):
    time.sleep(.01)
Path('seen').write_bytes(files[0].read_bytes())
if sys.argv[1] == 'timeout':
    time.sleep(20)
sys.exit(int(sys.argv[1] == 'failure'))
"""
                with pids.dispatch(self.root, self.run_dir, "reviewer", "openrouter", {"id": "op1"}, "abc"):
                    argv = [sys.executable, "-c", code, kind]
                    if kind == "timeout":
                        with self.assertRaises(subprocess.TimeoutExpired):
                            council._run_plain(argv, "private prompt", self.root, 2)
                    else:
                        result = council._run_plain(argv, "private prompt", self.root, 5)
                        self.assertEqual(result.returncode, int(kind == "failure"))
                row = json.loads(seen.read_bytes())
                self.assertEqual(row["member"], "openrouter")
                self.assertEqual(row["host"], pids._program(sys.executable))
                self.assertEqual(row["op"], "op1")
                self.assertEqual(row["launcher_pid"], os.getpid())
                self.assertNotIn(code, row.values())
                self.assertNotIn("private prompt", row.values())
                self.assertEqual(list(self.folder.iterdir()), [])

    @unittest.skipIf(os.name == "nt", "stdlib pty")
    def test_pty(self):
        code = ("from pathlib import Path\nimport time\n"
                "while not list(Path('.council/agents').glob('*.json')): time.sleep(.01)\n"
                "print('registered')")
        text, status = council._run_pty([sys.executable, "-c", code], self.root, 5)
        self.assertEqual(status, 0)
        self.assertIn("registered", text)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_recycled_parent_ends_the_search(self):
        table = {1: (2, "python"), 2: (3, "agy"), 3: (0, "codex")}
        with patch.object(process, "created", side_effect={1: 100, 2: 120, 3: 30}.get):
            self.assertEqual(list(pids._parents(table, 1)), [])

    def test_stale_neither_listed_nor_killed(self):
        child = self.child()
        path = self.record(child)
        row = json.loads(path.read_bytes())
        row["created"] = "wrong"
        for args in (("--json",), ("stop", path.stem)):
            path.write_text(json.dumps(row))
            output = self.cli(*args)
            if args[0] == "--json":
                self.assertEqual(json.loads(output), [])
            else:
                self.assertIn("already gone", output)
            self.assertFalse(path.exists())
            self.assertIsNone(child.poll())

    def test_worker_tree_and_launcher(self):
        worker = self.child("""
import subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])
Path('child').write_text(str(child.pid))
time.sleep(20)
""")
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if (self.root / "child").exists() and (self.root / "child").read_text().isdigit():
                break
            time.sleep(.02)
        child = int((self.root / "child").read_text())
        birth = process.created(child)
        self.assertIsNotNone(birth)
        path = self.record(worker)
        result = self.cli("stop", path.stem)
        self.assertIn("stopped", result)
        self.assertNotIn("reconcile", result)
        worker.wait(timeout=5)
        self.assertNotEqual(process.created(child), birth)
        self.assertFalse(path.exists())

    def test_chair_host_and_confirmations(self):
        chair = self.child()
        parent = {os.getpid(): (chair.pid, "python"), chair.pid: (0, "AgY.exe")}
        # Simulate an older parent for the ancestry check, using the actual
        # child's creation identity in every record.
        birth = process.created(chair.pid)
        real = process.created
        def later(pid):
            if pid == os.getpid() and os.name == "nt":
                return birth + 1
            if pid == os.getpid():
                return birth
            return real(pid)

        with patch.object(pids, "_table", return_value=parent), patch.object(process, "created", later):
            pids.chair(self.run_dir, "codex")
            first, = json.loads(self.cli("--json"))
            pids.chair(self.run_dir, "claude")
        row, = json.loads(self.cli("--json"))
        self.assertEqual((first["id"], first["started_at"]), (row["id"], row["started_at"]))
        self.assertEqual((row["role"], row["member"], row["host"]), ("chair", "claude", "agy"))
        self.assertIn("refused", self.cli("stop", row["id"], expected=1))
        worker, other = self.child(), self.child()
        self.record(worker)
        self.record(other, "consult", self.root / "another")
        self.cli("stop", "--all", "--dir", str(self.run_dir))
        worker.wait(timeout=5)
        self.assertIsNone(other.poll())
        self.cli("stop", "--all", "--user-confirmed")
        other.wait(timeout=5)
        self.assertIsNone(chair.poll())
        self.assertIn("stopped", self.cli("stop", row["id"], "--user-confirmed"))
        chair.wait(timeout=5)

    def test_ancestor_even_when_confirmed(self):
        # The parent under test is itself disposable, never the test runner.
        parent = self.child(f"""
import subprocess, sys, time
from pathlib import Path
while not (files := list(Path('.council/agents').glob('*.json'))): time.sleep(.01)
cmd = [sys.executable, {str(SCRIPTS / 'council.py')!r}, 'agents']
out = subprocess.check_output(cmd)
stop = subprocess.run(cmd + ['stop', files[0].stem, '--user-confirmed'], capture_output=True)
Path('result').write_bytes(out + stop.stdout)
sys.exit(int(stop.returncode != 1))
""")
        self.record(parent, "chair")
        self.assertEqual(parent.wait(timeout=12), 0)
        output = (self.root / "result").read_text()
        self.assertIn("this session", output)
        self.assertIn("refused", output)

    def test_session_hosts(self):
        session = self.root / ".council/sessions/test"
        session.mkdir(parents=True)
        state = {"processes": [{"key": "test:1", "agent": "claude"}]}
        (session / "session.json").write_text(json.dumps(state))
        children = []
        for key in ("test:1", "supervisor:test:abc"):
            child = self.child()
            children.append(child)
            claim = session / "processes" / process.token(key) / "host.json"
            claim.parent.mkdir(parents=True)
            claim.write_text(json.dumps(dict(pid=child.pid, created=process.created(child.pid))))
        rows = json.loads(self.cli("--json"))
        self.assertEqual({r["role"] for r in rows}, {"chair", "supervisor"})
        result = self.cli("stop", *(r["id"] for r in rows), "--user-confirmed", expected=1)
        self.assertEqual(result.count("session cancel --dir"), 2)
        self.assertTrue(all(c.poll() is None for c in children))

    def test_orphan_and_escaping(self):
        child = self.child()
        path = self.record(child, task_id="hi\x1b[31m", op="op12")
        row = json.loads(path.read_bytes())
        row["launcher_created"] = "wrong"
        path.write_text(json.dumps(row))
        output = self.cli()
        self.assertNotIn("\x1b", output)
        self.assertIn(r"hi\x1b", output)
        hint = self.cli("stop", path.stem)
        self.assertIn("chair reconcile", hint)
        self.assertIn("--op op12", hint)

    def test_concurrent_stops(self):
        child = self.child()
        path = self.record(child)
        cmd = [sys.executable, str(SCRIPTS / "council.py"), "agents", "stop", path.stem]
        with subprocess.Popen(cmd, cwd=self.root, stdout=subprocess.PIPE) as other:
            output = self.cli("stop", path.stem)
            second = other.communicate(timeout=15)[0].decode()
            self.assertEqual(other.returncode, 0, second)
        self.assertIn("stopped", output + second)
        child.wait(timeout=5)
        self.assertFalse(path.exists())

    def test_creation_change_before_kill(self):
        child = self.child()
        row = json.loads(self.record(child).read_bytes())
        row["created"] = "replaced"
        with patch.object(pids, "_tree", return_value={child.pid: row["created"]}):
            self.assertEqual(pids._stop(row, {}), "already gone")
        self.assertIsNone(child.poll())

    def test_tree_checks_parents_again_instead_of_the_clock(self):
        births = {10: 100, 11: 120, 12: 10 ** 30}
        before = {10: (1, "codex"), 11: (10, "git"), 12: (10, "git")}
        after = {**before, 11: (99, "unrelated")}  # 11 exited and its PID was reused
        with patch.object(pids, "_table", side_effect=[before, after]), \
                patch.object(process, "created", side_effect=births.get):
            self.assertEqual(pids._tree(10, 100), {10: 100, 12: 10 ** 30})

    def test_damaged_records_do_not_hide_the_others(self):
        child = self.child()
        path = self.record(child)
        row = json.loads(path.read_bytes())
        damaged = {"a": b"{", "b": b"[]", "c": json.dumps(dict(row, id="c", pid="7")).encode(),
                   "d": json.dumps({k: v for k, v in row.items() if k != "role"} | {"id": "d"}).encode(),
                   "e": json.dumps(dict(row, id="e", run=7)).encode()}
        for name, text in damaged.items():
            (self.folder / f"{name}.json").write_bytes(text)
        listed, = json.loads(self.cli("--json"))
        self.assertEqual(listed["id"], path.stem)
        self.assertIn("stopped", self.cli("stop", "--all", "--dir", str(self.run_dir)))
        child.wait(timeout=5)

    def test_a_damaged_chair_record_is_replaced(self):
        child = self.child()
        path = self.record(child, "chair")
        for text in (b"{", b"[]", b"{}"):
            path.write_bytes(text)
            self.assertEqual(self.record(child, "chair"), path)
            self.assertEqual(json.loads(path.read_bytes())["role"], "chair")

    def test_a_record_in_use_is_read_again(self):
        path = self.record(self.child())
        read, busy = Path.read_bytes, []

        def refuse_at_first(file):
            if len(busy) < 3:
                busy.append(file)
                raise PermissionError(13, "in use")
            return read(file)

        with patch.object(Path, "read_bytes", refuse_at_first):
            row, = pids._live(self.folder)
        self.assertEqual((row["id"], len(busy)), (path.stem, 3))

    def test_hosts_of_an_unreadable_session_stay_protected(self):
        host, worker = self.child(), self.child()
        session = self.root / ".council/sessions/test"
        claim = session / "processes" / process.token("test:1") / "host.json"
        claim.parent.mkdir(parents=True)
        claim.write_text(json.dumps(dict(pid=host.pid, created=process.created(host.pid))))
        self.record(worker)
        for text in ("{", "[]", '{"processes": [{}]}'):
            (session / "session.json").write_text(text)
            rows = {r["pid"]: r for r in json.loads(self.cli("--json"))}
            self.assertEqual(rows[host.pid]["session"], str(session))
            self.assertIn("session cancel", self.cli("stop", rows[host.pid]["id"], "--user-confirmed", expected=1))
        self.cli("stop", "--all")
        worker.wait(timeout=5)
        self.assertIsNone(host.poll())

    def test_a_confirmed_chair_stops_with_its_named_wrapper(self):
        wrapper = self.child("import subprocess, sys; from pathlib import Path\n"
                             "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])\n"
                             "Path('tmp').write_text(str(child.pid)); Path('tmp').rename('child')\n"
                             "child.wait()")
        deadline = time.monotonic() + 8
        while not (self.root / "child").exists() and time.monotonic() < deadline:
            time.sleep(.02)
        inner = int((self.root / "child").read_text())
        birth = process.created(inner)
        outer_id = self.record(wrapper, "chair").stem
        inner_id = pids._record(self.folder, inner, birth, "codex", role="chair", member="codex",
                                workspace=str(self.root), run=str(self.run_dir), op=None, task_id=None).stem
        refused = self.cli("stop", outer_id, "--user-confirmed", expected=1)
        self.assertIn(inner_id, refused)  # says which chair is in the way
        self.assertIsNone(wrapper.poll())
        self.assertEqual(process.created(inner), birth)
        self.assertIn("refused", self.cli("stop", outer_id, inner_id, expected=1))
        self.cli("stop", outer_id, inner_id, "--user-confirmed")
        wrapper.wait(timeout=5)
        self.assertNotEqual(process.created(inner), birth)

    def test_unignored_or_missing_checkout_and_registry_failure(self):
        with tempfile.TemporaryDirectory() as outside, patch.dict(
                os.environ, GIT_CEILING_DIRECTORIES=str(Path(tempfile.gettempdir()).resolve())):
            with pids.provider(os.getpid(), sys.executable, Path(outside)):
                self.assertFalse((Path(outside) / ".council").exists())
        self.exclude.write_text("")
        with pids.provider(os.getpid(), sys.executable, self.root):
            self.assertFalse(self.folder.exists())
        with patch.object(pids, "_folder", side_effect=OSError), contextlib.redirect_stderr(io.StringIO()) as err:
            with pids.dispatch(self.root, self.run_dir, "consult", "codex"):
                result = council._run_plain([sys.executable, "-c", "pass"], None, self.root, 5)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(err.getvalue().count("warning"), 1)
