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
stop or archive a cloud session, so a retire records the worker retired and says where to archive it by hand.
"""
import fcntl
import json
import os
import pty
import re
import select
import shlex
import signal
import struct
import subprocess
import tempfile
import termios
import time

from athena.cli import UserError
from athena.kernel import bus, caps, config, gitops, ledger, store

SUMMARY = "cloud workers (spawn --cloud): their reports from their branch, messages to their session"
LAUNCH_TIMEOUT = 180
EXIT_WAIT = 10  # how long `claude --cloud` may run on once it has let go of its terminal
SEND_TIMEOUT = 60
LOOK_EVERY = 60  # how often a cloud worker's branch is fetched for a new report
LOG_DEPTH = 50  # how far back a branch is read for its newest report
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


def task_text(name, branch, base, slug, brief_text, condition=None, prompt=None, no_pr=False) -> str:
    """The cloud session's first message: the brief itself (its file is on this Mac), the goal, and how to report from there."""
    report = ('ATHENA-REPORT {"status":"DONE|DONE_WITH_CONCERNS|IN_PROGRESS|BLOCKED|NEEDS_CONTEXT","verify":"<command> -> pass|fail",'
              '"decisions":[],"concerns":[],"summary":"<a sentence or two>"}')
    pr = ("This work needs no PR: open none, and file DONE without one." if no_pr else
          f"Open a draft PR from {branch} into {base} with GitHub's REST API, as `gh pr` uses GraphQL, which this environment's "
          f"GitHub proxy refuses: `gh api repos/{slug}/pulls -f head={branch} -f base={base} -f title=\"...\" -f body=\"...\" "
          f"-F draft=true`.")
    parts = [f"You are athena worker {name}, running as a Claude Code cloud session.",
             f"Work only on the branch {branch}: commit there and push with `git push origin HEAD:{branch}`. Never push another branch.",
             pr]
    if brief_text:
        parts.append(f"Your brief follows between the BRIEF lines; read it first.\nBRIEF\n{brief_text.strip()}\nBRIEF")
    if condition:
        text = " ".join(condition.split())
        parts.append(f"Your goal: {text[len('/goal '):] if text.startswith('/goal ') else text}")
    elif prompt:
        parts.append(prompt.strip())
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


def launch(repo, branch, text, timeout=LAUNCH_TIMEOUT) -> dict:
    """`claude --cloud "<task>"`, run in a throwaway worktree on the branch, which is removed whatever happens. A local branch of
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
        try:
            code, said, why = _on_terminal([*_claude(), "--cloud", text], place, timeout)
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


def send(worker, text, timeout=SEND_TIMEOUT) -> str:
    """A follow-up into the worker's cloud session: `claude -p "<text>" --cloud <session>`, Claude Code's documented way."""
    target = worker.get("cloud_session") or worker.get("session_url")
    if not target:
        raise CloudError(f"{worker.get('name')} has no cloud session on record (its launch printed none), so nothing can reach it")
    try:
        proc = subprocess.run([*_claude(), "-p", text, "--cloud", target, "--output-format", "json"], capture_output=True,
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
    return "sent"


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
        summary = str(found.get("summary") or "")[:hooks.SUMMARY_LIMIT]
        if at:
            return {"state": "working", "report": None, "last_report": report, "summary": summary, "sha": sha, "why": None}
        why = hooks.refusal("", report, None)
        if not why and report["status"] in hooks.DONE and needs_pr and not pr_url:
            why = f"{report['status']} needs an open PR for {branch}, and none was found"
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
        try:
            look(name, worker, now)
        except gitops.GitError as exc:  # one branch that won't fetch doesn't keep the others from being read
            failed = failed or exc
    if failed:
        raise failed  # the watch logs it, and tells HQ when it keeps happening
    return []


def retire(name, worker) -> dict:
    """Recorded retired; its branch is never touched. Claude Code documents no command that stops or archives a cloud session."""
    ledger.append("update", name, retiring=time.time())
    try:
        from athena.caps.retire import _history
        _history(caps.CTX, worker, name)
        ledger.append("retire", name, removed=False, retiring=None, cloud_left_running=worker.get("session_url") or True)
    except Exception:
        ledger.append("update", name, retiring=None)
        raise
    bus.emit("worker.retired", name=name)
    return {"name": name, "cloud": True, "session_url": worker.get("session_url"), "branch": worker.get("branch"), "kept": [],
            "removed": False}


def commands():
    return {}
