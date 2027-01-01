"""The tailnet link to a cloud worker's runner: its live terminal in its Rex window, and messages both ways, at once.

A Claude Code cloud session has no terminal: its Claude runs headless (docs/research/cloud-stream.md). So a linked cloud worker is
an interactive Claude Code in a terminal on the session's VM, and the session's own Claude is never given anything. What makes that so is
the environment's (setup.sh), three hooks of Claude Code's: one joins the tailnet as the session starts, one takes the session's prompt
before any model does, gives it to the Claude it starts in that terminal, and one keeps the session from going idle. No prompt mentions any of it,
and none of it needs this Mac once the session is launched. The VM joins the
owner's tailnet as an ephemeral, tagged node (`tag:athena-cloud`), and athena joins as `tag:athena-hq` with a Tailscale of its own
in userspace mode: nothing listens on this Mac, and nothing here needs root. The access rules let athena reach a runner's SSH and
nothing else, and let a runner reach nothing. One thing of this Mac is lent to it over that SSH, when the config says so: the knowledge graph's
MCP server, through a relay that keeps the sign-in here (relay.py).

- The worker's window is an ordinary tab of the human's Rex, in its repo's session beside the local workers' (tab.py). The runner holds
  the terminal and sends what its program prints, byte for byte, over SSH; Rex here draws it and keeps what scrolled off. When the
  connection drops, the tab stays as it is and goes on from the byte it had.
- `athena send` pastes into that terminal through the same connection (kept open by SSH's ControlMaster), numbered and
  acknowledged; what can't go now is queued, sent the old way meanwhile (`claude -p --cloud`), and never pasted twice.
- The worker's `athena report` and `athena msg` on the runner land in a numbered outbox there; this side reads on from the last
  number it took, so a drop loses nothing and repeats nothing, and tells HQ as each arrives. What the worker asks for there is done here
  and answered (answers.py).
- Before its Claude starts it gets the human's CLAUDE.md, skills, plugins, rules, notes and MCP servers, then copies of other repositories,
  and at retire its transcript and work folder come back (bundle.py).

The program on the runner is agent.py, one file. The prompt's hook fetches it from origin by the hash of its content, and athena
copies it over SSH when it has a newer one.
"""
import calendar
import contextlib
import fcntl
import hashlib
import json
import os
import re
import select
import shlex
import signal
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

from athena.cli import UserError
from athena.caps import _cloudevents, _cloudwork
from athena.caps._cloudlive import plain
from athena.caps.cloudlink import agent, answers, bundle, relay
from athena.kernel import bus, caps, config, gitops, inbox, ledger, store
from athena.kernel.backend import Place

SUMMARY = "a cloud worker's live terminal and instant messages, over the owner's tailnet (spawn --cloud --environment)"
TAG_RUNNER, TAG_HQ = "tag:athena-cloud", "tag:athena-hq"
AGENT_SOURCE = Path(__file__).with_name("agent.py")
SETUP_SCRIPT = Path(__file__).with_name("setup.sh")
STAMP = re.compile(r"^setup_version=.*\n", re.M)
AGENT_DIR = "/var/lib/athena"
AGENT = f"{AGENT_DIR}/agent.py"
RUNNER_SOCKET = "/run/athena/tailscaled.sock"
RETRY = 3  # seconds between tries while the stream is down
WAIT = 5  # how often the status view is redrawn while detached
SENDER = "athena-cloud"
SSH_TIMEOUT = 25
RELAY_WAIT = 15  # the most seconds a worker's home bundle waits for the relay to be up
WAKE_AFTER = 90  # seconds a runner may be off the tailnet before its session is woken: a join after a launch takes under a minute
NEVER_AFTER = 600  # seconds after which one that never joined is taken not to: a first session after a new setup script builds for minutes
WAKE_BACKOFF = (300, 600, 1200)  # how long until it is woken again if it stays away, each time; after the last, no more
LIMIT_MARGIN = 60  # seconds past a usage limit's reset before a session it stopped is woken
UP_RETRY = 300  # how often the watch's own look tries to bring athena's node up while it is down
_tried = {}


class LinkError(UserError):
    pass


def linked(worker) -> bool:
    return bool(worker) and worker.get("link") == "tailnet"


def link_environment():
    """The cloud environment whose sessions join the tailnet (rex.cloud_link_environment), or None."""
    return config.rex("cloud_link_environment") or None


def secret_file() -> Path:
    """The OAuth client secret athena's own node joins with: scoped to making keys for tag:athena-hq, kept 0600 outside any repo."""
    return Path(os.path.expanduser(config.rex("cloud_link_secret") or "~/.config/athena/tailscale-hq.secret"))


def home() -> Path:
    """Where athena's own Tailscale keeps its state and log."""
    return store.ensure("cloudlink")


def run_dir(base=None, state=None, create=True) -> Path:
    """Where the sockets are: athena's Tailscale's, and SSH's shared connections, with the host keys beside them. A short folder
    of its own under the home folder, one per state folder: a Unix socket's path may be about 100 characters, SSH adds 17 while
    it makes a control socket, and the state folder can be long and have a space in its name."""
    base = Path(base) if base else Path.home()
    mark = hashlib.sha256(str(state or store.state_dir()).encode()).hexdigest()[:4]
    target = base / ".athena" / mark
    if create:
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
    return target


def node_name(session):
    """A runner's name on the tailnet, from its session id: the runner makes the same one from its own environment."""
    if not session:
        return None
    tail = str(session).rsplit("/", 1)[-1].split("?", 1)[0].split("_", 1)[-1]
    return "athena-" + re.sub(r"[^a-z0-9-]", "", tail.lower())[:50]


# What `tailscale status --json` says


def find_node(status, name):
    """The runner's node among the tailnet's peers: online, tagged as a runner, and the newest of that name (a VM that woke joins
    again as a new node while the old one lingers offline)."""
    best = None
    for peer in ((status or {}).get("Peer") or {}).values():
        if not isinstance(peer, dict) or not peer.get("Online") or TAG_RUNNER not in (peer.get("Tags") or []):
            continue
        host, dns = str(peer.get("HostName") or ""), str(peer.get("DNSName") or "").split(".", 1)[0]
        if host != name and not re.fullmatch(re.escape(name) + r"(-\d+)?", dns):
            continue
        ips = [ip for ip in peer.get("TailscaleIPs") or [] if "." in ip]
        if not ips:
            continue
        found = {"name": name, "ip": ips[0], "online": True, "host_keys": list(peer.get("sshHostKeys") or []),
                 "created": str(peer.get("Created") or "")}
        if best is None or found["created"] > best["created"]:
            best = found
    return best


def known_hosts(node) -> str:
    return "".join(f"{node['ip']} {key}\n" for key in node.get("host_keys") or [])


def ssh_argv(node, command, tty=False, home=None, to_relay=None) -> list:
    """SSH to the runner through athena's own Tailscale, its host key checked against the one the tailnet gives for that node. One
    connection is kept and shared (ControlMaster), so a message costs a round trip, not a handshake.

    `to_relay` names the relay's socket in `home` (relay.py), and makes the one connection that forwards anything: the runner's 127.0.0.1:7471 to it. It is
    its own, so the port goes when it does. ClearAllForwardings would clear that too, so no config file is read, and none adds another."""
    home = home or run_dir()

    def path(name):  # SSH reads an option's value as words, so a path with a space in it is quoted
        return f'"{home}/{name}"' if re.search(r"\s", str(home)) else f"{home}/{name}"
    options = [f"ProxyCommand={shlex.quote(tool('tailscale'))} " + shlex.quote(f"--socket={home}/tailscaled.sock") + " nc %h %p", "StrictHostKeyChecking=yes",
               f"UserKnownHostsFile={path('known_hosts-' + node['name'])}", "ConnectTimeout=10", "ServerAliveInterval=5", "ServerAliveCountMax=2",
               "BatchMode=yes", "ForwardAgent=no", "LogLevel=ERROR"]
    if to_relay:
        options += ["ExitOnForwardFailure=yes", f"RemoteForward={relay.HOST}:{relay.PORT} {path(to_relay)}"]
    else:  # nothing of this Mac goes to a machine the worker's Claude is root on
        options += ["ClearAllForwardings=yes", "ControlMaster=auto", f"ControlPath={path('cm-%C')}", "ControlPersist=120"]
    return ["ssh", *(["-F", "none"] if to_relay else []), *(part for option in options for part in ("-o", option)), *(["-tt"] if tty else []),
            f"root@{node['ip']}", shlex.join(command)]


# athena's own Tailscale


def programs_dir() -> Path:
    """Where `cloud-link setup` puts Tailscale's two programs on a Mac that has none."""
    return store.path("cloudlink", "bin")


def tool(name) -> str:
    """`tailscale` or `tailscaled`: athena's own pair where `cloud-link setup` had to build one, as PATH's was missing, half there (the app
    brings only the first) or didn't run; else PATH's."""
    own = programs_dir()
    return str(own / name) if all((own / one).exists() for one in ("tailscale", "tailscaled")) else name


def _ts(*args, timeout=20):
    try:
        done = subprocess.run([tool("tailscale"), f"--socket={run_dir()}/tailscaled.sock", *args], capture_output=True, text=True, errors="replace", timeout=timeout)
    except FileNotFoundError:
        raise LinkError("tailscale is not installed here, and the link to cloud workers needs it: run athena cloud-link setup")
    except subprocess.TimeoutExpired:
        return 124, "tailscale did not answer"
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def status():
    """What athena's Tailscale says, or None when it isn't running."""
    code, said = _ts("status", "--json", timeout=5)
    try:
        return json.loads(said) if said.lstrip().startswith("{") else None
    except ValueError:
        return None


def up_argv(secret) -> list:
    """What joins athena's node: a key its OAuth client makes for tag:athena-hq, and shields up. A Tailscale in userspace mode
    hands what reaches its node to this Mac's own loopback, so the node takes nothing from anyone: it only dials out."""
    return ["up", f"--auth-key=file:{secret}", f"--advertise-tags={TAG_HQ}", "--hostname=athena-hq", "--shields-up", "--timeout=40s"]


def up() -> dict:
    """athena's own node, on the tailnet: its daemon started if it isn't running (userspace mode: no root, no system VPN), then
    joined as tag:athena-hq. One caller at a time: the window and its reader both ask at once."""
    now = status()
    if now and now.get("BackendState") == "Running":
        return now
    with store.locked("locks/cloudlink-up.lock"):
        now = status()
        if now and now.get("BackendState") == "Running":
            return now
        if now is None and _daemon_alive():  # there, and silent (this Mac just woke, say): never a second one on its socket
            raise LinkError("athena's Tailscale is running and not answering; trying again shortly")
        if now is None:
            log = open(home() / "tailscaled.log", "ab")
            try:
                proc = subprocess.Popen([tool("tailscaled"), "--tun=userspace-networking", f"--statedir={home()}",
                                         f"--state={home()}/tailscaled.state", f"--socket={run_dir()}/tailscaled.sock"],
                                        stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
            except FileNotFoundError:
                raise LinkError("tailscaled is not installed here, and the link to cloud workers needs it: run athena cloud-link setup")
            finally:
                log.close()
            store.write_text(home() / "tailscaled.pid", str(proc.pid))
            for _ in range(40):
                if status() is not None:
                    break
                time.sleep(0.25)
        secret = secret_file()
        if not secret.exists():
            raise LinkError(f"no Tailscale credential at {secret}: an OAuth client secret scoped to auth keys for {TAG_HQ}, mode 0600. "
                            "`athena cloud-link setup` makes it")
        code, said = _ts(*up_argv(secret), timeout=60)
        now = status()
        if not now or now.get("BackendState") != "Running":
            raise LinkError(f"athena's Tailscale did not come up: {said.strip()[-300:] or 'no output'}")
        return now


def _daemon_alive() -> bool:
    try:
        os.kill(int((home() / "tailscaled.pid").read_text().strip()), 0)
        return True
    except (OSError, ValueError):
        return False


def _down_mark() -> Path:
    return home() / "down"


def rise():
    """`cloud-link up`: a node taken down on purpose may come up again."""
    _down_mark().unlink(missing_ok=True)
    return up()


def down() -> bool:
    """athena's node off the tailnet, and the daemon this athena started stopped, until `cloud-link up`: nothing that uses the
    link brings it back by itself. False when there was no daemon."""
    store.write_text(_down_mark(), str(time.time()))
    _ts("logout")
    record = home() / "tailscaled.pid"
    try:
        pid = int(record.read_text().strip())
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    record.unlink(missing_ok=True)
    return True


def node_of(worker, bring_up=True) -> dict:
    """The worker's runner, as the tailnet has it now, with its host keys written where SSH reads them."""
    name = node_name(worker.get("cloud_session") or worker.get("session_url"))
    if not name:
        raise LinkError(f"{worker.get('name')} has no cloud session on record, so its runner can't be named")
    if _down_mark().exists():
        raise LinkError("athena's own tailnet node was taken down (athena cloud-link down); `athena cloud-link up` brings it back")
    now = up() if bring_up else status()
    node = find_node(now, name)
    if not node:
        raise LinkError(f"its runner ({name}) is not on the tailnet yet")
    target = run_dir() / f"known_hosts-{name}"
    text = known_hosts(node)
    if not target.exists() or target.read_text() != text:
        store.write_text(target, text)
    return node


def run_on(worker, command, input=None, timeout=SSH_TIMEOUT, node=None):
    """(exit code, what it printed) of a command on the worker's runner. A runner that can't be found or reached is exit 255."""
    try:
        node = node or node_of(worker)
        done = subprocess.run(ssh_argv(node, command), input=input, capture_output=True, text=True, errors="replace", timeout=timeout)
    except LinkError as exc:
        return 255, str(exc)
    except subprocess.TimeoutExpired:
        return 255, f"no answer from the runner in {timeout}s"
    except OSError as exc:
        return 255, f"ssh did not run: {exc}"
    return done.returncode, (done.stdout or "") + ("" if done.returncode == 0 else (done.stderr or ""))


# What the session is given


def first_prompt(repo, worker, task) -> str:
    """The session's prompt for a linked worker: its task, under one line for the runner's hook (setup.sh). The hook takes that line
    off and gives the rest, as it is, to the Claude it starts in the runner's terminal, which is the worker. No model reads the line,
    and the session's own Claude is never given anything: what the machine does for the link is the environment's, not the prompt's."""
    who = gitops.identity(repo)
    head = {"name": worker["name"], "branch": worker["branch"], "model": worker.get("model"), "effort": worker.get("effort"),
            "git_name": who["name"], "git_email": who["email"], "until": time.time() + expiry_hours() * 3600,
            "runner": _cloudwork.helper_ref(repo, AGENT_SOURCE, _cloudwork.RUNNER_REFS), "workdir": _cloudwork.helper_ref(repo),
            "home": True}  # a home bundle is on its way: its start waits for it, for a while
    return f"{agent.HEADER} {json.dumps(head)}\n{agent.ALONE}\n{task}"


def prompt_file(name) -> Path:
    """What its session was first given, kept to bring its runner back with."""
    return store.path("run", f"cloud-prompt-{name}.txt")


def wake_text(name) -> str:
    """A runner that knows its worker takes this as a wake. One whose VM was rebuilt with no files starts the worker again, from its task
    and its branch, and for no longer than it had."""
    try:
        head, _, task = prompt_file(name).read_text().partition("\n")
        return f"{agent.HEADER} {json.dumps({**json.loads(head[len(agent.HEADER):]), 'again': True})}\n{task}"
    except (OSError, ValueError):
        return agent.WAKE


KEEPER_MODEL = "haiku"


def keep_awake(worker):
    """The session's own model asked its one word, once: the runner's Stop hook has it answer again (agent.AGAIN) for as long as the worker is wanted."""
    caps.get("cloud").send_session(worker, agent.WORD)


def publish(repo):
    _cloudwork.publish(repo, AGENT_SOURCE, _cloudwork.RUNNER_REFS)


def expiry_hours() -> float:
    """How long a linked worker stays up once launched, whatever it does, before it is retired."""
    return float(config.rex("cloud_expiry_hours"))


def expired(worker, now=None) -> bool:
    spawned = worker.get("spawned")
    return bool(linked(worker) and spawned and (time.time() if now is None else now) - float(spawned) > expiry_hours() * 3600)


# The link's own record, and the two queues


class Link:
    """One worker's link: what is queued for it, where reading its outbox stands, and whether the last try got through. `remote`
    runs one of the agent's commands on the runner and returns (exit code, output); everything else is here and on disk."""
    def __init__(self, name, worker, remote=None, state_path=None, fallback=None, to_hq=None, on_report=None, answer=None):
        self.name, self.worker = name, worker
        self.path = Path(state_path) if state_path else store.path("run", f"cloudlink-{name}.json")
        self.remote = remote or (lambda argv, input=None, timeout=SSH_TIMEOUT: run_on(worker, ["python3", AGENT, *argv], input, timeout))
        self.fallback = fallback
        self.delivered, self.restarted = {}, False  # what the last flush got through, by a message's own key; a rebuilt runner seen
        self.to_hq = to_hq or tell_hq
        self.on_report = on_report or (lambda report, summary: record_report(name, worker, report, summary))
        self.answer = answer or (lambda entry: threading.Thread(target=answers.answer, args=(self, entry), daemon=True).start())  # the reader reads on

    @contextlib.contextmanager
    def _state(self):
        """The record, read and written under its own lock: a send and the pane's reader are different processes."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(f"{self.path}.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                state = json.loads(self.path.read_text())
            except (OSError, ValueError):
                state = {}
            state = {"out_seq": 0, "queue": [], "in_cursor": 0, "up": None, "since": None, "why": None, **state}
            yield state
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(state))
            os.replace(tmp, self.path)

    def read(self) -> dict:
        with self._state() as state:
            return dict(state)

    def _mark(self, is_up, why=None):
        with self._state() as state:
            if state["up"] is not is_up:
                state.update(up=is_up, since=time.time())
            lines = plain(why or "").strip().splitlines()
            state["why"] = None if is_up or not lines else lines[-1][:160]

    def pending(self) -> list:
        return list(self.read()["queue"])

    def runner_is(self, ident) -> bool:
        """The runner said which it is. The first time, that is noted. If it is another than last time, its VM was reclaimed
        and rebuilt with none of its files: its numbers started over, so this side's do too (what is still queued keeps its
        order under new numbers), the agent and the task are copied again, and HQ is told. False when it changed."""
        if not ident:
            return True
        with self._state() as state:
            before = state.get("runner")
            state["runner"] = ident
            if before in (None, ident):
                return True
            self.restarted = True
            queue = sorted(state["queue"], key=lambda m: m["seq"])
            state.update(in_cursor=0, out_seq=len(queue), queue=[{**m, "seq": at} for at, m in enumerate(queue, 1)],
                         agent=None, asks={}, taken={}, answers=[])
        self.to_hq(f"cloud worker {self.name}'s runner was rebuilt (its VM was reclaimed, and what was only on it is gone): its link "
                   f"starts over, and its Claude starts again from its task and its branch")
        return False

    def missing(self, why, now=None):
        """The runner is not on the tailnet. For a moment that is a launch or a wake under way; past WAKE_AFTER its VM was
        paused, or has not joined, so its session is woken, which a message does, and HQ is told. If it stays away it
        is woken again after each wait in WAKE_BACKOFF, longer every time; after the last, waking stops, with one line to HQ
        that says so and why: a join that keeps failing, or a session that is gone, is a person's to look at, not a paid turn
        every few minutes for ever. One that stopped at a usage limit is left until that resets, and only then are its wakes counted."""
        now = time.time() if now is None else now
        with self._state() as state:
            since = state.get("missing_since") or now
            state["missing_since"] = since
            wakes, last = int(state.get("wakes") or 0), state.get("woke") or 0
            most = len(WAKE_BACKOFF) + 1  # wakes in all: one at the threshold, one after each wait
            act = None
            joined = bool(state.get("runner"))
            if state.get("gave_up") or now < (state.get("limit_until") or 0) or now - since < (WAKE_AFTER if joined else NEVER_AFTER):
                pass
            elif wakes == 0 or (wakes < most and now - last >= WAKE_BACKOFF[wakes - 1]):
                act = "wake"
                state.update(woke=now, wakes=wakes + 1)
            elif wakes >= most and now - last >= WAKE_BACKOFF[-1]:
                act = "stop"
                state["gave_up"] = True
            if act and not joined:
                act = "never"
                state["gave_up"] = True
        away = f"cloud worker {self.name}'s runner has been off the tailnet for {int(now - since)}s"
        if act == "never":  # sending it its task again would only give it to whoever had it the first time
            self.to_hq(f"cloud worker {self.name} never started: its machine has not joined the tailnet in {int(now - since)}s. Is athena's setup "
                       f"script (athena/caps/cloudlink/setup.sh) in its cloud environment, as it is now? Look at its session, then retire it")
            return
        if act == "stop":
            self.to_hq(f"{away}, and {wakes} wakes did not bring it back: athena stopped waking it ({plain(why)[:160]}). Look at "
                       f"its session; `athena send` still reaches it that way")
        if act != "wake":
            return
        until, known = self._limited(now)  # outside the lock, as it takes seconds; the wake it may put off is this call's alone by now
        if until:
            with self._state() as state:
                state.update(limit_until=until, wakes=0, woke=None)
            at = time.strftime("%H:%M", time.localtime(until - LIMIT_MARGIN if known else until))
            self.to_hq(f"{away}: its session stopped at a usage limit. athena wakes it "
                       + (f"once that resets, at {at}" if known else f"at {at}, and hourly after that: the limit's reset time could not be read"))
            return
        try:
            if not self.fallback:
                raise LinkError("it has no session to wake it through")
            self.fallback(wake_text(self.name))
            self.fallback(agent.WORD)  # the last one may have been lost with the VM
            self.to_hq(f"{away}: woke its session so it joins again ({plain(why)[:120]})")
        except Exception as exc:
            self.to_hq(f"{away} and could not be woken ({exc}): look at its session")

    def _limited(self, now) -> tuple:
        """(until when to leave a session alone that stopped at a usage limit, whether that is the limit's own reset), or (None, False). A
        turn that fails on a limit runs no Stop hook, so nothing keeps the machine awake after it, and a wake before the reset fails the
        same way. Its last words say so, and can be read with its machine gone. When they can't be, a limit the whole fleet is parked for
        counts: it is the same account."""
        limits = caps.get("limits")
        if not limits:
            return None, False
        try:
            said = next((event for event in reversed(_cloudevents.newest(self.worker.get("cloud_session"))) if event["kind"] == "said"), None)
        except (_cloudevents.EventsError, OSError):
            until = limits.parked(now)
            return (until + LIMIT_MARGIN, True) if until else (None, False)
        if not said or not limits.LIMIT.fullmatch(said["text"].strip()):
            return None, False
        try:
            at = calendar.timegm(time.strptime(said["at"], "%Y-%m-%d %H:%M"))
        except (TypeError, ValueError):  # read as of now, it would be put off again at every look
            return None, False
        reset = limits.read_reset(said["text"], at)
        known = bool(reset and reset > at)  # a time that had passed is some other day's: a weekly limit's, say
        until = reset + LIMIT_MARGIN if known else at + limits.UNKNOWN_RESET
        return (until, known) if until > now else (None, False)

    def found(self):
        with self._state() as state:
            state.update(missing_since=None, woke=None, wakes=0, gave_up=None, limit_until=None)

    def forget(self):
        """The record gone: a worker retired, or a name about to be used again. A new worker starts from nothing."""
        for target in (self.path, Path(f"{self.path}.lock"), self.path.with_name(self.path.name + ".tmp")):
            target.unlink(missing_ok=True)

    # HQ to the worker

    def send(self, text) -> dict:
        """A message for the worker's terminal. Through the link now if it is up; else queued, and sent the old way meanwhile."""
        key = os.urandom(6).hex()  # its own, as its number changes if the runner turns out to be a rebuilt one
        with self._state() as state:
            state["out_seq"] += 1
            seq = state["out_seq"]
            state["queue"].append({"seq": seq, "text": text, "ts": time.time(), "key": key})
            answers.note_answer(state, text)
        self.flush()
        if key in self.delivered:
            seq, pasted = self.delivered[key]
            return {"seq": seq, "path": "tailnet", "pasted": pasted}
        seq = next((m["seq"] for m in self.pending() if m.get("key") == key), seq)
        path = "queued"
        if self.fallback:
            try:
                self.fallback(agent.sent(seq, text))  # the runner's hook pastes it in, under the same number
                path = "fallback"
            except Exception as exc:  # the queue still holds it: the link takes it when it is back
                path = f"queued (the fallback failed: {exc})"
        return {"seq": seq, "path": path, "pasted": False}

    def flush(self) -> dict:
        """What is queued, in order, until one doesn't get through. {number: whether it is in the terminal already} for each the
        runner took: one it took but holds (Claude was in a dialog, or the one before it is still on its way) is its to paste."""
        acked, again = {}, True
        while again:  # once more from the top when the runner turns out to be a rebuilt one: the queue was renumbered
            again = False
            for item in sorted(self.pending(), key=lambda m: m["seq"]):
                code, said = self.remote(["deliver"], input=json.dumps({"seq": item["seq"], "text": item["text"],
                                                                         "runner": self.read().get("runner")}))
                answer = _last_json(said) if code == 0 else None
                if answer and not self.runner_is(answer.get("runner")) and not acked:
                    again = True
                    break
                if not answer or answer.get("ack") != item["seq"]:
                    self._mark(False, said)
                    return acked
                acked[item["seq"]] = bool(answer.get("pasted") or answer.get("dup"))
                if item.get("key"):
                    self.delivered[item["key"]] = (item["seq"], acked[item["seq"]])
                with self._state() as state:
                    state["queue"] = [m for m in state["queue"] if m["seq"] != item["seq"]]
        if acked:
            self._mark(True)
        return acked

    # The worker to HQ

    def receive(self) -> list:
        """What the worker posted since the last entry taken, each handled once."""
        code, said = self.remote(["outbox", "--after", str(self.read()["in_cursor"])])
        if code != 0:
            self._mark(False, said)
            return []
        self._mark(True)
        self.restarted = False
        taken = self._take(said)
        if self.restarted:  # a rebuilt runner: what was asked for was after a number of the old one's. Its own, from the start
            self.restarted = False
            code, said = self.remote(["outbox", "--after", "0"])
            taken += self._take(said) if code == 0 else []
        return taken

    def take_lines(self, text) -> int:
        return len(self._take(text))

    def _take(self, text) -> list:
        taken = []
        for line in (text or "").splitlines():
            entry = _json(line)
            if isinstance(entry, dict) and "seq" not in entry and entry.get("runner"):  # the outbox's first line: whose it is
                self.runner_is(entry["runner"])
                continue
            if not isinstance(entry, dict) or not isinstance(entry.get("seq"), int):
                continue
            with self._state() as state:
                if entry["seq"] <= state["in_cursor"]:
                    continue
                state["in_cursor"] = entry["seq"]  # taken before it is handled: a crash here loses one line to HQ, never repeats one
            self._handle(entry)
            taken.append(entry)
        return taken

    def _handle(self, entry):
        if entry.get("kind") == "report" and isinstance(entry.get("report"), dict):
            report = entry["report"]
            summary = plain(report.get("summary") or "")
            new = True
            try:
                new = self.on_report(report, summary) is not False  # False: this side has it already, from the branch
            finally:
                if new:
                    self.to_hq(f"cloud worker {self.name} filed {plain(report.get('status'))}: "
                               f"{summary or plain(report.get('verify')) or 'no summary'}")
        elif entry.get("kind") == "msg":
            self.to_hq(f"message from cloud worker {self.name}: {plain(entry.get('text'))}")
        elif entry.get("kind") == "progress":  # its band's numbers, kept as a local worker's are; HQ is told nothing
            if progress := caps.get("progress"):
                progress.take(self.name, entry.get("progress"))
        elif entry.get("kind") == "hq-ask":
            answers.ask(self, entry)
        elif entry.get("kind") in answers.KINDS:
            answers.take(self, entry)
            self.answer(entry)

    def words(self) -> str:
        """The link in a line, for status and the pane: which way messages go now."""
        state = self.read()
        queued = f"{len(state['queue'])} queued" if state["queue"] else "nothing queued"
        asked = len(answers.waiting(state))
        queued += f"; {asked} hq-ask waiting for HQ" if asked else ""
        if state["up"]:
            return f"tailnet, up since {_clock(state['since'])}; {queued}"
        if state["up"] is None:
            return f"tailnet, not tried yet; {queued}"
        return (f"tailnet, down since {_clock(state['since'])}" + (f" ({state['why']})" if state["why"] else "") +
                f"; {queued}; messages go by `claude -p --cloud` and reports by the branch meanwhile")


def _clock(ts) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts)) if ts else "?"


def _json(line):
    try:
        return json.loads(line)
    except ValueError:
        return None


def _last_json(text):
    for line in reversed((text or "").strip().splitlines()):
        found = _json(line)
        if isinstance(found, dict):
            return found
    return None


def link_for(name, worker=None) -> Link:
    worker = worker or ledger.get(name) or {}
    cloud = caps.get("cloud")
    return Link(name, {**worker, "name": name},
                fallback=(lambda text: cloud.send_session({**worker, "name": name}, text)) if cloud else None)


def forget(name):
    """Everything this side keeps for a worker's link: its record, the task waiting for its terminal and its progress."""
    Link(name, {"name": name}).forget()
    if progress := caps.get("progress"):
        progress.fresh(name)
    for target in (prompt_file(name), store.path("run", f"cloudlink-measure-{name}.json"), relay.socket_at(name)):
        target.unlink(missing_ok=True)


# What arrives, on this side


def tell_hq(text):
    """One line to HQ's inbox, now; kept in athena's own inbox when HQ can't be reached, so it is read at the next look."""
    try:
        inbox.post(inbox.socket_of(config.hq_name()), text, SENDER)
    except Exception:  # no HQ running, or its inbox is not this athena's: nothing is lost
        store.append_line(store.path("run", "inbox.jsonl"), {"ts": time.time(), "line": text})


def record_report(name, worker, report, summary):
    """A report that came over the link, written to the worker's status file as the gate writes a local one. What the runner
    wrote is kept without its control characters: it is drawn on the status card. False when this side has that report
    already (it was filed with the link down, and came as a commit on the branch first)."""
    hooks = caps.get("hooks")
    summary = plain(summary)
    full = {"status": plain(report.get("status")).upper(), "pr": "", "head": "", "verify": plain(report.get("verify")),
            "decisions": [plain(entry) for entry in report.get("decisions") or []],
            "concerns": [plain(entry) for entry in report.get("concerns") or []]}
    waiting = " ".join(plain(report.get("waiting")).split())[:40]
    if waiting:
        full["waiting"] = waiting
    same = ("status", "verify", "decisions", "concerns", "waiting")
    known = store.read_dict(store.path("workers", f"{name}.json"))
    had = known.get("report") or {}
    if had and all(had.get(key) == full.get(key) for key in same):
        return False
    repo, branch = worker.get("repo"), worker.get("branch")
    cloud = caps.get("cloud")
    for key, read in (("head", lambda: gitops.git(repo, "ls-remote", "origin", f"refs/heads/{branch}", check=False, timeout=30).split("\t")[0]),
                      ("pr", lambda: (cloud._open_pr(worker) if cloud else None) or "")):
        try:  # each by itself: the report stands without either, and one that can't be read doesn't cost the other
            if repo and branch:
                full[key] = read()
        except Exception:
            pass
    full["head"] = full["head"] or str(known.get("cloud_tip") or "")  # the branch couldn't be read now: the last tip seen
    why = hooks.refusal("", full, None) if hooks else None  # the gate's own rules, as a report commit is held to them
    if not why and full["status"] in ("DONE", "DONE_WITH_CONCERNS") and not worker.get("no_pr") and repo and gitops.github_slug(repo) \
            and not full["pr"]:
        why = f"{full['status']} needs an open PR for {branch}, and none was found"
    state = "idle-unreported" if why else hooks.next_state("working", {"hook_event_name": "Stop"}, {"report": full})[0] if hooks else "done"
    target = store.path("workers", f"{name}.json")
    with store.locked(f"locks/{name}.hook.lock"):
        prev = store.read_dict(target)
        data = {**prev, "name": name, "state": state, "event": "cloud-link", "ts": time.time()}
        if why:
            data.update(summary=f"its report over the link was not accepted: {why}", report=None)
        else:
            data.update(summary=summary[:300], report=full, last_report=full, last_summary=summary[:300], link_report=time.time())
        store.write_json(target, data)
    if state != prev.get("state"):
        bus.emit("worker.state", name=name, before=prev.get("state"), state=state)
    return True


# Which setup script the environment has


def script_version(text=None) -> str:
    """The sha256 of setup.sh without the one line that holds it. The script can't see how it is run, so it can't hash itself: it
    carries this, and writes it on the machine it sets up."""
    return hashlib.sha256(STAMP.sub("", SETUP_SCRIPT.read_text() if text is None else text, count=1).encode()).hexdigest()


def _environments() -> Path:
    return store.path("cloudlink", "environments.json")


def note_script(environment, version, at, joined=False):
    """What a worker launched at `at` says its environment's script was, or the person pasted then. An older worker says nothing of the
    environment as it is now: its machine was made with the script of its day."""
    with store.locked("locks/cloudlink-environments.lock"):
        every = store.read_dict(_environments())
        had = every.get(environment) or {}
        new = dict(had)
        if at >= float(had.get("at") or 0) or version == script_version():
            new.update(script=version, at=max(at, float(had.get("at") or 0)))
        if joined:
            new["joined"] = True
        if new != had:
            store.write_json(_environments(), {**every, environment: new}, indent=1)


def script_is_old(environment):
    """Whether the environment's script is another than this athena's, as the last worker there said; None when none has."""
    known = (store.read_dict(_environments()).get(environment) or {}).get("script")
    return None if known is None else known != script_version()


def has_joined(environment) -> bool:
    """Whether a worker of that environment was ever on the tailnet, which takes its network secret."""
    return bool((store.read_dict(_environments()).get(environment) or {}).get("joined")) or any(
        linked(worker) and worker.get("environment") == environment
        and store.read_dict(store.path("run", f"cloudlink-{worker['name']}.json")).get("runner") for worker in ledger.live())


def checks(ctx):
    """An old script has a name of its own, there only while it is old. `athena update` goes back to the release before when a check that
    passed fails, and a release that brings a new setup.sh must not undo itself over it."""
    environment = link_environment()
    old = script_is_old(environment) if environment else None
    if old is None:
        return []
    if old:
        return [caps.Check("cloud-link-script", False, "the environment's setup script is older than this athena: run athena cloud-link setup",
                           short="old cloud setup script")]
    return [caps.Check("cloud-link", True, "the cloud environment's setup script is this athena's")]


# Bringing the runner's side up


def _digest() -> str:
    """Which agent this athena has: what is on a runner is compared with it, and copied again when it differs."""
    return hashlib.sha256(AGENT_SOURCE.read_text().encode()).hexdigest()[:16]


def ensure(name, worker=None, link=None, relayed=None) -> dict:
    """The runner ready for its window: the agent there (copied when it changed), the worker's Claude running in its terminal (on
    its task the first time, resumed after a pause), and anything queued sent. `relayed` is set while the relay can be reached."""
    worker = {**(worker or ledger.get(name) or {}), "name": name}
    link = link or link_for(name, worker)
    try:
        node = node_of(worker)
    except LinkError as exc:
        if "not on the tailnet" in str(exc):  # this side is up and the runner is not there: past a threshold, wake it
            link.missing(str(exc))
        raise
    link.found()
    source, digest = AGENT_SOURCE.read_text(), _digest()

    def copy_agent():
        code, said = run_on(worker, ["sh", "-c", f"mkdir -p {AGENT_DIR} && cat > {AGENT} && chmod 755 {AGENT} && ln -sf {AGENT} "
                                     "/usr/local/bin/athena"], input=source, node=node)
        if code != 0:
            link._mark(False, said)
            raise LinkError(f"the agent could not be copied to the runner: {said.strip()[-200:]}")

    if link.read().get("agent") != [digest, node["ip"]]:
        copy_agent()
    # Which runner this is, before anything is taken as already there: a VM that was reclaimed and rebuilt has neither the
    # agent nor the task, whatever this side remembers, and may have the old one's address.
    code, said = link.remote(["status"], timeout=30)
    if code != 0:
        copy_agent()
        code, said = link.remote(["status"], timeout=30)
    answer = _last_json(said) if code == 0 else None
    if not answer:
        link._mark(False, said)
        raise LinkError(f"the runner's agent does not answer: {said.strip()[-200:]}")
    link.runner_is(answer.get("runner"))  # a new runner: this side's numbers and what it had copied start over
    with link._state() as held:
        held["agent"] = [digest, node["ip"]]
    if worker.get("environment") and "setup" in answer:
        note_script(worker["environment"], answer["setup"], float(worker.get("spawned") or 0), joined=True)
    if relayed and relay.wanted() and link.read().get("home") != link.read().get("runner"):
        relayed.wait(RELAY_WAIT)  # its Claude looks for its MCP servers as it starts, which is when the bundle is there
    bundle.send(worker, link, node, answer.get("setup_failed") or ())  # its Claude's start waits for it
    bundle.start_copies(worker, link, node)
    try:
        who = gitops.identity(worker["repo"]) if worker.get("repo") else {}
    except gitops.GitError as exc:
        raise LinkError(str(exc))
    argv = (["ensure", "--label", name] + (["--branch", worker["branch"]] if worker.get("branch") else []) +
            [part for key, value in who.items() for part in (f"--git-{key}", value)] +
            [part for key in ("model", "effort") for part in (f"--{key}", worker.get(key) or config.get(key))])
    code, said = link.remote(argv, timeout=60)
    answer = _last_json(said) if code == 0 else None
    if not answer:
        link._mark(False, said)
        raise LinkError(f"the worker's terminal did not start: {said.strip()[-200:]}")
    if answer.get("terminal") == "none":  # the runner's own hook starts it, with its task: never from here
        raise LinkError("its Claude is starting")
    link._mark(True)
    link.flush()
    answers.give(link)
    return {**answer, "node": node["name"], "ip": node["ip"]}


def turn(worker):
    """"working" or "done", as the hooks of the worker's own Claude, the one in the terminal, last wrote on the runner; None when that
    can't be read. The cloud session says nothing of it: its own Claude only keeps the machine awake."""
    code, said = run_on(worker, ["cat", f"{AGENT_DIR}/state.json"], timeout=15)
    try:
        found = json.loads(said) if code == 0 else None
    except ValueError:
        found = None
    return found.get("state") if isinstance(found, dict) else None


LEFT = "left the tailnet"


def leave(name, worker) -> str:
    """At retire: its transcript and work folder brought here, the machine let go, and the runner off the tailnet now, not when its
    ephemeral node times out."""
    kept = bundle.bring_back(name, worker)
    code, said = run_on(worker, ["sh", "-c", f"python3 {AGENT} release; (sleep 1; tailscale --socket={RUNNER_SOCKET} logout) "
                                 ">/dev/null 2>&1 &"], timeout=15)
    return (LEFT if code == 0 else f"not reached ({said.strip()[-120:]}); its ephemeral node drops off by itself") + f"; {kept}"


# The worker's terminal, from here: what a local worker's pane gives athena


KEYS = {"enter": "\r", "return": "\r", "esc": "\x1b", "escape": "\x1b", "tab": "\t", "shift+tab": "\x1b[Z", "space": " ", "backspace": "\x7f",
        "delete": "\x1b[3~", "up": "\x1b[A", "down": "\x1b[B", "right": "\x1b[C", "left": "\x1b[D", "home": "\x1b[H", "end": "\x1b[F",
        "pageup": "\x1b[5~", "pagedown": "\x1b[6~"}


def key_bytes(names) -> str:
    """`athena keys`' names (enter, esc, shift+tab, ctrl+u ...) as a terminal sends them; a single character is itself."""
    out = ""
    for name in names:
        low = str(name).lower()
        if low in KEYS:
            out += KEYS[low]
        elif re.fullmatch(r"ctrl\+[a-z]", low):
            out += chr(ord(low[-1]) & 31)
        elif len(str(name)) == 1:
            out += str(name)
        else:
            raise LinkError(f"no key named {name!r}")
    return out


def screen(worker) -> str:
    """What the worker's terminal shows now, as `athena screen` prints a local worker's: its tab here is a terminal like any."""
    pane = worker.get("cloud_pane") or {}
    if not pane.get("space"):
        raise LinkError("it has no tab here to read: `athena doctor --fix` makes it")
    return caps.CTX.backend.screen(Place(**{key: pane.get(key) for key in ("space", "window", "block")}))


def press(worker, names):
    """Keys into the worker's terminal."""
    code, said = run_on(worker, ["python3", AGENT, "type"], input=key_bytes(names))
    if code != 0:
        raise LinkError(f"the keys did not get there: {said.strip()[-200:] or 'no answer from its runner'}")


def follow(name, stop=None):
    """Reads the worker's outbox as it grows, for as long as this process lives: one SSH channel that the runner writes to. When it
    ends, the place is kept, and the next one reads on from there."""
    stop = stop or threading.Event()
    while not stop.is_set():
        worker = ledger.get(name) or {}
        if worker.get("state") != "live":
            return
        link = link_for(name, worker)
        try:
            node = node_of({**worker, "name": name})
            argv = ssh_argv(node, ["python3", AGENT, "outbox", "--after", str(link.read()["in_cursor"]), "--follow"])
            with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace") as proc:
                for line in proc.stdout:
                    link.take_lines(line)
                    if stop.is_set() or link.restarted:  # a rebuilt runner: read it again, from its own first entry
                        proc.terminate()
                        break
        except (LinkError, OSError):
            pass
        stop.wait(RETRY)


def tend(worker, now=None):
    """The watch's own look, a backstop for a window that was closed: what is queued goes out, what was posted comes in, and a
    runner that stays away is woken. It never holds the watch up: with athena's own node down it tries to bring it up only once
    in a while, and gives up on the rest until then."""
    now = time.time() if now is None else now
    here = status()
    if not here or here.get("BackendState") != "Running":
        if _down_mark().exists() or now - _tried.get("up", 0) < UP_RETRY:
            return
        _tried["up"] = now
        try:
            up()
        except LinkError:
            return
    link = link_for(worker["name"], worker)
    try:
        node_of({**worker, "name": worker["name"]}, bring_up=False)
    except LinkError as exc:
        if "not on the tailnet" in str(exc):
            link.missing(str(exc), now)
        return
    link.found()
    link.flush()
    answers.give(link)
    link.receive()


def words_for(name, worker=None) -> str:
    return link_for(name, worker).words()


# Measuring


def measure_keys(worker, count=50, settle=3.0) -> dict:
    """Key to screen, from this Mac: a key typed into the worker's terminal the way its tab types it, until the runner's Claude has
    painted it back. Each types one character and waits for its bytes to arrive."""
    far = subprocess.Popen(ssh_argv(node_of(worker), ["python3", AGENT, "pipe"]), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, bufsize=0)

    def until(mark, seconds):
        end, seen = time.monotonic() + seconds, b""
        while mark not in seen or not mark:
            left = end - time.monotonic()
            if left <= 0 or not select.select([far.stdout], [], [], left)[0]:
                return False
            data = os.read(far.stdout.fileno(), 65536)
            if not data:
                return False
            seen += data
        return True
    samples = []
    try:
        far.stdin.write(b'{"after": 0}\n')
        until(b"", settle)
        for n in range(count):
            mark, start = "abcdefghijklmnopqrstuvwxyz"[n % 26].encode(), time.monotonic()
            far.stdin.write(agent._frame(b"i", mark))
            if until(mark, 3):
                samples.append((time.monotonic() - start) * 1000)
            until(b"", 0.15)
        far.stdin.write(agent._frame(b"i", b"\x15"))  # ctrl+u: the typed marks are cleared from the worker's input box
        until(b"", 0.5)
    finally:
        far.terminate()
        far.wait()
    return _stats(samples, count)


def _stats(samples, asked) -> dict:
    if not samples:
        return {"asked": asked, "seen": 0}
    ordered = sorted(samples)
    return {"asked": asked, "seen": len(ordered), "median_ms": round(statistics.median(ordered), 1),
            "p95_ms": round(ordered[max(0, int(round(len(ordered) * 0.95)) - 1)], 1), "min_ms": round(ordered[0], 1),
            "max_ms": round(ordered[-1], 1)}


def measure_messages(name, worker, count=20, sends=3) -> dict:
    """The link's own speed, timed on this Mac's clock, and told to no one. `link_round_trip`: one command to the runner's agent
    and its answer, over the shared connection: what every message costs before anything is pasted. `send_until_taken`: a real
    `send`, from the call until the runner has taken it into the terminal (this types `sends` short lines into the worker's
    terminal, so it is for a worker that can be interrupted). `worker_to_hq`: an entry posted on the runner until this side has
    read it from the open outbox channel; the runner's clock is lined up with this one first, by the midpoint of its fastest
    answer. The entries are of a kind the reader takes and passes on to nobody."""
    node = node_of(worker)
    trips, offsets = [], []
    for n in range(count):
        t0, start = time.time(), time.monotonic()
        code, said = run_on(worker, ["python3", AGENT, "status"], node=node)
        took = time.monotonic() - start
        there = (_last_json(said) or {}).get("now")
        if code == 0:
            trips.append(took * 1000)
            if there:
                offsets.append((took, there - (t0 + took / 2)))
    skew = min(offsets)[1] if offsets else 0.0
    link = Link(name, worker, to_hq=lambda text: None, on_report=lambda report, summary: None)
    taken = []
    for n in range(sends):
        start = time.monotonic()
        out = link.send(f"latency probe {n + 1} of {sends} from athena: no reply needed")
        if out["path"] == "tailnet":
            taken.append((time.monotonic() - start) * 1000)
        time.sleep(1.0)
    arrived, lock = {}, threading.Lock()
    last = (_last_json(run_on(worker, ["python3", AGENT, "status"], node=node)[1]) or {}).get("out_last", 0)
    reader = subprocess.Popen(ssh_argv(node, ["python3", AGENT, "outbox", "--after", str(last), "--follow"]), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, errors="replace")

    def read():
        for line in reader.stdout:
            entry = _json(line)
            if isinstance(entry, dict) and entry.get("kind") == "probe":
                with lock:
                    arrived[entry.get("text")] = (time.time(), entry.get("ts"))
    threading.Thread(target=read, daemon=True).start()
    time.sleep(1.0)
    for n in range(count):
        run_on(worker, ["python3", AGENT, "probe", f"latency probe {n}"], node=node)
        time.sleep(0.1)
    time.sleep(1.5)
    reader.terminate()
    up = [(got - (posted - skew)) * 1000 for got, posted in arrived.values() if posted]
    return {"link_round_trip": _stats(trips, count), "send_until_taken": _stats(taken, sends), "worker_to_hq": _stats(up, count),
            "clock_offset_s": round(skew, 4)}


# Commands


def _configure(p):
    from athena.caps.cloudlink import setup
    p.add_argument("action", choices=("setup", "status", "up", "down", "ensure", "measure"))
    p.add_argument("worker", nargs="?")
    p.add_argument("--count", type=int, default=50, help="measure: how many keys to type and time")
    setup.configure(p)


def _run(args):
    if args.action == "setup":
        from athena.caps.cloudlink import setup
        return setup.run(args)
    if args.action == "up":
        now = rise()
        print(f"athena's Tailscale is up as {(now.get('Self') or {}).get('HostName')}, shields up: it takes no connection")
        return 0
    if args.action == "down":
        print("stopped" if down() else "this athena had started none")
        return 0
    if args.action == "status" and not args.worker:
        now = status()
        print("athena's Tailscale: " + (f"{now.get('BackendState')}, {len(now.get('Peer') or {})} peers in view" if now else "not running"))
        for worker in ledger.live():
            if linked(worker):
                print(f"  {worker['name']}: {words_for(worker['name'], worker)}")
        return 0
    worker = ledger.get(args.worker or "")
    if not worker or not linked(worker):
        raise LinkError(f"no linked cloud worker named {args.worker}")
    worker = {**worker, "name": args.worker}
    if args.action == "status":
        print("\n".join([words_for(args.worker, worker), *(f"  {line}" for line in answers.waiting(link_for(args.worker, worker).read()))]))
    elif args.action == "ensure":
        print(json.dumps(ensure(args.worker, worker)))
    elif args.action == "measure":
        print(json.dumps({"key_to_screen": measure_keys(worker, args.count), **measure_messages(args.worker, worker, min(args.count, 30))},
                         indent=1))
    return 0


def commands():
    return {"cloud-link": caps.Command("the tailnet link to cloud workers: set it up, its state, athena's own node up or down, a measure",
                                       _configure, _run)}
