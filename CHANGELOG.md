# Changelog

## Unreleased

If you have the cloud link, paste its setup script once more after this update, as `setup.sh` changed: `athena cloud-link setup` puts it on
your clipboard.

- **`athena cloud-link setup` sets up cloud workers' real terminal.** One command installs Tailscale's programs if you have none, merges
  athena's rules into your tailnet's policy after showing you the diff, makes the OAuth clients and the cloud environment, and proves the
  link with a throwaway worker. You make one Tailscale token for it and paste one secret at claude.ai/code. It can be run again at any
  time, and `--check` only looks. Making the environment uses Claude Code's own undocumented calls, and falls back to steps by hand. See
  "What it needs, once" in `docs/commands.md`.
- **A linked cloud worker starts with your setup.** It gets your `CLAUDE.md`, skills, auto-mode rules and notes on the project, and the plugins,
  MCP servers and read-only copies of other repositories you name in `rex.cloud_plugins`, `rex.cloud_mcp_servers` and `rex.cloud_repos`;
  `rex.cloud_skip_skills` keeps a skill here. They go over athena's SSH connection to your own machine in the cloud, and what reads as a secret stays here.
- **Its terminal shows the progress band and your status line.** The band is the one local workers have: the task list's count, the step in
  progress, the time on it. Its numbers come to this Mac too. Your `statusLine` command goes along without the parts that read this Mac's
  files or programs.
- **It can use a knowledge graph that only your Mac reaches.** With `knowledge-graph` in `rex.cloud_mcp_servers` at `http://127.0.0.1:7471/mcp`, the worker's
  calls go through a relay in its tab, which adds your sign-in here. That one server is all it opens. See `docs/commands.md`.
- **It has the commands its brief names.** `gh pr view`, `list`, `checks`, `diff`, `create`, `edit`, `comment` and `ready` work in a cloud session, and so do
  `athena threads`, `gh-review-thread` and `athena heavy`. `athena file` sends you a file, and `athena hq-ask` asks HQ, in one batch, for what only your
  Mac can do: production data, Slack, your signed-in browser, a cluster. The setup script also installs a few small tools, and says which one failed.
- **Its machine is ready for a Go and pnpm build.** Go, the Postgres 16 server programs, names under `.localhost` and a UTF-8 locale are there for every
  repository. When a session starts, it gets the pnpm and Go versions that its own repository pins.
- **It is held to the same rules.** Force-pushes, pushes to `main` and `--admin` merges are refused on its machine, and a turn without a report is
  sent back. When it is retired, its transcript and work folder are copied here. See "A linked cloud worker" in `docs/commands.md`.
- **A linked worker comes back after a usage limit.** A limit ends what keeps its machine awake, and athena woke it to no use before the
  reset, or gave up after four tries. It now reads in the session when the limit resets and wakes it then, or tries hourly where it can't
  tell. The message that keeps the machine awake also says what it is, as the model that answers it had taken it for a broken hook.
- **The doctor says when the environment's setup script is old.** Each cloud machine tells athena which version of the script made it, and
  `athena doctor` says to run `athena cloud-link setup` when that is not the installed one.
- **A cloud launch that fails leaves no tab behind.** While a launch is under way the doctor can already have made the worker's Rex tab. When
  the launch then fails, at the branch's push for one, athena closes that tab too.
- **athena archives a cloud worker's session itself.** `athena retire` and `athena handover` archive it on claude.ai/code once the worker is
  done with it, and `athena cloud archive <session-id|worker>` does it for one that was left. It uses Claude Code's own undocumented call
  and sign-in; where that fails, the command says why and prints the link to archive it by hand, as before. See `docs/commands.md`.

## 1.1.1

To give cloud workers a real terminal, set up the link once; without it they run as ordinary cloud workers. It takes your
Tailscale tailnet's access rules, two OAuth clients, and a Claude Code cloud environment with its network access, its network
secret and `athena/caps/cloudlink/setup.sh` pasted in as its setup script. See "What it needs, once" in `docs/commands.md`.

- **A cloud worker's window is a real terminal.** With the link set up, a cloud worker is an interactive Claude Code on its
  own VM, reached over your tailnet, and its `☁️ <name>` tab in Rex sits beside the repo's local workers. Colours,
  scrollback, typing and slash commands are Claude Code's own, and the tab has Claude's icon with its working and done
  badges. After a dropped connection it goes on from where it was; what you type meanwhile is not kept. `athena send`,
  `screen` and `keys` work as for a local worker, and the worker's reports and questions reach HQ at once. `spawn --cloud`
  uses the environment named in `rex.cloud_link_environment` by default. With no such worker live, the watch never starts
  athena's own Tailscale. See `docs/commands.md` and `docs/configuration.md`.
- **Such a worker runs without this Mac.** Its VM joins the tailnet, starts the worker and keeps itself awake, for which a
  small model says one word every four minutes. It ends by itself `rex.cloud_expiry_hours` (48) after its launch, and pushes
  its report to its branch when nobody is there to take it. Staying awake has been seen live for about half an hour so far,
  not yet for the whole time. See `docs/commands.md`.
- **A cloud worker can move to this Mac.** `athena handover <w>` has it push everything and stop, makes its worktree and
  window as spawn does, and goes on there under the same name, with its brief, goal, ticket, reviews, reports, items and work
  files. Its conversation comes along with `claude --teleport`, or a new one starts from a summary. A worker with the real
  terminal can't be handed over yet, so ask it for what you need before you retire it. See `docs/commands.md`.
- **A cloud worker runs on your configured model and effort,** or on `--model` and `--effort`, which `spawn --cloud` now
  takes. Before, it ran on Claude Code's own default. See `docs/commands.md`.
- **A cloud worker commits under your name.** Its commits, its reports and athena's own backups use the repo's athena
  identity, else its git user, so a repository that requires an author's email takes them. With neither, a cloud spawn is
  refused. GitHub shows a cloud worker's commits as unverified. See `docs/commands.md`.
- **A cloud worker keeps its work files in its checkout.** What belongs in no PR goes in `.athena/` there, out of the diff
  and never on GitHub. A hook in its VM refuses file edits elsewhere, and a check lists what a shell command wrote. An
  ordinary cloud worker's DONE with files outside is not accepted, and a handover waits until they are moved in or confirmed
  temporary. The files stay in the VM until a handover, so what must last belongs in the report or the PR. See
  `docs/commands.md`.
- **An ordinary cloud worker's window shows it working.** It opens on the session's conversation, live, under a short header,
  on every account. `c` shows the status card, `w` goes back to the live view, and the tab no longer has a Python icon. See
  `docs/commands.md`.
- **`--environment` takes Anthropic-hosted environments too.** `athena spawn --cloud --environment env_…` runs there; before,
  only self-hosted `ccpool_…` ids worked. See `docs/commands.md`.
- **A message that starts with a dash reaches a cloud worker.** `athena send <w> "- ..."` used to fail with `unknown option`.
- **Retiring a cloud worker that is still working tells its session to stop,** so it pushes nothing more.
- **Rex is no longer in closed beta,** and the README says so.

## 1.1.0

After updating, run `athena services install` once: it adds the job that stops runaway processes.

- **A worker can run in the cloud.** `athena spawn --cloud` pushes the branch and starts the worker as a Claude Code cloud
  session there (`claude --cloud`), with the brief and goal as its task, instead of a local worktree and Claude. The session
  starts in auto permission mode, as no one is there to answer a prompt. It reports with an empty commit on its branch that
  the watch reads, `athena send` reaches it through `claude -p --cloud`, and `athena retire` records it retired and leaves the
  branch; its session is archived by hand. Local workers are unchanged. See `docs/commands.md`.
- **A cloud worker can use an environment you choose.** `athena spawn --cloud --environment <id>` runs its session on that
  self-hosted Claude Code environment. Only `ccpool_…` ids work: Claude Code refuses any other, and athena refuses an empty or
  misshapen one before it makes anything. See `docs/commands.md`.
- **A cloud worker has a window in Rex.** `☁ <name>` opens beside the repo's local workers and runs `athena cloud-pane <w>`, a
  small TUI with the worker's name, branch, state and last report, redrawn every 5 s. Enter opens the session's claude.ai/code
  link in the browser, `w` opens Claude Code's live view of the session, where your account allows it, and `q` ends the pane,
  which the watch and the doctor then leave closed. Closing the window never retires the worker. See `docs/commands.md`.
- **Cloud workers have a limit of their own.** They count toward `rex.cloud_workers` (40 by default), not toward the local
  worker cap (`max_workers`, `hard_cap`) or this Mac's budget, so neither kind holds up the other. `athena status` shows the
  local and cloud counts apart, each against its limit. See `docs/configuration.md`.
- **A worker's command can no longer take the Mac down.** Everything `athena heavy` runs, and each worker's session, now has a
  limit on processes that macOS itself keeps, detached copies included. A new job looks every 2 seconds and freezes what a
  worker started when it multiplies or takes the Mac's last memory; HQ is told, and decides with `athena runaway release` or
  `kill`. After a crash, a worker that had a command running waits for HQ (`athena revive --release`) instead of carrying on,
  and `athena crash` says when, why and what ran. `sudo scripts/memory-helper/install.sh` adds an optional root helper that
  keeps a record of what takes the memory. See `docs/commands.md` and `docs/configuration.md`.
- **HQ rotates before Claude Code compacts it.** Claude Code's auto-compact window is now 400k by default on 1M models, which
  compacts at about 367k, before athena asks HQ to rotate at `hq_rotate_tokens` (400k). HQ now starts with a 1M window, so
  compaction is the backstop near the limit again; your own settings and your workers' are not touched. Where athena can't
  raise the window (a model with a 200k context, or one set by `CLAUDE_CODE_AUTO_COMPACT_WINDOW` or managed settings), it asks
  HQ to rotate sooner, and status and doctor say why. It takes effect the next time HQ starts or rotates. See
  `docs/configuration.md`.
- **`athena hq rotate` works when HQ's Claude is gone.** It used to wait for a dead HQ to be idle, and skipped every time as
  "busy or someone is typing", so `athena hq` kept bringing the old conversation back. Now it starts a fresh HQ from the
  handoff at once. A live HQ that is busy or has text in its box is still left alone, and so is one whose state can't be read.
  A skipped rotation says the real reason in `logs/hq-restart.log`, and two rotations at once start one HQ.
- **`athena hq` and `athena hq rotate` notice an HQ that runs in the background.** Claude won't resume a conversation that one
  of its background sessions holds, so `athena hq` used to open a window that ended at once, then time out. Now it starts
  nothing and prints the `claude attach` and `claude stop` commands for that session. `rotate` waits for it to finish its
  turn, stops it only when it is known to be idle, and never stops any other session. See `docs/commands.md`.
- **athena keeps a Slack thread's status reaction itself.** `athena thread link <worker|item> <channel> <ts>`, or `athena spawn
  --slack-thread <channel>:<ts>`, ties a thread to its work. Each watch loop computes its status by fixed rules from the
  ledger, the worker's report, its PR, the linked items and HQ's review, and swaps the root's reaction when it changed, so
  exactly one mapped reaction remains. `athena thread list` shows each link's status, and `athena thread sync --dry-run` the
  planned swaps without writing to Slack. `athena report --waiting` and `athena item --waiting` say work waits on a resource.
  The token needs the `reactions:read` and `reactions:write` scopes. See `docs/commands.md` and `docs/configuration.md`.
- **A finished worker woken by a message no longer wakes HQ again.** `athena report --unchanged` files its last DONE again as
  it was, so the turn can end, the full report stays, and the watch's line for it is quiet. It is refused when there is no
  earlier DONE or the worktree's HEAD has moved. A DONE with new concerns still wakes HQ. See `docs/commands.md`.
- **A PR's conflict wakes HQ once.** Each push to main makes GitHub work out a PR's conflicts again, and one nobody had touched
  rang HQ again every time. Now it rings once, and again only when the PR has a new head or was mergeable in between. A PR
  already in conflict when the watch first sees it is told too.
- **Work that needs no PR can finish as DONE.** `athena spawn --no-pr` records it in the ledger, and `athena amend <w> --no-pr`
  sets it on a live worker. Such a worker's DONE needs no PR (VERIFY must still pass at its HEAD), and its row shows as
  `finished, not retired yet` under Done. The gate no longer looks for "no PR" in the brief, so a worker already running on
  such a brief needs the `amend` once. `athena brief check` and `athena spawn` refuse a brief that forbids a PR without the
  flag.
- **`athena heavy` can run several commands at once.** `rex.heavy_slots` in `config.json` says how many; the default is still 1.
  Commands run in the order they came, a waiter that died holds up nobody, and commands that start together can't all take the
  same free memory. With more than one slot, each command's `GOMAXPROCS` is capped at its share of the cores. `athena heavy
  --status` shows who holds a slot and who waits. An `athena heavy` of an older version that is still running or waiting takes
  one of the slots. See `docs/commands.md`.
- **A repo can make its worktrees with a command of its own.** `rex.repos.<repo>.worktree_command` runs in place of athena's
  `git worktree add`, for one that is faster. athena checks what it made, and makes the worktree itself, as before, whenever
  the command fails, takes over 120 s or leaves something else. `athena spawn --start <ref>` starts a new branch at an exact
  commit. `worktree_pre_remove` runs before a retire removes the worktree. Doctor says when one is missing or not executable.
  Nothing changes without them. See `docs/configuration.md`.

## 1.0.3

- **Workers are named for what their ticket is.** HQ names a new worker with one to three lowercase words from its
  ticket's title (`context-engine`, `toolbar-icons`), not its Linear id: unique among live workers, never starting with
  `rex-`. The Linear id stays in `--linear`, the brief's heading and the PR title. Nothing reads a ticket from a worker's
  name any more: the dashboard no longer shows a worker's name, uppercased, as a row's ticket, and a window's label keeps
  a title word that matches the name.
- **A rotated HQ comes back in its own block.** `athena hq rotate` starts the fresh HQ in the block the old one ran in,
  so the old conversation stays above it to scroll back to. HQ's block runs a relay (`run/<hq>.relay.sh`) that starts
  HQ again only when a rotation armed it; with nothing armed it ends with its Claude, so a `/exit` by hand ends HQ as
  before. When the relay or the block is gone, rotation opens a new window in HQ's session, as before. The first
  rotation after installing 1.0.3 still opens a new window, since the HQ already running was started without a relay
  (so does the first after a Rex restart revives HQ); the rotation after it stays in the block. See `ARCHITECTURE.md`.

## 1.0.2

- **A hung gh or Slack call no longer stalls the watch.** Each call is bounded on the wall clock (gh 30 s, a Slack call 30 s,
  a Slack pass 60 s), so a battery sleep can't stretch it; past it the call is killed, one line logged, its item skipped for
  the round, and the loop goes on. A dropped Slack read (`IncompleteRead`) is retried quietly, and a `watch error` wakes HQ
  only once it keeps failing. `doctor has not reported` no longer counts the time the Mac slept. See `docs/watch.md`.

## 1.0.1
- **Rex.app.** Rex renamed its app to Rex.app; athena finds it again (falls back to Rex Beta.app).
- **Retire after a squash merge.** `athena retire <w>` no longer needs `--force` for a worker whose PR was squash-merged:
  when its branch reads as unpushed, retire asks `gh` for the branch's PR, and a PR merged into the default branch at the
  worktree's very head counts as saved (`w retired; its commits are saved, merged as <sha> in #<n>`). A commit made after
  the merge still refuses, and is named; so does a rewritten head, and anything uncommitted or git-ignored, as before. The
  head is still backed up under `refs/athena-backup/<w>/`. See `docs/workspaces.md`.
- **Quiet watch.** What athena says to HQ (the watch's wakes, doctor's rotation ask, HQ's routine and a rotated or
  revived HQ's first prompt) goes to HQ's cross-session inbox, a dim `› Message from @athena-watch: …` line, instead of
  being typed into its input box. A half-typed prompt stays put, and a busy HQ reads it between tool calls. Typing stays
  the fallback when the inbox can't be reached, and `athena doctor` says which route is in use (`hq-delivery`). An HQ
  started before this release types until its next start. See `docs/watch.md`.
- **Pi workers.** `athena spawn --agent pi` launches a worker that runs Pi instead of Claude Code, on Pi's own default
  model (DeepSeek, say) unless `--model` names one, which is passed as written. Claude stays the default everywhere,
  and HQ is always Claude. athena's Pi extension (`pi-extension/athena.ts`, loaded per launch with `-e`, never installed)
  sends the same hook events, so a Pi turn is held to a filed report like a Claude's, and the git rules hold. HQ
  messages a Pi worker with `athena send`, through its inbox. Status, the watch, the board and the dashboard show it,
  marked `[pi]`. Retire, revive, doctor and review handle it, and progress, flame and the usage-limit reader skip it.
  `--agent pi --ultracode` is refused, and so is a `pi` that isn't on PATH. `scripts/pi-proof.sh` runs one on a
  private Rex server. See `docs/commands.md`.

## 1.0.0

The first release of athena on Rex, which replaces the herdr athena.

- **Workers in Rex.** One Rex session per repo and a window per worker, named for its ticket. Rex keeps the sessions:
  quitting athena stops none of them.
- **Install, update, uninstall.** `bin/athena install --services` from a checkout installs athena and its background
  jobs. `athena update` brings the newest release beside the running one and keeps it only if doctor finds nothing
  newly broken, rolling back otherwise; `athena install --rollback` goes back by hand. `athena --version` says which
  runs, and `athena doctor` says when a newer one is out.
- **Upgrade from the herdr athena.** `scripts/upgrade-from-herdr.py run` (with `--dry-run` to look first) moves the
  state, the jobs, the command and the plugin over, and `rollback` goes back. See `docs/upgrade-from-herdr.md`.
- **Fixes.** `athena hq` run in HQ's own pane after a Rex restore no longer leaves `hq.json` naming the closed pane.
  The rest are in `docs/release-review.md`.
