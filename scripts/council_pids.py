"""Best-effort local inventory. IDs name process lifetimes, never bare PIDs."""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import uuid

import council_process as process
from council_session import _patiently
from council_session_cli import _session_command, _shown


def _folder(workspace):
    # The common directory belongs to the main checkout, even for a linked worker.
    def git(path, *args):
        return subprocess.run(["git", "-C", str(path), *args], capture_output=True, timeout=1)

    result = git(workspace, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if result.returncode:
        return None
    common = Path(result.stdout.decode("utf-8").rstrip("\r\n")).resolve()
    if common.name != ".git":
        return None
    root = common.parent
    folder = root / ".council" / "agents"
    if folder.resolve() != folder:
        return None
    probes = [".council/x", ".council/agents/x.json"]
    ignored = git(root, "check-ignore", "--", *probes)
    if ignored.returncode not in (0, 1):
        ignored.check_returncode()
    return folder if ignored.stdout.decode().splitlines() == probes else None


def _warning(exc, what="agent registry unavailable"):
    with contextlib.suppress(OSError, ValueError):
        print(f"warning: {_shown(what)} ({type(exc).__name__})", file=sys.stderr)


_DAMAGED = (OSError, ValueError, KeyError, TypeError, AttributeError)


def _load(path):
    return json.loads(_patiently(path.read_bytes))


def _id(pid, created):
    return hashlib.sha256(f"{pid}:{created}".encode()).hexdigest()[:16]


def _program(executable):
    name = Path(executable).name.lower()
    return re.sub(r"\.(exe|cmd|bat)$", "", name)


def _record(folder, pid, created, host, **details):
    if not folder or created is None:
        return None
    ident = _id(pid, created)
    path = folder / f"{ident}.json"
    launcher = os.getpid()
    row = dict(id=ident, pid=pid, created=created, host=host, started_at=time.time(),
               launcher_pid=launcher, launcher_created=process.created(launcher), **details)
    if details["role"] == "chair":
        # Checkpoints update the run and member without restarting the clock
        # or turning a supervised chair into an ordinary window.
        with contextlib.suppress(*_DAMAGED):  # a missing or damaged record is simply written anew
            old = _load(path)
            row["started_at"] = float(old["started_at"])
            if old.get("session"):
                row["session"] = old["session"]
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f"{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_text(json.dumps(row), encoding="ascii")
        _patiently(lambda: os.replace(tmp, path))
    finally:
        tmp.unlink(missing_ok=True)
    return path


# One scope covers sandbox probes, retries and the final spawn, without
# changing provider callbacks or sharing metadata between concurrent tasks.
_dispatch = contextvars.ContextVar("agent_dispatch", default=None)


@contextlib.contextmanager
def dispatch(workspace, run, role, member, op=None, task_id=None, *, session=None):
    try:
        folder = _folder(workspace)
        details = dict(role=role, member=member, run=str(run) if run else None,
                       op=op and op["id"], task_id=task_id, workspace=str(workspace))
        if session:
            details["session"] = str(session)
        state = (folder, details)
    except Exception as exc:
        _warning(exc)
        state = (None, {})
    token = _dispatch.set(state)
    try:
        yield
    finally:
        _dispatch.reset(token)


@contextlib.contextmanager
def provider(pid, executable, cwd):
    path = None
    try:
        host = _program(executable)
        state = _dispatch.get()
        if state is None:
            state = (_folder(cwd), dict(role="worker", member=host, run=None,
                                        op=None, task_id=None, workspace=str(cwd)))
        folder, details = state
        if folder and pid:
            path = _record(folder, pid, process.created(pid), host, **details)
    except Exception as exc:
        _warning(exc)
        if _dispatch.get():
            _dispatch.set((None, {}))
    try:
        yield
    finally:
        if path:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                _warning(exc)


def _table():
    """PID -> (parent PID, executable name). Never collect command lines."""
    if os.name == "nt":
        import ctypes as ct
        from ctypes.wintypes import DWORD, HANDLE, BOOL

        class Entry(ct.Structure):
            _fields_ = [("size", DWORD), ("usage", DWORD), ("pid", DWORD), ("heap", ct.c_size_t),
                        ("module", DWORD), ("threads", DWORD), ("parent", DWORD), ("priority", ct.c_long),
                        ("flags", DWORD), ("exe", ct.c_wchar * 260)]

        kernel = ct.WinDLL("kernel32", use_last_error=True)
        kernel.CreateToolhelp32Snapshot.restype = HANDLE
        kernel.CloseHandle.argtypes = [HANDLE]
        for fn in (kernel.Process32FirstW, kernel.Process32NextW):
            fn.argtypes = [HANDLE, ct.POINTER(Entry)]
            fn.restype = BOOL
        snapshot = kernel.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
        if snapshot == HANDLE(-1).value:
            raise ct.WinError(ct.get_last_error())
        try:
            entry = Entry(ct.sizeof(Entry))
            rows = {}
            more = kernel.Process32FirstW(snapshot, ct.byref(entry))
            while more:
                rows[entry.pid] = (entry.parent, entry.exe)
                more = kernel.Process32NextW(snapshot, ct.byref(entry))
            if ct.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                raise ct.WinError(ct.get_last_error())
            return rows
        finally:
            kernel.CloseHandle(snapshot)
    if sys.platform.startswith("linux"):
        rows = {}
        for item in Path("/proc").iterdir():
            if item.name.isdigit():
                try:
                    name, rest = (item / "stat").read_bytes().rsplit(b") ", 1)
                    rows[int(item.name)] = (int(rest.split()[1]), os.fsdecode(name.split(b"(", 1)[1]))
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    continue
        return rows
    rows = {}
    for line in subprocess.check_output(["ps", "-axo", "pid=,ppid=,comm="], text=True, timeout=2).splitlines():
        pid, parent, command = line.split(None, 2)
        rows[int(pid)] = (int(parent), command)
    return rows


def _birth(created):
    if isinstance(created, int):
        return created
    if sys.platform.startswith("linux"):
        return int(created.rsplit(":", 1)[1])
    return time.strptime(created, "%a %b %d %H:%M:%S %Y")


def _parents(table, pid):
    child = process.created(pid)
    seen = {pid}
    while child is not None and pid in table:
        pid = table[pid][0]
        if not pid or pid in seen or pid not in table:
            break
        seen.add(pid)
        parent = process.created(pid)
        # POSIX start ticks (or ps seconds) can coincide across a fork.
        if parent is None or _birth(parent) > _birth(child) or (os.name == "nt" and parent == child):
            break
        yield pid, parent, _program(table[pid][1])
        child = parent


def chair(run, member, *, pid=None, executable=None):
    try:
        # An opened window may exit while Git is locating the registry.
        if pid is not None:
            birth, host = process.created(pid), _program(executable)
        workspace = run.parents[2]
        folder = _folder(workspace)
        if not folder:
            return
        if pid is None:
            for pid, birth, host in _parents(_table(), os.getpid()):
                if host in ("agy", "claude", "codex"):
                    break
            else:
                return
        _record(folder, pid, birth, host, role="chair", member=member, workspace=str(workspace),
                run=str(run), op=None, task_id=None)
    except Exception as exc:
        _warning(exc)


def _sessions(root):
    for file in (root / "sessions").glob("*/session.json"):
        directory = file.parent
        chairs, work = {}, set()
        try:
            state = _load(file)
            chairs = {process.token(p["key"]): p["agent"] for p in state.get("processes", []) if not p.get("work")}
            work = {process.token(p["key"]) for p in state.get("assignments", {}).values() if "key" in p}
        except _DAMAGED as exc:  # without its roles, every live host still counts as part of the session
            _warning(exc, f"cannot read {file}")
        # Detached supervisors use a fresh key on every launch. Assignment
        # hosts share this directory, but their providers are tracked separately.
        for claim in (directory / "processes").glob("*/host.json"):
            token = claim.parent.name
            try:
                if token in work or not process.running(claim.parent.parent, token):
                    continue
                host = _load(claim)
                pid, birth = host["pid"], host["created"]
                if process.created(pid) != birth:
                    continue
                row = dict(id=_id(pid, birth), pid=pid, created=birth, session=str(directory),
                           role="chair" if token in chairs else "supervisor",
                           member=chairs.get(token, "supervisor"), host="council_process",
                           run=None, task_id=None, started_at=claim.stat().st_mtime)
            except FileNotFoundError:
                continue
            except _DAMAGED as exc:
                _warning(exc, f"cannot read {claim}")
                continue
            yield row


def _checked(row, ident):
    """The record, if it has everything that listing and stopping rely on."""
    texts = [row[key] for key in ("role", "member", "host")]
    texts += [row[key] for key in ("run", "op", "task_id", "session") if row.get(key) is not None]
    if (row["id"] != ident or type(row["pid"]) is not int or type(row["launcher_pid"]) is not int
            or type(row["started_at"]) not in (int, float) or not all(isinstance(text, str) for text in texts)):
        raise ValueError("damaged agent record")
    return {"run": None, "op": None, "task_id": None, "launcher_created": None, **row}


def _live(folder):
    for path in folder.glob("*.json"):
        try:
            row = _checked(_load(path), path.stem)
            if row["created"] is None or process.created(row["pid"]) != row["created"]:
                path.unlink(missing_ok=True)
                continue
        except FileNotFoundError:  # dispatch cleanup or another reader won
            continue
        except _DAMAGED as exc:
            _warning(exc, f"skipped {path}")
            continue
        yield row


def _inventory(folder, table):
    ancestors = {pid for pid, _, _ in _parents(table, os.getpid())} | {os.getpid()}
    sessions = {r["pid"]: r for r in _sessions(folder.parent)}
    rows = {}
    now = time.time()
    for row in [*_live(folder), *sessions.values()]:
        pid = row["pid"]
        if row["role"] == "chair" and not row.get("session") and sessions:
            for parent, _, _ in _parents(table, pid):
                if parent in sessions:
                    row["session"] = sessions[parent]["session"]
                    break
        row["this_session"] = pid in ancestors
        row["age"] = max(0, int(now - row["started_at"]))
        rows[row["id"]] = row
    return rows


def _tree(pid, birth):
    table = _table()
    tree = {pid: birth}
    queue = [pid]
    for parent in queue:
        for child, (ppid, _) in table.items():
            if ppid == parent and child not in tree:
                stamp = process.created(child)
                if stamp is None:
                    continue
                if _birth(stamp) >= _birth(tree[parent]):
                    tree[child] = stamp
                    queue.append(child)
    if len(tree) > 1:
        # A PID can be reused during the scan, and POSIX parent links can change. Verify the links after
        # taking the birth stamps so a new occupant cannot inherit one. Each kill checks the birth again.
        current = _table()
        for child in queue[1:]:
            parent = table[child][0]
            if parent not in tree or current.get(child, (None,))[0] != parent:
                del tree[child]
    return tree


def _stop(row, protected):
    """`protected` maps PIDs that must survive to their IDs."""
    pid, birth = row["pid"], row["created"]
    tree = _tree(pid, birth)
    if process.created(pid) != birth:
        return "already gone"
    inside = sorted(protected[p] for p in (tree.keys() - {pid}) & protected.keys())
    if os.getpid() in tree or inside:
        return " ".join(["refused: tree includes a protected process", *inside])
    # Plain and PTY providers own a group. A chair or an in-process loop
    # may share one with unrelated commands, even our caller.
    if os.name != "nt" and row["role"] != "chair" and row["launcher_pid"] != pid:
        with contextlib.suppress(OSError):
            if os.getsid(pid) == pid and os.getsid(0) != pid and process.created(pid) == birth:
                os.killpg(pid, signal.SIGKILL)
    for child, stamp in reversed(tree.items()):
        with contextlib.suppress(OSError):
            if os.name == "nt":
                process.terminate_if_created(child, stamp)
            elif process.created(child) == stamp:
                os.kill(child, signal.SIGKILL)

    deadline = time.monotonic() + 2
    while any(process.created(child) == stamp for child, stamp in tree.items()):
        if time.monotonic() >= deadline:
            return "still running"
        time.sleep(.05)
    return "stopped"


def add_command(sub):
    parser = sub.add_parser("agents", help="List or stop local Council agents")
    parser.add_argument("--json", action="store_true")
    stop = parser.add_subparsers(dest="action").add_parser("stop", allow_abbrev=False)
    stop.add_argument("ids", nargs="*")
    stop.add_argument("--all", action="store_true")
    stop.add_argument("--dir", help="limit --all to this run directory")
    stop.add_argument("--user-confirmed", action="store_true", help="the user approved stopping a named chair")


def _run(args, core):
    if args.action and (bool(args.ids) == args.all or (args.dir is not None and not args.all)
                        or args.dir == "" or args.json):
        print("Use agents stop ID... [--user-confirmed] or agents stop --all [--dir RUN]", file=sys.stderr)
        return 2
    folder = _folder(Path.cwd())
    table = _table() if folder else {}
    rows = _inventory(folder, table) if folder else {}
    if not args.action:
        if args.json:
            print(json.dumps(list(rows.values())))
        else:
            print("ID               ROLE MEMBER HOST PID RUN TASK AGE")
            for row in rows.values():
                fields = [row[key] or "-" for key in ("id", "role", "member", "host", "pid", "run", "task_id")]
                fields.append(f"{row['age']}s")
                if row.get("session"):
                    fields.append(f"session={row['session']}")
                if row["this_session"]:
                    fields.append("this session")
                print(" ".join(map(_shown, fields)))
        return 0

    ids = args.ids
    if args.all:
        ids = [key for key, r in rows.items()
               if r["role"] in ("worker", "reviewer", "consult") and not r.get("session")
               and (not args.dir or (r["run"] and Path(r["run"]) == Path(args.dir).resolve()))]
    # A CLI's launcher script and the CLI itself can both be recorded as the chair. Naming both, confirmed, stops them.
    named = set(ids) if args.user_confirmed and not args.all else set()
    protected = {r["pid"]: key for key, r in rows.items() if r.get("session") or r["this_session"]
                 or (r["role"] == "chair" and key not in named)}
    failed = False
    for ident in ids:
        row = rows.get(ident)
        if not row:
            status = "already gone" if re.fullmatch("[a-f0-9]{16}", ident) else "refused: invalid id"
        elif row.get("session"):
            status = "refused: use " + _session_command("cancel", row["session"]) + " --user-confirmed"
        elif row["this_session"]:
            status = "refused: this session"
        elif row["role"] == "chair" and (args.all or not args.user_confirmed):
            status = "refused: name the chair and pass --user-confirmed"
        else:
            try:
                status = _stop(row, protected)
            except (OSError, subprocess.SubprocessError):
                status = "still running"
            if status in ("stopped", "already gone"):
                with contextlib.suppress(OSError):
                    (folder / f"{ident}.json").unlink(missing_ok=True)
                if row["role"] != "chair" and process.created(row["launcher_pid"]) != row["launcher_created"]:
                    hint = "operation needs chair reconcile"
                    if row["run"] and row["op"]:
                        run = Path(row["run"])
                        try:
                            hint += "\n" + core._reconcile_command(run, core.load_ledger(run), {"id": row["op"]})
                        except (core.ChairError, OSError, ValueError):
                            hint += "\n" + core.chair_command(run, "reconcile", f"--op {row['op']}")
                    print(_shown(hint, "  "))
        print(_shown(ident), _shown(status))
        failed |= status not in ("stopped", "already gone")
    return int(failed)


def run(args, core):
    try:
        return _run(args, core)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        _warning(exc)
        return 1
