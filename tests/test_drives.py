"""Flash drives, which this app leans on more than Midify ever did.

Midify only ever wrote MIDI, so the drive code it was copied from assumed that: every file
Convertify sent to a drive arrived renamed to ".mid", and a piano would offer an MP3 as a song
and then refuse to play it. That is the first thing checked here.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "convertify"))
for v in ("CLAVINOVA_STATE", "CONVERTIFY_STATE", "CONVERTIFY_WORK", "CONVERTIFY_SAVE"):
    os.environ.setdefault(v, tempfile.mkdtemp())

import engine  # noqa: E402
import usb  # noqa: E402


def pretend_drive(free=50_000_000, writable=True):
    """A folder standing in for a plugged-in drive."""
    where = Path(tempfile.mkdtemp())
    real = usb.resolve_drive

    def resolve(path):
        if str(path) == str(where):
            return {"path": str(where), "name": where.name, "writable": writable,
                    "free_bytes": free}
        return real(path)
    usb.resolve_drive = resolve
    return where, (lambda: setattr(usb, "resolve_drive", real))


class TheFileKeepsItsOwnKind(unittest.TestCase):
    def test_an_mp3_does_not_arrive_called_mid(self):
        where, undo = pretend_drive()
        try:
            src = Path(tempfile.mkdtemp()) / "Some Song.mp3"
            src.write_bytes(b"pretend mp3" * 400)
            got = usb.copy_to_drive(src, where)
            self.assertTrue(got["name"].endswith(".mp3"),
                            f"it arrived as {got['name']}, which a piano cannot play")
            self.assertTrue((where / got["name"]).exists())
        finally:
            undo()

    def test_every_kind_it_can_make_survives_the_trip(self):
        where, undo = pretend_drive()
        try:
            for ending in (".mp3", ".m4a", ".wav", ".flac", ".aac", ".mid"):
                with self.subTest(ending=ending):
                    src = Path(tempfile.mkdtemp()) / f"Track{ending}"
                    src.write_bytes(b"x" * 2000)
                    got = usb.copy_to_drive(src, where)
                    self.assertTrue(got["name"].endswith(ending), got["name"])
        finally:
            undo()

    def test_a_name_clash_keeps_the_kind_too(self):
        where, undo = pretend_drive()
        try:
            first = Path(tempfile.mkdtemp()) / "Song.flac"
            first.write_bytes(b"one" * 500)
            second = Path(tempfile.mkdtemp()) / "Song.flac"
            second.write_bytes(b"two" * 500)
            usb.copy_to_drive(first, where)
            got = usb.copy_to_drive(second, where)
            self.assertTrue(got["name"].endswith(".flac"),
                            f"the second one arrived as {got['name']}")
            self.assertNotEqual(got["name"], "Song.flac")
        finally:
            undo()

    def test_the_same_file_twice_is_noticed_rather_than_duplicated(self):
        where, undo = pretend_drive()
        try:
            src = Path(tempfile.mkdtemp()) / "Song.mp3"
            src.write_bytes(b"same" * 500)
            usb.copy_to_drive(src, where)
            again = usb.copy_to_drive(src, where)
            self.assertTrue(again["already_there"])
            self.assertEqual(len(list(where.glob("*.mp3"))), 1)
        finally:
            undo()


class WhatThePersonAskedForHappens(unittest.TestCase):
    def job(self, **kw):
        j = engine.Job(link="https://youtu.be/" + "a" * 11, **kw)
        return j

    def test_it_goes_in_the_folder_that_was_asked_for(self):
        where, undo = pretend_drive()
        try:
            src = Path(tempfile.mkdtemp()) / "Song.mp3"
            src.write_bytes(b"x" * 3000)
            j = self.job(to_drive=str(where), drive_folder="Practice")
            engine.put_on_the_drive(j, src)
            self.assertIn("Practice", j.drive_status)
            self.assertTrue((where / "Practice" / "Song.mp3").exists(), j.drive_status)
        finally:
            undo()

    def test_a_drive_that_is_not_there_is_said_plainly_not_crashed_over(self):
        j = self.job(to_drive="/Volumes/NotPluggedIn")
        engine.put_on_the_drive(j, Path(tempfile.mkdtemp()) / "nothing.mp3")
        self.assertIn("not plugged in", j.drive_status)
        self.assertIn("History", j.drive_status, "it should say where the file still is")

    def test_waiting_gives_up_politely_rather_than_for_ever(self):
        j = self.job(to_drive="/Volumes/NotPluggedIn", wait_for_drive=True)
        was = engine.WAIT_FOR_DRIVE
        engine.WAIT_FOR_DRIVE = 0                      # do not actually wait in a test
        try:
            engine.put_on_the_drive(j, Path(tempfile.mkdtemp()) / "nothing.mp3")
        finally:
            engine.WAIT_FOR_DRIVE = was
        self.assertIn("not plugged in", j.drive_status)

    def test_a_full_drive_says_so(self):
        where, undo = pretend_drive(free=100)
        try:
            src = Path(tempfile.mkdtemp()) / "Big.wav"
            src.write_bytes(b"x" * 50_000)
            j = self.job(to_drive=str(where))
            engine.put_on_the_drive(j, src)
            self.assertIn("full", j.drive_status.lower())
        finally:
            undo()

    def test_a_locked_drive_says_so(self):
        where, undo = pretend_drive(writable=False)
        try:
            src = Path(tempfile.mkdtemp()) / "Song.mp3"
            src.write_bytes(b"x" * 2000)
            j = self.job(to_drive=str(where))
            engine.put_on_the_drive(j, src)
            self.assertIn("locked", j.drive_status.lower())
        finally:
            undo()

    def test_ejecting_is_reported_either_way(self):
        where, undo = pretend_drive()
        pushed = []
        real_eject = usb.eject
        usb.eject = lambda p: pushed.append(p)
        try:
            src = Path(tempfile.mkdtemp()) / "Song.mp3"
            src.write_bytes(b"x" * 2000)
            j = self.job(to_drive=str(where), eject_after=True)
            engine.put_on_the_drive(j, src)
            self.assertEqual(len(pushed), 1)
            self.assertIn("pushed out safely", j.drive_status)
        finally:
            usb.eject = real_eject
            undo()

    def test_an_eject_that_fails_does_not_pretend_it_worked(self):
        where, undo = pretend_drive()
        real_eject = usb.eject

        def refuse(_p):
            raise OSError("still in use")
        usb.eject = refuse
        try:
            src = Path(tempfile.mkdtemp()) / "Song.mp3"
            src.write_bytes(b"x" * 2000)
            j = self.job(to_drive=str(where), eject_after=True)
            engine.put_on_the_drive(j, src)
            self.assertIn("would not eject", j.drive_status)
            self.assertIn("Copied", j.drive_status, "the copy itself did work and should say so")
        finally:
            usb.eject = real_eject
            undo()


if __name__ == "__main__":
    unittest.main(verbosity=2)
