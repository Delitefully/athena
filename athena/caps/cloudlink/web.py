"""HTTP for `cloud-link setup`: a credential goes to the host it is for and nowhere else, and never into an error's text."""
import hashlib
import json
import urllib.error
import urllib.request

from athena.cli import UserError
from athena.kernel import world


class WebError(UserError):
    pass


class _Stay(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the Authorization header to another host: it is an answer like any other here."""
    def redirect_request(self, *args, **kwargs):
        return None


def send(method, url, headers=None, body=None, timeout=30) -> tuple:
    """(status, headers with lowercase names, text). Any status is an answer; only no answer raises."""
    world.require("the cloud link's setup")
    request = urllib.request.Request(url, method=method, headers={"User-Agent": "athena", **(headers or {})},
                                     data=body.encode() if isinstance(body, str) else body)
    try:
        with urllib.request.build_opener(_Stay).open(request, timeout=timeout) as answer:
            return answer.status, {k.lower(): v for k, v in answer.headers.items()}, answer.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read().decode("utf-8", "replace")
    except (OSError, ValueError) as exc:
        raise WebError(f"no answer from {url.split('/')[2]}: {getattr(exc, 'reason', None) or type(exc).__name__}")


def get_json(url):
    status, _, text = send("GET", url)
    try:
        if status == 200:
            return json.loads(text)
    except ValueError:
        pass
    raise WebError(f"{url} answered {status}, not the list that was expected")


def download(url, target, sha256):
    """`url` in the file `target`, which is there only if its sha256 is the one given. No credential is sent, so redirects are fine."""
    world.require("the cloud link's setup")
    seen = hashlib.sha256()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "athena"}), timeout=60) as answer, open(target, "wb") as out:
            for block in iter(lambda: answer.read(1 << 20), b""):
                seen.update(block)
                out.write(block)
    except OSError as exc:
        raise WebError(f"{url} did not download: {getattr(exc, 'reason', None) or exc}")
    if seen.hexdigest() != sha256:
        target.unlink()
        raise WebError(f"{url} is not what its publisher lists: its sha256 is {seen.hexdigest()}, not {sha256}. Nothing was installed")
