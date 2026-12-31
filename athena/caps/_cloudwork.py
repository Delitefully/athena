"""A cloud worker's work folder, from the Mac: its side branch on origin, `athena-work/<name>`, which carries `.athena/` both ways.

The rule: every work item of a cloud worker stays inside its checkout, and what belongs in no PR goes in `.athena/` there. Claude
Code reads no settings of athena's in a cloud session (`--settings` with `--cloud` is dropped, and only a repo's own committed
`.claude/settings.json` is read), so the worker installs the guard itself, in its VM, from cloud/workdir.py, which spawn puts on the
side branch. A ref outside refs/heads can't be used: the cloud's GitHub proxy refuses the push.

That branch is as public as its repository, and work notes are never public: `check_private` refuses a public one, or one it can't
tell about, before a spawn or a handover pushes anything.
"""
import io
import json
import os
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

from athena.cli import UserError
from athena.kernel import gitops, lab, store, world

HELPER = store.ROOT / "cloud" / "workdir.py"
FOLDER = ".athena"
OWN = ("workdir.py", "worker.json", "started", "handover.json", ".gitignore")  # athena's own files there, cloud/workdir.py's list
AUTHOR = {f"GIT_{role}_{key}": value for role in ("AUTHOR", "COMMITTER") for key, value in (("NAME", "athena"), ("EMAIL", "athena@localhost"))}


def side_branch(name) -> str:
    return f"athena-work/{name}"


class NotPrivate(UserError):
    pass


def visibility(slug) -> str:
    """PRIVATE, INTERNAL or PUBLIC, as GitHub says it now. NotPrivate when it doesn't say: unknown is never taken for private."""
    try:
        done = world.run("gh", "repo", "view", slug, "--json", "visibility", "--jq", ".visibility", timeout=30)
        said, why = done.stdout.strip().upper(), done.stderr.strip()[:200] or f"gh exited {done.returncode}"
    except (OSError, subprocess.SubprocessError, lab.Refused) as exc:
        said, why = "", str(exc)
    if said not in ("PRIVATE", "INTERNAL", "PUBLIC"):
        raise NotPrivate(f"could not tell whether {slug} is public ({why}), and a cloud worker's notes are pushed there: nothing was "
                         "started. Once `gh repo view` works, run this again, or pass --allow-public-workdir to go on regardless")
    return said


def check_private(repo, allow_public=False):
    """Before anything is pushed: a cloud worker's `.athena/` goes to a branch of this repository, readable by all who can read it."""
    if allow_public:
        return
    slug = gitops.github_slug(repo)
    if not slug or visibility(slug) == "PUBLIC":
        raise NotPrivate(f"{slug or repo} is a public repository, and a cloud worker's notes ({FOLDER}/) are pushed to a branch of it, "
                         "where anyone could read them: nothing was started. Run the work locally, or pass --allow-public-workdir if "
                         "its notes may be public")


def _tracking(name) -> str:
    return f"refs/remotes/origin/{side_branch(name)}"


def fetch(repo, name) -> bool:
    """The side branch as origin has it now. False when it isn't there."""
    if not gitops.git(repo, "ls-remote", "origin", f"refs/heads/{side_branch(name)}", fetches=True, timeout=60):
        return False
    gitops.git(repo, "fetch", "--quiet", "origin", f"+refs/heads/{side_branch(name)}:{_tracking(name)}", fetches=True, timeout=60)
    return True


def publish(repo, name, branch):
    """The helper and who it is for, on the side branch, on top of whatever is there. No workflow file is on it, so no CI runs."""
    parent = gitops.git(repo, "rev-parse", _tracking(name)) if fetch(repo, name) else None
    files = {"workdir.py": HELPER.read_text(),
             "worker.json": json.dumps({"name": name, "branch": branch, "side": side_branch(name)}) + "\n"}
    with tempfile.TemporaryDirectory(prefix="athena-index-") as place:
        env = {"GIT_INDEX_FILE": os.path.join(place, "index")}
        if parent:
            gitops.git(repo, "read-tree", parent, env=env)
        for file, text in files.items():
            blob = gitops.git(repo, "hash-object", "-w", "--stdin", stdin=text)
            gitops.git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{FOLDER}/{file}", env=env)
        tree = gitops.git(repo, "write-tree", env=env)
    if parent and gitops.git(repo, "rev-parse", f"{parent}^{{tree}}") == tree:
        return
    commit = gitops.git(repo, "commit-tree", tree, *(["-p", parent] if parent else []), "-m", f"athena: {name}'s work folder [skip ci]",
                        env=AUTHOR)
    gitops.git(repo, "push", "--quiet", "origin", f"{commit}:refs/heads/{side_branch(name)}", fetches=True)


def setup_command(name, late=False) -> str:
    """What the worker runs in its checkout to have the folder, the helper and the guard."""
    return (f"git fetch -q origin {side_branch(name)} && git archive FETCH_HEAD {FOLDER}/workdir.py {FOLDER}/worker.json | tar -x && "
            f"python3 {FOLDER}/workdir.py setup{' --late' if late else ''}")


def rule(name) -> str:
    """The rule as the worker's first message says it."""
    return (f"Keep every work item (notes, reports, scripts, screenshots, research, drafts) inside your work folder, which is this "
            f"checkout. What belongs in no PR goes in `{FOLDER}/`, which git ignores, and never a secret. Only temporary files (/tmp) "
            f"and tool caches may be elsewhere. Before anything else, run this in the checkout: `{setup_command(name)}`. It makes the "
            f"folder and a hook that refuses writes outside. Before each report, and after any long stretch of work, run `python3 "
            f"{FOLDER}/workdir.py save`: it pushes `{FOLDER}/` to {side_branch(name)}, the one other branch you may push, and lists what "
            f"was written outside. Move those in, and name any that is left in your report's \"outside\".")


def record(repo, name) -> dict:
    """What `workdir.py handover` last said, or {}."""
    text = gitops.git(repo, "show", f"{_tracking(name)}:{FOLDER}/handover.json", check=False)
    try:
        found = json.loads(text or "{}")
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def restore(repo, name, path) -> dict:
    """The worker's `.athena/` in its new worktree, ignored there too: {files, skipped}. Only plain files come, by names inside it."""
    done = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", _tracking(name), FOLDER], stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=120)
    if done.returncode:
        raise gitops.GitError(f"{side_branch(name)} could not be read: {done.stderr.decode(errors='replace').strip()}")
    folder = Path(path) / FOLDER
    folder.mkdir(exist_ok=True)
    (folder / ".gitignore").write_text("*\n")
    files, skipped = [], []
    with tarfile.open(fileobj=io.BytesIO(done.stdout)) as packed:
        for member in packed.getmembers():
            at = PurePosixPath(member.name)
            if member.isdir() or (len(at.parts) == 2 and at.name in OWN):
                continue
            if not member.isfile() or at.is_absolute() or ".." in at.parts or at.parts[0] != FOLDER:
                skipped.append(member.name)
                continue
            target = Path(path) / at
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(packed.extractfile(member).read())
            target.chmod(0o755 if member.mode & 0o100 else 0o644)
            files.append(member.name)
    return {"files": files, "skipped": skipped}
