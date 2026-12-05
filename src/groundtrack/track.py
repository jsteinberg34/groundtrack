from __future__ import annotations

import json
import operator
import os
import tempfile
import time
import warnings
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path

import numpy as np
import pandas as pd
from skyfield.api import EarthSatellite, load, wgs84
from spacetrack import SpaceTrackClient

from .types import TrackPoint
from .io import get_tle_cache_dir, get_tle_cache_path, write_json


# Space-Track's published limits that this module is written around (last
# checked 2026-12-04, https://www.space-track.org/documentation, "API Use
# Guidelines"):
#   - gp_history: one request per object for the object's lifetime. "Once you
#     download an object's history, you need to store it on your own servers;
#     do not download it again."
#   - under 30 requests per minute and 300 per hour; accounts that exceed the
#     limits may be suspended, repeat offenders permanently.
# Separately, from experience rather than the published limits: many logins
# in a short period can lock an account out for a while.
# The TLE cache below is how groundtrack keeps to the first rule. The same
# limits are explained for users in docs/spacetrack.rst; update both together.
SPACETRACK_DOCS_URL = "https://groundtrack.readthedocs.io/en/latest/spacetrack.html"


class TLEUnavailableError(RuntimeError):
    """
    Raised when groundtrack cannot provide a TLE without sending a Space-Track
    request it must not send: the object already used its one history request,
    or a cached file for it is damaged.

    Subclasses RuntimeError, which earlier versions raised when Space-Track
    returned no TLE, so existing ``except RuntimeError`` handlers still work.
    """


class TLECacheNotice(UserWarning):
    """
    Emitted once when groundtrack creates a new TLE cache folder, as a reminder
    that the folder is the record of which objects have used their one
    Space-Track history request. Filter it with the ``warnings`` module if the
    new folder is intended.
    """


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
    no credentials and never logs in. (Many logins in a short period can lock
    an account out; this is from experience, not Space-Track's published limits.)
    """

    def __init__(self, username: str | None, password: str | None):
        self._username = username
        self._password = password
        self._client = None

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

    Every cache file name, record and lock is built from this value, so the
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


def _supply_hint(norad_id: int, analysis_start_utc: datetime, tle_dir: Path) -> str:
    """The part of every TLE error that tells the user what they can do."""
    if analysis_start_utc.year < datetime.now(timezone.utc).year:
        source = f"Space-Track's yearly bulk TLE file for {analysis_start_utc.year}"
    else:
        source = (f"space-track.org, by searching NORAD ID {norad_id} (yearly bulk "
                  f"files only cover completed years)")
    return (f"To use a TLE you obtained yourself, for example from {source}, save its "
            f"two lines as {tle_dir / f'norad{norad_id}_manual.tle'}. See {SPACETRACK_DOCS_URL}")


def _read_cached_tles(tle_dir: Path, norad_id: int, analysis_start_utc: datetime):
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
                + _supply_hint(norad_id, analysis_start_utc, tle_dir)
            )
        entries.append((path, l1, l2, _tle_epoch_utc(l1)))
    return entries


def _lookup_cached_tle(tle_dir: Path, norad_id: int, analysis_start_utc: datetime,
                       exact_path: Path):
    """
    Serve a TLE from the cache by object, or return None if the object has
    nothing cached. Raises if the object has cached TLEs but none usable.

    1. A valid file for the exact request (same start and lookback) wins, so a
       rerun returns exactly what earlier versions returned.
    2. Otherwise the newest TLE epoch at or before the window start, across all
       of the object's files. Equal epochs resolve to the first file by name.
    """
    entries = _read_cached_tles(tle_dir, norad_id, analysis_start_utc)

    for path, l1, l2, _ in entries:
        if path == exact_path:
            return l1, l2, path

    usable = [e for e in entries if e[3] <= analysis_start_utc]
    if usable:
        best = max(e[3] for e in usable)
        path, l1, l2, _ = next(e for e in usable if e[3] == best)
        return l1, l2, path

    hint = _supply_hint(norad_id, analysis_start_utc, tle_dir)
    if entries:
        epochs = ", ".join(sorted({e[3].strftime("%Y-%m-%dT%H:%M:%SZ") for e in entries}))
        raise TLEUnavailableError(
            f"NORAD {norad_id} already has cached TLEs (epochs {epochs}), but none is at or "
            f"before the analysis start {analysis_start_utc:%Y-%m-%dT%H:%M:%SZ}. groundtrack "
            f"will not request it from Space-Track again, because Space-Track allows one "
            f"history request per object. " + hint
        )

    record_path = _record_path(tle_dir, norad_id)
    record = _read_record(record_path, norad_id, analysis_start_utc)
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


def _read_record(record_path: Path, norad_id: int, analysis_start_utc: datetime):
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
            + _supply_hint(norad_id, analysis_start_utc, record_path.parent)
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


# How long a run waits for another run's TLE request on the same object, and
# the age at which a lock file is reported as possibly left behind by a run
# that crashed. A lock is never removed automatically: removing one that is
# still in use would let a second request through.
TLE_LOCK_WAIT_SECONDS = 60.0
TLE_LOCK_STALE_SECONDS = 600.0
_TLE_LOCK_POLL_SECONDS = 0.2


@contextmanager
def _object_lock(tle_dir: Path, norad_id: int, analysis_start_utc: datetime):
    """
    Hold ``norad{N}.lock`` while checking the cache and sending the request,
    so two runs on the same object at once send one request between them.

    Uses an exclusive file create, which works across threads and processes
    on macOS, Linux and Windows without extra dependencies.
    """
    lock_path = tle_dir / f"norad{norad_id}.lock"
    not_sent = (f"groundtrack has not sent a Space-Track request, because Space-Track "
                f"allows one history request per object and another run may be sending it. ")
    deadline = time.monotonic() + TLE_LOCK_WAIT_SECONDS
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except (FileExistsError, PermissionError) as exc:
            # Windows reports a lock file that is being deleted as PermissionError.
            # Any other PermissionError (e.g. a read-only cache folder) is real.
            if isinstance(exc, PermissionError) and (os.name != "nt" or not lock_path.exists()):
                raise
            try:
                age = time.time() - lock_path.stat().st_mtime
            except (FileNotFoundError, PermissionError):
                age = 0.0  # released (or being released) since our attempt
            if age > TLE_LOCK_STALE_SECONDS:
                raise TLEUnavailableError(
                    f"The lock file {lock_path} is {age / 60:.0f} minutes old. Another run "
                    f"may have stopped while requesting NORAD {norad_id} from Space-Track. "
                    f"If no other groundtrack run is using this cache, delete the lock file "
                    f"and run again. " + not_sent
                    + _supply_hint(norad_id, analysis_start_utc, tle_dir)
                ) from None
            if time.monotonic() > deadline:
                raise TLEUnavailableError(
                    f"Waited {TLE_LOCK_WAIT_SECONDS:.0f} s for another run to finish its "
                    f"Space-Track request for NORAD {norad_id} (lock file {lock_path}). "
                    f"Run again once it has finished. " + not_sent
                    + _supply_hint(norad_id, analysis_start_utc, tle_dir)
                ) from None
            time.sleep(_TLE_LOCK_POLL_SECONDS)
            continue
        # Created: from here on the lock file must not outlive this function,
        # even if writing its note fails or the run is interrupted.
        try:
            try:
                os.write(fd, (f"pid {os.getpid()} at "
                              f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}\n").encode())
            finally:
                os.close(fd)
        except BaseException:
            lock_path.unlink(missing_ok=True)
            raise
        break
    try:
        yield
    finally:
        lock_path.unlink(missing_ok=True)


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
                f"per object. " + _supply_hint(norad_id, analysis_start_utc, tle_dir)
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
):
    """
    Return a TLE for the object whose epoch is <= analysis_start_utc: the one
    cached for this exact start and lookback if present, otherwise the newest
    such TLE in the cache, otherwise one freshly requested from Space-Track.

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
    if analysis_start_utc.tzinfo is None:
        analysis_start_utc = analysis_start_utc.replace(tzinfo=timezone.utc)
    else:
        analysis_start_utc = analysis_start_utc.astimezone(timezone.utc)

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
            stacklevel=2,
        )
    cache_path = get_tle_cache_path(
        base_cache_dir,
        _cache_key(norad_id, analysis_start_utc, lookback_days),
    )

    # 1) Cache hit for this object, from any earlier request
    cached = _lookup_cached_tle(tle_dir, norad_id, analysis_start_utc, cache_path)
    if cached is not None:
        return cached

    # 2) Nothing cached: the object's one history request, cached and recorded.
    # Under the object's lock, and checked again once it is held, because
    # another run may have fetched the object while this one waited.
    with _object_lock(tle_dir, norad_id, analysis_start_utc):
        cached = _lookup_cached_tle(tle_dir, norad_id, analysis_start_utc, cache_path)
        if cached is not None:
            return cached
        return _request_and_cache_tle(
            st, norad_id, analysis_start_utc, lookback_days, tle_dir, cache_path
        )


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
            "df": ...,
            "track_points": ...
        }

    Why this exists:
    ----------------
    This is the real replacement for the notebook front half. It gives the
    library a clean way to start from a NORAD ID and analysis window.
    """
    norad_id = _normalize_norad_id(norad_id)

    # Logs in only if the TLE has to be requested; cached runs need no credentials.
    st = _LazySpaceTrackClient(username=username, password=password)

    line1, line2, cache_path = fetch_tle_best_before_cached(
        st=st,
        norad_id=norad_id,
        analysis_start_utc=analysis_start_utc,
        base_cache_dir=base_cache_dir,
        lookback_days=lookback_days,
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
        "cache_path": str(cache_path),
        "satellite_name": sat.name,
        "tle_epoch_utc": sat.epoch.utc_iso(),
        "df": df,
        "track_points": track_points,
    }

    # Optional metadata artifact so runs are reproducible
    if save_metadata_dir is not None:
        metadata = {
            "norad_id": norad_id,
            "analysis_start_utc": analysis_start_utc.astimezone(timezone.utc).isoformat(),
            "analysis_end_utc": analysis_end_utc.astimezone(timezone.utc).isoformat(),
            "lookback_days": lookback_days,
            "step_seconds": step_seconds,
            "cache_path": str(cache_path),
            "tle_epoch_utc": sat.epoch.utc_iso(),
            "line1": line1,
            "line2": line2,
            "n_track_points": len(track_points),
        }

        write_json(Path(save_metadata_dir) / "track_metadata.json", metadata)

    return result