from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from .providers import AUTO
from .download import DEFAULT_LOCATION_PRIORITIES
from .tiling import (
    DEFAULT_CORRIDOR_KM,
    DEFAULT_CELERITY_KM_S,
    DEFAULT_MARGIN_SECONDS,
)
from .processing import (
    DEFAULT_PRE_FILT_LOW,
    DEFAULT_WATER_LEVEL,
    DEFAULT_OUTPUT,
    DEFAULT_TAPER_PCT,
    DEFAULT_FREQMIN,
    DEFAULT_FREQMAX,
    DEFAULT_CORNERS,
    DEFAULT_ZEROPHASE,
)


def _parse_utc(t: str | datetime) -> datetime:
    """
    Accept either an ISO-format string or a datetime object and return
    a timezone-aware UTC datetime.

    Why this exists:
    ----------------
    The high-level run_pipeline() entry point accepts strings so users
    never have to import datetime themselves. Power users who already
    have datetime objects can pass those through unchanged.
    """
    if isinstance(t, str):
        # A string with no offset is UTC, as a naive datetime is below.
        t = datetime.fromisoformat(t.replace("Z", "+00:00"))
    if t.tzinfo is None:
        return t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc)


def run_pipeline(
    norad_id: int,
    start: str | datetime,
    end: str | datetime,
    cache_dir: str | Path,
    output_dir: str | Path,
    event_name: str,
    # --- Propagation ---
    lookback_days: int = 7,
    step_seconds: int = 1,
    # --- Tiling ---
    chunk_km: float = 300.0,
    overlap_km: float = 50.0,
    corridor_km: float = DEFAULT_CORRIDOR_KM,
    pre_pad_minutes: float = 2.0,
    post_pad_minutes: float | None = None,
    celerity_km_s: float = DEFAULT_CELERITY_KM_S,
    margin_seconds: float = DEFAULT_MARGIN_SECONDS,
    # --- Download ---
    # "auto" picks providers per box from where each one actually holds
    # stations, so a re-entry outside the US no longer queries three US
    # archives and finds nothing. Pass an explicit sequence to override.
    providers: Sequence[str] | str | None = AUTO,
    extra_providers: Sequence[str] = (),
    channel_priorities: Sequence[str] = ("HHZ", "BHZ"),
    location_priorities: Sequence[str] = DEFAULT_LOCATION_PRIORITIES,
    overwrite_existing: bool = False,
    max_workers: int = 3,
    threads_per_client: int = 3,
    # --- Processing ---
    apply_processing: bool = False,
    demean: bool = True,
    detrend_linear: bool = True,
    taper_pct: float = DEFAULT_TAPER_PCT,
    output: str = DEFAULT_OUTPUT,
    pre_filt_low: tuple[float, float] | None = DEFAULT_PRE_FILT_LOW,
    water_level: float = DEFAULT_WATER_LEVEL,
    apply_bandpass: bool = True,
    freqmin: float = DEFAULT_FREQMIN,
    freqmax: float = DEFAULT_FREQMAX,
    corners: int = DEFAULT_CORNERS,
    zerophase: bool = DEFAULT_ZEROPHASE,
    # --- Misc ---
    username: str | None = None,
    password: str | None = None,
    verbose: bool = True,
    # --- TLE (appended so positional calls keep working) ---
    tle_selection: str = "before",
    tle: tuple[str, str] | list[str] | str | os.PathLike | None = None,
    save_tle: bool = True,
    # --- Tiling (appended so positional calls keep working) ---
    skip_ocean: bool = True,
) -> dict:
    """
    Full end-to-end pipeline: NORAD ID -> waveforms on disk.

    This is the primary entry point for the library. It chains together
    track propagation, spatial tiling, station discovery, and waveform
    download into a single call. All parameters have sensible defaults
    so the minimal call requires only the six required arguments.

    For users who need finer control over any individual stage, the
    underlying functions (build_track_from_norad, track_to_box_windows,
    download_boxes, process_boxes) are all importable directly.

    Why this exists:
    ----------------
    Without this function, a user has to understand four separate modules
    and chain them together correctly before getting any output. This
    function makes the common case simple while keeping the full API
    accessible for power users.

    Args:
        norad_id:       NORAD catalog ID of the object.
        start:          Analysis window start — ISO string or datetime.
                        e.g. "2024-04-02T08:40:00Z"
        end:            Analysis window end — ISO string or datetime.
        cache_dir:      Directory for caching TLE files. Will be created
                        if it does not exist. Reuse the same folder for
                        every run: it records which objects have used their
                        one Space-Track history request (see the "Space-Track
                        usage and limits" docs page).
        tle_selection:  "before" (default) uses the newest cached TLE at or
                        before ``start``; "nearest" uses the cached TLE whose
                        epoch is closest to ``start``, even if after it.
        tle:            Supply the TLE yourself: (line1, line2) or a path to a
                        file holding one TLE for the object. Used as given (a
                        saved copy of the same TLE is reused); the
                        cache is not searched for a TLE, Space-Track is not
                        contacted, and tle_selection and lookback_days are
                        ignored (an unknown tle_selection is still rejected). Saved to the cache unless save_tle=False; once
                        saved, groundtrack will not request this object from
                        Space-Track (delete <cache_dir>/tle/norad{N}_user_*.tle
                        to undo).
        save_tle:       False to use ``tle`` without writing anything to the
                        cache, for systems that keep their own TLE store.
        skip_ocean:     True (default) drops boxes whose whole footprint is
                        over open ocean before any station query, since they
                        cannot hold land stations. False keeps every box.
        output_dir:     Base directory for all output. A subdirectory
                        named event_name will be created here.
        event_name:     Name for this run, used as the output folder name.
                        e.g. "shenzhou15_reentry". Rerunning into it resumes:
                        boxes already downloaded are skipped. A folder whose
                        track_metadata.json names a different TLE, window or
                        step_seconds raises ValueError; changing the tiling or
                        providers also needs a new event_name.
        providers:      Which FDSN archives to query. "auto" (the default, and
                        what None means) picks them per box from a built-in map
                        of where each archive holds stations, so a corridor
                        anywhere in the world reaches the relevant ones without
                        being named. An explicit sequence replaces that and is
                        used in the order given.
        extra_providers: Queried for every box on top of whatever `providers`
                        resolves to, never region-filtered, and ranked last.
                        Use for citizen-science networks, e.g.
                        extra_providers=("RASPISHAKE",) — note that also needs
                        channel_priorities widened to include "EHZ" and "SHZ",
                        since Raspberry Shakes never carry "HHZ" or "BHZ".
                        Raspberry Shake is discovery only: its server answers
                        MassDownloader's bulk requests for archived data with
                        "no data", so those stations land in
                        claimed_not_downloaded rather than on disk.

    Returns:
        dict with keys:
            "track"     — result dict from build_track_from_norad
            "boxes"     — list of BoxWindow objects
            "manifest"  — download manifest dict from download_boxes
    """
    # Lazy imports to keep top-level import fast
    from .track import build_track_from_norad
    from .tiling import track_to_box_windows, box_windows_to_download_requests
    from .download import download_boxes

    start_utc = _parse_utc(start)
    end_utc = _parse_utc(end)

    # --- Stage 1: propagate orbit ---
    if verbose:
        print(f"Building track for NORAD {norad_id} ...")

    track_result = build_track_from_norad(
        norad_id=norad_id,
        analysis_start_utc=start_utc,
        analysis_end_utc=end_utc,
        base_cache_dir=cache_dir,
        lookback_days=lookback_days,
        step_seconds=step_seconds,
        username=username,
        password=password,
        tle_selection=tle_selection,
        tle=tle,
        save_tle=save_tle,
        # Written before downloading, so even a run that fails later records
        # which TLE it used.
        save_metadata_dir=Path(output_dir) / event_name,
    )

    track_points = track_result["track_points"]

    age = track_result.get("tle_age_hours")
    if verbose and age is not None:
        side = "before" if age >= 0 else "after"
        print(f"Using TLE with epoch {track_result.get('tle_epoch_utc')}, "
              f"{abs(age):.1f} h {side} the start (origin: {track_result.get('tle_origin')})")

    if verbose:
        print(f"Track built: {len(track_points)} points")

    # --- Stage 2: tile the track ---
    box_windows = track_to_box_windows(
        track_points,
        chunk_km=chunk_km,
        overlap_km=overlap_km,
        corridor_km=corridor_km,
        pre_pad_minutes=pre_pad_minutes,
        post_pad_minutes=post_pad_minutes,
        celerity_km_s=celerity_km_s,
        margin_seconds=margin_seconds,
        skip_ocean=skip_ocean,
    )

    if verbose:
        print(f"Tiling complete: {len(box_windows)} boxes")

    # --- Stage 3: convert to download requests ---
    requests = box_windows_to_download_requests(box_windows)

    # --- Stage 4: download ---
    manifest = download_boxes(
        download_requests=requests,
        track_points=track_points,
        output_base=output_dir,
        event_name=event_name,
        corridor_km=corridor_km,
        providers=providers,
        extra_providers=extra_providers,
        channel_priorities=channel_priorities,
        location_priorities=location_priorities,
        overwrite_existing=overwrite_existing,
        max_workers=max_workers,
        threads_per_client=threads_per_client,
        verbose=verbose,
        apply_processing=apply_processing,
        demean=demean,
        detrend_linear=detrend_linear,
        taper_pct=taper_pct,
        output=output,
        pre_filt_low=pre_filt_low,
        water_level=water_level,
        apply_bandpass=apply_bandpass,
        freqmin=freqmin,
        freqmax=freqmax,
        corners=corners,
        zerophase=zerophase,
    )

    return {
        "track": track_result,
        "boxes": box_windows,
        "manifest": manifest,
    }