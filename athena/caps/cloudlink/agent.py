#!/usr/bin/env python3
"""athena's program on a cloud worker's runner. athena copies this one file there over SSH and runs it; the worker's Claude runs
it too, as `athena report` and `athena msg`. Standard library only, and nothing from the rest of athena: it has to run alone.

It keeps three things in its folder (/var/lib/athena), each change under one lock, as several callers come at once (the link,
the session's prompt hook, the worker's own commands):

- the worker's terminal: a pseudo-terminal this program holds (`hold`), running Claude Code as it runs on a laptop. `ensure` starts it on the task
  the first time, under a session id of its own, and resumes that id after that, which is every time the VM comes back from a
  pause with its files but nothing running;
- messages in: `deliver` pastes one into that terminal. Each has a number. A number already taken is answered as a duplicate
  and pasted by no one, and a number that came ahead of the one before it waits for it, so the sender may retry freely and the
  order holds whichever way each arrived. Nothing is pasted unless Claude is at its prompt or working: not into a dialog, and
  not into the shell left behind when Claude exits; what waits goes in, in order, when the prompt is back;
- messages out: `report` and `msg` append to outbox.jsonl, numbered; `outbox --after N` gives what came after N, so the reader
  keeps its own place and nothing is read twice or missed across a dropped connection. When nobody has read for a while the
  link is down, and a report then also goes the old way, as a commit on the worker's branch.
"""
import argparse
import contextlib
import fcntl
import json
import os
import re
import pty
import shlex
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
import uuid

HOME = os.environ.get("ATHENA_AGENT_DIR", "/var/lib/athena")
TAIL = 65536  # bytes of what was printed that are looked at for where Claude is
HOLD_START = 30  # seconds a holder may take to answer for the first time
SHOWN = 4 << 20  # bytes of it a window that opens anew is given
READER_QUIET = 150  # seconds without a read of the outbox after which the link counts as down: the watch alone reads once a minute
READY = ("auto mode on", "? for shortcuts", "bypass permissions on", "accept edits on", "plan mode on", "manual mode on")
FIRST_RUN = ("Choose the text style", "Press Enter to continue")  # a new VM's Claude shows these once, before any prompt
HEADER = "athena-worker:"  # starts the one line over a worker's task that is for this program
ALONE = ("If you can read this line, this machine lacks athena's setup script, so the task below is not for you. Do none of it: reply only "
         "\"athena's setup script is not in this cloud environment\", and stop.")  # the next line, taken off with it
GO_ON = "This machine was restarted in the middle of your work, and your terminal with it. Go on from where you were."
WAKE = "athena wake"  # a prompt that only brings the machine back; so does a worker's first one sent `again`, to a machine that knows it
LOOK_EVERY = 5
AWAKE_EVERY = 240  # under the five minutes after which an idle session's VM is paused
WORD = "Reply with the one word: ok"  # all the session's own model is ever asked
JOIN_EVERY = 300
_SENT = re.compile(r"athena send #(\d+)\n(.*)", re.S)
DIALOG = ("Enter to confirm", "Esc to cancel", "Do you want to")
_WORDS_ONLY = re.compile(r"\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]|[\x00-\x1f]")
STATUSES = ("DONE", "DONE_WITH_CONCERNS", "IN_PROGRESS", "NEEDS_CONTEXT", "BLOCKED")
PASSING = ("DONE", "DONE_WITH_CONCERNS")
CLAUDE = "claude --permission-mode auto"


def _run(argv, input=None):
    """(exit code, what it printed) of a command; a missing one is exit 127."""
    try:
        done = subprocess.run(argv, input=input, capture_output=True, text=True, errors="replace", timeout=60)
    except FileNotFoundError:
        return 127, f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]}: timed out"
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def sent(seq, text) -> str:
    """A message for the terminal as it goes through the session's own prompt, when the link is down."""
    return f"athena send #{seq}\n{text}"


def _frame(kind, data=b"") -> bytes:
    return kind + struct.pack(">I", len(data)) + data


class Terminal:
    """One program on a terminal of its own, and every byte it printed. Nothing is drawn or understood here: whoever watches says how many
    bytes it has and is given the rest as they come, so a window that was away is exactly where it would have been. Frames come back: `i`
    what was typed, `r` the window's size, `o` what is shown though no program printed it, `q` the end of it, and `n` nothing, to
    ask whether it answers.

    There is one at a time. A lock that lives as long as the process says so, taken before anything of an earlier one's is touched and
    before its program runs: a second one, started for whatever reason, ends there, and never puts two Claudes in one checkout."""
    def __init__(self, argv, path, log):
        self.lock = open(f"{log}.lock", "w")  # noqa: SIM115 - held until the process ends; not inherited by what it runs
        for left in range(40, -1, -1):  # two seconds: whoever only looks (`has_terminal`) has it for an instant, a holder for good
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not left:
                    sys.exit(0)
                time.sleep(0.05)
        open(log, "wb").close()  # what an earlier terminal printed is not this one's: whoever watches starts over
        self.path, self.log, self.size, self.more, self.id = path, log, 0, threading.Condition(), uuid.uuid4().hex[:12]
        self.pid, self.master = pty.fork()
        if self.pid == 0:
            os.execvp(argv[0], argv)
        self._resize(50, 160)

    def _resize(self, rows, cols):
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", max(2, rows), max(10, cols), 0, 0))

    def _printed(self):
        with open(self.log, "ab", buffering=0) as log:  # appending, as another may add to it
            while True:
                try:
                    data = os.read(self.master, 65536)
                except OSError:  # the program is gone
                    data = b""
                if not data:
                    break
                self._add(log, data)
        with contextlib.suppress(OSError):
            os.unlink(self.path)
        os._exit(0)

    def _add(self, log, data):
        with self.more:
            log.write(data)
            self.size += len(data)
            self.more.notify_all()

    def _give(self, to, had, gone):
        """`had`: {id, after}, what the window has of which terminal. First a line that says what it is given: of this one, from where."""
        after = had["after"] if had.get("id") == self.id and 0 <= had["after"] <= self.size else max(0, self.size - SHOWN)
        try:
            to.sendall(json.dumps({"id": self.id, "at": after}).encode() + b"\n")
            with open(self.log, "rb") as log:
                log.seek(after)
                while not gone.is_set():
                    data = log.read(65536)
                    if data:
                        to.sendall(data)
                        continue
                    with self.more:
                        if self.size <= log.tell():
                            self.more.wait(5)
        except OSError:
            pass

    def _client(self, there):
        gone = threading.Event()
        try:
            with there, there.makefile("rb") as frames:
                had = json.loads(frames.readline())
                if had["after"] is not None:
                    threading.Thread(target=self._give, args=(there, had, gone), daemon=True).start()
                while True:
                    head = frames.read(5)
                    if len(head) < 5:
                        break
                    data = frames.read(struct.unpack(">I", head[1:])[0])
                    if head[:1] == b"i":
                        while data:
                            data = data[os.write(self.master, data):]
                    elif head[:1] == b"r":
                        self._resize(*json.loads(data))
                    elif head[:1] == b"o":
                        with open(self.log, "ab", buffering=0) as log:
                            self._add(log, data)
                    elif head[:1] == b"q":
                        os.killpg(self.pid, signal.SIGHUP)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        finally:
            gone.set()

    def serve(self):
        with contextlib.suppress(OSError):
            os.unlink(self.path)
        here = socket.socket(socket.AF_UNIX)
        here.bind(self.path)
        os.chmod(self.path, 0o600)
        here.listen(16)
        threading.Thread(target=self._printed, daemon=True).start()
        while True:
            threading.Thread(target=self._client, args=(here.accept()[0],), daemon=True).start()


def pipe(path):
    """A window's end of it, over SSH: standard input to the terminal's holder, and what it gives to standard output."""
    there = socket.socket(socket.AF_UNIX)
    there.connect(path)

    def up():
        while True:
            data = os.read(0, 65536)
            if not data:
                with contextlib.suppress(OSError):
                    there.shutdown(socket.SHUT_WR)
                return
            there.sendall(data)
    threading.Thread(target=up, daemon=True).start()
    while True:
        data = there.recv(65536)
        if not data:
            return
        while data:
            data = data[os.write(1, data):]


class Agent:
    def __init__(self, home=HOME, run=_run, sleep=time.sleep, hold=None):
        """`hold` starts the program that holds the terminal, given what runs in it."""
        self.home, self.run, self.sleep = home, run, sleep
        self.socket, self.hold = os.path.join(home, "pty.sock"), hold or self._hold
        os.makedirs(home, exist_ok=True)

    def _path(self, name):
        return os.path.join(self.home, name)

    @contextlib.contextmanager
    def _locked(self):
        with open(self._path("lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _read(self, name, default):
        try:
            with open(self._path(name)) as f:
                return json.load(f)
        except (OSError, ValueError):
            return default

    def _write(self, name, data):
        tmp = self._path(name + ".tmp")
        with open(tmp, "w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self._path(name))

    def ident(self) -> str:
        """This runner's id, made once and kept with its files. A VM that was reclaimed and rebuilt has none of them, so it
        makes another: that is how the other side knows its numbers no longer mean anything here."""
        try:
            with open(self._path("runner-id")) as f:
                found = f.read().strip()
            if found:
                return found
        except OSError:
            pass
        with self._locked():
            try:
                with open(self._path("runner-id")) as f:
                    found = f.read().strip()
            except OSError:
                found = ""
            if not found:
                found = uuid.uuid4().hex[:12]
                with open(self._path("runner-id"), "w") as f:
                    f.write(found)
            return found

    # Messages out: the worker to HQ

    def _entries(self):
        try:
            with open(self._path("outbox.jsonl")) as f:
                lines = f.read().splitlines()
        except OSError:
            return []
        entries = []
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:  # a line torn by a pause mid-write: it was never acknowledged, so it is not there
                continue
            if isinstance(entry, dict) and isinstance(entry.get("seq"), int):
                entries.append(entry)
        return entries

    def post(self, kind, body) -> dict:
        """One more numbered entry in the outbox."""
        with self._locked():
            entries = self._entries()
            entry = {"seq": (entries[-1]["seq"] if entries else 0) + 1, "kind": kind, **body, "ts": time.time()}
            with open(self._path("outbox.jsonl"), "a+") as f:
                f.seek(0, os.SEEK_END)
                if f.tell():  # after a torn last line, start a line of its own
                    f.seek(f.tell() - 1)
                    if f.read(1) != "\n":
                        f.write("\n")
                f.write(json.dumps(entry) + "\n")
                f.flush()
                os.fsync(f.fileno())
            return entry

    def outbox(self, after=0) -> list:
        return [entry for entry in self._entries() if entry["seq"] > after]

    def touch_reader(self):
        """HQ's side just read the outbox: the link is up."""
        with open(self._path("reader"), "w") as f:
            f.write(str(time.time()))

    def reader_recent(self) -> bool:
        try:
            return time.time() - os.path.getmtime(self._path("reader")) < READER_QUIET
        except OSError:
            return False

    def commit_report(self, report) -> str:
        """The report as the last commit on the worker's branch, the way a cloud worker without the link files it."""
        state = self._read("terminal.json", {})
        cwd, branch = state.get("cwd") or _repo_dir(), state.get("branch")
        if not branch:
            return "the link to HQ is down and this runner was not told its branch, so the report waits in the outbox"
        code, said = self.run(["git", "-C", cwd, "commit", "--allow-empty", "-m", f"athena report: {report['status']}", "-m",
                               "ATHENA-REPORT " + json.dumps(report)])
        if code == 0:
            code, said = self.run(["git", "-C", cwd, "push", "origin", f"HEAD:{branch}"])
        if code != 0:
            return f"the link to HQ is down and the report commit could not be pushed ({said.strip()[-160:]}): it waits in the outbox"
        return f"the link to HQ is down, so the report also went as a commit on {branch}"

    # The worker's terminal

    def _ask(self, kind, data=b"") -> bool:
        """One frame to the program that holds the terminal. False when nobody holds one."""
        try:
            with socket.socket(socket.AF_UNIX) as there:
                there.settimeout(5)
                there.connect(self.socket)
                there.sendall(json.dumps({"after": None}).encode() + b"\n" + _frame(kind, data))
                there.shutdown(socket.SHUT_WR)
                there.recv(1)  # until it has taken it
            return True
        except OSError:
            return False

    def has_terminal(self) -> bool:
        """Whether a holder is alive, by its lock. Its socket is no sign: one that is slow to answer, or to start, is there all the same."""
        try:
            with open(self._path("pty.log.lock"), "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True

    def tail(self) -> str:
        """The last of what the terminal's program printed, as words alone."""
        try:
            with open(self._path("pty.log"), "rb") as f:
                f.seek(max(0, os.fstat(f.fileno()).st_size - TAIL))
                return _WORDS_ONLY.sub(" ", f.read().decode(errors="replace"))
        except OSError:
            return ""

    def at_prompt(self) -> bool:
        """Whether a paste now lands in Claude's input: Claude is what runs (not the shell left when it exits: the start script keeps a
        mark for as long as its Claude runs), and its own status line was drawn after any dialog was."""
        if not os.path.exists(self._path("claude.running")):
            return False
        seen = re.sub(r"\s+", " ", self.tail())
        line = max(seen.rfind(mark) for mark in READY)
        return line >= 0 and line > max(seen.rfind(mark) for mark in DIALOG) and self._ask(b"n")

    def _hold(self, script):
        """The holder, on its own: it outlives whoever started it, and has that one's environment."""
        started, end = subprocess.Popen([sys.executable, os.path.abspath(__file__), "hold", script], stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True), time.time() + HOLD_START
        while time.time() < end and started.poll() is None:
            if self._ask(b"n"):
                return
            self.sleep(0.25)
        if self.has_terminal():  # slow to answer, or another one was there first
            return
        if started.poll() is None:  # it has nothing yet, and is not left to come up later beside the next one
            started.kill()
            started.wait()
        raise RuntimeError("the terminal did not start")

    def _paste(self, text):
        self._ask(b"i", b"\x1b[200~" + text.encode() + b"\x1b[201~")
        self.sleep(0.3)  # the paste lands before the key that submits it
        self._ask(b"i", b"\r")

    def _inbox(self):
        state = self._read("inbox.json", {})
        return {"cursor": int(state.get("cursor") or 0), "ahead": dict(state.get("ahead") or {}), "waiting": list(state.get("waiting") or [])}

    def _settle(self, state) -> int:
        """What waits, pasted in order, if Claude is at its prompt now. How many went in."""
        if not state["waiting"] or not self.at_prompt():
            return 0
        waiting = sorted(state["waiting"], key=lambda item: item["seq"])
        for at, item in enumerate(waiting):
            self._paste(item["text"])
            state["waiting"] = waiting[at + 1:]
            self._write("inbox.json", state)  # each one recorded as it goes: a pause mid-way repeats none
            if state["waiting"]:
                self.sleep(0.5)
        return len(waiting)

    def settle(self) -> int:
        with self._locked():
            return self._settle(self._inbox())

    def deliver(self, seq, text, runner=None) -> dict:
        """A message from HQ for the terminal, taken once. `pasted` says whether it is in the terminal already; when it is not,
        it is kept here and goes in when its turn comes and the prompt is there. One numbered for another runner (`runner` is
        the id the sender knows) is refused, not kept: its number means nothing here."""
        mine = self.ident()
        if runner and runner != mine:
            return {"ack": None, "stale": True, "runner": mine}
        with self._locked():
            state = self._inbox()
            if seq <= state["cursor"] or str(seq) in state["ahead"]:
                return {"ack": seq, "dup": True, "pasted": False, "runner": mine}
            if seq > state["cursor"] + 1:  # the one before it is still on its way: this one waits for it
                state["ahead"][str(seq)] = text
                self._write("inbox.json", state)
                return {"ack": seq, "dup": False, "pasted": False, "after": state["cursor"] + 1, "runner": mine}
            state["waiting"].append({"seq": seq, "text": text})
            state["cursor"] = seq
            while str(state["cursor"] + 1) in state["ahead"]:
                state["cursor"] += 1
                state["waiting"].append({"seq": state["cursor"], "text": state["ahead"].pop(str(state["cursor"]))})
            self._write("inbox.json", state)
            self._settle(state)
            return {"ack": seq, "dup": False, "pasted": not any(item["seq"] == seq for item in state["waiting"]), "runner": mine}

    def _wait_ready(self, tries=80) -> bool:
        """Until a Claude that was just started is at its prompt, stepping through what a new VM shows first (the theme, the
        security notes) and answering the folder trust prompt. Only ever for a terminal this call started."""
        answered = 0
        for _ in range(tries):
            seen = re.sub(r"\s+", " ", self.tail())
            if self.at_prompt():
                return True
            fresh = seen[answered:] if len(seen) > answered else ""
            if "rust this folder" in fresh:
                self._ask(b"i", b"\x1b[B\r")
                answered = len(seen)
            elif any(mark in fresh for mark in FIRST_RUN):
                self._ask(b"i", b"\r")
                answered = len(seen)
            self.sleep(0.5)
        return False

    def ensure(self, cwd=None, task_file=None, label=None, branch=None, git_name=None, git_email=None, model=None,
               effort=None, start=True) -> dict:
        """The terminal, running. Started on the task the first time, resumed after that; what waited is pasted in. A terminal
        that is already there is not touched: no key is pressed in it. What is committed in the checkout, a report among it, is
        under the human's name, `git_name` and `git_email`: a VM's git is set up as Claude, which a repository may refuse. Claude runs on
        `model` and `effort`, and again on those after a pause: with neither it takes a default of the VM's, which was Haiku.
        Without `start`, as athena asks over SSH, one that isn't there is only said to be missing: what starts it is the session's
        hook, which has the session's environment."""
        self.ident()  # made before the lock below is taken: it takes the lock itself the first time
        with self._locked():
            state = self._read("terminal.json", {})
            for key, value in (("name", git_name), ("email", git_email)):
                if value:
                    self.run(["git", "-C", cwd or state.get("cwd") or _repo_dir(), "config", f"user.{key}", value])
            if self.has_terminal():
                if branch and state.get("branch") != branch:
                    self._write("terminal.json", {**state, "branch": branch})
                went = self._settle(self._inbox())
                return {"terminal": "running", "ready": self.at_prompt(), "pasted": went, "runner": self.ident()}
            if not start:
                return {"terminal": "none", "ready": False, "pasted": 0, "runner": self.ident()}
            cwd = cwd or state.get("cwd") or _repo_dir()
            task_file = task_file or state.get("task_file")
            resume = state.get("claude_session") if state.get("started") else None
            session = resume or str(uuid.uuid4())
            model, effort = model or state.get("model"), effort or state.get("effort")
            claude = CLAUDE + "".join(f" --{key} {shlex.quote(value)}" for key, value in (("model", model), ("effort", effort)) if value)
            if resume:  # its own conversation by id: the session has one in the same folder
                busy = self._read("state.json", {}).get("state") == "working"  # cut off in a turn: nobody else may be there to say so
                line = f"{claude} --resume {session}{' ' + shlex.quote(GO_ON) if busy else ''} || {claude}"
            elif task_file:
                line = f'{claude} --session-id {session} "$(cat {shlex.quote(task_file)})"'
            else:
                line = f"{claude} --session-id {session}"
            with open(self._path("start.sh"), "w") as f:
                f.write(f"#!/bin/bash\n# written by athena's agent: the worker's Claude, as it runs on a laptop, in the environment of the\n"
                        f"# session whose hook started it (its proxy, certificates and git settings)\n"
                        f"cd {shlex.quote(cwd)}\nexport TERM=xterm-256color COLORTERM=truecolor LANG=${{LANG:-C.UTF-8}} ATHENA_TERMINAL=1\n"
                        "export CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN=1\n"  # so the terminal it is shown in scrolls it, not a round trip here
                        f"touch {self._path('claude.running')}\n{line}\nrm -f {self._path('claude.running')}\nexec bash -l\n")
            os.chmod(self._path("start.sh"), 0o755)
            with contextlib.suppress(OSError):  # a mark left by a pause: this start makes its own
                os.remove(self._path("claude.running"))
            label = label or state.get("label")
            self.hold(self._path("start.sh"))
            self._write("terminal.json", {"started": time.time(), "cwd": cwd, "task_file": task_file, "label": label,
                                          "branch": branch or state.get("branch"), "claude_session": session,
                                          "model": model, "effort": effort})
            ready = self._wait_ready()
            return {"terminal": "resumed" if resume else "started", "ready": ready, "pasted": self._settle(self._inbox()),
                    "runner": self.ident()}

    # The session's own prompt hook: the worker started, and the machine held

    def session(self, event) -> str:
        """What the UserPromptSubmit hook runs (setup.sh), with the event it was given. The session's prompt is a worker's task: it goes to
        a Claude in the terminal here, and never to the session's own. A later one is a message for that Claude. Returns what the session
        shows for it."""
        prompt, cwd = str(event.get("prompt") or ""), event.get("cwd")
        head, _, rest = prompt.partition("\n")
        new = head.startswith(HEADER)
        if new:
            given = json.loads(head[len(HEADER):])
            new = not (given.get("again") and self._read("worker.json", None))
        if new:
            with open(self._path("task.txt"), "w") as f:
                f.write(rest[len(ALONE) + 1:] if rest.startswith(ALONE) else rest)
            self._write("worker.json", given)
            self._set_up(cwd, given)
        worker = self._read("worker.json", {})
        if time.time() > worker.get("until", 0) or os.path.exists(self._path("release")):
            return "this worker is finished"
        self.ensure(**self._keys(worker, cwd))
        if not head.startswith(HEADER) and not prompt.startswith(WAKE):
            numbered = _SENT.fullmatch(prompt)
            if numbered:
                self.deliver(int(numbered[1]), numbered[2])
            else:
                self.say(prompt)
        return "the worker has it, in its terminal"

    def _set_up(self, cwd, given):
        """The work folder and its guard (cloud/workdir.py), as an unlinked worker is told to do by hand."""
        folder = os.path.join(cwd, ".athena")
        os.makedirs(folder, exist_ok=True)
        code, said = self.run(["git", "-C", cwd, "fetch", "-q", "origin", given["workdir"]])
        if code == 0:
            code, said = self.run(["git", "-C", cwd, "cat-file", "blob", "FETCH_HEAD"])
        if code != 0:
            raise RuntimeError(f"its work folder's helper could not be fetched: {said.strip()[-200:]}")
        with open(os.path.join(folder, "workdir.py"), "w") as f:
            f.write(said)
        code, said = self.run(["python3", os.path.join(folder, "workdir.py"), "setup", "--name", given["name"], "--branch", given["branch"],
                               "--git-name", given["git_name"], "--git-email", given["git_email"]])
        if code != 0:
            raise RuntimeError(f"its work folder could not be set up: {said.strip()[-200:]}")

    def say(self, text):
        """A message that came with no number: typed at the session's own page. In the terminal as soon as its prompt is there."""
        with self._locked():
            state = self._inbox()
            state["waiting"].append({"seq": state["cursor"], "text": text})
            self._write("inbox.json", state)
            self._settle(state)

    def awake(self) -> bool:
        """What the Stop hook runs each time the session's own small model has said its word: one stretch of waiting, with the worker
        looked after meanwhile, and then whether that model is to say it again. A session that only waits is stopped with its VM, in five
        minutes when idle and in about twenty-four with a hook held open (both seen live): a word every few minutes is what keeps it. All
        of it is here, so none of it needs the Mac."""
        worker = self._read("worker.json", None)
        if not worker:
            return False
        end, joined = time.time() + AWAKE_EVERY, self._read("joined.json", {}).get("at") or 0
        while time.time() < end:
            if os.path.exists(self._path("release")):
                return False
            if time.time() > worker.get("until", 0):
                try:
                    self.expire()
                except Exception as exc:
                    self.log(f"its time was up, and not all of its end was done: {type(exc).__name__}: {exc}")
                    with contextlib.suppress(OSError):
                        self.release()
                    self._ask(b"q")
                return False
            try:
                if time.time() - joined > JOIN_EVERY:  # a tailnet that dropped this machine: it is there by itself when the Mac is back
                    joined = time.time()
                    self._write("joined.json", {"at": joined})
                    self.run(["athena-join"])
                if self.has_terminal():
                    self.settle()
                else:
                    self.ensure(**self._keys(worker, event_cwd=None))
            except Exception as exc:  # said, and tried again at the next look: the one thing that can't be made good is an idle session
                self.log(f"{type(exc).__name__}: {exc}")
            self.sleep(LOOK_EVERY)
        return True

    def log(self, text):
        with contextlib.suppress(OSError), open(self._path("agent.log"), "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())} {text}\n")

    def _keys(self, worker, event_cwd):
        keys = {key: worker.get(key) for key in ("branch", "git_name", "git_email", "model", "effort")}
        return {**keys, "cwd": event_cwd, "task_file": self._path("task.txt"), "label": worker.get("name")}

    def expire(self):
        """Its time is up, and nobody has to be there to say so: what HQ finds later is on its branch and in the outbox."""
        reported = any(entry.get("kind") == "report" for entry in self._entries())
        self.post("msg", {"text": "my time is up, so this machine shuts down now" + ("" if reported else ", with no report filed")})
        if not reported:
            self.commit_report({"status": "BLOCKED", "verify": "", "decisions": [], "concerns": ["its time was up before it reported"],
                                "summary": "The worker's time was up before it filed a report."})
        self.release()
        self._ask(b"q")

    def release(self):
        """athena lets the machine go: `awake` sees this file, and the session goes idle."""
        with open(self._path("release"), "w") as f:
            f.write(str(time.time()))

    def status(self) -> dict:
        inbox = self._inbox()
        entries = self._entries()
        return {"terminal": self.has_terminal(), "in_cursor": inbox["cursor"], "waiting": len(inbox["waiting"]) + len(inbox["ahead"]),
                "out_last": entries[-1]["seq"] if entries else 0, "released": os.path.exists(self._path("release")),
                "now": time.time(), "runner": self.ident(), "setup": self._setup()}

    def _setup(self) -> str:
        """Which setup script made this machine, as the script itself wrote it; "" for one from before it did."""
        try:
            with open(self._path("setup.sha256")) as f:
                return f.read().strip()
        except OSError:
            return ""


def _repo_dir() -> str:
    """Where the session cloned the repository: the one folder under /home/user that is a git checkout."""
    root = "/home/user"
    try:
        for entry in sorted(os.listdir(root)):
            if os.path.isdir(os.path.join(root, entry, ".git")):
                return os.path.join(root, entry)
    except OSError:
        pass
    return os.getcwd()


def _report(agent, args) -> int:
    """`athena report`, as on a laptop: the same flags, held to the same first rule, and on its way to HQ at once."""
    if args.status not in STATUSES:
        print(f"not filed: --status is one of {', '.join(STATUSES)}")
        return 1
    if args.status in PASSING and not (args.verify or "").rstrip().endswith("-> pass"):
        print(f"not filed: a {args.status} needs --verify \"<command> -> pass\"")
        return 1
    report = {"status": args.status, "verify": args.verify or "", "decisions": args.decision or [], "concerns": args.concern or [],
              "summary": args.summary or ""}
    entry = agent.post("report", {"report": report})
    how = "on its way to HQ" if agent.reader_recent() else agent.commit_report(report)
    print(f"report filed: {args.status} (#{entry['seq']}; {how}), verify {report['verify'] or 'none'}. "
          "End your turn with a short plain summary.")
    return 0


def main(argv=None, agent=None) -> int:
    parser = argparse.ArgumentParser(prog="athena", description="athena on a cloud worker's runner")
    sub = parser.add_subparsers(dest="verb", required=True)
    p = sub.add_parser("report", help="file your report with HQ")
    p.add_argument("--status", required=True)
    p.add_argument("--verify")
    p.add_argument("--decision", action="append")
    p.add_argument("--concern", action="append")
    p.add_argument("--summary")
    p = sub.add_parser("msg", help="a message to HQ, now")
    p.add_argument("text", nargs="+")
    p = sub.add_parser("probe", help="an entry HQ's side reads and tells no one: for timing the link")
    p.add_argument("text", nargs="+")
    p = sub.add_parser("outbox")
    p.add_argument("--after", type=int, default=0)
    p.add_argument("--follow", action="store_true")
    sub.add_parser("deliver")
    p = sub.add_parser("relay", help="pass on a message that came through the session, its text on standard input")
    p.add_argument("seq", type=int)
    p = sub.add_parser("ensure")
    p.add_argument("--cwd")
    p.add_argument("--task-file")
    p.add_argument("--label")
    p.add_argument("--branch")
    p.add_argument("--git-name")
    p.add_argument("--git-email")
    p.add_argument("--model")
    p.add_argument("--effort")
    sub.add_parser("session", help="what the session's prompt hook runs")
    p = sub.add_parser("state", help="what the worker's Claude is doing, for its tab")
    p.add_argument("state", choices=("working", "done"))
    sub.add_parser("type", help="standard input, as keys into the terminal")
    sub.add_parser("pipe", help="the terminal, for a window over SSH")
    p = sub.add_parser("hold", help="holds the terminal this runs in")
    p.add_argument("script")
    sub.add_parser("awake", help="what the session's Stop hook runs")
    sub.add_parser("release")
    sub.add_parser("status")
    args = parser.parse_args(argv)
    agent = agent or Agent()
    if args.verb == "report":
        return _report(agent, args)
    if args.verb in ("msg", "probe"):
        entry = agent.post(args.verb, {"text": " ".join(args.text)})
        print(f"sent to HQ (#{entry['seq']})" if args.verb == "msg" else f"#{entry['seq']}")
    elif args.verb == "outbox":
        after, tended = args.after, None
        print(json.dumps({"runner": agent.ident()}), flush=True)  # first, which runner this is: its numbers are its own
        while True:
            if tended is None or time.monotonic() - tended >= 2:  # this reader is also what comes by: it marks the link up and pastes what waited
                agent.touch_reader()
                agent.settle()
                tended = time.monotonic()
            for entry in agent.outbox(after):
                print(json.dumps(entry), flush=True)
                after = entry["seq"]
            if not args.follow:
                break
            time.sleep(0.1)
    elif args.verb == "deliver":
        message = json.load(sys.stdin)
        print(json.dumps(agent.deliver(int(message["seq"]), str(message["text"]), message.get("runner"))))
    elif args.verb == "relay":
        out = agent.deliver(args.seq, sys.stdin.read().strip("\n"))
        print("already there: nothing pasted" if out["dup"] else "passed on" if out["pasted"] else "kept until its turn at the prompt")
    elif args.verb == "ensure":
        print(json.dumps(agent.ensure(args.cwd, args.task_file, args.label, args.branch, args.git_name, args.git_email,
                                      args.model, args.effort, start=False)))
    elif args.verb == "session":
        try:
            why = agent.session(json.load(sys.stdin))
        except Exception as exc:  # the session's own Claude is never given the prompt instead: what went wrong is said there
            why = f"athena could not start its worker: {exc}"
        print(json.dumps({"decision": "block", "reason": why}))
    elif args.verb == "state":  # Rex's program status (OSC 7501): the tab's badge
        agent._write("state.json", {"state": args.state})
        agent._ask(b"o", f"\x1b]7501;state={args.state}:app=claude-code\x1b\\".encode())
    elif args.verb == "type":
        if not agent._ask(b"i", sys.stdin.read().encode()):
            print("no terminal is running")
            return 1
    elif args.verb == "pipe":
        pipe(agent.socket)
    elif args.verb == "hold":
        Terminal([args.script], agent.socket, agent._path("pty.log")).serve()
    elif args.verb == "awake":
        if agent.awake():
            print(json.dumps({"decision": "block", "reason": WORD}))
    elif args.verb == "release":
        agent.release()
        print("released")
    elif args.verb == "status":
        print(json.dumps(agent.status()))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:  # the reader hung up: a follow ends with its connection
        sys.exit(0)
