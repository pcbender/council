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
from pathlib import Path
from typing import Literal, TypedDict

MAX_OUTPUT = 4 * 1024 * 1024


def _council_version() -> str:
    """The release in VERSION, reported as client info to provider app-servers."""
    try:
        return (Path(__file__).resolve().parents[1] / "VERSION").read_text(encoding="utf-8").strip() or "dev"
    except OSError:
        return "dev"


PROBE_TIMEOUT = 8
LOCAL_STATUS_TIMEOUT = 2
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


AuthReason = Literal["not_checked", "inconclusive", "signed_out", "credential_rejected",
                     "non_subscription", "local_expiry_unconfirmed", "account_verified", "user_reported",
                     "user_vouched"]
AuthState = Literal["ok", "expired", "unknown"]


class AuthEvidence(TypedDict):
    """Sanitized observation. Timestamps are Unix seconds at observation time."""

    member: str
    state: AuthState
    source: str
    observed_at: float
    reason_code: AuthReason


_AUTH_STATES: dict[AuthReason, AuthState] = {
    "signed_out": "expired", "credential_rejected": "expired", "user_reported": "expired",
    "account_verified": "ok", "user_vouched": "ok",
}


def auth_evidence(member: str, source: str, reason: AuthReason = "inconclusive") -> AuthEvidence:
    return AuthEvidence(member=member, state=_AUTH_STATES.get(reason, "unknown"), source=source,
                        observed_at=time.time(), reason_code=reason)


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

    def __init__(self, argv: list, env: dict, deadline: float, *, merge_stderr: bool = False):
        self.deadline = deadline
        self.remaining()
        group = ({"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)}
                 if os.name == "nt" else {"start_new_session": True})
        try:
            self.proc = subprocess.Popen(
                argv, env=dict(env), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT if merge_stderr else subprocess.DEVNULL, **group)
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
                self.proc.wait(timeout=max(0, min(1, self.deadline - time.monotonic())))
            self.reader.join(timeout=max(0, min(0.5, self.deadline - time.monotonic())))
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
                if total <= MAX_OUTPUT:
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


def _run_status(argv: list, env: dict, deadline: float, *, merge_stderr: bool = False) -> tuple[int, str]:
    with _Child(argv, env, deadline, merge_stderr=merge_stderr) as child:
        child.close_input()
        output = b"".join(iter(child.line, b""))
        try:
            code = child.proc.wait(timeout=child.remaining())
        except subprocess.TimeoutExpired:
            raise _ProbeError("probe timed out") from None
    return code, output.decode("utf-8", "replace")


def _run(argv: list, env: dict, deadline: float) -> str:
    code, output = _run_status(argv, env, deadline)
    if code:
        raise _ProbeError("provider command failed")
    return output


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


def _catalog_efforts(rows, field: str) -> dict:
    """Extract native options only when the CLI actually supplies them."""
    result = {}
    for row in rows if isinstance(rows, list) else ():
        ident = _dict(row).get(field)
        if not isinstance(ident, str) or not SAFE_ID.fullmatch(ident):
            continue
        choices = row.get("supportedReasoningEfforts" if field == "model" else "supportedEffortLevels")
        if isinstance(choices, list):
            values = [c.get("reasoningEffort") if isinstance(c, dict) else c for c in choices]
            result[ident] = list(dict.fromkeys(v for v in values if isinstance(v, str) and SAFE_ID.fullmatch(v)))
    return result


def _local_auth(member: str, exe: str, env: dict, deadline: float) -> AuthEvidence | None:
    source = {"codex": "codex login status", "claude": "claude auth status"}.get(member)
    if not source:
        return None
    deadline = min(deadline, time.monotonic() + LOCAL_STATUS_TIMEOUT)
    try:
        if member == "codex":
            code, output = _run_status([exe, "login", "status"], env, deadline, merge_stderr=True)
            lines = [line.strip() for line in output.splitlines()]
            if code == 1 and "Not logged in" in lines:
                return auth_evidence(member, source, "signed_out")
            if code == 0 and any(line.startswith(("API key configured -", "Logged in using an API key"))
                                 for line in lines):
                return auth_evidence(member, source, "non_subscription")
        else:
            code, output = _run_status([exe, "auth", "status"], env, deadline)
            status = _dict(json.loads(output))
            if code in (0, 1) and status.get("loggedIn") is False:
                return auth_evidence(member, source, "signed_out")
            if code == 0 and status.get("loggedIn") is True:
                method = status.get("authMethod")
                if method in ("apiKey", "ANTHROPIC_API_KEY"):
                    return auth_evidence(member, source, "non_subscription")
                expiry = _timestamp(status.get("loginExpiresAt"))
                if method == "claude.ai" and expiry is not None and expiry <= time.time():
                    # The CLI can renew a stored login. Only the live check can confirm expiry.
                    return auth_evidence(member, source, "local_expiry_unconfirmed")
    except (_ProbeError, ValueError, RecursionError):
        pass
    return None


def _codex_auth_rejected(error: dict) -> bool:
    message = error.get("message")
    return error.get("code") == 401 or isinstance(message, str) and (
        message.lower().strip() in ("chatgpt authentication required to read rate limits",
                                    "codex account authentication required to read rate limits")
        or bool(re.search(r"\b401\s+unauthorized\b", message, re.I))
    )


def _claude_auth_rejected(reply: dict) -> bool:
    error = reply.get("error")
    if isinstance(error, str):
        # The installed Claude Code binary uses this text for an expired access token.
        return bool(re.search(r"\bOAuth token has expired\b", error, re.I))
    return _dict(error).get("type") == "authentication_error"


def _codex(exe: str, env: dict, deadline: float, models: list, metadata: dict) -> list:
    with _Child([exe, "app-server", "--listen", "stdio://"], env, deadline) as child:
        def request(ident: int, method: str, **extra) -> dict:
            child.send({"id": ident, "method": method, **extra})
            while True:
                reply = child.message()
                if type(reply.get("id")) is int and reply["id"] == ident and "method" not in reply:
                    break
            if reply.get("error") is not None:
                error = _dict(reply["error"])
                if error.get("code") == -32601:
                    raise _ProbeError("provider method is not supported", "unsupported")
                if method == "account/rateLimits/read" and _codex_auth_rejected(error):
                    raise _ProbeError("provider rejected subscription credentials", "auth")
                raise _ProbeError("provider returned an error")
            if not isinstance(reply.get("result"), dict):
                raise _ProbeError(*SHAPE_ERROR)
            return reply["result"]

        request(1, "initialize", params={"clientInfo": {"name": "council", "version": _council_version()}})
        child.send({"method": "initialized"})
        result = request(2, "account/rateLimits/read")
        metadata["auth"] = auth_evidence("codex", "codex app-server account/rateLimits/read", "account_verified")
        if metadata["catalog"]:
            with contextlib.suppress(_ProbeError):
                catalog = request(3, "model/list", params={"includeHidden": False, "limit": 100})
                metadata["available_models"] = _model_ids(catalog.get("data"), "model")
                if metadata.get("include_efforts"):
                    metadata["effort_options"] = _catalog_efforts(catalog.get("data"), "model")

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
                if ident == "usage" and _claude_auth_rejected(reply):
                    raise _ProbeError("provider rejected subscription credentials", "auth")
                raise _ProbeError("provider rejected the control request")
            return _dict(reply.get("response"))

        initialized = control("init", {"subtype": "initialize", "hooks": {}})
        if metadata["catalog"]:
            available = _model_ids(initialized.get("models"), "value")
            metadata["available_models"] = available
            models.extend(available)
        usage = control("usage", {"subtype": "get_usage", "skip_behaviors": True})
        if metadata.get("include_efforts"):
            metadata["effort_options"] = _catalog_efforts(initialized.get("models"), "value")

    if usage.get("rate_limits_available") is False:
        raise _ProbeError("provider reports rate limits unavailable")
    limits = usage.get("rate_limits")
    if (usage.get("rate_limits_available") is not True or not isinstance(limits, dict)
            or _dict(usage.get("session")).get("model_usage") != {}):
        raise _ProbeError(*SHAPE_ERROR)
    metadata["auth"] = auth_evidence("claude", "claude get_usage", "account_verified")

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


def probe_quota(member: str, executable: str, env: dict, **kwargs) -> dict:
    """Return a quota snapshot and sanitized auth evidence from the same bounded probe.

    Auth evidence is dated to when the probe began presenting the credential, not to when its
    reply was read or its child cleaned up, so it orders consistently against runtime evidence
    (dated to CLI launch) and cannot overtake a recovery confirmed while the probe was finishing."""
    started = time.time()
    snapshot = _probe_quota(member, executable, env, **kwargs)
    if isinstance(snapshot.get("auth"), dict):
        snapshot["auth"] = dict(snapshot["auth"], observed_at=started)
    return snapshot


def _probe_quota(member: str, executable: str, env: dict, *, timeout: float = PROBE_TIMEOUT,
                 deadline: float | None = None, models=(), catalog: bool = False,
                 observe_default: bool = False, include_efforts: bool = False) -> dict:
    source, probe = {"codex": ("codex app-server account/rateLimits/read", _codex),
                     "gemini": ("agy /usage", _gemini),
                     "claude": ("claude get_usage", _claude)}.get(member, ("none", None))
    snapshot = {"source": source, "status": "unsupported", "observed_at": None, "buckets": []}
    if not probe:
        return dict(snapshot, reason="no quota probe for this member",
                    auth=auth_evidence(member, source, "not_checked"))
    deadline = time.monotonic() + timeout if deadline is None else deadline
    metadata = {"catalog": catalog, "observe_default": observe_default}
    if include_efforts:
        metadata["include_efforts"] = True
    evidence = auth_evidence(member, source)
    try:
        evidence = _local_auth(member, executable, env, deadline) or evidence
        if evidence["state"] == "expired":
            return dict(snapshot, status="auth", source=evidence["source"], observed_at=evidence["observed_at"],
                        reason="no local subscription login", auth=evidence)
        if evidence["reason_code"] == "non_subscription":
            return dict(snapshot, status="unavailable", source=evidence["source"],
                        reason="subscription auth is not configured", auth=evidence)
        concrete = [m for m in models if isinstance(m, str) and SAFE_ID.fullmatch(m)]
        buckets = probe(executable, env, deadline, concrete, metadata)
        if not buckets:
            raise _ProbeError("no recognized quota data", "unsupported")
    except _ProbeError as exc:
        if exc.status == "auth":
            evidence = auth_evidence(member, source, "credential_rejected")
            snapshot["observed_at"] = evidence["observed_at"]
        return dict(snapshot, status=exc.status, reason=exc.reason, auth=metadata.get("auth", evidence))
    except Exception:  # raw exception text may contain provider output or account data
        return dict(snapshot, status="unavailable", reason="probe failed", auth=evidence)
    metadata.pop("catalog")
    metadata.pop("observe_default")
    metadata.pop("include_efforts", None)
    evidence = metadata.pop("auth", evidence)
    return dict(snapshot, status="live", observed_at=time.time(), buckets=buckets, auth=evidence, **metadata)
