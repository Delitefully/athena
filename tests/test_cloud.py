"""Cloud workers (`athena spawn --cloud`): a Claude Code cloud session on the branch, pushed first, instead of a worktree and a
window. Its report is the last commit on its branch, its messages go through `claude -p --cloud`, and its retire leaves the branch."""
import argparse
import contextlib
import io
import json
import os
import re
import shlex
import sys
import textwrap
import time
from unittest import mock

from harness import Case, git, spawn_record

from athena.caps import _cloudevents, _cloudwork, board, cloud, install, retire, sessions, spawn, status, watch
from athena.caps.dash.state import fold_ledger
from athena.cli import UserError
from athena.kernel import caps, config, gitops, ledger, store

NAME = "c"
BRANCH = "t/c"
URL = "https://claude.ai/code/session_01AbCdEf"
ENV = "ccpool_01AbCdEf"
BRIEF = "GOAL: Fix the thing.\nSCOPE: one file\nACCEPTANCE:\n- The thing is fixed\nVERIFY: make check\nFORBIDDEN: merging\n"
GOAL = "C is done when the thing is fixed, make check passes, and a report is filed."


def _report_message(status="DONE", verify="make check -> pass", **more):
    body = {"status": status, "verify": verify, "decisions": [], "concerns": [], "summary": "fixed it", **more}
    return ["-m", f"athena report: {status}", "-m", "ATHENA-REPORT " + json.dumps(body)]


def github_says(case, visibility):
    """`gh repo view` answers with this visibility, or fails when it is None."""
    script = case.stubs / "gh"
    answer = f"echo {visibility}" if visibility else "echo 'not signed in' >&2; exit 1"
    script.write_text(f'#!/bin/sh\necho "gh $*" >> "$ATHENA_WORLD_CALLS"\n[ "$1 $2" = "repo view" ] && {{ {answer}; }}\nexit 0\n')
    script.chmod(0o755)


def frames(shown) -> list:
    """What a pane drew, one text per redraw, its styles aside."""
    return [re.sub(r"\x1b\[[0-9;]*[mKJ]", "", part) for part in shown.getvalue().split("\x1b[H") if part and part != "\x1b[2J"]


class FakeFeed:
    trouble, loaded = None, True

    def __init__(self):
        self.started = self.stopped = 0

    def shown(self):
        return [{"kind": "call", "what": "Claude calls Bash", "at": "2026-12-31 09:30", "text": '{"command":"make check"}'}]

    def start(self):
        self.started += 1

    def stop(self, wait=5):
        self.stopped += wait > 0


class Cloud(Case):
    def setUp(self):
        super().setUp()
        self.repo_path = self.repo()
        self.origin = self.repo_path.parent / "origin.git"
        self.log = self.tmp / "claude.log"
        fake = self.stubs / "fake-claude"
        fake.write_text('#!/bin/sh\n'
                        'echo "cwd $(git -C "$PWD" branch --show-current)" >> "$CLOUD_LOG"\n'
                        'for a in "$@"; do printf "arg %s\\n" "$a" >> "$CLOUD_LOG"; done\n'
                        '[ -n "$CLOUD_FAIL" ] && { echo "not signed in" >&2; exit 1; }\n'
                        'if [ "$1" = "-p" ]; then echo \'{"ok":true,"session_id":"session_01AbCdEf"}\'; exit 0; fi\n'
                        # as the real one: a new session needs a terminal, and it draws on it
                        '[ -t 0 ] && [ -t 1 ] || { echo "Error: --cloud requires an interactive terminal." >&2; exit 1; }\n'
                        '[ -n "$CLOUD_TRUST" ] && { echo "Is this a project you created or one you trust?"; sleep 30; }\n'
                        'printf "\\033[?25l\\033[1mCreated cloud session:\\033[22m %s\\r\\n" "${CLOUD_TITLE:-Fix the thing}"\n'
                        f'printf "View: \\033[4m{URL}?from=cli&m=0\\033[24m\\r\\n"\n'
                        # a helper left behind, or the whole of it still running with its terminal let go
                        '[ -n "$CLOUD_LEFT" ] && { sleep 30 </dev/null >/dev/null 2>&1 & echo $! > "$CLOUD_LEFT"; }\n'
                        '[ -n "$CLOUD_LINGER" ] && { echo $$ > "$CLOUD_LINGER"; exec sleep 30 </dev/null >/dev/null 2>&1; }\n'
                        'exit 0\n')
        fake.chmod(0o755)
        os.environ.update(ATHENA_CLAUDE=str(fake), CLOUD_LOG=str(self.log))
        config.reset()
        self.brief = self.tmp / "brief.md"
        self.brief.write_text(BRIEF)
        github_says(self, "PRIVATE")
        self.github = mock.patch.object(gitops, "github_slug", return_value="acme/web")
        self.github.start()
        self.addCleanup(self.github.stop)
        cloud._looked.clear()

    def launch(self, name=NAME, branch=BRANCH, **more):
        fields = {"brief_path": str(self.brief), "goal": GOAL, "fetch": False, "cloud": True, **more}
        return spawn.spawn(caps.CTX, self.repo_path, branch, name, **fields)

    def said(self) -> str:
        return self.log.read_text() if self.log.exists() else ""

    def push_commits(self, *messages, branch=BRANCH):
        """Commits on origin's branch, as the cloud session pushes them: each a list of `git commit` message arguments."""
        clone = self.tmp / "cloud-clone"
        if not clone.exists():
            git(self.tmp, "clone", "-q", str(self.origin), str(clone))
        git(clone, "fetch", "-q", "origin")
        git(clone, "checkout", "-q", "-B", branch, f"origin/{branch}")
        for message in messages:
            git(clone, "commit", "-q", "--allow-empty", *message)
        git(clone, "push", "-q", "origin", f"HEAD:{branch}")
        return git(clone, "rev-parse", "HEAD")


class Launch(Cloud):
    def test_it_pushes_the_branch_and_starts_claude_cloud_there_with_the_brief_and_goal(self):
        out = self.launch()
        self.assertTrue(out["cloud"])
        self.assertEqual(out["session_url"], URL)
        self.assertIn("local files", out["warning"])
        log = self.said()
        self.assertIn(f"cwd {BRANCH}", log, "claude --cloud ran in a checkout of the branch")
        self.assertIn("arg --cloud", log)
        for words in ("Fix the thing.", GOAL, f"git push origin HEAD:{BRANCH}", "ATHENA-REPORT", "gh api repos/acme/web/pulls"):
            self.assertIn(words, log)
        self.assertTrue(gitops.ok(self.origin, "show-ref", "--verify", "--quiet", f"refs/heads/{BRANCH}"))
        worktrees = gitops.git(self.repo_path, "worktree", "list", "--porcelain")
        self.assertEqual(worktrees.count("worktree "), 1, "the launch's own checkout is gone")
        self.assertFalse(gitops.ok(self.repo_path, "show-ref", "--verify", "--quiet", f"refs/heads/{BRANCH}"),
                         "and so is the local branch it made")
        record = ledger.get(NAME)
        self.assertEqual((record["state"], record["cloud"], record["session_url"], record["cloud_session"], record["path"]),
                         ("live", True, URL, "session_01AbCdEf", None))
        self.assertEqual(store.read_dict(store.path("workers", f"{NAME}.json"))["state"], "working")

    def test_an_existing_branch_on_origin_is_used_as_it_is(self):
        git(self.repo_path, "push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}")
        git(self.repo_path, "fetch", "-q", "origin")
        self.launch()
        self.assertIn(f"cwd {BRANCH}", self.said())

    def test_it_does_not_count_against_this_macs_budget(self):
        os.environ["ATHENA_BUDGET_FAKE"] = "5,1,100.0"
        with self.assertRaisesRegex(UserError, "no room"):
            spawn.spawn(caps.CTX, self.repo_path, "t/l", "l", prompt="hi", fetch=False, timeout=0.1)
        self.assertTrue(self.launch()["cloud"])

    def test_local_workers_at_their_cap_leave_room_for_a_cloud_one(self):
        self.write_config(rex={"max_workers": 1, "hard_cap": 1})
        spawn_record("other", self.tmp / "nowhere", self.repo_path)
        self.assertTrue(self.launch()["cloud"])
        with self.assertRaisesRegex(UserError, "the hard cap is 1, and 1 local workers are live"):
            spawn.spawn(caps.CTX, self.repo_path, "t/l", "l", prompt="hi", fetch=False, timeout=0.1)

    def test_a_cloud_worker_takes_no_local_slot(self):
        self.write_config(rex={"max_workers": 1, "hard_cap": 1})
        self.launch()
        spawn._check_capacity("l", False)
        spawn_record("other", self.tmp / "nowhere", self.repo_path)
        with self.assertRaisesRegex(UserError, "the hard cap is 1"):
            spawn._check_capacity("l", False)

    def test_cloud_workers_have_a_limit_of_their_own(self):
        self.assertEqual(config.rex("cloud_workers"), 40)
        self.write_config(rex={"cloud_workers": 1})
        self.launch()
        for force in (False, True):
            with self.assertRaisesRegex(UserError, "the cloud limit is 1, and 1 cloud workers are live"):
                self.launch(name="d", branch="t/d", force=force)
        self.assertIsNone(ledger.get("d"))

    def test_what_a_cloud_session_cant_take_is_refused_before_anything_is_made(self):
        for more, words in (({"agent": "pi"}, "agent pi"), ({"ultracode": True}, "ultracode"),
                            ({"goal": None, "brief_path": None}, "needs --goal")):
            with self.subTest(more=more), self.assertRaisesRegex(UserError, words):
                self.launch(**more)
        self.assertIsNone(ledger.get(NAME))
        self.assertEqual(self.said(), "")

    def test_an_origin_off_github_is_refused(self):
        self.github.stop()
        try:
            with self.assertRaisesRegex(UserError, "origin on GitHub"):
                self.launch()
        finally:
            self.github.start()

    def test_a_failed_claude_cloud_fails_the_launch_and_leaves_no_checkout(self):
        os.environ["CLOUD_FAIL"] = "1"
        with self.assertRaisesRegex(UserError, "exited 1: .*not signed in"):
            self.launch()
        self.assertEqual(ledger.get(NAME)["state"], "failed")
        self.assertEqual(gitops.git(self.repo_path, "worktree", "list", "--porcelain").count("worktree "), 1)

    def test_a_trust_prompt_fails_the_launch_at_once(self):
        os.environ["CLOUD_TRUST"] = "1"
        begun = time.monotonic()
        with self.assertRaisesRegex(UserError, "trust prompt"):
            self.launch()
        self.assertLess(time.monotonic() - begun, 20)
        self.assertEqual(ledger.get(NAME)["state"], "failed")

    def test_a_session_whose_title_speaks_of_trust_is_launched(self):
        os.environ["CLOUD_TITLE"] = "Check a folder is one you trust"
        self.assertEqual(self.launch()["session_url"], URL)

    def gone(self, pidfile) -> bool:
        pid = int(pidfile.read_text())
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.1)
        return False

    def test_one_that_lets_go_of_its_terminal_but_keeps_running_is_killed(self):
        os.environ["CLOUD_LINGER"] = str(self.tmp / "linger.pid")
        begun = time.monotonic()
        with mock.patch.object(cloud, "EXIT_WAIT", 1):
            out = self.launch()
        self.assertLess(time.monotonic() - begun, 20)
        self.assertEqual(out["session_url"], URL, "it made its session before it hung, so the launch stands")
        self.assertTrue(self.gone(self.tmp / "linger.pid"))

    def test_one_that_hangs_before_its_session_fails_the_launch(self):
        os.environ["CLOUD_LINGER"] = str(self.tmp / "linger.pid")
        with mock.patch.object(cloud, "EXIT_WAIT", 1), mock.patch.object(cloud, "session_of", return_value=(None, None)):
            with self.assertRaisesRegex(UserError, "kept running"):
                self.launch()
        self.assertTrue(self.gone(self.tmp / "linger.pid"))

    def test_what_it_leaves_running_after_it_exits_is_killed(self):
        os.environ["CLOUD_LEFT"] = str(self.tmp / "left.pid")
        self.assertEqual(self.launch()["session_url"], URL)
        self.assertTrue(self.gone(self.tmp / "left.pid"))

    def test_the_cli_warns_about_local_only_resources(self):
        args = mock.Mock(json=False)
        args.name = NAME
        with mock.patch("sys.stdout") as out, mock.patch("sys.stderr") as err:
            spawn._say_cloud(args, self.launch())
        said_out = "".join(c.args[0] for c in out.write.call_args_list)
        said_err = "".join(c.args[0] for c in err.write.call_args_list)
        self.assertIn("VPN-only hosts", said_err)
        self.assertIn(URL, said_out)

    def test_an_environment_goes_to_claude_cloud_and_on_record(self):
        out = self.launch(environment=ENV)
        args = [line[4:] for line in self.said().splitlines() if line.startswith("arg ")]
        self.assertEqual(args[0], "--cloud")
        self.assertEqual(args[2:], ["--permission-mode", "auto", "--model", "opus", "--effort", "high", "--environment", ENV],
                         "the task first, then its permission mode, its model and effort, then the environment it runs on")
        self.assertEqual((out["environment"], ledger.get(NAME)["environment"]), (ENV, ENV))

    def test_the_session_starts_in_auto_mode(self):
        self.launch()
        args = [line[4:] for line in self.said().splitlines() if line.startswith("arg ")]
        self.assertEqual(args[0], "--cloud")
        self.assertEqual(args[2:4], ["--permission-mode", "auto"], "no one is there to answer a prompt, so it starts in auto mode")
        self.assertEqual(cloud.launch_argv("task")[-2:], ["--permission-mode", "auto"])

    def test_it_runs_on_athenas_configured_model_and_effort(self):
        """Seen live: with neither passed, a cloud session runs on a default of Claude Code's own."""
        self.write_config(model="fable", effort="xhigh")
        self.launch()
        self.assertIn("arg --model\narg fable\narg --effort\narg xhigh\n", self.said())
        self.assertEqual((ledger.get(NAME)["model"], ledger.get(NAME)["effort"]), ("fable", "xhigh"))

    def test_a_model_and_effort_given_at_the_launch_win(self):
        self.launch(model="sonnet", effort="low")
        self.assertIn("arg --model\narg sonnet\narg --effort\narg low\n", self.said())
        self.assertEqual((ledger.get(NAME)["model"], ledger.get(NAME)["effort"]), ("sonnet", "low"))

    def test_without_an_environment_none_is_passed_or_recorded(self):
        self.launch()
        self.assertNotIn("arg --environment", self.said())
        self.assertNotIn("environment", ledger.get(NAME))

    def test_an_environment_without_cloud_is_refused_before_anything_is_made(self):
        with self.assertRaisesRegex(UserError, "--environment needs --cloud"):
            spawn.spawn(caps.CTX, self.repo_path, "t/l", "l", prompt="hi", fetch=False, timeout=0.1, environment=ENV)
        self.assertIsNone(ledger.get("l"))
        out = self.cli("spawn", "--repo", str(self.repo_path), "--branch", "t/l", "--name", "l", "--prompt", "hi",
                       "--environment", ENV)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("--environment needs --cloud", out.stderr)
        self.assertIsNone(ledger.get("l"))

    def test_an_environment_that_is_no_id_is_refused_before_anything_is_made(self):
        for bad in ("", " ", "-x", "--model", "ccpool_01 x", "ccpool_01\n", "ccpool/01"):
            with self.subTest(environment=bad), self.assertRaisesRegex(UserError, "--environment .* is not an environment id"):
                self.launch(environment=bad)
        self.assertIsNone(ledger.get(NAME))
        self.assertEqual(self.said(), "")
        self.assertFalse(gitops.ok(self.origin, "show-ref", "--verify", "--quiet", f"refs/heads/{BRANCH}"), "no branch was pushed")

    def test_the_cli_refuses_an_empty_or_option_like_environment(self):
        for bad in ("", "-x"):
            with self.subTest(environment=bad):
                out = self.cli("spawn", "--cloud", "--repo", str(self.repo_path), "--branch", BRANCH, "--name", NAME, "--prompt", "hi",
                               f"--environment={bad}")
                self.assertNotEqual(out.returncode, 0)
                self.assertIn(f"--environment {bad!r} is not an environment id", out.stderr)
        self.assertIsNone(ledger.get(NAME))

    def test_an_empty_environment_without_cloud_is_refused_too(self):
        with self.assertRaisesRegex(UserError, "--environment needs --cloud"):
            spawn.spawn(caps.CTX, self.repo_path, "t/l", "l", prompt="hi", fetch=False, timeout=0.1, environment="")
        self.assertIsNone(ledger.get("l"))

    def test_spawn_help_says_which_environments_work(self):
        out = self.cli("spawn", "--help")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("--environment", out.stdout)
        self.assertIn("Aself-hostedid(ccpool_...)ispassedto`claude--cloud--environment`;anAnthropic-hostedone(env_...)issetasthelaunchfolder'sdefault", "".join(out.stdout.split()), "however argparse wraps it")

    def test_the_cli_names_the_environment_it_runs_on(self):
        args = mock.Mock(json=False)
        args.name = NAME
        with mock.patch("sys.stdout") as out, mock.patch("sys.stderr"):
            spawn._say_cloud(args, self.launch(environment=ENV))
        self.assertIn(f"on environment {ENV}", "".join(c.args[0] for c in out.write.call_args_list))

    def test_local_workers_are_launched_as_before(self):
        spawn.spawn(caps.CTX, self.repo_path, "t/l", "l", prompt="hi", fetch=False, timeout=0.1)
        record = ledger.get("l")
        self.assertNotIn("cloud", record)
        self.assertTrue(record.get("space"))
        self.assertEqual(self.said(), "")


class Reports(Cloud):
    def setUp(self):
        super().setUp()
        self.launch()
        self.pr = mock.patch.object(cloud, "_open_pr", return_value="https://github.com/acme/web/pull/7")
        self.pr.start()
        self.addCleanup(self.pr.stop)

    def look(self):
        return cloud.look(NAME, ledger.get(NAME))

    def row(self):
        return status.collect([NAME])[0]

    def test_a_report_commit_at_the_tip_reads_as_a_local_report(self):
        head = self.push_commits(["-m", "the fix"], _report_message())
        self.look()
        r = self.row()
        self.assertEqual((r["state"], r["report"]["status"], r["report"]["head"], r["report"]["pr"]),
                         ("done", "DONE", head, "https://github.com/acme/web/pull/7"))
        self.assertEqual(r["summary"], "fixed it")
        detail = "\n".join(status._detail(r))
        self.assertIn("[cloud]", detail)
        self.assertIn(f"cloud session {URL}", detail)
        self.assertIn("verify: make check -> pass", detail)

    def test_a_commit_after_the_report_means_it_works_again(self):
        self.push_commits(_report_message("BLOCKED", "make check -> fail", concerns=["which API?"]))
        self.look()
        self.assertEqual(self.row()["state"], "blocked")
        self.push_commits(["-m", "more work"])
        self.look()
        r = self.row()
        self.assertEqual((r["state"], r["report"]), ("working", None))
        self.assertEqual(r["last_report"]["status"], "BLOCKED")

    def test_a_report_already_on_the_default_branch_is_not_this_workers(self):
        self.push_commits(_report_message(), branch="main")
        git(self.tmp / "cloud-clone", "push", "-q", "--force", "origin", f"main:{BRANCH}")
        git(self.repo_path, "fetch", "-q", "origin")
        self.look()
        self.assertEqual((self.row()["state"], self.row()["report"]), ("working", None))

    def test_a_done_is_held_to_the_gates_rules(self):
        self.push_commits(_report_message(verify="make check -> fail"))
        self.look()
        r = self.row()
        self.assertEqual((r["state"], r["report"]), ("idle-unreported", None))
        self.assertIn("passing VERIFY", r["summary"])

    def test_a_done_without_an_open_pr_waits_for_one(self):
        self.pr.stop()
        with mock.patch.object(cloud, "_open_pr", return_value=None):
            self.push_commits(_report_message())
            self.look()
            self.assertEqual(self.row()["state"], "idle-unreported")
        self.pr.start()
        self.look()  # the same tip, read again because its PR wasn't seen
        self.assertEqual(self.row()["state"], "done")

    def test_a_worker_with_no_pr_needs_none(self):
        ledger.append("update", NAME, no_pr=True)
        self.pr.stop()
        with mock.patch.object(cloud, "_open_pr", return_value=None):
            self.push_commits(_report_message())
            self.look()
        self.pr.start()
        self.assertEqual(self.row()["state"], "done")

    def test_the_watch_tells_it_as_it_tells_a_local_report(self):
        now = time.time()
        before = watch.snapshot(caps.CTX, {}, now, fetch=False)
        self.push_commits(_report_message())
        cloud.tick(caps.CTX, now)
        after = watch.snapshot(caps.CTX, before, now + 1, fetch=False)
        lines = watch.diff(before, after)
        self.assertIn(watch.Line(f"{NAME} report DONE", "wake", NAME, after[NAME]["told"] or lines[-1].key), lines)

    def test_the_watch_fetches_a_branch_at_most_once_a_minute(self):
        now = time.time()
        cloud.tick(caps.CTX, now)
        self.push_commits(_report_message())
        cloud.tick(caps.CTX, now + 10)
        self.assertEqual(self.row()["state"], "working")
        cloud.tick(caps.CTX, now + cloud.LOOK_EVERY + 1)
        self.assertEqual(self.row()["state"], "done")


class Messages(Cloud):
    def setUp(self):
        super().setUp()
        self.launch()
        self.log.write_text("")

    def test_send_goes_through_claude_p_cloud(self):
        out = self.cli("send", NAME, "rebase on main, please")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(out.stdout.strip(), "sent")
        args = [line[4:] for line in self.said().splitlines() if line.startswith("arg ")]
        self.assertEqual(args, ["-p", "--cloud", "session_01AbCdEf", "--output-format", "json", "--", "rebase on main, please"])

    def test_nudge_sends_words_and_refuses_a_slash_command(self):
        self.assertEqual(self.cli("nudge", NAME, "carry", "on").returncode, 0)
        refused = self.cli("nudge", NAME, "/goal clear")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("slash command", refused.stdout + refused.stderr)

    def test_keys_and_screen_say_a_cloud_worker_has_no_terminal(self):
        for args in (("keys", NAME, "enter"), ("screen", NAME)):
            out = self.cli(*args)
            self.assertNotEqual(out.returncode, 0)
            self.assertIn("cloud worker", out.stdout + out.stderr)

    def test_a_failed_send_says_so(self):
        out = self.cli("send", NAME, "hi", env={"CLOUD_FAIL": "1"})
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("not signed in", out.stdout + out.stderr)

    def test_amend_with_a_condition_points_at_send(self):
        with self.assertRaisesRegex(UserError, "athena send"):
            spawn.amend(caps.CTX, NAME, "a new goal")


class Retire(Cloud):
    def test_retire_records_it_and_leaves_the_branch(self):
        self.launch()
        before = gitops.git(self.origin, "rev-parse", f"refs/heads/{BRANCH}")
        out = retire.retire(caps.CTX, NAME)
        self.assertEqual((out["cloud"], out["session_url"]), (True, URL))
        self.assertEqual(ledger.get(NAME)["state"], "retired")
        self.assertEqual(gitops.git(self.origin, "rev-parse", f"refs/heads/{BRANCH}"), before)
        self.assertNotIn(NAME, [w["name"] for w in ledger.live()])

    def test_the_cli_says_where_to_archive_the_session(self):
        self.launch()
        out = self.cli("retire", NAME)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("stays on origin", out.stdout)
        self.assertIn(URL, out.stdout)


class Panes(Cloud):
    """Its Rex window: `☁️ <name>` in its repo's session, running `athena cloud-pane <name>`."""

    def fake(self) -> dict:
        return json.loads((self.tmp / "fake.json").read_text())

    def pane_windows(self) -> list:
        """[(space, window, label, argv)] of every window running a cloud pane."""
        return [(space, block["window"], found["windows"].get(block["window"]), block["argv"])
                for space, found in self.fake()["spaces"].items() for block in found["blocks"].values()
                if "cloud-pane" in " ".join(block["argv"])]

    def test_spawn_makes_its_window_with_a_cloud_mark_in_its_repos_session(self):
        out = self.launch()
        [(space, window, label, argv)] = self.pane_windows()
        self.assertEqual(label, f"\u2601\ufe0f {NAME}")
        self.assertEqual(argv[:2], ["/bin/sh", "-c"], "a shell in front, so the tab shows no Python icon")
        self.assertTrue(argv[2].endswith(f"cloud-pane {NAME}; exit $?"), argv[2])
        self.assertIn(f"ATHENA_STATE_DIR={store.state_dir()}", shlex.split(argv[2]))
        self.assertEqual(self.fake()["spaces"][space]["label"], self.repo_path.name, "the repo's own session")
        pane = ledger.get(NAME)["cloud_pane"]
        self.assertEqual((pane["space"], pane["window"]), (space, window))
        self.assertEqual(out["cloud_pane"]["window"], window)
        self.assertIsNone(ledger.get(NAME).get("space"), "the worker itself stays off the Rex record: it has no Claude here")

    def test_a_local_worker_on_the_same_repo_shares_the_session(self):
        self.launch()
        spawn.spawn(caps.CTX, self.repo_path, "t/l", "l", prompt="hi", fetch=False, timeout=0.1)
        self.assertEqual(ledger.get("l")["space"], ledger.get(NAME)["cloud_pane"]["space"])

    def test_the_cli_names_the_window(self):
        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(io.StringIO()):
            spawn._say_cloud(argparse.Namespace(name=NAME, json=False), self.launch())
        self.assertIn(f'its Rex window: "\u2601\ufe0f {NAME}" in {self.repo_path.name}\'s session', said.getvalue())

    def test_a_window_that_cant_be_made_leaves_the_session_launched(self):
        (self.tmp / "fake.json").write_text(json.dumps({"up": False, "n": 0, "spaces": {}, "typed": [], "pressed": []}))
        out = self.launch()
        self.assertEqual(out["session_url"], URL)
        self.assertIn("doctor --fix", out["pane_warning"])
        self.assertEqual(ledger.get(NAME)["state"], "live")

    def test_the_pane_shows_the_session_link_and_its_status(self):
        self.launch()
        out = self.cli("cloud-pane", NAME, "--once")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        for words in (f"\u2601\ufe0f {NAME}  cloud session", f"branch   {BRANCH}", "state    working", "report   none yet",
                      f"session  {URL}", "Enter open in browser", "w live view", "q quit", "every 5s"):
            self.assertIn(words, out.stdout)

    def test_the_pane_shows_the_report_once_it_lands(self):
        self.launch()
        self.push_commits(_report_message("BLOCKED", "make check -> fail", concerns=["needs a key"]))
        cloud.look(NAME, ledger.get(NAME))
        text = cloud.pane_text(NAME)
        for words in ("report   BLOCKED", "verify   make check -> fail", "concern  needs a key"):
            self.assertIn(words, text)

    def test_the_pane_redraws_with_what_changed_and_beats(self):
        self.launch()
        target = store.path("workers", f"{NAME}.json")
        shown = io.StringIO()

        def meanwhile(timeout):
            store.write_json(target, {**store.read_dict(target), "state": "idle-unreported", "summary": "stuck on a test"})
            return None
        ledger.append("update", NAME, cloud_session=None)  # nothing to show live: it opens on the card
        self.assertEqual(cloud.serve_pane(NAME, every=0, out=shown, key_within=meanwhile, rounds=2), 0)
        first, second = frames(shown)
        self.assertIn("working", first)
        self.assertNotIn("stuck on a test", first)
        self.assertIn("idle-unreported", second)
        self.assertIn("stuck on a test", second)
        self.assertTrue(store.path("run", f"cloud-pane-{NAME}.beat").exists())

    def test_it_opens_on_the_session_live_with_the_status_on_top(self):
        self.launch()
        shown, feed = io.StringIO(), FakeFeed()
        cloud.serve_pane(NAME, every=0, out=shown, key_within=lambda timeout: None, feed=feed, rounds=2)
        text = frames(shown)[0]
        for words in (f"\u2601\ufe0f {NAME}", "working", BRANCH, "report  none yet", "c status card", "make check"):
            self.assertIn(words, text)
        self.assertEqual((feed.started, feed.stopped), (1, 1), "its reader never outlives the pane")

    def test_enter_opens_the_session_link_in_the_browser(self):
        self.launch()
        opened, keys, shown = [], iter(["\n", None]), io.StringIO()
        cloud.serve_pane(NAME, every=0, out=shown, key_within=lambda timeout: next(keys), feed=FakeFeed(),
                         opener=lambda url: opened.append(url) or f"opened {url}", rounds=3)
        self.assertEqual(opened, [URL])
        self.assertIn(f"opened {URL}", frames(shown)[-1])

    def test_c_shows_the_card_and_w_the_live_view_again(self):
        self.launch()
        keys, shown, feed = iter(["c", "w", None]), io.StringIO(), FakeFeed()
        cloud.serve_pane(NAME, every=0, out=shown, key_within=lambda timeout: next(keys), feed=feed, rounds=3)
        live, card, again = frames(shown)
        self.assertIn("make check", live)
        self.assertIn(f"session  {URL}", card)
        self.assertNotIn("make check", card)
        self.assertIn("make check", again)
        self.assertEqual(feed.started, 2)

    def test_q_ends_the_pane_and_the_watch_and_doctor_leave_it_closed(self):
        self.launch()
        keys = iter(["q"])
        self.assertEqual(cloud.serve_pane(NAME, every=0, out=io.StringIO(), key_within=lambda timeout: next(keys), feed=FakeFeed()), 0)
        self.assertTrue(cloud.pane_quit(NAME))
        now = time.time() + 3600
        self.assertIsNone(cloud.pane_trouble(caps.CTX.backend, NAME, ledger.get(NAME), now))
        self.assertEqual([c.name for c in cloud.checks(caps.CTX)], [])
        cloud.open_pane(caps.CTX.backend, NAME, ledger.get(NAME))  # opened again: watched again
        self.assertFalse(cloud.pane_quit(NAME))

    def test_the_pane_ends_once_the_worker_is_retired(self):
        self.launch()
        retire.retire(caps.CTX, NAME)
        shown = io.StringIO()
        self.assertEqual(cloud.serve_pane(NAME, every=0, out=shown, key_within=lambda t: self.fail("waited"), feed=FakeFeed()), 0)
        self.assertIn(f"{NAME} is retired", shown.getvalue())

    def test_retire_closes_its_window(self):
        self.launch()
        space = ledger.get(NAME)["cloud_pane"]["space"]
        out = retire.retire(caps.CTX, NAME)
        self.assertNotIn("pane_left_open", out)
        self.assertEqual(self.pane_windows(), [])
        self.assertNotIn(space, self.fake()["spaces"], "its repo's session went with its last window")
        self.assertIsNone(ledger.get(NAME)["cloud_pane"])
        self.assertFalse(store.path("run", f"cloud-pane-{NAME}.beat").exists())

    def test_retire_leaves_a_local_workers_window_in_the_shared_session(self):
        self.launch()
        spawn.spawn(caps.CTX, self.repo_path, "t/l", "l", prompt="hi", fetch=False, timeout=0.1)
        retire.retire(caps.CTX, NAME)
        local = ledger.get("l")
        self.assertEqual(self.pane_windows(), [])
        self.assertIn(local["window"], self.fake()["spaces"][local["space"]]["windows"])

    def test_retire_of_a_worker_whose_window_is_gone_still_retires_it(self):
        self.launch()
        caps.CTX.backend.close_window(cloud._place(ledger.get(NAME)["cloud_pane"]))
        retire.retire(caps.CTX, NAME)
        self.assertEqual(ledger.get(NAME)["state"], "retired")

    def test_retire_with_rex_down_retires_it_and_says_the_window_was_left(self):
        self.launch()
        data = self.fake()
        (self.tmp / "fake.json").write_text(json.dumps({**data, "up": False}))
        out = retire.retire(caps.CTX, NAME)
        self.assertEqual(ledger.get(NAME)["state"], "retired")
        self.assertIn("server_down", out["pane_left_open"])

    def test_closing_its_window_by_hand_never_retires_the_worker(self):
        self.launch()
        pane = ledger.get(NAME)["cloud_pane"]
        self.assertIsNone(watch._worker_of(pane["space"], pane["window"]))

    def test_doctor_makes_a_window_that_is_gone_again(self):
        self.launch()
        old = ledger.get(NAME)["cloud_pane"]
        caps.CTX.backend.close_window(cloud._place(old))
        [check] = [c for c in cloud.checks(caps.CTX) if c.name == f"cloud-pane:{NAME}"]
        self.assertFalse(check.ok)
        self.assertIn("its Rex window is gone", check.detail)
        check.repair()
        [(space, window, label, _)] = self.pane_windows()
        self.assertEqual((label, ledger.get(NAME)["cloud_pane"]["window"]), (f"\u2601\ufe0f {NAME}", window))
        self.assertNotEqual(window, old["window"])
        self.assertEqual([c.name for c in cloud.checks(caps.CTX)], ["cloud-panes"])

    def test_doctors_own_pass_repairs_it(self):
        self.launch()
        caps.CTX.backend.close_window(cloud._place(ledger.get(NAME)["cloud_pane"]))
        from athena.caps import doctor
        health = doctor.run(caps.CTX, fix=True)
        self.assertIn(f"repaired cloud-pane:{NAME}", health["actions"])
        self.assertEqual(len(self.pane_windows()), 1)

    def test_a_pane_a_rex_restart_dropped_comes_back_in_a_new_window(self):
        self.launch()
        old = ledger.get(NAME)["cloud_pane"]
        now = time.time() + cloud.PANE_STALE + 5  # its block is still there, and nothing has beaten since it opened
        cloud.tick(caps.CTX, now)
        new = ledger.get(NAME)["cloud_pane"]
        self.assertNotEqual(new["block"], old["block"])
        [(space, window, _, _)] = self.pane_windows()
        self.assertEqual((space, window), (old["space"], new["window"]), "the old window closed once the new one was on record")

    def test_a_pane_that_beats_is_left_alone(self):
        self.launch()
        old = ledger.get(NAME)["cloud_pane"]
        now = time.time() + cloud.PANE_STALE + 5
        store.path("run", f"cloud-pane-{NAME}.beat").touch()
        os.utime(store.path("run", f"cloud-pane-{NAME}.beat"), (now - 5, now - 5))
        cloud.tick(caps.CTX, now)
        self.assertEqual(ledger.get(NAME)["cloud_pane"]["block"], old["block"])

    def test_a_sleep_is_not_a_stop(self):
        self.launch()
        old = ledger.get(NAME)["cloud_pane"]
        now = time.time() + 600  # ten minutes on the wall clock since it beat, all but a minute of them asleep
        with mock.patch.object(cloud, "_slept", return_value=1000.0):
            cloud.beat(NAME)
        os.utime(store.path("run", f"cloud-pane-{NAME}.beat"), (now - 600, now - 600))
        with mock.patch.object(cloud, "_slept", return_value=1540.0):
            self.assertIsNone(cloud.pane_trouble(caps.CTX.backend, NAME, ledger.get(NAME), now))
            cloud.tick(caps.CTX, now)
        self.assertEqual(ledger.get(NAME)["cloud_pane"]["block"], old["block"])
        with mock.patch.object(cloud, "_slept", return_value=1000.0):  # awake the whole time: stopped
            self.assertEqual(cloud.pane_trouble(caps.CTX.backend, NAME, ledger.get(NAME), now), cloud.STOPPED)

    def test_a_repair_leaves_a_retiring_worker_alone(self):
        self.launch()
        caps.CTX.backend.close_window(cloud._place(ledger.get(NAME)["cloud_pane"]))
        ledger.append("update", NAME, retiring=time.time())
        cloud.open_pane(caps.CTX.backend, NAME, ledger.get(NAME), only_if_needed=True)
        self.assertEqual(self.pane_windows(), [])

    def test_retire_closes_the_window_a_repair_made_meanwhile(self):
        self.launch()
        stale = {**ledger.get(NAME), "name": NAME}  # what retire read before a repair replaced its window
        cloud.open_pane(caps.CTX.backend, NAME, stale)
        cloud.retire(NAME, stale, caps.CTX.backend)
        self.assertEqual(self.pane_windows(), [])
        self.assertIsNone(ledger.get(NAME)["cloud_pane"])

    def refuse_the_push(self, meanwhile=lambda: None):
        """Origin refuses every new branch, as a branch-name rule does, and `meanwhile` runs while the push is under way."""
        hook = self.origin / "hooks" / "update"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\necho 'branch name refused' >&2\nexit 1\n")
        hook.chmod(0o755)
        push = cloud.push_branch

        def slow_push(*args):
            meanwhile()
            return push(*args)
        patch = mock.patch.object(cloud, "push_branch", slow_push)
        patch.start()
        self.addCleanup(patch.stop)

    def doctor_repairs(self):
        """The doctor's pass over a worker still launching: it reads as live with no window on record, so it gets one."""
        [check] = [c for c in cloud.checks(caps.CTX) if c.name == f"cloud-pane:{NAME}"]
        check.repair()
        self.assertEqual(len(self.pane_windows()), 1)
        self.assertTrue(ledger.get(NAME)["cloud_pane"]["window"])

    def test_a_launch_that_fails_closes_the_window_a_repair_made_meanwhile(self):
        spawn.spawn(caps.CTX, self.repo_path, "t/l", "l", prompt="hi", fetch=False, timeout=0.1)
        self.refuse_the_push(self.doctor_repairs)
        with self.assertRaisesRegex(UserError, "branch name refused") as failed:
            self.launch()
        self.assertEqual(self.pane_windows(), [])
        record, local = ledger.get(NAME), ledger.get("l")
        self.assertEqual((record["state"], record["cloud_pane"], record["cleaned"]), ("failed", None, True))
        self.assertNotIn("athena retire", str(failed.exception))
        self.assertIn(local["window"], self.fake()["spaces"][local["space"]]["windows"], "the repo's other windows stay")
        self.assertEqual([c.name for c in cloud.checks(caps.CTX)], [], "and no repair makes it again")

    def test_a_launch_that_fails_before_any_window_was_made_only_fails(self):
        self.refuse_the_push()
        before = self.fake() if (self.tmp / "fake.json").exists() else None
        with self.assertRaisesRegex(UserError, f"^launch of {NAME} failed: .*branch name refused"):
            self.launch()
        self.assertEqual(self.fake() if (self.tmp / "fake.json").exists() else None, before, "Rex was not touched")
        record = ledger.get(NAME)
        self.assertEqual((record["state"], record.get("cloud_pane"), record["cleaned"]), ("failed", None, True))

    def test_a_launch_that_fails_with_rex_down_says_its_window_was_left(self):
        def repaired_then_down():
            self.doctor_repairs()
            (self.tmp / "fake.json").write_text(json.dumps({**self.fake(), "up": False}))
        self.refuse_the_push(repaired_then_down)
        with self.assertRaisesRegex(UserError, f"(?s)branch name refused.*could not be closed.*athena retire {NAME}"):
            self.launch()
        record = ledger.get(NAME)
        self.assertEqual((record["state"], record["cleaned"]), ("failed", False))
        self.assertIn("server down", record["cleanup_error"])
        (self.tmp / "fake.json").write_text(json.dumps({**self.fake(), "up": True}))
        retire.retire(caps.CTX, NAME)
        self.assertEqual(self.pane_windows(), [], "its window was still on record, so retire closes it")

    def test_its_repo_session_is_a_workers_not_an_orphan(self):
        self.launch()
        space = ledger.get(NAME)["cloud_pane"]["space"]
        [row] = [r for r in sessions.classify(caps.CTX.backend.spaces(), ledger.workers(), None) if r["id"] == space]
        self.assertEqual((row["kind"], row["owner"]), ("worker", NAME))


class Marks(Cloud):
    def test_status_board_and_dashboard_mark_it(self):
        self.launch()
        r = status.collect([NAME])[0]
        self.assertIn("[cloud]", status._line(r))
        self.assertIn(f"cloud session {URL}", status._line(r))
        self.assertIn("[cloud]", board.render([r], {}))
        worker = next(w for w in fold_ledger(ledger.events()) if w.name == NAME)
        self.assertTrue(worker.cloud)

    def test_status_of_a_worker_shows_its_environment(self):
        self.launch(environment=ENV)
        out = self.cli("status", NAME)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(f"cloud session {URL}  environment {ENV}", out.stdout)
        self.launch(name="d", branch="t/d")
        self.assertNotIn("environment", "\n".join(status._detail(status.collect(["d"])[0])))

    def test_a_local_row_reads_as_it_did(self):
        spawn_record("l", self.tmp / "nowhere", self.repo_path)
        r = status.collect(["l"])[0]
        self.assertNotIn("[cloud]", status._line(r))
        self.assertNotIn("[cloud]", board.render([r], {}))

    def test_status_counts_local_and_cloud_workers_apart(self):
        self.launch()
        spawn_record("l", self.tmp / "nowhere", self.repo_path)
        spawn_record("m", self.tmp / "nowhere", self.repo_path)
        line = "workers: 2 local (cap 16, hard cap 16), 1 cloud (limit 40)"
        self.assertEqual(status.capacity_line(status.collect()), line)
        out = self.cli("status")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(line, out.stdout)
        self.assertNotIn("workers:", self.cli("status", "l").stdout, "one worker's detail has no totals")

    def test_config_show_lists_the_cloud_limit(self):
        out = self.cli("config", "show")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertRegex(out.stdout, r"cloud_workers\D+40")


class EventsReader(Case):
    """`_cloudevents.Reader` against a stand-in for `claude -p` that answers as cloud/events-mod does: the page in a file, `ok` as the result."""
    def setUp(self):
        super().setUp()
        self.asked = self.tmp / "asked"
        fake = self.stubs / "fake-claude"
        fake.write_text(f"#!{sys.executable}\n" + textwrap.dedent(f"""\
            import json, sys
            log = open({str(self.asked)!r}, "a")
            log.write(json.dumps(sys.argv[1:]) + "\\n")
            for line in sys.stdin:
                request = json.loads(json.loads(line)["message"]["content"])
                log.write(json.dumps(request["ask"]) + "\\n")
                log.flush()
                print("not json")
                print(json.dumps({{"type": "system", "subtype": "init"}}))
                if request["ask"]["session_id"] == "gone":
                    said = "error: Session not found"
                else:
                    open(request["out"], "w").write("[Claude 2026-12-31 09:30 UTC]\\n  hi\\n\\n[no more pages \\u00b7 first a \\u00b7 last b]")
                    said = "ok"
                print(json.dumps({{"type": "result", "result": "Prompt dropped by a hook: " + said}}), flush=True)
            """))
        fake.chmod(0o755)
        os.environ["ATHENA_CLAUDE"] = str(fake)
        config.reset()

    def log(self) -> list:
        return [json.loads(line) for line in self.asked.read_text().splitlines()]

    def test_one_claude_answers_read_after_read_and_ends_with_the_reader(self):
        with _cloudevents.Reader("s1") as reader:
            page = reader.page()
            self.assertEqual(([e["text"] for e in page["events"]], page["last"]), (["hi"], "b"))
            reader.page(after="b", limit=5)
            proc, place = reader.proc, reader.place
        self.assertIsNotNone(proc.poll())
        self.assertFalse(os.path.exists(place))
        argv, first, second = self.log()
        self.assertEqual((argv[0], argv[argv.index("--plugin-dir") + 1]), ("-p", str(_cloudevents.MOD)))
        self.assertEqual((first, second), ({"session_id": "s1", "limit": 100}, {"session_id": "s1", "limit": 5, "after_id": "b"}))

    def test_a_refusal_is_said_and_leaves_no_claude_running(self):
        reader = _cloudevents.Reader("gone")
        with self.assertRaisesRegex(_cloudevents.EventsError, "^Session not found$"):
            reader.page()
        self.assertIsNone(reader.proc)

    def test_a_claude_that_ends_without_an_answer_is_said(self):
        os.environ["ATHENA_CLAUDE"] = "true"
        config.reset()
        with self.assertRaisesRegex(_cloudevents.EventsError, "ended without an answer|Broken pipe"):
            _cloudevents.newest("s1")

    def test_the_mod_and_the_helper_ship_with_a_release(self):
        self.assertIn("cloud", install.releases.SHIP)
        manifest = json.loads((_cloudevents.MOD / "hooks" / "hooks.json").read_text())
        for module in manifest["modules"]:
            self.assertTrue((_cloudevents.MOD / "hooks" / module).is_file(), module)
        self.assertTrue(_cloudwork.HELPER.is_file())


class WorkFolder(Cloud):
    def test_the_workers_own_branch_is_the_only_one_and_nothing_is_committed(self):
        before = set(git(self.origin, "rev-list", "--all").split())
        self.launch()
        refs = dict(reversed(line.split(" ")) for line in git(self.origin, "for-each-ref", "--format=%(objectname) %(refname)").splitlines())
        helper = _cloudwork.helper_ref(self.repo_path)
        self.assertEqual(sorted(refs), sorted(["refs/heads/main", f"refs/heads/{BRANCH}", helper]))
        self.assertFalse(helper.startswith("refs/heads/"))
        self.assertEqual(git(self.origin, "cat-file", "-t", refs[helper]), "blob")
        self.assertEqual(git(self.origin, "cat-file", "blob", refs[helper]), _cloudwork.HELPER.read_text().rstrip())
        self.assertEqual(set(git(self.origin, "rev-list", "--all").split()), before, "no commit of athena's")

    def test_the_first_message_says_the_rule_and_how_to_set_it_up(self):
        self.launch()
        log = self.said()
        for words in ("Keep every work item", f"git fetch -q origin {_cloudwork.helper_ref(self.repo_path)}", "workdir.py setup --name c",
                      "workdir.py outside", '"outside":[]', "Never push another branch."):
            self.assertIn(words, log)
        self.assertNotIn("athena-work", log)
        self.assertNotIn("other branch you may push", log)

    def test_a_later_worker_uses_the_helper_that_is_there(self):
        self.launch()
        with mock.patch.object(gitops, "git", wraps=gitops.git) as asked:
            _cloudwork.publish(self.repo_path)
        self.assertNotIn("push", [call.args[1] for call in asked.call_args_list])

    def test_two_first_workers_at_once_both_launch(self):
        """Seen live: the one whose push came second was refused, though the ref it wanted was there by then."""
        real, seen = gitops.git, []

        def other_first(repo, *args, **more):
            out = real(repo, *args, **more)
            if args[0] == "ls-remote" and not seen:
                seen.append(out)
                blob = real(self.origin, "hash-object", "-w", "--stdin", stdin=_cloudwork.HELPER.read_text())
                real(self.origin, "update-ref", _cloudwork.helper_ref(self.repo_path), blob)
            elif args[0] == "push" and _cloudwork.REFS in args[-1]:
                raise gitops.GitError("cannot lock ref: reference already exists")
            return out
        with mock.patch.object(gitops, "git", other_first):
            _cloudwork.publish(self.repo_path)
        self.assertEqual(seen, [""])

    def test_a_push_that_fails_with_no_helper_there_is_said(self):
        real = gitops.git

        def refused(repo, *args, **more):
            if args[0] == "push":
                raise gitops.GitError("no access")
            return real(repo, *args, **more)
        with mock.patch.object(gitops, "git", refused), self.assertRaisesRegex(gitops.GitError, "no access"):
            _cloudwork.publish(self.repo_path)

    def test_a_public_repo_is_launched_as_no_note_is_pushed_anywhere(self):
        github_says(self, "PUBLIC")
        self.launch()
        self.assertEqual(ledger.get(NAME)["state"], "live")

    def test_a_done_with_files_outside_the_folder_is_not_accepted(self):
        self.launch(no_pr=True)
        self.push_commits(_report_message(outside=["/root/notes.md"]))
        seen = cloud.look(NAME, ledger.get(NAME))
        self.assertEqual((seen["state"], seen["report"]), ("idle-unreported", None))
        self.assertIn("/root/notes.md", seen["summary"])

    def test_a_blocked_one_lists_them_as_a_concern(self):
        self.launch(no_pr=True)
        self.push_commits(_report_message("BLOCKED", outside=["/root/notes.md"]))
        seen = cloud.look(NAME, ledger.get(NAME))
        self.assertEqual(seen["report"]["concerns"], ["written outside its work folder: /root/notes.md"])
