"""
The game fetcher: the Sonarr-shaped piece the games side of this stack never had.

GG Requestz (compose.yaml) is where people ask for a game; its outbound webhook lands
here (POST /hooks/game-request). From then on:

  1. search   -- one Prowlarr search across every indexer, ranked by rank() for the
                 requested platform. Runs as soon as a request arrives, so the results
                 are waiting when the admin opens /games from the push.
  2. grab     -- the admin taps a result. Its .torrent (or magnet) goes to the same
                 seedbox client Sonarr/Radarr would have used for that indexer: the
                 private tracker to qBittorrent with its seed rules, everything else to
                 Transmission. Either way into a folder rclone-sync.py already mirrors.
  3. import   -- tick() (every poll) notices the download has finished AND been synced
                 home, checks it (import_download), copies the ROM(s) into RomM's
                 library under roms/<platform>/, queues a RomM scan of that platform,
                 and pushes "ready".
  4. cleanup  -- once the seedbox client has stopped the torrent at its seed target,
                 tick() removes it with its data; the sync mirrors that home. The copy in
                 RomM's library is separate and stays. (seedbox-cleanup.py only removes
                 torrents Sonarr/Radarr imported, so it never touches these.)

Picking the right result is the hard part, not any of the plumbing: game releases are
named every which way, and a title search for an old console game turns up PC ports,
remakes, soundtracks, guides, whole-system ROM sets and "ROMs + emulator" bundles. So
nothing is grabbed without a person choosing, and rank() is there to put the likely
single-game, right-platform release on top and label everything else for what it is.

Safety mirrors extract_actions.py: a download containing anything executable is refused
outright (not just left out of the copy), archives are listed before anything is copied,
and only files with the platform's own extensions (or a .zip/.7z holding them) ever reach
the library.
"""

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import unicodedata
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import notify
from .actions import extract_actions as ea
from .clients import romm
from .clients.base import SourceError
from .clients.prowlarr import ProwlarrClient
from .clients.qbittorrent import QbittorrentClient, normalize_state as qbt_state
from .clients.transmission import TransmissionClient, normalize_state as tr_state
from .models import utcnow_iso

log = logging.getLogger("dashboard.games")

# Prowlarr categories searched: Console (1000s), PC (4000s, where a lot of ROM uploads
# get filed) and Other. Movies, TV, audio, books and XXX are never asked for, which is
# what keeps "Sonic the Hedgehog 2" from being a page of film releases.
SEARCH_CATEGORIES = (1000, 4000, 8000)
MAX_RESULTS = 12
MAX_FILES = 6          # more ROM files than this in one download = a collection; ask first
ARCHIVE_EXTS = {".zip", ".7z"}
SIDE_EXTS = {".txt", ".nfo", ".sfv", ".md5", ".sha1", ".jpg", ".jpeg", ".png", ".gif", ".pdf", ".html", ".htm"}
# extract_actions' list minus disc images, which are what a console game is.
GAME_BLOCKED_EXTS = ea.BLOCKED_EXTS - {".iso", ".img"}
MULTI_FILE_EXTS = {".cue", ".gdi", ".m3u"}   # a game made of several files: keep them in one folder

OPEN = ("new", "grabbed", "needs_review", "failed")

# Folder name (RomM's fs_slug) -> what the platform is called, how releases spell it,
# its ROM extensions, and the largest one game plausibly is (MB, uncompressed). Folder
# names for platforms that do not exist yet are RomM's own slugs, so a new folder is
# recognised by its "new platforms" scan without any config.yml mapping.
PLATFORMS = {
    "nes": ("NES", ["nes", "nintendo entertainment system", "famicom"], {".nes", ".unf", ".fds"}, 2),
    "snes": ("Super Nintendo", ["snes", "super nintendo", "super famicom", "sfc"],
             {".sfc", ".smc", ".fig", ".swc", ".bs"}, 8),
    "n64": ("Nintendo 64", ["n64", "nintendo 64"], {".z64", ".n64", ".v64"}, 128),
    "gb": ("Game Boy", ["gb", "game boy", "gameboy"], {".gb"}, 2),
    "gbc": ("Game Boy Color", ["gbc", "game boy color", "gameboy color"], {".gbc", ".gb"}, 8),
    "gba": ("Game Boy Advance", ["gba", "game boy advance", "gameboy advance"], {".gba"}, 64),
    "nds": ("Nintendo DS", ["nds", "nintendo ds"], {".nds"}, 512),
    "3ds": ("Nintendo 3DS", ["3ds", "nintendo 3ds"], {".3ds", ".cia", ".cci"}, 4096),
    "ngc": ("GameCube", ["gamecube", "game cube", "ngc", "gcn"], {".iso", ".rvz", ".gcm", ".ciso"}, 1500),
    "wii": ("Wii", ["wii"], {".wbfs", ".rvz", ".iso"}, 9000),
    "wiiu": ("Wii U", ["wiiu", "wii u"], {".wua", ".wud", ".wux"}, 30000),
    "psx": ("PlayStation", ["psx", "ps1", "playstation", "psone", "ps one", "playstation 1"],
            {".chd", ".cue", ".bin", ".pbp", ".iso", ".m3u", ".img"}, 3072),
    "ps2": ("PlayStation 2", ["ps2", "playstation 2"], {".iso", ".chd"}, 9000),
    "psp": ("PlayStation Portable", ["psp", "playstation portable"], {".iso", ".cso", ".pbp", ".chd"}, 2048),
    "genesis": ("Genesis / Mega Drive", ["genesis", "mega drive", "megadrive", "sega genesis"],
                {".md", ".gen", ".smd", ".bin"}, 8),
    "sms": ("Master System", ["sms", "master system"], {".sms"}, 2),
    "gamegear": ("Game Gear", ["game gear", "gamegear"], {".gg"}, 2),
    "segacd": ("Sega CD", ["sega cd", "mega cd", "segacd"], {".chd", ".cue", ".bin", ".iso"}, 1024),
    "saturn": ("Saturn", ["saturn", "sega saturn"], {".chd", ".cue", ".bin", ".iso"}, 2048),
    "dc": ("Dreamcast", ["dreamcast"], {".chd", ".gdi", ".cdi"}, 1500),
    "tg16": ("TurboGrafx-16", ["turbografx", "turbografx 16", "pc engine", "tg16"], {".pce"}, 4),
    "atari2600": ("Atari 2600", ["atari 2600"], {".a26", ".bin"}, 1),
    "arcade": ("Arcade", ["mame", "arcade", "fbneo"], set(), 512),
}

# Words in a release title that say "not a ROM for the platform you asked for".
OTHER_SYSTEM = {"pc", "windows", "win", "x64", "x86", "macos", "mac", "linux", "android", "nsw", "switch",
                "nsp", "xci", "ps3", "ps4", "ps5", "xbox", "xbox360", "x360", "xboxone", "repack",
                "fitgirl", "dodi", "elamigos", "gog", "steam", "setup", "crack", "cracked", "dlc", "update"}
MEDIA = {"ost", "soundtrack", "flac", "mp3", "aac", "guide", "pdf", "epub", "sheet", "1080p", "2160p", "720p",
         "bluray", "webrip", "web", "x264", "x265", "h264", "hevc", "remux", "documentary"}
COLLECTION = {"collection", "romset", "romsets", "set", "pack", "complete", "roms", "games", "anthology"}
EMULATOR = {"emulator", "emulators", "emu", "retroarch", "visualboy", "visualboyadvance", "epsxe", "pcsx2",
            "dolphin", "yuzu", "ryujinx", "snes9x", "project64", "mgba", "desmume"}
MODDED = {"hack", "hacked", "translation", "translated", "beta", "proto", "prototype", "demo", "sample"}
NEUTRAL = {"usa", "us", "u", "world", "w", "eu", "europe", "e", "en", "eng", "english", "rom", "zip", "7z",
           "rev", "v1", "v1 0", "v1 1", "nintendo", "sega", "sony", "game", "the", "a", "of", "and"}
STOPWORDS = {"the", "a", "an", "of", "and"}
ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9", "x": "10"}

_lock = threading.Lock()   # grab and tick both move rows between states


# ---------------------------------------------------------------------------
# Matching and ranking (pure functions; tests/test_games.py)
# ---------------------------------------------------------------------------

def norm(text):
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    t = t.replace("'", "").replace("&", " and ")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", t).split())


def _has_phrase(haystack, phrase):
    return f" {phrase} " in f" {haystack} "


def platforms_in(text):
    """Platform slugs a (normalised) text names. A platform whose matching alias is part
    of another matched platform's longer alias is dropped: "game boy advance" names gba,
    not also gb; "wii u" names wiiu, not also wii; "playstation 2" names ps2, not psx."""
    hits = []
    for slug, (_name, aliases, _exts, _mb) in PLATFORMS.items():
        for a in aliases:
            if _has_phrase(text, a):
                hits.append((slug, a))
    keep = set()
    for slug, a in hits:
        if not any(other != slug and a != b and _has_phrase(b, a) for other, b in hits):
            keep.add(slug)
    return keep


def guess_platform(names, available=()):
    """Folder slug for the platform(s) a request names (IGDB's names), preferring one
    that already has a folder in RomM's library."""
    found = []
    for n in names or []:
        for slug in sorted(platforms_in(norm(n))):
            if slug not in found:
                found.append(slug)
    for slug in found:
        if slug in available:
            return slug
    return found[0] if found else None


def _title_matches(title_tokens, rel_tokens):
    rel = set(rel_tokens)
    for t in title_tokens:
        alt = ROMAN.get(t) or next((r for r, d in ROMAN.items() if d == t), None)
        if t not in rel and (alt is None or alt not in rel):
            return False
    return True


def score_release(rel, title, slug):
    """(score, flags) for one Prowlarr result, or None to leave it out entirely."""
    rtitle = norm(rel.get("title", ""))
    rtok = rtitle.split()
    want = [t for t in norm(title).split() if t not in STOPWORDS]
    if not want or not _title_matches(want, rtok):
        return None
    if set(rtok) & MEDIA:
        return None
    score, flags = 0, []
    named = platforms_in(rtitle)
    cat = next((c.get("id") for c in rel.get("categories") or [] if isinstance(c.get("id"), int) and c["id"] < 10000), None)
    if slug and slug in named:
        score += 40
    elif slug and named:
        score -= 35
        flags.append("for " + ", ".join(PLATFORMS[s][0] for s in sorted(named)))
    elif slug:
        flags.append("platform not named")
    if cat and 1000 <= cat < 2000:
        score += 5
    if set(rtok) & OTHER_SYSTEM and not (slug and slug in named):
        score -= 35
        flags.append("PC or other system")
    if set(rtok) & COLLECTION or re.search(r"\b\d+ in 1\b", rtitle):
        score -= 25
        flags.append("collection")
    if set(rtok) & EMULATOR:
        score -= 50
        flags.append("bundles an emulator")
    if set(rtok) & MODDED:
        score -= 15
        flags.append("hack, translation or beta")
    size_mb = (rel.get("size") or 0) / 2 ** 20
    if slug and PLATFORMS.get(slug) and size_mb > PLATFORMS[slug][3] * 1.5 + 1:
        score -= 20
        flags.append("big for one game")
    seeders = rel.get("seeders")
    if seeders is not None:
        if seeders <= 0:
            score -= 30
            flags.append("no seeders")
        else:
            score += min(seeders, 50) / 5
    known = set(want) | set(ROMAN) | set(ROMAN.values()) | NEUTRAL
    for s in named:
        for a in PLATFORMS[s][1]:
            known |= set(a.split())
    extra = [t for t in rtok if t not in known and not t.isdigit()]
    score -= min(len(extra), 10)
    if set(rtok) & {"usa", "us", "u", "world", "en", "eng", "english"}:
        score += 3
    return round(score, 1), flags


def rank(results, title, slug):
    ranked = []
    for rel in results:
        s = score_release(rel, title, slug)
        if s is None:
            continue
        ranked.append({
            "guid": rel.get("guid"), "indexerId": rel.get("indexerId"), "indexer": rel.get("indexer", ""),
            "title": rel.get("title", ""), "size": rel.get("size") or 0, "seeders": rel.get("seeders"),
            "downloadUrl": rel.get("downloadUrl"), "magnetUrl": rel.get("magnetUrl"),
            "score": s[0], "flags": s[1],
        })
    ranked.sort(key=lambda r: (-r["score"], -(r["seeders"] or 0)))
    # One copy per release name: the same upload listed by two indexers is one choice.
    seen, out = set(), []
    for r in ranked:
        key = (norm(r["title"]), r["size"] // 2 ** 20)
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out[:MAX_RESULTS]


# ---------------------------------------------------------------------------
# Torrent identity
# ---------------------------------------------------------------------------

def _bend(b, i):
    """Index just past the bencoded value starting at b[i]."""
    c = b[i:i + 1]
    if c == b"i":
        return b.index(b"e", i) + 1
    if c in (b"l", b"d"):
        i += 1
        while b[i:i + 1] != b"e":
            i = _bend(b, i)
        return i + 1
    colon = b.index(b":", i)
    return colon + 1 + int(b[i:colon])


def infohash_from_torrent(data):
    """SHA-1 of the bencoded info dictionary, exactly as it appears in the file."""
    if data[:1] != b"d":
        raise ValueError("not a torrent file")
    i = 1
    while data[i:i + 1] != b"e":
        kend = _bend(data, i)
        key = data[data.index(b":", i) + 1:kend]
        vend = _bend(data, kend)
        if key == b"info":
            return hashlib.sha1(data[kend:vend]).hexdigest()
        i = vend
    raise ValueError("torrent has no info dictionary")


def infohash_from_magnet(uri):
    for xt in parse_qs(urlsplit(uri).query).get("xt", []):
        if xt.lower().startswith("urn:btih:"):
            h = xt[9:]
            if len(h) == 40:
                return h.lower()
            if len(h) == 32:
                return base64.b32decode(h.upper()).hex()
    raise ValueError("magnet link has no BitTorrent info hash")


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def _row(db, rid):
    r = db.conn.execute("SELECT * FROM game_request WHERE id = ?", (rid,)).fetchone()
    return dict(r) if r else None


def _update(db, rid, **fields):
    fields["updated_at"] = utcnow_iso()
    cols = ", ".join(f"{k} = ?" for k in fields)
    with db.conn:
        db.conn.execute(f"UPDATE game_request SET {cols} WHERE id = ?", (*fields.values(), rid))


def get(db, rid):
    r = _row(db, rid)
    if r:
        r["results"] = json.loads(r["results_json"] or "[]")
        r["platforms"] = json.loads(r["platforms_json"] or "[]")
        r["imported"] = json.loads(r["imported_json"] or "[]")
    return r


def listing(db, include_closed=True):
    rows = db.conn.execute("SELECT id FROM game_request ORDER BY "
                           "CASE WHEN status IN ('done', 'dismissed') THEN 1 ELSE 0 END, id DESC LIMIT 60").fetchall()
    out = [get(db, r["id"]) for r in rows]
    return out if include_closed else [r for r in out if r["status"] in OPEN]


def create(db, title, slug=None, source="manual", source_id=None, igdb_id=None, platforms=(), requested_by=None):
    now = utcnow_iso()
    with db.conn:
        cur = db.conn.execute(
            "INSERT INTO game_request (source, source_id, title, igdb_id, platforms_json, requested_by, "
            "platform_slug, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'new', ?, ?)",
            (source, source_id, title.strip()[:200], igdb_id, json.dumps(list(platforms)), requested_by,
             slug, now, now))
    return cur.lastrowid


def from_webhook(db, payload, available=()):
    """A GG Requestz request event -> row id, or None when it carries no title. A
    re-dispatch of a request already here (re-opened after being fulfilled) starts it
    over rather than adding a second row."""
    data = payload.get("data") or {}
    title = (data.get("game_title") or "").strip()
    if not title:
        return None
    source_id = str(data.get("request_id") or "") or None
    platforms = [str(p) for p in data.get("platforms") or []][:10]
    slug = guess_platform(platforms, available)
    if source_id:
        existing = db.conn.execute("SELECT id, status FROM game_request WHERE source = 'ggrequestz' AND source_id = ?",
                                   (source_id,)).fetchone()
        if existing:
            if existing["status"] in ("done", "dismissed", "failed") or data.get("redispatch"):
                _update(db, existing["id"], status="new", detail=None, results_json=None, info_hash=None,
                        client=None, torrent_name=None, progress=None, release_title=None, imported_json=None,
                        done_at=None, cleaned_at=None, allow_many=0)
            return existing["id"]
    return create(db, title, slug, "ggrequestz", source_id, str(data.get("igdb_id") or "") or None, platforms,
                  f"GG Requestz user {data.get('user_id')}" if data.get("user_id") else None)


def available_platforms(cfg):
    """Existing platform folders first (what RomM already has), then the rest of the
    known table, as (slug, label)."""
    have = []
    if cfg.roms_dir and cfg.roms_dir.is_dir():
        have = sorted(p.name for p in cfg.roms_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
    label = lambda s: PLATFORMS[s][0] if s in PLATFORMS else s   # noqa: E731
    return [(s, label(s)) for s in have] + [(s, label(s) + " (new folder)") for s in PLATFORMS if s not in have]


def valid_slug(cfg, slug):
    return bool(slug) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,40}", slug) is not None and \
        slug in {s for s, _ in available_platforms(cfg)}


# ---------------------------------------------------------------------------
# Search and grab
# ---------------------------------------------------------------------------

def search(cfg, db, rid, slug=None):
    r = _row(db, rid)
    if r is None:
        raise KeyError(rid)
    slug = slug or r["platform_slug"]
    prowlarr = ProwlarrClient(cfg.prowlarr_base, cfg.prowlarr_key)
    results = rank(prowlarr.search(r["title"], SEARCH_CATEGORIES), r["title"], slug)
    _update(db, rid, platform_slug=slug, results_json=json.dumps(results), searched_at=utcnow_iso(),
            detail=None if results else "Nothing matching that title on any indexer.")
    return results


def _clients(cfg):
    if cfg.download_mode != "seedbox":
        raise SourceError("games", "the game fetcher only knows the seedbox download clients")
    return (QbittorrentClient("seedbox", seedbox_host=cfg.seedbox_host, seedbox_basic_auth=cfg.seedbox_basic_auth),
            TransmissionClient(cfg.seedbox_host, cfg.seedbox_basic_auth))


def is_private(cfg, indexer_name):
    return bool(cfg.private_tracker_name) and cfg.private_tracker_name.lower() in (indexer_name or "").lower()


def grab(cfg, db, rid, guid, who="admin"):
    with _lock:
        r = get(db, rid)
        if r is None:
            raise KeyError(rid)
        if r["status"] not in ("new", "needs_review", "failed"):
            raise ValueError("already grabbed")
        if not valid_slug(cfg, r["platform_slug"]):
            raise ValueError("pick a platform first")
        rel = next((x for x in r["results"] if x["guid"] == guid), None)
        if rel is None:
            raise ValueError("that result is no longer in the list; search again")
        kind, payload = ProwlarrClient(cfg.prowlarr_base, cfg.prowlarr_key).fetch_release(rel)
        info_hash = infohash_from_torrent(payload) if kind == "torrent" else infohash_from_magnet(payload)
        qbt, tr = _clients(cfg)
        if is_private(cfg, rel["indexer"]):
            client = "qbittorrent"
            qbt.add(kind, payload, category=cfg.ratio_category,
                    save_path=f"{qbt.default_save_path()}/{cfg.ratio_category}",
                    ratio_limit=cfg.private_seed_ratio, seeding_time_limit=cfg.private_seed_minutes or None)
            t = qbt.get(info_hash)
            name = (t or {}).get("name", "")
        else:
            client = "transmission"
            added_hash, name = tr.add(kind, payload)
            info_hash = added_hash or info_hash
        _update(db, rid, status="grabbed", client=client, info_hash=info_hash, torrent_name=name,
                release_title=rel["title"], indexer=rel["indexer"], size=rel["size"], progress=0.0,
                grabbed_at=utcnow_iso(), detail=None)
        log.info(f"games: {who} grabbed {rel['title']!r} for {r['title']!r} via {client}")


def dismiss(db, rid):
    _update(db, rid, status="dismissed")


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------

class Refused(Exception):
    """Never import this download (unsafe). Distinct from NeedsReview (a person decides)."""


class NeedsReview(Exception):
    pass


def local_path(cfg, client, torrent_name):
    if not torrent_name or Path(torrent_name).name != torrent_name or torrent_name in (".", ".."):
        return None
    root = cfg.staging_root_qbt if client == "qbittorrent" else cfg.staging_root_transmission
    return root / torrent_name


def synced(path, expected_size):
    """True once rclone has brought the whole download home (no .partial left, every
    byte the client reported is on disk)."""
    if path is None or not path.exists():
        return False
    if path.is_file():
        return path.stat().st_size >= (expected_size or 1)
    total = 0
    for root, _dirs, names in os.walk(str(path)):
        for n in names:
            if n.endswith(".partial"):
                return False
            total += os.path.getsize(os.path.join(root, n))
    return total >= (expected_size or 1)


def _files(path):
    if path.is_file():
        return [path]
    out = []
    for root, dirs, names in os.walk(str(path), followlinks=False):
        for n in dirs + names:
            if os.path.islink(os.path.join(root, n)):
                raise Refused(f"it contains a symbolic link ({n})")
        out += [Path(root) / n for n in names]
    return sorted(out)


def plan_import(path, slug, allow_many=False):
    """The files to copy into roms/<slug>/, after every check. Raises Refused or
    NeedsReview with a reason a person can act on."""
    exts = PLATFORMS[slug][2] if slug in PLATFORMS else set()
    files = _files(path)
    bad = [f.name for f in files if ea._ext(f.name) in GAME_BLOCKED_EXTS]
    if bad:
        raise Refused("it contains executable or script files: " + ", ".join(bad[:3]))
    if any(ea._ext(f.name) == ".rar" or re.search(r"\.r\d\d$", f.name.lower()) for f in files):
        raise NeedsReview("it is packed as RAR, which the game fetcher does not unpack")
    roms = [f for f in files if ea._ext(f.name) in exts or ea._ext(f.name) in ARCHIVE_EXTS]
    if not roms:
        others = sorted({ea._ext(f.name) or f.name for f in files if ea._ext(f.name) not in SIDE_EXTS})
        raise NeedsReview(f"no {PLATFORMS.get(slug, (slug,))[0]} ROM in it" + (f" (found {', '.join(others[:5])})" if others else ""))
    if len(roms) > MAX_FILES and not allow_many:
        raise NeedsReview(f"it holds {len(roms)} ROM files, which looks like a collection")
    for f in roms:
        if ea._ext(f.name) in ARCHIVE_EXTS:
            want = exts if exts else None
            insp = ea.inspect_archive(f, blocked_exts=GAME_BLOCKED_EXTS,
                                      want_exts=want if want else {".__any__"})
            if insp.verdict == ea.UNSAFE:
                raise Refused(f"{f.name}: {insp.reason}")
            if insp.verdict == ea.RETRY:
                raise NeedsReview(f"{f.name}: {insp.reason}")
            if insp.verdict == ea.SKIP and exts:
                raise NeedsReview(f"{f.name} has no {PLATFORMS[slug][0]} ROM inside")
    return roms


def copy_into_library(roms, dest_dir, group_name):
    """Copy (never move: the staging copy belongs to rclone's mirror until the seedbox
    lets go of it) through a temporary name, so RomM never scans a half-written file.
    Multi-file games (a .cue and its .bins) go into one folder of their own."""
    if any(ea._ext(f.name) in MULTI_FILE_EXTS for f in roms):
        dest_dir = dest_dir / group_name
    dest_dir.mkdir(parents=True, exist_ok=True)
    copied = []
    for f in roms:
        target = dest_dir / f.name
        if target.exists():
            if target.stat().st_size == f.stat().st_size:
                copied.append(str(target))
                continue
            raise NeedsReview(f"a different {f.name} is already in the library")
        tmp = dest_dir / f".{f.name}.part"
        shutil.copyfile(str(f), str(tmp))
        os.replace(str(tmp), str(target))
        copied.append(str(target))
    return copied


def _push(cfg, title, message, rid=None):
    notify.notify_ntfy(cfg.ntfy_server, cfg.ntfy_topic, title, message, token=cfg.ntfy_token,
                       click=f"{cfg.public_url}/games" + (f"#g{rid}" if rid else "") if cfg.public_url else None)


def _import(cfg, db, r):
    path = local_path(cfg, r["client"], r["torrent_name"])
    _update(db, r["id"], status="importing", detail="Copying into RomM's library")
    try:
        roms = plan_import(path, r["platform_slug"], bool(r["allow_many"]))
        copied = copy_into_library(roms, cfg.roms_dir / r["platform_slug"], path.stem if path.is_file() else path.name)
    except Refused as e:
        _update(db, r["id"], status="failed", detail=f"Refused: {e}. Nothing was copied.")
        _push(cfg, f"Game not imported: {r['title']}", f"Refused: {e}.", r["id"])
        return
    except NeedsReview as e:
        _update(db, r["id"], status="needs_review", detail=str(e)[:300])
        _push(cfg, f"Game needs a look: {r['title']}", str(e), r["id"])
        return
    note = ""
    if cfg.romm_token:
        try:
            romm.scan_platform(cfg.romm_base, cfg.romm_token, r["platform_slug"])
        except SourceError as e:
            note = f" RomM scan could not be started ({e.original})."
    else:
        note = " Scan the platform in RomM to see it (ROMM_API_TOKEN is not set)."
    names = [Path(c).name for c in copied]
    _update(db, r["id"], status="done", done_at=utcnow_iso(), imported_json=json.dumps(copied),
            detail=f"{len(copied)} file(s) in roms/{r['platform_slug']}/.{note}")
    _push(cfg, f"Ready in RomM: {r['title']}", f"{', '.join(names[:3])} in {r['platform_slug']}.{note}", r["id"])
    log.info(f"games: imported {r['title']!r}: {copied}")


# ---------------------------------------------------------------------------
# tick: called from the poller
# ---------------------------------------------------------------------------

def _torrent_state(client_obj, client, info_hash):
    """(state, progress, name, size) or None when the client no longer has it."""
    t = client_obj.get(info_hash)
    if not t:
        return None
    if client == "qbittorrent":
        return qbt_state(t.get("state")), float(t.get("progress") or 0), t.get("name", ""), t.get("size") or 0
    return (tr_state(t.get("status"), t.get("isFinished")), float(t.get("percentDone") or 0), t.get("name", ""),
            t.get("sizeWhenDone") or 0)


def active(db):
    return db.conn.execute("SELECT COUNT(*) FROM game_request WHERE status IN ('grabbed', 'importing') "
                           "OR (status = 'done' AND cleaned_at IS NULL AND info_hash IS NOT NULL)").fetchone()[0]


def tick(cfg, db):
    if not active(db):
        return
    with _lock:
        qbt, tr = _clients(cfg)
        rows = [dict(r) for r in db.conn.execute(
            "SELECT * FROM game_request WHERE status IN ('grabbed', 'importing') "
            "OR (status = 'done' AND cleaned_at IS NULL AND info_hash IS NOT NULL)")]
        for r in rows:
            c = qbt if r["client"] == "qbittorrent" else tr
            try:
                st = _torrent_state(c, r["client"], r["info_hash"])
            except SourceError as e:
                log.warning(f"games: {r['title']!r}: {e}")
                continue
            if r["status"] == "done":
                # Cleanup: gone already, or stopped at its seed target -> remove with data.
                if st is None or st[0] == "complete_paused":
                    try:
                        if st is not None:
                            c.remove(r["info_hash"], delete_data=True)
                        _update(db, r["id"], cleaned_at=utcnow_iso())
                        log.info(f"games: removed {r['release_title']!r} from the seedbox after seeding")
                    except SourceError as e:
                        log.warning(f"games: cleanup of {r['title']!r} failed: {e}")
                continue
            if st is None:
                _update(db, r["id"], status="failed", detail="The torrent was removed from the seedbox before it finished.")
                continue
            state, progress, name, size = st
            changes = {}
            if name and name != r["torrent_name"]:
                changes["torrent_name"] = r["torrent_name"] = name
            if size and size != r["size"]:
                changes["size"] = r["size"] = size
            if progress != r["progress"]:
                changes["progress"] = progress
            if progress < 1.0:
                changes["detail"] = "Downloading on the seedbox"
            elif not synced(local_path(cfg, r["client"], r["torrent_name"]), r["size"]):
                changes["detail"] = "Downloaded; waiting for the sync to bring it home"
            if changes:
                _update(db, r["id"], **changes)
            if progress >= 1.0 and synced(local_path(cfg, r["client"], r["torrent_name"]), r["size"]):
                try:
                    _import(cfg, db, r)
                except OSError as e:
                    _update(db, r["id"], status="grabbed", detail=f"Copy failed, will retry: {e}")
                    log.warning(f"games: copy of {r['title']!r} failed: {e}")


def handle_new_request(cfg, db, rid):
    """Background work for a request that just arrived: search, then one push that says
    what was found. Never raises."""
    r = _row(db, rid)
    try:
        results = search(cfg, db, rid)
        best = results[0] if results else None
        if best:
            msg = f"{len(results)} results. Top: {best['title']}" + (f" ({', '.join(best['flags'])})" if best["flags"] else "")
        else:
            msg = "No results on any indexer."
    except Exception as e:   # noqa: BLE001 -- a failed search must not lose the request
        log.warning(f"games: search for {r['title']!r} failed: {e}")
        msg = "The search failed; open the Games page to retry."
    if not r["platform_slug"]:
        msg += " Pick a platform first."
    _push(cfg, f"Game request: {r['title']}", msg, rid)
