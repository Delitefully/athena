"""Whose name is on what athena commits: the human's, from the repo's athena identity or the checkout's own git config, never one of
athena's own. A repository may refuse any other author, and a cloud VM's git is set up as Claude."""
import json
import subprocess
from unittest import mock

from harness import HUMAN, ROOT, git
from test_cloud import BRANCH, NAME, Cloud
from test_cloud_work import Vm

from athena.caps import cloudlink
from athena.cli import UserError
from athena.kernel import gitops, ledger

WORK = {"name": "Ada at Work", "email": "ada@work.example.com"}
AS = "--format=%an <%ae> | %cn <%ce>"


def line(who):
    return "{name} <{email}> | {name} <{email}>".format(**who)


class Identity(Cloud):
    def nobody(self):
        for key in HUMAN:
            git(self.repo_path, "config", "--unset", f"user.{key}")
        patch = mock.patch.dict("os.environ", GIT_CONFIG_NOSYSTEM="1")
        patch.start()
        self.addCleanup(patch.stop)

    def backup(self):
        path = self.worktree(self.repo_path)
        (path / "note.txt").write_text("x\n")
        ref = gitops.backup_wip(path, self.repo_path, "w")
        return git(self.repo_path, "log", "-1", AS, ref)

    def test_the_repos_athena_identity_comes_first(self):
        self.write_config(rex={"repos": {"main": {"identity": WORK}}})
        self.assertEqual(gitops.identity(self.repo_path), WORK)
        self.assertEqual(self.backup(), line(WORK))

    def test_then_the_checkouts_own_git_user_wherever_git_finds_it(self):
        self.assertEqual(gitops.identity(self.repo_path), HUMAN)
        self.assertEqual(self.backup(), line(HUMAN))
        self.nobody()
        (self.home / ".gitconfig").write_text("[user]\n\tname = Global Ada\n\temail = global@example.com\n")
        self.assertEqual(gitops.identity(self.repo_path), {"name": "Global Ada", "email": "global@example.com"})

    def test_with_neither_nothing_is_committed_and_a_cloud_spawn_is_refused(self):
        self.nobody()
        before = git(self.origin, "for-each-ref")
        with self.assertRaisesRegex(UserError, "whose name to commit under.*git config user.email"):
            self.launch()
        self.assertEqual((git(self.origin, "for-each-ref"), self.said(), ledger.get(NAME)), (before, "", None))
        with self.assertRaisesRegex(gitops.GitError, "whose name to commit under"):
            self.backup()

    def test_the_worker_is_told_to_commit_under_it(self):
        self.write_config(rex={"repos": {"main": {"identity": WORK}}})
        self.launch()
        self.assertIn("--git-name 'Ada at Work' --git-email ada@work.example.com", self.said())

    def test_a_linked_runners_agent_is_given_it(self):
        asked = []
        worker = {"name": NAME, "repo": str(self.repo_path), "branch": BRANCH, "cloud_session": "session_x", "link": "tailnet"}

        def remote(argv, input=None, timeout=None):
            asked.append(argv)
            return 0, json.dumps({"runner": "r1", "terminal": "started"})
        link = cloudlink.Link(NAME, worker, remote=remote)
        with mock.patch.object(cloudlink, "node_of", return_value={"name": "n", "ip": "100.64.0.9"}), \
                mock.patch.object(cloudlink, "run_on", return_value=(0, "")):
            cloudlink.ensure(NAME, worker, link)
        told = next(argv for argv in asked if argv[0] == "ensure")
        self.assertEqual(told[told.index("--git-name") + 1], HUMAN["name"])
        self.assertEqual(told[told.index("--git-email") + 1], HUMAN["email"])

    def test_no_file_of_athenas_commits_as_athena(self):
        code = [path for folder in ("athena", "cloud") for path in (ROOT / folder).rglob("*") if path.suffix in (".py", ".sh", ".ts")]
        self.assertGreater(len(code), 50)
        self.assertEqual([str(path) for path in code if "athena@localhost" in path.read_text()], [])


class InTheVm(Vm):
    def test_setup_makes_the_checkout_commit_as_the_human(self):
        self.assertEqual(self.run_it("setup", "--name", NAME, "--branch", BRANCH, "--git-name", WORK["name"], "--git-email", WORK["email"]).returncode, 0)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "athena report: DONE"], cwd=self.work, check=True)
        self.assertEqual(git(self.work, "log", "-1", AS), line(WORK))
