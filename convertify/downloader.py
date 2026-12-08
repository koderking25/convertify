"""Keeping the YouTube downloader current, without anyone having to think about it.

YouTube changes how it serves video every few weeks, and yt-dlp puts out a release to match,
often within days. A copy that is a month old starts refusing downloads with errors that look
like the song is at fault when it is not.

So two things happen here. Once a day, quietly, Midify looks for a newer downloader and installs
it. And when a download fails in a way that says YouTube moved something, it updates there and
then and tries the song once more, instead of handing back an error nobody can act on.

Neither ever interrupts a song: an update waits until nothing is being made.
"""
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

STATE = Path(os.environ.get("CLAVINOVA_STATE", Path(__file__).resolve().parent.parent / "state"))
RECORD = STATE / "downloader.json"
PYPI = "https://pypi.org/pypi/yt-dlp/json"

CHECK_EVERY = 24 * 60 * 60          # a day between routine checks
AFTER_FAILURE_GAP = 60 * 60         # at most one emergency update an hour, whatever goes wrong
TIMEOUT = 300

# What a download failure looks like when YouTube has changed something, rather than the song
# being private or removed. These are worth updating the downloader for; nothing else is.
YOUTUBE_MOVED = ("403", "forbidden", "nsig", "signature", "js runtime", "jsinterp",
                 "player response", "unable to extract", "challenge", "precondition check failed",
                 "sign in to confirm you", "format is not available")


def _read():
    try:
        return json.loads(RECORD.read_text())
    except Exception:                                      # noqa: BLE001
        return {}


def _write(data):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        tmp = RECORD.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        tmp.replace(RECORD)
    except Exception:                                      # noqa: BLE001
        pass


def installed_version():
    """Which yt-dlp is installed, without loading it.

    Reading the installed package's metadata gives the same answer as importing yt_dlp and
    asking it, in 41 ms against 213, and more to the point it does not drag the whole package
    into memory. This is called while the app is starting, so that mattered."""
    try:
        import importlib.metadata
        return importlib.metadata.version("yt-dlp")
    except Exception:                                      # noqa: BLE001
        pass
    try:
        import yt_dlp                                      # the long way, if metadata is missing
        return yt_dlp.version.__version__
    except Exception:                                      # noqa: BLE001
        return "unknown"


def youtube_moved(message):
    """Does this failure mean YouTube changed something, as opposed to the song being unavailable?"""
    low = (message or "").lower()
    # Checked first, and deliberately includes the age one: "sign in to confirm your age" would
    # otherwise match the bot check below and update the downloader over a video that is simply
    # age-restricted.
    if any(sure in low for sure in ("private video", "has been removed", "video unavailable",
                                    "age-restricted", "not available in your country",
                                    "confirm your age", "members-only", "is live")):
        return False
    return any(sign in low for sign in YOUTUBE_MOVED)


def parts(v):
    """A version as numbers, so two spellings of one release compare equal.

    The installed copy says 2026.08.19 where PyPI says 2026.8.19, and a nightly installs as
    2026.12.07.232651 where PyPI calls it 2026.12.7.232651.dev0. Comparing the text would call
    each of those a different release every day and reinstall the same thing for ever."""
    out = []
    for piece in (v or "").replace("-", ".").split("."):
        if not piece:
            continue
        if piece.isdigit():
            out.append(int(piece))
        elif piece.startswith(("dev", "rc", "a", "b", "post")):
            break                                          # a channel marker, not part of the number
        else:
            out.append(piece)
    return out


def same_version(a, b):
    """Is this the same release, written two ways?"""
    return bool(a) and bool(b) and parts(a) == parts(b)


def newer(a, b):
    """Is a a later release than b?"""
    return bool(a) and parts(a) > parts(b or "")


def is_nightly(v):
    return "dev" in (v or "") or bool(parts(v) and len(parts(v)) > 3)


def newest_version(timeout=15, channel="stable"):
    """What the newest downloader is called, or None if the question cannot be answered.

    Two channels. "stable" is what PyPI calls the current release. "nightly" is the newest
    pre-release, which is where YouTube fixes actually land first: when YouTube changes
    something, the fix is usually in a nightly a day or more before it is in a release. On the
    day this was written stable was 2026.12.6 and the nightly was 2026.12.7."""
    try:
        with urllib.request.urlopen(PYPI, timeout=timeout) as answer:
            body = json.load(answer)
    except Exception:                                      # noqa: BLE001
        return None
    if channel == "stable":
        return body["info"]["version"]
    pre = [v for v in body.get("releases", {}) if is_nightly(v)]
    if not pre:
        return None
    return max(pre, key=parts)


def install_newest(reason="routine", channel="stable"):
    """Install the newest downloader from a channel. Returns (changed, what to say about it)."""
    before = installed_version()
    uv = shutil.which("uv")
    pre = ["--pre"] if channel == "nightly" else []
    cmd = ([uv, "pip", "install", "--python", sys.executable, *pre, "-U", "yt-dlp[default]"] if uv
           else [sys.executable, "-m", "pip", "install", *pre, "-U", "yt-dlp[default]"])
    try:
        run = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, "The downloader update took too long and was left alone."
    record = _read()
    record.update({"last_try": time.time(), "reason": reason, "channel": channel})
    if run.returncode != 0:
        record["last_error"] = (run.stderr or "")[-300:]
        _write(record)
        return False, "The downloader could not be updated just now. Midify will try again later."
    after = _version_after_install()
    record.update({"last_success": time.time(), "version": after})
    record.pop("last_error", None)
    _write(record)
    if after and not same_version(after, before):
        return True, f"Updated the song downloader to {after}."
    return False, "The song downloader was already the newest one."


def _version_after_install():
    """Ask a fresh process, because this one already has the old downloader loaded."""
    try:
        out = subprocess.run([sys.executable, "-c",
                              "import yt_dlp;print(yt_dlp.version.__version__)"],
                             capture_output=True, text=True, timeout=60)
        return out.stdout.strip() or None
    except Exception:                                      # noqa: BLE001
        return None


def due_for_routine_check(now=None):
    now = now or time.time()
    return (now - _read().get("last_try", 0)) >= CHECK_EVERY


def allowed_after_failure(now=None):
    now = now or time.time()
    return (now - _read().get("last_try", 0)) >= AFTER_FAILURE_GAP


def routine_check(busy=lambda: False, note=None):
    """Once a day: if there is a newer downloader, install it. Never while a song is being made."""
    if not due_for_routine_check() or busy():
        return False, None
    newest = newest_version()
    if not newest:
        record = _read()
        record["last_try"] = time.time()                   # no internet; ask again tomorrow
        _write(record)
        return False, None
    if same_version(newest, installed_version()):
        record = _read()
        record.update({"last_try": time.time(), "version": newest})
        _write(record)
        return False, None
    changed, said = install_newest("newer version available")
    if changed and note:
        note(said)
    return changed, said


# One rung at a time, and no faster than this per rung. Short, because when YouTube changes
# something the person is sitting there with a song that will not convert.
RUNG_GAP = 10 * 60


def _rungs():
    return _read().get("rungs", {})


def _climbed(rung, version):
    record = _read()
    rungs = dict(record.get("rungs", {}))
    rungs[rung] = {"when": time.time(), "version": version}
    record["rungs"] = rungs
    _write(record)


def next_rung(installed=None):
    """What to try next when a download failed because YouTube moved something.

    A ladder, not a single step. First the newest release, because that is the safe thing and
    usually enough. If that is already installed, or it was tried and the download still fails,
    the newest nightly, which is where YouTube fixes actually land first. Nothing after that:
    repeating an install that did not help is not adaptation, it is just waiting.

    Returns (rung, version) or (None, why not).
    """
    installed = installed or installed_version()
    now = time.time()
    rungs = _rungs()

    stable = newest_version(channel="stable")
    if stable and newer(stable, installed):
        if now - rungs.get("stable", {}).get("when", 0) >= RUNG_GAP:
            return "stable", stable

    nightly = newest_version(channel="nightly")
    if nightly and newer(nightly, installed):
        if now - rungs.get("nightly", {}).get("when", 0) >= RUNG_GAP:
            return "nightly", nightly

    if not stable and not nightly:
        return None, "no internet"
    return None, "already on the newest there is"


def update_because_it_failed(message, busy=lambda: False, note=None):
    """A download failed in a way that says YouTube moved something. Climb a rung, if allowed."""
    if not youtube_moved(message) or busy():
        return False, None
    remember_signature(message)
    rung, what = next_rung()
    if not rung:
        if note:
            note(f"A download failed and the downloader is {what}. {message[:90]}")
        return False, None
    changed, said = install_newest(f"a download failed, trying the {rung} downloader", channel=rung)
    _climbed(rung, what)
    if note:
        note(said if changed else f"Tried the {rung} downloader and nothing changed. {message[:90]}")
    return changed, said


def back_to_stable(note=None):
    """Go back to a release, for when a nightly turns out to be worse than the problem."""
    if not is_nightly(installed_version()):
        return False, "It is already on a release, not a nightly."
    uv = shutil.which("uv")
    newest = newest_version(channel="stable")
    if not newest:
        return False, "Could not reach PyPI to find a release to go back to."
    spec = f"yt-dlp[default]=={newest}"
    cmd = ([uv, "pip", "install", "--python", sys.executable, spec] if uv
           else [sys.executable, "-m", "pip", "install", spec])
    try:
        run = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, "Going back took too long and was left alone."
    if run.returncode != 0:
        return False, "Could not go back to a release just now."
    after = _version_after_install()
    record = _read()
    record.update({"version": after, "channel": "stable", "rungs": {}})
    _write(record)
    said = f"Went back to the {after} release."
    if note:
        note(said)
    return True, said


# Failures that look like YouTube moving something but match nothing known. Kept so the list of
# signs can grow from what actually happens rather than from guesswork.
def remember_signature(message):
    low = (message or "").lower()
    if any(sign in low for sign in YOUTUBE_MOVED):
        return
    try:
        record = _read()
        seen = list(record.get("unknown", []))
        short = " ".join((message or "").split())[:160]
        if short and short not in seen:
            seen.append(short)
            record["unknown"] = seen[-12:]
            _write(record)
    except Exception:                                      # noqa: BLE001
        pass


def state():
    """For the health card."""
    record = _read()
    here = installed_version()
    return {"version": here, "last_checked": record.get("last_try"),
            "last_updated": record.get("last_success"), "last_error": record.get("last_error"),
            "channel": "nightly" if is_nightly(here) else "stable",
            "rungs": record.get("rungs", {}), "unknown": record.get("unknown", [])}
