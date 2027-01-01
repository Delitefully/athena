"""Cloud workers: `athena spawn --cloud` runs a worker as a Claude Code cloud session (Claude Code on the web) instead of a local
worktree and Rex window.

The launch is Claude Code's own `claude --cloud "<task>"`, which "clones your current directory's GitHub remote at your current
branch". So the branch is pushed first, a throwaway worktree on it is the folder `claude --cloud` runs in, and that worktree is
removed as soon as the command returns. Nothing local is left: the work lives on the branch and in the session.

No athena runs in the cloud, so neither does its Stop hook. A cloud worker files its report as the last commit on its branch, an
empty one whose message carries the same `ATHENA-REPORT {...}` line a typed report has. `tick` fetches the branch and writes what
it finds to the worker's status file, as the gate writes a local report, so status, the watch, review and the dashboard read it
as they read any report. A commit after the report means the worker is working again.

Messages go through Claude Code's documented follow-up, `claude -p "<text>" --cloud <session>`. Claude Code documents no command to
stop or archive a cloud session, only the menu at claude.ai/code, so a retire and a handover tell the session to stop and say where
to archive it by hand (`left_running`).

Its work items stay inside its checkout: the rule and its work folder are _cloudwork.py's, its events _cloudevents.py's, and
continuing it on this Mac is `athena handover`'s.
"""
import codecs
import fcntl
import json
import os
import pty
import re
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time

from athena.cli import UserError
from athena.caps import _cloudlive, _cloudwork
from athena.caps._cloudline import Line
from athena.kernel import agents, bus, caps, config, gitops, ledger, store
from athena.kernel.backend import BackendError, Place

SUMMARY = "cloud workers (spawn --cloud): their reports from their branch, messages to their session"
LAUNCH_TIMEOUT = 180
EXIT_WAIT = 10  # how long `claude --cloud` may run on once it has let go of its terminal
SEND_TIMEOUT = 60
LOOK_EVERY = 60  # how often a cloud worker's branch is fetched for a new report
LOG_DEPTH = 50  # how far back a branch is read for its newest report
MARK = "\u2601"  # ☁, in its Rex window's name
PANE_EVERY = 5  # how often its pane redraws its card, and beats
PANE_STALE = 120  # a pane that hasn't beaten for this long has stopped
STOPPED = "its pane stopped (a Rex restart drops what a window ran)"
WARNING = ("a cloud worker runs on Anthropic's machines, not this Mac: it can't reach local files, VPN-only hosts, local "
           "secrets or tools that are only installed here, and athena's report gate doesn't run there")
_URL = re.compile(r"https://claude\.ai/code/[\w./-]*?((?:session|cse)_[A-Za-z0-9_-]+)")
_ID = re.compile(r"\b((?:session|cse)_[A-Za-z0-9_-]{6,})\b")
_ESCAPES = re.compile(r"\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]|\x1b[=>78]")
_TRUST = re.compile(r"one you trust|trust this folder", re.I)
_looked = {}  # a worker's name -> when its branch was last fetched


class CloudError(UserError):
    pass


def is_cloud(worker) -> bool:
    return bool((worker or {}).get("cloud"))


def _claude() -> list:
    return shlex.split(str(config.rex("claude")))


def session_of(text):
    """(url or None, session id or None) from what `claude --cloud` printed. Its output on a new session is not documented, so
    this takes the first claude.ai/code session link, else the first bare session id."""
    text = text or ""
    found = _URL.search(text)
    if found:
        return found.group(0), found.group(1)
    found = _ID.search(text)
    return (f"https://claude.ai/code/{found.group(1)}", found.group(1)) if found else (None, None)


def task_text(name, branch, base, slug, brief_text, condition=None, prompt=None, no_pr=False, linked=False, setup="") -> str:
    """The cloud session's first message: the brief itself (its file is on this Mac), the goal, and how to report from there.
    For a linked worker it is the first message of the Claude in the runner's terminal instead, which has `athena report`. `setup` is
    what makes its work folder (_cloudwork.setup_command)."""
    report = ('ATHENA-REPORT {"status":"DONE|DONE_WITH_CONCERNS|IN_PROGRESS|BLOCKED|NEEDS_CONTEXT","verify":"<command> -> pass|fail",'
              '"decisions":[],"concerns":[],"outside":[],"summary":"<a sentence or two>"}')
    pr = ("This work needs no PR: open none, and file DONE without one." if no_pr else
          f"Open a draft PR from {branch} into {base} with GitHub's REST API, as `gh pr` uses GraphQL, which this environment's "
          f"GitHub proxy refuses: `gh api repos/{slug}/pulls -f head={branch} -f base={base} -f title=\"...\" -f body=\"...\" "
          f"-F draft=true`.")
    parts = [f"You are athena worker {name}, running " + ("in a terminal on a Claude Code cloud runner." if linked else
                                                             "as a Claude Code cloud session."),
             f"Work only on the branch {branch}: commit there and push with `git push origin HEAD:{branch}`. Never push another branch.",
             _cloudwork.rule(setup), pr]
    if brief_text:
        parts.append(f"Your brief follows between the BRIEF lines; read it first.\nBRIEF\n{brief_text.strip()}\nBRIEF")
    if condition:
        text = " ".join(condition.split())
        parts.append(f"Your goal: {text[len('/goal '):] if text.startswith('/goal ') else text}")
    elif prompt:
        parts.append(prompt.strip())
    if linked:
        parts.append("File your report in this terminal, as the last thing you run: `athena report --status DONE|DONE_WITH_CONCERNS|"
                     "IN_PROGRESS|NEEDS_CONTEXT|BLOCKED --verify \"<command> -> pass|fail\" [--decision \"...\"]... [--concern "
                     "\"...\"]... --summary \"<a sentence or two>\"`. It reaches your chief of staff at once. A DONE needs VERIFY "
                     "passing at your last pushed commit" + ("" if no_pr else " and your open draft PR") + ". A question that stops "
                     "you goes the same way, now: `athena msg \"NEED: <the question, with your recommended answer>\"`, then a "
                     "BLOCKED report. Merging, approvals, undrafting and checks you cannot fix are out of scope. Messages from your "
                     "chief of staff are typed into this terminal.")
        return "\n\n".join(parts)
    parts.append("athena can't run here, so your report is a commit. When you are done, or blocked, make it the last commit on "
                 f"{branch} and push it: `git commit --allow-empty -m \"athena report: <STATUS>\" -m '{report}'`. One line, valid "
                 "JSON. A DONE needs VERIFY passing at your last commit" + ("" if no_pr else " and your open draft PR") + ". A "
                 "commit pushed after it means you are working again, so file a new report when you stop. Merging, approvals, "
                 "undrafting and checks you cannot fix are out of scope. Messages from your chief of staff arrive in this session.")
    return "\n\n".join(parts)


def _remote_has(repo, branch) -> bool:
    return gitops.ok(repo, "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}")


def push_branch(repo, branch, start=None) -> str:
    """The branch on origin, where `claude --cloud` clones it from: as it is there, or made now from `start` (else what a new local
    worker's branch would start from). Returns the commit it is at."""
    if _remote_has(repo, branch):
        return gitops.git(repo, "rev-parse", f"refs/remotes/origin/{branch}")
    sha = gitops.git(repo, "rev-parse", f"{start or gitops.new_branch_base(repo)}^{{commit}}")
    gitops.git(repo, "push", "--quiet", "origin", f"{sha}:refs/heads/{branch}", fetches=True)
    gitops.git(repo, "fetch", "--quiet", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", fetches=True)
    return sha


def _plain(raw: bytes) -> str:
    return _ESCAPES.sub("", raw.decode(errors="replace")).replace("\r", "")


def _kill_group(pid):
    try:
        os.killpg(pid, 0)  # anything left in it?
        os.killpg(pid, signal.SIGKILL)
    except OSError:  # nothing
        pass


def _on_terminal(argv, cwd, timeout):
    """(exit code or None, what it printed, why it was cut short or None) of `argv` on a pseudo-terminal of its own: `claude
    --cloud` refuses to make a session without one. Wide, so its link is never wrapped. A trust prompt ends it at once: only the
    human answers one, but only before a session is made: its title comes from the task."""
    master, child = pty.openpty()
    try:
        fcntl.ioctl(child, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 500, 0, 0))
        proc = subprocess.Popen(argv, cwd=cwd, stdin=child, stdout=child, stderr=child, start_new_session=True)
    except BaseException:
        os.close(master)
        raise
    finally:
        os.close(child)
    raw, why, deadline, finished = b"", None, time.monotonic() + timeout, False
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                why = "timeout"
                break
            ready, _, _ = select.select([master], [], [], min(left, 0.5))
            if not ready:
                if proc.poll() is not None:
                    break
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError:  # EIO: every writer closed it
                chunk = b""
            if not chunk:
                break
            raw += chunk
            seen = _plain(raw)
            if _TRUST.search(seen) and not ("Created cloud session" in seen or _URL.search(seen)):
                why = "trust"
                break
        finished = True
    finally:
        try:
            if why or not finished:  # cut short, or interrupted: in a session of its own, it never got the Ctrl-C
                _kill_group(proc.pid)
            try:
                proc.wait(timeout=EXIT_WAIT)
            except subprocess.TimeoutExpired:  # its terminal let go, and still running: a launch never hangs on it
                why = why or "lingered"
                _kill_group(proc.pid)
                proc.wait()
            _kill_group(proc.pid)  # and nothing it started stays behind
        finally:
            os.close(master)
    return proc.returncode, _plain(raw).strip(), why


PERMISSION_MODE = "auto"  # a cloud session has no one at it to answer a permission prompt, so it starts in auto mode


def launch_argv(text, environment=None, model=None, effort=None) -> list:
    """The command that makes the session: the task, the permission mode it starts in, its model and effort, then the cloud
    environment it runs on, if one was named. `claude --cloud` takes `--model` and `--effort` (seen live on 2.1.358; its docs
    don't say so), and without them a session runs on a default of Claude Code's own. Without `--permission-mode`, the session
    would start in the mode Claude Code picks for it (Accept edits), where it stalls on a prompt no one is there to answer."""
    return [*_claude(), "--cloud", text, "--permission-mode", PERMISSION_MODE,
            *(["--model", model] if model else []), *(["--effort", effort] if effort else []),
            *(["--environment", environment] if environment and not launch_settings(environment) else [])]


def launch_settings(environment):
    """What picks an Anthropic-hosted environment (env_…) for a launch: `claude --cloud --environment` refuses those ids, and takes
    the folder's `remote.defaultEnvironmentId` instead. None for a self-hosted id, which goes by the flag, and for no environment."""
    if environment and str(environment).startswith("env_"):
        return {"remote": {"defaultEnvironmentId": environment}}
    return None


def _write_launch_settings(place, environment):
    """The throwaway folder's own settings.local.json, with what the repository's holds kept beside the pick."""
    settings = launch_settings(environment)
    if not settings:
        return
    target = os.path.join(place, ".claude", "settings.local.json")
    try:
        with open(target) as f:
            held = json.load(f)
    except (OSError, ValueError):
        held = {}
    held = held if isinstance(held, dict) else {}
    held["remote"] = {**(held.get("remote") if isinstance(held.get("remote"), dict) else {}), **settings["remote"]}
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w") as f:
        json.dump(held, f)


def launch(repo, branch, text, timeout=LAUNCH_TIMEOUT, environment=None, model=None, effort=None) -> dict:
    """`claude --cloud "<task>"` (with `--environment <id>` when one is given), run in a throwaway worktree on the branch, which is
    removed whatever happens. A local branch of
    that name is used if there is one (it must match origin's), else one is made tracking origin's."""
    place = tempfile.mkdtemp(prefix="athena-cloud-")
    os.rmdir(place)  # git makes the folder
    made = False
    try:
        if gitops.ok(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"):
            local, remote = gitops.git(repo, "rev-parse", f"refs/heads/{branch}"), gitops.git(repo, "rev-parse", f"refs/remotes/origin/{branch}")
            if local != remote:
                raise CloudError(f"the local {branch} is at {local[:12]} and origin's at {remote[:12]}: a cloud session clones "
                                 "origin's, so push or reset the local branch first")
            gitops.git(repo, "worktree", "add", "--quiet", place, branch)
        else:
            gitops.git(repo, "worktree", "add", "--quiet", "--track", "-b", branch, place, f"origin/{branch}")
            made = True
        trust = caps.get("trust")
        if trust:  # keyed by the main checkout, which the throwaway one follows; if it can't be written, the prompt below says so
            try:
                trust.ensure(repo)
            except trust.TrustError:
                pass
        _write_launch_settings(place, environment)
        try:
            code, said, why = _on_terminal(launch_argv(text, environment, model, effort), place, timeout)
        except OSError as exc:
            raise CloudError(f"`claude --cloud` did not run: {exc}")
        if why == "timeout":
            raise CloudError(f"`claude --cloud` did not return in {timeout}s; a session may have started: look at claude.ai/code")
        if why == "trust":
            raise CloudError(f"`claude --cloud` stopped at Claude's folder trust prompt for {repo}: start claude there once and "
                             "accept it, then launch again")
    finally:
        if os.path.isdir(place):
            try:
                gitops.remove_worktree(repo, place, force=True)
            except gitops.GitError:
                pass
        try:
            gitops.prune(repo)
        except gitops.GitError:
            pass
        if made:  # the local branch was only the folder's; origin's is the worker's
            try:
                gitops.git(repo, "branch", "--quiet", "-D", branch)
            except gitops.GitError:
                pass
    lingered = why == "lingered"
    if lingered and not session_of(said)[0]:
        raise CloudError(f"`claude --cloud` let go of its terminal and kept running, so it was killed after {EXIT_WAIT}s; it "
                         f"printed no session: {said[-300:] or 'no output'}")
    if code and not lingered:  # killed once it had made its session, which stands
        raise CloudError(f"`claude --cloud` exited {code}: {said[-400:] or 'no output'}")
    if re.search(r"Branch \S+ is not on GitHub", said):
        raise CloudError(f"`claude --cloud` said {branch} is not on GitHub, so its session started from the default branch "
                         f"instead: archive it at claude.ai/code. ({said[-300:]})")
    url, session = session_of(said)
    return {"session_url": url, "cloud_session": session, "said": said[-400:]}


def _link():
    return caps.get("cloudlink")


def send(worker, text, timeout=SEND_TIMEOUT) -> str:
    """A message to the worker. A linked one gets it in its terminal over the tailnet, at once, or queued and sent the session's
    way meanwhile when the link is down; any other cloud worker gets it the session's way."""
    link = _link()
    if link and link.linked(worker):
        out = link.Link(worker["name"], worker, fallback=lambda words: send_session(worker, words, timeout)).send(text)
        if out["path"] == "tailnet":  # every way that got it there starts with "sent": a broadcast counts on that
            return "sent" if out["pasted"] else "sent (held on the runner until its Claude is at its prompt)"
        if out["path"] == "fallback":
            return f"sent by `claude -p --cloud`: the link is down, and #{out['seq']} stays queued for it"
        raise CloudError(f"not sent, and #{out['seq']} stays queued for the link: {out['path']}")
    return send_session(worker, text, timeout)


def send_session(worker, text, timeout=SEND_TIMEOUT) -> str:
    """A follow-up into the worker's cloud session: `claude -p "<text>" --cloud <session>`, Claude Code's documented way."""
    target = worker.get("cloud_session") or worker.get("session_url")
    if not target:
        raise CloudError(f"{worker.get('name')} has no cloud session on record (its launch printed none), so nothing can reach it")
    try:
        proc = subprocess.run([*_claude(), "-p", "--cloud", target, "--output-format", "json", "--", text], capture_output=True,
                              text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise CloudError(f"`claude -p --cloud` did not return in {timeout}s; the message may or may not have arrived")
    except OSError as exc:
        raise CloudError(f"`claude -p --cloud` did not run: {exc}")
    if proc.returncode:
        raise CloudError(f"`claude -p --cloud` exited {proc.returncode}: {((proc.stderr or '') + (proc.stdout or '')).strip()[-300:]}")
    try:
        answer = json.loads(proc.stdout or "null")
    except ValueError:
        answer = None
    if isinstance(answer, dict) and answer.get("ok") is False:
        raise CloudError(f"the cloud session refused the message: {str(answer)[:300]}")
    if worker.get("name"):
        try:  # its window reads the session closely again
            _nudge_file(worker["name"]).touch()
        except OSError:
            pass
    return "sent"


def _nudge_file(name):
    return store.path("run", f"cloud-pane-{name}.nudge")


def refused(action, name) -> CloudError:
    return CloudError(f"{name} is a cloud worker: it has no terminal here, so `{action}` can't reach it. "
                      f"`athena send {name} \"<text>\"` sends it a message")


# Reports


def _commits(repo, branch) -> list:
    """[(sha, message)] of origin's branch, newest first, only its own: a report merged into the default branch with an earlier
    worker's work is not this one's."""
    base = f"refs/remotes/origin/{gitops.default_branch(repo)}"
    mine = [f"^{base}"] if gitops.ok(repo, "rev-parse", "--verify", "--quiet", base) else []
    out = gitops.git(repo, "log", "-n", str(LOG_DEPTH), "--format=%H%x00%B%x1e", f"refs/remotes/origin/{branch}", *mine, check=False)
    found = []
    for entry in out.split("\x1e"):
        sha, _, body = entry.strip("\n").partition("\x00")
        if re.fullmatch(r"[0-9a-f]{7,64}", sha.strip()):
            found.append((sha.strip(), body))
    return found


def read_report(repo, branch, needs_pr=False, pr_url=None) -> dict:
    """What a cloud worker's branch says: {state, report, last_report, summary, sha, why}. The newest ATHENA-REPORT commit is its
    report; one that is not the branch's tip was overtaken by work since, so the worker reads as working. A DONE is held to the
    gate's rules: VERIFY passing, and an open PR unless its work needs none."""
    hooks = caps.get("hooks")
    commits = _commits(repo, branch)
    for at, (sha, body) in enumerate(commits):
        found = hooks.parse_report(body) if hooks else None
        if not found:
            continue
        report = {"status": str(found.get("status") or "").upper(), "pr": pr_url or "", "head": sha,
                  "verify": str(found.get("verify") or ""), "decisions": list(found.get("decisions") or []),
                  "concerns": list(found.get("concerns") or [])}
        outside = found.get("outside") if isinstance(found.get("outside"), list) else []
        report["concerns"] += [f"written outside its work folder: {path}" for path in outside]
        summary = str(found.get("summary") or "")[:hooks.SUMMARY_LIMIT]
        if at:
            return {"state": "working", "report": None, "last_report": report, "summary": summary, "sha": sha, "why": None}
        why = hooks.refusal("", report, None)
        if not why and report["status"] in hooks.DONE and needs_pr and not pr_url:
            why = f"{report['status']} needs an open PR for {branch}, and none was found"
        if not why and report["status"] in hooks.DONE and outside:
            why = (f"it left work outside its work folder: {', '.join(str(p) for p in outside[:5])}. It must move that into "
                   f"{_cloudwork.FOLDER}/, or delete what was temporary, and report again")
        if why:
            return {"state": "idle-unreported", "report": None, "last_report": None, "summary": summary, "sha": sha, "why": why}
        settled, _ = hooks.next_state("working", {"hook_event_name": "Stop"}, {"report": report})
        return {"state": settled, "report": report, "last_report": report, "summary": summary, "sha": sha, "why": None}
    return {"state": "working", "report": None, "last_report": None, "summary": "", "sha": commits[0][0] if commits else None, "why": None}


def started(name, url):
    """Its status file from the launch on: a cloud session starts working on its task at once."""
    with store.locked(f"locks/{name}.hook.lock"):
        store.write_json(store.path("workers", f"{name}.json"),
                         {"name": name, "state": "working", "event": "cloud", "ts": time.time(), "summary": "", "report": None,
                          "last_report": None, "session_id": None, "cloud_url": url})


def _open_pr(worker):
    prs = caps.get("prs")
    found = prs.summary(worker["repo"], worker["branch"]) if prs else None
    return found.get("url") if found and str(found.get("state") or "").upper() == "OPEN" else None


def look(name, worker, now=None) -> dict:
    """Fetch its branch, read its report, and write its status file when something changed."""
    repo, branch = worker.get("repo"), worker.get("branch")
    gitops.git(repo, "fetch", "--quiet", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", fetches=True, timeout=60)
    target = store.path("workers", f"{name}.json")
    prev = store.read_dict(target)
    tip = gitops.git(repo, "rev-parse", f"refs/remotes/origin/{branch}", check=False)
    if prev.get("cloud_tip") == tip and prev.get("cloud_pr_known", True):
        return prev
    needs_pr = not worker.get("no_pr") and bool(gitops.github_slug(repo))
    seen, pr_url = read_report(repo, branch), None
    if prev.get("link_report") and not seen["report"] and not seen["last_report"]:  # its report came over the link, not as a commit
        data = {**prev, "cloud_tip": tip}
        head = (prev.get("report") or {}).get("head")
        if not head and prev.get("report"):  # the branch couldn't be read as the report arrived: this is the commit it stands at
            data["report"] = {**prev["report"], "head": tip}
            data["last_report"] = {**(prev.get("last_report") or prev["report"]), "head": tip}
        elif tip != head:  # the branch moved on since: it works again, as after a report commit
            data.update(state="working", report=None, link_report=None, ts=now or time.time())
        with store.locked(f"locks/{name}.hook.lock"):
            store.write_json(target, data)
        if data["state"] != prev.get("state"):
            bus.emit("worker.state", name=name, before=prev.get("state"), state=data["state"])
        return data
    if seen["report"]:  # GitHub is asked only once a report stands, for its PR
        pr_url = _open_pr(worker)
        seen = read_report(repo, branch, needs_pr, pr_url)
    waits_for_pr = bool(needs_pr and not pr_url and seen["why"] and "needs an open PR" in seen["why"])
    data = {**prev, "name": name, "state": seen["state"], "event": "cloud", "ts": now or time.time(),
            "summary": f"its report commit was not accepted: {seen['why']}" if seen["why"] else seen["summary"] or prev.get("summary", ""),
            "report": seen["report"], "last_report": seen["last_report"] or prev.get("last_report"),
            "cloud_tip": tip, "cloud_report": seen["sha"] if seen["report"] or seen["last_report"] else prev.get("cloud_report"),
            "cloud_why": seen["why"], "cloud_pr_known": not waits_for_pr}  # a DONE whose PR isn't seen yet is read again next time
    if seen["report"]:
        data["last_summary"] = seen["summary"]
    with store.locked(f"locks/{name}.hook.lock"):
        if not is_cloud(ledger.get(name)):  # handed over to this Mac since: its own hooks write this file now
            return store.read_dict(target)
        store.write_json(target, data)
    if data["state"] != prev.get("state"):
        bus.emit("worker.state", name=name, before=prev.get("state"), state=data["state"])
    return data


def tick(ctx, now):
    """Each live cloud worker's branch, once every LOOK_EVERY seconds. Lines come from the watch's own diff of status."""
    failed = None
    for worker in ledger.live():
        name = worker.get("name")
        if not is_cloud(worker) or now - _looked.get(name, 0) < LOOK_EVERY:
            continue
        _looked[name] = now
        _revive_pane(ctx, worker, now)
        if _link() and _link().linked(worker):  # a backstop for a window that was closed: its reader lives in the pane
            try:
                _link().tend(worker)
            except Exception:
                pass
        try:
            look(name, worker, now)
        except gitops.GitError as exc:  # one branch that won't fetch doesn't keep the others from being read
            failed = failed or exc
    if failed:
        raise failed  # the watch logs it, and tells HQ when it keeps happening
    return []


STOP = ("Your chief of staff has retired you. Stop now: commit and push nothing more, on any branch, and start nothing new.")


def left_running(worker, told=True) -> str:
    """What to do about a session athena is done with. Claude Code documents archiving only in the menu at claude.ai/code: no command,
    flag or API does it, so this says where."""
    return (f"Claude Code has no documented command to archive a cloud session, so it is still there{', told to stop' if told else ''}: archive "
            f"it at {link_of(worker) or 'claude.ai/code'} (its menu, Archive)")


def retire(name, worker, backend=None) -> dict:
    """Its session told to stop, so it pushes nothing more; recorded retired, then its Rex window closed. Its branches are never touched."""
    ledger.append("update", name, retiring=time.time())
    told, stopped = False, None
    if store.read_dict(store.path("workers", f"{name}.json")).get("state") == "working":  # one that reported has stopped by itself
        try:
            send(worker, STOP)
            told = True
        except CloudError as exc:
            stopped = str(exc)
    try:
        from athena.caps.retire import _history
        _history(caps.CTX, worker, name)
        ledger.append("retire", name, removed=False, retiring=None, cloud_left_running=worker.get("session_url") or True)
    except Exception:
        ledger.append("update", name, retiring=None)
        raise
    bus.emit("worker.retired", name=name)
    out = {"name": name, "cloud": True, "session_url": worker.get("session_url"), "branch": worker.get("branch"), "kept": [],
           "removed": False, "archive": left_running(worker, told), **({"stop_failed": stopped} if stopped else {})}
    if _link() and _link().linked(worker):
        try:
            out["link"] = _link().leave(name, {**worker, "name": name})
        except Exception as exc:  # retired all the same: an ephemeral node drops off the tailnet by itself
            out["link"] = f"not told to leave ({exc})"
        _link().forget(name)
    if backend is not None:
        try:
            close_pane(backend, name)
        except BackendError as exc:  # retired all the same: its pane sees that and stops
            out["pane_left_open"] = str(exc)
    return out


# Its Rex window


def pane_label(name) -> str:
    return f"{MARK} {name}"


def _beat(name):
    return store.path("run", f"cloud-pane-{name}.beat")


def pane_argv(name) -> list:
    """What its window runs: `athena cloud-pane <name>`, under this state dir, as Rex starts it with the server's own environment. A
    shell stays in front of it: Rex draws a tab's icon from its foreground program, and this one's would be Python's."""
    env = {"ATHENA_STATE_DIR": str(store.state_dir())}
    env.update({key: os.environ[key] for key in ("ATHENA_CONFIG", "ATHENA_HQ") if os.environ.get(key)})
    words = ["/usr/bin/env", *(f"{k}={v}" for k, v in sorted(env.items())), str(store.ROOT / "bin" / "athena"), "cloud-pane", name]
    return ["/bin/sh", "-c", f"{shlex.join(words)}; exit $?"]


def _place(pane) -> Place:
    return Place(pane.get("space"), pane.get("block"), pane.get("window"))


def _slept():
    """Seconds this Mac has slept since it booted, as the doctor reads them, or None."""
    from athena.caps.doctor import slept
    return slept()


def beat(name):
    """The pane's sign of life, with how long the Mac had slept then: a sleep stops the pane's clocks, and is no stop."""
    store.write_json(_beat(name), {"slept": _slept()})


def _awake_since(at, slept_then, now) -> float:
    """Seconds since `at`, less what the Mac slept since. The wall clock's where either reading is missing, or it rebooted since."""
    age, later = now - at, _slept()
    if isinstance(slept_then, (int, float)) and isinstance(later, (int, float)) and later >= slept_then:
        age -= later - slept_then
    return max(0.0, age)


def pane_trouble(backend, name, worker, now=None):
    """Why its window needs making again, or None. Its pane beats while it runs; one that stopped beating for PANE_STALE awake
    seconds while its block is still there was dropped by a Rex restart, which keeps the block and starts a shell in it. Raises
    BackendError when Rex can't say."""
    pane = worker.get("cloud_pane") or {}
    if pane.get("space") and pane_quit(name):  # quit with q: left closed until it is opened again
        return None
    if not pane.get("space") or not pane.get("block"):
        return "no Rex window on record"
    if not backend.has_block(_place(pane), strict=True):
        return "its Rex window is gone"
    last = (float(pane.get("opened") or 0), pane.get("slept"))
    try:
        last = max(last, (_beat(name).stat().st_mtime, store.read_dict(_beat(name)).get("slept")), key=lambda seen: seen[0])
    except OSError:
        pass
    if _awake_since(*last, time.time() if now is None else now) > PANE_STALE:
        return STOPPED
    return None


def open_pane(backend, name, worker, only_if_needed=False, now=None) -> dict:
    """Its window, `☁ <name>`, in its repo's Rex session, on record before the one it replaces is closed. With `only_if_needed`, the
    doctor's and the watch's way, under a lock they share, and only when it still needs making."""
    with store.locked(f"locks/cloud-pane-{name}.lock"):
        worker = {**worker, **(ledger.get(name) or {})}
        if only_if_needed and (worker.get("state") != "live" or not is_cloud(worker) or ledger.is_retiring(worker)
                               or not pane_trouble(backend, name, worker, now)):
            return worker.get("cloud_pane") or {}
        repo = worker["repo"]
        place = agents.repo_window(backend, repo, repo, pane_argv(name), pane_label(name), name)
        pane = {"space": place.space, "window": place.window, "block": place.block, "opened": time.time(),
                "slept": _slept()}
        ledger.append("update", name, cloud_pane=pane)
        _quit_marker(name).unlink(missing_ok=True)
        old = worker.get("cloud_pane") or {}
        if old.get("space"):
            try:
                agents.close(backend, old)
            except BackendError:
                pass
        return pane


def close_pane(backend, name):
    """Under open_pane's lock, and whatever window is on record by then: a repair that ran meanwhile may have replaced it."""
    with store.locked(f"locks/cloud-pane-{name}.lock"):
        pane = (ledger.get(name) or {}).get("cloud_pane") or {}
        if pane.get("space"):
            agents.close(backend, pane)
        ledger.append("update", name, cloud_pane=None)
        _beat(name).unlink(missing_ok=True)
        _quit_marker(name).unlink(missing_ok=True)
        _nudge_file(name).unlink(missing_ok=True)


def _revive_pane(ctx, worker, now):
    """A pane a Rex restart dropped comes back in a new window, as revive brings back a local worker's. A window that is gone is the
    doctor's to make again."""
    if not (worker.get("cloud_pane") or {}).get("space") or ledger.is_retiring(worker, now):
        return
    try:
        if pane_trouble(ctx.backend, worker["name"], worker, now) == STOPPED:
            open_pane(ctx.backend, worker["name"], worker, only_if_needed=True, now=now)
    except (BackendError, OSError):  # Rex can't say, or is down: the doctor says so
        pass


def checks(ctx):
    """Each live cloud worker has its window. One that is gone is made again: it is only a view, so nothing is lost."""
    out, fine = [], 0
    for worker in ledger.live():
        if not is_cloud(worker) or ledger.is_retiring(worker):
            continue
        name = worker["name"]
        if pane_quit(name):  # its pane was quit with q, on purpose: neither fine nor to repair
            continue
        try:
            why = pane_trouble(ctx.backend, name, worker)
        except BackendError:  # the server check speaks for a Rex that doesn't answer
            continue
        if not why:
            fine += 1
            continue
        out.append(caps.Check(f"cloud-pane:{name}", False, f"{name}'s cloud pane: {why}",
                              lambda name=name, worker=worker: open_pane(ctx.backend, name, worker, only_if_needed=True),
                              short="cloud pane missing"))
    return out + ([caps.Check("cloud-panes", True, f"{fine} in Rex")] if fine else [])


def link_of(worker):
    """The session's claude.ai/code link, or None. A bare session id makes one, as claude.ai/code names its sessions."""
    if worker.get("session_url"):
        return worker["session_url"]
    if worker.get("cloud_session"):
        return f"https://claude.ai/code/{worker['cloud_session']}"
    return None


NO_LINK = "no session link: its launch printed none. Find the session at claude.ai/code"
KEYS = "Enter open in browser   w live view   q quit"
LINE_KEYS = "enter send   tab status card   ctrl+o open in browser   ctrl+d close this window"
CARD_KEYS = "tab conversation   ctrl+o open in browser   ctrl+d close this window"
INPUT_LINES = 8  # the most the box grows to


def _report_line(record) -> str:
    """The newest report in one line: its status, then its summary."""
    report = record.get("report") or record.get("last_report") or {}
    if not report:
        return "none yet"
    return " ".join(str(bit) for bit in (report.get("status"), report.get("summary")) if bit) or "filed, empty"


def pane_view(name, worker, record=None, now=None, said=None, every=None, keys=KEYS) -> list:
    """What its pane shows, from its ledger entry and its status record as `athena status <name>` has it: name, branch, state, the
    last report, the link, and the keys."""
    record = record or {}
    lines = [f"{pane_label(name)}  cloud session", ""]
    if worker.get("state") != "live" or not is_cloud(worker):
        gone = "on this Mac now" if worker.get("state") == "live" else worker.get("state") or "not on record"
        return lines + [f"{name} is {gone}: this window closes with it."]
    status = caps.get("status")
    state = status.state_words(record) if status and record else str(record.get("state") or "unknown")
    report = record.get("report") or record.get("last_report") or {}
    lines += [f"  branch   {worker.get('branch') or '-'}",
              f"  state    {state}" + (f"  ({record['detail']})" if record.get("detail") else ""),
              f"  report   {_report_line(record)}"]
    if record.get("summary"):
        lines.append(f"  last     {record['summary']}")
    for key in ("verify", "pr"):
        if report.get(key):
            lines.append(f"  {key:<8} {report[key]}")
    for entry in report.get("concerns") or []:
        lines.append(f"  concern  {entry}")
    if (record.get("pr") or {}).get("number"):
        lines.append(f"  pr       #{record['pr']['number']}")
    if _link() and _link().linked(worker):
        lines.append(f"  link     {_link().words_for(name, worker)}")
    lines.append(f"  session  {link_of(worker) or NO_LINK}")
    lines += ["", keys]
    if said:
        lines += ["", said]
    stamp = time.strftime("%H:%M:%S", time.localtime(time.time() if now is None else now))
    return lines + ["", f"refreshed {stamp}, every {every or PANE_EVERY}s"]


def live_view(name, worker, record, feed, width, height, said=None, sending=()) -> list:
    """Its pane by default: the status in a short header, then the session's conversation, its newest at the bottom."""
    status = caps.get("status")
    state = status.state_words(record) if status and record else str(record.get("state") or "unknown")
    bold, dim, off = _cloudlive.BOLD, _cloudlive.DIM, _cloudlive.OFF
    plain, wide = _cloudlive.plain, max(20, width - 1)
    label = pane_label(name)
    report = _report_line(record)
    if record.get("report") and record.get("summary") and record["summary"] not in report:
        report += f"  {' '.join(record['summary'].split())}"
    head = [f"{bold}{label}{off}" + plain(f"  {state}  {worker.get('branch') or '-'}")[:max(0, wide - len(label))],
            plain(f"report  {report}")[:wide], f"{dim}{'─' * wide}{off}"]
    behind = said or (feed.loaded and feed.trouble and f"behind: {feed.trouble}")
    if behind:
        head.insert(2, f"{dim}{plain(behind)[:wide]}{off}")
    if feed.trouble and not feed.loaded:
        rest = [f"the session's events can't be read: {feed.trouble}"[:wide], "", "its status card and its page in the browser still work"]
    elif not feed.loaded:
        rest = ["reading the session..."]
    else:
        rest = _cloudlive.body(feed.shown(), wide, max(1, height - len(head)), _cloudlive.look(), sending)
    return (head + rest)[:max(1, height)]


def with_box(lines, line, width, height, said=None, keys=LINE_KEYS) -> tuple:
    """(the whole window, the cursor's row and column in it, from 1): the conversation, and under it the box that is typed in, as
    Claude Code draws its own."""
    wide, colours = max(20, width - 1), _cloudlive.look()
    rows, (row, column) = line.rows(wide - 2, min(INPUT_LINES, max(1, height - 6)))
    grey = f"\x1b[{colours['grey']}m"
    box = [f"{grey}{'─' * wide}{_cloudlive.OFF}", *(f"{'❯ ' if at == 0 else '  '}{text}" for at, text in enumerate(rows)),
           f"{grey}{'─' * wide}{_cloudlive.OFF}", f"{grey}{_cloudlive.plain(said or keys)[:wide]}{_cloudlive.OFF}"]
    room = max(1, height - len(box))
    lines = lines[:room] + [""] * (room - len(lines))
    return [*lines, *box], (room + 2 + row, column + 3)


def _record(name, worker) -> dict:
    status = caps.get("status")
    return status.collect([name])[0] if status and worker.get("state") == "live" else {}


def pane_text(name, now=None, said=None, every=None, keys=KEYS) -> str:
    """Its status card as text, read fresh from the ledger and `athena status`."""
    worker = ledger.get(name) or {}
    return "\n".join(pane_view(name, worker, _record(name, worker), now, said, every, keys))


def open_link(url) -> str:
    """Opens `url` in the browser, macOS's `open` (xdg-open elsewhere). Returns what to show."""
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    try:
        done = subprocess.run([opener, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                              text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"could not open the link ({exc}): {url}"
    if done.returncode != 0:
        return f"could not open the link ({(done.stderr or '').strip() or f'exit {done.returncode}'}): {url}"
    return f"opened {url}"


def _quit_marker(name):
    return store.path("run", f"cloud-pane-{name}.quit")


def pane_quit(name) -> bool:
    """Whether its pane was quit with q: the watch and the doctor then leave its window be."""
    return _quit_marker(name).exists()


def _beating(name, every):
    """Its beat, every `every` seconds while this process lives, a live view in front of it or not."""
    def keep_beating():
        while True:
            try:
                beat(name)
            except OSError:
                pass
            time.sleep(every)
    threading.Thread(target=keep_beating, daemon=True).start()


def _key_within(timeout):
    """The key pressed in the pane within `timeout` seconds, or None."""
    try:
        ready, _, _ = select.select([sys.stdin], [], [], timeout)
    except (OSError, ValueError):  # no terminal to read
        time.sleep(timeout)
        return None
    if not ready:
        return None
    try:
        key = os.read(sys.stdin.fileno(), 1).decode(errors="replace")
    except OSError:
        key = ""
    if not key:  # at its end: no key will come
        time.sleep(timeout)
        return None
    return key


class _Typed:
    """What is typed in the pane, or a word from another thread that there is something to draw, whichever is first."""
    def __init__(self):
        self.out, self.into = os.pipe()
        os.set_blocking(self.into, False)
        self.decode = codecs.getincrementaldecoder("utf-8")("replace").decode

    def wake(self):
        try:
            os.write(self.into, b".")
        except OSError:  # full: it is awake already
            pass

    def __call__(self, timeout):
        """The text read within `timeout` seconds; "" when only woken, or None when neither came."""
        try:
            ready, _, _ = select.select([sys.stdin, self.out], [], [], timeout)
            if self.out in ready:
                os.read(self.out, 4096)
            if sys.stdin not in ready:
                return "" if ready else None
            read = os.read(sys.stdin.fileno(), 65536)
        except (OSError, ValueError):  # no terminal to read
            read = b""
        if not read:  # at its end: no key will come
            time.sleep(timeout)
            return None
        return self.decode(read)


class _Keys:
    """The pane's terminal, read a key at a time with nothing echoed, and given back as it was on the way out. `typing`: every key is
    the pane's own, enter told from ctrl+j, and what is pasted is marked as pasted."""
    def __init__(self, stream=None, typing=False):
        self.fd, self.saved, self.typing = None, None, typing
        stream = stream or sys.stdin
        try:
            if stream.isatty():
                self.fd = stream.fileno()
                self.saved = termios.tcgetattr(self.fd)
        except (OSError, ValueError, termios.error):
            self.fd = None

    def __enter__(self):
        if self.fd is not None:
            import tty
            tty.setcbreak(self.fd)
            if self.typing:
                mode = termios.tcgetattr(self.fd)
                mode[0] &= ~(termios.ICRNL | termios.IXON)
                mode[3] &= ~(termios.ISIG | termios.IEXTEN)
                termios.tcsetattr(self.fd, termios.TCSADRAIN, mode)
            sys.stdout.write("\x1b[?1049h\x1b[?25l" + ("\x1b[?2004h" if self.typing else ""))  # a screen of its own, so no redraw is left in the scrollback; no cursor
            sys.stdout.flush()
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)
            sys.stdout.write(("\x1b[?2004l" if self.typing else "") + "\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()


CLEAR = "\x1b[H\x1b[2J"


def _frame(lines, before=(), cursor=None) -> str:
    """A redraw of the lines that changed since `before`, taken by the terminal as one, so nothing flickers. `cursor`: where it blinks."""
    out = ["\x1b[?2026h\x1b[?25l"]
    out += [f"\x1b[{at};1H{line}\x1b[K" for at, line in enumerate(lines, 1) if at > len(before) or before[at - 1] != line]
    if len(before) > len(lines):
        out.append(f"\x1b[{len(lines) + 1};1H\x1b[J")
    if cursor:
        out.append(f"\x1b[{cursor[0]};{cursor[1]}H\x1b[?25h")
    return "".join(out) + "\x1b[?2026l"


def serve_pane(name, every=PANE_EVERY, out=None, typed=None, opener=open_link, feed=None, sender=None, rounds=None) -> int:
    """Its pane until it is retired, handed over or closed: the session's conversation as it goes on, and a box to type to it. What is
    entered goes to the session by Claude Code's own follow-up (`sender`). Tab shows the status card instead, ctrl+o opens the session
    in the browser and ctrl+d closes the pane. With no session on record there is only the card."""
    out, typed = out or sys.stdout, typed or _Typed()
    wake = getattr(typed, "wake", lambda: None)
    worker, record, read_at, said, drawn, size, spot = ledger.get(name) or {}, {}, None, None, [], None, None
    if feed is None and worker.get("cloud_session"):
        feed = _cloudlive.Feed(worker["cloud_session"], came=wake)
    line, nudged = Line(), time.time()
    outbox = _cloudlive.Outbox(sender or (lambda text: send({**worker, "name": name}, text)), came=wake)
    live = feed is not None
    if live:
        feed.start()
    out.write(CLEAR)
    try:
        while True:
            if read_at is None or time.monotonic() - read_at >= every:  # the window redraws oftener than the ledger is read
                worker, read_at = ledger.get(name) or {}, time.monotonic()
                record = _record(name, worker)
                try:
                    beat(name)
                except OSError:
                    pass
                try:
                    if feed is not None and _nudge_file(name).stat().st_mtime > nudged:  # athena sent it something
                        nudged = time.time()
                        feed.nudge()
                except OSError:
                    pass
            here = worker.get("state") == "live" and is_cloud(worker)
            now = shutil.get_terminal_size((100, 40))
            if now != size:
                size, drawn = now, []
                out.write(CLEAR)
            cursor = None
            if live and here:
                room = size[1] - 3 - len(line.rows(max(20, size[0] - 1) - 2, min(INPUT_LINES, max(1, size[1] - 6)))[0])
                lines = live_view(name, worker, record, feed, size[0], max(1, room), None, outbox.shown(feed.shown()))
                lines, cursor = with_box(lines, line, size[0], size[1], said)
            else:
                lines = pane_view(name, worker, record, said=said, every=every, keys=CARD_KEYS)
            if lines != drawn or cursor != spot:
                out.write(_frame(lines, drawn, cursor))
                out.flush()
                drawn, spot = lines, cursor
            if not here:
                return 0
            if rounds is not None:
                rounds -= 1
                if rounds <= 0:
                    return 0
            read = typed(max(0.05, every - (time.monotonic() - read_at)))
            if not read:  # something to draw, or nothing: what was said stays
                continue
            said = None
            for action, text in line.take(read):
                if action == "quit":
                    try:
                        store.write_json(_quit_marker(name), {"at": time.time()})
                    except OSError:
                        pass
                    out.write(CLEAR)
                    out.flush()
                    return 0
                if action == "open":
                    said = opener(link_of(worker)) if link_of(worker) else NO_LINK
                elif action == "view":
                    if feed is None:
                        said = NO_LINK
                    else:
                        live = not live
                        drawn = []
                        out.write(CLEAR)
                        feed.start() if live else feed.stop(wait=0)
                elif action == "clear":
                    said = "nothing typed. ctrl+d closes this window; the worker goes on"
                elif action == "send" and not live:
                    said = "tab goes back to the conversation, where a message can be typed"
                elif action == "send":
                    outbox.put(text, _cloudlive.count(feed.shown(), text))
                    feed.nudge()
    finally:
        if feed is not None:
            feed.stop()


def _pane_configure(p):
    p.add_argument("worker")
    p.add_argument("--once", action="store_true", help="print its status card once and exit")


def _pane_run(args):
    worker = ledger.get(args.worker)
    if not worker or not is_cloud(worker):
        raise CloudError(f"no cloud worker named {args.worker}")
    if args.once:
        print(pane_text(args.worker))
        return 0
    _quit_marker(args.worker).unlink(missing_ok=True)
    _beating(args.worker, PANE_EVERY)
    signal.signal(signal.SIGHUP, lambda *_: sys.exit(0))  # its window closed: the reader's `claude` and temp folder go with it
    linked = bool(_link() and _link().linked(worker))
    with _Keys(typing=not linked) as keys:
        return _serve_linked(args.worker, keys) if linked else serve_pane(args.worker)


class LinkedView:
    """What a linked worker's window shows while its terminal is not there: the session's events, as the cloud pane's own live
    view draws them, under a line that says why. The events are read only while this is on screen."""
    def __init__(self, name, feed=None):
        self.name, self.feed, self.reading = name, feed, False

    def __call__(self, said) -> str:
        worker = ledger.get(self.name) or {}
        if worker.get("state") != "live" or not worker.get("cloud_session"):
            return pane_text(self.name, said=said, every=_link().RETRY)
        if self.feed is None:
            self.feed = _cloudlive.Feed(worker["cloud_session"])
        if not self.reading:
            self.feed.start()
            self.reading = True
        size = shutil.get_terminal_size((100, 40))
        return "\n".join(live_view(self.name, worker, _record(self.name, worker), self.feed, size[0], size[1] - 1, said))

    def pause(self):
        """The terminal is back, or the window is closing: the reader's own `claude` stops."""
        if self.reading:
            self.feed.stop(wait=0)
            self.reading = False


def _serve_linked(name, keys) -> int:
    """A linked worker's window: its live terminal over the tailnet, and the session's events whenever that is not there."""
    link = _link()
    view = LinkedView(name)
    threading.Thread(target=link.follow, args=(name,), daemon=True).start()  # its messages to HQ, as they are posted

    def attach():
        worker = {**(ledger.get(name) or {}), "name": name}
        argv = link.ssh_argv(link.node_of(worker), ["tmux", "-u", "attach", "-t", link.TMUX_SESSION], tty=True)
        view.pause()
        keys.__exit__()  # the terminal as it was, for ssh to make its own; then a key at a time again
        try:
            return subprocess.run(argv).returncode
        finally:
            keys.__enter__()

    try:
        code = link.serve_pane(name, attach=attach, ensure=lambda: link.ensure(name), key_within=_key_within, out=sys.stdout,
                               view=view, live=lambda: (ledger.get(name) or {}).get("state") == "live",
                               opener=lambda: open_link(link_of(ledger.get(name) or {})) if link_of(ledger.get(name) or {}) else NO_LINK)
    finally:
        view.pause()
    if (ledger.get(name) or {}).get("state") == "live":  # ended with q, not by a retire: the watch leaves the window be
        try:
            store.write_json(_quit_marker(name), {"at": time.time()})
        except OSError:
            pass
    return code


def commands():
    return {"cloud-pane": caps.Command("a cloud worker's Rex window: its session live, or its status card",
                                       _pane_configure, _pane_run)}
