"""Talk to a worker's terminal, refusing when it cannot take input or someone is typing there."""
from athena.cli import UserError
from athena.kernel import agents, caps, ledger
from athena.kernel.backend import BackendError

SUMMARY = "type a message or slash command into a worker, safely"


def _cloud():
    return caps.get("cloud")


def _linked(worker):
    """The link capability, for a cloud worker whose terminal is reachable over it; else None."""
    link = caps.get("cloudlink")
    return link if link and link.linked(worker) else None


def record_of(name, action=None) -> dict:
    """A live worker on this backend. A cloud worker passes only where `action` is None (a message); else it is refused, saying so."""
    worker = ledger.get(name)
    if not worker or worker.get("state") != "live":
        raise UserError(f"no live worker named {name}")
    if worker.get("cloud"):
        if action and _cloud() and not _linked(worker):  # a linked one has a terminal, on its runner
            raise _cloud().refused(action, name)
        return {**worker, "name": name}
    if not ledger.managed(worker):
        raise UserError(f"{name} is not on this backend; it belongs to the old athena")
    return {**worker, "name": name}


def _configure(p):
    p.add_argument("name", help="a worker, or --all: every live worker")
    p.add_argument("text", nargs="?")
    p.add_argument("--all", action="store_true", help="the name is then the text: a new rule, to everyone at once")
    p.add_argument("--no-submit", action="store_true", help="type it without pressing Enter")
    p.add_argument("--wait-box", type=float, default=0.0, help="seconds to wait for the input box to empty")


def broadcast(backend, text) -> dict:
    """One outcome per worker. Each is typed with the same care as a send, so someone's typing or a blocked worker refuses for itself."""
    out = {}
    for worker in ledger.live():
        if worker.get("cloud") and _cloud():
            try:
                out[worker["name"]] = _cloud().send(worker, text)
            except _cloud().CloudError as exc:
                out[worker["name"]] = f"not sent: {exc}"
            continue
        if not ledger.managed(worker):
            out[worker["name"]] = "on the old athena: not reached"
            continue
        try:
            agents.send(backend, {**worker}, text)
            out[worker["name"]] = "sent"
        except agents.Refused as exc:
            out[worker["name"]] = f"refused: {exc}"
        except BackendError as exc:
            out[worker["name"]] = f"may not have arrived: {exc}"
    return out


def all_sent(outcomes) -> bool:
    """Whether every worker got it: "sent", or "sent" with how (a linked cloud worker's message can go more than one way)."""
    return all(str(outcome) == "sent" or str(outcome).startswith("sent ") for outcome in outcomes.values())


def _run(args):
    if args.all:
        outcomes = broadcast(caps.CTX.backend, args.text or args.name)
        for name, outcome in sorted(outcomes.items()):
            print(f"{name:<16} {outcome}")
        return 0 if all_sent(outcomes) else 3
    if args.text is None:
        raise UserError("athena send <worker> <text>, or send --all <text>")
    record = record_of(args.name)
    if record.get("cloud"):
        return _send_cloud(record, args.text, args.no_submit)
    try:
        agents.send(caps.CTX.backend, record, args.text, submit=not args.no_submit,
                    wait_box=args.wait_box)
    except agents.Refused as exc:
        print(f"refused: {exc}")
        return 3
    print("sent")
    return 0


def _send_cloud(record, text, no_submit=False):
    """Through Claude Code's own follow-up for cloud sessions. There is no input box to type into and leave unsent."""
    cloud = _cloud()
    if not cloud:
        raise UserError(f"{record['name']} is a cloud worker and the cloud capability is off, so it can't be reached")
    if no_submit:
        raise UserError(f"{record['name']} is a cloud worker: a message to it is sent whole, so --no-submit can't apply")
    print(cloud.send(record, text))
    return 0


def _keys_cfg(p):
    p.add_argument("name")
    p.add_argument("keys", nargs="+", help="key names: enter, esc, down, ctrl+u ...")


def _keys(args):
    record = record_of(args.name, "athena keys")
    if _linked(record):
        _linked(record).press(record, args.keys)
        return 0
    caps.CTX.backend.press(agents.place_of(record), *args.keys)
    return 0


def _screen_cfg(p):
    p.add_argument("name")


def _screen(args):
    record = record_of(args.name, "athena screen")
    if _linked(record):
        print(_linked(record).screen(record), end="")
        return 0
    print(caps.CTX.backend.screen(agents.place_of(record)), end="")
    return 0


def _nudge_cfg(p):
    p.add_argument("name")
    p.add_argument("text", nargs="+")


def _nudge(args):
    """The old athena's `nudge`: its words joined, refused while the worker's goal waits, and a bare slash command gets one more Enter,
    as the first only picks the command menu's suggestion."""
    import re
    import time
    record = record_of(args.name)
    if record.get("goal_pending"):
        raise UserError(f"{args.name} has not received its goal yet and may be at a startup prompt; the human answers that in its "
                        f"Rex session, then: athena resume {args.name}")
    text = " ".join(args.text)
    if record.get("cloud"):
        link = _linked(record)
        if text.startswith("/") and not link:
            raise UserError(f"{args.name} is a cloud worker: a slash command can't be typed into its session from here")
        if not link:
            return _send_cloud(record, text)
        said = _cloud().send(record, text)
        print(said)
        if said == "sent" and re.fullmatch(r"/\S+", text):  # in its terminal now: as below, the first Enter only picks the
            time.sleep(0.5)                                  # command menu's suggestion. One that is queued gets none yet
            link.press(record, ["enter"])
        return 0
    try:
        agents.send(caps.CTX.backend, record, text)
    except agents.Refused as exc:
        print(f"refused: {exc}")
        return 3
    if re.fullmatch(r"/\S+", text) and agents.agent_of(record) == "claude":  # a Pi's goes through its inbox: no menu, no key
        time.sleep(0.5)
        caps.CTX.backend.press(agents.place_of(record), "enter")
    print("sent")
    return 0


def commands():
    return {"send": caps.Command(SUMMARY, _configure, _run),
            "nudge": caps.Command("type a prompt or slash command into a worker (SendMessage for messages)", _nudge_cfg, _nudge),
            "keys": caps.Command("press keys in a worker's terminal", _keys_cfg, _keys),
            "screen": caps.Command("print what a worker's terminal shows now", _screen_cfg, _screen)}
