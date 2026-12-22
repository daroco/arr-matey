#!/usr/bin/env python3
"""
Keep the offline-Wikipedia (Kiwix) library current: for each book in KIWIX_BOOKS, find the
newest dated ZIM on download.kiwix.org, download it if it isn't here yet, verify it against
the published .sha256, add it to library.xml, then drop the older version of that book from
the library and the disk. The first run and every later run are the same code: on a fresh
KIWIX_ROOT it downloads everything.

Runs ON THE HOST as root (it writes to the NAS and runs kiwix-manage with `docker run`),
stdlib only, same shape as update-images.py. Settings come from .env:
  KIWIX_ROOT      where the ZIMs and library.xml live (default /volume2/media2/kiwix);
                  the kiwix container mounts it read-only at /data
  KIWIX_BOOKS     comma-separated book names, i.e. a ZIM filename minus "_YYYY-MM.zim"
  KIWIX_RATE_MBPS per-download cap in megabytes/s (default 60), so remote Jellyfin viewers
                  don't notice a 200 GB download
  KIWIX_MIRROR    base URL (default https://download.kiwix.org/zim), used for the listing,
                  the .sha256 and each file's .meta4 mirror list

Kiwix's own redirector picks a mirror by location, not speed, and US mirrors measured
here ranged from 0.1 to 95 MB/s for the same file. So every attempt reads the file's
.meta4, times a 16 MB ranged fetch from each mirror, and downloads from the fastest; a
download running at under a quarter of its probe speed for five minutes re-probes.

Downloads go to "<file>.part" in KIWIX_ROOT and resume from there (the part is re-read
once per run to seed the checksum); the rename to the real name happens only once size
and SHA-256 match. Books are fetched smallest first, one at a time, so the small ones are
servable within minutes. kiwix-serve runs with --monitorLibrary, so library.xml changes
go live without touching the container.

    sudo python3 scripts/kiwix-update.py             # update now
    sudo python3 scripts/kiwix-update.py --dry-run   # what would be fetched/removed

A second copy started while one is running exits at once (flock). One ntfy push on
failure; silent otherwise. Log: ${CONFIG_ROOT}/kiwix-update.log. README "Offline
Wikipedia: Kiwix".
"""
import argparse
import fcntl
import hashlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

REPO = Path(__file__).resolve().parent.parent
LOCK = "/run/lock/acq-kiwix-update.lock"
DEFAULT_IMAGE = "ghcr.io/kiwix/kiwix-serve:3.8.2"   # only if compose can't be read
CHUNK = 1 << 20
RETRIES = 30                  # per file; a 200 GB download can see many dropped connections
PROGRESS_EVERY = 300          # seconds between progress log lines
PROBE_BYTES = 16 << 20       # per-mirror speed test
RELOAD_GRACE = 60             # let --monitorLibrary drop an old book before deleting its file
EMPTY_LIBRARY = '<?xml version="1.0" encoding="UTF-8"?>\n<library version="20110515">\n</library>\n'
UA = "kiwix-update/1 (+https://github.com/kiwix)"

log = logging.getLogger("kiwix-update")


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


def http(url, headers=None, timeout=60):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})}),
                                  timeout=timeout)


def fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


def category(book):
    # wikipedia_en_medicine_maxi -> wikipedia/, gutenberg_en_all -> gutenberg/
    return book.split("_", 1)[0]


def dated(book, name):
    """'2026-08' when name is <book>_2026-08.zim, else None."""
    m = re.fullmatch(re.escape(book) + r"_(\d{4}-\d{2})\.zim", name)
    return m.group(1) if m else None


def newest(mirror, book):
    """(filename, size, sha256) of the newest dated ZIM for book on the mirror."""
    base = f"{mirror}/{category(book)}/"
    with http(base) as r:
        listing = r.read().decode("utf-8", "replace")
    names = {n for n in re.findall(r'href="([^"/]+\.zim)"', listing) if dated(book, n)}
    if not names:
        raise RuntimeError(f"no {book}_YYYY-MM.zim in {base}")
    name = max(names, key=lambda n: dated(book, n))
    with http(base + name + ".sha256") as r:
        sha = r.read().decode().split()[0].lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise RuntimeError(f"unreadable checksum for {name}")
    req = urllib.request.Request(base + name, method="HEAD", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        size = int(r.headers["Content-Length"])
    return name, size, sha


def mirrors(url):
    """The file's mirror URLs from its .meta4, best priority first; [url] if unreadable."""
    try:
        with http(url + ".meta4", timeout=30) as r:
            root = ET.fromstring(r.read())
        found = sorted((int(u.get("priority", 99)), u.text.strip())
                       for u in root.iter("{urn:ietf:params:xml:ns:metalink}url")
                       if (u.text or "").strip().startswith("http")
                       and (u.text or "").strip().endswith("/" + url.rsplit("/", 1)[1]))
        return [u for _p, u in found] or [url]
    except (OSError, urllib.error.URLError, ET.ParseError, ValueError):
        return [url]


def probe(url):
    """Bytes/s for a 16 MB ranged fetch (0 if it fails or ignores Range)."""
    t = time.monotonic()
    try:
        with http(url, headers={"Range": f"bytes=0-{PROBE_BYTES - 1}"}, timeout=15) as r:
            if r.status != 206:
                return 0
            got = 0
            while got < PROBE_BYTES and time.monotonic() - t < 20:
                b = r.read(CHUNK)
                if not b:
                    break
                got += len(b)
    except (OSError, urllib.error.URLError):
        return 0
    return got / max(time.monotonic() - t, 0.001)


def fastest(url):
    """(mirror URL, probed bytes/s) for the quickest mirror of url."""
    speeds = [(probe(u), u) for u in mirrors(url)]
    log.info("mirror speeds: " + ", ".join(f"{urlsplit(u).netloc} {fmt_bytes(sp)}/s" for sp, u in speeds))
    sp, u = max(speeds)
    return (u, sp) if sp > 0 else (url, 0)


def chown(path, env):
    try:
        os.chown(path, int(env.get("PUID", 1026)), int(env.get("PGID", 100)))
        os.chmod(path, 0o644)
    except (OSError, ValueError) as e:
        log.warning(f"chown {path}: {e}")


def download(url, final, size, sha, rate, env):
    """Resumable, rate-capped download to final+'.part'; renames to final once verified."""
    part = final.with_name(final.name + ".part")
    hasher = hashlib.sha256()
    have = 0
    if part.exists():
        have = part.stat().st_size
        if have > size:
            log.warning(f"{part.name} is bigger than the published file; starting over")
            part.unlink()
            have = 0
        else:
            log.info(f"resuming {final.name} at {fmt_bytes(have)}: re-reading the part for the checksum")
            with open(part, "rb") as f:
                while True:
                    b = f.read(8 * CHUNK)
                    if not b:
                        break
                    hasher.update(b)
    free = shutil.disk_usage(final.parent).free
    if free < (size - have) + 20 * 1024 ** 3:
        raise RuntimeError(f"not enough space for {final.name}: need {fmt_bytes(size - have)} + 20 GB, "
                           f"have {fmt_bytes(free)}")

    attempt = 0
    while have < size:
        attempt += 1
        began = have
        try:
            src, probed = fastest(url)
            with http(src, headers={"Range": f"bytes={have}-"} if have else None, timeout=120) as r:
                if have and r.status != 206:
                    log.warning(f"mirror {r.url} ignored the Range request; starting {final.name} over")
                    hasher, have = hashlib.sha256(), 0
                    part.unlink(missing_ok=True)
                log.info(f"downloading {final.name} from {urlsplit(r.url).netloc} at {fmt_bytes(have)}"
                         f" of {fmt_bytes(size)}")
                start_t, start_b, last_log = time.monotonic(), have, time.monotonic()
                win_b = have
                with open(part, "ab") as f:
                    while True:
                        b = r.read(CHUNK)
                        if not b:
                            break
                        f.write(b)
                        hasher.update(b)
                        have += len(b)
                        now = time.monotonic()
                        ahead = (have - start_b) / rate - (now - start_t)
                        if ahead > 0:
                            time.sleep(ahead)
                        if now - last_log >= PROGRESS_EVERY:
                            speed = (have - start_b) / max(now - start_t, 1)
                            eta = (size - have) / max(speed, 1)
                            log.info(f"  {final.name}: {have * 100 / size:.1f}% ({fmt_bytes(have)}), "
                                     f"{fmt_bytes(speed)}/s, ~{eta / 3600:.1f} h left")
                            win_speed = (have - win_b) / max(now - last_log, 1)
                            last_log, win_b = now, have
                            if probed and win_speed < min(probed, rate) / 4:
                                raise OSError(f"slowed to {fmt_bytes(win_speed)}/s; re-probing mirrors")
                    f.flush()
                    os.fsync(f.fileno())
            if have < size:
                raise OSError(f"connection closed at {fmt_bytes(have)}")
        except (OSError, urllib.error.URLError) as e:
            if have - began >= 1024 ** 3:
                attempt = 1     # it was making progress: only consecutive failures count
            if attempt >= RETRIES:
                raise RuntimeError(f"{final.name}: giving up after {attempt} attempts: {e}")
            wait = min(600, 15 * attempt)
            log.warning(f"{final.name}: {e}; retry {attempt}/{RETRIES} in {wait}s")
            time.sleep(wait)
    if have != size:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"{final.name}: got {have} bytes, expected {size}; part deleted")
    got = hasher.hexdigest()
    if got != sha:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"{final.name}: SHA-256 mismatch ({got} != {sha}); part deleted")
    chown(part, env)
    part.rename(final)
    log.info(f"verified and saved {final.name} ({fmt_bytes(size)})")


def kiwix_image():
    try:
        out = subprocess.run(["docker", "compose", "config", "--format", "json"], cwd=str(REPO),
                             capture_output=True, text=True, timeout=120, check=True).stdout
        return json.loads(out)["services"]["kiwix"]["image"]
    except (subprocess.SubprocessError, OSError, KeyError, ValueError):
        return DEFAULT_IMAGE


def manage(root, image, env, *args):
    cmd = ["docker", "run", "--rm", "--user", f"{env.get('PUID', '1026')}:{env.get('PGID', '100')}",
           "--entrypoint", "kiwix-manage", "-v", f"{root}:/data", image, "/data/library.xml", *args]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if p.returncode != 0:
        raise RuntimeError(f"kiwix-manage {' '.join(args)} failed: {(p.stdout + p.stderr).strip()[-400:]}")


def library_books(root):
    """[(id, zim filename)] currently in library.xml."""
    try:
        tree = ET.parse(str(root / "library.xml"))
    except (OSError, ET.ParseError):
        return []
    return [(b.get("id"), Path(b.get("path", "")).name) for b in tree.getroot().iter("book")]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="show what would be fetched/removed, change nothing")
    args = ap.parse_args()

    env = read_env(REPO / ".env")
    root = Path(env.get("KIWIX_ROOT", "/volume2/media2/kiwix"))
    books = [b.strip() for b in env.get("KIWIX_BOOKS", "").split(",") if b.strip()]
    mirror = env.get("KIWIX_MIRROR", "https://download.kiwix.org/zim").rstrip("/")
    rate = float(env.get("KIWIX_RATE_MBPS", "60")) * 1024 * 1024

    handlers = [logging.StreamHandler(sys.stdout)]
    if not args.dry_run:
        handlers.append(logging.handlers.RotatingFileHandler(
            str(Path(env.get("CONFIG_ROOT", "/tmp")) / "kiwix-update.log"), maxBytes=500_000, backupCount=2))
    for h in handlers:
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=handlers)

    if not books:
        sys.exit("KIWIX_BOOKS is empty in .env; nothing to do.")
    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.info("another kiwix-update run is in progress; exiting")
        return
    if not root.is_dir():
        sys.exit(f"KIWIX_ROOT {root} does not exist (is the NAS mounted?)")

    problems, plans = [], []
    for book in books:
        try:
            plans.append((book,) + newest(mirror, book))
        except (OSError, urllib.error.URLError, RuntimeError, KeyError, ValueError) as e:
            problems.append(f"{book}: could not check for the newest file: {e}")
            log.error(problems[-1])
    plans.sort(key=lambda p: p[2])        # smallest first: something is servable sooner

    lib = root / "library.xml"
    image = kiwix_image()
    if not args.dry_run and not lib.exists():
        lib.write_text(EMPTY_LIBRARY)
        chown(lib, env)

    fetched = []
    for book, name, size, sha in plans:
        final = root / name
        in_lib = {n for _i, n in library_books(root)}
        if args.dry_run:
            state = "present" if final.exists() else f"would download {fmt_bytes(size)}"
            log.info(f"{book}: newest {name}: {state}{'' if name in in_lib else '; would add to library'}")
            for bid, n in library_books(root):
                if dated(book, n) and dated(book, n) < dated(book, name):
                    log.info(f"{book}: would remove older {n}")
            continue
        try:
            if not final.exists():
                download(f"{mirror}/{category(book)}/{name}", final, size, sha, rate, env)
                fetched.append(name)
            if name not in in_lib:
                manage(root, image, env, "add", f"/data/{name}")
                log.info(f"added {name} to library.xml")
            old = [(bid, n) for bid, n in library_books(root)
                   if dated(book, n) and dated(book, n) < dated(book, name)]
            if old:
                for bid, n in old:
                    manage(root, image, env, "remove", bid)
                    log.info(f"removed {n} from library.xml")
                time.sleep(RELOAD_GRACE)
            # Older files of this book on disk (in the library or not), and stale parts.
            for p in root.iterdir():
                n = p.name[:-5] if p.name.endswith(".part") else p.name
                d = dated(book, n)
                if d and n != name and d < dated(book, name):
                    p.unlink()
                    log.info(f"deleted old {p.name}")
        except (OSError, urllib.error.URLError, RuntimeError) as e:
            problems.append(f"{book}: {e}")
            log.error(problems[-1])

    log.info(f"done: fetched {fetched or 'nothing'}; problems {problems or 'none'}")
    if problems and not args.dry_run:
        notify(env, "Kiwix update failed", "\n".join(problems))
        sys.exit(1)


if __name__ == "__main__":
    main()
