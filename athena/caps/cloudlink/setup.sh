#!/bin/bash
# The setup script of the Claude Code cloud environment whose sessions athena links to (docs/commands.md, "A linked cloud
# worker"). Paste all of it into the environment's Setup script field at claude.ai/code.
#
# It runs as root before Claude starts, and only what it writes to disk survives into a session, so it leaves nothing running: it installs
# Tailscale, the tools listed below and a few small programs, sets up what a build needs whatever the repository, and adds three hooks to
# the VM's own settings. Claude Code runs the SessionStart one at the start of every session and each time a paused one wakes: it starts
# Docker, brings the versions that the checked-out repository names (athena-repo-tools, below: the result of this script is cached and serves
# every repository, so it can't know them) and puts the VM on its owner's tailnet, all in the background. There it is an ephemeral node
# tagged tag:athena-cloud, which the owner's athena can reach over SSH and which can reach nothing. It runs the UserPromptSubmit one
# on each prompt: a worker of athena's is started in a terminal, and any other session goes on as if this were not here. The Stop one keeps a
# worker's session from going idle.
#
# What can't be installed never stops a session. It is said on this script's output as FAILED, and written to /var/lib/athena/setup.failed,
# which athena reads over the link and tells its owner. The result is cached only when all of this takes under about five minutes.
#
# The environment also needs: Network access "Limited" with tailscale.com, *.tailscale.com and *.tailscale.io allowed, and one
# network secret for api.tailscale.com, path /api/v2/oauth/token, header Authorization, prefix Basic, value base64 of
# "<client id>:<client secret>" of an OAuth client scoped to auth keys for tag:athena-cloud. No key is in this script.
export DEBIAN_FRONTEND=noninteractive
# Which version of this script made the machine: athena reads it over the link, and its doctor says when it is an old one. It is the
# sha256 of this file without the next line; the tests say what it has to be after a change.
setup_version=682a5c7978fc7788b8e53ee624f8c2cb6de72e48df20a1b1bb1bce95fc90d836
mkdir -p /var/lib/athena && printf '%s\n' "$setup_version" >/var/lib/athena/setup.sha256

# The tools, a line each: the command, then what brings it. One that the machine has is left alone; to drop one, take its line out. The image
# had convert, ffmpeg and nc in January 2027, though no page promises them: their lines cost nothing while it does.
apt_tools='
convert imagemagick
ffmpeg ffmpeg
nc netcat-openbsd
rsvg-convert librsvg2-bin
dig dnsutils
sqlite3 sqlite3
yamllint yamllint
expect expect
'
# And release builds: the command, its archive, the archive's sha256.
release_tools='
mcp-grafana https://github.com/grafana/mcp-grafana/releases/download/v2.10.0/mcp-grafana_Linux_x86_64.tar.gz c9ff0e50fa5244639975259cb50ce4d68a5d716dba527f93306b3469aef88a9b
actionlint https://github.com/rhysd/actionlint/releases/download/v1.7.12/actionlint_1.7.12_linux_amd64.tar.gz 8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8
kubeconform https://github.com/yannh/kubeconform/releases/download/v0.8.0/kubeconform-linux-amd64.tar.gz 9bc2bffbf71f261128533edaf912153948b7ff238f9a531ae6d34466ec287883
'

started=$(date +%s)
mkdir -p /usr/local/lib/athena /var/log/athena-setup
cat >/usr/local/lib/athena/steps.sh <<'STEPS'
# What setup.sh and athena-repo-tools share: how a step is run, and how one that failed is said.
logs=/var/log/athena-setup
failures=/var/lib/athena/setup.failed
missing() { command -v "$1" >/dev/null 2>&1 && return 1 || return 0; }
failed() { # failed <what> [<its log>]
	printf '%s\n' "$1" >>$failures
	printf 'athena setup: FAILED: %s\n' "$1" >&2
	[ -z "$2" ] || tail -n 5 "$2" >&2
}
step() { # step <what> <its function>: timed, and one that fails stops nothing
	began=$(date +%s%N)
	"$2" >"$logs/$2.log" 2>&1 || failed "$1" "$logs/$2.log"
	printf 'athena setup: %s took %s ms\n' "$1" "$(( ($(date +%s%N) - began) / 1000000 ))" | tee -a $logs/times
}
STEPS
. /usr/local/lib/athena/steps.sh
: >$failures
: >$logs/times

packages=$(printf '%s\n' "$apt_tools" | while read -r name package; do
	[ -n "$name" ] && missing "$name" && printf '%s ' "$package"
done)
if missing tailscale; then # by its own list alone, so that no slow mirror costs athena the machine
	if ! { curl -fsSL -m 30 https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg -o /usr/share/keyrings/tailscale-archive-keyring.gpg &&
		curl -fsSL -m 30 https://pkgs.tailscale.com/stable/ubuntu/noble.tailscale-keyring.list -o /etc/apt/sources.list.d/tailscale.list; } \
		>$logs/tailscale-list.log 2>&1; then
		failed "Tailscale's package list" $logs/tailscale-list.log
	fi
	(timeout 60 apt-get update -q -o Dir::Etc::sourcelist=sources.list.d/tailscale.list -o Dir::Etc::sourceparts=- &&
		timeout 100 apt-get install -y -q tailscale) >$logs/tailscale.log 2>&1
	missing tailscale && packages="tailscale $packages" # it needs another package of Ubuntu's: once more, with every list
fi
if [ -n "$packages" ]; then
	timeout 60 apt-get update -q >$logs/apt.log 2>&1 # all of it: the image has no package lists
	for package in $packages; do # one at a time, so that one that can't be had costs no other
		timeout 100 apt-get install -y -q --no-install-recommends "$package" >"$logs/$package.log" 2>&1 || failed "the package $package" "$logs/$package.log"
	done
fi
missing tailscale && failed "tailscale, without which athena can't reach this machine"

printf '%s\n' "$release_tools" | while read -r name from sum; do
	if [ -z "$name" ] || ! missing "$name"; then
		continue
	fi
	got=$(mktemp)
	if ! { curl -fsSL -m 60 "$from" -o "$got" && printf '%s  %s\n' "$sum" "$got" | sha256sum -c - && tar xzf "$got" -C /usr/local/bin "$name" &&
		chmod 755 "/usr/local/bin/$name"; } >"$logs/$name.log" 2>&1; then
		failed "$name ($from)" "$logs/$name.log"
	fi
	rm -f "$got"
done

# What a build needs whatever the repository, a function each. A session's PATH has the image's Go and a shell over SSH has not, so what is
# to be found goes in /usr/local/bin, which both have.
go_on_path() {
	ln -sf /usr/local/go/bin/go /usr/local/go/bin/gofmt /usr/local/bin/ &&
		/usr/local/go/bin/go env -w GOPATH=/root/go GOCACHE=/root/.cache/go-build
}
postgres_on_path() { # the server's programs: the image has them where no PATH looks. Debian's own psql and the like stay as they are
	[ -x /usr/lib/postgresql/16/bin/postgres ] || return 1
	for program in /usr/lib/postgresql/16/bin/*; do
		! missing "${program##*/}" || ln -sf "$program" /usr/local/bin/ || return 1
	done
}
localhost_names() { # by glibc's own lookup, which Python, Node and the rest ask: no DNS server here answers for them
	package='install -y -q --no-install-recommends libnss-myhostname'
	ls /usr/lib/*/libnss_myhostname.so.2 || timeout 100 apt-get $package ||
		{ timeout 60 apt-get update -q && timeout 100 apt-get $package; } || return 1
	order=$(sed -E -e '/^hosts:/s/ myhostname//' -e '/^hosts:/s/ files/ files myhostname/' /etc/nsswitch.conf) &&
		printf '%s\n' "$order" >/etc/nsswitch.conf
	getent ahostsv4 foo.localhost | grep '^127\.0\.0\.1 '
}
utf8_locale() { # for a login shell, and for Claude and all it runs
	locale -a | grep -i '^C\.utf-*8$' || return 1
	echo 'export LANG=C.UTF-8 LC_ALL=C.UTF-8' >/etc/profile.d/athena-locale.sh
	python3 - <<'LOCALE'
import json, os
path = os.path.expanduser("~/.claude/settings.json")
try:
    with open(path) as f:
        settings = json.load(f)
except (OSError, ValueError):
    settings = {}
for name in ("LANG", "LC_ALL"):
    settings.setdefault("env", {}).setdefault(name, "C.UTF-8")
os.makedirs(os.path.dirname(path), exist_ok=True)
with open(path, "w") as f:
    json.dump(settings, f, indent=2)
LOCALE
}
step 'Go on the PATH' go_on_path
step 'Postgres 16 on the PATH' postgres_on_path
step '*.localhost as this machine' localhost_names
step 'a UTF-8 locale' utf8_locale

# GitHub's own gh, out of the way of the one below when it is in the same place
if [ -x /usr/local/bin/gh ] && ! grep -q "athena's gh" /usr/local/bin/gh; then
	own=$(readlink -f /usr/local/bin/gh)
	if [ "$own" = /usr/local/bin/gh ]; then mv /usr/local/bin/gh /usr/local/lib/athena/gh; else ln -sf "$own" /usr/local/lib/athena/gh && rm /usr/local/bin/gh; fi
fi
cat >/usr/local/bin/gh <<'GH'
#!/usr/bin/env python3
"""athena's gh for a cloud session. The cloud's GitHub proxy refuses GraphQL, which `gh pr` is made of, so `gh pr view, list, checks, diff,
create, edit and comment` are done here with `gh api` and GitHub's REST API, with gh's own flags, JSON fields and exit codes, and `gh pr
ready` with the proxy's own route for it. Any other command goes to GitHub's gh as it is."""
import argparse, json, os, re, subprocess, sys, time
from urllib.parse import quote, urlencode

VERBS = ("view", "list", "checks", "diff", "create", "edit", "comment", "ready")


def real():
    me = os.path.realpath(__file__)
    for folder in ["/usr/local/lib/athena", *os.environ.get("PATH", "").split(":"), "/usr/bin"]:
        path = os.path.join(folder, "gh")
        if os.access(path, os.X_OK) and os.path.realpath(path) != me:
            return path
    stop("GitHub's own gh is not on this machine")


def stop(why, code=1):
    sys.stderr.write(f"gh: {why}\n")
    sys.exit(code)


def api(path, method="GET", body=None, accept=None, paginate=False, text=False):
    argv = [real(), "api", path] + (["-X", method] if method != "GET" else []) + (["-H", f"Accept: {accept}"] if accept else [])
    argv += (["--paginate"] if paginate else []) + (["--input", "-"] if body is not None else [])
    done = subprocess.run(argv, input=None if body is None else json.dumps(body), stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    if done.returncode:
        stop((done.stderr or done.stdout).strip() or f"{path} failed")
    if text:
        return done.stdout
    pages, at, said = [], 0, done.stdout.strip()
    while at < len(said):  # one JSON value after another, when there are pages
        value, at = json.JSONDecoder().raw_decode(said, at)
        pages.append(value)
        while at < len(said) and said[at].isspace():
            at += 1
    if not paginate:
        return pages[0] if pages else None
    return [item for page in pages for item in (page if isinstance(page, list) else [page])]


def git(*args):
    done = subprocess.run(["git", *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True)
    return done.stdout.strip()


def slug_of(args):
    given = args.repo or os.environ.get("GH_REPO") or git("remote", "get-url", "origin")
    parts = [part for part in re.split(r"[/:]", re.sub(r"\.git/?$", "", given or "")) if part]
    return "/".join(parts[-2:]) if len(parts) > 1 else stop("no repository: run it in a checkout, or name one with -R owner/name")


def number_of(args):
    """(repository, number) of the PR that was named by its number, URL or branch; else the current branch's."""
    which = args.pr
    url = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", which or "")
    if url:
        return url[1], int(url[2])
    slug = slug_of(args)
    if which and re.fullmatch(r"#?\d+", which):
        return slug, int(which.lstrip("#"))
    branch = which or git("branch", "--show-current") or stop("not on a branch: name the pull request")
    head = branch if ":" in branch else f"{slug.split('/')[0]}:{branch}"
    found = api(f"repos/{slug}/pulls?" + urlencode({"state": "all", "head": head, "per_page": 30})) or []
    if not found:
        stop(f'no pull requests found for branch "{branch}"')
    return slug, next((pr for pr in found if pr["state"] == "open"), found[0])["number"]


def who(user):
    return {"login": (user or {}).get("login") or "", "is_bot": (user or {}).get("type") == "Bot"}


def state_of(pr):
    return "MERGED" if pr.get("merged_at") else pr["state"].upper()


def reviews_of(slug, pr):
    return [{"id": r.get("node_id"), "author": who(r.get("user")), "authorAssociation": r.get("author_association"), "body": r.get("body") or "",
             "state": r.get("state"), "submittedAt": r.get("submitted_at"), "commit": {"oid": r.get("commit_id")}}
            for r in api(f"repos/{slug}/pulls/{pr['number']}/reviews?per_page=100", paginate=True)]


def latest(reviews):
    last = {}
    for review in reviews:
        if review["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED") or review["author"]["login"] not in last:
            last[review["author"]["login"]] = review
    return list(last.values())


def decision(slug, pr):
    """From the reviews alone: REST has no reviewDecision, so an approval is not known to be all that the repository asks for."""
    states = {review["state"] for review in latest(reviews_of(slug, pr))}
    return "CHANGES_REQUESTED" if "CHANGES_REQUESTED" in states else "APPROVED" if "APPROVED" in states else ""


def rollup(slug, pr):
    sha, out = pr["head"]["sha"], []
    for page in api(f"repos/{slug}/commits/{sha}/check-runs?per_page=100", paginate=True):
        out += [{"__typename": "CheckRun", "name": run["name"], "status": run["status"].upper(), "conclusion": (run.get("conclusion") or "").upper(),
                 "startedAt": run.get("started_at"), "completedAt": run.get("completed_at"), "detailsUrl": run.get("details_url") or "",
                 "workflowName": ""} for run in page.get("check_runs") or []]
    for page in api(f"repos/{slug}/commits/{sha}/status?per_page=100", paginate=True):
        out += [{"__typename": "StatusContext", "context": one["context"], "state": one["state"].upper(), "startedAt": one.get("created_at"),
                 "targetUrl": one.get("target_url") or "", "description": one.get("description") or ""} for one in page.get("statuses") or []]
    return out


def comments_of(slug, pr):
    return [{"id": c.get("node_id"), "author": who(c.get("user")), "authorAssociation": c.get("author_association"), "body": c.get("body") or "",
             "createdAt": c.get("created_at"), "url": c.get("html_url")}
            for c in api(f"repos/{slug}/issues/{pr['number']}/comments?per_page=100", paginate=True)]


def commits_of(slug, pr):
    out = []
    for c in api(f"repos/{slug}/pulls/{pr['number']}/commits?per_page=100", paginate=True):
        head, _, rest = c["commit"]["message"].partition("\n")
        out.append({"oid": c["sha"], "messageHeadline": head, "messageBody": rest.strip(), "authoredDate": c["commit"]["author"]["date"],
                    "committedDate": c["commit"]["committer"]["date"],
                    "authors": [{"login": (c.get("author") or {}).get("login") or "", "name": c["commit"]["author"]["name"],
                                 "email": c["commit"]["author"]["email"]}]})
    return out


FULL = ("additions", "deletions", "changedFiles", "mergeable", "mergeStateStatus", "maintainerCanModify", "mergedBy")  # a list leaves these out
FIELDS = {
    "number": lambda s, p: p["number"], "title": lambda s, p: p["title"], "body": lambda s, p: p.get("body") or "", "id": lambda s, p: p.get("node_id"),
    "url": lambda s, p: p["html_url"], "state": lambda s, p: state_of(p), "closed": lambda s, p: p["state"] == "closed",
    "isDraft": lambda s, p: bool(p.get("draft")), "author": lambda s, p: who(p.get("user")),
    "headRefName": lambda s, p: p["head"]["ref"], "headRefOid": lambda s, p: p["head"]["sha"],
    "headRepository": lambda s, p: {"name": (p["head"].get("repo") or {}).get("name") or ""},
    "headRepositoryOwner": lambda s, p: {"login": (p["head"].get("user") or {}).get("login") or ""},
    "isCrossRepository": lambda s, p: (p["head"].get("repo") or {}).get("full_name") != (p["base"].get("repo") or {}).get("full_name"),
    "baseRefName": lambda s, p: p["base"]["ref"], "baseRefOid": lambda s, p: p["base"]["sha"],
    "createdAt": lambda s, p: p.get("created_at"), "updatedAt": lambda s, p: p.get("updated_at"), "closedAt": lambda s, p: p.get("closed_at"),
    "mergedAt": lambda s, p: p.get("merged_at"), "mergedBy": lambda s, p: who(p["merged_by"]) if p.get("merged_by") else None,
    "mergeCommit": lambda s, p: {"oid": p["merge_commit_sha"]} if p.get("merged_at") else None,
    "mergeable": lambda s, p: {True: "MERGEABLE", False: "CONFLICTING"}.get(p.get("mergeable"), "UNKNOWN"),
    "mergeStateStatus": lambda s, p: (p.get("mergeable_state") or "unknown").upper(),
    "additions": lambda s, p: p.get("additions"), "deletions": lambda s, p: p.get("deletions"), "changedFiles": lambda s, p: p.get("changed_files"),
    "maintainerCanModify": lambda s, p: bool(p.get("maintainer_can_modify")),
    "labels": lambda s, p: [{key: label.get(key) for key in ("name", "color", "description")} for label in p.get("labels") or []],
    "assignees": lambda s, p: [who(one) for one in p.get("assignees") or []],
    "milestone": lambda s, p: {"number": p["milestone"]["number"], "title": p["milestone"]["title"]} if p.get("milestone") else None,
    "autoMergeRequest": lambda s, p: p.get("auto_merge"),
    "reviewRequests": lambda s, p: [who(one) for one in p.get("requested_reviewers") or []] + [
        {"name": team.get("name"), "slug": team.get("slug")} for team in p.get("requested_teams") or []],
    "reviews": reviews_of, "latestReviews": lambda s, p: latest(reviews_of(s, p)), "reviewDecision": decision, "statusCheckRollup": rollup,
    "comments": comments_of, "commits": commits_of,
    "files": lambda s, p: [{"path": f["filename"], "additions": f["additions"], "deletions": f["deletions"]}
                           for f in api(f"repos/{s}/pulls/{p['number']}/files?per_page=100", paginate=True)],
}


def wanted(args, known):
    names = [name.strip() for name in args.json.split(",") if name.strip()]
    for name in names:
        if name not in known:
            stop(f'Unknown JSON field: "{name}". Here are: {", ".join(sorted(known))}')
    return names


def shaped(slug, pr, names):
    if "additions" not in pr and any(name in FULL for name in names):
        pr = api(f"repos/{slug}/pulls/{pr['number']}")
    return {name: FIELDS[name](slug, pr) for name in names}


def give(value, args):
    if args.jq:
        done = subprocess.run(["jq", "-rc", args.jq], input=json.dumps(value), universal_newlines=True)
        sys.exit(done.returncode)
    print(json.dumps(value))


def view(args):
    slug, number = number_of(args)
    pr = api(f"repos/{slug}/pulls/{number}")
    if args.json:
        return give(shaped(slug, pr, wanted(args, FIELDS)), args)
    if args.comments:
        for one in sorted(comments_of(slug, pr) + [r for r in reviews_of(slug, pr) if r["body"]], key=lambda c: c.get("createdAt") or c.get("submittedAt") or ""):
            print(f"author:\t{one['author']['login']}\nassociation:\t{(one['authorAssociation'] or '').lower()}\nstatus:\t{(one.get('state') or 'none').lower()}"
                  f"\n--\n{one['body']}\n--")
        return None
    for key, value in (("title", pr["title"]), ("state", "DRAFT" if pr.get("draft") and pr["state"] == "open" else state_of(pr)),
                       ("author", who(pr.get("user"))["login"]), ("labels", ", ".join(one["name"] for one in pr.get("labels") or [])),
                       ("assignees", ", ".join(one["login"] for one in pr.get("assignees") or [])),
                       ("reviewers", ", ".join(one["login"] for one in pr.get("requested_reviewers") or [])), ("number", pr["number"]),
                       ("url", pr["html_url"]), ("additions", pr.get("additions")), ("deletions", pr.get("deletions"))):
        print(f"{key}:\t{value}")
    print(f"--\n{pr.get('body') or ''}")


def listing(args):
    slug = slug_of(args)
    query = {"state": "closed" if args.state == "merged" else args.state, "per_page": 100}
    if args.head:
        query["head"] = args.head if ":" in args.head else f"{slug.split('/')[0]}:{args.head}"
    if args.base:
        query["base"] = args.base
    rows, page = [], 1
    while len(rows) < args.limit:
        found = api(f"repos/{slug}/pulls?" + urlencode({**query, "page": page})) or []
        rows += [pr for pr in found if (args.state != "merged" or pr.get("merged_at")) and (not args.author or who(pr.get("user"))["login"] == args.author)
                 and set(split(args.label)) <= {label["name"] for label in pr.get("labels") or []} and (not args.draft or pr.get("draft"))]
        if len(found) < 100:
            break
        page += 1
    rows = rows[:args.limit]
    if args.json:
        names = wanted(args, FIELDS)
        return give([shaped(slug, pr, names) for pr in rows], args)
    for pr in rows:
        print(f"{pr['number']}\t{pr['title']}\t{pr['head']['ref']}\t{'DRAFT' if pr.get('draft') and pr['state'] == 'open' else state_of(pr)}\t{pr['created_at']}")


BUCKETS = {"SUCCESS": "pass", "NEUTRAL": "skipping", "SKIPPED": "skipping", "CANCELLED": "cancel", "FAILURE": "fail", "ERROR": "fail", "TIMED_OUT": "fail",
           "ACTION_REQUIRED": "fail", "STARTUP_FAILURE": "fail", "STALE": "fail"}
CHECK = ("name", "state", "bucket", "link", "startedAt", "completedAt", "description", "workflow")


def checks(args):
    slug, number = number_of(args)
    names = wanted(args, CHECK) if args.json else None
    while True:
        rows = []
        for one in rollup(slug, api(f"repos/{slug}/pulls/{number}")):
            state = one.get("conclusion") or one.get("state") or one.get("status")
            rows.append({"name": one.get("name") or one.get("context"), "state": state, "bucket": BUCKETS.get(state, "pending"),
                         "link": one.get("detailsUrl") or one.get("targetUrl") or "", "startedAt": one.get("startedAt"),
                         "completedAt": one.get("completedAt"), "description": one.get("description") or "", "workflow": ""})
        buckets = {row["bucket"] for row in rows}
        if not args.watch or "pending" not in buckets or (args.fail_fast and "fail" in buckets):
            break
        time.sleep(args.interval)
    if not rows:
        stop(f"no checks reported on #{number}")
    if args.required:
        sys.stderr.write("gh: REST does not say which checks are required, so these are all of them\n")
    if names:
        return give([{name: row[name] for name in names} for row in rows], args)
    for row in rows:
        print(f"{row['name']}\t{row['bucket']}\t{row['link']}\t{row['description']}")
    sys.exit(1 if buckets & {"fail", "cancel"} else 8 if "pending" in buckets else 0)


def diff(args):
    slug, number = number_of(args)
    if args.name_only:
        for one in api(f"repos/{slug}/pulls/{number}/files?per_page=100", paginate=True):
            print(one["filename"])
        return
    sys.stdout.write(api(f"repos/{slug}/pulls/{number}", accept=f"application/vnd.github.{'patch' if args.patch else 'diff'}", text=True))


def split(given):
    return [one.strip() for value in given or [] for one in value.split(",") if one.strip()]


def body_of(args):
    if args.body_file:
        if args.body_file == "-":
            return sys.stdin.read()
        try:
            with open(args.body_file, encoding="utf-8") as f:
                return f.read()
        except OSError as exc:
            stop(f"cannot read the body: {exc}")
    return args.body


def reviewers(names):
    return {"reviewers": [name for name in names if "/" not in name], "team_reviewers": [name.split("/", 1)[1] for name in names if "/" in name]}


def people(names):
    return [api("user")["login"] if name == "@me" else name for name in names]


def create(args):
    slug = slug_of(args)
    title, body = args.title, body_of(args)
    if args.fill:
        title, body = title or git("log", "-1", "--format=%s"), git("log", "-1", "--format=%b") if body is None else body
    if not title:
        stop("a pull request needs --title and --body here, or --fill: nobody can be asked")
    head = args.head or git("branch", "--show-current") or stop("not on a branch: name one with --head")
    made = api(f"repos/{slug}/pulls", "POST", {"title": title, "body": body or "", "head": head, "draft": args.draft,
                                               "base": args.base or api(f"repos/{slug}")["default_branch"]})
    print(made["html_url"], flush=True)  # it is there, whatever becomes of the rest
    change(slug, made["number"], labels=split(args.label), assignees=split(args.assignee), asked=split(args.reviewer))


def change(slug, number, labels=(), assignees=(), asked=(), no_labels=(), no_assignees=(), not_asked=()):
    issue, pull = f"repos/{slug}/issues/{number}", f"repos/{slug}/pulls/{number}"
    if labels:
        api(f"{issue}/labels", "POST", {"labels": list(labels)})
    for name in no_labels:
        api(f"{issue}/labels/{quote(name, safe='')}", "DELETE")
    if assignees:
        api(f"{issue}/assignees", "POST", {"assignees": people(assignees)})
    if no_assignees:
        api(f"{issue}/assignees", "DELETE", {"assignees": people(no_assignees)})
    if asked:
        api(f"{pull}/requested_reviewers", "POST", reviewers(asked))
    if not_asked:
        api(f"{pull}/requested_reviewers", "DELETE", reviewers(not_asked))


def edit(args):
    slug, number = number_of(args)
    fields = {key: value for key, value in (("title", args.title), ("body", body_of(args)), ("base", args.base)) if value is not None}
    if fields:
        api(f"repos/{slug}/pulls/{number}", "PATCH", fields)
    change(slug, number, split(args.add_label), split(args.add_assignee), split(args.add_reviewer), split(args.remove_label),
           split(args.remove_assignee), split(args.remove_reviewer))
    print(f"https://github.com/{slug}/pull/{number}")


def comment(args):
    slug, number = number_of(args)
    body = body_of(args)
    if not (body or "").strip():
        stop("a comment needs --body or --body-file here: nobody can be asked")
    print(api(f"repos/{slug}/issues/{number}/comments", "POST", {"body": body})["html_url"])


def ready(args):
    slug, number = number_of(args)
    api(f"repos/{slug}/pulls/{number}/ccr/{'convert_to_draft' if args.undo else 'ready_for_review'}", "POST")  # the cloud proxy's: REST has neither
    print(f"https://github.com/{slug}/pull/{number}")


def parsed(verb, words):
    p = argparse.ArgumentParser(prog=f"gh pr {verb}", allow_abbrev=False, epilog="done by athena with GitHub's REST API: other flags are not there")
    p.add_argument("-R", "--repo")
    if verb not in ("list", "create"):
        p.add_argument("pr", nargs="?")
    if verb in ("view", "list", "checks"):
        p.add_argument("--json")
        p.add_argument("-q", "--jq")
    if verb == "view":
        p.add_argument("-c", "--comments", action="store_true")
    if verb == "list":
        p.add_argument("-s", "--state", choices=("open", "closed", "merged", "all"), default="open")
        p.add_argument("-L", "--limit", type=int, default=30)
        for flags in (("-H", "--head"), ("-B", "--base"), ("-A", "--author")):
            p.add_argument(*flags)
        p.add_argument("-l", "--label", action="append")
        p.add_argument("-d", "--draft", action="store_true")
    if verb == "checks":
        for flag in ("--watch", "--fail-fast", "--required"):
            p.add_argument(flag, action="store_true")
        p.add_argument("-i", "--interval", type=int, default=10)
    if verb == "ready":
        p.add_argument("--undo", action="store_true")
    if verb == "diff":
        p.add_argument("--name-only", action="store_true")
        p.add_argument("--patch", action="store_true")
        p.add_argument("--color")
    if verb in ("create", "edit"):
        p.add_argument("-t", "--title")
        p.add_argument("-B", "--base")
    if verb in ("create", "edit", "comment"):
        p.add_argument("-b", "--body")
        p.add_argument("-F", "--body-file")
    if verb == "create":
        p.add_argument("-H", "--head")
        p.add_argument("-d", "--draft", action="store_true")
        p.add_argument("-f", "--fill", "--fill-first", "--fill-verbose", action="store_true")
        for flags in (("-l", "--label"), ("-a", "--assignee"), ("-r", "--reviewer")):
            p.add_argument(*flags, action="append")
    if verb == "edit":
        for name in ("label", "assignee", "reviewer"):
            p.add_argument(f"--add-{name}", action="append")
            p.add_argument(f"--remove-{name}", action="append")
    args = p.parse_args(words)
    if getattr(args, "jq", None) and not args.json:
        stop("--jq needs --json")
    return args


def main(words):
    if words[:1] != ["pr"] or words[1:2] == [] or words[1] not in VERBS or "--help" in words or "-h" in words:
        path = real()
        os.execv(path, [path, *words])
    {"view": view, "list": listing, "checks": checks, "diff": diff, "create": create, "edit": edit, "comment": comment,
     "ready": ready}[words[1]](parsed(words[1], words[2:]))


main(sys.argv[1:])
GH
if missing sips || grep -q "athena's sips" "$(command -v sips)"; then
	cat >/usr/local/bin/sips <<'SIPS'
#!/usr/bin/env python3
"""The part of macOS's `sips` that scripts use, over ImageMagick: -g <property>, -Z <most>, -z <height> <width>, --resampleWidth,
--resampleHeight, -c <height> <width>, -r <degrees>, -s format <f>, -s formatOptions <quality>, --out <file or folder>."""
import os, subprocess, sys

ALIASES = {"--getProperty": "-g", "--resampleHeightWidthMax": "-Z", "--resampleHeightWidth": "-z", "--cropToHeightWidth": "-c", "--rotate": "-r",
           "--setProperty": "-s", "-o": "--out"}
WANTS = {"-g": 1, "-Z": 1, "-z": 2, "-c": 2, "-r": 1, "-s": 2, "--resampleWidth": 1, "--resampleHeight": 1, "--out": 1}
words, files, ask, work, form, out = sys.argv[1:], [], [], [], None, None
while words:
    word = ALIASES.get(words[0], words[0])
    words = words[1:]
    if not word.startswith("-"):
        files.append(word)
        continue
    if word not in WANTS or len(words) < WANTS[word]:
        sys.exit(f"sips: {word} is not in athena's sips for Linux: use ImageMagick's `convert`")
    given, words = words[:WANTS[word]], words[WANTS[word]:]
    if word == "-g":
        ask += given
    elif word == "--out":
        out = given[0]
    elif word == "-s":
        if given[0] == "format":
            form = given[1]
        elif given[0] == "formatOptions":
            work += ["-quality", {"low": "40", "normal": "70", "high": "85", "best": "95"}.get(given[1], given[1].rstrip("%"))]
        else:
            sys.exit(f"sips: the property {given[0]} can't be set by athena's sips for Linux")
    else:
        work += {"-Z": lambda a: ["-resize", f"{a}x{a}"], "-z": lambda h, w: ["-resize", f"{w}x{h}!"], "--resampleWidth": lambda w: ["-resize", w],
                 "--resampleHeight": lambda h: ["-resize", f"x{h}"], "-r": lambda d: ["-rotate", d],
                 "-c": lambda h, w: ["-gravity", "center", "-crop", f"{w}x{h}+0+0", "+repage"]}[word](*given)
if not files:
    sys.exit("sips: no file given")
for path in files:
    if not os.path.isfile(path):
        sys.exit(f"sips: {path} is not a file")
    if ask:
        said = subprocess.run(["identify", "-format", "%w %h %m\n", path + "[0]"], stdout=subprocess.PIPE, universal_newlines=True, check=True).stdout.split()
        have = {"pixelWidth": said[0], "pixelHeight": said[1], "format": said[2].lower()}
        print(os.path.abspath(path))
        for name in have if "all" in ask else ask:
            print(f"  {name}: {have.get(name, '<nil>')}")
    if work or form or out:
        target = out or path
        if os.path.isdir(target):
            name = os.path.basename(path)
            target = os.path.join(target, os.path.splitext(name)[0] + "." + form if form else name)
        done = subprocess.run(["convert", path, *work, f"{form}:{target}" if form else target])
        if done.returncode:
            sys.exit(done.returncode)
        print(os.path.abspath(target))
SIPS
	chmod 755 /usr/local/bin/sips
fi
cat >/usr/local/bin/gh-review-thread <<'THREAD'
#!/bin/bash
# gh-review-thread reply <PRRT_id> <body-file|-> | resolve <PRRT_id>: GitHub's REST API has neither, so athena does it from its owner's Mac.
exec python3 /var/lib/athena/agent.py review-thread "$@"
THREAD
cat >/usr/local/bin/athena-join <<'JOIN'
#!/bin/bash
# Puts this VM on its owner's tailnet as an ephemeral node tagged tag:athena-cloud, reachable by athena on the owner's Mac
# over SSH and able to reach nothing. Safe to run again: a VM that is on the tailnet is left alone.
#
# The credential that makes join keys is not in this VM. It is a network secret of the cloud environment: the session's
# proxy adds it to the one token request below after that request has left. What comes back is a token good for an hour
# that can only make keys for this tag, and from it a key that works once and expires in two minutes.
mkdir -p /var/lib/athena /run/athena
exec 9>/run/athena/join.lock
flock -w 60 9 || exit 0
sock=/run/athena/tailscaled.sock
ts() { tailscale --socket=$sock "$@"; }
if ts status --json 2>/dev/null | grep -q '"BackendState": *"Running"'; then
	echo "already on the tailnet"
	exit 0
fi
if ! pgrep -x tailscaled >/dev/null; then
	setsid nohup tailscaled --tun=userspace-networking --state=mem: --statedir=/run/athena/ts --socket=$sock \
		>/var/log/athena-tailscaled.log 2>&1 </dev/null &
	for _ in $(seq 1 20); do ts status >/dev/null 2>&1 && break; [ -S $sock ] && break; sleep 0.5; done
fi
field() { python3 -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1]) or "")' "$1" 2>/dev/null; }
token=$(curl -sS -m 20 -X POST -d grant_type=client_credentials ${TS_OAUTH_CLIENT_ID:+-d client_id=$TS_OAUTH_CLIENT_ID} \
	https://api.tailscale.com/api/v2/oauth/token | field access_token)
if [ -z "$token" ]; then
	echo "athena-join: no token came back: is the environment's network secret for api.tailscale.com set?" >&2
	exit 1
fi
# The token and the key go from here to curl and tailscale in root-only files, never on a command line.
(umask 077; printf 'Authorization: Bearer %s\n' "$token" >/run/athena/auth-header)
unset token
key=$(curl -sS -m 20 -X POST -H @/run/athena/auth-header -H 'Content-Type: application/json' \
	-d '{"capabilities":{"devices":{"create":{"reusable":false,"ephemeral":true,"preauthorized":true,"tags":["tag:athena-cloud"]}}},"expirySeconds":120,"description":"athena cloud runner"}' \
	https://login.tailscale.com/api/v2/tailnet/-/keys | field key)
rm -f /run/athena/auth-header
if [ -z "$key" ]; then
	echo "athena-join: no join key came back" >&2
	exit 1
fi
(umask 077; printf '%s' "$key" >/run/athena/join-key)
unset key
session=${CLAUDE_CODE_REMOTE_SESSION_ID:-$(hostname)}
name="athena-$(printf '%s' "${session#*_}" | tr 'A-Z' 'a-z' | tr -cd 'a-z0-9-' | cut -c1-50)"
ts up --auth-key=file:/run/athena/join-key --hostname="$name" --ssh --advertise-tags=tag:athena-cloud --timeout=40s
code=$?
rm -f /run/athena/join-key
[ $code -eq 0 ] && echo "on the tailnet as $name"
exit $code
JOIN
cat >/usr/local/bin/athena-repo-tools <<'REPO'
#!/bin/bash
# At the start of a session: the versions that the repositories checked out here name, where the machine has others. What can't be had is
# written down with what the setup could not install, until a later start has it.
. /usr/local/lib/athena/steps.sh
exec 9>/run/athena-repo-tools.lock
flock -n 9 || exit 0
for held in $failures $logs/times; do # without what an earlier start wrote, which a cached image holds too
	touch "$held"
	kept=$(grep -v "the repository's " "$held")
	printf '%s' "${kept:+$kept
}" >"$held"
done
files() { # files <name>: the repositories' own, the nearest to their top first
	find /home/user -maxdepth 6 \( -name node_modules -o -name vendor -o -name testdata -o -name .git -o -name .athena \) -prune -o \
		-name "$1" -type f -print | awk -F/ '{print NF, $0}' | sort -n | cut -d' ' -f2-
}
repo_pnpm() { # as a package.json's "packageManager" pins it; a repository that is pnpm's and pins none gets the latest 10
	want=$(files package.json | while read -r file; do
		{ cat "$file" && echo; } | sed -n 's/.*"packageManager" *: *"pnpm@\([0-9][0-9A-Za-z.-]*\).*/\1/p'
	done | head -n 1)
	if [ -z "$want" ]; then
		[ -n "$(files pnpm-lock.yaml)$(files pnpm-workspace.yaml)" ] || return 0
		want=10
	fi
	# asked in /, as in a repository pnpm says the version that is pinned there
	have=$(cd / && pnpm --version)
	[ "$have" = "$want" ] || timeout 100 npm install -g "pnpm@$want" || [ "${have%%.*}" = "$want" ] || return 1
	[ -e /usr/local/bin/pnpm ] || ln -sf "$(npm prefix -g)/bin/pnpm" /usr/local/bin/pnpm
}
repo_go() { # Go itself fetches the version that a go.mod or go.work names, the first time it is run there
	{ files go.work; files go.mod; } | {
		bad=
		while read -r file; do
			(cd "${file%/*}" && timeout 100 go version) || { echo "$file" && bad=1; }
		done
		[ -z "$bad" ]
	}
}
step "the repository's pnpm" repo_pnpm
step "the repository's Go toolchain" repo_go
# athena reads what failed once, as its worker starts, which may be over by now
without=$(grep "the repository's " $failures | tr '\n' ',' | sed 's/,$//; s/,/, /g')
[ -z "$without" ] || [ ! -e /var/lib/athena/worker.json ] ||
	python3 /var/lib/athena/agent.py msg "this machine is without $without: its logs are in $logs"
REPO
cat >/usr/local/bin/athena-link-start <<'START'
#!/bin/bash
# The SessionStart hook: Docker, the repository's tools and the join in the background, so a session never waits for them.
[ -n "$ATHENA_TERMINAL" ] && exit 0
if command -v dockerd >/dev/null 2>&1 && ! pgrep -x dockerd >/dev/null; then
	rm -f /var/run/docker.pid # of one that a pause or the setup stopped
	setsid nohup dockerd >>/var/log/dockerd.log 2>&1 </dev/null &
fi
setsid nohup /usr/local/bin/athena-repo-tools >>/var/log/athena-repo-tools.log 2>&1 </dev/null &
setsid nohup /usr/local/bin/athena-join >>/var/log/athena-join.log 2>&1 </dev/null &
exit 0
START
cat >/usr/local/bin/athena-prompt <<'PROMPT'
#!/usr/bin/env python3
"""The UserPromptSubmit hook. A prompt that athena launched a worker with starts with a line naming that worker and athena's own
program for this machine, by the hash of its content; the program is fetched from the repository and given the prompt. It starts the
worker in a terminal here and keeps the session open while that worker is wanted. Any other session is left as it is."""
import json, os, re, subprocess, sys
HOME, HEADER = "/var/lib/athena", "athena-worker:"
if os.environ.get("ATHENA_TERMINAL"):  # the worker's own Claude: its tab is told that it works
    subprocess.run([sys.executable, os.path.join(HOME, "agent.py"), "state", "working", "--gate"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    sys.exit(0)
raw = sys.stdin.read()
event = json.loads(raw)
if str(event.get("prompt") or "").strip() == "Reply with the one word: ok":  # the one thing the session's own model is asked
    sys.exit(0)
head = str(event.get("prompt") or "").partition("\n")[0]
program = os.path.join(HOME, "agent.py")
if head.startswith(HEADER):
    ref = json.loads(head[len(HEADER):])["runner"]
    found = re.fullmatch(r"refs/athena/runner/([0-9a-f]{40,64})", ref)
    git = ["git", "-C", event["cwd"]]
    if not found or subprocess.run(["timeout", "90", *git, "fetch", "-q", "origin", ref]).returncode:
        print(json.dumps({"decision": "block", "reason": "athena's program for this machine could not be fetched: " + ref}))
        sys.exit(0)
    text = subprocess.run([*git, "cat-file", "blob", found[1]], stdout=subprocess.PIPE, check=True).stdout
    os.makedirs(HOME, exist_ok=True)
    with open(program, "wb") as f:
        f.write(text)
    os.chmod(program, 0o755)
    if not os.path.lexists("/usr/local/bin/athena"):
        os.symlink(program, "/usr/local/bin/athena")
elif not os.path.exists(os.path.join(HOME, "worker.json")):
    sys.exit(0)
sys.exit(subprocess.run([sys.executable, program, "session"], input=raw, text=True).returncode)
PROMPT
cat >/usr/local/bin/athena-awake <<'AWAKE'
#!/bin/bash
# The Stop hook: while a worker of athena's is wanted here, its session is not left idle, or its VM would be paused. Waits a few
# minutes, then has the session's own small model say one word more. Any other session ends its turn as usual.
if [ -n "$ATHENA_TERMINAL" ]; then # the worker's own Claude: its turn ends with a report, and then its tab is told that it is done
	python3 /var/lib/athena/agent.py state done --gate 2>/dev/null
	exit 0
fi
[ -e /var/lib/athena/worker.json ] || exit 0
exec python3 /var/lib/athena/agent.py awake
AWAKE
chmod 755 /usr/local/bin/gh /usr/local/bin/gh-review-thread /usr/local/bin/athena-repo-tools /usr/local/bin/athena-join /usr/local/bin/athena-link-start /usr/local/bin/athena-prompt /usr/local/bin/athena-awake

python3 - <<'HOOK' >$logs/hooks.log 2>&1 || failed "the hooks in Claude Code's settings, without which no worker starts" $logs/hooks.log
import json, os
path = os.path.expanduser("~/.claude/settings.json")
try:
    with open(path) as f:
        settings = json.load(f)
except (OSError, ValueError):
    settings = {}
# By default Claude Code lets a Stop hook go on only 8 times in a row, which is about half an hour of a worker's life.
settings.setdefault("env", {})["CLAUDE_CODE_STOP_HOOK_BLOCK_CAP"] = "0"
for event, command, timeout in (("SessionStart", "/usr/local/bin/athena-link-start", 20),
                                ("UserPromptSubmit", "/usr/local/bin/athena-prompt", 300),
                                ("Stop", "/usr/local/bin/athena-awake", 600)):
    entries = settings.setdefault("hooks", {}).setdefault(event, [])
    if not any(hook.get("command") == command for entry in entries for hook in entry.get("hooks") or []):
        # a prompt whose hook fails goes to no model at all
        entries.append({"hooks": [{"type": "command", "command": command, "timeout": timeout,
                                   **({"onFailure": "block"} if event == "UserPromptSubmit" else {})}]})
os.makedirs(os.path.dirname(path), exist_ok=True)
with open(path, "w") as f:
    json.dump(settings, f, indent=2)
HOOK
if [ -s $failures ]; then
	printf 'athena setup: %s thing(s) FAILED, in %ss. Logs: %s\n' "$(wc -l <$failures | tr -d ' ')" "$(($(date +%s) - started))" $logs >&2
else
	printf 'athena setup: all done in %ss\n' "$(($(date +%s) - started))"
fi
exit 0
