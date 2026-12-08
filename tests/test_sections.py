"""Taking a piece out of the middle, rather than only off the front.

The download already knew how to stop once it had enough; a section just means "enough" is the
end of the section rather than its length. Reaching two minutes that start twenty minutes in
means fetching twenty two minutes and keeping two, which is still nothing beside fetching all
twelve hours of something.

Three real faults were found while building this, and each has a check here: a section starting
past the end of the recording produced a 1 KB file the job called Done, a file ffprobe refused
to read counted as "cannot tell" instead of "broken", and a copy held back for one job was
handed to a longer one that then stopped early.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "convertify"))
for v in ("CLAVINOVA_STATE", "CONVERTIFY_STATE", "CONVERTIFY_WORK", "CONVERTIFY_SAVE"):
    os.environ.setdefault(v, tempfile.mkdtemp())

import engine  # noqa: E402

FFMPEG = next((p for p in ["/Applications/Convertify.app/Contents/Resources/tools/bin/ffmpeg",
                           str(ROOT / "mac/build/Convertify.app/Contents/Resources/tools/bin/ffmpeg"),
                           "/opt/homebrew/bin/ffmpeg"] if Path(p).exists()), None)
if FFMPEG:
    engine.FFMPEG = FFMPEG
    engine.ffprobe.cache_clear()


def rising_tone(seconds=60):
    """A tone that climbs 100 Hz a second, so which part was taken is audible in the result."""
    out = Path(tempfile.mkdtemp()) / "sweep.m4a"
    subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", f"aevalsrc=0.5*sin(2*PI*(200+100*floor(t))*t):d={seconds}:s=44100",
                    "-c:a", "aac", "-b:a", "192k", str(out)], check=True)
    return out


def tone_at(path, at, window=1.0):
    """Roughly the pitch around a moment, by counting zero crossings."""
    import array
    raw = Path(tempfile.mkdtemp()) / "x.f32"
    subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-ss", str(at),
                    "-i", str(path), "-t", str(window), "-ac", "1", "-ar", "44100",
                    "-f", "f32le", str(raw)], check=True)
    a = array.array("f")
    a.frombytes(raw.read_bytes())
    n = 16384
    if len(a) < n:
        return None
    chunk = list(a[:n])
    crossings = sum(1 for i in range(1, n) if (chunk[i - 1] < 0) != (chunk[i] < 0))
    return crossings / 2 * (44100 / n)


@unittest.skipUnless(FFMPEG, "no ffmpeg to test with")
class ASectionComesFromTheRightPlace(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = rising_tone(60)

    def cut(self, start, length, kind="wav"):
        out = Path(tempfile.mkdtemp()) / f"s.{kind}"
        engine.convert_to(self.source, out, kind, "192", "T", "A",
                          limit_seconds=length, start_seconds=start)
        return out

    def test_the_length_is_what_was_asked_for(self):
        for start, length in [(0, 10), (25, 10), (45, 12)]:
            with self.subTest(start=start):
                self.assertAlmostEqual(engine.audio_seconds(self.cut(start, length)),
                                       length, delta=0.2)

    def test_it_is_taken_from_where_it_was_asked_for(self):
        # The pitch in the middle of the piece says which moment it came from.
        for start in (0, 25, 45):
            with self.subTest(start=start):
                got = tone_at(self.cut(start, 10), 5.0)
                want = 200 + 100 * (start + 5)
                self.assertLess(abs(got - want), want * 0.25,
                                f"section from {start}s sounds like {got:.0f} Hz, not {want} Hz")

    def test_a_piece_from_the_middle_eases_in_and_out(self):
        quiet_start = self.cut(20, 20)
        import array
        def rms(at, dur=1.0):
            raw = Path(tempfile.mkdtemp()) / "x.f32"
            subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                            "-ss", str(at), "-i", str(quiet_start), "-t", str(dur), "-ac", "1",
                            "-ar", "22050", "-f", "f32le", str(raw)], check=True)
            a = array.array("f")
            a.frombytes(raw.read_bytes())
            return (sum(x * x for x in a) / max(1, len(a))) ** 0.5
        self.assertLess(rms(0, 0.5), rms(8) * 0.7, "it should fade in, not start mid-note")
        self.assertLess(rms(19.4, 0.5), rms(8) * 0.7, "and fade out, not stop mid-note")

    def test_taking_it_off_the_front_still_works_exactly_as_before(self):
        self.assertAlmostEqual(engine.audio_seconds(self.cut(0, 15)), 15, delta=0.2)


@unittest.skipUnless(FFMPEG, "no ffmpeg to test with")
@unittest.skipUnless(FFMPEG, "no ffmpeg to test with")
class AsShortAsASecond(unittest.TestCase):
    """A second is a reasonable thing to want: a sample, a drum hit, one chord.

    The scrubber would let you pick two seconds and the conversion then refused it, because the
    engine carried a thirty second floor from Midify, where there is no point handing a
    transcriber less than that. Audio has no such need.
    """

    @classmethod
    def setUpClass(cls):
        cls.source = rising_tone(30)

    def cut(self, start, length):
        out = Path(tempfile.mkdtemp()) / "bit.mp3"
        engine.convert_to(self.source, out, "mp3", "192", "T", "A",
                          limit_seconds=length, start_seconds=start)
        return out

    def test_one_second_comes_out_one_second(self):
        self.assertAlmostEqual(engine.audio_seconds(self.cut(10, 1)), 1.0, delta=0.15)

    def test_and_two_and_five(self):
        for length in (2, 5):
            with self.subTest(length=length):
                self.assertAlmostEqual(engine.audio_seconds(self.cut(10, length)),
                                       length, delta=0.15)

    def test_a_short_clip_is_not_mostly_fade(self):
        # A fixed three second fade on a two second clip leaves no clip. Each end gets at most
        # a sixth of what was taken, so the middle of a two second piece is still at full level.
        import array
        clip = self.cut(10, 2)
        raw = Path(tempfile.mkdtemp()) / "x.f32"
        subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                        "-i", str(clip), "-ac", "1", "-ar", "22050", "-f", "f32le", str(raw)],
                       check=True)
        a = array.array("f")
        a.frombytes(raw.read_bytes())
        third = len(a) // 3
        middle = (sum(x * x for x in a[third:2 * third]) / max(1, third)) ** 0.5
        edge = (sum(x * x for x in a[:third // 4]) / max(1, third // 4)) ** 0.5
        self.assertGreater(middle, edge * 1.3, "the middle of the clip should be at full level")

    def test_the_whole_thing_is_still_the_default(self):
        out = Path(tempfile.mkdtemp()) / "all.mp3"
        engine.convert_to(self.source, out, "mp3", "192", "T", "A")
        self.assertAlmostEqual(engine.audio_seconds(out), 30, delta=0.3)


class ABrokenFileIsNotDone(unittest.TestCase):
    def test_a_file_ffprobe_will_not_read_is_a_failure_not_a_shrug(self):
        # What a seek past the end of a recording produced: 1251 bytes, no frames, called Done.
        junk = Path(tempfile.mkdtemp()) / "broken.mp3"
        junk.write_bytes(b"ID3" + b"\0" * 1400)
        with self.assertRaises(engine.NotReadable):
            engine.audio_seconds(junk)
        with self.assertRaises(RuntimeError) as caught:
            engine.check_it_is_real(junk, "mp3", 60)
        self.assertIn("not playable audio", str(caught.exception))

    def test_a_real_file_is_still_fine(self):
        good = Path(tempfile.mkdtemp()) / "good.mp3"
        engine.convert_to(rising_tone(8), good, "mp3", "192", "T", "A")
        engine.check_it_is_real(good, "mp3", 8)


@unittest.skipUnless(FFMPEG, "no ffmpeg to test with")
class TheHeldCopyKnowsWhatItHolds(unittest.TestCase):
    def setUp(self):
        engine.KEPT.clear()

    def held_with(self, seconds_of_audio, video_length):
        src = Path(tempfile.mkdtemp()) / "source.m4a"
        subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-f",
                        "lavfi", "-i", f"sine=frequency=440:duration={seconds_of_audio}",
                        "-c:a", "aac", str(src)], check=True)
        engine.keep_source("x" * 11, src, video_length)

    def test_a_longer_job_is_not_given_a_shorter_copy(self):
        # Asking for five minutes of a long video and then ten used to hand back the five.
        self.held_with(20, 3600)
        self.assertIsNone(engine.kept_source("x" * 11, 600))

    def test_a_job_that_fits_inside_it_is(self):
        self.held_with(20, 3600)
        self.assertIsNotNone(engine.kept_source("x" * 11, 15))

    def test_a_section_asks_for_its_end_not_its_length(self):
        # Two minutes starting eighteen minutes in needs twenty minutes of the recording.
        self.held_with(20, 3600)
        self.assertIsNone(engine.kept_source("x" * 11, 18 * 60 + 120))

    def test_a_truncated_copy_is_never_given_to_a_whole_recording_job(self):
        self.held_with(20, 300)
        self.assertIsNone(engine.kept_source("x" * 11, None))

    def test_a_complete_copy_is(self):
        self.held_with(20, 20)
        self.assertIsNotNone(engine.kept_source("x" * 11, None))


class TimesReadBackNicely(unittest.TestCase):
    def test_pretty_time(self):
        self.assertEqual(engine.pretty_time(0), "0:00")
        self.assertEqual(engine.pretty_time(65), "1:05")
        self.assertEqual(engine.pretty_time(209), "3:29")
        self.assertEqual(engine.pretty_time(3750), "1:02:30")


if __name__ == "__main__":
    unittest.main(verbosity=2)
