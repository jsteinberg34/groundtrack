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
