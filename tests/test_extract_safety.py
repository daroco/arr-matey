"""Automatic RAR extraction: the safety check, the archive finder and the retry logic.

No 7-Zip needed -- the listing and the extraction are faked at subprocess.run, so these
check this code's decisions, not 7-Zip's behaviour.

    python -m unittest discover -s tests -v
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dashboard import sweep  # noqa: E402
from dashboard.actions import extract_actions as ea  # noqa: E402
from dashboard.clients import local_fs  # noqa: E402


def listing(*entries):
    """7z l -slt -ba output for (path, extra-fields-dict) entries."""
    blocks = []
    for path, extra in entries:
        fields = {"Path": path, "Folder": "-", "Size": "1000", "Encrypted": "-", "Attributes": "A"}
        fields.update(extra)
        blocks.append("\n".join(f"{k} = {v}" for k, v in fields.items()))
    return "\n\n".join(blocks) + "\n"


def fake_list(stdout="", returncode=0, stderr=""):
    return mock.patch.object(ea.subprocess, "run", return_value=SimpleNamespace(
        stdout=stdout, stderr=stderr, returncode=returncode))


class InspectTests(unittest.TestCase):
    def verdict(self, *entries, **kw):
        with fake_list(listing(*entries), **kw):
            return ea.inspect_archive("x.rar")

    def test_plain_video_is_ok_and_sized(self):
        i = self.verdict(("show.mkv", {"Size": "700"}), ("show.nfo", {"Size": "5"}))
        self.assertEqual((i.verdict, i.size), (ea.OK, 705))

    def test_executable_is_unsafe(self):
        self.assertEqual(self.verdict(("show.mkv", {}), ("setup.exe", {})).verdict, ea.UNSAFE)

    def test_trailing_dot_and_space_do_not_hide_an_executable(self):
        for name in ("evil.exe.", "evil.exe ", "EVIL.EXE. ."):
            self.assertEqual(self.verdict(("show.mkv", {}), (name, {})).verdict, ea.UNSAFE, name)

    def test_more_runnable_types(self):
        for name in ("a.msix", "a.py", "a.desktop", "a.url", "a.AppImage", "a.vhdx"):
            self.assertEqual(self.verdict(("show.mkv", {}), (name, {})).verdict, ea.UNSAFE, name)

    def test_links_are_unsafe(self):
        self.assertEqual(self.verdict(("show.mkv", {}), ("l", {"Symbolic Link": "/etc"})).verdict, ea.UNSAFE)
        self.assertEqual(self.verdict(("show.mkv", {}), ("h", {"Hard Link": "show.mkv"})).verdict, ea.UNSAFE)
        self.assertEqual(self.verdict(("show.mkv", {}), ("u", {"Attributes": "_ lrwxrwxrwx"})).verdict, ea.UNSAFE)

    def test_paths_outside_the_folder_are_unsafe(self):
        for name in ("../up.mkv", "a/../../up.mkv", "/abs.mkv", "C:\\abs.mkv", "..\\up.mkv"):
            self.assertEqual(self.verdict((name, {})).verdict, ea.UNSAFE, name)

    def test_encrypted_is_unsafe(self):
        self.assertEqual(self.verdict(("show.mkv", {"Encrypted": "+"})).verdict, ea.UNSAFE)
        with fake_list("", returncode=2, stderr="Enter password"):
            self.assertEqual(ea.inspect_archive("x.rar").verdict, ea.UNSAFE)

    def test_unreadable_or_slow_is_retry_not_refusal(self):
        with fake_list("", returncode=2, stderr="Unexpected end of archive"):
            self.assertEqual(ea.inspect_archive("x.rar").verdict, ea.RETRY)
        with mock.patch.object(ea.subprocess, "run", side_effect=subprocess.TimeoutExpired("7z", 1)):
            self.assertEqual(ea.inspect_archive("x.rar").verdict, ea.RETRY)

    def test_no_video_is_skip(self):
        self.assertEqual(self.verdict(("subs.idx", {}), ("subs.sub", {})).verdict, ea.SKIP)

    def test_directory_flag_comes_from_folder_not_attributes(self):
        # a directory called x.exe is not a file; a FILE whose attributes merely start
        # with D must still be checked
        self.assertEqual(self.verdict(("show.mkv", {}), ("x.exe", {"Folder": "+"})).verdict, ea.OK)
        self.assertEqual(self.verdict(("show.mkv", {}), ("x.exe", {"Attributes": "D"})).verdict, ea.UNSAFE)


class FinderTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.rel = self.root / "Release"
        (self.rel / "Subs").mkdir(parents=True)

    def touch(self, rel):
        p = self.rel / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
        return p

    def found(self):
        return sorted(p.name for p in local_fs.find_unextracted_rars("Release", self.root))

    def test_subs_folder_is_ignored(self):
        self.touch("movie.rar")
        self.touch("Subs/movie-subs.rar")
        self.assertEqual(self.found(), ["movie.rar"])

    def test_only_the_first_part_of_a_new_style_set(self):
        for n in ("movie.part01.rar", "movie.part02.rar", "movie.part03.rar"):
            self.touch(n)
        self.assertEqual(self.found(), ["movie.part01.rar"])

    def test_already_extracted_is_not_listed(self):
        self.touch("movie.part1.rar")
        self.touch("movie.mkv")
        self.touch("ep/ep.rar")
        self.touch("ep/ep.mkv")
        self.assertEqual(self.found(), [])


class ExecuteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.rel = self.root / "Release"
        self.rel.mkdir()
        (self.rel / "movie.rar").write_bytes(b"x")
        self.cfg = SimpleNamespace(staging_root_qbt=str(self.root), staging_root_transmission=str(self.root),
                                   radarr_base="r", radarr_key="k", sonarr_base="s", sonarr_key="k")
        self.params = {"client": "qbittorrent", "torrent_name": "Release", "arr": "radarr"}
        self.arr = mock.patch.object(ea, "arr_api", return_value={"id": 7})
        self.arr_api = self.arr.start()
        self.addCleanup(self.arr.stop)

    def run_with(self, listings, write=("movie.mkv",), x_returncode=0, x_stdout="Everything is Ok"):
        """listings: {archive file name: listing text or (text, returncode)}."""
        def fake_run(cmd, **kw):
            if cmd[1] == "l":
                out = listings[Path(cmd[-1]).name]
                text, rc = out if isinstance(out, tuple) else (out, 0)
                return SimpleNamespace(stdout=text, stderr="", returncode=rc)
            out_dir = Path(next(a for a in cmd if a.startswith("-o"))[2:])
            for name in write:
                (out_dir / name).write_bytes(b"video")
            return SimpleNamespace(stdout=x_stdout, stderr="", returncode=x_returncode)
        with mock.patch.object(ea.subprocess, "run", side_effect=fake_run):
            return ea.execute_extract_archive(self.cfg, self.params)

    def test_happy_path_moves_the_video_and_rescans(self):
        r = self.run_with({"movie.rar": listing(("movie.mkv", {}))})
        self.assertTrue(r.ok, r.message)
        self.assertTrue((self.rel / "movie.mkv").exists())
        self.assertFalse((self.root / ea.EXTRACT_TMP_DIRNAME).exists())
        self.arr_api.assert_called_once()

    def test_a_no_video_archive_is_skipped_not_fatal(self):
        (self.rel / "extras.rar").write_bytes(b"x")
        r = self.run_with({"movie.rar": listing(("movie.mkv", {})), "extras.rar": listing(("a.idx", {}))})
        self.assertTrue(r.ok, r.message)
        self.assertIn("extras.rar: skipped", r.detail)

    def test_unsafe_archive_refuses_everything(self):
        (self.rel / "extras.rar").write_bytes(b"x")
        r = self.run_with({"movie.rar": listing(("movie.mkv", {})), "extras.rar": listing(("a.exe", {}))})
        self.assertFalse(r.ok)
        self.assertTrue(r.message.startswith(ea.BLOCKED_PREFIX))
        self.assertFalse((self.rel / "movie.mkv").exists())

    def test_unreadable_archive_is_an_ordinary_failure(self):
        r = self.run_with({"movie.rar": ("", 2)})
        self.assertFalse(r.ok)
        self.assertFalse(r.message.startswith(ea.BLOCKED_PREFIX))

    def test_only_no_video_archives_is_a_final_refusal(self):
        r = self.run_with({"movie.rar": listing(("a.idx", {}))})
        self.assertTrue(r.message.startswith(ea.BLOCKED_PREFIX))

    def test_ok_text_with_a_failing_exit_code_is_a_failure(self):
        r = self.run_with({"movie.rar": listing(("movie.mkv", {}))}, x_returncode=2)
        self.assertFalse(r.ok)
        self.assertFalse((self.rel / "movie.mkv").exists())
        self.arr_api.assert_not_called()

    def test_what_was_actually_extracted_is_checked_again(self):
        r = self.run_with({"movie.rar": listing(("movie.mkv", {}))}, write=("movie.mkv", "surprise.exe"))
        self.assertTrue(r.message.startswith(ea.BLOCKED_PREFIX), r.message)
        self.assertFalse((self.rel / "movie.mkv").exists())
        self.assertFalse((self.rel / "surprise.exe").exists())

    def test_not_enough_free_space(self):
        with mock.patch.object(ea.shutil, "disk_usage", return_value=SimpleNamespace(free=10)):
            r = self.run_with({"movie.rar": listing(("movie.mkv", {}))})
        self.assertFalse(r.ok)
        self.assertIn("free space", r.message)

    def test_names_outside_the_staging_folder_are_refused(self):
        outside = self.root.parent / "elsewhere"
        for name in ("../elsewhere", str(outside), "", ".", ea.EXTRACT_TMP_DIRNAME, "Release/../.."):
            self.params["torrent_name"] = name
            r = self.run_with({})
            self.assertTrue(r.message.startswith(ea.BLOCKED_PREFIX), name)
        self.params.update(torrent_name="Release", client="nope")
        self.assertTrue(self.run_with({}).message.startswith(ea.BLOCKED_PREFIX))

    def test_second_run_of_the_same_download_is_refused_while_one_is_running(self):
        ea._busy.add(("qbittorrent", "Release"))
        self.addCleanup(ea._busy.discard, ("qbittorrent", "Release"))
        r = self.run_with({"movie.rar": listing(("movie.mkv", {}))})
        self.assertTrue(r.message.startswith(ea.BUSY_PREFIX))


class RetryLogicTests(unittest.TestCase):
    PARAMS = {"torrent_name": "Release", "client": "qbittorrent", "arr": "radarr"}

    def decide(self, runs):
        cfg = SimpleNamespace(auto_extract=True)
        jobs = SimpleNamespace(runs=lambda a, p: runs)
        d = SimpleNamespace(rule_id=sweep.AUTO_EXTRACT_RULE,
                            suggested_actions=[(sweep.AUTO_EXTRACT_ACTION, self.PARAMS)])
        return sweep._should_auto_extract(cfg, jobs, d)

    @staticmethod
    def run_row(status, error=None, hours_ago=0):
        when = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
        return {"status": status, "error_text": error, "finished_at": when}

    def test_first_sight_starts_a_run(self):
        self.assertEqual(self.decide([]), (self.PARAMS, True))

    def test_queued_or_running_is_owned_and_not_started_again(self):
        self.assertEqual(self.decide([self.run_row("pending")]), (None, True))
        self.assertEqual(self.decide([self.run_row("running")]), (None, True))

    def test_ordinary_failures_retry_until_the_limit(self):
        fail = self.run_row("failed", "Could not read movie.rar: 7-Zip could not read it (exit code 2).")
        self.assertEqual(self.decide([fail, fail]), (self.PARAMS, True))
        self.assertEqual(self.decide([fail, fail, fail]), (None, True))

    def test_a_refused_duplicate_is_not_counted_as_a_failure(self):
        busy = self.run_row("failed", ea.BUSY_PREFIX + " this download; wait.")
        self.assertEqual(self.decide([busy, busy, busy]), (self.PARAMS, True))

    def test_a_safety_refusal_is_final(self):
        self.assertEqual(self.decide([self.run_row("failed", ea.BLOCKED_PREFIX + " x.rar: bad.")]), (None, True))

    def test_after_success_quiet_while_importing_then_released(self):
        self.assertEqual(self.decide([self.run_row("ok", hours_ago=0.5)]), (None, True))
        self.assertEqual(self.decide([self.run_row("ok", hours_ago=sweep.AUTO_EXTRACT_SETTLE_HOURS + 1)]),
                         (None, False))


if __name__ == "__main__":
    unittest.main()
