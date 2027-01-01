"""What a linked cloud worker's terminal shows beside its conversation, as a local worker's does: athena's progress band, drawn by the same mod
from a file the runner writes, and the human's own status line. Claude is stood in for; the runner's program, the band's core.ts and the
status line's shell command are the real ones."""
import base64
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import ROOT, Case, git, store
from test_cloud_agent import FakeTerminal
from test_progress import core, live

from athena.caps import cloudlink, progress
from athena.caps.cloudlink import agent, bundle, statusline

SESSION = "11111111-2222-3333-4444-555555555555"


def task(tool, given, response=None, session=SESSION) -> dict:
    return {"hook_event_name": "PostToolUse", "tool_name": tool, "tool_input": given, "tool_response": response or {}, "session_id": session}


def created(number, subject, active="") -> dict:
    return task("TaskCreate", {"subject": subject, "description": "-", "activeForm": active}, {"task": {"id": str(number), "subject": subject}})


def updated(number, **given) -> dict:
    return task("TaskUpdate", {"taskId": str(number), **given}, {"success": True, "taskId": str(number)})


WORK = [created(1, "Write the hook", "Writing the hook"), created(2, "Write the mod", "Writing the mod"), created(3, "Wait for CI"),
        updated(1, status="in_progress"), updated(1, status="completed"), updated(2, status="in_progress")]


class Band(Case):
    def setUp(self):
        super().setUp()
        self.dir = str(self.tmp / "runner")
        os.makedirs(self.dir)
        self.terminal = FakeTerminal(home=self.dir)
        self.agent = agent.Agent(self.dir, run=self.terminal, sleep=lambda s: None, hold=self.terminal.hold, claude=f"{self.dir}/dot-claude")
        self.agent._ask, self.agent.has_terminal = self.terminal.ask, lambda: self.terminal.session
        self.agent._write("worker.json", {"name": "w1", "branch": "t/w1"})
        self.told = []
        self.link = cloudlink.Link("w1", {"name": "w1", "branch": "t/w1", "cloud_session": "session_x"}, remote=self.remote, to_hq=self.told.append,
                                   on_report=lambda report, summary: None)

    def call(self, *argv, stdin=""):
        """(exit code, what it printed) of one of the runner's commands, as its hooks and athena's SSH run them."""
        out = io.StringIO()
        with mock.patch.object(agent.sys, "stdin", io.StringIO(stdin)), mock.patch.object(agent.sys, "stdout", out):
            code = agent.main(list(argv), self.agent)
        return code, out.getvalue()

    def remote(self, argv, input=None, timeout=None):
        return self.call(*argv, stdin=input or "")

    def hook(self, *events):
        for event in events:
            self.assertEqual(self.call("progress", stdin=json.dumps(event)), (0, ""), "a PostToolUse hook that prints is read by Claude")

    def there(self) -> dict:
        return json.loads(Path(self.dir, "workers", "w1.progress.json").read_text())

    def here(self) -> dict:
        return store.read_dict(store.path("workers", "w1.progress.json"))

    def take_home(self):
        packed, left = bundle.pack_home()
        self.call("home", stdin=base64.b64encode(packed).decode())
        return left

    def started(self) -> tuple:
        """(the words of the command its Claude was started with, its settings)."""
        self.agent.ensure(cwd=self.dir)
        line = next(line for line in Path(self.dir, "start.sh").read_text().splitlines() if line.startswith("claude "))
        words = shlex.split(line)
        return words, json.loads(Path(words[words.index("--settings") + 1]).read_text())


class Launch(Band):
    def test_the_bundle_brings_the_worker_plugin_and_its_claude_is_started_with_it(self):
        self.take_home()
        words, _ = self.started()
        folder = Path(words[words.index("--plugin-dir") + 1])
        self.assertEqual(folder, Path(self.dir, "home/plugins/athena-worker"))
        for name in (".claude-plugin/plugin.json", "hooks/hooks.json", "hooks/progress-mod/register.tsx", "hooks/progress-mod/core.ts"):
            self.assertEqual((folder / name).read_bytes(), (ROOT / "worker-plugin" / name).read_bytes(), name)

    def test_its_settings_carry_the_hook_and_say_where_the_mod_reads(self):
        _, settings = self.started()
        (entry,) = settings["hooks"]["PostToolUse"]
        self.assertEqual(entry["matcher"], progress.settings_hooks("x")["PostToolUse"][0]["matcher"], "the tools a local worker's hook is on")
        self.assertRegex(entry["hooks"][0]["command"], r"^python3 \S*agent\.py progress$")
        self.assertIn("PreToolUse", settings["hooks"], "and the guard stays")
        self.assertEqual(settings["env"], {"ATHENA_WORKER": "w1", "ATHENA_STATE_DIR": self.dir, **progress.worker_env()})

    def test_the_worker_is_told_to_keep_the_list_it_is_drawn_from(self):
        self.assertIn("task list", agent.SYSTEM)
        self.assertIn("ACCEPTANCE", agent.SYSTEM)


class Hook(Band):
    def test_a_task_list_update_writes_the_file_the_mod_reads(self):
        before = time.time()
        self.hook(*WORK)
        found = self.there()
        self.assertEqual((found["done"], found["total"], found["step"], found["source"]), (1, 3, "Writing the mod", "tasks"))
        self.assertGreaterEqual(found["step_ts"], before)
        self.hook(task("TodoWrite", {"todos": [{"content": "A", "status": "in_progress", "activeForm": "Doing A"}]}))
        self.assertEqual((self.there()["done"], self.there()["total"], self.there()["step"]), (0, 1, "Doing A"))

    def test_it_is_the_file_a_local_workers_hook_writes(self):
        """The runner's program runs alone, so it has a copy of progress.py's step: the two write the same, call for call."""
        todos = [{"content": "A", "status": "completed", "activeForm": "Doing A"}, {"content": "B", "status": "completed", "activeForm": "Doing B"}]
        calls = [*WORK, updated(3, status="in_progress", activeForm="Waiting for CI"), updated(2, status="deleted"), task("TaskCreate", {"subject": "no id"}),
                 task("TaskUpdate", {}), updated(9, status="completed"), updated(1, subject="Renamed"), updated(3, status="completed"),
                 updated(4, status="completed"), created(1, "a new list"), task("TodoWrite", {"todos": todos}, {"oldTodos": todos, "newTodos": []}),
                 task("TodoWrite", {"todos": todos[:1]}), task("TodoWrite", {"todos": "no list"}), task("TodoWrite", {"todos": [None, todos[1]]}),
                 task("Bash", {"command": "ls"})]
        self.assertEqual(agent.TASK_TOOLS, progress.TASK_TOOLS)
        for at, event in enumerate(calls):
            with self.subTest(call=at, tool=event["tool_name"]):
                progress.on_tool(event, "w1", now=1000.0 + at)
                self.agent.progress(event, now=1000.0 + at)
                self.assertEqual(self.there(), self.here())

    def test_a_hook_that_fails_says_nothing_to_claude(self):
        for given in ("", "not json", "[]", json.dumps(task("TaskUpdate", None)), json.dumps({"tool_name": "TodoWrite", "tool_input": []})):
            with self.subTest(given=given):
                self.assertEqual(self.call("progress", stdin=given), (0, ""))

    def test_a_runner_with_no_worker_writes_nothing(self):
        os.remove(Path(self.dir, "worker.json"))
        self.hook(*WORK)
        self.assertFalse(Path(self.dir, "workers").exists())
        self.assertEqual(self.agent.outbox(), [])
        _, settings = self.started()
        self.assertEqual(list(settings["hooks"]), ["PreToolUse"])

    def test_calls_side_by_side_lose_nothing_and_are_posted_in_order(self):
        """Claude makes several tasks in one go, and each runs its own hook."""
        env = {**os.environ, "ATHENA_AGENT_DIR": self.dir}
        hooks = [subprocess.Popen(["/usr/bin/python3", "-B", agent.__file__, "progress"], stdin=subprocess.PIPE, text=True, env=env) for _ in range(6)]
        for number, hook in enumerate(hooks, 1):
            hook.stdin.write(json.dumps(created(number, f"task {number}")))
            hook.stdin.close()
        self.assertEqual([hook.wait(timeout=30) for hook in hooks], [0] * 6)
        self.assertEqual(self.there()["total"], 6)
        self.assertEqual([entry["progress"]["total"] for entry in self.agent.outbox()], [1, 2, 3, 4, 5, 6])


class State(Band):
    """The worker's own state, which the band shows between turns: the runner's file of it, in the words of a local worker's."""
    def in_words(self):
        return json.loads(Path(self.dir, "workers", "w1.json").read_text())["state"]

    def turn(self, *report):
        """One whole turn by its hooks, with a report filed in it or not."""
        event = json.dumps({"session_id": SESSION, "hook_event_name": "Stop"})
        self.call("state", "working", "--gate", stdin=event)
        self.assertEqual(self.in_words(), "working")
        if report:
            self.call("report", "--status", *report)
        return self.call("state", "done", "--gate", stdin=event)[1]

    def test_a_turn_ends_as_its_report_says(self):
        self.agent._write("terminal.json", {"claude_session": SESSION})
        for report, want in ((("DONE", "--verify", "x -> pass"), "done"), (("BLOCKED",), "blocked"), (("NEEDS_CONTEXT",), "blocked"),
                             (("IN_PROGRESS",), "idle")):
            with self.subTest(report=report):
                self.turn(*report)
                self.assertEqual(self.in_words(), want)

    def test_a_turn_sent_back_is_still_at_work_and_one_that_gave_up_says_so(self):
        self.agent._write("terminal.json", {"claude_session": SESSION})
        self.assertIn("No report was filed", self.turn())
        self.assertEqual(self.in_words(), "working")
        event = json.dumps({"session_id": SESSION, "hook_event_name": "Stop"})
        for _ in range(agent.MAX_BLOCKS):
            self.call("state", "done", "--gate", stdin=event)
        self.assertEqual(self.in_words(), "idle-unreported")

    def test_another_conversation_on_the_machine_is_not_its_own(self):
        self.agent._write("terminal.json", {"claude_session": SESSION})
        self.turn("DONE", "--verify", "x -> pass")
        self.call("state", "working", "--gate", stdin=json.dumps({"session_id": "a claude -p it ran"}))
        self.assertEqual(self.in_words(), "done")


class Here(Band):
    def test_a_change_is_posted_and_lands_in_this_sides_file(self):
        self.hook(*WORK)
        self.link.receive()
        found, theirs = self.here(), self.there()
        for key in ("done", "total", "step", "source", "ts", "tasks_ts", "step_ts", "list_ts"):
            self.assertEqual(found[key], theirs[key], key)
        self.assertEqual((found["name"], found["done"], found["total"], found["step"]), ("w1", 1, 3, "Writing the mod"))
        self.assertEqual(self.told, [], "HQ is told nothing of it")

    def test_a_call_that_changes_nothing_shown_posts_nothing(self):
        self.hook(*WORK)
        count = len(self.agent.outbox())
        self.hook(updated(3, subject="Wait for all of CI"), updated(2, status="in_progress"))
        self.assertEqual(len(self.agent.outbox()), count)
        self.assertEqual(self.there()["tasks"]["3"]["subject"], "Wait for all of CI")

    def test_it_comes_in_order_with_the_rest_after_the_link_was_down(self):
        self.hook(*WORK[:4])
        self.call("msg", "a question")
        self.hook(*WORK[4:])
        self.link.receive()
        self.assertEqual(self.told, ["message from cloud worker w1: a question"])
        self.assertEqual(self.here()["done"], 1)

    def test_what_a_runner_wrote_is_taken_as_numbers_and_plain_words(self):
        good = {"done": 1, "total": 2, "step": "ok", "source": "tasks", "ts": 5.0, "tasks_ts": 5.0, "step_ts": 5.0, "list_ts": 1.0}
        for at, given in enumerate((None, [], "x", {}, {**good, "done": "1"}, {**good, "total": None}, {**good, "total": True}, {**good, "ts": float("nan")},
                                    {**good, "done": 10 ** 400}), 1):
            with self.subTest(given=given):
                self.link.take_lines(json.dumps({"seq": at, "kind": "progress", "progress": given}))
                self.assertEqual(self.here(), {})
        self.link.take_lines(json.dumps({"seq": 50, "kind": "progress", "progress": {**good, "step": "a\x1b[31m\nb" + "c" * 900, "name": "../w2", "tasks": {"x": 1}}}))
        found = self.here()
        self.assertEqual((found["name"], sorted(found)), ("w1", sorted([*good, "name"])))
        self.assertNotRegex(found["step"], r"[\x00-\x1f]")
        self.assertLessEqual(len(found["step"]), 200)

    def test_a_name_used_again_starts_with_no_band(self):
        self.hook(*WORK)
        self.link.receive()
        cloudlink.forget("w1")
        self.assertEqual(self.here(), {})


class Drawn(Band):
    def test_the_mod_draws_the_runners_own_file(self):
        self.hook(*WORK)
        (line,) = core(self, ["line", self.there(), live(), time.time()])
        self.assertEqual(line.split(" · ")[:2], ["▰▰▱▱▱ 1/3", "Writing the mod"])
        self.call("state", "working")
        state = json.loads(Path(self.dir, "workers", "w1.json").read_text())["state"]
        self.assertEqual(core(self, ["line", self.there(), live(state, in_turn=False), time.time()]), ["working"], "between turns, its state alone")

    def test_without_a_way_to_ask_for_an_estimate_the_list_stays(self):
        """The mod asks `<its plugin>/../bin/athena` for the Haiku estimate. The runner has no such file, so its band is the task list alone."""
        self.take_home()
        self.assertFalse(Path(self.dir, "home/plugins/athena-worker/../bin/athena").exists())


# A status line as people write them: one shell command, with parts that read files and programs of the Mac it was written on.
LINE = r"""input=$(cat); quota=$(printf '%s' "$input" | QUOTA_DIR='/Users/ada/.local/state/quota' '/Users/ada/tools/quota' line 2>/dev/null); """ \
    r"""model=$(printf '%s' "$input" | jq -r '.model.display_name + (if .effort.level then " · " + .effort.level else "" end)'); """ \
    r"""cwd=$(printf '%s' "$input" | jq -r '.workspace.current_dir // .cwd'); branch=$(git -C "$cwd" symbolic-ref --short -q HEAD 2>/dev/null); """ \
    r"""[ -z "$branch" ] && branch=$(git -C "$cwd" rev-parse --short HEAD 2>/dev/null); branch=$(printf '%s' "$branch" | sed -E 's|^ada/||; s|^[Aa][Bb][Cc]-[0-9]+-?||'); """ \
    r"""[ ${#branch} -gt 35 ] && branch="${branch:0:34}…"; now=$(date +%s); cache=$(printf '%s' "$input" | jq -r --argjson now "$now" """ \
    r"""'if .prompt_cache.warm == true then ((.prompt_cache.expires_at // $now) - $now) as $rem | "cache warm " + ($rem/60|floor|tostring) + "m" """ \
    r"""elif .prompt_cache then "cache cold: " + (.prompt_cache.last_miss_cause.causes[0] // "unknown") else empty end'); """ \
    r"""sep=$(printf '\033[90m | \033[0m'); line=$(printf '\033[96m%s\033[0m' "$model"); [ -n "$branch" ] && line="$line$sep$(printf '\033[95m%s\033[0m' "$branch")"; """ \
    r"""[ -n "$cache" ] && { case "$cache" in *warm*) line="$line$sep$(printf '\033[92mwarm %s\033[0m' "${cache#cache warm }")" ;; """ \
    r"""*) line="$line$sep$(printf '\033[93mcold: %s\033[0m' "${cache#cache cold: }")" ;; esac; }; """ \
    r"""sid=$(printf '%s' "$input" | jq -r '.session_id // empty'); kwf="$HOME/.claude/keepwarm/sessions/$sid.json"; kw=""; """ \
    r"""[ -n "$sid" ] && [ -f "$kwf" ] && kw=$(jq -r 'if .state == "active" then "active \(.bumps)" else .state end' "$kwf" 2>/dev/null); """ \
    r"""case "$kw" in active*) line="$line$sep$(printf 'kw %s' "${kw#active }")" ;; stopped) line="$line$sep$(printf 'kw off')" ;; esac; """ \
    r"""printf '%s\n' "$line"; [ -n "$quota" ] && printf '%s\n' "$quota"; true"""


class StatusLine(Band):
    def setUp(self):
        super().setUp()
        self.claude = self.home / ".claude"
        self.claude.mkdir(parents=True, exist_ok=True)
        os.symlink("/bin/bash", self.tmp / "bash")  # by a link in the test's own folder: the canary lets a test run only what is in there
        patch = mock.patch.object(statusline, "SHELL", str(self.tmp / "bash"))
        patch.start()
        self.addCleanup(patch.stop)
        self.code = self.repo("code")
        git(self.code, "checkout", "-q", "-b", "ada/abc-123-a-branch-whose-name-goes-on-for-rather-long")

    def set_line(self, command, **more):
        (self.claude / "settings.json").write_text(json.dumps({"statusLine": {"type": "command", "command": command, **more}}))

    def sample(self, **more) -> str:
        return json.dumps({"session_id": "s1", "cwd": str(self.code), "workspace": {"current_dir": str(self.code)}, "model": {"display_name": "Opus"},
                           "effort": {"level": "high"}, "prompt_cache": {"warm": True, "expires_at": int(time.time()) + 250}, **more})

    def shown(self, command, given, path=None):
        """What Claude Code would draw: it gives the command to a shell, with the status as JSON on its standard input."""
        (self.tmp / "line.sh").write_text(command)
        done = subprocess.run(["/bin/sh", str(self.tmp / "line.sh")], input=given, capture_output=True, text=True, timeout=30,
                              env={**os.environ, "LC_ALL": "en_US.UTF-8", **({"PATH": path} if path else {})})
        self.assertEqual(done.stderr, "")
        return re.sub(r"\x1b\[[0-9;]*m", "", done.stdout)

    @unittest.skipUnless(shutil.which("jq"), "the status line reads its JSON with jq")
    def test_the_runners_shows_model_effort_branch_and_cache_and_nothing_of_the_mac(self):
        self.set_line(LINE, refreshInterval=60)
        kept = self.home / ".claude/keepwarm/sessions"
        kept.mkdir(parents=True)
        (kept / "s1.json").write_text('{"state": "active", "bumps": 2}')  # there, so that its segment would show if it had been left in
        self.assertEqual(self.take_home(), [])
        setting = self.started()[1]["statusLine"]
        self.assertEqual((setting["type"], setting["refreshInterval"]), ("command", 60))
        self.assertRegex(self.shown(setting["command"], self.sample()), r"^Opus · high \| a-branch-whose-name-goes-on-for-ra… \| warm 4m\n$")
        cold = self.sample(prompt_cache={"last_miss_cause": {"causes": ["ttl_expired"]}})
        self.assertTrue(self.shown(setting["command"], cold).endswith(" | cold: ttl_expired\n"))
        script = Path(self.dir, "home/statusline.sh").read_text()
        for word in ("kw", "keepwarm", "quota", "/Users/"):
            self.assertNotIn(word, script)

    def test_a_machine_without_its_tools_shows_no_line_and_no_error(self):
        self.set_line(LINE)
        self.take_home()
        bare = self.tmp / "bare"
        bare.mkdir()
        os.symlink("/bin/bash", bare / "bash")
        self.assertEqual(self.shown(self.started()[1]["statusLine"]["command"], self.sample(), path=str(bare)), "")

    def test_one_that_is_all_of_this_mac_stays_here_and_is_named(self):
        for command in ("~/.claude/statusline.sh", "bash $HOME/.claude/line.sh", 'x=$(cat); printf "%s" "$x" | /opt/homebrew/bin/line; true',
                        'x=$(/Users/ada/bin/line); echo "$x"'):
            with self.subTest(command=command):
                self.set_line(command)
                self.assertEqual(self.take_home(), ["the status line: nothing of it shows without files or programs of this Mac"])
                self.assertNotIn("statusLine", self.started()[1])
                self.terminal.session = False

    def test_what_is_cut_out_leaves_the_rest_as_it_was(self):
        """Seen in review: each of these lost more than what reads this Mac, and nobody was told."""
        for command, want in (
                ('m=Opus; line=""; line+="$m"; [ -f ~/.claude/on ] && line="$line | on"; echo "$line"', "Opus\n"),
                ('m=Opus\n# colours; see ~/.claude/theme\necho "$m"', "Opus\n"),
                ('m=Opus\nsep="|" # plain; was ~/.claude/sep\necho "$m$sep"', "Opus|\n"),
                ("m='a # b; c'; x=$(cat ~/.claude/x); echo \"$m\"", "a # b; c\n"),
                ('m=Opus\nprintf "%s" "$m" \\\n  "$(cat ~/.claude/x)"\necho "end"', "end\n"),
                ('m=Opus; t=dark; [ -f ~/.claude/t ] && t=$(cat ~/.claude/t); echo "$m $t"', "Opus dark\n"),
                ('m=Opus; u=$(~/.claude/usage.sh); echo "$m | $u"; echo "two"', "Opus | \ntwo\n"),
                ('m=Opus; u=$("$HOME"/.claude/usage.sh); line="$m $u"; [ -n "$u" ] && line="$line!"; printf "%s\\n" "$line"', "Opus \n")):
            with self.subTest(command=command):
                self.assertEqual(self.shown(statusline.portable(command), ""), want)

    def test_one_with_a_here_document_is_not_taken_apart(self):
        text = "cat <<EOF\nhello; you\n{}\nEOF"
        self.assertEqual(self.shown(statusline.portable(text.format("there")), ""), "hello; you\nthere\n")
        with self.assertRaisesRegex(statusline.NotPortable, "here-document"):
            statusline.portable(text.format("~/.claude/x"))

    def test_one_that_holds_a_secret_or_that_bash_cannot_read_stays_here(self):
        self.set_line("echo " + "ghp_" + "a1B2" * 9)
        self.assertEqual(self.take_home(), ["the status line: it holds what reads as a secret"])
        self.set_line("echo 'never closed")
        self.assertEqual(self.take_home(), ["the status line: bash can't read it"])

    def test_with_none_set_there_is_none(self):
        self.assertEqual(self.take_home(), [])
        self.assertNotIn("statusLine", self.started()[1])

    def test_a_plain_one_goes_as_it_is(self):
        """A home folder that is only shortened to ~ is no file of this Mac's."""
        plain = 'd=$(pwd); if [ -n "$d" ]; then echo "${d/#$HOME/~}"; fi\n# a note\necho "a; b"'
        self.assertEqual(statusline.portable(plain).split("\n", 1)[1].strip(), plain)
