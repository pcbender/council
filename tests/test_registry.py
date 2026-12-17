"""Unit tests for scripts/council_registry.py. Run: python -m unittest tests.test_registry"""
from __future__ import annotations

import copy
import json
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council_registry as reg  # noqa: E402
import council_session  # noqa: E402

NOW = 1_764_432_000.0
HOUR = 3600.0
DAY = 86400.0


def _win(duration: int, used, resets_at=NOW + 5 * HOUR, exhausted=None) -> dict:
    item = {"duration_minutes": duration, "used_percent": used, "resets_at": resets_at}
    if exhausted is not None:
        item["exhausted"] = exhausted
    return item


def _bucket(bid: str, scope: str, windows: list, *, models=None, label: str = "") -> dict:
    return {
        "id": bid,
        "scope": scope,
        "label": label or bid,
        "models": list(models) if models is not None else [],
        "windows": windows,
    }


def _snap(buckets, *, status: str = "live", observed_at=NOW - 10.0, auth=None,
          limited_until=None, **extra) -> dict:
    snap = {"status": status, "observed_at": observed_at, "source": "fixture", "buckets": buckets}
    if auth is not None:
        snap["auth"] = auth
    if limited_until is not None:
        snap["limited_until"] = limited_until
    snap.update(extra)
    return snap


def _pool(pool_id: str, used: float | None, resets_at: float | None = NOW + 5 * HOUR,
          confidence: str = "measured", last_reset: float | None = None,
          observed_at: float | None = None, observed_bound: float | None = None,
          observed_resets_at: float | None = None, can_reset: bool | None = None) -> dict:
    out = {
        "id": pool_id,
        "used": used,
        "resets_at": resets_at,
        "confidence": confidence,
        "last_reset": last_reset,
        "observed_at": observed_at,
    }
    if observed_bound is not None:
        out["observed_bound"] = observed_bound
    if observed_resets_at is not None:
        out["observed_resets_at"] = observed_resets_at
    if can_reset is not None:
        out["can_reset"] = can_reset
    return out


def _cutoff(pool_id: str, last_reset: float) -> dict:
    """The history entry that keeps a pool's latest elapsed reset after its points are gone."""
    return {"id": pool_id, "last_reset": last_reset}


class RegistryReadingTest(unittest.TestCase):
    def test_fresh_live_reading_pool_ids_and_model_matching(self):
        snap = _snap([
            _bucket("account", "account", [_win(300, 25), _win(10080, 40)]),
            _bucket("seven_day_opus", "model", [_win(10080, 88)], models=["opus", "claude-opus-4-1"]),
            _bucket("gemini", "group", [_win(300, 60)], models=["gemini-4-neon", "gemini-4-hydrogen"]),
            _bucket("mystery", "unmapped", [_win(300, 99)], models=["claude-opus-4-1"]),
        ])

        sonnet = reg.reading("claude", "acct-claude", "claude-sonnet-4-5", snap, now=NOW)
        self.assertEqual(sonnet["auth"], "ok")
        self.assertEqual([p["id"] for p in sonnet["pools"]], [
            "acct-claude/account/300",
            "acct-claude/account/10080",
        ])
        self.assertTrue(all(p["confidence"] == "measured" for p in sonnet["pools"]))

        # Case-insensitive exact match includes model-specific bucket; unmapped stays excluded.
        opus = reg.reading("claude", "acct-claude", "  CLAUDE-OPUS-4-1 ", snap, now=NOW)
        self.assertEqual([p["id"] for p in opus["pools"]], [
            "acct-claude/account/300",
            "acct-claude/account/10080",
            "acct-claude/seven_day_opus/10080",
        ])

        # Substring does not match group/model buckets.
        partial = reg.reading("gemini", "acct-g", "gemini-4", snap, now=NOW)
        self.assertEqual([p["id"] for p in partial["pools"]], [
            "acct-g/account/300",
            "acct-g/account/10080",
        ])

        # None model only matches account-scope buckets.
        default_model = reg.reading("claude", "acct-claude", None, snap, now=NOW)
        self.assertEqual([p["id"] for p in default_model["pools"]], [
            "acct-claude/account/300",
            "acct-claude/account/10080",
        ])

    def test_shared_pool_ids_across_members_and_models(self):
        snap = _snap([
            _bucket("gemini", "group", [_win(300, 55), _win(10080, 20)],
                    models=["gemini-4-neon", "gemini-4-hydrogen"]),
        ])
        r1 = reg.reading("gemini-a", "google-primary", "gemini-4-neon", snap, now=NOW)
        r2 = reg.reading("gemini-b", "google-primary", "gemini-4-hydrogen", snap, now=NOW)
        self.assertEqual([p["id"] for p in r1["pools"]], ["google-primary/gemini/300", "google-primary/gemini/10080"])
        self.assertEqual([p["id"] for p in r1["pools"]], [p["id"] for p in r2["pools"]])

    def test_auth_expired_only_on_positive_evidence(self):
        base = [_bucket("acct", "account", [_win(300, 10)])]
        for reason in ("signed_out", "credential_rejected", "user_reported"):
            r = reg.reading("codex", "a", "m", _snap(base, auth={"state": "expired", "reason_code": reason}), now=NOW)
            self.assertEqual(r["auth"], "expired", reason)
        self.assertEqual(reg.reading("codex", "a", "m", _snap(base, auth={"state": "expired"}), now=NOW)["auth"], "expired")
        self.assertEqual(reg.reading("codex", "a", "m", _snap(base, auth="expired"), now=NOW)["auth"], "expired")
        self.assertEqual(reg.reading("codex", "a", "m", _snap([], status="auth"), now=NOW)["auth"], "expired")

        # Ambiguous, unconfirmed, inconclusive, or missing auth must never look expired.
        for auth in (
            None,
            {"state": "ok", "reason_code": "account_verified"},
            {"state": "unknown", "reason_code": "inconclusive"},
            {"state": "unknown", "reason_code": "not_checked"},
            {"state": "unknown", "reason_code": "non_subscription"},
            {"state": "unknown", "reason_code": "local_expiry_unconfirmed"},
            {"state": "expired", "reason_code": "local_expiry_unconfirmed"},
            {"state": "expired", "reason_code": ["signed_out"]},
            {"state": "expired", "reason_code": {"code": "signed_out"}},
            {"state": None, "reason_code": ["signed_out"]},
            {"reason_code": {"code": "credential_rejected"}},
            {"state": "maybe"},
            123,
        ):
            r = reg.reading("codex", "a", "m", _snap(base, auth=auth), now=NOW)
            self.assertEqual(r["auth"], "ok", auth)

        self.assertEqual(reg.reading("codex", "a", "m", _snap([], status="unavailable"), now=NOW)["auth"], "ok")
        self.assertEqual(reg.reading("codex", "a", "m", None, now=NOW)["auth"], "ok")

    def test_failed_probes_never_look_healthy(self):
        buckets = [_bucket("acct", "account", [_win(300, 5), _win(10080, 10)])]
        for status in ("unavailable", "unsupported", "skipped", "error", "auth", None):
            r = reg.reading("codex", "a", "m", _snap(buckets, status=status), now=NOW)
            for p in r["pools"]:
                self.assertIsNone(p["used"])
                self.assertEqual(p["confidence"], "unknown")
        self.assertEqual(reg.reading("codex", "a", "m", _snap([], status="unavailable"), now=NOW), {"auth": "ok", "pools": []})
        self.assertEqual(reg.reading("codex", "a", "m", None, now=NOW), {"auth": "ok", "pools": []})
        self.assertEqual(reg.reading("codex", "a", "m", "broken", now=NOW), {"auth": "ok", "pools": []})

    def test_exhausted_window_is_at_least_100_percent(self):
        snap = _snap([_bucket("acct", "account", [
            _win(300, 75, exhausted=True),
            _win(10080, None, resets_at="bad-reset", exhausted=True),
        ])])
        r = reg.reading("codex", "a", "m", snap, now=NOW)
        by_id = {p["id"]: p for p in r["pools"]}
        self.assertEqual(by_id["a/acct/300"]["used"], 100.0)
        self.assertEqual(by_id["a/acct/300"]["confidence"], "measured")
        self.assertEqual(by_id["a/acct/10080"]["used"], 100.0)
        self.assertIsNone(by_id["a/acct/10080"]["resets_at"])
        self.assertEqual(by_id["a/acct/10080"]["confidence"], "measured")

    def test_limited_until_overrides_healthy_meter_and_never_stored(self):
        snap = _snap([_bucket("acct", "account", [_win(300, 12)])], limited_until=NOW + 600)
        r = reg.reading("codex", "acct-1", "m", snap, now=NOW)
        by_id = {p["id"]: p for p in r["pools"]}
        # Real pool remains measured at 12%; separate rate-limit pool added at 100%.
        self.assertEqual(by_id["acct-1/acct/300"], {
            "id": "acct-1/acct/300", "used": 12.0, "resets_at": NOW + 5 * HOUR, "confidence": "measured",
            "last_reset": None, "observed_at": NOW - 10.0,
        })
        self.assertEqual(by_id["acct-1/rate-limit/0"], {
            "id": "acct-1/rate-limit/0", "used": 100.0, "resets_at": NOW + 600, "confidence": "measured",
            "last_reset": None, "observed_at": None,
        })

        # remember never stores the rate-limit pool, even if present in input history.
        h = reg.remember([{"id": "acct-1/rate-limit/0", "at": NOW - 60, "used": 100.0, "resets_at": NOW + 600}],
                         r["pools"], NOW)
        self.assertEqual([pt["id"] for pt in h], ["acct-1/acct/300"])
        self.assertIsNone(reg.rate(h, "acct-1/rate-limit/0", NOW))
        self.assertIsNone(reg.exhausts_at(h, "acct-1/rate-limit/0", 90, NOW))

        # Expired or malformed limited_until adds no rate-limit pool.
        for bad_limit in (NOW, NOW - 10, True, float("nan"), float("inf"), "2099-01-01"):
            r_no = reg.reading("codex", "acct-1", "m", _snap([_bucket("acct", "account", [_win(300, 12)])],
                                                             limited_until=bad_limit), now=NOW)
            self.assertEqual([p["id"] for p in r_no["pools"]], ["acct-1/acct/300"], bad_limit)

    def test_duplicate_pool_precedence(self):
        # 1. Known use (even 0%) beats unknown.
        snap_known = _snap([_bucket("acct", "account", [
            _win(300, None, resets_at=NOW + 9000),
            _win(300, 0, resets_at=NOW + 3000),
            _win(300, None, resets_at=NOW + 12000),
        ])])
        p = reg.reading("codex", "a", "m", snap_known, now=NOW)["pools"][0]
        self.assertEqual((p["used"], p["resets_at"], p["confidence"]), (0.0, NOW + 3000, "measured"))

        # 2. Higher use wins over lower use regardless of reset time.
        snap_high = _snap([
            _bucket("acct", "account", [_win(300, 40, resets_at=NOW + 9000)]),
            _bucket("acct", "account", [_win(300, 72, resets_at=NOW + 3000)]),
            _bucket("acct", "account", [_win(300, 50, resets_at=NOW + 12000)]),
        ])
        p2 = reg.reading("codex", "a", "m", snap_high, now=NOW)["pools"][0]
        self.assertEqual((p2["used"], p2["resets_at"]), (72.0, NOW + 3000))

        # 3. For equal use, later reset wins (and known reset beats None).
        snap_tie = _snap([_bucket("acct", "account", [
            _win(300, 60, resets_at=None),
            _win(300, 60, resets_at=NOW + 4000),
            _win(300, 60, resets_at=NOW + 8000),
            _win(300, 60, resets_at=NOW + 6000),
        ])])
        p3 = reg.reading("codex", "a", "m", snap_tie, now=NOW)["pools"][0]
        self.assertEqual((p3["used"], p3["resets_at"]), (60.0, NOW + 8000))

    def test_duplicate_blank_window_does_not_override_fresh_measured_or_exhausted(self):
        pool_id = "acct-a/account/300"
        h = [
            {"id": pool_id, "at": 200.0, "used": 5.0, "resets_at": None},
            {"id": pool_id, "at": 600.0, "used": 5.0, "resets_at": None},
        ]
        w_measured = {"duration_minutes": 300, "used_percent": 0, "resets_at": 20000.0}
        w_blank = {"duration_minutes": 300}

        # Exact round-6 example in both window orders (same bucket and duplicate buckets):
        # 0% measured must win over blank window's 5% history estimate, and remember() must store it.
        for pair in ([w_measured, w_blank], [w_blank, w_measured]):
            for buckets in (
                [_bucket("account", "account", pair)],
                [_bucket("account", "account", [pair[0]]), _bucket("account", "account", [pair[1]])],
            ):
                snap = _snap(buckets, status="live", observed_at=1000.0)
                r = reg.reading("claude", "acct-a", "m", snap, history=h, now=1000.0)
                self.assertEqual(r["pools"], [_pool(pool_id, 0.0, 20000.0, "measured", observed_at=1000.0)], pair)
                h_next = reg.remember(h, r, 1000.0)
                self.assertEqual(
                    h_next,
                    [{"id": pool_id, "at": 1000.0, "used": 0.0, "resets_at": 20000.0}, _cutoff(pool_id, 1000.0)],
                    pair,
                )

            # Single-point history (unknown fallback) also must not override fresh measured 0%.
            r_one = reg.reading(
                "claude", "acct-a", "m",
                _snap([_bucket("account", "account", pair)], status="live", observed_at=1000.0),
                history=[h[-1]], now=1000.0,
            )
            self.assertEqual(r_one["pools"], [_pool(pool_id, 0.0, 20000.0, "measured", observed_at=1000.0)], pair)

        # Other duplicate windows without usable usage also must not override fresh measured 0%.
        for w_unusable in (
            {"duration_minutes": 300, "used_percent": None, "resets_at": 25000.0},
            {"duration_minutes": 300, "used_percent": "bad", "resets_at": 25000.0},
            {"duration_minutes": 300, "used_percent": 50, "resets_at": "bad"},
        ):
            for pair in ([w_measured, w_unusable], [w_unusable, w_measured]):
                snap = _snap([_bucket("account", "account", pair)], status="live", observed_at=1000.0)
                r = reg.reading("claude", "acct-a", "m", snap, history=h, now=1000.0)
                self.assertEqual(r["pools"], [_pool(pool_id, 0.0, 20000.0, "measured", observed_at=1000.0)], pair)

        # A fresh exhausted window still wins over everything, in every window order.
        w_exhausted = {"duration_minutes": 300, "exhausted": True}
        for triple in (
            [w_exhausted, w_measured, w_blank],
            [w_blank, w_measured, w_exhausted],
            [w_measured, w_exhausted, w_blank],
        ):
            snap = _snap([_bucket("account", "account", triple)], status="live", observed_at=1000.0)
            r = reg.reading("claude", "acct-a", "m", snap, history=h, now=1000.0)
            self.assertEqual(r["pools"], [_pool(pool_id, 100.0, None, "measured", observed_at=1000.0)], triple)
            self.assertEqual(
                reg.remember(h, r, 1000.0),
                h + [{"id": pool_id, "at": 1000.0, "used": 100.0, "resets_at": None}],
                triple,
            )

        # Even when history projects to 100% with a future reset, fresh exhausted still wins over blank.
        h_cap = [
            {"id": pool_id, "at": 200.0, "used": 50.0, "resets_at": 20000.0},
            {"id": pool_id, "at": 600.0, "used": 90.0, "resets_at": 20000.0},
        ]
        for pair in ([w_exhausted, w_blank], [w_blank, w_exhausted]):
            snap = _snap([_bucket("account", "account", pair)], status="live", observed_at=1000.0)
            r = reg.reading("claude", "acct-a", "m", snap, history=h_cap, now=1000.0)
            self.assertEqual(r["pools"], [_pool(pool_id, 100.0, None, "measured", observed_at=1000.0)], pair)

        # Fresh over-100% window also wins over measured 0% and blank in both orders.
        w_over = {"duration_minutes": 300, "used_percent": 105, "resets_at": 20000.0}
        for triple in ([w_over, w_measured, w_blank], [w_blank, w_measured, w_over]):
            snap = _snap([_bucket("account", "account", triple)], status="live", observed_at=1000.0)
            r = reg.reading("claude", "acct-a", "m", snap, history=h, now=1000.0)
            self.assertEqual(r["pools"], [_pool(pool_id, 100.0, 20000.0, "measured", observed_at=1000.0)], triple)

        # A duplicate window WITH usable high usage (even malformed exhausted="yes") stays fail-closed,
        # while fresh exhausted still wins over it.
        w_bad_ex_95 = {"duration_minutes": 300, "used_percent": 95, "resets_at": 20000.0, "exhausted": "yes"}
        for pair in ([w_measured, w_bad_ex_95], [w_bad_ex_95, w_measured]):
            snap = _snap([_bucket("account", "account", pair)], status="live", observed_at=1000.0)
            r = reg.reading("claude", "acct-a", "m", snap, history=(), now=1000.0)
            self.assertEqual(r["pools"], [_pool(pool_id, 95.0, 20000.0, "unknown", observed_at=1000.0, can_reset=False)], pair)
        for pair in ([w_exhausted, w_bad_ex_95], [w_bad_ex_95, w_exhausted]):
            snap = _snap([_bucket("account", "account", pair)], status="live", observed_at=1000.0)
            r = reg.reading("claude", "acct-a", "m", snap, history=h_cap, now=1000.0)
            self.assertEqual(r["pools"], [_pool(pool_id, 100.0, None, "measured", observed_at=1000.0)], pair)

    def test_stale_snapshot_proves_drop_only_strictly_after_latest_history_point(self):
        pool_id = "acct-a/account/300"
        reset = NOW + 4 * HOUR
        h = [
            {"id": pool_id, "at": NOW - 1800.0, "used": 50.0, "resets_at": reset},
            {"id": pool_id, "at": NOW - 1200.0, "used": 90.0, "resets_at": reset},
        ]

        # Observed at the latest history point (NOW - 1200) or between the two points (NOW - 1500):
        # NOT strictly after the latest history point, so history stays intact and projects to 100%.
        for obs in (NOW - 1500.0, NOW - 1200.0):
            snap = _snap([_bucket("account", "account", [_win(300, 30, resets_at=reset)])], observed_at=obs)
            r = reg.reading("claude", "acct-a", "m", snap, history=h, now=NOW)
            self.assertEqual(r["pools"], [_pool(pool_id, 100.0, reset, "estimated")], obs)

        # Observed strictly after the latest history point (NOW - 1199): proves a drop -> 30% unknown.
        snap_after = _snap([_bucket("account", "account", [_win(300, 30, resets_at=reset)])], observed_at=NOW - 1199.0)
        r_after = reg.reading("claude", "acct-a", "m", snap_after, history=h, now=NOW)
        self.assertEqual(r_after["pools"], [_pool(pool_id, 30.0, reset, "unknown", last_reset=NOW - 1199.0, observed_at=NOW - 1199.0)])

        # Strictly after latest history point, but without valid future reset or with malformed exhausted:
        # cannot prove a drop, so history projection stays intact.
        for win in (_win(300, 30, resets_at=None), _win(300, 30, resets_at=reset, exhausted="yes")):
            snap_no_drop = _snap([_bucket("account", "account", [win])], observed_at=NOW - 1199.0)
            r_no_drop = reg.reading("claude", "acct-a", "m", snap_no_drop, history=h, now=NOW)
            obs_expected = NOW - 1199.0 if win.get("resets_at") is not None else None
            ob_expected = 30.0 if obs_expected is not None else None
            cr_expected = False if win.get("exhausted") is not None and obs_expected is not None else None
            self.assertEqual(
                r_no_drop["pools"],
                [_pool(pool_id, 100.0, reset, "estimated", observed_at=obs_expected, observed_bound=ob_expected, can_reset=cr_expected)],
                win,
            )

    def test_stale_observations_project_or_become_unknown(self):
        pool_id = "a/acct/300"
        reset = NOW + 4 * HOUR
        # Exactly 15 minutes old is still fresh/measured.
        boundary = _snap([_bucket("acct", "account", [_win(300, 30, resets_at=reset)])], observed_at=NOW - 900)
        p_fresh = reg.reading("codex", "a", "m", boundary, now=NOW)["pools"][0]
        self.assertEqual((p_fresh["used"], p_fresh["confidence"]), (30.0, "measured"))

        # Older than 15 minutes (1200s = 20m) without usable history keeps the unreset lower bound as unknown.
        stale = _snap([_bucket("acct", "account", [_win(300, 30, resets_at=reset)])], observed_at=NOW - 1200)
        p_unknown = reg.reading("codex", "a", "m", stale, history=(), now=NOW)["pools"][0]
        self.assertEqual((p_unknown["used"], p_unknown["resets_at"], p_unknown["confidence"]), (30.0, reset, "unknown"))

        # Stale snapshot without a known future reset and without history -> unknown with used=None.
        stale_no_reset = _snap([_bucket("acct", "account", [_win(300, 30, resets_at=None)])], observed_at=NOW - 1200)
        p_no_reset = reg.reading("codex", "a", "m", stale_no_reset, history=(), now=NOW)["pools"][0]
        self.assertEqual((p_no_reset["used"], p_no_reset["resets_at"], p_no_reset["confidence"]), (None, None, "unknown"))

        # With history spanning >= 5 min: 20% at NOW-1800, 30% at NOW-1200 -> 60%/hr -> 50% at NOW.
        h = reg.remember([], [_pool(pool_id, 20.0, reset)], NOW - 1800)
        h = reg.remember(h, [_pool(pool_id, 30.0, reset)], NOW - 1200)
        p_est = reg.reading("codex", "a", "m", stale, history=h, now=NOW)["pools"][0]
        self.assertEqual(p_est["confidence"], "estimated")
        self.assertAlmostEqual(p_est["used"], 50.0, places=6)
        self.assertEqual(p_est["resets_at"], reset)

        # Projection clamps at 100.0%.
        h_fast = reg.remember([], [_pool(pool_id, 50.0, reset)], NOW - 1800)
        h_fast = reg.remember(h_fast, [_pool(pool_id, 90.0, reset)], NOW - 1200)
        p_cap = reg.reading("codex", "a", "m", stale, history=h_fast, now=NOW)["pools"][0]
        self.assertEqual((p_cap["used"], p_cap["confidence"]), (100.0, "estimated"))

        # Stale snapshot with < 5 min span stays unknown, keeping the highest known use for the window.
        h_short = reg.remember([], [_pool(pool_id, 20.0, reset)], NOW - 1400)
        h_short = reg.remember(h_short, [_pool(pool_id, 25.0, reset)], NOW - 1201)
        p_short = reg.reading("codex", "a", "m", stale, history=h_short, now=NOW)["pools"][0]
        self.assertEqual((p_short["used"], p_short["resets_at"], p_short["confidence"]), (30.0, reset, "unknown"))

        # Stale snapshot whose window reset in the past -> unknown (never projects pre-reset points).
        stale_reset = _snap([_bucket("acct", "account", [_win(300, 30, resets_at=NOW - 10)])], observed_at=NOW - 1100)
        p_past = reg.reading("codex", "a", "m", stale_reset, history=h, now=NOW)["pools"][0]
        self.assertEqual((p_past["used"], p_past["resets_at"], p_past["confidence"]), (None, None, "unknown"))

        # Future observed_at > 15 min ahead is also untrusted/stale.
        future_snap = _snap([_bucket("acct", "account", [_win(300, 10, resets_at=reset)])], observed_at=NOW + 901)
        p_fut = reg.reading("codex", "a", "m", future_snap, history=(), now=NOW)["pools"][0]
        self.assertEqual((p_fut["used"], p_fut["confidence"]), (None, "unknown"))

    def test_malformed_and_missing_fields(self):
        # Bad used_percent values -> unknown (used=None) when not exhausted.
        for bad_used in (float("nan"), float("inf"), float("-inf"), 10 ** 400, True, False, "50", -1.0, None):
            snap = _snap([_bucket("acct", "account", [_win(300, bad_used)])])
            p = reg.reading("codex", "a", "m", snap, now=NOW)["pools"][0]
            self.assertEqual((p["used"], p["confidence"]), (None, "unknown"), repr(bad_used))

        # Over-100% live reading fails closed as exhausted (100.0%, measured), never eligible unknown.
        for over in (100.1, 105.0, 250):
            snap = _snap([_bucket("acct", "account", [_win(300, over)])])
            p = reg.reading("codex", "a", "m", snap, now=NOW)["pools"][0]
            self.assertEqual((p["used"], p["confidence"]), (100.0, "measured"), over)

        # Past reset time (including exact now) invalidates measurement, even if exhausted/over 100.
        for past in (NOW, NOW - 1, 0):
            snap = _snap([_bucket("acct", "account", [_win(300, 105, resets_at=past, exhausted=True)])])
            p = reg.reading("codex", "a", "m", snap, now=NOW)["pools"][0]
            self.assertEqual((p["used"], p["resets_at"], p["confidence"]), (None, None, "unknown"), past)

        # Malformed resets_at or malformed exhausted flag on non-exhausted window -> unknown.
        for bad_reset in (float("nan"), float("inf"), True, "2099-01-01", -5.0):
            snap = _snap([_bucket("acct", "account", [_win(300, 20, resets_at=bad_reset)])])
            p = reg.reading("codex", "a", "m", snap, now=NOW)["pools"][0]
            self.assertEqual((p["used"], p["resets_at"], p["confidence"]), (None, None, "unknown"), repr(bad_reset))

        # Malformed exhausted flag disqualifies measured confidence, but keeps the lower bound when reset is future.
        snap_bad_ex = _snap([_bucket("acct", "account", [_win(300, 20, exhausted="yes")])])
        p_ex = reg.reading("codex", "a", "m", snap_bad_ex, now=NOW)["pools"][0]
        self.assertEqual((p_ex["used"], p_ex["resets_at"], p_ex["confidence"]), (20.0, NOW + 5 * HOUR, "unknown"))

        snap_bad_ex_no_reset = _snap([_bucket("acct", "account", [_win(300, 20, resets_at=None, exhausted="yes")])])
        p_ex_nr = reg.reading("codex", "a", "m", snap_bad_ex_no_reset, now=NOW)["pools"][0]
        self.assertEqual((p_ex_nr["used"], p_ex_nr["resets_at"], p_ex_nr["confidence"]), (None, None, "unknown"))

        # Malformed container / duration / bucket shapes are skipped without crashing.
        ugly = _snap([
            "not-a-bucket",
            {"id": "", "scope": "account", "windows": [_win(300, 10)]},
            {"id": "acct", "scope": "account", "windows": "not-a-list"},
            {"id": "acct", "scope": "account", "windows": [
                "not-a-window",
                {"duration_minutes": True, "used_percent": 10},
                {"duration_minutes": 0, "used_percent": 10},
                {"duration_minutes": -300, "used_percent": 10},
                {"duration_minutes": 300.0, "used_percent": 10},
                {"duration_minutes": "300", "used_percent": 10},
                _win(300, 42),
            ]},
        ])
        r = reg.reading("codex", "a", "m", ugly, now=NOW)
        self.assertEqual(len(r["pools"]), 1)
        self.assertEqual(r["pools"][0]["used"], 42.0)

        with self.assertRaises(ValueError):
            reg.reading("codex", "a", "m", _snap([]), now=float("nan"))
        with self.assertRaises(ValueError):
            reg.reading("codex", "a", "m", _snap([]), now=True)
        with self.assertRaises(ValueError):
            reg.reading("codex", "", "m", _snap([]), now=NOW)


class RegistryHistoryAndRateTest(unittest.TestCase):
    def test_remember_immutability_json_and_filtering(self):
        pool_id = "acct/main/300"
        initial = [{"id": pool_id, "at": NOW - 600, "used": 10.0, "resets_at": NOW + 4 * HOUR}]
        snap_initial = copy.deepcopy(initial)
        incoming = [
            _pool(pool_id, 20.0, NOW + 4 * HOUR, "measured"),
            _pool("acct/est/300", 30.0, NOW + 4 * HOUR, "estimated"),
            _pool("acct/unk/300", None, NOW + 4 * HOUR, "unknown"),
            _pool("acct/rate-limit/0", 100.0, NOW + 600, "measured"),
            _pool("acct/past/300", 50.0, NOW - 1, "measured"),
        ]
        snap_incoming = copy.deepcopy(incoming)

        updated = reg.remember(initial, incoming, NOW)
        self.assertEqual(initial, snap_initial)
        self.assertEqual(incoming, snap_incoming)
        self.assertEqual(len(updated), 3)
        self.assertTrue(all(pt["id"] == pool_id for pt in updated[:2]))
        self.assertEqual(updated[2], _cutoff("acct/past/300", NOW - 1))  # the elapsed reset, without its usage

        # Plain JSON round-trip with allow_nan=False succeeds identically.
        roundtripped = json.loads(json.dumps(updated, allow_nan=False))
        self.assertEqual(roundtripped, updated)

        # Also accepts a full reading() dict as pool_readings.
        updated2 = reg.remember(updated, {"auth": "ok", "pools": [_pool(pool_id, 25.0, NOW + 4 * HOUR)]}, NOW + 120)
        self.assertEqual([pt["id"] for pt in updated2], [pool_id] * 3 + ["acct/past/300"])

    def test_remember_drops_over_eight_days_and_pre_reset(self):
        pool_id = "acct/weekly/10080"
        h = [
            {"id": pool_id, "at": NOW - 8 * DAY - 1, "used": 5.0, "resets_at": None},
            {"id": pool_id, "at": NOW - 8 * DAY, "used": 10.0, "resets_at": None},
            {"id": "acct/reset/300", "at": NOW - 600, "used": 80.0, "resets_at": NOW},
        ]
        kept = reg.remember(h, [], NOW)
        self.assertEqual(kept, [h[1], _cutoff("acct/reset/300", NOW)])

        # A later future resets_at alone is not proof of a reset; only an elapsed reset
        # or a lower measurement observed after the point drops earlier points.
        p = "acct/main/300"
        h2 = reg.remember([], [_pool(p, 10.0, NOW + 3600)], NOW)
        h2 = reg.remember(h2, [_pool(p, 20.0, NOW + 3605)], NOW + 300)  # +5s jitter: same window
        self.assertEqual(len(h2), 2)
        h2 = reg.remember(h2, [_pool(p, 20.0, NOW + 21600)], NOW + 600)  # later future reset, no drop
        self.assertEqual(len(h2), 3)
        h2_drop = reg.remember(h2, [_pool(p, 5.0, NOW + 21600)], NOW + 900)  # lower measurement after -> reset
        self.assertEqual(len(h2_drop), 2)
        self.assertEqual((h2_drop[0]["at"], h2_drop[0]["used"]), (NOW + 900, 5.0))
        self.assertEqual(h2_drop[1], _cutoff(p, NOW + 900))
        # An elapsed reset drops pre-reset points and leaves only the cutoff.
        self.assertEqual(reg.remember(h2, [], NOW + 3600), [_cutoff(p, NOW + 3600)])

    def test_remember_enforces_max_history_age_after_final_expiry_pass(self):
        pool_id = "acct-a/account/300"
        reset = NOW + 5 * HOUR
        old_at = NOW - 8 * DAY - 3600.0
        incoming_at = NOW - 3600.0
        incoming = _pool(pool_id, 50.0, reset, observed_at=incoming_at)
        expected = [{"id": pool_id, "at": incoming_at, "used": 50.0, "resets_at": reset}]

        # Rebuilding history at the incoming observation time can restore an old point; the final pass drops it.
        old_point = {"id": pool_id, "at": old_at, "used": 10.0, "resets_at": None}
        self.assertEqual(reg.remember([old_point], [incoming], NOW), expected)

        # The same applies to an old stale bound restored by that rebuild.
        old_bound = {"id": pool_id, "at": old_at, "bound": 20.0, "resets_at": None}
        self.assertEqual(reg.remember([old_bound], [incoming], NOW), expected)

    def test_elapsed_reset_drops_earlier_none_reset_points_in_remember_and_reading(self):
        pool_id = "acct-a/account/300"
        other_id = "acct-a/other/10080"
        past_reset = NOW - 60
        future_reset = NOW + 5 * HOUR
        h = [
            {"id": pool_id, "at": NOW - 7200, "used": 50.0, "resets_at": NOW - 3600},
            {"id": pool_id, "at": NOW - 1800, "used": 95.0, "resets_at": None},
            {"id": pool_id, "at": NOW - 1200, "used": 96.0, "resets_at": past_reset},
            {"id": other_id, "at": NOW - 1800, "used": 40.0, "resets_at": None},
        ]

        # remember drops every point taken before the latest elapsed reset, including resets_at=None,
        # while leaving unrelated pools intact.
        kept = reg.remember(h, [], NOW)
        self.assertEqual(kept, [h[3], _cutoff(pool_id, past_reset)])

        # Points recorded at or after the elapsed reset survive.
        h_post = h + [{"id": pool_id, "at": NOW - 30, "used": 12.0, "resets_at": None}]
        kept_post = reg.remember(h_post, [], NOW)
        self.assertEqual(kept_post, [h_post[4], h[3], _cutoff(pool_id, past_reset)])

        # reading must not leak the pre-reset 95% bound on failed or stale probes.
        failed_empty = _snap([], status="unavailable", observed_at=None)
        r_fail = reg.reading("claude", "acct-a", "m", failed_empty, history=h, now=NOW)
        self.assertEqual(r_fail["pools"], [_pool(other_id, 40.0, None, "unknown")])

        failed_bucket = _snap([_bucket("account", "account", [_win(300, 5, resets_at=future_reset)])], status="unavailable")
        r_fail_b = reg.reading("claude", "acct-a", "m", failed_bucket, history=h, now=NOW)
        self.assertEqual(r_fail_b["pools"], [
            _pool(pool_id, None, None, "unknown", last_reset=past_reset),
            _pool(other_id, 40.0, None, "unknown"),
        ])

        stale_no_reset = _snap([_bucket("account", "account", [_win(300, 10, resets_at=None)])], observed_at=NOW - 1200)
        r_stale = reg.reading("claude", "acct-a", "m", stale_no_reset, history=h, now=NOW)
        self.assertEqual(r_stale["pools"], [_pool(pool_id, None, None, "unknown", last_reset=past_reset)])

    def test_spacing_replacement_preserves_known_future_reset(self):
        pool_id = "acct-a/account/300"
        t0 = NOW
        reset_at = t0 + 100.0
        h = reg.remember([], [_pool(pool_id, 95.0, None)], t0)
        h = reg.remember(h, [_pool(pool_id, 96.0, reset_at)], t0 + 10.0)
        h = reg.remember(h, [_pool(pool_id, 97.0, None)], t0 + 20.0)

        # Third reading replaced the second under 60s spacing but preserved resets_at.
        self.assertEqual(len(h), 2)
        self.assertEqual((h[0]["at"], h[0]["used"], h[0]["resets_at"]), (t0, 95.0, None))
        self.assertEqual((h[1]["at"], h[1]["used"], h[1]["resets_at"]), (t0 + 20.0, 97.0, reset_at))

        # Equal-timestamp replacement is rejected under monotonic observation order.
        h_same = reg.remember(h, [_pool(pool_id, 98.0, None)], t0 + 20.0)
        self.assertEqual(h_same, h)

        # Before reset_at, the lower bound and reset time are still active.
        failed_empty = _snap([], status="unavailable", observed_at=None)
        r_before = reg.reading("claude", "acct-a", "m", failed_empty, history=h, now=t0 + 50.0)
        self.assertEqual(r_before["pools"], [_pool(pool_id, 97.0, reset_at, "unknown")])

        # After reset_at (t0 + 101), neither the 95% nor the 97% pre-reset point survives.
        after = t0 + 101.0
        r_after_fail = reg.reading("claude", "acct-a", "m", failed_empty, history=h, now=after)
        self.assertEqual(r_after_fail["pools"], [])

        stale_no_reset = _snap([_bucket("account", "account", [_win(300, 10, resets_at=None)])], observed_at=t0 - 1200)
        r_after_stale = reg.reading("claude", "acct-a", "m", stale_no_reset, history=h, now=after)
        self.assertEqual(r_after_stale["pools"], [_pool(pool_id, None, None, "unknown", last_reset=reset_at)])

    def test_snapshot_reset_boundary_keeps_point_at_exact_reset_time(self):
        pool_id = "acct-a/account/300"
        past_reset = NOW - 600.0
        future_reset = NOW + 5 * HOUR

        h_before = [{"id": pool_id, "at": past_reset - 1.0, "used": 95.0, "resets_at": None}]
        h_exact = [{"id": pool_id, "at": past_reset, "used": 40.0, "resets_at": future_reset}]
        h_span = [
            {"id": pool_id, "at": past_reset - 300.0, "used": 5.0, "resets_at": None},
            {"id": pool_id, "at": past_reset, "used": 10.0, "resets_at": future_reset},
            {"id": pool_id, "at": past_reset + 300.0, "used": 20.0, "resets_at": future_reset},
        ]

        # Non-live snapshot reset branch: < resets_at dropped, == resets_at kept.
        non_live = _snap([_bucket("account", "account", [_win(300, 5, resets_at=past_reset)])],
                         status="unavailable", observed_at=None)
        self.assertEqual(
            reg.reading("claude", "acct-a", "m", non_live, history=h_before, now=NOW)["pools"],
            [_pool(pool_id, None, None, "unknown", last_reset=past_reset)],
        )
        self.assertEqual(
            reg.reading("claude", "acct-a", "m", non_live, history=h_exact, now=NOW)["pools"],
            [_pool(pool_id, 40.0, future_reset, "unknown", last_reset=past_reset)],
        )
        h_non_live_mix = [
            {"id": pool_id, "at": past_reset - 300.0, "used": 10.0, "resets_at": None},
            {"id": pool_id, "at": past_reset, "used": 25.0, "resets_at": None},
        ]
        self.assertEqual(
            reg.reading("claude", "acct-a", "m", non_live, history=h_non_live_mix, now=NOW)["pools"],
            [_pool(pool_id, 25.0, None, "unknown", last_reset=past_reset)],
        )

        # Live snapshot reset branch: < resets_at dropped, == resets_at kept for bound and projection.
        live_past = _snap([_bucket("account", "account", [_win(300, 99, resets_at=past_reset)])],
                          status="live", observed_at=NOW - 10.0)
        self.assertEqual(
            reg.reading("claude", "acct-a", "m", live_past, history=h_before, now=NOW)["pools"],
            [_pool(pool_id, None, None, "unknown", last_reset=past_reset, observed_at=NOW - 10.0)],
        )
        self.assertEqual(
            reg.reading("claude", "acct-a", "m", live_past, history=h_exact, now=NOW)["pools"],
            [_pool(pool_id, 40.0, future_reset, "unknown", last_reset=past_reset, observed_at=NOW - 10.0)],
        )
        p_proj = reg.reading("claude", "acct-a", "m", live_past, history=h_span, now=NOW)["pools"][0]
        self.assertEqual(p_proj["confidence"], "estimated")
        self.assertAlmostEqual(p_proj["used"], 30.0, places=6)
        self.assertEqual(p_proj["resets_at"], future_reset)

    def test_spacing_under_60s_keeps_first_and_latest_and_allows_rate(self):
        pool_id = "acct/main/300"
        reset = NOW + 5 * HOUR
        h = []
        # Poll every 15 seconds for 6 minutes (360s), burning 1% per minute (60%/hr).
        for step in range(25):
            t = NOW + step * 15
            used = 10.0 + (step * 15) / 60.0
            h = reg.remember(h, [_pool(pool_id, used, reset)], t)

        # Window's first point and latest reading are both kept; spacing prevented unbounded growth.
        self.assertEqual(h[0]["at"], NOW)
        self.assertEqual(h[-1]["at"], NOW + 360)
        self.assertEqual(h[-1]["used"], 16.0)
        self.assertLessEqual(len(h), 8)
        # Frequent polling never leaves rate permanently unknown.
        burn = reg.rate(h, pool_id, NOW + 360)
        self.assertIsNotNone(burn)
        self.assertAlmostEqual(burn, 60.0, places=6)

    def test_usage_drop_under_60s_never_hidden_by_replacement(self):
        pool_id = "acct/main/300"
        reset = NOW + 5 * HOUR
        # Sequence: t=0 used=10, t=20 used=60, t=40 used=25 (drop from 60 -> 25, still > 10!).
        # If spacing replaced (20, 60) before checking the drop, (0, 10) -> (40, 25) would hide the reset.
        h = reg.remember([], [_pool(pool_id, 10.0, reset)], NOW)
        h = reg.remember(h, [_pool(pool_id, 60.0, reset)], NOW + 20)
        h = reg.remember(h, [_pool(pool_id, 25.0, reset)], NOW + 40)
        self.assertEqual(len(h), 2)
        self.assertEqual((h[0]["at"], h[0]["used"]), (NOW + 40, 25.0))
        self.assertEqual(h[1], _cutoff(pool_id, NOW + 40))
        self.assertIsNone(reg.rate(h, pool_id, NOW + 40))

        # After 5 minutes in the new window, rate reflects only post-drop usage.
        h = reg.remember(h, [_pool(pool_id, 35.0, reset)], NOW + 340)
        self.assertAlmostEqual(reg.rate(h, pool_id, NOW + 340), 120.0, places=6)

        # Also test drop arriving < 60s after a well-established window.
        h2 = reg.remember([], [_pool(pool_id, 10.0, reset)], NOW)
        h2 = reg.remember(h2, [_pool(pool_id, 50.0, reset)], NOW + 600)
        h2 = reg.remember(h2, [_pool(pool_id, 5.0, reset)], NOW + 620)
        self.assertEqual(len(h2), 2)
        self.assertEqual((h2[0]["at"], h2[0]["used"]), (NOW + 620, 5.0))
        self.assertEqual(h2[1], _cutoff(pool_id, NOW + 620))
        self.assertIsNone(reg.rate(h2, pool_id, NOW + 620))

    def test_cap_at_128_points_per_pool(self):
        p1, p2 = "acct/a/300", "acct/b/300"
        reset = NOW + 24 * HOUR
        h = []
        for i in range(150):
            t = NOW + i * 120
            used = min(99.0, i * 0.5)
            h = reg.remember(h, [_pool(p1, used, reset), _pool(p2, used, reset)], t)
        p1_pts = [pt for pt in h if pt["id"] == p1]
        p2_pts = [pt for pt in h if pt["id"] == p2]
        self.assertEqual(len(p1_pts), 128)
        self.assertEqual(len(p2_pts), 128)
        self.assertEqual(p1_pts[-1]["at"], NOW + 149 * 120)
        self.assertEqual(p1_pts[0]["at"], NOW + 22 * 120)

    def test_cap_at_128_preserves_known_future_reset(self):
        pool_id = "acct-a/account/300"
        t0 = NOW
        reset_at = t0 + 10000.0
        h = reg.remember([], [_pool(pool_id, 95.0, reset_at)], t0)
        for step in range(1, 129):
            h = reg.remember(h, [_pool(pool_id, 95.0, None)], t0 + step * 60.0)

        self.assertEqual(len(h), reg.MAX_POINTS_PER_POOL)
        self.assertEqual(h[0]["at"], t0 + 60.0)
        self.assertEqual(h[-1]["at"], t0 + 128 * 60.0)
        self.assertEqual(h[-1]["resets_at"], reset_at)

        failed_empty = _snap([], status="unavailable", observed_at=None)
        # Before the reset, the 95% bound and reset time are still preserved and block eligibility.
        r_before = reg.reading("claude", "acct-a", "m", failed_empty, history=h, now=reset_at - 1.0)
        self.assertEqual(r_before["pools"], [_pool(pool_id, 95.0, reset_at, "unknown")])
        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["claude", "codex"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        healthy_codex = reg.reading(
            "codex", "acct-codex", "gpt-5",
            _snap([_bucket("account", "account", [_win(300, 10, resets_at=reset_at + HOUR)])],
                  observed_at=reset_at - 10.0),
            now=reset_at - 1.0,
        )
        rows = council_session.assess(session, {"claude": r_before, "codex": healthy_codex}, reset_at - 1.0)
        self.assertFalse(rows["claude"]["eligible"])
        self.assertEqual((rows["claude"]["kind"], rows["claude"]["used"], rows["claude"]["recovers_at"]),
                         ("quota", 95.0, reset_at))

        # At the exact reset boundary and after (t0 + 10001), no pre-reset usage survives.
        for check_now in (reset_at, reset_at + 1.0):
            r_fail = reg.reading("claude", "acct-a", "m", failed_empty, history=h, now=check_now)
            self.assertEqual(r_fail["pools"], [], check_now)
            stale_no_reset = _snap(
                [_bucket("account", "account", [_win(300, 10, resets_at=None)])],
                observed_at=t0 + 128 * 60.0,
            )
            r_stale = reg.reading("claude", "acct-a", "m", stale_no_reset, history=h, now=check_now)
            self.assertEqual(r_stale["pools"], [_pool(pool_id, None, None, "unknown", last_reset=reset_at)], check_now)
            self.assertEqual(reg.remember(h, [], check_now), [_cutoff(pool_id, reset_at)], check_now)

        # Raw untrimmed history (>128 points) with reset only on point 0 also honors reset before/after.
        raw_over_cap = [{"id": pool_id, "at": t0, "used": 95.0, "resets_at": reset_at}] + [
            {"id": pool_id, "at": t0 + step * 60.0, "used": 95.0, "resets_at": None}
            for step in range(1, 135)
        ]
        self.assertEqual(
            reg.reading("claude", "acct-a", "m", failed_empty, history=raw_over_cap, now=reset_at - 1.0)["pools"],
            [_pool(pool_id, 95.0, reset_at, "unknown")],
        )
        self.assertEqual(
            reg.reading("claude", "acct-a", "m", failed_empty, history=raw_over_cap, now=reset_at + 1.0)["pools"],
            [],
        )

    def test_duplicate_windows_apply_unified_reset_cutoff_in_both_orders(self):
        pool_id = "acct-a/account/300"
        t0 = NOW
        reset_at = t0 + 100.0
        now = t0 + 101.0
        future_reset = t0 + 5 * HOUR
        h_pre = [{"id": pool_id, "at": t0 + 10.0, "used": 95.0, "resets_at": None}]

        # Exact round-4 example: history 95% at t=10 without reset; at t=101 two 300-min windows,
        # one with resets_at=100 and one without, in both orders, for failed and live snapshots.
        w_past_none = _win(300, None, resets_at=reset_at)
        w_none_none = _win(300, None, resets_at=None)
        w_past_val = _win(300, 95, resets_at=reset_at)
        w_none_val = _win(300, 95, resets_at=None)
        w_future_val = _win(300, 95, resets_at=future_reset)

        for pair in ([w_past_val, w_none_val], [w_none_val, w_past_val]):
            for buckets in ([_bucket("account", "account", pair)],
                            [_bucket("account", "account", [pair[0]]), _bucket("account", "account", [pair[1]])]):
                failed = _snap(buckets, status="unavailable", observed_at=None)
                r_fail = reg.reading("claude", "acct-a", "m", failed, history=h_pre, now=now)
                self.assertEqual(r_fail["pools"], [_pool(pool_id, None, None, "unknown", last_reset=reset_at)])

            live_pre = _snap([_bucket("account", "account", pair)], status="live", observed_at=t0 + 95.0)
            r_live = reg.reading("claude", "acct-a", "m", live_pre, history=h_pre, now=now)
            self.assertEqual(r_live["pools"], [_pool(pool_id, None, None, "unknown", last_reset=reset_at, observed_at=t0 + 95.0)])

        for pair in ([w_past_none, w_none_none], [w_none_none, w_past_none]):
            live_after = _snap([_bucket("account", "account", pair)], status="live", observed_at=now)
            r_after = reg.reading("claude", "acct-a", "m", live_after, history=h_pre, now=now)
            self.assertEqual(r_after["pools"], [_pool(pool_id, None, None, "unknown", last_reset=reset_at, observed_at=now)])

        for pair in ([w_past_val, w_future_val], [w_future_val, w_past_val]):
            stale_mix = _snap([_bucket("account", "account", pair)], status="live", observed_at=t0 + 95.0)
            r_mix = reg.reading("claude", "acct-a", "m", stale_mix, history=h_pre, now=now)
            self.assertEqual(r_mix["pools"], [_pool(pool_id, None, None, "unknown", last_reset=reset_at, observed_at=t0 + 95.0)])

        # Cutoff boundary with duplicate windows and remember(): < cutoff dropped, == cutoff kept.
        h_boundary = [
            {"id": pool_id, "at": reset_at - 1.0, "used": 95.0, "resets_at": None},
            {"id": pool_id, "at": reset_at, "used": 30.0, "resets_at": future_reset},
        ]
        for pair in ([w_past_none, w_none_none], [w_none_none, w_past_none]):
            for status, obs in (("unavailable", None), ("live", now)):
                snap = _snap([_bucket("account", "account", pair)], status=status, observed_at=obs)
                r_b = reg.reading("claude", "acct-a", "m", snap, history=h_boundary, now=now)
                self.assertEqual(
                    r_b["pools"],
                    [_pool(pool_id, 30.0, future_reset, "unknown", last_reset=reset_at,
                           observed_at=now if status == "live" else None)],
                    (status, pair),
                )

        self.assertEqual(reg.remember(h_pre, [_pool(pool_id, 95.0, reset_at, "measured")], now),
                         [_cutoff(pool_id, reset_at)])
        kept_b = reg.remember(h_boundary, [_pool(pool_id, 95.0, reset_at, "measured")], now)
        self.assertEqual(kept_b, [h_boundary[1], _cutoff(pool_id, reset_at)])

    def test_elapsed_reset_propagates_through_last_reset_to_remember(self):
        pool_id = "acct-a/account/300"
        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["claude", "codex"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        h_pre = [{"id": pool_id, "at": 10.0, "used": 95.0, "resets_at": None}]
        healthy_codex = reg.reading(
            "codex", "acct-codex", "gpt-5",
            _snap([_bucket("account", "account", [_win(300, 10, resets_at=5000.0)])], observed_at=100.0),
            now=102.0,
        )
        failed_empty = _snap([], status="unavailable", observed_at=None)
        failed_no_reset = _snap(
            [_bucket("account", "account", [_win(300, 95, resets_at=None)])],
            status="unavailable",
            observed_at=None,
        )

        # Round-5 example 1: history 95% at t=10 with no reset; at t=101 snapshot reports resets_at=100.
        # Full cycle reading -> remember -> failed reading at t=102 must drop the pre-reset 95% point
        # for both failed snapshots and live snapshots observed before the reset (t=90).
        cases = (
            ("failed_used", _snap([_bucket("account", "account", [_win(300, 95, resets_at=100.0)])],
                                  status="unavailable", observed_at=None)),
            ("failed_none", _snap([_bucket("account", "account", [_win(300, None, resets_at=100.0)])],
                                  status="unavailable", observed_at=None)),
            ("live_pre_90", _snap([_bucket("account", "account", [_win(300, 95, resets_at=100.0)])],
                                  status="live", observed_at=90.0)),
            ("live_pre_90_exhausted", _snap(
                [_bucket("account", "account", [_win(300, 95, resets_at=100.0, exhausted=True)])],
                status="live", observed_at=90.0)),
            ("live_pre_90_dup", _snap(
                [_bucket("account", "account", [_win(300, 95, resets_at=None), _win(300, 95, resets_at=100.0)])],
                status="live", observed_at=90.0)),
        )
        for label, snap_101 in cases:
            r_101 = reg.reading("claude", "acct-a", "m", snap_101, history=h_pre, now=101.0)
            obs_101 = snap_101["observed_at"]
            self.assertEqual(r_101["pools"], [_pool(pool_id, None, None, "unknown", last_reset=100.0, observed_at=obs_101)], label)
            h_101 = reg.remember(h_pre, r_101, 101.0)
            self.assertEqual(h_101, [_cutoff(pool_id, 100.0)], label)

            r_102_empty = reg.reading("claude", "acct-a", "m", failed_empty, history=h_101, now=102.0)
            self.assertEqual(r_102_empty["pools"], [], label)
            r_102_bucket = reg.reading("claude", "acct-a", "m", failed_no_reset, history=h_101, now=102.0)
            self.assertEqual(r_102_bucket["pools"], [_pool(pool_id, None, None, "unknown", last_reset=100.0)], label)

            rows = council_session.assess(session, {"claude": r_102_empty, "codex": healthy_codex}, 102.0)
            self.assertTrue(rows["claude"]["eligible"], label)
            self.assertIsNone(rows["claude"]["used"], label)

        # Boundary: point taken strictly after last_reset is kept; points at or before watermark are rejected.
        h_boundary = [
            {"id": pool_id, "at": 99.0, "used": 95.0, "resets_at": None},
            {"id": pool_id, "at": 100.0, "used": 25.0, "resets_at": 5000.0},
        ]
        kept_at_100 = reg.remember(h_boundary, [_pool(pool_id, None, None, "unknown", last_reset=100.0)], 101.0)
        self.assertEqual(kept_at_100, [h_boundary[1], _cutoff(pool_id, 100.0)])
        kept_after_100 = reg.remember(h_boundary, [_pool(pool_id, 30.0, 5000.0, "measured", observed_at=101.0)], 101.0)
        self.assertEqual(kept_after_100, [h_boundary[1], {"id": pool_id, "at": 101.0, "used": 30.0, "resets_at": 5000.0}])

        # Only finite, non-negative, elapsed last_reset values count as reset evidence in remember().
        for bad_last_reset in (102.0, -1.0, float("nan"), float("inf"), float("-inf"), True, False, "100", [100], {"t": 100}):
            kept = reg.remember(h_pre, [_pool(pool_id, None, None, "unknown", last_reset=bad_last_reset)], 101.0)
            self.assertEqual([(pt["at"], pt["used"]) for pt in kept], [(10.0, 95.0)], repr(bad_last_reset))

    def test_future_reset_move_does_not_drop_lower_bound(self):
        pool_id = "acct-a/account/300"
        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["claude", "codex"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        h = [{"id": pool_id, "at": 1900.0, "used": 95.0, "resets_at": 5000.0}]
        healthy_codex = reg.reading(
            "codex", "acct-codex", "gpt-5",
            _snap([_bucket("account", "account", [_win(300, 10, resets_at=6000.0)])], observed_at=1990.0),
            now=2000.0,
        )

        # Round-5 example 2: at t=2000, history 95% at t=1900 with resets_at=5000, and a live snapshot
        # observed at t=500 with 20% and resets_at=5100. Neither reset passed and snapshot is older.
        stale_moved = _snap(
            [_bucket("account", "account", [_win(300, 20, resets_at=5100.0)])],
            status="live",
            observed_at=500.0,
        )
        r_stale = reg.reading("claude", "acct-a", "m", stale_moved, history=h, now=2000.0)
        self.assertEqual(r_stale["pools"], [_pool(pool_id, 95.0, 5000.0, "unknown", last_reset=None)])
        rows_stale = council_session.assess(session, {"claude": r_stale, "codex": healthy_codex}, 2000.0)
        self.assertFalse(rows_stale["claude"]["eligible"])
        self.assertEqual((rows_stale["claude"]["kind"], rows_stale["claude"]["used"], rows_stale["claude"]["recovers_at"]),
                         ("quota", 95.0, 5000.0))

        # A fresh live snapshot observed BEFORE the history point (t=1500 < t=1900) also must not drop 95%.
        fresh_older = _snap(
            [_bucket("account", "account", [_win(300, 20, resets_at=5100.0)])],
            status="live",
            observed_at=1500.0,
        )
        r_fresh_older = reg.reading("claude", "acct-a", "m", fresh_older, history=h, now=2000.0)
        self.assertEqual(r_fresh_older["pools"], [_pool(pool_id, 95.0, 5000.0, "unknown", last_reset=None)])
        rows_fresh_older = council_session.assess(session, {"claude": r_fresh_older, "codex": healthy_codex}, 2000.0)
        self.assertFalse(rows_fresh_older["claude"]["eligible"])

        # A lower measurement observed STRICTLY AFTER the point (t=1950 > t=1900) drops the older bound
        # for both fresh and stale live readings, unless the snapshot is malformed.
        after_drop = _snap(
            [_bucket("account", "account", [_win(300, 20, resets_at=5100.0)])],
            status="live",
            observed_at=1950.0,
        )
        r_fresh_after = reg.reading("claude", "acct-a", "m", after_drop, history=h, now=2000.0)
        self.assertEqual(r_fresh_after["pools"], [_pool(pool_id, 20.0, 5100.0, "measured", observed_at=1950.0)])
        rows_after = council_session.assess(session, {"claude": r_fresh_after, "codex": healthy_codex}, 2000.0)
        self.assertTrue(rows_after["claude"]["eligible"])

        r_stale_after = reg.reading("claude", "acct-a", "m", after_drop, history=h, now=3500.0)
        self.assertEqual(r_stale_after["pools"], [_pool(pool_id, 20.0, 5100.0, "unknown", last_reset=1950.0, observed_at=1950.0)])

        after_drop_bad_ex = _snap(
            [_bucket("account", "account", [_win(300, 20, resets_at=5100.0, exhausted="yes")])],
            status="live",
            observed_at=1950.0,
        )
        r_bad_after = reg.reading("claude", "acct-a", "m", after_drop_bad_ex, history=h, now=3500.0)
        self.assertEqual(r_bad_after["pools"], [_pool(pool_id, 95.0, 5000.0, "unknown", last_reset=None, observed_at=1950.0, observed_resets_at=5100.0, can_reset=False)])

        # Older stale high snapshot (t=500, 95%) is superseded by a newer lower history point (t=1200, 10%).
        h_post_drop = [
            {"id": pool_id, "at": 1200.0, "used": 10.0, "resets_at": 5100.0},
            {"id": pool_id, "at": 1800.0, "used": 20.0, "resets_at": 5100.0},
        ]
        old_high_snap = _snap(
            [_bucket("account", "account", [_win(300, 95, resets_at=5000.0)])],
            status="live",
            observed_at=500.0,
        )
        r_superseded = reg.reading("claude", "acct-a", "m", old_high_snap, history=h_post_drop, now=3000.0)
        self.assertEqual(r_superseded["pools"][0]["confidence"], "estimated")
        self.assertAlmostEqual(r_superseded["pools"][0]["used"], 40.0, places=6)

        # Moving future resets_at by several minutes in remember() does not trigger _is_reset or break rate().
        h_move = reg.remember([], [_pool(pool_id, 20.0, 5000.0)], 1000.0)
        h_move = reg.remember(h_move, [_pool(pool_id, 30.0, 5240.0)], 1600.0)  # +4 minutes
        self.assertEqual(len(h_move), 2)
        self.assertAlmostEqual(reg.rate(h_move, pool_id, 1600.0), 60.0, places=6)

        # Same-timestamp lower reading in remember() does not drop the higher lower bound.
        h_same = reg.remember([], [_pool(pool_id, 95.0, 5000.0)], 1900.0)
        h_same = reg.remember(h_same, [_pool(pool_id, 20.0, 5100.0)], 1900.0)
        self.assertEqual([(pt["at"], pt["used"], pt["resets_at"]) for pt in h_same], [(1900.0, 95.0, 5000.0)])

    def test_stale_usage_drop_propagates_through_last_reset_to_remember(self):
        pool_id = "acct-a/account/300"
        other = {"id": "acct-a/other/10080", "at": 1900.0, "used": 40.0, "resets_at": None}
        h = [{"id": pool_id, "at": 1900.0, "used": 95.0, "resets_at": 5000.0}]
        failed_empty = _snap([], status="unavailable", observed_at=None)
        failed_bucket = _snap([_bucket("account", "account", [_win(300, 95, resets_at=None)])],
                              status="unavailable", observed_at=None)

        def read(snap, history, now):
            return reg.reading("claude", "acct-a", "m", snap, history=history, now=now)

        def live(windows, observed_at):
            return _snap([_bucket("account", "account", windows)], observed_at=observed_at)

        # A stale 20% observed strictly after the 95% point proves a drop. The cycle forgets the 95% point
        # without storing the unknown-confidence 20%, and leaves other pools alone.
        w_drop = _win(300, 20, resets_at=5100.0)
        r_drop = read(live([w_drop], 1950.0), h + [other], 3500.0)
        self.assertEqual(r_drop["pools"], [_pool(pool_id, 20.0, 5100.0, "unknown", last_reset=1950.0, observed_at=1950.0)])
        h_drop = reg.remember(h + [other], r_drop, 3500.0)
        self.assertEqual(h_drop, [
            other,
            {"id": pool_id, "at": 1950.0, "bound": 20.0, "resets_at": 5100.0},
            _cutoff(pool_id, 1950.0),
        ])
        self.assertEqual(read(failed_empty, h_drop, 3501.0)["pools"], [
            _pool(other["id"], 40.0, None, "unknown"),
            _pool(pool_id, 20.0, 5100.0, "unknown", last_reset=1950.0),
        ])
        self.assertEqual(read(failed_bucket, h_drop, 3501.0)["pools"], [
            _pool(pool_id, 20.0, 5100.0, "unknown", last_reset=1950.0),
            _pool(other["id"], 40.0, None, "unknown"),
        ])

        # A point taken at the drop cutoff is kept; equal-time r_drop is rejected by the watermark.
        at_cutoff = {"id": pool_id, "at": 1950.0, "used": 21.0, "resets_at": 5100.0}
        self.assertEqual(reg.remember(h + [at_cutoff], r_drop, 3500.0), [at_cutoff])

        # Observed at or before the latest history point: no drop, so 95% survives the full cycle.
        for obs in (1900.0, 1850.0):
            r_same = read(live([w_drop], obs), h, 3500.0)
            self.assertEqual(r_same["pools"], [_pool(pool_id, 95.0, 5000.0, "unknown")], obs)
            h_same = reg.remember(h, r_same, 3500.0)
            self.assertEqual(h_same, h, obs)
            self.assertEqual(read(failed_empty, h_same, 3501.0)["pools"],
                             [_pool(pool_id, 95.0, 5000.0, "unknown")], obs)

        # Duplicate windows, both orders: a losing window's drop never prunes the history.
        for w_winner, used, resets_at in (
            (_win(300, 20, resets_at=5100.0, exhausted="yes"), 95.0, 5000.0),
            (_win(300, 97, resets_at=5100.0), 97.0, 5100.0),
            (_win(300, 20, resets_at=5100.0, exhausted=True), 100.0, 5100.0),
        ):
            for pair in ([w_drop, w_winner], [w_winner, w_drop]):
                r_dup = read(live(pair, 1950.0), h, 3500.0)
                ob_rst = 5100.0 if resets_at == 5000.0 else None
                cr_expected = False if ob_rst == 5100.0 or used == 100.0 else None
                self.assertEqual(r_dup["pools"], [_pool(pool_id, used, resets_at, "unknown", observed_at=1950.0, observed_resets_at=ob_rst, can_reset=cr_expected)], pair)
                h_dup = reg.remember(h, r_dup, 3500.0)
                expected_dup = list(h)
                if used is not None:
                    expected_dup.append({"id": pool_id, "at": 1950.0, "bound": used, "resets_at": ob_rst or resets_at})
                self.assertEqual(h_dup, expected_dup, pair)
                self.assertEqual(read(failed_empty, h_dup, 3501.0)["pools"],
                                 [_pool(pool_id, used, 5000.0, "unknown")], pair)

        # The winning drop cutoff replaces an earlier elapsed reset named by a losing duplicate.
        w_past = _win(300, 99, resets_at=1000.0)
        for pair in ([w_drop, w_past], [w_past, w_drop]):
            r_past = read(live(pair, 1950.0), h, 3500.0)
            self.assertEqual(r_past["pools"], [_pool(pool_id, 20.0, 5100.0, "unknown", last_reset=1950.0, observed_at=1950.0)], pair)
            self.assertEqual(reg.remember(h, r_past, 3500.0), [
                {"id": pool_id, "at": 1950.0, "bound": 20.0, "resets_at": 5100.0},
                _cutoff(pool_id, 1950.0),
            ], pair)

        # A fresh exhausted window still beats a fresh lower one, and is appended after the kept 95% point.
        w_exhausted = _win(300, 20, resets_at=5100.0, exhausted=True)
        for pair in ([w_drop, w_exhausted], [w_exhausted, w_drop]):
            r_fresh = read(live(pair, 1950.0), h, 2000.0)
            self.assertEqual(r_fresh["pools"], [_pool(pool_id, 100.0, 5100.0, "measured", observed_at=1950.0)], pair)
            self.assertEqual(reg.remember(h, r_fresh, 2000.0),
                             h + [{"id": pool_id, "at": 1950.0, "used": 100.0, "resets_at": 5100.0}], pair)

    def test_future_observation_is_never_fresh_and_keeps_lower_bound(self):
        pool_id = "acct-a/account/300"
        now = 2000.0
        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["claude", "codex"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        h = [{"id": pool_id, "at": 1900.0, "used": 95.0, "resets_at": 5000.0}]
        kept = [_pool(pool_id, 95.0, 5000.0, "unknown")]
        healthy_codex = reg.reading(
            "codex", "acct-codex", "gpt-5",
            _snap([_bucket("account", "account", [_win(300, 10, resets_at=6000.0)])], observed_at=1990.0),
            now=now,
        )
        failed_empty = _snap([], status="unavailable", observed_at=None)

        def live_20(observed_at):
            return _snap([_bucket("account", "account", [_win(300, 20, resets_at=5100.0)])], observed_at=observed_at)

        # A live 20% observed after now, but within the freshness interval, is neither measured nor proof of a
        # drop: 95% survives reading -> assess -> remember -> failed reading once the clock has passed it.
        for ahead in (0.5, 300.0, reg.FRESH_SECONDS):
            r_future = reg.reading("claude", "acct-a", "m", live_20(now + ahead), history=h, now=now)
            self.assertEqual(r_future["pools"], kept, ahead)
            h_next = reg.remember(h, r_future, now)
            self.assertEqual(h_next, h, ahead)

            later = now + ahead + 1.0
            r_failed = reg.reading("claude", "acct-a", "m", failed_empty, history=h_next, now=later)
            self.assertEqual(r_failed["pools"], kept, ahead)

            for r, at in ((r_future, now), (r_failed, later)):
                rows = council_session.assess(session, {"claude": r, "codex": healthy_codex}, at)
                self.assertFalse(rows["claude"]["eligible"], (ahead, at))
                self.assertEqual((rows["claude"]["kind"], rows["claude"]["used"], rows["claude"]["recovers_at"]),
                                 ("quota", 95.0, 5000.0), (ahead, at))
                self.assertEqual(council_session.select(session, rows), "codex", (ahead, at))

        # Without history a future observation leaves the use unknown, and remember() stores nothing.
        r_bare = reg.reading("claude", "acct-a", "m", live_20(now + 300.0), now=now)
        self.assertEqual([(p["used"], p["confidence"]) for p in r_bare["pools"]], [(None, "unknown")])
        self.assertEqual(reg.remember([], r_bare, now), [])

        # Both ends of the interval are still fresh: observed exactly now and exactly FRESH_SECONDS ago.
        for age in (0.0, reg.FRESH_SECONDS):
            r_fresh = reg.reading("claude", "acct-a", "m", live_20(now), history=h, now=now + age)
            self.assertEqual(r_fresh["pools"], [_pool(pool_id, 20.0, 5100.0, "measured", observed_at=now)], age)

    def test_fresh_snapshot_older_than_lower_history_never_resurrects_old_usage(self):
        pool_id = "acct-a/account/300"
        now = 1600.0
        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["claude", "codex"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        low = {"id": pool_id, "at": 1500.0, "used": 20.0, "resets_at": 5000.0}
        h_raw = [{"id": pool_id, "at": 1000.0, "used": 95.0, "resets_at": 5000.0}, low]
        kept = [_pool(pool_id, 20.0, 5000.0, "unknown")]
        failed_empty = _snap([], status="unavailable", observed_at=None)

        def read(windows, observed_at, history):
            snap = _snap([_bucket("account", "account", windows)], observed_at=observed_at)
            return reg.reading("claude", "acct-a", "m", snap, history=history, now=now)

        healthy_codex = reg.reading(
            "codex", "acct-codex", "gpt-5",
            _snap([_bucket("account", "account", [_win(300, 10, resets_at=6000.0)])], observed_at=1590.0),
            now=now,
        )
        w_high = _win(300, 95, resets_at=5000.0)
        w_exhausted = _win(300, 95, resets_at=5000.0, exhausted=True)
        w_blank = {"duration_minutes": 300}

        # Observed at t=1200, before the 20% point at t=1500, and still fresh at t=1600: neither its usage nor
        # its exhausted flag may return, with or without the pre-drop point still in the history.
        for windows in (
            [w_high],
            [w_exhausted],
            [{"duration_minutes": 300, "exhausted": True}],
            [_win(300, 105, resets_at=5000.0)],
            [w_exhausted, w_blank],
            [w_blank, w_exhausted],
            [w_high, w_exhausted],
        ):
            for history in (h_raw, [low]):
                r = read(windows, 1200.0, history)
                self.assertEqual(r["pools"], [_pool(pool_id, 20.0, 5000.0, "unknown")], windows)
                rows = council_session.assess(session, {"claude": r, "codex": healthy_codex}, now)
                self.assertTrue(rows["claude"]["eligible"], windows)

                h_next = reg.remember(history, r, now)
                self.assertEqual(h_next, [low], windows)
                r_failed = reg.reading("claude", "acct-a", "m", failed_empty, history=h_next, now=now + 1.0)
                self.assertEqual(r_failed["pools"], kept, windows)

        # Under monotonic order, observations at or before the watermark (1500.0) are rejected;
        # strictly newer observations (1550.0) are measured, remembered and recovered by a failed probe.
        for window, used in ((w_high, 95.0), (w_exhausted, 100.0)):
            r_eq = read([window], 1500.0, h_raw)
            self.assertEqual(r_eq["pools"], [_pool(pool_id, 20.0, 5000.0, "unknown")], used)
            r = read([window], 1550.0, h_raw)
            self.assertEqual(r["pools"], [_pool(pool_id, used, 5000.0, "measured", observed_at=1550.0)], used)
            h_next = reg.remember(h_raw, r, now)
            point = {"id": pool_id, "at": 1550.0, "used": used, "resets_at": 5000.0}
            self.assertEqual(h_next, [low, point], used)
            r_failed = reg.reading("claude", "acct-a", "m", failed_empty, history=h_next, now=now + 1.0)
            self.assertEqual(r_failed["pools"], [_pool(pool_id, used, 5000.0, "unknown")], used)

        # A superseded duplicate has no usable usage: its projection from history (22%) never overrides the
        # measured 20% of a duplicate that agrees with the newer point, in either order.
        h_rising = [{"id": pool_id, "at": 1000.0, "used": 10.0, "resets_at": 5000.0}, low]
        w_agrees = _win(300, 20, resets_at=5100.0)
        for w_old in (w_high, w_exhausted):
            for pair in ([w_old, w_agrees], [w_agrees, w_old]):
                r = read(pair, 1200.0, h_rising)
                self.assertEqual(r["pools"], [_pool(pool_id, 22.0, 5000.0, "estimated")], pair)

    def test_delayed_observation_never_supersedes_newer_exhausted_one(self):
        pool_id = "acct-a/account/300"
        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["claude", "codex"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        failed_empty = _snap([], status="unavailable", observed_at=None)

        def read(window, observed_at, history, now):
            snap = _snap([_bucket("account", "account", [window])], observed_at=observed_at)
            return reg.reading("claude", "acct-a", "m", snap, history=history, now=now)

        healthy_codex = reg.reading(
            "codex", "acct-codex", "gpt-5",
            _snap([_bucket("account", "account", [_win(300, 10, resets_at=6000.0)])], observed_at=1590.0),
            now=1600.0,
        )

        # 20% observed at t=1000 but remembered at t=1500 is stored at t=1000, however often it is remembered.
        w_low = _win(300, 20, resets_at=5000.0)
        low = {"id": pool_id, "at": 1000.0, "used": 20.0, "resets_at": 5000.0}
        r_low = read(w_low, 1000.0, (), 1500.0)
        self.assertEqual(r_low["pools"], [_pool(pool_id, 20.0, 5000.0, "measured", observed_at=1000.0)])
        h_low = reg.remember([], r_low, 1500.0)
        self.assertEqual(h_low, [low])
        self.assertEqual(reg.remember(h_low, read(w_low, 1000.0, h_low, 1550.0), 1550.0), [low])

        # The exhausted window observed at t=1400 is newer, so at t=1600 it is measured, remembered at its own
        # time, and still blocks the member after a failed probe.
        for window in (
            _win(300, 20, resets_at=5000.0, exhausted=True),
            _win(300, 100, resets_at=5000.0),
            _win(300, 105, resets_at=5000.0),
        ):
            r_spent = read(window, 1400.0, h_low, 1600.0)
            self.assertEqual(r_spent["pools"], [_pool(pool_id, 100.0, 5000.0, "measured", observed_at=1400.0)], window)
            h_spent = reg.remember(h_low, r_spent, 1600.0)
            self.assertEqual(h_spent, [low, {"id": pool_id, "at": 1400.0, "used": 100.0, "resets_at": 5000.0}], window)
            r_failed = reg.reading("claude", "acct-a", "m", failed_empty, history=h_spent, now=1601.0)
            self.assertEqual(r_failed["pools"], [_pool(pool_id, 100.0, 5000.0, "unknown")], window)

            for r, at in ((r_spent, 1600.0), (r_failed, 1601.0)):
                rows = council_session.assess(session, {"claude": r, "codex": healthy_codex}, at)
                self.assertFalse(rows["claude"]["eligible"], (window, at))
                self.assertEqual((rows["claude"]["kind"], rows["claude"]["used"], rows["claude"]["recovers_at"]),
                                 ("quota", 100.0, 5000.0), (window, at))
                self.assertEqual(council_session.select(session, rows), "codex", (window, at))

            # Remembering the older 20% again, after the exhausted one, is not a drop.
            self.assertEqual(reg.remember(h_spent, r_low, 1602.0), h_spent, window)

    def test_remember_without_usable_observed_at_falls_back_to_now(self):
        pool_id = "acct-a/account/300"
        expected = [{"id": pool_id, "at": 1500.0, "used": 20.0, "resets_at": 5000.0}]
        plain = {"id": pool_id, "used": 20.0, "resets_at": 5000.0, "confidence": "measured"}
        self.assertEqual(reg.remember([], [plain], 1500.0), expected)
        for bad in (None, float("nan"), float("inf"), 10 ** 400, True, False, "1000", [1000.0], -1.0):
            self.assertEqual(reg.remember([], [dict(plain, observed_at=bad)], 1500.0), expected, repr(bad))
        self.assertEqual(reg.remember([], [dict(plain, observed_at=1500.5)], 1500.0), [])
        for good in (0, 1000, 1500.0):
            h = reg.remember([], [dict(plain, observed_at=good)], 1500.0)
            self.assertEqual([pt["at"] for pt in h], [good], good)

    def test_remember_places_late_observations_by_observation_time(self):
        pool_id = "acct-a/account/300"
        reset = 9000.0

        def pt(at, used, resets_at=reset):
            return {"id": pool_id, "at": at, "used": used, "resets_at": resets_at}

        def seen(at, used, resets_at=reset, **extra):
            return _pool(pool_id, used, resets_at, observed_at=at, **extra)

        h = [pt(1000.0, 20.0), pt(2000.0, 40.0)]
        for label, late, expected in (
            ("older than watermark", seen(1500.0, 30.0), h),
            ("before first point", seen(980.0, 10.0), h),
            ("already known", seen(1000.0, 20.0), h),
            ("equal to watermark", seen(2000.0, 50.0), h),
            ("strictly newer", seen(2050.0, 50.0), [*h, pt(2050.0, 50.0)]),
            ("strictly newer drop", seen(2050.0, 10.0), [pt(2050.0, 10.0), _cutoff(pool_id, 2050.0)]),
        ):
            before = copy.deepcopy(h)
            h_next = reg.remember(h, [late], 2100.0)
            self.assertEqual(h_next, expected, label)
            self.assertEqual(h, before, label)
            self.assertEqual(reg.remember(h_next, [late], 2100.0), expected, label)  # no duplicate

        # Rejected older points leave the rate unchanged (20% over 1000 s -> 72%/hr).
        h_mid = reg.remember(h, [seen(1500.0, 30.0)], 2100.0)
        self.assertAlmostEqual(reg.rate(h_mid, pool_id, 2100.0), 72.0, places=6)

        # Monotonic spacing appends strictly newer points in chronological order.
        h_close = [pt(1000.0, 10.0, None), pt(1030.0, 20.0), pt(2000.0, 40.0, None)]
        self.assertEqual(reg.remember(h_close, [seen(2020.0, 45.0, None)], 2100.0),
                         [*h_close, pt(2020.0, 45.0, None)])

        # In chronological order, 1000.0 drops 800.0; in reverse order, 800.0 is rejected as older than 1000.0.
        pair = [seen(800.0, 95.0), seen(1000.0, 20.0)]
        self.assertEqual(reg.remember([], pair, 1100.0), [pt(1000.0, 20.0), _cutoff(pool_id, 1000.0)])
        self.assertEqual(reg.remember([], pair[::-1], 1100.0), [pt(1000.0, 20.0)])

        # An observation older than eight days is not stored.
        for age, kept in ((8 * DAY, 1), (8 * DAY + 1.0, 0)):
            self.assertEqual(len(reg.remember([], [seen(1000.0, 20.0, None)], 1000.0 + age)), kept, age)

    def test_remembered_cutoff_rejects_delayed_pre_reset_observations(self):
        pool_id = "acct-a/account/300"
        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["claude", "codex"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        cutoff = _cutoff(pool_id, 1000.0)
        unknown = [_pool(pool_id, None, None, "unknown", last_reset=1000.0)]
        failed_empty = _snap([], status="unavailable", observed_at=None)
        healthy_codex = reg.reading(
            "codex", "acct-codex", "gpt-5",
            _snap([_bucket("account", "account", [_win(300, 10, resets_at=6000.0)])], observed_at=1090.0),
            now=1100.0,
        )

        def snap(window, observed_at, status="live"):
            return _snap([_bucket("account", "account", [window])], status=status, observed_at=observed_at)

        def read(snapshot, history, now):
            return reg.reading("claude", "acct-a", "m", snapshot, history=history, now=now)

        # The reset at t=1000 is discovered at t=1010 and no measured point survives it, only the cutoff.
        w_reset = _win(300, 95, resets_at=1000.0)
        point = {"id": pool_id, "at": 900.0, "used": 95.0, "resets_at": None}
        for label, h, snap_1010 in (
            ("failed", [point], snap(w_reset, None, "unavailable")),
            ("live", [point], snap(w_reset, 990.0)),
            ("live without history", [], snap(w_reset, 990.0)),
            ("reset known from history", [dict(point, resets_at=1000.0)], failed_empty),
        ):
            r_1010 = read(snap_1010, h, 1010.0)
            expected_1010 = [] if snap_1010 is failed_empty else [_pool(pool_id, None, None, "unknown", last_reset=1000.0, observed_at=snap_1010["observed_at"])]
            self.assertEqual(r_1010["pools"], expected_1010, label)
            h_1010 = json.loads(json.dumps(reg.remember(h, r_1010, 1010.0), allow_nan=False))
            self.assertEqual(h_1010, [cutoff], label)

            # A delayed live snapshot observed before the reset is still fresh at t=1100, but its usage is gone.
            for window in (
                _win(300, 97, resets_at=None),
                _win(300, 97, resets_at=5000.0),
                _win(300, 97, resets_at=5000.0, exhausted=True),
                {"duration_minutes": 300, "exhausted": True},
            ):
                r_late = read(snap(window, 999.5), h_1010, 1100.0)
                self.assertEqual(r_late["pools"], [_pool(pool_id, None, None, "unknown", last_reset=1000.0)], (label, window))
                rows = council_session.assess(session, {"claude": r_late, "codex": healthy_codex}, 1100.0)
                self.assertTrue(rows["claude"]["eligible"], (label, window))
                self.assertIsNone(rows["claude"]["used"], (label, window))

                h_late = reg.remember(h_1010, r_late, 1100.0)
                self.assertEqual(h_late, [cutoff], (label, window))
                self.assertEqual(read(failed_empty, h_late, 1101.0)["pools"], [], (label, window))
                self.assertEqual(read(snap(window, None, "unavailable"), h_late, 1101.0)["pools"], unknown,
                                 (label, window))

            # remember() itself rejects measured readings at or before the cutoff, and accepts strictly newer ones.
            for observed_at, stored in ((999.5, 0), (1000.0, 0), (1001.0, 1)):
                late = _pool(pool_id, 97.0, 5000.0, observed_at=observed_at)
                self.assertEqual(len(reg.remember(h_1010, [late], 1100.0)), 1 + stored, (label, observed_at))

            # Observed at the cutoff: rejected in reading() and remember(), so assess() stays eligible.
            r_exact = read(snap(_win(300, 100, resets_at=5000.0), 1000.0), h_1010, 1100.0)
            self.assertEqual(r_exact["pools"], [_pool(pool_id, None, None, "unknown", last_reset=1000.0)], label)
            self.assertEqual(reg.remember(h_1010, r_exact, 1100.0), [cutoff], label)
            rows_exact = council_session.assess(session, {"claude": r_exact, "codex": healthy_codex}, 1100.0)
            self.assertTrue(rows_exact["claude"]["eligible"], label)

            # Strictly after the cutoff: measured, stored and recovered by a later failed probe.
            r_after = read(snap(_win(300, 95, resets_at=5000.0), 1001.0), h_1010, 1100.0)
            self.assertEqual(r_after["pools"],
                             [_pool(pool_id, 95.0, 5000.0, last_reset=1000.0, observed_at=1001.0)], label)
            h_after = reg.remember(h_1010, r_after, 1100.0)
            self.assertEqual(h_after, [{"id": pool_id, "at": 1001.0, "used": 95.0, "resets_at": 5000.0}, cutoff],
                             label)
            r_failed = read(failed_empty, h_after, 1101.0)
            self.assertEqual(r_failed["pools"], [_pool(pool_id, 95.0, 5000.0, "unknown", last_reset=1000.0)], label)
            for r, at in ((r_after, 1100.0), (r_failed, 1101.0)):
                rows = council_session.assess(session, {"claude": r, "codex": healthy_codex}, at)
                self.assertFalse(rows["claude"]["eligible"], (label, at))

    def test_remembered_cutoff_is_bounded_and_never_usage(self):
        pool_id = "acct-a/account/300"
        point = {"id": pool_id, "at": 900.0, "used": 95.0, "resets_at": None}

        # Repeated resets leave one entry holding the latest cutoff; an earlier one never lowers it.
        h = []
        for step in range(200):
            at = 1000.0 + step * 10.0
            h = reg.remember(h, [_pool(pool_id, None, None, "unknown", last_reset=at)], at + 5.0)
            self.assertEqual(h, [_cutoff(pool_id, at)], step)
        h = reg.remember(h, [_pool(pool_id, None, None, "unknown", last_reset=1000.0)], 3000.0)
        self.assertEqual(h, [_cutoff(pool_id, 2990.0)])
        self.assertEqual(reg.remember([_cutoff(pool_id, 1000.0), *h, _cutoff(pool_id, 2000.0)], [], 3000.0), h)

        # Kept for eight days, like the points.
        self.assertEqual(reg.remember(h, [], 2990.0 + 8 * DAY), h)
        self.assertEqual(reg.remember(h, [], 2990.0 + 8 * DAY + 1.0), [])

        # The entry is outside the cap of 128 points, survives beside them, and the argument is not mutated.
        full = [_cutoff(pool_id, 1000.0)] + [
            {"id": pool_id, "at": 1000.0 + step * 60.0, "used": 50.0, "resets_at": None} for step in range(130)
        ]
        before = copy.deepcopy(full)
        self.assertEqual(reg.remember(full, [], 9000.0), [*full[3:], full[0]])
        self.assertEqual(full, before)

        # History keyed by pool ID works too.
        self.assertEqual(reg.remember({pool_id: [point, {"last_reset": 1000.0}]}, [], 1100.0),
                         [_cutoff(pool_id, 1000.0)])

        # A malformed or future cutoff is ignored and not stored again: the 95% point stays.
        failed_empty = _snap([], status="unavailable", observed_at=None)
        for bad in (None, 1100.5, -1.0, float("nan"), float("inf"), 10 ** 400, True, False, "1000", [1000.0], {}):
            h_bad = [point, _cutoff(pool_id, bad)]
            r = reg.reading("claude", "acct-a", "m", failed_empty, history=h_bad, now=1100.0)
            self.assertEqual(r["pools"], [_pool(pool_id, 95.0, None, "unknown")], repr(bad))
            self.assertEqual(reg.remember(h_bad, r, 1100.0), [point], repr(bad))

        # The rate-limit pool never gets an entry.
        limited = "acct-a/rate-limit/0"
        self.assertEqual(reg.remember([_cutoff(limited, 1000.0)],
                                      [_pool(limited, 100.0, 1050.0, last_reset=1000.0)], 1100.0), [])

        # rate and exhausts_at ignore the entry itself and use only the points from the cutoff on.
        rising = [
            {"id": pool_id, "at": 1000.0, "used": 20.0, "resets_at": 9000.0},
            {"id": pool_id, "at": 1600.0, "used": 30.0, "resets_at": 9000.0},
        ]
        older = {"id": pool_id, "at": 400.0, "used": 5.0, "resets_at": None}
        for history in (rising, [*rising, _cutoff(pool_id, 1000.0)], [_cutoff(pool_id, 1000.0), older, *rising]):
            self.assertAlmostEqual(reg.rate(history, pool_id, 1600.0), 60.0, places=6)
            self.assertAlmostEqual(reg.exhausts_at(history, pool_id, 90, 1600.0), 5200.0, places=6)
        self.assertIsNone(reg.rate([_cutoff(pool_id, 1000.0)], pool_id, 1600.0))
        self.assertIsNone(reg.exhausts_at([_cutoff(pool_id, 1000.0)], pool_id, 0, 1600.0))

    def test_reread_of_latest_measured_point_preserves_confidence(self):
        pool_id = "acct-a/shared/300"
        reset = NOW + 5 * HOUR
        snap = _snap(
            [_bucket("shared", "group", [_win(300, 20, resets_at=reset)], models=["model-a", "model-b"])],
            observed_at=NOW - 10.0,
        )
        first = reg.reading("member-a", "acct-a", "model-a", snap, now=NOW)
        self.assertEqual(first["pools"], [_pool(pool_id, 20.0, reset, "measured", observed_at=NOW - 10.0)])
        history = json.loads(json.dumps(reg.remember([], first, NOW), allow_nan=False))

        same_member = reg.reading("member-a", "acct-a", "model-a", snap, history=history, now=NOW)
        self.assertEqual(same_member["pools"], [_pool(pool_id, 20.0, reset, "measured", observed_at=NOW - 10.0)])
        second_member = reg.reading("member-b", "acct-a", "model-b", snap, history=history, now=NOW)
        self.assertEqual(second_member["pools"], [_pool(pool_id, 20.0, reset, "measured", observed_at=NOW - 10.0)])
        self.assertEqual(reg.remember(history, same_member, NOW), history)

        # Exhausted windows also preserve measured confidence and their normalized 100% usage.
        exhausted_snap = _snap(
            [_bucket("shared", "group", [_win(300, 50, resets_at=reset, exhausted=True)],
                     models=["model-a", "model-b"])],
            observed_at=NOW - 5.0,
        )
        exhausted_first = reg.reading("member-a", "acct-a", "model-a", exhausted_snap, now=NOW)
        self.assertEqual(exhausted_first["pools"],
                         [_pool(pool_id, 100.0, reset, "measured", observed_at=NOW - 5.0)])
        exhausted_history = reg.remember([], exhausted_first, NOW)
        exhausted_again = reg.reading("member-a", "acct-a", "model-a", exhausted_snap,
                                      history=exhausted_history, now=NOW)
        self.assertEqual(exhausted_again["pools"],
                         [_pool(pool_id, 100.0, reset, "measured", observed_at=NOW - 5.0)])

    def test_reread_rejects_nonmatching_cutoff_and_stale_snapshots(self):
        pool_id = "acct-a/account/300"
        reset = NOW + 5 * HOUR
        obs = NOW - 10.0

        def snap(used, resets_at=reset, observed_at=obs):
            return _snap([_bucket("account", "account", [_win(300, used, resets_at=resets_at)])],
                         observed_at=observed_at)

        initial = reg.reading("claude", "acct-a", "m", snap(20), now=NOW)
        self.assertEqual(initial["pools"], [_pool(pool_id, 20.0, reset, "measured", observed_at=obs)])
        history = reg.remember([], initial, NOW)
        self.assertEqual(history, [{"id": pool_id, "at": obs, "used": 20.0, "resets_at": reset}])

        # Equal time with different usage does not become measured.
        diff_usage = reg.reading("claude", "acct-a", "m", snap(25), history=history, now=NOW)
        self.assertEqual(diff_usage["pools"], [_pool(pool_id, 20.0, reset, "unknown")])

        # Equal time with a different reset does not become measured.
        diff_reset = reg.reading("claude", "acct-a", "m", snap(20, resets_at=NOW + 6 * HOUR),
                                 history=history, now=NOW)
        self.assertEqual(diff_reset["pools"], [_pool(pool_id, 20.0, reset, "unknown")])

        # An older observation is rejected even when it matches an earlier stored point.
        later_point = {"id": pool_id, "at": obs + 60.0, "used": 30.0, "resets_at": reset}
        older = reg.reading("claude", "acct-a", "m", snap(20), history=[*history, later_point], now=NOW + 120.0)
        self.assertNotEqual(older["pools"][0]["confidence"], "measured")

        # An observation at the reset cutoff does not become measured even when it matches the latest point.
        h_drop = reg.remember(
            [], reg.reading("claude", "acct-a", "m", snap(95, observed_at=NOW - 100.0), now=NOW - 100.0),
            NOW - 100.0,
        )
        h_drop = reg.remember(
            h_drop, reg.reading("claude", "acct-a", "m", snap(20), history=h_drop, now=NOW), NOW
        )
        self.assertEqual(h_drop, [
            {"id": pool_id, "at": obs, "used": 20.0, "resets_at": reset},
            _cutoff(pool_id, obs),
        ])
        at_cutoff = reg.reading("claude", "acct-a", "m", snap(20), history=h_drop, now=NOW)
        self.assertEqual(at_cutoff["pools"], [_pool(pool_id, 20.0, reset, "unknown", last_reset=obs)])

        # Once the snapshot has become stale, exact match no longer preserves measured confidence.
        stale_now = obs + reg.FRESH_SECONDS + 1.0
        stale = reg.reading("claude", "acct-a", "m", snap(20), history=history, now=stale_now)
        self.assertEqual(stale["pools"], [_pool(pool_id, 20.0, reset, "unknown")])

        # A snapshot too old to measure before remember() is not measured after it either.
        old_obs = NOW - reg.FRESH_SECONDS - 1.0
        old_snap = snap(20, observed_at=old_obs)
        before = reg.reading("claude", "acct-a", "m", old_snap, now=NOW)
        self.assertNotEqual(before["pools"][0]["confidence"], "measured")
        old_history = reg.remember([], before, NOW)
        after = reg.reading("claude", "acct-a", "m", old_snap, history=old_history, now=NOW)
        self.assertNotEqual(after["pools"][0]["confidence"], "measured")

    def test_randomized_histories_reset_invariants(self):
        rng = random.Random(20261216)
        pool_id = "acct-a/account/300"
        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["claude", "codex"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }

        for trial in range(120):
            strategy = trial % 4
            t0 = NOW + trial * 100.0
            if strategy == 0:
                n_points = rng.randint(129, 155)
            elif strategy == 1:
                n_points = rng.randint(3, 145)
            else:
                n_points = rng.randint(1, 150)

            times: list[float] = [t0]
            for i in range(1, n_points):
                if strategy == 1 and i in (1, 2):
                    dt = rng.uniform(5.0, 20.0)
                elif rng.random() < 0.35:
                    dt = rng.uniform(0.0, 59.0)
                else:
                    dt = rng.uniform(60.0, 120.0)
                times.append(times[-1] + dt)

            last_t = times[-1]
            base_reset = last_t + rng.uniform(300.0, 700.0)

            curr = rng.uniform(40.0, 95.0)
            usages: list[float] = []
            for i in range(n_points):
                if i == n_points - 1:
                    curr = max(curr, rng.uniform(95.0, 100.0))
                else:
                    curr = min(100.0, curr + rng.uniform(0.0, (100.0 - curr) * 0.15))
                usages.append(round(curr, 4))
            max_used = max(usages)
            self.assertGreaterEqual(max_used, 95.0)

            reset_indices: set[int] = set()
            if strategy == 0:
                reset_indices = {0}
            elif strategy == 1:
                reset_indices = {1}
            elif strategy == 2:
                reset_indices = {i for i in range(n_points) if rng.random() < 0.15}
                reset_indices.add(rng.randrange(n_points))

            h: list[dict] = []
            for i in range(n_points):
                # Reset times move by up to +/- 3 minutes across observations.
                r_at = (base_reset + rng.uniform(-180.0, 180.0)) if i in reset_indices else None
                h = reg.remember(h, [_pool(pool_id, usages[i], r_at)], times[i])
                self.assertLessEqual(len(h), reg.MAX_POINTS_PER_POOL, trial)

            hist_resets = [pt["resets_at"] for pt in h if pt["resets_at"] is not None]
            if strategy != 3:
                self.assertTrue(hist_resets, trial)
            earliest_reset = min(hist_resets) if hist_resets else base_reset
            latest_reset = max(hist_resets) if hist_resets else base_reset

            # Before any reset has passed, known exhaustion is never lost (even when resets move by minutes).
            t_before = rng.uniform(last_t, earliest_reset - 1.0)
            moved_future_reset = latest_reset + rng.uniform(65.0, 240.0)
            failed_snaps = [
                _snap([], status="unavailable", observed_at=None),
                _snap([None], status="unavailable", observed_at=None),
                _snap([_bucket("account", "account", [{"duration_minutes": 10080}])],
                      status="unavailable", observed_at=None),
                _snap([_bucket("account", "account", [_win(300, 5, resets_at=moved_future_reset)])],
                      status="unavailable", observed_at=None),
            ]
            healthy_codex = reg.reading(
                "codex", "acct-codex", "gpt-5",
                _snap([_bucket("account", "account", [_win(300, 10, resets_at=moved_future_reset + HOUR)])],
                      observed_at=t_before - 5.0),
                now=t_before,
            )
            for snap in failed_snaps:
                r = reg.reading("claude", "acct-a", "m", snap, history=h, now=t_before)
                by_id = {p["id"]: p for p in r["pools"]}
                self.assertIn(pool_id, by_id, trial)
                self.assertGreaterEqual(by_id[pool_id]["used"], max_used, trial)
                self.assertEqual(by_id[pool_id]["confidence"], "unknown", trial)
                self.assertIsNone(by_id[pool_id]["last_reset"], trial)
                rows = council_session.assess(session, {"claude": r, "codex": healthy_codex}, t_before)
                self.assertFalse(rows["claude"]["eligible"], trial)

            for obs_before in (last_t - 1200.0, last_t - 10.0):
                low_moved = _snap(
                    [_bucket("account", "account", [_win(300, 10, resets_at=moved_future_reset)])],
                    status="live",
                    observed_at=obs_before,
                )
                r_pre = reg.reading("claude", "acct-a", "m", low_moved, history=h, now=t_before)
                self.assertGreaterEqual(r_pre["pools"][0]["used"], max_used, (trial, obs_before))
                self.assertIsNone(r_pre["pools"][0]["last_reset"], (trial, obs_before))
                rows_pre = council_session.assess(session, {"claude": r_pre, "codex": healthy_codex}, t_before)
                self.assertFalse(rows_pre["claude"]["eligible"], (trial, obs_before))

            # After a known reset has passed, no reading returns usage measured before it, including across
            # the full cycle reading -> remember -> failed reading with snapshots observed before the reset.
            snap_reset = base_reset + rng.uniform(-180.0, 180.0)
            effective_cutoff = max(latest_reset, snap_reset) if hist_resets else snap_reset
            t_after = effective_cutoff if (trial % 5 == 0) else (effective_cutoff + rng.uniform(0.5, 500.0))
            obs_pre_reset = min(earliest_reset, snap_reset) - rng.uniform(1.0, 30.0)

            if strategy != 3:
                self.assertEqual(reg.remember(h, [], t_after), [_cutoff(pool_id, latest_reset)], trial)
                self.assertIsNone(reg.rate(h, pool_id, t_after), trial)
                for snap in (
                    _snap([], status="unavailable", observed_at=None),
                    _snap([_bucket("account", "account", [_win(300, 5, resets_at=None)])],
                          status="unavailable", observed_at=None),
                    _snap([_bucket("account", "account", [_win(300, 99, resets_at=None)])],
                          status="live", observed_at=obs_pre_reset),
                    _snap([_bucket("account", "account", [_win(300, 99, resets_at=effective_cutoff + HOUR)])],
                          status="live", observed_at=t_after - 1200.0),
                ):
                    r_post = reg.reading("claude", "acct-a", "m", snap, history=h, now=t_after)
                    for p in r_post["pools"]:
                        self.assertIsNone(p["used"], (trial, snap["status"], p))

            dup_pair = [_win(300, 99, resets_at=snap_reset), _win(300, None, resets_at=None)]
            if rng.random() < 0.5:
                dup_pair.reverse()
            dup_vals = [_win(300, 99, resets_at=snap_reset), _win(300, 99, resets_at=None)]
            if trial % 2:
                dup_vals.reverse()
            failed_empty = _snap([], status="unavailable", observed_at=None)
            failed_bucket = _snap(
                [_bucket("account", "account", [_win(300, 99, resets_at=None)])],
                status="unavailable",
                observed_at=None,
            )
            healthy_codex_after = reg.reading(
                "codex", "acct-codex", "gpt-5",
                _snap([_bucket("account", "account", [_win(300, 10, resets_at=t_after + HOUR)])],
                      observed_at=t_after),
                now=t_after + 1.0,
            )
            for snap in (
                _snap([_bucket("account", "account", [_win(300, 95, resets_at=snap_reset)])],
                      status="unavailable", observed_at=None),
                _snap([_bucket("account", "account", dup_pair)], status="unavailable", observed_at=None),
                _snap([_bucket("account", "account", dup_pair)], status="live", observed_at=t_after),
            ):
                r_cycle = reg.reading("claude", "acct-a", "m", snap, history=h, now=t_after)
                exp_obs = (
                    snap["observed_at"]
                    if snap["status"] == "live" and (not hist_resets or snap["observed_at"] > latest_reset)
                    else None
                )
                self.assertEqual(
                    r_cycle["pools"],
                    [_pool(pool_id, None, None, "unknown", last_reset=effective_cutoff, observed_at=exp_obs)],
                    (trial, snap["status"]),
                )
                h_cycle = reg.remember(h, r_cycle, t_after)
                expected_cycle = [_cutoff(pool_id, effective_cutoff)]
                if snap["status"] == "live" and snap["observed_at"] > effective_cutoff:
                    expected_cycle.append({"id": pool_id, "last_observed_at": snap["observed_at"]})
                self.assertEqual(h_cycle, expected_cycle, (trial, snap["status"]))
                r_follow_empty = reg.reading("claude", "acct-a", "m", failed_empty, history=h_cycle, now=t_after + 1.0)
                self.assertEqual(r_follow_empty["pools"], [], (trial, snap["status"]))
                r_follow_bucket = reg.reading("claude", "acct-a", "m", failed_bucket, history=h_cycle, now=t_after + 1.0)
                self.assertEqual(
                    r_follow_bucket["pools"],
                    [_pool(pool_id, None, None, "unknown", last_reset=effective_cutoff)],
                    (trial, snap["status"]),
                )
                rows_after = council_session.assess(
                    session, {"claude": r_follow_empty, "codex": healthy_codex_after}, t_after + 1.0
                )
                self.assertTrue(rows_after["claude"]["eligible"], (trial, snap["status"]))

            # A point taken at or after effective_cutoff survives and never leaks pre-reset usage across cycles.
            t_post = effective_cutoff if (trial % 2 == 0) else (effective_cutoff + rng.uniform(1.0, 20.0))
            t_check = t_post + rng.uniform(0.0, 30.0)
            post_used = round(rng.uniform(5.0, 25.0), 4)
            next_reset = effective_cutoff + 5 * HOUR
            h_with_post = h + [{"id": pool_id, "at": t_post, "used": post_used, "resets_at": next_reset}]
            if strategy != 3:
                r_keep = reg.reading("claude", "acct-a", "m", failed_empty, history=h_with_post, now=t_check)
                self.assertEqual(
                    r_keep["pools"],
                    [_pool(pool_id, post_used, next_reset, "unknown", last_reset=latest_reset)],
                    trial,
                )
            r_keep_dup = reg.reading(
                "claude", "acct-a", "m",
                _snap([_bucket("account", "account", dup_pair)], status="live", observed_at=t_check),
                history=h_with_post, now=t_check,
            )
            self.assertEqual(
                r_keep_dup["pools"],
                [_pool(pool_id, post_used, next_reset, "unknown", last_reset=effective_cutoff, observed_at=t_check)],
                trial,
            )
            h_post_cycle = reg.remember(h_with_post, r_keep_dup, t_check)
            expected_post = [
                {"id": pool_id, "at": t_post, "used": post_used, "resets_at": next_reset},
            ]
            if t_check > t_post and t_check > effective_cutoff:
                expected_post.append({"id": pool_id, "at": t_check, "bound": post_used, "resets_at": next_reset})
            expected_post.append(_cutoff(pool_id, effective_cutoff))
            self.assertEqual(h_post_cycle, expected_post, trial)
            r_post_follow = reg.reading("claude", "acct-a", "m", failed_empty, history=h_post_cycle, now=t_check + 1.0)
            self.assertEqual(
                r_post_follow["pools"],
                [_pool(pool_id, post_used, next_reset, "unknown", last_reset=effective_cutoff)],
                trial,
            )

    def test_rate_five_minute_span_and_reset_segmentation(self):
        pool_id = "acct/main/300"
        reset = NOW + 5 * HOUR
        # Under 5 minutes (299s) -> None.
        h = [
            {"id": pool_id, "at": NOW, "used": 10.0, "resets_at": reset},
            {"id": pool_id, "at": NOW + 299, "used": 20.0, "resets_at": reset},
        ]
        self.assertIsNone(reg.rate(h, pool_id, NOW + 299))

        # Exactly 5 minutes (300s) -> 120%/hr.
        h.append({"id": pool_id, "at": NOW + 300, "used": 20.0, "resets_at": reset})
        self.assertAlmostEqual(reg.rate(h, pool_id, NOW + 300), 120.0, places=6)

        # Raw history containing a usage drop -> rate uses only points after the drop.
        raw_with_drop = [
            {"id": pool_id, "at": NOW, "used": 40.0, "resets_at": reset},
            {"id": pool_id, "at": NOW + 300, "used": 70.0, "resets_at": reset},
            {"id": pool_id, "at": NOW + 600, "used": 10.0, "resets_at": reset},
            {"id": pool_id, "at": NOW + 1200, "used": 20.0, "resets_at": reset},
        ]
        self.assertAlmostEqual(reg.rate(raw_with_drop, pool_id, NOW + 1200), 60.0, places=6)

        # Flat usage -> 0.0%/hr.
        flat = [
            {"id": pool_id, "at": NOW, "used": 25.0, "resets_at": reset},
            {"id": pool_id, "at": NOW + 600, "used": 25.0, "resets_at": reset},
        ]
        self.assertEqual(reg.rate(flat, pool_id, NOW + 600), 0.0)

    def test_exhausts_at_projection_and_reset_cutoff(self):
        pool_id = "acct/main/300"
        # 20% -> 30% over 600s = 60%/hr -> reaches 90% in 3600s (at NOW + 4200).
        h = [
            {"id": pool_id, "at": NOW, "used": 20.0, "resets_at": NOW + 5000},
            {"id": pool_id, "at": NOW + 600, "used": 30.0, "resets_at": NOW + 5000},
        ]
        self.assertAlmostEqual(reg.exhausts_at(h, pool_id, 90, NOW + 600), NOW + 4200, places=6)

        # Will not reach 90% before an earlier reset at NOW + 4200 (or NOW + 3000) -> None.
        for early_reset in (NOW + 3000, NOW + 4200):
            h_early = [dict(pt, resets_at=early_reset) for pt in h]
            self.assertIsNone(reg.exhausts_at(h_early, pool_id, 90, NOW + 600))

        # Unknown reset time still projects crossing time.
        h_no_reset = [dict(pt, resets_at=None) for pt in h]
        self.assertAlmostEqual(reg.exhausts_at(h_no_reset, pool_id, 90, NOW + 600), NOW + 4200, places=6)

        # Already at or above threshold -> returns latest timestamp even with a single point.
        h_spent = [{"id": pool_id, "at": NOW + 600, "used": 95.0, "resets_at": NOW + 5000}]
        self.assertEqual(reg.exhausts_at(h_spent, pool_id, 90, NOW + 660), NOW + 600)

        # Flat rate below threshold -> None.
        h_flat = [
            {"id": pool_id, "at": NOW, "used": 20.0, "resets_at": NOW + 5000},
            {"id": pool_id, "at": NOW + 600, "used": 20.0, "resets_at": NOW + 5000},
        ]
        self.assertIsNone(reg.exhausts_at(h_flat, pool_id, 90, NOW + 600))

        # Malformed thresholds -> None.
        for bad_t in (float("nan"), float("inf"), True, "90", -1, 101):
            self.assertIsNone(reg.exhausts_at(h, pool_id, bad_t, NOW + 600), repr(bad_t))


class RegistrySessionIntegrationAndRedactionTest(unittest.TestCase):
    def test_shared_pool_makes_both_members_ineligible_in_session_assess(self):
        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["gemini-a", "gemini-b", "claude"], "soft_percent": 90, "margin_percent": 0},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        reset = NOW + 3 * HOUR
        snap_a = _snap([_bucket("gemini", "group", [_win(300, 94, resets_at=reset)],
                                models=["gemini-4-neon", "gemini-4-hydrogen"])])
        snap_b = _snap([_bucket("gemini", "group", [_win(300, 70, resets_at=reset)],
                                models=["gemini-4-neon", "gemini-4-hydrogen"])])
        snap_c = _snap([_bucket("account", "account", [_win(300, 20, resets_at=reset)])])

        readings = {
            "gemini-a": reg.reading("gemini-a", "google-primary", "gemini-4-neon", snap_a, now=NOW),
            "gemini-b": reg.reading("gemini-b", "google-primary", "gemini-4-hydrogen", snap_b, now=NOW),
            "claude": reg.reading("claude", "anthropic-primary", "claude-sonnet-4-5", snap_c, now=NOW),
        }
        rows = council_session.assess(session, readings, NOW)
        self.assertFalse(rows["gemini-a"]["eligible"])
        self.assertFalse(rows["gemini-b"]["eligible"])
        self.assertEqual((rows["gemini-a"]["kind"], rows["gemini-b"]["kind"]), ("quota", "quota"))
        self.assertEqual((rows["gemini-a"]["used"], rows["gemini-b"]["used"]), (94.0, 94.0))
        self.assertEqual((rows["gemini-a"]["recovers_at"], rows["gemini-b"]["recovers_at"]), (reset, reset))
        self.assertTrue(rows["claude"]["eligible"])
        self.assertEqual(council_session.select(session, rows), "claude")

        # Rate-limit override also blocks an otherwise healthy member in assess().
        limited_c = reg.reading("claude", "anthropic-primary", "claude-sonnet-4-5",
                                _snap([_bucket("account", "account", [_win(300, 10, resets_at=reset)])],
                                      limited_until=NOW + 600),
                                now=NOW)
        rows2 = council_session.assess(session, {**readings, "claude": limited_c}, NOW)
        self.assertFalse(rows2["claude"]["eligible"])
        self.assertEqual((rows2["claude"]["kind"], rows2["claude"]["recovers_at"]), ("quota", NOW + 600))

    def test_no_credentials_raw_provider_text_or_email_in_outputs(self):
        secrets = (
            "sk-live-secret-token-999",
            "alice@example.com",
            "bob@corp.internal",
            "RAW_PROVIDER_STDERR_TRACE",
            "Bearer top-secret-oauth",
        )
        snap = _snap(
            [
                _bucket("account", "account", [_win(300, 35)], label="alice@example.com secret label"),
                _bucket("bob@corp.internal", "account", [_win(300, 80)]),  # rejected by SAFE_ID
            ],
            auth={
                "member": "codex",
                "state": "expired",
                "source": "Bearer top-secret-oauth",
                "reason_code": "credential_rejected",
                "token": "sk-live-secret-token-999",
                "email": "alice@example.com",
            },
            reason="RAW_PROVIDER_STDERR_TRACE",
            raw_output="sk-live-secret-token-999 alice@example.com",
            stderr="RAW_PROVIDER_STDERR_TRACE",
        )
        out = reg.reading("codex", "opaque-acct-id", "gpt-5", snap, now=NOW)
        hist = reg.remember([], out["pools"], NOW)
        blob = json.dumps({"reading": out, "history": hist}, allow_nan=False)
        for secret in secrets:
            self.assertNotIn(secret, blob)
        self.assertEqual(out["auth"], "expired")
        self.assertEqual([p["id"] for p in out["pools"]], ["opaque-acct-id/account/300"])

    def test_lower_bound_blocks_stale_and_failed_probes_in_session_assess(self):
        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["claude", "codex"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        reset = NOW + 3 * HOUR
        pool_id = "acct-claude/account/300"
        healthy_codex = reg.reading(
            "codex", "acct-codex", "gpt-5",
            _snap([_bucket("account", "account", [_win(300, 15, resets_at=reset)])]),
            now=NOW,
        )
        stale_95 = _snap(
            [_bucket("account", "account", [_win(300, 95, resets_at=reset)])],
            observed_at=NOW - 1200,
        )
        h_one = reg.remember([], [_pool(pool_id, 95.0, reset)], NOW - 1200)

        # 1. Stale 95% with one history point -> keeps 95, unknown, ineligible under default mandate.
        r_one = reg.reading("claude", "acct-claude", "claude-sonnet-4-5", stale_95, history=h_one, now=NOW)
        self.assertEqual(r_one["pools"], [_pool(pool_id, 95.0, reset, "unknown")])
        rows_one = council_session.assess(session, {"claude": r_one, "codex": healthy_codex}, NOW)
        self.assertFalse(rows_one["claude"]["eligible"])
        self.assertEqual((rows_one["claude"]["kind"], rows_one["claude"]["used"], rows_one["claude"]["recovers_at"]),
                         ("quota", 95.0, reset))

        # 2. Stale 95% with no history -> keeps 95, unknown, ineligible under default mandate.
        r_none = reg.reading("claude", "acct-claude", "claude-sonnet-4-5", stale_95, history=(), now=NOW)
        self.assertEqual(r_none["pools"], [_pool(pool_id, 95.0, reset, "unknown", observed_at=NOW - 1200)])
        rows_none = council_session.assess(session, {"claude": r_none, "codex": healthy_codex}, NOW)
        self.assertFalse(rows_none["claude"]["eligible"])
        self.assertEqual((rows_none["claude"]["kind"], rows_none["claude"]["used"], rows_none["claude"]["recovers_at"]),
                         ("quota", 95.0, reset))

        # 3. Failed probe with a 95% history point (both empty buckets and non-live cached bucket) ->
        #    keeps 95, confidence stays unknown (never estimated), ineligible under default mandate.
        failed_empty = _snap([], status="unavailable", observed_at=None)
        r_fail_empty = reg.reading("claude", "acct-claude", "claude-sonnet-4-5", failed_empty, history=h_one, now=NOW)
        self.assertEqual(r_fail_empty["pools"], [_pool(pool_id, 95.0, reset, "unknown")])
        rows_fail = council_session.assess(session, {"claude": r_fail_empty, "codex": healthy_codex}, NOW)
        self.assertFalse(rows_fail["claude"]["eligible"])
        self.assertEqual((rows_fail["claude"]["kind"], rows_fail["claude"]["used"], rows_fail["claude"]["recovers_at"]),
                         ("quota", 95.0, reset))

        h_two = reg.remember([], [_pool(pool_id, 80.0, reset)], NOW - 1800)
        h_two = reg.remember(h_two, [_pool(pool_id, 95.0, reset)], NOW - 1200)
        failed_with_bucket = _snap(
            [_bucket("account", "account", [_win(300, 5, resets_at=reset)])],
            status="unavailable",
        )
        r_fail_bucket = reg.reading("claude", "acct-claude", "claude-sonnet-4-5", failed_with_bucket,
                                    history=h_two, now=NOW)
        self.assertEqual(r_fail_bucket["pools"], [_pool(pool_id, 95.0, reset, "unknown")])
        rows_fail2 = council_session.assess(session, {"claude": r_fail_bucket, "codex": healthy_codex}, NOW)
        self.assertFalse(rows_fail2["claude"]["eligible"])
        self.assertEqual((rows_fail2["claude"]["kind"], rows_fail2["claude"]["used"]), ("quota", 95.0))

        # 4. Stale 20% stays eligible with confidence unknown.
        stale_20 = _snap(
            [_bucket("account", "account", [_win(300, 20, resets_at=reset)])],
            observed_at=NOW - 1200,
        )
        r_20 = reg.reading("claude", "acct-claude", "claude-sonnet-4-5", stale_20, history=(), now=NOW)
        self.assertEqual(r_20["pools"], [_pool(pool_id, 20.0, reset, "unknown", observed_at=NOW - 1200)])
        rows_20 = council_session.assess(session, {"claude": r_20, "codex": healthy_codex}, NOW)
        self.assertTrue(rows_20["claude"]["eligible"])
        self.assertEqual((rows_20["claude"]["used"], rows_20["claude"]["confidence"]), (20.0, "unknown"))

        # 5. A reset between the reading and now gives None (nothing from before reset is kept).
        past_reset = NOW - 60
        h_pre_reset = [{"id": pool_id, "at": NOW - 1200, "used": 95.0, "resets_at": past_reset}]
        stale_reset = _snap(
            [_bucket("account", "account", [_win(300, 95, resets_at=past_reset)])],
            observed_at=NOW - 1200,
        )
        r_reset = reg.reading("claude", "acct-claude", "claude-sonnet-4-5", stale_reset,
                              history=h_pre_reset, now=NOW)
        self.assertEqual(r_reset["pools"], [_pool(pool_id, None, None, "unknown", last_reset=past_reset)])
        r_fail_reset = reg.reading("claude", "acct-claude", "claude-sonnet-4-5", failed_empty,
                                   history=h_pre_reset, now=NOW)
        self.assertEqual(r_fail_reset["pools"], [])

        # 6. A stale snapshot above the projection wins (estimated never drops below lower bound).
        h_slow = reg.remember([], [_pool(pool_id, 20.0, reset)], NOW - 2400)
        h_slow = reg.remember(h_slow, [_pool(pool_id, 25.0, reset)], NOW - 1800)  # projects to 40% at NOW
        r_floor = reg.reading("claude", "acct-claude", "claude-sonnet-4-5", stale_95, history=h_slow, now=NOW)
        self.assertEqual(r_floor["pools"], [_pool(pool_id, 95.0, reset, "estimated", observed_at=NOW - 1200, observed_bound=95.0)])
        rows_floor = council_session.assess(session, {"claude": r_floor, "codex": healthy_codex}, NOW)
        self.assertFalse(rows_floor["claude"]["eligible"])
        self.assertEqual((rows_floor["claude"]["kind"], rows_floor["claude"]["used"]), ("quota", 95.0))

        # Stale exhausted=True above the projection also wins at 100.0%.
        stale_ex = _snap(
            [_bucket("account", "account", [_win(300, 30, resets_at=reset, exhausted=True)])],
            observed_at=NOW - 1200,
        )
        r_ex = reg.reading("claude", "acct-claude", "claude-sonnet-4-5", stale_ex, history=h_slow, now=NOW)
        self.assertEqual(r_ex["pools"], [_pool(pool_id, 100.0, reset, "estimated", observed_at=NOW - 1200, observed_bound=100.0, can_reset=False)])

        # 7. Failed probe with non-empty but unusable buckets (e.g. [None] or malformed windows)
        #    or placeholder windows for another duration still recovers the 95% bound from history
        #    and stays ineligible in assess().
        for bad_buckets in (
            [None],
            [{"id": "account", "scope": "account", "windows": ["not-a-window"]}],
        ):
            failed_bad = _snap(bad_buckets, status="unavailable", observed_at=None)
            r_bad = reg.reading("claude", "acct-claude", "claude-sonnet-4-5", failed_bad, history=h_one, now=NOW)
            self.assertEqual(r_bad["pools"], [_pool(pool_id, 95.0, reset, "unknown")], repr(bad_buckets))
            rows_bad = council_session.assess(session, {"claude": r_bad, "codex": healthy_codex}, NOW)
            self.assertFalse(rows_bad["claude"]["eligible"], repr(bad_buckets))
            self.assertEqual((rows_bad["claude"]["kind"], rows_bad["claude"]["used"]), ("quota", 95.0))

        # Failed account bucket with only duration_minutes=10080 creates an unknown placeholder for
        # 10080, but must still include the remembered 95% bound for acct-claude/account/300 (and not
        # leak pools from another account).
        h_with_other_acct = h_one + [{"id": "acct-other/account/300", "at": NOW - 600, "used": 99.0, "resets_at": reset}]
        failed_placeholder = _snap(
            [_bucket("account", "account", [{"duration_minutes": 10080}])],
            status="unavailable",
            observed_at=None,
        )
        r_placeholder = reg.reading(
            "claude", "acct-claude", "claude-sonnet-4-5", failed_placeholder, history=h_with_other_acct, now=NOW
        )
        self.assertEqual(r_placeholder["pools"], [
            _pool("acct-claude/account/10080", None, None, "unknown"),
            _pool(pool_id, 95.0, reset, "unknown"),
        ])
        rows_placeholder = council_session.assess(session, {"claude": r_placeholder, "codex": healthy_codex}, NOW)
        self.assertFalse(rows_placeholder["claude"]["eligible"])
        self.assertEqual(
            (rows_placeholder["claude"]["kind"], rows_placeholder["claude"]["used"],
             rows_placeholder["claude"]["recovers_at"]),
            ("quota", 95.0, reset),
        )
        self.assertEqual(council_session.select(session, rows_placeholder), "codex")

        # 8. Malformed exhausted ("yes") on 95% window keeps the 95% bound for both stale and
        #    fresh non-measured observations, making the member ineligible in assess().
        for label, obs_at in (("stale", NOW - 1200), ("fresh", NOW - 10)):
            snap_95_bad_ex = _snap(
                [_bucket("account", "account", [_win(300, 95, resets_at=reset, exhausted="yes")])],
                observed_at=obs_at,
            )
            r_no_hist = reg.reading("claude", "acct-claude", "claude-sonnet-4-5", snap_95_bad_ex, history=(), now=NOW)
            self.assertEqual(r_no_hist["pools"], [_pool(pool_id, 95.0, reset, "unknown", observed_at=obs_at, can_reset=False)], label)
            rows_nh = council_session.assess(session, {"claude": r_no_hist, "codex": healthy_codex}, NOW)
            self.assertFalse(rows_nh["claude"]["eligible"], label)
            self.assertEqual((rows_nh["claude"]["kind"], rows_nh["claude"]["used"], rows_nh["claude"]["recovers_at"]),
                             ("quota", 95.0, reset), label)

            r_with_hist = reg.reading("claude", "acct-claude", "claude-sonnet-4-5", snap_95_bad_ex,
                                      history=h_slow, now=NOW)
            self.assertEqual(r_with_hist["pools"], [_pool(pool_id, 95.0, reset, "estimated", observed_at=obs_at, observed_bound=95.0, can_reset=False)], label)
            rows_wh = council_session.assess(session, {"claude": r_with_hist, "codex": healthy_codex}, NOW)
            self.assertFalse(rows_wh["claude"]["eligible"], label)
            self.assertEqual((rows_wh["claude"]["kind"], rows_wh["claude"]["used"]), ("quota", 95.0), label)

        # Fresh 20% with malformed exhausted ("yes") keeps lower bound 20.0 (unknown) and stays eligible.
        fresh_20_bad_ex = _snap(
            [_bucket("account", "account", [_win(300, 20, resets_at=reset, exhausted="yes")])],
            observed_at=NOW - 10,
        )
        r_20_ex = reg.reading("claude", "acct-claude", "claude-sonnet-4-5", fresh_20_bad_ex, history=(), now=NOW)
        self.assertEqual(r_20_ex["pools"], [_pool(pool_id, 20.0, reset, "unknown", observed_at=NOW - 10.0, can_reset=False)])
        rows_20_ex = council_session.assess(session, {"claude": r_20_ex, "codex": healthy_codex}, NOW)
        self.assertTrue(rows_20_ex["claude"]["eligible"])
        self.assertEqual((rows_20_ex["claude"]["used"], rows_20_ex["claude"]["confidence"]), (20.0, "unknown"))

    def test_account_with_slash_never_crosses_account_boundaries(self):
        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["codex", "claude"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        reset = NOW + 5 * HOUR
        later = NOW + 60.0
        acct_id, team_id = "acct/account/300", "acct%2Fteam/account/300"
        failed_empty = _snap([], status="unavailable", observed_at=None)
        failed_placeholder = _snap([_bucket("account", "account", [{"duration_minutes": 10080}])],
                                   status="unavailable", observed_at=None)

        def live(used, bucket_id="account", **extra):
            return _snap([_bucket(bucket_id, "account", [_win(300, used, resets_at=reset)])], **extra)

        def read(account, snap, history=(), now=later):
            return reg.reading("m", account, "model", snap, history=history, now=now)

        # Only acct/team has remembered usage: a failed probe for acct recovers nothing from it.
        h_team = reg.remember([], read("acct/team", live(95), now=NOW), NOW)
        self.assertEqual(h_team, [{"id": team_id, "at": NOW - 10.0, "used": 95.0, "resets_at": reset}])
        self.assertEqual(read("acct", failed_empty, h_team)["pools"], [])
        self.assertEqual(read("acct", failed_placeholder, h_team)["pools"],
                         [_pool("acct/account/10080", None, None, "unknown")])
        self.assertEqual(read("acct/team", failed_empty, h_team)["pools"], [_pool(team_id, 95.0, reset, "unknown")])

        # Both accounts remembered: each failed probe recovers only its own value.
        h_both = reg.remember(h_team, read("acct", live(20), now=NOW), NOW)
        r_acct, r_team = (read(account, failed_empty, h_both) for account in ("acct", "acct/team"))
        self.assertEqual(r_acct["pools"], [_pool(acct_id, 20.0, reset, "unknown")])
        self.assertEqual(r_team["pools"], [_pool(team_id, 95.0, reset, "unknown")])

        # In assess(), only the acct/team member is blocked, whether or not acct has usage of its own.
        for r_claude, used in ((r_acct, 20.0), (read("acct", failed_empty, h_team), None)):
            rows = council_session.assess(session, {"codex": r_team, "claude": r_claude}, later)
            self.assertFalse(rows["codex"]["eligible"], used)
            self.assertEqual((rows["codex"]["kind"], rows["codex"]["used"]), ("quota", 95.0), used)
            self.assertTrue(rows["claude"]["eligible"], used)
            self.assertEqual(rows["claude"]["used"], used)
            self.assertEqual(council_session.select(session, rows), "claude", used)

        # The escaping is reversible, so distinct accounts never share an ID, even when one looks escaped
        # already or a bucket ID contains "/".
        ids = [read(account, live(10, bucket_id), now=NOW)["pools"][0]["id"] for account, bucket_id in (
            ("a/b", "account"), ("a%2Fb", "account"), ("a", "b/account"), ("a", "account"),
        )]
        self.assertEqual(ids, ["a%2Fb/account/300", "a%252Fb/account/300", "a/b/account/300", "a/account/300"])

        # The rate-limit pool of an account containing "/" is added, but never stored.
        r_limited = read("acct/team", live(12, limited_until=NOW + 600), now=NOW)
        self.assertEqual([p["id"] for p in r_limited["pools"]], [team_id, "acct%2Fteam/rate-limit/0"])
        self.assertEqual([pt["id"] for pt in reg.remember([], r_limited, NOW)], [team_id])

    def test_accounts_differing_by_surrounding_whitespace_stay_distinct(self):
        reset = NOW + 5 * HOUR
        failed_empty = _snap([], status="unavailable", observed_at=None)
        usage = {"acct": 20.0, "acct ": 95.0, " acct": 60.0, "acct\t": 70.0}

        def live(used):
            return _snap([_bucket("account", "account", [_win(300, used, resets_at=reset)])])

        h = []
        for account, used in usage.items():
            r = reg.reading("m", account, "model", live(used), now=NOW)
            self.assertEqual(r["pools"], [_pool(f"{account}/account/300", used, reset, observed_at=NOW - 10.0)],
                             repr(account))
            h_own = reg.remember([], r, NOW)
            h = reg.remember(h, r, NOW)

            # With only this account remembered, a failed probe for any other account recovers nothing.
            for other in usage:
                expected = [_pool(f"{account}/account/300", used, reset, "unknown")] if other == account else []
                r_other = reg.reading("m", other, "model", failed_empty, history=h_own, now=NOW + 60.0)
                self.assertEqual(r_other["pools"], expected, (account, other))

        # With all of them remembered, each failed probe recovers only its own usage.
        for account, used in usage.items():
            r = reg.reading("m", account, "model", failed_empty, history=h, now=NOW + 60.0)
            self.assertEqual(r["pools"], [_pool(f"{account}/account/300", used, reset, "unknown")], repr(account))

        # Blank accounts are still rejected.
        for blank in ("", " ", "\t\n", None):
            with self.assertRaises(ValueError, msg=repr(blank)):
                reg.reading("m", blank, "model", failed_empty, now=NOW)

    def test_usage_drop_persists_cutoff_against_delayed_observations(self):
        reset = 9000.0

        def snap(used, obs):
            return _snap([_bucket("account", "account", [_win(300, used, resets_at=reset)])], observed_at=obs)

        # Delayed 10%@600 arriving after 95%@900 -> 20%@1000 must not contaminate the new window.
        h = reg.remember([], reg.reading("claude", "acct", "m", snap(95, 900.0), now=900.0), 900.0)
        h = reg.remember(h, reg.reading("claude", "acct", "m", snap(20, 1000.0), history=h, now=1000.0), 1000.0)
        h_delayed = reg.remember(h, reg.reading("claude", "acct", "m", snap(10, 600.0), history=h, now=1100.0), 1100.0)

        # Chronological arrival (600, 900, 1000) must produce the exact same rate and projection.
        h_chrono = reg.remember([], reg.reading("claude", "acct", "m", snap(10, 600.0), now=600.0), 600.0)
        h_chrono = reg.remember(h_chrono, reg.reading("claude", "acct", "m", snap(95, 900.0), history=h_chrono, now=900.0), 900.0)
        h_chrono = reg.remember(h_chrono, reg.reading("claude", "acct", "m", snap(20, 1000.0), history=h_chrono, now=1000.0), 1000.0)

        self.assertIsNone(reg.rate(h_delayed, "acct/account/300", 4200.0))
        self.assertIsNone(reg.rate(h_chrono, "acct/account/300", 4200.0))
        self.assertIsNone(reg.exhausts_at(h_delayed, "acct/account/300", 90.0, 4200.0))

        r_stale = reg.reading("claude", "acct", "m", snap(20, 1000.0), history=h_delayed, now=4200.0)
        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["claude", "codex"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        healthy = reg.reading("codex", "c", "m", _snap([_bucket("account", "account", [_win(300, 0, resets_at=reset)])], observed_at=4200.0), now=4200.0)
        rows = council_session.assess(session, {"claude": r_stale, "codex": healthy}, 4200.0)
        self.assertTrue(rows["claude"]["eligible"])

    def test_rejects_delayed_older_equal_and_future_observations(self):
        reset = 9000.0

        def snap(used, obs, resets_at=reset):
            return _snap([_bucket("account", "account", [_win(300, used, resets_at=resets_at)])], observed_at=obs)

        # 1. Equal-cutoff exhaustion: after 95%@900 -> 20%@1000, delayed 100%@1000 is rejected.
        h = reg.remember([], reg.reading("claude", "acct", "m", snap(95, 900.0), now=900.0), 900.0)
        h = reg.remember(h, reg.reading("claude", "acct", "m", snap(20, 1000.0), history=h, now=1000.0), 1000.0)
        r_eq = reg.reading("claude", "acct", "m", snap(100, 1000.0), history=h, now=1050.0)
        self.assertEqual(r_eq["pools"][0]["used"], 20.0)
        self.assertEqual(r_eq["pools"][0]["confidence"], "unknown")
        self.assertEqual(reg.remember(h, r_eq, 1050.0), h)

        # 2. Delayed reset evidence cannot erase newer 40%@1000 history.
        h_40 = reg.remember([], reg.reading("claude", "acct", "m", snap(40, 1000.0), now=1000.0), 1000.0)
        r_delayed_rst = reg.reading("claude", "acct", "m", snap(10, 900.0, resets_at=1050.0), history=h_40, now=1100.0)
        self.assertEqual(r_delayed_rst["pools"][0]["used"], 40.0)
        self.assertEqual(reg.remember(h_40, r_delayed_rst, 1100.0), h_40)

        # 3. Older points cannot change rate() or exhausts_at().
        self.assertIsNone(reg.rate(h_40, "acct/account/300", 1100.0))
        h_older = reg.remember(h_40, [_pool("acct/account/300", 10.0, reset, observed_at=600.0)], 1100.0)
        self.assertEqual(h_older, h_40)
        self.assertIsNone(reg.rate(h_older, "acct/account/300", 1100.0))
        self.assertIsNone(reg.exhausts_at(h_older, "acct/account/300", 90.0, 1100.0))

        # 4. Explicitly future-dated measured inputs are discarded in remember() without creating a false drop.
        h_fut = reg.remember(h_40, [_pool("acct/account/300", 5.0, reset, observed_at=1200.0)], 1100.0)
        self.assertEqual(h_fut, h_40)

        # 5. Delayed observation (even with elapsed reset evidence) following a drop within one remember() call
        # matches separate calls and does not erase 20%@1000.
        h_95 = reg.remember([], [_pool("acct/account/300", 95.0, reset, observed_at=900.0)], 900.0)
        p_20 = _pool("acct/account/300", 20.0, reset, observed_at=1000.0)
        p_delayed_rst = _pool("acct/account/300", 10.0, 1050.0, observed_at=950.0)
        h_batched = reg.remember(h_95, [p_20, p_delayed_rst], 1100.0)
        h_sep = reg.remember(reg.remember(h_95, [p_20], 1100.0), [p_delayed_rst], 1100.0)
        self.assertEqual(h_batched, h_sep)
        self.assertEqual(h_batched, [
            {"id": "acct/account/300", "at": 1000.0, "used": 20.0, "resets_at": reset},
            _cutoff("acct/account/300", 1000.0),
        ])

    def test_duplicate_elapsed_reset_windows_are_order_independent(self):
        reset = 9000.0

        def snap(used, obs, resets_at=reset):
            return _snap([_bucket("account", "account", [_win(300, used, resets_at=resets_at)])], observed_at=obs)

        # 6. Duplicate elapsed resets in one snapshot are order-independent and block observations between them.
        for wins in (
            [_win(300, 10, resets_at=1000.0), _win(300, 10, resets_at=1050.0)],
            [_win(300, 10, resets_at=1050.0), _win(300, 10, resets_at=1000.0)],
        ):
            r_dups = reg.reading("claude", "acct", "m", _snap([_bucket("account", "account", wins)], observed_at=950.0), now=1100.0)
            self.assertEqual(r_dups["pools"][0]["last_reset"], 1050.0)
            h_dups = reg.remember([], r_dups, 1100.0)
            r_mid = reg.reading("claude", "acct", "m", snap(100, 1020.0), history=h_dups, now=1100.0)
            self.assertEqual(r_mid["pools"][0]["used"], None)

    def test_reset_evidence_preserves_observed_at_against_newer_history(self):
        reset = 9000.0

        def snap(used, obs, resets_at=reset):
            return _snap([_bucket("account", "account", [_win(300, used, resets_at=resets_at)])], observed_at=obs)

        # 7. Independently prepared reset reading preserves its source observed_at against newer history in remember().
        h_newer = reg.remember([], reg.reading("claude", "acct", "m", snap(95, 1000.0), now=1000.0), 1000.0)
        for status in ("live", "unavailable"):
            s_indep = _snap([_bucket("account", "account", [_win(300, 10, resets_at=1050.0)])], status=status, observed_at=950.0)
            r_indep = reg.reading("claude", "acct", "m", s_indep, now=1100.0)
            self.assertEqual(reg.remember(h_newer, r_indep, 1100.0), h_newer, status)
            self.assertEqual(reg.remember(h_newer, r_indep["pools"], 1100.0), h_newer, status)

        # 8. Reset expiring between reading() and remember() still preserves source observed_at against newer history.
        r_expiring = reg.reading("claude", "acct", "m", snap(10, 100.0, resets_at=1050.0), now=1001.0)
        self.assertEqual(reg.remember(h_newer, r_expiring, 1100.0), h_newer)
        self.assertEqual(reg.remember(h_newer, r_expiring["pools"], 1100.0), h_newer)

        # 9. Reset-only history persists last_observed_at so delayed observations between reset and report are rejected.
        r_rep = reg.reading("claude", "acct", "m", snap(10, 1100.0, resets_at=1000.0), now=1100.0)
        h_rep = reg.remember([], r_rep, 1100.0)
        r_between = reg.reading("claude", "acct", "m", snap(100, 1050.0, resets_at=9000.0), history=h_rep, now=1150.0)
        self.assertIsNone(r_between["pools"][0]["used"])
        self.assertEqual(reg.remember(h_rep, r_between, 1150.0), h_rep)

    def test_stale_bounds_persist_and_prune_on_fresh_measurements_and_resets(self):
        reset = 9000.0

        def snap(used, obs, resets_at=reset):
            return _snap([_bucket("account", "account", [_win(300, used, resets_at=resets_at)])], observed_at=obs)

        # 10. Stale unmeasured bounds advance the watermark and survive repeated reads for assess().
        h_80 = reg.remember([], reg.reading("claude", "acct", "m", snap(80, 1000.0), now=1000.0), 1000.0)
        r_stale_95 = reg.reading("claude", "acct", "m", snap(95, 1200.0), history=h_80, now=2200.0)
        h_80_95 = reg.remember(h_80, r_stale_95, 2200.0)
        r_delayed_10 = reg.reading("claude", "acct", "m", snap(10, 1100.0), history=h_80_95, now=2201.0)
        self.assertGreaterEqual(r_delayed_10["pools"][0]["used"], 95.0)
        self.assertEqual(reg.remember(h_80_95, r_delayed_10, 2201.0), h_80_95)

        h_drop = reg.remember(
            reg.remember([], reg.reading("claude", "acct", "m", snap(95, 900.0), now=900.0), 900.0),
            reg.reading("claude", "acct", "m", snap(20, 1000.0), now=1000.0),
            1000.0,
        )
        r_stale_drop = reg.reading("claude", "acct", "m", snap(95, 1100.0), history=h_drop, now=2100.0)
        h_drop_95 = reg.remember(h_drop, r_stale_drop, 2100.0)
        r_repeat = reg.reading("claude", "acct", "m", snap(95, 1100.0), history=h_drop_95, now=2101.0)
        self.assertEqual(r_repeat["pools"][0]["used"], 95.0)
        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["claude", "codex"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        healthy = reg.reading("codex", "c", "m", _snap([_bucket("account", "account", [_win(300, 0, resets_at=reset)])], observed_at=2101.0), now=2101.0)
        self.assertFalse(council_session.assess(session, {"claude": r_repeat, "codex": healthy}, 2101.0)["claude"]["eligible"])

        # 11. Fresh measurement dropping below an earlier stale bound prunes the bound and survives failed probe.
        h_sb = reg.remember([], reg.reading("claude", "acct", "m", snap(95, 1000.0), now=2000.0), 2000.0)
        r_fresh_20 = reg.reading("claude", "acct", "m", snap(20, 2100.0), history=h_sb, now=2100.0)
        h_sb_20 = reg.remember(h_sb, r_fresh_20, 2100.0)
        r_fail_20 = reg.reading("claude", "acct", "m", _snap([], status="unavailable"), history=h_sb_20, now=2101.0)
        self.assertEqual(r_fail_20["pools"][0]["used"], 20.0)

        # 12. Pending snapshot reset prunes stale bounds immediately in reading() and assess().
        r_reset_sb = reg.reading("claude", "acct", "m", snap(10, 2200.0, resets_at=2300.0), history=h_sb, now=2400.0)
        self.assertIsNone(r_reset_sb["pools"][0]["used"])
        self.assertEqual(r_reset_sb["pools"][0]["last_reset"], 2300.0)
        self.assertTrue(council_session.assess(session, {"claude": r_reset_sb, "codex": healthy}, 2400.0)["claude"]["eligible"])

        # 13. Elapsed reset from a stored bound prunes older non-reset measured points and emits cutoff.
        h_mixed = [
            {"id": "acct/account/300", "at": 900.0, "used": 80.0, "resets_at": None},
            {"id": "acct/account/300", "at": 1000.0, "bound": 95.0, "resets_at": 2300.0},
        ]
        self.assertEqual(reg.remember(h_mixed, [], 2400.0), [_cutoff("acct/account/300", 2300.0)])

    def test_estimated_readings_persist_only_observed_bounds(self):
        reset = 9000.0

        def snap(used, obs, resets_at=reset):
            return _snap([_bucket("account", "account", [_win(300, used, resets_at=resets_at)])], observed_at=obs)

        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["claude", "codex"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        healthy = reg.reading("codex", "c", "m", _snap([_bucket("account", "account", [_win(300, 0, resets_at=reset)])], observed_at=2101.0), now=2101.0)

        # 14. Projected exhaustion (estimated) is never persisted as an observed lower bound.
        h_proj = reg.remember(
            reg.remember([], reg.reading("claude", "acct", "m", snap(10, 1000.0), now=1000.0), 1000.0),
            reg.reading("claude", "acct", "m", snap(40, 1300.0), now=1300.0),
            1300.0,
        )
        r_est = reg.reading("claude", "acct", "m", snap(45, 1400.0), history=h_proj, now=2400.0)
        self.assertEqual((r_est["pools"][0]["used"], r_est["pools"][0]["confidence"]), (100.0, "estimated"))
        h_after_est = reg.remember(h_proj, r_est, 2400.0)
        r_after_fail = reg.reading("claude", "acct", "m", _snap([], status="unavailable"), history=h_after_est, now=2401.0)
        self.assertEqual(r_after_fail["pools"][0]["used"], 45.0)

        # 15. Observed stale lower bound above projection is persisted even when confidence is estimated.
        h_slow2 = reg.remember(
            reg.remember([], reg.reading("claude", "acct", "m", snap(10, 1000.0), now=1000.0), 1000.0),
            reg.reading("claude", "acct", "m", snap(11, 1300.0), now=1300.0),
            1300.0,
        )
        r_est_95 = reg.reading("claude", "acct", "m", snap(95, 1400.0), history=h_slow2, now=2400.0)
        self.assertEqual((r_est_95["pools"][0]["used"], r_est_95["pools"][0]["confidence"]), (95.0, "estimated"))
        for hist_in in (r_est_95, r_est_95["pools"]):
            h_est_95 = reg.remember(h_slow2, hist_in, 2400.0)
            r_rep_95 = reg.reading("claude", "acct", "m", snap(95, 1400.0), history=h_est_95, now=2401.0)
            self.assertEqual(r_rep_95["pools"][0]["used"], 95.0)
            self.assertFalse(council_session.assess(session, {"claude": r_rep_95, "codex": healthy}, 2401.0)["claude"]["eligible"])
            r_fail_95 = reg.reading("claude", "acct", "m", _snap([], status="unavailable"), history=h_est_95, now=2402.0)
            self.assertEqual(r_fail_95["pools"][0]["used"], 95.0)
            self.assertFalse(council_session.assess(session, {"claude": r_fail_95, "codex": healthy}, 2402.0)["claude"]["eligible"])

    def test_unavailable_bucket_does_not_advance_watermark_from_metadata(self):
        reset = 9000.0

        def snap(used, obs, resets_at=reset):
            return _snap([_bucket("account", "account", [_win(300, used, resets_at=resets_at)])], observed_at=obs)

        # 16. Unavailable matching bucket cannot advance watermark from inherited metadata.
        h_10 = reg.remember([], reg.reading("claude", "acct", "m", snap(10, 1000.0), now=1000.0), 1000.0)
        r_unavail = reg.reading(
            "claude", "acct", "m",
            _snap([_bucket("account", "account", [_win(300, 99, resets_at=reset)])], status="unavailable", observed_at=1300.0),
            history=h_10, now=1300.0,
        )
        self.assertIsNone(r_unavail["pools"][0]["observed_at"])
        h_after_unavail = reg.remember(h_10, r_unavail, 1300.0)
        r_1200 = reg.reading("claude", "acct", "m", snap(100, 1200.0), history=h_after_unavail, now=1301.0)
        self.assertEqual((r_1200["pools"][0]["used"], r_1200["pools"][0]["confidence"]), (100.0, "measured"))

    def test_stale_observations_prove_resets_and_preserve_threshold_bounds(self):
        reset = 9000.0

        def snap(used, obs, resets_at=reset):
            return _snap([_bucket("account", "account", [_win(300, used, resets_at=resets_at)])], observed_at=obs)

        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["claude", "codex"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        healthy = reg.reading("codex", "c", "m", _snap([_bucket("account", "account", [_win(300, 0, resets_at=reset)])], observed_at=2101.0), now=2101.0)

        # 17. Newer stale observation dropping below retained stale bound proves a reset.
        h_sb_only = reg.remember([], reg.reading("claude", "acct", "m", snap(95, 1000.0), now=2000.0), 2000.0)
        r_sb_drop = reg.reading("claude", "acct", "m", snap(20, 1100.0), history=h_sb_only, now=2100.0)
        self.assertEqual((r_sb_drop["pools"][0]["used"], r_sb_drop["pools"][0]["last_reset"]), (20.0, 1100.0))
        h_sb_dropped = reg.remember(h_sb_only, r_sb_drop, 2100.0)
        self.assertTrue(council_session.assess(session, {"claude": r_sb_drop, "codex": healthy}, 2100.0)["claude"]["eligible"])
        self.assertEqual(reg.reading("claude", "acct", "m", _snap([], status="unavailable"), history=h_sb_dropped, now=2101.0)["pools"][0]["used"], 20.0)

        # 18. Threshold-crossing stale drop (100%@1000 -> stale 95%@1400) retains 95% bound and stays ineligible.
        h_100 = reg.remember([], reg.reading("claude", "acct", "m", snap(100, 1000.0), now=1000.0), 1000.0)
        r_drop_95 = reg.reading("claude", "acct", "m", snap(95, 1400.0), history=h_100, now=2400.0)
        self.assertEqual((r_drop_95["pools"][0]["used"], r_drop_95["pools"][0]["last_reset"]), (95.0, 1400.0))
        h_drop_95 = reg.remember(h_100, r_drop_95, 2400.0)
        r_fail_after_95 = reg.reading("claude", "acct", "m", _snap([], status="unavailable"), history=h_drop_95, now=2401.0)
        self.assertEqual(r_fail_after_95["pools"][0]["used"], 95.0)
        self.assertFalse(council_session.assess(session, {"claude": r_fail_after_95, "codex": healthy}, 2401.0)["claude"]["eligible"])

    def test_estimated_observed_bound_preserves_its_reset_time(self):
        reset = 9000.0

        def snap(used, obs, resets_at=reset):
            return _snap([_bucket("account", "account", [_win(300, used, resets_at=resets_at)])], observed_at=obs)

        # 19. Estimated reading preserves observed_bound's own reset timestamp (both earlier and later than projection).
        h_est_base = reg.remember(
            reg.remember([], reg.reading("claude", "acct", "m", snap(10, 1000.0), now=1000.0), 1000.0),
            reg.reading("claude", "acct", "m", snap(40, 1300.0), now=1300.0),
            1300.0,
        )
        r_earlier = reg.reading("claude", "acct", "m", snap(95, 1400.0, resets_at=2500.0), history=h_est_base, now=2400.0)
        h_earlier = reg.remember(h_est_base, r_earlier, 2400.0)
        self.assertEqual(reg.reading("claude", "acct", "m", _snap([], status="unavailable"), history=h_earlier, now=2501.0)["pools"], [])

        h_est_no_rst = reg.remember(
            reg.remember([], reg.reading("claude", "acct", "m", snap(10, 1000.0, resets_at=None), now=1000.0), 1000.0),
            reg.reading("claude", "acct", "m", snap(40, 1300.0, resets_at=None), now=1300.0),
            1300.0,
        )
        r_later = reg.reading("claude", "acct", "m", snap(95, 1400.0, resets_at=12000.0), history=h_est_no_rst, now=2400.0)
        h_later = reg.remember(h_est_no_rst, r_later, 2400.0)
        r_later_fail = reg.reading("claude", "acct", "m", _snap([], status="unavailable"), history=h_later, now=9001.0)
        self.assertEqual(r_later_fail["pools"][0]["used"], 95.0)
        self.assertEqual(r_later_fail["pools"][0]["resets_at"], 12000.0)

    def test_batched_stale_readings_match_history_aware_ordering(self):
        reset = 9000.0

        def snap(used, obs, resets_at=reset):
            return _snap([_bucket("account", "account", [_win(300, used, resets_at=resets_at)])], observed_at=obs)

        # 20. Independently prepared stale readings batched in remember() match history-aware ordering.
        r_s1 = reg.reading("claude", "acct", "m", snap(95, 1000.0), now=2000.0)
        r_s2_indep = reg.reading("claude", "acct", "m", snap(20, 1100.0), now=2100.0)
        h_batched_stale = reg.remember([], [r_s1["pools"][0], r_s2_indep["pools"][0]], 2100.0)
        h_hist_aware = reg.remember(
            reg.remember([], r_s1, 2000.0),
            reg.reading("claude", "acct", "m", snap(20, 1100.0), history=reg.remember([], r_s1, 2000.0), now=2100.0),
            2100.0,
        )
        self.assertEqual(h_batched_stale, h_hist_aware)
        self.assertEqual(reg.reading("claude", "acct", "m", _snap([], status="unavailable"), history=h_batched_stale, now=2101.0)["pools"][0]["used"], 20.0)

        # Batched independent stale readings with projectable base history also match history-aware ordering.
        h_proj_base = reg.remember(
            reg.remember([], reg.reading("claude", "acct", "m", snap(10, 1000.0), now=1000.0), 1000.0),
            reg.reading("claude", "acct", "m", snap(11, 1300.0), now=1300.0),
            1300.0,
        )
        r_p1 = reg.reading("claude", "acct", "m", snap(95, 1400.0), history=h_proj_base, now=2400.0)
        r_p2 = reg.reading("claude", "acct", "m", snap(20, 1500.0), history=h_proj_base, now=2500.0)
        h_proj_batched = reg.remember(h_proj_base, [r_p1["pools"][0], r_p2["pools"][0]], 2500.0)
        h_proj_seq1 = reg.remember(h_proj_base, r_p1, 2400.0)
        h_proj_seq2 = reg.remember(
            h_proj_seq1,
            reg.reading("claude", "acct", "m", snap(20, 1500.0), history=h_proj_seq1, now=2500.0),
            2500.0,
        )
        self.assertEqual(h_proj_batched, h_proj_seq2)
        self.assertIsNone(reg.rate(h_proj_batched, "acct/account/300", 2501.0))
        self.assertEqual(reg.reading("claude", "acct", "m", _snap([], status="unavailable"), history=h_proj_batched, now=2501.0)["pools"][0]["used"], 20.0)

    def test_delayed_history_only_reading_cannot_promote_reset_cutoff(self):
        reset = 9000.0

        def snap(used, obs, resets_at=reset):
            return _snap([_bucket("account", "account", [_win(300, used, resets_at=resets_at)])], observed_at=obs)

        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["claude", "codex"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        healthy = reg.reading("codex", "c", "m", _snap([_bucket("account", "account", [_win(300, 0, resets_at=reset)])], observed_at=2101.0), now=2101.0)

        # 21. Delayed history-only failed reading cannot promote copied resets_at into a cutoff at now.
        h_900 = reg.remember([], reg.reading("claude", "acct", "m", snap(100, 900.0, resets_at=1050.0), now=900.0), 900.0)
        r_fail_950 = reg.reading("claude", "acct", "m", _snap([], status="unavailable"), history=h_900, now=950.0)
        h_drop_1000 = reg.remember(h_900, reg.reading("claude", "acct", "m", snap(95, 1000.0), now=1000.0), 1000.0)
        for delayed_in in (r_fail_950, r_fail_950["pools"]):
            h_after_delayed = reg.remember(h_drop_1000, delayed_in, 1100.0)
            self.assertEqual(h_after_delayed, h_drop_1000)
            self.assertFalse(council_session.assess(session, {"claude": reg.reading("claude", "acct", "m", _snap([], status="unavailable"), history=h_after_delayed, now=1101.0), "codex": healthy}, 1101.0)["claude"]["eligible"])

    def test_unknown_stale_observation_expires_at_its_own_reset(self):
        reset = 9000.0

        def snap(used, obs, resets_at=reset):
            return _snap([_bucket("account", "account", [_win(300, used, resets_at=resets_at)])], observed_at=obs)

        # 22. Unknown-confidence stale observation with unchanged usage and earlier reset expires at its own reset.
        h_95_long = reg.remember([], reg.reading("claude", "acct", "m", snap(95, 1000.0, resets_at=9000.0), now=1000.0), 1000.0)
        r_same_earlier = reg.reading("claude", "acct", "m", snap(95, 1400.0, resets_at=2500.0), history=h_95_long, now=2400.0)
        h_same_earlier = reg.remember(h_95_long, r_same_earlier, 2400.0)
        r_after_2500 = reg.reading("claude", "acct", "m", _snap([], status="unavailable"), history=h_same_earlier, now=2501.0)
        self.assertEqual(r_after_2500["pools"], [])
        self.assertEqual(reg.remember(h_same_earlier, [], 2501.0), [_cutoff("acct/account/300", 2500.0)])

        # Crossing the 2500 reset between reading() at 2499 and remember() at 2501 still prunes 95%@1000.
        r_cross = reg.reading("claude", "acct", "m", snap(95, 1400.0, resets_at=2500.0), history=h_95_long, now=2499.0)
        self.assertEqual(reg.remember(h_95_long, r_cross, 2501.0), [_cutoff("acct/account/300", 2500.0)])

    def test_malformed_exhausted_flag_does_not_infer_false_drop(self):
        reset = 9000.0

        def snap(used, obs, resets_at=reset):
            return _snap([_bucket("account", "account", [_win(300, used, resets_at=resets_at)])], observed_at=obs)

        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["claude", "codex"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        healthy = reg.reading("codex", "c", "m", _snap([_bucket("account", "account", [_win(300, 0, resets_at=reset)])], observed_at=2101.0), now=2101.0)

        # 23. Estimated reading with malformed exhausted="yes" does not infer a false usage drop in remember().
        h_high_2 = reg.remember(
            reg.remember([], reg.reading("claude", "acct", "m", snap(90, 1000.0), now=1000.0), 1000.0),
            reg.reading("claude", "acct", "m", snap(95, 1300.0), now=1300.0),
            1300.0,
        )
        snap_bad_ex = _snap([_bucket("account", "account", [{"duration_minutes": 300, "used_percent": 10, "resets_at": reset, "exhausted": "yes"}])], observed_at=1400.0)
        r_bad_ex = reg.reading("claude", "acct", "m", snap_bad_ex, history=h_high_2, now=2400.0)
        h_after_bad = reg.remember(h_high_2, r_bad_ex, 2400.0)
        r_fail_bad = reg.reading("claude", "acct", "m", _snap([], status="unavailable"), history=h_after_bad, now=2401.0)
        self.assertGreaterEqual(r_fail_bad["pools"][0]["used"], 95.0)
        self.assertFalse(council_session.assess(session, {"claude": r_fail_bad, "codex": healthy}, 2401.0)["claude"]["eligible"])

    def test_deferred_remember_matches_immediate_across_elapsed_reset(self):
        reset = 9000.0

        def snap(used, obs, resets_at=reset):
            return _snap([_bucket("account", "account", [_win(300, used, resets_at=resets_at)])], observed_at=obs)

        session = {
            "lease": None,
            "failures": {},
            "mandate": {"chairs": ["claude", "codex"], **council_session.MANDATE},
            "cooldowns": {},
            "override": None,
            "reviewers": [],
        }
        healthy = reg.reading("codex", "c", "m", _snap([_bucket("account", "account", [_win(300, 0, resets_at=reset)])], observed_at=2101.0), now=2101.0)

        # 24. Deferred remember() across superseded window's old reset matches immediate remember().
        h_old_100 = reg.remember([], reg.reading("claude", "acct", "m", snap(100, 900.0, resets_at=1050.0), now=900.0), 900.0)
        r_new_95 = reg.reading("claude", "acct", "m", snap(95, 1000.0, resets_at=reset), history=h_old_100, now=1000.0)
        h_imm = reg.remember(h_old_100, r_new_95, 1000.0)
        h_def = reg.remember(h_old_100, r_new_95, 1100.0)
        self.assertEqual(h_imm, h_def)
        r_fail_def = reg.reading("claude", "acct", "m", _snap([], status="unavailable"), history=h_def, now=1101.0)
        self.assertEqual(r_fail_def["pools"][0]["used"], 95.0)
        self.assertFalse(council_session.assess(session, {"claude": r_fail_def, "codex": healthy}, 1101.0)["claude"]["eligible"])

        # 25. Batched measurements across an elapsed old-window reset match sequential immediate remember().
        b_100 = _pool("acct/account/300", 100.0, 1050.0, observed_at=900.0)
        b_95 = _pool("acct/account/300", 95.0, reset, observed_at=1000.0)
        h_batch_seq = reg.remember(reg.remember([], [b_100], 900.0), [b_95], 1000.0)
        h_batch_def = reg.remember([], [b_100, b_95], 1100.0)
        self.assertEqual(h_batch_def, h_batch_seq)

        # 26. Deferred remember() of a proven stale usage drop across an elapsed old-window reset matches immediate.
        h_2050 = reg.remember([], reg.reading("claude", "acct", "m", snap(100, 900.0, resets_at=2050.0), now=900.0), 900.0)
        r_stale_95 = reg.reading("claude", "acct", "m", snap(95, 1000.0, resets_at=reset), history=h_2050, now=2000.0)
        h_stale_imm = reg.remember(h_2050, r_stale_95, 2000.0)
        h_stale_def = reg.remember(h_2050, r_stale_95, 2100.0)
        self.assertEqual(h_stale_def, h_stale_imm)
        r_stale_fail = reg.reading("claude", "acct", "m", _snap([], status="unavailable"), history=h_stale_def, now=2101.0)
        self.assertEqual(r_stale_fail["pools"][0]["used"], 95.0)
        self.assertFalse(council_session.assess(session, {"claude": r_stale_fail, "codex": healthy}, 2101.0)["claude"]["eligible"])

        # Independently prepared stale drop also survives deferred remember() across 2050.
        r_stale_indep = reg.reading("claude", "acct", "m", snap(95, 1000.0, resets_at=reset), now=2000.0)
        self.assertEqual(reg.remember(h_2050, r_stale_indep, 2100.0), h_stale_imm)

    def test_pre_cutoff_batch_items_cannot_override_persisted_last_reset(self):
        reset = 9000.0

        # 27. Pre-cutoff batch items cannot override a persisted last_reset=1050 (flat list or dict-of-lists).
        h_cut_1050 = [_cutoff("acct/account/300", 1050.0)]
        batch_pre = [_pool("acct/account/300", 100.0, reset, observed_at=900.0), _pool("acct/account/300", 20.0, reset, observed_at=1000.0)]
        self.assertEqual(reg.remember(h_cut_1050, batch_pre, 1100.0), h_cut_1050)
        self.assertEqual(
            reg.remember({"acct/account/300": [{"last_reset": 1050.0}]}, [_pool("acct/account/300", 100.0, reset, observed_at=950.0)], 1100.0),
            h_cut_1050,
        )

    def test_negative_measured_usage_preserves_existing_exhaustion(self):
        reset = 9000.0

        # 28. Negative measured usage without independent reset evidence preserves existing exhausted point.
        h_ex_900 = reg.remember([], [_pool("acct/account/300", 100.0, reset, observed_at=900.0)], 900.0)
        self.assertEqual(reg.remember(h_ex_900, [_pool("acct/account/300", -1.0, reset, observed_at=1000.0)], 1000.0), h_ex_900)

    def test_batched_multi_step_histories_match_sequential_remember(self):
        reset = 9000.0

        # 29. Multi-step chronological batch with intervening drop and elapsed reset matches sequential calls.
        b_seq1 = [
            _pool("acct/account/300", 100.0, 1200.0, observed_at=900.0),
            _pool("acct/account/300", 95.0, 1050.0, observed_at=1000.0),
            _pool("acct/account/300", 100.0, reset, observed_at=1100.0),
        ]
        h_s1_seq = reg.remember(
            reg.remember(reg.remember([], [b_seq1[0]], 900.0), [b_seq1[1]], 1000.0),
            [b_seq1[2]],
            1100.0,
        )
        h_s1_seq = reg.remember(h_s1_seq, [], 1300.0)
        self.assertEqual(reg.remember([], b_seq1, 1300.0), h_s1_seq)

        # 30. Superseded high usage in batch cannot establish a false drop after an intervening reset.
        b_seq2 = [
            _pool("acct/account/300", 100.0, 2000.0, observed_at=900.0),
            _pool("acct/account/300", 20.0, 1050.0, observed_at=1000.0),
            _pool("acct/account/300", 95.0, reset, observed_at=1020.0),
        ]
        h_s2_seq = reg.remember(
            reg.remember(reg.remember([], [b_seq2[0]], 900.0), [b_seq2[1]], 1000.0),
            [b_seq2[2]],
            1020.0,
        )
        h_s2_seq = reg.remember(h_s2_seq, [], 1100.0)
        self.assertEqual(reg.remember([], b_seq2, 1100.0), h_s2_seq)

    def test_expired_measurement_still_blocks_delayed_pre_reset_observation(self):
        reset = 9000.0

        # 31. Expired newer measurement still blocks delayed pre-reset observation in remember().
        h_exp_1000 = [_pool("acct/account/300", 95.0, 1050.0, observed_at=1000.0)]
        h_exp_1000 = reg.remember([], h_exp_1000, 1000.0)
        self.assertEqual(
            reg.remember(h_exp_1000, [_pool("acct/account/300", 100.0, reset, observed_at=950.0)], 1100.0),
            [_cutoff("acct/account/300", 1050.0)],
        )

if __name__ == "__main__":
    unittest.main()
