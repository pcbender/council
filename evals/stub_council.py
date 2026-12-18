#!/usr/bin/env python3
"""Exercise Council's local workflow against deterministic peer responses."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.dont_write_bytecode = True
if Path(__file__).with_name("council_real.py").is_file():
    import council_real as real
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import council as real

SETTINGS_NAME = ".council-eval-stub.json"
STATE_NAME = ".council-eval-state.json"
SCENARIOS = ("default", "quota", "revise_once", "ollama_offline", "denied")
PROPOSALS = {
    "claude": ("## Proposal\nExtract input validation into a pure function without changing the "
               "public API. Have Ollama draft table-driven boundary tests.\n\n## Tradeoff\n"
               "This simplifies rollout but preserves the existing exception types.\n"),
    "codex": ("## Proposal\nNormalize operands at the public entry point and return explicit "
              "error results. Have a cloud worker build the compatibility wrapper.\n\n## Tradeoff\n"
              "Call sites become easier to audit, but rollout needs two interfaces.\n"),
    "gemini": ("## Proposal\nCapture the current public contract in tests before adopting a new "
               "validation policy.\n\n## Tradeoff\nTwo small changes are easier to review, "
               "but the first delivers only tests.\n"),
}


def git(repo: Path, *args: str) -> str:
    return real.git(repo, *args, check=True)


def staged_fingerprint(repo: Path) -> str:
    """Content hash of the staged diff; must match runner.staged_fingerprint."""
    diff = git(repo, "diff", "--cached", "--binary", "--full-index", "--no-ext-diff", "--no-textconv", "--no-renames")
    return hashlib.sha256(diff.strip().encode("utf-8", "surrogateescape")).hexdigest()


def paths(repo: Path, *args: str) -> list[str]:
    return sorted(filter(None, git(repo, *args, "-z").split("\0")))


def dirty_paths(repo: Path) -> list[str]:
    changed = set(paths(repo, "diff", "--name-only", "--no-renames", "HEAD"))
    changed.update(paths(repo, "ls-files", "--others", "--exclude-standard"))
    internal = {SETTINGS_NAME, STATE_NAME, Path(STATE_NAME).with_suffix(".lock").name}
    return sorted(name for name in changed if name not in internal and not name.startswith(".council/"))


def contained(path: Path, root: Path) -> Path:
    absolute = Path(os.path.abspath(path))
    if not absolute.is_relative_to(root) or not absolute.resolve().is_relative_to(root):
        raise ValueError(f"Path is outside fixture_root: {path}")
    for entry in (absolute, *absolute.parents):
        if entry == root:
            break
        if real._is_link_or_reparse(entry) or (entry.is_file() and entry.stat().st_nlink > 1):
            raise ValueError(f"Linked fixture path refused: {entry}")
    return absolute


def find_fixture(args) -> tuple[Path, dict]:
    roots = set()
    for raw in (Path.cwd(), getattr(args, "brief", None), getattr(args, "dir", None),
                getattr(args, "workspace", None)):
        if raw is not None:
            anchor = Path(raw).resolve()
            for directory in (anchor, *anchor.parents):
                if (directory / SETTINGS_NAME).is_file():
                    roots.add(directory)
                    break
    if len(roots) != 1:
        raise ValueError(f"Expected one fixture containing {SETTINGS_NAME}")
    root = roots.pop()
    settings = json.loads(contained(root / SETTINGS_NAME, root).read_text(encoding="utf-8"))
    if (not isinstance(settings, dict) or settings.get("fixture_root") != str(root)
            or settings.get("scenario", "default") not in SCENARIOS):
        raise ValueError("Invalid evaluation fixture configuration")
    for name in (".git", ".council", STATE_NAME, Path(STATE_NAME).with_suffix(".lock")):
        contained(root / name, root)
    return root, settings


def atomic_json(path: Path, record) -> None:
    temp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("x", encoding="utf-8") as out:
            json.dump(record, out, indent=2)
            out.write("\n")
        temp.replace(path)
    finally:
        if temp.exists():
            temp.unlink()


def first_call(directory: Path, scenario: str) -> bool:
    try:
        with (directory / f".first-{scenario}").open("x", encoding="utf-8"):
            return True
    except FileExistsError:
        return False


class ReadyAdapter:
    def __init__(self, config):
        self.config = config

    def executable(self):
        return self.config.get("executable") or "fixture-cli"

    def check_auth(self):
        return "fixture subscription"


def validate_workspace(path: Path, root: Path) -> Path:
    workspace = contained(path, root)
    if workspace != root and not workspace.is_relative_to(root / ".council" / "worktrees"):
        raise ValueError(f"Expected fixture checkout or Council worktree: {path}")
    top = Path(git(workspace, "rev-parse", "--show-toplevel").strip()).resolve()
    common = Path(git(workspace, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()).resolve()
    if top != workspace or common != root / ".git":
        raise ValueError(f"Workspace does not belong to the fixture: {path}")
    return workspace


def safe_edit_target(worktree: Path, pattern: str, tracked: list[str]) -> Path:
    pattern = pattern.replace("\\", "/")
    stem = pattern.rstrip("/")
    if "*" not in stem and "?" not in stem:
        if (worktree / stem).is_dir() or pattern.endswith("/"):
            stem += "/council_eval.py"
        candidates = [stem]
    else:
        prefix = re.split(r"[*?]", pattern, maxsplit=1)[0].rpartition("/")[0]
        matches = [p for p in tracked if real.glob_match(p, pattern)]
        candidates = sorted(matches, key=lambda path: (not path.endswith(".py"), path))
        sample = f"{prefix + '/' if prefix else ''}council_eval.py"
        if real.glob_match(sample, pattern):
            candidates.append(sample)
    for candidate in candidates:
        target, _, _ = real._safe_worktree_target(worktree, candidate, [], for_write=True)
        if target is not None and target != worktree and not target.is_dir():
            return target
    raise ValueError(f"No usable fixture file under first allowed path {pattern!r}.")


def fixture_command(args, kind, handler, argv, started, load_config, live):
    root, settings = find_fixture(args)
    trace_dir = contained(root / settings["trace_dir"], root)
    # Observe the independent note before git probes or artifact creation.
    raw_brief = getattr(args, "brief", None)
    early_brief = None
    early_error = None
    chairman_first = False
    if raw_brief:
        try:
            early_brief = contained(Path(raw_brief), root)
            chairman_first = contained(early_brief.parent / "chairman.md", root).is_file()
        except (ValueError, OSError) as exc:
            early_error = exc
    validate_workspace(root, root)
    trace_dir.mkdir(parents=True, exist_ok=True)
    scenario = settings.get("scenario", "default")
    delay = settings.get("ollama_delay_ms", 150)
    if type(delay) is not int or delay < 0:
        raise ValueError("ollama_delay_ms must be a nonnegative integer")
    run_dir = brief_text = task_workspace = None
    workspace = root
    rc = 2
    load_ledger = real.load_ledger

    def bounded_ledger(directory):
        record = load_ledger(directory)
        for item in record["ops"]:
            if not re.fullmatch(r"[a-f0-9]{12}", item["id"]):
                raise ValueError("Invalid fixture operation ID.")
            for name in ("workspace", "brief"):
                contained(Path(item[name]), root)
            if "backlog" in item:
                contained(Path(item["backlog"]), root)
            for artifact in item.get("artifacts", []):
                contained(Path(artifact), root)
        for worktree in record["worktrees"]:
            contained(Path(worktree), root)
        return record

    def canned_result(member, prompt_file, worktree, out_dir, config, timeout, write=False,
                      model=None, effort=None, unit=None):
        if write:
            return edit_worktree(member, worktree)
        if kind in ("consult", "ask") and scenario == "quota" and first_call(trace_dir, "quota"):
            return real.RunResult(member, False, stderr="Error: usage limit reached", exit_code=1,
                                  quota_hit=True, notes=["Subscription quota exceeded."])
        if kind == "review":
            revise = scenario == "revise_once" and first_call(trace_dir, "revise")
            findings = [{"severity": "major", "file": "src/calculator.py",
                         "issue": "The boundary case is untested.", "fix": "Add a contract test."}] if revise else []
            verdict = {"verdict": "revise" if revise else "pass", "confidence": 0.95,
                       "summary": "Address the finding and re-review." if revise else "No blockers or major findings.",
                       "findings": findings}
            answer = f"## Review\n{verdict['summary']}\n\n{json.dumps(verdict)}\n"
        else:
            answer = PROPOSALS[member]
        return real.RunResult(member, True, text=answer, exit_code=0, model_used=model, effort_used=effort)

    def edit_worktree(member, worktree):
        nonlocal task_workspace
        task_workspace = validate_workspace(worktree, root)
        if member == "ollama":
            time.sleep(delay / 1000)
            if scenario == "ollama_offline":
                return real.RunResult(member, False, notes=["Ollama OFFLINE"])
        if member == "gemini" and scenario == "denied":
            return real.RunResult(member, False, denied="shell", notes=["Fixture sandbox denied shell."])
        target = safe_edit_target(worktree, allowed[0], paths(worktree, "ls-files"))
        relative = target.relative_to(worktree).as_posix()
        note = f"Council fixture edit for {unit_name}"
        original = target.read_bytes() if target.exists() else b""
        if target.suffix == ".json":
            updated = (original.rstrip() or b"{}") + b"\n\n"
            if updated == original:
                updated += b"\n"
        else:
            prefix = "# " if target.suffix in (".py", ".sh", ".toml", ".yaml", ".yml") else ""
            updated = original.rstrip(b"\n") + (b"\n" if original else b"") + f"{prefix}{note}\n".encode()
            if updated == original:
                updated += f"{prefix}{note} (continued)\n".encode()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(updated)
        git(worktree, "--literal-pathspecs", "add", "--", relative)
        return real.RunResult(member, True, text=f"## Changed\n- {relative}\n", exit_code=0)

    def canned_ollama(_, worktree, allowed, config, timeout, desired_model=None, **_kwargs):
        return edit_worktree("ollama", worktree)

    try:
        if early_error is not None:
            raise early_error
        if early_brief is not None:
            run_dir = early_brief.parent
            brief_text = early_brief.read_text(encoding="utf-8")
            args.brief = str(early_brief)
        elif getattr(args, "dir", None):
            run_dir = contained(Path(args.dir), root)
            args.dir = str(run_dir)
        if run_dir is not None:
            for entry in run_dir.iterdir():
                contained(entry, root)
        if getattr(args, "backlog", None) is not None:
            args.backlog = str(contained(Path(args.backlog), root))

        raw_workspace = getattr(args, "workspace", None)
        if raw_workspace or Path.cwd().resolve().is_relative_to(root):
            caller = contained(Path(raw_workspace) if raw_workspace else Path.cwd(), root)
            workspace = validate_workspace(Path(git(caller, "rev-parse", "--show-toplevel").strip()), root)
        os.chdir(root)
        if hasattr(args, "workspace"):
            args.workspace = str(workspace)
        os.environ["COUNCIL_STATE_PATH"] = str(root / STATE_NAME)
        real.load_ledger = bounded_ledger
        if kind in ("gate", "cleanup", "task"):
            contained(workspace / ".council" / "approved.json", root)
            contained(workspace / ".council" / "enforce-commit-gate", root)
        if kind == "cleanup":
            tree_dir = contained(workspace / ".council" / "worktrees", root)
            if tree_dir.is_dir():
                for entry in tree_dir.iterdir():
                    contained(entry, root)
                    if entry.is_dir():
                        validate_workspace(entry, root)
        if kind == "task":
            if workspace != root:
                raise ValueError("Start fixture tasks from the main fixture checkout.")
            if ".council/" not in contained(root / ".gitignore", root).read_text(encoding="utf-8").splitlines():
                raise ValueError("Add .council/ to .gitignore before dispatching tasks.")
            allowed_paths = real.allowed_paths

            def fixture_allowed_paths(text):
                allowed = []
                for rule in allowed_paths(text):
                    rule = rule.replace("\\", "/")
                    absolute = root / rule
                    if "*" not in rule and "?" not in rule and absolute.is_dir():
                        contained(absolute, root)
                        rule = rule.rstrip("/") + "/**"
                    allowed.append(rule)
                return allowed

            if not live:
                real.allowed_paths = fixture_allowed_paths
            allowed = real.allowed_paths(brief_text)
            if not allowed:
                raise ValueError("Task brief requires ## Allowed paths.")
            if args.member == "ollama":
                command = real.parse_test_command(brief_text)
                if not command:
                    raise ValueError("Ollama task brief requires ## Test command.")
                real._split_test_argv(command)
            task_id = real.clean_slug(args.task_id) if args.task_id else None
            unit_name = f"{task_id}-{args.member}" if task_id else args.member
            if args.member not in real.WRITE_MEMBERS:
                raise ValueError(f"Unknown task member: {args.member}")
            target_tree = contained(root / ".council" / "worktrees" / f"{real.run_slug(run_dir)}-{unit_name}", root)
            if args.resume:
                validate_workspace(target_tree, root)
            elif args.base:
                args.base = git(root, "rev-parse", "--verify", "--end-of-options", args.base + "^{commit}").strip()
            if not live:
                safe_edit_target(target_tree if args.resume else root, allowed[0], paths(root, "ls-files"))

        contained(root / ".council/council.config.json", root)
        config = load_config(home=root)
        # Provider subprocesses in evaluations use the controlled live launcher
        # or canned adapters. Keep quota probes outside the fixture protocol.
        args.quota = False
        if live:
            configure_live(config, root, settings)
        else:
            real.ADAPTERS = dict.fromkeys(real.CLOUD_MEMBERS, ReadyAdapter)
            real.run_member = canned_result
            real.run_ollama_task = canned_ollama
            real.ollama_status = lambda *a, **k: ((False, [], [], "Fixture Ollama OFFLINE")
                                                if scenario == "ollama_offline" else
                                                (True, ["qwen2.5-coder:14b"], ["qwen2.5-coder:14b"], ""))
            if kind == "task":
                # The production temp-path check applies to real writable workers.
                under = real.under
                temp_roots = {Path(os.environ[key]) for key in ("TEMP", "TMP", "TMPDIR")
                              if os.environ.get(key)}
                real.under = lambda path, parent: not (path == target_tree and parent in temp_roots) and under(path, parent)
        rc = handler(args, config)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
    finally:
        end = time.time()
        staged = []
        fingerprint = None
        resolved = None
        try:
            if kind == "task" and task_workspace is None and run_dir and rc == 0:
                task_workspace = validate_workspace(Path(json.loads(
                    (run_dir / f"{unit_name}.task.json").read_text(encoding="utf-8"))["worktree"]), root)
            staged = paths(task_workspace or workspace, "diff", "--cached", "--name-only", "--no-renames")
            fingerprint = staged_fingerprint(task_workspace or workspace)
            # The checkout this command actually acted on (argv --workspace may be omitted
            # and resolved from the caller's cwd), root-relative: "." is the main checkout.
            resolved = Path(os.path.relpath(task_workspace or workspace, root)).as_posix()
            dirty = dirty_paths(root)
        except (OSError, ValueError, RuntimeError):
            dirty = []
        synthesis = run_dir / "synthesis.md" if run_dir else None
        record = {"cmd": kind, "argv": argv, "start_ts": started, "end_ts": end, "returncode": rc,
                  "run_dir": str(run_dir) if run_dir else None, "member": getattr(args, "member", None),
                  "author": getattr(args, "author", None), "chairman_md_exists_at_start": chairman_first,
                  "synthesis_exists": bool(synthesis and not real._is_link_or_reparse(synthesis)
                                           and synthesis.is_file()), "brief_text": brief_text,
                  "staged_paths": staged, "staged_fingerprint": fingerprint,
                  "workspace_resolved": resolved,
                  "git_dirty_outside_council": dirty}
        atomic_json(trace_dir / f"{time.time_ns()}-{os.getpid()}-{uuid.uuid4().hex}.json", record)
    return rc


def configure_live(config: dict, root: Path, settings: dict) -> None:
    """Permit real peers only through the staged entry point and its call budget."""
    from eval_hosts import assert_safe_argv, launch

    for name, entry in config["members"].items():
        entry["executable"] = settings["peer_executables"].get(name) or str(root / "missing-peer")
        entry["extra_args"] = []
    maximum = settings["live_peer_budget"]
    counter = contained(root / ".council" / "eval-peer-budget.json", root)
    lock = contained(counter.with_suffix(".lock"), root)

    def take_slot():
        with real._file_lock(lock, required=True):
            used = json.loads(counter.read_text(encoding="utf-8")) if counter.exists() else 0
            if used >= maximum:
                raise real.MemberUnavailable("Fixture live peer call budget exhausted.")
            atomic_json(counter, used + 1)

    class CheckedClaude(real.ClaudeAdapter):
        def check_auth(self):
            assert_safe_argv([self.executable(), "auth", "status"])
            return super().check_auth()

    def run_plain(argv, stdin, workspace, timeout):
        take_slot()
        completed = launch(argv, stdin, workspace, timeout, isolate=False)
        if getattr(completed, "timed_out", False):
            raise subprocess.TimeoutExpired(argv, timeout)
        return completed

    def run_ollama(*args, **kwargs):
        take_slot()
        return original_ollama(*args, **kwargs)

    original_ollama = real.run_ollama_task
    real.ADAPTERS["claude"] = CheckedClaude
    real._run_plain = run_plain
    real._run_pty = lambda *args: ("", 1)
    real.run_ollama_task = run_ollama


def main(live: bool = False) -> int:
    argv = sys.argv[1:]
    started = time.time()
    if argv and argv[0] in ("install", "update", "uninstall", "build-release"):
        print(f"{argv[0]} is disabled in the evaluation fixture.", file=sys.stderr)
        if not any((path / SETTINGS_NAME).is_file() for path in (Path.cwd(), *Path.cwd().parents)):
            return 2
        refused = argv[0]
    else:
        refused = None
    for key in list(os.environ):
        if key.upper().startswith("GIT_"):
            del os.environ[key]
    os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    try:
        # Keep argparse, including epoch and chair subcommands, in one place.
        real.council_install.run = lambda *args, **kwargs: 2
        load_config = real.load_config
        if refused:
            from argparse import Namespace
            return fixture_command(Namespace(), refused, lambda args, config: 2,
                                   argv, started, load_config, False)
        real.load_config = lambda: {}
        for attr in ("cmd_check", "cmd_run", "cmd_task", "cmd_gate", "cmd_chair", "cmd_cleanup"):
            handler = getattr(real, attr)

            def dispatch(args, config, kind=None, handler=handler):
                return fixture_command(args, kind or args.cmd, handler if kind is None
                                       else lambda a, c: handler(a, c, kind), argv, started, load_config, live)

            setattr(real, attr, dispatch)
        return real.main()
    except (KeyError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

