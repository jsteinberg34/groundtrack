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

from conftest import FakeSpaceTrack, make_tle_variant, tle_checksum, write_legacy_cache_file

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


# --------------------------------------------------------------------------- #
# Supplied TLEs (tle=)
# --------------------------------------------------------------------------- #

USER_FILE = "norad56873_user_20240402T055034Z.tle"     # the fixture TLE's epoch


def _with_checksum(line):
    return line[:68] + str(tle_checksum(line))


def _counting_client(monkeypatch, tle_text):
    """Patch the login to hand out a request-counting fake client."""
    fake = FakeSpaceTrack(tle_text)
    monkeypatch.setattr(track, "load_spacetrack_client", lambda **kw: fake)
    return fake


def _snapshot(folder):
    return {p.relative_to(folder): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


@pytest.mark.parametrize("as_type", [tuple, list])
def test_supplied_pair_is_used_exactly_without_login(tmp_path, shenzhou15_tle, no_login, as_type):
    result = _build(tmp_path, tle=as_type(shenzhou15_tle))

    assert (result["line1"], result["line2"]) == shenzhou15_tle
    assert result["tle_origin"] == "user" and result["tle_from_cache"] is False
    assert Path(result["cache_path"]).name == USER_FILE
    assert not (tmp_path / "tle" / f"norad{NORAD}.json").exists()


def test_supplied_file_with_a_name_line_is_read(tmp_path, shenzhou15_tle, no_login):
    source = tmp_path / "from_the_website.txt"
    source.write_text("SZ-15 MODULE\n\n" + "\n".join(shenzhou15_tle) + "\n", encoding="utf-8")

    result = _build(tmp_path / "cache", tle=source)

    assert (result["line1"], result["line2"]) == shenzhou15_tle


def _bad_inputs(tmp_path, tle):
    l1, l2 = tle
    empty = tmp_path / "empty.tle"
    empty.write_text("", encoding="utf-8")
    two = tmp_path / "two.tle"
    other = make_tle_variant(*tle, epoch=T0 - timedelta(hours=8))
    two.write_text("\n".join([*tle, *other]) + "\n", encoding="utf-8")
    return {
        "bad checksum": make_tle_variant(*tle, bad_checksum=True),
        "another object": make_tle_variant(*tle, catalog="56874"),
        "one string": l1 + "\n" + l2,
        "line 1 as a path": l1,
        "three items": ("SZ-15", l1, l2),
        "lines swapped": (l2, l1),
        "empty file": empty,
        "two TLEs for N": two,
        "a number": 56873,
    }


@pytest.mark.parametrize("case", [
    "bad checksum", "another object", "one string", "line 1 as a path", "three items",
    "lines swapped", "empty file", "two TLEs for N", "a number",
])
def test_invalid_supplied_tle_is_rejected_before_anything_is_written(tmp_path, shenzhou15_tle, no_login, case):
    cache = tmp_path / "cache"
    bad = _bad_inputs(tmp_path, shenzhou15_tle)[case]

    with pytest.raises((ValueError, TypeError)):
        _build(cache, tle=bad)
    assert not cache.exists()


def test_missing_supplied_file_raises_file_not_found(tmp_path, no_login):
    cache = tmp_path / "cache"
    with pytest.raises(FileNotFoundError):
        _build(cache, tle=tmp_path / "no_such.tle")
    assert not cache.exists()


def test_saved_tle_is_reused_later_without_a_request(tmp_path, monkeypatch, shenzhou15_tle):
    fake = _counting_client(monkeypatch, "\n".join(shenzhou15_tle))
    _build(tmp_path, tle=shenzhou15_tle)

    later = _build(tmp_path, t0=T0 + timedelta(hours=1))

    assert (later["line1"], later["line2"]) == shenzhou15_tle
    assert later["tle_origin"] == "user" and later["tle_from_cache"] is True
    assert fake.n_requests == 0


def test_same_tle_twice_keeps_one_copy(tmp_path, shenzhou15_tle, no_login):
    _build(tmp_path, tle=shenzhou15_tle)
    _build(tmp_path, tle=shenzhou15_tle)

    assert sorted(p.name for p in (tmp_path / "tle").iterdir()) == [USER_FILE]


def test_same_orbit_from_another_source_reuses_the_file(tmp_path, shenzhou15_tle, no_login):
    # The same TLE as served by another Space-Track source: only the
    # element-set number and checksum differ.
    l1, l2 = shenzhou15_tle
    other_source = (_with_checksum(l1[:64] + " 239" + l1[68:]), l2)
    assert other_source[0] != l1

    _build(tmp_path, tle=shenzhou15_tle)
    before = _snapshot(tmp_path)
    result = _build(tmp_path, tle=other_source)

    assert (result["line1"], result["line2"]) == shenzhou15_tle    # the file's copy
    assert _snapshot(tmp_path) == before


def test_different_orbit_with_the_same_epoch_is_refused(tmp_path, shenzhou15_tle, no_login):
    l1, l2 = shenzhou15_tle
    assert l2[8:16] == " 41.4656"                                    # inclination field
    different = (l1, _with_checksum(l2[:8] + " 41.4657" + l2[16:]))
    _build(tmp_path, tle=shenzhou15_tle)
    before = _snapshot(tmp_path)

    with pytest.raises(ValueError, match="delete it"):
        _build(tmp_path, tle=different)
    assert _snapshot(tmp_path) == before


def test_supplying_never_touches_the_request_record(tmp_path, shenzhou15_tle, no_login):
    with pytest.raises(groundtrack.TLEUnavailableError):
        fetch_tle_best_before_cached(FakeSpaceTrack(""), NORAD, T0, tmp_path, lookback_days=7)
    record = tmp_path / "tle" / f"norad{NORAD}.json"
    before = record.read_bytes()

    result = _build(tmp_path, tle=shenzhou15_tle)

    assert record.read_bytes() == before
    assert result["tle_origin"] == "user"


def test_supplied_tle_works_despite_damaged_cache_files(tmp_path, shenzhou15_tle, no_login):
    tle_dir = tmp_path / "tle"
    tle_dir.mkdir()
    (tle_dir / f"norad{NORAD}_broken.tle").write_text("garbage", encoding="utf-8")
    (tle_dir / f"norad{NORAD}.json").write_text("{not json", encoding="utf-8")

    result = _build(tmp_path, tle=shenzhou15_tle)

    assert (result["line1"], result["line2"]) == shenzhou15_tle
    assert (tle_dir / f"norad{NORAD}_broken.tle").read_text(encoding="utf-8") == "garbage"


def test_supplied_tle_wins_over_the_cache(tmp_path, shenzhou15_tle, no_login):
    cached = make_tle_variant(*shenzhou15_tle, epoch=T0 - timedelta(minutes=5))
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *cached)

    result = _build(tmp_path, tle=shenzhou15_tle)

    assert (result["line1"], result["line2"]) == shenzhou15_tle


def test_deleting_the_saved_file_undoes_it(tmp_path, monkeypatch, shenzhou15_tle):
    fake = _counting_client(monkeypatch, "\n".join(shenzhou15_tle))
    saved = Path(_build(tmp_path, tle=shenzhou15_tle)["cache_path"])

    saved.unlink()
    result = _build(tmp_path)

    assert fake.n_requests == 1                 # a fresh object again: one request
    assert result["tle_origin"] == "space-track"


def test_save_tle_false_writes_nothing(tmp_path, monkeypatch, shenzhou15_tle):
    cache = tmp_path / "cache"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = _build(cache, tle=shenzhou15_tle, save_tle=False)

    assert (result["line1"], result["line2"]) == shenzhou15_tle
    assert result["cache_path"] is None
    assert not cache.exists()
    assert not [w for w in caught if issubclass(w.category, TLECacheNotice)]

    fake = _counting_client(monkeypatch, "\n".join(shenzhou15_tle))
    _build(cache)                                # as if tle= had never been passed
    assert fake.n_requests == 1


def test_saving_into_a_new_folder_emits_the_notice(tmp_path, shenzhou15_tle, no_login):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _build(tmp_path / "fresh", tle=shenzhou15_tle)

    (notice,) = [w for w in caught if issubclass(w.category, TLECacheNotice)]
    assert Path(notice.filename).name == Path(__file__).name


def test_refusal_hints_name_tle_first(tmp_path, shenzhou15_tle):
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)

    with pytest.raises(groundtrack.TLEUnavailableError) as err:
        _fetch(tmp_path, "before", t0=_tle_epoch_utc(shenzhou15_tle[0]) - timedelta(days=1))

    message = str(err.value)
    assert "tle=(line1, line2)" in message
    assert f"norad{NORAD}_manual.tle" in message
    assert "again" not in message                # no claim of an earlier request


# --------------------------------------------------------------------------- #
# TLE age warning
# --------------------------------------------------------------------------- #

def _age_warnings(caught):
    return [w for w in caught if issubclass(w.category, groundtrack.TLEAgeWarning)]


def _build_capturing(cache, **kwargs):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = _build(cache, **kwargs)
    return result, _age_warnings(caught)


def test_recent_tle_does_not_warn(tmp_path, shenzhou15_tle, no_login):
    _, warned = _build_capturing(tmp_path, tle=shenzhou15_tle)        # about 2.8 h old
    assert warned == []


def test_exactly_24_hours_does_not_warn(tmp_path, shenzhou15_tle, no_login):
    start = _tle_epoch_utc(shenzhou15_tle[0]) + timedelta(hours=24)
    result, warned = _build_capturing(tmp_path, t0=start, tle=shenzhou15_tle)

    assert result["tle_age_hours"] == pytest.approx(24.0)
    assert warned == []


def test_old_tle_warns_and_still_builds(tmp_path, shenzhou15_tle, no_login):
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)
    start = _tle_epoch_utc(shenzhou15_tle[0]) + timedelta(hours=30)

    result, warned = _build_capturing(tmp_path, t0=start)

    assert len(result["track_points"]) == 61
    (warning,) = warned
    message = str(warning.message)
    assert "30.0 h before the analysis start" in message
    assert "origin: space-track" in message
    assert "tle=(line1, line2)" in message
    assert Path(warning.filename).name == Path(__file__).name     # points at the caller


def test_supplied_tle_far_after_the_start_warns_in_plain_words(tmp_path, shenzhou15_tle, no_login):
    start = _tle_epoch_utc(shenzhou15_tle[0]) - timedelta(hours=40)

    result, warned = _build_capturing(tmp_path, t0=start, tle=shenzhou15_tle)

    assert (result["line1"], result["line2"]) == shenzhou15_tle
    (warning,) = warned
    assert "40.0 h after the analysis start" in str(warning.message)
    assert "origin: user" in str(warning.message)


def test_age_warning_is_exported_and_filterable():
    assert issubclass(groundtrack.TLEAgeWarning, UserWarning)
    assert track.TLE_AGE_WARNING_HOURS == 24


def test_pair_of_non_strings_is_a_type_error(tmp_path, no_login):
    with pytest.raises(TypeError, match="two strings"):
        _build(tmp_path / "cache", tle=(1, 2))
    assert not (tmp_path / "cache").exists()


def test_file_ignores_unreadable_pairs_and_other_objects(tmp_path, shenzhou15_tle, no_login):
    other = make_tle_variant(*shenzhou15_tle, catalog="25544")
    source = tmp_path / "mixed.tle"
    source.write_text("\n".join([
        "1 ????? not a real line", "2 ????? not a real line",    # unreadable catalog number
        *other,                                                    # another object
        *shenzhou15_tle,
    ]) + "\n", encoding="utf-8")

    result = _build(tmp_path / "cache", tle=source)

    assert (result["line1"], result["line2"]) == shenzhou15_tle


# --------------------------------------------------------------------------- #
# Review follow-ups: warning location, input edge cases, cache untouched
# --------------------------------------------------------------------------- #

def test_warnings_from_run_pipeline_point_at_the_callers_code(tmp_path, monkeypatch, shenzhou15_tle, no_login):
    monkeypatch.setattr("groundtrack.download.download_boxes", lambda **kw: {})
    # 30 h before the TLE's epoch: far enough to warn, and still propagatable.
    # (30 h after it the object has re-entered and SGP4 returns NaN positions.)
    start = _tle_epoch_utc(shenzhou15_tle[0]) - timedelta(hours=30)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        groundtrack.run_pipeline(
            norad_id=NORAD, start=start, end=start + timedelta(minutes=1),
            cache_dir=tmp_path / "fresh", output_dir=tmp_path / "out", event_name="ev",
            verbose=False, tle=shenzhou15_tle,
        )

    notices = [w for w in caught if issubclass(w.category, TLECacheNotice)]
    ages = [w for w in caught if issubclass(w.category, groundtrack.TLEAgeWarning)]
    assert len(notices) == 1 and len(ages) == 1
    for w in notices + ages:
        assert Path(w.filename).name == Path(__file__).name, w.filename


def test_unknown_selection_is_rejected_even_with_a_supplied_tle(tmp_path, shenzhou15_tle, no_login):
    with pytest.raises(ValueError, match="TLE selection"):
        _build(tmp_path / "cache", tle=shenzhou15_tle, tle_selection="closest")
    assert not (tmp_path / "cache").exists()


def test_line_1_difference_with_the_same_epoch_is_refused(tmp_path, shenzhou15_tle, no_login):
    l1, l2 = shenzhou15_tle
    assert l1[53:61] == " 15012-3"                                   # BSTAR field
    different = (_with_checksum(l1[:53] + " 25012-3" + l1[61:]), l2)
    _build(tmp_path, tle=shenzhou15_tle)

    with pytest.raises(ValueError, match="same epoch"):
        _build(tmp_path, tle=different)


@pytest.mark.parametrize("damage", ["garbage", "folder"])
def test_unreadable_saved_user_file_is_refused_clearly(tmp_path, shenzhou15_tle, no_login, damage):
    saved = tmp_path / "tle" / USER_FILE
    saved.parent.mkdir(parents=True)
    if damage == "garbage":
        saved.write_text("garbage", encoding="utf-8")
    else:
        saved.mkdir()

    with pytest.raises(ValueError, match="cannot be read"):
        _build(tmp_path, tle=shenzhou15_tle)


def test_nearest_breaks_equal_epochs_by_file_name(tmp_path, shenzhou15_tle):
    _manual(tmp_path, "b_copy", shenzhou15_tle)
    first = _manual(tmp_path, "a_copy", shenzhou15_tle)

    assert _fetch(tmp_path, "nearest")[2] == first


def test_naive_end_is_utc_in_the_metadata(tmp_path, shenzhou15_tle, no_login):
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *shenzhou15_tle)
    end = (T0 + timedelta(minutes=1)).replace(tzinfo=None)

    build_track_from_norad(NORAD, T0, end, tmp_path, save_metadata_dir=tmp_path / "run")

    meta = json.loads((tmp_path / "run" / "track_metadata.json").read_text(encoding="utf-8"))
    assert meta["analysis_end_utc"] == "2024-04-02T08:41:00+00:00"


def test_supplying_adds_exactly_one_file_and_changes_nothing_else(tmp_path, shenzhou15_tle, no_login):
    other = make_tle_variant(*shenzhou15_tle, epoch=T0 - timedelta(hours=9))
    write_legacy_cache_file(tmp_path, NORAD, T0 - timedelta(days=1), 7, *other)
    with pytest.raises(groundtrack.TLEUnavailableError):
        fetch_tle_best_before_cached(FakeSpaceTrack(""), 25544, T0, tmp_path, lookback_days=7)
    before = _snapshot(tmp_path)

    _build(tmp_path, tle=shenzhou15_tle)

    after = _snapshot(tmp_path)
    assert {k: v for k, v in after.items() if k in before} == before
    assert sorted(set(after) - set(before)) == [Path("tle") / USER_FILE]


def test_damaged_cache_is_left_alone_and_the_user_tle_is_saved(tmp_path, shenzhou15_tle, no_login):
    tle_dir = tmp_path / "tle"
    tle_dir.mkdir()
    (tle_dir / f"norad{NORAD}.json").write_text("{not json", encoding="utf-8")

    _build(tmp_path, tle=shenzhou15_tle)

    assert (tle_dir / f"norad{NORAD}.json").read_text(encoding="utf-8") == "{not json"
    assert (tle_dir / USER_FILE).exists()


def test_supplied_str_path_alpha5_bom_and_duplicates(tmp_path, shenzhou15_tle, no_login):
    alpha5 = make_tle_variant(*shenzhou15_tle, catalog="A0058")
    source = tmp_path / "1 notepad export.tle"        # starts with "1 ", but is a real file
    source.write_bytes(("﻿" + "\n".join([*alpha5, *alpha5]) + "\n").encode("utf-8"))

    result = build_track_from_norad(100058, T0, T0 + timedelta(minutes=1), tmp_path / "cache",
                                    tle=str(source))

    assert (result["line1"], result["line2"]) == alpha5


def test_metadata_marks_options_ignored_by_tle(tmp_path, shenzhou15_tle, no_login):
    _build(tmp_path, tle=shenzhou15_tle, tle_selection="nearest", save_metadata_dir=tmp_path / "run")

    meta = json.loads((tmp_path / "run" / "track_metadata.json").read_text(encoding="utf-8"))
    assert meta["tle_selection"] is None and meta["lookback_days"] is None
    assert meta["tle_origin"] == "user"


def test_origin_accepts_a_fractional_lookback_in_the_name():
    assert track._tle_origin(Path("norad56873_t020240402T084000Z_lb7.5d.tle"), NORAD) == "space-track"


# --------------------------------------------------------------------------- #
# A run folder never ends up naming a TLE or window that did not produce it
# --------------------------------------------------------------------------- #

def _meta(folder):
    return json.loads((folder / "track_metadata.json").read_text(encoding="utf-8"))


def test_rerun_with_the_same_tle_and_window_reuses_the_folder(tmp_path, shenzhou15_tle, no_login):
    run = tmp_path / "run"
    _build(tmp_path, tle=shenzhou15_tle, save_metadata_dir=run)
    _build(tmp_path, tle=shenzhou15_tle, save_metadata_dir=run)

    assert _meta(run)["line1"] == shenzhou15_tle[0]


def test_rerun_with_a_copy_from_another_source_reuses_the_folder(tmp_path, shenzhou15_tle, no_login):
    l1, l2 = shenzhou15_tle
    other_source = (_with_checksum(l1[:64] + " 239" + l1[68:]), l2)
    run = tmp_path / "run"
    _build(tmp_path, tle=shenzhou15_tle, save_tle=False, save_metadata_dir=run)

    _build(tmp_path, tle=other_source, save_tle=False, save_metadata_dir=run)

    assert _meta(run)["line1"] == other_source[0]


def test_rerun_with_a_different_tle_is_refused_before_anything_is_written(
        tmp_path, shenzhou15_tle, no_login):
    other = make_tle_variant(*shenzhou15_tle, epoch=T0 - timedelta(hours=5))
    run = tmp_path / "run"
    _build(tmp_path / "first", tle=shenzhou15_tle, save_metadata_dir=run)
    before = _snapshot(tmp_path)

    with pytest.raises(ValueError, match="different TLE.*new event_name"):
        _build(tmp_path / "second", tle=other, save_metadata_dir=run)

    assert _snapshot(tmp_path) == before            # no record rewritten, no TLE saved


def test_rerun_with_a_different_window_is_refused(tmp_path, shenzhou15_tle, no_login):
    run = tmp_path / "run"
    _build(tmp_path, tle=shenzhou15_tle, save_metadata_dir=run)
    before = _snapshot(run)

    with pytest.raises(ValueError, match="different window"):
        _build(tmp_path, tle=shenzhou15_tle, minutes=2, save_metadata_dir=run)

    assert _snapshot(run) == before


def test_rerun_whose_cached_tle_differs_is_refused(tmp_path, shenzhou15_tle, no_login):
    # First run with one TLE, then the cache serves another for the same folder.
    other = make_tle_variant(*shenzhou15_tle, epoch=T0 - timedelta(hours=5))
    run = tmp_path / "run"
    _build(tmp_path, tle=shenzhou15_tle, save_tle=False, save_metadata_dir=run)
    write_legacy_cache_file(tmp_path, NORAD, T0, 7, *other)
    before = _snapshot(run)

    with pytest.raises(ValueError, match="different TLE"):
        _build(tmp_path, save_metadata_dir=run)

    assert _snapshot(run) == before


@pytest.mark.parametrize("content", ["{not json", "[]", '{"line1": "x"}',
                                     '{"line1": 1, "line2": 2, "analysis_start_utc": "2024-04-02T08:40:00+00:00", '
                                     '"analysis_end_utc": "2024-04-02T08:41:00+00:00"}'])
def test_unreadable_run_record_is_refused(tmp_path, shenzhou15_tle, no_login, content):
    run = tmp_path / "run"
    run.mkdir()
    (run / "track_metadata.json").write_text(content, encoding="utf-8")

    with pytest.raises(ValueError, match="cannot be read.*new event_name"):
        _build(tmp_path, tle=shenzhou15_tle, save_metadata_dir=run)

    assert (run / "track_metadata.json").read_text(encoding="utf-8") == content


# --------------------------------------------------------------------------- #
# The Space-Track client is closed after a request
# --------------------------------------------------------------------------- #

class _ClosingFake(FakeSpaceTrack):
    def __init__(self, *args, close_raises=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.closed = 0
        self._close_raises = close_raises

    def close(self):
        self.closed += 1
        if self._close_raises is not None:
            raise self._close_raises


def test_client_is_closed_after_a_request(tmp_path, shenzhou15_tle, monkeypatch):
    fake = _ClosingFake("\n".join(shenzhou15_tle))
    monkeypatch.setattr(track, "load_spacetrack_client", lambda **kw: fake)

    _build(tmp_path)

    assert fake.n_requests == 1 and fake.closed == 1


def test_client_is_closed_when_the_request_fails(tmp_path, monkeypatch):
    fake = _ClosingFake("", raises=ConnectionError("down"))
    monkeypatch.setattr(track, "load_spacetrack_client", lambda **kw: fake)

    with pytest.raises(ConnectionError):
        _build(tmp_path)

    assert fake.closed == 1


def test_a_failed_logout_does_not_lose_the_tle(tmp_path, shenzhou15_tle, monkeypatch):
    fake = _ClosingFake("\n".join(shenzhou15_tle), close_raises=RuntimeError("logout failed"))
    monkeypatch.setattr(track, "load_spacetrack_client", lambda **kw: fake)

    result = _build(tmp_path)

    assert result["line1"] == shenzhou15_tle[0] and fake.closed == 1


def test_lazy_client_close_without_a_login_does_nothing():
    lazy = track._LazySpaceTrackClient(username=None, password=None)
    lazy.close()                                    # never logged in: no client to close
    assert lazy.__dict__["_client"] is None


# --------------------------------------------------------------------------- #
# Reused saved copies and damaged duplicates
# --------------------------------------------------------------------------- #

def test_resupplying_a_saved_tle_reports_it_as_from_the_cache(tmp_path, shenzhou15_tle, no_login):
    l1, l2 = shenzhou15_tle
    other_source = (_with_checksum(l1[:64] + " 239" + l1[68:]), l2)
    assert _build(tmp_path, tle=shenzhou15_tle)["tle_from_cache"] is False

    again = _build(tmp_path, tle=shenzhou15_tle)
    copy = _build(tmp_path, tle=other_source)

    assert again["tle_from_cache"] is True
    assert copy["tle_from_cache"] is True and copy["line1"] == l1      # the saved copy's lines


def test_unsaved_supplied_tle_is_never_from_the_cache(tmp_path, shenzhou15_tle, no_login):
    _build(tmp_path, tle=shenzhou15_tle)
    assert _build(tmp_path, tle=shenzhou15_tle, save_tle=False)["tle_from_cache"] is False


@pytest.mark.parametrize("damaged_first", [True, False])
def test_file_with_a_damaged_copy_uses_the_good_copy(tmp_path, shenzhou15_tle, no_login, damaged_first):
    l1, l2 = shenzhou15_tle
    damaged = (l1[:68] + str((int(l1[68]) + 1) % 10), l2)
    pairs = [damaged, shenzhou15_tle] if damaged_first else [shenzhou15_tle, damaged]
    source = tmp_path / "pasted.tle"
    source.write_text("\n".join(line for pair in pairs for line in pair) + "\n", encoding="utf-8")

    result = _build(tmp_path / "cache", tle=source, save_tle=False)

    assert (result["line1"], result["line2"]) == shenzhou15_tle


def test_file_with_only_a_damaged_copy_is_still_refused(tmp_path, shenzhou15_tle, no_login):
    l1, l2 = shenzhou15_tle
    source = tmp_path / "pasted.tle"
    source.write_text(l1[:68] + str((int(l1[68]) + 1) % 10) + "\n" + l2 + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="checksum"):
        _build(tmp_path / "cache", tle=source, save_tle=False)


def test_folder_for_another_window_is_refused_before_any_request(tmp_path, shenzhou15_tle, monkeypatch):
    run = tmp_path / "run"
    _build(tmp_path / "first", tle=shenzhou15_tle, save_tle=False, save_metadata_dir=run)
    fake = _counting_client(monkeypatch, "\n".join(shenzhou15_tle))

    with pytest.raises(ValueError, match="different window"):
        _build(tmp_path / "cache", minutes=2, save_metadata_dir=run)

    assert fake.n_requests == 0
    assert not (tmp_path / "cache").exists()        # no TLE cache created, nothing requested


def test_tle_refused_after_a_request_needs_no_second_request(tmp_path, shenzhou15_tle, monkeypatch):
    other = make_tle_variant(*shenzhou15_tle, epoch=T0 - timedelta(hours=5))
    run = tmp_path / "run"
    _build(tmp_path / "first", tle=other, save_tle=False, save_metadata_dir=run)
    fake = _counting_client(monkeypatch, "\n".join(shenzhou15_tle))

    with pytest.raises(ValueError, match="different TLE.*overwrite_existing=True"):
        _build(tmp_path / "cache", save_metadata_dir=run)
    result = _build(tmp_path / "cache", save_metadata_dir=tmp_path / "new_run")

    assert fake.n_requests == 1 and result["tle_from_cache"] is True


def test_folder_for_another_step_is_refused_and_old_records_without_one_pass(
        tmp_path, shenzhou15_tle, no_login):
    run = tmp_path / "run"
    _build(tmp_path, tle=shenzhou15_tle, save_metadata_dir=run)
    with pytest.raises(ValueError, match="different step_seconds"):
        _build(tmp_path, tle=shenzhou15_tle, step_seconds=2, save_metadata_dir=run)

    record = _meta(run)
    del record["step_seconds"]
    (run / "track_metadata.json").write_text(json.dumps(record), encoding="utf-8")
    _build(tmp_path, tle=shenzhou15_tle, step_seconds=2, save_metadata_dir=run)


def test_run_record_with_z_times_is_read(tmp_path, shenzhou15_tle, no_login):
    run = tmp_path / "run"
    _build(tmp_path, tle=shenzhou15_tle, save_metadata_dir=run)
    record = _meta(run)
    record["analysis_start_utc"] = "2024-04-02T08:40:00Z"
    record["analysis_end_utc"] = "2024-04-02T08:41:00Z"
    (run / "track_metadata.json").write_text(json.dumps(record), encoding="utf-8")

    _build(tmp_path, tle=shenzhou15_tle, save_metadata_dir=run)


def test_run_record_with_a_non_numeric_step_is_refused(tmp_path, shenzhou15_tle, no_login):
    run = tmp_path / "run"
    _build(tmp_path, tle=shenzhou15_tle, save_metadata_dir=run)
    record = _meta(run)
    record["step_seconds"] = "1"
    (run / "track_metadata.json").write_text(json.dumps(record), encoding="utf-8")

    with pytest.raises(ValueError, match="cannot be read"):
        _build(tmp_path, tle=shenzhou15_tle, save_metadata_dir=run)


def test_file_with_a_copy_damaged_in_its_elements_names_the_damage(tmp_path, shenzhou15_tle, no_login):
    l1, l2 = shenzhou15_tle
    body = l1[:40] + str((int(l1[40]) + 1) % 10) + l1[41:]             # checksum now wrong
    source = tmp_path / "pasted.tle"
    source.write_text("\n".join([body, l2, l1, l2]) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="holds 2 .*1 fail the checksum"):
        _build(tmp_path / "cache", tle=source, save_tle=False)


# --------------------------------------------------------------------------- #
# Final-review edge cases
# --------------------------------------------------------------------------- #

def test_several_tles_in_one_string_get_the_documented_error(tmp_path, shenzhou15_tle, no_login):
    block = "\n".join([*shenzhou15_tle] * 3)          # well past the 255-character name limit
    assert len(block) > 300

    with pytest.raises(ValueError, match="looks like TLE text in one string"):
        _build(tmp_path, tle=block)


def test_long_tle_text_on_one_line_gets_the_documented_error(tmp_path, shenzhou15_tle, no_login):
    # No newline, so the path is checked; the name is too long, which raises OSError.
    one_line = "   ".join([*shenzhou15_tle] * 3)
    assert len(one_line) > 300 and "\n" not in one_line

    with pytest.raises(ValueError, match="looks like TLE text in one string"):
        _build(tmp_path, tle=one_line)


def test_relative_file_name_starting_like_a_tle_line_is_read(tmp_path, shenzhou15_tle, no_login,
                                                             monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "1 export.tle").write_text("\n".join(shenzhou15_tle) + "\n", encoding="utf-8")

    result = _build(tmp_path / "cache", tle="1 export.tle", save_tle=False)

    assert result["line1"] == shenzhou15_tle[0]


def test_tle_path_with_a_tilde_is_expanded(tmp_path, shenzhou15_tle, no_login, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "sz15.tle").write_text("\n".join(shenzhou15_tle) + "\n", encoding="utf-8")

    result = _build(tmp_path / "cache", tle="~/sz15.tle", save_tle=False)

    assert result["line1"] == shenzhou15_tle[0]


@pytest.mark.parametrize("empty", ["", "   "])
def test_empty_tle_string_is_refused_clearly(tmp_path, no_login, empty):
    with pytest.raises(ValueError, match="empty string"):
        _build(tmp_path, tle=empty)


def test_failed_logout_still_closes_the_connection():
    class Connection:
        closed = False

        def close(self):
            self.closed = True

    class Client:
        def __init__(self):
            self.client = Connection()

        def close(self):                            # spacetrack logs out first, then closes
            raise ConnectionError("logout timed out")

    client = Client()
    lazy = track._LazySpaceTrackClient(username=None, password=None)
    lazy.__dict__["_client"] = client

    lazy.close()

    assert client.client.closed is True


def test_failed_logout_and_failed_close_are_both_swallowed():
    class Broken:
        def close(self):
            raise OSError("closed already")

    class Client:
        client = Broken()

        def close(self):
            raise ConnectionError("logout timed out")

    lazy = track._LazySpaceTrackClient(username=None, password=None)
    lazy.__dict__["_client"] = Client()
    lazy.close()
