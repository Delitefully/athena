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
# The session's own environment (its proxy, certificates, git settings), for the worker's terminal; root only.
(umask 077; export -p >/var/lib/athena/session-env)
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
