"""A cloud worker's session as its Rex window shows it: the newest of its events, drawn as Claude Code draws a conversation
(_cloudpaint.py), and what is typed there on its way to it.

`Feed` reads the events on a thread of its own, so a slow read never holds a key. Claude Code offers no stream of them, only a tool
that is asked for what is new, so a turn is read about twice a second for as long as it runs, and whoever draws is told the moment
something came. Once a turn has ended and nothing more comes, it slows down, then lets its `claude` go and looks half-minutely; a
message sent from here or by athena brings it back at once. `Outbox` sends what is typed, in order, on a thread of its own too."""
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from athena.caps import _cloudevents, _cloudpaint

EVERY = 0.4  # between two reads while a turn runs; a read itself takes about 0.2 s
SLOW_EVERY = 1  # when a running turn has said nothing for a minute
ENDED_EVERY = 2  # once it has ended
QUIET_EVERY = 30
QUIET_AFTER = 120  # seconds with nothing new after a turn ended
KEPT = 400  # events
PAGE = 8  # events a read asks for: a page has one size budget, and in a big one every long call arrives cut
WANTED = 40  # events read back when the window opens, the newest first
_CUT_CALL = re.compile(r'^\{"message":.*?"input":\s*\{\s*"(\w+)":\s*"((?:[^"\\]|\\.)*)', re.S)
_BY_FIELD = {"command": "Bash", "file_path": "File", "pattern": "Search", "url": "Fetch", "prompt": "Agent", "recap": "WrapUp"}
plain, BOLD, DIM, OFF = _cloudpaint.plain, "\x1b[1m", "\x1b[2m", _cloudpaint.OFF


def look() -> dict:
    """Claude Code's own light or dark colours, by the theme its settings here name."""
    try:
        theme = json.loads((Path(os.path.expanduser("~")) / ".claude" / "settings.json").read_text()).get("theme")
    except (OSError, ValueError, AttributeError):
        theme = None
    return _cloudpaint.LIGHT if str(theme or "").startswith("light") else _cloudpaint.DARK


def _local(at) -> str:
    """An event's UTC minute, on this Mac's clock."""
    try:
        return datetime.strptime(at, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).astimezone().strftime("%H:%M")
    except (TypeError, ValueError):
        return ""


def mended(event) -> dict:
    """A tool call too long for its page comes as the start of its raw JSON, named after its text. What it was asked is still there."""
    found = _CUT_CALL.match(event["text"]) if event["kind"] == "said" else None
    if not found:
        return event
    try:
        said = json.loads(f'"{found[2]}"')
    except ValueError:
        said = found[2]
    return {**event, "kind": "call", "what": f"Claude calls {_BY_FIELD.get(found[1], 'a tool')}", "text": json.dumps({found[1]: said})}


def blocks(events) -> list:
    """[(event, its result or None)]. A result carries no id and comes as its call finishes, so it is a call's own only when that call
    was alone. Calls that ran side by side are one block, `{kind: group, calls, results}`: which result is whose can't be told, and is
    not guessed."""
    out, group, last = [], None, None  # group: the calls not yet all answered
    for event in map(mended, events):
        kind, last = event["kind"], last if event["text"].strip() == "[image]" and last == "output" else None
        if last:  # the picture itself, after its read
            continue
        last = kind
        if kind == "call":
            if group and len(group["results"]) < len(group["calls"]):
                group["calls"].append(event)
            else:
                group = {"kind": "group", "calls": [event], "results": []}
                out.append(group)
        elif kind in ("output", "error") and group and len(group["results"]) < len(group["calls"]):
            group["results"].append(event)
        else:
            if kind in ("told", "end"):
                group = None
            out.append(event)
    return [(block["calls"][0], block["results"][0] if block["results"] else None) if block["kind"] == "group" and len(block["calls"]) == 1
            else (block, None) for block in out]


def _group(block, width, colours) -> list:
    calls, results = block["calls"], block["results"]
    done = len(results) == len(calls)
    state = "ok" if done and all(result["kind"] == "output" for result in results) else "grey"
    lines = []
    for call in calls:
        lines += _cloudpaint.call(call, None, width, colours, state)
    told = [result for result in results if not _cloudpaint.said_by_an_edit(result["text"])]
    for result in told:
        lines += _cloudpaint.result(result, width, colours)
    if not done:
        lines.append(_cloudpaint.cells(f"  ⎿  {len(calls) - len(results)} of {len(calls)} running…", colours["grey"]))
    return lines


def lines_of(event, result, width, colours) -> list:
    """One block as terminal lines, an empty one before it."""
    kind = event["kind"]
    if kind == "group":
        return ["", *map(_cloudpaint.paint, _group(event, width, colours))]
    text = plain(event["text"]).strip("\n")
    if kind == "told":
        lines = _cloudpaint.told(text, width, colours)
    elif kind == "said":
        lines = [_cloudpaint.cells("⏺ " if at == 0 else "  ") + line for at, line in enumerate(_cloudpaint.markdown(text, width - 2, colours))]
    elif kind == "call":
        lines = _cloudpaint.call(event, result, width, colours)
    elif kind in ("output", "error"):  # its call is older than what is kept
        lines = _cloudpaint.result(event, width, colours)
    elif kind == "end":
        lines = [_cloudpaint.cells(f"· turn ended {_local(event['at'])}", colours["grey"])]
    else:
        lines = _cloudpaint.wrap(_cloudpaint.cells("  " + plain(event["what"]) + (f": {' '.join(text.split())}" if text else ""), colours["grey"]),
                                 width)[:_cloudpaint.OUTPUT_LINES]
    return ["", *map(_cloudpaint.paint, lines)]


def body(events, width, height, colours=None, sending=()) -> list:
    """The newest `height` lines of the conversation, with what is still on its way there, or not taken, under it."""
    colours, lines = colours or _cloudpaint.DARK, []
    for text, note in sending:
        lines += ["", *map(_cloudpaint.paint, _cloudpaint.told(text, width, colours, note))]
    if events and events[-1]["kind"] != "end" and not sending:
        lines = ["", f"\x1b[{colours['grey']}m✻ Working…{OFF}"]
    for event, result in reversed(blocks(events)):
        if len(lines) >= height:
            break
        lines = lines_of(event, result, width, colours) + lines
    while lines and not lines[0]:
        lines.pop(0)
    return lines[-height:] if height > 0 else []


class Feed:
    """The events of one session, as they come. `trouble` is why the last read failed, or None. `came` is called after each read that
    changed something, from the reading thread."""
    def __init__(self, session, reader=None, clock=time.monotonic, came=None):
        self.reader, self.clock, self.came = reader or _cloudevents.Reader(session), clock, came or (lambda: None)
        self.events, self.last, self.trouble, self.loaded, self.failed = [], None, None, False, 0
        self.older = None  # where the events before the first one read are, while more of them are wanted
        self.fresh = clock()  # when something last came
        self._lock, self._stop, self._thread, self._nudge = threading.Lock(), threading.Event(), None, threading.Event()

    def poll(self) -> float:
        """One read of what is new. Returns the seconds until the next."""
        before = self.loaded, self.trouble
        try:
            while True:
                page = self.reader.page(after=self.last, limit=PAGE) if self.last else self.reader.page(limit=PAGE)
                with self._lock:
                    if not self.last:
                        self.older = page["first"] if page["more"] else None
                    self.events = (self.events + page["events"])[-KEPT:]
                    more = bool(self.last and page["more"] and page["last"] and page["last"] != self.last)
                    self.last, self.trouble, self.loaded = page["last"] or self.last, None, True
                    if page["events"]:
                        self.fresh = self.clock()
                if page["events"] or before != (self.loaded, self.trouble):
                    self.came()
                if not more:
                    break
            if self.older:
                page = self.reader.page(before=self.older, limit=PAGE)
                with self._lock:
                    self.events = page["events"] + self.events
                    self.older = page["first"] if page["more"] and len(self.events) < WANTED else None
                self.came()
        except _cloudevents.EventsError as exc:
            self.trouble = plain(exc)
            if before != (self.loaded, self.trouble):
                self.came()
            self.failed += 1
            return min(QUIET_EVERY, 2 ** self.failed)  # one read that fails is soon tried again, a session that is gone seldom
        self.failed = 0
        if self.older:
            return 0
        quiet = self.clock() - self.fresh
        if self.events and self.events[-1]["kind"] != "end":  # a turn is running, however long its command takes
            return SLOW_EVERY if quiet > 60 else EVERY
        if quiet > QUIET_AFTER:
            self.reader.close()
            return QUIET_EVERY
        return ENDED_EVERY

    def nudge(self):
        """Something was just sent to the session: read now, and closely for a while."""
        self.fresh = self.clock()
        self._nudge.set()

    def shown(self) -> list:
        with self._lock:
            return list(self.events)

    def _run(self, stop, before):
        if before:
            before.join()  # one stopped mid-read ends first: a reader has one reading at a time
        while not stop.is_set():
            wait = self.poll()
            self._nudge.wait(wait)
            self._nudge.clear()
        self.reader.close()

    def start(self):
        if self._thread and self._thread.is_alive() and not self._stop.is_set():
            return
        self._stop, self.fresh = threading.Event(), self.clock()
        self._nudge.clear()
        self._thread = threading.Thread(target=self._run, args=(self._stop, self._thread), daemon=True)
        self._thread.start()

    def stop(self, wait=5):
        """No more reads, and no `claude` left behind. One mid-read is given a moment."""
        self._stop.set()
        self._nudge.set()
        if self._thread:
            self._thread.join(wait)


class Outbox:
    """What was typed, sent one at a time in the order it was typed. `send` is given the text and raises when it could not. A message
    is shown from the moment it is entered until the session's own events have it, or with why it was not sent."""
    KEEP = {"failed": 30, "sent": 120}  # seconds: one sent whose event never comes back the same is let go too

    def __init__(self, send, came=None, clock=time.monotonic):
        self.send, self.came, self.clock = send, came or (lambda: None), clock
        self.items, self._lock, self._busy = [], threading.Lock(), False

    def put(self, text, seen=0):
        """`seen`: how many times the session's events have this text already, so an earlier one like it is not taken for it."""
        with self._lock:
            seen += sum(item["text"] == text and item["state"] != "failed" for item in self.items)
            self.items.append({"text": text, "state": "waiting", "why": None, "seen": seen, "at": self.clock()})
            if self._busy:
                return
            self._busy = True
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            with self._lock:
                item = next((item for item in self.items if item["state"] == "waiting"), None)
                if not item:
                    self._busy = False
                    return
                item["state"] = "sending"
            try:
                self.send(item["text"])
                state, why = "sent", None
            except Exception as exc:  # whatever it was, it is said in the window and the next one goes
                state, why = "failed", plain(exc)
            with self._lock:
                item.update(state=state, why=why, at=self.clock())
            self.came()

    def shown(self, events) -> list:
        """[(text, note)] of what the events don't have yet."""
        with self._lock:
            self.items = [item for item in self.items if (item["state"] == "failed" or count(events, item["text"]) <= item["seen"])
                          and self.clock() - item["at"] <= self.KEEP.get(item["state"], float("inf"))]
            notes = {"waiting": "waiting for the one before it", "sending": "sending…", "sent": "sent"}
            return [(item["text"], f"not sent: {item['why']}" if item["state"] == "failed" else notes[item["state"]]) for item in self.items]


def count(events, text) -> int:
    """How often the session was told this. A long message arrives cut, so its start is enough."""
    want = " ".join(plain(text).split())[:200]
    return sum(event["kind"] == "told" and " ".join(plain(event["text"]).split())[:200] == want for event in events)
