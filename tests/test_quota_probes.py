import io
import json
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council_quota_probes as probes  # noqa: E402


class Proc:
    def __init__(self, *lines, code=0):
        data = "".join((x if isinstance(x, str) else json.dumps(x)) + "\n" for x in lines)
        self.stdin, self.stdout = io.BytesIO(), io.BytesIO(data.encode())
        self.stdin.close = lambda: None  # keep what was sent readable
        self.pid = 1
        self.poll, self.wait = lambda: code, lambda timeout=None: code


def run(member, *procs, local=None, **kwargs):
    if member in ("codex", "claude"):
        procs = (local or Proc(code=2), *procs)
    with mock.patch.object(probes.subprocess, "Popen", side_effect=procs), \
            mock.patch.object(probes, "_kill_tree"):
        return probes.probe_quota(member, "cli", {}, **kwargs)


def reply(ident, response, subtype="success"):
    return {"type": "control_response",
            "response": {"request_id": ident, "subtype": subtype, "response": response}}


class QuotaProbeTests(unittest.TestCase):
    def test_codex_scopes_and_strict_numbers(self):
        part = {"usedPercent": True, "windowDurationMins": 300, "resetsAt": float("nan")}
        limits = {"codex": {"primary": part}, "x": {"primary": part, "normalModelSlug": "m-1"},
                  "y": {"secondary": dict(part, usedPercent=100)}}
        proc = Proc("noise", {"id": 1, "result": {}}, {"method": "note"},
                    {"id": 2, "result": {"rateLimitsByLimitId": limits}})
        snap = run("codex", proc)
        self.assertEqual("live", snap["status"])
        self.assertEqual("ok", snap["auth"]["state"])
        self.assertEqual([("account", []), ("model", ["m-1"]), ("unmapped", [])],
                         [(b["scope"], b["models"]) for b in snap["buckets"]])
        self.assertEqual({"duration_minutes": 300, "used_percent": None, "resets_at": None},
                         snap["buckets"][0]["windows"][0])
        self.assertTrue(snap["buckets"][2]["windows"][0]["exhausted"])
        sent = [json.loads(x)["method"] for x in proc.stdin.getvalue().splitlines()]
        self.assertEqual(["initialize", "initialized", "account/rateLimits/read"], sent)

    def test_gemini_groups_and_zero_turn_requirement(self):
        child = {"id": "3p-5h", "window": "5h", "remaining_fraction": 0.75,
                 "reset_time": "2030-01-01T00:00:00Z"}
        body = {"num_turns": 0, "command": {"name": "usage", "data": {"groups": [
            {"name": "other", "buckets": [child, {"id": "new-5h", "window": "5h"}]}]}}}
        snap = run("gemini", Proc("1.5.20"), Proc(body),
                   models=(None, "claude-x", "gemini-y"))
        [bucket] = snap["buckets"]
        self.assertEqual("unknown", snap["auth"]["state"])
        self.assertEqual(("3p", ["claude-x"]), (bucket["id"], bucket["models"]))
        self.assertEqual((25.0, 1893456000.0), (bucket["windows"][0]["used_percent"],
                                                bucket["windows"][0]["resets_at"]))
        bad = run("gemini", Proc("1.6.0"), Proc(dict(body, num_turns=1)))
        self.assertEqual(("unsupported", None), (bad["status"], bad["observed_at"]))
        self.assertEqual("unsupported", run("gemini", Proc("1.5.19"))["status"])
        denied = run("gemini", Proc("1.5.20"), Proc("Login required", code=1))
        self.assertEqual(("unavailable", "unknown"), (denied["status"], denied["auth"]["state"]))

    def test_metadata_augments_model_mapping_without_another_usage_query(self):
        usage = {"num_turns": 0, "command": {"name": "usage", "data": {"groups": [{
            "buckets": [{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.2}]}]}}}
        model = {"num_turns": 0, "command": {"name": "model", "data": {
            "id": "gemini-current", "effort": "high"}}}
        snap = run("gemini", Proc("1.5.20"), Proc(usage), Proc(model),
                   Proc("gemini-available\tGemini Available"), catalog=True, observe_default=True)
        self.assertEqual(snap["available_models"], ["gemini-available"])
        self.assertEqual((snap["observed_model"], snap["observed_effort"]), ("gemini-current", "high"))
        self.assertEqual(snap["buckets"][0]["models"], ["gemini-current", "gemini-available"])

    def test_claude_usage_and_rejections(self):
        usage = {"rate_limits_available": True, "session": {"model_usage": {}}, "rate_limits": {
            "five_hour": {"utilization": 12, "resets_at": "2030-01-01T00:00:00"},
            "seven_day_opus": {"utilization": 3}, "seven_day_sonnet": None}}
        proc = Proc(reply("init", {"account": "secret"}), reply("usage", usage))
        snap = run("claude", Proc("2.1.332 (Claude Code)"), proc,
                   models=("claude-opus-9", "claude-sonnet-9"))
        self.assertEqual("ok", snap["auth"]["state"])
        self.assertEqual(["account", "seven_day_opus"], [b["id"] for b in snap["buckets"]])
        self.assertEqual(["opus", "claude-opus-9"], snap["buckets"][1]["models"])
        self.assertIsNone(snap["buckets"][0]["windows"][0]["resets_at"])  # no timezone
        self.assertNotIn("secret", json.dumps(snap))
        sent = [json.loads(x)["type"] for x in proc.stdin.getvalue().splitlines()]
        self.assertEqual(["control_request"] * 2, sent)
        for lines in ([{"type": "assistant"}], [reply("init", {}, "error")],
                      [reply("init", {}), reply("usage", dict(usage, session={}))]):
            self.assertNotEqual("live", run("claude", Proc("2.2.0"), Proc(*lines))["status"])

    def test_codex_only_treats_account_auth_rejection_as_expiry(self):
        sentinel = "secret-token-sentinel"
        error = {"code": -32603, "message": "failed to fetch codex rate limits: 401 Unauthorized",
                 "data": {"token": sentinel}}
        init = {"id": 1, "result": {}}
        for reply_id, state in ((1, "unknown"), (2, "expired")):
            prefix = [init] if reply_id == 2 else []
            snap = run("codex", Proc(*prefix, {"id": reply_id, "error": error}))
            self.assertEqual(state, snap["auth"]["state"])
            self.assertNotIn(sentinel, json.dumps(snap))
        for code in (-32601, 429):
            snap = run("codex", Proc(init, {"id": 2, "error": {"code": code, "message": sentinel}}))
            self.assertEqual("unknown", snap["auth"]["state"])
        snap = run("codex", Proc(init, {"id": 2, "result": {}}))
        self.assertEqual(("unsupported", "ok"), (snap["status"], snap["auth"]["state"]))

    def test_claude_local_expiry_requires_confirmation_from_usage(self):
        local = {"loggedIn": True, "authMethod": "claude.ai", "loginExpiresAt": "2020-01-01T00:00:00Z"}
        sentinel = "secret-token-sentinel"
        no_limits = {"rate_limits_available": False, "error": sentinel}
        available = {"rate_limits_available": True, "session": {"model_usage": {}},
                     "rate_limits": {"five_hour": {"utilization": 0}}}
        rejected = reply("usage", {}, "error")
        rejected["response"]["error"] = f"API Error: 401 OAuth token has expired. {sentinel}"
        for usage, state, code in ((reply("usage", no_limits), "unknown", "local_expiry_unconfirmed"),
                                   (reply("usage", available), "ok", "account_verified"),
                                   (rejected, "expired", "credential_rejected")):
            proc = Proc(reply("init", {}), usage)
            snap = run("claude", Proc("2.1.333"), proc, local=Proc(local))
            self.assertEqual((state, code), (snap["auth"]["state"], snap["auth"]["reason_code"]))
            self.assertEqual(state == "expired", snap["status"] == "auth")
            self.assertIn(b'"skip_behaviors": true', proc.stdin.getvalue())
            self.assertNotIn(sentinel, json.dumps(snap))

    def test_failures_are_sanitized(self):
        self.assertEqual("unsupported", run("ollama")["status"])
        for proc in (OSError("secret"), Proc({"id": 1, "error": {"message": "secret"}}), Proc()):
            snap = run("codex", proc)
            self.assertEqual("unavailable", snap["status"])
            self.assertNotIn("secret", json.dumps(snap))

    def test_timeout_kills_process_tree(self):
        released, proc = threading.Event(), Proc(code=None)
        proc.stdout.readline = lambda *_: released.wait(5) and b""
        with mock.patch.object(probes.subprocess, "Popen", side_effect=[Proc(code=2), proc]), \
                mock.patch.object(probes, "_kill_tree", side_effect=lambda _: released.set()) as kill:
            snap = probes.probe_quota("codex", "cli", {}, timeout=0.05)
        self.assertEqual("probe timed out", snap["reason"])
        self.assertEqual("unknown", snap["auth"]["state"])
        kill.assert_called_once_with(proc)
