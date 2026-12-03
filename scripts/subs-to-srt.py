#!/usr/bin/env python3
"""
Give every movie/episode whose only English subtitles are ASS/SSA a plain-text English
SRT beside it (<video>.en.srt), so no Jellyfin client has to burn subtitles into the
video -- which means re-encoding it -- to show them.

Why: an SRT is shown by the player itself on every Jellyfin client (web, Android/Android
TV, iOS, Roku, Fire TV, smart TVs). ASS is styled text that most TV apps cannot render,
so Jellyfin draws it into the picture and re-encodes the whole stream; that is what made
Paw Patrol stutter on the living-room projector (README "Subtitles").

What it does, and does not do:
  - asks Jellyfin which items have an English ASS/SSA track and no English text track
    (embedded or external), so the list is exactly the items that would burn in;
  - extracts that track to <video>.en.srt (a forced/"signs" track to .en.forced.srt)
    through a temporary name, and asks Jellyfin to refresh the item so it sees the file;
  - never touches a video file, never overwrites an existing subtitle file;
  - image subtitles (PGS/VobSub) are pictures and need OCR or a download; not here.

ffmpeg comes from the Jellyfin image already on the host (jellyfin-ffmpeg), run in a
throwaway container of its own -- the running jellyfin container is not touched. Host
side, stdlib only, reads .env itself (same shape as update-images.py). Linux targets.

    sudo python3 scripts/subs-to-srt.py --dry-run     # list what it would write
    sudo python3 scripts/subs-to-srt.py               # do it
    sudo python3 scripts/subs-to-srt.py --limit 5     # just the first five
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FFMPEG = "/usr/lib/jellyfin-ffmpeg/ffmpeg"
HELPER = "subs-to-srt-ffmpeg"
ENGLISH = {"eng", "en", "english"}
FONT_TAG = re.compile(r"</?font\b[^>]*>", re.I)
TEXT = {"subrip", "srt", "webvtt", "vtt", "mov_text", "text"}
STYLED = {"ass", "ssa"}


def read_env():
    env = {}
    for line in (REPO / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


class Jellyfin:
    def __init__(self, key, base="http://localhost:8096"):
        self.base, self.h = base, {"Authorization": f'MediaBrowser Token="{key}"'}

    def call(self, path, method="GET"):
        req = urllib.request.Request(self.base + path, headers=self.h, method=method)
        with urllib.request.urlopen(req, timeout=600) as r:
            body = r.read()
        return json.loads(body) if body else None


def pick_track(streams):
    """(stream, forced) to extract, or None when the item needs nothing."""
    subs = [m for m in streams if m.get("Type") == "Subtitle"]
    eng = [m for m in subs if (m.get("Language") or "").lower() in ENGLISH]
    if any((m.get("Codec") or "").lower() in TEXT for m in eng):
        return None
    styled = [m for m in eng if (m.get("Codec") or "").lower() in STYLED and not m.get("IsExternal")]
    if not styled:
        return None

    def forced(m):
        t = (m.get("Title") or m.get("DisplayTitle") or "").lower()
        return bool(m.get("IsForced")) or "sign" in t or "forced" in t

    full = [m for m in styled if not forced(m)]
    return (full[0], False) if full else (styled[0], True)


def clean(path, uid, gid):
    """ffmpeg carries ASS styling over as <font face=.. size=.. color=..> on every line.
    Players that honour it show oversized or oddly coloured text, so it goes; italics,
    bold and {an8}-style positioning stay."""
    text = path.read_text(encoding="utf-8", errors="replace")
    path.write_text(FONT_TAG.sub("", text), encoding="utf-8")
    os.chown(str(path), uid, gid)


def host_path(container_path, env):
    """Jellyfin sees /media/tv and /media/movies; the host has them under MEDIA_ROOT and
    MOVIES_ROOT (compose.nas.yml)."""
    media = env["MEDIA_ROOT"].rstrip("/")
    movies = (env.get("MOVIES_ROOT") or media).rstrip("/")
    if container_path.startswith("/media/movies/"):
        return Path(movies + "/movies/" + container_path[len("/media/movies/"):])
    if container_path.startswith("/media/"):
        return Path(media + "/" + container_path[len("/media/"):])
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    env = read_env()
    jf = Jellyfin(env["JELLYFIN_API_KEY"])
    image = subprocess.run(["docker", "inspect", "-f", "{{.Config.Image}}", "jellyfin"],
                           capture_output=True, text=True).stdout.strip()
    if not image:
        sys.exit("cannot find the jellyfin container's image")

    todo = []
    for kind in ("Movie", "Episode"):
        items = jf.call(f"/Items?IncludeItemTypes={kind}&Recursive=true&Fields=MediaStreams,Path"
                        f"&EnableImages=false")["Items"]
        for it in items:
            pick = pick_track(it.get("MediaStreams") or [])
            if not pick or not it.get("Path"):
                continue
            video = host_path(it["Path"], env)
            if video is None:
                continue
            stream, forced = pick
            out = video.with_name(video.stem + (".en.forced.srt" if forced else ".en.srt"))
            todo.append((it["Id"], video, stream["Index"], out, it.get("Name", "")))
    if args.limit:
        todo = todo[:args.limit]
    print(f"{len(todo)} item(s) need an English SRT")
    if args.dry_run:
        for _id, video, idx, out, _n in todo[:40]:
            print(f"  stream {idx} of {video.name} -> {out.name}")
        return

    roots = sorted({env["MEDIA_ROOT"], env.get("MOVIES_ROOT") or env["MEDIA_ROOT"]})
    subprocess.run(["docker", "rm", "-f", HELPER], capture_output=True)
    run = ["docker", "run", "-d", "--name", HELPER, "--user", f"{env.get('PUID', '1000')}:{env.get('PGID', '1000')}",
           "--entrypoint", "sleep"]
    for r in roots:
        run += ["-v", f"{r}:{r}"]
    subprocess.run(run + [image, "infinity"], check=True, capture_output=True)
    made, skipped, failed = 0, 0, []
    try:
        for n, (item_id, video, idx, out, name) in enumerate(todo, 1):
            if out.exists():
                skipped += 1
                continue
            tmp = out.with_name(out.name + ".tmp")
            p = subprocess.run(["docker", "exec", HELPER, FFMPEG, "-nostdin", "-v", "error", "-y", "-i", str(video),
                                "-map", f"0:{idx}", "-c:s", "srt", "-f", "srt", str(tmp)],
                               capture_output=True, text=True, timeout=600)
            if p.returncode == 0 and tmp.exists():
                clean(tmp, int(env.get("PUID", "1000")), int(env.get("PGID", "1000")))
            ok = p.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0 and \
                subprocess.run(["docker", "exec", HELPER, "mv", "-n", str(tmp), str(out)]).returncode == 0
            if not ok:
                subprocess.run(["docker", "exec", HELPER, "rm", "-f", str(tmp)], capture_output=True)
                failed.append(f"{video.name}: {(p.stderr or 'empty output').strip()[-200:]}")
                continue
            made += 1
            try:
                jf.call(f"/Items/{item_id}/Refresh?MetadataRefreshMode=Default&ImageRefreshMode=None", "POST")
            except OSError as e:
                print(f"  (Jellyfin refresh of {name} failed: {e}; the next library scan picks it up)")
            if n % 25 == 0:
                print(f"  {n}/{len(todo)}")
    finally:
        subprocess.run(["docker", "rm", "-f", HELPER], capture_output=True)
    print(f"done: {made} written, {skipped} already there, {len(failed)} failed")
    for f in failed[:20]:
        print("  FAILED", f)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
