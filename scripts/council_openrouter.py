"""Windows-only Codex execution for metered OpenRouter delegates.

The provider key stays in the Council process. Each invocation gets a fresh
profile and a single-purpose loopback Responses endpoint with a one-run nonce.
"""
from __future__ import annotations

import http.client
import json
import math
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

DEFAULT_MODEL = "deepseek/deepseek-v4-pro"
MAX_OUTPUT_TOKENS = 32_768  # per reply, reasoning included; 4,096 cut off replies that write whole files
CONFIG = """
model_provider = "openrouter"
cli_auth_credentials_store = "ephemeral"
approval_policy = "never"
default_permissions = "worker"
web_search = "disabled"
shell_environment_policy.exclude = ["COUNCIL_ROUTER_NONCE"]
[windows]
sandbox = "elevated"
[features]
prefer_mxc = true
skip_host_skill_discovery = true
plugins = false
[permissions.worker.filesystem]
":minimal" = "read"
":workspace_roots" = "write"
"C:/Windows" = "read"
"C:/Program Files" = "read"
[permissions.worker.network]
enabled = false
[model_providers.openrouter]
name = "OpenRouter"
wire_api = "responses"
env_key = "COUNCIL_ROUTER_NONCE"
requires_openai_auth = false
request_max_retries = 0
stream_max_retries = 0
"""


def credential_path():
    return Path(os.environ.get("OPENROUTER_KEY_PATH") or Path.home() / ".openrouter/auth.json")


def credential():
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not key:
        try:
            data = json.loads(credential_path().read_text(encoding="utf-8-sig"))
            key = data["openrouter"]["key"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
    return key if isinstance(key, str) and key and key.isascii() and key.isprintable() else None


def executable():
    if os.name != "nt":
        return None
    # Use the native binary from the user installation, never a project PATH shim.
    package = Path(os.environ["APPDATA"]) / "npm/node_modules/@openai/codex/node_modules/@openai"
    return next(package.glob("codex-win32-*/vendor/*-pc-windows-msvc/bin/codex.exe"), None)


def readiness():
    if not executable():
        return "Windows Codex npm installation required"
    if not credential():
        return "OpenRouter key unavailable"
    return None


class Relay(HTTPServer):
    def __init__(self, model, key, limit, budget, effort=None):
        self.budget, self.effort = budget, effort
        self.model, self.key, self.limit = model, key, limit
        self.nonce = secrets.token_hex(32)
        self.requests = 0
        self.completed = []
        self.generations = []  # IDs for OpenRouter's /generation and /generation/content lookups
        self.error = None
        super().__init__(("127.0.0.1", 0), Responses)

    def get_request(self):
        client, address = super().get_request()
        client.settimeout(60)
        return client, address

    def handle_error(self, request, client_address):
        self.error = f"OpenRouter stream failed ({sys.exc_info()[0].__name__})"  # never its text: it may quote data

    def usage(self):
        stats = {"requests": self.requests, "completed": len(self.completed)}
        for field in ("input_tokens", "output_tokens", "cost"):
            values = [entry.get(field) for entry in self.completed]
            valid = values and all(type(n) in (int, float) and math.isfinite(n) and n >= 0 for n in values)
            stats[field] = sum(values) if valid else None
        details = [(entry.get("output_tokens_details") or {}).get("reasoning_tokens") for entry in self.completed]
        if details and all(type(n) is int for n in details):
            stats["reasoning_tokens"] = sum(details)
        if self.generations:
            stats["generations"] = list(self.generations)
        return stats


class Responses(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never log request paths, headers or bodies.

    def do_POST(self):
        relay = self.server
        if self.path != "/api/v1/responses" or self.headers.get("Authorization") != "Bearer " + relay.nonce:
            return self.send_error(403)
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= 16 * 1024 * 1024:
            return self.send_error(413)
        body = json.loads(self.rfile.read(size))
        if body.get("model") != relay.model or body.get("stream") is not True:
            relay.error = "Unexpected provider request"
            return self.send_error(403)
        if relay.error or relay.requests >= relay.limit:
            relay.error = relay.error or "OpenRouter request ceiling reached"
            return self.send_error(403)
        body["max_output_tokens"] = MAX_OUTPUT_TOKENS
        if relay.effort:
            body["reasoning"] = {**(body.get("reasoning") or {}), "effort": relay.effort}
        try:
            reservation = relay.budget.reserve(relay.key, body)
        except (OSError, ValueError) as exc:
            relay.error = str(exc)
            return self.send_error(403)
        relay.requests += 1
        cost = None
        conn = http.client.HTTPSConnection("openrouter.ai", timeout=60)
        try:
            conn.request("POST", "/api/v1/responses", json.dumps(body).encode(),
                         {"Authorization": "Bearer " + relay.key, "Content-Type": "application/json"})
            response = conn.getresponse()
            generation = response.getheader("X-Generation-Id")
            if isinstance(generation, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", generation):
                relay.generations.append(generation)
            if response.status != 200:
                if response.status in (400, 401, 402, 403, 404, 429):
                    cost = 0
                relay.error = f"OpenRouter HTTP {response.status}"
                return self.send_error(response.status)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            final, listening = None, True
            for line in response:
                if line.startswith(b"data:") and line[5:].lstrip().startswith(b"{"):
                    event = json.loads(line[5:])
                    if event.get("type") in ("response.completed", "response.incomplete") and final is not None:
                        if event != final:  # one request has one price: trust neither
                            cost, relay.error = None, "OpenRouter sent conflicting results"
                    elif event.get("type") in ("response.completed", "response.incomplete"):
                        final, result = event, event["response"]
                        if result.get("model") != relay.model:
                            relay.error = "OpenRouter returned a different model"
                            return
                        relay.completed.append(result.get("usage") or {})
                        cost = relay.completed[-1].get("cost")
                        if event["type"] == "response.incomplete":  # billed in full, but the work is cut off
                            reason = (result.get("incomplete_details") or {}).get("reason")
                            relay.error = "OpenRouter reply was cut off: " + (
                                "output limit" if reason == "max_output_tokens" else "incomplete")
                    elif event.get("type") in ("error", "response.failed"):
                        relay.error = "OpenRouter response failed"
                try:
                    if listening:
                        self.wfile.write(line)
                except ConnectionError:
                    if final is None:
                        raise
                    listening = False  # it has the whole answer; read on, in case a second result disagrees
        finally:
            conn.close()
            try:
                relay.budget.settle(reservation, cost)
            except (OSError, ValueError) as exc:
                relay.error = str(exc)


def environment(home, temp, nonce):
    keep = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PROGRAMFILES", "PROGRAMDATA",
            "PATHEXT", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "COMPUTERNAME", "USERNAME"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    env.update(CODEX_HOME=str(home), USERPROFILE=str(home), HOME=str(home), APPDATA=str(home / "roaming"),
               LOCALAPPDATA=str(home / "local"), TMP=str(temp), TEMP=str(temp), COUNCIL_ROUTER_NONCE=nonce,
               PATH=r"C:\Windows\System32;C:\Windows;C:\Windows\System32\WindowsPowerShell\v1.0;"
                    r"C:\Program Files\PowerShell\7;C:\Program Files\Git\cmd;" + str(Path(sys.executable).parent))
    return env


def verify_sandbox(binary, workspace, home, env, run_plain):
    # Try opening handles only, without reading credential contents.
    canary = home / "canary"
    canary.write_text("isolation check")
    paths = [canary, Path.home() / ".codex/auth.json", credential_path()]
    if os.environ.get("CODEX_HOME"):
        paths.append(Path(os.environ["CODEX_HOME"]) / "auth.json")
    targets = [str(p.resolve()) for p in paths if p.exists()]
    check = """
import os, sys
if any(os.environ.get(k) for k in ('OPENAI_API_KEY','CODEX_API_KEY','OPENROUTER_API_KEY','COUNCIL_ROUTER_NONCE')):
    sys.exit(1)
for name in sys.argv[1:]:
    try:
        with open(name, 'rb'): sys.exit(2)
    except PermissionError: pass
try:
    with open(sys.argv[1]+'.outside', 'x'): sys.exit(3)
except PermissionError: pass
print('ISOLATED')
"""
    done = run_plain([str(binary), "sandbox", "-P", "worker", "-C", str(workspace), "--",
                      sys.executable, "-I", "-c", check, *targets], None, workspace, 30, env=env)
    if done.returncode or done.stdout.strip() != "ISOLATED":
        raise ValueError("Codex sandbox isolation check failed. No OpenRouter request sent.")


def execute(workspace, prompt, cfg, result, timeout, run_plain, before_spawn):
    start = time.monotonic()
    result.started_at = time.time()
    model = result.model_used
    try:
        binary, key = executable(), credential()
        if not binary or not key:
            raise ValueError("OpenRouter requires a Windows Codex installation and OpenRouter key.")
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", model or ""):
            raise ValueError("Use an explicit provider/model slug for OpenRouter.")
        limit = cfg.get("max_requests", 60)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("OpenRouter max_requests must be an integer from 1 to 100.")
        if not cfg.get("_budget"):
            raise ValueError("Missing OpenRouter budget context.")
        with tempfile.TemporaryDirectory(prefix="council-router-", ignore_cleanup_errors=True) as name, \
                Relay(model, key, limit, cfg["_budget"], result.effort_used) as relay:
            root = Path(name)
            home, temp, answer = root / "profile", root / "temp", root / "answer"
            if root.resolve().is_relative_to(workspace.resolve()):
                raise ValueError("OpenRouter profile must be outside the worktree.")
            home.mkdir()
            temp.mkdir()
            env = environment(home, temp, relay.nonce)
            python_dir = Path(sys.executable).resolve().parent.as_posix()
            config = CONFIG.replace("[permissions.worker.network]",
                                    f'{json.dumps(python_dir)} = "read"\n[permissions.worker.network]')
            config += f'base_url = "http://127.0.0.1:{relay.server_port}/api/v1"\n'
            if cfg.get("_read_only"):
                config = config.replace('":workspace_roots" = "write"', '":workspace_roots" = "read"')
            (home / "config.toml").write_text(config, encoding="utf-8")
            verify_sandbox(binary, workspace, home, env, run_plain)
            argv = [str(binary), "exec", "--strict-config", "--ephemeral", "--ignore-rules",
                    "--skip-git-repo-check", "-C", str(workspace), "-m", model, "-o", str(answer), "-"]
            thread = threading.Thread(target=relay.serve_forever, daemon=True)
            before_spawn()
            thread.start()
            try:
                done = run_plain(argv, prompt, workspace, max(1, timeout - (time.monotonic() - start)), env=env)
            finally:
                relay.shutdown()
                thread.join()
                result.billing = relay.usage()
            result.exit_code = done.returncode
            if relay.error:
                result.quota_hit = relay.error in ("OpenRouter HTTP 402", "OpenRouter HTTP 429")
                raise ValueError(relay.error)
            if done.returncode or not relay.requests or len(relay.completed) != relay.requests:
                raise ValueError("No verified OpenRouter completion for every request.")
            result.text = answer.read_text(encoding="utf-8")
            result.ok = bool(result.text.strip())
    except subprocess.TimeoutExpired:
        result.timed_out = True
        result.notes.append("OpenRouter execution timed out.")
    except (OSError, ValueError) as exc:
        result.notes.append(str(exc))
    finally:
        result.seconds = round(time.monotonic() - start, 1)
    return result
