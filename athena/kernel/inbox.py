"""HQ's cross-session inbox: what athena says to HQ arrives there, shown as one dim `› Message from <sender>: … (ctrl+o to expand)`
line, and never in the human's input box. An idle HQ starts a turn with it; a busy one reads it between tool calls. Typing stays
the fallback, under the old rules (only while HQ is idle with an empty box), whenever the inbox can't be reached.

Claude Code binds a Unix socket per session (code.claude.com/docs/en/cross-session-messaging, "The session's inbox socket") and
exports its path to hooks as CLAUDE_CODE_MESSAGING_SOCKET. HQ's SessionStart hook (caps/hooks.py) writes it to hq-start.json with
the pid of HQ's Claude, so an inbox an earlier HQ recorded is never used: a rotation, revive or restart starts a new Claude, whose
own SessionStart writes its own. HQ's --settings set crossSessionInbound to accept (caps/hq.py), which is what lets a message with
no permission mode of its own through to a bypass-mode HQ instead of holding it for the human's approval.
"""
import json
import os
import re
import socket
import stat
import time
import uuid

from athena.kernel import agents, caps, store
from athena.kernel.backend import BackendError

TAG = "cross-session-message"
SEND_TIMEOUT = 5.0
LINGER = 0.15  # as Claude Code's own client on macOS: the connection ends about 150ms after the write
_CLOSER = re.compile(rf"<(?=\s*/?\s*{TAG})", re.I)


class Unreachable(Exception):
    pass


def encode(text, sender) -> bytes:
    """One line: a `user` frame whose content is the `<cross-session-message>` wrapper the receiver parses for the sender's name,
    as Claude Code 2.1.326's own SendMessage writes it. No `from` (nothing here has an inbox to answer to), no auth line (optional
    on macOS and Linux, and the token Claude Code exports is its own children's), no `from-mode` (athena is no session with a
    permission mode to claim). The wire format past the documented `{"type":"user","message":...}` stays here and nowhere else."""
    name = re.sub(r'["<>\r\n]', "", sender)
    body = _CLOSER.sub(r"<\\", text)
    content = f'<{TAG} from-name="{name}">\n{body}\n</{TAG}>'
    frame = {"msgV": 1, "msg_id": str(uuid.uuid4()), "type": "user", "message": {"role": "user", "content": content}, "priority": "next"}
    return (json.dumps(frame, ensure_ascii=False) + "\n").encode()


def owned_by(path, pid) -> bool:
    """Whether a messaging socket is the one of the Claude at `pid`: Claude Code names its socket after its own pid, <pid>.sock."""
    stem = os.path.basename(str(path)).rsplit(".sock", 1)[0]
    return bool(pid) and (stem == str(pid) or stem.startswith(f"{pid}-"))


def socket_of(name) -> str:
    """HQ's inbox, as its SessionStart hook recorded it, if that hook ran in the Claude now running under `name`. A record holding
    another Claude's socket under HQ's pid (an older hook wrote whichever Claude started with HQ's role) still finds HQ's own,
    <pid>.sock beside it, when that is there."""
    start = store.read_dict(store.path("hq-start.json"))
    path = start.get("messaging_socket")
    if not path:
        raise Unreachable("HQ's SessionStart hook recorded no inbox (its Claude started before this athena, or has no messaging)")
    pid = agents.read_pid(name)
    if not pid or start.get("pid") != pid:
        raise Unreachable(f"the inbox on record is an earlier HQ's (pid {start.get('pid')}), not the running one's ({pid})")
    if not owned_by(path, pid):
        beside = os.path.join(os.path.dirname(path), f"{pid}.sock")
        if not os.path.exists(beside):
            raise Unreachable(f"the inbox on record ({path}) isn't the socket of HQ's Claude (pid {pid})")
        path = beside
    try:  # a dead HQ's pid can be reused, and Claude Code names its socket after the pid: only HQ's own running Claude counts
        if not agents.stat_of(name):
            raise Unreachable(f"HQ's Claude (pid {pid}) isn't running")
    except agents.Unknown as exc:
        raise Unreachable(f"nobody can say HQ's Claude runs ({exc})")
    return _parked(pid, path)


def _parked(pid, path) -> str:
    """HQ's inbox once its conversation was moved out of its pane's Claude into a background job: the pane's Claude still answers
    on its own socket, but nothing said there reaches the conversation. Claude Code's session file for the pane's pid names the job
    (`parkedJobId`), and the job's own session file, <pid>.json under the background Claude's pid, holds its inbox. `path` (the
    pane's own) when nothing was parked, and when no Claude runs the job any more: a session file can outlive its job, and a
    conversation that came back to the pane is reached there; one that didn't is reached nowhere, whichever socket is tried."""
    sessions = agents.claude_dir() / "sessions"
    job = store.read_dict(sessions / f"{pid}.json").get("parkedJobId")
    if not job:
        return path
    found = []
    for entry in sessions.glob("*.json"):
        record = store.read_dict(entry)
        owner, there = record.get("pid"), record.get("messagingSocketPath")
        if record.get("jobId") != job or not isinstance(owner, int) or entry.stem != str(owner) or not isinstance(there, str):
            continue
        if owned_by(there, owner) and _socket_beside(there, path):
            try:
                found.append((entry.stat().st_mtime, owner, there))
            except OSError:
                continue
    try:  # a pid is reused: only a Claude still running as a background job counts
        running = agents._ps([owner for _, owner, _ in found]) if found else {}
    except agents.Unknown as exc:
        raise Unreachable(f"nobody can say HQ's background job {job} runs ({exc})")
    live = [(mtime, there) for mtime, owner, there in found if owner in running and _is_job(running[owner][1])]
    return max(live)[1] if live else path  # the newest, should a job's Claude have been replaced and its old file stayed


def _socket_beside(there, path) -> bool:
    """Whether `there` is a Unix socket of this user's, in the folder Claude Code keeps HQ's own in: a session file is only read."""
    try:
        st = os.lstat(there)
    except OSError:
        return False
    return stat.S_ISSOCK(st.st_mode) and st.st_uid == os.getuid() and os.path.dirname(there) == os.path.dirname(str(path))


def _is_job(command) -> bool:
    """A Claude running a background job: `claude bg-spare --bg-spare <claim socket>` once claimed, as Claude Code 2.1 starts it."""
    words = (command or "").split()
    return "--bg-spare" in words or "--bg" in words or words[1:2] in (["bg"], ["bg-spare"])


def _connect(path) -> socket.socket:
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(SEND_TIMEOUT)
    try:
        conn.connect(path)
    except OSError as exc:
        conn.close()
        raise Unreachable(f"HQ's inbox at {path} refused: {exc.strerror or exc}")
    return conn


def post(path, text, sender):
    """One message, one connection. Raises Unreachable when nothing took it."""
    line = encode(text, sender)
    conn = _connect(path)
    try:
        conn.sendall(line)
        time.sleep(LINGER)
    except OSError as exc:
        raise Unreachable(f"HQ's inbox at {path} refused: {exc.strerror or exc}")
    finally:
        conn.close()


def _settled_socket(name, settle) -> str:
    """socket_of, waited for up to `settle` seconds: a Claude just started may show itself ready a moment before its SessionStart
    hook has written its inbox down."""
    deadline = time.monotonic() + settle
    while True:
        try:
            return socket_of(name)
        except Unreachable:
            if time.monotonic() >= deadline:
                raise
        time.sleep(0.5)


def deliver(backend, record, text, sender, wait_box=0.0, settle=0.0) -> str:
    """Say `text` to HQ: to its inbox when it answers, whatever HQ is doing; else typed, as before, only while it is idle and its
    box empty. Returns 'inbox' or 'typed'; raises agents.Refused (or BackendError) when neither took it."""
    try:
        post(_settled_socket(record["name"], settle), text, sender)
        return "inbox"
    except Unreachable as exc:
        why = str(exc)
    try:
        now = agents.state(backend, record)
    except BackendError as exc:  # nothing typed yet: as agents.send says it, so a caller waits rather than reads it as sent
        raise agents.Refused("unknown", f"{exc}, and its inbox can't be reached: {why}")
    if now["state"] not in agents.READY:
        raise agents.Refused("not_idle", f"HQ is {now['state']}, and its inbox can't be reached: {why}")
    agents.send(backend, record, text, wait_box=wait_box)
    return "typed"


def check(name) -> caps.Check:
    """Doctor's line: where the next notice to HQ goes. Connecting and closing is Claude Code's own liveness probe. Typing still
    delivers, so falling back is said, not failed: an HQ started before this release types until its next start, and that is no
    alarm."""
    try:
        path = socket_of(name)
        _connect(path).close()
    except Unreachable as exc:
        return caps.Check("hq-delivery", True, f"falling back to typing: {exc}", short="typing")
    return caps.Check("hq-delivery", True, f"to HQ's inbox at {path}: notices arrive as collapsed lines, never typed", short="inbox")
