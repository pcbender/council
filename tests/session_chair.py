#!/usr/bin/env python3
"""Stand-in session chair that runs as a real process through ProcessAgent.

Usage: session_chair.py <control-file> <evidence-dir>

The brief arrives on stdin. The chair acknowledges, renews and checkpoints with
the real ``council.py session`` commands, follows the JSON control file, and
writes start, heartbeat and end records (with its pid and OS process creation
identity) to the evidence directory. It also records every other chair that is
alive when it starts. A replaced chair keeps running until something stops it, so
that a missing stop is visible. It always exits after a maximum lifetime.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
COUNCIL_PY = ROOT / "scripts" / "council.py"

DEFAULTS = {
    "ack": True,
    "exit_before_ack": False,
    "checkpoint": True,
    "renew": True,
    "ack_delay": 0.0,
    "exit_after": None,
    "poll_seconds": 0.03,
    "heartbeat_seconds": 0.1,
    "renew_seconds": 1.0,
    "max_lifetime": 120.0,
}

STOPPED = False


def _on_stop(signum, frame):
    global STOPPED
    STOPPED = True


for _name in ("SIGTERM", "SIGINT", "SIGBREAK"):
    _signal = getattr(signal, _name, None)
    if _signal is not None:
        with contextlib.suppress(OSError, ValueError):
            signal.signal(_signal, _on_stop)


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        deadline = time.monotonic() + 5.0
        while True:
            try:
                os.replace(tmp, path)
                break
            except PermissionError:  # Windows, while a test reads the file
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def read_control(path: Path) -> dict:
    control = dict(DEFAULTS)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return control
    if isinstance(raw, dict):
        control.update(raw)
    return control


def run_cli(*args: str, timeout: float = 15.0) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            [sys.executable, "-B", str(COUNCIL_PY), "session", *args],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(args, 124, "", f"timeout: {exc}")
    except OSError as exc:
        return subprocess.CompletedProcess(args, 127, "", f"{type(exc).__name__}: {exc}")


def main() -> int:
    if len(sys.argv) < 3:
        print("usage: session_chair.py <control-file> <evidence-dir>", file=sys.stderr)
        return 2
    control_path = Path(sys.argv[1])
    evidence_dir = Path(sys.argv[2])
    evidence_dir.mkdir(parents=True, exist_ok=True)

    raw_brief = sys.stdin.read()
    try:
        brief = json.loads(raw_brief)
        chair = str(brief["chair"])
        epoch = int(brief["epoch"])
    except (ValueError, KeyError, TypeError) as exc:
        print(f"unreadable brief: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    session_dir = os.environ["COUNCIL_SESSION_DIR"]
    key = os.environ["COUNCIL_SESSION_KEY"]
    checkpoint_file = Path(os.environ["COUNCIL_CHECKPOINT_FILE"])
    token = hashlib.sha256(key.encode("utf-8")).hexdigest()
    instance = uuid.uuid4().hex
    base = f"{token[:17]}-{os.getpid()}-{instance}"
    start_path = evidence_dir / f"{base}.start.json"
    alive_path = evidence_dir / f"{base}.alive.json"
    started_ns = time.monotonic_ns()  # one clock for every process of this boot
    started_monotonic = time.monotonic()

    sys.path.insert(0, str(ROOT / "scripts"))
    import council_process  # noqa: PLC0415
    created = council_process._created(os.getpid())

    _atomic_write(start_path, json.dumps({
        "instance": instance,
        "pid": os.getpid(),
        "created": created,
        "chair": chair,
        "epoch": epoch,
        "key": key,
        "token": token,
        "started_ns": started_ns,
        "cwd": str(Path.cwd()),
        "session_dir": session_dir,
        "brief": brief,
    }, indent=1))

    # Of two overlapping chairs, the one that writes its start record last sees the other.
    peers = []
    for other in evidence_dir.glob("*.start.json"):
        if other != start_path:
            record = json.loads(other.read_text(encoding="utf-8"))
            if record["created"] is not None and council_process._created(record["pid"]) == record["created"]:
                peers.append(f"{record['chair']} epoch {record['epoch']} pid {record['pid']}")

    def write_alive(ended=False, reason=None) -> None:
        now = time.monotonic_ns()
        _atomic_write(alive_path, json.dumps({
            "instance": instance,
            "pid": os.getpid(),
            "created": created,
            "chair": chair,
            "epoch": epoch,
            "key": key,
            "started_ns": started_ns,
            "heartbeat_ns": now,
            "ended_ns": now if ended else None,
            "reason": reason,
            "peers": peers,
        }, indent=1))

    def finish(reason: str) -> int:
        write_alive(ended=True, reason=reason)
        return 0

    write_alive()

    control = read_control(control_path)
    if control.get("exit_before_ack"):
        return finish("exit_before_ack")

    def wait_until(seconds: float) -> bool:
        """Sleep in small steps while heartbeating. False when stop or lifetime ends."""
        deadline = time.monotonic() + max(0.0, seconds)
        while time.monotonic() < deadline and not STOPPED:
            lifetime = float(read_control(control_path).get("max_lifetime", 120.0))
            if time.monotonic() - started_monotonic >= lifetime:
                return False
            write_alive()
            time.sleep(min(0.03, max(0.0, deadline - time.monotonic())))
        return not STOPPED

    if control.get("ack", True):
        delay = float(control.get("ack_delay") or 0.0)
        if delay > 0 and not wait_until(delay):
            return finish("stopped" if STOPPED else "max_lifetime")
        if STOPPED:
            return finish("stopped")
        if read_control(control_path).get("ack", True):
            res = run_cli("ack", "--dir", session_dir, "--chairman", chair, "--epoch", str(epoch))
            if STOPPED:
                return finish("stopped")
            if res.returncode != 0:
                print(f"ack failed: {(res.stderr or '').strip()}", file=sys.stderr, flush=True)
                finish("ack_failed")
                return 2
            write_alive()

    end_reason = "stopped"
    next_heartbeat = time.monotonic()
    last_renew = 0.0
    checkpoint_sent = False

    while not STOPPED:
        control = read_control(control_path)
        now_mono = time.monotonic()
        if now_mono - started_monotonic >= float(control.get("max_lifetime", 120.0)):
            end_reason = "max_lifetime"
            break
        exit_after = control.get("exit_after")
        if exit_after is not None and now_mono - started_monotonic >= float(exit_after):
            end_reason = "exit_after"
            break

        if now_mono >= next_heartbeat:
            write_alive()
            next_heartbeat = now_mono + float(control.get("heartbeat_seconds", 0.1))

        if not STOPPED and control.get("checkpoint", True) and not checkpoint_sent and checkpoint_file.exists():
            notes = evidence_dir / f"{base}.notes.txt"
            notes.write_text(
                f"handoff notes from {chair} at epoch {epoch}; objective {brief.get('objective', '')}",
                encoding="utf-8",
            )
            res = run_cli("checkpoint", "--dir", session_dir, "--chairman", chair, "--epoch", str(epoch),
                          "--notes", str(notes))
            write_alive()
            next_heartbeat = time.monotonic() + float(control.get("heartbeat_seconds", 0.1))
            if STOPPED:
                end_reason = "stopped"
                break
            checkpoint_sent = res.returncode == 0

        if not STOPPED and control.get("renew", True) and now_mono - last_renew >= float(control.get("renew_seconds", 1.0)):
            res = run_cli("renew", "--dir", session_dir, "--chairman", chair, "--epoch", str(epoch))
            last_renew = time.monotonic()
            write_alive()
            next_heartbeat = last_renew + float(control.get("heartbeat_seconds", 0.1))
            if STOPPED:
                end_reason = "stopped"
                break

        if not STOPPED:
            time.sleep(max(0.005, float(control.get("poll_seconds", 0.03))))

    if STOPPED:
        end_reason = "stopped"
    return finish(end_reason)


if __name__ == "__main__":
    sys.exit(main())
