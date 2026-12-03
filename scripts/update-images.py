#!/usr/bin/env python3
"""
Weekly image refresh for the Linux host: pull newer images, rebuild the two local ones on
fresh base layers, and recreate only the containers whose image actually changed.

Why it exists: nothing else updates the containers. The `:latest` and major-version tags
in compose.yaml only move when someone pulls, and the dashboard image -- which carries
7-Zip (it unpacks archives downloaded from the internet) and rclone -- freezes both at
whatever Debian and rclone shipped on the day it was built.

What it deliberately does NOT do:
  - touch a service in UPDATE_SKIP (.env, comma-separated; default "jellyfin"). Jellyfin
    is pinned to an exact version in compose.yaml and is bumped by hand with a database
    backup (README "Bumping the Jellyfin version"); it is skipped here as well so a
    change to that pin is never applied as a side effect of this job.
  - start anything that is not already running, or apply compose changes to a service
    whose image did not change (`up -d` is only ever given the changed services).
  - recreate Caddy while someone is watching (every stream runs through it), or the
    dashboard while it is unpacking an archive or running a sync. Those wait a week.
  - `git pull`. Code and compose changes stay a deliberate act.

Runs ON THE HOST, not in the dashboard container (it drives Docker), so it is stdlib
only and reads .env itself -- same shape as scripts/matey.py. Linux targets only.

    sudo python3 scripts/update-images.py            # do it
    sudo python3 scripts/update-images.py --dry-run  # pull and build, recreate nothing

Scheduled from /etc/cron.d/acquisitions (see scripts/pc-migrate.sh). One ntfy push when
something was updated, deferred or failed; nothing when there was nothing to do. The
replaced images are kept for PRUNE_AFTER so a bad update can be rolled back by image ID,
which the log (${CONFIG_ROOT}/update-images.log) records for every recreate.
"""
import argparse
import json
import logging
import logging.handlers
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

REPO = Path(__file__).resolve().parent.parent
PRUNE_AFTER = "336h"          # 14 days
SETTLE_SECONDS = 45           # how long a recreated container gets before it is judged
BUSY_MARKERS = ("7z", "rclone")   # processes that mean "the dashboard is mid-job"

log = logging.getLogger("update-images")


def read_env(path):
    env = {}
    try:
        for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env


def run(cmd, timeout=3600, check=False):
    """(returncode, combined output). Never raises on a non-zero exit unless check."""
    p = subprocess.run(cmd, cwd=str(REPO), capture_output=True, text=True, timeout=timeout)
    out = (p.stdout + p.stderr).strip()
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[:4])}... failed ({p.returncode}): {out[-400:]}")
    return p.returncode, out


def running_services():
    """{service: container name} for this compose project's running containers."""
    _rc, out = run(["docker", "compose", "ps", "--format", "json"], check=True)
    rows = []
    for line in out.splitlines():      # one JSON object per line (or one array, older Compose)
        line = line.strip()
        if line.startswith("["):
            rows += json.loads(line)
        elif line.startswith("{"):
            rows.append(json.loads(line))
    return {r["Service"]: r["Name"] for r in rows if r.get("State") == "running"}


def buildable_services():
    _rc, out = run(["docker", "compose", "config", "--format", "json"], check=True)
    return {name for name, svc in json.loads(out).get("services", {}).items() if svc.get("build")}


def inspect(fmt, target, kind="container"):
    cmd = ["docker", "inspect", "-f", fmt, target] if kind == "container" else \
          ["docker", "image", "inspect", "-f", fmt, target]
    rc, out = run(cmd, timeout=60)
    return out.strip() if rc == 0 else ""


def stale(container):
    """(image ref, running image id, newest local id for that ref) when they differ."""
    ref = inspect("{{.Config.Image}}", container)
    cur = inspect("{{.Image}}", container)
    new = inspect("{{.Id}}", ref, kind="image")
    return (ref, cur, new) if ref and cur and new and cur != new else None


def someone_watching(env):
    """True / False, or None when Jellyfin could not be asked (treated as 'maybe')."""
    key = env.get("JELLYFIN_API_KEY", "")
    if not key:
        return None
    req = urllib.request.Request("http://localhost:8096/Sessions?ActiveWithinSeconds=300",
                                 headers={"Authorization": f'MediaBrowser Token="{key}"'})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return any(s.get("NowPlayingItem") for s in json.load(r))
    except (OSError, ValueError):
        return None


def dashboard_busy(container):
    # Default `docker top` columns: UID PID PPID C STIME TTY TIME CMD (a custom -o list
    # without the PID column is refused by the daemon).
    rc, out = run(["docker", "top", container], timeout=60)
    if rc != 0:
        return True    # cannot tell: leave it alone
    for line in out.splitlines()[1:]:
        cols = line.split(None, 7)
        if len(cols) == 8 and any(m in cols[7] for m in BUSY_MARKERS):   # rclone, 7z, or rclone-sync.py itself
            return True
    return False


def notify(env, title, message):
    topic = env.get("NTFY_TOPIC", "")
    if not topic:
        return
    # .env names the server as the containers see it (http://ntfy:8086); from the host
    # that service is the published port on localhost.
    u = urlsplit(env.get("NTFY_SERVER", "https://ntfy.sh"))
    if u.hostname == "ntfy":
        u = u._replace(netloc=f"localhost:{u.port or 80}")
    headers = {"Content-Type": "application/json"}
    if env.get("NTFY_TOKEN"):
        headers["Authorization"] = "Bearer " + env["NTFY_TOKEN"]
    body = json.dumps({"topic": topic, "title": title[:200], "message": message[:1500]}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(urlunsplit(u), data=body, headers=headers), timeout=10).close()
    except (OSError, urllib.error.URLError) as e:
        log.warning(f"ntfy push failed: {e}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="pull and build, but recreate nothing")
    args = ap.parse_args()

    env = read_env(REPO / ".env")
    if "compose.nas.yml" not in env.get("COMPOSE_FILE", ""):
        sys.exit("update-images.py is for the Linux targets (COMPOSE_FILE with compose.nas.yml); not run here.")
    handler = logging.handlers.RotatingFileHandler(
        str(Path(env.get("CONFIG_ROOT", "/tmp")) / "update-images.log"), maxBytes=500_000, backupCount=2)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler, logging.StreamHandler(sys.stdout)])

    skip = {s.strip() for s in env.get("UPDATE_SKIP", "jellyfin").split(",") if s.strip()}
    services = running_services()
    targets = sorted(s for s in services if s not in skip)
    built = sorted(buildable_services() & set(targets))
    pulled = sorted(set(targets) - set(built))
    log.info(f"services: pull {pulled}; rebuild {built}; skipped {sorted(skip & set(services))}")

    problems = []
    rc, out = run(["docker", "compose", "pull", "--quiet", "--ignore-buildable"] + pulled)
    if rc != 0:
        problems.append("pull failed: " + out.splitlines()[-1][:200] if out else "pull failed")
        log.error(f"pull failed: {out[-800:]}")
    if built:
        rc, out = run(["docker", "compose", "build", "--pull", "--quiet"] + built)
        if rc != 0:
            problems.append("rebuild failed: " + (out.splitlines()[-1][:200] if out else ""))
            log.error(f"build failed: {out[-800:]}")

    changed = {s: st for s in targets for st in [stale(services[s])] if st}
    deferred = {}
    if "caddy" in changed:
        watching = someone_watching(env)
        if watching is not False:
            deferred["caddy"] = "someone is watching" if watching else "could not ask Jellyfin who is watching"
    if "dashboard" in changed and dashboard_busy(services["dashboard"]):
        deferred["dashboard"] = "it is unpacking or syncing"
    todo = [s for s in changed if s not in deferred]
    for s, why in deferred.items():
        log.info(f"deferred {s}: {why}")

    updated, failed = [], []
    if args.dry_run:
        log.info(f"dry run: would recreate {todo or 'nothing'}; deferred {deferred or 'nothing'}")
        return
    for s in todo:
        ref, cur, new = changed[s]
        log.info(f"recreating {s}: {ref} {cur[7:19]} -> {new[7:19]}")
        rc, out = run(["docker", "compose", "up", "-d", "--no-deps", "--no-build", s], timeout=900)
        if rc != 0:
            failed.append(s)
            log.error(f"recreate {s} failed: {out[-600:]}")
    if todo:
        time.sleep(SETTLE_SECONDS)
        now_running = running_services()
        for s in todo:
            if s in failed:
                continue
            name = now_running.get(s)
            if name and inspect("{{.State.Status}} {{.State.Restarting}}", name) == "running false":
                updated.append(s)
            else:
                failed.append(s)
                log.error(f"{s} is not running after the update (previous image id {changed[s][1]})")
    run(["docker", "image", "prune", "-f", "--filter", f"until={PRUNE_AFTER}"], timeout=600)

    log.info(f"done: updated {updated or 'nothing'}; deferred {sorted(deferred) or 'nothing'}; "
             f"failed {failed or 'nothing'}; problems {problems or 'none'}")
    if updated or deferred or failed or problems:
        lines = []
        if updated:
            lines.append("Updated: " + ", ".join(updated))
        if deferred:
            lines.append("Waiting until next run: " + ", ".join(f"{s} ({why})" for s, why in deferred.items()))
        if failed:
            lines.append("NOT RUNNING after update: " + ", ".join(failed))
        lines += problems
        notify(env, "Image update failed" if failed or problems else "Images updated", "\n".join(lines))
    if failed or problems:
        sys.exit(1)


if __name__ == "__main__":
    main()
