"""
RomM client -- the one call the game fetcher needs: queue a quick scan of one platform
folder after a game has been copied into it. Needs a RomM Client API Token with the
tasks.run scope (ROMM_API_TOKEN). The filesystem watcher cannot be relied on for this:
on the Linux PC the library is an NFS mount, which delivers no inotify events.
"""

import requests

from .base import SourceError


def scan_platform(base, token, fs_slug):
    try:
        r = requests.post(f"{base}/api/tasks/scan", headers={"Authorization": f"Bearer {token}"},
                          json={"type": "quick", "platform_fs_slugs": [fs_slug]}, timeout=30)
        r.raise_for_status()
        return r.json() if r.content else {}
    except (requests.RequestException, ValueError) as e:
        raise SourceError("romm", e) from e
