#!/usr/bin/env python3
"""athena's program on a cloud worker's runner. athena copies this one file there over SSH and runs it; the worker's Claude runs
it too, as `athena report` and `athena msg`. Standard library only, and nothing from the rest of athena: it has to run alone.

It keeps three things in its folder (/var/lib/athena), each change under one lock, as several callers come at once (the link,
the session's prompt hook, the worker's own commands):

- the worker's terminal: one tmux session, `athena`, running Claude Code as it runs on a laptop. `ensure` starts it on the task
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
import shlex
import shutil
import subprocess
import sys
import time
import uuid

HOME = os.environ.get("ATHENA_AGENT_DIR", "/var/lib/athena")
SESSION = "athena"
REX_SOCKET = "/run/athena/rex.sock"  # this machine's own Rex server, which the human's Rex shows as a host
READER_QUIET = 150  # seconds without a read of the outbox after which the link counts as down: the watch alone reads once a minute
READY = ("auto mode on", "? for shortcuts", "bypass permissions on", "accept edits on", "plan mode on", "manual mode on")
FIRST_RUN = ("Choose the text style", "Press Enter to continue")  # a new VM's Claude shows these once, before any prompt
HEADER = "athena-worker:"  # starts the one line over a worker's task that is for this program
WAKE = "athena wake"  # a prompt that only brings the machine back; so does a worker's first one sent `again`, to a machine that knows it
LOOK_EVERY = 5
AWAKE_EVERY = 240  # under the five minutes after which an idle session's VM is paused
WORD = "Reply with the one word: ok"  # all the session's own model is ever asked
JOIN_EVERY = 300
_SENT = re.compile(r"athena send #(\d+)\n(.*)", re.S)
STATUSES = ("DONE", "DONE_WITH_CONCERNS", "IN_PROGRESS", "NEEDS_CONTEXT", "BLOCKED")
PASSING = ("DONE", "DONE_WITH_CONCERNS")
CLAUDE = "claude --permission-mode auto"


def _run(argv, input=None):
    """(exit code, what it printed) of a command; a missing one is exit 127."""
    if argv and argv[0] == "tmux":  # UTF-8 whatever the locale says: without it the screen is drawn in underscores
        argv = ["tmux", "-u", *argv[1:]]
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


class Agent:
    def __init__(self, home=HOME, run=_run, sleep=time.sleep, rex=None):
        """`rex`: whether the terminal is Rex's, and not tmux's; by default, when this machine has Rex."""
        self.home, self.run, self.sleep = home, run, sleep
        self.rex = bool(shutil.which("rex")) if rex is None else rex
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

    def _tmux(self, *argv, input=None):
        return self.run(["tmux", *argv], input)

    def _rex(self, *argv, input=None):
        return self.run(["rex", "-S", f"unix://{REX_SOCKET}", "--autostart=false", *argv], input)

    def _place(self):
        """The Rex session and block the worker's Claude is in: {session, block}, or None."""
        return self._read("terminal.json", {}).get("rex") if self.rex else None

    def has_terminal(self) -> bool:
        if self.rex:
            place = self._place()
            return bool(place) and self._rex("session", "inspect", place["session"], "--json")[0] == 0
        return self._tmux("has-session", "-t", SESSION)[0] == 0

    def screen(self) -> str:
        if self.rex:
            place = self._place()
            return self._rex("capture", "-s", place["session"], "-b", place["block"])[1] if place else ""
        return self._tmux("capture-pane", "-p", "-t", SESSION)[1]

    def _key(self, name):
        """`Enter` or `Down`."""
        if self.rex:
            place = self._place()
            self._rex("send-key", "-s", place["session"], "-b", place["block"], name.lower())
        else:
            self._tmux("send-keys", "-t", SESSION, name)

    def _open(self, cwd, label):
        """The terminal made, with start.sh in it. Returns its place in Rex, or None in tmux. Rex's server is started from here, so its
        terminals have the environment of the session whose hook this is."""
        script = self._path("start.sh")
        if self.rex:
            if self._rex("server", "status")[0] != 0:
                self.run(["sh", "-c", f"mkdir -p {os.path.dirname(REX_SOCKET)}; setsid nohup rex server run --listen unix://{REX_SOCKET} "
                          f"--restore=false --log-level warn >>{self._path('rex.log')} 2>&1 </dev/null &"])
                for _ in range(20):
                    if self._rex("server", "status")[0] == 0:
                        break
                    self.sleep(0.5)
            code, said = self._rex("new", label or "cloud worker", "-c", cwd, "--json", "--", script)
            try:
                made = json.loads(said)
                return {"session": made["session_id"], "block": made["initial_windows"][0]["block_ids"][0]}
            except (ValueError, KeyError, IndexError, TypeError):
                raise RuntimeError(f"Rex made no terminal: {said.strip()[-200:]}")
        self._tmux("new-session", "-d", "-s", SESSION, "-x", "200", "-y", "50", "-c", cwd, script)
        for option, value in (("status", "on"), ("status-left-length", "60"), ("status-right-length", "60"),
                              ("status-left", f" \u2601 {label or 'cloud worker'} "),
                              ("status-right", " ctrl-b d: back to athena "), ("mouse", "on"), ("history-limit", "50000")):
            self._tmux("set-option", "-t", SESSION, option, value)
        self._tmux("set-option", "-sa", "terminal-features", ",*:RGB:usstyle:strikethrough")  # every colour and underline as Claude sends it
        return None

    def _close(self):
        if self.rex:
            place = self._place()
            if place:
                self._rex("kill", place["session"])
        else:
            self._tmux("kill-session", "-t", SESSION)

    def at_prompt(self) -> bool:
        """Whether a paste now lands in Claude's input: Claude is what runs in the terminal (not the shell left when it exits:
        the start script keeps a mark for as long as its Claude runs, since tmux names the script, not Claude, as the pane's
        program), and the foot of its screen is its own status line, which a dialog replaces. Text higher up, such as a file
        on screen, is not looked at."""
        if not self.has_terminal() or not os.path.exists(self._path("claude.running")):
            return False
        foot = "\n".join([line for line in self.screen().splitlines() if line.strip()][-4:])
        return any(mark in foot for mark in READY)

    def _paste(self, text):
        if self.rex:
            place = self._place()
            self._rex("api", "call", "-s", place["session"], "block.event", "-", input=json.dumps(
                {"session_id": place["session"], "block_id": place["block"], "event": {"type": "paste", "payload": {"text": text}}}))
        else:
            self._tmux("load-buffer", "-b", "athena", "-", input=text)
            self._tmux("paste-buffer", "-p", "-d", "-b", "athena", "-t", SESSION)
        self.sleep(0.3)  # the paste lands before the key that submits it
        self._key("Enter")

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
        for _ in range(tries):
            seen = self.screen()
            if "rust this folder" in seen:
                self._key("Down")
                self._key("Enter")
            elif any(mark in seen for mark in FIRST_RUN):
                self._key("Enter")
            elif self.at_prompt():
                return True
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
                line = f"{claude} --resume {session} || {claude}"
            elif task_file:
                line = f'{claude} --session-id {session} "$(cat {shlex.quote(task_file)})"'
            else:
                line = f"{claude} --session-id {session}"
            with open(self._path("start.sh"), "w") as f:
                f.write(f"#!/bin/bash\n# written by athena's agent: the worker's Claude, as it runs on a laptop, in the environment of the\n"
                        f"# session whose hook started it (its proxy, certificates and git settings)\n"
                        f"cd {shlex.quote(cwd)}\nexport COLORTERM=truecolor LANG=${{LANG:-C.UTF-8}} ATHENA_TERMINAL=1"
                        f"{'' if self.rex else ' TERM=xterm-256color'}\n"  # Rex names its own
                        f"touch {self._path('claude.running')}\n{line}\nrm -f {self._path('claude.running')}\nexec bash -l\n")
            os.chmod(self._path("start.sh"), 0o755)
            with contextlib.suppress(OSError):  # a mark left by a pause: this start makes its own
                os.remove(self._path("claude.running"))
            label = label or state.get("label")
            place = self._open(cwd, label)
            self._write("terminal.json", {"started": time.time(), "cwd": cwd, "task_file": task_file, "label": label,
                                          "branch": branch or state.get("branch"), "claude_session": session,
                                          "model": model, "effort": effort, "rex": place})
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
                f.write(rest)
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
                self.expire()
                return False
            if time.time() - joined > JOIN_EVERY:  # a tailnet that dropped this machine: it is there by itself when the Mac is back
                joined = time.time()
                self._write("joined.json", {"at": joined})
                self.run(["athena-join"])
            if self.has_terminal():
                self.settle()
            else:
                self.ensure(**self._keys(worker, event_cwd=None))
            self.sleep(LOOK_EVERY)
        return True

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
        self._close()

    def release(self):
        """athena lets the machine go: `awake` sees this file, and the session goes idle."""
        with open(self._path("release"), "w") as f:
            f.write(str(time.time()))

    def status(self) -> dict:
        inbox = self._inbox()
        entries = self._entries()
        return {"terminal": self.has_terminal(), "in_cursor": inbox["cursor"], "waiting": len(inbox["waiting"]) + len(inbox["ahead"]),
                "out_last": entries[-1]["seq"] if entries else 0, "released": os.path.exists(self._path("release")),
                "now": time.time(), "runner": self.ident()}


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
