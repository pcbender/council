"""Unit tests for scripts/council_quota.py. Run: python -m unittest discover -s tests -p test_quota_evaluation.py"""
from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council_quota  # noqa: E402

NOW = 1_764_432_000  # 2025-11-29 16:00 UTC


def _win(duration: int, used: float | None, resets_at: float | None = NOW + 3600,
         exhausted: bool | None = None) -> dict:
    item = {"duration_minutes": duration, "used_percent": used, "resets_at": resets_at}
    if exhausted is not None:
        item["exhausted"] = exhausted
    return item


def _bucket(bid: str, scope: str, windows: list[dict], *, label: str = "", models: list[str] | None = None) -> dict:
    return {"id": bid, "scope": scope, "label": label or bid, "models": list(models or []), "windows": windows}


def _snap(buckets: list[dict], *, status: str = "live", observed_at: float | None = NOW - 10,
          source: str = "codex", reason: str | None = None) -> dict:
    snap = {"status": status, "observed_at": observed_at, "source": source, "buckets": buckets}
    if reason is not None:
        snap["reason"] = reason
    return snap


class QuotaEvaluationTest(unittest.TestCase):
    def test_stale_non_live_and_reset_windows(self):
        healthy_bucket = _bucket("acct", "account", [_win(300, 10), _win(10080, 20)])
        self.assertEqual(council_quota.assess_quota(_snap([healthy_bucket], observed_at=NOW - 61), "m", now=NOW)["status"], "unknown")
        self.assertEqual(council_quota.assess_quota(_snap([healthy_bucket], observed_at=NOW + 61), "m", now=NOW)["status"], "unknown")
        for status in ("unavailable", "unsupported", "skipped"):
            res = council_quota.assess_quota(_snap([healthy_bucket], status=status), "m", now=NOW)
            self.assertEqual(res, {"status": "unknown", "bucket_ids": [], "blocking_windows": [],
                                   "worst_used_percent": None, "weekly_used_percent": None})

        reset_snap = _snap([_bucket("acct", "account", [
            _win(300, 100, resets_at=NOW),
            _win(10080, None, resets_at=NOW - 5, exhausted=True),
        ])])
        res = council_quota.assess_quota(reset_snap, None, now=NOW)
        self.assertEqual(res["status"], "unknown")
        self.assertEqual(res["bucket_ids"], ["acct"])
        self.assertEqual(res["blocking_windows"], [])
        self.assertIsNone(res["worst_used_percent"])

    def test_group_aliases_case_insensitive_and_unmapped_ignored(self):
        snap = _snap([
            _bucket("grp", "group", [_win(300, 85), _win(10080, 40)], models=["GPT-5-Codex", "codex-mini"]),
            _bucket("unm", "unmapped", [_win(300, 100), _win(10080, 100)], models=["gpt-5-codex"]),
        ])
        res = council_quota.assess_quota(snap, "gpt-5-codex", now=NOW)
        self.assertEqual(res["status"], "near")
        self.assertEqual(res["bucket_ids"], ["grp"])
        self.assertEqual([w["bucket_id"] for w in res["blocking_windows"]], ["grp"])
        self.assertEqual(res["worst_used_percent"], 85.0)

        # Exact match only: substring must not match group/model buckets.
        self.assertEqual(council_quota.assess_quota(snap, "gpt-5", now=NOW)["bucket_ids"], [])

    def test_unresolved_and_default_model_only_uses_account_scope(self):
        snap = _snap([
            _bucket("acct", "account", [_win(300, 20), _win(10080, 30)]),
            _bucket("opus", "model", [_win(300, 99), _win(10080, 99)], models=["claude-opus-4-1"]),
        ])
        default_res = council_quota.assess_quota(snap, None, now=NOW)
        self.assertEqual(default_res["status"], "healthy")
        self.assertEqual(default_res["bucket_ids"], ["acct"])
        self.assertEqual(default_res["worst_used_percent"], 30.0)

        unknown_model_res = council_quota.assess_quota(snap, "other-model", now=NOW)
        self.assertEqual(unknown_model_res["status"], "healthy")
        self.assertEqual(unknown_model_res["bucket_ids"], ["acct"])

    def test_shared_plus_specific_limits_and_immutability(self):
        snap = _snap([
            _bucket("acct", "account", [_win(300, 15), _win(10080, 25)]),
            _bucket("opus", "model", [_win(300, 96)], models=["opus"]),
        ])
        original = copy.deepcopy(snap)
        res = council_quota.assess_quota(snap, "OPUS", now=NOW)
        self.assertEqual(snap, original)
        self.assertEqual(res["status"], "critical")
        self.assertEqual(res["bucket_ids"], ["acct", "opus"])
        self.assertEqual(len(res["blocking_windows"]), 1)
        self.assertEqual(res["blocking_windows"][0]["bucket_id"], "opus")
        self.assertEqual(res["worst_used_percent"], 96.0)

        # Shared healthy + specific unknown window stays conservative (unknown).
        unknown_specific = _snap([
            _bucket("acct", "account", [_win(300, 10), _win(10080, 20)]),
            _bucket("opus", "model", [_win(300, None)], models=["opus"]),
        ])
        self.assertEqual(council_quota.assess_quota(unknown_specific, "opus", now=NOW)["status"], "unknown")

    def test_missing_windows_and_partial_constrained_data(self):
        only_5h = _snap([_bucket("acct", "account", [_win(300, 10)])])
        res = council_quota.assess_quota(only_5h, None, now=NOW)
        self.assertEqual(res["status"], "unknown")
        self.assertEqual(res["worst_used_percent"], 10.0)

        unknown_5h_constrained_weekly = _snap([_bucket("acct", "account", [_win(300, None), _win(10080, 82)])])
        res2 = council_quota.assess_quota(unknown_5h_constrained_weekly, None, now=NOW)
        self.assertEqual(res2["status"], "near")
        self.assertEqual(res2["worst_used_percent"], 82.0)

        account_and_opus = _snap([
            _bucket("acct", "account", [_win(300, 10)]),
            _bucket("opus", "model", [_win(10080, 20)], models=["opus"]),
        ])
        self.assertEqual(council_quota.assess_quota(account_and_opus, "opus", now=NOW)["status"], "unknown")

    def test_thresholds_age_and_strongest_state(self):
        for amount, status in ((80, "near"), (95, "critical"), (100, "exhausted")):
            for windows in ([_win(300, 80), _win(10080, amount)], [_win(10080, amount), _win(300, 80)]):
                snap = _snap([_bucket("acct", "account", windows)], observed_at=NOW - 60)
                self.assertEqual(council_quota.assess_quota(snap, None, now=NOW)["status"], status)

    def test_optional_resets_and_unusual_telemetry(self):
        auth_exhausted = _snap([_bucket("acct", "account", [_win(300, None, resets_at=None, exhausted=True)])])
        res = council_quota.assess_quota(auth_exhausted, None, now=NOW)
        self.assertEqual(res["status"], "exhausted")
        self.assertIsNone(res["worst_used_percent"])

        over_100 = _snap([_bucket("acct", "account", [_win(300, 105.0, resets_at=None)])])
        res2 = council_quota.assess_quota(over_100, None, now=NOW)
        self.assertEqual(res2["status"], "exhausted")
        self.assertEqual(res2["worst_used_percent"], 105.0)

        healthy_no_reset = _snap([_bucket("acct", "account", [
            _win(300, 10, resets_at=None), _win(10080, 20, resets_at=None),
        ])])
        self.assertEqual(council_quota.assess_quota(healthy_no_reset, None, now=NOW)["status"], "healthy")

        for bad_used in (float("nan"), float("inf"), -5.0, True, 10 ** 400):
            bad_snap = _snap([_bucket("acct", "account", [_win(300, bad_used), _win(10080, 10)])])
            self.assertEqual(council_quota.assess_quota(bad_snap, None, now=NOW)["status"], "unknown")
        bad_reset = _snap([_bucket("acct", "account", [_win(300, None, "invalid", exhausted=True)])])
        res3 = council_quota.assess_quota(bad_reset, None, now=NOW)
        self.assertIsNone(res3["blocking_windows"][0]["resets_at"])

        with self.assertRaises(ValueError):
            council_quota.assess_quota(healthy_no_reset, None, now=NOW, near_percent=95, critical_percent=80)

    def test_quota_lines_human_output_and_no_raw_echo(self):
        snap = _snap([
            _bucket(
                "main", "group",
                [_win(300, 20, resets_at=NOW + 7200), _win(1440, 12.5, resets_at=None)],
                label="Pro Pool", models=["gpt-5", "gpt-5-codex"],
            ),
        ])
        snap["raw_output"] = "SECRET_RAW_PROVIDER_DUMP"
        lines = council_quota.quota_lines(snap)
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertIn("group: gpt-5, gpt-5-codex", line)
        self.assertIn("5h 80% left (resets 2025-11-29 18:00 UTC)", line)
        self.assertIn("weekly missing", line)
        self.assertIn("1d 87.5% left (resets unknown)", line)
        self.assertNotIn("SECRET_RAW_PROVIDER_DUMP", line)

        unavail = _snap([], status="unavailable", source="claude", reason="not logged in")
        unavail["stderr"] = "RAW_STDERR_TRACE"
        u_lines = council_quota.quota_lines(unavail)
        self.assertEqual(u_lines, ["claude: unavailable (not logged in)"])
        self.assertNotIn("RAW_STDERR_TRACE", u_lines[0])
        self.assertEqual(council_quota.quota_lines(_snap([], source="gemini")), ["gemini: live (no buckets)"])


if __name__ == "__main__":
    unittest.main()
