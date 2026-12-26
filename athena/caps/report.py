"""`athena report`: a worker files its report here, not in the chat. The Stop hook's gate takes it in when the turn ends."""
import json
import os
import re

from athena.cli import UserError
from athena.kernel import caps, gitops, ledger, store

SUMMARY = "a worker files its report (head and PR filled in); the Stop hook's gate takes it in when its turn ends"
STATUSES = ("DONE", "DONE_WITH_CONCERNS", "IN_PROGRESS", "BLOCKED", "NEEDS_CONTEXT")


def _worker() -> str:
    name = (os.environ.get("ATHENA_WORKER") or "").strip()
    if not store.valid_name(name):
        raise UserError("athena report is for a worker's own session: ATHENA_WORKER names no worker here")
    return name


def _worktree(name) -> str:
    """The worktree its gate checks: the one on record, else where the command runs."""
    found = ledger.get(name) or {}
    path = found.get("path")
    return path if path and os.path.isdir(path) else os.getcwd()


def _open_pr(path, branch):
    """(url or "", why it could not say or None). Only an open PR counts; a repo not on GitHub has none, and gh is never asked."""
    try:
        slug = gitops.github_slug(path)
    except gitops.GitError:
        return "", None
    prs = caps.get("prs")
    if not slug or not branch or not prs:
        return "", None
    try:
        found = json.loads(prs.gh("pr", "view", branch, "--repo", slug, "--json", "url,state", timeout=20) or "null")
    except prs.GhError as exc:
        return ("", None) if "no pull requests found" in str(exc).lower() else ("", f"gh could not say which PR is open: {exc}")
    except ValueError:
        return "", "gh's answer did not parse"
    if isinstance(found, dict) and str(found.get("state") or "").upper() == "OPEN":
        return str(found.get("url") or ""), None
    return "", None


def build(status, verify, decisions=(), concerns=(), path=None, waiting=None) -> tuple:
    """(report, a note on the PR lookup or None). The fields are today's, so every reader reads it as it read a typed line."""
    path = path or os.getcwd()
    head = gitops.git(path, "rev-parse", "HEAD", check=False) or ""
    head = head if re.fullmatch(r"[0-9a-f]{7,64}", head) else ""  # a repo with no commit prints "HEAD", not a sha
    branch = gitops.git(path, "rev-parse", "--abbrev-ref", "HEAD", check=False) or ""
    pr, note = _open_pr(path, branch if branch != "HEAD" else "")
    report = {"status": status, "pr": pr, "head": head, "verify": verify, "decisions": list(decisions), "concerns": list(concerns)}
    waiting = " ".join(str(waiting or "").split())[:40]
    if waiting:
        report["waiting"] = waiting  # a resource it waits on: a linked Slack thread shows paused, not question
    return report, note


def _again(hooks, name, path) -> tuple:
    """(the last report as it was, its summary, why it can't be filed again or None)."""
    report, summary, lost = hooks.last_filed(name)
    run = 'run `athena report --status <status> --verify "<command> -> pass|fail"` instead'
    if lost:
        return None, "", f"your newest report was dropped before its turn ended, so {run}"
    if not report:
        return None, "", f"there is no earlier report to file again, so {run}"
    status = str(report.get("status") or "").upper()
    if status not in hooks.DONE:
        return None, "", f"your last report was {status or 'without a status'}, and only a DONE can be filed again, so {run}"
    head = gitops.git(path, "rev-parse", "--verify", "HEAD", check=False) or ""
    if head and not hooks.same_head(report.get("head"), head):
        return None, "", (f"this worktree's head is now {head[:12]}, not your last report's {str(report.get('head') or 'none')[:12]}, "
                          f"so run VERIFY on it, then {run}")
    return report, summary, None


def _configure(p):
    p.add_argument("--unchanged", action="store_true",
                   help="file your last DONE again as it was, when a message woke you with nothing to do; takes no other flag")
    p.add_argument("--status", type=str.upper, choices=STATUSES, help="required without --unchanged")
    p.add_argument("--verify", help='"<command> -> pass|fail"; required without --unchanged')
    p.add_argument("--decision", action="append", default=[], help="one short line; repeat for more")
    p.add_argument("--concern", action="append", default=[], help="one short line; repeat for more")
    p.add_argument("--summary", help="what you did, in a sentence or two; else your last chat message stands")
    p.add_argument("--waiting", help="with BLOCKED: the resource you wait on (env, vm, load), not a question for the human")
    p.set_defaults(usage_error=p.error)


def _check_flags(args):
    """`--unchanged` alone, or both of --status and --verify, told as argparse tells it."""
    if args.unchanged:
        given = [f"--{flag}" for flag in ("status", "verify", "decision", "concern", "summary", "waiting")
                 if getattr(args, flag) not in (None, [])]
        if given:
            args.usage_error(f"--unchanged files your last report as it was, so it can't be combined with {', '.join(given)}")
        return
    missing = [f"--{flag}" for flag in ("status", "verify") if getattr(args, flag) is None]
    if missing:
        args.usage_error(f"the following arguments are required: {', '.join(missing)}")


def _run(args):
    _check_flags(args)
    name = _worker()
    hooks = caps.get("hooks")
    if not hooks:
        raise UserError("the hooks capability is off, so no gate would read a report")
    path = _worktree(name)
    note = None
    if args.unchanged:
        report, summary, why = _again(hooks, name, path)
    else:
        (report, note), summary, why = build(args.status, args.verify, args.decision, args.concern, path, args.waiting), args.summary, None
    why = why or hooks.refusal("", report, path, name)
    if why:
        print(f"not filed: {why}" + (f" ({note})" if note else ""))
        return 1
    hooks.file_report(name, report, summary)
    pr = report.get("pr") or ("none: " + note if note else "none")
    print(f"report filed: {report['status']} @ {str(report.get('head') or '')[:12] or 'no commit'}, pr {pr}, verify {report['verify']}. "
          "It stands when this turn ends; end it with a short plain summary.")
    return 0


def commands():
    return {"report": caps.Command(SUMMARY, _configure, _run)}
