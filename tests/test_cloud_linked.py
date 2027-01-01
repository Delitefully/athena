"""A linked cloud worker (`athena spawn --cloud --environment <the link environment>`): how its launch, its messages, its status
and its retire differ from a cloud worker without the tailnet link. Claude and the runner are stood in for."""
import argparse
import io
import json
import time
from unittest import mock

from harness import HUMAN, git
from test_cloud import BRANCH, GOAL, NAME, URL, Cloud

from athena.cli import UserError
from athena.caps import cloud, cloudlink, retire, spawn, status
from athena.caps.cloudlink import agent
from athena.kernel import caps, gitops, ledger, store

HOSTED = "env_01AbCdEf"


class Linked(Cloud):
    def setUp(self):
        super().setUp()
        fake = self.stubs / "fake-claude"
        fake.write_text(fake.read_text().replace(
            'for a in "$@"', '[ -f .claude/settings.local.json ] && echo "settings $(cat .claude/settings.local.json)" >> "$CLOUD_LOG"\n'
                             'for a in "$@"', 1))
        self.write_config(rex={"cloud_link_environment": HOSTED})

    def first_message(self) -> str:
        said = self.said()
        return said.split("arg --cloud\narg ", 1)[1].split("\narg --permission-mode", 1)[0]


class Environment(Linked):
    def test_an_anthropic_hosted_environment_is_picked_by_the_launch_folders_settings(self):
        """`claude --cloud --environment` takes only self-hosted ids; a hosted one is the folder's remote.defaultEnvironmentId."""
        self.write_config(rex={"cloud_link_environment": None})
        out = self.launch(environment=HOSTED)
        self.assertIn('settings {"remote": {"defaultEnvironmentId": "%s"}}' % HOSTED, self.said())
        self.assertNotIn("arg --environment", self.said())
        self.assertEqual(out["environment"], HOSTED)
        self.assertNotIn("link", ledger.get(NAME))

    def test_a_self_hosted_environment_still_goes_by_flag(self):
        self.launch(environment="ccpool_01AbCdEf")
        self.assertIn("arg --environment\narg ccpool_01AbCdEf", self.said())
        self.assertNotIn("settings ", self.said())

    def test_the_folder_the_settings_were_written_in_does_not_outlive_the_launch(self):
        self.launch(environment=HOSTED)
        self.assertEqual(gitops.git(self.repo_path, "worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertEqual(gitops.git(self.repo_path, "status", "--porcelain"), "", "and nothing was written in the repository itself")


class Launch(Linked):
    def test_the_prompt_is_the_task_under_one_line_and_says_nothing_of_the_link(self):
        out = self.launch(environment=HOSTED, effort="xhigh")
        self.assertEqual((out["link"], ledger.get(NAME)["link"]), ("tailnet", "tailnet"))
        head, _, rest = self.first_message().partition("\n")
        alone, _, task = rest.partition("\n")
        self.assertEqual(alone, agent.ALONE, "what stops a model that does read it")
        given = json.loads(head[len(agent.HEADER):])
        self.assertEqual({key: given[key] for key in ("name", "branch", "model", "effort", "git_name", "git_email")},
                         {"name": NAME, "branch": BRANCH, "model": "opus", "effort": "xhigh", "git_name": HUMAN["name"], "git_email": HUMAN["email"]})
        self.assertAlmostEqual(given["until"], time.time() + 48 * 3600, delta=60)
        for words in ("Fix the thing", GOAL, f"git push origin HEAD:{BRANCH}", "athena report --status", "athena msg", "Keep every work item"):
            self.assertIn(words, task)
        for words in ("tailnet", "tailscale", "athena-join", "athena-hold", "keeper", "SSH", "ssh", "credential", "keep this machine", "workdir.py setup"):
            self.assertNotIn(words, task)

    def test_a_wake_is_the_same_prompt_again(self):
        self.launch(environment=HOSTED)
        first, again = self.first_message(), cloudlink.wake_text(NAME)
        self.assertEqual(json.loads(again.partition("\n")[0][len(agent.HEADER):]), {**json.loads(first.partition("\n")[0][len(agent.HEADER):]), "again": True})
        self.assertEqual(again.partition("\n")[2], first.partition("\n")[2])
        cloudlink.prompt_file(NAME).unlink()
        self.assertEqual(cloudlink.wake_text(NAME), agent.WAKE)

    def test_past_its_time_it_is_retired_and_hq_is_told_once(self):
        self.launch(environment=HOSTED)
        self.write_config(rex={"cloud_link_environment": HOSTED, "cloud_expiry_hours": 2})
        told, now = [], time.time()
        with mock.patch.object(cloudlink, "tell_hq", told.append), mock.patch.object(cloudlink, "tend"), \
                mock.patch.object(cloudlink, "leave", return_value="left the tailnet"), mock.patch.object(cloud, "look"), \
                mock.patch.object(cloudlink, "run_on", return_value=(255, "no runner")):
            cloud.tick(caps.CTX, now + 3600)
            self.assertEqual((ledger.get(NAME)["state"], told), ("live", []))
            cloud.tick(caps.CTX, now + 2 * 3600 + 120)
            cloud.tick(caps.CTX, now + 2 * 3600 + 240)
        self.assertEqual(ledger.get(NAME)["state"], "retired")
        self.assertEqual(len(told), 1)
        self.assertIn("was up for 2 h and was retired", told[0])

    def test_an_unlinked_worker_has_no_such_time(self):
        self.launch(environment="env_01Other")
        self.assertFalse(cloudlink.expired(ledger.get(NAME), time.time() + 1e9))

    def test_a_cloud_worker_is_linked_unless_another_environment_is_named(self):
        self.launch()
        self.assertEqual((ledger.get(NAME)["link"], ledger.get(NAME)["environment"]), ("tailnet", HOSTED))

    def test_what_the_runner_fetches_is_on_origin_and_no_branch(self):
        self.launch(environment=HOSTED)
        given = json.loads(self.first_message().partition("\n")[0][len(agent.HEADER):])
        self.assertEqual(git(self.origin, "cat-file", "blob", given["runner"]), cloudlink.AGENT_SOURCE.read_text().rstrip())
        self.assertEqual(git(self.origin, "cat-file", "-t", given["workdir"]), "blob")
        self.assertEqual(git(self.origin, "for-each-ref", "--format=%(refname)", "refs/heads").splitlines(), ["refs/heads/main", f"refs/heads/{BRANCH}"])

    def test_a_name_used_before_starts_with_a_clean_link(self):
        self.launch(environment=HOSTED)
        with cloudlink.link_for(NAME)._state() as state:
            state.update(in_cursor=9, out_seq=4, queue=[{"seq": 4, "text": "old", "ts": 1.0}])
        with mock.patch.object(cloudlink, "leave", return_value="left the tailnet"), \
                mock.patch.object(cloudlink, "run_on", return_value=(255, "no runner")):
            retire.retire(caps.CTX, NAME)
        self.launch(environment=HOSTED)
        fresh = cloudlink.link_for(NAME).read()
        self.assertEqual((fresh["in_cursor"], fresh["out_seq"], fresh["queue"]), (0, 0, []))

    def test_another_environment_makes_an_ordinary_cloud_worker(self):
        self.launch(environment="env_01Other")
        self.assertNotIn("link", ledger.get(NAME))
        self.assertIn("Fix the thing", self.first_message())


class Model(Linked):
    def test_the_runners_claude_gets_the_workers_model_and_effort_and_the_session_a_small_one(self):
        self.launch(environment=HOSTED, effort="max")
        self.assertIn("arg --model\narg haiku\narg --effort\narg low\n", self.said())
        self.assertIn(f"arg --\narg {agent.WORD}\n", self.said(), "all it is ever asked")
        asked = []
        worker = {**ledger.get(NAME), "name": NAME}
        link = cloudlink.Link(NAME, worker, remote=lambda argv, input=None, timeout=None: asked.append(argv) or (0, json.dumps({"runner": "r"})))
        with mock.patch.object(cloudlink, "node_of", return_value={"name": "n", "ip": "100.64.0.9"}), \
                mock.patch.object(cloudlink, "run_on", return_value=(0, "")):
            cloudlink.ensure(NAME, worker, link)
        told = next(argv for argv in asked if argv[0] == "ensure")
        self.assertEqual((told[told.index("--model") + 1], told[told.index("--effort") + 1]), ("opus", "max"))


class Messages(Linked):
    def setUp(self):
        super().setUp()
        self.launch(environment=HOSTED)
        self.log.write_text("")
        self.worker = {**ledger.get(NAME), "name": NAME}

    def runner(self, code=0):
        def run_on(worker, command, input=None, timeout=None, node=None):
            if code:
                return code, "ssh: connection timed out"
            return 0, json.dumps({"ack": json.loads(input)["seq"], "dup": False, "pasted": True}) if "deliver" in command else ""
        return mock.patch.object(cloudlink, "run_on", run_on)

    def test_send_goes_into_the_terminal_over_the_link(self):
        with self.runner():
            said = cloud.send(self.worker, "rebase on main, please")
        self.assertEqual(said, "sent")
        self.assertEqual(self.said(), "", "nothing went through `claude -p --cloud`")

    def test_a_broadcast_counts_a_linked_worker_as_sent(self):
        """Seen in review: `send --all` took only the bare word "sent" for success."""
        from athena.caps import send
        with self.runner():
            outcomes = send.broadcast(caps.CTX.backend, "a new rule")
        self.assertTrue(send.all_sent(outcomes), outcomes)
        with self.runner(code=255):
            outcomes = send.broadcast(caps.CTX.backend, "another")
        self.assertTrue(send.all_sent(outcomes), "it went the session's way: that is sent too")
        self.assertIn("claude -p --cloud", outcomes[NAME])

    def test_with_the_link_down_it_goes_the_old_way_and_stays_queued(self):
        with self.runner(code=255):
            said = cloud.send(self.worker, "rebase on main, please")
        self.assertIn("queued", said)
        self.assertTrue(said.startswith("sent"))
        self.assertIn("arg --\narg athena send #1\n", self.said())
        self.assertIn("rebase on main, please", self.said())
        self.assertEqual(len(cloudlink.link_for(NAME).pending()), 1)

    def test_status_says_which_way_messages_go(self):
        with self.runner(code=255):
            cloud.send(self.worker, "x")
        row = status.collect([NAME])[0]
        text = "\n".join(status._detail(row))
        self.assertIn("link: tailnet, down", text)
        self.assertIn("claude -p --cloud", text)

    def test_the_pane_shows_the_link(self):
        with self.runner():
            cloud.send(self.worker, "x")
        self.assertIn("link     tailnet, up", cloud.pane_text(NAME))

    REPORT = {"status": "DONE", "verify": "make check -> pass", "decisions": [], "concerns": []}

    def test_a_report_over_the_link_stands_at_the_commit_it_was_filed_on(self):
        with mock.patch.object(cloud, "_open_pr", return_value=URL):
            cloudlink.record_report(NAME, self.worker, self.REPORT, "fixed it")
            seen = cloud.look(NAME, self.worker)
        self.assertEqual((seen["state"], seen["report"]["status"], seen["report"]["pr"]), ("done", "DONE", URL))
        self.assertEqual(seen["report"]["head"], gitops.git(self.origin, "rev-parse", f"refs/heads/{BRANCH}"))

    def test_a_push_after_it_means_the_worker_works_again(self):
        """As for a report commit: a DONE at a head the branch has left is not a DONE."""
        with mock.patch.object(cloud, "_open_pr", return_value=URL):
            cloudlink.record_report(NAME, self.worker, self.REPORT, "fixed it")
            cloud.look(NAME, self.worker)
            self.push_commits(["-m", "more work"])
            seen = cloud.look(NAME, self.worker)
        self.assertEqual((seen["state"], seen["report"]), ("working", None))
        self.assertEqual(seen["last_report"]["status"], "DONE")

    def test_a_report_that_arrived_while_the_branch_could_not_be_read_is_not_flipped_back(self):
        """Seen in review: with no head on record, the next look took any tip for "moved on" and a DONE read as working."""
        real = gitops.git

        def git(repo, *argv, **kw):
            if argv and argv[0] == "ls-remote":
                raise gitops.GitError("offline")
            return real(repo, *argv, **kw)
        with mock.patch.object(cloud, "_open_pr", return_value=URL):
            with mock.patch.object(gitops, "git", git):
                cloudlink.record_report(NAME, self.worker, self.REPORT, "fixed it")
            seen = cloud.look(NAME, self.worker)
            self.assertEqual((seen["state"], seen["report"]["head"]), ("done", gitops.git(self.origin, "rev-parse", f"refs/heads/{BRANCH}")))
            self.push_commits(["-m", "more work"])
            self.assertEqual(cloud.look(NAME, self.worker)["state"], "working")

    def test_a_report_takes_the_last_tip_this_side_saw_when_the_branch_cannot_be_read(self):
        real = gitops.git
        cloud.look(NAME, self.worker)
        tip = gitops.git(self.origin, "rev-parse", f"refs/heads/{BRANCH}")

        def git(repo, *argv, **kw):
            if argv and argv[0] == "ls-remote":
                raise gitops.GitError("offline")
            return real(repo, *argv, **kw)
        with mock.patch.object(cloud, "_open_pr", return_value=URL), mock.patch.object(gitops, "git", git):
            cloudlink.record_report(NAME, self.worker, self.REPORT, "fixed it")
        self.assertEqual(store.read_dict(store.path("workers", f"{NAME}.json"))["report"]["head"], tip)

    def test_what_it_waits_on_is_recorded_as_a_local_workers_is(self):
        blocked = {"status": "BLOCKED", "verify": "", "decisions": [], "concerns": []}
        with mock.patch.object(cloud, "_open_pr", return_value=None):
            self.assertIsNot(cloudlink.record_report(NAME, self.worker, blocked, "stuck"), False)
            self.assertNotIn("waiting", store.read_dict(store.path("workers", f"{NAME}.json"))["report"])
            waits = {**blocked, "waiting": "hq-ask #3\x1b[2J"}
            self.assertIsNot(cloudlink.record_report(NAME, self.worker, waits, "stuck"), False, "another report than the one that asks")
            self.assertIs(cloudlink.record_report(NAME, self.worker, waits, "stuck"), False)
        self.assertEqual((store.read_dict(store.path("workers", f"{NAME}.json"))["state"], store.read_dict(store.path("workers", f"{NAME}.json"))["report"]["waiting"]), ("blocked", "hq-ask #3"))

    def test_the_same_report_twice_is_recorded_once(self):
        with mock.patch.object(cloud, "_open_pr", return_value=URL):
            self.assertIsNot(cloudlink.record_report(NAME, self.worker, self.REPORT, "fixed it"), False)
            self.assertIs(cloudlink.record_report(NAME, self.worker, self.REPORT, "fixed it"), False)

    def test_what_the_runner_wrote_is_stored_without_control_characters(self):
        report = {**self.REPORT, "concerns": ["slow\x1b]0;evil\x07"], "decisions": ["a\x1b[31mred"]}
        with mock.patch.object(cloud, "_open_pr", return_value=URL):
            cloudlink.record_report(NAME, self.worker, report, "fixed\x1b[2J it")
        seen = store.read_dict(store.path("workers", f"{NAME}.json"))
        self.assertNotRegex(json.dumps(seen, ensure_ascii=False), r"\x1b|\x07")
        self.assertEqual(seen["report"]["concerns"], ["slow"])

    def test_a_done_over_the_link_is_held_to_the_gates_rules(self):
        with mock.patch.object(cloud, "_open_pr", return_value=None):
            cloudlink.record_report(NAME, self.worker, self.REPORT, "fixed it")
        seen = store.read_dict(store.path("workers", f"{NAME}.json"))
        self.assertEqual((seen["state"], seen["report"]), ("idle-unreported", None))
        self.assertIn("needs an open PR", seen["summary"])


class Retire(Linked):
    def test_retire_lets_the_keeper_go_and_takes_the_runner_off_the_tailnet(self):
        self.launch(environment=HOSTED)
        asked = []

        def run_on(worker, command, input=None, timeout=None, node=None):
            asked.append((command, input))
            return 0, json.dumps({"ack": json.loads(input)["seq"], "dup": False, "pasted": True})
        with mock.patch.object(cloudlink, "leave", return_value="left the tailnet") as leave, mock.patch.object(cloudlink, "run_on", run_on):
            out = retire.retire(caps.CTX, NAME)
        self.assertIn("retired you", asked[0][1], "the stop goes into the worker's own terminal, over the link")
        self.assertEqual(leave.call_count, 1)
        self.assertEqual(out["link"], "left the tailnet")
        self.assertEqual(ledger.get(NAME)["state"], "retired")
        self.assertFalse(cloudlink.link_for(NAME).path.exists(), "its link's record goes with it")


class Terminal(Linked):
    """What a local worker has because its terminal is here, a linked one has over the link: screen, keys, a slash command."""
    def setUp(self):
        super().setUp()
        self.launch(environment=HOSTED)
        self.asked = []

    def runner(self, screen="THE SCREEN\n"):
        def run_on(worker, command, input=None, timeout=None, node=None):
            self.asked.append((list(command), input))
            if "deliver" in command:
                return 0, json.dumps({"ack": json.loads(input)["seq"], "dup": False, "pasted": True})
            return 0, screen if "capture-pane" in command else ""
        return mock.patch.object(cloudlink, "run_on", run_on)

    def test_keys_are_what_a_terminal_sends_for_them(self):
        self.assertEqual(cloudlink.key_bytes(["esc", "shift+tab", "ctrl+u", "enter", "down", "x"]), "\x1b\x1b[Z\x15\r\x1b[Bx")
        with self.assertRaisesRegex(UserError, "no key named"):
            cloudlink.key_bytes(["hyper+q"])

    def test_screen_prints_its_tab_here(self):
        """The tab is a terminal of this Mac's Rex: what it shows is read there, the runner there or not."""
        from athena.caps import send
        out, seen = io.StringIO(), []
        with mock.patch.object(caps.CTX.backend, "screen", lambda place: seen.append(place) or "THE SCREEN\n"), mock.patch("sys.stdout", out):
            self.assertEqual(send._screen(argparse.Namespace(name=NAME)), 0)
        self.assertEqual((out.getvalue(), seen[0].block), ("THE SCREEN\n", ledger.get(NAME)["cloud_pane"]["block"]))

    def test_keys_are_pressed_in_the_runners_terminal(self):
        from athena.caps import send
        with self.runner():
            self.assertEqual(send._keys(argparse.Namespace(name=NAME, keys=["esc", "shift+tab"])), 0)
        self.assertEqual(self.asked[0], (["python3", cloudlink.AGENT, "type"], "\x1b\x1b[Z"))

    def test_a_slash_command_is_typed_and_confirmed_as_for_a_local_worker(self):
        from athena.caps import send
        with self.runner(), mock.patch("sys.stdout", io.StringIO()), mock.patch("time.sleep"):
            self.assertEqual(send._nudge(argparse.Namespace(name=NAME, text=["/compact"])), 0)
        self.assertEqual(json.loads(self.asked[0][1])["text"], "/compact")
        self.assertEqual(self.asked[-1][1], "\r", "one more Enter: the first picks the menu's suggestion")

    def test_a_slash_command_with_the_link_down_is_queued_without_an_error(self):
        """Seen in review: the message was queued and sent the session's way, then the Enter that follows failed loudly."""
        from athena.caps import send
        out = io.StringIO()
        with mock.patch.object(cloudlink, "run_on", return_value=(255, "connection timed out")), mock.patch("sys.stdout", out), \
                mock.patch("time.sleep"):
            self.assertEqual(send._nudge(argparse.Namespace(name=NAME, text=["/compact"])), 0)
        self.assertIn("queued", out.getvalue())

    def test_a_cloud_worker_without_the_link_still_has_no_terminal(self):
        from athena.caps import send
        self.launch(name="plain", branch="t/plain", environment="env_01Other")
        with self.assertRaisesRegex(UserError, "has no terminal here"):
            send._screen(argparse.Namespace(name="plain"))


class Window(Linked):
    def test_its_tab_is_beside_the_repos_local_workers(self):
        self.launch(environment=HOSTED)
        self.launch(name="plain", branch="t/plain", environment="env_01Other")
        spawn.spawn(caps.CTX, self.repo_path, "t/l", "l", prompt="hi", fetch=False, timeout=0.1)
        linked, plain, local = ledger.get(NAME)["cloud_pane"], ledger.get("plain")["cloud_pane"], ledger.get("l")
        self.assertEqual(len({linked["space"], plain["space"], local["space"]}), 1)
        self.assertEqual(cloud.pane_label(NAME), f"\u2601\ufe0f {NAME}")

    def serve(self, *rounds):
        """The tab's loop: each round is what `ensure` does, then the worker is retired."""
        self.launch(environment=HOSTED)
        left, shown = list(rounds), []

        def ensure(name, relayed=None):
            self.relayed = relayed
            step = left.pop(0)
            if not left:
                ledger.append("retire", NAME, removed=False)
            if isinstance(step, Exception):
                raise step
        terminal = mock.Mock(id=None, say=shown.append)
        with mock.patch.object(cloud.tab, "Tab", return_value=terminal), mock.patch.object(cloud.tab, "raw"), mock.patch.object(cloudlink, "follow"), \
                mock.patch.object(cloudlink.relay, "keep") as self.keep, \
                mock.patch.object(cloudlink, "ensure", ensure), mock.patch.object(cloudlink, "node_of", return_value={"name": "n", "ip": "100.64.0.9"}), \
                mock.patch.object(cloudlink, "ssh_argv", lambda node, command: command), mock.patch.object(cloud.time, "sleep"):
            self.assertEqual(cloud._serve_linked(NAME), 0)
        return terminal, shown

    def test_it_says_once_why_there_is_no_terminal_yet_then_follows_it(self):
        waiting = cloudlink.LinkError("its Claude is starting")
        terminal, shown = self.serve(waiting, waiting, None)
        self.assertEqual(len(shown), 1)
        self.assertIn("its Claude is starting", shown[0])
        terminal.follow.assert_called_once_with(["python3", cloudlink.AGENT, "pipe"])

    def test_it_keeps_the_relay_while_it_is_open(self):
        self.serve(None)
        self.keep.assert_called_once_with(NAME, self.relayed)


class RebuiltRunner(Linked):
    """The whole of `ensure` against a VM that was reclaimed and rebuilt: nothing of the old one is on it."""
    def setUp(self):
        super().setUp()
        self.launch(environment=HOSTED)
        self.worker = {**ledger.get(NAME), "name": NAME}
        self.link = cloudlink.link_for(NAME, self.worker)
        self.told = []
        self.link.to_hq = self.told.append
        with self.link._state() as state:  # as it stood with the old VM: its agent and task there, its id known
            state.update(runner="aaaaaaaaaaaa", agent=[cloudlink._digest(), "100.64.0.7"], in_cursor=5, out_seq=3)
        self.asked, self.files, self.terminal = [], set(), "running"

    def run_on(self, worker, command, input=None, timeout=None, node=None):
        """The new VM: it holds only what is copied to it, and its agent answers with an id of its own."""
        line = " ".join(command)
        self.asked.append(line)
        if "cat > /var/lib/athena/agent.py" in line:
            self.files.add("agent")
            return 0, ""
        if "agent.py" in line and "agent" not in self.files:
            return 2, "python3: can't open file '/var/lib/athena/agent.py': [Errno 2] No such file or directory"
        if line.endswith("agent.py status"):
            return 0, json.dumps({"runner": "bbbbbbbbbbbb", "terminal": False})
        if "agent.py ensure" in line:
            return 0, json.dumps({"terminal": self.terminal, "ready": True, "pasted": 0, "runner": "bbbbbbbbbbbb"})
        return 0, ""

    def ensure(self, ip="100.64.0.9"):
        node = {"name": "athena-01abcdef", "ip": ip, "online": True, "host_keys": []}
        with mock.patch.object(cloudlink, "node_of", return_value=node), mock.patch.object(cloudlink, "run_on", self.run_on):
            return cloudlink.ensure(NAME, self.worker, self.link)

    def test_the_terminal_is_never_started_from_here(self):
        self.terminal = "none"
        with self.assertRaisesRegex(cloudlink.LinkError, "its Claude is starting"):
            self.ensure()
        self.assertFalse([line for line in self.asked if "task" in line], self.asked)

    def test_hq_is_told_once_and_both_sides_start_over(self):
        self.ensure()
        self.ensure()
        self.assertEqual(len([line for line in self.told if "rebuilt" in line]), 1, self.told)
        state = self.link.read()
        self.assertEqual((state["runner"], state["in_cursor"], state["out_seq"]), ("bbbbbbbbbbbb", 0, 0))

    def test_a_rebuilt_vm_that_kept_its_address_is_still_seen(self):
        """The id is what says it, not the address: a new VM may get the old one's."""
        self.ensure(ip="100.64.0.7")
        self.assertEqual(self.files, {"agent"})
        self.assertTrue([line for line in self.told if "rebuilt" in line])

    def test_the_same_runner_again_copies_nothing(self):
        self.ensure()
        self.asked.clear()
        self.ensure()
        self.assertFalse([line for line in self.asked if "cat > " in line], self.asked)


class Handover(Linked):
    def test_a_linked_worker_is_not_handed_over_and_says_why(self):
        """Its conversation is in a terminal on its runner; the session a handover would bring over is the keeper's."""
        from athena.caps import handover
        self.launch(environment=HOSTED)
        with self.assertRaisesRegex(UserError, "linked cloud worker.*never given anything"):
            handover.handover(caps.CTX, NAME)
        self.assertEqual(ledger.get(NAME)["state"], "live")
        self.assertTrue(ledger.get(NAME)["cloud"])
