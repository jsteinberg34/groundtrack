track
=====

The ``track`` module handles fetching TLE data from Space-Track and propagating the orbital trajectory into a series of ground track points. This is the first stage of the pipeline.

Under the hood it uses the `Skyfield <https://rhodesmill.org/skyfield/>`_ library for SGP4 propagation, which gives accurate sub-kilometer positions for low Earth orbit objects over the typical re-entry analysis windows.

TLEs are cached to disk by object, because Space-Track allows one historical TLE request per object for its lifetime. If the cache holds any TLE for the object, from any earlier window or lookback, groundtrack sends no request: it uses the file saved for exactly the same window start and lookback if there is one, otherwise the newest TLE whose epoch is at or before the analysis start. If none fits, it raises ``TLEUnavailableError`` rather than asking Space-Track again. See :doc:`../spacetrack` for the full rules and how to supply a TLE yourself.

.. automodule:: groundtrack.track
   :members:
   :undoc-members:
   :show-inheritance:

.. autoclass:: groundtrack.exceptions.TLEUnavailableError
   :show-inheritance:

.. autoclass:: groundtrack.exceptions.TLECacheNotice
   :show-inheritance:
