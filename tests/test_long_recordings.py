"""Taking a few minutes out of something enormous.

Pasting a twelve hour video and asking for nine minutes used to be refused outright, with a
message that named the wrong app and pointed at a button that is not there. The refusal came
from a design that fetched a recording whole and cut it afterwards, which is fine for a song
and absurd for half a day of rain: 699 MB down the wire to keep 8.7 MB of it.

Asking YouTube for a time range instead works and is desperately slow. Measured on that video:
281 seconds for those nine minutes, against 7.7 seconds for letting a normal download run and
stopping it once enough had arrived. So it stops it.
"""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "convertify"))

import sources  # noqa: E402

sources.PACER.wait = lambda _who: None      # nothing here goes near YouTube

TWELVE_HOURS = 12 * 3600
WHOLE_FILE = 699_000_000


class LengthStopsMatteringWhenTrimming(unittest.TestCase):
    def test_a_twelve_hour_recording_is_allowed_when_only_part_is_wanted(self):
        self.assertIn(f"duration <= {sources.LONGEST_TO_FETCH}", sources.duration_filter(540))
        self.assertGreater(sources.LONGEST_TO_FETCH, TWELVE_HOURS,
                           "a twelve hour recording is exactly the case trimming is for")

    def test_the_whole_thing_is_still_capped_at_fifteen_minutes(self):
        self.assertIn(f"duration <= {sources.MAX_SONG_SECONDS}", sources.duration_filter(None))

    def test_the_refusal_does_not_name_another_app_or_a_button_that_is_not_there(self):
        said = sources.friendly_download_error("does not pass filter")
        self.assertNotIn("Midify", said)
        self.assertNotIn("above the search box", said)
        self.assertIn("Only the first", said, "it should say which control to use")

    def test_no_message_anywhere_names_the_other_app_at_the_user(self):
        for message in ["does not pass filter", "HTTP Error 403", "video unavailable",
                        "max_filesize exceeded", "timed out", "nsig extraction failed",
                        "something nobody has seen before"]:
            with self.subTest(message=message):
                self.assertNotIn("Midify", sources.friendly_download_error(message))


class ItStopsOnceItHasEnough(unittest.TestCase):
    def run_download(self, seconds, duration, total_bytes, whole_file=False):
        """Drive a pretend download and report how many bytes it took before stopping."""
        folder = Path(tempfile.mkdtemp())
        took = {"bytes": 0, "capped": False}
        sources._cache[("ytinfo", "x" * 11)] = (
            9e18, {"id": "x" * 11, "title": "Long", "duration": duration, "channel": "",
                   "too_long": False})

        class PretendYDL:
            def __init__(self, opts): self.opts = opts
            def __enter__(self): return self
            def __exit__(self, *a): return False

            def download(self, _urls):
                part = folder / "source.m4a.part"
                hook = self.opts["progress_hooks"][0]
                got = 0
                step = max(1, total_bytes // 400)
                while got < total_bytes:
                    got = min(total_bytes, got + step)
                    part.write_bytes(b"\0" * 1)          # the file exists; size is not the point
                    try:
                        hook({"status": "downloading", "downloaded_bytes": got,
                              "total_bytes": total_bytes})
                    except sources.Enough:
                        took["bytes"], took["capped"] = got, True
                        raise
                took["bytes"] = got
                (folder / "source.m4a").write_bytes(b"\0")
                part.unlink(missing_ok=True)

        real = sources.yt_dlp.YoutubeDL
        sources.yt_dlp.YoutubeDL = PretendYDL
        try:
            got = sources.download_youtube_audio("x" * 11, folder, seconds=seconds,
                                                 whole_file=whole_file)
        finally:
            sources.yt_dlp.YoutubeDL = real
        return took, got, folder

    def test_nine_minutes_of_twelve_hours_takes_a_fraction_of_the_file(self):
        took, got, _ = self.run_download(540, TWELVE_HOURS, WHOLE_FILE)
        self.assertTrue(took["capped"], "it should have stopped itself")
        share = took["bytes"] / WHOLE_FILE
        self.assertLess(share, 0.05, f"it took {share:.1%} of the file for 0.2% of the audio")
        self.assertGreater(took["bytes"], WHOLE_FILE * 540 / TWELVE_HOURS,
                           "it has to take at least what the wanted part actually needs")
        self.assertEqual(got.name, "source.m4a", "the part that arrived becomes the file")
        self.assertTrue(got.exists())

    def test_it_takes_more_than_the_bare_arithmetic_says(self):
        # Bitrate is an average, so the opening can be denser than the rest.
        took, _, _ = self.run_download(540, TWELVE_HOURS, WHOLE_FILE)
        bare = WHOLE_FILE * 540 / TWELVE_HOURS
        self.assertGreater(took["bytes"], bare * 1.4)

    def test_a_short_recording_is_simply_fetched_whole(self):
        # Five minutes wanted out of six: there is nothing worth stopping for.
        took, got, _ = self.run_download(300, 360, 6_000_000)
        self.assertFalse(took["capped"])
        self.assertEqual(took["bytes"], 6_000_000)

    def test_asking_for_the_whole_file_turns_the_stopping_off(self):
        took, _, _ = self.run_download(540, TWELVE_HOURS, WHOLE_FILE, whole_file=True)
        self.assertFalse(took["capped"], "the fallback has to fetch all of it")
        self.assertEqual(took["bytes"], WHOLE_FILE)

    def test_nothing_is_capped_when_no_limit_was_asked_for(self):
        took, _, _ = self.run_download(None, 600, 10_000_000)
        self.assertFalse(took["capped"])
        self.assertEqual(took["bytes"], 10_000_000)

    def test_a_size_ceiling_is_not_imposed_when_we_stop_it_ourselves(self):
        # With one, a twelve hour recording was refused before a single byte arrived.
        seen = {}

        class Peek:
            def __init__(self, opts): seen.update(opts)
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def download(self, _u): (folder / "source.m4a").write_bytes(b"\0")

        folder = Path(tempfile.mkdtemp())
        real = sources.yt_dlp.YoutubeDL
        sources.yt_dlp.YoutubeDL = Peek
        try:
            sources.download_youtube_audio("x" * 11, folder, seconds=540)
            self.assertIsNone(seen["max_filesize"])
            sources.download_youtube_audio("x" * 11, folder, seconds=None)
            self.assertEqual(seen["max_filesize"], sources.BIGGEST_FILE)
        finally:
            sources.yt_dlp.YoutubeDL = real


if __name__ == "__main__":
    unittest.main(verbosity=2)
