"""`athena cloud-link setup` (athena/caps/cloudlink/setup.py and the files beside it): the merge into a tailnet's policy, the calls to
Tailscale's and Claude Code's services, the install of Tailscale's programs, the clipboard, the flow, and doctor's line on an old
setup script. Every service is a stand-in: nothing here reaches the network, the clipboard, the Keychain or a tailnet."""
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from harness import Case

from athena.caps import cloudlink, doctor
from athena.caps.cloudlink import agent, environment, policy, programs, setup, tailnet, web
from athena.kernel import caps, config, ledger, store, world

ALLOW_ALL = """// Example/default ACLs for unrestricted connections.
{
	// Declare static groups of users.
	"acls": [
		// Allow all connections.
		// Comment this section out if you want to define specific restrictions.
		{"action": "accept", "src": ["*"], "dst": ["*:*"]},
	],

	// Define users and devices that can use Tailscale SSH.
	"ssh": [
		// Allow all users to SSH into their own devices in check mode.
		{
			"action": "check",
			"src":    ["autogroup:member"],
			"dst":    ["autogroup:self"],
			"users":  ["autogroup:nonroot", "root"],
		},
	],
}
"""


class Merge(unittest.TestCase):
    def merged(self, text):
        new, changes, notes = policy.merge(text)
        self.assertEqual(policy.merge(new)[:2], (new, []), "a second run changes nothing")
        return new, changes, policy.parse(new)

    def test_the_default_policy_gets_the_rules_and_its_allow_all_is_narrowed(self):
        new, changes, held = self.merged(ALLOW_ALL)
        self.assertEqual(held["acls"], [{"action": "accept", "src": ["autogroup:member"], "dst": ["*:*"]}])
        self.assertEqual(held["tagOwners"], {"tag:athena-cloud": ["autogroup:admin"], "tag:athena-hq": ["autogroup:admin"]})
        self.assertIn({"src": ["tag:athena-hq"], "dst": ["tag:athena-cloud"], "ip": ["tcp:22"]}, held["grants"])
        self.assertIn({"action": "accept", "src": ["tag:athena-hq"], "dst": ["tag:athena-cloud"], "users": ["root"]}, held["ssh"])
        self.assertEqual(held["tests"][0]["src"], "tag:athena-cloud")
        self.assertIn("tag:athena-hq:22", held["tests"][0]["deny"])
        self.assertEqual(len(changes), 6, changes)

    def test_every_comment_and_rule_of_the_users_is_kept_as_it_is_written(self):
        new, _, _ = self.merged(ALLOW_ALL)
        for line in ALLOW_ALL.splitlines():
            self.assertIn(line.replace('"src": ["*"]', '"src": ["autogroup:member"]'), new.splitlines())

    def test_a_policy_that_has_it_all_is_not_changed(self):
        new, _, _ = self.merged(ALLOW_ALL)
        self.assertEqual(policy.merge(new), (new, [], []))

    def test_rules_written_by_hand_another_way_count_too(self):
        text = """{"TagOwners": {"tag:athena-cloud": [], "tag:athena-hq": ["me@example.com"]},
            "ACLs": [{"action": "accept", "src": ["tag:athena-hq", "me@example.com"], "dst": ["tag:athena-cloud:22"]}],
            "ssh": [{"action": "accept", "src": ["tag:athena-hq", "me@example.com"], "dst": ["tag:athena-cloud"], "users": ["root", "x"]}],
            "tests": [{"src": "tag:athena-cloud", "deny": ["tag:athena-hq:22"]}]}"""
        self.assertEqual(policy.merge(text), (text, [], []))

    def test_an_ssh_rule_that_asks_or_a_grant_with_conditions_is_not_the_rule(self):
        text = """{"grants": [{"src": ["tag:athena-hq"], "dst": ["tag:athena-cloud"], "ip": ["tcp:22"], "srcPosture": ["posture:x"]}],
            "ssh": [{"action": "check", "src": ["tag:athena-hq"], "dst": ["tag:athena-cloud"], "users": ["root"]}]}"""
        _, _, held = self.merged(text)
        self.assertEqual((len(held["grants"]), len(held["ssh"])), (2, 2))

    def test_the_users_own_rules_and_comments_stay_and_the_star_keeps_their_other_tags(self):
        text = """{
  /* ours */
  "groups": {"group:eng": ["a@example.com", "b@example.com"]}, // people
  "tagOwners": { // who may tag
    "tag:server": ["group:eng"] // no trailing comma
  },
  "grants": [
    {"src": ["*"], "dst": ["tag:server"], "ip": ["tcp:443"]}, // "*" in a comment stays
    {"src": ["group:eng"], "dst": ["*"], "ip": ["*"]}
  ],
  "tests": [ // mine
    {"src": "a@example.com", "accept": ["tag:server:443"]}
  ]
}"""
        new, changes, held = self.merged(text)
        self.assertEqual(held["grants"][1]["src"], ["autogroup:member", "tag:server"])
        self.assertEqual(held["grants"][2], {"src": ["group:eng"], "dst": ["*"], "ip": ["*"]})
        self.assertEqual(held["tagOwners"]["tag:server"], ["group:eng"])
        self.assertEqual(len(held["tests"]), 2)
        self.assertIn("tag:server:22", held["tests"][0]["deny"])
        for kept in ("/* ours */", "// people", "// who may tag", "// no trailing comma", '// "*" in a comment stays', "// mine",
                     '    {"src": ["group:eng"], "dst": ["*"], "ip": ["*"]}'):
            self.assertIn(kept, new)
        self.assertIn('\n    "tag:athena-cloud": ["autogroup:admin"],', new, "indented as the file is")
        self.assertTrue(any("narrowed" in change for change in changes))

    def test_what_a_star_also_covered_is_said(self):
        _, _, notes = policy.merge(ALLOW_ALL)
        self.assertRegex(" ".join(notes), "shared.*subnet")

    def test_no_rules_at_all_means_allow_all_so_the_same_is_written_for_members(self):
        _, _, held = self.merged("{}")
        self.assertIn({"src": ["autogroup:member"], "dst": ["*"], "ip": ["*"]}, held["grants"])

    def test_an_empty_rule_list_allows_nothing_and_still_does(self):
        _, _, held = self.merged('{"acls": []}')
        self.assertEqual(held["acls"], [])
        self.assertEqual(len(held["grants"]), 1)

    def test_a_source_that_covers_the_runners_and_cannot_be_narrowed_safely_stops_it(self):
        for src in ("tag:athena-cloud", "autogroup:tagged", "100.64.0.0/10", "0.0.0.0/0", "everyone"):
            text = json.dumps({"hosts": {"everyone": "100.64.0.0/10"}, "acls": [{"action": "accept", "src": [src], "dst": ["*:*"]}]})
            with self.assertRaisesRegex(policy.PolicyError, re.escape(src)):
                policy.merge(text)

    def test_a_part_of_the_tailnets_addresses_covers_runners_too_also_through_a_named_set(self):
        sets = {"ipset:all": ["add 100.64.0.0/10"], "ipset:outer": ["add ipset:all", "remove 100.64.0.1"], "ipset:small": ["add 192.168.1.0/24"]}
        for src in ("100.64.0.0/11", "100.96.0.0/12", "100.81.0.0/16", "100.64.0.0-100.100.0.0", "fd7a:115c:a1e0::/64", "ipset:all", "ipset:outer",
                    "ipset:unknown"):
            with self.assertRaisesRegex(policy.PolicyError, re.escape(src)):
                policy.merge(json.dumps({"ipsets": sets, "grants": [{"src": [src], "dst": ["tag:web"], "ip": ["tcp:443"]}]}))
        policy.merge(json.dumps({"ipsets": sets, "grants": [{"src": ["ipset:small"], "dst": ["tag:web"], "ip": ["tcp:443"]}]}))

    def test_one_address_or_a_small_range_is_the_users_business(self):
        policy.merge('{"acls": [{"action": "accept", "src": ["100.64.0.7", "192.168.0.0/24", "h"], "dst": ["*:*"]}], "hosts": {"h": "100.1.1.1"}}')

    def test_a_policy_that_does_not_parse_is_refused_with_where(self):
        for text in ('{"acls": [}', "[]", '{"acls": {}}', '{"a": 1', '{"a": "x'):
            with self.assertRaises(policy.PolicyError):
                policy.merge(text)


TOKEN = "tskey-api-kTEST1CNTRL-topsecret"
HQ_SECRET, RUNNER_SECRET = "tskey-client-kHQ1CNTRL-hqsecret", "tskey-client-kCLOUD1CNTRL-cloudsecret"


class FakeTailscale:
    """Tailscale's API as its own specification has it: the policy behind an ETag, and the keys."""

    def __init__(self, text=ALLOW_ALL, clients=()):
        self.text, self.clients, self.asked, self.refuse, self.validity = text, list(clients), [], {}, ""

    def etag(self):
        return '"' + hashlib.sha256(self.text.encode()).hexdigest()[:12] + '"'

    def __call__(self, method, url, headers=None, body=None, timeout=30):
        path = url.split("/tailnet/-/")[-1] if "/tailnet/-/" in url else url
        self.asked.append((method, path, headers, body))
        if (method, path) in self.refuse:
            return self.refuse[method, path]
        if url.endswith("/oauth/token"):
            return 200, {}, json.dumps({"access_token": "short-lived", "expires_in": 3600})
        if (method, path) == ("GET", "acl"):
            return 200, {"etag": self.etag()}, self.text
        if (method, path) == ("POST", "acl/validate"):
            return 200, {}, self.validity
        if (method, path) == ("POST", "acl"):
            if headers["If-Match"] != self.etag():
                return 412, {}, json.dumps({"message": "precondition failed, invalid old hash"})
            self.text = body
            return 200, {"etag": self.etag()}, body
        if (method, path) == ("GET", "keys?all=true"):
            return 200, {}, json.dumps({"keys": self.clients})
        if (method, path) == ("POST", "keys"):
            asked = json.loads(body)
            secret = HQ_SECRET if asked["tags"] == ["tag:athena-hq"] else RUNNER_SECRET
            self.clients.append({"id": tailnet.client_id(secret), **{k: asked[k] for k in ("keyType", "tags", "scopes")}})
            return 200, {}, json.dumps({"id": tailnet.client_id(secret), "key": secret})
        raise AssertionError((method, url))

    def wrote(self) -> list:
        return [(method, path) for method, path, _, _ in self.asked if method != "GET" and path != "acl/validate"]


class Api(unittest.TestCase):
    def test_a_policy_is_written_only_over_the_one_that_was_read(self):
        fake = FakeTailscale()
        net = tailnet.Tailnet(TOKEN, fake)
        text, etag = net.policy()
        net.write(text + "\n// mine", etag)
        self.assertEqual(fake.asked[-1][2]["If-Match"], etag)
        with self.assertRaisesRegex(tailnet.TailnetError, "changed by someone else.*nothing was written"):
            net.write(text + "\n// late", etag)
        self.assertTrue(fake.text.endswith("// mine"))

    def test_a_policy_without_an_etag_is_not_worked_on(self):
        with self.assertRaisesRegex(tailnet.TailnetError, "ETag"):
            tailnet.Tailnet(TOKEN, lambda *a, **k: (200, {}, "{}")).policy()

    def test_a_policy_tailscale_refuses_is_an_error_though_the_answer_is_200(self):
        fake = FakeTailscale()
        net = tailnet.Tailnet(TOKEN, fake)
        for fine in ("", "{}"):
            fake.validity = fine
            net.validate("{}")
        for bad in ('{"message": "test(s) failed", "data": [{"user": "tag:athena-cloud", "errors": ["reached"]}]}', "<html>"):
            fake.validity = bad
            with self.assertRaisesRegex(tailnet.TailnetError, "not written"):
                net.validate("{}")

    def test_a_warning_is_told_and_does_not_stop_a_policy_tailscale_takes(self):
        fake = FakeTailscale()
        fake.validity = '{"message": "warning(s) found", "data": [{"user": "group:x", "warnings": ["empty group"]}]}'
        self.assertIn("empty group", tailnet.Tailnet(TOKEN, fake).validate("{}"))
        fake.validity = '{"message": "warning(s) found", "data": [{"user": "x", "errors": ["reached"]}]}'
        with self.assertRaises(tailnet.TailnetError):
            tailnet.Tailnet(TOKEN, fake).validate("{}")

    def test_an_oauth_client_stands_for_its_token(self):
        fake = FakeTailscale()
        tailnet.Tailnet(HQ_SECRET, fake).policy()
        self.assertEqual(fake.asked[-1][2]["Authorization"], "Bearer short-lived")

    def test_no_error_ever_holds_the_credential(self):
        for status in (400, 401, 403, 500):
            with self.assertRaises(tailnet.TailnetError) as caught:
                tailnet.Tailnet(TOKEN, lambda *a, **k: (status, {}, json.dumps({"message": f"bad key {TOKEN}"}))).policy()
            self.assertNotIn("topsecret", str(caught.exception))

    def test_a_client_is_made_for_one_tag_and_auth_keys_alone(self):
        fake = FakeTailscale()
        self.assertEqual(tailnet.Tailnet(TOKEN, fake).make_client("tag:athena-hq", "athena hq"), ("kHQ1CNTRL", HQ_SECRET))
        self.assertEqual(json.loads(fake.asked[-1][3]), {"keyType": "client", "description": "athena hq", "scopes": ["auth_keys"], "tags": ["tag:athena-hq"]})


class Web(Case):
    def test_it_is_shut_where_the_real_world_is(self):
        with self.assertRaises(world.Off):
            web.send("GET", "https://example.invalid/")
        with self.assertRaises(world.Off):
            web.download("https://example.invalid/", self.tmp / "x", "0" * 64)

    def test_a_redirect_is_not_followed_with_the_credential(self):
        self.assertIsNone(web._Stay().redirect_request(None, None, 302, "", {}, "https://elsewhere.invalid/"))

    def download(self, data, sha256):
        with mock.patch.object(web.world, "require"), mock.patch.object(web.urllib.request, "urlopen", return_value=io.BytesIO(data)):
            web.download("https://go.dev/dl/x", self.tmp / "x", sha256)

    def test_a_download_that_is_not_what_was_listed_is_refused_and_removed(self):
        self.download(b"go", hashlib.sha256(b"go").hexdigest())
        self.assertEqual((self.tmp / "x").read_bytes(), b"go")
        with self.assertRaisesRegex(web.WebError, "Nothing was installed"):
            self.download(b"not go", hashlib.sha256(b"go").hexdigest())
        self.assertFalse((self.tmp / "x").exists())


class Programs(Case):
    RELEASE = {"version": "go1.27.5", "stable": True, "files": [
        {"filename": f"go1.27.5.darwin-{cpu}.tar.gz", "os": "darwin", "arch": cpu, "kind": kind, "sha256": "a" * 64, "size": 1}
        for cpu in ("arm64", "amd64") for kind in ("archive",)]}

    def setUp(self):
        super().setUp()
        self.into, self.ran, self.says = self.tmp / "bin", [], "1.106.6"
        self.go_on_path, self.go_version = "/x/go", "go1.27.4"
        for target, name, new in ((web, "get_json", lambda url: {"Version": "1.106.6"} if "tailscale" in url else [self.RELEASE]),
                                  (web, "download", self.download), (programs.shutil, "which", lambda name: self.go_on_path)):
            patch = mock.patch.object(target, name, new)
            patch.start()
            self.addCleanup(patch.stop)
        self.downloads = []

    def download(self, url, target, sha256):
        self.downloads.append((url, sha256))

    def run_it(self, argv, env=None, timeout=60):
        argv = [str(part) for part in argv]
        self.ran.append((argv, env))
        if argv[1:] == ["env", "GOVERSION"]:
            return 0, self.go_version
        if argv[1] == "install":
            Path(env["GOBIN"]).mkdir()
            for name in programs.NAMES:
                (Path(env["GOBIN"]) / name).write_text("built")
            return 0, ""
        return 0, self.says + "\n  go version: x"

    def install(self):
        return programs.install(self.into, lambda text: None, self.run_it)

    def test_it_builds_the_stable_release_with_every_module_checked_and_keeps_only_the_programs(self):
        self.assertEqual(self.install(), "1.106.6")
        argv, env = next((argv, env) for argv, env in self.ran if argv[1] == "install")
        self.assertIn("-X tailscale.com/version.shortStamp=1.106.6", argv.pop(2))
        self.assertEqual(argv, ["/x/go", "install", "tailscale.com/cmd/tailscale@v1.106.6", "tailscale.com/cmd/tailscaled@v1.106.6"])
        self.assertEqual((env["GOSUMDB"], env["GOENV"]), ("sum.golang.org", "off"))
        self.assertFalse({"GONOSUMDB", "GOPRIVATE", "GOINSECURE", "GONOSUMCHECK"} & set(env))
        self.assertEqual(sorted(p.name for p in self.into.iterdir()), ["tailscale", "tailscaled"])
        self.assertFalse(Path(env["HOME"]).exists(), "the build's folder is gone")
        self.assertFalse([argv for argv, _ in self.ran if "sudo" in argv or "brew" in argv])

    def test_a_mac_without_go_or_with_an_old_one_gets_it_for_the_build_checked(self):
        for self.go_on_path, self.go_version in ((None, ""), ("/x/go", "go1.20.1")):
            self.downloads.clear()
            self.install()
            self.assertRegex(self.downloads[0][0], r"^https://go\.dev/dl/go1\.27\.5\.darwin-")
            self.assertEqual(self.downloads[0][1], "a" * 64)

    def test_a_checksum_that_does_not_match_stops_it_before_anything_runs(self):
        self.go_on_path = None
        with mock.patch.object(web, "download", side_effect=web.WebError("is not what its publisher lists")):
            with self.assertRaises(web.WebError):
                self.install()
        self.assertEqual((self.ran, self.into.exists()), ([], False))

    def test_a_build_that_says_another_version_is_not_installed(self):
        self.says = "1.90.0"
        with self.assertRaisesRegex(programs.ProgramError, "not installed"):
            self.install()
        self.assertFalse(self.into.exists())

    def test_a_pair_is_used_together_athenas_own_where_setup_had_to_build_it(self):
        own = cloudlink.programs_dir()
        self.assertEqual(cloudlink.tool("tailscale"), "tailscale", "PATH's")
        own.mkdir(parents=True)
        for name in programs.NAMES:
            (own / name).write_text("")
        self.assertEqual([cloudlink.tool(name) for name in programs.NAMES], [str(own / name) for name in programs.NAMES])
        (own / "tailscaled").unlink()
        self.assertEqual(cloudlink.tool("tailscale"), "tailscale", "never half of one and half of the other")


class ClaudeEnvironment(Case):
    WHO = {"token": "claude-secret", "organization": "org-1"}

    def test_a_new_one_has_all_but_the_secret_and_reads_back_as_right(self):
        asked = []

        def send(method, url, headers, body=None):
            asked.append((method, url, headers, json.loads(body)))
            return 200, {}, json.dumps({"environment_id": "env_new", **json.loads(body)})
        self.assertEqual(environment.make(self.WHO, "#!/bin/bash\n", send), "env_new")
        method, url, headers, body = asked[0]
        self.assertEqual((method, url), ("POST", "https://api.anthropic.com/v1/environment_providers/cloud/create"))
        self.assertEqual((headers["Authorization"], headers["x-organization-uuid"]), ("Bearer claude-secret", "org-1"))
        self.assertEqual(environment.compare(body, "#!/bin/bash"), {"script": "ok", "network": "ok"})

    def test_what_the_answer_does_not_say_is_not_guessed(self):
        self.assertEqual(environment.compare({"environment_id": "env_1"}, "x"), {"script": None, "network": None})
        self.assertEqual(environment.compare({"config": {"init_script": None, "network_config": {"allowed_hosts": ["tailscale.com"]}}}, "x"),
                         {"script": "differs", "network": "differs"})

    def test_an_answer_that_is_not_the_expected_one_says_so_without_the_sign_in(self):
        for status, text in ((404, "gone"), (200, "<html>"), (200, "{}"), (401, '{"error": "claude-secret"}')):
            with self.assertRaises(environment.CloudEnvironmentError) as caught:
                environment.listed(self.WHO, lambda *a, **k: (status, {}, text))
            self.assertNotIn("claude-secret", str(caught.exception))

    def test_the_sign_in_is_claude_codes_own_and_one_that_ran_out_is_left_to_it(self):
        (self.home / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationUuid": "org-1"}}))
        held = {"accessToken": "t", "expiresAt": (time.time() + 60) * 1000}
        found = lambda: SimpleNamespace(stdout=json.dumps({"claudeAiOauth": held}), returncode=0)  # noqa: E731
        with mock.patch.object(environment.world, "run", side_effect=lambda *a, **k: found()):
            self.assertEqual(environment.sign_in(), {"token": "t", "organization": "org-1"})
            held["expiresAt"] = 1000
            with self.assertRaisesRegex(environment.CloudEnvironmentError, "open `claude` once"):
                environment.sign_in()


class FakeConsole(setup.Console):
    def __init__(self, yes=False, lines=(), secrets=(), no=()):
        super().__init__(yes)
        self.out, self.lines, self.secrets, self.no, self.asked = [], list(lines), list(secrets), no, []

    def say(self, text=""):
        self.out.append(text)

    def agree(self, question):
        self.asked.append(question)
        return not any(part in question for part in self.no)

    def line(self, question):
        self.asked.append(question)
        return self.lines.pop(0) if self.lines else ""

    def hidden(self, question):
        self.asked.append(question)
        return self.secrets.pop(0) if self.secrets else ""

    @property
    def text(self):
        return "\n".join(self.out)


class Board:
    """A clipboard that is only a value here."""

    def __init__(self, held=b"mine"):
        self.held, self.seen = held, []

    def run(self, tool, data=None):
        if tool == "pbcopy":
            self.held = data
            self.seen.append(data)
        return self.held


class TheClipboard(unittest.TestCase):
    def setUp(self):
        self.board = Board()
        patch = mock.patch.object(setup.Clipboard, "_run", staticmethod(self.board.run))
        patch.start()
        self.addCleanup(patch.stop)

    def test_what_was_on_it_comes_back_also_when_the_person_stops(self):
        with self.assertRaises(KeyboardInterrupt), setup.Clipboard() as lent:
            lent.put("a secret")
            self.assertEqual(self.board.held, b"a secret")
            raise KeyboardInterrupt
        self.assertEqual(self.board.held, b"mine")

    def test_something_copied_meanwhile_is_left(self):
        with setup.Clipboard() as lent:
            lent.put("a secret")
            self.board.held = b"copied since"
        self.assertEqual(self.board.held, b"copied since")


class Flow(Case):
    """The command, each service a stand-in."""
    ENV = "env_01Test"

    def setUp(self):
        super().setUp()
        self.fake = FakeTailscale()
        self.board = Board()
        self.environments = []
        self.node = {"BackendState": "Running", "Self": {"HostName": "athena-hq"}}
        self.version = {"": "1.106.6"}
        self.claude = None  # why Claude Code's service can't be asked
        cloudlink.run_dir()

        def listed(who, send=None):
            if self.claude:
                raise environment.CloudEnvironmentError(self.claude)
            return self.environments

        def make(who, script, send=None):
            self.environments.append(self.environment("env_made", script))
            return "env_made"
        for target, name, new in (
                (programs, "version", lambda where: self.version.get(where)), (programs, "install", mock.Mock(return_value="1.106.6")),
                (cloudlink, "status", lambda: self.node), (cloudlink, "rise", mock.Mock()), (environment, "sign_in", lambda: {}),
                (environment, "listed", listed), (environment, "make", mock.Mock(side_effect=make)),
                (setup.Clipboard, "_run", staticmethod(self.board.run)), (caps.get("cloud"), "open_link", lambda url: f"opened {url}")):
            patch = mock.patch.object(target, name, new)
            patch.start()
            self.addCleanup(patch.stop)

    def environment(self, ident, script=None, hosts=environment.HOSTS):
        return {"environment_id": ident, "name": "athena-cloud", "kind": "anthropic_cloud", "config": {
            "init_script": environment.SCRIPT.read_text() if script is None else script, "network_config": {"allowed_hosts": list(hosts)}}}

    def all_done(self):
        self.write_config(rex={"cloud_link_environment": self.ENV})
        self.environments[:] = [self.environment(self.ENV)]
        cloudlink.note_script(self.ENV, cloudlink.script_version(), 1.0, joined=True)
        setup.write_secret(cloudlink.secret_file(), HQ_SECRET)
        self.fake.text = policy.merge(ALLOW_ALL)[0]
        self.fake.clients = [{"id": "kHQ1CNTRL", "keyType": "client", "tags": ["tag:athena-hq"]}]

    def go(self, console=None, net=True, **more):
        self.console = console or FakeConsole()
        return setup.Setup(console=self.console, probe=False, net=tailnet.Tailnet(TOKEN, self.fake) if net else net, **more).run()

    def files(self) -> dict:
        return {str(path): (path.read_bytes(), path.stat().st_mode) for root in (self.home, self.state) for path in root.rglob("*")
                if path.is_file() and path.suffix != ".lock"}

    def test_with_everything_done_it_finds_so_and_changes_nothing(self):
        self.all_done()
        before = self.files()
        self.assertEqual(self.go(), 0)
        self.assertEqual((self.fake.wrote(), self.console.asked, self.files(), self.board.seen), ([], [], before, []))
        self.assertNotIn("will change", self.console.text)

    def test_from_nothing_it_does_it_all_and_leaves_the_network_secret_to_the_person(self):
        self.version, self.node = {}, None
        self.assertEqual(self.go(), 0)
        programs.install.assert_called_once()
        cloudlink.rise.assert_called_once()
        self.assertEqual(policy.merge(self.fake.text)[1], [])
        target = cloudlink.secret_file()
        self.assertEqual((target.read_text().strip(), target.stat().st_mode & 0o777), (HQ_SECRET, 0o600))
        self.assertEqual(cloudlink.link_environment(), "env_made")
        value = base64.b64encode(f"kCLOUD1CNTRL:{RUNNER_SECRET}".encode())
        self.assertEqual(self.board.seen, [value, b"mine"], "put there, then the person's own back")

    def test_no_credential_is_ever_shown_or_kept(self):
        self.version, self.node = {}, None
        self.go()
        kept = b"".join(data for path, (data, _) in self.files().items() if path != str(cloudlink.secret_file()))
        for secret in (TOKEN, HQ_SECRET, RUNNER_SECRET, base64.b64encode(f"kCLOUD1CNTRL:{RUNNER_SECRET}".encode()).decode()):
            self.assertNotIn(secret, self.console.text + " ".join(self.console.asked))
            self.assertNotIn(secret.encode(), kept)

    def test_check_changes_nothing_and_asks_nothing_whatever_it_finds(self):
        self.version, self.node = {}, None
        for done in (False, True):
            if done:
                self.all_done()
                self.environments[:] = [self.environment(self.ENV, "old", ["example.com"])]
                cloudlink.secret_file().chmod(0o644)
                self.fake.text = ALLOW_ALL
            before = self.files()
            self.assertEqual(self.go(check=True), 1)
            self.assertEqual((self.fake.wrote(), self.console.asked, self.board.seen), ([], [], []))
            self.assertEqual(self.files(), before)
            for changed in (programs.install, cloudlink.rise, environment.make):
                changed.assert_not_called()
            self.assertIn("Nothing was changed", self.console.text)

    def test_check_without_a_token_says_which_steps_need_one(self):
        self.all_done()
        self.assertEqual(self.go(net=None, check=True), 0)
        self.assertEqual(len([line for line in self.console.out if "not checked" in line and "needs a bootstrap token" in line]), 2)
        self.assertEqual(self.fake.asked, [])

    def test_a_no_writes_no_policy_and_names_the_step(self):
        with self.assertRaisesRegex(setup.SetupError, "step 2, the tailnet's rules"):
            self.go(FakeConsole(no=["Write it?"]))
        self.assertEqual((self.fake.wrote(), self.fake.text), ([], ALLOW_ALL))
        self.assertIn('+\t\t{"action": "accept", "src": ["autogroup:member"], "dst": ["*:*"]},', self.console.text, "the diff was shown")

    def test_yes_answers_for_the_person(self):
        console = setup.Console(yes=True)
        with redirect_stdout(io.StringIO()):
            self.assertTrue(console.agree("Write it?"))
        with mock.patch.object(setup.sys, "stdin", io.StringIO("yes\n")), self.assertRaisesRegex(setup.SetupError, "terminal"):
            setup.Console().agree("Write it?")
        for typed, agreed in (("yes", True), ("YES ", True), ("y", False), ("", False), ("yess", False)):
            with mock.patch.object(setup.Console, "_read", return_value=typed.strip()):
                self.assertEqual(setup.Console().agree("Write it?"), agreed, typed)

    def test_a_policy_changed_meanwhile_is_not_written_over(self):
        class Slow(FakeConsole):
            def agree(console, question):
                self.fake.text = ALLOW_ALL + "// someone else's"
                return True
        with self.assertRaisesRegex(setup.SetupError, "changed by someone else"):
            self.go(Slow())
        self.assertTrue(self.fake.text.endswith("// someone else's"))

    def test_an_old_script_in_the_environment_goes_on_the_clipboard(self):
        self.all_done()
        self.environments[:] = [self.environment(self.ENV, "#!/bin/bash\nold")]
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.board.seen, [environment.SCRIPT.read_bytes(), b"mine"])
        environment.make.assert_not_called()

    def test_an_environment_that_can_not_be_read_is_judged_by_its_last_worker(self):
        self.all_done()
        self.claude = "Claude Code's service answered 404"
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.console.asked, [])
        self.assertIn("answered 404", self.console.text)
        self.assertEqual(self.board.seen, [])
        cloudlink.note_script(self.ENV, "", 2.0)
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.board.seen[0], environment.SCRIPT.read_bytes())
        self.assertFalse(cloudlink.script_is_old(self.ENV), "the person says it is pasted, until a newer worker says otherwise")

    def test_without_claude_codes_service_the_person_makes_the_environment(self):
        self.claude = "Claude Code's service answered 404"
        self.assertEqual(self.go(FakeConsole(lines=["env_ByHand1"])), 0)
        self.assertEqual(cloudlink.link_environment(), "env_ByHand1")
        self.assertEqual(self.board.seen[2], environment.SCRIPT.read_bytes())
        self.assertIn("*.tailscale.io", self.console.text)

    def test_a_run_cut_short_after_the_id_is_taken_up_where_it_was(self):
        self.claude = "Claude Code's service answered 404"
        with self.assertRaisesRegex(setup.SetupError, "not an OAuth client's secret"):
            self.fake.refuse["POST", "keys"] = (403, {}, "{}")
            setup.write_secret(cloudlink.secret_file(), HQ_SECRET)
            self.fake.clients = [{"id": "kHQ1CNTRL", "keyType": "client", "tags": ["tag:athena-hq"]}]
            self.go(FakeConsole(lines=["env_ByHand1"], secrets=["hunter2"]))
        self.fake.refuse.clear()
        self.assertEqual(self.go(), 0)
        self.assertIn("*.tailscale.io", self.console.text)
        self.assertIn(environment.SCRIPT.read_bytes(), self.board.seen)
        self.assertEqual(len(self.board.seen), 4, "the secret and the script, each put back after")

    def test_a_list_that_names_an_environment_and_says_nothing_of_its_settings_proves_none_of_them(self):
        """Seen on the real service: the environment is listed, its network access and setup script are not."""
        self.all_done()
        bare = {"environment_id": self.ENV, "name": "athena-cloud", "kind": "anthropic_cloud"}
        self.environments[:] = [bare]
        self.assertEqual(self.go(), 0)
        self.assertEqual((self.console.asked, self.board.seen), ([], []), "its worker joined, and said the script is right")
        cloudlink._environments().unlink()  # no worker yet: made by hand, perhaps in a run that was cut short
        self.assertEqual(self.go(), 0)
        self.assertIn("*.tailscale.io", self.console.text)
        self.assertIn(environment.SCRIPT.read_bytes(), self.board.seen)

    def test_one_made_just_now_by_the_service_is_not_gone_through_by_hand(self):
        environment.make.side_effect = lambda who, script: self.environments.append({"environment_id": "env_made"}) or "env_made"
        self.assertEqual(self.go(), 0)
        self.assertEqual(len(self.board.seen), 2, "the network secret alone, and the person's own back")
        self.assertIn("does not say", self.console.text)

    def test_a_script_that_reads_back_right_clears_doctors_warning(self):
        self.all_done()
        cloudlink.note_script(self.ENV, "", 50.0)
        self.assertTrue(cloudlink.script_is_old(self.ENV))
        self.go(check=True)
        self.assertTrue(cloudlink.script_is_old(self.ENV), "--check changes nothing")
        self.go()
        self.assertFalse(cloudlink.script_is_old(self.ENV))

    def test_the_end_does_not_claim_what_was_not_looked_at(self):
        self.all_done()
        self.go(net=False)
        self.assertIn("not checked above", self.console.out[-1])
        self.go()
        self.assertNotIn("not checked", self.console.text)

    def test_a_revoked_client_is_replaced_and_one_that_works_is_kept(self):
        self.all_done()
        self.fake.clients = []
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.fake.wrote(), [("POST", "keys")])

    def test_without_a_token_a_client_made_by_hand_is_taken(self):
        self.all_done()
        cloudlink.secret_file().unlink()
        self.assertEqual(self.go(FakeConsole(secrets=[HQ_SECRET]), net=False), 0)
        self.assertEqual(cloudlink.secret_file().read_text().strip(), HQ_SECRET)
        cloudlink.secret_file().unlink()
        with self.assertRaisesRegex(setup.SetupError, "step 3.*not an OAuth client's secret"):
            self.go(FakeConsole(secrets=["hunter2"]), net=False)


class Children(Case):
    """Every program the command starts, with Tailscale's and Go's played by scripts, from a PATH whose pair does not run."""
    DAEMON = '#!/bin/sh\ncase "$1" in --version) echo 1.106.6;; *) touch "$(dirname "$0")/started";; esac\n'
    CLIENT = """#!/bin/sh
here=$(dirname "$0")
case "$*" in
version) echo 1.106.6 ;;
*" up "*) touch "$here/joined" ;;
*status*) if [ -e "$here/joined" ]; then echo '{"BackendState": "Running"}'; elif [ -e "$here/started" ]; then echo '{"BackendState": "NeedsLogin"}'; fi ;;
esac
"""

    def script(self, name, text):
        (self.stubs / name).write_text(text)
        (self.stubs / name).chmod(0o755)

    def test_none_of_them_ever_has_the_token(self):
        for name in programs.NAMES:
            self.script(name, "#!/bin/sh\nexit 1\n")
        self.script("client", self.CLIENT)
        self.script("daemon", self.DAEMON)
        self.script("go", f"""#!/bin/sh
[ "$1" = env ] && echo go1.27.4 && exit 0
mkdir -p "$GOBIN" && cp "{self.stubs}/client" "$GOBIN/tailscale" && cp "{self.stubs}/daemon" "$GOBIN/tailscaled"
""")
        self.write_config(rex={"cloud_link_environment": "env_01Test"})
        cloudlink.note_script("env_01Test", cloudlink.script_version(), 1.0, joined=True)
        setup.write_secret(cloudlink.secret_file(), HQ_SECRET)
        cloudlink.run_dir()
        fake = FakeTailscale(policy.merge(ALLOW_ALL)[0], [{"id": "kHQ1CNTRL", "keyType": "client", "tags": ["tag:athena-hq"]}])
        seen, started = [], subprocess.Popen

        class Recorded(started):
            def __init__(child, args, *rest, **more):
                seen.append((" ".join(str(part) for part in args), dict(os.environ if more.get("env") is None else more["env"])))
                if os.path.basename(str(args[0])) in (*programs.NAMES, "go"):  # the canary lets a test run sh, and nothing of these names
                    args = ["sh", shutil.which(str(args[0])), *args[1:]]
                super().__init__(args, *rest, **more)
        os.environ[setup.TOKEN] = TOKEN
        with mock.patch.object(subprocess, "Popen", Recorded), mock.patch.object(web, "get_json", return_value={"Version": "1.106.6"}), \
                mock.patch.object(web, "send", fake):
            self.assertEqual(setup.Setup(console=FakeConsole(), probe=False, claude=False).run(), 0)
        ran = "\n".join(command for command, _ in seen)
        for part in ("tailscale version", "tailscaled --version", "go env GOVERSION", "go install", "--tun=userspace-networking", " up --auth-key"):
            self.assertIn(part, ran)
        self.assertEqual([command for command, env in seen if setup.TOKEN in env or TOKEN in command + " ".join(env.values())], [])
        self.assertIn(f"Bearer {TOKEN}", [headers["Authorization"] for _, _, headers, _ in fake.asked], "and it was used")


class Probe(Case):
    def probe(self, answers):
        console = FakeConsole()
        repo = self.repo()
        name = []

        def spawn(ctx, repo, branch, worker, **more):
            name.extend([worker, branch])
            subprocess.run(["git", "-C", str(repo), "push", "-q", "origin", f"HEAD:refs/heads/{branch}"], check=True)
            ledger.append("spawn", worker, repo=str(repo), branch=branch, cloud=True, link="tailnet")
            self.assertTrue(more["cloud"] and more["no_pr"])
        retire = mock.Mock(return_value={"archive": "archive it"})
        with mock.patch.object(setup.gitops, "github_slug", return_value="me/proj"), mock.patch.object(caps.get("spawn"), "spawn", spawn), \
                mock.patch.object(caps.get("retire"), "retire", retire), mock.patch.object(setup.time, "sleep"), \
                mock.patch.object(setup, "PROBE_LIMIT", 0.5), mock.patch.object(cloudlink, "ensure", side_effect=answers):
            try:
                setup.Setup(console=console, probe_repo=str(repo)).probe()
            finally:
                retire.assert_called_once_with(caps.CTX, name[0])
                left = subprocess.run(["git", "-C", str(repo), "ls-remote", "origin"], capture_output=True, text=True).stdout
                self.assertNotIn(name[1], left)
                self.assertIn("refs/heads/main", left)
        return console.text

    def test_it_is_proved_by_a_terminal_that_answers_and_cleaned_up(self):
        self.assertIn("its terminal answered", self.probe([cloudlink.LinkError("not on the tailnet yet"), {"terminal": "running"}]))

    def test_one_that_never_answers_fails_and_is_cleaned_up_too(self):
        def never():
            while True:
                yield cloudlink.LinkError("not on the tailnet yet")
        with self.assertRaisesRegex(setup.SetupError, "not on the tailnet yet"):
            self.probe(never())


class ScriptVersion(Case):
    ENV = "env_01Test"

    def setUp(self):
        super().setUp()
        self.write_config(rex={"cloud_link_environment": self.ENV})

    def test_setup_sh_carries_its_own_version(self):
        text = cloudlink.SETUP_SCRIPT.read_text()
        self.assertEqual(re.findall(r"(?m)^setup_version=(.*)$", text), [cloudlink.script_version()],
                         "setup.sh changed: give its setup_version line this value")
        self.assertIn("/var/lib/athena/setup.sha256", text)

    def test_the_runner_says_which_script_made_its_machine(self):
        with tempfile.TemporaryDirectory() as home:
            runner = agent.Agent(home)
            self.assertEqual(runner._setup(), "", "from before the script wrote it")
            Path(home, "setup.sha256").write_text("abc\n")
            self.assertEqual(runner.status()["setup"], "abc")

    def test_what_the_runner_says_is_kept_when_its_terminal_comes_up(self):
        said = {"runner": "r1", "setup": "0" * 64, "terminal": "running"}
        worker = {"name": "w1", "environment": self.ENV, "spawned": 50.0, "link": "tailnet"}
        link = cloudlink.Link("w1", worker, remote=lambda argv, input=None, timeout=0: (0, json.dumps(said)), to_hq=lambda text: None)
        with mock.patch.object(cloudlink, "node_of", return_value={"name": "n", "ip": "100.64.0.7"}), \
                mock.patch.object(cloudlink, "run_on", return_value=(0, "")):
            cloudlink.ensure("w1", worker, link)
        self.assertTrue(cloudlink.script_is_old(self.ENV))
        self.assertTrue(cloudlink.has_joined(self.ENV))

    def line(self):
        return [(check.name, check.ok, check.detail) for check in cloudlink.checks(None)]

    def test_doctor_says_when_the_script_is_old(self):
        self.assertEqual(self.line(), [])
        cloudlink.note_script(self.ENV, cloudlink.script_version(), 100.0)
        self.assertEqual([row[:2] for row in self.line()], [("cloud-link", True)])
        for old in ("0" * 64, ""):
            cloudlink.note_script(self.ENV, old, 200.0)
            health = doctor.run(caps.CTX, fix=False)
            self.assertEqual(health["checks"]["cloud-link-script"]["detail"],
                             "the environment's setup script is older than this athena: run athena cloud-link setup")
            self.assertFalse(health["checks"]["cloud-link-script"]["ok"])

    def test_an_update_that_brings_a_new_script_is_not_undone_over_it(self):
        """`athena update` goes back when a check that passed before fails after: no name may do both."""
        cloudlink.note_script(self.ENV, cloudlink.script_version(), 100.0)
        before = {name for name, ok, _ in self.line() if ok}
        with mock.patch.object(cloudlink, "script_version", return_value="newer"):
            self.assertFalse(before & {name for name, ok, _ in self.line() if not ok})

    def test_a_worker_from_before_the_paste_does_not_bring_the_warning_back(self):
        cloudlink.note_script(self.ENV, cloudlink.script_version(), 200.0)
        cloudlink.note_script(self.ENV, "old", 100.0, joined=True)
        self.assertFalse(cloudlink.script_is_old(self.ENV))
        self.assertTrue(cloudlink.has_joined(self.ENV))


if __name__ == "__main__":
    unittest.main()
