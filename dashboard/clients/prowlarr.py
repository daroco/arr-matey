"""
Prowlarr client: the indexer resync this dashboard has always needed (lifting
scripts/provision.py's exact command-poll loop), plus the two calls the game fetcher
(dashboard/games.py) uses -- an interactive search across every indexer, and fetching a
result's .torrent through Prowlarr's own download proxy.
"""

import time
from urllib.parse import urlsplit

import requests

from .base import arr_api, SourceError

SEARCH_TIMEOUT = 90


class ProwlarrClient:
    def __init__(self, base, key):
        self.base = base
        self.key = key

    def trigger_app_indexer_sync(self, deadline_seconds=30):
        try:
            cmd = arr_api(self.base, self.key, "POST", "/api/v1/command", json={"name": "ApplicationIndexerSync"})
            command_id = cmd["id"]
            deadline = time.monotonic() + deadline_seconds
            while time.monotonic() < deadline:
                status = arr_api(self.base, self.key, "GET", f"/api/v1/command/{command_id}")
                if status["status"] in ("completed", "failed"):
                    return status["status"] == "completed", status
                time.sleep(1)
            return False, {"status": "timed_out"}
        except Exception as e:
            raise SourceError("prowlarr", e) from e

    def search(self, query, categories=()):
        """Every enabled indexer at once; Prowlarr's own release dicts."""
        params = [("query", query), ("type", "search"), ("limit", 100)] + [("categories", c) for c in categories]
        try:
            r = requests.get(f"{self.base}/api/v1/search", params=params,
                             headers={"X-Api-Key": self.key}, timeout=SEARCH_TIMEOUT)
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as e:
            raise SourceError("prowlarr", e) from e

    def indexers(self):
        try:
            return arr_api(self.base, self.key, "GET", "/api/v1/indexer")
        except Exception as e:
            raise SourceError("prowlarr", e) from e

    def fetch_release(self, release):
        """("magnet", uri) or ("torrent", bytes) for a search result.

        downloadUrl points at Prowlarr's proxy, but with the host Prowlarr believes it
        has (often localhost), so only its path and query are kept and re-aimed at the
        base this dashboard reaches Prowlarr by. The proxy answers either with the
        .torrent itself or with a redirect to a magnet link."""
        if release.get("magnetUrl", "").startswith("magnet:") and not release.get("downloadUrl"):
            return "magnet", release["magnetUrl"]
        url = release.get("downloadUrl") or release.get("magnetUrl")
        if not url:
            raise SourceError("prowlarr", "the result has no download link")
        if url.startswith("magnet:"):
            return "magnet", url
        parts = urlsplit(url)
        url = f"{self.base}{parts.path}" + (f"?{parts.query}" if parts.query else "")
        try:
            r = requests.get(url, headers={"X-Api-Key": self.key}, timeout=60, allow_redirects=False)
            if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
                loc = r.headers.get("Location", "")
                if loc.startswith("magnet:"):
                    return "magnet", loc
                r = requests.get(loc, timeout=60)
            r.raise_for_status()
        except requests.RequestException as e:
            raise SourceError("prowlarr", e) from e
        if not r.content.startswith(b"d"):
            raise SourceError("prowlarr", "the download link did not return a .torrent file")
        return "torrent", r.content
