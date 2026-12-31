"""A cloud worker's work folder (cloud/workdir.py), run as the cloud VM runs it: a clone of a real origin, a home and a small disk
of its own. What is written outside is refused or listed, and what is written inside comes back at a handover in what it prints."""
import io
import json
import os
import shutil
import random
import re
import subprocess
import sys
import tarfile

from harness import ROOT, Case, git

from athena.caps import _cloudwork

NAME, BRANCH = "c", "t/c"


class Vm(Case):
    """`disk` stands for the VM's `/`: home at root/, the checkout at home/user/web, temp at tmp/."""
    def setUp(self):
        super().setUp()
        self.repo_path = self.repo()
        self.origin = self.repo_path.parent / "origin.git"
        git(self.repo_path, "push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}")
        self.disk = self.tmp / "disk"
        self.home, self.work = self.disk / "root", self.disk / "home" / "user" / "web"
        for folder in (self.home, self.work.parent, self.disk / "tmp"):
            folder.mkdir(parents=True)
        git(self.tmp, "clone", "-q", "-b", BRANCH, str(self.origin), str(self.work))
        for key, value in (("user.name", "cloud"), ("user.email", "cloud@localhost")):
            git(self.work, "config", key, value)
        (self.work / ".athena").mkdir()
        shutil.copy(ROOT / "cloud" / "workdir.py", self.work / ".athena" / "workdir.py")
        (self.work / ".athena" / "worker.json").write_text(json.dumps({"name": NAME, "branch": BRANCH}))

    def run_it(self, *args, stdin=None, remote="true"):
        env = {**os.environ, "HOME": str(self.home), "ATHENA_WORKDIR_TOP": str(self.disk), "CLAUDE_CODE_REMOTE": remote}
        return subprocess.run([sys.executable, "-B", str(self.work / ".athena" / "workdir.py"), *args], cwd=self.work, env=env,
                              input=stdin, capture_output=True, text=True)

    def write(self, path, text="x\n"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def hand(self, *more, nonce="n1"):
        """`handover`, and each part it asks for, as the worker runs them. Keeps what each command printed."""
        out = self.run_it("handover", nonce, *more)
        self.printed = [out.stdout]
        while found := re.search(r"workdir\.py part (\d+)`", self.printed[-1]):
            self.printed.append(self.run_it("part", found.group(1)).stdout)
        return out

    def back(self):
        """What the Mac makes of what was printed: the record, and {file: (text, mode)}."""
        returns = _cloudwork.Returns("s", "n1")
        for text in self.printed:
            for part in _cloudwork._PART.finditer(text):
                returns._take(*part.groups())
        record, packed = returns.found
        with tarfile.open(fileobj=io.BytesIO(packed)) as tar:
            return record, {m.name: (tar.extractfile(m).read().decode(errors="replace"), m.mode) for m in tar if m.name != _cloudwork.RECORD}

    def record(self):
        return self.back()[0]


class Setup(Vm):
    def test_the_folder_stays_out_of_the_diff(self):
        self.assertEqual(self.run_it("setup").returncode, 0)
        self.write(self.work / ".athena" / "notes.md")
        self.assertEqual(git(self.work, "status", "--porcelain"), "")
        git(self.work, "add", "-A")
        self.assertEqual(git(self.work, "diff", "--cached", "--name-only"), "")

    def test_the_hook_joins_the_settings_there_once(self):
        self.write(self.home / ".claude" / "settings.json", json.dumps({"model": "x", "hooks": {"Stop": [{"hooks": []}]}}))
        self.run_it("setup")
        self.run_it("setup")
        settings = json.loads((self.home / ".claude" / "settings.json").read_text())
        self.assertEqual((settings["model"], settings["hooks"]["Stop"]), ("x", [{"hooks": []}]))
        self.assertEqual(len(settings["hooks"]["PreToolUse"]), 1)
        self.assertIn("workdir.py' guard", settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"])

    def test_on_a_mac_it_changes_nothing(self):
        out = self.run_it("setup", remote="")
        self.assertNotEqual(out.returncode, 0)
        self.assertFalse((self.home / ".claude").exists())


class Guard(Vm):
    def ask(self, path, key="file_path"):
        return self.run_it("guard", stdin=json.dumps({"cwd": str(self.work), "tool_name": "Write", "tool_input": {key: str(path)}}))

    def test_inside_temporary_and_caches_pass(self):
        for path in (self.work / "a.py", self.work / ".athena" / "n.md", "rel/b.py", self.disk / "tmp" / "x", self.home / ".cache" / "x"):
            with self.subTest(path=str(path)):
                self.assertEqual(self.ask(path).returncode, 0)

    def test_anywhere_else_is_refused_with_where_to_write(self):
        for path in (self.home / "notes.md", self.work.parent / "other" / "x.md", "../x.md", "~/plan.md",
                     self.home / ".claude" / "plans" / "p.md"):
            with self.subTest(path=str(path)):
                out = self.ask(path)
                self.assertEqual(out.returncode, 2)
                self.assertIn(f"{self.work}/.athena/", out.stderr)
        self.assertEqual(self.ask(self.home / "n.ipynb", key="notebook_path").returncode, 2)

    def test_a_link_out_of_the_folder_is_no_way_out(self):
        (self.work / "link").symlink_to(self.home)
        self.assertEqual(self.ask(self.work / "link" / "x.md").returncode, 2)


class Outside(Vm):
    def test_it_lists_what_a_shell_wrote_and_no_cache_or_temp(self):
        self.write(self.home / "before.md")
        self.run_it("setup")
        stray = self.write(self.home / "notes.md")
        self.write(self.home / ".cache" / "pip" / "x")
        self.write(self.home / ".claude" / "history.jsonl")
        plan = self.write(self.home / ".claude" / "plans" / "p.md")
        memory = self.write(self.home / ".claude" / "projects" / "w" / "memory" / "m.md")
        self.write(self.home / ".claude" / "projects" / "w" / "t.jsonl")
        self.write(self.disk / "tmp" / "scratch")
        self.write(self.work / "src.py")
        listed = [line.strip() for line in self.run_it("outside").stdout.splitlines() if line.startswith("  ")]
        self.assertEqual(listed, sorted(str(p) for p in (stray, plan, memory)))

    def test_another_checkout_is_one_line(self):
        self.run_it("setup")
        git(self.tmp, "clone", "-q", str(self.origin), str(self.work.parent / "second"))
        self.assertIn(f"  {self.work.parent}/second/\n", self.run_it("outside").stdout)

    def test_a_file_written_into_a_checkout_that_was_there_before_is_seen(self):
        second = self.work.parent / "second"
        git(self.tmp, "clone", "-q", str(self.origin), str(second))
        self.write(second / "docs" / "old.md")
        self.run_it("setup")
        self.assertIn("Nothing was written", self.run_it("outside").stdout)
        self.write(second / "docs" / "report.md")
        self.assertIn(f"  {second}/\n", self.run_it("outside").stdout)

    def test_many_files_in_a_folder_are_one_line_and_an_install_is_a_cache(self):
        self.run_it("setup")
        for n in range(25):
            self.write(self.home / "data" / "raw" / f"{n}.csv")
            self.write(self.home / "scratch" / "node_modules" / "x" / f"{n}.js")
        self.write(self.home / "a.md")
        listed = [line.strip() for line in self.run_it("outside").stdout.splitlines() if line.startswith("  ")]
        self.assertEqual(listed, [str(self.home / "a.md"), f"{self.home}/data/raw/"])

    def test_a_file_beside_a_full_folder_keeps_its_own_line(self):
        self.run_it("setup")
        for n in range(25):
            self.write(self.work.parent / "probe" / f"d{n}" / "x.txt")
            self.write(self.home / "stuff" / "raw" / f"{n}.csv")
        strays = [self.write(self.work.parent / "research.md"), self.write(self.home / "stuff" / "plan.md")]
        listed = [line.strip() for line in self.run_it("outside").stdout.splitlines() if line.startswith("  ")]
        self.assertEqual(listed, sorted([f"{self.work.parent}/probe/", f"{self.home}/stuff/raw/", *map(str, strays)]))

    def test_late_looks_back_to_the_clone(self):
        stray = self.write(self.home / "notes.md")
        self.run_it("setup", "--late")
        self.assertIn(str(stray), self.run_it("outside").stdout)


class HandsBack(Vm):
    def setUp(self):
        super().setUp()
        self.run_it("setup")

    def test_the_files_come_as_they_are_and_nothing_is_pushed_or_committed(self):
        git(self.work, "config", "filter.swap.clean", "sed s/x/pointer/")
        (self.work / ".git" / "info" / "attributes").write_text("*.png filter=swap\n")
        self.write(self.work / ".athena" / "deep" / "notes.md", "found it\n")
        self.write(self.work / ".athena" / "credentials-research.md")
        self.write(self.work / ".athena" / "a.png").chmod(0o755)
        before = git(self.origin, "for-each-ref"), git(self.work, "rev-parse", "HEAD")
        self.assertEqual(self.hand().returncode, 0)
        self.assertEqual(self.back()[1], {".athena/deep/notes.md": ("found it\n", 0o644), ".athena/credentials-research.md": ("x\n", 0o644),
                                          ".athena/a.png": ("x\n", 0o755)})
        self.assertEqual((git(self.origin, "for-each-ref"), git(self.work, "rev-parse", "HEAD")), before)
        self.assertIn("Handed over", self.printed[-1])

    def test_a_secret_is_left_out_and_said(self):
        self.write(self.work / ".athena" / ".env", "KEY=1\n")
        self.assertEqual(self.hand().returncode, 1)
        self.assertEqual((self.record()["left"], self.back()[1]), ([".athena/.env"], {}))

    def test_more_than_an_event_shows_comes_in_parts_each_first_in_what_its_command_prints(self):
        text = "".join(random.Random(1).choices("abcdefghijklmnopqrstuvwxyz ", k=40000))
        self.write(self.work / ".athena" / "log.md", text)
        self.hand()
        self.assertGreater(len(self.printed), 1)
        for at, said in enumerate(self.printed):
            self.assertTrue(said.startswith("ATHENA-HANDOVER n1 "))
            self.assertLess(len(said.split("\n")[0]), 14100)
            self.assertEqual("Handed over" in said, at == len(self.printed) - 1)
        self.assertEqual(self.back()[1][".athena/log.md"][0], text)
        self.printed.pop(0)
        with self.assertRaises(TypeError):  # a part missing: nothing is found
            self.back()

    def test_what_is_too_large_is_named_and_the_rest_comes(self):
        self.write(self.work / ".athena" / "notes.md")
        (self.work / ".athena" / "film.mp4").write_bytes(random.Random(1).randbytes(200_000))
        self.assertEqual(self.hand().returncode, 1)
        self.assertIn("too large to hand over", self.printed[0])
        self.assertEqual(self.record()["large"], [".athena/film.mp4"])
        self.assertEqual(self.hand("--rest-is-temporary").returncode, 0)
        record, files = self.back()
        self.assertEqual((record["large"], list(files)), ([".athena/film.mp4"], [".athena/notes.md"]))


class Handover(Vm):
    def setUp(self):
        super().setUp()
        self.run_it("setup")

    def commit(self):
        self.write(self.work / "fix.py")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", "fix")

    def test_uncommitted_and_unpushed_work_is_named_and_refused(self):
        self.write(self.work / "fix.py")
        out = self.hand()
        self.assertEqual(out.returncode, 1)
        self.assertIn("not committed: fix.py", out.stdout)
        self.commit()
        self.assertIn("push it", self.hand().stdout)
        self.assertFalse(self.record()["ok"])

    def test_once_all_is_pushed_the_record_says_so(self):
        self.commit()
        git(self.work, "push", "-q", "origin", f"HEAD:{BRANCH}")
        self.write(self.work / ".athena" / "notes.md")
        out = self.hand()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        record = self.record()
        self.assertEqual((record["nonce"], record["ok"], record["head"], record["outside"]),
                         ("n1", True, git(self.origin, "rev-parse", BRANCH), []))
        self.assertEqual(self.back()[1][".athena/notes.md"][0], "x\n")

    def test_a_file_outside_stops_it_until_it_is_moved(self):
        stray = self.write(self.home / "notes.md")
        out = self.hand()
        self.assertEqual((out.returncode, self.record()["ok"], self.record()["outside"]), (1, False, [str(stray)]))
        stray.rename(self.work / ".athena" / "notes.md")
        self.assertEqual(self.hand().returncode, 0)

    def test_a_link_in_the_folder_stops_it_and_is_named(self):
        (self.home / "deep").mkdir()
        (self.work / ".athena" / "deep").symlink_to(self.home / "deep")
        self.assertEqual(self.hand("--rest-is-temporary").returncode, 1)
        self.assertEqual(self.record()["problems"], [".athena/deep is a link, which can't be handed over: put its files there as files"])

    def test_ignored_work_stops_it_and_build_output_is_only_named(self):
        (self.work / ".git" / "info" / "exclude").write_text("notes/\nbuild/\nnode_modules/\n")
        for path in ("notes/a.md", "build/out.js", "node_modules/x.js"):
            self.write(self.work / path)
        self.assertEqual(self.hand().returncode, 1)
        record = self.record()
        self.assertEqual((record["ok"], record["left"], record["built"]), (False, ["notes/"], ["build/"]))

    def test_what_the_worker_calls_temporary_is_still_listed(self):
        stray = self.write(self.home / "scratch.txt")
        self.assertEqual(self.hand("--rest-is-temporary").returncode, 0)
        record = self.record()
        self.assertEqual((record["ok"], record["final"], record["outside"]), (False, True, [str(stray)]))
