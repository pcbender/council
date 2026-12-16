"""Quota reporting, reviewer selection and preflight through the Council runner."""

import argparse
import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council


def snapshot(used, *, bucket="account"):
    now = time.time()
    return {
        "source": "fixture", "status": "live", "observed_at": now,
        "buckets": [{
            "id": bucket, "scope": "account", "label": bucket, "models": [],
            "windows": [
                {"duration_minutes": duration, "used_percent": percentage, "resets_at": now + 3600}
                for duration, percentage in [(300, 1), (10080, used)]
            ],
        }],
    }


class ReadyAdapter:
    def __init__(self, cfg):
        self.cfg = cfg

    def executable(self):
        return self.cfg["executable"]

    def check_auth(self):
        return "fixture subscription"


class QuotaRoutingTest(unittest.TestCase):
    def setUp(self):
        self.config = json.loads(json.dumps(council.DEFAULT_CONFIG))
        self.config["delegates"] = {}

    def check(self, query):
        args = argparse.Namespace(chairman="codex", json=True, quota=query)
        out = io.StringIO()
        readings = {"codex": snapshot(10), "claude": snapshot(15), "gemini": snapshot(100)}
        with contextlib.redirect_stdout(out), patch.object(council, "load_state", return_value={}), \
                patch.object(council, "ADAPTERS", dict.fromkeys(readings, ReadyAdapter)), \
                patch.object(council, "probe_quota", side_effect=lambda member, *a, **k: readings[member]) as probe:
            self.assertEqual(council.cmd_check(args, self.config), 0)
        return json.loads(out.getvalue()), probe.call_count

    def test_check_has_additive_quota_and_keeps_exhausted_member_in_voting_roster(self):
        report, calls = self.check(True)
        self.assertEqual(calls, 3)
        self.assertEqual(report["voting_members"], ["gemini", "claude"])
        claude = next(row for row in report["members"] if row["name"] == "claude")
        self.assertEqual(claude["profiles"]["standard"]["model"], "sonnet")
        self.assertIsNone(claude["profiles"]["standard"]["observed_model"])
        self.assertEqual(claude["usage"]["runs_24h"], 0)
        assignment = next(row for row in report["assignments"]
                          if (row["member"], row["tier"]) == ("claude", "standard"))
        self.assertEqual(assignment["required_reviewers"], {"gemini": "exhausted"})
        self.assertFalse(assignment["eligible"])

    def test_no_quota_does_not_start_probes(self):
        report, calls = self.check(False)
        self.assertEqual(calls, 0)
        self.assertTrue(all(row["quota"]["status"] == "skipped" for row in report["members"]))
        self.assertTrue(all(row["eligible"] for row in report["assignments"]))

    def test_check_does_not_block_an_unpinned_observed_model(self):
        reading = snapshot(100)
        reading["buckets"][0].update(scope="group", models=["gemini-current"])
        reading["observed_model"] = "gemini-current"
        self.config["members"]["gemini"]["tiers"]["standard"]["model"] = None  # the shipped tiers pin one
        profiles, _ = council._quota_profiles(self.config["members"]["gemini"], reading)
        self.assertEqual(profiles["standard"]["status"], "unknown")
        self.assertEqual(profiles["standard"]["observed_status"], "exhausted")
        rows = []
        for member, cfg in self.config["members"].items():
            member_profiles, _ = council._quota_profiles(cfg, reading if member == "gemini" else snapshot(0))
            rows.append({"name": member, "profiles": member_profiles, "dispatch_ready": True})
        self.assertTrue(all(row["eligible"] for row in council._quota_assignment_rows(rows, "codex", self.config)))

    def test_exhausted_worker_or_required_reviewer_refuses_before_task_writes(self):
        for exhausted_member in ("claude", "gemini"):
            with self.subTest(exhausted_member=exhausted_member), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                brief = root / "run" / "task.md"
                args = argparse.Namespace(member="claude", brief=str(brief), quota=True, chairman="codex")
                out = io.StringIO()
                with contextlib.redirect_stderr(out), patch.object(council, "repo_root", return_value=root), \
                        patch.object(council, "run_ledger", return_value=None), \
                        patch.object(council, "under", return_value=False), \
                        patch.object(council.subprocess, "run", return_value=argparse.Namespace(returncode=0)), \
                        patch.object(council, "_quota_snapshot",
                                     side_effect=lambda name, *a, **kw: snapshot(100 if name == exhausted_member else 10)), \
                        patch.object(council, "git", return_value="") as git, \
                        patch.object(council, "record_usage") as record:
                    self.assertEqual(council.cmd_task(args, self.config), 2)
                self.assertFalse(any(call.args[1:3] == ("worktree", "add") for call in git.call_args_list))
                record.assert_not_called()
                self.assertFalse((root / ".council").exists())
                self.assertIn(f"QUOTA: {exhausted_member} exhausted account weekly", out.getvalue())
                self.assertNotIn("five-hour", out.getvalue())

    def test_shared_critical_lease_and_independent_bucket(self):
        healthy = snapshot(10)
        critical = snapshot(98)
        independent = snapshot(98, bucket="other")
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(council, "_state_file", return_value=Path(tmp) / "state.json"):
            with contextlib.ExitStack() as first, contextlib.ExitStack() as other:
                council._admit_quota(first, "claude", None, healthy, council.assess_quota(healthy, None))
                with self.assertRaisesRegex(council.ChairError, "already using bucket"):
                    council._admit_quota(other, "claude", None, critical, council.assess_quota(critical, None))
                council._admit_quota(other, "claude", None, independent, council.assess_quota(independent, None))
            with contextlib.ExitStack() as after:
                council._admit_quota(after, "claude", None, critical, council.assess_quota(critical, None))

    def test_headless_dispatch_enforces_only_a_pinned_model_scope(self):
        group = snapshot(100)
        group["buckets"][0].update(scope="group", models=["gemini-current"])
        group["observed_model"] = "gemini-current"
        with contextlib.ExitStack() as scope, patch.object(council, "_quota_snapshot", return_value=group):
            council._quota_preflight(scope, self.config, "gemini", None)
            with self.assertRaisesRegex(council.ChairError, "QUOTA: gemini exhausted"):
                council._quota_preflight(scope, self.config, "gemini", "gemini-current")


if __name__ == "__main__":
    unittest.main()
