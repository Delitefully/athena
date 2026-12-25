"""Reads what the memory helper writes: a small root program (scripts/memory-helper/), optional, that puts one line on disk every 5 s with
the memory of the largest system extension (an endpoint security agent is one), swap, free memory, how many processes run and start, and the
programs that hold the most. Only root may read a system extension's memory, so only a root program can; athena itself never runs as root, never installs the helper and
never talks to it. The human installs it: `athena memory` prints the command. Everything else works without it."""
import json
import os
import re
import time

from athena.kernel import caps, store, world

SUMMARY = "what takes this Mac's memory, from the optional root helper, and how to install it"
LOG = "/var/log/athena-memory.log"
PLIST = "/Library/LaunchDaemons/athena-memory.plist"
VERSION = 1  # of the lines the helper writes: another one means the helper is from another athena
STALE = 60
LINE_MAX = 2048  # the helper's longest line


def log_file():
    """The helper's own file, or a stand-in a test names. None where the real Mac is out of reach (kernel/world.py)."""
    named = os.environ.get("ATHENA_MEMORY_LOG")
    if named and not world._is_real_place(named):
        return named
    return LOG if world.enabled() else None


def installed() -> bool:
    return os.path.exists(os.environ.get("ATHENA_MEMORY_PLIST") or PLIST)


def script(name) -> str:
    return str(store.ROOT / "scripts" / "memory-helper" / name)


def _row(raw):
    try:
        row = json.loads(raw)
        return row if isinstance(row, dict) and isinstance(row.get("at"), (int, float)) and isinstance(row.get("top"), list) else None
    except ValueError:
        return None


def last_lines(count, until=None) -> list:
    """The newest `count` lines, oldest first, of those written before `until`: after a crash, the last ones before it. A line cut off by
    the crash is skipped."""
    path, rows = log_file(), []
    for place in (path, f"{path}.1") if path else ():
        try:
            with open(place, "rb") as f:
                if until is None:
                    f.seek(max(0, os.fstat(f.fileno()).st_size - (count + 1) * LINE_MAX))
                found = [row for row in map(_row, f.read().splitlines()) if row and (until is None or row["at"] < until)]
        except OSError:
            continue
        rows = found[-count:] + rows if place == path else (found + rows)[-count:]
        if len(rows) >= count:
            break
    return rows[-count:]


def _gb(mb) -> str:
    return "? GB" if mb is None else f"{float(mb) / 1024:.1f} GB"


def _named(top) -> tuple:
    """(program, count, MB) of one of a line's programs; the helper's names are plain already, and a line to HQ takes fewer letters."""
    name, count, mb = (list(top) + [0, 0, 0])[:3]
    return re.sub(r"[^A-Za-z0-9._+-]+", "-", str(name))[:16].strip("-") or "unnamed", int(count), mb


def short(row) -> str:
    """A line's few words in the watch's crash line."""
    free = row.get("free")
    said = time.strftime("%H:%M", time.localtime(row["at"])) + ("" if free is None else f" free {int(free)}") + ("" if row.get("swap_mb") is None else f" swap {_gb(row['swap_mb'])}")
    if row["top"]:
        name, count, mb = _named(row["top"][0])
        said += f" {name} x{count} {_gb(mb)}"
    return said


def _extension(row) -> str:
    """The largest system extension, by its own program's name."""
    found = row.get("extension")
    if not isinstance(found, dict):
        return "no system extension running"
    cpu = found.get("cpu")
    return f"{found.get('name')} {_gb(found.get('mb'))}" + (f" and {float(cpu):.2f} of a core" if isinstance(cpu, (int, float)) else "")


def _mac(row) -> str:
    started = row.get("started")
    free = row.get("free")
    return (f"{'?' if free is None else int(free)}% free, swap {_gb(row.get('swap_mb'))}, compressed {_gb(row.get('compressed_mb'))}, {row.get('procs')} processes"
            + (f", {float(started):.0f} started a second" if isinstance(started, (int, float)) else ""))


def full(row) -> str:
    top = ", ".join(f"{name} x{count} {_gb(mb)}" for name, count, mb in (((list(t) + [0, 0, 0])[:3]) for t in row["top"]))
    return f"{time.strftime('%H:%M:%S', time.localtime(row['at']))}  {_mac(row)}; {_extension(row)}; most: {top}"


def checks(ctx):
    path = log_file()
    if path is None:
        return [caps.Check("memory-helper", True, "not read here")]
    row = (last_lines(1) or [None])[0]
    if row is None and not installed():
        return [caps.Check("memory-helper", True, f"not installed, so the memory of system extensions, such as a security agent, is not on record. To install it: sudo {script('install.sh')}",
                           short="not installed")]
    if row is None:
        return [caps.Check("memory-helper", False, f"installed, and has written nothing to {path}: sudo {script('install.sh')} installs it again", grace=60.0, short="silent")]
    age = int(time.time() - row["at"])
    if not -60 < age < STALE:
        return [caps.Check("memory-helper", False, f"stale: its last line is {age}s old. sudo {script('install.sh')} installs it again, and uninstall.sh beside it takes it out",
                           grace=60.0, short="stale")]
    if row.get("v") != VERSION:
        return [caps.Check("memory-helper", False, f"from another athena: sudo {script('install.sh')} updates it", short="outdated")]
    return [caps.Check("memory-helper", True, f"{_extension(row)}; {_mac(row)}; {max(age, 0)}s ago")]


def _configure(p):
    p.add_argument("count", nargs="?", type=int, default=12, help="how many of its last lines (12: a minute)")
    p.add_argument("--json", action="store_true")


def _run(args):
    rows = last_lines(max(1, args.count))
    if args.json:
        print(json.dumps(rows))
        return 0
    if rows:
        print("\n".join(map(full, rows)))
    print(f"{'update it' if installed() else 'the helper is not installed. Install it'}: sudo {script('install.sh')}\ntake it out: sudo {script('uninstall.sh')}")
    return 0


def commands():
    return {"memory": caps.Command(SUMMARY, _configure, _run)}
