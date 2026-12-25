"""A few slots for heavy work across every session (`rex.heavy_slots`, one unless config says more), first come, first served, and
none while the Mac is short of room: builds and test runs took it down.

Each `athena heavy` holds a flock on its own ticket in run/heavy/ from the moment it waits until its command ends, so the kernel
says who is alive. A dead one's ticket counts for nothing, unless the command it started, by its pid and start time, runs on. Tickets are read and changed only under GATE, so a start sees every
start before it. FIRST is the one lock 1.0.3 and older take: the last free slot always needs it, so an older `athena heavy`, still
running or waiting after an install, takes one of the slots and never one more.
"""
import contextlib
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import time

from athena.kernel import agents, budget, caps, config, procs, store

SUMMARY = "run a heavy command in one of the slots, in turn, when the Mac has room"
GAVE_UP = 75
POLL = 1.0
GATE, FIRST = "locks/heavy-queue.lock", "locks/heavy.lock"
STALE = 30.0  # a waiter that has not looked for this long is suspended: it keeps its place, and holds up nobody
SETTLE = 30.0  # until then a started command may not show in the readings, so it counts on top of them
GATE_WAIT = 5.0  # GATE is held for milliseconds; held longer, by one suspended just then, a try ends and says so
OLD_POLL = 3.0  # an older athena looks every 2 s: a free FIRST is left to one that waits for this long
_OLDER = re.compile(r"sys\.exit\(main\(\)\) \S+ heavy (?!--status|-h)(.*)$")

_STATE_DIR = re.compile(r" ATHENA_STATE_DIR=(.*?)(?= [A-Za-z_][A-Za-z0-9_]*=|$)")


def uptime() -> float:
    """One clock for every process, which stands still while the Mac sleeps. time.monotonic() isn't: Python 3.9 starts it with each process."""
    return time.clock_gettime(time.CLOCK_UPTIME_RAW)


class NotStarted(Exception):
    """The command itself can't run."""


class QueueHeld(Exception):
    """Nobody can look at the queue now, so nothing may start on a guess."""


@contextlib.contextmanager
def _gate():
    """Tries again and again rather than waiting in flock: macOS hands a lock to a suspended waiter, and everyone behind it hangs."""
    end = time.monotonic() + GATE_WAIT
    while True:
        with store.locked(GATE, blocking=False) as mine:
            if mine:
                yield
                return
        if time.monotonic() >= end:
            raise QueueHeld("another athena heavy holds the queue and is not letting go: it may be suspended")
        time.sleep(0.02)


def _folder() -> str:
    try:
        return os.getcwd()
    except OSError:
        return "a deleted folder"


def slots() -> int:
    value = config.rex("heavy_slots")
    return value if type(value) is int and value > 0 else 1


def command_env(count, env=None) -> dict:
    """With several slots, Go's share of the cores is one slot's: it starts as many compilers and tests at once as GOMAXPROCS says.
    A smaller one already set stays."""
    env = dict(os.environ if env is None else env)
    if count > 1:
        share = max(1, (os.cpu_count() or 1) // count)
        had = env.get("GOMAXPROCS", "")
        if not (had.isdigit() and 0 < int(had) <= share):
            env["GOMAXPROCS"] = str(share)
    return env


def _start(command, count) -> tuple:
    """The command, and the process limit it runs under (0: none), which everything it starts inherits: macOS then refuses a program
    that multiplies, its detached copies too, long before the Mac is full of them."""
    limit = procs.ceiling(procs.margin("heavy_processes"))
    return subprocess.Popen(command, env=command_env(count), preexec_fn=(lambda: procs.hold(limit)) if limit else None), limit


def _at_limit(limit) -> str:
    """What to say of a command that failed while the Mac runs as many processes as its limit allows; "" when it isn't that."""
    running = len(procs.pids()) if limit else 0
    if not limit or running < limit - 10:
        return ""
    return (f"the command ended at its process limit: {running} of your processes run and it could start none past {limit}. Something it "
            "started may still be running and multiplying. rex.heavy_processes in config sets how many it may add")


def _alive(path) -> bool:
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except OSError:
        return True
    finally:
        os.close(fd)


def _started_at(pid) -> str:
    """When this process started, in one fixed form for every caller; "" when `ps` can't say."""
    lines = _ps("-o", "lstart=", "-p", str(pid), env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    return " ".join(lines[0].split()) if lines else ""


def _runs_on(ticket) -> bool:
    """Whether the command of a killed `athena heavy` still runs. Only a pid that is gone, or is another process by now, says no."""
    pid = ticket.get("child")
    if not isinstance(pid, int) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass
    now = _started_at(pid)
    return not now or not ticket.get("child_started") or now == ticket["child_started"]


def _tickets() -> list:
    """The living, in the order they came; a dead one's ticket goes, or, when it ran as the Mac went down, is put aside for the crash
    report (caps/crash.py). Under GATE."""
    up_since = procs.sysctl("kern.boottime") or 0
    out = []
    for path in sorted(store.path("run", "heavy").glob("*.json")):
        ticket = {**store.read_dict(path), "seq": int(path.stem)}
        if _alive(path):
            out.append(ticket)
        elif _runs_on(ticket):
            out.append({**ticket, "alone": True, "first": False})  # FIRST went with its `athena heavy`
        else:
            with contextlib.suppress(OSError):
                if isinstance(ticket.get("started"), (int, float)) and ticket["started"] < up_since:
                    os.replace(path, store.ensure("run", "heavy-before") / path.name)
                else:
                    path.unlink()
    return out


def queue() -> list:
    with _gate():
        return _tickets()


class _Ticket:
    def __init__(self, command):
        self.record = {"who": os.environ.get("ATHENA_WORKER") or _folder(), "pid": os.getpid(), "since": time.time(), "beat": uptime(),
                       "command": " ".join(shlex.join(command).split())[:300]}
        with _gate():
            folder = store.ensure("run", "heavy")
            self.seq = max((int(p.stem) for p in folder.glob("*.json")), default=0) + 1
            self.path = folder / f"{self.seq:08d}.json"
            self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.put()
            except BaseException:
                self.close()
                raise

    def put(self, **fields):
        """In place, as the lock is on this very file."""
        self.record.update(fields)
        data = json.dumps(self.record).encode()
        os.pwrite(self.fd, data, 0)
        os.ftruncate(self.fd, len(data))

    def close(self):
        with contextlib.suppress(OSError):
            self.path.unlink()
        os.close(self.fd)


def _waiting(tickets, seq) -> list:
    now = uptime()
    return [t for t in tickets if t["seq"] < seq and not t.get("started") and now - float(t.get("beat") or 0) <= STALE]


def ahead(seq) -> list:
    return _waiting(queue(), seq)


def just_started(tickets, now) -> int:
    return sum(1 for t in tickets if t.get("started") and now - float(t.get("settling") or 0) <= SETTLE)


def _first_free() -> bool:
    with store.locked(FIRST, blocking=False) as free:
        return bool(free)


def _ps(*args, env=None) -> list:
    """Any process's arguments can hold bytes that are no text, and none of them may stop a start."""
    try:
        return subprocess.run([agents._ps_program(), *args], capture_output=True, text=True,
                              errors="replace", timeout=10, env=env).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return []


def _elsewhere(pids) -> set:
    """Those with another state dir, such as a test suite's: they use other locks. `ps` puts the environment after the arguments. One
    whose environment it doesn't show stays."""
    ours, found = os.path.realpath(store.state_dir()), set()
    for line in _ps("eww", "-o", "pid=,command=", "-p", ",".join(map(str, pids))) if pids else ():
        pid, _, rest = line.strip().partition(" ")
        if pid.isdigit() and " PATH=" in rest:
            named = _STATE_DIR.findall(rest)
            theirs = named[-1] if named else store.DEFAULT_STATE
            if os.path.realpath(os.path.expanduser(theirs)) != ours:
                found.add(int(pid))
    return found


def _older(tickets) -> list:
    """The `athena heavy` processes with no ticket, so an older athena's: {pid, up, command, busy}. Only `ps` knows them."""
    known = {t.get("pid") for t in tickets} | {os.getpid()}
    found, parents = [], set()
    for line in _ps("-axo", "pid=,ppid=,etime=,command="):
        parts = line.split(None, 3)
        if len(parts) < 4 or not (parts[0].isdigit() and parts[1].isdigit()):
            continue
        if not parts[3].startswith("memory_pressure"):  # its look for room, not its command
            parents.add(int(parts[1]))
        match = _OLDER.search(parts[3])
        if match and int(parts[0]) not in known:
            found.append({"pid": int(parts[0]), "up": parts[2], "command": match.group(1).split("-- ", 1)[-1][:300]})
    others = _elsewhere([o["pid"] for o in found])
    return [{**o, "busy": o["pid"] in parents} for o in found if o["pid"] not in others]


class _Turn:
    """One `athena heavy` waiting for its slot. `held` keeps FIRST, if its slot is that one, until its command ends."""

    def __init__(self, ticket, held):
        self.ticket, self.held, self.free_since, self.command = ticket, held, None, None

    def take(self, count, start) -> str:
        """Why it can't start yet, or "" once it has its slot and `start()` has made its command."""
        with _gate():
            now = uptime()
            self.ticket.put(beat=now)
            tickets = _tickets()
            running = [t for t in tickets if t.get("started")]
            busy = f"{'the heavy slot is' if count == 1 else f'all {count} heavy slots are'} taken (athena heavy --status)"
            before = _waiting(tickets, self.ticket.seq)
            if before:
                return f"{len(before)} ahead of it for a heavy slot (athena heavy --status)"
            free = _first_free()
            older_runs = not free and not any(t.get("first") for t in running)
            needs_first = sum(1 for t in running if not t.get("first")) >= count - 1
            if len(running) + older_runs >= count or (needs_first and not free):
                self.free_since = None
                return busy
            short = budget.over(starting=just_started(running, now) + older_runs)
            if short:
                self.free_since = None
                return "; ".join(short)
            if needs_first:
                self.free_since = self.free_since or now
                if now - self.free_since < OLD_POLL and any(not o["busy"] for o in _older(tickets)):
                    return "the free heavy slot is left to an older athena's command, which came first"
            if needs_first:
                with contextlib.ExitStack() as taken:
                    if not taken.enter_context(store.locked(FIRST, blocking=False)):
                        return busy
                    self.held.push(taken.pop_all())
            self.ticket.put(started=time.time(), settling=uptime(), first=needs_first)
            try:
                self.command = start()
            except OSError as exc:
                raise NotStarted(str(exc))
            self.ticket.put(child=self.command.pid)
            self.ticket.put(child_started=_started_at(self.command.pid))
            return ""


def _ago(then) -> str:
    seconds = max(0, int(time.time() - float(then or 0)))
    return f"{seconds}s" if seconds < 60 else f"{seconds // 60}m" if seconds < 3600 else f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


def _status() -> int:
    with _gate():
        tickets, free = _tickets(), _first_free()
    older = _older(tickets)
    running = [t for t in tickets if t.get("started")]
    waiting = [t for t in tickets if not t.get("started")]
    older_runs = not free and not any(t.get("first") for t in running)
    holder = next((o for o in older if o["busy"]), None) if older_runs else None
    older_waits = [o for o in older if o is not holder]
    count = slots()
    print(f"{len(running) + older_runs} of {count} slot{'' if count == 1 else 's'} in use, {len(waiting) + len(older_waits)} waiting")

    def line(word, t):
        since = float(t.get("started") or t.get("since") or 0)
        idle = "  (suspended)" if word == "waits" and uptime() - float(t.get("beat") or 0) > STALE else ""
        idle = "  (its athena heavy was killed)" if t.get("alone") else idle
        print(f"{word}  {t.get('who', '?'):<16}  pid {t.get('child') if t.get('alone') else t.get('pid')}  since {time.strftime('%H:%M:%S', time.localtime(since))} ({_ago(since)})"
              f"{idle}  {t.get('command', '')}")

    def older_line(word, o):
        print(f"{word}  {'an older athena':<16}  pid {o['pid']}  started {o['up']} ago  {o['command']}")

    for t in running:
        line("holds", t)
    if holder:
        older_line("holds", holder)
    elif older_runs:
        print("holds  an older athena  (ps does not show which)")
    for o in older_waits:
        older_line("waits", o)
    for t in waiting:
        line("waits", t)
    return 0


def _configure(p):
    p.add_argument("--wait", type=float, default=1800.0, help="seconds to wait for a slot and for room")
    p.add_argument("--status", action="store_true", help="who holds a slot, since when and with what, and who waits")
    p.add_argument("command", nargs="*", help="the command, after --")


def _run(args):
    if args.status:
        try:
            return _status()
        except QueueHeld as exc:
            print(f"athena: {exc}", file=sys.stderr)
            return 1
    if not args.command:
        print("athena: no command: athena heavy [--wait <seconds>] -- <command>, or athena heavy --status", file=sys.stderr)
        return 2
    deadline = time.monotonic() + args.wait
    with contextlib.ExitStack() as held:
        turn, limit = None, 0

        def start():
            nonlocal limit
            command, limit = _start(args.command, count)
            return command

        while True:
            config.refresh()
            count = slots()
            try:
                if turn is None:
                    ticket = _Ticket(args.command)
                    held.callback(ticket.close)
                    turn = _Turn(ticket, held)
                why = turn.take(count, start)
            except QueueHeld as exc:
                why = str(exc)
            except NotStarted as exc:
                print(f"athena: {args.command[0]} did not start: {exc}", file=sys.stderr)
                return 127
            if not why:
                break
            left = deadline - time.monotonic()
            if left <= 0:
                print(f"athena: gave up after {args.wait:.0f}s: {why}", file=sys.stderr)
                return GAVE_UP
            time.sleep(min(POLL, left))
        with turn.command as command:
            try:
                code = command.wait()
                why = _at_limit(limit) if code else ""
                if why:
                    print(f"athena: {why}", file=sys.stderr)
                return code
            except BaseException:  # Ctrl-C: as subprocess.call does
                command.kill()
                raise


def commands():
    return {"heavy": caps.Command(SUMMARY, _configure, _run)}
