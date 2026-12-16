"""Offline discovery contracts. No real provider calls or production ledger writes."""
import copy
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council
import council_quota_probes as probes
import council_resources as resources


class ResourceDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.config = copy.deepcopy(council.DEFAULT_CONFIG)

    def discover(self, agent=None):
        return resources.inventory(council, self.config, agent, True)["discovery"]

    def test_static_never_probes_and_preserves_defaults(self):
        before = copy.deepcopy(self.config)
        with patch.object(resources, "_discover") as probe:
            inventory = resources.inventory(council, self.config)
        probe.assert_not_called()
        self.assertEqual(before, self.config)
        self.assertEqual(inventory["discovery"], {})
        for p in inventory["profiles"]:
            table = "members" if p["role"] == "member" else "delegates"
            self.assertEqual((p["model"], p["effort"]),
                             council.resolve_tier(before[table][p["agent"]], p["tier"]))

    def test_catalog_is_distinct_from_default_and_configured_models(self):
        models = ["gemini-neon-high", "claude-opus-low"]
        buckets = [{"id": name, "scope": "group", "models": [model],
                    "windows": [{"duration_minutes": 300, "used_percent": 10}]}
                   for name, model in zip(["gemini", "3p"], models)]
        snap = dict(source="agy /usage", status="live", observed_at=time.time(),
                    observed_model="gemini-default", observed_effort="medium",
                    available_models=models, buckets=buckets,
                    auth={"state": "unknown", "private": "NO_LEAK"})
        self.config["members"]["gemini"]["model"] = "unlisted"
        with patch.object(council.GeminiAgyAdapter, "executable", return_value="agy"), \
                patch.object(council, "probe_quota", return_value=snap) as probe, \
                patch.object(council, "note_auth") as write, \
                patch.object(council, "load_state") as read, \
                patch.object(council, "cmd_task") as dispatch, \
                patch.object(resources, "_public_models") as public:
            report = self.discover("gemini")
        for other in (write, read, dispatch, public):
            other.assert_not_called()
        self.assertEqual(list(report), ["gemini"])
        self.assertNotIn("NO_LEAK", json.dumps(report))
        self.assertTrue(probe.call_args.kwargs["catalog"])
        self.assertTrue(probe.call_args.kwargs["include_efforts"])
        self.assertEqual(report["gemini"]["observed_model"], "gemini-default")
        entries = report["gemini"]["models"]
        self.assertEqual([(m["model"], m["bucket_ids"], m["effort_variant"]) for m in entries],
                         [("claude-opus-low", ["3p"], "low"), ("gemini-neon-high", ["gemini"], "high")])

    def test_inventory_tags_are_descriptive_only(self):
        cfg = self.config["delegates"]["ollama"]
        cfg["inventory_tags"] = ["documentation"]
        cfg["tiers"]["deep"]["inventory_tags"] = ["review"]
        rows = resources.inventory(council, self.config, "ollama")["profiles"]
        self.assertEqual([p["inventory_tags"] for p in rows], [["documentation"], ["documentation"], ["review"]])
        self.assertTrue(all(p["capabilities"] == ["implement"] for p in rows))
        cfg["inventory_tags"] = "invalid"
        with self.assertRaises(ValueError):
            resources.inventory(council, self.config, "ollama")

    def test_partial_failure_and_disabled_agents(self):
        for member in self.config["members"].values():
            member["enabled"] = False
        with patch.object(council, "_quota_snapshot") as probe, \
                patch.object(council, "_ollama_http", side_effect=OSError("NO_LEAK")), \
                patch.object(resources, "_public_models", return_value=[{"model": "a/b"}]):
            result = self.discover()
        probe.assert_not_called()
        self.assertEqual(result["codex"]["status"], "disabled")
        self.assertEqual(result["ollama"]["status"], "unavailable")
        self.assertEqual(result["openrouter"]["status"], "live")
        self.assertNotIn("NO_LEAK", json.dumps(result))

    def test_missing_catalog_does_not_invent_models(self):
        with patch.object(council.ClaudeAdapter, "executable", return_value="claude"), \
                patch.object(council, "_quota_snapshot", return_value={"status": "auth", "buckets": []}):
            result = self.discover("claude")["claude"]
        self.assertFalse(result["catalog_reported"])
        self.assertEqual(result["models"], [])

    def test_local_tags_only(self):
        tags = {"models": [{"name": "m:1"}, {"name": "bad\nname"}, {}]}
        with patch.object(council, "_ollama_http", return_value=tags) as get:
            result = self.discover("ollama")["ollama"]
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.args[1], "/api/tags")
        self.assertEqual(result["models"], [{"model": "m:1"}])

    def test_public_catalog_no_key_or_redirects(self):
        with patch.object(resources.http.client, "HTTPSConnection") as connect:
            conn = connect.return_value
            response = conn.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps({"data": [
                {"id": "a/b", "pricing": {"prompt": "0.000001", "completion": "NaN"}},
                {"id": "invalid\nname"}, {"id": "c/d", "pricing": {"prompt": "-1"}}]})
            result = self.discover("openrouter")["openrouter"]
            conn.request.assert_called_once_with("GET", "/api/v1/models")
            self.assertEqual(result["models"], [{"model": "a/b", "usd_per_million": {"prompt": 1}},
                                                {"model": "c/d", "usd_per_million": {}}])
            response.status = 302
            self.assertEqual(self.discover("openrouter")["openrouter"]["status"], "unavailable")
            self.assertEqual(conn.close.call_count, 2)

    def test_native_efforts_only_from_provider_fields(self):
        self.assertEqual(probes._catalog_efforts([{"model": "gpt", "supportedReasoningEfforts": [
            {"reasoningEffort": "high"}, {"reasoningEffort": "bad\ninput"}, None]}], "model"),
            {"gpt": ["high"]})
        self.assertEqual(probes._catalog_efforts([{"value": "opus", "supportedEffortLevels": [
            "medium", "high", "high"]}, {"value": "default"}], "value"), {"opus": ["medium", "high"]})
