"""Cloud workers (`athena spawn --cloud`): a Claude Code cloud session on the branch, pushed first, instead of a worktree and a
window. Its report is the last commit on its branch, its messages go through `claude -p --cloud`, and its retire leaves the branch."""
import json
import os
import time
from unittest import mock

from harness import Case, git, spawn_record

from athena.caps import board, cloud, retire, spawn, status, watch
from athena.caps.dash.state import fold_ledger
from athena.cli import UserError
from athena.kernel import caps, config, gitops, ledger, store

NAME = "c"
BRANCH = "t/c"
URL = "https://claude.ai/code/session_01AbCdEf"
BRIEF = "GOAL: Fix the thing.\nSCOPE: one file\nACCEPTANCE:\n- The thing is fixed\nVERIFY: make check\nFORBIDDEN: merging\n"
GOAL = "C is done when the thing is fixed, make check passes, and a report is filed."


def _report_message(status="DONE", verify="make check -> pass", **more):
    body = {"status": status, "verify": verify, "decisions": [], "concerns": [], "summary": "fixed it", **more}
    return ["-m", f"athena report: {status}", "-m", "ATHENA-REPORT " + json.dumps(body)]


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
        for more, words in (({"agent": "pi"}, "agent pi"), ({"ultracode": True}, "ultracode"), ({"model": "opus"}, "--model"),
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
        self.assertEqual(args, ["-p", "rebase on main, please", "--cloud", "session_01AbCdEf", "--output-format", "json"])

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


class Marks(Cloud):
    def test_status_board_and_dashboard_mark_it(self):
        self.launch()
        r = status.collect([NAME])[0]
        self.assertIn("[cloud]", status._line(r))
        self.assertIn(f"cloud session {URL}", status._line(r))
        self.assertIn("[cloud]", board.render([r], {}))
        worker = next(w for w in fold_ledger(ledger.events()) if w.name == NAME)
        self.assertTrue(worker.cloud)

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
