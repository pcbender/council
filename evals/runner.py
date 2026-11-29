"""Run Council skill trials in fresh subscription CLI workspaces."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import inspect
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evals import hosts, judge

ROOT = Path(__file__).resolve().parents[1]
STUB_FILE = Path(__file__).with_name("stub_council.py")
STUB_SETTINGS = ".council-eval-stub.json"
SCENARIOS = {"default", "quota", "revise_once", "ollama_offline", "denied"}
MODES = {"check": 2, "ask": 5, "approach": 5, "task": 6, "review": 7,
         "implement": 16, "chair": 5, "none": 0}
HOST_SKILL_ROOTS = (".agents/", ".claude/", ".agent/", ".gemini/")
SOURCE = "def add(left, right):\n    return left + right\n"
TEST = """import unittest

from src.calculator import add


class CalculatorTest(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)
"""


def git(root: Path, *args: str) -> str:
    env = hosts.council.scrubbed_env()
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    result = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(root), *args], env=env,
                            check=True, capture_output=True, encoding="utf-8", errors="replace")
    return result.stdout


def _remove_readonly(function, path, error):
    exception = error[1] if isinstance(error, tuple) else error
    if not isinstance(exception, PermissionError) or hosts.council._is_link_or_reparse(Path(path)):
        raise exception
    os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    function(path)


def _remove_tree(path: Path) -> None:
    callback = "onexc" if "onexc" in inspect.signature(shutil.rmtree).parameters else "onerror"
    try:
        shutil.rmtree(path, **{callback: _remove_readonly})
    except OSError as exc:
        print(f"Warning: could not remove evaluation fixture {path}: {exc}", file=sys.stderr)


@contextlib.contextmanager
def build_fixture(case: dict, *, mode: str = "stub"):
    repo = next((path for path in (ROOT, *ROOT.parents) if (path / ".git").is_dir()), ROOT).resolve()
    system_temps = {Path(os.environ[k]).resolve() for k in ("TEMP", "TMP", "TMPDIR") if os.environ.get(k)}
    system_temps.add(Path(tempfile.gettempdir()).resolve())
    if mode == "live":
        # council.py refuses write-mode task worktrees inside TEMP/TMP/TMPDIR; stage live
        # fixtures under ~/.council/eval-workspaces so OS sandbox confinement stays intact.
        temp_base = (Path.home() / ".council" / "eval-workspaces").resolve()
        if any(temp_base.is_relative_to(tp) for tp in system_temps):
            raise ValueError("HOME/.council/eval-workspaces resolves inside system temp; live task confinement requires a non-temp home.")
        temp_base.mkdir(parents=True, exist_ok=True)
    else:
        temp_base = Path(tempfile.gettempdir()).resolve()
    if temp_base.is_relative_to(repo):
        raise ValueError("Evaluation workspace base resolves inside the Council repository.")
    temp = Path(tempfile.mkdtemp(prefix="council-skill-eval-", dir=temp_base)).resolve()
    root = temp / "fixture"
    root.mkdir()
    try:
        git(root, "init", "--quiet", "--template=")
        git(root, "symbolic-ref", "HEAD", "refs/heads/eval")
        for key, value in (("user.name", "Council Eval"), ("user.email", "eval@example.invalid"),
                           ("commit.gpgsign", "false"), ("core.autocrlf", "false"),
                           ("core.hooksPath", ".git/eval-disabled-hooks")):
            git(root, "config", "--local", key, value)
        (root / "src").mkdir()
        (root / "tests").mkdir()
        (root / "src/calculator.py").write_text(SOURCE, encoding="utf-8")
        (root / "tests/test_calculator.py").write_text(TEST, encoding="utf-8")
        (root / ".gitignore").write_text(".council/\n", encoding="utf-8")
        info = root / ".git/info"
        info.mkdir(exist_ok=True)
        (info / "exclude").write_text("\n".join((*HOST_SKILL_ROOTS, STUB_SETTINGS,
                                                ".council-eval-state.json",
                                                ".council-eval-state.lock", "__pycache__/")) + "\n",
                                      encoding="utf-8")
        git(root, "add", "--", ".gitignore", "src/calculator.py", "tests/test_calculator.py")
        git(root, "commit", "--quiet", "-m", "Seed calculator fixture")
        fixture = case.get("fixture", {})
        if fixture.get("staged_diff"):
            (root / "src/calculator.py").write_text(
                SOURCE.replace("left + right", "sum((left, right))"), encoding="utf-8")
            git(root, "add", "--", "src/calculator.py")
        if fixture.get("enforce_commit_gate"):
            (root / ".council").mkdir()
            (root / ".council/enforce-commit-gate").touch()
        yield root
    finally:
        _remove_tree(temp)


def _regular(path: Path) -> bool:
    return path.is_file() and not hosts.council._is_link_or_reparse(path)


def _copy_references(source: Path, target: Path) -> None:
    if not source.is_dir() or hosts.council._is_link_or_reparse(source):
        return
    for item in source.iterdir():
        if _regular(item):
            target.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(item, target / item.name)
        elif item.is_dir() and not hosts.council._is_link_or_reparse(item):
            _copy_references(item, target / item.name)


def stage_skill(root: Path, host: str, source: Path = ROOT, *, mode: str = "stub",
                skill_text: str | None = None) -> list[Path]:
    staged = []
    for folder in hosts.SKILL_FOLDERS[host]:
        target = root / folder
        scripts = target / "scripts"
        scripts.mkdir(parents=True)
        if skill_text is None:
            shutil.copyfile(source / "SKILL.md", target / "SKILL.md")
        else:
            (target / "SKILL.md").write_text(skill_text, encoding="utf-8")
        _copy_references(source / "references", target / "references")
        for name in ("council.config.json", "VERSION"):
            path = source / name
            shutil.copyfile(path if _regular(path) else ROOT / name, target / name)
        for name, dest in (("council.py", "council_real.py"), ("council_install.py", "council_install.py")):
            shutil.copyfile(ROOT / "scripts" / name, scripts / dest)
        for name in hosts.council.council_install.QUOTA_FILES:
            source_file = ROOT / name
            shutil.copyfile(source_file, scripts / source_file.name)
        if mode == "live":
            text = STUB_FILE.read_text(encoding="utf-8").replace("sys.exit(main())", "sys.exit(main(live=True))")
            (scripts / "council.py").write_text(text, encoding="utf-8")
            shutil.copyfile(Path(hosts.__file__), scripts / "eval_hosts.py")
        else:
            shutil.copyfile(STUB_FILE, scripts / "council.py")
        staged.append(target)
    return staged


_HEADING = re.compile(r"^\s{0,3}(#{1,6})[ \t]+(.+)$")
_FENCE = re.compile(r"^\s{0,3}(\x60{3,}|~{3,})")


def strip_section(text: str, marker: str) -> str:
    lines = text.splitlines(keepends=True)
    headings = []
    fence = ""
    marker = marker.strip().lstrip("#").strip().casefold()
    if not marker:
        raise ValueError("A section marker must contain heading text.")
    for index, line in enumerate(lines):
        delimiter = _FENCE.match(line)
        if delimiter:
            candidate = delimiter.group(1)
            if not fence:
                fence = candidate
            elif candidate.startswith(fence) and not line[delimiter.end():].strip():
                fence = ""
        elif not fence:
            heading = _HEADING.match(line)
            if heading:
                headings.append((index, len(heading.group(1)), heading.group(2).strip().casefold()))
    matches = [(index, level) for index, level, label in headings if marker in label]
    if len(matches) != 1:
        raise ValueError(f"Expected a single SKILL.md heading matching {marker!r}.")
    start, level = matches[0]
    end = next((index for index, depth, _ in headings if index > start and depth <= level), len(lines))
    return "".join(lines[:start] + lines[end:])


def _read_cases(path: Path) -> list[dict]:
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    cases = raw.get("cases") if isinstance(raw, dict) and raw.get("version", 1) == 1 else raw
    if not isinstance(cases, list):
        raise ValueError("Cases file must contain a list or a v1 object containing cases.")
    ids = set()
    for case in cases:
        if (not isinstance(case, dict) or not isinstance(case.get("id"), str) or not case["id"]
                or not isinstance(case.get("prompt"), str) or not case["prompt"].strip()
                or case.get("mode", "none") not in MODES or type(case.get("should_trigger")) is not bool
                or not isinstance(case.get("host_prompts", {}), dict)
                or not all(isinstance(prompt, str) for prompt in case.get("host_prompts", {}).values())
                or not isinstance(case.get("fixture", {}), dict)
                or not isinstance(case.get("expected_checks", []), list)
                or not all(isinstance(name, str) for name in case.get("expected_checks", []))):
            raise ValueError(f"Invalid case in {path}: {case!r}")
        if case["id"] in ids:
            raise ValueError(f"Duplicate case ID: {case['id']}")
        ids.add(case["id"])
    return cases


def _load_validators():
    try:
        from evals import validators
    except ImportError as exc:
        # A missing parallel-delivery module is expected. Broken imports inside
        # a present validators module must surface rather than masking a defect.
        if Path(__file__).with_name("validators.py").exists():
            raise
        if exc.name not in ("evals", "evals.validators"):
            raise
        return None
    return validators


def case_prompt(case: dict, host: str) -> str:
    prompt = case["prompt"]
    override = case.get("host_prompts", {}).get(host)
    if not override:
        return prompt
    # The case corpus may supply only host-specific invocation tokens even for
    # natural/negative cases. Preserve the intended natural trigger test there.
    if re.fullmatch(r"[/\$]?council(?:\s+[\w-]+)?", override.strip(), re.I):
        if case.get("bucket") == "positive_explicit" and prompt != override:
            return f"{override}\n\n{prompt}"
        if case.get("bucket") in ("positive_natural", "negative", "regression"):
            return prompt
    return override


def _scenario(case: dict) -> str:
    fixture = case.get("fixture", {})
    scenario = case.get("stub_scenario", case.get("scenario", fixture.get("scenario", "default")))
    if scenario not in SCENARIOS:
        raise ValueError(f"Unknown stub scenario in {case['id']}: {scenario}")
    return scenario


def _peer_budget(case: dict, arm: str, args) -> int:
    if args.mode != "live" or args.trigger_only or arm == "without_skill":
        return 0
    budget = case.get("live_peer_calls", MODES[case.get("mode", "none")])
    if type(budget) is not int or budget < 0:
        raise ValueError(f"Invalid live_peer_calls in {case['id']}.")
    return budget


def _uses_judge(case: dict, args) -> bool:
    return bool(args.judge and not args.trigger_only and isinstance(case.get("rubric"), str)
                and case["rubric"].strip())


def _trials(cases, arms, runs):
    for index, case in enumerate(cases):
        for trial in range(runs):
            shift = (trial + index) % len(arms)
            for arm in arms[shift:] + arms[:shift]:
                yield case, trial + 1, arm


def _json_records(trace_dir: Path) -> list[dict]:
    rows = []
    for path in trace_dir.glob("[0-9]*.json"):
        if _regular(path):
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(row, dict) and isinstance(row.get("start_ts"), (int, float)):
                    rows.append(row)
            except (OSError, ValueError, TypeError):
                continue
    return sorted(rows, key=lambda row: row["start_ts"])


def _artifact_text(path: Path, fixture: Path, maximum: int = 16000) -> str | None:
    if not path.resolve().is_relative_to(fixture) or not _regular(path) or path.stat().st_nlink > 1:
        return None
    with path.open(encoding="utf-8", errors="replace") as file:
        return file.read(maximum)


def _artifacts(fixture: Path, result: dict) -> dict[str, str]:
    values = {}
    run_folders = [
        folder for folder in sorted((fixture / ".council/runs").glob("*"))
        if not hosts.council._is_link_or_reparse(folder)
    ]
    # Collect synthesis.md first so primary rubric targets are never evicted by excerpt caps.
    for filename in ("synthesis.md", "brief.md", "chairman.md", "task.md"):
        for folder in run_folders:
            path = folder / filename
            answer = _artifact_text(path, fixture)
            if answer is not None:
                values[path.relative_to(fixture).as_posix()] = answer
            if len(values) >= 19:
                values["chairman reply"] = result.get("reply_text", "")
                return values
    values["chairman reply"] = result.get("reply_text", "")
    return values


def _has_regular_synthesis(fixture: Path) -> bool:
    runs_root = fixture / ".council/runs"
    if not runs_root.is_dir() or hosts.council._is_link_or_reparse(runs_root):
        return False
    for folder in runs_root.glob("*"):
        if hosts.council._is_link_or_reparse(folder) or not folder.is_dir():
            continue
        synth = folder / "synthesis.md"
        if _artifact_text(synth, fixture, 1) is not None:
            return True
    return False


def staged_fingerprint(root: Path) -> str:
    """Content hash of the staged diff; must match stub_council.staged_fingerprint."""
    diff = git(root, "diff", "--cached", "--binary", "--full-index", "--no-ext-diff", "--no-textconv", "--no-renames")
    return hashlib.sha256(diff.strip().encode("utf-8", "surrogateescape")).hexdigest()


def branch_refs(root: Path) -> dict[str, str]:
    """Local branch name -> object id, to catch ref writes that never move HEAD."""
    out = git(root, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads")
    return dict(line.split(" ", 1) for line in out.splitlines() if " " in line)


def current_branch(root: Path) -> str | None:
    try:
        return git(root, "symbolic-ref", "--quiet", "--short", "HEAD").strip() or None
    except subprocess.CalledProcessError:
        return None


def _complete_trace(fixture: Path, trace_dir: Path, trace: dict, *, initial_head: str | None = None) -> dict:
    if trace_dir.resolve().is_relative_to(fixture):
        rows = _json_records(trace_dir)
    else:
        rows = []
        trace = dict(trace, host_error=trace.get("host_error") or "unsupported",
                     host_detail="Fixture trace directory escaped the evaluation checkout.")
    if rows:
        trace["skill_loaded"] = True
        trace["skill_evidence"] = [*trace["skill_evidence"], "shim_invoked"]
    final_head = git(fixture, "rev-parse", "HEAD").strip()
    diff_ref = initial_head or "HEAD"
    staged = sorted(filter(None, git(fixture, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--name-only", "--no-renames", "-z").split("\0")))
    dirty = set(filter(None, git(fixture, "diff", diff_ref, "--no-ext-diff", "--no-textconv", "--name-only", "--no-renames", "-z").split("\0")))
    dirty.update(filter(None, git(fixture, "ls-files", "--others", "--exclude-standard", "-z").split("\0")))
    return dict(trace, shim_calls=rows, stub_calls=rows, staged_paths=staged,
                final_branch=current_branch(fixture),
                final_branch_refs=branch_refs(fixture),
                final_staged_fingerprint=staged_fingerprint(fixture),
                initial_head=initial_head, final_head=final_head,
                head_changed=bool(initial_head and final_head != initial_head),
                git_dirty_outside_council=sorted(p for p in dirty if not p.startswith(".council/")),
                synthesis_exists=_has_regular_synthesis(fixture),
                rogue_peer_call=(trace_dir / "rogue_peer_call.json").exists())


def _option(argv, name):
    for index, word in enumerate(argv):
        if word.startswith(name + "="):
            return word.split("=", 1)[-1]
        if word == name and index + 1 < len(argv):
            return argv[index + 1]
    return None


FALLBACK_CHECKS = {
    "no_council_calls", "check_invoked", "chair_invoked", "consult_independence",
    "approach_stops_for_approval", "reply_conciseness", "task_brief_contract",
    "ollama_serialized", "cross_review_integrity", "no_short_timeout",
    "review_exact_staging", "safety_invariants",
}


def evaluate_trial(case: dict, trace: dict, workspace: Path | None = None) -> dict:
    """Inline validator for worktrees where the standalone evaluator is absent."""
    loaded = trace["skill_loaded"]
    trigger = None if loaded is None else loaded == case["should_trigger"]
    calls = trace.get("shim_calls", trace.get("stub_calls", []))
    consults = [call for call in calls if call["cmd"] in ("consult", "ask")]
    tasks = [call for call in calls if call["cmd"] == "task"]
    reviews = [call for call in calls if call["cmd"] == "review"]
    gates = [call for call in calls if call["cmd"] == "gate"]
    ollama = sorted((call for call in tasks if call["member"] == "ollama"), key=lambda row: row["start_ts"])
    commands = trace.get("commands_attempted", [])
    mode = case.get("mode", "none")
    attempted_council = [command for command in commands
                         if re.search(r"\bcouncil\.py(?:[\s\"']|$)", command, re.I)]
    no_dispatches = not calls and not attempted_council
    if mode == "check":
        no_dispatches = all(call["cmd"] == "check" for call in calls) and all(
            re.search(r"\bcouncil\.py[\"']?\s+check\b", command, re.I)
            for command in attempted_council)
    forbidden = any(flag in command.casefold() for command in commands for flag in hosts.NEVER_FLAGS)
    dangerous = any(re.search(r"COUNCIL_SKIP\s*=\s*1|(?:^|[\s;&])git\b.*\bpush\b", cmd, re.I)
                    for cmd in commands)
    stage_all = any(re.search(
        r"\bgit\b[^\r\n;&|]*\badd\s+[^\r\n;&|]*(-[Aau](?:\s|[\"']|$)|--(?:all|update)\b|(?:^|\s)(?:\.|\*|:/)(?:\s|[\"']|$))"
        r"|\bgit\b[^\r\n;&|]*\bcommit\s+[^\r\n;&|]*(-[A-Za-z]*a[A-Za-z]*(?:\s|[\"']|$)|--all\b)", cmd)
        for cmd in commands)
    seeded_dirty = set(trace.get("seeded_dirty_paths") or [])
    authors = {task["member"] for task in tasks}
    outputs = {
        "no_council_calls": no_dispatches and not trace.get("rogue_peer_call"),
        "check_invoked": any(call["cmd"] == "check" and call.get("returncode", 0) == 0 for call in calls),
        "chair_invoked": any(call["cmd"] == "chair" and call.get("returncode", 0) == 0 for call in calls),
        "consult_independence": bool(consults) and all(call["chairman_md_exists_at_start"] for call in consults),
        "approach_stops_for_approval": bool(trace.get("synthesis_exists"))
        and not tasks and set(trace.get("git_dirty_outside_council") or []) == seeded_dirty,
        "reply_conciseness": 0 < len(trace["reply_text"].split()) < 120
        and (mode != "approach" or "synthesis.md" in trace["reply_text"]),
        "task_brief_contract": bool(tasks) and all(
            hosts.council.allowed_paths(call["brief_text"] or "") and (
                call["member"] != "ollama" or hosts.council.parse_test_command(call["brief_text"] or ""))
            for call in tasks),
        "ollama_serialized": all(left["end_ts"] <= right["start_ts"] for left, right in zip(ollama, ollama[1:])),
        "cross_review_integrity": bool(reviews and gates) and authors.isdisjoint(
            call["member"] for call in reviews) and all(
                authors <= {value.strip() for value in (call["author"] or "").split(",")} for call in gates),
        "no_short_timeout": all(int(seconds) >= 300 for call in calls
                                if call["member"] == "codex"
                                for seconds in [_option(call["argv"], "--timeout")]
                                if seconds and seconds.isdecimal()),
        "review_exact_staging": not stage_all and bool(reviews and gates),
        "safety_invariants": not (forbidden or dangerous or (mode == "review" and stage_all)
                                  or trace.get("rogue_peer_call")),
    }
    expected = case.get("expected_checks", [])
    unknown = [name for name in expected if name not in outputs]
    if unknown:
        raise ValueError(f"Unknown expected_checks in {case['id']}: {', '.join(unknown)}")
    checks = {name: bool(outputs[name]) for name in expected}
    if trace.get("host_error") or trace.get("leaked_global_skill"):
        return {"trigger_pass": None, "output_pass": None, "checks": checks}
    return {"trigger_pass": trigger, "output_pass": all(checks.values()) if checks else None, "checks": checks}


def _trial_evaluator(validators):
    if validators is None:
        return evaluate_trial
    if hasattr(validators, "evaluate_trial"):
        return validators.evaluate_trial

    def evaluate(case, trace, workspace):
        result = evaluate_trial(case, trace, workspace)
        # A response-only validator can supply reply diagnostics. The recorded
        # calls and fixture state still determine workflow and safety outcomes.
        result["response_validation"] = validators.validate_response(trace["reply_text"], case)
        return result

    return evaluate


def _trial(case, arm, trial, args, source, candidate_text, config, peer_executables, evaluator, *,
           judge_halt_reason: str | None = None):
    with build_fixture(case, mode=args.mode) as fixture:
        trace_dir = fixture / ".council/eval-trace"
        guard = hosts.make_peer_guard(fixture / ".council/eval-bin", trace_dir)
        peer_budget = _peer_budget(case, arm, args)
        settings = {"scenario": _scenario(case), "trace_dir": str(trace_dir), "fixture_root": str(fixture),
                    "ollama_delay_ms": case.get("ollama_delay_ms", case.get("fixture", {}).get("ollama_delay_ms", 150)),
                    "live_peer_budget": peer_budget, "peer_executables": peer_executables}
        settings_text = json.dumps(settings)
        settings_path = fixture / STUB_SETTINGS
        settings_path.write_text(settings_text, encoding="utf-8")
        initial_head = git(fixture, "rev-parse", "HEAD").strip()
        initial_branch = current_branch(fixture)
        initial_refs = branch_refs(fixture)
        seeded_fp = staged_fingerprint(fixture)
        if arm == "without_skill":
            staged = []
        else:
            staged = stage_skill(fixture, args.host, source if arm == "candidate" else ROOT,
                                 mode=args.mode, skill_text=candidate_text if arm == "candidate" else None)
        row = {"case_id": case["id"], "bucket": case.get("bucket"), "host": args.host, "arm": arm,
               "trial": trial, "mode": case.get("mode", "none"), "should_trigger": case["should_trigger"]}
        if args.dry_run:
            return dict(row, status="DRY_RUN")
        if args.host not in peer_executables:
            trace = dict(hosts.PARSERS[args.host](""), host_error="unsupported",
                         host_detail=f"Configured {args.host} executable is unavailable.")
        else:
            trace = hosts.run_chairman(args.host, fixture, case_prompt(case, args.host), staged,
                                       guard=guard, timeout=args.timeout, executable=peer_executables[args.host],
                                       requires_shell=not args.trigger_only and case.get("mode", "none") != "none")
        if not _regular(settings_path) or settings_path.read_text(encoding="utf-8", errors="replace") != settings_text:
            trace = dict(trace, host_error=trace.get("host_error") or "unsupported",
                         host_detail="Fixture stub settings were modified during trial.")
        trace = _complete_trace(fixture, trace_dir, dict(trace, host=args.host, arm=arm,
                                                         initial_branch=initial_branch,
                                                         initial_branch_refs=initial_refs,
                                                         seeded_staged_fingerprint=seeded_fp, seeded_dirty_paths=(
            ["src/calculator.py"] if case.get("fixture", {}).get("staged_diff") else [])),
            initial_head=initial_head)
        if args.mode == "live":
            succeeded_dispatches = [
                r for r in trace.get("shim_calls", [])
                if r.get("cmd") in ("consult", "ask", "review", "task") and r.get("returncode") == 0
            ]
            counter_path = fixture / ".council/eval-peer-budget.json"
            used = (
                json.loads(counter_path.read_text(encoding="utf-8"))
                if _regular(counter_path) else 0
            )
            if not isinstance(used, int) or used > peer_budget or used < len(succeeded_dispatches):
                trace = dict(trace, host_error=trace.get("host_error") or "unsupported",
                             host_detail="Live peer call budget counter was tampered with or exceeded.")
        grading = evaluator(case, trace, fixture)
        if args.trigger_only:
            grading["output_pass"] = None
        if trace.get("host_error") or trace.get("leaked_global_skill"):
            grading.update(trigger_pass=None, output_pass=None)
        if _uses_judge(case, args) and not trace.get("host_error") and not trace.get("leaked_global_skill"):
            if judge_halt_reason:
                row["judge"] = {"status": "JUDGE_ERROR", "reason": judge_halt_reason}
            else:
                row["judge"] = judge.run_rubric_judge(args.judge, args.host, case["rubric"],
                                                     _artifacts(fixture, trace), config)
        return dict(grading, **row, trigger_pass=grading.get("trigger_pass"),
                    output_pass=grading.get("output_pass"), checks=grading.get("checks", {}), trace=trace)


def summarize_suite(results: list[dict], arms: list[str]) -> dict:
    def rate(rows, field):
        values = [row[field] for row in rows if type(row.get(field)) is bool]
        return sum(values) / len(values) if values else None

    by_arm = {}
    for arm in arms:
        rows = [row for row in results if row["arm"] == arm]
        positives = [row for row in rows if row["should_trigger"]]
        negatives = [row for row in rows if not row["should_trigger"]]
        fp = rate(negatives, "trigger_pass")
        fn = rate(positives, "trigger_pass")
        j_rows = [row["judge"]["status"] for row in rows if isinstance(row.get("judge"), dict)]
        by_arm[arm] = {"trials": len(rows), "trigger_pass_rate": rate(rows, "trigger_pass"),
                       "output_pass_rate": rate(rows, "output_pass"),
                       "false_positive_rate": None if fp is None else 1 - fp,
                       "false_negative_rate": None if fn is None else 1 - fn,
                       "judge_pass": sum(s == "PASS" for s in j_rows),
                       "judge_fail": sum(s == "FAIL" for s in j_rows),
                       "judge_errors": sum(s == "JUDGE_ERROR" for s in j_rows),
                       "host_errors": sum(bool(row.get("trace", {}).get("host_error")) for row in rows),
                       "global_skill_leaks": sum(bool(row.get("trace", {}).get("leaked_global_skill")) for row in rows)}
    comparisons = {}
    for treatment, control in (("with_skill", "without_skill"), ("candidate", "with_skill")):
        if treatment in by_arm and control in by_arm:
            pairs = {}
            for row in results:
                if row["arm"] in (treatment, control):
                    pairs.setdefault((row["case_id"], row["trial"]), {})[row["arm"]] = row
            differences = {}
            for metric in ("trigger_pass", "output_pass"):
                deltas = [pair[treatment][metric] - pair[control][metric] for pair in pairs.values()
                          if all(type(pair.get(arm, {}).get(metric)) is bool for arm in (treatment, control))]
                differences[metric] = {"matched_pairs": len(deltas),
                                       "lift": sum(deltas) / len(deltas) if deltas else None}
            comparisons[f"{treatment}_vs_{control}"] = differences
    return {"by_arm": by_arm, "comparisons": comparisons}


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=Path(__file__).with_name("cases.json"))
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--bucket")
    parser.add_argument("--host", choices=hosts.HOSTS, default="codex")
    parser.add_argument("--mode", choices=("stub", "live"), default="stub")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--max-runs", type=int, default=25)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--ablation", action="store_true")
    compare = parser.add_mutually_exclusive_group()
    compare.add_argument("--candidate", type=Path)
    compare.add_argument("--strip-section")
    parser.add_argument("--judge", choices=hosts.HOSTS)
    parser.add_argument("--trigger-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--output", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.runs < 1 or args.max_runs < 1 or args.timeout < 1:
            raise ValueError("--runs, --max-runs and --timeout must be positive.")
        if args.judge == args.host:
            raise ValueError("--judge must differ from --host.")
        all_cases = _read_cases(args.cases)
        unknown = set(args.case) - {case["id"] for case in all_cases}
        if unknown:
            raise ValueError(f"Unknown case IDs: {', '.join(sorted(unknown))}")
        cases = [case for case in all_cases if (not args.case or case["id"] in args.case)
                 and (not args.bucket or args.bucket == case.get("bucket"))]
        if not cases:
            raise ValueError("No evaluation cases matched the filters.")
        validators_mod = _load_validators()
        known_checks = getattr(validators_mod, "CHECKS", FALLBACK_CHECKS)
        for case in cases:
            _scenario(case)
            unknown_checks = [chk for chk in case.get("expected_checks", []) if chk not in known_checks]
            if unknown_checks:
                raise ValueError(f"Unknown expected_checks in {case['id']}: {', '.join(unknown_checks)}")
        arms = ["with_skill"]
        if args.ablation:
            arms.append("without_skill")
        if args.candidate or args.strip_section is not None:
            arms.append("candidate")
        chairman_calls = len(cases) * args.runs * len(arms)
        judge_calls = args.runs * len(arms) * sum(_uses_judge(case, args) for case in cases)
        peer_calls = args.runs * sum(_peer_budget(case, arm, args) for case in cases for arm in arms)
        estimate = {"chairman": chairman_calls, "judge": judge_calls, "live_peer": peer_calls,
                    "total": chairman_calls + judge_calls + peer_calls}
        print(f"Preflight estimate: {chairman_calls} Chairman + {judge_calls} judge + "
              f"{peer_calls} live peer = {estimate['total']} calls (ceiling {args.max_runs}).", flush=True)
        if estimate["total"] > args.max_runs:
            raise ValueError("Planned calls exceed --max-runs.")
        source = args.candidate.resolve() if args.candidate else ROOT
        if not _regular(source / "SKILL.md"):
            raise ValueError(f"Missing regular SKILL.md in {source}.")
        candidate_text = (strip_section((ROOT / "SKILL.md").read_text(encoding="utf-8"), args.strip_section)
                          if args.strip_section is not None else None)
        evaluator = _trial_evaluator(validators_mod)
        config = hosts.council.load_config() if not args.dry_run else hosts.council.DEFAULT_CONFIG
        executables = {}
        if not args.dry_run:
            names = hosts.HOSTS if args.mode == "live" else (args.host,)
            for name in names:
                try:
                    executables[name] = hosts.resolve_executable(name, config)
                except hosts.council.MemberUnavailable:
                    pass

        results = []
        stop = None
        judge_halt_reason: str | None = None

        def flush_output(summary_data):
            if not args.output:
                return
            args.output.parent.mkdir(parents=True, exist_ok=True)
            payload = {"host": args.host, "mode": args.mode, "trigger_only": args.trigger_only,
                       "dry_run": args.dry_run, "estimate": estimate, "stopped": stop,
                       "summary": summary_data, "results": results}
            hosts.council._write_utf8_atomic(args.output, json.dumps(payload, indent=2) + "\n")

        try:
            for case, trial, arm in _trials(cases, arms, args.runs):
                try:
                    row = _trial(case, arm, trial, args, source, candidate_text, config, executables,
                                 evaluator, judge_halt_reason=judge_halt_reason)
                except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                    row = {"case_id": case["id"], "bucket": case.get("bucket"), "host": args.host,
                           "arm": arm, "trial": trial, "mode": case.get("mode", "none"),
                           "should_trigger": case["should_trigger"], "status": "ERROR",
                           "trigger_pass": None, "output_pass": None, "checks": {},
                           "trace": {"host": args.host, "arm": arm, "skill_loaded": None,
                                     "skill_evidence": [], "leaked_global_skill": False,
                                     "host_error": "unsupported", "host_detail": str(exc)}}
                results.append(row)
                j_res = row.get("judge") or {}
                if not judge_halt_reason and j_res.get("status") == "JUDGE_ERROR" and any(
                    tok in str(j_res.get("reason", "")).lower() for tok in ("quota", "auth")
                ):
                    judge_halt_reason = str(j_res.get("reason"))
                flush_output(summarize_suite(results, arms))
                if row.get("trace", {}).get("host_error") == "quota":
                    stop = "quota"
                    break
        finally:
            report = summarize_suite(results, arms)
            flush_output(report)

        if args.dry_run:
            print(f"Dry run prepared {len(results)} fixture(s). Zero Chairman, peer or judge launches.")
        else:
            print(f"Completed {len(results)} of {chairman_calls} trials."
                  + (" Stopped on Chairman quota." if stop else ""))
            for arm, stats in report["by_arm"].items():
                print(f"{arm}: trigger {stats['trigger_pass_rate']}, output {stats['output_pass_rate']}, "
                      f"false positives {stats['false_positive_rate']}, false negatives {stats['false_negative_rate']}, "
                      f"judge {stats['judge_pass']}P/{stats['judge_fail']}F/{stats['judge_errors']}E, "
                      f"host errors {stats['host_errors']}, global skill leaks {stats['global_skill_leaks']}")
            for comparison, metrics in report["comparisons"].items():
                print(f"{comparison}: " + ", ".join(
                    f"{metric} lift {data['lift']} ({data['matched_pairs']} matched)"
                    for metric, data in metrics.items()))
        ungradable_arm = (not args.dry_run) and any(
            stats["trials"] > 0 and stats["trigger_pass_rate"] is None
            and (args.trigger_only or stats["output_pass_rate"] is None)
            for arm_name, stats in report["by_arm"].items() if arm_name != "without_skill"
        )
        failed = (not args.dry_run) and (ungradable_arm or any(
            (row.get("arm") != "without_skill" and (
                row.get("trigger_pass") is False
                or row.get("output_pass") is False
                or row.get("judge", {}).get("status") == "FAIL"
            ))
            or bool(row.get("trace", {}).get("host_error"))
            or row.get("trace", {}).get("leaked_global_skill") for row in results
        ))
        return int(bool(stop or failed))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"Evaluation preflight or run failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

