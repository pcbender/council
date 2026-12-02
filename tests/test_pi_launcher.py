"""Launcher and extension contract tests for the restricted pi chair."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import council
from pi_chair_assets import EXTENSION_SOURCE


class PiLauncherTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="Council Pi Launcher ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.policy = self.root / ".council" / "pi-policy"
        for name, value in (("pi_policy_root", self.policy), ("host_executable", sys.executable)):
            stub = patch.object(council, name, return_value=value)
            stub.start()
            self.addCleanup(stub.stop)
        self.cfg = {"chair_hosts": {"pi": {"enabled": True, "model": "openrouter/vendor/model",
                                         "thinking": "high", "extra_args": ["--name=Council"]}}}

    def test_launch_flags_and_normalized_values(self):
        argv, env = council.pi_launch_plan(
            self.cfg, "pi", ["--thinking=low", "--tui-mode=regular", "--no-session", "review the changes"])
        copied = Path(env["COUNCIL_PI_TOOLS"])
        self.assertEqual(argv, [sys.executable, "--no-builtin-tools", "--no-extensions", "-e",
                                str(copied.with_name("pi_chair.js")), "--no-mcp", "--no-skills",
                                "--skill", str(council.SKILL_ROOT), "--no-approve", "--model",
                                "openrouter/vendor/model", "--thinking", "high", "--name", "Council",
                                "--thinking", "low", "--tui-mode", "regular", "--no-session", "review the changes"])
        self.assertEqual(env, {"COUNCIL_CHAIRMAN": "pi", "COUNCIL_PYTHON": sys.executable,
                               "COUNCIL_SCRIPT": str(SCRIPTS / "council.py"), "COUNCIL_PI_TOOLS": str(copied)})
        self.assertEqual(copied.parent.parent, self.policy)

    def test_trusted_copy_integrity_and_concurrent_creation(self):
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: council.trusted_pi_policy(), range(4)))
        helper, extension = results[0]
        self.assertEqual(results, [(helper, extension)] * 4)
        self.assertEqual(len(helper.parent.name), 64)
        self.assertEqual(list(self.policy.iterdir()), [helper.parent])
        self.assertEqual({p.name for p in helper.parent.iterdir()},
                         {"pi_chair.js", "policy_gate.py", "pi_chair_tools.py"})
        self.assertEqual(extension.read_bytes(), EXTENSION_SOURCE.encode("utf-8"))
        for name in ("pi_chair_tools.py", "policy_gate.py"):
            self.assertEqual(helper.with_name(name).read_bytes(), (SCRIPTS / name).read_bytes())
        extra = helper.parent / "extra"
        extra.touch()
        with self.assertRaisesRegex(council.ChairError, "does not hold exactly"):
            council.trusted_pi_policy()
        extra.unlink()
        extension.write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(council.ChairError, "does not hold exactly"):
            council.trusted_pi_policy()
        self.assertEqual(extension.read_text(encoding="utf-8"), "changed")

    def test_launcher_refusals(self):
        denied = (["--approve"], ["--approve=true"], ["-e", "extra.js"], ["--tools", "bash"],
                  ["--mcp"], ["--skill", "."], ["--agent-dir", "."], ["--no-extensions"],
                  ["--dangerously-skip-permissions"], ["--name", "--approve"], ["--name"],
                  ["-n=title"], ["--session=@file"], ["@file"], ["install"], ["auth"], ["--"],
                  ["word\0break"], ["--name=with\0NUL"])
        for args in denied:
            with self.subTest(args=args), self.assertRaises(council.ChairError):
                council.pi_launch_plan(self.cfg, "pi", args)
        self.assertIsNone(council.pi_args_refusal(["--name", "install"]))
        for cfg in ({}, {"chair_hosts": {"pi": {"enabled": False}}}, {"chair_hosts": {"pi": {"enabled": True,
                     "thinking": "--extension"}}}, {"chair_hosts": {"pi": {"enabled": True, "extra_args": "text"}}},
                    {"chair_hosts": {"pi": {"enabled": True, "extra_args": ["--approve"]}}}):
            with self.subTest(cfg=cfg), self.assertRaises(council.ChairError):
                council.pi_launch_plan(cfg, "pi", [])

    @unittest.skipUnless(os.name == "nt", "batch quoting is Windows-specific")
    def test_windows_batch_shim_rejects_metacharacters(self):
        with patch.object(council, "host_executable", return_value=r"C:\bin\pi.cmd"):
            for prompt in ("go & exit", "hi %TMP%", "(one)", "a\nb"):
                with self.subTest(prompt=prompt), self.assertRaisesRegex(council.ChairError, "batch shim"):
                    council.pi_launch_plan(self.cfg, "pi", [prompt])

    def test_dry_run_and_running_inside_pi(self):
        args = council.build_parser().parse_args(
            ["chair", "launch", "pi", "--dry-run", "--", "--name=Run", "what changed?"])
        checkout = self.root / "project"
        checkout.mkdir()
        with patch.object(council, "repo_root", return_value=checkout), \
             patch.object(council, "main_checkout", return_value=None), \
             patch.object(council.subprocess, "call") as call, contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(council.cmd_chair(args, self.cfg), 0)
            self.assertEqual(json.loads(stdout.getvalue())["argv"][-3:], ["--name", "Run", "what changed?"])
            call.assert_not_called()
        with patch.dict(os.environ, {"PI_CODING_AGENT": ""}), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertNotEqual(council.cmd_chair(args, self.cfg), 0)
            self.assertIn("own terminal", err.getvalue())

    @unittest.skipUnless(shutil.which("node"), "Node.js is required to exercise the extension")
    def test_trusted_extension_registry_and_fail_closed_protocol(self):
        _helper, extension = council.trusted_pi_policy()
        fake = self.root / "fake_helper.py"
        trace = self.root / "calls.jsonl"
        fake.write_text(
            "import json, os, sys\n"
            "mode, tool = sys.argv[1:]\n"
            "assert os.environ['COUNCIL_PI_CANCEL_PIPE'] == '1'\n"
            "request = json.loads(sys.stdin.buffer.readline().decode('utf-8'))\n"
            "scenario = request['params']['args'][0]\n"
            "with open(os.environ['PI_TEST_TRACE'], 'a', encoding='utf-8') as stream:\n"
            "    stream.write(json.dumps([mode, tool, request]) + '\\n')\n"
            "if mode == 'run':\n"
            "    print(json.dumps({'ok': scenario != 'failed-run', 'text': 'ran café'})); sys.exit()\n"
            "if scenario in ('timeout', 'cancel'):\n"
            "    import time; time.sleep(60)\n"
            "if scenario == 'nonzero':\n"
            "    print(json.dumps({'decision': 'allow', 'reason': 'test'})); sys.exit(2)\n"
            "if scenario == 'bad-json':\n"
            "    print('this is not JSON'); sys.exit()\n"
            "if scenario == 'no-reason':\n"
            "    print(json.dumps({'decision': 'allow'})); sys.exit()\n"
            "decision = 'ask' if scenario.startswith('ask') else scenario\n"
            "if scenario == 'failed-run': decision = 'allow'\n"
            "print(json.dumps({'decision': decision, 'reason': 'test reason'}))\n",
            encoding="utf-8",
        )
        source = r"""
const fs = require("node:fs");
const assert = require("node:assert/strict");
(async () => {
    const bytes = fs.readFileSync(process.env.PI_TEST_EXTENSION);
    const { default: extension } = await import("data:text/javascript;base64," + bytes.toString("base64"));
    const registry = new Map(), handlers = new Map();
    extension({
        registerTool: tool => { assert(!registry.has(tool.name)); registry.set(tool.name, tool); },
        on: (name, handler) => handlers.set(name, handler),
    });
    assert.deepEqual([...registry.keys()].sort(),
        ["council", "git", "git_commit", "git_merge", "list_files", "read_file", "run_tests", "write_file"]);
    const hook = handlers.get("tool_call");
    assert.equal(hook({ toolName: "bash" }).block, true);
    assert.equal(hook({ toolName: "toString" }).block, true);
    assert.equal(hook({ toolName: "write_file" }), undefined);
    const { execute } = registry.get("git");
    const call = (kind, ctx = { hasUI: false }) => execute("one", { args: [kind] }, undefined, undefined, ctx);
    assert.equal((await call("allow")).content[0].text, "ran café");
    assert.equal((await call("ask-yes", { hasUI: true, ui: {
        confirm: async (title, reason) => { assert.equal(reason, "test reason"); return true; },
    } })).isError, false);
    assert.equal((await call("ask-no", { hasUI: true, ui: { confirm: async () => 1 } })).isError, true);
    for (const kind of ["ask-no-ui", "deny", "unknown", "bad-json", "no-reason", "nonzero", "failed-run"]) {
        assert.equal((await call(kind)).isError, true, kind);
    }
    const realTimeout = global.setTimeout;
    global.setTimeout = (fn, ms) => realTimeout(fn, ms === 120000 ? 30 : ms);
    assert.equal((await call("timeout")).isError, true);
    global.setTimeout = realTimeout;
    const controller = new AbortController();
    const cancelling = execute("two", { args: ["cancel"] }, controller.signal, undefined, { hasUI: false });
    const abortDeadline = Date.now() + 5000;
    while (!fs.readFileSync(process.env.PI_TEST_TRACE, "utf-8").includes('"cancel"')) {
        assert(Date.now() < abortDeadline, "Cancellation helper did not start");
        await new Promise(resolve => realTimeout(resolve, 25));
    }
    controller.abort();
    assert.match((await cancelling).content[0].text, /cancelled/);
    process.env.COUNCIL_PYTHON = process.env.COUNCIL_PYTHON + ".missing";
    assert.equal((await call("allow")).isError, true);
    delete process.env.COUNCIL_PYTHON;
    assert.equal((await call("allow")).isError, true);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        env = dict(os.environ, PI_TEST_EXTENSION=str(extension), PI_TEST_TRACE=str(trace),
                   COUNCIL_PYTHON=sys.executable, COUNCIL_PI_TOOLS=str(fake),
                   COUNCIL_SCRIPT=str(SCRIPTS / "council.py"))
        run = subprocess.run(["node", "-"], input=source.encode("utf-8"), capture_output=True, env=env,
                             cwd=self.root, timeout=40)
        self.assertEqual(run.returncode, 0, run.stderr.decode("utf-8", errors="replace"))
        calls = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
        executed = [payload for mode, tool, payload in calls if (mode, tool) == ("run", "git")]
        self.assertEqual([p["params"]["args"][0] for p in executed], ["allow", "ask-yes", "failed-run"])
        self.assertEqual([p.get("confirmed") for p in executed], [None, "test reason", None])
        self.assertTrue(all(Path(payload["cwd"]).resolve() == self.root for _, _, payload in calls))


if __name__ == "__main__":
    unittest.main()
