"""The one thing of this Mac that a linked worker's runner can reach: the knowledge graph's MCP server, which only this Mac can.

On the runner, http://127.0.0.1:7471/mcp goes over an SSH connection of athena's to a Unix socket here. What answers there sends the request
on to one URL, the one Claude Code on this Mac has for its own `knowledge-graph` server, with this Mac's sign-in to it added. The runner,
where the worker's Claude is root, gets neither the sign-in nor the URL, and can choose neither a path nor a host. No port is opened here.

It is on when `rex.cloud_mcp_servers` gives workers a `knowledge-graph` at that address. It runs in the worker's tab, for as long as that SSH
connection does: with either gone, nothing listens on either side.

The sign-in is read from where Claude Code keeps it, for each request, and is never stored, printed or in an answer. Claude Code renews it."""
import contextlib
import hashlib
import http.client
import http.server
import json
import os
import shlex
import socketserver
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from athena.cli import UserError
from athena.caps.cloudlink import environment
from athena.kernel import config, ledger, store, world

SERVER, HOST, PORT, PATH = "knowledge-graph", "127.0.0.1", 7471, "/mcp"
URL = f"http://{HOST}:{PORT}{PATH}"
LARGEST = 8 << 20  # bytes of one request
QUIET = 300  # seconds the server may say nothing in the middle of an answer
SPARE = 30  # a sign-in with fewer seconds left than this is renewed first
BEAT = 20  # seconds between the far end's signs of life
# What runs on the runner: it lives until its input ends, and prints a blank line now and then. Its Tailscale finds out that this Mac went
# without a word (a crash, a power cut) only by sending to it, and until then holds the port, which the next connection needs.
FAR = f"echo up; while sleep {BEAT} >/dev/null 2>&1; do echo; done & cat >/dev/null; kill $!"
TELL_AFTER = 3  # connections in a row that never came up, before HQ hears
ASKS = ("content-type", "accept", "last-event-id")  # the headers passed on, beside MCP's own
ANSWERS = ("content-type", "content-length", "cache-control", "retry-after")
AGAIN = f"sign in to {SERVER} again on the Mac: /mcp in Claude Code there"


class RelayError(UserError):
    pass


def wanted() -> bool:
    servers = config.rex("cloud_mcp_servers")
    server = servers.get(SERVER) if isinstance(servers, dict) else None
    return isinstance(server, dict) and server.get("url") == URL


def upstream() -> str:
    """The only URL anything is sent to: this Mac's Claude Code's own for that server."""
    server = (store.read_dict(environment.claude_json()).get("mcpServers") or {}).get(SERVER)
    url = str(server.get("url") or "") if isinstance(server, dict) else ""
    parts = urlsplit(url)
    if not parts.hostname or url != f"https://{parts.netloc}{PATH}" or "@" in parts.netloc:
        raise RelayError(f"Claude Code on this Mac has no MCP server {SERVER} for you at an https://…{PATH}")
    return url


# The sign-in


def _kept(url) -> dict:
    try:
        every = environment.keychain().get("mcpOAuth") or {}
        found = [one for one in every.values() if one.get("serverName") == SERVER and one.get("serverUrl") == url and one.get("accessToken")]
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        found = []
    if not found:
        raise RelayError(f"Claude Code on this Mac is not signed in to {SERVER}: {AGAIN}")
    return max(found, key=lambda one: float(one.get("expiresAt") or 0))


def _lasts(kept, spare=SPARE) -> bool:
    ends = float(kept.get("expiresAt") or 0) / 1000
    return not ends or ends - time.time() > spare


def renew():
    """Claude Code connects to that server, and renews its own sign-in when that has run out. Never done here: a refresh token is good
    once, so one used here would sign Claude Code out."""
    world.require("renewing a sign-in")
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run([*shlex.split(str(config.rex("claude"))), "mcp", "get", SERVER], cwd=Path.home(), stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)


def bearer(url) -> str:
    kept = _kept(url)
    if not _lasts(kept):
        with store.locked("locks/cloudlink-relay-sign-in.lock"):  # every worker's relay may find it out at once
            kept = _kept(url)
            if not _lasts(kept):
                renew()
                kept = _kept(url)
        if not _lasts(kept, 0):
            raise RelayError(f"this Mac's sign-in has run out: {AGAIN}")
    return kept["accessToken"]


# The relay


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = QUIET

    def log_message(self, *args):
        pass

    def _say(self, status, text):
        self.close_connection = True
        self.send_response(status)
        for key, value in (("Content-Type", "text/plain"), ("Content-Length", str(len(text.encode()))), ("Connection", "close")):
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(text.encode())

    def _pass_on(self):
        length = self.headers.get("Content-Length") or "0"
        if "Transfer-Encoding" in self.headers or not (length.isascii() and length.isdigit()):
            return self._say(411, "a request needs its length")
        if int(length) > LARGEST:
            return self._say(413, f"a request may have {LARGEST >> 20} MB")
        body = self.rfile.read(int(length))  # before any refusal, or its caller finds a closed connection and not the answer
        if self.requestline.split()[1] != PATH:  # as it was sent: `path` has had its leading slashes made one
            return self._say(404, f"only {PATH} is relayed")
        if self.headers.get_all("Host") != [f"{HOST}:{PORT}"]:
            return self._say(403, f"only {URL} is relayed")
        try:
            url = upstream()
            sent = {key: value for key, value in self.headers.items() if key.lower() in ASKS or key.lower().startswith("mcp-")}
            sent["Authorization"] = f"Bearer {bearer(url)}"
        except (RelayError, world.Off) as exc:
            return self._say(502, str(exc))
        to = urlsplit(url)
        far = http.client.HTTPSConnection(to.hostname, to.port or 443, timeout=QUIET)
        try:
            try:
                far.request(self.command, PATH, body or None, sent)
                answer = far.getresponse()
            except (OSError, http.client.HTTPException) as exc:
                return self._say(502, f"{SERVER} did not answer the Mac: {type(exc).__name__}")
            if answer.status == 401:  # not passed on as one: the runner's Claude would look for a sign-in of its own
                return self._say(502, f"{SERVER} did not take the Mac's sign-in: {AGAIN}")
            if 300 <= answer.status < 400:
                return self._say(502, f"{SERVER} answered with a redirect, and none is followed")
            self.close_connection = True
            self.send_response(answer.status)
            for key, value in answer.getheaders():
                if key.lower() in ANSWERS or key.lower().startswith("mcp-"):
                    self.send_header(key, value)
            self.send_header("Connection", "close")
            self.end_headers()
            with contextlib.suppress(OSError, http.client.HTTPException):  # cut short on either side: it ends there
                while data := answer.read1(65536):
                    self.wfile.write(data)
        finally:
            far.close()

    do_POST = do_GET = do_DELETE = _pass_on


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # its caller went away; the tab this runs in is the worker's terminal, which a traceback would be drawn over


@contextlib.contextmanager
def serving(at):
    """The relay at the socket `at`, for as long as this holds."""
    at = Path(at)
    at.unlink(missing_ok=True)  # one left by a tab that was killed: nothing listens there
    server = _Server(str(at), _Handler)
    try:
        os.chmod(at, 0o600)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        try:
            yield
        finally:
            server.shutdown()
    finally:
        server.server_close()
        at.unlink(missing_ok=True)


# Its connection


def socket_at(name) -> Path:
    from athena.caps import cloudlink
    return cloudlink.run_dir() / f"relay-{hashlib.sha256(name.encode()).hexdigest()[:12]}.sock"


def _connect(name, node, up) -> str:
    """One connection and the relay behind it, until it ends; the last it said. The far command lives until its input ends, and its input
    is a pipe of this process: however this one ends, so does the connection, and with it the runner's port."""
    from athena.caps import cloudlink
    said, at = "", socket_at(name)
    with serving(at), subprocess.Popen(cloudlink.ssh_argv(node, ["sh", "-c", FAR], to_relay=at.name), stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace") as far:
        for line in far.stdout:
            if line.strip() == "up":  # ssh asks for the port before it runs this, and ends if it can't have it
                up.set()
            else:
                said = line.strip() or said
    return said


def keep(name, up):
    """The relay for a worker's runner, for as long as the worker is live and this process is. `up` is set while it can be reached."""
    from athena.caps import cloudlink
    if not wanted():
        return
    with store.locked(f"locks/cloudlink-relay-{name}.lock"):  # one tab's at a time: the runner has one such port
        failed = 0
        while (worker := ledger.get(name) or {}).get("state") == "live":
            why = None
            try:
                node = cloudlink.node_of({**worker, "name": name})
                upstream()
                why = _connect(name, node, up)
            except cloudlink.LinkError:  # no runner to reach yet, or any more: the link's own to tell of
                pass
            except (RelayError, OSError) as exc:
                why = str(exc)
            if up.is_set():
                failed = 0
            elif why is not None:
                failed += 1
                if failed == TELL_AFTER:
                    cloudlink.tell_hq(f"cloud worker {name} can't reach {SERVER} through this Mac: {cloudlink.plain(why)[:200] or 'its SSH connection ended'}")
            up.clear()
            time.sleep(cloudlink.RETRY)
