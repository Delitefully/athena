"""A cloud worker's Rex pane as a small TUI: what it draws from a status record, and what its keys do. Pure: nothing here reads or
writes a file, starts a process or touches state; the ledger, the status read and the beat are stood in for."""
import io
import json
import re
import threading
import time
import unittest
from unittest import mock

from athena.caps import _cloudevents, _cloudlive, _cloudpaint, cloud, status
from athena.caps._cloudline import Line
from athena.caps._cloudpaint import DARK

NAME = "c"
URL = "https://claude.ai/code/session_01AbCdEf"
LIVE = {"name": NAME, "state": "live", "cloud": True, "branch": "t/c", "repo": "/r", "session_url": URL,
        "cloud_session": "session_01AbCdEf"}


def _record(**more):
    return {"name": NAME, "state": "working", "state_source": "hook", "summary": "", "report": None, "last_report": None, **more}


def event(kind, what, text):
    return {"kind": kind, "what": what, "at": None, "text": text}


def bare(lines) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", "\n".join(lines))


class PaneView(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(cloud.caps, "get", lambda name: status if name == "status" else None)
        patch.start()
        self.addCleanup(patch.stop)

    def view(self, worker=LIVE, record=None, **kw):
        return "\n".join(cloud.pane_view(NAME, worker, _record() if record is None else record, now=0, **kw))

    def test_it_shows_name_branch_state_report_and_link(self):
        text = self.view()
        for words in (f"\u2601 {NAME}  cloud session", "branch   t/c", "state    working", "report   none yet",
                      f"session  {URL}", "Enter open in browser", "q quit", "every 5s"):
            self.assertIn(words, text)

    def test_it_shows_the_last_report_in_one_line(self):
        report = {"status": "DONE_WITH_CONCERNS", "summary": "fixed it", "verify": "make check -> pass", "concerns": ["slow"]}
        text = self.view(record=_record(state="done", report=report, summary="all green"))
        for words in ("state    done", "report   DONE_WITH_CONCERNS fixed it", "last     all green", "verify   make check -> pass",
                      "concern  slow"):
            self.assertIn(words, text)

    def test_an_earlier_report_stands_while_it_works_again(self):
        text = self.view(record=_record(last_report={"status": "BLOCKED", "summary": "needs a key"}))
        self.assertIn("report   BLOCKED needs a key", text)

    def test_background_work_reads_as_status_has_it(self):
        self.assertIn("state    working (background)", self.view(record=_record(state="working", state_source="background")))

    def test_a_missing_link_says_so(self):
        text = self.view(worker={**LIVE, "session_url": None, "cloud_session": None})
        self.assertIn("session  " + cloud.NO_LINK, text)

    def test_a_bare_session_id_makes_its_link(self):
        self.assertEqual(cloud.link_of({"cloud_session": "session_01X"}), "https://claude.ai/code/session_01X")

    def test_a_retired_worker_says_so_and_nothing_else(self):
        text = self.view(worker={**LIVE, "state": "retired"})
        self.assertIn(f"{NAME} is retired", text)
        self.assertNotIn("Enter", text)

    def test_what_was_said_is_shown(self):
        self.assertIn(f"opened {URL}", self.view(said=f"opened {URL}"))


class Screen:
    """What a terminal shows of the frames written to it: lines placed by row, cleared to their end."""
    def __init__(self, text):
        self.rows, self.cursor = {}, None
        for row, column, rest in re.findall(r"\x1b\[(\d+);(\d+)H((?:(?!\x1b\[\d+;\d+H|\x1b\[H).)*)", text, re.S):
            if "\x1b[J" in rest:
                self.rows = {at: line for at, line in self.rows.items() if at < int(row)}
            elif "\x1b[K" in rest:
                self.rows[int(row)] = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", rest.split("\x1b[K")[0])
            else:
                self.cursor = int(row), int(column)
        self.text = "\n".join(self.rows[at] for at in sorted(self.rows))


class ServePane(unittest.TestCase):
    """The loop, with the ledger, the status read, the beat, the events and the quit mark stood in for."""
    def setUp(self):
        self.worker, self.marked, self.sent = dict(LIVE), [], []
        self.events = [{"kind": "said", "what": "Claude", "at": None, "text": "Hello"}, {"kind": "end", "what": "turn ended", "at": None, "text": ""}]
        self.feed = mock.Mock(trouble=None, loaded=True, shown=lambda: list(self.events))
        for name, value in (("beat", lambda name: None), ("_record", lambda name, worker: {})):
            patch = mock.patch.object(cloud, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        for target, value in ((cloud.ledger, ("get", lambda name: self.worker)),
                              (cloud.store, ("write_json", lambda path, data: self.marked.append(path.name))),
                              (cloud.store, ("path", lambda *parts: __import__("pathlib").Path("/nonexistent", *parts))),
                              (cloud.shutil, ("get_terminal_size", lambda fallback=None: (80, 24)))):
            patch = mock.patch.object(target, *value)
            patch.start()
            self.addCleanup(patch.stop)

    def serve(self, reads, rounds=None, **kw):
        reads, out = iter(reads), io.StringIO()
        code = cloud.serve_pane(NAME, every=0, out=out, typed=lambda timeout: next(reads), rounds=rounds, feed=self.feed, **kw)
        return code, Screen(out.getvalue())

    def test_it_opens_on_the_conversation_over_a_box_to_type_in(self):
        code, screen = self.serve([None], rounds=2)
        self.assertEqual(code, 0)
        for words in ("⏺ Hello", "❯ ", cloud.LINE_KEYS[:40]):
            self.assertIn(words, screen.text)
        self.assertEqual((max(screen.rows), screen.cursor), (24, (22, 3)))
        self.feed.start.assert_called_once()
        self.feed.stop.assert_called_with()

    def test_every_letter_is_text_and_enter_sends_it(self):
        gone = threading.Event()
        code, screen = self.serve(["qwc", " hé", None], rounds=4)
        self.assertIn("❯ qwc hé", screen.text)
        self.assertEqual(screen.cursor, (22, 9))
        code, screen = self.serve(["quick: do it", "\r", None], rounds=4, sender=lambda text: self.sent.append(text) or gone.set())
        self.assertTrue(gone.wait(5))
        self.assertEqual(self.sent, ["quick: do it"])
        self.assertIn("❯ quick: do it", screen.text, "it is in the conversation before the session says so")
        self.assertEqual(screen.cursor, (22, 3), "and the box is empty again")
        self.feed.nudge.assert_called()

    def test_what_could_not_be_sent_is_said(self):
        def refuse(text):
            raise cloud.CloudError("not signed in")

        def reads():
            yield "hi\r"
            for _ in range(100):
                time.sleep(0.01)
                yield ""
        code, screen = self.serve(reads(), rounds=60, sender=refuse)
        self.assertIn("not sent: not signed in", screen.text)

    def test_ctrl_o_opens_the_link_and_says_so(self):
        opened = []
        code, screen = self.serve(["\x0f", None], rounds=3, opener=lambda url: opened.append(url) or f"opened {url}")
        self.assertEqual(opened, [URL])
        self.assertIn(f"opened {URL}", screen.text)

    def test_tab_switches_between_the_card_and_the_conversation_and_what_was_typed_stays(self):
        code, screen = self.serve(["half", "\t"], rounds=3)
        self.assertIn(f"session  {URL}", screen.text)
        code, screen = self.serve(["half", "\t", "\t"], rounds=4)
        self.assertIn("❯ half", screen.text)

    def test_with_no_session_on_record_it_opens_on_the_card(self):
        self.worker.update(session_url=None, cloud_session=None)
        self.feed = None
        code, screen = self.serve(["\x0f", None], rounds=2, opener=lambda url: self.fail("opened"))
        self.assertIn(cloud.NO_LINK, screen.text)

    def test_ctrl_d_closes_it_and_marks_it_and_ctrl_c_only_clears(self):
        code, _ = self.serve(["text\x03", "\x03", "\x04"])
        self.assertEqual((code, self.marked), (0, [f"cloud-pane-{NAME}.quit"]))

    def test_it_ends_once_the_worker_is_retired_or_handed_over(self):
        for change in ({"state": "retired"}, {"cloud": None}):
            with self.subTest(change=change):
                self.worker = {**LIVE, **change}
                code, screen = self.serve([])
                self.assertIn("this window closes with it", screen.text)

    def test_only_the_lines_that_changed_are_written(self):
        first = cloud._frame(["a", "b"])
        self.assertEqual(cloud._frame(["a", "c"], ["a", "b"]).count("H"), 1)
        self.assertIn("\x1b[1;1Ha", first)
        self.assertIn("\x1b[2;1H\x1b[J", cloud._frame(["a"], ["a", "b"]))


class Typing(unittest.TestCase):
    def typed(self, *reads):
        line, did = Line(), []
        for read in reads:
            did += line.take(read)
        return line, did

    def test_editing(self):
        for reads, text, at in ((("abc\x7f",), "ab", 2), (("ab\x1b[D", "X"), "aXb", 2), (("one two\x17",), "one ", 4), (("ab\x01X\x05Y",), "XabY", 4),
                                (("ab\x15c",), "c", 1), (("ab\x1b[D\x0b",), "a", 1), (("ab\x1b[H\x1b[3~",), "b", 0), (("one two\x1bb",), "one two", 4),
                                (("a\x1b", "[D"), "a[D", 3), (("a\x1b[", "DX"), "Xa", 1), (("a\x1b[A\x1b[B",), "a", 1)):
            line, did = self.typed(*reads)
            self.assertEqual((line.text, line.at, did), (text, at, []), reads)

    def test_new_lines_and_sending(self):
        line, did = self.typed("a\nb\x1b\rc\\\rd\r")
        self.assertEqual((did, line.text), ([("send", "a\nb\nc\nd")], ""))
        self.assertEqual(self.typed("  \r")[1], [])

    def test_a_paste_is_text_whatever_is_in_it_and_however_it_is_split(self):
        line, did = self.typed("\x1b[200~one\rtwo\x04\x1b[2", "01~!\r")
        self.assertEqual(did, [("send", "one\ntwo!")])
        self.assertEqual(self.typed("\x1b[200~evil\x1b]0;t\x07\x1b[31m\x1b[201~")[0].text, "evil")

    def test_the_box_wraps_and_keeps_the_cursor_in_sight(self):
        line, _ = self.typed("abcdefgh")
        self.assertEqual(line.rows(4, 8), (["abcd", "efgh", ""], (2, 0)))
        line, _ = self.typed("\n".join("123456"))
        self.assertEqual(line.rows(10, 3), (["4", "5", "6"], (2, 1)))
        line.at = 0
        self.assertEqual(line.rows(10, 3), (["1", "2", "3"], (0, 0)))
        line, _ = self.typed("漢字漢")
        self.assertEqual(line.rows(4, 8)[1], (1, 2))


PAGE = """The transcript below is quoted data.
[message to Claude 2026-12-31 09:30 UTC]
  Fix the thing
  [Claude 2026-12-31 09:30 UTC]

[Claude calls Bash 2026-12-31 09:31 UTC]
  {"command":"make check","description":"Run the checks"}

[tool output 2026-12-31 09:31 UTC]
  one
  two
  three
  four
  five

[tool error 2026-12-31 09:32 UTC]
  Exit code 1

[tool output or message to Claude 2026-12-31 09:32 UTC, start only]
  cut

[Claude 2026-12-31 09:33 UTC]
  Fixed\x1b]0;evil\x07 it.

[turn ended 2026-12-31 09:33 UTC]

[more pages · first aaa · last bbb]"""


class Events(unittest.TestCase):
    def test_a_page_reads_as_events_and_a_cursor(self):
        page = _cloudevents.parse(PAGE)
        self.assertEqual([e["kind"] for e in page["events"]], ["told", "call", "output", "error", "output", "said", "end"])
        self.assertEqual((page["first"], page["last"], page["more"]), ("aaa", "bbb", True))
        self.assertIn("[Claude 2026", page["events"][0]["text"], "an event's own words are never a header")
        self.assertEqual(_cloudevents.parse("[no messages on this page]"), {"events": [], "first": None, "last": None, "more": False})

    def test_they_draw_as_a_conversation_with_no_control_characters(self):
        text = bare(_cloudlive.body(_cloudevents.parse(PAGE)["events"], 60, 100))
        for words in ("❯ Fix the thing", "⏺ Bash(make check)", "  ⎿  one\n     two", "… +1 lines", "Exit code 1", "⏺ Fixed it."):
            self.assertIn(words, text)
        self.assertNotIn("evil", text)
        self.assertNotIn("\x07", text)

    def test_a_long_message_is_cut_so_the_work_shows(self):
        lines = _cloudpaint.told("x\n" * 40, 60, DARK)
        self.assertEqual(len(lines), _cloudpaint.TOLD_LINES + 1)
        self.assertIn("+28 lines", bare([_cloudpaint.paint(lines[-1])]))

    def test_nothing_passes_the_edge(self):
        for text in ("漢字" * 40, "word " * 30, "😀" * 50, "x" * 99, "| a | b |\n|---|---|\n| " + "y" * 90 + " | z |", "- " + "item " * 30, "```\n" + "z" * 99 + "\n```"):
            for kind, what in (("told", "message"), ("said", "Claude"), ("output", "tool output"), ("call", "Claude calls Bash"), ("other", "odd")):
                for line in _cloudlive.lines_of(event(kind, what, text), None, 40, DARK):
                    self.assertLessEqual(_cloudpaint.width_of(bare([line])), 40, (kind, text[:10]))

    def test_only_the_newest_lines_that_fit_are_shown(self):
        lines = _cloudlive.body(_cloudevents.parse(PAGE)["events"], 60, 3)
        self.assertEqual(len(lines), 3)
        self.assertIn("turn ended", lines[-1])

    def test_the_view_fits_its_window_under_a_short_header(self):
        feed = mock.Mock(trouble=None, loaded=True, shown=lambda: _cloudevents.parse(PAGE)["events"])
        with mock.patch.object(cloud.caps, "get", lambda name: status if name == "status" else None):
            lines = cloud.live_view(NAME, LIVE, _record(), feed, 80, 12)
            self.assertLessEqual(len(lines), 12)
            self.assertIn("t/c", lines[0])
            feed.trouble = "no answer in 30s"
            self.assertIn("behind: no answer in 30s", cloud.live_view(NAME, LIVE, _record(), feed, 80, 12)[2])
            feed.trouble, feed.loaded = "not signed in", False
            self.assertIn("can't be read: not signed in", "\n".join(cloud.live_view(NAME, LIVE, _record(), feed, 80, 12)))


class FeedReads(unittest.TestCase):
    def feed(self, *pages):
        self.now, self.asked, pages = 0.0, [], list(pages)

        def page(after=None, before=None, limit=None):
            self.asked.append(f"before {before}" if before else after)
            got = pages.pop(0)
            if isinstance(got, Exception):
                raise got
            return got
        reader = mock.Mock(page=page)
        return _cloudlive.Feed("session_1", reader=reader, clock=lambda: self.now), reader

    def test_it_asks_only_for_what_is_newer_and_reads_on_while_there_is_more(self):
        def page(ids, more=False):
            return {"events": [{"kind": "said", "what": "Claude", "at": None, "text": i} for i in ids], "first": ids[0] if ids else None,
                    "last": ids[-1] if ids else None, "more": more}
        feed, _ = self.feed(page("cd", more=True), page("ab"), page("ef", more=True), page("g"), page(""))
        self.assertEqual(feed.poll(), _cloudlive.EVERY)
        self.assertEqual((self.asked, [e["text"] for e in feed.shown()]), ([None, "before c"], list("abcd")), "the newest first, then those before them")
        feed.poll()
        self.assertEqual(self.asked[2:], ["d", "f"])
        self.assertEqual(feed.poll(), _cloudlive.EVERY)
        self.assertEqual((self.asked[-1], [e["text"] for e in feed.shown()]), ("g", list("abcdefg")))

    def test_only_so_many_older_ones_are_read_back(self):
        full = {"events": [event("said", "Claude", "x")] * _cloudlive.PAGE, "first": "a", "last": "b", "more": True}
        none = {"events": [], "first": None, "last": None, "more": False}
        feed, _ = self.feed(full, full, *[none, full] * 3, none)
        self.assertEqual([feed.poll() for _ in range(5)], [0, 0, 0, _cloudlive.EVERY, _cloudlive.EVERY])
        self.assertEqual(len(feed.shown()), _cloudlive.WANTED)

    def test_a_quiet_session_costs_no_running_claude(self):
        empty = {"events": [], "first": None, "last": None, "more": False}
        feed, reader = self.feed(empty, empty)
        self.assertEqual(feed.poll(), _cloudlive.ENDED_EVERY)
        self.now = _cloudlive.QUIET_AFTER + 1
        self.assertEqual(feed.poll(), _cloudlive.QUIET_EVERY)
        reader.close.assert_called_once()

    def test_a_running_turn_is_read_closely_however_long_its_command_takes(self):
        """Seen live: two minutes into a long command, the window went half a minute between looks."""
        feed, reader = self.feed({"events": [event("call", "Claude calls Bash", "{}")], "first": "a", "last": "a", "more": False},
                                 {"events": [], "first": None, "last": None, "more": False})
        self.assertEqual(feed.poll(), _cloudlive.EVERY)
        self.now = 3600
        self.assertEqual(feed.poll(), _cloudlive.SLOW_EVERY)
        reader.close.assert_not_called()

    def test_whoever_draws_is_told_as_something_comes_and_not_when_nothing_does(self):
        feed, _ = self.feed({"events": [event("said", "Claude", "x")], "first": "a", "last": "a", "more": False},
                            {"events": [], "first": None, "last": None, "more": False}, _cloudevents.EventsError("gone"))
        came = []
        feed.came = lambda: came.append(1)
        for count in (1, 1, 2):
            feed.poll()
            self.assertEqual(len(came), count)

    def test_a_failed_read_is_said_and_tried_again(self):
        feed, _ = self.feed(_cloudevents.EventsError("not signed in"), {"events": [], "first": None, "last": "x", "more": False})
        self.assertEqual((feed.poll(), feed.trouble, feed.loaded), (2, "not signed in", False))
        feed.poll()
        self.assertEqual((feed.trouble, feed.loaded), (None, True))


class Sending(unittest.TestCase):
    def box(self, send=lambda text: None):
        self.now, came = 0.0, threading.Event()
        return _cloudlive.Outbox(send, came=came.set, clock=lambda: self.now), came

    def test_it_goes_in_order_and_is_shown_until_the_session_has_it(self):
        sent, gate = [], threading.Event()
        box, came = self.box(lambda text: gate.wait(5) and sent.append(text))
        box.put("one")
        box.put("two")
        self.assertEqual([text for text, _ in box.shown([])], ["one", "two"])
        self.assertIn("waiting", box.shown([])[1][1])
        gate.set()
        for _ in range(200):
            if len(sent) == 2:
                break
            time.sleep(0.01)
        self.assertEqual(sent, ["one", "two"])
        self.assertEqual([text for text, _ in box.shown([event("told", "message", "one")])], ["two"])
        self.assertEqual(box.shown([event("told", "message", "two")]), [])

    def test_the_same_words_twice_are_two_messages(self):
        box, _ = self.box()
        box.put("yes", seen=1)
        box.put("yes", seen=1)
        said = [event("told", "message", "yes")]
        self.assertEqual([len(box.shown(said * n)) for n in (1, 2, 3)], [2, 1, 0])


class Painted(unittest.TestCase):
    """The colours are Claude Code's own, as its screen has them."""
    def one(self, given, result, tool="Bash"):
        return "\n".join(_cloudlive.lines_of(event("call", f"Claude calls {tool}", json.dumps(given)), result, 80, DARK))

    def test_a_commands_own_colours_come_back(self):
        """Seen live: the events tool drops the escape character and leaves the rest."""
        out = self.one({"command": "x"}, event("output", "tool output", "[32mgreen[0m [1;31mred[0m opus[1m] \\033[32m a[0]m"))
        self.assertIn("\x1b[32mgreen\x1b[0m \x1b[1;31mred\x1b[0m opus[1m] \\033[32m a[0]m", out)

    def test_a_calls_mark_says_how_it_went(self):
        for result, colour in ((None, "grey"), (event("output", "", "ok"), "ok"), (event("error", "", "Exit code 1"), "error")):
            self.assertIn(f"\x1b[{DARK[colour]}m⏺ \x1b[0m\x1b[1mBash\x1b[0m(x)", self.one({"command": "x"}, result))
        self.assertIn("Running…", self.one({"command": "x"}, None))

    def test_an_edit_is_a_diff(self):
        out = self.one({"file_path": "f.py", "old_string": "a\nb", "new_string": "a\nc\nd"}, event("output", "", "updated"), "Edit")
        self.assertIn("Update", bare([out]))
        self.assertIn("Added 2 lines, removed 1 line", bare([out]))
        self.assertIn(f"\x1b[{DARK['minus']}m -\x1b[0m\x1b[{DARK['gone']}mb ", out)
        self.assertIn(f"\x1b[{DARK['plus']}m +\x1b[0m\x1b[{DARK['came']}mc ", out)

    def test_markdown(self):
        out = "\n".join(_cloudlive.lines_of(event("said", "Claude", "# Top\n**b** and `c`\n```python\nimport os  # why\n```\n| a |\n|---|\n| 1 |"), None, 80, DARK))
        for part in ("\x1b[1;3;4mTop\x1b[0m", "\x1b[1mb\x1b[0m and", f"\x1b[{DARK['code']}mc\x1b[0m", "\x1b[94mimport\x1b[0m os  \x1b[32m# why\x1b[0m", "┌───┐", "│ 1 │"):
            self.assertIn(part, out)
        self.assertNotIn("```", out)

    def test_a_call_that_arrived_cut_still_says_what_it_ran(self):
        """Seen live: a long one comes as the start of its raw JSON."""
        cut = '{"message":{"content":[{"caller":{"type":"direct"}, "id":"toolu_1", "input":{"command":"cd /x; grep \\"a\\" b\\nnext li'
        out = bare(_cloudlive.lines_of(*_cloudlive.blocks([event("said", "Claude or its tool call", cut), event("output", "", "found")])[0], 80, DARK))
        self.assertIn('⏺ Bash(cd /x; grep "a" b', out)
        self.assertIn("⎿  found", out)
        self.assertNotIn("message", out)

    def test_a_picture_that_was_read_is_one_result(self):
        read, one, image = event("call", "Claude calls Read", '{"file_path":"a.png"}'), event("output", "", "x"), event("output", "", "[image]")
        self.assertEqual(_cloudlive.blocks([read, one, image, read, one]), [(read, one), (read, one)])

    def test_results_of_calls_that_ran_side_by_side_are_never_given_to_one_of_them(self):
        """Seen live: results come as calls finish, with no id, and the first one drawn under the first call was another's."""
        slow, quick, after = (event("call", "Claude calls Bash", json.dumps({"command": name})) for name in ("slow", "quick", "after"))
        one, two, three = event("output", "", "of quick"), event("output", "", "of slow"), event("output", "", "of after")
        [(group, _), (alone, answer)] = _cloudlive.blocks([slow, quick, one, two, after, three])
        self.assertEqual((group["calls"], group["results"], alone, answer), ([slow, quick], [one, two], after, three))
        text = bare(_cloudlive.lines_of(group, None, 80, DARK))
        self.assertRegex(text, r"⏺ Bash\(slow\)\n⏺ Bash\(quick\)\n  ⎿  of quick\n  ⎿  of slow")
        [(group, _)] = _cloudlive.blocks([slow, quick, one])
        self.assertIn("1 of 2 running…", bare(_cloudlive.lines_of(group, None, 80, DARK)))
        self.assertEqual(_cloudlive.blocks([one, slow]), [(one, None), (slow, None)], "a result whose call is older than what is kept")

    def test_an_edit_beside_other_calls_still_shows_its_diff(self):
        edit = event("call", "Claude calls Edit", json.dumps({"file_path": "f", "old_string": "a", "new_string": "b"}))
        said = event("output", "", "The file f has been updated successfully.")
        [(group, _)] = _cloudlive.blocks([edit, edit, said, said])
        text = bare(_cloudlive.lines_of(group, None, 80, DARK))
        self.assertEqual((text.count("Added 1 line, removed 1 line"), text.count("updated successfully")), (2, 0))


class OpenLink(unittest.TestCase):
    def test_open_runs_the_opener_and_reports_failure(self):
        ran = []
        with mock.patch.object(cloud.subprocess, "run", lambda argv, **kw: ran.append(argv) or mock.Mock(returncode=0, stderr="")):
            self.assertEqual(cloud.open_link(URL), f"opened {URL}")
        self.assertEqual(ran[0][1:], [URL])
        with mock.patch.object(cloud.sys, "platform", "darwin"), \
                mock.patch.object(cloud.subprocess, "run", lambda argv, **kw: ran.append(argv) or mock.Mock(returncode=1, stderr="no")):
            self.assertIn("could not open the link (no)", cloud.open_link(URL))
        self.assertEqual(ran[1][0], "open")
        with mock.patch.object(cloud.subprocess, "run", side_effect=OSError("missing")):
            self.assertIn("could not open the link (missing)", cloud.open_link(URL))


if __name__ == "__main__":
    unittest.main()
