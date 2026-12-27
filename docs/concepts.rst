Concepts
========

This page explains the key ideas behind how groundtrack is designed. If you just want to run it, :doc:`quickstart` is the place to start. This is for when you want to understand *why* the pipeline works the way it does.

The Problem
-----------

When space debris re-enters the atmosphere, it produces sonic booms that couple into the ground and get recorded by seismic stations. In principle, you could use those recordings to figure out where the object was, how it fragmented, and where pieces landed. In practice, getting from "object re-entered somewhere over North America" to "here are the processed waveforms from every nearby seismic station" requires a lot of steps that nobody had automated before.

The naive approach — just query every global seismic station for the relevant time window — doesn't work. FDSN providers rate-limit those queries, and you'd be downloading an enormous amount of data from stations that are nowhere near the re-entry track. You need a smarter strategy.

The Ground Track and Corridor
------------------------------

The starting point is the object's orbital trajectory. Given a NORAD catalog ID and a time window, groundtrack fetches the Two-Line Element set (TLE) from Space-Track, or uses one you supply with ``tle=``, and propagates the orbit using SGP4 via the Skyfield library. This gives you a series of ``TrackPoint`` objects. Each one is just a timestamp paired with a latitude, longitude, and altitude.

The key physical insight is that sonic booms from re-entry travel roughly perpendicular to the ground track. A station has to be within some cross-track distance, the *corridor*, to have any realistic chance of detecting the signal. groundtrack uses 200 km by default (``corridor_km``).

Spatial Tiling
--------------

Rather than working with the full track at once, groundtrack divides it into *boxes*. Each box covers roughly 300 km of along-track distance and has a time window derived from when the object was in that segment.

Each box is the smallest latitude/longitude rectangle that holds the whole corridor around its stretch of track: every point within ``corridor_km`` of the track, measured at right angles to it. The corridor of a tilted track is a tilted band, so its corners set the box's edges; on a track heading north at the default 200 km, the box reaches 200 km east and west of the track. The first and last boxes also hold the corridor beyond the track's ends (the station filter keeps stations within ``corridor_km`` of the track's first and last points), and a box whose stretch of track comes within ``corridor_km`` of a pole spans every longitude. Until 0.8.0 boxes were padded by the corridor in latitude only, which held the whole corridor only for tracks heading due east or west.

Consecutive boxes meet at one track point by default (``overlap_km=0``): the next box's stretch starts where the previous one ends. Because each box holds its whole corridor, no station falls between them. Neighbouring boxes still overlap in area where the track runs diagonally, since each rectangle must hold a tilted band; a station inside two boxes is downloaded once (see below).

Each box is independent — it has its own geographic bounds, its own time window, and its own output directory. This design makes the download step resumable: if a run gets interrupted, boxes that were already completed are skipped on the next run.

Before passing boxes to the download stage, groundtrack automatically drops any box whose entire footprint is over open ocean. Since seismic stations only exist on land, an all-ocean box will always return zero stations from FDSN — querying it wastes time without any possibility of data. The check uses a 1 km-resolution global land mask (GLOBE dataset) sampled across a 5×5 grid of points covering each box. For re-entry tracks with significant ocean legs, this typically eliminates 40–50% of boxes and reduces station-query wall time by a similar fraction.

Two-Phase Download
------------------

Choosing Which Providers to Ask
-------------------------------

Before a box can be queried at all, something has to decide *which* of the roughly thirty FDSN archives to ask. Asking a fixed few is fast but wrong outside their region: a corridor over Italy queried against three American archives finds almost nothing. Asking all of them is correct but slow, because ObsPy issues those availability queries one after another rather than in parallel, so a box's wall-clock time is the sum of its providers' response times. Individual providers range from about 0.2 to 5 seconds, and a re-entry event can have thirty or more boxes.

Groundtrack resolves this with a built-in map of where each archive actually holds stations, recorded on a 5 degree grid. A box floor-divides its own corners to get the handful of grid cells it covers, looks those up, and queries only the archives present in them, ordered by how many stations each holds inside that box. EarthScope is always queried and always last, so a box never resolves to nothing.

The lookup is arithmetic and a couple of dictionary reads, with no network request, so provider choice is deterministic for a given release and reproducible offline. See :doc:`api/providers` for how the map is built and regenerated.

The download stage then runs in two phases for each box:

**Phase 1** queries the selected providers for the station inventory within the box's geographic bounds. This is a cheap metadata-only request that tells us which stations exist in the area.

**Phase 2** filters that inventory by the actual cross-track distance from each station to the ground track. Only stations within the corridor threshold are kept for waveform download.

This two-phase approach is the key efficiency win. By filtering stations before requesting any waveform data, we avoid downloading from stations that are inside the rectangular box but are actually far from the track.

Station Ownership Across Boxes
------------------------------

Neighbouring boxes overlap in area, so a single physical station is frequently inside two or three of them. Downloading it once per box would fetch the same data repeatedly — on the Shenzhou-15 reference event that accounted for roughly one file in six.

Instead, each station is *claimed* by whichever box reaches it first and downloaded exactly once, over that box's own time window. Because consecutive boxes are only tens of seconds apart while their windows span many minutes, the windows overlap almost entirely, so a station is covered essentially as well by one box's window as by the union of every box it falls in — for far less data.

Ownership is bookkeeping, not geometry. Every box still records all the stations near it, so plotting and per-box analysis are unaffected; a box simply may not be the one holding the file.

Concurrent Boxes
----------------

Boxes are independent apart from that shared ownership record, so several download at once (``max_workers``, default 3), each using up to ``threads_per_client`` download threads per provider (default 3). Overlapping boxes often share a provider, so on their own these two settings would multiply into the load on it. Instead, a run never has more than three requests in flight against any one provider, counting every request it sends there across all boxes and threads; requests beyond that wait their turn. Three is the limit SCEDC publishes (exceeding it risks the client's IP being blacklisted), applied to every provider. The limit is per run, so two runs executing at once in one process each get their own allowance. Each run's manifest records it as ``provider_concurrency_limit``.

The set of stations downloaded is identical no matter how many boxes run at a time. Which box ends up owning a station near several boxes is not: with concurrency it depends on which worker claims it first. Use ``max_workers=1`` when reproducible per-box placement matters.

Cross-Track Distance
--------------------

The distance filtering uses a two-pass approach. For most stations, a fast vectorized point-to-point calculation is sufficient to determine whether they're clearly inside or outside the corridor. The tricky case is a station that falls near the boundary.

Consider a station whose nearest sampled track point is 105 km away — just outside a 100 km corridor. Its true closest approach to the track might actually be less than 100 km, because the closest point on the track lies *between* two sampled points rather than at one of them. For stations within 10 km of the corridor threshold in either direction, groundtrack uses the true spherical cross-track arc formula (from Ed Williams' Aviation Formulary) to compute the exact distance to the nearest track segment.

Processing Chain
----------------

The default processing chain is validated against the Shenzhou-15 re-entry event and reproduces the waveform results from Fernando & Charalambous (2026):

1. **Demean** — remove the mean of the trace
2. **Detrend** — remove any linear trend
3. **Taper** — apply a 5% cosine taper to both ends
4. **Response removal** — remove the instrument response, outputting velocity in m/s, with a water level of 60 and a pre-filter whose upper corners are set dynamically to 90% and 95% of each trace's Nyquist frequency
5. **Bandpass** — 1–20 Hz, 4th-order Butterworth, causal (``zerophase=False``), with the upper corner capped at 90% of Nyquist per trace

The dynamic Nyquist handling is important. Different stations sample at different rates — a broadband HHZ station might sample at 100 Hz (Nyquist: 50 Hz), while a BHZ station samples at 40 Hz (Nyquist: 20 Hz). If you apply a 20 Hz bandpass to a BHZ trace without capping, the filter corner sits right at the Nyquist frequency, which causes ringing artifacts. groundtrack caps the bandpass at 90% of Nyquist per trace to avoid this.

All processing parameters are configurable. The defaults are what we found to work well for the Shenzhou-15 event, but you may want to adjust them for different events or network configurations.
