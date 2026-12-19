"""Command line for Council sessions; all session rules stay in council_session."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
import unicodedata
import uuid

from council_agents import chair_agents, chair_monitor, load_agents
import council_process
from council_session import FINAL, Session, SessionError, assess
import council_supervisor
from council_work import Work


OWNER_COMMANDS = ("start", "supervise", "pause", "unpause", "cancel", "prefer", "retry", "grant", "revoke",
                  "answer", "release")
STOPPING_MAX_TICKS = 2


def add_command(sub) -> None:
    session = sub.add_parser("session", help="start and operate a Council session")
    actions = session.add_subparsers(dest="action", required=True)

    def command(name, help_text, *, owner=False, chair=False, directory=True):
        parser = actions.add_parser(name, help=help_text, description=help_text)
        if directory:
            parser.add_argument("--dir", required=True, help="session folder: <checkout>/.council/sessions/<id>")
        if owner:
            parser.add_argument("--user-confirmed", action="store_true", help="the user approved this step")
        if chair:
            parser.add_argument("--chairman", required=True, help="acting chair")
            parser.add_argument("--epoch", "--generation", dest="epoch", type=int, required=True,
                                help="expected current epoch (see status)")
        return parser

    parser = command("start", "start a session in the main checkout", owner=True, directory=False)
    parser.add_argument("--objective", required=True)
    parser.add_argument("--chairs", required=True, help="comma-separated mandated chairs")
    parser.add_argument("--constraint", action="append", default=[], help="constraint; repeatable")
    parser.add_argument("--soft-percent", type=float, help="quota threshold for the current chair")

    parser = command("status", "show session state, candidates, tasks and pending approvals", directory=True)
    parser.add_argument("--json", action="store_true")

    parser = command("supervise", "run the session supervisor loop", owner=True)
    parser.add_argument("--agents", help="JSON file defining session agent commands and status files, to use instead "
                                         "of the members' own CLIs")
    parser.add_argument("--tier", choices=("fast", "standard", "deep"),
                        help="model tier of the members' own CLIs as chairs (default: standard); not with --agents")
    parser.add_argument("--detach", action="store_true", help="start the supervisor in the background")

    command("pause", "pause new work", owner=True)
    command("unpause", "resume paused work", owner=True)
    command("cancel", "cancel the session", owner=True)
    parser = command("answer", "answer the question that stopped the session", owner=True)
    parser.add_argument("--text", required=True)
    parser = command("prefer", "prefer a chair for the next selection, or 'none'", owner=True)
    parser.add_argument("name")
    parser = command("retry", "clear a member's failures and cooldown", owner=True)
    parser.add_argument("name")

    parser = command("grant", "grant a delegated action to existing work", owner=True)
    parser.add_argument("--actions", required=True, help="comma-separated merge, push, release, spend")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--tasks", help="comma-separated existing task ids")
    scope.add_argument("--phase", help="cover the tasks in this phase now")
    parser.add_argument("--branch")
    parser.add_argument("--version")
    parser.add_argument("--amount", type=float)
    parser.add_argument("--expires-hours", type=float, help="positive hours until the grant expires")
    parser = command("revoke", "revoke a grant", owner=True)
    parser.add_argument("grant")
    parser = command("release", "release a bound run after the session ended", owner=True)
    parser.add_argument("run", help="run directory name under .council/runs/")

    command("ack", "acknowledge restored context as chair", chair=True)
    command("renew", "renew the chair lease", chair=True)
    parser = command("checkpoint", "save a checkpoint", chair=True)
    parser.add_argument("--notes", help="UTF-8 notes file")
    parser = command("record", "record a decision, question or test", chair=True)
    parser.add_argument("kind")
    parser.add_argument("text")
    parser = command("add-task", "add an open task", chair=True)
    parser.add_argument("id")
    parser.add_argument("title")
    parser.add_argument("--phase", default="")
    parser.add_argument("--needs", help="comma-separated prerequisite task ids")
    parser = command("finish-task", "finish a ready task", chair=True)
    parser.add_argument("id")
    parser.add_argument("result")
    parser = command("reconcile", "close an interrupted or reported assignment", chair=True)
    parser.add_argument("assignment")
    parser.add_argument("note")
    parser = command("request", "request a delegated action", chair=True)
    parser.add_argument("id")
    parser.add_argument("requested_action")
    parser.add_argument("--commit", help="full commit id")
    parser.add_argument("--branch")
    parser.add_argument("--version")
    parser.add_argument("--amount", type=float)
    parser.add_argument("--gate-passed", action="store_true", help="the exact change passed its gate")
    parser = command("use-action", "use an approved action once", chair=True)
    parser.add_argument("requested_action")
    parser.add_argument("--commit", help="full commit id")
    parser = command("withdraw-action", "withdraw a queued action", chair=True)
    parser.add_argument("requested_action")
    command("complete", "mark the session completed when no tasks remain", chair=True)


def _split(value):
    return [part.strip() for part in value.split(",")]


def _positive_number(value, label):
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise SessionError(f"{label} must be a finite positive number.") from exc
    if not math.isfinite(number) or number <= 0:
        raise SessionError(f"{label} must be a finite positive number.")
    return number


def _soft_percent(value):
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise SessionError("Soft percent must be above 0 and at most 100.") from exc
    if not math.isfinite(number) or not 0 < number <= 100:
        raise SessionError("Soft percent must be above 0 and at most 100.")
    return number


def _slug(objective):
    slug = re.sub(r"[^a-z0-9._-]+", "-", objective.lower()).strip("-.")
    return slug[:40].rstrip("-.") or "session"


def _enabled_members(config):
    members = (config or {}).get("members") or {}
    return [name for name, row in members.items() if isinstance(row, dict) and row.get("enabled")]


def _local_time(value):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(value))
    except (OSError, OverflowError, TypeError, ValueError):
        return "unknown"


def _quota(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return f"{value:g}%"
    return "unknown"


def _money(micros):
    if not isinstance(micros, int) or isinstance(micros, bool):
        return "unknown"
    sign = "-" if micros < 0 else ""
    whole, frac = divmod(abs(micros), 1_000_000)
    digits = f"{frac:06d}".rstrip("0").ljust(2, "0")
    return f"{sign}${whole}.{digits}"


def _grant_command(folder, row):
    script = Path(__file__).resolve().with_name("council.py")
    parts = ["python", shlex.quote(str(script)), "session", "grant", "--dir",
             shlex.quote(str(Path(folder).resolve())), "--actions", shlex.quote(str(row["action"])),
             "--tasks", shlex.quote(str(row["task"]))]
    details = row.get("details") or {}
    for key, flag in (("branch", "--branch"), ("version", "--version"), ("amount", "--amount")):
        if key in details:
            parts.extend((flag, shlex.quote(str(details[key]))))
    parts.append("--user-confirmed")
    return " ".join(parts)


def _session_command(action, folder):
    script = Path(__file__).resolve().with_name("council.py")
    return " ".join([
        "python",
        shlex.quote(str(script)),
        "session",
        action,
        "--dir",
        shlex.quote(str(Path(folder).resolve())),
    ])


def _status_command(folder):
    return _session_command("status", folder)


def _supervisor_line(session) -> str:
    locked = council_supervisor.lock_held(session.core, session.folder)
    status_file = council_supervisor.status_path(session.folder)
    if not status_file.is_file():
        return "starting | last tick: none | errors in a row: 0" if locked else "not started"
    status = council_supervisor.read_status(session.folder)
    if status is None:
        return "running (unreadable status)" if locked else "not running (unreadable status)"
    sup_state = status.get("state") or "starting"
    last_tick = status.get("last_tick_at")
    tick_text = _local_time(last_tick) if last_tick is not None else "none"
    errors = status.get("errors_in_a_row")
    error_text = str(errors) if isinstance(errors, int) and not isinstance(errors, bool) else "unknown"
    detail = f"last tick: {tick_text} | errors in a row: {error_text}"
    if not locked:
        return f"not running (state: {sup_state} | {detail})"
    return f"{sup_state} | {detail}"


def _shown(text, indent: str = "") -> str:
    """Text a model may have written, made safe for a terminal: every control, format or line separator character is
    shown as an escape. With `indent`, line breaks are kept instead, and the further lines are indented so that they
    cannot pass for lines of the status itself."""
    def plain(char):
        category = unicodedata.category(char)
        return not category.startswith("C") and category not in ("Zl", "Zp")

    lines = str(text).split("\n") if indent else [str(text)]
    return f"\n{indent}".join("".join(c if plain(c) else repr(c)[1:-1] for c in line) for line in lines)


def _line(text) -> None:
    """Print exactly one line of the status, whatever the stored values in it hold."""
    print(_shown(text))


def _preference(session, state) -> str:
    """Where the owner's choice of chair stands, or "" when none is open: what is known, not what comes next."""
    name, now = state.get("override"), session.clock()
    if not name:
        return ""
    if state["state"] in FINAL:
        return f"preferred chair: {name}, when the session ended"
    lease = state.get("lease") or {}
    if (state["state"] == "RUNNING" and name == lease.get("chair") and lease.get("started")
            and now - lease["renewed_at"] < state["mandate"]["lease_seconds"]):
        return f"preferred chair: {name} is the chair"
    readings = state.get("readings") or {}
    row = assess(state, readings, now).get(name) if name in readings else None  # the stored rows may be outdated
    if not row:
        known = "not checked yet"
    elif row["eligible"]:
        known = "eligible at the last check"
    else:
        recovery = row["recovers_at"]
        known = f"not eligible: {row['reason']}" + (
            f", expected recovery {_local_time(recovery)}" if recovery is not None else "")
    holds = [text for held, text in (
        (state["state"] in ("SUCCESSION", "REACTIVATING"), "a change of chair is under way"),
        (state["state"] in ("HIBERNATING", "BLOCKED"), f"the session is {state['state'].lower()}"),
        (state.get("paused"), "the session is paused"),
        (not council_supervisor.lock_held(session.core, session.folder), "no supervisor is running")) if held]
    held = f", but {' and '.join(holds)}" if holds else ""
    return f"preferred chair: {name}, {known}. The request stays open{held}. `session prefer none` withdraws it"


def _display(session, state):
    """Print the status. Every line goes through `_line`, so that no stored value can start a line of its own; only
    the blocked reason may span lines, which `_shown` indents."""
    lease = state.get("lease") or {}
    _line(f"state: {state['state']}")
    _line(f"objective: {state['objective']}")
    _line(f"chair: {lease.get('chair') or 'none'} | epoch: {state.get('epoch', 0)}")
    if preference := _preference(session, state):
        _line(preference)
    _line(f"supervisor: {_supervisor_line(session)}")
    blocked = state.get("blocked")
    if blocked:
        print(f"blocked: {_shown(blocked.get('kind', 'blocked'))}: {_shown(blocked.get('reason', ''), '  | ')}")
    else:
        _line("blocked: none")
    if blocked and blocked.get("kind") == "question":
        _line(f"to answer: {_session_command('answer', session.folder)} --text '<your answer>' --user-confirmed")
    recovery = state.get("recovers_at")
    _line(f"expected recovery: {_local_time(recovery) if recovery is not None else 'none'}")

    resources = state.get("resources") or {}
    _line("chair candidates:")
    for name in state["mandate"]["chairs"]:
        row = resources.get(name) or {"used": None, "confidence": "unknown", "reason": "not observed",
                                      "eligible": False}
        reason = row.get("reason") or ("eligible" if row.get("eligible") else "unknown")
        _line(f"  {name}: quota {_quota(row.get('used'))}, confidence {row.get('confidence') or 'unknown'}, "
              f"reason {reason}")

    tasks = state.get("tasks") or {}
    _line("tasks:")
    by_status = {}
    for ident, item in tasks.items():
        by_status.setdefault(item.get("status", "unknown"), []).append((ident, item))
    for status in sorted(by_status):
        labels = []
        for ident, item in by_status[status]:
            labels.append(f"{ident}: {item.get('title', '')}")
        _line(f"  {status}: {'; '.join(labels)}")
    if not tasks:
        _line("  none")

    work = [(ident, row) for ident, row in (state.get("assignments") or {}).items() if row.get("status") != "closed"]
    _line("work:")
    for ident, row in work:
        result = row.get("result") or {}
        outcome = result.get("error") or result.get("state") or ""
        _line(f"  {ident} {row.get('kind', 'work')} {row['task']}: {row['status']}{', ' + outcome if outcome else ''}")
    if not work:
        _line("  none")

    queued = [row for row in state.get("actions", []) if row.get("status") == "queued"]
    _line("queued actions:")
    for row in queued:
        command = _grant_command(session.folder, row)
        _line(f"  {row.get('id')} {row.get('action')} {row.get('task')}: {command}")
    if not queued:
        _line("  none")

    grants = state.get("grants") or {}
    _line("grants:")
    now = session.clock()
    for ident, grant in grants.items():
        expires = grant.get("expires")
        status = ("revoked" if grant.get("revoked") else
                  "expired" if expires is not None and expires <= now else "active")
        limits = grant.get("limits") or {}
        limit_text = ", ".join(f"{key}={'$' if key == 'amount' else ''}{limits[key]}"
                               for key in ("branch", "version", "amount") if key in limits) or "none"
        _line(f"  {ident}: {status}; actions {', '.join(grant.get('actions') or ()) or 'none'}; "
              f"tasks {', '.join(grant.get('tasks') or ()) or 'none'}; limits {limit_text}; "
              f"spent {_money(grant.get('spent'))}; "
              f"expires {_local_time(expires) if expires is not None else 'none'}")
    if not grants:
        _line("  none")

    recent = [row for row in state.get("journal", []) if isinstance(row, dict) and row.get("reason")][-5:]
    _line("last five succession events:")
    for row in recent:
        reason = row.get("reason", "")
        if row.get("event") == "chair":
            reason = f"{row.get('previous')} -> {row.get('chair')}: {reason}"
        _line(f"  {_local_time(row.get('at'))} {row.get('event', 'event')} "
              f"epoch {row.get('epoch', '?')}: {reason}")
    if not recent:
        _line("  none")


def _start(args, config, core, clock):
    workspace = Path.cwd()
    ok, top = core.git_ok(workspace, "rev-parse", "--show-toplevel")
    if not ok or not top.strip():
        raise SessionError("`session start` must run inside a Git checkout.")
    if main := core.main_checkout(workspace):
        raise SessionError(f"`session start` must run in the main checkout {main}, not a linked worktree.")
    checkout = Path(top.strip()).resolve()
    chairs = _split(args.chairs)
    enabled = _enabled_members(config)
    unavailable = list(dict.fromkeys(name for name in chairs if name and name not in enabled))
    if unavailable:
        raise SessionError(f"Unknown or disabled session chairs: {', '.join(unavailable)}. "
                           f"Enabled members: {', '.join(enabled) or 'none'}.")
    limits = {}
    if args.soft_percent is not None:
        limits["soft_percent"] = _soft_percent(args.soft_percent)
    now = clock()
    folder = checkout / ".council" / "sessions" / (
        f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}-{_slug(args.objective)}")
    Session.create(core, folder, checkout, args.objective, chairs, constraints=args.constraint,
                   clock=clock, **limits)
    print(folder)


def _retiring_processes(state: dict) -> list[dict]:
    return [
        p for p in (state.get("processes") or ())
        if isinstance(p, dict) and p.get("status") == "retiring"
    ]


def _finish_ended(session, make_agents, clock) -> int:
    code = council_supervisor.run(session, make_agents, clock=clock, max_ticks=STOPPING_MAX_TICKS)
    if code == 3:
        print(f"Another supervisor is already running for session {session.folder}.", file=sys.stderr)
        return 3
    if code == 0:
        return 0
    remaining = _retiring_processes(session.read())
    if not remaining:
        return 0
    details = ", ".join(f"{p.get('agent', '?')} ({p.get('key', '?')})" for p in remaining)
    print(
        _shown(f"Could not confirm stopped process(es) for ended session {session.folder}: {details}."),
        file=sys.stderr,
    )
    return 1


def _supervise_detach(session, state, chair_options: list[str]) -> int:
    """Launch the foreground command outside the caller's process tree and report only that.

    Whether a supervisor is running is answered by `session status`, from the lock it holds. A launch that loses
    the lock to another supervisor exits by itself and says so in its log.
    """
    session_dir = session.folder.resolve()
    script = Path(__file__).resolve().with_name("council.py")
    argv = [str(Path(sys.executable).absolute()), str(script), "session", "supervise", "--dir", str(session_dir),
            *chair_options, "--user-confirmed"]
    key = f"supervisor:{state['id']}:{uuid.uuid4().hex}"
    processes = session_dir / "processes"
    log_path = session_dir / "logs" / f"supervisor-{council_process.token(key)[:12]}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        council_process.start(processes, key, argv, Path(state["checkout"]).resolve(), dict(os.environ), log=log_path)
    except (OSError, subprocess.SubprocessError) as exc:
        # A start that failed late may still have launched. Stopping the key also prevents a later launch.
        if council_process.stop(processes, key):
            print(f"Could not launch the supervisor: {exc}. If it ran briefly, a chair or work step that it "
                  f"already started may still be running. Check it with: {_status_command(session_dir)}\nSee log: {log_path}",
                  file=sys.stderr)
        else:
            print(f"The supervisor launch failed ({exc}), but it may still be running. Check it with: "
                  f"{_status_command(session_dir)}\nSee log: {log_path}", file=sys.stderr)
        return 1
    print("Supervisor launched. This does not confirm that it is running; check the status.")
    print(f"log: {log_path}")
    print(f"status: {_status_command(session_dir)}")
    return 0


def _supervise(args, core, session, clock) -> int:
    if args.agents is not None and args.tier is not None:
        raise SessionError("--tier sets the model of the members' own CLIs, so it cannot be used with --agents.")
    state = session.read()
    if state["state"] in FINAL and not _retiring_processes(state):
        print(f"Session already ended ({state['state']}); supervisor not started.")
        return 0
    if args.agents is not None:
        agents_path = Path(args.agents).resolve()
        return _supervise_with(lambda: load_agents(agents_path, session), ["--agents", str(agents_path)],
                               args.detach, core, session, state, clock)
    tier = args.tier or "standard"
    monitor = chair_monitor(session, tier)  # one for the whole run, so that new agents keep its readings
    try:
        return _supervise_with(lambda: chair_agents(session, tier, monitor), ["--tier", tier],
                               args.detach, core, session, state, clock)
    finally:
        monitor.close()


def _supervise_with(make_agents, chair_options, detach, core, session, state, clock) -> int:
    make_agents()  # refuse bad chairs now, not in the loop or in the background
    session.work = Work(session)
    if detach and state["state"] not in FINAL:
        return _supervise_detach(session, state, chair_options)
    try:
        with council_supervisor.acquire_lock(core, session.folder):
            current = session.read()
            if current["state"] in FINAL:
                if _retiring_processes(current):
                    return _finish_ended(session, make_agents, clock)
                print(f"Session already ended ({current['state']}); supervisor not started.")
                return 0
            code = council_supervisor.run(session, make_agents, clock=clock)
            if code == 3:
                print(f"Another supervisor is already running for session {session.folder}.", file=sys.stderr)
            return code
    except TimeoutError:
        print(f"Another supervisor is already running for session {session.folder}.", file=sys.stderr)
        return 3
    except OSError as exc:
        raise SessionError(f"Cannot acquire supervisor lock for {session.folder}: {exc}") from exc


def _run(args, config, core, clock):
    action = args.action
    if action in OWNER_COMMANDS and not getattr(args, "user_confirmed", False):
        raise SessionError(f"`session {action}` needs the user's confirmation: ask them, then pass "
                           "--user-confirmed.")
    if action == "start":
        return _start(args, config, core, clock)

    session = Session(core, Path(args.dir), clock)
    if action == "status":
        state = session.read()
        if args.json:
            print(json.dumps(state, indent=2, allow_nan=False))
        else:
            _display(session, state)
        return 0
    if action == "supervise":
        return _supervise(args, core, session, clock)

    if action == "pause":
        session.pause(True)
    elif action == "unpause":
        session.pause(False)
    elif action == "cancel":
        session.cancel()
    elif action == "prefer":
        session.prefer(None if args.name == "none" else args.name)
        _line(_preference(session, session.read()) or "preferred chair: none")
    elif action == "retry":
        session.retry(args.name)
    elif action == "answer":
        session.answer(args.text)
    elif action == "grant":
        limits = {key: getattr(args, key) for key in ("branch", "version", "amount")
                  if getattr(args, key) is not None}
        expires = None
        if args.expires_hours is not None:
            hours = _positive_number(args.expires_hours, "Expiry duration in hours")
            expires = clock() + hours * 3600
            if not math.isfinite(expires):
                raise SessionError("Expiry duration in hours must be a finite positive number.")
        tasks = _split(args.tasks) if args.tasks is not None else ()
        print(session.grant(_split(args.actions), tasks=tasks, phase=args.phase, limits=limits,
                            expires=expires))
    elif action == "revoke":
        session.revoke(args.grant)
    elif action == "release":
        session.release(args.run)
    elif action == "ack":
        session.acknowledge(args.chairman, args.epoch)
    elif action == "renew":
        session.renew(args.chairman, args.epoch)
    elif action == "checkpoint":
        notes = ""
        if args.notes is not None:
            try:
                notes = Path(args.notes).read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                raise SessionError(f"Cannot read notes file {args.notes}: {exc}") from exc
        session.checkpoint(args.chairman, args.epoch, notes)
    elif action == "record":
        session.record(args.chairman, args.epoch, args.kind, args.text)
    elif action == "add-task":
        needs = _split(args.needs) if args.needs is not None else ()
        session.add_task(args.chairman, args.epoch, args.id, args.title, phase=args.phase, needs=needs)
    elif action == "finish-task":
        session.finish_task(args.chairman, args.epoch, args.id, args.result)
    elif action == "reconcile":
        session.reconcile(args.chairman, args.epoch, args.assignment, args.note)
    elif action == "request":
        details = {key: getattr(args, key) for key in ("branch", "version", "amount")
                   if getattr(args, key) is not None}
        row = session.request_action(args.chairman, args.epoch, args.id, args.requested_action,
                                     gate_passed=args.gate_passed, commit=args.commit or "", **details)
        print(f"{row['id']} {row['status']}")
    elif action == "use-action":
        session.use_action(args.chairman, args.epoch, args.requested_action, args.commit or "")
    elif action == "withdraw-action":
        session.withdraw_action(args.chairman, args.epoch, args.requested_action)
    elif action == "complete":
        session.complete(args.chairman, args.epoch)
    else:
        raise SessionError(f"Unknown session command: {action}")


def run(args, config, core, clock=time.time) -> int:
    try:
        code = _run(args, config, core, clock)
    except SessionError as exc:
        print(_shown(exc, "  | "), file=sys.stderr)  # it can name stored tasks, runs and chairs
        return 2
    return 0 if code is None else int(code)
