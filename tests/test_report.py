"""Tests for the read-only evidence report (roadmap A-1, narrowed by backlog B-25)."""
from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import council_events  # noqa: E402
import council_report as report_mod  # noqa: E402

CORPUS = ROOT / "tests" / "fixtures" / "report" / "corpus.json"
EVENTS_REL = ".council/events/production-v1.jsonl"
UNKNOWN_ITEMS = ["first-pass acceptance", "task-gate linkage", "task-review linkage", "event coverage",
                 "integration", "release", "customer value"]


def materialize(checkout: Path) -> None:
    """Write the frozen corpus byte for byte (no newline translation)."""
    spec = json.loads(CORPUS.read_text(encoding="utf-8"))
    base = checkout / ".council"
    for rel in spec["dirs"]:
        (base / rel).mkdir(parents=True, exist_ok=True)
    files = {rel: json.dumps(value, indent=2) for rel, value in spec["records"].items()}
    files.update(spec["raw"])
    for rel, text in files.items():
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))


def walk_files(root: Path, base: Path) -> set[str]:
    return {Path(dirpath, name).relative_to(base).as_posix()
            for dirpath, _dirs, names in os.walk(root) for name in names}


def tree_state(root: Path) -> dict:
    """Every directory and file under root with size, mtime_ns and content hash."""
    state = {}
    for dirpath, dirs, names in os.walk(root):
        for name in dirs:
            path = Path(dirpath, name)
            state[path.relative_to(root).as_posix() + "/"] = path.stat().st_mtime_ns
        for name in names:
            path = Path(dirpath, name)
            info = path.stat()
            state[path.relative_to(root).as_posix()] = (
                info.st_size, info.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
    return state


def row(section: dict, **key) -> dict:
    found = [r for r in section["rows"] if all(r.get(k) == v for k, v in key.items())]
    assert len(found) == 1, (key, section["rows"])
    return found[0]


def all_keys(value) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in all_keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in all_keys(v)}
    return set()


class ReportTestCase(unittest.TestCase):
    def setUp(self):
        temp_root = Path(tempfile.gettempdir()).resolve()
        self.assertNotEqual(temp_root, ROOT, "Tests need a system temporary directory")
        temporary = tempfile.TemporaryDirectory(prefix="Council Report ", dir=temp_root)
        self.addCleanup(temporary.cleanup)
        self.checkout = Path(temporary.name).resolve() / "repo"
        self.checkout.mkdir()

    def build(self, run_glob=None) -> dict:
        return report_mod.build_report(self.checkout, run_glob)


class CorpusTest(ReportTestCase):
    def setUp(self):
        super().setUp()
        materialize(self.checkout)
        self.report = self.build()

    def test_every_file_has_exactly_one_status(self):
        files = self.report["files"]
        paths = [entry["path"] for entry in files]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual(set(paths), walk_files(self.checkout / ".council" / "runs", self.checkout))
        self.assertEqual(paths, sorted(paths))
        self.assertEqual(self.report["snapshot"]["files"]["by_status"],
                         {"used": 24, "archived": 1, "non-evidence": 8, "malformed": 1})
        self.assertEqual(self.report["snapshot"]["files"]["n"], 34)
        status = {entry["path"].removeprefix(".council/runs/"): entry for entry in files}
        self.assertEqual(status["20261102-beta/broken.task.json"]["status"], "malformed")
        self.assertEqual(status["20261102-beta/broken.task.json"]["reason"], "invalid")
        for rel in ("README.txt", "20261102-beta/sub/gate.json", "20261101-alpha/feature-codex.md.before-op5",
                    "20261101-alpha/op-op4.oplock", "20261101-alpha/chair.lock", "20261101-alpha/gemini.prompt.md"):
            self.assertEqual(status[rel]["status"], "non-evidence", rel)
        self.assertIsNone(status["README.txt"]["run"])
        archived = status["20261101-alpha/feature-codex.task.json.before-op5"]
        self.assertEqual((archived["status"], archived["provenance"], archived["displaced_by_op"],
                          archived["record_class"]), ("archived", "unresolved", "op5", "task"))

    def test_snapshot(self):
        snap = self.report["snapshot"]
        self.assertEqual(snap["runs"], {
            "n": 5, "unknown": 0, "ledgered": 2, "legacy": 3, "empty": 1,
            "sources": [".council/runs"],
            "note": "a run with a folder that could not be listed is unknown, not ledgered, legacy or empty",
        })
        self.assertEqual(snap["archived"]["n"], 1)
        self.assertEqual(snap["unlisted_directories"], [])
        flight = snap["in_flight"]
        self.assertEqual((flight["n"], flight["running"], flight["ledgers"], flight["unknown"]),
                         (7, 2, {"n": 2, "unknown": 1}, 2))
        self.assertEqual([(op["run"], op["op_id"], op["kind"], op["member"]) for op in flight["operations"]],
                         [("20261101-alpha", "op4", "review", "gemini"), ("20261101-alpha", "op5", "task", "codex")])
        log = snap["event_log"]
        raw = (self.checkout / EVENTS_REL).read_bytes()
        self.assertEqual({k: log[k] for k in ("status", "bytes", "grew_during_read", "events", "by_type",
                                               "duplicates_collapsed", "unsupported", "malformed",
                                               "trailing_partial_line")},
                         {"status": "present", "bytes": len(raw), "grew_during_read": False, "events": 5,
                          "by_type": {"dispatch.finished": 3, "task.classified": 2}, "duplicates_collapsed": 1,
                          "unsupported": 1, "malformed": 1, "trailing_partial_line": 1})
        failures = snap["write_failures"]
        self.assertEqual((failures["status"], failures["records"], failures["malformed"], failures["lower_bound"],
                          failures["by_reason"]), ("present", 2, 0, True, {"OSError": 1, "TimeoutError": 1}))
        self.assertRegex(snap["digest"], r"^sha256:[0-9a-f]{64}$")

    def test_worker_completion_from_artifacts(self):
        section = self.report["worker_completion_artifacts"]
        zero = dict.fromkeys(report_mod.OUTCOMES, 0)
        claude = row(section, member="claude")
        self.assertEqual(claude["outcomes"], dict(zero, timed_out=1, refused=1))
        self.assertEqual(claude["seconds"], {"n": 2, "unknown": 0, "median": 301.0, "p90": 600.0})
        self.assertEqual(claude["model_used"], {"n": 1, "unknown": 1, "counts": {"opus": 1}})
        codex = row(section, member="codex")
        self.assertEqual(codex["outcomes"], dict(zero, quota=1, failed=1))
        self.assertEqual(codex["seconds"], {"n": 2, "unknown": 0, "median": 9.5, "p90": 12.0})
        gemini = row(section, member="gemini")
        self.assertEqual(gemini["outcomes"], dict(zero, ok=1, auth=1, unknown=1))
        self.assertEqual((gemini["n"], gemini["unknown"]), (3, 1))
        self.assertEqual(gemini["seconds"], {"n": 2, "unknown": 1, "median": 16.5, "p90": 30.0})
        self.assertEqual(section["total"]["outcomes"],
                         dict(ok=1, failed=1, timed_out=1, quota=1, auth=1, refused=1, unknown=2))
        self.assertEqual((section["total"]["n"], section["total"]["unknown"]), (8, 2))
        self.assertEqual(section["total"]["seconds"], {"n": 6, "unknown": 2, "median": 9.5, "p90": 600.0})
        self.assertEqual(gemini["sources"], [f".council/runs/{run}/gemini.meta.json"
                                             for run in ("20261101-alpha", "20261102-beta", "20261103-gamma")])

    def test_missing_fields_are_unknown_never_zero(self):
        ollama = row(self.report["worker_completion_artifacts"], member="ollama")
        self.assertEqual((ollama["n"], ollama["unknown"], ollama["outcomes"]["unknown"]), (1, 1, 1))
        self.assertEqual(ollama["seconds"], {"n": 0, "unknown": 1, "median": None, "p90": None})
        self.assertEqual(ollama["model_used"], {"n": 0, "unknown": 1, "counts": {}})
        codex_tasks = row(self.report["integrity_artifacts"], member="codex")
        self.assertEqual(codex_tasks["unknown"], 1)  # legacy-codex.task.json has no status
        claude_tasks = row(self.report["integrity_artifacts"], member="claude")
        self.assertEqual(claude_tasks["violations"]["unknown"], 1)  # fix2-claude.task.json has no violations
        self.assertEqual(row(self.report["verification"]["verdicts"], reviewer="gemini")["unknown"], 1)
        self.assertEqual(row(self.report["verification"]["journaled_reviews"], member="claude")["unknown"], 1)
        self.assertEqual(self.report["gate_decisions"]["unknown"], 1)
        gemini_events = row(self.report["worker_completion_events"], member="gemini", kind="review", tier=None)
        self.assertEqual(gemini_events["model_used"], {"n": 1, "unknown": 1, "counts": {"gemini-3": 1}})

    def test_integrity_validation_from_artifacts(self):
        section = self.report["integrity_artifacts"]
        claude, codex = row(section, member="claude"), row(section, member="codex")
        self.assertEqual((claude["n"], claude["unknown"], claude["statuses"]), (2, 0, {"VIOLATION": 1, "FAILED": 1}))
        self.assertEqual(claude["violations"], {"n": 1, "unknown": 1, "total": 2, "records_with_violations": 1})
        self.assertEqual((codex["n"], codex["unknown"], codex["statuses"]), (3, 1, {"DONE": 1, "SUPERSEDED": 1}))
        self.assertEqual(codex["origins"], {"current": 2, "superseded": 1})
        self.assertEqual(section["total"], {
            "n": 5, "unknown": 1,
            "statuses": {"DONE": 1, "SUPERSEDED": 1, "VIOLATION": 1, "FAILED": 1},
            "violations": {"n": 4, "unknown": 1, "total": 2, "records_with_violations": 1},
            "sources": [
                ".council/runs/20261101-alpha/feature-codex.superseded-op9.json",
                ".council/runs/20261101-alpha/feature-codex.task.json",
                ".council/runs/20261102-beta/fix-claude.task.json",
                ".council/runs/20261102-beta/fix2-claude.task.json",
                ".council/runs/20261102-beta/legacy-codex.task.json",
            ],
        })

    def test_archived_records_are_excluded_from_tables(self):
        tables = {key: self.report[key] for key in (
            "worker_completion_artifacts", "integrity_artifacts", "verification", "gate_decisions")}
        self.assertNotIn(".before-", json.dumps(tables))
        self.assertNotIn("VIOLATION", row(self.report["integrity_artifacts"], member="codex")["statuses"])

    def test_verification_and_gate_decisions(self):
        verdicts = self.report["verification"]["verdicts"]
        self.assertEqual(verdicts["label"], "latest round only")
        self.assertEqual([(r["reviewer"], r["n"], r["unknown"], r["verdicts"]) for r in verdicts["rows"]],
                         [("claude", 1, 0, {"REVISE": 1}), ("codex", 1, 0, {"REJECT": 1}),
                          ("gemini", 3, 1, {"PASS": 2})])
        journaled = self.report["verification"]["journaled_reviews"]
        self.assertEqual(journaled["label"], "journaled, not proof of dispatch")
        self.assertEqual([(r["member"], r["n"], r["unknown"], r["statuses"]) for r in journaled["rows"]],
                         [("claude", 2, 1, {"failed": 1}), ("gemini", 2, 0, {"done": 1, "running": 1})])
        self.assertEqual((journaled["ledgers"], journaled["operations_of_unknown_kind"]),
                         ({"n": 2, "unknown": 1}, 1))
        gates = self.report["gate_decisions"]
        self.assertEqual(gates["label"], "latest gate only; not linked to a task")
        self.assertEqual((gates["n"], gates["unknown"], gates["decisions"]),
                         (4, 1, {"PASS": 1, "REVISE": 0, "REJECT": 1, "PAUSED": 1}))
        self.assertEqual([(r["run"], r["decision"]) for r in gates["runs"]],
                         [("20261101-alpha", "PAUSED"), ("20261102-beta", "PASS"), ("20261103-gamma", "REJECT"),
                          ("20261105-epsilon", "unknown")])
        self.assertEqual((gates["runs_without_gate_file"], gates["malformed_gate_files"]), (1, 0))

    def test_event_tables_match_the_deduplicated_log_and_stay_separate(self):
        events, counts = council_events.read_events(self.checkout / EVENTS_REL)
        self.assertEqual(counts["duplicates"], 1)
        completion = self.report["worker_completion_events"]
        self.assertEqual(completion["total"]["n"], sum(e["event_type"] == "dispatch.finished" for e in events))
        codex = row(completion, member="codex", kind="task", tier="standard")
        self.assertEqual((codex["n"], codex["outcomes"]["ok"]), (1, 1))
        gemini = row(completion, member="gemini", kind="review", tier=None)
        self.assertEqual((gemini["n"], gemini["outcomes"]["ok"], gemini["outcomes"]["quota"]), (2, 1, 1))
        self.assertEqual(gemini["seconds"], {"n": 2, "unknown": 0, "median": 7.0, "p90": 10.0})
        integrity = self.report["integrity_events"]
        self.assertEqual([(r["member"], r["statuses"], r["violations"]["total"]) for r in integrity["rows"]],
                         [("claude", {"VIOLATION": 1}, 2), ("codex", {"DONE": 1}, 0)])
        for key in ("worker_completion_events", "integrity_events"):
            self.assertEqual({s for r in self.report[key]["rows"] for s in r["sources"]}, {EVENTS_REL})
            self.assertIn("not joined", self.report[key]["note"])
        for key in ("worker_completion_artifacts", "integrity_artifacts"):
            self.assertNotIn(EVENTS_REL, {s for r in self.report[key]["rows"] for s in r["sources"]})

    def test_unknown_section_labels_and_no_linkage_claims(self):
        self.assertEqual([item["item"] for item in self.report["unknown"]], UNKNOWN_ITEMS)
        for item in self.report["unknown"]:
            self.assertEqual(item["value"], "unknown")
            self.assertRegex(item["reason"], r"increment 2|F-009")
        keys = all_keys({k: v for k, v in self.report.items() if k != "unknown"})
        self.assertFalse({k for k in keys if any(word in k.lower() for word in ("link", "first_pass", "accept"))})
        for gate in self.report["gate_decisions"]["runs"]:
            self.assertEqual(set(gate), {"run", "decision", "source"})
        text = report_mod.render_text(self.report)
        for label in ("latest round only", "journaled, not proof of dispatch",
                      "latest gate only; not linked to a task", report_mod.STATEMENT):
            self.assertIn(label, text)
        unknown_section = text.split("\nUnknown\n", 1)[1].split("\nLimitations\n", 1)[0]
        for item in UNKNOWN_ITEMS:
            self.assertIn(f"  {item}: unknown. ", unknown_section)
        outside = text.replace(unknown_section, "")
        self.assertNotIn("first-pass", outside.lower())
        self.assertEqual(outside.lower().count("link"), outside.lower().count("not linked to a task"))

    def test_human_output_answers_the_owner_questions(self):
        text = report_mod.render_text(self.report)
        # (a) final gate decisions across runs
        self.assertIn("runs with a gate.json: n=4 unknown=1 | PASS 1, REVISE 0, REJECT 1, PAUSED 1", text)
        self.assertIn("    20261101-alpha: PAUSED", text)
        # (b) task records per member, DONE versus VIOLATION or FAILED
        self.assertIn("  claude: n=2 unknown=0 | FAILED 1, VIOLATION 1 |", text)
        self.assertIn("  codex: n=3 unknown=1 | DONE 1, SUPERSEDED 1 |", text)
        # (c) final verdicts and journaled review operations per reviewer
        self.assertIn("  gemini: n=3 unknown=1 | PASS 2", text)
        self.assertIn("  gemini: n=2 unknown=0 | done 1, running 1", text)
        for line in text.splitlines():
            if line.startswith("  ") and ": n=" in line and not line.startswith("    "):
                self.assertIn("unknown=", line)

    def test_unstable_file_is_reread_then_malformed(self):
        target = self.checkout / ".council" / "runs" / "20261101-alpha" / "gate.json"
        real, calls = report_mod._stat, []

        def moving(path):
            info = real(path)
            if Path(path) == target:
                calls.append(path)
                return SimpleNamespace(st_size=info.st_size, st_mtime_ns=info.st_mtime_ns + len(calls))
            return info

        with patch.object(report_mod, "_stat", moving):
            report = self.build()
        self.assertEqual(len(calls), 2 * report_mod.MAX_ATTEMPTS)
        entry = next(e for e in report["files"] if e["path"].endswith("20261101-alpha/gate.json"))
        self.assertEqual((entry["status"], entry["reason"]), ("malformed", "unstable"))
        self.assertEqual(report["snapshot"]["files"]["malformed_reasons"], {"invalid": 1, "unstable": 1})
        alpha_gate = next(r for r in report["gate_decisions"]["runs"] if r["run"] == "20261101-alpha")
        self.assertEqual(alpha_gate["decision"], "unknown")
        self.assertEqual(report["gate_decisions"]["unknown"], 2)
        self.assertEqual(report["gate_decisions"]["malformed_gate_files"], 1)

    def test_file_that_settles_on_reread_is_used(self):
        target = self.checkout / ".council" / "runs" / "20261102-beta" / "gate.json"
        real, calls = report_mod._stat, []

        def settles(path):
            info = real(path)
            if Path(path) == target:
                calls.append(path)
                if len(calls) <= 2:
                    return SimpleNamespace(st_size=info.st_size, st_mtime_ns=info.st_mtime_ns + len(calls))
            return info

        with patch.object(report_mod, "_stat", settles):
            report = self.build()
        self.assertEqual(len(calls), 4)
        entry = next(e for e in report["files"] if e["path"].endswith("20261102-beta/gate.json"))
        self.assertEqual(entry["status"], "used")

    def test_report_object_is_deterministic(self):
        first = json.dumps(self.report, sort_keys=True)
        self.assertEqual(json.dumps(self.build(), sort_keys=True), first)
        real_enumerate, real_scan = report_mod._enumerate, report_mod._scan_root

        def shuffled(root, errors):
            found = real_enumerate(root, errors)
            random.Random(7).shuffle(found)
            return found

        def reversed_scan(root):
            res = real_scan(root)
            return (list(reversed(res[0])), list(reversed(res[1]))) if res is not None else None

        with patch.object(report_mod, "_enumerate", shuffled), \
                patch.object(report_mod, "_scan_root", reversed_scan):
            self.assertEqual(json.dumps(self.build(), sort_keys=True), first)
        rendered = json.loads(report_mod.render_json(self.report))
        self.assertEqual(set(rendered), {"generated_at", "report"})
        self.assertEqual(report_mod.render_json(self.report, "T"), report_mod.render_json(self.build(), "T"))

    def test_run_filter(self):
        report = self.build("20261102-*")
        self.assertEqual(report["snapshot"]["runs"]["n"], 1)
        self.assertEqual(report["snapshot"]["files"]["n"], 12)
        self.assertTrue(all(e["run"] == "20261102-beta" for e in report["files"]))
        self.assertEqual([r["member"] for r in report["worker_completion_artifacts"]["rows"]],
                         ["codex", "gemini", "ollama"])
        self.assertEqual([(r["member"], r["n"]) for r in report["worker_completion_events"]["rows"]],
                         [("gemini", 2)])
        self.assertEqual([r["member"] for r in report["integrity_events"]["rows"]], ["claude"])
        self.assertEqual(report["run_filter"], "20261102-*")


class EmptyCheckoutTest(ReportTestCase):
    def test_absent_runs_and_logs(self):
        report = self.build()
        snap = report["snapshot"]
        self.assertEqual(snap["runs"]["n"], 0)
        self.assertEqual(snap["files"]["n"], 0)
        self.assertEqual(snap["unlisted_directories"], [])
        self.assertEqual((snap["event_log"]["status"], snap["write_failures"]["status"]), ("absent", "absent"))
        self.assertEqual(report["worker_completion_events"]["total"]["n"], 0)
        self.assertEqual(report["gate_decisions"]["n"], 0)
        self.assertIn("Event log: absent", report_mod.render_text(report))
        self.assertFalse((self.checkout / ".council").exists())

    def test_empty_run_folder_and_empty_log(self):
        (self.checkout / ".council" / "runs" / "run-1").mkdir(parents=True)
        (self.checkout / EVENTS_REL).parent.mkdir(parents=True)
        (self.checkout / EVENTS_REL).write_bytes(b"")
        report = self.build()
        self.assertEqual(report["snapshot"]["runs"], {
            "n": 1, "unknown": 0, "ledgered": 0, "legacy": 1, "empty": 1,
            "sources": [".council/runs"],
            "note": "a run with a folder that could not be listed is unknown, not ledgered, legacy or empty",
        })
        self.assertEqual((report["snapshot"]["event_log"]["status"], report["snapshot"]["event_log"]["events"]),
                         ("present", 0))
        self.assertEqual(report["gate_decisions"]["runs_without_gate_file"], 1)


class CommandTest(ReportTestCase):
    def setUp(self):
        super().setUp()
        try:
            subprocess.run(["git", "init", "-q", str(self.checkout)], check=True, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            self.skipTest(f"git is unavailable: {exc}")
        materialize(self.checkout)
        self.state = self.checkout.parent / "state.json"

    def cli(self, *args):
        env = dict(os.environ, COUNCIL_STATE_PATH=str(self.state), PYTHONIOENCODING="utf-8")
        return subprocess.run([sys.executable, "-B", str(ROOT / "scripts" / "council.py"), "report", *args],
                              cwd=self.checkout, capture_output=True, text=True, encoding="utf-8", env=env,
                              timeout=120)

    def test_report_is_read_only(self):
        before = tree_state(self.checkout / ".council")
        text = self.cli()
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn(report_mod.STATEMENT, text.stdout)
        machine = self.cli("--json")
        self.assertEqual(machine.returncode, 0, machine.stderr)
        filtered = self.cli("--json", "--run", "20261101-*")
        self.assertEqual(filtered.returncode, 0, filtered.stderr)
        self.assertEqual(tree_state(self.checkout / ".council"), before)
        self.assertFalse(self.state.exists())
        output = json.loads(machine.stdout)
        self.assertEqual(set(output), {"generated_at", "report"})
        self.assertEqual(json.dumps(output["report"], sort_keys=True),
                         json.dumps(report_mod.build_report(self.checkout), sort_keys=True))
        self.assertEqual(json.loads(filtered.stdout)["report"]["snapshot"]["runs"]["n"], 1)

    def test_outside_a_repository(self):
        outside = self.checkout.parent / "not-a-repo"
        outside.mkdir()
        env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(self.checkout.parent))
        result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts" / "council.py"), "report"],
                                cwd=outside, capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
        self.assertEqual(result.returncode, 2)
        self.assertIn("cannot determine the main checkout", result.stderr)
        self.assertNotIn("production event", result.stderr)
        self.assertEqual(list(outside.iterdir()), [])


class Round2RegressionTest(ReportTestCase):
    def test_no_bytecode_without_dash_B(self):
        repo = self.checkout / "repo"
        scripts_copy = repo / "scripts"
        scripts_copy.mkdir(parents=True)
        for py in (ROOT / "scripts").glob("*.py"):
            (scripts_copy / py.name).write_bytes(py.read_bytes())
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True, timeout=30)
        materialize(repo)
        before_scripts = tree_state(scripts_copy)
        before_council = tree_state(repo / ".council")
        env = dict(os.environ, COUNCIL_STATE_PATH=str(self.checkout / "state.json"), PYTHONIOENCODING="utf-8")
        res = subprocess.run([sys.executable, str(scripts_copy / "council.py"), "report", "--json"],
                             cwd=repo, capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(tree_state(scripts_copy), before_scripts)
        self.assertEqual(tree_state(repo / ".council"), before_council)

    def test_shared_read_allows_concurrent_atomic_write(self):
        import council
        chair = self.checkout / "chair.json"
        chair.write_text('{"epoch": 1}', encoding="utf-8")
        with report_mod._open_shared(chair) as stream:
            council._write_utf8_atomic(chair, '{"epoch": 2}')
            self.assertEqual(stream.read(), b'{"epoch": 1}')
        self.assertEqual(chair.read_text(encoding="utf-8"), '{"epoch": 2}')

    def test_unavailable_and_unparseable_verdicts_are_unknown(self):
        for run, verdict in (("run-1", "unavailable"), ("run-2", "unparseable"), ("run-3", "PASS")):
            rd = self.checkout / ".council" / "runs" / run
            rd.mkdir(parents=True)
            (rd / "codex.verdict.json").write_text(json.dumps({"member": "codex", "verdict": verdict}),
                                                   encoding="utf-8")
        report = self.build()
        codex_row = row(report["verification"]["verdicts"], reviewer="codex")
        self.assertEqual((codex_row["n"], codex_row["unknown"], codex_row["verdicts"]), (3, 2, {"PASS": 1}))
        self.assertEqual([(r["run"], r["verdict"]) for r in report["verification"]["verdicts"]["runs"]],
                         [("run-1", "UNAVAILABLE"), ("run-2", "UNPARSEABLE"), ("run-3", "PASS")])

    def test_same_length_in_place_log_rewrite_is_unstable(self):
        log_path = self.checkout / EVENTS_REL
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text('{"event_id":"1"}\n', encoding="utf-8")
        real_stat, calls = report_mod._stat, []

        def rewrite_stat(path):
            info = real_stat(path)
            if Path(path) == log_path:
                calls.append(True)
                if len(calls) == 2:
                    return SimpleNamespace(st_size=info.st_size, st_mtime_ns=info.st_mtime_ns + 1,
                                           st_dev=info.st_dev, st_ino=info.st_ino)
            return info

        with patch.object(report_mod, "_stat", rewrite_stat):
            unstable = self.build()
        self.assertEqual(unstable["snapshot"]["event_log"]["status"], "unstable")

        calls.clear()

        def append_stat(path):
            info = real_stat(path)
            if Path(path) == log_path:
                calls.append(True)
                if len(calls) == 2:
                    return SimpleNamespace(st_size=info.st_size + 10, st_mtime_ns=info.st_mtime_ns + 1,
                                           st_dev=info.st_dev, st_ino=info.st_ino)
            return info

        with patch.object(report_mod, "_stat", append_stat):
            appended = self.build()
        self.assertEqual(appended["snapshot"]["event_log"]["status"], "present")
        self.assertTrue(appended["snapshot"]["event_log"]["grew_during_read"])

    def test_disappearing_run_is_marked_unknown(self):
        (self.checkout / ".council" / "runs" / "run-ok").mkdir(parents=True)
        (self.checkout / ".council" / "runs" / "run-ok" / "gate.json").write_text('{"decision": "PASS"}',
                                                                                 encoding="utf-8")
        with patch.object(report_mod, "_scan_root", return_value=(["run-ok", "run-gone"], [])):
            report = self.build()
        self.assertEqual(report["snapshot"]["runs"]["unknown"], 1)
        self.assertEqual(report["snapshot"]["runs"]["empty"], 0)
        self.assertEqual(report["gate_decisions"]["runs_without_gate_file"], 0)

    def test_unconfirmed_posix_replace_skips_ledger_and_fallback_publishes(self):
        import council
        rd = self.checkout / ".council" / "runs" / "run-1"
        rd.mkdir(parents=True)
        chair = rd / "chair.json"
        chair.write_text('{"ops": [{"id": "op1", "status": "running"}]}', encoding="utf-8")
        real_open = report_mod._open_shared

        def forbid_chair(path):
            if Path(path).name == "chair.json":
                raise AssertionError("chair.json should not be opened when POSIX replace is unconfirmed")
            return real_open(path)

        with patch.object(report_mod, "_supports_posix_replace", return_value=False), \
                patch.object(report_mod, "_open_shared", forbid_chair):
            report = self.build()
        self.assertEqual(report["snapshot"]["in_flight"]["ledgers"], {"n": 1, "unknown": 1})
        self.assertEqual(report["verification"]["journaled_reviews"]["ledgers"], {"n": 1, "unknown": 1})

        if os.name == "nt":
            import ctypes
            with patch("ctypes.WinDLL") as mock_dll:
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                mock_dll.return_value = k32
                with patch.object(k32, "SetFileInformationByHandle", return_value=0), \
                        patch("ctypes.get_last_error", return_value=50):
                    council._write_utf8_atomic(chair, '{"ops": []}')
            self.assertEqual(json.loads(chair.read_text(encoding="utf-8")), {"ops": []})

    def test_same_size_same_mtime_inode_change_retries(self):
        rd = self.checkout / ".council" / "runs" / "run-1"
        rd.mkdir(parents=True)
        gate = rd / "gate.json"
        gate.write_text('{"decision": "PASS"}', encoding="utf-8")
        real_fstat, calls = report_mod._fstat, []

        def inode_shift(fd):
            info = real_fstat(fd)
            calls.append(True)
            if len(calls) == 1:
                return SimpleNamespace(st_dev=info.st_dev, st_ino=(info.st_ino or 1) + 999)
            return info

        with patch.object(report_mod, "_fstat", inode_shift):
            report = self.build()
        self.assertEqual(len(calls), 2)
        self.assertEqual(report["gate_decisions"]["decisions"]["PASS"], 1)

    def test_shared_read_allows_concurrent_preserve_rename(self):
        target = self.checkout / "sample.json"
        archived = self.checkout / "sample.json.before-op1"
        target.write_text('{"a": 1}', encoding="utf-8")
        with report_mod._open_shared(target) as stream:
            os.replace(target, archived)
            target.write_text('{"a": 2}', encoding="utf-8")
            self.assertEqual(stream.read(), b'{"a": 1}')
        self.assertEqual(target.read_text(encoding="utf-8"), '{"a": 2}')
        self.assertEqual(archived.read_text(encoding="utf-8"), '{"a": 1}')

    def test_nonstandard_constants_and_extreme_durations(self):
        run_dir = self.checkout / ".council" / "runs" / "run-edge"
        run_dir.mkdir(parents=True)
        (run_dir / "gate.json").write_text('{"decision": NaN}', encoding="utf-8")
        (run_dir / "a-codex.meta.json").write_text(f'{{"member": "codex", "status": "DONE", "seconds": {10**400}}}',
                                                  encoding="utf-8")
        (run_dir / "b-codex.meta.json").write_text('{"member": "codex", "status": "DONE", "seconds": 1e308}',
                                                  encoding="utf-8")
        (run_dir / "c-codex.meta.json").write_text('{"member": "codex", "status": "DONE", "seconds": 1e308}',
                                                  encoding="utf-8")
        (self.checkout / report_mod.council_events.FAILURES).parent.mkdir(parents=True, exist_ok=True)
        (self.checkout / report_mod.council_events.FAILURES).write_text('{"reason": Infinity}\n', encoding="utf-8")
        report = self.build()
        gate_entry = next(e for e in report["files"] if e["path"].endswith("run-edge/gate.json"))
        self.assertEqual((gate_entry["status"], gate_entry["reason"]), ("malformed", "invalid"))
        self.assertEqual(report["snapshot"]["write_failures"]["malformed"], 1)
        codex_row = row(report["worker_completion_artifacts"], member="codex")
        self.assertEqual(codex_row["seconds"]["unknown"], 1)
        self.assertEqual(codex_row["seconds"]["median"], 1e308)
        rendered = report_mod.render_json(report, "T")
        self.assertIn("1e+308", rendered)

    def test_running_op_without_kind_and_per_run_verdicts(self):
        for run, verdict in (("run-1", "PASS"), ("run-2", "REJECT")):
            rd = self.checkout / ".council" / "runs" / run
            rd.mkdir(parents=True)
            (rd / "codex.verdict.json").write_text(json.dumps({"member": "codex", "verdict": verdict}),
                                                   encoding="utf-8")
        (self.checkout / ".council" / "runs" / "run-1" / "chair.json").write_text(json.dumps({
            "ops": [{"id": "op-nk", "status": "running"}, {"id": "op-ns", "kind": "task"}]
        }), encoding="utf-8")
        report = self.build()
        flight = report["snapshot"]["in_flight"]
        self.assertEqual((flight["n"], flight["running"], flight["unknown"]), (2, 1, 1))
        self.assertEqual(flight["operations"][0]["op_id"], "op-nk")
        self.assertEqual([(r["run"], r["verdict"]) for r in report["verification"]["verdicts"]["runs"]],
                         [("run-1", "PASS"), ("run-2", "REJECT")])
        text = report_mod.render_text(report)
        self.assertIn("run-1: codex PASS (.council/runs/run-1/codex.verdict.json)", text)
        self.assertIn("run-2: codex REJECT (.council/runs/run-2/codex.verdict.json)", text)

    def test_unlistable_run_and_parse_time_rewrite_retry(self):
        rd = self.checkout / ".council" / "runs" / "run-1"
        rd.mkdir(parents=True)
        (rd / "gate.json").write_text('{"decision": "PASS"}', encoding="utf-8")
        real_parse, bumped, should_bump = report_mod._parse_json, [], [False]
        real_stat = report_mod._stat

        def parse_bump(data):
            bumped.append(True)
            if len(bumped) == 1:
                should_bump[0] = True
            return real_parse(data)

        def stat_bump(path):
            info = real_stat(path)
            if Path(path).name == "gate.json" and should_bump[0]:
                should_bump[0] = False
                return SimpleNamespace(st_size=info.st_size, st_mtime_ns=info.st_mtime_ns + 1)
            return info

        with patch.object(report_mod, "_parse_json", parse_bump), patch.object(report_mod, "_stat", stat_bump):
            report = self.build()
        self.assertEqual(len(bumped), 2)
        self.assertEqual(report["gate_decisions"]["decisions"]["PASS"], 1)

        with patch.object(report_mod, "_scan_root", return_value=None):
            unlisted = self.build()
        self.assertIsNone(unlisted["snapshot"]["runs"]["n"])
        self.assertIn("Runs: n=unknown", report_mod.render_text(unlisted))


class LocalCorpusTest(unittest.TestCase):
    """Owner's machine only: the real corpus is accounted for file by file (skipped in CI)."""

    def test_local_corpus_accounts_for_every_file(self):
        if os.environ.get("CI"):
            self.skipTest("local corpus check is skipped in CI")
        try:
            checkout = council_events.resolve_primary_checkout(ROOT, "git")
        except OSError:
            checkout = None
        if checkout is None or not (checkout / ".council" / "runs").is_dir():
            self.skipTest("no local .council/runs corpus")
        runs = checkout / ".council" / "runs"
        before = walk_files(runs, checkout)
        start = time.perf_counter()
        result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts" / "council.py"), "report", "--json"],
                                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=300)
        elapsed = time.perf_counter() - start
        after = walk_files(runs, checkout)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)["report"]
        reported = [entry["path"] for entry in report["files"]]
        self.assertEqual(len(reported), len(set(reported)))
        # Live runs may add or remove files meanwhile; everything stable is accounted for.
        self.assertLessEqual(before & after, set(reported))
        self.assertLessEqual(set(reported), before | after)
        print(f"\nlocal corpus: {len(reported)} files, {report['snapshot']['runs']['n']} runs, "
              f"report --json in {elapsed:.2f}s (target < 5 s)", file=sys.stderr)


if __name__ == "__main__":
    unittest.main()
