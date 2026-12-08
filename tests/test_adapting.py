"""Keeping up with YouTube when it changes something.

YouTube breaks extraction every few weeks. The fix lands in a yt-dlp nightly first and in a
release a day or more later: on the day this was written, stable was 2026.12.6 and the nightly
was 2026.12.7. Waiting for the release means a song that will not convert in the meantime, so
a failure that looks like YouTube moving something climbs a ladder: the newest release, then
the newest nightly, then nothing, because reinstalling what did not help is not adaptation.

One thing deliberately NOT done: trying a different YouTube player client when one fails.
Measured first, which is why it was dropped. On the day this was written only yt-dlp's own
default worked; web_safari and ios both failed outright and android_vr and mweb returned no
audio-only formats. yt-dlp curates that list because clients break, and second-guessing it
would have swapped a working path for a broken one.
"""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "convertify"))

import downloader  # noqa: E402


class VersionsCompareAcrossBothChannels(unittest.TestCase):
    def test_the_same_release_written_two_ways(self):
        self.assertTrue(downloader.same_version("2026.08.19", "2026.8.19"))

    def test_a_nightly_installs_under_a_different_spelling(self):
        # PyPI calls it 2026.12.7.232651.dev0; installed it reads 2026.12.07.232651. Comparing
        # the text would reinstall the same nightly for ever.
        self.assertTrue(downloader.same_version("2026.12.07.232651", "2026.12.7.232651.dev0"))

    def test_newer_knows_which_way_round(self):
        self.assertTrue(downloader.newer("2026.12.7.232651.dev0", "2026.12.6"))
        self.assertFalse(downloader.newer("2026.12.6", "2026.12.7.232651.dev0"))
        self.assertFalse(downloader.newer("2026.12.6", "2026.12.6"))

    def test_it_can_tell_a_nightly_from_a_release(self):
        self.assertFalse(downloader.is_nightly("2026.12.6"))
        self.assertTrue(downloader.is_nightly("2026.12.7.232651.dev0"))
        self.assertTrue(downloader.is_nightly("2026.12.07.232651"))


class TheLadder(unittest.TestCase):
    def setUp(self):
        self.where = Path(tempfile.mkdtemp())
        self.was_record = downloader.RECORD
        downloader.RECORD = self.where / "downloader.json"
        self.was_newest = downloader.newest_version
        self.was_installed = downloader.installed_version

    def tearDown(self):
        downloader.RECORD = self.was_record
        downloader.newest_version = self.was_newest
        downloader.installed_version = self.was_installed

    def world(self, installed, stable="2026.12.6", nightly="2026.12.7.232651.dev0"):
        downloader.installed_version = lambda: installed
        downloader.newest_version = lambda timeout=15, channel="stable": (
            stable if channel == "stable" else nightly)

    def test_a_newer_release_is_the_first_thing_tried(self):
        self.world(installed="2026.11.1")
        rung, what = downloader.next_rung()
        self.assertEqual(rung, "stable")
        self.assertEqual(what, "2026.12.6")

    def test_once_on_the_newest_release_it_goes_to_the_nightly(self):
        # This is the case that matters: YouTube moved, the release has no fix yet, the nightly does.
        self.world(installed="2026.12.6")
        rung, what = downloader.next_rung()
        self.assertEqual(rung, "nightly")
        self.assertEqual(what, "2026.12.7.232651.dev0")

    def test_on_the_newest_nightly_there_is_nothing_left_to_try(self):
        self.world(installed="2026.12.7.232651.dev0")
        rung, why = downloader.next_rung()
        self.assertIsNone(rung)
        self.assertIn("newest", why)

    def test_it_does_not_climb_the_same_rung_twice_in_a_row(self):
        self.world(installed="2026.12.6")
        rung, what = downloader.next_rung()
        self.assertEqual(rung, "nightly")
        downloader._climbed("nightly", what)
        self.assertIsNone(downloader.next_rung()[0], "it should not reinstall what it just tried")

    def test_but_it_will_again_after_a_while(self):
        self.world(installed="2026.12.6")
        downloader._climbed("nightly", "2026.12.7.232651.dev0")
        record = json.loads(downloader.RECORD.read_text())
        record["rungs"]["nightly"]["when"] = time.time() - downloader.RUNG_GAP - 5
        downloader.RECORD.write_text(json.dumps(record))
        self.assertEqual(downloader.next_rung()[0], "nightly")

    def test_no_internet_says_so_rather_than_guessing(self):
        downloader.installed_version = lambda: "2026.12.6"
        downloader.newest_version = lambda timeout=15, channel="stable": None
        rung, why = downloader.next_rung()
        self.assertIsNone(rung)
        self.assertIn("internet", why)

    def test_a_failure_that_is_not_youtube_moving_climbs_nothing(self):
        self.world(installed="2026.11.1")
        tried = []
        downloader.install_newest = lambda reason="", channel="stable": (tried.append(channel), (False, ""))[1]
        try:
            changed, _ = downloader.update_because_it_failed("private video")
        finally:
            del downloader.install_newest
        self.assertFalse(changed)
        self.assertEqual(tried, [], "an unavailable song is not a reason to change the downloader")

    def test_a_youtube_shaped_failure_does(self):
        self.world(installed="2026.11.1")
        tried = []

        def pretend(reason="", channel="stable"):
            tried.append(channel)
            return True, f"Updated from the {channel} channel."
        downloader.install_newest = pretend
        try:
            changed, said = downloader.update_because_it_failed("nsig extraction failed")
        finally:
            del downloader.install_newest
        self.assertTrue(changed)
        self.assertEqual(tried, ["stable"])
        self.assertIn("stable", said)

    def test_and_the_second_failure_escalates_rather_than_repeating(self):
        self.world(installed="2026.12.6")          # already on the newest release
        tried = []

        def pretend(reason="", channel="stable"):
            tried.append(channel)
            return True, f"Updated from the {channel} channel."
        downloader.install_newest = pretend
        try:
            downloader.update_because_it_failed("unable to extract player response")
        finally:
            del downloader.install_newest
        self.assertEqual(tried, ["nightly"], "the release has no fix, so it should reach further")


class ItRemembersWhatItHasNotSeenBefore(unittest.TestCase):
    def setUp(self):
        self.where = Path(tempfile.mkdtemp())
        self.was = downloader.RECORD
        downloader.RECORD = self.where / "downloader.json"

    def tearDown(self):
        downloader.RECORD = self.was

    def test_a_known_sign_is_not_worth_writing_down(self):
        downloader.remember_signature("nsig extraction failed")
        self.assertEqual(downloader.state()["unknown"], [])

    def test_an_unfamiliar_failure_is_kept_so_the_list_can_grow(self):
        downloader.remember_signature("ERROR: something nobody has seen before, code 71")
        kept = downloader.state()["unknown"]
        self.assertEqual(len(kept), 1)
        self.assertIn("code 71", kept[0])

    def test_the_same_one_is_not_written_twice(self):
        for _ in range(4):
            downloader.remember_signature("ERROR: a brand new kind of problem")
        self.assertEqual(len(downloader.state()["unknown"]), 1)

    def test_it_keeps_only_the_last_handful(self):
        for n in range(30):
            downloader.remember_signature(f"ERROR: problem number {n}")
        self.assertLessEqual(len(downloader.state()["unknown"]), 12)


if __name__ == "__main__":
    unittest.main(verbosity=2)
