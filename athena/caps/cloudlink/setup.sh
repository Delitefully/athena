#!/bin/bash
# The setup script of the Claude Code cloud environment whose sessions athena links to (docs/commands.md, "A linked cloud
# worker"). Paste it into the environment's Setup script field at claude.ai/code. It runs as root before Claude starts, and
# only what it writes to disk survives into a session, so it installs; it starts nothing. The join itself is not here: a
# linked worker's session is handed join.sh and hold.sh in its first message and runs them itself.
#
# The environment also needs: Network access "Limited" with tailscale.com, *.tailscale.com and *.tailscale.io allowed, and one
# network secret for api.tailscale.com, path /api/v2/oauth/token, header Authorization, prefix Basic, value base64 of
# "<client id>:<client secret>" of an OAuth client scoped to auth keys for tag:athena-cloud. No key is in this script.
export DEBIAN_FRONTEND=noninteractive
(
	curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg -o /usr/share/keyrings/tailscale-archive-keyring.gpg &&
		curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/noble.tailscale-keyring.list -o /etc/apt/sources.list.d/tailscale.list &&
		apt-get update -q -o Dir::Etc::sourcelist=sources.list.d/tailscale.list -o Dir::Etc::sourceparts=- &&
		apt-get install -y -q tailscale
) >/var/log/athena-setup.log 2>&1 || true
exit 0
