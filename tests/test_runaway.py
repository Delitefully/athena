"""The guards against a worker's command taking the Mac down: the process limit, the runaway stop, and what athena does and says after
a crash. The programs that multiply here are tests/fixtures/rehearsal.py, which ends by itself at 40 copies and 10 seconds."""
import json
import os
import resource
import signal
import subprocess
import sys
import time
from unittest import mock

from harness import BIN, ROOT, Case

from athena.kernel import agents, config, procs, store

REHEARSAL = ROOT / "tests" / "fixtures" / "rehearsal.py"
CAP = 40


class Rehearsal:
    """One run of the rehearsal: what it wrote down, and the end of whatever of it still runs."""

    def __init__(self, case, name="rehearsal"):
        self.case, self.folder = case, case.tmp / name
        self.folder.mkdir()
        (self.folder / "count").write_text("1")  # the first copy, which the test starts
        self.known = {}  # pid -> Proc: a pid seen as a copy, by the number the kernel never gives twice
        case.addCleanup(self.end)

    def argv(self, between) -> list:
        return [sys.executable, "-B", str(REHEARSAL), str(self.folder), str(between)]

    def lines(self, name) -> list:
        path = self.folder / name
        return [(int(pid), float(at)) for pid, at in map(str.split, path.read_text().splitlines())] if path.exists() else []

    def copies(self) -> list:
        """The copies alive now, each checked to be one by its own command line."""
        for pid, _ in self.lines("copies"):
            if pid not in self.known:
                now = procs.look(pid)
                if now and str(self.folder) in procs.arguments(pid)[0]:
                    self.known[pid] = now
        return [now for now in map(procs.same, self.known.values()) if now and not now.zombie]

    def end(self):
        """SIGKILL, as a frozen copy takes nothing less. Only pids just checked to be copies this test started."""
        for _ in range(20):
            left = self.copies()
            for copy in left:
                if copy.pid > 1:
                    try:
                        os.kill(copy.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            if not left:
                return
            time.sleep(0.05)


class ProcessLimit(Case):
    """Guard 1. The kernel counts all of the user's processes, and others come and go while a test runs: each check leaves room for that."""

    def heavy(self, argv, margin, **env):
        self.write_config(rex={"heavy_processes": margin})
        return subprocess.run([str(BIN), "heavy", "--wait", "30", "--", *argv], capture_output=True, text=True, timeout=60,
                              env={**os.environ, **env})

    def test_a_program_that_multiplies_is_refused_by_the_kernel(self):
        run = Rehearsal(self)
        self.heavy(run.argv(0.05), 12)
        self.assertTrue(run.lines("refused"), "every copy could start another")
        self.assertLess(len(run.lines("copies")), CAP)

    def test_a_detached_grandchild_cannot_get_past_the_limit(self):
        """It has a session of its own and belongs to pid 1 by the time it looks: nothing ties it to `athena heavy` but the limit."""
        out = self.tmp / "grandchild"
        script = self.tmp / "detach.py"
        script.write_text(f"""import os, resource, signal, time
signal.alarm(20)
if os.fork():
    os._exit(0)
os.setsid()
if os.fork():
    os._exit(0)
signal.alarm(20)
while os.getppid() != 1:
    time.sleep(0.01)
soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)
try:
    resource.setrlimit(resource.RLIMIT_NPROC, (hard + 1, hard + 1))
    raised = True
except (OSError, ValueError):
    raised = False
started = []
refused = False
for _ in range(30):
    try:
        pid = os.fork()
    except BlockingIOError:
        refused = True
        break
    if not pid:
        time.sleep(1)
        os._exit(0)
    started.append(pid)
for pid in started:
    os.waitpid(pid, 0)
with open({str(out)!r} + ".new", "w") as f:
    f.write(repr((soft, hard, raised, refused, len(started))))
os.rename({str(out)!r} + ".new", {str(out)!r})
""")
        before = len(procs.pids())
        self.assertEqual(self.heavy([sys.executable, str(script)], 10).returncode, 0)
        deadline = time.monotonic() + 20
        while not out.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        soft, hard, raised, refused, started = eval(out.read_text())  # what this test's own script wrote
        self.assertEqual(soft, hard)
        self.assertLess(abs(hard - before), 400, "the limit is counted from what runs now")
        self.assertFalse(raised, "it could raise its own limit")
        self.assertTrue(refused, f"it started {started} more")

    def limit_under(self, margin):
        out = self.heavy([sys.executable, "-c", "import resource; print(*resource.getrlimit(resource.RLIMIT_NPROC))"], margin)
        return tuple(map(int, out.stdout.split()))

    def test_it_is_on_by_default_and_config_moves_it_or_turns_it_off(self):
        mine = resource.getrlimit(resource.RLIMIT_NPROC)
        self.assertEqual(config.REX_DEFAULTS["heavy_processes"], 300)
        self.assertLess(self.limit_under(None)[1], mine[1])
        self.assertGreater(self.limit_under(1000)[1], self.limit_under(None)[1] + 300)
        self.assertEqual(self.limit_under(0), mine)
        self.assertEqual(self.limit_under(False), mine)

    def test_a_value_that_is_no_count_leaves_the_guard_on(self):
        for value in ("300", -5, 2.5, True, []):
            self.write_config(rex={"heavy_processes": value})
            self.assertEqual(procs.margin("heavy_processes"), 300, value)

    def test_the_limit_never_rises_above_the_one_the_session_is_under(self):
        with mock.patch("resource.getrlimit", return_value=(500, 500)), mock.patch.object(procs, "pids", return_value=[2] * 400):
            self.assertEqual(procs.ceiling(300), 500)
            self.assertEqual(procs.ceiling(50), 450)
        with mock.patch.object(procs, "pids", return_value=[]):
            self.assertEqual(procs.ceiling(300), 0, "a count nobody could read sets no limit")

    def test_a_command_that_ends_at_its_limit_says_so(self):
        run = Rehearsal(self)
        script = f"import subprocess, sys, time; subprocess.Popen({run.argv(0.02)!r}, start_new_session=True); time.sleep(3); sys.exit(1)"
        out = self.heavy([sys.executable, "-c", script], 12)
        self.assertEqual(out.returncode, 1)
        self.assertIn("ended at its process limit", out.stderr)
        self.assertNotIn("process limit", self.heavy([sys.executable, "-c", "raise SystemExit(1)"], 300).stderr)

    def test_a_workers_session_starts_under_its_own_limit(self):
        """The launcher's own text, run by a real shell with a stand-in for the worker's Claude."""
        os.environ["ATHENA_CLAUDE"] = f"{sys.executable} -c 'import resource; print(*resource.getrlimit(resource.RLIMIT_NPROC))'"
        config.reset()
        mine = resource.getrlimit(resource.RLIMIT_NPROC)[1]

        def limits(processes):
            path = agents.launcher("w", self.tmp, [], processes=processes)
            out = subprocess.run(["/bin/sh", str(path)], capture_output=True, text=True, timeout=30)
            return tuple(map(int, out.stdout.split()))
        soft, hard = limits(1500)
        self.assertEqual(soft, hard)
        self.assertLess(abs(hard - 1500 - len(procs.pids())), 400)
        self.assertEqual(limits(0)[1], mine)

    def test_every_worker_is_launched_with_it_and_hq_is_not(self):
        backend = mock.Mock()
        agents.start(backend, "w", "w", self.tmp, ["--name", "w"])
        self.assertIn("ulimit -u $((running + 1500))", store.path("run", "w.sh").read_text())
        agents.restart(mock.Mock(spaces=lambda: []), {}, "athena", self.tmp, ["--name", "athena"])
        self.assertNotIn("ulimit", store.path("run", "athena.sh").read_text())
        self.write_config(rex={"worker_processes": 0})
        agents.start(backend, "w", "w", self.tmp, ["--name", "w"])
        self.assertNotIn("ulimit", store.path("run", "w.sh").read_text())


if __name__ == "__main__":
    import unittest
    unittest.main()
