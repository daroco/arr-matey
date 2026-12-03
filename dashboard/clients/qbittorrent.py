"""
qBittorrent client, mode-aware:
  - seedbox mode: Basic Auth straight to the seedbox's own reverse proxy
    (https://{SEEDBOX_HOST}/qbittorrent/...), same as scripts/seedbox-cleanup.py and
    scripts/provision.py already do -- the Caddy :8090 shim exists only because
    Sonarr/Radarr's download-client *types* have no Basic Auth field; this dashboard's
    own Python code can set the header itself, so the shim isn't needed here.
  - local mode: the linuxserver/qbittorrent container needs a real cookie login
    (POST /api/v2/auth/login), reachable directly at localhost:8080 from the host.

state_raw values and their meaning, confirmed against this stack's live seedbox during
Phase 0 (not assumed from generic docs): "stalledUP" = complete, seeding, currently no
peer demand (idle, NOT a stall in the "something's wrong" sense); "pausedUP" = complete
AND stopped because a ratio/time limit was hit (or a manual pause -- indistinguishable
via this field alone, same caveat scripts/seedbox-cleanup.py already documents);
"uploading" = complete, actively seeding to a connected peer. rules.py's suppressor
rule must only fire on pausedUP, not stalledUP/uploading, or it will flag ordinary
healthy seeding as a stall.
"""

import requests

from .base import SourceError

STATE_MAP = {
    "uploading": "seeding",
    "stalledUP": "seeding",
    "pausedUP": "complete_paused",
    "stoppedUP": "complete_paused",  # qBittorrent 5 name for pausedUP
    "queuedUP": "seeding",
    "checkingUP": "seeding",
    "forcedUP": "seeding",
    "downloading": "downloading",
    "stalledDL": "downloading",
    "metaDL": "downloading",
    "queuedDL": "downloading",
    "checkingDL": "downloading",
    "forcedDL": "downloading",
    "allocating": "downloading",
    "error": "error",
    "missingFiles": "error",
    "pausedDL": "complete_paused",
    "stoppedDL": "complete_paused",  # qBittorrent 5 name for pausedDL
}


def normalize_state(state_raw):
    return STATE_MAP.get(state_raw, "unknown")


class QbittorrentClient:
    def __init__(self, mode, seedbox_host=None, seedbox_basic_auth=None, local_base=None, local_user=None, local_pass=None):
        self.mode = mode
        self._session = requests.Session()
        if mode == "seedbox":
            self.base = f"https://{seedbox_host}/qbittorrent"
            self._session.headers["Authorization"] = f"Basic {seedbox_basic_auth}"
        else:
            self.base = local_base
            self._local_user = local_user
            self._local_pass = local_pass
            self._logged_in = False

    def _ensure_local_login(self):
        if self.mode != "local" or self._logged_in:
            return
        r = self._session.post(
            f"{self.base}/api/v2/auth/login",
            data={"username": self._local_user, "password": self._local_pass},
            timeout=15,
        )
        r.raise_for_status()
        if r.text.strip() != "Ok.":
            raise SourceError("qbittorrent", f"login rejected: {r.text[:100]}")
        self._logged_in = True

    # --- used by the game fetcher (dashboard/games.py) ---

    def _call(self, method, path, **kwargs):
        try:
            self._ensure_local_login()
            r = self._session.request(method, f"{self.base}/api/v2/{path}", timeout=30, **kwargs)
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            raise SourceError("qbittorrent", e) from e

    def default_save_path(self):
        return self._call("GET", "app/preferences").json()["save_path"].rstrip("/")

    def add(self, kind, payload, category, save_path, ratio_limit=None, seeding_time_limit=None, tags="games"):
        """Add with an explicit save path (automatic torrent management off), so the
        download lands in the folder rclone-sync.py mirrors whatever the category's own
        settings say. Share limits are set per torrent the way Sonarr/Radarr do for the
        private tracker (provision.py's seedCriteria)."""
        data = {"category": category, "savepath": save_path, "autoTMM": "false", "tags": tags}
        if ratio_limit is not None:
            data["ratioLimit"] = str(ratio_limit)
        if seeding_time_limit is not None:
            data["seedingTimeLimit"] = str(seeding_time_limit)
        if kind == "torrent":
            r = self._call("POST", "torrents/add", data=data,
                           files={"torrents": ("game.torrent", payload, "application/x-bittorrent")})
        else:
            data["urls"] = payload
            r = self._call("POST", "torrents/add", data=data)
        if r.text.strip() not in ("Ok.", ""):
            raise SourceError("qbittorrent", f"add refused: {r.text[:100]}")

    def get(self, info_hash):
        found = self._call("GET", "torrents/info", params={"hashes": info_hash}).json()
        return found[0] if found else None

    def remove(self, info_hash, delete_data=True):
        self._call("POST", "torrents/delete", data={"hashes": info_hash,
                                                   "deleteFiles": "true" if delete_data else "false"})

    def torrents(self, category=None):
        try:
            self._ensure_local_login()
            params = {}
            if category:
                params["category"] = category
            r = self._session.get(f"{self.base}/api/v2/torrents/info", params=params, timeout=20)
            r.raise_for_status()
            return r.json()
        except requests.RequestException as e:
            raise SourceError("qbittorrent", e) from e
