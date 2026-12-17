"""The Slack doorbell: rings `slack-new <id> <n>` when the human's DMs or configured channels have new messages, and
`slack-new <id> <n> [dm] thread <ts>` for new replies in a thread of a DM, or in a thread the human started or replied in, in any
channel they are in but the external ones (`read_threads`, config `slack_threads`). It reads each message's author and time; its text
only to test, in memory, whether it addresses Claude or athena (`_addressed`), keeping nothing of it but that yes or no. The token
only ever goes in an Authorization header of read methods.

State is in its own slack-rex.json: the old athena's slack.json has its own shape and stays untouched.
"""
import http.client
import json
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from athena.kernel import caps, config, store, world

SUMMARY = "ring when the human's DMs, watched channels or own threads have something new"
POLL_EVERY = 60
MOST = 40
MOST_WAIT = 900
TOKEN_ERRORS = {"token_revoked", "token_expired", "invalid_auth", "account_inactive", "not_authed"}
API = "https://slack.com/api/"
CALL_TIMEOUT = 30  # one call, on the wall clock: DNS, connect and every byte of the answer
READ_LIMIT = 60  # one pass, every call together
RETRIES = (1, 3)  # the pauses before each quiet retry of a dropped read, while the pass has the time
FAILS_TOLD = 3  # a read that broke off (TOLD_WHEN_LASTING) this many polls running wakes HQ, once; a miss before that is only logged
TOLD_WHEN_LASTING = {"TimedOut"} | {c.__name__ for c in vars(http.client).values()
                                     if isinstance(c, type) and issubclass(c, http.client.HTTPException)}


class SlackError(Exception):
    pass


class RateLimited(SlackError):
    def __init__(self, method, retry_after):
        super().__init__(f"{method}: ratelimited")
        self.retry_after = retry_after


class Spent(RateLimited):
    """A method at CALLS_A_MINUTE: our own limit, not Slack's. The pass stops as at a rate limit, and the next one is not put off."""

    def __init__(self, method):
        super().__init__(method, 0)


class TimedOut(RateLimited):
    """A call past its limit. The pass stops there, as at a rate limit: what was read still rings, and nothing unread is marked seen.
    Unlike a rate limit it counts as a failed poll (`tick`), backing off as any outage does."""

    def __init__(self, method, seconds):
        SlackError.__init__(self, f"{method}: TimedOut")
        self.retry_after, self.method, self.seconds = 0, method, seconds


class _Dropped(Exception):
    """A read that broke off (IncompleteRead, a reset, a 5xx): worth one more try."""


def read_token():
    """From the Keychain, through the door. No item, a locked Keychain or a shut door all mean no doorbell."""
    try:
        found = world.run("security", "find-generic-password", "-s", "athena-slack", "-w", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return (found.stdout.strip() or None) if found.returncode == 0 else None


class Client:
    """Each call is bounded on the wall clock, the pass as a whole too (READ_LIMIT): urlopen's own timeout is per socket read, never
    covers the name lookup, and counts only time awake, so one slow answer held the watch's loop for minutes. A call past its bound
    is left to finish on a thread of its own and its answer dropped: TimedOut. A dropped read is tried again, quietly."""

    def __init__(self, token, limit=None):
        self._token = token
        self.deadline = time.time() + (READ_LIMIT if limit is None else limit)
        self.timed_out = None
        self.again = lambda method: None  # told of each retry, which is a call too (_Metered)

    def call(self, method, **params) -> dict:
        world.require("Slack")
        url = f"{API}{method}?" + urllib.parse.urlencode(params)
        for pause in (*RETRIES, None):
            try:
                return self._bounded(method, url)
            except _Dropped as exc:
                if pause is None or time.time() + pause >= self.deadline:
                    raise SlackError(f"{method}: {exc}")
                time.sleep(pause)
                self.again(method)

    def _bounded(self, method, url) -> dict:
        left = min(CALL_TIMEOUT, self.deadline - time.time())
        if left <= 0:
            self.timed_out = method
            raise TimedOut(method, READ_LIMIT)
        box = {}
        worker = threading.Thread(target=self._fetch, args=(method, url, left, box), name="slack-call", daemon=True)
        worker.start()
        end = time.time() + left
        while worker.is_alive() and time.time() < end:
            worker.join(min(1.0, max(0.0, end - time.time())))
        if worker.is_alive():
            self.timed_out = method
            raise TimedOut(method, left)
        if "error" in box:
            raise box["error"]
        return box["data"]

    def _fetch(self, method, url, left, box):
        try:
            box["data"] = self._get(method, url, left)
        except BaseException as exc:
            box["error"] = exc

    def _get(self, method, url, left) -> dict:
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {self._token}"})
        try:
            with urllib.request.urlopen(request, timeout=left) as response:
                data = json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise RateLimited(method, int(exc.headers.get("Retry-After") or POLL_EVERY))
            if exc.code >= 500:
                raise _Dropped(f"HTTP {exc.code}")
            raise SlackError(f"{method}: HTTP {exc.code}")
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            raise _Dropped(type(exc).__name__)
        except ValueError as exc:
            raise SlackError(f"{method}: {type(exc).__name__}")
        if not data.get("ok"):
            raise SlackError(f"{method}: {data.get('error')}")
        return data


class _Metered:
    """A client held to CALLS_A_MINUTE a method, over any 60 s, retries and pages included: `calls` keeps the last minute's times in
    the state, so one pass counts against the next. A call that would be one too many waits its turn when that is near (a slow pass,
    then a quick one), else raises Spent."""

    def __init__(self, client, calls, now, until):
        self._client, self._calls, self._now, self._began, self.until = client, calls, now, time.time(), until
        self._made = {}
        client.again = self.take

    def age(self) -> float:
        """Seconds into the pass."""
        return time.time() - self._began

    def now(self) -> float:
        return self._now + self.age()

    def timed_out(self):
        """Whether the last call did, taking it back: one made for the human's threads alone is no failed poll (`_stopped`)."""
        method, self._client.timed_out = getattr(self._client, "timed_out", None), None
        return method

    def room(self, method) -> int:
        now = self.now()
        self._calls[method] = [at for at in self._calls.get(method) or [] if now - 60 < at <= now]
        return CALLS_A_MINUTE - len(self._calls[method])

    def made(self, method) -> int:
        """The calls made with this client so far."""
        return self._made.get(method, 0)

    def take(self, method):
        while self.room(method) <= 0:
            wait = self._calls[method][0] + 60 - self.now()
            if wait > CALL_WAIT:
                raise Spent(method)
            time.sleep(max(wait, 0.01))
        self._calls[method].append(self.now())
        self._made[method] = self.made(method) + 1

    def call(self, method, **params) -> dict:
        self.take(method)
        return self._client.call(method, **params)


COUNTED = (None, "thread_broadcast", "file_share", "me_message")
THREAD_LOOKBACK = 7 * 86400  # a thread whose parent is older, or not in the newest 100 messages read, is left to the sweep
PAGES = 20
PAGE = 100
CHANNEL_HOLD = 300
CALLS_A_MINUTE = 50  # to any one method: Slack's documented floor for each one used here (Tier 3)
CALL_WAIT = 15  # at that limit, the longest wait for a call's turn; past it the pass stops and the rest waits for the next
DM_REPLIES = 10  # of a minute's conversations.replies, kept for the DMs' threads
PASS_SPARE = 2  # of a minute's conversations.history, kept for a pass beyond what the last one took: a read tried again, a second page
THREADS_UNTIL = 55  # seconds into a pass after which no thread of a channel is begun: READ_LIMIT, less a slow call
THREADS_LEAST = 15  # seconds the human's threads have at least, when their turn comes late
THREADS_WAIT = 3  # passes after which their turn comes before the next one, should each have taken the loop's every turn
ACTIVE = 86400  # a thread someone posted in this recently is read every turn, or every other one when there are too many
ACTIVE_WITHIN = 2 * POLL_EVERY
QUIET_AFTER, QUIET_WITHIN = 120, 240  # any other followed thread: not again before the first, and by the second
HOT_WITHIN, COLD_WITHIN = 2 * POLL_EVERY, 300  # a channel read for its threads: one where a thread of theirs is active, any other
GONE = ("thread_not_found", "channel_not_found", "not_in_channel")
_PR = __import__("re").compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
_ADDRESS = __import__("re").compile(r"\b(?:claude|athena)\b", __import__("re").IGNORECASE)


def _pages(client, method, key, **params) -> list:
    """Every page of a listing, as the old athena read them: a cut-off list of conversations misses DMs."""
    out, cursor = [], None
    for _ in range(PAGES):
        data = client.call(method, limit=200, **({"cursor": cursor} if cursor else {}), **params)
        out += [c for c in data.get(key) or [] if isinstance(c, dict)]
        cursor = (data.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break
    return out


def poll(client, state: dict, channels, allow_bots=(), active_minutes=15, now=None, open_prs=None, claude_user=None,
         follow=False, late=0.0) -> list:
    """One pass, on any client with `call`: the conversations to ring, as (id, count, dm, active), and a thread's new replies as
    (id, count, dm, active, thread_ts). First sight starts at now. At most MOST conversations a pass, taken in turn, so every DM is
    read within a few passes. A rate limit stops the pass (RateLimited). A DM the human is replying in, at the top or in a thread,
    rings `active` (held from HQ); once their window lapses, what came after their last message rings once. What the human posted
    through an app (HQ, through the Claude connector) is not them at the keyboard (`_by_app`). What they already read in Slack does
    not ring, unless it addresses Claude or athena (`_addressed`): a conversation with something new reads its `last_read`
    (`_last_read`), one call; without it, it rings as before. Each conversation is read newest first back to its cursor (`_read`);
    one more than a page behind catches up in one line, its count real. With `follow`, the human's threads in the internal channels read
    here are kept for `read_threads`, whose turn comes after this one. `late`: how long after `now` the pass really begins."""
    now = time.time() if now is None else now
    state.pop("rate_limited", None)
    client = _Metered(client, state.setdefault("calls", {}), now + late, THREADS_UNTIL)
    if not state.get("me"):
        state["me"] = client.call("auth.test").get("user_id")
    me, seen, last_mine = state["me"], state.setdefault("seen", {}), state.setdefault("mine", {})
    held, held_threads = state.setdefault("held", {}), state.setdefault("held_threads", {})
    state.setdefault("threads_from", state.get("polled") or now)  # threads are followed from the pass that first followed them
    first_poll = not state.get("polled")
    conversations = [(c, False) for c in channels]
    if open_prs and open_prs not in channels:
        conversations.append((open_prs, False))
    conversations += [(c["id"], True) for c in _pages(client, "users.conversations", "channels", types="im,mpim", exclude_archived="true")]
    state["pass_reads"], began = min(len(conversations), MOST), client.made("conversations.history")
    if first_poll:  # first sight starts at now, for every conversation listed, read this pass or not
        for conversation, _ in conversations:
            seen.setdefault(conversation, str(now))
        state["polled"] = now
        return []
    rotation = {c for c, _ in conversations}
    if not follow:
        _unfollow(state, channels, rotation)
    internal = set(state.get("internal") or [])  # as last listed: those whose threads are kept
    for conversation, _ in conversations:  # seen from the moment it is first listed, read this pass or later, as the old athena did
        seen.setdefault(conversation, str(state.get("polled")))
    start = int(state.get("next") or 0) % max(len(conversations), 1)
    turn = (conversations[start:] + conversations[:start])[:MOST]
    rings = []
    done = 0
    for conversation, dm in turn:
        oldest = seen.get(conversation) or str(state.get("polled"))  # one first listed later starts at the last completed poll, as athena
        try:
            history, pages = _read(client, conversation, oldest)
        except RateLimited as exc:
            state["rate_limited"] = exc.retry_after  # what was read so far still rings; the rest waits for the next pass
            break
        except SlackError as exc:
            _skipped(exc)
            done += 1
            continue
        done += 1
        counted, app_posts = [], []
        newest = oldest
        messages = sorted(history, key=lambda m: float(m.get("ts") or 0))
        followed = not dm and conversation in internal
        if followed:
            try:
                _find(state, conversation, messages, oldest, me, now)
            except Exception as exc:  # whatever breaks here, the DMs ring, and the channel is read again from where it was
                _broke(exc)
                continue
            app_posts += (state.get("app_posted") or {}).pop(conversation, [])  # those `read_threads` found in its threads
        for message in messages:
            if float(message.get("ts") or 0) <= float(oldest):
                continue
            newest = max(newest, str(message.get("ts")), key=float)
            if message.get("user") == me:
                if not _by_app(message):
                    last_mine[conversation] = float(message.get("ts"))
                    held.pop(conversation, None)
                else:
                    app_posts.append(float(message.get("ts")))
                if conversation == open_prs:
                    _record_posts(message)
                continue
            if message.get("subtype") not in COUNTED:
                continue
            if message.get("bot_id") and message.get("bot_id") not in allow_bots:
                continue
            if conversation == open_prs and conversation not in channels:
                continue
            counted.append((float(message.get("ts")), _addressed(message, claude_user), str(message.get("thread_ts"))))
        seen[conversation] = newest
        threads, limited = [], False
        if followed:
            table = _followed(state, conversation)
            try:
                # #open-prs's, read for nothing else, wait for `read_threads`, where a hang or a 429 is kept off the DMs
                moved = [(conversation, t) for t, e in table.items() if _moved(e)] if conversation in channels else []
                found, stopped = _read_due(client, state, moved, me, now, allow_bots, claude_user, {conversation: app_posts})
                if stopped:
                    state["rate_limited"], limited = stopped.retry_after, True
                threads = [(thread, replies) for _, thread, replies in found]
            except Exception as exc:
                _broke(exc)
            # a reply also sent to the channel rings once: as its thread's, or here while whose thread it is isn't settled
            counted = [c for c in counted if (table.get(c[2]) or {}).get("whose") != "me"]
            for ts, _, thread in counted:
                if (table.get(thread) or {}).get("whose") == "?":
                    table[thread].setdefault("told", []).append(ts)
        elif not (conversation == open_prs and conversation not in channels):
            parents = [m for m in messages if float(m.get("ts") or 0) >= now - THREAD_LOOKBACK]
            threads, limited = _threads(client, state, conversation, dm, parents, oldest, me, allow_bots, now, app_posts, claude_user)
        stop = False
        if counted and not limited:
            read, stop = _last_read(client, state, conversation)
            if read is not None and any(read >= posted for posted in app_posts):
                read = None  # the human's app post this pass may have moved it past what they never saw: ring as before
            counted = [c for c in counted if read is None or c[0] > read or c[1]]  # addressed rings, read or not
        count = len(counted)
        if pages > 1 and threads and not followed:  # a catch-up of more than a page rings one line, its threads' replies in its count
            count += sum(replies for _, replies in threads)
            threads = []
        active = bool(dm and active_minutes and now - float(last_mine.get(conversation) or 0) < active_minutes * 60)
        if count:
            if active:
                held[conversation] = int(held.get(conversation) or 0) + count
            rings.append((conversation, count, dm, active))
        for thread, replies in threads:
            if active:
                waiting = held_threads.setdefault(conversation, {})
                waiting[thread] = int(waiting.get(thread) or 0) + replies
            rings.append((conversation, replies, dm, active, thread))
        if limited:  # first again next pass, for the threads it did not reach; what was counted keeps its cursors
            done -= 1
            break
        if stop:  # read whole, its read cursor rate-limited: it rang as before, and the rest waits for the next pass
            break
    state["next"] = start + done
    state["pass_reads"] = max(state["pass_reads"], client.made("conversations.history") - began)
    lapsed = lambda c: not active_minutes or now - float(last_mine.get(c) or 0) >= active_minutes * 60
    for conversation in list(held):
        if lapsed(conversation):
            rings.append((conversation, int(held.pop(conversation)), True, False))
    for conversation in list(held_threads):
        if lapsed(conversation):
            for thread, replies in sorted(held_threads.pop(conversation).items(), key=lambda t: float(t[0])):
                rings.append((conversation, int(replies), True, False, thread))
    state["polled"] = now
    return rings


def _read(client, conversation, oldest) -> tuple:
    """A conversation's messages, newest first, a page at a time back to the cursor `oldest`: (messages, pages read). The first page
    is always read whole, as its newest PAGE messages are where threads' parents are found. Never Slack's `oldest` parameter: given
    without `latest`, Slack pages from the oldest message after it, so a conversation with more than a page in the window never
    showed its newest messages. At most PAGES pages: a cursor further back than that counts what they held."""
    messages, cursor, pages = [], None, 0
    while pages < PAGES:
        data = client.call("conversations.history", channel=conversation, limit=PAGE, **({"cursor": cursor} if cursor else {}))
        pages += 1
        batch = [m for m in data.get("messages") or [] if isinstance(m, dict)]
        messages += batch
        cursor = (data.get("response_metadata") or {}).get("next_cursor")
        if not cursor or not batch or min(float(m.get("ts") or 0) for m in batch) <= float(oldest):
            break
    return messages, pages


def _by_app(message) -> bool:
    """The human's account posting through an app, as HQ does through the Claude connector: Slack gives it an `app_id` (and no
    `client_msg_id`); what the human types in Slack never has one."""
    return bool(message.get("app_id"))


def _addressed(message, claude_user=None) -> bool:
    """Whether a message speaks to Claude or athena ("Claude, ...", "hi athena", a mention of the Claude app's user, config
    `slack_claude_user`, as <@U...> or <@U...|name>): those ring whether or not the human read them, as HQ must answer. The text is
    only matched here, in memory; nothing of it is kept or logged."""
    text = str(message.get("text") or "")
    return bool(_ADDRESS.search(text)) or bool(claude_user) and any(f"<@{claude_user}{end}" in text for end in ">|")


def _last_read(client, state, conversation) -> tuple:
    """How far the human has read the conversation in Slack, from conversations.info's `last_read`, and whether a rate limit stopped
    the call: (ts or None, limited). None rings as before; why goes in `read_cursor_off`, told once by `tick`. A rate limit is not a
    missing cursor."""
    try:
        channel = client.call("conversations.info", channel=conversation).get("channel")
    except RateLimited as exc:
        state["rate_limited"] = exc.retry_after
        return None, True
    except SlackError as exc:
        state["read_cursor_off"] = str(exc)
        return None, False
    read = _ts(channel.get("last_read") if isinstance(channel, dict) else None)
    if read is None:
        state["read_cursor_off"] = "conversations.info: no last_read"
    return read, False


def _ts(value):
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _threads(client, state, conversation, dm, messages, oldest, me, allow_bots, now, app_posts=None, claude_user=None):
    """The new replies in one conversation's threads, as [(thread_ts, count)], and whether a rate limit stopped the read. A parent's
    latest_reply says which threads moved, so only those are read, with one conversations.replies call each. A DM's every thread
    counts; a channel's only when the human started it, is among its reply_users, or was seen replying in it (Slack lists five
    reply_users at most, so a longer list's thread is read whole to see whether the human is in it, and one that is not theirs is
    skipped in `not_mine` until its latest_reply moves). Each thread keeps its own cursor in `threads`, so a reply is counted once;
    one first seen starts at the conversation's cursor before this pass, never before the pass that first followed threads. Every
    thread to read has its start saved before the first read, so one a rate limit or a failure leaves unread keeps it. The human's
    own replies and bots are skipped, and the human's reply marks the DM active, unless posted through an app; those go in
    `app_posts`. A reply at or before the parent's `last_read` (the human's read cursor in that thread, on the parent as
    conversations.replies gives it, else as conversations.history did) is not counted, unless it addresses Claude or athena; a parent
    without one, or one at or past the human's app reply in this read, counts as before."""
    known = state.setdefault("threads", {}).setdefault(conversation, {})
    not_mine = state.setdefault("not_mine", {}).setdefault(conversation, {})
    unsure_from = state.setdefault("unsure_from", {}).setdefault(conversation, {})
    last_mine, held = state.setdefault("mine", {}), state.setdefault("held_threads", {})
    start = str(max(float(oldest), float(state.get("threads_from") or 0)))
    todo = []
    for parent in messages:
        thread = str(parent.get("ts") or "")
        if not thread or parent.get("thread_ts") != thread or not parent.get("latest_reply"):
            continue
        latest, users = str(parent["latest_reply"]), parent.get("reply_users") or []
        unsure = not dm and thread not in known and parent.get("user") != me and me not in users
        if unsure and (int(parent.get("reply_users_count") or 0) <= len(users) or float(latest) <= float(not_mine.get(thread) or 0)):
            continue
        cursor = known.get(thread) or unsure_from.get(thread) or max(start, str(not_mine.get(thread) or start), key=float)
        if float(latest) <= float(cursor):
            continue
        (unsure_from if unsure else known)[thread] = cursor  # saved before any read: a stopped pass keeps every start
        todo.append((thread, cursor, unsure, latest, _ts(parent.get("last_read"))))
    found = []
    for thread, cursor, unsure, latest, read in todo:
        try:
            replies = client.call("conversations.replies", channel=conversation, ts=thread, limit=200,
                                  **({} if unsure else {"oldest": cursor}))
        except RateLimited as exc:
            state["rate_limited"] = exc.retry_after  # the threads not read keep their saved start for the next pass
            return found, True
        except SlackError as exc:
            _skipped(exc)
            continue
        thread_messages = replies.get("messages") or []
        count, newest, by_app, typed = _new_replies(thread_messages, thread, cursor, read, me, allow_bots, claude_user)
        if app_posts is not None:
            app_posts += by_app
        unsure_from.pop(thread, None)
        if unsure and not any(reply.get("user") == me for reply in thread_messages):
            not_mine[thread] = latest  # not the human's thread: not read again until a newer reply
            continue
        not_mine.pop(thread, None)
        if typed:
            last_mine[conversation] = max(float(last_mine.get(conversation) or 0), typed)
            held.get(conversation, {}).pop(thread, None)
        known[thread] = newest
        if count:
            found.append((thread, count))
    for table in (known, not_mine, unsure_from):
        for thread in [t for t in table if float(t) < now - THREAD_LOOKBACK]:
            del table[thread]
    return found, False


def _new_replies(messages, thread, cursor, read, me, allow_bots, claude_user, broadcasts=False, told=()) -> tuple:
    """What one read of a thread says, by the rules of `_threads`: (replies that ring, the cursor after them, when the human replied
    through an app, when they last typed one). `read` is the human's read cursor there, unless the parent in `messages` has its own.
    A reply also sent to the channel counts only with `broadcasts`, and not if it rang at the top already (`told`); without it, it counts
    at the top."""
    head = next((m for m in messages if str(m.get("ts")) == thread), None) or {}
    read = _ts(head.get("last_read")) if "last_read" in head else read
    replies = sorted((m for m in messages if str(m.get("ts")) != thread and float(m.get("ts") or 0) > float(cursor)),
                     key=lambda m: float(m["ts"]))
    by_app = [float(r["ts"]) for r in replies if r.get("user") == me and _by_app(r)]
    if read is not None and any(read >= posted for posted in by_app):
        read = None  # the human's app reply may have moved it past what they never saw: ring as before
    count, newest, typed = 0, cursor, None
    for reply in replies:
        newest = str(reply["ts"])
        if reply.get("user") == me:
            typed = typed if _by_app(reply) else float(newest)
            continue
        if read is not None and float(newest) <= read and not _addressed(reply, claude_user):  # the human read it, and it is not to HQ
            continue
        if reply.get("subtype") not in COUNTED or (reply.get("subtype") == "thread_broadcast" and not broadcasts):
            continue
        if float(newest) in told:
            continue
        if reply.get("bot_id") and reply.get("bot_id") not in allow_bots:
            continue
        count += 1
    return count, newest, by_app, typed


def _external(channel) -> bool:
    """A channel shared with another organization, by its name or by Slack's word: never read for its threads. One with no name can't
    be told, so it counts as one. The name is only looked at here: never kept, never logged."""
    name = str(channel.get("name") or "").lower()
    return not name or name.startswith("ext-") or "-ext-" in name or bool(channel.get("is_ext_shared"))


def _followed(state, conversation) -> dict:
    """The threads kept for one channel, by their ts. Each has `whose`: "me", a thread the human started or replied in; "?", one
    Slack's list of five repliers can't settle, to be read whole; "other", one read and not theirs. `from`: replies at or before it are
    told. `last`: the newest post known in it. `read`: when it was last known to have nothing newer, 0 while it does."""
    return state.setdefault("followed", {}).setdefault(conversation, {})


def _moved(entry) -> bool:
    return entry["whose"] != "other" and not entry["read"] and float(entry["last"]) > float(entry["from"])


def _list_channels(client, state, channels, now) -> list:
    """The internal channels the human is in, as ids (kept in `internal`). One first listed starts at now (`follow_from`); one no longer
    listed (left, archived, or external by now) is forgotten, so it starts at now again if it comes back. A configured channel goes on
    from where it was read, its threads' cursors with it."""
    listed = _pages(client, "users.conversations", "channels", types="public_channel,private_channel", exclude_archived="true")
    internal = [str(c["id"]) for c in listed if not _external(c) and not c.get("is_archived")]
    first, seen = state.setdefault("follow_from", {}), state.setdefault("seen", {})
    for conversation in [c for c in first if c not in internal]:
        if conversation in channels:
            _give_back(state, conversation)
        for table in (first, state.get("followed") or {}, state.get("channel_read") or {}):
            table.pop(conversation, None)
    for conversation in internal:
        if conversation in first:
            continue
        configured = conversation in channels
        first[conversation] = 0 if configured else now
        seen.setdefault(conversation, str(now))
        known, unsure, not_mine = ((state.get(table) or {}).pop(conversation, None) or {} for table in ("threads", "unsure_from", "not_mine"))
        if configured:
            table = _followed(state, conversation)
            table.update({t: {"whose": "other", "from": at, "last": at, "read": 0} for t, at in not_mine.items()})
            table.update({t: {"whose": "?", "from": at, "last": max(t, at, key=float), "read": 0} for t, at in unsure.items()})
            table.update({t: {"whose": "me", "from": at, "last": max(t, at, key=float), "read": 0} for t, at in known.items()})
    state["internal"] = internal
    return internal


def _give_back(state, conversation):
    """A configured channel's threads, as `_threads` keeps them: it reads them on from there, and tells nothing twice."""
    for key, whose in (("threads", "me"), ("unsure_from", "?"), ("not_mine", "other")):
        table = (state.get("followed") or {}).get(conversation) or {}
        state.setdefault(key, {})[conversation] = {t: e["from"] for t, e in table.items() if e["whose"] == whose}


def _unfollow(state, channels, rotation):
    """`slack_threads` turned off: what was kept for it goes, so turning it on again starts at now, and a configured channel's threads go
    on as they were read without it."""
    for conversation in state.pop("follow_from", None) or {}:
        if conversation in channels:
            _give_back(state, conversation)
        elif conversation not in rotation:
            state["seen"].pop(conversation, None)
    for key in ("followed", "internal", "channel_read", "app_posted", "follow_retry_at"):
        state.pop(key, None)


def _find(state, conversation, messages, oldest, me, now):
    """The human's threads among a channel's messages, kept in `_followed` before any of them is read, so a stopped pass loses none. A
    post of theirs with no reply yet is one too. A thread found now starts at the channel's cursor `oldest`, the last read before
    this; a parent's latest_reply says whether there is anything to read."""
    table = _followed(state, conversation)
    state.setdefault("channel_read", {})[conversation] = now
    start = max(oldest, state.get("threads_from") or 0, state["follow_from"].get(conversation) or 0, key=float)
    for parent in messages:
        thread = str(parent.get("ts") or "0")
        if float(thread) < now - THREAD_LOOKBACK or str(parent.get("thread_ts") or thread) != thread:
            continue
        latest, users, entry = str(parent.get("latest_reply") or thread), parent.get("reply_users") or [], table.get(thread)
        if not entry or entry["whose"] != "me":
            since = str(max(start, thread, *([entry["last"]] if entry and entry["whose"] == "other" else []), key=float))
            if entry and entry["whose"] == "?":
                since = entry["from"]
            if me in users or (parent.get("user") == me and parent.get("subtype") in COUNTED):
                entry = table[thread] = {"whose": "me", "from": since, "last": latest, "read": 0, "told": (entry or {}).get("told") or []}
            elif not parent.get("latest_reply") or int(parent.get("reply_users_count") or 0) <= len(users):
                table.pop(thread, None)
                continue
            elif not entry or (entry["whose"] == "other" and float(latest) > float(entry["last"])):
                entry = table[thread] = {"whose": "?", "from": since, "last": latest, "read": 0}
            elif entry["whose"] == "other":
                continue
        entry["last"] = max(entry["last"], latest, key=float)
        entry["last_read"], entry["paged"] = _ts(parent.get("last_read")), now
        if entry["whose"] == "me":
            entry["read"] = 0 if float(latest) > float(entry["from"]) else now


def _take(table, thread, data, since, me, now, allow_bots, claude_user, app_posts) -> int:
    """What conversations.replies answered, from `since`, for one thread: how many of its replies ring. Its cursor moves last of all."""
    entry = table[thread]
    entry.pop("tried", None)
    messages = [m for m in data.get("messages") or [] if isinstance(m, dict)]
    more = bool(data.get("has_more") or (data.get("response_metadata") or {}).get("next_cursor"))
    newest = max([entry["last"], *(str(m.get("ts") or 0) for m in messages)], key=float)
    if entry["whose"] == "?":
        if any(m.get("user") == me for m in messages):
            entry["whose"] = "me"
            if float(since or 0) > float(entry["from"]):  # this page starts past the cursor: read from there, next
                return 0
        elif more and messages:
            entry["scanned"] = max((str(m.get("ts") or 0) for m in messages), key=float)
            return 0
        else:
            table[thread] = {"whose": "other", "from": newest, "last": newest, "read": now}
            return 0
    count, cursor, by_app, _ = _new_replies(messages, thread, entry["from"], entry.get("last_read"), me, allow_bots, claude_user,
                                        broadcasts=True, told=entry.get("told") or ())
    app_posts += by_app
    more = more and float(cursor) > float(entry["from"])
    entry.update({"from": cursor, "last": newest, "read": 0 if more else now})
    return count


def _read_due(client, state, due, me, now, allow_bots, claude_user, app_posts) -> tuple:
    """Reads each (channel, thread) of `due`, one conversations.replies call each, while the minute and the pass have room: the new
    replies as [(channel, thread, count)], and the rate limit that stopped it, if one did. Whatever was not read keeps its cursor; one
    that failed was `tried`, so the others go before it. The human's own replies through an app go in `app_posts`, by channel."""
    found = []
    for conversation, thread in due:
        if client.room("conversations.replies") <= DM_REPLIES or client.age() > client.until:
            break
        table = _followed(state, conversation)
        entry = table[thread]
        since = entry["from"] if entry["whose"] == "me" else entry.get("scanned")
        try:
            data = client.call("conversations.replies", channel=conversation, ts=thread, limit=200, **({"oldest": since} if since else {}))
            count = _take(table, thread, data, since, me, now, allow_bots, claude_user, app_posts.setdefault(conversation, []))
        except RateLimited as exc:
            entry["tried"] = now
            return found, exc
        except SlackError as exc:
            _skipped(exc)
            entry["tried"] = now
            if str(exc).endswith(GONE):
                del table[thread]
            continue
        except Exception as exc:  # caught here, so what the others of this batch found still rings
            _broke(exc)
            entry["tried"] = now
            continue
        if count:
            found.append((conversation, thread, count))
    return found, None


def read_threads(client, state, channels, allow_bots=(), now=None, open_prs=None, claude_user=None, until=40.0, late=0.0) -> list:
    """The human's threads in every internal channel, as rings like `poll`'s: on a turn of their own, so no DM waits for them, and for
    `until` seconds at most. First the channels `poll` does not read, one call each for the newest PAGE messages, to find threads and
    see which moved: as many as the minute has calls left, the one longest past its turn first, and a channel where the human has an
    active thread has its turn sooner. Then the threads themselves, whether or not their parent is still on that page: the moved ones,
    then whichever is due first. A channel's own messages never ring from here. A thread is let go once a read found its last post
    THREAD_LOOKBACK old. What goes wrong here stays here (`_stopped`): the DMs are read at their next pass as if it had not."""
    now = time.time() if now is None else now
    state.pop("rate_limited", None)
    client = _Metered(client, state.setdefault("calls", {}), now + late, until)
    me, rotation = state["me"], {*channels, *([open_prs] if open_prs else [])}
    rings, active = [], lambda entry: now - float(entry["last"]) < ACTIVE
    if now < float(state.get("follow_retry_at") or 0):
        return rings
    try:
        internal = _list_channels(client, state, channels, now)
    except RateLimited as exc:
        _stopped(client, state, exc, now)
        return rings
    except SlackError as exc:  # whose channels turned external can't be told: only those read anyway
        _skipped(exc)
        internal = [c for c in state.get("internal") or [] if c in rotation]
    read, seen = state.setdefault("channel_read", {}), state["seen"]
    spare = CALLS_A_MINUTE - PASS_SPARE - int(state.get("pass_reads") or 0)  # so the next pass never waits for a call of this turn's
    half = (client.age() + until) / 2  # of the time left: however slow Slack is, the threads found before are read too
    hot = {c for c in internal if any(e["whose"] == "me" and active(e) for e in _followed(state, c).values())}
    for conversation in sorted((c for c in internal if c not in rotation),
                               key=lambda c: float(read.get(c) or 0) + (HOT_WITHIN if c in hot else COLD_WITHIN)):
        if spare <= 0 or client.room("conversations.history") <= 0 or client.age() > half:
            break
        spare -= 1
        try:
            page = client.call("conversations.history", channel=conversation, limit=PAGE)
        except RateLimited as exc:
            read[conversation] = now  # its turn is over, so one that always hangs never keeps the others waiting
            if _stopped(client, state, exc, now):
                break  # only this step: the threads known are read yet
            return rings
        except SlackError as exc:
            _skipped(exc)
            read[conversation] = now
            continue
        messages = [m for m in page.get("messages") or [] if isinstance(m, dict)]
        try:
            _find(state, conversation, messages, seen[conversation], me, now)
        except Exception as exc:
            _broke(exc)
            continue
        seen[conversation] = max([seen[conversation], *(str(m.get(k) or 0) for m in messages for k in ("ts", "latest_reply"))], key=float)
    due = []
    for conversation in internal:
        for thread, entry in _followed(state, conversation).items():
            if entry["whose"] == "me" and (active(entry) or now - entry["read"] >= QUIET_AFTER) and entry["read"] < float(state["polled"]):
                within = ACTIVE_WITHIN if active(entry) else QUIET_WITHIN
                paged = entry.get("paged")
                if conversation in rotation and paged and paged == read.get(conversation) and now - paged < ACTIVE_WITHIN:
                    within = now  # its channel's next turn shows whether it moved, the pass after this at the latest: after all others
                due.append((max(entry["read"], entry.get("tried") or 0) + within, conversation, thread))
            elif entry["whose"] == "?":
                due.append(((entry.get("tried") or 0) + ACTIVE_WITHIN if _moved(entry) else now + QUIET_WITHIN, conversation, thread))
    posted = {}
    found, stopped = _read_due(client, state, [(c, t) for _, c, t in sorted(due)], me, now, allow_bots, claude_user, posted)
    if stopped:
        _stopped(client, state, stopped, now)
    for conversation in [c for c in posted if c in channels]:
        state.setdefault("app_posted", {}).setdefault(conversation, []).extend(posted[conversation])
    rings += [(conversation, count, False, False, thread) for conversation, thread, count in found]
    for table in (state.get("followed") or {}).values():
        for thread in [t for t, e in table.items() if (e["read"] if e["whose"] == "me" else now) - float(e["last"]) > THREAD_LOOKBACK]:
            del table[thread]
    return rings


def _record_posts(message):
    """The human's own post in #open-prs: the PRs it links count as posted, as the old athena's #open-prs read kept them. Nothing of
    the message but a PR's key and its ts is kept."""
    keys = {f"{m.group(1)}#{m.group(2)}".lower() for m in _PR.finditer(str(message.get("text") or ""))}
    if not keys:
        return
    target = store.path("open-prs-posted.json")
    with store.locked("locks/open-prs.lock"):
        data = store.read_dict(target)
        for key in keys:
            if key not in data or (_ts(data[key]) or 0.0) < (_ts(message.get("ts")) or 0.0):  # a damaged entry is written over
                data[key] = str(message.get("ts"))
        store.write_json(target, data, indent=2)


def _stopped(client, state, exc, now) -> bool:
    """Whether it was a timeout. A call made for the human's threads alone hung, or Slack asked for a pause. Their reading stops, for this
    pass or, after a 429, as long as Slack said. The DMs go on, unless what Slack limited is the method that reads them."""
    if client.timed_out():
        from athena.caps.watch import suppress
        suppress(f"slack {exc.method} timed out reading the human's threads", "what it was for waits for the next pass")
        return True
    if str(exc).startswith("conversations.history") and exc.retry_after:
        state["rate_limited"] = exc.retry_after
    else:
        state["follow_retry_at"] = client.now() + float(exc.retry_after)
    return False


def hold_channels(state, rings, now, at_once=()) -> list:
    """A channel wakes HQ at most once in CHANNEL_HOLD, its count summed meanwhile; a DM at once, and a thread of a channel in `at_once`
    too: it is the human's own. Any other channel's thread is held on its own, as `<channel> <thread_ts>`."""
    told, waiting = state.setdefault("channel_told", {}), state.setdefault("channel_held", {})
    out = []
    for ring in rings:
        conversation, count, dm = ring[:3]
        if dm or (len(ring) > 4 and conversation in at_once):
            out.append(ring)
            continue
        key = " ".join((conversation, *ring[4:]))
        waiting[key] = int(waiting.get(key) or 0) + count
    for key in list(waiting):
        if now - float(told.get(key) or 0) >= CHANNEL_HOLD:
            conversation, *thread = key.split(" ")
            out.append((conversation, int(waiting.pop(key)), False, False, *thread))
            told[key] = now
    for key in [k for k in told if k not in waiting and now - float(told[k] or 0) >= CHANNEL_HOLD]:
        del told[key]  # a lapsed hold says nothing more than none, and thread keys would pile up
    return out


def ring_line(ring) -> str:
    """`slack-new <id> <n>`, then ` dm`, ` thread <thread_ts>` and ` active` as they apply."""
    conversation, count, dm, active = ring[:4]
    thread = f" thread {ring[4]}" if len(ring) > 4 else ""
    return f"slack-new {conversation} {count}{' dm' if dm else ''}{thread}{' active' if active else ''}"


def _file():
    return store.path("slack-rex.json")


def _broke(exc):
    """Reading one channel's or thread's answer raised what nobody expected: that one waits, and nothing else is lost. Only its type is
    logged, as its text may quote a message."""
    from athena.caps.watch import suppress
    suppress(f"slack threads: {type(exc).__name__}", "that one waits for its next turn")


def _skipped(exc):
    from athena.caps.watch import suppress
    suppress(f"slack read failed: {exc}", "this conversation waits for the next pass")


def tick(ctx, now):
    """One turn of the watch's loop: a pass over the DMs and configured channels when one is due, else the human's threads, once after
    each pass. Never both, so a DM's line goes out before any read of the threads' turn begins."""
    from athena.caps.watch import Line
    state, follow = store.read_dict(_file()), bool(config.get("slack_threads"))
    waited = int(state.get("threads_wait") or 0) if follow else 0  # passes since the threads' last turn
    due = now - float(state.get("polled") or 0) >= POLL_EVERY
    if now < float(state.get("retry_at") or 0) or not (due or waited):
        return []
    if not world.available("security"):
        return []
    token = read_token()
    if not token and not due:
        return []  # the pass says so
    if not token:
        store.write_json(_file(), {**state, "polled": now, "off": "no athena-slack keychain item, or the keychain is locked"})
        return []
    if not due or waited >= THREADS_WAIT:
        return [Line(ring_line(ring), "wake") for ring in _threads_turn(state, token, now)]
    from athena.caps.watch import suppress
    client = Client(token)
    try:
        rings = poll(client, state, config.get("slack_channels") or [], config.get("slack_allow_bots") or [],
                     config.get("slack_dm_active_minutes"), now, config.get("open_prs_channel") or None,
                     config.get("slack_claude_user") or None, follow, max(0.0, time.time() - now))
        rings = hold_channels(state, rings, now, state.get("internal") or ())
        limited = state.pop("rate_limited", None)
        if limited:
            state["retry_at"] = now + float(limited)
    except TimedOut as exc:  # before any cursor moved: the listing, or auth.test
        suppress(f"slack {exc.method} timed out after {exc.seconds:g}s: skipped this round")
        return _failed(state, str(exc), now, Line, logged=True)
    except RateLimited as exc:
        store.write_json(_file(), {**state, "polled": now, "retry_at": now + exc.retry_after})
        return []
    except SlackError as exc:
        return _failed(state, str(exc), now, Line)
    off = state.get("read_cursor_off")
    if off and state.get("read_cursor_told") != off:  # told once: the doorbell rings as before without it
        suppress(f"slack read cursor unavailable: {off}", "what the human read in Slack still rings")
        state["read_cursor_told"] = off
    lines = [Line(ring_line(ring), "quiet" if ring[3] else "wake") for ring in rings]
    if getattr(client, "timed_out", None):  # midway: what was read rings and keeps its cursors, and the poll still counts as failed
        suppress(f"slack {client.timed_out} timed out: the pass stopped there, the rest waits for the next round")
        return lines + _failed(state, f"{client.timed_out}: TimedOut", now, Line, logged=True)
    for key in ("off", "fails", "told_off", "told_fails") + (() if limited else ("retry_at",)):
        state.pop(key, None)
    state["threads_wait"] = waited + 1 if follow else 0
    if waited:
        suppress("slack threads not read since the last pass", "it left the loop no turn for them")
    store.write_json(_file(), state)
    return lines


def _threads_turn(state, token, now) -> list:
    """The threads' turn, over by the time the next pass is due where it can be. One that breaks keeps every cursor as it was, so the
    next reads the same again; it raises, and the watch logs it and tells HQ if it goes on, as of any part of it."""
    client, began = Client(token), time.time()
    until = max(THREADS_LEAST, float(state.get("polled") or 0) + POLL_EVERY - began)
    client.deadline = began + until + READ_LIMIT - THREADS_UNTIL
    state["threads_wait"] = 0
    try:
        rings = read_threads(client, state, config.get("slack_channels") or [], config.get("slack_allow_bots") or [], now,
                             config.get("open_prs_channel") or None, config.get("slack_claude_user") or None, until, max(0.0, began - now))
        rings = hold_channels(state, rings, now, state.get("internal") or ())
    except Exception:
        store.write_json(_file(), {**store.read_dict(_file()), "threads_wait": 0, "calls": state.get("calls") or {}})
        raise
    limited = state.pop("rate_limited", None)
    if limited:
        state["retry_at"] = now + float(limited)
    store.write_json(_file(), state)
    return rings


def _failed(state, error, now, Line, logged=False) -> list:
    """An outage backs off, logged and not told; the doctor check shows it. A dead token needs a person, so it is told, once, and so is
    a read still breaking off (IncompleteRead and its kin) or timing out FAILS_TOLD polls running."""
    reason = error.rsplit(": ", 1)[-1]
    fails = int(state.get("fails") or 0) + 1
    state.update(polled=now, fails=fails, retry_at=now + min(POLL_EVERY * 2 ** fails, MOST_WAIT))
    lines = []
    from athena.caps.watch import suppress
    if not logged:  # a timeout said so itself, in its one line
        suppress(f"slack read failed: {error}", f"try {fails}, retried quietly")
    if reason in TOKEN_ERRORS:
        state["off"] = f"Slack says {reason}: the token needs replacing"
        if state.get("told_off") != reason:
            state["told_off"] = reason
            lines.append(Line(f"slack doorbell off {reason}", "wake"))
    elif reason in TOLD_WHEN_LASTING and fails >= FAILS_TOLD and not state.get("told_fails"):  # once, until a read gets through;
        # an offline Mac (URLError) stays a silent backoff, as before: a dark wake has no network
        state["told_fails"] = reason
        lines.append(Line(f"watch error slack {reason}", "wake"))
    store.write_json(_file(), state)
    return lines


def checks(ctx):
    """A doorbell that is off says so, on the dash, instead of letting the human believe their DMs are watched."""
    if not world.available("security"):
        return [caps.Check("slack", True, "not run here")]
    state = store.read_dict(_file())
    if state.get("off"):
        return [caps.Check("slack", False, f"doorbell off: {state['off']}")]
    age = time.time() - float(state.get("polled") or 0)
    return [caps.Check("slack", age < 600 or not state.get("polled"), f"last read {int(age)}s ago")]


def _configure(p):
    p.add_argument("action", choices=["status"])


def _run(args):
    state = store.read_dict(_file())
    print(json.dumps({"polled": state.get("polled"), "conversations": len(state.get("seen") or {})}))
    return 0


def commands():
    return {"slack": caps.Command(SUMMARY, _configure, _run)}
