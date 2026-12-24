"""Runs a command the human configured for one repo (`rex.repos.<repo>`), with no shell, and ends all of it when it takes too long."""
import fcntl
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from collections import namedtuple

GRACE = 2.0
OUTPUT_CAP, TAIL = 1 << 20, 1 << 13  # bytes: what an output file may hold while the command runs, and how much of its end is read
LOOK = 0.2
Ran = namedtuple("Ran", "code line why")  # code None: it didn't start or took too long; line: the last on its stdout; why: its failure


def argv(command) -> list:
    """ValueError for one that can't be read. A path is a full one: which folder a relative one starts from is anyone's guess."""
    if not isinstance(command, str):
        raise ValueError("it is not text")
    words = shlex.split(command)
    if not words:
        raise ValueError("it is empty")
    words[0] = os.path.expanduser(words[0])
    if "/" in words[0] and not os.path.isabs(words[0]):
        raise ValueError(f"{words[0]} is a relative path")
    return words


def problem(command) -> str:
    """Why it can't run, or ""."""
    try:
        program = argv(command)[0]
    except ValueError as exc:
        return f"can't be read: {exc}"
    return "" if shutil.which(program) else f"{program} is missing or not executable"


def _signal(group, sig) -> bool:
    try:
        os.killpg(group, sig)
        return True
    except (ProcessLookupError, PermissionError):  # macOS says EPERM for a group with only a zombie left
        return False


def _end(proc):
    """Its whole process group, which it leads: what it started goes too. It is reaped last, so the group's id stays its own."""
    if proc.pid <= 1:
        return
    try:
        if _signal(proc.pid, signal.SIGTERM):
            time.sleep(GRACE)
    finally:  # a second Ctrl-C cuts the wait short, not this
        _signal(proc.pid, signal.SIGKILL)
    try:
        proc.wait(GRACE)
    except subprocess.TimeoutExpired:
        pass


def _end_what_it_left(group):
    """What a command that failed still has running would write on where git works next. The id is the group's while one is in it."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if group <= 1 or not _signal(group, 0):
            return
        _signal(group, sig)
        time.sleep(min(GRACE, 0.3) if sig == signal.SIGTERM else 0)


def _tail(out) -> bytes:
    out.seek(max(0, out.seek(0, os.SEEK_END) - TAIL))
    return out.read()


def _last_line(out, before=b"") -> str:
    """Of its end alone, however much there is; `before` is the end of what was cut."""
    said = (before + _tail(out)).decode("utf-8", "replace").strip().splitlines()
    return "".join(c for c in said[-1].strip() if c.isprintable())[:300] if said else ""


def _wait(proc, timeout, files) -> dict:
    """{file: the end of what was cut from it}, once it ended; subprocess.TimeoutExpired past `timeout`. A file over OUTPUT_CAP is cut
    to nothing, and as it is only ever appended to, the command writes on from its start."""
    end, cut = time.monotonic() + timeout, {}
    while True:
        left = end - time.monotonic()
        try:
            proc.wait(max(0, min(LOOK, left)))
            return cut
        except subprocess.TimeoutExpired:
            if left <= LOOK:
                raise
        for file in files:
            if os.fstat(file.fileno()).st_size > OUTPUT_CAP:
                cut[file] = _tail(file)
                os.ftruncate(file.fileno(), 0)


def run(command, args, cwd, timeout, fine=(0,), check=None) -> Ran:
    """`fine` are the exit codes that are no failure, unless `check()` then says why it is one all the same. Its output
    goes to files, as a pipe would stay open as long as anything it left running."""
    try:
        words = argv(command)
    except ValueError as exc:
        return Ran(None, "", f"can't be read: {exc}")
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        for file in (out, err):
            fcntl.fcntl(file, fcntl.F_SETFL, fcntl.fcntl(file, fcntl.F_GETFL) | os.O_APPEND)
        try:
            proc = subprocess.Popen([*words, *args], cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True)
        except OSError as exc:
            return Ran(None, "", f"did not start: {exc}")
        try:
            cut = _wait(proc, timeout, (out, err))
        except subprocess.TimeoutExpired:
            _end(proc)
            return Ran(None, "", f"gave no answer in {timeout} s")
        except BaseException:  # Ctrl-C doesn't reach a session of its own
            _end(proc)
            raise
        code, line = proc.returncode, _last_line(out, cut.get(out, b""))
        if code in fine:
            why = check() if check else ""
        else:
            said = _last_line(err, cut.get(err, b"")) or line
            why = f"exited {code}" + (f": {said}" if said else "")
        if why:
            _end_what_it_left(proc.pid)
        return Ran(code, line, why)
