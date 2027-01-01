"""A cloud worker's Rex pane as a small TUI: what it draws from a status record, and what its keys do. Pure: nothing here reads or
writes a file, starts a process or touches state; the ledger, the status read and the beat are stood in for."""
import io
import unittest
from unittest import mock

from athena.caps import _cloudevents, _cloudlive, cloud, status

NAME = "c"
URL = "https://claude.ai/code/session_01AbCdEf"
LIVE = {"name": NAME, "state": "live", "cloud": True, "branch": "t/c", "repo": "/r", "session_url": URL,
        "cloud_session": "session_01AbCdEf"}


def _record(**more):
    return {"name": NAME, "state": "working", "state_source": "hook", "summary": "", "report": None, "last_report": None, **more}


class PaneView(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(cloud.caps, "get", lambda name: status if name == "status" else None)
        patch.start()
        self.addCleanup(patch.stop)

    def view(self, worker=LIVE, record=None, **kw):
        return "\n".join(cloud.pane_view(NAME, worker, _record() if record is None else record, now=0, **kw))

    def test_it_shows_name_branch_state_report_and_link(self):
        text = self.view()
        for words in (f"{cloud.MARK} {NAME}  cloud session", "branch   t/c", "state    working", "report   none yet",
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


class PaneKeys(unittest.TestCase):
    def test_enter_opens_the_link(self):
        for key in ("\n", "\r"):
            self.assertEqual(cloud.pane_key(key, LIVE), ("open", None))

    def test_enter_without_a_link_says_so(self):
        self.assertEqual(cloud.pane_key("\n", {**LIVE, "session_url": None, "cloud_session": None}), (None, cloud.NO_LINK))

    def test_q_quits_w_is_the_live_view_c_the_card_and_others_do_nothing(self):
        self.assertEqual(cloud.pane_key("q", LIVE), ("quit", None))
        self.assertEqual(cloud.pane_key("Q", LIVE), ("quit", None))
        self.assertEqual(cloud.pane_key("w", LIVE), ("live", None))
        self.assertEqual(cloud.pane_key("w", {**LIVE, "cloud_session": None}), (None, cloud.NO_LINK))
        self.assertEqual(cloud.pane_key("c", LIVE), ("card", None))
        self.assertEqual(cloud.pane_key("x", LIVE), (None, None))


class ServePane(unittest.TestCase):
    """The loop, with the ledger, the status read, the beat, the events and the quit mark stood in for."""
    def setUp(self):
        self.worker, self.marked, self.feed = dict(LIVE), [], mock.Mock(trouble=None, loaded=True)
        for name, value in (("pane_text", lambda name, said=None, every=None: f"card said={said}"), ("beat", lambda name: None),
                            ("_record", lambda name, worker: {}),
                            ("live_view", lambda name, worker, record, feed, w, h, said=None: [f"live said={said}"])):
            patch = mock.patch.object(cloud, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        for target, value in ((cloud.ledger, ("get", lambda name: self.worker)),
                              (cloud.store, ("write_json", lambda path, data: self.marked.append(path.name))),
                              (cloud.store, ("path", lambda *parts: __import__("pathlib").PurePath(*parts)))):
            patch = mock.patch.object(target, *value)
            patch.start()
            self.addCleanup(patch.stop)

    def serve(self, keys, rounds=None, **kw):
        keys, out = iter(keys), io.StringIO()
        code = cloud.serve_pane(NAME, every=0, out=out, key_within=lambda timeout: next(keys), rounds=rounds, feed=self.feed, **kw)
        return code, [part.replace("\x1b[K", "").replace("\x1b[J", "").strip() for part in out.getvalue().split("\x1b[H")
                      if part not in ("", "\x1b[2J")]

    def test_it_opens_on_the_live_view_and_stops_its_reader_at_the_end(self):
        code, frames = self.serve([None], rounds=2)
        self.assertEqual((code, frames), (0, ["live said=None"]), "drawn once: nothing changed")
        self.feed.start.assert_called_once()
        self.feed.stop.assert_called_with()

    def test_enter_opens_the_link_and_says_so(self):
        opened = []
        code, frames = self.serve(["\n", None], rounds=3, opener=lambda url: opened.append(url) or f"opened {url}")
        self.assertEqual((code, opened), (0, [URL]))
        self.assertEqual(frames[-1], f"live said=opened {URL}")

    def test_c_and_w_switch_between_the_card_and_the_live_view(self):
        code, frames = self.serve(["c", "w"], rounds=3)
        self.assertEqual(frames, ["live said=None", "card said=None", "live said=None"])

    def test_with_no_session_on_record_it_opens_on_the_card(self):
        self.worker.update(session_url=None, cloud_session=None)
        self.feed = None
        code, frames = self.serve(["\n"], rounds=2, opener=lambda url: self.fail("opened"))
        self.assertEqual(frames, ["card said=None", f"card said={cloud.NO_LINK}"])

    def test_q_quits_and_marks_it(self):
        code, frames = self.serve(["q"], opener=lambda url: self.fail("opened"))
        self.assertEqual((code, self.marked), (0, [f"cloud-pane-{NAME}.quit"]))

    def test_it_ends_once_the_worker_is_retired_or_handed_over(self):
        for change in ({"state": "retired"}, {"cloud": None}):
            with self.subTest(change=change):
                self.worker = {**LIVE, **change}
                self.assertEqual(self.serve([]), (0, ["card said=None"]))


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
        lines = _cloudlive.body(_cloudevents.parse(PAGE)["events"], 60, 100)
        text = "\n".join(lines)
        for style in (_cloudlive.BOLD, _cloudlive.DIM, _cloudlive.RED, _cloudlive.OFF):
            text = text.replace(style, "")
        self.assertNotIn("\x1b", text)
        for words in ("❯ Fix the thing", "⏺ Bash(Run the checks)", "  ⎿  one\n     two", "… +1 lines", "  ⎿  Exit code 1", "⏺ Fixed it."):
            self.assertIn(words, text)
        self.assertNotIn("evil", text)

    def test_a_long_message_is_cut_so_the_work_shows(self):
        lines = _cloudlive.lines_of({"kind": "told", "what": "message to Claude", "at": None, "text": "x\n" * 40}, 60)
        self.assertEqual(len(lines), _cloudlive.TOLD_LINES + 2)
        self.assertIn("+28 lines", lines[-1])

    def test_wide_characters_never_pass_the_edge(self):
        for text in ("漢字" * 40, "word " * 30, "😀" * 50):
            for kind, what in (("said", "Claude"), ("output", "tool output"), ("call", "Claude calls Bash")):
                for line in _cloudlive.lines_of({"kind": kind, "what": what, "at": None, "text": text}, 40):
                    for style in (_cloudlive.BOLD, _cloudlive.DIM, _cloudlive.OFF):
                        line = line.replace(style, "")
                    self.assertLessEqual(_cloudlive._cells(line), 40)

    def test_only_the_newest_lines_that_fit_are_shown(self):
        lines = _cloudlive.body(_cloudevents.parse(PAGE)["events"], 60, 3)
        self.assertEqual(len(lines), 3)
        self.assertIn("turn ended", lines[-1])

    def test_the_view_fits_its_window_under_a_short_header(self):
        feed = mock.Mock(trouble=None, loaded=True, shown=lambda: _cloudevents.parse(PAGE)["events"])
        with mock.patch.object(cloud.caps, "get", lambda name: status if name == "status" else None):
            lines = cloud.live_view(NAME, LIVE, _record(), feed, 80, 12)
            self.assertLessEqual(len(lines), 11)
            self.assertIn("t/c", lines[0])
            self.assertIn("c status card", lines[2])
            feed.trouble = "no answer in 30s"
            self.assertIn("behind: no answer in 30s", cloud.live_view(NAME, LIVE, _record(), feed, 80, 12)[2])
            feed.trouble, feed.loaded = "not signed in", False
            self.assertIn("can't be read: not signed in", "\n".join(cloud.live_view(NAME, LIVE, _record(), feed, 80, 12)))


class FeedReads(unittest.TestCase):
    def feed(self, *pages):
        self.now, self.asked, pages = 0.0, [], list(pages)

        def page(after=None):
            self.asked.append(after)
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
        feed, _ = self.feed(page("ab", more=True), page("cd", more=True), page("e"), page(""))
        feed.poll()
        self.assertEqual(self.asked, [None], "older pages of a first read are left alone")
        feed.poll()
        self.assertEqual(self.asked, [None, "b", "d"])
        self.assertEqual(feed.poll(), _cloudlive.EVERY)
        self.assertEqual((self.asked[-1], [e["text"] for e in feed.shown()]), ("e", list("abcde")))

    def test_a_quiet_session_costs_no_running_claude(self):
        empty = {"events": [], "first": None, "last": None, "more": False}
        feed, reader = self.feed(empty, empty)
        self.assertEqual(feed.poll(), _cloudlive.EVERY)
        self.now = _cloudlive.QUIET_AFTER + 1
        self.assertEqual(feed.poll(), _cloudlive.QUIET_EVERY)
        reader.close.assert_called_once()

    def test_a_failed_read_is_said_and_tried_again(self):
        feed, _ = self.feed(_cloudevents.EventsError("not signed in"), {"events": [], "first": None, "last": "x", "more": False})
        self.assertEqual((feed.poll(), feed.trouble, feed.loaded), (_cloudlive.QUIET_EVERY, "not signed in", False))
        feed.poll()
        self.assertEqual((feed.trouble, feed.loaded), (None, True))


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
