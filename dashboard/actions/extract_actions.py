"""
Fixes rules.py's unextracted_archive diagnosis: extracts multi-part RAR archives
sitting in local staging (an old scene-release packaging style nothing in this
pipeline auto-handles -- see rules.py's docstring for the full story, confirmed live
against Scrubs S08 and several MythBusters S20 episodes) via 7-Zip, then triggers
Sonarr/Radarr to rescan the folder and import the now-visible video files.

Host-only by construction, same as script_actions.py's rclone/cleanup triggers --
this whole action only makes sense run from the same host that owns the staging
filesystem, whichever OS that host is.
"""

import os
import re
import shutil
import subprocess
import threading
from collections import namedtuple
from pathlib import Path

from ..clients import local_fs
from ..clients.base import arr_api
from ..models import ActionResult, PreviewResult

# shutil.which finds 7z on PATH where it's actually there (confirmed: Linux's
# p7zip-full package installs it as plain "7z" on PATH). The official Windows
# installer does NOT add itself to PATH though (confirmed live on this machine --
# shutil.which("7z") returns None despite a working install), so Windows needs an
# explicit fallback to its default install location; Linux falls back to the bare
# name so a real "not installed" error surfaces from subprocess itself.
SEVENZIP = shutil.which("7z") or (r"C:\Program Files\7-Zip\7z.exe" if os.name == "nt" else "7z")

# Container-side paths -- constant regardless of the host's actual drive letter,
# since every container mounts ${MEDIA_ROOT} at /media (see compose.yaml and
# scripts/provision.py's identical QBT_LOCAL_STAGING/TRANSMISSION_LOCAL_STAGING
# constants). The rescan command Sonarr/Radarr receive needs this container path,
# not the host path 7z itself operates on.
CONTAINER_STAGING = {
    "qbittorrent": "/media/downloads/seedbox",
    "transmission": "/media/downloads/seedbox-transmission",
}


def _staging_root(cfg, client):
    return cfg.staging_root_qbt if client == "qbittorrent" else cfg.staging_root_transmission


# Never unpack an archive that carries anything runnable. A video release has no
# business shipping an executable, script, installer or shortcut next to the video, and
# "the fake release whose RAR holds a .exe" is the classic way malware rides a torrent.
# The *arr side already rejects such releases by TITLE (provision.py's "Reject -
# Executable or Script" custom format); this is the same idea applied to what is
# actually inside the archive, which a title check cannot see. Checked twice: from
# 7-Zip's listing before a single byte is extracted, and again on what actually landed
# in the staging folder before any of it is moved to where Sonarr/Radarr look (a crafted
# member name can make the listing lie; the files on disk cannot). Extensions only --
# this is a tripwire for the obvious case, not a virus scanner.
BLOCKED_EXTS = {
    ".exe", ".scr", ".com", ".pif", ".msi", ".msp", ".msix", ".appx", ".bat", ".cmd", ".ps1",
    ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".hta", ".jar", ".lnk", ".url", ".scf",
    ".chm", ".cab", ".dll", ".sys", ".cpl", ".reg", ".sh", ".py", ".pl", ".rb", ".desktop",
    ".run", ".appimage", ".deb", ".rpm", ".apk", ".app", ".dmg", ".iso", ".img", ".vhd", ".vhdx",
}
SEVENZIP_LIST_TIMEOUT_SECONDS = 300

# inspect_archive verdicts.
OK = "ok"           # extract it
SKIP = "skip"       # harmless but pointless (no video inside, e.g. a Subs/ archive): leave it alone
UNSAFE = "unsafe"   # refuse the whole release, for good
RETRY = "retry"     # could not tell (listing failed or timed out): a later attempt may succeed

# Message prefixes sweep.py keys on. "Not extracted:" is a final refusal, never retried.
BLOCKED_PREFIX = "Not extracted:"
BUSY_PREFIX = "Already extracting"

Inspection = namedtuple("Inspection", "verdict reason files size")


def _ext(name):
    """Extension as Windows would see it: a trailing dot or space is dropped when the
    file is created there, so 'x.exe.' and 'x.exe ' are both x.exe."""
    return Path(name.rstrip(". ").lower()).suffix


def _escapes(member):
    """True for an archive member path that points outside the extraction folder."""
    p = member.replace("\\", "/")
    return p.startswith("/") or re.match(r"^[A-Za-z]:", p) is not None or ".." in p.split("/")


def inspect_archive(rar, blocked_exts=BLOCKED_EXTS, want_exts=None):
    """Lists an archive without extracting it and returns an Inspection.

    UNSAFE: an entry with a BLOCKED_EXTS extension, a symbolic or hard link, a path that
    leaves the extraction folder, or encryption (nothing here knows a password).
    RETRY: 7-Zip could not list it or timed out -- typically a volume rclone has not
    brought down yet, or a stalled NFS mount; not evidence of anything bad.
    SKIP: readable and harmless, but no video in it, so there is nothing to import.

    The game fetcher (games.py) reuses this with its own blocklist (disc images are what
    a console game IS) and its platform's ROM extensions in place of video."""
    try:
        proc = subprocess.run(
            [SEVENZIP, "l", "-slt", "-ba", str(rar)], capture_output=True, text=True,
            timeout=SEVENZIP_LIST_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return Inspection(RETRY, "7-Zip timed out listing the archive", [], 0)
    if proc.returncode != 0:
        if "password" in (proc.stdout + proc.stderr).lower():
            return Inspection(UNSAFE, "it is password-protected", [], 0)
        return Inspection(RETRY, "7-Zip could not read it (exit code %d)" % proc.returncode, [], 0)
    files, size, encrypted, links = [], 0, False, []
    for block in proc.stdout.replace("\r\n", "\n").split("\n\n"):
        fields = dict(line.split(" = ", 1) for line in block.splitlines() if " = " in line)
        if "Path" not in fields:
            continue
        attrs = fields.get("Attributes", "")
        if fields.get("Symbolic Link", "").strip() or fields.get("Hard Link", "").strip() \
                or any(tok.startswith("l") and len(tok) == 10 for tok in attrs.split()):
            links.append(fields["Path"])
        # "Folder" is 7-Zip's own is-a-directory flag; Attributes is the raw header field
        # and is only the fallback for formats that do not print Folder.
        is_dir = fields["Folder"].strip() == "+" if "Folder" in fields else attrs.startswith("D")
        if is_dir:
            continue
        files.append(fields["Path"])
        encrypted = encrypted or fields.get("Encrypted", "-").strip() == "+"
        try:
            size += int(fields.get("Size", "0") or 0)
        except ValueError:
            pass
    if encrypted:
        return Inspection(UNSAFE, "it is password-protected", files, size)
    if links:
        return Inspection(UNSAFE, "it contains a symbolic or hard link: " + links[0], files, size)
    outside = [f for f in files if _escapes(f)]
    if outside:
        return Inspection(UNSAFE, "it contains a path outside its own folder: " + outside[0], files, size)
    blocked = [f for f in files if _ext(f) in blocked_exts]
    if blocked:
        shown = ", ".join(blocked[:3]) + (" (+%d more)" % (len(blocked) - 3) if len(blocked) > 3 else "")
        return Inspection(UNSAFE, "it contains executable or script files: " + shown, files, size)
    if not any(_ext(f) in (local_fs.VIDEO_EXTS if want_exts is None else want_exts) for f in files):
        return Inspection(SKIP, "it contains no video file", files, size)
    return Inspection(OK, None, files, size)


def _extracted_problem(tmp_dir):
    """The second check, on what 7-Zip actually wrote: any link or blocked extension in
    the staging folder. Returns a reason, or None when the tree is clean."""
    for root, dirs, names in os.walk(str(tmp_dir), followlinks=False):
        for n in dirs + names:
            if os.path.islink(os.path.join(root, n)):
                return "a symbolic link was extracted: " + n
        for n in names:
            if _ext(n) in BLOCKED_EXTS:
                return "an executable or script was extracted: " + n
    return None


def _staging(cfg, params):
    """Validated (staging_root, torrent_name). The name comes from a form, and the
    folders derived from it are created, written and removed -- so it must be a real
    child of the staging root, never an absolute or ../ path somewhere else."""
    if params.get("client") not in CONTAINER_STAGING or params.get("arr") not in ("sonarr", "radarr"):
        raise ValueError("unknown client or app")
    root = Path(_staging_root(cfg, params["client"])).resolve()
    name = params.get("torrent_name") or ""
    target = (root / name).resolve()
    if not name or target == root or root not in target.parents or name == EXTRACT_TMP_DIRNAME:
        raise ValueError("download name is not inside the staging folder")
    return root, name


def _plan(rars):
    """Inspects every archive: (to_extract, skipped, unsafe, retry), each a list of
    (rar, Inspection)."""
    out = {OK: [], SKIP: [], UNSAFE: [], RETRY: []}
    for rar in rars:
        insp = inspect_archive(rar)
        out[insp.verdict].append((rar, insp))
    return out[OK], out[SKIP], out[UNSAFE], out[RETRY]


def preview_extract_archive(cfg, snap, params):
    try:
        staging_root, name = _staging(cfg, params)
    except ValueError as e:
        return PreviewResult(summary=f"Not extracting: {e}.", blocked_reason="invalid request")
    rars = local_fs.find_unextracted_rars(name, staging_root)
    if not rars:
        return PreviewResult(summary="No unextracted archives found -- may have already been handled.",
                              blocked_reason="nothing to extract")
    todo, skipped, unsafe, retry = _plan(rars)
    if unsafe:
        return PreviewResult(
            summary="Not extracting: " + "; ".join(f"{r.name}: {i.reason}" for r, i in unsafe),
            blocked_reason="archive failed the safety check",
        )
    if retry:
        return PreviewResult(
            summary="Cannot read yet: " + "; ".join(f"{r.name}: {i.reason}" for r, i in retry),
            blocked_reason="archive could not be listed (it may still be syncing)",
        )
    if not todo:
        return PreviewResult(summary="Not extracting: no archive in this download contains a video file.",
                              blocked_reason="nothing to import")
    need = sum(i.size for _, i in todo)
    note = f" {len(skipped)} archive(s) with no video in them are left alone." if skipped else ""
    return PreviewResult(
        summary=f"Will extract {len(todo)} archive(s) with 7-Zip, then trigger a Sonarr/Radarr "
                f"rescan of the folder so it can import the results. Needs {need / 1e9:.1f} GB of "
                f"free space (extracted files sit alongside the original archive parts until the "
                f"normal cleanup pipeline clears them out after import).{note}",
        before={"archives": [str(r.name) for r, _ in todo]},
    )


# Where 7-Zip writes while it works. Confirmed live (Barbie 2023, an 8.9 GB archive;
# MythBusters S20E11): extracting straight into the torrent's own folder is a race
# against Sonarr/Radarr's periodic completed-download scan -- it sees a video file
# appear, imports it while 7z is still writing (a preallocated, zero-filled tail),
# and the library ends up with a truncated file that plays fine until it doesn't.
# Cleanup then removes the torrent as "imported" and the RARs are gone for good.
# So: extract into a sibling folder no torrent is named after (the *arr scan only
# looks at folders matching a tracked torrent's name), and move the finished
# files into place only after 7z exits cleanly and the result passes the second check.
EXTRACT_TMP_DIRNAME = "_extracting"

# An 8.9 GB archive took well over 10 minutes on this box; 600s killed 7z mid-file.
# Generous ceiling -- this runs on the jobs thread, not a request handler.
SEVENZIP_TIMEOUT_SECONDS = 4 * 3600

# Headroom kept free on the staging volume on top of the archive's own unpacked size.
FREE_SPACE_MARGIN_BYTES = 5 * 1024 ** 3

# One extraction per download at a time, whoever asked: the automatic sweep and an admin
# clicking the button share one staging folder, and a second run would wipe and rewrite
# it under the first.
_busy = set()
_busy_guard = threading.Lock()


def execute_extract_archive(cfg, params):
    try:
        staging_root, name = _staging(cfg, params)
    except ValueError as e:
        return ActionResult(ok=False, message=f"{BLOCKED_PREFIX} {e}.")
    key = (params["client"], name)
    with _busy_guard:
        if key in _busy:
            return ActionResult(ok=False, message=f"{BUSY_PREFIX} this download; wait for that run to finish.")
        _busy.add(key)
    try:
        return _extract(cfg, params, staging_root, name)
    finally:
        with _busy_guard:
            _busy.discard(key)


def _extract(cfg, params, staging_root, name):
    rars = local_fs.find_unextracted_rars(name, staging_root)
    if not rars:
        return ActionResult(ok=False, message="No unextracted archives found -- state changed since preview.")

    todo, skipped, unsafe, retry = _plan(rars)
    # All-or-nothing on safety: one bad archive in a pack means the whole release is
    # suspect, so nothing from it gets unpacked. An archive that merely has no video in it
    # (subtitles, a proof image) is not bad -- it is skipped and the rest goes ahead.
    if unsafe:
        return ActionResult(
            ok=False, message=f"{BLOCKED_PREFIX} {unsafe[0][0].name}: {unsafe[0][1].reason}.",
            detail="\n".join(f"{r.name}: BLOCKED -- {i.reason}" for r, i in unsafe),
        )
    if retry:
        return ActionResult(
            ok=False, message=f"Could not read {retry[0][0].name}: {retry[0][1].reason}.",
            detail="\n".join(f"{r.name}: {i.reason}" for r, i in retry),
        )
    if not todo:
        return ActionResult(ok=False, message=f"{BLOCKED_PREFIX} no archive in this download contains a video file.")

    need = sum(i.size for _, i in todo)
    free = shutil.disk_usage(str(staging_root)).free
    if free < need + FREE_SPACE_MARGIN_BYTES:
        return ActionResult(
            ok=False, message=f"Not enough free space to extract: needs {need / 1e9:.1f} GB plus headroom, "
                              f"{free / 1e9:.1f} GB free.",
        )

    results = [f"{r.name}: skipped ({i.reason})" for r, i in skipped]
    failed = []
    tmp_parent = Path(staging_root) / EXTRACT_TMP_DIRNAME / name
    try:
        for rar, _insp in todo:
            tmp_dir = tmp_parent / rar.stem
            shutil.rmtree(tmp_dir, ignore_errors=True)  # a previous killed/failed attempt's leftovers
            tmp_dir.mkdir(parents=True, exist_ok=True)
            try:
                proc = subprocess.run(
                    [SEVENZIP, "x", str(rar), f"-o{tmp_dir}", "-y"],
                    capture_output=True, text=True, timeout=SEVENZIP_TIMEOUT_SECONDS,
                    stdin=subprocess.DEVNULL,   # a password prompt fails instead of hanging
                )
                # Exit code first: the "Everything is Ok" text alone can be echoed from
                # inside an archive (its comment) on a run that actually failed.
                ok = proc.returncode == 0 and "Everything is Ok" in proc.stdout
            except subprocess.TimeoutExpired:
                ok = False
            problem = _extracted_problem(tmp_dir) if ok else None
            if problem:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return ActionResult(
                    ok=False, message=f"{BLOCKED_PREFIX} {rar.name}: {problem}.",
                    detail="\n".join(results + [f"{rar.name}: BLOCKED after extraction -- {problem}"]),
                )
            if ok:
                # Only now is anything visible where Sonarr/Radarr will look.
                for extracted in tmp_dir.iterdir():
                    shutil.move(str(extracted), str(rar.parent / extracted.name))
            else:
                failed.append(rar.name)
            shutil.rmtree(tmp_dir, ignore_errors=True)
            results.append(f"{rar.name}: {'OK' if ok else 'FAILED'}")
    finally:
        # Tidy the per-torrent temp parent (and _extracting itself) if nothing else is in flight.
        shutil.rmtree(tmp_parent, ignore_errors=True)
        try:
            (Path(staging_root) / EXTRACT_TMP_DIRNAME).rmdir()
        except OSError:
            pass

    if failed:
        return ActionResult(
            ok=False, message=f"{len(failed)}/{len(todo)} extraction(s) failed.",
            detail="\n".join(results),
        )

    container_path = f"{CONTAINER_STAGING[params['client']]}/{name}"
    base, key = (cfg.radarr_base, cfg.radarr_key) if params["arr"] == "radarr" else (cfg.sonarr_base, cfg.sonarr_key)
    command_name = "DownloadedMoviesScan" if params["arr"] == "radarr" else "DownloadedEpisodesScan"
    cmd = arr_api(base, key, "POST", "/api/v3/command", json={"name": command_name, "path": container_path})

    return ActionResult(
        ok=True, message=f"Extracted {len(todo)} archive(s), triggered {params['arr']} rescan (command #{cmd['id']}).",
        detail="\n".join(results),
    )
