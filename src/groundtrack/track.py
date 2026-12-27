from __future__ import annotations

import json
import operator
import os
import re
import sys
import tempfile
import warnings
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path

import numpy as np
import pandas as pd
from skyfield.api import EarthSatellite, load, wgs84
from spacetrack import SpaceTrackClient

from .types import TrackPoint
from .io import get_tle_cache_dir, get_tle_cache_path, write_json
from .exceptions import TLEAgeWarning, TLECacheNotice, TLEUnavailableError


# Space-Track's published limits that this module is written around (last
# checked 2026-12-04, https://www.space-track.org/documentation, "API Use
# Guidelines"):
#   - gp_history: one request per object for the object's lifetime. "Once you
#     download an object's history, you need to store it on your own servers;
#     do not download it again."
#   - under 30 requests per minute and 300 per hour; accounts that exceed the
#     limits may be suspended, repeat offenders permanently.
# The TLE cache below is how groundtrack keeps to the first rule. The same
# limits are explained for users in docs/spacetrack.rst; update both together.
SPACETRACK_DOCS_URL = "https://groundtrack.readthedocs.io/en/latest/spacetrack.html"

# A TLE whose epoch is further than this from the analysis start triggers
# TLEAgeWarning. Among 317 re-entries in 2025, the TLE groundtrack picked was
# this far from the window start in 8 cases (2.5%). Separately, where the TLE
# before the one picked was more than a day older (9 cases), using it instead
# moved the ground track by a median 165 km.
TLE_AGE_WARNING_HOURS = 24.0


def load_spacetrack_client(username: str | None = None, password: str | None = None) -> SpaceTrackClient:
    """
    Build a Space-Track client.

    If username/password are not passed directly, we look for:
        SPACETRACK_USER
        SPACETRACK_PASS

    Why this exists:
    ----------------
    For the library/demo, we want one clean place that handles auth instead
    of having notebook cells manually setting this every time.
    """
    username = username or os.environ.get("SPACETRACK_USER")
    password = password or os.environ.get("SPACETRACK_PASS")

    if not username or not password:
        raise ValueError(
            "Space-Track credentials not found. "
            "Pass username/password directly or set SPACETRACK_USER and SPACETRACK_PASS. "
            "If you do not have an account, register at https://www.space-track.org."
        )

    return SpaceTrackClient(identity=username, password=password)


class _LazySpaceTrackClient:
    """
    Stands in for a SpaceTrackClient and creates the real one (a login) only
    when a request is actually sent. A run served from the TLE cache then needs
    no credentials and never logs in.
    """

    def __init__(self, username: str | None, password: str | None):
        self._username = username
        self._password = password
        self._client = None

    def close(self):
        """Log out and close the real client's connection, if one was created."""
        client = self.__dict__.get("_client")
        if client is None:
            return
        self.__dict__["_client"] = None
        close = getattr(client, "close", None)
        if close is None:
            return
        try:
            close()
        except Exception:
            # The TLE is already in hand; a failed logout must not lose it.
            # SpaceTrackClient.close() logs out before closing its connection,
            # so after a failed logout close the connection directly.
            connection = getattr(client, "client", None)
            try:
                if connection is not None:
                    connection.close()
            except Exception:
                pass

    def __getattr__(self, name):
        # Only reached for attributes not set in __init__, i.e. client methods.
        # Private and special names never log in: copy, pickle and introspection
        # probe those, sometimes before __init__ has run.
        if name.startswith("_"):
            raise AttributeError(name)
        client = self.__dict__.get("_client")
        if client is None:
            client = load_spacetrack_client(username=self._username, password=self._password)
            self.__dict__["_client"] = client
        return getattr(client, name)


def _normalize_norad_id(norad_id) -> int:
    """
    The NORAD catalog number as a plain positive int.

    Every cache file name and record is built from this value, so the
    same object must always produce the same one: 56873, 56873.0 (pandas turns
    an ID column with gaps into floats), numpy integers and "56873" are all
    the same object. Without this, each spelling would get its own cache
    entry and its own Space-Track request.
    """
    if isinstance(norad_id, (bool, np.bool_, bytes, bytearray)):
        raise TypeError(f"NORAD ID must be a number or digit string, got {norad_id!r}")
    if isinstance(norad_id, str):
        text = norad_id.strip()
        if not (text.isascii() and text.isdigit()):
            raise ValueError(f"NORAD ID must be a positive integer, got {norad_id!r}")
        value = int(text)
    else:
        try:
            value = operator.index(norad_id)
        except TypeError:
            # Exact, so 56873.0 passes but a Decimal a hair off a whole number,
            # nan and inf do not.
            try:
                exact = Fraction(norad_id)
            except (TypeError, ValueError, OverflowError):
                raise TypeError(
                    f"NORAD ID must be a number or digit string, got {norad_id!r}"
                ) from None
            if exact.denominator != 1:
                raise ValueError(f"NORAD ID must be a whole number, got {norad_id!r}")
            value = int(exact)
    if not 0 < value <= _MAX_NORAD_ID:
        raise ValueError(
            f"NORAD ID must be between 1 and {_MAX_NORAD_ID} (the largest a TLE can "
            f"carry), got {norad_id!r}"
        )
    return value


def _cache_key(norad_id: int, analysis_start_utc: datetime, lookback_days: int) -> str:
    """
    Build a deterministic cache filename for the TLE request.

    Why:
    ----
    We want the cache naming to reflect:
        - object ID
        - the start of the analysis window
        - how far back we looked for candidate TLEs
    """
    t = analysis_start_utc.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"norad{norad_id}_t0{t}_lb{lookback_days}d.tle"


def _parse_first_tle_pair(tle_text: str):
    """
    Find the first valid TLE pair in a response.

    Handles cases where the response contains:
        - name lines
        - multiple TLE blocks
        - blank lines

    Returns:
        (line1, line2) or (None, None)

    Why:
    ----
    Space-Track responses are not always just two clean lines, so this makes
    the extraction step more robust.
    """
    lines = [ln.strip() for ln in tle_text.splitlines() if ln.strip()]

    for i in range(len(lines) - 1):
        if lines[i].startswith("1 ") and lines[i + 1].startswith("2 "):
            return lines[i], lines[i + 1]

    return None, None


def _all_tle_pairs(tle_text: str) -> list[tuple[str, str]]:
    """Every consecutive ``1 ``/``2 `` line pair in a text, in order."""
    lines = [ln.strip() for ln in tle_text.splitlines() if ln.strip()]
    return [
        (a, b) for a, b in zip(lines, lines[1:]) if a.startswith("1 ") and b.startswith("2 ")
    ]


# Alpha-5 letters for catalog numbers above 99999 (I and O are skipped so they
# are not confused with 1 and 0): "A0058" is 100058, "Z9999" is 339999.
_ALPHA5 = {c: 10 + i for i, c in enumerate("ABCDEFGHJKLMNPQRSTUVWXYZ")}
_MAX_NORAD_ID = 339999


def _tle_checksum_ok(line: str) -> bool:
    """Check the TLE checksum: digits summed, each '-' counts 1, mod 10, over
    the first 68 characters, against the digit in column 69."""
    digits = "0123456789"
    if len(line) < 69 or line[68] not in digits:
        return False
    total = sum(int(c) if c in digits else (1 if c == "-" else 0) for c in line[:68])
    return total % 10 == int(line[68])


def _tle_catalog_number(line: str) -> int:
    """Catalog number from columns 3-7 of either TLE line, Alpha-5 aware."""
    field = line[2:7]
    if field[0] in _ALPHA5:
        return _ALPHA5[field[0]] * 10000 + int(field[1:])
    return int(field)


def _tle_epoch_utc(line1: str) -> datetime:
    """Epoch from TLE line 1 (YYDDD.DDDDDDDD; years 57-99 are 19xx)."""
    yy = int(line1[18:20])
    year = 1900 + yy if yy >= 57 else 2000 + yy
    day = float(line1[20:32])
    return datetime(year, 1, 1, tzinfo=timezone.utc) + timedelta(days=day - 1)


def _validate_tle(line1: str | None, line2: str | None, norad_id: int) -> str | None:
    """Return None if the pair is a valid TLE for ``norad_id``, else a reason."""
    if not (line1 and line2):
        return "no TLE pair found"
    if not (line1.isascii() and line2.isascii()):
        return "TLE contains non-ASCII characters"
    if not (_tle_checksum_ok(line1) and _tle_checksum_ok(line2)):
        return "TLE checksum is wrong"
    try:
        numbers = (_tle_catalog_number(line1), _tle_catalog_number(line2))
        day = float(line1[20:32])
        if not 1.0 <= day < 367.0:
            raise ValueError(f"epoch day {day} out of range")
        _tle_epoch_utc(line1)
    except (ValueError, IndexError, OverflowError):
        return "TLE fields cannot be read"
    if numbers[0] != numbers[1]:
        return f"TLE lines 1 and 2 carry different catalog numbers ({numbers[0]}, {numbers[1]})"
    if numbers[0] != int(norad_id):
        return f"TLE is for catalog number {numbers[0]}, not {norad_id}"
    return None


def _read_supplied_tle(tle, norad_id: int) -> tuple[str, str]:
    """
    The ``(line1, line2)`` a caller passed as ``tle=``: a pair of lines, or a
    path to a file holding exactly one TLE for the object (name and blank lines
    allowed). Everything is checked here, before anything is written.
    """
    if isinstance(tle, (tuple, list)):
        if len(tle) != 2:
            raise ValueError(
                f"tle must be (line1, line2) or a file path; got a sequence of {len(tle)} "
                f"items (leave out any name line)."
            )
        if not all(isinstance(line, str) for line in tle):
            raise TypeError("tle=(line1, line2) must hold two strings.")
        line1, line2 = (line.strip() for line in tle)
        if not (line1.startswith("1 ") and line2.startswith("2 ")):
            raise ValueError("In tle=(line1, line2), line 1 must start with '1 ' and line 2 with '2 '.")
    elif isinstance(tle, (str, os.PathLike)):
        if isinstance(tle, str) and not tle.strip():
            raise ValueError("tle is an empty string; pass tle=(line1, line2) or a file path.")
        path = Path(tle).expanduser()
        if isinstance(tle, str) and ("\n" in tle or tle.lstrip().startswith("1 ")):
            try:
                is_file = "\n" not in tle and path.is_file()
            except OSError:              # e.g. a long block of text: "file name too long"
                is_file = False
            if not is_file:
                raise ValueError(
                    "tle looks like TLE text in one string; pass tle=(line1, line2) or a file path."
                )
        # utf-8-sig drops the byte-order mark some editors (e.g. Notepad) write.
        pairs = _all_tle_pairs(path.read_text(encoding="utf-8-sig", errors="replace"))

        def for_object(pair):
            try:
                return _tle_catalog_number(pair[0]) == norad_id
            except (ValueError, IndexError):
                return False
        # Valid copies first (stable), so a copy of the TLE that differs only in
        # a damaged checksum or element-set number never wins over a good copy.
        candidates = sorted((pair for pair in pairs if for_object(pair)),
                            key=lambda pair: _validate_tle(*pair, norad_id) is not None)
        mine = []
        for pair in candidates:
            # The same TLE listed twice (or from two sources) counts once.
            if not any(_same_orbit(*pair, *kept) for kept in mine):
                mine.append(pair)
        if len(mine) != 1:
            damaged = sum(_validate_tle(*pair, norad_id) is not None for pair in mine)
            raise ValueError(
                f"{path} must hold exactly one TLE for NORAD {norad_id}; it holds {len(mine)} "
                f"(TLEs for other objects are ignored)"
                + (f", of which {damaged} fail the checksum or format check" if damaged else "")
                + "."
            )
        line1, line2 = mine[0]
    else:
        raise TypeError(f"tle must be (line1, line2) or a file path, got {type(tle).__name__}.")

    problem = _validate_tle(line1, line2, norad_id)
    if problem:
        raise ValueError(f"The supplied TLE cannot be used ({problem}).")
    return line1, line2


def _same_orbit(a1: str, a2: str, b1: str, b2: str) -> bool:
    """
    True if two TLEs describe the same orbit. The element-set number (line 1
    columns 65-68) and both checksums are ignored: copies of one TLE from
    different Space-Track sources (GP, gp_history, the yearly bulk files)
    differ only there.
    """
    return a1[:64] == b1[:64] and a2[:68] == b2[:68]


def _save_user_tle(tle_dir: Path, norad_id: int, line1: str, line2: str):
    """
    Save a supplied TLE as ``norad{N}_user_{EPOCH}.tle`` and return
    ``(path, line1, line2, reused)``. An existing file with the same orbit is
    reused (``reused`` is True), and its lines are returned so the path holds
    exactly the TLE used. Nothing else in the cache, in particular the request
    record, is touched.
    """
    epoch = _tle_epoch_utc(line1).strftime("%Y%m%dT%H%M%SZ")
    path = tle_dir / f"norad{norad_id}_user_{epoch}.tle"
    if path.exists():
        try:
            old1, old2 = _parse_first_tle_pair(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            old1 = old2 = None
        if (_validate_tle(old1, old2, norad_id) is None
                and _same_orbit(line1, line2, old1, old2)):
            return path, old1, old2, True
        raise ValueError(
            f"{path} already holds a different TLE for the same epoch (to the second), or "
            f"cannot be read. groundtrack will not overwrite it. If it was wrong, delete it "
            f"and run again."
        )
    _atomic_write_text(path, line1 + "\n" + line2 + "\n")
    return path, line1, line2, False


def _read_run_record(folder):
    """
    The TLE lines and run parameters recorded in ``folder/track_metadata.json``,
    or None if the folder has no record yet. A record that cannot be read
    raises: groundtrack then cannot tell what produced the data in the folder.
    """
    path = Path(folder) / "track_metadata.json"
    if not path.exists():
        return None

    def when(text):
        # Python 3.10's fromisoformat does not accept a trailing "Z".
        return _as_utc(datetime.fromisoformat(text.replace("Z", "+00:00")))
    try:
        old = json.loads(path.read_text(encoding="utf-8"))
        line1, line2 = old["line1"], old["line2"]
        if not (isinstance(line1, str) and isinstance(line2, str)):
            raise TypeError("TLE lines are not text")
        step = old.get("step_seconds")
        if step is not None and (isinstance(step, bool) or not isinstance(step, (int, float))):
            raise TypeError("step_seconds is not a number")
        return {"path": path, "line1": line1, "line2": line2, "step_seconds": step,
                "start": when(old["analysis_start_utc"]), "end": when(old["analysis_end_utc"])}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise ValueError(
            f"{path} cannot be read, so groundtrack cannot tell which TLE and window "
            f"produced the data in {Path(folder)}. Use a new event_name (or "
            f"save_metadata_dir), or delete that folder and run again."
        ) from None


def _refuse_run_folder(record, what: str):
    folder = record["path"].parent
    raise ValueError(
        f"{folder} already holds a run with a different {what} (recorded in "
        f"{record['path'].name}). Boxes already downloaded there are skipped (and with "
        f"overwrite_existing=True, boxes the new track no longer covers stay), so the "
        f"folder would mix data from the earlier track with a record naming the new "
        f"one. Use a new event_name (or save_metadata_dir), or delete that folder and "
        f"run again."
    )


def _check_run_window(record, start_utc: datetime, end_utc: datetime, step_seconds) -> None:
    """Refuse a run folder recorded for another analysis window or time step."""
    if record is None:
        return
    differs = [name for name, bad in (
        ("window", (record["start"], record["end"]) != (start_utc, end_utc)),
        ("step_seconds", record["step_seconds"] is not None
                         and record["step_seconds"] != step_seconds),
    ) if bad]
    if differs:
        _refuse_run_folder(record, " and ".join(differs))


def _check_run_tle(record, line1: str, line2: str) -> None:
    """
    Refuse a run folder recorded for another TLE. Copies of one TLE that differ
    only in element-set number and checksum count as the same TLE.
    """
    if record is not None and not _same_orbit(line1, line2, record["line1"], record["line2"]):
        _refuse_run_folder(record, "TLE")


def _supply_hint(norad_id: int, tle_dir: Path) -> str:
    """The part of every TLE error that tells the user what they can do."""
    return (f"To use a TLE you obtained yourself, for example by looking up NORAD ID "
            f"{norad_id} on space-track.org, pass it as tle=(line1, line2) to run_pipeline "
            f"or build_track_from_norad, or save its two lines as "
            f"{tle_dir / f'norad{norad_id}_manual.tle'}. See {SPACETRACK_DOCS_URL}")


def _read_cached_tles(tle_dir: Path, norad_id: int):
    """
    Every cached TLE for one object, whatever window or lookback it was saved
    under, as (path, line1, line2, epoch) sorted by file name.

    A file that is not a valid TLE for this object raises instead of being
    skipped: repairing it with a new request would spend the object's one
    Space-Track history request.
    """
    entries = []
    for path in sorted(tle_dir.glob(f"norad{norad_id}_*.tle")):
        l1, l2 = _parse_first_tle_pair(path.read_text(encoding="utf-8", errors="replace"))
        problem = _validate_tle(l1, l2, norad_id)
        if problem:
            raise TLEUnavailableError(
                f"The cached TLE file {path} cannot be used ({problem}). groundtrack will "
                f"not replace it with a new Space-Track request, because Space-Track allows "
                f"one history request per object. Fix or remove that file. "
                + _supply_hint(norad_id, tle_dir)
            )
        entries.append((path, l1, l2, _tle_epoch_utc(l1)))
    return entries


def _lookup_cached_tle(tle_dir: Path, norad_id: int, analysis_start_utc: datetime,
                       exact_path: Path, selection: str = "before"):
    """
    Serve a TLE from the cache by object, or return None if the object has
    nothing cached. Raises if the object has cached TLEs but none usable.

    With ``selection="before"`` (the default):

    1. A valid file for the exact request (same start and lookback) wins, so a
       rerun returns exactly what earlier versions returned.
    2. Otherwise the newest TLE epoch at or before the window start, across all
       of the object's files. Equal epochs resolve to the first file by name.

    With ``selection="nearest"``: the TLE whose epoch is closest to the window
    start, before or after it (ties go to the earlier epoch, then the first file
    by name). Whether a request is needed does not depend on the selection.
    """
    if selection == "nearest":
        entries = _read_cached_tles(tle_dir, norad_id)
        if entries:
            path, l1, l2, _ = min(
                entries, key=lambda e: (abs(e[3] - analysis_start_utc), e[3], e[0].name)
            )
            return l1, l2, path
        return _lookup_record_only(tle_dir, norad_id)

    # Fast path for a rerun: the exact file wins anyway, so read only it rather
    # than scanning the whole cache folder (one stat instead of a directory scan).
    if exact_path.is_file():
        l1, l2 = _parse_first_tle_pair(exact_path.read_text(encoding="utf-8", errors="replace"))
        if _validate_tle(l1, l2, norad_id) is None:
            return l1, l2, exact_path
        # Damaged: fall through, so the full scan below raises naming it.

    entries = _read_cached_tles(tle_dir, norad_id)

    usable = [e for e in entries if e[3] <= analysis_start_utc]
    if usable:
        best = max(e[3] for e in usable)
        path, l1, l2, _ = next(e for e in usable if e[3] == best)
        return l1, l2, path

    hint = _supply_hint(norad_id, tle_dir)
    if entries:
        epochs = ", ".join(sorted({e[3].strftime("%Y-%m-%dT%H:%M:%SZ") for e in entries}))
        raise TLEUnavailableError(
            f"NORAD {norad_id} already has cached TLEs (epochs {epochs}), but none is at or "
            f"before the analysis start {analysis_start_utc:%Y-%m-%dT%H:%M:%SZ}. groundtrack "
            f"does not request objects it already has TLEs for, because Space-Track allows "
            f"one history request per object. To use the closest cached TLE anyway, even though "
            f"it is from after the start, pass tle_selection=\"nearest\". " + hint
        )

    return _lookup_record_only(tle_dir, norad_id)


def _lookup_record_only(tle_dir: Path, norad_id: int):
    """
    The object has no TLE file: None if it has no request record either (so
    the one request may be sent), otherwise raise with what the record says.
    """
    hint = _supply_hint(norad_id, tle_dir)
    record_path = _record_path(tle_dir, norad_id)
    record = _read_record(record_path, norad_id)
    if record is None:
        return None

    # The object used its request but no TLE file of it is left.
    last = record["requests"][-1]
    when = last.get("requested_utc", "an earlier run")
    if last.get("outcome") == "ok":
        reason = (f"its TLE file {tle_dir / str(last.get('file'))} is missing. Restore it from "
                  f"a backup, or supply a TLE yourself.")
    elif last.get("outcome") == "error":
        reason = (f"handling Space-Track's answer failed ({last.get('error', 'unknown error')}), "
                  f"so no TLE was saved.")
    else:
        reason = "Space-Track answered with no usable TLE."
    raise TLEUnavailableError(
        f"NORAD {norad_id} was already requested from Space-Track on {when} (recorded in "
        f"{record_path}), and {reason} groundtrack will not ask again, because Space-Track "
        f"allows one history request per object. " + hint
    )


def _record_path(tle_dir: Path, norad_id: int) -> Path:
    return tle_dir / f"norad{norad_id}.json"


def _read_record(record_path: Path, norad_id: int):
    """The object's request record, None if there is none. A damaged record
    raises: without it groundtrack cannot tell whether the request was used."""
    if not record_path.exists():
        return None
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
        requests = record.get("requests") if isinstance(record, dict) else None
        if not (isinstance(requests, list) and requests
                and all(isinstance(r, dict) for r in requests)):
            raise ValueError("not a groundtrack request record")
    except ValueError as exc:
        raise TLEUnavailableError(
            f"The request record {record_path} cannot be read ({exc}). Without it groundtrack "
            f"cannot tell whether NORAD {norad_id} was already requested, and Space-Track "
            f"allows one history request per object, so it will not send one. Fix or remove "
            f"that file. "
            + _supply_hint(norad_id, record_path.parent)
        ) from exc
    return record


def _atomic_write_text(path: Path, text: str) -> None:
    """
    Write ``text`` to ``path`` so that the file is either complete or absent.

    A half-written TLE file or record would later count as damaged and block
    the object (a damaged file is never repaired with a new request), so the
    text goes to a temporary file in the same folder that is then moved into
    place in one step. The temporary name starts with a dot and never matches
    the cache's ``norad{N}_*.tle`` lookup.
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".tmp-{path.name}-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    # Make the rename itself durable, so a power cut cannot undo a save that
    # already returned. Folders cannot be opened this way on Windows, and some
    # file systems refuse; the file contents are already synced either way.
    if os.name == "posix":
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass


def _append_request_record(record_path: Path, norad_id: int, entry: dict) -> None:
    """Add one request to the object's record (written atomically)."""
    record = {"schema": 1, "norad_id": int(norad_id), "requests": []}
    if record_path.exists():
        record = json.loads(record_path.read_text(encoding="utf-8"))
    record["requests"].append(entry)
    _atomic_write_text(record_path, json.dumps(record, indent=2) + "\n")


def _request_and_cache_tle(st, norad_id: int, analysis_start_utc: datetime,
                           lookback_days: int, tle_dir: Path, cache_path: Path):
    """
    Send the object's one gp_history request, cache the TLE, record the request.

    If Space-Track answers with no usable TLE, that is recorded too and raises,
    so the request is never sent again. If the call fails before any answer
    (login, network or server error), the exception propagates and nothing is
    written: no request was used, so a later run may try again.
    """
    from . import __version__

    start_dt = analysis_start_utc - timedelta(days=lookback_days)
    start = start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    end = analysis_start_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    tle_text = st.gp_history(
        norad_cat_id=norad_id,
        epoch=f"{start}--{end}",
        orderby="epoch desc",
        limit=10,
        format="tle",
    )

    # From here on Space-Track has answered, so the request is used whatever
    # happens next. If handling the answer fails unexpectedly, record that
    # before re-raising, so the next run does not request the object again.
    record_path = _record_path(tle_dir, norad_id)
    entry = {
        "class": "gp_history",
        "epoch_range": f"{start}--{end}",
        "limit": 10,
        "requested_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "groundtrack_version": __version__,
    }
    recorded = False
    try:
        if isinstance(tle_text, bytes):
            tle_text = tle_text.decode("utf-8", errors="replace")
        elif tle_text is None:
            tle_text = ""
        elif not isinstance(tle_text, str):
            tle_text = str(tle_text)

        lines = [ln.strip() for ln in tle_text.splitlines() if ln.strip()]
        entry["tles_returned"] = sum(
            1 for a, b in zip(lines, lines[1:]) if a.startswith("1 ") and b.startswith("2 ")
        )

        l1, l2 = _parse_first_tle_pair(tle_text)
        problem = _validate_tle(l1, l2, norad_id)
        if problem:
            entry.update(outcome="empty" if l1 is None else "invalid",
                         response_chars=len(tle_text), file=None)
            recorded = True
            _append_request_record(record_path, norad_id, entry)
            raise TLEUnavailableError(
                f"Space-Track answered the history request for NORAD {norad_id} ({start} to "
                f"{end}) with no usable TLE ({problem}). This is recorded in {record_path}, and "
                f"groundtrack will not ask again, because Space-Track allows one history request "
                f"per object. " + _supply_hint(norad_id, tle_dir)
            )

        # TLE first, record second: if the process stops in between, the TLE
        # file alone already marks the object as requested.
        _atomic_write_text(cache_path, l1 + "\n" + l2 + "\n")
        entry.update(outcome="ok", file=cache_path.name)
        recorded = True
        _append_request_record(record_path, norad_id, entry)
    except BaseException as exc:
        # If the TLE file already landed, it marks the object by itself and
        # an "error" record would misdescribe what happened.
        if not recorded and not cache_path.exists():
            entry.update(outcome="error", error=f"{type(exc).__name__}: {exc}"[:300], file=None)
            try:
                _append_request_record(record_path, norad_id, entry)
            except Exception:
                pass  # the original error matters more; a TLE file may still mark the object
        raise

    return l1, l2, cache_path


def fetch_tle_best_before_cached(
    st: SpaceTrackClient,
    norad_id: int,
    analysis_start_utc: datetime,
    base_cache_dir: str | Path,
    lookback_days: int = 30,
    selection: str = "before",
):
    """
    Return a TLE for the object whose epoch is <= analysis_start_utc: the one
    cached for this exact start and lookback if present, otherwise the newest
    such TLE in the cache, otherwise one freshly requested from Space-Track.

    With ``selection="nearest"``, the cached TLE whose epoch is closest to
    analysis_start_utc is returned instead, even if it is after it. Whether a
    request is sent does not depend on the selection.

    Workflow:
        1. Look in the cache for any TLE of this object, whatever window or
           lookback it was saved under
        2. Only if the object has nothing cached, query Space-Track gp_history
        3. Take the first valid TLE pair
        4. Save it to cache
        5. Return the pair

    Returns ``(line1, line2, cache_path)``, where ``cache_path`` is a file
    whose TLE is the one returned.

    Space-Track allows one gp_history request per object for its lifetime,
    so once an object has anything in the cache this never queries it again;
    see ``SPACETRACK_DOCS_URL``. Raises ``TLEUnavailableError`` when that rule
    leaves no usable TLE.

    Why this exists:
    ----------------
    This is one of the most important pieces of the whole front end:
        - we want the best TLE right before our analysis window
        - we must not repeat Space-Track history requests
        - we want this logic to be reusable in the library
    """
    norad_id = _normalize_norad_id(norad_id)
    _check_selection(selection)
    analysis_start_utc = _as_utc(analysis_start_utc)
    tle_dir = _open_tle_cache(base_cache_dir)
    line1, line2, cache_path, _, _ = _cached_or_requested_tle(
        st, norad_id, analysis_start_utc, base_cache_dir, lookback_days, tle_dir, selection
    )
    return line1, line2, cache_path


def _caller_stacklevel() -> int:
    """
    The ``stacklevel`` that makes a warning point at the first frame outside
    the groundtrack package, so it names the user's own line whether they
    called run_pipeline, build_track_from_norad or fetch_tle_best_before_cached.
    Call it from the function that calls ``warnings.warn``.
    """
    package_dir = os.path.dirname(os.path.abspath(__file__))
    frame = sys._getframe(1)            # the function about to warn
    level = 1
    while frame is not None and os.path.dirname(os.path.abspath(frame.f_code.co_filename)) == package_dir:
        frame = frame.f_back
        level += 1
    return level


def _as_utc(dt: datetime) -> datetime:
    """A timezone-aware UTC datetime; a naive one is taken to be UTC already."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _open_tle_cache(base_cache_dir: str | Path) -> Path:
    """
    The TLE cache folder, created if needed. Creating it emits TLECacheNotice,
    pointed at the user's code that called groundtrack.
    """
    is_new_cache = not (Path(base_cache_dir) / "tle").is_dir()
    tle_dir = get_tle_cache_dir(base_cache_dir)
    if is_new_cache:
        # A new folder knows nothing about earlier requests, so a typo or a
        # fresh path is the easiest way to repeat one. Say so when it happens.
        warnings.warn(
            TLECacheNotice(
                f"Created a new TLE cache at {tle_dir}. groundtrack records there which "
                f"objects have used their one Space-Track history request. Reuse this "
                f"cache_dir for every run and environment, and do not delete it, or the "
                f"same objects can be requested again. See {SPACETRACK_DOCS_URL}"
            ),
            stacklevel=_caller_stacklevel(),
        )
    return tle_dir


TLE_SELECTIONS = ("before", "nearest")


def _check_selection(selection: str) -> str:
    """Reject an unknown TLE selection before any cache folder is touched."""
    if selection not in TLE_SELECTIONS:
        raise ValueError(
            f"TLE selection must be one of {TLE_SELECTIONS}, got {selection!r}: \"before\" "
            f"uses the newest cached TLE at or before the analysis start, \"nearest\" the "
            f"one closest to it in either direction."
        )
    return selection


def _tle_origin(path: Path, norad_id: int) -> str:
    """Where a cached TLE file came from, inferred from its name alone: a Space-Track request
    (``norad{N}_t0..._lb{D}d.tle``), the caller via ``tle=`` (``norad{N}_user_...``),
    or anything else placed in the cache by hand."""
    name = Path(path).name
    if re.fullmatch(rf"norad{norad_id}_t0\d{{8}}T\d{{6}}Z_lb[\d.]+d\.tle", name):
        return "space-track"
    if name.startswith(f"norad{norad_id}_user_"):
        return "user"
    return "manual"


def _cached_or_requested_tle(st, norad_id: int, analysis_start_utc: datetime,
                             base_cache_dir: str | Path, lookback_days: int, tle_dir: Path,
                             selection: str = "before"):
    """
    The TLE for one object and window, as
    ``(line1, line2, cache_path, origin, from_cache)``: from the cache if the
    object has anything there, otherwise from the object's one Space-Track request.
    """
    cache_path = get_tle_cache_path(
        base_cache_dir,
        _cache_key(norad_id, analysis_start_utc, lookback_days),
    )

    # 1) Cache hit for this object, from any earlier request
    cached = _lookup_cached_tle(tle_dir, norad_id, analysis_start_utc, cache_path, selection)
    if cached is not None:
        line1, line2, path = cached
        return line1, line2, path, _tle_origin(path, norad_id), True

    # 2) Nothing cached: the object's one history request, cached and recorded.
    # Not safe for two runs on the same object at once; groundtrack is meant to
    # run one job at a time per machine (see the Space-Track docs page).
    line1, line2, path = _request_and_cache_tle(
        st, norad_id, analysis_start_utc, lookback_days, tle_dir, cache_path
    )
    return line1, line2, path, "space-track", False


def build_satellite_from_tle(
    line1: str,
    line2: str,
    norad_id: int | None = None,
    name: str | None = None,
):
    """
    Build a Skyfield EarthSatellite object from a TLE pair.

    Why:
    ----
    This keeps the TLE -> Skyfield conversion separate from the rest of the
    library logic, which makes testing easier.
    """
    ts = load.timescale()

    if name is None:
        if norad_id is not None:
            name = f"OBJECT ({norad_id})"
        else:
            name = "SATELLITE"

    sat = EarthSatellite(line1, line2, name, ts)
    return sat, ts


def propagate_satellite_to_dataframe(
    sat,
    ts,
    start_utc: datetime,
    end_utc: datetime,
    step_seconds: int = 1,
) -> pd.DataFrame:
    """
    Propagate a satellite and return a dataframe of:
        time_utc, lat_deg, lon_deg, alt_km

    Why this exists:
    ----------------
    This mirrors the notebook logic closely and is still useful because:
        - dataframe output is convenient for sanity checks
        - it is easy to save or inspect
        - then we can convert that output into TrackPoint objects
    """
    if start_utc.tzinfo is None:
        start_utc = start_utc.replace(tzinfo=timezone.utc)
    else:
        start_utc = start_utc.astimezone(timezone.utc)

    if end_utc.tzinfo is None:
        end_utc = end_utc.replace(tzinfo=timezone.utc)
    else:
        end_utc = end_utc.astimezone(timezone.utc)

    if end_utc <= start_utc:
        raise ValueError("end_utc must be later than start_utc")

    if step_seconds <= 0:
        raise ValueError("step_seconds must be positive")

    total_seconds = int((end_utc - start_utc).total_seconds())

    times = ts.utc([
        start_utc + timedelta(seconds=i)
        for i in range(0, total_seconds + 1, step_seconds)
    ])

    # Propagate orbit, then convert to Earth lat/lon/alt
    g = wgs84.subpoint(sat.at(times))

    df = pd.DataFrame({
        "time_utc": [t.utc_iso() for t in times],
        "lat_deg": g.latitude.degrees,
        "lon_deg": g.longitude.degrees,
        "alt_km": g.elevation.km,
    })

    return df


def dataframe_to_track_points(df: pd.DataFrame) -> list[TrackPoint]:
    """
    Convert a propagation dataframe into TrackPoint objects.

    Why this exists:
    ----------------
    The rest of the library is built around TrackPoint objects, so this is
    the bridge from propagation output into the tiling / download pipeline.
    """
    track_times = [
        datetime.fromisoformat(t.replace("Z", "+00:00")).astimezone(timezone.utc)
        for t in df["time_utc"].tolist()
    ]

    track_lats = df["lat_deg"].tolist()
    track_lons = df["lon_deg"].tolist()
    track_alts = df["alt_km"].tolist()

    track_points = [
        TrackPoint(
            time=t,
            lat=float(lat),
            lon=float(lon),
            altitude_km=float(alt),
        )
        for t, lat, lon, alt in zip(track_times, track_lats, track_lons, track_alts)
    ]

    return track_points


def build_track_from_norad(
    norad_id: int,
    analysis_start_utc: datetime,
    analysis_end_utc: datetime,
    base_cache_dir: str | Path,
    lookback_days: int = 7,
    step_seconds: int = 1,
    username: str | None = None,
    password: str | None = None,
    save_metadata_dir: str | Path | None = None,
    tle_selection: str = "before",
    tle: tuple[str, str] | list[str] | str | os.PathLike | None = None,
    save_tle: bool = True,
):
    """
    Full front-end track builder:
        NORAD -> best cached/fetched TLE -> Skyfield propagation -> TrackPoint list

    Returns a dictionary with:
        {
            "line1": ...,
            "line2": ...,
            "cache_path": ...,
            "satellite_name": ...,
            "tle_epoch_utc": ...,
            "tle_origin": ...,      # "space-track", "user" or "manual"
            "tle_from_cache": ...,  # True if read from the cache in this call
            "tle_age_hours": ...,   # analysis start minus TLE epoch; negative if after
            "df": ...,
            "track_points": ...
        }

    A naive ``analysis_start_utc`` or ``analysis_end_utc`` is taken to be UTC.

    ``save_metadata_dir`` writes ``track_metadata.json`` there. If that file
    already exists and names a different TLE, analysis window or
    ``step_seconds``, or cannot be read, ValueError is raised before the TLE is
    saved or the record written (a different window before any TLE lookup), so
    the record always describes the data in the folder.

    ``tle_selection`` is ``"before"`` (default: the newest cached TLE at or
    before the analysis start) or ``"nearest"`` (the cached TLE closest to it,
    before or after).

    ``tle`` supplies the TLE yourself: ``(line1, line2)`` or a path to a file
    holding one TLE for the object. It is checked, then used as given (if the
    same TLE is already saved, the saved copy is used; copies can differ only in
    element-set number and checksum); the cache
    is not searched for a TLE, Space-Track is not contacted, and
    ``tle_selection`` and ``lookback_days`` are ignored. With ``save_tle=True``
    (default) it is saved as ``<cache_dir>/tle/norad{N}_user_{EPOCH}.tle``, so
    later runs for this object can use it under the usual selection rules, and
    groundtrack will then not request the object from Space-Track; delete that
    file to undo it. With ``save_tle=False`` nothing
    is written and ``cache_path`` is None: use this when your own system keeps
    the TLEs.

    Why this exists:
    ----------------
    This is the real replacement for the notebook front half. It gives the
    library a clean way to start from a NORAD ID and analysis window.
    """
    from . import __version__

    norad_id = _normalize_norad_id(norad_id)
    # Checked even when tle is given and it is not used, so a typo never hides.
    _check_selection(tle_selection)
    analysis_start_utc = _as_utc(analysis_start_utc)
    analysis_end_utc = _as_utc(analysis_end_utc)

    # A run folder recorded for another window is refused before any TLE is
    # looked up, saved or requested; its TLE is compared once the TLE is known.
    run_record = None if save_metadata_dir is None else _read_run_record(save_metadata_dir)
    _check_run_window(run_record, analysis_start_utc, analysis_end_utc, step_seconds)

    if tle is not None:
        # Checked before any folder is created, then used as given.
        line1, line2 = _read_supplied_tle(tle, norad_id)
        tle_origin, tle_from_cache, cache_path = "user", False, None
        # Before saving, so a refused run leaves the cache untouched.
        _check_run_tle(run_record, line1, line2)
        if save_tle:
            tle_dir = _open_tle_cache(base_cache_dir)
            cache_path, line1, line2, tle_from_cache = _save_user_tle(
                tle_dir, norad_id, line1, line2)
    else:
        # Logs in only if the TLE has to be requested; cached runs need no credentials.
        st = _LazySpaceTrackClient(username=username, password=password)
        try:
            tle_dir = _open_tle_cache(base_cache_dir)
            line1, line2, cache_path, tle_origin, tle_from_cache = _cached_or_requested_tle(
                st, norad_id, analysis_start_utc, base_cache_dir, lookback_days, tle_dir,
                tle_selection,
            )
        finally:
            # Closing logs out; left open, the client is garbage-collected with
            # a ResourceWarning whose text includes the login identity.
            st.close()
        # Only a TLE not cached before is requested first, and it is cached
        # then, so a rerun under a new event_name needs no second request.
        _check_run_tle(run_record, line1, line2)
    tle_epoch = _tle_epoch_utc(line1)
    tle_age_hours = (analysis_start_utc - tle_epoch).total_seconds() / 3600.0
    if abs(tle_age_hours) > TLE_AGE_WARNING_HOURS:
        side = "before" if tle_age_hours > 0 else "after"
        warnings.warn(
            TLEAgeWarning(
                f"The TLE used for NORAD {norad_id} has epoch {tle_epoch:%Y-%m-%dT%H:%M:%SZ}, "
                f"{abs(tle_age_hours):.1f} h {side} the analysis start "
                f"{analysis_start_utc:%Y-%m-%dT%H:%M:%SZ} (origin: {tle_origin}). A TLE this far "
                f"from the window can move the ground track by tens to hundreds of km and its "
                f"timing by minutes. For a closer one, look up NORAD ID {norad_id} on "
                f"space-track.org and pass it as tle=(line1, line2). See {SPACETRACK_DOCS_URL}"
            ),
            stacklevel=_caller_stacklevel(),
        )

    sat, ts = build_satellite_from_tle(
        line1=line1,
        line2=line2,
        norad_id=norad_id,
        name=f"OBJECT ({norad_id})",
    )

    df = propagate_satellite_to_dataframe(
        sat=sat,
        ts=ts,
        start_utc=analysis_start_utc,
        end_utc=analysis_end_utc,
        step_seconds=step_seconds,
    )

    track_points = dataframe_to_track_points(df)

    result = {
        "line1": line1,
        "line2": line2,
        "cache_path": str(cache_path) if cache_path is not None else None,
        "satellite_name": sat.name,
        "tle_epoch_utc": sat.epoch.utc_iso(),
        "tle_origin": tle_origin,
        "tle_from_cache": tle_from_cache,
        "tle_age_hours": tle_age_hours,
        "df": df,
        "track_points": track_points,
    }

    # Optional metadata artifact so runs are reproducible
    if save_metadata_dir is not None:
        metadata = {
            "norad_id": norad_id,
            "analysis_start_utc": analysis_start_utc.isoformat(),
            "analysis_end_utc": analysis_end_utc.isoformat(),
            # Both are ignored when the TLE was supplied, so record them as None.
            "lookback_days": lookback_days if tle is None else None,
            "tle_selection": tle_selection if tle is None else None,
            "step_seconds": step_seconds,
            "cache_path": str(cache_path) if cache_path is not None else None,
            "tle_epoch_utc": sat.epoch.utc_iso(),
            "tle_origin": tle_origin,
            "tle_from_cache": tle_from_cache,
            "tle_age_hours": tle_age_hours,
            "line1": line1,
            "line2": line2,
            "n_track_points": len(track_points),
            "groundtrack_version": __version__,
        }

        write_json(Path(save_metadata_dir) / "track_metadata.json", metadata)

    return result