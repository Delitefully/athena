#!/bin/bash
# The setup script of the Claude Code cloud environment whose sessions athena links to (docs/commands.md, "A linked cloud
# worker"). Paste all of it into the environment's Setup script field at claude.ai/code.
#
# It runs as root before Claude starts, and only what it writes to disk survives into a session, so it starts nothing: it installs
# Tailscale and three small programs, and adds three hooks to the VM's own settings. Claude Code runs the SessionStart one at the start
# of every session and each time a paused one wakes: it puts the VM on its owner's tailnet in the background, as an ephemeral node
# tagged tag:athena-cloud, which the owner's athena can reach over SSH and which can reach nothing. It runs the UserPromptSubmit one
# on each prompt: a worker of athena's is started in a terminal, and any other session goes on as if this were not here. The Stop one keeps a
# worker's session from going idle.
#
# The environment also needs: Network access "Limited" with tailscale.com, *.tailscale.com and *.tailscale.io allowed, and one
# network secret for api.tailscale.com, path /api/v2/oauth/token, header Authorization, prefix Basic, value base64 of
# "<client id>:<client secret>" of an OAuth client scoped to auth keys for tag:athena-cloud. No key is in this script.
export DEBIAN_FRONTEND=noninteractive
# Which version of this script made the machine: athena reads it over the link, and its doctor says when it is an old one. It is the
# sha256 of this file without the next line; the tests say what it has to be after a change.
setup_version=aae85a8b523788bd1907366395ae926a01c76ebc9c5cef8001520fbaf4db2620
mkdir -p /var/lib/athena && printf '%s\n' "$setup_version" >/var/lib/athena/setup.sha256
(
	curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg -o /usr/share/keyrings/tailscale-archive-keyring.gpg &&
		curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/noble.tailscale-keyring.list -o /etc/apt/sources.list.d/tailscale.list &&
		apt-get update -q -o Dir::Etc::sourcelist=sources.list.d/tailscale.list -o Dir::Etc::sourceparts=- &&
		apt-get install -y -q tailscale
) >/var/log/athena-setup.log 2>&1

cat >/usr/local/bin/athena-join <<'JOIN'
#!/bin/bash
# Puts this VM on its owner's tailnet as an ephemeral node tagged tag:athena-cloud, reachable by athena on the owner's Mac
# over SSH and able to reach nothing. Safe to run again: a VM that is on the tailnet is left alone.
#
# The credential that makes join keys is not in this VM. It is a network secret of the cloud environment: the session's
# proxy adds it to the one token request below after that request has left. What comes back is a token good for an hour
# that can only make keys for this tag, and from it a key that works once and expires in two minutes.
mkdir -p /var/lib/athena /run/athena
exec 9>/run/athena/join.lock
flock -w 60 9 || exit 0
sock=/run/athena/tailscaled.sock
ts() { tailscale --socket=$sock "$@"; }
if ts status --json 2>/dev/null | grep -q '"BackendState": *"Running"'; then
	echo "already on the tailnet"
	exit 0
fi
if ! pgrep -x tailscaled >/dev/null; then
	setsid nohup tailscaled --tun=userspace-networking --state=mem: --statedir=/run/athena/ts --socket=$sock \
		>/var/log/athena-tailscaled.log 2>&1 </dev/null &
	for _ in $(seq 1 20); do ts status >/dev/null 2>&1 && break; [ -S $sock ] && break; sleep 0.5; done
fi
field() { python3 -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1]) or "")' "$1" 2>/dev/null; }
token=$(curl -sS -m 20 -X POST -d grant_type=client_credentials ${TS_OAUTH_CLIENT_ID:+-d client_id=$TS_OAUTH_CLIENT_ID} \
	https://api.tailscale.com/api/v2/oauth/token | field access_token)
if [ -z "$token" ]; then
	echo "athena-join: no token came back: is the environment's network secret for api.tailscale.com set?" >&2
	exit 1
fi
# The token and the key go from here to curl and tailscale in root-only files, never on a command line.
(umask 077; printf 'Authorization: Bearer %s\n' "$token" >/run/athena/auth-header)
unset token
key=$(curl -sS -m 20 -X POST -H @/run/athena/auth-header -H 'Content-Type: application/json' \
	-d '{"capabilities":{"devices":{"create":{"reusable":false,"ephemeral":true,"preauthorized":true,"tags":["tag:athena-cloud"]}}},"expirySeconds":120,"description":"athena cloud runner"}' \
	https://login.tailscale.com/api/v2/tailnet/-/keys | field key)
rm -f /run/athena/auth-header
if [ -z "$key" ]; then
	echo "athena-join: no join key came back" >&2
	exit 1
fi
(umask 077; printf '%s' "$key" >/run/athena/join-key)
unset key
session=${CLAUDE_CODE_REMOTE_SESSION_ID:-$(hostname)}
name="athena-$(printf '%s' "${session#*_}" | tr 'A-Z' 'a-z' | tr -cd 'a-z0-9-' | cut -c1-50)"
ts up --auth-key=file:/run/athena/join-key --hostname="$name" --ssh --advertise-tags=tag:athena-cloud --timeout=40s
code=$?
rm -f /run/athena/join-key
[ $code -eq 0 ] && echo "on the tailnet as $name"
exit $code
JOIN
cat >/usr/local/bin/athena-link-start <<'START'
#!/bin/bash
# The SessionStart hook: the join in the background, so a session never waits for it.
[ -n "$ATHENA_TERMINAL" ] && exit 0
setsid nohup /usr/local/bin/athena-join >>/var/log/athena-join.log 2>&1 </dev/null &
exit 0
START
cat >/usr/local/bin/athena-prompt <<'PROMPT'
#!/usr/bin/env python3
"""The UserPromptSubmit hook. A prompt that athena launched a worker with starts with a line naming that worker and athena's own
program for this machine, by the hash of its content; the program is fetched from the repository and given the prompt. It starts the
worker in a terminal here and keeps the session open while that worker is wanted. Any other session is left as it is."""
import json, os, re, subprocess, sys
HOME, HEADER = "/var/lib/athena", "athena-worker:"
if os.environ.get("ATHENA_TERMINAL"):  # the worker's own Claude: its tab is told that it works
    subprocess.run([sys.executable, os.path.join(HOME, "agent.py"), "state", "working"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    sys.exit(0)
raw = sys.stdin.read()
event = json.loads(raw)
if str(event.get("prompt") or "").strip() == "Reply with the one word: ok":  # the one thing the session's own model is asked
    sys.exit(0)
head = str(event.get("prompt") or "").partition("\n")[0]
program = os.path.join(HOME, "agent.py")
if head.startswith(HEADER):
    ref = json.loads(head[len(HEADER):])["runner"]
    found = re.fullmatch(r"refs/athena/runner/([0-9a-f]{40,64})", ref)
    git = ["git", "-C", event["cwd"]]
    if not found or subprocess.run(["timeout", "90", *git, "fetch", "-q", "origin", ref]).returncode:
        print(json.dumps({"decision": "block", "reason": "athena's program for this machine could not be fetched: " + ref}))
        sys.exit(0)
    text = subprocess.run([*git, "cat-file", "blob", found[1]], stdout=subprocess.PIPE, check=True).stdout
    os.makedirs(HOME, exist_ok=True)
    with open(program, "wb") as f:
        f.write(text)
    os.chmod(program, 0o755)
    if not os.path.lexists("/usr/local/bin/athena"):
        os.symlink(program, "/usr/local/bin/athena")
elif not os.path.exists(os.path.join(HOME, "worker.json")):
    sys.exit(0)
sys.exit(subprocess.run([sys.executable, program, "session"], input=raw, text=True).returncode)
PROMPT
cat >/usr/local/bin/athena-awake <<'AWAKE'
#!/bin/bash
# The Stop hook: while a worker of athena's is wanted here, its session is not left idle, or its VM would be paused. Waits a few
# minutes, then has the session's own small model say one word more. Any other session ends its turn as usual.
if [ -n "$ATHENA_TERMINAL" ]; then # the worker's own Claude: its tab is told that it is done
	python3 /var/lib/athena/agent.py state done >/dev/null 2>&1
	exit 0
fi
[ -e /var/lib/athena/worker.json ] || exit 0
exec python3 /var/lib/athena/agent.py awake
AWAKE
chmod 755 /usr/local/bin/athena-join /usr/local/bin/athena-link-start /usr/local/bin/athena-prompt /usr/local/bin/athena-awake

python3 - <<'HOOK' >>/var/log/athena-setup.log 2>&1
import json, os
path = os.path.expanduser("~/.claude/settings.json")
try:
    with open(path) as f:
        settings = json.load(f)
except (OSError, ValueError):
    settings = {}
# By default Claude Code lets a Stop hook go on only 8 times in a row, which is about half an hour of a worker's life.
settings.setdefault("env", {})["CLAUDE_CODE_STOP_HOOK_BLOCK_CAP"] = "0"
for event, command, timeout in (("SessionStart", "/usr/local/bin/athena-link-start", 20),
                                ("UserPromptSubmit", "/usr/local/bin/athena-prompt", 300),
                                ("Stop", "/usr/local/bin/athena-awake", 600)):
    entries = settings.setdefault("hooks", {}).setdefault(event, [])
    if not any(hook.get("command") == command for entry in entries for hook in entry.get("hooks") or []):
        # a prompt whose hook fails goes to no model at all
        entries.append({"hooks": [{"type": "command", "command": command, "timeout": timeout,
                                   **({"onFailure": "block"} if event == "UserPromptSubmit" else {})}]})
os.makedirs(os.path.dirname(path), exist_ok=True)
with open(path, "w") as f:
    json.dump(settings, f, indent=2)
HOOK
exit 0
