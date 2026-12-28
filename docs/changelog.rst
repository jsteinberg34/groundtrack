Changelog
=========

0.8.0 (2026-12-27)
------------------

- **Boxes now hold the whole corridor, so stations off a tilted track are no longer missed.** Each box was the lat/lon extent of its stretch of track padded by ``corridor_km`` in latitude only, which holds the corridor only for a track heading due east or west. For any other heading, stations the 200 km corridor filter keeps were outside every box and never queried. Each box is now the smallest lat/lon rectangle holding every point within ``corridor_km`` of its stretch of track, measured at right angles to the track (new ``tiling.corridor_box_bounds``). The first and last boxes also hold the corridor beyond the track's ends, and a box within ``corridor_km`` of a pole spans every longitude. Stations found, with the same inventories: Clarity-1 (a north-south pass) 105 to 350, Starlink-2382 505 to 532, Shenzhou-15 over its last pre-decay TIP window 639 to 640.
- **Behaviour change:** the ``overlap_km`` default is now 0 km (was 50 km) in ``track_to_box_windows`` and ``run_pipeline``; with each box holding its whole corridor, consecutive boxes no longer need to share track. Shenzhou-15 over its last pre-decay TIP window now queries 43 boxes (was 50), 23 of which return waveforms (was 27), with the same 451 files. Passing ``overlap_km=50`` restores the old chunking, but boxes are corridor-sized either way, so box bounds, counts and identifiers differ from 0.7.0. Do not resume a 0.7.0 run folder with 0.8.0; use a new ``event_name``.
- Which boxes ``skip_ocean`` drops is unchanged: the decision is still made on the stretch of track padded in latitude only. ``filter_ocean_boxes`` called directly on the returned boxes judges their larger footprint and can keep a few more.
- **Long station lists no longer lose a box's data.** A box's claimed stations were sent as one ``station=`` list, and KNMI and ORFEUS reject lists longer than about 264 codes (HTTP 403, reported by ObsPy as "Authentication failed"); ``MassDownloader`` then skipped that provider for the whole box and the run still reported ``failed: 0``. The limit is the length of the request URL, not the number of codes, so a box whose availability request would be longer than ``MAX_REQUEST_URL_BYTES`` (2,000 bytes, the FDSN web service limit; KNMI and ORFEUS reject about 2.2 KB) is now downloaded in network-grouped parts that each fit; boxes that fit are requested exactly as before. Each box's manifest entry records ``request_parts`` and the manifest records ``max_request_url_bytes``.
- **An address that never answers costs 10 s, not 75 s.** Connecting to one address of a provider now gives up after ``CONNECT_TIMEOUT_S`` (10 s) and the provider's next address is tried; before, each request waited for the operating system's limit (75 s on macOS). On 2026-12-27 this stalled every slow benchmark run, through one of NRCAN's two addresses. Only connecting is limited: a connected server may still take ObsPy's 120 s to reply, so slow but working servers are not cut off. Within a run, the address that last answered is tried first, so a dead address costs 10 s once rather than on every new connection, and provider clients are now built in parallel.
- New function ``tiling.corridor_box_bounds`` and new constants ``download.MAX_REQUEST_URL_BYTES`` and ``download.CONNECT_TIMEOUT_S``. There are no signature changes besides the ``overlap_km`` default.

0.7.0 (2026-12-26)
------------------

- **Supply a TLE yourself with** ``tle=``. ``run_pipeline`` and ``build_track_from_norad`` accept ``tle=(line1, line2)`` or a path to a file holding one TLE for the object. It is checked (format, checksums, catalog number equal to ``norad_id``), then used as given: the cache is not searched for a TLE and Space-Track is never contacted, so no credentials are needed. This is now the preferred way to supply a TLE; files saved in the cache by hand keep working.
- By default a supplied TLE is saved as ``<cache_dir>/tle/norad{N}_user_{EPOCH}.tle``, so later runs for the object can use it, and groundtrack will then not request that object from Space-Track. It never touches the request record ``norad{N}.json``, so deleting that file fully undoes it. The same TLE from another Space-Track source (differing only in element-set number and checksum) reuses the saved file; a different TLE with the same epoch is refused with instructions. ``save_tle=False`` writes nothing, for systems that keep their own TLE store.
- **Every track reports the TLE it used.** The ``build_track_from_norad`` result gains ``tle_origin`` (``space-track``, ``user`` or ``manual``), ``tle_from_cache`` and ``tle_age_hours`` (analysis start minus TLE epoch; negative when the TLE is from after the start). ``run_pipeline`` now writes ``track_metadata.json`` into each run folder before downloading, with the TLE lines, epoch, age, origin, selection mode and groundtrack version, and prints the TLE's epoch, age and origin when verbose.
- **New** ``TLEAgeWarning`` when the TLE's epoch is more than 24 hours from the analysis start, before or after. Among 317 re-entries in 2025 the TLE picked was that far from the window start in 8 cases (2.5%). Separately, where the TLE issued before the one picked was more than 24 hours older (9 cases), using it instead moved the ground track by a median 165 km (see :doc:`spacetrack`). Like ``TLECacheNotice``, it now points at the caller's own code, also when called through ``run_pipeline``.
- **New opt-in** ``tle_selection="nearest"`` (``selection=`` on ``fetch_tle_best_before_cached``): use the cached TLE whose epoch is closest to the analysis start, even if after it. The default ``"before"`` is unchanged. It also gives a way past the "all cached TLEs are after the window start" error without another request.
- ``run_pipeline`` now accepts ``skip_ocean`` (default ``True``, unchanged behaviour), previously available only on ``track_to_box_windows``. Pass ``skip_ocean=False`` to keep boxes whose whole footprint is over open ocean.
- Error messages name ``tle=`` first when saying how to supply a TLE.
- ``build_track_from_norad`` now treats a naive analysis start and end as UTC throughout; its ``track_metadata.json`` previously treated them as local time. ``run_pipeline`` likewise now treats an ISO string with no offset (``"2024-04-02T08:40:00"``) as UTC; it was read as the machine's local time, so off UTC it selected a TLE and built a track for the wrong window.
- **A run folder's record can no longer name the wrong TLE.** When ``track_metadata.json`` already exists in the folder being written (``run_pipeline``'s ``<output_dir>/<event_name>/``, or ``save_metadata_dir``) and names a different TLE, analysis window or ``step_seconds``, or cannot be read, ``ValueError`` is raised before the record is written or anything is downloaded (details in :doc:`spacetrack`). Resumed boxes are skipped, so overwriting the record would have left it naming a TLE that did not produce the waveforms on disk. The same TLE and window still pass, so resuming works. The tiling and providers are not checked, so changing them still needs a new ``event_name``, as before.
- After a Space-Track request, groundtrack now logs out and closes the connection. It was left to be garbage-collected, and the resulting ``ResourceWarning`` printed the client, including the login identity, into notebooks and logs.
- A supplied TLE that matches one already saved now reports ``tle_from_cache=True``, since the saved copy's lines are the ones used. A ``tle=`` file holding a good copy of the TLE and a copy that differs only in a wrong checksum or element-set number now uses the good copy instead of failing on the other. A file still holding more than one TLE for the object says how many of them fail the checksum or format check.
- New parameters are appended to the existing signatures, so positional calls keep working. The Space-Track request itself, the cache layout and the one-request rule are unchanged.
- Corrected the documented ``corridor_km`` default (200 km) and ``post_pad_minutes`` default (derived from the corridor) on the concepts and pipeline pages.

0.6.2 (2026-12-05)
------------------

- **groundtrack no longer repeats Space-Track history requests.** Space-Track allows one ``gp_history`` request per object for the object's lifetime and can suspend accounts that exceed its limits. The TLE cache was keyed by the request (``norad{N}_t0{start}_lb{days}d.tle``), so a new window start or lookback for an object already fetched missed the cache and sent another request; real caches showed objects fetched up to four times, each returning a TLE already on disk. The cache is now looked up by object: every cached TLE for the object is considered, and the newest one whose epoch (read from the TLE itself) is at or before the analysis start is used. A file saved for exactly the same window start and lookback still wins, so rerunning an analysis returns exactly the TLE it returned before.
- Each request Space-Track answers is recorded in ``<cache_dir>/tle/norad{N}.json`` (query, UTC time, outcome, number of TLEs returned, file written, groundtrack version), whether the answer held a usable TLE or not. An object with cached TLEs or a record is never requested again. If no cached TLE fits the window, ``TLEUnavailableError`` (new, a subclass of ``RuntimeError``) is raised with the cached epochs and how to supply a TLE yourself: save its two lines as ``<cache_dir>/tle/norad{N}_manual.tle``.
- NORAD IDs are normalised before use, so ``56873``, ``56873.0`` (what pandas makes of an ID column with gaps), numpy integers and ``"56873"`` share one cache entry instead of each sending its own request. IDs that are not whole numbers from 1 to 339999 (the largest a TLE can carry) are rejected before any request.
- **Behaviour change:** when Space-Track answers with no usable TLE (none returned, or the newest one returned is invalid), or groundtrack cannot handle its answer, this is recorded (unless the cache folder itself cannot be written) and the object is not requested again; later runs raise ``TLEUnavailableError`` naming the earlier request. Failures before any answer (credentials, network, server errors) are not recorded, so a later run may retry.
- **Behaviour change:** cached TLEs are now validated (checksums and catalog number). A cache file with no readable TLE, which earlier versions silently replaced with a new request, now raises ``TLEUnavailableError`` naming the file, as do files with a wrong checksum or another object's TLE, which earlier versions used as they were.
- groundtrack logs in to Space-Track only when a request is actually needed, so runs served from the cache need no credentials.
- Cache files are written atomically, so an interrupted run never leaves a partial file. Run one groundtrack job at a time per machine: two runs on the same object at once could both request it, and two runs at once can also exceed a provider's concurrency limit, which is per run.
- When groundtrack creates a new TLE cache folder it emits ``TLECacheNotice`` (new, a ``UserWarning``): the folder is the only record of which objects have used their request, so the same ``cache_dir`` should be reused for every run and environment.
- Existing cache folders are read as they are, with no migration; nothing in them is renamed, rewritten or deleted. ``fetch_tle_best_before_cached`` keeps its signature and return value, and the returned path still holds exactly the returned TLE.
- New documentation page, :doc:`spacetrack`, with a README section: Space-Track's limits, exactly which requests groundtrack sends, what it cannot protect against, and how to supply TLEs yourself. Corrected the ``track`` API page, which described caching behaviour groundtrack did not have.

0.6.1 (2026-12-04)
------------------

- **Stations whose channels sit only at location code ``01`` are now downloaded.** ``location_priorities`` defaulted to ``("", "00", "10", "20")``, so ``MassDownloader`` never requested a station carrying ``HHZ``/``BHZ`` only at ``"01"``, which is common in regional networks (UU, SB, GS, NC among them). The station still counted as claimed, the run still reported ``failed: 0``, and it appeared only in ``claimed_not_downloaded``. The default is now ``("", "00", "10", "20", "01", "*")`` on both ``run_pipeline`` and ``download_boxes``. Patterns are matched with ``fnmatch`` and the first one that hits wins, so a station with several locations still yields one file and the conventional codes still take precedence; the trailing ``"*"`` covers any other code. On the Shenzhou-15 reference event over the last pre-decay TIP window this recovered 40 of 639 claimed stations (411 to 451 files) with no change to any station already downloaded.
- Passing an explicit ``location_priorities`` keeps the old behaviour exactly.
- The trace-quality gate and ObsPy's station-spacing rule are unchanged: a trace with gaps or overlaps, or covering less than 90% of its window, is still discarded, and of stations within 1 km of each other only one is downloaded.
- **Documentation now states that Raspberry Shake is usable for station discovery only.** The README and provider docs previously implied ``extra_providers=("RASPISHAKE",)`` downloads Shake waveforms. It does not reliably: ``MassDownloader`` sends bulk requests, and Raspberry Shake's server answers bulk requests for archived data with "no data" even when a single-station request for the same data succeeds (only the previous day's data came back in testing). The stations land in ``claimed_not_downloaded`` and the run reports ``failed: 0``. Behaviour is unchanged; only the documentation is corrected.

0.6.0 (2026-10-04)
------------------

- **A run now keeps at most three requests in flight against any single FDSN provider.** Previously ``max_workers`` and ``threads_per_client`` multiplied: overlapping boxes sharing a provider could direct up to nine concurrent requests at it at the defaults, and up to thirty at ``MAX_WORKERS_CAP``. SCEDC publishes a limit of three concurrent sessions and states that exceeding it results in IP blacklisting, so the old defaults could breach it on any Southern California event. Every request a run sends to a provider (inventory, availability, waveforms, StationXML) now takes one of three permits for that provider, and requests beyond that wait rather than fail. The limit is the same for every provider and lives in ``groundtrack.providers.PROVIDER_CONCURRENCY_LIMIT``.
- The limit is per run. Two runs executing at once in one process each get their own three. Providers served from the same server share one allowance: ``IRISPH5`` named alongside ``EARTHSCOPE`` gets three between them, not three each.
- ``max_workers`` and ``threads_per_client`` keep their defaults and meaning; they now decide how work is spread, not how hard any provider is hit. What is downloaded is unchanged. Wall-clock time can increase, since providers that previously received more concurrent requests, EarthScope included, now receive at most three. On the Shenzhou-15 reference case a single trial went from 71 s (median of eight at the old defaults) to 104 s, fetching identical data.
- Manifests gain a run-level ``provider_concurrency_limit`` field.
- Corrected the source and documentation, which said FDSN providers have no published rate limit.

0.5.0 (2026-09-18)
------------------

- **The download window is now derived from published acoustic measurements rather than a fixed constant, and two defaults change.** ``post_pad_minutes`` defaults to ``None``, meaning it is computed as ``min(sqrt(corridor_km**2 + 100**2), 215) / celerity_km_s + margin_seconds``. All three constants come from Neidhart et al. (2021), *PASA* **38**, e016: 215 km is the distance beyond which they observed no unambiguous seismic signal from a fireball (a "direct air distance", so a true slant range), 0.30 km/s is their stated celerity, and 100 km is the continuum-flow limit above which no shock can form. Passing an explicit ``post_pad_minutes`` overrides the derivation exactly.
- **``corridor_km`` defaults to 200 km, raised from 100 km.** This is a deliberate trade: roughly twice the stations queried per box, in exchange for coverage out to the edge of the published detectability envelope. Expect download volume to roughly double. Passing ``corridor_km=100, post_pad_minutes=13`` restores the previous behaviour exactly.
- The derived post-pad at the new default is 12.94 minutes, against the previous fixed 13, so the window length itself barely moves. At a narrower corridor it shortens: 11.02 minutes at 150 km, 8.86 at 100 km, 7.21 at 50 km. The previous fixed value did not respond to ``corridor_km`` at all.
- Added ``celerity_km_s`` (default 0.30) and ``margin_seconds`` (default 60) to ``track_to_box_windows`` and ``run_pipeline``. Celerity is the largest single lever here: the source paper's stated ±60 m/s spans 10.95 to 15.93 minutes of pad at a 200 km corridor.
- Two silent-failure modes now warn. Supplying a ``post_pad_minutes`` shorter than the corridor requires warns, because an arrival landing after ``t_download_end`` is simply absent from the data with nothing marking it as clipped. Supplying a ``corridor_km`` above 210 km warns, since the object is always at altitude and no ground offset beyond that is consistent with the 215 km envelope.
- ``derive_post_pad_minutes`` and ``max_corridor_km`` are exported so a caller can check what window a configuration implies before running. The three acoustic constants are deliberately **not** exposed as parameters: they are published survey results, not preferences, and the only motive to lower them is downloading less data.
- ``derive_post_pad_minutes`` raises ``ValueError`` on a non-positive celerity or a negative corridor or margin. A negative celerity previously produced a negative pad, which would place ``t_download_end`` before ``t_exit`` and yield an inverted window indistinguishable from a short download.

0.4.0 (2026-09-11)
------------------

- **Provider selection is now automatic and region-aware, and this changes default behaviour.** ``providers`` defaults to ``"auto"`` on both ``run_pipeline`` and ``download_boxes``, replacing the hardcoded ``("EARTHSCOPE", "SCEDC", "NCEDC")`` and ``("EARTHSCOPE",)``. Each box queries providers chosen from a built-in map of where each archive actually holds stations. A corridor over Italy previously queried three US archives and found one station; it now queries INGV, ORFEUS and GEOFON. Passing an explicit ``providers=[...]`` sequence keeps the old behaviour exactly and bypasses the map.
- Auto selection is **not** a strict superset of the old defaults: SCEDC and NCEDC are no longer queried for boxes outside the areas where they hold stations. On the Shenzhou-15 reference geometry the resolved union still contains all three previous providers, and the mean is 2.0 providers per box against 3 before, so it is fewer queries per box while covering more of the world.
- Added ``extra_providers``, unioned on top of whatever ``providers`` resolves to, never region-filtered, and ranked last. This is how a citizen-science network is layered onto automatic selection without replacing it.
- ``providers=None`` now means ``"auto"``. It previously produced an empty provider list, so a run would silently download nothing.
- Resolved providers are ordered by how many stations each holds inside that box, with EarthScope last, because ``MassDownloader`` treats the list as a priority order and a regional archive usually has fresher metadata for its own network.
- Stations in the reserved ``SY`` (synthetic) and ``XX`` (test) networks are never downloaded, in any selection mode. EarthScope serves thousands of ``SY`` stations at real-looking coordinates and nothing previously stopped them entering a run as candidate detections.
- Provider capability is tracked: ``KAGSR`` and ``USP`` serve station metadata but no waveforms. They are still queried for discovery, but a station only such a provider reports is no longer claimed, since the claim could never be honoured and would prevent any other box from trying. These are reported per box as ``discovered_not_obtainable``, distinct from ``claimed_not_downloaded``.
- FDSN clients are now built once per run and passed to ``MassDownloader`` as instances rather than names, removing one service-discovery round trip per provider per box.
- Manifests gain ``provider_selection_mode``, ``extra_providers`` and ``provider_regions_generated_utc`` at run level, and ``providers_queried`` and ``providers_skipped_by_region`` per box, so a box that found nothing can be distinguished from a box where the relevant provider was never asked. The existing run-level ``providers`` key is retained as the union across boxes.
- Added ``tools/build_provider_regions.py`` to regenerate the region map from a single EarthScope fedcatalog request. Kept in the repository for auditability, excluded from the wheel.

.. note::
   Querying Raspberry Shake requires widening ``channel_priorities`` as well as adding the provider. Shakes are short-period instruments carrying ``EHZ``/``SHZ`` and have never carried ``HHZ`` or ``BHZ``, so the default channel priorities filter them out at both discovery and download. Use ``channel_priorities=("HHZ", "BHZ", "EHZ", "SHZ")`` alongside ``extra_providers=("RASPISHAKE",)``.

0.3.0 (2026-08-27)
------------------

- Each physical station is now downloaded at most once per run. Overlapping boxes previously fetched the same station once per box that shared it; on the Shenzhou-15 reference event that was 42 of 240 files (17.5%, 4.69 MB) of redundant traffic. Station coverage is unchanged -- the same 198 unique stations, now in 198 files instead of 240, and 24.65 MB instead of 29.34 MB.
- Boxes now download concurrently, controlled by ``max_workers`` (default 3; ``max_workers=1`` restores fully sequential behaviour). Together with the removed duplicate traffic, the Shenzhou-15 reference download went from 148s to 57s (2.6x) in live validation.
- Added ``threads_per_client`` (default 3, unchanged from ObsPy) so total concurrent connections per data centre can be tuned down. It multiplies against ``max_workers``, so both defaults are kept deliberately low.
- ``max_workers`` is clamped to ``MAX_WORKERS_CAP`` (10) with a warning. Because each worker opens up to ``threads_per_client`` connections of its own, an unbounded value would multiply into a large connection count against shared FDSN infrastructure.
- Per-box results now report ownership separately from membership: ``claimed_station_count``, ``skipped_claimed_elsewhere_count`` and ``claimed_not_downloaded`` are new. ``filtered_station_count`` and ``logs/filtered_stations.json`` keep their existing meaning (every station near that box, regardless of which box downloaded it), so plotting and reporting are unaffected. A box may now legitimately finish with zero waveform files because its neighbours owned all of its stations.
- A station claimed by a box whose download then fails is released, so another box can still fetch it instead of the station silently dropping out of the run. Claims for stations that did land on disk are kept, so releasing cannot reintroduce a duplicate.
- A failure in one box no longer aborts the run, at any concurrency level.
- Resumed runs stay deduplicated: a box skipped because it already holds data reads its station identities back from its own filenames and registers them, so neighbours sharing those stations do not fetch them a second time.

.. note::
   Which box ends up owning a station that falls near several boxes is not deterministic when ``max_workers > 1``; the set of stations downloaded is. Use ``max_workers=1`` if reproducible per-box file placement matters.

0.2.3 (2026-08-26)
------------------

- Fixed ``plot_waveform_comparison()`` and ``plot_all_waveforms()`` raising ``AttributeError`` on modern matplotlib (``Axes.plot_date`` was removed in 3.11, not just deprecated). Replaced with ``ax.xaxis_date()`` + ``ax.plot()``, a confirmed drop-in equivalent with no change to rendered output.

0.2.2 (2026-08-26)
------------------

- Fixed ``filter_stations_by_track_distance()`` not passing ``corridor_km`` through to the cross-track refinement in ``min_distance_km_to_track()``, so the boundary-precision correction (present since the initial 0.1.1 release) never actually ran. Now wired up. It only affects stations within 10 km of the corridor threshold (3 of 37 candidates in a real test case), can only rescue stations that were wrongly excluded, never drop ones already included, and adds a few microseconds per affected station -- negligible next to a single station-inventory network query (~100 ms).

0.1.1 (2026-05-09)
------------------

Initial public release.

- TLE fetching from Space-Track with local caching
- Orbital propagation and ground track tiling into spatial download boxes
- FDSN station discovery with 100 km corridor filter (configurable)
- Two-phase MassDownloader-based waveform acquisition
- Instrument response removal and bandpass filtering
- Visualization utilities (requires ``[plotting]`` extras)
- Validated against the Shenzhou-15 re-entry event (NORAD ID 56873)

0.2.1 (2026-07-23)
------------------

- FDSN provider station queries are now issued concurrently (``ThreadPoolExecutor``) rather than sequentially, reducing per-box station-query wall time from ``N × latency`` to ``~latency`` where N is the number of configured providers

0.2.0 (2026-07-22)
------------------

- Added ``filter_ocean_boxes()`` to skip tiles whose entire footprint is over open ocean before querying FDSN providers, reducing station query time by ~45% on tracks with significant ocean coverage (e.g. Shenzhou-15: 35 boxes → 19 boxes, 43 seconds saved on the station-query phase alone)
- ``track_to_box_windows()`` now accepts ``skip_ocean=True`` (default) to apply this filter automatically; pass ``skip_ocean=False`` to restore the previous behaviour
- Added ``global-land-mask`` as a core dependency (1 km-resolution GLOBE land mask, 1.8 MB wheel, no transitive dependencies)

0.1.3 (2026-06-25)
------------------

- Added full automated test suite covering all pipeline stages (geodesy, tiling, types, processing, stations, download, track, pipeline)
- Coverage reported to Codecov on every CI run

0.1.2 (2026-05-30)
------------------

- Added full Sphinx documentation hosted on Read the Docs
- Added CITATION.cff for software citation
- Added contributing and license pages to documentation
- Connected GitHub Actions workflow for automated PyPI publishing
