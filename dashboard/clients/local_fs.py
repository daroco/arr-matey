"""
Local filesystem checks: whether a finished seedbox torrent has actually synced down
into local staging yet, and tailing the log files scripts/rclone-sync.py and
scripts/seedbox-cleanup.py already write -- this dashboard reads their output, it never
runs or interferes with their own scheduled cadence in the background (see poller.py's
module docstring). Log line formats copied exactly from scripts/rclone-sync.py:
COPIED_RE, and the "sync OK: {remote} -> {local}" / "sync FAILED (exit N): ..." lines
in rclone-sync-wrapper.log.
"""

import re
from pathlib import Path

COPIED_RE = re.compile(r"INFO\s*:\s*(.+):\s*(?:Multi-thread )?Copied \((new|replaced existing)\)\s*$")
SYNC_OK_RE = re.compile(r"sync OK: (.+) -> (.+)$")
SYNC_FAILED_RE = re.compile(r"sync FAILED \(exit (\d+)\): (.+) -> (.+) -- see")


NON_CONTENT_DIRS = {"subs", "sub", "subtitles", "sample", "samples", "proof"}
PART_RE = re.compile(r"\.part(\d+)$")


def staging_path_for(torrent_name, staging_root):
    """A finished torrent's content usually lands as either a single file or a
    directory named after the torrent under the staging root -- check both."""
    p = Path(staging_root) / torrent_name
    return p


def is_synced_locally(torrent_name, staging_root):
    p = staging_path_for(torrent_name, staging_root)
    if p.is_file():
        return True
    if p.is_dir():
        return any(p.rglob("*"))
    return False


def tail_wrapper_log(path, max_lines=200):
    """Returns (last_run_summary: str|None, lines: list[str]) from
    rclone-sync-wrapper.log. last_run_summary is the most recent "sync OK"/"sync
    FAILED" line found, used by rules.py to decide whether a pending rclone stage is
    just slow or actually broken (a successful run finishing *after* the torrent
    completed with the file still missing is the broken case)."""
    path = Path(path)
    if not path.exists():
        return None, []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-max_lines:]
    last_summary = None
    for line in reversed(lines):
        if "sync OK:" in line or "sync FAILED" in line:
            last_summary = line
            break
    return last_summary, lines


def tail_cleanup_log(path, max_lines=200):
    path = Path(path)
    if not path.exists():
        return [], None
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-max_lines:]
    last_run = lines[-1] if lines else None
    return lines, last_run


VIDEO_EXTS = {".avi", ".mkv", ".mp4", ".m4v", ".ts", ".wmv"}


def find_unextracted_rars(torrent_name, staging_root):
    """Confirmed live against a real case (Scrubs S08, an old scene release):
    old-style releases sometimes split the real episode video into multi-part RAR
    archives (a .rar plus .r00, .r01, ... volumes) instead of shipping a plain video
    file. Nothing in this pipeline (qBittorrent, rclone, Sonarr) auto-extracts these,
    so Sonarr only ever sees the small "sample" preview file and refuses to import,
    with no indication that the real content is sitting compressed right next to it.

    Walks the staging path (root file/dir, plus one level of subfolders -- matching
    the real per-episode-subfolder structure a season-pack release like this has) for
    a first-volume ".rar" file with no already-extracted video (matching stem, common
    video extension) sitting next to it. Returns a list of absolute paths to those
    first-volume .rar files -- each is a real, distinct thing to extract.
    """
    root = staging_path_for(torrent_name, staging_root)
    if not root.exists():
        return []
    dirs_to_check = [root] if root.is_file() else [root] + [d for d in root.iterdir() if d.is_dir()]
    found = []
    for d in dirs_to_check:
        if not d.is_dir():
            continue
        if d != root and d.name.lower() in NON_CONTENT_DIRS:
            continue   # Subs/, Sample/, Proof/: never the release's video
        for rar in d.glob("*.rar"):
            stem = rar.stem.lower()
            # New-style multi-part sets name every volume .rar (name.part01.rar,
            # name.part02.rar, ...). Only the first is an archive to open; the rest
            # are its continuation, and 7-Zip follows them by itself.
            part = PART_RE.search(stem)
            if part:
                if int(part.group(1)) != 1:
                    continue
                stem = stem[:part.start()]
            already_extracted = any(
                f.stem.lower() == stem and f.suffix.lower() in VIDEO_EXTS for f in d.iterdir()
            )
            if not already_extracted:
                found.append(rar)
    return found
