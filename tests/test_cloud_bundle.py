"""This Mac's side of what a linked cloud worker is given and asks for: the home bundle and its MCP servers, copies of other repositories, the
answers to its requests, its hq-asks on their way to HQ, and what comes back when it is retired. SSH, GitHub and `git archive` are stood in
for; no network is used."""
import base64
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

from harness import Case, git

from athena.caps import cloudlink, prs
from athena.caps.cloudlink import agent, answers, bundle, relay
from athena.kernel import ledger, store

NODE = {"name": "athena-01abc", "ip": "100.64.0.9", "online": True, "host_keys": []}
SHAPED = "ghp_" + "a1B2" * 9  # the shape of a token, and none
SERVERS = {"linear": {"type": "http", "url": "https://mcp.linear.app/mcp/readonly"},
           "grafana": {"command": "/usr/local/bin/mcp-grafana", "args": ["-disable-write"], "env": {"GRAFANA_URL": "https://grafana.example.com"}}}


def files_of(packed) -> dict:
    with tarfile.open(fileobj=io.BytesIO(packed)) as tar:
        return {member.name: tar.extractfile(member).read().decode("utf-8", "replace") for member in tar.getmembers()}


class Linked(Case):
    def setUp(self):
        super().setUp()
        self.claude = self.home / ".claude"
        self.told, self.asked, self.code, self.said = [], [], 0, ""
        self.worker = {"name": "w1", "repo": str(self.tmp / "code" / "mine"), "branch": "t/w1", "link": "tailnet", "cloud_session": "session_x"}
        self.link = self.make()
        with self.link._state() as state:
            state["runner"] = "r1"

    def make(self, **more):
        return cloudlink.Link("w1", self.worker, remote=self.remote, to_hq=self.told.append, on_report=lambda report, summary: None, **more)

    def remote(self, argv, input=None, timeout=None):
        self.asked.append((argv, json.loads(input) if input else None))
        return 0, "{}"

    def run_on(self, worker, command, input=None, timeout=None, node=None):
        self.asked.append((command, input))
        return self.code, self.said

    def put(self, path, text):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path


class Mcp(Linked):
    def test_linear_and_grafana_go_and_no_secret_does(self):
        self.write_config(rex={"cloud_mcp_servers": SERVERS})
        held = files_of(bundle.pack_home()[0])["mcp.json"]
        self.assertEqual(json.loads(held), {"mcpServers": SERVERS})
        self.assertFalse(bundle.has_secret(held))
        self.assertNotRegex(held, r"(?i)authorization|bearer|token|secret|api_?key")

    def test_a_server_that_holds_a_credential_is_left_out_and_named(self):
        for bad in ({"type": "http", "url": "https://x", "headers": {"Authorization": "Bearer abc"}}, {"command": "x", "env": {"SERVICE_TOKEN": "abc"}},
                    {"command": "x", "args": ["--key", SHAPED]}, {"command": "npx", "args": ["mcp-remote", "https://x", "--header", "Authorization: Bearer abc"]},
                    {"command": "x", "args": ["--token", "abc"]}, {"command": "x", "args": ["--api-key=abc"]}, {"type": "http", "url": "https://x/mcp?api_key=abc"},
                    {"type": "http", "url": "https://user:abc@x/mcp"}, {"command": "x", "args": ["--url=https://user:abc@x/mcp"]}):
            self.write_config(rex={"cloud_mcp_servers": {**SERVERS, "bad": bad}})
            packed, left = bundle.pack_home()
            self.assertEqual(list(json.loads(files_of(packed)["mcp.json"])["mcpServers"]), ["linear", "grafana"])
            self.assertEqual(len(left), 1)
            self.assertIn("MCP server bad: it holds a credential", left[0])
            self.assertNotIn(SHAPED, left[0])

    def test_the_knowledge_graph_is_this_runners_own_port_and_its_sign_in_stays_here(self):
        """Its real URL and the token for it are on this Mac (relay.py): what the runner is given, and the SSH that reaches it, hold neither."""
        real, token = "https://graph.example.com/mcp", "made-up-sign-in"
        self.put(self.home / ".claude.json", json.dumps({"mcpServers": {"knowledge-graph": {"type": "http", "url": real}}}))
        kept = {"mcpOAuth": {"knowledge-graph|1": {"serverName": "knowledge-graph", "serverUrl": real, "accessToken": token}}}
        self.write_config(rex={"cloud_mcp_servers": {**SERVERS, "knowledge-graph": {"type": "http", "url": "http://127.0.0.1:7471/mcp"}}})
        with mock.patch.object(relay.environment, "keychain", return_value=kept):
            self.assertEqual(relay.bearer(relay.upstream()), token, "this Mac has it")
            packed, left = bundle.pack_home(self.worker["repo"])
        files = files_of(packed)
        self.assertEqual(json.loads(files["mcp.json"])["mcpServers"]["knowledge-graph"], {"type": "http", "url": "http://127.0.0.1:7471/mcp"})
        self.assertEqual(left, [])
        given = json.dumps(files) + " ".join(cloudlink.ssh_argv(NODE, ["true"], home=self.tmp, to_relay="r.sock"))
        for held in (token, "graph.example.com", "Bearer"):
            self.assertNotIn(held, given)

    def test_none_is_named_until_the_config_does(self):
        self.assertNotIn("mcp.json", files_of(bundle.pack_home()[0]))


class HomeBundle(Linked):
    def setUp(self):
        super().setUp()
        self.put(self.claude / "CLAUDE.md", "# Global instructions")
        for name in ("unslop", "rex"):
            self.put(self.claude / f"skills/{name}/SKILL.md", name)
        self.put(self.claude / "skills/unslop/node_modules/x.js", "x")
        self.put(self.claude / "skills/unslop/refs/more.md", "more")
        self.put(self.claude / "skills/notes/readme.md", "no skill: it has no SKILL.md")
        self.put(self.claude / "settings.json", json.dumps({"autoMode": {"allow": ["x"]}, "env": {"KEY": "v"}, "hooks": {"Stop": []}}))
        self.put(self.claude / "projects" / agent.project_folder(self.worker["repo"]) / "memory/MEMORY.md", "- a note")
        self.put(self.claude / "projects/-other/memory/MEMORY.md", "- another project's")
        old, new, project = (self.tmp / "plugins" / name for name in ("old", "new", "project"))
        for folder in (old, new, project):
            self.put(folder / ".claude-plugin/plugin.json", folder.name)
        self.put(self.claude / "plugins/installed_plugins.json", json.dumps({"plugins": {"superpowers@market": [
            {"scope": "user", "installPath": str(old), "lastUpdated": "2026-01-01"}, {"scope": "user", "installPath": str(new), "lastUpdated": "2026-12-01"},
            {"scope": "project", "installPath": str(project), "lastUpdated": "2026-12-30"}]}}))
        self.write_config(rex={"cloud_plugins": ["superpowers", "gone"], "cloud_skip_skills": ["rex"], "cloud_mcp_servers": SERVERS})

    def test_what_is_in_it(self):
        packed, left = bundle.pack_home(self.worker["repo"])
        files = files_of(packed)
        self.assertEqual(sorted(files), ["claude/CLAUDE.md", "claude/skills/unslop/SKILL.md", "claude/skills/unslop/refs/more.md", "mcp.json", "memory/MEMORY.md",
                                         *(f"plugins/athena-worker/{name}" for name in (".claude-plugin/plugin.json", "hooks/hooks.json",
                                           "hooks/progress-mod/core.ts", "hooks/progress-mod/register.tsx", "tsconfig.json")),
                                         "plugins/superpowers/.claude-plugin/plugin.json", "settings.json"])
        self.assertTrue(files["claude/CLAUDE.md"].endswith("# Global instructions"))
        self.assertIn("does not hold here", files["claude/CLAUDE.md"])
        self.assertEqual(json.loads(files["settings.json"]), {"autoMode": {"allow": ["x"]}}, "nothing else of the settings goes")
        self.assertEqual(files["plugins/superpowers/.claude-plugin/plugin.json"], "new")
        self.assertEqual(files["memory/MEMORY.md"], "- a note")
        self.assertEqual(left, ["plugin gone: not installed here"])

    def test_what_reads_as_a_secret_stays_here_and_is_named(self):
        self.put(self.claude / "skills/unslop/.env", "A=b")
        self.put(self.claude / "skills/unslop/run.sh", f"curl -H 'Authorization: Bearer {SHAPED}'")
        outside = self.put(self.tmp / "outside.txt", "not the skill's")
        os.symlink(outside, self.claude / "skills/unslop/link.txt")
        packed, left = bundle.pack_home()
        self.assertFalse([name for name in files_of(packed) if name.endswith((".env", "run.sh", "link.txt"))])
        self.assertEqual(left[:2], ["claude/skills/unslop/.env: reads as a secret by its name", "claude/skills/unslop/run.sh: holds what reads as a secret"])
        self.assertNotIn(SHAPED, json.dumps(left))

    def send(self, **more):
        with mock.patch.object(cloudlink, "run_on", self.run_on):
            bundle.send(self.worker, self.link, NODE, **more)

    def test_it_is_sent_once_for_each_runner_and_hq_hears_what_was_left_out(self):
        self.send()
        self.send()
        self.assertEqual(len(self.asked), 1)
        command, given = self.asked[0]
        self.assertEqual(command, ["python3", cloudlink.AGENT, "home"])
        self.assertIn("claude/CLAUDE.md", files_of(base64.b64decode(given)))
        self.assertEqual(len(self.told), 1)
        self.assertIn("plugin gone: not installed here", self.told[0])
        with self.link._state() as state:
            state["runner"] = "r2"
        self.send()
        self.assertEqual(len(self.asked), 2, "a rebuilt machine has none of it")

    def test_a_connection_that_drops_is_tried_again_and_a_refusal_is_not(self):
        self.code, self.said = 255, "timed out"
        with self.assertRaises(cloudlink.LinkError):
            self.send()
        self.assertNotEqual(self.link.read().get("home"), "r1")
        self.code, self.said = 1, "Traceback"
        self.send()
        self.send()
        self.assertEqual(len(self.asked), 2)
        self.assertIn("starts without its home bundle", self.told[0])

    def test_two_callers_at_once_send_it_once(self):
        """Seen in review: setup's probe and the worker's own window both ask, and two bundles taken at once broke each other."""
        inside, most, lock = [], [], threading.Lock()

        def run_on(worker, command, input=None, timeout=None, node=None):
            with lock:
                inside.append(1)
                most.append(len(inside))
            time.sleep(0.2)
            with lock:
                inside.pop()
            return 0, ""
        with mock.patch.object(cloudlink, "run_on", run_on):
            callers = [threading.Thread(target=bundle.send, args=(self.worker, self.link, NODE)) for _ in range(3)]
            for caller in callers:
                caller.start()
            for caller in callers:
                caller.join()
        self.assertEqual(most, [1])

    def test_hq_hears_what_the_setup_script_could_not_install(self):
        self.send(setup_failed=["the package expect"])
        self.assertIn("was set up without: the package expect", self.told[-1])

    def test_it_goes_before_the_terminal_is_asked_for(self):
        order = []

        def remote(argv, input=None, timeout=None):
            order.append(argv[0])
            return 0, json.dumps({"runner": "r1", "terminal": "running"})

        def run_on(worker, command, input=None, timeout=None, node=None):
            order.append(command[-1] if command[-1] == "home" else "copy")
            return 0, ""
        link = cloudlink.Link("w1", self.worker, remote=remote, to_hq=self.told.append)
        with mock.patch.object(cloudlink, "node_of", return_value=NODE), mock.patch.object(cloudlink, "run_on", run_on), \
                mock.patch.object(cloudlink.gitops, "identity", return_value={}):
            cloudlink.ensure("w1", self.worker, link)
            self.assertEqual([word for word in order if word in ("home", "ensure")], ["home", "ensure"])

            # Its Claude looks for its MCP servers as it starts, so the relay's port is there before the bundle that it waits for
            self.write_config(rex={"cloud_mcp_servers": {"knowledge-graph": {"type": "http", "url": relay.URL}}})
            up = mock.Mock(wait=lambda seconds: order.append("relay"))
            order.clear()
            cloudlink.ensure("w1", self.worker, link, relayed=up)
            self.assertNotIn("relay", order, "it has its bundle: nothing waits")
            with link._state() as state:
                state["home"] = None
            cloudlink.ensure("w1", self.worker, link, relayed=up)
            self.assertEqual([word for word in order if word in ("relay", "home")], ["relay", "home"])


class Repos(Linked):
    def setUp(self):
        super().setUp()
        self.code_dir = self.tmp / "code"
        for name in ("mine", "charts", "configs", "other"):
            (self.code_dir / name / ".git").mkdir(parents=True)
        self.slugs = mock.patch.object(bundle.gitops, "github_slug", lambda folder: f"acme/{Path(folder).name}")
        self.slugs.start()
        self.addCleanup(self.slugs.stop)

    def names(self, brief="", repos=()):
        self.write_config(projects_dir=str(self.code_dir), rex={"cloud_repos": list(repos)})
        store.write_text(store.ensure("briefs") / "w1.md", brief)
        found, left = bundle.repos_for(self.worker)
        return [folder.name for folder in found], left

    def test_the_lists_then_those_the_brief_names_and_never_its_own(self):
        self.assertEqual(self.names("no repo named, though charts and other words are in it"), ([], []))
        self.assertEqual(self.names("see /root/Developer/configs.", ["charts", "mine", "gone"]), (["charts", "configs"], ["gone: no checkout of it here"]))
        self.assertEqual(self.names(f"read {self.code_dir}/other/x.py and acme/charts"), (["charts", "other"], []))
        self.assertEqual(self.names("not /root/Developer/configs-old, nor acme/charts-v2"), ([], []))

    def copy(self, archive=0, ssh=0, said=""):
        """One copy, with `git archive` and ssh stood in for: (its outcome, how each was called)."""
        calls = []

        class Archive:
            def __init__(self, argv, **kw):
                calls.append(argv)
                self.stdout, self.stderr, self.returncode = io.BytesIO(b"a tar"), io.BytesIO(b"fatal: no such ref"), archive

            def wait(self):
                return archive

            def kill(self):
                calls.append("killed")

        def run(argv, **kw):
            calls.append(argv)
            self.assertEqual(kw["stdin"].read(), b"a tar")
            return subprocess.CompletedProcess(argv, ssh, "", said)
        with mock.patch.object(bundle.subprocess, "Popen", Archive), mock.patch.object(bundle.subprocess, "run", run), \
                mock.patch.object(bundle.gitops, "git", return_value=""), mock.patch.object(bundle.gitops, "default_branch", return_value="main"):
            return bundle.copy_repo(self.worker, self.code_dir / "charts", NODE), calls

    def test_a_copy_is_origins_default_branch_archived_over_athenas_own_ssh(self):
        (reached, why), (archive, ssh) = self.copy()
        self.assertEqual((reached, why), (True, ""))
        self.assertEqual(archive, ["git", "-C", str(self.code_dir / "charts"), "archive", "--format=tar.gz", "origin/main"])
        self.assertEqual((ssh[0], ssh[-2]), ("ssh", "root@100.64.0.9"))
        self.assertIn("ClearAllForwardings=yes", ssh)
        for words in ("tar xzf - -C .new-charts", "chmod -R a-w .new-charts", "mv .new-charts charts", "cd /root/Developer"):
            self.assertIn(words, ssh[-1])
        self.assertLess(ssh[-1].index("tar xzf"), ssh[-1].index("mv .new-charts"), "it takes the name when all of it is there")

    def test_what_went_wrong_is_told_apart(self):
        self.assertEqual(self.copy(ssh=1, said="tar: no space")[0], (True, "charts: tar: no space"))
        self.assertFalse(self.copy(ssh=255, said="closed")[0][0], "the connection: to be tried again")
        self.assertIn("git archive origin/main failed: fatal: no such ref", self.copy(archive=128, ssh=2)[0][1])

    def test_each_runner_gets_its_copies_once_and_hq_hears_of_those_that_failed(self):
        outcomes = {"charts": (True, ""), "configs": (True, "configs: no space")}
        folders = [self.code_dir / name for name in outcomes]
        with mock.patch.object(bundle, "copy_repo", side_effect=lambda worker, folder, node: outcomes[folder.name]) as copy:
            bundle.copy_repos(self.worker, self.link, NODE, folders, ["gone: no checkout of it here"])
            bundle.copy_repos(self.worker, self.link, NODE, folders)
        self.assertEqual(copy.call_count, 2)
        self.assertEqual(self.told, ["cloud worker w1 has no copy of these repositories: gone: no checkout of it here; configs: no space"])
        self.assertIsNone(bundle.start_copies(self.worker, self.link, NODE))

    def test_a_dropped_connection_leaves_them_to_be_copied_again(self):
        with mock.patch.object(bundle, "copy_repo", return_value=(False, "")):
            bundle.copy_repos(self.worker, self.link, NODE, [self.code_dir / "charts"])
        self.assertIsNone(self.link.read().get("repos"))

    def test_an_archive_holds_what_is_on_origin_and_nothing_of_the_checkout(self):
        """The real `git archive`, unpacked by the command the runner is given, in a folder of this test's own."""
        repo = self.repo("charts")
        (repo / "a.txt").write_text("pushed")
        git(repo, "add", "a.txt")
        git(repo, "commit", "-q", "-m", "two")
        git(repo, "push", "-q")
        (repo / "a.txt").write_text("changed here")
        (repo / "secret.env").write_text("x")
        said = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar.gz", "origin/main"], capture_output=True, check=True).stdout
        self.assertEqual({name: text for name, text in files_of(said).items() if not name.startswith("pax")}, {"a.txt": "pushed"})


ROWS = [{"id": "PRRT_bot", "author": "reviewer", "bot": True, "path": "a.py", "line": 1, "outdated": False, "body": "x", "url": "u"},
        {"id": "PRRT_ada", "author": "ada", "bot": False, "path": "a.py", "line": 2, "outdated": False, "body": "y", "url": "u"}]


class Answers(Linked):
    def setUp(self):
        super().setUp()
        self.gh = mock.Mock(return_value=json.dumps({"data": {"addPullRequestReviewThreadReply": {"comment": {"url": "https://reply"}}}}))
        for name, value in (("summary", mock.Mock(return_value={"slug": "o/r", "number": 7})), ("threads", mock.Mock(return_value=ROWS)), ("gh", self.gh)):
            patch = mock.patch.object(prs, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def ask(self, **entry):
        """The answer that went back to the runner."""
        answers.answer(self.link, {"seq": 4, **entry})
        argv, given = self.asked[-1]
        self.assertEqual((argv, given["seq"]), (["answer"], 4))
        return given["ok"], given["text"]

    def test_threads_are_those_of_the_workers_own_pr(self):
        ok, text = self.ask(kind="threads", repo="/elsewhere", branch="main")
        self.assertEqual((ok, json.loads(text)), (True, ROWS))
        prs.summary.assert_called_once_with(self.worker["repo"], "t/w1")
        prs.threads.assert_called_once_with("o/r", 7)

    def test_a_reply_is_posted_in_the_thread(self):
        self.assertEqual(self.ask(kind="review-thread", action="reply", thread="PRRT_ada", body="@file is fixed"), (True, "https://reply"))
        args = self.gh.call_args[0]
        self.assertEqual(args[:2], ("api", "graphql"))
        self.assertIn("addPullRequestReviewThreadReply", args[3])
        self.assertEqual(args[4:], ("-f", "id=PRRT_ada", "-f", "body=@file is fixed"))

    def test_only_a_bots_thread_is_resolved(self):
        self.assertEqual(self.ask(kind="review-thread", action="resolve", thread="PRRT_bot"), (True, "resolved"))
        self.assertIn("resolveReviewThread", self.gh.call_args[0][3])
        self.gh.reset_mock()
        ok, text = self.ask(kind="review-thread", action="resolve", thread="PRRT_ada")
        self.assertFalse(ok)
        self.assertIn("a person's is theirs to resolve", text)
        self.gh.assert_not_called()

    def test_a_thread_of_another_pr_an_empty_reply_and_no_such_action_are_refused(self):
        for entry in ({"action": "reply", "thread": "PRRT_else", "body": "x"}, {"action": "reply", "thread": "PRRT_bot", "body": " "},
                      {"action": "delete", "thread": "PRRT_bot"}):
            self.assertFalse(self.ask(kind="review-thread", **entry)[0], entry)
        self.gh.assert_not_called()

    def test_a_worker_with_no_pr_and_a_github_that_fails_are_answered_too(self):
        prs.threads.side_effect = prs.GhError("rate limit")
        self.assertEqual(self.ask(kind="threads"), (False, "rate limit"))
        prs.summary.return_value = None
        self.assertIn("no PR was found for t/w1", self.ask(kind="threads")[1])

    def send_file(self, data=b"\x89PNG", name="shot.png", said=None, **more):
        self.said = base64.b64encode(data if said is None else said).decode()
        with mock.patch.object(cloudlink, "run_on", self.run_on):
            return self.ask(kind="file", path="/tmp/shot.png", name=name, size=len(data), sha256=hashlib.sha256(data).hexdigest(), **more)

    def test_a_file_is_kept_here_and_hq_is_told_where(self):
        self.assertEqual(self.send_file(note="the new\npage"), (True, "HQ has shot.png"))
        target = store.path("cloud-files", "w1", "4-shot.png")
        self.assertEqual((target.read_bytes(), target.stat().st_mode & 0o777), (b"\x89PNG", 0o600))
        self.assertEqual(self.told, [f"cloud worker w1 sent a file: {target} (the new page)"])
        self.assertEqual(self.asked[0][0], ["python3", cloudlink.AGENT, "give", "/tmp/shot.png"])

    def test_a_files_name_can_name_no_other_place(self):
        self.send_file(name="../../../.ssh/x y")
        self.assertEqual([path.name for path in store.path("cloud-files", "w1").iterdir()], ["4-ssh-x-y"])

    def test_a_file_that_is_not_what_was_named_is_refused(self):
        self.assertIn("it changed while it was sent", self.send_file(said=b"else")[1])
        self.assertFalse(self.ask(kind="file", path="/x", name="x", size=agent.SENDABLE + 1, sha256="")[0])
        self.assertEqual(self.told, [])

    def test_an_answer_that_did_not_get_there_goes_again_and_the_work_is_not_done_twice(self):
        """Seen in review: one try, and a reply that was posted was never heard of by the worker that was told to wait for it."""
        sent, down = [], [True]

        def remote(argv, input=None, timeout=None):
            sent.append(json.loads(input))
            return (255, "closed") if down[0] else (0, "{}")
        self.link.remote = remote
        answers.answer(self.link, {"seq": 4, "kind": "review-thread", "action": "reply", "thread": "PRRT_bot", "body": "x"})
        self.assertEqual(len(self.link.read()["answers"]), 1)
        down[0] = False
        answers.give(self.link)
        answers.give(self.link)
        self.assertEqual([one["text"] for one in sent], ["https://reply", "https://reply"])
        self.assertEqual((self.gh.call_count, self.link.read()["answers"]), (1, []))

    def test_a_request_cut_off_here_is_answered_too(self):
        link = self.make(answer=lambda entry: None)  # this process ended while at it
        link.take_lines(json.dumps({"seq": 4, "kind": "threads"}))
        answers.give(link)
        self.assertEqual(self.asked, [], "it may still be at it")
        answers.give(link, now=time.time() + answers.ABANDONED + 1)
        argv, given = self.asked[-1]
        self.assertEqual((argv, given["seq"], given["ok"]), (["answer"], 4, False))
        self.assertIn("look whether it was done", given["text"])

    def test_the_outboxs_reader_hands_each_request_on_once(self):
        handed = []
        link = self.make(answer=handed.append)
        lines = "\n".join(json.dumps({"seq": at, "kind": kind}) for at, kind in enumerate(answers.KINDS, 1))
        link.take_lines(lines)
        link.take_lines(lines)
        self.assertEqual([entry["kind"] for entry in handed], ["threads", "review-thread", "file"])


class AskHq(Linked):
    def ask(self, *items, seq=3):
        self.link.take_lines(json.dumps({"seq": seq, "kind": "hq-ask", "items": [dict(zip(("tool", "goal", "outcome", "text"), item)) for item in items]}))
        return self.told[-1]

    def test_each_kind_reaches_hq_as_a_message_that_names_the_worker_and_how_to_answer(self):
        for at, tool in enumerate(agent.ASKS, 1):
            said = self.ask((tool, "find the slow one", "its name", "last 24 h"), seq=at)
            self.assertIn(f"hq-ask #{at} from cloud worker w1 ({tool})", said)
            self.assertIn(f'athena send w1 "hq-ask #{at}: <the result>"', said)
            self.assertIn(f"[{tool}] goal: find the slow one\n   outcome: its name\n   context: last 24 h", said)
        self.assertEqual((len(self.told), self.asked), (len(agent.ASKS), []), "nothing is run, and nothing answered, by itself")

    def test_a_batch_is_one_message_for_one_reply(self):
        said = self.ask(("prod-db", "g1", "o1", ""), ("slack", "g2", "o2", "the thread"), ("prod-db", "g3", "o3", ""))
        self.assertEqual(len(self.told), 1)
        self.assertIn("(prod-db, slack)", said)
        self.assertIn("answer in one reply", said)
        self.assertEqual(re.findall(r"^(\d)\. \[(\S+)\] goal: (\S+)$", said, re.M), [("1", "prod-db", "g1"), ("2", "slack", "g2"), ("3", "prod-db", "g3")])

    def test_it_is_on_record_until_hq_answers_it(self):
        self.ask(("slack", "g", "o", ""))
        self.assertIn("1 hq-ask waiting for HQ", self.link.words())
        self.assertIn("hq-ask #3", answers.waiting(self.link.read())[0])
        self.link.send("rebase on main, please")
        self.assertEqual(len(answers.waiting(self.link.read())), 1)
        self.link.send("hq-ask #3: here it is")
        self.assertEqual(answers.waiting(self.link.read()), [])
        self.assertNotIn("hq-ask", self.link.words())

    def test_a_terminals_control_characters_do_not_get_through(self):
        self.assertNotIn("\x1b", self.ask(("slack", "g\x1b[2J", "o", "")))


class BroughtBack(Linked):
    def back(self):
        ledger.append("spawn", "w1", repo=self.worker["repo"], branch="t/w1", cloud=True)
        with mock.patch.object(cloudlink, "run_on", self.run_on):
            return cloudlink.leave("w1", self.worker)

    def test_its_transcript_and_work_folder_are_here_before_the_machine_is_let_go(self):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as tar:
            agent.add_file(tar, "transcript/s.jsonl", b"{}")
            agent.add_file(tar, "athena/notes.md", b"n")
            agent.add_file(tar, "../../escape", b"x")
        self.said = base64.b64encode(out.getvalue()).decode()
        said = self.back()
        kept = Path(ledger.get("w1")["cloud_kept"])
        self.assertEqual(kept.parent, store.path("cloud-files", "w1"))
        self.assertEqual(sorted(str(p.relative_to(kept)) for p in kept.rglob("*") if p.is_file()), ["athena/notes.md", "transcript/s.jsonl"])
        self.assertIn(f"its transcript and work folder are in {kept} (1 entries left out)", said)
        self.assertEqual(self.asked[0][0], ["python3", cloudlink.AGENT, "pack"])
        self.assertIn("release", self.asked[1][0][-1])

    def test_a_machine_that_is_gone_does_not_stop_the_retire_and_it_is_said(self):
        self.code, self.said = 255, "its runner is not on the tailnet yet"
        said = self.back()
        self.assertIn("could not be copied here (its runner is not on the tailnet yet)", said)
        self.code, self.said = 0, "not base64!"
        self.assertIn("could not be read", self.back())

    def test_a_damaged_archive_does_not_keep_the_machine_from_being_let_go(self):
        with mock.patch.object(bundle.agent, "unpack", side_effect=zlib.error("incorrect data check")):
            self.assertIn("could not be read (error: incorrect data check)", self.back())
        self.assertIn("release", self.asked[-1][0][-1])


if __name__ == "__main__":
    unittest.main()
