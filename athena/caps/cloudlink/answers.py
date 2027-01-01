"""What a linked worker asks of this Mac, answered here. A request is an entry in its outbox (agent.py), and its answer goes back to the
command that waits for it on the runner.

GitHub's sign-in is on this side, and the worker's Claude is root on its machine, so the limits are held here, whatever is asked: threads of
the worker's own PR alone, and only one that a bot started is resolved. A file is taken by its size and hash, kept under its own name's safe
characters, and never run. An `hq-ask` is answered by nobody here: HQ gets it as a message, and replies with `athena send`."""
import base64
import hashlib
import json
import re
import time

from athena.cli import UserError
from athena.caps._cloudlive import plain
from athena.caps.cloudlink import agent, bundle
from athena.kernel import caps, gitops

KINDS = ("threads", "review-thread", "file")
GIVE_TIMEOUT = 180
ABANDONED = 900  # seconds after which a request that was taken and not answered was cut off: none takes so long
REPLY = ("mutation($id:ID!,$body:String!){addPullRequestReviewThreadReply(input:{pullRequestReviewThreadId:$id,body:$body}){comment{url}}}")
RESOLVE = "mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{isResolved}}}"


class Refused(UserError):
    pass


def _threads_of(worker) -> tuple:
    """(the capability, the worker's own PR, its unresolved threads)."""
    prs = caps.get("prs")
    if not prs:
        raise Refused("athena's PR capability is off")
    pr = prs.summary(worker.get("repo"), worker.get("branch"))
    if not pr:
        raise Refused(f"no PR was found for {worker.get('branch')}, or GitHub cannot say")
    return prs, pr, prs.threads(pr["slug"], int(pr["number"]))


def threads(link, entry) -> str:
    return json.dumps(_threads_of(link.worker)[2], indent=1)


def review_thread(link, entry) -> str:
    action, ident, body = entry.get("action"), str(entry.get("thread") or ""), str(entry.get("body") or "")
    prs, pr, rows = _threads_of(link.worker)
    row = next((row for row in rows if row["id"] == ident), None)
    if not row:
        raise Refused(f"{ident} is no unresolved thread of your PR #{pr['number']}")
    if action == "reply":
        if not body.strip():
            raise Refused("the reply is empty")
        made = json.loads(prs.gh("api", "graphql", "-f", f"query={REPLY}", "-f", f"id={ident}", "-f", f"body={body}"))
        return made["data"]["addPullRequestReviewThreadReply"]["comment"]["url"]
    if action == "resolve":
        if not row["bot"]:
            raise Refused(f"{row['author']} started that thread: a person's is theirs to resolve")
        prs.gh("api", "graphql", "-f", f"query={RESOLVE}", "-f", f"id={ident}")
        return "resolved"
    raise Refused(f"no such action: {plain(action)[:40]}")


def file(link, entry) -> str:
    from athena.caps import cloudlink
    size, path = int(entry.get("size") or 0), str(entry.get("path") or "")
    if not 0 <= size <= agent.SENDABLE:
        raise Refused(f"a file may be {agent.SENDABLE >> 20} MB at most")
    code, said = cloudlink.run_on(link.worker, ["python3", cloudlink.AGENT, "give", path], timeout=GIVE_TIMEOUT)
    if code != 0:
        raise Refused(f"it could not be read: {plain(said).strip()[-160:]}")
    data = base64.b64decode(said)
    if len(data) != size or hashlib.sha256(data).hexdigest() != entry.get("sha256"):
        raise Refused("it changed while it was sent: send it again")
    name = re.sub(r"[^\w.-]+", "-", str(entry.get("name") or "")).lstrip(".-")[-100:] or "file"
    target = bundle.kept_folder(link.name) / f"{entry['seq']}-{name}"
    target.write_bytes(data)
    target.chmod(0o600)
    note = " ".join(plain(entry.get("note")).split())
    link.to_hq(f"cloud worker {link.name} sent a file: {target}" + (f" ({note[:300]})" if note else ""))
    return f"HQ has {name}"


def answer(link, entry):
    """One request carried out, and its answer sent, whatever became of it: the worker's command waits for it."""
    prs = caps.get("prs")
    expected = (UserError, gitops.GitError, OSError, ValueError, KeyError, TypeError) + ((prs.GhError,) if prs else ())
    try:
        ok, text = True, {"threads": threads, "review-thread": review_thread, "file": file}[entry["kind"]](link, entry)
    except expected as exc:
        ok, text = False, str(exc) or type(exc).__name__
    with link._state() as state:
        state.setdefault("taken", {}).pop(str(entry["seq"]), None)
        state.setdefault("answers", []).append({"seq": entry["seq"], "ok": ok, "text": text, "runner": state.get("runner")})
    give(link)


def take(link, entry):
    """A request is on record while it is carried out: should this process end meanwhile, its worker hears that, and doesn't wait for ever."""
    with link._state() as state:
        state.setdefault("taken", {})[str(entry["seq"])] = time.time()


def give(link, now=None):
    """Every answer the runner hasn't got, sent: one that didn't get there goes with the link's next look. Kept until it did, as what was
    asked for may be done already."""
    now = time.time() if now is None else now
    with link._state() as state:
        for seq, at in list((state.get("taken") or {}).items()):
            if now - at > ABANDONED:
                del state["taken"][seq]
                state.setdefault("answers", []).append({"seq": int(seq), "ok": False, "runner": state.get("runner"), "text":
                                                        "your chief of staff's Mac stopped while it did this: look whether it was done, and ask again if not"})
        waiting_ones = list(state.get("answers") or [])
    for one in waiting_ones:
        code, _ = link.remote(["answer"], input=json.dumps({key: one[key] for key in ("seq", "ok", "text")}))
        if code == 255:  # no connection: none of the rest would get there either
            return
        if code != 0:
            continue
        with link._state() as state:
            state["answers"] = [other for other in state.get("answers") or [] if (other["seq"], other["runner"]) != (one["seq"], one["runner"])]


def items_of(entry) -> list:
    return [{key: plain(item.get(key)).strip() for key in ("tool", "goal", "outcome", "text")} for item in entry.get("items") or [] if isinstance(item, dict)]


def ask(link, entry):
    """A worker's `hq-ask`: on record, and to HQ as one message whatever number of items it holds."""
    items = items_of(entry)
    with link._state() as state:
        state.setdefault("asks", {})[str(entry["seq"])] = {"items": items, "ts": time.time(), "answered": None}
    many, lines = len(items) > 1, []
    for at, item in enumerate(items, 1):
        lines += [f"{f'{at}. ' if many else ''}[{item['tool']}] goal: {item['goal']}", f"   outcome: {item['outcome']}"] + (
            [f"   context: {item['text']}"] if item["text"] else [])
    link.to_hq(f"hq-ask #{entry['seq']} from cloud worker {link.name} ({', '.join(dict.fromkeys(item['tool'] for item in items))}): it can't run "
               f"{'these' if many else 'this'} on its machine, so run {'them' if many else 'it'} here, read-only, and answer in one reply: "
               f"athena send {link.name} \"hq-ask #{entry['seq']}: <{'the results' if many else 'the result'}>\"\n" + "\n".join(lines))


def note_answer(state, text):
    """A message to the worker that names a request answers it."""
    for seq in re.findall(r"hq-ask #(\d+)", text):
        found = (state.get("asks") or {}).get(seq)
        if found and not found.get("answered"):
            found["answered"] = time.time()


def waiting(state) -> list:
    """The requests HQ has not answered, a line each."""
    return [f"hq-ask #{seq}, since {time.strftime('%H:%M', time.localtime(found['ts']))}: " + "; ".join(
        f"[{item['tool']}] {item['goal']}"[:100] for item in found["items"]) for seq, found in (state.get("asks") or {}).items() if not found.get("answered")]
