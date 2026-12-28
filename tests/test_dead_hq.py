"""DEAD-HQ-ROTATE: `athena hq rotate` starts a fresh HQ when the old one's Claude is gone, and `athena hq open` and `rotate` notice a
background session that holds HQ's conversation before they launch anything. ps and claude are stand-ins that read files here."""
import json
import os
import threading
from unittest import mock

from harness import Case, store

from athena.backends import fake
from athena.caps import hq
from athena.cli import UserError
from athena.kernel import agents, caps, config, inbox

OLD, NEW, OTHER = "old-conversation", "new-conversation", "other-conversation"
OLD_PID = 4242
EMPTY_BOX, TYPED_BOX = "❯ ", "❯ half a thought"

PS = """#!/bin/sh
[ -f "{tmp}/ps-down" ] && {{ echo "ps: no answer" >&2; exit 2; }}
for asked; do :; done
code=1
while read -r pid rest; do
	case ",$asked," in *",$pid,"*) echo "$pid $rest"; code=0 ;; esac
done < "{tmp}/processes"
exit $code
"""
CLAUDE = """#!/bin/sh
echo "$*" >> "{tmp}/claude-calls"
case "$1" in
agents) [ -f "{tmp}/agents-down" ] && {{ echo "no agents here" >&2; exit 1; }}; case "$*" in *--all*) cat "{tmp}/agents-all.json" ;; *) cat "{tmp}/agents.json" ;; esac ;;
stop) [ -f "{tmp}/stop-fails" ] || echo "[]" > "{tmp}/agents.json" ;;
esac
"""


class DeadHQ(Case):

    def setUp(self):
        super().setUp()
        self.name = config.hq_name()
        self.processes = self.tmp / "processes"
        self.processes.write_text("")
        self.listing([])
        for tool, text in (("ps-table", PS), ("claude-stand-in", CLAUDE)):
            script = self.stubs / tool
            script.write_text(text.format(tmp=self.tmp))
            script.chmod(0o755)
        os.environ.update(ATHENA_PS=str(self.stubs / "ps-table"), ATHENA_CLAUDE=str(self.stubs / "claude-stand-in"),
                          CLAUDE_CONFIG_DIR=str(self.home / ".claude"))
        self.backend = caps.CTX.backend
        self.old = self.backend.create(self.name, str(self.tmp), ["x"], block_label=self.name, window_label=self.name)
        hq._save({"space": self.old.space, "window": self.old.window, "block": self.old.block, "session": OLD, "cwd": str(self.tmp)})
        store.write_json(store.path("hq-start.json"), {"session_id": OLD, "pid": OLD_PID})
        store.ensure("run")
        agents.pid_file(self.name).write_text(f"{OLD_PID}\n")  # it outlives its Claude, which no process table line has: dead
        self.launched, self.next_pid, self.starts = [], OLD_PID, True
        for made in ("new_window", "create"):
            self.patch(type(self.backend), made, autospec=True, side_effect=self.launching(getattr(type(self.backend), made)))
        self.deliver = self.patch(inbox, "deliver")
        self.patch(hq, "TYPING_WAIT", 0.5)
        self.patch(hq, "BACKGROUND_POLL", 0.1, create=True)
        self.patch(hq, "LAUNCH_WAIT", 2.0, create=True)

    def patch(self, *args, **kwargs):
        patcher = mock.patch.object(*args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def launching(self, real):
        """As Rex and the launcher do: the block opens, its shell writes its pid, Claude starts and its SessionStart hook runs."""
        def made(backend, *args, **kwargs):
            place = real(backend, *args, **kwargs)
            script = store.path("run", f"{self.name}.sh").read_text()
            self.launched.append(script)
            if self.starts:
                self.next_pid += 1
                self.runs(self.next_pid, place)
                resumed = OLD if f"--resume {OLD}" in script else NEW
                store.write_json(store.path("hq-start.json"), {"session_id": resumed, "pid": self.next_pid})
            return place
        return made

    def runs(self, pid, place, status="idle", screen=EMPTY_BOX):
        with self.processes.open("a") as f:
            f.write(f"{pid} S claude --name {self.name}\n")
        agents.pid_file(self.name).write_text(f"{pid}\n")
        self.shows(place, status, screen)

    def shows(self, place, status, screen=EMPTY_BOX):
        data = fake._load()
        data["spaces"][place.space]["blocks"][place.block].update(status={"state": status} if status else None, screen=screen)
        fake._save(data)

    def listing(self, entries, ended=()):
        """`entries` are what `claude agents --json` prints; with `--all` it prints the `ended` ones too."""
        (self.tmp / "agents-all.json").write_text(json.dumps([*entries, *ended]))
        (self.tmp / "agents.json").write_text(json.dumps(entries))

    def entry(self, session=OLD, short="abcd1234", **live):
        """The fields Claude Code 2.1.358 lists, captured from real background sessions, with made-up values. `live` is `pid` and `status`,
        which only one with a process has, and `state`."""
        return {"id": short, "cwd": "/somewhere", "kind": "background", "startedAt": 1700000000000, "sessionId": session, "name": self.name, **live}

    def background(self, session=OLD, status="idle", state="done", tasks=0, short="abcd1234"):
        """A live background session, as listed, and its job's own file."""
        self.listing([self.entry(session, short, pid=77, state=state, **({"status": status} if status else {}))])
        job = self.home / ".claude" / "jobs" / short
        job.mkdir(parents=True, exist_ok=True)
        (job / "state.json").write_text(json.dumps({"sessionId": session, "state": state, "tempo": "idle" if state == "done" else "active",
                                                     "inFlight": {"tasks": tasks, "queued": 0, "kinds": [], "drainableMonitors": 0}}))

    def stops(self):
        path = self.tmp / "claude-calls"
        return [line for line in (path.read_text().splitlines() if path.exists() else []) if line.startswith("stop")]

    def left_alone(self, reason):
        """A rotation is skipped for `reason`: nothing launched, stopped, typed or forgotten."""
        before = hq.load()
        with self.assertRaisesRegex(UserError, f"^rotation skipped: .*{reason}"):
            hq.rotate("threads")
        self.assertEqual((self.launched, self.stops()), ([], []))
        data = fake._load()
        self.assertEqual((data["typed"], data["pressed"]), ([], []))
        self.assertEqual(hq.load(), before)
        self.assertEqual(store.read_dict(store.path("hq-start.json")).get("session_id"), OLD)
        self.deliver.assert_not_called()

    # 1. no live HQ

    def test_a_dead_hq_rotates_to_a_fresh_conversation_and_open_does_not_go_back(self):
        store.write_text(store.path("threads.md"), "waiting on the review\n")
        out = hq.rotate()
        self.assertEqual(out["outcome"], "rotated")
        self.assertEqual(len(self.launched), 1)
        self.assertNotIn("--resume", self.launched[0])
        record = hq.load()
        self.assertEqual((record["session"], record["previous_session"]), (None, OLD))
        self.assertEqual(hq.trusted_session(), NEW)
        self.assertEqual(self.deliver.call_args.args[2], hq.ROTATED.format(handoff=store.path("handoff.md")))
        handoff = store.path("handoff.md").read_text()
        self.assertIn("waiting on the review", handoff)
        self.assertIn(OLD, handoff, "the handoff still names the old conversation")
        self.assertFalse(store.path("threads.md").exists())
        self.assertEqual(set(fake._load()["spaces"][self.old.space]["blocks"]), {record["block"]}, "the dead HQ's block is replaced")
        self.assertEqual(fake._load()["typed"], [], "no /exit typed: there is nothing to exit")

        self.assertEqual(hq.open_hq(focus=False, routine=False)["outcome"], "running")
        self.processes.write_text("")  # and once the fresh one dies too
        self.assertEqual(hq.open_hq(focus=False, routine=False)["outcome"], "resumed")
        self.assertIn(f"--resume {NEW}", self.launched[-1])

    def test_a_stopped_hq_rotates_too(self):
        self.backend.close_space(self.old.space)
        hq._save({**hq.load(), "space": None, "window": None, "block": None})
        self.assertEqual(hq.rotate("threads")["outcome"], "rotated")
        self.assertNotIn("--resume", self.launched[0])

    def test_a_rotation_lost_before_its_new_hq_started_keeps_the_conversation_it_came_from(self):
        store.path("hq-start.json").unlink()
        hq._save({**hq.load(), "session": None, "previous_session": OLD})
        hq.rotate("threads")
        self.assertEqual(hq.load()["previous_session"], OLD)

    def test_a_launch_that_fails_leaves_the_old_conversation_to_open(self):
        with mock.patch.object(agents, "restart", side_effect=agents.BackendError("timeout", "Rex did not answer")):
            with self.assertRaises(agents.BackendError):
                hq.rotate("threads")
        self.assertEqual(hq.resumable(), OLD)

    def test_a_busy_hq_is_left_alone(self):
        self.runs(OLD_PID, self.old, status="working")
        self.left_alone("HQ is working")

    def test_a_typed_in_hq_is_left_alone(self):
        self.runs(OLD_PID, self.old, screen=TYPED_BOX)
        self.left_alone("its box holds unsent text")

    def test_an_hq_whose_state_cant_be_read_is_left_alone(self):
        (self.tmp / "ps-down").write_text("")
        self.left_alone("can't be read .*ps failed")

    def test_a_rex_server_that_does_not_answer_is_not_a_dead_hq(self):
        fake._save({**fake._load(), "up": False})
        self.left_alone("can't be read .*server down")

    def test_an_hq_that_is_only_just_starting_is_not_a_dead_one(self):
        """Every launch, revive's too, removes the pid file first: none on record is a launch on its way, not a Claude that ended."""
        agents.pid_file(self.name).unlink()
        self.left_alone("no pid on record")

    def test_two_rotations_at_once_start_one_hq(self):
        both = threading.Barrier(2)
        real, outcomes = hq.build_handoff, []

        def together(*args, **kwargs):  # both have looked at the dead HQ by now, and neither has acted
            both.wait(10)
            return real(*args, **kwargs)

        def one():
            try:
                outcomes.append(hq.rotate("threads")["outcome"])
            except UserError as exc:
                outcomes.append(str(exc))
        with mock.patch.object(hq, "build_handoff", side_effect=together):
            threads = [threading.Thread(target=one) for _ in range(2)]
            [t.start() for t in threads]
            [t.join(30) for t in threads]
        self.assertEqual(len(self.launched), 1)
        self.assertEqual(sorted(outcomes), ["rotated", "rotation skipped: HQ was stopped, started or rotated meanwhile"])
        self.assertEqual(hq.load()["previous_session"], OLD)

    def test_a_rotation_that_waited_on_a_live_hq_does_not_rotate_the_next_one(self):
        self.runs(OLD_PID, self.old)

        def rotated_meanwhile(*_):
            hq._launch(hq.load(), hq.claude_args(), str(self.tmp), inline=True)  # in the same block, as its relay does
            return True
        with mock.patch.object(hq, "_wait_quiet", side_effect=rotated_meanwhile):
            with self.assertRaisesRegex(UserError, "HQ was stopped, started or rotated meanwhile"):
                hq.rotate("threads")
        self.assertEqual((self.launched, fake._load()["typed"]), ([], []))

    def test_a_live_hq_that_was_cleared_during_the_wait_still_rotates(self):
        self.runs(OLD_PID, self.old)

        def cleared(*_):
            store.write_json(store.path("hq-start.json"), {"session_id": NEW, "source": "clear"})
            return True
        with mock.patch.object(hq, "_wait_quiet", side_effect=cleared), mock.patch.object(agents, "graceful_exit", return_value=True):
            self.assertEqual(hq.rotate("threads")["outcome"], "rotated")

    def test_a_launch_that_got_no_pid_is_not_called_a_dead_hq(self):
        with mock.patch.object(type(self.backend), "new_window", side_effect=agents.BackendError("timeout", "Rex did not answer")):
            with self.assertRaises(agents.BackendError):
                hq.rotate("threads")
        with self.assertRaisesRegex(UserError, "no pid on record: .*its last launch failed.*`athena hq` opens it"):
            hq.rotate("threads")
        self.assertEqual(hq.open_hq(focus=False, routine=False)["outcome"], "resumed")
        self.assertIn(f"--resume {OLD}", self.launched[-1])

    def test_the_lock_is_held_until_the_fresh_hq_shows_as_running(self):
        """Its launcher writes its pid a moment after Rex opened the block: an `open` let in before then would see no HQ and start one."""
        self.starts = False
        seen = []

        def starts_late():
            with store.locked("locks/hq.lock", blocking=False) as got:
                seen.append(got)
            place = agents.place_of(hq.load())
            self.runs(OLD_PID + 1, place)
        real = hq._launch

        def launch(*args, **kwargs):
            out = real(*args, **kwargs)
            timer = threading.Timer(0.4, starts_late)
            timer.start()
            self.addCleanup(timer.join)
            return out
        with mock.patch.object(hq, "_launch", side_effect=launch):
            self.assertEqual(hq.rotate("threads")["outcome"], "rotated")
        self.assertEqual(seen, [False])

    # 2. a background session holds HQ's conversation

    def test_open_says_a_background_session_holds_hqs_conversation_and_launches_nothing(self):
        for status, state in (("busy", "working"), ("idle", "done")):
            self.background(status=status, state=state)
            with self.assertRaises(UserError) as said:
                hq.open_hq(focus=False)
            self.assertIn("running in the background", str(said.exception))
            self.assertIn("`claude attach abcd1234`", str(said.exception))
            self.assertIn("`claude stop abcd1234`", str(said.exception))
        self.assertEqual((self.launched, self.stops()), ([], []))
        self.deliver.assert_not_called()

    def test_open_goes_on_past_another_background_session_and_past_a_listing_it_cant_read(self):
        self.background(session=OTHER)
        self.assertEqual(hq.open_hq(focus=False, routine=False)["outcome"], "resumed")
        self.processes.write_text("")
        (self.tmp / "agents-down").write_text("")
        self.assertEqual(hq.open_hq(focus=False, routine=False)["outcome"], "resumed", "Claude itself refuses a held conversation")
        self.assertEqual(self.stops(), [])

    def test_a_background_hq_that_ended_or_was_stopped_holds_nothing(self):
        """Only `--all` lists it, with no pid, and Claude resumes its conversation: seen with real sessions, stopped and killed."""
        for state in ("done", "stopped", "failed"):
            self.listing([], ended=[self.entry(state=state)])
            self.assertEqual(hq.open_hq(focus=False, routine=False)["outcome"], "resumed", state)
            self.assertIn(f"--resume {OLD}", self.launched[-1])
            self.processes.write_text("")
        self.assertEqual(hq.rotate("threads")["outcome"], "rotated")
        self.assertEqual(self.stops(), [])

    def test_an_unfinished_background_hq_whose_process_ended_still_holds_its_conversation(self):
        """Claude starts it again by itself within seconds, so it stays listed, with no pid or status."""
        for state in ("working", "blocked"):
            self.listing([self.entry(state=state)])
            self.left_alone("not known to be idle")
            with self.assertRaisesRegex(UserError, "running in the background"):
                hq.open_hq(focus=False)

    def test_a_background_hq_that_got_busy_just_before_the_stop_is_not_stopped(self):
        self.background()
        real = hq._stop_held

        def busy_now(*args):
            self.background(status="busy", state="working")
            return real(*args)
        with mock.patch.object(hq, "_stop_held", side_effect=busy_now):
            with self.assertRaisesRegex(UserError, "^rotation skipped: .*not known to be idle \\(it is busy\\)"):
                hq.rotate("threads")
        self.assertEqual((self.stops(), self.launched), ([], []))
        self.assertEqual(hq.resumable(), OLD)

    def test_rotate_stops_an_idle_background_hq_and_starts_a_fresh_one(self):
        self.background()
        self.assertEqual(hq.rotate("threads")["outcome"], "rotated")
        self.assertEqual(self.stops(), ["stop abcd1234"])
        self.assertEqual(len(self.launched), 1)
        self.assertNotIn("--resume", self.launched[0])

    def test_rotate_waits_for_a_background_hq_to_end_its_turn(self):
        """HQ asks for a rotation from its own Bash tool, so it is always busy as the rotation starts."""
        self.background(status="busy", state="working")
        self.patch(hq, "TYPING_WAIT", 10)
        timer = threading.Timer(0.5, self.background)
        timer.start()
        self.addCleanup(timer.join)
        self.assertEqual(hq.rotate("threads")["outcome"], "rotated")
        self.assertEqual(self.stops(), ["stop abcd1234"])

    def test_a_background_hq_that_moved_to_another_conversation_during_the_wait_is_left_alone(self):
        """A /clear in an attached background HQ: nothing holds the old conversation any more, but HQ still runs, on the new one."""
        self.background(status="busy", state="working")
        self.patch(hq, "TYPING_WAIT", 10)

        def cleared():
            store.write_json(store.path("hq-start.json"), {"session_id": NEW, "source": "clear"})
            self.background(session=NEW, status="busy", state="working")
        timer = threading.Timer(0.5, cleared)
        timer.start()
        self.addCleanup(timer.join)
        with self.assertRaisesRegex(UserError, "^rotation skipped: HQ moved on to another conversation meanwhile"):
            hq.rotate("threads")
        self.assertEqual((self.launched, self.stops()), ([], []))
        self.assertEqual(hq.resumable(), NEW)

    def test_a_background_hq_not_known_to_be_idle_is_not_stopped(self):
        for case, reason in (({"status": "busy", "state": "working"}, "it is busy"), ({"status": "idle", "state": "blocked"}, "it is blocked"),
                             ({"status": None, "state": "done"}, "its status is unknown"), ({"tasks": 1}, "it has work running or queued")):
            with self.subTest(case):
                self.background(**case)
                self.left_alone(rf"running in the background and not known to be idle \({reason}\).*`claude stop abcd1234`")
                with self.assertRaisesRegex(UserError, rf"running in the background \({reason}\)"):
                    hq.open_hq(focus=False)
        self.background()
        (self.home / ".claude" / "jobs" / "abcd1234" / "state.json").unlink()
        self.left_alone("its job's file doesn't say what is in flight")

    def test_a_state_that_cant_be_read_once_the_wait_is_over_is_the_reason_given(self):
        for down, reason in ((lambda: fake._save({**fake._load(), "up": False}), "can't be read .*server down"),
                             (lambda: (self.tmp / "ps-down").write_text(""), "can't be read .*ps failed")):
            real, looks = hq._held, []

            def held(session):
                if not looks:
                    down()
                looks.append(session)
                return real(session)
            with mock.patch.object(hq, "_held", side_effect=held):
                self.left_alone(reason)
            fake._save({**fake._load(), "up": True})

    def test_a_background_session_with_another_id_is_never_stopped(self):
        self.background(session=OTHER)
        self.assertEqual(hq.rotate("threads")["outcome"], "rotated")
        self.assertEqual(self.stops(), [])

    def test_rotate_leaves_hq_alone_when_the_sessions_cant_be_listed(self):
        (self.tmp / "agents-down").write_text("")
        self.left_alone("can't tell whether .*no agents here")
        (self.tmp / "agents-down").unlink()
        (self.tmp / "agents.json").write_text("not json")
        self.left_alone("can't tell whether")

    def test_rotate_leaves_a_conversation_open_in_another_terminal_alone(self):
        self.listing([{"kind": "interactive", "sessionId": OLD, "pid": 78, "status": "idle"}])
        self.left_alone(r"open in another Claude \(pid 78\)")

    def test_a_background_hq_that_does_not_stop_gets_no_second_hq(self):
        self.background()
        (self.tmp / "stop-fails").write_text("")
        self.patch(agents.stop_background, "__defaults__", (0.5,))
        with self.assertRaisesRegex(UserError, "not known to have ended after `claude stop abcd1234`"):
            hq.rotate("threads")
        self.assertEqual(self.launched, [])
        self.assertEqual(hq.resumable(), OLD)
