"""
Unit tests for groundtrack.pipeline.

Covers the pure _parse_utc helper, plus run_pipeline's orchestration with the
two network-bound stages (build_track_from_norad, download_boxes) replaced by
spies -- so the stage wiring is verified with no network.
"""

from datetime import datetime, timedelta, timezone

from groundtrack.pipeline import _parse_utc, run_pipeline
from groundtrack.types import TrackPoint


# The same instant expressed three different ways.
EXPECTED = datetime(2024, 4, 2, 8, 40, 0, tzinfo=timezone.utc)


def test_parse_utc_iso_string_with_z():
    result = _parse_utc("2024-04-02T08:40:00Z")
    assert result.tzinfo is not None
    assert result == EXPECTED


def test_parse_utc_naive_datetime_assumed_utc():
    result = _parse_utc(datetime(2024, 4, 2, 8, 40, 0))
    assert result.tzinfo is not None
    assert result == EXPECTED


def test_parse_utc_aware_datetime_converted_to_utc():
    aware = datetime(2024, 4, 2, 10, 40, 0, tzinfo=timezone(timedelta(hours=2)))
    result = _parse_utc(aware)
    assert result.utcoffset() == timedelta(0)
    assert result == EXPECTED


# --------------------------------------------------------------------------- #
# run_pipeline orchestration with spied stages
# --------------------------------------------------------------------------- #

def test_run_pipeline_wires_stages(tmp_path, monkeypatch):
    # A realistic spy track (>= 2 points) so the real tiling stage produces boxes.
    t0 = datetime(2020, 1, 1, tzinfo=timezone.utc)
    track_points = [
        TrackPoint(time=t0 + timedelta(seconds=10 * i), lat=0.0, lon=0.5 * i, altitude_km=100.0)
        for i in range(40)
    ]

    captured = {}

    def fake_build_track(**kwargs):
        captured["track_kwargs"] = kwargs
        return {"track_points": track_points, "line1": "", "line2": ""}

    def fake_download(**kwargs):
        captured["download_kwargs"] = kwargs
        return {"manifest": "sentinel"}

    # run_pipeline imports these lazily from their source modules, so patch there.
    monkeypatch.setattr("groundtrack.track.build_track_from_norad", fake_build_track)
    monkeypatch.setattr("groundtrack.download.download_boxes", fake_download)

    result = run_pipeline(
        norad_id=56873,
        start="2024-04-02T08:40:00Z",
        end="2024-04-02T09:00:00Z",
        cache_dir=tmp_path / "cache",
        output_dir=tmp_path / "out",
        event_name="ev",
        verbose=False,
    )

    # String inputs were parsed to tz-aware UTC and passed to the track stage.
    assert captured["track_kwargs"]["analysis_start_utc"] == EXPECTED
    assert captured["track_kwargs"]["analysis_start_utc"].tzinfo is not None

    # The real tiling stage ran on the spy's track points and produced boxes,
    # which were converted into download requests for the download stage.
    assert len(result["boxes"]) > 0
    assert len(captured["download_kwargs"]["download_requests"]) == len(result["boxes"])
    assert captured["download_kwargs"]["track_points"] is track_points

    # The orchestration return shape.
    assert set(result) == {"track", "boxes", "manifest"}
    assert result["manifest"] == {"manifest": "sentinel"}


def test_run_pipeline_passes_tle_options_to_the_track_stage(tmp_path, monkeypatch):
    t0 = datetime(2020, 1, 1, tzinfo=timezone.utc)
    track_points = [
        TrackPoint(time=t0 + timedelta(seconds=10 * i), lat=0.0, lon=0.5 * i, altitude_km=100.0)
        for i in range(40)
    ]
    captured = {}

    def fake_build_track(**kwargs):
        captured.update(kwargs)
        return {"track_points": track_points, "line1": "", "line2": ""}

    monkeypatch.setattr("groundtrack.track.build_track_from_norad", fake_build_track)
    monkeypatch.setattr("groundtrack.download.download_boxes", lambda **kw: {})

    run_pipeline(norad_id=56873, start="2024-04-02T08:40:00Z", end="2024-04-02T09:00:00Z",
                 cache_dir=tmp_path / "cache", output_dir=tmp_path / "out", event_name="ev",
                 verbose=False, tle_selection="nearest")

    assert captured["tle_selection"] == "nearest"


def test_run_pipeline_passes_a_supplied_tle_to_the_track_stage(tmp_path, monkeypatch):
    t0 = datetime(2020, 1, 1, tzinfo=timezone.utc)
    track_points = [
        TrackPoint(time=t0 + timedelta(seconds=10 * i), lat=0.0, lon=0.5 * i, altitude_km=100.0)
        for i in range(40)
    ]
    captured = {}

    def fake_build_track(**kwargs):
        captured.update(kwargs)
        return {"track_points": track_points, "line1": "", "line2": ""}

    monkeypatch.setattr("groundtrack.track.build_track_from_norad", fake_build_track)
    monkeypatch.setattr("groundtrack.download.download_boxes", lambda **kw: {})

    run_pipeline(norad_id=56873, start="2024-04-02T08:40:00Z", end="2024-04-02T09:00:00Z",
                 cache_dir=tmp_path / "cache", output_dir=tmp_path / "out", event_name="ev",
                 verbose=False, tle=("line1", "line2"), save_tle=False)

    assert captured["tle"] == ("line1", "line2")
    assert captured["save_tle"] is False


def test_run_pipeline_skip_ocean_controls_all_ocean_boxes(tmp_path, monkeypatch):
    # A track wholly over the mid-Atlantic: every box is open ocean, so the
    # real land mask drops them all by default and keeps them with False.
    t0 = datetime(2020, 1, 1, tzinfo=timezone.utc)
    track_points = [
        TrackPoint(time=t0 + timedelta(seconds=10 * i), lat=0.0, lon=-30.0 + 0.1 * i, altitude_km=100.0)
        for i in range(40)
    ]
    monkeypatch.setattr("groundtrack.track.build_track_from_norad",
                        lambda **kw: {"track_points": track_points, "line1": "", "line2": ""})
    monkeypatch.setattr("groundtrack.download.download_boxes", lambda **kw: {})

    def boxes(**kwargs):
        return run_pipeline(norad_id=56873, start="2024-04-02T08:40:00Z", end="2024-04-02T09:00:00Z",
                            cache_dir=tmp_path / "cache", output_dir=tmp_path / "out", event_name="ev",
                            verbose=False, **kwargs)["boxes"]

    assert boxes() == []
    assert len(boxes(skip_ocean=False)) > 0


# --------------------------------------------------------------------------- #
# The run folder records the TLE (real track stage, download stubbed)
# --------------------------------------------------------------------------- #

def _cached_tle(cache, shenzhou15_tle):
    path = cache / "tle" / "norad56873_t020240402T084000Z_lb7d.tle"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(shenzhou15_tle) + "\n", encoding="utf-8")


def test_run_pipeline_records_its_tle_in_the_run_folder(tmp_path, monkeypatch, capsys, shenzhou15_tle):
    import json

    seen_before_download = {}

    def fake_download(**kwargs):
        meta = tmp_path / "out" / "ev" / "track_metadata.json"
        seen_before_download["exists"] = meta.exists()
        return {}

    monkeypatch.delenv("SPACETRACK_USER", raising=False)
    monkeypatch.delenv("SPACETRACK_PASS", raising=False)
    monkeypatch.setattr("groundtrack.download.download_boxes", fake_download)
    _cached_tle(tmp_path / "cache", shenzhou15_tle)

    run_pipeline(norad_id=56873, start="2024-04-02T08:40:00Z", end="2024-04-02T08:45:00Z",
                 cache_dir=tmp_path / "cache", output_dir=tmp_path / "out", event_name="ev")

    meta = json.loads((tmp_path / "out" / "ev" / "track_metadata.json").read_text(encoding="utf-8"))
    assert seen_before_download["exists"] is True
    assert [meta["line1"], meta["line2"]] == list(shenzhou15_tle)
    assert meta["tle_origin"] == "space-track" and meta["tle_from_cache"] is True
    assert 2.8 < meta["tle_age_hours"] < 2.9
    assert meta["tle_selection"] == "before" and meta["groundtrack_version"]
    assert "h before the start (origin: space-track)" in capsys.readouterr().out


def test_positional_calls_still_work(tmp_path, monkeypatch, shenzhou15_tle):
    # New parameters were appended, so 0.6.2-style positional calls still bind
    # every argument to the same parameter.
    from groundtrack.track import build_track_from_norad

    monkeypatch.delenv("SPACETRACK_USER", raising=False)
    monkeypatch.delenv("SPACETRACK_PASS", raising=False)
    monkeypatch.setattr("groundtrack.download.download_boxes", lambda **kw: {})
    _cached_tle(tmp_path / "cache", shenzhou15_tle)
    start = datetime(2024, 4, 2, 8, 40, tzinfo=timezone.utc)

    result = build_track_from_norad(
        56873, start, start + timedelta(minutes=1), tmp_path / "cache", 7, 1, None, None,
        tmp_path / "meta",
    )
    assert (tmp_path / "meta" / "track_metadata.json").exists()
    assert result["line1"] == shenzhou15_tle[0]

    pipeline_result = run_pipeline(
        56873, "2024-04-02T08:40:00Z", "2024-04-02T08:45:00Z", tmp_path / "cache",
        tmp_path / "out", "ev", 7, 1,
    )
    assert pipeline_result["track"]["line1"] == shenzhou15_tle[0]


def test_parse_utc_iso_string_without_offset_is_utc_not_local(monkeypatch):
    # Off UTC, the old code read the string as local time (US Central: 13:40Z).
    import time
    if not hasattr(time, "tzset"):
        import pytest
        pytest.skip("time.tzset is not available on this platform")
    monkeypatch.setenv("TZ", "America/Chicago")
    time.tzset()
    try:
        assert _parse_utc("2024-04-02T08:40:00") == EXPECTED
        assert _parse_utc("2024-04-02T10:40:00+02:00") == EXPECTED
    finally:
        monkeypatch.undo()
        time.tzset()


def test_run_pipeline_refuses_a_folder_from_another_tle_before_downloading(
        tmp_path, monkeypatch, shenzhou15_tle):
    import json
    import pytest
    from conftest import make_tle_variant

    monkeypatch.delenv("SPACETRACK_USER", raising=False)
    monkeypatch.delenv("SPACETRACK_PASS", raising=False)
    downloads = []
    monkeypatch.setattr("groundtrack.download.download_boxes", lambda **kw: downloads.append(kw) or {})
    common = dict(norad_id=56873, start="2024-04-02T08:40:00Z", end="2024-04-02T08:45:00Z",
                  cache_dir=tmp_path / "cache", output_dir=tmp_path / "out", event_name="ev",
                  verbose=False, save_tle=False)
    run_pipeline(tle=shenzhou15_tle, **common)
    record = (tmp_path / "out" / "ev" / "track_metadata.json").read_text(encoding="utf-8")
    other = make_tle_variant(*shenzhou15_tle, epoch=EXPECTED - timedelta(hours=5))

    with pytest.raises(ValueError, match="different TLE"):
        run_pipeline(tle=other, **common)

    assert len(downloads) == 1                       # the refused run downloaded nothing
    assert (tmp_path / "out" / "ev" / "track_metadata.json").read_text(encoding="utf-8") == record
    assert json.loads(record)["line1"] == shenzhou15_tle[0]
    run_pipeline(tle=shenzhou15_tle, **common)       # resuming with the same TLE still works
    assert len(downloads) == 2
