"""Archiving a cloud worker's session: what `athena retire`, `athena handover` and `athena cloud archive` ask of Claude Code's service,
and what they say when it refuses. HTTP and the sign-in are stood in for: nothing here reaches the network or the Keychain."""
import argparse
import contextlib
import io
import json
import time
from types import SimpleNamespace
from unittest import mock

from harness import Case, spawn_record

import test_handover
from athena import cli
from athena.caps import cloud, retire
from athena.caps.cloudlink import environment, web
from athena.kernel import caps, ledger, store

TOKEN, DEVICE = "claude-oauth-secret", "trusted-device-secret"
SESSION = "session_01AbCdEf"
URL = f"https://claude.ai/code/{SESSION}"
API = "https://api.anthropic.com/v1/code/sessions/cse_01AbCdEf"
ARCHIVE = ("POST", f"{API}/archive")
READ = ("GET", API)
OTHER = API.replace("/cse_", "/session_")  # the same session, by the id its link has
# What the service really answers a read with, as seen on 31 December 2026: the fields are inside `response_shape`
DONE = {"status": "active", "worker_status": "idle", "status_bucket": "completed", "connection_status": "disconnected"}
WORKING = {"status": "active", "worker_status": "running", "status_bucket": "working", "connection_status": "connected"}


class Service:
    """Claude Code's service: what it was asked, and the answer to each archive in turn (the last one again after that). `state` is what
    a read says, a list for each in turn; `within` the key it is under; `knows` the only form of id it has."""
    def __init__(self, *statuses, state=DONE, reads=200, within="response_shape", knows=""):
        self.statuses, self.reads, self.within, self.knows = list(statuses) or [200], reads, within, knows
        self.states, self.asked, self.sent = list(state) if isinstance(state, list) else [state], [], []

    def send(self, method, url, headers=None, body=None, timeout=30):
        self.asked.append((method, url))
        self.sent.append((headers, body))
        if f"/{self.knows}" not in url:
            return 404, {}, "{}"
        if method == "GET":
            state = {"id": "cse_01AbCdEf", **(self.states.pop(0) if len(self.states) > 1 else self.states[0])}
            return self.reads, {}, json.dumps({**({self.within: state} if self.within else state), "echo": headers["Authorization"]})
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if isinstance(status, Exception):
            raise status
        return status, {}, json.dumps({"error": {"message": f"no: {headers['Authorization']}"}})


class Archiving:
    """Mixed into a Case: a signed-in Mac whose calls go to `serve`'s stand-in, and everything printed kept."""
    def serve(self, *statuses, **more):
        service = Service(*statuses, **more)
        for target, name, value in ((environment, "sign_in", lambda: {"token": TOKEN, "organization": "org-1", "device": DEVICE}),
                                    (web, "send", service.send), (cloud.time, "sleep", mock.Mock())):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        return service

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue() + err.getvalue()

    def assertNoSecret(self, *texts):
        """Neither in what was said, nor in any file under the state dir: ledger, logs, status."""
        kept = [p.read_text(errors="replace") for p in self.state.rglob("*") if p.is_file()]
        for text in (*map(str, texts), *kept):
            self.assertNotIn(TOKEN, text)
            self.assertNotIn(DEVICE, text)


class Worker(Archiving, Case):
    def setUp(self):
        super().setUp()
        self.told = []
        patch = mock.patch.object(cloud, "send", lambda worker, text, timeout=None: self.told.append(text) or "sent")
        patch.start()
        self.addCleanup(patch.stop)

    def worker(self, name="c", state="done", **more):
        ledger.append("spawn", name, **{"repo": str(self.tmp), "branch": "t/c", "cloud": True, "session_url": URL, "cloud_session": SESSION, **more})
        store.write_json(store.path("workers", f"{name}.json"), {"name": name, "state": state, "ts": 1.0})


class Retire(Worker):
    def test_it_archives_the_session_once_by_its_id_and_path(self):
        self.worker()
        service = self.serve()
        code, said = self.run_cli("retire", "c")
        self.assertEqual((code, service.asked), (0, [READ, ARCHIVE]), "it was sent no stop, so whether it is at work is read first")
        headers, body = service.sent[1]
        self.assertEqual(body, "{}")
        self.assertEqual({k: headers[k] for k in ("Authorization", "anthropic-version", "anthropic-beta", "x-organization-uuid", "X-Trusted-Device-Token")},
                         {"Authorization": f"Bearer {TOKEN}", "anthropic-version": "2023-06-01", "anthropic-beta": "ccr-byoc-2025-07-29",
                          "x-organization-uuid": "org-1", "X-Trusted-Device-Token": DEVICE})
        self.assertIn(f"its cloud session is archived: {URL}", said)
        self.assertNotIn("archive it at", said)
        record = ledger.get("c")
        self.assertEqual((record["state"], record["cloud_left_running"]), ("retired", None))
        self.assertTrue(record["cloud_archived"])
        self.assertNoSecret(said)

    def test_a_working_one_is_told_to_stop_and_on_record_as_retired_before_it_is_archived(self):
        self.worker(state="working")
        service, seen = self.serve(), []
        send = service.send

        def watched(*args, **more):
            seen.append((list(self.told), ledger.get("c")["state"]))
            return send(*args, **more)
        with mock.patch.object(web, "send", watched):
            retire.retire(caps.CTX, "c")
        self.assertEqual((seen, service.asked), ([([cloud.STOP], "retired")], [ARCHIVE]))

    def test_one_that_could_not_be_told_to_stop_is_archived_only_when_it_is_not_at_work(self):
        for name, state, archived, asked in (("c", WORKING, False, [READ]), ("d", DONE, True, [READ, ARCHIVE])):
            with self.subTest(**state):
                self.worker(name, state="working")
                service = self.serve(state=state)
                with mock.patch.object(cloud, "send", side_effect=cloud.CloudError("no answer")):
                    out = retire.retire(caps.CTX, name)
                self.assertEqual((service.asked, out["archived"], ledger.get(name)["state"]), (asked, archived, "retired"))
                self.assertEqual(out["stop_failed"], "no answer")
                if not archived:
                    self.assertIn(f"(it is still working), so it is still there: archive it at {URL}", out["archive"])

    def test_one_that_reported_and_went_back_to_work_is_not_archived(self):
        self.worker()
        service = self.serve(state=WORKING)
        out = retire.retire(caps.CTX, "c")
        self.assertEqual((service.asked, out["archived"], ledger.get("c")["state"]), ([READ], False, "retired"))
        self.assertIn("it is still working", out["archive"])

    def linked(self, left, turn="done"):
        """A linked worker's link, as far as a retire goes: what its terminal's Claude is at, and its machine lets go or can't be reached."""
        self.order = []
        link = SimpleNamespace(linked=lambda worker: True, LEFT="left the tailnet", forget=lambda name: None,
                               turn=lambda worker: self.order.append("turn") or turn, leave=lambda name, worker: self.order.append("leave") or left)
        patch = mock.patch.object(cloud, "_link", lambda: link)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_linked_ones_session_is_given_time_to_stop_waiting(self):
        """Its Stop hook holds its turn open to keep the machine awake, so it reads as working until the hook sees it was let go."""
        self.worker()
        self.linked("left the tailnet; its work is in /x")
        service = self.serve(state=[WORKING, WORKING, DONE])
        self.assertTrue(retire.retire(caps.CTX, "c")["archived"])
        self.assertEqual(service.asked, [READ, READ, READ, ARCHIVE])

    def test_a_linked_one_whose_terminal_is_at_work_is_never_archived(self):
        """The session's own Claude goes idle because retire let the machine go, whatever the worker in the terminal is doing."""
        for name, state, turn, why in (("c", "done", "working", "it is still working"), ("d", "working", "working", "it is still working"),
                                       ("e", "working", None, "can't be read"), ("f", "idle", "done", "work of its own running")):
            with self.subTest(state=state, turn=turn):
                self.worker(name, state=state)
                if state == "idle":  # where a report of work in progress rests: its turn is over, and what it started goes on
                    store.write_json(store.path("workers", f"{name}.json"), {"name": name, "state": state, "report": {"status": "IN_PROGRESS"}})
                self.linked("left the tailnet; its work is in /x", turn)
                service = self.serve()
                with mock.patch.object(cloud, "send", side_effect=cloud.CloudError("no answer")):
                    out = retire.retire(caps.CTX, name)
                self.assertEqual((service.asked, out["archived"], self.order), ([], False, ["turn", "leave"]), "read before it is let go")
                self.assertIn(why, out["archive"])
                self.assertEqual(ledger.get(name)["state"], "retired")

    def test_a_linked_one_that_was_told_to_stop_is_archived_without_a_look(self):
        self.worker(state="working")
        self.linked("left the tailnet; its work is in /x", "working")
        service = self.serve()
        self.assertTrue(retire.retire(caps.CTX, "c")["archived"])
        self.assertEqual((service.asked, self.order), ([ARCHIVE], ["leave"]))

    def test_a_linked_one_that_goes_on_working_is_not_archived_and_the_wait_ends(self):
        self.worker()
        self.linked("left the tailnet; its work is in /x")
        service = self.serve(state=WORKING)
        self.assertFalse(retire.retire(caps.CTX, "c")["archived"])
        self.assertEqual(service.asked, [READ] * (1 + len(cloud.LET_GO)))

    def test_a_linked_one_that_was_not_reached_is_not_waited_for(self):
        self.worker()
        self.linked("not reached (timed out); its ephemeral node drops off by itself", None)
        service = self.serve(state=WORKING)
        self.assertFalse(retire.retire(caps.CTX, "c")["archived"])
        self.assertEqual(service.asked, [READ])
        self.worker("d")
        service = self.serve()
        self.assertTrue(retire.retire(caps.CTX, "d")["archived"], "nothing let it go, so a session that reads idle is")
        self.assertEqual(service.asked, [READ, ARCHIVE])

    def test_an_archive_that_fails_prints_the_link_and_the_retire_stands(self):
        for at, status in enumerate((401, 403, 404, 500, web.WebError("no answer from api.anthropic.com: timed out"),
                                     ValueError(f"Invalid header value b'Bearer {TOKEN}'"))):
            with self.subTest(status=str(status)):
                name = f"c{at}"
                self.worker(name)
                service = self.serve(status)
                code, said = self.run_cli("retire", name)
                self.assertEqual((code, service.asked), (0, [READ, ARCHIVE] + [("POST", f"{OTHER}/archive")] * (status == 404)))
                self.assertIn(f"archive it at {URL} (its menu, Archive), or later with: athena cloud archive {name}", said)
                record = ledger.get(name)
                self.assertEqual((record["state"], record["cloud_left_running"], record.get("cloud_archived")), ("retired", URL, None))
                self.assertNoSecret(said)

    def test_a_mac_that_is_not_signed_in_prints_the_link_too(self):
        self.worker()
        code, said = self.run_cli("retire", "c")
        self.assertEqual((code, ledger.get("c")["state"]), (0, "retired"))
        self.assertIn(f"(Claude Code is not signed in here with a claude.ai account), so it is still there: archive it at {URL}", said)

    def test_a_409_is_tried_again_twice_and_only_a_200_is_archived(self):
        self.worker()
        service = self.serve(409, 200)
        self.assertTrue(retire.retire(caps.CTX, "c")["archived"])
        self.assertEqual(service.asked, [READ] + [ARCHIVE] * 2)
        self.worker("d")
        service = self.serve(409)
        self.assertFalse(retire.retire(caps.CTX, "d")["archived"])
        self.assertEqual(service.asked, [READ] + [ARCHIVE] * 3)

    def test_a_session_that_was_never_on_record_asks_nothing(self):
        self.worker(session_url=None, cloud_session=None)
        service = self.serve()
        self.assertIn("archive it at claude.ai/code", retire.retire(caps.CTX, "c")["archive"])
        self.assertEqual(service.asked, [])

    def test_a_local_worker_never_calls_it(self):
        service = self.serve()
        repo = self.repo()
        spawn_record("local", repo, repo, branch="t/local", worktree_made=False)
        retire.retire(caps.CTX, "local", force=True, keep_worktree=True)
        self.assertEqual((ledger.get("local")["state"], service.asked), ("retired", []))


class Command(Worker):
    def test_by_a_retired_workers_name(self):
        self.worker()
        ledger.append("retire", "c", removed=False, cloud_left_running=URL)
        service = self.serve()
        code, said = self.run_cli("cloud", "archive", "c")
        self.assertEqual((code, service.asked, said), (0, [READ, ARCHIVE], f"archived: {URL}\n"))
        self.assertTrue(ledger.get("c")["cloud_archived"])
        self.assertNoSecret(said)

    def test_by_the_name_of_one_handed_over_to_this_mac(self):
        self.worker("c", cloud=None, session_url=None, cloud_session=None, from_cloud={"session_url": URL, "cloud_session": SESSION})
        service = self.serve()
        self.assertEqual(self.run_cli("cloud", "archive", "c")[0], 0)
        self.assertEqual(service.asked, [READ, ARCHIVE])

    def test_by_session_id_or_link(self):
        for what in (SESSION, "cse_01AbCdEf", URL, f"{URL}?from=cli&m=0"):
            with self.subTest(what=what):
                service = self.serve()
                self.assertEqual(self.run_cli("cloud", "archive", what), (0, f"archived: {URL}\n"))
                self.assertEqual(service.asked, [READ, ARCHIVE])

    def test_a_live_workers_session_is_refused_by_name_and_by_id(self):
        self.worker(state="working")
        service = self.serve()
        for what in ("c", SESSION, "cse_01AbCdEf", URL):
            code, said = self.run_cli("cloud", "archive", what)
            self.assertNotEqual(code, 0)
            self.assertIn("athena retire c", said)
        self.assertEqual(service.asked, [])

    def test_a_session_at_work_or_that_cant_be_read_is_refused(self):
        for more, why in (({"state": WORKING}, "still working"),
                          ({"state": {**DONE, "worker_status": "requires_action"}}, "still working"),
                          ({"state": {**DONE, "status_bucket": "working"}}, "still working"),
                          ({"state": {**WORKING, "status_bucket": None}, "within": "session"}, "still working"),
                          ({"state": WORKING, "within": None}, "still working"),
                          ({"state": {}}, "can't be read"), ({"state": {"status": "active"}}, "can't be read"), ({"reads": 500}, "can't be read")):
            with self.subTest(**more):
                service = self.serve(**more)
                code, said = self.run_cli("cloud", "archive", SESSION)
                self.assertNotEqual(code, 0)
                self.assertIn(why, said)
                self.assertIn(f"archive it at {URL}", said)
                self.assertEqual(service.asked, [READ])
                self.assertNoSecret(said)

    def test_the_fields_are_read_wherever_the_answer_has_them(self):
        for within in ("response_shape", "session", None):
            with self.subTest(within=within):
                service = self.serve(within=within)
                self.assertEqual(self.run_cli("cloud", "archive", SESSION), (0, f"archived: {URL}\n"))
                self.assertEqual(service.asked, [READ, ARCHIVE])

    def test_a_404_is_asked_once_more_by_the_id_of_the_link(self):
        service = self.serve(knows="session_")
        self.assertEqual(self.run_cli("cloud", "archive", SESSION), (0, f"archived: {URL}\n"))
        self.assertEqual(service.asked, [READ, ("GET", OTHER), ARCHIVE, ("POST", f"{OTHER}/archive")])
        service = self.serve(knows="neither")
        code, said = self.run_cli("cloud", "archive", SESSION)
        self.assertNotEqual(code, 0)
        self.assertIn("can't be read (Claude Code's service answered 404)", said)
        self.assertEqual(service.asked, [READ, ("GET", OTHER)])

    def test_one_that_is_archived_already_is_left(self):
        service = self.serve(state={"status": "archived"})
        self.assertEqual(self.run_cli("cloud", "archive", SESSION), (0, f"archived: {URL}\n"))
        self.assertEqual(service.asked, [READ])

    def test_a_failure_prints_the_link(self):
        self.serve(500)
        code, said = self.run_cli("cloud", "archive", SESSION)
        self.assertNotEqual(code, 0)
        self.assertIn(f"archive it at {URL}", said)
        self.assertNoSecret(said)

    def test_what_names_no_session_is_refused_before_anything_is_asked(self):
        service = self.serve()
        spawn_record("local", self.tmp, self.tmp)
        for what in ("nobody", "local", "session_../../x", "https://example.com/session_01AbCdEf"):
            self.assertNotEqual(self.run_cli("cloud", "archive", what)[0], 0, what)
        self.assertEqual(service.asked, [])


class Handover(Archiving, test_handover.Handover):
    def test_it_archives_once_the_local_worker_is_running(self):
        service = self.serve()
        running, send = [], service.send

        def watched(*args, **more):
            running.append((len(self.begun), bool(ledger.get(test_handover.NAME).get("cloud"))))
            return send(*args, **more)
        with mock.patch.object(web, "send", watched):
            out, lines = self.hand()
        session = test_handover.SESSION.replace("session_", "cse_")
        self.assertEqual(service.asked, [("POST", f"https://api.anthropic.com/v1/code/sessions/{session}/archive")])
        self.assertEqual(running, [(1, False)], "the local worker had started, and the ledger says it is local")
        self.assertTrue(out["archived"])
        self.assertEqual(lines[-1], f"7. its cloud session is archived: {test_handover.URL}")
        self.assertNoSecret(out, lines)

    def test_one_that_fails_prints_the_link_and_the_handover_stands(self):
        self.serve(500)
        out, lines = self.hand()
        self.assertFalse(out["archived"])
        self.assertIn(f"archive it at {test_handover.URL}", lines[-1])
        self.assertFalse(ledger.get(test_handover.NAME).get("cloud"))

    def test_a_local_one_still_at_a_prompt_leaves_the_session(self):
        service = self.serve()
        give = caps.get("spawn").give_goal
        with mock.patch.object(caps.get("spawn"), "give_goal", lambda *a, **k: {**give(*a, **k), "pending": True}):
            out, _ = self.hand()
        self.assertEqual((service.asked, out["archived"]), ([], False))
        self.assertIn("not running yet", out["archive"])

    def test_a_handover_that_fails_archives_nothing(self):
        service = self.serve()
        self.obeys = False
        with self.assertRaises(cloud.UserError):
            self.hand()
        self.assertEqual(service.asked, [])


class SignIn(Case):
    def test_the_trusted_device_token_comes_with_it_where_there_is_one(self):
        (self.home / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationUuid": "org-1"}}))
        held = {"claudeAiOauth": {"accessToken": "t", "expiresAt": (time.time() + 60) * 1000}, "trustedDeviceToken": "d"}
        with mock.patch.object(environment.world, "run", return_value=SimpleNamespace(stdout=json.dumps(held), returncode=0)):
            self.assertEqual(environment.sign_in(), {"token": "t", "organization": "org-1", "device": "d"})
