"""A cloud worker's work folder, from the Mac: `.athena/` in its checkout, the helper that keeps it, and what comes back at a handover.

The rule: every work item of a cloud worker stays inside its checkout, and what belongs in no PR goes in `.athena/` there. Claude
Code reads no settings of athena's in a cloud session (`--settings` with `--cloud` is dropped, and only a repo's own committed
`.claude/settings.json` is read), so the worker installs the guard itself, in its VM, from cloud/workdir.py.

A cloud worker has one branch, its own, and athena makes none beside it:

- Out to the VM goes only that helper, as a ref to the file itself (`refs/athena/workdir/<its hash>`): no branch, no commit, so no rule
  about either applies, and nothing of the work is in it. One per version of the file serves every worker of the repository.
- Back comes `.athena/`, at a handover alone, through the session: the VM's GitHub proxy lets it write to nothing but branches, so
  `workdir.py handover` prints the folder, packed, and `Returns` reads that from the session's events. No note is ever on GitHub.
"""
import base64
import hashlib
import io
import json
import lzma
import re
import shlex
import tarfile
from pathlib import Path, PurePosixPath

from athena.caps import _cloudevents
from athena.kernel import gitops, store

HELPER = store.ROOT / "cloud" / "workdir.py"
FOLDER = ".athena"
OWN = ("workdir.py", "worker.json", "started", "packed.json", "handover.json", ".gitignore")  # athena's own files there, cloud/workdir.py's list
REFS = "refs/athena/workdir/"
RUNNER_REFS = "refs/athena/runner/"
RECORD = "record.json"  # in what comes back, beside the folder
UNPACKED = 64 << 20  # the most a handover may unpack to; cloud/workdir.py packs at most half of it
_PART = re.compile(r"^ATHENA-HANDOVER (\w+) ([0-9a-f]{16}) (\d+)/(\d+) ([A-Za-z0-9+/=]+)$", re.M)


def helper_ref(repo, path=HELPER, under=REFS) -> str:
    """Where a file of athena's is on origin: named by its content, so what a worker was told to fetch never changes under it."""
    return under + gitops.git(repo, "hash-object", "--stdin", stdin=path.read_text())


def publish(repo, path=HELPER, under=REFS):
    """The helper, or another file, on origin for the VM to fetch. A file alone: nothing is committed."""
    ref = helper_ref(repo, path, under)
    if not gitops.git(repo, "ls-remote", "origin", ref, fetches=True, timeout=60):
        blob = gitops.git(repo, "hash-object", "-w", "--stdin", stdin=path.read_text())
        try:
            gitops.git(repo, "push", "--quiet", "origin", f"{blob}:{ref}", fetches=True)
        except gitops.GitError:  # another worker's launch put it there meanwhile, the same file by its name
            if not gitops.git(repo, "ls-remote", "origin", ref, fetches=True, timeout=60):
                raise


def setup_command(repo, name, branch, late=False) -> str:
    """What the worker runs in its checkout to have the folder, the helper, the guard, and the human's name on what it commits."""
    who = gitops.identity(repo)
    return (f"mkdir -p {FOLDER} && git fetch -q origin {helper_ref(repo)} && git cat-file blob FETCH_HEAD > {FOLDER}/workdir.py && "
            f"python3 {FOLDER}/workdir.py setup " + shlex.join(["--name", name, "--branch", branch, "--git-name", who["name"],
                                                                "--git-email", who["email"]]) + (" --late" if late else ""))


def rule(setup=None) -> str:
    """The rule as the worker's first message says it. `setup` is its `setup_command`; None when its machine has run that already."""
    start = (f"Before anything else, run this in the checkout: `{setup}`. It makes the folder and a hook that refuses writes outside, and "
             f"sets the name and email this checkout commits under, which are" if setup else
             "A hook refuses writes outside it. The name and email this checkout commits under are")
    return (f"Keep every work item (notes, reports, scripts, screenshots, research, drafts) inside your work folder, which is this "
            f"checkout. What belongs in no PR goes in `{FOLDER}/`, which git ignores, and never a secret. Only temporary files (/tmp) "
            f"and tool caches may be elsewhere. {start} your owner's: "
            f"commit as that, and don't change it. Before each report, run `python3 {FOLDER}/workdir.py outside`: it lists what was "
            f"written outside. Move those in, and name any that is left in your report's \"outside\".")


class Returns:
    """What the worker hands over under `nonce`, read from its session's events. `begin` before it is asked, `read` until it is there:
    (its record, `.athena/` as a tar), the newest that came whole, or None."""
    def __init__(self, session, nonce):
        self.nonce, self.reader = nonce, _cloudevents.Reader(session)
        self.after, self.parts, self.found, self.torn = None, {}, None, False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.reader.close()

    def begin(self):
        self.after = self.reader.page(limit=1)["last"]
        if not self.after:
            raise _cloudevents.EventsError("the session shows no events")

    def read(self):
        while True:
            page = self.reader.page(after=self.after, limit=1)  # one at a time: a page of more cuts each event shorter than a part
            for event in page["events"]:
                if event["kind"] in ("output", "error"):  # a handover it refuses exits 1, and its record says why
                    for part in _PART.finditer(event["text"]):
                        self._take(*part.groups())
            moved = page["last"] and page["last"] != self.after
            self.after = page["last"] or self.after
            if not (page["more"] and moved):
                return self.found

    def _take(self, nonce, digest, at, of, data):
        if nonce != self.nonce:
            return
        held = self.parts.setdefault(digest, {})
        held[int(at)] = data
        if len(held) < int(of):
            return
        whole = "".join(held[key] for key in sorted(held))
        if hashlib.sha256(whole.encode()).hexdigest()[:16] != digest:
            self.torn = True
            return
        try:
            self.found, self.torn = _unpack(whole), False
        except (ValueError, KeyError, EOFError, lzma.LZMAError, tarfile.TarError):
            self.torn = True


def _unpack(whole):
    unpacker = lzma.LZMADecompressor()
    packed = unpacker.decompress(base64.b64decode(whole), UNPACKED)
    if not unpacker.eof:
        raise ValueError("it unpacks to more than a handover may")
    with tarfile.open(fileobj=io.BytesIO(packed)) as tar:
        record = json.loads(tar.extractfile(RECORD).read())
    if not isinstance(record, dict):
        raise ValueError("its record is no record")
    return record, packed


def restore(packed, path) -> dict:
    """The worker's `.athena/` in its new worktree, ignored there too: {files, skipped}. Only plain files come, by names inside it."""
    folder = Path(path) / FOLDER
    folder.mkdir(exist_ok=True)
    (folder / ".gitignore").write_text("*\n")
    files, skipped = [], []
    with tarfile.open(fileobj=io.BytesIO(packed)) as tar:
        for member in tar.getmembers():
            at = PurePosixPath(member.name)
            if member.isdir() or member.name == RECORD or (len(at.parts) == 2 and at.name in OWN):
                continue
            if not member.isfile() or at.is_absolute() or ".." in at.parts or at.parts[0] != FOLDER:
                skipped.append(member.name)
                continue
            target = Path(path) / at
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(tar.extractfile(member).read())
            target.chmod(0o755 if member.mode & 0o100 else 0o644)
            files.append(member.name)
    return {"files": files, "skipped": skipped}
