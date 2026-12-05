Space-Track usage and limits
============================

groundtrack gets each object's TLE from `Space-Track <https://www.space-track.org>`_, which publishes strict limits on how its API may be used and can suspend accounts that exceed them. This page explains those limits, exactly which requests groundtrack sends, what it cannot protect you from, and how to supply a TLE yourself so that no request is needed.

Space-Track's limits
--------------------

From Space-Track's `API documentation <https://www.space-track.org/documentation>`_, "API Use Guidelines" (last checked 2026-12-04; check the source if in doubt, since Space-Track can change it):

- **Historical TLEs (the** ``gp_history`` **class): one request per object, for the object's lifetime.** In Space-Track's words: "Once you download an object's history, you need to store it on your own servers; do not download it again."
- **Overall rate:** "Limit API queries to less than 30 requests per 1 minute(s) and 300 requests per 1 hour(s)."
- **Current TLEs (the** ``GP`` **class): once per hour.** groundtrack does not use this class.
- **Consequences:** "your account may be suspended", and "Repeat offenders may have their account suspended permanently."

Logging in many times in a short period can also lock an account out for a while, separately from the request limits. This happened during groundtrack's own development.

What groundtrack sends
----------------------

groundtrack sends **at most one** ``gp_history`` **request per object per cache folder, ever.** For object N and an analysis window starting at ``start``, the one request asks for N's TLEs between ``start - lookback_days`` and ``start`` (newest first, at most 10), and groundtrack keeps the newest. ``run_pipeline`` uses ``lookback_days=7``.

- If the cache already holds anything for N (a TLE from any earlier window or lookback, or a record of an earlier request), groundtrack sends **nothing** and uses the cache.
- groundtrack logs in to Space-Track only when it is about to send a request. A run served from the cache needs no credentials and never logs in.
- groundtrack never repeats a request to repair or refresh the cache. When the cache cannot serve a window, it raises ``TLEUnavailableError`` and explains what to do (see below).

The TLE cache
-------------

The cache lives in ``<cache_dir>/tle/``, where ``cache_dir`` is the folder you pass to ``run_pipeline``:

.. code-block:: text

   <cache_dir>/tle/
       norad56873_t020240402T084000Z_lb7d.tle   the TLE from N's one request (two lines)
       norad56873.json                          the record of that request
       norad56873_manual.tle                    a TLE you supplied yourself (optional)

For each window, groundtrack reads every ``norad{N}_*.tle`` file for the object and uses:

1. the file saved for exactly the same window start and lookback, if there is one, so rerunning an analysis gives exactly the TLE it gave before;
2. otherwise the TLE whose epoch (read from the TLE itself, not the file name) is the newest at or before the window start.

Every cached TLE is checked: both lines must have valid checksums and carry the object's catalog number. ``norad{N}.json`` records each request: the query, when it was sent (UTC), its outcome, how many TLEs came back, the file written and the groundtrack version. A ``norad{N}.lock`` file exists only while a request is in progress.

.. important::

   **Use the same** ``cache_dir`` **for every run, project and environment, and do not delete it.** It is groundtrack's only record of which objects have used their one Space-Track request. A different or new folder knows nothing about earlier requests, so it would request the same objects again. Copy the folder along when you move to another machine. Where a shared folder is not possible (separate machines, CI, a collaborator's setup), supply the TLEs yourself instead.

When groundtrack creates a ``tle`` folder that did not exist before, it emits a ``TLECacheNotice`` warning as a reminder. If the new folder is intended, filter it with ``warnings.filterwarnings("ignore", category=groundtrack.TLECacheNotice)``.

Caches written by earlier versions are read as they are: nothing is renamed, rewritten or deleted, and reading the cache never writes to it.

When groundtrack will not send a request
----------------------------------------

``TLEUnavailableError`` (a subclass of ``RuntimeError``) is raised, with no request sent, when:

- the object has cached TLEs, but all of them are from after the window start (it was first requested for a later window);
- Space-Track answered the object's earlier request with no TLE;
- the object's request record shows a successful request, but its TLE file has been deleted;
- a cached TLE file or record for the object is damaged (for example a TLE with a wrong checksum, or one for a different object). groundtrack does not replace it with a new request; fix or remove the file;
- another run has held the object's lock for more than 10 minutes, which usually means it stopped mid-request. Delete the lock file if no other run is using the cache.

Each message names the files involved and says how to supply a TLE yourself.

Failures that happen before Space-Track answers (wrong credentials, network errors, server errors) do not use up the request. They are raised unchanged, nothing is recorded, and the next run may try again.

Supplying a TLE yourself
------------------------

Save the TLE's two lines in a text file named ``norad{N}_<anything>.tle`` in ``<cache_dir>/tle/``, for example ``norad56873_manual.tle``. groundtrack then uses it under the rules above without contacting Space-Track. Where to get one:

- **Events in the current year:** look the object up by NORAD ID on `space-track.org <https://www.space-track.org>`_.
- **Events in earlier years:** Space-Track's yearly bulk TLE files, linked from its documentation. A year's file covers every object and is published early the following January. The files are large (2025: 1.1 GB zipped, about 20 million TLEs) and list TLEs for all objects mixed together, so filter them for your object's catalog number. For objects above 99999 the catalog field uses the Alpha-5 form (``A0058`` is 100058).

Space-Track's limits are written for automated scripts. If you are unsure whether a manual lookup or download fits within them, Space-Track's guidelines invite users to contact them.

What groundtrack cannot protect you from
----------------------------------------

groundtrack only knows about requests made through the cache folder it is given. It cannot see:

- requests made through a different ``cache_dir``, or after a cache folder was deleted;
- requests from other tools or scripts using the same Space-Track account;
- requests made on other machines, or through the Space-Track website.

Near-real-time use
------------------

groundtrack is built for analysing events after the fact and does not poll Space-Track. Requesting an object's history while it is still in orbit stores only the TLEs that exist at that moment, and the object's one request is then used. If you run groundtrack as part of a near-real-time system, fetch current TLEs yourself with Space-Track's ``GP`` class (at most once per hour, with many objects combined in one query, as Space-Track asks) and save each one into the cache as described above.

Upgrading from 0.6.1 or earlier
-------------------------------

Versions up to 0.6.1 named each cached TLE after the request rather than the object, so a new window or lookback for an object already fetched sent another ``gp_history`` request. From 0.6.2:

- existing cache folders are used as they are, and a new window for an object already cached sends no request;
- a damaged cache file raises ``TLEUnavailableError`` instead of silently sending a new request;
- after Space-Track answers with no TLE, the object is not requested again.
