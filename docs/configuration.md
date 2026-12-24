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

- `<path>` is absolute and doesn't exist yet. `--start` comes with a branch that doesn't exist yet: `origin/<branch>` when origin has
  it, else the default branch, origin's or a local one that is ahead of it.
- **Exit 0:** the worktree is there and needs no setup. athena skips the repo's setup script (`repos/<repo>.setup`).
- **Exit 3:** the worktree is there, and the setup script runs as always.
- **Anything else,** or no answer in 120 s (the command and all it started are then ended): athena makes the worktree itself, then
  runs the setup script.

After exit 0 or 3 athena looks for itself: the worktree is registered with git, on that branch, with an empty `git status
--porcelain`. If not, that is a failure too. After a failure athena clears what the command left at `<path>`: a worktree is
removed, any other folder goes to athena's trash. A branch that was there before is never deleted. A new one is made again, but if the
command left commits on it that its start doesn't have, the launch stops and names it.

What the command prints is for people; the last line shows up when it failed. Spawn says which way was used and how long it took
(`its worktree: made by worktree_command in 0.9 s`), and keeps it in the ledger as `worktree_made`.

## `rex.repos.<repo>.worktree_pre_remove`

A command `athena retire` runs before it removes a worktree, with the worktree's path as its argument and the repo as its folder.
By then the worker is stopped, and what the command changes in the worktree is still checked for unsaved work. A failure, or no
answer in 120 s, is reported, and the retire goes on. `--keep-worktree` doesn't run it.

`athena doctor` says when either command is missing or not executable.
