"""The one thing of this Mac that a linked cloud worker's runner can reach: the knowledge graph's MCP server, through a relay that adds the
sign-in here. The SSH connection's own options, what the relay refuses, where the token goes, and that nothing listens once the
connection is gone. The server and ssh are stood in for; no network is used."""
import contextlib
import http.client
import http.server
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from harness import ROOT, SANDBOX, Case

from athena.caps import cloudlink
from athena.caps.cloudlink import relay
from athena.kernel import ledger

NODE = {"name": "athena-01abc", "ip": "100.64.0.9", "online": True, "host_keys": []}
REAL = "https://graph.example.com/mcp"
TOKEN = "made-up-sign-in-1"
ENTRY = {"type": "http", "url": relay.URL}


def until(true, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        if true():
            return True
        time.sleep(0.02)
    return False


class OverSocket(http.client.HTTPConnection):
    """What the runner's end of the forward is, from here: HTTP to 127.0.0.1:7471, which ssh hands to the relay's socket."""

    def __init__(self, at):
        super().__init__("127.0.0.1", relay.PORT, timeout=10)
        self.at = str(at)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(10)
        self.sock.connect(self.at)


class Ssh(unittest.TestCase):
    def forwards(self, argv) -> list:
        """Every option of a command line that has to do with forwarding, by any name ssh has for it. An option given any way but by `-o` fails."""
        before = argv[1:argv.index(f"root@{NODE['ip']}")]
        before = before[2:] if before[:2] == ["-F", "none"] else before
        self.assertEqual(set(before[::2]), {"-o"}, before)
        return sorted(option for option in before[1::2] if re.match(r"(?i)\w*(forward|tunnel|gateway|x11)", option))

    def test_the_relays_connection_forwards_one_port_and_nothing_else(self):
        """ClearAllForwardings would clear its own forward too, so what a config file adds is kept out by reading none."""
        argv = cloudlink.ssh_argv(NODE, ["true"], home=Path("/s"), to_relay="r.sock")
        self.assertEqual(argv[:3], ["ssh", "-F", "none"])
        self.assertEqual(self.forwards(argv), ["ExitOnForwardFailure=yes", "ForwardAgent=no", "RemoteForward=127.0.0.1:7471 /s/r.sock"])

    def test_it_shares_no_connection_and_checks_the_host_key(self):
        argv = cloudlink.ssh_argv(NODE, ["true"], home=Path("/s"), to_relay="r.sock")
        self.assertFalse([word for word in argv if word.startswith("Control")])
        self.assertIn("StrictHostKeyChecking=yes", argv)

    def test_every_other_connection_forwards_nothing(self):
        argv = cloudlink.ssh_argv(NODE, ["true"], home=Path("/s"))
        self.assertEqual(self.forwards(argv), ["ClearAllForwardings=yes", "ForwardAgent=no"])


class Relayed(Case):
    def setUp(self):
        super().setUp()
        self.place = Path(tempfile.mkdtemp(prefix="r", dir=SANDBOX["SOCKETS"]))
        self.write_config(rex={"cloud_mcp_servers": {"knowledge-graph": ENTRY}})
        self.servers({"knowledge-graph": {"type": "http", "url": REAL}})
        self.kept = {"claudeAiOauth": {"accessToken": "not-this-one"}, "mcpOAuth": {
            "other|1": {"serverName": "other", "serverUrl": "https://other.example.com/mcp", "accessToken": "nor-this-one"},
            "knowledge-graph|2": {"serverName": "knowledge-graph", "serverUrl": REAL, "accessToken": TOKEN, "refreshToken": "nor-that-one",
                                  "expiresAt": (time.time() + 3600) * 1000}}}
        self.asked_for = []
        for target, name, value in ((relay.environment.world, "run", lambda *a, **k: SimpleNamespace(stdout=json.dumps(self.kept), returncode=0)),
                                    (cloudlink, "run_dir", lambda *a, **k: self.place)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def servers(self, servers):
        (self.home / ".claude.json").write_text(json.dumps({"mcpServers": servers}))

    def entry(self):
        return self.kept["mcpOAuth"]["knowledge-graph|2"]


class Relay(Relayed):
    def setUp(self):
        super().setUp()
        self.seen, self.answer = [], (200, {"Content-Type": "application/json", "Mcp-Session-Id": "s1"}, b'{"ok": true}')
        outer = self

        class Graph(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.seen.append((self.command, self.path, dict(self.headers), body))
                status, headers, said = outer.answer
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                for part in [said] if isinstance(said, bytes) else said:
                    self.wfile.write(part)
            do_GET = do_DELETE = do_POST
        graph = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Graph)
        graph.daemon_threads = True
        threading.Thread(target=graph.serve_forever, daemon=True).start()
        self.addCleanup(graph.server_close)
        self.addCleanup(graph.shutdown)

        def connect(host, port=None, **more):
            self.asked_for.append((host, port))
            return http.client.HTTPConnection(*graph.server_address, timeout=10)
        patch = mock.patch.object(relay.http.client, "HTTPSConnection", connect)
        patch.start()
        self.addCleanup(patch.stop)
        serving = relay.serving(self.place / "r.sock")
        serving.__enter__()
        self.addCleanup(serving.__exit__, None, None, None)

    def ask(self, method="POST", path="/mcp", headers=None, body=b"{}"):
        far = OverSocket(self.place / "r.sock")
        self.addCleanup(far.close)
        far.request(method, path, body if method == "POST" else None, headers or {})
        got = far.getresponse()
        return got.status, dict(got.headers), got.read().decode()

    def test_a_call_goes_to_the_graph_with_the_sign_in_added_here(self):
        status, headers, text = self.ask(headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                                                  "Mcp-Session-Id": "s1", "MCP-Protocol-Version": "2025-06-18"}, body=b'{"id": 1}')
        self.assertEqual((status, headers["Mcp-Session-Id"], text), (200, "s1", '{"ok": true}'))
        [(method, path, sent, body)] = self.seen
        self.assertEqual((method, path, body), ("POST", "/mcp", b'{"id": 1}'))
        self.assertEqual(sent["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual((sent["Mcp-Session-Id"], sent["MCP-Protocol-Version"]), ("s1", "2025-06-18"))
        self.assertEqual(self.asked_for, [("graph.example.com", 443)])

    def test_any_other_path_is_refused_and_goes_nowhere(self):
        for path in ("/", "/mcp/", "/mcp/x", "/mcp?x=1", "/mcp/../admin", "//mcp", "/MCP", "/%6dcp", "/.well-known/oauth-authorization-server",
                     "https://graph.example.com/mcp", "https://other.example.com/mcp"):
            for method in ("POST", "GET", "DELETE"):
                self.assertEqual(self.ask(method, path)[0], 404, (method, path))
        self.assertEqual((self.seen, self.asked_for), ([], []))

    def test_any_other_server_is_refused_and_goes_nowhere(self):
        """What a request names has no say in where it goes: another host is refused, and no method opens a way to one."""
        for host in ("other.example.com", "graph.example.com", "127.0.0.1:80", "localhost:7471"):
            self.assertEqual(self.ask(headers={"Host": host})[0], 403, host)
        self.assertEqual(self.ask("CONNECT", "other.example.com:443")[0], 501)
        self.assertEqual((self.seen, self.asked_for), ([], []))

    def test_it_follows_no_redirect(self):
        self.answer = 307, {"Location": "https://other.example.com/mcp"}, b""
        status, headers, text = self.ask()
        self.assertEqual((status, headers.get("Location"), len(self.seen)), (502, None, 1))

    def test_only_what_mcp_needs_is_passed_on_either_way(self):
        self.answer = 200, {"Content-Type": "text/plain", "Set-Cookie": "a=b", "X-Internal": "host-1"}, b"x"
        _, headers, _ = self.ask(headers={"Authorization": "Bearer from-the-runner", "Cookie": "c=d", "X-Forwarded-For": "1.2.3.4"})
        self.assertEqual([(key, value) for key, value in self.seen[0][2].items() if key.lower() in ("authorization", "cookie", "x-forwarded-for")],
                         [("Authorization", f"Bearer {TOKEN}")])
        self.assertFalse({"Set-Cookie", "X-Internal"} & set(headers))

    def test_events_come_as_they_are_sent(self):
        gate = threading.Event()
        self.addCleanup(gate.set)

        def events():
            yield b"data: 1\n\n"
            gate.wait(10)
            yield b"data: 2\n\n"
        self.answer = 200, {"Content-Type": "text/event-stream"}, events()
        far = OverSocket(self.place / "r.sock")
        self.addCleanup(far.close)
        far.request("GET", "/mcp")
        got = far.getresponse()
        self.assertEqual(got.read1(100), b"data: 1\n\n")
        gate.set()
        self.assertEqual(got.read(), b"data: 2\n\n")

    def test_a_body_with_no_length_or_too_long_a_one_is_refused(self):
        self.assertEqual(self.ask(headers={"Transfer-Encoding": "chunked"}, body=None)[0], 411)
        self.assertEqual(self.ask(headers={"Content-Length": str(relay.LARGEST + 1)}, body=None)[0], 413)
        self.assertEqual(self.ask(headers={"Content-Length": "x"}, body=None)[0], 411)
        self.assertEqual(self.seen, [])

    def test_a_sign_in_the_graph_refuses_is_no_401_there(self):
        """A 401 would send the runner's Claude looking for a sign-in of its own."""
        self.answer = 401, {"WWW-Authenticate": 'Bearer resource_metadata="https://graph.example.com/x"'}, b"no"
        status, headers, text = self.ask()
        self.assertEqual((status, headers.get("WWW-Authenticate")), (502, None))
        self.assertIn("sign in to knowledge-graph again on the Mac", text)

    def test_no_answer_of_its_own_holds_the_token(self):
        self.answer = 401, {}, TOKEN.encode()
        said = [self.ask()]
        self.entry()["expiresAt"] = 1000
        with mock.patch.object(relay, "renew"):
            said.append(self.ask())
        self.entry().pop("accessToken")
        said.append(self.ask())
        self.assertEqual([status for status, _, _ in said], [502, 502, 502])
        self.assertNotIn(TOKEN, json.dumps(said))

    def test_its_socket_is_this_users_alone(self):
        self.assertEqual((self.place / "r.sock").stat().st_mode & 0o777, 0o600)


class SignIn(Relayed):
    def test_it_is_the_one_claude_code_has_for_that_url(self):
        self.assertEqual(relay.bearer(REAL), TOKEN)
        with self.assertRaisesRegex(relay.RelayError, "not signed in to knowledge-graph"):
            relay.bearer("https://elsewhere.example.com/mcp")

    def test_one_that_ran_out_is_renewed_by_claude_code_once(self):
        self.entry()["expiresAt"] = 1000

        def renew():
            self.entry().update(accessToken="made-up-sign-in-2", expiresAt=(time.time() + 3600) * 1000)
        with mock.patch.object(relay, "renew", side_effect=renew) as renewed:
            self.assertEqual(relay.bearer(REAL), "made-up-sign-in-2")
            self.assertEqual(relay.bearer(REAL), "made-up-sign-in-2")
        self.assertEqual(renewed.call_count, 1)

    def test_one_about_to_run_out_is_still_used_when_it_was_not_renewed(self):
        self.entry()["expiresAt"] = (time.time() + 10) * 1000
        with mock.patch.object(relay, "renew") as renewed:
            self.assertEqual(relay.bearer(REAL), TOKEN)
        self.assertEqual(renewed.call_count, 1)

    def test_one_that_stays_out_says_what_to_do(self):
        self.entry()["expiresAt"] = 1000
        with mock.patch.object(relay, "renew"), self.assertRaisesRegex(relay.RelayError, "sign in to knowledge-graph again on the Mac"):
            relay.bearer(REAL)

    def test_the_url_is_claude_codes_own_and_must_be_https_at_mcp(self):
        self.assertEqual(relay.upstream(), REAL)
        for bad in (None, {"command": "x"}, *({"type": "http", "url": url} for url in (
                "http://graph.example.com/mcp", "https://graph.example.com/", "https://graph.example.com/mcp/x", "https://graph.example.com/mcp?a=b",
                "https://u:p@graph.example.com/mcp", "https:///mcp"))):
            self.servers({"knowledge-graph": bad} if bad else {})
            with self.assertRaises(relay.RelayError, msg=bad):
                relay.upstream()


class Lifetime(Relayed):
    """`keep`, with a stand-in for ssh: it says its word, and lives until its input ends or it is killed."""
    def setUp(self):
        super().setUp()
        ledger.append("spawn", "w1", state="live", repo=str(self.tmp), branch="t/w1", link="tailnet", cloud_session="session_x")
        self.up, self.told = threading.Event(), []
        self.far = self.tmp / "far.pid"

    def listens(self):
        with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX) as probe:
            probe.connect(str(relay.socket_at("w1")))
            return True
        return False

    def ssh(self, script):
        """ssh's part, played by a small Python program."""
        place = self.tmp / "ssh.py"
        place.write_text("import os, sys\n" + script)
        return lambda node, command, to_relay=None: [sys.executable, "-B", str(place)]

    def lives(self):
        return f"open({str(self.far)!r}, 'w').write(str(os.getpid()))\nprint('up', flush=True)\nsys.stdin.read()\n"

    def stand_in(self, script, rounds=1):
        """What `keep` uses, played by `script`, and its worker retired after so many connections."""
        left = [rounds]

        def sleep(_):
            left[0] -= 1
            if left[0] <= 0:
                ledger.append("retire", "w1", removed=False)
        for target, name, value in ((cloudlink, "node_of", lambda worker: NODE), (cloudlink, "ssh_argv", self.ssh(script)),
                                    (cloudlink, "tell_hq", self.told.append), (relay.time, "sleep", sleep)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def keep(self, script, rounds=1):
        self.stand_in(script, rounds)
        thread = threading.Thread(target=relay.keep, args=("w1", self.up), daemon=True)
        thread.start()
        return thread

    def test_it_listens_only_while_the_connection_lives(self):
        self.assertFalse(self.listens())
        thread = self.keep(self.lives())
        self.assertTrue(self.up.wait(10))
        self.assertTrue(self.listens())
        os.kill(int(self.far.read_text()), signal.SIGKILL)
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertFalse(self.listens())
        self.assertFalse(relay.socket_at("w1").exists())
        self.assertFalse(self.up.is_set())

    def test_a_tab_that_is_killed_leaves_neither_a_listener_nor_a_connection(self):
        code = (f"import sys, threading; sys.path[:0] = [{str(ROOT)!r}]\n"
                "from pathlib import Path\nfrom athena.caps import cloudlink\nfrom athena.caps.cloudlink import relay\n"
                f"cloudlink.run_dir = lambda *a, **k: Path({str(self.place)!r})\ncloudlink.node_of = lambda worker: {NODE!r}\n"
                f"cloudlink.ssh_argv = lambda node, command, to_relay=None: {self.ssh(self.lives())(None, None)!r}\n"
                "up = threading.Event()\nthreading.Thread(target=relay.keep, args=('w1', up), daemon=True).start()\n"
                "print(up.wait(10), flush=True)\nthreading.Event().wait()\n")
        tab = subprocess.Popen([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE, text=True)
        self.addCleanup(tab.stdout.close)
        self.assertEqual(tab.stdout.readline().strip(), "True")
        self.assertTrue(self.listens())
        far = int(self.far.read_text())
        tab.kill()
        tab.wait()
        self.assertFalse(self.listens())

        def gone():
            try:
                os.kill(far, 0)
            except OSError:
                return True
        self.assertTrue(until(gone), "the ssh it started ends with it")

    def test_hq_hears_once_when_the_runner_will_not_have_it(self):
        self.keep("print('remote port forwarding failed for listen port 7471')\nsys.exit(255)\n", rounds=6).join(10)
        self.assertEqual(len(self.told), 1)
        self.assertIn("cloud worker w1 can't reach knowledge-graph", self.told[0])
        self.assertIn("remote port forwarding failed", self.told[0])

    def test_what_fails_here_ends_neither_the_relay_nor_its_tries(self):
        """A full disk as the host keys are written, or a fork refused: tried again, and HQ hears if it lasts."""
        for target, name in ((cloudlink, "node_of"), (relay.subprocess, "Popen")):
            ledger.append("spawn", "w1", state="live", repo=str(self.tmp), branch="t/w1", link="tailnet", cloud_session="session_x")
            self.stand_in("", rounds=4)
            before = threading.active_count()
            with mock.patch.object(target, name, side_effect=OSError(28, "No space left on device")) as failing:
                relay.keep("w1", self.up)
            self.assertEqual(failing.call_count, 4, name)
            self.assertEqual(threading.active_count(), before, f"{name}: a relay that never got its connection is gone")
        self.assertEqual(len(self.told), 2)
        self.assertIn("No space left on device", self.told[0])

    def test_the_far_end_keeps_talking_and_ends_with_its_input(self):
        """A runner whose Mac went without a word finds out only by sending to it, and holds the port until it does."""
        self.assertIn(f"sleep {relay.BEAT} ", relay.FAR)
        with mock.patch.object(relay, "FAR", relay.FAR.replace(f"sleep {relay.BEAT} ", "sleep 0.2 ")):
            far = self.far_end()
        self.assertEqual([far.stdout.readline() for _ in range(3)], ["up\n", "\n", "\n"])
        far.stdin.close()
        began = time.time()
        far.stdout.read()
        far.wait(10)
        self.assertLess(time.time() - began, 2)

    def far_end(self):
        place = self.tmp / "far.sh"
        place.write_text(relay.FAR)
        far = subprocess.Popen(["/bin/sh", str(place)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(far.stdout.close)
        return far

    def test_a_connection_that_drops_now_and_then_is_told_to_no_one(self):
        self.keep("print('up')\nsys.exit(255)\n", rounds=6).join(10)
        self.assertEqual(self.told, [])

    def test_there_is_none_unless_the_config_gives_the_worker_that_server(self):
        self.write_config(rex={"cloud_mcp_servers": {"linear": {"type": "http", "url": "https://mcp.linear.app/mcp"}}})
        with mock.patch.object(cloudlink, "node_of") as node:
            relay.keep("w1", self.up)
        self.assertEqual(node.call_count, 0)
        self.assertFalse(self.up.is_set())


if __name__ == "__main__":
    unittest.main()
