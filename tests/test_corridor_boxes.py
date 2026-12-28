"""
Corridor-sized boxes (0.8.0): every point within corridor_km of the track lies
inside some box, boxes are no larger than that needs, ocean skipping is
unchanged, and a box's time window covers the stations it can claim.

Synthetic great-circle tracks at orbital speed (7.4 km per 1 s step); offline.
"""

from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from obspy.geodetics import kilometers2degrees

from groundtrack.geodesy import wrap_lon_deg
from groundtrack.tiling import (
    DEFAULT_CELERITY_KM_S,
    MAX_SLANT_KM,
    MAX_SOURCE_ALTITUDE_KM,
    corridor_box_bounds,
    filter_ocean_boxes,
    track_to_box_windows,
)
from groundtrack.types import TrackPoint

R = 6371.0
D_KM = 200.0
T0 = datetime(2024, 1, 1, tzinfo=timezone.utc)


def _dest(lat, lon, az, d_km):
    la, lo, a, d = np.radians(lat), np.radians(lon), np.radians(az), np.asarray(d_km) / R
    la2 = np.arcsin(np.sin(la) * np.cos(d) + np.cos(la) * np.sin(d) * np.cos(a))
    lo2 = lo + np.arctan2(np.sin(a) * np.sin(d) * np.cos(la), np.cos(d) - np.sin(la) * np.sin(la2))
    return np.degrees(la2), np.degrees(lo2)


def _azimuth(lat1, lon1, lat2, lon2):
    la1, la2, dl = np.radians(lat1), np.radians(lat2), np.radians(lon2 - lon1)
    return np.degrees(np.arctan2(np.sin(dl) * np.cos(la2),
                                 np.cos(la1) * np.sin(la2) - np.sin(la1) * np.cos(la2) * np.cos(dl)))


def synth(lat0, lon0, az, km=4000.0, step_s=1):
    """Great-circle track from (lat0, lon0) heading az, 7.4 km/s, one point per step_s."""
    n = int(km / (7.4 * step_s)) + 1
    d = 7.4 * step_s * np.arange(n)
    la, lo = _dest(np.full(n, lat0), np.full(n, lon0), np.full(n, az), d)
    return [TrackPoint(time=T0 + timedelta(seconds=i * step_s), lat=float(a), lon=float(wrap_lon_deg(b)))
            for i, (a, b) in enumerate(zip(la, lo))]


def inside(box, lat, lon):
    lon = (np.asarray(lon) + 180.0) % 360.0 - 180.0
    in_lon = ((box.lon_min <= lon) & (lon <= box.lon_max)) if box.lon_min <= box.lon_max \
        else ((lon >= box.lon_min) | (lon <= box.lon_max))
    return (box.lat_min <= lat) & (lat <= box.lat_max) & in_lon


def corridor_samples(track, every=10):
    """Points at right angles to the track out to D_KM, plus the end caps."""
    lats, lons = [], []
    tr = track[::every]
    if (len(track) - 1) % every:
        tr = tr + [track[-1]]
    for i, p in enumerate(tr):
        q = tr[i + 1] if i + 1 < len(tr) else tr[i - 1]
        a = _azimuth(p.lat, p.lon, q.lat, q.lon)
        for side in (90.0, -90.0):
            d = np.arange(0.0, D_KM + 0.01, 20.0)
            la, lo = _dest(np.full(d.size, p.lat), np.full(d.size, p.lon), np.full(d.size, a + side), d)
            lats.append(la); lons.append(lo)
    for e in (track[0], track[-1]):
        az = np.repeat(np.arange(0, 360, 10.0), 10)
        d = np.tile(np.arange(20.0, D_KM + 0.01, 20.0), 36)
        la, lo = _dest(np.full(az.size, e.lat), np.full(az.size, e.lon), az, d)
        lats.append(la); lons.append(lo)
    return np.concatenate(lats), np.concatenate(lons)


def distance_to_track_km(track, lat, lon):
    """Great-circle distance from each point to the nearest track point, and that point's index."""
    tl, tn = np.radians([p.lat for p in track]), np.radians([p.lon for p in track])
    la, lo = np.radians(np.asarray(lat))[:, None], np.radians(np.asarray(lon))[:, None]
    h = np.sin((tl - la) / 2) ** 2 + np.cos(la) * np.cos(tl) * np.sin((tn - lo) / 2) ** 2
    i = np.argmin(h, axis=1)
    return 2 * R * np.arcsin(np.sqrt(h[np.arange(len(i)), i])), i


def uncovered(windows, lat, lon):
    hit = np.zeros(len(lat), dtype=bool)
    for w in windows:
        hit |= inside(w.box, lat, lon)
    return int((~hit).sum())


TRACKS = {
    "north-south": lambda: synth(0, -120, 0),
    "east-west": lambda: synth(40, -100, 90),
    "diagonal 45": lambda: synth(10, 20, 45),
    "diagonal 135": lambda: synth(30, -100, 135),
    "antimeridian": lambda: synth(-20, 170, 60),
    "near 80N": lambda: synth(70, 0, 20, 3000),
    "over the pole": lambda: synth(70, 30, 0, 4500),
}


@pytest.mark.parametrize("overlap_km", [0.0, 50.0])
@pytest.mark.parametrize("name", list(TRACKS))
def test_every_corridor_point_is_inside_a_box(name, overlap_km):
    track = TRACKS[name]()
    windows = track_to_box_windows(track, overlap_km=overlap_km, corridor_km=D_KM, skip_ocean=False)
    lat, lon = corridor_samples(track)
    assert uncovered(windows, lat, lon) == 0


@pytest.mark.parametrize("name", ["north-south", "diagonal 45", "antimeridian", "near 80N"])
def test_dense_points_at_every_join_are_covered(name):
    """Random points around each join between consecutive boxes, kept if within D_KM of the track."""
    track = TRACKS[name]()
    windows = track_to_box_windows(track, overlap_km=0.0, corridor_km=D_KM, skip_ocean=False)
    rng = np.random.default_rng(0)
    tested = 0
    for w in windows[1:]:
        j = track[w.first_track_index]
        az = rng.uniform(0, 360, 1500)
        d = 230 * np.sqrt(rng.uniform(0, 1, 1500))
        lat, lon = _dest(np.full(1500, j.lat), np.full(1500, j.lon), az, d)
        dist, _ = distance_to_track_km(track, lat, lon)
        keep = dist <= D_KM
        tested += int(keep.sum())
        assert uncovered(windows, lat[keep], lon[keep]) == 0
    assert tested > 1000


def test_points_beyond_the_track_ends_are_in_the_first_and_last_box():
    track = synth(10, 20, 45)
    windows = track_to_box_windows(track, overlap_km=0.0, corridor_km=D_KM, skip_ocean=False)
    for end, w in ((track[0], windows[0]), (track[-1], windows[-1])):
        a_out = _azimuth(track[1].lat, track[1].lon, end.lat, end.lon) if end is track[0] \
            else _azimuth(track[-2].lat, track[-2].lon, end.lat, end.lon)
        lat, lon = _dest(np.full(3, end.lat), np.full(3, end.lon), np.full(3, a_out), np.array([50.0, 150.0, 199.0]))
        assert inside(w.box, lat, lon).all()


@pytest.mark.parametrize("step_s", [30, 60])
def test_coarse_track_near_80n_is_still_covered(step_s):
    full = synth(70, 0, 20, 3000)
    track = full[::step_s] + ([full[-1]] if (len(full) - 1) % step_s else [])
    windows = track_to_box_windows(track, overlap_km=0.0, corridor_km=D_KM, skip_ocean=False)
    lat, lon = corridor_samples(full)
    assert uncovered(windows, lat, lon) == 0


def test_box_near_a_pole_spans_all_longitudes():
    track = synth(70, 30, 0, 4500)
    windows = track_to_box_windows(track, overlap_km=0.0, corridor_km=D_KM, skip_ocean=False)
    polar = [w for w in windows
             if any(90.0 - abs(p.lat) <= kilometers2degrees(D_KM)
                    for p in track[w.first_track_index:w.last_track_index + 1])]
    assert polar
    for w in polar:
        assert (w.box.lon_min, w.box.lon_max) == (-180.0, 180.0)
        assert w.box.lat_max == 90.0


def test_due_east_box_matches_latitude_padding():
    """Along the equator heading east, the corridor reaches only north and south."""
    track = synth(0, 10, 90, 1500)
    windows = track_to_box_windows(track, overlap_km=0.0, corridor_km=D_KM, skip_ocean=False)
    pad = kilometers2degrees(D_KM)
    w = windows[1]                       # a middle box: no end caps
    pts = track[w.first_track_index:w.last_track_index + 1]
    assert w.box.lat_min == pytest.approx(-pad, abs=1e-3)
    assert w.box.lat_max == pytest.approx(pad, abs=1e-3)
    assert w.box.lon_min == pytest.approx(min(p.lon for p in pts), abs=1e-3)
    assert w.box.lon_max == pytest.approx(max(p.lon for p in pts), abs=1e-3)


def test_tilted_box_edges_pass_through_the_corridor():
    """Each edge of a middle box touches the corridor: no padding beyond it."""
    track = synth(10, 20, 45)
    windows = track_to_box_windows(track, overlap_km=0.0, corridor_km=D_KM, skip_ocean=False)
    w = windows[2]
    sub = track[w.first_track_index:w.last_track_index + 1]
    lat, lon = corridor_samples(sub, every=1)
    lat, lon = lat[: len(sub) * 2 * 11], lon[: len(sub) * 2 * 11]     # right-angle offsets only, no caps
    tol = 0.02
    assert abs(lat.max() - w.box.lat_max) < tol and abs(lat.min() - w.box.lat_min) < tol
    assert abs(lon.max() - w.box.lon_max) < tol and abs(lon.min() - w.box.lon_min) < tol


def test_ocean_skipping_decides_on_the_latitude_padded_rectangle():
    """skip_ocean keeps exactly the boxes whose latitude-padded rectangle holds land."""
    track = synth(20, -40, 80, 6000)          # Atlantic to Africa
    every = track_to_box_windows(track, overlap_km=0.0, corridor_km=D_KM, skip_ocean=False)
    kept = track_to_box_windows(track, overlap_km=0.0, corridor_km=D_KM, skip_ocean=True)
    pad = kilometers2degrees(D_KM)
    from dataclasses import replace
    from groundtrack.geodesy import lon_bounds_dateline_safe
    rects = []
    for w in every:
        pts = track[w.first_track_index:w.last_track_index + 1]
        lo_min, lo_max = lon_bounds_dateline_safe([p.lon for p in pts])
        rects.append(replace(w, box=replace(w.box, lat_min=min(p.lat for p in pts) - pad,
                                            lat_max=max(p.lat for p in pts) + pad, lon_min=lo_min, lon_max=lo_max)))
    expected = {w.box.box_id for w in filter_ocean_boxes(rects)}
    assert {w.box.box_id for w in kept} == expected
    assert 0 < len(kept) < len(every)
    # Kept boxes are the same corridor-sized boxes as without skipping, under the same IDs.
    by_id = {w.box.box_id: w.box for w in every}
    for w in kept:
        assert w.box == by_id[w.box.box_id]


@pytest.mark.parametrize("name", ["north-south", "east-west", "diagonal 45", "diagonal 135", "antimeridian"])
def test_window_covers_every_station_a_box_can_claim(name):
    track = TRACKS[name]()
    windows = track_to_box_windows(track, overlap_km=0.0, corridor_km=D_KM, skip_ocean=False)
    for w in windows:
        b = w.box
        lo_hi = b.lon_max if b.lon_max >= b.lon_min else b.lon_max + 360.0
        g_lat, g_lon = np.meshgrid(np.linspace(b.lat_min, b.lat_max, 25), np.linspace(b.lon_min, lo_hi, 25))
        lat, lon = g_lat.ravel(), g_lon.ravel()
        dist, idx = distance_to_track_km(track, lat, lon)
        keep = dist <= D_KM
        for d_km, i in zip(dist[keep], idx[keep]):
            tc = track[i].time
            travel = min(np.hypot(d_km, MAX_SOURCE_ALTITUDE_KM), MAX_SLANT_KM) / DEFAULT_CELERITY_KM_S
            assert w.t_download_start <= tc
            assert tc + timedelta(seconds=float(travel)) <= w.t_download_end


def test_corridor_box_bounds_single_point_stretch():
    track = synth(10, 20, 45, 100)
    lat_min, lat_max, lon_min, lon_max = corridor_box_bounds(track, 3, 3, D_KM)
    assert lat_min < track[3].lat < lat_max and lon_min < track[3].lon < lon_max


def test_default_boxes_share_only_the_joining_track_point():
    track = synth(10, 20, 45)
    windows = track_to_box_windows(track, corridor_km=D_KM, skip_ocean=False)
    assert len(windows) > 3
    for a, b in zip(windows, windows[1:]):
        assert b.first_track_index == a.last_track_index


def test_positive_overlap_still_shares_track():
    track = synth(10, 20, 45)
    windows = track_to_box_windows(track, overlap_km=50.0, corridor_km=D_KM, skip_ocean=False)
    for a, b in zip(windows, windows[1:]):
        shared_km = (a.last_track_index - b.first_track_index) * 7.4
        assert 40.0 <= shared_km <= 60.0


def test_run_pipeline_defaults_to_zero_overlap():
    import inspect
    from groundtrack.pipeline import run_pipeline
    assert inspect.signature(run_pipeline).parameters["overlap_km"].default == 0.0
    assert inspect.signature(track_to_box_windows).parameters["overlap_km"].default == 0.0


def _vertex_track(r_km, step_km, half_steps=200):
    """Great circle whose closest approach to the North Pole (r_km) falls halfway between two samples."""
    latv = 90.0 - np.degrees(r_km / R)
    s = (np.arange(-half_steps, half_steps + 1) + 0.5) * step_km
    la, lo = _dest(np.full(s.size, latv), np.full(s.size, 180.0), np.where(s >= 0, 90.0, 270.0), np.abs(s))
    return [TrackPoint(time=T0 + timedelta(seconds=i), lat=float(a), lon=float(wrap_lon_deg(b)))
            for i, (a, b) in enumerate(zip(la, lo))]


def test_pole_passed_between_samples_is_inside_a_box():
    # Every sample is just over D_KM from the pole, but the track between them is just under.
    track = _vertex_track(D_KM - 0.02, 7.4)
    assert min(90.0 - p.lat for p in track) > kilometers2degrees(D_KM)
    windows = track_to_box_windows(track, corridor_km=D_KM, skip_ocean=False)
    assert any(inside(w.box, 89.9999, 0.0) for w in windows)


@pytest.mark.parametrize("extra_km", [0.5, 5.0, 30.0])
def test_poleward_edge_reaches_the_corridor_near_a_pole(extra_km):
    # The furthest corridor point towards the pole is due north of the track's highest point.
    track = _vertex_track(D_KM + extra_km, 7.4)
    windows = track_to_box_windows(track, corridor_km=D_KM, skip_ocean=False)
    reach = 90.0 - np.degrees(extra_km / R)
    assert max(w.box.lat_max for w in windows) >= reach - 1e-6
