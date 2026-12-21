#!/usr/bin/env python3
"""
Nightly backup of the stack's app data to the NAS: one dated .tar.gz holding every app's
config and database, so losing the PC's SSD costs a restore, not users, watch history,
requests and every *arr setting.

What goes in (paths inside the archive):
  appdata/...           ${CONFIG_ROOT}, minus what regenerates by itself (EXCLUDE below:
                        Jellyfin's 13 GB of downloaded artwork, RomM's cover cache, logs,
                        transcodes, caches, old hand-made jellyfin.db copies).
                        Every SQLite database is taken with SQLite's online-backup API, not
                        copied: a consistent snapshot while the app keeps running, nothing
                        is stopped. Each snapshot gets `pragma quick_check`.
  dbs/romm-db.sql       mariadb-dump of RomM's database (a named volume, not in appdata)
  dbs/ggrequestz-db.sql pg_dump of GG Requestz's database (same)
  volumes/caddy_data.tar  Caddy's certificates (re-issuing all of them at once risks
                        Let's Encrypt's duplicate-certificate rate limit)
  repo/.env             the stack's secrets and settings -- without it nothing restores
  host/...              /etc/cron.d/acquisitions and the other hand-made host files

Runs ON THE HOST as root (it reads every app's files and drives `docker exec`), stdlib
only, same shape as update-images.py. Destination is BACKUP_DEST (.env), default
${MEDIA_ROOT}/backups/appdata, i.e. on the NAS. The folder is made root-only (0700): the
archives hold API keys and password hashes.

    sudo python3 scripts/appdata-backup.py              # back up now
    sudo python3 scripts/appdata-backup.py --list       # what would go in, with sizes

Keeps the last KEEP_DAILY archives plus one per week for KEEP_WEEKS weeks. Writes to a
.partial name and renames only once the archive re-reads cleanly. One ntfy push on failure
or warnings; silent when all is well. Log: ${CONFIG_ROOT}/appdata-backup.log.
Restore: README "Backing up app data".
"""
import argparse
import datetime as dt
import fnmatch
import io
import json
import logging
import logging.handlers
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

REPO = Path(__file__).resolve().parent.parent
KEEP_DAILY = 7
KEEP_WEEKS = 5
SQLITE_MAGIC = b"SQLite format 3\x00"

# fnmatch patterns against the path relative to CONFIG_ROOT (forward slashes). A matching
# directory is not descended into.
EXCLUDE = [
    "jellyfin/cache", "jellyfin/log", "jellyfin/data/transcodes",
    "jellyfin/data/metadata",            # downloaded artwork, ~13 GB, re-fetched by a refresh
    "jellyfin/data/metadataPeople*",     # stray folders from the Windows migration
    "jellyfin/data/data.bak-*", "jellyfin/data/data/jellyfin.db.bak-*",
    "jellyfin/data/data/jellyfin.db.working",
    "romm/resources",                    # cover/screenshot cache, ~6 GB, re-fetched by a scan
    "audiobookshelf/metadata/cache", "audiobookshelf/metadata/backups",
    "audiobookshelf/metadata/logs", "audiobookshelf/metadata/streams",
    "owncast/hls", "owncast/tmp",        # live-stream segments, rewritten every broadcast
    "*/MediaCover", "*/logs", "*/log", "*/logs.db", "*/logs.db-*",
    "*.log", "*.log.[0-9]*", "*.txt.[0-9]*",
    "*-wal", "*-shm", "*-journal",       # folded into each database's snapshot
    "*.partial",
]
HOST_FILES = ["/etc/cron.d/acquisitions", "/etc/kmscon/kmscon.conf",
              "/etc/systemd/system/matey-screen.service", "/etc/fstab",
              "/etc/apt/apt.conf.d/51unattended-upgrades-nvidia"]

log = logging.getLogger("appdata-backup")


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


def notify(env, title, message):
    topic = env.get("NTFY_TOPIC", "")
    if not topic:
        return
    u = urlsplit(env.get("NTFY_SERVER", "https://ntfy.sh"))
    if u.hostname == "ntfy":         # the containers' name for it; from the host it's localhost
        u = u._replace(netloc=f"localhost:{u.port or 80}")
    headers = {"Content-Type": "application/json"}
    if env.get("NTFY_TOKEN"):
        headers["Authorization"] = "Bearer " + env["NTFY_TOKEN"]
    body = json.dumps({"topic": topic, "title": title[:200], "message": message[:1500]}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(urlunsplit(u), data=body, headers=headers),
                               timeout=10).close()
    except (OSError, urllib.error.URLError) as e:
        log.warning(f"ntfy push failed: {e}")


def excluded(rel):
    return any(fnmatch.fnmatch(rel, p) for p in EXCLUDE)


def walk(root):
    """Yield (path, rel) for every file to back up, pruning excluded directories."""
    for d, dirs, files in os.walk(root):
        reld = os.path.relpath(d, root).replace(os.sep, "/")
        reld = "" if reld == "." else reld + "/"
        dirs[:] = sorted(x for x in dirs if not excluded(reld + x))
        for f in sorted(files):
            rel = reld + f
            p = os.path.join(d, f)
            if not excluded(rel) and os.path.isfile(p) and not os.path.islink(p):
                yield p, rel


def is_sqlite(path):
    try:
        with open(path, "rb") as f:
            return f.read(16) == SQLITE_MAGIC
    except OSError:
        return False


def snapshot_sqlite(src, dst):
    """Consistent copy of a live database via the online-backup API; returns quick_check."""
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=60)
    d = sqlite3.connect(dst)
    try:
        s.backup(d)
        return d.execute("pragma quick_check").fetchone()[0]
    finally:
        d.close()
        s.close()


def add_bytes(tar, name, data):
    ti = tarfile.TarInfo(name)
    ti.size, ti.mtime, ti.mode = len(data), int(time.time()), 0o600
    tar.addfile(ti, io.BytesIO(data))


def container_running(name):
    p = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", name],
                       capture_output=True, text=True)
    return p.returncode == 0 and p.stdout.strip() == "true"


def docker_out(args, timeout=1800):
    p = subprocess.run(["docker", "exec"] + args, capture_output=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode(errors="replace").strip()[-300:])
    return p.stdout


DUMPS = [  # (container, archive name, docker exec args)
    ("romm-db", "dbs/romm-db.sql",
     ["romm-db", "sh", "-c", 'mariadb-dump -uroot -p"$MARIADB_ROOT_PASSWORD" '
      "--all-databases --single-transaction --routines --events"]),
    ("ggrequestz-db", "dbs/ggrequestz-db.sql",
     ["ggrequestz-db", "sh", "-c", 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"']),
    ("caddy", "volumes/caddy_data.tar", ["caddy", "tar", "-C", "/data", "-cf", "-", "."]),
]


def prune(dest):
    """Keep the newest KEEP_DAILY archives, plus the newest one of each of the last
    KEEP_WEEKS ISO weeks."""
    arcs = sorted(dest.glob("appdata-*.tar.gz"), reverse=True)
    keep = set(arcs[:KEEP_DAILY])
    weeks = {}
    for a in arcs:
        try:
            day = dt.date.fromisoformat(a.name[len("appdata-"):len("appdata-") + 10])
        except ValueError:
            keep.add(a)                     # not ours to judge
            continue
        weeks.setdefault(day.isocalendar()[:2], a)
    keep.update(sorted(weeks.values(), reverse=True)[:KEEP_WEEKS])
    for a in arcs:
        if a not in keep:
            log.info(f"pruned {a.name}")
            a.unlink()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--list", action="store_true", help="print what would be backed up, then stop")
    args = ap.parse_args()

    env = read_env(REPO / ".env")
    root = Path(env.get("CONFIG_ROOT", "/volume1/docker/appdata"))
    dest = Path(env.get("BACKUP_DEST") or Path(env.get("MEDIA_ROOT", "/volume1/media")) / "backups" / "appdata")

    if args.list:
        total = 0
        sizes = {}
        for p, rel in walk(root):
            n = os.path.getsize(p)
            total += n
            top = rel.split("/")[0] if "/" in rel else "(top level)"
            sizes[top] = sizes.get(top, 0) + n
        for k, v in sorted(sizes.items(), key=lambda kv: kv[1]):
            print(f"{v / 1e6:10.1f} MB  {k}")
        print(f"{total / 1e9:10.2f} GB  total before compression")
        return 0

    h = logging.handlers.RotatingFileHandler(root / "appdata-backup.log", maxBytes=1_000_000, backupCount=2)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(h)
    log.addHandler(logging.StreamHandler(sys.stdout))
    log.setLevel(logging.INFO)

    warnings = []
    started = time.time()
    try:
        # If the NFS mount is down, the destination path still exists as an empty folder
        # on the PC's root disk -- a "backup" there dies with the disk it protects.
        anc = dest
        while not anc.exists():
            anc = anc.parent
        if anc.stat().st_dev == Path("/").stat().st_dev or anc.stat().st_dev == root.stat().st_dev:
            raise RuntimeError(f"{dest} is on the same disk as / or the app data (NAS share not mounted?)")
        dest.mkdir(parents=True, exist_ok=True)
        os.chmod(dest, 0o700)
        name = f"appdata-{dt.datetime.now().strftime('%Y-%m-%d_%H%M')}.tar.gz"
        partial = dest / (name + ".partial")
        files = dbs = 0
        with tempfile.TemporaryDirectory(dir="/var/tmp", prefix="appdata-backup-") as tmp, \
                tarfile.open(partial, "w:gz", compresslevel=6) as tar:
            for p, rel in walk(root):
                arc = "appdata/" + rel
                if is_sqlite(p):
                    snap = os.path.join(tmp, "snap.db")
                    try:
                        check = snapshot_sqlite(p, snap)
                        if check != "ok":
                            warnings.append(f"{rel}: quick_check says {check[:80]}")
                        tar.add(snap, arcname=arc)
                        dbs += 1
                    except sqlite3.Error as e:
                        warnings.append(f"{rel}: snapshot failed ({e}); copied the file as-is")
                        tar.add(p, arcname=arc)
                    finally:
                        if os.path.exists(snap):
                            os.remove(snap)
                else:
                    try:
                        tar.add(p, arcname=arc)
                    except OSError as e:       # a file removed mid-walk (rotating logs, temp files)
                        warnings.append(f"{rel}: {e.strerror}")
                        continue
                files += 1
            for container, arc, cmd in DUMPS:
                if not container_running(container):
                    warnings.append(f"{container} not running, {arc} skipped")
                    continue
                try:
                    add_bytes(tar, arc, docker_out(cmd))
                except (RuntimeError, subprocess.TimeoutExpired) as e:
                    warnings.append(f"{arc}: {e}")
            add_bytes(tar, "repo/.env", (REPO / ".env").read_bytes())
            for f in HOST_FILES:
                if os.path.exists(f):
                    tar.add(f, arcname="host" + f)
        # Re-read the whole archive before it replaces anything: a truncated or corrupt
        # gzip fails here, not on the day it's needed.
        with tarfile.open(partial, "r:gz") as tar:
            members = sum(1 for _ in tar)
        partial.rename(dest / name)
        os.chmod(dest / name, 0o600)
        size = (dest / name).stat().st_size
        log.info(f"{name}: {files} files ({dbs} databases snapshotted), {members} members, "
                 f"{size / 1e9:.2f} GB, {time.time() - started:.0f}s")
        prune(dest)
    except Exception as e:  # noqa: BLE001 -- any failure must reach the phone
        log.exception("backup failed")
        for p in dest.glob("*.partial") if dest.exists() else []:
            p.unlink()
        notify(env, "App data backup FAILED", f"{type(e).__name__}: {e}")
        return 1
    for w in warnings:
        log.warning(w)
    if warnings:
        notify(env, "App data backup: warnings", "\n".join(warnings[:15]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
