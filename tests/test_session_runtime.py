"""End-to-end runtime tests for wired Council sessions using small Python stand-in chairs."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
COUNCIL_PY = SCRIPTS / "council.py"
sys.path.insert(0, str(SCRIPTS))
import council  # noqa: E402
import council_agents  # noqa: E402
import council_process  # noqa: E402
import council_session_cli  # noqa: E402
import council_supervisor  # noqa: E402
from council_session import Session, SessionError, _reading  # noqa: E402


STANDIN_CHAIR = """
import json, os, signal, subprocess, sys, time
from pathlib import Path

stop = False

def on_stop(*_args):
    global stop
    stop = True

for sig_name in ("SIGTERM", "SIGINT", "SIGBREAK"):
    sig = getattr(signal, sig_name, None)
    if sig is not None:
        signal.signal(sig, on_stop)

brief = json.loads(sys.stdin.read())
mode = sys.argv[1]
council_py = sys.argv[2]
record_path = Path(sys.argv[3])
session_dir = os.environ["COUNCIL_SESSION_DIR"]
chair = brief["chair"]
epoch = str(brief["epoch"])

record_path.parent.mkdir(parents=True, exist_ok=True)
tmp = record_path.with_name(f"{record_path.name}.{os.getpid()}.tmp")
tmp.write_text(json.dumps({
    "pid": os.getpid(),
    "cwd": str(Path.cwd().resolve()),
    "chair": chair,
    "epoch": brief["epoch"],
    "session_dir": session_dir,
    "session_key": os.environ["COUNCIL_SESSION_KEY"],
    "checkpoint_file": os.environ["COUNCIL_CHECKPOINT_FILE"],
    "brief": brief,
}), encoding="utf-8")
os.replace(tmp, record_path)

def run_cli(*extra):
    return subprocess.run(
        [sys.executable, "-B", council_py, "session", *extra],
        capture_output=True, text=True, check=False, timeout=20.0,
    )

res = run_cli("ack", "--dir", session_dir, "--chairman", chair, "--epoch", epoch)
if res.returncode != 0:
    print(res.stderr, file=sys.stderr, flush=True)
    sys.exit(res.returncode)

deadline = time.monotonic() + 60.0
while not stop and time.monotonic() < deadline:
    if mode == "complete":
        st = run_cli("status", "--dir", session_dir, "--json")
        if st.returncode == 0:
            data = json.loads(st.stdout)
            if data["state"] == "RUNNING" and not data.get("transition"):
                for cmd in (
                    ("add-task", "--dir", session_dir, "--chairman", chair, "--epoch", epoch, "t1", "demo task"),
                    ("finish-task", "--dir", session_dir, "--chairman", chair, "--epoch", epoch, "t1", "done"),
                    ("complete", "--dir", session_dir, "--chairman", chair, "--epoch", epoch),
                ):
                    r = run_cli(*cmd)
                    if r.returncode != 0:
                        print(r.stderr, file=sys.stderr, flush=True)
                        sys.exit(r.returncode)
                sys.exit(0)
            if data["state"] in ("COMPLETED", "CANCELLED"):
                sys.exit(0)
    time.sleep(0.1)
"""


PROBE_AGENT = """
import json, os, signal, sys, time
from pathlib import Path

stop = False

def on_stop(*_args):
    global stop
    stop = True

for sig_name in ("SIGTERM", "SIGINT", "SIGBREAK"):
    sig = getattr(signal, sig_name, None)
    if sig is not None:
        signal.signal(sig, on_stop)

record_path = Path(sys.argv[1])
starts_path = Path(sys.argv[2])
brief_text = sys.stdin.read()

starts_path.parent.mkdir(parents=True, exist_ok=True)
with starts_path.open("a", encoding="utf-8") as fh:
    fh.write(f"{os.getpid()}\\n")

record_path.parent.mkdir(parents=True, exist_ok=True)
tmp = record_path.with_name(f"{record_path.name}.{os.getpid()}.tmp")
tmp.write_text(json.dumps({
    "pid": os.getpid(),
    "cwd": str(Path.cwd().resolve()),
    "brief": brief_text,
    "session_dir": os.environ.get("COUNCIL_SESSION_DIR"),
    "session_key": os.environ.get("COUNCIL_SESSION_KEY"),
    "checkpoint_file": os.environ.get("COUNCIL_CHECKPOINT_FILE"),
    "extra_env": os.environ.get("COUNCIL_TEST_MARKER"),
}), encoding="utf-8")
os.replace(tmp, record_path)
print("probe started", flush=True)

deadline = time.monotonic() + 30.0
while not stop and time.monotonic() < deadline:
    time.sleep(0.05)
"""


ALL_SESSION_ACTIONS = (
    "start", "status", "supervise", "pause", "unpause", "cancel", "prefer", "retry", "grant", "revoke",
    "answer", "ack", "renew", "checkpoint", "record", "add-task", "finish-task", "reconcile", "request",
    "use-action", "withdraw-action", "complete",
)


def wait_for(predicate, timeout=30.0, message="condition not met"):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"{message} within {timeout}s")
        time.sleep(0.05)


def process_alive(pid: int, created) -> bool:
    return bool(pid) and created is not None and council_process._created(pid) == created


def hard_kill(pid: int, created) -> None:
    if not pid or pid == os.getpid() or created is None:
        return
    if os.name == "nt":
        import ctypes as ct
        from ctypes.wintypes import BOOL, DWORD, HANDLE, LPVOID

        kernel = ct.WinDLL("kernel32", use_last_error=True)
        open_proc = kernel.OpenProcess
        open_proc.restype = HANDLE
        open_proc.argtypes = (DWORD, BOOL, DWORD)
        get_times = kernel.GetProcessTimes
        get_times.restype = BOOL
        get_times.argtypes = (HANDLE, LPVOID, LPVOID, LPVOID, LPVOID)
        terminate = kernel.TerminateProcess
        terminate.restype = BOOL
        terminate.argtypes = (HANDLE, DWORD)
        close_handle = kernel.CloseHandle
        close_handle.restype = BOOL
        close_handle.argtypes = (HANDLE,)
        handle = open_proc(0x101001, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE
        if not handle:
            return
        try:
            times = [ct.c_ulonglong() for _ in range(4)]
            if get_times(handle, *(ct.byref(t) for t in times)) and times[0].value == created:
                terminate(handle, 1)
        finally:
            close_handle(handle)
        return
    if council_process._created(pid) != created:
        return
    sig = getattr(signal, "SIGKILL", signal.SIGTERM)
    with contextlib.suppress(OSError, ProcessLookupError):
        os.kill(pid, sig)


class SessionRuntimeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="council session test ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "isolated home"
        self.home.mkdir()
        self.repo = self.root / "checkout with spaces"
        self.repo.mkdir()
        self.other_cwd = self.root / "other working dir"
        self.other_cwd.mkdir()
        git = ["git", "-C", str(self.repo), "-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run([*git, "init", "-q"], check=True, capture_output=True, timeout=20.0)
        (self.repo / "README.txt").write_text("initial\n", encoding="utf-8")
        subprocess.run([*git, "add", "README.txt"], check=True, capture_output=True, timeout=20.0)
        subprocess.run([*git, "commit", "-qm", "initial"], check=True, capture_output=True, timeout=20.0)

        self.standin_script = self.root / "standin chair.py"
        self.standin_script.write_text(STANDIN_CHAIR, encoding="utf-8")
        self.probe_script = self.root / "probe agent.py"
        self.probe_script.write_text(PROBE_AGENT, encoding="utf-8")

        self.sessions: list[Path] = []
        self.procs: list[subprocess.Popen] = []
        self.addCleanup(self.cleanup_processes)

    def env(self, **extra) -> dict[str, str]:
        base = dict(os.environ)
        base["HOME"] = str(self.home)
        base["USERPROFILE"] = str(self.home)
        base.update(extra)
        return base

    def cleanup_processes(self):
        failures: list[str] = []
        for proc in self.procs:
            try:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)
            except Exception as exc:
                failures.append(f"subprocess {proc.pid}: {exc}")
        for folder in self.sessions:
            proc_dir = folder / "processes"
            if not proc_dir.is_dir():
                continue
            chair_tokens: set[str] = set()
            try:
                state = Session(council, folder).read()
                chair_tokens = {
                    council_process.token(p["key"])
                    for p in state.get("processes", [])
                    if isinstance(p, dict) and isinstance(p.get("key"), str)
                }
            except Exception:
                pass

            stopped_supervisors: set[str] = set()
            for entry in sorted(proc_dir.iterdir()):
                if not entry.is_dir() or entry.name in chair_tokens:
                    continue
                stopped_supervisors.add(entry.name)
                try:
                    ok = council_process.stop(proc_dir, entry.name, grace=0.5)
                    still_alive = council_process.alive(proc_dir, entry.name)
                    linux_subreaper_escape = (
                        sys.platform.startswith("linux")
                        and (entry / "escaped").exists()
                        and not still_alive
                    )
                    if (not ok and not linux_subreaper_escape) or still_alive:
                        failures.append(f"supervisor {folder.name}/{entry.name}: stop={ok} alive={still_alive}")
                except Exception as exc:
                    failures.append(f"supervisor {folder.name}/{entry.name}: {exc}")

            if council_supervisor.lock_held(council, folder):
                failures.append(f"supervisor lock still held for {folder}")

            for entry in sorted(proc_dir.iterdir()):
                if not entry.is_dir() or entry.name in stopped_supervisors:
                    continue
                try:
                    ok = council_process.stop(proc_dir, entry.name, grace=0.5)
                    still_alive = council_process.alive(proc_dir, entry.name)
                    if not ok or still_alive:
                        failures.append(f"process {folder.name}/{entry.name}: stop={ok} alive={still_alive}")
                except Exception as exc:
                    failures.append(f"process {folder.name}/{entry.name}: {exc}")

        if failures:
            self.fail("Failed to stop test processes:\n" + "\n".join(failures))

    def run_council(self, *args, cwd=None, timeout=45.0):
        return subprocess.run(
            [sys.executable, "-B", str(COUNCIL_PY), *map(str, args)],
            cwd=str(cwd or self.other_cwd),
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def launch_log(self, stdout: str) -> Path:
        return Path(next(line for line in stdout.splitlines() if line.startswith("log: "))[5:])

    def start_session(self, objective="runtime demo", chairs="codex,claude") -> Path:
        res = self.run_council(
            "session", "start", "--objective", objective, "--chairs", chairs, "--user-confirmed",
            cwd=self.repo,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        folder = Path(res.stdout.strip())
        self.sessions.append(folder)
        return folder

    def write_agents(self, folder_name: str, mode: str, record_path: Path, *, chairs=("codex", "claude")) -> Path:
        cfg_dir = self.root / folder_name
        status_dir = cfg_dir / "status files"
        status_dir.mkdir(parents=True, exist_ok=True)
        agents = {}
        for chair in chairs:
            rel = f"status files/{chair}.json"
            (status_dir / f"{chair}.json").write_text(json.dumps({
                "auth": "ok",
                "pools": [{"id": f"{chair}-pool", "used": 10, "resets_at": time.time() + 3600,
                           "confidence": "measured"}],
            }), encoding="utf-8")
            agents[chair] = {
                "argv": [sys.executable, "-B", str(self.standin_script), mode, str(COUNCIL_PY), str(record_path)],
                "status_file": rel,
            }
        agents_file = cfg_dir / "agents config.json"
        agents_file.write_text(json.dumps({"agents": agents}), encoding="utf-8")
        return agents_file

    def test_session_help_and_every_action_help(self):
        res = self.run_council("session", "--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        for action in ALL_SESSION_ACTIONS:
            self.assertIn(action, res.stdout)

        res_sup = self.run_council("session", "supervise", "--help")
        self.assertEqual(res_sup.returncode, 0, res_sup.stderr)
        self.assertIn("--agents", res_sup.stdout)
        self.assertIn("--detach", res_sup.stdout)
        self.assertIn("--user-confirmed", res_sup.stdout)

        parser = council.build_parser()
        for action in ALL_SESSION_ACTIONS:
            with self.subTest(action=action):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as cm:
                    parser.parse_args(["session", action, "--help"])
                self.assertEqual(cm.exception.code, 0)
                self.assertIn("usage:", buf.getvalue())

    def test_council_main_routes_session_and_returns_int_exit_code(self):
        out = io.StringIO()
        err = io.StringIO()
        old_cwd = Path.cwd()
        self.addCleanup(os.chdir, old_cwd)
        os.chdir(self.repo)
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)}), \
                mock.patch.object(sys, "argv", [str(COUNCIL_PY), "session", "start",
                                                "--objective", "main routing", "--chairs", "codex,claude",
                                                "--user-confirmed"]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = council.main()
        self.assertIs(type(code), int)
        self.assertEqual(code, 0, err.getvalue())
        folder = Path(out.getvalue().strip())
        self.sessions.append(folder)

        out2 = io.StringIO()
        err2 = io.StringIO()
        os.chdir(self.other_cwd)
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)}), \
                mock.patch.object(sys, "argv", [str(COUNCIL_PY), "session", "status", "--dir", str(folder)]), \
                contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
            code2 = council.main()
        self.assertIs(type(code2), int)
        self.assertEqual(code2, 0, err2.getvalue())
        self.assertIn("supervisor: not started", out2.getvalue())

    def test_process_agent_contract_env_checkpoint_and_status_errors(self):
        folder = self.start_session("agent contract")
        session = Session(council, folder)
        cfg_dir = self.root / "agents folder with spaces"
        cfg_dir.mkdir()
        status_path = cfg_dir / "nested" / "codex status.json"
        status_path.parent.mkdir(parents=True)
        status_path.write_text(json.dumps({
            "auth": "ok",
            "pools": [{"id": "p1", "used": 25, "resets_at": time.time() + 3600, "confidence": "measured"}],
        }), encoding="utf-8")
        claude_status = cfg_dir / "claude.json"
        claude_status.write_text(json.dumps({"auth": "ok", "pools": []}), encoding="utf-8")

        record_path = self.root / "probe record.json"
        starts_path = self.root / "probe starts.txt"
        agents_file = cfg_dir / "agents.json"
        agents_file.write_text(json.dumps({"agents": {
            "codex": {
                "argv": [sys.executable, "-B", str(self.probe_script), str(record_path), str(starts_path)],
                "status_file": "nested/codex status.json",
            },
            "claude": {
                "argv": [sys.executable, "-B", str(self.probe_script), str(record_path), str(starts_path)],
                "status_file": str(claude_status),
            },
        }}), encoding="utf-8")

        old_cwd = Path.cwd()
        self.addCleanup(os.chdir, old_cwd)
        os.chdir(self.other_cwd)
        agents = council_agents.load_agents(agents_file, session)
        agent = agents["codex"]
        self.assertEqual(agent.status_file, status_path.resolve())
        self.assertEqual(agent.status()["auth"], "ok")

        key = f"{session.read()['id']}:1"
        tok = council_process.token(key)
        with mock.patch.dict(os.environ, {"COUNCIL_TEST_MARKER": "inherited-value"}):
            started_tok = agent.start('{"hello": "world"}', key)
            started_tok2 = agent.start('{"hello": "world"}', key)
        self.assertEqual(started_tok, tok)
        self.assertEqual(started_tok2, tok)
        wait_for(lambda: record_path.is_file(), timeout=15.0, message="probe did not write record")

        info = json.loads(record_path.read_text(encoding="utf-8"))
        self.assertEqual(Path(info["cwd"]), self.repo.resolve())
        self.assertEqual(info["brief"], '{"hello": "world"}')
        self.assertEqual(Path(info["session_dir"]), folder.resolve())
        self.assertEqual(info["session_key"], key)
        self.assertEqual(info["extra_env"], "inherited-value")
        expected_marker = folder.resolve() / "checkpoints" / tok
        self.assertEqual(Path(info["checkpoint_file"]), expected_marker)
        self.assertTrue(agent.log_path(key).is_file())
        self.assertEqual(len(starts_path.read_text(encoding="utf-8").splitlines()), 1)
        self.assertTrue(agent.alive(key))

        # request_checkpoint creates a token-named marker and is idempotent
        self.assertFalse(expected_marker.exists())
        agent.request_checkpoint(key)
        self.assertTrue(expected_marker.is_file())
        agent.request_checkpoint(key)
        self.assertTrue(expected_marker.is_file())

        # Unconfirmed stop never returns True, and errors propagate
        with mock.patch.object(council_process, "stop", return_value=False):
            self.assertFalse(agent.stop(key))
        with mock.patch.object(council_process, "stop", return_value=None):
            self.assertFalse(agent.stop(key))
        with mock.patch.object(council_process, "alive", side_effect=OSError("cannot tell")):
            with self.assertRaises(OSError):
                agent.alive(key)
        with mock.patch.object(council_process, "stop", side_effect=OSError("stop fault")):
            with self.assertRaises(OSError):
                agent.stop(key)

        self.assertTrue(agent.stop(key))
        self.assertFalse(agent.alive(key))

        # Missing or malformed status file raises and engine records unreadable status
        status_path.write_text("{bad json", encoding="utf-8")
        with self.assertRaises(ValueError):
            agent.status()
        rows = session._observe(agents, only="codex")
        self.assertFalse(rows["codex"]["eligible"])
        self.assertEqual(rows["codex"]["kind"], "config")

        status_path.write_text("[1, 2, 3]", encoding="utf-8")
        with self.assertRaises(ValueError):
            agent.status()

        status_path.unlink()
        with self.assertRaises(FileNotFoundError):
            agent.status()
        rows = session._observe(agents, only="codex")
        self.assertFalse(rows["codex"]["eligible"])
        self.assertEqual(rows["codex"]["kind"], "config")

    def test_load_agents_rejects_every_invalid_shape(self):
        folder = self.start_session("rejections")
        session = Session(council, folder)

        with self.assertRaises(SessionError):
            council_agents.load_agents(self.root / "missing-agents.json", session)

        bad_json = self.root / "malformed.json"
        bad_json.write_text("{not valid", encoding="utf-8")
        with self.assertRaises(SessionError):
            council_agents.load_agents(bad_json, session)

        cases = [
            ("non-object root", []),
            ("missing agents key", {}),
            ("non-dict agents", {"agents": []}),
            ("non-dict agent entry", {"agents": {"codex": "bad", "claude": {"argv": ["py"], "status_file": "c.json"}}}),
            ("missing argv", {"agents": {"codex": {"status_file": "a.json"}, "claude": {"argv": ["py"], "status_file": "c.json"}}}),
            ("empty argv", {"agents": {"codex": {"argv": [], "status_file": "a.json"}, "claude": {"argv": ["py"], "status_file": "c.json"}}}),
            ("string argv", {"agents": {"codex": {"argv": "python", "status_file": "a.json"}, "claude": {"argv": ["py"], "status_file": "c.json"}}}),
            ("non-string argv item", {"agents": {"codex": {"argv": ["py", 42], "status_file": "a.json"}, "claude": {"argv": ["py"], "status_file": "c.json"}}}),
            ("blank argv[0]", {"agents": {"codex": {"argv": ["   "], "status_file": "a.json"}, "claude": {"argv": ["py"], "status_file": "c.json"}}}),
            ("missing status_file", {"agents": {"codex": {"argv": ["py"]}, "claude": {"argv": ["py"], "status_file": "c.json"}}}),
            ("empty status_file", {"agents": {"codex": {"argv": ["py"], "status_file": "  "}, "claude": {"argv": ["py"], "status_file": "c.json"}}}),
            ("non-string status_file", {"agents": {"codex": {"argv": ["py"], "status_file": 123}, "claude": {"argv": ["py"], "status_file": "c.json"}}}),
            ("missing mandated chair", {"agents": {"codex": {"argv": ["py"], "status_file": "a.json"}}}),
        ]
        for label, payload in cases:
            with self.subTest(case=label):
                path = self.root / f"bad-{label.replace(' ', '_')}.json"
                path.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(SessionError):
                    council_agents.load_agents(path, session)

    def chair_session(self, chairs=("codex", "claude"), probe=None, **members):
        """A session whose configuration, quota probe and login state are stand-ins."""
        config = {"members": {name: {"enabled": True, "tiers": {"deep": {"model": f"{name}-deep"}}}
                              for name in ("codex", "claude")}}
        config["members"].update(members)
        for name, stand_in in (("load_config", mock.Mock(return_value=config)),
                               ("_quota_snapshot", mock.Mock(side_effect=probe or OSError("no quota"))),
                               ("auth_block", mock.Mock(return_value=None))):
            patcher = mock.patch.object(council, name, stand_in)
            patcher.start()
            self.addCleanup(patcher.stop)
        folder = self.repo / ".council" / "sessions" / "chairs"
        Session.create(council, folder, self.repo, "real chairs", list(chairs))
        return Session(council, folder)

    def chairs_of(self, session, tier="deep"):
        monitor = council_agents.chair_monitor(session, tier)
        self.addCleanup(monitor.close)
        return monitor, council_agents.chair_agents(session, tier, monitor)

    def test_chair_agent_reports_the_monitor_reading_and_a_login_block(self):
        def probe(name, cfg, model):
            return {"status": "live", "observed_at": time.time(), "buckets": [
                {"id": "weekly", "scope": "model", "models": [f"{name}-deep"],
                 "windows": [{"duration_minutes": 10080, "used_percent": 42, "resets_at": time.time() + 3600}]}]}

        session = self.chair_session(probe=probe)
        monitor, agents = self.chairs_of(session)
        self.assertEqual(monitor.soft_percent, session.read()["mandate"]["soft_percent"])
        self.assertTrue(monitor.refresh("codex", 15))
        name, cfg, model = council._quota_snapshot.call_args.args
        self.assertEqual((name, model), ("codex", "codex-deep"))
        self.assertTrue(cfg["enabled"])

        status = agents["codex"].status()
        self.assertEqual(status["auth"], "ok")
        self.assertEqual([(p["used"], p["confidence"]) for p in status["pools"]], [(42, "measured")])

        council.auth_block.return_value = {"state": "expired"}
        blocked = agents["codex"].status()
        council.auth_block.assert_called_with("codex")
        self.assertEqual(blocked["auth"], "expired")
        self.assertEqual(blocked["pools"], status["pools"])
        self.assertEqual(_reading(blocked)["auth"], "expired")

    def test_chair_agent_quota_stays_unknown_when_the_probe_fails(self):
        session = self.chair_session()
        monitor, agents = self.chairs_of(session)
        self.assertFalse(monitor.refresh("codex", 15))
        self.assertEqual(_reading(agents["codex"].status()), {"auth": None, "pools": [], "error": None})
        row = session._observe(agents, only="codex")["codex"]
        self.assertEqual((row["used"], row["confidence"]), (None, "unknown"))

        pool = {"id": "p1", "used": None, "resets_at": None, "confidence": "unknown"}
        with mock.patch.object(monitor, "reading", return_value={"auth": "ok", "pools": [pool]}):
            seen = _reading(agents["codex"].status())["pools"][0]
        self.assertEqual((seen["used"], seen["confidence"]), (None, "unknown"))

    def test_chair_agent_start_refreshes_first_and_launches_whatever_the_result(self):
        session = self.chair_session()
        monitor, agents = self.chairs_of(session)
        key = f"{session.read()['id']}:1"
        for fresh in (True, False):
            with self.subTest(fresh=fresh), \
                    mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "secret", "OPENAI_API_KEY": "secret"}):
                calls = mock.Mock()
                calls.refresh.return_value, calls.start.return_value = fresh, "token"
                with mock.patch.object(monitor, "refresh", calls.refresh), \
                        mock.patch.object(council_process, "start", calls.start):
                    self.assertEqual(agents["claude"].start("the brief", key), "token")
                self.assertEqual([call[0] for call in calls.mock_calls], ["refresh", "start"])
                calls.refresh.assert_called_once_with("claude", 20)
                _, started_key, argv, cwd, env = calls.start.call_args.args
                self.assertEqual((started_key, cwd), (key, self.repo))
                self.assertEqual(argv, [sys.executable, str(COUNCIL_PY.with_name("council_chair.py")),
                                        "--tier", "deep"])
                self.assertEqual(env["COUNCIL_SESSION_KEY"], key)
                self.assertFalse({"ANTHROPIC_API_KEY", "OPENAI_API_KEY"} & set(env))
                self.assertEqual(calls.start.call_args.kwargs["stdin_text"], "the brief")

    def live_chairs(self, **used):
        """Real chair agents on a fake clock. `used` is the quota each reads, None for unknown; tests change it.

        Returns the session, the quota, the calls that reached the monitor or a process, the briefs by chair, and a
        function that takes one runtime step and then does what a working chair would."""
        session = self.chair_session(tuple(used), gemini={"enabled": True})
        now, calls, live, briefs = [1_000_000.0], [], {}, {}
        session.clock = lambda: now[0]

        class Monitor:
            def reading(self, name):
                return {"auth": None, "pools": [] if used[name] is None else [
                    {"id": f"{name}-pool", "used": used[name], "resets_at": now[0] + 9000, "confidence": "measured"}]}

            def refresh(self, name, timeout):
                calls.append(("refresh", name))
                return used[name] is not None

        def start(folder, key, argv, cwd, env, *, stdin_text="", log):
            name = session.read()["lease"]["chair"]
            calls.append(("start", name))
            briefs[name] = json.loads(stdin_text)
            live[council_process.token(key)] = name
            return council_process.token(key)

        def stop(folder, token, grace=5.0):
            calls.append(("stop", live.pop(token, None)))
            return True

        patcher = mock.patch.multiple(council_process, start=start, stop=stop,
                                      running=lambda folder, token: token in live)
        patcher.start()
        self.addCleanup(patcher.stop)
        agents = council_agents.chair_agents(session, "deep", Monitor())

        def step():
            now[0] += 1
            session.tick(agents)
            s = session.read()
            lease = s["lease"]
            if lease and council_process.token(lease["key"]) in live:
                if not lease["acknowledged"]:
                    session.acknowledge(lease["chair"], s["epoch"])
                elif (s["transition"] or {}).get("stage") == "CHECKPOINT" \
                        and agents[lease["chair"]].checkpoint_path(lease["key"]).exists():
                    session.checkpoint(lease["chair"], s["epoch"], f"notes from {lease['chair']}")
            return s

        return session, used, calls, briefs, step

    def until_chair(self, step, name):
        for _ in range(40):
            s = step()
            if s["state"] == "RUNNING" and not s["transition"] and s["lease"]["chair"] == name:
                return s
        self.fail(f"{name} never took the chair: {json.dumps(s['journal'][-6:], indent=1)}")

    def test_a_live_reading_at_the_soft_limit_hands_over_to_a_freshly_read_chair(self):
        session, used, calls, briefs, step = self.live_chairs(claude=10, gemini=20)
        soft = session.read()["mandate"]["soft_percent"]
        self.until_chair(step, "claude")
        self.assertEqual(calls, [("refresh", "claude"), ("start", "claude")])

        used["claude"] = soft - 1
        for _ in range(3):
            s = step()
            self.assertEqual((s["state"], s["transition"], s["epoch"]), ("RUNNING", None, 1))

        calls.clear()
        used["claude"] = soft
        s = self.until_chair(step, "gemini")
        self.assertEqual(s["epoch"], 2)
        self.assertEqual(calls, [("stop", "claude"), ("refresh", "gemini"), ("start", "gemini")])
        self.assertEqual(briefs["gemini"]["last_checkpoint"]["notes"], "notes from claude")
        self.assertEqual(s["failures"], {})

    def test_the_only_other_chair_is_selected_though_its_quota_is_unknown(self):
        session, used, calls, _, step = self.live_chairs(claude=10, gemini=None)
        self.until_chair(step, "claude")
        calls.clear()
        used["claude"] = session.read()["mandate"]["soft_percent"] + 5
        s = self.until_chair(step, "gemini")
        self.assertEqual(calls, [("stop", "claude"), ("refresh", "gemini"), ("start", "gemini")])
        row = s["resources"]["gemini"]
        self.assertEqual((row["eligible"], row["used"], row["confidence"]), (True, None, "unknown"))

    def test_a_chair_with_unknown_quota_comes_after_every_measured_one(self):
        # gemini is ahead in the mandate, and codex has used much of its quota: only the confidence decides
        session, used, calls, _, step = self.live_chairs(claude=10, gemini=None, codex=80)
        soft = session.read()["mandate"]["soft_percent"]
        for chair, after in (("claude", "codex"), ("codex", "gemini")):
            self.until_chair(step, chair)
            used[chair] = soft
            self.until_chair(step, after)
        self.assertEqual([name for call, name in calls if call == "start"], ["claude", "codex", "gemini"])

    def test_chairs_must_be_enabled_members(self):
        for label, chairs, members in (
            ("not a member", ("codex", "gemini"), {}),
            ("cannot chair", ("codex", "other"), {"other": {"enabled": True}}),
            ("disabled", ("codex", "claude"), {"claude": {"enabled": False}}),
        ):
            with self.subTest(case=label):
                config = {"members": {"codex": {"enabled": True}, **members}}
                folder = self.repo / ".council" / "sessions" / label.replace(" ", "-")
                Session.create(council, folder, self.repo, label, list(chairs))
                session = Session(council, folder)
                with mock.patch.object(council, "load_config", return_value=config):
                    with self.assertRaisesRegex(SessionError, chairs[1]):
                        council_agents.chair_agents(session, "standard", mock.Mock())
                    with self.assertRaisesRegex(SessionError, chairs[1]):
                        council_agents.chair_monitor(session, "standard")

    def test_chair_monitor_without_a_pinned_model_and_with_a_bad_configuration(self):
        session = self.chair_session(codex={"enabled": True, "model": "named", "extra_args": ["--model", "x"]})
        monitor, _ = self.chairs_of(session)
        self.assertEqual(monitor.members["codex"].model, council_agents.UNPINNED_MODEL)
        self.assertFalse(monitor.refresh("codex", 15))
        self.assertIsNone(council._quota_snapshot.call_args.args[2])

        for broken in (mock.Mock(side_effect=ValueError("bad file")),
                       mock.Mock(return_value={"members": {name: {"enabled": True, "model": 5}
                                                           for name in ("codex", "claude")}})):
            with mock.patch.object(council, "load_config", broken), self.assertRaises(SessionError):
                council_agents.chair_monitor(session, "deep")

    def test_session_started_supervised_and_completed_end_to_end(self):
        folder = self.start_session("complete lifecycle")
        record_path = self.root / "complete record.json"
        agents_file = self.write_agents("complete cfg", "complete", record_path)

        res = self.run_council(
            "session", "supervise", "--dir", folder, "--agents", agents_file, "--user-confirmed",
            cwd=self.other_cwd, timeout=45.0,
        )
        self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
        state = Session(council, folder).read()
        self.assertEqual(state["state"], "COMPLETED")
        self.assertEqual(state["tasks"]["t1"]["status"], "done")
        self.assertTrue(record_path.is_file())
        info = json.loads(record_path.read_text(encoding="utf-8"))
        self.assertEqual(Path(info["cwd"]), self.repo.resolve())

        st = self.run_council("session", "status", "--dir", folder, cwd=self.other_cwd)
        self.assertEqual(st.returncode, 0, st.stderr)
        self.assertIn("state: COMPLETED", st.stdout)
        self.assertIn("supervisor: not running", st.stdout)

        st_json = self.run_council("session", "status", "--dir", folder, "--json", cwd=self.other_cwd)
        self.assertEqual(st_json.returncode, 0, st_json.stderr)
        self.assertEqual(json.loads(st_json.stdout), state)

    def test_detach_keeps_running_and_cancel_ends_it(self):
        folder = self.start_session("detach cancel")
        record_path = self.root / "detach record.json"
        agents_file = self.write_agents("detach cfg", "hold", record_path)

        res = self.run_council(
            "session", "supervise", "--dir", folder, "--agents", agents_file, "--detach", "--user-confirmed",
            cwd=self.other_cwd, timeout=30.0,
        )
        self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
        self.assertIn("log:", res.stdout)
        self.assertIn("launched", res.stdout)
        self.assertIn("session status --dir", res.stdout)

        wait_for(
            lambda: Session(council, folder).read()["state"] == "RUNNING" and record_path.is_file(),
            timeout=30.0,
            message="detached supervisor did not bring chair to RUNNING",
        )
        self.assertTrue(council_supervisor.lock_held(council, folder))
        chair_info = json.loads(record_path.read_text(encoding="utf-8"))
        chair_token = council_process.token(chair_info["session_key"])
        sup_status = council_supervisor.read_status(folder)
        self.assertIsNotNone(sup_status)
        sup_pid = sup_status["pid"]
        sup_created = council_process._created(sup_pid)
        self.assertIsNotNone(sup_created)

        st = self.run_council("session", "status", "--dir", folder)
        self.assertEqual(st.returncode, 0, st.stderr)
        sup_line = next(line for line in st.stdout.splitlines() if line.startswith("supervisor:"))
        self.assertNotIn("not started", sup_line)
        self.assertNotIn("not running", sup_line)
        self.assertIn("errors in a row: 0", sup_line)

        cancel = self.run_council("session", "cancel", "--dir", folder, "--user-confirmed")
        self.assertEqual(cancel.returncode, 0, cancel.stderr)

        wait_for(
            lambda: not council_supervisor.lock_held(council, folder)
            and not process_alive(sup_pid, sup_created)
            and not council_process.alive(folder / "processes", chair_token),
            timeout=40.0,
            message="detached supervisor or chair did not exit after cancel",
        )
        final_status = self.run_council("session", "status", "--dir", folder)
        self.assertEqual(final_status.returncode, 0, final_status.stderr)
        self.assertIn("state: CANCELLED", final_status.stdout)
        self.assertIn("supervisor: not running", final_status.stdout)

    def test_second_supervisor_refused_and_replacement_starts_after_kill(self):
        folder = self.start_session("kill replace")
        record_path = self.root / "replace record.json"
        agents_file = self.write_agents("replace cfg", "hold", record_path)

        res1 = self.run_council(
            "session", "supervise", "--dir", folder, "--agents", agents_file, "--detach", "--user-confirmed",
            cwd=self.other_cwd, timeout=30.0,
        )
        self.assertEqual(res1.returncode, 0, (res1.stdout, res1.stderr))

        wait_for(
            lambda: Session(council, folder).read()["state"] == "RUNNING"
            and council_supervisor.read_status(folder) is not None
            and record_path.is_file(),
            timeout=30.0,
            message="initial supervisor did not reach RUNNING",
        )
        sup1_pid = council_supervisor.read_status(folder)["pid"]
        sup1_created = council_process._created(sup1_pid)
        self.assertIsNotNone(sup1_created)
        self.assertTrue(council_supervisor.lock_held(council, folder))
        chair_info = json.loads(record_path.read_text(encoding="utf-8"))
        chair_token = council_process.token(chair_info["session_key"])
        chair_created = council_process._created(chair_info["pid"])

        # A second supervisor is refused: in the foreground at once, detached in its own log
        dup_fg = self.run_council(
            "session", "supervise", "--dir", folder, "--agents", agents_file, "--user-confirmed",
            cwd=self.other_cwd, timeout=15.0,
        )
        self.assertEqual(dup_fg.returncode, 3, (dup_fg.stdout, dup_fg.stderr))
        self.assertIn("already running", dup_fg.stderr)

        dup_bg = self.run_council(
            "session", "supervise", "--dir", folder, "--agents", agents_file, "--detach", "--user-confirmed",
            cwd=self.other_cwd, timeout=15.0,
        )
        self.assertEqual(dup_bg.returncode, 0, (dup_bg.stdout, dup_bg.stderr))
        dup_log = self.launch_log(dup_bg.stdout)
        wait_for(lambda: "already running" in dup_log.read_text(encoding="utf-8", errors="replace"),
                 timeout=20.0, message="second detached supervisor was not refused")
        self.assertEqual(council_supervisor.read_status(folder)["pid"], sup1_pid)
        self.assertTrue(council_supervisor.lock_held(council, folder))

        # Hard-kill supervisor 1: OS releases lock immediately, no stale lock, chair survives
        hard_kill(sup1_pid, sup1_created)
        wait_for(lambda: not process_alive(sup1_pid, sup1_created), timeout=10.0, message="sup1 did not exit")
        self.assertFalse(council_supervisor.lock_held(council, folder))

        dead_status = self.run_council("session", "status", "--dir", folder)
        self.assertEqual(dead_status.returncode, 0, dead_status.stderr)
        self.assertIn("supervisor: not running", dead_status.stdout)

        if os.name == "nt":
            self.assertTrue(council_process.alive(folder / "processes", chair_token))
            self.assertTrue(process_alive(chair_info["pid"], chair_created))

        # Replacement supervisor starts immediately
        res2 = self.run_council(
            "session", "supervise", "--dir", folder, "--agents", agents_file, "--detach", "--user-confirmed",
            cwd=self.other_cwd, timeout=30.0,
        )
        self.assertEqual(res2.returncode, 0, (res2.stdout, res2.stderr))
        wait_for(
            lambda: (council_supervisor.read_status(folder) or {}).get("pid") not in (None, sup1_pid),
            timeout=15.0,
            message="replacement supervisor did not publish new pid",
        )
        sup2_pid = council_supervisor.read_status(folder)["pid"]
        sup2_created = council_process._created(sup2_pid)
        self.assertIsNotNone(sup2_created)
        self.assertNotEqual(sup2_pid, sup1_pid)
        self.assertTrue(council_supervisor.lock_held(council, folder))

        cancel = self.run_council("session", "cancel", "--dir", folder, "--user-confirmed")
        self.assertEqual(cancel.returncode, 0, cancel.stderr)
        wait_for(
            lambda: not council_supervisor.lock_held(council, folder)
            and not process_alive(sup2_pid, sup2_created)
            and not council_process.alive(folder / "processes", chair_token),
            timeout=40.0,
            message="replacement supervisor or chair did not exit after cancel",
        )

    def test_supervise_rejects_bad_agents_and_skips_ended_session(self):
        folder = self.start_session("bad and ended")
        bad_agents = self.root / "bad.json"
        bad_agents.write_text(json.dumps({"agents": {"codex": {"argv": [], "status_file": "a.json"}}}),
                              encoding="utf-8")

        for extra in ((), ("--detach",)):
            with self.subTest(extra=extra):
                res = self.run_council(
                    "session", "supervise", "--dir", folder, "--agents", bad_agents, *extra, "--user-confirmed",
                    timeout=15.0,
                )
                self.assertEqual(res.returncode, 2, (res.stdout, res.stderr))
                self.assertFalse(council_supervisor.status_path(folder).exists())
                self.assertFalse(council_supervisor.lock_held(council, folder))

        agents_file = self.write_agents("ended cfg", "hold", self.root / "unused.json")
        cancel = self.run_council("session", "cancel", "--dir", folder, "--user-confirmed")
        self.assertEqual(cancel.returncode, 0, cancel.stderr)

        for extra in ((), ("--detach",)):
            with self.subTest(ended_extra=extra):
                res = self.run_council(
                    "session", "supervise", "--dir", folder, "--agents", agents_file, *extra, "--user-confirmed",
                    timeout=15.0,
                )
                self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))
                self.assertIn("already ended", res.stdout)
                self.assertFalse(council_supervisor.status_path(folder).exists())
                self.assertFalse(council_supervisor.lock_held(council, folder))

    def test_detach_reports_only_the_launch(self):
        folder = self.start_session("detach reporting")
        agents_file = self.write_agents("report cfg", "hold", self.root / "report.json")
        args = council.build_parser().parse_args([
            "session", "supervise", "--dir", str(folder), "--agents", str(agents_file),
            "--detach", "--user-confirmed",
        ])

        def detach(start, stop):
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(council_process, "start", **start) as started, \
                    mock.patch.object(council_process, "stop", **stop) as stopped, \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = council_session_cli.run(args, {}, council)
            return code, out.getvalue(), err.getvalue(), started, stopped

        code, out, err, started, stopped = detach({"return_value": "token"}, {"return_value": True})
        self.assertEqual((code, err), (0, ""))
        self.assertIn("does not confirm that it is running", out)
        self.assertIn("log:", out)
        self.assertIn("session status --dir", out)
        stopped.assert_not_called()

        # A failed start is fenced by its key, so that it cannot launch after the failure was reported.
        failure = {"side_effect": TimeoutError("process host did not report launch")}
        code, out, err, started, stopped = detach(failure, {"return_value": True})
        self.assertEqual((code, out), (1, ""))
        self.assertIn("Could not launch", err)
        self.assertIn("See log:", err)
        self.assertEqual(stopped.call_args.args, started.call_args.args[:2])

        code, out, err, started, stopped = detach(failure, {"return_value": False})
        self.assertEqual((code, out), (1, ""))
        self.assertIn("may still be running", err)
        self.assertIn("session status --dir", err)

    def test_non_finite_json_rejected_in_status_and_agents_while_unknown_quota_allowed(self):
        folder = self.start_session("non finite json")
        session = Session(council, folder)
        cfg_dir = self.root / "non-finite cfg"
        cfg_dir.mkdir()
        codex_status = cfg_dir / "codex.json"
        claude_status = cfg_dir / "claude.json"
        claude_status.write_text(json.dumps({"auth": "ok", "pools": []}), encoding="utf-8")
        agents_file = cfg_dir / "agents.json"
        agents_file.write_text(json.dumps({"agents": {
            "codex": {"argv": [sys.executable, "-c", "pass"], "status_file": "codex.json"},
            "claude": {"argv": [sys.executable, "-c", "pass"], "status_file": "claude.json"},
        }}), encoding="utf-8")
        agents = council_agents.load_agents(agents_file, session)

        for const in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(status_constant=const):
                codex_status.write_text(
                    '{"auth": "ok", "pools": [{"id": "p1", "used": ' + const
                    + ', "resets_at": null, "confidence": "measured"}]}',
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError):
                    agents["codex"].status()
                rows = session._observe(agents, only="codex")
                self.assertFalse(rows["codex"]["eligible"])
                self.assertEqual(rows["codex"]["kind"], "config")

        # A valid report with unknown quota stays eligible as before
        codex_status.write_text(json.dumps({
            "auth": "ok",
            "pools": [{"id": "p1", "used": None, "resets_at": None, "confidence": "unknown"}],
        }), encoding="utf-8")
        self.assertEqual(agents["codex"].status()["auth"], "ok")
        rows = session._observe(agents, only="codex")
        self.assertTrue(rows["codex"]["eligible"])
        self.assertIsNone(rows["codex"]["used"])
        self.assertEqual(rows["codex"]["confidence"], "unknown")

        for const in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(agents_constant=const):
                bad_agents = cfg_dir / f"agents-{const}.json"
                bad_agents.write_text(
                    '{"agents": {"codex": {"argv": ["py"], "status_file": "codex.json"},'
                    ' "claude": {"argv": ["py"], "status_file": "claude.json"}}, "extra": ' + const + '}',
                    encoding="utf-8",
                )
                with self.assertRaises(SessionError):
                    council_agents.load_agents(bad_agents, session)

    def test_two_concurrent_detached_launches_leave_one_supervisor(self):
        folder = self.start_session("concurrent detach")
        record_path = self.root / "concurrent record.json"
        agents_file = self.write_agents("concurrent cfg", "hold", record_path)
        cmd = [
            sys.executable, "-B", str(COUNCIL_PY), "session", "supervise",
            "--dir", str(folder), "--agents", str(agents_file), "--detach", "--user-confirmed",
        ]
        launches = []
        for _ in range(2):
            proc = subprocess.Popen(cmd, cwd=str(self.other_cwd), env=self.env(),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.procs.append(proc)
            launches.append(proc)
        logs = []
        for proc in launches:
            out, err = proc.communicate(timeout=45.0)
            self.assertEqual(proc.returncode, 0, (out, err))
            logs.append(self.launch_log(out))

        def refused():
            return ["already running" in log.read_text(encoding="utf-8", errors="replace") for log in logs]

        wait_for(lambda: any(refused()), timeout=20.0, message="neither detached launch was refused")
        self.assertEqual(sorted(refused()), [False, True])

        wait_for(
            lambda: Session(council, folder).read()["state"] == "RUNNING"
            and council_supervisor.read_status(folder) is not None
            and record_path.is_file(),
            timeout=30.0,
            message="winning detached supervisor did not reach RUNNING",
        )
        sup_pid = council_supervisor.read_status(folder)["pid"]
        sup_created = council_process._created(sup_pid)
        self.assertIsNotNone(sup_created)
        chair_info = json.loads(record_path.read_text(encoding="utf-8"))
        chair_token = council_process.token(chair_info["session_key"])

        cancel = self.run_council("session", "cancel", "--dir", folder, "--user-confirmed")
        self.assertEqual(cancel.returncode, 0, cancel.stderr)
        wait_for(
            lambda: not council_supervisor.lock_held(council, folder)
            and not process_alive(sup_pid, sup_created)
            and not council_process.alive(folder / "processes", chair_token),
            timeout=40.0,
            message="winning supervisor or chair did not exit after cancel",
        )

    def test_supervise_drains_retiring_chair_after_supervisor_killed_and_reports_unconfirmed(self):
        folder = self.start_session("cancel after kill")
        record_path = self.root / "cancel kill record.json"
        agents_file = self.write_agents("cancel kill cfg", "hold", record_path)

        res1 = self.run_council(
            "session", "supervise", "--dir", folder, "--agents", agents_file, "--detach", "--user-confirmed",
            cwd=self.other_cwd, timeout=30.0,
        )
        self.assertEqual(res1.returncode, 0, (res1.stdout, res1.stderr))
        wait_for(
            lambda: Session(council, folder).read()["state"] == "RUNNING"
            and council_supervisor.read_status(folder) is not None
            and record_path.is_file(),
            timeout=30.0,
            message="supervisor did not reach RUNNING",
        )
        sup_pid = council_supervisor.read_status(folder)["pid"]
        sup_created = council_process._created(sup_pid)
        self.assertIsNotNone(sup_created)
        self.assertTrue(council_supervisor.lock_held(council, folder))
        chair_info = json.loads(record_path.read_text(encoding="utf-8"))
        chair_token = council_process.token(chair_info["session_key"])

        hard_kill(sup_pid, sup_created)
        wait_for(lambda: not process_alive(sup_pid, sup_created), timeout=10.0, message="sup did not exit")
        self.assertFalse(council_supervisor.lock_held(council, folder))
        self.assertTrue(council_process.alive(folder / "processes", chair_token))

        cancel = self.run_council("session", "cancel", "--dir", folder, "--user-confirmed")
        self.assertEqual(cancel.returncode, 0, cancel.stderr)
        cancelled_state = Session(council, folder).read()
        self.assertEqual(cancelled_state["state"], "CANCELLED")
        self.assertTrue(any(p["status"] == "retiring" for p in cancelled_state["processes"]))
        self.assertTrue(council_process.alive(folder / "processes", chair_token))

        # Running supervise on the ended session finishes stop-and-verify on the real chair
        drain = self.run_council(
            "session", "supervise", "--dir", folder, "--agents", agents_file, "--user-confirmed",
            timeout=30.0,
        )
        self.assertEqual(drain.returncode, 0, (drain.stdout, drain.stderr))
        self.assertFalse(council_process.alive(folder / "processes", chair_token))
        drained_state = Session(council, folder).read()
        self.assertTrue(all(p["status"] == "stopped" for p in drained_state["processes"]))
        self.assertFalse(council_supervisor.lock_held(council, folder))

        # Once nothing is left to stop, supervise returns 0 before validating --agents
        missing_agents = self.root / "missing-agents.json"
        for extra in ((), ("--detach",)):
            with self.subTest(extra=extra):
                done = self.run_council(
                    "session", "supervise", "--dir", folder, "--agents", missing_agents, *extra, "--user-confirmed",
                    timeout=15.0,
                )
                self.assertEqual(done.returncode, 0, (done.stdout, done.stderr))
                self.assertIn("already ended", done.stdout)

        # Unconfirmed retiring process on an ended session reports it and exits nonzero
        folder2 = self.start_session("unconfirmed stop")
        session2 = Session(council, folder2)
        key2 = f"{session2.read()['id']}:1"
        tok2 = council_process.token(key2)
        entry2 = folder2 / "processes" / tok2
        entry2.mkdir(parents=True)
        (entry2 / "host.json").write_text(json.dumps({"pid": 1, "created": 0}), encoding="utf-8")
        (entry2 / "done").touch()
        escaped2 = entry2 / "escaped"
        escaped2.touch()
        self.addCleanup(escaped2.unlink, missing_ok=True)
        with session2._txn() as st2:
            st2["processes"].append({"agent": "codex", "key": key2, "epoch": 1, "status": "open"})
        session2.cancel()

        unconfirmed = self.run_council(
            "session", "supervise", "--dir", folder2, "--agents", agents_file, "--user-confirmed",
            timeout=20.0,
        )
        self.assertEqual(unconfirmed.returncode, 1, (unconfirmed.stdout, unconfirmed.stderr))
        self.assertIn("Could not confirm stopped", unconfirmed.stderr)
        self.assertIn(key2, unconfirmed.stderr)
        self.assertEqual(session2.read()["processes"][0]["status"], "retiring")


if __name__ == "__main__":
    unittest.main()
