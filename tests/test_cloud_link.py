"""The tailnet link to a cloud worker's runner (athena/caps/cloudlink): finding its node in what `tailscale status --json`
prints, the SSH command, the two message queues, and the pane's attach, fall back and reconnect. The runner is stood in for by
a function; no tailscale, ssh or network runs."""
import io
import json
import os
import shlex
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import Case

from athena.caps import cloudlink, watch
from athena.kernel import caps

SESSION = "session_01AbCdEfGh2345JkLmNoPq"
NODE = "athena-01abcdefgh2345jklmnopq"


def peer(host=NODE, online=True, ip="100.64.0.7", created="2026-12-31T10:00:00Z", keys=("ssh-ed25519 AAAAkey1",), tags=("tag:athena-cloud",)):
    return {"HostName": host, "DNSName": f"{host}.tail1234.ts.net.", "Online": online, "TailscaleIPs": [ip, "fd7a::7"],
            "Created": created, "sshHostKeys": list(keys), "Tags": list(tags)}


def status(*peers, state="Running"):
    return {"BackendState": state, "Self": {"HostName": "athena-hq", "Online": True}, "Peer": {f"nodekey:{i}": p for i, p in enumerate(peers)}}


class Names(unittest.TestCase):
    def test_a_node_is_named_after_its_session(self):
        self.assertEqual(cloudlink.node_name(SESSION), NODE)
        self.assertEqual(cloudlink.node_name("cse_01AbCdEfGh2345JkLmNoPq"), NODE)

    def test_a_worker_with_no_session_has_no_node(self):
        self.assertIsNone(cloudlink.node_name(None))


class FindNode(unittest.TestCase):
    def test_it_finds_the_runner_among_other_machines(self):
        found = cloudlink.find_node(status(peer(host="laptop", ip="100.64.0.2", tags=()), peer()), NODE)
        self.assertEqual((found["ip"], found["online"], found["host_keys"]), ("100.64.0.7", True, ["ssh-ed25519 AAAAkey1"]))

    def test_a_node_that_is_offline_is_not_the_runner(self):
        self.assertIsNone(cloudlink.find_node(status(peer(online=False)), NODE))

    def test_after_a_wake_the_newest_node_of_that_name_wins(self):
        old, new = peer(ip="100.64.0.7", created="2026-12-31T10:00:00Z"), peer(ip="100.64.0.9", created="2026-12-31T11:00:00Z")
        self.assertEqual(cloudlink.find_node(status(old, new), NODE)["ip"], "100.64.0.9")

    def test_a_machine_that_only_borrows_the_name_is_not_the_runner(self):
        self.assertIsNone(cloudlink.find_node(status(peer(tags=())), NODE))

    def test_no_peers_and_no_status_are_no_node(self):
        self.assertIsNone(cloudlink.find_node(status(), NODE))
        self.assertIsNone(cloudlink.find_node({}, NODE))
        self.assertIsNone(cloudlink.find_node(None, NODE))


class Ssh(unittest.TestCase):
    node = {"name": NODE, "ip": "100.64.0.7", "online": True, "host_keys": ["ssh-ed25519 AAAAkey1", "ssh-rsa AAAAkey2"]}

    def test_known_hosts_holds_the_keys_the_tailnet_vouches_for(self):
        self.assertEqual(cloudlink.known_hosts(self.node), "100.64.0.7 ssh-ed25519 AAAAkey1\n100.64.0.7 ssh-rsa AAAAkey2\n")

    def test_the_command_goes_through_athenas_own_tailscale_and_checks_the_host_key(self):
        argv = cloudlink.ssh_argv(self.node, ["athena", "status"], home=Path("/s"))
        text = " ".join(argv)
        self.assertEqual(argv[0], "ssh")
        self.assertIn("ProxyCommand=tailscale --socket=/s/tailscaled.sock nc %h %p", text)
        self.assertIn("StrictHostKeyChecking=yes", text)
        self.assertIn("UserKnownHostsFile=/s/known_hosts-" + NODE, text)
        self.assertEqual(argv[-2:], ["root@100.64.0.7", "athena status"])
        self.assertNotIn("-tt", argv)

    def test_nothing_of_this_mac_is_forwarded_to_the_runner(self):
        """Whatever ~/.ssh/config says for all hosts: no agent, no port, no X11 goes to a machine the worker's Claude is root on."""
        text = " ".join(cloudlink.ssh_argv(self.node, ["true"], home=Path("/s")))
        self.assertIn("ForwardAgent=no", text)
        self.assertIn("ClearAllForwardings=yes", text)

    def test_a_terminal_is_asked_for_when_it_is_the_pane(self):
        argv = cloudlink.ssh_argv(self.node, ["tmux", "attach", "-t", "athena"], tty=True, home=Path("/s"))
        self.assertIn("-tt", argv)

    def test_words_with_spaces_arrive_as_one_argument(self):
        self.assertEqual(cloudlink.ssh_argv(self.node, ["echo", "a b"], home=Path("/s"))[-1], "echo 'a b'")

    def test_a_folder_with_a_space_in_its_name_still_makes_options_ssh_can_read(self):
        """Seen in review: athena's state folder is under "Application Support", and ssh splits an option's value at a space."""
        home = Path("/Users/someone/Library/Application Support/x")
        argv = cloudlink.ssh_argv(self.node, ["true"], home=home)
        options = dict(option.split("=", 1) for option in argv[argv.index("-o") + 1:-2:2])
        # ssh reads a value as words, double quotes keeping one together; the proxy command goes to a shell
        self.assertEqual(shlex.split(options["ControlPath"]), [f"{home}/cm-%C"])
        self.assertEqual(shlex.split(options["UserKnownHostsFile"]), [f"{home}/known_hosts-{NODE}"])
        self.assertEqual(shlex.split(options["ProxyCommand"]), ["tailscale", f"--socket={home}/tailscaled.sock", "nc", "%h", "%p"])

    def test_the_sockets_live_in_a_short_folder_whatever_the_state_folder_is(self):
        """A Unix socket's path may be about 100 characters, and ssh adds 17 of its own to a control path while it makes one."""
        run = cloudlink.run_dir(Path("/Users/someonewithalongname"), state=Path("/Users/someonewithalongname/Library/Application Support/athena"),
                                create=False)
        self.assertNotRegex(str(run), r"\s")
        self.assertLess(len(f"{run}/cm-{'c' * 40}") + 17, 104)
        other = cloudlink.run_dir(Path("/Users/someonewithalongname"), state=Path("/elsewhere"), create=False)
        self.assertNotEqual(run, other, "two athenas (a scratch one, say) never share a socket")


class Node(unittest.TestCase):
    def test_athenas_own_node_takes_no_connection_from_anyone(self):
        """It only dials out. Without this a userspace Tailscale forwards what reaches the node to the Mac's own loopback."""
        argv = cloudlink.up_argv(Path("/k/secret"))
        self.assertIn("--shields-up", argv)
        self.assertIn("--auth-key=file:/k/secret", argv)
        self.assertIn("--advertise-tags=tag:athena-hq", argv)

    def test_a_node_taken_down_on_purpose_stays_down_until_it_is_brought_up(self):
        """Every use of the link brings athena's node up when it finds it down. One taken down with `cloud-link down` is left
        down, and says how to bring it back, so a drop made on purpose is a drop."""
        home = Path(tempfile.mkdtemp())
        with mock.patch.object(cloudlink, "home", lambda: home), mock.patch.object(cloudlink, "_ts", return_value=(0, "")), \
                mock.patch.object(cloudlink.os, "kill"), mock.patch.object(cloudlink, "up") as up:
            cloudlink.down()
            with self.assertRaisesRegex(cloudlink.LinkError, "taken down.*athena cloud-link up"):
                cloudlink.node_of({"name": "w1", "cloud_session": SESSION})
            self.assertEqual(up.call_count, 0)
            cloudlink.rise()
            up.return_value = status(peer())
            with mock.patch.object(cloudlink, "run_dir", lambda: home):
                self.assertEqual(cloudlink.node_of({"name": "w1", "cloud_session": SESSION})["ip"], "100.64.0.7")
            self.assertEqual(up.call_count, 2)

    def test_a_daemon_that_does_not_answer_is_not_started_a_second_time(self):
        """Seen coming: this Mac asleep or its daemon stopped, a caller that takes silence for absence would start another."""
        home = Path(tempfile.mkdtemp())
        (home / "tailscaled.pid").write_text(str(os.getpid()))  # a process that is alive
        with mock.patch.object(cloudlink, "home", lambda: home), mock.patch.object(cloudlink, "status", return_value=None), \
                mock.patch.object(cloudlink.subprocess, "Popen") as popen, mock.patch.object(cloudlink.store, "locked", mock.MagicMock()):
            with self.assertRaisesRegex(cloudlink.LinkError, "not answering"):
                cloudlink.up()
        self.assertEqual(popen.call_count, 0)

    def test_down_stops_the_daemon_it_started(self):
        home = Path(tempfile.mkdtemp())
        (home / "tailscaled.pid").write_text("4242")
        with mock.patch.object(cloudlink, "home", lambda: home), mock.patch.object(cloudlink, "_ts", return_value=(0, "")), \
                mock.patch.object(cloudlink.os, "kill") as kill:
            self.assertTrue(cloudlink.down())
        kill.assert_called_once_with(4242, signal.SIGTERM)
        self.assertFalse((home / "tailscaled.pid").exists())


class Runner:
    """The runner's agent, answering the commands a Link sends it. `down` makes every call fail, as a lost connection does."""
    def __init__(self):
        self.down, self.cursor, self.pasted, self.entries, self.calls, self.at_prompt = False, 0, [], [], [], True
        self.ident = "aaaaaaaaaaaa"

    def rebuild(self):
        """The VM was reclaimed: a new one, with none of the old one's files."""
        self.ident, self.cursor, self.pasted, self.entries = "bbbbbbbbbbbb", 0, [], []

    def __call__(self, argv, input=None, timeout=None):
        self.calls.append(list(argv))
        if self.down:
            return 255, "ssh: connect to host 100.64.0.7: Connection timed out"
        if argv[0] == "deliver":
            message = json.loads(input)
            if message.get("runner") not in (None, self.ident):
                return 0, json.dumps({"ack": None, "stale": True, "runner": self.ident})
            dup = message["seq"] <= self.cursor
            if not dup:
                self.cursor = message["seq"]
                self.pasted.append(message["text"])
            return 0, json.dumps({"ack": message["seq"], "dup": dup, "pasted": not dup and self.at_prompt, "runner": self.ident})
        if argv[0] == "outbox":
            after = int(argv[argv.index("--after") + 1])
            return 0, json.dumps({"runner": self.ident}) + "\n" + "".join(json.dumps(e) + "\n" for e in self.entries if e["seq"] > after)
        return 0, "{}"


class LinkCase(unittest.TestCase):
    def setUp(self):
        self.runner, self.fallbacks, self.to_hq, self.reports = Runner(), [], [], []
        self.state = Path(tempfile.mkdtemp()) / "link.json"
        self.link = self.make()

    def make(self):
        return cloudlink.Link("w1", {"name": "w1", "cloud_session": SESSION}, remote=self.runner, state_path=self.state,
                              fallback=lambda text: self.fallbacks.append(text) or "sent",
                              to_hq=self.to_hq.append, on_report=lambda report, summary: self.reports.append((report, summary)))


class Send(LinkCase):
    def test_a_message_reaches_the_runner_and_is_acknowledged(self):
        out = self.link.send("hello")
        self.assertEqual((out["seq"], out["path"], out["pasted"]), (1, "tailnet", True))
        self.assertEqual(self.runner.pasted, ["hello"])
        self.assertEqual(self.link.pending(), [])
        self.assertEqual(self.fallbacks, [])

    def test_numbers_go_up_and_outlive_the_process(self):
        self.link.send("a")
        self.assertEqual(self.make().send("b")["seq"], 2)

    def test_with_the_link_down_it_is_queued_and_goes_the_old_way_once(self):
        self.runner.down = True
        out = self.link.send("hello")
        self.assertEqual(out["path"], "fallback")
        self.assertEqual([m["text"] for m in self.link.pending()], ["hello"])
        self.assertEqual(len(self.fallbacks), 1)
        self.assertIn("hello", self.fallbacks[0])
        self.assertIn("#1", self.fallbacks[0])

    def test_when_the_link_returns_the_queue_goes_out_in_order_and_nothing_twice(self):
        self.runner.down = True
        self.link.send("one")
        self.link.send("two")
        self.runner.down = False
        self.runner.cursor = 1  # the old way got "one" there while the link was down
        self.runner.pasted.append("one")
        self.assertEqual(sorted(self.link.flush()), [1, 2])
        self.assertEqual(self.runner.pasted, ["one", "two"])
        self.assertEqual(self.link.pending(), [])

    def test_a_flush_stops_at_the_first_failure_and_keeps_the_order(self):
        self.runner.down = True
        self.link.send("one")
        self.link.send("two")
        self.assertEqual(self.link.flush(), {})
        self.assertEqual([m["seq"] for m in self.link.pending()], [1, 2])

    def test_one_the_runner_took_but_holds_for_the_prompt_says_so(self):
        self.runner.at_prompt = False
        out = self.link.send("hello")
        self.assertEqual((out["path"], out["pasted"]), ("tailnet", False))
        self.assertEqual(self.link.pending(), [], "the runner has it and will paste it: it is not sent again")

    def test_an_answer_that_is_only_blank_lines_is_a_failure_not_a_crash(self):
        self.link.remote = lambda argv, input=None, timeout=None: (255, "\n")
        self.assertEqual(self.link.send("hello")["path"], "fallback")

    def test_a_send_first_empties_what_was_queued_before_it(self):
        self.runner.down = True
        self.link.send("one")
        self.runner.down = False
        self.link.send("two")
        self.assertEqual(self.runner.pasted, ["one", "two"])


class Receive(LinkCase):
    def test_a_message_from_the_worker_goes_to_hq_once(self):
        self.runner.entries = [{"seq": 1, "kind": "msg", "text": "NEED: which database?", "ts": 1.0}]
        self.assertEqual(len(self.link.receive()), 1)
        self.assertEqual(self.link.receive(), [])
        self.assertEqual(len(self.to_hq), 1)
        self.assertIn("w1", self.to_hq[0])
        self.assertIn("NEED: which database?", self.to_hq[0])

    def test_a_report_is_recorded_and_hq_is_told(self):
        report = {"status": "DONE", "verify": "make check -> pass", "decisions": [], "concerns": ["slow"], "summary": "fixed it"}
        self.runner.entries = [{"seq": 1, "kind": "report", "report": report, "ts": 1.0}]
        self.link.receive()
        self.assertEqual(self.reports, [(report, "fixed it")])
        self.assertIn("DONE", self.to_hq[0])

    def test_the_place_is_kept_across_a_drop_so_nothing_is_missed_or_repeated(self):
        self.runner.entries = [{"seq": 1, "kind": "msg", "text": "a", "ts": 1.0}]
        self.link.receive()
        self.runner.down = True
        self.runner.entries += [{"seq": 2, "kind": "msg", "text": "b", "ts": 2.0}, {"seq": 3, "kind": "msg", "text": "c", "ts": 3.0}]
        self.assertEqual(self.link.receive(), [])
        self.runner.down = False
        again = self.make()  # a new process, as after the pane was closed and opened
        self.assertEqual([e["seq"] for e in again.receive()], [2, 3])
        self.assertEqual([text.split(": ", 1)[1] for text in self.to_hq], ["a", "b", "c"])

    def test_a_report_this_side_already_has_is_not_announced_again(self):
        """Filed while the link was down, a report came as a commit on the branch first; its copy in the outbox comes later."""
        self.link.on_report = lambda report, summary: False
        self.runner.entries = [{"seq": 1, "kind": "report", "report": {"status": "DONE", "verify": "x -> pass"}, "ts": 1.0}]
        self.link.receive()
        self.assertEqual(self.to_hq, [])

    def test_what_the_runner_wrote_reaches_hq_without_its_control_characters(self):
        self.runner.entries = [{"seq": 1, "kind": "msg", "text": "hello\x1b]52;c;ZXZpbA==\x07 there\x1b[2J", "ts": 1.0}]
        self.link.receive()
        self.assertNotRegex(self.to_hq[0], r"[\x00-\x08\x0b-\x1f\x7f]")
        self.assertIn("hello", self.to_hq[0])

    def test_a_timing_probe_is_taken_and_tells_no_one(self):
        self.runner.entries = [{"seq": 1, "kind": "probe", "text": "latency probe 0", "ts": 1.0}]
        self.assertEqual(len(self.link.receive()), 1)
        self.assertEqual(self.to_hq, [])

    def test_lines_that_are_not_entries_are_skipped(self):
        self.assertEqual(self.link.take_lines("Warning: something\n" + json.dumps({"seq": 1, "kind": "msg", "text": "a"}) + "\n\n{bad"), 1)


class Rebuilt(LinkCase):
    """A VM that was reclaimed and rebuilt has lost its numbers, and this side's run ahead of it. Seen in review: its first
    messages out were skipped as already read, and a message in waited for numbers that would never come."""
    def setUp(self):
        super().setUp()
        self.link.send("one")
        self.link.send("two")
        self.runner.entries = [{"seq": 1, "kind": "msg", "text": "a", "ts": 1.0}, {"seq": 2, "kind": "msg", "text": "b", "ts": 2.0}]
        self.link.receive()
        self.to_hq.clear()
        self.runner.rebuild()

    def test_what_the_new_runner_posts_is_read_from_its_first_entry(self):
        self.runner.entries = [{"seq": 1, "kind": "msg", "text": "after the rebuild", "ts": 3.0}]
        self.assertEqual([e["text"] for e in self.link.receive()], ["after the rebuild"])

    def test_a_message_for_it_is_numbered_from_one_again_and_pasted(self):
        out = self.link.send("three")
        self.assertEqual((out["seq"], out["path"]), (1, "tailnet"))
        self.assertEqual(self.runner.pasted, ["three"])
        self.assertEqual(self.link.pending(), [])

    def test_hq_is_told_once_that_the_runner_was_rebuilt(self):
        self.link.receive()
        self.link.send("three")
        self.link.receive()
        told = [line for line in self.to_hq if "rebuilt" in line]
        self.assertEqual(len(told), 1, self.to_hq)

    def test_the_task_and_the_agent_are_copied_to_it_again(self):
        with self.link._state() as state:
            state.update(task_sent=1.0, agent=["digest", "100.64.0.7"])
        self.link.receive()
        state = self.link.read()
        self.assertEqual((state.get("task_sent"), state.get("agent")), (None, None))


class Wake(LinkCase):
    """A runner that stays off the tailnet was paused: its keeper stopped holding. Nobody has to notice: the session is woken."""
    def test_a_runner_missing_for_a_moment_is_only_waited_for(self):
        self.link.missing("not on the tailnet yet", now=1000)
        self.link.missing("not on the tailnet yet", now=1000 + cloudlink.WAKE_AFTER - 1)
        self.assertEqual((self.fallbacks, self.to_hq), ([], []))

    def test_one_missing_past_the_threshold_is_woken_through_its_session_and_hq_is_told_once(self):
        self.link.missing("not on the tailnet yet", now=1000)
        self.link.missing("not on the tailnet yet", now=1000 + cloudlink.WAKE_AFTER)
        self.link.missing("not on the tailnet yet", now=1000 + cloudlink.WAKE_AFTER + 30)
        self.assertEqual(len(self.fallbacks), 1)
        self.assertIn("athena-join", self.fallbacks[0])
        self.assertNotIn("athena send #", self.fallbacks[0], "a wake is no message for the worker's terminal")
        self.assertEqual(len(self.to_hq), 1)
        self.assertIn("w1", self.to_hq[0])
        self.assertIn("woke", self.to_hq[0])

    def test_it_is_woken_again_if_it_stays_away_each_time_after_a_longer_wait(self):
        first, (a, b, c) = cloudlink.WAKE_AFTER, cloudlink.WAKE_BACKOFF
        for at in (0, first, first + a - 1, first + a, first + a + b - 1, first + a + b, first + a + b + c):
            self.link.missing("gone", now=1000 + at)
        self.assertEqual(len(self.fallbacks), 4, "at the threshold, then after each wait in turn: no sooner")
        self.assertLess(a, b)
        self.assertLess(b, c)

    def test_after_the_last_wait_it_stops_waking_and_says_so_once(self):
        """Seen in review: a join that keeps failing (an expired key, a session that is gone) was a paid turn and a line to HQ
        every five minutes, for ever."""
        first, waits = cloudlink.WAKE_AFTER, cloudlink.WAKE_BACKOFF
        at, times = first, [0, first]
        for wait in waits:
            at += wait
            times.append(at)
        times += [at + waits[-1], at + 10 * waits[-1], at + 100 * waits[-1]]
        for when in times:
            self.link.missing("no token came back", now=1000 + when)
        self.assertEqual(len(self.fallbacks), len(waits) + 1, "no wake after the last one")
        stopped = [line for line in self.to_hq if "stopped waking" in line]
        self.assertEqual(len(stopped), 1, self.to_hq)
        self.assertIn("no token came back", stopped[0])
        self.assertEqual(len(self.to_hq), len(waits) + 2, "one line a wake, one for stopping, none after")

    def test_a_runner_that_came_back_is_woken_afresh_the_next_time(self):
        first, waits = cloudlink.WAKE_AFTER, cloudlink.WAKE_BACKOFF
        for when in (0, first, first + sum(waits) + waits[-1]):
            self.link.missing("gone", now=1000 + when)
        self.link.found()
        self.fallbacks.clear()
        self.link.missing("gone", now=90000)
        self.link.missing("gone", now=90000 + first)
        self.assertEqual(len(self.fallbacks), 1)

    def test_once_it_is_back_the_count_starts_over(self):
        self.link.missing("gone", now=1000)
        self.link.found()
        self.link.missing("gone", now=1000 + cloudlink.WAKE_AFTER + 1)
        self.assertEqual(self.fallbacks, [])

    def test_a_wake_that_cannot_be_sent_is_not_fatal(self):
        self.link.fallback = mock.Mock(side_effect=RuntimeError("claude is not signed in"))
        self.link.missing("gone", now=1000)
        self.link.missing("gone", now=1000 + cloudlink.WAKE_AFTER)
        self.assertIn("could not be woken", self.to_hq[0])


class Tick(unittest.TestCase):
    """The watch's own look must never stall the watch: this Mac offline is no reason to wait a minute per worker."""
    def test_with_athenas_node_down_it_tries_to_bring_it_up_once_in_a_while_not_every_time(self):
        cloudlink._tried.clear()
        with mock.patch.object(cloudlink, "home", lambda: Path(tempfile.mkdtemp())), mock.patch.object(cloudlink, "status", return_value=None), \
                mock.patch.object(cloudlink, "up", side_effect=cloudlink.LinkError("offline")) as up:
            cloudlink.tend({"name": "w1", "cloud_session": SESSION}, now=1000)
            cloudlink.tend({"name": "w2", "cloud_session": SESSION}, now=1001)
            cloudlink.tend({"name": "w1", "cloud_session": SESSION}, now=1000 + cloudlink.UP_RETRY + 1)
        self.assertEqual(up.call_count, 2)


class WatchRound(Case):
    """The watch runs every loaded capability's `tick` each round. cloudlink's helper is `tend`, not `tick`, so a round with no
    linked worker never tries to bring athena's tailnet node up."""
    def test_a_watch_round_with_no_linked_worker_does_not_bring_the_tailnet_up(self):
        cloudlink._tried.clear()
        with mock.patch.object(cloudlink, "home", lambda: self.tmp / "link"), \
                mock.patch.object(cloudlink, "status", return_value=None), \
                mock.patch.object(cloudlink, "up") as up:
            watch.step(caps.CTX, {}, 0, watch.Dedupe(None))
        self.assertEqual(up.call_count, 0)


class Forget(LinkCase):
    def test_a_new_worker_of_the_same_name_starts_from_nothing(self):
        """Seen in review: the place in the old worker's outbox and its queue outlived it, so a new one's first words were skipped."""
        self.runner.entries = [{"seq": 1, "kind": "msg", "text": "a", "ts": 1.0}]
        self.link.receive()
        self.runner.down = True
        self.link.send("for the old worker")
        self.link.forget()
        fresh = self.make().read()
        self.assertEqual((fresh["in_cursor"], fresh["out_seq"], fresh["queue"]), (0, 0, []))


class Leave(unittest.TestCase):
    def test_it_lets_the_keeper_go_and_logs_the_runner_out(self):
        asked = []

        def run_on(worker, command, input=None, timeout=None, node=None):
            asked.append(command)
            return 0, ""
        with mock.patch.object(cloudlink, "run_on", run_on):
            self.assertEqual(cloudlink.leave("w1", {"name": "w1", "cloud_session": SESSION}), "left the tailnet")
        script = asked[0][-1]
        self.assertIn("agent.py release", script)
        self.assertIn("tailscale --socket=/run/athena/tailscaled.sock logout", script)


class Words(LinkCase):
    def test_up_says_tailnet(self):
        self.link.send("x")
        self.assertIn("tailnet", self.link.words())
        self.assertNotIn("down", self.link.words())

    def test_down_says_which_way_messages_go_meanwhile(self):
        self.runner.down = True
        self.link.send("x")
        words = self.link.words()
        self.assertIn("down", words)
        self.assertIn("1 queued", words)
        self.assertIn("claude -p --cloud", words)


class Pane(unittest.TestCase):
    """What the worker's window does: the live terminal; when that stops, the status view and a retry; then the terminal again."""
    def serve(self, attaches, keys=(), ensure=None):
        out, calls = io.StringIO(), []
        attaches, keys = iter(attaches), iter(keys)

        def attach():
            calls.append("attach")
            return next(attaches)

        def key_within(timeout):
            calls.append(f"wait {timeout}")
            return next(keys, None)

        code = cloudlink.serve_pane("w1", attach=attach, ensure=ensure or (lambda: None), key_within=key_within, out=out,
                                    view=lambda said: f"STATUS VIEW [{said}]", live=lambda: True, opener=lambda: "opened")
        return code, out.getvalue(), calls

    def test_it_attaches_first(self):
        _, _, calls = self.serve([0], keys=["q"])
        self.assertEqual(calls[0], "attach")

    def test_a_lost_stream_says_so_shows_the_status_view_and_reconnects(self):
        _, text, calls = self.serve([255, 0], keys=[None, "q"])
        self.assertIn("stream stopped", text)
        self.assertIn("STATUS VIEW", text)
        self.assertEqual(calls.count("attach"), 2)
        self.assertEqual(calls[1], f"wait {cloudlink.RETRY}")

    def test_a_detach_waits_for_a_key_and_any_key_goes_back_in(self):
        _, text, calls = self.serve([0, 0], keys=[None, "x", "q"])
        self.assertIn("detached", text)
        self.assertEqual(calls.count("attach"), 2)

    def test_q_quits_and_enter_opens_the_browser(self):
        code, text, calls = self.serve([0], keys=["\r", "q"])
        self.assertEqual(code, 0)
        self.assertIn("opened", text)
        self.assertEqual(calls.count("attach"), 1)

    def test_a_runner_that_is_not_there_yet_is_waited_for(self):
        tries = iter([cloudlink.LinkError("its runner is not on the tailnet yet"), None])

        def ensure():
            failed = next(tries)
            if failed:
                raise failed
        _, text, calls = self.serve([0], keys=[None, "q"], ensure=ensure)
        self.assertIn("not on the tailnet yet", text)
        self.assertEqual(calls.count("attach"), 1)

    def test_a_retired_worker_ends_the_pane(self):
        out = io.StringIO()
        code = cloudlink.serve_pane("w1", attach=lambda: 255, ensure=lambda: None, key_within=lambda t: None, out=out,
                                    view=lambda said: "gone", live=lambda: False, opener=lambda: "")
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
