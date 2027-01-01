# What a Claude Code cloud runner already ships

Measured on 2027-01-01 in one Anthropic-hosted cloud session, network access **Limited**, with `setup.sh` from `main` (commit 4c8f823) as the
environment's setup script. That script's only package install is Tailscale: `/var/log/apt/history.log` holds that one entry, and the other
packages date from the image build (2026-12-19). So everything listed as present below ships with the image, unless it says otherwise.

## Bottom line

- **Drop 5 of the plan's 15 items: they are already there.** ImageMagick, ffmpeg, netcat-openbsd, dockerd and PostgreSQL 16.
- **Keep 8:** dnsutils, sqlite3, yamllint, expect, kubectl, helm, actionlint, and the `gh` wrapper.
- **Change 2:** fetch kubeconform and mcp-grafana as release binaries, not with `go install` (about 0.5 s and 1.2 s, against 6 s and 47 s).
- **Browser: nothing to install.** Chrome 159 and Playwright 1.63 take page screenshots, click, and record video here. Screenshots of a page
  served on the runner need no Mac. Pages that need the owner's signed-in browser still do.
- **The `gh` wrapper is needed:** GraphQL is refused, so most of `gh pr` and `gh issue` fail. REST works.
- **Two traps:** `apt-get install` fails without an `apt-get update` first, and `yq` here is the Python one, not the Go one.

## Plan item -> keep / drop / change

| Plan item | Verdict | Why, and how |
| :- | :- | :- |
| imagemagick | **drop (already present)** | 6.9.12. The command is `convert` / `identify`; there is no `magick` |
| ffmpeg | **drop (already present)** | 6.1.1, with `ffprobe` |
| dnsutils | **keep** | `dig` and `nslookup` absent. In Ubuntu's archive |
| sqlite3 | **keep** | The CLI is absent. Python's `sqlite3` module works (SQLite 3.55.0), so drop it if only scripts need it |
| yamllint | **keep** | Absent. apt has 1.33.0; `uv tool run yamllint` gave 1.38.0 in 0.5 s |
| netcat-openbsd | **drop (already present)** | `/usr/bin/nc` is `nc.openbsd`, package 1.226 |
| expect | **keep** | Absent. In Ubuntu's archive. `tmux` 3.4 is present and covers some of the same uses |
| kubectl | **keep** | Absent. Binary from `dl.k8s.io`: 0.5 s |
| helm | **keep** | Absent. Tarball from `get.helm.sh`: 0.7 s |
| mcp-grafana | **change** | Absent. Take the GitHub release tarball (1.1 s and 1.4 s, v2.10.0) instead of `go install` (47 s). That build and the two other Go ones left 1.5 GB of Go caches together |
| actionlint | **keep** | Absent. The GitHub release tarball downloads in 0.4 s; `go install` took 6 s |
| kubeconform (go install) | **change** | Absent. Release tarball (0.5 s twice, v0.8.0) instead of `go install` (6 s) |
| dockerd | **drop the install, change the start** | Docker 29.10.2 is present but not running. A process does not survive the setup snapshot, so start it in the session: `dockerd >/tmp/dockerd.log 2>&1 &`, ready in about 1 s |
| postgres:16 | **drop (already present)** | PostgreSQL 16.16 is installed with a cluster, stopped. `service postgresql start` took 2.2 s. It has no `root` role: use `su postgres -c psql`, or create the role in setup. Keep the Docker image only for code that starts its own containers; `docker pull postgres:16` took 4.0 s (one run, 668 MB) |
| gh wrapper (GraphQL refused) | **keep** | See "GitHub" below. Map to REST, and to the proxy's own `ccr` routes for review threads, auto-merge and ready-for-review |
| `sips` replacement | **change** | `sips` is absent, as expected on Linux. A small `sips` shim over `convert` needs no install. ImageMagick here reads HEIC but cannot write it, and cannot convert SVG (`rsvg-convert` is missing: add `librsvg2-bin`, or render the SVG in Chrome) |
| Browser for screenshots and UI tests | **drop (already present)** | Chrome for Testing and Playwright both work: see "Browser" |
| Playwright and headless Chrome | **drop the install, change the launch** | A project that pins another Playwright version does not find its own browser build. Launch with `channel: 'chrome'` |
| Linux port of the local app runner | **keep** | Not in the image, and not tested here. Its likely needs are present: Node 22 and 24, pnpm, Go, PostgreSQL 16, Redis 7, Docker, Chrome |
| Warm Go and pnpm caches | **keep** | Cold here: no Go module cache, Go build cache or pnpm store exists. What setup writes to disk is kept in the snapshot, so setup can fill them. Not tested |

For apt in `setup.sh`: the image has no Ubuntu package lists, and the script updates only Tailscale's. Without a full `apt-get update`,
`apt-get install` ends in "Unable to locate package". The update took 5.1 s. After one, a simulated install found every missing apt package named here.

Anthropic keeps the setup result only if the script ends within about five minutes, and rebuilds it after about two days.

## Image basics

| | Found | Documented | Command |
| :- | :- | :- | :- |
| OS | Ubuntu 24.04.5 LTS, x86_64 | Ubuntu 24.04, x86_64 | `cat /etc/os-release` |
| Kernel | 6.18.44 | not stated | `uname -rm` |
| CPU | 4 | 4 | `nproc` |
| Memory | 15 GiB, no swap | 16 GB | `free -h` |
| Disk | 60 GB free (`df` shows a 252 GB volume, 9.3 GB used) | 30 GB: plan on this | `df -h /` |
| User | root, uid 0 | setup runs as root | `id` |

## Tools

"Plan" marks an item of the plan. Absent means `command -v <name>` found nothing.

| Tool | State | Version | Command that showed it |
| :- | :- | :- | :- |
| imagemagick (plan) | present | 6.9.12-98 | `convert -version`; `command -v magick` is empty |
| ffmpeg (plan) | present | 6.1.1 | `ffmpeg -version` |
| dnsutils (plan) | absent | | `command -v dig nslookup` |
| sqlite3 (plan) | absent | | `command -v sqlite3` |
| yamllint (plan) | absent | | `command -v yamllint` |
| netcat-openbsd (plan) | present | 1.226 | `readlink -f $(command -v nc)`, `apt-cache policy netcat-openbsd` |
| expect (plan) | absent | | `command -v expect` |
| kubectl (plan) | absent | | `command -v kubectl` |
| helm (plan) | absent | | `command -v helm` |
| mcp-grafana (plan) | absent | | `command -v mcp-grafana` |
| actionlint (plan) | absent | | `command -v actionlint` |
| kubeconform (plan) | absent | | `command -v kubeconform` |
| docker, dockerd (plan) | present, not running | 29.10.2 | `docker --version`, `dockerd --version`, `pgrep -a dockerd` |
| docker compose | present, as the plugin only (no `docker-compose`) | 5.8.1 | `docker compose version` |
| postgres, psql (plan) | present, not running | 16.16 | `psql --version`, `pg_lsclusters`; the server is in `/usr/lib/postgresql/16/bin`, off `PATH` |
| redis | present, not running | 7.0.15 | `redis-server --version`; `redis-cli ping` gave `PONG` after a start |
| google-chrome | present | Chrome for Testing 159.0.8154.112 | `google-chrome --version` |
| chromium | absent under that name | | `command -v chromium chromium-browser` |
| chromedriver | present | 159.0.8154.36 | `chromedriver --version` |
| playwright (Node) | present | 1.63.0 | `playwright --version` |
| playwright browsers | Chromium and its headless shell, build 1243. No Firefox or WebKit | 159 | `ls "$PLAYWRIGHT_BROWSERS_PATH"` |
| playwright (Python) | absent | | `python3 -c 'import playwright'` |
| node | present | 22.24.0, and 24.24.0 in `/opt/node24/bin` | `node --version` |
| npm | present | 10.9.9 | `check-tools` |
| pnpm | present | 10.28.0 | `check-tools` |
| yarn | present | 1.22.22 | `check-tools` |
| bun | present | 1.4.5 | `bun --version` |
| python3 | present | 3.13.18 | `check-tools` |
| pip | present | 24.0 | `pip --version` |
| uv | present | 0.11.32 | `uv --version` |
| go | present | 1.27.5 | `check-tools` |
| rust, cargo | present | 1.100.1 | `check-tools` |
| java | present | OpenJDK 21.0.13.1 | `check-tools` |
| gh | present | 2.89.0 | `check-tools` |
| git-lfs | present, smudge off: a checkout holds pointer files | 3.8.1 | `check-tools` |
| jq | present | 1.7 | `check-tools` |
| yq | present, **the Python one** (kislyuk) | 3.1.0 | `dpkg -s yq` (`yq --version` prints 0.0.0) |
| curl | present | 8.5.0 | `check-tools` |
| ripgrep | present | 14.1.0 | `rg --version` |
| fd | absent | | `command -v fd fdfind` |
| make | present | 4.3 | `check-tools` |
| gcc | present | 13.3.0 | `check-tools` |
| aws cli | absent | | `command -v aws` |
| gcloud | present | 594.0.0 | `check-tools` |
| terraform | absent | | `command -v terraform` |

`yq` matters for scripts written on a Mac with Homebrew's `yq`: here `yq '.a'` prints JSON, and `-i` is refused without `-y`.

Also absent: rsync, shellcheck, tree, `ip`, `ss`, and `/usr/bin/time`.

## Documented contents and what was found

Source: [Installed tools](https://code.claude.com/docs/en/cloud-environments#installed-tools). Every category in that table was found here.

- **Present but not in that table:** ImageMagick, ffmpeg, Playwright, git-lfs, gcloud and bq, netcat, golangci-lint 2.14.0, LibreOffice, pandoc,
  poppler (`pdftotext`, `pdftoppm`), nix, Xvfb, strace, lsof. Nobody promises these, so a later image may lose them: a cheap
  `command -v X || install X` in `setup.sh` covers ImageMagick, ffmpeg and netcat at no cost while they are there.
- **Documented, so safe to rely on:** Chrome, Docker, PostgreSQL 16, Redis 7, and the language runtimes.
- `check-tools` prints most versions in one command.

## Browser

`https://example.com` could not be used: **the environment's Limited network blocks it** (the proxy answers 403, and Chrome shows
`ERR_TUNNEL_CONNECTION_FAILED`). HQ accepted an allowed HTTPS page plus a local page instead.

| Run | Result | Time, two runs |
| :- | :- | :- |
| Headless Chrome, a code.claude.com docs page | [docs-chrome.png](docs-chrome.png), 1280x800, 173,206 bytes | 1.6 s, 1.1 s |
| Playwright CLI, the same page, with a 1.5 s wait | [docs-playwright.png](docs-playwright.png), 1280x800, 207,214 bytes | 2.7 s, 2.7 s |
| Playwright script: local page, click, screenshot, then the docs page, with video on | [local-playwright.png](local-playwright.png), 900x400, 13,279 bytes, plus a WebM | 1.0 s, 1.0 s |

```sh
google-chrome --headless=new --window-size=1280,800 --hide-scrollbars --screenshot=$PWD/out.png "$url"
playwright screenshot --viewport-size=1280,800 "$url" out.png
```

- **UI screenshots need not go through HQ's Aside** when the page runs on the runner. Emoji and Japanese text drew correctly in the local page.
- **Assets from hosts that are not allowed are missing.** In `docs-chrome.png` the docs page's logo is a broken image
  (`mintcdn.com` is refused) and its headings fall back to another font (`assets.claude.ai` is refused). An app that loads fonts
  or images from a CDN needs that host in Allowed domains.
- **Pinned Playwright versions:** Playwright 1.50.0, installed from npm, failed by default ("Executable doesn't exist") because it looks for its own
  browser build. It worked with `channel: 'chrome'`, and with `executablePath` set from the `CHROME_PATH` variable.
- Chrome prints D-Bus errors on stderr. They did not affect the result.
- Not tested: Firefox, WebKit, and any page that needs a sign-in.

## GitHub

Tested read-only against this repository.

| Command | Result |
| :- | :- |
| `gh api graphql` | fails, 403: "GitHub GraphQL is not available from Claude Code sessions" |
| `gh pr view`, `gh pr list`, `gh pr checks`, `gh issue list`, `gh release list`, `gh repo view` | fail, the same 403 |
| `gh auth status` | says the token is invalid. Misleading: REST calls work |
| `gh pr diff`, `gh run list`, `gh workflow list` | work |
| `gh api repos/{owner}/{repo}/...` for pulls, reviews, issues, releases, check-runs, action runs | work |
| `gh api repos/{owner}/{repo}/pulls/{n}/ccr/review_threads` | works |

The 403's own text lists more `ccr` routes, which the wrapper can use: resolve or unresolve a comment, `auto_merge`, `ready_for_review` and
`convert_to_draft`. They write, so they were not tried. By the docs, the 403 on GraphQL also applies to a token you set yourself, and the GitHub API
serves only the repositories attached to the session.

## Network reach

Used successfully from here: Ubuntu's archive, `download.docker.com`, Docker Hub, `dl.k8s.io`, `get.helm.sh`, `proxy.golang.org`, `registry.npmjs.org`, PyPI,
GitHub release downloads of public repositories that are not attached, `pkgs.tailscale.com`, and `code.claude.com`.
Refused: `example.com`, three hosts that the docs page loads assets from (`mintcdn.com`, `assets.claude.ai`, a `cloudfront.net` one), and
`redirector.gvt1.com` (Chrome's own updater, harmless).
Other hosts were not probed. By the proxy's notes, WebSocket upgrades, gRPC, and databases over raw TCP do not pass it, and a container
does not get the proxy or its certificate by itself.

## Skills, MCP servers and variables

- **MCP servers:** none configured (`claude mcp list`).
- **Skills on disk:** `session-start-hook`, and 15 synced from the claude.ai account, among them docx, pdf, pptx, xlsx, computer-use and deep-research.
- **Linux desktop:** `/opt/cu-desktop` holds a tool to start a desktop and record it. Seen, not run.
- **Variables that matter to the plan (names only):** `CHROME_PATH`, `CHROME_BIN`, `PUPPETEER_EXECUTABLE_PATH`, `PLAYWRIGHT_BROWSERS_PATH`,
  `PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD`, `NODE_PATH`, `HTTPS_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`, `NODE_EXTRA_CA_CERTS`, `GH_TOKEN`, `GITHUB_TOKEN`,
  `CLAUDE_CODE_REMOTE`, `CLAUDE_CODE_REMOTE_SESSION_ID`.

## How far to trust this

One session on one day. Timings are one run unless two are given, over a fast network. Test installs went to a temporary directory, and the test
containers, images and services were removed or stopped afterwards.
