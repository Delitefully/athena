# Changelog

## Unreleased

- **Work that needs no PR can finish as DONE.** `athena spawn --no-pr` records it in the ledger, and `athena amend <w> --no-pr`
  sets it on a live worker. Such a worker's DONE needs no PR (VERIFY must still pass at its HEAD), and its row shows as
  `finished, not retired yet` under Done. The gate no longer looks for "no PR" in the brief, so a worker already running on such
  a brief needs the `amend` once. `athena brief check` and `athena spawn` refuse a brief that forbids a PR without the flag.
- **Slack doorbell reaches HQ again.** A Claude that HQ ran inherits HQ's role, and its SessionStart wrote its own socket into
  HQ's inbox record. From then on every wake fell back to typing, which HQ refused whenever Rex could not say its state, so the
  watch held every line, logged as `HQ busy`, and none of them went out. Now only a start under HQ's own Claude is recorded, with or without a socket, a record it already wrote
  still finds HQ's own socket beside it, and a held line's log says why HQ was not reached. An HQ conversation moved out of
  its pane's Claude into a Claude background job is reached at the job's inbox: the pane's socket still answered, and wakes
  sent there were lost. In the wake that sends held lines, a
  conversation's or thread's `slack-new` lines are summed into one. Replies in threads under the human's #open-prs posts ring too,
  typed or sent through the Claude app, though that channel is not in `slack_channels`. See `docs/watch.md`.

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
