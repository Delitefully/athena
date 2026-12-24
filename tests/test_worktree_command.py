"""A repo's own command that makes its worktrees, and the fall back to git whenever it doesn't deliver."""
import contextlib
import io
import os
import subprocess
import tempfile
import time
from pathlib import Path
from unittest import mock

from harness import Case, git

from athena.caps import doctor, retire, spawn
from athena.cli import UserError
from athena.kernel import caps, gitops, ledger, repo_command, store

STANDIN = r"""#!/bin/sh
printf '%s\n' "$PWD" "$@" > "$SAID"
branch=$1 path=$2 start=origin/main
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
vanished) make "$branch"; mv "$path" "$path.moved"; exit 1 ;;
commits) make "$branch"; git -C "$path" -c user.name=t -c user.email=t@t commit -q --allow-empty -m "only here"; exit 1 ;;
nothing) exit 0 ;;
wrong) make other; exit 0 ;;
dirty) make "$branch"; echo stray > "$path/stray"; exit 0 ;;
hang) make "$branch"; (trap '' TERM; while [ -e "$SAID" ]; do echo >> "$SAID.child"; sleep 0.1; done) & trap '' TERM; while [ -e "$SAID" ]; do sleep 0.1; done ;;
behind) make "$branch"; echo "git noise" >&2; echo "3 commits behind origin/main, as prebuilt"; exit 0 ;;
link) git worktree add -q -b pooled "$path.pool"; echo precious > "$path.pool/precious"; ln -s "$path.pool" "$path"; exit 1 ;;
linkok) git worktree add -q -b "$branch" "$path.pool"; ln -s "$path.pool" "$path"; exit 0 ;;
locked) make "$branch"; git worktree lock "$path"; exit 1 ;;
nogit) make "$branch"; mv "$path/.git" "$path.git"; exit 1 ;;
straggler) (sleep 1; mkdir -p "$path"; echo late > "$path/late") & exit 1 ;;
lyingstraggler) (sleep 1; mkdir -p "$path"; echo late > "$path/late") & exit 0 ;;
deaf) start=origin/main; make "$branch"; exit 0 ;;
fetches) git fetch -q; make "$branch"; exit 0 ;;
ahead) git worktree add -q -b "$branch" "$path" origin/main; exit 1 ;;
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
        self.assertEqual(self.said(), [str(self.project), "t/x", str(self.path)])

    def test_a_start_is_passed_only_when_asked_for_and_git_uses_it_too(self):
        first = git(self.project, "rev-parse", "HEAD")
        git(self.project, "commit", "-q", "--allow-empty", "-m", "two")
        for does, by in (("ok", "command"), ("fail", "git")):
            with self.subTest(does=does):
                os.environ["STANDIN"] = does
                self.path = self.tmp / "wt" / "main" / does
                made = gitops.add_worktree(self.project, f"t/{does}", self.path, start=first)
                self.assertEqual(made["by"], by)
                self.assertEqual(self.said()[3:], ["--start", first])
                self.assertEqual(git(self.path, "rev-parse", "HEAD"), first)

    def test_a_branch_only_origin_has_starts_there(self):
        git(self.project, "push", "-q", "origin", "main:refs/heads/t/x")
        git(self.project, "fetch", "-q")
        self.add("ok")
        self.assertEqual(self.said()[3:], ["--start", "origin/t/x"])

    def test_a_command_that_ignores_the_start_is_not_used(self):
        """The branch's own work on origin would be missing from it."""
        theirs = git(self.project, "commit-tree", "-p", "main", "-m", "theirs", "main^{tree}")
        git(self.project, "push", "-q", "origin", f"{theirs}:refs/heads/t/x")
        git(self.project, "fetch", "-q")
        made = self.add("deaf")
        self.assertEqual(made["by"], "git")
        self.assertIn("not at origin/t/x", made["why"])
        self.assertEqual(git(self.path, "rev-parse", "HEAD"), theirs)

    def test_a_start_that_moved_while_the_command_ran_is_still_the_start(self):
        git(self.project, "push", "-q", "origin", "main:refs/heads/t/x")
        git(self.project, "fetch", "-q")
        newer = git(self.project, "commit-tree", "-p", "main", "-m", "newer", "main^{tree}")
        origin = git(self.project, "remote", "get-url", "origin")
        git(origin, "fetch", "-q", str(self.project), f"{newer}:refs/heads/t/x")
        self.assertEqual(self.add("fetches")["by"], "command")
        self.assertEqual(git(self.path, "rev-parse", "HEAD"), newer)

    def test_its_line_is_kept_without_what_git_said(self):
        self.assertEqual(self.add("behind")["said"], "3 commits behind origin/main, as prebuilt")

    def test_a_link_it_left_costs_nothing_but_the_link(self):
        made = self.add("link")
        self.assertEqual((made["by"], self.path.is_symlink()), ("git", False))
        pool = Path(f"{self.path}.pool")
        self.assertEqual((pool / "precious").read_text(), "precious\n")
        self.assertEqual(git(pool, "branch", "--show-current"), "pooled")

    def test_a_link_to_a_good_worktree_is_not_one(self):
        with self.assertRaises(gitops.GitError):  # the branch is checked out there, so git can't make it here either
            self.add("linkok")
        self.assertTrue(Path(f"{self.path}.pool").is_dir())

    def test_what_it_started_does_not_write_into_gits_worktree(self):
        for does in ("straggler", "lyingstraggler"):
            with self.subTest(does=does):
                self.path = self.path.with_name(does)
                self.assertEqual(self.add(does, f"t/{does}")["by"], "git")
                time.sleep(1.5)
                self.assertEqual(git(self.path, "status", "--porcelain"), "")

    def test_commits_origin_has_too_are_not_the_commands_own(self):
        first = git(self.project, "rev-parse", "HEAD")
        git(self.project, "commit", "-q", "--allow-empty", "-m", "two")
        git(self.project, "push", "-q")
        os.environ["STANDIN"] = "ahead"
        self.assertEqual(gitops.add_worktree(self.project, "t/x", self.path, start=first)["by"], "git")
        self.assertEqual(git(self.path, "rev-parse", "HEAD"), first)

    def test_a_folder_with_an_accent_either_way_it_is_written(self):
        self.path = self.tmp / "wt" / "cafe\u0301" / "x"
        self.path.parent.mkdir()
        self.assertEqual(self.add("ok")["by"], "command")

    def test_exit_3_is_its_worktree_and_the_setup_runs(self):
        made = self.add("plain")
        self.assertMade()
        self.assertEqual((made["by"], made["setup"]), ("command", True))

    def test_whatever_does_not_deliver_falls_back_to_git(self):
        for does, why in (("fail", "exited 1: no base yet"), ("partial", "exited 1"), ("halfway", "exited 1"), ("vanished", "exited 1"), ("locked", "exited 1"), ("nogit", "exited 1"),
                          ("nothing", "no worktree"), ("wrong", "on other"), ("dirty", "not clean")):
            with self.subTest(does=does):
                self.path = self.tmp / "wt" / "main" / does
                made = self.add(does, f"t/{does}")
                self.assertIn(why, made["why"])
                self.assertEqual((made["by"], made["setup"]), ("git", True))
                self.assertEqual(git(self.path, "branch", "--show-current"), f"t/{does}")
                self.assertEqual(git(self.path, "status", "--porcelain"), "")
        self.assertEqual(len(git(self.project, "worktree", "list").splitlines()), 10)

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


class Output(Case):
    def test_only_the_end_is_read(self):
        class Counted(io.BytesIO):
            asked = 0

            def read(self, *args):
                got = super().read(*args)
                self.asked += len(got)
                return got
        out = Counted(b"x" * 99 + b"\n" + b"noise\n" * 500000 + b"the last\n")
        self.assertEqual(repo_command._last_line(out), "the last")
        self.assertLess(out.asked, 100000)

    def test_a_loud_command_fills_no_disk_and_its_last_line_is_kept(self):
        script = self.tmp / "loud"
        real, kept = tempfile.TemporaryFile, []

        def spy(*args, **kwargs):
            out = real(*args, **kwargs)
            kept.append(os.dup(out.fileno()))
            self.addCleanup(os.close, kept[-1])
            return out
        for then in ("echo the last", "sleep 1"):  # the second says nothing more after its files were cut
            with self.subTest(then=then):
                script.write_text(f"#!/bin/sh\ni=0; while [ $i -lt 40 ]; do head -c 100000 /dev/zero | tr '\\0' x; echo; echo the last; i=$((i+1)); sleep 0.03; done\n{then}\n")
                script.chmod(0o755)
                kept.clear()
                with mock.patch.object(repo_command, "OUTPUT_CAP", 500000), mock.patch.object(tempfile, "TemporaryFile", spy):
                    ran = repo_command.run(str(script), [], self.tmp, 30)
                self.assertEqual((ran.code, ran.line), (0, "the last"))
                self.assertLess(max(os.fstat(fd).st_size for fd in kept), 4000000)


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

    def test_its_line_is_in_spawns_words_and_in_the_brief(self):
        brief = self.tmp / "brief.md"
        brief.write_text("GOAL: a thing\n")
        os.environ["STANDIN"] = "behind"
        with mock.patch.object(spawn, "_wait_started", return_value=("pending", "a prompt")):
            out = spawn.spawn(caps.CTX, self.project, "t/x", "x", brief_path=brief, fetch=False, brief_check=False)
        self.assertTrue(out["worktree_made"].endswith(" s: 3 commits behind origin/main, as prebuilt"), out["worktree_made"])
        text = store.path("briefs", "x.md").read_text()
        self.assertTrue(text.startswith("GOAL: a thing\n"))
        self.assertIn("\nWORKTREE: made by this repo's worktree_command, which said: 3 commits behind origin/main, as prebuilt\n", text)

    def test_a_start_no_commit_has_or_an_existing_branch_refuses_before_anything(self):
        git(self.project, "branch", "t/old")
        git(self.project, "push", "-q", "origin", "main:refs/heads/t/theirs")
        git(self.project, "fetch", "-q")
        for branch, start in (("t/x", "no-such"), ("t/old", "main"), ("t/theirs", "main")):
            with self.subTest(start=start), self.assertRaisesRegex(UserError, "--start"):
                spawn.spawn(caps.CTX, self.project, branch, "x", prompt="hi", fetch=False, start=start)
        self.assertEqual(ledger.workers(), {})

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

    def retire_with(self, body, before=lambda: None, force=False):
        script = self.tmp / "before"
        script.write_text(f'#!/bin/sh\n{body}\n')
        script.chmod(0o755)
        self.spawn("ok")
        self.configure(worktree_pre_remove=str(script))
        before()
        return retire.retire(caps.CTX, "x", force=force)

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

    def test_a_refusal_after_pre_remove_names_it(self):
        with self.assertRaisesRegex(retire.RetireError, "1 uncommitted.*worktree_pre_remove.*exited 4"):
            self.retire_with('echo x > "$1/new"; exit 4')
        self.assertTrue((self.path / "new").exists())

    def test_a_pre_remove_that_removes_the_worktree_itself(self):
        self.assertTrue(self.retire_with('git worktree remove "$1"')["removed"])
        self.assertEqual(len(git(self.project, "worktree", "list").splitlines()), 1)

    def test_work_is_saved_before_a_pre_remove_that_deletes_it(self):
        def work():
            (self.project / ".git" / "info" / "exclude").write_text("*.ign\n")
            (self.path / "notes.ign").write_text("ignored work")
            (self.path / "new").write_text("untracked work")
        out = self.retire_with('mv "$1" "$1.moved"', work, force=True)
        self.assertTrue(out["removed"])
        self.assertEqual((Path(out["ignored_kept"]) / "notes.ign").read_text(), "ignored work")
        self.assertEqual(git(self.project, "show", f"{out['wip_backup']}:new"), "untracked work")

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
