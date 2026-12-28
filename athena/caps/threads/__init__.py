"""Slack thread status: each linked thread root carries one status reaction, kept in step with its work by fixed rules (rules.py).

A link ties a Slack thread (channel and root ts) to a worker, an item, or both, in thread-links.json. Each watch loop, `tick`
computes every link's status from athena's own files (the ledger, the worker's latest report, the watch's PR snapshot, items, HQ's
review) and, on a thread of its own, swaps the root's reaction when it changed: it reads the root's reactions (reactions.get),
removes the token user's other mapped ones and adds the expected one, so exactly one mapped reaction remains. Slack is called only
when the computed status differs from the one last applied, or that one was checked more than `refresh_minutes` ago. It never posts
a message and never reads a thread's text. The token is the doorbell's (caps/slack.py), and it needs reactions:read and
reactions:write.
"""
import json
import re
import threading
import time

from athena.cli import UserError
from athena.kernel import caps, config, ledger, store, world

from athena.caps.threads import rules

SUMMARY = "keep a linked Slack thread's status reaction in step with its worker, PR and items"
DEFAULTS = {
    "emoji": {status: f"status-{status}" for status in rules.STATUSES},
    "sticky": [],
    "preview_labels": [],
    "preview_checks": [],
    "refresh_minutes": 30,
}
ERROR_WAIT = 300  # a link whose Slack call failed waits this long before the next try
STOP_WAIT = 300  # a rate limit or a dead token: no Slack call for this long
PR_TTL = 300  # a PR, or its unresolved threads, read from GitHub by this capability is reused this long
MISS_TTL = 60  # no PR yet, or a failed GitHub read, is reused this long before GitHub is asked again
_CHANNEL = re.compile(r"^[A-Z][A-Z0-9]{5,20}$")
_TS = re.compile(r"^\d{1,12}\.\d{1,6}$")
_ITEM = re.compile(r"^a\d{1,7}$")
_syncer = None
wait = False  # tests: tick waits for its sync to end
_lock = threading.Lock()


def settings() -> dict:
    """config.json's `thread_status`, over the defaults; an `emoji` map there adds to the default one and overrides it."""
    given = config.get("thread_status")
    given = given if isinstance(given, dict) else {}
    out = {**DEFAULTS, **{k: v for k, v in given.items() if k in DEFAULTS and v is not None}}
    emoji = given.get("emoji") if isinstance(given.get("emoji"), dict) else {}
    out["emoji"] = {**DEFAULTS["emoji"], **{str(k): str(v).strip(":") for k, v in emoji.items() if v}}
    out["sticky"] = [str(s) for s in out["sticky"] if str(s) in out["emoji"]] if isinstance(out["sticky"], list) else []
    return out


# ---- links


def _links_file():
    return store.path("thread-links.json")


def links() -> dict:
    """{"<channel>:<ts>": link}. A link: channel, ts, worker and/or item, sticky, and what the last sync saw and applied."""
    data = store.read_dict(_links_file()).get("links")
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def _change(key, change):
    with store.locked("locks/thread-links.lock"):
        data = store.read_dict(_links_file())
        table = data.get("links") if isinstance(data.get("links"), dict) else {}
        out = change(table, table.get(key))
        if out is None:
            table.pop(key, None)
        else:
            table[key] = out
        store.write_json(_links_file(), {**data, "links": table}, indent=1)
        return out


def parse_thread(channel, ts=None) -> tuple:
    """(channel, ts) from `<channel> <ts>` or `<channel>:<ts>`, checked."""
    if ts is None:
        channel, _, ts = str(channel).partition(":")
    channel, ts = str(channel).strip(), str(ts).strip()
    if not _CHANNEL.match(channel):
        raise UserError(f"{channel!r} is not a Slack channel id (C..., G... or D..., as in the thread's link)")
    if not _TS.match(ts):
        raise UserError(f"{ts!r} is not a Slack message ts (digits, a dot, digits, as 1700000000.000100)")
    return channel, ts


def _target(text) -> tuple:
    """("worker"|"item", name) for `<worker|item>`, or `worker:<name>` / `item:<id>` when a name is both."""
    kind, _, name = str(text).partition(":")
    if name and kind in ("worker", "item"):
        return kind, name
    name = str(text)
    is_item = False
    if _ITEM.match(name):
        items = caps.get("items")
        if items:
            try:
                items.find(items.load(), name)
                is_item = True
            except UserError:
                pass
    is_worker = ledger.get(name) is not None
    if is_item and is_worker:
        raise UserError(f"{name} is both an item and a worker: say item:{name} or worker:{name}")
    if is_item:
        return "item", name
    if is_worker:
        return "worker", name
    raise UserError(f"no worker or item named {name}")


def link(target, channel, ts, sticky=None) -> dict:
    """Ties the thread to a worker or an item; a thread already linked keeps its other side. `sticky` "" clears it. A thread needs
    a worker or an item."""
    channel, ts = parse_thread(channel, ts)
    kind, name = _target(target) if target else (None, None)
    if sticky and sticky not in settings()["sticky"]:
        raise UserError(f"{sticky!r} is not a sticky status in config thread_status.sticky ({', '.join(settings()['sticky']) or 'none'})")

    def change(table, was):
        if kind:  # a worker or an item has one thread: linking it again moves it, and a link left with neither side goes
            for other in [k for k, found in table.items() if k != f"{channel}:{ts}" and found.get(kind) == name]:
                table[other].pop(kind, None)
                if not (table[other].get("worker") or table[other].get("item")):
                    del table[other]
        out = dict(was or {}, channel=channel, ts=ts, linked=(was or {}).get("linked") or time.time())
        if kind:
            out[kind] = name
        if sticky is not None:
            out["sticky"] = sticky or None
        if not (out.get("worker") or out.get("item")):
            raise UserError("link a thread to a worker or an item")
        return out
    return _change(f"{channel}:{ts}", change)


def unlink(channel, ts) -> bool:
    channel, ts = parse_thread(channel, ts)
    gone = []
    _change(f"{channel}:{ts}", lambda table, was: gone.append(was) or None)
    return bool(gone[0])


def _record(key, **fields):
    """What a sync saw and did, on a link that is still there."""
    def change(table, was):
        return None if was is None else {**was, **fields}
    if key in links():
        _change(key, change)


# ---- facts


def _cache():
    return store.path("run", "thread-status.json")


def _cached(cache, table, key, now, read):
    """`read()` at most once in PR_TTL for this key, or once in MISS_TTL when it found nothing (no PR yet, or a failed read)."""
    found = (cache.setdefault(table, {}).get(key) or {})
    if found and now - float(found.get("at") or 0) < (PR_TTL if found.get("value") is not None else MISS_TTL):
        return found.get("value")
    value = read()
    cache[table][key] = {"at": now, "value": value}
    return value


def _item_facts(item) -> dict:
    return {"resolved": bool(item.get("resolved")), "kind": item.get("kind"), "next": item.get("next"),
            "waiting": item.get("waiting") or None}


def _worker_facts(name) -> dict:
    record = ledger.get(name)
    if not record:
        return None
    hook = store.read_dict(store.path("workers", f"{name}.json"))
    hooks = caps.get("hooks")
    report = hooks.last_filed(name)[0] if hooks else hook.get("last_report")
    return {"state": record.get("state"), "phase": ledger.phase(record), "activity": hook.get("state"),
            "report": report if isinstance(report, dict) else None}


def _pr_of_item(prs, key, cache, now):
    slug, _, number = str(key or "").partition("#")
    if not (slug and number.isdigit()):
        return None

    def read():
        try:
            found = json.loads(prs.gh("pr", "view", number, "--repo", slug, "--json", prs.FIELDS) or "null")
        except (prs.GhError, ValueError, world.Off):
            return None
        return {**prs.reduce(found), "slug": slug} if isinstance(found, dict) else None
    return _cached(cache, "prs", f"{slug}#{number}".lower(), now, read)


def _pr_of_worker(prs, name, record, watched, cache, now):
    """The watch's own snapshot of a live worker's PR, else one read from GitHub (a retired worker's, or before the watch has one)."""
    seen = ((watched.get(name) or {}).get("pr")) if isinstance(watched.get(name), dict) else None
    if isinstance(seen, dict) and seen.get("branch") in (None, record.get("branch")):
        return seen
    if not (record.get("repo") and record.get("branch")):
        return None
    return _cached(cache, "prs", f"{name}@{record['branch']}", now, lambda: prs.summary(record["repo"], record["branch"]))


def _threads(prs, pr, cache, now):
    """How many unresolved, not outdated review threads the PR has at its head, or None when GitHub can't say."""
    if not (pr.get("slug") and pr.get("number")):
        return None

    def read():
        try:
            return len([t for t in prs.threads(pr["slug"], int(pr["number"])) if not t.get("outdated")])
        except (prs.GhError, ValueError, KeyError, TypeError, world.Off):
            return None
    return _cached(cache, "threads", f"{pr['slug']}#{pr['number']}@{pr.get('head')}".lower(), now, read)


def facts(entry, cache=None, now=None, watched=None) -> dict:
    """What the rules read for one link, from files; GitHub only for what the watch's snapshot lacks, each read kept PR_TTL."""
    now = time.time() if now is None else now
    cache = {} if cache is None else cache
    watched = (store.read_dict(store.path("watch.json")).get("workers") or {}) if watched is None else watched
    items = caps.get("items")
    data = items.load() if items else {"items": []}
    item = next((i for i in data["items"] if i.get("id") == entry.get("item")), None) if entry.get("item") else None
    name = entry.get("worker")
    if not name and item:
        name = next((w for w in reversed(item.get("workers") or []) if ledger.get(w)), None)
    linked = [i for i in data["items"] if not i.get("resolved") and (
        (item and i.get("id") == item.get("id")) or (name and name in (i.get("workers") or [])))]
    out = {"item": _item_facts(item) if item else None, "open_items": [_item_facts(i) for i in linked],
           "worker": _worker_facts(name) if name else None}
    record = ledger.get(name) if name else None
    prs = caps.get("prs")
    pr = None
    if prs and record:
        out["review"] = record.get("review") if isinstance(record.get("review"), dict) else None
        pr = _pr_of_worker(prs, name, record, watched, cache, now)
    if prs and not pr and item and item.get("pr"):
        pr = _pr_of_item(prs, item["pr"], cache, now)
    if pr:
        pr = dict(pr)
        cfg = settings()
        if pr.get("state") == "OPEN" and not pr.get("draft"):
            pr["threads"] = _threads(prs, pr, cache, now)
        if pr.get("checks") == "none" and pr.get("slug"):
            pr["no_ci"] = prs.has_ci(pr["slug"]) is False
        pr["preview_building"] = bool(set(pr.get("labels") or []) & set(cfg["preview_labels"])
                                      or set(pr.get("pending_checks") or []) & set(cfg["preview_checks"]))
        repo = (record or {}).get("repo") or ""
        out["human_merge"] = bool((repo and config.listed("human_merge_repos", repo))
                                  or (pr.get("slug") and config.listed("human_merge_repos", pr["slug"])))
        out["pr"] = pr
    return out


# ---- sync


class Stop(Exception):
    """A rate limit or a dead token: the rest waits for a later pass."""


def _mine(client, entry, me) -> list:
    """The mapped-or-not reactions on the root that the token's user put there, by name."""
    data = client.call("reactions.get", channel=entry["channel"], timestamp=entry["ts"], full="true")
    message = data.get("message") if isinstance(data.get("message"), dict) else {}
    return [r.get("name") for r in message.get("reactions") or [] if isinstance(r, dict) and me in (r.get("users") or [])]


def _sticky(entry, mine, cfg):
    """The link's sticky status after what the root shows: one the human removed by hand while it showed goes; a sticky status's
    emoji on the root, put there by hand, is remembered."""
    sticky = entry.get("sticky")
    emoji = cfg["emoji"]
    if sticky and entry.get("applied") == sticky and emoji.get(sticky) not in mine:
        return None
    if not sticky:
        found = [rules.status_of(name, emoji) for name in mine]
        sticky = next((s for s in found if s in cfg["sticky"]), None)
    return sticky


def due(entry, status, cfg, now) -> bool:
    """Whether a link needs Slack this pass: its status changed, or the last check went stale. After a failed call it waits
    ERROR_WAIT, so a missing scope or a deleted message never calls Slack every loop."""
    checked = float(entry.get("checked") or 0)
    if entry.get("error") and now - checked < ERROR_WAIT:
        return False
    if status is None and not entry.get("sticky"):
        return False
    return status != entry.get("applied") or now - checked >= float(cfg["refresh_minutes"]) * 60


def sync_one(key, entry, found, client, me, cfg, now, dry=False) -> dict:
    """One link whose facts are `found`: {key, status, was, add, remove, read, error, sticky}. With no client, the plan is made from
    the reactions the last sync saw. Writes to Slack only with a client and without `dry`."""
    from athena.caps import slack
    out = {"key": key, "status": rules.expected(found, entry.get("sticky")), "was": entry.get("applied"), "add": [], "remove": [],
           "read": False, "error": None, "sticky": entry.get("sticky")}
    if client is None:
        mine = list(entry.get("mine") or [])
    else:
        try:
            mine = _mine(client, entry, me)
            out["read"] = True
        except slack.RateLimited as exc:
            raise Stop(str(exc))
        except slack.SlackError as exc:
            if str(exc).rsplit(": ", 1)[-1] in slack.TOKEN_ERRORS:
                raise Stop(str(exc))
            out["error"] = str(exc)
            if not dry:
                _record(key, checked=now, error=out["error"])
            return out
    sticky = _sticky(entry, mine, cfg)
    status = rules.expected(found, sticky)
    out.update(status=status, sticky=sticky)
    out["add"], out["remove"] = rules.plan(mine, status, cfg["emoji"])
    if dry or client is None:
        return out
    for name in out["add"]:
        _write(client, slack, "reactions.add", entry, name, "already_reacted", out)
    for name in out["remove"]:
        _write(client, slack, "reactions.remove", entry, name, "no_reaction", out)
    shown = [n for n in mine if n not in out["remove"]] + [n for n in out["add"] if n not in mine]
    _record(key, sticky=sticky, mine=shown, checked=now, error=out["error"],
            **({} if out["error"] else {"applied": status}))
    return out


def _write(client, slack, method, entry, name, fine, out):
    try:
        client.post(method, channel=entry["channel"], timestamp=entry["ts"], name=name)
    except slack.RateLimited as exc:
        raise Stop(str(exc))
    except slack.SlackError as exc:
        reason = str(exc).rsplit(": ", 1)[-1]
        if reason in slack.TOKEN_ERRORS:
            raise Stop(str(exc))
        if reason != fine:
            out["error"] = out["error"] or str(exc)


def _client():
    """(client, the token user's id) or (None, None) when Slack can't be reached from here."""
    from athena.caps import slack
    if not world.available("security"):
        return None, None
    token = slack.read_token()
    if not token:
        return None, None
    client = slack.Client(token)
    me = store.read_dict(store.path("slack-rex.json")).get("me")
    if not me:
        try:
            me = client.call("auth.test").get("user_id")
        except slack.SlackError:
            return None, None
    return client, me


def sync(dry=False, force=False, client=None, me=None, now=None, connect=None) -> list:
    """Every link, once: what each computed and planned (and, without `dry`, applied). Slack is reached (`connect`, the Keychain
    and auth.test) only when some link is due, or with `force`; a rate limit or a dead token stops the pass for STOP_WAIT."""
    now = time.time() if now is None else now
    table = links()
    if not table:
        return []
    cfg = settings()
    state = store.read_dict(_cache())
    watched = store.read_dict(store.path("watch.json")).get("workers") or {}
    found = {key: facts(entry, state, now, watched) for key, entry in table.items()}
    todo = {key for key, entry in table.items() if force or due(entry, rules.expected(found[key], entry.get("sticky")), cfg, now)}
    held = not dry and now < float(state.get("retry_at") or 0)
    if todo and client is None and not held:
        client, me = (connect or _client)()
    out = []
    try:
        for key, entry in sorted(table.items()):
            if key not in todo:
                status = rules.expected(found[key], entry.get("sticky"))
                out.append({"key": key, "status": status, "was": entry.get("applied"), "add": [], "remove": [], "read": False,
                            "error": None, "sticky": entry.get("sticky")})
                continue
            out.append(sync_one(key, entry, found[key], None if held else client, me, cfg, now, dry=dry))
    except Stop as exc:
        state["retry_at"] = now + STOP_WAIT
        state["stopped"] = str(exc)
    else:
        if not held:
            state.pop("stopped", None)
    store.write_json(_cache(), state)
    return out


def _sync_quietly():
    from athena.caps.watch import suppress
    try:
        for row in sync():
            if row["error"]:
                suppress(f"thread status {row['key']}: {row['error']}", "tried again next pass")
    except Exception as exc:  # a background pass must never take the watch down
        suppress("thread status sync failed", f"{type(exc).__name__}: {exc}")


def tick(ctx, now):
    """Each watch loop: a sync on a thread of its own when none is running, so Slack and GitHub never hold up the loop."""
    global _syncer
    if not links():
        return []
    with _lock:
        if _syncer is None or not _syncer.is_alive():
            _syncer = threading.Thread(target=_sync_quietly, name="thread-status", daemon=True)
            _syncer.start()
            if wait:
                _syncer.join(120)
    return []


# ---- the command


def _line(row, entry) -> str:
    who = " ".join(f"{k} {entry[k]}" for k in ("worker", "item") if entry.get(k))
    status = row["status"] or "none"
    sticky = f" (sticky {row['sticky']})" if row.get("sticky") else ""
    swaps = " ".join([f"+{n}" for n in row["add"]] + [f"-{n}" for n in row["remove"]])
    was = f" was {row['was']}" if row.get("was") and row["was"] != row["status"] else ""
    error = f" error: {row['error']}" if row.get("error") else ""
    return f"{row['key']}  {who}  {status}{sticky}{was}  {swaps or 'no change'}{error}"


def _configure(p):
    sub = p.add_subparsers(dest="action", required=True)
    a = sub.add_parser("link", help="tie a Slack thread to a worker or an item")
    a.add_argument("target", help="a worker's name or an item's id (worker:<name> or item:<id> when it is both)")
    a.add_argument("channel")
    a.add_argument("ts", help="the thread root's ts")
    a.add_argument("--sticky", help="a sticky status from config thread_status.sticky; \"\" clears it")
    u = sub.add_parser("unlink", help="forget a thread's link; its reactions stay as they are")
    u.add_argument("channel")
    u.add_argument("ts")
    sub.add_parser("list", help="each link with its computed status")
    s = sub.add_parser("sync", help="swap each root's status reaction where it changed")
    s.add_argument("--dry-run", action="store_true", help="print the computed status and planned swaps; write nothing to Slack")
    s.add_argument("--force", action="store_true", help="read every root, however fresh its last check")


def _run(args):
    if args.action == "link":
        entry = link(args.target, args.channel, args.ts, args.sticky)
        status = rules.expected(facts(entry), entry.get("sticky"))
        print(f"{entry['channel']}:{entry['ts']} linked: " + " ".join(f"{k} {entry[k]}" for k in ("worker", "item") if entry.get(k))
              + f", status {status or 'none'}")
        return 0
    if args.action == "unlink":
        print("unlinked" if unlink(args.channel, args.ts) else "no such link")
        return 0
    table = links()
    if args.action == "list":
        cache = store.read_dict(_cache())
        for key, entry in sorted(table.items()):
            status = rules.expected(facts(entry, cache), entry.get("sticky"))
            who = " ".join(f"{k} {entry[k]}" for k in ("worker", "item") if entry.get(k))
            sticky = f" (sticky {entry['sticky']})" if entry.get("sticky") else ""
            print(f"{key}  {who}  {status or 'none'}{sticky}  shown {entry.get('applied') or 'unknown'}")
        if not table:
            print("no linked threads: athena thread link <worker|item> <channel> <ts>")
        return 0
    if not table:
        print("no linked threads")
        return 0
    client, me = _client()
    if client is None and not args.dry_run:
        raise UserError("Slack can't be reached from here: no athena-slack Keychain item, the Keychain is locked, or the token "
                        "is refused; --dry-run plans from the reactions the last sync saw")
    rows = sync(dry=args.dry_run, force=args.force or args.dry_run, client=client, me=me, connect=lambda: (None, None))
    for row in rows:
        print(("dry run: " if args.dry_run else "") + _line(row, table.get(row["key"]) or {}))
    return 1 if any(row["error"] for row in rows) else 0


def commands():
    return {"thread": caps.Command(SUMMARY, _configure, _run)}
