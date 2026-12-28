from __future__ import annotations

import warnings

import numpy as np
from datetime import timedelta
from obspy.geodetics import gps2dist_azimuth, kilometers2degrees
from global_land_mask import globe as _globe

from .types import GeoBox, BoxWindow
from .geodesy import wrap_lon_deg, lon_bounds_dateline_safe


# --------------------------------------------------------------------------- #
# Acoustic constants
#
# All three come from Neidhart et al. (2021), "Statistical analysis of
# fireballs: Seismic signature survey", PASA 38, e016,
# https://doi.org/10.1017/pasa.2021.11
#
# These are empirical survey results, not caller preferences, so they are
# module constants and are deliberately absent from every public signature.
# Exposing them would offer no way to raise them responsibly and one obvious
# motive to lower them (downloading less data), which reintroduces exactly the
# silent clipping this module now warns about.
# --------------------------------------------------------------------------- #

# Section 4: "Beyond 215 km we do not detect any unambiguous seismic signals
# [...] It is therefore reasonable to place a threshold at 215 km as an
# approximate limit for the seismic detection of fireballs."  This is a
# "direct air distance" (abstract), i.e. a true slant range, so it needs no
# height correction.
MAX_SLANT_KM = 215.0

# Upper bound on the altitude at which a shock can form at all: above roughly
# 100 km the mean free path is too large for continuum flow. Corroborated by
# the paper's observed mean bright-flight start height of 86 +/- 25 km.
# Used for the post-pad, which wants the WORST case (longest slant range).
MAX_SOURCE_ALTITUDE_KM = 100.0

# Mean end-of-bright-flight height, h_e = 46 +/- 18 km (Section 3). Used for
# the corridor bound, which asks whether a detection is possible AT ALL and so
# wants the LOWEST emission point (the most favourable geometry).
MIN_SOURCE_ALTITUDE_KM = 46.0


# --------------------------------------------------------------------------- #
# Tunable defaults
#
# Unlike the constants above these ARE caller-configurable; they are named here
# so the value lives in one place rather than being repeated across
# derive_post_pad_minutes(), track_to_box_windows() and run_pipeline(), where
# they would drift apart the first time one of them was edited.
# --------------------------------------------------------------------------- #

# Sits inside max_corridor_km() (210.0 km) with modest room. At this width the
# envelope cap binds, giving a 12.94 min post-pad.
DEFAULT_CORRIDOR_KM = 200.0

# Neidhart et al. (2021) give 300 +/- 60 m/s. The spread is wide -- it spans
# 10.95 to 15.93 min of pad at the default corridor -- so this is the single
# most load-bearing tunable here.
DEFAULT_CELERITY_KM_S = 0.30

# Absorbs SGP4 along-track timing error, which shifts t_exit itself.
DEFAULT_MARGIN_SECONDS = 60.0


def derive_post_pad_minutes(
    corridor_km,
    celerity_km_s=DEFAULT_CELERITY_KM_S,
    margin_seconds=DEFAULT_MARGIN_SECONDS,
):
    """
    Post-pad needed for a shock signal to reach the farthest station in the
    corridor, in minutes.

    The worst case within a corridor is a station at its outer edge receiving
    a shock generated at the highest altitude one can form at, giving a slant
    range of sqrt(corridor_km**2 + MAX_SOURCE_ALTITUDE_KM**2). That is then
    capped by MAX_SLANT_KM: no signal has ever been observed beyond it, so a
    geometry implying a longer range cannot produce a detectable arrival and
    waiting for one is waste.

    celerity_km_s is the effective propagation speed (path distance divided by
    travel time), not the local speed of sound -- refraction makes the real ray
    longer than the straight line being divided. Neidhart et al. give
    300 +/- 60 m/s; that spread is wide, spanning 10.95 to 15.93 minutes of pad
    at a 200 km corridor, so it is exposed as a parameter.

    margin_seconds is not part of the acoustic calculation. It covers error in
    *when* the object was where the propagator says it was. The pad is measured
    from t_exit, which comes from SGP4, and SGP4's dominant error on a decaying
    object is along-track: the real object can reach a given point noticeably
    earlier or later than predicted. If it ran late, every arrival runs late
    with it, and without this buffer the tail could fall past t_download_end.

    Measured along-track divergence on real re-entries is 100-200 s, larger
    than the 60 s default. That is deliberate rather than an oversight: the
    slant/celerity term above is sized to the full detectability envelope,
    which at the default corridor is already ~400 s beyond the largest arrival
    delay ever actually observed, so it carries the rest of the budget. If the
    corridor is narrowed that slack shrinks, and a larger margin becomes worth
    considering.

    Note there is no entry-velocity term. The first-arrival delay does carry a
    Mach-cone factor sqrt(1 - 1/M**2), but at orbital re-entry speeds it is
    worth well under a second. Neidhart et al. put it directly: "The Mach angle
    within the Mach cone is expected to be negligibly small, because the impact
    speed is much larger than the speed of sound in the air."
    """
    # Guard the inputs rather than returning a nonsense window. A zero celerity
    # divides by zero, and a negative one silently produces a NEGATIVE pad,
    # which would put t_download_end BEFORE t_exit and truncate the window --
    # an inverted window looks like a normal short download, so this has to
    # fail loudly rather than propagate.
    if celerity_km_s <= 0:
        raise ValueError(
            f"celerity_km_s must be positive, got {celerity_km_s!r}"
        )
    if corridor_km < 0:
        raise ValueError(f"corridor_km must not be negative, got {corridor_km!r}")
    if margin_seconds < 0:
        raise ValueError(
            f"margin_seconds must not be negative, got {margin_seconds!r}"
        )

    slant_km = min(
        float(np.hypot(corridor_km, MAX_SOURCE_ALTITUDE_KM)),
        MAX_SLANT_KM,
    )
    return (slant_km / celerity_km_s + margin_seconds) / 60.0


def max_corridor_km():
    """
    Largest cross-track corridor the detectability envelope can justify.

    The object is always at altitude, so a station's ground offset is strictly
    less than its slant range. A station is reachable if *any* emission point
    along the trajectory falls inside the envelope, and the lowest emission
    point is the most favourable, so this uses MIN_SOURCE_ALTITUDE_KM rather
    than MAX_SOURCE_ALTITUDE_KM. Using the 100 km continuum ceiling here would
    give 190.3 km and flag a 200 km corridor spuriously.
    """
    return float(np.sqrt(MAX_SLANT_KM ** 2 - MIN_SOURCE_ALTITUDE_KM ** 2))


def filter_ocean_boxes(windows, grid_n=5):
    """
    Remove BoxWindows whose entire footprint is over open ocean.

    Samples a grid_n x grid_n grid of lat/lon points across each box and
    drops any box where every point is ocean. Boxes that contain at least
    one land point are kept.

    track_to_box_windows(skip_ocean=True) applies this to each box's stretch
    of track padded by corridor_km in latitude only, before the box is sized
    to the corridor, so the same boxes are skipped as before 0.8.0. Applied to
    the corridor-sized boxes it returns, it judges the larger footprint and
    can keep a few more.

    Antimeridian-crossing boxes (lon_min > lon_max) are handled by splitting
    the longitude sample into two half-ranges either side of 180°, rather
    than using a single linspace which would sweep the globe in the wrong
    direction.
    """
    kept = []
    for w in windows:
        lats = np.linspace(w.box.lat_min, w.box.lat_max, grid_n)

        if w.box.lon_min <= w.box.lon_max:
            lons = np.linspace(w.box.lon_min, w.box.lon_max, grid_n)
        else:
            lons = np.concatenate([
                np.linspace(w.box.lon_min, 180.0, grid_n // 2 + 1),
                np.linspace(-180.0, w.box.lon_max, grid_n // 2 + 1),
            ])

        lat_grid, lon_grid = np.meshgrid(lats, lons)
        if _globe.is_land(lat_grid.ravel(), lon_grid.ravel()).any():
            kept.append(w)

    return kept


def pad_window(t_enter, t_exit, pre_pad_minutes, post_pad_minutes):
    """
    Expand a satellite pass time window by fixed amounts before and after.

    pre_pad_minutes=2 gives a small buffer before the satellite enters the box.

    post_pad_minutes gives a longer tail after exit, because a shock signal has
    to propagate down to the station at roughly 0.3 km/s long after the object
    itself has gone. Callers normally let track_to_box_windows derive it from
    the corridor via derive_post_pad_minutes() rather than passing a fixed
    value; see that function for the physics and the citation.
    """
    return (
        t_enter - timedelta(minutes=pre_pad_minutes),
        t_exit + timedelta(minutes=post_pad_minutes)
    )


# --------------------------------------------------------------------------- #
# Corridor-sized boxes
#
# The station filter keeps every station within corridor_km of the track
# (great-circle distance to its nearest point, including beyond the track's
# first and last points), so a box must hold that whole corridor or the
# stations it misses are never queried. Padding a chunk's lat/lon extent by
# corridor_km in latitude only does that solely for a track heading due east
# or west; for any other heading the corridor's corners stick out of the box.
# --------------------------------------------------------------------------- #

_EARTH_RADIUS_KM = 6371.0

# Chunk points further apart than this are interpolated before a box is sized.
# Coverage is guaranteed at the points, so a coarse track (tens of km between
# points) could leave slivers between them at high latitude. The pipeline's
# 1 s track is about 7.4 km apart and never needs it.
_MAX_SIZING_STEP_KM = 10.0

# Added to every edge of a corridor-sized box (about 11 m), so a station at
# exactly corridor_km is not lost to floating-point rounding between the box
# bounds and the station filter's own distance calculation.
_EDGE_MARGIN_DEG = 1e-4

# Near a pole the track's heading turns quickly, so the track's highest point
# (and its closest approach to the pole) can fall between sampled points far
# enough to matter. A stretch with a point within corridor_km plus this of a
# pole is sized from a track interpolated to _POLAR_STEP_KM.
_POLAR_ZONE_KM = 300.0
_POLAR_STEP_KM = 0.5


def _destination(lat_deg, lon_deg, azimuth_deg, dist_km):
    """Great-circle destination point; the longitude is not wrapped."""
    lat = np.radians(lat_deg)
    lon = np.radians(lon_deg)
    az = np.radians(azimuth_deg)
    d = dist_km / _EARTH_RADIUS_KM
    lat2 = np.arcsin(np.sin(lat) * np.cos(d) + np.cos(lat) * np.sin(d) * np.cos(az))
    lon2 = lon + np.arctan2(np.sin(az) * np.sin(d) * np.cos(lat),
                            np.cos(d) - np.sin(lat) * np.sin(lat2))
    return np.degrees(lat2), np.degrees(lon2)


def _azimuth(lat1_deg, lon1_deg, lat2_deg, lon2_deg):
    """Initial great-circle bearing from point 1 to point 2, in degrees."""
    lat1, lat2 = np.radians(lat1_deg), np.radians(lat2_deg)
    dlon = np.radians(np.asarray(lon2_deg) - np.asarray(lon1_deg))
    return np.degrees(np.arctan2(
        np.sin(dlon) * np.cos(lat2),
        np.cos(lat1) * np.sin(lat2) - np.sin(lat1) * np.cos(lat2) * np.cos(dlon),
    ))


def _unit_vectors(lat_deg, lon_deg):
    lat, lon = np.radians(lat_deg), np.radians(lon_deg)
    return np.stack([np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)], axis=-1)


def _densify(lats, lons, max_step_km):
    """Insert great-circle points so consecutive points are at most max_step_km apart."""
    v = _unit_vectors(lats, lons)
    out_lat, out_lon = [float(lats[0])], [float(lons[0])]
    for i in range(len(lats) - 1):
        a, b = v[i], v[i + 1]
        omega = float(np.arccos(np.clip(np.dot(a, b), -1.0, 1.0)))
        n = int(np.ceil(omega * _EARTH_RADIUS_KM / max_step_km))
        for k in range(1, n):
            f = k / n
            p = (np.sin((1 - f) * omega) * a + np.sin(f * omega) * b) / np.sin(omega)
            out_lat.append(float(np.degrees(np.arcsin(np.clip(p[2], -1.0, 1.0)))))
            out_lon.append(float(np.degrees(np.arctan2(p[1], p[0]))))
        out_lat.append(float(lats[i + 1]))
        out_lon.append(float(lons[i + 1]))
    return np.array(out_lat), np.array(out_lon)


def corridor_box_bounds(track, first_index, last_index, corridor_km):
    """
    Smallest lat/lon rectangle holding the corridor of one stretch of track.

    Returns (lat_min, lat_max, lon_min, lon_max); lon_min > lon_max means the
    box crosses the antimeridian, as elsewhere in this module.

    The rectangle holds every point within corridor_km of track[first_index]
    to track[last_index], measured at right angles to the track, so each edge
    passes through the corridor's furthest point in that direction. Three
    additions keep that exact:

    - Latitude peak: the right-angle offset from a point can reach its highest
      (or lowest) latitude partway along it, which then sets the edge.
    - End caps: the stretch holding the track's first (last) point also holds
      the circle of radius corridor_km around that point, because the station
      filter keeps stations beyond the track's ends as well.
    - Poles: a stretch with a point within corridor_km of a pole gets a box
      reaching that pole across all longitudes.
    """
    pts = track[first_index:last_index + 1]
    lats = np.array([p.lat for p in pts], dtype=float)
    lons = np.array([wrap_lon_deg(p.lon) for p in pts], dtype=float)
    d = corridor_km / _EARTH_RADIUS_KM
    d_deg = float(np.degrees(d))

    if len(lats) == 1:
        # A one-point stretch still needs a heading: borrow a neighbour.
        j = last_index + 1 if last_index + 1 < len(track) else first_index - 1
        nb_lat, nb_lon = track[j].lat, wrap_lon_deg(track[j].lon)
        if j > last_index:
            lats, lons = np.r_[lats, nb_lat], np.r_[lons, nb_lon]
        else:
            lats, lons = np.r_[nb_lat, lats], np.r_[nb_lon, lons]

    seg = np.arccos(np.clip(np.sum(
        _unit_vectors(lats[:-1], lons[:-1]) * _unit_vectors(lats[1:], lons[1:]), axis=-1), -1.0, 1.0))
    polar = bool(np.any(np.radians(90.0 - np.abs(lats)) * _EARTH_RADIUS_KM <= corridor_km + _POLAR_ZONE_KM))
    step = _POLAR_STEP_KM if polar else _MAX_SIZING_STEP_KM
    if float(seg.max()) * _EARTH_RADIUS_KM > step:
        lats, lons = _densify(lats, lons, step)

    # Between two samples the track can pass closer to a pole than either
    # sample, by at most (step/2)^2 / (2 * radius of the turn); allowing the
    # half step itself is a safe over-estimate. A box that reaches the pole a
    # few hundred metres early only spans longitudes it did not need to.
    tol = (step / 2.0) / _EARTH_RADIUS_KM if polar else 0.0
    near_pole = np.radians(90.0 - np.abs(lats)) <= d + tol
    if near_pole.any():
        # Every longitude meets at the pole, so the box spans them all.
        north = bool(np.any(near_pole & (lats > 0)))
        south = bool(np.any(near_pole & (lats < 0)))
        lat_min = -90.0 if south else float(max(-90.0, lats.min() - d_deg - _EDGE_MARGIN_DEG))
        lat_max = 90.0 if north else float(min(90.0, lats.max() + d_deg + _EDGE_MARGIN_DEG))
        return lat_min, lat_max, -180.0, 180.0

    # Heading at each point: towards the next point; the last point looks back
    # at the previous one (reversed heading, same right angles).
    az = np.empty_like(lats)
    az[:-1] = _azimuth(lats[:-1], lons[:-1], lats[1:], lons[1:])
    az[-1] = _azimuth(lats[-1], lons[-1], lats[-2], lons[-2])

    all_lats, all_lons = [lats], [lons]
    if polar:
        # Near a pole the corridor's furthest point towards it is due
        # poleward of the track's highest (lowest) point, which right-angle
        # offsets from nearby samples can miss by kilometres; that point is
        # within corridor_km of the track, so the box holds it.
        all_lats.append(np.array([lats.max() + d_deg, lats.min() - d_deg]))
    for side in (90.0, -90.0):
        a = az + side
        la2, lo2 = _destination(lats, lons, a, corridor_km)
        all_lats.append(la2)
        all_lons.append(lo2)
        # sin(lat(s)) = sin(lat0) cos(s) + cos(lat0) sin(s) cos(a) peaks at
        # s* = atan2(cos(a) cos(lat0), sin(lat0)); inside (0, d) it sets an edge.
        p0, a0 = np.radians(lats), np.radians(a)
        s_star = np.arctan2(np.cos(a0) * np.cos(p0), np.sin(p0))
        s_star = np.where(s_star < 0, s_star + np.pi, s_star)
        inner = (s_star > 0) & (s_star < d)
        if inner.any():
            all_lats.append(np.degrees(np.arcsin(
                np.sin(p0[inner]) * np.cos(s_star[inner])
                + np.cos(p0[inner]) * np.sin(s_star[inner]) * np.cos(a0[inner]))))

    ends = ([track[0]] if first_index == 0 else []) + ([track[-1]] if last_index == len(track) - 1 else [])
    for e in ends:
        # Exact east-west reach of a circle of angular radius d (the point is
        # not near a pole here, so sin(d) / cos(lat) < 1).
        half = float(np.degrees(np.arcsin(np.sin(d) / np.cos(np.radians(e.lat)))))
        all_lats.append(np.array([e.lat - d_deg, e.lat + d_deg]))
        all_lons.append(np.array([wrap_lon_deg(e.lon) - half, wrap_lon_deg(e.lon) + half]))

    L = np.concatenate(all_lats)
    lon_min, lon_max = lon_bounds_dateline_safe(np.concatenate(all_lons))
    m = _EDGE_MARGIN_DEG
    return (float(max(-90.0, L.min() - m)), float(min(90.0, L.max() + m)),
            float(wrap_lon_deg(lon_min - m)), float(wrap_lon_deg(lon_max + m)))


def track_to_box_windows(
    track,
    chunk_km=300.0,
    overlap_km=0.0,
    corridor_km=DEFAULT_CORRIDOR_KM,
    pre_pad_minutes=2,
    post_pad_minutes=None,
    skip_ocean=True,
    celerity_km_s=DEFAULT_CELERITY_KM_S,
    margin_seconds=DEFAULT_MARGIN_SECONDS,
):
    """
    Build along-track chunks of approximately chunk_km, with overlap_km of
    track shared between neighboring chunks.

    Each chunk becomes one candidate download box:
      - the box is the smallest lat/lon rectangle holding every point within
        corridor_km of the chunk (see corridor_box_bounds); the first and last
        boxes also hold the corridor beyond the track's ends
      - time window comes from first/last point in chunk plus time padding

    With skip_ocean, open-ocean boxes are dropped first, judged on the chunk's
    lat/lon extent padded by corridor_km in latitude only (the box shape
    before corridor sizing), so the same boxes are skipped as in releases
    that used that shape.

    post_pad_minutes defaults to None, meaning derive it from corridor_km,
    celerity_km_s and margin_seconds via derive_post_pad_minutes(). Passing an
    explicit value overrides the derivation exactly; a value shorter than the
    corridor requires warns, because an arrival landing after t_download_end is
    simply absent from the data with nothing to mark it as clipped.
    """
    if len(track) < 2:
        return []

    if overlap_km >= chunk_km:
        raise ValueError("overlap_km must be smaller than chunk_km")

    derived_post_pad = derive_post_pad_minutes(
        corridor_km=corridor_km,
        celerity_km_s=celerity_km_s,
        margin_seconds=margin_seconds,
    )

    if post_pad_minutes is None:
        post_pad_minutes = derived_post_pad
    elif post_pad_minutes < derived_post_pad:
        warnings.warn(
            f"post_pad_minutes={post_pad_minutes:.2f} is shorter than the "
            f"{derived_post_pad:.2f} min that corridor_km={corridor_km:g} and "
            f"celerity_km_s={celerity_km_s:g} imply. Arrivals from the far "
            f"edge of the corridor may fall outside the download window, and a "
            f"clipped arrival is indistinguishable from no detection.",
            UserWarning,
            stacklevel=2,
        )

    corridor_bound = max_corridor_km()
    if corridor_km > corridor_bound:
        warnings.warn(
            f"corridor_km={corridor_km:g} exceeds {corridor_bound:.1f} km, the "
            f"largest ground offset consistent with the {MAX_SLANT_KM:g} km "
            f"detectability envelope. Stations beyond it are being queried at "
            f"distances where no signal has been observed.",
            UserWarning,
            stacklevel=2,
        )

    windows = []
    corridor_deg_lat = kilometers2degrees(corridor_km)

    n = len(track)
    start_idx = 0
    box_counter = 0

    while start_idx < n:
        dist_km = 0.0
        end_idx = start_idx

        while end_idx + 1 < n and dist_km < chunk_km:
            p1 = track[end_idx]
            p2 = track[end_idx + 1]
            d_m, _, _ = gps2dist_azimuth(
                p1.lat, wrap_lon_deg(p1.lon),
                p2.lat, wrap_lon_deg(p2.lon)
            )
            dist_km += d_m / 1000.0
            end_idx += 1

        chunk = track[start_idx:end_idx + 1]

        lats = np.array([p.lat for p in chunk], dtype=float)
        lons = np.array([p.lon for p in chunk], dtype=float)

        lat_min = float(max(-90.0, lats.min() - corridor_deg_lat))
        lat_max = float(min(90.0, lats.max() + corridor_deg_lat))

        lon_min, lon_max = lon_bounds_dateline_safe(lons)

        t_enter = chunk[0].time
        t_exit = chunk[-1].time
        t_download_start, t_download_end = pad_window(
            t_enter,
            t_exit,
            pre_pad_minutes,
            post_pad_minutes
        )

        box = GeoBox(
            lat_min=lat_min,
            lat_max=lat_max,
            lon_min=lon_min,
            lon_max=lon_max,
            box_index=box_counter,
        )

        windows.append(BoxWindow(
            box=box,
            t_enter=t_enter,
            t_exit=t_exit,
            t_download_start=t_download_start,
            t_download_end=t_download_end,
            first_track_index=start_idx,
            last_track_index=end_idx,
            n_points=(end_idx - start_idx + 1),
        ))

        box_counter += 1

        if end_idx == n - 1:
            break

        target_advance_km = chunk_km - overlap_km
        advanced_km = 0.0
        next_start_idx = start_idx

        while next_start_idx + 1 < n and advanced_km < target_advance_km:
            p1 = track[next_start_idx]
            p2 = track[next_start_idx + 1]
            d_m, _, _ = gps2dist_azimuth(
                p1.lat, wrap_lon_deg(p1.lon),
                p2.lat, wrap_lon_deg(p2.lon)
            )
            advanced_km += d_m / 1000.0
            next_start_idx += 1

        if next_start_idx <= start_idx:
            next_start_idx = start_idx + 1

        start_idx = next_start_idx

    if skip_ocean:
        windows = filter_ocean_boxes(windows)

    # Resize each surviving box to hold its chunk's whole corridor.
    for w in windows:
        lat_min, lat_max, lon_min, lon_max = corridor_box_bounds(
            track, w.first_track_index, w.last_track_index, corridor_km
        )
        w.box = GeoBox(lat_min=lat_min, lat_max=lat_max, lon_min=lon_min,
                       lon_max=lon_max, box_index=w.box.box_index)

    return windows


def box_windows_to_download_requests(box_windows):
    """
    Convert BoxWindow objects into the simple request dictionaries that the
    downloader expects.

    Why:
    In the notebook we were doing this conversion manually. For Demo 2 and
    for the library in general, this is one of the main pieces of glue between
    the tiling stage and the download stage.
    """
    requests = []

    for bw in box_windows:
        requests.append(
            {
                "box_id": bw.box.box_id,
                "lat_min": bw.box.lat_min,
                "lat_max": bw.box.lat_max,
                "lon_min": bw.box.lon_min,
                "lon_max": bw.box.lon_max,
                "t_start_utc": bw.t_download_start,
                "t_end_utc": bw.t_download_end,
            }
        )

    return requests