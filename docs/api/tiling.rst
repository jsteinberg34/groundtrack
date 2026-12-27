tiling
======

The ``tiling`` module converts a propagated ground track into a series of geographic download boxes, each with an associated time window. These boxes are the unit of work for the download stage.

The core design decision here is that boxes are defined in along-track chunks rather than as a global region. This keeps each FDSN query geographically small, which is much faster and avoids querying stations that are nowhere near the track.

Each box is the smallest lat/lon rectangle holding every point within ``corridor_km`` of its stretch of track (``corridor_box_bounds``), plus the corridor beyond the track's ends for the first and last box, so every station the corridor filter would keep is queried. Consecutive stretches of track share ``overlap_km`` of track (default 0 km: they meet at one track point), which coverage does not need. Each box also gets a time window padded by ``pre_pad_minutes`` before and ``post_pad_minutes`` after the segment's actual track times, to capture waveform arrivals that occur slightly before or after the object passes overhead.

By default, ``track_to_box_windows`` automatically drops boxes whose entire footprint is over open ocean using ``filter_ocean_boxes``. It judges each box on its stretch of track padded by ``corridor_km`` in latitude only, before the box is sized to the corridor, so the same boxes are skipped as before 0.8.0; calling ``filter_ocean_boxes`` yourself on the returned boxes judges the larger corridor-sized boxes and can keep a few more. Since seismic stations only exist on land, these boxes would always return zero results from FDSN. Pass ``skip_ocean=False`` to disable this behaviour.

.. automodule:: groundtrack.tiling
   :members:
   :undoc-members:
   :show-inheritance:
