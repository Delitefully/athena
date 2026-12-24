"""`athena heavy` with several slots: how many run, in which order, whether there is room, and an older athena's beside them."""
import json
import os
import signal
import subprocess
import sys
import time
from unittest import mock

from harness import BIN, ROOT, Case

from athena.caps import heavy
from athena.kernel import budget, config, store

OLD = ROOT / "tests" / "fixtures" / "heavy_1_0_3.py"


class Heavy(Case):
    def setUp(self):
        super().setUp()
        self.running = []
        self.addCleanup(self.end_all)
        self.log = self.tmp / "log"
        self.log.write_text("")

    def end_all(self):
        self.log.unlink()  # ends each job: one whose `athena heavy` was killed runs on, holding its pipes
        for proc in self.running:
            if proc.poll() is None:
                proc.kill()
            proc.communicate()

    def slots(self, count):
        self.write_config(rex={"heavy_slots": count})

    def job(self, name, body=None):
        """Says it began, then waits to be let go: `let(name)`."""
        path = self.tmp / f"{name}.sh"
        path.write_text(f'#!/bin/sh\necho {name} >> "{self.log}"\n' + (body or f'while [ -e "{self.log}" ] && [ ! -e "{self.tmp}/go-{name}" ]; do sleep 0.05; done\n'))
        path.chmod(0o755)
        return str(path)

    def let(self, *names):
        for name in names:
            (self.tmp / f"go-{name}").write_text("")

    def heavy(self, name, wait=30, body=None, env=None):
        proc = subprocess.Popen([str(BIN), "heavy", "--wait", str(wait), "--", self.job(name, body)], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, env={**os.environ, "ATHENA_WORKER": f"rex-{name}", **(env or {})})
        self.running.append(proc)
        return proc

    def old(self, name, wait=30):
        """1.0.3's own code, under the command line bin/athena gives it."""
        code = f"import sys; sys.path.insert(0, {str(ROOT)!r}); sys.path.insert(0, {str(OLD.parent)!r})\n" \
               "import argparse, heavy_1_0_3 as h\np = argparse.ArgumentParser(); h._configure(p); sys.exit(h._run(p.parse_args(sys.argv[1:])))"
        proc = subprocess.Popen([sys.executable, "-B", "-c", code, "--wait", str(wait), "--", self.job(name)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.running.append(proc)
        return proc

    def began(self):
        return self.log.read_text().split()

    def until(self, true, what, timeout=20):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if true():
                return
            time.sleep(0.05)
        self.fail(f"not in {timeout}s: {what}; began {self.began()}")

    def queued(self, count):
        self.until(lambda: sum(not t.get("started") for t in heavy.queue()) == count, f"{count} waiting")

    def ps(self, *rows):
        script = self.tmp / "ps-old"
        script.write_text("#!/bin/sh\ncat <<'EOF'\n" + "\n".join(rows) + "\nEOF\n")
        script.chmod(0o755)
        os.environ["ATHENA_PS"] = str(script)


class Slots(Heavy):
    def test_one_slot_unless_config_says_more(self):
        self.assertEqual(heavy.slots(), 1)
        a = self.heavy("a")
        self.until(lambda: self.began() == ["a"], "a runs")
        self.heavy("b")
        self.queued(1)
        time.sleep(2 * heavy.POLL)
        self.assertEqual(self.began(), ["a"])
        self.let("a", "b")
        self.until(lambda: self.began() == ["a", "b"], "b after a")
        self.assertEqual(a.wait(10), 0)

    def test_three_slots_run_three_and_the_fourth_waits(self):
        self.slots(3)
        for name in "abc":
            self.heavy(name)
        self.until(lambda: sorted(self.began()) == ["a", "b", "c"], "three at once")
        self.heavy("d")
        self.queued(1)
        time.sleep(2 * heavy.POLL)
        self.assertEqual(sorted(self.began()), ["a", "b", "c"])
        self.let("b")
        self.until(lambda: self.began()[-1] == "d", "d in b's slot")

    def test_a_value_that_is_no_count_is_one_slot(self):
        for value in (0, -2, "many", None, True, [3]):
            with self.subTest(value=value):
                self.slots(value)
                self.assertEqual(heavy.slots(), 1)

    def test_fewer_slots_in_config_hold_new_starts_until_enough_ended(self):
        self.slots(3)
        for name in "ab":
            self.heavy(name)
        self.until(lambda: len(self.began()) == 2, "two at once")
        self.slots(1)
        self.heavy("c")
        self.queued(1)
        self.let("a")
        time.sleep(3 * heavy.POLL)
        self.assertNotIn("c", self.began())
        self.let("b")
        self.until(lambda: "c" in self.began(), "c once both ended")

    def test_the_commands_exit_code_and_one_that_does_not_start(self):
        self.assertEqual(self.heavy("a", body="exit 7").wait(20), 7)
        out = self.cli("heavy", "--wait", "5", "--", str(self.tmp / "nothing-here"))
        self.assertEqual(out.returncode, 127)
        self.assertEqual(heavy.queue(), [])

    def test_a_folder_that_was_deleted_stops_nothing(self):
        with mock.patch.dict(os.environ), mock.patch("os.getcwd", side_effect=FileNotFoundError):
            del os.environ["ATHENA_WORKER"]
            heavy._Ticket(["true"]).close()

    def test_no_command_is_a_usage_error(self):
        out = self.cli("heavy", "--wait", "0")
        self.assertEqual(out.returncode, 2, out.stderr)

    def test_the_go_share_only_shrinks_and_only_with_more_than_one_slot(self):
        with mock.patch("os.cpu_count", return_value=15):
            for slots, had, gets in ((1, "6", "6"), (1, None, None), (3, "6", "5"), (3, None, "5"), (3, "2", "2"), (3, "junk", "5"), (40, "6", "1")):
                with self.subTest(slots=slots, had=had):
                    env = heavy.command_env(slots, {} if had is None else {"GOMAXPROCS": had})
                    self.assertEqual(env.get("GOMAXPROCS"), gets)

    def test_the_command_gets_the_go_share(self):
        self.slots(1000)
        out = self.heavy("a", body='echo "procs=$GOMAXPROCS"', env={"GOMAXPROCS": "6"})
        self.assertIn("procs=1\n", out.communicate(timeout=20)[0])


class Order(Heavy):
    def waiting(self, *names):
        """The slot is taken, then each of `names` joins the queue once the one before it is in it."""
        self.heavy("first")
        self.until(lambda: self.began() == ["first"], "the holder runs")
        procs = {}
        for count, name in enumerate(names, 1):
            procs[name] = self.heavy(name)
            self.queued(count)
        self.let(*names)
        return procs

    def test_the_order_they_came_in_is_the_order_they_run_in(self):
        names = ["w1", "w2", "w3", "w4", "w5"]
        self.waiting(*names)
        self.let("first")
        self.until(lambda: len(self.began()) == 6, "all ran", 40)
        self.assertEqual(self.began(), ["first", *names])

    def test_a_waiter_that_died_does_not_block_the_rest(self):
        procs = self.waiting("w1", "w2", "w3")
        procs["w1"].kill()
        procs["w1"].wait(10)
        self.let("first")
        self.until(lambda: self.began() == ["first", "w2", "w3"], "the living, in order")

    def test_a_waiter_that_gave_up_leaves_the_queue(self):
        self.heavy("first")
        self.until(lambda: self.began() == ["first"], "the holder runs")
        out = self.heavy("w1", wait=0)
        self.assertEqual(out.wait(20), heavy.GAVE_UP)
        self.assertIn("slot", out.stderr.read())
        self.assertEqual([t["who"] for t in heavy.queue()], ["rex-first"])

    def test_a_command_whose_athena_heavy_was_killed_keeps_its_slot_until_it_ends(self):
        for sig in (signal.SIGKILL, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig):
                holder, after = f"h{int(sig)}", f"w{int(sig)}"
                proc = self.heavy(holder)
                self.until(lambda: holder in self.began(), "the holder runs")
                self.heavy(after)
                self.queued(1)
                proc.send_signal(sig)
                proc.wait(10)
                time.sleep(3 * heavy.POLL)
                self.assertNotIn(after, self.began())
                self.assertEqual([t["who"] for t in heavy.queue()], [f"rex-{holder}", f"rex-{after}"])
                self.let(holder, after)
                self.until(lambda: after in self.began(), "the next once the command ended")
                self.until(lambda: heavy.queue() == [], "all done")

    def daemon(self, then):
        """A body that leaves something running, with every file descriptor it was given, and goes on with `then`."""
        return f'(while [ -e "{self.log}" ]; do sleep 0.1; done) &\n{then}'

    def test_what_a_command_leaves_running_does_not_keep_its_slot(self):
        self.assertEqual(self.heavy("a", body=self.daemon("exit 0")).wait(20), 0)
        self.let("b")
        self.assertEqual(self.heavy("b", wait=5).wait(20), 0)
        self.assertEqual(heavy.queue(), [])

    def test_nor_does_it_once_athena_heavy_was_killed_and_the_command_ended(self):
        wait = f'while [ -e "{self.log}" ] && [ ! -e "{self.tmp}/go-a" ]; do sleep 0.05; done'
        proc = self.heavy("a", body=self.daemon(wait))
        self.until(lambda: self.began() == ["a"], "a runs")
        self.heavy("b")
        self.queued(1)
        proc.kill()
        proc.wait(10)
        time.sleep(2 * heavy.POLL)
        self.assertEqual(self.began(), ["a"])
        self.let("a", "b")
        self.until(lambda: self.began() == ["a", "b"], "b once a's command ended", 5)

    def orphan(self, **fields):
        """The ticket of a killed `athena heavy`, whose command is a process of this test's."""
        command = subprocess.Popen(["sleep", "60"])
        self.addCleanup(command.wait)
        self.addCleanup(command.kill)
        folder = store.ensure("run", "heavy")
        (folder / "00000001.json").write_text(json.dumps({"who": "gone", "pid": 1, "since": 1.0, "started": 1.0, "command": "build",
                                                          "child": command.pid, **fields}))
        return command

    def started_ps(self, says):
        script = self.tmp / "ps-started"
        script.write_text(f"#!/bin/sh\n{says}\n")
        script.chmod(0o755)
        os.environ["ATHENA_PS"] = str(script)

    def test_a_pid_that_is_another_process_by_now_holds_nothing(self):
        self.orphan(child_started="Mon Dec 21 10:00:00 2026")
        self.started_ps("echo 'Mon Dec 21 10:00:00 2026   '")
        self.assertEqual(len(heavy.queue()), 1)
        self.started_ps("echo 'Tue Dec 22 11:00:00 2026   '")
        self.assertEqual(heavy.queue(), [])

    def test_a_ps_that_fails_is_no_proof_the_command_ended(self):
        command = self.orphan(child_started="Mon Dec 21 10:00:00 2026")
        self.started_ps("exit 1")
        self.assertEqual(len(heavy.queue()), 1)
        command.kill()
        command.wait()
        self.assertEqual(heavy.queue(), [])

    def test_an_older_one_beside_a_command_without_its_athena_heavy_counts_as_well(self):
        self.slots(2)
        self.orphan(child_started="", first=True)
        with store.locked("locks/heavy.lock"):
            self.assertEqual(self.heavy("a", wait=0).wait(20), heavy.GAVE_UP)
            self.assertIn("2 of 2 slots in use", self.cli("heavy", "--status").stdout)

    def test_a_suspended_waiter_is_passed_over_and_keeps_its_place(self):
        with mock.patch.object(heavy, "STALE", 3.0):
            procs = self.waiting("w1")
            procs["w1"].send_signal(signal.SIGSTOP)
            self.addCleanup(procs["w1"].send_signal, signal.SIGCONT)
            self.assertEqual([t["who"] for t in heavy.ahead(10 ** 9)], ["rex-w1"])
            time.sleep(3.5)
            self.assertEqual(heavy.ahead(10 ** 9), [])
            self.assertEqual(len(heavy.queue()), 2)

    def test_one_suspended_while_it_holds_the_queue_does_not_hang_the_rest(self):
        with store.locked(heavy.GATE):
            begun = time.monotonic()
            out = self.cli("heavy", "--wait", "1", "--", self.job("a"))
            self.assertEqual(out.returncode, heavy.GAVE_UP)
            self.assertIn("queue", out.stderr)
            status = self.cli("heavy", "--status")
            self.assertEqual(status.returncode, 1)
            self.assertIn("queue", status.stderr)
            self.assertLess(time.monotonic() - begun, 25)
        self.assertEqual(self.began(), [])

    def test_a_waiter_goes_on_once_the_queue_is_free_again(self):
        self.let("a")
        with store.locked(heavy.GATE):
            waiter = self.heavy("a")
            time.sleep(1)
        self.assertEqual(waiter.wait(20), 0)


class Room(Heavy):
    def test_two_in_the_same_second_cannot_both_take_the_last_room(self):
        self.slots(3)
        env = {"ATHENA_BUDGET_FAKE": "30,500,1.0"}  # over the floor for one start, under it for a second beside it
        procs = [self.heavy(name, wait=4, env=env) for name in "abc"]
        self.until(lambda: sum(p.poll() == heavy.GAVE_UP for p in procs) == 2, "two gave up")
        self.assertEqual(len(self.began()), 1)
        said = "".join(p.stderr.read() for p in procs if p.poll() == heavy.GAVE_UP)
        self.assertIn("30% memory free, under 35% with 1 just started", said)

    def test_a_start_stops_counting_once_the_readings_show_it(self):
        self.slots(2)
        env = {"ATHENA_BUDGET_FAKE": "30,500,1.0"}
        self.heavy("a", env=env)
        self.until(lambda: self.began() == ["a"], "a runs")
        now = heavy.uptime()
        self.assertEqual(heavy.just_started(heavy.queue(), now), 1)
        self.assertEqual(heavy.just_started(heavy.queue(), now + heavy.SETTLE + 1), 0)

    def test_what_just_started_counts_against_each_reading(self):
        for now, roomy in (({"memory": 34, "disk_gb": 90, "load": 1.0, "cpus": 8}, False),
                           ({"memory": 35, "disk_gb": 90, "load": 1.0, "cpus": 8}, True),
                           ({"memory": 80, "disk_gb": 11, "load": 1.0, "cpus": 8}, False),
                           ({"memory": 80, "disk_gb": 90, "load": 21.0, "cpus": 8}, False),
                           ({"memory": None, "disk_gb": 90, "load": 1.0, "cpus": 8}, True)):
            with self.subTest(now=now):
                self.assertEqual(budget.over(now=now), [])
                self.assertEqual(budget.over(now=now, starting=1) == [], roomy)


class AnOlderAthena(Heavy):
    def test_one_still_running_takes_one_of_the_slots(self):
        self.slots(3)
        self.old("old")
        self.until(lambda: self.began() == ["old"], "the old one runs")
        for name in "abc":
            self.heavy(name)
        self.until(lambda: len(self.began()) == 3, "two beside it")
        time.sleep(3 * heavy.POLL)
        self.assertEqual(len(self.began()), 3)
        self.let("old")
        self.until(lambda: len(self.began()) == 4, "the third once it ended")

    def test_one_still_waiting_does_not_start_beside_a_full_house(self):
        self.slots(3)
        for name in "abc":
            self.heavy(name)
        self.until(lambda: len(self.began()) == 3, "three at once")
        self.old("old")
        time.sleep(5)
        self.assertNotIn("old", self.began())
        self.let("a", "b", "c")
        self.until(lambda: "old" in self.began(), "the old one's turn")

    def test_one_waiting_gets_its_slot_before_a_newer_one(self):
        """It came before the install, so before every new one; it looks only every 2 s, so its slot is left to it that long."""
        self.heavy("a")
        self.until(lambda: self.began() == ["a"], "a runs")
        self.old("old")
        self.ps("  4242     1    04:55 /x/Python -I -S -c import sys; ...\\012sys.exit(main()) /y/athena/current heavy --wait 1800 -- go test ./...")
        self.heavy("b")
        self.queued(1)
        time.sleep(1)
        self.let("a", "old", "b")
        self.until(lambda: len(self.began()) == 3, "all ran")
        self.assertEqual(self.began(), ["a", "old", "b"])

    def test_a_process_wrongly_taken_for_an_older_one_only_delays(self):
        self.ps("  4242     1    04:55 /x/Python -c import sys; ...\\012sys.exit(main()) /y/current heavy -- go test ./...")
        self.let("a")
        self.assertEqual(self.heavy("a", wait=20).wait(20), 0)


    def test_a_process_whose_arguments_are_no_text_stops_nothing(self):
        script = self.tmp / "ps-bytes"
        script.write_text("#!/bin/sh\nprintf '  4242     1    04:55 python caf\\351\\n'\n")
        script.chmod(0o755)
        self.let("a")
        env = {"ATHENA_PS": str(script), "LC_ALL": "en_US.UTF-8"}
        out = self.heavy("a", env=env)
        self.assertEqual(out.wait(20), 0, out.stderr.read())
        self.assertEqual(self.cli("heavy", "--status", env=env).returncode, 0)

    def test_the_slot_is_left_to_it_from_when_there_is_room_again(self):
        self.ps("  4242     1    04:55 /x/Python -c import sys; ...\\012sys.exit(main()) /y/current heavy -- go test ./...")
        ticket = heavy._Ticket(["true"])
        self.addCleanup(ticket.close)
        turn = heavy._Turn(ticket, None)
        os.environ["ATHENA_BUDGET_FAKE"] = "5,500,1.0"
        with mock.patch.object(heavy, "OLD_POLL", 0.2):
            self.assertIn("memory", turn.take(1, None))
            time.sleep(0.3)
            os.environ["ATHENA_BUDGET_FAKE"] = "80,500,1.0"
            self.assertIn("older athena", turn.take(1, None))


class Status(Heavy):
    def test_who_holds_since_when_with_what_and_who_waits(self):
        self.slots(2)
        for name in ("a", "b"):
            self.heavy(name)
            self.until(lambda: name in self.began(), f"{name} runs")
        for count, name in enumerate(("c", "d"), 1):
            self.heavy(name)
            self.queued(count)
        out = self.cli("heavy", "--status")
        self.assertEqual(out.returncode, 0, out.stderr)
        lines = out.stdout.splitlines()
        self.assertEqual(lines[0], "2 of 2 slots in use, 2 waiting")
        self.assertEqual([(line.split()[0], line.split()[1]) for line in lines[1:]],
                         [("holds", "rex-a"), ("holds", "rex-b"), ("waits", "rex-c"), ("waits", "rex-d")])
        self.assertRegex(lines[1], r"since \d\d:\d\d:\d\d \(\d+s\)  \S+/a\.sh$")
        self.assertRegex(lines[3], r"since \d\d:\d\d:\d\d \(\d+s\)  \S+/c\.sh$")

    def test_an_idle_mac(self):
        self.assertEqual(self.cli("heavy", "--status").stdout, "0 of 1 slot in use, 0 waiting\n")

    def test_an_older_athenas_are_shown_too(self):
        self.slots(3)
        run = "/x/Python -I -S -c import sys; ...\\012sys.exit(main()) /y/athena/current heavy --wait 1800 -- "
        self.ps(f"  4242     1    04:55 {run}go build ./...", "  4300  4242    01:00 go build ./...",
                f"  4243     1    03:00 {run}go test ./...", "  4301  4243    00:00 memory_pressure",
                "  4244     1    03:00 /x/Python -I -S -c import sys; ...\\012sys.exit(main()) /y/athena/current heavy --status",
                "  4245     1    03:00 /x/Python -I -S -c import sys; ...\\012sys.exit(main()) /y/athena/current watch --wake",
                "  4246     1    03:00 grep heavy")
        with store.locked("locks/heavy.lock"):
            lines = self.cli("heavy", "--status").stdout.splitlines()
        self.assertEqual(lines[0], "1 of 3 slots in use, 1 waiting")
        self.assertEqual(len(lines), 3, lines)
        self.assertRegex(lines[1], r"^holds  an older athena +pid 4242 +started 04:55 ago  go build \./\.\.\.$")
        self.assertRegex(lines[2], r"^waits  an older athena +pid 4243 +started 03:00 ago  go test \./\.\.\.$")

    def test_one_with_another_state_dir_is_not_ours(self):
        run = "/x/Python -c import sys; ...\\012sys.exit(main()) /y/athena/current heavy -- "
        spaced = self.tmp / "with a space"
        spaced.symlink_to(self.state)
        listed, shown = self.tmp / "listed", self.tmp / "shown"
        listed.write_text("".join(f" {4242 + n} 1 04:55 {run}{name}\n" for n, name in enumerate(("one", "two", "three", "four"))))
        shown.write_text(f" 4242 {run}env ATHENA_STATE_DIR={self.state} one PATH=/bin ATHENA_STATE_DIR=/private/tmp/other place/state HOME=/h\n"
                         f" 4243 {run}two PATH=/bin ATHENA_STATE_DIR={spaced} HOME=/h\n"
                         f" 4244 {run}three PATH=/bin HOME=/h\n 4245 {run}four\n")
        script = self.tmp / "ps-env"
        script.write_text(f'#!/bin/sh\nif [ "$1" = eww ]; then cat "{shown}"; else cat "{listed}"; fi\n')
        script.chmod(0o755)
        os.environ["ATHENA_PS"] = str(script)
        self.assertEqual([o["command"] for o in heavy._older([])], ["two", "four"])  # the third's is the default one, not this test's

    def test_an_older_holder_ps_does_not_show_still_counts(self):
        with store.locked("locks/heavy.lock"):
            lines = self.cli("heavy", "--status").stdout.splitlines()
        self.assertEqual(lines, ["1 of 1 slot in use, 0 waiting", "holds  an older athena  (ps does not show which)"])

    def test_a_dead_ones_ticket_is_not_shown_and_goes(self):
        folder = store.ensure("run", "heavy")
        (folder / "00000001.json").write_text(json.dumps({"who": "gone", "pid": 1, "since": 1.0}))
        (folder / "00000002.json").write_text("{cut sh")
        self.assertEqual(self.cli("heavy", "--status").stdout, "0 of 1 slot in use, 0 waiting\n")
        self.assertEqual(list(folder.iterdir()), [])


del Heavy  # the base has no tests of its own
