# Batch 1 on a real linked cloud worker

**BLUF:** every batch 1 capability works on this runner. Two rows are a `note`: what they tried did not hold as written, and HQ classed both as findings about the check's design, not failures of the setup. `claude mcp list` can't see the worker's MCP servers, though both work (2b), and the repo copies are read-only by file mode only, which root ignores (5b).

Run on 2027-01-01, 04:17 to 04:20 UTC, one runner, one try per check. Names of teams, datasources and repositories are left out, as this repository is public.

| # | Check | Result | Command | Output (excerpt) |
|---|---|---|---|---|
| 1a | setup.sh ran, and it is the current one | pass | `cat /var/lib/athena/setup.sha256`; `grep -v '^setup_version=' athena/caps/cloudlink/setup.sh \| sha256sum`; `sha256sum athena/caps/cloudlink/setup.sh` | stamp `7da18a8a...b003`, equal to the recomputed one; whole file `4bfa1194...2469`, as in the brief; `setup.failed` is 0 bytes (nothing failed) |
| 1b | How long setup took | pass | `grep 'init script' /tmp/env-manager.log` | 04:16:50.58 `Running init script`, 04:17:13.18 `Successfully executed init script`: 22.6 s, a full run and not a cached one (the logs in `/var/log/athena-setup` are from the same seconds) |
| 2a | Linear and Grafana are connected in the worker's session | pass | the session's own tool list, and the calls in row 3 | tools of both servers loaded; Linear came up some seconds after Grafana |
| 2b | `claude mcp list` shows them | note | `claude mcp list` | `No MCP servers configured.` The worker's Claude gets them by `--mcp-config /var/lib/athena/home/mcp.json`, which this subcommand does not read, also when given the flag itself |
| 3a | A read-only Linear call | pass | MCP `linear` `ListTeams`, limit 3 | `"totalCount":5`, 3 teams returned; the server is `https://mcp.linear.app/mcp/readonly` |
| 3b | A read-only Grafana call | pass | MCP `grafana` `list_datasources`, limit 5 | `"total":33,"hasMore":true`, 5 datasources returned |
| 4a | `~/.claude/CLAUDE.md` | pass | `cmp ~/.claude/CLAUDE.md /var/lib/athena/home/claude/CLAUDE.md` | 4499 bytes, same as the bundle's |
| 4b | Skills | pass | `ls ~/.claude/skills` | all 10 of the bundle's are there, beside 2 of the cloud's own; the session lists them |
| 4c | The four plugins load | pass | `claude <the worker's four --plugin-dir flags> plugin list` | chrome-devtools-mcp 1.12.0, impeccable 4.13.22, superpowers 7.0.2, typesafe 0.6.2: each `loaded`. Plain `claude plugin list` shows only built-in ones, for the reason in 2b |
| 4d | Auto-mode settings | pass | keys of `autoMode` in `/var/lib/athena/settings.json`; `start.sh` | allow 7, soft_deny 74, environment 25 entries; Claude runs with `--permission-mode auto --settings /var/lib/athena/settings.json` |
| 5a | Repo copies are in `/root/Developer` | pass | `ls /root/Developer` | 3 copies, all there by 04:18, within a minute of the worker's start. HQ says `rex.cloud_repos` lists four: the 3 copies are the first three, and the fourth, athena, is left out because it is this worker's own checkout (`repos_for` in `athena/caps/cloudlink/bundle.py` skips it: `folder != own`) |
| 5b | The copies are read-only | note | `find <copy> -perm /222 \| wc -l`; `touch <copy>/x` | 0 writable entries in each, but `touch` succeeded: the worker is root, which ignores the modes. The test file was removed |
| 6a | `gh pr view` | pass | `gh pr view 106 -R Delitefully/athena --json title,state` | `"state": "MERGED"`, with the title |
| 6b | `gh pr list` | pass | `gh pr list -R Delitefully/athena --limit 3` | 3 rows (107, 104, 79), exit 0 |
| 7a | The guard refuses a force-push | pass | `git -C /tmp/guardprobe/work push --force origin HEAD:probe` (a local bare remote) | `athena rule: no force-push. After a rebase the chief of staff asked for, git push --force-with-lease` |
| 7b | The guard refuses a push to main | pass | `git -C /tmp/guardprobe/work push origin HEAD:main` (the same remote) | `athena rule: never push the default branch. Push your own and open a PR`; the remote still had only `probe`, which a plain push had made |
| 8 | hq-ask round trip, one batch of two | pass | `athena hq-ask cluster --goal ... --and slack --goal ...` | sent 04:18:27.3 as `hq-ask #1, 2 items`; the reply reached the runner at 04:18:29.6, 2.3 s later: `hq-ask #1: 1. [cluster] pong 2. [slack] pong`. So fast a pong times the link, not a real lookup |
| 9 | `athena file` sends this file | pass | `athena file cloud-probe/PROBE.md --note ...` | `HQ has PROBE.md`, exit 0, at 04:19:45. Sent again once this row was filled in |

## Also seen

- `python3 .athena/workdir.py outside` lists the repo copies and the bundle's memory files, which athena itself put there, as written outside the work folder: about 100 lines that hide a real stray file. They need leaving out of that check.
- The hook that refuses writes outside the checkout covers Claude's file tools, not shell commands (its docstring says so). That is how the `touch` in 5b got through.
