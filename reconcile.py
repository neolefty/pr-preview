#!/usr/bin/env python3
"""PR preview reconciler.

Converges running Docker containers + Caddy site blocks to match the set of
open (non-fork) PRs on a GitHub repo. Designed to run periodically from a
systemd timer as an unprivileged user. See README.md.

Usage: reconcile.py /etc/pr-preview/<project>.json

Stdlib only (Python 3.10+). External commands used: gh, git, docker,
and the configured caddy reload command (sudo systemctl reload caddy).
"""

import fcntl
import html
import http.client
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------- helpers


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat(timespec='seconds')}] {msg}", flush=True)


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    """Run a command, raising on failure, capturing text output."""
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw)


def try_run(cmd: list[str], **kw) -> subprocess.CompletedProcess | None:
    """Like run() but returns None on failure (after logging stderr)."""
    try:
        return run(cmd, **kw)
    except subprocess.CalledProcessError as e:
        log(f"FAILED: {' '.join(cmd)}\n{e.stderr.strip()[-2000:]}")
        return None


# ---------------------------------------------------------------- config


def check_key(path: str | Path, name: str, key: str) -> str:
    """Gate keys go unescaped into URLs, a cookie, a regex and the Caddyfile."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        raise ValueError(f"{path}: {name} may contain only letters, digits, '-' and '_'")
    return key


class Config:
    def __init__(self, path: str):
        raw = json.loads(Path(path).read_text())
        self.index_config: Path = Path(path).with_name("index.json")
        self.project: str = raw["project"]          # e.g. "officer-votes"
        self.repo: str = raw["repo"]                # e.g. "neolefty/officer-votes"
        # False: only list the repo's open PRs on the index page; deploy nothing.
        self.preview: bool = raw.get("preview", True)
        if self.preview:
            self._load_preview_settings(path, raw)
        self.caddy_dir: Path = Path(raw["caddy_dir"])    # e.g. /etc/caddy/preview
        self.state_dir: Path = Path(raw["state_dir"]).expanduser()
        # Private projects' preview keys stay off an unlocked index page.
        self.private: bool | None = raw.get("private")  # None: ask GitHub
        self.env: dict = raw.get("env", {})         # extra container env vars
        # Passed to docker build. They stay in the image history, so nothing secret.
        self.build_args: dict = raw.get("build_args", {})
        for name, value in self.build_args.items():
            if re.fullmatch(r"__\w+__", value):
                # Stop here: a failed build would mark the commit bad and not be retried.
                raise ValueError(f"{path}: fill in build_args.{name} (still {value})")
        self.data_mount: str | None = raw.get("data_mount")  # e.g. /app/data
        self.memory: str = raw.get("memory", "1g")
        self.cpus: str = raw.get("cpus", "1")
        # A preview counts as deployed once this path answers with a 2xx or 3xx status.
        self.health_path: str = raw.get("health_path", "/")
        if not re.fullmatch(r"/[!-~]*", self.health_path):
            raise ValueError(f"{path}: health_path must start with / and have no spaces")
        self.health_timeout: float = raw.get("health_timeout", 60)  # seconds
        if type(self.health_timeout) not in (int, float) or self.health_timeout <= 0:
            raise ValueError(f"{path}: health_timeout must be a positive number")
        self.caddy_reload: list[str] = raw.get(
            "caddy_reload", ["sudo", "-n", "systemctl", "reload", "caddy"]
        )

    def _load_preview_settings(self, path: str, raw: dict) -> None:
        # Hostname per PR; {project} and {pr} are substituted. Keep it to one
        # label left of a shared wildcard so a single DNS record covers every
        # project, e.g. "{project}-pr-{pr}.preview.beechersoftware.com".
        if "host_template" in raw:
            self.host_template: str = raw["host_template"]
            # Both placeholders are required: the Caddy snippet dir and the
            # Caddy instance are shared across projects, so two projects with
            # the same hostname would make every reload fail.
            for placeholder in ("{project}", "{pr}"):
                if placeholder not in self.host_template:
                    raise ValueError(f"host_template must contain {placeholder}")
        elif "domain" in raw:
            # Pre-host_template configs (one domain per project): keep serving
            # their old hostnames rather than crashing every timer run.
            # setup-root.sh migrates the file.
            self.host_template = "pr-{pr}." + raw["domain"]
            log(f"WARNING: {path} uses deprecated 'domain'; re-run setup-root.sh "
                f"to migrate it to 'host_template' (serving {self.host_template})")
        else:
            raise ValueError(f"{path}: missing host_template")
        try:
            self.host_template.format(project=self.project, pr=1)
        except (KeyError, IndexError, ValueError) as e:
            raise ValueError(f"host_template {self.host_template!r} is invalid: {e!r}") from e
        self.port_base: int = raw["port_base"]      # e.g. 4000 -> PR 123 gets 4123
        self.internal_port: int = raw["internal_port"]  # container port, e.g. 8080
        self.preview_key: str = check_key(path, "preview_key", raw["preview_key"])
        # Unlocked, anyone can open the previews. The key is kept for locking them again.
        self.locked: bool = raw.get("locked", True)

    def container(self, pr: int) -> str:
        return f"pp-{self.project}-pr{pr}"

    def volume(self, pr: int) -> str:
        return f"ppdata-{self.project}-pr{pr}"

    def image(self, pr: int, sha: str) -> str:
        return f"pr-preview/{self.project}:pr{pr}-{sha[:12]}"

    def host(self, pr: int) -> str:
        return self.host_template.format(project=self.project, pr=pr)

    def port(self, pr: int) -> int:
        port = self.port_base + pr
        if not (1024 < port < 65536) or pr >= 1000:
            raise ValueError(f"PR {pr} outside supported port range (base {self.port_base})")
        return port

    def caddy_file(self, pr: int) -> Path:
        return self.caddy_dir / f"{self.project}-pr{pr}.caddy"

    def url(self, pr: int) -> str:
        return f"https://{self.host(pr)}/" + (f"?pp={self.preview_key}" if self.locked else "")


# ---------------------------------------------------------------- github


def open_prs(cfg: Config) -> dict[int, dict]:
    """Open PRs as {number: {"sha": ..., "branch": ..., "title": ...}}.

    Fork PRs are left out if the project has previews, so they never get deployed.
    """
    out = run([
        "gh", "pr", "list", "--repo", cfg.repo, "--state", "open", "--limit", "100",
        "--json", "number,title,headRefOid,headRefName,isCrossRepository",
    ]).stdout
    prs = {}
    for pr in json.loads(out):
        if pr["isCrossRepository"] and cfg.preview:
            log(f"PR #{pr['number']}: skipping fork PR (never auto-deployed)")
            continue
        prs[pr["number"]] = {
            "sha": pr["headRefOid"], "branch": pr["headRefName"], "title": pr["title"],
        }
    return prs


def is_private(cfg: Config) -> bool:
    if cfg.private is not None:
        return cfg.private
    res = try_run(["gh", "repo", "view", cfg.repo, "--json", "visibility", "-q", ".visibility"])
    return res is None or res.stdout.strip() != "PUBLIC"  # can't tell: keep the key off the page


COMMENT_MARKER_TMPL = "<!-- pr-preview:{project} -->"


def upsert_comment(cfg: Config, pr: int, body: str) -> None:
    """Create or update the single sticky preview comment on a PR."""
    marker = COMMENT_MARKER_TMPL.format(project=cfg.project)
    body = f"{marker}\n{body}"
    # per_page=100 instead of --paginate: --paginate concatenates JSON arrays,
    # which json.loads can't parse; the sticky comment lands in the first 100.
    res = try_run(["gh", "api", f"repos/{cfg.repo}/issues/{pr}/comments?per_page=100"])
    if res is None:
        return
    existing = next((c for c in json.loads(res.stdout) if marker in c.get("body", "")), None)
    if existing:
        try_run(["gh", "api", "--method", "PATCH",
                 f"repos/{cfg.repo}/issues/comments/{existing['id']}", "-f", f"body={body}"])
    else:
        try_run(["gh", "api", "--method", "POST",
                 f"repos/{cfg.repo}/issues/{pr}/comments", "-f", f"body={body}"])


# ---------------------------------------------------------------- docker


def running_previews(cfg: Config) -> dict[int, dict]:
    """Existing preview containers as {pr: {"sha": ..., "state": ..., "created": ...}}."""
    out = run([
        "docker", "ps", "-a",
        "--filter", f"label=pr-preview.project={cfg.project}",
        "--format", '{{.Label "pr-preview.pr"}}\t{{.Label "pr-preview.sha"}}\t{{.State}}\t{{.CreatedAt}}',
    ]).stdout
    actual = {}
    for line in out.splitlines():
        pr, sha, state, created = line.split("\t")
        actual[int(pr)] = {"sha": sha, "state": state, "created": created}
    return actual


# Git logs in through gh, so private repos work with the login gh already has.
# The empty helper first drops any others configured on the host.
GIT = ["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]


def build_image(cfg: Config, pr: int, sha: str) -> tuple[str, str] | None:
    """Fetch the PR head and build it. Returns (image tag, SHA it was built from) or None."""
    repo_dir = cfg.state_dir / "repo.git"
    if not repo_dir.exists():
        clone = ["clone", "--bare", f"https://github.com/{cfg.repo}.git", str(repo_dir)]
        if try_run(GIT + clone) is None:
            # Not a bad commit, so end the run: returning None would stop retries of this SHA.
            sys.exit("clone failed; will retry on the next run")
    git = GIT + ["-C", str(repo_dir)]
    if try_run(git + ["fetch", "origin", f"pull/{pr}/head"]) is None:
        return None
    fetched = run(git + ["rev-parse", "FETCH_HEAD"]).stdout.strip()
    if fetched != sha:
        log(f"PR #{pr}: head moved during reconcile ({sha[:7]} -> {fetched[:7]}); building newer")
        sha = fetched
    tag = cfg.image(pr, sha)
    archive = subprocess.Popen(git + ["archive", "FETCH_HEAD"], stdout=subprocess.PIPE)
    build_args = [a for k, v in cfg.build_args.items() for a in ("--build-arg", f"{k}={v}")]
    build = subprocess.run(
        ["docker", "build", "-t", tag, *build_args,
         "--label", f"pr-preview.project={cfg.project}", "-"],
        stdin=archive.stdout, capture_output=True, text=True,
    )
    archive.wait()
    if build.returncode != 0:
        log(f"PR #{pr}: docker build failed\n{build.stderr.strip()[-3000:]}")
        return None
    return tag, sha


def start_container(cfg: Config, pr: int, sha: str, tag: str) -> bool:
    subprocess.run(["docker", "rm", "-f", cfg.container(pr)], capture_output=True)
    cmd = [
        "docker", "run", "-d",
        "--name", cfg.container(pr),
        "--restart", "unless-stopped",
        "--memory", cfg.memory, "--cpus", cfg.cpus, "--pids-limit", "512",
        "-p", f"127.0.0.1:{cfg.port(pr)}:{cfg.internal_port}",
        "--label", f"pr-preview.project={cfg.project}",
        "--label", f"pr-preview.pr={pr}",
        "--label", f"pr-preview.sha={sha}",
    ]
    if cfg.data_mount:
        cmd += ["-v", f"{cfg.volume(pr)}:{cfg.data_mount}"]
    for k, v in cfg.env.items():
        cmd += ["-e", f"{k}={v}"]
    cmd += ["-e", f"PREVIEW_COMMIT={sha}"]  # so an app can say which commit it is
    cmd.append(tag)
    return try_run(cmd) is not None


PROBE_TIMEOUT = 10  # seconds for one request
SETTLE = 3          # seconds an app must keep answering without a restart
MAX_RESTARTS = 3    # during one check
MAX_RESTARTS_BETWEEN_RUNS = 2  # Docker spaces out restarts by up to a minute
CRASHING = "the app keeps crashing"
GONE = "the container is gone"


def probe(cfg: Config, pr: int) -> str | None:
    """Request the health path once. Returns None if it answers properly, else why not."""
    conn = http.client.HTTPConnection("127.0.0.1", cfg.port(pr), timeout=PROBE_TIMEOUT)
    try:
        # The name Caddy passes on, for apps that only accept known hosts.
        conn.request("GET", cfg.health_path, headers={"Host": cfg.host(pr)})
        status = conn.getresponse().status
        return None if 200 <= status < 400 else f"HTTP {status}"
    except TimeoutError:
        return "no response"
    except (OSError, http.client.HTTPException):
        return "connection failed"
    finally:
        conn.close()


def inspect_container(cfg: Config, pr: int) -> tuple[str, int]:
    """The container's (state, restart count)."""
    res = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Status}} {{.RestartCount}}", cfg.container(pr)],
        capture_output=True, text=True)
    if res.returncode != 0:
        return "missing", 0
    state, restarts = res.stdout.split()
    return state, int(restarts)


def wait_until_healthy(cfg: Config, pr: int) -> str | None:
    """Poll a started preview. Returns None once it works, or what went wrong.

    The reason goes into a PR comment that may be public, so it never quotes the app.
    """
    deadline = time.monotonic() + cfg.health_timeout
    first_restarts = inspect_container(cfg, pr)[1]
    good_since = good_restarts = None
    while True:
        problem = probe(cfg, pr)
        state, restarts = inspect_container(cfg, pr)
        if state == "missing":
            return GONE
        now = time.monotonic()
        if problem or state != "running":
            good_since = None
        elif good_since is None or restarts != good_restarts:
            good_since, good_restarts = now, restarts
        elif now - good_since >= SETTLE:
            return None
        if restarts - first_restarts >= MAX_RESTARTS:
            return CRASHING
        # An app that has just begun to answer may finish settling.
        if now >= deadline and good_since is None:
            if state == "restarting" or restarts > first_restarts:
                return CRASHING
            if state != "running":
                return f"the container is {state}"
            return (f"the app did not answer properly at `{cfg.health_path}` "
                    f"within {cfg.health_timeout:g} s ({problem})")
        time.sleep(1)


def stop_container(cfg: Config, pr: int) -> None:
    """Stop a failed preview, which also ends its restarts, but keep it for its logs."""
    try_run(["docker", "stop", "-t", "2", cfg.container(pr)])


def remove_preview(cfg: Config, pr: int) -> None:
    subprocess.run(["docker", "rm", "-f", cfg.container(pr)], capture_output=True)
    subprocess.run(["docker", "volume", "rm", cfg.volume(pr)], capture_output=True)
    cfg.caddy_file(pr).unlink(missing_ok=True)


# ---------------------------------------------------------------- caddy

# The redirect names the host because a bare path like //other.example would leave the site.
CADDY_TMPL = """\
# managed by pr-preview reconciler -- do not edit (regenerated each deploy)
{host} {{
\t@withkey query pp={key}
\thandle @withkey {{
\t\theader +Set-Cookie "pp={key}; Path=/; Max-Age=2592000; Secure; SameSite=Lax{cookie_attrs}"
\t\tredir * https://{host}{{path}}
\t}}
\t@unlocked header_regexp Cookie `(^|; )pp={key}(;|$)`
\thandle @unlocked {{
{body}
\t}}
\thandle {{
\t\trespond "{hint}" 401
\t}}
}}
"""

OPEN_TMPL = """\
# managed by pr-preview reconciler -- do not edit (regenerated each deploy)
{host} {{
{body}
}}
"""


# Any config reload makes Caddy close every proxied WebSocket, on all sites, after this
# delay (default: at once). Long, so that deploying one PR doesn't cut off the others.
STREAM_CLOSE_DELAY = "24h"


def write_caddy_block(cfg: Config, pr: int) -> bool:
    """Write the per-PR Caddy site block. Returns True if the file changed."""
    indent = "\t\t" if cfg.locked else "\t"
    proxy = (f"{indent}reverse_proxy localhost:{cfg.port(pr)} {{\n"
             f"{indent}\tstream_close_delay {STREAM_CLOSE_DELAY}\n{indent}}}")
    if cfg.locked:
        # The gate cookie is deliberately not HttpOnly: the app reads it so links it
        # hands out (e.g. an invite link) can carry ?pp=<key> and open on other devices.
        content = CADDY_TMPL.format(
            host=cfg.host(pr), key=cfg.preview_key, cookie_attrs="",
            body=proxy,
            hint="PR preview gate: open the preview link from the pull request comment "
                 "(it carries ?pp=<key>).",
        )
    else:
        # Without the gate, crawlers can get in; keep previews out of search results.
        content = OPEN_TMPL.format(
            host=cfg.host(pr), body=f"\theader X-Robots-Tag noindex\n{proxy}")
    return write_if_changed(cfg.caddy_file(pr), content)


def write_if_changed(path: Path, content: str) -> bool:
    if path.exists() and path.read_text() == content:
        return False
    path.write_text(content)
    return True


# ---------------------------------------------------------------- index page

# One static page lists every project's previews. Each project's run saves its
# own status file, then renders the page from all of them. No index.json next to
# the project config means no index page.


class IndexConfig:
    def __init__(self, path: Path):
        raw = json.loads(path.read_text())
        self.host: str = raw["host"]    # e.g. "index.preview.beechersoftware.com"
        if not re.fullmatch(r"[A-Za-z0-9.-]+", self.host):
            raise ValueError(f"{path}: invalid host {self.host!r}")
        self.key: str = check_key(path, "index_key", raw["index_key"])
        # Unlocked, anyone can open the page. The key is kept for locking it again.
        self.locked: bool = raw.get("locked", False)
        self.dir: Path = Path(raw["dir"])   # holds status/ and www/


def write_atomic(path: Path, content: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content)
    os.replace(tmp, path)


def project_status(cfg: Config, prs: dict[int, dict], failed: dict[str, str]) -> dict:
    """What the index page needs to know about one project."""
    containers = running_previews(cfg) if cfg.preview else {}
    previews = []
    for pr, info in sorted(prs.items(), reverse=True):
        container = containers.get(pr)
        running = bool(container) and container["state"] == "running"
        if not cfg.preview:
            status = None
        elif failed.get(str(pr)) == info["sha"]:
            status = "deploy failed"
            # "created" means docker run failed, so the app never ran.
            if (container and container["sha"] == info["sha"]
                    and container["state"] != "created"):
                status = "app failed to start"
                running = False  # even if stopping it didn't work
        elif running:
            status = "running"
        else:
            status = container["state"] if container else "not deployed"
        previews.append({
            "pr": pr, "title": info["title"], "branch": info["branch"],
            "sha": info["sha"], "status": status,
            # A failed build leaves the previous version up, so link to it.
            "url": cfg.url(pr) if running else None,
            "live_sha": container["sha"] if running else None,
            # Docker prints "2026-12-27 13:43:02 -0500 EST"; drop the zone name.
            "deployed": datetime.strptime(
                " ".join(container["created"].split()[:3]), "%Y-%m-%d %H:%M:%S %z"
            ).isoformat() if running else None,
        })
    return {
        "project": cfg.project, "repo": cfg.repo, "private": is_private(cfg),
        "previews": previews,
        "checked": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


INDEX_TMPL = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="60">
<meta name="robots" content="noindex">
<title>PR previews</title>
<style>
:root { color-scheme: light dark; --dim: light-dark(#5c6470, #a0a8b4);
  --line: light-dark(#d9dde3, #363c45); --link: light-dark(#0b57d0, #8ab4f8);
  --good: light-dark(#17703a, #6fcf8e); --bad: light-dark(#b3261e, #ff9a91); }
body { font: 16px/1.5 system-ui, sans-serif; max-width: 46rem; margin: 0 auto;
  padding: 1.5rem 1rem 3rem; background: light-dark(#fff, #16191d);
  color: light-dark(#1c2026, #e6e9ed); }
h1 { font-size: 1.5rem; margin: 0; }
section { margin-top: 2rem; }
header { display: flex; flex-wrap: wrap; gap: 0 1rem; align-items: baseline;
  justify-content: space-between; border-bottom: 1px solid var(--line); }
h2 { font-size: 1.15rem; margin: 0; }
a { color: var(--link); }
ul { list-style: none; margin: 0; padding: 0; }
li { display: flex; flex-wrap: wrap; gap: .25rem 1rem; align-items: center;
  justify-content: space-between; padding: .75rem 0; border-bottom: 1px solid var(--line); }
li > div { flex: 1 1 18rem; min-width: 0; overflow-wrap: anywhere; }
.meta, .empty { color: var(--dim); font-size: .875rem; }
.empty { margin: .75rem 0; }
.good { color: var(--good); }
.bad, .stale { color: var(--bad); font-weight: 600; }
.open { padding: .5rem .9rem; border: 1px solid var(--link); border-radius: .4rem;
  text-decoration: none; }
</style>
</head>
<body>
<h1>PR previews</h1>
{sections}
<script>
// Ages are worked out here so they stay right even if the timers stop.
for (const el of document.querySelectorAll("time")) {
  const min = Math.floor((Date.now() - new Date(el.dateTime)) / 60000);
  el.title = new Date(el.dateTime).toLocaleString();
  el.textContent = min < 1 ? "just now" : min < 60 ? min + " min ago"
    : min < 2880 ? Math.floor(min / 60) + " h ago" : Math.floor(min / 1440) + " days ago";
  if (el.classList.contains("checked") && min >= 15) el.parentElement.classList.add("stale");
}
</script>
</body>
</html>
"""


def time_tag(iso: str, cls: str = "") -> str:
    when = datetime.fromisoformat(iso).astimezone(timezone.utc)
    return f'<time class="{cls}" datetime="{iso}">{when:%Y-%m-%d %H:%M} UTC</time>'


def render_index(statuses: list[dict], locked: bool) -> str:
    esc = html.escape  # titles and branch names are free text from GitHub
    sections = []
    for st in sorted(statuses, key=lambda st: st["project"]):
        repo_url = f"https://github.com/{esc(st['repo'])}"
        show_key = locked or st.get("private", True) is False
        items = []
        for p in st["previews"]:
            # Without its key, a locked preview's link only leads to a locked page.
            openable = p["url"] and (show_key or "?" not in p["url"])
            details = [esc(p["branch"]), f'<code>{esc(p["sha"][:7])}</code>']
            if p["status"]:  # None: the project has no previews
                details.insert(0, f'<span class="{"good" if p["status"] == "running" else "bad"}">'
                                  f'{esc(p["status"])}</span>')
            if p["url"]:
                if p["live_sha"] != p["sha"]:
                    details.append(f'still serving <code>{esc(p["live_sha"][:7])}</code>')
                details.append(f'deployed {time_tag(p["deployed"])}')
                if not openable:
                    details.append("preview link is in the PR comment")
            link = (f'<a class="open" rel="noreferrer" href="{esc(p["url"])}" '
                    f'aria-label="Open preview of PR {p["pr"]}">Open preview</a>'
                    if openable else "")
            items.append(
                f'<li><div><a href="{repo_url}/pull/{p["pr"]}">#{p["pr"]} {esc(p["title"])}</a>'
                f'<br><span class="meta">{" · ".join(details)}</span></div>{link}</li>')
        body = f"<ul>{''.join(items)}</ul>" if items else '<p class="empty">No open PRs</p>'
        sections.append(
            f'<section><header><h2><a href="{repo_url}">{esc(st["project"])}</a></h2>'
            f'<span class="meta">checked {time_tag(st["checked"], "checked")}</span></header>'
            f"{body}</section>")
    return INDEX_TMPL.replace("{sections}", "\n".join(sections))


def publish_index(cfg: Config, prs: dict[int, dict], failed: dict[str, str]) -> None:
    """Save this project's status and re-render the page listing all projects."""
    if not cfg.index_config.exists():
        return
    index = IndexConfig(cfg.index_config)
    status_dir, www = index.dir / "status", index.dir / "www"
    status_dir.mkdir(exist_ok=True)
    www.mkdir(exist_ok=True)
    # Projects reconcile independently; the lock keeps an older render from
    # replacing a newer one.
    with open(index.dir / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        write_atomic(status_dir / f"{cfg.project}.json",
                     json.dumps(project_status(cfg, prs, failed), indent=2))
        statuses = [json.loads(f.read_text()) for f in status_dir.glob("*.json")]
        page = render_index(statuses, index.locked)
        # A page holding private keys must never be up without the lock, so
        # lock before writing it, and unlock only after replacing it.
        if index.locked:
            update_index_site(cfg, index)
            write_atomic(www / "index.html", page)
        else:
            write_atomic(www / "index.html", page)
            update_index_site(cfg, index)


def update_index_site(cfg: Config, index: IndexConfig) -> None:
    """Write the index page's Caddy block and reload if it changed; raise if that fails."""
    body = f"\t\theader Cache-Control no-cache\n\t\troot * {index.dir / 'www'}\n\t\tfile_server"
    if index.locked:
        block = CADDY_TMPL.format(
            host=index.host, key=index.key, cookie_attrs="; HttpOnly", body=body,
            hint="PR preview index: open the link that carries ?pp=<key>.",
        )
    else:
        block = OPEN_TMPL.format(host=index.host, body=body.replace("\t\t", "\t"))
    path = cfg.caddy_dir / "00-index.caddy"
    if write_if_changed(path, block):
        if try_run(cfg.caddy_reload) is None:
            path.unlink()  # so the next run tries again
            raise RuntimeError("caddy reload failed")
        log(f"index page live at {index.host} ({'locked' if index.locked else 'open to anyone'})")


# ---------------------------------------------------------------- reconcile


def reconcile(cfg: Config) -> None:
    state_file = cfg.state_dir / "state.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    # Each maps a PR to a SHA. A container in neither (the last run was cut short, or the
    # file predates health checks) is checked again, never assumed to work.
    failed: dict[str, str] = state.setdefault("failed", {})
    healthy: dict[str, str] = state.setdefault("healthy", {})
    # Each preview's restart count when last seen, to notice apps that answer between crashes.
    restarts: dict[str, int] = state.setdefault("restarts", {})

    def save_state() -> None:
        write_atomic(state_file, json.dumps(state, indent=2))

    def record_failure(pr: int, sha: str, what: str, logs: str) -> None:
        log(f"PR #{pr}: preview {what}")
        upsert_comment(cfg, pr, f"**Preview {what}** for `{sha[:7]}`. "
                                f"Logs: `{logs}` on the preview host. A new push will retry.")
        healthy.pop(str(pr), None)
        failed[str(pr)] = sha
        save_state()

    prs = open_prs(cfg)
    desired = prs if cfg.preview else {}  # turning previews off tears down any still up
    actual = running_previews(cfg)
    caddy_changed = False

    for pr in sorted(set(actual) - set(desired)):
        log(f"PR #{pr}: {'closed' if cfg.preview else 'previews are off'}; tearing down")
        remove_preview(cfg, pr)
        failed.pop(str(pr), None)
        healthy.pop(str(pr), None)
        restarts.pop(str(pr), None)
        caddy_changed = True

    to_check: list[int] = []
    for pr, info in sorted(desired.items()):
        sha = info["sha"]
        if failed.get(str(pr)) == sha:
            continue  # this exact sha already failed; wait for a new push
        current = actual.get(pr)
        if current and current["sha"] == sha:
            seen, count = inspect_container(cfg, pr)
            if seen == "missing":
                continue  # just removed, or Docker is unwell; the next run will tell
            if count - restarts.get(str(pr), count) >= MAX_RESTARTS_BETWEEN_RUNS:
                stop_container(cfg, pr)
                record_failure(pr, sha, f"is down: {CRASHING}", f"docker logs {cfg.container(pr)}")
                continue
            restarts[str(pr)] = count
            if current["state"] == "running" and healthy.get(str(pr)) == sha:
                caddy_changed |= write_caddy_block(cfg, pr)  # heal a missing/stale block
                continue
            if current["state"] in ("running", "restarting"):
                caddy_changed |= write_caddy_block(cfg, pr)
                to_check.append(pr)
                continue

        log(f"PR #{pr} ({info['branch']}): deploying {sha[:7]}")
        built = build_image(cfg, pr, sha)
        if not built:
            record_failure(pr, sha, "build failed", f"journalctl -u pr-preview@{cfg.project}")
            continue
        tag, sha = built
        info["sha"] = sha  # newer than the PR list if a push came in since
        # Forget earlier results first, in case this run dies before the check.
        failed.pop(str(pr), None)
        healthy.pop(str(pr), None)
        restarts.pop(str(pr), None)
        save_state()
        if not start_container(cfg, pr, sha, tag):
            record_failure(pr, sha, "container failed to start (e.g. host port "
                           f"{cfg.port(pr)} already in use)",
                           f"journalctl -u pr-preview@{cfg.project}")
            continue
        caddy_changed |= write_caddy_block(cfg, pr)
        to_check.append(pr)

    if caddy_changed:
        if try_run(cfg.caddy_reload) is None:
            log("WARNING: caddy reload failed; site blocks on disk are ahead of running config")
        else:
            log("caddy reloaded")

    # Checked together after all the builds, so slow apps cost one timeout between them.
    with ThreadPoolExecutor(max_workers=max(1, len(to_check))) as pool:
        checks = {pool.submit(wait_until_healthy, cfg, pr): pr for pr in to_check}
        for check in as_completed(checks):
            pr = checks[check]
            sha = desired[pr]["sha"]
            problem = check.result()
            if problem == GONE:  # removed by someone; not the app's fault
                log(f"PR #{pr}: {GONE}; will deploy again on the next run")
                continue
            if problem:
                stop_container(cfg, pr)
                record_failure(pr, sha, f"is down: {problem}", f"docker logs {cfg.container(pr)}")
                continue
            upsert_comment(
                cfg, pr,
                f"**Preview:** {cfg.url(pr)}\n\n"
                f"Deployed `{sha[:7]}`, answering at {datetime.now(timezone.utc):%Y-%m-%d %H:%M} "
                f"UTC. Updates automatically on push (within ~3 min); data persists across "
                f"pushes; removed when the PR closes.",
            )
            healthy[str(pr)] = sha
            restarts.setdefault(str(pr), inspect_container(cfg, pr)[1])
            save_state()
            log(f"PR #{pr}: live at {cfg.host(pr)}")

    # Prune preview images no longer used by any container (old SHAs, closed PRs).
    subprocess.run(
        ["docker", "image", "prune", "-af",
         "--filter", f"label=pr-preview.project={cfg.project}"],
        capture_output=True,
    )
    save_state()

    try:
        publish_index(cfg, prs, failed)
    except Exception as e:  # the page is a convenience; never fail a deploy over it
        log(f"WARNING: index page not updated: {e!r}")


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    cfg = Config(sys.argv[1])
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    lock = open(cfg.state_dir / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another reconcile is still running; skipping")
        return 0
    reconcile(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
