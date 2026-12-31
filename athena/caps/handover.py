"""`athena handover <worker>`: a live cloud worker goes on as a local worker on this Mac, on the same branch.

    asked -> pushed -> checked -> worktree -> flipped -> started -> goal -> cloud session left

The cloud worker commits and pushes everything and stops, and proves it with a record on its side branch (cloud/workdir.py), which
also lists what it wrote outside its work folder. Until the record is there and clean, nothing here changes. Then spawn's own steps
make the worktree, settings, hooks and window; the ledger entry stays the same one, so its name, brief, goal, ticket, reviews,
reports, thread and items carry over. Its conversation comes with `claude --teleport`; where that fails, or with --fresh, a new one
starts from its brief and a summary of the session. A failure before its Claude is up puts it back as the cloud worker it was.
"""
import json
import sys
import time
import uuid
from pathlib import Path

from athena.caps import _cloudevents, _cloudwork
from athena.cli import UserError
from athena.kernel import agents, bus, caps, config, gitops, lab, ledger, store
from athena.kernel.backend import BackendError

SUMMARY = "continue a cloud worker on this Mac: its branch, work files, state and conversation"
PUSH_TIMEOUT = 900  # it may be mid-command, or its VM asleep
LOOK_EVERY = 5
STEPS = """what it does, in order; a failure before step 6 leaves it the cloud worker it was:
  1. asks the cloud worker to commit and push everything (a WIP commit is fine), save its .athena/ folder, and stop
  2. waits for that push, up to --push-timeout seconds, and says what is missing if it never comes
  3. refuses while files it wrote outside its work folder are neither moved in nor confirmed with --temporary
  4. makes the worktree, settings, hooks, report gate and Rex window as `athena spawn` does, and puts .athena/ in it
  5. turns its ledger entry from cloud to local: same name, brief, goal, ticket, thread, reviews, reports and items
  6. brings its conversation over with `claude --teleport`, or with --fresh, or if that fails, starts from the brief and a summary
  7. closes its cloud window and prints the cloud session's link, to archive by hand: Claude Code has no documented command for it"""
SNAPSHOT_OFF = ("--system-prompt-snapshot", "off")  # a teleported conversation keeps the cloud's recorded system prompt, not ours, without it
SUMMARY_PAGES = 5
SUMMARY_LIMIT = 60000
NOTE, SESSION = f"{_cloudwork.FOLDER}/handover.md", f"{_cloudwork.FOLDER}/cloud-session.md"
MOVED = ("cloud", "session_url", "cloud_session", "environment", "path", "backend", "model", "effort", "from_cloud")
PLACE = ("space", "window", "block", "claude_args", "setup_log", "trust_skipped", "worktree_made")


class HandoverError(UserError):
    pass


def ask_text(name, branch, nonce) -> str:
    """What the cloud worker is told. It carries the setup too, for a worker launched before there was one."""
    return (f"Your chief of staff is moving you to the human's Mac, where you go on in this same conversation. Finish the step you are "
            f"in, then hand over:\n"
            f"1. In the checkout, on {branch}, run: `{_cloudwork.setup_command(name, late=True)}`\n"
            f"2. Move every work item you wrote outside the checkout into `{_cloudwork.FOLDER}/`, which git ignores.\n"
            f"3. Commit everything on {branch} (a WIP commit is fine) and push it: `git push origin HEAD:{branch}`.\n"
            f"4. Run `python3 {_cloudwork.FOLDER}/workdir.py handover {nonce}`, do what it says, and run it again until it says "
            f"\"Handed over\".\n"
            f"Then stop. Commit and push nothing after that, on any branch: the work goes on from the Mac.")


def _tip(repo, branch) -> str:
    return gitops.git(repo, "rev-parse", f"refs/remotes/origin/{branch}", check=False)


def wait_for_push(repo, name, branch, nonce, timeout, where, sleep=time.sleep, clock=time.monotonic) -> dict:
    """The worker's record of this handover, once origin's branch is at the commit it names."""
    began, before, deadline, record, trouble = clock(), _tip(repo, branch), clock() + timeout, {}, None
    while True:
        try:
            gitops.git(repo, "fetch", "--quiet", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", fetches=True, timeout=60)
            _cloudwork.fetch(repo, name)
            trouble = None
        except gitops.GitError as exc:  # a network that comes and goes is waited out
            trouble = str(exc)
        found = _cloudwork.record(repo, name)
        record = found if found.get("nonce") == nonce else {}
        if (record.get("ok") or record.get("final")) and record.get("head") == _tip(repo, branch):
            return record
        if clock() >= deadline:
            break
        sleep(min(LOOK_EVERY, max(0.0, deadline - clock())))
    now = _tip(repo, branch)
    moved = f"{branch} moved to {now[:12]}" if now != before else f"{branch} is still at {now[:12]}"
    if trouble:
        why = f"origin could not be read ({trouble})"
    elif not record:
        why = f"{moved}, and its handover record never came: it may be busy, at a usage limit, or waiting on a question"
    elif record.get("problems") or record.get("outside"):
        why = "it still has " + "; ".join([*record.get("problems", []), *([_outside_words(record["outside"])] if record.get("outside") else [])])
    else:
        why = f"{moved}, which is not the {str(record.get('head'))[:12]} it handed over: it pushed again"
    raise HandoverError(f"{name} did not finish its push in {clock() - began:.0f}s: {why}. Nothing changed here, and it is still a cloud "
                        f"worker. Look at {where}, then run this again")


def _outside_words(paths) -> str:
    return f"files outside its work folder: {', '.join(paths[:10])}{', ...' if paths[10:] else ''}"


def check_outside(name, record, temporary):
    """Nothing it wrote outside its work folder is left behind unsaid: each is moved in, or the human or HQ confirms it temporary."""
    confirmed = [p.rstrip("/") for p in temporary]
    left = [p for p in record.get("outside") or [] if not any(p.rstrip("/") == c or p.startswith(c + "/") for c in confirmed)]
    more = int(record.get("outside_more") or 0)
    if left or more:
        listed = "\n".join(f"  {p}" for p in left) + (f"\n  and {more} more" if more else "")
        raise HandoverError(f"{name} wrote these outside its work folder, and they would be lost:\n{listed}\nHave it move them into "
                            f"{_cloudwork.FOLDER}/ (athena send {name} \"...\"), or confirm each as temporary with --temporary <path>, and run "
                            "this again. Nothing changed here, and it is still a cloud worker")


def summary_of(events, report) -> str:
    """The session in words, from its events: what it was told, what it said, and each tool call in a line. No output is copied."""
    lines = ["# The cloud session, before the handover", ""]
    if report:
        lines += ["## Its last report", "", *(f"- {key}: {report[key]}" for key in ("status", "verify", "pr", "head", "concerns", "decisions")
                                              if report.get(key)), ""]
    body = []
    for event in events:
        if event["kind"] == "call":
            body.append(f"- `{event['what'].partition('Claude calls ')[2]}` {' '.join(event['text'].split())[:240]}")
        elif event["kind"] in ("told", "said") and event["text"]:
            body += ["", f"**{'Told' if event['kind'] == 'told' else 'Claude'}** ({event['at'] or '-'} UTC)", "", event["text"], ""]
    text = "\n".join(body).strip()
    cut = len(text) > SUMMARY_LIMIT
    lines += ["## What happened" + (", its newest part" if cut else ""), "", text[-SUMMARY_LIMIT:] or "Its events could not be read."]
    return "\n".join(lines) + "\n"


def _write_notes(name, worker, path, record, restored, teleported, report):
    """`.athena/handover.md` and the session's summary, in the worktree and out of the diff."""
    try:
        events = _cloudevents.newest(worker["cloud_session"], SUMMARY_PAGES)
    except _cloudevents.EventsError as exc:
        events = []
        print(f"warning: the cloud session's events could not be read for the summary: {exc}", file=sys.stderr)
    (Path(path) / SESSION).write_text(summary_of(events, report))
    left = [f"- {p}: git-ignored in the cloud, not copied" for p in record.get("ignored") or []]
    left += [f"- {p}: not copied, as its name reads as a secret" for p in record.get("left_out") or []]
    left += [f"- {p}: not a plain file, not copied" for p in restored["skipped"]]
    (Path(path) / NOTE).write_text("\n".join([
        f"# {name}: handed over from the cloud to this Mac", "",
        f"You were a Claude Code cloud session. You are now a local athena worker in {path}, on the same branch, {worker['branch']}, at "
        f"{record['head'][:12]}.",
        "", "What is different now:",
        f"- The checkout is {path}. The cloud's paths (/home/user/...) and anything running there are gone.",
        "- athena runs here: file your report with `athena report`, not as a commit, and use `gh` as usual.",
        f"- Your work files are in {_cloudwork.FOLDER}/ here, still ignored by git. Nobody reads the cloud's side branch any more.",
        ("- Your conversation came with you." if teleported else "- Your conversation did not come with you.")
        + f" The cloud session in short, with your last report: {SESSION}.",
        *(["", "Left in the cloud:", *left] if left else [])]) + "\n")


def _goal(name, worker, goal, brief) -> str:
    """Its first message here: the goal it was launched with, or the one given now, as a local worker's /goal."""
    note = f"You were handed over from the cloud to this Mac: read {NOTE} first, then carry on."
    condition = goal or worker.get("goal")
    if not condition and not worker.get("first_prompt") and brief.is_file():
        condition = f"{name} is done when each ACCEPTANCE item in the brief is shown met, its VERIFY passes, and a report is filed."
    if condition:
        return caps.get("spawn").goal_text(f"{note} {condition}", brief, bool(worker.get("no_pr")))
    return f"{note} Your task: {worker.get('first_prompt') or 'the one you had.'}"


def _keep_status(name):
    """Its status file, from the branch's reading to its own hooks': the last report stays the last report."""
    target = store.path("workers", f"{name}.json")
    with store.locked(f"locks/{name}.hook.lock"):
        prev = store.read_dict(target)
        store.write_json(target, {**{k: v for k, v in prev.items() if not k.startswith("cloud_")}, "name": name, "state": "starting",
                                  "event": "handover", "ts": time.time(), "report": None,
                                  "last_report": prev.get("report") or prev.get("last_report"), "session_id": None})
    return prev


def _on_branch(path, branch, head):
    """The new worktree at what the worker handed over. A local branch of that name from before is brought up to it, never past it."""
    if gitops.git(path, "rev-parse", "HEAD") != head:
        try:
            gitops.git(path, "merge", "--ff-only", "--quiet", head)
        except gitops.GitError:
            raise HandoverError(f"the local {branch} has commits origin's does not, so it can't be brought to {head[:12]}: push or move them first")
        if gitops.git(path, "rev-parse", "HEAD") != head:
            raise HandoverError(f"the local {branch} is ahead of the {head[:12]} it handed over: push or move those commits first")


def _teleport_left_it(path, branch):
    """Teleport tries to check out the session's own branch; a worker stays on its own."""
    if gitops.git(path, "branch", "--show-current", check=False) != branch:
        gitops.git(path, "switch", "--quiet", branch)


def _stop_local(backend, name, record):
    if record.get("space"):
        agents.kill_if_alive(name, grace=0)
        agents.close(backend, record)
    for key in ("space", "window", "block"):
        record.pop(key, None)


def _put_back(ctx, name, worker, record, status, exc) -> str:
    """The cloud worker as it was, when this Mac could not take it."""
    trouble = None
    try:
        _stop_local(ctx.backend, name, record)
        if record.get("made_worktree"):
            gitops.remove_worktree(record["repo"], record["path"], force=True)  # all of it is on origin: the branch, and the side branch
    except (BackendError, gitops.GitError, OSError) as cleanup:
        trouble = str(cleanup)
    fields = {key: worker.get(key) for key in (*MOVED, *PLACE)}
    if trouble:
        fields["path"] = record.get("path")
    ledger.append("update", name, **fields)
    if status:
        store.write_json(store.path("workers", f"{name}.json"), status)
    said = f"the handover of {name} failed: {exc}. It is still a cloud worker, told to stop: `athena send {name} \"carry on\"` puts it back to work"
    return said + (f". Its leftovers here could not be removed ({trouble})" if trouble else "")


def _start(backend, name, worker, path, brief, record, session, timeout):
    """spawn's own start. `session`: the cloud session to teleport, or None for a new conversation."""
    spawn = caps.get("spawn")
    extra, once = (SNAPSHOT_OFF, ("--teleport", session)) if session else ((), ())
    spawn._start_claude(backend, name, worker.get("label") or name, path, brief, True, False, None, Path(worker["repo"]), record["model"],
                        record["effort"], None, record, extra=extra, once=once, keep_status=True)
    outcome = spawn._wait_started(backend, {**record, "name": name}, timeout)
    if session:
        _teleport_left_it(path, worker["branch"])
    return outcome


def handover(ctx, name, push_timeout=PUSH_TIMEOUT, temporary=(), fresh=False, goal=None, model=None, effort=None, setup=True, force=False,
             force_budget=False, timeout=180.0, say=print) -> dict:
    spawn, cloud = ctx.cap("spawn"), ctx.cap("cloud")
    if not spawn or not cloud:
        raise HandoverError("a handover needs the spawn and cloud capabilities, and one is off (rex.caps)")
    with store.locked(f"locks/handover-{name}.lock", blocking=False) as free:
        if not free:
            raise HandoverError(f"a handover of {name} is already running")
        worker = ledger.get(name)
        if not worker or worker.get("state") != "live":
            raise HandoverError(f"no live worker named {name}")
        if not worker.get("cloud"):
            raise HandoverError(f"{name} is not a cloud worker: it runs here already")
        worker = {**worker, "name": name}
        if not worker.get("cloud_session"):
            raise HandoverError(f"{name} has no cloud session on record, so it can't be asked to push")
        repo, branch = Path(worker["repo"]), worker["branch"]
        spawn.check_launch("claude", force_budget)
        spawn.check_room(1, force_budget)
        spawn._check_capacity(name, force, moving=True)
        backend = spawn.check_backend(ctx)
        path = spawn.worktree_path(repo, branch)
        if path.exists():
            raise HandoverError(f"{path} already exists: retire or move what is there first")
        spawn.check_repo(repo)
        where = cloud.link_of(worker) or "claude.ai/code"
        text = _goal(name, worker, goal, store.path("briefs", f"{name}.md"))  # one too long is refused before the cloud worker is asked

        nonce = uuid.uuid4().hex[:12]
        _cloudwork.publish(repo, name, branch)
        cloud.send(worker, ask_text(name, branch, nonce))
        say(f"1. asked {name} to push everything and stop ({where})")
        record = wait_for_push(repo, name, branch, nonce, push_timeout, where)
        say(f"2. pushed: {branch} at {record['head'][:12]}")
        check_outside(name, record, temporary)
        say("3. nothing is left outside its work folder" + (f", {len(record['outside'])} confirmed temporary" if record.get("outside") else ""))
        try:
            cloud.look(name, worker)  # its last report, which the watch may not have read yet, comes with it
        except (UserError, gitops.GitError, lab.Refused, OSError) as exc:
            print(f"warning: its newest report commit was not read: {exc}", file=sys.stderr)
        out = _land(ctx, backend, name, worker, repo, branch, path, record, fresh, text, model, effort, setup, force, timeout, say)
        out["archive"] = cloud.left_running(worker)
        try:
            cloud.close_pane(backend, name)
        except BackendError as exc:
            out["pane_left_open"] = str(exc)
        say(f"7. {out['archive']}")
        return out


def _land(ctx, backend, name, worker, repo, branch, path, pushed, fresh, text, model, effort, setup, force, timeout, say) -> dict:
    """Steps 4 to 6, on this Mac, each undone if a later one fails before its Claude is up."""
    spawn = ctx.cap("spawn")
    record = {"repo": str(repo), "branch": branch, "model": model or config.get("model"), "effort": effort or config.get("effort"),
              "backend": backend.name, "label": worker.get("label") or name}
    status = None
    try:
        spawn.make_worktree(name, repo, branch, path, record, None, setup)
        _on_branch(path, branch, pushed["head"])
        restored = _cloudwork.restore(repo, name, path)
        say(f"4. worktree {record['path']}, with {len(restored['files'])} work files in {_cloudwork.FOLDER}/")
        with store.locked("locks/spawn.lock"):
            spawn._check_capacity(name, force, moving=True)
            ledger.append("update", name, cloud=None, session_url=None, cloud_session=None, environment=None, model=record["model"],
                          effort=record["effort"], backend=record["backend"], path=record["path"],
                          from_cloud={"session_url": worker.get("session_url"), "cloud_session": worker["cloud_session"],
                                      "environment": worker.get("environment"), "head": pushed["head"], "at": time.time()})
        status = _keep_status(name)
        say("5. its ledger entry is local now")
        brief = store.ensure("briefs") / f"{name}.md"
        report = status.get("report") or status.get("last_report")
        conversation, why_fresh = "teleported", None
        if fresh:
            conversation = "fresh"
        _write_notes(name, worker, record["path"], pushed, restored, not fresh, report)
        try:
            outcome, why = _start(backend, name, worker, path, brief, record, None if fresh else worker["cloud_session"], timeout)
        except spawn.SpawnError as exc:
            if fresh:
                raise
            conversation, why_fresh = "fresh", str(exc)
            _stop_local(backend, name, record)
            note = Path(record["path"]) / NOTE
            note.write_text(note.read_text().replace("- Your conversation came with you.", "- Your conversation did not come with you."))
            outcome, why = _start(backend, name, worker, path, brief, record, None, timeout)
    except (UserError, BackendError, gitops.GitError, OSError, ValueError) as exc:
        raise HandoverError(_put_back(ctx, name, worker, record, status, exc))
    except KeyboardInterrupt as exc:
        _put_back(ctx, name, worker, record, status, exc)
        raise
    say("6. its conversation came over with claude --teleport" if conversation == "teleported" else
        "6. a new conversation, from its brief and a summary of the cloud session" + (f" (teleport failed: {why_fresh})" if why_fresh else ""))
    result = spawn.give_goal(backend, name, record, text, outcome, why)
    bus.emit("worker.handover", name=name, conversation=conversation)
    return {**result, "conversation": conversation, "work_files": restored["files"],
            "left_in_cloud": [*(pushed.get("ignored") or []), *(pushed.get("left_out") or []), *restored["skipped"]]}


def _configure(p):
    import argparse
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    p.epilog = STEPS
    p.add_argument("name")
    p.add_argument("--push-timeout", type=float, default=PUSH_TIMEOUT, metavar="SECONDS", help=f"how long to wait for its push (default {PUSH_TIMEOUT})")
    p.add_argument("--temporary", action="append", default=[], metavar="PATH",
                   help="a file or folder it wrote outside its work folder that may be lost (repeatable)")
    p.add_argument("--fresh", action="store_true", help="start a new conversation from its brief and a summary, without teleport")
    p.add_argument("--goal", help="its /goal condition here (default: the one it was launched with)")
    p.add_argument("--model")
    p.add_argument("--effort")
    p.add_argument("--no-setup", action="store_true")
    p.add_argument("--force", action="store_true", help="go past the soft local worker cap")
    p.add_argument("--force-budget", action="store_true", help="hand over even though this Mac is short of room")
    p.add_argument("--timeout", type=float, default=180.0, help="how long its Claude may take to start here")
    p.add_argument("--json", action="store_true")


def _run(args):
    say = (lambda text: print(text, file=sys.stderr)) if args.json else (lambda text: print(text, flush=True))
    out = handover(caps.CTX, args.name, args.push_timeout, args.temporary, args.fresh, args.goal, args.model, args.effort,
                   not args.no_setup, args.force, args.force_budget, args.timeout, say)
    if args.json:
        print(json.dumps(out, indent=1))
        return 3 if out.get("pending") else 0
    if out["left_in_cloud"]:
        print(f"left in the cloud, not copied: {', '.join(out['left_in_cloud'][:20])}")
    if out.get("pane_left_open"):
        print(f"warning: its cloud window did not close ({out['pane_left_open']})", file=sys.stderr)
    if out.get("pending"):
        print(f"{args.name} waits at a startup prompt ({out['why']}) in \"{out['label']}\". Answer it there; its goal goes out with: athena resume {args.name}")
        return 3
    print(f"{args.name} is a local worker now, in {out['path']}")
    if str(out.get("prompt", "")).startswith(("waiting", "unconfirmed")):
        print(f"its goal: {out['prompt']}; see athena status {args.name}")
    return 0


def commands():
    return {"handover": caps.Command(SUMMARY, _configure, _run)}
