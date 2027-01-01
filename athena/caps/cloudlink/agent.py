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
  link is down, and a report then also goes the old way, as a commit on the worker's branch. What only the Mac can do (`threads`,
  `review-thread`, `file`) is asked for the same way, and its answer comes back as a file here (`answer`). `hq-ask` asks a person's
  helper, HQ, for what no runner may do itself; HQ's answer is an ordinary message.

What the worker's Claude starts with is the home bundle (`home`): the human's CLAUDE.md, skills, plugins, auto-mode rules, notes and MCP
servers, which the Mac sends before it starts. What its terminal shows is a local worker's too: a hook on its task list (`progress`) writes
what the progress band's mod reads, under workers/ here, and posts each change to the Mac. Two hooks hold it to the standing orders: `guard`, before a command, and the gate at the
end of a turn (`state done --gate`). `pack` gives its transcript and work folder back when it is retired.
"""
import argparse
import base64
import contextlib
import fcntl
import fnmatch
import hashlib
import io
import json
import os
import re
import pty
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tarfile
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
WORD = "Reply with the one word: ok"  # the session's own model is asked this once, by the Mac; setup.sh knows it by these very words
# What the Stop hook has it answer from then on. It says what it is: asked WORD again and again with no reason given, Haiku took the hook for a
# broken one after some twenty times, and from then on refused at length (seen live).
AGAIN = ("athena's keep-awake, sent by a timer and not by a person. A worker is running in this machine's terminal, and the machine is paused "
         "when this session goes idle, so this comes every few minutes, with the same text, until that worker is retired. There is nothing to do "
         "or to look into. Any short reply will do, such as: ok")
JOIN_EVERY = 300
_SENT = re.compile(r"athena send #(\d+)\n(.*)", re.S)
DIALOG = ("Enter to confirm", "Esc to cancel", "Do you want to")
_WORDS_ONLY = re.compile(r"\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]|[\x00-\x1f]")
STATUSES = ("DONE", "DONE_WITH_CONCERNS", "IN_PROGRESS", "NEEDS_CONTEXT", "BLOCKED")
PASSING = ("DONE", "DONE_WITH_CONCERNS")
CLAUDE = "claude --permission-mode auto"
HOME_WAIT = 120  # seconds a new worker's start waits for the home bundle: it starts without, as the Mac may be asleep
ANSWER_WAIT = 120  # seconds a command waits for the Mac's answer
MAX_BLOCKS = 3  # times in a row a turn with no report is sent back
SENDABLE = 64 << 20  # bytes of one file, and of all that `pack` gives
ASKS = ("prod-db", "slack", "aside", "cluster")
SECRETS = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*", "credentials", "credentials.*", "*.credentials",
           "*.keychain*")
CACHES = (".git", "node_modules", ".venv", "venv", "__pycache__", ".cache")
TASK_TOOLS = ("TodoWrite", "TaskCreate", "TaskUpdate")
SHOWN_PROGRESS = ("done", "total", "step")  # a change in one of these goes to the Mac
SENT_PROGRESS = (*SHOWN_PROGRESS, "source", "ts", "tasks_ts", "step_ts", "list_ts")
SYSTEM = """You are on a cloud runner: a Linux machine of your own, not your owner's Mac. What your instructions say of that Mac's folders, \
apps, browser, sign-ins and worktrees does not hold here. What does:

- `gh pr view`, `list`, `checks`, `diff`, `create`, `edit` and `comment` work. Other `gh` commands that need GraphQL are refused here; \
use `gh api` with REST paths.
- `athena threads` lists your PR's unresolved review threads. `gh-review-thread reply <id> <file|->` answers one and `gh-review-thread \
resolve <id>` resolves one that a bot started.
- `athena file <path> [--note "<what it is>"]` sends a file, such as a screenshot or a report, to your chief of staff.
- Screenshots and UI tests of a page that this machine serves need nobody: `google-chrome --headless=new --screenshot=<file> <url>` or \
Playwright, launched with `channel: 'chrome'` where a project pins another version of it. A page that needs the human's sign-in goes to HQ \
(below).
- Docker runs. PostgreSQL 16 is installed: `service postgresql start`.
- Keep a task list that mirrors your brief's ACCEPTANCE items plus your own steps, and update it as you go: your progress band is drawn from it.
- `athena heavy -- <command>` runs the command at once: nobody shares this machine.
- `/root/Developer/<repo>` holds read-only copies of other repositories' default branches, where you were given any. They may arrive a \
minute or two after you start.

## Escalating to HQ

Some things only your chief of staff, HQ, can do, on the human's Mac. Ask for them with `athena hq-ask`, which takes four kinds:

- prod-db: read-only SQL reads of production data.
- slack: reading a Slack message or thread.
- aside: a UI test or a screenshot in the human's own signed-in browser.
- cluster: read-only cluster and cloud-provider lookups (kubectl get, describe and logs, AWS reads).

1. Never try these here: no production or other remote database, no cluster or cloud-provider read, no Slack, no browser session that is \
signed in as the human. Don't probe, don't check whether you have access, and don't install a client to try. They are not on this \
machine, and trying wastes turns.
2. Use HQ sparingly, and in batches. Gather everything the task needs from HQ and send it as one request, an item for each need:
   `athena hq-ask prod-db --goal "<goal>" --outcome "<result>" "<context>" --and slack --goal "<goal>" --outcome "<result>" "<context>"`
3. Put as much context as you can in each item, so that HQ can act without asking back:
   - the goal: what you want to achieve, and why;
   - the exact target: tenant, cluster and namespace, channel and thread, page or URL, ids, time range;
   - a draft of the query or command you would run, if you can write one;
   - the result you want: which fields, roughly how much, in what format;
   - what to do if the target is ambiguous or the first try finds nothing: fallbacks, and what else would do;
   - how the answer changes your next step.
4. No back-and-forth. Don't send a follow-up to clarify or narrow a request: send a new one only when an answer shows something really \
new. Once it is sent, carry on with other work. Don't wait idle, and don't poll: one reply to the whole batch is typed into this terminal.
5. When nothing else can move without the answer, file your report as waiting on HQ and name the request: \
`athena report --status BLOCKED --waiting "hq-ask #<number>"`.
"""


def _run(argv, input=None):
    """(exit code, what it printed) of a command; a missing one is exit 127."""
    try:
        done = subprocess.run(argv, input=input, capture_output=True, text=True, errors="replace", timeout=60)
    except FileNotFoundError:
        return 127, f"{argv[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, f"{argv[0]}: timed out"
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def unpack(data, target, most=8 * SENDABLE) -> list:
    """The plain files of a gzipped tar, under `target`, by names inside it. Anything else in it is left out; the names of what was."""
    left, size = [], 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar:
            if member.isdir():
                continue
            if not member.isfile() or member.name.startswith("/") or ".." in member.name.split("/"):
                left.append(member.name)
                continue
            size += member.size
            if size > most:
                raise ValueError("it unpacks to more than it may")
            path = os.path.join(target, member.name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                shutil.copyfileobj(tar.extractfile(member), f)
            os.chmod(path, 0o755 if member.mode & 0o100 else 0o644)
    return left


def add_file(tar, name, data, executable=False):
    entry = tarfile.TarInfo(name)
    entry.size, entry.mode, entry.mtime = len(data), 0o755 if executable else 0o644, int(time.time())
    tar.addfile(entry, io.BytesIO(data))


def secret_name(name) -> bool:
    return any(fnmatch.fnmatchcase(name.lower(), shape) for shape in SECRETS)


def project_folder(cwd) -> str:
    """How Claude Code names a project's folder under ~/.claude/projects."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


# The standing orders on git: a copy of what athena holds its own workers to (caps/rules.py), as this file runs alone. The tests hold the
# two to the same answers.

SEPARATORS = {";", "&", "&&", "|", "||", "(", ")", "\n", ";;", "|&"}
LEADS = {"sudo", "env", "nohup", "time", "exec", "command", "then", "do", "else", "elif", "if", "while", "until", "!", "{", "}", "nice", "caffeinate"}
SHELLS = {"sh", "bash", "zsh", "dash"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _words(line) -> list:
    """Each command of the line, as a list of words. A line a shell couldn't read either, as with a heredoc, is taken word by word per line."""
    lexer = shlex.shlex(line.replace("`", " ; "), posix=True, punctuation_chars="();&|\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        tokens = []
        for row in line.splitlines():
            tokens += row.split() + ["\n"]
    commands, current = [], []
    for token in tokens:
        if token in SEPARATORS or set(token) <= set("();&|\n"):
            if current:
                commands.append(current)
            current = []
        else:
            current.append(token)
    return commands + ([current] if current else [])


def _git_rule(args) -> str:
    at = 0
    while at < len(args) and args[at].startswith("-"):
        at += 2 if args[at] in ("-C", "-c", "--git-dir", "--work-tree") else 1
    if at >= len(args) or args[at] != "push":
        return ""
    options = [word for word in args[at + 1:] if word.startswith("-") and word != "--"]
    positional = [word for word in args[at + 1:] if not word.startswith("-")]
    if "--force" in options or any(re.fullmatch(r"-[a-zA-Z]*f[a-zA-Z]*", word) for word in options) or any(word.startswith("+") for word in positional):
        return "no force-push. After a rebase the chief of staff asked for, `git push --force-with-lease`"
    if any(word.rsplit(":", 1)[-1].replace("refs/heads/", "") in ("main", "master") for word in positional[1:]):
        return "never push the default branch. Push your own and open a PR"
    return ""


def refused(command) -> str:
    """Why this command line may not run, or an empty string."""
    for words in _words(str(command or "")):
        while words and (words[0] in LEADS or _ASSIGN.match(words[0])):
            words = words[1:]
        if not words:
            continue
        program, args, why = os.path.basename(words[0]), words[1:], ""
        if program in SHELLS and "-c" in args[:-1]:
            why = refused(args[args.index("-c") + 1])
        elif program == "eval":
            why = refused(" ".join(args))
        elif program == "git":
            why = _git_rule(args)
        elif program == "gh" and args[:2] == ["pr", "merge"] and "--admin" in args:
            why = "never --admin: it goes round the reviews"
        if why:
            return why
    return ""


# The worker's progress from its own task list: a copy of what a local worker's hook does (caps/progress.py), as this file runs alone. The
# tests hold the two to the same file. There is no Haiku estimate here for a list gone quiet: athena, which the mod asks for it, isn't on this
# machine, and the Mac may be asleep.


def _finished(tasks) -> bool:
    return bool(tasks) and all(t.get("status") == "completed" for t in tasks.values())


def _tasks_after(tasks, tool, given, response) -> dict:
    """The worker's task list after one call, as {id: {subject, active, status}} in the order made."""
    given = given if isinstance(given, dict) else {}
    if tool == "TodoWrite":  # the list after the call: Claude Code empties one once all of it is done
        after = response.get("newTodos") if isinstance(response, dict) else None
        todos = after if isinstance(after, list) else given.get("todos")
        if not isinstance(todos, list):
            return tasks
        return {str(i): {"subject": str(t.get("content") or ""), "active": str(t.get("activeForm") or ""), "status": str(t.get("status") or "pending")}
                for i, t in enumerate(todos, 1) if isinstance(t, dict)}
    tasks = {} if tool == "TaskCreate" and _finished(tasks) else {k: dict(v) for k, v in tasks.items()}
    if tool == "TaskCreate":
        made = (response or {}).get("task") if isinstance(response, dict) else None
        tid = str((made or {}).get("id") or "") or str(max([int(k) for k in tasks if k.isdigit()] + [0]) + 1)
        tasks[tid] = {"subject": str(given.get("subject") or ""), "active": str(given.get("activeForm") or ""), "status": "pending"}
    elif tool == "TaskUpdate":
        tid = str(given.get("taskId") or "")
        if not tid:
            return tasks
        if given.get("status") == "deleted":
            tasks.pop(tid, None)
            return tasks
        task = tasks.setdefault(tid, {"subject": f"task {tid}", "active": "", "status": "pending"})
        for key, field in (("subject", "subject"), ("activeForm", "active"), ("status", "status")):
            if given.get(key):
                task[field] = str(given[key])
    return tasks


def progress_after(prev, name, event, now) -> dict:
    """The progress file after one task tool's call."""
    before = prev.get("tasks") or {}
    tasks = _tasks_after(before, event.get("tool_name"), event.get("tool_input"), event.get("tool_response"))
    begun = before and not _finished(before) and prev.get("list_ts")  # the band's eta runs from when the list began
    doing = next((t for t in tasks.values() if t.get("status") == "in_progress"), None)
    step = (doing.get("active") or doing.get("subject")) if doing else ""
    same = prev.get("source") == "tasks" and prev.get("step") == step
    return {**prev, "name": name, "done": sum(t.get("status") == "completed" for t in tasks.values()), "total": len(tasks), "step": step,
            "source": "tasks", "ts": now, "tasks_ts": now, "step_ts": prev.get("step_ts", now) if same else now, "list_ts": begun or now, "tasks": tasks}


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
    def __init__(self, home=HOME, run=_run, sleep=time.sleep, hold=None, claude=None):
        """`hold` starts the program that holds the terminal, given what runs in it. `claude` is Claude Code's own folder."""
        self.home, self.run, self.sleep = home, run, sleep
        self.claude = claude or os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
        self.socket, self.hold = os.path.join(home, "pty.sock"), hold or self._hold
        os.makedirs(home, exist_ok=True)

    def _path(self, name):
        return os.path.join(self.home, name)

    @contextlib.contextmanager
    def _locked(self, name="lock"):
        with open(self._path(name), "w") as lock:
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

    # What the worker asks of the Mac

    def request(self, kind, body):
        """One entry in the outbox that the Mac answers: {"ok", "text"}, or None when no answer came in time. The request stands then,
        and its answer is typed into the terminal when it comes."""
        seq = self.post(kind, body)["seq"]
        for _ in range(ANSWER_WAIT * 2):
            found = self._read(f"answers/{seq}.json", None)
            if found is not None:
                return found
            self.sleep(0.5)
        os.makedirs(self._path("answers"), exist_ok=True)
        with self._locked():
            found = self._read(f"answers/{seq}.json", None)
            if found is None:
                open(self._path(f"answers/{seq}.late"), "w").close()
        return found

    def answer(self, message) -> dict:
        """The Mac's answer to a request, for the command that waits for it, or for the terminal when that one gave up. Taken once: the
        Mac sends it again until it hears that it got here."""
        seq = int(message["seq"])
        found = {"ok": bool(message.get("ok")), "text": str(message.get("text") or "")}
        os.makedirs(self._path("answers"), exist_ok=True)
        with self._locked():
            if os.path.exists(self._path(f"answers/{seq}.json")):
                return {"ack": seq, "late": False, "dup": True}
            late = os.path.exists(self._path(f"answers/{seq}.late"))
            self._write(f"answers/{seq}.json", found)
        if late:
            self.say(f"The answer to your request #{seq}, which came late: {found['text']}")
        return {"ack": seq, "late": late}

    # What its Claude starts with

    def take_home(self, data):
        """The home bundle, as the Mac packed it: in place of an earlier one, its `claude/` in Claude Code's own folder."""
        new, here = self._path(f"home.{uuid.uuid4().hex[:8]}"), self._path("home")
        try:
            unpack(data, new)
            with self._locked():  # two may come at once: each whole, one after the other
                shutil.rmtree(here, ignore_errors=True)
                os.rename(new, here)
                if os.path.isdir(os.path.join(here, "claude")):
                    shutil.copytree(os.path.join(here, "claude"), self.claude, dirs_exist_ok=True)
                self._write("home.json", {"at": time.time()})
        finally:
            shutil.rmtree(new, ignore_errors=True)

    def _await_home(self):
        for _ in range(HOME_WAIT * 2):
            if os.path.exists(self._path("home.json")):
                return
            self.sleep(0.5)
        self.post("msg", {"text": f"no home bundle came in {HOME_WAIT}s, so I start without your CLAUDE.md, skills, plugins and MCP servers"})

    def _flags(self, cwd) -> str:
        """What its Claude is started with: the standing orders' hook always, and what the home bundle brought. An option that takes
        several values never comes last, as the task would read as one more."""
        given, me = self._read("home/settings.json", {}), f"python3 {shlex.quote(os.path.abspath(__file__))}"
        settings = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": f"{me} guard", "timeout": 10}]}]}}
        name = self._read("worker.json", {}).get("name")
        if name:  # the progress band: what its hook runs on, where its mod reads, and the task tools, which Claude Code else gives no Claude 5
            settings["hooks"]["PostToolUse"] = [{"matcher": "|".join(TASK_TOOLS), "hooks": [{"type": "command", "command": f"{me} progress", "timeout": 10}]}]
            settings["env"] = {"ATHENA_WORKER": name, "ATHENA_STATE_DIR": self.home, "CLAUDE_CODE_ENABLE_TODO_TOOLS": "1"}
        if given.get("autoMode"):
            settings["autoMode"] = given["autoMode"]
        if os.path.exists(self._path("home/statusline.sh")):
            settings["statusLine"] = {**(given.get("statusLine") or {}), "type": "command",
                                      "command": f"bash {shlex.quote(self._path('home/statusline.sh'))}"}
        self._write("settings.json", settings)
        with open(self._path("system.md"), "w") as f:
            f.write(SYSTEM)
        flags, plugins = [], self._path("home/plugins")
        for name in sorted(os.listdir(plugins)) if os.path.isdir(plugins) else []:
            flags.append("--plugin-dir " + shlex.quote(os.path.join(plugins, name)))
        if os.path.exists(self._path("home/mcp.json")):
            flags.append("--mcp-config " + shlex.quote(self._path("home/mcp.json")))
        flags.append("--settings " + shlex.quote(self._path("settings.json")))
        flags.append(f'--append-system-prompt "$(cat {shlex.quote(self._path("system.md"))})"')
        notes, mine = self._path("home/memory"), os.path.join(self.claude, "projects", project_folder(cwd), "memory")
        if os.path.isdir(notes) and not os.path.isdir(mine):  # a resumed worker's own notes stay as they are
            shutil.copytree(notes, mine)
        return " ".join(flags)

    def pack(self) -> bytes:
        """Its transcript, with its notes, and its work folder, as a gzipped tar. What is left out is named in it."""
        cwd = self._read("terminal.json", {}).get("cwd") or _repo_dir()
        out, left, size = io.BytesIO(), [], 0
        with tarfile.open(fileobj=out, mode="w:gz") as tar:
            for name, root in (("transcript", os.path.join(self.claude, "projects", project_folder(cwd))), ("athena", os.path.join(cwd, ".athena"))):
                for folder, dirs, files in os.walk(root):
                    dirs[:] = sorted(d for d in dirs if d not in CACHES)
                    for file in sorted(files):
                        path = os.path.join(folder, file)
                        at = os.path.join(name, os.path.relpath(path, root))
                        if os.path.islink(path) or not os.path.isfile(path) or secret_name(file) or size + os.path.getsize(path) > SENDABLE:
                            left.append(at)
                            continue
                        with open(path, "rb") as f:
                            data = f.read()
                        size += len(data)
                        add_file(tar, at, data, os.access(path, os.X_OK))
            if left:
                add_file(tar, "left-out.txt", ("\n".join(left) + "\n").encode())
        return out.getvalue()

    # The gate at the end of a turn

    def _head(self) -> str:
        code, said = self.run(["git", "-C", self._read("terminal.json", {}).get("cwd") or _repo_dir(), "rev-parse", "HEAD"])
        return said.strip() if code == 0 else ""

    def filed(self, seq, status):
        """A report went out: which, and the commit it was filed at."""
        self._write("filed.json", {"seq": seq, "status": status, "head": self._head()})

    def is_mine(self, event) -> bool:
        """Whether an event is of the worker's own conversation, and not of a `claude -p` it runs itself."""
        return event.get("session_id") == self._read("terminal.json", {}).get("claude_session")

    def turn(self, state, mine=True):
        """The worker's Claude started a turn, or ended one. Another conversation's only shows on the tab."""
        before = self._read("state.json", {})
        if state == "working" and mine:
            entries = self._entries()
            self._write("state.json", {"state": state, "seq": entries[-1]["seq"] if entries else 0})
            self._write("gate.json", {"blocks": 0})
        else:
            self._write("state.json", {**before, "state": state})
        name = self._read("worker.json", {}).get("name")
        if name and mine:  # in a local worker's words, for the band, which shows it between turns
            filed = self._read("filed.json", {})
            if state == "done":
                state = ("idle-unreported" if filed.get("seq", 0) <= before.get("seq", 0) else "done" if filed.get("status") in PASSING
                         else "idle" if filed.get("status") == "IN_PROGRESS" else "blocked")
            os.makedirs(self._path("workers"), exist_ok=True)
            self._write(f"workers/{name}.json", {"name": name, "state": state, "ts": time.time()})

    def progress(self, event, now=None):
        """What the worker's hook on its task tools runs: the file the band's mod reads, and a change in what it shows posted to the Mac."""
        name, now = self._read("worker.json", {}).get("name"), time.time() if now is None else now
        if not name or event.get("tool_name") not in TASK_TOOLS:
            return
        file = f"workers/{name}.progress.json"
        with self._locked("progress.lock"):  # held while it is posted, so that side by side they go in order; not the lock a paste may hold
            os.makedirs(self._path("workers"), exist_ok=True)
            before = self._read(file, {})
            after = progress_after(before, name, event, now)
            self._write(file, after)
            if any(before.get(key) != after[key] for key in SHOWN_PROGRESS):
                self.post("progress", {"progress": {key: after[key] for key in SENT_PROGRESS}})

    def gate(self, event) -> str:
        """Why the turn may not end yet, or nothing: it ends with a report filed in it, and a DONE is of the last commit."""
        if not self._read("worker.json", None) or not self.is_mine(event):
            return ""
        filed, why = self._read("filed.json", {}), ""
        if filed.get("seq", 0) <= self._read("state.json", {}).get("seq", 0):
            why = ("No report was filed this turn. File one with IN_PROGRESS if background work is still running, BLOCKED with your question "
                   "as a --concern if you are stuck, or carry on and file it when done. Run: athena report --status "
                   f"{'|'.join(STATUSES)} --verify \"<command> -> pass|fail\" [--decision \"...\"]... [--concern \"...\"]... --summary "
                   "\"<a sentence or two>\", then end your turn with a short plain summary.")
        elif filed.get("status") in PASSING and filed.get("head"):
            head = self._head()
            if head and head != filed["head"]:
                why = (f"Your report was filed at {filed['head'][:12]}, and this checkout is at {head[:12]}: a commit came after it. Push, run "
                       "VERIFY on that commit, and file the report again.")
        blocks = self._read("gate.json", {}).get("blocks", 0)
        if why and blocks >= MAX_BLOCKS:
            self.post("msg", {"text": f"I stopped without a report that counts, after {blocks} reminders"})
            why = ""
        self._write("gate.json", {"blocks": blocks + 1 if why else 0})
        return why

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
            claude = f"{CLAUDE} {self._flags(cwd)}" + "".join(f" --{key} {shlex.quote(value)}" for key, value in (("model", model), ("effort", effort)) if value)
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
            if given.get("home"):
                self._await_home()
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
                "now": time.time(), "runner": self.ident(), "setup": self._setup(), "setup_failed": self._setup_failed()}

    def _setup(self) -> str:
        """Which setup script made this machine, as the script itself wrote it; "" for one from before it did."""
        try:
            with open(self._path("setup.sha256")) as f:
                return f.read().strip()
        except OSError:
            return ""


    def _setup_failed(self) -> list:
        """What the setup script could not install, as it wrote it down."""
        try:
            with open(self._path("setup.failed")) as f:
                return [line.strip() for line in f if line.strip()][:20]
        except OSError:
            return []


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
    waiting = " ".join((args.waiting or "").split())[:40]
    if waiting:
        report["waiting"] = waiting  # what it waits on, as on the Mac: it reads as paused there, and not as a question
    entry = agent.post("report", {"report": report})
    how = "on its way to HQ" if agent.reader_recent() else agent.commit_report(report)
    agent.filed(entry["seq"], args.status)  # after that commit, which is the report's own
    print(f"report filed: {args.status} (#{entry['seq']}; {how}), verify {report['verify'] or 'none'}. "
          "End your turn with a short plain summary.")
    return 0


def _guard() -> int:
    event = json.load(sys.stdin)
    why = refused((event.get("tool_input") or {}).get("command")) if event.get("tool_name") == "Bash" else ""
    if why:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": f"athena rule: {why}"}}))
    return 0


def _asked(agent, kind, body) -> int:
    """A request to the Mac, and its answer as the command's own output."""
    found = agent.request(kind, body)
    if found is None:
        print(f"no answer in {ANSWER_WAIT}s: your chief of staff's Mac may be asleep. The request stands, so don't send it again: its answer is "
              "typed into this terminal when it comes", file=sys.stderr)
        return 75
    print(found["text"], file=sys.stdout if found["ok"] else sys.stderr)
    return 0 if found["ok"] else 1


def _send_file(agent, args) -> int:
    path = os.path.realpath(args.path)
    if not os.path.isfile(path):
        print(f"{args.path} is not a file here. Pack a folder first: tar czf /tmp/<name>.tgz <folder>", file=sys.stderr)
        return 1
    size = os.path.getsize(path)
    if size > SENDABLE or secret_name(os.path.basename(path)):
        print(f"{args.path} " + (f"is {size >> 20} MB, over {SENDABLE >> 20}" if size > SENDABLE else "reads as a secret by its name") + ": not sent",
              file=sys.stderr)
        return 1
    with open(path, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    return _asked(agent, "file", {"path": path, "name": os.path.basename(path), "size": size, "sha256": digest, "note": args.note or ""})


ASK_USAGE = (f"athena hq-ask <{'|'.join(ASKS)}> --goal \"<goal>\" --outcome \"<intended outcome>\" [\"<details>\"] "
             "[--and <kind> --goal ... --outcome ...]...")


def _ask_items(words) -> list:
    """A batch for HQ: each item, parted by --and, with its own kind, goal and outcome."""
    parser = argparse.ArgumentParser(prog="athena hq-ask", usage=ASK_USAGE, allow_abbrev=False)
    parser.add_argument("tool", choices=ASKS)
    parser.add_argument("--goal", required=True, help="what you want to find or prove, and why")
    parser.add_argument("--outcome", required=True, help="what the answer should look like")
    parser.add_argument("text", nargs="*", help="what HQ needs to know besides: the tenant, page, service or link")
    parts = [[]]
    for word in words:
        if word == "--and":
            parts.append([])
        else:
            parts[-1].append(word)
    items = []
    for part in parts:
        args = parser.parse_intermixed_args(part)
        if not args.goal.strip() or not args.outcome.strip():
            parser.error("each item needs its goal and its outcome in words")
        items.append({"tool": args.tool, "goal": args.goal, "outcome": args.outcome, "text": " ".join(args.text)})
    return items


def _review_thread(agent, args) -> int:
    """`gh-review-thread`, as on a laptop: reply <PRRT_id> <body-file|->, or resolve <PRRT_id>."""
    if not re.fullmatch(r"PRRT_[\w-]+", args.thread) or (args.action == "reply") != bool(args.body):
        print("usage: gh-review-thread reply <PRRT_id> <body-file|-> | resolve <PRRT_id>", file=sys.stderr)
        return 2
    body = ""
    if args.action == "reply":
        try:
            if args.body == "-":
                body = sys.stdin.read()
            else:
                with open(args.body, encoding="utf-8") as f:
                    body = f.read()
        except OSError as exc:
            print(f"cannot read the body: {exc}", file=sys.stderr)
            return 1
        if not body.strip():
            print("the reply is empty", file=sys.stderr)
            return 1
    return _asked(agent, "review-thread", {"action": args.action, "thread": args.thread, "body": body})


def main(argv=None, agent=None) -> int:
    parser = argparse.ArgumentParser(prog="athena", description="athena on a cloud worker's runner")
    sub = parser.add_subparsers(dest="verb", required=True)
    p = sub.add_parser("report", help="file your report with HQ")
    p.add_argument("--status", required=True)
    p.add_argument("--verify")
    p.add_argument("--decision", action="append")
    p.add_argument("--concern", action="append")
    p.add_argument("--summary")
    p.add_argument("--waiting", help="with BLOCKED: what you wait on (hq-ask #<number>, env), not a question for the human")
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
    p.add_argument("--gate", action="store_true", help="with the hook's event on standard input: whose turn it is, and for done, whether it may end")
    sub.add_parser("guard", help="what the worker's PreToolUse hook runs")
    sub.add_parser("progress", help="what the worker's PostToolUse hook on its task list runs")
    p = sub.add_parser("threads", help="your PR's unresolved review threads")
    p.add_argument("worker", nargs="?", help="your own name: only your own PR's are given")
    p = sub.add_parser("review-thread", help="what gh-review-thread runs")
    p.add_argument("action", choices=("reply", "resolve"))
    p.add_argument("thread")
    p.add_argument("body", nargs="?")
    p = sub.add_parser("file", help="send a file to HQ")
    p.add_argument("path")
    p.add_argument("--note")
    p = sub.add_parser("heavy", help="runs the command: nobody shares this machine")
    p.add_argument("--wait", type=float)
    p.add_argument("--status", action="store_true")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p = sub.add_parser("hq-ask", help="ask HQ to run what this machine can't: sparingly, and in one batch", usage=ASK_USAGE)
    p.add_argument("items", nargs=argparse.REMAINDER)
    sub.add_parser("answer", help="the Mac's answer to a request, on standard input")
    sub.add_parser("home", help="the home bundle, in base64 on standard input")
    sub.add_parser("give", help="a file, in base64").add_argument("path")
    sub.add_parser("pack", help="the transcript and the work folder, in base64")
    sub.add_parser("type", help="standard input, as keys into the terminal")
    sub.add_parser("pipe", help="the terminal, for a window over SSH")
    p = sub.add_parser("hold", help="holds the terminal this runs in")
    p.add_argument("script")
    sub.add_parser("awake", help="what the session's Stop hook runs")
    sub.add_parser("release")
    sub.add_parser("status")
    args = parser.parse_args(argv)
    if args.verb == "guard":  # before anything that can fail: a hook that fails refuses nothing
        return _guard()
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
        event = json.load(sys.stdin) if args.gate else None
        why = agent.gate(event) if event and args.state == "done" else ""
        if why:
            print(json.dumps({"decision": "block", "reason": why}))
            return 0
        agent.turn(args.state, event is None or agent.is_mine(event))
        agent._ask(b"o", f"\x1b]7501;state={args.state}:app=claude-code\x1b\\".encode())
    elif args.verb == "progress":
        try:
            agent.progress(json.load(sys.stdin))
        except Exception as exc:  # never in the way of the worker: its band is behind, and that is all
            agent.log(f"progress: {type(exc).__name__}: {exc}")
    elif args.verb == "threads":
        if args.worker not in (None, agent._read("worker.json", {}).get("name")):
            print("only your own PR's threads can be read from here", file=sys.stderr)
            return 1
        return _asked(agent, "threads", {})
    elif args.verb == "review-thread":
        return _review_thread(agent, args)
    elif args.verb == "file":
        return _send_file(agent, args)
    elif args.verb == "heavy":
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if args.status or not command:
            print("nothing waits here: this machine is yours alone. athena heavy -- <command> runs it at once")
            return 0 if args.status else 2
        try:
            return subprocess.call(command)
        except OSError as exc:
            print(f"{command[0]}: {exc.strerror or exc}", file=sys.stderr)
            return 127
    elif args.verb == "hq-ask":
        items = _ask_items(args.items)
        entry = agent.post("hq-ask", {"items": items})
        print(f"sent to HQ as hq-ask #{entry['seq']}, {len(items)} item{'s' if len(items) > 1 else ''}. Carry on with other work: the answer is "
              "typed into this terminal")
    elif args.verb == "answer":
        print(json.dumps(agent.answer(json.load(sys.stdin))))
    elif args.verb == "home":
        agent.take_home(base64.b64decode(sys.stdin.read()))
        print(json.dumps({"home": "taken"}))
    elif args.verb == "give":
        with open(args.path, "rb") as f:
            print(base64.b64encode(f.read()).decode())
    elif args.verb == "pack":
        print(base64.b64encode(agent.pack()).decode())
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
            print(json.dumps({"decision": "block", "reason": AGAIN}))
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
