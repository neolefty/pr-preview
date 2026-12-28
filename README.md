# PR previews

Every open (non-fork) PR on a participating repo gets a live test instance at
`https://<project>-pr-<number>.preview.beechersoftware.com/?pp=<key>`, linked
from a sticky comment on the PR. Projects can turn the key off (see
[Access gate](#access-gate)). One reconciler and one wildcard DNS record
serve several projects (officer-votes, pomodorogue, generals-royale,
midwest-map), and this repo holds the tooling and the configs for all of them. Instances update
automatically on push and are destroyed when the PR closes. This doc is written
for coding agents and humans maintaining or porting the system.

It is built for one home server and the few projects on it, not as a general
product. Anyone is welcome to copy it (see `LICENSE`): the host-specific parts are
the `config.*.json` files and `User=` in `pr-preview@.service`.

## How it works

A **pull-based reconciler** (`reconcile.py`) runs every ~3 minutes from a
systemd timer on the host (`calcite`, the box that also serves production).
Each run:

1. Lists open PRs via `gh pr list` (fork PRs are skipped — never auto-deploy
   code from forks).
2. Lists running preview containers via Docker labels
   (`pr-preview.project`, `pr-preview.pr`, `pr-preview.sha`).
3. Tears down previews whose PR closed (container + data volume + Caddy block).
4. For each PR whose head SHA isn't already running: fetches `pull/<n>/head`
   into a bare clone, builds the repo's own `Dockerfile` via
   `git archive | docker build -`, starts a resource-capped container and writes
   a Caddy site block.
5. Reloads Caddy if any site block changed.
6. Waits for the new containers to answer ([Health check](#health-check)) and
   upserts each sticky PR comment with the result.
7. Prunes unused preview images and updates the index page (below).

There is no webhook, runner, or daemon — just `gh`, `git`, `docker`, and one
timer. A SHA that fails to build or to answer is recorded in the state dir and not
retried until a new push (the PR comment says so).

## Health check

The PR comment says "Deployed" only once the app has answered on its local port with
a 2xx or 3xx status, and still does 3 seconds later without having restarted. If
that doesn't happen within the timeout, or the container restarts three times, the
comment says the preview is down and why, and the index page says "app failed to
start". The container is stopped but kept for its logs. The version it replaced is
already gone, so the link gives a 502 until the next push.

Two optional settings in a project's config:

| Setting | Default | Meaning |
|---|---|---|
| `health_path` | `"/"` | the path to request; redirects are not followed |
| `health_timeout` | `60` | seconds to wait for a good answer |

All of a run's new containers are checked at the same time, after its builds, so slow
apps delay the run by one timeout at most, not one each.

Each container gets its commit's full SHA in `PREVIEW_COMMIT`, so an app can report
which build is running.

PR comments never quote the app's logs, because repos can be public and logs can hold
secrets. The comment gives the command to read them on the host:
`docker logs pp-<project>-pr<n>`.

A preview that passed isn't requested again unless Docker reports it restarting, but
one that restarts twice or more between runs is marked as crashing. A stopped one is
deployed again. One that hasn't passed, because the run was cut short or it was started by a
version without health checks, is checked on the next run without a rebuild.

## Naming & port conventions

Everything is keyed on **PR number**, never branch name:

- hostname from the config's `host_template`
  (`{project}-pr-{pr}.preview.beechersoftware.com`), container
  `pp-<project>-pr<n>`, volume `ppdata-<project>-pr<n>`, port `port_base + n`
  (officer-votes 4000, pomodorogue 15000, generals-royale 16000, midwest-map 17000; so
  officer-votes PR 123 → 4123). Windows avoid ports of common host services
  (Postgres 5432, Redis 6379, X11 6000+); a taken port makes `docker run` fail,
  and the PR comment says the container failed to start.

The project goes in the *same* DNS label as the PR number (`officer-votes-pr-12`,
not `pr-12.officer-votes`) because a wildcard record matches exactly one label:
this way `*.preview.beechersoftware.com` covers every project with no per-project
DNS.

Why: PR numbers are always DNS-safe, short, stable, unique, and map to ports
arithmetically. Branch names would need slugging (`/`, case, 63-char DNS
labels) and a hash-based port scheme with collision handling. Consequence:
**branch names need no special conventions** for previews. Each project gets
a 1000-port window; PR numbers ≥ 1000 are rejected (revisit then).

## Access gate

The app sends `Authorization: Bearer <token>` on its own requests, so HTTP
basic auth at the proxy would clash with it. Instead the generated Caddy
block implements a cookie gate: a request carrying `?pp=<preview_key>` gets a
30-day cookie and a redirect; requests with the cookie are proxied; anything
else gets a 401. The keyed link in the (public) PR comment means this blocks
drive-by scanners, not determined humans — acceptable for throwaway test
instances with fake data. The key lives in `/etc/pr-preview/<project>.json`
on the host, not in the repo. It may contain only letters, digits, `-` and `_`,
because it goes unescaped into URLs, the cookie and the Caddy config.

A project that doesn't need the gate can set `"locked": false` in its config, as
midwest-map does. Its previews then open for anyone, at links without a key, with
a `noindex` header to keep them out of search results. The default is `true`. The
next reconcile applies a change to running previews, but each PR comment keeps its
old link until the next deploy. After unlocking, old keyed links still work; after
locking, the old link gets a 401, so push or force a rebuild to get a keyed one.
`preview_key` stays in the config either way.

The cookie is readable by page scripts (not `HttpOnly`) so an app can put the
key on links it hands out. officer-votes does this for its invite link: the
"Copy" button in the lobby copies `/e/<code>?pp=<key>`, which opens on a device
that has never seen the PR comment, while the link shown on screen stays as it
looks in production. The gate accepts `?pp=` on any path and redirects to the
same path without the query.

The gate cookie is host-only (no `Domain` attribute), so it unlocks exactly one
preview and never reaches other previews or other `beechersoftware.com` hosts.
The reverse isn't enforceable: code running in any preview can set its own
cookie with `Domain=.preview.beechersoftware.com` or `Domain=.beechersoftware.com`,
and browsers treat all of them as one site for `SameSite`. Fine for throwaway
test apps; don't point previews at anything that trusts cookies on
`beechersoftware.com`. Full isolation would need a separate registrable domain
for previews (ideally on the Public Suffix List).

## WebSockets

Adding or removing a preview reloads Caddy, and a reload normally closes every open
WebSocket on every site. The generated blocks set `stream_close_delay 24h`, which keeps
a preview's connections open for a day after a reload. A connection still ends when its
own preview is replaced or removed. Sites in `/etc/caddy/Caddyfile` are cut off unless
their `reverse_proxy` has the same line.

Installing the version that added this rewrites the blocks of running previews. That
causes one reload per project on its next run, which drops open connections one last
time, so install it when nobody is using a preview. A PR whose latest push failed keeps
its old block, and so its old behavior, until a push succeeds.

## Index page

`https://index.preview.beechersoftware.com/` lists every project's
open PRs with their status and links to the PR and the preview. It is a static
file: each project's run writes `/var/lib/pr-preview/status/<project>.json`, then
renders `/var/lib/pr-preview/www/index.html` from all of those files, and Caddy
serves it. "Checked" turns red after 15 minutes without a finished run, which
means a stuck timer, a failing run or a very long build.

Anyone can open the page, and public repos' links include their preview key (if
the project is locked), so they open in one click. Private repos (the reconciler
asks GitHub) are listed without a preview link unless the project is unlocked: open
those from the keyed link in the PR comment. Their PR titles and branch names are
still shown. Two optional settings change this:

- `"locked": true` in `/etc/pr-preview/index.json` puts the page behind the same
  cookie gate as the previews, with its own `index_key`, and shows every project's
  keyed links. `setup-root.sh` prints the page's link, with the key if it is locked.
- `"private": true` or `false` in a project's config overrides what GitHub says.

A repo with no app to preview can still have its PRs listed: set `"preview": false`, as
this repo does. Its config then needs only `project`, `repo`, `caddy_dir` and
`state_dir` (see `config.pr-preview.json`), and `sudo bash setup-root.sh <project>`
starts its timer. Nothing is built and no PR comments are written. Fork PRs are
listed too, since none of their code runs.

Changes take effect on the next reconcile. Without `index.json` there is no index
page. After retiring a project, delete its status file to drop it from the page.

## Files

| File | Purpose | Installed to |
|---|---|---|
| `reconcile.py` | the reconciler (Python stdlib only) | `/opt/pr-preview/` |
| `config.<project>.json` | per-project settings template | `/etc/pr-preview/<project>.json` |
| `config.index.json` | index page settings template | `/etc/pr-preview/index.json` |
| `pr-preview@.service` / `.timer` | systemd template units, instance = project | `/etc/systemd/system/` |
| `test_reconcile.py` | tests for the reconciler | not installed |
| `setup-root.sh` | idempotent one-time root install | run via `sudo` |

Host-side pieces created by setup: `/etc/caddy/preview/` (reconciler-writable
site blocks, imported by one line appended to `/etc/caddy/Caddyfile`), a
sudoers rule allowing only `systemctl reload caddy`, `/var/lib/pr-preview/` (index
page), and the state dir
`~/.local/state/pr-preview/<project>/` (bare clone, lock, and `state.json`: which
SHAs failed or passed the health check, and restart counts).

## Host requirements

- Caddy as a systemd service using `/etc/caddy/Caddyfile` (stock build; certs
  are per-hostname HTTP-01, so no DNS plugin or wildcard cert needed)
- Docker, with the run user in the `docker` group
- `gh` authenticated as a user that can read PRs and write comments. Git fetches
  through the same login, so private repos work too
- Python ≥ 3.10
- A wildcard DNS record covering `host_template`. In place:
  `*.preview.beechersoftware.com CNAME home.beechersoftware.com`, so a home
  IP change only needs `home` updated.
- Let's Encrypt allows 50 new certs/week per registered domain; all projects
  share beechersoftware.com's budget (one cert per PR hostname).

## Operations

```sh
systemctl start pr-preview@officer-votes.service   # reconcile right now
journalctl -u pr-preview@officer-votes -f          # logs
systemctl list-timers 'pr-preview@*'               # timer status
docker ps --filter label=pr-preview.project=officer-votes
cat /etc/caddy/preview/*.caddy                     # generated site blocks
```

Test changes with `python3 -m unittest` (CI runs it too).

The timers run the installed copy in `/opt/pr-preview/`, so merging here changes
nothing until it is installed. To install a new `reconcile.py`, on the host:

```sh
cd ~/source/pr-preview && git pull && sudo bash setup-root.sh
```

That re-copies the script; everything else is idempotent.

To force a rebuild of one PR: `docker rm -f pp-officer-votes-pr<n>` and wait
for (or start) the next reconcile. If that SHA is marked failed, also delete the
project's `state.json` in the state dir while no reconcile is running; the project's
failed PRs are then rebuilt and its running previews checked again. To wipe a
preview's election data: remove its container, then
`docker volume rm ppdata-officer-votes-pr<n>`.

## Troubleshooting

- **"Preview is down" on the PR**: the app crashed or didn't answer. Run
  `docker logs pp-<project>-pr<n>` on the host. If it works but answers `/` with an
  error or needs longer to start, set `health_path` or `health_timeout`,
  then follow the steps for a failed SHA under [Operations](#operations).
- **No preview appears**: `journalctl -u pr-preview@officer-votes` — most
  likely a docker build failure (logged, and noted on the PR) or `gh` auth.
- **Caddy reload fails**: the generated blocks are validated implicitly by
  reload; a failure leaves the old config running. `caddy validate --config
  /etc/caddy/Caddyfile` shows the offending file.
- **Cert errors on first visit**: Let's Encrypt issuance happens on the first
  request to a new preview hostname; give it a few seconds and retry. Needs
  ports 80/443 reachable and the wildcard DNS record in place.
- **401 despite the keyed link**: the key in the PR comment must match
  `preview_key` in `/etc/pr-preview/<project>.json` (changing the key orphans
  old comments until the next deploy rewrites them).

## Porting to another project

To only list a repo's PRs, see [Index page](#index-page). For previews:

1. Add a root `Dockerfile` (and `.dockerignore`) to the project that builds
   and serves the whole app on one port, answering `/` with a 2xx or 3xx status
   within a minute of starting (or set `health_path` and `health_timeout`).
2. Add `config.<project>.json` here: repo slug, the shared `host_template`
   (must contain `{project}` and `{pr}`), a
   fresh `port_base` at least 1000 away from other projects on the same host,
   the container's internal port, env/data mount if it keeps data, and
   `"locked": false` if anyone may open its previews. Values needed
   while the image builds go in `build_args`; they stay in the image history, so
   never put a secret there. For one that shouldn't be in this public repo, use a
   `__NAME__` placeholder: the reconciler won't run until it is filled in on the host.
3. `sudo bash setup-root.sh <project>` on the host (DNS is already covered by
   the shared wildcard). Then fill in any `build_args` placeholders in
   `/etc/pr-preview/<project>.json` (setup leaves an existing file alone).

The reconciler assumes the project has a single `Dockerfile` at the repo root
that builds and runs the whole app. Projects needing sidecars (a database,
etc.) would need `compose`-based deploys — not implemented; previews here use
SQLite in a per-PR volume.

## License

[0BSD](LICENSE): use it for anything, no attribution needed.
