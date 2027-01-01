# Commands

`athena --help` lists every command, and each has `--help`. This page covers the ones whose behaviour is more than their help line.

## `athena spawn --agent pi`

A worker runs Claude Code unless HQ asks for Pi at spawn time:

```
athena spawn --agent pi --repo <path> --branch <branch> --name <name> --brief <file> --goal "<condition>" [--model <provider/id[:thinking]>] [--effort <level>]
```

- **Default.** `--agent` is `claude` everywhere. No config makes Pi the default, and HQ is always Claude.
- **Model.** With no `--model`, Pi runs its own configured default (its `settings.json`, never athena's `model`). A
  `--model` is passed to Pi's `--model` as written. `--effort` becomes Pi's `--thinking`; config `effort` is not used.
- **Refusals.** `--ultracode` is refused: ultracode and workflows are Claude Code's. A `pi` that isn't on PATH (config
  `rex.pi`, `ATHENA_PI`) is refused with that said. A Claude usage limit doesn't hold a Pi launch.
- **Launch.** Pi starts in the worker's own window and worktree as `pi --name <name> --session-id <id> --approve -e
  pi-extension/athena.ts --append-system-prompt prompts/worker-pi.md`. The conversation id is chosen at spawn and kept
  in the ledger as `pi_session`, and the launcher's environment carries what a Claude worker's `--settings` file
  carries: `ATHENA_STATE_DIR`, `ATHENA_BRIEF`, `ATHENA_HQ`, the gate, and this athena's `bin` first on PATH.
  `--approve` trusts the worktree's own Pi files for that run, as spawn marks a Claude worker's folder trusted.
- **Goal.** Pi has no `/goal`. Its goal goes to its inbox in words (`Your goal: <condition> Your brief is ...`), with
  the same clauses on the report and scope. Instead of SendMessage, it is told its report is how HQ hears from it.
- **The report gate.** `pi-extension/athena.ts` sends `athena hook` the events Claude Code's hooks send:
  `session_start` is SessionStart, `before_agent_start` is UserPromptSubmit, `agent_before_settle` is Stop,
  `session_shutdown` is SessionEnd, and a bash `tool_call` is PreToolUse. The gate's `block` at a Stop becomes one more
  turn carrying the gate's reason, so a Pi turn can't end without a report filed during it, as a Claude's can't. A run
  that ends with no Stop (aborted with Escape) sends an idle Notification. `rules.py` blocks the same git commands.
- **State.** Pi reports its own working, idle, done and blocked state to Rex (OSC 7501), which `agents.state` reads as
  it reads Claude's; a failed run (`error`) reads as idle. Pi sets its process title to `pi`, which hides its
  `--name`, so the extension writes `run/<name>.pi.json` with its pid, and a Pi counts as its worker's only under that
  pid. `athena status`, the board and the dashboard mark the row `[pi]`, and the watch tells its changes as it does a
  Claude's.
- **Messages.** `athena send <name> "<text>"` (and `nudge`, `amend`) write to `run/inbox/<name>/`. The extension reads
  it once a second and gives each message to Pi as the human's own words, as a follow-up while it works. Nothing is
  typed into Pi's editor. SendMessage doesn't reach Pi.
- **Elsewhere.** Retire asks Pi to quit through the inbox, then closes its window and kills it, as for Claude. Revive
  runs its launcher again, which brings back the same conversation (`--session-id`, no `--resume`). Doctor checks that
  its extension said hello. `athena progress` skips it, as there is no band without Claude's task tools. Flame has none
  of its time or tokens, as it reads Claude's transcripts. The usage-limit reader never reads its screen.

## `athena spawn --cloud`

Runs the worker as a Claude Code cloud session (Claude Code on the web) instead of a local worktree and Claude:

```
athena spawn --cloud --repo <path> --branch <branch> --name <name> --brief <file> --goal "<condition>" [--start <ref>] [--no-pr] [--environment <id>] [--model <m>] [--effort <e>]
```

- **Launch.** The mechanism is Claude Code's own `claude --cloud "<task>"`, which, as its docs say, clones the current
  directory's GitHub remote at the current branch. So spawn pushes the branch to origin first (as it is there, or new from
  `--start`, else from what a local worker's branch would start from), adds a throwaway worktree on it, runs
  `claude --cloud` there and removes that worktree, and the local branch it made for it, as soon as the command returns.
  `claude --cloud` refuses to start a session without an interactive terminal, so spawn runs it on a pseudo-terminal of its
  own. The session starts in auto permission mode (`claude --cloud "<task>" --permission-mode auto`): no one is at a cloud
  worker to answer a permission prompt, and without the flag it would start in Accept edits and stall at the first one.
  The folder is marked trusted first, as a local worker's is; if Claude's trust prompt comes anyway, the launch fails
  at once and says so. One that keeps running after letting go of its terminal is killed 10 s later, with anything it
  started; the launch stands if it had printed its session link. Nothing stays on this Mac but its Rex window (below): no
  worktree, no branch, no settings file.
- **Environment.** `--environment <id>` runs the session on that Claude Code cloud environment. A self-hosted id
  (`ccpool_…`) is passed to `claude --cloud "<task>" --permission-mode auto --environment <id>` as written. Claude Code (2.1.x)
  refuses an Anthropic-hosted id (`env_…`) on that flag, so for one of those spawn writes `remote.defaultEnvironmentId` into the
  throwaway launch folder's `.claude/settings.local.json`, which is what the CLI reads for a launch, and passes no flag; the
  folder is removed with the launch. Without the flag the session runs on the account's default environment. Spawn itself
  refuses the flag without `--cloud`, and an id that is empty, starts with `-` or has anything but letters, digits, `_` and
  `-`, before it makes anything. The environment named by `rex.cloud_link_environment` makes a
  [linked cloud worker](#a-linked-cloud-worker-athena-cloud-link).
- **Task.** The session's first message is the brief's text (its file is on this Mac, out of the session's reach), the goal
  in words, and how to work from there: keep every work item in its work folder (below), commit and push to `<branch>` only, open the draft PR with `gh api` (the cloud's
  GitHub proxy refuses `gh pr`, which uses GraphQL), and report as below.
- **Model.** The worker runs on `--model` and `--effort`, else athena's configured `model` and `effort`, like a local one; the
  ledger keeps both, and a handover goes on with them. They are passed to `claude --cloud` as its own flags. Claude Code's docs
  don't say it takes them there, but 2.1.358 does. For a [linked cloud worker](#a-linked-cloud-worker-athena-cloud-link) they go
  to the Claude in the runner's terminal, which is the worker; the session's own Claude only keeps the VM awake and runs on Claude
  Code's default.
- **Refusals.** An origin that isn't on GitHub. A repo with nobody to commit as (see **Whose commits**). `--agent pi` and `--ultracode`. A goal or prompt is required. A `claude --cloud`
  that exits non-zero fails the launch, and a session that says the branch is not on GitHub is refused too.
- **Ledger.** `cloud: true`, `session_url` and `cloud_session`, `environment` when one was given, and `path` empty. `claude --cloud` prints `Created cloud
  session: <title>`, then `View: https://claude.ai/code/session_…`, and exits; spawn takes the first such link. Its output
  is not documented, so when it prints none, the worker is still live and spawn says so: find the session at claude.ai/code. `athena status`, the board and the dashboard mark it `[cloud]`; `athena status <w>` and the launch output name its environment, if it has one.
- **Warning.** The launch says on stderr that a cloud worker can't reach local-only resources: local files, VPN-only hosts,
  local secrets, tools installed only here.
- **Capacity.** It counts toward the cloud limit (`cloud_workers`, 40 by default), not toward the local worker cap
  (`max_workers`, `hard_cap`) or this Mac's memory, disk and load budget: local workers at their cap leave room for cloud
  ones, and the other way round. `--force` doesn't go past the cloud limit. `athena status` counts the two apart. See
  [docs/configuration.md](configuration.md#worker-caps).
- **Reports.** athena doesn't run in the cloud, so there is no Stop hook and no `athena report`. The worker files its report
  as the last commit on its branch, an empty one: `git commit --allow-empty -m "athena report: DONE" -m 'ATHENA-REPORT
  {"status":"DONE","verify":"make check -> pass","decisions":[],"concerns":[],"outside":[],"summary":"..."}'`, then pushes it. Each watch
  loop fetches the branch, at most once a minute, and writes what it finds to `workers/<name>.json` as the gate writes a
  local report: `head` is the report commit, and `pr` the branch's open PR. A DONE is held to the gate's rules: VERIFY
  passing, and an open PR unless the worker was launched with `--no-pr`. One that fails them shows as `idle-unreported`, with
  the reason as its summary. A commit after the report means the worker is working again; its report stays as its last
  report. `athena status <w>` then shows it like a local one. The report commits are empty, so a squash merge drops them.
- **Watch.** Its PR, checks, review threads and conflicts are followed from the branch exactly as for a local worker.
- **Messages.** `athena send <w> "<text>"` and `athena nudge` go through Claude Code's documented follow-up, `claude -p
  "<text>" --cloud <session>`. A slash command, `athena keys` and `athena screen` are refused: there is no terminal here.
  HQ's SendMessage doesn't reach a cloud session. `athena amend <w> --no-pr` works; a new condition is sent with `athena send`.
- **Its work folder.** Every work item of a cloud worker (notes, reports, scripts, screenshots, drafts) stays inside its
  checkout. What belongs in no PR goes in `.athena/` there, which ignores itself, so it never enters the PR's diff. Only
  temporary files (`/tmp`) and tool caches may be elsewhere. The first message says so and has the worker run
  `.athena/workdir.py setup` (`cloud/workdir.py` in athena):
  - **A guard.** Claude Code reads no settings of athena's in a cloud session: `--settings` given with `--cloud` is dropped,
    and of a repo's settings only its committed `.claude/settings.json` is read. So `setup` adds a `PreToolUse` hook to the
    VM's own `~/.claude/settings.json`, which refuses Write, Edit and NotebookEdit outside the checkout, temp and caches. It
    works at once.
  - **A check.** A shell command gets past that hook, so `workdir.py outside` and `handover` also list the files changed outside
    since the start, another repository or a folder with many as one entry. The system's folders, where installs go (`/usr`,
    `/etc`, `/var`, `/opt`), are not looked at. The report carries what is left in `"outside"`: a DONE with any is not accepted, and in another report
    each is a concern. `athena handover` refuses until they are moved in or confirmed temporary.
  - **No branch of athena's.** The worker's `--branch` is the only branch it has. Spawn puts that one file on origin as
    `refs/athena/workdir/<its hash>`: a ref outside `refs/heads` that points at the file itself, so there is no branch, commit or
    CI run, and nothing of the work is in it. Every worker of the repo uses the same one, and athena never deletes it.
  - **Its notes stay in its VM** until a handover, and never go to GitHub, so a public repository is as good as a private one.
    They come to this Mac through the session itself ([`athena handover`](#athena-handover-worker)); a linked worker has no
    handover, so ask it for what must be kept before you retire it. A cloud session archived or
    reclaimed before that takes them with it: what must last belongs in the report or the PR.
- **Whose commits.** Everything athena commits for a worker, and what a cloud worker commits, is under the human's name: the
  repo's `rex.repos.<repo>.identity`, else the `user.name` and `user.email` git resolves in the repo. `setup` sets it in the VM's
  checkout, whose git is otherwise Claude's, and so does a linked worker's agent. With neither, `spawn --cloud` and `handover`
  refuse before anything is made. A repository's rule about the author's email then holds for report commits too.
- **Its Rex window.** Spawn opens a window named `☁ <name>` in the repo's Rex session, beside its local workers', running
  `athena cloud-pane <name>`: a short header (state, branch, last report), the conversation drawn as Claude Code draws it, and a
  box to type in. What you type goes to the session.
  - **Enter** sends, by `claude -p --cloud`, Claude Code's own follow-up. The message is in the conversation at once, marked until
    the session has it, or with why it could not be sent. One sent while the worker is busy waits its turn in the session. A slash
    command that takes its value with it works too (`/model sonnet`). **Option+Enter**, **ctrl+j** or a `\` before Enter makes a
    new line, a paste of several lines stays one message, and the usual editing keys work.
  - **Tab** shows the status card: name, branch, state (as `athena status <w>` has it), the last report with its verify and
    concerns, and the link; Tab again goes back. A worker with no session on record has only the card.
  - **ctrl+o** opens the session's claude.ai/code link in the browser (macOS `open`). A worker whose launch printed no link
    says so instead; find the session at claude.ai/code.
  - **ctrl+d** with nothing typed closes the pane. The watch and the doctor then leave its window be: neither brings it back, and
    the doctor no longer counts it. Running `athena cloud-pane <w>` again, in that window or any terminal, shows it and hands it
    back to their care. **ctrl+c** only clears what is typed.

  It is a view, not Claude Code's own terminal. Claude Code can't attach one to a running cloud session (`claude --cloud
  <session>` without `-p` answers `Attaching to an existing cloud session is not enabled for your account`), and has no stream of
  its events, only a tool that is asked for what is new. So a headless `claude -p` with a small mod (`cloud/events-mod`) calls that
  tool and drops the prompt: no model runs. It asks about twice a second while a turn runs, every 2 s after one has ended, and
  after two more quiet minutes it ends that `claude` (about 200 MB) and asks every 30 s; a message from the window or `athena send`
  brings it back within seconds. Output is on screen about half a second after the session has it (2 to 4 s before). What it can't do:
  - show text as it is written: a message or a command's output comes whole, once it is finished;
  - stop a turn: nothing is documented that does what Esc does. Use the browser;
  - say which result is whose when calls ran side by side: results come without their call, so those are drawn under the group;
  - show all of a long output: four lines of it, as Claude Code does, and no way to open the rest here.

  The colours are Claude Code's, dark or light by the `theme` in `~/.claude/settings.json`; a command's own colours are shown too.
  A shell stays in front of the pane's program, as Rex draws a tab's icon from the foreground one.

  `athena cloud-pane <w> --once` prints the status card once. The window is only a view: closing it never retires the worker, and
  the worker's place in Rex is kept apart from a local worker's (`cloud_pane` in the ledger), so `send`, the watch's
  close-means-retire and revive's relaunch never take it for a Claude here. After a Rex restart, which keeps the window but
  drops what it ran, the pane stops beating, and the watch opens it again in a new window within about two minutes
  (time the Mac slept doesn't count, so a closed lid replaces nothing). A retire and a repair take the same lock, so neither
  leaves a window behind. A
  window that is gone is the doctor's: `cloud-pane:<name>` fails, and its repair opens it again. If Rex is down at spawn,
  the session is launched all the same, and spawn says the doctor will make the window. `athena sessions` counts a repo
  session holding only cloud windows as a worker's, never an orphan to close.
- **Retire.** `athena retire <w>` tells a session that is still working to stop and push nothing more, records the worker
  retired, closes its Rex window (and the repo's session, if that was its last window), and never touches its branches. Claude
  Code documents no command, flag or API that archives a cloud session, only the menu at claude.ai/code, so it prints the
  session's link to archive it there.
- **On this Mac instead.** [`athena handover <w>`](#athena-handover-worker) continues it as a local worker.

## `athena handover <worker>`

Continues a live cloud worker as an ordinary local worker, on the same branch, under the same name:

```
athena handover <worker> [--push-timeout <s>] [--temporary <path>]... [--fresh] [--goal "<condition>"] [--model <m>] [--effort <e>]
```

1. **Asks it to push.** `claude -p --cloud` tells the cloud worker to commit and push everything (a WIP commit is fine), move
   its work items into `.athena/`, and stop. The message carries the setup too, so a worker launched before there was a work
   folder can be handed over.
2. **Waits for the push,** up to `--push-timeout` seconds (900). The worker runs `workdir.py handover <id>`, which checks that
   nothing is uncommitted, unpushed or stashed, and prints a record of that with `.athena/`, packed and checksummed. athena reads
   both from the session's events, as the VM's GitHub proxy lets it write to nothing but a branch. What is more than one event
   shows comes in parts, one command each. The wait ends when all of it is there and origin's branch is at the commit it names. If it never comes, the command says what it saw (the branch still where
   it was, what is not committed, a push after the record) and gives the session's link.
3. **Refuses while a file would be lost:** one outside its work folder, one inside it that git ignores or whose name reads
   as a secret, or one in `.athena/` that is too large to come: all of it may be about 63 KB packed (some 250 KB of notes), as it
   passes through the worker's own conversation. The worker moves it into `.athena/`, or you confirm what is temporary with `--temporary <path>`, once per path
   the refusal names. Caches are skipped, and ignored build output (`dist`, `build`, `target`) is only named.
4. **Makes the local side** with `athena spawn`'s own steps: the worktree at `<worktree_root>/<repo>/<slug>`, the repo's setup,
   settings, hooks, report gate, folder trust and Rex window. `.athena/` is put back in the worktree, ignored there too. The
   local worker cap and this Mac's budget apply (`--force`, `--force-budget`).
5. **Flips the ledger entry** from cloud to local. It is the same entry, so its name, brief, goal, ticket, Slack thread, review
   rounds, reports, timebox and the items with `--worker` stay. `from_cloud` records the session it came from.
6. **Brings the conversation** with `claude --teleport <session>`, run in the new worktree. A teleported conversation would keep
   the system prompt the cloud recorded, so it starts with `--system-prompt-snapshot off`, and the worker rules hold. If teleport
   fails (it needs a claude.ai sign-in on the session's own account), or with `--fresh`, a new conversation starts from the
   brief and a summary made from the session's events and last report. Either way its goal goes out again as a local `/goal`. The
   summary and a note of what changed are beside its brief, `briefs/<name>.cloud-session.md` and `briefs/<name>.handover.md`.
7. **Leaves the cloud session.** Its cloud window closes and its link is printed, to archive by hand (see **Retire** above).
   It was told to stop, so only the local copy pushes.

A failure before step 6 is through removes what was made here and leaves the worker the cloud worker it was; `athena send <w>
"carry on"` puts it back to work. `athena retire` treats a handed-over worker as any local one, so it asks about the work files in
`.athena/`, which git ignores, before it lets the worktree go; `--force` copies them to the trash first.

## A linked cloud worker, `athena cloud-link`

A cloud session has no terminal: its Claude runs headless, so there is no screen to attach to
([docs/research/cloud-stream.md](research/cloud-stream.md)). A **linked** cloud worker has one all the same. It is a second,
interactive Claude Code in tmux on the same VM, started by athena, and the session's own Claude only keeps the VM awake (the
*keeper*). The VM joins your Tailscale tailnet, and so does athena, each on its own outbound connection: nothing listens on this
Mac.

```
athena spawn --cloud --environment <the link environment> --repo <path> --branch <branch> --name <name> --brief <file> --goal "<condition>" [--model <m>] [--effort <e>]
```

A worker is linked when its `--environment` is the one in `rex.cloud_link_environment`. What changes from a cloud worker
without the link:

- **Its Rex window is its terminal.** `athena cloud-pane <name>` runs `ssh -tt root@<runner> tmux -u attach`: Claude Code's
  own screen, typed into as on a laptop (Esc, shift+tab, slash commands, permission prompts). tmux's status line names the
  worker. **ctrl-b d** detaches to the status view described above, where any key goes back in, **Enter** opens the session in
  the browser and **q** quits.
- **When the stream stops, the window says so.** It shows `stream stopped (ssh exit N): reconnecting every 3s` over the
  session's events (the cloud pane's own live view, read only while the terminal is not there), and attaches again as soon as
  the runner answers. tmux repaints the screen as it is then, so nothing is shown twice. The events are the session's, which
  for a linked worker is the keeper: they show whether the VM is awake and what the keeper last did, not the worker's turns.
- **`athena send <w> "<text>"` is pasted into that terminal at once**, over the same SSH connection (kept open and shared). Each
  message has a number and is acknowledged. With the link down it stays queued, goes the session's way meanwhile (`claude -p
  --cloud`, where the keeper passes it on with `athena relay <n>`), and is sent again when the link is back; the runner pastes
  a number once and in order, however it arrived, and never into a dialog or into the shell left when Claude exits: what can't
  go in yet waits on the runner and goes in when the prompt is back (`sent (held on the runner …)`).
- **`athena screen <w>`, `athena keys <w> <key>...` and a slash command with `athena nudge`** work as for a local worker: the
  screen is the runner's terminal, the keys are pressed there (`esc`, `shift+tab`, `ctrl+u`, `enter` …), and a bare slash command
  gets its second Enter. A cloud worker without the link still has no terminal, and says so.
- **The worker reports with `athena report`, and asks with `athena msg "<text>"`, on the runner.** Both append to a numbered
  outbox there. The worker's window reads it over an open SSH channel and tells HQ's inbox as each entry arrives; it keeps the
  number of the last entry it took, so a dropped connection loses nothing and repeats nothing. With the window closed, the
  watch reads the outbox once a minute instead. A report that came this way is recorded like a local one, with the branch's
  head and its open PR looked up when it arrives.
- **`athena status <w>` and the pane name the path in use**: `link: tailnet, up since 12:01:07; nothing queued`, or `link:
  tailnet, down since … (why); 2 queued; messages go by `claude -p --cloud` and reports by the branch meanwhile`.
- **Idle, sleep and wake.** Anthropic pauses a VM about five minutes after its session goes idle, and everything running in it
  stops; its files stay. The keeper holds a command open (`athena-hold`) so that doesn't happen under a working worker. When a
  VM does pause, the next message wakes it: the keeper joins the tailnet again as a new node, the window finds the newest
  node of that name, and the agent resumes the worker's Claude by the id it started it under (`claude --resume <id>`), so its
  own conversation goes on, not the keeper's. Nobody has to send that message: a runner that stays off the tailnet for 90
  seconds is woken through its session by the window (or, with the window closed, by the watch), and HQ is told. If it stays
  away it is woken again after 5, then 10, then 20 minutes; after that athena stops waking it and tells HQ once that it
  stopped and why (a join that keeps failing, or a session that is gone, is a person's to look at).
- **A rebuilt VM.** A paused VM can be reclaimed, and comes back with none of its files. Each runner has an id of its own; when
  it changes, both sides' message numbers start over, the agent and the task are copied again, the worker's Claude starts
  again from its task and its branch, and HQ is told. What was only on the old VM is gone.
- **Retire.** `athena retire <w>` also lets the keeper go and logs the runner out of the tailnet, so its node is gone at once
  rather than when an ephemeral node times out.

- **No handover.** `athena handover <w>` refuses a linked worker: the conversation it would bring over is the keeper's.

`athena cloud-link status [<w>]` prints athena's own Tailscale state and each linked worker's link; `athena cloud-link up` and
`down` start and stop athena's node, and one taken down stays down until `up` (nothing that uses the link brings it back); `athena cloud-link ensure <w>` brings a worker's terminal up without opening its window;
`athena cloud-link measure <w> [--count N]` types N keys into the live terminal from this Mac and times each until the runner
has painted it back, times a command over the shared connection and messages both ways (median and p95), and types three
short lines into the worker's terminal to time a send.

**What it needs, once.**

1. In the tailnet's access rules: the tags `tag:athena-cloud` (a runner) and `tag:athena-hq` (athena here); a grant from
   `tag:athena-hq` to `tag:athena-cloud` on `tcp:22`; an SSH rule accepting `root` on `tag:athena-cloud` from `tag:athena-hq`
   (and from your own user, if you want to SSH in from your other devices); and **no rule whose source covers the runners**.
   The default policy's allow-all has `"src": ["*"]`, which does cover them: make it `"src": ["autogroup:member"]`, which is
   your own devices. A `tests` block that denies `tag:athena-cloud` everything keeps it that way on every save.
2. Two OAuth clients scoped to auth keys, one per tag. The `tag:athena-hq` one's secret goes in
   `~/.config/athena/tailscale-hq.secret`, mode 0600 (`rex.cloud_link_secret` names another place).
3. A Claude Code cloud environment at claude.ai/code: network access **Limited** with `tailscale.com`, `*.tailscale.com` and
   `*.tailscale.io` allowed; the setup script in `athena/caps/cloudlink/setup.sh`, which only installs Tailscale; and one
   **network secret** for `api.tailscale.com`, path `/api/v2/oauth/token`, header `Authorization`, prefix `Basic`, value the
   base64 of `<client id>:<client secret>` of the `tag:athena-cloud` client. Its id (`env_…`) goes in
   `rex.cloud_link_environment`. Environments can only be edited there, not from the CLI.
4. `tailscale` and `tailscaled` on this Mac's PATH. athena runs its own in userspace mode under its state directory: no root,
   no system VPN, and your own Tailscale, if you run one, is not touched.

**Where the key is.** The `tag:athena-cloud` credential is never in the VM: Anthropic's proxy adds it to the one token request
after that request has left. What the VM does hold, briefly, is a token good for an hour that can only make keys for that tag,
and a join key that works once and expires in two minutes; what either can do is add a node that reaches nothing. Any process
in the VM can ask for another, the worker's Claude included: the secret hides the value, not the use, which is why the tag has
no access.

**Measured** on three throwaway workers ([the live run](research/cloud-stream.md#the-live-run) and
[durability](research/cloud-stream.md#durability-live)): a key typed in the window was painted back in 91 ms (median; p95
100 ms); a worker's message reached this side in 175 ms (p95 212 ms); a send was taken by the runner in about 340 ms. After a
two-minute drop of athena's node the window was attached again 8.5 s after it came back; after its window was closed and its
viewer killed, 1.6 s after athena's repair; after ten minutes with this side's processes stopped, the screen was right
again within 17 s; and a runner that was paused with nobody sending anything was woken by the window itself and attached
again 114 s after the pause. In each, what was typed before and after was on the runner's screen once.

**What it is not.** Its window reports no status to Rex, so its tab has no badge (the runner's Claude is not in a Rex
terminal). Between reports `athena status` shows it `working`. A node that a pause killed stays in the tailnet's list,
offline, until Tailscale removes it; only a retire removes one at once. A runner can read the names of the devices allowed to
reach it, though it can open no connection to them. This Mac really asleep, Rex really restarted and a VM rebuilt were not
seen, only simulated or unit-tested. The session at claude.ai/code, its events and `claude -p --cloud` show and reach the keeper, not the
worker; the worker's transcript is a file on the VM. Running a second Claude on the session's sign-in is documented nowhere
and can stop working without notice. The keeper costs one short model call about every nine minutes while it holds.

## `athena spawn --start <ref>`

A new branch starts from origin's default branch, or from the local one when that is ahead of it. `--start` names an exact commit,
tag or branch to start from instead. It is refused for a branch that exists already, here or on origin, and for a ref that names
no commit. A repo's own `worktree_command` gets it too ([configuration](configuration.md)).

## `athena spawn --no-pr`, `athena amend <worker> --no-pr`

For work that ends without a PR: an investigation, a plan, a local mockup, a branch that lands some other way.

- **At launch:** `athena spawn --no-pr` keeps `no_pr: true` in the worker's ledger record and adds "This work needs no PR" to
  its goal. Leave the PR out of the `--goal` condition: one that asks for a draft PR is refused with the flag.
- **On a live worker:** `athena amend <worker> --no-pr` sets it, and the next DONE needs no PR. With a condition as well, the
  goal is restated too. Without one, nothing is sent to the worker: a goal it already has stays as it is, and one still waiting
  to be sent says it as well. A worker can't set it on itself.
- **What it changes:** only the gate's PR rule. A DONE still needs VERIFY passing at the worktree's HEAD. It doesn't forbid
  pushing: the brief says that.
- **On the dashboard:** its DONE shows as `finished, not retired yet` under Done. A BLOCKED or NEEDS_CONTEXT one is still in
  Needs you.

## `athena report`

A worker files its report with this, in its own session, instead of typing it into the chat:

```
athena report --status DONE|DONE_WITH_CONCERNS|IN_PROGRESS|BLOCKED|NEEDS_CONTEXT --verify "<command> -> pass|fail" \
  [--decision "<one short line>"]... [--concern "<one short line>"]... [--summary "<a sentence or two>"]
athena report --unchanged
```

- **Who:** the worker named by `ATHENA_WORKER`, which spawn sets in the worker's environment. Anywhere else it refuses.
- **What it fills in:** `head` is the worktree's `git rev-parse HEAD` (the worktree on record in the ledger, else the current folder), and `pr` is the open PR for the worktree's branch, asked of `gh` only when `origin` is on GitHub. No open PR, or a repo off GitHub, leaves it empty. If `gh` cannot say, the PR is left empty and the command prints why.
- **What it writes:** the report, with the same fields a typed line had (`status`, `pr`, `head`, `verify`, `decisions`, `concerns`), goes into the worker's status file `workers/<name>.json` as `filed`, under the hook's own lock. `--summary` stands in for the worker's last words. Without it, the final chat message is the summary.
- **When it counts:** at the turn's Stop. The report gate takes in the report filed this turn and moves it to `report`, the field status, watch, review and the dash read. A turn with none filed is sent back, as before. A DONE or DONE_WITH_CONCERNS still needs `--verify "... -> pass"` at the worktree's HEAD, and a PR when the repo is on GitHub, unless the worker was set to need none (`--no-pr`). Every Stop uses up what was filed, accepted or sent back, and so does a new prompt. A turn that is sent back, or that goes on after another Stop hook, needs a new filing.
- **Refusals:** a DONE the gate would refuse is not filed. The command prints the gate's reason and exits 1, so the worker can fix it and file again.
- **Nothing new to say:** `athena report --unchanged`, with no other flag, files the worker's last DONE or DONE_WITH_CONCERNS again as it was: status, PR, head, verify, decisions, concerns and summary. It is for a finished worker that a message woke with nothing to do: its turn can end, its full report stays, and the watch marks the repeat `quiet`, so HQ is not woken again. A DONE the watch has not told yet (the message came before it looked) still wakes HQ. It is not filed, and one sentence says what to run instead, when there is no earlier report, the last one was not a DONE, a newer one was filed and dropped before its turn ended, or the worktree's HEAD has moved since. The last report's summary is kept apart in the status file as `last_summary`, since a turn the gate sends back overwrites `summary`.
- **Waiting on a resource:** `--waiting <resource>` (a few words: `env`, `vm`, `load`) adds `waiting` to the report: the worker waits on a resource, not on the human. A linked Slack thread then shows `paused` instead of `question` ([`athena thread`](#athena-thread)). Nothing reads the concerns' words for this.
- **Output:** one line, `report filed: <STATUS> @ <head>, pr <url|none>, verify <...>`, which is what a goal evaluator reading the transcript sees.

**Typed lines still work.** A worker started before this command can still end its message with `ATHENA-REPORT {...}`. When nothing was filed this turn, the gate parses that line as it always has and writes it to the same `report` field. When both are there, the filed report wins. A worker whose settings, written at its spawn, have no permission rule for `athena report` would stop at a prompt running it, so when the gate sends its turn back it also shows that worker the typed line.

## `athena thread`

Keeps one status reaction on each linked Slack thread root in step with its work, so the status never depends on someone
remembering to swap it.

```
athena thread link <worker|item> <channel> <ts> [--sticky <status>]
athena thread unlink <channel> <ts>
athena thread list
athena thread sync [--dry-run] [--force]
athena spawn ... --slack-thread <channel>:<ts>
```

- **Links:** `link` ties a thread (its channel id and its root message's ts, both from the thread's link in Slack) to a worker or
  an item, in `thread-links.json` in the state dir. A name that is both a worker and an item is said as `worker:<name>` or
  `item:<id>`. A thread can have a worker and an item both; a worker or an item has one thread, so linking it again moves it.
  `spawn --slack-thread <channel>:<ts>` links the new worker at launch, the thread checked before anything launches. An item with
  no worker linked covers work that has none; an item's own `workers` stand in when the link names no worker. `unlink` forgets
  a link and leaves the root's reactions as they are.
- **The status:** computed by fixed rules from athena's own data: the ledger, the worker's latest report, the watch's snapshot of
  its PR (else a read from GitHub, kept 5 minutes), its unresolved review threads, the linked open items and HQ's review. The
  rules and their order are in [configuration](configuration.md#slack-thread-status) and in one file,
  `athena/caps/threads/rules.py`. None matching leaves the root alone.
- **The swap:** reads the root's reactions (`reactions.get`) and, among those the token's user put there, removes every mapped
  one but the status's own and adds that one if missing (`reactions.add`, `reactions.remove`), so exactly one mapped reaction
  remains. Reactions not in the map, and anyone else's, are never touched. It never posts a message and never reads a thread's
  text.
- **Sticky statuses:** one listed in `thread_status.sticky` stays on the root over every rule except `question` and `approval`,
  and comes back once neither applies. Put its emoji on the root by hand, or link with `--sticky <status>`; removing it by hand
  while it shows forgets it, and `--sticky ""` clears it.
- **When Slack is called:** each watch loop computes every link's status from files and, on a thread of its own, calls Slack only
  for a link whose status differs from the one it last applied, or whose last check is older than
  `thread_status.refresh_minutes`. A failed call waits 5 minutes for that link; a rate limit or a refused token holds every
  call for 5 minutes.
- **`list`:** each link, what it is linked to, its computed status (and sticky one), and the status last applied.
- **`sync`:** one pass now, printing per thread `<channel>:<ts>  <worker/item>  <status>  +<added> -<removed>`. `--force`
  reads every root, however fresh. `--dry-run` reads the roots (or, with no Slack here, uses the reactions the last sync saw)
  and prints the computed status and planned swaps without calling Slack's write methods. It exits 1 when a call failed.
- **Slack:** the doorbell's token (the `athena-slack` Keychain item), which needs the `reactions:read` and `reactions:write`
  scopes. Like every Slack call, it goes through the door to the real world, so a lab or test never reaches Slack.
- **Resources:** `athena report --waiting <resource>` and `athena item add|edit --waiting <resource>` (`""` clears it) say
  that work waits on a resource (an env slot, a VM, the Mac's load). That is what `paused` reads.

## `athena heavy`

Runs a heavy command (a build, a test run) in one of a few slots shared by every session, when the Mac has room:

```
athena heavy [--wait <seconds>] -- <command>
athena heavy --status
```

- **How many at once:** `heavy_slots` under `rex` in `config.json`. The default is 1. A command that is already waiting sees a
  change; one that is running is never stopped by it.

  ```json
  {"rex": {"heavy_slots": 3}}
  ```
- **Order:** first come, first served. Whoever is first in line waits for a slot and for room, and nobody behind it goes ahead.
  A waiter that died leaves the line at once. One that is suspended is passed over after 30 s and keeps its place.
  One suspended in the very moment it holds the line stops new starts until it goes on or ends; the others still give up at their
  `--wait`, and say so.
- **Room:** each start checks free memory (25%), free disk (10 GB) and load (3 per core), one start at a time. A command that
  started in the last 30 s may not show in those readings yet, so each one raises what the next start needs by 10 points of memory,
  2 GB of disk and half a core's load per core.
- **Go:** with more than one slot, the command's `GOMAXPROCS` is at most the Mac's cores divided by the slots (5 on 15 cores with 3
  slots), as Go runs that many compilers and test binaries at once. A smaller value already set stays, `GOFLAGS` is left alone, and
  a command that sets its own keeps it. With one slot nothing is changed.
- **How many processes:** the command and all it starts, detached copies included, can bring the Mac to 300 processes more than ran at its
  start (`heavy_processes`, [configuration](configuration.md#limits-on-what-a-workers-commands-may-start)). macOS refuses the next one.
- **`--wait`:** 1800 s by default. Past it the command is not run: exit 75, and why on stderr. Otherwise the exit code is the
  command's own, or 127 when it did not start.
- **`--status`:** one line for each command that holds a slot or waits, in order: the worker (or the folder, outside a worker), its
  pid, since when, and the command.
- **A killed `athena heavy`:** its command runs on and keeps the slot until it ends; `--status` says so. What a command leaves
  running after it ended, such as a daemon, never keeps a slot.
- **An older athena beside it:** 1.0.3 and older know one lock, `locks/heavy.lock`, and the last free slot always needs that lock. So
  an older `athena heavy` that still runs or waits after an install takes one of the slots, never one more. `--status` shows it as
  `an older athena`, and one that waits is given the slot before newer commands.

## `athena runaway`

A small job of its own looks at every local worker's processes each 2 seconds, whether or not HQ runs. When what one worker started
multiplies past `runaway_processes`, or takes the memory the Mac is running out of (`runaway_memory`), it freezes those processes and the
watch tells HQ once: which worker, how many processes, which program, how much memory.

```
athena runaway                    what each worker runs now, what is frozen, and what the check itself costs
athena runaway release <worker>   lets the frozen processes go on
athena runaway kill <worker>      ends them
```

- **Frozen, not killed.** They stop where they are and keep their memory until someone decides. That is HQ's to say: a worker can't
  release or kill its own.
- **What is frozen:** everything the worker's Claude started, detached copies and its MCP servers included. Never the Claude itself, HQ,
  another worker, or athena's own commands.
- **Only what is proven to be a worker's.** Either its parents lead back to that worker's Claude, or it still carries that worker's name
  and pane in its environment, and macOS counts it to the same group as that Claude. An app a worker opened (`open -a ...`) has a group of
  its own, so your browser is never frozen, whoever opened it. Anything else is left alone, and HQ is told that something multiplies that no worker could be tied to.
- **When it can't protect you** it says so: if macOS doesn't tell which group a worker's processes run in, none of them is signalled, HQ
  is told once they pass the limit, and doctor's `runaway` line fails with `not protecting <n> processes`.
- **On a full disk** all of this still works: what is frozen is then kept in memory until there is room, or the Mac restarts.
- **After a release** the worker may run twice as many processes as it had, and for 10 minutes isn't frozen for low memory unless less
  than half of `runaway_memory` is left.
- **It runs as a launchd job,** `runaway`, which `athena services install` adds. After an update that brings it, doctor starts one in the
  meantime. Quit athena stops it. `athena doctor` has a `runaway` line: whether it looks, what it costs (0.9% of one core and 28 MB with 22 workers and 900 processes), and what is frozen.

## `athena crash`

Why the Mac last went down, and what athena's workers were running at that moment. After a crash the watch sends HQ one line: when, the
reason from macOS's newest panic report, the memory helper's last look, and which workers ran what. `athena crash` prints all of it, with
the whole commands. `--json` for data.

- **What counts as a crash:** a panic report written since the Mac came up, or a restart that never told athena's runaway job to end, as a
  power cut or a forced restart doesn't. An ordinary restart or shutdown says nothing.
- **Workers held after a crash.** A worker that had a heavy slot, or a command running for more than a moment, does not come back by
  itself: going on could take the Mac down again. Its worktree and conversation stay, and HQ is told what it ran. Every other worker comes
  back as always.

  ```
  athena revive --release <worker>   brings it back; it is told what happened, and to check with HQ before that command again
  athena retire <worker>             ends it
  ```

  It stays held, over more restarts too, until one of the two. A Rex restart without a crash holds nobody.

## `athena memory`

What takes the Mac's memory, from a small helper that runs as root. It is optional and everything else works without it. It is there
because only root may read how much memory a system extension uses, such as an endpoint security agent, and because its file is still there after a crash.

```
athena memory [<count>]   its last lines (12, a minute), and the commands below with their full path
```

Install it, or update it, yourself. athena never runs it as root or installs it:

```
sudo <athena>/scripts/memory-helper/install.sh
sudo <athena>/scripts/memory-helper/uninstall.sh
```

- **What it adds:** the program `/usr/local/libexec/athena-memory` and the job `/Library/LaunchDaemons/athena-memory.plist`, both root's.
  It is built from the one C file beside the script, by your account and not by root. It needs Xcode's command line tools. macOS may say
  that a background item was added: leave it allowed.
- **What it writes:** one line every 5 seconds to `/var/log/athena-memory.log`, which anyone can read: the memory and CPU of the system extension that holds the most;
  swap, compressed and free memory; how many processes run and how many start each second; and the six programs that hold the most, with
  how many of each. Names only, never what a program was started with. Each line is on the disk before the next look. At 5 MB the file is
  moved to `athena-memory.log.1`, over the one before.
- **What it can't do:** it takes no input, starts no program, and changes nothing else.
- **What uninstall takes out:** the program, the job and both files.
- **`athena doctor`** has a `memory-helper` line: that extension's memory now, or that the helper is not installed (which is no failure), or
  that it has stopped writing.

## `athena hq`, `athena hq rotate`

`athena hq` (or `athena hq open`) shows HQ, or brings it back on its last conversation when its Claude is gone. `athena hq rotate` replaces
HQ with a fresh one that starts from a handoff; what it does then is written to `logs/hq-restart.log` in the state dir. What each does depends on
where HQ's Claude is:

| HQ's Claude | `athena hq` | `athena hq rotate` |
|---|---|---|
| runs in its window, idle, nothing typed | shows it | ends it and starts a fresh one |
| runs in its window, busy or with text in its box | shows it | waits up to two minutes, then skips |
| gone: it ended, crashed or was stopped | resumes its conversation | starts a fresh one |
| runs in the background, idle | starts nothing; prints how to attach to it or stop it | stops it and starts a fresh one |
| runs in the background, busy or not known to be idle | starts nothing; prints how to attach to it or stop it | waits up to two minutes, then skips |
| can't be told, as `ps` or Rex doesn't answer | starts nothing | skips |
| gone, but `claude agents` doesn't answer | resumes its conversation, and says it could not check | skips |

- **In the background** means a Claude Code background session, as `claude agents` lists them, that holds HQ's own conversation. Claude
  won't resume a conversation while one does. `claude attach <id>` opens it. `claude stop <id>` ends it, with any work in progress, and
  keeps the conversation, so `athena hq` can then resume it.
- **Known to be idle** means its turn is done and nothing it started is running or queued. Only a session with HQ's conversation id is ever stopped.
- **A skipped rotation changes nothing** but `handoff.md`, and its line in the log says why. The old conversation of one that went through
  is `previous_session` in `hq.json`.
- **After a launch that failed**, so HQ has no process on record, `rotate` skips and says so: run `athena hq` first.

## `athena brief check <brief> [--goal "<condition>"] [--no-pr]`

Flags wording a goal evaluator could never call met. `--goal` also flags a goal that needs a SendMessage to succeed, and one that asks for a typed `ATHENA-REPORT` line, since a worker files its report with `athena report`. A brief whose GOAL, SCOPE (its `Out:` side too), FORBIDDEN or NOTES forbids pushing or opening a PR is flagged unless `--no-pr` is given, since that worker's DONE would be refused; with `--no-pr`, a goal that asks for a PR is flagged instead. It reads words, so a brief that only mentions work with no PR can be flagged too. Exit 1 on any problem. `athena spawn` runs it, and `--skip-brief-check` overrides it.

## `athena flame index [--full] [--projects DIR] [--quiet]`, `athena flame status [--json]`

Reads Claude Code's transcripts into the index behind the dash's Flame page (`<state dir>/flame/index.sqlite`). Only the
bytes added since the last run are read. A line of a shape it doesn't know is skipped and counted, and a file that fails is
tried again next run. `--full` reads everything again in one transaction, so the page shows the old index until the new one
is whole. One index runs at a time: a second one prints `an index is already running` and exits 0. You rarely need to run
it: opening the Flame page updates an index more than 5 minutes old in the background. `status` prints the index's size, what
it covers and its last run. [flame.md](flame.md) has the design.
