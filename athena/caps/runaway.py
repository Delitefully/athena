"""The runaway stop: a small process of its own, launchd's, that looks at every worker's processes each two seconds. When one worker's
multiply past a limit, or eat the memory the Mac runs out of, it freezes them (SIGSTOP) and the watch tells HQ, once. It never kills:
`athena runaway release <w>` lets them go on, `athena runaway kill <w>` ends them, and which is HQ's to say.

It signals only what it has proved came from a worker's Claude:
- the Claude itself is the pid its launcher recorded, still under `--name <worker>` and `ATHENA_WORKER=<worker>`. It is never frozen;
- anything whose parents lead back to it, by numbers the kernel never gives twice and keeps when a process is detached (kernel/procs.py);
- a process whose parent was gone before anyone saw it, when its environment carries that worker's name and that very Claude's own Rex
  pane. macOS hides the environment of its own programs, so a detached /bin/sh may stay unproven.
What isn't proved is left alone, and HQ is told of it when it multiplies or holds the memory. athena's own commands are never frozen:
one may hold a lock every session waits for.
"""
import collections
import json
import os
import re
import resource
import signal
import subprocess
import sys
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
ROUNDS = 40            # looks for what was started while the rest was being frozen
SERVERS = frozenset({"rex", "launchd"})  # what one of these starts belongs to its own pane or job, whoever started the server
ATHENA = "from athena.cli import main"   # in the command line of every athena process (bin/athena)
WHY_COUNT, WHY_LOW, WHY_FALLING = "too many processes", "memory low", "memory falling fast"

Root = collections.namedtuple("Root", "name block proc")


def program(name) -> str:
    """A process's name in the few letters a line to HQ may carry: the worker chose it."""
    return re.sub(r"[^A-Za-z0-9._+-]+", "-", str(name))[:16].strip("-") or "unnamed"


def _gb(size) -> float:
    return round(size / (1 << 30), 1)


def is_athena(proc) -> bool:
    return any(ATHENA in word for word in procs.arguments(proc.pid)[0])


def memory_floor() -> int:
    return procs.margin("runaway_memory")


class Guard:
    """What was seen, look by look. It changes nothing but the processes it freezes and the record it keeps of them."""

    def __init__(self):
        self.owner = {}    # unique -> the worker it came from, or None: every process seen, and those lately gone
        self.gone = {}     # unique -> when it was first missed
        self.unsure = set()  # unique of those that carry a worker's name in their environment, and nothing proves it
        self.roots = {}    # unique -> Root
        self.levels = collections.deque()  # (when, percent free, {worker: bytes}) over FALLING
        self.alive = []
        self._pid_files = {}

    def find_roots(self):
        """Each live worker's own Claude or Pi. HQ is none: nothing it starts is ever frozen."""
        found = {}
        for path in store.path("run").glob("*.pid"):
            name = path.stem
            pid = agents.read_pid(name)
            if name == config.hq_name() or not store.valid_name(name) or not pid or pid <= 1:
                continue
            known = self._pid_files.get(name)
            if known and procs.same(known.proc) and known.proc.pid == pid:
                found[known.proc.unique] = known
                continue
            proc = procs.look(pid)
            words, env = procs.arguments(pid) if proc else ([], {})
            named = any(w == "--name" and following == name for w, following in zip(words, words[1:]))
            if proc and ((named and env.get("ATHENA_WORKER") == name) or agents.pi_pid(name) == pid):
                self._pid_files[name] = found[proc.unique] = Root(name, env.get("REX_BLOCK"), proc)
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
        if proc.name in SERVERS:
            return None
        if proc.parent_unique in self.owner:
            return self.owner[proc.parent_unique]
        return self._by_environment(proc)

    def scan(self, now):
        """Every process of the user and whose it is. Oldest first, so a parent is always known before what it started."""
        self.find_roots()
        self.alive = sorted(filter(None, map(procs.look, procs.pids())), key=lambda p: p.unique)
        for unique, root in self.roots.items():
            self.owner[unique] = root.name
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
        """Nobody's, and whoever started them is gone: they may be a worker's, and nothing proves it. launchd's own jobs are none."""
        return [p for p in self.alive if self.owner[p.unique] is None and p.ppid == 1 and (p.parent_unique != 1 or p.unique in self.unsure)
                and not p.stopped and not p.zombie]

    def trips(self, now) -> list:
        """[(worker, why)] to freeze on this look. A worker HQ released has twice what it ran then, until it is back under the limit."""
        running = self.workers()
        held = {name: sum(procs.footprint(p.pid) for p in mine) for name, mine in running.items()}
        released = store.read_dict(store.path(RECORD)).get("released") or {}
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
        spared = most in released and now - float(released[most].get("at") or 0) < RELEASED_FOR and level > floor / 2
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
        was, left_alone = self.of(name), set()
        frozen, quiet = {}, 0
        for _ in range(ROUNDS):
            new = [p for p in self.of(name) if p.unique not in frozen and p.unique not in left_alone]
            for proc in new:
                if proc.pid in (os.getpid(), os.getppid()) or is_athena(proc):
                    left_alone.add(proc.unique)
                elif procs.same(proc) and _signal(proc.pid, signal.SIGSTOP):
                    frozen[proc.unique] = proc
            quiet = 0 if new else quiet + 1
            if quiet == 2:
                break
            time.sleep(0.01)
            self.scan(now)
        if not frozen:
            return {}
        sizes = {p.unique: procs.footprint(p.pid) for p in frozen.values()}
        by_name = collections.Counter()
        for proc in frozen.values():
            by_name[proc.name] += 1 if why == WHY_COUNT else sizes[proc.unique]
        row = {"at": now, "why": why, "program": program(by_name.most_common(1)[0][0]), "count": len(frozen), "running": len(was),
               "bytes": sum(sizes.values()), "memory": procs.memory()[0], "pids": [[p.pid, p.unique] for p in frozen.values()], "told": False, "boot": procs.boot()}
        with store.locked(LOCK):
            record = store.read_dict(store.path(RECORD))
            before = (record.get("frozen") or {}).get(name)
            if before and before.get("boot") == row["boot"]:  # more of the same: HQ has been told, and has not said yet
                row = {**before, "count": before["count"] + row["count"], "bytes": before["bytes"] + row["bytes"], "pids": before["pids"] + row["pids"]}
            store.write_json(store.path(RECORD), {**record, "frozen": {**(record.get("frozen") or {}), name: row}})
        return row

    def unproven(self, now):
        """A runaway nothing ties to a worker: never signalled, said to HQ once an hour."""
        limit, floor = procs.margin("runaway_processes"), memory_floor()
        level, total = procs.memory()
        counts = collections.Counter(p.name for p in self.orphans())
        name, count = counts.most_common(1)[0] if counts else ("", 0)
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
        size = sum(procs.footprint(p.pid) for p in self.alive if p.name == name)
        with store.locked(LOCK):
            record = store.read_dict(store.path(RECORD))
            said = [n for n in record.get("unproven") or [] if now - n["at"] < TELL_AGAIN]
            if not any(n["program"] == program(name) and n["why"] == why for n in said):
                said.append({"at": now, "program": program(name), "count": count, "bytes": size, "memory": level, "why": why, "told": False})
                store.write_json(store.path(RECORD), {**record, "unproven": said})

    def frozen_lately(self, now) -> bool:
        """Memory stays low for a while after a freeze: that is not another runaway."""
        frozen = store.read_dict(store.path(RECORD)).get("frozen") or {}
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
        if any(over(store.read_dict(store.path(RECORD)))):
            with store.locked(LOCK):
                record = store.read_dict(store.path(RECORD))
                free, ended = over(record)
                store.write_json(store.path(RECORD), {**record, "released": {n: r for n, r in (record.get("released") or {}).items() if n not in free},
                                                      "frozen": {n: r for n, r in (record.get("frozen") or {}).items() if n not in ended}})

    def step(self, now=None) -> list:
        now = time.time() if now is None else now
        self.scan(now)
        out = [(name, self.freeze(name, why, now)) for name, why in self.trips(now)]
        self.unproven(now)
        self.settle(now)
        return [(name, row) for name, row in out if row]


def _signal(pid, sig) -> bool:
    try:
        return sandbox.kill(pid, sig)
    except OSError:
        return False


def _decide(name, sig) -> tuple:
    """(signalled, no longer there) of what was frozen for `name`. Each is asked again whether it is still that process."""
    if os.environ.get("ATHENA_WORKER") == name:
        raise UserError("a worker's own processes are HQ's to release or kill, not the worker's")
    with store.locked(LOCK):
        record = store.read_dict(store.path(RECORD))
        frozen = dict(record.get("frozen") or {})
        row = frozen.pop(name, None)
        if row is None:
            raise UserError(f"nothing of {name}'s is frozen" + (f"; frozen now: {', '.join(sorted(frozen))}" if frozen else ""))
        released = {**(record.get("released") or {}), name: {"at": time.time(), "count": row["count"]}} if sig == signal.SIGCONT else record.get("released") or {}
        done = 0
        store.write_json(store.path(RECORD), {**record, "frozen": frozen, "released": released})  # first: the guard may look between two signals
        for pid, unique in row["pids"] if row.get("boot") == procs.boot() else ():
            now = procs.look(pid) if pid > 1 else None
            if now and now.unique == unique and _signal(pid, sig):
                done += 1
    return done, len(row["pids"]) - done


def line_of(name, row) -> str:
    return f"{name} runaway frozen: {row['count']} processes mostly {row['program']} {_gb(row['bytes'])} GB - {row['why']}"


def unproven_line(row) -> str:
    return f"runaway not frozen: {row['count']} {row['program']} {_gb(row['bytes'])} GB - {row['why']} - no worker proven"


def tick(ctx, now) -> list:
    """What the guard found, as watch lines: each once, whichever watch runs."""
    from athena.caps.watch import Line
    record = store.read_dict(store.path(RECORD))
    rows = [*(record.get("frozen") or {}).values(), *(record.get("unproven") or [])]
    if all(row.get("told") for row in rows):
        return []
    lines = []
    with store.locked(LOCK):
        record = store.read_dict(store.path(RECORD))
        for name, row in sorted((record.get("frozen") or {}).items()):
            if not row.get("told"):
                lines.append(Line(line_of(name, row), "wake", name, str(row["at"])))
        lines += [Line(unproven_line(row), "wake", "", str(row["at"])) for row in record.get("unproven") or [] if not row.get("told")]
        for row in [*(record.get("frozen") or {}).values(), *(record.get("unproven") or [])]:
            row["told"] = True
        store.write_json(store.path(RECORD), record)
    return lines


def _beat(since, used_at_start):
    usage = resource.getrusage(resource.RUSAGE_SELF)
    spent, lasted = usage.ru_utime + usage.ru_stime - used_at_start, time.monotonic() - since
    store.write_json(store.path(*BEAT), {"pid": os.getpid(), "at": time.time(), "cpu_percent": round(100 * spent / max(lasted, 1), 2),
                                         "ran": round(lasted), "mb": usage.ru_maxrss >> 20})


def _stopped() -> bool:
    services = caps.get("services")
    return bool(services and services.is_stopped())


def watch(every=EVERY) -> int:
    """One at a time: launchd's waits here while one doctor started still runs, and takes over when that ends."""
    with store.locked(GUARD):
        guard, since, beat = Guard(), time.monotonic(), None
        usage = resource.getrusage(resource.RUSAGE_SELF)
        at_start = usage.ru_utime + usage.ru_stime
        while not _stopped():
            began = time.monotonic()
            config.refresh()
            try:
                for name, row in guard.step():
                    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line_of(name, row)}", flush=True)
            except Exception as exc:  # the next look may read better; a look that keeps failing leaves no beat, and doctor says so
                print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} a look failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            else:
                if beat is None or began - beat >= BEAT_EVERY:
                    try:
                        _beat(since, at_start)
                        beat = began
                    except OSError:
                        pass  # a full disk costs the beat, never the guard
            time.sleep(max(0.2, every - (time.monotonic() - began)))
    return 0


def _start_detached():
    with open(store.ensure("logs") / "service-runaway.log", "a") as out:
        subprocess.Popen([str(store.ROOT / "bin" / "athena"), "runaway", "watch"], stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                         start_new_session=True)


def checks(ctx):
    if _stopped():
        return [caps.Check("runaway", True, "stopped by Quit athena: Start athena brings it back")]
    frozen = store.read_dict(store.path(RECORD)).get("frozen") or {}
    if frozen:
        said = "; ".join(f"{line_of(name, row)}, since {time.strftime('%H:%M', time.localtime(row['at']))}" for name, row in sorted(frozen.items()))
        return [caps.Check("runaway", False, f"{said}: athena runaway release <w>, or kill <w>", short="processes frozen")]
    beat = store.read_dict(store.path(*BEAT))
    if not beat:
        if not world.enabled() or not store.path("run", "watch-state.json").exists():
            return [caps.Check("runaway", True, "has not run on this state dir yet", short="not run yet")]
        return [caps.Check("runaway", False, "its job is not installed (athena services install), and none runs", _start_detached, short="not running")]
    age = time.time() - float(beat.get("at") or 0)
    if not -60 < age < STALE:
        return [caps.Check("runaway", False, f"last looked {int(age)}s ago", _start_detached if world.enabled() else None, 60.0, short="not looking")]
    return [caps.Check("runaway", True, f"looks every {EVERY:.0f}s, {beat.get('cpu_percent')}% of a core, last beat {int(max(age, 0))}s ago")]


def services(ctx):
    """Interactive, as launchd holds a background job back exactly when the Mac is short, which is when this one is needed."""
    return [caps.Service("runaway", ["runaway", "watch"], interactive=True)]


def status() -> dict:
    guard = Guard()
    guard.scan(time.time())
    record = store.read_dict(store.path(RECORD))
    level, _ = procs.memory()
    return {"beat": store.read_dict(store.path(*BEAT)), "limit": procs.margin("runaway_processes"), "floor": memory_floor(), "memory": level,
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
    done, gone = _decide(args.worker, signal.SIGCONT if args.action == "release" else signal.SIGKILL)
    print(f"{args.worker}: {done} processes {'go on' if args.action == 'release' else 'killed'}" + (f", {gone} were gone already" if gone else ""))
    return 0


def commands():
    return {"runaway": caps.Command(SUMMARY, _configure, _run)}
