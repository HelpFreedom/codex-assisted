"""Identify task sessions and signal only processes that still belong to them."""

from dataclasses import dataclass
import errno
from functools import cache
import os
from pathlib import Path
import signal
import time

from .storage import Unavailable


@dataclass(frozen=True)
class Process:
    pid: int
    session: int
    start: str


@cache
def identity_scope():
    try:
        namespace = os.readlink("/proc/self/ns/pid")
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError as exc:
        raise Unavailable("process_state_unavailable", str(exc)) from exc
    return f"{boot}:{namespace}"


def inspect(pid):
    if not pid:
        return None
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
        if fields[0] not in ("Z", "X"):
            return Process(pid, int(fields[3]), fields[19])
    except (FileNotFoundError, ProcessLookupError) as exc:
        if not Path("/proc/self/stat").is_file():
            raise Unavailable("process_state_unavailable", str(exc)) from exc
    except (OSError, ValueError, IndexError) as exc:
        raise Unavailable("process_state_unavailable", str(exc)) from exc
    return None


def members(session, *, exclude=None):
    result = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        pid = int(entry.name)
        if pid == exclude:
            continue
        try:
            process = inspect(pid)
        except Unavailable:
            try:
                owner = entry.stat().st_uid
            except FileNotFoundError:
                continue
            if owner == os.getuid():
                raise
            continue
        if process is not None and process.session == session:
            result.append(process)
    return result


def send(process, sig):
    if inspect(process.pid) != process:
        return
    if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
        try:
            fd = os.pidfd_open(process.pid)
        except ProcessLookupError:
            return
        except OSError:
            # The process may run on a kernel or under a policy without pidfd.
            pass
        else:
            try:
                if inspect(process.pid) == process:
                    signal.pidfd_send_signal(fd, sig)
            except ProcessLookupError:
                return
            except OSError as exc:
                if exc.errno not in (errno.ENOSYS, errno.EPERM, errno.EACCES, errno.EINVAL):
                    raise
            else:
                return
            finally:
                os.close(fd)
    if inspect(process.pid) == process:
        try:
            os.kill(process.pid, sig)
        except ProcessLookupError:
            pass


GRACE_SECONDS = 3


def stop(session, reap):
    if session != os.getpid():
        raise Unavailable("worker_session_required", "Refusing to stop processes outside the worker's own session")
    deadline = time.monotonic() + GRACE_SECONDS
    signaled = set()
    while True:
        reap()
        active = members(session, exclude=os.getpid())
        if not active:
            return
        force = time.monotonic() >= deadline
        for process in active:
            if force or process not in signaled:
                send(process, signal.SIGKILL if force else signal.SIGTERM)
                signaled.add(process)
        time.sleep(0.05)
