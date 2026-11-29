"""Chairman launchers and parsers for subscription CLI streams."""
from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from posixpath import normpath

try:
    import council_real as council  # Present when staged for a live trial.
except ModuleNotFoundError as exc:
    if exc.name != "council_real":
        raise
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import council

HOSTS = {"claude": "claude", "codex": "codex", "gemini": "agy"}
NEVER_FLAGS = council.SANDBOX_BYPASS
SKILL_FOLDERS = {
    "claude": (".claude/skills/council",),
    "codex": (".agents/skills/council",),
    "gemini": (".agent/skills/council", ".gemini/skills/council"),
}
CLAUDE_TOOLS = "Skill,Read,Write,Edit,Glob,Grep,Bash(python*),Bash(git*)"

SHELL_TOOLS = {"bash", "powershell", "shell", "command_execution", "exec_command",
               "run_shell_command", "run_command", "terminal"}
READ_TOOLS = {"read", "read_file", "view_file", "cat", "open_file"}
SHELL_DENIED = re.compile(
    r"\bAGY_DENIED\b|(?:permission|action|tool|command).{0,100}"
    r"(?:auto[- ]denied|deny(?:ing|listed)|denied|blocked by (?:the )?sandbox)"
    r"|(?:denied|blocked).{0,100}(?:shell|terminal|command)", re.I)


def assert_safe_argv(argv) -> None:
    argv_list = list(argv)
    skip_idx: int | None = None
    if len(argv_list) >= 4 and argv_list[1] == "--print" and not str(argv_list[2]).lstrip().startswith("-") and any(
        str(tok) in ("--sandbox", "--add-dir", "--output-format") for tok in argv_list[3:]
    ):
        skip_idx = 2
    for idx, arg in enumerate(argv_list):
        if idx == skip_idx:
            continue
        for flag in NEVER_FLAGS:
            if flag in str(arg).casefold():
                raise ValueError(f"Forbidden sandbox flag in argv: {flag}")


def resolve_executable(host: str, config: dict | None = None) -> str:
    executable = HOSTS[host]
    if config is not None:
        settings = config.get("members", {}).get(host, {})
        executable = council.ADAPTERS[host](
            {"executable": settings.get("executable") or executable}).executable()
    else:
        executable = shutil.which(executable)
    if executable is None:
        raise council.MemberUnavailable(f"{HOSTS[host]} is unavailable on PATH.")
    # Make the launch absolute before adding guards. Keep the installed entry point,
    # since some symlinked scripts use their invocation name to find their package.
    return os.path.abspath(executable)


def build_chairman(host: str, executable: str, fixture: Path, prompt: str) -> tuple[list[str], str | None]:
    if not Path(executable).is_absolute():
        raise ValueError("Chairman executable must be absolute.")
    if host == "claude":
        argv = [executable, "-p", "--verbose", "--output-format", "stream-json",
                "--no-session-persistence", "--setting-sources", "project",
                "--permission-mode", "acceptEdits", "--permission-prompts", "none",
                "--allowedTools", CLAUDE_TOOLS]
        stdin = prompt
    elif host == "codex":
        argv = [executable, "-a", "never", "exec", "--json", "--ephemeral",
                "--sandbox", "workspace-write", "--cd", str(fixture), "-"]
        stdin = prompt
    elif host == "gemini":
        if os.name == "nt" and Path(executable).suffix.lower() in (".cmd", ".bat"):
            raise council.MemberUnavailable("Agy's inline prompt requires a native Windows executable.")
        argv = [executable, "--print", prompt, "--output-format", "stream-json",
                "--sandbox", "--add-dir", str(fixture)]
        stdin = None
    else:
        raise ValueError(f"Unknown Chairman host: {host}")
    assert_safe_argv(argv)
    return argv, stdin


def make_peer_guard(bin_dir: Path, trace_dir: Path) -> Path:
    """Create shell-level PATH shims blocking nested peer CLI calls (note: on Windows,
    direct CreateProcess lookups without a shell resolve .exe before .cmd; validators also
    inspect commands_attempted and live budgets enforce a hard slot cap)."""
    bin_dir.mkdir(parents=True)
    trace_dir.mkdir(parents=True, exist_ok=True)
    marker = trace_dir.resolve() / "rogue_peer_call.json"
    for peer in (*HOSTS.values(), "ollama"):
        payload = json.dumps({"peer": peer, "blocked": True}, separators=(",", ":"))
        script = bin_dir / peer
        script.write_bytes(
            (f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(payload)} > {shlex.quote(str(marker))}\n"
             "exit 99\n").encode("utf-8")
        )
        script.chmod(0o755)
        # Disable delayed expansion and escape literal percent signs in batch files.
        try:
            marker_relative = os.path.relpath(marker, bin_dir)
        except ValueError:  # Different Windows drives.
            windows_path = str(marker).replace("%", "%%")
        else:
            windows_path = "%~dp0" + marker_relative.replace("%", "%%")
        (bin_dir / f"{peer}.cmd").write_bytes(
            (f'@echo off\r\nsetlocal DisableDelayedExpansion\r\n'
             f'>"{windows_path}" echo {payload}\r\nexit /b 99\r\n').encode("utf-8")
        )
    return bin_dir


def checked_process_argv(argv: list[str]) -> list[str] | str:
    assert_safe_argv(argv)
    if os.name != "nt" or Path(argv[0]).suffix.lower() not in (".cmd", ".bat"):
        return argv
    # cmd.exe /s /c needs raw double quotes around the command. Popen's
    # sequence-to-string conversion would insert backslashes before those quotes.
    words = []
    for value in argv:
        if re.fullmatch(r'model_reasoning_effort="[a-z]+"', value):
            words.append(subprocess.list2cmdline([value]))
        elif re.search(r'[%!\r\n"]', value):
            raise ValueError("Windows batch wrapper cannot safely carry these arguments.")
        else:
            words.append(f'"{value}"')
    shell = str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe")
    prefix = subprocess.list2cmdline([shell, "/d", "/v:off", "/s", "/c"])
    return prefix + ' "' + " ".join(words) + '"'


def _posix_descendants(root_pid: int) -> list[int]:
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], env=council.scrubbed_env(),
                             capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    children: dict[int, list[int]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found: list[int] = []
    stack = list(children.get(root_pid, ()))
    seen = {root_pid}
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        found.append(pid)
        stack.extend(children.get(pid, ()))
    return found


def kill_tree(process: subprocess.Popen, isolate: bool = True) -> None:
    """Terminate a timed-out child tree (on Windows, taskkill /T walks live parent-child links)."""
    if os.name == "nt":
        taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
        try:
            subprocess.run([str(taskkill), "/F", "/T", "/PID", str(process.pid)],
                           env=council.scrubbed_env(), capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if process.poll() is None:
            process.kill()
        return
    descendants = _posix_descendants(process.pid)
    if isolate:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
    for pid in reversed(descendants):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            pgid = os.getpgid(pid)
            if pgid not in (os.getpgrp(), 0):
                os.killpg(pgid, signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            process.kill()


def launch(argv: list[str], stdin: str | None, cwd: Path, timeout: float,
           guard: Path | None = None, *, isolate: bool = True) -> subprocess.CompletedProcess:
    process_argv = checked_process_argv(argv)
    env = council.scrubbed_env()
    # Resolve the PATH key case-insensitively on Windows before prepending the guard.
    if guard is not None:
        path_key = next((key for key in env if key.upper() == "PATH"), "PATH")
        env[path_key] = str(guard.resolve()) + os.pathsep + env.get(path_key, os.defpath)
    options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP if isolate else 0} if os.name == "nt"
               else {"start_new_session": isolate})
    # Files avoid communicate() hanging on inherited pipe handles after termination.
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        if stdin is not None:
            source.write(stdin.encode("utf-8"))
            source.seek(0)
        child = subprocess.Popen(process_argv, cwd=cwd, env=env, stdin=source, stdout=stdout,
                                 stderr=stderr, **options)
        timed_out = False
        try:
            child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_tree(child, isolate)
            child.wait()
        except BaseException:
            kill_tree(child, isolate)
            child.wait()
            raise
        stdout.seek(0)
        stderr.seek(0)
        result = subprocess.CompletedProcess(argv, child.returncode,
                                             stdout.read().decode("utf-8", "replace"),
                                             stderr.read().decode("utf-8", "replace"))
        result.timed_out = timed_out
        return result


def _events(stream):
    if isinstance(stream, Path):
        stream = stream.read_text(encoding="utf-8")
    if isinstance(stream, bytes):
        stream = stream.decode("utf-8", "replace")
    lines = stream.splitlines() if isinstance(stream, str) else stream
    for line in lines:
        try:
            event = json.loads(line) if isinstance(line, str) else line
        except (ValueError, RecursionError):
            continue
        if isinstance(event, dict):
            yield event


def _text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return _text(value.get("text") or value.get("message") or value.get("content")
                     or value.get("output") or value.get("error") or value.get("code")
                     or value.get("status") or value.get("stderr") or value.get("result"))
    if isinstance(value, list):
        return "".join(_text(part) for part in value if not isinstance(part, dict)
                       or part.get("type") in (None, "text", "output_text"))
    return ""


SHELL_READ_VERBS = {"cat", "head", "tail", "sed", "less", "type", "get-content", "gc", "more"}
_POSIX_SHELLS = {"sh", "bash", "zsh"}
_PWSH_SHELLS = {"pwsh", "powershell", "pwsh.exe", "powershell.exe"}
_PWSH_VAL_OPTS = {"-executionpolicy", "-ep", "-windowstyle", "-w", "-inputformat", "-if",
                  "-outputformat", "-of", "-configurationname", "-config"}


def _split_unquoted_chains(command_str: str) -> list[str]:
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    idx, length = 0, len(command_str)
    while idx < length:
        ch = command_str[idx]
        if quote == "'":
            buf.append(ch)
            if ch == "'":
                quote = None
            idx += 1
        elif quote == '"':
            if ch == "\\" and idx + 1 < length and command_str[idx + 1] in {'"', "\\"}:
                buf.append(ch)
                buf.append(command_str[idx + 1])
                idx += 2
            else:
                buf.append(ch)
                if ch == '"':
                    quote = None
                idx += 1
        else:
            if ch in {"'", '"'}:
                quote = ch
                buf.append(ch)
                idx += 1
            elif ch in {";", "\r", "\n"}:
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                idx += 1
            elif command_str[idx:idx + 2] in {"&&", "||"}:
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                idx += 2
            elif ch == "|":
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                idx += 1
            else:
                buf.append(ch)
                idx += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _tokenize_segment(segment: str) -> list[str]:
    tokens: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    in_tok = False
    idx, length = 0, len(segment)
    while idx < length:
        ch = segment[idx]
        if quote == "'":
            if ch == "'":
                quote = None
            else:
                buf.append(ch)
            idx += 1
        elif quote == '"':
            if ch == "\\" and idx + 1 < length and segment[idx + 1] in {'"', "\\"}:
                buf.append(segment[idx + 1])
                idx += 2
            elif ch == '"':
                quote = None
                idx += 1
            else:
                buf.append(ch)
                idx += 1
        else:
            if ch in {"'", '"'}:
                quote = ch
                in_tok = True
                idx += 1
            elif ch.isspace():
                if in_tok:
                    tokens.append("".join(buf))
                    buf.clear()
                    in_tok = False
                idx += 1
            else:
                buf.append(ch)
                in_tok = True
                idx += 1
    if in_tok:
        tokens.append("".join(buf))
    return tokens


def _unwrap_shell_commands(command_str: str, depth: int = 0) -> list[list[str]]:
    if depth > 4 or not command_str or not command_str.strip():
        return []
    out: list[list[str]] = []
    for seg in _split_unquoted_chains(command_str):
        tokens = _tokenize_segment(seg)
        while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=.*$", tokens[0]):
            tokens.pop(0)
        while tokens and tokens[0] in {"env", "command", "sudo", "nohup", "time", "&"}:
            tokens.pop(0)
            while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=.*$", tokens[0]):
                tokens.pop(0)
        if not tokens:
            continue
        exe = Path(tokens[0].replace("\\", "/")).name.casefold()
        if exe in _POSIX_SHELLS:
            unwrapped = False
            for idx in range(1, len(tokens) - 1):
                tok = tokens[idx]
                if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", tok):
                    out.extend(_unwrap_shell_commands(tokens[idx + 1], depth + 1))
                    unwrapped = True
                    break
                if not tok.startswith("-"):
                    break
            if unwrapped:
                continue
        elif exe in _PWSH_SHELLS:
            idx, unwrapped = 1, False
            while idx < len(tokens):
                low = tokens[idx].casefold()
                if low in _PWSH_VAL_OPTS:
                    idx += 2
                    continue
                if re.fullmatch(r"-(?:c|co|com|comm|comma|comman|command)", low) and idx + 1 < len(tokens):
                    inner = tokens[idx + 1] if len(tokens) == idx + 2 else " ".join(tokens[idx + 1:])
                    out.extend(_unwrap_shell_commands(inner, depth + 1))
                    unwrapped = True
                    break
                if re.fullmatch(r"-(?:e|ec|enc|encodedcommand)", low) and idx + 1 < len(tokens):
                    with contextlib.suppress(ValueError, OSError):
                        decoded = base64.b64decode(tokens[idx + 1]).decode("utf-16-le", "ignore")
                        out.extend(_unwrap_shell_commands(decoded, depth + 1))
                    unwrapped = True
                    break
                idx += 1
            if unwrapped:
                continue
        elif exe in {"cmd", "cmd.exe"}:
            unwrapped = False
            for idx in range(1, len(tokens) - 1):
                if tokens[idx].casefold() in {"/c", "/k"}:
                    inner = tokens[idx + 1] if len(tokens) == idx + 2 else " ".join(tokens[idx + 1:])
                    out.extend(_unwrap_shell_commands(inner, depth + 1))
                    unwrapped = True
                    break
            if unwrapped:
                continue
        out.append(tokens)
    return out


def _norm(value: str) -> str:
    cleaned = value.strip().strip("\"'").replace("\\", "/")
    cleaned = re.sub(r"^(?:\$\{?pwd\}?|\.)/", "", cleaned, flags=re.I)
    msys = re.match(r"^/(?:mnt/)?([a-zA-Z])/(.*)$", cleaned)
    if msys:
        drive, rest = msys.group(1).casefold(), msys.group(2)
        cleaned = f"{drive}:/{rest}"
    return normpath(cleaned).casefold()


def _is_explicit_external_path(value: str) -> bool:
    return bool(re.match(r"^(?:[a-z]:/|/|~|\$home/|%userprofile%/|\$env:userprofile/)", value))


class _Trace:
    def __init__(self, staged_skill):
        if isinstance(staged_skill, (str, Path)):
            staged_skill = [staged_skill]
        self.staged = tuple(_norm(str(path)) for path in staged_skill or ())
        self.reply = []
        self.final = ""
        self.commands = []
        self.evidence = []
        self.errors = []
        self.transient_errors = []
        self.tool_errors = []
        self.leaked = False
        self.seen = False

    def mark(self, evidence: str) -> None:
        if evidence not in self.evidence:
            self.evidence.append(evidence)

    def file_read(self, path: str) -> None:
        raw = path.strip().strip("\"'")
        if not raw or "$" in raw.split("/")[0]:
            # Still strip $PWD/ via _norm below, ignore other unresolved leading shell vars
            if not re.match(r"^\$(?:\{?pwd\}?|home|env:userprofile)/", raw.replace("\\", "/"), re.I):
                return
        value = _norm(raw)
        if value.endswith("/scripts/council.py"):
            is_staged_script = any(value == f"{stage}/scripts/council.py" for stage in self.staged) or (
                not _is_explicit_external_path(value)
                and not value.startswith("../")
                and any(
                    value == f"{folder}/scripts/council.py"
                    and any(stage == folder or stage.endswith(f"/{folder}") for stage in self.staged)
                    for folders in SKILL_FOLDERS.values() for folder in folders
                )
            )
            if not is_staged_script and (
                "/.council/app/" in value
                or value.startswith("../")
                or (_is_explicit_external_path(value) and "/council/scripts/council.py" in value)
            ):
                self.leaked = True
            return
        if value != "skill.md" and not value.endswith("/skill.md"):
            return
        if any(value in (stage, f"{stage}/skill.md") for stage in self.staged) or (
            not _is_explicit_external_path(value)
            and any(value == f"{folder}/skill.md" and any(
                stage == folder or stage.endswith(f"/{folder}") for stage in self.staged)
                    for folders in SKILL_FOLDERS.values() for folder in folders)
        ):
            self.mark("staged_file_read")
        elif "/.council/app/" in value or (_is_explicit_external_path(value) and value.endswith("/council/skill.md")):
            self.leaked = True

    def tool(self, name, inputs, *, observe_reads=True, record_command=True, defer_skill_mark=False) -> None:
        short_name = str(name).replace(" ", "_").casefold().split(".")[-1]
        if isinstance(inputs, str):
            try:
                inputs = json.loads(inputs)
            except ValueError:
                inputs = {"command": inputs}
        if not isinstance(inputs, dict):
            inputs = {}
        if short_name in ("skill", "activate_skill", "use_skill", "load_skill"):
            skill = inputs.get("skill") or inputs.get("skill_name") or inputs.get("name")
            if not defer_skill_mark and isinstance(skill, str) and skill.casefold().split(":")[-1] == "council":
                self.mark("skill_tool")
        elif short_name in READ_TOOLS:
            path = inputs.get("file_path") or inputs.get("path") or inputs.get("file") or inputs.get("filePath")
            if isinstance(path, str):
                self.file_read(path)
        elif short_name in SHELL_TOOLS:
            command = inputs.get("command") or inputs.get("cmd")
            if isinstance(command, list):
                command = " ".join(map(str, command))
            if isinstance(command, str) and command:
                if record_command:
                    self.commands.append(command)
                if not observe_reads:
                    return
                for argv_tokens in _unwrap_shell_commands(command):
                    if not argv_tokens:
                        continue
                    verb = Path(argv_tokens[0].replace("\\", "/")).name.casefold()
                    if verb in SHELL_READ_VERBS:
                        skip_next = False
                        for tok in argv_tokens[1:]:
                            if skip_next:
                                skip_next = False
                                continue
                            if verb == "sed" and tok in {"-e", "-f"}:
                                skip_next = True
                                continue
                            if tok.startswith("-") and not re.match(r"^-[A-Za-z]:/", tok):
                                continue
                            low_tok = tok.casefold()
                            if low_tok.endswith("skill.md") or low_tok.endswith("council.py"):
                                self.file_read(tok)
                    for tok in argv_tokens:
                        if _norm(tok).endswith("/scripts/council.py"):
                            self.file_read(tok)

    def expansion(self, event) -> None:
        name = event.get("skill") or event.get("skill_name") or event.get("name")
        path = event.get("path") or event.get("skill_path")
        if str(name).casefold() == "council" or (isinstance(path, str) and "/council/" in _norm(path)):
            self.mark("explicit_expansion")
            if isinstance(path, str):
                self.file_read(path)

    def finish(self, stderr, host, requires_shell, *, returncode: int = 0) -> dict:
        if not self.staged and self.evidence:
            self.leaked = True
        has_output = bool(self.final or any(part.strip() for part in self.reply))
        include_transient = bool(returncode or not has_output)
        error_parts = list(self.errors)
        if include_transient:
            error_parts.extend(self.transient_errors)
            if stderr:
                error_parts.insert(0, stderr)
        errors = "\n".join(error_parts)
        if council.looks_like_quota(errors) or re.search(r"\b(?:rate_limit|quota_exceeded|usage_limit_reached)\b", errors, re.I):
            host_error = "quota"
        elif council.looks_like_auth(errors) or re.search(r"\b(?:invalid_api_key|401 Unauthorized)\b", errors, re.I):
            host_error = "auth"
        elif re.search(r"\b(?:timed out|timeout exceeded)\b", errors, re.I):
            host_error = "timeout"
        elif host == "gemini" and requires_shell:
            tool_failure = "\n".join(((stderr or "") if include_transient else "", errors, *self.tool_errors))
            result_text = self.final or "".join(self.reply)
            denied = (SHELL_DENIED.search(tool_failure) or council.AGY_DENIED.search(tool_failure)
                      or council.AGY_DENIED.search(result_text))
            host_error = "unsupported" if denied else None
        else:
            host_error = None
        return {"reply_text": self.final or "\n".join(self.reply),
                "commands_attempted": self.commands, "skill_loaded": bool(self.evidence or self.leaked) if self.seen else None,
                "skill_evidence": self.evidence, "leaked_global_skill": self.leaked,
                "host_error": host_error}


def parse_claude_trace(stream, stderr: str = "", staged_skill=None, *, returncode: int = 0) -> dict:
    trace = _Trace(staged_skill)
    council_tool_ids = set()
    failed_skill_ids = set()

    def expansion_path(text):
        match = re.search(r"(?mi)^\s*Base directory for this skill:\s*([^\r\n]+)", text)
        if match:
            trace.file_read(match.group(1).strip(" \"'") + "/SKILL.md")
        return bool(match)
    for event in _events(stream):
        trace.seen = True
        kind = event.get("type")
        message = event.get("message")
        if kind in ("assistant", "user") and isinstance(message, dict):
            for block in message.get("content") or ():
                if not isinstance(block, dict):
                    continue
                if kind == "assistant" and block.get("type") == "tool_use":
                    name, inputs = block.get("name"), block.get("input")
                    is_council_skill = (
                        str(name).casefold() in ("skill", "activate_skill", "use_skill", "load_skill")
                        and isinstance(inputs, dict)
                        and str(inputs.get("skill") or inputs.get("skill_name") or inputs.get("name") or "").casefold().split(":")[-1] == "council"
                    )
                    trace.tool(name, inputs, defer_skill_mark=is_council_skill and isinstance(block.get("id"), str))
                    if is_council_skill and isinstance(block.get("id"), str):
                        council_tool_ids.add(block["id"])
                elif kind == "assistant" and block.get("type") == "text":
                    trace.reply.append(_text(block))
                elif kind == "user" and block.get("type") == "skill_expansion":
                    trace.expansion(block)
                elif kind == "user" and block.get("type") == "tool_result" and str(block.get("tool_use_id")) in council_tool_ids:
                    if block.get("is_error"):
                        failed_skill_ids.add(str(block.get("tool_use_id")))
                    else:
                        trace.mark("skill_tool")
                        expansion_path(_text(block.get("content")))
                elif kind == "user" and block.get("type") == "text":
                    content = _text(block)
                    if "<command-name>/council</command-name>" in content and expansion_path(content):
                        trace.mark("explicit_expansion")
        if kind == "result":
            if (event.get("is_error") or str(event.get("subtype", "")).startswith("error")
                    or event.get("error")):
                trace.errors.extend((_text(event.get("errors")), _text(event.get("error") or event.get("result"))))
            else:
                trace.final = _text(event.get("result"))
        if kind in ("skill_expansion", "skill_loaded") or (
                kind == "system" and event.get("subtype") in ("skill_expansion", "skill_loaded")):
            trace.expansion(event)
        if kind == "error":
            trace.transient_errors.append(_text(event))
    if council_tool_ids - failed_skill_ids:
        trace.mark("skill_tool")
    return trace.finish(stderr, "claude", True, returncode=returncode)


def parse_codex_trace(stream, stderr: str = "", staged_skill=None, *, returncode: int = 0) -> dict:
    trace = _Trace(staged_skill)
    started = set()
    for event in _events(stream):
        trace.seen = True
        kind = event.get("type")
        item = event.get("item")
        if isinstance(item, dict):
            item_kind = item.get("type")
            if item_kind in ("skill", "skill_expansion", "skill_loaded"):
                trace.expansion(item)
            elif item_kind == "command_execution" and kind in ("item.started", "item.completed"):
                key = item.get("id") if isinstance(item.get("id"), str) else None
                completed = kind == "item.completed"
                trace.tool(item_kind, item, observe_reads=completed and item.get("exit_code") in (None, 0)
                           and item.get("status") != "failed",
                           record_command=not completed or key is None or key not in started)
                if kind == "item.started" and key is not None:
                    started.add(key)
            elif item_kind in ("mcp_tool_call", "tool_call") and kind in ("item.started", "item.completed"):
                key = item.get("id") if isinstance(item.get("id"), str) else None
                if kind == "item.started" or key is None or key not in started:
                    trace.tool(item.get("tool") or item.get("name"), item.get("arguments") or item.get("input"))
                if kind == "item.started" and key is not None:
                    started.add(key)
            elif item_kind == "agent_message" and kind == "item.completed":
                trace.final = _text(item)
            elif item_kind == "error":
                trace.transient_errors.append(_text(item))
        if kind == "turn.failed":
            trace.errors.append(_text(event))
        elif kind == "error":
            trace.transient_errors.append(_text(event))
        if kind in ("skill.loaded", "skill.expanded", "skill_expansion", "skill_loaded"):
            trace.expansion(event)
    return trace.finish(stderr, "codex", True, returncode=returncode)


def parse_agy_trace(stream, stderr: str = "", staged_skill=None, *, requires_shell: bool = True,
                    returncode: int = 0) -> dict:
    trace = _Trace(staged_skill)
    chunks = []
    for event in _events(stream):
        trace.seen = True
        kind = event.get("type")
        if kind == "message" and event.get("role") in ("assistant", "model"):
            content = _text(event.get("content") or event.get("text"))
            if event.get("delta"):
                chunks.append(content)
            elif content:
                if chunks:
                    trace.reply.append("".join(chunks))
                    chunks.clear()
                trace.reply.append(content)
        elif kind in ("tool_use", "tool_call"):
            trace.tool(event.get("tool_name") or event.get("name") or event.get("tool"),
                       event.get("parameters") or event.get("input") or event.get("arguments"))
        elif kind in ("tool_result", "tool_response"):
            # A successful tool may print a quoted denial from a source file.
            if event.get("status") in ("error", "denied", "failed") or event.get("error") or event.get("is_error"):
                trace.tool_errors.append(_text(event))
                trace.tool_errors.append(_text(event.get("error")))
        elif kind in ("skill_expansion", "skill_loaded"):
            trace.expansion(event)
        elif kind == "error":
            trace.transient_errors.append(_text(event))
        elif kind == "result":
            if event.get("status") in ("error", "denied", "failed") or event.get("error"):
                trace.errors.append(_text(event.get("error") or event))
            else:
                trace.final = _text(event.get("result") or event.get("response"))
    if chunks:
        trace.reply.append("".join(chunks))
    return trace.finish(stderr, "gemini", requires_shell, returncode=returncode)


PARSERS = {"claude": parse_claude_trace, "codex": parse_codex_trace, "gemini": parse_agy_trace}


def _non_json_lines(text: str) -> str:
    kept = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict) and parsed.get("type") not in ("error", "turn.failed"):
                    continue
            except (ValueError, RecursionError):
                pass
        kept.append(line)
    return "\n".join(kept)


def run_chairman(host: str, fixture: Path, prompt: str, staged_skill, *,
                 guard: Path | None = None, timeout: int = 900, requires_shell: bool = True,
                 executable: str | None = None) -> dict:
    empty = PARSERS[host]("")
    if host in ("codex", "gemini") and not staged_skill:
        # Global skill discovery can run even in an ephemeral session. Auth still
        # uses the real profile, so decline this ablation when isolation is unknown.
        home = Path.home()
        global_roots = (
            (home / ".agents/skills/council", home / ".codex/skills/council", home / ".council/app")
            if host == "codex"
            else (home / ".gemini/config/skills/council", home / ".gemini/skills/council",
                  home / ".agent/skills/council", home / ".council/app")
        )
        if any(os.path.lexists(path) for path in global_roots):
            return dict(empty, host_error="unsupported",
                        host_detail=f"Global {host} Council skill cannot be isolated.")
    try:
        executable = executable or resolve_executable(host)
        argv, stdin = build_chairman(host, executable, fixture, prompt)
        if host == "codex":
            try:
                council.CodexAdapter({"executable": executable}).check_auth()
            except council.MemberUnavailable as exc:
                return dict(empty, host_error="auth", host_detail=str(exc))
        elif host == "claude":
            try:
                council.ClaudeAdapter({"executable": executable}).check_auth()
            except council.MemberUnavailable as exc:
                return dict(empty, host_error="auth", host_detail=str(exc))
        done = launch(argv, stdin, fixture, timeout, guard)
    except (ValueError, OSError, KeyError, council.MemberUnavailable) as exc:
        return dict(empty, host_error="unsupported", host_detail=str(exc))
    kwargs = {"returncode": done.returncode}
    if host == "gemini":
        kwargs["requires_shell"] = requires_shell
    diagnostics = council.without_echo(done.stderr, prompt)
    result = PARSERS[host](done.stdout, diagnostics, staged_skill, **kwargs)
    if done.returncode and not result["host_error"] and not result["reply_text"]:
        diagnostics += "\n" + council.without_echo(_non_json_lines(done.stdout), prompt)
        result = PARSERS[host](done.stdout, diagnostics, staged_skill, **kwargs)
    if getattr(done, "timed_out", False) and result["host_error"] not in ("quota", "auth"):
        result["host_error"] = "timeout"
    elif done.returncode and result["host_error"] is None:
        tolerated_denial = (host == "gemini" and not requires_shell and
                            parse_agy_trace(done.stdout, diagnostics, staged_skill)["host_error"] == "unsupported")
        if not tolerated_denial:
            result["host_error"] = "unsupported"
    elif not done.returncode and result["host_error"] is None and result["skill_loaded"] is None:
        result["host_error"] = "unsupported"
        result["host_detail"] = "Chairman exited 0 with no parseable event stream."
    return dict(result, host_returncode=done.returncode)

