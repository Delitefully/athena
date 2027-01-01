"""`athena cloud-link setup`: everything a linked cloud worker needs, looked at step by step and put right, and then proved with one.

Every step looks first and says "ok, already" or what it will change, so it can be run again at any time; `--check` only looks. What
can be changed is asked about before it is, and a step that can't go on stops the command and is named.

By hand, because no service lets a program do it: the one Tailscale credential this run uses, the network secret of the cloud
environment, and a newer setup.sh in an environment that exists. For those two the text is put on the clipboard, one after the other."""
import base64
import contextlib
import difflib
import getpass
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from athena.cli import UserError
from athena.caps import cloudlink
from athena.caps.cloudlink import environment, policy, programs, tailnet
from athena.kernel import caps, config, gitops, lab, ledger, world
from athena.kernel.backend import BackendError

TOKEN = "TAILSCALE_API_KEY"  # the name Tailscale's own tools read it from
CODE_PAGE = "https://claude.ai/code"
NEEDS_TOKEN = "needs a bootstrap token"
PROBE_LIMIT = cloudlink.NEVER_AFTER  # an environment whose script is new builds its image first
PROBE_TASK = "This only checks that a cloud worker starts. Reply with the one word: ready. Change nothing, run nothing and push nothing."


class SetupError(UserError):
    pass


class Console:
    """What is said and asked. A question nobody is there to answer is a no."""

    def __init__(self, yes=False):
        self.yes = yes

    def say(self, text=""):
        print(text, flush=True)

    def _read(self, question) -> str:
        if not sys.stdin.isatty():
            raise SetupError("this needs an answer from you: run it in a terminal")
        try:
            return input(question).strip()
        except EOFError:
            raise SetupError("stopped: no answer")

    def agree(self, question) -> bool:
        if self.yes:
            self.say(f"{question} yes (--yes)")
            return True
        return self._read(f"{question} Type yes to go on: ").lower() == "yes"

    def line(self, question) -> str:
        return self._read(question)

    def hidden(self, question) -> str:
        if not sys.stdin.isatty():  # getpass would read it from a pipe and show it
            raise SetupError(f"this needs a credential from you: run it in a terminal, or set {TOKEN}")
        try:
            return getpass.getpass(question).strip()
        except EOFError:
            raise SetupError("stopped: no answer")


class Clipboard:
    """The Mac's clipboard, lent for a moment: the text that was on it comes back (a picture or a file does not), unless something else was copied meanwhile."""

    def __init__(self):
        self.before = self.ours = None

    @staticmethod
    def _run(tool, data=None) -> bytes:
        world.require("the clipboard")
        try:
            return subprocess.run([f"/usr/bin/{tool}"], input=data, capture_output=True, timeout=10, check=True,
                                  env={**os.environ, "LC_ALL": "en_US.UTF-8"}).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            raise SetupError(f"the clipboard can't be used: {type(exc).__name__}")

    def __enter__(self):
        self.before = self._run("pbpaste")
        return self

    def put(self, text):
        self.ours = text.encode()
        self._run("pbcopy", self.ours)

    def __exit__(self, *exc):
        if self.ours is not None and self._run("pbpaste") == self.ours:
            self._run("pbcopy", self.before)
        return False


def write_secret(target, secret):
    """In a file that was never readable by anyone else, not for a moment."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = target.with_name(f".{target.name}.{os.getpid()}")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        out.write(secret + "\n")
    os.replace(tmp, target)


class Setup:
    def __init__(self, check=False, console=None, probe=True, probe_repo=None, claude=True, net=None):
        self.check, self.console = check, console or Console()
        self.say = self.console.say
        self.probe_wanted, self.probe_repo, self.claude = probe, probe_repo, claude
        self.net = net
        self.given = os.environ.pop(TOKEN, None)  # out of the environment before any program starts: each would inherit it
        self.made_environment = self.made_by_hand = False
        self.wrong, self.unchecked = [], []  # what --check found to do, and what it could not look at

    # What a step says

    def ok(self, text):
        self.say(f"  ok, already: {text}")

    def did(self, text):
        self.say(f"  done: {text}")

    def unseen(self, text):
        self.unchecked.append(text)
        self.say(f"  not checked: {text}")

    def change(self, text, question=None) -> bool:
        """Something to put right. With --check it is only told. Else it is asked about, when there is a question, and a no stops here."""
        self.say(f"  {'to do' if self.check else 'will change'}: {text}")
        if self.check:
            self.wrong.append(text)
            return False
        if question and not self.console.agree(f"  {question}"):
            raise SetupError("you said no, so nothing was changed here")
        return True

    def run(self) -> int:
        steps = [("Tailscale's programs", self.programs), ("the tailnet's rules", self.rules), ("athena's own credential", self.credential),
                 ("athena's node on the tailnet", self.node), ("the cloud environment", self.environment)]
        if self.probe_wanted and not self.check:
            steps.append(("a throwaway worker", self.probe))
        for at, (name, step) in enumerate(steps, 1):
            self.say(f"{at}. {name}")
            try:
                step()
            except (UserError, gitops.GitError, BackendError, lab.Refused, OSError) as exc:
                if self.check:
                    self.wrong.append(name)
                    self.say(f"  failed: {exc}")
                    continue
                raise SetupError(f"cloud-link setup stopped at step {at}, {name}: {exc}")
        if self.check:
            self.say(f"\nNothing was changed. {len(self.wrong)} to do, {len(self.unchecked)} not checked."
                     + (" `athena cloud-link setup` does it." if self.wrong else ""))
            return 1 if self.wrong else 0
        self.say()
        if self.net:
            self.say(f"The Tailscale credential was used for this run only and is kept nowhere. If you made it for this, revoke it: {tailnet.KEYS_PAGE}")
        self.say("The link is set up: `athena spawn --cloud` now gives a worker its terminal here." if not self.unchecked else
                 f"Nothing is left to do that could be seen from here; {len(self.unchecked)} not checked above.")
        return 0

    # 1. The programs

    def programs(self):
        own = cloudlink.programs_dir()  # first, as what uses the link takes them first
        found = programs.version(str(own)) if own.exists() else None
        if found:
            return self.ok(f"tailscale and tailscaled {found}, athena's own in {own}")
        found = None if own.exists() else programs.version("")
        if found:
            return self.ok(f"tailscale and tailscaled {found}, on your PATH")
        if self.change(f"there is no `tailscaled` with its `tailscale` here. athena builds both from Tailscale's source into {own}: no root, no "
                       "app, nothing outside that folder. Or stop here, run `brew install --formula tailscale`, and run this again",
                       "Build them now?"):
            self.did(f"tailscale and tailscaled {programs.install(own, lambda text: self.say(f'  {text}'))} are in {own}")

    # 2. The tailnet

    def tailnet(self):
        """Tailscale's API for this run, or None without a credential: the one in the environment, else one asked for, once. --check uses
        the one in the environment, to read, and asks for none."""
        if self.net is None:
            given, self.given = self.given, None
            if not given and not self.check:
                self.say(f"  athena needs one Tailscale credential for this run, and keeps it nowhere. Make an API access token at {tailnet.KEYS_PAGE}\n"
                         "  (Generate access token; 1 day is enough) as an owner or admin of the tailnet. An OAuth client's secret does too, with\n"
                         "  the scopes policy_file and oauth_keys.")
                given = self.console.hidden("  Paste it here, it is not shown (Enter to go on without): ")
            self.net = tailnet.Tailnet(given) if given else False
        return self.net or None

    def rules(self):
        net = self.tailnet()
        if not net:
            self.unseen(f"the access rules: {NEEDS_TOKEN}" + ("" if self.check else f". By hand: {tailnet.POLICY_PAGE}, as docs/commands.md has them"))
            return
        before, etag = net.policy()
        after, changes, notes = policy.merge(before)
        if not changes:
            return self.ok("the policy has the tags, the grant, the SSH rule and the test, and no rule's source covers the runners")
        for line in changes:
            self.say(f"  - {line}")
        for line in difflib.unified_diff(before.splitlines(), after.splitlines(), "the policy now", "with athena's rules", lineterm="", n=1):
            self.say(f"    {line}")
        for line in notes:
            self.say(f"  note: {line}")
        if not self.check:
            warned = net.validate(after)
            self.say("  Tailscale checked it, and its tests pass." + (f" It warns: {warned}" if warned else ""))
        if self.change("the tailnet's policy, as above", "Write it?"):
            net.write(after, etag)
            if policy.merge(net.policy()[0])[1]:
                raise SetupError("the policy was written, and read back it still lacks some of this")
            self.did("the policy is written")

    def _client(self, tag, description) -> str:
        """The secret of a new OAuth client for `tag`, made through the API, or by the person."""
        net = self.tailnet()
        if net:
            try:
                return net.make_client(tag, description)[1]
            except tailnet.TailnetError as exc:
                self.say(f"  {exc}")
        self.say(f"  By hand: {tailnet.CLIENTS_PAGE}, Credential, OAuth, scope Auth Keys: Write (auth_keys), tag {tag}, Generate credential.")
        given = self.console.hidden("  Paste its client secret here (tskey-client-…), it is not shown: ")
        if not tailnet.client_id(given):
            raise SetupError("that is not an OAuth client's secret")
        return given

    # 3. and 4. athena's own end

    def credential(self):
        target = cloudlink.secret_file()
        secret = target.read_text().strip() if target.exists() else None
        if secret is not None and target.stat().st_mode & 0o077:
            if self.change(f"{target} can be read by others: its mode becomes 0600"):
                target.chmod(0o600)
        known = tailnet.client_id(secret)
        if known:
            net = self.tailnet()
            if not net:
                self.ok(f"an OAuth client's secret in {target}")
                return self.unseen(f"whether Tailscale still takes it: {NEEDS_TOKEN}")
            client = next((one for one in net.clients() if one.get("id") == known), None)
            if client and cloudlink.TAG_HQ in (client.get("tags") or [cloudlink.TAG_HQ]):
                return self.ok(f"the OAuth client {known} for {cloudlink.TAG_HQ}, its secret in {target}")
        why = ("holds the secret of an OAuth client the tailnet does not have for this tag" if known else
               "holds no OAuth client's secret" if secret is not None else "is not there")
        if self.change(f"{target} {why}: a new OAuth client that can only make keys for {cloudlink.TAG_HQ}, its secret in that file, mode 0600",
                       "Make it?"):
            write_secret(target, self._client(cloudlink.TAG_HQ, "athena hq"))
            self.did(f"{target} holds it")

    def node(self):
        now = None
        if cloudlink.run_dir(create=False).exists():  # looking makes no folder
            with contextlib.suppress(cloudlink.LinkError):
                now = cloudlink.status()
        if now and now.get("BackendState") == "Running":
            return self.ok(f"up as {(now.get('Self') or {}).get('HostName')}")
        if self.change("athena's own node is not up: it joins the tailnet, and takes no connection from anyone"):
            cloudlink.rise()
            self.did("it is up")

    # 5. The environment

    def environment(self):
        script = environment.SCRIPT.read_text()
        wanted = cloudlink.link_environment()
        every, why = self._environments()
        if not wanted:
            wanted = self._new_environment(script, every, why)
            if not wanted:  # --check
                return
            every, why = self._environments()
        else:
            self.ok(f"rex.cloud_link_environment is {wanted}")
        found = {"script": None, "network": None}
        if every is not None:
            one = next((one for one in every if one.get("environment_id") == wanted), None)
            if not one:
                raise SetupError(f"{wanted} (rex.cloud_link_environment) is not among your Claude Code environments")
            found = environment.compare(one, script)
        else:
            self.unseen(f"the environment itself: {why}")
        if found["network"] == "ok":
            self.ok("its network lets the VM reach Tailscale")
        elif found["network"] == "differs" or self._unproved(wanted, found):
            self._by_hand("its network access", ["Network access: Limited, and in Allowed domains, a line each: " + ", ".join(environment.HOSTS)])
        elif every is not None:
            self.unseen("its network access: Claude Code's service does not say")
        self._secret(wanted)
        self._script(wanted, script, found["script"], self._unproved(wanted, found))

    def _unproved(self, wanted, found) -> bool:
        """An environment whose settings nothing vouches for: the service doesn't say them (it lists an environment without them, as seen in
        December 2026), this run didn't send them, and no worker ever joined the tailnet from there. Each is gone through by hand."""
        return not self.check and not self.made_environment and None in found.values() and not cloudlink.has_joined(wanted)

    def _environments(self) -> tuple:
        """(every environment of the account, None) or (None, why they can't be read)."""
        if not self.claude:
            return None, "--no-claude-sign-in"
        try:
            return environment.listed(environment.sign_in()), None
        except (UserError, world.Off) as exc:
            return None, str(exc)

    def _new_environment(self, script, every, why):
        there = next((one for one in every or [] if one.get("name") == environment.NAME and one.get("kind") == "anthropic_cloud"), None)
        if there:
            found = there.get("environment_id")
            if not self.change(f"rex.cloud_link_environment is not set, and your environment {environment.NAME} ({found}) is there", "Use that one?"):
                return None
        else:
            found = None
            if not self.change(f"no cloud environment is set: a new one, {environment.NAME}, with athena's setup script and Tailscale's hosts allowed",
                               "Make it?"):
                return None
            if every is not None:
                try:
                    found = environment.make(environment.sign_in(), script)
                    self.made_environment = True
                    self.did(f"the environment {found} is there")
                except UserError as exc:  # its answer may have been lost, and the environment not
                    why, again = str(exc), self._environments()[0]
                    found = next((one.get("environment_id") for one in again or [] if one.get("name") == environment.NAME), None)
                    self.made_environment = bool(found)
            if not found:
                self.say(f"  It could not be made from here ({why}).")
                self._open(CODE_PAGE)
                self.say(f"  By hand, at {CODE_PAGE}: the first control under the message box, New environment, name {environment.NAME}, Add environment.\n"
                         "  Then `claude`, /remote-env: its row shows the id.")
                found = self.console.line("  The environment's id (env_…): ")
                if not re.fullmatch(r"env_[A-Za-z0-9]+", found):
                    raise SetupError("that is not an environment's id")
                self.made_by_hand = True
        config.update_rex(lambda rex: rex.update(cloud_link_environment=found))
        self.did(f"rex.cloud_link_environment is {found}")
        return found

    def _open(self, url):
        cloud = caps.get("cloud")
        if cloud:
            self.say("  " + cloud.open_link(url))

    def _by_hand(self, what, lines, paste=None) -> bool:
        """A setting only the person can change, in the environment's own dialog. `paste`: a function that gives what goes on the clipboard."""
        if not self.change(f"{what}, by hand: Claude Code lets no program edit an environment"):
            return False
        self.say(f"  At {CODE_PAGE}: the first control under the message box, then the settings icon on the environment's row.")
        for line in lines:
            self.say(f"  - {line}")
        if paste is None:
            self.console.line("  Enter when it is saved: ")
            return True
        with Clipboard() as clipboard:  # works, before anything is made to go on it
            self.console.line("  Enter to put it on your clipboard: ")
            clipboard.put(paste())
            self._open(CODE_PAGE)
            self.console.line("  Paste it there and save, then Enter (your own clipboard comes back): ")
        return True

    def _secret(self, wanted):
        if not self.made_environment and cloudlink.has_joined(wanted):
            return self.ok("its network secret: a worker there has joined the tailnet with it")
        if self.check:
            return self.unseen("its network secret: it can't be read back, and no worker there has joined the tailnet yet")
        if not self.made_environment and not self.made_by_hand:
            self.say("  Its network secret can't be read back.")
            if self.console.line(f"  Has {wanted} a network secret for api.tailscale.com already? Type yes if so: ").lower() == "yes":
                return self.ok("its network secret, as you say; the throwaway worker proves it")

        def value():
            if not self.console.agree(f"  It is a new OAuth client that can only make keys for {cloudlink.TAG_RUNNER}. Make it?"):
                raise SetupError("you said no, so the environment has no network secret")
            secret = self._client(cloudlink.TAG_RUNNER, "athena cloud runners")
            return base64.b64encode(f"{tailnet.client_id(secret)}:{secret}".encode()).decode()
        self._by_hand("its network secret, which makes the runners' join keys and is kept only there", [
            "Network secrets, Add secret. Secret type: the one for a request header. Allowed websites: api.tailscale.com",
            "Path, if the form has one: /api/v2/oauth/token",
            "Header name: Authorization. Prefix: Basic. Value: what is on your clipboard after the next Enter"], value)

    def _script(self, wanted, script, read, unproved):
        """`read`: what the service said of the script, or None; then the last worker there is asked."""
        old = cloudlink.script_is_old(wanted)
        if read == "ok" and old and not self.check:  # pasted since its last worker: doctor need not wait for the next one
            cloudlink.note_script(wanted, cloudlink.script_version(), time.time())
        if read == "ok" or read is None and old is False:
            return self.ok("its setup script is this athena's")
        if read is None and old is None and not unproved:
            return self.unseen("its setup script: no worker there has said which one it ran. The next one does, and athena doctor tells")
        if self._by_hand("its setup script, which is not this athena's", ["Setup script: all of it, replaced with what is on your clipboard after the next Enter"],
                         lambda: script):
            cloudlink.note_script(wanted, cloudlink.script_version(), time.time())

    # 6. The proof

    def probe(self):
        repo = Path(self.probe_repo or ".").expanduser()
        slug = gitops.github_slug(repo) if gitops.ok(repo, "rev-parse", "--git-dir") else None
        if not slug:
            raise SetupError(f"{repo.resolve()} is no checkout of a GitHub repository, which a cloud worker needs: name one with --probe-repo, or "
                             "leave this step out with --skip-probe. Everything before it is done")
        mark = os.urandom(3).hex()
        name, branch = f"link-probe-{mark}", f"athena/link-probe-{mark}"
        self.say(f"  A throwaway worker proves the link: it takes one cloud session and about 2 minutes, on a branch {branch} of {slug} that is deleted after.")
        if not self.console.agree("  Launch it?"):
            return self.unseen("the link itself: you left the throwaway worker out")
        began = time.time()
        try:
            caps.get("spawn").spawn(caps.CTX, repo, branch, name, prompt=PROBE_TASK, model="haiku", effort="low", no_pr=True, cloud=True)
            took = self._answers(name, began)
            self.did(f"its machine joined the tailnet and its terminal answered, {took:.0f}s after the launch")
        finally:
            self._clear(repo, branch, name)

    def _answers(self, name, began) -> float:
        why, told = "", 0
        while time.time() - began < PROBE_LIMIT:
            try:
                cloudlink.ensure(name)
                return time.time() - began
            except cloudlink.LinkError as exc:
                why = str(exc)
            if time.time() - told > 30:
                told = time.time()
                self.say(f"  {told - began:.0f}s: {why}")
            time.sleep(3)
        raise SetupError(f"no terminal after {PROBE_LIMIT}s ({why}). Look at the setup script's log in a session of that environment (/var/log/athena-setup.log, "
                         "/var/log/athena-join.log), and at its network secret")

    def _clear(self, repo, branch, name):
        """The probe's worker retired and its branch deleted, whatever became of it. Only what this run named is touched."""
        worker = ledger.get(name)
        if worker and worker.get("state") in ledger.RETIRABLE:
            try:
                self.say(f"  {name} retired. {caps.get('retire').retire(caps.CTX, name).get('archive') or ''}".rstrip())
            except Exception as exc:  # said, and the branch still goes
                self.say(f"  {name} was not retired ({exc}): athena retire {name}")
        try:
            if gitops.git(repo, "ls-remote", "origin", f"refs/heads/{branch}", timeout=30).strip():
                gitops.git(repo, "push", "--quiet", "origin", "--delete", branch, fetches=True)
                self.say(f"  the branch {branch} is deleted")
        except gitops.GitError as exc:
            self.say(f"  the branch {branch} was not deleted ({exc}): git push origin --delete {branch}")


def configure(p):
    p.add_argument("--check", action="store_true", help="setup: only look, and change nothing")
    p.add_argument("--yes", action="store_true", help="setup: yes to every change it asks about, the throwaway worker included")
    p.add_argument("--skip-probe", action="store_true", help="setup: without the throwaway worker that proves the link")
    p.add_argument("--probe-repo", metavar="PATH", help="setup: the GitHub checkout the throwaway worker runs on (default: this folder's)")
    p.add_argument("--no-claude-sign-in", action="store_true",
                   help="setup: leave Claude Code's sign-in alone, so the environment is neither read nor made from here")


def run(args) -> int:
    with contextlib.suppress(KeyboardInterrupt):
        return Setup(args.check, Console(args.yes), not args.skip_probe, args.probe_repo, not args.no_claude_sign_in).run()
    print("\nstopped; what was done stays, and another run goes on from there", file=sys.stderr)
    return 130
