"""A worker's PR in conflict wakes HQ once. GitHub forgets whether a PR merges each time its base moves: it says UNKNOWN for a while,
then CONFLICTING again, and that is the same conflict."""
import json
from unittest import mock

from harness import Case

from athena.caps import prs, status, watch
from athena.kernel import caps, store

A, B = "a" * 40, "b" * 40
CONFLICTS, MERGEABLE = ("w pr conflicts #41", "wake"), ("w pr mergeable #41", "routine")
OPENED = ("w pr opened https://github.com/o/r/pull/41", "wake")


def pr(mergeable, head=A, number=41):
    data = {"number": number, "url": f"https://github.com/o/r/pull/{number}", "state": "OPEN", "headRefOid": head, "headRefName": "b"}
    return prs.reduce(data if mergeable is None else {**data, "mergeable": mergeable})


def written_by_1_0_3(mergeable):
    """A worker in the snapshot 1.0.3 kept: GitHub's answer of that round, and nothing about the one before."""
    return {"w": {"state": "idle", "detail": None, "report": None, "last_report": None, "pr": pr(mergeable),
                  "mergeable": mergeable, "quiet_s": None}}


class OneLineAConflict(Case):
    def setUp(self):
        super().setUp()
        self.start()

    def start(self):
        self.prev = {"w": {"state": "idle", "pr": None}}
        self.dedupe = watch.Dedupe()
        self.now = 1_000_000.0

    def rounds(self, *answers, every=watch.REPEAT_AFTER + 300):
        """What the watch tells over one real loop per answer, its state read back as JSON each time. The loops are further apart than
        the dedupe window by default, so a line that comes once does so for what the watch remembers."""
        told = []
        row = {"name": "w", "state": "idle", "branch": "b"}
        for answer in answers:
            self.now += every
            with mock.patch.object(status, "collect", return_value=[row]), mock.patch.object(prs, "fetch_due", return_value=False), \
                    mock.patch.object(caps, "loaded", return_value=[]), mock.patch.dict(prs._latest, {"w": answer}):
                cur, _, lines = watch.step(caps.CTX, self.prev, 0, self.dedupe, now=self.now)
            self.prev = json.loads(json.dumps(cur))
            told += [(line.text, line.kind) for line in lines]
        return told

    def known(self):
        """A PR the watch already knows, and that merges."""
        self.assertEqual(self.rounds(pr("MERGEABLE")), [OPENED])

    def test_the_same_conflict_after_unknown_is_not_told_again(self):
        self.known()
        self.assertEqual(self.rounds(pr("CONFLICTING"), pr("UNKNOWN"), pr("CONFLICTING")), [CONFLICTS])

    def test_nor_after_any_number_of_unknown_or_missing_answers(self):
        self.known()
        self.assertEqual(self.rounds(pr("CONFLICTING"), pr("UNKNOWN"), pr(None), pr(""), pr("UNKNOWN"), pr("CONFLICTING"),
                                     pr("UNKNOWN"), pr("CONFLICTING")), [CONFLICTS])

    def test_a_conflict_that_was_solved_and_came_back_is_told_again(self):
        self.known()
        self.assertEqual(self.rounds(pr("CONFLICTING"), pr("MERGEABLE"), pr("CONFLICTING")), [CONFLICTS, MERGEABLE, CONFLICTS])

    def test_a_new_head_still_in_conflict_is_told_again_even_minutes_later(self):
        for between in ([], [pr("UNKNOWN", B)]):
            with self.subTest(between=len(between)):
                self.start()
                self.known()
                self.assertEqual(self.rounds(pr("CONFLICTING", A), *between, pr("CONFLICTING", B), pr("UNKNOWN", B), pr("CONFLICTING", B),
                                             every=60), [CONFLICTS, CONFLICTS])

    def test_another_pr_from_the_same_head_is_told_for_itself(self):
        self.known()
        self.assertEqual(self.rounds(pr("CONFLICTING"), pr("UNKNOWN", number=42), pr("CONFLICTING", number=42)),
                         [CONFLICTS, ("w pr conflicts #42", "wake")])

    def test_a_first_look_that_says_unknown_then_conflicting_is_told_once(self):
        self.assertEqual(self.rounds(pr("UNKNOWN"), pr("CONFLICTING"), pr("UNKNOWN"), pr("CONFLICTING")), [OPENED, CONFLICTS])

    def test_a_pr_already_in_conflict_at_the_first_look_is_told_once(self):
        self.assertEqual(self.rounds(pr("CONFLICTING"), pr("UNKNOWN"), pr("CONFLICTING")), [OPENED, CONFLICTS])

    def test_mergeable_after_a_conflict_is_still_told_past_an_unknown(self):
        self.known()
        for head in (A, B):
            with self.subTest(head=head[0]):
                self.assertEqual(self.rounds(pr("CONFLICTING"), pr("UNKNOWN", head), pr("MERGEABLE", head)), [CONFLICTS, MERGEABLE])

    def test_a_restart_remembers_what_was_told(self):
        self.known()
        self.rounds(pr("CONFLICTING"), pr("UNKNOWN"))
        store.write_json(store.path("run", "watch-state.json"), {"snapshot": self.prev})
        kept = store.read_dict(store.path("run", "watch-state.json"))["snapshot"]
        from_the_dashs_file = watch._seen_by_the_last_watch()
        for prev in (kept, from_the_dashs_file):
            self.prev, self.dedupe = prev, watch.Dedupe()
            self.assertEqual(self.rounds(pr("UNKNOWN"), pr("CONFLICTING")), [])

    def test_a_state_file_of_1_0_3_tells_no_old_conflict(self):
        for was in ("CONFLICTING", "UNKNOWN"):  # UNKNOWN: it may have told this one already, and did not keep whether it had
            with self.subTest(was=was):
                self.prev = written_by_1_0_3(was)
                self.assertEqual(self.rounds(pr("CONFLICTING"), pr("UNKNOWN"), pr("CONFLICTING")), [])
                self.assertEqual(self.rounds(pr("CONFLICTING", B)), [CONFLICTS], "a new one is told")

    def test_a_state_file_of_1_0_3_still_tells_what_is_new(self):
        self.prev = written_by_1_0_3("MERGEABLE")
        self.assertEqual(self.rounds(pr("UNKNOWN"), pr("CONFLICTING")), [CONFLICTS])
        self.prev = written_by_1_0_3("CONFLICTING")
        self.assertEqual(self.rounds(pr("UNKNOWN"), pr("MERGEABLE")), [MERGEABLE])
