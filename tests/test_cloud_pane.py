"""A cloud worker's Rex pane as a small TUI: what it draws from a status record, and what its keys do. Pure: nothing here reads or
writes a file, starts a process or touches state; the ledger, the status read and the beat are stood in for."""
import io
import unittest
from unittest import mock

from athena.caps import cloud, status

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


class PaneKeys(unittest.TestCase):
    def test_enter_opens_the_link(self):
        for key in ("\n", "\r"):
            self.assertEqual(cloud.pane_key(key, LIVE), ("open", None))

    def test_enter_without_a_link_says_so(self):
        self.assertEqual(cloud.pane_key("\n", {**LIVE, "session_url": None, "cloud_session": None}), (None, cloud.NO_LINK))

    def test_q_quits_w_watches_and_others_do_nothing(self):
        self.assertEqual(cloud.pane_key("q", LIVE), ("quit", None))
        self.assertEqual(cloud.pane_key("Q", LIVE), ("quit", None))
        self.assertEqual(cloud.pane_key("w", LIVE), ("watch", None))
        self.assertEqual(cloud.pane_key("x", LIVE), (None, None))


class ServePane(unittest.TestCase):
    """The loop, with the ledger, the status read, the beat and the quit mark stood in for."""
    def setUp(self):
        self.worker, self.marked = dict(LIVE), []
        for name, value in (("pane_text", lambda name, said=None, every=None: f"pane said={said}"), ("beat", lambda name: None)):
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
        code = cloud.serve_pane(NAME, every=0, out=out, key_within=lambda timeout: next(keys), rounds=rounds, **kw)
        return code, out.getvalue().split("\x1b[H\x1b[2J")[1:]

    def test_enter_opens_the_link_and_says_so(self):
        opened = []
        code, frames = self.serve(["\n", None], rounds=3, opener=lambda url: opened.append(url) or f"opened {url}",
                                  attach=lambda argv, cwd: self.fail("attached"))
        self.assertEqual((code, opened), (0, [URL]))
        self.assertEqual(frames[-1].strip(), f"pane said=opened {URL}")

    def test_enter_without_a_link_says_so_and_opens_nothing(self):
        self.worker.update(session_url=None, cloud_session=None)
        code, frames = self.serve(["\n"], rounds=2, opener=lambda url: self.fail("opened"))
        self.assertEqual(frames[-1].strip(), f"pane said={cloud.NO_LINK}")

    def test_q_quits_and_marks_it(self):
        code, frames = self.serve(["q"], opener=lambda url: self.fail("opened"))
        self.assertEqual((code, self.marked), (0, [f"cloud-pane-{NAME}.quit"]))

    def test_w_opens_the_live_view(self):
        attached = []
        self.serve(["w", None], rounds=3, attach=lambda argv, cwd: attached.append((argv[-2:], cwd)))
        self.assertEqual(attached, [(["--cloud", "session_01AbCdEf"], "/r")])

    def test_it_ends_once_the_worker_is_retired(self):
        self.worker["state"] = "retired"
        code, frames = self.serve([], opener=lambda url: self.fail("opened"))
        self.assertEqual((code, len(frames)), (0, 1))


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
