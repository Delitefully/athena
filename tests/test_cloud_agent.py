"""The program athena puts on a cloud worker's runner (athena/caps/cloudlink/agent.py): its queues, the terminal it keeps and the
worker's own `athena report`. Claude and git are stood in for; everything else is the real code on a temp folder."""
import fcntl
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from athena.caps import cloudlink
from athena.caps.cloudlink import agent, tab

PROMPT = "\u276f \n\u2500\u2500\u2500\u2500\n  \u23f5\u23f5 auto mode on (shift+tab to cycle)"


class FakeTerminal:
    """The program that holds the terminal, and git: what was typed, and what the terminal printed (`screen`)."""
    def __init__(self, session=False, screen=PROMPT, home=None):
        self.session, self.home, self.calls, self.typed, self.starts, self.during_paste = session, home, [], [], [], None
        self.screen = screen

    @property
    def screen(self):
        return self._screen

    @screen.setter
    def screen(self, text):
        self._screen = text
        with open(os.path.join(self.home, "pty.log"), "a") as f:
            f.write(text)

    def claude(self, running):
        """What the start script does: a mark for as long as its Claude runs."""
        mark = os.path.join(self.home, "claude.running")
        if running:
            open(mark, "w").close()
        elif os.path.exists(mark):
            os.remove(mark)

    def __call__(self, argv, input=None):
        self.calls.append((list(argv), input))
        return 0, ""

    def hold(self, script):
        self.starts.append(script)
        self.session = True
        self.claude(True)
        self.screen = self._screen

    def ask(self, kind, data=b""):
        if not self.session:
            return False
        if kind == b"i":
            if data.startswith(b"\x1b[200~") and self.during_paste:
                self.during_paste()
            self.typed.append(data.decode())
        elif kind == b"q":
            self.session = False
        return True

    def pasted(self):
        return [text[6:-6] for text in self.typed if text.startswith("\x1b[200~")]

    def keys(self):
        return [text for text in self.typed if not text.startswith("\x1b[200~")]


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.terminal = FakeTerminal(home=self.dir)
        self.agent = self.make()

    def make(self, **more):
        made = agent.Agent(self.dir, run=self.terminal, sleep=lambda s: None, hold=self.terminal.hold, **more)
        made._ask = self.terminal.ask
        return made


class Outbox(Base):
    def test_each_entry_gets_the_next_number(self):
        self.assertEqual(self.agent.post("msg", {"text": "a"})["seq"], 1)
        self.assertEqual(self.agent.post("msg", {"text": "b"})["seq"], 2)

    def test_reading_after_a_number_gives_only_what_came_later_in_order(self):
        for text in "abc":
            self.agent.post("msg", {"text": text})
        self.assertEqual([e["text"] for e in self.agent.outbox(after=1)], ["b", "c"])
        self.assertEqual(self.agent.outbox(after=3), [])

    def test_numbers_go_on_after_a_restart(self):
        self.agent.post("msg", {"text": "a"})
        self.assertEqual(self.make().post("msg", {"text": "b"})["seq"], 2)

    def test_a_torn_last_line_is_skipped_and_the_next_entry_is_whole(self):
        self.agent.post("msg", {"text": "a"})
        with open(os.path.join(self.dir, "outbox.jsonl"), "a") as f:
            f.write('{"seq": 2, "kind": "msg", "te')
        self.assertEqual([e["seq"] for e in self.agent.outbox(after=0)], [1])
        self.agent.post("msg", {"text": "after the tear"})
        self.assertEqual([e["text"] for e in self.agent.outbox(after=1)], ["after the tear"])

    def test_two_writers_never_share_a_number(self):
        """`athena msg` and `athena report` run side by side by the worker: the second waits for the first."""
        held = open(os.path.join(self.dir, "lock"), "w")
        fcntl.flock(held, fcntl.LOCK_EX)
        script = (f"import sys; sys.path.insert(0, {str(Path(agent.__file__).parents[3])!r}); from athena.caps.cloudlink import agent; "
                  f"agent.Agent({self.dir!r}).post('msg', {{'text': 'second'}})")
        other = subprocess.Popen(["/usr/bin/python3", "-B", "-c", script])
        try:
            with self.assertRaises(subprocess.TimeoutExpired):
                other.wait(timeout=0.7)  # it waits for the lock
            self.assertEqual(self.agent.outbox(), [])
        finally:
            fcntl.flock(held, fcntl.LOCK_UN)
            held.close()
        self.assertEqual(other.wait(timeout=10), 0)
        self.assertEqual([e["text"] for e in self.agent.outbox()], ["second"])


class Identity(Base):
    """A VM that was reclaimed comes back with none of this folder: its numbers start over. The id says so."""
    def test_the_runner_keeps_one_id_for_as_long_as_its_files_last(self):
        first = self.agent.ident()
        self.assertRegex(first, r"^[0-9a-f]{12}$")
        self.assertEqual(self.make().ident(), first)
        self.assertEqual(self.agent.status()["runner"], first)

    def test_a_rebuilt_runner_has_another(self):
        other = agent.Agent(tempfile.mkdtemp(), run=self.terminal, sleep=lambda s: None)
        self.assertNotEqual(other.ident(), self.agent.ident())

    def test_a_message_numbered_for_an_earlier_runner_is_refused_not_kept(self):
        self.terminal.session = True
        self.terminal.claude(True)
        out = self.agent.deliver(7, "for the runner that was", runner="0123456789ab")
        self.assertEqual((out["ack"], out["stale"], out["runner"]), (None, True, self.agent.ident()))
        self.assertEqual(self.terminal.pasted(), [])
        self.assertEqual(self.agent.status()["waiting"], 0, "nothing waits under a number that will never come up")
        self.assertTrue(self.agent.deliver(1, "for this one", runner=self.agent.ident())["pasted"])


class Deliver(Base):
    def setUp(self):
        super().setUp()
        self.terminal.session = True
        self.terminal.claude(True)

    def test_a_message_is_pasted_into_the_terminal_and_submitted(self):
        out = self.agent.deliver(1, "hello\nworld")
        self.assertEqual((out["ack"], out["dup"], out["pasted"]), (1, False, True))
        self.assertEqual(self.terminal.pasted(), ["hello\nworld"])
        self.assertEqual(self.terminal.keys(), ["\r"])

    def test_the_same_number_twice_is_pasted_once(self):
        self.agent.deliver(1, "hello")
        out = self.agent.deliver(1, "hello")
        self.assertEqual((out["dup"], out["pasted"]), (True, False))
        self.assertEqual(self.terminal.pasted(), ["hello"])

    def test_a_later_number_waits_for_the_one_before_it_and_nothing_is_lost(self):
        """Seen in review: #2 came the session's way while #1 was still queued on the link; #1 must not read as a duplicate."""
        out = self.agent.deliver(2, "two")
        self.assertEqual((out["ack"], out["dup"], out["pasted"]), (2, False, False))
        self.assertEqual(self.terminal.pasted(), [])
        out = self.agent.deliver(1, "one")
        self.assertEqual((out["dup"], out["pasted"]), (False, True))
        self.assertEqual(self.terminal.pasted(), ["one", "two"])
        self.assertTrue(self.agent.deliver(2, "two")["dup"])

    def test_with_no_terminal_it_is_kept_and_pasted_when_one_starts(self):
        self.terminal.session = False
        out = self.agent.deliver(1, "while asleep")
        self.assertEqual((out["ack"], out["pasted"]), (1, False))
        self.agent.ensure(cwd=self.dir)
        self.assertEqual(self.terminal.pasted(), ["while asleep"])
        self.agent.ensure(cwd=self.dir)  # and not again
        self.assertEqual(self.terminal.pasted(), ["while asleep"])

    def test_it_is_not_pasted_into_a_shell_after_claude_has_exited(self):
        """The terminal falls back to a root shell when Claude exits: a message there would be run as a command."""
        self.terminal.claude(False)
        self.assertFalse(self.agent.deliver(1, "please run `rm -rf build` and retry")["pasted"])
        self.assertEqual(self.terminal.pasted(), [])

    def test_it_waits_while_a_dialog_has_the_screen_and_goes_in_before_the_next_one(self):
        self.terminal.screen = " Allow this command?\n \u276f Yes\n   No\n Enter to confirm \u00b7 Esc to cancel"
        self.assertFalse(self.agent.deliver(1, "first")["pasted"])
        self.terminal.screen = PROMPT
        self.agent.deliver(2, "second")
        self.assertEqual(self.terminal.pasted(), ["first", "second"])

    def test_words_on_screen_that_only_look_like_a_dialog_do_not_hold_it(self):
        """A worker reading a file that says "Enter to confirm" is still at its prompt: only the foot of the screen counts."""
        self.terminal.screen = "  12  FIRST_RUN = ('Choose the text style', 'Press Enter to continue', 'Enter to confirm')\n" + PROMPT
        self.assertTrue(self.agent.deliver(1, "hello")["pasted"])

    def test_settle_pastes_what_waited_once_the_prompt_is_back(self):
        self.terminal.claude(False)
        self.agent.deliver(1, "held")
        self.assertEqual(self.agent.settle(), 0)
        self.terminal.claude(True)
        self.assertEqual(self.agent.settle(), 1)
        self.assertEqual(self.terminal.pasted(), ["held"])
        self.assertEqual(self.agent.settle(), 0)

    def test_the_cursor_outlives_a_restart(self):
        self.agent.deliver(1, "x")
        self.assertTrue(self.make().deliver(1, "x")["dup"])

    def test_a_second_delivery_of_the_same_number_waits_for_the_first_to_finish(self):
        """The keeper's relay and the link's retry can arrive together: the paste is under a lock, so only one pastes."""
        seen = []

        def try_lock():
            with open(os.path.join(self.dir, "lock"), "w") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    seen.append("free")
                except OSError:
                    seen.append("held")
        self.terminal.during_paste = try_lock
        self.agent.deliver(1, "x")
        self.assertEqual(seen, ["held"])


class Ensure(Base):
    def task(self):
        task = os.path.join(self.dir, "task.txt")
        with open(task, "w") as f:
            f.write("do the thing")
        return task

    def script(self):
        return open(os.path.join(self.dir, "start.sh")).read()

    def test_the_first_start_runs_claude_on_the_task_under_an_id_of_its_own(self):
        task = self.task()
        out = self.agent.ensure(cwd=self.dir, task_file=task, label="w1")
        self.assertEqual((out["terminal"], out["ready"]), ("started", True))
        self.assertEqual(self.terminal.starts, [f"{self.dir}/start.sh"])
        self.assertIn(f"cd {self.dir}\n", self.script())
        self.assertIn("CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN=1", self.script(), "so Rex scrolls it, and not a round trip")
        self.assertRegex(self.script(), r'claude --permission-mode auto --session-id [0-9a-f-]{36} "\$\(cat ' + task + r'\)"')
        self.assertNotIn("--resume", self.script())

    def test_a_start_after_a_pause_resumes_that_conversation_not_the_keepers(self):
        """The keeper's own conversation lives in the same folder and is the newer one, so `--continue` could pick it."""
        self.agent.ensure(cwd=self.dir, task_file=self.task())
        started = self.script().split("--session-id ")[1].split()[0]
        self.terminal.session = False  # the VM slept: the terminal is gone, the files are not
        out = self.agent.ensure()
        self.assertEqual(out["terminal"], "resumed")
        self.assertIn(f"--resume {started}", self.script())
        self.assertNotIn("--continue", self.script())

    def test_claude_runs_on_the_model_and_effort_it_was_given_after_a_pause_too(self):
        """Seen live: started with neither, a linked worker ran on Haiku."""
        flags = "claude --permission-mode auto --model 'opus[1m]' --effort high"
        self.agent.ensure(cwd=self.dir, task_file=self.task(), model="opus[1m]", effort="high")
        self.assertIn(f"\n{flags} --session-id ", self.script())
        self.terminal.session = False
        self.agent.ensure()
        self.assertRegex(self.script(), rf"\n{re.escape(flags)} --resume \S+ \|\| {re.escape(flags)}\n")

    def test_the_start_script_marks_claude_as_running_and_unmarks_it_when_it_exits(self):
        """Seen on a real runner: tmux names the start script (bash) as the pane's program, never claude, so that can't tell
        Claude from the shell it leaves behind. The script's own mark can."""
        self.agent.ensure(cwd=self.dir)
        script = self.script()
        mark = f"{self.dir}/claude.running"
        self.assertLess(script.index(f"touch {mark}"), script.index("claude --permission-mode"))
        self.assertLess(script.index("claude --permission-mode"), script.index(f"rm -f {mark}"))
        self.assertLess(script.index(f"rm -f {mark}"), script.index("exec bash -l"))

    def test_a_running_terminal_is_left_alone(self):
        self.terminal.session = True
        self.assertEqual(self.agent.ensure(cwd=self.dir)["terminal"], "running")
        self.assertFalse(self.terminal.starts)

    def test_no_key_is_pressed_in_a_running_terminal_whatever_it_shows(self):
        """Seen in review: Enter pressed into a running worker's dialog, or after what a person had half typed."""
        self.terminal.session = True
        self.terminal.screen = " Run this command?\n Enter to confirm \u00b7 Esc to cancel\n\u276f half a senten"
        self.agent.ensure(cwd=self.dir)
        self.assertEqual(self.terminal.keys(), [])

    def screens(self, *screens):
        """A terminal that shows these one after another, the next at each Enter, then Claude's prompt."""
        left, ask = [*screens[1:], PROMPT], self.terminal.ask

        def typed(kind, data=b""):
            if kind == b"i" and data.endswith(b"\r") and left:
                self.terminal.screen = left.pop(0)
            return ask(kind, data)
        self.terminal._screen = screens[0]
        self.agent._ask = typed

    def test_a_new_vms_first_run_screens_are_stepped_through(self):
        """Seen on a real runner: the theme chooser, then the security notes, before any prompt."""
        self.screens(" Let's get started.\n Choose the text style that looks best with your terminal\n \u276f Auto",
                     " Security notes:\n Press Enter to continue")
        out = self.agent.ensure(cwd=self.dir)
        self.assertEqual(self.terminal.keys(), ["\r", "\r"])
        self.assertTrue(out["ready"])

    def test_a_trust_prompt_is_answered_yes(self):
        self.screens("Trust this folder?\n\u276f No, exit\n  Yes, I trust this folder")
        self.agent.ensure(cwd=self.dir)
        self.assertEqual(self.terminal.keys(), ["\x1b[B\r"])


class Holder(unittest.TestCase):
    """The terminal itself and a window on it, both real: a program on a pseudo-terminal, its holder, and the Mac's tab at the far end."""
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        place = os.environ.get("ATHENA_SANDBOX_SOCKETS") or self.dir
        self.socket, self.log = os.path.join(place, f"p{os.getpid()}-{id(self) % 9999}"), os.path.join(self.dir, "pty.log")
        self.held = None

    def tearDown(self):
        if self.held and self.held.poll() is None:
            self.held.terminate()
            self.held.wait()

    def start(self, script):
        path = os.path.join(self.dir, "run.sh")
        Path(path).write_text("#!/bin/sh\n" + script)
        os.chmod(path, 0o755)
        code = ("import sys; sys.path.insert(0, %r)\nfrom athena.caps.cloudlink import agent\n"
                "agent.Terminal([%r], %r, %r).serve()" % (str(Path(cloudlink.__file__).parents[3]), path, self.socket, self.log))
        self.held = subprocess.Popen([sys.executable, "-B", "-c", code])
        for _ in range(200):
            if os.path.exists(self.socket):
                return
            time.sleep(0.02)
        self.fail("nothing holds it")

    def window(self, known=None):
        """A tab, following until told otherwise: (the tab, what it drew so far, a way to cut its connection)."""
        out, into = os.pipe()
        tab_ = known or tab.Tab(out=into)
        tab_.out = into
        code = ("import sys; sys.path.insert(0, %r)\nfrom athena.caps.cloudlink import agent\nagent.pipe(%r)"
                % (str(Path(cloudlink.__file__).parents[3]), self.socket))
        threading.Thread(target=tab_.follow, args=([sys.executable, "-B", "-c", code],), daemon=True).start()
        drawn = bytearray()

        def read():
            while True:
                data = os.read(out, 65536)
                if not data:
                    return
                drawn.extend(data)
        threading.Thread(target=read, daemon=True).start()
        return tab_, drawn

    def until(self, drawn, words):
        for _ in range(500):
            if words in bytes(drawn):
                return
            time.sleep(0.01)
        self.fail(f"{words!r} never came: {bytes(drawn)[-300:]!r}")

    def test_what_is_printed_comes_as_it_is_and_what_is_typed_goes_there(self):
        self.start("printf '\\033[38;2;1;2;3mred\\033[0m \\342\\217\\272\\n'; read line; echo \"got $line\"; sleep 30\n")
        tab_, drawn = self.window()
        self.until(drawn, b"\x1b[38;2;1;2;3mred\x1b[0m \xe2\x8f\xba")
        tab_.typed(b"hello\r")
        self.until(drawn, b"got hello")
        self.assertIn(b"app=claude-code", bytes(drawn), "its tab is Claude's to Rex, not its carrier's")

    def test_a_dropped_connection_goes_on_from_the_byte_it_had(self):
        self.start("i=0; while [ $i -lt 400 ]; do echo line-$i-; i=$((i+1)); sleep 0.005; done; sleep 30\n")
        tab_, first = self.window()
        self.until(first, b"line-50-")
        tab_.far.kill()
        time.sleep(0.3)
        tab_, second = self.window(tab_)
        self.until(second, b"line-399-")
        whole = (bytes(first) + bytes(second)).replace(tab.RESET + tab.NAMED, b"")
        self.assertEqual(whole.replace(b"\r", b"").split(), [f"line-{n}-".encode() for n in range(400)], "nothing twice, nothing lost")

    def test_another_terminal_starts_clean(self):
        self.start("echo one; sleep 30\n")
        tab_, first = self.window()
        self.until(first, b"one")
        self.held.terminate()
        self.held.wait()
        os.remove(self.socket)
        time.sleep(0.2)
        self.start("echo two; sleep 30\n")
        tab_, second = self.window(tab_)
        self.until(second, b"two")
        self.assertTrue(bytes(second).startswith(tab.RESET))

    def test_what_its_claude_is_doing_reaches_the_tab(self):
        self.start("echo up; sleep 30\n")
        _, drawn = self.window()
        self.until(drawn, b"up")
        here = agent.Agent(self.dir)
        here.socket = self.socket
        for state in ("working", "done"):
            agent.main(["state", state], here)
            self.until(drawn, f"\x1b]7501;state={state}:app=claude-code\x1b\\".encode())

    def test_a_resize_in_the_middle_of_a_write_does_not_stop_it(self):
        tab_ = tab.Tab(out=1)
        tab_.far = mock.Mock()
        tab_.far.stdin.write.side_effect = lambda data: tab_.resize() if data[:1] == b"i" else None  # a signal lands inside it
        done = threading.Thread(target=tab_.typed, args=(b"x",), daemon=True)
        done.start()
        done.join(3)
        self.assertFalse(done.is_alive(), "it waited for itself")

    def test_the_window_sets_the_size(self):
        self.start("sleep 0.5; stty size; sleep 30\n")
        with mock.patch.object(tab.shutil, "get_terminal_size", return_value=os.terminal_size((123, 45))):
            _, drawn = self.window()
            self.until(drawn, b"45 123")


class Shim(Base):
    """`athena report` and `athena msg` as the worker's Claude types them on the runner."""
    def call(self, *argv, stdin=None):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stdin", io.StringIO(stdin or "")):
            code = agent.main(list(argv), agent=self.agent)
        return code, out.getvalue()

    def report(self, *more):
        return self.call("report", "--status", "DONE", "--verify", "make check -> pass", "--decision", "kept it small",
                         "--concern", "CI not run", "--summary", "fixed it", *more)

    def git(self):
        return [argv for argv, _ in self.terminal.calls if argv[0] == "git"]

    def test_a_report_goes_to_the_outbox_whole(self):
        self.agent.touch_reader()
        code, said = self.report()
        self.assertEqual(code, 0)
        self.assertIn("report filed: DONE", said)
        entry = self.agent.outbox(after=0)[0]
        self.assertEqual(entry["kind"], "report")
        self.assertEqual(entry["report"], {"status": "DONE", "verify": "make check -> pass", "decisions": ["kept it small"],
                                           "concerns": ["CI not run"], "summary": "fixed it"})

    def test_while_hq_is_reading_no_commit_is_made(self):
        self.agent.touch_reader()
        self.report()
        self.assertEqual(self.git(), [])

    def test_with_nobody_reading_the_report_also_goes_as_a_commit_on_the_branch(self):
        """The link is down when no one has read the outbox for a while: the report then takes the old way too."""
        self.agent._write("terminal.json", {"cwd": self.dir, "branch": "t/w1"})
        code, said = self.report()
        self.assertEqual(code, 0)
        commit, push = self.git()
        self.assertEqual(commit[:5], ["git", "-C", self.dir, "commit", "--allow-empty"])
        self.assertIn("athena report: DONE", commit)
        body = next(part for part in commit if part.startswith("ATHENA-REPORT "))
        self.assertEqual(json.loads(body[len("ATHENA-REPORT "):])["verify"], "make check -> pass")
        self.assertEqual(push, ["git", "-C", self.dir, "push", "origin", "HEAD:t/w1"])
        self.assertIn("commit", said)
        self.assertEqual(len(self.agent.outbox()), 1, "and it is still in the outbox for when the link is back")

    def test_a_done_without_a_passing_verify_is_refused(self):
        code, said = self.call("report", "--status", "DONE", "--verify", "make check -> fail")
        self.assertEqual(code, 1)
        self.assertIn("not filed", said)
        self.assertEqual(self.agent.outbox(after=0), [])

    def test_an_unknown_status_is_refused(self):
        self.assertEqual(self.call("report", "--status", "FINE", "--verify", "x -> pass")[0], 1)

    def test_a_message_to_hq_goes_to_the_outbox(self):
        code, said = self.call("msg", "NEED:", "which", "database?")
        self.assertEqual(code, 0)
        entry = self.agent.outbox(after=0)[0]
        self.assertEqual((entry["seq"], entry["kind"], entry["text"]), (1, "msg", "NEED: which database?"))

    def test_outbox_says_which_runner_it_is_then_one_json_line_per_entry_and_marks_hq_as_reading(self):
        self.agent.post("msg", {"text": "a"})
        self.agent.post("msg", {"text": "b"})
        self.assertFalse(self.agent.reader_recent())
        code, said = self.call("outbox", "--after", "1")
        lines = [json.loads(line) for line in said.splitlines()]
        self.assertEqual(lines[0], {"runner": self.agent.ident()})
        self.assertEqual([line["text"] for line in lines[1:]], ["b"])
        self.assertTrue(self.agent.reader_recent())

    def test_outbox_also_pastes_what_waited(self):
        """With the window attached nothing else would: the reader's own channel is what comes by."""
        self.terminal.session = True
        self.agent.deliver(1, "held")
        self.terminal.claude(True)
        self.call("outbox")
        self.assertEqual(self.terminal.pasted(), ["held"])

    def test_deliver_reads_its_message_as_json_on_standard_input(self):
        self.terminal.session = True
        self.terminal.claude(True)
        code, said = self.call("deliver", stdin=json.dumps({"seq": 1, "text": "hi", "runner": self.agent.ident()}))
        self.assertEqual(json.loads(said)["ack"], 1)
        self.assertEqual(self.terminal.pasted(), ["hi"])

    def test_the_keeper_passes_on_a_message_that_came_the_old_way(self):
        self.terminal.session = True
        self.terminal.claude(True)
        code, said = self.call("relay", "1", stdin="line one\nline two\n")
        self.assertEqual(code, 0)
        self.assertEqual(self.terminal.pasted(), ["line one\nline two"])
        self.assertTrue(self.agent.deliver(1, "line one\nline two")["dup"])  # and the link's own retry of it is not pasted again

    def test_athena_asking_over_ssh_never_starts_a_terminal(self):
        """Only the session's hook has the session's environment: a Claude started over SSH would not be signed in."""
        code, said = self.call("ensure", "--label", "w1", "--branch", "t/c")
        self.assertEqual(json.loads(said)["terminal"], "none")
        self.assertFalse(self.terminal.starts)


class Hook(Base):
    """What the session's prompt hook runs: the worker started on its task, and the machine held, with nobody else there."""
    GIVEN = {"name": "c", "branch": "t/c", "model": "opus", "effort": "high", "git_name": "Ada", "git_email": "ada@example.com",
             "runner": "refs/athena/runner/" + "a" * 40, "workdir": "refs/athena/workdir/" + "b" * 40}

    def setUp(self):
        super().setUp()
        self.now, self.during = time.time(), lambda: None
        self.agent.sleep = self.nap
        clock = mock.patch.object(agent.time, "time", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def nap(self, seconds):
        self.now += seconds
        self.during()

    def prompt(self, text):
        return self.agent.session({"prompt": text, "cwd": self.dir})

    def launch(self, **more):
        head = json.dumps({**self.GIVEN, "until": self.now + 48 * 3600, **more})
        return self.prompt(f"{agent.HEADER} {head}\n{agent.ALONE}\nFix the thing.\n\nYour goal: it is fixed")

    def test_the_task_goes_to_the_terminals_claude_as_it_is_and_the_line_over_it_to_nobody(self):
        self.assertIn("in its terminal", self.launch())
        self.assertEqual(Path(self.dir, "task.txt").read_text(), "Fix the thing.\n\nYour goal: it is fixed")
        script = Path(self.dir, "start.sh").read_text()
        self.assertIn("claude --permission-mode auto --model opus --effort high --session-id ", script)
        self.assertIn("ATHENA_TERMINAL=1", script, "its own prompts are not taken by the hook")
        asked = [argv for argv, _ in self.terminal.calls]
        self.assertIn(["git", "-C", self.dir, "config", "user.email", "ada@example.com"], asked)
        self.assertTrue(any(argv[:1] == ["python3"] and "setup" in argv for argv in asked), "its work folder is made")

    def test_the_session_is_kept_from_idling_a_stretch_at_a_time_until_it_is_let_go(self):
        self.launch()
        start = self.now
        self.assertTrue(self.agent.awake())
        self.assertLess(self.now - start, 300, "an idle session's VM is paused after five minutes")
        self.assertEqual(sum(argv == ["athena-join"] for argv, _ in self.terminal.calls), 1)
        self.during = self.agent.release
        self.assertFalse(self.agent.awake())

    def test_a_session_with_no_worker_is_left_to_end_its_turn(self):
        self.assertFalse(self.agent.awake())

    def test_its_time_ends_it_with_a_report_where_hq_finds_it_and_nobody_there(self):
        self.launch()
        stretches = 0
        while self.agent.awake():
            stretches += 1
        self.assertAlmostEqual(stretches * agent.AWAKE_EVERY / 3600, 48, delta=0.2)
        self.assertFalse(self.terminal.session)
        pushed = [argv for argv, _ in self.terminal.calls if argv[0] == "git" and "commit" in argv]
        self.assertIn('"status": "BLOCKED"', pushed[0][-1])
        self.assertIn("with no report filed", self.agent.outbox()[-1]["text"])
        self.assertEqual(self.prompt("hello"), "this worker is finished")

    def test_time_up_after_a_report_leaves_that_report_last(self):
        self.agent.post("report", {"report": {"status": "DONE"}})
        self.agent.expire()
        self.assertFalse([argv for argv, _ in self.terminal.calls if "commit" in argv])

    def test_a_terminal_that_is_gone_comes_back_on_its_own_conversation(self):
        self.launch()
        self.terminal.session = False
        self.agent.awake()
        self.assertEqual(len(self.terminal.starts), 2)
        self.assertIn("--resume ", Path(self.dir, "start.sh").read_text())
        self.assertNotIn(agent.GO_ON, Path(self.dir, "start.sh").read_text(), "it was not at work")

    def test_one_cut_off_at_work_is_told_to_go_on(self):
        """Seen in review: resumed with no word, it sat at its prompt with its task half done, and nobody there to say so."""
        self.launch()
        agent.main(["state", "working"], self.agent)
        self.terminal.session = False
        self.agent.awake()
        self.assertRegex(Path(self.dir, "start.sh").read_text(), r"--resume \S+ '" + re.escape(agent.GO_ON) + "'")

    def test_a_later_prompt_is_a_message_for_the_terminal(self):
        self.launch()
        for text, pasted in (("check the empty state", "check the empty state"), (agent.sent(1, "two\nlines"), "two\nlines")):
            self.prompt(text)
            self.assertEqual(self.terminal.pasted()[-1], pasted)
        count, until = len(self.terminal.pasted()), json.loads(Path(self.dir, "worker.json").read_text())["until"]
        self.prompt(agent.WAKE)
        self.launch(again=True, until=1.0)
        self.assertEqual(len(self.terminal.pasted()), count, "a wake is only a wake")
        self.assertEqual(json.loads(Path(self.dir, "worker.json").read_text())["until"], until)

    def test_a_rebuilt_machine_starts_the_worker_again(self):
        self.launch(again=True)
        self.assertEqual(Path(self.dir, "task.txt").read_text(), "Fix the thing.\n\nYour goal: it is fixed")
        self.assertTrue(self.terminal.starts)

    def test_what_goes_wrong_is_said_and_the_sessions_own_claude_still_gets_nothing(self):
        with mock.patch.object(agent.sys, "stdin", io.StringIO('{"prompt": "athena-worker: {bad", "cwd": "/x"}')), \
                mock.patch.object(agent.sys, "stdout", io.StringIO()) as out:
            agent.main(["session"], self.agent)
        said = json.loads(out.getvalue())
        self.assertEqual(said["decision"], "block")
        self.assertIn("could not start its worker", said["reason"])


class Join(unittest.TestCase):
    """The join in setup.sh runs on the runner; the name it gives the node has to be the one this side looks for."""
    NAMING = ['session=${CLAUDE_CODE_REMOTE_SESSION_ID:-$(hostname)}',
              'name="athena-$(printf \'%s\' "${session#*_}" | tr \'A-Z\' \'a-z\' | tr -cd \'a-z0-9-\' | cut -c1-50)"']

    def test_the_runner_names_its_node_as_this_side_expects(self):
        """The test sandbox runs no shell, so the script's two naming lines are pinned here word for word and their steps
        redone in Python: whoever changes one side changes this, and sees the other."""
        script = (Path(cloudlink.__file__).parent / "setup.sh").read_text()
        self.assertEqual([line for line in script.splitlines() if line.startswith(("session=", "name="))], self.NAMING)
        for session in ("cse_01AbCdEfGh2345", "session_01AbCdEfGh2345", "session_01Ab_Cd-Ef.Gh" + "x" * 60):
            tail = session.split("_", 1)[1]                                    # ${session#*_}
            kept = "".join(c for c in tail.lower() if c.isascii() and (c.isalnum() or c == "-"))  # tr A-Z a-z | tr -cd a-z0-9-
            self.assertEqual("athena-" + kept[:50], cloudlink.node_name(session))  # cut -c1-50

    def test_the_token_and_the_key_are_never_on_a_command_line(self):
        script = (Path(cloudlink.__file__).parent / "setup.sh").read_text()
        self.assertNotRegex(script, r'Bearer \$token|--auth-key="?\$key')
        self.assertIn("--auth-key=file:", script)


class CommitsAsTheHuman(Base):
    def test_the_checkout_gets_the_humans_identity_before_claude_starts_and_when_it_already_runs(self):
        for running in (False, True):
            self.terminal.calls.clear()
            self.terminal.session = running
            self.agent.ensure(cwd=self.dir, git_name="Ada Human", git_email="ada@example.com")
            asked = [argv for argv, _ in self.terminal.calls]
            for key, value in (("name", "Ada Human"), ("email", "ada@example.com")):
                self.assertIn(["git", "-C", self.dir, "config", f"user.{key}", value], asked)
            if not running:
                self.assertLess(asked.index(["git", "-C", self.dir, "config", "user.email", "ada@example.com"]),
                                len(asked), "before its Claude is started")
                self.assertEqual(len(self.terminal.starts), 1)


class EnvironmentSetup(unittest.TestCase):
    """The script pasted into the cloud environment: no model is asked to do any of the link's work."""
    def setUp(self):
        self.script = (Path(cloudlink.__file__).parent / "setup.sh").read_text()
        self.home = tempfile.mkdtemp()

    def part(self, mark):
        return self.script.split(f"<<'{mark}'", 1)[1].split("\n", 1)[1].split(f"\n{mark}\n", 1)[0] + "\n"

    def test_every_part_of_it_parses(self):
        for text in (self.script, self.part("JOIN"), self.part("START")):
            done = subprocess.run(["bash", "-n"], input=text, capture_output=True, text=True)
            self.assertEqual((done.returncode, done.stderr), (0, ""))
        compile(self.part("PROMPT"), "athena-prompt", "exec")

    def test_the_hooks_join_the_settings_there_once(self):
        path = Path(self.home) / ".claude" / "settings.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"model": "x", "hooks": {"Stop": [{"hooks": []}]}}))
        for _ in range(2):
            subprocess.run([sys.executable, "-c", self.part("HOOK")], env={**os.environ, "HOME": self.home}, check=True)
        held = json.loads(path.read_text())
        self.assertEqual((held["model"], held["hooks"]["Stop"][0], len(held["hooks"]["Stop"])), ("x", {"hooks": []}, 2))
        hooks = {event: [hook for entry in held["hooks"][event] for hook in entry["hooks"]] for event in ("SessionStart", "UserPromptSubmit")}
        self.assertIn("/usr/local/bin/athena-awake", json.dumps(held["hooks"]["Stop"]))
        self.assertEqual([hook["command"] for hook in hooks["SessionStart"]], ["/usr/local/bin/athena-link-start"])
        self.assertEqual([hook["command"] for hook in hooks["UserPromptSubmit"]], ["/usr/local/bin/athena-prompt"])
        self.assertGreater(held["hooks"]["Stop"][1]["hooks"][0]["timeout"], agent.AWAKE_EVERY + 60)
        self.assertEqual(held["env"]["CLAUDE_CODE_STOP_HOOK_BLOCK_CAP"], "0", "seen live: without it, no word after the ninth")
        self.assertEqual([hook.get("onFailure") for hook in hooks["UserPromptSubmit"]], ["block"], "a task whose hook fails goes to no model")

    def hook(self, prompt, **env):
        """The prompt's hook as the VM runs it, its folder moved into a temp one."""
        code = self.part("PROMPT").replace("/var/lib/athena", self.home).replace("/usr/local/bin/athena", f"{self.home}/athena")
        return subprocess.run([sys.executable, "-c", code], input=json.dumps({"prompt": prompt, "cwd": self.home}), capture_output=True, text=True,
                              env={**os.environ, **env})

    def test_a_session_that_is_no_workers_and_the_workers_own_claude_are_left_alone(self):
        for prompt, env in (("hello", {}), (agent.WORD, {}), ("athena-worker: {}", {"ATHENA_TERMINAL": "1"})):
            done = self.hook(prompt, **env)
            self.assertEqual((done.returncode, done.stdout), (0, ""), prompt)

    def test_it_runs_only_a_program_named_by_its_hash(self):
        for ref in ("refs/heads/main", "refs/athena/runner/../../heads/x", "--upload-pack=x"):
            said = json.loads(self.hook("athena-worker: " + json.dumps({"runner": ref})).stdout)
            self.assertEqual(said["decision"], "block")
        self.assertFalse(os.path.exists(f"{self.home}/agent.py"))

    def test_no_key_and_nothing_of_the_sessions_environment_is_written_down(self):
        self.assertNotIn("export -p", self.script)
        self.assertNotRegex(self.script, r"tskey-|Basic [A-Za-z0-9+/=]{12}")


if __name__ == "__main__":
    unittest.main()
