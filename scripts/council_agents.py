"""Process-backed chair adapter for Council sessions (built on council_process)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import council_process
from council_session import SessionError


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
