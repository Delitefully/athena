# Configuration

`athena config show` prints every key of `config.json` (in the state dir) with its value and where it comes from. This page
covers the keys that need more than their name.

## `rex.repos.<repo>.worktree_command`

A command that makes a repo's worktrees, for `athena spawn`. `<repo>` is the name of the repo's folder. Not set by default, and then
athena makes them with `git worktree add`:

```json
{"rex": {"repos": {"app": {"worktree_command": "/opt/tools/new-worktree", "worktree_pre_remove": "/opt/tools/before-remove"}}}}
```

The program is a full path, one that starts with `~/`, or a name on PATH; it may have arguments of its own. No shell reads it. athena
runs it in the repo's main checkout, one at a time per repo, after its own fetch:

```
<worktree_command> <branch> <path> [--start <ref>]
```

- `<path>` is absolute and doesn't exist yet. `<branch>` may exist already.
- `--start` comes only when the start has to be exact: `athena spawn --start <ref>` was given, or the branch exists on origin and not
  here (`origin/<branch>`). Without it the command may start a new branch a little behind origin's default branch, say at the
  commit it has a copy ready for. athena checks where a branch starts only when it passed `--start`.
- **Exit 0:** the worktree is there and needs no setup. athena skips the repo's setup script (`repos/<repo>.setup`).
- **Exit 3:** the worktree is there, and the setup script runs as always.
- **Anything else,** or no answer in 120 s (the command and all it started are then ended): athena makes the worktree itself, then
  runs the setup script.

After exit 0 or 3 athena looks for itself: the worktree is registered with git, on that branch, at the commit `--start` names when
it was passed, with an empty `git status --porcelain`. If not, that is a failure too. After a failure athena ends what the command still has running and clears what it
left at `<path>`: the folder goes to athena's trash and git's record of it goes. A link left there is only a link: what it points to
is not touched. A branch that was there before is never deleted. A new one is made again, but if the command left commits on it
that nothing else has, the launch stops and names it.

The last line of the command's stdout is for people: say there how far behind the branch starts. Spawn prints it with the way that was
used and how long it took (`its worktree: made by worktree_command in 0.9 s: 3 commits behind origin/main`), the ledger keeps
that as `worktree_made`, and the worker's brief gets the line too, as WORKTREE. After a failure spawn shows the last line of stderr.

## `rex.repos.<repo>.worktree_pre_remove`

A command `athena retire` runs before it removes a worktree, with the worktree's path as its argument and the repo as its folder.
By then the worker is stopped and its unsaved work is saved, so the command may remove the worktree itself. A failure, or no answer in 120 s, is reported, and the retire goes on. What the command writes in
the worktree is checked for unsaved work as anything else there, so a file it leaves can still make the retire refuse.
`--keep-worktree` doesn't run it.

`athena doctor` says when either command is missing or not executable.

## Slack thread status

How `athena thread` ([commands](commands.md#athena-thread)) computes a linked thread's status and which reaction shows it, under
`thread_status` in `config.json`. These are the defaults:

```json
{"thread_status": {
  "emoji": {"done": "status-done", "question": "status-question", "approval": "status-approval", "error": "status-error",
            "queued": "status-queued", "pr-ready": "status-pr-ready", "revising": "status-revising", "paused": "status-paused",
            "booting": "status-booting", "building": "status-building", "starting": "status-starting"},
  "sticky": [],
  "preview_labels": [],
  "preview_checks": [],
  "refresh_minutes": 30
}}
```

| Key | What it does |
|---|---|
| `emoji` | Status name to the emoji name that shows it, without colons. Your map is laid over the default one, so name only what you change; a status of your own (one only used as sticky, say `"thread"`) is added here too. The default names are neutral placeholders: put your workspace's own emoji names in your local config. |
| `sticky` | Statuses that stay on the root over every rule but `question` and `approval`, and come back once neither applies. Each must be in `emoji`. |
| `preview_labels` | PR labels that mean its preview environment is building (`booting`). |
| `preview_checks` | Check names that mean the same while they are pending. |
| `refresh_minutes` | How old a link's last look at its root may get before an unchanged status is read again. |

The rules, first match wins (`athena/caps/threads/rules.py`, one function each):

| # | Status | When |
|---|---|---|
| 1 | `done` | The linked item is resolved; or the PR merged and nothing later is open: no open linked item, and the worker is not working. A merged PR alone is not done while a linked item is open. |
| 2 | `question` | An open linked item of kind `decision` with next `you`; or the live worker's latest report is `BLOCKED` or `NEEDS_CONTEXT` without `waiting`. |
| 3 | `approval` | The PR is approved, its checks green, no unresolved review threads, its repo in `human_merge_repos`, and no auto-merge or merge queue: the human's merge. |
| 4 | `error` | Checks failing at the PR's head. |
| 5 | `queued` | Auto-merge on, or the PR in a merge queue. |
| 6 | `pr-ready` | HQ's review passed at the PR's head, checks green, no changes requested and no unresolved threads: waiting on a teammate's review or re-approval. |
| 7 | `revising` | HQ's review failed at the head, unresolved review threads, or changes requested. |
| 8 | `paused` | Waiting on a resource, said in a field: the live worker's report `waiting` (`athena report --waiting`), or an open linked item's (`athena item edit --waiting`). Words in a concern are never matched. |
| 9 | `booting` | The PR's preview environment is building: a label in `preview_labels`, or a pending check in `preview_checks`. |
| 10 | `building` | A live worker whose goal went out. |
| 11 | `starting` | A live worker spawned, its goal not yet sent. |

"Linked" items are the item the thread is linked to and the open items that name the linked worker. Rules 3 to 9 need an open
PR; draft PRs never reach 3, 6 or 7. Green is a passing rollup, or no checks on a repo that runs no CI. Unresolved threads
are those not outdated; when GitHub can't say, `approval` waits. No rule matching leaves the root's reactions as they are.

## When HQ rotates

`hq_rotate_tokens` (top level, 400000 by default) is the context, in tokens, from which athena asks HQ to rotate. HQ should rotate
before Claude Code compacts it, so athena starts HQ with `"autoCompactWindow": 1000000` in the `--settings` file it writes. Claude
Code caps that at the model's own context and compacts about 33k below the window: at 967k on a 1M model, instead of the 367k of its
default 400k window. Your own `~/.claude/settings.json` is not touched, and workers keep your window.

Which window HQ gets, highest first (Claude Code 2.1.358):

| Set by | In HQ |
|---|---|
| The model's context, 200k on some models | Caps every other row. The rotation line comes down. |
| `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, in the shell or a settings file's `env` | Wins over athena's. The rotation line comes down. |
| Managed settings | Win over athena's. The rotation line comes down for a window in `/Library/Application Support/ClaudeCode/` (`managed-settings.json`, `managed-settings.d/`). athena doesn't read one set by MDM or from Anthropic's servers: set `hq_rotate_tokens` at least 85k below it. |
| athena's `--settings` | 1M |
| `/autocompact` or `autoCompactWindow` in your own settings, per model or overall | Not used in HQ, higher or lower. |

`CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` compacts at a percent of the window, and the line comes down for it too. A lowered line is 50k, or a
quarter on a small window, before compaction starts: 125k on a 200k model. `athena status` and `athena doctor` then say
`(rotates before Claude Code compacts at 167k, not at hq_rotate_tokens, 400k)`. athena learns HQ's model, its context and the variables
when HQ's first turn ends, and the model and context only from Claude Code 2.1.345 on.

`autoCompactEnabled` stays yours: with it on, compaction is the backstop for an HQ that did not rotate.

## Worker caps

How many workers `athena spawn` lets live at once, under `rex` in `config.json`. Local workers and cloud workers
(`spawn --cloud`) are counted apart. These are the defaults:

```json
{"rex": {"max_workers": 16, "hard_cap": 16, "cloud_workers": 40}}
```

| Key | What it does |
|---|---|
| `max_workers` | Live local workers past which spawn refuses. `--force` goes past it, up to `hard_cap`. `ATHENA_MAX_WORKERS` overrides it. |
| `hard_cap` | Live local workers past which spawn refuses, `--force` or not. |
| `cloud_workers` | Live cloud workers past which `spawn --cloud` refuses, `--force` or not. A cloud worker runs on Anthropic's machines, not this Mac, so it never counts toward the two above, nor they toward it. |

When workers are live, `athena status` (without worker names) prints the two counts, each against its limit:
`workers: 3 local (cap 16, hard cap 16), 2 cloud (limit 40)`.

## The link to cloud workers

Under `rex` in `config.json`. The environment and the secret are unset by default, and then no cloud worker is linked.

| Key | What it does |
|---|---|
| `cloud_link_environment` | The id (`env_…`) of the Claude Code cloud environment whose sessions join your tailnet. Every `spawn --cloud` runs there unless `--environment` names another, and is a [linked cloud worker](commands.md#a-linked-cloud-worker-athena-cloud-link): its terminal is a tab here, and messages go both ways at once. |
| `cloud_expiry_hours` | How long a linked cloud worker is kept awake after its launch, 48 by default; then its VM stops by itself and athena retires it. |
| `cloud_link_secret` | Where the OAuth client secret is that athena's own Tailscale node joins with, if not `~/.config/athena/tailscale-hq.secret`. A file of mode 0600, outside any repository. |

## Limits on what a worker's commands may start

A program that starts copies of itself can use up the Mac's processes and memory in about a minute. Four numbers under `rex` in
`config.json` stop it. These are the defaults, all on:

```json
{"rex": {"heavy_processes": 300, "worker_processes": 1500, "runaway_processes": 200, "runaway_memory": 10}}
```

| Key | What it does | Where it applies |
|---|---|---|
| `heavy_processes` | A command under `athena heavy` can bring the Mac to at most this many processes more than were running when it started. Past that, macOS refuses to start another. | Every `athena heavy` command, from its start |
| `worker_processes` | The same for a worker's whole session. It is larger, as a session lives for days while the Mac's other processes come and go. | Each local worker launched from now on. One already running gets it when it is launched again |
| `runaway_processes` | Once what one worker started runs more than this many processes, athena freezes them and tells HQ. | Every local worker, all the time |
| `runaway_memory` | The percent of memory to keep free. When less is left, or will be within about 20 seconds, the worker holding the most is frozen, if it holds a fifth of the Mac's memory or more. | The same |

- **`0` turns one off.** A value that is not a whole number counts as the default, so a typo never turns a limit off.
- **The two limits macOS keeps** hold for everything the command starts, copies that detach themselves too, and none of them can raise
  the limit. macOS counts all of your processes against it, not only the worker's, which is why it is set from the number running at the
  start. A command that reaches it sees `Resource temporarily unavailable`; if it then fails, `athena heavy` says that this was why.
- **Which number to raise:** a build that really needs more processes at once, `heavy_processes`. An ordinary worker runs 4 to 25
  processes in all, so 200 is far from normal work.
- **What freezing does,** and how to undo it: [`athena runaway`](commands.md#athena-runaway).
