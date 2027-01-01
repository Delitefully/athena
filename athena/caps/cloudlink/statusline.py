"""The human's own status line on a linked worker's machine: the shell command of `statusLine` in their settings, without the parts that
read this Mac. Such a command is often one long line that puts segments together, and some of them ask a program or a file that only this
Mac has. So it is taken apart into its statements, and those go that name such a path, with what is built on them alone."""
import json
import re
import subprocess
from pathlib import Path

SHELL = "/bin/bash"
_OF_THIS_MAC = r"/Users/|/Volumes/|/Applications/|/Library/|/opt/homebrew/|(?:\$HOME|\$\{HOME\}|~)/[\w.]"
_ASSIGNED = re.compile(r"(?<![\w${.-])([A-Za-z_]\w*)=(?!=)")
_SHOWS_NOTHING = re.compile(r"\s*(?:[A-Za-z_]\w*=.*|true|:|#.*)?;?\s*", re.S)
NEEDS = ("jq", "git")  # a machine without one of these, where the command uses it, shows no line


class NotPortable(Exception):
    """Why there is none for the worker."""


def _reads(text) -> bool:
    """Whether bash can read this, which runs none of it."""
    return subprocess.run([SHELL, "-n"], input=text, capture_output=True, text=True, timeout=10).returncode == 0


def _statements(command) -> list:
    """Its statements, each with the `;` or line end after it: the shortest pieces, cut there, that bash can read by themselves."""
    found, piece = [], ""
    for part in re.split(r"([;\n])", command):
        if part in (";", "\n") and _reads(piece):
            found.append(piece + part)
            piece = ""
        else:
            piece += part
    return found + [piece]


def _constant(statement, name) -> bool:
    return bool(re.fullmatch(rf"\s*{name}=(?:\"\"|''|[\w.-]*)[;\s]*", statement))


def _without(statements, local) -> list:
    """The statements but those that read this Mac, and but what hangs on them: a variable that nothing else gives a value."""
    kept, gone = [s for s in statements if not local.search(s)], [s for s in statements if local.search(s)]
    while True:
        lost = {name for s in gone for name in _ASSIGNED.findall(s)}
        lost -= {name for s in kept for name in _ASSIGNED.findall(s) if not _constant(s, name)}
        more = [s for s in kept if any(re.search(rf"\$(?:{name}\b|\{{#?{name}\b)", s) or _constant(s, name) for name in lost)]
        if not more:
            return kept
        gone += more
        kept = [s for s in kept if s not in more]


def portable(command) -> str:
    """The command as a script of its own for another machine. It is run with bash, as the shell there may be a plainer one."""
    if not _reads(command):
        raise NotPortable("bash can't read it")
    local = re.compile(f"{re.escape(str(Path.home()))}|{_OF_THIS_MAC}")
    kept = _without(_statements(command), local)
    text = "".join(kept)
    if all(_SHOWS_NOTHING.fullmatch(s) for s in kept) or not _reads(text):
        raise NotPortable("all of it reads files or programs of this Mac")
    guard = "".join(f"command -v {tool} >/dev/null 2>&1 || exit 0\n" for tool in NEEDS if re.search(rf"\b{tool}\b", text))
    return f"#!/bin/bash\n{guard}{text}\n"


def of(settings, has_secret) -> tuple:
    """(the script, what else the setting says), from Claude Code's settings; ("", {}) when they hold none."""
    given = settings.get("statusLine")
    if not isinstance(given, dict) or not isinstance(given.get("command"), str) or not given["command"].strip():
        return "", {}
    if has_secret(json.dumps(given)):
        raise NotPortable("it holds what reads as a secret")
    return portable(given["command"]), {key: given[key] for key in ("padding", "refreshInterval") if key in given}
