"""Runs a command the human configured for one repo (`rex.repos.<repo>`), with no shell, and ends all of it when it takes too long."""
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import time

GRACE = 2.0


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


def _end(proc):
    """Its whole process group, which it leads: what it started goes too. It is reaped last, so the group's id stays its own."""
    if proc.pid <= 1:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):  # macOS says EPERM for a group with only a zombie left
            pass
        if sig == signal.SIGTERM:
            time.sleep(GRACE)
    try:
        proc.wait(GRACE)
    except subprocess.TimeoutExpired:
        pass


def run(command, args, cwd, timeout) -> tuple:
    """(its exit code, the last line it said); (None, why) when it didn't start or took too long. Its output goes to a file, as a
    pipe would stay open as long as anything it left running."""
    try:
        words = argv(command)
    except ValueError as exc:
        return None, f"can't be read: {exc}"
    with tempfile.TemporaryFile() as out:
        try:
            proc = subprocess.Popen([*words, *args], cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        except OSError as exc:
            return None, f"did not start: {exc}"
        try:
            code = proc.wait(timeout)
        except subprocess.TimeoutExpired:
            _end(proc)
            return None, f"gave no answer in {timeout} s"
        except BaseException:  # Ctrl-C doesn't reach a session of its own
            _end(proc)
            raise
        out.seek(0)
        said = out.read().decode("utf-8", "replace").strip().splitlines()
        return code, said[-1].strip()[:300] if said else ""


def failure(code, said) -> str:
    if code is None:
        return said
    return f"exited {code}" + (f": {said}" if said else "")
