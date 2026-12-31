"""A cloud session's events, read from the Mac: what was said to it, what it said, its tool calls and their output.

Claude Code can't attach a terminal to a running cloud session, and documents no command that reads one. It has a tool that does, for
Claude's own use. `Reader` runs a headless `claude -p` with a small mod (cloud/events-mod) that calls that tool and drops the prompt,
so a read costs no model call, and the sign-in stays Claude Code's: athena never sees it. A page is text, one block per event, with
the ids of its first and last event; `after` a stored id gives only what is newer.
"""
import json
import os
import re
import select
import shlex
import shutil
import subprocess
import tempfile
import time

from athena.kernel import config, store

MOD = store.ROOT / "cloud" / "events-mod"
ASK_TIMEOUT = 30
PAGE = 100  # the most events one read may ask for
_HEAD = re.compile(r"^\[(?P<what>.+?)(?: (?P<at>\d{4}-\d\d-\d\d \d\d:\d\d) UTC(?:, start only)?)?\]$")
_FOOT = re.compile(r"^\[(?P<none>no )?more pages · first (?P<first>\S+) · last (?P<last>\S+)\]$")
_KINDS = (("message to Claude", "told"), ("Claude calls ", "call"), ("tool output", "output"), ("tool error", "error"),
          ("turn ended", "end"), ("Claude", "said"))


class EventsError(Exception):
    pass


def parse(page) -> dict:
    """{events: [{kind, what, at, text}], first, last, more}. An event's own lines are indented two spaces, so a line of its that
    looks like a header is never taken for one."""
    out = {"events": [], "first": None, "last": None, "more": False}
    for line in (page or "").splitlines():
        foot, head = _FOOT.match(line), _HEAD.match(line)
        if foot:
            out.update(first=foot["first"], last=foot["last"], more=not foot["none"])
        elif head and line != "[no messages on this page]":
            what = head["what"]
            kind = next((kind for start, kind in _KINDS if what.startswith(start)), "other")
            out["events"].append({"kind": kind, "what": what, "at": head["at"], "text": []})
        elif out["events"] and (line.startswith("  ") or not line):
            out["events"][-1]["text"].append(line[2:])
    for event in out["events"]:
        event["text"] = "\n".join(event["text"]).strip("\n")
    return out


class Reader:
    """One session's reader. Its `claude` starts with the first read and stays for the next, until `close`."""
    def __init__(self, session):
        self.session, self.proc, self.place, self.rest = session, None, None, b""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _start(self):
        self.place = tempfile.mkdtemp(prefix="athena-events-")
        env = {k: v for k, v in os.environ.items() if k not in ("ATHENA_WORKER", "ATHENA_ROLE", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}
        env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "false"  # none of the human's own servers is started for it
        argv = [*shlex.split(str(config.rex("claude"))), "-p", "--plugin-dir", str(MOD), "--setting-sources", "",
                "--no-session-persistence", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
        try:
            self.proc = subprocess.Popen(argv, cwd=self.place, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL)
        except OSError as exc:
            self.close()
            raise EventsError(f"`claude -p` did not run: {exc}")

    def close(self):
        proc, self.proc, self.rest = self.proc, None, b""
        if proc:
            try:
                proc.stdin.close()
                proc.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()
                proc.wait()
            proc.stdout.close()
        if self.place:
            shutil.rmtree(self.place, ignore_errors=True)
            self.place = None

    def _answer(self, deadline) -> str:
        """The `result` line that ends this request."""
        fd = self.proc.stdout.fileno()
        while True:
            while b"\n" in self.rest:
                line, self.rest = self.rest.split(b"\n", 1)
                try:
                    said = json.loads(line)
                except ValueError:
                    continue
                if isinstance(said, dict) and said.get("type") == "result":
                    return str(said.get("result") or "")
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                raise EventsError(f"no answer in {ASK_TIMEOUT}s")
            chunk = os.read(fd, 65536)
            if not chunk:
                raise EventsError("`claude -p` ended without an answer: is Claude Code signed in with claude.ai?")
            self.rest += chunk

    def page(self, after=None, before=None, limit=PAGE) -> dict:
        """One page, parsed: the newest events, or those just after or just before an event's id."""
        ask = {"session_id": self.session, "limit": limit, **({"after_id": after} if after else {}), **({"before_id": before} if before else {})}
        try:
            if not self.proc or self.proc.poll() is not None:
                self.close()
                self._start()
            out = os.path.join(self.place, "page")
            told = {"type": "user", "message": {"role": "user", "content": json.dumps({"ask": ask, "out": out})}}
            self.proc.stdin.write((json.dumps(told) + "\n").encode())
            self.proc.stdin.flush()
            answer = self._answer(time.monotonic() + ASK_TIMEOUT)
            if not re.search(r"(^|: )ok$", answer):
                raise EventsError(answer.partition("error: ")[2] or answer or "no answer")
            with open(out, encoding="utf-8", errors="replace") as f:
                return parse(f.read())
        except (EventsError, OSError) as exc:
            self.close()  # the next read starts afresh, and never takes this one's late answer for its own
            raise exc if isinstance(exc, EventsError) else EventsError(str(exc))


def newest(session, pages=1) -> list:
    """The session's last `pages` pages of events, oldest first."""
    events, before = [], None
    with Reader(session) as reader:
        for _ in range(pages):
            page = reader.page(before=before)
            events = page["events"] + events
            before = page["first"]
            if not page["more"] or not before:
                break
    return events
