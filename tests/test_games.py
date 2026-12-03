"""The game fetcher's decisions: ranking, platform matching, torrent identity, and what
an import will and will not copy into RomM's library.

    python -m unittest discover -s tests -v
"""
import hashlib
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

from dashboard import games  # noqa: E402
from dashboard.db import SCHEMA  # noqa: E402


def rel(title, size_mb=5, seeders=10, cat=1090, guid=None):
    return {"title": title, "size": int(size_mb * 2 ** 20), "seeders": seeders, "guid": guid or title,
            "indexer": "idx", "indexerId": 1, "categories": [{"id": cat}], "downloadUrl": "http://p/1"}


class PlatformTests(unittest.TestCase):
    def test_longest_name_wins(self):
        self.assertEqual(games.platforms_in(games.norm("Metroid Fusion (Game Boy Advance)")), {"gba"})
        self.assertEqual(games.platforms_in(games.norm("Zelda Wii U")), {"wiiu"})
        self.assertEqual(games.platforms_in(games.norm("FFX PlayStation 2")), {"ps2"})
        self.assertEqual(games.platforms_in(games.norm("Tetris Game Boy")), {"gb"})

    def test_guess_prefers_existing_folder(self):
        names = ["Super Nintendo Entertainment System", "Nintendo Switch"]
        self.assertEqual(games.guess_platform(names, ["snes", "gba"]), "snes")
        self.assertEqual(games.guess_platform(["Sega Mega Drive/Genesis"], ["genesis"]), "genesis")
        self.assertIsNone(games.guess_platform(["PC (Microsoft Windows)"], ["snes"]))


class RankTests(unittest.TestCase):
    def test_single_rom_beats_pc_port_and_sets(self):
        results = [
            rel("CHRONO TRIGGER v22.03.2022", 836, 24, 4050),
            rel("Chrono Trigger (USA) SNES", 4, 12),
            rel("SNES Complete ROMSET USA-CPY", 660, 301, 4050),
            rel("Chrono Trigger OST", 183, 8, 3000),
        ]
        ranked = games.rank(results, "Chrono Trigger", "snes")
        self.assertEqual(ranked[0]["title"], "Chrono Trigger (USA) SNES")
        self.assertEqual(ranked[0]["flags"], [])
        titles = [r["title"] for r in ranked]
        self.assertNotIn("SNES Complete ROMSET USA-CPY", titles)   # title words missing
        self.assertNotIn("Chrono Trigger OST", titles)              # soundtrack

    def test_other_platform_and_emulator_flagged(self):
        ranked = games.rank([rel("Pokemon Emerald GBA + emulator"), rel("Pokemon Emerald NDS")], "Pokemon Emerald", "gba")
        flags = {r["title"]: r["flags"] for r in ranked}
        self.assertIn("bundles an emulator", flags["Pokemon Emerald GBA + emulator"])
        self.assertTrue(any(f.startswith("for ") for f in flags["Pokemon Emerald NDS"]))

    def test_accents_roman_numerals_and_sizes(self):
        ranked = games.rank([rel("Pokémon Emerald (U)", 16)], "Pokemon Emerald", "gba")
        self.assertEqual(len(ranked), 1)
        ranked = games.rank([rel("Final Fantasy 2 (USA) SNES", 1)], "Final Fantasy II", "snes")
        self.assertEqual(len(ranked), 1)
        big = games.rank([rel("Super Metroid SNES", 900)], "Super Metroid", "snes")
        self.assertIn("big for one game", big[0]["flags"])

    def test_duplicates_across_indexers_collapse(self):
        ranked = games.rank([rel("Metroid Fusion - GBA -ROM", guid="a"), rel("Metroid Fusion - GBA -ROM", guid="b")],
                            "Metroid Fusion", "gba")
        self.assertEqual(len(ranked), 1)


class TorrentIdentityTests(unittest.TestCase):
    def test_infohash_is_sha1_of_info_dict(self):
        info = b"d6:lengthi5e4:name5:a.gbae"
        data = b"d8:announce3:x:y4:info" + info + b"e"
        self.assertEqual(games.infohash_from_torrent(data), hashlib.sha1(info).hexdigest())

    def test_magnet_hex_and_base32(self):
        h = "c12fe1c06bba254a9dc9f519b335aa7c1367a88a"
        self.assertEqual(games.infohash_from_magnet(f"magnet:?xt=urn:btih:{h.upper()}&dn=x"), h)
        b32 = "YEX6DQDLXISUVHOJ6UM3GNNKPQJWPKEK"
        self.assertEqual(games.infohash_from_magnet(f"magnet:?xt=urn:btih:{b32}"), h)

    def test_traversal_names_refused(self):
        cfg = SimpleNamespace(staging_root_qbt=Path("/s/q"), staging_root_transmission=Path("/s/t"))
        self.assertIsNone(games.local_path(cfg, "transmission", "../etc"))
        self.assertIsNone(games.local_path(cfg, "transmission", "a/b"))
        self.assertEqual(games.local_path(cfg, "qbittorrent", "Game"), Path("/s/q/Game"))


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, *names):
        d = self.tmp / "dl"
        for n in names:
            (d / n).parent.mkdir(parents=True, exist_ok=True)
            (d / n).write_bytes(b"x" * 10)
        return d

    def test_single_rom_copied(self):
        d = self.make("Metroid Fusion (USA).gba", "readme.txt")
        roms = games.plan_import(d, "gba")
        self.assertEqual([r.name for r in roms], ["Metroid Fusion (USA).gba"])
        out = games.copy_into_library(roms, self.tmp / "roms" / "gba", d.name)
        self.assertTrue((self.tmp / "roms" / "gba" / "Metroid Fusion (USA).gba").exists())
        self.assertEqual(len(out), 1)
        self.assertEqual(list((self.tmp / "roms" / "gba").glob(".*")), [])   # no temp file left

    def test_executable_refuses_whole_download(self):
        d = self.make("Pokemon.gba", "VisualBoyAdvance.exe")
        with self.assertRaises(games.Refused):
            games.plan_import(d, "gba")

    def test_disc_images_are_not_blocked(self):
        d = self.make("Game (USA).iso")
        self.assertEqual(len(games.plan_import(d, "ps2")), 1)

    def test_collection_and_wrong_platform_need_review(self):
        d = self.make(*[f"g{i}.sfc" for i in range(10)])
        with self.assertRaises(games.NeedsReview):
            games.plan_import(d, "snes")
        self.assertEqual(len(games.plan_import(d, "snes", allow_many=True)), 10)
        d2 = self.tmp / "pc"
        (d2).mkdir()
        (d2 / "data.bin.pak").write_bytes(b"x")
        with self.assertRaises(games.NeedsReview):
            games.plan_import(d2, "snes")

    def test_rar_needs_review(self):
        d = self.make("game.rar", "game.r00")
        with self.assertRaises(games.NeedsReview):
            games.plan_import(d, "snes")

    def test_archive_contents_checked(self):
        d = self.make("Game.zip")
        unsafe = games.ea.Inspection(games.ea.UNSAFE, "it contains executable or script files: x.exe", [], 0)
        with mock.patch.object(games.ea, "inspect_archive", return_value=unsafe):
            with self.assertRaises(games.Refused):
                games.plan_import(d, "gba")
        none_inside = games.ea.Inspection(games.ea.SKIP, "none", ["a.txt"], 1)
        with mock.patch.object(games.ea, "inspect_archive", return_value=none_inside):
            with self.assertRaises(games.NeedsReview):
                games.plan_import(d, "gba")

    def test_multi_file_game_gets_its_own_folder(self):
        d = self.make("Game (USA).cue", "Game (USA) (Track 1).bin")
        roms = games.plan_import(d, "psx")
        games.copy_into_library(roms, self.tmp / "roms" / "psx", "Game (USA)")
        self.assertTrue((self.tmp / "roms" / "psx" / "Game (USA)" / "Game (USA).cue").exists())

    def test_name_clash_with_different_file(self):
        d = self.make("a.gba")
        lib = self.tmp / "roms" / "gba"
        lib.mkdir(parents=True)
        (lib / "a.gba").write_bytes(b"different size")
        with self.assertRaises(games.NeedsReview):
            games.copy_into_library(games.plan_import(d, "gba"), lib, "a")

    def test_synced_waits_for_partial_files(self):
        d = self.make("a.gba")
        self.assertTrue(games.synced(d, 10))
        self.assertFalse(games.synced(d, 11))
        (d / "b.gba.abcd.partial").write_bytes(b"")
        self.assertFalse(games.synced(d, 10))


class WebhookTests(unittest.TestCase):
    def setUp(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA)
        self.db = SimpleNamespace(conn=conn)

    def payload(self, **extra):
        data = {"request_id": "r-1", "user_id": "12", "game_title": "Chrono Trigger", "igdb_id": "1234",
                "platforms": ["Super Nintendo Entertainment System"]}
        data.update(extra)
        return {"type": "game_request", "data": data}

    def test_creates_once_and_redispatch_restarts(self):
        rid = games.from_webhook(self.db, self.payload(), ["snes"])
        r = games.get(self.db, rid)
        self.assertEqual((r["title"], r["platform_slug"], r["status"]), ("Chrono Trigger", "snes", "new"))
        self.assertEqual(games.from_webhook(self.db, self.payload(), ["snes"]), rid)
        games._update(self.db, rid, status="done", info_hash="abc")
        self.assertEqual(games.from_webhook(self.db, self.payload(redispatch=True), ["snes"]), rid)
        r = games.get(self.db, rid)
        self.assertEqual((r["status"], r["info_hash"]), ("new", None))

    def test_no_title_is_ignored(self):
        self.assertIsNone(games.from_webhook(self.db, self.payload(game_title=""), []))


if __name__ == "__main__":
    unittest.main()
