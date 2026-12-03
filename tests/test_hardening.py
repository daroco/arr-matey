"""Dashboard hardening and the sync's protection of extracted files.

    python -m unittest discover -s tests -v
"""
import importlib.util
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from dashboard import auth as auth_mod  # noqa: E402
from dashboard.clients import jellyfin  # noqa: E402
from dashboard.models import utcnow_iso  # noqa: E402


class CookieTests(unittest.TestCase):
    def test_garbage_cookie_is_signed_out_not_an_error(self):
        st = auth_mod.AuthState(SimpleNamespace(conn=sqlite3.connect(":memory:")), SimpleNamespace(), "secret")
        for junk in ("eyJhIjoxfQ.x.y", "abc", "a.b", "%%%"):
            self.assertIsNone(st._unsign(junk))


class StandingTests(unittest.TestCase):
    """A session's rights follow Jellyfin, not the moment of login."""

    def setUp(self):
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE session (token TEXT PRIMARY KEY, jellyfin_user_id TEXT, username TEXT, "
                     "is_admin INTEGER, created_at TEXT, expires_at TEXT)")
        conn.execute("INSERT INTO session VALUES ('tok', 'u1', 'alice', 1, ?, '9999-01-01T00:00:00+00:00')",
                     (utcnow_iso(),))
        self.cfg = SimpleNamespace(jellyfin_api_key="k", jellyfin_base="http://jf")
        self.auth = auth_mod.AuthState(SimpleNamespace(conn=conn), self.cfg, "secret")
        self.cookie = self.auth.serializer.dumps("tok")
        self.conn = conn

    def session(self, standing):
        self.auth._standing.clear()
        with mock.patch.object(auth_mod, "user_standing", **standing):
            return self.auth.session_for(self.cookie)

    def test_still_admin(self):
        self.assertEqual(self.session({"return_value": "admin"})["is_admin"], 1)

    def test_demoted_admin_loses_admin_at_once(self):
        self.assertEqual(self.session({"return_value": "user"})["is_admin"], 0)

    def test_disabled_or_deleted_account_is_signed_out(self):
        self.assertIsNone(self.session({"return_value": "gone"}))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM session").fetchone()[0], 0)

    def test_unreachable_jellyfin_keeps_the_login_time_answer(self):
        self.assertEqual(self.session({"side_effect": OSError("down")})["is_admin"], 1)

    def test_no_api_key_keeps_the_login_time_answer(self):
        self.cfg.jellyfin_api_key = ""
        with mock.patch.object(auth_mod, "user_standing", side_effect=AssertionError("must not be called")):
            self.assertEqual(self.auth.session_for(self.cookie)["is_admin"], 1)

    def test_answer_is_cached(self):
        with mock.patch.object(auth_mod, "user_standing", return_value="admin") as m:
            self.auth.session_for(self.cookie)
            self.auth.session_for(self.cookie)
        self.assertEqual(m.call_count, 1)


class JellyfinHelperTests(unittest.TestCase):
    def test_mapped_public_address_is_not_home(self):
        self.assertFalse(jellyfin._is_home("::ffff:8.8.8.8"))
        self.assertTrue(jellyfin._is_home("::ffff:192.168.1.5"))
        self.assertTrue(jellyfin._is_home("192.168.86.20"))
        self.assertFalse(jellyfin._is_home("8.8.8.8"))

    def test_session_id_must_match_entirely(self):
        good = "9ee64703c5d9663f224d90df5d9acd12"
        for bad in (good + "\n", good + "/../x", "not-an-id", ""):
            with self.assertRaises(ValueError):
                jellyfin.playstate("http://jf", "k", bad, "Pause")
        with self.assertRaises(ValueError):
            jellyfin.playstate("http://jf", "k", good, "Reboot")


class OriginCheckTests(unittest.TestCase):
    """Runs the real app's middleware; skipped where the app's config is not available."""

    @classmethod
    def setUpClass(cls):
        try:
            from fastapi.testclient import TestClient
            from dashboard import main
            with mock.patch.object(main.Poller, "start"), mock.patch.object(main.Poller, "poll_once"):
                cls.client = TestClient(main.create_app())
        except Exception as e:   # no .env / no app config on this machine
            raise unittest.SkipTest(f"dashboard app not constructible here: {type(e).__name__}")

    def post(self, **headers):
        return self.client.post("/logout", headers=headers, follow_redirects=False)

    def test_same_origin_post_passes(self):
        self.assertEqual(self.post(origin="http://testserver").status_code, 303)

    def test_post_without_origin_passes(self):
        self.assertEqual(self.post().status_code, 303)

    def test_sibling_and_foreign_origins_are_refused(self):
        for origin in ("https://watch.testserver", "https://evil.example", "null"):
            self.assertEqual(self.post(origin=origin).status_code, 403, origin)

    def test_secure_cookie_only_over_https(self):
        with mock.patch("dashboard.main.AuthState.login", return_value="cookie"):
            plain = self.client.post("/login", data={"username": "a", "password": "b"}, follow_redirects=False)
            tls = self.client.post("/login", data={"username": "a", "password": "b"}, follow_redirects=False,
                                   headers={"x-forwarded-proto": "https"})
        self.assertNotIn("secure", plain.headers["set-cookie"].lower())
        self.assertIn("secure", tls.headers["set-cookie"].lower())


def load_rclone_sync(config_root):
    """scripts/rclone-sync.py reads .env at import; give it a throwaway one."""
    spec = importlib.util.spec_from_file_location("rclone_sync", str(REPO / "scripts" / "rclone-sync.py"))
    mod = importlib.util.module_from_spec(spec)
    with mock.patch("dotenv.dotenv_values", return_value={"MEDIA_ROOT": str(config_root), "CONFIG_ROOT": str(config_root)}):
        spec.loader.exec_module(mod)
    return mod


class SyncProtectionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.rs = load_rclone_sync(self.root)
        self.local = self.root / "seedbox"

    def touch(self, rel):
        p = self.local / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
        return p

    def test_videos_beside_an_archive_are_protected_others_are_not(self):
        a = self.touch("Movie [2020]/movie.mkv")
        self.touch("Movie [2020]/movie.rar")
        b = self.touch("Pack/E01/e01.mkv")
        self.touch("Pack/E01/e01.rar")
        self.touch("Plain/plain.mkv")                    # an ordinary download: mirrored as usual
        self.touch("Movie [2020]/movie.nfo")
        self.assertEqual(sorted(self.rs.extracted_videos(self.local)), sorted([a, b]))

    def test_exclude_file_is_anchored_and_escaped(self):
        a = self.local / "Movie [2020]" / "mo*vie.mkv"   # not created: Windows cannot hold a '*' name
        out = self.root / "x.exclude"
        self.rs.write_exclude_file(self.local, [a], out)
        self.assertEqual(out.read_text(encoding="utf-8").splitlines(),
                         ["/_extracting/**", "/Movie \\[2020\\]/mo\\*vie.mkv"])

    def test_leftovers_are_removed_only_once_the_archive_is_gone(self):
        kept = self.touch("Still/s.mkv")
        self.touch("Still/s.rar")
        gone = self.touch("Done/E01/e.mkv")              # its .rar was mirrored away
        self.rs.tidy_extracted(self.local, [kept, gone])
        self.assertTrue(kept.exists())
        self.assertFalse(gone.exists())
        self.assertFalse((self.local / "Done").exists())  # emptied folders go too
        self.assertTrue(self.local.exists())


if __name__ == "__main__":
    unittest.main()
