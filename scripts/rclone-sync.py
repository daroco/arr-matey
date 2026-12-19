"""
Pulls finished downloads from the seedbox down to local staging folders, one client at
a time. Run via pythonw.exe as the scheduled task action -- pythonw has no console, so
no hidden-window wrapper is needed (unlike a plain console app such as rclone.exe or
powershell.exe launched directly from Task Scheduler).

--min-age 30s skips files still being written remotely; rclone also writes to a
.partial temp name and renames atomically on completion, which independently guards
against Sonarr/Radarr importing a half-copied file.

Since pythonw has no console, an uncaught exception or a silently-failed rclone call
would otherwise vanish with no trace. Every sync's outcome (and any failure) is logged
here instead, and the script exits non-zero on failure so Task Scheduler's Last Run
Result actually reflects what happened -- rclone's own --log-file only tells you
*that* something went wrong if you already knew to go looking.

If NTFY_TOPIC is set, one push notification fires per *video* file as it's copied down
(sidecars like nfo/srt/sfv and anything under a "Sample" path/filename are logged but
not notified -- ntfy.sh's free-tier daily quota was getting exhausted by sidecar/sample
noise before the real files even had a chance, and failures were silent since a 429
response isn't a network error; notify_ntfy now logs a warning on any non-2xx response
instead of assuming success), *grouped* by top-level synced folder (a season pack's five
episodes share one folder -- one torrent -- so they're one group) and batched to send at
most one notification per group per SYNCS entry's sync run, instead of one per file. A
single 10-episode season pack completing under one sync run is one push, not ten.
subprocess.run() blocks until rclone's whole multi-file sync exits, so notifying only
after that call returns would batch every notification up until the entire sync
finishes -- no good for a run that can take hours. Instead rclone runs via Popen and
gets polled every POLL_SECONDS while alive, tailing the new bytes it has appended to
its own --log-file since the last poll (byte offset tracked in binary mode -- text-mode
seek/tell offsets aren't reliably mixable with manual length math across encodings);
notify_new_files only accumulates into the pending dict on each poll, the grouped
notifications for that SYNCS entry go out once its rclone process exits. Notifications
are best-effort: a failed POST is logged but never fails the sync itself. rclone logs
large files (roughly >250MB, which is most actual video files) as "Multi-thread Copied
(...)" instead of plain "Copied (...)" -- COPIED_RE matches both, or every real download
silently stops notifying while small sidecar files keep working, masking the gap.
"""

import logging
import logging.handlers
import os
import re
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

import requests
from dotenv import dotenv_values

# shutil.which finds rclone on PATH on either OS (winget/scoop/choco on Windows,
# apt/homebrew on Linux all put it on PATH) -- falls back to the bare name so the
# actual "rclone not found" error surfaces from subprocess itself rather than here.
RCLONE = Path(shutil.which("rclone") or "rclone")
ENV_PATH = Path(__file__).resolve().parent.parent / ".env"

_env = dotenv_values(ENV_PATH)
MEDIA_ROOT = Path(_env["MEDIA_ROOT"])
CONFIG_ROOT = Path(_env["CONFIG_ROOT"])
NTFY_SERVER = _env.get("NTFY_SERVER", "https://ntfy.sh")
NTFY_TOPIC = _env.get("NTFY_TOPIC", "")
# Bearer token for the self-hosted ntfy (deny-all access by default); blank for
# a server that allows anonymous publishing, e.g. public ntfy.sh.
NTFY_TOKEN = _env.get("NTFY_TOKEN", "")

LOG_PATH = CONFIG_ROOT / "rclone-sync-wrapper.log"

SYNCS = [
    ("seedbox:/home/seedit4me/torrents/qbittorrent/ratio", str(MEDIA_ROOT / "downloads" / "seedbox"),
     str(CONFIG_ROOT / "rclone-sync.log")),
    ("seedbox:/home/seedit4me/torrents/transmission/downloads", str(MEDIA_ROOT / "downloads" / "seedbox-transmission"),
     str(CONFIG_ROOT / "rclone-sync-transmission.log")),
]

COPIED_RE = re.compile(r"INFO\s*:\s*(.+):\s*(?:Multi-thread )?Copied \((new|replaced existing)\)\s*$")
POLL_SECONDS = 10

# Stall watchdog. A long sync's SFTP connections can degrade and never recover: seen
# 2026-12-15..19, the qBittorrent batch crawling at ~0.3 MB/s for hours while a fresh
# rclone on the very same file, at the very same moment, pulled 33 MiB/s. Nothing on the
# seedbox, the line or the NAS was slow -- only the old process. So when rclone's own
# per-minute speed (a moving average, not a lifetime one) stays under STALL_BYTES_PER_SEC
# for STALL_SECONDS with bytes still to go, kill it and run that batch again. Partial
# files restart from zero (SFTP can't resume), which costs minutes at a healthy speed.
STALL_BYTES_PER_SEC = 4 * 1024 * 1024  # healthy is 15+ MiB/s per file, 30-50 total; 2026-12-19 a stuck run sat at 1.1
STALL_SECONDS = 10 * 60
MAX_RESTARTS = 3
_UNITS = {"B": 1, "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3, "TiB": 1024 ** 4}
STATS_RE = re.compile(
    r"Transferred:\s+([\d.]+) (\w+) / ([\d.]+) (\w+), [\d-]+%, ([\d.]+) (\w+)/s"
)

# Only the actual video file is notification-worthy -- every sync also copies down
# nfo/srt/sfv sidecars and sample clips, one "Copied" line each. Notifying on all of
# those burned through ntfy.sh's free-tier daily quota before the real files even got
# a chance (404 attempts in one day, most of them sidecars) -- silently, since a 429
# response isn't a network error and wasn't being checked at all.
VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".wmv", ".mov"}
SAMPLE_RE = re.compile(r"(?:^|[\\/.])sample(?:[\\/.]|$)", re.IGNORECASE)

log = logging.getLogger("rclone-sync")

# `rclone sync` is a mirror: anything in the local folder that is not on the seedbox gets
# deleted. The dashboard unpacks RAR-packed downloads in place (dashboard/actions/
# extract_actions.py), and the unpacked video exists only here -- so without help, a sync
# that fires between "unpacked" and "Sonarr/Radarr finished importing" deletes the file
# out from under the import (a large movie's cross-volume copy easily outlasts the
# 15-minute schedule). So every video sitting next to a .rar is excluded from the mirror,
# and so is the dashboard's _extracting/ work folder. An excluded file is one rclone will
# never delete either, so tidy_extracted() does that part once the archive it came from is
# gone (the torrent was removed from the seedbox and the mirror took the .rar away).
EXTRACT_TMP_DIRNAME = "_extracting"
GLOB_SPECIALS = re.compile(r"([\\*?\[\]{}])")


def extracted_videos(local):
    """Video files that sit beside a .rar, in each download folder and one level down
    (the same two levels the dashboard looks for archives in)."""
    root = Path(local)
    out = []
    if not root.is_dir():
        return out
    for top in root.iterdir():
        if not top.is_dir() or top.name == EXTRACT_TMP_DIRNAME:
            continue
        for d in [top] + [x for x in top.iterdir() if x.is_dir()]:
            names = [n for n in d.iterdir() if n.is_file()]
            if any(n.suffix.lower() == ".rar" for n in names):
                out += [n for n in names if n.suffix.lower() in VIDEO_EXTENSIONS]
    return out


def write_exclude_file(local, protected, path):
    """rclone --exclude-from file: the work folder plus one anchored, glob-escaped line
    per protected file."""
    lines = [f"/{EXTRACT_TMP_DIRNAME}/**"]
    for f in protected:
        rel = f.relative_to(local).as_posix()
        lines.append("/" + GLOB_SPECIALS.sub(r"\\\1", rel))
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def tidy_extracted(local, protected):
    """After a successful sync: a protected video whose folder no longer holds any .rar
    has outlived its download, so remove it and any folder that leaves empty."""
    root = Path(local)
    for f in protected:
        try:
            if not f.exists() or any(n.suffix.lower() == ".rar" for n in f.parent.iterdir()):
                continue
            f.unlink()
            log.info(f"removed leftover extracted file: {f}")
            d = f.parent
            while d != root and root in d.parents and not any(d.iterdir()):
                d.rmdir()
                d = d.parent
        except OSError as e:   # a stalled mount must not turn into a wrong deletion
            log.warning(f"could not tidy {f}: {e}")


def notify_ntfy(title, message):
    if not NTFY_TOPIC:
        return
    try:
        r = requests.post(
            NTFY_SERVER,
            json={"topic": NTFY_TOPIC, "title": title, "message": message},
            headers={"Authorization": f"Bearer {NTFY_TOKEN}"} if NTFY_TOKEN else None,
            timeout=10,
        )
        if not r.ok:
            log.warning(f"ntfy notification rejected ({r.status_code}): {title} -- {r.text[:200]}")
    except requests.RequestException:
        log.exception(f"ntfy notification failed: {title}")


def group_key(file_path):
    """The top-level folder in the synced path is the torrent's own folder -- a season
    pack's episodes all share one, a single movie/episode release is its own. Falls back
    to the filename itself for the rare file synced with no parent folder at all."""
    parts = Path(file_path).parts
    return parts[0] if len(parts) > 1 else parts[-1]


def notify_new_files(rclone_log_file, offset, pending):
    """Reads any new *complete* lines appended since offset, accumulates video-file
    completions into `pending` (grouped by group_key, flushed by flush_pending once the
    sync run settles), and returns the byte offset up to the last complete line -- a
    trailing partial line (still being written) is left for the next poll."""
    path = Path(rclone_log_file)
    if not path.exists():
        return offset
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()
    if not data:
        return offset
    last_newline = data.rfind(b"\n")
    if last_newline == -1:
        return offset
    complete = data[:last_newline + 1]
    for line in complete.decode("utf-8", errors="replace").splitlines():
        m = COPIED_RE.search(line)
        if m:
            file_path = m.group(1)
            name = Path(file_path).name
            log.info(f"copied down: {file_path}")
            if Path(name).suffix.lower() in VIDEO_EXTENSIONS and not SAMPLE_RE.search(file_path):
                pending[group_key(file_path)].append(name)
    return offset + len(complete)


def flush_pending(pending):
    for group, names in pending.items():
        title = group if len(names) > 1 else names[0]
        message = ", ".join(names) if len(names) > 1 else names[0]
        notify_ntfy(title[:200], message[:1000])
    pending.clear()


def setup_logging():
    log.setLevel(logging.INFO)
    handler = logging.handlers.RotatingFileHandler(
        LOG_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.addHandler(logging.StreamHandler(sys.stdout))


def latest_stats(rclone_log_file, since_offset):
    """(bytes_done, bytes_total, bytes_per_sec) from the newest stats block rclone wrote
    after since_offset, or None if it hasn't written one yet."""
    path = Path(rclone_log_file)
    size = path.stat().st_size
    start = max(since_offset, size - 16384)
    with open(path, "rb") as f:
        f.seek(start)
        text = f.read().decode("utf-8", errors="replace")
    matches = STATS_RE.findall(text)
    if not matches:
        return None
    done, done_u, total, total_u, speed, speed_u = matches[-1]
    unit = lambda u: _UNITS.get(u, 1)
    return float(done) * unit(done_u), float(total) * unit(total_u), float(speed) * unit(speed_u)


def run_rclone(remote, local, rclone_log_file, exclude_file, offset, pending):
    """One rclone sync, killed if it stalls (see STALL_*). Returns (returncode, offset, stalled)."""
    run_start = Path(rclone_log_file).stat().st_size if Path(rclone_log_file).exists() else 0
    proc = subprocess.Popen(
        [str(RCLONE), "sync", remote, local, "--min-age", "30s",
         "--exclude-from", exclude_file,
         "--log-file", rclone_log_file, "--log-level", "INFO"],
        # CREATE_NO_WINDOW only exists on Windows (suppresses the console flash
        # from launching a console app under Task Scheduler); Linux's cron/systemd
        # have no window to suppress in the first place, and the constant itself
        # doesn't exist in the subprocess module there.
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    slow_since = None
    while proc.poll() is None:
        time.sleep(POLL_SECONDS)
        offset = notify_new_files(rclone_log_file, offset, pending)
        stats = latest_stats(rclone_log_file, run_start)
        if stats and stats[0] < stats[1] and stats[2] < STALL_BYTES_PER_SEC:
            slow_since = slow_since or time.monotonic()
            if time.monotonic() - slow_since >= STALL_SECONDS:
                log.warning(f"sync stalled ({stats[2] / 1024:.0f} KiB/s for {STALL_SECONDS // 60} min), "
                            f"restarting: {remote}")
                proc.terminate()
                try:
                    proc.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                offset = notify_new_files(rclone_log_file, offset, pending)
                return proc.returncode, offset, True
        else:
            slow_since = None
    offset = notify_new_files(rclone_log_file, offset, pending)  # catch anything written just before exit
    return proc.returncode, offset, False


def main():
    failures = 0
    for remote, local, rclone_log_file in SYNCS:
        offset = Path(rclone_log_file).stat().st_size if Path(rclone_log_file).exists() else 0
        pending = defaultdict(list)
        protected = extracted_videos(local)
        exclude_file = str(Path(rclone_log_file).with_suffix(".exclude"))
        write_exclude_file(local, protected, exclude_file)
        for attempt in range(MAX_RESTARTS + 1):
            returncode, offset, stalled = run_rclone(remote, local, rclone_log_file, exclude_file, offset, pending)
            if not stalled:
                break
        flush_pending(pending)
        if returncode == 0:
            log.info(f"sync OK: {remote} -> {local}")
            tidy_extracted(local, protected)
        else:
            failures += 1
            log.error(f"sync FAILED (exit {returncode}): {remote} -> {local} -- see {rclone_log_file}")
    if failures:
        raise RuntimeError(f"{failures} of {len(SYNCS)} rclone sync(s) failed")


if __name__ == "__main__":
    setup_logging()
    try:
        main()
    except Exception:
        log.exception("rclone-sync failed")
        sys.exit(1)
