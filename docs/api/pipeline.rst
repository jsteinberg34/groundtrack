pipeline
========

The ``pipeline`` module contains the top-level ``run_pipeline()`` function, which is the primary entry point for the library. It chains together all five pipeline stages — track propagation, spatial tiling, station discovery, waveform download, and optional processing — into a single call.

Most users will only need this module. The underlying stage functions are all importable directly if you need finer control over any individual step.

.. automodule:: groundtrack.pipeline
   :members:
   :undoc-members:
   :show-inheritance:

Parameters Reference
--------------------

``run_pipeline()`` accepts a large number of keyword arguments, all of which have sensible defaults. Here's a summary grouped by stage:

**Required**

- ``norad_id`` — NORAD catalog ID of the object (five-digit integer)
- ``start`` — analysis window start, as an ISO string (``"2024-04-02T08:40:00Z"``) or a ``datetime`` object
- ``end`` — analysis window end, same format as ``start``
- ``cache_dir`` — directory where TLE files will be cached
- ``output_dir`` — base directory for all output
- ``event_name`` — name for this run, used as the output subfolder name

**Propagation**

- ``lookback_days`` (default: 7): how far back to search for a valid TLE before the analysis start time (ignored when ``tle`` is given)
- ``step_seconds`` (default: 1) — time step between propagated track points in seconds
- ``tle`` (default: ``None``): supply the TLE yourself, as ``(line1, line2)`` or a path to a file holding one TLE for the object. It is used as given (a saved copy of the same TLE is reused), without searching the cache for a TLE or contacting Space-Track, and ``tle_selection`` and ``lookback_days`` are then ignored (an unknown ``tle_selection`` is still rejected). See :doc:`../spacetrack`
- ``save_tle`` (default: ``True``): save a supplied ``tle`` to the cache, where later runs can use it under the usual selection rules (groundtrack then will not request that object). ``False`` writes nothing, for systems that keep their own TLE store
- ``tle_selection`` (default: ``"before"``): ``"before"`` uses the newest cached TLE at or before ``start``; ``"nearest"`` the cached TLE closest to ``start``, even if after it

Each run writes ``track_metadata.json`` to ``<output_dir>/<event_name>/`` with the TLE lines, its epoch, age and origin, the selection mode and the groundtrack version. Rerunning into the same ``event_name`` resumes it (boxes already downloaded are skipped), so a run whose TLE, window or ``step_seconds`` differs from the folder's record is refused with ``ValueError``; use a new ``event_name`` for it, and also when changing the tiling or providers (see :doc:`../spacetrack`).

**Tiling**

- ``chunk_km`` (default: 300.0) — along-track length of each download box in km
- ``overlap_km`` (default: 0.0) — track shared by adjacent boxes in km; boxes hold their whole corridor, so none is needed (50.0 before 0.8.0)
- ``corridor_km`` (default: 200.0): cross-track distance threshold for station filtering in km
- ``pre_pad_minutes`` (default: 2.0) — time padding before the first track point in each box
- ``post_pad_minutes`` (default: ``None``): time padding after the last track point in each box. ``None`` derives it from ``corridor_km`` and ``celerity_km_s`` (12.94 min at the default 200 km corridor; see the README)
- ``skip_ocean`` (default: ``True``): drop boxes whose whole footprint is over open ocean before any station query. ``False`` keeps every box

**Download**

- ``providers`` (default: ``"auto"``) — FDSN data providers to query. ``"auto"`` selects them per box from where each archive actually holds stations (see :doc:`providers`); an explicit sequence replaces that entirely and is used in the order given. ``None`` also means ``"auto"``
- ``extra_providers`` (default: ``()``) — queried for every box in addition to the above, never region-filtered, ranked last. Use this to layer a citizen-science network onto automatic selection
- ``channel_priorities`` (default: ``("HHZ", "BHZ")``) — channel preference order
- ``location_priorities`` (default: ``("", "00", "10", "20", "01", "*")``) — location code preference order. Patterns are matched with ``fnmatch`` and the first one that hits wins, so each station yields one location; the trailing ``"*"`` means a station whose channels sit only at an unlisted code is still downloaded rather than silently skipped
- ``overwrite_existing`` (default: ``False``) — if ``False``, existing waveforms are skipped

**Processing**

- ``apply_processing`` (default: ``False``) — set to ``True`` to run the full processing chain after download
- ``freqmin`` (default: 1.0) — bandpass lower corner in Hz
- ``freqmax`` (default: 20.0) — bandpass upper corner in Hz
- ``corners`` (default: 4) — bandpass filter order
- ``zerophase`` (default: ``False``) — causal filter; set to ``True`` for zero-phase
- ``water_level`` (default: 60) — water level for response removal
- ``taper_pct`` (default: 0.05) — taper fraction applied before response removal

**Misc**

- ``username`` / ``password`` — Space-Track credentials; if not provided, loaded from environment variables
- ``verbose`` (default: ``True``) — print progress to stdout
