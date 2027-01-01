"""The Claude Code cloud environment, as far as it can be reached from here.

Undocumented: Claude Code's own CLI lists an account's environments and makes its first one with the two calls below, with your Claude Code
sign-in, and no page describes them. They can change or stop at any time, so whatever they don't answer as expected is left to the
person at claude.ai/code. The CLI has no call that edits an environment or adds a network secret, so there is none here either.

The sign-in is read from where Claude Code keeps it, for one run, sent to api.anthropic.com only, and never stored or printed."""
import getpass
import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

from athena.cli import UserError
from athena.caps.cloudlink import web
from athena.kernel import world

API = "https://api.anthropic.com/v1/environment_providers"
NAME = "athena-cloud"
HOSTS = ("tailscale.com", "*.tailscale.com", "*.tailscale.io")
SCRIPT = Path(__file__).with_name("setup.sh")


class CloudEnvironmentError(UserError):
    pass


def claude_json() -> Path:
    """Claude Code's own config on this Mac."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()) / ".claude.json"


def keychain() -> dict:
    """All that Claude Code keeps in this Mac's keychain: its own sign-in, and those to MCP servers."""
    place = os.environ.get("CLAUDE_CONFIG_DIR")
    service = "Claude Code-credentials" + (f"-{hashlib.sha256(place.encode()).hexdigest()[:8]}" if place else "")
    return json.loads(world.run("security", "find-generic-password", "-a", os.environ.get("USER") or getpass.getuser(), "-s", service, "-w", timeout=30).stdout)


def sign_in() -> dict:
    """{"token", "organization"} of this Mac's Claude Code, and "device", its trusted device token, where it has one. Never refreshed
    here: that is Claude Code's to do."""
    try:
        stored = keychain()
        held = stored["claudeAiOauth"]
        account = json.loads(claude_json().read_text())["oauthAccount"]
        out = {"token": held["accessToken"], "organization": account["organizationUuid"]}
        if stored.get("trustedDeviceToken"):
            out["device"] = stored["trustedDeviceToken"]
        ends = float(held.get("expiresAt") or 0) / 1000
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise CloudEnvironmentError("Claude Code is not signed in here with a claude.ai account")
    if ends and ends < time.time():
        raise CloudEnvironmentError("Claude Code's sign-in here has run out: open `claude` once, which renews it")
    return out


def headers(who) -> dict:
    """What the CLI sends with its calls about cloud environments and cloud sessions."""
    return {"Authorization": f"Bearer {who['token']}", "Content-Type": "application/json", "anthropic-version": "2023-06-01",
            "anthropic-beta": "ccr-byoc-2025-07-29", "x-organization-uuid": who["organization"]}


def _ask(who, method, path="", body=None, send=None):
    status, _, text = (send or web.send)(method, API + path, headers(who), None if body is None else json.dumps(body))
    try:
        found = json.loads(text)
    except ValueError:
        found = None
    if status not in (200, 201) or not isinstance(found, dict):
        raise CloudEnvironmentError(f"Claude Code's service answered {status}{'' if found else ', with nothing athena can read'}")
    return found


def listed(who, send=None) -> list:
    found = _ask(who, "GET", send=send).get("environments")
    if not isinstance(found, list):
        raise CloudEnvironmentError("Claude Code's service gave no list of environments")
    return [one for one in found if isinstance(one, dict)]


def make(who, script, send=None) -> str:
    """The id of a new environment with everything but its network secret. The fields are the ones the CLI sends for its own first one."""
    made = _ask(who, "POST", "/cloud/create", {
        "name": NAME, "kind": "anthropic_cloud", "description": "athena's linked cloud workers",
        "config": {"environment_type": "anthropic", "cwd": "/home/user", "init_script": script, "environment": {},
                   "languages": [{"name": "python", "version": "3.11"}, {"name": "node", "version": "20"}],
                   "network_config": {"allowed_hosts": list(HOSTS), "allow_default_hosts": True}}}, send)
    if not str(made.get("environment_id") or "").startswith("env_"):
        raise CloudEnvironmentError("Claude Code's service made no environment that it named")
    return made["environment_id"]


def _text(script) -> str:
    """A script as it compares: a text field may trim its ends or change its line ends."""
    return script.replace("\r\n", "\n").strip()


def compare(one, script) -> dict:
    """{"script" and "network": "ok", "differs" or None for what the answer doesn't say} of an environment that was read back."""
    config = one.get("config") if isinstance(one.get("config"), dict) else {}
    network = config.get("network_config") if isinstance(config.get("network_config"), dict) else {}
    held, hosts = config.get("init_script"), network.get("allowed_hosts")
    if "init_script" in config and held is None:
        held = ""
    return {"script": None if not isinstance(held, str) else "ok" if _text(held) == _text(script) else "differs",
            "network": None if not isinstance(hosts, list) else "ok" if "*" in hosts or set(HOSTS) <= set(hosts) else "differs"}
