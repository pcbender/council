import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

COUNCIL_PY = Path(__file__).resolve().parents[1] / "scripts" / "council.py"
EXPECTED_KEYS = {"agent", "role", "tier", "model", "effort", "enabled", "capabilities", "runtime", "funding"}
BUILTIN_AGENTS = {"claude", "codex", "gemini", "ollama", "openrouter"}
TIERS = {"fast", "standard", "deep"}


class TestResourcesCli(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.home, self.cwd, self.state_path = root / "home", root / "cwd", root / "state.json"
        self.home.mkdir()
        self.cwd.mkdir()

    def _run(self, *args):
        env = os.environ.copy()
        env["HOME"] = str(self.home)
        env["USERPROFILE"] = str(self.home)
        env["COUNCIL_STATE_PATH"] = str(self.state_path)
        return subprocess.run(
            [sys.executable, str(COUNCIL_PY), *args],
            cwd=str(self.cwd), env=env, capture_output=True, text=True, timeout=30,
        )

    def test_resources_json_defaults_and_no_side_effects(self):
        res = self._run("resources", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["schema"], "council-resources/1")
        self.assertEqual(data["mode"], "static")
        profiles = data["profiles"]
        self.assertIsInstance(profiles, list)
        pairs = []
        for p in profiles:
            self.assertTrue(EXPECTED_KEYS.issubset(p.keys()))
            self.assertIsInstance(p["capabilities"], list)
            pairs.append((p["agent"], p["tier"]))

        expected_pairs = {(a, t) for a in BUILTIN_AGENTS for t in TIERS}
        self.assertEqual(len(pairs), len(set(pairs)))
        self.assertEqual(set(pairs), expected_pairs)
        by_key = {(p["agent"], p["tier"]): p for p in profiles}
        self.assertEqual(by_key[("gemini", "standard")]["model"], "gemini-4-hydrogen-medium")
        self.assertEqual(by_key[("gemini", "standard")]["effort"], "medium")
        self.assertEqual(by_key[("openrouter", "standard")]["role"], "delegate")

        for agent, models in {
            "codex": ("gpt-6-luna", "gpt-6.2-astra", "gpt-6.3-astra"),
            "gemini": ("gemini-4-hydrogen-low", "gemini-4-hydrogen-medium", "gemini-4-neon-high"),
            "openrouter": ("deepseek/deepseek-v4-flash", "qwen/qwen3-coder-next", "deepseek/deepseek-v4-pro"),
        }.items():
            efforts = (None,) * 3 if agent == "openrouter" else ("low", "medium", "high")
            for tier, model, effort in zip(("fast", "standard", "deep"), models, efforts):
                profile = by_key[agent, tier]
                self.assertEqual((profile["model"], profile["effort"]), (model, effort))

        self.assertFalse((self.cwd / ".council").exists())
        self.assertFalse(self.state_path.exists())

    def test_resources_partial_user_override_and_secret_redaction(self):
        (self.home / ".council").mkdir(parents=True)
        secret = "SECRET_TOKEN_DO_NOT_LEAK"
        cfg = {
            "members": {
                "claude": {"enabled": False},
                "gemini": {
                    "extra_args": ["--api-key", secret],
                    "tiers": {"deep": {"model": "gemini-custom-deep"}},
                },
            }
        }
        (self.home / ".council" / "council.config.json").write_text(json.dumps(cfg), encoding="utf-8")

        res = self._run("resources", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn(secret, res.stdout)
        self.assertNotIn(secret, res.stderr)

        by_key = {(p["agent"], p["tier"]): p for p in json.loads(res.stdout)["profiles"]}
        self.assertEqual(by_key[("gemini", "deep")]["model"], "gemini-custom-deep")
        self.assertEqual(by_key[("gemini", "deep")]["effort"], "high")
        self.assertEqual(by_key[("gemini", "standard")]["model"], "gemini-4-hydrogen-medium")
        self.assertFalse(by_key[("claude", "standard")]["enabled"])

    def test_resources_plain_text(self):
        res = self._run("resources")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("gemini", res.stdout.lower())
        self.assertIn("openrouter", res.stdout.lower())


if __name__ == "__main__":
    unittest.main()
