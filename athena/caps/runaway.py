"""The runaway stop: a small process of its own, launchd's, that looks at every worker's processes each two seconds. When one worker's
multiply past a limit, or eat the memory the Mac runs out of, it freezes them (SIGSTOP) and the watch tells HQ, once. It never kills:
`athena runaway release <w>` lets them go on, `athena runaway kill <w>` ends them, and which is HQ's to say.

It signals only what it has proved came from a worker's Claude:
- the Claude itself is the pid its launcher recorded, still under `--name <worker>` and `ATHENA_WORKER=<worker>`. It is never frozen;
- anything whose parents lead back to it, by numbers the kernel never gives twice and keeps when a process is detached (kernel/procs.py);
- a process whose parent was gone before anyone saw it, when its environment carries that worker's name and that very Claude's own Rex
  pane. macOS hides the environment of its own programs, so a detached /bin/sh may stay unproven.
Either way it must also run in that Claude's own coalition (procs.coalition): an app a worker opened carries the worker's environment and is
the human's all the same. What isn't proved is left alone, and HQ is told of it when it multiplies or holds the memory. athena's own commands are never frozen:
one may hold a lock every session waits for.
"""
import _posixshmem  # multiprocessing.shared_memory's own, without the process that module starts to clean up
import collections
import hashlib
import json
import mmap
import os
import re
import resource
import signal
import subprocess
import time

from athena.cli import UserError
from athena.kernel import agents, caps, config, procs, sandbox, store, world

SUMMARY = "freeze a worker's processes when they multiply or take the Mac's memory, and tell HQ"
EVERY = 2.0
BEAT_EVERY = 30.0
STALE = 180
RECORD = "runaway.json"
BEAT = ("run", "runaway-beat.json")
LOCK, GUARD = "locks/runaway.lock", "locks/runaway-guard.lock"
HOLDS = 0.2            # of the Mac's memory: under this no worker is the one to freeze for it
FALLING = 10.0         # seconds the fall of free memory is measured over
FALL_AHEAD = 20.0      # memory that would be at the floor within this is falling fast
FALL_BELOW = 50        # percent free: above it a fast fall is only a big program starting
REMEMBER = 60.0        # seconds a process that ended still names whose its children are
RELEASED_FOR = 600.0   # seconds a worker HQ released is not frozen again for the same memory
TELL_AGAIN = 3600.0    # an unproven runaway is told once in this
SHARED_SIZE = 1 << 20  # some 40,000 frozen processes
ROUNDS = 40            # looks for what was started while the rest was being frozen
SHELLS = frozenset({"bash", "dash", "ksh", "sh", "zsh"})
SERVERS = frozenset({"rex", "launchd"})  # what one of these starts belongs to its own pane or job, whoever started the server
ATHENA = "from athena.cli import main"   # in the command line of every athena process (bin/athena)
WHY_COUNT, WHY_LOW, WHY_FALLING = "too many processes", "memory low", "memory falling fast"

Root = collections.namedtuple("Root", "name block proc pi")


def program(name) -> str:
    """A process's name in the few letters a line to HQ may carry: the worker chose it."""
    return re.sub(r"[^A-Za-z0-9._+-]+", "-", str(name))[:16].strip("-") or "unnamed"


def _gb(size) -> float:
    return round(size / (1 << 30), 1)


def _joined(before, row) -> dict:
    """More of the same worker's, frozen after `before`: HQ has been told of that, and has not said yet."""
    if not before or before.get("boot") != row["boot"]:
        return row
    return {**before, "count": before["count"] + row["count"], "bytes": before["bytes"] + row["bytes"], "pids": before["pids"] + row["pids"]}


def is_athena(proc) -> bool:
    return any(ATHENA in word for word in procs.arguments(proc.pid)[0])


def is_claude_of(proc, name) -> bool:
    """Whether this is `name`'s own Claude or Pi, by what it was started as. Pi's title hides its flags, and both its files outlive it, over a
    restart of the Mac too: the pid on record must still be a Pi's."""
    words, env = procs.arguments(proc.pid)
    if any(w == "--name" and following == name for w, following in zip(words, words[1:])) and env.get("ATHENA_WORKER") == name:
        return True
    return agents._is_pi(" ".join(words)) and agents.pi_pid(name) == proc.pid and env.get("ATHENA_WORKER", name) == name


def memory_floor() -> int:
    return procs.margin("runaway_memory")


def _shared():
    """The name of this state dir's record in shared memory, where it goes when the disk takes nothing."""
    return "/athena-rw-" + hashlib.sha256(os.path.realpath(store.state_dir()).encode()).hexdigest()[:16]


def _in_memory():
    """The record as last kept in shared memory, or None when it is on the disk."""
    try:
        fd = _posixshmem.shm_open(_shared(), os.O_RDONLY, 0o600)
    except FileNotFoundError:
        return None
    try:
        if os.fstat(fd).st_uid != os.getuid():  # its name is anyone's to take, and what it says gets processes signalled
            return None
        with mmap.mmap(fd, SHARED_SIZE, prot=mmap.PROT_READ) as held:
            for _ in range(20):  # one being written has no size yet, for microseconds; one whose writer died there never gets one
                size = int.from_bytes(held[:8], "little")
                data = held[8:8 + size] if 0 < size <= SHARED_SIZE - 8 else b""
                if data and int.from_bytes(held[:8], "little") == size:
                    try:
                        found = json.loads(data)
                    except ValueError:
                        continue
                    return found if isinstance(found, dict) else None
                time.sleep(0.005)
        return None
    except ValueError:  # an OSError goes on: it is there and can't be read
        return None
    finally:
        os.close(fd)


def load() -> dict:
    """What is frozen, released, unproven and asked for. One that is there and can't be read raises OSError: taken for an empty one, the next
    write would lose all that is frozen."""
    found = _in_memory()
    if found is None:
        try:
            with open(store.path(RECORD)) as f:
                found = json.load(f)
        except (FileNotFoundError, ValueError):
            found = {}
    return found if isinstance(found, dict) else {}


def save(record):
    """On the disk, or in shared memory while the disk takes nothing: the memory a runaway eats is swapped to that very disk, and a frozen
    process nobody can see or let go is lost. Never raises for want of room. Under `_locked`."""
    try:
        store.write_json(store.path(RECORD), record)
    except OSError:
        data = json.dumps(record).encode()
        if len(data) > SHARED_SIZE - 8:
            raise
        fd = _posixshmem.shm_open(_shared(), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.fstat(fd).st_uid != os.getuid():
                raise
            if os.fstat(fd).st_size == 0:  # macOS sizes one once
                os.ftruncate(fd, SHARED_SIZE)
            with mmap.mmap(fd, SHARED_SIZE) as held:
                held[:8] = bytes(8)  # whoever reads it now finds nothing, not half of each
                held[8:8 + len(data)] = data
                held[:8] = len(data).to_bytes(8, "little")
        finally:
            os.close(fd)
        return
    try:
        _posixshmem.shm_unlink(_shared())
    except OSError:
        pass  # the usual case: there is none


def _locked():
    return store.locked(LOCK, full_disk_ok=True)


class Guard:
    """What was seen, look by look. It changes nothing but the processes it freezes and the record it keeps of them."""

    def __init__(self):
        self.owner = {}    # unique -> the worker it came from, or None: every process seen, and those lately gone
        self.gone = {}     # unique -> when it was first missed
        self.unsure = set()  # unique of those that carry a worker's name in their environment, and nothing proves it
        self.roots = {}    # unique -> Root: every Claude proven to be a worker's own, for as long as that very process runs
        self.unread = {}   # unique -> the worker it would be, did macOS say what coalition it or that worker's Claude is in
        self.before = {}   # `unread` as the look before had it: whoever tied a process to the worker may be gone by the next
        self.known = {}    # the record as last read
        self.levels = collections.deque()  # (when, percent free, {worker: bytes}) over FALLING
        self.alive = []
        self.unwritten = {}  # worker -> the row of what was frozen, until it is on record
        self.placed, self.homeless = set(), {}  # unique of each root whose coalition is in `homes`; and of each macOS doesn't say it of
        self.homes = {}    # worker -> the coalitions its Claudes have run in: one started again under another Rex server is in another

    def find_roots(self):
        """Each worker's own Claude or Pi. HQ is none: nothing it starts is ever frozen. One proven stays one while it runs, whatever becomes
        of its pid file: a retire or a relaunch takes that away, and with every file handle taken none can be read."""
        found = {unique: root for unique, root in self.roots.items() if procs.same(root.proc)}
        try:
            names = [path.stem for path in store.path("run").glob("*.pid")]
        except OSError:
            names = []
        have = {(root.name, root.proc.pid) for root in found.values()}
        for name in names:
            pid = agents.read_pid(name)
            if name == config.hq_name() or not store.valid_name(name) or not pid or pid <= 1 or (name, pid) in have:
                continue
            proc = procs.look(pid)
            if proc and proc.name not in SERVERS and is_claude_of(proc, name):
                found[proc.unique] = Root(name, procs.arguments(pid)[1].get("REX_BLOCK"), proc, agents.pi_pid(name) == pid)
        self.homeless = {}
        for unique, root in found.items():
            if unique not in self.placed:
                here = procs.coalition(root.proc.pid)
                if here:
                    self.homes.setdefault(root.name, set()).add(here)
                    self.placed.add(unique)
                else:  # asked again at each look
                    self.homeless[unique] = root.name
        if set(found) - set(self.roots):  # a new Claude: what was nobody's may be its
            self.owner = {unique: name for unique, name in self.owner.items() if name}
            self.unsure.clear()
        self.roots = found

    def _by_environment(self, proc):
        env = procs.arguments(proc.pid)[1]
        name, block = env.get("ATHENA_WORKER"), env.get("REX_BLOCK")
        proven = next((r.name for r in self.roots.values() if r.name == name and block and r.block == block), None)
        if name and not proven:
            self.unsure.add(proc.unique)
        return proven

    def _owner_of(self, proc):
        """The worker it is proven to come from, or None: its parent's, else the one its environment names, and only inside the coalition of
        that worker's Claude. A detached shell shows no environment, as macOS hides it: it is the worker's too once something it started
        proves to be."""
        if proc.name in SERVERS:
            return None
        parent = self.owner.get(proc.parent_unique)
        name = (parent or self._by_environment(proc) or self.unread.get(proc.parent_unique)
                or self.before.get(proc.unique) or self.before.get(proc.parent_unique))
        if not name:
            return None
        if parent and (proc.zombie or not procs.same(proc)):
            return parent  # dead, so its coalition is unread and it is never signalled; it still names whose its children are
        at_home = self._at_home(proc, name)
        if not at_home:
            self.unsure.add(proc.unique)
            if at_home is None and procs.same(proc):
                self.unread[proc.unique] = name
            return None
        shell = None if parent else next((p for p in self.alive if p.unique == proc.parent_unique), None)
        if shell and shell.name in SHELLS and shell.ppid == 1 and shell.parent_unique != 1 and not procs.arguments(shell.pid)[1] and self._at_home(shell, name):
            self.owner[shell.unique] = name
        return name

    def _at_home(self, proc, name):
        """Whether it runs in a coalition of that worker's Claude, or None when macOS doesn't say, of either: that is no proof, and no
        reason to say nothing."""
        here = procs.coalition(proc.pid)
        if here and here in self.homes.get(name, ()):
            return True
        return None if not here or name in self.homeless.values() else False

    def scan(self, now):
        """Every process of the user and whose it is. Oldest first, so a parent is always known before what it started."""
        self.find_roots()
        self.alive = sorted(filter(None, map(procs.look, procs.pids())), key=lambda p: p.unique)
        for unique, root in self.roots.items():
            self.owner[unique] = root.name
        for unique in self.unread:  # asked again at each look: it may have been a moment's
            self.owner.pop(unique, None)
        self.before, self.unread = self.unread, {}
        for proc in self.alive:
            if proc.unique not in self.owner:
                self.owner[proc.unique] = self._owner_of(proc)
        here = {p.unique for p in self.alive}
        for unique in [u for u in self.owner if u not in here]:
            if now - self.gone.setdefault(unique, now) > REMEMBER:
                del self.owner[unique], self.gone[unique]
                self.unsure.discard(unique)

    def of(self, name) -> list:
        """What `name`'s Claude started and still runs: not itself, nothing frozen already, nothing dead."""
        return [p for p in self.alive if self.owner[p.unique] == name and p.unique not in self.roots and not p.stopped and not p.zombie]

    def workers(self) -> dict:
        out = {root.name: [] for root in self.roots.values()}
        for proc in self.alive:
            name = self.owner[proc.unique]
            if name and proc.unique not in self.roots and not proc.stopped and not proc.zombie:
                out.setdefault(name, []).append(proc)
        return out

    def orphans(self) -> list:
        """Nobody's, and whoever started them is gone, with all they started: they may be a worker's, and nothing proves it. launchd's own
        jobs are none."""
        found = {}
        for p in self.alive:  # oldest first
            alone = p.ppid == 1 and (p.parent_unique != 1 or p.unique in self.unsure) or p.unique in self.unread
            if not self.owner[p.unique] and p.name not in SERVERS and (alone or p.parent_unique in found):
                found[p.unique] = p
        return [p for p in found.values() if not p.stopped and not p.zombie]

    def unprotected(self) -> dict:
        """{worker: [what would be its, were its coalition read]}: a runaway among them is said, and never frozen."""
        out = {}
        for p in self.alive:
            if p.unique in self.unread and not p.stopped and not p.zombie:
                out.setdefault(self.unread[p.unique], []).append(p)
        return out

    def record(self) -> dict:
        """The record, or as it was last read while it can't be: with every file handle taken the guard still has to do its work."""
        try:
            self.known = load()
        except OSError:
            pass
        return self.known

    def trips(self, now) -> list:
        """[(worker, why)] to freeze on this look. A worker HQ released has twice what it ran then, until it is back under the limit."""
        running = self.workers()
        held = {name: sum(procs.footprint(p.pid) for p in mine) for name, mine in running.items()}
        released = self.record().get("released") or {}
        limit, out = procs.margin("runaway_processes"), []
        for name, mine in running.items():
            allowed = max(limit, 2 * int((released.get(name) or {}).get("count") or 0))
            if limit and len(mine) > allowed:
                out.append((name, WHY_COUNT))
        level, total = procs.memory()
        if level is None or not total:
            return out
        while self.levels and now - self.levels[0][0] > FALLING:
            self.levels.popleft()
        first = self.levels[0] if self.levels else None
        self.levels.append((now, level, held))
        floor = memory_floor()
        if not floor or not held:
            return out
        most = max(held, key=held.get)
        # what is frozen keeps its memory, so it stays low for a while: neither that nor a release is a reason for another freeze yet
        spared = level > floor / 2 and (self.frozen_lately(now) or most in released and now - float(released[most].get("at") or 0) < RELEASED_FOR)
        if held[most] < HOLDS * total or spared or any(name == most for name, _ in out):
            return out
        if level <= floor:
            out.append((most, WHY_LOW))
        elif first and level < min(first[1], FALL_BELOW) and now > first[0]:
            fell = first[1] - level
            grew = held[most] - first[2].get(most, 0)
            if (level - floor) / (fell / (now - first[0])) < FALL_AHEAD and grew >= total * fell / 200:  # half of what went
                out.append((most, WHY_FALLING))
        return out

    def freeze(self, name, why, now) -> dict:
        """Everything `name`'s Claude started, and what those start meanwhile: looked for again until a look finds nothing new."""
        was, left_alone, frozen = len(self.of(name)), set(), {}
        try:
            self._stop_all(name, now, frozen, left_alone)
        except Exception as exc:  # whatever is running still is the next look's; what is stopped already must not be lost
            _say(f"a freeze was cut short: {type(exc).__name__}: {exc}")
        finally:
            row = self._keep(name, why, now, frozen, was) if frozen else {}
        return row

    def _stop_all(self, name, now, frozen, left_alone):
        """Each process goes into `frozen` as it is stopped, so whatever ends this early, the caller knows of all of them."""
        quiet = 0
        for _ in range(ROUNDS):
            new = [p for p in self.of(name) if p.unique not in frozen and p.unique not in left_alone]
            for proc in new:
                if proc.pid in (os.getpid(), os.getppid()) or is_athena(proc) or is_claude_of(proc, name):
                    left_alone.add(proc.unique)
                elif procs.same(proc):
                    frozen[proc.unique] = proc
                    if not _signal(proc.pid, signal.SIGSTOP):
                        del frozen[proc.unique]
            quiet = 0 if new else quiet + 1
            if quiet == 2:
                return
            time.sleep(0.01)
            self.scan(now)

    def _keep(self, name, why, now, frozen, was) -> dict:
        sizes = {p.unique: procs.footprint(p.pid) for p in frozen.values()}
        by_name = collections.Counter()
        for proc in frozen.values():
            by_name[proc.name] += 1 if why == WHY_COUNT else sizes[proc.unique]
        row = {"at": now, "why": why, "program": program(by_name.most_common(1)[0][0]), "count": len(frozen), "running": was,
               "bytes": sum(sizes.values()), "memory": procs.memory()[0], "pids": [[p.pid, p.unique] for p in frozen.values()], "told": False, "boot": procs.boot()}
        self.unwritten[name] = _joined(self.unwritten.get(name), row)
        self.write()
        return row

    def write(self):
        """What was frozen, on record. Whatever keeps it from there (the lock can't be opened, say, with every file handle taken), it is tried
        again at each look: a frozen process nobody knows of is lost."""
        if self.unwritten:
            try:
                with _locked():
                    record = load()
                    frozen = record.get("frozen") or {}
                    save({**record, "frozen": {**frozen, **{name: _joined(frozen.get(name), row) for name, row in self.unwritten.items()}}})
                self.unwritten = {}
            except OSError as exc:
                _say(f"what was frozen is not on record yet: {exc}")

    def close(self):
        """The guard ends. What it froze and still could not put on record is let go on: nobody would ever know to."""
        self.write()
        for row in self.unwritten.values():
            for pid, unique in row["pids"]:
                now = procs.look(pid)
                if now and now.unique == unique:
                    _signal(pid, signal.SIGCONT)
        self.unwritten = {}

    def unproven(self, now):
        """A runaway nothing ties to a worker: never signalled, said to HQ once an hour."""
        limit, floor = procs.margin("runaway_processes"), memory_floor()
        level, total = procs.memory()
        counts = collections.Counter(p.name for p in self.orphans())
        name, count = counts.most_common(1)[0] if counts else ("", 0)
        worker, unprotected = max(self.unprotected().items(), key=lambda item: len(item[1]), default=("", []))
        if limit and len(unprotected) > limit:  # one worker's, whatever the programs: as it is counted when it can be frozen
            name, count = collections.Counter(p.name for p in unprotected).most_common(1)[0][0], len(unprotected)
        else:
            worker = ""
        why = WHY_COUNT if limit and count > limit else ""
        if not why and floor and level is not None and level <= floor and not self.frozen_lately(now):
            sizes, numbers = collections.Counter(), collections.Counter()
            for proc in self.alive:
                sizes[proc.name] += procs.footprint(proc.pid)
                numbers[proc.name] += 1
            name = sizes.most_common(1)[0][0]
            count, why = numbers[name], WHY_LOW
        if not why:
            return
        size = sum(procs.footprint(p.pid) for p in (unprotected if worker else self.alive) if worker or p.name == name)
        with _locked():
            record = load()
            said = [n for n in record.get("unproven") or [] if now - n["at"] < TELL_AGAIN]
            same = "worker" if worker else "program"  # one worker's most common program changes from look to look
            if not any(n["why"] == why and (why == WHY_LOW or n.get(same) == (worker or program(name))) for n in said):
                said.append({"worker": worker, "at": now, "program": program(name), "count": count, "bytes": size, "memory": level, "why": why, "told": False})
                save({**record, "unproven": said})

    def frozen_lately(self, now) -> bool:
        """Memory stays low for a while after a freeze: that is not another runaway."""
        frozen = self.record().get("frozen") or {}
        return any(now - float(row.get("at") or 0) < RELEASED_FOR for row in frozen.values())

    def settle(self, now):
        """A released worker back under the limit is one like any other again, and frozen processes that are all gone (killed by hand, or
        the Mac restarted) are nobody's to decide on."""
        limit, running = procs.margin("runaway_processes"), self.workers()
        here, boot = {p.unique for p in self.alive}, procs.boot()

        def over(record) -> tuple:
            released = record.get("released") or {}
            frozen = record.get("frozen") or {}
            return ({n for n, row in released.items() if len(running.get(n, ())) <= limit and now - float(row.get("at") or 0) > RELEASED_FOR},
                    {n for n, row in frozen.items() if row.get("told") and (row.get("boot") != boot or not any(u in here for _, u in row["pids"]))})
        if any(over(load())):
            with _locked():
                record = load()
                free, ended = over(record)
                save({**record, "released": {n: r for n, r in (record.get("released") or {}).items() if n not in free},
                                                      "frozen": {n: r for n, r in (record.get("frozen") or {}).items() if n not in ended}})

    def step(self, now=None) -> list:
        now = time.time() if now is None else now
        self.write()
        _unless_unreadable(_do_asked)
        self.scan(now)
        out = [(name, self.freeze(name, why, now)) for name, why in self.trips(now)]
        _unless_unreadable(self.unproven, now)
        _unless_unreadable(self.settle, now)
        return [(name, row) for name, row in out if row]


def _unless_unreadable(do, *args):
    """What only reads and writes the record waits for the next look when it can't: the looking and the freezing never do."""
    try:
        do(*args)
    except OSError as exc:
        _say(f"the record can't be read or written now: {exc}")


def _signal(pid, sig) -> bool:
    try:
        return sandbox.kill(pid, sig)
    except OSError:
        return False


def _frozen_row(record, name) -> dict:
    frozen = record.get("frozen") or {}
    if name not in frozen:
        raise UserError(f"nothing of {name}'s is frozen" + (f"; frozen now: {', '.join(sorted(frozen))}" if frozen else ""))
    return frozen[name]


def _decide(name, sig) -> tuple:
    """(signalled, no longer there, refused) of what was frozen for `name`. Each is asked again whether it is still that process, and one
    whose signal was refused stays on record."""
    with _locked():
        record = load()
        row = _frozen_row(record, name)
        if sig == signal.SIGCONT:  # first: the guard may look between two signals, and must not freeze them again
            record = {**record, "released": {**(record.get("released") or {}), name: {"at": time.time(), "count": row["count"]}}}
            save(record)
        done, refused = 0, []
        for pid, unique in row["pids"] if row.get("boot") == procs.boot() else ():
            now = procs.look(pid) if pid > 1 else None
            if now and now.unique == unique:
                own = sig == signal.SIGKILL and is_claude_of(now, name)  # never frozen, and were it on record all the same, never ended
                if _signal(pid, signal.SIGCONT if own else sig):
                    done += 1
                elif procs.same(now):
                    refused.append([pid, unique])
        frozen = {n: r for n, r in record["frozen"].items() if n != name}  # last: one cut short is still there to be run again
        save({**record, "frozen": {**frozen, name: {**row, "count": len(refused), "pids": refused}} if refused else frozen})
    return done, len(row["pids"]) - done - len(refused), len(refused)


def _ask(name, sig, timeout=15.0) -> tuple:
    """From inside a signal sandbox (kernel/sandbox.py), which may signal none of them: the guard, outside it, does it at its next look."""
    with _locked():
        record = load()
        _frozen_row(record, name)
        save({**record, "asked": {**(record.get("asked") or {}), name: int(sig)}})
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.2)
        record = load()
        if name not in (record.get("asked") or {}):
            return tuple((record.get("answered") or {}).get(name) or (0, 0, 0))
    raise UserError("the runaway guard did not do it: is it running? (athena doctor)")


def _do_asked():
    for name, sig in (load().get("asked") or {}).items():
        try:
            answer = _decide(name, signal.Signals(sig)) if sig in (signal.SIGCONT, signal.SIGKILL) else (0, 0, 0)
        except UserError:
            answer = (0, 0, 0)
        with _locked():
            record = load()
            save({**record, "asked": {n: s for n, s in (record.get("asked") or {}).items() if n != name},
                                                  "answered": {**(record.get("answered") or {}), name: list(answer)}})


def decide(name, sig) -> tuple:
    if os.environ.get("ATHENA_WORKER") == name:
        raise UserError("a worker's own processes are HQ's to release or kill, not the worker's")
    return _ask(name, sig) if sandbox.inside() else _decide(name, sig)


def line_of(name, row) -> str:
    return f"{name} runaway frozen: {row['count']} processes mostly {row['program']} {_gb(row['bytes'])} GB - {row['why']}"


def unproven_line(row) -> str:
    if row.get("worker"):
        return (f"{row['worker']} runaway not frozen: {row['count']} processes mostly {row['program']} {_gb(row['bytes'])} GB - {row['why']} - "
                "their group is unread")
    return f"runaway not frozen: {row['count']} {row['program']} {_gb(row['bytes'])} GB - {row['why']} - no worker proven"


def tick(ctx, now) -> list:
    """What the guard found, as watch lines: each once, whichever watch runs."""
    from athena.caps.watch import Line
    record = load()
    rows = [*(record.get("frozen") or {}).values(), *(record.get("unproven") or [])]
    if all(row.get("told") for row in rows):
        return []
    lines = []
    with _locked():
        record = load()
        for name, row in sorted((record.get("frozen") or {}).items()):
            if not row.get("told"):
                lines.append(Line(line_of(name, row), "wake", name, str(row["at"])))
        lines += [Line(unproven_line(row), "wake", "", str(row["at"])) for row in record.get("unproven") or [] if not row.get("told")]
        for row in [*(record.get("frozen") or {}).values(), *(record.get("unproven") or [])]:
            row["told"] = True
        save(record)
    return lines


def _running(guard, seen) -> dict:
    """{worker: [command]} of what its Claude has had running since the last look too: a crash takes longer than that, and most
    commands are over sooner."""
    crash = caps.get("crash")
    now = {}
    for root in guard.roots.values():
        for proc in guard.alive:
            if proc.parent_unique == root.proc.unique and proc.name in crash.SHELLS and not proc.zombie:
                now[proc.unique] = seen[proc.unique] if proc.unique in seen else (root.name, crash.command_of(procs.arguments(proc.pid)[0], root.pi))
    out = {}
    for unique, (name, command) in now.items():
        if command and unique in seen:
            out.setdefault(name, []).append(command)
    seen.clear()
    seen.update(now)
    return {name: sorted(commands) for name, commands in out.items()}


def _ending(signum, frame):
    raise SystemExit(0)


def _say(text):
    """Its log is on the disk that may be full, and that must not end the guard."""
    try:
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}", flush=True)
    except OSError:
        pass


def _beat(since, used_at_start, unprotected=0):
    usage = resource.getrusage(resource.RUSAGE_SELF)
    spent, lasted = usage.ru_utime + usage.ru_stime - used_at_start, time.monotonic() - since
    store.write_json(store.path(*BEAT), {"pid": os.getpid(), "at": time.time(), "boot": procs.boot(), "cpu_percent": round(100 * spent / max(lasted, 1), 2),
                                         "unprotected": unprotected, "ran": round(lasted), "mb": usage.ru_maxrss >> 20})


def _stopped() -> bool:
    services = caps.get("services")
    return bool(services and services.is_stopped())


def watch(every=EVERY) -> int:
    """One at a time: launchd's waits here while one doctor started still runs, and takes over when that ends."""
    crash = caps.get("crash")
    with store.locked(GUARD, full_disk_ok=True):
        signal.signal(signal.SIGTERM, _ending)
        try:
            _loop(every, crash)
        except SystemExit:  # told to end, by a restart of the Mac among others: a crash gives no such chance
            pass
        if crash:
            try:
                crash.ended()
            except OSError:
                pass
    return 0


def _loop(every, crash):
    guard, since, beat, seen, judged, told = Guard(), time.monotonic(), None, {}, crash is None, 0
    usage = resource.getrusage(resource.RUSAGE_SELF)
    at_start = usage.ru_utime + usage.ru_stime
    try:
        while not _stopped():
            began = time.monotonic()
            config.refresh()
            try:
                signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})  # told to end between a freeze and its record, it would leave them lost
                try:
                    found = guard.step()
                finally:
                    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
                for name, row in found:
                    _say(line_of(name, row))
                if not judged:  # after the look, which must not wait for it; and before anything of this start goes over what the last one left
                    crash.began(caps.CTX, time.time())
                    judged = True
                if crash:
                    crash.remember(_running(guard, seen))
            except Exception as exc:  # the next look may read better; one that keeps failing leaves no beat, and doctor says so
                _say(f"a look failed: {type(exc).__name__}: {exc}")
            else:
                unprotected = sum(map(len, guard.unprotected().values()))
                if beat is None or began - beat >= BEAT_EVERY or bool(unprotected) != bool(told):
                    try:
                        _beat(since, at_start, unprotected)
                        beat, told = began, unprotected
                    except OSError:
                        pass  # a full disk costs the beat, never the guard
            time.sleep(max(0.2, every - (time.monotonic() - began)))
    finally:
        guard.close()


def _start_detached():
    try:
        out = open(store.ensure("logs") / "service-runaway.log", "a")
    except OSError:  # a full disk is no reason to go without the guard
        out = open(os.devnull, "w")
    with out:
        subprocess.Popen([str(store.ROOT / "bin" / "athena"), "runaway", "watch"], stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                         start_new_session=True)


def checks(ctx):
    if _stopped():
        return [caps.Check("runaway", True, "stopped by Quit athena: Start athena brings it back")]
    frozen = load().get("frozen") or {}
    if frozen:
        said = "; ".join(f"{line_of(name, row)}, since {time.strftime('%H:%M', time.localtime(row['at']))}" for name, row in sorted(frozen.items()))
        return [caps.Check("runaway", False, f"{said}: athena runaway release <w>, or kill <w>", short="processes frozen")]
    beat = store.read_dict(store.path(*BEAT))
    if not beat and not (world.enabled() and store.path("run", "watch-state.json").exists()):
        return [caps.Check("runaway", True, "has not run on this state dir yet", short="not run yet")]
    age = time.time() - float(beat.get("at") or 0)
    if not -60 < age < STALE:
        said = f"for {int(age)}s" if beat else "yet"
        with store.locked(GUARD, blocking=False, full_disk_ok=True) as free:
            pass
        if not free:  # it runs: another beside it would only wait for its turn
            return [caps.Check("runaway", False, f"it runs, and has noted no look {said}: is the disk full?", grace=60.0, short="no beat")]
        if not beat:
            return [caps.Check("runaway", False, "its job is not installed (athena services install), and none runs", _start_detached, short="not running")]
        return [caps.Check("runaway", False, f"last looked {int(age)}s ago", _start_detached if world.enabled() else None, 60.0, short="not looking")]
    if beat.get("unprotected"):
        return [caps.Check("runaway", False, f"not protecting {beat['unprotected']} processes that look like workers': macOS doesn't say what group they run in, "
                           "so a runaway among them is only reported, never frozen", grace=60.0, short="not protecting")]
    return [caps.Check("runaway", True, f"looks every {EVERY:.0f}s, {beat.get('cpu_percent')}% of a core, last beat {int(max(age, 0))}s ago")]


def services(ctx):
    """Interactive, as launchd holds a background job back exactly when the Mac is short, which is when this one is needed."""
    return [caps.Service("runaway", ["runaway", "watch"], interactive=True)]


def status() -> dict:
    guard = Guard()
    guard.scan(time.time())
    record = load()
    level, _ = procs.memory()
    return {"unprotected": {name: len(mine) for name, mine in guard.unprotected().items()}, "beat": store.read_dict(store.path(*BEAT)), "limit": procs.margin("runaway_processes"), "floor": memory_floor(), "memory": level,
            "workers": {name: {"count": len(mine), "bytes": sum(procs.footprint(p.pid) for p in mine)} for name, mine in guard.workers().items()},
            "frozen": record.get("frozen") or {}, "unproven": record.get("unproven") or []}


def describe(now) -> list:
    beat = now["beat"]
    age = time.time() - float(beat.get("at") or 0)
    lines = [f"the guard looks every {EVERY:.0f}s, {beat.get('cpu_percent')}% of a core (pid {beat.get('pid')})" if beat and age < STALE else "the guard is not running",
             f"it freezes a worker past {now['limit'] or 'no limit of'} processes, or the one holding {HOLDS:.0%} of memory when under {now['floor']}% is free; {now['memory']}% is free now"]
    for name, row in sorted(now["frozen"].items()):
        lines += [f"frozen  {line_of(name, row)}, at {time.strftime('%H:%M:%S', time.localtime(row['at']))}",
                  f"        athena runaway release {name}   lets them go on", f"        athena runaway kill {name}      ends them"]
    for name, count in sorted(now["unprotected"].items()):
        lines.append(f"  {name:<20} {count:>4} processes not protected: macOS doesn't say what group they run in")
    for name, row in sorted(now["workers"].items(), key=lambda item: (-item[1]["count"], item[0])):
        lines.append(f"  {name:<20} {row['count']:>4} processes  {_gb(row['bytes']):>5} GB")
    return lines


def _configure(p):
    p.add_argument("action", nargs="?", choices=["status", "release", "kill", "watch"], default="status")
    p.add_argument("worker", nargs="?", help="release and kill: whose frozen processes")
    p.add_argument("--json", action="store_true")


def _run(args):
    if args.action == "watch":
        return watch()
    if args.action == "status":
        now = status()
        print(json.dumps(now, indent=1) if args.json else "\n".join(describe(now)))
        return 0
    if not args.worker:
        raise UserError(f"whose? athena runaway {args.action} <worker>")
    done, gone, refused = decide(args.worker, signal.SIGCONT if args.action == "release" else signal.SIGKILL)
    print(f"{args.worker}: {done} processes {'go on' if args.action == 'release' else 'killed'}" + (f", {gone} were gone already" if gone else "")
          + (f", {refused} could not be signalled and stay frozen: run it again" if refused else ""))
    return 1 if refused else 0


def commands():
    return {"runaway": caps.Command(SUMMARY, _configure, _run)}
