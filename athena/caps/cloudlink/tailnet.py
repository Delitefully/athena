"""Tailscale's API (https://tailscale.com/api), as far as `cloud-link setup` needs it: the policy file, and OAuth clients. The
credential is the owner's, for one run: held here in memory, sent to api.tailscale.com only, never stored, printed or in an error."""
import json
import re
from urllib.parse import urlencode

from athena.cli import UserError
from athena.caps.cloudlink import web

API = "https://api.tailscale.com/api/v2"
KEYS_PAGE = "https://login.tailscale.com/admin/settings/keys"
CLIENTS_PAGE = "https://login.tailscale.com/admin/settings/trust-credentials"
POLICY_PAGE = "https://login.tailscale.com/admin/acls/file"
CLIENT_SECRET = re.compile(r"tskey-client-([A-Za-z0-9]+)-[A-Za-z0-9]+(?:\?\S*)?")  # options may follow a question mark


class TailnetError(UserError):
    pass


def client_id(secret):
    """An OAuth client's id, which its secret names, or None for what isn't one."""
    found = CLIENT_SECRET.fullmatch(secret or "")
    return found[1] if found else None


class Tailnet:
    def __init__(self, credential, send=None):
        self._send = send or web.send
        self._secrets = [credential]
        self._token = credential
        if client_id(credential):  # an OAuth client's secret: it stands for a token good for an hour
            status, _, text = self._send("POST", f"{API}/oauth/token", {"Content-Type": "application/x-www-form-urlencoded"},
                                         urlencode({"client_id": client_id(credential), "client_secret": credential}))
            self._token = (_json(text) or {}).get("access_token")
            if status != 200 or not self._token:
                raise TailnetError(f"Tailscale did not take that OAuth client ({status}): {self._said(text)}")
            self._secrets.append(self._token)

    def _said(self, text) -> str:
        said = (_json(text) or {}).get("message") or (text or "").strip()[:200] or "no reason given"
        for secret in self._secrets:
            said = said.replace(secret, "…") if secret else said
        return said

    def _ask(self, method, path, what, scope, headers=None, body=None, also=()):
        status, got, text = self._send(method, f"{API}/tailnet/-/{path}", {"Authorization": f"Bearer {self._token}", **(headers or {})}, body)
        if status == 401:
            raise TailnetError(f"Tailscale did not take the credential to {what}: it is wrong, revoked or expired ({self._said(text)})")
        if status == 403:
            raise TailnetError(f"the credential may not {what}: an OAuth client needs the scope {scope}, and an access token an owner or "
                               f"admin ({self._said(text)})")
        if status != 200 and status not in also:
            raise TailnetError(f"Tailscale would not {what} ({status}): {self._said(text)}")
        return status, got, text

    def policy(self) -> tuple:
        """(the policy file as it is written, comments and all, its ETag)."""
        _, headers, text = self._ask("GET", "acl", "read the policy", "policy_file:read", {"Accept": "application/hujson"})
        if not headers.get("etag"):
            raise TailnetError("Tailscale gave the policy without its ETag, so a change could overwrite someone else's")
        return text, headers["etag"]

    def validate(self, text) -> str:
        """Tailscale's own check of a policy, its tests run, nothing written. It answers 200 either way: a fault is in the body. Returns what
        it only warns of, or ""; writing the policy has it checked once more."""
        _, _, said = self._ask("POST", "acl/validate", "check the policy", "policy_file:read", {"Content-Type": "application/hujson"}, text)
        found = _json(said)
        if said.strip() and (not isinstance(found, dict) or found.get("message") or found.get("data")):
            detail = json.dumps(found["data"])[:600] if isinstance(found, dict) and found.get("data") else ""
            if isinstance(found, dict) and str(found.get("message")).startswith("warning") and '"errors"' not in json.dumps(found):
                return f"{self._said(said)} {detail}".rstrip()
            raise TailnetError(f"Tailscale refuses the changed policy, so it was not written: {self._said(said)} {detail}".rstrip())
        return ""

    def write(self, text, etag):
        status, _, said = self._ask("POST", "acl", "write the policy", "policy_file", {
            "Content-Type": "application/hujson", "Accept": "application/hujson", "If-Match": etag}, text, also=(412,))
        if status == 412:
            raise TailnetError("the policy was changed by someone else while you looked at the diff, so nothing was written: run this again")

    def clients(self) -> list:
        """The tailnet's OAuth clients that still work: each one's id, tags and scopes, never a secret."""
        _, _, text = self._ask("GET", "keys?all=true", "list the OAuth clients", "oauth_keys:read")
        return [key for key in (_json(text) or {}).get("keys") or [] if isinstance(key, dict) and key.get("keyType") == "client"
                and not key.get("invalid") and not key.get("revoked")]

    def make_client(self, tag, description) -> tuple:
        """(id, secret) of a new OAuth client that can only make auth keys for `tag`. Tailscale shows the secret this once."""
        _, _, text = self._ask("POST", "keys", f"make an OAuth client for {tag}", "oauth_keys", {"Content-Type": "application/json"},
                               json.dumps({"keyType": "client", "description": description, "scopes": ["auth_keys"], "tags": [tag]}))
        made = _json(text) or {}
        if not made.get("id") or not made.get("key"):
            raise TailnetError(f"Tailscale answered without the new OAuth client's secret: see {CLIENTS_PAGE}")
        self._secrets.append(made["key"])
        return made["id"], made["key"]


def _json(text):
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None
