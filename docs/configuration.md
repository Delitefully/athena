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
