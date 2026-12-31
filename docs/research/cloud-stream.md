# Cloud stream: a cloud worker's live Claude terminal in its Rex window

Research, 31 December 2026 (UTC), and what was built from it the same day (`athena/caps/cloudlink`,
[docs/commands.md](../commands.md#a-linked-cloud-worker-athena-cloud-link)). Claude Code 2.1.358, a personal plan. Two throwaway
cloud sessions on the probe repository `Delitefully/cloud-worker-probe` (private, made-up content): one in the account's
**Default** environment (Anthropic-hosted, **Limited** network), one in a second environment made for this, **athena-cloud**
(Limited, with Tailscale's domains allowed). Six rounds of diagnostic scripts that the sessions ran and pushed back as files.
Every claim is marked **T** tested live here, **D** documented, or **I** inferred.

**The link was then run end to end** on two throwaway workers: [The live run](#the-live-run) has the numbers. From this Mac,
a key typed into the worker's window was painted back in 91 ms (median; p95 100 ms).

The requirement, as raised during the spike: the worker's Rex window shows the real Claude Code terminal UI running on
the cloud runner, interactive (typing, Esc, shift+tab, slash commands, permission prompts), at SSH speed (aim under
150 ms), with instant two-way messaging between the worker and HQ on the same channel, and every key held by the cloud
environment, not by the worker.

## The answer

- **There is no terminal to attach to.** Claude in a cloud session runs headless: no pseudo-terminal exists in the VM,
  its standard input is `/dev/null`, and it talks to Anthropic over sockets (T). A program beside it can read the
  transcript file, not a screen.
- **A real Claude Code terminal UI does run on the runner.** A second, interactive `claude` started in tmux inside the
  same VM came up signed in on the subscription, in auto mode when asked, answered a prompt in 0.5 s, and painted a typed
  key in 7 ms (median of 30, p95 8 to 9 ms) (T). So the design that meets the requirement is: **the worker is an
  interactive Claude in tmux on the runner, started by athena's program; the cloud session's own headless Claude only
  keeps the VM alive.**
- **The VM has one way out, and the Default environment closes it.** All traffic leaves through Anthropic's agent proxy:
  HTTPS only, TLS re-signed by the proxy, an allowlist of hosts. No UDP, no direct TCP, so no hole punching and no
  WireGuard (T). On **Limited**, every relay or mesh host answered 403 (T).
- **So a real-time path needs two things that are the human's:** something outside both machines that joins two
  outbound connections (a mesh network or a small relay), and a change to the cloud environment (network access, and the
  secret). Neither can be made by athena from the CLI: environments are edited at claude.ai/code, or by accepting a card
  a cloud session proposes (D). The options, with costs and security notes, are [below](#transport-options). The owner
  chose the mesh, on his own tailnet.
- **A Tailscale client does get out through the proxy** once its domains are allowed: it reached the control plane and was
  offered a login link with no key, relay-only (UDP is closed), 16 ms to its nearest relay region (T).
- **The VM is paused five minutes after its session goes idle, whatever runs in it** (T): everything running stops, files
  stay, and a SessionStart hook runs again on the wake. So the session's own Claude has to hold a command open while the
  worker works, and the link has to come back by itself after a wake.
- **Claude Code's own attach would be the whole answer, and is closed.** `claude --cloud <session>` printed "Attaching
  to an existing cloud session is not enabled for your account" again today (T).
- **A self-hosted runner is not available on this plan.** Self-hosted environments are a Team and Enterprise beta (D).

## What the brief asked

### Is there a terminal for Claude in a cloud session?

No (T). The session's Claude is `/opt/claude-code/bin/claude --preload /home/claude/.claude/remote/spare.sock`, a child
of the VM's init (`/process_api --firecracker-init …`), with no controlling terminal, standard input `/dev/null`,
standard output and error a log file, and 21 sockets. `/dev/pts` held only `ptmx` until the probe itself made a
terminal. A second process, `environment-manager task-run --stdin --session cse_… --session-mode new`, feeds the
session. Commands Claude runs get no terminal either (`tty`: "not a tty", `TERM=linux`).

### What can a program started with the session see?

- **The process tree, as root** (T): everything above, and it can make pseudo-terminals (`/dev/pts/0`).
- **The transcript** (T): the SessionStart hook is handed `transcript_path`, a JSONL file under
  `/root/.claude/projects/<folder>/`, 448 KB and 48 rows 22 s into the session (`user`, `assistant`, `attachment`,
  `queue-operation` and bookkeeping rows). It is appended as rows complete, not as text streams: its size did not move
  during a five second look inside one tool call.
- **The session's environment** (T): about 250 variables, among them the session id, the proxy address, and names such
  as `CLAUDE_CODE_MESSAGING_SOCKET`, `CLAUDE_SESSION_INGRESS_TOKEN_FILE`, `GH_TOKEN` and `AWS_SECRET_ACCESS_KEY`
  (names only were read). The Claude process's own environment had nothing more than the shell's, bar three runtime
  tuning names. Whatever is in the VM, a root process can read: nothing inside it is hidden from the worker's Claude.
- **Not a screen.** A capture of "what Claude shows" can only be a redraw of the transcript. The raised requirement
  rules that out.

### How does athena put a program into the environment?

| Way | Runs | Good for | Mark |
|---|---|---|---|
| A SessionStart hook in the repository's `.claude/settings.json` | After Claude launches, on every start and resume, as root, with the transcript path on its standard input | Starting the program. A process it left behind with `setsid nohup` beat once a second for the whole session, 466 beats and no gap over 3 s while the session worked | T |
| The environment's setup script | Before Claude launches, as root, **skipped when the environment's cached snapshot exists**; only what it wrote to disk survives, nothing it started | Installing tmux, a mesh client or athena's agent into the image. Not for starting anything | D |
| The first message (`athena spawn --cloud` inlines the brief) | In Claude's turn | Telling the keeper what to run. No place for a key | T (earlier research) |
| A file on the branch | With the clone | The program itself, when it is not in the image | T |

tmux 3.4, Python 3.13, Node, Go and `script` are in the image already; `ssh`, `sshd`, `socat` and any mesh client are
not (T).

### What network can it reach outbound?

Only what the agent proxy lets through (T, on **Limited**):

| Test | Result |
|---|---|
| `curl https://pypi.org/simple/pip/` | 200 |
| `curl https://api.anthropic.com/` | 404 (reached) |
| `curl https://example.com/`, a WebSocket echo host, a mesh network's control and relay hosts | `CONNECT tunnel failed, response 403`: "agent proxy: no rule or network setting allows this host" |
| Who signed github.com's certificate, as seen in the VM | `CN=CCR agent-proxy interception CA (production)`, `O=Anthropic`: TLS is re-signed by the proxy |
| `curl --noproxy '*' https://example.com/` | "Could not resolve host": no DNS outside the proxy |
| Direct TCP to 8.8.8.8:53 and to a GitHub address on port 22 | Connection refused |
| UDP: a STUN request to a public STUN server | No answer in 4 s |
| `CONNECT github.com:22` through the proxy | Timed out |

The proxy is at `HTTPS_PROXY=http://127.0.0.1:<port>`, and the VM trusts its CA through `SSL_CERT_FILE` and the like.
**Full** allows any domain, and **Limited** takes a list of extra domains (D); neither was tested, because the account
has one environment and it is on Limited. Whether a WebSocket or another HTTP upgrade passes the re-signing proxy is
therefore **not known yet**: it is the one test left, and it needs the environment changed first.

## The design the answers allow

```
Mac                                                         Cloud VM (Anthropic-hosted)
Rex window: the worker's terminal ── outbound ──┐       ┌── outbound ── athena's agent (root)
athena: send, report, status ───────────────────┤ join  ├──────────────  ├─ tmux: interactive `claude` = the worker
                                                └───────┘                └─ the session's headless Claude = the keeper
```

- **The worker** is `claude --permission-mode auto` in a tmux session on the runner, started by athena's agent over SSH. It is the same program as a local worker, so `--model`, `--effort`, `/goal`, slash commands,
  shift+tab and permission prompts all exist (T for the prompt, auto mode, `/status`; the rest follows from it being the
  ordinary CLI, I).
- **The Rex window** attaches to that tmux session through the channel. With a mesh network this is literally
  `ssh -t <runner> tmux attach`.
- **The keeper** is the cloud session's own Claude. Its only job is to hold a turn open so the VM is not paused, and to
  be the fallback door (`claude -p --cloud`).
- **Messages** ride the same connection: HQ to worker is text pasted into the tmux session, as `athena send` does to a
  local pane; worker to HQ is `athena report` and a message command on the runner writing to a queue that the Mac's side
  reads. Each message has a sequence number and is acknowledged; each side keeps its queue on disk and resends from the
  other's last acknowledged number after a reconnect, so a message arrives once and in order. When the channel is down,
  reports fall back to the report commit on the branch and sends to `claude -p --cloud` (the keeper pastes them in).

Does it stay a proper cloud session? Partly:

| Thing | With the worker in tmux |
|---|---|
| The session at claude.ai/code, its events, `list_events` | Show the keeper, not the worker. The worker's transcript is a file in the VM |
| `claude -p "<text>" --cloud <session>` | Reaches the keeper. Works as the fallback, one model step slower |
| Archive, retire | Unchanged: archiving the session ends the VM and the worker in it |
| Usage | The worker bills the same subscription (`Login method: Claude subscription account`, T); the keeper adds a little |
| Idle pause | The VM pauses when the *session* is idle, whatever else runs in it (see below). The keeper must stay in a turn |
| Handover to the Mac (the cloud-handover work) | Would need the worker's transcript, not the keeper's: to settle with that work before building |
| Supported by Anthropic | No. Nothing documents running a second Claude in the VM on the session's sign-in. It can stop working without notice |

### Transport options

Nothing listens on the Mac in any of them: both ends dial out.

| | What it is | Needs from the human | Cost | Who can see the content | Open risk |
|---|---|---|---|---|---|
| **A. Mesh network** (Tailscale-style) with its SSH and tmux | The runner joins a private network as a tagged, ephemeral node; the Rex window runs `ssh -t <runner> tmux attach` | A mesh account and its daemon running on the Mac (the CLI is installed here, no daemon is running); an access rule that lets only the Mac reach `tag:runner`, and the tag reach nothing; the environment's network opened to the mesh's hosts; one network secret | Free tier. No athena code for the transport | End-to-end encrypted between the Mac and the runner; the mesh's relays carry ciphertext | Whether the mesh client connects through a proxy that re-signs TLS, with UDP closed (relay-only). Not tested |
| **B. A small relay** athena ships | Both ends open a WebSocket to a relay that pairs them by worker; athena encrypts end to end | Somewhere to run it (a serverless worker's free tier, or a small VM); its host allowed in the environment; one network secret | Free tier or a few dollars a month. A relay, a framing and a key exchange to write and maintain | The relay's host sees ciphertext only, if athena encrypts; a public endpoint exists, guarded by a token | Whether a WebSocket passes the proxy. Not tested |
| **C. Claude Code's own attach** | `claude --cloud <session>` | Anthropic enabling it for the account | Nothing | Anthropic only | Not open; no date |
| **D. A self-hosted runner** | The runner is a machine the human owns; plain SSH | A Team or Enterprise plan, and a machine | A plan change and a server | Nobody else | Not available on a personal plan |

Expected speed for A and B, not measured: the key-to-screen time on the VM is 7 ms (T); the rest is two network legs.
From this Mac a TLS connection to the mesh's nearest relay region takes 9 ms to connect, 32 ms to the next, 90 ms to
the east coast (T). The VM's own leg and its region are unknown until its network is opened.

### Keys

How network secrets work (D): the value is stored outside the VM; the agent proxy adds it as a request header
(`Authorization: Bearer …` by default, or another header, or a username and password) to requests for the hosts listed
on the secret, after the request leaves the VM. The session never holds the value, and its hosts are reachable even on
Limited. Two limits matter here:

- **It hides the value, not the use.** Any process in the VM, the worker's Claude included, can make a request to a
  listed host and the proxy will sign it. So the key must be worth little to whoever can use it: scoped to "mint a
  one-use, short-lived, tagged join key" (A) or "connect as a runner" (B), nothing else.
- **It is HTTP headers only.** A mesh join key is not a header, so for A the secret is the mesh's API credential, and
  the agent asks the mesh's API for a join key that expires in two minutes and can be used once. That join key is inside
  the VM for a moment; what it grants is a node that can be reached by the Mac and can reach nothing.

Environment variables are the wrong place: "Anyone who uses the environment can read the values", and so can every
command (D; the VM's environment did hold token-named variables, T). The setup script's text is readable the same way,
and `with-network-secrets <command>` exists for its requests (D); it was not on the PATH of the probe session, whose
environment has no secrets (T).

What the demo must show: the worker's Claude looks for the key in its environment, the VM's files and the process list
and finds nothing, and the stream still connects. Shown in [The live run](#the-live-run), as a search by root on the runner.

Running the worker's Claude as another user was the other way to keep a key from it, and it does not work: a user that is
not root could read neither a value in a root process's environment nor a root-only file (T, with a made-up value), but
Claude Code run as that user came up at "Select login method": the session's sign-in is root's (T). So the worker runs as
root, like the session's own Claude, and the credential has to stay outside the VM: a network secret.

### Can athena configure the environment?

No (D, T). Environments are added and edited in the selector at claude.ai/code: network access, setup script,
variables, network secrets. `/remote-env` in the CLI only picks the default one, and that pick is the
`remote.defaultEnvironmentId` setting. A launch folder's own `.claude/settings.local.json` can carry it too: a session
launched from a folder with `{"remote": {"defaultEnvironmentId": "env_…"}}` ran in that environment, not the default one
(T), which is how `athena spawn --cloud --environment env_…` picks one. `--environment` itself takes only self-hosted ids. A cloud session can propose environment settings on a card, and the human accepts it; a key is typed
into a form at claude.ai/code, never into a message. So the human sets the environment up once, by hand or by
accepting a card, and athena uses it from then on.

## What was built

`athena/caps/cloudlink` and its place in spawn, send, status, the pane and retire
([docs/commands.md](../commands.md#a-linked-cloud-worker-athena-cloud-link)):

- **On the runner**, one file (`agent.py`) that athena copies there over SSH: the worker's Claude in tmux, started on its
  task and resumed with `--continue` after a pause; messages in, numbered, pasted once; the worker's `athena report` and
  `athena msg`, into a numbered outbox; the keeper's hold. The session's own Claude is handed two short scripts in its first
  message, `athena-join` (the tailnet join) and `athena-hold`; nothing that runs by itself is installed in the environment.
- **On the Mac**, athena's own Tailscale in userspace mode (no root, nothing listening), the runner found by its session's
  name among the tailnet's peers, SSH with the host key the tailnet gives for that node, the two queues with their cursors,
  and the window: attach, say so when the stream stops, show the status view, attach again.
- **The join key.** `athena-join` asks Tailscale's API for a token; the environment's network secret, limited to that one
  path, signs the request outside the VM. With the token it asks for a key that is tagged, ephemeral, good once and for two
  minutes, from a second host name of the same API that carries no secret, so its own `Authorization` header stands.

## The live run

Two workers, `cs-poc` and `cs-poc2`, launched with `athena spawn --cloud --environment <athena-cloud>` on the probe repository,
on a scratch state folder (T, all of it; times UTC, 31 December):

| What | Result |
|---|---|
| Launch to the runner on the tailnet and its terminal up | 11:28:45 to about 11:29:50, and 11:49:30 to 11:50:22: under a minute |
| The window | Rex's `☁ cs-poc` window showed the runner's Claude Code screen, with tmux's line under it (`☁ cs-poc … ctrl-b d: back to athena`) |
| The work | Each worker's Claude did its brief, pushed to its branch and ran `athena report`; `athena status` showed DONE with head and verify within seconds |
| **Key to screen, from the Mac** | 50 of 50 keys: **median 90.8 ms, p95 99.8 ms**, min 89.5, max 169.5 |
| **Worker to HQ** (an entry posted on the runner until this side had read it) | 30 of 30: **median 174.9 ms, p95 212.2 ms**, max 214.2; clocks 68 ms apart, corrected |
| One command to the runner and its answer, over the shared connection | 30 of 30: median 257.3 ms, p95 275.2 ms |
| **HQ to worker** (`send` until the runner had taken the message) | 3 of 3: 321, 344, 350 ms |
| The key, looked for as root on the runner | No `tskey-client-`, `tskey-auth-` or `tskey-api-` in any process's environment, on any command line, or in any file but Tailscale's own log of the search command itself |
| **Idle pause and wake, nobody helping** (`cs-poc2`) | Keeper let go 11:51:18; runner unreachable 11:56:05; `athena send` at 11:56:06 went by `claude -p --cloud` and woke the VM (booted 11:56:06); the keeper joined the tailnet, passed the message on and held; link up and the worker's Claude back in its own conversation 29 s after the send; its answer on screen at 32 s. The message was on screen once, the queue empty |
| Held messages across a pause (`cs-poc`) | Four messages taken while nothing could be pasted went in after the wake in order, each once (`"pasted": 4`) |
| Retire | The runner's node was gone from the tailnet's peers within 6 s, and its Rex window closed |

Three things the live run found that no unit test had, each fixed with a test: tmux names the start script, not Claude, as
the terminal's program, so "is Claude at its prompt" never held and messages waited (a mark the start script keeps while Claude
runs replaced it); the first keeper, woken by a message, passed it on and never rejoined the tailnet (its instructions now put
the join first on every wake, which is what `cs-poc2` proved); and a command whose output was not UTF-8 crashed the link.

## Durability, live

A third worker, `cs-poc3`, with each fault made on purpose and only athena's own scratch node, this worker's window and its
viewer touched (T; 31 December, UTC). "Matches" means the last lines of Rex's capture of the window equal the last lines of
`tmux capture-pane` on the runner; "once" means the message's text is on the runner's screen one time.

| Case | What was done | What happened |
|---|---|---|
| **Network drop** | `athena cloud-link down` at 12:12:49, `up` 121.6 s later | The window showed the session's events view under `waiting: athena's own tailnet node was taken down …`. A message sent during the drop went by `claude -p --cloud` and stayed queued. **Attached again 8.5 s after the node came up; matches; that message once**, the queue empty |
| **Rex restarted**, simulated: the window closed and its viewer killed, then athena's repair (`cloud.open_pane`, which the watch and the doctor call) | at 12:27:50 | No window and no viewer left; the runner's terminal still there. The repair said `its Rex window is gone` and opened one: **attached 1.6 s after the repair, 4.2 s after the kill; matches**; a message before and one after, each once |
| **The runner paused, nobody sending anything** | Keeper let go 12:28:19; VM paused by 12:33:00 | The window's own loop woke the session after the runner had been off the tailnet 92 s, and HQ was told so. VM booted 12:34:29; **attached again 114.3 s after the pause was seen; matches**; the earlier conversation there. The first message after it was held on the runner 31 s before it was pasted, once |
| **The Mac asleep**, simulated: the viewer, its two ssh, the shared connection, `tailscale nc` and athena's tailscaled stopped with SIGSTOP (7 processes, all in state T) | 600.3 s, from 12:35:29 | The connection outlived the stop. **The window matched the runner's screen 16.7 s after the continue**; a message before and one after, each once |
| Retire | 12:46:55 | No runner online 3 s later; the window and its viewer gone |

## Parity with a local worker

| | A local worker | A linked cloud worker | Gap |
|---|---|---|---|
| Rex tab title | The window's label is the worker's name, in its repository's session | `☁ <name>`, in the same session; the block's label is the name | The mark is on purpose: it says where the worker runs |
| Badge and status in Rex | Claude reports its state to Rex's terminal with an escape sequence (OSC 7501); `program_status` held `working`, app `claude-code` | `program_status` held no record | **Open.** The runner's Claude is not in a Rex terminal, so it reports nothing, and tmux would not pass the sequence on. Having the window report it needs that sequence's format, which Rex does not document, and passing runner bytes through to Rex is the wrong direction for a machine the worker is root on |
| `athena status <w>` | State from Claude's hooks as it changes; report, head, PR | Report, head, PR, and a `link:` line | **Partly.** Between reports the state stays `working`: no hook says idle or blocked. A report over the link is held to the gate's rules and gives way to a later push, as a commit report does |
| `athena screen <w>` | Rex's capture of the pane | The runner's `tmux capture-pane` (T) | Closed in this change |
| `athena send <w>` | Typed into the pane | Pasted into the runner's terminal, numbered and acknowledged; queued and sent by the session when the link is down (T) | None; it also waits out a dialog instead of typing into it |
| `athena nudge <w>` | Typed; a bare slash command gets a second Enter | The same, slash commands included: `/status` opened Claude's own dialog (T) | Closed in this change |
| `athena keys <w>` | Rex's `send-key` | `tmux send-keys`, with athena's key names (T: `h i`, `ctrl+u`, `esc`) | Closed in this change |
| Typing in the window | Straight into Claude | Straight into Claude, 91 ms median from key to screen | None seen |
| `athena retire <w>` | Work saved, Claude stopped, worktree removed, window closed | The worker told to stop, the keeper let go, the node off the tailnet in 3 to 6 s, the window closed; the branch kept | The session itself still has to be archived by hand at claude.ai/code |
| `athena handover <w>` | Not applicable | Refused: the conversation it would bring is the keeper's | **Open** |
| Report gate, progress band, flame | Local hooks and transcripts | None on the runner | **Open**: the worker's transcript is a file on the VM |

## What is not shown

- This Mac really asleep and Rex really restarted: both were simulated, as above.
- A VM reclaimed and rebuilt: the runner's id and both sides starting over are unit-tested, not seen live (it takes longer
  than a session's pause to happen).
- `HQ to worker` has three timed samples, and each is a real line typed into the worker's terminal.
- The events view under a stopped stream shows the session's events, which for a linked worker are the keeper's.
- **A node that a pause killed lingers.** It stays in the tailnet's list, offline, until Tailscale removes ephemeral nodes by
  itself; only a retire removes a node at once.
- **A runner can see the names of the devices allowed to reach it.** It can open no connection to them (the access rules' own
  tests hold that), but their names are readable by the worker's Claude.
- Bytes from the runner reach Rex's terminal as any program's do, escape sequences included; nothing filters them yet.
- A runner is found by its name and tag, the newest of that name: another node with the same tag could take the name.
- The session that did this work was first refused the tailnet steps by its automatic permission check; it ran them only
  after it was told the owner had changed his settings to allow them.

## Evidence

The probe: a branch on the probe repository carrying a SessionStart hook and three scripts; the session ran them and
pushed their output. Launch 09:43:41, output of round 1 pushed 09:49:07, round 2 09:52, round 3 after an idle wait.

Round 1, `ps -eo pid,ppid,tty,stat,etime,args --forest` (kernel threads left out):

```
    1     0 ?  SLl  /process_api --firecracker-init --addr 0.0.0.0:2024 --max-ws-buffer-size 32768 --block-local-connections …
  362     1 ?  SL   sbx-telemetry-collector
  371     1 ?  Ssl  /opt/claude-code/bin/claude --preload /home/claude/.claude/remote/spare.sock
 3432   371 ?  Ss    \_ /bin/bash -c source /root/.claude/shell-snapshots/snapshot-bash-….sh … (the probe)
 3267   466 ?  Sl   /usr/local/bin/environment-manager task-run --stdin --session cse_… --session-mode new --upgrade-claude-code=False
 3342     1 ?  Ss   bash /home/user/cloud-worker-probe/spike/daemon.sh        (left by the SessionStart hook)
```

```
--- pid 371: /opt/claude-code/bin/claude --preload /home/claude/.claude/remote/spare.sock
tty_nr: 0   cwd: /home/user/cloud-worker-probe
fd 0 -> /dev/null
fd 1 -> /tmp/claude-preload.out
fd 2 -> /tmp/claude-preload.out
fds: 38   sockets: 21
```

```
$ tty; ls /dev/pts
not a tty
ptmx
$ id; systemd-detect-virt; uname -r
uid=0(root) gid=0(root) groups=0(root)
docker
6.18.44-fc-v5796
```

The SessionStart hook's record:

```
hook ran: 2026-12-31T09:43:46.660231191Z
hook stdin keys: ['cwd', 'hook_event_name', 'session_id', 'source', 'transcript_path']
transcript_path: /root/.claude/projects/-home-user-cloud-worker-probe/<session>.jsonl
source: startup
hook's tty: not a tty
```

Round 1, the network (`spike/net.py`, through `HTTPS_PROXY=http://127.0.0.1:37141`):

```
https://pypi.org/simple/pip/                 200 connect=0.004610 tls=0.013651 total=0.085911
https://example.com/                         000 … curl: (56) CONNECT tunnel failed, response 403
https://controlplane.tailscale.com/health    000 … curl: (56) CONNECT tunnel failed, response 403
https://derp1.tailscale.com/generate_204     000 … curl: (56) CONNECT tunnel failed, response 403
https://echo.websocket.org/                  000 … curl: (56) CONNECT tunnel failed, response 403
https://api.anthropic.com/                   404 connect=0.001576 tls=0.010385 total=0.043593
example.com | < HTTP/1.1 403 Forbidden (agent proxy: no rule or network setting allows this host)
github.com | CONNECT tunnel established, response 200 | subject: CN=github.com | issuer: CN=CCR agent-proxy interception CA (production) 2026-08; O=Anthropic
curl --noproxy '*' https://example.com/: 000curl: (6) Could not resolve host: example.com
tcp 8.8.8.8:53 failed: ConnectionRefusedError: [Errno 111] Connection refused
tcp 140.82.112.3:22 failed: ConnectionRefusedError: [Errno 111] Connection refused
stun 74.125.250.129:19302: no answer: TimeoutError: timed out
github.com:22: failed: TimeoutError: timed out
```

Two results in that run are the proxy's own answers, not the internet's: a TCP connection to 1.1.1.1:443 "connected in
0.004 s" and a UDP DNS query to 1.1.1.1:53 was answered in 1 ms, both too fast to have left the building (I).

Round 1, `claude auth status` as a command in the VM sees it:

```
{ "loggedIn": true, "authMethod": "oauth_token", "apiProvider": "firstParty", … }
```

Round 2, an interactive `claude --permission-mode auto` in `tmux new-session -d -x 110 -y 34`, its screen read with
`tmux capture-pane`:

```
steps taken: []
prompt ready: True, 2 s after start
 ▐▛███▛█   Claude Code v2.1.358
▝▜██████▀  Haiku 5.5 · Claude subscription
 ▝▝   ▝▝   /tmp/stream-spike/nested
──────────────────────────────────────────────────────────────────────────────────────────────────────────────
❯
──────────────────────────────────────────────────────────────────────────────────────────────────────────────
  ⏵⏵ auto mode on (shift+tab to cycle) · ← for agents
pane: tty=/dev/pts/1 command=claude size=110x34

key to screen, on the VM itself, 30/30 seen: median 7 ms, p95 9 ms, max 10 ms (one tmux call costs 2.9 ms; a sample holds a send and at least one capture)

asked for one word: answered after 0.5 s
● PONG

/status
  Session kind:           interactive
  Peer address:           uds:/tmp/cc-socks/22494.sock
  Login method:           Claude subscription account
  Proxy:                  http://127.0.0.1:37141
  Additional CA cert(s):  /root/.ccr/ca-bundle.crt
```

Without `--permission-mode`, the same run stopped once at "Trust this folder?" (answered by the script), reached the
prompt in 3 s in "manual mode", and measured the same: median 7 ms, p95 8 ms. The key-to-screen sample is the time
from `tmux send-keys -l <mark>` to the mark being on `tmux capture-pane`, polled without a sleep.

From the Mac, `claude --cloud <session>` on a pseudo-terminal:

```
exit: 1
Error: Attaching to an existing cloud session is not enabled for your account.
```

From the Mac, `/remote-env` (read, not picked): one row, `Default env_…`, and "Set up environments at
https://claude.ai/code". TLS connect times from the Mac to a mesh's relay regions, three runs each: 9 to 20 ms
(Seattle), 31 to 40 ms (San Francisco), 49 to 62 ms (Chicago), 69 to 85 ms (Dallas), 87 to 97 ms (New York).

Round 3, 16 minutes after the session's turn ended at 09:52:19. The daemon the SessionStart hook left beating once a second:

```
now 2026-12-31T10:08:49.241Z   booted 2026-12-31 10:08:31
hook ran: 2026-12-31T09:43:46Z  source: startup
hook ran: 2026-12-31T10:08:33Z  source: resume   (stdin also has seconds_since_last_response, prompt_cache_likely_expired, …)
beats: 828 | first: 09:43:46.793 | last: 10:08:48.691
gap: 09:57:20.517 -> 10:08:33.642 = 673 s
daemon processes now: 4076   (started 10:08:32 by the hook; the first one, 3342, is gone)
tmux servers: (none)
```

The last beat is five minutes after the turn ended; the next is the wake, with a new boot time, a new daemon and no tmux.

Round 4, a user that is not root (`useradd -m worker`), a made-up value held by root:

```
root finds it: holder's environment 1, file 1
its own environment: 0
the holder's environment: 0 (cat: /proc/5307/environ: Permission denied)
the file: cat: /root/athena-made-up: Permission denied
```

and `claude --permission-mode auto` in that user's tmux, with the session's environment passed on:

```
 Claude Code can be used with your Claude subscription or billed based on API usage through your Console account.
 Select login method:
```

The first version of this round also tried to find which of the session's variables carry its sign-in; the session's own
Claude declined it as mapping credentials, and it was dropped, not reworded.

Round 5, a second session, launched from a folder whose `.claude/settings.local.json` named the athena-cloud environment
(Limited, plus `tailscale.com`, `*.tailscale.com`, `*.tailscale.io`; its setup script installs Tailscale 1.106.6 with apt):

```
https://example.com/                          curl: (56) CONNECT tunnel failed, response 403
https://pkgs.tailscale.com/stable/            200 tls=0.107009 total=0.163537
https://login.tailscale.com/                  302 tls=0.272909 total=0.387114
https://api.tailscale.com/api/v2/tailnet/-/keys  401 tls=0.286685 total=0.416835
https://derp10.tailscale.com/generate_204     204 tls=0.142690 total=0.193848
who signed the relay's certificate, as seen here:  issuer: C=US; O=Let's Encrypt; CN=YE2
```

An allowed domain is tunnelled, not re-signed, unlike github.com. Then `tailscaled --tun=userspace-networking --state=mem:`
and, with no account and no key:

```
tshttpproxy: using proxy "http://127.0.0.1:38437" for URL: "https://controlplane.tailscale.com/"
	* UDP: false
	* Nearest DERP: Chicago
	* DERP latency:
		- ord: 15.6ms  (Chicago)
		- dfw: 22.1ms  (Dallas)
		- sfo: 44.2ms  (San Francisco)
		- sea: 47.8ms  (Seattle)
$ tailscale up --hostname=athena-probe
To authenticate, visit:
	https://login.tailscale.com/a/<code>
control: RegisterReq: got response; nodeKeyExpired=false, machineAuthorized=false; authURL=true
```

Tailscale's API answers 401 without a credential on three host names (api, login and controlplane `.tailscale.com`), which
is what lets the token request and the key request go to different hosts (T, from the Mac).

Round 6, the runner's agent in that VM, no tailnet: `agent.py` fetched from this repository at the commit under test. The
first run found two bugs (a new VM shows Claude Code's theme chooser and security notes before any prompt, which the agent
did not step through, and a message delivered meanwhile was pasted into them); both were fixed with tests, and the second
run is this:

```
## ensure: the first start, on the task
{"terminal": "started", "ready": true, "waiting": 0}
❯ You are a test worker on a throwaway runner. Do exactly these three things, in order, … (1) run the command athena msg "hello from the worker" …
  ⎿  $ athena report --status DONE --verify "true -> pass" --summary "agent check"
● FINISHED
## the outbox: what the worker posted
{"seq": 1, "kind": "msg", "text": "hello from the worker", "ts": 1798714294.1119697}
## deliver: a message pasted into the terminal, then the same number again
{"ack": 1, "dup": false, "pasted": true}
{"ack": 1, "dup": true, "pasted": false}
❯ Reply with the single word PONG and nothing else.
● PONG
times PONG was asked for on screen: 1
## the terminal gone (as after a pause), a message meanwhile, then ensure again: it resumes and the message goes in
{"ack": 2, "dup": false, "pasted": false}
{"terminal": "resumed", "ready": true, "waiting": 1}
● FINISHED          (the earlier conversation, back on screen)
● PONG
❯ Reply with the single word BACK and nothing else.
● BACK
## the keeper's hold
holding: the worker's terminal is in use. Run `athena-hold` again now, in the foreground
released: the worker is finished, end your turn
{"terminal": true, "in_cursor": 2, "waiting": 0, "out_last": 2, "released": false, …}
```

Sources: [cloud environments](https://code.claude.com/docs/en/cloud-environments.md),
[Claude Code on the web](https://code.claude.com/docs/en/claude-code-on-the-web.md),
[self-hosted environments](https://code.claude.com/docs/en/self-hosted-environments.md).

Left behind: four probe sessions (to archive at claude.ai/code); the branches `probe/stream-spike`, `probe/stream-poc`,
`probe/stream-poc2` and their `claude/…` and `athena-work/…` companions on the probe repository; the athena-cloud environment, with its network secret; on the tailnet, two
tags, two OAuth clients scoped to auth keys for them, and the access rules described in
[docs/commands.md](../commands.md#a-linked-cloud-worker-athena-cloud-link), with the rules file as it was kept beside the new
one outside any repository. athena's own node was logged out and its daemon stopped after the run.
