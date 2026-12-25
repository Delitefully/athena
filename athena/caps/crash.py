"""After the Mac went down: whether that was a crash, what caused it, and which workers must not simply carry on.

While the Mac runs, the runaway guard keeps run/running.json: each worker's heavy command and the commands its Claude has had running
for more than a moment. At the first look after a restart, `settle` judges the start before this one:

    this start is the one on record, or none is        -> nothing to say
    a panic report written since the Mac came up        -> a crash
    the guard was running and never told to end         -> a crash: a restart or a shutdown ends it first (run/ended.json)
    neither                                             -> an ordinary restart

After a crash each worker that held a heavy slot or had a command running is held (run/held.json): revive leaves it as it is, as going
on could take the Mac down again. HQ is told what it ran, and `athena revive --release <w>` or a retire is HQ's word.
"""
import glob
import json
import os
import re
import shlex
import time

from athena.kernel import caps, config, ledger, procs, store

SUMMARY = "why the Mac last went down, and what athena's workers were running"
RUNNING, BEFORE, ENDED = ("run", "running.json"), ("run", "running.before.json"), ("run", "ended.json")
RECORD, HELD = "crash.json", ("run", "held.json")
LOCK = "locks/crash.lock"
REPORT_WAIT = 120.0  # macOS writes the panic report within a minute or so of the sign-in
SHELLS = frozenset({"bash", "dash", "ksh", "sh", "zsh"})
COMMAND_MAX = 300
LINE_MAX = 160  # what the watch keeps of a line (watch.safe)


def reports_dir() -> str:
    return os.environ.get("ATHENA_PANIC_REPORTS") or "/Library/Logs/DiagnosticReports"


# --- while the Mac runs: called by the runaway guard ---

def command_of(words, pi=False) -> str:
    """The command a Claude's Bash tool runs in this shell, from the shell's own arguments, or "" for any other process: Claude Code
    runs it as `<shell> -c "... eval '<command>' ..."`, a Pi as `<shell> -c "<command>"`."""
    if len(words) < 3 or os.path.basename(words[0].lstrip("-")) not in SHELLS or "-c" not in words:
        return ""
    script = words[-1]
    if " eval " in f" {script}":
        try:
            script = shlex.split(f" {script}".split(" eval ", 1)[1])[0]
        except (ValueError, IndexError):
            script = script.split("eval ", 1)[1]
    elif not pi:
        return ""
    return " ".join(script.split())[:COMMAND_MAX]


def heavy_commands(folder="heavy") -> list:
    """[{who, command, started}] of every heavy slot taken, from the tickets themselves (caps/heavy.py). Reads only."""
    tickets = [store.read_dict(path) for path in store.path("run", folder).glob("*.json")]
    return [t for t in tickets if isinstance(t.get("started"), (int, float))]


def remember(commands: dict):
    """What each worker runs, {worker: [command]}, written through to the disk, and only when it changed. What the start before this one
    left is put aside first, for `settle`."""
    boot = procs.boot()
    heavy = {t["who"]: str(t.get("command") or "") for t in heavy_commands() if ledger_name(t.get("who"))
             and any(isinstance(t.get(key), int) and procs.look(t[key]) for key in ("pid", "child"))}  # a dead one's ticket may lie there still
    workers = {name: {"commands": commands.get(name) or [], "heavy": heavy.get(name)} for name in sorted({*commands, *heavy})
               if commands.get(name) or heavy.get(name)}
    was = store.read_dict(store.path(*RUNNING))
    if was.get("boot") == boot and was.get("workers") == workers:
        return
    with store.locked(LOCK):
        _put_aside(boot)
        store.write_json(store.path(*RUNNING), {"boot": boot, "at": time.time(), "workers": workers}, mode=0o600)


def ledger_name(who) -> bool:
    return isinstance(who, str) and store.valid_name(who)


def _put_aside(boot):
    was = store.read_dict(store.path(*RUNNING))
    if was and was.get("boot") != boot:
        os.replace(store.path(*RUNNING), store.path(*BEFORE))


def began(ctx, now):
    """The guard is up: were the Mac to go down now, that is no ordinary end. The start before this one is judged first, while its last
    beat is still the one on disk."""
    settle(ctx, now)
    with store.locked(LOCK):
        _put_aside(procs.boot())
        ended = store.read_dict(store.path(*ENDED))
        if ended.get("boot") == procs.boot():
            store.path(*ENDED).unlink(missing_ok=True)


def ended():
    """The guard was told to end, as launchd does before a restart or a shutdown."""
    store.write_json(store.path(*ENDED), {"boot": procs.boot(), "at": time.time()})


# --- after a restart ---

def panic(since) -> dict:
    """The newest panic report written after `since`: {at, reason, memory}, or {}. Its text is the kernel's."""
    found = []
    for path in glob.glob(os.path.join(reports_dir(), "*.panic")):
        try:
            found.append((os.stat(path).st_mtime, path))
        except OSError:
            continue
    for wrote, path in sorted(found, reverse=True):
        if wrote < since:
            break
        try:
            with open(path, errors="replace") as f:
                report = json.loads(f.read().split("\n", 1)[1])
            text = report["panicString"]
        except (OSError, ValueError, IndexError, KeyError, TypeError):
            continue
        if not isinstance(text, str):
            continue
        wall = re.match(r"wall (\d{9,11}) s", str(report.get("panicTimeInSecsAndUsecs") or ""))
        said = re.sub(r"^panic\([^)]*\): ?", "", text.split("\n", 1)[0]).strip().strip('"')
        memory = re.search(r"^Compressor Info: (.*)$", text, re.M)
        return {"at": float(wall.group(1)) if wall else None, "reason": said[:300], "memory": memory.group(1)[:200] if memory else ""}
    return {}


def _ran_before(boot, since, until) -> dict:
    """{worker: {commands, heavy}} as the start `boot`, which lasted from `since` until `until`, ended: what the guard last wrote then, and the
    heavy tickets left from it. Anything older says nothing of this crash: both places may still hold what an earlier start left."""
    out = {}
    for place in (BEFORE, RUNNING):
        was = store.read_dict(store.path(*place))
        if was.get("boot") == boot:
            out = {name: {"commands": list(row.get("commands") or []), "heavy": row.get("heavy")} for name, row in (was.get("workers") or {}).items()
                   if isinstance(row, dict)}
            break
    for ticket in [*heavy_commands(), *heavy_commands("heavy-before")]:
        if since <= ticket["started"] < until and ledger_name(ticket.get("who")):
            out.setdefault(ticket["who"], {"commands": [], "heavy": None})["heavy"] = str(ticket.get("command") or "")
    return out


def _forget_before():
    for path in store.path("run", "heavy-before").glob("*.json"):
        path.unlink(missing_ok=True)
    store.path(*BEFORE).unlink(missing_ok=True)


def settle(ctx, now):
    """Once for each start of the Mac: judged, and after a crash the workers to hold are on record before anything brings one back."""
    boot = procs.boot()
    if not boot or store.read_dict(store.path(RECORD)).get("boot") == boot:
        return
    with store.locked(LOCK):
        record = store.read_dict(store.path(RECORD))
        if record.get("boot") == boot:
            return
        up_since = float(procs.sysctl("kern.boottime") or now)
        before = record.get("boot")
        found = panic(up_since)
        guard = store.read_dict(store.path("run", "runaway-beat.json"))
        guarded = guard.get("boot") == before and store.read_dict(store.path(*ENDED)).get("boot") != before
        crashed = before is not None and bool(found or guarded)
        ran = _ran_before(before, float(record.get("up") or 0), up_since) if crashed else {}
        live = {w["name"] for w in ledger.live()} if ran else set()
        held = {name: {**row, "at": now} for name, row in ran.items() if name in live and name != config.hq_name()}
        if held:  # first: a crash of this very step leaves them held, and judges again
            store.write_json(store.path(*HELD), {**store.read_dict(store.path(*HELD)), **held}, mode=0o600)
        store.write_json(store.path(RECORD), {"boot": boot, "crashed": crashed, "noticed": now, "up": up_since, "last_look": guard.get("at") if crashed else None,
                                              "panic": found, "ran": ran, "last": _helper_lines(ctx, float(record.get("up") or 0), up_since) if crashed else [], "told": not crashed},
                         mode=0o600)
        _forget_before()


def _helper_lines(ctx, since, until) -> list:
    """Of the start that crashed alone: a helper taken out long ago has nothing to say of it."""
    memory = ctx.cap("memory")
    return [row for row in memory.last_lines(5, until) if row["at"] >= since] if memory else []


def held() -> dict:
    """{worker: what it ran} of those waiting for HQ's word."""
    return store.read_dict(store.path(*HELD))


def let_go(names):
    with store.locked(LOCK):
        store.write_json(store.path(*HELD), {n: row for n, row in held().items() if n not in names}, mode=0o600)


def what(row) -> str:
    """The whole command, for a person or as data: the heavy one if it had one."""
    return row.get("heavy") or next(iter(row.get("commands") or []), "")


def words_of(command) -> str:
    """At most two words of a command, in the few letters a line to HQ may carry: enough to know `go test` by. The worker wrote it."""
    out = []
    for word in str(command).split():
        name = os.path.basename(word.rstrip(";"))
        if "=" in word or word.startswith("-"):
            if out:
                break
            continue
        if not re.fullmatch(r"[A-Za-z0-9._+-]{1,16}", name):
            break
        out.append(name)
        if len(out) == 2 or word.endswith(";"):
            break
    return " ".join(out) or "a command"


def _clock(at) -> str:
    return time.strftime("%H:%M", time.localtime(at))


def line_of(record) -> str:
    """The one line HQ gets, short enough to arrive whole: when, why, the helper's last look, who ran what. The rest: `athena crash`."""
    found = record.get("panic") or {}
    at = found.get("at") or record.get("last_look")
    reason = re.sub(r"[^A-Za-z0-9 ._-]+", " ", re.split(r"[:,]", found.get("reason") or "no panic report")[0]).strip()[:40].strip() or "unknown reason"
    parts = [f"Mac crashed{' ' + _clock(at) if at else ''} - {reason}"]
    last = (record.get("last") or [None])[-1]
    memory = caps.get("memory")
    if last and memory:
        parts.append(memory.short(last))
    ran = [f"{name} {words_of(what(row))}" for name, row in sorted((record.get("ran") or {}).items())]
    end = " - athena crash"
    if ran:
        room = LINE_MAX - len(" - ".join(parts)) - len(end) - len(" - ran ") - len(" and 99 more")
        shown = []
        while ran and len(" + ".join([*shown, ran[0]])) <= room:
            shown.append(ran.pop(0))
        more = f"{' and ' if shown else ''}{len(ran)} more" if ran else ""
        parts.append(f"ran {' + '.join(shown)}{more}")
    return " - ".join(parts) + end


def held_line(name, row) -> str:
    return f"{name} held after the crash: it ran {words_of(what(row))} - athena revive --release {name}"


def tick(ctx, now) -> list:
    from athena.caps.watch import Line
    settle(ctx, now)
    waiting = held()
    if waiting:
        live = {w["name"] for w in ledger.live()}
        if set(waiting) - live:  # retired: that was HQ's word
            let_go(set(waiting) - live)
    record = store.read_dict(store.path(RECORD))
    if record.get("told", True):
        return []
    if not record.get("panic"):
        found = panic(record["up"])
        if not found and now - record["noticed"] < REPORT_WAIT:
            return []
        record["panic"] = found
    with store.locked(LOCK):
        store.write_json(store.path(RECORD), {**record, "told": True}, mode=0o600)
    return [Line(line_of(record), "wake", "", str(record["noticed"])),
            *(Line(held_line(name, row), "wake", name) for name, row in sorted(held().items()) if name in record["ran"])]


def describe(record) -> list:
    if not record:
        return ["no start of the Mac on record yet"]
    if not record.get("crashed"):
        return [f"the Mac last started {time.strftime('%Y-%m-%d %H:%M', time.localtime(record['up']))}, after an ordinary restart as far as athena can tell"]
    found = record.get("panic") or {}
    at = found.get("at")
    lines = [f"the Mac crashed {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(at))}" if at else "the Mac crashed, when is not on record",
             f"  back up {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(record['up']))}",
             f"  reason: {found.get('reason') or 'no panic report was written: a power cut, or a forced restart'}"]
    if found.get("memory"):
        lines.append(f"  compressed memory: {found['memory']}")
    if record.get("last_look"):
        lines.append(f"  the runaway guard last looked at about {time.strftime('%H:%M:%S', time.localtime(record['last_look']))}")
    memory = caps.get("memory")
    lines += [f"  {memory.full(row)}" for row in record.get("last") or []] if memory else []
    waiting = held()
    for name, row in sorted((record.get("ran") or {}).items()):
        lines.append(f"  {name} ran{' (held)' if name in waiting else ''}:")
        lines += [f"    {'heavy: ' if command == row.get('heavy') else ''}{command}" for command in dict.fromkeys(filter(None, [row.get("heavy"), *row["commands"]]))]
    if not record.get("ran"):
        lines.append("  no worker had a command running, as far as athena knows")
    if waiting:
        lines.append("held until you say: athena revive --release <w> brings one back, athena retire <w> ends it")
    return lines


def _configure(p):
    p.add_argument("--json", action="store_true")


def _run(args):
    record = store.read_dict(store.path(RECORD))
    print(json.dumps({**record, "held": held()}, indent=1) if args.json else "\n".join(describe(record)))
    return 0


def commands():
    return {"crash": caps.Command(SUMMARY, _configure, _run)}
