"""Checks on a brief and goal before spawn: wording a goal evaluator could never call met. Heuristics, so --skip-brief-check overrides."""
import os
import re

from athena.kernel import caps

SUMMARY = "check a brief and goal for wording that can never be met"
FIELDS = ("GOAL", "SCOPE", "CONTEXT", "ACCEPTANCE", "VERIFY", "HUMAN-CHECKS", "TIMEBOX", "FORBIDDEN", "NOTES", "PREFERENCES")
REQUIRED = ("GOAL", "SCOPE", "ACCEPTANCE", "VERIFY", "FORBIDDEN")
_FIELD = re.compile(r"^\s*(?:\*\*)?(" + "|".join(map(re.escape, FIELDS)) + r")(?: \([^)\n]*\))?:(?:\*\*)?[ \t]*(.*)$")
_OUTCOME = re.compile(r"^\W*ship\b|\b(?:is|are|be|been|gets?) shipped\b|\b(?:the|its|this|each|every|a) PRs? "
                      r"(?:is|are|be|gets?|has been|have been) (?:merged|approved)\b|\bmerge[- ]ready\b|"
                      r"\bready (?:to|for)[\w' ]{0,25}merge\b|\bnon-draft PR\b|\bundraft", re.I)
_HUMAN = re.compile(r"\b(?:the human|you) (?:signs? in|clicks?|approves?|answers?)\b|\bask athena\b|\bsign in\b", re.I)
_REMOTE = re.compile(r"\bgh pr checks\b|\bwait(?:s|ing)? (?:for|on) CI\b|\bCI (?:is )?(?:green|passes|passing)\b", re.I)
_PLACEHOLDER = re.compile(r"^\s*(?:tbd|todo|n/?a|none|manual(?:ly)?\b.*|<[^>]*>)\s*$", re.I)
_TYPED_REPORT = re.compile(r"\bATHENA-REPORT\b", re.I)
_DELIVERY = re.compile(r"\bSendMessage\b.{0,60}\b(?:succeed|received|delivered|reaches?|must)\b|\bmust\b.{0,40}\bSendMessage\b", re.I)

# What forbids a PR, read only to check a brief before launch: whether a worker needs one is `no_pr` in the ledger, never this.
_A_PR = r"(?:(?:an?|any|draft) )*(?:PRs?|pull requests?)\b"
_PUSHED_NOTHING = r"(?=\s*(?:$|[.,:;)(—–]|(?:or|and) (?:open|merg|commit)|anything|at all|(?:any|the|this|your) branch))"
_FORBIDDEN_PR = re.compile(rf"\b(?:opening|creating|raising) {_A_PR}|(?<![\w-])pushing\b{_PUSHED_NOTHING}", re.I)
_NO_PR = re.compile(r"\bno (?:draft )?(?:PRs?|pull requests?)(?=\s*(?:$|[.,:;)(—–-]|(?:and|or|here|needed|required|at all|in this repo|in scope|"
                    r"is (?:needed|required|expected)|for this)\b))|\bno push(?:es|ing)?(?=\s*(?:$|[.,:;)(—–]|(?:and|or)\b))|"
                    rf"\b(?:do not|don['’]t|never|must not|may not) (?:(?:commit|push|merge|git|or|and)[, ]+)*(?:open {_A_PR}|push\b{_PUSHED_NOTHING})", re.I)
_LIMITS = re.compile(r"(?:\bpush(?:ing)? (?:anything|any branch) )?\b(?:beyond|other than|except|but)\b.*$", re.I)  # "nothing beyond pushing the branch" allows the push
_UNTIL = re.compile(r"\b(?:before|until|unless)\b", re.I)
_ASKS_PR = re.compile(r"(?<!no )(?<!no draft )\b(?:draft (?:PR|pull request)|(?:PR|pull request) (?:exists|is open(?:ed)?))\b", re.I)


def parse(text: str) -> dict:
    """{field: [(line number, text)]}"""
    out, current = {}, None
    for number, line in enumerate(re.sub(r"<!--.*?-->", "", text, flags=re.S).splitlines(), 1):
        found = _FIELD.match(line)
        if found:
            current = found.group(1)
            out.setdefault(current, [])
            if found.group(2).strip():
                out[current].append((number, found.group(2).strip()))
        elif current and line.strip():
            out[current].append((number, line.strip()))
    return out


def forbids_pr(fields) -> list:
    """[(line number, field, clause)] of a parsed brief's rules that forbid pushing or opening a PR. CONTEXT is background, not a rule."""
    found = []
    for name in ("GOAL", "SCOPE", "FORBIDDEN", "NOTES"):
        for number, line in fields.get(name, []):
            for clause in re.split(r"[;.](?:\s+|$)", line):
                rule = _LIMITS.sub("", clause)
                if not _UNTIL.search(clause) and (_NO_PR.search(rule) or name == "FORBIDDEN" and _FORBIDDEN_PR.search(rule)):
                    found.append((number, name, clause.strip()))
    return found


def check(text: str, no_pr=False) -> list:
    fields, found = parse(text), []
    for name in REQUIRED:
        if not fields.get(name):
            found.append(f"{name}: missing or empty")
    for name in ("GOAL", "ACCEPTANCE"):
        for number, line in fields.get(name, []):
            if _OUTCOME.search(line):
                found.append(f"line {number} {name}: asks for what only others do after DONE: {line[:80]}")
    for number, line in fields.get("ACCEPTANCE", []):
        body = re.sub(r"^\s*(?:[-*]|\d+[.)])\s+", "", line)
        if _HUMAN.search(body):
            found.append(f"line {number} ACCEPTANCE: only the human can do this; move it to HUMAN-CHECKS: {body[:80]}")
        elif len(body.split()) < 3:
            found.append(f"line {number} ACCEPTANCE: too loose to show met: {body[:80]}")
    for number, line in fields.get("VERIFY", []):
        if _REMOTE.search(line):
            found.append(f"line {number} VERIFY: waits on CI, not a command that passes in the worktree: {line[:80]}")
        elif _PLACEHOLDER.match(line):
            found.append(f"line {number} VERIFY: a placeholder or manual step: {line[:80]}")
    forbidden = [] if no_pr else forbids_pr(fields)
    if forbidden:
        number, name, clause = forbidden[0]
        found.append(f"line {number} {name}: forbids pushing or a PR, but the worker is set to need one, so its DONE would be refused: "
                     f"add --no-pr, or reword it: {clause[:80]}")
    return found


def check_goal(goal: str, no_pr=False) -> list:
    found = []
    if _OUTCOME.search(goal or ""):
        found.append("goal: asks for what only others do after DONE")
    if _DELIVERY.search(goal or ""):
        found.append("goal: needs a SendMessage to succeed; the report filed with athena report is the report")
    if _TYPED_REPORT.search(goal or ""):
        found.append("goal: asks for a typed ATHENA-REPORT line; a worker files its report with athena report")
    if no_pr and _ASKS_PR.search(goal or ""):
        found.append("goal: asks for a PR, but --no-pr says this work needs none: drop that clause, or the flag")
    return found


def timebox_seconds(text):
    """The seconds a brief's TIMEBOX line gives, or None. Turns aren't counted here; a time is what a watch can hold it to."""
    found = re.search(r"^\W*TIMEBOX\W+(\d+(?:\.\d+)?)\s*(h(?:ours?|rs?)?|m(?:in(?:ute)?s?)?)\b", text or "", re.M | re.I)
    if not found:
        return None
    return int(float(found.group(1)) * (3600 if found.group(2).lower().startswith("h") else 60))


def problems(path, goal="", no_pr=False) -> list:
    with open(os.path.expanduser(str(path))) as f:
        return check(f.read(), no_pr) + check_goal(goal, no_pr)


def _configure(p):
    p.add_argument("action", choices=["check"])
    p.add_argument("file")
    p.add_argument("--goal", default="")
    p.add_argument("--no-pr", action="store_true", help="the worker will be launched with --no-pr")


def _run(args):
    found = problems(args.file, args.goal, args.no_pr)
    for line in found:
        print(line)
    if not found:
        print("brief ok")
    return 1 if found else 0


def commands():
    return {"brief": caps.Command(SUMMARY, _configure, _run)}
