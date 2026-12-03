#!/usr/bin/env python3
"""
Make Jellyfin choose English plain-text subtitles: in every MKV that has subtitles, flag
the English plain-text track as the default and clear the default flag on every other
subtitle track (ASS/SSA, image, foreign, forced-only).

Why: with a user's subtitle language set to English (all users here, README "Subtitles"),
Jellyfin picks among the English tracks the one flagged default, else the first. Release
groups often flag the styled ASS or a PGS image track, and either one makes a TV app
re-encode the video to burn it in. A plain-text track never needs that.

How: mkvpropedit edits the flags in the file's header in place -- a few bytes, no remux,
the video is never rewritten -- and only in files whose flags are actually wrong
(mkvmerge -J reads the real track list first). Jellyfin is then asked to refresh each
changed item. An external .srt needs no flag: Jellyfin already ranks it ahead of an
embedded track once no embedded track claims the default.

mkvtoolnix runs in a small local image (acq-mkvtoolnix, built on first use), in a
throwaway container; nothing else is touched. Host side, stdlib only. Linux targets.

    sudo python3 scripts/subs-defaults.py --dry-run
    sudo python3 scripts/subs-defaults.py [--limit N]
"""
import argparse
import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
IMAGE = "acq-mkvtoolnix"
HELPER = "subs-defaults-mkvtoolnix"
ENGLISH = {"eng", "en", "english"}
JF_TEXT = {"subrip", "srt", "webvtt", "vtt", "mov_text", "text"}
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
MKV_TEXT = {"S_TEXT/UTF8", "S_TEXT/ASCII", "S_TEXT/WEBVTT"}


def read_env():
    env = {}
    for line in (REPO / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def jf(env, path, method="GET"):
    req = urllib.request.Request("http://localhost:8096" + path, method=method,
                                 headers={"Authorization": f'MediaBrowser Token="{env["JELLYFIN_API_KEY"]}"'})
    with urllib.request.urlopen(req, timeout=600) as r:
        b = r.read()
    return json.loads(b) if b else None


def host_path(p, env):
    media = env["MEDIA_ROOT"].rstrip("/")
    movies = (env.get("MOVIES_ROOT") or media).rstrip("/")
    if p.startswith("/media/movies/"):
        return movies + "/movies/" + p[len("/media/movies/"):]
    if p.startswith("/media/"):
        return media + "/" + p[len("/media/"):]
    return None


def suspicious(streams):
    """Cheap pre-filter from Jellyfin's data: worth opening the file when an embedded
    subtitle track other than an English plain-text one carries the default flag, or an
    English plain-text track exists but is not the default."""
    subs = [m for m in streams if m.get("Type") == "Subtitle" and not m.get("IsExternal")]
    def good(m):
        return (m.get("Codec") or "").lower() in JF_TEXT and (m.get("Language") or "").lower() in ENGLISH \
            and not m.get("IsForced")
    if any(m.get("IsDefault") and not good(m) for m in subs):
        return True
    goods = [m for m in subs if good(m)]
    return bool(goods) and not goods[0].get("IsDefault")


def plan(tracks):
    """[(track number, new default flag)] for one file's mkvmerge -J track list."""
    subs = [t for t in tracks if t.get("type") == "subtitles"]
    def good(t):
        p = t.get("properties", {})
        return p.get("codec_id") in MKV_TEXT and (p.get("language") or "").lower() in ENGLISH \
            and not p.get("forced_track")
    target = next((t for t in subs if good(t)), None)
    edits = []
    for t in subs:
        want = t is target
        have = bool(t.get("properties", {}).get("default_track", False))
        if want != have:
            edits.append((f"@{t['properties']['number']}", want))
    return edits


def plan_from_jellyfin(streams):
    """Same decision from Jellyfin's own reading of the file, for the rare MKV whose
    header mkvmerge cannot print (a track name in a legacy encoding cuts its JSON short).
    Tracks are addressed as the Nth subtitle track (mkvpropedit's track:sN), counted in
    the file's order, which is the order of Jellyfin's stream indexes."""
    subs = sorted((m for m in streams if m.get("Type") == "Subtitle" and not m.get("IsExternal")),
                  key=lambda m: m["Index"])
    def good(m):
        return (m.get("Codec") or "").lower() in JF_TEXT and (m.get("Language") or "").lower() in ENGLISH \
            and not m.get("IsForced")
    target = next((m for m in subs if good(m)), None)
    return [(f"s{k}", m is target) for k, m in enumerate(subs, 1) if (m is target) != bool(m.get("IsDefault"))]


def ensure_image():
    if subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode == 0:
        return
    dockerfile = ("FROM debian:trixie-slim\nRUN apt-get update && apt-get install -y --no-install-recommends "
                  "mkvtoolnix && rm -rf /var/lib/apt/lists/*\n")
    subprocess.run(["docker", "build", "-q", "-t", IMAGE, "-"], input=dockerfile, text=True, check=True,
                   capture_output=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    env = read_env()

    todo = []
    for kind in ("Movie", "Episode"):
        for it in jf(env, f"/Items?IncludeItemTypes={kind}&Recursive=true&Fields=MediaStreams,Path"
                          f"&EnableImages=false")["Items"]:
            p = it.get("Path") or ""
            if p.lower().endswith(".mkv") and suspicious(it.get("MediaStreams") or []):
                hp = host_path(p, env)
                if hp:
                    todo.append((it["Id"], hp, it.get("MediaStreams") or []))
    if args.limit:
        todo = todo[:args.limit]
    print(f"{len(todo)} file(s) to check")

    ensure_image()
    roots = sorted({env["MEDIA_ROOT"], env.get("MOVIES_ROOT") or env["MEDIA_ROOT"]})
    subprocess.run(["docker", "rm", "-f", HELPER], capture_output=True)
    run = ["docker", "run", "-d", "--name", HELPER, "--user", f"{env.get('PUID', '1000')}:{env.get('PGID', '1000')}",
           "--entrypoint", "sleep"]
    for r in roots:
        run += ["-v", f"{r}:{r}"]
    subprocess.run(run + [IMAGE, "infinity"], check=True, capture_output=True)
    changed, clean, failed = 0, 0, []
    try:
        for n, (item_id, path, streams) in enumerate(todo, 1):
            tracks, err = None, ""
            for _attempt in range(3):   # the first exec can race the helper's start
                ident = subprocess.run(["docker", "exec", HELPER, "mkvmerge", "-J", path],
                                       capture_output=True, timeout=300)
                # A track name in a legacy encoding comes through as raw bytes and
                # control characters, which is not valid JSON; only the flags matter here.
                out = CONTROL.sub("", ident.stdout.decode("utf-8", errors="replace"))
                err = ident.stderr.decode("utf-8", errors="replace").strip()
                try:
                    tracks = json.loads(out).get("tracks", [])
                    break
                except ValueError:
                    time.sleep(2)
            edits = plan(tracks) if tracks is not None else plan_from_jellyfin(streams)
            if not edits:
                clean += 1
                continue
            if args.dry_run:
                print(f"  {Path(path).name}: " + ", ".join(f"track {num} default={int(v)}" for num, v in edits))
                changed += 1
                continue
            cmd = ["docker", "exec", HELPER, "mkvpropedit", "-q", path]
            for num, v in edits:
                cmd += ["--edit", f"track:{num}", "--set", f"flag-default={int(v)}"]
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if p.returncode not in (0, 1):   # 1 = warnings only
                failed.append(f"{Path(path).name}: {(p.stdout + p.stderr).strip()[-200:]}")
                continue
            changed += 1
            try:
                jf(env, f"/Items/{item_id}/Refresh?MetadataRefreshMode=Default&ImageRefreshMode=None", "POST")
            except OSError:
                pass
            if n % 50 == 0:
                print(f"  {n}/{len(todo)}")
    finally:
        subprocess.run(["docker", "rm", "-f", HELPER], capture_output=True)
    print(f"done: {changed} {'would change' if args.dry_run else 'changed'}, {clean} already right, {len(failed)} failed")
    for f in failed[:20]:
        print("  FAILED", f)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
