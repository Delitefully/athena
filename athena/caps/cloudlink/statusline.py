"""The human's own status line on a linked worker's machine: the shell command of `statusLine` in their settings, without the parts that
read this Mac. Such a command is often one long line that puts segments together, and some of them ask a program or a file that only this
Mac has. So it is taken apart into its statements, and those go that name such a path, with what is built on them alone."""
import json
import re
import subprocess
from pathlib import Path

SHELL = "/bin/bash"
_OF_THIS_MAC = r"/Users/|/Volumes/|/Applications/|/Library/|/opt/homebrew/|(?:\$HOME|\$\{HOME\}|~)\"?/[\w.]"
_ASSIGNED = re.compile(r"(?<![\w${.-])([A-Za-z_]\w*)\+?=(?!=)")
_SHOWS_NOTHING = re.compile(r"\s*(?:[A-Za-z_]\w*\+?=.*|true|:|#.*)?;?\s*", re.S)
_PUTS_TOGETHER = re.compile(r"\s*(?:(?:echo|printf)\b|[A-Za-z_]\w*\+?=\"(?!.*\$\())(?!.*(?:&&|\|\|))", re.S)  # prints, or joins what there is
NEEDS = ("jq", "git")  # a machine without one of these, where the command uses it, shows no line


class NotPortable(Exception):
    """Why there is none for the worker."""


def _reads(text) -> bool:
    """Whether bash can read this, which runs none of it."""
    return subprocess.run([SHELL, "-n"], input=text, capture_output=True, text=True, timeout=10).returncode == 0


def _in_comment(text) -> bool:
    """Whether what comes next is in a comment: a quote of either kind opens nothing there, and would anywhere else."""
    return "#" in text and _reads(text + "'") and _reads(text + '"')


def _statements(command) -> list:
    """Its statements, each with the `;` or line end after it and without its comment: the shortest pieces, cut there, that bash can read by
    themselves."""
    found, piece = [], ""
    for part in [*re.split(r"([;\n])", command), "\n"]:
        whole = part in (";", "\n") and not piece.endswith("\\") and _reads(piece)
        if whole and _in_comment(piece):
            if part == ";":
                whole = False
            else:
                piece = piece[:next(at.start() for at in re.finditer("#", piece) if _in_comment(piece[:at.end()]))]
        if whole:
            found.append(piece + part)
            piece = ""
        else:
            piece += part
    return found + [piece]


def _empties(statement, name) -> bool:
    return bool(re.fullmatch(rf"\s*{name}=(?:\"\"|'')?[;\s]*", statement))


def _uses(statement, names) -> bool:
    return any(re.search(rf"\$(?:{name}\b|\{{#?{name}\b)", statement) for name in names)


def _without(statements, local) -> list:
    """The statements but those that read this Mac, and but what hangs on them: a variable that nothing else gives a value. One that only
    prints it beside others stays, as it is empty there."""
    kept, gone = [s for s in statements if not local.search(s)], [s for s in statements if local.search(s)]
    while True:
        lost = {name for s in gone for name in _ASSIGNED.findall(s)}
        given = {name for s in kept for name in _ASSIGNED.findall(s) if not _empties(s, name)}
        lost -= given
        more = [s for s in kept if any(_empties(s, name) for name in lost)
                or _uses(s, lost) and not (_PUTS_TOGETHER.match(s) and _uses(s, given))]
        if not more:
            return kept
        gone += more
        kept = [s for s in kept if s not in more]


def portable(command) -> str:
    """The command as a script of its own for another machine. It is run with bash, as the shell there may be a plainer one."""
    if not _reads(command):
        raise NotPortable("bash can't read it")
    local = re.compile(f"{re.escape(str(Path.home()))}|{_OF_THIS_MAC}")
    text = command
    if local.search(command):
        if re.search(r"(?<!<)<<(?!<)", command):
            raise NotPortable("it reads files or programs of this Mac, and has a here-document, so those parts can't be taken out")
        kept = _without(_statements(command), local)
        text = "".join(kept).rstrip("\n")
        if all(_SHOWS_NOTHING.fullmatch(s) for s in kept) or not _reads(text):
            raise NotPortable("nothing of it shows without files or programs of this Mac")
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
