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

from athena.caps import runaway, watch
from athena.cli import UserError
from athena.kernel import agents, caps, config, procs, store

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


class Stop(Case):
    """Guard 2, on real processes: each worker's Claude is a stand-in python under `--name <worker>`, started by the test."""

    def setUp(self):
        super().setUp()
        self.BLOCK = f"block:{self.tmp.name}"  # as each worker has a pane of its own: nothing another test left can be this one's
        self.started = []
        self.addCleanup(self.end_all)
        self.limit(8)

    def limit(self, processes, memory=0):
        self.write_config(rex={"heavy_processes": 0, "runaway_processes": processes, "runaway_memory": memory})

    def end_all(self):
        """What the guard froze first: a frozen process ends by no time limit of its own."""
        for name in self.frozen():
            runaway._decide(name, signal.SIGKILL)
        for proc in self.started:
            if proc.poll() is None:
                proc.kill()
            proc.wait()

    def claude(self, name="w1", then=(), env=None, title=None):
        """A stand-in for `name`'s Claude: it runs `then`, one program, and stays up to 30 s."""
        code = "import json, signal, subprocess, sys, time; signal.alarm(30)\nthen = json.loads(sys.argv[1])\nif then: subprocess.Popen(then)\ntime.sleep(30)"
        proc = subprocess.Popen([sys.executable, "-B", "-c", code, json.dumps([str(a) for a in then]), "--name", title or name],
                                env={**os.environ, "ATHENA_WORKER": name, "REX_BLOCK": self.BLOCK, **(env or {})},
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.started.append(proc)
        agents.pid_file(name).parent.mkdir(exist_ok=True)
        agents.pid_file(name).write_text(str(proc.pid))
        self.until(lambda: "--name" in procs.arguments(proc.pid)[0], "its Claude is up")
        return proc

    def until(self, true, what, timeout=20):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if true():
                return
            time.sleep(0.02)
        self.fail(f"not in {timeout}s: {what}")

    def detached(self, count, env):
        """`count` sleepers whose parent is gone before anyone could look: [Proc]. Each ends by itself in 20 s."""
        code = ("import os, signal, sys, time\nfor _ in range(int(sys.argv[1])):\n    if not os.fork():\n        os.setsid(); signal.alarm(20)\n"
                "        os.execv(sys.executable, [sys.executable, '-c', 'import time; time.sleep(20)', sys.argv[2]])\n")
        mark = str(self.tmp / f"mark-{len(self.started)}-{count}-{len(env)}")
        subprocess.run([sys.executable, "-B", "-c", code, str(count), mark], env={**os.environ, **env}, check=True, timeout=20,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        found = []

        def all_up():
            found[:] = [p for p in map(procs.look, procs.pids()) if p and p.ppid == 1 and mark in procs.arguments(p.pid)[0]]
            return len(found) == count
        self.until(all_up, f"{count} detached sleepers")
        self.addCleanup(lambda: [os.kill(p.pid, signal.SIGKILL) for p in found if procs.same(p)])
        return found

    def frozen(self):
        return store.read_dict(store.path("runaway.json")).get("frozen") or {}

    def stopped(self, found) -> list:
        return [bool(now and now.stopped) for now in map(procs.same, found)]

    def test_the_rehearsal_is_frozen_by_the_guard_alone(self):
        """No process limit here: the guard's own process, at its own pace, stops a program that doubles every second and a half."""
        guard = subprocess.Popen([str(BIN), "runaway", "watch"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.started.append(guard)
        self.until(lambda: store.path("run", "runaway-beat.json").exists(), "the guard looks")
        self.limit(5)
        run = Rehearsal(self)
        claude = self.claude(then=run.argv(1.5))
        began = time.time()
        self.until(self.frozen, "it froze them")
        took = time.time() - began
        copies = run.copies()
        self.assertTrue(copies)
        self.until(lambda: all(self.stopped(copies)), "every copy is stopped", 2)
        started = len(run.lines("copies"))
        time.sleep(2)  # any copy left running would have started another by now
        self.assertEqual(len(run.lines("copies")), started)
        self.assertLess(started, CAP)
        self.assertFalse(run.lines("refused"), "guard 1 had a hand in it")
        self.assertFalse(procs.look(claude.pid).stopped, "the worker's own Claude goes on")
        if os.environ.get("REHEARSAL_SAY"):
            print(f"\nguard 2 alone: frozen {took:.1f} s after the start, {started} copies at most", file=sys.stderr)
        guard.terminate()
        guard.communicate()

        row = self.frozen()["w1"]
        self.assertEqual(row["count"], len(copies))
        self.assertGreater(row["bytes"], 0)
        lines = runaway.tick(caps.CTX, time.time())
        self.assertEqual([(line.kind, line.worker) for line in lines], [("wake", "w1")])
        self.assertRegex(watch.allow_line(watch.safe(lines[0].text)) or "", r"^w1 runaway frozen: \d+ processes mostly Python \d+\.\d GB - too many processes$")
        self.assertEqual(runaway.tick(caps.CTX, time.time()), [], "told once")
        check = runaway.checks(caps.CTX)[0]
        self.assertFalse(check.ok)
        self.assertIn("athena runaway release", check.detail)

        out = self.cli("runaway", "kill", "w1")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.until(lambda: not run.copies(), "every copy is killed")
        self.assertIsNone(claude.poll())
        self.assertEqual(self.frozen(), {})

    def test_what_hq_releases_goes_on_and_is_not_frozen_again_at_once(self):
        self.limit(2)
        self.claude()
        found = self.detached(4, {"ATHENA_WORKER": "w1", "REX_BLOCK": self.BLOCK})
        guard = runaway.Guard()
        self.assertEqual([name for name, _ in guard.step()], ["w1"])
        self.until(lambda: all(self.stopped(found)), "the detached copies are stopped", 2)
        out = self.cli("runaway", "release", "w1")
        self.assertIn("4 processes go on", out.stdout)
        self.until(lambda: not any(self.stopped(found)), "they go on", 2)
        self.assertEqual(guard.step(), [])
        self.assertFalse(any(self.stopped(found)))

    def test_a_worker_cannot_release_its_own(self):
        with mock.patch.dict(os.environ, {"ATHENA_WORKER": "w1"}), self.assertRaisesRegex(UserError, "HQ's"):
            runaway._decide("w1", signal.SIGCONT)

    def test_what_is_not_proven_a_workers_is_left_alone_and_said(self):
        """The same program, detached the same way: under another worker's name, and from another pane of the same name."""
        self.claude()  # the limit is 8: more than the few orphans any Mac has
        found = self.detached(8, {"ATHENA_WORKER": "w1", "REX_BLOCK": "block:someone-elses"}) + self.detached(8, {"ATHENA_WORKER": "w9"})
        guard = runaway.Guard()
        self.assertEqual(guard.step(), [])
        self.assertFalse(any(self.stopped(found)))
        lines = runaway.tick(caps.CTX, time.time())
        self.assertEqual([line.kind for line in lines], ["wake"])
        self.assertRegex(watch.allow_line(watch.safe(lines[0].text)) or "", r"^runaway not frozen: \d+ Python \S+ GB - too many processes - no worker proven$")
        guard.step()
        self.assertEqual(runaway.tick(caps.CTX, time.time()), [])

    def test_neither_hq_nor_another_worker_nor_athenas_own_commands_are_touched(self):
        self.limit(2)
        four = [sys.executable, "-B", "-c", "import subprocess, sys, time\nfor _ in range(4): subprocess.Popen(['/bin/sleep', '15'])\ntime.sleep(15)"]
        busy = [self.claude("athena", four), self.claude("w1", four)]
        self.claude("calm", ["/bin/sleep", "15"])
        own = self.claude("w2", [sys.executable, "-c", "import time; time.sleep(15)", runaway.ATHENA])

        def started_by(uniques):
            return {p.unique for p in map(procs.look, procs.pids()) if p and p.parent_unique in uniques}
        for claude in busy:
            root = {procs.look(claude.pid).unique}
            self.until(lambda: len(started_by(started_by(root))) == 4, "its four sleepers run")
        guard = runaway.Guard()
        self.assertEqual([name for name, _ in guard.step()], ["w1"])
        self.assertEqual(self.frozen()["w1"]["count"], 5)
        self.limit(1)
        self.assertEqual(guard.step(), [])
        with mock.patch.object(guard, "trips", return_value=[("w2", runaway.WHY_COUNT)]):
            self.assertEqual(guard.step(), [], "athena's own command may hold a lock the others wait for")
        self.assertIsNone(own.poll())

    def test_a_pid_file_that_names_another_process_is_no_worker(self):
        self.claude("w1", title="someone-else")
        self.claude("w2", env={"ATHENA_WORKER": "w3"})
        guard = runaway.Guard()
        guard.scan(time.time())
        self.assertEqual(guard.workers(), {})

    def test_a_pid_that_is_another_process_by_now_is_never_signalled(self):
        sleeper = subprocess.Popen(["/bin/sleep", "20"])
        self.started.append(sleeper)
        now = procs.look(sleeper.pid)
        for pids, boot in (([[now.pid, now.unique + 1]], procs.boot()), ([[now.pid, now.unique]], "another start of the Mac"),
                           ([[1, 1], [0, 0], [-1, 0]], procs.boot())):
            store.write_json(store.path("runaway.json"), {"frozen": {"w1": {"at": 0, "count": 1, "pids": pids, "boot": boot}}})
            with mock.patch.object(runaway.sandbox, "kill") as kill:
                self.assertEqual(runaway._decide("w1", signal.SIGKILL)[0], 0)
            kill.assert_not_called()

    GB = 1 << 30

    def trips(self, *looks, released=None):
        """What the guard would freeze after looks of (seconds, percent free, {worker: GB}), on a Mac with 48 GB."""
        self.limit(200, 10)
        if released is not None:
            store.write_json(store.path("runaway.json"), {"released": {"a": {"at": released, "count": 5}}})
        guard = runaway.Guard()
        out = []
        for at, level, held in looks:
            sizes = {n: gb * self.GB for n, gb in enumerate(held.values(), 2)}
            rows = {name: [procs.Proc(n, 1, n, 1, False, False, "x")] for n, name in enumerate(held, 2)}
            with mock.patch.object(guard, "workers", return_value=rows), mock.patch.object(procs, "footprint", sizes.get), \
                    mock.patch.object(procs, "memory", return_value=(level, 48 * self.GB)):
                out = guard.trips(at)
        return out

    def test_low_memory_freezes_the_worker_that_holds_much_of_it(self):
        self.assertEqual(self.trips((0, 9, {"a": 20, "b": 3})), [("a", "memory low")])
        self.assertEqual(self.trips((0, 11, {"a": 20, "b": 3})), [])
        self.assertEqual(self.trips((0, 5, {"a": 4, "b": 3})), [], "no worker holds a fifth of the Mac's memory")
        self.assertEqual(self.trips((0, None, {"a": 20})), [], "memory nobody could read")

    def test_memory_that_falls_fast_freezes_the_worker_that_takes_it_before_the_floor(self):
        """As on the day: 0.6 points a second."""
        falling = [(t, 30 - 0.6 * t, {"a": 10 + 0.3 * t}) for t in range(0, 18, 2)]
        self.assertEqual(self.trips(*falling), [("a", "memory falling fast")])
        self.assertEqual(self.trips(*[(t, level, {"a": 20}) for t, level, _ in falling]), [], "it holds much, and someone else takes it")
        self.assertEqual(self.trips(*[(t, level + 45, held) for t, level, held in falling]), [], "there is plenty left")

    def test_a_worker_hq_released_is_spared_for_the_same_memory_until_it_is_nearly_gone(self):
        self.assertEqual(self.trips((1000, 9, {"a": 20}), released=900), [])
        self.assertEqual(self.trips((1000, 4, {"a": 20}), released=900), [("a", "memory low")])
        self.assertEqual(self.trips((9000, 9, {"a": 20}), released=900), [("a", "memory low")])

    def test_doctor_says_whether_it_looks_and_starts_it_only_on_the_real_mac(self):
        self.assertTrue(runaway.checks(caps.CTX)[0].ok, "a state dir nothing ran on")
        store.write_json(store.path("run", "runaway-beat.json"), {"at": time.time(), "cpu_percent": 0.1})
        self.assertIn("0.1% of a core", runaway.checks(caps.CTX)[0].detail)
        store.write_json(store.path("run", "runaway-beat.json"), {"at": time.time() - 600})
        check = runaway.checks(caps.CTX)[0]
        self.assertFalse(check.ok)
        self.assertIsNone(check.repair, "the door is shut: nothing is started from a test")
        with mock.patch.object(runaway.world, "enabled", return_value=True):
            self.assertEqual(runaway.checks(caps.CTX)[0].repair, runaway._start_detached)

    def test_quit_athena_ends_it(self):
        store.write_json(store.path("services-stopped.json"), {"at": time.time()})
        out = self.cli("runaway", "watch")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_its_job_is_one_launchd_does_not_hold_back(self):
        from athena.caps import services
        job = next(s for s in services.wanted(caps.CTX) if s.name == "runaway")
        self.assertEqual(services.plist_for(job)["ProcessType"], "Interactive")


if __name__ == "__main__":
    import unittest
    unittest.main()
