"""
TLE origin and age reporting, nearest selection, user-supplied TLEs and the
TLE age warning (0.7.0), offline.

Builds on the one-request-per-object cache tested in test_tle_cache.py. TLE
variants are synthesised from the committed Shenzhou-15 TLE (conftest).
"""

import json
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import groundtrack
from groundtrack import track
from groundtrack.track import (
    TLECacheNotice,
    _tle_epoch_utc,
    build_track_from_norad,
    fetch_tle_best_before_cached,
)

from conftest import FakeSpaceTrack, make_tle_variant, write_legacy_cache_file

# Fresh cache folders correctly emit TLECacheNotice; keep it out of the run
# summary. Tests about the notice capture it explicitly.
pytestmark = pytest.mark.filterwarnings("ignore::groundtrack.track.TLECacheNotice")

NORAD = 56873
T0 = datetime(2024, 4, 2, 8, 40, 0, tzinfo=timezone.utc)     # Shenzhou-15 window start


class _NoClient:
    """Fails the test if groundtrack touches the client at all."""
    def __getattr__(self, name):
        raise AssertionError(f"Space-Track client used (.{name}) when it must not be")


@pytest.fixture
def no_login(monkeypatch):
    """No credentials, and any login attempt fails the test."""
    monkeypatch.delenv("SPACETRACK_USER", raising=False)
    monkeypatch.delenv("SPACETRACK_PASS", raising=False)

    def refuse(**kwargs):
        raise AssertionError("Space-Track login attempted")
    monkeypatch.setattr(track, "load_spacetrack_client", refuse)


def _build(cache, t0=T0, minutes=1, **kwargs):
    return build_track_from_norad(NORAD, t0, t0 + timedelta(minutes=minutes), cache, **kwargs)


def _hours(a, b):
    return (a - b).total_seconds() / 3600.0


# --------------------------------------------------------------------------- #
# Origin, age and "from cache"
# --------------------------------------------------------------------------- #

def test_cached_space_track_tle_reports_origin_and_age(tmp_path, shenzhou15_tle, no_login):
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)

    result = _build(tmp_path, lookback_days=7)

    assert result["tle_origin"] == "space-track"
    assert result["tle_from_cache"] is True
    expected = _hours(T0, _tle_epoch_utc(shenzhou15_tle[0]))
    assert result["tle_age_hours"] == pytest.approx(expected)
    assert 2.8 < result["tle_age_hours"] < 2.9       # epoch about 05:50, start 08:40


def test_fresh_request_reports_space_track_not_from_cache(tmp_path, monkeypatch, shenzhou15_tle):
    fake = FakeSpaceTrack("\n".join(shenzhou15_tle))
    monkeypatch.setattr(track, "load_spacetrack_client", lambda **kw: fake)

    result = _build(tmp_path)

    assert result["tle_origin"] == "space-track"
    assert result["tle_from_cache"] is False
    assert fake.n_requests == 1


def test_hand_placed_file_reports_manual(tmp_path, shenzhou15_tle, no_login):
    manual = tmp_path / "tle" / f"norad{NORAD}_manual.tle"
    manual.parent.mkdir(parents=True)
    manual.write_text("\n".join(shenzhou15_tle) + "\n", encoding="utf-8")

    result = _build(tmp_path)

    assert result["tle_origin"] == "manual"
    assert result["tle_from_cache"] is True


@pytest.mark.parametrize("name, origin", [
    ("norad56873_t020240402T084000Z_lb7d.tle", "space-track"),
    ("norad56873_t020240402T084000Z_lb30d.tle", "space-track"),
    ("norad56873_user_20240402T055034Z.tle", "user"),
    ("norad56873_manual.tle", "manual"),
    ("norad56873_t0_from_a_paper.tle", "manual"),
])
def test_origin_is_read_from_the_file_name(name, origin):
    assert track._tle_origin(Path(name), NORAD) == origin


def test_age_is_negative_when_the_epoch_is_after_the_start(tmp_path, shenzhou15_tle, no_login):
    later = make_tle_variant(*shenzhou15_tle, epoch=T0 + timedelta(hours=2))
    manual = tmp_path / "tle" / f"norad{NORAD}_manual.tle"
    manual.parent.mkdir(parents=True)
    manual.write_text("\n".join(later) + "\n", encoding="utf-8")
    start = T0 + timedelta(hours=3)                       # the TLE is 1 h before this

    assert _build(tmp_path, t0=start)["tle_age_hours"] == pytest.approx(1.0, abs=1e-3)


def test_naive_start_is_utc_in_result_and_metadata(tmp_path, shenzhou15_tle, no_login):
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)

    aware = _build(tmp_path, save_metadata_dir=tmp_path / "aware")
    naive = build_track_from_norad(
        NORAD, T0.replace(tzinfo=None), (T0 + timedelta(minutes=1)).replace(tzinfo=None),
        tmp_path, save_metadata_dir=tmp_path / "naive",
    )

    assert naive["tle_age_hours"] == pytest.approx(aware["tle_age_hours"])
    a = json.loads((tmp_path / "aware" / "track_metadata.json").read_text(encoding="utf-8"))
    n = json.loads((tmp_path / "naive" / "track_metadata.json").read_text(encoding="utf-8"))
    assert n["analysis_start_utc"] == a["analysis_start_utc"] == "2024-04-02T08:40:00+00:00"


def test_metadata_records_origin_age_and_version(tmp_path, shenzhou15_tle, no_login):
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)

    result = _build(tmp_path, save_metadata_dir=tmp_path / "run")

    meta = json.loads((tmp_path / "run" / "track_metadata.json").read_text(encoding="utf-8"))
    assert meta["tle_origin"] == "space-track"
    assert meta["tle_from_cache"] is True
    assert meta["tle_age_hours"] == pytest.approx(result["tle_age_hours"])
    assert meta["groundtrack_version"] == groundtrack.__version__


@pytest.mark.parametrize("entry", ["fetch", "build"])
def test_new_folder_notice_points_at_the_callers_code(tmp_path, monkeypatch, shenzhou15_tle, entry):
    fake = FakeSpaceTrack("\n".join(shenzhou15_tle))
    monkeypatch.setattr(track, "load_spacetrack_client", lambda **kw: fake)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        if entry == "fetch":
            fetch_tle_best_before_cached(fake, NORAD, T0, tmp_path, lookback_days=7)
        else:
            _build(tmp_path)

    (notice,) = [w for w in caught if issubclass(w.category, TLECacheNotice)]
    assert Path(notice.filename).name == Path(__file__).name


# --------------------------------------------------------------------------- #
# Nearest selection
# --------------------------------------------------------------------------- #

def _manual(cache, name, tle):
    path = cache / "tle" / f"norad{NORAD}_{name}.tle"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(tle) + "\n", encoding="utf-8")
    return path


def _fetch(cache, selection, t0=T0, client=None):
    return fetch_tle_best_before_cached(client or _NoClient(), NORAD, t0, cache,
                                        lookback_days=7, selection=selection)


def test_before_is_the_default(tmp_path, shenzhou15_tle):
    earlier = make_tle_variant(*shenzhou15_tle, epoch=T0 - timedelta(hours=1))
    later = make_tle_variant(*shenzhou15_tle, epoch=T0 + timedelta(minutes=10))
    _manual(tmp_path, "a", earlier)
    _manual(tmp_path, "b", later)

    default = fetch_tle_best_before_cached(_NoClient(), NORAD, T0, tmp_path, lookback_days=7)

    assert default == _fetch(tmp_path, "before")
    assert default[:2] == earlier


def test_nearest_picks_a_closer_tle_after_the_start(tmp_path, shenzhou15_tle, no_login):
    earlier = make_tle_variant(*shenzhou15_tle, epoch=T0 - timedelta(hours=1))
    later = make_tle_variant(*shenzhou15_tle, epoch=T0 + timedelta(minutes=10))
    _manual(tmp_path, "a", earlier)
    _manual(tmp_path, "b", later)

    result = _build(tmp_path, tle_selection="nearest")

    assert (result["line1"], result["line2"]) == later
    assert result["tle_age_hours"] < 0


def test_nearest_serves_a_window_the_default_refuses(tmp_path, shenzhou15_tle):
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)
    earlier_window = _tle_epoch_utc(shenzhou15_tle[0]) - timedelta(days=1)

    with pytest.raises(groundtrack.TLEUnavailableError, match='tle_selection="nearest"'):
        _fetch(tmp_path, "before", t0=earlier_window)
    assert _fetch(tmp_path, "nearest", t0=earlier_window)[:2] == shenzhou15_tle


def test_nearest_ties_go_to_the_earlier_epoch(tmp_path, shenzhou15_tle):
    # Quarter days are stored exactly in a TLE epoch field, so the two
    # distances are exactly equal.
    noon = datetime(2024, 4, 2, 12, 0, tzinfo=timezone.utc)
    before = make_tle_variant(*shenzhou15_tle, epoch=noon - timedelta(hours=6))
    after = make_tle_variant(*shenzhou15_tle, epoch=noon + timedelta(hours=6))
    assert noon - _tle_epoch_utc(before[0]) == _tle_epoch_utc(after[0]) - noon
    _manual(tmp_path, "z_before", before)          # sorts after the other by name
    _manual(tmp_path, "a_after", after)

    assert _fetch(tmp_path, "nearest", t0=noon)[:2] == before


def test_nearest_does_not_use_the_exact_request_rule(tmp_path, shenzhou15_tle):
    # The exact file reproduces old results for "before"; "nearest" just picks
    # the closest epoch, here a newer TLE in another file.
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)
    closer = make_tle_variant(*shenzhou15_tle, epoch=T0 - timedelta(minutes=5))
    _manual(tmp_path, "closer", closer)

    assert _fetch(tmp_path, "before")[:2] == shenzhou15_tle
    assert _fetch(tmp_path, "nearest")[:2] == closer


@pytest.mark.parametrize("selection", ["before", "nearest"])
def test_record_only_raises_the_same_way_in_both_modes(tmp_path, selection):
    with pytest.raises(groundtrack.TLEUnavailableError):
        _fetch(tmp_path, selection, client=FakeSpaceTrack(""))   # one empty answer, recorded

    fake = FakeSpaceTrack("")
    with pytest.raises(groundtrack.TLEUnavailableError, match="already requested"):
        _fetch(tmp_path, selection, client=fake)
    assert fake.n_requests == 0


@pytest.mark.parametrize("selection", ["before", "nearest"])
def test_both_modes_send_the_same_one_request_when_nothing_is_cached(tmp_path, shenzhou15_tle, selection):
    fake = FakeSpaceTrack("\n".join(shenzhou15_tle))

    _fetch(tmp_path, selection, client=fake)
    _fetch(tmp_path, selection, client=fake)

    assert fake.n_requests == 1


@pytest.mark.parametrize("call", ["fetch", "build"])
def test_unknown_selection_is_rejected_before_any_folder(tmp_path, call):
    cache = tmp_path / "cache"
    with pytest.raises(ValueError, match="TLE selection"):
        if call == "fetch":
            _fetch(cache, "closest")
        else:
            _build(cache, tle_selection="closest")
    assert not cache.exists()


def test_metadata_records_the_selection(tmp_path, shenzhou15_tle, no_login):
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)

    _build(tmp_path, tle_selection="nearest", save_metadata_dir=tmp_path / "run")

    meta = json.loads((tmp_path / "run" / "track_metadata.json").read_text(encoding="utf-8"))
    assert meta["tle_selection"] == "nearest"
