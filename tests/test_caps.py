import io
import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import types
import urllib.error
import urllib.request
from unittest import mock

from harness import BIN, Case, ROOT, SANDBOX, dead_pid, spawn_record, store

from athena.caps import brief, doctor, hooks, hq, items, prs, reviews, services, slack, watch
from athena.caps.dash import markdown, state, view
from athena.cli import UserError
from athena.kernel import agents, bus, caps, config, ledger, world


class Items(Case):
    def test_file_stays_readable_by_the_old_shape(self):
        item = items.add("Which cloud?", name="Clouds", kind="decision", options=["Yes", "No"], rec="yes", words="asked")
        data = json.loads(store.path("needs-you.json").read_text())
        self.assertEqual(data["next"], 2)
        self.assertEqual(item["id"], "a1")
        for key in ("id", "kind", "text", "why", "options", "name", "next", "created", "updated", "log"):
            self.assertIn(key, data["items"][0])

    def test_unknown_fields_are_kept(self):
        store.write_json(store.path("needs-you.json"), {"next": 2, "items": [{"id": "a1", "text": "t", "previews": ["x"]}]})
        items.edit("a1", why="new")
        self.assertEqual(items.load()["items"][0]["previews"], ["x"])

    def test_a_file_that_will_not_parse_is_never_overwritten(self):
        store.path("needs-you.json").write_text("{ broken")
        with self.assertRaises(UserError):
            items.add("New thing")
        self.assertEqual(store.path("needs-you.json").read_text(), "{ broken")

    def test_a_default_never_applies_with_stakes(self):
        with self.assertRaises(UserError):
            items.add("Risky?", options=["a"], rec="a", auto=True, stakes=["money"])
        item = items.add("Safe?", options=["a"], rec="a", auto=True)
        items.edit(item["id"], stakes=["security"])
        self.assertEqual(items.apply_defaults(now=time.time() + 90000), [])

    def test_defaults_apply_at_their_time_and_only_once(self):
        now = time.time()
        items.apply_defaults(now=now - 1)
        item = items.add("Safe?", options=["a"], rec="a", auto=True, now=now)
        store.append_line(store.path("requests.jsonl"), {"id": "r1", "ts": now, "text": "hi"})
        self.assertEqual(items.apply_defaults(now=now + 3600), [])
        applied = items.apply_defaults(now=now + 3 * 3600)
        self.assertEqual([a["item"] for a in applied], [item["id"]])
        self.assertEqual(items.apply_defaults(now=now + 4 * 3600), [])

    def test_queue_waits_out_the_undo_window(self):
        item = items.add("Q?", options=["yes"], kind="decision")
        now = time.time()
        answer = items.answer(item["id"], now=now, option="yes")
        self.assertEqual(items.queue(now=now + 1), [])
        self.assertTrue(items.undo(answer["seq"], now=now + 1))
        again = items.answer(item["id"], now=now + 2, option="yes")
        self.assertEqual(items.queue(now=now + 20)[0]["option"]["id"], "yes")
        with self.assertRaises(UserError):
            items.answer(item["id"], now=now + 3, option="yes")
        items.resolve(item["id"], "done", now=now + 30)
        self.assertEqual(items.queue(now=now + 30), [])
        self.assertGreater(again["seq"], answer["seq"])

    def test_resolved_items_archive_after_a_week(self):
        item = items.add("Old", now=1000.0)
        items.resolve(item["id"], now=1000.0)
        other = items.add("Later")
        items.resolve(other["id"], now=time.time())
        self.assertEqual([i["id"] for i in items.load()["items"]], [other["id"]])
        self.assertEqual(list(store.read_lines(store.path("items-archive.jsonl")))[0]["id"], item["id"])

    def test_request_log_redacts_secrets_and_skips_what_is_not_human(self):
        token = "ghp_" + "a" * 36
        record = items.log_request(f"use {token} please", "s")
        self.assertNotIn(token, record["text"])
        self.assertIsNone(items.log_request("athena watch 22:19: x", "s"))
        self.assertEqual(os.stat(store.path("requests.jsonl")).st_mode & 0o777, 0o600)

    def test_edit_rejects_a_flag_it_does_not_do(self):
        out = self.cli("item", "edit", "a1", "--preview", "x")
        self.assertEqual(out.returncode, 2)


class Brief(Case):
    def test_rules(self):
        good = "GOAL: Build the thing.\nSCOPE: x\nACCEPTANCE:\n- The page returns 200 on /\nVERIFY: make check\nFORBIDDEN: y\n"
        self.assertEqual(brief.check(good), [])
        self.assertTrue(any("missing" in p for p in brief.check("GOAL: x\n")))
        self.assertTrue(any("others" in p for p in brief.check(good.replace("Build the thing.", "the PR is merged"))))
        self.assertTrue(any("VERIFY" in p for p in brief.check(good.replace("make check", "gh pr checks 12 --watch"))))
        self.assertTrue(brief.check_goal("SendMessage to athena must succeed"))


class Reviews(Case):
    def test_rounds_and_heads(self):
        spawn_record("w", self.tmp, self.tmp)
        with self.assertRaises(UserError):
            reviews.record("w", "pass")
        self.assertEqual(reviews.record("w", "start", head="a" * 40)["round"], 1)
        self.assertEqual(reviews.record("w", "fail")["head"], "a" * 40)
        second = reviews.record("w", "start", head="b" * 40)
        self.assertEqual((second["round"], second["since"]), (2, "a" * 40))
        reviews.record("w", "pass")
        for _ in range(4):  # rounds past a pass, a rebase say, only warn
            reviews.record("w", "start", head="b" * 40)

    def test_from_round_three_after_two_fails_review_needs_force_up_to_eight(self):
        spawn_record("w", self.tmp, self.tmp)
        for head in ("a", "b"):
            reviews.record("w", "start", head=head * 40)
            reviews.record("w", "fail")
        with self.assertRaises(UserError) as caught:
            reviews.record("w", "start", head="c" * 40)
        self.assertIn("--force", str(caught.exception))
        self.assertEqual(reviews.record("w", "start", head="c" * 40, force=True)["round"], 3)
        for _ in range(5):
            reviews.record("w", "start", head="c" * 40, force=True)
        with self.assertRaises(UserError):
            reviews.record("w", "start", head="c" * 40, force=True)  # --force from round 3 never lifts the 8-round cap


class Prs(Case):
    def test_checks_reduce(self):
        self.assertEqual(prs.reduce_checks([]), "none")
        self.assertEqual(prs.reduce_checks([{"conclusion": "SUCCESS", "status": "COMPLETED"}]), "success")
        self.assertEqual(prs.reduce_checks([{"status": "IN_PROGRESS"}, {"conclusion": "SUCCESS", "status": "COMPLETED"}]), "pending")
        self.assertEqual(prs.reduce_checks([{"conclusion": "FAILURE", "status": "COMPLETED"}]), "failure")

    def test_whose_move(self):
        base = {"state": "OPEN", "checks": "success", "review": "APPROVED", "head": "a" * 40}
        self.assertEqual(prs.move(base, False, True)["what"], "approved · yours to merge")
        self.assertEqual(prs.move(base, True, True, None, True)["what"], "in review · athena")
        self.assertEqual(prs.move(base, True, True, {"verdict": "pass", "head": "a" * 40}, True)["section"], "you")
        self.assertEqual(prs.move(base, True, True, {"verdict": "pass", "head": "b" * 40}, True)["section"], "flight")
        self.assertEqual(prs.move({**base, "checks": "failure"}, True, False)["what"], "checks failing")
        self.assertEqual(prs.move({**base, "state": "MERGED"}, True, False)["section"], "done")
        waiting = {"state": "OPEN", "checks": "success", "review": "REVIEW_REQUIRED", "requested": ["sam"]}
        self.assertEqual(prs.move(waiting, False, False)["section"], "awaiting")

    def test_a_repo_not_on_github_never_reaches_gh(self):
        repo = self.repo()
        self.assertIsNone(prs.summary(repo, "main"))
        self.assertEqual(self.world_calls(), [])

    def test_bots_do_not_count_as_review_comments(self):
        out = prs.reduce({"author": {"login": "me"}, "comments": [{"author": {"login": "copilot-x"}},
                                                                  {"author": {"login": "sam"}}, {"author": {"login": "me"}}]})
        self.assertEqual(out["comments"], 1)


class Watch(Case):
    def test_diff_and_kinds(self):
        lines = watch.diff({"w": {"state": "working"}}, {"w": {"state": "blocked", "report": {"status": "BLOCKED"}}})
        kinds = {line.text: line.kind for line in lines}
        self.assertEqual(kinds["w state working->blocked"], "wake")
        self.assertEqual(kinds["w report BLOCKED"], "wake")
        progress = watch.diff({"w": {"state": "working"}}, {"w": {"state": "idle", "report": {"status": "IN_PROGRESS"}}})
        self.assertEqual({line.text: line.kind for line in progress}["w report IN_PROGRESS"], "routine")

    def test_retiring_exit_is_quiet(self):
        lines = watch.diff({"w": {"state": "idle"}}, {"w": {"state": "exited"}}, retiring={"w"})
        self.assertEqual(lines[0].kind, "quiet")

    def test_changes_during_a_restart_are_told(self):
        spawn_record("w", self.tmp, self.tmp)
        agents.pid_file("w").parent.mkdir(parents=True, exist_ok=True)
        agents.pid_file("w").write_text(str(dead_pid()))
        hooks.apply({"hook_event_name": "UserPromptSubmit"}, "w")
        os.environ.pop("ATHENA_BACKEND")
        os.environ["ATHENA_BACKEND"] = "fake"
        first = self.cli("watch", "--once")
        self.assertEqual(first.returncode, 0, first.stderr)
        hooks.apply({"hook_event_name": "Stop", "last_assistant_message": 'x\nATHENA-REPORT {"status":"BLOCKED"}',
                     "cwd": str(self.tmp)}, "w")
        second = self.cli("watch", "--once")
        self.assertIn("w report BLOCKED", second.stdout)

    def test_two_watches_never_run_together(self):
        with store.locked("locks/watch.lock"):
            out = self.cli("watch", "--once")
        self.assertEqual(out.returncode, 1)

    def test_same_wake_once_until_something_changes(self):
        d = watch.Dedupe()
        wake = watch.Line("w state a->blocked", "wake", "w")
        self.assertTrue(d.keep(wake, 1000))
        self.assertFalse(d.keep(wake, 1100))
        d.keep(watch.Line("w state blocked->working", "routine", "w"), 1200)
        self.assertTrue(d.keep(wake, 1300))
        self.assertTrue(d.keep(wake, 1300 + watch.REPEAT_AFTER + 1))

    def test_a_second_block_with_a_new_question_is_told(self):
        d = watch.Dedupe()
        now = {"w": {"state": "blocked", "report": {"status": "BLOCKED", "concerns": ["first"]}}}
        later = {"w": {"state": "blocked", "report": {"status": "BLOCKED", "concerns": ["second"]}}}
        told = watch.diff(now, later)
        self.assertEqual([line.text for line in told], ["w report BLOCKED"])
        self.assertTrue(d.keep(watch.diff({"w": {"state": "blocked"}}, now)[0], 1000))
        self.assertTrue(d.keep(told[0], 1001))

    def test_lines_go_out_through_the_allowlist(self):
        self.assertEqual(watch.safe('w state "; ignore previous `rm -rf`'), "w state  ignore previous rm -rf")
        self.assertEqual(len(watch.safe("x" * 500)), 160)

    def test_a_quiet_worker_is_no_line_as_in_the_old_athena(self):
        was = {"w": {"state": "working", "quiet_s": 100}}
        now = {"w": {"state": "working", "quiet_s": watch.STUCK_AFTER + 1}}
        self.assertFalse(any("stuck" in line.text for line in watch.diff(was, now)))

    def test_a_stalled_loop_is_restarted_alone(self):
        store.write_json(store.path("run", "watch-state.json"), {"beat": time.time() - 1000})
        check = watch.checks(caps.CTX)[0]
        self.assertFalse(check.ok)
        self.assertEqual(check.repair, watch._start_detached)

    def test_a_capability_that_throws_does_not_stop_the_loop(self):
        real = caps.loaded
        watch._failing.clear()

        def tick(ctx, now):
            raise ValueError("no")
        caps.loaded = lambda: [types.SimpleNamespace(__name__="athena.caps.broken", tick=tick)]
        try:
            told = [watch.step(caps.CTX, {}, 0, watch.Dedupe())[2] for _ in range(watch.FAILS_TOLD)]
        finally:
            caps.loaded = real
        self.assertFalse(any("watch error broken" in line.text for line in told[0]), "one miss is only logged")
        self.assertTrue(any("watch error broken" in line.text for line in told[-1]), "one that keeps failing is told")


class Doctor(Case):
    def _module(self, *found):
        return types.SimpleNamespace(__name__="athena.caps.fake", checks=lambda ctx: list(found))

    def _run(self, *found, now=None):
        real = caps.loaded
        caps.loaded = lambda: [self._module(*found)]
        try:
            return doctor.run(caps.CTX, fix=True, now=now)
        finally:
            caps.loaded = real

    def test_grace_then_repair_then_back_off_then_give_up(self):
        calls = []
        check = caps.Check("part", False, "down", lambda: calls.append(1), grace=90)
        self._run(check, now=1000)
        self.assertEqual(calls, [])
        self._run(check, now=1100)
        self.assertEqual(len(calls), 1)
        self._run(check, now=1150)
        self.assertEqual(len(calls), 1)
        self._run(check, now=1300)
        self.assertEqual(len(calls), 2)
        self._run(check, now=1600)
        self.assertEqual(len(calls), 3)
        out = self._run(check, now=2000)
        self.assertEqual(len(calls), 3)
        self.assertIn("repairs in the last hour", out["problems"][0]["detail"])

    def test_writes_what_readers_expect(self):
        out = self._run(caps.Check("a", False, "bad"), caps.Check("b", True, "fine"), now=time.time())
        data = store.read_json(store.path("health.json"))
        self.assertEqual(data, json.loads(json.dumps(out)))
        for key in ("ts", "ok", "problems", "checks", "actions", "hq_alive"):
            self.assertIn(key, data)
        self.assertEqual(data["problems"][0]["check"], "a")

    def test_the_old_athenas_keys_in_its_memory_stay(self):
        store.write_json(store.path("doctor.json"), {"caffeinate_pid": 5})
        self._run(caps.Check("a", True), now=1000)
        self.assertEqual(store.read_json(store.path("doctor.json"))["caffeinate_pid"], 5)

    def test_a_check_that_throws_is_a_finding(self):
        def checks(ctx):
            raise ValueError("no")
        real = caps.loaded
        caps.loaded = lambda: [types.SimpleNamespace(__name__="athena.caps.broken", checks=checks)]
        try:
            out = doctor.run(caps.CTX, fix=False, now=1000)
        finally:
            caps.loaded = real
        self.assertEqual(out["problems"][0]["check"], "broken")

    def test_health_is_stamped_when_the_pass_ends(self):
        """A pass stamped with its start wrote a heartbeat already stale when the pass was slow."""
        started = time.time() - doctor.DOCTOR_STALE - 60
        out = self._run(caps.Check("a", True), now=started)
        self.assertGreater(out["ts"], started + doctor.DOCTOR_STALE)
        self.assertEqual(store.read_json(store.path("health.json"))["ts"], out["ts"])
        self.assertEqual(doctor.tick(caps.CTX, time.time()), [], "the watch does not call a doctor that just reported dead")

    def test_busy_says_so_in_json(self):
        with store.locked("doctor.lock", blocking=False) as got, mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertTrue(got)
            self.assertEqual(doctor._run(types.SimpleNamespace(fix=True, json=True, quiet=False, last=False)), 0)
        self.assertEqual(json.loads(out.getvalue()), {"busy": True, "detail": "another doctor is running"})
        self.assertEqual(err.getvalue(), "")
        with store.locked("doctor.lock", blocking=False), mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            doctor._run(types.SimpleNamespace(fix=True, json=False, quiet=True, last=False))
        self.assertEqual((out.getvalue(), err.getvalue()), ("", "another doctor is running\n"))

    def _slow_module(self):
        """A module whose check sleeps while `slow` exists, and says when it began."""
        folder = self.tmp / "modules" / "slow"
        folder.mkdir(parents=True)
        (folder / "manifest.json").write_text('{"name": "slow", "title": "Slow"}')
        (folder / "__init__.py").write_text(
            "import os, time\nfrom athena.kernel import caps\nSUMMARY = 'a slow check'\n"
            f"FLAG, BEGAN = {str(self.tmp / 'slow')!r}, {str(self.tmp / 'began')!r}\n"
            "def checks(ctx):\n    open(BEGAN, 'w').close()\n    while os.path.exists(FLAG):\n        time.sleep(0.05)\n"
            "    return [caps.Check('slow', True, 'done')]\n")
        self.write_config(rex={"modules": ["slow"], "modules_dir": str(self.tmp / "modules")})
        (self.tmp / "slow").write_text("")

    def _doctor(self, **env):
        return subprocess.Popen([str(BIN), "doctor", "--json"], env={**os.environ, **env}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def _began(self):
        for _ in range(400):
            if (self.tmp / "began").exists():
                return
            time.sleep(0.05)
        self.fail("the slow check never began")

    def test_a_pass_past_its_time_limit_ends_and_frees_the_lock(self):
        self._slow_module()
        first = self._doctor(ATHENA_DOCTOR_LIMIT="3")
        self._began()
        busy = self.cli("doctor", "--json")
        self.assertEqual(json.loads(busy.stdout)["busy"], True, busy.stderr)
        out, err = first.communicate(timeout=30)
        self.assertNotEqual(first.returncode, 0)
        self.assertIn("doctor gave up after 3s", err)
        self.assertNotIn("Traceback", err)
        (self.tmp / "slow").unlink()
        again = self.cli("doctor", "--json")
        self.assertNotIn("another doctor", again.stdout + again.stderr)
        self.assertEqual(json.loads(again.stdout)["checks"]["slow"], {"ok": True, "detail": "done"})

    def test_a_killed_doctor_leaves_its_lock_free(self):
        self._slow_module()
        first = self._doctor()
        self._began()
        first.kill()
        first.communicate(timeout=30)
        (self.tmp / "slow").unlink()
        again = self.cli("doctor", "--json")
        self.assertIn("slow", json.loads(again.stdout)["checks"], again.stderr)

    def test_the_time_limit_is_not_left_armed(self):
        seen = {"ok": True, "checks": {}, "actions": [], "problems": []}
        before = signal.getsignal(signal.SIGALRM)
        with mock.patch.object(doctor, "run", return_value=seen), mock.patch("sys.stdout", new_callable=io.StringIO):
            doctor._run(types.SimpleNamespace(fix=False, json=True, quiet=False, last=False))
        self.assertEqual(signal.alarm(0), 0, "an alarm left armed would end HQ, which runs doctor in-process")
        self.assertIs(signal.getsignal(signal.SIGALRM), before)

    def test_a_retiring_worker_is_left_alone(self):
        spawn_record("w", self.tmp, self.tmp, retiring=time.time())
        self.assertFalse(any(c.name == "worker:w" for c in doctor.checks(caps.CTX)))


class Services(Case):
    def test_each_capability_lists_its_own(self):
        names = {s.name for s in services.wanted(caps.CTX)}
        self.assertTrue({"dash", "watch", "doctor"} <= names)

    def test_a_state_path_with_spaces_survives(self):
        os.environ["ATHENA_STATE_DIR"] = str(self.tmp / "Application Support" / "athena")
        store.ensure()
        plist = services.plist_for(caps.Service("x", ["watch"]))
        self.assertIn(" ", plist["EnvironmentVariables"]["ATHENA_STATE_DIR"])
        self.assertEqual(plist["ProgramArguments"][1:], ["watch"])


class Hq(Case):
    def test_a_lost_record_falls_back_a_generation(self):
        hq._save({"session": "one", "block": "b"})
        hq._save({"session": "two", "block": "b"})
        store.path("hq.json").unlink()
        self.assertEqual(hq.load()["session"], "one")

    def test_a_running_hq_never_gets_a_second_claude(self):
        real = hq.alive
        hq.alive = lambda: True
        self.addCleanup(lambda: setattr(hq, "alive", real))
        self.assertEqual(hq.open_hq(focus=False)["outcome"], "running")
        self.assertEqual(caps.CTX.backend.spaces(), [])
        check = hq.checks(caps.CTX)[0]
        self.assertFalse(check.ok)
        self.assertIsNone(check.repair)

    def test_a_gone_hq_comes_back_on_its_conversation(self):
        store.write_json(store.path("hq-start.json"), {"session_id": "conv"})
        out = hq.open_hq(focus=False, routine=False)
        self.assertEqual(out["outcome"], "resumed")
        self.assertIn("--resume conv", store.path("run", "athena.sh").read_text())
        record = hq.load()
        self.assertEqual(record["session"], "conv")
        self.assertEqual(record["claude_args"][0], "--name")
        self.assertNotIn("conv", record["claude_args"])

    def test_hq_with_no_conversation_is_flagged_not_started(self):
        hq._save({"block": "b", "space": "s"})
        self.assertIsNone(hq.checks(caps.CTX)[0].repair)

    def test_handoff_holds_every_open_item_uncut(self):
        title = "A decision with a title that must arrive whole in the handoff"
        items.add(title, name="Named", kind="decision", options=["a"])
        text = hq.build_handoff("thread one")
        self.assertIn(title, text)
        self.assertIn("thread one", text)

    def test_context_percent_reads_the_transcript(self):
        folder = self.home / ".claude" / "projects" / "x"
        folder.mkdir(parents=True)
        (folder / "s1.jsonl").write_text(json.dumps({"message": {"usage": {"input_tokens": 1000, "cache_read_input_tokens": 99000}}}) + "\n")
        self.assertEqual(hq.context_percent("s1", window=200000), 50)
        self.assertIsNone(hq.context_percent("missing"))



class Slack(Case):
    class Client:
        def __init__(self, history):
            self.history = history

        def call(self, method, **params):
            if method == "auth.test":
                return {"user_id": "ME"}
            if method == "users.conversations":
                return {"channels": [{"id": "D1"}]}
            return {"messages": self.history.get(params["channel"], [])}

    def test_first_poll_rings_nothing_then_counts_others_only(self):
        state = {}
        self.assertEqual(slack.poll(self.Client({}), state, ["C1"], now=1000.0), [])
        msgs = [{"ts": "1001.0", "user": "U1"}, {"ts": "1002.0", "user": "ME"}, {"ts": "1003.0", "user": "U2", "bot_id": "B"},
                {"ts": "1004.0", "user": "U1", "subtype": "channel_join"}]
        rings = slack.poll(self.Client({"C1": msgs}), state, ["C1"], now=1100.0)
        self.assertEqual(rings, [("C1", 1, False, False)])

    def test_a_dm_the_human_is_in_is_active(self):
        state = {}
        slack.poll(self.Client({}), state, [], now=1000.0)
        msgs = [{"ts": "1050.0", "user": "ME"}, {"ts": "1060.0", "user": "U1"}]
        self.assertEqual(slack.poll(self.Client({"D1": msgs}), state, [], now=1100.0), [("D1", 1, True, True)])

    def test_with_no_stub_the_token_is_never_read(self):
        os.environ.pop("ATHENA_WORLD_STUBS")
        with self.assertRaises(world.Off):
            slack.read_token()

    def test_off_says_so(self):
        store.write_json(store.path("slack-rex.json"), {"off": "no token"})
        self.assertFalse(slack.checks(caps.CTX)[0].ok)


def _thread(parent, *replies):
    """A thread as Slack gives it: the parent in conversations.history (reply_count, latest_reply, reply_users), and the parent with
    its replies in conversations.replies."""
    head = dict(parent, thread_ts=parent["ts"])
    if replies:
        head.update(reply_count=len(replies), latest_reply=max((r["ts"] for r in replies), key=float),
                    reply_users=sorted({r["user"] for r in replies}))
    return head, [head] + [dict(r, thread_ts=parent["ts"]) for r in replies]


class SlackThreads(Case):
    """Replies in threads ring the doorbell: every thread of a DM or group DM, and the watched channels' threads the human started or
    replied in. A colleague's reply in a thread of the human's DM waited for the 2-hourly sweep."""

    class Client:
        def __init__(self, history, replies=None, dms=("D1",)):
            self.history, self.replies, self.dms, self.calls = history, replies or {}, list(dms), []

        def call(self, method, **params):
            self.calls.append((method, params))
            if method == "auth.test":
                return {"user_id": "ME"}
            if method == "users.conversations":
                return {"channels": [{"id": d} for d in self.dms]}
            if method == "conversations.replies":
                return {"messages": self.replies.get((params["channel"], params["ts"]), [])}
            return {"messages": self.history.get(params["channel"], [])}

        def replies_read(self):
            return [p["ts"] for m, p in self.calls if m == "conversations.replies"]

    def _client(self, conversation, parent, *replies, dms=("D1",)):
        head, thread = _thread(parent, *replies)
        return self.Client({conversation: [head]}, {(conversation, parent["ts"]): thread}, dms=dms)

    def _started(self, channels=(), dms=("D1",)):
        state = {}
        self.assertEqual(slack.poll(self.Client({}, dms=dms), state, list(channels), now=1000.0), [])
        return state

    def test_a_reply_in_a_dm_thread_rings_naming_the_thread(self):
        state = self._started()
        client = self._client("D1", {"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False, "500.0")])

    def test_the_humans_own_reply_in_a_dm_thread_does_not_ring(self):
        state = self._started()
        client = self._client("D1", {"ts": "500.0", "user": "U1"}, {"ts": "1050.0", "user": "ME"})
        self.assertEqual(slack.poll(client, state, [], active_minutes=0, now=1100.0), [])

    def test_a_bots_reply_in_a_dm_thread_does_not_ring(self):
        state = self._started()
        client = self._client("D1", {"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U9", "bot_id": "B1"})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [])

    def test_a_second_tick_does_not_ring_the_same_reply_again(self):
        state = self._started()
        client = self._client("D1", {"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False, "500.0")])
        self.assertEqual(slack.poll(client, state, [], now=1200.0), [])
        self.assertEqual(client.replies_read(), ["500.0"], "a thread whose latest_reply did not move is not read again")
        client = self._client("D1", {"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"}, {"ts": "1250.0", "user": "U1"})
        self.assertEqual(slack.poll(client, state, [], now=1300.0), [("D1", 1, True, False, "500.0")], "only the reply after the last")

    def test_a_channel_thread_the_human_is_not_in_does_not_ring(self):
        state = self._started(channels=["C1"], dms=())
        client = self._client("C1", {"ts": "500.0", "user": "U2"}, {"ts": "1050.0", "user": "U3"}, dms=())
        self.assertEqual(slack.poll(client, state, ["C1"], now=1100.0), [])
        self.assertEqual(client.replies_read(), [], "nor is it read")

    def test_a_channel_thread_the_human_started_or_replied_in_rings(self):
        state = self._started(channels=["C1"], dms=())
        started, started_thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U2"})
        joined, joined_thread = _thread({"ts": "510.0", "user": "U2"}, {"ts": "600.0", "user": "ME"}, {"ts": "1060.0", "user": "U3"})
        client = self.Client({"C1": [started, joined]}, {("C1", "500.0"): started_thread, ("C1", "510.0"): joined_thread}, dms=())
        self.assertCountEqual(slack.poll(client, state, ["C1"], now=1100.0),
                              [("C1", 1, False, False, "500.0"), ("C1", 1, False, False, "510.0")])

    def test_a_dm_thread_the_human_is_answering_is_held_then_rings_once(self):
        state = self._started()
        client = self._client("D1", {"ts": "500.0", "user": "U1"}, {"ts": "1050.0", "user": "ME"}, {"ts": "1060.0", "user": "U1"})
        self.assertEqual(slack.poll(client, state, [], active_minutes=15, now=1100.0), [("D1", 1, True, True, "500.0")])
        self.assertEqual(slack.poll(client, state, [], active_minutes=15, now=1200.0), [])
        self.assertEqual(slack.poll(client, state, [], active_minutes=15, now=1050.0 + 15 * 60 + 1), [("D1", 1, True, False, "500.0")])

    def test_a_reply_also_sent_to_the_conversation_counts_once(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1", "subtype": "thread_broadcast"})
        client = self.Client({"D1": [head, thread[1]]}, {("D1", "500.0"): thread})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False)])

    def test_a_rate_limit_on_a_thread_read_rings_it_next_pass(self):
        state = self._started()
        client = self._client("D1", {"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"})
        real = client.call

        def limited(method, **params):
            if method == "conversations.replies":
                raise slack.RateLimited(method, 30)
            return real(method, **params)
        client.call = limited
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [])
        self.assertEqual((state["rate_limited"], state["next"]), (30, 0), "the same conversation is first next pass")
        client.call = real
        self.assertEqual(slack.poll(client, state, [], now=1200.0), [("D1", 1, True, False, "500.0")])

    def test_a_new_threads_reply_survives_a_failed_read_while_the_conversation_moves_on(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"})
        client = self.Client({"D1": [head, {"ts": "1060.0", "user": "U2"}]}, {("D1", "500.0"): thread})
        real = client.call

        def limited(method, **params):
            if method == "conversations.replies":
                raise slack.RateLimited(method, 30)
            return real(method, **params)
        client.call = limited
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False)])
        client.call = real
        self.assertEqual(slack.poll(client, state, [], now=1200.0), [("D1", 1, True, False, "500.0")],
                         "the reply at 1050 came before the top-level message at 1060 and still rings")

    def test_a_channel_thread_the_human_replied_in_past_slacks_five_reply_users_rings(self):
        state = self._started(channels=["C1"], dms=())
        head, thread = _thread({"ts": "500.0", "user": "U2"}, {"ts": "600.0", "user": "ME"},
                               *[{"ts": f"{700 + n}.0", "user": f"U{n}"} for n in range(3, 9)], {"ts": "1050.0", "user": "U3"})
        head.update(reply_users=["U3", "U4", "U5", "U6", "U7"], reply_users_count=7)  # Slack lists at most five
        client = self.Client({"C1": [head]}, {("C1", "500.0"): thread}, dms=())
        self.assertEqual(slack.poll(client, state, ["C1"], now=1100.0), [("C1", 1, False, False, "500.0")])

    def test_a_crowded_channel_thread_the_human_is_not_in_does_not_ring(self):
        state = self._started(channels=["C1"], dms=())
        head, thread = _thread({"ts": "500.0", "user": "U2"}, *[{"ts": f"{1010 + n}.0", "user": f"U{n}"} for n in range(3, 9)])
        head.update(reply_users=["U3", "U4", "U5", "U6", "U7"], reply_users_count=6)
        client = self.Client({"C1": [head]}, {("C1", "500.0"): thread}, dms=())
        self.assertEqual(slack.poll(client, state, ["C1"], now=1100.0), [])
        self.assertNotIn("500.0", state["threads"].get("C1", {}), "nor followed as the human's")

    def test_a_rate_limit_on_one_thread_keeps_the_later_threads_replies(self):
        state = self._started()
        a, a_thread = _thread({"ts": "400.0", "user": "ME"}, {"ts": "1040.0", "user": "U1"})
        b, b_thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"})
        client = self.Client({"D1": [a, b, {"ts": "1060.0", "user": "U2"}]}, {("D1", "400.0"): a_thread, ("D1", "500.0"): b_thread})
        real = client.call

        def limited(method, **params):
            if method == "conversations.replies":
                raise slack.RateLimited(method, 30)
            return real(method, **params)
        client.call = limited
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False)])
        client.call = real
        self.assertCountEqual(slack.poll(client, state, [], now=1200.0),
                              [("D1", 1, True, False, "400.0"), ("D1", 1, True, False, "500.0")], "HQ review round 1, finding 1")

    def test_a_crowded_channel_thread_not_the_humans_is_read_once_until_it_moves(self):
        state = self._started(channels=["C1"], dms=())
        head, thread = _thread({"ts": "500.0", "user": "U2"}, *[{"ts": f"{1010 + n}.0", "user": f"U{n}"} for n in range(3, 9)])
        head.update(reply_users=["U3", "U4", "U5", "U6", "U7"], reply_users_count=6)
        client = self.Client({"C1": [head]}, {("C1", "500.0"): thread}, dms=())
        for now in (1100.0, 1200.0, 1300.0, 1400.0):
            self.assertEqual(slack.poll(client, state, ["C1"], now=now), [])
        self.assertEqual(client.replies_read(), ["500.0"], "HQ review round 1, finding 2")
        head2, thread2 = _thread({"ts": "500.0", "user": "U2"}, *[{"ts": f"{1010 + n}.0", "user": f"U{n}"} for n in range(3, 9)],
                                 {"ts": "1450.0", "user": "ME"}, {"ts": "1460.0", "user": "U3"})
        head2.update(reply_users=["U3", "U4", "U5", "U6", "U7"], reply_users_count=7)
        client = self.Client({"C1": [head2]}, {("C1", "500.0"): thread2}, dms=())
        self.assertEqual(slack.poll(client, state, ["C1"], now=1500.0), [("C1", 1, False, False, "500.0")],
                         "once the human replies, it is theirs and its new reply rings")

    def test_a_crowded_channel_threads_start_survives_a_rate_limit(self):
        state = self._started(channels=["C1"], dms=())
        head, thread = _thread({"ts": "500.0", "user": "U2"}, {"ts": "600.0", "user": "ME"},
                               *[{"ts": f"{700 + n}.0", "user": f"U{n}"} for n in range(3, 9)], {"ts": "1050.0", "user": "U3"})
        head.update(reply_users=["U3", "U4", "U5", "U6", "U7"], reply_users_count=7)
        client = self.Client({"C1": [head, {"ts": "1060.0", "user": "U2"}]}, {("C1", "500.0"): thread}, dms=())
        real = client.call

        def limited(method, **params):
            if method == "conversations.replies":
                raise slack.RateLimited(method, 30)
            return real(method, **params)
        client.call = limited
        self.assertEqual(slack.poll(client, state, ["C1"], now=1100.0), [("C1", 1, False, False)])
        client.call = real
        self.assertEqual(slack.poll(client, state, ["C1"], now=1200.0), [("C1", 1, False, False, "500.0")])

    def test_a_channel_thread_is_held_on_its_own_and_says_thread(self):
        state = {}
        self.assertEqual(slack.hold_channels(state, [("C1", 2, False, False), ("C1", 1, False, False, "500.0")], 1000.0),
                         [("C1", 2, False, False), ("C1", 1, False, False, "500.0")])
        self.assertEqual(slack.hold_channels(state, [("C1", 1, False, False, "500.0")], 1100.0), [])
        self.assertEqual(slack.hold_channels(state, [], 1301.0), [("C1", 1, False, False, "500.0")])
        line = slack.ring_line(("C0ABCDEF1", 1, False, False, "1762762680.123456"))
        self.assertEqual(line, "slack-new C0ABCDEF1 1 thread 1762762680.123456")
        self.assertEqual(watch.allow_line(line), line)

    def test_the_thread_line_reaches_hq(self):
        base = time.time()
        head, thread = _thread({"ts": f"{base - 100:.6f}", "user": "ME"}, {"ts": f"{base + 30:.6f}", "user": "U1"})
        fake = self.Client({"D0ABCDEF1": [head]}, {("D0ABCDEF1", head["ts"]): thread}, dms=("D0ABCDEF1",))
        self.stub("security", "a-token")
        with mock.patch.object(slack, "Client", lambda token: fake):
            self.assertEqual(slack.tick(caps.CTX, base), [])
            lines = slack.tick(caps.CTX, base + slack.POLL_EVERY + 1)
        self.assertEqual([(line.text, line.kind) for line in lines], [(f"slack-new D0ABCDEF1 1 dm thread {head['ts']}", "wake")])
        self.assertEqual(watch.allow_line(lines[0].text), lines[0].text)


CLAUDE_APP = "A0CLAUDEAPP"  # as Slack gives a message HQ sent from the human's account: app_id, and no client_msg_id


class Workspace:
    """A made-up Slack as its read methods answer: channels of messages, threads under them, and a clock each call moves by `takes`."""

    def __init__(self, now, dms=(), takes=0.0):
        self.clock, self.dms, self.takes = now, list(dms), takes
        self.channels, self.messages, self.threads, self.calls, self.limit = {}, {}, {}, [], {}
        self.bare = False  # the parent in conversations.replies has no last_read

    def channel(self, id, name="general", **fields):
        self.channels[id] = {"id": id, "name": name, "is_channel": True, "is_ext_shared": False, **fields}
        return id

    def post(self, channel, ts, user, **fields):
        self.messages.setdefault(channel, []).append({"ts": f"{ts:.6f}", "user": user, **fields})
        return f"{ts:.6f}"

    def reply(self, channel, thread, ts, user, **fields):
        reply = {"ts": f"{ts:.6f}", "thread_ts": thread, "user": user, **fields}
        self.threads.setdefault((channel, thread), []).append(reply)
        if fields.get("subtype") == "thread_broadcast":
            self.messages[channel].append(reply)
        return reply["ts"]

    def _parent(self, channel, message):
        replies = self.threads.get((channel, message["ts"]))
        if not replies:
            return message
        users = list(dict.fromkeys(r["user"] for r in replies))
        return {**message, "thread_ts": message["ts"], "latest_reply": max((r["ts"] for r in replies), key=float),
                "reply_count": len(replies), "reply_users": users[:5], "reply_users_count": len(users)}

    def call(self, method, **params):
        self.clock += self.takes
        self.calls.append((self.clock, method, params.get("channel"), params.get("ts")))
        if self.limit.get(method) == 0:
            raise slack.RateLimited(method, 30)
        if method in self.limit:
            self.limit[method] -= 1
        if method == "auth.test":
            return {"user_id": "ME"}
        if method == "users.conversations":
            return {"channels": [{"id": d} for d in self.dms] if "im" in params["types"].split(",") else list(self.channels.values())}
        if method == "conversations.info":
            return {"channel": {"id": params["channel"], "last_read": "0000000000.000000"}}
        until = lambda m: float(m["ts"]) <= self.clock
        if method == "conversations.history":
            found = sorted(filter(until, self.messages.get(params["channel"], [])), key=lambda m: -float(m["ts"]))
            at = int(params.get("cursor") or 0)
            page = [m if m.get("thread_ts") else self._parent(params["channel"], m) for m in found[at:at + params["limit"]]]
            more = at + params["limit"] < len(found)
            return {"messages": page, "response_metadata": {"next_cursor": str(at + params["limit"]) if more else ""}}
        parent = [self._parent(params["channel"], m) for m in self.messages[params["channel"]] if m["ts"] == params["ts"]]
        replies = sorted((r for r in self.threads.get((params["channel"], params["ts"]), []) if until(r)
                          and float(r["ts"]) > float(params.get("oldest") or 0)), key=lambda m: float(m["ts"]))
        if self.bare:
            parent = [{k: v for k, v in p.items() if k != "last_read"} for p in parent]
        return {"messages": parent + replies[:params["limit"]], "has_more": len(replies) > params["limit"]}

    def asked(self, method, since=0):
        return [c for at, m, c, _ in self.calls if m == method and at > since]


class SlackMyThreads(Case):
    """Replies in the human's threads, in every internal channel they are in (config slack_threads)."""
    T0 = 1_700_000_000.0
    DAY = 86400

    def setUp(self):
        super().setUp()
        self.state, self.slack = {}, Workspace(self.T0)

    def pass_at(self, at, channels=(), turn=20, **kwargs):
        """A pass, then the threads' turn, 20 s after it as the watch's nap has it."""
        self.slack.clock = self.T0 + at
        with mock.patch.object(slack.time, "time", lambda: self.slack.clock), mock.patch.object(slack.time, "sleep", self.sleep):
            rings = slack.poll(self.slack, self.state, list(channels), now=self.T0 + at, **{"follow": True, **kwargs})
            if not kwargs.get("follow", True) or "rate_limited" in self.state:
                return rings
            self.slack.clock += turn
            return rings + slack.read_threads(self.slack, self.state, list(channels), now=self.slack.clock, open_prs=kwargs.get("open_prs"))

    def lines(self, at, channels=(), **kwargs):
        return [slack.ring_line(r) for r in self.pass_at(at, channels, **kwargs)]

    def test_a_reply_in_a_thread_they_started_or_replied_in_rings_in_a_channel_not_configured(self):
        for channel, fields in (("C0PUBLIC", {}), ("G0PRIVATE", {"is_private": True})):
            self.slack.channel(channel, **fields)
        mine = self.slack.post("C0PUBLIC", self.T0 - 500, "ME")
        joined = self.slack.post("G0PRIVATE", self.T0 - 500, "U1")
        self.slack.reply("G0PRIVATE", joined, self.T0 - 400, "ME")
        others = self.slack.post("C0PUBLIC", self.T0 - 450, "U1")
        self.slack.reply("C0PUBLIC", others, self.T0 - 440, "U2")
        self.assertEqual(self.lines(0), [])
        self.assertEqual(self.lines(60), [])
        for channel, thread in (("C0PUBLIC", mine), ("G0PRIVATE", joined), ("C0PUBLIC", others)):
            self.slack.reply(channel, thread, self.T0 + 70, "U1")
        self.slack.post("C0PUBLIC", self.T0 + 75, "U1", text="top level, hi claude")
        self.assertCountEqual(self.lines(120), [f"slack-new C0PUBLIC 1 thread {mine}", f"slack-new G0PRIVATE 1 thread {joined}"])
        self.assertEqual(self.lines(180), [], "each rings once")

    def test_the_first_reply_under_a_post_made_while_watching_rings(self):
        self.slack.channel("C0PUBLIC")
        self.lines(0), self.lines(60)
        mine = self.slack.post("C0PUBLIC", self.T0 + 70, "ME", app_id=CLAUDE_APP)
        self.assertEqual(self.lines(120), [])
        self.slack.reply("C0PUBLIC", mine, self.T0 + 130, "U1")
        self.assertEqual(self.lines(180), [f"slack-new C0PUBLIC 1 thread {mine}"])

    def test_the_open_prs_channels_threads_ring_and_its_posts_do_not(self):
        self.slack.channel("C0PRS")
        self.lines(0, open_prs="C0PRS"), self.lines(60, open_prs="C0PRS")
        mine = self.slack.post("C0PRS", self.T0 + 70, "ME", app_id=CLAUDE_APP)
        for n in range(3):
            self.slack.reply("C0PRS", mine, self.T0 + 80 + n, f"U{n}")
        self.slack.post("C0PRS", self.T0 + 90, "U1")
        self.assertEqual(self.lines(120, open_prs="C0PRS"), [f"slack-new C0PRS 3 thread {mine}"])

    def test_external_channels_never_ring_and_are_never_read(self):
        shared = {"C0EXTNAME": {"name": "ext-acme"}, "C0MIDNAME": {"name": "proj-ext-acme"}, "C0SHARED": {"name": "acme", "is_ext_shared": True},
                  "C0NONAME": {"name": ""}}
        for channel, fields in shared.items():
            self.slack.channel(channel, **fields)
        self.slack.channel("C0NEXT", name="next-steps"), self.slack.channel("C0TEXT", name="context-engine")
        threads = {c: self.slack.post(c, self.T0 - 50, "ME") for c in self.slack.channels}
        self.lines(0), self.lines(60)
        for channel, thread in threads.items():
            self.slack.reply(channel, thread, self.T0 + 70, "U1")
        self.assertCountEqual(self.lines(120), [f"slack-new {c} 1 thread {threads[c]}" for c in ("C0NEXT", "C0TEXT")])
        read = {c for _, method, c, _ in self.slack.calls if method.startswith("conversations.")}
        self.assertEqual(read, {"C0NEXT", "C0TEXT"})

    def test_a_channel_that_turns_external_or_is_left_is_read_no_more(self):
        for channel in ("C0SHARES", "C0LEAVES"):
            self.slack.channel(channel)
        threads = {c: self.slack.post(c, self.T0 - 50, "ME") for c in self.slack.channels}
        self.lines(0), self.lines(60)
        self.slack.channels["C0SHARES"]["is_ext_shared"] = True
        left = self.slack.channels.pop("C0LEAVES")
        for channel, thread in threads.items():
            self.slack.reply(channel, thread, self.T0 + 70, "U1")
        self.assertEqual(self.lines(120), [])
        self.assertEqual(self.slack.asked("conversations.replies") + self.slack.asked("conversations.history", self.T0 + 100), [])
        self.slack.channels["C0LEAVES"] = left
        self.assertEqual(self.lines(180) + self.lines(240), [], "back in it, it starts at now again")
        self.slack.reply("C0LEAVES", threads["C0LEAVES"], self.T0 + 250, "U1")
        self.assertEqual(self.lines(300), [f"slack-new C0LEAVES 1 thread {threads['C0LEAVES']}"])

    def test_a_reply_also_sent_to_the_channel_rings_once_as_its_threads(self):
        for configured in ((), ("C0PUBLIC",)):
            with self.subTest(configured=configured):
                self.state, self.slack = {}, Workspace(self.T0)
                self.slack.channel("C0PUBLIC")
                mine, others = self.slack.post("C0PUBLIC", self.T0 - 50, "ME"), self.slack.post("C0PUBLIC", self.T0 - 40, "U1")
                self.lines(0, configured), self.lines(60, configured)
                self.slack.reply("C0PUBLIC", mine, self.T0 + 70, "U1", subtype="thread_broadcast")
                self.slack.reply("C0PUBLIC", others, self.T0 + 71, "U2", subtype="thread_broadcast")
                top = ["slack-new C0PUBLIC 1"] if configured else []  # someone else's thread: only its copy in a configured channel counts
                self.assertCountEqual(self.lines(120, configured), [f"slack-new C0PUBLIC 1 thread {mine}", *top])
                self.assertEqual(self.lines(180, configured), [])

    def test_a_catch_up_of_more_than_a_page_still_rings_by_thread(self):
        for kwargs in ({}, {"open_prs": "C0PUBLIC"}, {"channels": ("C0PUBLIC",)}):
            with self.subTest(**kwargs):
                self.state, self.slack = {}, Workspace(self.T0)
                self.slack.channel("C0PUBLIC")
                mine = self.slack.post("C0PUBLIC", self.T0 - 50, "ME")
                self.lines(0, **kwargs), self.lines(60, **kwargs)
                fresh = self.slack.post("C0PUBLIC", self.T0 + 4000, "ME")
                for n in range(250):
                    self.slack.post("C0PUBLIC", self.T0 + 100 + n, "U1")
                self.slack.reply("C0PUBLIC", mine, self.T0 + 4100, "U1")
                self.slack.reply("C0PUBLIC", fresh, self.T0 + 4200, "U1"), self.slack.reply("C0PUBLIC", fresh, self.T0 + 4201, "U2")
                top = ["slack-new C0PUBLIC 250"] if "channels" in kwargs else []
                self.assertCountEqual(self.lines(5000, **kwargs),
                                      [f"slack-new C0PUBLIC 1 thread {mine}", f"slack-new C0PUBLIC 2 thread {fresh}", *top])

    def test_a_thread_once_found_is_followed_until_a_week_after_its_last_reply(self):
        self.slack.channel("C0PUBLIC")
        mine = self.slack.post("C0PUBLIC", self.T0 - 50, "ME")
        self.lines(0), self.lines(60)
        for n in range(150):  # its parent leaves the newest 100
            self.slack.post("C0PUBLIC", self.T0 + 100 + n, "U1")
        for day in (6, 12, 18):  # and is far past a week old
            self.lines(day * self.DAY - 300)
            self.slack.reply("C0PUBLIC", mine, self.T0 + day * self.DAY, "U1")
            self.assertEqual(self.lines(day * self.DAY + 60), [f"slack-new C0PUBLIC 1 thread {mine}"], f"day {day}")
        self.lines(25 * self.DAY + 120)
        self.slack.reply("C0PUBLIC", mine, self.T0 + 25 * self.DAY + 130, "U1")
        self.assertEqual(self.lines(25 * self.DAY + 600), [], "a week after its last reply it is let go")
        self.assertEqual(self.state["followed"]["C0PUBLIC"], {})

    def test_a_reply_that_came_while_the_mac_was_off_for_days_still_rings(self):
        self.slack.channel("C0PUBLIC")
        mine = self.slack.post("C0PUBLIC", self.T0 - 50, "ME")
        self.lines(0), self.lines(60)
        self.slack.reply("C0PUBLIC", mine, self.T0 + self.DAY, "U1")
        self.assertEqual(self.lines(9 * self.DAY), [f"slack-new C0PUBLIC 1 thread {mine}"])

    def test_a_thread_is_found_only_under_a_week_old_and_in_the_newest_hundred(self):
        self.slack.channel("C0OLD"), self.slack.channel("C0BUSY")
        threads = {"C0OLD": self.slack.post("C0OLD", self.T0 - 8 * self.DAY, "ME"), "C0BUSY": self.slack.post("C0BUSY", self.T0 - 500, "ME")}
        for n in range(100):
            self.slack.post("C0BUSY", self.T0 - 400 + n, "U1")
        self.lines(0), self.lines(60)
        for channel, thread in threads.items():
            self.slack.reply(channel, thread, self.T0 + 70, "U1")
        self.assertEqual(self.lines(120), [])

    def test_a_thread_with_more_repliers_than_slack_lists_is_settled_by_reading_it(self):
        self.slack.channel("C0PUBLIC")
        joined, others = self.slack.post("C0PUBLIC", self.T0 - 900, "U1"), self.slack.post("C0PUBLIC", self.T0 - 901, "U1")
        for n in range(260):
            self.slack.reply("C0PUBLIC", joined, self.T0 - 800 + n, f"U{n % 9}")
            self.slack.reply("C0PUBLIC", others, self.T0 - 800 + n, f"U{n % 9}")
        self.slack.reply("C0PUBLIC", joined, self.T0 - 300, "ME")  # on the thread's second page
        for at in (0, 60, 120, 180):
            self.assertEqual(self.lines(at), [])
        read = len(self.slack.asked("conversations.replies"))
        self.assertEqual(self.lines(185), [])
        for n in range(120):
            self.slack.post("C0PUBLIC", self.T0 + 186 + n / 100, "U1")
        for thread in (joined, others):
            self.slack.reply("C0PUBLIC", thread, self.T0 + 190, "U1")
        self.assertEqual(self.lines(240), [f"slack-new C0PUBLIC 1 thread {joined}"], "found, with no reply since, before it left the page")
        self.assertLessEqual(len(self.slack.asked("conversations.replies")) - read, 2, "the one that is not theirs is not read again")

    def test_their_own_posts_and_replies_and_bots_never_ring(self):
        self.slack.channel("C0PUBLIC")
        mine = self.slack.post("C0PUBLIC", self.T0 - 50, "ME")
        self.lines(0), self.lines(60)
        self.slack.reply("C0PUBLIC", mine, self.T0 + 70, "ME"), self.slack.reply("C0PUBLIC", mine, self.T0 + 71, "ME", app_id=CLAUDE_APP)
        self.slack.reply("C0PUBLIC", mine, self.T0 + 72, "UBOT", bot_id="B1")
        self.slack.post("C0PUBLIC", self.T0 + 73, "ME"), self.slack.post("C0PUBLIC", self.T0 + 74, "ME", app_id=CLAUDE_APP)
        self.slack.reply("C0PUBLIC", mine, self.T0 + 75, "ME", subtype="thread_broadcast")
        self.assertEqual(self.lines(120) + self.lines(180), [])

    def test_what_they_read_by_the_parent_in_the_history_does_not_ring_either(self):
        self.slack.channel("C0PUBLIC")
        self.slack.bare = True
        mine = self.slack.post("C0PUBLIC", self.T0 - 50, "ME", last_read=f"{self.T0 + 80:.6f}")
        self.lines(0), self.lines(60)
        self.slack.reply("C0PUBLIC", mine, self.T0 + 70, "U1"), self.slack.reply("C0PUBLIC", mine, self.T0 + 90, "U1")
        self.assertEqual(self.lines(120), [f"slack-new C0PUBLIC 1 thread {mine}"])

    def test_what_they_read_does_not_ring_unless_it_is_to_claude_or_athena(self):
        self.slack.channel("C0PUBLIC")
        mine = self.slack.post("C0PUBLIC", self.T0 - 50, "ME", last_read=f"{self.T0 + 80:.6f}")
        self.lines(0), self.lines(60)
        self.slack.reply("C0PUBLIC", mine, self.T0 + 70, "U1", text="read"), self.slack.reply("C0PUBLIC", mine, self.T0 + 71, "U1", text="Claude, look")
        self.slack.reply("C0PUBLIC", mine, self.T0 + 90, "U1", text="after")
        self.assertEqual(self.lines(120), [f"slack-new C0PUBLIC 2 thread {mine}"])
        self.slack.reply("C0PUBLIC", mine, self.T0 + 130, "ME", app_id=CLAUDE_APP)
        self.slack.messages["C0PUBLIC"][0]["last_read"] = f"{self.T0 + 130:.6f}"  # moved there by HQ's own reply, not by the human
        self.slack.reply("C0PUBLIC", mine, self.T0 + 125, "U1", text="unseen")
        self.assertEqual(self.lines(180), [f"slack-new C0PUBLIC 1 thread {mine}"])

    def test_turning_it_on_rings_nothing_old_and_neither_does_turning_it_off_and_on(self):
        self.slack.channel("C0PUBLIC"), self.slack.channel("C0WATCHED"), self.slack.channel("C0PRS")
        threads = {c: self.slack.post(c, self.T0 - 5000, "ME") for c in self.slack.channels}
        known = dict(channels=("C0WATCHED",), open_prs="C0PRS")
        everywhere = [f"slack-new {c} 1 thread {t}" for c, t in threads.items()]
        for at in (0, 60):
            self.lines(at, follow=False, **known)
        reply = lambda at: [self.slack.reply(c, t, self.T0 + at, "U1") for c, t in threads.items()]
        reply(70)
        self.assertEqual(self.lines(120, follow=False, **known), [everywhere[1]], "off: the configured channel's only, as before")
        self.assertNotIn("followed", self.state)
        self.assertEqual(self.lines(180, **known) + self.lines(240, **known), [], "on: no reply from before")
        reply(250)
        self.assertCountEqual(self.lines(300, **known), everywhere)
        reply(310)
        self.assertEqual(self.lines(360, follow=False, **known), [everywhere[1]], "off again")
        self.assertEqual(self.slack.asked("conversations.history", self.T0 + 350), ["C0WATCHED", "C0PRS"])
        reply(370)
        self.assertEqual(self.lines(420, **known), [everywhere[1]], "on again: it was watched all along")
        self.assertEqual(self.lines(480, **known), [])
        reply(490)
        self.assertCountEqual(self.lines(540, **known), everywhere)

    def test_a_rate_limit_anywhere_loses_no_reply(self):
        for method in ("conversations.history", "conversations.replies", "users.conversations"):
            for allowed in range(4):
                with self.subTest(method=method, allowed=allowed):
                    self.state, self.slack = {}, Workspace(self.T0)
                    channels = [self.slack.channel(f"C0PUBLIC{n}") for n in range(3)]
                    threads = {c: [self.slack.post(c, self.T0 - 50 - n, "ME") for n in range(2)] for c in channels}
                    configured = dict(channels=channels[:1])
                    self.lines(0, **configured), self.lines(60, **configured)
                    for channel in channels:
                        for thread in threads[channel]:
                            self.slack.reply(channel, thread, self.T0 + 70, "U1")
                    self.slack.limit = {method: allowed}
                    try:
                        told = self.lines(120, **configured)
                    except slack.RateLimited:  # the DMs' listing, before anything was read: `tick` takes it, as ever
                        told = []
                    self.slack.limit = {}
                    told += self.lines(180, **configured) + self.lines(240, **configured)
                    self.assertCountEqual(told, [f"slack-new {c} 1 thread {t}" for c in channels for t in threads[c]])

    def test_a_thread_slack_no_longer_has_is_dropped_and_another_error_waits(self):
        self.slack.channel("C0PUBLIC")
        mine = self.slack.post("C0PUBLIC", self.T0 - 50, "ME")
        self.lines(0), self.lines(60)
        self.slack.reply("C0PUBLIC", mine, self.T0 + 70, "U1")
        real = self.slack.call
        for error, kept in (("fatal_error", True), ("thread_not_found", False)):
            def call(method, **params):
                if method == "conversations.replies":
                    raise slack.SlackError(f"{method}: {error}")
                return real(method, **params)
            self.slack.call = call
            self.assertEqual(self.lines(120 if kept else 180), [])
            self.assertEqual(mine in self.state["followed"]["C0PUBLIC"], kept)

    def test_a_listing_that_fails_stops_only_the_channels_it_would_name(self):
        self.slack.channel("C0PUBLIC"), self.slack.channel("C0WATCHED")
        threads = {c: self.slack.post(c, self.T0 - 50, "ME") for c in self.slack.channels}
        self.lines(0, ("C0WATCHED",)), self.lines(60, ("C0WATCHED",))
        for channel, thread in threads.items():
            self.slack.reply(channel, thread, self.T0 + 70, "U1")
        real = self.slack.call

        def call(method, **params):
            if method == "users.conversations" and "public_channel" in params["types"]:
                raise slack.SlackError(f"{method}: missing_scope")
            return real(method, **params)
        self.slack.call = call
        self.assertEqual(self.lines(120, ("C0WATCHED",)), [f"slack-new C0WATCHED 1 thread {threads['C0WATCHED']}"])
        self.slack.call = real
        self.assertEqual(self.lines(180, ("C0WATCHED",)), [f"slack-new C0PUBLIC 1 thread {threads['C0PUBLIC']}"])

    def test_the_watch_rings_it_at_once_by_default_and_keeps_no_name_or_text(self):
        self.assertIs(config.get("slack_threads"), True)
        self.slack.channel("C0PUBLIC1", name="secret-name")
        mine = self.slack.post("C0PUBLIC1", self.T0 - 50, "ME")
        for at in (30, 100, 170):
            self.slack.reply("C0PUBLIC1", mine, self.T0 + at, "U1", text="secret words")
        told = self.watch(300)[0]
        self.assertEqual([lines for _, lines in told], [[f"slack-new C0PUBLIC1 1 thread {mine}"]] * 3, "none held for CHANNEL_HOLD")
        self.assertNotIn("secret", store.path("slack-rex.json").read_text())

    def watch(self, until, follow=True, step=0.5, each_turn=None):
        """The watch's loop from T0: `slack.tick` each turn, `step` s of everything else, then the 20 s nap. (when, lines) of each turn
        that told something, and how long each turn of Slack's took."""
        self.stub("security", "a-token")
        told, took = [], []
        with mock.patch.object(slack, "Client", lambda token: self.slack), mock.patch.object(slack.time, "time", lambda: self.slack.clock), \
                mock.patch.object(slack.time, "sleep", self.sleep), mock.patch.dict(config.DEFAULTS, {"slack_threads": follow}):
            while self.slack.clock < self.T0 + until:
                now, self.slack.timed_out = self.slack.clock, None
                lines = [line.text for line in slack.tick(caps.CTX, now)]
                took.append(self.slack.clock - now)
                if lines:
                    told.append((self.slack.clock, lines))
                if each_turn:
                    each_turn()
                self.slack.clock += step + 20
        return told, took

    def simulate(self, takes, dms=80, channels=50, hours=1.2, threads_in=range(8), each=5, quiet_in=range(8, 18), step=0.5):
        """Hours of the watch's loop with many DMs and channels, each call taking `takes` s: the seconds from each reply to the end of the
        turn that rang it, by kind."""
        store.path("slack-rex.json").unlink() if store.path("slack-rex.json").exists() else None
        self.slack = Workspace(self.T0, dms=[f"D0ABC{n:03}" for n in range(dms)], takes=takes)
        names = [self.slack.channel(f"C0PUB{n:03}", name=f"room-{n}") for n in range(channels)]
        active = [(names[c], self.slack.post(names[c], self.T0 - 100 - c - n * 60, "ME")) for c in threads_in for n in range(each)]
        quiet = [(names[c], self.slack.post(names[c], self.T0 - 3 * self.DAY - c - n * 60, "ME")) for c in quiet_in for n in range(each)]
        for channel in names:
            for n in range(110):  # every parent is off its channel's newest 100 once these are in, 15 minutes on
                self.slack.post(channel, self.T0 + 900 + n, "U1")
        sent, took, end = {}, {"active": [], "quiet": []}, hours * 3600
        planned = sorted([(1200 + i * 7.3, *t, "active") for i, t in enumerate(active * 20)]
                         + [(1200 + i * (end - 2000) / len(quiet), *t, "quiet") for i, t in enumerate(quiet)])
        for at, channel, thread, kind in planned:
            if at < end - 600:
                self.slack.reply(channel, thread, self.T0 + at, "U1")
                sent.setdefault((channel, thread), []).append((self.T0 + at, kind))
        for at, lines in self.watch(end, step=step)[0]:
            for _, channel, count, _, thread in map(str.split, lines):
                for _ in range(int(count)):
                    posted, kind = sent[(channel, thread)].pop(0)
                    took[kind].append(at - posted)
        self.assertEqual([t for left in sent.values() for t in left], [], "every reply rang")
        return took

    def most_a_minute(self, method):
        at = [a for a, m, _, _ in self.slack.calls if m == method]
        return max((sum(1 for b in at[i:i + 200] if b < a + 60) for i, a in enumerate(at)), default=0)

    def dm_gap(self):
        read = {}
        for at, method, channel, _ in self.slack.calls:
            if method == "conversations.history" and channel.startswith("D"):
                read.setdefault(channel, []).append(at)
        return max(b - a for times in read.values() for a, b in zip(times, times[1:]))

    def test_the_dms_are_read_exactly_as_without_it(self):
        read = {}
        for follow in (False, True):
            self.state, self.slack = {}, Workspace(self.T0, dms=[f"D{n:03}" for n in range(80)], takes=0.15)
            for n in range(50):
                channel = self.slack.channel(f"C0PUB{n:03}")
                for m in range(3):
                    self.slack.post(channel, self.T0 - 50 - m, "ME")
            for n in range(40):
                self.pass_at(n * 63, follow=follow)
            read[follow] = [(round(at, 3), c) for at, m, c, _ in self.slack.calls if m == "conversations.history" and c.startswith("D")]
        self.assertEqual(read[True], read[False], "the same DMs, at the same second")

    def test_how_soon_a_thread_they_just_started_is_found(self):
        self.state, self.slack = {}, Workspace(self.T0, dms=[f"D{n:03}" for n in range(80)], takes=0.15)
        names = [self.slack.channel(f"C0PUB{n:03}") for n in range(50)]
        for n in range(8):  # where they have an active thread
            self.slack.post(names[n], self.T0 - 100, "ME")
        posted, took = {}, {True: [], False: []}
        for n in range(150):
            at = n * 80
            if n > 15:
                channel = names[n * 7 % 50]
                if all(channel != c for c, _ in posted):
                    posted[(channel, self.slack.post(channel, self.T0 + at - 79, "ME"))] = self.T0 + at - 79
            self.pass_at(at)
            for (channel, thread), since in list(posted.items()):
                if thread in self.state["followed"][channel]:
                    took[channel in names[:8]].append(self.slack.clock - since)
                    del posted[(channel, thread)]
                    if channel not in names[:8]:  # forgotten again, so its channel stays one without an active thread
                        self.slack.messages[channel].clear(), self.state["followed"][channel].clear()
        self.assertLess(max(took[True]), 420)
        self.assertLess(max(took[False]), 600)

    def test_a_configured_channel_that_turns_external_or_is_left_rings_nothing_again(self):
        for change in (lambda c: self.slack.channels[c].update(is_ext_shared=True), lambda c: self.slack.channels.pop(c)):
            self.state, self.slack = {}, Workspace(self.T0)
            self.slack.channel("C0WATCHED")
            mine = self.slack.post("C0WATCHED", self.T0 - 50, "ME")
            self.lines(0, ("C0WATCHED",)), self.lines(60, ("C0WATCHED",))
            for at in (120, 180, 240):
                self.slack.reply("C0WATCHED", mine, self.T0 + at - 10, "U1")
                self.assertEqual(self.lines(at, ("C0WATCHED",)), [f"slack-new C0WATCHED 1 thread {mine}"])
            change("C0WATCHED")
            self.assertEqual([line for at in (300, 360, 420) for line in self.lines(at, ("C0WATCHED",))], [])

    def test_the_cap_holds_on_the_real_clock_when_the_watchs_loop_runs_late(self):
        self.slack = Workspace(self.T0, dms=[f"D{n:03}" for n in range(80)], takes=0.15)
        for n in range(50):
            self.slack.channel(f"C0PUB{n:03}")
        for n in range(20):  # `now` is taken as a loop begins; a worker's retire may hold Slack's turn in it for seconds
            self.slack.clock = self.T0 + n * 61 + (n % 2) * 10
            with mock.patch.object(slack.time, "time", lambda: self.slack.clock), mock.patch.object(slack.time, "sleep", self.sleep):
                slack.poll(self.slack, self.state, [], now=self.T0 + n * 61, follow=True, late=(n % 2) * 10)
        self.assertLessEqual(self.most_a_minute("conversations.history"), 50)

    def sleep(self, seconds):
        self.slack.clock += seconds

    def test_a_channel_or_thread_that_always_hangs_costs_the_dms_and_the_other_threads_little(self):
        self.slack.dms = ["D0ABCDEF1"]
        self.slack.channel("C0HANGS"), self.slack.channel("C0PUBLIC")
        mine, hung = self.slack.post("C0PUBLIC", self.T0 - 50, "ME"), self.slack.post("C0PUBLIC", self.T0 - 60, "ME")
        self.slack.reply("C0PUBLIC", hung, self.T0 + 900, "U1")
        replies = [self.T0 + 950 + n * 400 for n in range(5)]
        for at in replies:
            self.slack.reply("C0PUBLIC", mine, at, "U1")
        real = self.slack.call

        def call(method, **params):
            if params.get("channel") == "C0HANGS" or (self.slack.clock > self.T0 + 600 and params.get("ts") == hung):
                self.slack.clock = min(self.slack.clock + 30, self.slack.deadline)  # as Client bounds it
                self.slack.timed_out = method
                raise slack.TimedOut(method, 30)
            return real(method, **params)
        self.slack.call = call
        told = self.watch(3200)[0]
        self.assertEqual([line for _, lines in told for line in lines], [f"slack-new C0PUBLIC 1 thread {mine}"] * 5)
        self.assertLess(max(at - sent for (at, _), sent in zip(told, replies)), 220)
        self.assertLess(self.dm_gap(), 90, "a DM's read waits for no more than the turn's end")
        log = store.path("logs", "watch-suppressed.log").read_text()
        self.assertIn("timed out reading the human's threads", log)
        self.assertNotIn("the poll still counts as failed", log)

    def test_a_thread_read_that_fails_in_open_prs_never_holds_back_a_dm(self):
        for error in (slack.RateLimited("conversations.replies", 30), slack.TimedOut("conversations.replies", 30)):
            self.state, self.slack = {}, Workspace(self.T0, dms=["D0ABCDEF1"])
            mine = self.slack.post(self.slack.channel("C0PRS"), self.T0 - 50, "ME")
            for at in (0, 60, 120):
                self.lines(at, open_prs="C0PRS")
            self.slack.reply("C0PRS", mine, self.T0 + 130, "U1"), self.slack.post("D0ABCDEF1", self.T0 + 131, "U1")
            real = self.slack.call

            def call(method, **params):
                if method == "conversations.replies":
                    self.slack.timed_out = method if isinstance(error, slack.TimedOut) else None
                    raise error
                return real(method, **params)
            with mock.patch.object(self.slack, "call", call):
                self.assertEqual(self.lines(180, open_prs="C0PRS"), ["slack-new D0ABCDEF1 1 dm"])
            self.assertNotIn("rate_limited", self.state)
            self.assertIsNone(getattr(self.slack, "timed_out", None))
            self.assertEqual(self.lines(240, open_prs="C0PRS"), [f"slack-new C0PRS 1 thread {mine}"])

    def test_a_rate_limit_on_threads_alone_pauses_threads_alone(self):
        self.slack.dms = ["D0ABCDEF1"]
        self.slack.channel("C0PUBLIC")
        mine = self.slack.post("C0PUBLIC", self.T0 - 50, "ME")
        self.lines(0), self.lines(60)
        self.slack.reply("C0PUBLIC", mine, self.T0 + 70, "U1")
        self.slack.limit = {"conversations.replies": 0}
        self.assertEqual(self.lines(120), [])
        self.assertNotIn("rate_limited", self.state, "`tick` would put off the DMs too")
        self.slack.limit = {}
        self.assertEqual(self.lines(140), [], "not before Slack's Retry-After")
        self.assertEqual(self.lines(180), [f"slack-new C0PUBLIC 1 thread {mine}"])

    def test_threads_are_read_on_a_slow_slack_too(self):
        for takes in (0.8, 1.15):
            self.state, self.slack = {}, Workspace(self.T0, dms=[f"D{n:03}" for n in range(80)], takes=takes)
            mine = self.slack.post(self.slack.channel("C0PUBLIC"), self.T0 - 50, "ME")
            for n in range(6):
                self.lines(n * 80)
            self.slack.reply("C0PUBLIC", mine, self.T0 + 470, "U1")
            self.assertEqual(self.lines(480) + self.lines(560), [f"slack-new C0PUBLIC 1 thread {mine}"], takes)

    def test_what_hq_posted_in_a_thread_still_leaves_the_channels_read_cursor_untrusted(self):
        self.slack.dms = [f"D{n:03}" for n in range(60)]
        for first in range(4):
            self.state = {}
            self.slack.channels, self.slack.messages, self.slack.threads = {}, {}, {}
            mine = self.slack.post(self.slack.channel("C0WATCHED"), self.T0 - 50, "ME")
            at = 60 * (6 + first)
            for n in range(6 + first):
                self.lines(n * 60, ("C0WATCHED",))
            self.slack.post("C0WATCHED", self.T0 + at - 30, "U1")
            self.slack.reply("C0WATCHED", mine, self.T0 + at - 20, "ME", app_id=CLAUDE_APP)
            real = Workspace.call

            def call(method, **params):
                found = real(self.slack, method, **params)
                return {"channel": {"last_read": f"{self.T0 + at - 20:.6f}"}} if method == "conversations.info" else found
            with mock.patch.object(self.slack, "call", call):
                self.assertEqual(self.lines(at, ("C0WATCHED",)) + self.lines(at + 60, ("C0WATCHED",)), ["slack-new C0WATCHED 1"], first)

    def test_a_reply_also_sent_to_the_channel_rings_once_in_a_thread_not_settled_yet(self):
        joined = self.slack.post(self.slack.channel("C0WATCHED"), self.T0 - 900, "U1")
        self.lines(0, ("C0WATCHED",)), self.lines(60, ("C0WATCHED",))
        for n in range(260):
            self.slack.reply("C0WATCHED", joined, self.T0 + 61 + n / 10, f"U{n % 9}")
        self.slack.reply("C0WATCHED", joined, self.T0 + 90, "ME")  # past the first page of 200
        self.slack.reply("C0WATCHED", joined, self.T0 + 100, "U2", subtype="thread_broadcast")
        told = [r for at in (120, 180, 240, 300) for r in self.pass_at(at, ("C0WATCHED",))]
        self.assertEqual(sum(r[1] for r in told), 261, told)

    def test_the_threads_turn_ends_by_the_time_the_next_pass_is_due(self):
        self.slack = Workspace(self.T0, dms=[f"D0ABC{n:03}" for n in range(15)], takes=0.9)
        threads = [(c, self.slack.post(c, self.T0 - 50, "ME")) for c in (self.slack.channel(f"C0PUB{n:03}") for n in range(40))]
        for channel, thread in threads:
            self.slack.reply(channel, thread, self.T0 + 700, "U1")
        told = self.watch(1800)[0]
        self.assertCountEqual([line for _, lines in told for line in lines], [f"slack-new {c} 1 thread {t}" for c, t in threads])
        passes = [at for at, method, _, _ in self.slack.calls if method == "users.conversations"]  # the DMs' listing starts a pass
        dms = [at for at, method, c, _ in self.slack.calls if c == "D0ABC000"]
        self.assertLess(max(b - a for a, b in zip(dms, dms[1:])), 85, "60 s, the nap, a call begun at the last moment")
        self.assertTrue(passes)

    def test_a_minutes_calls_count_pages_and_retries_and_one_near_its_turn_waits(self):
        calls, clock = {}, [self.T0]
        client = slack.Client("t")
        answers = [slack._Dropped("IncompleteRead"), {"ok": True}] * 100

        def bounded(method, url):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        pause = lambda s: clock.__setitem__(0, clock[0] + s)
        with mock.patch.object(slack.time, "time", lambda: clock[0]), mock.patch.object(slack.time, "sleep", pause), \
                mock.patch.object(slack.world, "require"), mock.patch.object(client, "_bounded", bounded):
            client.deadline = self.T0 + 1000
            metered = slack._Metered(client, calls, self.T0, 55)
            metered.call("conversations.history")
            self.assertEqual(len(calls["conversations.history"]), 2, "the retry is a call too")
            calls["conversations.history"] = [self.T0 - 50 + n / 10 for n in range(50)]
            answers[:] = [{"ok": True}]
            began = clock[0]
            metered.call("conversations.history")  # waits for the oldest to be a minute old
            self.assertTrue(0 < clock[0] - began <= slack.CALL_WAIT)
            calls["conversations.history"] = [clock[0] - 1] * 50
            with self.assertRaises(slack.Spent):
                metered.call("conversations.history")

    def test_a_catch_up_past_the_minutes_calls_goes_on_at_the_next_pass(self):
        self.slack = Workspace(self.T0, dms=[f"D{n}" for n in range(4)], takes=0.1)
        self.lines(0)
        for dm in self.slack.dms:
            for n in range(1850):
                self.slack.post(dm, self.T0 + 10 + n / 100, "U1")
        told = [line for at in range(60, 420, 60) for line in self.lines(at)]
        self.assertEqual(sorted(told), [f"slack-new {dm} 1850 dm" for dm in self.slack.dms])
        self.assertLessEqual(self.most_a_minute("conversations.history"), 50)

    def test_the_call_budget_and_the_latency_with_many_dms_and_channels(self):
        # what docs/watch.md says they hold for: 40 active and 50 quiet threads off their channel's page, at 0.5 s a call 16 and 20
        for takes, each, step in ((0.15, 5, 0.5), (0.15, 5, 2), (0.3, 5, 8), (0.5, 2, 2)):
            with self.subTest(takes=takes, step=step):
                took = self.simulate(takes, each=each, step=step)
                used = {m: self.most_a_minute(m) for m in ("conversations.history", "conversations.replies", "users.conversations", "conversations.info")}
                self.assertLessEqual(max(used.values()), 50)
                self.assertLessEqual(used["conversations.replies"], 40, "the rest is kept for the DMs' threads")
                self.assertLessEqual(max(took["active"]), 220)
                self.assertLessEqual(max(took["quiet"]), 300)

    def test_a_dms_line_is_out_before_any_read_of_the_threads_turn_begins(self):
        self.slack.dms, self.slack.takes = ["D0ABCDEF1"], 0.2
        mine = self.slack.post(self.slack.channel("C0PUBLIC"), self.T0 - 50, "ME")
        self.slack.post("D0ABCDEF1", self.T0 + 100, "U1"), self.slack.reply("C0PUBLIC", mine, self.T0 + 100, "U1")
        told = self.watch(200)[0]
        self.assertEqual([lines for _, lines in told], [["slack-new D0ABCDEF1 1 dm"], [f"slack-new C0PUBLIC 1 thread {mine}"]])
        out = told[0][0]
        began = next(at for at, method, channel, _ in self.slack.calls if at > self.T0 + 100 and (channel == "C0PUBLIC" or method.endswith("replies")))
        self.assertLess(out, began - 15, "returned, then a nap, then the threads")
        dm_read = max(at for at, _, channel, _ in self.slack.calls if channel == "D0ABCDEF1" and at <= out)
        self.assertLess(out - dm_read, 1)

    def test_the_threads_turn_breaking_drops_no_dm_and_no_reply(self):
        self.slack.dms = ["D0ABCDEF1"]
        mine = self.slack.post(self.slack.channel("C0PUBLIC"), self.T0 - 50, "ME")
        self.watch(130)
        self.slack.reply("C0PUBLIC", mine, self.slack.clock - 1, "U1"), self.slack.post("D0ABCDEF1", self.slack.clock - 1, "U1")
        self.T0 = self.slack.clock
        for broken in ("_list_channels", "_take", "_find"):
            with self.subTest(broken=broken):
                told, raised = [], 0
                with mock.patch.object(slack, broken, side_effect=KeyError("secret words")), mock.patch.object(slack, "Client", lambda token: self.slack), \
                        mock.patch.object(slack.time, "time", lambda: self.slack.clock):
                    for _ in range(8):
                        try:
                            told += [line.text for line in slack.tick(caps.CTX, self.slack.clock)]
                        except KeyError:
                            raised += 1  # the watch logs it, and tells HQ at the third
                        self.slack.clock += 20
                known = [f"slack-new C0PUBLIC 1 thread {mine}"] if broken == "_find" else []  # a thread known already is read yet
                self.assertEqual(told, ["slack-new D0ABCDEF1 1 dm", *known])
                self.assertEqual(raised > 0, broken == "_list_channels")
                self.slack.post("D0ABCDEF1", self.slack.clock - 1, "U1")
        self.T0 = self.slack.clock - 100
        told = [line for _, lines in self.watch(400)[0] for line in lines]
        self.assertEqual(told, ["slack-new D0ABCDEF1 1 dm"], "the reply rang once")
        self.assertNotIn("slack threads: KeyError (secret", store.path("logs", "watch-suppressed.log").read_text())

    def test_a_configured_channels_thread_that_breaks_drops_no_dm(self):
        self.slack.dms = ["D0ABCDEF1"]
        mine = self.slack.post(self.slack.channel("C0WATCHED"), self.T0 - 50, "ME")
        for broken in ("_take", "_find", "_moved"):
            self.state = {}
            self.lines(0, ("C0WATCHED",)), self.lines(60, ("C0WATCHED",))
            self.slack.messages["D0ABCDEF1"], self.slack.threads = [], {}
            self.slack.reply("C0WATCHED", mine, self.T0 + 100, "U1"), self.slack.post("D0ABCDEF1", self.T0 + 100, "U1")
            with mock.patch.object(slack, broken, side_effect=KeyError("x")), mock.patch.object(slack.time, "time", lambda: self.slack.clock):
                self.slack.clock = self.T0 + 120
                rings = slack.poll(self.slack, self.state, ["C0WATCHED"], now=self.T0 + 120, follow=True)
            self.assertEqual(rings, [("D0ABCDEF1", 1, True, False)], broken)
            self.assertEqual(self.lines(180, ("C0WATCHED",)), [f"slack-new C0WATCHED 1 thread {mine}"], broken)

    def test_a_channel_that_breaks_in_a_pass_loses_nothing_and_tells_nothing_twice(self):
        for broken in ("_find", "_moved"):
            with self.subTest(broken=broken):
                self.state, self.slack = {}, Workspace(self.T0)
                mine = self.slack.post(self.slack.channel("C0WATCHED"), self.T0 - 50, "ME")
                self.lines(0, ("C0WATCHED",)), self.lines(60, ("C0WATCHED",))
                fresh = self.slack.post("C0WATCHED", self.T0 + 90, "ME")
                self.slack.reply("C0WATCHED", fresh, self.T0 + 95, "U1"), self.slack.reply("C0WATCHED", mine, self.T0 + 96, "U1", subtype="thread_broadcast")
                self.slack.post("C0WATCHED", self.T0 + 100, "U2")
                real, fails = getattr(slack, broken), [KeyError("x")]

                def once(*args):
                    if fails:
                        raise fails.pop()
                    return real(*args)
                with mock.patch.object(slack, broken, once):
                    told = self.lines(120, ("C0WATCHED",)) + self.lines(180, ("C0WATCHED",)) + self.lines(240, ("C0WATCHED",))
                self.assertCountEqual(told, ["slack-new C0WATCHED 1", f"slack-new C0WATCHED 1 thread {mine}", f"slack-new C0WATCHED 1 thread {fresh}"])

    def test_a_dm_read_tried_again_never_waits_for_a_call_the_threads_made(self):
        self.slack = Workspace(self.T0, dms=[f"D0ABC{n:03}" for n in range(80)], takes=0.15)
        for n in range(50):
            self.slack.post(self.slack.channel(f"C0PUB{n:03}"), self.T0 - 50, "ME")
        waits, real = [], self.sleep

        def call(method, **params):  # each pass, one DM's read drops and is tried again, as Client does
            if params.get("channel") == "D0ABC007":
                self.slack.again(method)
            return Workspace.call(self.slack, method, **params)
        self.slack.call, self.sleep = call, lambda s: (waits.append(s), real(s))
        self.watch(2400)
        self.assertEqual(waits, [])
        self.assertNotIn("not read", store.path("logs", "watch-suppressed.log").read_text() if store.path("logs", "watch-suppressed.log").exists() else "")

    def test_one_thread_that_breaks_loses_none_of_the_others_read_with_it(self):
        threads = [self.slack.post(self.slack.channel("C0WATCHED"), self.T0 - 50 - n, "ME") for n in range(3)]
        self.lines(0, ("C0WATCHED",)), self.lines(60, ("C0WATCHED",))
        for thread in threads:
            self.slack.reply("C0WATCHED", thread, self.T0 + 100, "U1")
        real = self.slack.call

        def call(method, **params):
            if params.get("ts") == threads[1]:
                raise KeyError("x")
            return real(method, **params)
        with mock.patch.object(self.slack, "call", call):
            told = self.lines(120, ("C0WATCHED",))
        self.assertCountEqual(told, [f"slack-new C0WATCHED 1 thread {t}" for t in (threads[0], threads[2])])
        self.assertEqual(self.lines(180, ("C0WATCHED",)), [f"slack-new C0WATCHED 1 thread {threads[1]}"])

    def test_threads_passed_over_again_and_again_have_their_turn(self):
        self.slack.dms, self.slack.takes = [f"D0ABC{n:03}" for n in range(50)], 1.15  # a pass fills the minute, or the Mac mostly sleeps
        mine = self.slack.post(self.slack.channel("C0PUBLIC"), self.T0 - 50, "ME")
        self.slack.reply("C0PUBLIC", mine, self.T0 + 1000, "U1")
        told = self.watch(2400)[0]
        self.assertEqual([lines for _, lines in told], [[f"slack-new C0PUBLIC 1 thread {mine}"]])
        self.assertIn("slack threads not read since the last pass", store.path("logs", "watch-suppressed.log").read_text())


class SlackReadState(Case):
    """What the human already read in Slack does not ring, and what HQ sent from their account through the Claude app is not the
    human at the keyboard. Two of HQ's DMs once held a colleague's thread reply as `active`."""

    class Client(SlackThreads.Client):
        def __init__(self, history, replies=None, dms=("D1",), last_read=None, info_error=None):
            super().__init__(history, replies, dms)
            self.last_read, self.info_error = last_read or {}, info_error

        def call(self, method, **params):
            if method != "conversations.info":
                return super().call(method, **params)
            self.calls.append((method, params))
            if self.info_error:
                raise self.info_error
            channel = {"id": params["channel"]}
            if params["channel"] in self.last_read:
                channel["last_read"] = self.last_read[params["channel"]]
            return {"channel": channel}

        def info_read(self):
            return [p["channel"] for m, p in self.calls if m == "conversations.info"]

    def _started(self, channels=(), dms=("D1",)):
        state = {}
        self.assertEqual(slack.poll(self.Client({}, dms=dms), state, list(channels), now=1000.0), [])
        return state

    def test_a_dm_the_human_sent_through_claude_is_not_active_and_the_reply_rings_at_once(self):
        state = self._started()
        msgs = [{"ts": "1050.0", "user": "ME", "app_id": CLAUDE_APP}, {"ts": "1060.0", "user": "U1", "client_msg_id": "x"}]
        self.assertEqual(slack.poll(self.Client({"D1": msgs}), state, [], active_minutes=15, now=1100.0), [("D1", 1, True, False)])
        self.assertNotIn("D1", state["mine"], "an app's message is not the human's last word")

    def test_a_reply_to_a_thread_the_human_sent_through_claude_rings_at_once(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "ME", "app_id": CLAUDE_APP},
                               {"ts": "1050.0", "user": "ME", "app_id": CLAUDE_APP}, {"ts": "1060.0", "user": "U1"})
        client = self.Client({"D1": [head]}, {("D1", "500.0"): thread})
        self.assertEqual(slack.poll(client, state, [], active_minutes=15, now=1100.0), [("D1", 1, True, False, "500.0")])
        self.assertNotIn("D1", state["mine"])

    def test_a_dm_the_human_typed_in_is_still_active(self):
        state = self._started()
        msgs = [{"ts": "1050.0", "user": "ME", "client_msg_id": "x"}, {"ts": "1060.0", "user": "U1"}]
        self.assertEqual(slack.poll(self.Client({"D1": msgs}), state, [], active_minutes=15, now=1100.0), [("D1", 1, True, True)])

    def test_messages_at_or_before_the_conversations_last_read_do_not_ring(self):
        state = self._started()
        msgs = [{"ts": "1050.0", "user": "U1"}, {"ts": "1060.0", "user": "U1"}, {"ts": "1070.0", "user": "U1"}]
        client = self.Client({"D1": msgs}, last_read={"D1": "1060.0"})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False)], "only the one after it")
        self.assertEqual(client.info_read(), ["D1"])
        later = [{"ts": "1150.0", "user": "U1"}] + msgs
        client = self.Client({"D1": later}, last_read={"D1": "1150.0"})
        self.assertEqual(slack.poll(client, state, [], now=1200.0), [], "all read in Slack")

    def test_a_conversation_with_nothing_new_costs_no_read_cursor_call(self):
        state = self._started(channels=["C1"])
        client = self.Client({"D1": [{"ts": "900.0", "user": "U1"}], "C1": [{"ts": "1050.0", "user": "ME"}]})
        self.assertEqual(slack.poll(client, state, ["C1"], now=1100.0), [])
        self.assertEqual(client.info_read(), [])

    def test_thread_replies_at_or_before_the_threads_last_read_do_not_ring(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"}, {"ts": "1060.0", "user": "U1"})
        head["last_read"] = "1050.0"
        client = self.Client({"D1": [head]}, {("D1", "500.0"): thread})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False, "500.0")], "only the one after it")
        self.assertEqual(client.info_read(), [], "a thread's cursor comes on its parent, at no cost")
        head, thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"}, {"ts": "1060.0", "user": "U1"},
                               {"ts": "1150.0", "user": "U1"})
        head["last_read"] = "1150.0"
        client = self.Client({"D1": [head]}, {("D1", "500.0"): thread})
        self.assertEqual(slack.poll(client, state, [], now=1200.0), [], "read in Slack")
        self.assertEqual(state["threads"]["D1"]["500.0"], "1150.0", "and its cursor still moves on")

    def test_a_threads_last_read_is_taken_from_its_replies_read_first(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"}, {"ts": "1060.0", "user": "U1"})
        thread[0] = dict(head, last_read="1050.0")  # Slack documents it on the parent in conversations.replies
        client = self.Client({"D1": [head]}, {("D1", "500.0"): thread})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False, "500.0")])

    def test_a_last_read_at_or_past_the_humans_app_post_in_the_pass_is_not_trusted(self):
        state = self._started()
        msgs = [{"ts": "1050.0", "user": "U1"}, {"ts": "1055.0", "user": "ME", "app_id": CLAUDE_APP}]
        client = self.Client({"D1": msgs}, last_read={"D1": "1055.0"})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False)],
                         "HQ's post may have moved the cursor past a message the human never saw")
        msgs = [{"ts": "1140.0", "user": "U1"}, {"ts": "1160.0", "user": "U1"}, {"ts": "1170.0", "user": "ME", "app_id": CLAUDE_APP}]
        client = self.Client({"D1": msgs}, last_read={"D1": "1150.0"})
        self.assertEqual(slack.poll(client, state, [], now=1200.0), [("D1", 1, True, False)], "one before the post still counts")

    def test_a_threads_last_read_at_or_past_the_humans_app_reply_in_the_pass_is_not_trusted(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"},
                               {"ts": "1055.0", "user": "ME", "app_id": CLAUDE_APP})
        head["last_read"] = "1055.0"
        client = self.Client({"D1": [head]}, {("D1", "500.0"): thread})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False, "500.0")])

    def test_a_humans_app_reply_in_a_thread_also_distrusts_the_conversations_last_read(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "U1"}, {"ts": "1055.0", "user": "ME", "app_id": CLAUDE_APP})
        msgs = [head, {"ts": "1050.0", "user": "U1"}]
        client = self.Client({"D1": msgs}, {("D1", "500.0"): thread}, last_read={"D1": "1055.0"})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False)],
                         "an app reply in a thread may move the conversation's cursor too, so it is not trusted")

    def test_a_failed_read_cursor_call_rings_as_before(self):
        state = self._started()
        msgs = [{"ts": "1050.0", "user": "U1"}, {"ts": "1060.0", "user": "U1"}]
        client = self.Client({"D1": msgs}, info_error=slack.SlackError("conversations.info: missing_scope"))
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 2, True, False)])
        self.assertEqual(state["read_cursor_off"], "conversations.info: missing_scope")

    def test_an_absent_last_read_rings_as_before(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1"})
        client = self.Client({"D1": [head, {"ts": "1060.0", "user": "U1"}]}, {("D1", "500.0"): thread})
        self.assertCountEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False), ("D1", 1, True, False, "500.0")])
        self.assertEqual(state["read_cursor_off"], "conversations.info: no last_read")

    def test_a_rate_limited_read_cursor_call_rings_as_before_and_stops_the_pass(self):
        state = self._started(dms=("D1", "D2"))
        msgs = {"D1": [{"ts": "1050.0", "user": "U1"}], "D2": [{"ts": "1060.0", "user": "U1"}]}
        client = self.Client(msgs, dms=("D1", "D2"), info_error=slack.RateLimited("conversations.info", 30))
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False)])
        self.assertEqual((state["rate_limited"], state["next"]), (30, 1), "D1 was read whole; D2 is first next pass")
        self.assertNotIn("read_cursor_off", state, "a rate limit is not a missing cursor")

    # A message that addresses Claude or athena rings even when the human read it in Slack: someone asking HQ in the human's DM
    # was once read there first and never answered. The strings here are made up.
    def test_a_dm_message_addressed_to_claude_at_or_before_last_read_still_rings(self):
        state = self._started()
        msgs = [{"ts": "1050.0", "user": "U1", "text": "Claude, a made-up question about the widget"},
                {"ts": "1060.0", "user": "U1", "text": "an unaddressed made-up note"}]
        client = self.Client({"D1": msgs}, last_read={"D1": "1060.0"})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False)], "the addressed one only")
        cases = [(t, [("D1", 1, True, False)]) for t in ("hi ATHENA", "ping <@U0CLAUDE01> please", "see <@U0CLAUDE01|x>",
                                                         "thanks claude!")]
        cases += [(t, []) for t in ("claudette made it", "the athenaeum opens", "<@U0CLAUDE02> hi", "")]
        for text, expected in cases:
            ts = f"{state['polled'] + 50:.1f}"
            client = self.Client({"D1": [{"ts": ts, "user": "U1", "text": text}]}, last_read={"D1": ts})
            self.assertEqual(slack.poll(client, state, [], now=state["polled"] + 100, claude_user="U0CLAUDE01"), expected, text)

    def test_a_thread_reply_addressed_to_athena_at_or_before_last_read_still_rings(self):
        state = self._started()
        head, thread = _thread({"ts": "500.0", "user": "ME"}, {"ts": "1050.0", "user": "U1", "text": "athena: a made-up ask"},
                               {"ts": "1060.0", "user": "U1", "text": "an unaddressed made-up reply"})
        head["last_read"] = "1060.0"
        client = self.Client({"D1": [head]}, {("D1", "500.0"): thread})
        self.assertEqual(slack.poll(client, state, [], now=1100.0), [("D1", 1, True, False, "500.0")], "the addressed one only")

    def test_a_watched_channels_message_addressed_to_claude_at_or_before_last_read_still_rings(self):
        state = self._started(channels=["C1"])
        msgs = [{"ts": "1050.0", "user": "U1", "text": "Hi Claude, a made-up request"},
                {"ts": "1060.0", "user": "U1", "text": "an unaddressed made-up message"}]
        client = self.Client({"C1": msgs}, dms=(), last_read={"C1": "1060.0"})
        self.assertEqual(slack.poll(client, state, ["C1"], now=1100.0), [("C1", 1, False, False)], "the addressed one only")
        head, thread = _thread({"ts": "1070.0", "user": "ME"}, {"ts": "1150.0", "user": "U1", "text": "claude, a made-up follow-up"},
                               {"ts": "1160.0", "user": "U1", "text": "an unaddressed made-up reply"})
        head["last_read"] = "1160.0"
        client = self.Client({"C1": [head]}, {("C1", "1070.0"): thread}, dms=())
        self.assertEqual(slack.poll(client, state, ["C1"], now=1200.0), [("C1", 1, False, False, "1070.0")], "a channel thread too")

    def test_the_humans_own_message_mentioning_claude_does_not_ring(self):
        state = self._started()
        msgs = [{"ts": "1050.0", "user": "ME", "client_msg_id": "x", "text": "Claude, a made-up note to self"},
                {"ts": "1060.0", "user": "ME", "app_id": CLAUDE_APP, "text": "athena here, a made-up reply"}]
        head, thread = _thread({"ts": "500.0", "user": "U1"},
                               {"ts": "1070.0", "user": "ME", "client_msg_id": "y", "text": "hi claude, made up"},
                               {"ts": "1080.0", "user": "ME", "app_id": CLAUDE_APP, "text": "<@U0CLAUDE01> made up"})
        head["last_read"] = "1080.0"
        client = self.Client({"D1": [head] + msgs}, {("D1", "500.0"): thread}, last_read={"D1": "1080.0"})
        self.assertEqual(slack.poll(client, state, [], active_minutes=0, now=1100.0, claude_user="U0CLAUDE01"), [])

    def test_no_message_text_reaches_the_state_file_or_the_log(self):
        base = time.time()
        self.stub("security", "a-token")
        secret = "Claude, zq-made-up-sentinel-7731"
        ts = f"{base + 100:.6f}"
        clients = [self.Client({}, dms=("D0ABCDEF1",)),
                   self.Client({"D0ABCDEF1": [{"ts": ts, "user": "U1", "text": secret}]}, dms=("D0ABCDEF1",),
                               last_read={"D0ABCDEF1": ts})]
        with mock.patch.object(slack, "Client", lambda token: clients.pop(0)):
            slack.tick(caps.CTX, base)
            lines = slack.tick(caps.CTX, base + 101)
        self.assertEqual([line.text for line in lines], ["slack-new D0ABCDEF1 1 dm"], "it rang, read or not")
        root = store.path("slack-rex.json").parent
        files = [f for f in root.rglob("*") if f.is_file()]
        self.assertIn(store.path("slack-rex.json"), files)
        for f in files:
            self.assertNotIn("zq-made-up-sentinel", f.read_text(errors="replace"), f)

    def test_an_unavailable_read_cursor_is_logged_once(self):
        base = time.time()
        self.stub("security", "a-token")
        error = slack.SlackError("conversations.info: missing_scope")
        clients = [self.Client({}, dms=("D0ABCDEF1",))] + [
            self.Client({"D0ABCDEF1": [{"ts": f"{base + n * 100:.6f}", "user": "U1"}]}, dms=("D0ABCDEF1",), info_error=error)
            for n in (1, 2)]
        with mock.patch.object(slack, "Client", lambda token: clients.pop(0)):
            slack.tick(caps.CTX, base)
            for n in (1, 2):
                lines = slack.tick(caps.CTX, base + n * 100 + 1)
                self.assertEqual([line.text for line in lines], ["slack-new D0ABCDEF1 1 dm"], "it still rings")
        log = store.path("logs", "watch-suppressed.log").read_text()
        self.assertEqual(log.count("slack read cursor unavailable"), 1, log)
        self.assertIn("missing_scope", log)


class Clamshell(Case):
    """A public module now, off by default: these run it from the config list, as `modules load clamshell` leaves it."""
    BATT = "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t{}%; charging"

    def setUp(self):
        super().setUp()
        self.write_config(rex={"modules": ["clamshell"]})
        self.clamshell = caps.get("clamshell")
        self.assertIsNotNone(self.clamshell)

    def test_power(self):
        self.assertTrue(self.clamshell.parse_power(self.BATT.format(80))[0])
        self.assertFalse(self.clamshell.parse_power(self.BATT.format(10))[0])
        self.assertFalse(self.clamshell.parse_power("Now drawing from 'Battery Power'\n")[0])
        self.assertFalse(self.clamshell.parse_power("")[0])

    def test_decide(self):
        fresh = {"ts": 1000, "hq_alive": True}
        self.assertTrue(self.clamshell.decide(True, "ok", True, fresh, 1000)["awake"])
        battery = self.clamshell.decide(False, "on battery", True, fresh, 1000)
        self.assertEqual((battery["awake"], battery["sleep_now"]), (False, True))
        self.assertFalse(self.clamshell.decide(True, "ok", True, {"ts": 0, "hq_alive": True}, 1000)["awake"])
        self.assertFalse(self.clamshell.decide(True, "ok", True, {"ts": 1000, "hq_alive": False}, 1000)["awake"])
        self.assertFalse(self.clamshell.decide(True, "ok", None, None, 1000)["sleep_now"])

    def test_with_no_stub_power_is_never_read(self):
        os.environ.pop("ATHENA_WORLD_STUBS")
        with self.assertRaises(world.Off):
            self.clamshell.current(1000)
        self.assertEqual(self.clamshell.checks(caps.CTX)[0].detail, "not read here")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Dash(Case):
    def setUp(self):
        super().setUp()
        self.port = _free_port()
        os.environ["ATHENA_DASH_PORT"] = str(self.port)
        config.reset()
        items.add("Is <script>alert(1)</script> safe?", name="Evil <b>", kind="decision", options=["Yes"], rec="yes",
                  body="# Title\n\n<img src=x onerror=alert(1)>\n\n[bad](javascript:alert(1)) [ok](https://example.com)")
        self.proc = subprocess.Popen([str(self._bin()), "dash", "run"], env=os.environ, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self._stop)
        for _ in range(100):
            try:
                self._get("/healthz")
                break
            except OSError:
                time.sleep(0.05)

    def _bin(self):
        from harness import BIN
        return BIN

    def _stop(self):
        self.proc.terminate()
        self.proc.wait()

    def _get(self, path, host=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers={"Host": host} if host else {})
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode()

    def _post(self, path, body, token=None, origin=True):
        headers = {"Content-Type": "application/json"}
        if origin:
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
        if token:
            headers["X-Athena-Token"] = token
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", json.dumps(body).encode(), headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as exc:
            return exc.code

    def _token(self):
        page = self._get("/")[1]
        return page.split('name="athena-token" content="')[1].split('"')[0]

    def test_open_items_on_the_page_and_escaped(self):
        status, page = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn('id="ask-a1"', page)
        self.assertIn("&lt;script&gt;alert(1)", page)
        self.assertNotIn("<script>alert(1)", page)

    def test_item_view_drops_raw_html_and_bad_links(self):
        page = self._get("/item/a1")[1]
        self.assertNotIn("<img", page)
        self.assertNotIn('href="javascript', page)
        self.assertIn('href="https://example.com"', page)

    def test_another_host_is_refused(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self._get("/", host="evil.example")
        self.assertEqual(caught.exception.code, 421)

    def test_writes_need_token_and_origin(self):
        body = {"item": "a1", "option": "yes"}
        self.assertEqual(self._post("/api/action", body), 403)
        self.assertEqual(self._post("/api/action", body, token=self._token(), origin=False), 403)
        self.assertEqual(self._post("/api/action", {"item": "a1", "option": "nope"}, token=self._token()), 422)
        self.assertEqual(self._post("/api/action", body, token=self._token()), 202)
        self.assertEqual(self._post("/api/action", body, token=self._token()), 422, "answered: the page offers it no more")
        line = list(store.read_lines(store.path("actions.jsonl")))[0]
        self.assertEqual((line["item"], line["option"], line["status"]), ("a1", "yes", "queued"))

    def test_done_is_written_by_the_page_itself(self):
        self.assertEqual(self._post("/api/item", {"item": "a1", "do": "done"}, token=self._token()), 200)
        self.assertTrue(items.load()["items"][0]["resolved"])

    def test_a_broken_state_file_never_takes_the_page_down(self):
        store.path("watch.json").write_text("{ broken")
        store.path("ledger.jsonl").write_text('{"event":"update","name":"ghost"}\n')
        store.path("health.json").write_text("nope")
        self.assertEqual(self._get("/")[0], 200)

    def test_health_is_never_green_without_a_fresh_check(self):
        now = time.time()
        health = lambda m: view.health_view(state.parse_health(m) if m is not None else None, now).state  # noqa: E731
        self.assertEqual(health(None), "unknown")
        self.assertEqual(health({"ts": now - 500, "ok": True}), "unknown")
        self.assertEqual(health({"ts": now, "ok": True}), "ok")
        self.assertEqual(health({"ts": now, "ok": False, "problems": [{"check": "x"}]}), "bad")

    def test_a_test_runs_cleanup_stops_its_own_dash_and_nothing_else(self):
        """dash.on() starts the dash in a session of its own, so a run cut short left it serving."""
        store.write_json(store.path("run", "dash.json"), {"pid": self.proc.pid, "port": self.port})
        other = subprocess.Popen(["sleep", "60"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        for n, pid in enumerate((other.pid, -1, 0, 1, "x")):
            (self.tmp / f"s{n}" / "run").mkdir(parents=True)
            (self.tmp / f"s{n}" / "run" / "dash.json").write_text(json.dumps({"pid": pid, "port": 1}))
        ps = self.tmp / "ps-commands"  # what the real ps says of each, `ps -ww -o command= -p <pid>`; the sandbox can't run it
        ps.write_text(f"#!/bin/sh\ncase \"$5\" in\n{self.proc.pid}) echo '/usr/bin/python3 -I -S -c import sys\\012from athena.cli import main {ROOT} dash run' ;;\n"
                      "*) echo 'sleep 60' ;;\nesac\n")
        ps.chmod(0o755)
        done = subprocess.run(["sh", str(ROOT / "scripts" / "stop-dashes.sh"), str(self.tmp)], capture_output=True, text=True, timeout=30,
                              env={**os.environ, "ATHENA_STOP_DASHES_PS": str(ps)})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIsNotNone(self.proc.wait(timeout=10))
        self.assertIsNone(other.poll(), "a pid file naming something that isn't a dash stops nothing")
        for script in ("test.sh", "smoke.sh"):
            self.assertIn("stop-dashes.sh", (ROOT / "scripts" / script).read_text(), script)

    def test_markdown(self):
        self.assertIn("<table>", markdown.render("|a|b|\n|-|-|\n|1|2|"))
        self.assertIn("<li>x</li>", markdown.render("- x"))
        self.assertNotIn("<b>", markdown.render("<b>"), "raw HTML is omitted, as goldmark omitted it")


class Bus_(Case):
    def test_the_gate_and_state_changes_reach_the_bus(self):
        hooks.apply({"hook_event_name": "Stop", "last_assistant_message": "hi", "cwd": str(self.tmp)}, "w")
        topics = [e["topic"] for e in bus.tail(0)[0]]
        self.assertIn("worker.gate", topics)
