"""
The TLE cache's one-request-per-object rule, offline.

Space-Track allows one gp_history request per object for its lifetime, so
these tests count the requests a fake client receives and check that the cache
is looked up by object, not by the window or lookback a file was saved under.
TLE variants are synthesised from the committed Shenzhou-15 TLE (conftest).
"""

from datetime import datetime, timedelta, timezone

import pytest

import groundtrack
from groundtrack.track import TLEUnavailableError, fetch_tle_best_before_cached

from conftest import FakeSpaceTrack, make_tle_variant, write_legacy_cache_file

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


def test_error_type_is_a_runtime_error_exported_from_the_package():
    assert issubclass(TLEUnavailableError, RuntimeError)
    assert groundtrack.TLEUnavailableError is TLEUnavailableError
