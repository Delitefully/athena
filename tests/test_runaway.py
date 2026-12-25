"""The guards against a worker's command taking the Mac down: the process limit, the runaway stop, and what athena does and says after
a crash. The programs that multiply here are tests/fixtures/rehearsal.py, which ends by itself at 40 copies and 10 seconds."""
import json
import os
import plistlib
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

from harness import BIN, ROOT, Case
from test_revive import NOW, ReviveCase

from athena.caps import crash, heavy, memory, runaway, watch
from athena.cli import UserError
from athena.kernel import agents, caps, config, ledger, procs, store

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
        if os.environ.get("REHEARSAL_SAY"):
            took = run.lines("refused")[0][1] - run.lines("copies")[0][1]
            print(f"\nguard 1 alone: refused {took:.1f} s after the first copy began, {len(run.lines('copies'))} copies at most", file=sys.stderr)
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
        lines = [line for line in runaway.tick(caps.CTX, time.time()) if line.worker]  # at so low a limit, a Mac's own orphans may be said too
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
            runaway.decide("w1", signal.SIGCONT)

    def full_disk(self):
        """Every write athena makes in the state dir fails, whoever makes it."""
        real = open

        def none_left(path, mode="r", *args, **kwargs):
            if set(mode) & set("wa+") and str(path).startswith(str(self.state)):
                raise OSError(28, "No space left on device")
            return real(path, mode, *args, **kwargs)
        return mock.patch("builtins.open", none_left)

    def test_on_a_full_disk_a_freeze_is_said_seen_and_let_go(self):
        for sig, after in ((signal.SIGCONT, "they go on"), (signal.SIGKILL, "they are killed")):
            self.limit(2)
            claude = self.claude()
            found = self.detached(4, {"ATHENA_WORKER": "w1", "REX_BLOCK": self.BLOCK})
            guard = runaway.Guard()
            with self.full_disk():
                self.assertEqual([name for name, _ in guard.step()], ["w1"])
                self.until(lambda: all(self.stopped(found)), "they are stopped", 2)
                self.assertFalse(store.path("runaway.json").exists())
                self.assertEqual([line.worker for line in runaway.tick(caps.CTX, time.time()) if line.worker], ["w1"], "HQ is told")
                self.assertEqual([line.worker for line in runaway.tick(caps.CTX, time.time()) if line.worker], [], "once")
                self.assertIn("w1 runaway frozen: 4 processes", runaway.checks(caps.CTX)[0].detail)
                self.assertIn("w1 runaway frozen: 4 processes", self.cli("runaway").stdout, "and another process sees it")
                self.assertEqual(runaway.decide("w1", sig), (4, 0, 0))
                self.until(lambda: not any(self.stopped(found)), after, 2)
                self.assertEqual(runaway.load()["frozen"], {})
                if sig == signal.SIGCONT:
                    self.assertEqual(guard.step(), [], "the release holds without the file")
            for proc in found:
                if procs.same(proc):
                    os.kill(proc.pid, signal.SIGKILL)
            runaway.save({})  # there is room again: back on the disk, and out of the memory
            self.assertIsNone(runaway._in_memory())
            self.assertEqual(store.read_dict(store.path("runaway.json")), {})
            store.path("runaway.json").unlink()
            claude.kill()  # or the next round's worker has two
            claude.wait()

    def test_on_a_full_disk_the_guard_still_starts_and_looks(self):
        """What it does first after a crash is a write too."""
        looked = []

        def step(guard):
            looked.append(1)
            if len(looked) == 3:
                raise SystemExit(0)
            return []
        store.write_json(store.path("crash.json"), {"boot": "the start before", "up": 1})
        with self.full_disk(), mock.patch.object(runaway.Guard, "step", step), mock.patch.object(runaway.signal, "signal"), \
                mock.patch.object(runaway.os, "open", side_effect=OSError(28, "No space left on device")), mock.patch("builtins.print"):
            self.assertEqual(runaway.watch(every=0.01), 0)
        self.assertEqual(len(looked), 3)
        self.assertEqual(store.read_dict(store.path("crash.json"))["boot"], "the start before", "still to be judged, once there is room")

    def test_a_freeze_whose_record_fails_for_any_reason_is_recorded_at_the_next_look(self):
        self.limit(2)
        self.claude()
        self.detached(4, {"ATHENA_WORKER": "w1", "REX_BLOCK": self.BLOCK})
        guard = runaway.Guard()
        with mock.patch.object(runaway, "_locked", side_effect=OSError(23, "Too many open files in system")), mock.patch("builtins.print"), \
                mock.patch.object(guard, "unproven"):
            self.assertEqual([name for name, _ in guard.step()], ["w1"])
        self.assertEqual(self.frozen(), {})
        self.assertEqual(guard.step(), [])
        self.assertEqual(self.frozen()["w1"]["count"], 4)

    def test_children_of_a_dead_unreaped_process_are_still_the_workers(self):
        """The middle ones never reaped show no coalition, and /usr/bin/perl's environment is hidden: only their parents tell."""
        self.limit(3)
        forks = "for (1..5) { if (!fork) { if (!fork) { alarm 20; sleep 20 } sleep 1; exit } } alarm 20; sleep 20"
        claude = self.claude(then=["/usr/bin/perl", "-e", forks])
        guard = runaway.Guard()

        def middle_dead():
            guard.scan(time.time())
            mine = [p for p in guard.alive if guard.owner[p.unique] == "w1" and p.name.startswith("perl")]
            return sum(p.zombie for p in mine) == 5 and sum(p.ppid == 1 for p in mine) == 5
        self.until(lambda: sum(p.zombie and p.name.startswith("perl") for p in map(procs.look, procs.pids()) if p) >= 5, "the middle ones are dead")
        self.assertTrue(middle_dead(), "seen first when they are dead already")
        self.assertEqual([(name, row["count"]) for name, row in guard.step()], [("w1", 6)])
        self.assertIsNone(claude.poll())

    def test_what_an_earlier_claude_left_is_still_the_workers_after_a_relaunch_elsewhere(self):
        """Under another Rex server the new Claude is in another coalition; the old one's children, and what those start now, are not."""
        self.limit(2)
        old = self.claude(then=[sys.executable, "-c", "import subprocess, sys, time\ntime.sleep(2)\nfor _ in range(4): subprocess.Popen(['/bin/sleep', '15'])\ntime.sleep(15)"])
        guard = runaway.Guard()
        self.until(lambda: guard.scan(time.time()) or len(guard.of("w1")) == 1, "its child is seen")
        old.kill()
        old.wait()
        new, real = self.claude(), procs.coalition
        with mock.patch.object(procs, "coalition", lambda pid: 4040 if pid == new.pid else real(pid)):
            guard.scan(time.time())
            self.until(lambda: guard.scan(time.time()) or len(guard.of("w1")) == 5, "the old child's own are the worker's")
            self.assertEqual([name for name, _ in guard.step()], ["w1"])

    def test_an_app_a_worker_opened_is_never_signalled_though_it_carries_the_workers_environment(self):
        """launchd starts an opened app in a coalition of its own; a detached child stays in the worker's. The sandbox lets no test open a real
        one, so here a real detached process reads as an app does. scripts/open-app-proof.py opens real ones."""
        self.limit(2)
        self.claude()
        carries = {"ATHENA_WORKER": "w1", "REX_BLOCK": self.BLOCK}
        apps, children, unread = self.detached(4, carries), self.detached(3, {**carries, "ONE": "1"}), self.detached(5, {**carries, "TWO": "2"})
        real, elsewhere = procs.coalition, {**{p.pid: 4040 + n for n, p in enumerate(apps)}, **{p.pid: 0 for p in unread}}
        self.assertNotEqual(real(os.getpid()), 0)
        self.assertEqual({real(p.pid) for p in children}, {real(os.getpid())}, "a detached, exec'd child keeps its starter's")
        with mock.patch.object(procs, "coalition", lambda pid: elsewhere.get(pid) or (0 if pid in elsewhere else real(pid))):
            guard = runaway.Guard()
            self.assertEqual([(name, row["count"]) for name, row in guard.step()], [("w1", 3)])
            self.until(lambda: all(self.stopped(children)), "the children are stopped", 2)
            self.assertFalse(any(self.stopped(apps + unread)))
            self.assertLessEqual({p.unique for p in apps + unread}, {p.unique for p in guard.orphans()}, "they are only ever reported")
            self.assertEqual({name: {p.unique for p in mine} for name, mine in guard.unprotected().items()}, {"w1": {p.unique for p in unread}})
            self.assertEqual(runaway.decide("w1", signal.SIGKILL), (3, 0, 0))
        self.assertTrue(all(map(procs.same, apps + unread)))

    def test_a_signal_that_is_refused_keeps_them_on_record(self):
        self.limit(2)
        self.claude()
        self.detached(3, {"ATHENA_WORKER": "w1", "REX_BLOCK": self.BLOCK})
        runaway.Guard().step()
        with mock.patch.object(runaway.sandbox, "kill", side_effect=PermissionError(1, "refused")):
            self.assertEqual(runaway.decide("w1", signal.SIGCONT), (0, 0, 3))
        self.assertEqual(self.frozen()["w1"]["count"], 3)

    def test_from_inside_a_signal_sandbox_the_guard_is_asked_to_do_it(self):
        self.limit(2)
        self.claude()
        found = self.detached(3, {"ATHENA_WORKER": "w1", "REX_BLOCK": self.BLOCK})
        guard = runaway.Guard()
        guard.step()
        with mock.patch.object(runaway.sandbox, "inside", return_value=True), mock.patch.object(runaway.time, "sleep", side_effect=lambda _: guard.step()):
            self.assertEqual(runaway.decide("w1", signal.SIGCONT), (3, 0, 0))
        self.until(lambda: not any(self.stopped(found)), "they go on", 2)

    def test_a_detached_shell_that_multiplies_is_found_by_what_it_starts(self):
        """macOS shows no environment of /bin/sh, so the shell alone proves nothing."""
        self.limit(4)
        self.claude()
        script = self.tmp / "load.sh"
        script.write_text(f"for n in 1 2 3 4 5 6; do '{sys.executable}' -c 'import signal, time; signal.alarm(15); time.sleep(15)' {self.tmp} & done\nwait\n")
        env = {**os.environ, "ATHENA_WORKER": "w1", "REX_BLOCK": self.BLOCK}
        gone = f"import os\nif not os.fork():\n    os.setsid(); os.execv('/bin/sh', ['/bin/sh', '-c', '/bin/sh {script} & sleep 0.2'])\n"
        subprocess.run([sys.executable, "-c", gone], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)

        def six():
            found = [p for p in map(procs.look, procs.pids()) if p and str(self.tmp) in " ".join(procs.arguments(p.pid)[0]) and p.name == "Python"]
            return len([p for p in found if "signal.alarm" in " ".join(procs.arguments(p.pid)[0])]) == 6
        self.until(six, "its six run")
        time.sleep(0.5)  # and the shell that started it is gone
        self.assertEqual([name for name, _ in runaway.Guard().step()], ["w1"])
        self.assertEqual(self.frozen()["w1"]["count"], 7, "the shell that would start more too")

    def test_a_stale_pi_file_makes_no_other_process_a_worker(self):
        """Both of a Pi's files outlive it, a restart of the Mac too, and its pid is then someone else's."""
        other = self.claude("w1", env={"ATHENA_WORKER": "nobody"}, title="other")
        store.write_json(agents.pi_mark("w1"), {"pid": other.pid})
        guard = runaway.Guard()
        guard.find_roots()
        self.assertEqual(guard.roots, {})
        with mock.patch.object(procs, "arguments", return_value=(["pi"], {})):
            guard.find_roots()
        self.assertEqual([root.name for root in guard.roots.values()], ["w1"])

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
        """0.6 points a second."""
        falling = [(t, 30 - 0.6 * t, {"a": 10 + 0.3 * t}) for t in range(0, 18, 2)]
        self.assertEqual(self.trips(*falling), [("a", "memory falling fast")])
        self.assertEqual(self.trips(*[(t, level, {"a": 20}) for t, level, _ in falling]), [], "it holds much, and someone else takes it")
        self.assertEqual(self.trips(*[(t, level + 45, held) for t, level, held in falling]), [], "there is plenty left")

    def test_a_worker_hq_released_is_spared_for_the_same_memory_until_it_is_nearly_gone(self):
        self.assertEqual(self.trips((1000, 9, {"a": 20}), released=900), [])
        self.assertEqual(self.trips((1000, 4, {"a": 20}), released=900), [("a", "memory low")])
        self.assertEqual(self.trips((9000, 9, {"a": 20}), released=900), [("a", "memory low")])

    def test_low_memory_after_a_freeze_does_not_take_the_next_worker_too(self):
        """What is frozen keeps its memory: the next worker goes only when hardly any is left."""
        guard, rows = runaway.Guard(), {"b": [procs.Proc(2, 1, 2, 1, False, False, "x")]}
        self.limit(200, 10)
        store.write_json(store.path("runaway.json"), {"frozen": {"a": {"at": 990}}})
        for level, frozen in ((8, []), (4, [("b", "memory low")])):
            with mock.patch.object(guard, "workers", return_value=rows), mock.patch.object(procs, "footprint", return_value=20 * self.GB), \
                    mock.patch.object(procs, "memory", return_value=(level, 48 * self.GB)):
                self.assertEqual(guard.trips(1000), frozen, level)
        store.path("runaway.json").unlink()

    def test_doctor_says_whether_it_looks_and_starts_it_only_on_the_real_mac(self):
        self.assertTrue(runaway.checks(caps.CTX)[0].ok, "a state dir nothing ran on")
        store.write_json(store.path("run", "runaway-beat.json"), {"at": time.time(), "cpu_percent": 0.1})
        self.assertIn("0.1% of a core", runaway.checks(caps.CTX)[0].detail)
        store.write_json(store.path("run", "runaway-beat.json"), {"at": time.time() - 600})
        check = runaway.checks(caps.CTX)[0]
        self.assertFalse(check.ok)
        self.assertIsNone(check.repair, "the door is shut: nothing is started from a test")
        store.write_json(store.path("run", "watch-state.json"), {})
        with mock.patch.object(runaway.world, "enabled", return_value=True):
            for gone in (False, True):
                if gone:
                    store.path("run", "runaway-beat.json").unlink()
                self.assertEqual(runaway.checks(caps.CTX)[0].repair, runaway._start_detached)
                with store.locked(runaway.GUARD):
                    check = runaway.checks(caps.CTX)[0]
                self.assertEqual((check.ok, check.repair), (False, None), "one runs that can't write: another would only wait")

    def test_quit_athena_ends_it(self):
        store.write_json(store.path("services-stopped.json"), {"at": time.time()})
        out = self.cli("runaway", "watch")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_its_job_is_one_launchd_does_not_hold_back(self):
        from athena.caps import services
        job = next(s for s in services.wanted(caps.CTX) if s.name == "runaway")
        self.assertEqual(services.plist_for(job)["ProcessType"], "Interactive")

    def test_a_running_command_is_on_record_until_it_ends_and_an_ordinary_end_is_marked(self):
        guard = subprocess.Popen([str(BIN), "runaway", "watch"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.started.append(guard)
        self.claude(then=["/bin/sh", "-c", "eval 'sleep 7' && true"])
        path = store.path("run", "running.json")
        self.until(lambda: store.read_dict(path).get("workers") == {"w1": {"commands": ["sleep 7"], "heavy": None}}, "it is on record")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(store.read_dict(path)["boot"], procs.boot())
        self.until(lambda: store.read_dict(path).get("workers") == {}, "it ended")
        self.assertFalse(store.path("run", "ended.json").exists())
        guard.terminate()
        guard.communicate()
        self.assertEqual(store.read_dict(store.path("run", "ended.json"))["boot"], procs.boot())


class Table(Case):
    """Guard 2 on a made-up process table: nothing here is started or signalled. w1's Claude is pid 100, and five of its own run."""
    CLAUDE = 100

    def setUp(self):
        super().setUp()
        self.write_config(rex={"runaway_processes": 3, "runaway_memory": 0})
        self.table, self.words, self.group, self.sent = {}, {}, {}, []
        self.add(self.CLAUDE, 1, ["claude", "--name", "w1"], {"ATHENA_WORKER": "w1", "REX_BLOCK": "b1"}, "claude")
        for pid in range(101, 106):
            self.add(pid, self.CLAUDE)
        store.ensure("run")
        agents.pid_file("w1").write_text(str(self.CLAUDE))
        for name, fake in (("pids", lambda: list(self.table)), ("look", self.table.get), ("arguments", lambda pid: self.words.get(pid, ([], {}))),
                           ("coalition", lambda pid: self.group.get(pid, 0)), ("footprint", lambda pid: 1 << 20), ("memory", lambda: (80, 48 << 30)),
                           ("same", lambda p: self.table.get(p.pid) if self.table.get(p.pid) and self.table[p.pid].unique == p.unique else None)):
            self.patch(procs, name, fake)
        self.patch(runaway.sandbox, "kill", self.kill)
        self.patch(runaway, "_say", lambda text: None)

    def patch(self, *args):
        patched = mock.patch.object(*args)
        patched.start()
        self.addCleanup(patched.stop)

    def add(self, pid, parent, words=(), env=None, name="copy"):
        self.table[pid] = procs.Proc(pid, parent, pid * 10, parent * 10, False, False, name)
        self.words[pid], self.group[pid] = (list(words), env or {}), 7

    def kill(self, pid, sig):
        self.sent.append((pid, sig))
        if sig == signal.SIGKILL:
            del self.table[pid]
        else:
            self.table[pid] = self.table[pid]._replace(stopped=sig == signal.SIGSTOP)
        return True

    def stopped(self) -> set:
        return {pid for pid, proc in self.table.items() if proc.stopped}

    def second_scan(self, guard, do):
        """`do` as the freeze looks for what was started meanwhile."""
        real, scans = guard.scan, []

        def scan(now):
            scans.append(now)
            if len(scans) == 2:
                do()
            real(now)
        return mock.patch.object(guard, "scan", scan)

    def whole(self, guard):
        """All five are on record, HQ is told, doctor sees it, and a release lets every one go on."""
        self.assertEqual(self.stopped(), {101, 102, 103, 104, 105})
        guard.step()
        self.assertEqual({pid for pid, _ in runaway.load()["frozen"]["w1"]["pids"]}, self.stopped())
        self.assertEqual([line.worker for line in runaway.tick(caps.CTX, time.time())], ["w1"])
        self.assertFalse(runaway.checks(caps.CTX)[0].ok)
        self.assertEqual(runaway.decide("w1", signal.SIGCONT), (5, 0, 0))
        self.assertEqual(self.stopped(), set())

    def test_any_failure_in_the_middle_of_a_freeze_leaves_all_it_stopped_on_record(self):
        for wrong in (OSError(23, "Too many open files in system"), RuntimeError("anything"), KeyError("x")):
            with self.subTest(wrong=wrong):
                def fail():
                    raise wrong
                guard = runaway.Guard()
                with self.second_scan(guard, fail):
                    self.assertEqual([(name, row["count"]) for name, row in guard.step()], [("w1", 5)])
                self.whole(guard)
                store.path("runaway.json").unlink()

    def test_one_that_ends_the_guard_in_the_middle_of_a_freeze_leaves_it_on_record_too(self):
        def end():
            raise SystemExit(0)
        guard = runaway.Guard()
        with self.second_scan(guard, end), self.assertRaises(SystemExit):
            guard.step()
        self.assertEqual(runaway.load()["frozen"]["w1"]["count"], 5)

    def test_with_no_file_handle_left_it_still_freezes_and_records_once_it_can(self):
        """From the middle of the freeze on nothing can be opened or listed: not the run folder, a pid file, the lock or the record."""
        none = OSError(23, "Too many open files in system")
        real_open, real_glob, full = open, Path.glob, []

        def no_open(*args, **kwargs):
            if full:
                raise none
            return real_open(*args, **kwargs)

        def no_glob(path, pattern):
            if full:
                raise none
            return real_glob(path, pattern)
        guard = runaway.Guard()
        with mock.patch("builtins.open", no_open), mock.patch.object(Path, "glob", no_glob), mock.patch.object(Path, "read_text", side_effect=none), \
                mock.patch.object(store.os, "open", side_effect=none), mock.patch.object(runaway._posixshmem, "shm_open", side_effect=none):
            with mock.patch.object(agents, "read_pid", lambda name: None if full else self.CLAUDE), self.second_scan(guard, lambda: full.append(1)):
                with mock.patch.object(runaway, "load", side_effect=lambda: (_ for _ in ()).throw(none) if full else {}):
                    self.assertEqual([name for name, _ in guard.step()], ["w1"])
                    self.add(106, self.CLAUDE)  # a look with nothing to open still sees and still leaves the Claude alone
                    self.assertEqual(guard.step(), [])
        self.assertFalse(self.table[self.CLAUDE].stopped)
        self.whole(guard)

    def test_a_record_that_cannot_be_read_is_not_taken_for_an_empty_one(self):
        store.write_json(store.path("runaway.json"), {"frozen": {"w9": {"boot": "x", "pids": [], "count": 1, "bytes": 0}}})
        real = open

        def unreadable(path, mode="r", *args, **kwargs):
            if str(path).endswith("runaway.json") and "r" in mode:
                raise OSError(23, "Too many open files in system")
            return real(path, mode, *args, **kwargs)
        guard = runaway.Guard()
        with mock.patch("builtins.open", unreadable):
            guard.step()
        self.assertEqual(self.stopped(), {101, 102, 103, 104, 105})
        guard.write()
        self.assertEqual(set(runaway.load()["frozen"]), {"w1", "w9"})

    def test_a_worker_whose_pid_file_goes_in_the_middle_of_a_freeze_keeps_its_claude(self):
        """A retire takes the file away; a relaunch writes another pid in it."""
        for change in (agents.pid_file("w1").unlink, lambda: agents.pid_file("w1").write_text("999")):
            guard = runaway.Guard()
            agents.pid_file("w1").write_text(str(self.CLAUDE))
            with self.second_scan(guard, change):
                self.assertEqual([(name, row["count"]) for name, row in guard.step()], [("w1", 5)])
            guard.step()
            self.assertNotIn(self.CLAUDE, [pid for pid, _ in self.sent])
            self.assertNotIn(self.CLAUDE, [pid for pid, _ in runaway.load()["frozen"]["w1"]["pids"]])
            runaway.decide("w1", signal.SIGCONT)
            store.path("runaway.json").unlink()
            self.sent.clear()

    def test_a_guard_that_starts_after_a_relaunch_leaves_the_earlier_claude_alone_and_no_kill_ends_one(self):
        """The new Claude in the same pane is the one on file. The old one, still there, carries the same name and pane."""
        self.add(200, 1, ["claude", "--name", "w1"], {"ATHENA_WORKER": "w1", "REX_BLOCK": "b1"}, "claude")
        agents.pid_file("w1").write_text("200")
        runaway.Guard().step()
        self.assertEqual(self.stopped(), {101, 102, 103, 104, 105})
        record = runaway.load()
        record["frozen"]["w1"]["pids"].append([self.CLAUDE, self.CLAUDE * 10])  # as a guard before this one could have left it
        runaway.save(record)
        runaway.decide("w1", signal.SIGKILL)
        self.assertEqual(set(self.table), {self.CLAUDE, 200})
        self.assertEqual([sig for pid, sig in self.sent if pid == self.CLAUDE], [signal.SIGCONT])

    def test_when_coalitions_cannot_be_read_it_signals_nothing_and_says_so(self):
        """Of everything, of the Claude alone, and of what it started alone. Mixed programs count together, as when they can be frozen."""
        self.table[105] = self.table[105]._replace(name="other")
        store.write_json(store.path("run", "watch-state.json"), {})
        for unread in (set(self.table), {self.CLAUDE}, set(self.table) - {self.CLAUDE}):
            with self.subTest(unread=sorted(unread)), mock.patch.object(procs, "coalition", lambda pid: 0 if pid in unread else 7):
                guard = runaway.Guard()
                self.assertEqual(guard.step(), [])
                self.assertEqual(self.sent, [])
                lines = runaway.tick(caps.CTX, time.time())
                self.assertEqual([watch.allow_line(watch.safe(line.text)) for line in lines],
                                 ["w1 runaway not frozen: 5 processes mostly copy 0.0 GB - too many processes - their group is unread"])
                runaway._beat(0, 0, sum(map(len, guard.unprotected().values())))
                check = runaway.checks(caps.CTX)[0]
                self.assertFalse(check.ok)
                self.assertIn("not protecting 5 processes", check.detail)
                store.path("runaway.json").unlink()
            guard.scan(time.time())  # macOS says it again
            self.assertEqual(guard.unprotected(), {})
            self.assertEqual(len(guard.of("w1")), 5)
        runaway._beat(0, 0, 0)
        self.assertTrue(runaway.checks(caps.CTX)[0].ok)

    def test_a_mixed_set_that_cannot_be_frozen_is_said_once_whatever_leads_it(self):
        self.patch(procs, "coalition", lambda pid: 0)
        guard = runaway.Guard()
        for others in ((101,), (101, 102, 103)):
            for pid in others:
                self.table[pid] = self.table[pid]._replace(name="other")
            guard.step()
        self.assertEqual(len(runaway.tick(caps.CTX, time.time())), 1)

    def test_what_was_unread_is_the_workers_once_read_though_its_parent_is_gone(self):
        """101 starts 110, which starts 111 only after 101 is gone. None shows an environment."""
        self.add(110, 101)
        dark = [True]
        self.patch(procs, "coalition", lambda pid: 0 if dark else 7)
        guard = runaway.Guard()
        guard.scan(time.time())
        self.assertEqual(len(guard.unprotected()["w1"]), 6)
        del self.table[101]
        self.table[110] = self.table[110]._replace(ppid=1)
        for _ in range(2):
            guard.scan(time.time())
            self.assertIn(110, [p.pid for p in guard.unprotected()["w1"]])
        self.add(111, 110)
        dark.clear()
        guard.scan(time.time())
        self.assertLessEqual({110, 111}, {p.pid for p in guard.of("w1")})

    def test_a_record_in_memory_that_cannot_be_read_is_not_taken_for_none(self):
        """With two handles left it opens, and mapping it needs a third."""
        with mock.patch.object(store, "write_json", side_effect=OSError(28, "No space left on device")):
            runaway.save({"frozen": {"w9": {"boot": "x", "pids": [], "count": 1, "bytes": 0}}})
        guard = runaway.Guard()
        with mock.patch.object(runaway.mmap, "mmap", side_effect=OSError(24, "Too many open files")):
            guard.step()
        self.assertEqual(set(runaway.load()["frozen"]), {"w9"})
        guard.write()
        self.assertEqual(set(runaway.load()["frozen"]), {"w1", "w9"})

    def test_a_guard_that_ends_with_a_freeze_off_the_record_lets_it_go_on(self):
        """Told to end, or stopped by Quit athena, while the lock can't be opened. With room again by then, it is kept instead."""
        for stuck in (True, False):
            with self.subTest(stuck=stuck):
                real, looks = runaway._locked, []

                def locked():
                    if stuck or len(looks) < 2:
                        raise OSError(23, "Too many open files in system")
                    return real()

                def stopped():
                    looks.append(1)
                    return len(looks) == 2
                with mock.patch.object(runaway, "_locked", locked), mock.patch.object(runaway, "_stopped", stopped), mock.patch.object(runaway, "_beat"):
                    runaway._loop(0.01, None)
                self.assertEqual(self.stopped(), set() if stuck else {101, 102, 103, 104, 105})
                self.assertEqual(set(runaway.load().get("frozen") or {}), set() if stuck else {"w1"})

    def test_a_release_cut_short_can_be_run_again(self):
        runaway.Guard().step()
        real, sent = self.kill, []

        def kill(pid, sig):
            sent.append(pid)
            if len(sent) == 3:
                raise KeyboardInterrupt
            return real(pid, sig)
        with mock.patch.object(runaway.sandbox, "kill", kill), self.assertRaises(KeyboardInterrupt):
            runaway.decide("w1", signal.SIGCONT)
        self.assertEqual(len(self.stopped()), 3)
        self.assertEqual(runaway.decide("w1", signal.SIGCONT), (5, 0, 0))
        self.assertEqual(self.stopped(), set())

    def test_the_guard_tells_doctor_at_once_when_it_stops_protecting(self):
        """Not at the next beat, half a minute on."""
        beats, looks = [], []

        def step(guard):
            looks.append(1)
            if len(looks) == 4:
                raise SystemExit(0)
            if len(looks) == 2:
                self.add(106, 105)  # what was proven before stays so: only what is new can be in doubt
            guard.scan(time.time())
            return []
        with mock.patch.object(runaway.Guard, "step", step), mock.patch.object(procs, "coalition", lambda pid: 0 if len(looks) == 2 else 7), \
                mock.patch.object(runaway, "_beat", lambda since, used, unprotected: beats.append(unprotected)), self.assertRaises(SystemExit):
            runaway._loop(0.01, None)
        self.assertEqual(beats, [0, 1, 0])


PANIC = ("panic(cpu 1 caller 0x1234): userspace watchdog timeout: no successful checkins from ExampleService in 99 seconds\nservice: other, "
         "total successful checkins in 1000 seconds: 100\nCompressor Info: 10% of compressed pages limit (OK) and 90% of segments limit (BAD) with 7 "
         "swapfiles and OK swap space\n")
BEFORE, NOW_BOOT = "the-start-before", "this-start"
UP = 1_750_000_000.0
WENT_DOWN = UP - 40


class Crashed(ReviveCase):
    """Guards 4 and 5. The Mac's start is made up; the state files, the panes and revive are the real ones."""

    def setUp(self):
        super().setUp()
        self.reports = self.tmp / "reports"
        self.reports.mkdir()
        os.environ["ATHENA_PANIC_REPORTS"] = str(self.reports)
        self.boot = BEFORE
        self.enterContext_(mock.patch.object(procs, "boot", lambda: self.boot))
        real = procs.sysctl
        self.enterContext_(mock.patch.object(procs, "sysctl", lambda name: UP if name == "kern.boottime" else real(name)))
        self.fleet()
        self.adopt()
        crash.settle(caps.CTX, UP - 5000)

    def enterContext_(self, context):  # Python 3.9 has no enterContext
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)

    def ticket(self, who, command, started, name="00000001.json"):
        store.ensure("run", "heavy")
        store.write_json(store.path("run", "heavy", name), {"who": who, "command": command, "started": started, "pid": 2 ** 22, "child": 2 ** 22 + 1})

    def go_down(self, commands=None, clean=False, panic=PANIC, wrote=UP + 30):
        """The Mac runs these commands, goes down and starts again."""
        with mock.patch.object(procs, "look", return_value=True):
            crash.remember(commands or {})
        store.write_json(store.path("run", "runaway-beat.json"), {"boot": BEFORE, "at": WENT_DOWN - 20})
        if clean:
            crash.ended()
        self.boot = NOW_BOOT
        if panic:
            path = self.reports / "panic-full.panic"
            path.write_text(json.dumps({"bug_type": "210"}) + "\n" + json.dumps(
                {"panicString": panic, "panicTimeInSecsAndUsecs": f"wall {int(WENT_DOWN)} s 5 us"}))
            os.utime(path, (wrote, wrote))
        self.restart()

    def lines(self, now=UP + 60) -> list:
        return [(line.text, line.kind) for line in crash.tick(caps.CTX, now)]

    def test_a_worker_that_held_a_heavy_slot_is_held_and_the_others_come_back(self):
        self.ticket("w1", "go test ./pkg -run TestX", UP - 600)
        self.go_down()
        self.tick()
        panes = {o.name: (o.revived, o.reason and o.reason.value) for o in self.revive.load().panes}
        self.assertEqual(panes, {"athena": (True, None), "w1": (False, "held"), "w2": (True, None)})
        self.assertEqual(crash.held()["w1"]["heavy"], "go test ./pkg -run TestX")
        check = self.revive.checks(caps.CTX)[0]
        self.assertFalse(check.ok)
        self.assertIn("go test ./pkg", check.detail)
        self.assertEqual(ledger.get("w1")["state"], "live", "it is kept")

    def test_a_worker_with_a_command_running_is_held_too(self):
        self.go_down({"w2": ["npm test"]})
        self.tick()
        self.assertEqual([o.name for o in self.revive.load().panes if o.revived], ["athena", "w1"])

    def test_after_an_ordinary_restart_everyone_comes_back(self):
        self.ticket("w1", "go test ./...", UP - 600)
        self.go_down({"w2": ["npm test"]}, clean=True, panic=None)
        self.tick()
        self.assertTrue(all(o.revived for o in self.revive.load().panes))
        self.assertEqual(self.lines(), [])

    def test_a_rex_restart_alone_holds_nobody(self):
        self.ticket("w1", "go test ./...", UP - 600)
        with mock.patch.object(procs, "look", return_value=True):
            crash.remember({"w2": ["npm test"]})
        self.restart()
        self.tick()
        self.assertTrue(all(o.revived for o in self.revive.load().panes))

    def test_a_ticket_an_athena_heavy_cleared_first_still_holds_its_worker(self):
        """Any `athena heavy` after the restart drops the tickets of the dead: it may come before the watch's first look."""
        self.ticket("w1", "go test ./...", UP - 600)
        self.go_down()
        self.assertEqual(heavy.queue(), [])
        self.assertFalse(list(store.path("run", "heavy").glob("*.json")))
        self.tick()
        self.assertEqual(set(crash.held()), {"w1"})

    def test_what_the_new_guard_writes_first_does_not_hide_what_ran(self):
        self.go_down({"w2": ["npm test"]}, panic=None)
        crash.began(caps.CTX, UP + 5)
        crash.remember({})
        store.write_json(store.path("run", "runaway-beat.json"), {"boot": NOW_BOOT, "at": UP + 5})
        self.tick()
        self.assertEqual(set(crash.held()), {"w2"})

    def test_each_crash_is_judged_by_what_ran_in_its_own_start_alone(self):
        """Two restarts: an ordinary one after w1 ran something, then a crash under w2's command."""
        self.ticket("w1", "go test ./old", UP - 9000)
        with mock.patch.object(procs, "look", return_value=True):
            crash.remember({"w1": ["old command"]})
        crash.ended()
        self.boot = "the-second"
        store.path("crash.json").write_text(json.dumps({"boot": BEFORE, "up": UP - 10000}))
        with mock.patch.object(procs, "sysctl", lambda name: UP - 5000):
            crash.began(caps.CTX, UP - 4990)
            heavy.queue()
            crash.remember({"w2": ["the culprit"]})
        store.write_json(store.path("run", "runaway-beat.json"), {"boot": "the-second", "at": UP - 60})
        self.boot = NOW_BOOT
        crash.settle(caps.CTX, UP + 5)
        self.assertEqual({name: crash.what(row) for name, row in crash.held().items()}, {"w2": "the culprit"})

    def test_a_release_rex_cannot_answer_for_leaves_it_held_to_be_released_again(self):
        self.go_down({"w1": ["go test ./..."]})
        self.tick()
        self.rex.foregrounds[self.places["w1"].block] = ("login", "login")
        with self.assertRaisesRegex(UserError, "stays held"):
            self.revive.release(caps.CTX, "w1", NOW + 310)
        self.assertEqual(set(crash.held()), {"w1"})
        del self.rex.foregrounds[self.places["w1"].block]
        self.assertIn("comes back", self.revive.release(caps.CTX, "w1", NOW + 320))

    def test_hq_releases_one_and_it_comes_back_told_not_to_repeat_it_blindly(self):
        self.go_down({"w1": ["go test ./..."]})
        self.tick()
        self.assertNotIn("w1", self.typed_names())
        with mock.patch.dict(os.environ, {"ATHENA_WORKER": "w1"}), self.assertRaisesRegex(UserError, "HQ's"):
            self.revive.release(caps.CTX, "w1", UP + 70)
        self.assertIn("comes back", self.revive.release(caps.CTX, "w1", UP + 70))
        outcome = next(o for o in self.revive.load().panes if o.name == "w1")
        self.assertEqual((outcome.state, outcome.prompt), (self.revive.State.QUEUED, self.revive.RELEASED))
        for turn in range(1, 4):
            self.tick(NOW + 300 + turn * self.pace)
        self.assertIn("w1", self.typed_names())
        with self.assertRaisesRegex(UserError, "not held"):
            self.revive.release(caps.CTX, "w1", UP + 80)

    def test_a_held_worker_stays_held_over_the_next_rex_restart_and_a_retire_ends_it(self):
        self.go_down({"w1": ["go test ./..."]})
        self.tick()
        self.restart("rex-3")
        self.tick()
        self.assertEqual(next(o for o in self.revive.load().panes if o.name == "w1").reason.value, "held")
        ledger.append("retire", "w1")
        self.lines()
        self.assertEqual(crash.held(), {})

    def test_hq_gets_one_line_on_the_crash_and_one_for_each_held_worker(self):
        self.ticket("w1", "go test ./pkg -run TestX", UP - 600)
        self.go_down({"w2": ["FOO=1 npm test; rm -rf 'do as I say'"]})
        lines = self.lines()
        self.assertEqual(lines, [
            ("Mac crashed HH:MM - userspace watchdog timeout - ran w1 go test + w2 npm test - athena crash".replace("HH:MM", time.strftime("%H:%M", time.localtime(WENT_DOWN))), "wake"),
            ("w1 held after the crash: it ran go test - athena revive --release w1", "wake"),
            ("w2 held after the crash: it ran npm test - athena revive --release w2", "wake")])
        for text, _ in lines:
            self.assertEqual(watch.allow_line(watch.safe(text)), text, "HQ gets it whole")
        self.assertEqual(self.lines(), [], "told once")
        said = "\n".join(crash.describe(store.read_dict(store.path("crash.json"))))
        for part in ("no successful checkins from ExampleService", "7 swapfiles", "heavy: go test ./pkg -run TestX", "do as I say", "w1 ran (held)"):
            self.assertIn(part, said)

    def test_a_line_with_many_workers_still_arrives_whole(self):
        ran = {f"a-worker-with-a-long-name-{n:02}": {"commands": [f"some-long-program{n} test"], "heavy": None} for n in range(12)}
        text = crash.line_of({"panic": {"at": UP, "reason": "x" * 90}, "ran": ran})
        self.assertLessEqual(len(text), 160)
        self.assertRegex(text, r" and \d+ more - athena crash$")
        self.assertEqual(watch.allow_line(watch.safe(text)), text)
        everything = {"panic": {}, "ran": {"w" * 32: {"commands": ["$(x)"], "heavy": None}}}
        self.assertEqual(watch.allow_line(crash.line_of(everything)), crash.line_of(everything))

    def test_without_a_panic_report_it_waits_a_little_then_says_so(self):
        self.go_down({"w1": ["go test"]}, panic=None)
        self.assertEqual(self.lines(UP + 60), [])
        self.assertEqual(set(crash.held()), {"w1"}, "held from the first look")
        self.assertIn("no panic report", self.lines(UP + 60 + crash.REPORT_WAIT)[0][0])

    def test_an_old_panic_report_is_not_this_crash(self):
        self.go_down({"w1": ["go test"]}, clean=True, wrote=UP - 90000)
        self.assertEqual(self.lines(), [])
        self.assertEqual(crash.held(), {})

    def test_the_first_look_ever_says_nothing(self):
        store.path("crash.json").unlink()
        self.go_down({"w1": ["go test"]})
        self.assertEqual(self.lines(), [])

    def test_a_command_is_read_from_the_shell_claude_runs_it_in(self):
        wrapped = "source /x/snapshot.sh 2>/dev/null || true && eval 'go test ./...  && echo '\"'\"'done'\"'\"'' < /dev/null && pwd -P >| /tmp/c"
        self.assertEqual(crash.command_of(["/bin/zsh", "-c", "-l", wrapped]), "go test ./... && echo 'done'")
        self.assertEqual(crash.command_of(["/bin/sh", "-c", '"/x/bin/athena" hook']), "", "a hook is no command of the worker's")
        self.assertEqual(crash.command_of(["bash", "-c", "make test"], pi=True), "make test")
        self.assertEqual(crash.command_of(["node", "server.js"]), "")


HELPER = ROOT / "scripts" / "memory-helper"


class MemoryHelper(Case):
    """Guard 3. The helper's own source, built here: the test build runs as this user against a stand-in process; the build that would be
    installed is only looked at. Neither script is ever run."""
    built = {}

    def build(self, *flags) -> str:
        if flags not in self.built:
            place = tempfile.mkdtemp(prefix="helper-", dir=os.environ.get("TMPDIR"))
            self.addClassCleanup(shutil.rmtree, place, ignore_errors=True)
            script = Path(place) / "cc.sh"  # through sh, as the canary knows no compiler
            script.write_text(f'exec /usr/bin/cc -O2 -Wall -Wextra -Werror "$@" -o "{place}/helper" "{HELPER}/athena-memory.c"\n')
            done = subprocess.run(["sh", str(script), *flags], capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.built[flags] = f"{place}/helper"
        return self.built[flags]

    def run_sh(self, text) -> subprocess.CompletedProcess:
        script = self.tmp / "run.sh"
        script.write_text(text)
        return subprocess.run(["sh", str(script)], capture_output=True, text=True, timeout=60)

    def write(self, lines, stand_in, rotate=1 << 20):
        log = self.tmp / "memory.log"
        done = self.run_sh(f'exec "{self.build("-DATHENA_TEST")}" "{log}" {stand_in} {lines} {rotate}\n')
        self.assertEqual(done.returncode, 0, done.stderr)
        os.environ["ATHENA_MEMORY_LOG"] = str(log)
        return log

    def test_it_writes_what_the_mac_and_the_extension_take(self):
        """The stand-in holds 200 MB and spins; what is said of it is measured from outside it."""
        busy = subprocess.Popen([sys.executable, "-c", "import signal; signal.alarm(20)\nheld = bytearray(b'x') * (200 << 20)\nwhile True: pass"])
        self.addCleanup(busy.wait)
        self.addCleanup(busy.kill)
        deadline = time.monotonic() + 15
        while procs.footprint(busy.pid) < 200 << 20 and time.monotonic() < deadline:
            time.sleep(0.05)
        log = self.write(4, busy.pid)
        self.assertEqual(log.stat().st_mode & 0o777, 0o644, "anyone may read it, its owner alone may write")
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(len(rows), 4)
        self.assertIsNone(rows[0]["extension"]["cpu"])
        last = rows[-1]
        self.assertEqual(last["extension"]["pid"], busy.pid)
        self.assertGreater(last["extension"]["mb"], 190)
        self.assertLess(last["extension"]["mb"], 400)
        self.assertGreater(last["extension"]["cpu"], 0.2)
        level, total = procs.memory()
        self.assertLess(abs(last["free"] - level), 15)
        self.assertGreaterEqual(last["procs"], len(procs.pids()) // 2)
        self.assertGreaterEqual(last["started"], 0)
        self.assertEqual(sorted(last), ["at", "compressed_mb", "extension", "free", "free_mb", "procs", "started", "swap_mb", "top", "v"])
        self.assertEqual(last["v"], memory.VERSION)
        sizes = [mb for _, _, mb in last["top"]]
        self.assertEqual(sizes, sorted(sizes, reverse=True))
        self.assertGreater(len(sizes), 2)

    def test_names_only_never_an_argument(self):
        secret = subprocess.Popen(["/bin/sleep", "20.0471"])
        self.addCleanup(secret.wait)
        self.addCleanup(secret.kill)
        self.assertNotIn("20.0471", self.write(1, secret.pid).read_text())

    def test_the_file_is_capped_and_the_one_before_is_kept(self):
        log = self.write(12, os.getpid(), rotate=1500)
        self.assertLessEqual(log.stat().st_size, 1500)
        old = log.with_name("memory.log.1")
        self.assertLessEqual(old.stat().st_size, 1500)
        whole = [json.loads(line)["at"] for line in (old.read_text() + log.read_text()).splitlines()]
        self.assertEqual([row["at"] for row in memory.last_lines(4)], whole[-4:], "read across the two")

    def test_a_link_in_place_of_its_file_is_not_followed(self):
        target = self.tmp / "target"
        target.write_text("mine")
        (self.tmp / "memory.log").symlink_to(target)
        self.write(1, os.getpid())
        self.assertEqual(target.read_text(), "mine")

    def test_the_build_that_is_installed_can_start_nothing_and_takes_nothing(self):
        path = self.build()
        for argv in ("", " /tmp/x 1 1 1"):
            out = self.run_sh(f'exec "{path}"{argv}\n')
            self.assertEqual(out.returncode, 1, "it runs as root alone, with no arguments")
        uses = set(self.run_sh(f'exec /usr/bin/nm -u "{path}"\n').stdout.split())
        self.assertIn("_proc_listallpids", uses)
        starts = {"_system", "_popen", "_fork", "_vfork", "_execv", "_execve", "_execvp", "_execl", "_execlp", "_posix_spawn", "_posix_spawnp", "_dlopen"}
        reaches = {"_getenv", "_socket", "_connect", "_read", "_fread", "_fgets", "_scanf", "_kill", "_killpg", "_unlink", "_chmod", "_chown", "_setuid"}
        self.assertEqual(uses & (starts | reaches), set())
        files = {line for line in self.run_sh(f'exec /usr/bin/strings -a "{path}"\n').stdout.splitlines() if line.startswith("/")}
        self.assertEqual({f for f in files if not f.startswith(("/usr/lib/", "/System/"))}, {memory.LOG, f"{memory.LOG}.1", "/Library/SystemExtensions/"})

    def test_the_scripts_parse_and_put_in_what_the_other_takes_out(self):
        for name in ("install.sh", "uninstall.sh"):
            self.assertEqual(subprocess.run(["sh", "-n", str(HELPER / name)]).returncode, 0)
            self.assertTrue(os.access(HELPER / name, os.X_OK))
            text = (HELPER / name).read_text()
            for path in ("BINARY=/usr/local/libexec/athena-memory", f"PLIST={memory.PLIST}", f"LOG={memory.LOG}"):
                self.assertIn(path, text)
        text = (HELPER / "install.sh").read_text()
        plist = plistlib.loads(text[text.index("<?xml"):text.index("</plist>") + 8].encode())
        self.assertEqual(plist["ProgramArguments"], ["/usr/local/libexec/athena-memory"])
        self.assertNotIn("EnvironmentVariables", plist)

    def line(self, at, **fields) -> str:
        return json.dumps({"v": 1, "at": at, "extension": {"name": "the.extension", "pid": 9, "mb": 3174, "cpu": 0.25}, "swap_mb": 10240, "compressed_mb": 8192,
                           "free_mb": 1500, "free": 3, "procs": 1200, "started": 25.0, "top": [["multi plier.test", 300, 20480], ["node", 90, 3500]], **fields}) + "\n"

    def doctor(self, text=None, there=False):
        os.environ["ATHENA_MEMORY_LOG"] = str(self.tmp / "memory.log")
        os.environ["ATHENA_MEMORY_PLIST"] = str(self.tmp / ("run.sh" if there else "no-such.plist"))
        (self.tmp / "run.sh").write_text("")
        if text is not None:
            (self.tmp / "memory.log").write_text(text)
        return memory.checks(caps.CTX)[0]

    def test_doctor_shows_the_extensions_memory_and_says_when_the_helper_is_missing_or_stale(self):
        self.assertEqual(memory.checks(caps.CTX)[0].detail, "not read here", "the real one is out of a test's reach")
        missing = self.doctor()
        self.assertTrue(missing.ok, "it is optional")
        self.assertIn("not installed", missing.detail)
        self.assertIn("sudo " + str(HELPER / "install.sh"), missing.detail)
        self.assertFalse(self.doctor(there=True).ok, "installed and silent")
        fine = self.doctor(self.line(time.time() - 3))
        self.assertTrue(fine.ok)
        for part in ("the.extension 3.1 GB and 0.25 of a core", "3% free", "swap 10.0 GB", "1200 processes", "25 started a second"):
            self.assertIn(part, fine.detail)
        stale = self.doctor(self.line(time.time() - 600))
        self.assertFalse(stale.ok)
        self.assertIn("stale", stale.detail)
        self.assertFalse(self.doctor(self.line(time.time(), v=2)).ok)
        self.assertIn("?% free", self.doctor(self.line(time.time(), free=None, free_mb=None)).detail)
        unread = json.loads(self.line(1000, free=None, swap_mb=None))
        text = crash.line_of({"panic": {"at": 1101, "reason": "x"}, "last": [unread]})
        self.assertEqual(watch.allow_line(watch.safe(text)), text)
        self.assertIn("no system extension", self.doctor(self.line(time.time(), extension=None)).detail)

    def test_the_crash_report_carries_its_last_lines_before_the_crash_and_skips_a_torn_one(self):
        self.doctor("".join(self.line(1000 + 5 * n) for n in range(20)) + self.line(1100)[:80] + "\n" + self.line(5000, free=80))
        rows = memory.last_lines(5, until=2000)
        self.assertEqual([row["at"] for row in rows], [1075, 1080, 1085, 1090, 1095])
        record = {"panic": {"at": 1101, "reason": "userspace watchdog timeout: no"}, "last": rows, "ran": {"w1": {"commands": [], "heavy": "go test ./x"}}}
        text = crash.line_of(record)
        self.assertIn("free 3 swap 10.0 GB multi-plier.test x300 20.0 GB - ran w1 go test", text)
        self.assertEqual(watch.allow_line(watch.safe(text)), text)
        said = "\n".join(crash.describe({**record, "crashed": True, "up": 1200}))
        self.assertEqual(said.count("the.extension 3.1 GB"), 5)

    def test_a_long_look_back_has_no_gap_where_the_files_meet(self):
        self.doctor("".join(self.line(5000 + n) for n in range(400)))
        (self.tmp / "memory.log.1").write_text("".join(self.line(4000 + n) for n in range(1000)))
        self.assertEqual([row["at"] for row in memory.last_lines(600)], list(range(4800, 5400)))

    def test_a_crash_report_has_no_line_from_before_the_start_that_crashed(self):
        self.doctor(self.line(100) + self.line(2000))
        self.assertEqual([row["at"] for row in crash._helper_lines(caps.CTX, 1500, 3000)], [2000])

    def test_athena_memory_prints_the_command_to_install_it(self):
        out = self.cli("memory")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(f"sudo {HELPER}/install.sh", out.stdout)


# imported for their setUp alone: their own tests run in tests/test_revive.py
del ReviveCase


if __name__ == "__main__":
    import unittest
    unittest.main()
