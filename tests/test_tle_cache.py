"""
The TLE cache's one-request-per-object rule, offline.

Space-Track allows one gp_history request per object for its lifetime, so
these tests count the requests a fake client receives and check that the cache
is looked up by object, not by the window or lookback a file was saved under.
TLE variants are synthesised from the committed Shenzhou-15 TLE (conftest).
"""

import json
import os
import threading
import time
import warnings
from datetime import datetime, timedelta, timezone

import pytest

import groundtrack
from groundtrack.track import TLECacheNotice, TLEUnavailableError, fetch_tle_best_before_cached

from conftest import FakeSpaceTrack, make_tle_variant, tle_checksum, write_legacy_cache_file

# Most tests use a fresh cache folder, which correctly emits TLECacheNotice;
# keep that out of the run summary. The notice tests capture it explicitly.
pytestmark = pytest.mark.filterwarnings("ignore::groundtrack.track.TLECacheNotice")

NORAD = 56873
T0 = datetime(2024, 4, 2, 8, 40, 0, tzinfo=timezone.utc)     # Shenzhou-15 window start
EPOCH = datetime(2024, 4, 2, 5, 50, 34, tzinfo=timezone.utc)  # its real TLE epoch (approx.)


class _NoClient:
    """Fails the test if groundtrack touches the client at all."""
    def __getattr__(self, name):
        raise AssertionError(f"Space-Track client used (.{name}) when it must not be")


def _snapshot(folder):
    """Every file under ``folder`` with its bytes, to prove nothing changed."""
    return {p.relative_to(folder): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def _fetch(client, cache_dir, t0=T0, lookback=7, norad=NORAD):
    return fetch_tle_best_before_cached(client, norad, t0, cache_dir, lookback_days=lookback)


# --------------------------------------------------------------------------- #
# Lookup by object
# --------------------------------------------------------------------------- #

def test_new_window_for_cached_object_sends_no_request(tmp_path, shenzhou15_tle):
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)

    later = T0 + timedelta(hours=1)          # e.g. a revised TIP moved the window
    l1, l2, path = _fetch(_NoClient(), tmp_path, t0=later)

    assert (l1, l2) == shenzhou15_tle
    assert path.name == "norad56873_t020240402T084000Z_lb7d.tle"


def test_new_lookback_for_cached_object_sends_no_request(tmp_path, shenzhou15_tle):
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)

    l1, l2, _ = _fetch(_NoClient(), tmp_path, lookback=30)

    assert (l1, l2) == shenzhou15_tle


def test_newest_tle_at_or_before_window_start_is_chosen(tmp_path, shenzhou15_tle):
    older = make_tle_variant(*shenzhou15_tle, epoch=EPOCH - timedelta(hours=12))
    newest_before = make_tle_variant(*shenzhou15_tle, epoch=T0 - timedelta(minutes=30))
    after = make_tle_variant(*shenzhou15_tle, epoch=T0 + timedelta(minutes=5))
    write_legacy_cache_file(tmp_path, NORAD, T0 - timedelta(days=2), 7, *older)
    write_legacy_cache_file(tmp_path, NORAD, T0 - timedelta(hours=1), 7, *newest_before)
    write_legacy_cache_file(tmp_path, NORAD, T0 + timedelta(hours=1), 7, *after)

    l1, l2, path = _fetch(_NoClient(), tmp_path, t0=T0 + timedelta(minutes=1))

    assert (l1, l2) == newest_before      # never the TLE from after the window start
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln]
    assert lines == list(newest_before)   # the returned path holds the returned TLE


def test_exact_earlier_request_is_reproduced(tmp_path, shenzhou15_tle):
    # A newer TLE (still before the window start) sits in another file, but a
    # rerun of the exact earlier request must return what it returned before.
    newer = make_tle_variant(*shenzhou15_tle, epoch=T0 - timedelta(minutes=10))
    exact = write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)
    write_legacy_cache_file(tmp_path, NORAD, T0 - timedelta(minutes=5), 30, *newer)

    l1, l2, path = _fetch(_NoClient(), tmp_path)

    assert (l1, l2) == shenzhou15_tle
    assert path == exact


def test_duplicate_legacy_files_resolve_deterministically_and_are_untouched(tmp_path, shenzhou15_tle):
    # The real duplicate pairs found in user caches: same TLE epoch, two names.
    write_legacy_cache_file(tmp_path, NORAD, T0 + timedelta(minutes=13), 7, *shenzhou15_tle)
    first = write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)
    before = _snapshot(tmp_path)

    between = T0 + timedelta(minutes=6)
    results = [_fetch(_NoClient(), tmp_path, t0=between) for _ in range(3)]

    assert all(r == results[0] for r in results)
    assert results[0][2] == first          # first file by name
    assert _snapshot(tmp_path) == before   # reading never writes


def test_other_objects_files_are_ignored(tmp_path, shenzhou15_tle):
    # norad5687_* must not be read for 56873, nor norad56873_* for 5687.
    other = make_tle_variant(*shenzhou15_tle, catalog="05687")
    write_legacy_cache_file(tmp_path, 5687, T0, 7, *other)
    fake = FakeSpaceTrack("\n".join(shenzhou15_tle))

    l1, _, _ = _fetch(fake, tmp_path)

    assert l1 == shenzhou15_tle[0]
    assert fake.n_requests == 1


def test_alpha5_catalog_numbers_are_read(tmp_path, shenzhou15_tle):
    tle = make_tle_variant(*shenzhou15_tle, catalog="A0058")
    write_legacy_cache_file(tmp_path, 100058, T0, 7, *tle)

    l1, l2, _ = _fetch(_NoClient(), tmp_path, norad=100058, t0=T0 + timedelta(hours=1))

    assert (l1, l2) == tle


def test_every_spelling_of_one_norad_id_shares_one_request(tmp_path, shenzhou15_tle):
    # 56873.0 is what pandas makes of an ID column with gaps. Each spelling
    # once produced its own cache files and its own Space-Track request.
    import numpy as np

    fake = FakeSpaceTrack("\n".join(shenzhou15_tle))
    for norad in (56873, 56873.0, "56873", " 0056873 ", np.int64(56873), np.float64(56873)):
        fetch_tle_best_before_cached(fake, norad, T0, tmp_path, lookback_days=7)

    assert fake.n_requests == 1
    assert fake.calls[0]["norad_cat_id"] == 56873
    assert sorted(p.name for p in (tmp_path / "tle").iterdir()) == [
        "norad56873.json", "norad56873_t020240402T084000Z_lb7d.tle",
    ]


@pytest.mark.parametrize("bad", [
    56873.5, float("nan"), float("inf"), True, 0, -5, "A0058", "56873x",
    "np_true", b"56873", "decimal_hair", 340000, 1e20,
])
def test_invalid_norad_ids_are_rejected_before_any_request(tmp_path, bad):
    from decimal import Decimal

    import numpy as np

    bad = {"np_true": np.True_, "decimal_hair": Decimal("56873.0000000000000001")}.get(bad, bad)
    with pytest.raises((TypeError, ValueError)):
        fetch_tle_best_before_cached(_NoClient(), bad, T0, tmp_path, lookback_days=7)
    assert not (tmp_path / "tle").exists() or not list((tmp_path / "tle").iterdir())


def test_largest_alpha5_norad_id_is_accepted(tmp_path, shenzhou15_tle):
    tle = make_tle_variant(*shenzhou15_tle, catalog="Z9999")
    write_legacy_cache_file(tmp_path, 339999, T0, 7, *tle)

    assert _fetch(_NoClient(), tmp_path, norad=339999)[:2] == tle


def test_tle_exactly_at_the_window_start_is_used(tmp_path, shenzhou15_tle):
    from groundtrack.track import _tle_epoch_utc

    write_legacy_cache_file(tmp_path, NORAD, T0 - timedelta(days=1), 7, *shenzhou15_tle)
    at_start = _tle_epoch_utc(shenzhou15_tle[0])    # "at or before" includes equal

    assert _fetch(_NoClient(), tmp_path, t0=at_start)[:2] == shenzhou15_tle


@pytest.mark.parametrize("yy, year", [("57", 1957), ("99", 1999), ("00", 2000), ("56", 2056)])
def test_two_digit_tle_years(yy, year):
    from groundtrack.track import _tle_epoch_utc

    line1 = "1 56873U 22162C   " + yy + "001.50000000" + " " * 37
    assert _tle_epoch_utc(line1) == datetime(year, 1, 1, 12, tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# Refusals: never a second request
# --------------------------------------------------------------------------- #

def test_cached_tles_all_after_window_start_raise_without_request(tmp_path, shenzhou15_tle):
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)

    earlier = EPOCH - timedelta(days=1)
    with pytest.raises(TLEUnavailableError) as err:
        _fetch(_NoClient(), tmp_path, t0=earlier)

    message = str(err.value)
    assert "2024-04-02T05:50:34Z" in message               # names the cached epoch
    assert "one history request per object" in message
    assert "norad56873_manual.tle" in message              # says how to supply one
    assert groundtrack.track.SPACETRACK_DOCS_URL in message


@pytest.mark.parametrize("variant", [
    {"catalog": "56874"},          # a TLE for another object under this object's name
    {"bad_checksum": True},
])
def test_invalid_cached_tle_raises_naming_the_file(tmp_path, shenzhou15_tle, variant):
    path = write_legacy_cache_file(
        tmp_path, NORAD, T0, 7, *make_tle_variant(*shenzhou15_tle, **variant)
    )

    with pytest.raises(TLEUnavailableError, match=path.name):
        _fetch(_NoClient(), tmp_path, t0=T0 + timedelta(hours=1))


# --------------------------------------------------------------------------- #
# The request record
# --------------------------------------------------------------------------- #

def _record(cache_dir, norad=NORAD):
    return json.loads((cache_dir / "tle" / f"norad{norad}.json").read_text(encoding="utf-8"))


def _no_temp_files(cache_dir):
    return not list((cache_dir / "tle").glob(".tmp-*"))


def test_cache_miss_sends_one_request_and_records_it(tmp_path, shenzhou15_tle):
    older = make_tle_variant(*shenzhou15_tle, epoch=EPOCH - timedelta(hours=6))
    fake = FakeSpaceTrack("\n".join([*shenzhou15_tle, *older]))   # newest first

    l1, l2, path = _fetch(fake, tmp_path)

    assert fake.n_requests == 1
    assert (l1, l2) == shenzhou15_tle
    record = _record(tmp_path)
    assert record["schema"] == 1 and record["norad_id"] == NORAD
    (entry,) = record["requests"]
    assert entry["class"] == "gp_history"
    assert entry["outcome"] == "ok"
    assert entry["tles_returned"] == 2
    assert entry["file"] == path.name
    assert entry["epoch_range"] == "2024-03-26T08:40:00Z--2024-04-02T08:40:00Z"
    assert entry["groundtrack_version"] == groundtrack.__version__
    assert entry["requested_utc"].endswith("Z")
    assert _no_temp_files(tmp_path)


def test_request_asks_for_newest_tles_before_the_window_start(tmp_path, shenzhou15_tle):
    fake = FakeSpaceTrack("\n".join(shenzhou15_tle))

    _fetch(fake, tmp_path)

    assert fake.calls == [{
        "norad_cat_id": NORAD,
        "epoch": "2024-03-26T08:40:00Z--2024-04-02T08:40:00Z",
        "orderby": "epoch desc",     # newest first: the first pair is the one kept
        "limit": 10,
        "format": "tle",
    }]


@pytest.mark.parametrize("variant", [{"catalog": "56874"}, {"bad_checksum": True}])
def test_unusable_answer_is_recorded_not_cached_and_never_retried(tmp_path, shenzhou15_tle, variant):
    fake = FakeSpaceTrack("\n".join(make_tle_variant(*shenzhou15_tle, **variant)))

    with pytest.raises(TLEUnavailableError, match="no usable TLE"):
        _fetch(fake, tmp_path)
    (entry,) = _record(tmp_path)["requests"]
    assert entry["outcome"] == "invalid" and entry["file"] is None
    assert not list((tmp_path / "tle").glob(f"norad{NORAD}_*.tle"))   # nothing cached

    with pytest.raises(TLEUnavailableError):
        _fetch(fake, tmp_path)
    assert fake.n_requests == 1


@pytest.mark.parametrize("answer", ["bytes", "none"])
def test_bytes_and_none_answers_are_handled(tmp_path, shenzhou15_tle, answer):
    text = "\n".join(shenzhou15_tle)
    fake = FakeSpaceTrack(text.encode() if answer == "bytes" else None)

    if answer == "bytes":
        assert _fetch(fake, tmp_path)[:2] == shenzhou15_tle
        assert _record(tmp_path)["requests"][0]["outcome"] == "ok"
    else:
        with pytest.raises(TLEUnavailableError):
            _fetch(fake, tmp_path)
        assert _record(tmp_path)["requests"][0]["outcome"] == "empty"
    assert fake.n_requests == 1


def test_unexpected_failure_after_the_answer_is_recorded(tmp_path, monkeypatch, shenzhou15_tle):
    from groundtrack import track

    def broken(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(track, "_validate_tle", broken)
    fake = FakeSpaceTrack("\n".join(shenzhou15_tle))

    with pytest.raises(OSError, match="disk full"):
        _fetch(fake, tmp_path)
    (entry,) = _record(tmp_path)["requests"]
    assert entry["outcome"] == "error" and "disk full" in entry["error"]

    monkeypatch.undo()
    with pytest.raises(TLEUnavailableError, match="handling Space-Track's answer failed"):
        _fetch(fake, tmp_path)
    assert fake.n_requests == 1


@pytest.mark.parametrize("failing_call", [1, 2])
def test_interrupted_real_save_leaves_no_partial_file(tmp_path, monkeypatch, shenzhou15_tle, failing_call):
    # Interrupt the first move into place (the TLE file) or the second (the
    # record) during a real fetch, as a Ctrl-C would.
    from groundtrack import track

    real_replace, calls = track.os.replace, []

    def replace(src, dst):
        calls.append(dst)
        if len(calls) == failing_call:
            raise KeyboardInterrupt
        return real_replace(src, dst)
    monkeypatch.setattr(track.os, "replace", replace)
    fake = FakeSpaceTrack("\n".join(shenzhou15_tle))

    with pytest.raises(KeyboardInterrupt):
        _fetch(fake, tmp_path)
    monkeypatch.undo()

    assert _no_temp_files(tmp_path)
    if failing_call == 2:
        # The TLE landed before the record (TLE first), so the object counts as
        # requested and is served without another request.
        assert _fetch(_NoClient(), tmp_path)[:2] == shenzhou15_tle
    else:
        # Interrupted before anything landed: recorded as an error, not retried.
        with pytest.raises(TLEUnavailableError):
            _fetch(_NoClient(), tmp_path)
    assert fake.n_requests == 1


def test_interrupt_after_the_tle_landed_does_not_record_an_error(tmp_path, monkeypatch, shenzhou15_tle):
    # Ctrl-C during the folder sync that follows the TLE file's move into
    # place: the TLE is saved, so no misleading "error" record is written and
    # the next run is served from the file.
    from groundtrack import track

    real_fsync, calls = track.os.fsync, []

    def fsync(fd):
        calls.append(fd)
        if len(calls) == 2:          # 1: the TLE temp file, 2: its folder
            raise KeyboardInterrupt
        return real_fsync(fd)
    monkeypatch.setattr(track.os, "fsync", fsync)
    fake = FakeSpaceTrack("\n".join(shenzhou15_tle))

    with pytest.raises(KeyboardInterrupt):
        _fetch(fake, tmp_path)
    monkeypatch.undo()

    assert not (tmp_path / "tle" / f"norad{NORAD}.json").exists()
    assert _fetch(_NoClient(), tmp_path)[:2] == shenzhou15_tle
    assert fake.n_requests == 1


def test_different_windows_and_lookbacks_cost_one_request(tmp_path, shenzhou15_tle):
    fake = FakeSpaceTrack("\n".join(shenzhou15_tle))

    _fetch(fake, tmp_path)
    _fetch(fake, tmp_path, t0=T0 + timedelta(minutes=1))
    _fetch(fake, tmp_path, t0=T0 + timedelta(hours=1), lookback=30)

    assert fake.n_requests == 1


def test_empty_answer_is_recorded_and_never_retried(tmp_path):
    fake = FakeSpaceTrack("")

    with pytest.raises(RuntimeError):            # TLEUnavailableError, a RuntimeError
        _fetch(fake, tmp_path)
    (entry,) = _record(tmp_path)["requests"]
    assert entry["outcome"] == "empty" and entry["tles_returned"] == 0

    with pytest.raises(TLEUnavailableError) as err:
        _fetch(fake, tmp_path, t0=T0 + timedelta(hours=1))
    assert entry["requested_utc"] in str(err.value)   # names the earlier request
    assert fake.n_requests == 1
    assert _no_temp_files(tmp_path)


def test_manual_tle_is_used_after_an_empty_answer(tmp_path, shenzhou15_tle):
    # The way out the error message describes: save a TLE as norad{N}_manual.tle.
    with pytest.raises(TLEUnavailableError):
        _fetch(FakeSpaceTrack(""), tmp_path)
    manual = tmp_path / "tle" / f"norad{NORAD}_manual.tle"
    manual.write_text("\n".join(shenzhou15_tle) + "\n", encoding="utf-8")

    l1, l2, path = _fetch(_NoClient(), tmp_path)

    assert (l1, l2) == shenzhou15_tle and path == manual


def test_failure_before_an_answer_records_nothing_and_can_retry(tmp_path, shenzhou15_tle):
    down = FakeSpaceTrack("", raises=ConnectionError("Space-Track unreachable"))

    with pytest.raises(ConnectionError):
        _fetch(down, tmp_path)
    assert not list((tmp_path / "tle").iterdir())    # no record, no TLE file

    up = FakeSpaceTrack("\n".join(shenzhou15_tle))
    assert _fetch(up, tmp_path)[:2] == shenzhou15_tle
    assert up.n_requests == 1


def test_recorded_request_with_missing_tle_file_raises(tmp_path, shenzhou15_tle):
    _, _, path = _fetch(FakeSpaceTrack("\n".join(shenzhou15_tle)), tmp_path)
    path.unlink()

    with pytest.raises(TLEUnavailableError, match=path.name) as err:
        _fetch(_NoClient(), tmp_path)
    assert "missing" in str(err.value)


def test_corrupt_record_raises_naming_it(tmp_path):
    record = tmp_path / "tle" / f"norad{NORAD}.json"
    record.parent.mkdir(parents=True)
    record.write_text("{not json", encoding="utf-8")

    with pytest.raises(TLEUnavailableError, match=record.name):
        _fetch(_NoClient(), tmp_path)


@pytest.mark.parametrize("contents", ["[]", "{}", '{"requests": []}', '{"requests": [1]}'])
def test_malformed_record_shapes_raise_naming_it(tmp_path, contents):
    record = tmp_path / "tle" / f"norad{NORAD}.json"
    record.parent.mkdir(parents=True)
    record.write_text(contents, encoding="utf-8")

    with pytest.raises(TLEUnavailableError, match=record.name):
        _fetch(_NoClient(), tmp_path)


def test_mismatched_catalog_numbers_between_lines_are_named(tmp_path, shenzhou15_tle):
    l1, _ = shenzhou15_tle
    _, other_l2 = make_tle_variant(*shenzhou15_tle, catalog="56874")
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, l1, other_l2)

    with pytest.raises(TLEUnavailableError, match="different catalog numbers"):
        _fetch(_NoClient(), tmp_path)


def test_interrupted_save_leaves_no_partial_file(tmp_path, monkeypatch, shenzhou15_tle):
    from groundtrack import track

    target = tmp_path / "tle" / "norad56873.json"
    target.parent.mkdir(parents=True)
    target.write_text("original", encoding="utf-8")

    def stop(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(track.os, "replace", stop)

    with pytest.raises(KeyboardInterrupt):
        track._atomic_write_text(target, "new contents")

    assert target.read_text(encoding="utf-8") == "original"   # complete old file
    assert _no_temp_files(tmp_path)                            # no partial new one


# --------------------------------------------------------------------------- #
# Per-object lock
# --------------------------------------------------------------------------- #

def test_two_threads_on_one_uncached_object_send_one_request(tmp_path, monkeypatch, shenzhou15_tle):
    # Deterministic overlap: the first request is held open until the second
    # thread is seen waiting on the lock (its first poll sleep), so the test
    # cannot pass by the second thread simply arriving late.
    from groundtrack import track

    gate = threading.Event()
    real_sleep = track.time.sleep

    def sleep(seconds):
        gate.set()
        real_sleep(seconds)
    monkeypatch.setattr(track.time, "sleep", sleep)
    fake = FakeSpaceTrack("\n".join(shenzhou15_tle), gate=gate)
    results, errors = [], []

    def run():
        try:
            results.append(_fetch(fake, tmp_path))
        except Exception as exc:  # surfaced below rather than lost in the thread
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert fake.n_requests == 1
    assert len(results) == 2 and results[0] == results[1]
    assert not (tmp_path / "tle" / f"norad{NORAD}.lock").exists()


def test_cache_hit_never_creates_a_lock(tmp_path, monkeypatch, shenzhou15_tle):
    from groundtrack import track

    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)

    def no_lock(*args, **kwargs):
        raise AssertionError("lock taken on a cache hit")
    monkeypatch.setattr(track, "_object_lock", no_lock)

    assert _fetch(_NoClient(), tmp_path)[:2] == shenzhou15_tle


def test_lock_is_released_after_an_empty_answer(tmp_path):
    with pytest.raises(TLEUnavailableError):
        _fetch(FakeSpaceTrack(""), tmp_path)
    assert not (tmp_path / "tle" / f"norad{NORAD}.lock").exists()


def test_old_lock_is_reported_and_never_removed(tmp_path):
    lock = tmp_path / "tle" / f"norad{NORAD}.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("pid 1\n", encoding="utf-8")
    hour_ago = time.time() - 3600
    os.utime(lock, (hour_ago, hour_ago))

    with pytest.raises(TLEUnavailableError, match="delete the lock file") as err:
        _fetch(_NoClient(), tmp_path)
    assert lock.exists()
    assert "one history request per object" in str(err.value)
    assert groundtrack.track.SPACETRACK_DOCS_URL in str(err.value)


def test_waiting_for_a_live_lock_times_out(tmp_path, monkeypatch):
    from groundtrack import track

    monkeypatch.setattr(track, "TLE_LOCK_WAIT_SECONDS", 0.3)
    lock = tmp_path / "tle" / f"norad{NORAD}.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("pid 1\n", encoding="utf-8")

    started = time.monotonic()
    with pytest.raises(TLEUnavailableError, match="Waited") as err:
        _fetch(_NoClient(), tmp_path)
    assert time.monotonic() - started < 3.0      # gives up near the deadline
    assert lock.exists()
    assert groundtrack.track.SPACETRACK_DOCS_URL in str(err.value)


def test_failed_lock_note_does_not_leave_the_lock_behind(tmp_path, monkeypatch):
    from groundtrack import track

    def full(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(track.os, "write", full)

    with pytest.raises(OSError, match="disk full"):
        _fetch(FakeSpaceTrack(""), tmp_path)
    assert not (tmp_path / "tle" / f"norad{NORAD}.lock").exists()


# --------------------------------------------------------------------------- #
# Login only when a request is needed
# --------------------------------------------------------------------------- #

def _no_credentials(monkeypatch):
    monkeypatch.delenv("SPACETRACK_USER", raising=False)
    monkeypatch.delenv("SPACETRACK_PASS", raising=False)


def test_cached_build_needs_no_credentials_and_never_logs_in(tmp_path, monkeypatch, shenzhou15_tle):
    from groundtrack import track

    _no_credentials(monkeypatch)
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)
    logins = []
    real = track.load_spacetrack_client
    monkeypatch.setattr(track, "load_spacetrack_client",
                        lambda **kw: logins.append(kw) or real(**kw))

    result = track.build_track_from_norad(
        NORAD, T0, T0 + timedelta(minutes=1), tmp_path, lookback_days=7
    )

    assert result["line1"] == shenzhou15_tle[0]
    assert logins == []


def test_uncached_build_without_credentials_raises_the_credentials_error(tmp_path, monkeypatch):
    from groundtrack import track

    _no_credentials(monkeypatch)
    with pytest.raises(ValueError, match="credentials"):
        track.build_track_from_norad(NORAD, T0, T0 + timedelta(minutes=1), tmp_path)
    assert not list((tmp_path / "tle").glob("norad*"))   # nothing recorded


def test_lazy_client_logs_in_once_and_forwards_calls(monkeypatch, shenzhou15_tle):
    from groundtrack import track

    fake = FakeSpaceTrack("\n".join(shenzhou15_tle))
    logins = []
    monkeypatch.setattr(track, "load_spacetrack_client",
                        lambda **kw: logins.append(kw) or fake)

    client = track._LazySpaceTrackClient(username="u", password="p")
    assert logins == []
    client.gp_history(norad_cat_id=1)
    client.gp_history(norad_cat_id=2)

    assert logins == [{"username": "u", "password": "p"}]
    assert fake.n_requests == 2


def test_lazy_client_survives_copy_and_pickle_without_logging_in(monkeypatch):
    import copy
    import pickle

    from groundtrack import track

    logins = []
    monkeypatch.setattr(track, "load_spacetrack_client", lambda **kw: logins.append(kw))
    client = track._LazySpaceTrackClient(username="u", password="p")

    copy.copy(client)
    pickle.loads(pickle.dumps(client))
    assert not hasattr(client, "_private")
    assert logins == []


# --------------------------------------------------------------------------- #
# New-folder notice
# --------------------------------------------------------------------------- #

def _notices(caught):
    return [w for w in caught if issubclass(w.category, TLECacheNotice)]


def test_new_cache_folder_warns_once(tmp_path, shenzhou15_tle):
    fake = FakeSpaceTrack("\n".join(shenzhou15_tle))
    cache = tmp_path / "fresh_cache"

    with pytest.warns(TLECacheNotice, match="Reuse this cache_dir") as first:
        _fetch(fake, cache)
    assert len(_notices(first)) == 1
    assert str(cache / "tle") in str(_notices(first)[0].message)

    with warnings.catch_warnings(record=True) as second:
        warnings.simplefilter("always")
        _fetch(fake, cache, t0=T0 + timedelta(hours=1))
    assert _notices(second) == []


def test_existing_cache_folder_never_warns(tmp_path, shenzhou15_tle):
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _fetch(_NoClient(), tmp_path)
    assert _notices(caught) == []


def test_generic_cache_dir_helper_stays_silent(tmp_path):
    from groundtrack.io import get_tle_cache_dir

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        get_tle_cache_dir(tmp_path / "other")
    assert _notices(caught) == []


# --------------------------------------------------------------------------- #
# What every refusal tells the user
# --------------------------------------------------------------------------- #

def _refusal_after_empty_answer(cache, tle):
    with pytest.raises(TLEUnavailableError):
        _fetch(FakeSpaceTrack(""), cache)
    return lambda: _fetch(_NoClient(), cache)


def _refusal_corrupt_file(cache, tle):
    write_legacy_cache_file(cache, NORAD, T0, 7, "garbage", "")
    return lambda: _fetch(_NoClient(), cache)


def _refusal_corrupt_record(cache, tle):
    (cache / "tle").mkdir(parents=True)
    (cache / "tle" / f"norad{NORAD}.json").write_text("{not json", encoding="utf-8")
    return lambda: _fetch(_NoClient(), cache)


def _refusal_missing_file(cache, tle):
    _, _, path = _fetch(FakeSpaceTrack("\n".join(tle)), cache)
    path.unlink()
    return lambda: _fetch(_NoClient(), cache)


def _refusal_all_after_start(cache, tle):
    write_legacy_cache_file(cache, NORAD, T0, 7, *tle)
    return lambda: _fetch(_NoClient(), cache, t0=EPOCH - timedelta(days=1))


@pytest.mark.parametrize("setup", [
    _refusal_after_empty_answer, _refusal_corrupt_file, _refusal_corrupt_record,
    _refusal_missing_file, _refusal_all_after_start,
])
def test_every_refusal_explains_the_limit_and_the_alternative(tmp_path, shenzhou15_tle, setup):
    refused = setup(tmp_path, shenzhou15_tle)

    with pytest.raises(TLEUnavailableError) as err:
        refused()

    message = str(err.value)
    assert "one history request per object" in message
    assert f"norad{NORAD}_manual.tle" in message
    assert groundtrack.track.SPACETRACK_DOCS_URL in message


@pytest.mark.parametrize("start_year, expected", [
    (2025, "yearly bulk TLE file for 2025"),
    (2026, "space-track.org, by searching NORAD ID 56873"),
])
def test_hint_names_the_source_for_the_events_year(tmp_path, monkeypatch, start_year, expected):
    # A fixed clock, so the test does not change meaning at New Year.
    from groundtrack import track

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 6, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(track, "datetime", FixedClock)

    start = datetime(start_year, 3, 1, tzinfo=timezone.utc)
    assert expected in track._supply_hint(NORAD, start, tmp_path)


def test_readme_and_docs_index_link_the_limits_page():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    assert groundtrack.track.SPACETRACK_DOCS_URL in (root / "README.md").read_text(encoding="utf-8")
    assert "   spacetrack\n" in (root / "docs" / "index.rst").read_text(encoding="utf-8")


def test_error_and_notice_types_are_exported_from_the_package():
    assert issubclass(TLEUnavailableError, RuntimeError)
    assert groundtrack.TLEUnavailableError is TLEUnavailableError
    assert issubclass(TLECacheNotice, UserWarning)
    assert groundtrack.TLECacheNotice is TLECacheNotice


# --------------------------------------------------------------------------- #
# Defensive branches: unusual inputs, I/O failures and platform differences
# --------------------------------------------------------------------------- #

def _with_valid_checksum(line):
    return line[:68] + str(tle_checksum(line))


@pytest.mark.parametrize("case, reason", [
    ("short_line", "checksum is wrong"),
    ("non_ascii", "non-ASCII"),
    ("day_zero", "cannot be read"),
    ("day_not_a_number", "cannot be read"),
])
def test_validate_tle_names_each_problem(shenzhou15_tle, case, reason):
    from groundtrack.track import _validate_tle

    l1, l2 = shenzhou15_tle
    if case == "short_line":
        l1 = l1[:60]
    elif case == "non_ascii":
        l1 = l1[:24] + "é" + l1[25:]
    elif case == "day_zero":
        l1 = _with_valid_checksum(l1[:20] + "000.50000000" + l1[32:])
    elif case == "day_not_a_number":
        l1 = _with_valid_checksum(l1[:20] + "0a3.24345303" + l1[32:])

    assert reason in _validate_tle(l1, l2, NORAD)


def test_folder_sync_failure_does_not_fail_the_save(tmp_path, monkeypatch):
    # Some file systems refuse to sync a folder; the file itself is already
    # synced, so the save still succeeds.
    from groundtrack import track

    real_fsync, calls = track.os.fsync, []

    def fsync(fd):
        calls.append(fd)
        if len(calls) == 2:          # 1: the file, 2: its folder
            raise OSError("not supported")
        return real_fsync(fd)
    monkeypatch.setattr(track.os, "fsync", fsync)

    target = tmp_path / "out.json"
    track._atomic_write_text(target, "saved")

    assert target.read_text(encoding="utf-8") == "saved"
    assert len(calls) == 2


def _patch_lock_open(monkeypatch, effects):
    """Make the next opens of a .lock file raise the given exceptions in
    turn; after that, and for every other file, os.open behaves normally."""
    from groundtrack import track

    real_open, pending = track.os.open, list(effects)

    def fake_open(path, flags, *args, **kwargs):
        if str(path).endswith(".lock") and pending:
            raise pending.pop(0)
        return real_open(path, flags, *args, **kwargs)
    monkeypatch.setattr(track.os, "open", fake_open)


def test_lock_released_between_attempt_and_check_is_retried(tmp_path, monkeypatch):
    from groundtrack import track

    # Another run's lock vanished between our failed create and our stat.
    _patch_lock_open(monkeypatch, [FileExistsError()])
    monkeypatch.setattr(track, "_TLE_LOCK_POLL_SECONDS", 0.0)

    with track._object_lock(tmp_path, NORAD, T0):
        assert (tmp_path / f"norad{NORAD}.lock").exists()
    assert not (tmp_path / f"norad{NORAD}.lock").exists()


def test_permission_error_on_posix_is_raised_not_retried(tmp_path, monkeypatch):
    from groundtrack import track

    monkeypatch.setattr(track.os, "name", "posix")
    _patch_lock_open(monkeypatch, [PermissionError("read-only cache folder")])

    with pytest.raises(PermissionError, match="read-only"):
        with track._object_lock(tmp_path, NORAD, T0):
            pass


def test_windows_retries_a_lock_that_is_being_deleted(tmp_path, monkeypatch):
    # Windows raises PermissionError while another process deletes its lock.
    from groundtrack import track

    lock = tmp_path / f"norad{NORAD}.lock"
    lock.write_text("pid 1\n", encoding="utf-8")
    monkeypatch.setattr(track.os, "name", "nt")
    _patch_lock_open(monkeypatch, [PermissionError("being deleted")])
    monkeypatch.setattr(track.time, "sleep", lambda s: lock.unlink(missing_ok=True))

    with track._object_lock(tmp_path, NORAD, T0):
        assert lock.exists()          # acquired on the retry
    assert not lock.exists()


def test_windows_permission_error_without_a_lock_is_raised(tmp_path, monkeypatch):
    # No lock file exists, so the PermissionError is real (e.g. a read-only
    # folder) and must not turn into a 60 s wait blamed on another run.
    from groundtrack import track

    monkeypatch.setattr(track.os, "name", "nt")
    _patch_lock_open(monkeypatch, [PermissionError("access denied")])

    with pytest.raises(PermissionError, match="access denied"):
        with track._object_lock(tmp_path, NORAD, T0):
            pass


def test_request_record_keeps_earlier_entries(tmp_path):
    from groundtrack import track

    record = tmp_path / f"norad{NORAD}.json"
    track._append_request_record(record, NORAD, {"outcome": "empty"})
    track._append_request_record(record, NORAD, {"outcome": "ok"})

    assert [r["outcome"] for r in json.loads(record.read_text(encoding="utf-8"))["requests"]] \
        == ["empty", "ok"]


def test_non_text_answer_is_treated_as_text(tmp_path):
    fake = FakeSpaceTrack(["not", "a", "tle"])     # neither str, bytes nor None

    with pytest.raises(TLEUnavailableError):
        _fetch(fake, tmp_path)
    assert _record(tmp_path)["requests"][0]["outcome"] == "empty"
    assert fake.n_requests == 1


def test_failure_to_record_an_error_keeps_the_original_error(tmp_path, monkeypatch, shenzhou15_tle):
    from groundtrack import track

    def broken(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(track, "_validate_tle", broken)
    monkeypatch.setattr(track, "_append_request_record", broken)

    with pytest.raises(OSError, match="disk full"):
        _fetch(FakeSpaceTrack("\n".join(shenzhou15_tle)), tmp_path)
    assert not (tmp_path / "tle" / f"norad{NORAD}.json").exists()


def test_naive_window_start_is_treated_as_utc(tmp_path, shenzhou15_tle):
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)

    l1, l2, path = _fetch(_NoClient(), tmp_path, t0=T0.replace(tzinfo=None))

    assert (l1, l2) == shenzhou15_tle
    assert path.name == "norad56873_t020240402T084000Z_lb7d.tle"   # same exact key


def test_build_track_metadata_records_the_normalised_id(tmp_path, shenzhou15_tle):
    from groundtrack import track

    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)
    meta_dir = tmp_path / "run"

    track.build_track_from_norad(
        56873.0, T0, T0 + timedelta(minutes=1), tmp_path, save_metadata_dir=meta_dir
    )

    meta = json.loads((meta_dir / "track_metadata.json").read_text(encoding="utf-8"))
    assert meta["norad_id"] == NORAD and isinstance(meta["norad_id"], int)
    assert meta["line1"] == shenzhou15_tle[0]


def test_folder_sync_is_skipped_on_windows(tmp_path, monkeypatch):
    # Windows cannot open a folder to sync it; the save must not try.
    from groundtrack import track

    real_open, opened = track.os.open, []

    def open_(path, flags, *args, **kwargs):
        opened.append(path)
        return real_open(path, flags, *args, **kwargs)
    monkeypatch.setattr(track.os, "name", "nt")
    monkeypatch.setattr(track.os, "open", open_)

    target = tmp_path / "out.json"
    track._atomic_write_text(target, "saved")

    assert target.read_text(encoding="utf-8") == "saved"
    assert tmp_path not in opened
