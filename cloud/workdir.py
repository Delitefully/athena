#!/usr/bin/env python3
"""A cloud worker's work folder, `.athena/` in its checkout. This file runs in the worker's cloud VM, never on the Mac.

A cloud worker keeps every work item inside its checkout. What belongs in no PR (notes, reports, scratch scripts, screenshots,
drafts) goes in `.athena/`, which ignores itself, so it never enters the PR's diff. The worker fetches this file from a ref of
athena's that is no branch, and runs:

    setup     makes the folder, a PreToolUse hook in the VM's own ~/.claude/settings.json that refuses Claude's file tools outside
              the checkout, and the name and email the checkout commits under: the human's, as a cloud VM's git is set up as
              Claude. `--late` for a worker that has been working without it
    outside   lists the files written outside the checkout since the start. A shell command gets past the hook, not past this
    handover  once everything is committed and pushed, prints `.athena/`, packed, with a record of it: `athena handover` reads it
              from the session's events, as the VM can write to nothing on GitHub but a branch. In parts, as an event holds so much
    part      prints one more part
    guard     the hook

Temporary files and caches may live elsewhere: the temp folders, the tools' own cache folders and the system's (/usr, /etc, /var,
/opt and the like, where installs go) are not looked at.
"""
import base64
import fnmatch
import hashlib
import io
import json
import lzma
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
WORK = os.path.join(ROOT, ".athena")
OWN = ("workdir.py", "worker.json", "started", "packed.json", "handover.json", ".gitignore")  # athena's, not the worker's
SYSTEM = ("proc", "sys", "dev", "run", "tmp", "var", "usr", "etc", "opt", "nix", "boot", "bin", "sbin", "lib", "lib32", "lib64",
          "libx32", "snap", "container_info.json")
# In the home folder: what the tools and the cloud itself keep there.
TOOLS = (".cache", ".claude", ".claude.json*", ".ccr", ".npm", ".npmrc", ".cargo", ".rustup", ".gradle", ".m2", ".bun", ".deno",
         ".pki", ".local", ".config", ".nvm", ".pyenv", ".rbenv", ".gem", ".bundle", ".yarn*", ".pnpm*", ".docker", ".aws", ".boto",
         ".gitconfig", ".git-credentials", ".ssh", ".gnupg", ".*history", ".*rc", ".profile", ".bash_profile", ".wget-hsts",
         ".lesshst", ".node-gyp", ".nuget", ".dotnet", ".terraform.d", ".kube", ".java", ".sdkman", ".swiftpm", ".ipython", ".jupyter",
         ".nix-*", ".viminfo", "go")
CLAUDES = ("plans", "agent-memory")  # in ~/.claude: written by Claude as work, so looked at all the same
CACHES = ("node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".turbo", ".gradle",
          ".cache", ".parcel-cache")
BUILT = (".next", "dist", "build", "target", "coverage")  # output when git ignores it: named, never waited for
SECRETS = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*", "credentials", "credentials.*", "*.credentials",
           "*.keychain*")
MANY = 20  # this many files under one folder read as the folder
SHOWN = 50
PART = 14000  # characters in one part: a session's event shows about 15,000
PARTS = 6  # what a handover may take: each part goes through the worker's own conversation, about 10,000 tokens of it
RAW = 32 << 20  # and before it is packed, half of what athena unpacks


def sh(*argv, env=None, check=True, stdin=""):
    done = subprocess.run(argv, cwd=ROOT, env={**os.environ, **(env or {})}, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True)
    if check and done.returncode:
        raise SystemExit("`%s` failed: %s" % (" ".join(argv[:4]), (done.stderr or done.stdout).strip()[-600:]))
    return done.stdout.rstrip("\n")


def worker():
    with open(os.path.join(WORK, "worker.json")) as f:
        return json.load(f)


TOP = os.path.realpath(os.environ.get("ATHENA_WORKDIR_TOP") or "/")  # the tests' own small disk


def temp_places():
    named = ["/tmp", "/var/tmp", tempfile.gettempdir()] if TOP == "/" else [os.path.join(TOP, "tmp")]
    return [os.path.realpath(p) for p in named]


def under(path, place):
    return path == place or path.startswith(place.rstrip("/") + "/")


def in_a_cache(path):
    home = os.path.realpath(os.path.expanduser("~"))
    if not under(path, home) or path == home:
        return False
    parts = os.path.relpath(path, home).split("/")
    if parts[0] == ".claude":
        return not (len(parts) > 1 and (parts[1] in CLAUDES or (parts[1] == "projects" and "memory" in parts)))
    return any(fnmatch.fnmatchcase(parts[0], shape) for shape in TOOLS)


def allowed(path):
    """Inside the checkout, or temporary, or a tool's cache."""
    path = os.path.realpath(path)
    return under(path, ROOT) or any(under(path, place) for place in temp_places()) or in_a_cache(path)


def guard():
    """PreToolUse: exit 2 refuses the call, and Claude reads why."""
    event = json.load(sys.stdin)
    given = event.get("tool_input") or {}
    path = given.get("file_path") or given.get("notebook_path")
    if path and not allowed(os.path.join(event.get("cwd") or ROOT, os.path.expanduser(path))):
        sys.stderr.write("athena: %s is outside your work folder. Every work item stays in %s: what belongs in no PR goes in "
                         "%s/. Only temporary files (/tmp) and caches go elsewhere.\n" % (path, ROOT, WORK))
        return 2
    return 0


def install_guard():
    target = os.path.expanduser("~/.claude/settings.json")
    try:
        with open(target) as f:
            settings = json.load(f)
    except FileNotFoundError:
        settings = {}
    mine = os.path.join(WORK, "workdir.py")
    command = "[ ! -f '%s' ] || python3 '%s' guard" % (mine, mine)  # a python3 with no file to run exits 2, which would refuse every write
    before = settings.setdefault("hooks", {}).setdefault("PreToolUse", [])
    if not any(hook.get("command") == command for entry in before for hook in entry.get("hooks") or []):
        before.append({"matcher": "Write|Edit|MultiEdit|NotebookEdit", "hooks": [{"type": "command", "command": command, "timeout": 10}]})
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target + ".athena", "w") as f:
            json.dump(settings, f, indent=2)
        os.replace(target + ".athena", target)


def option(argv, name):
    return argv[argv.index(name) + 1] if name in argv[:-1] else None


def setup(late=False, name=None, branch=None, git_name=None, git_email=None):
    if os.environ.get("CLAUDE_CODE_REMOTE") != "true":
        raise SystemExit("this is for a cloud session, and this isn't one: nothing was changed")
    os.makedirs(WORK, exist_ok=True)
    with open(os.path.join(WORK, ".gitignore"), "w") as f:
        f.write("*\n")
    if name:
        with open(os.path.join(WORK, "worker.json"), "w") as f:
            json.dump({"name": name, "branch": branch}, f)
    if git_name and git_email:
        sh("git", "config", "user.name", git_name)
        sh("git", "config", "user.email", git_email)
        print("This checkout commits as %s <%s>." % (git_name, git_email))
    started = os.path.join(WORK, "started")
    if not os.path.exists(started):
        since = time.time()
        if late:  # it worked before this: from the clone on, whose `description` nothing writes again
            try:
                since = os.stat(os.path.join(sh("git", "rev-parse", "--absolute-git-dir"), "description")).st_ctime
            except OSError:
                since = 0.0
        with open(started, "w") as f:
            f.write("%f\n" % since)
    install_guard()
    print("Your work folder is %s, and what belongs in no PR goes in %s/ (git ignores it)." % (ROOT, WORK))


def changed(path, since):
    try:
        return os.lstat(path).st_ctime > since
    except OSError:
        return False


def outside():
    """Files changed since the start (ctime, which a copied-in old mtime can't hide) outside the checkout, the temp folders, the
    system's folders and the tools' caches. Another repository reads as one entry, and so does a folder with many."""
    try:
        with open(os.path.join(WORK, "started")) as f:
            since = float(f.read())
    except (OSError, ValueError):
        since = 0.0
    found, repositories = [], []
    for folder, dirs, files in os.walk(TOP):
        if folder == TOP:
            dirs[:] = [d for d in dirs if d not in SYSTEM]
            files = [f for f in files if f not in SYSTEM]
        elif ".git" in dirs or ".git" in files:
            if not any(under(folder, r) for r in repositories):
                repositories.append(folder)
            if changed(os.path.join(folder, ".git", "logs", "HEAD"), since):  # cloned, or committed to
                found.append(next(r + "/" for r in repositories if under(folder, r)))
            dirs[:] = [d for d in dirs if d != ".git"]
        dirs[:] = [d for d in dirs if d not in CACHES and not (skipped(os.path.join(folder, d)) or os.path.ismount(os.path.join(folder, d)))]
        links = [d for d in dirs if os.path.islink(os.path.join(folder, d))]  # to a folder: os.walk doesn't follow it, and neither is it a file
        for path in (os.path.join(folder, name) for name in files + links):
            if changed(path, since) and not allowed(path):
                found.append(next((r + "/" for r in repositories if under(path, r)), path))
    return gathered(found)


def gathered(paths):
    """The same list, with a folder that holds MANY of them as one entry. The deepest first, so a file beside such a folder keeps its
    own line, and never the home folder, a folder of the disk's own or one that holds the checkout."""
    home, inside, left = os.path.realpath(os.path.expanduser("~")), {}, set(paths)
    for path in left:
        at = os.path.dirname(path.rstrip("/"))
        while os.path.dirname(at) not in (at, TOP) and at not in (home, TOP) and not under(ROOT, at):
            inside.setdefault(at, set()).add(path)
            at = os.path.dirname(at)
    for folder in sorted(inside, key=lambda f: -f.count("/")):
        here = inside[folder] & left
        if len(here) >= MANY:
            left = (left - here) | {folder + "/"}
    return sorted(left)


def skipped(folder):
    """A folder with nothing to look at. ~/.claude is walked: Claude writes a few work items among its own files there."""
    claude = os.path.join(os.path.realpath(os.path.expanduser("~")), ".claude")
    return folder != claude and not under(folder, os.path.join(claude, "projects")) and allowed(folder)


def listed(paths):
    return "\n".join("  " + p for p in paths[:SHOWN]) + ("\n  and %d more" % (len(paths) - SHOWN) if paths[SHOWN:] else "")


def say_outside(found):
    if not found:
        print("Nothing was written outside the work folder.")
        return
    print("Written outside the work folder:\n" + listed(found))
    print("Move each work item into %s/ (or the repository, if it belongs in the PR). Delete what was temporary, or move it to "
          "/tmp." % WORK)


def held():
    """What `.athena/` holds of the worker's: (files to hand over, [files left out as their names read as secrets], [what can't be
    handed over at all])."""
    files, secret, cant = [], [], []
    for folder, dirs, names in os.walk(WORK):
        at = os.path.relpath(folder, ROOT)
        if folder != WORK and (".git" in dirs or ".git" in names):
            cant.append("%s/ is a repository of its own" % at)
            dirs[:] = []
            continue
        for name in dirs + names:
            path = os.path.join(at, name)
            if os.path.islink(os.path.join(folder, name)):
                cant.append("%s is a link" % path)
            elif name in names and not (folder == WORK and name in OWN):
                (secret if any(fnmatch.fnmatchcase(name.lower(), shape) for shape in SECRETS) else files).append(path)
    return files, secret, cant


def fitting(files):
    """(files that fit in a handover, the small before the large, [those that don't])."""
    sized, fit, large, cost, raw = [], [], [], 0, 0
    for path in files:
        size = os.path.getsize(os.path.join(ROOT, path))
        packed = size
        if size <= RAW:
            with open(os.path.join(ROOT, path), "rb") as f:
                packed = len(zlib.compress(f.read()))
        sized.append((packed + 100, size, path))  # 100: its name and header
    for packed, size, path in sorted(sized):
        if cost + packed > PARTS * PART * 3 // 4 or raw + size > RAW:
            large.append(path)
        else:
            fit.append(path)
            cost, raw = cost + packed, raw + size
    return sorted(fit), sorted(large)


def pack(record, files):
    """The record and the files, each with its bytes as they are, as text."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:xz") as tar:
        def add(name, data, mode):
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = len(data), mode
            tar.addfile(entry, io.BytesIO(data))
        add("record.json", json.dumps(record).encode(), 0o644)
        for path in files:
            with open(os.path.join(ROOT, path), "rb") as f:
                add(path, f.read(), 0o755 if os.access(os.path.join(ROOT, path), os.X_OK) else 0o644)
    return base64.b64encode(out.getvalue()).decode()


def part(at):
    """One part of what `handover` packed, first on its output: an event that is cut loses its end. True for the last."""
    with open(os.path.join(WORK, "packed.json")) as f:
        held = json.load(f)
    data, of = held["data"], -(-len(held["data"]) // PART)
    if not 1 <= at <= of:
        raise SystemExit("there are parts 1 to %d" % of)
    print("ATHENA-HANDOVER %s %s %d/%d %s" % (held["nonce"], hashlib.sha256(data.encode()).hexdigest()[:16], at, of,
                                             data[(at - 1) * PART:at * PART]))
    return at == of


def next_part(at):
    print("Not over yet: run `python3 .athena/workdir.py part %d` now, as a command of its own, and don't repeat what it prints. athena "
          "reads your work files from there." % (at + 1))


HANDED = "Handed over. Stop here: commit and push nothing more, on any branch."


def unsaved(branch):
    """Why the Mac would not get everything by fetching the branch, one line each."""
    out = []
    dirty = sh("git", "status", "--porcelain").splitlines()
    if dirty:
        out.append("not committed: " + ", ".join(line[3:] for line in dirty[:10]) + (", ..." if dirty[10:] else ""))
    head = sh("git", "rev-parse", "HEAD")
    pushed = sh("git", "ls-remote", "origin", "refs/heads/" + branch).split("\t")[0]
    if head != pushed:
        out.append("HEAD is %s and origin's %s is %s: push it" % (head[:12], branch, pushed[:12] or "not there"))
    elsewhere = sh("git", "log", "--format=%h %s", "--branches", "--not", "--remotes", "HEAD").splitlines()
    if elsewhere:
        out.append("commits on no pushed branch: " + ", ".join(elsewhere[:5]))
    stashed = sh("git", "stash", "list").splitlines()
    if stashed:
        out.append("stashes: " + ", ".join(stashed[:5]))
    return out


def ignored():
    """Git-ignored files the Mac won't get: (those that may be work, build output). Caches are neither."""
    lines = sh("git", "status", "--porcelain", "--ignored").splitlines()
    paths = [line[3:].strip('"') for line in lines if line.startswith("!! ")]
    work, built = [], []
    for path in paths:
        parts = path.strip("/").split("/")
        if parts[0] != ".athena" and not any(part in CACHES for part in parts):
            (built if any(part in BUILT for part in parts) else work).append(path)
    return work, built


def handover(nonce, final=False):
    problems, found, (left, built), (files, secret, cant) = unsaved(worker()["branch"]), outside(), ignored(), held()
    problems += ["%s, which can't be handed over: put its files there as files" % why for why in cant]
    left += secret
    files, large = fitting(files)
    clean = not (problems or found or left or large)
    over = clean or (final and not problems)
    lists = {"problems": problems, "outside": found, "left": left, "large": large, "built": built}
    record = {"nonce": nonce, "ok": clean, "final": final and not problems, "at": time.time(), "head": sh("git", "rev-parse", "HEAD"),
              **(lists if over else {key: value[:SHOWN] for key, value in lists.items()})}  # what isn't over goes in one part
    with open(os.path.join(WORK, "packed.json"), "w") as f:
        json.dump({"nonce": nonce, "data": pack(record, files if over else [])}, f)
    last = part(1)
    for problem in problems:
        print("Before the handover: " + problem)
    say_outside(found)
    if left:
        print("In the work folder, but the Mac would not get them (git ignores them, or their names read as secrets):\n" + listed(left))
        print("Move each work item into %s/, under a plain name. Delete what can be made again." % WORK)
    if large:
        print("In %s/, but too large to hand over (all of it may be about %d KB packed):\n%s\nMake them smaller, or delete what can be "
              "made again." % (WORK, PARTS * PART * 3 // 4000, listed(large)))
    if not over:
        print("Then run this again. If all that is still listed is temporary, add --rest-is-temporary.")
        return 1
    print(HANDED) if last else next_part(1)
    return 0


def main(argv):
    verb = argv[0] if argv else ""
    if verb == "guard":
        return guard()
    if verb == "setup":
        setup("--late" in argv, *(option(argv, name) for name in ("--name", "--branch", "--git-name", "--git-email")))
    elif verb == "outside":
        say_outside(outside())
    elif verb == "handover" and len(argv) > 1:
        return handover(argv[1], "--rest-is-temporary" in argv)
    elif verb == "part" and len(argv) > 1 and argv[1].isdigit():
        print(HANDED) if part(int(argv[1])) else next_part(int(argv[1]))
    else:
        raise SystemExit("workdir.py setup [--late] | outside | handover <id> [--rest-is-temporary] | part <n>")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
