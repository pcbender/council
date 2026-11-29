"""Read-only subscription quota probes: never sends a prompt or starts a model turn."""
from __future__ import annotations

import contextlib
import json
import math
import os
import queue
import re
import signal
import subprocess
import threading
import time
from datetime import datetime

MAX_OUTPUT = 4 * 1024 * 1024
SHAPE_ERROR = ("unrecognized provider response", "unsupported")
CLAUDE_ARGS = ("-p --input-format stream-json --output-format stream-json --verbose --safe-mode"
               " --strict-mcp-config --no-session-persistence --permission-prompts none").split()
# child bucket id -> (group, provider window name, minutes)
AGY_WINDOWS = {f"{group}-{name}": (group, name, minutes) for group in ("gemini", "3p")
               for name, minutes in (("5h", 300), ("weekly", 10080))}
AGY_GROUPS = {"gemini": ("Gemini models", ("gemini-",)),
              "3p": ("Claude and GPT-OSS models", ("claude-", "gpt-oss-"))}
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}")
SAFE_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()/-]{0,79}")


class _ProbeError(Exception):  # fixed, sanitized text only: never provider output
    def __init__(self, reason: str, status: str = "unavailable"):
        super().__init__(reason)
        self.reason, self.status = reason, status


def _kill_tree(proc) -> None:
    with contextlib.suppress(Exception):
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           capture_output=True, check=False, timeout=3)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(Exception):
        proc.kill()
    with contextlib.suppress(Exception):
        proc.wait(timeout=2)


class _Child:
    """One provider process: stdout pumped by a thread, every read bound to the deadline."""

    def __init__(self, argv: list, env: dict, deadline: float):
        self.deadline = deadline
        self.remaining()
        group = ({"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)}
                 if os.name == "nt" else {"start_new_session": True})
        try:
            self.proc = subprocess.Popen(argv, env=dict(env), stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **group)
        except (OSError, ValueError):
            raise _ProbeError("could not start provider CLI") from None
        self.lines: queue.Queue = queue.Queue()
        self.reader = threading.Thread(target=self._pump, daemon=True)

    def __enter__(self):
        self.reader.start()
        return self

    def __exit__(self, exc_type, *_):
        if exc_type is None:
            self.close_input()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(timeout=1)
            self.reader.join(timeout=0.5)
        # A live reader after exit means a descendant still holds the pipe.
        if exc_type is not None or self.proc.poll() is None or self.reader.is_alive():
            _kill_tree(self.proc)
        self.close_input()
        self.reader.join(timeout=1)
        if not self.reader.is_alive():  # closing under a blocked read would hang
            with contextlib.suppress(OSError):
                self.proc.stdout.close()

    def _pump(self) -> None:
        total = 0
        try:
            while total <= MAX_OUTPUT and (line := self.proc.stdout.readline(MAX_OUTPUT + 1)):
                total += len(line)
                self.lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self.lines.put(b"" if total <= MAX_OUTPUT else None)

    def remaining(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise _ProbeError("probe timed out")
        return left

    def line(self) -> bytes:
        try:
            line = self.lines.get(timeout=self.remaining())
        except queue.Empty:
            raise _ProbeError("probe timed out") from None
        if line is None:
            raise _ProbeError("provider output exceeded limit")
        return line

    def message(self) -> dict:
        """Next JSON object from stdout; other noise is skipped."""
        while line := self.line():
            with contextlib.suppress(ValueError, RecursionError):
                if isinstance(value := json.loads(line.decode("utf-8", "replace")), dict):
                    return value
        raise _ProbeError("provider closed before responding")

    def send(self, payload: dict) -> None:
        try:
            self.proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except (OSError, ValueError):
            raise _ProbeError("provider closed its input") from None

    def close_input(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            self.proc.stdin.close()


def _run(argv: list, env: dict, deadline: float) -> str:
    with _Child(argv, env, deadline) as child:
        child.close_input()
        output = b"".join(iter(child.line, b""))
        try:
            code = child.proc.wait(timeout=child.remaining())
        except subprocess.TimeoutExpired:
            raise _ProbeError("probe timed out") from None
    if code != 0:
        raise _ProbeError("provider command failed")
    return output.decode("utf-8", "replace")


def _require_version(exe: str, env: dict, deadline: float, minimum: tuple) -> None:
    found = re.search(r"(?<![\d.])(\d+)\.(\d+)\.(\d+)", _run([exe, "--version"], env, deadline))
    version = tuple(map(int, found.groups())) if found else (0,)
    if version[0] != minimum[0] or version < minimum:
        raise _ProbeError("provider CLI version is not supported", "unsupported")


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _number(value, high: float = 1e300) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if 0 <= value <= high else None  # also rejects NaN, inf, huge ints


def _timestamp(value) -> float | None:
    if isinstance(value, str):
        text = re.sub(r"\.(\d+)", lambda match: "." + match[1][:6].ljust(6, "0"),
                      value.replace("Z", "+00:00"))
        try:
            parsed = datetime.fromisoformat(text)
            value = parsed.timestamp() if parsed.utcoffset() is not None else None
        except (ValueError, OverflowError, OSError):
            return None
    return _number(value, 1e11) or None  # the ceiling rejects millisecond epochs


def _window(minutes: int, used, resets) -> dict:
    window = {"duration_minutes": minutes, "used_percent": _number(used, 100),
              "resets_at": _timestamp(resets)}
    if window["used_percent"] == 100:
        window["exhausted"] = True
    return window


def _bucket(ident: str, scope: str, label: str, models: list, windows: list) -> dict:
    return {"id": ident, "scope": scope, "label": label,
            "models": list(dict.fromkeys(models)), "windows": windows}


def _model_ids(rows, field: str) -> list[str]:
    if not isinstance(rows, list):
        return []
    return sorted({ident for row in rows if isinstance(row, dict)
                   and isinstance(ident := row.get(field), str) and SAFE_ID.fullmatch(ident)})


def _codex(exe: str, env: dict, deadline: float, models: list, metadata: dict) -> list:
    with _Child([exe, "app-server", "--listen", "stdio://"], env, deadline) as child:
        def request(ident: int, method: str, **extra) -> dict:
            child.send({"id": ident, "method": method, **extra})
            while True:
                reply = child.message()
                if type(reply.get("id")) is int and reply["id"] == ident and "method" not in reply:
                    break
            if reply.get("error") is not None:
                if _dict(reply["error"]).get("code") == -32601:
                    raise _ProbeError("provider method is not supported", "unsupported")
                raise _ProbeError("provider returned an error")
            if not isinstance(reply.get("result"), dict):
                raise _ProbeError(*SHAPE_ERROR)
            return reply["result"]

        request(1, "initialize", params={"clientInfo": {"name": "council", "version": "0.1.0"}})
        child.send({"method": "initialized"})
        result = request(2, "account/rateLimits/read")
        if metadata["catalog"]:
            with contextlib.suppress(_ProbeError):
                catalog = request(3, "model/list", params={"includeHidden": False, "limit": 100})
                metadata["available_models"] = _model_ids(catalog.get("data"), "model")

    by_id = _dict(result.get("rateLimitsByLimitId"))
    buckets = {}
    for key, entry in by_id.items() if by_id else [("codex", result.get("rateLimits"))]:
        entry = _dict(entry)
        ident = entry.get("limitId") or key
        if not isinstance(ident, str) or not SAFE_ID.fullmatch(ident):
            continue
        windows = []
        for part in (_dict(entry.get("primary")), _dict(entry.get("secondary"))):
            minutes = _number(part.get("windowDurationMins"))
            if minutes and minutes.is_integer():
                windows.append(_window(int(minutes), part.get("usedPercent"), part.get("resetsAt")))
        slug, name = entry.get("normalModelSlug"), entry.get("limitName")
        scope, slugs = "unmapped", []
        if ident == "codex":
            scope = "account"
        elif isinstance(slug, str) and SAFE_ID.fullmatch(slug):
            scope, slugs = "model", [slug]
        label = name if isinstance(name, str) and SAFE_LABEL.fullmatch(name) else ident
        if windows:
            buckets[ident] = _bucket(ident, scope, label, slugs, windows)
    return list(buckets.values())


def _agy_command(exe: str, command: str, env: dict, deadline: float) -> dict:
    output = _run([exe, "-p", f"/{command}", "--output-format", "json"], env, deadline)
    try:
        payload = _dict(json.loads(output))
    except (ValueError, RecursionError):
        raise _ProbeError(*SHAPE_ERROR) from None
    reply, turns = _dict(payload.get("command")), payload.get("num_turns")
    if reply.get("name") != command or type(turns) is not int or turns != 0:
        raise _ProbeError(*SHAPE_ERROR)
    return _dict(reply.get("data"))


def _gemini(exe: str, env: dict, deadline: float, models: list, metadata: dict) -> list:
    _require_version(exe, env, deadline, (1, 5, 20))
    groups = _agy_command(exe, "usage", env, deadline).get("groups")
    if not isinstance(groups, list):
        raise _ProbeError(*SHAPE_ERROR)
    if metadata["observe_default"]:
        with contextlib.suppress(_ProbeError):
            selected = _agy_command(exe, "model", env, deadline)
            ident, effort = selected.get("id"), selected.get("effort")
            if isinstance(ident, str) and SAFE_ID.fullmatch(ident):
                metadata["observed_model"] = ident
                models.append(ident)
                if isinstance(effort, str) and SAFE_ID.fullmatch(effort):
                    metadata["observed_effort"] = effort
    if metadata["catalog"]:
        with contextlib.suppress(_ProbeError):
            output = _run([exe, "models"], env, deadline)
            available = sorted({ident for line in output.splitlines()
                                if (ident := line.partition("\t")[0]) != line and SAFE_ID.fullmatch(ident)})
            metadata["available_models"] = available
            models.extend(available)
    found: dict = {}
    for group in groups:
        children = _dict(group).get("buckets")
        for item in children if isinstance(children, list) else []:
            ident = _dict(item).get("id")
            known = AGY_WINDOWS.get(ident) if isinstance(ident, str) else None
            if not known or item.get("window") != known[1]:
                continue
            left = _number(item.get("remaining_fraction"), 1)
            used = None if left is None else (1 - left) * 100
            if left:
                used = min(used, math.nextafter(100, 0))
            found.setdefault(known[0], {})[known[2]] = _window(known[2], used, item.get("reset_time"))
    return [_bucket(name, "group", label, [m for m in models if m.startswith(prefixes)],
                    list(found[name].values()))
            for name, (label, prefixes) in AGY_GROUPS.items() if name in found]


def _claude(exe: str, env: dict, deadline: float, models: list, metadata: dict) -> list:
    _require_version(exe, env, deadline, (2, 1, 332))
    with _Child([exe, *CLAUDE_ARGS], env, deadline) as child:
        def control(ident: str, request: dict) -> dict:
            child.send({"type": "control_request", "request_id": ident, "request": request})
            while True:
                message = child.message()
                if message.get("type") in ("assistant", "user"):
                    raise _ProbeError("unexpected conversation message", "unsupported")
                reply = _dict(message.get("response"))
                if message.get("type") == "control_response" and reply.get("request_id") == ident:
                    break
            if reply.get("subtype") != "success":
                raise _ProbeError("provider rejected the control request")
            return _dict(reply.get("response"))

        initialized = control("init", {"subtype": "initialize", "hooks": {}})
        if metadata["catalog"]:
            available = _model_ids(initialized.get("models"), "value")
            metadata["available_models"] = available
            models.extend(available)
        usage = control("usage", {"subtype": "get_usage", "skip_behaviors": True})

    if usage.get("rate_limits_available") is False:
        raise _ProbeError("provider reports rate limits unavailable")
    limits = usage.get("rate_limits")
    if (usage.get("rate_limits_available") is not True or not isinstance(limits, dict)
            or _dict(usage.get("session")).get("model_usage") != {}):
        raise _ProbeError(*SHAPE_ERROR)

    def windows(*specs) -> list:
        return [_window(minutes, limits[key].get("utilization"), limits[key].get("resets_at"))
                for key, minutes in specs if isinstance(limits.get(key), dict)]

    buckets = []
    if account := windows(("five_hour", 300), ("seven_day", 10080)):
        buckets.append(_bucket("account", "account", "Account", [], account))
    for family in ("opus", "sonnet"):
        key = f"seven_day_{family}"
        if scoped := windows((key, 10080)):
            pattern = re.compile(rf"claude-(?:\d+-)*{family}(?:$|[-\[])")
            names = [family] + [m for m in models if pattern.match(m)]
            buckets.append(_bucket(key, "model", f"{family.title()} weekly", names, scoped))
    return buckets


def probe_quota(member: str, executable: str, env: dict, *, timeout: float = 8, models=(),
                catalog: bool = False, observe_default: bool = False) -> dict:
    """Return a quota snapshot for one member. Provider failures are reported, not raised."""
    source, probe = {"codex": ("codex app-server account/rateLimits/read", _codex),
                     "gemini": ("agy /usage", _gemini),
                     "claude": ("claude get_usage", _claude)}.get(member, ("none", None))
    snapshot = {"source": source, "status": "unsupported", "observed_at": None, "buckets": []}
    if not probe:
        return dict(snapshot, reason="no quota probe for this member")
    try:
        deadline = time.monotonic() + timeout
        concrete = [m for m in models if isinstance(m, str) and SAFE_ID.fullmatch(m)]
        metadata = {"catalog": catalog, "observe_default": observe_default}
        buckets = probe(executable, env, deadline, concrete, metadata)
        if not buckets:
            raise _ProbeError("no recognized quota data", "unsupported")
    except _ProbeError as exc:
        return dict(snapshot, status=exc.status, reason=exc.reason)
    except Exception:  # raw exception text may contain provider output or account data
        return dict(snapshot, status="unavailable", reason="probe failed")
    metadata.pop("catalog")
    metadata.pop("observe_default")
    return dict(snapshot, status="live", observed_at=time.time(), buckets=buckets, **metadata)
