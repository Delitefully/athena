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
  `athena cloud-pane <name>`. It opens on the session live: a short header (state, branch, last report, keys), then the
  conversation as Claude Code draws one, its newest at the bottom. Its keys, read one at a time:
  - **Enter** opens the session's claude.ai/code link in the browser (macOS `open`). A worker whose launch printed no link
    says so in the pane instead; find the session at claude.ai/code.
  - **c** shows the status card: name, branch, state (as `athena status <w>` has it), the last report with its verify and
    concerns, and the link, redrawn every 5 s. **w** goes back to the live view. A worker with no session on record opens on
    the card.
  - **q** ends the pane. The watch and the doctor then leave its window be: neither brings it back, and the doctor no
    longer counts it. Running `athena cloud-pane <w>` again, in that window or any terminal, shows it and hands it back to
    their care.

  The live view only reads. Claude Code can't attach a terminal to a running cloud session (`claude --cloud <session>` without
  `-p` answers `Attaching to an existing cloud session is not enabled for your account`), so the pane reads the session's
  events: a headless `claude -p` with a small mod (`cloud/events-mod`) calls Claude Code's own events tool and drops the
  prompt, so no model runs and a read costs nothing but the request. It asks every 3 s for what is newer than the last event
  it has; after two quiet minutes it ends that `claude` and asks every 30 s. To say something to the worker, use `athena send`.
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
  retired, closes its Rex window (and the repo's session, if that was its last window), and never touches its branches. Last, it
  archives the session, as [`athena cloud archive`](#athena-cloud-archive-session-idworker) does. One that was not told to stop, as it
  had reported or could not be reached, is archived only when it is not working. Where the session is not archived, the worker is
  retired all the same, and the command says why and prints the session's link, to archive it there by its menu.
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
7. **Archives the cloud session.** Its cloud window closes, and the session, which was told to stop, is archived as a retire does
   it (see **Retire** above), so only the local copy pushes. While the local Claude still waits at a startup prompt the session is
   left, as its conversation may not be over yet: run `athena cloud archive <worker>` once it is.

A failure before step 6 is through removes what was made here and leaves the worker the cloud worker it was; `athena send <w>
"carry on"` puts it back to work. `athena retire` treats a handed-over worker as any local one, so it asks about the work files in
`.athena/`, which git ignores, before it lets the worktree go; `--force` copies them to the trash first.

## `athena cloud archive <session-id|worker>`

Archives a cloud session on claude.ai/code. Retire and handover do it themselves; this is for one they could not archive:

```
athena cloud archive <session-id|worker>
```

- **What it takes.** The name of a cloud worker that was retired, or of one handed over to this Mac; or a session's id
  (`session_…`) or claude.ai/code link, athena's or not. Archiving deletes nothing: the session can be unarchived at claude.ai/code.
- **What it refuses.** The session of a live cloud worker (`athena retire` stops it first), and any session that is working, waits
  for an answer, or whose state can't be read.
- **How.** **It uses calls that are documented nowhere**, the ones Claude Code's own command line reads and archives cloud sessions
  with (`/v1/code/sessions/<id>` and `/archive` on api.anthropic.com), and your Claude Code sign-in, read from the Keychain for
  that run, sent only to Anthropic, and never stored or printed. They can stop working without notice. It then says why, prints
  the session's link to archive it there by hand, and exits with an error.

## A linked cloud worker, `athena cloud-link`

A cloud session has no terminal: its Claude runs headless
([docs/research/cloud-stream.md](research/cloud-stream.md)). A **linked** cloud worker has one all the same: an interactive Claude
Code on the session's VM, in a terminal there, which is the worker. It starts with the worker's task, as it is, and the session's own
Claude is never given it. What makes that so is the cloud environment's setup script (below), not the prompt: no model is asked to do
any of the link's work. The VM joins your Tailscale tailnet, and so does athena, each on its own outbound connection: nothing listens
on this Mac.

```
athena spawn --cloud --repo <path> --branch <branch> --name <name> --brief <file> --goal "<condition>" [--model <m>] [--effort <e>]
```

With `rex.cloud_link_environment` set, every `spawn --cloud` runs there and is linked; `--environment <another id>` makes an
ordinary cloud worker. What changes from a cloud worker without the link:

- **Its Rex window is its terminal.** It is a tab named `☁️ <name>` in the repo's session, beside the local workers'. The VM sends
  what Claude Code prints, byte for byte, and your own Rex draws it: every colour and style is Claude Code's, what scrolled off is in
  Rex's scrollback, and typing, pasting, Esc, shift+tab and slash commands work as on a laptop. The tab reports itself to Rex as
  `claude-code` (OSC 7501), with its working and done states, for Claude's icon and badges. Claude Code runs in its classic renderer
  there (`CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN=1`): full screen, each scroll would be a round trip.
- **A dropped connection loses nothing that was printed.** The VM keeps it. The tab stays as it is, and goes on from the byte it had
  when the VM answers. What you type while there is no connection is not kept. A tab that opens anew is given the last 4 MB.
- **`athena send <w> "<text>"` is pasted into that terminal at once**, over the same SSH connection (kept open and shared). Each
  message has a number and is acknowledged. With the link down it stays queued, goes the session's way meanwhile (`claude -p
  --cloud`, whose hook on the VM pastes it in), and is sent again when the link is back; the runner pastes a number once and in order,
  however it arrived, and never into a dialog or into the shell left when Claude exits (`sent (held on the runner …)`).
- **`athena screen <w>`, `athena keys <w> <key>...` and a slash command with `athena nudge`** work as for a local worker. `screen`
  reads the tab here. A cloud worker without the link still has no terminal, and says so.
- **The worker reports with `athena report`, and asks with `athena msg "<text>"`, on the runner.** Both append to a numbered
  outbox there. The tab reads it over an open SSH channel and tells HQ's inbox as each entry arrives; it keeps the number of the last
  entry it took, so a dropped connection loses nothing and repeats nothing. With the tab closed, the watch reads the outbox once a
  minute instead. With nobody reading it, a report is also pushed as a commit on the worker's branch, as an unlinked worker's is.
- **The progress band shows there**, above its prompt, as in a local worker's terminal: the task list's done and total and the step in
  progress, and between turns the worker's state. A hook on the worker's task list writes `workers/<w>.progress.json` on the VM, where the same mod
  reads it, and each change comes here by the outbox, into `workers/<w>.progress.json` of athena's state folder. So the band needs nothing of
  this Mac. There is no Haiku estimate for a list gone quiet: athena works that out here, and this Mac may be asleep. The band keeps the list's
  last step instead.
- **`athena status <w>` names the path in use**: `link: tailnet, up since 12:01:07; nothing queued`, or `link: tailnet, down since …
  (why); 2 queued; messages go by `claude -p --cloud` and reports by the branch meanwhile`.
- **Kept awake, without this Mac.** Anthropic pauses a VM about five minutes after its session goes idle, and stopped one whose
  session only waited after about 24 (both seen). So a Stop hook on the VM waits four minutes, then has the session's own model, Haiku
  at low effort, answer a short message that says what it is for, and again, for as long as the worker is wanted. The same loop brings back a terminal that died, and the
  tailnet if it dropped. Claude Code ends a turn that a Stop hook has held eight times in a row, so the setup script lifts that
  (`CLAUDE_CODE_STOP_HOOK_BLOCK_CAP=0`). **Seen live for 3 hours 43 minutes**, with nothing from this Mac after a look in the
  first minutes. That run was meant to last 48 hours, and ended as the account reached its 5-hour usage limit: a turn that fails on a
  limit runs no Stop hook, so the session went idle and its VM went. See "A VM that stopped" below. The full 48 hours, not yet.
- **What keeping awake uses.** Each answer reads the session's conversation again from the cache, about 80,000 tokens at the start, and
  the conversation grows a little each time. At Haiku 5.5's API prices that comes to an estimated $1.80 for a worker's first 24 hours
  and $3.60 for the next, as prompts over 100,000 tokens cost more. It counts as usage of your Claude plan, beside the worker's own.
- **Its time.** A linked worker ends `rex.cloud_expiry_hours` (48) after its launch. The VM does it by itself: it posts a message,
  pushes a BLOCKED report if none was filed, and lets its session go idle. athena retires the worker at the same time, and tells HQ.
- **A VM that stopped.** A runner off the tailnet for 90 seconds is woken through its session, by the watch, and HQ is told; then again
  after 5, 10 and 20 minutes, and then no more. One whose session stopped at a usage limit is left until the limit resets, as its last
  words say, and woken then; where they give no time that can be read, it is tried once an hour. This takes this Mac: with the Mac off or
  asleep, the worker stays paused until it is back. Its Claude resumes its own conversation (`claude --resume <id>`), and is told to go on
  if it was cut off at work. One that never joined is not woken: after ten minutes HQ is told to look at the setup script.
- **A rebuilt VM.** A paused VM can be reclaimed, and comes back with none of its files. The worker starts again from its task and its
  branch, for no longer than it had, both sides' message numbers start over, and HQ is told. What was only on the old VM is gone.
- **Retire.** `athena retire <w>` first copies the worker's transcript, its notes and its `.athena/` here, to
  `cloud-files/<w>/retired-<time>/` in athena's state folder, and then lets the session go idle and logs the runner out of the tailnet. A
  machine that is gone is retired all the same, and athena says that nothing came back.
- **No handover.** `athena handover <w>` refuses a linked worker: its conversation is the terminal's, not the session's, which is
  what `claude --teleport` brings.

**What it starts with.** Its Claude is given, over the same SSH connection:

- **Your home bundle**, before it starts: your `~/.claude/CLAUDE.md`, under a note that it is not on your Mac; your skills, but those in
  `rex.cloud_skip_skills`; the plugins in `rex.cloud_plugins` and athena's own, which draws the band, by `--plugin-dir`; your `autoMode` rules and your status line, by `--settings`; your notes on the project
  (Claude Code's memory folder); and the MCP servers in `rex.cloud_mcp_servers`, by `--mcp-config`. A file whose name or text reads as a
  secret stays here, and HQ is told its name; a plugin's, which is published code, goes by its name alone. Nothing else of your settings goes. With this Mac asleep, a worker waits two minutes for the
  bundle, then starts without it and says so.
- **Your status line**, when your `statusLine` setting has a command: the command itself, without the statements that name a file or program of this Mac
  (a path in your home folder, `/Users`, `/Applications`, `/opt/homebrew` and the like) and those that depend on what these gave. So a model, branch or cache segment goes,
  and one that asks a local program doesn't. When nothing that shows is left, as with a script of your own, HQ is told. It runs with bash there, and shows nothing if it uses `jq` or `git` and the
  machine has none.
- **Copies of other repositories**, in `/root/Developer/<repo>`, read-only: the checkouts in `rex.cloud_repos`, and any in `projects_dir` that its
  brief names by path (`~/…/<repo>`, `/root/Developer/<repo>`) or as `owner/name`. Each is `git archive` of origin's default branch, just fetched, so
  nothing uncommitted or unpushed goes. They arrive beside its start.
- **The standing orders.** A hook refuses what athena's own hook refuses here: a force-push but `--force-with-lease`, a push to `main` or `master`,
  `gh pr merge --admin`. Like that one, it guards against mistakes and is no sandbox. A turn that ends with no report filed in it, or with a DONE from before the last commit, is sent
  back, three times at most; then HQ hears.

These keys are under `rex` in `config.json`, and all ship empty. No credential belongs in them: a server that holds one is left out. Put it in the cloud
environment as a network secret for the server's host, and the environment's proxy adds it once a request has left the machine.

```json
{"rex": {"cloud_plugins": ["superpowers"],
         "cloud_skip_skills": ["a-skill-for-this-mac"],
         "cloud_repos": ["charts", "~/work/other-repo"],
         "cloud_mcp_servers": {
           "linear": {"type": "http", "url": "https://mcp.linear.app/mcp/readonly"},
           "grafana": {"command": "/usr/local/bin/mcp-grafana", "args": ["-disable-write"], "env": {"GRAFANA_URL": "https://grafana.example.com"}}}}}
```

**A knowledge graph that only this Mac can reach.** Name the server `knowledge-graph` in `rex.cloud_mcp_servers`, at exactly this address, and a linked worker
reaches the one your own Claude Code has under that name (for you, over HTTPS, at a URL whose path is `/mcp`):

```json
{"rex": {"cloud_mcp_servers": {"knowledge-graph": {"type": "http", "url": "http://127.0.0.1:7471/mcp"}}}}
```

That port on the runner goes over an SSH connection of its own to a relay in the worker's tab here, which adds your Claude Code's sign-in to that server and sends
the request to that URL alone. Any other path or host is refused, and the runner gets neither the sign-in nor the URL. It is the only thing forwarded to a runner.
It works while the tab is open and this Mac is awake; with the tab closed, nothing listens on either side. HQ is told when a runner can't have it.

**Its own commands**, on the runner:

| Command | What it does |
|---|---|
| `gh pr view`, `list`, `checks`, `diff`, `create`, `edit`, `comment`, `ready` | GitHub's `gh pr` needs GraphQL, which the cloud's GitHub proxy refuses. The setup script's `gh` does these with `gh api` and the REST API, with gh's own flags, JSON fields and exit codes, and hands every other command to GitHub's `gh`. REST has no `reviewDecision`: it is read from the reviews, so `APPROVED` doesn't say that enough people approved. |
| `athena threads` | The unresolved review threads of its own PR, read by this Mac. |
| `gh-review-thread reply <id> <file\|->`, `resolve <id>` | Done by this Mac, as you, for its own PR's threads alone. Only a thread that a bot started is resolved. |
| `athena file <path> [--note "<words>"]` | Sends a file of up to 64 MB here, to `cloud-files/<w>/` in athena's state folder, and tells HQ where it is. |
| `athena hq-ask <kind> --goal "…" --outcome "…" ["<context>"] [--and <kind> …]` | Asks HQ to run what the runner can't, and must not try: `prod-db`, `slack`, `aside` (a UI test or screenshot in your signed-in browser) and `cluster`. One request holds any number of items, and reaches HQ as one message. |
| `athena heavy -- <command>` | Runs the command at once: nobody shares that machine. |

HQ answers an `hq-ask` with one `athena send <w> "hq-ask #<number>: <the results>"`, which also marks it answered: `athena cloud-link status <w>` lists those
that wait. Nothing runs by itself on a worker's word. The worker's system prompt tells it how to ask: sparingly, in one batch, with enough
context that HQ needn't ask back. A command that waits for this Mac gives up after two minutes; its request stands, and the answer is
then typed into the worker's terminal.

`athena cloud-link status [<w>]` prints athena's own Tailscale state and each linked worker's link; `athena cloud-link up` and
`down` start and stop athena's node, and one taken down stays down until `up` (nothing that uses the link brings it back); `athena cloud-link ensure <w>` brings a worker's terminal up without opening its window;
`athena cloud-link measure <w> [--count N]` types N keys into the live terminal from this Mac and times each until the runner
has painted it back, and times messages both ways (median and p95); it types three short lines into the worker's terminal for that.

**What it needs, once.**

```
athena cloud-link setup [--check] [--yes] [--skip-probe] [--probe-repo <path>] [--no-claude-sign-in]
```

It looks at each thing below, says `ok, already` or what it will change, asks, does it, and ends with a throwaway worker that proves the
link. Run it again at any time: what is right is left alone. It stops at the first step that can't go on, names it and exits 1. `--check`
only looks, asks nothing, and exits 1 when there is something to do; the tailnet's steps need a credential in `TAILSCALE_API_KEY` then, and
are listed as not checked without one.

What you still do by hand, and why:

- **Make one Tailscale credential**, for this run only: an API access token from the
  [Keys page](https://login.tailscale.com/admin/settings/keys), as an owner or admin (1 day is enough). Only you can give a program access to
  your tailnet. An OAuth client's secret with the scopes `policy_file` and `oauth_keys` does too. It is asked for without being shown, or read
  from `TAILSCALE_API_KEY`, sent only to Tailscale, and kept nowhere; revoke it afterwards. Enter goes on without one, and then the
  access rules and OAuth clients are yours to make (below).
- **Paste the network secret** into the environment at claude.ai/code. Claude Code has no command or call that adds one. The command makes
  the value, puts it on your clipboard, says which field is which, and puts back the text you had copied. athena never stores it, and it can't
  be read back: a worker that joined the tailnet is what shows it is there. A clipboard manager may keep a copy.
- **Paste a newer `setup.sh`** when an athena release changes it, the same way. Claude Code has no call that edits an environment.
  `athena doctor` says when it is time: each machine tells athena which version of the script made it, so the first worker after an
  update is what shows it.
- **Make the environment**, only if Claude Code's service doesn't take the call that makes it (below).

What it does:

1. **Tailscale's programs.** `tailscale` and `tailscaled` from your PATH, when both are there and run. Otherwise it builds both into athena's
   state folder, because Tailscale publishes no command-line build for macOS, only the app. The build is `go install` of Tailscale's stable
   release, every module checked against Go's public checksum database. Without Go, it fetches one from go.dev, checks its sha256 and removes
   it after. No root, no app, and nothing outside that folder. `brew install --formula tailscale` beforehand works too. athena runs its
   own node in userspace mode, so a Tailscale of yours is not touched.
2. **The tailnet's access rules**, through Tailscale's API. It adds to your policy file, whose comments and rules stay as they are: the
   tags `tag:athena-cloud` (a runner) and `tag:athena-hq` (athena here); a grant from `tag:athena-hq` to `tag:athena-cloud` on `tcp:22`; an
   SSH rule accepting `root` there; and a `tests` entry, so a policy under which a runner reaches port 22 of athena, of another runner or
   of a tag of yours can't be saved. **No rule's source may cover the runners**: a source of `"*"`, as in the default allow-all, becomes
   `autogroup:member`, which is your own devices, and the other tags you have. A source such as `autogroup:tagged`, or a range of
   the tailnet's own addresses, stops the command, as only you know what it was for. Tailscale checks the result, you see the diff, and it is written only on your yes and only over the
   version you were shown.
3. **athena's OAuth client**, which can only make keys for `tag:athena-hq`. Its secret goes in `~/.config/athena/tailscale-hq.secret`, mode
   0600 (`rex.cloud_link_secret` names another place).
4. **athena's own node**, brought up on the tailnet.
5. **The cloud environment**, its id in `rex.cloud_link_environment`. With none set, it makes one named `athena-cloud`, with `setup.sh` as its
   setup script and `tailscale.com`, `*.tailscale.com` and `*.tailscale.io` allowed. One that is set is looked up in your account. Its
   settings are compared only if the service gives them, and so far it lists an environment without them: a worker that joined from there
   is what vouches for them, and until one has, you are taken through each. Then the network secret: the OAuth client for
   `tag:athena-cloud`, which it makes.
   **This uses two calls that are documented nowhere**, the ones Claude Code's own command line lists and makes environments with, and your
   Claude Code sign-in, read from the Keychain for this run and sent only to Anthropic. They can stop working without notice; the command
   then says what to do by hand. `--no-claude-sign-in` leaves them out.
6. **The proof:** after a yes, a worker on a scratch branch of this folder's repository (or `--probe-repo`). It waits until its machine has
   joined the tailnet and its terminal answers, then retires it and deletes the branch. It takes one cloud session and about 2 minutes, more
   the first time an environment builds. `--skip-probe` leaves it out.

**All of it by hand**, if you would rather: the rules of step 2 in the [access rules](https://login.tailscale.com/admin/acls/file); two
[OAuth clients](https://login.tailscale.com/admin/settings/trust-credentials) scoped to auth keys, one per tag; the file of step 3; and at
claude.ai/code an environment with network access **Limited**, those three hosts allowed, all of `athena/caps/cloudlink/setup.sh` as its setup
script, and one **network secret** for `api.tailscale.com`, path `/api/v2/oauth/token`, header `Authorization`, prefix `Basic`, value the base64
of `<client id>:<client secret>` of the `tag:athena-cloud` client.

What the setup script does: it installs Tailscale, the `gh` above, a `sips` that does the common part of macOS's over ImageMagick, and the
tools in the two lists at its top (`dig`, `sqlite3`, `yamllint`, `expect`, `mcp-grafana` and a few more), each only where the machine lacks it;
release builds are checked against a sha256 in the script. What can't be installed never stops a session: the script says `FAILED`, and athena
tells HQ when a worker starts there. Then it adds three hooks to the VM's own `~/.claude/settings.json`. SessionStart starts Docker, brings what
the checked-out repository pins (below) and joins the tailnet. UserPromptSubmit takes a prompt that starts with `athena-worker:`, fetches
athena's program for the VM (`agent.py`, from
`refs/athena/runner/<its hash>` in the repository) and starts the worker in its terminal. Stop keeps the session awake, and holds the worker
to its report. Any other session
in the environment is left as it is. Without the script no worker starts: the prompt's second line tells the session's model to do nothing
and say so, and HQ hears after ten minutes.

**What a build finds there.** From the setup script, for every repository:

- the image's Go in `/usr/local/bin`, with `GOPATH` and `GOCACHE` under `/root`;
- the image's Postgres 16 server programs (`postgres`, `initdb`, `pg_ctl` and the rest);
- every name under `.localhost` as 127.0.0.1 (`libnss-myhostname`), for programs that ask glibc: Python, Node and Go do, a Go program built with
  `CGO_ENABLED=0` does not;
- `LANG` and `LC_ALL` as `C.UTF-8`.

Claude Code caches what the script leaves and serves it to every repository for about two days, so what one repository pins is brought when its
session starts, by `athena-repo-tools`, in the background: pnpm at the version in the `packageManager` field nearest the checkout's top (the
latest 10 for a pnpm repository that pins none), and the Go version that a `go.mod` or `go.work` names. HQ hears when a worker's machine could
not get one. Each step's time is in `/var/log/athena-setup/times`.

**Where the key is.** The `tag:athena-cloud` credential is never in the VM: Anthropic's proxy adds it to the one token request
after that request has left. What the VM does hold, briefly, is a token good for an hour that can only make keys for that tag,
and a join key that works once and expires in two minutes; what either can do is add a node that reaches nothing. Any process
in the VM can ask for another, the worker's Claude included: the secret hides the value, not the use, which is why the tag has
no access.

**Measured** on throwaway workers, each from a key typed on this Mac to its bytes painted back: 0.6 ms in a local Rex terminal, and
90 ms (median; p95 92 ms) in a cloud worker's, nearly all of it the distance to the VM. A launch had its Claude at work in its tab
within about 30 s. A worker with nothing connected to it went on committing and pushing by itself.

**What it is not.** What a runner prints reaches Rex as it is, as over any SSH session. A runner can read the names of the devices
allowed to reach it, though it can open no connection to them. The session at claude.ai/code, its events and `claude -p --cloud`
show the hooks and those short answers, not the worker; the worker's transcript is a file on the VM until it is retired. Running a second Claude on the session's
sign-in is documented nowhere and can stop working without notice, and nothing is documented about keeping a VM awake.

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
