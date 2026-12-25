"""What the kernel says of this user's processes and this Mac's memory, asked directly (libproc, sysctl): no `ps` is started, so a look
every two seconds costs next to nothing and still answers when the Mac can hardly start a process. Reads only, bar `hold`, which
limits the process that calls it.

A process is a pid and its `unique`: a number the kernel gives each process once and never again until the Mac restarts. `parent_unique`
is that of whoever started it, and stays when that one is gone and the process now belongs to pid 1: a detached copy still names who
started it, until it runs another program itself (exec), which from then on names pid 1.
"""
import ctypes
import os
import struct
from collections import namedtuple

from athena.kernel import config

Proc = namedtuple("Proc", "pid ppid unique parent_unique stopped zombie name")

_LISTPIDS_RUID, _SHORT_INFO, _UNIQUE_INFO, _COALITION_INFO, _RUSAGE_V2 = 5, 13, 17, 20, 2  # sys/proc_info.h, sys/resource.h
_SSTOP, _SZOMB = 4, 5
_KERN, _KERN_PROCARGS2 = 1, 49
_libproc = _libc = None


def _kernel():
    """Loaded on first use: most commands never look."""
    global _libproc, _libc
    if _libproc is None:
        _libc = ctypes.CDLL(None, use_errno=True)
        _libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    return _libproc, _libc


def pids() -> list:
    """Every process of this user, the ones the kernel counts against RLIMIT_NPROC. [] when it won't say."""
    libproc, _ = _kernel()
    room = 4096
    while True:
        found = (ctypes.c_int * room)()
        size = libproc.proc_listpids(_LISTPIDS_RUID, os.getuid(), found, ctypes.sizeof(found))
        if size < ctypes.sizeof(found):
            return [pid for pid in found[:max(size, 0) // 4] if pid > 0]
        room *= 2


def look(pid):
    """This process now, or None when it is gone or not ours to see."""
    libproc, _ = _kernel()
    short, unique = ctypes.create_string_buffer(64), (ctypes.c_uint64 * 7)()
    if libproc.proc_pidinfo(pid, _SHORT_INFO, 1, short, 64) != 64 or libproc.proc_pidinfo(pid, _UNIQUE_INFO, 1, unique, 56) != 56:
        return None
    _, ppid, _, status = struct.unpack_from("4I", short.raw)
    name = short.raw[16:32].split(b"\0")[0].decode(errors="replace")
    return Proc(pid, ppid, unique[2], unique[3], status == _SSTOP, status == _SZOMB, name)


def same(proc):
    """`proc` as it is now, or None: gone, or its pid is another process's. Asked right before every signal."""
    now = look(proc.pid) if proc.pid > 1 else None
    return now if now is not None and now.unique == proc.unique else None


def coalition(pid) -> int:
    """The group launchd started a process in, which all it starts stays in, detached and re-exec'd too. An app opened with `open` gets one
    of its own, though it carries the environment of whoever opened it. 0 when unread."""
    libproc, _ = _kernel()
    info = (ctypes.c_uint64 * 5)()
    return info[0] if libproc.proc_pidinfo(pid, _COALITION_INFO, 0, info, 40) == 40 else 0


def footprint(pid) -> int:
    """The memory a process is charged for, in bytes, compressed and swapped included, as Activity Monitor's column. 0 unread."""
    libproc, _ = _kernel()
    usage = (ctypes.c_uint64 * 64)()
    return 0 if libproc.proc_pid_rusage(pid, _RUSAGE_V2, ctypes.byref(usage)) else usage[9]  # after the 16-byte uuid, ri_phys_footprint


def arguments(pid) -> tuple:
    """(argv, environment) of a process of ours, ([], {}) when it won't say. macOS hides the environment of its own programs
    (/bin/sh, /bin/sleep), so an empty one proves nothing."""
    _, libc = _kernel()
    size = ctypes.c_size_t(1 << 20)
    raw = ctypes.create_string_buffer(size.value)
    if libc.sysctl((ctypes.c_int * 3)(_KERN, _KERN_PROCARGS2, pid), 3, raw, ctypes.byref(size), None, ctypes.c_size_t(0)) or size.value < 4:
        return [], {}
    data = raw.raw[:size.value]
    count = struct.unpack_from("i", data)[0]
    words = data[4:].split(b"\0", 1)[-1].lstrip(b"\0").split(b"\0")  # after the program's path and its padding
    text = [word.decode(errors="replace") for word in words]
    return text[:count], dict(word.split("=", 1) for word in text[count:] if "=" in word)


def sysctl(name):
    """A number the kernel keeps, or None. Of a time, its seconds."""
    _, libc = _kernel()
    value, size = (ctypes.c_uint64 * 2)(), ctypes.c_size_t(16)
    return None if libc.sysctlbyname(name.encode(), value, ctypes.byref(size), None, ctypes.c_size_t(0)) else value[0]


def boot() -> str:
    """This run of the Mac, from one start to the next: a pid or a `unique` on record means nothing in another. "" when unread."""
    _, libc = _kernel()
    value, size = ctypes.create_string_buffer(64), ctypes.c_size_t(64)
    return "" if libc.sysctlbyname(b"kern.bootsessionuuid", value, ctypes.byref(size), None, ctypes.c_size_t(0)) else value.value.decode(errors="replace")


def memory() -> tuple:
    """(percent free, the Mac's bytes). The percent is the one `memory_pressure` prints; None when unread."""
    return sysctl("kern.memorystatus_level"), sysctl("hw.memsize") or 0


def margin(key) -> int:
    """How many processes past those running a config key allows; 0 is off. A value that is no count is the default: a typo must not
    turn a guard off."""
    value = config.rex(key)
    if value is False or value == 0:
        return 0
    return value if type(value) is int and value > 0 else config.REX_DEFAULTS[key]


def ceiling(more) -> int:
    """The process limit for something that may start `more` past what runs now, never above the one this process is already under.
    0: no limit to set. The kernel counts all of the user's processes against it, whoever started them."""
    if more <= 0:
        return 0
    import resource
    running = len(pids())
    if not running:
        return 0
    allowed, hard = running + more, resource.getrlimit(resource.RLIMIT_NPROC)[1]
    return allowed if hard == resource.RLIM_INFINITY else min(allowed, hard)


def hold(limit):
    """Puts this process, and all it will ever start, detached or not, under `limit`. Soft and hard, so none of them can raise it."""
    import resource
    try:
        resource.setrlimit(resource.RLIMIT_NPROC, (limit, limit))
    except (OSError, ValueError):
        pass  # the command matters more than its limit: it runs on under the one it had
