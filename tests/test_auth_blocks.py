import contextlib
import json
import subprocess
import sys
import time
import unittest
import tempfile
import os
from pathlib import Path
from unittest import mock

# Import the modules we need to test
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council  # noqa: E402
from council_quota_probes import auth_evidence  # noqa: E402


class TestAuthBlocks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"COUNCIL_STATE_PATH": str(Path(self.tmp.name) / "state.json")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_unknown_evidence_is_ignored(self):
        """_note_auth_unlocked with reason "inconclusive" returns False and leaves state["auth"] empty."""
        evidence = auth_evidence("codex", "test_source", "inconclusive")
        state = council.load_state()

        # Test that unknown evidence is ignored
        result = council._note_auth_unlocked(state, evidence)
        self.assertFalse(result)

        # Verify auth dict is still empty
        self.assertEqual(state["auth"], {})

    def test_expired_then_newer_ok_clears_block(self):
        """note expired, then ok with a larger observed_at; auth_block is None afterwards."""
        # Note expired evidence
        expired_evidence = auth_evidence("codex", "test_source", "credential_rejected")
        expired_evidence["observed_at"] = 100.0
        council.note_auth([expired_evidence])

        # Note newer ok evidence
        ok_evidence = auth_evidence("codex", "test_source", "account_verified")
        ok_evidence["observed_at"] = 200.0
        council.note_auth([ok_evidence])

        # Verify block is cleared
        self.assertIsNone(council.auth_block("codex"))

    def test_older_rejection_cannot_overwrite_newer_recovery(self):
        """note ok at time 200, then expired at time 100; the record stays ok and auth_block is None."""
        # Note ok evidence first
        ok_evidence = auth_evidence("codex", "test_source", "account_verified")
        ok_evidence["observed_at"] = 200.0
        council.note_auth([ok_evidence])

        # Note older expired evidence (should be ignored)
        expired_evidence = auth_evidence("codex", "test_source", "credential_rejected")
        expired_evidence["observed_at"] = 100.0
        council.note_auth([expired_evidence])

        # Verify record is still ok and no block
        state = council.load_state()
        self.assertEqual(state["auth"]["codex"]["state"], "ok")
        self.assertIsNone(council.auth_block("codex"))

    def test_since_is_kept_while_state_is_unchanged(self):
        """two expired observations at 100 and 150 keep since == 100 and observed_at == 150."""
        # Note first expired evidence
        expired_evidence1 = auth_evidence("codex", "test_source", "credential_rejected")
        expired_evidence1["observed_at"] = 100.0
        council.note_auth([expired_evidence1])

        # Note second expired evidence (newer)
        expired_evidence2 = auth_evidence("codex", "test_source", "credential_rejected")
        expired_evidence2["observed_at"] = 150.0
        council.note_auth([expired_evidence2])

        # Verify since is kept at 100 and observed_at is 150
        state = council.load_state()
        self.assertEqual(state["auth"]["codex"]["since"], 100.0)
        self.assertEqual(state["auth"]["codex"]["observed_at"], 150.0)

    def test_note_auth_persists_to_state_file(self):
        """note_auth([expired_evidence]), then load_state()["auth"]["codex"]["state"] == "expired"."""
        expired_evidence = auth_evidence("codex", "test_source", "credential_rejected")
        expired_evidence["observed_at"] = 100.0
        council.note_auth([expired_evidence])

        # Load state and verify persistence
        state = council.load_state()
        self.assertEqual(state["auth"]["codex"]["state"], "expired")

    def test_record_usage_auth_failure_alone_neither_blocks_nor_cools_down(self):
        """Runtime output can't tell a subscription failure from a tool's; the live probe decides."""
        result = council.RunResult(member="codex", ok=False, exit_code=1, auth_problem=True)
        council.record_usage("codex", "test_task", result)
        self.assertIsNone(council.auth_block("codex"))
        self.assertNotIn("codex", council.load_state()["cooldowns"])

    def test_record_usage_success_clears_block_and_legacy_cooldown(self):
        """write a state with a legacy AUTH cooldown; check auth_block is not None (legacy);
        then record_usage a success; auth_block is None and the cooldown is gone."""
        # Create a state with legacy cooldown
        legacy_state = {
            "history": [],
            "cooldowns": {
                "codex": {
                    "until": time.time() + 600,
                    "reason": "AUTH failure during review"
                }
            },
            "auth": {}
        }
        council.save_state(legacy_state)

        # Verify legacy block exists
        self.assertIsNotNone(council.auth_block("codex"))

        # Record a successful usage
        result = council.RunResult(member="codex", ok=True, exit_code=0, auth_problem=False)
        council.record_usage("codex", "test_task", result)

        # Verify block is cleared and cooldown is gone
        self.assertIsNone(council.auth_block("codex"))
        state = council.load_state()
        self.assertNotIn("codex", state["cooldowns"])

    def test_quota_cooldown_is_kept_on_auth_success(self):
        """a cooldown with reason "QUOTA hit during task" is NOT removed by note_auth of ok evidence."""
        # Create a state with quota cooldown
        quota_state = {
            "history": [],
            "cooldowns": {
                "codex": {
                    "until": time.time() + 600,
                    "reason": "QUOTA hit during task"
                }
            },
            "auth": {}
        }
        council.save_state(quota_state)

        # Note ok evidence
        ok_evidence = auth_evidence("codex", "test_source", "account_verified")
        ok_evidence["observed_at"] = 100.0
        council.note_auth([ok_evidence])

        # Verify quota cooldown is still there
        state = council.load_state()
        self.assertIn("codex", state["cooldowns"])
        self.assertEqual(state["cooldowns"]["codex"]["reason"], "QUOTA hit during task")

    def test_clear_cooldown_removes_auth_block(self):
        """after an expired note, clear_cooldown("codex") makes auth_block("codex") None."""
        # Note expired evidence
        expired_evidence = auth_evidence("codex", "test_source", "credential_rejected")
        expired_evidence["observed_at"] = 100.0
        council.note_auth([expired_evidence])

        # Verify block exists
        self.assertIsNotNone(council.auth_block("codex"))

        # Clear cooldown
        council.clear_cooldown("codex")

        # Verify block is cleared
        self.assertIsNone(council.auth_block("codex"))

    def test_invalid_auth_records_are_dropped_on_read(self):
        """write the state file by hand (json) with "auth": {"codex": {"state": "maybe"}, "claude": "x"};
        load_state()["auth"] == {}."""
        # Write invalid auth records directly to state file
        invalid_state = {
            "history": [],
            "cooldowns": {},
            "auth": {
                "codex": {"state": "maybe"},
                "claude": "x"
            }
        }
        council.save_state(invalid_state)

        # Load state and verify invalid records are dropped
        state = council.load_state()
        self.assertEqual(state["auth"], {})

    def test_member_availability_reports_expired_login(self):
        """with an expired block for codex, patch council.ADAPTERS["codex"] methods executable and check_auth,
        call member_availability("codex", {"enabled": True}, load_state());
        assert row["eligible"] is False, row["auth"] == "expired" and "codex login" in row["reason"]."""
        # Note expired evidence
        expired_evidence = auth_evidence("codex", "test_source", "credential_rejected")
        expired_evidence["observed_at"] = 100.0
        council.note_auth([expired_evidence])

        # Patch adapter methods
        with mock.patch.object(council.ADAPTERS["codex"], "executable", return_value="stub"):
            with mock.patch.object(council.ADAPTERS["codex"], "check_auth", return_value=False):
                state = council.load_state()
                row = council.member_availability("codex", {"enabled": True}, state)

                # Verify the results
                self.assertFalse(row["eligible"])
                self.assertEqual(row["auth"], "expired")
                self.assertIn("codex login", row["reason"])


    # -- review-round fixes ------------------------------------------------------
    def evidence(self, member, reason, at):
        item = auth_evidence(member, "test", reason)
        item["observed_at"] = at
        return item

    def test_runtime_success_is_dated_to_the_start_of_its_run(self):
        council.note_auth([self.evidence("codex", "credential_rejected", time.time() - 5)])
        result = council.RunResult(member="codex", ok=True, exit_code=0, seconds=60.0)
        council.record_usage("codex", "task", result)  # began before the newer rejection
        self.assertIsNotNone(council.auth_block("codex"))

    def test_close_observations_keep_exact_order(self):
        council.note_auth([self.evidence("codex", "account_verified", 1000.004)])
        council.note_auth([self.evidence("codex", "credential_rejected", 1000.001)])
        self.assertIsNone(council.auth_block("codex"))

    def test_manual_clear_keeps_ordering_against_older_rejections(self):
        council.note_auth([self.evidence("codex", "credential_rejected", time.time() - 30)])
        council.clear_cooldown("codex")
        council.note_auth([self.evidence("codex", "credential_rejected", time.time() - 10)])  # in flight
        self.assertIsNone(council.auth_block("codex"))
        self.assertEqual("user_vouched", council.load_state()["auth"]["codex"]["reason_code"])

    def test_records_are_normalized_on_read(self):
        council.save_state({"history": [], "cooldowns": {}, "auth": {
            "codex": {"state": "expired", "observed_at": 1.0, "since": "yesterday", "source": "s",
                      "reason_code": "r"},
            "claude": {"state": "ok", "observed_at": 1.0, "source": "s", "reason_code": "r", "extra": "x"},
            "ollama": {"state": "ok", "observed_at": 1.0, "source": "s", "reason_code": "r"}}})
        auth = council.load_state()["auth"]
        self.assertEqual(set(auth), {"claude"})
        self.assertEqual(set(auth["claude"]), set(council.AUTH_RECORD_FIELDS))

    def preflight(self, snapshots, name="codex", reviewers=(), votes=0, quota=False):
        config = json.loads(json.dumps(council.DEFAULT_CONFIG))
        with mock.patch.object(council, "_quota_snapshot",
                               side_effect=lambda member, *a, **k: snapshots[member]), \
                contextlib.ExitStack() as scope:
            council._quota_preflight(scope, config, name, None, reviewers, (), votes, quota=quota)

    def snapshot(self, member, reason, at, used=0):
        now = time.time()
        return {"status": "live", "source": "fixture", "observed_at": now,
                "auth": self.evidence(member, reason, at),
                "buckets": [{"id": "account", "scope": "account", "label": "account", "models": [],
                             "windows": [{"duration_minutes": 10080, "used_percent": used,
                                          "resets_at": now + 3600}]}]}

    def test_stale_probe_rejection_does_not_refuse_a_recovered_member(self):
        council.note_auth([self.evidence("codex", "account_verified", 200.0)])
        self.preflight({"codex": self.snapshot("codex", "credential_rejected", 100.0)})

    def test_stale_probe_success_does_not_admit_a_blocked_member(self):
        council.note_auth([self.evidence("codex", "credential_rejected", 200.0)])
        with self.assertRaises(council.AuthPreflightError) as refused:
            self.preflight({"codex": self.snapshot("codex", "account_verified", 100.0)})
        self.assertEqual(200.0, refused.exception.evidence[0]["observed_at"])  # original observation kept

    def test_auth_and_quota_outages_count_together_against_votes(self):
        council.note_auth([self.evidence("codex", "credential_rejected", time.time())])
        snapshots = {"codex": self.snapshot("codex", "inconclusive", time.time()),
                     "gemini": self.snapshot("gemini", "inconclusive", time.time(), used=100)}
        with self.assertRaises(council.AuthPreflightError) as refused:
            self.preflight(snapshots, name="ollama", reviewers=("codex", "gemini"), votes=1, quota=True)
        self.assertIn("Required review capacity exhausted", str(refused.exception))
        self.assertEqual(["codex"], [e["member"] for e in refused.exception.evidence])

    def test_probe_evidence_is_dated_to_the_start_of_the_probe(self):
        import council_quota_probes as probes
        before = time.time()
        late = {"status": "auth", "auth": self.evidence("codex", "credential_rejected", before + 100)}
        with mock.patch.object(probes, "_probe_quota", return_value=late):
            snap = probes.probe_quota("codex", "codex", {})
        self.assertTrue(before <= snap["auth"]["observed_at"] <= time.time())

    def test_runtime_evidence_uses_the_recorded_launch_time(self):
        result = council.RunResult(member="codex", ok=True, exit_code=0, seconds=1.0, started_at=1234.5)
        council.record_usage("codex", "review", result)
        self.assertEqual(1234.5, council.load_state()["auth"]["codex"]["observed_at"])

    def test_run_member_dates_auth_evidence_after_each_before_spawn_check(self):
        out_dir = Path(self.tmp.name)
        argv = ["agy"]
        adapter = mock.Mock()
        adapter.build.return_value = (argv, "")
        adapter.read_answer.side_effect = lambda stdout, _: stdout

        for retry in (False, True):
            with self.subTest(pty_retry=retry):
                now = 100.0
                checked_at = []

                def before_spawn():
                    nonlocal now
                    now += 10
                    checked_at.append(now)

                def run_plain(*args):
                    nonlocal now
                    now += 1
                    return subprocess.CompletedProcess(argv, 0, "" if retry else "answer", "")

                def run_pty(*args):
                    nonlocal now
                    now += 2
                    return "answer", 0

                with mock.patch.dict(council.ADAPTERS, {"gemini": lambda _: adapter}), \
                        mock.patch.object(council.time, "time", side_effect=lambda: now), \
                        mock.patch.object(council, "_run_plain", side_effect=run_plain), \
                        mock.patch.object(council, "_run_pty", side_effect=run_pty):
                    result = council.run_member("gemini", out_dir / "prompt.md", out_dir,
                                                out_dir, {}, 30, before_spawn=before_spawn)

                self.assertTrue(result.ok)
                self.assertEqual(retry, result.used_pty)
                self.assertEqual([110.0, 121.0] if retry else [110.0], checked_at)
                self.assertEqual(checked_at[-1], result.started_at)
                self.assertEqual(now - 100.0, result.seconds)

    def test_clear_all_vouches_for_legacy_only_blocks(self):
        council.save_state({"history": [], "auth": {}, "cooldowns": {
            "claude": {"until": time.time() + 600, "reason": "AUTH failure during task"}}})
        council.clear_cooldown("all")
        council.note_auth([self.evidence("claude", "credential_rejected", time.time() - 5)])
        self.assertIsNone(council.auth_block("claude"))

    def test_unconfirmed_auth_diagnostic_creates_no_block(self):
        result = council.RunResult(member="codex", ok=False, exit_code=1, auth_problem=True)
        council.record_usage("codex", "task", result)  # e.g. "unauthorized to access workspace resource"
        self.assertIsNone(council.auth_block("codex"))

    def test_runtime_auth_failure_is_saved_only_when_the_live_probe_confirms_it(self):
        config = json.loads(json.dumps(council.DEFAULT_CONFIG))
        args = mock.Mock(quota=True, ignore_auth=False)
        for reason, blocked in (("inconclusive", False), ("credential_rejected", True)):
            with self.subTest(reason=reason):
                council.clear_cooldown("codex")
                result = council.RunResult(member="codex", ok=False, exit_code=1, auth_problem=True,
                                           stderr="fatal: GitHub OAuth token has expired")
                probe = {"auth": self.evidence("codex", reason, time.time() + 1)}
                with mock.patch.object(council, "_quota_snapshot", return_value=probe):
                    council.confirm_runtime_auth(args, config, result)
                self.assertEqual(blocked, council.auth_block("codex") is not None)
                self.assertIn("confirmed it" if blocked else "could not confirm", result.notes[-1])

    def test_runtime_confirmation_stays_offline_when_probes_are_off(self):
        result = council.RunResult(member="codex", ok=False, exit_code=1, auth_problem=True)
        with mock.patch.object(council, "_quota_snapshot") as probe:
            council.confirm_runtime_auth(mock.Mock(quota=False, ignore_auth=False), {}, result)
            council.confirm_runtime_auth(mock.Mock(quota=True, ignore_auth=True), {}, result)
        probe.assert_not_called()

    def test_legacy_user_reported_auth_cooldown_is_a_block_until_fresh_evidence(self):
        council.save_state({"history": [], "auth": {}, "cooldowns": {
            "codex": {"until": time.time() + 600, "reason": "user report: auth"}}})
        self.assertIsNotNone(council.auth_block("codex"))
        council.note_auth([self.evidence("codex", "account_verified", time.time())])
        self.assertIsNone(council.auth_block("codex"))
        self.assertNotIn("codex", council.load_state()["cooldowns"])

    def test_fresh_success_counts_even_when_saving_it_failed(self):
        council.note_auth([self.evidence("codex", "credential_rejected", 100.0)])
        ok = self.evidence("codex", "account_verified", 200.0)
        self.assertIsNone(council.effective_auth_block("codex", ok, council.load_state()))

    def test_clear_all_leaves_a_watermark_for_every_member(self):
        council.clear_cooldown("all")
        council.note_auth([self.evidence("gemini", "credential_rejected", time.time() - 5)])
        self.assertIsNone(council.auth_block("gemini"))

    def test_optional_logged_out_reviewer_is_not_blamed_for_a_quota_refusal(self):
        council.note_auth([self.evidence("claude", "credential_rejected", time.time())])
        snapshots = {"codex": self.snapshot("codex", "inconclusive", time.time(), used=100),
                     "gemini": self.snapshot("gemini", "inconclusive", time.time()),
                     "claude": self.snapshot("claude", "inconclusive", time.time())}
        config = json.loads(json.dumps(council.DEFAULT_CONFIG))
        with mock.patch.object(council, "_quota_snapshot", side_effect=lambda m, *a, **k: snapshots[m]), \
                contextlib.ExitStack() as scope, self.assertRaises(council.ChairError) as refused:
            # codex is required and exhausted; claude's login is irrelevant (gemini covers the vote)
            council._quota_preflight(scope, config, "ollama", None, ("codex", "gemini", "claude"),
                                     ("codex",), 1)
        self.assertNotIsInstance(refused.exception, council.AuthPreflightError)

    def test_malformed_codex_auth_file_is_not_ready_not_a_crash(self):
        home = Path(self.tmp.name)
        (home / ".codex").mkdir()
        auth = home / ".codex" / "auth.json"
        adapter = council.CodexAdapter({})
        for content in (b"[]", b"null", b"\xff\xfe{", b"{broken"):
            with self.subTest(content=content):
                auth.write_bytes(content)
                with mock.patch.object(council.Path, "home", return_value=home), \
                        self.assertRaises(council.MemberUnavailable):
                    adapter.check_auth()

    def test_huge_timestamps_are_dropped_not_fatal(self):
        Path(os.environ["COUNCIL_STATE_PATH"]).write_text(json.dumps({"history": [], "cooldowns": {}, "auth": {
            "codex": {"state": "expired", "observed_at": 10 ** 310, "source": "s", "reason_code": "r"},
            "claude": {"state": "ok", "observed_at": 5.0, "source": "s", "reason_code": "r"}}}), encoding="utf-8")
        self.assertEqual(["claude"], list(council.load_state()["auth"]))


if __name__ == "__main__":
    unittest.main()