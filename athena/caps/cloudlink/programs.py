"""`tailscale` and `tailscaled` for this Mac, without root and without the app.

Tailscale publishes no command-line build for macOS: its two Mac downloads are the app, and it sends whoever wants the programs alone to
its source (https://tailscale.com/kb/1065/macos-variants). So they are built here, at the release Tailscale's package server calls
stable, by `go install`, which checks every module against Go's public checksum database. A Mac without Go gets a copy from go.dev for
the build alone, its sha256 checked against the one listed there. All of it is in a temporary folder but the two programs."""
import os
import platform
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from athena.cli import UserError
from athena.caps.cloudlink import web

NAMES = ("tailscale", "tailscaled")
RELEASES = "https://pkgs.tailscale.com/stable/?mode=json"
GO_RELEASES = "https://go.dev/dl/?mode=json"
GO_FILES = "https://go.dev/dl/"
GO_SWITCHES = (1, 21)  # from here on Go fetches the newer toolchain a module asks for, by itself and checked the same way


class ProgramError(UserError):
    pass


def _run(argv, env=None, timeout=60) -> tuple:
    try:
        done = subprocess.run([str(part) for part in argv], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def version(where, run=_run):
    """The version both programs give, or None when either doesn't run. `where`: "" for PATH's, else their folder."""
    said = [run([os.path.join(where, name), flag]) for name, flag in zip(NAMES, ("version", "--version"))]
    return said[0][1].split("\n", 1)[0].strip() if all(code == 0 for code, _ in said) else None


def _go(tmp, say, run) -> str:
    found = shutil.which("go")
    if found:
        number = re.match(r"go(\d+)\.(\d+)", run([found, "env", "GOVERSION"])[1])
        if number and (int(number[1]), int(number[2])) >= GO_SWITCHES:
            return found
    cpu = "arm64" if platform.machine() == "arm64" else "amd64"
    release = next((r for r in web.get_json(GO_RELEASES) if r.get("stable")), {})
    archive = next((f for f in release.get("files") or [] if (f.get("os"), f.get("arch"), f.get("kind")) == ("darwin", cpu, "archive")), None)
    if not archive or not re.fullmatch(r"go[\w.]+\.darwin-\w+\.tar\.gz", archive["filename"]) or not re.fullmatch(r"[0-9a-f]{64}", archive["sha256"]):
        raise ProgramError("go.dev lists no Go for this Mac")
    say(f"fetching {release['version']} from go.dev for the build (about {int(archive.get('size') or 0) >> 20} MB, removed after)")
    target = Path(tmp) / archive["filename"]
    web.download(GO_FILES + archive["filename"], target, archive["sha256"])
    code, said = run(["/usr/bin/tar", "-xzf", target, "-C", tmp], timeout=300)
    if code != 0:
        raise ProgramError(f"Go could not be unpacked: {said.strip()[-200:]}")
    return os.path.join(tmp, "go", "bin", "go")


def install(into, say=print, run=_run) -> str:
    """Both programs built and put in the folder `into`; the version they give. Anything that fails leaves `into` as it was."""
    release = str(web.get_json(RELEASES).get("Version") or "")
    if not re.fullmatch(r"\d+\.\d+\.\d+", release):
        raise ProgramError(f"Tailscale's package server names no stable release ({release[:40]!r})")
    with tempfile.TemporaryDirectory(prefix="athena-tailscale-") as tmp:
        go = _go(tmp, say, run)
        made = os.path.join(tmp, "bin")
        env = {"PATH": "/usr/bin:/bin", "HOME": tmp, "TMPDIR": tmp, "GOENV": "off", "GOBIN": made, "GOPATH": os.path.join(tmp, "path"),
               "GOCACHE": os.path.join(tmp, "cache"), "GOFLAGS": "-modcacherw -trimpath", "GOTOOLCHAIN": "auto", "CGO_ENABLED": "0",
               "GOPROXY": "https://proxy.golang.org", "GOSUMDB": "sum.golang.org"}
        say(f"building Tailscale {release} from its source, which takes a minute or two")
        stamps = " ".join(f"-X tailscale.com/version.{name}Stamp={release}" for name in ("long", "short"))  # as Tailscale's build_dist.sh does
        code, said = run([go, "install", f"-ldflags={stamps}", *(f"tailscale.com/cmd/{name}@v{release}" for name in NAMES)], env=env, timeout=1800)
        if code != 0:
            raise ProgramError(f"Tailscale did not build: {said.strip()[-400:]}")
        given = version(made, run)
        if not given or not given.startswith(release):
            raise ProgramError(f"what was built says it is {given or 'nothing'}, not {release}: it was not installed")
        into = Path(into)
        into.mkdir(parents=True, exist_ok=True, mode=0o700)
        for name in NAMES:
            shutil.copy2(os.path.join(made, name), into / f".{name}.new")
        for name in NAMES:
            os.replace(into / f".{name}.new", into / name)
    return given
