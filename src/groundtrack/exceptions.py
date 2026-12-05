"""
Exceptions and warnings groundtrack raises about TLEs.

Kept in their own lightweight module so ``import groundtrack`` can export them
without loading ``groundtrack.track`` and its Skyfield and Space-Track imports.
"""


class TLEUnavailableError(RuntimeError):
    """
    Raised when groundtrack cannot provide a TLE without sending a Space-Track
    request it must not send: the object already used its one history request,
    or a cached file for it is damaged.

    Subclasses RuntimeError, which earlier versions raised when Space-Track
    returned no TLE, so existing ``except RuntimeError`` handlers still work.
    """


class TLECacheNotice(UserWarning):
    """
    Emitted once when groundtrack creates a new TLE cache folder, as a reminder
    that the folder is the record of which objects have used their one
    Space-Track history request. Filter it with the ``warnings`` module if the
    new folder is intended.
    """


class TLEAgeWarning(UserWarning):
    """
    Emitted when the TLE used for a track has an epoch more than
    ``groundtrack.track.TLE_AGE_WARNING_HOURS`` (24) hours from the analysis
    start, before or after. A TLE that far from the window can move the
    ground track by tens to hundreds of km and its timing by minutes. Filter it
    with the ``warnings`` module if the TLE is intended.
    """
