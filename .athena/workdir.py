#!/usr/bin/env python3
"""A cloud worker's work folder, `.athena/` in its checkout. This file runs in the worker's cloud VM, never on the Mac.

A cloud worker keeps every work item inside its checkout. What belongs in no PR (notes, reports, scratch scripts, screenshots,
drafts) goes in `.athena/`, which ignores itself, so it never enters the PR's diff. athena puts this file and `worker.json` on
the worker's own side branch, `athena-work/<name>`; the worker fetches them from there and runs:

    setup     makes the folder, and a PreToolUse hook in the VM's own ~/.claude/settings.json that refuses Claude's file tools
              outside the checkout. `--late` for a worker that has been working without it
    outside   lists the files written outside the checkout since the start. A shell command gets past the hook, not past this
    save      pushes `.athena/` to the side branch, for the Mac to fetch, and lists the same
    handover  `save`, once everything is committed and pushed, with a record of it that `athena handover` waits for
    guard     the hook

Temporary files and caches may live elsewhere: the temp folders, the tools' own cache folders and the system's (/usr, /etc, /var,
/opt and the like, where installs go) are not looked at.
"""
import fnmatch
import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
WORK = os.path.join(ROOT, ".athena")
OWN = ("workdir.py", "worker.json", "started", "handover.json", ".gitignore")  # athena's, not the worker's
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


def setup(late=False):
    if os.environ.get("CLAUDE_CODE_REMOTE") != "true":
        raise SystemExit("this is for a cloud session, and this isn't one: nothing was changed")
    os.makedirs(WORK, exist_ok=True)
    with open(os.path.join(WORK, ".gitignore"), "w") as f:
        f.write("*\n")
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
    """What `.athena/` holds: (files to save, [files left out as their names read as secrets], [what can't be saved at all])."""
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
            elif name in names:
                (secret if any(fnmatch.fnmatchcase(name.lower(), shape) for shape in SECRETS) else files).append(path)
    return files, secret, cant


def save(record=None):
    """Pushes `.athena/` as a commit of its own on the side branch, made in an index of its own, with each file's bytes as they are:
    no filter of the repository's, Git LFS among them, turns one into something else."""
    at = worker()
    files, secret, cant = held()
    if record is not None:
        with open(os.path.join(WORK, "handover.json"), "w") as f:
            json.dump(record(secret, cant), f, indent=1)
        files = sorted(set(files) | {".athena/handover.json"})
    blobs = sh("git", "hash-object", "-w", "--no-filters", "--stdin-paths", stdin="".join(p + "\n" for p in files)).split("\n")
    entries = "".join("%s %s\t%s\0" % ("100755" if os.access(os.path.join(ROOT, p), os.X_OK) else "100644", blob, p)
                      for p, blob in zip(files, blobs))
    side = "refs/heads/" + at["side"]
    with tempfile.TemporaryDirectory(prefix="athena-index-") as place:
        env = {"GIT_INDEX_FILE": os.path.join(place, "index")}
        sh("git", "update-index", "-z", "--index-info", env=env, stdin=entries)
        tree = sh("git", "write-tree", env=env)
    parent = sh("git", "ls-remote", "origin", side).split("\t")[0]
    if parent:
        sh("git", "fetch", "-q", "origin", side)
    commit = sh("git", "commit-tree", tree, *(["-p", parent] if parent else []), "-m", "athena: %s's work files [skip ci]" % at["name"])
    sh("git", "push", "-q", "origin", "%s:%s" % (commit, side))
    print("Saved %d files of .athena/ to %s." % (len([f for f in files if os.path.basename(f) not in OWN]), at["side"]))
    for path in secret:
        print("Not saved, as its name reads as a secret: %s" % path)
    for why in cant:
        print("Not saved: %s" % why)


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
    at = worker()
    problems, found, (left, built) = unsaved(at["branch"]), outside(), ignored()

    def record(secret, cant):
        problems.extend("%s, which can't be saved: put its files there as files" % why for why in cant)
        left.extend(secret)
        clean = not problems and not found and not left
        return {"nonce": nonce, "ok": clean, "final": final and not problems, "at": time.time(), "head": sh("git", "rev-parse", "HEAD"),
                "problems": problems, "outside": found, "left": left, "built": built}
    save(record)
    for problem in problems:
        print("Before the handover: " + problem)
    say_outside(found)
    if left:
        print("In the work folder, but the Mac would not get them (git ignores them, or their names read as secrets):\n" + listed(left))
        print("Move each work item into %s/, under a plain name. Delete what can be made again." % WORK)
    if problems or ((found or left) and not final):
        print("Then run this again. If all that is still listed is temporary, add --rest-is-temporary.")
        return 1
    print("Handed over. Stop here: commit and push nothing more, on any branch.")
    return 0


def main(argv):
    verb = argv[0] if argv else ""
    if verb == "guard":
        return guard()
    if verb == "setup":
        setup("--late" in argv)
    elif verb == "outside":
        say_outside(outside())
    elif verb == "save":
        save()
        say_outside(outside())
    elif verb == "handover" and len(argv) > 1:
        return handover(argv[1], "--rest-is-temporary" in argv)
    else:
        raise SystemExit("workdir.py setup [--late] | outside | save | handover <id> [--rest-is-temporary]")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
