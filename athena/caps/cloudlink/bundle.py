"""What a linked worker's Claude is given of this Mac, and what comes back of it.

- The home bundle, sent before its Claude starts: the human's CLAUDE.md, their skills, the plugins named in `rex.cloud_plugins`, athena's
  own worker plugin, which draws the progress band, their auto-mode rules, their status line (statusline.py), the project's notes, and the MCP servers of `rex.cloud_mcp_servers`. No credential goes: a file whose name or text reads
  as one is left out and named to HQ (a plugin's goes by its name alone: it is published code), and so is a server that holds one. Where a server needs a credential, the cloud environment's network
  secret adds it after the request has left the machine.
- Copies of other repositories, those of `rex.cloud_repos` and those its brief names: `git archive` of the default branch as origin has it,
  so nothing uncommitted, ignored or unpushed goes, and no history.
- At retire, its transcript with its notes and its `.athena/`, kept in the state folder under cloud-files/<name>/.
"""
import base64
import io
import json
import os
import re
import shlex
import subprocess
import tarfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from athena.caps.cloudlink import agent, statusline
from athena.kernel import caps, config, gitops, ledger, store

REPOS = "/root/Developer"
LARGEST = 8 << 20  # bytes of one file in the bundle
SEND_TIMEOUT, COPY_TIMEOUT, BACK_TIMEOUT = 180, 600, 120
JUNK = (*agent.CACHES, ".DS_Store", ".trash")
SECRET = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY|\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{30,}|gl(?:sa|c)_[\w=+/]{20,}|lin_(?:api|oauth)_\w{20,}"
                    r"|xox[a-z]-[\w-]{10,}|xapp-[\w-]{10,}|sk-[\w-]{20,}|tskey-[\w-]{10,}|AKIA[0-9A-Z]{16}|AIza[\w-]{35}|ya29\.[\w-]{20,}"
                    r"|eyJ[\w-]{10,}\.eyJ[\w-]{10,}\.)")
SECRET_KEY = re.compile(r"authorization|token|secret|passw|api[-_]?key|credential|cookie", re.I)
PREFACE = ("<!-- From athena: this is your owner's own CLAUDE.md, from their Mac. You run on a cloud machine, so what it says of that Mac's paths, "
           "apps, browser, sign-ins and worktrees does not hold here. The rest does. -->\n\n")


def claude_folder() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


# The home bundle


def has_secret(data) -> bool:
    return bool(SECRET.search(data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)))


def holds_credential(server) -> bool:
    """Whether an MCP server's entry carries one: by its shape, or by what its header, variable, option or URL parameter is called."""
    if has_secret(json.dumps(server)):
        return True
    for part in ("headers", "env"):
        if any(value and SECRET_KEY.search(key) for key, value in (server.get(part) or {}).items()):
            return True
    words = [str(word) for word in server.get("args") or []]
    for at, word in enumerate(words):
        name, parted, value = word.partition("=") if word.startswith("-") else word.partition(":")
        if SECRET_KEY.search(name) and (value.strip() if parted else word.startswith("-") and words[at + 1:]) and "//" not in name:
            return True
    for url in re.findall(r"[a-z][a-z0-9+.-]*://\S+", " ".join([str(server.get("url") or ""), *words])):
        parts = urlsplit(url)
        if "@" in parts.netloc or any(value and SECRET_KEY.search(key) for key, value in parse_qsl(parts.query)):
            return True
    return False


def mcp_servers() -> tuple:
    """(the servers a worker gets, why each other one is left out)."""
    given, left = config.rex("cloud_mcp_servers"), []
    servers = {}
    for name, server in (given.items() if isinstance(given, dict) else ()):
        if not isinstance(server, dict):
            left.append(f"MCP server {name}: it is no object")
        elif holds_credential(server):
            left.append(f"MCP server {name}: it holds a credential, which goes in the environment's network secrets instead")
        else:
            servers[name] = server
    return servers, left


def plugin_folders() -> tuple:
    """([(name, where Claude Code keeps it here)], the names that are not installed), for `rex.cloud_plugins`. A plugin is named as Claude
    Code names it, with its marketplace or without."""
    installed = store.read_dict(claude_folder() / "plugins" / "installed_plugins.json").get("plugins") or {}
    found, left = [], []
    for name in config.rex("cloud_plugins") or []:
        entries = [entry for key, every in installed.items() if name in (key, key.split("@")[0]) for entry in every or []
                   if os.path.isdir(entry.get("installPath") or "")]
        if entries:  # the human's own before a project's, then the newest
            best = max(entries, key=lambda entry: (entry.get("scope") == "user", str(entry.get("lastUpdated") or "")))
            found.append((name.split("@")[0], best["installPath"]))
        else:
            left.append(f"plugin {name}: not installed here")
    return found, left


def _add_folder(tar, root, at, left, checked=True):
    """A folder's plain files, and links that stay inside it. `checked`: a file whose text reads as a secret is left out."""
    top = os.path.realpath(root)
    for folder, dirs, files in os.walk(top):
        dirs[:] = sorted(d for d in dirs if d not in JUNK)
        for name in sorted(files):
            path = os.path.join(folder, name)
            inside = f"{at}/{os.path.relpath(path, top)}"
            if name in JUNK or not os.path.isfile(path) or not os.path.realpath(path).startswith(top + os.sep):
                continue
            if agent.secret_name(name):
                left.append(f"{inside}: reads as a secret by its name")
                continue
            if os.path.getsize(path) > LARGEST:
                left.append(f"{inside}: over {LARGEST >> 20} MB")
                continue
            data = Path(path).read_bytes()
            if checked and has_secret(data):
                left.append(f"{inside}: holds what reads as a secret")
                continue
            agent.add_file(tar, inside, data, os.access(path, os.X_OK))


def pack_home(repo=None) -> tuple:
    """(the home bundle, a gzipped tar that the runner's agent unpacks; what was left out of it, and why)."""
    here, left, out = claude_folder(), [], io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        orders = here / "CLAUDE.md"
        if orders.is_file():
            text = orders.read_text(errors="replace")
            if has_secret(text):
                left.append("CLAUDE.md: holds what reads as a secret")
            else:
                agent.add_file(tar, "claude/CLAUDE.md", (PREFACE + text).encode())
        skip = set(config.rex("cloud_skip_skills") or [])
        for skill in sorted((here / "skills").iterdir()) if (here / "skills").is_dir() else []:
            if skill.name not in skip and (skill / "SKILL.md").is_file():
                _add_folder(tar, skill, f"claude/skills/{skill.name}", left)
        plugins, missing = plugin_folders()
        left += missing
        for name, folder in plugins:
            _add_folder(tar, folder, f"plugins/{name}", left, checked=False)  # published code, whose examples read as keys
        if band := caps.get("progress"):  # as a local worker's launch has it, by --plugin-dir
            _add_folder(tar, band.PLUGIN, "plugins/athena-worker", left, checked=False)
        mine, settings = store.read_dict(here / "settings.json"), {}
        rules = mine.get("autoMode")
        if rules and has_secret(json.dumps(rules)):
            left.append("the auto-mode rules: they hold what reads as a secret")
        elif rules:
            settings["autoMode"] = rules
        try:
            line, more = statusline.of(mine, has_secret)
            if line:
                agent.add_file(tar, "statusline.sh", line.encode(), executable=True)
                settings["statusLine"] = more
        except (statusline.NotPortable, OSError, subprocess.TimeoutExpired) as exc:
            left.append(f"the status line: {exc}")
        if settings:
            agent.add_file(tar, "settings.json", json.dumps(settings).encode())
        notes = here / "projects" / agent.project_folder(str(repo)) / "memory" if repo else None
        if notes and notes.is_dir():
            _add_folder(tar, notes, "memory", left)
        servers, refused = mcp_servers()
        left += refused
        if servers:
            agent.add_file(tar, "mcp.json", json.dumps({"mcpServers": servers}, indent=1).encode())
    return out.getvalue(), left


def send(worker, link, node, setup_failed=()):
    """The bundle to a runner that has none, once, whoever asks: its window, `cloud-link ensure` and setup's probe may all do so at once. HQ
    hears what was left out, and what the machine's setup script could not install."""
    with store.locked(f"locks/cloudlink-home-{link.name}.lock"):
        _send(worker, link, node, setup_failed)


def _send(worker, link, node, setup_failed):
    from athena.caps import cloudlink
    ident = link.read().get("runner")
    if link.read().get("home") == ident:
        return
    try:
        packed, left = pack_home(worker.get("repo"))
    except OSError as exc:  # a file that went away or can't be read: the worker is not held up for it
        packed, left = None, [f"everything, as it could not be packed: {exc}"]
    code, said = (0, "") if packed is None else cloudlink.run_on(worker, ["python3", cloudlink.AGENT, "home"], input=base64.b64encode(packed).decode(), timeout=SEND_TIMEOUT, node=node)
    if code == 255:  # the connection: tried again with the window's next look
        raise cloudlink.LinkError(f"its home bundle did not get there: {said.strip()[-200:]}")
    with link._state() as state:
        state["home"] = ident
    if code != 0:
        link.to_hq(f"cloud worker {link.name} starts without its home bundle, as its machine did not take it: {said.strip()[-200:]}")
    elif left:
        link.to_hq(f"cloud worker {link.name}'s home bundle left out: {'; '.join(left[:12])}{f'; and {len(left) - 12} more' if left[12:] else ''}")
    if setup_failed:
        link.to_hq(f"cloud worker {link.name}'s machine was set up without: {cloudlink.plain('; '.join(map(str, setup_failed)))[:600]}. Its logs are in "
                   "/var/log/athena-setup there")


# Copies of other repositories


def _named_in(text, folder, root) -> bool:
    """Whether a brief names this checkout: by its path here or there, or as owner/name."""
    name = re.escape(folder.name)
    if folder.name not in text:
        return False
    home = str(Path.home())
    roots = {str(root), REPOS, *([f"{short}{str(root)[len(home):]}" for short in ("~", "$HOME")] if str(root).startswith(home + os.sep) else [])}
    if re.search(rf"(?:{'|'.join(map(re.escape, sorted(roots)))})/{name}(?![\w-]|\.\w)", text):
        return True
    slug = gitops.github_slug(folder)
    return bool(slug and re.search(rf"(?<![\w./-]){re.escape(slug)}(?![\w-]|\.\w)", text, re.I))


def repos_for(worker) -> tuple:
    """([the checkouts here whose copies the worker gets], what of `rex.cloud_repos` is no checkout): that list, then those its brief names."""
    root, own = config.path("projects_dir"), Path(worker.get("repo") or "/").resolve()
    found, left = [], []
    for given in config.rex("cloud_repos") or []:
        folder = Path(os.path.expanduser(str(given)))
        folder = folder if folder.is_absolute() else root / folder
        (found if (folder / ".git").exists() else left).append(folder)
    try:
        brief = store.path("briefs", f"{worker['name']}.md").read_text()
    except OSError:
        brief = ""
    if brief and root.is_dir():
        found += [folder for folder in sorted(root.iterdir()) if (folder / ".git").exists() and _named_in(brief, folder, root)]
    out = []
    for folder in found:
        folder = folder.resolve()
        if folder != own and folder not in out and re.fullmatch(r"[\w.-]+", folder.name) and folder.name.strip("."):
            out.append(folder)
    return out, [f"{folder.name}: no checkout of it here" for folder in left]


def copy_repo(worker, folder, node) -> tuple:
    """(whether the runner was reached, why the copy is not there or ""): origin's default branch, by `git archive`, over athena's own SSH. It
    takes the name only when all of it is there."""
    from athena.caps import cloudlink
    with_old = ""
    try:
        gitops.git(folder, "fetch", "--quiet", "origin", fetches=True)
    except gitops.GitError as exc:
        with_old = f" (not fetched first: {exc})"
    ref, name = f"origin/{gitops.default_branch(folder)}", shlex.quote(folder.name)
    take = (f"set -e; mkdir -p {REPOS}; cd {REPOS}; rm -rf .new-{name}; mkdir .new-{name}; tar xzf - -C .new-{name}; chmod -R a-w .new-{name}; "
            f"rm -rf {name}; mv .new-{name} {name}")
    packed = subprocess.Popen(["git", "-C", str(folder), "archive", "--format=tar.gz", ref], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE)
    try:
        done = subprocess.run(cloudlink.ssh_argv(node, ["sh", "-c", take]), stdin=packed.stdout, capture_output=True, text=True, errors="replace",
                              timeout=COPY_TIMEOUT)
        code, said = done.returncode, done.stderr or done.stdout
    except (OSError, subprocess.TimeoutExpired) as exc:
        code, said = 255, str(exc)
    finally:
        packed.stdout.close()
        if code == 255:
            packed.kill()
        why = packed.stderr.read().decode("utf-8", "replace")
        packed.stderr.close()
        packed.wait()
    if packed.returncode and code != 255:
        return True, f"{folder.name}: git archive {ref} failed: {why.strip()[-160:]}{with_old}"
    return code != 255, f"{folder.name}: {said.strip()[-160:] or f'exit {code}'}" if code else ""


def copy_repos(worker, link, node, folders, left=()):
    """Every copy, one after another, and HQ told of those that are not there. Noted as done once the runner had its chance at each."""
    with store.locked(f"locks/cloudlink-repos-{link.name}.lock", blocking=False) as mine:
        ident = link.read().get("runner")
        if not mine or link.read().get("repos") == ident:
            return
        failed = list(left)
        for folder in folders:
            reached, why = copy_repo(worker, folder, node)
            if not reached:  # again with the window's next look
                return
            failed += [why] if why else []
        with link._state() as state:
            state["repos"] = ident
        if failed:
            link.to_hq(f"cloud worker {link.name} has no copy of these repositories: {'; '.join(failed)[:600]}")


def start_copies(worker, link, node):
    """Beside its window's opening, which waits for none of it: the thread, or None when there is nothing to copy."""
    if link.read().get("repos") == link.read().get("runner"):
        return None
    folders, left = repos_for(worker)
    if not folders and not left:
        return None
    thread = threading.Thread(target=copy_repos, args=(worker, link, node, folders, left))  # no daemon: `cloud-link ensure` ends after it
    thread.start()
    return thread


# What comes back


def kept_folder(name) -> Path:
    if not store.valid_name(name):
        raise ValueError(f"{name!r} names no worker")
    return store.ensure("cloud-files", name)


def bring_back(name, worker) -> str:
    """At retire, before the machine is let go: where its transcript and work folder now are, or why they are not here."""
    from athena.caps import cloudlink
    code, said = cloudlink.run_on(worker, ["python3", cloudlink.AGENT, "pack"], timeout=BACK_TIMEOUT)
    if code != 0:
        return f"its transcript and work folder could not be copied here ({said.strip()[-120:]})"
    try:
        target = kept_folder(name) / time.strftime("retired-%Y%m%d-%H%M%S")
        left = agent.unpack(base64.b64decode(said), str(target))
    except Exception as exc:  # whatever a damaged archive does: the machine is let go all the same
        return f"its transcript and work folder could not be read ({type(exc).__name__}: {exc})"
    ledger.append("update", name, cloud_kept=str(target))
    return f"its transcript and work folder are in {target}" + (f" ({len(left)} entries left out)" if left else "")
