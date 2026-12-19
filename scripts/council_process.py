"""Detached, one-shot session processes. Keep the state directory for the life of the session.

The host publishes an immutable claim *before* starting the command. A caller
can die on either side of that write. A stop that wins the same claim permanently
prevents launch. If the host itself dies in the launch gap the key is spent:
we cannot safely replay a possibly completed command. Use a local filesystem
with atomic hard links. The files contain identities and flags, never the
launch payload. The command itself controls what it writes to its log.

Windows requires local WMI process creation and a private kill-on-close job.
Only processes created in the job are covered (not work delegated to services).
Console break is best effort. If the host dies without reporting completion,
both its PID/creation identity and its private job must be gone to certify
exit without forcing the job. This also covers reboot.

POSIX detaches via fork and setsid. This cannot escape a service manager's
cgroup or prevent adoption by an outer subreaper. On Linux a child subreaper
tracks orphaned descendants using procfs. Elsewhere we need ps with lstart and pgid
and can verify only the original group. Descendants that change groups or
sessions between observations can escape detection on those systems. A
detected escape prevents a successful stop on that boot. POSIX has no job
kill-on-close. Losing the host without a terminal record blocks proof for the
rest of that boot, even if no descendants can be found. Only Linux can verify
a reboot by boot ID. POSIX behavior has not been verified on a POSIX system.
Neither backend protects against deliberate tampering or external launchers.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
import uuid


_WINDOWS = os.name == "nt"
_LINUX = sys.platform.startswith("linux")
_POLL = 0.05


def token(key: str) -> str:
    """Compute the process token before launch. Lowercase SHA-256 strings are reserved for tokens."""
    if re.fullmatch("[0-9a-f]{64}", key):
        return key
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _directory(folder, key):
    return Path(folder).resolve() / token(key)


def _read(directory):
    try:
        return json.loads((directory / "host.json").read_bytes())
    except FileNotFoundError:
        return None


def _claim(directory, host):
    # A partially written file can never win. There is no stale lock to steal
    # and no race between checking for an owner and replacing its record.
    tmp = directory / (uuid.uuid4().hex + ".tmp")
    try:
        with tmp.open("x", encoding="ascii") as out:
            json.dump(host, out)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(tmp, directory / "host.json")
        except FileExistsError:
            return False
        return True
    finally:
        tmp.unlink(missing_ok=True)


def start(folder, key, argv, cwd, env, *, stdin_text="", log) -> str:
    """Launch once per string key, including across simultaneous callers and retries."""
    directory = _directory(folder, key)
    directory.mkdir(parents=True, exist_ok=True)
    if _read(directory) is None:
        payload = json.dumps([[os.fsdecode(arg) for arg in argv], str(Path(cwd).resolve()),
                              dict(env), stdin_text, str(Path(log).resolve())]).encode("ascii")
        cmd = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), str(directory)]
        if _WINDOWS:
            with _launch_windows(cmd, payload):
                _await_launch(directory)
            return directory.name
        # The short-lived launcher reaps normally even for long-lived callers.
        subprocess.run(cmd, input=payload, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       start_new_session=True, check=True)
    _await_launch(directory)
    return directory.name


def _await_launch(directory):
    deadline = time.monotonic() + 20
    while not (directory / "started").exists():
        if (directory / "failed").exists():
            raise OSError("could not start command")
        host = _read(directory)
        if host and host.get("stopped"):
            raise OSError("process key was stopped before launch")
        if host and not _matches(host):
            if (directory / "started").exists():
                return
            raise OSError("process host exited during launch")
        if time.monotonic() >= deadline:
            raise TimeoutError("process host did not report launch")
        time.sleep(_POLL)


def _matches(host):
    birth = _created(host["pid"])
    return birth is not None and birth == host["created"]


def _previous_boot(host):
    if not _LINUX:
        return False
    created = host["created"]
    if not isinstance(created, str):
        return False
    boot, _, ticks = created.partition(":")
    return bool(boot and ticks.isdigit() and boot != _boot_id())


def _terminal(directory):
    return (directory / "done").is_file() or (directory / "failed").is_file()


def alive(folder, token) -> bool:
    """The host stays alive until the last descendant has exited."""
    directory = _directory(folder, token)
    host = _read(directory)
    if not host or host.get("stopped") or _terminal(directory) or _previous_boot(host):
        return False
    birth = _created(host["pid"])
    if birth is not None:
        return birth == host["created"]
    return _job_alive(host) if _WINDOWS else _session_alive(host["pid"])


def running(folder, token) -> bool:
    """Whether the command itself still runs. It may have ended and left a helper, which `stop` covers."""
    return not (_directory(folder, token) / "exited").exists() and alive(folder, token)


def _note_exit(directory, child):
    if child.poll() is None:
        return False
    (directory / "exited").touch()
    return True


def stop(folder, token, grace=5.0) -> bool:
    """Fence an unused key, or request exit, then force and verify the whole tree."""
    try:
        directory = _directory(folder, token)
        host = _read(directory)
        if host is None:
            directory.mkdir(parents=True, exist_ok=True)
            if _claim(directory, {"stopped": True}):
                return True
            host = _read(directory)  # A host or another stop won the race.
        if not isinstance(host, dict):
            return False
        if host.get("stopped") or _previous_boot(host):
            return True
        if not _terminal(directory):
            (directory / "terminate").touch()
            if not _finished(directory, host, grace):
                if _WINDOWS:
                    _force_job(directory, host)
                else:
                    (directory / "kill").touch()
                if not _finished(directory, host, 5):
                    return False
        return not (directory / "escaped").exists()
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return False


def _finished(directory, host, timeout):
    deadline = time.monotonic() + timeout
    while not _terminal(directory):
        if time.monotonic() >= deadline or not _matches(host):
            # The host may have published its result just before exiting.
            return _terminal(directory)
        time.sleep(_POLL)
    return True


def _feed(stream, data):
    # An agent need not read stdin. Never block containment on a full pipe.
    try:
        with stream:
            remaining = memoryview(data.encode("utf-8"))
            while remaining:
                remaining = remaining[stream.write(remaining):]
    except BrokenPipeError:
        pass


def _host(directory, payload):
    argv, cwd, env, stdin_text, log = json.loads(payload)
    pid = os.getpid()
    host = {"pid": pid, "created": _created(pid)}
    if _WINDOWS:
        host["job"] = "Council-" + uuid.uuid4().hex
        job = _own_job(host["job"])
        options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        if _LINUX:
            _subreaper()
        # Single-threaded at fork, including on Python 3.9/3.10.
        options = {"preexec_fn": os.setpgrp}
    if not host["created"] or not _claim(directory, host):
        return
    child = None
    try:
        if not argv:
            raise ValueError("empty command")
        with open(log, "ab", buffering=0) as output:
            child = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, bufsize=0,
                                     stdout=output, stderr=subprocess.STDOUT, **options)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        # A log close error after Popen succeeds cannot certify an empty tree.
        if child is None:
            (directory / "failed").touch()
            return
    (directory / "started").touch()
    threading.Thread(target=_feed, args=(child.stdin, stdin_text), daemon=True).start()
    if _WINDOWS:
        _watch_job(directory, job, child)
    else:
        _watch_group(directory, child)
    (directory / "done").touch()


if _WINDOWS:
    import ctypes as ct
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPVOID
    import mmap

    _kernel = ct.WinDLL("kernel32", use_last_error=True)

    def _api(name, result, *args):
        fn = getattr(_kernel, name)
        fn.restype = result
        fn.argtypes = args
        return fn

    _open_process = _api("OpenProcess", HANDLE, DWORD, BOOL, DWORD)
    _terminate_process = _api("TerminateProcess", BOOL, HANDLE, DWORD)
    _times = _api("GetProcessTimes", BOOL, HANDLE, LPVOID, LPVOID, LPVOID, LPVOID)
    _wait = _api("WaitForSingleObject", DWORD, HANDLE, DWORD)
    _close = _api("CloseHandle", BOOL, HANDLE)
    _create_job = _api("CreateJobObjectW", HANDLE, LPVOID, LPCWSTR)
    _open_job = _api("OpenJobObjectW", HANDLE, DWORD, BOOL, LPCWSTR)
    _configure = _api("SetInformationJobObject", BOOL, HANDLE, DWORD, LPVOID, DWORD)
    _assign = _api("AssignProcessToJobObject", BOOL, HANDLE, HANDLE)
    _in_job = _api("IsProcessInJob", BOOL, HANDLE, HANDLE, ct.POINTER(BOOL))
    _query = _api("QueryInformationJobObject", BOOL, HANDLE, DWORD, LPVOID, DWORD, LPVOID)
    _terminate = _api("TerminateJobObject", BOOL, HANDLE, DWORD)
    _break = _api("GenerateConsoleCtrlEvent", BOOL, DWORD, DWORD)

    class _Limits(ct.Structure):
        # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, including the nested basic limits.
        _fields_ = [("times", ct.c_longlong * 2), ("flags", DWORD),
                    ("working_sets", ct.c_size_t * 2), ("processes", DWORD),
                    ("affinity", ct.c_size_t), ("priority", DWORD), ("scheduling", DWORD),
                    ("io", ct.c_ulonglong * 6), ("memory", ct.c_size_t * 4)]

    class _Accounting(ct.Structure):
        _fields_ = [("times", ct.c_longlong * 4), ("faults", DWORD), ("total", DWORD),
                    ("active", DWORD), ("terminated", DWORD)]

    def _check(result):
        if not result:
            raise ct.WinError(ct.get_last_error())
        return result

    def _handle_creation(handle):
        times = [ct.c_ulonglong() for _ in range(4)]
        _check(_times(handle, *(ct.byref(t) for t in times)))
        result = _wait(handle, 0)
        if result == 0xffffffff:
            raise ct.WinError(ct.get_last_error())
        return times[0].value if result == 258 else None  # WAIT_TIMEOUT

    def terminate_if_created(pid, birth):
        """Check and terminate through the same handle, even if the PID is recycled."""
        handle = _check(_open_process(0x101001, False, pid))  # also PROCESS_TERMINATE
        try:
            if birth is not None and _handle_creation(handle) == birth:
                _check(_terminate_process(handle, 1))
        finally:
            _close(handle)

    def created(pid):
        handle = _open_process(0x101000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
        # Our own host is accessible. Access denied means the PID was reused.
        if not handle and ct.get_last_error() in (5, 87):
            return None
        _check(handle)
        try:
            return _handle_creation(handle)
        finally:
            _close(handle)

    def _own_job(name):
        # Enrol *ourselves* first. Even a crash inside CreateProcess cannot
        # leave a suspended or unassigned child. Keep the handle until exit.
        job = _check(_create_job(None, name))
        limits = _Limits()
        limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        _check(_configure(job, 9, ct.byref(limits), ct.sizeof(limits)))
        _check(_assign(job, -1))
        return job

    def _active(job):
        info = _Accounting()
        _check(_query(job, 1, ct.byref(info), ct.sizeof(info), None))
        return info.active

    def _job_alive(host):
        job = _open_job(4, False, host["job"])  # JOB_OBJECT_QUERY
        if not job and ct.get_last_error() == 2:
            return False
        _check(job)
        try:
            return _active(job) > 0
        finally:
            _close(job)

    def _member_handles(job, stack):
        # JobObjectBasicProcessIdList has two DWORDs followed by ULONG_PTRs.
        capacity = 16
        while True:
            header = 8 // ct.sizeof(ct.c_size_t)
            ids = (ct.c_size_t * (header + capacity))()
            if _query(job, 3, ct.byref(ids), ct.sizeof(ids), None):
                break
            if ct.get_last_error() != 234:  # ERROR_MORE_DATA
                raise ct.WinError(ct.get_last_error())
            capacity *= 2
        handles = []
        count = DWORD.from_buffer(ids, 4).value
        for pid in ids[header:header + count]:
            handle = _open_process(0x101000, False, pid)
            if not handle and ct.get_last_error() == 87:
                continue
            stack.callback(_close, _check(handle))
            member = BOOL()
            _check(_in_job(handle, job, ct.byref(member)))
            if member:
                handles.append(handle)
        return handles

    def _force_job(directory, host):
        job = _open_job(4 | 8, False, host["job"])  # QUERY | TERMINATE
        if not job and ct.get_last_error() == 2:
            # The host owns the job before publishing its claim. Once both
            # are gone, kill-on-close has ended the tree, even after a crash.
            if not _matches(host):
                (directory / "done").touch()
            return
        _check(job)
        with contextlib.ExitStack() as stack:
            stack.callback(_close, job)
            # ActiveProcesses can reach zero before the process handles
            # signal. Pin the current members through termination as well.
            handles = _member_handles(job, stack)
            _check(_terminate(job, 1))
            deadline = time.monotonic() + 5
            for handle in handles:
                if _wait(handle, max(0, int((deadline - time.monotonic()) * 1000))) != 0:
                    return
            while _active(job):
                if time.monotonic() >= deadline:
                    return
                time.sleep(_POLL)
            (directory / "done").touch()

    def _watch_job(directory, job, child):
        sent = exited = False
        while _active(job) > 1:  # includes this host
            exited = exited or _note_exit(directory, child)
            if not sent and (directory / "terminate").exists():
                _break(signal.CTRL_BREAK_EVENT, child.pid)
                sent = True
            time.sleep(_POLL)
        child.wait()

    # WMI, rather than the caller, is the parent. No user strings are
    # interpolated into PowerShell. The only command line is our own host.
    _CREATE = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$cmd = [Console]::In.ReadToEnd() | ConvertFrom-Json
$startup = New-CimInstance -ClientOnly -Namespace root/cimv2 -ClassName Win32_ProcessStartup -Property @{
    CreateFlags = [uint32]0x09000000
    ShowWindow = [uint16]0
}
$result = Invoke-CimMethod -Namespace root/cimv2 -ClassName Win32_Process -MethodName Create -Arguments @{
    CommandLine = $cmd
    ProcessStartupInformation = $startup
}
if ($result.ReturnValue -ne 0) { throw "Win32_Process.Create returned $($result.ReturnValue)" }
"""

    @contextlib.contextmanager
    def _launch_windows(cmd, payload):
        # A pagefile-backed mapping survives until the host copies the data
        # or the caller dies. A late opener of a vanished mapping sees zeros
        # and cannot claim the key. No credentials or briefs in argv or files.
        name = "Council-input-" + uuid.uuid4().hex
        with mmap.mmap(-1, len(payload), tagname=name) as data:
            data.write(payload)
            command = subprocess.list2cmdline(cmd + [name, str(len(payload))])
            ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", _CREATE],
                           input=json.dumps(command).encode("ascii"), stdout=subprocess.DEVNULL,
                           check=True, timeout=30,
                           creationflags=subprocess.CREATE_NO_WINDOW)
            yield


else:
    def _stat(pid):
        """ppid, group, session, birth (Linux start ticks), state."""
        try:
            fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            return None
        return (int(fields[1]), int(fields[2]), int(fields[3]), fields[19].decode(), fields[0])

    def _ps():
        # BSD ps calls its session field 'sess' and may print a kernel
        # address, so use the group and parent links on this backend.
        result = subprocess.check_output(["ps", "-axo", "pid=,ppid=,pgid=,stat=,lstart="],
                                         env={**os.environ, "LC_ALL": "C"}, text=True)
        rows = {}
        for line in result.splitlines():
            pid, parent, group, status, birth = line.split(None, 4)
            if not status.startswith("Z"):
                rows[int(pid)] = (int(parent), int(group), birth)
        if os.getpid() not in rows:
            raise OSError("incomplete process list")
        return rows

    def _boot_id():
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()

    def created(pid):
        if _LINUX:
            row = _stat(pid)
            if row and row[4] not in (b"Z", b"X"):
                return _boot_id() + ":" + row[3]
            return None
        row = _ps().get(pid)
        return row[2] if row else None

    def _session_alive(sid):
        if not _LINUX:
            return False
        for name in os.listdir("/proc"):
            if name.isdigit():
                row = _stat(int(name))
                if row and row[2] == sid and row[4] not in (b"Z", b"X"):
                    return True
        return False

    def _subreaper():
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
            raise OSError(ctypes.get_errno(), "cannot adopt orphaned processes")
        _children()  # Fail before claiming the key if procfs lacks this interface.

    def _children():
        # All launches come from this thread. An exited child remains
        # waitable until *we* reap it; its PID cannot be recycled meanwhile.
        pid = os.getpid()
        path = Path(f"/proc/self/task/{pid}/children")
        return [int(n) for n in path.read_bytes().split()]

    def _linux_members(directory, group, sig):
        while True:
            try:
                if os.waitpid(-1, os.WNOHANG)[0] == 0:
                    break
            except ChildProcessError:
                return False  # authoritative: no children or adopted orphans
        members = False
        for pid in _children():
            row = _stat(pid)
            if not row or row[0] != os.getpid():
                continue
            if row[1] == group and row[2] == os.getpid():
                members = True
            else:
                (directory / "escaped").touch()
                if sig:
                    os.kill(pid, sig)
        if members and sig:
            os.killpg(group, sig)
        return True

    def _other_members(directory, child, sig, strays):
        # `strays` remembers descendants in other groups, such as a CLI in a session of its own. That is no
        # escape while their parents live. Once orphaned they are followed by PID and birth, but not certified.
        child.poll()
        rows = _ps()
        # A new group leader with the same PID cannot be our orphan.
        if child.returncode is not None and child.pid in rows:
            (directory / "escaped").touch()
            return False
        tree = {child.pid} if child.returncode is None else set()
        members = {pid for pid, (_, group, _) in rows.items() if group == child.pid}
        tree.update(members)

        def add_descendants():
            while more := {pid for pid, (parent, _, _) in rows.items() if parent in tree} - tree:
                tree.update(more)
        add_descendants()
        if orphans := {pid for pid, birth in strays.items() if pid in rows and rows[pid][2] == birth} - tree:
            (directory / "escaped").touch()
            tree.update(orphans)
            add_descendants()
        outside = tree - members
        strays.update((pid, rows[pid][2]) for pid in outside if pid in rows)
        if sig and child.pid in outside:
            child.send_signal(sig)
        if members and sig:
            os.killpg(child.pid, sig)
        for pid in outside - {child.pid} if sig == signal.SIGKILL else orphans if sig else ():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, sig)  # a polite request goes to their parents, which stop them in good order
        return bool(tree)

    def _watch_group(directory, child):
        polite = exited = False
        strays = {}
        while True:
            sig = None
            if (directory / "kill").exists():
                sig = signal.SIGKILL
            elif not polite and (directory / "terminate").exists():
                sig = signal.SIGTERM
                polite = True
            try:
                if _LINUX:
                    running = _linux_members(directory, child.pid, sig)
                else:
                    running = _other_members(directory, child, sig, strays)
            except ProcessLookupError:  # exited between observation and signal
                continue
            if not running:
                child.wait()
                return
            exited = exited or _note_exit(directory, child)
            time.sleep(_POLL)


_created = created  # compatibility with existing session clients


if __name__ == "__main__":
    if _WINDOWS:
        with mmap.mmap(-1, int(sys.argv[3]), tagname=sys.argv[2]) as mapping:
            if not mapping[0]:  # caller exited or another host already won
                sys.exit(0)
            request = mapping[:]
    else:
        request = sys.stdin.buffer.read()
        if os.fork():
            os._exit(0)
        os.setsid()
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    _host(Path(sys.argv[1]), request)
