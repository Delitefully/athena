"""`athena handover <worker>`: a live cloud worker goes on as a local worker on this Mac, on the same branch.

    asked -> pushed -> checked -> worktree -> flipped -> started -> goal -> cloud session left

The cloud worker commits and pushes everything and stops, and proves it with a record (cloud/workdir.py), which also lists each file
that would be lost. The record and its work files come through its session's events, never by GitHub. Until the record is there and clean, nothing here changes. Then spawn's own steps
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
  1. asks the cloud worker to commit and push everything (a WIP commit is fine), hand over its .athena/ folder, and stop
  2. waits for that push, up to --push-timeout seconds, and says what is missing if it never comes
  3. refuses while files that would be lost (outside its work folder, ignored by git, or too large) are neither moved in nor
     confirmed with --temporary
  4. makes the worktree, settings, hooks, report gate and Rex window as `athena spawn` does, and puts .athena/ in it
  5. turns its ledger entry from cloud to local: same name, brief, goal, ticket, thread, reviews, reports and items
  6. brings its conversation over with `claude --teleport`, or with --fresh, or if that fails, starts from the brief and a summary
  7. closes its cloud window and archives the cloud session, or prints its link to archive it by hand when that fails"""
SNAPSHOT_OFF = ("--system-prompt-snapshot", "off")  # a teleported conversation keeps the cloud's recorded system prompt, not ours, without it
SUMMARY_PAGES = 5
SUMMARY_LIMIT = 60000
MOVED = ("cloud", "session_url", "cloud_session", "environment", "path", "backend", "model", "effort", "from_cloud")
PLACE = ("space", "window", "block", "claude_args", "setup_log", "trust_skipped", "worktree_made")


class HandoverError(UserError):
    pass


def ask_text(name, branch, nonce, setup) -> str:
    """What the cloud worker is told. It carries the setup too, for a worker launched before there was one."""
    return (f"Your chief of staff is moving you to the human's Mac, where you go on in this same conversation. Finish the step you are "
            f"in, then hand over:\n"
            f"1. In the checkout, on {branch}, run: `{setup}`\n"
            f"2. Move every work item you wrote outside the checkout into `{_cloudwork.FOLDER}/`, which git ignores.\n"
            f"3. Commit everything on {branch} (a WIP commit is fine) and push it: `git push origin HEAD:{branch}`.\n"
            f"4. Run `python3 {_cloudwork.FOLDER}/workdir.py handover {nonce}`, do what it says, and go on until it says "
            f"\"Handed over\". It prints your work files, packed, for the Mac to read from this session: run each command it names by "
            f"itself, and don't repeat what it prints.\n"
            f"Then stop. Commit and push nothing after that, on any branch: the work goes on from the Mac.")


def _tip(repo, branch) -> str:
    return gitops.git(repo, "rev-parse", f"refs/remotes/origin/{branch}", check=False)


def wait_for_push(repo, name, branch, returns, timeout, where, sleep=time.sleep, clock=time.monotonic):
    """(the worker's record of this handover, its packed work files), once origin's branch is at the commit it names. `returns` is the
    _cloudwork.Returns it comes by."""
    began, before, deadline, record, trouble = clock(), _tip(repo, branch), clock() + timeout, {}, None
    unread = None
    while True:
        try:
            gitops.git(repo, "fetch", "--quiet", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", fetches=True, timeout=60)
            trouble = None
        except gitops.GitError as exc:  # a network that comes and goes is waited out
            trouble = str(exc)
        try:
            record, packed = returns.read() or ({}, None)
            unread = "what it printed came through damaged" if returns.torn else None
        except _cloudevents.EventsError as exc:
            unread = f"its session's events could not be read ({exc})"
        if (record.get("ok") or record.get("final")) and record.get("head") == _tip(repo, branch):
            return record, packed
        if clock() >= deadline:
            break
        sleep(min(LOOK_EVERY, max(0.0, deadline - clock())))
    now = _tip(repo, branch)
    moved = f"{branch} moved to {now[:12]}" if now != before else f"{branch} is still at {now[:12]}"
    if trouble:
        why = f"origin could not be read ({trouble})"
    elif unread and not record:
        why = unread
    elif not record:
        why = f"{moved}, and its handover record never came: it may be busy, at a usage limit, or waiting on a question"
    elif any(record.get(key) for key in ("problems", *(key for key, _ in WHERE))):
        why = "it still has " + "; ".join([*record.get("problems", []), *_left_words(record)])
    else:
        why = f"{moved}, which is not the {str(record.get('head'))[:12]} it handed over: it pushed again"
    raise HandoverError(f"{name} did not finish its push in {clock() - began:.0f}s: {why}. Nothing changed here, and it is still a cloud "
                        f"worker. Look at {where}, then run this again")


WHERE = (("outside", "outside its work folder"), ("left", "in its checkout, where git ignores them or their names read as secrets"),
         ("large", f"in {_cloudwork.FOLDER}/, too large to come over its session"))


def _left_words(record) -> list:
    return [f"files {where}: {', '.join(record[key][:10])}{', ...' if record[key][10:] else ''}" for key, where in WHERE if record.get(key)]


def check_left(name, record, temporary):
    """No work item is left behind unsaid: each is moved into `.athena/`, or the human or HQ confirms it temporary."""
    confirmed = [p.rstrip("/") for p in temporary]
    said = []
    for key, where in WHERE:
        left = [p for p in record.get(key) or [] if not any(p.rstrip("/") == c or p.startswith(c + "/") for c in confirmed)]
        if left:
            said.append(f"{where}:\n" + "\n".join(f"  {p}" for p in left))
    if said:
        raise HandoverError(f"{name} has files that would be lost, " + "\n".join(said) + f"\nHave it move them into {_cloudwork.FOLDER}/, made smaller if too large "
                            f"(athena send {name} \"...\"), or confirm each as temporary with --temporary <path>, and run this again. Nothing "
                            "changed here, and it is still a cloud worker")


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


def note_file(name) -> Path:
    """What changed for it, beside its brief: in the worktree, git would ignore it, and every retire would ask about it. No worker's
    name has a dot, so no worker's brief is ever at these two."""
    return store.path("briefs", f"{name}.handover.md")


def session_file(name) -> Path:
    return store.path("briefs", f"{name}.cloud-session.md")


def _write_notes(name, worker, path, record, restored, teleported, report):
    try:
        events = _cloudevents.newest(worker["cloud_session"], SUMMARY_PAGES)
    except _cloudevents.EventsError as exc:
        events = []
        print(f"warning: the cloud session's events could not be read for the summary: {exc}", file=sys.stderr)
    store.write_text(session_file(name), summary_of(events, report))
    left = [f"- {p}: confirmed temporary" for key, _ in WHERE for p in record.get(key) or []]
    left += [f"- {p}: build output, ignored by git" for p in record.get("built") or []]
    left += [f"- {p}: not a plain file" for p in restored["skipped"]]
    store.write_text(note_file(name), "\n".join([
        f"# {name}: handed over from the cloud to this Mac", "",
        f"You were a Claude Code cloud session. You are now a local athena worker in {path}, on the same branch, {worker['branch']}, at "
        f"{record['head'][:12]}.",
        "", "What is different now:",
        f"- The checkout is {path}. The cloud's paths (/home/user/...) and anything running there are gone.",
        "- athena runs here: file your report with `athena report`, not as a commit, and use `gh` as usual.",
        f"- Your work files are in {_cloudwork.FOLDER}/ here, still ignored by git: keep new ones there too.",
        ("- Your conversation came with you." if teleported else "- Your conversation did not come with you.")
        + f" The cloud session in short, with your last report: {session_file(name)}.",
        *(["", "Left in the cloud:", *left] if left else [])]) + "\n")


def _goal(name, worker, goal, brief) -> str:
    """Its first message here: the goal it was launched with, or the one given now, as a local worker's /goal."""
    note = f"You were handed over from the cloud to this Mac: read {note_file(name)} first, then carry on."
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
    """Its window here closed, off the ledger first: the watch retires a worker whose window on record a human closed."""
    place = {key: record.pop(key, None) for key in ("space", "window", "block")}
    if place["space"]:
        ledger.append("update", name, space=None, window=None, block=None)
        agents.kill_if_alive(name, grace=0)
        agents.close(backend, place)


def _put_back(ctx, name, worker, record, status, exc) -> str:
    """The cloud worker as it was, when this Mac could not take it."""
    trouble = None
    try:
        _stop_local(ctx.backend, name, record)
        if record.get("made_worktree"):
            gitops.remove_worktree(record["repo"], record["path"], force=True)  # all of it is on origin's branch, or still in its VM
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
        link = ctx.cap("cloudlink")
        if link and link.linked(worker):
            raise HandoverError(f"{name} is a linked cloud worker: its conversation is in a terminal on its runner, and the session a "
                                f"handover would bring over was never given anything. Its window is that terminal "
                                f"already; to go on here, retire it and spawn a local worker on {worker.get('branch')}. Its "
                                f"{_cloudwork.FOLDER}/ notes are only on its runner and go with it: ask it first for what must be kept")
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
        with _cloudwork.Returns(worker["cloud_session"], nonce) as returns:
            try:
                setup_there = _cloudwork.setup_command(repo, name, branch, late=True)
            except gitops.GitError as exc:
                raise HandoverError(f"{exc}. Nothing was asked of {name}")
            try:
                _cloudwork.publish(repo)
                returns.begin()
            except gitops.GitError as exc:
                raise HandoverError(f"its helper could not be put on origin, so nothing was asked of {name}: {exc}")
            except _cloudevents.EventsError as exc:
                raise HandoverError(f"the events of {name}'s session, which its work files come by, can't be read, so nothing was asked of "
                                    f"it: {exc}")
            cloud.send(worker, ask_text(name, branch, nonce, setup_there))
            say(f"1. asked {name} to push everything and stop ({where})")
            record, packed = wait_for_push(repo, name, branch, returns, push_timeout, where)
        say(f"2. pushed: {branch} at {record['head'][:12]}")
        check_left(name, record, temporary)
        dropped = sum(len(record.get(key) or []) for key, _ in WHERE)
        say("3. no work file is left behind" + (f"; {dropped} confirmed temporary" if dropped else ""))
        try:
            cloud.look(name, worker)  # its last report, which the watch may not have read yet, comes with it
        except (UserError, gitops.GitError, lab.Refused, OSError) as exc:
            print(f"warning: its newest report commit was not read: {exc}", file=sys.stderr)
        out = _land(ctx, backend, name, worker, repo, branch, path, record, packed, fresh, text, model, effort, setup, force, timeout, say)
        try:
            cloud.close_pane(backend, name)
        except BackendError as exc:
            out["pane_left_open"] = str(exc)
        # last, once the local worker is up: one still at a startup prompt may not have read the session yet
        out.update(cloud.archive(name, worker, not_yet="the local worker is not running yet" if out.get("pending") else None))
        say(f"7. {out['archive']}")
        return out


def _land(ctx, backend, name, worker, repo, branch, path, pushed, packed, fresh, text, model, effort, setup, force, timeout, say) -> dict:
    """Steps 4 to 6, on this Mac, each undone if a later one fails before its Claude is up."""
    spawn = ctx.cap("spawn")
    record = {"repo": str(repo), "branch": branch, "model": model or worker.get("model") or config.get("model"),
              "effort": effort or worker.get("effort") or config.get("effort"),
              "backend": backend.name, "label": worker.get("label") or name}
    status = None
    try:
        spawn.make_worktree(name, repo, branch, path, record, None, setup)
        _on_branch(path, branch, pushed["head"])
        restored = _cloudwork.restore(packed, path)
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
            note = note_file(name)
            store.write_text(note, note.read_text().replace("- Your conversation came with you.", "- Your conversation did not come with you."))
            outcome, why = _start(backend, name, worker, path, brief, record, None, timeout)
    except Exception as exc:  # whatever it was, a setup that ran out of time among them, the cloud worker is put back
        raise HandoverError(_put_back(ctx, name, worker, record, status, exc))
    except KeyboardInterrupt as exc:
        _put_back(ctx, name, worker, record, status, exc)
        raise
    say("6. its conversation came over with claude --teleport" if conversation == "teleported" else
        "6. a new conversation, from its brief and a summary of the cloud session" + (f" (teleport failed: {why_fresh})" if why_fresh else ""))
    result = spawn.give_goal(backend, name, record, text, outcome, why)
    bus.emit("worker.handover", name=name, conversation=conversation)
    return {**result, "conversation": conversation, "work_files": restored["files"],
            "left_in_cloud": [*(pushed.get("outside") or []), *(pushed.get("left") or []), *(pushed.get("large") or []), *(pushed.get("built") or []), *restored["skipped"]]}


def _configure(p):
    import argparse
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    p.epilog = STEPS
    p.add_argument("name")
    p.add_argument("--push-timeout", type=float, default=PUSH_TIMEOUT, metavar="SECONDS", help=f"how long to wait for its push (default {PUSH_TIMEOUT})")
    p.add_argument("--temporary", action="append", default=[], metavar="PATH",
                   help="a file or folder of its, as the refusal names it, that may be lost (repeatable)")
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
