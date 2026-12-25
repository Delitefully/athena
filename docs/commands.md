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

Runs the worker as a Claude Code cloud session (Claude Code on the web) instead of a local worktree and Rex window:

```
athena spawn --cloud --repo <path> --branch <branch> --name <name> --brief <file> --goal "<condition>" [--start <ref>] [--no-pr]
```

- **Launch.** The mechanism is Claude Code's own `claude --cloud "<task>"`, which, as its docs say, clones the current
  directory's GitHub remote at the current branch. So spawn pushes the branch to origin first (as it is there, or new from
  `--start`, else from what a local worker's branch would start from), adds a throwaway worktree on it, runs
  `claude --cloud` there and removes that worktree, and the local branch it made for it, as soon as the command returns.
  `claude --cloud` refuses to start a session without an interactive terminal, so spawn runs it on a pseudo-terminal of its
  own. The folder is marked trusted first, as a local worker's is; if Claude's trust prompt comes anyway, the launch fails
  at once and says so. One that keeps running after letting go of its terminal is killed 10 s later, with anything it
  started; the launch stands if it had printed its session link. Nothing stays on this Mac: no worktree, no branch, no
  window, no settings file.
- **Task.** The session's first message is the brief's text (its file is on this Mac, out of the session's reach), the goal
  in words, and how to work from there: commit and push to `<branch>` only, open the draft PR with `gh api` (the cloud's
  GitHub proxy refuses `gh pr`, which uses GraphQL), and report as below.
- **Refusals.** An origin that isn't on GitHub. `--agent pi`, `--ultracode`, `--model` and `--effort`: `claude --cloud`
  documents no way to pass them, so they are refused rather than dropped. A goal or prompt is required. A `claude --cloud`
  that exits non-zero fails the launch, and a session that says the branch is not on GitHub is refused too.
- **Ledger.** `cloud: true`, `session_url` and `cloud_session`, and `path` empty. `claude --cloud` prints `Created cloud
  session: <title>`, then `View: https://claude.ai/code/session_…`, and exits; spawn takes the first such link. Its output
  is not documented, so when it prints none, the worker is still live and spawn says so: find the session at claude.ai/code. `athena status`, the board and the dashboard mark it `[cloud]`.
- **Warning.** The launch says on stderr that a cloud worker can't reach local-only resources: local files, VPN-only hosts,
  local secrets, tools installed only here.
- **Capacity.** It counts toward the worker cap (`max_workers`, `hard_cap`), and not toward this Mac's memory, disk and load
  budget.
- **Reports.** athena doesn't run in the cloud, so there is no Stop hook and no `athena report`. The worker files its report
  as the last commit on its branch, an empty one: `git commit --allow-empty -m "athena report: DONE" -m 'ATHENA-REPORT
  {"status":"DONE","verify":"make check -> pass","decisions":[],"concerns":[],"summary":"..."}'`, then pushes it. Each watch
  loop fetches the branch, at most once a minute, and writes what it finds to `workers/<name>.json` as the gate writes a
  local report: `head` is the report commit, and `pr` the branch's open PR. A DONE is held to the gate's rules: VERIFY
  passing, and an open PR unless the worker was launched with `--no-pr`. One that fails them shows as `idle-unreported`, with
  the reason as its summary. A commit after the report means the worker is working again; its report stays as its last
  report. `athena status <w>` then shows it like a local one. The report commits are empty, so a squash merge drops them.
- **Watch.** Its PR, checks, review threads and conflicts are followed from the branch exactly as for a local worker.
- **Messages.** `athena send <w> "<text>"` and `athena nudge` go through Claude Code's documented follow-up, `claude -p
  "<text>" --cloud <session>`. A slash command, `athena keys` and `athena screen` are refused: there is no terminal here.
  HQ's SendMessage doesn't reach a cloud session. `athena amend <w> --no-pr` works; a new condition is sent with `athena send`.
- **Retire.** Claude Code documents no command to stop or archive a cloud session. `athena retire <w>` records the worker
  retired, never touches its branch, and prints the session's link to archive it by hand.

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
- **Output:** one line, `report filed: <STATUS> @ <head>, pr <url|none>, verify <...>`, which is what a goal evaluator reading the transcript sees.

**Typed lines still work.** A worker started before this command can still end its message with `ATHENA-REPORT {...}`. When nothing was filed this turn, the gate parses that line as it always has and writes it to the same `report` field. When both are there, the filed report wins. A worker whose settings, written at its spawn, have no permission rule for `athena report` would stop at a prompt running it, so when the gate sends its turn back it also shows that worker the typed line.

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
- **`--wait`:** 1800 s by default. Past it the command is not run: exit 75, and why on stderr. Otherwise the exit code is the
  command's own, or 127 when it did not start.
- **`--status`:** one line for each command that holds a slot or waits, in order: the worker (or the folder, outside a worker), its
  pid, since when, and the command.
- **A killed `athena heavy`:** its command runs on and keeps the slot until it ends; `--status` says so. What a command leaves
  running after it ended, such as a daemon, never keeps a slot.
- **An older athena beside it:** 1.0.3 and older know one lock, `locks/heavy.lock`, and the last free slot always needs that lock. So
  an older `athena heavy` that still runs or waits after an install takes one of the slots, never one more. `--status` shows it as
  `an older athena`, and one that waits is given the slot before newer commands.

## `athena brief check <brief> [--goal "<condition>"] [--no-pr]`

Flags wording a goal evaluator could never call met. `--goal` also flags a goal that needs a SendMessage to succeed, and one that asks for a typed `ATHENA-REPORT` line, since a worker files its report with `athena report`. A brief whose GOAL, SCOPE (its `Out:` side too), FORBIDDEN or NOTES forbids pushing or opening a PR is flagged unless `--no-pr` is given, since that worker's DONE would be refused; with `--no-pr`, a goal that asks for a PR is flagged instead. It reads words, so a brief that only mentions work with no PR can be flagged too. Exit 1 on any problem. `athena spawn` runs it, and `--skip-brief-check` overrides it.

## `athena flame index [--full] [--projects DIR] [--quiet]`, `athena flame status [--json]`

Reads Claude Code's transcripts into the index behind the dash's Flame page (`<state dir>/flame/index.sqlite`). Only the
bytes added since the last run are read. A line of a shape it doesn't know is skipped and counted, and a file that fails is
tried again next run. `--full` reads everything again in one transaction, so the page shows the old index until the new one
is whole. One index runs at a time: a second one prints `an index is already running` and exits 0. You rarely need to run
it: opening the Flame page updates an index more than 5 minutes old in the background. `status` prints the index's size, what
it covers and its last run. [flame.md](flame.md) has the design.
