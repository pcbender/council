"""Process-backed chair adapters for Council sessions (built on council_process).

`load_agents` reads stand-in or custom chairs from a file; `chair_agents` runs the members' own CLIs.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

import council_process
from council_quota_monitor import HISTORY_NAME, QuotaMonitor
from council_session import SessionError

CHAIR_MEMBERS = ("codex", "claude", "gemini")
FRESH_QUOTA_SECONDS = 20  # the longest a start waits for a new quota reading
UNPINNED_MODEL = "(cli default)"  # matches no model's pools, so only account-wide limits are read


def _reject_constant(token: str):
    raise ValueError(f"Non-standard JSON constant {token!r} is not allowed.")


class ProcessAgent:
    """Session agent adapter backed by detached, contained OS processes."""

    def __init__(
        self,
        name: str,
        argv: list[str],
        status_file: Path,
        session_dir: Path,
        checkout: Path,
        env=lambda: os.environ,
    ) -> None:
        self.name = name
        self.env = env  # called at each start: what the chair inherits
        self.argv = list(argv)
        self.status_file = Path(status_file).resolve()
        self.session_dir = Path(session_dir).resolve()
        self.checkout = Path(checkout).resolve()
        self.processes_dir = self.session_dir / "processes"
        self.logs_dir = self.session_dir / "logs"
        self.checkpoints_dir = self.session_dir / "checkpoints"

    def log_path(self, key: str) -> Path:
        return self.logs_dir / f"{council_process.token(key)}.log"

    def checkpoint_path(self, key: str) -> Path:
        return self.checkpoints_dir / council_process.token(key)

    def status(self) -> dict:
        data = json.loads(self.status_file.read_text(encoding="utf-8-sig"), parse_constant=_reject_constant)
        if not isinstance(data, dict):
            raise ValueError(f"Agent status file {self.status_file} must contain a JSON object.")
        return data

    def start(self, brief: str, key: str) -> str:
        log = self.log_path(key)
        log.parent.mkdir(parents=True, exist_ok=True)
        env = dict(self.env())
        env["COUNCIL_SESSION_DIR"] = str(self.session_dir)
        env["COUNCIL_SESSION_KEY"] = key
        env["COUNCIL_CHECKPOINT_FILE"] = str(self.checkpoint_path(key))
        return council_process.start(
            self.processes_dir,
            key,
            self.argv,
            self.checkout,
            env,
            stdin_text=brief,
            log=log,
        )

    def alive(self, key: str) -> bool:
        return bool(council_process.running(self.processes_dir, council_process.token(key)))

    def request_checkpoint(self, key: str) -> None:
        marker = self.checkpoint_path(key)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch(exist_ok=True)

    def stop(self, key: str) -> bool:
        return council_process.stop(self.processes_dir, council_process.token(key)) is True


class ChairAgent(ProcessAgent):
    """A member's own CLI as chair, run by the chair host (council_chair.py), with live quota readings."""

    def __init__(self, name: str, tier: str, monitor, core, session_dir: Path, checkout: Path) -> None:
        host = Path(__file__).resolve().with_name("council_chair.py")
        # The status comes from the monitor; its history is the only status kept in a file.
        super().__init__(name, [sys.executable, str(host), "--tier", tier], Path(session_dir) / HISTORY_NAME,
                         session_dir, checkout, core.successor_env)  # no API key that would bill a member's CLI
        self.monitor, self.core = monitor, core

    def status(self) -> dict:
        """Never waits for a probe."""
        reading = self.monitor.reading(self.name)
        return dict(reading, auth="expired") if self.core.auth_block(self.name) else reading

    def start(self, brief: str, key: str) -> str:
        # A failed or slow probe leaves the quota unknown, which is no reason to refuse the start.
        self.monitor.refresh(self.name, FRESH_QUOTA_SECONDS)
        return super().start(brief, key)


def _chair_configs(session) -> dict[str, dict]:
    """The configuration of each mandated chair, all of which must be enabled members that can chair."""
    try:
        members = session.core.load_config()["members"]
    except (OSError, ValueError) as exc:
        raise SessionError(f"Cannot read the Council configuration: {exc}") from exc
    chairs = session.read()["mandate"]["chairs"]
    refused = [name for name in chairs if name not in CHAIR_MEMBERS or not (members.get(name) or {}).get("enabled")]
    if refused:
        raise SessionError(f"Not an enabled member that can chair: {', '.join(refused)}. "
                           f"Chairs must be among {', '.join(CHAIR_MEMBERS)}; use --agents for any other chair.")
    return {name: members[name] for name in chairs}


def chair_monitor(session, tier: str) -> QuotaMonitor:
    """Quota readings for the mandated chairs at ``tier``. The caller closes it."""
    core, configs, models = session.core, _chair_configs(session), {}
    for name, cfg in configs.items():
        models[name] = core._quota_pinned_model(cfg, core.resolve_tier(cfg, tier)[0])
    try:
        return QuotaMonitor(
            session.folder,
            {name: {"account": name, "model": model or UNPINNED_MODEL} for name, model in models.items()},
            lambda name: core._quota_snapshot(name, configs[name], models[name]),
            soft_percent=session.read()["mandate"]["soft_percent"],
        )
    except ValueError as exc:  # a configured model that is not a name
        raise SessionError(f"Cannot read quota for the chairs at tier {tier}: {exc}") from exc


def chair_agents(session, tier: str, monitor) -> dict[str, ChairAgent]:
    """Return ``{name: ChairAgent}`` for every mandated chair of ``session``, sharing ``monitor``."""
    names, checkout = _chair_configs(session), Path(session.read()["checkout"])
    return {name: ChairAgent(name, tier, monitor, session.core, Path(session.folder), checkout) for name in names}


def load_agents(path: Path | str, session) -> dict[str, ProcessAgent]:
    """Read an agents JSON file and return ``{name: ProcessAgent}`` for ``session``."""
    agents_path = Path(path).resolve()
    try:
        raw = json.loads(agents_path.read_text(encoding="utf-8-sig"), parse_constant=_reject_constant)
    except (OSError, UnicodeError, ValueError) as exc:
        raise SessionError(f"Cannot read agents file {agents_path}: {exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("agents"), dict):
        raise SessionError(f"Agents file {agents_path} must be a JSON object with an 'agents' mapping.")

    state = session.read()
    checkout = Path(state["checkout"]).resolve()
    session_dir = Path(session.folder).resolve()
    base_dir = agents_path.parent

    agents: dict[str, ProcessAgent] = {}
    for name, entry in raw["agents"].items():
        if not isinstance(name, str) or not name.strip():
            raise SessionError(f"Agent names in {agents_path} must be non-empty strings.")
        if not isinstance(entry, dict):
            raise SessionError(f"Agent {name!r} in {agents_path} must be a JSON object.")

        argv = entry.get("argv")
        if (not isinstance(argv, list) or not argv
                or not all(isinstance(arg, str) for arg in argv) or not argv[0].strip()):
            raise SessionError(f"Agent {name!r} in {agents_path} must set a non-empty list of string argv.")

        status_setting = entry.get("status_file")
        if not isinstance(status_setting, str) or not status_setting.strip():
            raise SessionError(f"Agent {name!r} in {agents_path} must set a non-empty 'status_file' path.")
        status_path = Path(status_setting)
        if not status_path.is_absolute():
            status_path = base_dir / status_path
        agents[name] = ProcessAgent(name, argv, status_path.resolve(), session_dir, checkout,
                                    session.core.successor_env)  # no API key that would bill a member's CLI

    missing = [chair for chair in state["mandate"]["chairs"] if chair not in agents]
    if missing:
        raise SessionError(
            f"Agents file {agents_path} is missing mandated chair(s): {', '.join(missing)}."
        )
    return agents
