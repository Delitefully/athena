"""What a linked cloud worker has on its runner beside its terminal: the commands it asks this Mac with, its home bundle and how its Claude is
started on it, the guard on git, the gate at the end of a turn, what it packs when it is retired, and setup.sh's gh, sips, hooks and
build tools. Claude, git and GitHub are stood in for."""
import base64
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_cloud_agent import Base

from athena.caps import cloudlink, rules
from athena.caps.cloudlink import agent

SESSION = "11111111-2222-3333-4444-555555555555"


def packed(files) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, data in files.items():
            agent.add_file(tar, name, data.encode())
    return out.getvalue()


class Runner(Base):
    def call(self, *argv, stdin=""):
        """(exit code, what it printed, what it said on stderr) of one of the agent's commands."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(agent.sys, "stdin", io.StringIO(stdin)):
            code = agent.main(list(argv), self.agent)
        return code, out.getvalue(), err.getvalue()

    def answered(self, ok, text, *argv, stdin=""):
        """The same, with this Mac answering the request while the command waits."""
        def answer(seconds):
            self.agent.answer({"seq": self.agent.outbox()[-1]["seq"], "ok": ok, "text": text})
        self.agent.sleep = answer
        return self.call(*argv, stdin=stdin)


class Requests(Runner):
    def test_threads_asks_and_prints_the_answer(self):
        code, out, _ = self.answered(True, '[{"id": "PRRT_a"}]', "threads")
        self.assertEqual((code, out), (0, '[{"id": "PRRT_a"}]\n'))
        self.assertEqual(self.agent.outbox()[0]["kind"], "threads")

    def test_threads_takes_its_own_name_and_no_other(self):
        self.agent._write("worker.json", {"name": "w1"})
        self.assertEqual(self.answered(True, "[]", "threads", "w1")[0], 0)
        code, _, err = self.call("threads", "w2")
        self.assertEqual((code, len(self.agent.outbox())), (1, 1))
        self.assertIn("only your own", err)

    def test_a_reply_sends_the_bodys_text_from_a_file_or_standard_input(self):
        body = Path(self.dir, "reply.md")
        body.write_text("Fixed in abc.")
        for source, stdin in ((str(body), ""), ("-", "Fixed in abc.")):
            self.assertEqual(self.answered(True, "https://x", "review-thread", "reply", "PRRT_a-1", source, stdin=stdin)[0], 0)
            entry = self.agent.outbox()[-1]
            self.assertEqual({key: entry[key] for key in ("kind", "action", "thread", "body")},
                             {"kind": "review-thread", "action": "reply", "thread": "PRRT_a-1", "body": "Fixed in abc."})

    def test_resolve_asks_and_a_refusal_is_its_exit_code(self):
        code, _, err = self.answered(False, "a person's is theirs to resolve", "review-thread", "resolve", "PRRT_a")
        self.assertEqual((code, self.agent.outbox()[0]["action"]), (1, "resolve"))
        self.assertIn("theirs to resolve", err)

    def test_a_review_thread_command_that_is_not_one_asks_nothing(self):
        for argv in (("reply", "PRRT_a"), ("resolve", "PRRT_a", "x"), ("resolve", "123; rm"), ("reply", "PRRT_a", "/no/such/file")):
            self.assertNotEqual(self.call("review-thread", *argv)[0], 0, argv)
        self.assertEqual(self.agent.outbox(), [])

    def test_file_names_the_file_with_its_size_and_hash_and_gives_it(self):
        shot = Path(self.dir, "shot.png")
        shot.write_bytes(b"\x89PNG\x00\xff")
        code, out, _ = self.answered(True, "HQ has shot.png", "file", str(shot), "--note", "the new page")
        self.assertEqual((code, out), (0, "HQ has shot.png\n"))
        entry = self.agent.outbox()[0]
        self.assertEqual((entry["kind"], entry["name"], entry["size"], entry["note"]), ("file", "shot.png", 6, "the new page"))
        self.assertEqual(base64.b64decode(self.call("give", entry["path"])[1]), b"\x89PNG\x00\xff")

    def test_a_folder_a_secret_and_a_huge_file_are_not_sent(self):
        Path(self.dir, ".env").write_text("x")
        Path(self.dir, "big").write_text("12345")
        with mock.patch.object(agent, "SENDABLE", 4):
            for path in (self.dir, f"{self.dir}/.env", f"{self.dir}/big"):
                self.assertEqual(self.call("file", path)[0], 1, path)
        self.assertEqual(self.agent.outbox(), [])

    def test_heavy_only_runs_the_command(self):
        code = f"import sys; open({self.dir + '/ran'!r}, 'w').write(' '.join(sys.argv[1:])); sys.exit(3)"
        self.assertEqual(self.call("heavy", "--wait", "1800", "--", sys.executable, "-c", code, "--wait", "x")[0], 3)
        self.assertEqual(Path(self.dir, "ran").read_text(), "--wait x")
        self.assertEqual(self.call("heavy", "--status")[0], 0)
        self.assertEqual(self.call("heavy", "--", "/no/such/program")[0], 127)
        self.assertEqual(self.agent.outbox(), [], "nothing is asked of the Mac")

    def test_an_answer_that_comes_late_is_typed_into_the_terminal(self):
        with mock.patch.object(agent, "ANSWER_WAIT", 1):
            code, _, err = self.call("threads")
        self.assertEqual(code, 75)
        self.assertIn("don't send it again", err)
        self.terminal.session = True
        self.terminal.claude(True)
        code, out, _ = self.call("answer", stdin=json.dumps({"seq": 1, "ok": True, "text": "two threads"}))
        self.assertEqual(json.loads(out), {"ack": 1, "late": True})
        self.assertIn("two threads", self.terminal.pasted()[0])


    def test_an_answer_sent_again_is_taken_once(self):
        self.answered(True, "first", "threads")
        self.assertTrue(self.agent.answer({"seq": 1, "ok": True, "text": "again"})["dup"])
        self.assertEqual(self.agent._read("answers/1.json", {})["text"], "first")


class AskHq(Runner):
    def ask(self, *argv):
        code, out, _ = self.call("hq-ask", *argv)
        return code, out, self.agent.outbox()[-1]

    def test_each_kind_sends_its_goal_its_outcome_and_its_context(self):
        for tool in ("prod-db", "slack", "aside", "cluster"):
            code, out, entry = self.ask(tool, "--goal", "find the slow tenant", "--outcome", "its name and p95", "last 24 h,", "eu region")
            self.assertEqual((code, entry["kind"]), (0, "hq-ask"))
            self.assertEqual(entry["items"], [{"tool": tool, "goal": "find the slow tenant", "outcome": "its name and p95", "text": "last 24 h, eu region"}])
            self.assertIn(f"hq-ask #{entry['seq']}", out)

    def test_a_batch_of_mixed_kinds_is_one_request(self):
        _, out, entry = self.ask("prod-db", "--goal", "g1", "--outcome", "o1", "--and", "slack", "the thread", "--goal", "g2", "--outcome", "o2",
                                 "--and", "prod-db", "--goal", "g3", "--outcome", "o3")
        self.assertEqual(len(self.agent.outbox()), 1)
        self.assertEqual([(i["tool"], i["goal"], i["outcome"], i["text"]) for i in entry["items"]],
                         [("prod-db", "g1", "o1", ""), ("slack", "g2", "o2", "the thread"), ("prod-db", "g3", "o3", "")])
        self.assertIn("3 items", out)

    def test_an_item_without_a_goal_or_an_outcome_or_of_no_such_kind_sends_nothing(self):
        for argv in (("prod-db", "--goal", "g"), ("slack", "--outcome", "o"), ("email", "--goal", "g", "--outcome", "o"), (),
                     ("aside", "--goal", " ", "--outcome", "o"), ("prod-db", "--goal", "g", "--outcome", "o", "--and")):
            with self.assertRaises(SystemExit):
                self.call("hq-ask", *argv)
        self.assertEqual(self.agent.outbox(), [])

    def test_it_runs_nothing_on_the_runner(self):
        self.ask("cluster", "--goal", "g", "--outcome", "o")
        self.assertEqual(self.terminal.calls, [])


class SystemPrompt(unittest.TestCase):
    """The rules of the escalation, as its owner gave them. Words are matched whatever the line breaks."""
    text = " ".join(agent.SYSTEM.split())

    def has(self, *words):
        for word in words:
            self.assertIn(word, self.text)

    def test_it_is_a_section_of_its_own_that_names_the_four_kinds(self):
        self.assertIn("\n## Escalating to HQ\n", agent.SYSTEM)
        self.has("- prod-db: read-only SQL", "- slack: reading a Slack message or thread", "- aside: a UI test or a screenshot in the human's own signed-in browser",
                 "- cluster: read-only cluster and cloud-provider lookups")
        self.assertEqual(agent.ASKS, ("prod-db", "slack", "aside", "cluster"))

    def test_never_try_them_here(self):
        self.has("Never try these here", "no production or other remote database", "no cluster or cloud-provider read", "no Slack",
                 "no browser session that is signed in as the human", "Don't probe", "don't check whether you have access", "don't install a client to try")

    def test_sparingly_and_batched(self):
        self.has("Use HQ sparingly, and in batches", "Gather everything the task needs from HQ and send it as one request", "--and slack --goal")

    def test_all_the_context_in_one_go(self):
        self.has("as much context as you can", "act without asking back", "what you want to achieve, and why",
                 "tenant, cluster and namespace, channel and thread, page or URL, ids, time range", "a draft of the query or command",
                 "which fields, roughly how much, in what format", "the target is ambiguous or the first try finds nothing", "how the answer changes your next step")

    def test_no_back_and_forth_and_no_idling(self):
        self.has("No back-and-forth", "Don't send a follow-up to clarify or narrow a request", "only when an answer shows something really new",
                 "carry on with other work", "Don't wait idle, and don't poll")

    def test_waiting_on_hq_is_a_report_that_names_the_request(self):
        self.has("When nothing else can move without the answer, file your report as waiting on HQ and name the request",
                 'athena report --status BLOCKED --waiting "hq-ask #<number>"')

    def test_a_page_this_machine_serves_needs_no_hq(self):
        self.has("Screenshots and UI tests of a page that this machine serves need nobody", "channel: 'chrome'", "A page that needs the human's sign-in goes to HQ")


class Home(Runner):
    FILES = {"claude/CLAUDE.md": "be brief", "claude/skills/unslop/SKILL.md": "a skill", "plugins/superpowers/.claude-plugin/plugin.json": "{}",
             "plugins/impeccable/.claude-plugin/plugin.json": "{}", "settings.json": '{"autoMode": {"allow": ["x"]}, "hooks": {"Stop": []}}',
             "memory/MEMORY.md": "- a note", "mcp.json": '{"mcpServers": {}}'}

    def take(self, files=None):
        return self.call("home", stdin=base64.b64encode(packed(self.FILES if files is None else files)).decode())

    def words(self):
        script = Path(self.dir, "start.sh").read_text()
        return shlex.split(next(line for line in script.splitlines() if line.startswith("claude ")))

    def test_it_lands_in_claude_codes_own_folder(self):
        self.assertEqual(json.loads(self.take()[1]), {"home": "taken"})
        self.assertEqual(Path(self.agent.claude, "CLAUDE.md").read_text(), "be brief")
        self.assertEqual(Path(self.agent.claude, "skills/unslop/SKILL.md").read_text(), "a skill")

    def test_two_that_come_at_once_are_each_taken_whole(self):
        given = base64.b64encode(packed({f"claude/skills/s{n}/SKILL.md": "x" * 200 for n in range(150)})).decode()
        env = {**os.environ, "ATHENA_AGENT_DIR": self.dir, "CLAUDE_CONFIG_DIR": self.agent.claude}
        callers = [subprocess.Popen([sys.executable, agent.__file__, "home"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, env=env) for _ in range(4)]
        for caller in callers:
            caller.stdin.write(given)
        said = [caller.communicate() for caller in callers]
        self.assertEqual([(caller.returncode, err) for caller, (_, err) in zip(callers, said)], [(0, "")] * 4)
        self.assertEqual(len(list(Path(self.dir, "home/claude/skills").iterdir())), 150)
        self.assertEqual([name for name in os.listdir(self.dir) if name.startswith("home.") and name != "home.json"], [])

    def test_its_claude_is_started_on_all_of_it_and_the_task_stays_the_last_word(self):
        self.take()
        task = Path(self.dir, "task.txt")
        task.write_text("the task")
        self.agent.ensure(cwd=self.dir, task_file=str(task), model="opus")
        words = self.words()
        self.assertEqual([words[at + 1] for at, word in enumerate(words) if word == "--plugin-dir"],
                         [f"{self.dir}/home/plugins/impeccable", f"{self.dir}/home/plugins/superpowers"])
        self.assertEqual(words[words.index("--mcp-config") + 1], f"{self.dir}/home/mcp.json")
        self.assertTrue(words[words.index("--mcp-config") + 2].startswith("--"), "it takes several values: nothing that is none may follow")
        self.assertEqual(words[words.index("--append-system-prompt") + 1], f"$(cat {self.dir}/system.md)")
        self.assertEqual(Path(self.dir, "system.md").read_text(), agent.SYSTEM)
        self.assertEqual((words[-3], words[-1]), ("--session-id", f"$(cat {task})"))
        settings = json.loads(Path(words[words.index("--settings") + 1]).read_text())
        self.assertEqual(settings["autoMode"], {"allow": ["x"]})
        self.assertEqual(list(settings["hooks"]), ["PreToolUse"], "the bundle brings rules, never a hook")
        self.assertIn("agent.py guard", settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"])

    def test_without_a_bundle_the_guard_and_the_prompt_are_there_all_the_same(self):
        self.agent.ensure(cwd=self.dir)
        words = self.words()
        self.assertNotIn("--plugin-dir", words)
        self.assertNotIn("--mcp-config", words)
        self.assertIn("--append-system-prompt", words)
        self.assertIn("guard", Path(words[words.index("--settings") + 1]).read_text())

    def test_the_projects_notes_go_where_claude_looks_and_a_resumed_workers_own_are_kept(self):
        self.take()
        self.agent.ensure(cwd="/home/user/my.repo")
        notes = Path(self.agent.claude, "projects/-home-user-my-repo/memory/MEMORY.md")
        self.assertEqual(notes.read_text(), "- a note")
        notes.write_text("- what it learned")
        self.terminal.session = False
        self.agent.ensure()
        self.assertEqual(notes.read_text(), "- what it learned")

    def test_a_new_worker_waits_for_its_bundle_and_not_for_ever(self):
        given = {"name": "w1", "branch": "t/w", "git_name": "Ada", "git_email": "a@b", "workdir": "refs/x", "until": 9e9, "home": True}
        prompt = {"prompt": f"{agent.HEADER} {json.dumps(given)}\nthe task", "cwd": self.dir}
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 3:
                self.take()
        self.agent.sleep = sleep
        self.agent.session(prompt)
        self.assertIn("plugins/superpowers", Path(self.dir, "start.sh").read_text(), "it was there before its Claude started")
        other = tempfile.mkdtemp()
        late = agent.Agent(other, run=self.terminal, sleep=lambda s: None, hold=lambda script: None, claude=f"{other}/c")
        late._ask, late.has_terminal = self.terminal.ask, lambda: False
        late.session({**prompt, "cwd": other})
        self.assertIn("no home bundle came", late.outbox()[0]["text"])
        self.assertTrue(os.path.exists(f"{other}/start.sh"), "and it started all the same")

    def test_only_plain_files_by_names_inside_it_are_unpacked(self):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as tar:
            agent.add_file(tar, "../out", b"x")
            agent.add_file(tar, "/abs", b"x")
            link = tarfile.TarInfo("link")
            link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
            tar.addfile(link)
            agent.add_file(tar, "in/side", b"x")
        target = Path(self.dir, "t")
        self.assertEqual(agent.unpack(out.getvalue(), str(target)), ["../out", "/abs", "link"])
        self.assertEqual([str(p.relative_to(target)) for p in target.rglob("*") if p.is_file()], ["in/side"])
        with self.assertRaises(ValueError):
            agent.unpack(packed({"a": "12345"}), str(target), most=4)


class Guard(Runner):
    """A copy of caps/rules.py's rules on git, as agent.py runs alone: the two give the same answers."""
    REFUSED = ("git push --force", "git push -f origin t/w", "git push origin +t/w", "git push origin main", "git push origin HEAD:main",
               "git push origin HEAD:refs/heads/master", "cd x && git push --force", "bash -c 'git push origin main'", "git -C /x push -uf origin t/w",
               "gh pr merge 12 --admin --squash", "FOO=1 env git push origin main", "eval 'git push --force'", "true; gh pr merge --admin")
    FINE = ("git push origin HEAD:t/w", "git push --force-with-lease", "git push --force-with-lease origin t/w", "git commit -m 'git push --force'",
            "gh pr merge 12 --squash", "git fetch origin main", "git log --format=%h", "echo 'push origin main'", "", "git push -u origin t/main-fix")

    def guard(self, command, tool="Bash"):
        code, out, _ = self.call("guard", stdin=json.dumps({"tool_name": tool, "tool_input": {"command": command}}))
        self.assertEqual(code, 0)
        return json.loads(out)["hookSpecificOutput"] if out else None

    def test_it_refuses_force_pushes_pushes_to_main_and_admin_merges(self):
        for command in self.REFUSED:
            said = self.guard(command)
            self.assertEqual((said or {}).get("permissionDecision"), "deny", command)
            self.assertIn("athena rule: ", said["permissionDecisionReason"])

    def test_it_lets_the_rest_through(self):
        for command in self.FINE:
            self.assertIsNone(self.guard(command), command)
        self.assertIsNone(self.guard("git push --force", tool="Read"))

    def test_it_refuses_with_no_folder_of_the_agents_to_be_had(self):
        """Seen live: it made the folder first, failed where it may not, and a hook that fails lets the command through."""
        event = json.dumps({"tool_name": "Bash", "tool_input": {"command": self.REFUSED[0]}})
        done = subprocess.run([sys.executable, agent.__file__, "guard"], input=event, capture_output=True, text=True,
                              env={**os.environ, "ATHENA_AGENT_DIR": "/dev/null/none"})
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn('"deny"', done.stdout)

    def test_it_says_what_athenas_own_rules_say(self):
        for command in self.REFUSED + self.FINE + ("git push 'unclosed", "git push origin main <<'X'\nit's\nX"):
            self.assertEqual(agent.refused(command), rules.refused(command), command)


class Gate(Runner):
    def setUp(self):
        super().setUp()
        self.agent._write("worker.json", {"name": "w1"})
        self.agent._write("terminal.json", {"claude_session": SESSION, "cwd": self.dir})
        self.head = "a" * 40
        self.agent.run = lambda argv, input=None: (0, self.head + "\n") if "rev-parse" in argv else (0, "")
        self.agent.touch_reader()
        self.call("state", "working")

    def stop(self, session=SESSION):
        out = self.call("state", "done", "--gate", stdin=json.dumps({"session_id": session}))[1]
        return json.loads(out) if out else None

    def report(self, status="DONE"):
        self.call("report", "--status", status, "--verify", "make -> pass")

    def test_a_turn_with_no_report_is_sent_back_and_its_tab_still_works(self):
        said = self.stop()
        self.assertEqual(said["decision"], "block")
        self.assertIn("No report was filed this turn", said["reason"])
        self.assertEqual(self.agent._read("state.json", {})["state"], "working")

    def test_a_turn_with_a_report_ends(self):
        for status in ("DONE", "BLOCKED", "IN_PROGRESS"):
            self.call("state", "working")
            self.report(status)
            self.assertIsNone(self.stop(), status)
            self.assertEqual(self.agent._read("state.json", {})["state"], "done")

    def test_a_worker_that_waits_says_on_what_and_its_turn_ends(self):
        """As the escalation section tells it to: waiting, and not asking a question."""
        code, out, _ = self.call("report", "--status", "BLOCKED", "--waiting", "hq-ask #12")
        self.assertEqual((code, self.agent.outbox()[-1]["report"]["waiting"]), (0, "hq-ask #12"), out)
        self.assertIsNone(self.stop())
        self.call("report", "--status", "BLOCKED", "--waiting", "an  environment\n" + "x" * 60)
        self.assertEqual(self.agent.outbox()[-1]["report"]["waiting"], ("an environment " + "x" * 60)[:40], "as on the Mac")
        self.report()
        self.assertNotIn("waiting", self.agent.outbox()[-1]["report"])

    def test_a_report_counts_for_its_own_turn_alone(self):
        self.report()
        self.stop()
        self.call("state", "working")
        self.assertEqual(self.stop()["decision"], "block")

    def test_a_done_filed_before_the_last_commit_is_sent_back(self):
        self.report()
        self.head = "b" * 40
        self.assertIn("a commit came after it", self.stop()["reason"])
        self.report()
        self.assertIsNone(self.stop())

    def test_it_gives_way_after_a_few_and_hq_hears(self):
        for _ in range(agent.MAX_BLOCKS):
            self.assertTrue(self.stop())
        self.assertIsNone(self.stop())
        self.assertIn("without a report", self.agent.outbox()[-1]["text"])

    def test_a_claude_the_worker_runs_itself_is_not_held(self):
        self.assertIsNone(self.stop(session="another"))

    def test_a_claude_the_worker_runs_itself_does_not_start_its_turn_over(self):
        """Seen in review: run after the report was filed, it made that report one of an earlier turn."""
        self.report()
        self.call("state", "working", "--gate", stdin=json.dumps({"session_id": "another"}))
        self.assertIsNone(self.stop())

    def test_without_the_flag_an_older_setup_script_gets_what_it_always_did(self):
        self.assertEqual(self.call("state", "done")[1], "")
        self.assertEqual(self.agent._read("state.json", {})["state"], "done")


class Pack(Runner):
    def test_it_gives_the_transcript_the_notes_and_the_work_folder(self):
        self.agent._write("terminal.json", {"cwd": self.dir})
        project = Path(self.agent.claude, "projects", agent.project_folder(self.dir))
        for path, text in ((project / "s.jsonl", "{}"), (project / "memory/MEMORY.md", "- learned"), (Path(self.dir, ".athena/notes.md"), "n"),
                           (Path(self.dir, ".athena/.env"), "KEY"), (Path(self.dir, ".athena/node_modules/x.js"), "x")):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        target = Path(self.dir, "back")
        self.assertEqual(agent.unpack(base64.b64decode(self.call("pack")[1]), str(target)), [])
        self.assertEqual(sorted(str(p.relative_to(target)) for p in target.rglob("*") if p.is_file()),
                         ["athena/notes.md", "left-out.txt", "transcript/memory/MEMORY.md", "transcript/s.jsonl"])
        self.assertEqual((target / "left-out.txt").read_text(), "athena/.env\n")


class SetupFailures(Runner):
    def test_what_the_setup_script_could_not_install_is_in_the_status(self):
        self.assertEqual(self.agent.status()["setup_failed"], [])
        Path(self.dir, "setup.failed").write_text("the package expect\n\nactionlint (x)\n")
        self.assertEqual(self.agent.status()["setup_failed"], ["the package expect", "actionlint (x)"])


PR = {"number": 7, "node_id": "PR_x", "title": "Fix it", "body": "why", "state": "open", "draft": True, "html_url": "https://github.com/o/r/pull/7", "user": {"login": "ada"},
      "head": {"ref": "t/w", "sha": "abc", "user": {"login": "o"}, "repo": {"name": "r", "full_name": "o/r"}}, "base": {"ref": "main", "sha": "def", "repo": {"full_name": "o/r"}},
      "created_at": "2026-12-31T00:00:00Z", "labels": [{"name": "bug", "color": "f00", "description": None}], "additions": 3, "deletions": 1, "changed_files": 1,
      "mergeable": True, "mergeable_state": "clean", "merged_at": None, "merge_commit_sha": "fff", "requested_reviewers": [{"login": "bob"}]}
FAKE_GH = f"#!{sys.executable}\n" + '''import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
argv = sys.argv[1:]
body = sys.stdin.read() if "--input" in argv else None
with open(here + "/calls", "a") as f:
    f.write(json.dumps([argv, json.loads(body) if body else None]) + "\\n")
if argv[:1] != ["api"]:
    print("gh itself")
    sys.exit(0)
method = argv[argv.index("-X") + 1] if "-X" in argv else "GET"
given = json.load(open(here + "/routes")).get(method + " " + argv[1].split("?")[0])
if given is None:
    sys.stderr.write("HTTP 404: " + argv[1])
    sys.exit(1)
print(given if isinstance(given, str) else "\\n".join(json.dumps(one) for one in given["pages"]) if "pages" in given else json.dumps(given["is"]))
'''


class Gh(unittest.TestCase):
    """setup.sh's gh, run as it is there, with GitHub's own gh stood in for by one that notes what it is asked."""
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        script = (Path(cloudlink.__file__).parent / "setup.sh").read_text()
        self.gh = self.dir / "wrapper"
        self.gh.write_text(script.split("<<'GH'\n", 1)[1].split("\nGH\n", 1)[0] + "\n")
        real = self.dir / "bin" / "gh"
        real.parent.mkdir()
        real.write_text(FAKE_GH)
        git = self.dir / "bin" / "git"
        git.write_text('#!/bin/sh\ncase "$*" in "branch --show-current") echo t/w;; "remote get-url origin") echo http://proxy@127.0.0.1:1/git/o/r.git;;\n'
                       '"log -1 --format=%s") echo the subject;; "log -1 --format=%b") echo the body;; esac\n')
        jq = self.dir / "bin" / "jq"
        jq.write_text('#!/bin/sh\necho "jq $*"; cat\n')
        for path in (real, git, jq):
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.routes = {"GET repos/o/r/pulls": {"is": [PR]}, "GET repos/o/r/pulls/7": {"is": PR}}

    def run_gh(self, *argv, stdin=""):
        (self.dir / "bin" / "routes").write_text(json.dumps(self.routes))
        (self.dir / "bin" / "calls").write_text("")
        done = subprocess.run([sys.executable, str(self.gh), *argv], input=stdin, capture_output=True, text=True, cwd=self.dir,
                              env={**os.environ, "PATH": f"{self.dir}/bin:/usr/bin:/bin", "GH_REPO": ""})
        calls = [json.loads(line) for line in (self.dir / "bin" / "calls").read_text().splitlines()]
        self.assertFalse([asked for asked, _ in calls if "graphql" in asked])
        return done, calls

    def paths(self, calls):
        return [((argv[argv.index("-X") + 1] + " ") if "-X" in argv else "") + argv[1] for argv, _ in calls]

    def test_any_other_command_goes_to_githubs_gh_as_it_is(self):
        self.routes["GET user"] = {"is": {}}
        for argv in (["repo", "view", "o/r"], ["pr", "merge", "7", "--squash"], ["api", "user"], ["pr"], ["--version"], ["pr", "view", "--help"]):
            _, calls = self.run_gh(*argv)
            self.assertEqual(calls, [[argv, None]])

    def test_view_by_number_url_branch_and_the_branch_here(self):
        find = "repos/o/r/pulls?state=all&head=o%3At%2Fw&per_page=30"
        for which, asked in ((["7"], ["repos/o/r/pulls/7"]), (["https://github.com/o/r/pull/7"], ["repos/o/r/pulls/7"]), (["t/w"], [find, "repos/o/r/pulls/7"]),
                             ([], [find, "repos/o/r/pulls/7"])):
            done, calls = self.run_gh("pr", "view", *which)
            self.assertEqual((done.returncode, self.paths(calls)), (0, asked), done.stderr)
            self.assertIn("title:\tFix it\nstate:\tDRAFT\nauthor:\tada\n", done.stdout)
            self.assertTrue(done.stdout.endswith("--\nwhy\n"))

    def test_view_gives_ghs_own_json_fields(self):
        done, _ = self.run_gh("pr", "view", "7", "-R", "o/r", "--json", "number,state,isDraft,url,headRefName,headRefOid,baseRefName,mergeable,mergeStateStatus,mergeCommit,labels")
        self.assertEqual(json.loads(done.stdout), {"number": 7, "state": "OPEN", "isDraft": True, "url": PR["html_url"], "headRefName": "t/w", "headRefOid": "abc",
                                                   "baseRefName": "main", "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "mergeCommit": None,
                                                   "labels": [{"name": "bug", "color": "f00", "description": None}]})
        done, _ = self.run_gh("pr", "view", "7", "--json", "nope")
        self.assertEqual(done.returncode, 1)
        self.assertIn('Unknown JSON field: "nope"', done.stderr)
        self.assertIn("jq -rc .url", self.run_gh("pr", "view", "7", "--json", "url", "--jq", ".url")[0].stdout)

    def test_reviews_and_the_decision_read_from_them(self):
        self.routes["GET repos/o/r/pulls/7/reviews"] = {"pages": [[{"user": {"login": "bob"}, "state": "CHANGES_REQUESTED"}, {"user": {"login": "eve"}, "state": "COMMENTED"}],
                                                                 [{"user": {"login": "bob"}, "state": "APPROVED"}]]}
        done, _ = self.run_gh("pr", "view", "7", "--json", "reviewDecision,reviews")
        held = json.loads(done.stdout)
        self.assertEqual((held["reviewDecision"], [r["state"] for r in held["reviews"]]), ("APPROVED", ["CHANGES_REQUESTED", "COMMENTED", "APPROVED"]))

    def test_no_pr_for_the_branch_says_what_gh_says(self):
        self.routes["GET repos/o/r/pulls"] = {"is": []}
        done, _ = self.run_gh("pr", "view")
        self.assertEqual(done.returncode, 1)
        self.assertIn('no pull requests found for branch "t/w"', done.stderr)

    def test_list(self):
        done, calls = self.run_gh("pr", "list", "--head", "t/w", "--state", "all", "--json", "number,title")
        self.assertEqual((self.paths(calls), json.loads(done.stdout)), (["repos/o/r/pulls?state=all&per_page=100&head=o%3At%2Fw&page=1"], [{"number": 7, "title": "Fix it"}]))
        self.assertEqual(self.run_gh("pr", "list")[0].stdout, "7\tFix it\tt/w\tDRAFT\t2026-12-31T00:00:00Z\n")
        self.assertEqual(self.run_gh("pr", "list", "--state", "merged")[0].stdout, "")

    def checks(self, *runs, statuses=()):
        self.routes["GET repos/o/r/commits/abc/check-runs"] = {"pages": [{"check_runs": [{"name": n, "status": s, "conclusion": c, "details_url": "u"} for n, s, c in runs]}]}
        self.routes["GET repos/o/r/commits/abc/status"] = {"is": {"statuses": [{"context": n, "state": s, "target_url": "t"} for n, s in statuses]}}

    def test_checks_and_its_exit_codes(self):
        self.checks(("unit", "completed", "success"), ("skip", "completed", "skipped"), statuses=(("ci/x", "success"),))
        done, calls = self.run_gh("pr", "checks", "7")
        self.assertEqual((done.returncode, done.stdout), (0, "unit\tpass\tu\t\nskip\tskipping\tu\t\nci/x\tpass\tt\t\n"))
        self.assertEqual(self.paths(calls), ["repos/o/r/pulls/7", "repos/o/r/commits/abc/check-runs?per_page=100", "repos/o/r/commits/abc/status?per_page=100"])
        self.checks(("unit", "in_progress", None))
        self.assertEqual(self.run_gh("pr", "checks", "7")[0].returncode, 8)
        self.checks(("unit", "in_progress", None), ("lint", "completed", "failure"))
        self.assertEqual(self.run_gh("pr", "checks", "7")[0].returncode, 1)
        done, _ = self.run_gh("pr", "checks", "7", "--json", "name,bucket")
        self.assertEqual((done.returncode, json.loads(done.stdout)), (0, [{"name": "unit", "bucket": "pending"}, {"name": "lint", "bucket": "fail"}]))
        self.checks()
        self.assertIn("no checks reported", self.run_gh("pr", "checks", "7")[0].stderr)

    def test_diff(self):
        self.routes["GET repos/o/r/pulls/7"] = "diff --git a/x b/x"
        done, calls = self.run_gh("pr", "diff", "7")
        self.assertEqual(done.stdout, "diff --git a/x b/x\n")
        self.assertEqual(calls[0][0], ["api", "repos/o/r/pulls/7", "-H", "Accept: application/vnd.github.diff"])
        self.routes["GET repos/o/r/pulls/7/files"] = {"pages": [[{"filename": "a"}], [{"filename": "b"}]]}
        self.assertEqual(self.run_gh("pr", "diff", "7", "--name-only")[0].stdout, "a\nb\n")

    def test_create(self):
        self.routes.update({"POST repos/o/r/pulls": {"is": PR}, "GET repos/o/r": {"is": {"default_branch": "trunk"}}, "POST repos/o/r/issues/7/labels": {"is": []}})
        (self.dir / "body.md").write_text("from a file")
        done, calls = self.run_gh("pr", "create", "--draft", "--title", "T", "--body-file", "body.md", "--base", "main", "--label", "a,b")
        self.assertEqual((done.returncode, done.stdout), (0, PR["html_url"] + "\n"))
        self.assertEqual(calls, [[["api", "repos/o/r/pulls", "-X", "POST", "--input", "-"], {"title": "T", "body": "from a file", "head": "t/w", "draft": True, "base": "main"}],
                                 [["api", "repos/o/r/issues/7/labels", "-X", "POST", "--input", "-"], {"labels": ["a", "b"]}]])
        _, calls = self.run_gh("pr", "create", "--fill")
        self.assertEqual(calls[-1][1], {"title": "the subject", "body": "the body", "head": "t/w", "draft": False, "base": "trunk"})
        done, calls = self.run_gh("pr", "create", "--body", "x")
        self.assertEqual((done.returncode, calls), (1, []))

    def test_edit(self):
        self.routes.update({"PATCH repos/o/r/pulls/7": {"is": PR}, "POST repos/o/r/issues/7/labels": {"is": []}, "DELETE repos/o/r/issues/7/labels/in%20work": {"is": []},
                            "POST repos/o/r/pulls/7/requested_reviewers": {"is": PR}})
        done, calls = self.run_gh("pr", "edit", "7", "--title", "New", "--body", "", "--add-label", "x", "--remove-label", "in work", "--add-reviewer", "bob,o/team")
        self.assertEqual((done.returncode, done.stdout), (0, "https://github.com/o/r/pull/7\n"), done.stderr)
        self.assertEqual([(path, body) for path, (_, body) in zip(self.paths(calls), calls)], [
            ("PATCH repos/o/r/pulls/7", {"title": "New", "body": ""}), ("POST repos/o/r/issues/7/labels", {"labels": ["x"]}),
            ("DELETE repos/o/r/issues/7/labels/in%20work", None), ("POST repos/o/r/pulls/7/requested_reviewers", {"reviewers": ["bob"], "team_reviewers": ["team"]})])

    def test_comment(self):
        self.routes["POST repos/o/r/issues/7/comments"] = {"is": {"html_url": "https://c"}}
        done, calls = self.run_gh("pr", "comment", "7", "--body-file", "-", stdin="hello\n")
        self.assertEqual((done.stdout, self.paths(calls), calls[0][1]), ("https://c\n", ["POST repos/o/r/issues/7/comments"], {"body": "hello\n"}))
        self.assertEqual(self.run_gh("pr", "comment", "7")[1], [])

    def test_ready_and_back_to_draft_by_the_proxys_own_routes(self):
        for flags, route in (((), "ready_for_review"), (("--undo",), "convert_to_draft")):
            self.routes[f"POST repos/o/r/pulls/7/ccr/{route}"] = {"is": {}}
            self.assertEqual(self.paths(self.run_gh("pr", "ready", "7", *flags)[1]), [f"POST repos/o/r/pulls/7/ccr/{route}"])

    def test_what_github_refuses_is_said_and_fails(self):
        done, _ = self.run_gh("pr", "view", "9")
        self.assertEqual(done.returncode, 1)
        self.assertIn("HTTP 404", done.stderr)

    def test_a_flag_it_does_not_have_is_refused_and_nothing_is_asked(self):
        done, calls = self.run_gh("pr", "edit", "7", "--milestone", "x")
        self.assertEqual((done.returncode, calls), (2, []))


class SetupScript(unittest.TestCase):
    script = (Path(cloudlink.__file__).parent / "setup.sh").read_text()

    def test_every_tool_is_left_alone_when_the_machine_has_it(self):
        lines = self.script.split("apt_tools='\n", 1)[1].split("\n'\n", 1)[0].splitlines()
        self.assertEqual([line.split()[1] for line in lines],
                         ["imagemagick", "ffmpeg", "netcat-openbsd", "librsvg2-bin", "dnsutils", "sqlite3", "yamllint", "expect"])
        self.assertIn('missing "$name" && printf \'%s \' "$package"', self.script)
        self.assertNotRegex(self.script, r"kubectl|get\.helm\.sh|dl\.k8s\.io|docker pull|go install")

    def test_a_release_build_is_pinned_by_its_hash(self):
        lines = self.script.split("release_tools='\n", 1)[1].split("\n'\n", 1)[0].splitlines()
        self.assertEqual([line.split()[0] for line in lines], ["mcp-grafana", "actionlint", "kubeconform"])
        for line in lines:
            self.assertRegex(line, r"^\S+ https://github\.com/\S+/releases/download/v[\d.]+/\S+\.tar\.gz [0-9a-f]{64}$")
        self.assertIn("sha256sum -c -", self.script)

    def test_docker_starts_with_the_session_and_not_in_the_setup(self):
        start = self.script.split("<<'START'\n", 1)[1].split("\nSTART\n", 1)[0]
        self.assertIn("nohup dockerd", start)
        self.assertEqual(self.script.count("nohup dockerd"), 1)
        self.assertLess(start.index('[ -n "$ATHENA_TERMINAL" ] && exit 0'), start.index("dockerd"), "not again for the worker's own Claude")

    def test_what_fails_is_said_and_written_down_where_the_agent_looks(self):
        self.assertIn("failures=/var/lib/athena/setup.failed\n", self.script)
        self.assertIn("printf 'athena setup: FAILED: %s\\n' \"$1\" >&2", self.script)

    def test_the_gates_answer_is_passed_on(self):
        awake = self.script.split("<<'AWAKE'\n", 1)[1].split("\nAWAKE\n", 1)[0]
        self.assertIn("agent.py state done --gate 2>/dev/null\n", awake)


class BuildTools(unittest.TestCase):
    """setup.sh's steps for what a build needs, and what it leaves for the start of a session, run as they are there. The machine's folders are
    moved into a temp one, and its programs are stood in for by ones that note what they are asked."""
    script = (Path(cloudlink.__file__).parent / "setup.sh").read_text()
    FOLDERS = r"(?<![\w.}/])/(?=(?:usr/local|usr/lib|etc|var|root|run|home/user)\b)"

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        for folder in ("bin", "usr/local/bin", "usr/local/go/bin", "usr/local/lib/athena", "usr/lib/postgresql/16/bin", "usr/lib/x86_64-linux-gnu",
                       "etc/profile.d", "var/lib/athena", "var/log/athena-setup", "run", "root", "home/user/repo"):
            (self.root / folder).mkdir(parents=True)
        (self.root / "etc/nsswitch.conf").write_text("passwd: files\nhosts:          files dns\n")
        (self.root / "usr/local/lib/athena/steps.sh").write_text(self.moved(self.part("STEPS")))
        for path in ("usr/local/go/bin/gofmt", *(f"usr/lib/postgresql/16/bin/{name}" for name in ("postgres", "pg_ctl", "psql"))):
            self.program(path, "")
        for path in ("usr/local/go/bin/go", "bin/go"):
            self.program(path, 'case "$1" in version) [ ! -e no-such-toolchain ];; esac')
        self.program("bin/psql", "")
        self.program("bin/timeout", 'shift; exec "$@"', note=False)
        self.program("bin/flock", "", note=False)
        self.program("bin/locale", "echo C; echo C.utf8")
        self.program("bin/apt-get", 'case "$1" in install) touch "$ROOT/usr/lib/x86_64-linux-gnu/libnss_myhostname.so.2";; esac')
        self.program("bin/getent", 'grep -q "^hosts: *files myhostname dns$" "$ROOT/etc/nsswitch.conf" && echo "127.0.0.1       STREAM localhost"')
        self.program("bin/pnpm", 'cat "$ROOT/pnpm-version"', note=False)
        self.program("bin/npm", 'case "$1" in install) v=${3#pnpm@}; [ "$v" != 10 ] || v=10.99.0; echo "$v" >"$ROOT/pnpm-version";; prefix) echo "$ROOT";; esac')
        (self.root / "pnpm-version").write_text("10.28.0\n")

    def part(self, mark):
        return self.script.split(f"<<'{mark}'\n", 1)[1].split(f"\n{mark}\n", 1)[0] + "\n"

    def moved(self, text):
        return re.sub(self.FOLDERS, f"{self.root}/", text)

    def program(self, path, does, note=True):
        (self.root / path).write_text("#!/bin/sh\n" + ('echo "${0##*/} $*" >>"$ROOT/calls"\n' if note else "") + does + "\n")
        (self.root / path).chmod(0o755)

    def repo(self, files):
        for name, text in files.items():
            path = self.root / "home/user/repo" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def run_sh(self, text):
        (self.root / "calls").write_text("")
        done = subprocess.run(["sh"], input=self.moved(text), capture_output=True, text=True, cwd=self.root,
                              env={"PATH": f"{self.root}/bin:/usr/bin:/bin", "HOME": f"{self.root}/root", "ROOT": str(self.root),
                                   "ATHENA_AGENT_DIR": f"{self.root}/var/lib/athena"})
        return done, (self.root / "calls").read_text().splitlines()

    def setup_steps(self):
        steps = "go_on_path() {" + self.script.split("go_on_path() {", 1)[1].split("\n# GitHub's own gh,", 1)[0]
        return self.run_sh(". /usr/local/lib/athena/steps.sh\n" + steps + "\necho went on\n")

    def session_start(self):
        return self.run_sh(self.part("REPO"))

    def failures(self):
        path = self.root / "var/lib/athena/setup.failed"
        return path.read_text().splitlines() if path.exists() else []

    # What every repository gets, in the setup

    def test_the_setup_brings_each_and_says_how_long_it_took(self):
        done, calls = self.setup_steps()
        self.assertEqual((done.returncode, self.failures()), (0, []), done.stderr)
        took = re.findall(r"(?m)^athena setup: (.*) took \d+ ms$", done.stdout)
        self.assertEqual(took, ["Go on the PATH", "Postgres 16 on the PATH", "*.localhost as this machine", "a UTF-8 locale"])
        self.assertEqual((self.root / "var/log/athena-setup/times").read_text().count(" ms\n"), 4)
        have = self.root / "usr/local/bin"
        self.assertEqual(sorted(path.name for path in have.iterdir()), ["go", "gofmt", "pg_ctl", "postgres"], "Debian's own psql is left alone")
        self.assertEqual(os.readlink(have / "go"), f"{self.root}/usr/local/go/bin/go")
        self.assertIn(f"go env -w GOPATH={self.root}/root/go GOCACHE={self.root}/root/.cache/go-build", calls)
        self.assertEqual((self.root / "etc/nsswitch.conf").read_text(), "passwd: files\nhosts:          files myhostname dns\n")
        self.assertEqual((self.root / "etc/profile.d/athena-locale.sh").read_text(), "export LANG=C.UTF-8 LC_ALL=C.UTF-8\n")
        self.assertEqual(json.loads((self.root / "root/.claude/settings.json").read_text())["env"], {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"})

    def test_a_second_setup_changes_nothing_more(self):
        self.setup_steps()
        settings = self.root / "root/.claude/settings.json"
        settings.write_text(json.dumps({"model": "x", "env": {"LANG": "de_DE.UTF-8"}}))
        before = (self.root / "etc/nsswitch.conf").read_text()
        _, calls = self.setup_steps()
        self.assertEqual(((self.root / "etc/nsswitch.conf").read_text(), self.failures()), (before, []))
        self.assertFalse([call for call in calls if call.startswith("apt-get")])
        self.assertEqual(json.loads(settings.read_text()), {"model": "x", "env": {"LANG": "de_DE.UTF-8", "LC_ALL": "C.UTF-8"}})

    def test_each_that_fails_is_written_down_and_the_next_goes_on(self):
        (self.root / "usr/local/go/bin/go").unlink()
        (self.root / "usr/lib/postgresql/16/bin/postgres").unlink()
        self.program("bin/apt-get", "echo no route to the mirror >&2; exit 100")
        self.program("bin/locale", "echo C")
        done, _ = self.setup_steps()
        self.assertEqual((done.returncode, done.stdout.splitlines()[-1]), (0, "went on"))
        self.assertEqual(self.failures(), ["Go on the PATH", "Postgres 16 on the PATH", "*.localhost as this machine", "a UTF-8 locale"])
        self.assertIn("athena setup: FAILED: *.localhost as this machine\n", done.stderr)
        self.assertIn("no route to the mirror", done.stderr)

    def test_a_package_that_changed_nothing_is_a_failure(self):
        self.program("bin/getent", "exit 2")
        self.setup_steps()
        self.assertEqual(self.failures(), ["*.localhost as this machine"])

    # What the checked-out repository names, at the start of a session

    def test_pnpm_is_the_version_the_repository_pins(self):
        self.repo({"web/package.json": '{\n  "name": "web",\n  "packageManager": "pnpm@10.28.2+sha512.abc"\n}\n'})
        done, calls = self.session_start()
        self.assertEqual((done.returncode, self.failures()), (0, []), done.stderr)
        self.assertIn("npm install -g pnpm@10.28.2", calls)
        self.assertEqual(os.readlink(self.root / "usr/local/bin/pnpm"), f"{self.root}/bin/pnpm")

    def test_the_pin_nearest_the_top_wins_and_a_dependencys_counts_for_nothing(self):
        self.repo({"node_modules/x/package.json": '{"packageManager": "pnpm@1.1.1"}', "a/b/package.json": '{"packageManager": "pnpm@2.2.2"}',
                   "web/package.json": '{"packageManager":"pnpm@9.15.4"}', "package.json": '{"packageManager": "yarn@4.0.0"}'})
        self.assertIn("npm install -g pnpm@9.15.4", self.session_start()[1])

    def test_the_pinned_version_that_is_there_is_left_alone(self):
        self.repo({"package.json": '{"packageManager": "pnpm@10.28.0"}'})
        _, calls = self.session_start()
        self.assertEqual(([call for call in calls if call.startswith("npm install")], self.failures()), ([], []))

    def test_without_a_pin_a_pnpm_repository_gets_the_latest_10(self):
        self.repo({"package.json": "{}", "pnpm-lock.yaml": ""})
        self.assertIn("npm install -g pnpm@10", self.session_start()[1])
        self.assertEqual(self.failures(), [])

    def test_a_repository_that_names_nothing_gets_nothing(self):
        self.repo({"package.json": "{}", "package-lock.json": "{}"})
        done, calls = self.session_start()
        self.assertEqual((done.returncode, calls, self.failures()), (0, [], []))

    def test_go_is_asked_for_the_version_each_module_names(self):
        self.repo({"go.work": "", "svc/go.mod": "", "svc/testdata/go.mod": "", "tools/go.mod": "", "tools/no-such-toolchain": ""})
        done, calls = self.session_start()
        self.assertEqual(calls.count("go version"), 3)
        self.assertEqual((done.returncode, self.failures()), (0, ["the repository's Go toolchain"]))
        self.assertIn("home/user/repo/tools/go.mod", done.stderr)

    def test_a_download_that_fails_is_written_down_until_a_later_start_has_it(self):
        self.repo({"package.json": '{"packageManager": "pnpm@10.28.2"}'})
        npm = (self.root / "bin/npm").read_text()
        self.program("bin/npm", "echo ECONNRESET >&2; exit 1")
        (self.root / "var/lib/athena/setup.failed").write_text("the package expect\n")
        done, _ = self.session_start()
        self.assertEqual((done.returncode, self.failures()), (0, ["the package expect", "the repository's pnpm"]))
        self.assertIn("ECONNRESET", done.stderr)
        (self.root / "bin/npm").write_text(npm)
        self.session_start()
        self.assertEqual(self.failures(), ["the package expect"])

    def test_hq_hears_of_one_that_fails_late(self):
        """It reads what the setup could not install once, as the worker starts, and npm can take over a minute to give up."""
        self.repo({"package.json": '{"packageManager": "pnpm@10.28.2"}'})
        home = self.root / "var/lib/athena"
        shutil.copy(agent.__file__, home / "agent.py")
        self.session_start()
        self.assertFalse((home / "outbox.jsonl").exists(), "nothing failed")
        self.program("bin/npm", "exit 1")
        (self.root / "pnpm-version").write_text("10.28.0\n")
        self.session_start()
        self.assertFalse((home / "outbox.jsonl").exists(), "no worker of athena's here")
        (home / "worker.json").write_text("{}")
        done, _ = self.session_start()
        said = [json.loads(line) for line in (home / "outbox.jsonl").read_text().splitlines()]
        self.assertEqual([(entry["kind"], entry["text"]) for entry in said],
                         [("msg", f"this machine is without the repository's pnpm: its logs are in {self.root}/var/log/athena-setup")], done.stderr)

    def test_without_a_pin_a_10_that_is_there_does_when_no_later_one_can_be_had(self):
        self.repo({"pnpm-lock.yaml": ""})
        self.program("bin/npm", "exit 1")
        self.session_start()
        self.assertEqual(self.failures(), [])
        (self.root / "pnpm-version").write_text("9.1.0\n")
        self.session_start()
        self.assertEqual(self.failures(), ["the repository's pnpm"])

    def test_the_times_are_the_setups_and_this_starts(self):
        """The cached image holds those of the session it was taken in."""
        times = self.root / "var/log/athena-setup/times"
        times.write_text("athena setup: Go on the PATH took 20 ms\nathena setup: the repository's pnpm took 99999 ms\n")
        self.session_start()
        self.assertEqual([line.split(" took ")[0] for line in times.read_text().splitlines()],
                         ["athena setup: Go on the PATH", "athena setup: the repository's pnpm", "athena setup: the repository's Go toolchain"])

    def test_the_session_does_not_wait_for_it(self):
        self.assertRegex(self.part("START"), r"(?m)^setsid nohup /usr/local/bin/athena-repo-tools .*&$")


if __name__ == "__main__":
    unittest.main()
