Space-Track usage and limits
============================

groundtrack gets each object's TLE from `Space-Track <https://www.space-track.org>`_, which publishes strict limits on how its API may be used: accounts that exceed them may be suspended. This page explains those limits, exactly which requests groundtrack sends, what it cannot protect you from, and how to supply a TLE yourself so that no request is needed.

Space-Track's limits
--------------------

From Space-Track's `API documentation <https://www.space-track.org/documentation>`_, "API Use Guidelines" (last checked 2026-12-04; check the source if in doubt, since Space-Track can change it):

- **Historical TLEs (the** ``gp_history`` **class): one request per object, for the object's lifetime.** In Space-Track's words: "Once you download an object's history, you need to store it on your own servers; do not download it again."
- **Overall rate:** "Limit API queries to less than 30 requests per 1 minute(s) and 300 requests per 1 hour(s)."
- **Current TLEs (the** ``GP`` **class): once per hour.** groundtrack does not use this class.
- **Consequences:** "your account may be suspended", and "Repeat offenders may have their account suspended permanently."

What groundtrack sends
----------------------

groundtrack sends **at most one** ``gp_history`` **request per object per cache folder that Space-Track answers.** For object N and an analysis window starting at ``start``, the request asks for N's TLEs between ``start - lookback_days`` and ``start``, newest first, at most 10, and groundtrack stores only the newest of them. ``run_pipeline`` and ``build_track_from_norad`` use ``lookback_days=7``; ``fetch_tle_best_before_cached`` defaults to 30.

- If the cache already holds anything for N (a TLE from any earlier window or lookback, a TLE you supplied, or a record of an earlier request), groundtrack sends **nothing** and uses the cache.
- A TLE you pass with ``tle=`` is used without searching the cache for one, logging in or sending a request (see `Supplying a TLE yourself`_).
- Once Space-Track has answered, the request counts as used whatever the answer was: a TLE, no TLE, or an answer groundtrack could not handle. All three are recorded.
- groundtrack logs in to Space-Track only when it is about to send a request. A run served from the cache needs no credentials and never logs in.
- From 0.6.2, groundtrack never repeats a request to repair or refresh the cache. When the cache cannot serve a window, it raises ``TLEUnavailableError`` and explains what to do (see below).
- The NORAD ID is normalised first, so ``56873``, ``56873.0`` (what pandas makes of an ID column with gaps) and ``"56873"`` are the same object and share one cache entry.

The TLE cache
-------------

The cache lives in ``<cache_dir>/tle/``, where ``cache_dir`` is the folder you pass to ``run_pipeline``:

.. code-block:: text

   <cache_dir>/tle/
       norad56873_t020240402T084000Z_lb7d.tle   the TLE from N's one request (two lines)
       norad56873.json                          the record of that request
       norad56873_user_20240402T055034Z.tle     a TLE you passed with tle= (named by its epoch)
       norad56873_manual.tle                    a TLE you saved here by hand (optional)

For each window, groundtrack reads every ``norad{N}_*.tle`` file for the object and uses:

1. the file saved for exactly the same window start and lookback, if there is one, so rerunning an analysis gives exactly the TLE it gave before;
2. otherwise the TLE whose epoch (read from the TLE itself, not the file name) is the newest at or before the window start.

That is the default, ``tle_selection="before"``. With ``tle_selection="nearest"`` groundtrack instead uses the cached TLE whose epoch is closest to the window start, even if it is from after it (its age is then reported as negative). Use it, for example, when the only cached TLE was fetched for a later window. It always reads all of the object's files, so a damaged file for the object raises even where the default would have used the exact file. The selection never changes whether a request is sent.

Every cached TLE is checked: both lines must have valid checksums and carry the object's catalog number. ``norad{N}.json`` records each Space-Track request, and only those: the query, when it was sent (UTC), its outcome (``ok``, ``empty``, ``invalid`` or ``error``), how many TLEs came back, the file written and the groundtrack version.

.. important::

   **Use the same** ``cache_dir`` **for every run, project and environment, and do not delete it.** It is groundtrack's only record of which objects have used their one Space-Track request. A different or new folder knows nothing about earlier requests, so it would request the same objects again. Copy the folder along when you move to another machine. Where a shared folder is not possible (separate machines, CI, a collaborator's setup), supply the TLEs yourself with ``tle=`` instead.

.. important::

   **Run one groundtrack job at a time per machine.** Both the one-request rule above and the per-provider download limit (see :doc:`api/providers`) assume it. Two runs at once can request the same object from Space-Track twice, and can exceed a data center's concurrency limit.

When groundtrack creates a ``tle`` folder that did not exist before, it emits a ``TLECacheNotice`` warning as a reminder. If the new folder is intended, filter it with ``warnings.filterwarnings("ignore", category=groundtrack.TLECacheNotice)``.

Caches written by earlier versions are read as they are: nothing is renamed, rewritten or deleted, and reading the cache never writes to it. The only writes are a new request's TLE and record, and a TLE you pass with ``tle=``, which adds at most one new file.

When groundtrack will not send a request
----------------------------------------

``TLEUnavailableError`` (a subclass of ``RuntimeError``) is raised, with no request sent, when:

- the object has cached TLEs, but all of them are from after the window start (it was first requested for a later window). ``tle_selection="nearest"`` uses the closest of them instead;
- Space-Track answered the object's earlier request with no usable TLE (none returned, or the newest one returned was invalid), or groundtrack could not handle its answer;
- the object's request record shows a successful request, but its TLE file has been deleted;
- a cached TLE file for the object is damaged (no readable TLE, a wrong checksum, or another object's TLE), or its request record is unreadable and no TLE file is left. groundtrack does not replace either with a new request; fix or remove the file.

Each message names the files involved, states the one-request rule and says how to supply a TLE yourself.

Failures before groundtrack receives any answer (wrong credentials, network errors, server errors) are raised unchanged and nothing is recorded, so the next run may try again. groundtrack cannot tell whether Space-Track counted such a request; if these failures repeat, stop and check before retrying.

Supplying a TLE yourself
------------------------

Pass the TLE to ``run_pipeline`` or ``build_track_from_norad`` with ``tle=``, either as its two lines or as the path to a file holding it:

.. code-block:: python

   run_pipeline(..., tle=(line1, line2))
   run_pipeline(..., tle="shenzhou15.tle")     # a name line and blank lines are fine

groundtrack checks it (both checksums, and that it is a TLE for ``norad_id``) and then uses it as given: it does not search the cache for a TLE, log in or contact Space-Track, and ``tle_selection`` and ``lookback_days`` are ignored (``track_metadata.json`` records both as ``null``; an unknown ``tle_selection`` is still rejected, to catch typos). A file must hold exactly one TLE for the object; TLEs for other objects and repeated copies are ignored, and a relative path is taken from the working directory, not ``cache_dir`` (``~`` is expanded). If the same TLE is already saved as a ``_user_`` file, that saved copy is used, so the lines recorded can differ from the ones passed in element-set number and checksum only.

A TLE that fails these checks, TLE text passed as a single string, or a sequence of other than two lines raises ``ValueError``; any other type raises ``TypeError``; a missing file raises ``FileNotFoundError``. Nothing is written in any of these cases.

By default the TLE is also saved, as ``<cache_dir>/tle/norad{N}_user_{EPOCH}.tle``, so later runs for that object can reuse it without ``tle=``. Two consequences:

- **groundtrack will not request that object from Space-Track** from then on, as for any object with a cached TLE. To undo it, delete that ``_user_`` file; nothing else in the cache changes when you supply a TLE.
- The saved TLE joins the cache as one more candidate, so a later run without ``tle=`` picks among the cached TLEs by the usual rules. In particular, rerunning exactly the same window and lookback as an earlier Space-Track request returns that request's TLE (the exact-file rule above), not the one you saved; pass ``tle=`` again, or use ``tle_selection="nearest"``, to use yours.

Passing the same TLE again reuses the saved file, also when it comes from another Space-Track source and differs only in its element-set number and checksum. The run then reports the saved copy's lines, which describe the same orbit. A different TLE with the same epoch (to the second), or an unreadable saved file, raises ``ValueError`` naming the saved file; delete it if it was wrong.

With ``save_tle=False`` nothing is written: the TLE is used for that run only and ``cache_path`` is ``None``. Use this when your own system keeps the TLEs (see `Near-real-time use`_).

From 0.7.0, ``tle=`` is the preferred way to supply a TLE; files placed in the cache by hand keep working.

Where to get a TLE:

- **One or a few events, any year:** look the object up by NORAD ID on `space-track.org <https://www.space-track.org>`_ and copy its TLE from before the event.
- **Many events at once:** Space-Track's yearly bulk TLE files (zip files by year on the cloud storage site linked from its documentation, which Space-Track recommends "for queries of many objects or large date ranges"). Each covers every object for one year and lists them mixed together, so filter it for your objects' catalog numbers. For objects above 99999 the catalog field uses the Alpha-5 form (``A0058`` is 100058). As observed by the groundtrack authors: the 2025 file was 1.1 GB zipped with about 20 million TLEs, and was dated early January 2026, so a year's file may not be available in the first days of the next year. For batches like this you can also skip ``tle=`` and save each TLE's two lines as ``<cache_dir>/tle/norad{N}_<anything>.tle``; groundtrack uses such files under the rules above.

Space-Track states its retrieval limits for automated scripts. If you are unsure whether a manual lookup or download fits within them, Space-Track invites users to contact them: "If you Contact Us and tell us what you are trying to accomplish, we can help you customize your queries to meet your needs."

Which TLE a run used
--------------------

``build_track_from_norad`` reports, next to the TLE lines:

- ``tle_epoch_utc``: the TLE's epoch;
- ``tle_age_hours``: the analysis start minus that epoch, in hours (negative if the TLE is from after the start);
- ``tle_origin``: ``space-track`` (from a Space-Track request), ``user`` (passed with ``tle=``, now or in an earlier run) or ``manual`` (any other file in the cache), inferred from the cache file's name, so a file placed by hand under a Space-Track or ``_user_`` name is reported as that origin;
- ``tle_from_cache``: whether it was read from the cache in this call. This includes a supplied TLE that matched one already saved, whose saved copy is then used.

``run_pipeline`` writes the same, with the selection mode and the groundtrack version, to ``<output_dir>/<event_name>/track_metadata.json`` before downloading, and prints the epoch, age and origin when ``verbose`` is on. To rerun with exactly the same TLE:

.. code-block:: python

   import json
   m = json.load(open("data/outputs/shenzhou15_reentry/track_metadata.json"))
   run_pipeline(..., tle=(m["line1"], m["line2"]), save_tle=False)

When changing the TLE or the window, use a new ``event_name``: boxes already downloaded in a run folder are skipped, so their waveforms would come from the earlier track. groundtrack enforces this with a ``ValueError`` when the folder's ``track_metadata.json`` disagrees with the run. A different window or ``step_seconds``, or a record that cannot be read, is refused before any TLE is looked up or requested. A different TLE is refused once the TLE is known, before a supplied TLE is saved, the record is written or anything is downloaded; a TLE requested from Space-Track for that run is cached by then, so rerunning under a new ``event_name`` sends no second request. This applies with ``overwrite_existing=True`` too, since boxes the new track no longer covers would stay in the folder. Rerunning with the same TLE (or a copy differing only in element-set number) and window, for example to resume, works as before. The tiling (``corridor_km``, ``chunk_km``, ``overlap_km``, ``skip_ocean``) and providers are not recorded or checked, so changing them also needs a new ``event_name``. A record written by ``build_track_from_norad`` before 0.7.0 from a naive start or end on a machine not set to UTC names a shifted window and is refused; use a new ``event_name`` for it.

A ``TLEAgeWarning`` is emitted when the TLE's epoch is more than 24 hours from the analysis start, before or after. Among 317 re-entries in 2025, the TLE groundtrack picked was more than 24 hours from the window start in 8 cases (2.5%). Replacing it with the TLE issued before it moved the ground track by a median 48 km and 2.5 minutes when that TLE was 12 to 24 hours older (26 cases), and by a median 165 km and 8 minutes when it was more than 24 hours older (9 cases), against a 200 km default corridor. Filter it with ``warnings.filterwarnings("ignore", category=groundtrack.TLEAgeWarning)`` if the TLE is intended.

What groundtrack cannot protect you from
----------------------------------------

groundtrack only knows about requests made through the cache folder it is given. It cannot see:

- requests made through a different ``cache_dir``, or after a cache folder was deleted;
- requests from other tools or scripts using the same Space-Track account;
- a second groundtrack run on the same object at the same time;
- requests made on other machines, or through the Space-Track website.

Near-real-time use
------------------

groundtrack is built for analysing events after the fact and does not poll Space-Track. Requesting an object's history while it is still in orbit stores only the TLEs that exist at that moment, and the object's one request is then used. If you run groundtrack as part of a near-real-time system, keep your own TLE store: fetch current TLEs yourself with Space-Track's ``GP`` class (at most once per hour, with many objects combined in one query, as Space-Track asks) and pass each one with ``tle=`` and ``save_tle=False``. groundtrack's cache is a folder of small files without an index, meant as its own memory of what it already has, not as a database for another system to query; with ``save_tle=True`` a long-running system would add one file per TLE epoch to it.

Upgrading from 0.6.1 or earlier
-------------------------------

Versions up to 0.6.1 named each cached TLE after the request rather than the object, so a new window or lookback for an object already fetched sent another ``gp_history`` request. From 0.6.2:

- existing cache folders are used as they are, and a new window for an object already cached sends no request;
- cached TLEs are validated: a file with no readable TLE, which earlier versions silently replaced with a new request, now raises ``TLEUnavailableError``, as do files with a wrong checksum or another object's TLE, which earlier versions used as they were;
- after Space-Track answers with no usable TLE, the object is not requested again.

