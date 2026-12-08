"""Convertify: a YouTube link in, an MP3 out.

Built from the same parts as Midify, and deliberately separate from it. It shares the piece that
needs constant attention, the YouTube downloader, which keeps itself current as YouTube changes,
and it shares nothing else: no AI models, no transcription, no 750 MB of machine learning.

Runs on your own machine over your own connection, like Midify. A website cannot do this: a
browser is not allowed to fetch YouTube's media, so a hosted version would mean one server doing
every download, which YouTube blocks quickly and which is a different thing legally.
"""
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Point the shared parts at Convertify's own folder before they are imported. They fall back to a
# "state" folder beside their own code, which inside an app bundle means writing into the bundle:
# that breaks its signature and macOS then calls the app damaged.
_SUPPORT = Path(os.environ.get("CONVERTIFY_SUPPORT",
                               Path.home() / "Library" / "Application Support" / "Convertify"))
os.environ.setdefault("CLAVINOVA_STATE", str(_SUPPORT / "state"))
Path(os.environ["CLAVINOVA_STATE"]).mkdir(parents=True, exist_ok=True)

import downloader  # noqa: E402
import platform_bits  # noqa: E402
import sources  # noqa: E402
import usb  # noqa: E402
from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse  # noqa: E402
from pydantic import BaseModel  # noqa: E402

PORT = int(os.environ.get("CONVERTIFY_PORT", "8766"))
# Downloads by default, because that is where a downloaded thing belongs and where people look
# for it. Pick any folder instead and Convertify remembers it.
SAVE_TO = Path(os.environ.get("CONVERTIFY_SAVE", Path.home() / "Downloads"))
WORK = Path(os.environ.get("CONVERTIFY_WORK", Path.home() / "Library" / "Application Support" /
                           "Convertify" / "work"))
STATE = Path(os.environ.get("CONVERTIFY_STATE", Path.home() / "Library" / "Application Support" /
                            "Convertify" / "state"))
FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
QUALITIES = {"320": "320k", "256": "256k", "192": "192k", "128": "128k"}


@functools.lru_cache(maxsize=1)
def aac_encoder():
    """Apple's AAC encoder when this Mac has it, ffmpeg's own otherwise.

    Measured on five minutes of stereo: ffmpeg's built-in encoder took 4.42s and Apple's took
    3.01s for the same request, and Apple's is the better encoder besides. Asked once, because
    asking ffmpeg what it can do costs about a tenth of a second and the answer never changes."""
    try:
        out = subprocess.run([FFMPEG, "-hide_banner", "-encoders"],
                             capture_output=True, text=True, timeout=20).stdout
        if re.search(r"^\s*\S+\s+aac_at\b", out, re.M):
            return "aac_at"
    except Exception:                                      # noqa: BLE001
        pass
    return "aac"

# What it can turn a video into. "keep" is the fast one: YouTube already sends m4a, so there is
# nothing to re-encode, only to copy, which takes about a second whatever the length.
FORMATS = {
    "m4a":  {"ext": ".m4a",  "label": "M4A, straight from YouTube", "fast": True},
    "mp3":  {"ext": ".mp3",  "label": "MP3, plays anywhere", "fast": False},
    "wav":  {"ext": ".wav",  "label": "WAV, uncompressed", "fast": False},
    "flac": {"ext": ".flac", "label": "FLAC, lossless and smaller", "fast": False},
    "aac":  {"ext": ".aac",  "label": "AAC", "fast": False},
    "midi": {"ext": ".mid",  "label": "MIDI, played by Midify", "fast": False},
}
# The most of a recording it will take in one go. The source may be up to four hours long; this
# is how much of it comes out the other end. It matches the number the page will accept.
MOST_SECONDS = 60 * 60
# Below this, a download is slow enough that the window should say so rather than look stuck.
SLOW_CONNECTION = 120 * 1024          # bytes per second
MIDIFY_APP = Path("/Applications/Midify.app")
MIDIFY_VENV = Path.home() / "Library" / "Application Support" / "Clavinova MIDI Maker" / "venv"
app = FastAPI()


@dataclass
class Job:
    link: str
    quality: str = "320"
    kind: str = "mp3"                 # which of FORMATS
    limit_seconds: float = None       # how much of it to take
    start_seconds: float = 0.0        # where in the recording to start taking it
    save_to: str = None               # where it goes, if not the usual place
    to_drive: str = None              # a flash drive to copy it onto as well
    drive_folder: str = ""            # a folder on it to put the file in
    eject_after: bool = False         # push it out safely once the copy is verified
    wait_for_drive: bool = False      # if it is not plugged in, hold the file until it is
    title: str = ""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    status: str = "queued"            # queued, downloading, converting, done, error, cancelled
    stage: str = "Waiting"
    progress: float = 0.0
    error: str = None
    file: str = None
    seconds: float = None
    cancelled: bool = False
    drive_status: str = None
    slow: bool = False                # the connection is dragging, worth saying so

    def public(self):
        out = {k: getattr(self, k) for k in
               ("id", "link", "quality", "kind", "title", "status", "stage", "progress", "error",
                "file", "seconds", "limit_seconds", "start_seconds")}
        out["drive_status"] = self.drive_status
        out["to_drive"] = self.to_drive
        out["slow"] = self.slow
        out["folder"] = self.save_to or str(SAVE_TO)
        return out


JOBS = {}
ORDER = []
LOCK = threading.Lock()


def safe_name(title):
    """A file name that reads well and cannot wander out of the folder."""
    clean = re.sub(r"[^\w\s().,'-]", " ", title or "Audio", flags=re.UNICODE)
    clean = re.sub(r"\s+", " ", clean).strip(" .") or "Audio"
    return clean[:120]


def unique(folder, stem, suffix=".mp3"):
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"{stem}{suffix}"
    n = 2
    while out.exists():
        out = folder / f"{stem} {n}{suffix}"
        n += 1
    return out


def convert_to(source, dest, kind, quality, title, artist, limit_seconds=None, start_seconds=0.0):
    """Turn what was downloaded into the format asked for, with its name and artist written in.

    `start_seconds` and `limit_seconds` cut a section out: where to begin, and how much of it to
    take. The seek goes before the input, which makes ffmpeg jump straight there instead of
    decoding everything on the way, so taking two minutes out of the middle of an hour costs the
    same as taking it off the front.

    The quick one is m4a: YouTube already sends m4a, so there is nothing to re-encode and the
    stream is copied as it is, which takes about a second however long the song is."""
    spec = FORMATS[kind]
    start = max(0.0, float(start_seconds or 0))
    seek = ["-ss", f"{start:.3f}"] if start else []
    cut = ["-t", str(float(limit_seconds))] if limit_seconds else []

    # A section lifted out of the middle starts and stops mid-note, so both ends are eased.
    # Eased in proportion to the piece. A fixed three second fade on a two second clip is all
    # fade and no clip, so each end gets at most a sixth of what was taken.
    shapes = []
    length = float(limit_seconds) if limit_seconds else None
    if start:
        shapes.append(f"afade=t=in:st=0:d={min(1.2, (length or 7.2) / 6):.2f}")
    if length and length > 2:
        out_for = min(3.0, length / 4)
        shapes.append(f"afade=t=out:st={length - out_for:.2f}:d={out_for:.2f}")
    fade = ["-af", ",".join(shapes)] if shapes else []
    tags = ["-metadata", f"title={title}", "-metadata", f"artist={artist}"]

    if kind == "m4a" and Path(source).suffix.lower() == ".m4a" and not fade and not start:
        codec = ["-c", "copy", "-movflags", "+faststart"]
    elif kind == "m4a":
        codec = ["-c:a", aac_encoder(), "-b:a", QUALITIES.get(quality, "320k")]
    elif kind == "mp3":
        codec = ["-c:a", "libmp3lame", "-b:a", QUALITIES.get(quality, "320k"), "-id3v2_version", "3"]
    elif kind == "wav":
        codec, tags = ["-c:a", "pcm_s16le"], []
    elif kind == "flac":
        codec = ["-c:a", "flac"]
    elif kind == "aac":
        codec = ["-c:a", aac_encoder(), "-b:a", QUALITIES.get(quality, "320k")]
    else:
        raise ValueError(f"Convertify cannot make a {kind} file.")

    def attempt(with_codec):
        cmd = ([FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
               + seek + ["-i", str(source), "-vn"] + cut + fade + with_codec + tags + [str(dest)])
        return subprocess.run(cmd, capture_output=True, text=True, timeout=1800)

    run = attempt(codec)
    chose_the_quick_one = (len(codec) >= 2 and codec[0] == "-c:a"
                           and codec[1] != "aac" and codec[1].startswith("aac"))
    if (run.returncode != 0 or not dest.exists()) and chose_the_quick_one:
        # Apple's encoder is the quick one, but it is pickier about what it will take. If it
        # will not do this particular file, ffmpeg's own always will: slower beats refused.
        dest.unlink(missing_ok=True)
        run = attempt(["-c:a", "aac"] + codec[2:])
    if run.returncode != 0 or not dest.exists():
        raise RuntimeError((run.stderr or "ffmpeg could not make that file")[-300:])
    return dest


def midify_python():
    """Midify's own Python, if Midify is installed. MIDI needs its transcription, not ffmpeg."""
    python = MIDIFY_VENV / "bin" / "python"
    code = MIDIFY_APP / "Contents" / "Resources" / "app"
    if not code.is_dir():
        code = Path.home() / "clavinova-midi" / "app"          # a copy built from the source
    return (python, code) if python.exists() and code.is_dir() else (None, None)


def to_midi(source, dest, limit_seconds=None, mode="piano"):
    """Hand the audio to Midify, which is the family member that hears notes.

    Convertify does not carry the models: that is 750 MB of machine learning, and the whole point
    of it being a separate app is that it does not need them."""
    python, code = midify_python()
    if not python:
        raise ValueError("MIDI needs Midify, which does the listening. Install Midify, then try "
                         "again: it is the other app in this family.")
    script = (
        "import sys, json\n"
        f"sys.path.insert(0, {str(code)!r})\n"
        "import pipeline\n"
        "job = pipeline.Job(title='Convertify', mode=%r, source='upload', upload_path=%r,\n"
        "                   limit_seconds=%s, split_hands=True)\n"
        "res = pipeline.process(job, %r, %r, lambda j: None)\n"
        "print(json.dumps(res))\n"
    ) % (mode, str(source), repr(float(limit_seconds)) if limit_seconds else "None",
         str(Path(source).parent), str(Path(dest).parent))
    run = subprocess.run([str(python), "-c", script], capture_output=True, text=True, timeout=3600)
    if run.returncode != 0:
        raise RuntimeError((run.stderr or "Midify could not make a MIDI of that")[-300:])
    made = json.loads(run.stdout.strip().splitlines()[-1])
    produced = Path(dest).parent / made["file"]
    if produced != dest:
        produced.replace(dest)
    return dest


# One video, several formats: the audio only has to come down once.
# Converting the same thing to MP3 and then to MIDI used to fetch it twice. The download is the
# slow part, so the second format now starts at the encoding step.
KEEP_FOR = 15 * 60            # a quarter of an hour, which covers "oh, and as a FLAC too"
KEEP_MOST = 3                 # at most three videos held back
KEEP_BYTES = 400 * 1024 * 1024
KEPT = {}                     # video id -> {"path", "when", "seconds"}
KEEP_LOCK = threading.Lock()


def kept_folder():
    return WORK / "kept"


def tidy_kept():
    """Drop what is stale, what is surplus, and anything whose file has gone."""
    with KEEP_LOCK:
        now = time.time()
        for vid, e in list(KEPT.items()):
            if now - e["when"] > KEEP_FOR or not Path(e["path"]).exists():
                KEPT.pop(vid, None)
                shutil.rmtree(Path(e["path"]).parent, ignore_errors=True)
        order = sorted(KEPT.items(), key=lambda kv: kv[1]["when"], reverse=True)
        total = 0
        for i, (vid, e) in enumerate(order):
            try:
                total += Path(e["path"]).stat().st_size
            except OSError:
                total += 0
            if i >= KEEP_MOST or total > KEEP_BYTES:
                KEPT.pop(vid, None)
                shutil.rmtree(Path(e["path"]).parent, ignore_errors=True)


def kept_source(video_id, needs_up_to):
    """The audio for this video if it is still here and has enough of the recording in it.

    Two separate rules. A long recording is only allowed through when part of it is being taken,
    so a copy fetched under that allowance must not become a way to convert the whole of
    something too long. And since a download is stopped once it has enough for the part asked
    for, what is held is often only the beginning: handing that to a job that needs more of the
    recording produced a file that stopped early. Asking for five minutes of a long video and
    then ten gave back a file with five minutes in it, and the ten minute job simply failed.

    `needs_up_to` is how far into the recording this job has to reach, in seconds, or None for
    all of it."""
    tidy_kept()
    with KEEP_LOCK:
        e = KEPT.get(video_id)
        if not e:
            return None
        if not needs_up_to and e["seconds"] and e["seconds"] > sources.MAX_SONG_SECONDS:
            return None
        p = Path(e["path"])
        if not p.exists():
            return None
        held = e.get("holds")
        if held is None:
            return None                                    # unknown: do not gamble on it
        if needs_up_to is None:
            # It wants the whole recording, so the copy has to be the whole recording.
            if e["seconds"] and held + 1.0 < e["seconds"]:
                return None
        elif held + 0.5 < needs_up_to:
            return None
        return p


def forget_kept(video_id):
    """Drop a held copy, for when it turned out not to have enough of the recording in it."""
    with KEEP_LOCK:
        e = KEPT.pop(video_id, None)
    if e:
        shutil.rmtree(Path(e["path"]).parent, ignore_errors=True)


def keep_source(video_id, src, seconds):
    """Hold on to the downloaded audio in case another format is asked for next.

    The file is moved rather than copied. The folder it was downloaded into is thrown away at the
    end of the job anyway, and a four hour recording is a few hundred megabytes: copying it would
    cost a second or two and twice the disk for no reason. Returns where it ended up, or the
    original path if it could not be kept, which is a disappointment and not a failure."""
    try:
        home = kept_folder() / video_id
        home.mkdir(parents=True, exist_ok=True)
        held = home / Path(src).name
        if held.resolve() != Path(src).resolve():
            shutil.move(str(src), str(held))
        try:
            holds = audio_seconds(held)
        except NotReadable:
            holds = None                                   # unknown, so it will not be reused
        with KEEP_LOCK:
            KEPT[video_id] = {"path": str(held), "when": time.time(), "seconds": seconds,
                              # How much of the recording this copy actually contains, which is
                              # not the same as how long the recording is once a download has
                              # been stopped early.
                              "holds": holds}
        tidy_kept()
        return held if held.exists() else Path(src)
    except Exception:                                      # noqa: BLE001
        return Path(src)                                   # holding it is a nicety, never a need


def check_it_is_real(path, kind, expected_seconds=None):
    """Refuse to call something done when the file is not a usable piece of audio.

    ffmpeg can finish with nothing to say and still leave a file that is empty, truncated by a
    full disk, or a fraction of a second long. Saying "Done" over that is worse than failing."""
    if not path.exists():
        raise RuntimeError("the file was not made")
    size = path.stat().st_size
    if size < 1024:
        raise RuntimeError(f"the file came out empty ({size} bytes). The disk may be full.")
    if kind == "midi":
        if path.read_bytes()[:4] != b"MThd":
            raise RuntimeError("that is not a MIDI file")
        return
    try:
        got = audio_seconds(path)
    except NotReadable as e:
        raise RuntimeError(f"what came out is not playable audio: {e}")
    if got is None:
        return                                             # no ffprobe to ask; size says a little
    if got < 0.5:
        raise RuntimeError(f"the audio came out {got:.1f}s long, which is nothing at all")
    if expected_seconds and got < min(expected_seconds, 30) * 0.5:
        raise RuntimeError(f"the audio came out {got:.0f}s long when it should be about "
                           f"{expected_seconds:.0f}s. It was cut short.")


@functools.lru_cache(maxsize=1)
def ffprobe():
    """The ffprobe that travels with the app, or whatever this Mac has, or nothing.

    The bundled one comes first on purpose. Looking at the system first meant that on a Mac
    with no ffprobe installed there was no ffprobe at all, and the check that a finished file
    is really audio of about the right length quietly did nothing on every copy but this one."""
    beside = Path(FFMPEG).parent / "ffprobe"
    return str(beside) if beside.exists() else (shutil.which("ffprobe") or "")


class NotReadable(Exception):
    """ffprobe was there, looked at the file, and would not read it as audio."""


def audio_seconds(path):
    """How long a file actually is, by asking ffprobe.

    None means there was no ffprobe to ask. It does not mean the file is fine. When ffprobe is
    there and refuses the file, that is an answer, and this raises: a 1 KB MP3 with no frames in
    it used to pass every check because an unreadable answer was read as no answer, and the job
    said Done over a file nothing can play."""
    probe = ffprobe()
    if not probe:
        return None
    try:
        run = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration",
                              "-of", "default=nw=1:nk=1", str(path)],
                             capture_output=True, text=True, timeout=60)
    except Exception as e:                                 # noqa: BLE001
        return None                                        # the probe itself would not run
    said = (run.stdout or "").strip()
    if said:
        try:
            return float(said)
        except ValueError:
            pass
    why = (run.stderr or "").strip().splitlines()
    raise NotReadable(why[-1][:140] if why else "ffprobe would not read it")


def put_in_place(built, dest):
    """Move the finished file to where it was asked for, picking a free name if one appeared.

    A move within one disk is instant and cannot half happen. Across disks it is a copy, so the
    name is claimed first and the copy goes to a neighbouring name and is renamed over it."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest = unique(dest.parent, dest.stem, dest.suffix)
    try:
        built.replace(dest)                                # same disk: atomic
    except OSError:
        nearly = dest.with_name(dest.name + ".part")
        shutil.copy2(built, nearly)
        nearly.replace(dest)
        built.unlink(missing_ok=True)
    return dest


# How long to hold a finished file waiting for a drive to be plugged in.
WAIT_FOR_DRIVE = 10 * 60


def pretty_time(seconds):
    """4:05, or 1:02:30 when it needs the hours."""
    seconds = int(round(float(seconds or 0)))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def put_on_the_drive(job, dest):
    """Copy the finished file onto the drive, and say honestly what happened.

    More than Midify does with a drive, because more of it matters here: the file keeps its own
    extension, it can go in a folder of its own, the drive can be pushed out safely afterwards,
    and a drive that is not plugged in yet can be waited for instead of being an error. The copy
    itself is already checked byte for byte by usb.copy_to_drive."""
    waited = 0
    while True:
        there = usb.resolve_drive(job.to_drive)
        if there or not job.wait_for_drive or waited >= WAIT_FOR_DRIVE or job.cancelled:
            break
        left = (WAIT_FOR_DRIVE - waited) // 60
        job.drive_status = f"Waiting for {Path(job.to_drive).name} to be plugged in ({left} min left)"
        time.sleep(2)
        waited += 2

    if not usb.resolve_drive(job.to_drive):
        job.drive_status = (f"{Path(job.to_drive).name} was not plugged in, so the file is only "
                            f"in your folder. It is in History when you want to send it across.")
        return

    try:
        sent = usb.copy_to_drive(dest, job.to_drive, subfolder=job.drive_folder or "")
        where = Path(job.to_drive).name
        if job.drive_folder:
            where += f" / {job.drive_folder}"
        job.drive_status = (f"Already on {where} as {sent['name']}" if sent.get("already_there")
                            else f"Copied to {where} as {sent['name']}")
    except Exception as e:                                 # noqa: BLE001
        job.drive_status = f"Could not copy to the drive: {e}"
        return

    if job.eject_after:
        try:
            usb.eject(job.to_drive)
            job.drive_status += ", and the drive was pushed out safely"
        except Exception as e:                             # noqa: BLE001
            job.drive_status += f", but it would not eject ({e})"


def work_on(job):
    folder = WORK / job.id
    folder.mkdir(parents=True, exist_ok=True)
    where = Path(job.save_to) if job.save_to else SAVE_TO
    try:
        job.status, job.stage = "downloading", "Finding the video"
        info = sources.video_info(job.link)
        job.title = info["title"]
        job.seconds = info.get("duration")

        # A section has to be inside the recording. Asking for two minutes from five minutes in,
        # on something three and a half minutes long, had ffmpeg seek past the end and write a
        # 1 KB file with no audio in it, which the job then called Done.
        if job.start_seconds and job.seconds:
            if job.start_seconds >= job.seconds:
                raise ValueError(
                    f"That section starts at {pretty_time(job.start_seconds)}, and the recording "
                    f"is only {pretty_time(job.seconds)} long. Pick a start inside it.")
            room = job.seconds - job.start_seconds
            if job.limit_seconds and job.limit_seconds > room + 1:
                # Not an error: take what is actually there.
                job.limit_seconds = round(room, 2)
                job.stage = (f"Only {pretty_time(room)} left from there, so that is what it will "
                             f"take")
        job.stage = "Downloading"

        def progress(frac, how=None):
            job.progress = round(min(0.7, 0.7 * frac), 3)
            if not how:
                return
            # Say what is actually happening. A download that is slow but alive looks identical
            # to a frozen app unless the numbers move where you can see them.
            got, total = how.get("bytes") or 0, how.get("total") or 0
            speed = how.get("speed") or 0
            bits = []
            if total:
                bits.append(f"{got / 1e6:.1f} of {total / 1e6:.1f} MB")
            if speed:
                bits.append(f"{speed / 1e3:.0f} KB/s" if speed < 1e6 else f"{speed / 1e6:.1f} MB/s")
            eta = how.get("eta")
            if eta and eta > 20:
                bits.append(f"about {eta // 60} min left" if eta >= 90 else f"{eta}s left")
            job.stage = "Downloading" + (" · " + " · ".join(bits) if bits else "")
            job.slow = bool(speed and speed < SLOW_CONNECTION)

        vid = sources.youtube_id(job.link)
        trimmed_early = False
        # How far in it has to reach: the end of the section, not its length. Taking two minutes
        # from twenty minutes in means fetching twenty two minutes and keeping two.
        needs_up_to = (job.start_seconds + job.limit_seconds) if job.limit_seconds else None
        already = kept_source(vid, needs_up_to)
        if already:
            job.stage = "Already have the audio, straight to it"
            job.progress = 0.7
            src = already
        else:
            src = sources.download_youtube_audio(vid, folder, on_progress=progress,
                                                 cancel=lambda: job.cancelled,
                                                 seconds=needs_up_to)
            src = keep_source(vid, src, job.seconds)
            trimmed_early = bool(job.limit_seconds)
        if job.cancelled:
            raise KeyboardInterrupt
        spec = FORMATS[job.kind]
        job.status = "converting"
        job.stage = "Copying it across" if spec["fast"] else f"Making the {job.kind.upper()}"
        if job.kind == "midi":
            job.stage = "Asking Midify to listen to it"
        job.progress = 0.75
        where.mkdir(parents=True, exist_ok=True)
        if not os.access(where, os.W_OK):
            raise ValueError(f"Convertify cannot write into {where}. Pick another folder.")
        dest = unique(where, safe_name(info["title"]), spec["ext"])
        # Built in the working folder and moved into place when it is finished and checked.
        # Writing straight into Downloads meant a conversion that failed half way, or ran out
        # of disk, left a broken file sitting there looking like the real thing.
        building = folder / ("built" + spec["ext"])
        def build_from(source):
            building.unlink(missing_ok=True)
            if job.kind == "midi":
                # The transcriber only knows how to take the first so many seconds, so a section
                # from the middle is cut out here first and handed over as a whole file.
                listen_to, length = Path(source), job.limit_seconds
                if job.start_seconds:
                    listen_to = folder / "section.wav"
                    convert_to(Path(source), listen_to, "wav", job.quality, info["title"],
                               info.get("channel") or "", job.limit_seconds, job.start_seconds)
                    check_it_is_real(listen_to, "wav", job.limit_seconds)
                    length = None
                to_midi(listen_to, building, length)
            else:
                convert_to(Path(source), building, job.kind, job.quality, info["title"],
                           info.get("channel") or "", job.limit_seconds, job.start_seconds)
            check_it_is_real(building, job.kind, job.limit_seconds or job.seconds)

        try:
            build_from(src)
        except RuntimeError as e:
            # Only part of the recording was fetched, and the sums came up a little short. Rare,
            # because the margin is generous, but a track that stops early is not something to
            # hand over: fetch the whole thing and do it properly.
            if not (trimmed_early and "cut short" in str(e)):
                raise
            job.stage = "Needed more of it than expected, fetching the rest"
            forget_kept(vid)
            src = sources.download_youtube_audio(vid, folder, on_progress=progress,
                                                 cancel=lambda: job.cancelled,
                                                 seconds=needs_up_to, whole_file=True)
            src = keep_source(vid, src, job.seconds)
            build_from(src)
        dest = put_in_place(building, dest)

        if job.to_drive:
            job.stage, job.progress = "Copying to the flash drive", 0.95
            put_on_the_drive(job, dest)

        job.file, job.status, job.stage, job.progress = dest.name, "done", "Done", 1.0
        job.save_to = str(where)
        note_in_history(job, dest)
        # What was asked for: show it, already picked out, in the folder it was saved to.
        platform_bits.reveal(dest)
    except KeyboardInterrupt:
        job.status, job.stage = "cancelled", "Cancelled"
    except ValueError as e:
        job.status, job.error = "error", str(e)
    except Exception as e:                                 # noqa: BLE001
        raw = str(e)
        if not job.cancelled and downloader.youtube_moved(raw):
            changed, said = downloader.update_because_it_failed(raw)
            if changed:
                job.stage = "Updating the downloader and trying again"
                try:
                    return work_on(job)
                except Exception:                          # noqa: BLE001
                    pass
        job.status = "error"
        job.error = sources.friendly_download_error(raw)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def worker():
    while True:
        job = QUEUE.get()
        if job.cancelled:
            job.status, job.stage = "cancelled", "Cancelled"
            continue
        work_on(job)


import queue as _queue  # noqa: E402

QUEUE = _queue.Queue()


class Ask(BaseModel):
    link: str
    quality: str = "320"
    kind: str = "mp3"
    limit_seconds: float | None = None
    start_seconds: float | None = 0
    save_to: str | None = None
    to_drive: str | None = None
    drive_folder: str | None = ""
    eject_after: bool | None = False
    wait_for_drive: bool | None = False


class Which(BaseModel):
    file: str
    folder: str | None = None


@app.middleware("http")
async def only_this_mac(request, call_next):
    host = (request.headers.get("host") or "").rsplit(":", 1)[0]
    if host not in ("127.0.0.1", "localhost"):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    if request.method not in ("GET", "HEAD") and request.headers.get("x-convertify") != "1":
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return await call_next(request)


@app.get("/")
def page():
    # No caching. The page changes with every update, and a browser holding on to the old one
    # means installing an update and still looking at the previous app. Midify has sent this
    # from the start; this one did not, and a stale page turned up the first time it mattered.
    return FileResponse(HERE / "page.html", headers={"Cache-Control": "no-store"})


@app.get("/api/status")
def status():
    drives = []
    try:
        drives = usb.list_drives()
    except Exception:                                      # noqa: BLE001
        pass
    return {"save_to": remembered() or str(SAVE_TO), "downloader": downloader.installed_version(),
            "qualities": list(QUALITIES), "drives": drives,
            "drive_remembered": remembered_drive(),
            "drive_folder_remembered": remembered_drive_folder(),
            "formats": {k: v["label"] for k, v in FORMATS.items()},
            "fast": [k for k, v in FORMATS.items() if v["fast"]],
            "midi_ready": bool(midify_python()[0]),
            "version": os.environ.get("CONVERTIFY_VERSION", "1.0.0"),
            "update": _update_snapshot()}


@app.get("/api/info")
def info(url: str):
    try:
        return sources.video_info(url)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:                                 # noqa: BLE001
        raise HTTPException(400, sources.friendly_download_error(str(e)))


@app.get("/api/search")
def search(q: str):
    """The same search Midify has, because it is the nicest way to find a song."""
    if sources.looks_like_link(q) or sources.youtube_id(q):
        try:
            return {"results": [sources.video_info(q)], "error": None, "pasted": True}
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:                             # noqa: BLE001
            raise HTTPException(400, sources.friendly_download_error(str(e)))
    try:
        return {"results": sources.search_youtube(q), "error": None, "pasted": False}
    except sources.SlowDown:
        raise HTTPException(429, "YouTube is asking Convertify to slow down. Try again in a minute.")
    except Exception as e:                                 # noqa: BLE001
        raise HTTPException(400, sources.friendly_download_error(str(e)))


@app.post("/api/convert")
def convert(ask: Ask):
    if ask.quality not in QUALITIES:
        raise HTTPException(400, "Pick one of the usual qualities.")
    if ask.kind not in FORMATS:
        raise HTTPException(400, "Convertify cannot make that kind of file.")
    if ask.kind == "midi" and not midify_python()[0]:
        raise HTTPException(400, "MIDI needs Midify, the other app in this family: it does the "
                                 "listening. Install Midify and this appears straight away.")
    # A second is a perfectly reasonable thing to want: a sample, a drum hit, one chord. The
    # thirty second floor came from Midify, where there is no point handing a transcriber less
    # than that, and it meant the scrubber would happily let you pick two seconds and then the
    # conversion refused it. MIDI keeps a floor, because that one really is transcription.
    if ask.limit_seconds and ask.limit_seconds < 1:
        raise HTTPException(400, "A section has to be at least a second long.")
    if ask.kind == "midi" and ask.limit_seconds and ask.limit_seconds < 10:
        raise HTTPException(400, "MIDI needs at least ten seconds to listen to.")
    if ask.limit_seconds and ask.limit_seconds > MOST_SECONDS:
        raise HTTPException(400, f"The longest piece it will take is "
                                 f"{MOST_SECONDS // 60} minutes.")
    start = float(ask.start_seconds or 0)
    if start < 0:
        raise HTTPException(400, "A section cannot start before the beginning.")
    if start and not ask.limit_seconds:
        raise HTTPException(400, "Say how much of it you want as well as where to start.")
    if start:
        # Reaching the far end of a long recording means fetching everything up to it, so the
        # end point is checked against what the downloader will take on.
        reaches = start + float(ask.limit_seconds)
        if reaches > sources.LONGEST_TO_FETCH:
            raise HTTPException(400, f"That section ends "
                                     f"{reaches / 3600:.1f} hours in, which is further than "
                                     f"this will go.")
    if ask.save_to:
        folder = Path(ask.save_to).expanduser()
        if not folder.is_dir():
            raise HTTPException(400, "That folder is not there any more. Pick another one.")
    if not sources.youtube_id(ask.link):
        raise HTTPException(400, "That does not look like a YouTube link. Copy the address from "
                                 "the browser, or from Share then Copy link.")
    if ask.save_to:
        remember(ask.save_to)
    job = Job(link=ask.link.strip(), quality=ask.quality, kind=ask.kind,
              limit_seconds=ask.limit_seconds, start_seconds=start,
              save_to=ask.save_to or remembered(), to_drive=ask.to_drive,
              drive_folder=(ask.drive_folder or "").strip(),
              eject_after=bool(ask.eject_after), wait_for_drive=bool(ask.wait_for_drive))
    with LOCK:
        JOBS[job.id] = job
        ORDER.append(job.id)
        while len(ORDER) > 40:
            old = ORDER[0]
            if JOBS.get(old) and JOBS[old].status in ("queued", "downloading", "converting"):
                break
            ORDER.pop(0)
            JOBS.pop(old, None)
    QUEUE.put(job)
    return job.public()


@app.get("/api/jobs")
def jobs():
    with LOCK:
        return [JOBS[i].public() for i in ORDER if i in JOBS][::-1]


@app.post("/api/jobs/{job_id}/cancel")
def cancel(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "No such conversion.")
    job.cancelled = True
    if job.status == "queued":
        job.status, job.stage = "cancelled", "Cancelled"
    elif job.status in ("downloading", "converting"):
        job.stage = "Stopping"
    return job.public()


@app.post("/api/reveal")
def reveal(which: Which):
    folder = Path(which.folder or remembered() or SAVE_TO)
    found = folder / Path(which.file).name
    if found.parent.resolve() != folder.resolve() or not found.is_file():
        raise HTTPException(404, "That file is not there any more.")
    platform_bits.reveal(found)
    return {"ok": True}


@app.post("/api/choose-folder")
def choose_folder():
    """The real macOS folder chooser, so picking a place feels like picking a place."""
    script = ('set chosen to choose folder with prompt "Where should Convertify put your files?"\n'
              'return POSIX path of chosen')
    run = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=300)
    picked = (run.stdout or "").strip().rstrip("/")
    if run.returncode != 0 or not picked:
        return {"ok": False, "folder": None}               # they changed their mind, which is fine
    remember(picked)
    return {"ok": True, "folder": picked}


# ---------- history: everything it has ever made ----------
# Midify keeps every song it writes and lets you find it again. This is the same idea, kept as
# a written record rather than by looking in a folder, because a converted file can be saved
# anywhere, moved afterwards, or sit next to a thousand unrelated downloads.
HISTORY_MOST = 300
HISTORY_LOCK = threading.Lock()


def history_file():
    return STATE / "history.json"


def read_history():
    try:
        rows = json.loads(history_file().read_text())
        return rows if isinstance(rows, list) else []
    except Exception:                                      # noqa: BLE001
        return []


def write_history(rows):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        tmp = history_file().with_suffix(".json.part")
        tmp.write_text(json.dumps(rows[:HISTORY_MOST]))
        tmp.replace(history_file())                        # all of it or none of it
    except Exception:                                      # noqa: BLE001
        pass


def note_in_history(job, dest):
    """Write down one finished conversion. Newest first."""
    with HISTORY_LOCK:
        rows = read_history()
        rows.insert(0, {
            "id": job.id,
            "title": job.title or dest.stem,
            "kind": job.kind,
            "file": dest.name,
            "folder": str(dest.parent),
            "link": job.link,
            "when": time.time(),
            "size": dest.stat().st_size if dest.exists() else 0,
            "seconds": job.seconds,
            "limit_seconds": job.limit_seconds,
        })
        write_history(rows)


def remember(folder):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        (STATE / "folder.txt").write_text(str(folder))
    except Exception:                                      # noqa: BLE001
        pass


def remembered():
    try:
        saved = (STATE / "folder.txt").read_text().strip()
        return saved if saved and Path(saved).is_dir() else None
    except Exception:                                      # noqa: BLE001
        return None


@app.get("/api/history")
def history():
    """Everything it has made, newest first, and whether each one is still where it was put."""
    rows = read_history()
    out = []
    for r in rows:
        here = Path(r.get("folder", "")) / r.get("file", "")
        out.append({**r, "still_there": here.is_file()})
    return out


class Forget(BaseModel):
    id: str | None = None
    all: bool = False


@app.post("/api/history/forget")
def forget(ask: Forget):
    """Take something out of the list. The file itself is yours and is never touched."""
    with HISTORY_LOCK:
        rows = read_history()
        rows = [] if ask.all else [r for r in rows if r.get("id") != ask.id]
        write_history(rows)
    return {"ok": True, "left": len(rows)}


class DriveJob(BaseModel):
    drive: str
    folder: str | None = ""


@app.get("/api/downloader")
def downloader_state():
    return downloader.state()


def _busy():
    return any(j.status in ("queued", "downloading", "converting") for j in JOBS.values())


@app.post("/api/downloader/fix")
def downloader_fix():
    """Climb the next rung by hand, for when a song will not convert and you want it sorted now.

    The same ladder the automatic path uses: the newest release first, then the newest nightly,
    which is where YouTube fixes land before they reach a release."""
    if _busy():
        raise HTTPException(400, "Let the conversion finish first, then try this.")
    rung, what = downloader.next_rung()
    if not rung:
        return {"changed": False, "said": f"The downloader is {what}. 👍"}
    changed, said = downloader.install_newest(f"asked for, trying the {rung}", channel=rung)
    downloader._climbed(rung, what)
    return {"changed": changed, "said": said, "rung": rung}


@app.post("/api/downloader/stable")
def downloader_stable():
    """Back to a release, for when a nightly turns out worse than the problem it was meant to fix."""
    if _busy():
        raise HTTPException(400, "Let the conversion finish first, then try this.")
    changed, said = downloader.back_to_stable()
    return {"changed": changed, "said": said}


@app.get("/api/drives")
def drives_now():
    """What is plugged in, with enough detail to decide anything about it."""
    out = []
    try:
        for d in usb.list_drives():
            clutter = []
            try:
                clutter = usb.mac_clutter(d["path"])
            except Exception:                              # noqa: BLE001
                pass
            out.append({**d, "clutter": len(clutter),
                        "remembered": str(d["path"]) == remembered_drive()})
    except Exception:                                      # noqa: BLE001
        pass
    return out


@app.post("/api/drive/remember")
def drive_remember(ask: DriveJob):
    """Keep using this one. It is picked again by itself next time it is plugged in."""
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        (STATE / "drive.txt").write_text(f"{ask.drive}\n{(ask.folder or '').strip()}")
    except Exception as e:                                 # noqa: BLE001
        raise HTTPException(400, f"Could not remember that drive: {e}")
    return {"ok": True}


@app.post("/api/drive/tidy")
def drive_tidy(ask: DriveJob):
    """Take the Mac's leftovers off it.

    macOS scatters ._ files, .DS_Store and Spotlight folders over a drive, and a piano lists
    some of them as songs it cannot play. This is the one piece of Midify's drive handling
    Convertify never used, and it is just as useful here."""
    if not usb.resolve_drive(ask.drive):
        raise HTTPException(400, "That drive is not plugged in.")
    try:
        found = usb.mac_clutter(ask.drive)
        if not found:
            return {"removed": 0, "said": "Nothing to tidy: that drive is already clean. ✨"}
        usb.tidy_drive(ask.drive, dry_run=False)
        left = usb.mac_clutter(ask.drive)
        gone = len(found) - len(left)
        return {"removed": gone,
                "said": f"Cleared {gone} of the Mac's leftovers off {Path(ask.drive).name}. 🧹"}
    except Exception as e:                                 # noqa: BLE001
        raise HTTPException(400, f"Could not tidy that drive: {e}")


@app.post("/api/drive/eject")
def drive_eject(ask: DriveJob):
    if not usb.resolve_drive(ask.drive):
        return {"ok": True, "said": "It is already unplugged."}
    try:
        usb.eject(ask.drive)
    except Exception as e:                                 # noqa: BLE001
        raise HTTPException(400, f"Could not eject that drive: {e}. Close anything using it.")
    return {"ok": True, "said": f"{Path(ask.drive).name} can be unplugged safely now. 👋"}


def remembered_drive():
    try:
        return (STATE / "drive.txt").read_text().splitlines()[0].strip() or None
    except Exception:                                      # noqa: BLE001
        return None


def remembered_drive_folder():
    try:
        lines = (STATE / "drive.txt").read_text().splitlines()
        return lines[1].strip() if len(lines) > 1 else ""
    except Exception:                                      # noqa: BLE001
        return ""


@app.post("/api/open-folder")
def open_folder():
    folder = Path(remembered() or SAVE_TO)
    folder.mkdir(parents=True, exist_ok=True)
    platform_bits.open_folder(folder)
    return {"ok": True}


def _update_snapshot():
    """Convertify updates itself the way Midify does, using the same machinery."""
    try:
        import updater
        return updater.UPDATER.snapshot()
    except Exception:                                      # noqa: BLE001
        return None


@app.get("/api/update")
def update_state():
    """The current situation, asked for every few seconds by the window, exactly as Midify does.
    Painting the banner once at startup left it sitting there long after it stopped being true."""
    return _update_snapshot() or {"state": "unknown"}


@app.post("/api/update/check")
def update_check():
    import updater
    return updater.UPDATER.check(manual=True)


@app.post("/api/update/install")
def update_install():
    import updater
    snap = updater.UPDATER.snapshot()
    if not snap.get("can_install"):
        raise HTTPException(400, "This copy cannot update itself. Open Convertify from your "
                                 "Applications folder, or download the new one from the releases "
                                 "page.")
    if snap.get("state") != "available":
        raise HTTPException(400, "Convertify is already the newest one. ✅")
    if any(j.status in ("queued", "downloading", "converting") for j in JOBS.values()):
        raise HTTPException(400, "Let the conversion finish first, then update.")
    # start_install, not install. It was calling a method that does not exist, so pressing
    # Update now answered 500 and nothing happened, every time, in every version so far.
    try:
        updater.UPDATER.start_install()
    except updater.UpdateError as e:
        raise HTTPException(400, str(e))
    return updater.UPDATER.snapshot()


def keep_downloader_current():
    time.sleep(60)
    while True:
        try:
            busy = lambda: any(j.status in ("queued", "downloading", "converting") for j in JOBS.values())  # noqa: E731
            downloader.routine_check(busy=busy)
        except Exception:                                  # noqa: BLE001
            pass
        time.sleep(6 * 60 * 60)


def start_background():
    for folder in (SAVE_TO, WORK, STATE):
        folder.mkdir(parents=True, exist_ok=True)
    # Audio held back for a second format belongs to the run that fetched it. A new run knows
    # nothing about it, so it would sit on the disk forever: clear it out on the way in.
    shutil.rmtree(kept_folder(), ignore_errors=True)
    for leftover in WORK.iterdir() if WORK.is_dir() else []:
        if leftover.is_dir():
            shutil.rmtree(leftover, ignore_errors=True)
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=keep_downloader_current, daemon=True).start()


if __name__ == "__main__":
    import uvicorn
    start_background()
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
