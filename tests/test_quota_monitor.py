"""Live quota readings with scripted probes and a fake clock. No CLI is started."""
from __future__ import annotations

import json
import queue
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council_quota_monitor as monitor  # noqa: E402
from council_session import _reading, assess  # noqa: E402

WAIT = 10


class Probe:
    """Each call waits for the test to answer it."""

    def __init__(self):
        self.calls = queue.Queue()

    def __call__(self, name):
        answer = queue.Queue()
        self.calls.put((name, answer))
        result = answer.get(timeout=WAIT)
        if isinstance(result, Exception):
            raise result
        return result

    def next(self):
        return self.calls.get(timeout=WAIT)


class QuotaMonitorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder, self.now, self.probe, self.logged = Path(tmp.name), 1_000_000.0, Probe(), []
        self.addCleanup(lambda: [t.join(WAIT) for t in threading.enumerate() if t.name.startswith("quota-")])
        self.quota = self.make()

    def make(self, **members):
        made = monitor.QuotaMonitor(self.folder, members or {"claude": {"account": "c", "model": "sonnet"}}, self.probe,
                                    clock=lambda: self.now, log=self.logged.append)
        self.addCleanup(made.close)
        return made

    def live(self, used, resets_in=9000, **bucket):
        bucket = {"id": "account", "label": "Account", "scope": "account", "models": [], **bucket}
        return {"status": "live", "observed_at": self.now, "source": "test",
                "auth": {"state": "valid", "reason_code": None},
                "buckets": [{**bucket, "windows": [{"duration_minutes": 300, "used_percent": used, "exhausted": False,
                                                    "resets_at": self.now + resets_in}]}]}

    def settle(self, quota=None):
        for thread in threading.enumerate():
            if thread.name.startswith("quota-"):
                thread.join(WAIT)

    def observe(self, answer, name="claude"):
        """One due reading, its probe's answer, and the reading that follows."""
        self.quota.reading(name)
        asked, reply = self.probe.next()
        self.assertEqual(asked, name)
        reply.put(answer)
        self.settle()
        return self.quota.reading(name)

    def probes_after(self, seconds):
        self.now += seconds
        self.quota.reading("claude")
        try:
            _, reply = self.probe.calls.get(timeout=.2)
        except queue.Empty:
            return False
        reply.put(self.live(10))
        self.settle()
        return True

    def test_first_reading_does_not_wait_and_is_unknown(self):
        self.assertEqual(self.quota.reading("claude"), {"auth": "ok", "pools": []})
        self.quota.reading("claude")  # the same probe is still running
        _, reply = self.probe.next()
        reply.put(self.live(42))
        self.settle()
        pool, = self.quota.reading("claude")["pools"]
        self.assertEqual((pool["id"], pool["used"], pool["confidence"]), ("c/account/300", 42, "measured"))
        self.assertTrue(self.probe.calls.empty())

    def test_real_snapshot_shapes_reach_the_session(self):
        cases = {"codex": ("gpt-6-luna", {"id": "codex", "scope": "account"}),
                 "gemini": ("gemini-4-hydrogen-low", {"id": "gemini", "scope": "group",
                                                      "models": ["gemini-4-hydrogen-low", "gemini-4-neon-high"]}),
                 "claude": ("sonnet", {"id": "account", "scope": "account"})}
        self.quota = self.make(**{n: {"account": n, "model": m} for n, (m, _) in cases.items()})
        readings = {n: self.observe(self.live(95 if n == "codex" else 20, **b), n) for n, (_, b) in cases.items()}
        rows = assess({"lease": None, "cooldowns": {}, "failures": {},
                       "mandate": {"chairs": list(cases), "soft_percent": 90, "margin_percent": 5}}, readings, self.now)
        self.assertEqual({n: (r["eligible"], r["kind"], r["confidence"]) for n, r in rows.items()},
                         {"codex": (False, "quota", "measured"), "gemini": (True, "", "measured"),
                          "claude": (True, "", "measured")})

    def test_a_reading_is_reused_for_three_minutes(self):
        self.observe(self.live(10))
        self.assertFalse(self.probes_after(179))
        self.assertTrue(self.probes_after(1))

    def test_a_reading_near_or_over_the_threshold_is_reused_for_one_minute(self):
        self.observe(self.live(91))
        self.assertFalse(self.probes_after(59))
        self.assertTrue(self.probes_after(1))

    def test_a_fast_rise_is_watched_before_it_reaches_the_threshold(self):
        self.observe(self.live(40))
        self.now += 400
        self.observe(self.live(75))  # 35 points in 400 seconds: 90% is about three minutes away
        self.assertFalse(self.probes_after(59))
        self.assertTrue(self.probes_after(1))

    def test_a_failed_probe_keeps_the_last_reading_and_waits_a_minute(self):
        for failure in (OSError("secret text"), {"status": "unavailable", "buckets": []}, None):
            with self.subTest(failure=failure):
                self.setUp()
                self.observe(self.live(42))
                self.now += 180
                reading = self.observe(failure)
                self.assertEqual((reading["auth"], reading["pools"][0]["used"]), ("ok", 42))
                self.assertNotIn("error", reading)
                self.assertFalse(self.probes_after(59))
                self.assertTrue(self.probes_after(1))
                self.assertNotIn("secret", " ".join(self.logged))

    def test_an_expired_login_lasts_until_a_live_reading(self):
        expired = {"status": "auth", "buckets": [], "auth": {"state": "expired", "reason_code": "signed_out"}}
        self.observe(self.live(42))
        self.now += 180
        self.assertEqual(self.observe(expired)["auth"], "expired")
        self.now += 60
        reading = _reading(self.observe(OSError()))  # as the engine takes it
        row = assess({"lease": None, "cooldowns": {}, "failures": {},
                      "mandate": {"chairs": ["claude"], "soft_percent": 90, "margin_percent": 5}},
                     {"claude": reading}, self.now)["claude"]
        self.assertEqual((row["eligible"], row["kind"]), (False, "auth"))
        self.now += 60
        self.assertEqual(self.observe(self.live(43))["auth"], "ok")

    def test_a_hung_probe_is_replaced_and_its_late_answer_ignored(self):
        self.quota.reading("claude")
        _, hung = self.probe.next()
        self.now += 60
        self.quota.reading("claude")
        self.assertTrue(self.probe.calls.empty())
        self.now += 1
        self.quota.reading("claude")
        _, second = self.probe.next()
        second.put(self.live(50))
        while not self.quota.reading("claude")["pools"]:
            pass
        self.now += 1
        hung.put(self.live(99))
        self.settle()
        self.assertEqual(self.quota.reading("claude")["pools"][0]["used"], 50)

    def test_refresh_ignores_a_probe_that_began_earlier(self):
        self.quota.reading("claude")
        _, early = self.probe.next()
        answers = []
        waiting = threading.Thread(target=lambda: answers.append(self.quota.refresh("claude", WAIT)))
        waiting.start()
        early.put(self.live(10))
        _, fresh = self.probe.next()
        self.assertEqual(answers, [])
        self.now += 1
        fresh.put(self.live(95))
        waiting.join(WAIT)
        self.assertEqual((answers, self.quota.reading("claude")["pools"][0]["used"]), ([True], 95))

    def test_refresh_replaces_a_probe_that_hangs_while_it_waits(self):
        answers = []
        waiting = threading.Thread(target=lambda: answers.append(self.quota.refresh("claude", WAIT)))
        waiting.start()
        _, hung = self.probe.next()
        self.now += 61
        self.probe.next()[1].put(self.live(50))
        waiting.join(WAIT)
        hung.put(None)
        self.assertEqual(answers, [True])

    def test_a_reset_is_probed_at_once_and_only_once(self):
        self.observe(self.live(95, resets_in=30))
        self.now += 29
        self.quota.reading("claude")
        self.assertTrue(self.probe.calls.empty())
        self.now += 2
        self.assertIsNone(self.observe(None)["pools"][0]["used"])
        self.assertFalse(self.probes_after(59))
        self.assertTrue(self.probes_after(1))

    def test_a_live_answer_without_the_models_pools_does_not_hide_exhaustion(self):
        self.observe(self.live(95))
        self.now += 60
        reading = self.observe(self.live(5, scope="model", models=["another-model"]))
        self.assertEqual(reading["pools"][0]["used"], 95)
        self.assertFalse(self.probes_after(59))
        self.assertTrue(self.probes_after(1))

    def test_a_clock_that_moves_back_does_not_stop_the_probes(self):
        self.observe(self.live(10))
        self.assertTrue(self.probes_after(-3600))
        self.quota.refresh("claude", 0)
        self.assertTrue(self.probe.calls.empty())  # no time to wait, so nothing is started

    def test_close_wakes_a_waiting_refresh_and_stops_all_writes(self):
        answers = []
        waiting = threading.Thread(target=lambda: answers.append(self.quota.refresh("claude", WAIT)))
        waiting.start()
        _, late = self.probe.next()
        self.quota.close()
        waiting.join(WAIT)
        late.put(self.live(42))
        self.settle()
        self.assertEqual((answers, list(self.folder.iterdir())), ([False], []))

    def test_refresh_reports_failure_timeout_and_close(self):
        answers = []
        waiting = threading.Thread(target=lambda: answers.append(self.quota.refresh("claude", WAIT)))
        waiting.start()
        self.probe.next()[1].put(None)
        waiting.join(WAIT)
        self.assertEqual(answers, [False])
        self.assertFalse(self.quota.refresh("claude", .05))
        self.quota.close()
        self.assertFalse(self.quota.refresh("claude", WAIT))
        self.probe.next()[1].put(None)
        self.settle()
        self.now += 999
        self.quota.reading("claude")
        self.assertTrue(self.probe.calls.empty())

    def test_members_on_one_account_share_what_either_observes(self):
        self.quota = self.make(claude={"account": "one", "model": "sonnet"}, agy={"account": "one", "model": "sonnet"})
        self.observe(self.live(40))
        self.observe(self.live(40), "agy")
        self.now += 180
        self.observe(self.live(80))
        self.assertGreaterEqual(self.quota.reading("agy")["pools"][0]["used"], 80)
        self.probe.next()[1].put(None)

    def test_history_survives_a_restart_and_a_damaged_file_does_not_matter(self):
        self.observe(self.live(42))
        self.now += 5
        self.quota = self.make()
        pool, = self.quota.reading("claude")["pools"]
        self.assertGreaterEqual(pool["used"], 42)
        self.assertNotEqual(pool["confidence"], "measured")
        self.probe.next()[1].put(None)
        self.settle()
        for damage in ("{", "{}", "[1, {\"id\": 3}]"):
            self.quota.path.write_text(damage, encoding="utf-8")
            self.quota = self.make()
            self.assertEqual(self.observe(self.live(7))["pools"][0]["used"], 7)

    def test_a_failed_save_is_logged_and_loses_nothing(self):
        with mock.patch("council_quota_monitor.os.replace", side_effect=OSError("disk full")):
            reading = self.observe(self.live(42))
        self.assertEqual(reading["pools"][0]["used"], 42)
        self.assertIn("not saved", self.logged[0])
        self.assertEqual(list(self.folder.iterdir()), [])
        self.now += 180
        self.observe(self.live(43))
        self.assertTrue(json.loads(self.quota.path.read_text(encoding="utf-8")))

    def test_members_need_an_account_and_a_model(self):
        for row in ({"account": "c", "model": ""}, {"account": " ", "model": "m"}, {"account": "c"}):
            with self.subTest(row=row), self.assertRaises(ValueError):
                self.make(claude=row)


if __name__ == "__main__":
    unittest.main()
