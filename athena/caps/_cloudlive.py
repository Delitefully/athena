"""A cloud worker's session as its Rex window shows it: the newest of its events, drawn the way Claude Code draws a conversation.

`Feed` reads them on a thread of its own, so a slow read never holds a key: every few seconds while there is something new, and
half-minutely, with no `claude` left running, once the session has been quiet. `body` and `lines_of` are pure. Everything shown came
from another machine, so control characters are dropped before a line reaches the terminal."""
import json
import re
import threading
import time
import unicodedata
from datetime import datetime, timezone

from athena.caps import _cloudevents

EVERY = 3
QUIET_EVERY = 30
QUIET_AFTER = 120  # seconds with nothing new
KEPT = 400  # events
OUTPUT_LINES = 4
TOLD_LINES = 12  # a worker's first message carries its whole brief
BOLD, DIM, RED, OFF = "\x1b[1m", "\x1b[2m", "\x1b[31m", "\x1b[0m"  # the terminal's own colours, so light and dark both read
_CONTROL = re.compile(r"\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_SAYS = ("description", "command", "file_path", "notebook_path", "pattern", "query", "url", "prompt", "skill", "recap")


def plain(text) -> str:
    return _CONTROL.sub("", str(text or "").replace("\r\n", "\n").replace("\r", "\n")).expandtabs(4)


def _local(at) -> str:
    """An event's UTC minute, on this Mac's clock."""
    try:
        return datetime.strptime(at, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).astimezone().strftime("%H:%M")
    except (TypeError, ValueError):
        return ""


def _call(event) -> tuple:
    """(`Bash`, `make check`): the tool, and what says most about this call."""
    tool = event["what"].partition("Claude calls ")[2] or "a tool"
    tool = tool.rpartition("__")[2] if tool.startswith("mcp__") else tool
    try:
        given = json.loads(event["text"])
    except ValueError:  # a long one arrives cut
        given = None
    said = next((given[key] for key in _SAYS if isinstance(given.get(key), str) and given[key]), "") if isinstance(given, dict) else event["text"]
    return plain(tool), " ".join(plain(said).split())


def _cells(text) -> int:
    """How wide a terminal draws it: two cells for East Asian and emoji characters, none for combining ones."""
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def cut(text, width) -> str:
    while _cells(text) > width:
        text = text[:max(0, min(len(text) - 1, width))]
    return text


def _wrap(line, width) -> list:
    out = []
    while _cells(line) > width:
        head = cut(line, width)
        space = head.rfind(" ", 1)
        head = head[:space] if space > 0 and head[:space].strip() else head
        out.append(head)
        line = line[len(head):].lstrip(" ")
    return [*out, line]


def _wrapped(first, rest, text, width) -> list:
    """`text` under a first-line mark and an indent. Styles are no cells, so only plain text is measured."""
    out = [part for line in text.split("\n") for part in _wrap(line, max(10, width - len(rest)))]
    return [(first if at == 0 else rest) + line for at, line in enumerate(out)]


def lines_of(event, width) -> list:
    """One event as terminal lines, an empty one before each thing said, told or called."""
    kind, text = event["kind"], plain(event["text"]).strip("\n")
    if kind == "told":
        lines = _wrapped("❯ ", "  ", text, width)
        more = [f"{DIM}  … +{len(lines) - TOLD_LINES} lines{OFF}"] if len(lines) > TOLD_LINES else []
        return ["", *(f"{BOLD}{line}{OFF}" for line in lines[:TOLD_LINES]), *more]
    if kind == "said":
        return ["", *_wrapped("⏺ ", "  ", text, width)]
    if kind == "call":
        tool, said = _call(event)
        room = max(1, width - 4 - _cells(tool))
        return ["", f"⏺ {BOLD}{tool}{OFF}({said if _cells(said) <= room else cut(said, room - 1) + '…'})"]
    if kind in ("output", "error"):
        lines = [line for line in text.split("\n") if line.strip()] or ["(no output)"]
        shown = [cut(line, max(10, width - 6)) for line in lines[:OUTPUT_LINES]]
        if len(lines) > OUTPUT_LINES:
            shown.append(f"… +{len(lines) - OUTPUT_LINES} lines")
        style = RED if kind == "error" else DIM
        return [f"{style}{'  ⎿  ' if at == 0 else '     '}{line}{OFF}" for at, line in enumerate(shown)]
    if kind == "end":
        return ["", f"{DIM}· turn ended {_local(event['at'])}{OFF}"]
    return [f"{DIM}{line}{OFF}" for line in _wrapped("  ", "  ", plain(event["what"]) + (f": {text}" if text else ""), width)[:OUTPUT_LINES]]


def body(events, width, height) -> list:
    """The newest `height` lines of the conversation."""
    lines = []
    for event in reversed(events):
        lines = lines_of(event, width) + lines
        if len(lines) >= height:
            break
    while lines and not lines[0]:
        lines.pop(0)
    return lines[-height:] if height > 0 else []


class Feed:
    """The events of one session, as they come. `trouble` is why the last read failed, or None."""
    def __init__(self, session, reader=None, clock=time.monotonic):
        self.reader, self.clock = reader or _cloudevents.Reader(session), clock
        self.events, self.last, self.trouble, self.loaded = [], None, None, False
        self.fresh = clock()  # when something last came
        self._lock, self._stop, self._thread = threading.Lock(), threading.Event(), None

    def poll(self) -> float:
        """One read of what is new. Returns the seconds until the next."""
        try:
            while True:
                page = self.reader.page(after=self.last) if self.last else self.reader.page()
                with self._lock:
                    self.events = (self.events + page["events"])[-KEPT:]
                    more = bool(self.last and page["more"] and page["last"] and page["last"] != self.last)
                    self.last, self.trouble, self.loaded = page["last"] or self.last, None, True
                    if page["events"]:
                        self.fresh = self.clock()
                if not more:
                    break
        except _cloudevents.EventsError as exc:
            self.trouble = plain(exc)
            return QUIET_EVERY
        if self.clock() - self.fresh > QUIET_AFTER:
            self.reader.close()
            return QUIET_EVERY
        return EVERY

    def shown(self) -> list:
        with self._lock:
            return list(self.events)

    def _run(self, stop, before):
        if before:
            before.join()  # one stopped mid-read ends first: a reader has one reading at a time
        while not stop.is_set():
            stop.wait(self.poll())
        self.reader.close()

    def start(self):
        if self._thread and self._thread.is_alive() and not self._stop.is_set():
            return
        self._stop, self.fresh = threading.Event(), self.clock()
        self._thread = threading.Thread(target=self._run, args=(self._stop, self._thread), daemon=True)
        self._thread.start()

    def stop(self, wait=5):
        """No more reads, and no `claude` left behind. One mid-read is given a moment."""
        self._stop.set()
        if self._thread:
            self._thread.join(wait)
