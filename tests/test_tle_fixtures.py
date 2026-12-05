"""
Checks on the synthetic TLE helpers in conftest, so the TLE cache tests built
on them can trust their inputs. Offline.
"""

from datetime import datetime, timedelta, timezone

import pytest

from groundtrack.track import build_satellite_from_tle

from conftest import FakeSpaceTrack, make_tle_variant, tle_checksum, write_legacy_cache_file


def test_checksum_matches_the_real_tle(shenzhou15_tle):
    for line in shenzhou15_tle:
        assert tle_checksum(line) == int(line[68])


def test_unchanged_variant_is_the_original(shenzhou15_tle):
    assert make_tle_variant(*shenzhou15_tle) == shenzhou15_tle


def test_epoch_variant_parses_to_the_requested_epoch(shenzhou15_tle):
    want = datetime(2024, 4, 1, 18, 30, 0, tzinfo=timezone.utc)
    l1, l2 = make_tle_variant(*shenzhou15_tle, epoch=want)

    assert tle_checksum(l1) == int(l1[68])
    assert len(l1) == len(shenzhou15_tle[0])
    sat, _ = build_satellite_from_tle(l1, l2)
    got = sat.epoch.utc_datetime()
    assert abs(got - want) < timedelta(milliseconds=1)


def test_catalog_variant_changes_both_lines(shenzhou15_tle):
    l1, l2 = make_tle_variant(*shenzhou15_tle, catalog="A0058")
    assert l1[2:7] == "A0058" and l2[2:7] == "A0058"
    assert tle_checksum(l1) == int(l1[68]) and tle_checksum(l2) == int(l2[68])


def test_bad_checksum_variant_is_invalid(shenzhou15_tle):
    l1, _ = make_tle_variant(*shenzhou15_tle, bad_checksum=True)
    assert tle_checksum(l1) != int(l1[68])


def test_legacy_cache_file_uses_the_0_6_name(tmp_path, shenzhou15_tle):
    t = datetime(2024, 4, 2, 8, 40, 0, tzinfo=timezone.utc)
    path = write_legacy_cache_file(tmp_path, 56873, t, 7, *shenzhou15_tle)
    assert path == tmp_path / "tle" / "norad56873_t020240402T084000Z_lb7d.tle"
    assert [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln] == list(shenzhou15_tle)


def test_fake_space_track_counts_and_simulates_failures(shenzhou15_tle):
    fake = FakeSpaceTrack("tle text")
    fake.gp_history(norad_cat_id=1)
    fake.gp_history(norad_cat_id=2)
    assert fake.n_requests == 2
    assert fake.calls[1] == {"norad_cat_id": 2}

    failing = FakeSpaceTrack("", raises=ConnectionError("down"))
    with pytest.raises(ConnectionError):
        failing.gp_history(norad_cat_id=1)
    assert failing.n_requests == 1
