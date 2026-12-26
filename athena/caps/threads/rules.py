"""The status a linked Slack thread's root should carry, from athena's own data, by fixed rules: the first that matches wins.

Pure: no files, no network, no clock. `expected(facts, sticky)` takes the facts the thread capability gathered and returns a status
name, or None when no rule matches (the root's reactions are then left as they are). `plan(mine, status, emoji)` says which mapped
reactions to add and remove so that exactly one remains. Everything here is in RULES, one row per status, so it can be audited
from this file alone; docs/configuration.md carries the same table.

facts, every key optional:
    item          the item linked to the thread: {"resolved", "kind", "next", "waiting"}
    open_items    open items linked to the thread (the linked item, and items naming the linked worker): [{"kind", "next", "waiting"}]
    worker        the linked worker: {"state" (ledger: live, retired, ...), "phase" (ledger.phase), "activity" (its hook state),
                  "report" (its latest filed report: {"status", "head", "waiting", ...})}
    pr            the work's PR, as prs.reduce gives it, plus {"threads": unresolved review threads or None if unknown,
                  "no_ci": the repo runs no CI, "preview_building": its preview environment is building}
    review        athena's latest review of the worker: {"verdict": start|pass|fail, "head"}
    human_merge   the PR's repo is in human_merge_repos
"""

BLOCKED = ("BLOCKED", "NEEDS_CONTEXT")
OVERRIDE_STICKY = ("question", "approval")


def same_head(a, b) -> bool:
    a, b = str(a or "").lower(), str(b or "").lower()
    return min(len(a), len(b)) >= 7 and (a.startswith(b) or b.startswith(a))


def _pr(f) -> dict:
    pr = f.get("pr")
    return pr if isinstance(pr, dict) else {}


def _open(f) -> bool:
    return _pr(f).get("state") == "OPEN"


def _green(f) -> bool:
    pr = _pr(f)
    return pr.get("checks") == "success" or (pr.get("checks") == "none" and pr.get("no_ci") is True)


def _threads(f):
    return _pr(f).get("threads")


def _live(f) -> bool:
    return (f.get("worker") or {}).get("state") == "live"


def _report(f) -> dict:
    report = (f.get("worker") or {}).get("report")
    return report if _live(f) and isinstance(report, dict) else {}


def _review_at_head(f, verdict) -> bool:
    review = f.get("review") or {}
    return review.get("verdict") == verdict and same_head(review.get("head"), _pr(f).get("head"))


def _open_items(f) -> list:
    return [i for i in f.get("open_items") or [] if isinstance(i, dict)]


def done(f) -> bool:
    """The linked item is resolved; or the PR merged and nothing later is open: no open linked item, and the worker isn't working."""
    item = f.get("item")
    if isinstance(item, dict) and item.get("resolved"):
        return True
    if _pr(f).get("state") != "MERGED":
        return False
    working = _live(f) and (f.get("worker") or {}).get("activity") == "working"
    return not _open_items(f) and not working


def question(f) -> bool:
    """An open linked decision waiting on the human, or the live worker's latest report is BLOCKED or NEEDS_CONTEXT without
    saying it waits on a resource (that is paused)."""
    if any(i.get("kind") == "decision" and i.get("next") == "you" for i in _open_items(f)):
        return True
    report = _report(f)
    return str(report.get("status") or "").upper() in BLOCKED and not report.get("waiting")


def approval(f) -> bool:
    """The human's merge: approved, checks green, no unresolved threads, a human-merge repo, and no auto-merge or merge queue."""
    pr = _pr(f)
    return (_open(f) and not pr.get("draft") and pr.get("review") == "APPROVED" and _green(f) and _threads(f) == 0
            and f.get("human_merge") is True and not pr.get("auto_merge") and not pr.get("queued"))


def error(f) -> bool:
    """Checks failing at the PR's head."""
    return _open(f) and _pr(f).get("checks") == "failure"


def queued(f) -> bool:
    """Auto-merge on, or in a merge queue."""
    return _open(f) and bool(_pr(f).get("auto_merge") or _pr(f).get("queued"))


def pr_ready(f) -> bool:
    """athena's review passed at the head, checks green, nothing to revise: waiting on a teammate's review or re-approval."""
    pr = _pr(f)
    return (_open(f) and not pr.get("draft") and _review_at_head(f, "pass") and _green(f)
            and pr.get("review") != "CHANGES_REQUESTED" and not (_threads(f) or 0))


def revising(f) -> bool:
    """athena's review failed at the head, unresolved review threads, or changes requested."""
    return _open(f) and (_review_at_head(f, "fail") or bool(_threads(f) or 0) or _pr(f).get("review") == "CHANGES_REQUESTED")


def paused(f) -> bool:
    """Waiting on a resource, said in an explicit field: the live worker's report `waiting`, or an open linked item's `waiting`."""
    return bool(_report(f).get("waiting")) or any(i.get("waiting") for i in _open_items(f))


def booting(f) -> bool:
    """The PR's preview environment is building (a label or a pending check that config names)."""
    return _open(f) and bool(_pr(f).get("preview_building"))


def building(f) -> bool:
    """A live worker whose goal went out."""
    return _live(f) and (f.get("worker") or {}).get("phase") in ("live", "retiring")


def starting(f) -> bool:
    """A live worker spawned, its goal not yet sent."""
    return _live(f) and (f.get("worker") or {}).get("phase") in ("launching", "pending")


RULES = (
    ("done", done),
    ("question", question),
    ("approval", approval),
    ("error", error),
    ("queued", queued),
    ("pr-ready", pr_ready),
    ("revising", revising),
    ("paused", paused),
    ("booting", booting),
    ("building", building),
    ("starting", starting),
)
STATUSES = tuple(name for name, _ in RULES)


def computed(facts) -> str:
    """The first rule that matches, or None."""
    return next((name for name, rule in RULES if rule(facts or {})), None)


def expected(facts, sticky=None) -> str:
    """The status to show: a sticky status stands unless question or approval applies, and comes back once neither does."""
    status = computed(facts)
    if sticky and status not in OVERRIDE_STICKY:
        return sticky
    return status


def plan(mine, status, emoji) -> tuple:
    """(to add, to remove): the mapped reactions in `mine` (those the token's user put on the root) other than the status's own go,
    and the status's own is added if missing, so exactly one mapped reaction remains. Reactions not in the map are never touched.
    No status, or one with no emoji: nothing changes."""
    want = emoji.get(status) if status else None
    if not want:
        return [], []
    mapped = set(emoji.values())
    present = [name for name in dict.fromkeys(mine) if name in mapped]
    return ([] if want in present else [want]), [name for name in present if name != want]


def status_of(reaction, emoji):
    """The status an emoji name stands for, or None."""
    return next((status for status, name in emoji.items() if name == reaction), None)
