"""`athena handover`: a cloud worker goes on as a local one. The cloud VM is a clone with a home and a small disk of its own, and its
Claude is a function that runs the very commands the message gives it; the Mac side is real but for Rex and Claude."""
import argparse
import contextlib
import io
import os
import random
import re
import subprocess
import time
from pathlib import Path
from unittest import mock

from harness import HUMAN, Case, git
from test_cloud import github_says

from athena.caps import _cloudevents, _cloudwork, cloud, handover, retire, spawn, status, watch
from athena.cli import UserError
from athena.kernel import agents, caps, gitops, ledger, store

NAME, BRANCH, SESSION = "c", "t/c", "session_01AbCdEf"
URL = f"https://claude.ai/code/{SESSION}"
GOAL = "C is done when the thing is fixed, make check passes, and a report is filed."
BRIEF = "GOAL: Fix the thing.\nSCOPE: one file\nACCEPTANCE:\n- The thing is fixed\nVERIFY: make check\nFORBIDDEN: merging\n"
EVENTS = [{"kind": "told", "what": "message to Claude", "at": "2026-12-31 09:30", "text": "Fix the thing"},
          {"kind": "call", "what": "Claude calls Bash", "at": "2026-12-31 09:31", "text": '{"command":"make check"}'},
          {"kind": "output", "what": "tool output", "at": "2026-12-31 09:31", "text": "a very long log"},
          {"kind": "said", "what": "Claude", "at": "2026-12-31 09:32", "text": "The thing is fixed."}]


class FakeSession:
    """The events tool on one session: pages forward from an id, and an event cut to what a page of that size shows (15,000 characters
    of one alone, a quarter of that in a page of twenty), as the real one was seen to."""
    def __init__(self):
        self.events, self.trouble, self.closed = [{"kind": "told", "what": "message to Claude", "at": None, "text": "Fix the thing"}], None, 0

    def printed(self, text, code=0):
        """A command's output, headed as the real tool heads it: one that failed is a `tool error`, its exit code first."""
        page = "\n".join([f"[tool {'error' if code else 'output'} 2026-12-31 09:31 UTC]", *([f"  Exit code {code}"] if code else []),
                          *("  " + line for line in text.splitlines())])
        self.events += _cloudevents.parse(page)["events"]

    def page(self, after=None, before=None, limit=100):
        if self.trouble:
            raise _cloudevents.EventsError(self.trouble)
        start = int(after) + 1 if after else max(0, len(self.events) - limit)
        shown = self.events[start:start + limit]
        room = 15000 if limit == 1 else 4000
        last = start + len(shown) - 1
        return {"events": [{**event, "text": event["text"][:room]} for event in shown], "first": str(start), "last": str(last),
                "more": last < len(self.events) - 1}

    def close(self):
        self.closed += 1


class Handover(Case):
    def setUp(self):
        super().setUp()
        self.repo_path = self.repo()
        self.origin = self.repo_path.parent / "origin.git"
        self.disk = self.tmp / "disk"
        self.vm_home, self.vm = self.disk / "root", self.disk / "home" / "user" / "web"
        for folder in (self.vm_home, self.vm.parent, self.disk / "tmp"):
            folder.mkdir(parents=True)
        self.asked, self.told, self.goals, self.begun = [], [], [], []
        self.write_config(worktree_root=str(self.tmp / "trees"))
        github_says(self, "PRIVATE")
        self.session = FakeSession()
        for target, name, value in (
                (_cloudevents, "Reader", lambda session: self.session),
                (gitops, "github_slug", lambda repo: "acme/web"),
                (cloud, "launch", lambda *a, **k: {"session_url": URL, "cloud_session": SESSION, "said": ""}),
                (cloud, "send", self.cloud_hears),
                (_cloudevents, "newest", lambda session, pages=1: list(EVENTS)),
                (spawn, "_wait_started", self.started),
                (spawn, "_deliver", lambda backend, record, text: self.goals.append(text) or "accepted")):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        brief = self.tmp / "brief.md"
        brief.write_text(BRIEF)
        spawn.spawn(caps.CTX, self.repo_path, BRANCH, NAME, brief_path=str(brief), goal=GOAL, linear="ABC-1", title="Fix it",
                    fetch=False, cloud=True)
        git(self.tmp, "clone", "-q", "-b", BRANCH, str(self.origin), str(self.vm))
        for key, value in (("user.name", "Claude"), ("user.email", "claude@example.com")):
            git(self.vm, "config", key, value)
        self.obeys = True

    def in_vm(self, command):
        env = {**os.environ, "HOME": str(self.vm_home), "ATHENA_WORKDIR_TOP": str(self.disk), "CLAUDE_CODE_REMOTE": "true",
               "PYTHONDONTWRITEBYTECODE": "1"}
        script = self.tmp / "vm-command"
        script.write_text(f"#!/bin/sh\n{command}\n")
        script.chmod(0o755)
        done = subprocess.run([str(script)], cwd=self.vm, env=env, capture_output=True, text=True)
        self.session.printed(done.stdout + done.stderr, done.returncode)
        return done

    def cloud_hears(self, worker, text, timeout=None):
        """The cloud worker, doing what the message says with the message's own commands."""
        self.told.append(text)
        found = re.search(r"workdir\.py handover (\w+)", text)
        if found and self.obeys:
            setup = re.search(r"run: `(.+? setup .+? --late)`", text).group(1)
            self.asked.append(self.in_vm(setup))
            self.in_vm(f"git add -A && git commit -q -m WIP; git push -q origin HEAD:{BRANCH}")
            self.asked.append(self.in_vm(f"python3 .athena/workdir.py handover {found.group(1)}{getattr(self, 'final', '')}"))
            while more := re.search(r"run `(python3 \.athena/workdir\.py part \d+)`", self.asked[-1].stdout):
                self.asked.append(self.in_vm(more.group(1)))
        return "sent"

    def started(self, backend, record, timeout):
        self.begun.append((record["name"], self.launched()))
        return "ready", None

    def launched(self) -> str:
        return store.path("run", f"{NAME}.sh").read_text()

    def hand(self, **more):
        lines = []
        out = handover.handover(caps.CTX, NAME, say=lines.append, **{"push_timeout": 0, **more})
        return out, lines


class Moves(Handover):
    def test_it_goes_on_here_with_its_commit_and_its_work_files(self):
        (self.vm / "fix.py").write_text("fixed\n")
        (self.vm / ".athena").mkdir()
        (self.vm / ".athena" / "notes.md").write_text("found it\n")
        out, lines = self.hand()
        path = self.tmp / "trees" / "main" / gitops.slug(BRANCH)
        self.assertEqual(Path(out["path"]), path)
        self.assertEqual(path, spawn.worktree_path(self.repo_path, BRANCH), "where spawn makes one")
        self.assertEqual((path / "fix.py").read_text(), "fixed\n")
        self.assertEqual((path / ".athena" / "notes.md").read_text(), "found it\n")
        self.assertEqual((git(path, "branch", "--show-current"), git(path, "status", "--porcelain")), (BRANCH, ""))
        self.assertEqual(git(path, "rev-parse", "HEAD"), git(self.origin, "rev-parse", BRANCH))
        self.assertFalse((path / ".athena" / "workdir.py").exists(), "the cloud's helper stays there")
        self.assertEqual([line[0] for line in lines], list("1234567"))
        self.assertTrue(self.session.closed, "no claude is left reading")

    def test_its_branch_is_the_only_one_and_its_commits_are_the_humans(self):
        (self.vm / "fix.py").write_text("fixed\n")
        self.hand()
        self.assertEqual(git(self.origin, "for-each-ref", "--format=%(refname)", "refs/heads").splitlines(), ["refs/heads/main", f"refs/heads/{BRANCH}"])
        self.assertEqual(git(self.origin, "log", "-1", "--format=%s %an <%ae> %cn <%ce>", BRANCH),
                         "WIP {name} <{email}> {name} <{email}>".format(**HUMAN))
        self.assertNotIn(".athena", git(self.origin, "log", "--name-only", "--format=", "--all"))

    def test_work_files_of_many_parts_come_whole(self):
        (self.vm / ".athena").mkdir()
        data = random.Random(1).randbytes(45_000)
        (self.vm / ".athena" / "shot.png").write_bytes(data)
        out, _ = self.hand()
        self.assertGreater(len(self.asked), 4)
        self.assertEqual((Path(out["path"]) / ".athena" / "shot.png").read_bytes(), data)

    def test_it_uses_spawns_own_steps(self):
        with mock.patch.object(spawn, "make_worktree", wraps=spawn.make_worktree) as made, \
                mock.patch.object(spawn, "_start_claude", wraps=spawn._start_claude) as start, \
                mock.patch.object(spawn, "give_goal", wraps=spawn.give_goal) as goal:
            self.hand()
        self.assertEqual((made.call_count, start.call_count, goal.call_count), (1, 1, 1))
        self.assertTrue((self.state / "settings" / f"{NAME}.json").is_file())
        self.assertIn("ATHENA_WORKER=c", self.launched())

    def test_it_goes_on_with_the_model_it_ran_on(self):
        ledger.append("update", NAME, model="fable", effort="low")
        self.hand()
        self.assertIn("--model fable --effort low", self.launched())

    def test_the_ledger_entry_flips_and_keeps_the_rest(self):
        thread = {"channel": "C1", "ts": "1.2"}
        ledger.append("update", NAME, slack_thread=thread, no_pr=True)
        ledger.append("review", NAME, review={"verdict": "changes", "head": "abc"})
        added = self.cli("item", "add", "a question", "--worker", NAME)
        self.assertEqual(added.returncode, 0, added.stderr)
        blocked = {"status": "BLOCKED", "verify": "x -> fail"}
        store.write_json(store.path("workers", f"{NAME}.json"),
                         {"name": NAME, "state": "blocked", "ts": 1.0, "report": blocked, "last_report": blocked, "cloud_tip": "a"})
        before, asked = ledger.get(NAME), (self.state / "needs-you.json").read_text()
        self.assertIn(f'"{NAME}"', asked)
        self.hand()
        now = ledger.get(NAME)
        for key in ("name", "repo", "branch", "linear", "title", "label", "goal", "no_pr", "slack_thread", "spawned", "review", "state"):
            self.assertEqual(now.get(key), before.get(key), key)
        self.assertEqual((now["goal"], now["linear"]), (GOAL, "ABC-1"))
        self.assertEqual(len(ledger.reviews(NAME)), 1, "its review rounds")
        self.assertFalse(now.get("cloud") or now.get("session_url") or now.get("cloud_session") or now.get("cloud_pane"))
        self.assertTrue(ledger.managed(now) and now["block"] and now["path"])
        self.assertEqual((now["from_cloud"]["cloud_session"], now["from_cloud"]["session_url"]), (SESSION, URL))
        hook = store.read_dict(store.path("workers", f"{NAME}.json"))
        self.assertEqual((hook["report"], hook["last_report"]["status"]), (None, "BLOCKED"))
        self.assertNotIn("cloud_tip", hook)
        self.assertIn("GOAL: Fix the thing.", store.path("briefs", f"{NAME}.md").read_text())
        self.assertEqual((self.state / "needs-you.json").read_text(), asked)
        self.assertFalse(status.collect([NAME])[0]["cloud"])

    def test_a_report_the_watch_has_not_read_yet_comes_too(self):
        self.in_vm("""git commit -q --allow-empty -m "athena report: BLOCKED" \\
            -m 'ATHENA-REPORT {"status":"BLOCKED","verify":"make check -> fail","concerns":["needs a key"]}'""")
        out, _ = self.hand()
        self.assertEqual(store.read_dict(store.path("workers", f"{NAME}.json"))["last_report"]["concerns"], ["needs a key"])
        self.assertIn("- concerns: ['needs a key']", handover.session_file(NAME).read_text())

    def test_its_notes_are_no_workers_brief(self):
        for path in (handover.note_file(NAME), handover.session_file(NAME)):
            self.assertFalse(store.valid_name(path.stem), path.name)

    def test_its_goal_goes_out_again_as_a_local_goal(self):
        self.hand()
        self.assertEqual(len(self.goals), 1)
        self.assertTrue(self.goals[0].startswith("/goal "))
        self.assertIn(GOAL, self.goals[0])
        self.assertIn(str(handover.note_file(NAME)), self.goals[0])

    def test_a_goal_too_long_is_refused_before_the_cloud_worker_is_asked(self):
        with self.assertRaisesRegex(UserError, "at most"):
            self.hand(goal="x " * 3000)
        self.assertEqual(self.told, [])

    def test_a_clean_handover_leaves_nothing_a_retire_would_ask_about(self):
        out, _ = self.hand()
        self.assertEqual(gitops.ignored_work(out["path"]), [".athena/.gitignore"])


class Conversation(Handover):
    def test_it_is_teleported_under_our_own_system_prompt(self):
        out, _ = self.hand()
        self.assertEqual(out["conversation"], "teleported")
        self.assertIn(f"--teleport {SESSION}", self.launched())
        self.assertIn("--system-prompt-snapshot off", self.launched())
        kept = ledger.get(NAME)["claude_args"]
        self.assertIn("--system-prompt-snapshot", kept)
        self.assertNotIn("--teleport", kept, "a later start resumes the local conversation")

    def test_a_revive_resumes_the_local_conversation_and_never_teleports_again(self):
        from athena.modules.revive import script
        self.hand()
        again = script.resumed(self.launched(), NAME, "0242ef1e")
        self.assertIn("--resume 0242ef1e", again)
        self.assertNotIn("teleport", again)

    def test_fresh_starts_from_the_brief_and_a_summary(self):
        out, _ = self.hand(fresh=True)
        self.assertEqual(out["conversation"], "fresh")
        self.assertNotIn("--teleport", self.launched())
        summary = handover.session_file(NAME).read_text()
        for words in ("Fix the thing", "The thing is fixed.", "`Bash` {\"command\":\"make check\"}"):
            self.assertIn(words, summary)
        self.assertNotIn("a very long log", summary)
        self.assertIn("did not come with you", handover.note_file(NAME).read_text())

    def test_a_teleport_that_fails_falls_back_to_the_summary(self):
        def started(backend, record, timeout):
            if "--teleport" in self.launched():
                raise spawn.SpawnError("Claude did not start: cloud sessions are off")
            return "ready", None
        with mock.patch.object(spawn, "_wait_started", started):
            out, lines = self.hand()
        self.assertEqual(out["conversation"], "fresh")
        self.assertIn("teleport failed", lines[-2])
        self.assertIn("did not come with you", handover.note_file(NAME).read_text())
        self.assertTrue(ledger.get(NAME)["block"])

    def test_it_stays_on_its_branch_if_teleport_switches(self):
        def started(backend, record, timeout):
            git(record["path"], "switch", "-q", "-c", "claude/some-words")
            return "ready", None
        with mock.patch.object(spawn, "_wait_started", started):
            out, _ = self.hand()
        self.assertEqual(git(out["path"], "branch", "--show-current"), BRANCH)


class PushWait(Handover):
    def ask(self, nonce):
        return handover.ask_text(NAME, BRANCH, nonce, _cloudwork.setup_command(self.repo_path, NAME, BRANCH, late=True))

    def untouched(self):
        worker = ledger.get(NAME)
        self.assertEqual((worker["cloud"], worker["cloud_session"], worker["state"], worker["path"]), (True, SESSION, "live", None))
        self.assertFalse(spawn.worktree_path(self.repo_path, BRANCH).exists())
        self.assertEqual(self.begun, [])

    def test_a_moved_head_with_its_record_ends_the_wait(self):
        nonce, naps = "n1", []
        _cloudwork.publish(self.repo_path)
        returns = _cloudwork.Returns(SESSION, nonce)
        returns.begin()
        before = git(self.origin, "rev-parse", BRANCH)

        def nap(seconds):
            naps.append(seconds)
            if len(naps) == 2:
                (self.vm / "fix.py").write_text("x\n")
                self.cloud_hears({}, self.ask(nonce))
        record, _ = handover.wait_for_push(self.repo_path, NAME, BRANCH, returns, 60, URL, sleep=nap)
        self.assertEqual(len(naps), 2)
        self.assertEqual(record["head"], git(self.origin, "rev-parse", BRANCH))
        self.assertNotEqual(record["head"], before)

    def test_no_push_times_out_and_says_where_to_look(self):
        self.obeys = False
        with self.assertRaisesRegex(UserError, f"did not finish its push in .*still at .*never came.*still a cloud worker.*{URL}"):
            self.hand()
        self.untouched()

    def test_events_that_cant_be_read_refuse_it_before_the_worker_is_asked(self):
        self.session.trouble = "Session not found"
        with self.assertRaisesRegex(UserError, "can't be read, so nothing was asked of it: Session not found"):
            self.hand()
        self.assertEqual(self.told, [])
        self.untouched()

    def test_with_nobody_to_commit_as_it_is_refused_before_the_worker_is_asked(self):
        for key in HUMAN:
            git(self.repo_path, "config", "--unset", f"user.{key}")
        with mock.patch.dict(os.environ, GIT_CONFIG_NOSYSTEM="1"), self.assertRaisesRegex(UserError, "whose name to commit under"):
            self.hand()
        self.assertEqual(self.told, [])
        self.untouched()

    def test_what_came_through_damaged_is_said_and_never_taken(self):
        real = self.session.printed
        self.session.printed = lambda text, code=0: real(re.sub(r"(ATHENA-HANDOVER \w+ \w+ 1/\d+ .{40}).", r"\1+", text) if "1/" in text else text, code)
        with self.assertRaisesRegex(UserError, "came through damaged"):
            self.hand()
        self.untouched()

    def test_a_file_too_large_to_come_is_not_left_behind_unsaid(self):
        (self.vm / ".athena").mkdir()
        (self.vm / ".athena" / "film.mp4").write_bytes(random.Random(1).randbytes(200_000))
        with self.assertRaisesRegex(UserError, r"still has files in \.athena/, too large to come over its session: \.athena/film\.mp4"):
            self.hand()
        self.untouched()
        self.final = " --rest-is-temporary"
        out, lines = self.hand(temporary=[".athena/film.mp4"])
        self.assertIn("1 confirmed temporary", lines[2])
        self.assertEqual(out["left_in_cloud"], [".athena/film.mp4"])

    def test_an_earlier_handovers_record_does_not_count(self):
        _cloudwork.publish(self.repo_path)
        self.cloud_hears({}, self.ask("earlier"))
        self.assertIn("ATHENA-HANDOVER earlier", self.asked[-1].stdout)
        self.obeys = False
        with self.assertRaisesRegex(UserError, "never came"):
            self.hand()

    def test_a_push_after_the_record_is_not_taken(self):
        def hears(worker, text, timeout=None):
            self.cloud_hears(worker, text)
            self.in_vm(f"git commit -q --allow-empty -m more; git push -q origin HEAD:{BRANCH}")
        with mock.patch.object(cloud, "send", hears), self.assertRaisesRegex(UserError, "it pushed again"):
            self.hand()
        self.untouched()

    def test_a_file_outside_the_folder_stops_it_until_moved(self):
        stray = self.vm_home / "research.md"
        stray.write_text("work\n")
        with self.assertRaisesRegex(UserError, "still has files outside its work folder: .*research.md"):
            self.hand()
        self.untouched()
        stray.rename(self.vm / ".athena" / "research.md")
        out, _ = self.hand()
        self.assertEqual((Path(out["path"]) / ".athena" / "research.md").read_text(), "work\n")

    def test_what_it_calls_temporary_needs_a_confirmation_here(self):
        stray = self.vm_home / "scratch.txt"
        stray.write_text("x\n")
        self.final = " --rest-is-temporary"
        with self.assertRaisesRegex(UserError, "(?s)would be lost, outside its work folder.*scratch.txt.*--temporary"):
            self.hand()
        self.untouched()
        out, lines = self.hand(temporary=[str(stray)])
        self.assertIn("1 confirmed temporary", lines[2])


    def test_files_git_ignores_and_secret_names_are_not_left_behind_unsaid(self):
        (self.vm / ".git" / "info" / "exclude").write_text("notes/\nbuild/\n")
        for path in ("notes/report.md", "build/out.js", ".athena/api.key"):
            (self.vm / path).parent.mkdir(exist_ok=True)
            (self.vm / path).write_text("x\n")
        with self.assertRaisesRegex(UserError, r"still has files in its checkout, .*: notes/, \.athena/api\.key\."):
            self.hand()
        self.untouched()
        self.final = " --rest-is-temporary"
        with self.assertRaisesRegex(UserError, "(?s)would be lost, in its checkout.*notes/"):
            self.hand(temporary=[".athena/api.key"])
        out, lines = self.hand(temporary=[".athena/api.key", "notes"])
        self.assertIn("2 confirmed temporary", lines[2])
        self.assertEqual(out["left_in_cloud"], ["notes/", ".athena/api.key", "build/"])

    def test_a_folder_of_many_files_is_confirmed_as_one(self):
        for n in range(250):
            (self.vm_home / "probe" / f"d{n % 5}").mkdir(parents=True, exist_ok=True)
            (self.vm_home / "probe" / f"d{n % 5}" / f"{n}.txt").write_text("x\n")
        self.final = " --rest-is-temporary"
        with self.assertRaisesRegex(UserError, f"{self.vm_home}/probe/d4/\n"):
            self.hand()
        self.assertEqual(self.hand(temporary=[f"{self.vm_home}/probe"])[0]["conversation"], "teleported")


class Archive(Handover):
    def test_a_handover_prints_the_link_once_the_local_one_is_up(self):
        out, lines = self.hand()
        self.assertEqual(len(self.begun), 1)
        self.assertIn(URL, out["archive"])
        self.assertIn(f"archive it at {URL}", lines[-1])

    def test_a_retire_of_a_cloud_worker_stops_it_and_prints_the_link(self):
        shown = io.StringIO()
        with contextlib.redirect_stdout(shown):
            retire._run(argparse.Namespace(name=NAME, force=False, keep_worktree=False, json=False))
        self.assertEqual(self.told, [cloud.STOP])
        self.assertIn(f"archive it at {URL}", shown.getvalue())

    def test_a_retire_goes_through_when_the_session_cannot_be_told(self):
        with mock.patch.object(cloud, "send", side_effect=cloud.CloudError("archived")):
            out = retire.retire(caps.CTX, NAME)
        self.assertEqual((ledger.get(NAME)["state"], out["stop_failed"]), ("retired", "archived"))

    def test_a_worker_that_reported_is_not_woken_to_be_stopped(self):
        store.write_json(store.path("workers", f"{NAME}.json"), {"name": NAME, "state": "done", "ts": 1.0})
        retire.retire(caps.CTX, NAME)
        self.assertEqual(self.told, [])


class Failure(Handover):
    def test_a_claude_that_wont_start_puts_the_cloud_worker_back(self):
        before = ledger.get(NAME)
        with mock.patch.object(spawn, "_wait_started", side_effect=spawn.SpawnError("Claude did not start")):
            with self.assertRaisesRegex(UserError, "It is still a cloud worker"):
                self.hand()
        now = ledger.get(NAME)
        for key in ("cloud", "session_url", "cloud_session", "path", "backend", "model", "space", "block", "cloud_pane", "state"):
            self.assertEqual(now.get(key), before.get(key), key)
        hook = store.read_dict(store.path("workers", f"{NAME}.json"))
        self.assertEqual((hook["state"], hook["event"], hook["cloud_url"]), ("working", "cloud", URL))
        self.assertFalse(spawn.worktree_path(self.repo_path, BRANCH).exists())

    def test_a_setup_that_runs_out_of_time_puts_it_back_too(self):
        with mock.patch.object(spawn, "_run_setup", side_effect=subprocess.TimeoutExpired("sh", 1800)):
            with self.assertRaisesRegex(UserError, "timed out.*still a cloud worker"):
                self.hand()
        worker = ledger.get(NAME)
        self.assertEqual((worker["cloud"], worker["path"]), (True, None))
        self.assertFalse(spawn.worktree_path(self.repo_path, BRANCH).exists())
        self.assertEqual(self.hand()[0]["conversation"], "teleported", "and it can be handed over again")

    def test_the_watch_never_takes_our_own_close_for_the_humans(self):
        """The watch looks the moment a window is closed: when teleport fails, and when nothing starts at all."""
        told, close = [], agents.close

        def closed(backend, record):
            close(backend, record)
            closes = watch.Closes(backend)
            for event in backend.events():
                closes.take(event)
            for later in (3, 60):
                told.extend(watch.step(caps.CTX, {}, 0, watch.Dedupe(), now=time.time() + later, closes=closes)[2])
        for fails in (lambda script: "--teleport" in script, lambda script: True):
            def started(backend, record, timeout, fails=fails):
                if fails(self.launched()):
                    raise spawn.SpawnError("Claude did not start")
                return "ready", None
            with mock.patch.object(spawn, "_wait_started", started), mock.patch.object(agents, "close", closed), \
                    contextlib.suppress(UserError):
                self.hand()
            worker = ledger.get(NAME)
            self.assertEqual((worker["state"], worker.get("closed_by_human"), worker.get("retiring")), ("live", None, None))
            self.assertEqual([line.text for line in told if "closed in Rex" in line.text], [])
            ledger.append("update", NAME, cloud=True, cloud_session=SESSION, session_url=URL, space=None, window=None, block=None, path=None)
            if worker.get("path"):
                git(self.repo_path, "worktree", "remove", "--force", worker["path"])

    def test_a_local_branch_ahead_of_origins_is_never_moved_back(self):
        git(self.repo_path, "branch", BRANCH, f"origin/{BRANCH}")
        tree = self.tmp / "other"
        git(self.repo_path, "worktree", "add", "-q", str(tree), BRANCH)
        git(tree, "commit", "-q", "--allow-empty", "-m", "only here")
        head = git(tree, "rev-parse", "HEAD")
        git(self.repo_path, "worktree", "remove", "--force", str(tree))
        with self.assertRaisesRegex(UserError, "ahead of the"):
            self.hand()
        self.assertEqual(git(self.repo_path, "rev-parse", BRANCH), head)
        self.assertTrue(ledger.get(NAME)["cloud"])

    def test_a_local_worker_and_a_missing_one_are_refused(self):
        with self.assertRaisesRegex(UserError, "no live worker"):
            handover.handover(caps.CTX, "nobody")
        self.hand()
        with self.assertRaisesRegex(UserError, "not a cloud worker"):
            self.hand()

    def test_the_local_cap_holds(self):
        self.write_config(worktree_root=str(self.tmp / "trees"), rex={"max_workers": 0, "hard_cap": 0})
        with self.assertRaisesRegex(UserError, "hard cap is 0"):
            self.hand()
        self.assertEqual(self.told, [])


class Help(Handover):
    def test_the_help_names_each_step(self):
        out = self.cli("handover", "--help")
        self.assertEqual(out.returncode, 0, out.stderr)
        for step in range(1, 8):
            self.assertIn(f"  {step}. ", out.stdout)
