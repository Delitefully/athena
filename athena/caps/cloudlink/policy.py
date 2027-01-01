"""athena's rules merged into a tailnet's policy file, as text: the file is the owner's, in HuJSON (JSON with comments and trailing
commas), so every edit is an insertion or one replaced word, and all else in it stays byte for byte.

What the link needs: the tags of both ends, TCP port 22 from athena to a runner, SSH there as root, a test that fails a save under which
a runner can reach anything named in it, and no rule whose source covers the runners."""
import ipaddress
import json
import re

from athena.cli import UserError

RUNNER, HQ, MEMBER = "tag:athena-cloud", "tag:athena-hq", "autogroup:member"
TAILNET = [ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48")]  # the addresses Tailscale gives its nodes
FEW = 256  # a range of no more of them than this is taken to name machines of the owner's: a runner gets any address of all
GRANT = {"src": [HQ], "dst": [RUNNER], "ip": ["tcp:22"]}
SSH = {"action": "accept", "src": [HQ], "dst": [RUNNER], "users": ["root"]}
CONDITIONS = ("srcposture", "via")  # a grant with one of these holds only sometimes
_SPACE = re.compile(r"(?:\s+|//[^\n]*|/\*.*?\*/)*", re.S)
_WORD = re.compile(r"[-+0-9.eE]+|true|false|null")
_STRING = re.compile(r'"(?:[^"\\\n]|\\.)*"')
_COMMENT_AFTER = re.compile(r"[ \t]*(?://[^\n]*|/\*[^\n]*?\*/[ \t]*(?=\n))?")


class PolicyError(UserError):
    pass


class _Node:
    """A value and where it is written. `value` is a dict of name to node, a list of nodes, or the plain value."""

    def __init__(self, start, end, value):
        self.start, self.end, self.value = start, end, value

    def plain(self):
        if isinstance(self.value, dict):
            return {key: node.plain() for key, node in self.value.items()}
        return [node.plain() for node in self.value] if isinstance(self.value, list) else self.value

    def get(self, name):
        """A member by name; Tailscale takes a name in any case."""
        found = [node for key, node in self.value.items() if key.lower() == name.lower()] if isinstance(self.value, dict) else []
        return found[0] if found else None


def _read(text):
    def fail(at, why):
        raise PolicyError(f"the tailnet's policy can't be read at line {text.count(chr(10), 0, at) + 1}: {why}")

    def skip(at):
        return _SPACE.match(text, at).end()

    def string(at):
        found = _STRING.match(text, at)
        if not found:
            fail(at, "a name or a text in double quotes was expected")
        try:
            return _Node(at, found.end(), json.loads(found.group()))
        except ValueError as exc:
            fail(at, str(exc))

    def value(at):
        at = skip(at)
        if text[at:at + 1] == '"':
            return string(at)
        if text[at:at + 1] in ("{", "["):
            return held(at, {"{": "}", "[": "]"}[text[at]])
        found = _WORD.match(text, at)
        if not found:
            fail(at, "a value was expected")
        try:
            return _Node(at, found.end(), json.loads(found.group()))
        except ValueError as exc:
            fail(at, str(exc))

    def held(start, close):
        out, at = {} if close == "}" else [], skip(start + 1)
        while text[at:at + 1] != close:
            if close == "}":
                name = string(at)
                at = skip(name.end)
                if text[at:at + 1] != ":":
                    fail(at, "a colon was expected")
                node = out[name.value] = value(at + 1)
            else:
                node = value(at)
                out.append(node)
            at = skip(node.end)
            if text[at:at + 1] == ",":
                at = skip(at + 1)
            elif text[at:at + 1] != close:
                fail(at, f"a comma or {close} was expected")
        return _Node(start, at + 1, out)

    root = value(0)
    if skip(root.end) != len(text):
        fail(root.end, "something follows the policy")
    return root


def parse(text) -> dict:
    """The policy as plain data."""
    return _read(text).plain()


def _words(value) -> list:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _lower(rule) -> dict:
    return {key.lower(): value for key, value in rule.items()} if isinstance(rule, dict) else {}


def _port_open(rule) -> bool:
    """Whether a grant or an access rule lets athena reach a runner's port 22, always."""
    rule = _lower(rule)
    if HQ not in _words(rule.get("src") or rule.get("users")) or any(rule.get(key) for key in CONDITIONS):
        return False
    if "ip" in rule:
        return bool({RUNNER, "*"} & set(_words(rule.get("dst")))) and bool({"*", "22", "tcp:22", "tcp:*"} & set(_words(rule["ip"])))
    return rule.get("action") == "accept" and rule.get("proto") in (None, "", "tcp") and bool(
        {f"{who}:{port}" for who in (RUNNER, "*") for port in ("22", "*")} & set(_words(rule.get("dst") or rule.get("ports"))))


def _ssh_open(rule) -> bool:
    rule = _lower(rule)
    return (rule.get("action") == "accept" and HQ in _words(rule.get("src")) and RUNNER in _words(rule.get("dst"))
            and "root" in _words(rule.get("users")))


def _covers_runners(source, hosts, sets, within=()) -> bool:
    """A source, other than `*`, that a runner is part of, or may be by the address it gets. What a named set takes out is not counted, and
    a set that isn't there, or holds itself, counts as covering them: better asked about than let through."""
    if source in (RUNNER, "*", "autogroup:tagged", "autogroup:danger-all"):
        return True
    if source.startswith("ipset:"):
        entries = [entry.split() for entry in _words(sets.get(source))]
        return not entries or source in within or any(
            _covers_runners(words[-1], hosts, sets, (*within, source)) for words in entries if words and words[0] != "remove")
    named = str(hosts.get(source[5:] if source.startswith("host:") else source, source))
    try:
        first, dash, last = named.partition("-")
        nets = list(ipaddress.summarize_address_range(ipaddress.ip_address(first), ipaddress.ip_address(last))) if dash else [
            ipaddress.ip_network(named, strict=False)]
    except (ValueError, TypeError):
        return False
    return sum(min(net.num_addresses, ours.num_addresses) for net in nets for ours in TAILNET
               if net.version == ours.version and net.overlaps(ours)) > FEW


def merge(text) -> tuple:
    """(the policy with what the link needs, what changed in it, what the owner should know). No change gives the text back as it was."""
    root = _read(text)
    if not isinstance(root.value, dict):
        raise PolicyError("the tailnet's policy is not an object")
    for name, kind in (("tagOwners", dict), ("acls", list), ("grants", list), ("ssh", list), ("tests", list)):
        if root.get(name) and not isinstance(root.get(name).value, kind):
            raise PolicyError(f"the tailnet's policy has a {name} that is not {'an object' if kind is dict else 'a list'}")
    held = _lower(root.plain())
    owners, hosts = held.get("tagowners") or {}, held.get("hosts") or {}
    sets = held.get("ipsets") or {}
    others = sorted(tag for tag in owners if tag not in (RUNNER, HQ))
    members = [MEMBER, *others]
    add, edits, changes, notes, by_hand = {}, [], [], [], []

    for tag in (RUNNER, HQ):
        if tag not in owners:
            add.setdefault("tagOwners", []).append(f'{json.dumps(tag)}: ["autogroup:admin"]')
            changes.append(f"the tag {tag}, which admins may give")
    rules = [(name, at, rule) for name in ("acls", "grants") for at, rule in enumerate(root.get(name).value if root.get(name) else [])]
    if not any(_port_open(rule.plain()) for _, _, rule in rules):
        add.setdefault("grants", []).append(json.dumps(GRANT))
        changes.append(f"a grant: {HQ} may reach {RUNNER} on tcp:22")
    if not any(_ssh_open(rule) for rule in held.get("ssh") or []):
        add.setdefault("ssh", []).append(json.dumps(SSH))
        changes.append(f"an SSH rule: {HQ} may be root on {RUNNER}")
    if not any(_lower(test).get("src") == RUNNER and _lower(test).get("deny") for test in held.get("tests") or []):
        deny = [f"{HQ}:22", f"{HQ}:443", f"{RUNNER}:22", *(f"{tag}:{port}" for tag in others for port in (22, 443))]
        add.setdefault("tests", []).append(json.dumps({"src": RUNNER, "deny": deny}))
        changes.append(f"a test: a policy under which {RUNNER} reaches any of {', '.join(deny)} can't be saved")
    if root.get("acls") is None and root.get("grants") is None:  # no rules at all is Tailscale's allow-all
        add.setdefault("grants", []).append(json.dumps({"src": members, "dst": ["*"], "ip": ["*"]}))
        changes.append("a grant: your own devices may reach everything, as they could with no rules; the runners may not")
    for name, at, rule in rules:
        sources = rule.get("src") or rule.get("users")
        for source in sources.value if sources and isinstance(sources.value, list) else []:
            if source.value == "*":
                edits.append((source.start, source.end, ", ".join(json.dumps(who) for who in members)))
                changes.append(f'{name} rule {at + 1}: its source "*" narrowed to {" and ".join(members)}, so it leaves out the runners')
            elif isinstance(source.value, str) and _covers_runners(source.value, hosts, sets):
                by_hand.append(f"{name} rule {at + 1} has the source {source.value}")
    if by_hand:
        raise PolicyError(f"the runners are to reach nothing, and {'; '.join(by_hand)}, which covers them. athena can't tell what you "
                          f"want of it instead: name your own users or tags there, at https://login.tailscale.com/admin/acls/file")
    if edits:
        notes.append('"*" also covered devices shared with you and the subnets behind your routers: add those to a rule if you use them as a source')

    unit = next((found[1] for found in [re.search(r"\n([ \t]+)\S", text)] if found), "\t")

    def put(node, lines):
        """Right after the bracket, and after a comment beside it, so nothing of what follows has to change."""
        line = text[text.rfind("\n", 0, node.start) + 1:node.start]
        indent = re.match(r"[ \t]*", line).group()
        after = _COMMENT_AFTER.match(text, node.start + 1)
        at = after.end() if text[after.end():after.end() + 1] == "\n" else node.start + 1
        body = "".join(f"\n{indent}{unit}{line}," for line in lines)
        tail = "" if text[at:at + 1] == "\n" else f"\n{indent}" + (unit if node.value else "")
        edits.append((at, at, body + tail))
    sections = []
    for name, lines in add.items():
        if root.get(name):
            put(root.get(name), lines)
        else:
            begin, end = ("{", "}") if name == "tagOwners" else ("[", "]")
            sections.append(f'"{name}": {begin}' + "".join(f"\n{unit}{unit}{line}," for line in lines) + f"\n{unit}{end}")
    if sections:
        put(root, sections)
    for start, end, new in sorted(edits, reverse=True):
        text = text[:start] + new + text[end:]
    if edits:
        _read(text)  # what is sent is always something that parses
    return text, changes, notes
