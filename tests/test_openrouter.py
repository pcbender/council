"""Metered worker tests with a fake upstream. No API credentials or paid calls."""
import http.client
import json
import os
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_task_mode as fixtures
from test_task_mode import council
import council_openrouter as router
import council_swarm as swarm


class IsolatedWorker(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name)
        self.result = council.RunResult("openrouter", False, model_used=router.DEFAULT_MODEL)
        self.launches = []
        self.key = "synthetic-provider-key"
        for name, value in (("executable", Path("codex.exe")), ("credential", self.key)):
            p = patch.object(router, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def execute(self, runner, budget=None):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "not-inherited", "CODEX_API_KEY": "not-inherited",
                                     "OPENROUTER_API_KEY": self.key, "CODEX_HOME": "normal-profile",
                                     "CODEX_THREAD_ID": "subscription-thread"}):
            router.execute(self.workspace, "fixture", {"max_requests": 1, "_budget": budget or unittest.mock.Mock()}, self.result,
                           90, runner, lambda: self.launches.append("launch"))

    def test_sandbox_refusal_never_launches_worker(self):
        def fail(argv, stdin, cwd, timeout, env):
            self.assertEqual(argv[1], "sandbox")
            return subprocess.CompletedProcess(argv, 1, "", "")
        self.execute(fail)
        self.assertFalse(self.result.ok)
        self.assertEqual(self.launches, [])
        self.assertIn("isolation", self.result.notes[0])

    def test_no_key_no_fallback(self):
        with patch.object(router, "credential", return_value=None):
            self.execute(lambda *a, **kw: self.fail("no CLI may run"))
        self.assertFalse(self.result.ok)

    def test_unverified_success_is_rejected(self):
        self.execute(lambda *a, **kw: subprocess.CompletedProcess([], 0, "ISOLATED", ""))
        self.assertFalse(self.result.ok)
        self.assertIn("No verified", self.result.notes[0])

    def test_balance_floor_stops_relay_before_inference(self):
        def run(argv, stdin, cwd, timeout, env):
            if argv[1] == "sandbox":
                return subprocess.CompletedProcess(argv, 0, "ISOLATED", "")
            config = (Path(env["CODEX_HOME"]) / "config.toml").read_text()
            port = int(config.split("127.0.0.1:")[1].split("/")[0])
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request("POST", "/api/v1/responses", json.dumps(
                    {"model": router.DEFAULT_MODEL, "stream": True}),
                    {"Authorization": "Bearer " + env["COUNCIL_ROUTER_NONCE"]})
                self.assertEqual(conn.getresponse().status, 403)
            finally:
                conn.close()
            return subprocess.CompletedProcess(argv, 1, "", "")
        with patch.object(council, "_state_file", return_value=self.workspace / "state.json"), \
                patch.object(council.council_budget, "balance", return_value=5_000_000), \
                patch.object(http.client, "HTTPSConnection") as upstream:
            bank = council.council_budget.Budget(council, self.workspace, "demo")
            self.execute(run, bank)
            upstream.assert_not_called()
            self.assertFalse(self.result.ok)
            self.assertIn("retain $5", self.result.notes[0])
            self.assertEqual(bank.report()["task"]["reserved"], 0)

    def test_relay_and_profile(self):
        https = http.client.HTTPSConnection
        def run(argv, stdin, cwd, timeout, env):
            self.assertFalse(set(env) & {"CODEX_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "CODEX_THREAD_ID"})
            home = Path(env["CODEX_HOME"])
            self.assertNotEqual(str(home), "normal-profile")
            self.assertFalse((home / "auth.json").exists())
            config = (home / "config.toml").read_text()
            self.assertIn('cli_auth_credentials_store = "ephemeral"', config)
            self.assertIn('requires_openai_auth = false', config)
            self.assertNotIn(self.key, str(env) + config + str(argv))
            if argv[1] == "sandbox":
                return subprocess.CompletedProcess(argv, 0, "ISOLATED", "")
            self.assertIn("--ephemeral", argv)
            port = int(config.split("127.0.0.1:")[1].split("/")[0])
            # Omit the body on the rejected probe: do_POST returns 403 before reading it,
            # and closing with unread bytes can RST on Windows (WinError 10053/10054).
            def post(nonce, body=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    conn.request("POST", "/api/v1/responses", body, {"Authorization": "Bearer " + nonce})
                    response = conn.getresponse()
                    response.read()
                    return response.status
                finally:
                    conn.close()
            self.assertEqual(post("wrong-nonce"), 403)
            self.assertEqual(
                post(env["COUNCIL_ROUTER_NONCE"], json.dumps({"model": router.DEFAULT_MODEL, "stream": True})),
                200,
            )
            Path(argv[argv.index("-o")+1]).write_text("finished")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with patch.object(http.client, "HTTPSConnection", spec=https) as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.__iter__.return_value = [b'data: {"type":"response.completed","response":'
                b'{"model":"deepseek/deepseek-v4-pro","usage":{"cost":0.02,"input_tokens":7,"output_tokens":2}}}\n']
            self.execute(run)
            self.assertTrue(self.result.ok, self.result.notes)
            connection.assert_called_once_with("openrouter.ai", timeout=60)
            self.assertEqual(connection.return_value.request.call_count, 1)
        self.assertEqual(self.result.billing["cost"], .02)
        self.assertEqual(self.result.billing["input_tokens"], 7)

    def relay(self, frames):
        https = http.client.HTTPSConnection

        def run(argv, stdin, cwd, timeout, env):
            if argv[1] == "sandbox":
                return subprocess.CompletedProcess(argv, 0, "ISOLATED", "")
            config = (Path(env["CODEX_HOME"]) / "config.toml").read_text()
            conn = http.client.HTTPConnection("127.0.0.1", int(config.split("127.0.0.1:")[1].split("/")[0]), timeout=10)
            try:
                conn.request("POST", "/api/v1/responses", json.dumps({"model": router.DEFAULT_MODEL, "stream": True}),
                             {"Authorization": "Bearer " + env["COUNCIL_ROUTER_NONCE"]})
                conn.getresponse().read()
            finally:
                conn.close()
            Path(argv[argv.index("-o") + 1]).write_text("half an answer")
            return subprocess.CompletedProcess(argv, 0, "", "")

        bank = unittest.mock.Mock()
        with patch.object(http.client, "HTTPSConnection", spec=https) as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.getheader.return_value = "gen-1-abc"
            response.__iter__.return_value = frames
            self.result.effort_used = "low"
            self.execute(run, bank)
            return bank, json.loads(connection.return_value.request.call_args.args[2])

    def test_cut_off_reply_fails_with_its_real_cost(self):
        bank, sent = self.relay([b'data: {"type":"response.incomplete","response":'
                b'{"model":"deepseek/deepseek-v4-pro","incomplete_details":{"reason":"max_output_tokens"},'
                b'"usage":{"cost":0.01,"input_tokens":7,"output_tokens":4096,'
                b'"output_tokens_details":{"reasoning_tokens":4000}}}}\n'])
        self.assertEqual(sent["max_output_tokens"], router.MAX_OUTPUT_TOKENS)
        self.assertEqual(sent["reasoning"], {"effort": "low"})
        self.assertFalse(self.result.ok)
        self.assertIn("cut off: output limit", self.result.notes[0])
        self.assertEqual(self.result.billing["cost"], .01)
        self.assertEqual(bank.settle.call_args.args[1], .01)
        self.assertEqual(self.result.billing["generations"], ["gen-1-abc"])
        self.assertEqual(self.result.billing["reasoning_tokens"], 4000)

    def test_one_request_has_one_price(self):
        def frame(cost, kind="completed", prefix="data:"):
            return (prefix + json.dumps({"type": "response." + kind, "response": {
                "model": "deepseek/deepseek-v4-pro", "usage": {"cost": cost, "input_tokens": 7, "output_tokens": 2}}})
                + "\n").encode()
        for frames, reported, settled, note in (
                ([frame(.08), frame(.08)], .08, .08, None),  # repeated, and without the optional space
                ([frame(.08, "incomplete"), frame(0)], .08, None, "conflicting")):
            with self.subTest(note=note):
                self.result = council.RunResult(member="openrouter", ok=False, model_used=router.DEFAULT_MODEL)
                bank, _ = self.relay(frames)
                self.assertEqual(self.result.billing["cost"], reported)
                self.assertEqual(bank.settle.call_args.args[1], settled)
                self.assertEqual(self.result.ok, note is None)
                self.assertIn(note or "", "".join(self.result.notes))


class HangUp(unittest.TestCase):
    """The worker CLI may close its connection as soon as it has the whole answer."""

    def ask(self, *after, answer=True):
        gone, bank = threading.Event(), unittest.mock.Mock()
        done = lambda cost: ("data: " + json.dumps({"type": "response.completed", "response": {  # noqa: E731
            "model": "m", "usage": {"cost": cost, "input_tokens": 7, "output_tokens": 2}}}) + "\n\n").encode()

        def frames():
            yield done(.08) if answer else b'data: {"type":"response.created"}\n\n'
            gone.wait(10)
            for cost in after:
                yield done(cost)
            for _ in range(20):  # the first write after a reset can still succeed
                yield b"data: [DONE]\n"
                time.sleep(.01)

        relay = router.Relay("m", "key", 5, bank)
        self.addCleanup(relay.server_close)
        with patch.object(http.client, "HTTPSConnection") as connection:
            response = connection.return_value.getresponse.return_value
            response.status, response.getheader.return_value = 200, "gen-1"
            response.__iter__ = lambda _: frames()
            served = threading.Thread(target=relay.handle_request)
            served.start()
            body = b'{"model":"m","stream":true}'
            with socket.create_connection(("127.0.0.1", relay.server_port), timeout=10) as client:
                client.sendall(b"POST /api/v1/responses HTTP/1.1\r\nAuthorization: Bearer " + relay.nonce.encode()
                               + b"\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
                got = b""
                while not (b"data: " in got and got.endswith(b"\n\n")):
                    got += client.recv(4096)
                client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                  struct.pack("hh" if os.name == "nt" else "ii", 1, 0))  # close with a reset
            gone.set()
            served.join(10)
        self.assertFalse(served.is_alive())
        return relay, bank.settle.call_args.args[1]

    def test_after_the_whole_answer_is_not_a_failure(self):
        relay, settled = self.ask()
        self.assertEqual((relay.error, len(relay.completed), settled), (None, 1, .08))

    def test_does_not_hide_a_second_price(self):
        relay, settled = self.ask(.5)
        self.assertEqual((relay.error, settled), ("OpenRouter sent conflicting results", None))

    def test_before_the_answer_fails_and_names_its_cause(self):
        relay, settled = self.ask(answer=False)
        self.assertRegex(relay.error, r"^OpenRouter stream failed \((Connection\w+|BrokenPipe)Error\)$")
        self.assertIsNone(settled)


class Credentials(unittest.TestCase):
    def test_shared_file_and_overrides_never_fall_back_to_pi(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)), \
                patch.dict(os.environ, {"OPENROUTER_KEY_PATH": "", "OPENROUTER_API_KEY": ""}):
            old = Path(folder) / ".pi/agent/auth.json"
            old.parent.mkdir(parents=True)
            old.write_text('{"openrouter":{"key":"retired"}}')
            self.assertIsNone(router.credential())
            current = Path(folder) / ".openrouter/auth.json"
            current.parent.mkdir()
            current.write_text('{"openrouter":{"key":"migrated"}}')
            self.assertEqual(router.credential(), "migrated")
            os.environ["OPENROUTER_KEY_PATH"] = str(Path(folder) / "missing")
            self.assertIsNone(router.credential())
            os.environ["OPENROUTER_API_KEY"] = "explicit"
            self.assertEqual(router.credential(), "explicit")


class WorkerFlow(unittest.TestCase):
    setUp = fixtures.TaskModeTest.setUp
    tearDown = fixtures.TaskModeTest.tearDown

    def test_separate_identity_no_subscription_probes(self):
        config = council.load_config()
        def complete(workspace, prompt, cfg, result, timeout, run_plain, before_spawn):
            before_spawn()
            (workspace / "x.txt").write_text("OK")
            result.ok = True
            result.billing = {"requests": 1, "cost": .017}
            result.text = "done"
            return result
        args = council.build_parser().parse_args(["swarm", "dispatch", "--chairman", "codex",
                "--dir", str(self.run_dir), "--task-id", "demo", "--member", "openrouter",
                "--brief", str(self.run_dir / "task.md")])
        with patch.object(router, "execute", side_effect=complete), patch.object(router, "readiness", return_value=None), \
                patch.object(swarm, "offer", return_value=dict(decision="ACCEPT", plan="edit")), \
                patch.object(council, "_quota_snapshot", side_effect=AssertionError("subscription probe")), \
                patch.object(council, "ADAPTERS", {}):
            self.assertEqual(council.dispatch(args, config), 0)
        task, = swarm.board(council, self.run_dir)
        self.assertEqual(task["worker"], "openrouter")
        self.assertEqual(task["billing"]["cost"], .017)
        self.assertEqual(council.usage_summary("codex")["runs_5h"], 0)
        self.assertEqual(council.usage_summary("openrouter")["runs_5h"], 1)
        self.assertNotIn("openrouter", council._enabled_reviewers(config, set()))

    def test_no_automatic_spend(self):
        config = {"members": {}, "delegates": {"openrouter": {"enabled": True}}}
        with patch.object(router, "readiness", return_value=None):
            workers = swarm.capacity(council, config, "codex", "standard")
            with self.assertRaises(ValueError):
                swarm.assign(council, workers, None, None)
