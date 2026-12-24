"""A repo's own command that makes its worktrees, and the fall back to git whenever it doesn't deliver."""
import contextlib
import io
import os
import subprocess
import time
from pathlib import Path
from unittest import mock

from harness import Case, git

from athena.caps import doctor, retire, spawn
from athena.kernel import caps, gitops, ledger, repo_command, store

STANDIN = r"""#!/bin/sh
printf '%s\n' "$PWD" "$@" > "$SAID"
branch=$1 path=$2 start=origin/HEAD
[ "$3" = --start ] && start=$4
make() {
	if git show-ref --verify --quiet "refs/heads/$1"; then git worktree add -q "$path" "$1"
	else git worktree add -q -b "$1" "$path" "$start"; fi
}
case "$STANDIN" in
ok) make "$branch"; echo "made it"; exit 0 ;;
plain) make "$branch"; exit 3 ;;
fail) echo "first line"; echo "no base yet" >&2; exit 1 ;;
partial) mkdir -p "$path/deep"; echo half > "$path/deep/file"; chmod 500 "$path/deep"; exit 1 ;;
halfway) make "$branch"; exit 1 ;;
vanished) make "$branch"; rm -rf "$path"; exit 1 ;;
commits) make "$branch"; git -C "$path" -c user.name=t -c user.email=t@t commit -q --allow-empty -m "only here"; exit 1 ;;
nothing) exit 0 ;;
wrong) make other; exit 0 ;;
dirty) make "$branch"; echo stray > "$path/stray"; exit 0 ;;
hang) make "$branch"; (trap '' TERM; while [ -e "$SAID" ]; do echo >> "$SAID.child"; sleep 0.1; done) & trap '' TERM; while [ -e "$SAID" ]; do sleep 0.1; done ;;
daemon) make "$branch"; sleep 5 & exit 0 ;;
esac
"""


class WithCommand(Case):
    def setUp(self):
        super().setUp()
        self.command = self.tmp / "make worktree"  # the space is quoted in the config
        self.command.write_text(STANDIN)
        self.command.chmod(0o755)
        os.environ["SAID"] = str(self.tmp / "said")
        self.project = self.repo()
        self.path = self.tmp / "wt" / "main" / "x"
        self.path.parent.mkdir(parents=True)
        self.configure(worktree_command=f"'{self.command}'")

    def configure(self, **settings):
        self.write_config(worktree_root=str(self.tmp / "wt"), rex={"repos": {"main": settings}})

    def add(self, does, branch="t/x"):
        os.environ["STANDIN"] = does
        return gitops.add_worktree(self.project, branch, self.path)

    def said(self):
        return Path(os.environ["SAID"]).read_text().splitlines()

    def assertMade(self, branch="t/x"):
        self.assertEqual(git(self.path, "branch", "--show-current"), branch)
        self.assertEqual(git(self.path, "status", "--porcelain"), "")
        self.assertEqual(len(git(self.project, "worktree", "list").splitlines()), 2)

    def assertFellBack(self, made, why, branch="t/x"):
        self.assertMade(branch)
        self.assertEqual((made["by"], made["setup"]), ("git", True))
        self.assertIn(why, made["why"])


class Add(WithCommand):
    def test_exit_0_is_its_worktree_and_no_setup(self):
        made = self.add("ok")
        self.assertMade()
        self.assertEqual((made["by"], made["setup"], made["why"]), ("command", False, ""))
        self.assertGreater(made["seconds"], 0)
        self.assertEqual(self.said(), [str(self.project), "t/x", str(self.path), "--start", "origin/main"])

    def test_exit_3_is_its_worktree_and_the_setup_runs(self):
        made = self.add("plain")
        self.assertMade()
        self.assertEqual((made["by"], made["setup"]), ("command", True))

    def test_whatever_does_not_deliver_falls_back_to_git(self):
        for does, why in (("fail", "exited 1: no base yet"), ("partial", "exited 1"), ("halfway", "exited 1"), ("vanished", "exited 1"),
                          ("nothing", "no worktree"), ("wrong", "on other"), ("dirty", "not clean")):
            with self.subTest(does=does):
                self.path = self.tmp / "wt" / "main" / does
                made = self.add(does, f"t/{does}")
                self.assertIn(why, made["why"])
                self.assertEqual((made["by"], made["setup"]), ("git", True))
                self.assertEqual(git(self.path, "branch", "--show-current"), f"t/{does}")
                self.assertEqual(git(self.path, "status", "--porcelain"), "")
        self.assertEqual(len(git(self.project, "worktree", "list").splitlines()), 8)

    def test_a_hang_is_ended_with_all_it_started_and_git_makes_it(self):
        with mock.patch.object(gitops, "COMMAND_WAIT", 2), mock.patch.object(repo_command, "GRACE", 0.3):
            begun = time.monotonic()
            made = self.add("hang")
        self.assertLess(time.monotonic() - begun, 20)
        self.assertFellBack(made, "no answer in 2 s")
        ticks = Path(os.environ["SAID"] + ".child")
        before = ticks.stat().st_size
        time.sleep(0.6)
        self.assertGreater(before, 0)
        self.assertEqual(ticks.stat().st_size, before, "what the command started still runs")

    def test_one_that_leaves_something_running_is_not_waited_for(self):
        begun = time.monotonic()
        self.assertEqual(self.add("daemon")["by"], "command")
        self.assertLess(time.monotonic() - begun, 4)

    def test_an_existing_branch_is_given_without_a_start_and_survives_a_failure(self):
        git(self.project, "branch", "t/x")
        git(self.project, "branch", "t/y")
        self.assertEqual(self.add("ok")["by"], "command")
        self.assertMade()
        self.assertEqual(self.said()[1:], ["t/x", str(self.path)])
        tip = git(self.project, "commit-tree", "-p", "main", "-m", "mine", "main^{tree}")
        git(self.project, "update-ref", "refs/heads/t/y", tip)
        self.path = self.path.with_name("y")
        self.assertEqual(self.add("halfway", "t/y")["by"], "git")
        self.assertEqual(git(self.path, "rev-parse", "HEAD"), tip)

    def test_a_new_branch_with_commits_of_its_own_is_never_deleted(self):
        with self.assertRaisesRegex(gitops.GitError, "t/x"):
            self.add("commits")
        self.assertEqual(git(self.project, "log", "-1", "--format=%s", "t/x"), "only here")

    def test_what_was_there_before_is_left_alone(self):
        self.path.mkdir()
        (self.path / "mine").write_text("x")
        with self.assertRaises(gitops.GitError):
            self.add("ok")
        self.assertEqual((self.path / "mine").read_text(), "x")
        self.assertFalse(Path(os.environ["SAID"]).exists(), "the command ran")

    def test_a_command_that_cannot_run_falls_back(self):
        for at, (command, why) in enumerate(((str(self.tmp / "not-here"), "did not start"), ("'unclosed", "can't be read"), (["a", "list"], "can't be read"),
                                             ("bin/relative", "can't be read"))):
            with self.subTest(command=command):
                self.configure(worktree_command=command)
                self.path = self.tmp / "wt" / "main" / f"c{at}"
                made = self.add("ok", f"t/c{at}")
                self.assertEqual(made["by"], "git")
                self.assertIn(why, made["why"])

    def test_a_branch_name_is_never_shell_code(self):
        branch = "t/$(touch${IFS}pwned);x"
        self.assertEqual(self.add("ok", branch)["by"], "command")
        self.assertMade(branch)
        self.assertEqual(self.said()[1], branch)
        self.assertEqual(list(self.tmp.rglob("pwned")), [])

    def test_no_setting_is_todays_way(self):
        self.configure()
        self.assertIsNone(self.add("ok"))
        self.assertMade()
        self.assertFalse(Path(os.environ["SAID"]).exists())


class InSpawnAndRetire(WithCommand):
    def setUp(self):
        super().setUp()
        self.setup_ran = self.tmp / "setup-ran"
        (self.state / "repos").mkdir()
        (self.state / "repos" / "main.setup").write_text(f'touch "{self.setup_ran}"\n')

    def spawn(self, does):
        os.environ["STANDIN"] = does
        with mock.patch.object(spawn, "_wait_started", return_value=("pending", "a prompt")):
            return spawn.spawn(caps.CTX, self.project, "t/x", "x", prompt="hi", fetch=False)

    def test_exit_0_skips_the_setup_and_exit_3_and_a_fall_back_run_it(self):
        for does, ran, says in (("ok", False, "made by worktree_command in "), ("plain", True, "made by worktree_command in "),
                                ("fail", True, "made by git in ")):
            with self.subTest(does=does):
                self.setup_ran.unlink(missing_ok=True)
                out = self.spawn(does)
                self.assertEqual(self.setup_ran.exists(), ran)
                self.assertTrue(out["worktree_made"].startswith(says), out["worktree_made"])
                self.assertEqual(ledger.get("x")["worktree_made"], out["worktree_made"])
                retire.retire(caps.CTX, "x", force=True)
                git(self.project, "branch", "-D", "t/x")
        self.assertIn("exited 1: no base yet", out["worktree_made"])

    def test_no_setting_says_nothing_new(self):
        self.configure()
        self.assertNotIn("worktree_made", self.spawn("ok"))
        self.assertTrue(self.setup_ran.exists())

    def test_spawns_output_says_which_way_and_how_long(self):
        said = io.StringIO()
        args = mock.MagicMock(goal_file=None, workflow_size=None, json=False)
        args.name = "x"
        out = {"label": "x", "path": "/p", "pending": False, "worktree_made": "made by git in 1.2 s, as worktree_command exited 1"}
        with mock.patch.object(spawn, "spawn", return_value=out), contextlib.redirect_stdout(said):
            spawn._run(args)
        self.assertIn("its worktree: made by git in 1.2 s, as worktree_command exited 1", said.getvalue())

    def retire_with(self, body):
        script = self.tmp / "before"
        script.write_text(f'#!/bin/sh\n{body}\n')
        script.chmod(0o755)
        self.spawn("ok")
        self.configure(worktree_pre_remove=str(script))
        return retire.retire(caps.CTX, "x")

    def test_pre_remove_gets_the_path_while_the_worktree_is_there(self):
        out = self.retire_with(f'[ -e "$1/.git" ] && echo "$1" > "{self.tmp}/got"')
        self.assertEqual((self.tmp / "got").read_text().strip(), os.path.realpath(self.path))
        self.assertTrue(out["removed"])
        self.assertNotIn("pre_remove", out)

    def test_a_pre_remove_that_fails_or_hangs_is_reported_and_stops_nothing(self):
        out = self.retire_with("echo it is stuck; exit 4")
        self.assertTrue(out["removed"])
        self.assertEqual(out["pre_remove"], "exited 4: it is stuck")
        git(self.project, "branch", "-D", "t/x")
        self.configure(worktree_command=f"'{self.command}'")
        with mock.patch.object(gitops, "COMMAND_WAIT", 1), mock.patch.object(repo_command, "GRACE", 0.3):
            out = self.retire_with("sleep 60")
        self.assertTrue(out["removed"])
        self.assertEqual(out["pre_remove"], "gave no answer in 1 s")
        self.assertFalse(self.path.exists())

    def test_node_modules_is_no_unsaved_work(self):
        (self.project / ".gitignore").write_text("node_modules\n")
        git(self.project, "add", ".gitignore")
        git(self.project, "commit", "-q", "-m", "ignore")
        git(self.project, "push", "-q")
        self.spawn("ok")
        for at in ("node_modules/left-pad", "apps/web/node_modules/left-pad"):
            (self.path / at).mkdir(parents=True)
            (self.path / at / "index.js").write_text("x")
        self.assertTrue(retire.retire(caps.CTX, "x")["removed"])


class Doctor(WithCommand):
    def check(self):
        return next((c for c in doctor.checks(caps.CTX) if c.name == "repo commands"), None)

    def test_a_command_that_is_missing_or_not_executable_is_said(self):
        self.assertTrue(self.check().ok)
        self.command.chmod(0o644)
        self.assertFalse(self.check().ok)
        self.assertIn("main's worktree_command", self.check().detail)
        self.command.chmod(0o755)
        self.configure(worktree_pre_remove="/nowhere/at-all")
        self.assertIn("main's worktree_pre_remove", self.check().detail)

    def test_no_command_no_line(self):
        self.configure()
        self.assertIsNone(self.check())


del WithCommand  # the base has no tests of its own
