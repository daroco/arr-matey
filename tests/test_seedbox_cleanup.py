"""scripts/seedbox-cleanup.py: qBittorrent deletes go in the form body, imports older than
the recent-history window are still found, and one failed delete doesn't stop the rest.
Every HTTP call is faked."""
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent


def load():
    """The script reads .env at import time; point it at a throwaway one."""
    tmp = tempfile.mkdtemp()
    env = Path(tmp) / ".env"
    env.write_text(f"CONFIG_ROOT={tmp}\nSEEDBOX_URL=https://box.example\nSEEDBOX_BASIC_AUTH=x\n")
    spec = importlib.util.spec_from_file_location("seedbox_cleanup_under_test", REPO / "scripts" / "seedbox-cleanup.py")
    mod = importlib.util.module_from_spec(spec)
    with mock.patch("dotenv.dotenv_values", return_value={"CONFIG_ROOT": tmp}):
        spec.loader.exec_module(mod)
    return mod


class Resp:
    def __init__(self, payload=None, status=200):
        self._p, self.status_code = payload, status

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class Cfg:
    seedbox_host = "box.example"
    basic_auth = "x"
    ratio_category = "ratio"


class SeedboxCleanupTests(unittest.TestCase):
    def setUp(self):
        self.m = load()
        self.m.DRY_RUN = False

    def test_qbt_delete_sends_form_body_not_query(self):
        with mock.patch.object(self.m.requests, "post", return_value=Resp()) as post:
            self.m.qbt_delete_torrent(Cfg(), "ABC")
        kwargs = post.call_args.kwargs
        self.assertEqual(kwargs["data"], {"hashes": "ABC", "deleteFiles": "true"})
        self.assertNotIn("params", kwargs)

    def test_old_import_found_by_download_id_in_uppercase(self):
        seen = []

        def get(url, params=None, **_):
            if "downloadId" in (params or {}):
                seen.append(params["downloadId"])
                return Resp({"records": [{"eventType": "grabbed"}, {"eventType": "downloadFolderImported"}]})
            return Resp({"records": []})   # recent window: nothing

        with mock.patch.object(self.m.requests, "get", side_effect=get):
            check = self.m.ImportCheck([("http://sonarr", "k")])
            self.assertTrue(check("abcdef"))
        self.assertEqual(seen, ["ABCDEF"])

    def test_never_imported_is_not_deleted(self):
        with mock.patch.object(self.m.requests, "get", return_value=Resp({"records": [{"eventType": "grabbed"}]})):
            check = self.m.ImportCheck([("http://sonarr", "k")])
            self.assertFalse(check("abcdef"))

    def test_one_failed_delete_does_not_stop_the_rest(self):
        torrents = [{"hash": h, "name": h, "state": "stoppedUP"} for h in ("aa", "bb", "cc")]
        deleted = []

        def delete(cfg, h):
            if h == "aa":
                raise RuntimeError("400")
            deleted.append(h)

        failures = []
        with mock.patch.object(self.m, "qbt_get_torrents", return_value=torrents), \
                mock.patch.object(self.m, "qbt_delete_torrent", side_effect=delete):
            self.m.cleanup_qbittorrent(Cfg(), lambda h: True, failures)
        self.assertEqual(deleted, ["bb", "cc"])
        self.assertEqual(failures, ["aa"])

    def test_still_seeding_is_left_alone(self):
        torrents = [{"hash": "aa", "name": "aa", "state": "uploading"}]
        with mock.patch.object(self.m, "qbt_get_torrents", return_value=torrents), \
                mock.patch.object(self.m, "qbt_delete_torrent") as d:
            self.m.cleanup_qbittorrent(Cfg(), lambda h: True, [])
        d.assert_not_called()


if __name__ == "__main__":
    unittest.main()
