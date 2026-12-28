"""Slack thread status (`athena thread`): the rules that compute a linked thread's status, the swap that leaves exactly one mapped
reaction on its root, links from the CLI and from spawn, the dry run, and the watch's pass. Slack is always a fake here."""
import io
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from harness import Case, spawn_record

from athena.caps import items, prs, report, slack, spawn, threads, watch
from athena.caps.threads import rules
from athena.cli import UserError, _parsed
from athena.kernel import caps, ledger, store, world

HEAD = "abcdef1234567"
CHANNEL, TS = "C0TESTCHAN", "1700000000.000100"
KEY = f"{CHANNEL}:{TS}"
EMOJI = threads.DEFAULTS["emoji"]


def open_pr(**more):
    return {"state": "OPEN", "draft": False, "review": "REVIEW_REQUIRED", "checks": "success", "head": HEAD, "threads": 0,
            "auto_merge": False, "queued": False, **more}


def live(**more):
    return {"state": "live", "phase": "live", "activity": "working", **more}


class Rules(Case):
    """One test per rule, first match wins."""

    def status(self, **facts):
        return rules.computed(facts)

    def test_1_done_when_the_linked_item_is_resolved(self):
        self.assertEqual(self.status(item={"resolved": True}, worker=live(), pr=open_pr(checks="failure")), "done")

    def test_1_done_when_the_pr_merged_and_nothing_later_is_open(self):
        self.assertEqual(self.status(pr={"state": "MERGED"}, worker=live(activity="idle")), "done")
        self.assertEqual(self.status(pr={"state": "MERGED"}, worker={"state": "retired"}), "done")

    def test_1_a_merged_pr_is_not_done_while_an_item_says_otherwise(self):
        facts = {"pr": {"state": "MERGED"}, "item": {"resolved": False}, "open_items": [{"kind": "request", "next": "athena"}]}
        self.assertNotEqual(rules.computed(facts), "done")
        self.assertNotEqual(self.status(pr={"state": "MERGED"}, worker=live(activity="working")), "done")

    def test_2_question_from_an_open_decision_for_the_human(self):
        facts = {"open_items": [{"kind": "decision", "next": "you"}], "worker": live(), "pr": open_pr(checks="failure")}
        self.assertEqual(rules.computed(facts), "question")
        facts["open_items"] = [{"kind": "decision", "next": "athena"}]
        self.assertEqual(rules.computed(facts), "error")

    def test_2_question_from_a_blocked_or_needs_context_report(self):
        for status in ("BLOCKED", "NEEDS_CONTEXT"):
            self.assertEqual(self.status(worker=live(report={"status": status})), "question")
        self.assertEqual(self.status(worker={"state": "retired", "report": {"status": "BLOCKED"}}), None)

    def test_3_approval_is_the_humans_merge(self):
        pr = open_pr(review="APPROVED")
        self.assertEqual(self.status(pr=pr, human_merge=True, worker=live()), "approval")
        self.assertNotEqual(self.status(pr=pr, human_merge=False, worker=live()), "approval")
        self.assertNotEqual(self.status(pr={**pr, "threads": 1}, human_merge=True), "approval")
        self.assertNotEqual(self.status(pr={**pr, "threads": None}, human_merge=True), "approval")
        self.assertNotEqual(self.status(pr={**pr, "checks": "pending"}, human_merge=True), "approval")
        self.assertEqual(self.status(pr={**pr, "auto_merge": True}, human_merge=True), "queued")
        self.assertEqual(self.status(pr={**pr, "checks": "none", "no_ci": True}, human_merge=True), "approval")

    def test_4_error_when_checks_fail_at_the_head(self):
        self.assertEqual(self.status(pr=open_pr(checks="failure", auto_merge=True), worker=live()), "error")

    def test_5_queued_with_auto_merge_or_a_merge_queue(self):
        self.assertEqual(self.status(pr=open_pr(auto_merge=True), worker=live()), "queued")
        self.assertEqual(self.status(pr=open_pr(queued=True, checks="pending"), worker=live()), "queued")

    def test_6_pr_ready_when_athenas_review_passed_at_the_head(self):
        review = {"verdict": "pass", "head": HEAD[:7]}
        self.assertEqual(self.status(pr=open_pr(), review=review, worker=live()), "pr-ready")
        self.assertEqual(self.status(pr=open_pr(review="APPROVED"), review=review, human_merge=False), "pr-ready")
        self.assertNotEqual(self.status(pr=open_pr(head="1234567deadbee"), review=review, worker=live()), "pr-ready")
        self.assertNotEqual(self.status(pr=open_pr(checks="pending"), review=review, worker=live()), "pr-ready")

    def test_7_revising_on_a_failed_review_threads_or_changes_requested(self):
        self.assertEqual(self.status(pr=open_pr(), review={"verdict": "fail", "head": HEAD}, worker=live()), "revising")
        passed = {"verdict": "pass", "head": HEAD}
        self.assertEqual(self.status(pr=open_pr(threads=2), review=passed, worker=live()), "revising")
        self.assertEqual(self.status(pr=open_pr(review="CHANGES_REQUESTED"), review=passed, worker=live()), "revising")

    def test_8_paused_from_an_explicit_waiting_field(self):
        self.assertEqual(self.status(worker=live(report={"status": "BLOCKED", "waiting": "env"})), "paused")
        self.assertEqual(self.status(worker=live(report={"status": "IN_PROGRESS", "waiting": "vm"})), "paused")
        self.assertEqual(self.status(open_items=[{"kind": "request", "next": "athena", "waiting": "load"}], worker=live()), "paused")
        self.assertEqual(self.status(worker=live(report={"status": "IN_PROGRESS", "concerns": ["waiting on an env slot"]})),
                         "building")  # words in a concern are never matched

    def test_9_booting_while_the_preview_environment_builds(self):
        self.assertEqual(self.status(pr=open_pr(checks="pending", preview_building=True), worker=live()), "booting")

    def test_10_building_and_starting(self):
        self.assertEqual(self.status(worker=live()), "building")
        self.assertEqual(self.status(worker=live(activity="idle"), pr=open_pr(draft=True)), "building")
        self.assertEqual(self.status(worker=live(phase="pending")), "starting")
        self.assertEqual(self.status(worker=live(phase="launching")), "starting")

    def test_no_rule_matches_nothing_linked(self):
        self.assertIsNone(rules.computed({}))
        self.assertIsNone(rules.computed({"worker": {"state": "retired"}}))

    def test_the_table_is_in_rule_order(self):
        self.assertEqual(rules.STATUSES, ("done", "question", "approval", "error", "queued", "pr-ready", "revising", "paused",
                                          "booting", "building", "starting"))


class Sticky(Case):
    def test_a_sticky_status_stands_over_every_rule_but_question_and_approval(self):
        self.assertEqual(rules.expected({"worker": live()}, "thread"), "thread")
        self.assertEqual(rules.expected({"pr": open_pr(checks="failure")}, "thread"), "thread")
        self.assertEqual(rules.expected({"item": {"resolved": True}}, "thread"), "thread")
        self.assertEqual(rules.expected({}, "thread"), "thread")

    def test_question_and_approval_take_over_and_the_sticky_status_comes_back(self):
        asking = {"worker": live(report={"status": "BLOCKED"})}
        self.assertEqual(rules.expected(asking, "thread"), "question")
        self.assertEqual(rules.expected({"pr": open_pr(review="APPROVED"), "human_merge": True}, "thread"), "approval")
        self.assertEqual(rules.expected({"worker": live(report={"status": "IN_PROGRESS"})}, "thread"), "thread")


class Plan(Case):
    def test_a_swap_removes_the_old_mapped_ones_and_keeps_the_rest(self):
        add, remove = rules.plan(["eyes", "status-building", "status-error"], "question", EMOJI)
        self.assertEqual(add, ["status-question"])
        self.assertEqual(sorted(remove), ["status-building", "status-error"])

    def test_nothing_to_do_when_it_already_shows(self):
        self.assertEqual(rules.plan(["status-question", "eyes"], "question", EMOJI), ([], []))

    def test_no_status_touches_nothing(self):
        self.assertEqual(rules.plan(["status-building"], None, EMOJI), ([], []))


class FakeSlack:
    """reactions.get/add/remove on one root, as Slack answers them; every call recorded."""

    def __init__(self, mine=(), others=(), me="UME"):
        self.mine, self.others, self.me, self.calls = list(mine), list(others), me, []

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == "auth.test":
            return {"user_id": self.me}
        assert method == "reactions.get", method
        reactions = [{"name": n, "users": [self.me]} for n in self.mine] + [{"name": n, "users": ["UOTHER"]} for n in self.others]
        return {"message": {"reactions": reactions}}

    def post(self, method, **params):
        self.calls.append((method, params))
        name = params["name"]
        if method == "reactions.add":
            if name in self.mine:
                raise slack.SlackError("reactions.add: already_reacted")
            self.mine.append(name)
        elif method == "reactions.remove":
            if name not in self.mine:
                raise slack.SlackError("reactions.remove: no_reaction")
            self.mine.remove(name)
        return {"ok": True}

    def writes(self):
        return [c for c in self.calls if c[0] in ("reactions.add", "reactions.remove")]

    def mapped(self):
        return [n for n in self.mine if n in set(EMOJI.values()) | {"status-thread"}]


class Linked(Case):
    def setUp(self):
        super().setUp()
        self.repo_path = self.repo()
        spawn_record("w1", self.repo_path, self.repo_path)
        self.hook(state="working")

    def hook(self, **fields):
        store.write_json(store.path("workers", "w1.json"), fields)

    def pr(self, **more):
        store.write_json(store.path("watch.json"), {"workers": {"w1": {"pr": {**open_pr(branch="t/w", slug="acme/web", number=7),
                                                                              **more}}}})

    def sync(self, fake, **kw):
        return threads.sync(client=fake, me=fake.me, connect=lambda: (fake, fake.me), **kw)


class Links(Linked):
    def test_link_list_and_unlink_from_the_cli(self):
        out = self.cli("thread", "link", "w1", CHANNEL, TS)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("status building", out.stdout)
        item = items.add("ship it?", kind="decision", options=["Yes", "No"])
        out = self.cli("thread", "link", item["id"], "C0OTHER1", "1700000001.000200")
        self.assertEqual(out.returncode, 0, out.stderr)
        listed = self.cli("thread", "list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn(f"{KEY}  worker w1  building", listed.stdout)
        self.assertIn(f"C0OTHER1:1700000001.000200  item {item['id']}  question", listed.stdout)
        self.assertEqual(self.cli("thread", "unlink", "C0OTHER1", "1700000001.000200").stdout.strip(), "unlinked")
        self.assertEqual(set(threads.links()), {KEY})

    def test_a_bad_thread_or_an_unknown_target_is_refused(self):
        with self.assertRaises(UserError):
            threads.link("w1", "not-a-channel", TS)
        with self.assertRaises(UserError):
            threads.link("w1", CHANNEL, "yesterday")
        with self.assertRaises(UserError):
            threads.link("nobody", CHANNEL, TS)
        self.assertEqual(threads.links(), {})

    def test_a_worker_and_an_item_share_a_thread_and_relinking_moves_it(self):
        item = items.add("ship it?", kind="request")
        threads.link("w1", CHANNEL, TS)
        threads.link(item["id"], CHANNEL, TS)
        self.assertEqual({k: threads.links()[KEY].get(k) for k in ("worker", "item")}, {"worker": "w1", "item": item["id"]})
        threads.link("w1", "C0OTHER1", "1700000001.000200")
        self.assertNotIn("worker", threads.links()[KEY])
        self.assertEqual(threads.links()["C0OTHER1:1700000001.000200"]["worker"], "w1")

    def test_spawn_slack_thread_links_the_new_worker(self):
        args = _parsed(spawn.commands()["spawn"], ["spawn", "--repo", str(self.repo_path), "--branch", "t/n", "--name", "n1",
                                                   "--cloud", "--slack-thread", KEY])
        launched = {"cloud": True, "branch": "t/n", "session_url": "https://claude.ai/code/session_x", "warning": "w"}
        with mock.patch.object(spawn, "spawn", return_value=launched), redirect_stdout(io.StringIO()), \
                redirect_stderr(io.StringIO()):
            self.assertEqual(spawn._run(args), 0)
        self.assertEqual(threads.links()[KEY]["worker"], "n1")

    def test_spawn_refuses_a_bad_slack_thread_before_launching(self):
        args = _parsed(spawn.commands()["spawn"], ["spawn", "--repo", str(self.repo_path), "--branch", "t/n", "--name", "n1",
                                                   "--slack-thread", "nonsense"])
        with mock.patch.object(spawn, "spawn") as launch, self.assertRaises(UserError):
            spawn._run(args)
        launch.assert_not_called()


class Facts(Linked):
    def test_the_worker_its_report_review_and_pr_reach_the_rules(self):
        self.hook(state="idle", last_report={"status": "DONE", "head": HEAD})
        ledger.append("review", "w1", review={"verdict": "pass", "head": HEAD})
        self.pr()
        with mock.patch.object(prs, "threads", return_value=[]):
            found = threads.facts({"worker": "w1"})
        self.assertEqual(found["pr"]["threads"], 0)
        self.assertEqual(rules.expected(found), "pr-ready")

    def test_approval_needs_the_repo_in_human_merge_repos(self):
        self.pr(review="APPROVED")
        with mock.patch.object(prs, "threads", return_value=[]):
            self.assertEqual(rules.expected(threads.facts({"worker": "w1"})), "building")
            self.write_config(human_merge_repos=["web"])
            self.assertEqual(rules.expected(threads.facts({"worker": "w1"})), "approval")

    def test_a_preview_label_named_in_config_is_booting(self):
        self.write_config(thread_status={"preview_labels": ["preview"]})
        self.pr(checks="pending", labels=["preview"])
        with mock.patch.object(prs, "threads", return_value=[]):
            self.assertEqual(rules.expected(threads.facts({"worker": "w1"})), "booting")

    def test_an_item_for_work_with_no_worker(self):
        item = items.add("rotate the keys", kind="request", next_="athena", waiting="vm")
        self.assertEqual(rules.expected(threads.facts({"item": item["id"]})), "paused")
        items.edit(item["id"], waiting="")
        self.assertIsNone(rules.expected(threads.facts({"item": item["id"]})))
        items.resolve(item["id"])
        self.assertEqual(rules.expected(threads.facts({"item": item["id"]})), "done")

    def test_an_open_decision_naming_the_worker_is_a_question(self):
        items.add("which way?", kind="decision", workers=["w1"], options=["A", "B"])
        self.assertEqual(rules.expected(threads.facts({"worker": "w1"})), "question")

    def test_report_waiting_is_an_explicit_field(self):
        built, _ = report.build("BLOCKED", "make -> fail", path=str(self.repo_path), waiting="env slot")
        self.assertEqual(built["waiting"], "env slot")
        self.assertNotIn("waiting", report.build("BLOCKED", "make -> fail", path=str(self.repo_path))[0])
        self.hook(state="blocked", last_report=built)
        self.assertEqual(rules.expected(threads.facts({"worker": "w1"})), "paused")

    def test_pr_summary_carries_labels_and_pending_checks(self):
        reduced = prs.reduce({"labels": [{"name": "preview"}], "statusCheckRollup": [
            {"name": "deploy-preview", "status": "IN_PROGRESS"}, {"name": "unit", "conclusion": "SUCCESS"}]})
        self.assertEqual(reduced["labels"], ["preview"])
        self.assertEqual(reduced["pending_checks"], ["deploy-preview"])

    def worker_pr(self, cache, now):
        return threads._pr_of_worker(prs, "w1", {"repo": "acme/web", "branch": "t/w"}, {}, cache, now)

    def test_no_pr_yet_is_kept_for_miss_ttl_then_read_again(self):
        cache = {}
        with mock.patch.object(prs, "summary", return_value=None) as summary:
            self.assertIsNone(self.worker_pr(cache, 1000.0))
            self.assertIsNone(self.worker_pr(cache, 1000.0 + threads.MISS_TTL - 1))
            self.assertEqual(summary.call_count, 1)
            self.assertIsNone(self.worker_pr(cache, 1000.0 + threads.MISS_TTL))
            self.assertEqual(summary.call_count, 2)

    def test_a_found_pr_is_kept_for_pr_ttl(self):
        cache, found = {}, open_pr(branch="t/w", slug="acme/web", number=7)
        self.assertLess(threads.MISS_TTL, threads.PR_TTL)
        with mock.patch.object(prs, "summary", return_value=found) as summary:
            self.assertEqual(self.worker_pr(cache, 1000.0), found)
            self.assertEqual(self.worker_pr(cache, 1000.0 + threads.PR_TTL - 1), found)
            self.assertEqual(summary.call_count, 1)
            self.worker_pr(cache, 1000.0 + threads.PR_TTL)
            self.assertEqual(summary.call_count, 2)


class Sync(Linked):
    def test_a_swap_leaves_exactly_one_mapped_reaction(self):
        threads.link("w1", CHANNEL, TS)
        fake = FakeSlack(mine=["status-question", "status-error", "eyes"], others=["status-done"])
        rows = self.sync(fake)
        self.assertEqual(rows[0]["status"], "building")
        self.assertEqual(fake.mapped(), ["status-building"])
        self.assertIn("eyes", fake.mine)  # not in the map: never touched
        self.assertEqual(threads.links()[KEY]["applied"], "building")

    def test_a_status_change_swaps_and_an_unchanged_one_calls_slack_no_more(self):
        threads.link("w1", CHANNEL, TS)
        fake = FakeSlack()
        self.sync(fake)
        self.assertEqual(fake.mapped(), ["status-building"])
        fake.calls.clear()
        self.sync(fake)
        self.assertEqual(fake.calls, [])  # computed status unchanged and its check fresh
        self.hook(state="blocked", last_report={"status": "BLOCKED", "head": HEAD})
        self.sync(fake)
        self.assertEqual(fake.mapped(), ["status-question"])
        self.assertEqual([c[0] for c in fake.writes()], ["reactions.add", "reactions.remove"])

    def test_a_stale_check_reads_the_root_again(self):
        threads.link("w1", CHANNEL, TS)
        fake = FakeSlack()
        self.sync(fake, now=1000.0)
        fake.calls.clear()
        fake.mine.append("status-error")  # someone put another one on by hand
        self.sync(fake, now=1000.0 + 31 * 60)
        self.assertEqual(fake.mapped(), ["status-building"])

    def test_dry_run_writes_nothing(self):
        threads.link("w1", CHANNEL, TS)
        fake = FakeSlack(mine=["status-starting"])
        rows = self.sync(fake, dry=True, force=True)
        self.assertEqual((rows[0]["status"], rows[0]["add"], rows[0]["remove"]), ("building", ["status-building"], ["status-starting"]))
        self.assertEqual(fake.writes(), [])
        self.assertEqual(fake.mine, ["status-starting"])
        self.assertNotIn("applied", threads.links()[KEY])

    def test_dry_run_from_the_cli_needs_no_slack(self):
        threads.link("w1", CHANNEL, TS)
        out = self.cli("thread", "sync", "--dry-run")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(f"dry run: {KEY}  worker w1  building  +status-building", out.stdout)
        self.assertNotIn("reactions.add", "\n".join(self.world_calls()))
        refused = self.cli("thread", "sync")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("Slack can't be reached", refused.stderr)

    def test_a_sticky_reaction_is_kept_and_comes_back_after_a_question(self):
        self.write_config(thread_status={"emoji": {"thread": "status-thread"}, "sticky": ["thread"]})
        threads.link("w1", CHANNEL, TS)
        fake = FakeSlack(mine=["status-thread"])
        self.sync(fake)
        self.assertEqual(fake.mapped(), ["status-thread"])
        self.assertEqual(threads.links()[KEY]["sticky"], "thread")
        self.hook(state="blocked", last_report={"status": "BLOCKED", "head": HEAD})
        self.sync(fake)
        self.assertEqual(fake.mapped(), ["status-question"])
        self.hook(state="working", last_report={"status": "IN_PROGRESS", "head": HEAD})
        self.sync(fake)
        self.assertEqual(fake.mapped(), ["status-thread"])

    def test_a_sticky_reaction_removed_by_hand_is_forgotten(self):
        self.write_config(thread_status={"emoji": {"thread": "status-thread"}, "sticky": ["thread"]})
        threads.link("w1", CHANNEL, TS, sticky="thread")
        fake = FakeSlack()
        self.sync(fake, now=1000.0)
        self.assertEqual(fake.mapped(), ["status-thread"])
        fake.mine.clear()
        self.sync(fake, now=1000.0 + 31 * 60)
        self.assertIsNone(threads.links()[KEY]["sticky"])
        self.assertEqual(fake.mapped(), ["status-building"])

    def test_a_rate_limit_stops_the_pass_and_holds_slack_off(self):
        threads.link("w1", CHANNEL, TS)
        fake = FakeSlack()
        fake.call = mock.Mock(side_effect=slack.RateLimited("reactions.get", 30))
        self.sync(fake, now=1000.0)
        self.assertEqual(fake.writes(), [])
        other = FakeSlack()
        self.sync(other, now=1010.0)
        self.assertEqual(other.calls, [])

    def test_a_failed_read_waits_before_the_next_try(self):
        threads.link("w1", CHANNEL, TS)
        fake = FakeSlack()
        fake.call = mock.Mock(side_effect=slack.SlackError("reactions.get: message_not_found"))
        rows = self.sync(fake, now=1000.0)
        self.assertEqual(rows[0]["error"], "reactions.get: message_not_found")
        self.sync(fake, now=1010.0)
        self.assertEqual(fake.call.call_count, 1)

    def test_the_watch_loop_runs_the_sync(self):
        threads.link("w1", CHANNEL, TS)
        fake = FakeSlack()
        self.addCleanup(setattr, threads, "wait", False)
        threads.wait = True
        with mock.patch.object(threads, "_client", return_value=(fake, fake.me)):
            watch.step(caps.CTX, {}, 0, watch.Dedupe(None))
        self.assertEqual(fake.mapped(), ["status-building"])

    def test_no_link_no_slack(self):
        with mock.patch.object(threads, "_client") as client:
            self.assertEqual(threads.sync(), [])
            self.assertEqual(threads.tick(caps.CTX, 0.0), [])
        client.assert_not_called()


class Writes(Case):
    def test_post_sends_a_form_body_with_the_token_in_the_header(self):
        sent = {}

        class Answer(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def urlopen(request, timeout=None):
            sent.update(url=request.full_url, method=request.get_method(), body=request.data,
                        auth=request.get_header("Authorization"))
            return Answer(b'{"ok": true}')
        with mock.patch.object(world, "require"), mock.patch.object(urllib.request, "urlopen", urlopen):
            slack.Client("xoxp-test").post("reactions.add", channel=CHANNEL, timestamp=TS, name="status-done")
        self.assertEqual(sent["method"], "POST")
        self.assertEqual(sent["url"], "https://slack.com/api/reactions.add")
        self.assertIn(b"name=status-done", sent["body"])
        self.assertEqual(sent["auth"], "Bearer xoxp-test")

    def test_the_door_stays_shut_for_writes(self):
        with self.assertRaises(world.Off):
            slack.Client("t").post("reactions.add", channel=CHANNEL, timestamp=TS, name="x")
