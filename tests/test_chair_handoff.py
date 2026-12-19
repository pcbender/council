"""Chair ledger and failover tests with stub members (no real CLI or network is used)."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import council  # noqa: E402
import council_quota_probes as probes  # noqa: E402
import policy_gate  # noqa: E402

PASS = '```json\n{"verdict": "pass", "findings": []}\n```'


AUTH_SENTINEL = "test-secret-token-do-not-publish"
AUTH_PROVIDER = r'''
import json
import sys
import time

mode, sentinel, *args = sys.argv[1:]
if args == ["login", "status"]:
    if mode == "expired":
        print("Not logged in", file=sys.stderr)
        print(sentinel, file=sys.stderr)
        sys.exit(1)
    print("Logged in using ChatGPT", file=sys.stderr)
elif args == ["auth", "status"]:
    print(json.dumps({"loggedIn": mode != "expired", "authMethod": "claude.ai", "token": sentinel}))
    sys.exit(int(mode == "expired"))
elif args[:1] == ["app-server"]:
    for line in sys.stdin:
        request = json.loads(line)
        if request.get("id") == 1:
            print(json.dumps({"id": 1, "result": {}}), flush=True)
        if request.get("method") == "account/rateLimits/read":
            if mode == "timeout":
                time.sleep(30)
            if mode == "unsupported":
                response = {"error": {"code": -32601, "message": sentinel}}
            else:
                response = {"result": {"rateLimits": {"primary": {
                    "windowDurationMins": 300, "usedPercent": 0}}}}
            print(json.dumps({"id": request["id"], **response}), flush=True)
else:
    sys.exit(2)
'''


def sh(cwd, *args):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


class ChairHandoffTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        (root / "elsewhere").mkdir()
        env = {k: str(root / "elsewhere") for k in ("TEMP", "TMP", "TMPDIR")}
        env["COUNCIL_STATE_PATH"] = str(root / "state.json")
        env_patch = patch.dict(os.environ, env)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.repo = root / "repo"
        self.repo.mkdir()
        sh(self.repo, "git", "init", "-q", "-b", "main")
        sh(self.repo, "git", "config", "user.email", "t@t")
        sh(self.repo, "git", "config", "user.name", "t")
        (self.repo / ".gitignore").write_text(".council/\n")
        (self.repo / "a.txt").write_text("a\n")
        sh(self.repo, "git", "add", ".")
        sh(self.repo, "git", "commit", "-qm", "init")
        sh(self.repo, "git", "checkout", "-q", "-b", "claude/work")
        self.run_dir = self.repo / ".council" / "runs" / "h1"
        self.run_dir.mkdir(parents=True)
        (self.run_dir / "brief.md").write_text("question\n")
        (self.run_dir / "task.md").write_text("# Task\n\n## Allowed paths\n- src/**\n")
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)

        config = json.loads(json.dumps(council.DEFAULT_CONFIG))
        config["delegates"] = {}
        patches = [patch.object(council, "load_config", return_value=config),
                   patch.object(council, "probe_quota", return_value=council._quota_unavailable(
                       "unsupported", "stub quota probe"))]
        for adapter in council.ADAPTERS.values():
            patches += [patch.object(adapter, "executable", return_value="stub"),
                        patch.object(adapter, "check_auth", return_value="stub auth")]
        self.answer = PASS
        patches.append(patch.object(council, "run_member", side_effect=self.fake_member))
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def fake_member(self, name, prompt_file, workspace, out_dir, cfg, timeout, write=False, **kwargs):
        if write:
            (workspace / "src").mkdir(exist_ok=True)
            (workspace / "src" / f"{name}.py").write_text("x = 1\n")
        return council.RunResult(member=name, ok=True, text=self.answer, exit_code=0)

    # -- helpers -----------------------------------------------------------
    def cli(self, *argv):
        out = io.StringIO()
        with patch.object(sys, "argv", ["council.py", *map(str, argv)]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = council.main()
        return code, out.getvalue()

    def ok(self, *argv):
        code, out = self.cli(*argv)
        self.assertEqual(code, 0, out)
        return out

    def refused(self, text, *argv):
        code, out = self.cli(*argv)
        self.assertEqual(code, 2, out)
        self.assertIn(text, out)

    def chair(self, action, *extra):
        return ("chair", action, "--dir", self.run_dir, *extra)

    def own(self, chair="claude", epoch=1):
        return ("--chairman", chair, "--epoch", epoch)

    def run_cmd(self, kind, member, chair="claude", epoch=1):
        return (kind, "--member", member, "--brief", self.run_dir / "brief.md", *self.own(chair, epoch))

    def task(self, member, chair="claude", epoch=1, *extra):
        return ("task", "--member", member, "--brief", self.run_dir / "task.md", *self.own(chair, epoch), *extra)

    def gate(self, chair="claude", epoch=1):
        return ("gate", "--dir", self.run_dir, *self.own(chair, epoch))

    def init(self, *extra):
        self.ok(*self.chair("init", "--chairman", "claude", *extra))

    def offer(self, to="codex", chair="claude", epoch=1):
        return self.ok(*self.chair("offer", *self.own(chair, epoch), "--to", to, "--user-confirmed"))

    def accept(self, who="codex", epoch=1, *extra):
        offer_id = (self.ledger()["offer"] or {}).get("id")
        token = ("--offer", offer_id) if offer_id and "--offer" not in extra else ()
        return self.chair("accept", *self.own(who, epoch), "--user-confirmed", *token, *extra)

    def ledger(self):
        return json.loads((self.run_dir / "chair.json").read_text(encoding="utf-8"))

    def status(self):
        return json.loads(self.ok(*self.chair("status", "--json")))

    @contextlib.contextmanager
    def auth_providers(self, modes):
        actual_popen = subprocess.Popen

        def spawn(argv, **kwargs):
            if argv[0] in modes:
                argv = [sys.executable, "-c", AUTH_PROVIDER, modes[argv[0]], AUTH_SENTINEL, *argv[1:]]
            return actual_popen(argv, **kwargs)

        def probe(member, executable, env, **kwargs):
            if member not in modes:
                return council._quota_unavailable("unsupported", "stub quota probe")
            return probes.probe_quota(member, member, env, **kwargs)

        with patch.object(probes.subprocess, "Popen", side_effect=spawn), \
                patch.object(council, "probe_quota", side_effect=probe) as run_probe:
            yield run_probe

    def test_expired_login_refuses_read_and_write_before_creating_artifacts(self):
        self.init()

        def artifacts():  # the ledger only gains blocked-step records (checked below)
            return {path.name: path.read_bytes() for path in self.run_dir.iterdir()
                    if path.is_file() and path.name != "chair.json"}

        before = artifacts()
        state = Path(os.environ["COUNCIL_STATE_PATH"])
        with self.auth_providers({"codex": "expired", "claude": "expired"}) as probe:
            self.refused("Stale", *self.run_cmd("consult", "codex", epoch=0))
            probe.assert_not_called()
            for argv in (self.run_cmd("consult", "codex"), (*self.run_cmd("review", "codex"), "--ignore-quota"),
                         self.task("codex")):
                with self.subTest(command=argv[0]):
                    code, output = self.cli(*argv)
                    self.assertEqual(2, code, output)
                    self.assertIn("AUTH: codex: no local subscription login", output)
                    self.assertIn("codex login", output)
                    self.assertNotIn(AUTH_SENTINEL, output)
            _, text = self.cli("check")
            self.assertIn("auth-expired", text)
            self.assertIn("claude auth login", text)
            _, output = self.cli("check", "--json")
            self.assertNotIn(AUTH_SENTINEL, text + output)
            rows = {row["name"]: row for row in json.loads(output)["members"]}
            for member, source in (("codex", "codex login status"), ("claude", "claude auth status")):
                auth = rows[member]["auth"]
                self.assertEqual(("auth-expired", "auth"), (rows[member]["status"], rows[member]["quota"]["status"]))
                self.assertEqual({"member": member, "state": "expired", "source": source,
                                  "reason_code": "signed_out", "observed_at": auth["observed_at"]}, auth)
        self.assertEqual(before, artifacts())
        self.assertEqual(([], []), (self.ledger()["ops"], self.ledger()["authors"]))
        self.assertEqual(["consult", "review", "task"], [b["kind"] for b in self.ledger()["blocks"]])
        # Only sanitized auth evidence is persisted, so the block survives until a fresh login.
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertNotIn(AUTH_SENTINEL, json.dumps(saved))
        self.assertEqual(set(saved["auth"]), {"codex", "claude"})
        for record in saved["auth"].values():
            self.assertEqual(set(record), {"state", "observed_at", "since", "source", "reason_code"})
            self.assertEqual((record["state"], record["reason_code"]), ("expired", "signed_out"))
        self.assertEqual(saved["history"], [])
        self.assertFalse((self.repo / ".council" / "worktrees").exists())

    def test_expired_required_reviewer_blocks_task_using_shared_deadline(self):
        self.ok(*self.chair("init", "--chairman", "gemini", "--reviewers", "claude", "--votes", 1))
        with self.auth_providers({"codex": "ok", "claude": "expired"}) as probe:
            self.refused("AUTH: claude: no local subscription login", *self.task("codex", "gemini"), "--ignore-quota")
        self.assertCountEqual(["codex", "claude"], [call.args[0] for call in probe.call_args_list])
        self.assertEqual(1, len({call.kwargs["deadline"] for call in probe.call_args_list}))
        self.assertEqual([], self.ledger()["ops"])
        self.assertEqual([], self.ledger()["authors"])
        self.assertFalse((self.repo / ".council" / "worktrees").exists())

    def test_auth_override_and_inconclusive_probes_allow_dispatch(self):
        for mode in ("unsupported", "timeout", "expired"):
            with self.subTest(mode=mode), self.auth_providers({"codex": mode}) as probe, \
                    patch.object(council, "PROBE_TIMEOUT", 1):
                flags = ("--ignore-auth",) if mode == "expired" else ()
                self.ok("consult", "--member", "codex", "--brief", self.run_dir / "brief.md", *flags)
                probe.assert_called_once()
                self.assertEqual(PASS, (self.run_dir / "codex.md").read_text(encoding="utf-8"))
        with self.auth_providers({"codex": "expired"}) as probe:
            self.ok("consult", "--member", "codex", "--brief", self.run_dir / "brief.md",
                    "--ignore-quota", "--ignore-auth")
            probe.assert_not_called()

    def test_refused_dispatch_and_task_have_distinct_status(self):
        result = council.RunResult(member="codex", ok=False, refused=True, exit_code=1,
                                   notes=["The provider refused this brief. Rephrase it before dispatching again."])
        with patch.object(council, "run_member", return_value=result):
            for kind in ("ask", "consult", "review", "task"):
                brief = "task.md" if kind == "task" else "brief.md"
                code, output = self.cli(kind, "--member", "codex", "--brief", self.run_dir / brief)
                self.assertEqual(1, code, output)
                self.assertIn("codex: REFUSED", output)
                self.assertIn("Rephrase", output)
        self.assertEqual("REFUSED", json.loads((self.run_dir / "codex.task.json").read_bytes())["status"])
        self.assertEqual({}, council.load_state()["cooldowns"])

    # -- untimed auth blocks (route) ---------------------------------------------
    def report_auth(self, member):
        self.ok("chair", "report", "--member", member, "--reason", "auth")

    def test_auth_block_lasts_until_fresh_positive_evidence(self):
        self.init()
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.run_cmd("consult", "codex"))
        self.assertIsNotNone(council.auth_block("codex"))
        with self.auth_providers({}):  # inconclusive probe: the confirmed block stays
            code, out = self.cli(*self.run_cmd("consult", "codex"))
            self.assertEqual(2, code, out)
            self.assertIn("check --chairman <chair>", out)
            self.ok(*self.run_cmd("consult", "codex"), "--ignore-auth")
        self.assertIsNone(council.auth_block("codex"))  # that run succeeded: positive evidence
        self.report_auth("codex")
        with self.auth_providers({"codex": "ok"}):  # a fresh login is confirmed by the probe
            self.ok(*self.run_cmd("consult", "codex"))
        self.assertIsNone(council.auth_block("codex"))

    def test_check_shows_a_stored_block_and_clear_cooldown_vouches(self):
        self.report_auth("gemini")
        with self.auth_providers({}):
            rows = {r["name"]: r for r in json.loads(self.ok("check", "--json"))["members"]}
        self.assertEqual("auth-expired", rows["gemini"]["status"])
        self.assertEqual("user_reported", rows["gemini"]["auth_block"]["reason_code"])
        self.assertIn("agy", rows["gemini"]["detail"])
        self.ok("check", "--no-quota", "--clear-cooldown", "gemini")
        self.assertIsNone(council.auth_block("gemini"))

    def test_auth_report_is_untimed(self):
        self.refused("does not apply to auth", "chair", "report", "--member", "codex", "--reason", "auth",
                     "--minutes", "5")
        self.report_auth("codex")
        self.assertEqual({}, council.load_state()["cooldowns"])
        self.assertEqual("expired", council.load_state()["auth"]["codex"]["state"])

    def test_expired_reviewers_count_against_the_vote_requirement(self):
        self.init("--votes", "1")
        self.report_auth("codex")
        with self.auth_providers({}):
            code, out = self.cli(*self.task("gemini"))  # codex is the only reviewer left
        self.assertEqual(2, code, out)
        self.assertIn("AUTH: codex", out)
        self.assertFalse((self.repo / ".council" / "worktrees").exists())

    def test_gate_names_review_capacity_lost_to_expired_logins(self):
        self.stage_change()
        self.init("--votes", "1")
        self.report_auth("codex")
        self.report_auth("gemini")
        code, out = self.cli(*self.gate())
        self.assertEqual(1, code, out)
        self.assertIn("review capacity lost to expired logins", out)
        self.assertIn("codex login", out)
        # A pass already bound to this diff still counts after its reviewer's login expires.
        self.ok("check", "--no-quota", "--clear-cooldown", "codex")
        self.ok(*self.run_cmd("review", "codex"))
        self.report_auth("codex")
        self.ok(*self.gate())

    # -- blocked steps (resume) -------------------------------------------------
    def blocks(self):
        return self.ledger().get("blocks", [])

    def resume(self, block, *extra, chair="claude", epoch=1):
        return self.chair("resume", *self.own(chair, epoch), "--block", block, *extra)

    def stored(self, block_id):
        """The dispatch argv `chair resume` stored, minus the interpreter and script path."""
        argv = next(b for b in self.blocks() if b["id"] == block_id)["cleared"]["argv"]
        self.assertEqual(["python", str(council.HERE / "council.py")], argv[:2])
        return argv[2:]

    def printed(self, block_id, chair="claude", epoch=1):
        """The command `chair resume` prints: it names only the block and replays the stored argv."""
        command = next(b for b in self.blocks() if b["id"] == block_id)["cleared"]["command"]
        self.assertIn(f"chair dispatch --dir '{self.run_dir}' --block {block_id}", command)
        return self.chair("dispatch", *self.own(chair, epoch), "--block", block_id)

    def test_preflight_block_is_recorded_and_resumed_once(self):
        self.init()
        with self.auth_providers({"codex": "expired"}):
            for _ in range(2):  # a repeat refusal of the identical step reuses its record
                code, out = self.cli(*self.run_cmd("consult", "codex"), "--tier", "deep")
                self.assertEqual(2, code, out)
                self.assertIn("AUTH: codex", out)
                self.assertIn("chair resume", out)
            self.assertEqual([], self.ledger()["ops"])
            [block] = self.blocks()
            self.assertEqual(("consult", "codex", ["codex"], "preflight", "open"),
                             (block["kind"], block["member"], block["blocking"], block["phase"], block["status"]))
            self.assertEqual({"workspace": str(self.repo), "tier": "deep"}, block["options"])
            self.assertNotIn(AUTH_SENTINEL, json.dumps(self.ledger()))
            report = self.status()
            self.assertEqual([block["id"]], [b["id"] for b in report["blocked"]])
            self.assertTrue(any(f"--block {block['id']}" in c for c in report["next_commands"]))
            self.refused("stays blocked", *self.resume(block["id"]))
        self.assertEqual("open", self.blocks()[0]["status"])
        with self.auth_providers({"codex": "ok"}):
            out = self.ok(*self.resume(block["id"]))
            self.assertIn(f"chair dispatch --dir '{self.run_dir}' --block {block['id']}", out)
            self.assertEqual(["--tier=deep", f"--block={block['id']}", "--chairman=claude", "--epoch=1"],
                             self.stored(block["id"])[-4:])
            self.refused("already cleared", *self.resume(block["id"]))
            self.ok(*self.run_cmd("consult", "codex"), "--tier", "deep")  # no --block: claims nothing
            self.assertEqual("cleared", self.blocks()[0]["status"])
            self.refused("not blocked step", *self.run_cmd("consult", "codex"), "--block", block["id"])
            self.ok(*self.printed(block["id"]))
            self.refused("already resolved", *self.printed(block["id"]))  # a replay never runs twice
        [block] = self.blocks()
        op = self.ledger()["ops"][-1]
        self.assertEqual(("resolved", op["id"], block["id"]),
                         (block["status"], block["replaced_by"], op["resumes"]))
        self.assertEqual("account_verified", block["cleared"]["evidence"][0]["reason_code"])
        self.assertEqual([], self.status()["blocked"])

    def test_resume_needs_positive_evidence_or_a_recorded_acknowledgement(self):
        self.init()
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.run_cmd("consult", "codex"))
        block = self.blocks()[0]["id"]
        with self.auth_providers({}):  # the probe cannot tell
            self.refused("--acknowledge", *self.resume(block))
            self.refused("needs a note", *self.resume(block, "--acknowledge", " "))
            self.ok(*self.resume(block, "--acknowledge", "user ran codex login and it worked"))
            self.ok(*self.printed(block))  # the acknowledgement admits the dispatch too
        cleared = self.blocks()[0]["cleared"]
        self.assertEqual({"members": ["codex"], "note": "user ran codex login and it worked"},
                         cleared["acknowledged"])
        self.assertIsNone(council.auth_block("codex"))

    def test_user_vouch_counts_as_positive_evidence(self):
        self.init()
        self.report_auth("codex")
        with self.auth_providers({}):
            self.refused("AUTH: codex", *self.run_cmd("consult", "codex"))
            self.ok("check", "--no-quota", "--clear-cooldown", "codex")
            self.ok(*self.resume(self.blocks()[0]["id"]))
        self.assertIsNone(self.blocks()[0]["cleared"]["acknowledged"])

    def test_login_decision_never_trusts_older_evidence(self):
        block = {"blocking": ["codex"], "reasons": [{"member": "codex", "observed_at": 100.0}]}

        def ev(state, reason, at):
            return {"member": "codex", "state": state, "source": "t", "reason_code": reason, "observed_at": at}

        def stored(state, at):
            return {"auth": {"codex": {"state": state, "observed_at": at, "source": "t", "reason_code": "x"}}}

        decide = council.login_decision
        expired, ok, unknown = ev("expired", "signed_out", 200.0), ev("ok", "account_verified", 200.0), \
            ev("unknown", "inconclusive", 200.0)
        self.assertTrue(decide(block, {"codex": expired}, stored("ok", 300.0), "ack")[1])  # fresh expiry wins
        self.assertTrue(decide(block, {"codex": ok}, stored("expired", 300.0), None)[1])  # a newer expiry
        self.assertFalse(decide(block, {"codex": ok}, stored("expired", 100.0), None)[1])
        self.assertFalse(decide(block, {"codex": unknown}, stored("ok", 150.0), None)[1])  # vouched after
        self.assertTrue(decide(block, {"codex": unknown}, stored("expired", 150.0), "ack")[1])  # expired again
        self.assertFalse(decide(block, {"codex": unknown}, stored("expired", 100.0), "ack")[1])
        self.assertTrue(decide(block, {"codex": unknown}, stored("expired", 100.0), None)[1])

    def test_changed_inputs_need_supersede(self):
        self.stage_change()
        self.init("--votes", "1")
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.run_cmd("review", "codex"))
        block = self.blocks()[0]["id"]
        with self.auth_providers({"codex": "ok"}):
            self.ok(*self.resume(block))
            (self.repo / "c.txt").write_text("c\n")
            sh(self.repo, "git", "add", "c.txt")  # the change moves after clearance
            self.refused("staged change under review moved", *self.printed(block))
        self.refused("does not combine", *self.resume(block, "--supersede", "x", "--acknowledge", "y"))
        self.ok(*self.resume(block, "--supersede", "a new review of the moved change replaces it"))
        self.assertEqual("superseded", self.blocks()[0]["status"])
        self.refused("already superseded", *self.resume(block))
        self.refused("already superseded", *self.printed(block))
        self.assertEqual([], self.status()["blocked"])

    def test_preflight_blocked_task_leaves_no_worktree_and_resumes_on_its_base(self):
        self.init("--votes", "1")
        base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True,
                              text=True, check=True).stdout.strip()
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.task("codex", "claude", 1, "--task-id", "step one"))
        [block] = self.blocks()
        self.assertEqual(("task", "step-one-codex", False, base),
                         (block["kind"], block["unit"], block["continued"], block["base_sha"]))
        self.assertEqual(([], []), (self.ledger()["ops"], self.ledger()["authors"]))
        self.assertFalse((self.repo / ".council" / "worktrees").exists())
        (self.repo / "a.txt").write_text("moved\n")
        sh(self.repo, "git", "commit", "-qam", "the branch moves on")
        with self.auth_providers({"codex": "ok"}):
            out = self.ok(*self.resume(block["id"]))
            self.assertIn("chair dispatch", out)
            argv = self.stored(block["id"])
            self.assertIn("--task-id=step one", argv)  # stored as one argument; never re-quoted
            self.assertIn(f"--base={base}", argv)
            self.assertNotIn("--continue", argv)
            self.ok(*self.printed(block["id"]))
        self.assertEqual("resolved", self.blocks()[0]["status"])
        self.assertEqual(base, self.ledger()["ops"][0]["base_sha"])

    def test_runtime_auth_task_is_reconciled_before_it_resumes(self):
        self.init("--votes", "1")

        def expired(name, prompt_file, workspace, *args, **kwargs):
            self.fake_member(name, prompt_file, workspace, None, None, 0, write=True)  # wrote, then failed
            return council.RunResult(member=name, ok=False, exit_code=1, auth_problem=True)

        with patch.object(council, "run_member", side_effect=expired):
            code, out = self.cli(*self.task("gemini"))
        self.assertEqual(1, code, out)
        self.assertIn("chair resume", out)
        [block] = self.blocks()
        op = self.ledger()["ops"][0]
        self.assertEqual(("running", op["id"], block["id"], True),
                         (block["phase"], block["op"], op["block"], block["continued"]))
        self.assertEqual("runtime_unconfirmed", block["reasons"][0]["reason_code"])
        # Same epoch, yet the write may have landed: it needs reconciliation first.
        self.assertEqual([op["id"]], [o["id"] for o in self.status()["needs_reconcile"]])
        self.refused("never re-dispatched", *self.task("gemini", "claude", 1, "--continue"))
        self.refused("may have written", *self.resume(block["id"], "--acknowledge", "agy works again"))
        self.ok(*self.chair("reconcile", *self.own(), "--op", op["id"], "--note", "partial file kept",
                            "--workers-stopped"))
        self.ok(*self.resume(block["id"], "--acknowledge", "agy works again"))
        self.assertIn("--continue", self.stored(block["id"]))
        self.ok(*self.printed(block["id"]))
        self.assertEqual("resolved", self.blocks()[0]["status"])

    def test_auth_failure_is_recorded_even_when_the_task_is_a_violation(self):
        self.init("--votes", "1")

        def outside(name, prompt_file, workspace, *args, **kwargs):
            (workspace / "outside.txt").write_text("x\n")
            return council.RunResult(member=name, ok=False, exit_code=1, auth_problem=True)

        with patch.object(council, "run_member", side_effect=outside):
            code, out = self.cli(*self.task("gemini"))
        self.assertIn("VIOLATION", out)
        op = self.ledger()["ops"][0]
        self.assertEqual(("violation", self.blocks()[0]["id"]), (op["status"], op["block"]))
        self.assertEqual([op["id"]], [o["id"] for o in self.status()["needs_reconcile"]])

    def test_runtime_block_keeps_the_brief_the_worker_was_sent(self):
        self.init()
        brief = self.run_dir / "brief.md"
        sent = council._sha(brief.read_bytes())

        def edited(name, *args, **kwargs):
            brief.write_text("edited while the member ran\n")
            return council.RunResult(member=name, ok=False, exit_code=1, auth_problem=True)

        with patch.object(council, "run_member", side_effect=edited):
            self.assertEqual(1, self.cli(*self.run_cmd("consult", "codex"))[0])
        [block] = self.blocks()
        self.assertEqual(sent, block["brief_sha"])
        with self.auth_providers({"codex": "ok"}):
            self.refused("brief", *self.resume(block["id"]))

    def test_review_refuses_chair_family_before_preflight(self):
        model = "claude-opus-5-5-high"
        review = ("review", "--member", "gemini", "--brief", self.run_dir / "brief.md",
                  "--chairman", "claude", "--model", model)
        with patch.object(council, "_quota_preflight") as preflight:
            self.refused(model, *review)
            self.init("--votes", "1")
            self.refused("barred claude", *review, "--epoch", 1)
            preflight.assert_not_called()
            council.run_member.assert_not_called()
        self.ok(*self.run_cmd("consult", "gemini"), "--model", model)

    def test_review_allows_other_family_until_it_authors(self):
        self.ok(*self.chair("init", "--chairman", "codex", "--votes", "1"))
        model = "claude-opus-5-5-high"
        review = self.run_cmd("review", "gemini", chair="codex")
        self.ok(*review, "--model", model)
        self.assertEqual(council.run_member.call_args.kwargs["model"], model)
        council.run_member.reset_mock()

        def add_author(*args, **kwargs):
            with council.session_ledger_txn(self.run_dir) as ledger:
                ledger["authors"].append("claude")
                council.save_ledger(self.run_dir, ledger)

        with patch.object(council, "_quota_preflight", side_effect=add_author):
            self.refused("barred claude", *review, "--model", model)
        self.refused("barred claude", *review, "--model", model)
        council.load_config()["members"]["gemini"]["model"] = "OpUs-5"
        self.refused("OpUs-5", *review)
        council.run_member.assert_not_called()

    def test_implicit_standard_survives_blocked_task_replay(self):
        self.init("--votes", "1")
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.task("codex"), "--effort", "high")
        block, = self.blocks()
        argv = council.dispatch_argv(self.ledger(), block)
        preset = council.load_config()["members"]["codex"]["tiers"]["standard"]
        self.assertIn("--tier=standard", argv)
        self.assertIn("--model=" + preset["model"], argv)
        self.assertIn("--effort=high", argv)

    def test_replay_of_a_step_stored_without_a_model(self):
        self.init("--votes", "1")
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.run_cmd("consult", "codex"))
        with council.session_ledger_txn(self.run_dir) as ledger:  # as recorded before models were pinned
            block = ledger["blocks"][0]
            block["options"] = {"workspace": block["options"]["workspace"]}
            council.save_ledger(self.run_dir, ledger)
        with self.auth_providers({"codex": "ok"}):
            self.ok(*self.resume(block["id"]))
            self.ok(*self.printed(block["id"]))
        self.assertEqual("resolved", self.blocks()[0]["status"])
        preset = council.load_config()["members"]["codex"]["tiers"]["standard"]
        self.assertEqual(preset["model"], council.run_member.call_args.kwargs["model"])

    def test_replay_of_a_pinned_step_runs_the_pinned_model(self):
        self.init("--votes", "1")
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.run_cmd("consult", "codex"))
        with self.auth_providers({"codex": "ok"}):
            self.ok(*self.resume(self.blocks()[0]["id"]))
            self.ok(*self.printed(self.blocks()[0]["id"]))
        self.assertEqual("resolved", self.blocks()[0]["status"])

    def test_a_peer_without_a_default_model_does_not_stop_other_work(self):
        self.init("--votes", "1")
        council.load_config()["members"]["gemini"]["tiers"]["standard"]["model"] = None
        with self.auth_providers({"codex": "ok"}):
            self.ok(*self.task("codex"))
            self.refused("No model configured for gemini", *self.run_cmd("consult", "gemini"))

    def test_review_without_a_ledger_refuses_the_authors_family(self):
        record = {"member": "claude", "authors": ["claude"], "worktree": str(self.repo)}
        (self.run_dir / "swarm-demo.task.json").write_text(json.dumps(record), encoding="utf-8")
        review = ("review", "--member", "gemini", "--brief", self.run_dir / "brief.md", "--chairman", "codex")
        self.refused("barred claude", *review, "--model", "claude-opus-5-5-high")
        council.run_member.assert_not_called()
        self.ok(*review)

    def test_chair_review_does_not_lend_the_chair_family_to_others(self):
        self.init("--votes", "1", "--chair-review")
        self.assertNotIn("claude", council.barred_reviewers(self.ledger()))
        self.refused("barred claude", *self.run_cmd("review", "gemini"), "--model", "claude-opus-5-5-high")

    def test_runtime_auth_review_records_a_block(self):
        self.stage_change()
        self.init("--votes", "1")
        failed = council.RunResult(member="codex", ok=False, exit_code=1, auth_problem=True)
        with patch.object(council, "run_member", return_value=failed):
            self.assertEqual(1, self.cli(*self.run_cmd("review", "codex"))[0])
        [block] = self.blocks()
        self.assertEqual(("review", "running"), (block["kind"], block["phase"]))
        self.assertEqual(council.diff_fingerprint(self.repo), block["fingerprint"])
        self.assertEqual([], self.status()["needs_reconcile"])  # read-only: nothing to reconcile

    def test_resumed_review_uses_the_staged_diff_from_its_fingerprint(self):
        self.stage_change()
        self.init("--votes", "1")
        fingerprint = council.diff_fingerprint
        expected_fingerprint = fingerprint(self.repo)
        expected_diff = council.git(self.repo, "diff", "--cached", "--binary").encode("utf-8")
        self.report_auth("codex")
        self.refused("AUTH: codex", *self.run_cmd("review", "codex"))
        block = self.blocks()[0]["id"]
        self.ok(*self.resume(block, "--acknowledge", "codex login worked"))

        journal = council.chair_operation
        tracked = self.repo / "a.txt"
        original = tracked.read_bytes()
        index_moved = False

        @contextlib.contextmanager
        def move_index_after_claim(*args, **kwargs):
            nonlocal index_moved
            with journal(*args, **kwargs) as op:
                tracked.write_text("temporary edit\n", encoding="utf-8")
                sh(self.repo, "git", "add", "a.txt")
                index_moved = True
                yield op

        def restore_index_before_check(repo):
            nonlocal index_moved
            if index_moved:
                tracked.write_bytes(original)
                sh(self.repo, "git", "add", "a.txt")
                index_moved = False
            return fingerprint(repo)

        with patch.object(council, "chair_operation", side_effect=move_index_after_claim), \
                patch.object(council, "diff_fingerprint", side_effect=restore_index_before_check):
            self.ok(*self.printed(block))

        verdict = json.loads((self.run_dir / "codex.verdict.json").read_text(encoding="utf-8"))
        self.assertEqual(expected_fingerprint, verdict["fingerprint"])
        self.assertEqual(expected_diff, (self.run_dir / "codex.staged.diff").read_bytes())

    def test_a_new_chair_reissues_a_cleared_step(self):
        self.init()
        self.report_auth("gemini")
        with self.auth_providers({}):
            self.refused("AUTH: gemini", *self.run_cmd("consult", "gemini"))
            block = self.blocks()[0]["id"]
            self.ok(*self.resume(block, "--acknowledge", "agy works"))
            stale = self.printed(block)
            self.offer()
            self.ok(*self.accept("codex", 1, "--accept-drift"))
            self.assertTrue(self.status()["blocked"][0]["needs_reissue"])
            self.refused("Stale", *stale)
            self.refused("reissue", *self.printed(block, "codex", 2))
            self.refused("reissue", *self.run_cmd("consult", "gemini", "codex", 2), "--block", block)
            self.ok(*self.resume(block, chair="codex", epoch=2))
            self.assertIn("--epoch=2", self.stored(block))
            self.ok(*self.printed(block, "codex", 2))
        self.assertEqual("resolved", self.blocks()[0]["status"])

    def test_chair_command_quotes_literal_paths(self):
        for name in ("$run dir", "$chair's run"):
            script_dir = self.repo / name
            run_dir = self.run_dir / name
            paths = [str(script_dir / "council.py"), str(run_dir)]
            for platform in ("nt", "posix"):
                with self.subTest(name=name, platform=platform):
                    if platform == "nt":
                        script, folder = ("'" + path.replace("'", "''") + "'" for path in paths)
                    else:
                        script, folder = map(shlex.quote, paths)
                    with patch.object(council, "HERE", script_dir), patch.object(council.os, "name", platform):
                        command = council.chair_command(run_dir, "resume", "--block id")
                    self.assertEqual(f"python {script} chair resume --dir {folder} --block id", command)
                    if platform == "posix":
                        self.assertEqual(["python", paths[0], "chair", "resume", "--dir", paths[1], "--block", "id"],
                                         shlex.split(command))

    def test_dispatch_replays_stored_values_that_no_shell_could_quote(self):
        self.init("--votes", "1")
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.task("codex", "claude", 1, "--task-id", "O’Connor's \"x\" \\",
                                                    "--model=-dash"))
        block = self.blocks()[0]["id"]
        with self.auth_providers({"codex": "ok"}):
            out = self.ok(*self.resume(block))
            self.assertNotIn("Connor", out)  # the printed command carries only the block id
            self.assertIn("--model=-dash", self.stored(block))
            self.ok(*self.printed(block))
        self.assertEqual("resolved", self.blocks()[0]["status"])

    def test_a_killed_read_claim_is_reissued(self):
        self.init()
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.run_cmd("consult", "codex"))
        block = self.blocks()[0]["id"]
        with self.auth_providers({"codex": "ok"}):
            self.ok(*self.resume(block))
            # A killed process never reaches its own release: the claim stays with a dead op.
            with patch.object(council, "release_interrupted_read"), patch.object(
                    council, "run_member", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                self.cli(*self.printed(block))
            self.assertEqual("resolved", self.blocks()[0]["status"])
            self.assertTrue(self.status()["blocked"][0]["needs_reissue"])
            self.refused("already resolved", *self.printed(block))
            self.ok(*self.resume(block))
            self.ok(*self.printed(block))
        [record] = self.blocks()
        self.assertEqual(("resolved", ["chair resume"]), (record["status"], [r["how"] for r in record["released"]]))

    def test_adopted_read_claim_stays_reserved_until_reconciled(self):
        self.init()
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.run_cmd("consult", "codex"))
        block = self.blocks()[0]["id"]
        successor = self.own("gemini", 2)
        resume = self.chair("resume", *successor, "--block", block)

        def interrupted(*args, **kwargs):
            self.offer("gemini")
            self.ok(*self.accept("gemini"))
            self.refused("Adopted operations", *resume)
            raise KeyboardInterrupt

        with self.auth_providers({"codex": "ok"}):
            self.ok(*self.resume(block))
            with patch.object(council, "run_member", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
                self.cli(*self.printed(block))
            [op] = self.status()["adopted"]
            self.assertEqual((op["status"], op["live"]), ("superseded", False))
            self.assertFalse(self.status()["blocked"][0]["needs_reissue"])
            self.refused(op["id"], *resume)
            self.ok(*self.chair("reconcile", *successor, "--op", op["id"], "--note", "inspected",
                                "--workers-stopped"))
            self.ok(*resume)
            self.ok(*self.printed(block, "gemini", 2))

    def test_resumed_task_refuses_a_worktree_that_moves_before_launch(self):
        self.init("--votes", "1")

        def expired(name, prompt_file, workspace, *args, **kwargs):
            return council.RunResult(member=name, ok=False, exit_code=1, auth_problem=True)

        with patch.object(council, "run_member", side_effect=expired):
            self.cli(*self.task("gemini"))
        block, op = self.blocks()[0]["id"], self.ledger()["ops"][0]["id"]
        self.ok(*self.chair("reconcile", *self.own(), "--op", op, "--note", "nothing written", "--workers-stopped"))
        with self.auth_providers({}):
            self.ok(*self.resume(block, "--acknowledge", "agy works"))
        wt = self.repo / ".council" / "worktrees" / "h1-gemini"
        real_snapshot = council.snapshot

        def switch_then_snapshot(repo):  # between the claim and the launch
            sh(wt, "git", "checkout", "-q", "-b", "elsewhere")
            return real_snapshot(repo)

        with patch.object(council, "snapshot", side_effect=switch_then_snapshot), \
                patch.object(council, "run_member") as launched:
            self.refused("did not start", *self.printed(block))
        launched.assert_not_called()
        self.assertEqual("resolved", self.blocks()[0]["status"])  # a write keeps its claim until reconciled
        claim = self.blocks()[0]["replaced_by"]
        self.refused("may have written", *self.resume(block))
        self.ok(*self.chair("reconcile", *self.own(), "--op", claim, "--note", "branch moved", "--workers-stopped"))
        with self.auth_providers({}):
            self.refused("moved", *self.resume(block, "--acknowledge", "agy works"))

    def test_released_claims_cannot_be_forged(self):
        self.init()
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.run_cmd("consult", "codex"))
        block = self.blocks()[0]["id"]
        with self.auth_providers({"codex": "ok"}):
            self.ok(*self.resume(block))
            self.ok(*self.printed(block))
        path = self.run_dir / "chair.json"
        done = council.ledger_view(path)
        data = self.ledger()
        record = data["blocks"][0]
        claim = record.pop("replaced_by")
        reopened = {**record, "status": "cleared", "released": [{"op": claim, "at": "t", "how": "forged"}]}
        for blocks in ([reopened], [{**record, "status": "resolved", "replaced_by": claim, "released": None}]):
            path.write_text(json.dumps({**data, "blocks": blocks}))
            self.refused("malformed", *self.chair("status"))
        self.assertTrue(council._block_rewritten(done["blocks"][block],
                                                 (*done["blocks"][block][:1], "cleared", *done["blocks"][block][2:4],
                                                  ((claim, "t", "forged", True),), None, False)))
        # A resolved step must name its claim, and the claim cannot be blanked or swapped.
        path.write_text(json.dumps({**data, "blocks": [{**record, "status": "resolved", "replaced_by": ""}]}))
        self.refused("malformed", *self.chair("status"))
        swapped = (*done["blocks"][block][:5], "someone-else", False)
        self.assertTrue(council._block_rewritten(done["blocks"][block], swapped))

    def test_release_and_retry_between_snapshots_is_not_tamper(self):
        self.init()
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.run_cmd("consult", "codex"))
        block = self.blocks()[0]["id"]
        path = self.run_dir / "chair.json"
        with self.auth_providers({"codex": "ok"}):
            self.ok(*self.resume(block))
            with patch.object(council, "release_interrupted_read"), patch.object(
                    council, "run_member", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                self.cli(*self.printed(block))
            claimed = council.ledger_view(path)  # a task's first snapshot sees the dead claim
            self.ok(*self.resume(block))
            self.ok(*self.printed(block))  # released, reissued and claimed again
        self.assertEqual([], council.ledger_tamper({"l": claimed}, {"l": council.ledger_view(path)}))

    def test_annotated_tag_base_resumes_on_its_commit(self):
        sh(self.repo, "git", "tag", "-a", "v1", "-m", "release")
        self.init("--votes", "1")
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.task("codex", "claude", 1, "--base", "v1"))
        block = self.blocks()[0]
        commit = subprocess.run(["git", "rev-parse", "v1^{commit}"], cwd=self.repo, capture_output=True,
                                text=True, check=True).stdout.strip()
        self.assertEqual(commit, block["base_sha"])
        with self.auth_providers({"codex": "ok"}):
            self.ok(*self.resume(block["id"]))
            self.ok(*self.printed(block["id"]))

    def test_dispatch_survives_a_moved_install(self):
        self.init()
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.run_cmd("consult", "codex"))
        block = self.blocks()[0]["id"]
        with self.auth_providers({"codex": "ok"}):
            self.ok(*self.resume(block))
            data = self.ledger()
            data["blocks"][0]["cleared"]["argv"][1] = "C:/old/install/council.py"
            (self.run_dir / "chair.json").write_text(json.dumps(data))
            self.ok(*self.chair("dispatch", *self.own(), "--block", block))

    def test_dispatch_refuses_a_stored_command_that_differs(self):
        self.init()
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.run_cmd("consult", "codex"))
        block = self.blocks()[0]["id"]
        with self.auth_providers({"codex": "ok"}):
            self.ok(*self.resume(block))
            data = self.ledger()
            data["blocks"][0]["cleared"]["argv"] += ["--ignore-auth", "--block=other"]
            (self.run_dir / "chair.json").write_text(json.dumps(data))
            self.refused("does not match", *self.printed(block))

    def test_legitimate_dead_claim_moves_are_not_tamper(self):
        self.init()
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.run_cmd("consult", "codex"))
            self.refused("AUTH: codex", *self.run_cmd("consult", "codex"), "--tier", "deep")
        first, second = (b["id"] for b in self.blocks())
        path = self.run_dir / "chair.json"
        with self.auth_providers({"codex": "ok"}):
            for block in (first, second):
                self.ok(*self.resume(block))
                with patch.object(council, "release_interrupted_read"), patch.object(
                        council, "run_member", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                    self.cli(*self.printed(block))
            before = council.ledger_view(path)
            self.ok(*self.resume(first))  # same-epoch reissue of a dead claim
            self.ok(*self.resume(second, "--supersede", "replaced by a fresh consult"))  # dropping one
        self.assertEqual([], council.ledger_tamper({"l": before}, {"l": council.ledger_view(path)}))

    def test_a_resumed_write_that_fails_needs_reconcile_before_reissue(self):
        self.init("--votes", "1")
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.task("codex"))
        block = self.blocks()[0]["id"]

        def partial(name, prompt_file, workspace, *args, **kwargs):
            self.fake_member(name, prompt_file, workspace, None, None, 0, write=True)
            return council.RunResult(member=name, ok=False, exit_code=1)  # a plain failure, not AUTH

        with self.auth_providers({"codex": "ok"}):
            self.ok(*self.resume(block))
            with patch.object(council, "run_member", side_effect=partial):
                self.assertEqual(1, self.cli(*self.printed(block))[0])
            claim = self.blocks()[0]["replaced_by"]
            self.assertIn(claim, [o["id"] for o in self.status()["needs_reconcile"]])
            self.refused("may have written", *self.resume(block))

    def test_branch_switch_during_provider_setup_stops_the_launch(self):
        self.init("--votes", "1")
        failed = council.RunResult(member="gemini", ok=False, exit_code=1, auth_problem=True)
        with patch.object(council, "run_member", return_value=failed):
            self.cli(*self.task("gemini"))
        block, op = self.blocks()[0]["id"], self.ledger()["ops"][0]["id"]
        self.ok(*self.chair("reconcile", *self.own(), "--op", op, "--note", "nothing", "--workers-stopped"))
        with self.auth_providers({}):
            self.ok(*self.resume(block, "--acknowledge", "agy works"))
        wt = self.repo / ".council" / "worktrees" / "h1-gemini"
        spawned = []

        def setup_then_spawn(name, prompt_file, workspace, *args, before_spawn=None, **kwargs):
            sh(wt, "git", "checkout", "-q", "-b", "during-setup")  # e.g. during the login check
            before_spawn()
            spawned.append(name)

        with patch.object(council, "run_member", side_effect=setup_then_spawn):
            self.refused("did not start", *self.printed(block))
        self.assertEqual([], spawned)

    def test_a_renewed_expiry_keeps_the_cleared_step_retryable(self):
        self.init()
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.run_cmd("consult", "codex"))
        block = self.blocks()[0]["id"]
        with self.auth_providers({"codex": "ok"}):
            self.ok(*self.resume(block))
        with self.auth_providers({"codex": "expired"}):  # the login lapses again before the dispatch
            self.refused("stays cleared", *self.printed(block))
        self.assertEqual([("cleared", block)], [(b["status"], b["id"]) for b in self.blocks()])
        with self.auth_providers({"codex": "ok"}):
            self.ok(*self.printed(block))
            self.refused("already resolved", *self.printed(block))

    def test_a_claim_is_given_back_when_its_dispatch_stops(self):
        self.init()
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.run_cmd("consult", "codex"))
        block = self.blocks()[0]["id"]
        path = self.run_dir / "chair.json"
        with self.auth_providers({"codex": "ok"}):
            self.ok(*self.resume(block))
            cleared = council.ledger_view(path)
            with patch.object(council, "run_member", side_effect=KeyboardInterrupt), \
                    self.assertRaises(KeyboardInterrupt):
                self.cli(*self.printed(block))
            [record] = self.blocks()
            self.assertEqual(("cleared", 1), (record["status"], len(record["released"])))
            self.assertEqual([], council.ledger_tamper({"l": cleared}, {"l": council.ledger_view(path)}))
            self.ok(*self.printed(block))
        self.assertEqual("resolved", self.blocks()[0]["status"])

    def test_auth_failed_task_link_cannot_be_dropped(self):
        self.init("--votes", "1")
        failed = council.RunResult(member="gemini", ok=False, exit_code=1, auth_problem=True)
        with patch.object(council, "run_member", return_value=failed):
            self.cli(*self.task("gemini"))
        data = self.ledger()
        del data["ops"][0]["block"]
        (self.run_dir / "chair.json").write_text(json.dumps(data))
        self.refused("malformed", *self.chair("status"))
        for ops in (None, [{"id": ["x"]}]):
            self.assertFalse(council.ledger_valid({**data, "ops": ops}))

    def test_blocked_step_history_is_protected(self):
        self.init()
        with self.auth_providers({"codex": "expired"}):
            self.refused("AUTH: codex", *self.run_cmd("consult", "codex"))
        path = self.run_dir / "chair.json"
        opened = council.ledger_view(path)
        with self.auth_providers({"codex": "ok"}):
            self.ok(*self.resume(self.blocks()[0]["id"]))
        cleared = council.ledger_view(path)
        self.assertEqual([], council.ledger_tamper({"l": opened}, {"l": cleared}))

        def tampered(change):
            data = self.ledger()
            change(data["blocks"][0])
            text = path.read_text()
            path.write_text(json.dumps(data))
            try:
                return council.ledger_tamper({"l": cleared}, {"l": council.ledger_view(path)})
            finally:
                path.write_text(text)

        for change in (lambda b: b.update(status="open", cleared=None),
                       lambda b: b["cleared"].update(command="rm -rf /"),
                       lambda b: b["options"].update(tier="deep"),
                       lambda b: b.update(brief_sha="0" * 64)):
            self.assertTrue(tampered(change))
        data = self.ledger()
        real = data["blocks"][0]
        data["blocks"] = []
        path.write_text(json.dumps(data))
        self.assertIn("blocked-step history rewritten",
                      council.ledger_tamper({"l": cleared}, {"l": council.ledger_view(path)})[0])
        for bad in ([{"id": "x"}], [real, real], [{**real, "op": "no-such-op"}],
                    [{**real, "reasons": [{"member": "codex"}]}]):
            data["blocks"] = bad
            path.write_text(json.dumps(data))
            self.refused("malformed", *self.chair("status"))

    def test_check_reports_ready_once_fresh_evidence_clears_a_legacy_auth_cooldown(self):
        council.save_state({"history": [], "auth": {}, "cooldowns": {
            "codex": {"until": time.time() + 600, "reason": "AUTH failure during review"}}})
        with self.auth_providers({"codex": "ok"}):
            rows = {r["name"]: r for r in json.loads(self.ok("check", "--json"))["members"]}
        self.assertEqual(("ready", True), (rows["codex"]["status"], rows["codex"]["dispatch_ready"]))
        self.assertNotIn("cooldown", rows["codex"]["detail"])
        self.assertEqual(0, rows["codex"]["usage"]["cooldown_remaining_s"])

    def test_unledgered_gate_names_reviewers_with_expired_logins(self):
        self.stage_change()
        self.report_auth("gemini")
        self.ok("review", "--member", "codex", "--brief", self.run_dir / "brief.md", "--chairman", "claude")
        code, out = self.cli("gate", "--dir", self.run_dir, "--chairman", "claude")
        self.assertEqual(1, code, out)
        self.assertIn("expired logins: gemini", out)
        gate = json.loads((self.run_dir / "gate.json").read_text(encoding="utf-8"))
        self.assertEqual(1, len(gate["expired_logins"]))

    def test_live_check_probes_and_records_even_when_the_local_check_fails(self):
        with self.auth_providers({"claude": "expired"}), \
                patch.object(council.ClaudeAdapter, "check_auth",
                             side_effect=council.MemberUnavailable("Claude CLI is not logged in.")):
            rows = {r["name"]: r for r in json.loads(self.ok("check", "--json"))["members"]}
        self.assertEqual("auth-expired", rows["claude"]["status"])
        self.assertIsNotNone(council.auth_block("claude"))

    def test_check_ignores_a_stale_probe_rejection(self):
        council.note_auth([dict(council.auth_evidence("codex", "test", "account_verified"),
                                observed_at=time.time() + 1000)])  # a newer confirmed recovery
        with self.auth_providers({"codex": "expired"}):
            rows = {r["name"]: r for r in json.loads(self.ok("check", "--json"))["members"]}
        self.assertEqual(("ready", True), (rows["codex"]["status"], rows["codex"]["dispatch_ready"]))

    def test_failed_review_retry_keeps_the_real_verdict(self):
        self.stage_change()
        review = ("review", "--member", "codex", "--brief", self.run_dir / "brief.md", "--chairman", "claude")
        self.ok(*review)
        failed = council.RunResult(member="codex", ok=False, exit_code=1, auth_problem=True)
        with patch.object(council, "run_member", return_value=failed):
            code, out = self.cli(*review)
        self.assertEqual(1, code, out)
        self.assertIn("Kept the earlier verdict", out)
        self.assertEqual("pass", json.loads((self.run_dir / "codex.verdict.json").read_text())["verdict"])

    def test_task_admission_notes_a_vote_shortfall_it_creates(self):
        self.init()  # default: 2 votes from codex and gemini
        out = self.ok(*self.task("codex"))
        self.assertIn("only 1 eligible reviewer(s) remain (gemini) for the run's 2 required vote(s)", out)

    def test_required_reviewer_cannot_be_assigned_the_task(self):
        self.init("--votes", "1", "--reviewers", "gemini")
        self.refused("required reviewer of this run", *self.task("gemini"))
        self.assertEqual([], self.ledger()["authors"])

    def test_reviewer_required_after_admission_cannot_become_a_task_author(self):
        self.init("--votes", "1")
        resolve_tier = council.resolve_tier
        required = False

        def require_worker(*args, **kwargs):
            nonlocal required
            if not required:
                with council.ledger_txn(self.run_dir) as ledger:
                    ledger["policy"]["reviewers"].append("gemini")
                    council.save_ledger(self.run_dir, ledger)
                required = True
            return resolve_tier(*args, **kwargs)

        with patch.object(council, "resolve_tier", side_effect=require_worker):
            self.refused("required reviewer of this run", *self.task("gemini"))

        ledger = self.ledger()
        self.assertEqual(["gemini"], ledger["policy"]["reviewers"])
        self.assertEqual([], ledger["authors"])
        self.assertEqual([], ledger["ops"])
        self.assertFalse((self.repo / ".council" / "worktrees" / "h1-gemini").exists())

    def test_gate_names_an_expired_login_behind_a_stale_required_review(self):
        self.stage_change()
        self.init("--votes", "1", "--reviewers", "codex")
        self.ok(*self.run_cmd("review", "codex"))
        (self.repo / "c.txt").write_text("c\n")
        sh(self.repo, "git", "add", "c.txt")  # the change moved: codex's pass is stale
        self.report_auth("codex")
        code, out = self.cli(*self.gate())
        self.assertEqual(1, code, out)
        self.assertIn("review capacity lost to expired logins", out)

    def test_programmatic_offline_mode_disables_provider_probes(self):
        dispatch = council.cmd_run

        def offline(args, config, kind):
            args.quota = False  # Same control used by the offline evaluation shim.
            return dispatch(args, config, kind)

        with patch.object(council, "cmd_run", side_effect=offline), \
                patch.object(council, "probe_quota") as probe:
            self.ok("consult", "--member", "claude", "--brief", self.run_dir / "brief.md")
        probe.assert_not_called()

    def test_consult_backlog_reads_snapshot_and_invalidates_stale_notes(self):
        self.init()
        source = self.run_dir / "backlog.md"
        original = b"\xef\xbb\xbf# Backlog\r\n- Ship the fix\r\n- Reproduce the bug\r\n"
        source.write_bytes(original)
        self.answer = "## Ranked tasks\n1. Reproduce the bug\n2. Ship the fix\n"
        consult = (*self.run_cmd("consult", "gemini"), "--ignore-quota")

        self.ok(*consult, "--backlog", source)

        prompt = (self.run_dir / "gemini.prompt.md").read_text(encoding="utf-8")
        self.assertIn("Put prerequisites ahead of dependent work", prompt)
        self.assertIn("## Backlog document\n\n# Backlog\n- Ship the fix\n- Reproduce the bug", prompt)
        self.assertNotIn("## Approach", prompt)
        self.assertNotIn("Whole-repo critic", prompt)
        self.assertNotIn("## Tracked workspace files", prompt)
        self.assertEqual((self.run_dir / "gemini.md").read_text(encoding="utf-8"), self.answer)
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(self.status()["matching_notes"][0]["backlog"], str(source))

        source.write_text("# Backlog\n- Fix the regression\n", encoding="utf-8")
        self.assertEqual(self.status()["matching_notes"], [])

        self.ok(*consult)
        prompt = (self.run_dir / "gemini.prompt.md").read_text(encoding="utf-8")
        self.assertIn("## Approach", prompt)
        self.assertIn('## Tracked workspace files', prompt)
        self.assertIn('"a.txt"', prompt)
        self.assertNotIn("## Backlog document", prompt)
        self.assertNotIn("backlog", self.status()["matching_notes"][0])

    def test_consult_backlog_rejects_invalid_input_before_dispatch(self):
        self.init()
        source = self.run_dir / "backlog.md"
        consult = (*self.run_cmd("consult", "gemini"), "--ignore-quota", "--backlog")
        self.refused("existing file", *consult, source)
        source.write_bytes(b" \r\n")
        self.refused("empty", *consult, source)
        source.write_bytes(b"\xff")
        self.refused("Cannot read backlog", *consult, source)
        output = self.run_dir / "gemini.md"
        output.write_text("a backlog with an output name", encoding="utf-8")
        self.refused("separate from the peer output", *consult, output)
        self.assertEqual(output.read_text(encoding="utf-8"), "a backlog with an output name")
        self.assertEqual(self.ledger()["ops"], [])
        self.assertFalse((self.run_dir / "gemini.prompt.md").exists())

    def hook(self, top=None):
        return policy_gate.commit_gate(top or self.repo, [], [], [], "git commit -m x")

    # -- tests -------------------------------------------------------------
    def test_command_path_confirmation_and_old_chair_fence(self):
        self.init()
        self.refused("already has", *self.chair("init", "--chairman", "claude"))
        status = self.status()
        self.assertEqual([c["name"] for c in status["candidates"]], ["codex", "gemini"])
        self.assertEqual({c["quota"] for c in status["candidates"]}, {"unverified"})
        self.assertEqual(status["candidates"][1]["auth"], "unknown")
        self.assertIn("chair offer", status["next_commands"][0])

        self.refused("chair-ledgered", "consult", "--member", "codex", "--brief", self.run_dir / "brief.md")
        self.refused("Stale", *self.run_cmd("consult", "codex", epoch=0))
        self.refused("Stale", *self.run_cmd("consult", "claude", chair="codex"))
        self.ok(*self.run_cmd("consult", "gemini"))
        self.refused("user's confirmation", *self.chair("offer", *self.own(), "--to", "codex"))
        self.assertIn("chair accept", self.offer())

        for command in (self.run_cmd("ask", "gemini"), self.run_cmd("review", "gemini"), self.gate(),
                        self.task("codex"), ("cleanup", "--dir", self.run_dir, *self.own()),
                        self.chair("checkpoint", *self.own())):
            with self.subTest(command=command[:3]):
                self.refused("pending", *command)
        self.assertFalse((self.repo / ".council" / "worktrees").exists())
        self.refused("No offer", *self.accept("gemini"))
        self.refused("No offer", *self.accept("codex", 2))
        self.refused("user's confirmation", *self.chair("accept", *self.own("codex")))
        self.ok(*self.accept())
        self.assertEqual((self.ledger()["chair"], self.ledger()["epoch"]), ("codex", 2))
        self.refused("No offer", *self.accept())
        self.refused("Stale", *self.run_cmd("consult", "gemini"))
        status = self.status()
        self.assertEqual(status["matching_notes"][0]["member"], "gemini")
        self.ok(*self.run_cmd("consult", "gemini", "codex", 2))
        kept = list(self.run_dir.glob("gemini.md.before-*"))
        self.assertEqual(len(kept), 1)
        self.assertEqual(self.status()["matching_notes"][0]["artifacts"], [str(kept[0])])

    def test_cancel_returns_control(self):
        self.init()
        self.offer()
        self.ok(*self.chair("cancel", *self.own(), "--user-confirmed"))
        self.ok(*self.run_cmd("consult", "codex"))
        self.refused("No offer", *self.accept())

    def test_concurrent_accept_has_one_winner(self):
        self.init()
        self.offer()
        codes = []
        parser = argparse.ArgumentParser()
        council.add_chair_commands(parser.add_subparsers(dest="cmd"))
        args = parser.parse_args(list(map(str, self.accept())))
        start = threading.Barrier(2)

        def attempt():
            start.wait()
            codes.append(council.cmd_chair(args, council.load_config()))

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            threads = [threading.Thread(target=attempt) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(sorted(codes), [0, 2])
        self.assertEqual(self.ledger()["chairs"], ["claude", "codex"])

    def test_reported_low_headroom_excludes_successors_and_explains_wait(self):
        self.init()
        self.ok("chair", "report", "--member", "codex", "--reason", "low-headroom")
        council.record_usage("codex", "consult", council.RunResult(member="codex", ok=True))
        self.assertFalse(council.usage_summary("codex")["available_quota"])
        status = self.status()
        self.assertEqual(status["candidates"][0]["name"], "gemini")
        self.assertIn("low-headroom", status["candidates"][1]["reason"])
        check = json.loads(self.cli("check", "--chairman", "claude", "--json")[1])
        self.assertEqual(check["voting_members"], ["gemini"])
        self.refused("not an eligible successor", *self.chair("offer", *self.own(), "--to", "codex",
                                                              "--user-confirmed"))
        self.ok("chair", "report", "--member", "gemini", "--reason", "startup")
        self.assertIn("WAIT", self.status()["wait"])
        self.assertEqual(self.cli("check", "--chairman", "claude", "--json")[0], 1)
        self.ok("check", "--chairman", "claude", "--clear-cooldown", "all")
        self.offer()

    def test_quota_signals_ignore_discussion_and_prompt_echo(self):
        for text in ("Claude AI usage limit reached|1700000000", "You've hit your usage limit.",
                     "429 Too Many Requests", "RESOURCE_EXHAUSTED", "Rate limit exceeded",
                     "Quota exceeded for quota metric", "You exceeded your current quota",
                     "ERROR: quota check failed", "5-hour limit reached"):
            with self.subTest(text=text):
                self.assertTrue(council.looks_like_quota(text))
        for text in ("This change tracks quota and rate limit handling.", "usage limit docs",
                     "we hit the file size limit"):
            with self.subTest(text=text):
                self.assertFalse(council.looks_like_quota(text))
        self.assertFalse(council.looks_like_quota("Rate limit exceeded", "Brief:\nRate limit exceeded"))

    def test_interrupted_task_keeps_provenance_and_is_not_redispatched(self):
        self.init("--votes", "1")
        wt = self.repo / ".council" / "worktrees" / "h1-claude"

        def die(name, prompt_file, workspace, *args, **kwargs):
            journal = self.ledger()
            self.assertEqual(journal["authors"], ["claude"])  # recorded before dispatch
            self.assertEqual(journal["ops"][0]["workspace"], str(wt))
            self.fake_member(name, prompt_file, workspace, None, None, 0, write=True)
            raise KeyboardInterrupt

        with patch.object(council, "run_member", side_effect=die), self.assertRaises(KeyboardInterrupt):
            self.cli(*self.task("claude"))
        self.assertEqual(self.ledger()["ops"][0]["status"], "interrupted")
        self.refused("never re-dispatched", *self.task("claude", "claude", 1, "--continue"))
        self.refused("never re-dispatched", *self.task("codex"))
        self.assertEqual(self.cli(*self.gate())[0], 1)
        self.offer()
        (wt / "src" / "claude.py").write_text("x = 2\n")  # the worktree drifts after the offer
        self.refused("--workers-stopped", *self.accept())
        self.refused("--accept-drift", *self.accept("codex", 1, "--workers-stopped"))
        self.ok(*self.accept("codex", 1, "--workers-stopped", "--accept-drift"))
        self.refused("never re-dispatched", *self.task("claude", "codex", 2, "--continue"))
        self.refused("Nothing removed", "cleanup", "--dir", self.run_dir, "--discard", *self.own("codex", 2))
        self.assertTrue((wt / "src" / "claude.py").is_file())
        op = self.status()["needs_reconcile"][0]["id"]
        self.ok(*self.chair("reconcile", *self.own("codex", 2), "--op", op, "--note", "partial edit kept",
                            "--workers-stopped"))
        self.ok(*self.task("claude", "codex", 2, "--continue"))
        self.assertEqual(self.ledger()["authors"], ["claude"])
        self.refused("cannot review", *self.run_cmd("review", "claude", "codex", 2))

    def test_completed_brief_is_not_duplicated_by_a_new_chair(self):
        self.init()
        self.ok(*self.task("gemini"))
        record = (self.run_dir / "gemini.task.json").read_text()
        self.offer()
        self.ok(*self.accept())
        self.refused("already completed", *self.task("claude", "codex", 2))
        self.assertEqual((self.run_dir / "gemini.task.json").read_text(), record)

    def test_live_review_is_adopted_and_does_not_publish(self):
        self.init()

        def during(name, prompt_file, workspace, out_dir, *args, **kwargs):
            old_prefix = kwargs["unit"]
            self.assertTrue((out_dir / f"{old_prefix}.staged.diff").is_file())
            self.offer()
            self.ok(*self.accept("codex", 1, "--workers-stopped"))
            adopted = self.status()["adopted"][0]
            self.assertTrue(adopted["live"])
            self.refused(adopted["id"], *self.gate("codex", 2))
            with patch.object(council, "run_member", side_effect=self.fake_member):
                self.ok(*self.run_cmd("ask", name, "codex", 2))
            return self.fake_member(name, prompt_file, workspace, out_dir, *args, **kwargs)

        with patch.object(council, "run_member", side_effect=during):
            code, out = self.cli(*self.run_cmd("review", "gemini"))
        self.assertEqual(code, 1, out)
        review, ask = self.ledger()["ops"]
        self.assertEqual((review["status"], ask["status"]), ("superseded", "done"))
        self.assertNotEqual(review["private_artifacts"], ask["private_artifacts"])
        self.assertEqual({Path(p).name for p in review["private_artifacts"]},
                         {f"op-{review['id']}.prompt.md", f"op-{review['id']}.staged.diff"})
        self.assertNotIn("staged diff", (self.run_dir / "gemini.prompt.md").read_text(encoding="utf-8"))
        for artifact in (self.run_dir / "gemini.staged.diff", self.run_dir / "gemini.verdict.json",
                         self.run_dir / "gate.json", self.repo / ".council" / "approved.json"):
            self.assertFalse(artifact.exists(), artifact)
        self.refused(review["id"], *self.gate("codex", 2))
        self.ok(*self.chair("reconcile", *self.own("codex", 2), "--op", review["id"],
                            "--note", "discarded private review", "--workers-stopped"))
        self.assertEqual(self.status()["adopted"], [])

    def test_cancel_reoffer_does_not_accept_a_delayed_offer(self):
        self.init()
        self.offer()
        first = self.status()["offer"]["id"]
        delayed = self.accept()
        self.ok(*self.chair("cancel", *self.own(), "--user-confirmed"))
        out = self.offer()
        replacement = self.status()
        token = replacement["offer"]["id"]
        self.assertNotEqual(first, token)
        self.assertIn(f"--offer {token}", out)
        self.assertIn(f"--offer {token}", replacement["next_commands"][0])
        self.refused("offer ID", *delayed)
        self.refused("offer ID", *self.chair("accept", *self.own("codex"), "--user-confirmed"))
        self.ok(*self.accept())

    def test_legacy_offer_still_accepts_without_an_id(self):
        self.init()
        ledger = self.ledger()
        ledger["offer"] = {"to": "codex", "git": ledger["progress"]["git"]}
        council.save_ledger(self.run_dir, ledger)
        self.assertNotIn("--offer", self.status()["next_commands"][0])
        self.ok(*self.accept())
        self.assertEqual(self.ledger()["epoch"], 2)

    def test_publication_can_finish_before_accept_under_a_pending_offer(self):
        self.init()

        def during(name, prompt_file, workspace, *args, **kwargs):
            result = self.fake_member(name, prompt_file, workspace, *args, **kwargs)
            self.offer()
            return result

        with patch.object(council, "run_member", side_effect=during):
            self.assertIn("DONE", self.ok(*self.task("gemini")))
        op = self.ledger()["ops"][0]
        before = council.ledger_view(self.run_dir / "chair.json")
        wt = Path(op["workspace"])
        self.assertIn("src/gemini.py", council.git(wt, "diff", "--cached", "--name-only"))
        changed = wt / "after-publication.txt"
        changed.write_text("settled worktree drift")
        self.refused(str(wt), *self.accept())
        changed.unlink()
        self.ok(*self.accept())
        after = council.ledger_view(self.run_dir / "chair.json")
        self.assertEqual(council.ledger_tamper({"run": before}, {"run": after}), [])
        self.assertEqual(self.status()["adopted"], [])
        record = json.loads((self.run_dir / "gemini.task.json").read_text(encoding="utf-8"))
        self.assertEqual((record["status"], record["epoch"]), ("DONE", 1))

    def test_takeover_checks_confirmation_ownership_eligibility_workers_and_drift(self):
        self.init()

        def takeover(chair="claude", epoch=1, target="codex", *extra):
            return self.chair("takeover", *self.own(chair, epoch), "--to", target, "--user-confirmed", *extra)

        self.refused("user's confirmation", *takeover()[:-1])
        self.refused("Stale", *takeover("gemini"))
        self.refused("Stale", *takeover("claude", 2))
        self.refused("not an eligible successor", *takeover("claude", 1, "claude"))
        self.refused("not an eligible successor", *takeover("claude", 1, "pi"))
        self.ok("chair", "report", "--member", "gemini", "--reason", "quota")
        self.refused("not an eligible successor", *takeover("claude", 1, "gemini"))
        self.offer()
        offered = self.ledger()
        self.refused("pending", *takeover())
        self.assertEqual(self.ledger(), offered)
        self.ok(*self.chair("cancel", *self.own(), "--user-confirmed"))
        ledger = self.ledger()
        dead = {"id": "stopped", "kind": "ask", "member": "gemini", "workspace": str(self.repo),
                "brief": str(self.run_dir / "brief.md"), "brief_sha": "0" * 64,
                "status": "running", "epoch": 1, "artifacts": []}
        ledger["ops"].append(dead)
        council.save_ledger(self.run_dir, ledger)
        self.refused("--workers-stopped", *takeover())
        self.offer()
        self.refused("--workers-stopped", *self.accept())
        self.ok(*self.chair("cancel", *self.own(), "--user-confirmed"))
        (self.repo / "changed.txt").write_text("main checkout drift")
        unchanged = self.ledger()
        self.refused("--accept-drift", *takeover("claude", 1, "codex", "--workers-stopped"))
        self.assertEqual(self.ledger(), unchanged)
        self.ok(*takeover("claude", 1, "codex", "--workers-stopped", "--accept-drift"))
        self.assertEqual(self.ledger()["ops"][0]["status"], "interrupted")
        self.assertEqual(self.status()["adopted"], [])

    def test_takeover_adopts_a_journaled_writer_before_worktree_creation(self):
        self.init()
        brief = self.run_dir / "brief.md"
        owner = argparse.Namespace(chairman="claude", epoch=1)
        with council.chair_operation(self.run_dir, owner, "ask", "gemini", self.repo,
                                     brief, council._sha(brief.read_bytes())) as abandoned:
            pass  # a wrapper stopped after journaling and never published a result

        takeover = self.chair("takeover", *self.own(), "--to", "codex", "--user-confirmed")
        real_git = council.git

        def before_creation(repo, *argv, **kwargs):
            if argv[:2] == ("worktree", "add"):
                _, writer = self.ledger()["ops"]
                self.assertFalse(Path(writer["workspace"]).exists())
                self.refused("--workers-stopped", *takeover)
                self.ok(*takeover, "--workers-stopped")
                [adopted] = self.status()["adopted"]
                self.assertEqual((adopted["id"], adopted["live"]), (writer["id"], True))
                self.refused(writer["id"], "cleanup", "--dir", self.run_dir, *self.own("codex", 2))
            return real_git(repo, *argv, **kwargs)

        with patch.object(council, "git", side_effect=before_creation):
            code, out = self.cli(*self.task("gemini"))
        self.assertEqual(code, 1, out)
        self.assertIn("SUPERSEDED", out)
        stopped, writer = self.ledger()["ops"]
        self.assertEqual((stopped["id"], stopped["status"]), (abandoned["id"], "interrupted"))
        self.assertEqual((writer["epoch"], writer["status"]), (1, "superseded"))
        self.assertNotIn(writer["workspace"], self.ledger()["progress"]["git"])
        self.assertFalse((self.run_dir / "gemini.task.json").exists())

    def test_git_drift_requires_acknowledgement(self):
        self.init()
        (self.repo / "untracked.txt").write_text("one\n")
        self.assertTrue(self.status()["drift"])
        self.ok(*self.chair("checkpoint", *self.own(), "--phase", "task", "--next", "finish step 1"))
        self.assertEqual(self.status()["drift"], [])
        self.offer()
        (self.repo / "untracked.txt").write_text("two\n")
        self.refused("--accept-drift", *self.accept())
        self.assertEqual(self.ledger()["epoch"], 1)
        self.ok(*self.accept("codex", 1, "--accept-drift"))
        self.assertEqual(self.ledger()["progress"]["next_action"], "finish step 1")

    def test_gate_quorum_fresh_verdicts_and_bound_approval(self):
        (self.repo / ".council" / "enforce-commit-gate").write_text("")
        (self.repo / "b.txt").write_text("b\n")
        sh(self.repo, "git", "add", "b.txt")
        self.init("--votes", "1")
        for member in ("codex", "gemini"):
            self.ok(*self.run_cmd("review", member))
        self.ok(*self.gate())
        stamp = json.loads((self.repo / ".council" / "approved.json").read_text())
        self.assertEqual((stamp["epoch"], stamp["run_id"]), (1, self.ledger()["run_id"]))
        self.assertIsNone(self.hook())
        self.offer()
        self.assertEqual(self.hook()[0], "deny")
        self.ok(*self.accept())
        self.assertEqual(self.hook()[0], "deny")
        self.refused("cannot review", *self.run_cmd("review", "claude", "codex", 2))
        code, out = self.cli(*self.gate("codex", 2))
        self.assertEqual(code, 1, out)
        self.assertIn("stale", out)
        self.ok(*self.run_cmd("review", "gemini", "codex", 2))
        self.ok(*self.gate("codex", 2))
        self.assertIsNone(self.hook())

    def test_fixed_policy_pauses_instead_of_lowering(self):
        self.init()
        self.assertEqual(self.ledger()["policy"]["votes"], 2)
        self.offer()
        self.ok(*self.accept())
        self.ok(*self.run_cmd("review", "gemini", "codex", 2))
        code, out = self.cli(*self.gate("codex", 2))
        self.assertEqual(code, 1, out)
        self.assertIn("1 of 2", out)
        self.assertFalse((self.repo / ".council" / "approved.json").exists())

    def test_required_reviewers_and_authors_accumulate(self):
        self.init("--votes", "1")
        for member in ("codex", "gemini"):
            self.ok(*self.run_cmd("review", member))
        # Naming the same member author and required in one call is refused, not saved as a deadlock.
        self.refused("can never satisfy", *self.gate(), "--author", "gemini", "--require", "gemini")
        self.assertEqual((self.ledger()["authors"], self.ledger()["policy"]["reviewers"]), ([], []))
        self.cli(*self.gate(), "--require", "gemini")
        code, out = self.cli(*self.gate(), "--author", "gemini")
        self.assertEqual(code, 1, out)
        self.assertIn("now excluded", out)
        code, out = self.cli(*self.gate())
        self.assertEqual(code, 1, out)
        self.assertEqual(self.ledger()["authors"], ["gemini"])
        self.assertEqual(self.ledger()["policy"]["reviewers"], ["gemini"])

    def test_optional_reviews_cannot_block_a_fresh_quorum(self):
        self.init("--votes", "1")
        for member in ("codex", "gemini"):
            self.ok(*self.run_cmd("review", member))
        path = self.run_dir / "gemini.verdict.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), fingerprint="old")))
        self.ok(*self.gate())  # a stale optional review is ignored

        failed = council.RunResult(member="gemini", ok=False)
        with patch.object(council, "run_member", return_value=failed):
            self.assertEqual(self.cli(*self.run_cmd("review", "gemini"))[0], 1)
        self.assertEqual(json.loads(path.read_text())["verdict"], "unavailable")
        self.ok(*self.gate())  # so is an unavailable one
        marker = self.repo / ".council" / "enforce-commit-gate"
        marker.write_text("")
        self.assertEqual(self.cli(*self.gate())[0], 1)  # enforced: every eligible reviewer is mandatory
        marker.unlink()

        for verdict in ("revise", "reject"):
            self.answer = f'```json\n{{"verdict": "{verdict}", "findings": []}}\n```'
            self.ok(*self.run_cmd("review", "gemini"))
            self.assertEqual(self.cli(*self.gate())[0], 1)
            with patch.object(council, "run_member", return_value=failed):
                self.cli(*self.run_cmd("review", "gemini"))
            self.assertEqual(json.loads(path.read_text())["verdict"], verdict)  # a failed rerun keeps it
            self.assertEqual(self.cli(*self.gate())[0], 1)
        path.write_text("{broken")
        self.assertEqual(self.cli(*self.gate())[0], 1)  # freshness unknown: fail closed

        self.answer = PASS
        self.ok(*self.run_cmd("review", "gemini"))
        self.ok(*self.gate(), "--require", "gemini")
        fresh = json.loads(path.read_text())
        for change in ({"fingerprint": "old"}, {"verdict": "unavailable"}):
            path.write_text(json.dumps(dict(fresh, **change)))
            self.assertEqual(self.cli(*self.gate())[0], 1)  # required reviewers must be fresh and pass

    def test_failed_task_needs_confirmation_until_cleanup_removes_it(self):
        self.init("--votes", "1")
        failed = council.RunResult(member="gemini", ok=False)
        with patch.object(council, "run_member", return_value=failed):
            self.assertEqual(self.cli(*self.task("gemini"))[0], 1)
        self.offer()
        self.refused("--workers-stopped", *self.accept())  # judged against the successor's epoch
        self.ok(*self.chair("cancel", *self.own(), "--user-confirmed"))
        self.ok("cleanup", "--dir", self.run_dir, *self.own())
        self.assertFalse((self.repo / ".council" / "worktrees" / "h1-gemini").exists())
        self.assertIn("removed", self.ledger()["ops"][0])
        self.offer()
        self.ok(*self.accept())
        self.assertEqual(self.status()["needs_reconcile"], [])
        self.assertEqual(self.ledger()["authors"], ["gemini"])

    def test_new_chair_is_never_offered_itself_and_policy_cannot_be_poisoned(self):
        self.init("--votes", "1")
        self.offer()
        self.ok(*self.accept())
        self.assertNotIn("codex", [c["name"] for c in self.ledger()["candidates"]])
        out = self.ok(*self.chair("checkpoint", *self.own("codex", 2)))
        self.assertIn("--to ", out)
        self.assertNotIn("--to codex", out)
        self.refused("fixed policy is unchanged", *self.gate("codex", 2), "--require", "claude")
        self.assertEqual(self.ledger()["policy"]["reviewers"], [])

    def test_ledger_containment_separates_routine_writes_from_tampering(self):
        self.init("--votes", "1", "--reviewers", "gemini", "--author", "ollama")
        self.ok(*self.run_cmd("consult", "codex"))

        def view():
            return council.snapshot(self.repo)["chair_ledgers"]

        before = view()
        self.ok(*self.chair("checkpoint", *self.own(), "--phase", "task"))
        self.ok(*self.run_cmd("consult", "gemini"))
        self.cli(*self.gate(), "--author", "claude")
        self.offer()
        self.assertEqual(council.ledger_tamper(before, view()), [])

        path = self.run_dir / "chair.json"
        original = path.read_text(encoding="utf-8")
        before = view()
        mutations = {
            "authors": lambda d: d.update(authors=[]),
            "reviewers": lambda d: d["policy"].update(reviewers=[]),
            "chair only": lambda d: d.update(chair="codex"),
            "owner": lambda d: d.update(chair="codex", chairs=["claude", "codex"]),
            "epoch without acceptance": lambda d: d.update(chair="codex", chairs=["claude", "codex"],
                                                            epoch=2, offer=None),
            "votes": lambda d: d["policy"].update(votes=2),
            "chair review": lambda d: d["policy"].update(chair_review=True),
            "history": lambda d: d.update(ops=[]),
            "op author": lambda d: d["ops"][0].update(member="claude"),
            "worktrees": lambda d: d.update(worktrees=[str(self.repo)]),
            "policy shape": lambda d: d.update(policy=[]),
            "op shape": lambda d: d.update(ops=[None]),
        }
        for name, mutate in mutations.items():
            with self.subTest(name=name):
                data = json.loads(original)
                mutate(data)
                path.write_text(json.dumps(data), encoding="utf-8")
                self.assertTrue(council.ledger_tamper(before, view()))
        self.refused("malformed", *self.run_cmd("consult", "codex"))
        path.write_text("[" * 100000, encoding="utf-8")
        self.assertTrue(council.ledger_tamper(before, view()))
        self.refused("refusing", *self.run_cmd("consult", "codex"))

    def test_session_and_release_events_replay_and_detect_tampering(self):
        self.init("--votes", "1")
        path = self.run_dir / "chair.json"
        base = council.load_ledger(self.run_dir)
        bound = {**base, "session": {"id": "sess1", "folder": ".council/sessions/s1", "run": self.run_dir.name}}
        council.save_ledger(self.run_dir, bound)
        before_bound = {"run": council.ledger_view(path)}
        entered = {
            **bound, "chair": "gemini", "chairs": ["claude", "gemini"], "epoch": 2,
            "chair_events": [{"action": "session", "from": "claude", "to": "gemini", "epoch": 1,
                              "assignment": "a1", "session_id": "sess1", "at": "t"}],
        }
        council.save_ledger(self.run_dir, entered)
        self.assertEqual(council.ledger_tamper(before_bound, {"run": council.ledger_view(path)}), [])
        released = {
            **entered,
            "chair_events": [*entered["chair_events"],
                             {"action": "release", "from": "gemini", "to": "gemini", "epoch": 2,
                              "session_id": "sess1", "at": "t2"}],
        }
        released.pop("session")
        council.save_ledger(self.run_dir, released)
        self.assertEqual(council.ledger_tamper(before_bound, {"run": council.ledger_view(path)}), [])

        # Tampering: stripping session without a release event, or binding an unbound run after init.
        stripped = {**entered}
        stripped.pop("session")
        council.save_ledger(self.run_dir, stripped)
        self.assertTrue(council.ledger_tamper(before_bound, {"run": council.ledger_view(path)}))
        council.save_ledger(self.run_dir, base)
        before_unbound = {"run": council.ledger_view(path)}
        council.save_ledger(self.run_dir, bound)
        self.assertTrue(council.ledger_tamper(before_unbound, {"run": council.ledger_view(path)}))

    def test_task_tolerates_journal_writes_and_flags_removed_authors(self):
        self.init("--votes", "1")

        def routine(name, prompt_file, workspace, *args, write=False, **kwargs):
            if write:
                self.ok(*self.chair("checkpoint", *self.own()))
                self.ok(*self.run_cmd("consult", "codex"))
            return self.fake_member(name, prompt_file, workspace, None, None, 0, write=write)

        with patch.object(council, "run_member", side_effect=routine):
            self.assertIn("DONE", self.ok(*self.task("gemini")))

        def tamper(name, prompt_file, workspace, *args, **kwargs):
            data = self.ledger()
            data["authors"] = []
            (self.run_dir / "chair.json").write_text(json.dumps(data), encoding="utf-8")
            return self.fake_member(name, prompt_file, workspace, None, None, 0, write=True)

        with patch.object(council, "run_member", side_effect=tamper):
            code, out = self.cli(*self.task("gemini"), "--task-id", "two")
        self.assertEqual(code, 1, out)
        self.assertIn("authors or required reviewers removed", out)

    def test_task_stages_only_while_owned_and_under_both_locks(self):
        self.init("--votes", "1")
        real, seen = council.worktree_changes, []

        def staging(wt):
            with self.assertRaises(TimeoutError), \
                    council._file_lock(self.run_dir / "chair.lock", timeout=0, required=True):
                pass
            seen.append(council.op_live(self.run_dir, self.ledger()["ops"][-1]))
            return real(wt)

        def lose_ownership(name, prompt_file, workspace, *args, **kwargs):
            data = self.ledger()
            data.update(chair="codex", chairs=["claude", "codex"], epoch=2)
            (self.run_dir / "chair.json").write_text(json.dumps(data), encoding="utf-8")
            return self.fake_member(name, prompt_file, workspace, None, None, 0, write=True)

        with patch.object(council, "worktree_changes", side_effect=staging):
            self.ok(*self.task("gemini"))
            self.assertEqual(seen, [True])
            with patch.object(council, "run_member", side_effect=lose_ownership):
                code, out = self.cli(*self.task("gemini"), "--task-id", "two")
        self.assertEqual((code, seen), (1, [True]), out)
        self.assertIn("SUPERSEDED", out)
        self.assertIn("ownership or vote count changed", out)
        wt = self.repo / ".council" / "worktrees" / "h1-two-gemini"
        staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=wt, check=True,
                                capture_output=True, text=True).stdout
        self.assertEqual(staged, "")
        self.assertFalse((self.run_dir / "two-gemini.task.json").exists())
        self.assertEqual(self.ledger()["ops"][-1]["status"], "superseded")
        self.assertEqual([o["unit"] for o in self.status()["needs_reconcile"]], ["two-gemini"])

    def test_run_is_bound_to_its_checkout_and_recorded_worktrees(self):
        (self.repo / ".council" / "enforce-commit-gate").write_text("")
        self.init("--votes", "1")
        alias = self.repo.parent / "elsewhere" / "h1"
        alias.mkdir()
        (alias / "brief.md").write_text("question\n")
        for kind in ("consult", "review"):
            self.refused("same name", kind, "--member", "codex", "--brief", alias / "brief.md")
        self.refused("same name", "gate", "--dir", alias)

        trees = self.repo / ".council" / "worktrees"
        stray = trees / "h1-codex"  # shares the run's prefix but was never journaled
        sh(self.repo, "git", "worktree", "add", "-q", "-b", "council/h1-codex", str(stray))
        self.refused("recorded", *self.run_cmd("review", "codex"), "--workspace", stray)
        self.refused("recorded", *self.gate(), "--workspace", stray)
        self.refused("not recorded", *self.task("codex"), "--continue")
        (stray / ".council" / "runs" / "x").mkdir(parents=True)
        self.refused("main checkout", "chair", "init", "--dir", stray / ".council" / "runs" / "x",
                     "--chairman", "claude")

        self.ok(*self.task("gemini"))
        wt = trees / "h1-gemini"
        self.ok(*self.run_cmd("review", "codex"), "--workspace", wt)
        self.ok(*self.gate(), "--workspace", wt)
        stamp = wt / ".council" / "approved.json"
        good = json.loads(stamp.read_text())

        def hook():
            return policy_gate.commit_gate(wt, [], [], [], "git commit -m x")

        self.assertIsNone(hook())
        copy = self.repo.parent / "elsewhere" / "copy"
        copy.mkdir()
        (copy / "chair.json").write_text((self.run_dir / "chair.json").read_text())
        for change in ({"run": ""}, {"run_id": ""}, {"run": str(copy)}, {"epoch": "1"}):
            with self.subTest(change=change):
                stamp.write_text(json.dumps(dict(good, **change)))
                self.assertEqual(hook()[0], "deny")
        stamp.write_text(json.dumps(good))
        ledger = self.ledger()
        for change in ({"checkout": str(copy)}, {"ops": []}):
            with self.subTest(change=change):
                (self.run_dir / "chair.json").write_text(json.dumps(dict(ledger, **change)))
                self.assertEqual(hook()[0], "deny")

    def test_init_adopts_exact_worktrees_of_earlier_tasks(self):
        self.ok("task", "--member", "gemini", "--brief", self.run_dir / "task.md")
        wt = self.repo / ".council" / "worktrees" / "h1-gemini"
        self.init("--votes", "1")
        self.assertEqual(self.ledger()["worktrees"], [str(wt)])
        self.ok(*self.run_cmd("review", "codex"), "--workspace", wt)

    # -- headless chair review (`chair init --chair-review`) --------------------
    def stage_change(self):
        (self.repo / "b.txt").write_text("b\n")
        sh(self.repo, "git", "add", "b.txt")

    def test_chair_review_needs_opt_in(self):
        self.stage_change()
        self.init("--votes", "1")
        self.refused("active chairman", *self.run_cmd("review", "claude"))

    def test_chair_cannot_be_a_required_reviewer(self):
        message = ("--reviewers cannot name the chair (claude): its review stops counting once it authors work, "
                   "so the run could never pass. Use --chair-review to let it count toward --votes instead.")
        for opt_in in ((), ("--chair-review",)):
            with self.subTest(opt_in=opt_in):
                self.refused(message, *self.chair("init", "--chairman", "claude", "--reviewers", "claude", *opt_in))

    def codex_task(self):
        self.ok(*self.task("codex"))
        return self.repo / ".council" / "worktrees" / "h1-codex"

    def review_in(self, member, wt, chair="claude", epoch=1):
        return (*self.run_cmd("review", member, chair, epoch), "--workspace", wt)

    def gate_in(self, wt, *extra):
        return (*self.gate(), "--workspace", wt, *extra)

    def test_chair_review_counts_for_work_another_member_wrote(self):
        self.init("--votes", "1", "--chair-review")
        self.assertIs(self.ledger()["policy"]["chair_review"], True)
        self.assertEqual(self.ledger()["policy"]["votes"], 1)
        wt = self.codex_task()
        self.ok(*self.review_in("claude", wt))
        self.refused("--require cannot name the chair (claude)", *self.gate_in(wt, "--require", "claude"))
        self.ok(*self.gate_in(wt))
        gate = json.loads((self.run_dir / "gate.json").read_text(encoding="utf-8"))
        self.assertEqual((gate["decision"], gate["members"]), ("pass", {"claude": "pass"}))
        self.assertEqual(json.loads((wt / ".council" / "approved.json").read_text())["chair_review"], "claude")
        # The author still never reviews its own work.
        self.refused("cannot review", *self.review_in("codex", wt))

    def test_chair_review_refused_outside_unedited_task_output(self):
        self.stage_change()
        self.init("--votes", "1", "--chair-review")
        self.refused("needs a task worktree", *self.run_cmd("review", "claude"))  # main checkout
        wt = self.codex_task()
        (wt / "src" / "codex.py").write_text("x = 2\n")  # the chair edits the worker's output
        self.refused("changed after its worker finished", *self.review_in("claude", wt))
        sh(wt, "git", "add", "-A")
        self.refused("changed after its worker finished", *self.review_in("claude", wt))
        # Another round keeps the edit on record, so the review can never count for this task.
        self.ok(*self.task("codex", "claude", 1, "--continue"))
        self.assertTrue(json.loads((self.run_dir / "codex.task.json").read_text())["foreign_edits"])
        self.refused("changed after its worker finished", *self.review_in("claude", wt))

    def test_chair_review_verdict_lapses_when_the_worktree_moves(self):
        self.init("--votes", "1", "--chair-review")
        wt = self.codex_task()
        self.ok(*self.review_in("claude", wt))
        (wt / "src" / "extra.py").write_text("y = 1\n")
        sh(wt, "git", "add", "-A")
        code, out = self.cli(*self.gate_in(wt))
        self.assertEqual(code, 1, out)
        self.assertIn("chair review ignored", out)

    def test_chair_review_default_votes_exclude_the_chair(self):
        self.init("--chair-review")
        self.assertEqual(self.ledger()["policy"]["votes"], 2)

    def test_chair_review_ends_when_the_chair_authors(self):
        self.refused("cannot review it", *self.chair("init", "--chairman", "claude", "--chair-review",
                                                     "--author", "claude"))
        self.init("--votes", "1", "--chair-review")
        wt = self.codex_task()
        self.ok(*self.review_in("claude", wt))
        self.ok(*self.gate_in(wt))
        code, out = self.cli(*self.gate_in(wt, "--author", "claude"))
        self.assertEqual(code, 1, out)
        self.assertFalse((wt / ".council" / "approved.json").exists())
        self.refused("active chairman", *self.review_in("claude", wt))

    def test_chair_review_stamp_lapses_after_a_chair_task(self):
        # An enforced gate needs every eligible reviewer: with gemini out, that is the chair alone.
        (self.repo / ".council" / "enforce-commit-gate").write_text("")
        gemini = patch.dict(council.load_config()["members"]["gemini"], {"enabled": False})
        gemini.start()
        self.addCleanup(gemini.stop)
        self.init("--votes", "1", "--chair-review")
        wt = self.codex_task()
        self.ok(*self.review_in("claude", wt))
        self.ok(*self.gate_in(wt))
        self.assertIsNone(self.hook(wt))
        (self.run_dir / "task-two.md").write_text("# Task\n\n## Allowed paths\n- src/**\n")
        self.ok("task", "--member", "claude", "--brief", self.run_dir / "task-two.md", *self.own(),
                "--task-id", "two")
        self.assertEqual(self.hook(wt)[0], "deny")

    def test_require_naming_an_author_chair_is_refused(self):
        self.init("--votes", "1", "--chair-review")
        self.refused("can never satisfy", *self.gate(), "--author", "claude", "--require", "claude")
        self.assertNotIn("claude", self.ledger()["policy"]["reviewers"])

    def test_chair_review_needs_an_enabled_chair(self):
        with patch.dict(council.load_config()["members"]["claude"], {"enabled": False}):
            self.refused("disabled", *self.chair("init", "--chairman", "claude", "--chair-review"))

    def test_chair_review_ends_at_a_transfer(self):
        self.init("--votes", "1", "--chair-review")
        wt = self.codex_task()
        self.offer()
        self.ok(*self.accept())
        self.refused("cannot review", *self.review_in("claude", wt, "codex", 2))
        self.refused("active chairman", *self.review_in("codex", wt, "codex", 2))

    def test_chair_review_flag_must_be_boolean(self):
        self.init("--chair-review")
        data = self.ledger()
        data["policy"]["chair_review"] = "yes"
        (self.run_dir / "chair.json").write_text(json.dumps(data), encoding="utf-8")
        self.refused("refusing", *self.run_cmd("consult", "codex"))

    def test_corrupt_or_ambiguous_ledger_fails_closed(self):
        self.init()
        (self.run_dir / "chair.json").write_text("{broken")
        self.refused("refusing", *self.run_cmd("consult", "codex"))
        (self.run_dir / "chair.json").unlink()
        self.refused("Cannot read", *self.gate())

    def test_legacy_runs_and_protection(self):
        self.refused("no chair ledger", *self.run_cmd("consult", "codex"))
        self.ok("consult", "--member", "codex", "--brief", self.run_dir / "brief.md")
        for member in ("codex", "gemini", "claude"):
            self.ok("review", "--member", member, "--brief", self.run_dir / "brief.md")
        (self.repo / ".council" / "enforce-commit-gate").write_text("")
        self.ok("gate", "--dir", self.run_dir)
        stamp = json.loads((self.repo / ".council" / "approved.json").read_text())
        self.assertEqual(set(stamp), {"staged_fingerprint", "source"})
        self.assertIsNone(self.hook())
        self.init()
        self.assertEqual(self.hook()[0], "deny")  # approval predates the ledger

        for name in ("chair.json", "chair.lock", "op-abc.oplock"):
            self.assertEqual(policy_gate.check_file_tool(str(self.run_dir / name), self.repo)[0], "deny")
        for action in ("handoff", "offer", "accept", "cancel"):
            command = f'python "C:\\x\\scripts\\council.py" chair {action} --dir r'
            self.assertEqual(policy_gate.check_shell(command, self.repo)[0], "ask")
        self.assertIsNone(policy_gate.check_shell("python scripts/council.py chair status --dir r", self.repo))

    # -- handoff: written notes plus a visible successor -----------------------
    def handoff(self, *extra, chair="claude", to="codex", opened=None, error=None):
        """Run `chair handoff` with the window mocked; `opened` collects each launch."""
        notes = self.repo.parent / "notes.md"
        if not notes.exists():
            notes.write_text("Finish the parser. One test still fails.\n", encoding="utf-8")

        def open_visible(argv, cwd, env):
            if opened is not None:
                opened.append((argv, cwd, env))
            if error:
                raise error
            return 4242

        with patch.object(council, "can_open_window", return_value=True), \
                patch.object(council, "open_visible", side_effect=open_visible):
            return self.cli("chair", "handoff", "--chairman", chair, "--to", to, "--notes", notes, *extra)

    def session_runs(self):
        return sorted((self.repo / ".council" / "runs").glob("*-handoff"))

    def test_session_handoff_opens_successor_which_then_takes_the_chair(self):
        (self.repo / "a.txt").write_text("uncommitted work\n")
        opened = []
        code, out = self.handoff("--user-confirmed", opened=opened)
        self.assertEqual(code, 0, out)
        (self.run_dir,) = self.session_runs()
        self.assertEqual((self.ledger()["chair"], self.ledger()["offer"]["to"]), ("claude", "codex"))
        ((argv, cwd, _),) = opened
        self.assertEqual((argv[0], len(argv), cwd), ("stub", 2, self.repo))
        self.assertIn(f".council/runs/{self.run_dir.name}/handoff-e1.md", argv[1])
        self.assertRegex(argv[1], r"^[A-Za-z0-9 ./_-]+$")  # survives a .cmd shim unquoted
        text = (self.run_dir / "handoff-e1.md").read_text(encoding="utf-8")
        self.assertIn("Finish the parser.", text)
        self.assertIn(f"--offer {self.ledger()['offer']['id']}", text)
        out = self.ok(*self.accept())  # no --accept-drift: the dirty tree is the baseline
        self.assertIn("continue the session from the handoff notes", out)
        self.assertEqual((self.ledger()["chair"], self.ledger()["epoch"]), ("codex", 2))

    def test_handoff_can_be_passed_on_from_the_successor(self):
        self.handoff("--user-confirmed")
        (self.run_dir,) = self.session_runs()
        self.ok(*self.accept())
        code, out = self.handoff("--dir", self.run_dir, "--epoch", 2, "--user-confirmed", chair="codex", to="claude")
        self.assertEqual(code, 0, out)
        self.assertTrue((self.run_dir / "handoff-e2.md").is_file())
        self.ok(*self.accept("claude", 2))
        self.assertEqual(self.ledger()["chairs"], ["claude", "codex", "claude"])

    def test_second_session_handoff_opens_no_second_window(self):
        opened = []
        self.handoff("--user-confirmed", opened=opened)
        code, out = self.handoff("--user-confirmed", opened=opened)
        self.assertEqual(code, 2)
        self.assertIn("already pending", out)
        self.assertEqual((len(opened), len(self.session_runs())), (1, 1))
        (self.run_dir,) = self.session_runs()
        code, out = self.handoff("--dir", self.run_dir, "--epoch", 1, "--user-confirmed", opened=opened)
        self.assertEqual((code, len(opened)), (2, 1), out)

    def test_offer_pending_on_another_run_refuses_either_kind_of_handoff(self):
        self.init()
        self.offer("gemini")
        other, opened = self.run_dir.with_name("h2"), []
        other.mkdir()
        self.ok("chair", "init", "--dir", other, "--chairman", "claude")
        for extra in ((), ("--dir", other, "--epoch", 1)):
            code, out = self.handoff("--user-confirmed", *extra, opened=opened)
            self.assertEqual(code, 2, out)
            self.assertIn("already pending", out)
        self.assertEqual((opened, self.session_runs()), ([], []))

    def test_failed_launch_keeps_the_chair_and_can_be_retried(self):
        code, out = self.handoff("--user-confirmed", error=OSError("it exited at once with code 1"))
        self.assertEqual(code, 2)
        self.assertIn("claude is still chair", out)
        (self.run_dir,) = self.session_runs()
        self.assertEqual((self.ledger()["chair"], self.ledger()["epoch"], self.ledger()["offer"]), ("claude", 1, None))
        code, out = self.handoff("--dir", self.run_dir, "--epoch", 1, "--user-confirmed")
        self.assertEqual(code, 0, out)

    def test_handoff_of_a_run_keeps_its_policy_and_next_action(self):
        self.init("--votes", "1", "--next", "review step2")
        code, out = self.handoff("--dir", self.run_dir, "--epoch", 1, "--user-confirmed")
        self.assertEqual(code, 0, out)
        self.assertEqual((self.ledger()["policy"]["votes"], self.ledger()["progress"]["next_action"]),
                         (1, "review step2"))
        self.assertEqual(self.session_runs(), [])
        self.refused("pending", *self.run_cmd("consult", "gemini"))

    def test_refused_handoff_creates_and_opens_nothing(self):
        opened = []
        (self.repo.parent / "empty.md").write_text(" \n")
        cases = [((), {}, "user's confirmation"),
                 (("--user-confirmed", "--notes", self.repo.parent / "empty.md"), {}, "is empty"),
                 (("--user-confirmed",), {"to": "claude"}, "already the chair"),
                 (("--user-confirmed", "--dir", self.run_dir), {}, "--epoch together")]
        for extra, names, text in cases:
            with self.subTest(text):
                code, out = self.handoff(*extra, opened=opened, **names)
                self.assertEqual(code, 2, out)
                self.assertIn(text, out)
        self.ok("chair", "report", "--member", "codex", "--reason", "quota")
        code, out = self.handoff("--user-confirmed", opened=opened)
        self.assertEqual(code, 2)
        self.assertIn("cooldown", out)
        self.assertEqual((opened, self.session_runs()), ([], []))

    def test_session_handoff_refuses_beside_running_work(self):
        self.init()
        opened = []
        real = council.load_ledger

        def running(run_dir):
            return {**real(run_dir), "ops": [{"id": "x", "status": "running"}]}

        with patch.object(council, "load_ledger", side_effect=running), \
                patch.object(council, "op_live", return_value=True):
            code, out = self.handoff("--user-confirmed", opened=opened)
        self.assertEqual(code, 2)
        self.assertIn("still running", out)
        self.assertEqual((opened, self.session_runs()), ([], []))

    def test_handoff_without_a_window_prints_the_first_prompt(self):
        opened = []
        code, out = self.handoff("--user-confirmed", "--no-launch", opened=opened)
        self.assertEqual((code, opened), (0, []), out)
        self.assertIn("with this first prompt", out)
        (self.run_dir,) = self.session_runs()
        self.assertEqual(self.ledger()["offer"]["to"], "codex")

    def test_successor_session_is_interactive_and_has_no_parent_identity(self):
        self.assertEqual(council.successor_argv("claude", "c", "p"), ["c", "p"])
        self.assertEqual(council.successor_argv("codex", "c", "p"), ["c", "p"])
        self.assertEqual(council.successor_argv("gemini", "c", "p"), ["c", "--prompt-interactive", "p"])
        parent = {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "CODEX_THREAD_ID": "t", "ANTIGRAVITY_X": "1",
                  "COUNCIL_CHAIRMAN": "claude", "OPENAI_API_KEY": "k", "GIT_CONFIG_COUNT": "0", "GIT_DIR": "d",
                  "ANTHROPIC_AUTH_TOKEN": "k", "OPENROUTER_API_KEY": "own", "CODEX_HOME": "h", "MY_SETTING": "kept"}
        with patch.dict(os.environ, parent):
            env = council.successor_env()
        self.assertEqual({k: env[k] for k in parent if k in env}, {"CODEX_HOME": "h", "MY_SETTING": "kept", "OPENROUTER_API_KEY": "own"})
        self.assertIsNone(council.detect_chairman(env))

    @unittest.skipUnless(os.name == "nt", "opens a Windows console")
    def test_launch_that_exits_at_once_is_a_failure(self):
        with patch.object(council, "NEW_CONSOLE", 0x8):  # DETACHED_PROCESS: no window in tests
            with self.assertRaisesRegex(OSError, "exited at once"):
                council.open_visible([sys.executable, "-c", "raise SystemExit(3)"], self.repo, dict(os.environ))

    @unittest.skipUnless(os.name == "nt", "opens a Windows console")
    def test_launched_session_is_outside_our_process_tree(self):
        # An agent's tool runner may kill its whole tree or job when `chair handoff` returns.
        shim = self.repo / "a&b c" / "agent.cmd"  # an npm-style shim on an awkward path
        shim.parent.mkdir()
        shim.write_text(f'@"{sys.executable}" %*\r\n')
        (self.repo / "child.py").write_text("""import os, pathlib, sys, time
pathlib.Path("child.tmp").write_text(f"{os.getppid()}|{sys.argv[1]}|{os.environ['MY_SETTING']}")
os.replace("child.tmp", "child.txt")  # never seen half-written
deadline = time.monotonic() + 60
while not os.path.exists("stop") and time.monotonic() < deadline:
    time.sleep(0.05)
""")
        with patch.object(council, "NEW_CONSOLE", 0x8):
            pid = council.open_visible([str(shim), "child.py", "first prompt"], self.repo,
                                       {**os.environ, "MY_SETTING": "a=b c"})
        try:
            report, deadline = self.repo / "child.txt", time.monotonic() + 30
            while not report.exists() and time.monotonic() < deadline:  # a busy machine may start it late
                time.sleep(0.05)
            parent, prompt, setting = report.read_text().split("|")
        finally:  # it must be gone before its working directory is removed
            (self.repo / "stop").touch()
            subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                            f"Wait-Process -Id {pid} -Timeout 30"], capture_output=True, timeout=60)
        self.assertNotEqual(int(parent), os.getpid())
        self.assertEqual((prompt, setting), ("first prompt", "a=b c"))


if __name__ == "__main__":
    unittest.main()
