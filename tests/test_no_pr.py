"""Work that ends without a PR: the launch says so (`no_pr` in the ledger), so a DONE needs none and its row is finished."""
import os
import subprocess

from harness import BIN, Case, git, spawn_record, store

from athena.caps import brief, hooks, spawn
from athena.caps.dash import state
from athena.caps.dash.state import Hook, PR, Report, Snapshot, Watch, WatchWorker, Worker
from athena.caps.dash.view import build
from athena.cli import UserError
from athena.kernel import caps, ledger

NAME = "w"
NOW = 1791500000
BRIEF = ("GOAL: Measure the thing.\nSCOPE: one page\nACCEPTANCE:\n- The page names the slowest step\nVERIFY: make check\n"
         "FORBIDDEN: {}\nNOTES: {}\n")
NO_PR_GOAL = "W is done when the page is written and a report is filed with athena report."


def written(forbidden="merging", notes="keep it short"):
    return BRIEF.format(forbidden, notes)


class Gate(Case):
    """A live worker on GitHub with no PR open for its branch."""

    def setUp(self):
        super().setUp()
        self.repo_path = self.repo()
        self.path = self.worktree(self.repo_path)
        git(self.path, "remote", "set-url", "origin", "git@github.com:acme/web.git")
        script = self.stubs / "gh"
        script.write_text('#!/bin/sh\necho "no pull requests found for branch \\"t/w\\"" >&2\nexit 1\n')
        script.chmod(0o755)

    def worker(self, **fields):
        spawn_record(NAME, self.path, self.repo_path, **fields)

    def report(self, verify="make check -> pass"):
        return subprocess.run([str(BIN), "report", "--status", "DONE", "--verify", verify], capture_output=True, text=True,
                              env={**os.environ, "ATHENA_WORKER": NAME}, cwd=str(self.path), timeout=60)

    def stop(self):
        return hooks.apply({"hook_event_name": "Stop", "last_assistant_message": "Did it.", "cwd": str(self.path),
                            "session_id": "s1"}, NAME)

    def test_a_worker_launched_with_no_pr_files_done_and_the_stop_takes_it_in(self):
        self.worker(no_pr=True)
        out = self.report()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        after = self.stop()
        self.assertIsNone(after["gate"])
        self.assertEqual((after["state"], after["report"]["status"], after["report"]["pr"]), ("done", "DONE", ""))

    def test_it_still_needs_verify_passing_at_its_head(self):
        self.worker(no_pr=True)
        self.assertIn("passing VERIFY", self.report("make check -> fail").stdout)
        self.assertEqual(self.report().returncode, 0)
        git(self.path, "commit", "-q", "--allow-empty", "-m", "after the report")
        self.assertIn("head", self.stop()["gate"]["reason"])

    def test_the_briefs_words_alone_never_turn_the_gate_off(self):
        self.worker()
        (self.tmp / "brief.md").write_text(written(notes="There is no PR for this one."))
        os.environ["ATHENA_BRIEF"] = str(self.tmp / "brief.md")
        out = self.report()
        self.assertEqual(out.returncode, 1)
        self.assertIn("needs your PR", out.stdout)

    def test_hq_sets_it_on_a_live_worker_and_its_next_done_is_accepted(self):
        self.worker()
        refused = self.report()
        self.assertEqual(refused.returncode, 1)
        self.assertIn("athena amend w --no-pr", refused.stdout)  # what to ask HQ for
        out = self.cli("amend", NAME, "--no-pr")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertTrue(ledger.get(NAME)["no_pr"])
        self.assertFalse(ledger.get(NAME).get("goal_pending"), "no condition given, so no goal is sent")
        self.assertEqual(self.report().returncode, 0)
        self.assertIsNone(self.stop()["gate"])

    def test_a_worker_cannot_set_it_on_itself(self):
        self.worker()
        out = self.cli("amend", NAME, "--no-pr", env={"ATHENA_WORKER": NAME})
        self.assertNotEqual(out.returncode, 0)
        self.assertNotIn("no_pr", ledger.get(NAME))

    def test_amend_needs_a_condition_or_the_flag(self):
        self.worker()
        out = self.cli("amend", NAME)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("--no-pr", out.stdout + out.stderr)

    def test_a_goal_still_waiting_to_be_sent_says_it_too(self):
        for key in ("goal_pending", "goal_unconfirmed"):
            with self.subTest(key):
                self.worker(**{key: "/goal the page is written"})
                for _ in range(2):
                    self.assertEqual(self.cli("amend", NAME, "--no-pr").returncode, 0)
                self.assertEqual(ledger.get(NAME)[key], "/goal the page is written" + spawn.NO_PR_CLAUSE)

    def test_a_goal_restated_for_it_still_asks_for_no_pr(self):
        self.worker(no_pr=True)
        self.assertEqual(self.cli("amend", NAME, "the page has a chart").returncode, 0)
        self.assertIn("needs no PR", ledger.get(NAME)["goal_pending"])


class Launch(Case):
    def _spawn(self, text, goal=NO_PR_GOAL, **more):
        self.write_config(worktree_root=str(self.tmp / "wt"))
        source = self.tmp / "brief.md"
        source.write_text(text)
        return spawn.spawn(caps.CTX, self.repo(), "t/a", "a", brief_path=str(source), goal=goal, timeout=0.1, fetch=False, **more)

    def test_the_flag_is_kept_in_the_ledger_and_said_in_the_goal(self):
        self._spawn(written("pushing; opening a PR"), no_pr=True)
        worker = ledger.get("a")
        self.assertIs(worker["no_pr"], True)
        self.assertIn("needs no PR", worker["goal_pending"])

    def test_without_it_the_record_and_the_goal_are_as_before(self):
        self._spawn(written())
        worker = ledger.get("a")
        self.assertNotIn("no_pr", worker)
        self.assertNotIn("needs no PR", worker["goal_pending"])

    def test_a_pi_workers_goal_says_it_too(self):
        self.assertIn("needs no PR", spawn.goal_for("pi", NO_PR_GOAL, "/b.md", no_pr=True))

    def test_a_brief_that_forbids_a_pr_is_refused_without_the_flag_and_nothing_launches(self):
        with self.assertRaisesRegex(UserError, "--no-pr"):
            self._spawn(written("pushing; opening a PR"))
        self.assertIsNone(ledger.get("a"))

    def test_the_command_takes_the_flag(self):
        self.write_config(worktree_root=str(self.tmp / "wt"))
        (self.tmp / "brief.md").write_text(written("pushing"))
        out = self.cli("spawn", "--repo", str(self.repo()), "--branch", "t/a", "--name", "a", "--brief", str(self.tmp / "brief.md"),
                       "--goal", NO_PR_GOAL, "--no-fetch", "--timeout", "0.1", "--no-pr")
        self.assertEqual(out.returncode, 3, out.stdout + out.stderr)  # live, its goal waiting: nothing runs in the fake backend
        self.assertIs(ledger.get("a")["no_pr"], True)


class BriefCheck(Case):
    FORBIDS = [("pushing", ""), ("pushing; opening a PR", ""), ("committing, pushing or opening a PR", ""), ("Pushing the branch.", ""),
               ("- pushing any branch, or opening a PR;", ""), ("merging; opening a draft PR", ""), ("pushing anything (it stays local)", ""),
               ("opening pull requests", ""), ("merging", "Local-only branch, no push, no ticket."), ("merging", "No PR: the branch is the delivery."),
               ("merging", "Commit the report, do not push and do not open a PR."), ("merging", "Never push this branch."),
               ("merging", "There is no PR and no CI."), ("No code changes. No PR.", ""),
               ("edits, commits, pushes, PRs, tickets", ""), ("any push, PR or comment", ""), ("creating tickets or PRs", ""), ("a PR; merging", ""),
               ("pushing anywhere", ""), ("pushing to any remote", ""), ("pushing to GitHub", ""), ("opening the PR", ""),
               ("merging", "Do not create a PR."), ("merging", "Don't push to the remote."), ("merging", "No commits, pushes or PRs.")]
    ALLOWS = [("pushing to main or merging", ""), ("force-pushing", ""), ("pushing anything but your own branch; merging", ""), ("merging", "Never push any branch but this one."),
              ("any GitHub write beyond pushing the branch and opening the PR", ""), ("anything on GitHub other than pushing your branch", ""),
              ("local builds (push and let CI check)", ""), ("pushing or opening a PR before HQ says go", ""), ("pushing or retagging images", ""),
              ("opening a second PR", ""), ("merging or undrafting", ""), ("merging", "no PR merges are allowed"),
              ("merging", "Never push to main."), ("merging", "no PR comments"), ("merging", "Do not merge. Push the branch and open a draft PR."),
              ("pushing or merging to main", ""), ("pushing or committing to main", ""), ("pushing, committing or merging to main", ""),
              ("opening a PR in another repo", ""), ("pushing anywhere but your own branch", ""), ("merging", "Do not push or merge to main."), ("merging", "Never push your branch with --force."),
              ("real names in tickets, PRs or commits", ""), ("merging", "Skip a row that has no PR.")]

    def test_a_brief_that_forbids_a_pr_needs_the_flag(self):
        for forbidden, notes in self.FORBIDS:
            with self.subTest(forbidden=forbidden, notes=notes):
                text = written(forbidden, notes or "keep it short")
                found = brief.check(text)
                self.assertEqual(len(found), 1, found)
                self.assertIn("--no-pr", found[0])
                self.assertEqual(brief.check(text, no_pr=True), [])

    def test_a_brief_that_only_limits_pushes_or_prs_passes(self):
        for forbidden, notes in self.ALLOWS:
            with self.subTest(forbidden=forbidden, notes=notes):
                self.assertEqual(brief.check(written(forbidden, notes or "keep it short")), [])

    def test_a_pr_the_scope_puts_out_needs_the_flag(self):
        for scope in ("In: a report. Out: code, PRs, tickets.", "a report\n- Out: committing, pushing, opening a PR.", "a report\n- Out:\n- a PR"):
            with self.subTest(scope):
                text = written().replace("SCOPE: one page", "SCOPE: " + scope)
                self.assertIn("--no-pr", " ".join(brief.check(text)))
                self.assertEqual(brief.check(text, no_pr=True), [])
        for scope in ("Out: docs. In: the PRs page.", "the PRs, tickets and commits on the page"):
            self.assertEqual(brief.check(written().replace("SCOPE: one page", "SCOPE: " + scope)), [])

    def test_background_in_the_brief_is_not_a_rule(self):
        self.assertEqual(brief.check(written() + "CONTEXT: the last worker had no PR.\n"), [])

    def test_a_goal_that_asks_for_a_pr_is_refused_with_the_flag(self):
        goal = "W is done when (3) the branch is pushed and a draft PR exists with its URL printed."
        self.assertEqual(brief.check_goal(goal), [])
        self.assertTrue(any("--no-pr" in f for f in brief.check_goal(goal, no_pr=True)))
        for fine in (NO_PR_GOAL, "W is done when the page is written; no draft PR is opened.",
                     "W is done when the page is written; do not open a draft PR.", "W is done when the page is written without a draft PR."):
            self.assertEqual(brief.check_goal(fine, no_pr=True), [])

    def test_the_command_takes_the_flag(self):
        (self.tmp / "b.md").write_text(written("pushing"))
        refused = self.cli("brief", "check", str(self.tmp / "b.md"))
        self.assertEqual(refused.returncode, 1)
        self.assertIn("--no-pr", refused.stdout)
        self.assertEqual(self.cli("brief", "check", str(self.tmp / "b.md"), "--no-pr").returncode, 0)


class Row(Case):
    def place(self, hook, no_pr=True, watch=None):
        worker = Worker(name=NAME, state="live", updated=NOW, no_pr=no_pr)
        snap = Snapshot(workers=[worker], hooks={NAME: hook})
        if watch:
            snap.watch = Watch(ts=NOW, workers={NAME: watch})
        v = build(snap, NOW, "acme")
        [(group, it)] = [(g, it) for g in ("needs_you", "ready", "in_progress", "done") for it in getattr(v, g)]
        return group, it.label, it.icon

    def test_done_with_no_pr_expected_is_finished_and_never_the_humans_move(self):
        for hook in (Hook(state="done", report=Report(status="DONE")), Hook(state="done", report=Report(status="DONE_WITH_CONCERNS", concerns=["x"])),
                     Hook(state="exited", report=Report(status="DONE")), Hook(state="idle", report=Report(status="DONE"))):
            with self.subTest(hook):
                self.assertEqual(self.place(hook), ("done", "finished, not retired yet", "ok"))

    def test_blocked_with_a_question_is_still_the_humans_move(self):
        for status, label in (("BLOCKED", "blocked"), ("NEEDS_CONTEXT", "needs context")):
            self.assertEqual(self.place(Hook(state="blocked", report=Report(status=status, concerns=["which page?"]))),
                             ("needs_you", label, "blocked"))

    def test_one_not_done_yet_shows_as_any_other(self):
        self.assertEqual(self.place(Hook(state="working", last_report=Report(status="DONE"))), ("in_progress", "working", "working"))
        self.assertEqual(self.place(Hook(state="idle-unreported", last_report=Report(status="DONE")))[:2], ("in_progress", "stopped without a report"))

    def test_a_worker_that_needs_a_pr_is_still_athenas_to_review(self):
        self.assertEqual(self.place(Hook(state="done", report=Report(status="DONE")), no_pr=False), ("in_progress", "done, athena reviewing", "review"))

    def test_one_that_opened_a_pr_anyway_shows_by_its_pr(self):
        self.assertEqual(self.place(Hook(state="done", report=Report(status="DONE")), watch=WatchWorker(pr=PR(url="u", state="MERGED")))[:2],
                         ("done", "merged, not retired yet"))

    def test_one_whose_pr_was_closed_is_finished(self):
        done = Hook(state="done", report=Report(status="DONE"))
        url = "https://github.com/acme/web/pull/7"
        self.assertEqual(self.place(done, watch=WatchWorker(pr=PR(number=7, url=url, state="CLOSED")))[:2], ("done", "finished, not retired yet"))
        self.assertEqual(self.place(Hook(state="done", report=Report(status="DONE"), last_report=Report(status="DONE", pr=url)))[:2],
                         ("done", "finished, not retired yet"))
        self.assertEqual(self.place(done, watch=WatchWorker(pr=PR(number=7, url=url, state="OPEN")))[0], "in_progress")

    def test_the_dash_reads_it_from_the_ledger(self):
        events = [{"event": "spawn", "name": "a", "ts": 1}, {"event": "update", "name": "a", "ts": 2, "no_pr": True}, {"event": "spawn", "name": "b", "ts": 3}]
        self.assertEqual({w.name: w.no_pr for w in state.fold_ledger(events)}, {"a": True, "b": False})
