"""
Deletes torrents on the seedbox once they're BOTH (a) done seeding -- paused/stopped
at their configured ratio or seed-time target, meaning the client itself decided the
obligation is met, not a manual pause -- and (b) already imported into the local
library by Sonarr/Radarr (confirmed via history, not by guessing from local disk
state). Only ever deletes on the seedbox itself; the local downloads/seedbox* staging
mirror is left to the existing rclone sync task to clean up on its own next run,
since `rclone sync` already removes local files no longer present at the source.

This is deliberately NOT done via qBittorrent's/Transmission's own "delete on limit"
action -- Sonarr refuses to add a download client configured that way, and even if it
didn't, there's a real race: the seedbox could delete a file before rclone's next sync
cycle ever pulled it down, losing it permanently. Checking "already imported" first
removes that race entirely, since the library's hardlinked copy is independent of
whatever happens to the seedbox/staging copies afterward.

Run via pythonw.exe as the scheduled task action -- pythonw has no console, so nothing
printed to stdout/stderr is ever seen and an uncaught exception vanishes silently.
Everything that matters is logged to LOG_PATH instead, and main() is wrapped so a
failure still exits non-zero (visible in Task Scheduler's Last Run Result) rather than
silently reporting success.
"""

import logging
import logging.handlers
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path

import requests
from dotenv import dotenv_values

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"

_env = dotenv_values(ENV_PATH)
_CONFIG_ROOT = Path(_env["CONFIG_ROOT"])
SONARR_CONFIG = _CONFIG_ROOT / "sonarr" / "config.xml"
RADARR_CONFIG = _CONFIG_ROOT / "radarr" / "config.xml"
LOG_PATH = _CONFIG_ROOT / "seedbox-cleanup.log"
# Same *_BASE_URL override provision.py and dashboard/config.py honour: localhost is
# right when this runs as a host process (Windows), the service name when it runs
# inside the dashboard container (NAS) -- see .env.example's NAS block.
SONARR_BASE = _env.get("SONARR_BASE_URL") or "http://localhost:8989"
RADARR_BASE = _env.get("RADARR_BASE_URL") or "http://localhost:7878"
HISTORY_PAGE_SIZE = 250
REQUEST_TIMEOUT = 60
TRANSMISSION_HANDSHAKE_ATTEMPTS = 3

DRY_RUN = "--dry-run" in sys.argv

log = logging.getLogger("seedbox-cleanup")


def setup_logging():
    log.setLevel(logging.INFO)
    handler = logging.handlers.RotatingFileHandler(
        LOG_PATH, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.addHandler(logging.StreamHandler(sys.stdout))


def read_api_key(config_path):
    return ET.parse(config_path).getroot().find("ApiKey").text


class Config:
    def __init__(self):
        env = dotenv_values(ENV_PATH)
        self.seedbox_host = urllib.parse.urlparse(env["SEEDBOX_URL"]).netloc
        self.basic_auth = env["SEEDBOX_BASIC_AUTH"]
        self.ratio_category = env.get("RATIO_CATEGORY", "ratio")
        self.sonarr_key = read_api_key(SONARR_CONFIG)
        self.radarr_key = read_api_key(RADARR_CONFIG)


def qbt_get_torrents(cfg, category):
    r = requests.get(
        f"https://{cfg.seedbox_host}/qbittorrent/api/v2/torrents/info",
        params={"category": category},
        headers={"Authorization": f"Basic {cfg.basic_auth}"},
        timeout=REQUEST_TIMEOUT,
    )
    r.raise_for_status()
    return r.json()


def qbt_delete_torrent(cfg, hash_):
    # Form body, not query string: the seedbox's qBittorrent answers 400 Bad Request to
    # POST parameters in the URL. Seen live from 2026-12-01: every run died on its first
    # delete, and ~670 GB of finished torrents piled up on the seedbox.
    r = requests.post(
        f"https://{cfg.seedbox_host}/qbittorrent/api/v2/torrents/delete",
        data={"hashes": hash_, "deleteFiles": "true"},
        headers={"Authorization": f"Basic {cfg.basic_auth}"},
        timeout=REQUEST_TIMEOUT,
    )
    r.raise_for_status()


def transmission_request(cfg, payload, session=None):
    session = session or requests.Session()
    headers = {"Authorization": f"Basic {cfg.basic_auth}"}
    url = f"https://{cfg.seedbox_host}/rpc"
    for attempt in range(TRANSMISSION_HANDSHAKE_ATTEMPTS):
        r = session.post(url, json=payload, headers=headers, timeout=REQUEST_TIMEOUT)
        if r.status_code == 409:
            headers["X-Transmission-Session-Id"] = r.headers["X-Transmission-Session-Id"]
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"Transmission RPC handshake didn't settle after {TRANSMISSION_HANDSHAKE_ATTEMPTS} attempts")


def transmission_get_torrents(cfg):
    resp = transmission_request(cfg, {
        "method": "torrent-get",
        "arguments": {"fields": ["id", "hashString", "name", "status", "uploadRatio", "seedRatioLimit"]},
    })
    return resp["arguments"]["torrents"]


def transmission_delete_torrent(cfg, id_):
    transmission_request(cfg, {
        "method": "torrent-remove",
        "arguments": {"ids": [id_], "delete-local-data": True},
    })


def fetch_imported_hashes(base_url, api_key):
    r = requests.get(
        f"{base_url}/api/v3/history",
        params={"pageSize": HISTORY_PAGE_SIZE, "sortKey": "date", "sortDirection": "descending"},
        headers={"X-Api-Key": api_key},
        timeout=REQUEST_TIMEOUT,
    )
    r.raise_for_status()
    return {
        rec["downloadId"].lower()
        for rec in r.json().get("records", [])
        if rec.get("eventType") == "downloadFolderImported" and rec.get("downloadId")
    }


def imported_by_download_id(base_url, api_key, hash_):
    """Has this one torrent been imported, at any time? Sonarr/Radarr filter history by
    downloadId exactly as they stored it, which is the infohash in UPPERCASE (a
    lowercase query matches nothing)."""
    r = requests.get(
        f"{base_url}/api/v3/history",
        params={"downloadId": hash_.upper(), "pageSize": 1000},
        headers={"X-Api-Key": api_key},
        timeout=REQUEST_TIMEOUT,
    )
    r.raise_for_status()
    return any(rec.get("eventType") == "downloadFolderImported" for rec in r.json().get("records", []))


class ImportCheck:
    """hash -> imported? The recent-history window answers most torrents in one call per
    app; anything older (a season pack imported weeks ago that only now reached its seed
    target) is looked up by its own downloadId. Without that fallback such torrents were
    never cleaned up at all."""

    def __init__(self, apps):
        self.apps = apps   # [(base_url, api_key)]
        self.recent = set()
        for base, key in apps:
            self.recent |= fetch_imported_hashes(base, key)
        self._cache = {}

    def __call__(self, hash_):
        h = hash_.lower()
        if h in self.recent:
            return True
        if h not in self._cache:
            self._cache[h] = any(imported_by_download_id(base, key, h) for base, key in self.apps)
        return self._cache[h]


def _delete(client, name, h, fn, failures):
    log.info(f"{client}: DELETE '{name}' (hash {h}) -- stopped at seed target, confirmed imported")
    if DRY_RUN:
        return
    try:
        fn()
    except Exception as e:   # one bad torrent must not block every other one
        log.error(f"{client}: delete of '{name}' (hash {h}) failed: {e}")
        failures.append(name)


def cleanup_qbittorrent(cfg, is_imported, failures):
    for t in qbt_get_torrents(cfg, cfg.ratio_category):
        # qBittorrent 5 renamed pausedUP to stoppedUP; accept both.
        if t["state"] not in ("pausedUP", "stoppedUP"):
            continue
        h = t["hash"].lower()
        name = t["name"]
        if is_imported(h):
            _delete("qBittorrent", name, h, lambda: qbt_delete_torrent(cfg, t["hash"]), failures)
        else:
            log.info(f"qBittorrent: skip '{name}' (hash {h}) -- paused at seed target but not yet confirmed imported")


def cleanup_transmission(cfg, is_imported, failures):
    for t in transmission_get_torrents(cfg):
        if t["status"] != 0:  # 0 = stopped; assumes nothing here is manually paused by hand
            continue
        h = t["hashString"].lower()
        name = t["name"]
        if is_imported(h):
            _delete("Transmission", name, h, lambda: transmission_delete_torrent(cfg, t["id"]), failures)
        else:
            log.info(f"Transmission: skip '{name}' (hash {h}) -- stopped but not yet confirmed imported")


def main():
    cfg = Config()
    is_imported = ImportCheck([(SONARR_BASE, cfg.sonarr_key), (RADARR_BASE, cfg.radarr_key)])
    failures = []
    cleanup_qbittorrent(cfg, is_imported, failures)
    cleanup_transmission(cfg, is_imported, failures)
    if failures:
        raise RuntimeError(f"{len(failures)} delete(s) failed: {', '.join(failures[:5])}")


if __name__ == "__main__":
    setup_logging()
    try:
        main()
    except Exception:
        log.exception("seedbox-cleanup failed")
        sys.exit(1)
