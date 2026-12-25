#!/usr/bin/python3
"""The runaway stop leaves an app a worker opened alone: the proof tests/test_runaway.py can't give, as its sandbox opens no app.

    /usr/bin/python3 scripts/open-app-proof.py

A stand-in for a worker's Claude opens three copies of a tiny app (no window, each ends by itself in 20 s) with `open`, and starts four
detached sleepers. The guard looks, on a scratch state dir, with its limit at 2. Passes when the sleepers are frozen and then killed, and
no app is ever signalled. It signals only what it started."""
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True
PLIST = """<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict><key>CFBundleExecutable</key><string>Tiny</string>
<key>CFBundleIdentifier</key><string>local.athena.open-app-proof</string><key>CFBundlePackageType</key><string>APPL</string>
<key>LSUIElement</key><true/></dict></plist>"""
CLAUDE = """import os, signal, subprocess, sys, time
signal.alarm(25)
for _ in range(3):
    subprocess.run(["/usr/bin/open", "-g", "-n", sys.argv[1]])
for _ in range(4):
    if not os.fork():
        os.setsid()
        if os.fork():
            os._exit(0)
        signal.alarm(20)
        os.execv(sys.executable, [sys.executable, "-c", "import time; time.sleep(20)", sys.argv[1]])
time.sleep(25)
"""


def main():
    place = Path(tempfile.mkdtemp(prefix="open-app-", dir=f"/private/tmp/claude-{os.getuid()}"))
    app, state = place / "Tiny.app", place / "state"
    (app / "Contents/MacOS").mkdir(parents=True)
    (state / "run").mkdir(parents=True)
    (state / ".athena-scratch").write_text("")
    (state / "config.json").write_text('{"rex": {"runaway_processes": 2, "runaway_memory": 0}}')
    (app / "Contents/Info.plist").write_text(PLIST)
    (place / "tiny.c").write_text("#include <unistd.h>\nint main(void) { alarm(20); sleep(20); return 0; }\n")
    subprocess.run(["/usr/bin/cc", "-o", str(app / "Contents/MacOS/Tiny"), str(place / "tiny.c")], check=True)
    for key in [k for k in os.environ if k.startswith(("ATHENA_", "REX_"))]:
        del os.environ[key]
    os.environ["ATHENA_STATE_DIR"] = str(state)
    from athena.caps import runaway
    from athena.kernel import procs

    claude = subprocess.Popen([sys.executable, "-c", CLAUDE, str(app), "--name", "proof"],
                              env={**os.environ, "ATHENA_WORKER": "proof", "REX_BLOCK": f"block:{place.name}"})
    (state / "run/proof.pid").write_text(str(claude.pid))

    def started(name):
        """Of this run alone: each has this run's folder in its arguments."""
        return [p for p in map(procs.look, procs.pids()) if p and p.ppid == 1 and p.name == name and str(place) in " ".join(procs.arguments(p.pid)[0])]
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not (len(started("Tiny")) == 3 and len(started("Python")) == 4):
        time.sleep(0.1)
    apps, children = started("Tiny"), started("Python")
    checks = [("three apps run, opened by the worker and carrying its name", len(apps) == 3 and all(procs.arguments(p.pid)[1].get("ATHENA_WORKER") == "proof" for p in apps)),
              ("four detached children run", len(children) == 4)]
    found = runaway.Guard().step()
    time.sleep(0.3)
    checks += [("the children are frozen", [(n, r["count"]) for n, r in found] == [("proof", 4)] and all(p and p.stopped for p in map(procs.same, children))),
               ("no app is", all(p and not p.stopped for p in map(procs.same, apps)))]
    if found:
        checks.append(("a kill ends the children alone", runaway.decide("proof", signal.SIGKILL) == (4, 0, 0)))
    checks.append(("every app still runs", all(map(procs.same, apps))))
    claude.kill()
    claude.wait()
    print(f"coalitions: the worker and its children {sorted({procs.coalition(os.getpid())})}, the apps {[procs.coalition(p.pid) for p in apps]}")
    for what, passed in checks:
        print("PASS" if passed else "FAIL", what)
    return 0 if all(passed for _, passed in checks) else 1


if __name__ == "__main__":
    sys.exit(main())
